# TradingAgents/graph/trading_graph.py

import json
import logging
import os
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import yfinance as yf

# Import the abstract tool methods from agent_utils
from tradingagents.agents.utils.agent_utils import (
    build_instrument_context,
    get_balance_sheet,
    get_cashflow,
    get_fundamentals,
    get_global_news,
    get_income_statement,
    get_indicators,
    get_insider_transactions,
    get_macro_indicators,
    get_news,
    get_prediction_markets,
    get_stock_data,
    get_verified_market_snapshot,
    resolve_instrument_identity,
)
from tradingagents.agents.utils.memory import TradingMemoryLog
from tradingagents.agents.utils.valuation_tools import (
    get_peer_comparables,
    get_valuation_metrics,
)
from tradingagents.dataflows.config import set_config
from tradingagents.dataflows.utils import safe_ticker_component
from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.graph.tool_logging import LoggingToolNode
from tradingagents.llm_clients import create_llm_client
from tradingagents.llm_clients.agent_models import AgentLLMFactory
from tradingagents.reporting import write_report_tree
from tradingagents.research.flags import (
    assert_desk_agents_allowed,
    grading_enabled,
    grading_horizons,
    resolve_selected_analysts,
    use_parallel_analysts,
)

from .checkpointer import checkpoint_step, clear_checkpoint, get_checkpointer, thread_id
from .conditional_logic import ConditionalLogic
from .propagation import Propagator
from .reflection import Reflector
from .setup import GraphSetup
from .signal_processing import SignalProcessor

logger = logging.getLogger(__name__)


def _config_of(graph) -> dict | None:
    """The graph's config dict, or None for legacy callers and spec-mocks.

    Tests invoke ``_resolve_pending_entries`` on ``MagicMock(spec=TradingAgentsGraph)``.
    That spec has no ``config`` attribute, and a spec mock raises rather than
    inventing one. No config means the historical grading path.
    """
    try:
        config = object.__getattribute__(graph, "config")
    except AttributeError:
        return None
    return config if isinstance(config, dict) else None


def _publish_research_decision(final_state: dict) -> None:
    """Surface the research memo as the decision when the desk PM did not run.

    The per-name Portfolio Manager is off in the research terminal, so
    ``final_trade_decision`` would otherwise stay empty. Downstream readers
    (signal processor, desk adapter, saved state) keep using that field.
    """
    if not isinstance(final_state, dict):
        return
    if not final_state.get("final_trade_decision"):
        final_state["final_trade_decision"] = final_state.get("investment_plan", "") or ""


def _coerce_max_retries(value):
    """Validate an ``llm_max_retries`` value to a non-negative int.

    Accepts an int or a numeric string (env vars arrive as strings). Rejects
    booleans and negatives loudly so a misconfiguration fails at startup rather
    than silently disabling retries.
    """
    if isinstance(value, bool):
        raise ValueError(f"llm_max_retries must be an integer, not a boolean: {value!r}")
    try:
        n = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"llm_max_retries must be an integer, got {value!r}") from exc
    if n < 0:
        raise ValueError(f"llm_max_retries must be >= 0, got {n}")
    return n


def _coerce_max_tokens(value):
    """Validate a ``max_tokens`` value to a positive int (env vars are strings)."""
    if isinstance(value, bool):
        raise ValueError(f"max_tokens must be an integer, not a boolean: {value!r}")
    try:
        n = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"max_tokens must be an integer, got {value!r}") from exc
    if n <= 0:
        raise ValueError(f"max_tokens must be > 0, got {n}")
    return n


