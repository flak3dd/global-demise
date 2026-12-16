# Program P1 Pre-Registration: Financials-Trend Pivot (`fin14_C1 @ $1M` + Coupled `F1_base` Architecture)

- **Status:** **STAGE 1 PASS (Trial `M = 35`) — CONFIRMATION HOLDOUT REMAINS LOCKED** (frozen 2026-12-16, Freeze Amendment A1 §7 committed at `eb3de7a` before Stage 1 ran; `data/holdout_consumed.jsonl` absent; `M = 36/37` unspent pending explicit Stage 2 authorization)
- **Date frozen:** 2026-12-16 (drafted 2026-12-16; original freeze `5c894ca`; Freeze Amendment A1 committed before any Stage 1 run)
- **Baseline commit:** `b6d9faa` (post-Program F1 `831f046`)
- **Freeze integrity note:** `5c894ca` froze the original `b6d9faa` draft text without the five agreed amendments. Freeze Amendment A1 (§7) adds them **before any Stage 1 LOMO result exists**. One Stage 1 launch (2026-12-16 ~07:43 AEDT) was cancelled within seconds, before any walk-forward run completed or printed; no output artifact was written, the registry stayed at `M = 34`, and no holdout data was read. Where §7 and §3–§5 differ, **§7 governs**.
- **Dataset:** `data/licensed_cme31/` (`14` CME financial futures, `100.0%` real OHLC from `2014-11/12 -> 2026-12-15`; full 2006+ CFTC PIT COT `44,936` rows; Cboe `VIX` on `ES`)
- **Confirmation Holdout Window:** `2023-12-13 -> 2026-12-15` (`756` trading sessions — **CURRENTLY LOCKED & UNTOUCHED**)
- **Live capital status:** **BLOCKED**. Passing this entire programme earns only authorization to run the signed OOS promotion gate + `20`-session IBKR Paper Burn-In — never immediate live funding.

---

## 1. Explicit Thesis Pivot (Retiring Commodity Direction)

Across **`34` registered walk-forward trials** (`data/trial_registry.jsonl`), every standalone commodity directional and commodity calendar-spread programme failed to clear honest `--next-open` execution friction (`H5+H6`, `B1`, `C1`, `B1+C1`, `Option D1a/D1b`, `Option A/A-2 comm17`, `Program E1a/E1b`).

By contrast, two empirical facts survived contact with the ledger:
1. **Ultra-liquid CME financial futures (`FINANCIAL_14_ROOTS`) at full-size whole-lot institutional scale (`$1M`, `prefer_micro=False`)** trade at a `9.6%` cost-to-gross ratio (`$15,531` total cost on `+$162,554` gross) and produced **`+0.664` Calendar-Pooled Excess Sharpe (`+0.733` Traded ExSh, `PSR = 0.979`, `5/5` positive folds, `3/3` positive sectors)** pre-holdout.
2. **Program F1 (`831f046`, `M = 30..34`)** proved that the existing coupled **Fear + Schmitt-trigger regime architecture (`F1_base`)** adds **`+0.225` Traded ExSh (`+0.193` Calendar ExSh)** over pure vol-targeted trend (`F1_no_fear`: `Cal +0.471 / Trd +0.508`), while lowering volatility (`2.18%` vs `2.44%`), lowering unitless `TailRatio` (`2.3654` vs `2.4112`), cutting fills `15%`, and lifting Rates (`+$24.0k`) and FX (`+$18.4k`).

Program **P1** formally pivots this codebase's primary research track into a standalone **Financials-Trend + Coupled Fear/Schmitt Architecture** thesis — **not** an incidental fallback inside a commodities system.

---

## 2. Frozen System Specification (Zero New Tuned Parameters)

Every parameter is inherited verbatim from already-frozen `A2_fin14_C1` (`d52023b`) and `F1_base` (`831f046`) with **zero** post-hoc modifications:

- **Universe (`14` CME Financial Futures, zero root deletions — `6S`, `RTY`, `6C`, `6A` all retained):**
  - **Equities (4):** `ES`, `NQ`, `RTY`, `YM`
  - **US Treasuries (4):** `ZT`, `ZF`, `ZN`, `ZB`
  - **G10 FX (6):** `6E`, `6J`, `6B`, `6A`, `6C`, `6S`
