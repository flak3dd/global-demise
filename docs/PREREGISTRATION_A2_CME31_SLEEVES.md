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
