import os

_TRADINGAGENTS_HOME = os.path.join(os.path.expanduser("~"), "tradingagents")
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _process_terminal_mode() -> str:
    """Code default, replaced when the process is pinned to the trading desk."""
    from tradingagents.research.flags import env_terminal_mode

    return env_terminal_mode() or "research"


# Single source of truth for env-var → config-key overrides. To expose
# a new config key for environment-based override, add a row here — no
# entry-point script changes required. Coercion is driven by the type
# of the existing default, so users can keep writing plain strings in
# their .env file.
_ENV_OVERRIDES = {
    "TRADINGAGENTS_LLM_PROVIDER":         "llm_provider",
    "TRADINGAGENTS_DEEP_THINK_LLM":       "deep_think_llm",
    "TRADINGAGENTS_QUICK_THINK_LLM":      "quick_think_llm",
    "TRADINGAGENTS_LLM_BACKEND_URL":      "backend_url",
    "TRADINGAGENTS_OUTPUT_LANGUAGE":      "output_language",
    "TRADINGAGENTS_MAX_DEBATE_ROUNDS":    "max_debate_rounds",
    "TRADINGAGENTS_MAX_RISK_ROUNDS":      "max_risk_discuss_rounds",
    "TRADINGAGENTS_CHECKPOINT_ENABLED":   "checkpoint_enabled",
    "TRADINGAGENTS_BENCHMARK_TICKER":     "benchmark_ticker",
    "TRADINGAGENTS_TEMPERATURE":          "temperature",
    "TRADINGAGENTS_LLM_MAX_RETRIES":      "llm_max_retries",
    "TRADINGAGENTS_MAX_TOKENS":           "max_tokens",
    # Provider-specific reasoning/thinking knobs (None = each provider's own
    # default). Settable here for non-interactive runs; the CLI also offers an
    # interactive choice, which is skipped when the matching var is set.
    "TRADINGAGENTS_GOOGLE_THINKING_LEVEL":   "google_thinking_level",
    "TRADINGAGENTS_OPENAI_REASONING_EFFORT": "openai_reasoning_effort",
    "TRADINGAGENTS_ANTHROPIC_EFFORT":        "anthropic_effort",
}


_BOOL_TRUE = ("true", "1", "yes", "on")
_BOOL_FALSE = ("false", "0", "no", "off")


def _coerce(value: str, reference):
    """Coerce env-var string to the type of the existing default value.

    Invalid values raise ``ValueError`` rather than silently falling back to a
    default — a misspelled boolean (e.g. ``treu``) or non-numeric int should fail
    loudly at startup, not quietly misconfigure an unattended run.
    """
    if isinstance(reference, bool):
        normalized = value.strip().lower()
        if normalized in _BOOL_TRUE:
            return True
        if normalized in _BOOL_FALSE:
            return False
        raise ValueError(
            f"expected a boolean ({'/'.join(_BOOL_TRUE + _BOOL_FALSE)}), got {value!r}"
        )
    if isinstance(reference, int) and not isinstance(reference, bool):
        return int(value)
    if isinstance(reference, float):
        return float(value)
    return value


def _apply_env_overrides(config: dict) -> dict:
    """Apply TRADINGAGENTS_* env vars to the config dict in-place."""
    for env_var, key in _ENV_OVERRIDES.items():
        raw = os.environ.get(env_var)
        if raw is None or raw == "":
            continue
        try:
            config[key] = _coerce(raw, config.get(key))
        except ValueError as exc:
            raise ValueError(f"Invalid value for {env_var}: {exc}") from exc
    return config