- **Single Deciding Capital Tier & Contract Sizing:** **`$1,000,000` whole-lot CME (`fractional=False`, `prefer_micro=False`)** — full-size exchange contracts only, zero fractional modeling, zero tier shopping.
- **Direction Sleeve:** Frozen **`C1`** (`42/63/126`-session vol-scaled trend, `10`-session EWMA smoothing, `10%` continuous no-trade band, causal cluster $N_{\text{eff}}$; `H5` carry and `H1/H3/H2b` tactical sleeves disabled).
- **Fear & Regime Architecture (Selected by Program F1):** Frozen **`F1_base`** — coupled continuous `m_fear(F~; kappa=0.50, floor=0.35)` × Schmitt-trigger `m_reg` (`CALM=1.00`, `ANXIETY=0.90`, `EUPHORIA=0.50`, `PANIC=0.35`) + symmetric `fear_rising` timing gate.
- **Risk & Execution Parameters:** `balanced` profile (`sigma_target=0.10`, `book_risk_frac=0.006`, `dir_k_stop=4.0`, `max_gap_loss_frac=0.02`, `margin_model="cme"`, `edge_cost_gate_enabled=True`, `pre_event_trim_enabled=True`, `--next-open` fill gap accounting, `tbill_rate=0.0425`).

---

## 3. Deciding Metric & Honest Multiple-Testing Accounting

- **Sole Deciding Sharpe Metric:** **Calendar-Pooled Excess Sharpe (`CalExSh`)** and **Calendar-Pooled `PSR (> 0)`** (eliminating traded-day density inflation). Traded-Pooled Excess Sharpe (`TrdExSh`) is reported alongside for full continuity with prior tables, never substituted if `CalExSh` fails.
- **Cumulative Trial Counter (`M` Does NOT Reset):** `data/trial_registry.jsonl` stands at **`M = 34`** across all prior programmes. Pre-holdout DSR of `F1_base` at `M = 34` is **`< 0.95` (`~0.45`)** — which is explicitly acknowledged here as the reason pre-holdout performance alone cannot justify promotion, and why the **single-shot confirmation holdout** (`2023-12-13 -> 2026-12-15`, `756` genuinely unseen sessions) is the decisive empirical test.
- **Trial Budget for P1:**
  - **Stage 1 (Pre-Holdout LOMO & Ex-2022 Gate):** `14` leave-one-market-out runs plus the 14-root baseline on pre-holdout `<= 2023-12-12`. **Registered as one trial, `M = 35`** (amended by A1 §7.1; superseded text: "0 new strategy variants").
  - **Stage 2 (Single-Shot Confirmation Holdout — ONLY if Stage 1 clears all 5 criteria):** `1` irreversible holdout evaluation, **`M = 36`**, locked via `HoldoutLock` (`data/holdout_consumed.jsonl`), plus its `F1_no_fear` ablation twin on the identical window, **`M = 37`**, which is required for holdout criterion #5 (amended by A1 §7.1; superseded text: holdout `M = 35`, twin unregistered).

---

## 4. Standing Five-Criteria Pre-Holdout Holdout-Opening Gate

The `2023-12-13 -> 2026-12-15` confirmation holdout remains **LOCKED** unless `P1` (`fin14_C1 @ $1M`, `F1_base`) clears **ALL FIVE** criteria on pre-holdout (`<= 2023-12-12`, `--next-open`, net of costs):

| # | Criterion (Pre-Holdout `<= 2023-12-12`, `$1M` Whole-Lot) | Threshold | Status From `831f046` |
|---:|---|---|---|
| 1 | **Calendar-Pooled Excess Sharpe (`CalExSh`)** | $\ge +0.50$ | Observed `+0.664` (`PASS`) |
| 2 | **Calendar-Pooled `PSR (> 0)`** | $\ge 0.95$ | Observed `0.979` (`PASS`) |
| 3 | **Fold Consistency (5 purged folds)** | $\ge 3 / 5$ positive folds | Observed `5 / 5` (`PASS`) |
| 4 | **True LOMO Drop-Top-1 (`-ZB`) `CalExSh` AND Ex-2022 Net PnL** (definitions: A1 §7.2) | `LOMO(-ZB) CalExSh >= +0.25` (and `LOMO(-top1) >= +0.25` if the re-run top-1 root is not `ZB`) **AND** `Ex-2022 Net > 0` | **UNTESTED — Stage 1 Gate** |
| 5 | **Sector Breadth & Top-1 Concentration** | $\ge 2 / 3$ positive sectors **AND** Top-1 root $\le 55\%$ of positive-root PnL | Observed `3/3` sectors; `ZB ~31.8%` (`PASS`) |

