# Option A-2 Pre-Registration: Financial Smoothed Trend (`C1`) & Commodity Carry/Trend Isolation on 31 Licensed CME Markets

- **Date frozen:** 2026-12-15 (prior to running any A-2 evaluation)
- **Baseline commit:** `28b7d83`
- **Dataset:** `data/licensed_cme31/` (31/31 CME Group `GLBX.MDP3` markets audited `PASS`, `2008-02-21 -> 2026-12-15`, 17 commodities `94.4%` F1/F2/F3 active carry, 14 quarterly financials `2,582–3,363` bars)
- **Pre-run `f12m` data audit (logged before freezing):** 15/17 physical commodities carry `81.7%–99.9%` 12-month same-month curve coverage; `PL` carries `62.7%` and `GF` carries `5.8%` (CME Feeder Cattle lists ~8–10 months forward). `B1` (`b1_curve_slope_12m`) handles missing `f12m` natively by excluding unpriced roots from that month's cross-sectional rank without fabricating slopes.
- **Holdout protection:** The tail `756` trading days (`2023-12-13 -> 2026-12-15`) remain **STRICTLY RESERVED AND UNTOUCHED** (`data/holdout_consumed.jsonl` absent).
- **Live capital status:** **BLOCKED**, unchanged.

---

## 1. Motivation (From Option A Baseline `28b7d83`)

Option A baseline (Trials 8–10, `--next-open`, 5 purged folds, pre-holdout) established two empirical facts:
1. **`Arm_B_financials14` (`trend_only`) is genuinely positive** (`+0.293` ExSh whole-lot `\$250k`; `+0.379` ExSh fractional with `12/14` markets net positive, `4/4` equities and `4/4` US Treasuries positive), but suffers from:
   - **High turnover drag:** `base` trend includes the fast 21-day leg with no position smoothing (`4,399` whole-lot / `14,088` fractional fills; FX made `+\$3.5k–\$4.7k` gross but lost net after `\$5.1k–\$5.8k` of friction).
   - **Treasury contract granularity at `\$250k` whole-lot:** Full-size `ZT/ZF/ZN/ZB` require `\$310k–\$745k` per lot under balanced 4-ATR / 0.6% stop-risk caps (`0` fills at `\$250k` whole-lot).
2. **`Arm_A_commodities17` (`H5+H6`) lost money in every fold** (`-1.044` whole-lot; `-0.777` fractional, `0/5` positive folds, `-\$22,574` gross loss), dragging `Arm_C_cme31` negative.

Option A-2 tests **zero new hyperparameters** — reusing only already-frozen sleeve definitions (`C1`, `H6-only`, `B1+C1`) across the 31-market licensed CME dataset.

---

## 2. Frozen Evaluation Protocol

- **Engine settings:** `balanced` profile (`sigma_target=0.10`, `book_risk_frac=0.006`, `fear_kappa=0.50`, `fear_floor=0.35`, `anxiety_mult=0.90`), `margin_model="cme"`, `edge_cost_gate_enabled=True`, tactical sleeves `H1/H3/H2b` disabled (clean direction-book attribution), `--next-open` fill gap accounting.
- **Validation:** 5 purged expanding-window walk-forward folds (`purge_days=5`, `holdout_days=756`, `min_active_roots_for_oos=4`), traded-day Pooled Excess Sharpe, PSR, and Deflated Sharpe Ratio (DSR) against cumulative `data/trial_registry.jsonl` count ($M = 11..14$).
- **Capital tiers reported (no synthetic fake micros):**
  1. **Primary (`\$250k` whole-lot CME):** Registered in `data/trial_registry.jsonl` (Trials 11–14).
  2. **Institutional whole-lot diagnostic (`\$1,000,000` whole-lot CME):** Real exchange contracts only — unlocks full-size `ZT/ZF/ZN/ZB` and all 17 commodities without fractional modeling.
  3. **Fractional diagnostic (`\$250k` fractional CME):** Pure granularity-free signal check.

---

## 3. Four Pre-Registered Arms & Pass / Kill Criteria

