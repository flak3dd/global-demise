# Program E1 Pre-Registration: Forced Passive Index Roll (`GSCI`) & Cross-Sectional Basis-Momentum Calendar Spreads

- **Status:** **FROZEN — AMENDED & SIGNED OFF (2026-12-16)** (zero pre-holdout return metrics computed or inspected prior to freeze; all four sign-off amendments incorporated below)
- **Date frozen:** 2026-12-16
- **Baseline commit:** `9333e78`
- **Dataset:** `data/licensed_cme31/` (17 CME physical commodities with licensed `F1/F2/F3` contract histories; `2008-02-21 -> 2026-12-15`)
- **Holdout protection:** Tail `756` trading days (`2023-12-13 -> 2026-12-15`) remain **STRICTLY LOCKED AND UNTOUCHED** (`data/holdout_consumed.jsonl` absent). Every signal, volatility estimator, and evaluation window in Program E1 is hard-firewalled to `date <= 2023-12-12`.
- **Live capital status:** **BLOCKED**, unchanged. Passing any pre-holdout criterion below earns only the right to evaluate the single-shot confirmation holdout and 13-check gate — never live capital directly.

---

## 1. Strategic Motivation (Escaping Crowded Flat-Price Beta)

Six prior pre-registered commodity programmes (`H5+H6`, `B1`, `C1`, `B1+C1`, `Option D1a/D1b`, `Option A/A-2` `commodities17`) established two hard facts on licensed CME data under `--next-open` fills:

1. **Outright directional commodity carry & trend failed every pre-registered pass bar across 8 and 17 markets** (`d52023b` audited results: negative across institutional `$1M` whole-lot `[A2_comm17_H6 -0.421, A2_comm17_B1C1 -0.324]` and granularity-free `$250k` fractional `[-0.386, -0.209]`, and only weakly flat/positive on `$250k` whole-lot where `8/17` roots floored to zero lots `[A2_comm17_H6 -0.015, A2_comm17_B1C1 +0.156]`; 18y 8-root `H5+H6` failed 7/13 checks at `-0.317` pooled ExSh).
2. **Physical calendar spreads showed gross profitability in `D1b` on 6 roots (`2019–2023`: `+$37,303` gross across 5 of 6 roots — `ZS +$24.3k` [`65%` of gross], `ZW +$6.6k`, `ZC +$6.5k`, `CL +$5.5k`, `NG +$0.8k`; `HG -$6.4k`)**, and failed net (`-$18,238`) because a high-turnover 5-day breakout trigger churned `153` trades for `$55,540` in transaction costs (`149%` of gross PnL).

Program **E1** tests **two structurally forced, zero-flat-price-beta mechanisms** using the exact `F1/F2/F3` contract series already on disk:
1. **`E1a` — Mandated Passive Index Roll Liquidity Provision (S&P GSCI Roll Calendar):** Harvests price-insensitive front-spread selling by passive commodity index funds (`>$150B` mandated by prospectus to roll `F1 -> F2` on business days `5–9` of roll months) via deterministic pre-roll anticipation and post-roll liquidity rebound.
2. **`E1b` — Monthly Cross-Sectional Basis-Momentum Calendar Spreads (Boons & Prado, *Journal of Finance* 2019; deferred `B2`):** Replaces static curve slope (`B1`) and 5-day spread whipsaws (`D1b`) with monthly-rebalanced cross-sectional curve velocity (`6m` held-contract return of `F1` minus `F2`), expressed market-neutrally in same-crop calendar spreads to slash turnover by `~80%+`.

---

## 2. Pre-Run Zero-Lookahead Data Coverage Audit (Logged Before Freezing)

Computed strictly on contract-existence metadata (`close > 0`, `date <= 2023-12-12`; **zero returns, spreads, or PnL inspected**):

