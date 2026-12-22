# Valuation v2 — spec (pilot, behind a flag)

Status (2026-12-22): Phase 1 (1a through 1b-3) is built and merged. The
code default stays **off**; the weekly Mac mini run sets
`TRADINGAGENTS_VALUATION_V2=all` from 2026-12-28 (PR #27). 1b-4 and Phase 2
are not built.

## Why

The 2026-12-18 research trial gave 0 Buy and showed quality compounders as
50–120% "overvalued" (FIX −124%, MTD −92%, COKE −95%). Root causes in
`run_group_valuation` / `_dcf_scenarios`:

1. Every DCF company is valued as `FCF0 / (WACC − 3%)`: 3% growth forever from
   today. A 15–20% grower is valued like a utility.
2. WACC is fixed at 7/9/11% for every company: a 2x value spread before any
   judgment.
3. The cash flow is levered (after interest) but is treated like firm cash
   flow; net cash/debt is not bridged.
4. The Valuation Analyst and Research Manager then pick fair value and the
   rating freely, so similar companies get inconsistent answers.

## Design: three layers

- **Layer 1, code:** a router picks the valuation engine by KPI group (as now:
  `framework_id`). Each engine is deterministic and reproducible.
- **Layer 2, inputs:** company-specific numbers from SEC filings and prices.
- **Layer 3, AI:** agents output bounded JSON parameters with citations.
  **They never output a fair-value dollar figure or a rating.**

## Status by phase

| Phase | Scope | Status |
|---|---|---|
| **1a** | Two-stage FCFF DCF (own growth, linear fade, Gordon TV), EV-to-equity bridge, ratings by rule, exclusions, flag + pilot hook. Market beta 1.0 for everyone; fade bucket from current ROIC. | **Built** (`tradingagents/research/valuation_v2.py`), off by default |
| **1b-1** | Measured beta, 5-year ROIC-persistence buckets, temporary-slump g1 guard, LTL through-cycle | **Built**, off by default |
| **1b-2** | Historical P/FCF band (10y / ≥7y), Durable-only 70/30 blend, reverse DCF, reverse-DCF Avoid | **Built**, off by default |
| **1b-3** | Serial-acquirer FCFF0 charge, growth capex when g1 > gT, unrestricted cash only; midstream stays on v1 | **Built**, off by default |
| **General rules** | LNG/energy infrastructure not eligible; memory, storage, refiners and oilfield services through-cycle; lending balance sheets not eligible; share-count unit fixes; Tier 0 newest-tag and biotech cash-runway fixes; <7y history → `not_valued` (PR #26) | **Built** |
| **Deceleration + pipeline** | TTM g1 deceleration cap (3pp gap, see 1a.3 below); fed funds refreshed after each FOMC; Research Manager receives the code rating and verified facts; Tier 2 gate; weekly Mac mini run (PR #27) | **Built** |
| **1b-4** | Value-driver TV, bounded AI JSON schema (bucket ±1, Δg ±2pp, DCF weight), working-capital smoothing, spectrum adjustments | Later |
| **2** | Non-DCF engines and sub-sector splits listed below | Later |

### Phase 1a.1 fixes (after the 2026-12-18 pilot)

- Operating leases are removed from debt in the bridge when the screen
  included them (WSM showed −$437M "net debt" that was 100% leases).
- Growth is measured per share (strips stock-funded deals: SPGI/IHS Markit,
  INTU/Credit Karma) over 3 and 5 years; when the windows differ by >5pp,
  the lower is used (pandemic peaks, inflation-era pricing).
- Midstream (`dcf_distributable`) stays on v1 until Phase 2 (WMB came out
  at $7 vs $72). 1b-3 does not route midstream back to v2.
- **Recommended, pending owner sign-off:** the `industrials` group uses the standard fade in v2,
  not through-cycle. Pilot: EME −0.4% MoS standard vs −47% through-cycle;
  FIX still Avoid either way. Covers EME, FIX, GGG, VRT, aggregates and
  industrial gases. Through-cycle stays for semis, refiners, oilfield
  services, airlines and other true cyclicals.

### Phase 1a.2 fixes (after the 2026-12-19 rerun)

- g1 uses **revenue per share only**, not FCFF. In the rerun, FCFF/share
  growth from a margin-expansion phase was extrapolated for 7 years
  (COKE 20% cap, EME 16%, FIX 45% on 3y). FCFF now grows with revenue at
  today's margin.
- Share history is **split-adjusted** with the screen's own rule
  (`share_basis.adjust_share_count`, split history from the price source).
  Unadjusted counts broke per-share growth around WSM's 2-for-1 (2024) and
  COKE's 10-for-1 (2025).

### Phase 1a.3 fixes (after the 2026-12-19 09:47 rerun)

- g1 = the **lower of total and per-share revenue growth** (per window).
  FCFF is a whole-firm cash flow; per-share growth counted COKE's 2024
  buyback as growth, while total growth counts stock-funded deals.
- When TTM revenue growth (sum of the last 4 fiscal quarters / sum of the
  prior 4 − 1, from 10-Q/10-K companyfacts, with YTD amounts turned into
  quarters and Q4 = FY − 9M) is at least 3pp below that 3–5y figure, g1 is
  capped at `max(0, TTM + 3pp)` and flagged `g1_deceleration_capped`.
  Per share uses the average quarterly diluted count on those same ends
  and the lower of total and per-share wins, matching g1. Fewer than 8
  clean quarters falls back to the latest annual YoY with the same 3pp
  rule. The temporary-slump guard is not overridden.
- The default bucket is capped at **Medium** until 1b measures ROIC
  persistence (7 of 8 pilot names had been Durable). The bull case can
  still step up to Durable.

**Frozen 2026-12-20 at 1a.3** (pilot rerun on `8b6dade9`): every pilot
result is explainable from its inputs. EME Hold (+8.7%), INTU Buy (+48%),
MTD Avoid, COKE Avoid, WSM Avoid (0% growth after the post-pandemic
decline), SPGI Trim, FIX Avoid, WMB not eligible. No rule changes in
response to these 8 names from here on.

**Out-of-sample test** (names never in the pilot): V, COST, ADP, CPRT, ODFL,
MSFT, ZTS, CTAS, ROP, FDS. Three probe known 1b gaps and are expected to
look off: MSFT (AI capex in FCFF), ROP (serial acquirer), ADP (client
funds in cash). Record those as 1b evidence; don't patch them in 1a.

**Freeze plan (as written before the freeze):** after 1a.3, at most one or two more iterations, then freeze
the rules and test them on 10 names that were never in the pilot. Fixes
after the freeze must be general rules, never ticker-specific.

### Out-of-sample result (2026-12-20) and the Phase 1b build plan

The 10-name test (V, COST, ADP, CPRT, ODFL, MSFT, ZTS, CTAS, ROP, FDS)
**passed on mechanics** (10/10 first try, no NaN, splits and leases right)
and **failed on calibration**: 7 of 10 came out Avoid, including V, COST,
CTAS and MSFT, the most durable compounders in the market. Three
conservative settings stack: WACC ~10% for every name (β 1.0), a 5-year
high-growth cap (no Durable), and "take the lower window" locking in
temporary slumps (ODFL, WSM). Known gaps behaved as predicted: ROP's
acquisition spend is not charged to FCFF, MSFT's AI capex is treated as
maintenance, and ADP's client funds sit in cash. **v2 stays off.**

Build 1b as four PRs, in this order. Each one: build with the flag off,
rerun all 18 test names (the 8 pilot names plus the 10 out-of-sample),
freeze, then move on. Rules are general only.

1. **1b-1 Calibration** (largest effect):
   - Measured beta: 5 years of monthly returns vs SPY, Blume-adjusted,
     clamped 0.70–1.50.
   - ROIC-persistence buckets: Durable if ROIC ≥ 15% in each of the last
     5 years; Medium if ROIC > WACC in at least 4 of 5; otherwise Short.
   - Temporary-slump guard: if the 3-year CAGR is negative while the
     5- and 10-year CAGRs are positive, use the 10-year CAGR.
   - Route LTL trucking (ODFL) to the through-cycle path.
2. **1b-2 Market anchors:**
   - The historical P/FCF band over 10 years, or the longest available
     history of at least 7 valid years. `band_value = median P/FCF ×
     current equity FCF per share`. Fewer than 7 valid years → DCF-only
     (`pfcf_band_insufficient_history`).
   - Blend is **Durable-only**: `0.70 × DCF + 0.30 × band_value` on bear,
     base and bull, holding `band_value` constant. Medium and Short stay
     100% DCF (`dcf_weight = 1.0`).
   - Reverse DCF solves implied base `g1` over `[-10%, +60%]`.
   - Reverse-DCF Avoid: base MoS < −20%, **or** (base MoS < 0 **and**
     implied g1 > `best_10y_rev_cagr + 5pp`). `best_10y_rev_cagr` is the
     maximum `min(total, per-share)` revenue CAGR over the trailing 3y, 5y
     and long (10y, or longest ≥7y) windows. Single-year windows are excluded.
3. **1b-3 Known gaps:**
   - Serial acquirers: charge the 5-year average acquisition spend to
     FCFF (ROP, CWST, ACN).
   - Capex above D&A is growth capex: brings MSFT, the hyperscalers and
     midstream (WMB) back in.
   - Unrestricted cash only: client funds, clearing deposits, settlement
     and broker cash out (ADP, CME, ICE, PYPL, HOOD).

**1b-3 implementation (this PR):**

- **Serial acquirer.** Cash acquisitions are
  `PaymentsToAcquireBusinessesNetOfCashAcquired`, then
  `PaymentsToAcquireBusinessesGross`,
  `PaymentsToAcquireBusinessesAndInterestInAffiliates`, and
  `PaymentsToAcquireBusinesses` for years the primary tag does not cover.
  The rule fires only when all three hold: five years of FCFF history;
  5-year acquisition spend > 25% of cumulative FCFF; and acquisitions
  above 10% of that year's FCFF in at least 4 of those 5 years. A single
  large deal (ICE / Black Knight) does not fire. When it fires, FCFF0
  minus the 5-year average acquisition spend is the DCF starting cash
  flow, and the result is flagged `serial_acquirer`. The historical
  P/FCF band keeps reported equity FCF (`CFO − capex − SBC`) with no
  acquisition deduction. If the
  charge exceeds FCFF0, the name is `not_valued` with that reason
  (ROP and CWST on FY2025 filings: 5-year average deal spend is larger
  than FCFF).
- **Growth capex.** D&A prefers a combined cash-flow tag; if the filer
  only tags depreciation (MSFT), amortization of intangibles is added.
  The split fires only when latest capex > D&A **and** `g1 > gT`. Then
  maintenance capex is D&A and the excess is growth capex
  (`growth_capex`). If `g1 <= gT`, total capex stays in FCFF and
  `growth_capex` is not set. FCFF0 keeps the 1a normalize rule on
  reported FCFF, then adds back the matching growth-capex amount
  (latest year, or the 3-year average when that rule used the average).
  Each forecast year deducts growth capex scaled by firm growth and by
  `min(1, g_t / g1)`, so high-growth years still pay today's growth
  capex and fade years pay less when growth declines. Capex ≤ D&A
  leaves FCFF unchanged. Midstream stays `not_eligible` until Phase 2.
- **General-rules follow-up (flag still off).** LNG export and energy
  infrastructure clusters stay `not_eligible` with midstream. Memory,
  storage, refiners, and oilfield-services clusters use the through-cycle
  path. Deposit-taking or lending balance sheets (material customer
  deposits or loans versus assets) stay `not_eligible` until Phase 2;
  fee networks and software stay eligible. Cover share counts ignore
  subsidiary `LegalEntityAxis` prints, diluted counts filed in millions
  are scaled to the cover/price-source count, and non-USD filings are
  converted to the USD listing or left `not_valued`.
- **Unrestricted cash.** The v2 bridge prefers
  `CashAndCashEquivalentsAtCarryingValue` (or `Cash`, or the current
  fair-value cash disclosure when carrying-value cash is stale) for the
  latest fiscal year, even when a restricted-inclusive tag is newer.
  Restricted-cash tags are subtracted only when they are reported on that
  same balance-sheet date; a stale prior-year restricted balance is not
  reused. Client
  funds, segregated broker cash, and clearing deposits are never added.
  If only a restricted-inclusive tag is current, cash is that tag minus
  restricted cash minus client-fund cash, flagged `cash_basis_assumed`.
  Screen `cash` is unchanged. `client_funds_excluded` is set when the
  excluded amount is at least 1% of cash.
4. **1b-4 AI integration:** the bounded JSON schema (bucket ±1, Δg ±2pp,
   DCF weight 0.50–0.80, each with a citation). The Research Manager
   reports the code rating and can disagree only in writing.

**Weekly run and Tier 2 gate (PR #27).** The Mac mini runs
`scripts/run_weekly_screen.sh` (launchd `com.oasis.weekly-screen`, Mondays
03:00 PT, wake at 02:50) with v2 on. Tier 0 → Tier 1 → v2 on every DCF-framework
survivor → Tier 2 only on v2 Buy and Accumulate, plus Holds within 5pp of the
Accumulate line. Groups v2 does not value (banks, insurers, REITs, utilities,
managed care, large pharma, midstream) keep the old within-family ranking on a
separate tab. Results are written to `~/tradingagents-results/` (screens,
memos, logs, `summary.json`), never to the repo.

**First full run (2026-12-21, on PR #26/#27 rules):** 179 pass Tier 0, 178
kept by Tier 1; after the TTM cap, 20 names qualify for Tier 2. Tier 2 agents
agreed with the code on ZTS, INTU and FDS (Accumulate) and held most others at
Hold / Low conviction.

**Go/no-go after 1b:** if all 18 names are explainable, turn v2 on for every
DCF-framework name in the weekly run. (Phase 2 is still the non-DCF engines:
banks, insurers, REITs, utilities and the sub-sector splits. It is not
"turn v2 on".)

### Phase 1a: how to run the pilot

Set `TRADINGAGENTS_VALUATION_V2=EME,INTU,MTD,COKE,WSM,WMB,SPGI,FIX` (or
`all`), optionally `TRADINGAGENTS_RF` (else FRED DGS10, else 4.5%), then run
Tier 2 on those names. Each memo's valuation stage gets a "Valuation v2
(Phase 1a)" block, and the record carries `outputs.valuation_v2`. Unset the
variable and v1 is byte-identical. In 1a the agents still write their own
narrative, but the block tells them to use the code's fair value and rating.
Wiring the rating into the Research Manager's output is part of 1b.

## Phasing (keep each PR small)

- **Phase 1 (this PR):** a new engine for the DCF frameworks only (the
  `_DCF_FRAMEWORKS` set: baseline, SBC-adjusted, through-cycle, lease-adjusted,
  bookings, contracted, sum-of-parts). Also covered: reverse DCF, historical
  multiple band, rule-based ratings, and the AI parameter schema for DCF names.
  Banks, insurers, REITs, utilities, asset managers and rNPV keep their
  current engines unchanged.
- **Also kept on v1 in Phase 1, even though they use DCF frameworks today:**
  - **Pharma and biotech** (`dcf_plus_rnpv`, pharma groups): patent cliffs
    break a +2.5% terminal growth rate. Phase 2 will use terminal growth of
    0–1%, a forced Short fade when 2027–31 revenue at risk exceeds 30%, and
    rNPV for the pipeline.
  - **Managed care** (UNH, ELV, CI, HUM, CVS, CNC, MOH): cash swings with
    claim reserves and statutory capital, so these behave like insurers.
    Phase 2 will use the insurer method.
  - **Digital lenders** (SOFI, NU, AFRM): their "Fintech" cluster currently
    resolves to `payments` (baseline DCF), but loans are their inventory.
    Keep them on v1, and in phase 2 move them to the bank method (justified
    P/TBV, like SEZL already is). Fixing the cluster changes screen
    outcomes, so it needs its own PR with a diff vs `main`.
  - **Neoclouds** (CRWV, NBIS, IREN; Basket 2) currently resolve to `semis`
    (through-cycle DCF). With heavy leverage, GPU obsolescence and negative
    FCF, a DCF means nothing here. Keep them on v1; in phase 2, value them on
    EV to contracted backlog/ARR, alongside early SaaS on EV/gross profit.
  - **Captive-finance companies** (everything on `captive_finance_tickers`,
    e.g. CAT, PCAR, and DE when covered): their consolidated debt mostly
    funds customer loans and leases. Subtracting it in the EV bridge would
    count the finance arm's debt against the industrial business and crush
    fair value. Keep them on v1. In phase 2, bridge only industrial-segment
    debt and add the finance arm at about 1.0x its book equity.
  - **ETFs** are never routed to any DCF. They aren't in the screen
    universe; keep it that way.
- **Phase 2 (later, separate PRs), the non-DCF engines:**
  - banks: residual income on TBV/ROTCE (the existing justified P/TBV is the core);
  - insurers: P/B vs ROE with book adjusted for AOCI;
  - REITs: two-stage AFFO DCF plus NAV;
  - utilities: two-stage DDM tied to rate-base growth;
  - early SaaS: EV/gross profit.
  - **Banks:** split money-center (JPM, C, BAC, WFC) from regional (FITB,
    PNFP, CUBI, FRBT). Regionals get +100–150bp on COE, TBV shown both with
    and without AOCI, and ROTCE capped at a mid-cycle average. Show CET1
    against its target as excess-capital capacity.
  - **Investment banks:** SOTP for GS and MS (P/TBV on the balance-sheet
    arms, earnings multiple on wealth/asset management). Asset-light
    advisory (HLI) already sits on DCF via `exchanges_data`.
  - **Alternative managers** (BX, KKR, APO, OWL) are already on "fee-related
    earnings × multiple + carry at a discount". Phase 2 only makes those
    multiples explicit and config-driven (FRE high, realized carry low).
  - **Mortgage REITs** (NLY) sit in `reits` (NAV/AFFO), but they're
    leveraged bond books. Value them on P/BV against their own history and
    peers instead.
  - **Ocean shipping** (SBLK, already manual coverage as a 20-F filer): NAV
    on secondhand vessel values with a scrap floor, never a trailing DCF.
  - **LTL trucking** (ODFL) sits in `waste_rails_distribution` (baseline
    DCF); freight volumes are cyclical, so move it to the through-cycle
    path. Railroads (UNP, CP) stay on baseline: they're durable compounders.
  - **Integrated oil majors** (XOM, CVX) stay on NAV at strip prices; add a
    through-cycle FCF cross-check.
  - **Semis:** split the `semis` group. Cyclical, memory and IDM (MU, TXN,
    INTC, SNDK, plus storage WDC, STX, P) stay through-cycle. Structural
    growth (NVDA, AVGO, ARM) uses the standard fade, watching TV as a share
    of EV.

  Each gets its own bounded AI schema.

## Feature flag

`valuation_v2` in `default_config.py`, env `TRADINGAGENTS_VALUATION_V2`,
**default off**. When off, behaviour is byte-identical to `main`. The pilot
runs with the flag on for the pilot tickers only. Disable, don't delete, v1.

## Phase 1 engine

### Cash flow and discount rate (consistent basis)

- `FCFF = CFO + interest_paid × (1 − tax) − capex − SBC`, using the same
  SBC-as-cash rule as today. Tax = effective rate, clamped to 15–30% (21% if
  missing).
- `FCFF0`: latest fiscal year, unless it differs from the 3-year average by
  more than 25%; then use the 3-year average.
- **Through-cycle frameworks** (homebuilders, cyclicals):
  `FCFF0 = mid-cycle FCFF margin (average of the last 7–10 years available) × current revenue`.
- **Working capital:** FCFF uses CFO, so changes in working capital stay in.
  Don't zero out cash that working capital generates: negative-working-capital
  growers (COST, MCD) really do collect before they pay. For retail and
  discretionary groups, for hardware (product-cycle inventory), and for
  aerospace and defense (progress payments, milestone billing), use the
  3-year average change in working capital so that one inventory swing
  doesn't drive the value. SaaS deferred revenue stays in as is; the 20% cap
  on g1 keeps it grounded.
- Discount FCFF at WACC to get enterprise value (EV). Then:
  `equity = EV + unrestricted cash & short-term investments − total debt − minority interest − preferred`.
  Exclude restricted cash, clearing-house margin and default-fund deposits,
  customer funds, and statutory or regulatory capital. Exchanges (CME, ICE,
  NDAQ) carry large clearing balances on the balance sheet that shareholders
  can't withdraw. The same applies to payments settlement cash (PYPL, V, MA),
  brokers' customer cash (HOOD, COIN, SCHW), stablecoin reserves (CRCL), and
  insurance-reserve or restricted cash at platforms (UBER).
  None of that is the company's cash. Use only the unrestricted cash tags; if they're missing,
  use cash minus restricted cash, and flag `cash_basis_assumed`.
  Per share = equity ÷ current diluted shares (the multi-class sum from PR #11).
- **Serial acquirers** (ACN, BAH, CWST and other roll-ups): g1 comes from
  reported revenue, which includes acquired growth, but acquisitions sit
  outside capex. If acquisition spend over 5 years exceeds 25% of
  cumulative FCFF, subtract the 5-year average acquisition spend from FCFF0
  and flag `serial_acquirer`. Growth that is bought has to be paid for in
  the cash flow.
- **Spectrum and licence purchases** (telecom) are lumpy investments, not
  recurring capex. Leave them out of FCFF0. Phase 2 can amortize them over
  the explicit years.
- **Leases:** FCFF stays after rent; operating leases are *not* added to debt
  (no double count). Lease-adjusted groups keep their current lease rule for
  the *screen* only.

### WACC

- Rf = FRED `DGS10` (latest). ERP = 5.0% (config).
- Beta: 5-year monthly returns vs SPY, Blume-adjusted (`0.67·raw + 0.33`),
  clamped to 0.70–1.50; if history is missing, use 1.0.
- Cost of equity = Rf + β × ERP + size premium. The size premium is +1.0pp
  below $2B market cap and 0 above. Evidence for a size premium is weak, so
  keep it small and in config. Quality small caps already pass the screen
  on their own merits.
- Pre-tax cost of debt = interest expense ÷ average debt, floored at Rf and
  capped at Rf + 6%.
- Weights at market value (equity mcap, book debt). Net-cash companies →
  WACC = cost of equity. This is intentional and conservative; it creates a
  small step when a company flips between slight net debt and slight net
  cash. Note this in the code.

### Growth path (10 explicit years, not the closed form)

- **Baseline growth `g1`:** the median of 5-year revenue CAGR and 5-year FCFF
  CAGR (3-year if less history), clamped to 0–20%. For through-cycle
  frameworks, revenue CAGR only, clamped to 0–10%.
- **AI adjustment:** `g1_adj = g1 + Δg`, where `Δg ∈ [−2pp, +2pp]` and needs a
  cited driver (backlog, RPO, price/volume, margin).
- **Terminal growth:** `gT = min(2.5%, Rf)`.
- **Fade buckets** (high-growth years at `g1_adj`, then a linear fade to
  `gT` by year 10):

  | Bucket | High-growth years | Fade years |
  |---|---|---|
  | Short | 3 | 4–10 |
  | Medium | 5 | 6–10 |
  | Durable | 7 | 8–10 |

- **Default bucket from measured ROIC persistence** (not AI opinion):
  - Durable: ROIC ≥ 15% in each of the last 5 years.
  - Medium: ROIC > WACC in at least 4 of the last 5 years.
  - Short: everything else.

  The AI may move it **one step**, with a citation.

### Terminal value

- **Primary (value driver):** `TV10 = NOPAT11 × (1 − gT / RONIC) / (WACC − gT)`.
  NOPAT is **SBC-adjusted** (EBIT − SBC, after tax), the same basis as
  FCFF; otherwise TV and the Gordon cross-check sit on different bases. NOPAT
  grows on the same path as FCFF. RONIC by bucket:
  - Durable: min(ROIC, 30%)
  - Medium: (ROIC + WACC) / 2
  - Short: WACC
- **Cross-check (Gordon):** `FCFF11 / (WACC − gT)`. Flag `tv_divergence` if
  the two differ by more than 30%.
- **Also report:** TV as a share of EV. Flag if above 80%.

### Scenarios

| | g1 | Bucket | WACC |
|---|---|---|---|
| Bear | g1_adj − 3pp (floor 0) | one step shorter | +50bp |
| Base | g1_adj | default (± AI step) | WACC |
| Bull | g1_adj + 3pp (cap 25%) | one step longer | −50bp |

### Reverse DCF

Solve for the `g1` that makes the base value equal the price, holding the
bucket, WACC and gT fixed. Search by bisection over `[-10%, +60%]`. Report
the implied `g1`. Out-of-range prices record the bound and a flag; the
solver never returns NaN.

`best_10y_rev_cagr` is the maximum of three trailing revenue CAGRs, each
ending at the latest fiscal year: 3y, 5y and long (10y, or the longest
available from 9 down to 7). Each window uses
`min(total revenue CAGR, revenue-per-share CAGR)` (the 1a.3 rule). Short
bursts and single boom years are excluded, so the Avoid test is not loosened
by one exceptional year.

### Historical multiple band

- P/FCF = year-end price ÷ fiscal-year FCF per share (split-adjusted) for
  the last 10 years, or the longest available history of at least 7 valid
  years. FCF here is equity FCF (CFO − capex − SBC), the same
  SBC-adjusted basis as the DCF. Skip years where FCF per share is ≤ 0 or
  below 1% of price, so they don't distort the median and percentiles.
- Report `pfcf_years_used`, the median, 10th and 90th percentiles, today's
  multiple and percentile.
- `band_value` (`fv_multiple`) = median multiple × current FCF/share.
- If fewer than 7 valid years remain after skipping, set `band_value` to
  None and flag `pfcf_band_insufficient_history` (DCF-only).

### Blend

- **Durable only**, and only when `band_value` is available and > 0:
  `fair_value_base = 0.70 × DCF_base + 0.30 × band_value`.
- Bear and bull blend the same way, holding `band_value` constant.
- **Medium and Short stay 100% DCF** (`dcf_weight = 1.0`).
- MoS and the rating use the blended fair value for Durable names and the
  DCF fair value otherwise. The payload keeps both the raw DCF
  bear/base/bull and the blended bear/base/bull.
- Phase 1b-4 may later let the AI choose a DCF weight in 0.50–0.80.

### Ratings (code, not the AI)

Thresholds sit in config so the owner can change them.

| Rating | Rule |
|---|---|
| Buy | base MoS ≥ 20% **and** bear ≥ price **and** no red flag |
| Accumulate | base MoS ≥ 10% |
| Hold | base MoS between −10% and 10% |
| Avoid | base MoS < −20% **or** (base MoS < 0 **and** reverse-DCF implied g1 > `best_10y_rev_cagr + 5pp`) |
| Trim | otherwise (−20% to −10%) |

MoS = (fair_value_base − price) / fair_value_base.

### AI output schema (Valuation Analyst; the Research Manager may only confirm or reject with a reason)

```json
{
  "fade_bucket_step": -1 | 0 | 1,
  "delta_g_pp": -2.0..2.0,
  "dcf_weight": 0.50..0.80,
  "citations": [{"param": "...", "source": "10-K FY2025 MD&A ...", "fact": "..."}],
  "thesis": "<= 120 words; explains the inputs, not a price"
}
```

Out-of-range values are clamped and logged. A parameter without a citation
reverts to its **default** and is logged: `fade_bucket_step` → 0,
`delta_g_pp` → 0.0, `dcf_weight` → 0.70. Memos show the code's numbers verbatim.

### Sensitivity note

For slow growers with low betas (staples, consumer brands), a 50bp change in
WACC moves value 10–20%. That's why the beta floor is 0.70 and why the blend
always includes the stock's own historical P/FCF band. For staples, also
report dividend yield vs its own 5-year range as an extra sanity check
(informational only; it doesn't feed the fair value).

## Pilot: one stock per sector (DCF frameworks only)

| Sector tab | Ticker | What it tests |
|---|---|---|
| Industrials | EME | net-cash bridge, high-ROIC compounder |
| Technology | INTU | SBC as cash, durable moat |
| Healthcare | MTD | high ROIC, leverage, negative equity |
| Staples | COKE | slow grower, multi-class shares |
| Discretionary | WSM | retail lease rule, 3-yr working-capital smoothing, net cash |
| Energy | WMB | contracted midstream, leverage |
| Financials | SPGI | exchanges_data on DCF, acquisition goodwill |

Consistency check, not a pilot sector: **FIX** alongside EME (same business
type, so the inputs must be comparable).

Not in phase 1: JPM (bank), CB (insurer), VICI (REIT), DUK (utility), and
NVR (the `homebuilders` group is valued on P/B vs ROE, not DCF). They keep
v1.

## Pilot: read with these in mind

- **The bear case stacks three penalties** (−3pp growth, one bucket shorter,
  +50bp WACC), and Buy also needs bear ≥ price. Expect very few Buys. Check
  that the gap between bear and base looks realistic, not punitive.
- **Bear and bull hold the multiple leg constant,** so the bear-to-bull
  spread is narrower than a pure DCF's. That's intended.
- **The reverse-DCF Avoid** only fires when base MoS is also negative, so it
  can't override a positive DCF on a name in a real step-up (EME, FIX on
  grid and data-center demand). Report whether it fired on any pilot name.
- **EME and FIX:** the `industrials` group is "DCF on through-cycle FCF",
  so v2 would use mid-cycle margins and cap g1 at 10%. Both have structurally
  higher margins now (data centers, grid). Report the through-cycle and
  standard-fade values side by side for both, so the owner can decide which
  path industrial compounders take.
- **The `industrials` through-cycle question** covers more than EME and
  FIX. VRT (AI power), the aggregates names (MLM, VMC, USLM, which have
  local quarry monopolies) and the industrial gases (LIN, APD, on 15–20
  year take-or-pay contracts) sit there too. If the owner picks the standard
  fade for EME and FIX, apply the same decision to these in the same
  follow-up.
- **Hyperscalers** (MSFT, GOOGL, META, AMZN; not in the pilot) have the
  same trap as midstream: AI capex counted as total capex crushes FCFF0. If
  they're added later, report capex/CFO and TV % of EV next to the value.
- **WMB:** midstream stays on v1 until Phase 2. The 1b-3 growth-capex
  split does not make WMB v2-eligible.

## Pilot report (one table, v1 vs v2 per ticker)

`FCFF0, g1, Δg, bucket, WACC (β), EV, net cash, TV % of EV, bear/base/bull,
reverse-DCF implied g1 (+ percentile), P/FCF percentile, blended fair value,
MoS, rating`, plus any flags (`tv_divergence`, `market_cap_mismatch`,
clamped or uncited AI parameters).

## Acceptance

1. Flag off → 0 outcome or memo-number diffs vs `main`.
2. Same inputs → identical numbers on two runs (deterministic).
3. EME and FIX inputs come from the same rules; any big gap in fair value is
   explained by their inputs alone.
4. No NaN or negative fair value for positive-FCFF names.
5. Each pilot result is explainable in one line from its inputs. **Don't tune
   thresholds to make any stock a Buy.**
6. Unit tests: FCFF bridge, WACC clamps, fade path, value-driver TV,
   reverse-DCF solver, rating rules, schema clamping.

## Decision rule after the pilot

If v2's ratings move a lot, or for reasons that aren't clear, keep the flag
off and review with the owner before wider use. Phase 2 starts only after
phase 1 is accepted.