If Stage 1 fails criterion #4 (`LOMO(-ZB) CalExSh < +0.25` or `Ex-2022 Net <= 0`), **STOP immediately — DO NOT open the confirmation holdout**.

---

## 5. Single-Shot Confirmation Holdout Protocol & Pass / Kill Criteria

Executed **ONCE AND ONLY ONCE** if Stage 1 passes all five criteria above:
- **Exact Window & Causal Split:** Warmup strictly on pre-holdout `<= 2023-12-05` -> `5`-session purge gap (`2023-12-06 -> 2023-12-12`) -> single-shot OOS confirmation on **`2023-12-13 -> 2026-12-15` (`756` trading days = `3.00` years)**, enforced by `HoldoutLock` writing an immutable hash record to `data/holdout_consumed.jsonl`.
- **Frozen Holdout Pass Criteria (calibrated to `T = 756` sessions = `3.0` years; ALL FIVE required):**
  1. **Holdout Calendar-Pooled Excess Sharpe (`CalExSh`) $\ge +0.40$** (and positive excess return vs. T-bills `> 0%`)
  2. **Holdout Calendar-Pooled `PSR (> 0)` $\ge 0.75$** *(at `T = 3.0` yrs, `SR = +0.40` gives `PSR ≈ 0.756` under normality; internally consistent with criterion #1)*
  3. **Sector Breadth:** Positive net PnL in **$\ge 2 / 3$** financial sectors (`Equities`, `Rates`, `FX`)
  4. **Tail Risk Bound:** Holdout Max Drawdown **$\ge -8.0\%$** AND holdout `TailRatio` $\le 1.25 \times 2.3654 = 2.957$
  5. **Out-of-Sample Architecture Integrity:** Holdout `F1_base` does **not** trail `F1_no_fear` by $> 0.15$ `CalExSh` **AND** maintains `TailRatio(F1_base) <= 1.05 * TailRatio(F1_no_fear)` (confirming the coupled fear + Schmitt layer did not break out-of-sample).
- **Hard Kill Rule (Irreversible):**
  - If **any** of criteria `1–5` fail on the `2023-12-13 -> 2026-12-15` holdout -> **FAIL / KILL Program P1**. Never re-open, adjust, or re-test the `2023–2026` holdout; commit the failed holdout artifact verbatim to `data/prereg_p1_financials_pivot.json` and `data/holdout_consumed.jsonl`.

---

## 6. Post-Holdout Roadmap & Strict Discipline Boundaries

1. **Even on a Holdout PASS, Live Capital Remains `BLOCKED`** until:
   - An HMAC-SHA256-signed, clean-commit, config-bound `data/oos_gate.json` is generated specifically for the `P1` `fin14_C1 @ $1M` profile,
   - The `20`-session **IBKR Paper Shadow Burn-In** passes on paid real-time CME Level 1 data (`0` hard breaches, weekly `< 2s` kill drills, signed burn-in audit), and
   - `direction_variant="C1"` live guard in `engine.py` is lifted **exclusively** for the signed `P1` financials profile (keeping killed commodity `B1`/`C1` permanently blocked).
2. **Sequencing of Remaining Work:**
   - **After `P1` is frozen:** Unpark and freeze **`E2` (Physical Processing Margin Spreads)** with the mandatory tail-gap cap as the **single final commodity test** (gross-negative kills permanently).
   - **Hard Moratorium:** Zero new commodity mechanisms, zero Schmitt tweaks, zero GDELT fade or COT divergence trials until `P1` + `E2` have completely read out.

---

## 7. Freeze Amendment A1 (Committed Before Any Stage 1 Run — Governs Over §3–§5)

### 7.1 Trial accounting (`M = 35 / 36 / 37`)
- **Stage 1 = trial `M = 35`.** It is appended to `data/trial_registry.jsonl` **before** the first LOMO run starts (`kind="p1_stage1_lomo_ex2022"`, `observed=null`), so a crashed, abandoned or failed Stage 1 still counts. The result goes in `data/prereg_p1_stage1_lomo.json`, which records the registry spec hash and `trial_no`. The registry is append-only, so the observed value is never written back into the row.
- **Stage 2 holdout = `M = 36`. `F1_no_fear` holdout twin = `M = 37`.** Both are registered whether they pass or fail.
- Every DSR quoted for P1 uses the registry count at that point (`>= 35` for Stage 1), with the `M >= 20` floor. The count is never reset.

### 7.2 Gate definitions for criterion #4
- **Ex-2022:** remove calendar year `2022-01-01 -> 2022-12-31` by **session date**, not by deleting a fold. `Ex-2022 Net` = the sum, over all pre-holdout OOS sessions (`<= 2023-12-12`) not dated in 2022, of daily net trading PnL. Daily net trading PnL = the day's change in `(equity - starting_equity - cumulative T-bill interest)`, measured after next-open gap accounting, net of all commissions, slippage and roll costs, and including mark-to-market on open positions. Each fold restarts at `$1M`; sessions are summed across folds. **Gate: `Ex-2022 Net > $0`.** Ex-2022 `CalExSh` is reported but does not gate.
- **LOMO:** each of the 14 roots is dropped in turn, re-running the identical frozen spec on the remaining 13 roots with the same folds, purge, holdout reservation and settings. **Gate:** `LOMO(-ZB) CalExSh >= +0.25`. If the re-run baseline's top-1 positive-PnL root is not `ZB`, then `LOMO(-top1) CalExSh >= +0.25` is **also** required. The worst LOMO across all 14 roots is reported but does not gate.
- **Criteria #1, #2, #3 and #5 are evaluated on the Stage 1 re-run baseline,** not copied from `831f046`. If the re-run differs from `831f046`, the re-run governs.

### 7.3 Criterion #5 acknowledgement
- Pre-holdout criteria #1, #2, #3 and #5 were **already observed** in `831f046` before this document was drafted, so they are not independent evidence. They are confirmation checks only. **Criterion #4 is the only genuinely untested pre-holdout gate.**
- Holdout criterion #5 (architecture integrity) requires running the `F1_no_fear` twin on the holdout window. That twin costs `M = 37` (§7.1) and is part of the single holdout opening, not a separate later look.

### 7.4 Calendar-PSR recomputation
- Every `CalPSR (> 0)`, pre-holdout and holdout, is **recomputed directly** from the full calendar daily excess-return series (all OOS sessions, flat days included, `periods_per_year = 252`), using the skewness/kurtosis-adjusted Bailey–López de Prado PSR. It is never copied from, or substituted by, the traded-day `pooled_psr_gt_zero`.

### 7.5 Capital-tier acceptance
- The deciding tier is **`$1,000,000` whole-lot CME, full-size contracts (`fractional=False`, `prefer_micro=False`)**, and any P1 pass binds deployment to that tier. A P1 pass does **not** authorise funding, burn-in or deployment of a `$250k`, micro or fractional book. At `$250k` the Treasury legs floor to zero lots and the tested architecture cannot be expressed. Any smaller tier would need its own preregistration and trial.

### 7.6 Stop rule (restated)
- If criterion #4 fails (`LOMO(-ZB) CalExSh < +0.25`, `LOMO(-top1) < +0.25` where applicable, or `Ex-2022 Net <= $0`), or any of #1, #2, #3, #5 fail on the re-run baseline: **P1 stops at Stage 1. The confirmation holdout stays locked and `M = 36/37` are never spent.** The failed Stage 1 artifact is committed as-is.

---

## 8. Stage 1 Readout (Pre-Holdout LOMO & Ex-2022 Gate — Trial `M = 35`)

### 8.1 Provenance & Holdout Lock Status
- **Result artifact:** [`data/prereg_p1_stage1_lomo.json`](../data/prereg_p1_stage1_lomo.json) (generated `2026-12-15T23:21:16.858432+00:00`)
- **Trial registration:** **`M = 35`** (`kind="p1_stage1_lomo_ex2022"`, `spec_hash="49956cb2dd1c9b629a4ca71b0c8d56420cf5f0a5681bf9dd241af7f3f4723b7c"`, registered at `2026-12-15T23:10:26Z` before any walk-forward run started)
- **Commits:** Original freeze `5c894ca` -> Freeze Amendment A1 `eb3de7a` -> `backend/src` code commit `c88aa0d`
- **Holdout firewall:** `data/holdout_consumed.jsonl` **absent**; confirmation holdout (`2023-12-13 -> 2026-12-15`, `756` sessions) **untouched**; trials `M = 36/37` **unspent**.

### 8.2 Baseline 14-Root Re-Run Parity (`<= 2023-12-12`, `$1M` Whole-Lot, `prefer_micro=False`)
- **Calendar-Pooled Excess Sharpe (`CalExSh`):** **`+0.664`**, **Calendar `PSR (> 0)`:** **`0.979`** *(recomputed directly on full calendar `pooled_ex` via `_sharpe_and_psr`, `periods_per_year=252`; matches `TrdPSR = 0.979` to 3dp because flat days earn the exact T-bill rate, giving `r_ex = 0`)*
- **Traded-Pooled Excess Sharpe (`TrdExSh`):** **`+0.733`**, **DSR (`@ M = 35`):** **`0.4564`** (`< 0.95`, confirming the locked confirmation holdout remains the decisive empirical test)
- **Folds & Exposure:** **`5/5` positive folds** (`[+0.762, +1.194, +0.108, +0.516, +0.537]`), `1,682` fills, `AnnVol = 2.18%` (`2.1771%`), `MaxDD = -2.78%`, `TailRatio = 2.3654`
- **PnL Reconciliation:** `Gross = +$162,554.41`, `Costs = $15,530.92`, **`RootNet = +$147,023.48`**, **`YearlyNet = +$147,023.48`** (`$0.00` reconciliation delta)
- **Sector Breadth (`3/3` positive) & Top-1 Root:** `Rates = +$70,367.73`, `Equities = +$67,512.25`, `FX = +$9,143.50`; Top-1 root **`ZB = +$56,279.35`** (`31.55%` of positive-root PnL)

### 8.3 Calendar-Year Breakdown (`2014..2023`, `10/10` Years Positive)

| Calendar Year | Sessions | Net Trading PnL (USD) | Calendar `ExSh` | Calendar `PSR (> 0)` |
|---:|---:|---:|---:|---:|
| `2014` | `94` | `+$10,892.53` | `+1.648` | `0.836` |
| `2015` | `253` | `+$18,775.50` | `+0.653` | `0.754` |
| `2016` | `252` | `+$7,592.25` | `+0.353` | `0.638` |
| `2017` | `251` | `+$45,656.90` | `+1.227` | `0.881` |
| `2018` | `252` | `+$8,973.64` | `+0.375` | `0.646` |
| `2019` | `252` | `+$9,614.84` | `+0.517` | `0.695` |
| `2020` | `253` | `+$18,293.00` | `+0.931` | `0.820` |
| `2021` | `253` | `+$1,603.07` | `+0.058` | `0.523` |
| `2022` | `251` | `+$15,345.25` | `+1.256` | `0.899` |
| `2023` *(<= 12-12)* | `239` | `+$10,276.50` | `+0.461` | `0.670` |
| **`Ex-2022` Total** | **`2,095`** | **`+$131,678.23`** | **`+0.636`** | **`0.966`** |

### 8.4 Full 14-Root True Leave-One-Market-Out (`LOMO`, Pre-Holdout `<= 2023-12-12`)

| Dropped Root | Sector | `CalExSh` | `ΔCalExSh` | `CalPSR` | `TrdExSh` | Pos Folds | `MaxDD` | `TailRatio` | Net PnL (USD) | `Ex-2022` Net (USD) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `-ES` *(worst)* | `equities` | `+0.403` | `-0.261` | `0.889` | `+0.442` | `3/5` | `-2.77%` | `2.482` | `+$84,754.25` | `+$69,408.99` |
| `-NQ` | `equities` | `+0.481` | `-0.183` | `0.929` | `+0.528` | `4/5` | `-2.76%` | `2.390` | `+$105,849.44` | `+$90,604.20` |
| `-RTY` | `equities` | `+0.589` | `-0.075` | `0.963` | `+0.650` | `4/5` | `-2.78%` | `2.381` | `+$133,273.89` | `+$119,488.79` |
| `-YM` | `equities` | `+0.447` | `-0.217` | `0.911` | `+0.490` | `5/5` | `-2.61%` | `2.466` | `+$91,880.42` | `+$76,644.54` |
| `-6E` | `fx` | `+0.450` | `-0.214` | `0.914` | `+0.495` | `4/5` | `-2.50%` | `2.459` | `+$94,653.54` | `+$79,654.28` |
| `-6J` | `fx` | `+0.554` | `-0.110` | `0.953` | `+0.619` | `5/5` | `-2.34%` | `2.446` | `+$117,107.95` | `+$106,273.95` |
| `-6B` | `fx` | `+0.533` | `-0.131` | `0.946` | `+0.590` | `5/5` | `-2.65%` | `2.474` | `+$114,671.72` | `+$99,263.09` |
| `-6A` | `fx` | `+0.663` | `-0.001` | `0.978` | `+0.732` | `5/5` | `-2.44%` | `2.387` | `+$144,476.24` | `+$123,643.74` |
| `-6C` | `fx` | `+0.637` | `-0.027` | `0.972` | `+0.707` | `5/5` | `-2.57%` | `2.457` | `+$135,803.97` | `+$116,936.09` |
| `-6S` | `fx` | `+0.684` | `+0.020` | `0.981` | `+0.755` | `5/5` | `-2.49%` | `2.402` | `+$145,410.52` | `+$133,553.01` |
| `-ZT` | `rates` | `+0.642` | `-0.022` | `0.974` | `+0.702` | `5/5` | `-2.93%` | `2.407` | `+$147,605.57` | `+$127,562.88` |
| `-ZF` | `rates` | `+0.682` | `+0.018` | `0.980` | `+0.760` | `5/5` | `-2.65%` | `2.404` | `+$149,679.91` | `+$137,031.48` |
| `-ZN` | `rates` | `+0.613` | `-0.051` | `0.968` | `+0.664` | `5/5` | `-2.49%` | `2.398` | `+$127,759.72` | `+$111,744.46` |
| **`-ZB`** *(top-1)* | `rates` | **`+0.467`** | `-0.197` | `0.921` | `+0.507` | `5/5` | `-2.62%` | `2.463` | `+$100,181.71` | `+$81,277.63` |

### 8.5 Five-Criteria §4 Gate Verdict

| # | Criterion (Pre-Holdout `<= 2023-12-12`, `$1M` Whole-Lot) | Threshold | Stage 1 Observed | Verdict |
|---:|---|---|---|---:|
| 1 | Calendar-Pooled `ExSh` *(confirmation)* | $\ge +0.50$ | `+0.664` | **PASS** |
| 2 | Calendar-Pooled `PSR (> 0)` *(confirmation)* | $\ge 0.95$ | `0.979` | **PASS** |
| 3 | Fold Consistency *(confirmation)* | $\ge 3 / 5$ | `5 / 5` | **PASS** |
| 4 | **Untested Gate:** `LOMO(-ZB)` & `Ex-2022 Net` | `LOMO(-ZB) >= +0.25` **&** `Ex-2022 Net > $0` | **`+0.467`** **&** **`+$131,678.23`** *(worst LOMO `-ES = +0.403`)* | **PASS** |
| 5 | Sector Breadth & Top-1 Concentration *(confirmation)* | $\ge 2 / 3$ sectors **&** Top-1 $\le 55\%$ | `3 / 3` sectors; `ZB = 31.55%` | **PASS** |

- **Gate Verdict:** **`STAGE1_PASS_ELIGIBLE_FOR_STAGE2_AUTHORIZATION`**
- **Next Gate State:** Confirmation holdout (`2023-12-13 -> 2026-12-15`) remains **LOCKED** (`data/holdout_consumed.jsonl` absent, `M = 36/37` unspent) until Stage 2 is explicitly authorized. Live capital remains **BLOCKED**.
