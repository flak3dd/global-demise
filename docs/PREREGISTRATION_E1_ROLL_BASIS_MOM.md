# Program E1 Pre-Registration: Forced Passive Index Roll (`GSCI`) & Cross-Sectional Basis-Momentum Calendar Spreads

- **Status:** **FROZEN DRAFT — READY FOR REVIEW BEFORE FIRST RUN** (zero pre-holdout return metrics computed or inspected)
- **Date drafted:** 2026-12-16
- **Baseline commit:** `d52023b` (+ governance/GDELT hygiene guards)
- **Dataset:** `data/licensed_cme31/` (17 CME physical commodities with licensed `F1/F2/F3` contract histories; `2008-02-21 -> 2026-12-15`)
- **Holdout protection:** Tail `756` trading days (`2023-12-13 -> 2026-12-15`) remain **STRICTLY LOCKED AND UNTOUCHED** (`data/holdout_consumed.jsonl` absent). Every signal, volatility estimator, and evaluation window in Program E1 is hard-firewalled to `date <= 2023-12-12`.
- **Live capital status:** **BLOCKED**, unchanged. Passing any pre-holdout criterion below earns only the right to evaluate the single-shot confirmation holdout and 13-check gate — never live capital directly.

---

## 1. Strategic Motivation (Escaping Crowded Flat-Price Beta)

Six prior pre-registered commodity programmes (`H5+H6`, `B1`, `C1`, `B1+C1`, `Option D1a/D1b`, `Option A/A-2` `commodities17`) established two hard facts on licensed CME data under `--next-open` fills:

1. **Outright directional commodity carry & trend fail net of costs** across both 8 and 17 markets (all negative pre-holdout across whole-lot and fractional tiers).
2. **Physical calendar spreads showed broad gross profitability in `D1b` (`+\$37,303` gross across 5 of 6 roots: `ZS +\$24.3k`, `ZW +\$6.6k`, `ZC +\$6.5k`, `CL +\$5.5k`, `NG +\$0.8k`)**, and failed net (`-\$18,238`) purely because a high-turnover 5-day breakout trigger churned `153` trades for `\$55,540` in transaction costs (`149%` of gross PnL).

Program **E1** attacks **two structurally forced, zero-flat-price-beta mechanisms** using the exact `F1/F2/F3` contract series already on disk:
1. **`E1a` — Mandated Passive Index Roll Liquidity Provision (S&P GSCI Roll Calendar):** Harvests price-insensitive front-spread selling by passive commodity index funds (`>\$150B` mandated by prospectus to roll `F1 -> F2` on business days `5–9` of roll months) via deterministic pre-roll anticipation and post-roll liquidity rebound.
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

### Shared Execution, Roll Hygiene & Cost Model (Matches Frozen Option D)
- **Execution timing:** Strictly `--next-open`. Signals evaluated at settlement close $t$ execute at the exact same-pair `(near, far)` Open price on session $t+1$.
- **Native CME ICS spread costs (conservative):** `\$4.50/side` (`\$9.00` round-turn commission for 2 full-size CME legs) + `1` tick spread slippage per side (`2` ticks round-turn; `2×` under stressed spread volatility when `spread_atr > 1.5 × median_60d`).
- **Margin & caps:** `25%` of full outright initial margin (conservative `75%` CME SPAN intra-commodity credit; `1.5×` when stressed), `40%` portfolio margin ceiling, hard cap `10` spread lots per root (`\$250k` tier) / `40` lots per root (`\$1M` tier).
- **Mandatory pre-roll / FND guard:** No position may remain open within `5` US business days of `min(FND, LTD)` of the near leg; any position approaching the `5`-business-day buffer exits at `Open` on `roll_date`.
- **Crop-year hygiene:** Grain old-crop/new-crop bridge pairs (`ZC N→U/Z`, `ZS N→X`, `ZW/KE K→N`) are flagged (`same_crop_year=False`) and excluded from `E1b` entries (using same-crop `(c2, c3)` instead when available; otherwise flat for that month).

---

### Arm `E1a`: Forced Passive Index Roll Liquidity Provision (S&P GSCI Schedule)

- **Universe (12 canonical S&P GSCI CME roots):** `CL, RB, HO, NG` (Energy), `GC, SI, HG` (Metals), `ZC, ZS, ZW` (Grains), `LE, HE` (Livestock). *(Non-GSCI / low-weight `PL, GF, ZM, ZL, KE` excluded upfront by published index membership, not results.)*
- **Roll-month identification:** Published S&P GSCI roll calendar — the calendar month immediately preceding each GSCI-active contract expiry (all 12 months for `CL, RB, HO, NG`; standard GSCI active months `H, K, N, U, Z` for `ZC/ZW/SI/HG`, `F, H, K, N, X` for `ZS`, `G, J, M, Q, V, Z` for `GC/LE`, `G, J, M, N, Q, V, Z` for `HE`).
- **Deterministic two-phase calendar legs (exact same-pair `c_out − c_in`):**
  1. **Phase 1 (Pre-Roll Anticipation):** Enter **SHORT `(c_out − c_in)`** on `Open` of **US business day 1** of the roll month -> exit on `Open` of **business day 6** (captures pre-roll front-spread compression from index anticipation and opening roll day).
  2. **Phase 2 (Post-Roll Rebound / Liquidity Provision):** Enter **LONG `(c_out − c_in)`** on `Open` of **business day 9** (final day of mandated GSCI selling) -> exit on `Open` of **business day 14** (5 sessions later, capturing physical hedger mean reversion). *Skipped cleanly if `business day 14` breaches the `5`-business-day FND/LTD buffer on `c_out`.*
