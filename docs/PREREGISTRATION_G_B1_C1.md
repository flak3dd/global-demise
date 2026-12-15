# MacroSentiment Alpha v3.2 — Frozen Pre-Registration: Step G, then B1 + C1

- **Status:** **FROZEN** (adopted 2026-12-15 prior to implementing or executing any `B1` or `C1` code)
- **Baseline commit:** `dfc62f0` (Step G machinery; prior reference `ebea58b`)
- **Live capital status:** **BLOCKED** (unchanged; passing any threshold below is research evidence only and never authorises live capital)
- **Dataset:** Licensed multi-contract curve archive `data/licensed_curve` (`804,801` rows across 8 CME/COMEX/NYMEX/CBOT roots, `2008-02-21 -> 2026-12-14`, strict audit `overall_carry_active_pct = 93.45%`, all 8 roots `PASS`)

---

## 0. Resolved Pre-Freeze Data Checks (`⚠` Audits — Both PASS)

Prior to freezing, the 2027–2028 contract tail was backfilled (`67` contracts via Barchart Premier) and audited across all 8 roots:

| Root | Delivery Cycle Months | `2015–26` `>=12m` | `2015–26` Exact `+12m` Same-Month | `2019–26` (`2,000d`) Exact `+12m` Same-Month |
|---|---|---:|---:|---:|
| `CL` | 12 (`F..Z`) | 100.0% | 100.0% | 100.0% |
| `GC` | 6 (`G,J,M,Q,V,Z`) | 100.0% | 91.7% | 100.0% |
| `NG` | 12 (`F..Z`) | 100.0% | 100.0% | 100.0% |
| `SI` | 5 (`H,K,N,U,Z`) | 95.2% | 86.8% | 100.0% |
| `HG` | 5 (`H,K,N,U,Z`) | 98.0% | 98.0% | 100.0% |
| `ZC` | 5 (`H,K,N,U,Z`) | 83.5% | 81.7% | 100.0% |
| `ZS` | 5 (`F,H,K,N,X`) | 91.0% | 81.9% | 100.0% |
| `ZW` | 5 (`H,K,N,U,Z`) | 90.4% | 90.4% | 100.0% |

1. **Curve tenor check (`PASS`):** All 8 roots carry exact `+12m` same-calendar-month pairs (`F(m, Y)` vs `F(m, Y+1)`) on `100.0%` of `2019–26` sessions and `81.7%–100.0%` of `2015–26` sessions.
2. **Contract-month identification check (`PASS`):** Every normalized CSV carries explicit 4-digit contract symbols (`CLM2019`, `ZCZ2025`, etc.), allowing exact same-delivery-month `+12m` pairing with zero mechanical seasonal adjustment.

---

## 1. Step G — Validation Machinery (Completed & Verified)

- **Staggered-entry traded-fold walk-forward:** `--folds 4 --purge-days 5 --holdout-days 756 --min-active-roots 4`. Pre-holdout window: `2015-04-09 -> 2023-12-08` (`2,185` OOS days across 4 active folds; `0` dead folds).
- **Holdout lock:** Tail `756` sessions (`2023-12-11 -> 2026-12-14`) carved out and guarded by one-shot `HoldoutLock` (`data/holdout_consumed.jsonl`). Evaluated at most once, **only if** `B1+C1` clears `pooled ExSh >= 0` on pre-2023 folds.
- **Standard attribution:** Every run emits per-root & per-fold gross PnL, net PnL (including overnight next-open gaps), explicit costs, fills, eligible/active roots, and entry gate block counts.
- **Trial registry & DSR:** Append-only `data/trial_registry.jsonl` with Deflated Sharpe computed against global research count `M >= 20` (accounting for prior remediation & fear-calibration trials; counter never resets). Monitored by `scripts/watchdog.py` (including `CRITICAL holdout_reused` alert).
- **Fixed evaluation settings:** Licensed data (`data/licensed_curve`); `--next-open` fills; costs included; `$250k` whole-lot CME `balanced` primary endpoint (`$250k` fractional reported purely as a diagnostic, not judged); fear sizing untouched (`kappa = 0.50`, `ANXIETY = 0.90`, `floor = 0.35`, `sigma_target = 0.10`, `book_risk_frac = 0.006`, `dir_k_stop = 4.0`).
- **Step G Baseline Verification (`PASS` — `data/step_g_baseline_licensed_250k_cme.json`):**
  - `H5-only`: Traded Pooled ExSh = **`-0.636`** (Cal `-0.431`, PSR `0.103`, DSR `0.0008@M=20`, 1/4 pos, `952` fills)
  - `H6-only`: Traded Pooled ExSh = **`-0.536`** (Cal `-0.424`, PSR `0.105`, DSR `0.0008@M=20`, 1/4 pos, `1,419` fills)
  - `H5+H6` (`Base`): Traded Pooled ExSh = **`-0.335`** (Cal `-0.253`, PSR `0.228`, DSR `0.0041@M=20`, 2/4 pos, `1,017` fills)
  - Ordering reproduced exactly (`H5-only < H6-only < H5+H6`, all negative pooled).