| Cohort | Roots | Real-OHLC `(c1, c2)` Pre-Holdout Span | `(c1, c2)` Sessions | `(c2, c3)` Sessions | Notes |
|---|---|---|---:|---:|---|
| **Cohort A (9 roots)** | `RB, HO, PL, ZM, ZL, KE, LE, GF, HE` | `2014-11-19 -> 2023-12-12` (`~9.0` yrs) | `2,259–2,281` | `2,281–2,344` | Full 9-year pre-holdout real OHLC |
| **Cohort B (8 core roots)** | `CL, NG, GC, SI, HG, ZC, ZS, ZW` | `2018-11-23 -> 2023-12-12` (`~5.0` yrs) | `1,252–1,272` | `1,274–1,335` | Enters staggered on `2019` contract chain |

**Staggered-entry rule (frozen):** No synthetic backfilling and no dropping Cohort B. Each root enters the eligible set causally once its own real-OHLC `(c1, c2)` history meets the sleeve's minimum warm-up (`20` sessions for `E1a`; `126` sessions for `E1b`). Every attribution table reports `2015–2018` (Cohort A) and `2019–2023` (full 17-root universe) sub-periods explicitly alongside pooled metrics.

---

## 3. Frozen Sleeve Specifications (Zero Tuned Hyperparameters)

### Shared Calendar, Execution, Roll Hygiene & Cost Model (Matches Frozen Option D)
- **Frozen Business-Day Calendar (`BD k` definition):** `BD k` of calendar month `(year, month)` is strictly the $k$-th CME/NYSE exchange trading session of that month, enumerated deterministically as weekdays (`Mon–Fri`) excluding the full-close exchange holidays returned by `macrosentiment.core.commodity.us_market_holidays(year)` (New Year's Day [incl. Dec 31 Saturday observance], MLK Jr. Day, Presidents' Day, Good Friday, Memorial Day, Juneteenth [from 2022], Independence Day, Labor Day, Thanksgiving Day, Christmas Day). Federal bank-only holidays where CME trades (Columbus Day, Veterans Day) and half-day sessions (e.g., day after Thanksgiving, Christmas Eve) **count as CME business days**, matching the S&P GSCI roll calendar. If a root lacks a quoted `(c_out, c_in)` Open print on target `BD k` (data gap or exchange exception), entry/exit shifts to the next available quoted session strictly within `[BD k, BD k + 1]` in the same month; if still unavailable, that roll leg is skipped and logged in `skipped_rolls`.
- **Execution timing:** Strictly `--next-open`. Signals evaluated at settlement close $t$ execute at the exact same-pair `(near, far)` Open price on session $t+1$.
- **Native CME ICS spread costs (conservative):** `$4.50/side` (`$9.00` round-turn commission for 2 full-size CME legs) + `1` tick spread slippage per side (`2` ticks round-turn; `2×` under stressed spread volatility when `spread_atr > 1.5 × median_60d`).
- **Margin & caps:** `25%` of full outright initial margin (conservative `75%` CME SPAN intra-commodity credit; `1.5×` when stressed), `40%` portfolio margin ceiling, hard cap `10` spread lots per root (`$250k` primary tier) / `40` lots per root (`$1M` diagnostic tier).
- **Mandatory pre-roll / FND guard:** No position may remain open within `5` CME business days (`is_bday` under `us_market_holidays`) of `min(FND, LTD)` of the near leg; any position approaching the `5`-business-day buffer exits at `Open` on `roll_date`.
- **Crop-year hygiene:** Grain old-crop/new-crop bridge pairs (`ZC N→U/Z`, `ZS N→X`, `ZW/KE K→N`) are flagged (`same_crop_year=False`) and excluded from `E1b` entries (using same-crop `(c2, c3)` instead when available; otherwise flat for that month).

---

### Arm `E1a`: Forced Passive Index Roll Liquidity Provision (S&P GSCI Schedule)

