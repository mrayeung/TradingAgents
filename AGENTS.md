# AGENTS.md — read this first

Brief for any coding agent (Grok, Cursor, Claude) working in this repo.
Read it once per session instead of re-exploring the tree. If something here
is out of date, fix this file in the same PR.

## What this repo is

A fork of TradingAgents turned into a **stock-picking research terminal**
(primary) with an optional **trading desk** lane. Focus: quality companies
with real free cash flow, a moat, and sensible debt, screened sector by
sector. It is not a quant/HFT system.

## Hard rules

1. **Never push to `main`.** Work on a feature branch and open a PR. The
   owner merges.
2. **Disable, don't delete.** Turn agents and code paths off with flags.
   Don't remove modules, agents, or files the owner didn't ask you to
   remove. Ask before deleting even scratch files outside the repo.
3. **This repo is public.** Never commit secrets, API keys, `.env` files,
   run output, logs, or routing caches. Output and caches live outside the
   repo (`~/tradingagents/...`). If a key ever shows up in a log or in git
   history, say so: it must be rotated.
4. **Never enter or ask for credentials in chat.** Keys come from the
   environment or the agent's vault.
5. **Voice and any chat interface are read-only.** Nothing places, approves,
   or changes a trade except the owner.
6. **Prove no regressions.** Any screen change must report outcome diffs vs
   `main` on the shared names (target: 0 unexplained diffs).

## Token budget: how to report

The owner pays per token. Keep it lean.

- **Reply with one summary table plus exceptions.** Don't paste full name
  lists, logs, or diffs unless asked. Put long output in a file outside the
  repo and give the path.
- **Don't watch long runs in chat.** Start the script, let it write a
  summary JSON, and read only the summary when it finishes.
- **One task per session.** Start a fresh session for a new task, using
  this file plus a 3–5 line brief (goal, branch, files).
- Mechanical edits (universe rows, allowlist entries, ticker renames) may
  arrive as ready-made commits from Claude on a branch. Review and merge;
  don't redo them.

## Layout (the parts that matter)

| Path | What it is |
|---|---|
| `config/universe.csv` | Stock universe: `ticker,tab,cluster,status,basket`. Source of truth for what gets screened. |
| `config/etf_universe.csv` | Index and country ETFs. |
| `config/sector_debt_rules.yaml` | Debt policy: dated zero-debt allowlist, `manual_debt_override`, thresholds. |
| `config/sector_kpis.yaml` | Sector-specific KPIs and the tab/cluster → KPI-group map. |
| `config/agent_models.yaml` | Per-agent model routing (enabled by `TRADINGAGENTS_AGENT_MODELS`). |
| `tradingagents/research/numeric_screen.py` | Tier 0 code screen (no LLM). |
| `tradingagents/research/tiers.py` | Tier 0 → Tier 1 → Tier 2. With v2 results, DCF names promote on the rating gate (`DCF v2` tab) and non-DCF names keep the old top-N ranking on `Non-DCF`. Without v2, top 3 per tab. |
| `tradingagents/research/universe.py` | Universe loading, tab → screen-sector mapping, royalty and lease rules. |
| `tradingagents/research/sector_debt.py`, `sector_kpis.py` | Debt rules and sector KPI resolution. |
| `tradingagents/research/flags.py` | Terminal mode, which agents run in which lane. |
| `tradingagents/llm_clients/agent_models.py` | Per-agent LLM factory. |
| `tradingagents/llm_clients/openrouter_routing.py` | Daily OpenRouter host selection. |
| `desk_server/` | FastAPI server: `/research/*` endpoints (screen, batch, schedules). |
| `cli/main.py` | CLI (`analyze`, `portfolio`). |
| `scripts/run_weekly_screen.sh` | Mac mini weekly screen. Sets `TRADINGAGENTS_VALUATION_V2=all` for that process only. See `docs/WEEKLY_MAC_MINI.md`. |

## Two lanes

Set by `TERMINAL_MODE` (`research` is the default; `trading_desk` alias `desk`).

- **Research** (weekly Monday 03:00 PT on Friday's closes, finishing before the
  05:30 desk run; concurrency 8). Analyst pod:
  fundamentals, valuation, news → bull/bear → research manager → portfolio
  manager as batch ranker. Trader and risk debators are **off**. The former
  nightly 00:30 PT clock stays in config as `research_nightly` with
  `enabled: false`. Daily Tier 0 is the code screen only (no LLM). Mid-week
  Tier 2 runs only for tickers with a new 10-K/10-Q, a ≥10% weekly price
  drop, or a Basket 2 catalyst within 7 days.