---

## 2. Step B — Carry Re-Expression (Frozen Variant: `B1`)

Changes vs current `H5`, and **only** these:
1. **Cross-sectional demeaned rank weights:** On each rebalance date, rank eligible roots ascending by annualized curve slope (`1..K`, ties averaged), compute demeaned ranks `d_i = r_i - (K + 1) / 2` (exact `sum(d_i) == 0`), and scale into `[-1, +1]` via `w_i = d_i / max_j(|d_j|)`. Require `K >= 4` eligible roots; otherwise all `B1` weights are `0.0`.
2. **Exact 12-month same-calendar-month slope:** For each root with front active contract `(Y, m)` at settlement close `f1 > 0` and exact same-month `+12m` contract `(Y + 1, m)` at settlement close `f12m > 0`, slope is `s_r = log(f1 / f12m) / (tau12m - tau1)` (positive = backwardation, negative = contango).
3. **Missing `+12m` fallback (frozen):** If exact `F(m, Y+1)` is unavailable or non-positive on a month-end (early `2015–18` sessions), omit that root from that month-end's cross-sectional rank (`w = 0.0` for that month) so an old-crop/new-crop spread is never mixed into the ranking.
4. **Monthly rebalance on the last CME business session of the month:** Determined strictly causally from the exchange holiday calendar (`next_cme_bday(d).month != d.month`; zero future bar peeking). Target base risk units update only on month-end (carried causally from calibration/purge into OOS); intra-month days allow only safety/risk-reducing updates (fear/regime shrink, pre-event trim, circuit breaker, disaster stops, calendar rolls).
5. **No mechanical seasonal adjustment:** Seasonality is handled purely by same-delivery-month `+12m` contract selection.
6. **Excluded from `B1`:** Positive-only basis-momentum (`B2`, deferred) and inventory conditioning (`B3`, deferred).

---

## 3. Step C — Trend Redesign (Frozen Variant: `C1`)

Changes vs current `H6`, and **only** these:
1. **Medium-speed lookbacks only (frozen amendment):** Signal is the equal-weight average over frozen **`(42, 63, 126)` sessions (2m / 3m / 6m)**:
   `c1_raw = (1 / 3) * sum_{L in (42, 63, 126)} tanh(r_L / max(vol_fc_ann * sqrt(L / 252), 1e-4))`
   (missing lookbacks contribute `0` rather than re-weighting available legs). The `21`-day and `252`-day legs are removed, not reweighted.
2. **Target smoothing + 10% no-trade band:** Smooth the continuous vol-scaled directional risk unit `u_raw(t) = c1_raw(t) / max(vol_fc_ann(t), 0.05)` using a `10`-session half-life EWMA (`alpha = 1 - 0.5**(1/10)`), then multiply by live equity, `sigma_target`, cluster scaling, and instantaneous safety multipliers (`m_fear`, `m_regime`, `m_cb`, `m_corr`, `m_event`) so safety de-risking never lags. Trade only when the capped continuous target moves by more than **`10%`** of `max(|q_target|, |q_ref|)` from the last traded target reference (full exits to `0`, sign flips, and hard safety cap reductions always pass).
3. **Correlation-aware cluster vol scaling (frozen clusters):**
   - `energy = (CL, NG)`
   - `metals = (GC, SI, HG)`
   - `grains = (ZC, ZS, ZW)`
   Using strictly prior causal daily returns, compute within-cluster average pairwise correlation `rho_c` (clamped `[0, 0.95]`, fallback `0.50`) and between-cluster average pairwise correlation `rho_b` (clamped `[0, 0.95]`, fallback `0.15`). For root `i` in active cluster `c` (`k_c` active roots, `C` active clusters):
   `n_eff_cluster(i) = sqrt(C * (1 + (C - 1) * rho_b)) * sqrt(k_c * (1 + (k_c - 1) * rho_c))`.
4. **Fear overlay untouched:** `kappa = 0.50`, `ANXIETY = 0.90`, `floor = 0.35`. Replacing fear-shrink with strategy-level vol scaling is deferred to `C2`.

---

