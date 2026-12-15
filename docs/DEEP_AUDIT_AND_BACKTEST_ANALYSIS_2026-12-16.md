# Deep System & Backtesting Audit Report (2026-12-16)

**Scope:** End-to-end forensic audit of backtest results (`Step G`, `B1/C1`, `Option D`, `Option A`, `Option A-2`, `GDELT` daily & 15m onset), statistical rigor & holdout firewalls, backtest engine implementation, live paper state, and repository verification (`8da8853`).  
**Live Capital Status:** **BLOCKED** ([`oos_gate.json`](file:///Users/adminuser/global-demise/data/oos_gate.json): `approved_for_live = false`, `signal_suite_passed = false`).  
**Confirmation Holdout Status:** **UNTOUCHED** (`data/holdout_consumed.jsonl` absent; tail `756` sessions `2023-12-11 -> 2026-12-14` / `2023-12-13 -> 2026-12-15` reserved across all walk-forward trials `1..14`).

---

## 1. Executive Summary

Across **14 registered walk-forward trials** in [`trial_registry.jsonl`](file:///Users/adminuser/global-demise/data/trial_registry.jsonl) plus the pre-registry 18-year Signal/LOMO suite, **zero pre-registered strategies passed their frozen acceptance criteria or unlocked the confirmation holdout**:

1. **Every commodity strategy failed pre-holdout OOS after realistic costs & `--next-open` timing** — across time-series carry (`H5`), cross-sectional 12m carry (`B1`), fast/medium trend (`H6`/`C1`), physical calendar spreads (`D1a`/`D1b`), and daily GDELT escalation shocks (`CL`/`NG`/`ZW`/`ZC`).
2. **Financial futures (`Arm_B_financials14` / `A2_fin14_C1`) are the only positive core universe, but `A2_fin14_C1` FAILED its own pre-registration** (commit `ecef0b1` highlighted `+0.440 @ $1M`, yet `"A2_fin14_C1_pass": false` inside [`option_a2_cme31_sleeves_preholdout.json`](file:///Users/adminuser/global-demise/data/option_a2_cme31_sleeves_preholdout.json): failed `>= 40%` fill reduction [`38.53%`], failed `+0.50` hurdle at `$1M`, failed to beat `Arm_B` at `$250k`, `DSR = 0.341`). Positive returns came exclusively from **Equities (`ES/NQ/YM`)** and **US Treasuries (`ZB/ZN/ZF`)**, while **FX (`6E/6J/6B/6A/6C/6S`) lost net money in every tier**.
3. **Forensic code audit uncovered 5 material backtest defects**, the largest being:
   - **`fetch_pit_cot_history` `max_rows = 12_000` truncation ([`stitched_data.py`](file:///Users/adminuser/global-demise/backend/src/macrosentiment/backtest/stitched_data.py#L134-L162))**, which silently dropped **all CFTC COT records before January 2016**, causing [`sentiment_gate.py`](file:///Users/adminuser/global-demise/backend/src/macrosentiment/core/sentiment_gate.py#L204-L212) to **block 100% of commodity entries in Option A / A-2 Fold 1 (`2012-12-21 -> 2015-03-04`: `0/552` traded days) and the first ~`211` days of Fold 2 (`2015-03-05 -> 2016-01-04`)**, while letting financials trade unrestricted in mixed arms.
   - **Hardcoded `prefer_micro=True` on `$1M` "institutional" runs ([`runner.py`](file:///Users/adminuser/global-demise/backend/src/macrosentiment/backtest/runner.py#L545))** plus **`cost_by_root` omitting roll spread slippage ([`runner.py`](file:///Users/adminuser/global-demise/backend/src/macrosentiment/backtest/runner.py#L918-L971))**, which explains both the `$1,047` cost-accounting mismatch and why FX paid `$15,686` in micro-lot costs across `4,420` fills at `$1M` while discrete full-size `ZB` (`93` fills) generated `+$56,217`.
4. **Live paper operations (`all35`) are misaligned with backtest evidence:** [`macrosentiment_v32_all35.sqlite3`](file:///Users/adminuser/global-demise/data/macrosentiment_v32_all35.sqlite3) currently holds **9 open commodity CFD positions running `H5+H6`** (plus 4 untested ICE softs) and lags T-bills (`$251,333.96` vs. `$252,670.19` T-bill cash; `no_fear_twin = $253,823.81`).

---

## 2. Quantitative Backtest Ledger (Observed Metrics)

### 2.1 Walk-Forward Registry Trials (`M = 1..14`, `holdout_days = 756` Reserved)

| Trial | Campaign / Arm | Universe | Equity / Mode | OOS / Traded Days | Pooled ExSh | PSR (>0) | DSR (at M) | Pos Folds | Fills / Trades | Net vs Cost / Verdict |
|---:|---|---|---|---:|---:|---:|---:|---:|---:|---|
| 1 | `B1/C1 Base` (`H5+H6`) | 8 Comm (`licensed_curve`) | `$250k` whole CME `--next-open` | `2185` / `1651` | `-0.335` | `0.228` | `0.0041` | `2/4` | `1017` fills | Cost `$3,344`; `ZS=0` (`BLOCKED`) |
| 2 | `B1` (12m rank carry) | 8 Comm (`licensed_curve`) | `$250k` whole CME `--next-open` | `2185` / `1063` | `-0.140` | `0.420` | `0.0179` | `2/4` | `356` fills | **KILL B** (`ZS` volume filter failed) |
| 3 | `C1` (`42/63/126` EWMA) | 8 Comm (`licensed_curve`) | `$250k` whole CME `--next-open` | `2185` / `1592` | `-0.710` | `0.063` | `0.0003` | `1/4` | `984` fills | **KILL C** (`-0.174` vs `H6-only`) |
| 4 | `B1+C1` | 8 Comm (`licensed_curve`) | `$250k` whole CME `--next-open` | `2185` / `1691` | `-0.146` | `0.369` | `0.0127` | `2/4` | `998` fills | **FAIL** (`< 0` pre-holdout) |
| 5 | `Option D1a` (spreads) | 6 Comm (`licensed_curve`) | `$250k` whole CME `--next-open` | `1169` / `141` | `-10.063` | `0.005` | `0.0000` | `0/4` | `31` trades | Net `-$21,390` (`Cost $7,465`) **KILL D** |
| 6 | `Option D1b` (spreads) | 6 Comm (`licensed_curve`) | `$250k` whole CME `--next-open` | `1169` / `522` | `-0.642` | `0.270` | `0.0061` | `1/4` | `153` trades | Gross `+$37,303`, Cost `$55,540`, Net `-$18,238` **KILL D** |
| 7 | `Option D1a+D1b` | 6 Comm (`licensed_curve`) | `$250k` whole CME `--next-open` | `1169` / `610` | `-1.087` | `0.114` | `0.0011` | `1/4` | `178` trades | Gross `+$23,908`, Cost `$61,180`, Net `-$37,273` **KILL D** |
| 8 | `Option A Arm_A` (`H5+H6`) | 17 Comm (`licensed_cme31`) | `$250k` whole CME `--next-open` | `2761` / `909` | `-1.044` | `0.129` | `0.0049` | `1/5` | `453` fills | Frac diag: `-0.777` (`0/5` folds) |
| 9 | `Option A Arm_B` (`trend_only`) | 14 Fin (`licensed_cme31`) | `$250k` whole CME `--next-open` | `2350` / `2230` | `+0.293` | `0.801` | `0.2522` | `2/5` | `4399` fills | Frac diag: `+0.379` (`3/5` folds, Cost `$10,943`) |
| 10 | `Option A Arm_C` (`cme31`) | 31 CME (`licensed_cme31`) | `$250k` whole CME `--next-open` | `2768` / `2003` | `+0.030` | `0.529` | `0.0666` | `1/5` | `2461` fills | Frac diag: `-0.210` (`1/5` folds) |
| 11 | `A2_fin14_C1` | 14 Fin (`licensed_cme31`) | `$250k` whole CME `--next-open` | `2350` / `2192` | `+0.172` | `0.688` | `0.1297` | `2/5` | `2704` fills | Net `+$11,117` (`10/14` traded; Rates `0`) **FAIL** |
| — | `A2_fin14_C1` (diag) | 14 Fin (`licensed_cme31`) | **`$1M` whole CME** (`prefer_micro=True`!) | `2350` / `2317` | **`+0.440`** | `0.906` | **`0.3410`** | `4/5` | `6969` fills | Net `+$125,026` (`Eq +$69.1k, Rates +$71.1k, FX -$15.2k`) **FAIL** |
| — | `A2_fin14_C1` (diag) | 14 Fin (`licensed_cme31`) | `$250k` frac CME `--next-open` | `2350` / `2345` | `+0.323` | `0.835` | `0.2270` | `2/5` | `11892` fills | Net `+$24,347` (`Eq +$12.1k, Rates +$15.6k, FX -$3.3k`) **FAIL** |
| 12 | `A2_comm17_H6` | 17 Comm (`licensed_cme31`) | `$250k` whole (`$1M` `-0.756`, Frac `-0.690`) | `2761` / `1518` | `-0.698` | `0.101` | `0.0016` | `1/5` | `861` fills | Net `-$9,351` (`$1M`: `-$121,167`) **KILL** |
| 13 | `A2_comm17_B1C1` | 17 Comm (`licensed_cme31`) | `$250k` whole (`$1M` `-0.435`, Frac `-0.476`) | `2761` / `1712` | `-0.511` | `0.146` | `0.0028` | `1/5` | `836` fills | Net `-$8,197` (`$1M`: `-$68,295`) **KILL** |
| 14 | `A2_cme31_B1C1` | 31 CME (`licensed_cme31`) | `$250k` whole (`$1M` `-0.123`, Frac `-0.376`) | `2768` / `2031` | `-0.357` | `0.191` | `0.0044` | `1/5` | `1931` fills | Net `-$8,424` (`$1M`: `-$16,635`) **KILL** |

### 2.2 `H3` Tactical Sleeve & 18-Year Full-Span Caveat
* In [`oos_gate.json`](file:///Users/adminuser/global-demise/data/oos_gate.json) (`signal_lomo_validation_licensed_250k_cme.json`), `H3` passed its component check (`+0.221` ExSh, `+0.55%`, `+$1,384.2`, `21` trades over `4,486` sessions), while `H5+H6` failed (`-0.443` ExSh, `-$33,916.35`, `684` trades).
* **Methodological contamination caveat on `H3`:** That single full-run spanned `2009-02-20 -> 2026-12-14` (overlapping the `2023-12-11 -> 2026-12-14` reserved holdout). Querying [`news_archive.sqlite3`](file:///Users/adminuser/global-demise/data/historical_cache/news_archive.sqlite3) (`7,447` total items from `2019-01-03 -> 2026-12-11`) shows only `2,652` rows (`460` Tier-1) fall `<= 2023-12-08`, while **`4,795` rows (`64.4%`) and `1,007` Tier-1 rows (`68.6%`) fall on or after `2023-12-11`**. Moreover, switching 10k CME to `--next-open` drops `H3` from `+0.22` to `+0.05` ([`STRATEGY.md`](file:///Users/adminuser/global-demise/STRATEGY.md)).

### 2.3 GDELT Escalation-Change Research (`<= 2023-12-08`)
* **Daily `--next-open` ([`gdelt_preholdout_audit_2026-12-15.json`](file:///Users/adminuser/global-demise/docs/study/gdelt_preholdout_audit_2026-12-15.json)):**
  - `GULF_RED_SEA` (`CL`/`NG`) lost money over 5 sessions post-next-open across all rules in `2018–2023` (`CL`: `-0.185` to `-0.391` ATR, `t=-0.71` to `-1.63`; `NG`: `-0.132` to `-0.219` ATR).
  - `BLACK_SEA` (`ZW`/`ZC`) had small sample (`n=16–21` kinetic onsets) with **negative medians at `esc >= 3.0`** (`ZW` `med=-0.119`, `win=0.476`; `ZC` `med=-0.067`, `win=0.476`), heavily concentrated in 2022–2023 (`esc_score_p95` jumped from `1.48–2.00` in 2019–2021 to `5.12–5.64` in 2022–2023).
* **15m Causal Onset Timing ([`gdelt_15m_preholdout_shocks.json`](file:///Users/adminuser/global-demise/docs/study/gdelt_15m_preholdout_shocks.json)):**
  - `66.1%` of `GULF_RED_SEA` (`59` onsets, `2019–2023`) and `56.8%` of `BLACK_SEA` (`37` onsets) fire while Globex is live, a median `18.5h` and `15.5h` *before* daily settlement — explaining why daily `--next-open` buys the post-spike fade. Intraday return verification remains blocked without `BARCHART_API_KEY` or local intraday CSVs.

---

## 3. Code-Level Backtest & Engine Bugs Discovered

### 3.1 [HIGH] CFTC COT `max_rows = 12_000` Truncated Pre-2016 Commodity Data (`stitched_data.py:138`, `sentiment_gate.py:206-211`)
* `fetch_pit_cot_history` queries Socrata with `$order = "report_date_as_yyyy_mm_dd DESC"` and `max_rows = 12_000`.
* With `21` commodities (`~1,090` rows/year combined), `12,000` rows reaches back only to **`2016-01-04` / `2016-01-08`** (`11,990` COT rows -> `23,980` `PITRecord`s verified live against CFTC), **silently dropping 2008–2015 COT records even when `years=18` is requested**.
* [`sentiment_gate.py`](file:///Users/adminuser/global-demise/backend/src/macrosentiment/core/sentiment_gate.py#L206-L212) exempts financials (`archive_tff`) when COT is absent, but fails `greed_cot == missing` on commodities. Consequence in `Option A` and `Option A-2`:
  - **Fold 1 (`2012-12-21 -> 2015-03-04`, `552` days):** `976–1,462` `sentiment_gate` blocks -> **`0` fills, `0/552` traded days across all 3 commodity/CME31 arms**.
  - **Fold 2 (`2015-03-05 -> 2017-05-11`, `552` days):** `1,470–1,480` `sentiment_gate` blocks -> commodities blocked through `2016-01-04` (`341/552` traded days in `A2_comm17_*`), while in `A2_cme31_B1C1` financials traded through 2015 under diluted `cluster_effective_n_map` sizing. *(Same root cause limited `B1+C1` Fold 1 [`2015-04-09 -> 2017-06-07`] to `181` traded days.)*
* *(Note: Unblocked Folds 3–5 [`2017-05 -> 2023-12`] were still strongly negative across all commodity arms [`H6`: `+0.086`, `-0.505`, `-1.380`; `B1+C1`: `-1.374`, `+0.317`, `-0.095`], so fixing COT truncation restores sample completeness rather than reversing the negative commodity conclusion.)*

### 3.2 [MEDIUM-HIGH] Hardcoded `prefer_micro=True` on `$1M` "Institutional" Tier & Cost Reconciliation Gap (`runner.py:545, 918–971`)
* `_run_window` hardcodes `prefer_micro=True` ([`runner.py`](file:///Users/adminuser/global-demise/backend/src/macrosentiment/backtest/runner.py#L545)). Consequently, `inst_1m_whole` (`$1M`) traded **micros** on `ES/NQ/YM/RTY` and all `6` FX pairs (`$0.85/side` on `1/10th` notional = higher fee-per-notional, generating **`4,420` FX fills costing `$15,686.38`** that wiped out `+$493.96` gross), while trading **full-size contracts** (`$2.25/side`, `$1,000` PV) on `ZB/ZN/ZF/ZT` (`ZB` alone made **`+$56,217`** on `93` fills, driving almost half of `A2_fin14_C1`'s `$125k` net PnL!). Whole-lot integer quantization at `$1M` also explains why `inst_1m_whole` (`+0.440`) beat `diag_250k_frac` (`+0.323`) on the identical 14-root universe.
* In [`runner.py`](file:///Users/adminuser/global-demise/backend/src/macrosentiment/backtest/runner.py#L918-L971), `cost_by_root` sets `ROLL` fill slippage to `0.0` (omitting `spread_slip_usd` tracked in `cumulative_roll_costs`), whereas `total_cost_usd` adds `cumulative_roll_costs` and hardcodes `exec_point_value(True)`. This creates exact accounting drift (`sum(by_root cost) = $29,941.90` vs `total_cost_usd = $30,989` on `inst_1m_whole`, `+$1,047.10` roll-slippage gap), breaking `gross_pnl_usd - total_cost_usd == net_pnl_usd`.

### 3.3 [MEDIUM] `--next-open` Gap Applied to Intrabar `disaster_stop` Fills (`runner.py:801–820, 854–856`)
* Protective stops in [`on_bar_mark_and_stops`](file:///Users/adminuser/global-demise/backend/src/macrosentiment/broker/futures_paper.py#L424-L429) execute intrabar at `open_px` or `stop_price` (NOT at `cur_b.close`), yet [`runner.py`](file:///Users/adminuser/global-demise/backend/src/macrosentiment/backtest/runner.py#L803-L820) applies `-fl.qty * (nxt_b.open - cur_b.close)` to *all* non-`ROLL` day-`t` fills (including disaster stops) and retroactively adjusts `daily_eq[-1]` with `t+1` open gap.

### 3.4 [MEDIUM-HIGH] Legacy Calibration, Uncalibrated Edge Prior & Gate Artifact/Doc Contradiction
* [`runner.py`](file:///Users/adminuser/global-demise/backend/src/macrosentiment/backtest/runner.py#L638-L652) still slices `ft_hist[nz:]` instead of calling `slot.features.remap_samples()`, bypassing the valid-sample filter (`remap_valid`) added in [`features.py`](file:///Users/adminuser/global-demise/backend/src/macrosentiment/core/features.py#L560-L571).
* [`edge_cost.py`](file:///Users/adminuser/global-demise/backend/src/macrosentiment/core/edge_cost.py#L36-L40) uses a fixed `DEFAULT_DIRECTION_IR_ANN = 0.45` prior across all assets, allowing negative-IR assets (FX, commodities) to keep passing `edge_below_cost` at high turnover whenever $|D_c|$ fluctuates.
* **Gate Artifact vs. Documentation Contradiction ([`oos_gate.json`](file:///Users/adminuser/global-demise/data/oos_gate.json), [`STRATEGY.md`](file:///Users/adminuser/global-demise/STRATEGY.md#L7-L8), [`README.md`](file:///Users/adminuser/global-demise/README.md#L5)):**
  - Committed [`oos_gate.json`](file:///Users/adminuser/global-demise/data/oos_gate.json) (`generated_at = 2026-12-14T19:59:06Z`) is **`signature_mode = "digest_only_unsigned"`** (`hmac_sha256: null`, despite `data/.oos_gate_signing.key` existing on disk), **`code_commit = "9e0876b-dirty"`**, and cites **`pooled Excess Sharpe = -0.397`** (`H5-only = -1.001, H6-only = -0.478, H5+H6 = -0.397`, matching [`full_backtest_licensed_20261215.json`](file:///Users/adminuser/global-demise/data/backtest/full_backtest_licensed_20261215.json)).
  - Meanwhile, [`STRATEGY.md`](file:///Users/adminuser/global-demise/STRATEGY.md#L7-L8) and [`README.md`](file:///Users/adminuser/global-demise/README.md#L5) claim [`oos_gate.json`](file:///Users/adminuser/global-demise/data/oos_gate.json) carries **`signature_mode = hmac_sha256`** and cite **`pooled ExSh = -0.182`** from [`signal_lomo_validation_licensed_250k_cme.json`](file:///Users/adminuser/global-demise/data/signal_lomo_validation_licensed_250k_cme.json). The live gate safely fails closed against unsigned/`-dirty` artifacts, so capital stays blocked — but the signed-artifact claim in docs is false as committed and leaves two unreconciled canonical baselines (`-0.397` vs. `-0.182`).

### 3.5 [HIGH] Mid-Programme Deflation Weakening (`M >= 20` Dropped & Unregistered Tiers)
* **Registry floor dropped from `M >= 20` to `M = 8..14` ([`trial_registry.jsonl`](file:///Users/adminuser/global-demise/data/trial_registry.jsonl), [`runner.py`](file:///Users/adminuser/global-demise/backend/src/macrosentiment/backtest/runner.py#L2691,L2860), [`run_option_a2_prereg.py`](file:///Users/adminuser/global-demise/scripts/run_option_a2_prereg.py#L81-L122)):**
  - Trials `1..7` (`B1/C1` and `Option D`) enforced `"n_trials": 20` via `n_trials=args.n_trials or 20`.
  - Starting at Option A (`Trials 8..10`, `runner.py:2860` defaulting `n_trials = None`), the registry counter dropped below the prior `20` floor to **`n_trials = 8, 9, 10`**, and Option A-2 (`Trials 11..14`) continued at **`11, 12, 13, 14`**.
  - **Unregistered evaluation tiers:** Both Option A's fractional diagnostic (`3` arms) and Option A-2's `inst_1m_whole` (`4` arms, including `$1M +0.440`) and `diag_250k_frac` (`4` arms) ran with `register_trial=False` (`n_trials = 14`), never incrementing `M`. Meanwhile `sentinel.sqlite3` maintains a separate `trials_M = 261` counter ([`daily_snapshot.py`](file:///Users/adminuser/global-demise/scripts/daily_snapshot.py#L366-L367)), and [`deflated_sharpe`](file:///Users/adminuser/global-demise/backend/src/macrosentiment/sentinel/analyst.py#L283-L295) uses null variance `1 / (T - 1)` without `AR(1)` autocorrelation adjustment.
* **Exact DSR deflation of `A2_fin14_C1` @ `$1M` (`pooled_excess_sharpe = +0.440`, `PSR = 0.906`, `T_traded = 2317`, `periods/yr = 255.59`, `sr_daily = 0.02752`, i.i.d. normal):**
  - `M = 1` (single test): `SR0_ann = +0.000` -> `DSR_iid = 0.9073` (`< 0.95` even before multiple testing)
  - `M = 14` (as logged): `SR0_ann = +0.578` -> `DSR_iid = 0.3395` (`0.341` reported)
  - `M = 20` (preregistered floor restored): `SR0_ann = +0.631` -> **`DSR_iid = 0.2823`**
  - `M = 22` (`14` + `8` unregistered A-2 tiers) / `M = 26` (incl. Option A frac): `SR0_ann = +0.645` / `+0.669` -> **`DSR_iid = 0.2684` / `0.2454`**
  - `M = 261` (Sentinel + engine global `m_global`): `SR0_ann = +0.947` -> **`DSR_iid = 0.0634`**

---

## 4. Structural Performance Analysis & Live Ops Audit

### 4.1 What Works vs. What Bleeds
* **Structural signal exists in Financials (`Equities` + `US Treasuries`)**:
  - `Arm_B_financials14`: Equities `+$17,761` (`$250k whole`) / `+$16,591` (`$250k frac`), Rates `+$13,552` (`$250k frac`; `0` fills at `$250k whole` due to `10–30yr` margin/notional step).
  - `A2_fin14_C1` (`$1M whole`): Equities `+$69,145`, Rates `+$71,073` (`ZB` `+$56,217`, `ZN`, `ZF`, `ZT` all positive).
  - *Why `C1` underperformed `base` (`Arm_B`) at `$250k`:* Replacing `21/63/252` with `42/63/126` cut FX gross PnL (`+$4,677 -> -$3,591` at `$250k whole`, `+$3,537 -> +$98` at `$250k frac`) while `C1_NO_TRADE_BAND = 0.10` + `min_lot_frac = 0.60` failed to cut turnover by the `>= 40%` target (`38.53%` whole, `15.59%` frac).
* **Structural failure in FX & Commodities:**
  - `FX` (`6E/6J/6B/6A/6C/6S`) lost net in **every tier and variant** (`A2_fin14_C1`: `-$6,443` @ `$250k whole`, `-$15,192` @ `$1M`, `-$3,337` @ `$250k frac`), dominated by `6S` (`-$20,011` @ `$1M`) and `6C` (`-$13,082` @ `$1M`).
  - `Commodities`: Negative across `H5`, `H6`, `B1`, `B1+C1`, `D1`, and daily `GDELT` events, driven by roll drag, limit/gap volatility, and thin cross-sectional carry net of costs.

### 4.2 Live Launch Path & Paper Operations (`2026-12-16`)
* **[HIGH] "Opt-In" Breadth Inverted to Default-On in `Makefile` ([`Makefile`](file:///Users/adminuser/global-demise/Makefile#L5-L42) vs. [`commodity.py`](file:///Users/adminuser/global-demise/backend/src/macrosentiment/core/commodity.py#L814-L815)):**
  - `Settings` / `UNIVERSE_ORDER` default to `CORE_8_ROOTS` with a comment stating extended universes are opt-in via `MSA_UNIVERSE`. However, `Makefile` targets `backend`, `dev`, and `live` (`.DEFAULT_GOAL := run -> live`, i.e., plain `make`) hard-default `MSA_UNIVERSE=${MSA_UNIVERSE:-all35}` and `MSA_DB_PATH=../data/macrosentiment_v32_${MSA_UNIVERSE:-all35}.sqlite3`, immediately launching paper trading across all **35 roots** (unvalidated financials, killed commodities, and 4 untested ICE softs `CC/CT/KC/SB`).
* [`macrosentiment_v32_all35.sqlite3`](file:///Users/adminuser/global-demise/data/macrosentiment_v32_all35.sqlite3) (`MSA_UNIVERSE=all35`, `margin_model=cfd`, `fractional=true`, `starting_equity=$250k`):
  - Active hypotheses: `H5, H6, H1, H2a, H2a-S, H4a, H3` (`H2b=False`).
  - Open positions (`9`): **`PL, HE, RB, HG, ZC, ZW, ZL, KE, HO`** — 100% in the killed commodity sleeves (including new roots added in `8ec4373`), trailing cash (`$251,333.96` equity vs. `$252,670.19` `tbill_cash`, and trailing `no_fear_twin = $253,823.81`). Also includes `4` ICE softs (`CC, CT, KC, SB`) never validated in `licensed_cme31`.
* [`macrosentiment_v32.sqlite3`](file:///Users/adminuser/global-demise/data/macrosentiment_v32.sqlite3) (`$10k` legacy instance): **`equity = $9,957.81`**, `breaker = locked`, while shadow twins sit on `$250k` baseline (`tbill_cash = $252,627.58`); [`sentinel.sqlite3`](file:///Users/adminuser/global-demise/data/sentinel.sqlite3) `telemetry` row `2613` shows `breaker_state = risk_halved`, `dd_hwm = 2.753%`, `40` `EXTEND` decisions (`trials_M = 261`).

---

## 5. Verification Snapshot (`8da8853`)

* **Frontend (`cd frontend && npm run typecheck`):** Passed (`tsc --noEmit`, 0 errors).
* **Backend Full Test Suite (`cd backend && .venv/bin/pytest -q --tb=line -r fEsxX`):** Exited `0` (`100%` pass, zero failures).
* **Lint (`ruff check src tests ../scripts`):** `87` total pre-existing style/import notices (`40 I001`, `27 C420`, `13 C408`, `2 C416`, `2 C402`, `1 W292`, `1 SIM115`, `1 SIM105`); `0` errors in GDELT modules/scripts/tests.

---

## 6. Recommended Priority Actions (Strict Order)

1. **P0 — Fix Governance & Backtest Integrity Bugs Before Any New Trial:**
   - **Restore opt-in breadth:** Revert [`Makefile`](file:///Users/adminuser/global-demise/Makefile#L15-L40) `backend`/`dev`/`live` defaults from `all35` back to `core8` (matching `UNIVERSE_ORDER`) and explicitly quarantine `CC/CT/KC/SB` + killed commodities in live paper.
   - **Reconcile & HMAC-sign [`oos_gate.json`](file:///Users/adminuser/global-demise/data/oos_gate.json):** Run one clean-commit canonical `18y` evaluation with `MSA_OOS_GATE_SIGNING_KEY_FILE=data/.oos_gate_signing.key` (producing `signature_mode = hmac_sha256` without `-dirty`) and align [`STRATEGY.md`](file:///Users/adminuser/global-demise/STRATEGY.md) / [`README.md`](file:///Users/adminuser/global-demise/README.md) to that exact artifact.
   - **Enforce monotonic `M >= 20` deflation & register all tiers:** Stop resetting `n_trials` below `max(20, registry.count())` in [`runner.py`](file:///Users/adminuser/global-demise/backend/src/macrosentiment/backtest/runner.py#L1435-L1439), register non-redundant `$1M`/fractional evaluations cleanly, and avoid un-deflated claims on `$1M +0.440` (`DSR_iid = 0.282` at `M = 20`, `0.245` at `M = 26`).
   - **Repair PIT COT & accounting:** Remove the `max_rows = 12_000` CFTC truncation in `fetch_pit_cot_history`, thread `prefer_micro` cleanly into `_run_window`, include `roll_spread_slip` in `cost_by_root`, exempt intrabar `disaster_stop` fills from `next_open_fills` gap shifts, and switch `_run_window` calibration to `slot.features.remap_samples()`.
2. **P1 — Refocus Strategy Research:**
   - Shut down commodity `H5+H6` in live paper and isolate future pre-registered testing on **Equities + US Treasuries (`ES/NQ/YM/RTY` + `ZB/ZN/ZF/ZT`)** (`Base` vs. FX-excluded smoothed variants).
3. **P2 — Intraday GDELT Validation:**
   - Supply `BARCHART_API_KEY` or historical 15m/60m CSVs into `scripts/probe_gdelt_intraday.py` (`<= 2023-12-08`) before running any further GDELT return trials.