| Arm ID | Universe | Sleeve | Trial # | Purpose | Pass Criterion (Pre-Holdout) | Kill Criterion |
|---|---|---|---:|---|---|---|
| **`A2_fin14_C1`** | `financials14` | `C1` (`42/63/126` EWMA-10d + 10% band + cluster $N_{\text{eff}}$) | 11 | Cut FX/equity turnover while preserving or improving financial trend | Fills reduced $\ge 40\%$ vs `Arm_B` AND Pooled ExSh $\ge +0.35$ (`\$250k` whole-lot) or $\ge +0.50$ (`\$1M` whole-lot) | Fails to cut fills $\ge 40\%$ OR fails to beat `Arm_B` (`+0.293` / `+0.379`) |
| **`A2_comm17_H6`** | `commodities17` | `H6-only` (`H5` disabled) | 12 | Isolate whether `-\$22.6k` commodity loss came from `H5` time-series carry | Pooled ExSh $\ge +0.10$ (`\$1M` whole-lot & fractional) with $\ge 3/5$ positive folds | Pooled ExSh $< 0.0$ across both whole-lot and fractional -> retire `H6` base trend on commodities |
| **`A2_comm17_B1C1`** | `commodities17` | `B1+C1` (17-market cross-sectional 12m carry + `C1`) | 13 | Test if 17-market breadth rescues cross-sectional carry + smoothed trend | Pooled ExSh $\ge +0.20$ (`\$1M` whole-lot & fractional) with $\ge 3/5$ positive folds | Pooled ExSh $< 0.0$ across both whole-lot and fractional -> **permanently retire commodity direction sleeves** |
| **`A2_cme31_B1C1`** | `cme31` | `B1+C1` (17-comm `B1` + 31-market `C1`) | 14 | Full 31-market multi-asset risk-parity candidate | Beats `A2_fin14_C1` on Pooled ExSh & Worst DD at `\$1M` whole-lot, with Pooled ExSh $\ge +0.50$ and PSR $\ge 0.90$ | Fails to beat `A2_fin14_C1` -> drop commodities from multi-asset sleeve and focus on financial trend |

---

## 4. Holdout Opening Gate

The reserved `2023-12-13 -> 2026-12-15` confirmation holdout remains **LOCKED** unless at least one arm clears **ALL** of:
- Real-contract whole-lot (`\$250k` or `\$1M`) Pooled Excess Sharpe $\ge +0.50$
- Pooled PSR $\ge 0.90$
- $\ge 3 / 5$ positive pre-holdout folds
- Positive net PnL in $\ge 2$ distinct sectors

All results (passes and kills) are committed as JSON artifacts alongside `data/trial_registry.jsonl`.

---

## 5. Recorded Pre-Holdout Results & Verdict (2026-12-16, Audited Commit `d52023b`)

Re-run cleanly after the `d52023b` forensic fixes (full 2006+ CFTC COT pagination, `prefer_micro=False` on `inst_1m_whole`, exact roll-cost reconciliation, intrabar stop gap exemption, and monotonic `M >= 20` DSR registration across all tiers — `data/option_a2_cme31_sleeves_preholdout.json`, `data/trial_registry.jsonl` through `M = 23`). **The reserved `2023-12-13 -> 2026-12-15` confirmation holdout remains STRICTLY UNTOUCHED (`holdout_untouched: true`).**