## 4. The Four-Run Pre-Holdout Comparison & Risk-Parity Combination (`B1+C1`)

Evaluated identically under Step G (`--next-open`, `$250k` whole-lot CME, pre-2023 folds `2015-04-09 -> 2023-12-08`, holdout untouched):

| Run | Definition | Role |
|---|---|---|
| `Base` | Current `H5+H6` under Step G | Control (`-0.335` traded pooled ExSh) |
| `B1` | Carry re-expression alone | Tests whether cross-sectional 12m monthly carry beats `H5-only` (`-0.636`) |
| `C1` | Trend redesign alone | Tests whether medium-speed smoothed cluster-scaled trend beats `H6-only` (`-0.536`) |
| `B1+C1` | Causal inverse-vol risk-parity blend of `B1` and `C1` sleeve books | Candidate successor |

**Risk-parity sleeve combination (`B1+C1`):** Track strictly causal daily shadow returns `r_B1(t)` and `r_C1(t)` of the two continuous sleeve target books (`Ewma(halflife=20)` annualized vol `sigma_B1`, `sigma_C1`, floor `0.01`, fallback `0.5/0.5` before `20` observations). Compute inverse-vol sleeve weights `w_B1 = (1/sigma_B1) / (1/sigma_B1 + 1/sigma_C1)` clamped to `[0.20, 0.80]`, `w_C1 = 1 - w_B1`, and diversification multiplier `DM = min(sqrt(2), 1 / sqrt(w_B1^2 + w_C1^2 + 2*w_B1*w_C1*max(0, rho_BC)))` from strictly prior sleeve correlation `rho_BC`. Combine at the continuous target-contract level `q_comb = DM * (w_B1 * q_B1 + w_C1 * q_C1)` before applying all hard safety caps, quantization, no-trade band, and entry gates.

---

## 5. Pass Margins & Kill Criteria (Frozen)

1. **`B1` passes its step** iff:
   - Traded pooled ExSh beats `H5-only` (`-0.636`) by **`>= +0.30`** (i.e. `>= -0.336`), **AND**
   - Grains (`ZC/ZS/ZW`) are no longer the dominant loss source in per-root attribution (improvement solely from `ZC` trading fewer lots at the same per-trade loss is a **FAIL**).
   - **Kill B:** If `B1` fails, do NOT iterate slope tenor, rank weighting, or rebalance frequency on this sample. Carry on 8 markets is exhausted and waits for breadth (Option A).
2. **`C1` passes its step** iff:
   - Traded pooled ExSh beats `H6-only` (`-0.536`) by **`>= +0.30`** (i.e. `>= -0.236`), **AND**
   - Turnover (total fills and notional traded) is **`<=` current `H6-only`** (`<= 1,419` fills on pre-holdout folds).
   - **Kill C:** If `C1` fails, do NOT sweep lookbacks or band widths. Trend waits for breadth (Option A).
3. **`B1+C1` continuation bar:**
   - Continue only if **`B1+C1` traded pooled ExSh `>= 0.00`** on pre-2023 folds, **AND** when the one-shot `2023–26` confirmation holdout is opened once, holdout ExSh **`>= 0.00`**.
   - If `B1+C1 < 0` on pre-2023 folds, **do not open the holdout for further tuning** — commit the failure artifacts transparently and pivot to **Option A** (breadth expansion to 28–35 markets).
4. **No cheating levers:** No root deletion, no `sigma_target` increase, no `ANXIETY` lift, no profile switch to `active`, no hiding failed runs. Every run enters `data/trial_registry.jsonl` and is committed as a repo artifact regardless of pass/fail.

---

## 6. Executed Results & Verdict (2026-12-15, Commit `0d19916`)

- **Verdict:** **`KILL B` + `KILL C` — `B1+C1` FAILED pre-holdout continuation (`-0.146 < 0.00`).**
- **Holdout status:** **`2023-12-11 -> 2026-12-14` (`756d`) NOT OPENED** (`data/holdout_consumed.jsonl` absent; `holdout_evaluations = 0`).
- **Live capital status:** **BLOCKED** (unchanged).
- **Trial registry:** `data/trial_registry.jsonl` rows `trial_no = 2` (`B1`), `3` (`C1`), `4` (`B1+C1`), DSR evaluated at `M = 20`.
- **Artifacts committed:** `data/prereg_bc_comparison_250k_cme.json` (primary), `data/prereg_bc_comparison_250k_frac.json` (fractional diagnostic).

### Primary Endpoint (`$250k` Whole-Lot CME, `--next-open`, 4 Pre-Holdout Folds `2015-04-09 -> 2023-12-08`)