DEFAULT_CONFIG = _apply_env_overrides({
    "project_dir": os.path.abspath(os.path.join(os.path.dirname(__file__), ".")),
    "results_dir": os.getenv("TRADINGAGENTS_RESULTS_DIR", os.path.join(_TRADINGAGENTS_HOME, "logs")),
    "data_cache_dir": os.getenv("TRADINGAGENTS_CACHE_DIR", os.path.join(_TRADINGAGENTS_HOME, "cache")),
    "memory_log_path": os.getenv("TRADINGAGENTS_MEMORY_LOG_PATH", os.path.join(_TRADINGAGENTS_HOME, "memory", "trading_memory.md")),
    # Optional cap on the number of resolved memory log entries. When set,
    # the oldest resolved entries are pruned once this limit is exceeded.
    # Pending entries are never pruned. None disables rotation entirely.
    "memory_log_max_entries": None,
    # LLM settings
    "llm_provider": "openai",
"deep_think_llm": "gpt-5.5",
    "quick_think_llm": "gpt-5.4-mini",
    # ---------------------------------------------------------------------------
    # Split-model debate configuration
    # ---------------------------------------------------------------------------
    # When set, the 5 debate nodes (Bull, Bear, Aggressive, Conservative, Neutral)
    # use a separate LLM from the main quick_think_llm.  This enables cross-provider
    # pairing, e.g. Gemini Flash for daytime runs and DeepSeek Flash for batch sweeps,
    # while keeping the deep reasoning model (Research Manager, Portfolio Manager) intact.
    #
    # Set to None to inherit from llm_provider / quick_think_llm / backend_url.
    #
    # Example — Gemini 3 Flash for debate:
    #   "debate_llm_provider": "google",
    #   "debate_llm_model":    "gemini-3-flash",
    #   "debate_backend_url":  None,
    #
    # Example — DeepSeek V4 Flash for overnight batch (direct):
    #   "debate_llm_provider": "deepseek",
    #   "debate_llm_model":    "deepseek-v4-flash",
    #   "debate_backend_url":  "https://api.deepseek.com",
    #
    # ---------------------------------------------------------------------------
    # NVIDIA NIM Pair configurations (free-tier; set NVIDIA_NIM_API_KEY in .env)
    # ---------------------------------------------------------------------------
    # Pair 1 — DeepSeek via NIM (confirmed active free endpoints as of 2025):
    #   NOTE: deepseek-r1 free endpoint is DEPRECATED on NIM. Use V4 Pro instead.
    #   "llm_provider":        "nvidia_nim",
    #   "deep_think_llm":      "deepseek-ai/deepseek-v4-pro",    # 1M ctx, industry analysis
    #   "quick_think_llm":     "deepseek-ai/deepseek-v4-flash",  # 284B MoE, fast agentic
    #   "debate_llm_provider": "nvidia_nim",
    #   "debate_llm_model":    "deepseek-ai/deepseek-v4-flash",
    #   "debate_backend_url":  None,
    #
    # Pair 2 — GLM via NIM:
    #   "llm_provider":        "nvidia_nim",
    #   "deep_think_llm":      "thudm/glm-z1-32b",               # GLM-5.2
    #   "quick_think_llm":     "thudm/glm-4-9b-chat",            # GLM-4.7 Flash
    #   "debate_llm_provider": "nvidia_nim",
    #   "debate_llm_model":    "thudm/glm-4-9b-chat",
    #   "debate_backend_url":  None,
    "debate_llm_provider": None,
    "debate_llm_model":    None,

    # Per-agent models: path to a YAML like config/agent_models.yaml. When set,
    # it replaces the quick/deep/debate settings above and lets each agent pick
    # its own model, reasoning level and backup models, per lane (research/desk).
    "agent_models_path": os.getenv("TRADINGAGENTS_AGENT_MODELS") or None,
    "debate_backend_url":  None,
    # When None, each provider's client falls back to its own default endpoint
    # (api.openai.com for OpenAI, generativelanguage.googleapis.com for Gemini, ...).
    # The CLI overrides this per provider when the user picks one. Keeping a
    # provider-specific URL here would leak (e.g. OpenAI's /v1 was previously
    # being forwarded to Gemini, producing malformed request URLs).
    "backend_url": None,
    # Provider-specific thinking configuration
    "google_thinking_level": None,      # "high", "minimal", etc.
    "openai_reasoning_effort": None,    # OpenAI: "low"/"medium"/"high"/"max"
                                        # OpenRouter (DeepSeek): "xhigh" = max reasoning
                                        # e.g. set to "xhigh" when provider="openrouter"
    "anthropic_effort": None,           # "high", "medium", "low"
    # Sampling temperature, forwarded to every provider when set. None leaves
    # each provider at its own default. Lower values reduce run-to-run
    # variation on models that honor it; reasoning models largely ignore it
    # and no setting makes LLM output bit-identical across runs (see README).
    "temperature": None,
    # Client SDK retry budget. 0 so the shared retry policy is the only retry
    # path. A non-zero value stacks a second retry loop on top of that policy.
    "llm_max_retries": 0,
# Maximum output tokens per LLM call. OpenRouter (and similar credit-based
    # providers) reserve credits based on max_tokens upfront — not actual usage.
    # DeepSeek V4 Pro defaults to 65,536 which burns credits 8–10× faster than
    # needed. 8192 is plenty for every node in the graph (analyst reports: 2–4K,
    # debate turns: 1–3K, PM decision: 3–6K). Set None to use each model's own
    # default (not recommended for OpenRouter usage-based billing). Also bounds
    # models that hang or trip gateway idle timeouts (#1204).
    "max_tokens": 8192,
    # Parallel analyst execution: when True (default), all selected analysts
    # run concurrently in threads — typically 3× faster than sequential.
    # Set to False for providers with strict per-key RPM limits (NVIDIA NIM
    # free tier, OpenRouter free models, local Ollama single-GPU rigs) where
    # firing 3–6 simultaneous LLM calls would immediately hit 429 errors.
    "parallel_analysts": True,
    # Checkpoint/resume: when True, LangGraph saves state after each node
    # so a crashed run can resume from the last successful step.
    "checkpoint_enabled": False,
    # Output language for analyst reports and final decision
    # Internal agent debate stays in English for reasoning quality
    "output_language": "English",
    # Debate and discussion settings
    "max_debate_rounds": 1,
    "max_risk_discuss_rounds": 1,
    "max_recur_limit": 2000,
    # News / data fetching parameters
    # Increase for longer lookback strategies or to broaden macro coverage;
    # decrease to reduce token usage in agent prompts.
    "news_article_limit": 20,             # max articles per ticker (ticker-news)
    "global_news_article_limit": 10,      # max articles for global/macro news
    "global_news_lookback_days": 7,       # macro news lookback window
    # Search queries used by get_global_news for macro headlines. Extend or
    # replace to broaden geographic / sector coverage.
    "global_news_queries": [
        "Federal Reserve interest rates inflation",
        "S&P 500 earnings GDP economic outlook",
        "geopolitical risk trade war sanctions",
        "ECB Bank of England BOJ central bank policy",
        "oil commodities supply chain energy",
    ],
    # Data vendor configuration
    # Category-level configuration (default for all tools in category).
    # The configured value is the exact vendor chain — requests are NOT silently
    # routed to vendors you didn't choose. For ordered fallback, list several,
    # e.g. "yfinance,alpha_vantage". "default" uses all available vendors.
    "data_vendors": {
        "core_stock_apis": "yfinance",       # Options: alpha_vantage, yfinance
        "technical_indicators": "yfinance",  # Options: alpha_vantage, yfinance
        "fundamental_data": "yfinance",      # Options: alpha_vantage, yfinance
        "sec_data": "sec_edgar",             # SEC EDGAR — free, no key required
        # News vendor chain:    finnhub (primary) → google_news (backup) → yfinance (fallback)
        # Sentiment chain:      finnhub (paid)    → stocktwits (free, no key)
        # Requires: FINNHUB_API_KEY in .env  +  pip install finnhub-python feedparser
        "news_data": "finnhub,google_news,yfinance",
        "social_sentiment": "finnhub,stocktwits",
        "macro_data": "fred",                # Options: fred (needs FRED_API_KEY)
        "prediction_markets": "polymarket",  # Options: polymarket (keyless)
    },
    # Tool-level configuration (takes precedence over category-level)
    "tool_vendors": {
        # Example: "get_stock_data": "alpha_vantage",  # Override category default
    },

    # ---------------------------------------------------------------------------
    # Portfolio Construction Extension
    # ---------------------------------------------------------------------------
    "portfolio": {
        # --- Universe ---
        # "sp500"  : screen the full S&P 500 (Wikipedia live fetch + seed fallback)
        # "sector" : screen a single GICS sector (set "sector" key below)
        # "list"   : use a custom ticker list (set "custom_tickers" key below)
        "universe": "sp500",
        "sector": None,           # e.g. "Technology" when universe="sector"
        "custom_tickers": [],     # e.g. ["AAPL","MSFT","NVDA"] when universe="list"

        # --- Screener ---
        # How many tickers the screener pre-filters before the full LLM analysis.
        # For a 100-ticker input, the screener scores all 100 quantitatively and
        # passes only the top pre_analysis_cap to the expensive LLM pipeline.
        # Rule of thumb: set to ~2× max_positions so the LLM has enough to choose from.
        "pre_analysis_cap": 50,
        # Momentum (price strength) vs Quality (financial health) blend
        "momentum_weight": 0.5,
        "quality_weight": 0.5,
        # Parallel workers for screener data fetching
        "screener_max_workers": 10,
        # Seconds between yfinance requests (gentle rate limiting)
        "screener_request_delay": 0.1,
        # Parallel workers for per-ticker LLM analysis (Step 2).
        # Each worker runs one full TradingAgentsGraph pipeline concurrently.
        # 3 is a safe default — raise to 5 if your API tier allows higher RPM.
        "max_analysis_workers": 3,

        # --- Portfolio Construction ---
        # Hard cap on final portfolio holdings — the portfolio will never exceed this
        # regardless of how many tickers were analysed.
        "max_positions": 30,      # Maximum number of holdings
        "min_weight": 0.02,       # Minimum position size (2%)
        "max_weight": 0.15,       # Maximum position size (15%)
        # Minimum agent rating to be considered investable: "Hold", "Overweight", or "Buy"
        "min_rating": "Hold",

        # --- Rebalancing ---
        # Day of month for scheduled monthly rebalance (1 = first of month)
        "rebalance_day": 1,
        # Relative drift threshold to trigger an intra-month rebalance
        # |current_w - target_w| / target_w > drift_threshold → flag for rebalance
        "drift_threshold": 0.25,

        # --- Outputs ---
        # Directory for portfolio Excel + Markdown outputs
        # Defaults to <results_dir>/portfolio if not set
        "output_dir": None,
    },

    # Benchmark for alpha calculation in the reflection layer.
    # ``benchmark_ticker`` (when set) overrides the suffix map for all
    # tickers; leave it None to use ``benchmark_map`` for auto-detection
    # based on the ticker's exchange suffix. SPY remains the US default
    # so the reflection label keeps reading "Alpha vs SPY" for US tickers
    # while non-US tickers get their regional index automatically.
    "benchmark_ticker": None,
    "benchmark_map": {
        ".NS":  "^NSEI",       # NSE India (Nifty 50)
        ".BO":  "^BSESN",      # BSE India (Sensex)
        ".T":   "^N225",       # Tokyo (Nikkei 225)
        ".HK":  "^HSI",        # Hong Kong (Hang Seng)
        ".L":   "^FTSE",       # London (FTSE 100)
        ".TO":  "^GSPTSE",     # Toronto (TSX Composite)
        ".AX":  "^AXJO",       # Australia (ASX 200)
        ".SS":  "000001.SS",   # Shanghai (SSE Composite)
        ".SZ":  "399001.SZ",   # Shenzhen (SZSE Component)
        "":     "SPY",         # default for US-listed tickers (no suffix)
    },

    # -----------------------------------------------------------------------
    # Stock-picking research terminal
    # -----------------------------------------------------------------------
    # ``terminal_mode`` "research" is the product default. "trading_desk"
    # keeps the historical per-name graph shape when the agent flags below
    # are also flipped back on. A config that omits the key is still
    # research unless TERMINAL_MODE or OASIS_TERMINAL_MODE pins the process.
    # "desk" is the alias for "trading_desk" (the live Render desk).
    "terminal_mode": _process_terminal_mode(),
    # Desk agents (trader, risk debators, and the rest of DESK_AGENTS) raise
    # unless this is true or terminal_mode is "trading_desk".
    "allow_trading_agents": False,
    # Master list for the numeric screen and the batch portfolio manager.
    "universe_file": os.path.join(_REPO_ROOT, "config", "universe.csv"),
    # Analyst pod for a research run when the caller passes the historical
    # (market, social, news, fundamentals) default. Sentiment and Market
    # stay in the repo; their responsibilities are folded into News.
    "research_analysts": ["fundamentals", "valuation", "news"],

    # One boolean per agent. False skips that node's graph path (or, for
    # agents with no in-repo runtime, the dispatcher). The modules stay.
    "agents": {
        # Research pod and the batch decision path — on.
        "fundamentals_analyst": True,
        "valuation_analyst": True,
        "news_analyst": True,
        "bull_researcher": True,
        "bear_researcher": True,
        "research_manager": True,
        # Quant HMM stays available, but only as the batch cash overlay.
        # ``quant_hmm.run_per_ticker`` keeps it off the per-name graph.
        "quantitative_analyst": True,
        # Entry timing in the execution handoff, not the research pod.
        "market_technician": True,
        # Batch portfolio manager. The per-name LLM node is attached only
        # when a trading-desk upstream agent is switched back on.
        "portfolio_manager": True,
        # Folded into News. Standalone modules remain.
        "sentiment_analyst": False,
        "market_analyst": False,
        # Trading desk — off. Flip to true to put the node back on the graph.
        "trader": False,
        "aggressive_debator": False,
        "conservative_debator": False,
        "neutral_debator": False,
        "head_of_trader_desk": False,
        "parallel_analyst_manager": False,
        "desk_group_chats": False,
    },

    # Shared by every agent. Retries count toward the timeout and the cost
    # budget. Identical tool calls are a logic loop and are not retried.
    "agent_guardrails": {
        "max_tool_calls": 10,
        "news_max_tool_calls": 15,
        "max_identical_tool_calls": 3,
        "timeout_s": 180,
        "valuation_timeout_s": 300,
        "research_manager_timeout_s": 300,
        "cost_budget_usd": 2.0,
        # Reservation for an attempt that returns no usage payload. A successful
        # response uses usage.cost, or tokens times the pinned model price.
        "usd_per_attempt": 0.0,
        "token_budget": 250000,
    },

    # Trading-desk re-entry triggers. Not the analyst tool-call cycle.
    "loops": {
        "outer": False,
        "middle": False,
        "inner": False,
    },

    # T+5 / T+20 outcome grading into TradingMemoryLog.
    "memory_feedback": {
        "t5_t20_grading": False,
        "grading_horizons": [5, 20],
    },

    # News absorbs the standalone Sentiment and Market analyst briefs.
    "news_fold_in": {
        "absorb_sentiment": True,
        "absorb_market": True,
    },

    # Batch cash overlay. ``enforce_ready_gate`` is the overlay's own READY
    # switch and defaults off: SPY/QQQ stay NOT READY under the stride floor
    # because most strides are SIDEWAYS. ``per_ticker_ready_gate`` is the
    # individual-name switch and also defaults off; the check itself stays
    # in ``regime_tools._reco_bias``.
    "quant_hmm": {
        "mode": "cash_overlay",
        "benchmark": "SPY",
        "benchmarks": ["SPY", "QQQ"],
        "run_per_ticker": False,
        "enforce_ready_gate": False,
        "per_ticker_ready_gate": False,
        # Proposals until backtested. The overlay payload repeats
        # cash_targets_status so a consumer cannot treat these weights as
        # a validated cash policy.
        "cash_targets_status": "proposal_until_backtested",
        "cash_targets": {
            "BULL": 0.05,
            "SIDEWAYS": 0.15,
            "BEAR": 0.35,
        },
        "default_cash_target": 0.15,
    },

    # Three-tier research lane. Tier 0 is the code screen. Tier 2 takes
    # the top N passers in each sector plus materiality and catalyst hits.
    "research_pipeline": {
        "tier2_top_n_per_sector": 3,
        "concurrency": 8,
        "catalyst_window_days": 30,
        "materiality_score_delta": 0.05,
        "materiality_roic_delta": 0.02,
        "materiality_fcf_delta": 0.01,
        "materiality_leverage_delta": 0.25,
        "materiality_price_pct": 0.08,
    },

    # Quality gates. FCF yield is computed (net of SBC) for ranking only
    # and is not a hard cut. No LLM.
    "numeric_screen": {
        "enabled": True,
        "vendor": "eodhd",
        "min_fcf_conversion": 0.70,
        "min_roic": 0.10,
        "max_net_debt_to_ebitda": 3.0,
        "revisit_days": 90,
        "catalyst_baskets": ["basket_2", "fda"],
        # Catalyst names skip the FCF quality gates, not ROIC or leverage.
        "catalyst_skip_metrics": ["sbc_adjusted_fcf", "fcf_conversion"],
        "sector_overrides": {
            "financials": {
                # ROTCE is the hard gate. Missing CET1 is memo-required.
                # A reported CET1 below 10% still fails. Rich P/TBV stays a
                # pass but is left out of the new-buy rank.
                "skip": ["sbc_adjusted_fcf", "fcf_conversion", "roic", "net_debt_to_ebitda"],
                "min_rotce": 0.13,
                "min_cet1": 0.10,
                "cost_of_equity": 0.11,
                "growth": 0.04,
                "loan_deposit_spread": 0.05,
            },
            "utilities": {
                # rate_base_growth is the 3-year CAGR of PP&E net.
                # eps_growth is the 3-year CAGR of diluted EPS.
                # ffo_to_debt replaces the 5.5x net-debt cap.
                "skip": ["sbc_adjusted_fcf", "fcf_conversion", "roic", "net_debt_to_ebitda"],
                "min_rate_base_growth": 0.03,
                "min_eps_growth": 0.03,
                "min_ffo_to_debt": 0.12,
            },
            "reits": {
                # FFO proxy yield and 3-year FFO/share growth. Cap is 6.5.
                "skip": ["sbc_adjusted_fcf", "fcf_conversion", "roic"],
                "min_ffo_proxy_yield": 0.04,
                "min_ffo_per_share_growth_3y": 0.0,
                "max_net_debt_to_ebitda": 6.5,
            },
            "midstream": {
                # Distribution cover replaces FCF conversion.
                "skip": ["fcf_conversion"],
                "min_ocf_to_dividends": 1.5,
                "max_net_debt_to_ebitda": 4.5,
            },
            "commodities": {
                "royalty_only": True,
            },
        },
    },

    "fact_check": {
        "enabled": True,
        "relative_tolerance": 0.05,
        "absolute_tolerance": 0.005,
        "block_on_mismatch": True,
    },

    "batch_pm": {
        "enabled": True,
        "max_names_per_cluster": 2,
        "correlation_cap": 0.8,
        "speculative_sleeve_cap": 0.25,
        "min_rating": "Overweight",
    },

    "execution": {
        "enabled": True,
        "require_user_approval": True,
        "ibkr_approve_then_send": True,
        "max_name_weight": 0.08,
        "max_names": 15,
        # Technician is the handoff timing step, not a research-pod analyst.
        "include_technician_in_research_graph": False,
    },

    "thesis_tracker": {
        "enabled": True,
        "quarterly_kill_check": True,
        "review_after_days": 365,
        "rejected_log_path": os.path.join(_TRADINGAGENTS_HOME, "memory", "rejected_names.jsonl"),
    },

    "schedules": {
        "on_demand": {
            "enabled": True,
            "cadence": "on_demand",
            "use_llm": True,
            "cron": None,
            "timezone": "America/New_York",
            "description": "When a name is added",
            "steps": [
                "numeric_screen",
                "analyst_memos",
                "fact_check",
                "batch_pm_ranked_buy_list",
            ],
        },
        "daily_code_only_reprice": {
            "enabled": True,
            "cadence": "daily",
            "use_llm": False,
            "cron": "0 6 * * *",
            "timezone": "America/New_York",
            "buy_fcf_yield_threshold": 0.05,
            "description": "Code-only FCF reprice and threshold or kill-criterion flags",
            "steps": [
                "reprice_fcf_yields",
                "flag_buy_threshold",
                "flag_triggered_kill_criteria",
            ],
        },
        "daily_tier0_code_screen": {
            "enabled": True,
            "cadence": "daily",
            "use_llm": False,
            "cron": "0 6 * * *",
            "timezone": "America/Los_Angeles",
            "times": ["06:00"],
            "description": (
                "Daily 06:00 America/Los_Angeles. Deterministic Tier 0 code "
                "screen only. No LLM."
            ),
            "steps": ["tier0_code_screen"],
        },
        "event_driven_memo": {
            "enabled": True,
            "cadence": "event",
            "use_llm": True,
            "cron": None,
            "timezone": "America/New_York",
            "description": (
                "New LLM memo only when a Holding or Candidate reports earnings "
                "or has a dated catalyst"
            ),
            "steps": ["llm_memo_for_event"],
        },
        "weekly_monday_preopen": {
            "enabled": True,
            "cadence": "weekly",
            "cron": "30 8 * * 1",
            "timezone": "America/New_York",
            "weekday": 0,
            "description": "Monday 08:30 America/New_York, before the 09:30 open",
            "steps": [
                "reprice_fcf_yields",
                "flag_triggered_kill_criteria",
                "refresh_catalysts_30d",
            ],
        },
        "quarterly_post_earnings_13f": {
            "enabled": True,
            "cadence": "quarterly",
            "cron": "30 8 20-26 2,5,8,11 1",
            "timezone": "America/New_York",
            "months": [2, 5, 8, 11],
            "day": 20,
            "weekday": 0,
            "description": (
                "First Monday on or after the 20th of Feb, May, Aug, and Nov, "
                "after earnings and 13F season"
            ),
            "steps": [
                "full_rescreen",
                "memos_for_new_candidates",
            ],
        },
        "research_weekly": {
            "enabled": True,
            "cadence": "weekly",
            "use_llm": True,
            "timezone": "America/Los_Angeles",
            "weekday": 0,
            "times": ["03:00"],
            "cron": "0 3 * * 1",
            "concurrency": 8,
            "description": (
                "Monday 03:00 America/Los_Angeles, on Friday's closes and before "
                "the Monday 05:30 desk run. Tier 0 code screen, "
                "Tier 1 Flash triage, Tier 2 promotion."
            ),
            "steps": [
                "tier0_code_screen",
                "tier1_flash_triage",
                "tier2_promote",
            ],
        },
        "midweek_tier2_triggers": {
            "enabled": True,
            "cadence": "midweek",
            "use_llm": True,
            "trigger_only": True,
            "timezone": "America/Los_Angeles",
            "weekday": 2,
            "times": ["18:00"],
            "cron": "0 18 * * 3",
            "price_drop_pct": 0.10,
            "catalyst_window_days": 7,
            "description": (
                "Wednesday 18:00 America/Los_Angeles. Tier 2 only for tickers "
                "with a new 10-K/10-Q, a >=10% weekly price drop, or a Basket 2 "
                "catalyst within 7 days. Zero LLM calls when none trigger."
            ),
            "steps": [
                "evaluate_midweek_triggers",
                "tier2_triggered_only",
            ],
        },
        "research_nightly": {
            "enabled": False,
            "cadence": "nightly",
            "use_llm": True,
            "timezone": "America/Los_Angeles",
            "times": ["00:30"],
            "cron": "30 0 * * *",
            "concurrency": 8,
            "description": (
                "DISABLED. Former 00:30 America/Los_Angeles nightly clock. "
                "Tier 0 code screen, Tier 1 Flash triage, Tier 2 promotion. "
                "Re-enable by setting enabled: true."
            ),
            "steps": [
                "tier0_code_screen",
                "tier1_flash_triage",
                "tier2_promote",
            ],
        },
        "trading_desk_weekly": {
            "enabled": True,
            "requires_trading_desk": True,
            "cadence": "weekly",
            "use_llm": True,
            "timezone": "America/Los_Angeles",
            "weekday": 0,
            "times": ["05:30"],
            "cron": "30 5 * * 1",
            "description": (
                "Monday 05:30 America/Los_Angeles trading-desk pass. "
                "Requires an explicit trading-desk opt-in."
            ),
            "steps": ["trading_desk_llm_pass"],
        },
        "trading_desk_on_demand": {
            "enabled": True,
            "requires_trading_desk": True,
            "cadence": "on_demand",
            "use_llm": True,
            "cron": None,
            "timezone": "America/Los_Angeles",
            "description": (
                "On-demand trading-desk pass. Requires an explicit "
                "trading-desk opt-in. No clock."
            ),
            "steps": ["trading_desk_llm_pass"],
        },
        "trading_desk_twice_daily": {
            "enabled": False,
            "requires_trading_desk": True,
            "cadence": "twice_daily",
            "use_llm": True,
            "timezone": "America/Los_Angeles",
            "times": ["05:30", "12:30"],
            "cron": ["30 5 * * 1-5", "30 12 * * 1-5"],
            "description": (
                "DISABLED. Former 5:30 AM PT pre-open and 12:30 PM PT early "
                "afternoon clocks. Re-enable by setting enabled: true."
            ),
            "steps": ["trading_desk_llm_pass"],
        },
    },
})