- **Universe (12 canonical S&P GSCI CME roots):** `CL, RB, HO, NG` (Energy), `GC, SI, HG` (Metals), `ZC, ZS, ZW` (Grains), `LE, HE` (Livestock). *(Non-GSCI / low-weight `PL, GF, ZM, ZL, KE` excluded upfront by published index membership, not results.)*
- **Roll-month identification:** Published S&P GSCI roll calendar — the calendar month immediately preceding each GSCI-active contract expiry (all 12 months for `CL, RB, HO, NG`; standard GSCI active months `H, K, N, U, Z` for `ZC/ZW/SI/HG`, `F, H, K, N, X` for `ZS`, `G, J, M, Q, V, Z` for `GC/LE`, `G, J, M, N, Q, V, Z` for `HE`).
- **Deterministic two-phase calendar legs (exact same-pair `c_out − c_in`, using frozen CME `BD k` above):**
  1. **Phase 1 (Pre-Roll Anticipation):** Enter **SHORT `(c_out − c_in)`** on `Open` of **`BD 1`** of the roll month -> exit on `Open` of **`BD 6`** (captures pre-roll front-spread compression from index anticipation and opening roll day).
  2. **Phase 2 (Post-Roll Rebound / Liquidity Provision):** Enter **LONG `(c_out − c_in)`** on `Open` of **`BD 9`** (final day of mandated GSCI selling) -> exit on `Open` of **`BD 14`** (5 sessions later, capturing physical hedger mean reversion). *Skipped cleanly if `BD 14` breaches the `5`-business-day FND/LTD buffer on `c_out`.*
- **Sizing & risk control:**
  - Causal `20`-session EWMA spread volatility (`spread_atr_14` / `std_20` strictly `t-1`), targeting `10%` annualized portfolio vol divided by $\sqrt{N_{\text{active}}}$, hard stop at `3.0 × spread_atr` (executed intrabar on next session without fake gap shift), `0.50%` max stop-risk per trade.

---

### Arm `E1b`: Monthly Cross-Sectional Basis-Momentum Calendar Spreads

- **Universe (all 17 CME commodities):** `CL, NG, RB, HO, GC, SI, HG, PL, ZC, ZS, ZW, ZM, ZL, KE, LE, GF, HE`.
- **Exact Held-Contract `F1` / `F2` Seam-Day Return Definition (frozen so any two implementations agree bit-for-bit):**
  - On each CME trading session $s$ with prior trading session $s-1$, let $(c_1(s), c_2(s))$ be the active cycle contracts returned by `cycle_contracts(SPECS[c], s, count=2, buffer_bdays=5, hol=hol)`.
  - For each leg $k \in \{1, 2\}$, the daily log return on session $s$ is computed **strictly on the outgoing contract $c_k(s-1)$ held entering session $s$**:
    $$r_{c,s}^{(F_k)} = \ln\!\left(\frac{P_{c,s}^{\text{close}}\!\big(c_k(s-1)\big)}{P_{c,s-1}^{\text{close}}\!\big(c_k(s-1)\big)}\right)$$
    even on a roll seam day where $c_k(s) \neq c_k(s-1)$. The incoming contract $c_k(s)$ is entered at session $s$'s close and first contributes to $r_{c,s+1}^{(F_k)}$ on session $s+1$; a cross-contract close ratio $P_s(c_k(s)) / P_{s-1}(c_k(s-1))$ is **never** formed.
  - **Deterministic missing-leg / non-positive-price fallback:** If $P_{c,s}^{\text{close}}(c_k(s-1))$ or $P_{c,s-1}^{\text{close}}(c_k(s-1))$ is absent or $\le 0$ (e.g., expired final print or negative WTI `2020-04-20`), fall back to $\ln\!\big(P_{c,s}^{\text{close}}(c_k(s)) / P_{c,s-1}^{\text{close}}(c_k(s))\big)$ if and only if both closes of $c_k(s)$ are strictly positive (`> 0`); otherwise set $r_{c,s}^{(F_k)} = 0.0$ and increment `missing_leg_return_days`.