| Arm | Traded ExSh | Cal ExSh | PSR (>0) | DSR (`M=20`) | Pos Folds | Fills | Cost (USD) | Grains Net (Loss Share) | `ZC` Net / Fills (`$/fill`) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `H5-only` (ref) | `-0.636` | `-0.431` | `0.103` | `0.0008` | `1/4` | `952` | `$4,051` | `-$10,288` (`63.0%`) | `-$8,206 / 156` (`-$52.60`) |
| `H6-only` (ref) | `-0.536` | `-0.424` | `0.105` | `0.0008` | `1/4` | `1,419` | `$4,309` | `-$6,056` (`33.3%`) | `-$5,835 / 132` (`-$44.20`) |
| `Base` (`H5+H6`) | `-0.335` | `-0.253` | `0.228` | `0.0041` | `2/4` | `1,017` | `$3,344` | `-$9,161` (`75.6%`) | `-$7,916 / 116` (`-$68.24`) |
| **`B1`** | **`-0.140`** | `-0.068` | `0.420` | `0.0179` | `2/4` | `356` | `$1,279` | `-$2,457` (`35.8%`) | `-$1,780 / 30` (`-$59.33`) |
| **`C1`** | **`-0.710`** | `-0.518` | `0.063` | `0.0003` | `1/4` | `984` | `$3,256` | `-$6,558` (`30.1%`) | `-$5,479 / 96` (`-$57.07`) |
| **`B1+C1`** | **`-0.146`** | `-0.113` | `0.369` | `0.0127` | `2/4` | `998` | `$3,338` | `-$8,347` (`78.2%`) | `-$7,083 / 96` (`-$73.78`) |

### Diagnostic Shadow (`$250k` Fractional CME, Reported Only — Not Judged)

| Arm | Traded ExSh | Cal ExSh | PSR (>0) | DSR (`M=20`) | Pos Folds | Fills | Cost (USD) | Grains Net (Loss Share) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `H5-only` (ref) | `-0.516` | `-0.429` | `0.102` | `0.0007` | `1/4` | `5,175` | `$8,553` | `-$21,832` (`73.3%`) |
| `H6-only` (ref) | `-0.496` | `-0.413` | `0.112` | `0.0009` | `1/4` | `6,996` | `$9,378` | `-$14,263` (`44.1%`) |
| `Base` (`H5+H6`) | `-0.562` | `-0.468` | `0.084` | `0.0005` | `0/4` | `6,151` | `$7,137` | `-$18,369` (`64.7%`) |
| **`B1`** | **`+0.103`** | `+0.081` | `0.594` | `0.0481` | `2/4` | `1,633` | `$2,929` | `-$4,488` (`54.6%`) |
| **`C1`** | **`-0.516`** | `-0.430` | `0.103` | `0.0008` | `1/4` | `6,151` | `$5,901` | `-$15,664` (`50.0%`) |
| **`B1+C1`** | **`-0.190`** | `-0.158` | `0.320` | `0.0089` | `2/4` | `5,538` | `$7,306` | `-$17,304` (`89.2%`) |

### Kill-Criteria Evaluation & Next Path

1. **`B1` — FAIL (`KILL B`):** Beat `H5-only` by `+0.496` whole-lot (`+0.619` fractional) and cut turnover by `63%`, confirming cross-sectional 12m monthly carry is structurally superior to time-series F1–F3 carry — **but** remained negative whole-lot (`-0.140`), failed the anti-volume-trick clause (`ZC` lost `-$59.33/fill` vs `H5`'s `-$52.60/fill`), and still lost `-$4,488` (`54.6%` loss share) in grains even when fractional sizing enabled all 8 roots (`+0.103`, `DSR = 0.048`). Per §5, do not tune carry parameters further on 8 markets.
2. **`C1` — FAIL (`KILL C`):** Cut fills by `30.7%` (`984 <= 1,419`), **but** degraded pooled ExSh (`-0.710` vs `-0.536`, `dH6 = -0.174`; fractional `-0.516` vs `-0.496`). Per §5, do not sweep trend lookbacks or bands on 8 markets.
3. **`B1+C1` — FAIL (`Pivot to Option A`):** Pooled ExSh `-0.146 < 0.00` (fractional `-0.190 < 0.00`), with grains driving `78.2%` (whole-lot) / `89.2%` (fractional) of all losses. Holdout remains unopened; **8-market carry+trend surgery is closed, and Option A (breadth expansion to 20–35+ cross-asset markets including rates, FX, equity indices, softs, livestock, and refined energy) becomes the primary development path.**