| Tier | Arm | Traded | Pooled ExSh | PSR (>0) | DSR (`M`) | Pos Folds | Fills | Gross PnL | Cost | Net PnL | Worst DD | Verdict |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| **`\$250k` Whole** (`prefer_micro=True`) | `A2_fin14_C1` | `10/14` | `+0.175` | `0.690` | `0.081` (`20`) | `2/5` | `2,704` | `+\$15,592` | `\$4,357` | `+\$11,234` | `-2.33%` | **FAIL** (fills `-38.5% < 40%`; Rates `0` lots) |
| **`\$250k` Whole** | `A2_comm17_H6` | `9/17` | `-0.015` | `0.485` | `0.026` (`20`) | `2/5` | `1,218` | `+\$5,555` | `\$4,880` | `+\$674` | `-0.83%` | **FAIL** |
| **`\$250k` Whole** | `A2_comm17_B1C1` | `9/17` | `+0.156` | `0.671` | `0.073` (`20`) | `2/5` | `1,223` | `+\$11,896` | `\$5,304` | `+\$6,592` | `-1.51%` | **FAIL** |
| **`\$250k` Whole** | `A2_cme31_B1C1` | `18/31` | `+0.148` | `0.671` | `0.073` (`20`) | `2/5` | `2,316` | `+\$14,178` | `\$6,617` | `+\$7,560` | `-1.84%` | **FAIL** |
| **`\$1M` Whole** (`prefer_micro=False`) | **`A2_fin14_C1`** | **`14/14`** | **`+0.733`** | **`0.979`** | **`0.550` (`20`)** | **`5/5`** | **`1,682`** | **`+\$162,554`** | **`\$15,531`** | **`+\$147,023`** | **`-2.78%`** | **Clears §4 Holdout Gate** *(Equities `+\$67.5k`, Rates `+\$70.4k`, FX `+\$9.1k`); fails `\$250k` fill-cut criterion & `DSR < 0.95`* |
| **`\$1M` Whole** | `A2_comm17_H6` | `17/17` | `-0.421` | `0.086` | `0.001` (`20`) | `2/5` | `3,901` | `-\$49,926` | `\$38,873` | `-\$88,800` | `-2.44%` | **KILL** |
| **`\$1M` Whole** | `A2_comm17_B1C1` | `17/17` | `-0.324` | `0.146` | `0.002` (`20`) | `2/5` | `3,506` | `-\$32,686` | `\$41,076` | `-\$73,762` | `-3.67%` | **KILL** |
| **`\$1M` Whole** | `A2_cme31_B1C1` | `28/31` | `-0.130` | `0.337` | `0.010` (`20`) | `2/5` | `3,707` | `+\$18,916` | `\$41,894` | `-\$22,978` | `-3.16%` | **KILL** (loses to `A2_fin14_C1`) |
| **`\$250k` Frac** | `A2_fin14_C1` | `14/14` | `+0.325` | `0.837` | `0.183` (`20`) | `2/5` | `11,890` | `+\$32,356` | `\$7,874` | `+\$24,482` | `-3.10%` | **FAIL** |
| **`\$250k` Frac** | `A2_comm17_H6` | `17/17` | `-0.386` | `0.101` | `0.001` (`21`) | `1/5` | `18,891` | `-\$16,458` | `\$13,424` | `-\$29,882` | `-4.56%` | **KILL** |
| **`\$250k` Frac** | `A2_comm17_B1C1` | `17/17` | `-0.209` | `0.245` | `0.004` (`22`) | `2/5` | `14,745` | `-\$1,633` | `\$13,469` | `-\$15,102` | `-4.50%` | **KILL** |
| **`\$250k` Frac** | `A2_cme31_B1C1` | `31/31` | `-0.192` | `0.262` | `0.005` (`23`) | `2/5` | `23,517` | `+\$2,524` | `\$15,912` | `-\$13,388` | `-4.09%` | **KILL** |

### Binding Decisions Enforced by Section 3 Kill Criteria
1. **Permanently retire standalone commodity directional sleeves (`H5`, `H6`, `B1`, `C1`, `B1+C1`):** Both `A2_comm17_H6` and `A2_comm17_B1C1` finished negative across institutional `\$1M` whole-lot and fractional tiers even after restoring 2008–2015 CFTC COT (`grains -\$93.7k`, `livestock -\$20.2k`).
2. **Financials (`A2_fin14_C1 @ \$1M` full-size contracts):** Removing the `prefer_micro=True` defect lifted `A2_fin14_C1` at `\$1M` to **`+0.733` ExSh (`PSR 0.979`, `5/5` positive folds, all 3 sectors positive: Equities `+\$67.5k`, Rates `+\$70.4k`, FX `+\$9.1k`, `-2.78%` worst DD)** — clearing the §4 holdout-opening gate at `\$1M`, while honest multiple-testing deflation sits at **`DSR = 0.550` (`M = 20`) < `0.95`**. Any pivot into a standalone Financials Trend programme requires an explicit thesis decision before opening the `2023-12-13 -> 2026-12-15` holdout.
3. **Next non-consensus commodity research path:** Zero-flat-price-beta structural calendar spreads (forced passive index roll + monthly cross-sectional basis-momentum) are drafted separately in [`docs/PREREGISTRATION_E1_ROLL_BASIS_MOM.md`](PREREGISTRATION_E1_ROLL_BASIS_MOM.md).