- **Trading desk** (weekly Monday 05:30 PT, plus on-demand, on the Mac mini
  for now). Adds market analyst, market technician, trader, three risk
  debators, and the portfolio manager. Turning desk agents on without
  opting in raises `TradingDeskOptInError`. The former daily 05:30 and
  12:30 PT clocks stay in config as `trading_desk_twice_daily` with
  `enabled: false`.

## Models (OpenRouter, Zero Data Retention required)

- quick: `deepseek/deepseek-v4.1-flash-1214`, reasoning off
- debate: same Flash model, reasoning low
- deep: `deepseek/deepseek-v4-pro-0813`, reasoning high (off on the desk lane)
- portfolio_manager: `google/gemini-4-neon-20261118`, fallback
  `openai/gpt-6.2-sol-20261117`

Host routing: ZDR only, no int4/fp4/fp6 quantization, uptime ≥99%, speed in
the top 25%, then cheapest. Switch hosts only when ≥10% cheaper. Cache:
`~/tradingagents/cache/openrouter_routing.json`.

## Guardrails (all agents, keep them)

At most 10 tool calls per agent (News Analyst: 15, with identical search
queries deduplicated); stop after 3 identical calls; per-agent
timeouts (Valuation Analyst: 300s; Research Manager: 300s) and cost budgets based on the real `usage.cost`. When a cap trips,
run a final write turn with no tools. Retry only on 429/5xx/timeouts
(1/2/4/8 s with jitter, at most 4 tries); never on 400/401/402/403/404.
Circuit breaker on repeated failures.

## Screen rules (owner-approved; don't change without asking)

- **Outcomes:** pass / fail / review / data_gap / excluded / not_investable /
  manual_coverage.
- **Merge gate:** data-gap rate under 15%, measured on 10-K filers that are
  eligible for the screen.
- **Debt is judged by sector:**
  - Zero debt is a positive only in **tech**.
  - Every other sector needs explicit zero debt in the filing or an entry on
    the dated allowlist.
  - Financials and utilities always carry debt: no corporate leverage test.
  - Industrials, healthcare and staples normally carry debt. Some debt is
    good; excessive debt is not.
  - `exchanges_data` (`SPGI`, `MCO`, `MSCI`, `FDS`, `ICE`, `CME`, `NDAQ`,
    `HLI`): ND/EBITDA ≤3.0x passes; 3.0–3.5x is `review` only when lower
    than the prior year; above 3.5x, or 3.0–3.5x rising/flat/no prior year,
    fails.
- **Debt quality:** ROIC minus after-tax cost of debt. Flags:
  debt-funded payouts (3 years), maturity wall, leverage creep, implausibly
  low implied rate, discontinued debt line.
- **Midstream:** ROIC ≥7%, ND/EBITDA ≤4.5x, self-funding ≥0. Midstream,
  utilities, telecom and REITs use EBITDA/interest ≥3x.
- **LPs that issue K-1s** (ET, MPLX): `not_investable`.
- **Foreign 20-F/40-F filers:** `manual_coverage`.
- **Profitability:** ROIC on operating capital when equity is negative;
  ROIC capped at 100% for ranking only. 3-year FCF conversion; when net
  income ≤0, fall back to SBC-adjusted FCF margin ≥10%.
- **Stale sector KPIs** are informational only. They must never turn a pass
  into a data_gap.
- **Royalty clusters** (text contains "royalt"): capex is ordinary PP&E
  (or successor real estate). Acquisitions of royalty, stream, mineral,
  real-estate, and intangible interests are excluded from capex and from
  the FCF ratio. The gate is the 3-year sum of that SBC-adjusted FCF over
  the sum of revenue, minimum 40%. ROIC ≥ 6%. ND/EBITDA ≤ 2.0x. No
  FCF-conversion penalty.

## Universe conventions

- **Tabs:** Healthcare, Catalysts, Financials, Industrials, Technology,
  Staples, Discretionary, Utilities, Energy, Commodities, Real Estate,
  Nuclear & Rare Earth.
- **Basket 1** is quality (screened). **Basket 2** is speculative, e.g.
  FDA catalysts.
- **Use an existing cluster label** whenever one fits, so every row
  resolves to a KPI group. A new label needs an entry in
  `config/sector_kpis.yaml`.