- **Causal signal (computed on last CME business day of each month at settlement close $t$):**
  - For each eligible root $c$ with $\ge 126$ consecutive daily `(c1, c2)` observations:
    $$\text{BM}_{c,t} = \sum_{s=t-125}^{t} r_{c,s}^{(F1)} - \sum_{s=t-125}^{t} r_{c,s}^{(F2)}$$
  - Cross-sectional demeaned linear rank weights across all $N_t \ge 6$ eligible roots:
    $$w_{c,t} = \frac{\text{rank}(\text{BM}_{c,t}) - \frac{N_t + 1}{2}}{\sum_{j=1}^{N_t} \left|\text{rank}(\text{BM}_{j,t}) - \frac{N_t + 1}{2}\right|}, \qquad \sum_c w_{c,t} = 0, \quad \sum_c |w_{c,t}| = 1$$
  - Positive $w_{c,t}$ -> **LONG prompt same-crop spread `(near − far)`**; negative $w_{c,t}$ -> **SHORT `(near − far)`**.
- **Rebalance cadence & sizing:**
  - **Monthly only (`12` rebalances/year)** on `Open` of `BD 1` of each new month (`--next-open`), rolling cleanly to `(c2, c3)` whenever `c1` enters its `5`-bday pre-FND buffer within the coming month.
  - Volatility-scaled per root by causal `20d` spread volatility (`10%` annualized portfolio vol target), hard stop `3.5 × spread_atr`, `0.50%` per-root stop-risk cap.

---

### Arm `E1a+E1b`: Equal Risk-Parity Combination

- Combines `E1a` (`50%` vol budget) and `E1b` (`50%` vol budget) on shared capital and `40%` combined margin cap; logs correlation between `E1a` and `E1b` daily excess returns explicitly.

---

## 4. Evaluation Protocol, Single-Tier Decision Rule & Holdout Opening Gate

- **Single Deciding Capital Tier (No Tier Shopping):**
  - **Primary (SOLE deciding tier):** **`$250,000` whole-lot CME** (real full-size CME calendar spreads under `25%` SPAN spread margin). **Every pass, kill, and holdout-opening verdict is decided exclusively on the `$250k` whole-lot tier.**
  - **Diagnostic only:** **`$1,000,000` whole-lot CME** is executed and logged in `data/trial_registry.jsonl` for capacity/scaling attribution and honest trial accounting, but **cannot override a `$250k` fail, rescue a killed arm, or authorize opening the holdout**.
- **Walk-forward & multiple-testing discipline:**
  - Purged expanding walk-forward (`5` folds, `purge_days = 5`, `holdout_days = 756` locked `2023-12-13 -> 2026-12-15`).
  - **Every arm and tier** (`$250k` primary AND `$1M` diagnostic = `6` runs) is appended to `data/trial_registry.jsonl` with monotonic `n_trials = max(20, prior_count + 1)` — **zero unregistered diagnostic runs**.
  - Report: Pooled Traded Excess Sharpe, Calendar Pooled Excess Sharpe, PSR (`> 0`), Deflated Sharpe Ratio (DSR at full cumulative $M$), per-root attribution, per-sector attribution, per-year PnL, LOMO drop-top-1 ExSh, ex-2022 net PnL, gross PnL vs. exact itemized commission + slippage, `skipped_rolls`, `missing_leg_return_days`, and average/peak margin utilization.

### Pre-Holdout Decision Table (Decided Strictly on Primary `$250k` Whole-Lot Tier, `<= 2023-12-12`, `--next-open`, Net of Costs)