class TradingAgentsGraph:
    """Main class that orchestrates the trading agents framework."""

    def __init__(
        self,
        selected_analysts=("market", "social", "news", "fundamentals"),
        debug=False,
        config: dict[str, Any] = None,
        callbacks: list | None = None,
    ):
        """Initialize the trading agents graph and components.

        Args:
            selected_analysts: List of analyst types to include
            debug: Whether to run in debug mode
            config: Configuration dictionary. If None, uses default config
            callbacks: Optional list of callback handlers (e.g., for tracking LLM/tool stats)
        """
        self.debug = debug
        self.config = config or DEFAULT_CONFIG
        self.callbacks = callbacks or []

        # Update the interface's config
        set_config(self.config)

        # Create necessary directories
        os.makedirs(self.config["data_cache_dir"], exist_ok=True)
        os.makedirs(self.config["results_dir"], exist_ok=True)

        # Initialize LLMs with provider-specific thinking configuration
        llm_kwargs = self._get_provider_kwargs()

        # Add callbacks to kwargs if provided (passed to LLM constructor)
        if self.callbacks:
            llm_kwargs["callbacks"] = self.callbacks

        # Per-agent models (config/agent_models.yaml). When configured, every slot
        # comes from the YAML and the config's quick/deep/debate models are not
        # built at all (building them would call OpenRouter for model IDs the
        # YAML replaced, e.g. a default gpt-5.5, and 404).
        self.agent_models = AgentLLMFactory.from_config(self.config, self._agent_base_kwargs())
        if self.agent_models is not None:
            self.quick_thinking_llm = self.agent_models.slot_llm("quick")
            self.deep_thinking_llm = self.agent_models.slot_llm("deep")
            self.debate_llm = self.agent_models.slot_llm("debate")
            logger.info(self.agent_models.summary())
        else:
            deep_client = create_llm_client(
                provider=self.config["llm_provider"],
                model=self.config["deep_think_llm"],
                base_url=self.config.get("backend_url"),
                **llm_kwargs,
            )
            quick_client = create_llm_client(
                provider=self.config["llm_provider"],
                model=self.config["quick_think_llm"],
                base_url=self.config.get("backend_url"),
                **llm_kwargs,
            )

            # ── Debate LLM (bull/bear/risk analysts) ──────────────────────────────
            # Falls back to quick_think settings if no dedicated debate config is set.
            # Debate nodes get plain kwargs only — no reasoning-effort / thinking-level
            # flags (those belong on the deep model, not fast advocates).
            debate_provider = self.config.get("debate_llm_provider") or self.config["llm_provider"]
            debate_model    = self.config.get("debate_llm_model")    or self.config["quick_think_llm"]
            debate_url      = self.config.get("debate_backend_url")  or self.config.get("backend_url")
            debate_kwargs   = {"callbacks": self.callbacks} if self.callbacks else {}

            debate_client = create_llm_client(
                provider=debate_provider,
                model=debate_model,
                base_url=debate_url,
                **debate_kwargs,
            )

            self.deep_thinking_llm = deep_client.get_llm()
            self.quick_thinking_llm = quick_client.get_llm()
            self.debate_llm = debate_client.get_llm()


        self.memory_log = TradingMemoryLog(self.config)

        # Create tool nodes
        self.tool_nodes = self._create_tool_nodes()

        # Initialize components
        guards = self.config.get("agent_guardrails") or {}
        self.conditional_logic = ConditionalLogic(
            max_debate_rounds=self.config["max_debate_rounds"],
            max_risk_discuss_rounds=self.config["max_risk_discuss_rounds"],
            max_tool_calls=int(guards.get("max_tool_calls", 10)),
            max_identical_tool_calls=int(guards.get("max_identical_tool_calls", 3)),
        )
        self.graph_setup = GraphSetup(
            self.quick_thinking_llm,
            self.deep_thinking_llm,
            self.debate_llm,
            self.tool_nodes,
            self.conditional_logic,
            agent_llm=self.agent_models.llm if self.agent_models is not None else None,
        )

        self.propagator = Propagator(
            max_recur_limit=self.config.get("max_recur_limit", 100),
        )
        self.reflector = Reflector(self._agent_llm("reflection", self.quick_thinking_llm))
        self.signal_processor = SignalProcessor(
            self._agent_llm("signal_processing", self.quick_thinking_llm)
        )

        # State tracking
        self.curr_state = None
        self.ticker = None
        self.log_states_dict = {}  # date to full state dict

        # Graph-shape-affecting run choices, kept for the checkpoint signature.
        # Research mode rewrites the historical analyst default and drops
        # agents whose flags are off. The agent modules are still imported.
        assert_desk_agents_allowed(self.config)
        self.selected_analysts = tuple(resolve_selected_analysts(selected_analysts, self.config))

        # Set up the graph: keep the workflow for recompilation with a checkpointer.
        debate_mode = str(self.config.get("debate_mode", "5"))
        parallel_analysts = use_parallel_analysts(
            self.config, bool(self.config.get("parallel_analysts", True))
        )
        self.workflow = self.graph_setup.setup_graph(
            self.selected_analysts,
            debate_mode=debate_mode,
            parallel_analysts=parallel_analysts,
            config=self.config,
        )
        self.graph = self.workflow.compile()
        self._checkpointer_ctx = None
        self._resuming = False

    def _agent_base_kwargs(self) -> dict[str, Any]:
        """Kwargs shared by every per-agent client (callbacks, retries, max_tokens)."""
        kwargs: dict[str, Any] = {}
        if self.callbacks:
            kwargs["callbacks"] = self.callbacks
        if self.config.get("llm_max_retries") is not None:
            kwargs["max_retries"] = _coerce_max_retries(self.config["llm_max_retries"])
        if self.config.get("max_tokens") is not None:
            kwargs["max_tokens"] = _coerce_max_tokens(self.config["max_tokens"])
        return kwargs

    def _agent_llm(self, agent: str, slot_llm: Any) -> Any:
        if self.agent_models is None:
            return slot_llm
        return self.agent_models.llm(agent)

    def _get_provider_kwargs(self) -> dict[str, Any]:
        """Get provider-specific kwargs for LLM client creation."""
        kwargs = {}
        provider = self.config.get("llm_provider", "").lower()

        if provider == "google":
            thinking_level = self.config.get("google_thinking_level")
            if thinking_level:
                kwargs["thinking_level"] = thinking_level

        elif provider in ("openai", "openrouter"):
            reasoning_effort = self.config.get("openai_reasoning_effort")
            if reasoning_effort:
                # OpenRouter maps "xhigh" → DeepSeek max reasoning.
                # Native OpenAI uses "medium"/"high"/"low"/"max".
                kwargs["reasoning_effort"] = reasoning_effort

        elif provider == "anthropic":
            effort = self.config.get("anthropic_effort")
            if effort:
                kwargs["effort"] = effort

        # Sampling temperature is cross-provider: forward it whenever set.
        # float() here so a value coming from a TRADINGAGENTS_TEMPERATURE env
        # string ("0.2") works the same as a programmatic float.
        temperature = self.config.get("temperature")
        if temperature is not None and temperature != "":
            kwargs["temperature"] = float(temperature)

        # SDK retry budget is cross-provider. Forward it only when explicitly set
        # so each provider keeps its own default (usually 2) otherwise (#1091).
        max_retries = self.config.get("llm_max_retries")
        if max_retries is not None and max_retries != "":
            kwargs["max_retries"] = _coerce_max_retries(max_retries)

        # Output-token cap is cross-provider, but Gemini names it
        # ``max_output_tokens``; forward under the right key when set (#1204).
        max_tokens = self.config.get("max_tokens")
        if max_tokens is not None and max_tokens != "":
            key = "max_output_tokens" if provider == "google" else "max_tokens"
            kwargs[key] = _coerce_max_tokens(max_tokens)

        return kwargs

    def _create_tool_nodes(self) -> dict[str, LoggingToolNode]:
        """Create tool nodes for different data sources using abstract methods."""
        return {
            "market": LoggingToolNode(
                [
                    # Core stock data tools
                    get_stock_data,
                    # Technical indicators
                    get_indicators,
                    # Deterministic verification snapshot (bound to the analyst
                    # LLM and required by its prompt; must be executable here or
                    # the call fails and the model reports it "unavailable").
                    get_verified_market_snapshot,
                ]
            ),
            "market_technician": LoggingToolNode(
                [
                    # Same price/indicator tools; the analyst focuses on macro/
                    # breadth/intermarket/volume structure rather than the indicator sweep.
                    get_stock_data,
                    get_indicators,
                ]
            ),
            "social": LoggingToolNode(
                [
                    # News tools for social media analysis
                    get_news,
                ]
            ),
            "news": LoggingToolNode(
                [
                    # News and insider information
                    get_news,
                    get_global_news,
                    get_insider_transactions,
                    get_macro_indicators,
                    get_prediction_markets,
                ]
            ),
            "fundamentals": LoggingToolNode(
                [
                    # Fundamental analysis tools
                    get_fundamentals,
                    get_balance_sheet,
                    get_cashflow,
                    get_income_statement,
                ]
            ),
            "valuation": LoggingToolNode([get_valuation_metrics, get_peer_comparables]),
        }

    def _resolve_benchmark(self, ticker: str) -> str:
        """Pick the benchmark ticker for alpha calculation against ``ticker``.

        ``config["benchmark_ticker"]`` overrides everything when set; otherwise
        the suffix map matches the ticker's exchange suffix (e.g. ``.T`` for
        Tokyo). US-listed tickers without a dotted suffix fall through to the
        empty-suffix entry (SPY by default). Unrecognised suffixes (including
        US tickers with dots like ``BRK.B``) also fall back to the empty-suffix
        entry, which is the right default because the alpha calculation works
        in USD.
        """
        explicit = self.config.get("benchmark_ticker")
        if explicit:
            return explicit
        benchmark_map = self.config.get("benchmark_map", {})
        ticker_upper = ticker.upper()
        for suffix, benchmark in benchmark_map.items():
            if suffix and ticker_upper.endswith(suffix.upper()):
                return benchmark
        return benchmark_map.get("", "SPY")

    def _fetch_returns(
        self, ticker: str, trade_date: str, holding_days: int = 5,
        benchmark: str = "SPY",
    ) -> tuple[float | None, float | None, int | None, str | None]:
        """Fetch raw and alpha return for ticker over holding_days from trade_date.

        ``benchmark`` is the index used as the alpha baseline (resolved by the
        caller via ``_resolve_benchmark``). Returns ``(raw_return, alpha_return,
        holding_days, resolution_date)`` — where ``resolution_date`` is the date
        of the last price bar used, i.e. when the outcome became known (#1251) —
        or ``(None, None, None, None)`` when the outcome cannot be settled yet:
        the full holding window has not traded (#1169), or the symbol is delisted
        or unreachable.
        """
        from tradingagents.dataflows.symbol_utils import normalize_symbol

        try:
            start = datetime.strptime(trade_date, "%Y-%m-%d")
            end = start + timedelta(days=holding_days + 7)  # buffer for weekends/holidays
            end_str = end.strftime("%Y-%m-%d")

            # Normalize so the realized-return lookup hits the same instrument
            # the analysis priced (e.g. XAUUSD -> GC=F) (#984). The benchmark is
            # already a canonical Yahoo symbol from ``_resolve_benchmark``.
            stock = yf.Ticker(normalize_symbol(ticker)).history(start=trade_date, end=end_str)
            bench = yf.Ticker(benchmark).history(start=trade_date, end=end_str)

            # Require the full holding window in both series. A rerun before it
            # has traded leaves the entry pending to retry next run, rather than
            # settling on a premature partial return (#1169).
            if len(stock) <= holding_days or len(bench) <= holding_days:
                return None, None, None, None

            raw = float(
                (stock["Close"].iloc[holding_days] - stock["Close"].iloc[0])
                / stock["Close"].iloc[0]
            )
            bench_ret = float(
                (bench["Close"].iloc[holding_days] - bench["Close"].iloc[0])
                / bench["Close"].iloc[0]
            )
            alpha = raw - bench_ret
            # The date of the last price bar used is when this outcome became
            # known — the point-in-time cutoff for injecting the lesson (#1251).
            resolution_date = stock.index[holding_days].strftime("%Y-%m-%d")
            return raw, alpha, holding_days, resolution_date
        except Exception as e:
            logger.warning(
                "Could not resolve outcome for %s on %s vs %s (will retry next run): %s",
                ticker, trade_date, benchmark, e,
            )
            return None, None, None, None

    def _resolve_pending_entries(self, ticker: str) -> None:
        """Resolve pending log entries for ticker at the start of a new run.

        Returns immediately when T+5 / T+20 grading is disabled. The fetch
        and reflection code below is unchanged for the legacy single-horizon
        path. With ``grading_horizons`` set (the research-terminal opt-in),
        both windows are written into the one reflection so the pending
        entry is still consumed once.

        Fetches returns for each same-ticker pending entry, generates reflections,
        then writes all updates in a single atomic batch write to avoid redundant I/O.
        Skips entries whose price data is not yet available (too recent or delisted).

        Trade-off: only same-ticker entries are resolved per run.  Entries for
        other tickers accumulate until that ticker is run again.
        """
        horizons = grading_horizons(_config_of(self))
        if horizons is not None and not horizons:
            return

        pending = [e for e in self.memory_log.get_pending_entries() if e["ticker"] == ticker]
        if not pending:
            return

        benchmark = self._resolve_benchmark(ticker)
        updates = []
        for entry in pending:
            if horizons is None:
                raw, alpha, days, resolution_date = self._fetch_returns(
                    ticker, entry["date"], benchmark=benchmark,
                )
                if raw is None:
                    continue  # price not available yet — try again next run
                reflection = self.reflector.reflect_on_final_decision(
                    final_decision=entry.get("decision", ""),
                    raw_return=raw,
                    alpha_return=alpha,
                    benchmark_name=benchmark,
                )
            else:
                legs = []
                primary = None
                for horizon in horizons:
                    raw, alpha, days, resolution_date = self._fetch_returns(
                        ticker, entry["date"], holding_days=horizon, benchmark=benchmark,
                    )
                    if raw is None:
                        legs.append(f"T+{horizon}: outcome not yet knowable")
                        continue
                    legs.append(f"T+{horizon}: raw {raw:+.1%}, alpha {alpha:+.1%}")
                    if primary is None:
                        primary = (raw, alpha, days, resolution_date)
                if primary is None:
                    continue
                raw, alpha, days, resolution_date = primary
                reflection = self.reflector.reflect_on_final_decision(
                    final_decision=entry.get("decision", ""),
                    raw_return=raw,
                    alpha_return=alpha,
                    benchmark_name=benchmark,
                )
                reflection = reflection.rstrip() + "\n" + "\n".join(legs)
            updates.append({
                "ticker": ticker,
                "trade_date": entry["date"],
                "raw_return": raw,
                "alpha_return": alpha,
                "holding_days": days,
                "reflection": reflection,
                "resolution_date": resolution_date,
            })

        if updates:
            self.memory_log.batch_update_with_outcomes(updates)

    def resolve_pending_entries(self, ticker: str) -> None:
        """Public entry point to realize pending decisions for ``ticker``.

        Fetches realized returns + alpha and writes reflections for any pending
        memory-log entries on ``ticker`` without running a full analysis. Hosts
        (e.g. a UI's periodic "refresh outcomes" action) call this on a schedule
        so decisions that were too recent to score at analysis time get resolved
        later. Thin wrapper over :meth:`_resolve_pending_entries`. A disabled
        T+5 / T+20 flag returns without reading or writing the log.
        """
        if not grading_enabled(_config_of(self)):
            logger.info(
                "T+5/T+20 grading is disabled; not writing TradingMemoryLog outcomes for %s",
                ticker,
            )
            return
        self._resolve_pending_entries(ticker)

    def resolve_all_pending(self) -> list[str]:
        """Resolve pending entries for every ticker that has any.

        Returns the sorted list of tickers that were successfully resolved. One
        ticker's failure (e.g. a transient LLM error) does not abort the batch —
        the rest are still processed and the failed ticker is retried next run.
        Returns an empty list while T+5 / T+20 grading is disabled.
        """
        if not grading_enabled(_config_of(self)):
            logger.info("T+5/T+20 grading is disabled; skipping TradingMemoryLog outcome sweep")
            return []
        tickers = sorted({e["ticker"] for e in self.memory_log.get_pending_entries()})
        resolved = []
        for ticker in tickers:
            try:
                self._resolve_pending_entries(ticker)
                resolved.append(ticker)
            except Exception:  # noqa: BLE001 - one ticker must not poison the batch
                logger.warning("Could not resolve pending for %s; will retry next run", ticker, exc_info=True)
        return resolved

    def resolve_instrument_context(self, ticker: str, asset_type: str = "stock") -> str:
        """Resolve ticker identity once and return the full instrument context.

        Deterministic yfinance lookup (cached, fail-open) injected into a
        context string so every agent anchors to the real company instead of
        hallucinating one from the price chart (#814). Both the propagate()
        path and the CLI call this so the resolved identity reaches the whole
        graph regardless of entry point.
        """
        identity = resolve_instrument_identity(ticker)
        return build_instrument_context(ticker, asset_type, identity)

    def _memory_as_of(self, trade_date) -> str | None:
        """Point-in-time cutoff for past-context lessons (#1251).

        A historical/backtest run (trade date before today) filters lessons to
        those already resolved by the trade date. A current-date run returns
        None, disabling the filter so live behavior and pre-migration entries
        (which have no stored resolution date) are unaffected.
        """
        td = str(trade_date)
        return td if td < datetime.now().strftime("%Y-%m-%d") else None

    def _run_signature(self, asset_type: str) -> str:
        """Graph-shape inputs that must invalidate a checkpoint if changed.

        Keyed into the checkpoint thread ID so a resume under a different analyst
        selection, debate/risk depth, advocate mode, or asset mode starts fresh
        instead of silently continuing the previous graph (#1089).
        """
        return "|".join([
            "analysts=" + ",".join(self.selected_analysts),
            f"debate={self.config['max_debate_rounds']}",
            f"risk={self.config['max_risk_discuss_rounds']}",
            f"advocate_mode={self.config.get('debate_mode', '5')}",
            f"parallel_analysts={str(self.config.get('parallel_analysts', True)).lower()}",
            f"terminal={self.config.get('terminal_mode', 'legacy')}",
            f"asset={asset_type}",
        ])

    def _research_source(self, company_name: str) -> dict:
        """Verified SEC + EOD record for a research run. Empty on the desk."""
        from tradingagents.research.flags import terminal_mode
        from tradingagents.research.metrics import load_verified_metrics
        from tradingagents.research.numeric_screen import flag_missing_bank_cet1
        from tradingagents.research.universe import load_universe

        if terminal_mode(self.config) != "research":
            return {}
        record = load_verified_metrics(company_name)
        sector = None
        try:
            symbol = company_name.strip().upper()
            for row in load_universe(config=self.config):
                if row.ticker == symbol:
                    sector = row.screen_sector()
                    break
        except (FileNotFoundError, ValueError):
            sector = None
        return flag_missing_bank_cet1(record, sector=sector)

    def propagate(self, company_name, trade_date, asset_type: str = "stock"):
        """Run the trading agents graph for a company on a specific date.

        ``asset_type`` selects between the stock pipeline (default) and the
        crypto pipeline (``"crypto"``) shipped in #567 — the CLI auto-detects
        from the ticker; programmatic callers pass it explicitly. When
        ``checkpoint_enabled`` is set in config, the graph is recompiled with
        a per-ticker SqliteSaver so a crashed run can resume from the last
        successful node on a subsequent invocation with the same ticker+date.

        Returns ``(final_state, signal)`` where ``signal`` is one of the 5-tier
        ratings (Buy / Overweight / Hold / Underweight / Sell) or ``"REVIEW"``
        when the decision had no parseable rating (#1170); guard with
        ``tradingagents.agents.utils.rating.is_review`` before mapping it to the
        PortfolioRating enum.
        """
        self.ticker = company_name

        # T+5 / T+20 grading. Off in the research terminal; the method is the
        # same one the desk used, and it runs again when the flag is on.
        if grading_enabled(_config_of(self)):
            self._resolve_pending_entries(company_name)

        with self.checkpoint_scope(company_name, trade_date, asset_type) as thread_id_value:
            return self._run_graph(
                company_name, trade_date, asset_type=asset_type,
                checkpoint_thread_id=thread_id_value,
            )

    def begin_checkpoint(self, company_name, trade_date, asset_type: str = "stock") -> str | None:
        """Recompile the graph with a per-ticker checkpointer and return the
        ``thread_id`` to inject into the stream/invoke ``config`` (or ``None``
        when checkpointing is disabled).

        Pair every call with :meth:`end_checkpoint` in a ``finally``. Both
        ``propagate`` (via :meth:`checkpoint_scope`) and the CLI stream path use
        this so ``--checkpoint`` actually resumes (#1249); previously the setup
        lived only inside ``propagate`` and the CLI streamed the checkpointer-less
        graph, making the flag a no-op.
        """
        self._resuming = False
        if not self.config.get("checkpoint_enabled"):
            return None
        signature = self._run_signature(asset_type)
        self._checkpointer_ctx = get_checkpointer(self.config["data_cache_dir"], company_name)
        saver = self._checkpointer_ctx.__enter__()
        self.graph = self.workflow.compile(checkpointer=saver)

        step = checkpoint_step(
            self.config["data_cache_dir"], company_name, str(trade_date), signature
        )
        self._resuming = step is not None
        if step is not None:
            logger.info("Resuming from step %d for %s on %s", step, company_name, trade_date)
        else:
            logger.info("Starting fresh for %s on %s", company_name, trade_date)
        return thread_id(company_name, str(trade_date), signature)

    def checkpoint_input(self, init_state):
        """The value to stream/invoke: ``None`` to resume an existing checkpoint,
        else the initial state for a fresh run.

        LangGraph resumes an interrupted thread when invoked with ``None``;
        re-passing the initial state instead appends it through the message
        reducer, duplicating messages in the resumed state (#1249).
        """
        return None if self._resuming else init_state

    def end_checkpoint(self):
        """Restore the plain uncheckpointed graph after a checkpointed run."""
        if self._checkpointer_ctx is not None:
            self._checkpointer_ctx.__exit__(None, None, None)
            self._checkpointer_ctx = None
            self.graph = self.workflow.compile()
        self._resuming = False

    @contextmanager
    def checkpoint_scope(self, company_name, trade_date, asset_type: str = "stock"):
        """Context-manager form of begin/end_checkpoint for the propagate path."""
        try:
            yield self.begin_checkpoint(company_name, trade_date, asset_type)
        finally:
            self.end_checkpoint()

    def clear_checkpoint_on_success(self, company_name, trade_date, asset_type: str = "stock"):
        """Drop a completed run's checkpoint so a later run starts fresh (#1249)."""
        if self.config.get("checkpoint_enabled"):
            clear_checkpoint(
                self.config["data_cache_dir"], company_name, str(trade_date),
                self._run_signature(asset_type),
            )

    def save_reports(self, final_state, ticker, save_path=None) -> Path:
        """Write the markdown report tree for a completed run, like the CLI does.

        Programmatic callers get the same on-disk reports the CLI produces. Pass
        an explicit ``save_path`` or let it default under ``results_dir``.
        """
        if save_path is None:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            save_path = (
                Path(self.config["results_dir"])
                / "reports"
                / f"{safe_ticker_component(ticker)}_{stamp}"
            )
        return write_report_tree(final_state, ticker, save_path)

    def stream_run(self, company_name, trade_date, asset_type: str = "stock"):
        """Streaming sibling of :meth:`propagate` for live host UIs.

        Yields each whole-state snapshot from ``graph.stream(stream_mode="values")``
        as it is produced, while preserving the same side effects ``_run_graph``
        performs: it resolves prior pending outcomes before the run and writes the
        state log + decision entry after the final snapshot. ``propagate`` remains
        the blocking one-shot path; this one exists so a host can render progress
        as the graph advances.

        Checkpoint/resume is intentionally not enabled on this path in v1 (the
        SqliteSaver recompile flow is owned by ``propagate``); callers needing
        resume should use ``propagate``.
        """
        self.ticker = company_name

        # Realize prior pending outcomes first (parity with propagate()).
        if grading_enabled(_config_of(self)):
            self._resolve_pending_entries(company_name)

        # Point-in-time memory gate (parity with _run_graph / #1251).
        past_context = self.memory_log.get_past_context(
            company_name, as_of=self._memory_as_of(trade_date)
        )
        instrument_context = self.resolve_instrument_context(company_name, asset_type)
        init_agent_state = self.propagator.create_initial_state(
            company_name,
            trade_date,
            asset_type=asset_type,
            past_context=past_context,
            instrument_context=instrument_context,
            source_fundamentals=self._research_source(company_name),
        )
        # Pass the graph's callbacks so tool-execution stats are tracked, mirroring
        # the CLI streaming path (LLM stats come via the LLM constructor callbacks).
        args = self.propagator.get_graph_args(callbacks=self.callbacks or None)

        final_state: dict[str, Any] = {}
        for chunk in self.graph.stream(init_agent_state, **args):
            # stream_mode="values" yields the full accumulated state each step.
            final_state = chunk
            yield chunk

        self.curr_state = final_state
        _publish_research_decision(final_state)

        # Side effects the raw stream path would otherwise skip (see _run_graph).
        self._log_state(trade_date, final_state)
        if grading_enabled(_config_of(self)):
            self.memory_log.store_decision(
                ticker=company_name,
                trade_date=trade_date,
                final_trade_decision=final_state.get("final_trade_decision", ""),
            )

    def _run_graph(self, company_name, trade_date, asset_type: str = "stock",
                   checkpoint_thread_id: str | None = None):
        """Execute the graph and write the resulting state to disk and memory log."""
        # Initialize state — inject memory log context for PM and the
        # deterministically resolved instrument identity for all agents. On a
        # historical run, gate lessons to those whose outcome was known by the
        # trade date so a backtest can't learn from the future (#1251).
        past_context = self.memory_log.get_past_context(
            company_name, as_of=self._memory_as_of(trade_date)
        )
        instrument_context = self.resolve_instrument_context(company_name, asset_type)
        init_agent_state = self.propagator.create_initial_state(
            company_name,
            trade_date,
            asset_type=asset_type,
            past_context=past_context,
            instrument_context=instrument_context,
            source_fundamentals=self._research_source(company_name),
        )
        args = self.propagator.get_graph_args()

        # Inject the checkpoint thread_id (from checkpoint_scope) so the same
        # ticker+date+graph-shape resumes; a different one starts fresh (#1089).
        if checkpoint_thread_id is not None:
            args.setdefault("config", {}).setdefault("configurable", {})["thread_id"] = checkpoint_thread_id

        # None resumes an existing checkpoint; init_agent_state starts fresh (#1249).
        graph_input = self.checkpoint_input(init_agent_state)
        if self.debug:
            trace = []
            last_printed = None
            for chunk in self.graph.stream(graph_input, **args):
                if chunk["messages"]:
                    msg = chunk["messages"][-1]
                    # Nodes after the trader don't append to messages, so the
                    # same trailing message repeats across chunks. Print it only
                    # when it changes (#1027); the trace/state merge is unchanged.
                    signature = (type(msg).__name__, getattr(msg, "content", None))
                    if signature != last_printed:
                        msg.pretty_print()
                        last_printed = signature
                    trace.append(chunk)
            # Streamed chunks are per-node deltas. Merge them so the returned
            # state matches what graph.invoke() yields in the non-debug path.
            final_state = {}
            for chunk in trace:
                final_state.update(chunk)
        else:
            final_state = self.graph.invoke(graph_input, **args)

        # Store current state for reflection.
        self.curr_state = final_state
        _publish_research_decision(final_state)

        # Log state to disk.
        self._log_state(trade_date, final_state)

        # T+5 / T+20 grading into TradingMemoryLog. Skipped while the flag is off.
        if grading_enabled(_config_of(self)):
            self.memory_log.store_decision(
                ticker=company_name,
                trade_date=trade_date,
                final_trade_decision=final_state.get("final_trade_decision", ""),
            )

        # Clear checkpoint on successful completion to avoid stale state.
        self.clear_checkpoint_on_success(company_name, trade_date, asset_type)

        return final_state, self.process_signal(final_state.get("final_trade_decision", ""))

    def _log_state(self, trade_date, final_state):
        """Log the final state to a JSON file."""
        self.log_states_dict[str(trade_date)] = {
            "company_of_interest": final_state["company_of_interest"],
            "trade_date": final_state["trade_date"],
            "market_report": final_state["market_report"],
            "sentiment_report": final_state["sentiment_report"],
            "news_report": final_state["news_report"],
            "fundamentals_report": final_state["fundamentals_report"],
            "investment_debate_state": {
                "bull_history": final_state["investment_debate_state"]["bull_history"],
                "bear_history": final_state["investment_debate_state"]["bear_history"],
                "history": final_state["investment_debate_state"]["history"],
                "current_response": final_state["investment_debate_state"][
                    "current_response"
                ],
                "judge_decision": final_state["investment_debate_state"][
                    "judge_decision"
                ],
            },
            "trader_investment_decision": final_state.get("trader_investment_plan", ""),
            "fact_check_report": final_state.get("fact_check_report", ""),
            "risk_debate_state": {
                "aggressive_history": final_state["risk_debate_state"]["aggressive_history"],
                "conservative_history": final_state["risk_debate_state"]["conservative_history"],
                "neutral_history": final_state["risk_debate_state"]["neutral_history"],
                "history": final_state["risk_debate_state"]["history"],
                "judge_decision": final_state["risk_debate_state"]["judge_decision"],
            },
            "investment_plan": final_state["investment_plan"],
            "final_trade_decision": final_state.get("final_trade_decision", ""),
        }

        # Save to file. Reject ticker values that would escape the
        # results directory when joined as a path component.
        safe_ticker = safe_ticker_component(self.ticker)
        directory = Path(self.config["results_dir"]) / safe_ticker / "TradingAgentsStrategy_logs"
        directory.mkdir(parents=True, exist_ok=True)

        log_path = directory / f"full_states_log_{trade_date}.json"
        with open(log_path, "w", encoding="utf-8") as f:
            json.dump(self.log_states_dict[str(trade_date)], f, indent=4)

    def process_signal(self, full_signal):
        """Process a signal to extract the core decision."""
        return self.signal_processor.process_signal(full_signal)