- **Tests don't pin the universe size.** They check for duplicates and
  that every cluster is mapped. Snapshot counts per screen sector do
  change when rows are added; update them in the same commit.

## Data feeds (environment variables)

- `EODHD_API_KEY`: prices. A 402 means the quota is used up; it resets at
  00:00 UTC (4 PM PT).
- `FRED_API_KEY`, `FINNHUB_API_KEY`, `OPENROUTER_API_KEY`.
- `SEC_USER_AGENT`: required for EDGAR companyfacts.
- yfinance is the fallback. Always tag `price_source`.
- Feed responses are cached daily.

## Tests

- `python -m pytest -q tests/test_research_terminal.py tests/test_sector_kpis.py`
  covers the fast core.
- The offline end-to-end graph test uses a fake LLM and needs no keys.
- Known pre-existing failures (not yours to fix unless asked):
  `test_cli_no_console` (×2), `test_dataflows_config`, `test_env_overrides`,
  `test_llm_max_tokens` (×2).

## Open follow-ups

- **NVR:** resolved. OperatingIncomeLoss is absent. EBIT is domestic pretax
  plus InterestPaidNet. The FY2025 manual debt override stays.
- **PCAR:** on `captive_finance_tickers`, not allowlisted. No current
  borrowings stock (finance lease $0.9m) against FY2025 InterestPaid of
  $693m and about $3b of long-term debt issued/repaid. Captive debt is not
  separable. That partial tag is not a data gap; the name is screened on
  the tagged stock, the same way CAT is.
- **ALNY:** royalty liability needs a manual debt entry.
- **Commodities and Real Estate:** 0 Tier 1 passers is suspect. Check that
  royalties are handled and that REITs are screened on FFO/AFFO.
- **Allowlist added 2026-12-18:** TPL, WSM, BMI, USLM. GGG (small bank debt) and ERIE (financials) not needed.
- **KPI groups to fix:** HLI now resolves to `exchanges_data` (corporate
  ROIC / FCF / debt, not bank ROTCE). ERIE resolves to `insurers`, but it
  earns a management fee and takes no underwriting risk.
- **Clusters to split:** storage (WDC, STX, SNDK, P) is currently mapped to
  `semis`; give it its own cluster.
- **Valuation v2:** see `docs/VALUATION_V2_SPEC.md`. Phase 1a, 1b-1
  calibration (measured beta, 5-year ROIC-persistence buckets, temporary-
  slump g1 guard, LTL through-cycle routing), 1b-2 market anchors
  (historical P/FCF band, Durable-only 70/30 blend, reverse DCF) and 1b-3
  known gaps (serial-acquirer FCFF charge, growth capex above D&A,
  unrestricted cash) live in `tradingagents/research/valuation_v2.py`, off
  unless `TRADINGAGENTS_VALUATION_V2` is set (a ticker list or `all`).
  Pilot: EME, INTU, MTD, COKE, WSM, WMB, SPGI, FIX. Later 1b PRs (AI
  schema) and Phase 2 come later; don't start them without the owner.
  General-rules follow-up (still flag-off): LNG/energy-infrastructure and
  deposit/lending balance sheets stay `not_eligible`; memory, storage,
  refiners, and oil services use through-cycle; share-count, split, and
  non-USD listing units are checked before a per-share value is written.
  The live `run_group_valuation` hook stamps cluster, refuses a DCF when
  usable history is under 7 years, and the SEC loader merges a predecessor
  CIK when the ticker map points at a sparse successor.
  General rules now in the engine, still flag-off in the repo: g1 is capped
  at TTM revenue growth + 3pp when that TTM growth (last 4 quarters over the
  prior 4, or latest annual YoY if 8 clean quarters are missing) is at least
  3pp under the 3–5y figure (`g1_deceleration_capped`; the temporary-slump
  guard is not overridden);
  fed funds is the FRED target range (`DFEDTARL`/`DFEDTARU`) plus `EFFR`
  (fallback `DFF`), and a live cache refreshes after an FOMC statement;
  the Research Manager prompt includes the v2 rating and verified facts
  when a v2 result is on the run; Tier 2 promotes DCF Buys, Accumulates,
  and Holds within 5pp of `Policy.accumulate_mos`, and puts non-DCF names
  on a `Non-DCF` tab with the old ranking. The weekly runner is
  `scripts/run_weekly_screen.sh`.