- **Sizing & risk control:**
  - Causal `20`-session EWMA spread volatility (`spread_atr_14` / `std_20` strictly `t-1`), targeting `10%` annualized portfolio vol divided by $\sqrt{N_{\text{active}}}$, hard stop at `3.0 × spread_atr` (executed intrabar on next session without fake gap shift), `0.50%` max stop-risk per trade.

---

### Arm `E1b`: Monthly Cross-Sectional Basis-Momentum Calendar Spreads

- **Universe (all 17 CME commodities):** `CL, NG, RB, HO, GC, SI, HG, PL, ZC, ZS, ZW, ZM, ZL, KE, LE, GF, HE`.
- **Causal signal (computed on last US business day of each month at settlement close $t$):**
  - For each eligible root $c$ with $\ge 126$ consecutive daily `(c1, c2)` observations (using held-contract daily log returns on each active leg to prevent roll-seam contamination):
    $$\text{BM}_{c,t} = \sum_{s=t-125}^{t} r_{c,s}^{(F1)} - \sum_{s=t-125}^{t} r_{c,s}^{(F2)}$$
  - Cross-sectional demeaned linear rank weights across all $N_t \ge 6$ eligible roots:
    $$w_{c,t} = \frac{\text{rank}(\text{BM}_{c,t}) - \frac{N_t + 1}{2}}{\sum_{j=1}^{N_t} \left|\text{rank}(\text{BM}_{j,t}) - \frac{N_t + 1}{2}\right|}, \qquad \sum_c w_{c,t} = 0, \quad \sum_c |w_{c,t}| = 1$$
  - Positive $w_{c,t}$ -> **LONG prompt same-crop spread `(near − far)`**; negative $w_{c,t}$ -> **SHORT `(near − far)`**.
- **Rebalance cadence & sizing:**
  - **Monthly only (`12` rebalances/year)** on the first trading session `Open` of each new month (`--next-open`), rolling cleanly to `(c2, c3)` whenever `c1` enters its `5`-bday pre-FND buffer within the coming month.
  - Volatility-scaled per root by causal `20d` spread volatility (`10%` annualized portfolio vol target), hard stop `3.5 × spread_atr`, `0.50%` per-root stop-risk cap.

---

### Arm `E1a+E1b`: Equal Risk-Parity Combination

- Combines `E1a` (`50%` vol budget) and `E1b` (`50%` vol budget) on shared capital and `40%` combined margin cap; logs correlation between `E1a` and `E1b` daily excess returns explicitly.

---

## 4. Evaluation Protocol, Multiple-Testing Deflation & Pass / Kill Criteria

- **Walk-forward & multiple-testing discipline:**
  - Purged expanding walk-forward (`5` folds, `purge_days = 5`, `holdout_days = 756` locked `2023-12-13 -> 2026-12-15`).
  - **Every single arm and capital tier** (`\$250k` whole-lot primary AND `\$1M` whole-lot institutional diagnostic) is appended to `data/trial_registry.jsonl` with monotonic `n_trials = max(20, prior_count + 1)` — **zero unregistered diagnostic runs**.
  - Report: Pooled Traded Excess Sharpe, Calendar Pooled Excess Sharpe, PSR (`> 0`), Deflated Sharpe Ratio (DSR at full cumulative $M$), per-root attribution, per-sector attribution, per-year PnL, LOMO drop-top-1 ExSh, ex-2022 net PnL, gross PnL vs. exact itemized commission + slippage, and average/peak margin utilization.

### Pass Criteria (Pre-Holdout `<= 2023-12-12`, `--next-open`, Net of Costs)

| Arm | Pass Bar (Pre-Holdout, Whole-Lot `\$250k` or `\$1M`) | Hard Kill Criterion |
|---|---|---|
| **`E1a` (Index Roll)** | Pooled Traded ExSh $\ge +0.40$, PSR $\ge 0.90$, $\ge 60\%$ positive years, net PnL $> 0$ in $\ge 2$ sectors, LOMO drop-top-1 $> 0$, ex-2022 net $> 0$ | Pooled ExSh $< 0.0$ across both tiers -> **KILL `E1a` permanently** (no sweeping BD entry/exit days) |
| **`E1b` (Basis-Mom Spreads)** | Pooled Traded ExSh $\ge +0.40$, PSR $\ge 0.90$, $\ge 3/5$ positive folds, LOMO drop-top-1 $> 0$, ex-2022 net $> 0$, turnover $\le 30$ round-turns/yr/root | Pooled ExSh $< 0.0$ across both tiers -> **KILL `E1b` permanently** (no sweeping lookbacks or quantile cuts) |
| **`E1a+E1b` (Combined)** | Pooled ExSh $\ge +0.50$, PSR $\ge 0.95$, $\ge 3/5$ positive folds, LOMO drop-top-1 $\ge +0.25$, net $> 0$ in $\ge 2$ sectors | Fails to beat stronger standalone arm OR Pooled ExSh $< +0.35$ -> do not open holdout |

### Holdout Opening Gate
The reserved `2023-12-13 -> 2026-12-15` holdout remains **LOCKED** unless `E1a`, `E1b`, or `E1a+E1b` clears **ALL** combined criteria above (`ExSh >= +0.50`, `PSR >= 0.95`, `>= 3/5` positive folds, LOMO `>= +0.25`, `>= 2` profitable sectors). Both passes and kills will be committed verbatim in `data/prereg_e1_roll_basis_mom.json` and `data/trial_registry.jsonl`.