| Arm | Stage-1 Viability Pass (`$250k` Primary — Informative Only; Does NOT Open Holdout Alone) | Hard Kill Criterion (`$250k` Primary) |
|---|---|---|
| **`E1a` (Index Roll)** | Pooled Traded ExSh $\ge +0.40$, PSR $\ge 0.90$, $\ge 60\%$ positive years, net PnL $> 0$ in $\ge 2$ sectors, LOMO drop-top-1 $> 0$, ex-2022 net $> 0$ | Pooled ExSh $< 0.0$ on `$250k` primary -> **KILL `E1a` permanently** (no sweeping `BD` entry/exit days) |
| **`E1b` (Basis-Mom Spreads)** | Pooled Traded ExSh $\ge +0.40$, PSR $\ge 0.90$, $\ge 3/5$ positive folds, LOMO drop-top-1 $> 0$, ex-2022 net $> 0$, turnover $\le 30$ round-turns/yr/root | Pooled ExSh $< 0.0$ on `$250k` primary -> **KILL `E1b` permanently** (no sweeping lookbacks or quantile cuts) |
| **`E1a+E1b` (Combined)** | Pooled Traded ExSh $\ge +0.50$, PSR $\ge 0.95$, $\ge 3/5$ positive folds, LOMO drop-top-1 $\ge +0.25$, ex-2022 net $> 0$, net $> 0$ in $\ge 2$ sectors | Pooled ExSh $< +0.35$ on `$250k` primary OR fails to beat stronger standalone arm -> do not open holdout |

### Single Unified Holdout-Opening Rule (Unambiguous)
The reserved `2023-12-13 -> 2026-12-15` confirmation holdout remains **LOCKED** unless at least one arm (`E1a`, `E1b`, or `E1a+E1b`) clears **ALL FIVE** holdout criteria **on the primary `$250k` whole-lot tier**:
1. Pooled Traded Excess Sharpe $\ge +0.50$
2. Pooled $\text{PSR}(> 0) \ge 0.95$
3. $\ge 3 / 5$ positive pre-holdout folds
4. LOMO drop-top-1 Pooled ExSh $\ge +0.25$ **and** ex-2022 net PnL $> 0$
5. Positive net PnL in $\ge 2$ distinct sectors

- **Selection rule if multiple arms clear all five criteria:** Exactly **ONE** candidate arm is authorized for the single-shot holdout evaluation — **`E1a+E1b`** if it clears all five criteria and beats the stronger standalone arm; otherwise, the single standalone arm (`E1a` or `E1b`) with the higher primary `$250k` Pooled Traded ExSh.
- **No backdoor holdout opening:** An arm that passes Stage-1 viability (`+0.40 <= ExSh < +0.50` or `0.90 <= PSR < 0.95`) without clearing all five criteria above **does NOT open the holdout**; it is recorded strictly as pre-holdout evidence. A `$1M` diagnostic result **never** opens the holdout.
- Both passes and kills will be committed verbatim in `data/prereg_e1_roll_basis_mom.json` and `data/trial_registry.jsonl`.

---

## 5. Recorded Pre-Holdout Results & Hard Kill Verdict (2026-12-16, Commit `2a63b43` -> `M = 24..29`)

Executed strictly under the frozen specification (`date <= 2023-12-12`, `--next-open`, native CME ICS spread costs, double-entry `max_accounting_residual_usd = $0.0000` on all 6 runs, `skipped_rolls = 0`, `missing_leg_return_days = 0`; artifacts: `data/prereg_e1_roll_basis_mom.json`, `data/trial_registry.jsonl` trials `24..29`). **The reserved `2023-12-13 -> 2026-12-15` confirmation holdout remains STRICTLY LOCKED AND UNTOUCHED (`holdout_authorized: false`).**

### 5.1 Pre-Holdout Performance Ledger (`2015-06-08 -> 2023-12-12`, 5 Purged Folds)

| Tier | Arm | Trial (`M`) | Traded ExSh | Cal ExSh | PSR (>0) | DSR (`M`) | Pos Folds | Trades | Gross PnL | Total Cost (Comm / Slip) | Net PnL | Worst DD | LOMO Drop-Top-1 | Ex-2022 Net | Verdict (`$250k` Primary) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---|
| **`$250k` Primary** | **`E1a`** | `24` | `-1.632` | `-0.717` | `0.016` | `0.0000` | `2/5` | `689` | `+$24,297` | `$98,535` (`$29.8k / $68.8k`) | `-$74,238` | `-11.00%` | `-RB`: `-2.263` | `-$61,279` | **KILL `E1a`** |
| **`$250k` Primary** | **`E1b`** | `25` | `-0.257` | `-0.172` | `0.303` | `0.0049` | `2/5` | `580` | `+$64,328` | `$80,047` (`$23.5k / $56.5k`) | `-$15,719` | `-14.52%` | `-HE`: `-0.803` | `-$39,401` | **KILL `E1b`** |
| **`$250k` Primary** | **`E1a+E1b`** | `26` | `-0.983` | `-0.706` | `0.014` | `0.0000` | `2/5` | `1,016` | `+$31,438` | `$109,365` (`$34.4k / $75.0k`) | `-$77,928` | `-14.59%` | `-RB`: `-0.887` | `-$66,365` | **KILL `E1a+E1b`** |
| `$1M` Diagnostic | `E1a` | `27` | `-1.756` | `-0.632` | `0.030` | `0.0000` | `2/5` | `572` | `+$48,838` | `$306,296` (`$99.3k / $207.0k`) | `-$257,457` | `-10.60%` | `-LE`: `-2.105` | `-$179,662` | *(Diagnostic — fails)* |
| `$1M` Diagnostic | `E1b` | `28` | `-0.215` | `-0.145` | `0.334` | `0.0061` | `2/5` | `633` | `+$297,537` | `$339,094` (`$99.6k / $239.5k`) | `-$41,556` | `-10.35%` | `-HE`: `-0.805` | `-$105,745` | *(Diagnostic — fails)* |
| `$1M` Diagnostic | `E1a+E1b` | `29` | `-0.726` | `-0.539` | `0.053` | `0.0001` | `2/5` | `1,411` | `+$291,694` | `$532,778` (`$163.0k / $369.7k`) | `-$241,084` | `-10.24%` | `-GF`: `-0.936` | `-$218,029` | *(Diagnostic — fails)* |

### 5.2 Sub-Period & Attribution Diagnostics (Logged Without Tuning)
- **Cohort A (`2015–2018`) vs. Full-17 (`2019–2023`) decay (`$250k` primary):**
  - `E1a`: `2015–2018` `+$2,539` (`Cal ExSh +0.060`) vs. `2019–2023` **`-$77,521` (`Cal ExSh -1.262`)**; `0/4` positive sectors (`energy -$17.0k`, `metals -$42.7k`, `grains -$12.5k`, `livestock -$2.0k`).
  - `E1b`: `2015–2018` `+$39,682` (`Cal ExSh +0.775`, `PSR 0.925`; `$1M` `+$159,497` / `+0.754`) vs. `2019–2023` **`-$63,853` (`Cal ExSh -0.792`; `$1M` `-$234,477`)**; only `livestock` net positive (`+$21.2k`), dragged by `metals` (`-$26.2k`, `SI -$31.9k` at `$250k` / `-$126.7k` at `$1M`) and `HO` (`-$29.2k`).
  - `E1a` / `E1b` daily return correlation: `+0.0789` (`$250k`), `+0.0062` (`$1M`) — genuinely orthogonal sleeves, both negative net of realistic spread friction (`124%–406%` cost-to-gross ratio).
- **Binding Conclusion:** Per §4 kill criteria, **`E1a`, `E1b`, and `E1a+E1b` are permanently KILLED** (no sweeping `BD` entry/exit offsets, lookbacks, or root exclusions). Across **29 registered walk-forward trials** spanning flat-price carry/trend (`H5/H6/B1/C1`), tactical calendar spreads (`D1a/D1b`), index roll calendars (`E1a`), and basis-momentum spreads (`E1b`), physical commodity strategies consistently fail to clear honest next-open execution costs. Holdout stays **LOCKED**; live capital remains **BLOCKED**.
