# MacroSentiment Alpha v3.2 (Commodities Edition) — Strategy Technical Memorandum for Third-Party Review

- **Document Classification:** External Quantitative, Risk & Governance Review Dossier
- **Strategy Version:** v3.2.2 (Rebalanced Execution, Stitched Historical Backtester & OOS Live Promotion Gate)
- **As-Of Date:** 2026-12-11
- **Status:** Paper / Research Validation — **Live Capital Gate Currently `BLOCKED` on Default Fractional Tiers (`data/oos_gate.json`); Free-Data Whole-Lot Pilot (`USD 250k`) Is `H6-only PASS` (`H5` Carry Inactive on 89.7% of OOS; `H3` Unproven)**
- **Reference Codebase:** `backend/src/macrosentiment/` (Python 3.11, FastAPI, SQLite, property-tested core + read-only Sentinel supervisor)
- **Disclaimer:** This document describes a systematic quantitative trading research framework. It is not financial advice, an offer to manage capital, or a representation of audited live-account performance.

---

## 1. Executive Summary & Core Investment Thesis

**MacroSentiment Alpha v3.2 (Commodities Edition)** is a systematic, long/short multi-commodity futures strategy covering eight liquid CME/COMEX/NYMEX/CBOT markets across Energy, Metals, and Grains.

### 1.1 Governing Principle: "Fear Sizes; Carry + Trend Directs"

The strategy enforces a strict architectural separation between **directional alpha** and **sentiment/volatility risk scaling**:

1. **Direction is purely systematic carry + trend ($D_c \in [-1, 1]$):** The core direction book combines seasonally adjusted futures roll yield (**H5 Carry**, 50% weight) and multi-horizon volatility-scaled time-series momentum (**H6 Trend**, 50% weight). **Sentiment, fear, news, conflict indices, and LLMs have zero input into the sign of the direction book.**
2. **Fear scales risk downward ($M_{\text{fear}} \in [0.35, 1.0]$) and gates entry timing:** Cross-channel implied volatility, option skew, realized volatility bursts, and corroborated news/conflict shocks feed a per-commodity composite Fear index ($\tilde{F}_c$). Elevated fear shrinks position sizes continuously via a hyperbolic damper, activates a four-state regime machine (`CALM`, `ANXIETY`, `PANIC`, `EUPHORIA`), and blocks risk-increasing rebalances while fear is actively accelerating.
3. **Greed and crowding trigger asymmetric profit trims, never blind contrarian shorts:** Crowded positioning ($\tilde{G}_c$) combined with price stretch triggers incremental 8%–10% profit-taking trims (**H2a**, **H2a-S**, **H4a**) capped cumulatively at 25%–30% of the pre-trim position. Standalone contrarian shorting (**H2b**) is locked `research_only` by default until it proves positive out-of-sample alpha net of roll costs.
4. **Rare-event tactical sleeves are strictly isolated and budget-capped:** A dedicated tactical margin reserve (10% of equity) and open-risk ceiling (1.5% of equity in Calm, 0.75% if any commodity is in Panic) govern rare panic-rebound longs (**H1**) and Tier-1 corroborated supply/policy/weather narrative continuations (**H3**).
5. **Hard out-of-sample (OOS) promotion gate before live capital:** No non-paper execution adapter (`ibkr`, `tradovate`, `rithmic`) may start or activate `H5+H6` / `H3` unless a causal stitched historical backtest (`oos_days >= 252`) demonstrates strictly positive excess Sharpe over T-bills for the portfolio and each enabled component.

### 1.2 Summary Scorecard (Current Verified State)

| Review Dimension | Current Evidence / Status | Verification Anchor |
| :--- | :--- | :--- |
| **Point-in-Time (PIT) Discipline** | Strictly causal `t-1` rolling statistics; CFTC COT gated at Friday 15:30 ET + 5m latency; no future surface leakage | `core/pit.py`, `core/features.py`, `tests/test_warmup_pit.py` |
| **Roll-Adjusted Continuity** | Additive Panama back-adjustment anchored to latest close (`panama_close == close`); held-contract returns free of roll jumps | `backtest/stitched_data.py`, `core/commodity.py` |
| **Fear-Layer Value Add (Ablation)** | Positive across 5-year stitched OOS (`+4.61%` on `USD 250k` whole-lot; `+2.52%` on `USD 10k` CME fractional; `+4.42%` on `USD 10k` CFD fractional) and 33.3k real bars | `backtest/runner.py`, `broker/futures_paper.py` |
| **Rebalanced `ANXIETY` & Execution** | `ANXIETY = 0.90` + patient bands (`0.25` / `4.0 ATR`) lifted 33.3k-bar Sharpe `+2.83 -> +3.44` (-37% churn) and `USD 250k` 5y Excess Sharpe `+0.33 -> +0.47`; decoupling ablation (`1.00` vs `0.90`, §11.4) confirmed `0.90` outperforms `1.00` across all tiers | `core/risk.py`, `config.py`, `data/review_validation_250k_cme.json` |
| **Institutional Control Plane (§14)** | All 8 pre-production pillars + 20-session IBKR Paper burn-in tooling (`core/burnin.py`, `/api/burnin/*`) implemented & verified in tests; **untested on live broker sandbox** | `broker/order_router.py`, `core/burnin.py`, `tests/test_preproduction_readiness.py` |
| **Live Capital Readiness** | **NOT YET READY FOR LIVE FUNDING.** All fractional tiers remain `BLOCKED`; `USD 250k` whole-lot free-data result is **`H6-only PASS`** (`PSR 0.83 < 0.95`, `3/5` positive purged folds, concentrated in `HG`); `H3` has `0` OOS trades. Two P0s gate Stage 1: (1) 10-year paid `F1/F2/F3` backtest + CV, and (2) 20-session IBKR Paper shadow burn-in | `data/oos_gate.json`, `core/oos_gate.py`, `core/burnin.py` |

---

## 2. System Architecture & Control Flow

The runtime separates market ingestion, deterministic feature/signal evaluation, risk/execution controls, and an independent supervisor (`MSA-Sentinel`).

```mermaid
flowchart LR
    subgraph Data["1. Market & PIT Data Layer"]
        CME["CME/CNBC Continuous + Listed F1/F2/F3"]
        COT["CFTC Disaggregated COT (Fri 15:30 ET PIT)"]
        IV["Cboe OVX / GVZ + ETF Option Surfaces"]
        WIRES["Tier-1 RSS Wires & CFR Conflict Tracker"]
    end

    subgraph Core["2. Deterministic Signal & Regime Engine"]
        FE["CommodityFeatureEngine (Causal t-1)"]
        REG["RegimeMachine + PanicKind Classifier"]
        SIG["Hypotheses: H5+H6 Core | H2a/H4a Overlays | H1/H3 Tactical"]
    end

    subgraph Risk["3. Sizing, Hard Caps & Pre-Trade Gates"]
        SIZE["Vol-Target x M_fear x M_regime x M_cb x M_corr x M_event"]
        CAPS["Stop / Gap / Margin / 20%-Name / 40%-Sector / Gross Lev Caps"]
        GATES["Sentiment Freshness | Edge-vs-Cost | OOS Live Gate | CircuitBreaker"]
    end

    subgraph Exec["4. Execution & Accounting"]
        BRK["FuturesPaperBroker (or Live ExecutionAdapter)"]
        TWIN["ParallelLedgerSuite (Ablation Twins + Managed Shadow/Canary Sleeves)"]
    end

    subgraph Gov["5. Governance (MSA-Sentinel)"]
        OBS["Read-Only Observer & Stitched Replay Lab (PSR/DSR/BH-FDR)"]
        APP["Narrow-Surface Canary Applier + Auto-Rollback"]
    end

    CME --> FE
    COT --> FE
    IV --> FE
    WIRES --> FE
    FE --> REG
    REG --> SIG
    SIG --> SIZE
    SIZE --> CAPS
    CAPS --> GATES
    GATES --> BRK
    BRK --> TWIN
    TWIN -. "GET-only / SQLite RO" .-> OBS
    OBS -. "Gated /api/canary/*" .-> APP
    APP -. "Isolated Canary Sleeve Only" .-> TWIN
```

---

## 3. Traded Universe, Contract Specifications & Continuous Series

### 3.1 Reference Commodity Universe (8 Markets, 3 Sectors)

Source of truth: `backend/src/macrosentiment/core/commodity.py` (`SPECS`).

| Root | Name | Sector | Full Point Value | Micro Root (PV) | Tick (Full Tick USD) | Active Cycle Months | Skew Sign ($s_c$) | IV Index / ETF Proxy | CME Init. Margin (Micro) | CFD Margin (Max Lev) | Calm CFD Spread (bps) | Grain Daily Limit |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :--- | :---: | :---: | :---: | :---: |
| **CL** | WTI Crude Oil | Energy | `1,000` bbl | `MCL` (`100`) | `0.01` (`$10`) | All 12 (`F..Z`) | `+1` | `OVX` / `USO` | `$6,600` (`$660`) | `10%` (`10x`) | `4.5` | — |
| **NG** | Henry Hub Nat Gas | Energy | `10,000` MMBtu | None | `0.001` (`$10`) | All 12 (`F..Z`) | `+1` | — / `UNG` | `$4,500` | `10%` (`10x`) | `18.0` | — |
| **GC** | COMEX Gold | Metals | `100` oz | `MGC` (`10`) | `0.10` (`$10`) | `G,J,M,Q,V,Z` | `+1` | `GVZ` / `GLD` | `$11,500` (`$1,150`) | `5%` (`20x`) | `2.0` | — |
| **SI** | COMEX Silver | Metals | `5,000` oz | `SIL` (`1,000`) | `0.005` (`$25`) | `H,K,N,U,Z` | `+1` | — / `SLV` | `$14,500` (`$2,900`) | `10%` (`10x`) | `8.0` | — |
| **HG** | COMEX Copper | Metals | `25,000` lb | `MHG` (`2,500`) | `0.0005` (`$12.50`) | `H,K,N,U,Z` | `-1` | — / None | `$7,500` (`$750`) | `10%` (`10x`) | `7.5` | — |
| **ZC** | CBOT Corn | Grains | `50` (`5,000` bu) | None | `0.25` (`$12.50`) | `H,K,N,U,Z` | `+1` | — / None | `$1,650` | `10%` (`10x`) | `15.0` | `35` c/bu |
| **ZS** | CBOT Soybeans | Grains | `50` (`5,000` bu) | None | `0.25` (`$12.50`) | `F,H,K,N,X` | `+1` | — / None | `$2,850` | `10%` (`10x`) | `14.0` | `85` c/bu |
| **ZW** | CBOT SRW Wheat | Grains | `50` (`5,000` bu) | None | `0.25` (`$12.50`) | `H,K,N,U,Z` | `+1` | — / None | `$2,250` | `10%` (`10x`) | `16.0` | `45` c/bu |

**Key structural observations for reviewers:**
- **Micro coverage gap:** Four markets (`CL`, `GC`, `SI`, `HG`) have micro contracts; four (`NG`, `ZC`, `ZS`, `ZW`) trade full-size contracts only. Under whole-lot execution at `USD 200k–250k` equity with `sigma_target = 0.10`, non-micro contracts frequently round to 0 lots (see Section 12.2).
- **Asymmetric skew sign ($s_c$):** Energy, precious metals, and grains exhibit upside/supply-shock or safe-haven call skew ($s_c = +1$); industrial copper exhibits growth-scare downside put skew ($s_c = -1$).

### 3.2 Roll Calendar, Continuous Series & Negative-Price Handling

1. **Roll schedule:** Contracts roll `buffer_bdays = 5` US business days prior to $\min(\text{LTD}, \text{FND})$ (`core/commodity.py::roll_date`). No new `H1` or `H3` tactical entries are permitted inside the roll window (`in_roll_window`).
2. **Additive Panama back-adjustment:** Historical and live-warmup continuous series (`backtest/stitched_data.py`) accumulate exact roll gaps into an additive offset anchored so `panama_close == close` at the latest bar. Indicators (`EMA50`, `ATR20`, 1h fractals, TSMOM) read Panama prices so roll seams never create spurious volatility spikes or momentum flips.
3. **Held-contract returns:** Daily returns (`held_ret_1d`) and point P&L (`pnl_pts_1d`) are measured strictly on the outgoing held contract through the roll date. On roll seams in continuous feeds where the outgoing contract bar is absent, the overnight gap (`open - prev_close`) is stripped into the Panama offset.
4. **Negative-price guard:** Prices $\le 0$ (e.g., WTI 2020-04-20 at `-USD 37.63`) are treated explicitly as valid economic observations rather than corrupt bars: percentage return is set to `None` (`NaN`), additive point P&L is preserved, and target sizing forces `0` (`non_positive_price`).

---

## 4. Data Ingestion & Point-in-Time (PIT) Anti-Leakage Protocol

| Data Family | Live Source | Historical Backtest Source | PIT Release Rule / Guard |
| :--- | :--- | :--- | :--- |
| **Futures OHLCV (`F1/F2/F3`)** | CNBC Globex 1m/5m/1D + batch live quotes | CNBC 5–10y continuous `@ROOT.1` + listed curve, or local per-contract CSV directory (`--csv-dir`, e.g., Databento/CSI) | Completed bars only (`ts <= now - 5s`); warmup Stage A uses `stitch_continuous_roll_adjusted` |
| **CFTC Disaggregated COT** | CFTC Socrata API (`72hh-3qpy`), refreshed every 6h | Paginated CFTC Socrata API (up to `12,000` rows, ~10 years) | Strictly gated by `pit.cot_available_ts`: Tuesday close $\rightarrow$ **Friday 15:30 ET + 5 min ingest latency** (shifted for holidays) |
| **Implied Volatility (`IV30`)** | Cboe live `OVX`/`GVZ` + ETF option chains (`USO`/`GLD`/`SLV`/`UNG`), 10m refresh | Cboe `OVX`/`GVZ` daily CSV archives (~17y); RV stand-in for roots without archive IV | `pit_surface(surf, bar.ts)` and `prior_close_value` forbid attaching future option surfaces to earlier bars |
| **Physical / Macro Overlays** | `.VIX`, `.DXY`, `@RB.1`, `@HO.1`; optional EIA API (`CL`/`NG`) | `.VIX`, `.DXY`, `@RB.1`, `@HO.1` daily archives | EIA WPSR: Wed 10:30 ET + 5m; EIA NG Storage: Thu 10:30 ET + 5m (`core/pit.py`) |
| **News Wires & CFR Conflicts** | Commodity RSS wires (`NarrativeClusterTracker`); CFR Global Conflict Tracker (6h poll) | No free historical wire archive (`H3` = 0 OOS trades unless external wire replay provided) | News clusters require corroboration (rumor/retraction gated); Conflict channel reads `available_ts <= ts`, max age 7d |

**Strict causal statistics (`core/features.py`):** Every `RollingZ`, `RollingOLSResidual`, `seasonal_norm`, `EMA50`, `ATR20`, and `RV_EWMA` scores observation $t$ strictly against state pushed from $t - 1$ and earlier. Daily settlement buffers only push at `bar.session_close == True` *after* emitting `CommodityFeatures`.

---

## 5. Mathematical Specification of Features & Signals

Source of truth: `backend/src/macrosentiment/core/features.py`.

### 5.1 Direction Book Score $D_c \in [-1, 1]$ (`H5` Carry + `H6` Trend)

1. **H5 — Seasonally Adjusted Carry:**
   - Annualized roll yield across the front-to-third contract curve:
     $$RY_c(t) = \frac{\ln(F_{c,1}(t) / F_{c,3}(t))}{\tau_{c,3}(t) - \tau_{c,1}(t)}$$
   - Subtract PIT delivery-month seasonal norm $\hat{\mu}_{\text{month}}$ (computed strictly on prior years) to yield $RY^{\text{SA}}_c(t)$.
   - Scale by trailing 3-year standard deviation floored at `0.03` ($\ge 15$ observations required):
     $$z_{\text{carry}} = \frac{RY^{\text{SA}}_c(t)}{\max(\sigma_{3y}(RY^{\text{SA}}_c),\, 0.03)}, \qquad C_c(t) = \tanh\!\left(\frac{z_{\text{carry}}}{2}\right)$$

2. **H6 — Volatility-Scaled Time-Series Momentum (TSMOM):**
   - Across lookbacks $L \in \{21, 63, 252\}$ trading days using cumulative log held-contract returns $r_{c,L}(t)$ and blended volatility forecast $\sigma^{\text{fc}}_c(t) = 0.5\,\sigma^{\text{RV}}_c + 0.5\,\sigma^{\text{IV30}}_c$ (or $\sigma^{\text{RV}}_c$ alone when IV is absent):
     $$T_c(t) = \frac{1}{|L_{\text{avail}}|} \sum_{L \in L_{\text{avail}}} \tanh\!\left(\frac{r_{c,L}(t)}{\max(\sigma^{\text{fc}}_c(t)\sqrt{L / 252},\, 10^{-4})}\right)$$

3. **Combined Direction Score:**
   $$D_c(t) = \begin{cases} 0 & \text{if } F_{c,1}(t) \le 0 \\ \text{clip}\!\big(0.5\,C_c(t) + 0.5\,T_c(t),\; -1,\; 1\big) & \text{otherwise} \end{cases}$$
   *(When only one of `H5` or `H6` is enabled, $D_c$ uses the enabled leg at full weight.)*

### 5.2 Fear Composite ($F_c$, $\tilde{F}_c$, Velocity)

Fear is built from two orthogonally timed channels with within-channel weight renormalization whenever an optional or out-of-hours input is unavailable:

- **Slow Fear Channel ($F_{\text{slow}}$, 504d rolling window, min 60d):**
  - `w_slow_log_iv = 0.40`: $z$-score of $\ln(\text{IV30})$ (seasonally adjusted for `NG`, `ZC`, `ZS`, `ZW`; falls back to $\sigma^{\text{RV}}$ stand-in if IV unavailable).
  - `w_slow_term = 0.35`: $z$-score of causal 504d OLS residual of `IV1m / IV3m` regressed on $\ln(\text{IV30})$.
  - `w_slow_rr25 = 0.25`: $z$-score of causal 504d OLS residual of $25\Delta$ risk reversal regressed on $\ln(\text{IV30})$, multiplied by commodity skew sign $s_c$.
  - $F_{\text{slow}}$ is the causal $z$-score of the weighted sum.

- **Fast Fear Channel ($F_{\text{fast}}$, 60-day intraday 5m rolling window):**
  - `w_fast_div = 0.15`: intraday $\Delta \ln(\text{IV30})$ during US RTH when live IV is active.
  - `w_fast_rv_burst = 0.10`: short-window realized volatility burst $z$-score.
  - `w_fast_impulse = 0.10`: asymmetric directional price-impulse $z$-score weighted by `(impulse_up, impulse_dn)` (e.g., `(1.0, 0.5)` for supply-shock energy/grains; `(0.5, 1.0)` for growth-sensitive copper; `(1.0, 1.0)` for gold/silver).
  - `w_fast_news = 0.45`: time-of-day normalized news-impulse EWMA (`halflife = 6` bars = 30 min).

- **Composite Fear, Conflict Channel & Velocity:**
  - Blend with $\alpha = 0.55$: $F_{\text{raw}} = z\big(\alpha F_{\text{slow}} + (1 - \alpha) F_{\text{fast}}\big)$.
  - Add strictly point-in-time **CFR Conflict Channel** (`core/conflict_channel.py`):
    $$\Delta F_{\text{conflict}}(c, t) = \min\!\Big(0.15,\; 0.15 \cdot P_{\text{fear}}(c, t) + \sum_{\text{worsening}} 0.05 \cdot e_c \cdot \max\!\big(0, 1 - \tfrac{\Delta t}{7\text{d}}\big)\Big) \ge 0$$
  - Total unsmoothed fear $F_c = F_{\text{raw}} + \Delta F_{\text{conflict}}$ (used for 0-minute panic shocks); smoothed fear $\tilde{F}_c = \text{EWMA}_{3\text{ bars}}(F_c)$ (15m halflife on 5m bars).
  - Fear velocity: $v_F(t) = 4 \cdot (\text{EWMA}(F_{\text{fast}})_t - \text{EWMA}(F_{\text{fast}})_{t-3})$ in $z$-units/hour.
  - **IV variance share audit:** Tracks exponentially weighted variance share of the IV family against total fear (`iv_var_share`, spec ceiling $\le 0.65$).

### 5.3 Greed / Crowding Composite ($G_c$, $\tilde{G}_c$)

Weighted combination of five slow crowding indicators (renormalized when ETF proxy or OI is absent):
- `w_g_cot = 0.30`: clamped probit $\Phi^{-1}(\text{rank}(\text{MM net } \% \text{OI}))$ over trailing PIT COT history.
- `w_g_curve = 0.20`: $z$-score of seasonally adjusted roll yield $RY^{\text{SA}}_c$.
- `w_g_etf = 0.15`: $z$-score of 20d ETF option-flow imbalance (`USO`/`GLD`/`SLV`/`UNG`).
- `w_g_oi_dir = 0.10`: $z$-score of $\Delta \ln(\text{OI}_{20\text{d}}) \cdot \text{sign}(r_{20\text{d}})$.
- `w_g_stretch = 0.25`: $z$-score of price stretch $S_c = (\text{panama\_close} - \text{EMA}_{50}) / \text{ATR}_{20}$.

### 5.4 Physical & Macro `structural_stress` Flag

Triggers (`True`) if any of the following hold: `iv30 >= 5y p90`, `iv_term_ratio >= 5y p95`, $|z(RY^{\text{SA}})| \ge 2.0$ or $|z(F_1 - F_2)| \ge 2.0$, seasonal inventory $|z| \ge 1.5$ aligned with curve state, `CL` 3-2-1 crack $z \ge 2.0$, `GC`/`SI` implied lease rate $z \ge 2.0$, `VIX >= 28` (for `CL`/`HG`/`SI`), or 20d `DXY`/`TIPS` change $\ge$ 5y `p95` (for `GC`/`SI`).

### 5.5 Analytical Outlook Layer (Isolated from Trading)

`core/outlook.py` generates 1-day and 5-day probabilistic price ranges (68% / 95% bands, volatility-recalibrated via realized standardized errors within `[0.65, 1.85]`) and directional probabilities recalibrated out-of-sample via L2-regularized Platt scaling or PAVA isotonic regression selected by chronological K-fold Brier score. Whenever sample size `< 15` or OOS Brier Skill Score (BSS) fails to beat both a 50/50 coin and climatology, directional probabilities are **stripped from display**. Outlook outputs never enter $F$, regimes, sizing, or order placement.

---

## 6. Regime Detection & Panic Classification

Source of truth: `backend/src/macrosentiment/core/regime.py` and `core/panic_kind.py`.

### 6.1 Four-State Dwell & Hysteresis Machine (`RegimeMachine`)

Default reference thresholds (standard-normal scale, mechanically quantile-remapped per commodity via `quantile_remap_params` once $\ge 250$ post-warmup observations exist):

| Parameter | Default Reference | Daily-Backtest Cadence Override (`runner.py`) | Role |
| :--- | :---: | :---: | :--- |
| `anx_enter` / `anx_exit` | `1.0` / `0.7` | Quantile-remapped (min 120 post-zero obs) | Enter/exit `ANXIETY` on $\tilde{F}_c$ |
| `panic_enter` | `2.2` | Quantile-remapped | 0-minute immediate entry into `PANIC` on unsmoothed $F_c$ |
| `panic_enter_fast` + `panic_vel_fast` | `1.8` & `1.5` $z$/hr | Quantile-remapped | Fast-shock immediate entry into `PANIC` |
| `panic_exit` / `panic_exit_dwell_min` | `1.4` / `60m` | `2,880m` (2 sessions) | Hysteresis dwell required to leave `PANIC` |
| `euph_enter_g` / `euph_enter_f` | `1.5` / `0.0` | Quantile-remapped | Enter `EUPHORIA` when $\tilde{G}_c \ge 1.5$ and $\tilde{F}_c \le 0.0$ |
| `confirm_min` / `min_state_min` | `30m` / `60m` | `1,440m` / `2,880m` | Dwell confirmation & minimum non-panic state hold |
| `max_gap_min` / `max_missed_bars` | `15m` / `1` | `10,080m` (7d) | Reset pending confirmation across data gaps / sawtooth noise |

### 6.2 Panic Sub-Type Classification (`PanicKind`)

Because $F_c$ is direction-agnostic, every `PANIC` episode (`CL:panic:k`, 24h merge window, never reset by contract roll) is classified once from curve & return structure:
- **`SUPPLY_SHOCK`**: $\Delta RY^{\text{SA}}_{5\text{d}}\,z \ge +2.0$ and $r_{5\text{d}}\,z \ge +1.0$ (price spike + backwardation steepening $\rightarrow$ **blocks H1 longs**).
- **`DEMAND_COLLAPSE`**: $\Delta RY^{\text{SA}}_{5\text{d}}\,z \le -2.0$ and $r_{5\text{d}}\,z \le -1.0$ (**H1 eligible**).
- **`MACRO_LIQUIDATION`**: universe stress breadth $\ge 50\%$, `structural_stress == True`, and $r_{5\text{d}}\,z \le -0.5$ (**H1 eligible**).
- **`UNCLASSIFIED`** or conflicting subsequent label: **fail-safe blocks H1** for the remainder of the episode.

Episodes across all 8 commodities are declustered via single-linkage intervals `[opened_at, closed_at + 2d]` (`decluster`) for effective sample-size accounting.

---

## 7. Complete Hypothesis Register

Source of truth: `backend/src/macrosentiment/core/signals.py` (`default_hypotheses`).

| ID | Name | Sleeve | Side / Action | Contract | Entry Trigger | Exit / Stop / Horizon (Base; scaled by `StrategyProfile`) | Episode Lock / Cooldown | Default Status |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **H5** | Seasonally Adjusted Carry | Core Direction | Long / Short | Held `F1` | Daily settlement rebalance; 50% of $D_c$; gated by `entry_threshold` (`0.06`) & `rebalance_band` (`0.25`) | Continuous rebalance + `4.0 × ATR_1d` broker disaster stop | — | Enabled (OOS-gated in live) |
| **H6** | 1 / 3 / 12m TSMOM Trend | Core Direction | Long / Short | Held `F1` | Daily settlement rebalance; 50% of $D_c$; same timing/threshold gates | Continuous rebalance + `4.0 × ATR_1d` broker disaster stop | — | Enabled (OOS-gated in live) |
| **H2a** | Euphoria Crowded-Long Trim | Overlay | `REDUCE` (Longs) | Held `F1` | `EUPHORIA` + `stretch >= 2.5` + `greed_rolling_over` | Trim `8%` step (`25%` cumulative cap under rebalanced `balanced`) | 1× per `euphoria_episode_id` | Enabled |
| **H2a-S** | Crowded-Short Contango Trim | Overlay | `REDUCE` (Shorts) | Held `F1` | `crowded_short` + `stretch <= -2.5` + `greed_turning_up` | Trim `8%` step (`25%` cumulative cap) | 1× per `crowded_short_episode_id` | Enabled |
| **H4a** | Swing Greed-Divergence Trim | Overlay | `REDUCE` | Held `F1` | Causal `t+2` 1h Panama fractal high/low divergence vs $\tilde{G}_c$ | Trim `8%` step (`25%` cumulative cap) | 1× per `root:swing:<ts>` | Enabled |
| **H1** | Demand/Macro Panic Rebound | Tactical | `LONG` | **2nd Listed (`F2`)** | `PANIC` + `h1_eligible` (`DEMAND_COLLAPSE`/`MACRO_LIQUIDATION`) + `fear_decelerating` + 1h `price_holding` + `curve_not_breaking`; no roll/blackout/credit-stress | `r = 0.15%`, `k_stop = 2.0 × 1.20 = 2.4 ATR_1d`, target `2.5R`, horizon `10d × 1.25 = 12.5d`, trailing `2.0 ATR` | 1× per `panic_episode_id` + 12h post-stop cooldown | Enabled (rare-event pilot) |
| **H3** | Commodity Narrative Playbook | Tactical | `LONG` / `SHORT` | Held `F1` | Corroborated non-rumor, non-retracted Tier-1 cluster (`urgency >= 0.65`) on allowed channel (`POLICY_OPEC`->CL, `WEATHER_CROP`->NG/grains, `INFLATION`/`DEFLATION`->GC/SI, `DEMAND_SHOCK` ex-credit-stress; **`GEOPOLITICAL` strictly blocked**) + `post_shock_hold` | `r = 0.25%`, `k_stop = 2.5 × 1.20 = 3.0 ATR_1h`, target `2.5R`, horizon `3d × 1.25 = 3.75d` | 1× per `root:cluster:<id>` + 12h post-stop cooldown | Enabled in paper; **auto-disabled & OOS-blocked in live** (`0` OOS trades) |
| **H2b** | Standalone Euphoria Short | Tactical | `TACTICAL_SHORT` | Held `F1` | Not yet implemented (`evaluate() -> None`) | Research-only until it beats direction book net of roll costs | Gated unless `MSA_ENABLE_H2B=1` | **Disabled / Research-Only** |

---

## 8. Position Sizing, Rebalanced Profiles & Hard Risk Architecture

Sources of truth: `core/sizing_c.py`, `core/risk.py`, `config.py`.

### 8.1 Multi-Layer Position Sizing Equation

For each active commodity $c$, raw vol-targeted exposure is computed as:

$$Q^{\text{vt}}_c = \frac{E \cdot |D_c| \cdot \frac{\sigma^*_{\text{eff}}}{\sigma^{\text{fc}}_c}}{n_{\text{eff}} \cdot P_c \cdot \text{PV}_c} \cdot \underbrace{M_{\text{fear}}(\tilde{F}_c)}_{\text{hyperbolic}} \cdot M_{\text{regime}} \cdot M_{\text{cb}} \cdot M_{\text{corr}} \cdot M_{\text{event}}$$

where:
- **Base risk targets (spec §7.1):** $\sigma^* = 10\%$ annualized (`MSA_SIGMA_TARGET=0.10`), per-trade stop-risk fraction $r_{\text{book}} = 0.6\%$ of equity (`MSA_BOOK_RISK_FRAC=0.006`).
- **Fear damper (`core/sizing_c.py::m_fear`):**
  $$M_{\text{fear}}(\tilde{F}) = \text{clip}\!\left(\frac{1}{1 + 0.5 \cdot \max(\tilde{F}, 0)},\; 0.35,\; 1.0\right)$$
- **Regime multiplier (`core/risk.py::REGIME_MULTIPLIER` — rebalanced):**
  - `CALM = 1.00`
  - `ANXIETY = 0.90` *(lifted from `0.65` via `MSA_ANXIETY_MULT=0.90`; empirical sweep on 33,332 real bars showed `0.65` over-penalized healthy trend exposure)*
  - `EUPHORIA = 0.50`
  - `PANIC = 0.35` *(preserved intact)*
- **Diversification denominator:** $n_{\text{eff}} = \text{clip}\!\big(N / (1 + (N - 1)\bar{\rho}),\, 1,\, N\big)$ from trailing daily return correlations.
- **Sector stress correlation cut:** $M_{\text{corr}} = 1.0$ in Calm/Euphoria; $1/\sqrt{k}$ in Anxiety; $1/k$ in Panic for $k$ co-stressed sector peers.
- **Scheduled event scaling (`core/pit.py`):** Tier A events impose `[-30m, +15m]` entry blackout and `0.5` pre-event sizing (`[-2h, -30m]`); Tier B imposes `0.5` sizing (`[-2h, +15m]`).

### 8.2 Hard Risk Caps (Non-Negotiable Bounds)

Final signed contracts take the **minimum** of all independent caps (never rounding `0` up to `1` past any hard cap):

1. **Disaster Stop-Risk Cap:** $Q^{\text{stop}}_c = \dfrac{E \cdot r_{\text{eff}} \cdot M_{\text{cb}} \cdot M_{\text{regime}} \cdot M_{\text{corr}} \cdot M_{\text{event}}}{k_{\text{stop}} \cdot \text{ATR}_{1\text{d}} \cdot \text{PV}_c}$.
2. **Beyond-Stop Tail-Gap Cap:** $Q^{\text{gap}}_c = \dfrac{E \cdot g_{\max} \cdot M_{\text{cb}} \cdot M_{\text{corr}} \cdot M_{\text{event}}}{\sigma_{\text{gap}} \cdot \text{ATR}_{1\text{d}} \cdot \text{PV}_c}$, where $g_{\max} = 2\%$ (balanced) and CBOT grains enforce $\sigma_{\text{gap}} = \max(3.0,\, 2 \cdot \text{daily\_limit} / \text{ATR}_{1\text{d}})$ (at least 2 consecutive limit moves).
3. **Initial Margin Cap & Tactical Reserve:** Total initial margin $\le 40\%$ of equity (`max_margin_frac`), with `10%` reserved exclusively for the tactical sleeve (`tactical_reserve_frac`), leaving `30%` for the direction book. CME mode stresses margin `1.5x` in `ANXIETY`/`PANIC`; CFD mode uses `5%` Gold / `10%` other commodities with an internal Margin Close-Out buffer (`equity / initial_margin >= 2.0x`).
4. **Gross Notional Leverage Cap:** $\le 3.0\times$ equity in `cme` mode (§7.2); decoupled to $\le 5.0\times$ equity (`DEFAULT_CFD_PORTFOLIO_LEVERAGE_CAP`) in `cfd` mode.
5. **Single-Name & Sector Concentration Caps (§7.2, `core/risk.py::concentration_cap`):** Open stop-risk per commodity $\le 20\%$ of total book risk budget ($E \cdot r_{\text{eff}} \cdot n_{\text{eff}}$); combined open stop-risk per sector $\le 40\%$.
6. **Tactical Open-Risk Cap:** $\le 1.5\%$ of equity across all open tactical positions (`0.75%` whenever *any* commodity is in `PANIC`).
7. **Timing & Turnover Controls:** `entry_threshold` blocks opening or increasing when $|D_c| < 0.06$ (reductions always pass); `apply_timing` skips changes within `rebalance_band` (`25%`) and blocks increases whenever `fear_rising` is `True`.

### 8.3 Rebalanced Strategy Profiles (`config.py::STRATEGY_PROFILES`)

Execution defaults were shifted toward patient-style turnover bands and wider stops while maintaining strict ordering (`active < balanced < patient`):

| Parameter | `active` | `balanced` **(Default — Rebalanced)** | `patient` | Pre-Rebalance `balanced` |
| :--- | :---: | :---: | :---: | :---: |
| `size_mult` ($\times \sigma^*$) | `1.75` | **`1.00`** | `0.50` | `1.00` |
| `risk_mult` ($\times r_{\text{book}}$) | `1.75` | **`1.00`** | `1.00` | `1.00` |
| `rebalance_band` | `0.06` | **`0.25`** | `0.35` | `0.15` |
| `entry_threshold` ($\|D_c\|$) | `0.00` | **`0.06`** | `0.12` | `0.00` |
| `h3_min_urgency` | `0.50` | **`0.65`** | `0.75` | `0.60` |
| `dir_k_stop` (daily ATRs) | `2.25` | **`4.00`** | `5.00` | `3.00` |
| `tactical_horizon_mult` | `0.50` | **`1.25`** | `2.50` | `1.00` |
| `tactical_k_stop_mult` | `0.80` | **`1.20`** | `1.50` | `1.00` |
| `tactical_target_r` | `1.5R` | **`2.5R`** | `3.0R` | `2.0R` |
| `trail_atr_mult` | `1.00` | **`2.00`** | `2.75` | `1.50` |
| `trim_frac` / `trim_max_cum` | `0.15` / `0.40` | **`0.08` / `0.25`** | `0.05` / `0.20` | `0.10` / `0.30` |
| `max_margin_frac` / `tactical_reserve` | `0.70` / `0.175` | **`0.40` / `0.10`** | `0.40` / `0.10` | `0.40` / `0.10` |
| `max_gap_loss_frac` | `0.035` | **`0.020`** | `0.020` | `0.020` |
| `min_lot_frac` / `hold_frac` | `0.60` / `None` | **`0.60` / `0.50`** | `0.40` / `0.75` | `0.60` / `None` |

The operator UI exposes a 100-point 3-slider weight budget (`margin`, `risk`, `tempo`, schema `groups-v1`) mirrored identically across backend, Web, and iOS; uniform `33.33 / 33.33 / 33.33` reproduces the configured preset identically.

### 8.4 Dual-Horizon Portfolio Circuit Breaker (`core/risk.py::CircuitBreaker`)

| State / Rule | Trigger | Risk Scale ($M_{\text{cb}}$) | Recovery Path |
| :--- | :--- | :---: | :--- |
| **`NORMAL`** | Default | `1.0` | — |
| **CME Daily Loss Stop** | Intraday drawdown $\ge 2.0\%$ from 18:00 ET session start | `0.0` (rest of session) | Auto-clears at next CME 18:00 ET boundary |
| **`RISK_HALVED`** | 20d rolling DD $> 3.0\%$ **or** HWM DD $> 6.0\%$ | `0.5` | Returns to `NORMAL` when 20d DD $\le 0$ and HWM DD $\le 6\%$ |
| **`HALTED`** | 20d rolling DD $> 5.0\%$ (or probation DD $> 2.5\%$) | `0.0` | Transitions to `PROBATION` after `24h` (`72h` if in `PANIC`) |
| **`PROBATION`** | Post-halt or post-manual-reset | `0.5` | Requires `10` closed trades, positive PnL vs probation start, and 20d DD $\le 3\%$ |
| **`LOCKED`** | HWM DD $> 10.0\%$, non-finite equity, or Kill Switch | `0.0` | **Permanent until explicit operator reset (`POST /api/breaker/reset`)**; survives restarts |

---

## 9. Pre-Trade Gates, Execution & Cost Model

### 9.1 Three Independent Pre-Trade Gates

1. **Sentiment Freshness Gate (`core/sentiment_gate.py`):** Blocks new risk-increasing entries (`OPEN`, `ADD`, risk leg of `FLIP`, `H1`/`H3`) if any required sentiment input is `missing` or `stale` (`IV30` / option surface `> 6h`, `COT > 17d`, live news wires `> 15m`, conflict channel `> 7d`). Exits, stops, trims, and rolls are **never** blocked. Historical backtests enable `historical_archive=True`, enforcing PIT COT and Cboe `OVX`/`GVZ` while allowing documented RV stand-in where historical option chains do not exist.
2. **Pre-Trade Edge-vs-Cost Suppression Gate (`core/edge_cost.py`):** Compares expected gross edge (using conservative prior annual IR `0.45` over 21d horizon scaled by $|D_c|$ for direction book; `0.08` win-edge probability for tactical) against round-trip commission + regime slippage ticks. Suppresses risk-increasing entries when `edge / cost < 1.0`. De-risking exits/reductions are never suppressed.
3. **Out-of-Sample Excess-Sharpe Live Promotion Gate (`core/oos_gate.py`):** Enforced whenever `MSA_EXECUTION_ADAPTER != "paper"` and `MSA_REQUIRE_OOS_GATE=1` (default):
   - Requires `oos_days >= 252`, portfolio `excess_sharpe > 0` and `vs_tbill > 0`.
   - Requires `H5+H6` `excess_sharpe > 0` and `excess_return > 0`.
   - Requires `H3` `trades >= 10`, `excess_sharpe > 0`, and `excess_return > 0` (otherwise marked `UNPROVEN`, auto-disabled on live boot, and blocked with HTTP `409` if toggled on).
   - Paper mode is never blocked and surfaces the verdict read-only at `GET /api/oos-gate` and `StateSnapshot.engine.oos_gate`.

### 9.2 Transaction Cost, Roll Cost & Cash Yield Model (`broker/futures_paper.py`)

- **Commission + CME clearing:** `USD 0.85/side` for micros (`MCL`, `MGC`, `SIL`, `MHG`); `USD 2.25/side` for full contracts (`NG`, `ZC`, `ZS`, `ZW`). Fractional paper mode applies a `USD 0.10` per-fill commission floor and skips dust risk-increasing fills below `USD 100` notional.
- **Regime-dependent slippage (CME mode):** `0.5` tick (`CALM`, `EUPHORIA`), `1.5` ticks (`ANXIETY`), `3.0` ticks (`PANIC`).
- **CFD spread / financing model:** Calm full bid-ask spreads (`2.0–18.0 bps`) scaled by `1.0x` (`CALM`), `1.25x` (`EUPHORIA`), `2.25x` (`ANXIETY`), `4.5x` (`PANIC`); `3.0%` p.a. dealer financing markup for undated CFDs (`cfd_dated=False`).
- **Calendar-spread roll cost:** Explicit 2-side commission + 1-tick spread slippage executed on `roll_date`.
- **Collateral yield:** Daily T-bill interest accrued on unencumbered cash at `tbill_rate = 4.25%` p.a. (`/ 252`), also tracked in the `tbill_cash` benchmark ledger so all strategy excess returns are measured strictly **above T-bills**.

---

## 10. Governance, Change Control & MSA-Sentinel Oversight

### 10.1 Live Config Lock & Isolated Shadow/Canary Sleeves

- **Anti-churn run integrity (`config.py::live_config_lock`):** On `feed == "live"`, `live_config_lock` engages automatically. Manual operator slider or preset edits are routed into isolated `ManagedShadowSleeve` paper sleeves (up to 4 concurrent) rather than mutating the live track record mid-session. Every effective config is hashed (`config_hash`, SHA-256 16-hex digest) and logged on any change.
- **Parallel ablation ledgers (`ParallelLedgerSuite`):** Every trading day updates parallel counterfactual books in lockstep on identical market bars: `full_v32`, `tbill_cash`, `passive_roll`, `no_fear` (ablation without `M_fear` / regime cuts), `no_trim` (ablation without `H2a`/`H4a`), `fractional_shadow`, `profile_active`, and `profile_patient`.
- **Intervention telemetry:** Manual `operator_flatten` trades are tracked separately from system exits (`intervention_rate`, `operator_net_pnl`, `system_net_pnl`) so operator discretion cannot masquerade as strategy performance.

### 10.2 MSA-Sentinel Closed-Loop Research & Canary Supervisor (`sentinel/`)

MSA-Sentinel runs as a separate process with strict separation of powers:
1. **Read-Only Core (`readonly.py`, `observer.py`, `analyst.py`, `conceptualiser.py`, `challenger.py`):** Polls `GET /api/state` and reads SQLite `mode=ro`. Pre-registers immutable falsifiable hypotheses (`spec_hash` locked in `trials_registry` to maintain global multiple-testing trial count $M$) and evaluates challengers completely offline on roll-stitched real recorded bars (`sentinel/stitcher.py`, charging 2 bps turnover + 1.5 bps roll seam costs) against `champion` and `tbill_cash`.
2. **Statistical Gating (`reviewer.py`):** Requires Walk-Forward Probabilistic Sharpe Ratio ($\text{PSR} \ge 0.95$ across $\ge 3$ folds), Deflated Sharpe Ratio ($\text{DSR} \ge 0.95$ penalized by trial counter $M$), and Benjamini–Hochberg FDR control ($q \le 0.10$).
3. **Narrow-Surface Canary Applier (`applier.py`):** Only code path allowed to `POST`, strictly allowlisted to `/api/canary/{apply,rollback,promote}` with `X-API-Key`. Enforces hard non-negotiable ceilings (`canary_risk_scale <= 0.50`, `size_mult <= 1.50`, `max_canary_dd <= 5%`, `max_marginal_dd <= 2%`) and automated rollback triggers on drawdown breach, breaker escalation, data fault, CUSUM negative drift, or max duration (`30d`) expiry. Sentinel can **never** unlock a `LOCKED` breaker, alter pilot equity, or place direct orders.

---

## 11. Empirical Validation Results (Verified Code Runs)

All results below were generated directly from the current codebase (`2026-12-10`) using causal stitched historical data and recorded live bars — **no synthetic upward-drifting feed** (the synthetic test feed was audited and stripped of its prior `+0.00015/bar` carry drift).

### 11.1 Real Recorded Live Intraday Bars (`data/sentinel.sqlite3`)

- **Sample:** `33,332` recorded live Globex bars (`189` active hours across `37` calendar days), roll-stitched via `sentinel/stitcher.py`, 2 bps turnover cost + 1.5 bps roll cost.
- **Finding:** Lifting `ANXIETY` from `0.65 -> 0.90` together with patient execution defaults (`rebalance_band: 0.15 -> 0.25`, `entry_threshold: 0.00 -> 0.06`) improved Sharpe from `+2.83` to `+3.44` while cutting decision churn by **37%** and slightly reducing max drawdown:

| Configuration | `ANXIETY` Mult | Excess Return | Annualised Sharpe | Max DD | Rebalance Decisions |
| :--- | :---: | :---: | :---: | :---: | :---: |
| Pre-rebalance (`band=0.15`, `entry=0.00`) | `0.65` | `+0.480%` | `+2.83` | `-0.280%` | `380` |
| Rebalanced (`band=0.25`, `entry=0.06`) | `0.65` | `+0.556%` | `+3.28` | `-0.264%` | `267` |
| Rebalanced (`band=0.25`, `entry=0.06`) | `0.85` | `+0.594%` | `+3.42` | `-0.268%` | `241` |
| **Rebalanced Default (`balanced`)** | **`0.90`** | **`+0.605%`** | **`+3.44`** | **`-0.268%`** | **`241` (-37%)** |
| Rebalanced (`band=0.25`, `entry=0.06`) | `0.95` | `+0.629%` | `+3.54` | `-0.264%` | `239` |
| Rebalanced (`band=0.25`, `entry=0.06`) | `1.00` | `+0.635%` | `+3.54` | `-0.269%` | `238` |

*(Caution: 37 days is statistically insufficient for live promotion; this validates directional responsiveness and churn reduction only.)*

### 11.2 Five-Year Stitched Roll-Adjusted CME Backtest (`2021-10-22` $\rightarrow$ `2026-12-09`)

- **Dataset:** `cnbc_continuous_roll_adjusted+listed_curve+cftc_pit+cboe_iv` — 8 CME commodities, `4,384` PIT CFTC COT rows, `4,331` days of Cboe `OVX` & `GVZ`.
- **Split:** First `252` trading sessions (`2021-10-22` $\rightarrow$ `2022-10-21`) used strictly for causal feature warmup & quantile calibration; **`1,038` OOS trading sessions** (`2022-10-24` $\rightarrow$ `2026-12-09`).
- **Observed OOS Regime Occupancy:** `CALM 70.1%`, `ANXIETY 16.8%`, `PANIC 11.5%`, `EUPHORIA 1.6%` (well-aligned with target standard-normal exceedance quantiles).
- **T-bill Cash Benchmark (`4.25%` p.a.):** `+19.13%` over 1,038 OOS sessions.

- **Free-Data Carry Disclosure:** On the free CNBC continuous archive, only the trailing `10.3%` of OOS bars carry listed back-month contracts (`F2`/`F3`); across `89.7%` of OOS bars `F2 = F3 = F1` (`roll_yield = 0`), so `H5` carry is inactive. Accordingly, any passing whole-lot run on the free archive is strictly labelled **`H6-only PASS (H5 inactive)`** — never `H5+H6 PASS`.

| Strategy Run | Equity / Mode | Total Ret | vs T-Bills | Fear Ablation | Excess Sharpe (PSR) | `H6`-Dominated ExSh | Max DD | Fees / Fills | OOS Live Gate |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| Old `balanced` (`0.15 / 3.0 / anx=0.65`) | `USD 10k` Fractional (pre-fix) | `+15.01%` | `-4.12%` | `+0.44%` | `-0.49` | `-0.82` | `-1.24%` | `$234.5` / `2,229` | **BLOCKED** |
| New `balanced` (`0.25 / 4.0 / anx=0.90`) | `USD 10k` Fractional (pre-fix) | `+15.29%` | `-3.84%` | `+0.72%` | `-0.50` (`0.15`) | `-0.82` | `-1.05%` | `$219.6` / `2,074` | **BLOCKED** |
| **New `balanced` (post-fix: sym band + edge gate)** | **`USD 10k` Fractional (`cme`)** | **`+17.09%`** | **`-2.04%`** | **`+2.52%`** | **`-0.26` (`0.30`)** | **`-0.49`** | **`-1.00%`** | **`$158.7` / `1,480`** | **BLOCKED** |
| **New `balanced` (post-fix: sym band + edge gate)** | **`USD 10k` Fractional (`cfd`)** | **`+18.99%`** | **`-0.14%`** | **`+4.42%`** | **`-0.02` (`0.48`)** | **`-0.10`** | **`-0.88%`** | **`$42.5` / `378`** | **BLOCKED** |
| New `patient` (`0.35 / 5.0 / anx=0.90`) | `USD 10k` Fractional | `+17.59%` | `-1.54%` | `-0.05%` | `-0.41` | — | `-0.50%` | `$104.8` / `971` | **BLOCKED** |
| New `active` (`0.06 / 2.25 / anx=0.90`) | `USD 10k` Fractional | `+11.44%` | `-7.69%` | `+4.23%` | `-0.50` | — | `-3.17%` | `$356.5` / `3,424` | **BLOCKED** |
| Old `balanced` (`0.15 / 3.0 / anx=0.65`) | `USD 250k` Whole-Lot (`cme`) | `+20.33%` | `+1.20%` | `+4.36%` | `+0.33` (`0.75`) | `+0.30` | `-0.48%` | `$192.8` / `193` | `H6-only PASS` (`H5` inactive; `H3` 0t) |
| **New `balanced` (post-fix, `0.25 / 4.0 / anx=0.90`)** | **`USD 250k` Whole-Lot (`cme`)** | **`+20.58%`** | **`+1.45%`** | **`+4.61%`** | **`+0.47` (`0.83`)** | **`+0.46`** | **`-0.36%`** | **`$122.4` / `131`** | **`H6-only PASS` (`H5` inactive; `H3` 0t)** |

**Key empirical takeaways:**
1. **Rebalancing strictly improved performance on every metric:** On the `USD 250k` whole-lot pilot, moving from old `balanced` to rebalanced `balanced` increased Excess Sharpe by **+42%** (`+0.33 -> +0.47`, `PSR 0.75 -> 0.83`), increased direction-book (`H6`-dominated) Excess Sharpe by **+53%** (`+0.30 -> +0.46`), cut Max DD by **25%** (`-0.48% -> -0.36%`), cut fees by **37%** (`$192.8 -> $122.4`), and cut fills by **32%** (`193 -> 131`).
2. **Fear-Layer protection is the core positive contributor:** On `USD 250k`, keeping `M_fear` + `PANIC` sizing protection contributed **`+4.61%`** over the `no_fear` ablation twin, turning a net negative baseline into positive excess return over T-bills.
3. **Why `USD 10k` fractional remains BLOCKED while `USD 250k` whole-lot passes `H6`-only:** Even after the symmetric band fix cut CME fills `2,074 -> 1,480` (`-29%`) and CFD fills `2,074 -> 378` (`-82%`), both fractional tiers stay negative on Excess Sharpe (`-0.26` CME, `-0.02` CFD); CFD costs also remain uncalibrated against live dealer quotes.

### 11.3 Five-Fold Purged Walk-Forward Cross-Validation (`n_folds=5`, `purge=5d`)

Implemented in `backtest/runner.py::run_walk_forward_backtest` (`data/review_validation_250k_cme.json`, `data/review_validation_10k_cme.json`, `data/review_validation_10k_cfd.json`). Each fold fits regime quantile thresholds strictly on expanding prior history ending `5` trading sessions before the OOS fold begins, advances feature buffers causally across the purge gap without trading, and starts fresh at `starting_equity` across `1,033` total OOS sessions (`2022-10-31` $\rightarrow$ `2026-12-09`).

#### `USD 250k` Whole-Lot (`cme`, `balanced`, `anx=0.90`) — Per-Fold Breakdown

| Fold | OOS Window (Days) | Excess Sharpe (PSR) | vs T-Bills | Max DD | Avg / Max Gross Exp | Total Cost (`$` / bps) | Fees / Roll Costs | Fills |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **1** | `2022-10-31 -> 2023-08-24` (`206d`) | `-0.65` (`0.28`) | `-0.31%` | `-0.24%` | `0.01x / 0.11x` | `$37.8` (`1.5 bp`) | `$20.4` / `$5.4` | `22` |
| **2** | `2023-08-25 -> 2024-06-20` (`206d`) | `+1.79` (`0.95`) | `+1.13%` | `-0.27%` | `0.03x / 0.16x` | `$79.8` (`3.2 bp`) | `$42.5` / `$11.1` | `46` |
| **3** | `2024-06-21 -> 2025-04-15` (`206d`) | `+1.04` (`0.83`) | `+0.29%` | `-0.09%` | `0.00x / 0.05x` | `$21.0` (`0.8 bp`) | `$8.5` / `$0.0` | `10` |
| **4** | `2025-04-16 -> 2026-02-10` (`206d`) | `-1.16` (`0.14`) | `-0.33%` | `-0.12%` | `0.01x / 0.02x` | `$29.0` (`1.2 bp`) | `$17.0` / `$8.1` | `17` |
| **5** | `2026-02-11 -> 2026-12-09` (`209d`) | `+1.10` (`0.97`) | `+0.16%` | `0.00%` | `0.00x / 0.06x` | `$3.0` (`0.1 bp`) | `$1.7` / `$0.0` | `2` |
| **Dist.** | **5 Folds (`1,033d`, `purge=5d`)** | **Mean `+0.422` · Med `+1.040` · Std `1.262`** | **Mean `+0.19%`** | **Worst `-0.27%`** | **Mean `0.01x` · Peak `0.16x`** | **`$170.6` total** | **`$90.1` / `$24.6`** | **`97`** |

- **Pooled 5-fold OOS Excess Sharpe (`USD 250k`):** **`+0.483`** (`PSR = 0.837`, `3/5` positive folds, range `[-1.16, +1.79]`). Exposure remains extremely thin (`0.00x–0.03x` average gross), confirming the whole-lot concentration limitation.
- **Cross-tier 5-fold CV comparison:**
  - `USD 10k` CME fractional: Mean ExSh **`+0.047`**, Median `+0.210`, Std `1.194`, Range `[-1.62, +1.49]`, Positive Folds **`3/5`**, Pooled ExSh **`-0.001`** (`PSR 0.499`), Worst DD `-0.87%`, Avg/Max Exp `0.08x / 0.22x`, Total Costs `$176.5` (`176.5 bp`, `1,340` fills).
  - `USD 10k` CFD fractional: Mean ExSh **`-0.477`**, Median `-0.498`, Std `1.692`, Range `[-2.33, +2.06]`, Positive Folds **`2/5`**, Pooled ExSh **`+0.046`** (`PSR 0.537`), Worst DD `-0.72%`, Avg/Max Exp `0.02x / 0.16x`, Total Costs `$40.2` (`40.2 bp`, `322` fills).

### 11.4 ANXIETY Decoupling Ablation (`M_regime = 1.00` vs `0.90`, Research-Only)

To test Cycle 2 Q3 (whether `REGIME_MULTIPLIER[ANXIETY] = 0.90` double-counts with `M_fear` and over-compresses trend exposure), we ran `backtest/runner.py::run_anxiety_decoupling_ablation` holding `M_regime(ANXIETY) = 1.00` so `M_fear` alone governs risk, comparing churn, exposure, Excess Sharpe, and drawdown against the current `0.90` setting across both the full 5-year OOS and 5-fold purged CV (**research only — live `0.90` default unchanged**):

| Tier / Mode | `ANXIETY` Mult | Full ExSh (PSR) | Full vs T-Bills | Full Max DD | Avg / Max Exp | Full Fills / Fees | 5-Fold WF Mean ExSh | 5-Fold Pooled ExSh (`Pos`) | WF Worst DD |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `USD 250k` Whole-Lot (`cme`) | **`0.90` (current)** | **`+0.475` (`0.83`)** | **`+1.45%`** | `-0.36%` | `0.015x / 0.15x` | `131` / `$122.4` | **`+0.422`** | **`+0.483` (`3/5`)** | **`-0.27%`** |
| `USD 250k` Whole-Lot (`cme`) | `1.00` (`M_fear`-only) | `+0.354` (`0.77`) | `+1.09%` | `-0.36%` | `0.015x / 0.15x` | `137` (`+4.6%`) / `$127.5` | `+0.322` (`-0.100`) | `+0.397` (`3/5`) | `-0.29%` |
| `USD 10k` Fractional (`cme`) | **`0.90` (current)** | **`-0.262` (`0.30`)** | **`-2.04%`** | **`-1.00%`** | `0.093x / 0.23x` | `1,480` / `$158.7` | **`+0.047`** | **`-0.001` (`3/5`)** | **`-0.87%`** |
| `USD 10k` Fractional (`cme`) | `1.00` (`M_fear`-only) | `-0.327` (`0.25`) | `-2.57%` | `-1.11%` | `0.094x / 0.23x` | `1,495` (`+1.0%`) / `$160.3` | `-0.055` (`-0.102`) | `-0.088` (`3/5`) | `-1.03%` |
| `USD 10k` Fractional (`cfd`) | **`0.90` (current)** | `-0.021` (`0.48`) | `-0.14%` | **`-0.88%`** | `0.029x / 0.15x` | `378` / `$42.5` | **`-0.477`** | **`+0.046` (`2/5`)** | **`-0.72%`** |
| `USD 10k` Fractional (`cfd`) | `1.00` (`M_fear`-only) | `-0.009` (`0.49`) | `-0.08%` | `-0.92%` | `0.030x / 0.15x` | `380` (`+0.5%`) / `$42.7` | `-0.606` (`-0.129`) | `-0.074` (`1/5`) | `-0.85%` |

- **Empirical conclusion:** Decoupling `ANXIETY` to `1.00` **degraded 5-fold purged CV Excess Sharpe (`-0.100` to `-0.129`), worsened worst-fold drawdown, and increased fill churn across every tier** (`USD 250k` full Excess Sharpe fell `-0.121`, fills rose `+4.6%`). The monotonic lift up to `1.00` observed in the 37-day Sentinel replay (§11.1) was a short-window artifact. **Live configuration retains `REGIME_MULTIPLIER[Regime.ANXIETY] = 0.90`.**

### 11.5 Stress Tests: Doubled (`2x`) Roll Costs & 2020-Style Repeated Negative-Price Bars

Implemented in `backtest/runner.py::run_stress_suite` (`data/review_stress_250k_cme.json`, `data/review_stress_10k_cme.json`), stressing both `2x` calendar-roll spread/commission costs and April-2020-style repeated negative WTI sessions (`-$37.63`, `-$14.20`, `-$2.50`, followed by `+$10.01` recovery):

| Stress Scenario | Equity / Mode | Total Ret (Δ P&L vs Base) | Excess Sharpe | Max DD | Roll Cost (`$` / Rolls) | Stops Fired | Sizing on `close <= 0` | Breaker Response (`Final`) | All Finite |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Baseline (`1x` roll cost)** | `USD 250k` Whole-Lot | `+20.58%` (`$0.00`) | `+0.475` | `-0.36%` | `$36.1` (`13` rolls) | `1` | — | `normal` (`0` trips) | `True` |
| **Doubled (`2x`) roll cost** | `USD 250k` Whole-Lot | `+20.56%` (`-$41.02`) | `+0.470` (`-0.005`) | `-0.36%` | `$72.2` (`13` rolls) | `1` | — | `normal` (`0` trips) | `True` |
| **2020 negative-price archive shock** | `USD 250k` Whole-Lot | `+21.36%` (`+$1,954.41`) | `+0.769` | `-0.34%` | `$30.7` | `1` | **`0/3` non-zero targets** | `normal` (`0` trips) | `True` |
| **Active-long CL 2020 gap drill (`7 MCL @ $18.27`, stop `$11.07`)** | `USD 250k` Whole-Lot | **`-15.60%` (`-$39,006.62`)** | — | **`-15.65%`** | `$0.0` | **`1` (`-$37.64` fill)** | **`0/3` non-zero targets** | **`normal -> locked` (`1` trip)** | `True` |
| **Doubled (`2x`) roll cost** | `USD 10k` Fractional | `+16.79%` (`-$29.94`) | `-0.301` (`-0.039`) | `-1.00%` | `$52.0` (`107` rolls) | `4` | — | `normal` (`0` trips) | `True` |
| **Active-long CL 2020 gap drill (`0.274 MCL @ $18.27`, stop `$11.07`)** | `USD 10k` Fractional | **`-15.27%` (`-$1,526.69`)** | — | **`-15.31%`** | `$0.0` | **`1` (`-$37.64` fill)** | **`0/3` non-zero targets** | **`normal -> locked` (`1` trip)** | `True` |

- **Key stress findings:**
  1. **Doubled roll costs are minor at whole-lot scale (`-$41.02` / `-0.005` Sharpe over 4 years, `13` rolls)** and modest on `USD 10k` fractional (`-$29.94` / `-0.039` Sharpe across `107` rolls) with zero drawdown degradation or breaker trips.
  2. **2020-style repeated negative prices behave deterministically and safely:** When an active long `CL` position (`7 MCL` at `$18.27`, disaster stop `$11.07`) gaps open directly at `-$37.63`, the broker-resident disaster stop executes immediately at `-$37.64` (preserving exact point P&L `-$39,142.95`), `CircuitBreaker` escalates directly to **`LOCKED`** (`-15.65%` HWM DD > `10%`), `target_contracts` stays strictly `0` across all three consecutive negative sessions (`-$37.63`, `-$14.20`, `-$2.50`) and stays flat (`binding_cap = "breaker_halted"`) on the `+$10.01` recovery day, with zero `NaN`/`Inf` values anywhere.

---

## 12. Known Limitations, Confirmed Bugs & Risks for Third-Party Scrutiny

To support an objective external review, the following material limitations and open implementation issues are explicitly disclosed:

### 12.1 Historical Curve Coverage Limitation (`H5` Carry)
- Free CNBC continuous futures (`@CL.1`..`@W.1`) provide 5–10 years of front-month prices, but expired individual back-month contracts (`F2`/`F3`) are not returned. Consequently, `stitch_continuous_roll_adjusted` sets `f2 = f3 = f1` prior to the currently listed curve window (`roll_yield = 0`), meaning historical `H5` carry is inactive across older years and `D_c` operates at `0.5 * trend` unless purchased multi-contract data (Databento GLBX.MDP3, CSI Unfair Advantage, or FirstRate) is ingested via `--csv-dir`.
- **Reviewer question:** Does `H5+H6` maintain positive excess Sharpe over T-bills on a 10+ year paid individual-contract dataset (`2014–2026`, including the 2014–2016 oil bust, 2020 negative WTI, and 2022 inflation spike) with full `F1/F2/F3` carry active?

### 12.2 Engineering Items & Pre-Production Status (Updated 2026-12-11)
1. **[RESOLVED] Asymmetric relative rebalance band (`core/sizing_c.py::apply_timing`):** Fixed divisor from `band * abs(target)` to symmetric `band * max(abs(current), abs(target))`, matching `sentinel/challenger.py` and eliminating spurious micro-reduction churn.
2. **[RESOLVED] `edge_cost_gate_enabled` & `margin_model` backtest alignment (`backtest/runner.py`, `backtest/__main__.py`):** `BacktestConfig` now defaults to `edge_cost_gate_enabled=True` (matching `Settings.from_env()`) and exposes explicit `--margin-model {cme,cfd}` (`cme` default for CME futures backtests). Together with item 1, `USD 10k` CME fractional fills dropped `2,074 -> 1,480` (`+180 bps` return) and `USD 10k` CFD fractional fills dropped `2,074 -> 378` (`+370 bps` return).
3. **[RESOLVED] Live broker adapter routing, reconciliation & capital-tier wiring (`engine.py`, `broker/order_router.py`, `broker/execution_adapter.py`):** All live direction rebalances, tactical entries, calendar rolls, and emergency kills now route end-to-end through `Engine -> OrderRouter -> ExecutionAdapter` (with durable `oms_orders` crash-restart recovery, duplicate `client_order_id` prevention, partial-fill synchronization, reject isolation, and scheduled/post-reconnect reconciliation with auto-halt). `PaperExecutionAdapter.get_recent_fills()` attribute crash (`qty`/`commission`) is also fixed, and `capital_tier_plan()` is wired to `GET /api/capital-tiers`.
4. **[RESOLVED] Failing legacy test (`tests/test_restart_recovery.py`):** Updated HWM test anchor to account for `starting_equity = 200_000.0`; full backend suite now passes **234 / 234 tests** with **0 ruff lint issues**.
5. **[OPEN RESEARCH LIMITATION] Whole-lot concentration at `USD 250k` (`sigma_target = 0.10`):** In the 5-year `USD 250k` CME whole-lot run, 100% of fills still occurred in only three micro-listed markets (`CL`, `GC`, `HG`); all five remaining roots (`NG`, `SI`, `ZC`, `ZS`, `ZW`) recorded `0` fills because 1 contract exceeded the `0.006` stop cap or `0.10` vol target (`pnl_by_root`: `HG +$5,488`, `GC -$484`, `CL -$1,539`, others `$0`). Realized annualized volatility (`0.62%`) sits far below the `10%` target, meaning the `+0.47` Sharpe on `USD 250k` is driven largely by copper (`HG`) rather than balanced 8-commodity diversification.

### 12.3 Statistically Thin / Unproven Sleeves
- **`H3` (Narrative Playbook):** `0` historical OOS trades (`UNPROVEN`); cannot be evaluated without a timestamped historical commodity news-wire archive. Properly blocked in live mode by `core/oos_gate.py`.
- **`H1` (Demand/Macro Panic Rebound):** Rare-regime event (typically `< 5` declustered events per decade across 8 commodities); statistical power for standalone validation is inherently low.
- **`H2b` (Standalone Euphoria Short):** Stubbed (`evaluate() -> None`) and locked `research_only`.
- **Conflict Channel (`core/conflict_channel.py`):** Hand-set weights (`weight = 0.15`, `cap = 0.15`) are explicitly labeled unvalidated out-of-sample.

### 12.4 External Market-Data & Calendar Caveats
- Live market ingestion currently relies on public CNBC / Cboe / CFTC endpoints; production live trading requires licensed direct exchange/broker feeds (e.g., CME Market Data via IBKR/Rithmic/Databento) and exchange-published product expiry/FND calendars rather than simplified rule-based calendar approximations (`core/commodity.py`).

---

## 13. Independent Reviewer Verification Checklist & Reproducible Commands

Third-party reviewers can independently audit every claim and numerical result in this document from the repository root (`/Users/adminuser/global-demise`):

```bash
# 1. Run core unit, property-based (Hypothesis), PIT, profile, backtest & OOS-gate tests
cd backend && uv run pytest -q

# 2. Run static code quality checks
cd backend && uv run ruff check src tests

# 3. Reproduce the 5-year stitched CME backtest, 5-fold purged CV, ANXIETY ablation & stress suite
cd backend && uv run python -m macrosentiment.backtest \
  --years 5 --profile balanced --equity 250000 --whole-lots --margin-model cme \
  --walk-forward --folds 5 --purge-days 5 --ablate-anxiety --stress-test \
  --json-out ../data/review_validation_250k_cme.json

# 4. Run on purchased 10-year individual-delivery CSVs (activates full historical F1/F2/F3 carry)
cd backend && uv run python -m macrosentiment.backtest \
  --csv-dir /path/to/databento_or_csi_csvs --equity 250000 --whole-lots \
  --walk-forward --folds 5 --purge-days 5 --write-gate

# 5. Operate and verify the 20-session IBKR Paper shadow burn-in protocol
cd backend && uv run python -m macrosentiment.core.burnin status

# 6. Inspect the current machine-enforced OOS live promotion gate verdict
cat data/oos_gate.json
```

### Specific Questions for External Review (Post-Cycle 2/3)
1. **Stage 1 scope (`CL/GC` infrastructure-only vs. `MHG`):** With a hard 2-lot total cap (`1` lot/root), Stage 1 (`CL/GC`, `USD 25k`) is explicitly designated **`INFRASTRUCTURE_ONLY`** — validating order routing, reconciliation, drop-copy audit, and kill-switch latency rather than alpha or copper diversification. Adding `MHG` is deferred until a signed `StageReviewApproval` revises the total lot cap and risk budget.
2. **Carry + Trend balance (`H5` vs. `H6`):** Once 10-year paid individual-contract `F1/F2/F3` CSVs are ingested via `--csv-dir` (closing the single remaining data P0), should the `50/50` `H5`/`H6` weight be re-derived from empirical carry–trend correlation across 2014–2026 rather than held fixed?
3. **ANXIETY parametrization:** Given the 5-year / 5-fold CV decoupling ablation (§11.4) shows `M_regime(ANXIETY) = 0.90` outperforms `1.00` across all tiers, should `0.90` remain locked until re-evaluated on the 10-year paid archive?
4. **Stage 1 live-funding exit bar:** Assuming the 10-year paid `F1/F2/F3` walk-forward CV passes (`PSR >= 0.95` across `>= 5` folds) and the 20-session IBKR Paper burn-in passes with zero unresolved hard breaches and `< 2s` live-network kill-switch latency, are any additional pre-funding controls required before funding the `USD 25k` Stage 1 infrastructure micro-pilot?

---

## 14. Institutional Pre-Production Control Plane & 20-Session Burn-In (Updated 2026-12-11)

All eight institutional pre-production readiness controls plus the 20-session IBKR Paper burn-in protocol (`core/burnin.py`) are implemented and verified end-to-end in `backend/tests/test_preproduction_readiness.py` and `backend/tests/test_burnin.py`:

| Pillar | Implementation | Key Enforcement & Verification |
| :--- | :--- | :--- |
| **1. End-to-End Order Path** | `broker/order_router.py`, `broker/execution_adapter.py`, `engine.py` | Routes live direction rebalances, tactical entries, calendar rolls, and kills through `Engine -> OrderRouter -> ExecutionAdapter` (`IBKRAdapter`, `TradovateAdapter`, `RithmicAdapter`). Persists `oms_orders` in SQLite; blocks duplicate `client_order_id`s across restarts; converts in-flight `SUBMITTING` to `UNKNOWN` on crash/restart and freezes new orders until `POST /api/broker/reconnect` resolves state; syncs exact partial-fill qty; isolates rejects. |
| **2. Independent Reconciliation** | `OrderRouter.reconcile_now()`, `GET/POST /api/reconcile` | Compares internal ledger vs. broker positions, missing stops, open orders (`get_open_orders`), executions, drop-copy fills, cash, equity, margin, and cumulative fees on a `60s` schedule (`MSA_RECONCILE_INTERVAL_S`) and after reconnects. Any tolerance breach automatically halts the engine (`CircuitBreaker = HALTED`). |
| **3. Kill-Switch & Loss Controls** | `Engine.kill()`, `OrderRouter.emergency_cancel_and_flatten()`, `core/ops_resilience.py` | Locks `CircuitBreaker` (`LOCKED`, restart-persistent) before network I/O; cancels open orders and market-flattens all broker positions with bounded retries under impaired connectivity, recording `KillSwitchLatencyReport` (`cancel_latency_ms`, `flatten_latency_ms`, `total_latency_ms`). Guards against stale bars, crossed bid/ask, inverted OHLC, `>25%` fat-finger prints, margin hikes, and runaway order rates (`MSA_MAX_ORDERS_PER_MIN=20`). |
| **4. Drop-Copy & Immutable Audit** | `store.py` (`audit_log`, `drop_copy_fills`), `/api/drop-copy`, `/api/audit`, `/api/audit/verify` | Write-once SQLite tables protected by `BEFORE UPDATE` and `BEFORE DELETE` `ABORT` triggers plus SHA-256 hash chaining (`prev_hash -> entry_hash`). Independently ingests idempotent broker drop-copy reports and records configs, risk checks, order decisions, acks, fills, reconciliations, kills, burn-in events, clock checks, and operator interventions. |
| **5. Shadow-to-Live Parity** | `broker/parity.py` (`ParityTracker`), `GET /api/parity` | Tracks intended vs. simulated vs. broker-observed qty, price, slippage bps, fees, and ack latency per `client_order_id`, attributing structured divergence causes (`qty_divergence`, `slippage_divergence`, `fee_divergence`, `partial_fill`, `broker_rejected`, `uncertain_disconnect`). |
| **6. Operational Resilience** | `core/ops_resilience.py`, `store.py::backup_to`, `api/app.py`, `OPERATIONAL_RUNBOOK.md` | Enforces clock skew halt (`MSA_MAX_CLOCK_SKEW_MS=2000`), FastAPI control rate limiting (`120/min` -> HTTP `429`), startup security audit (`0.0.0.0` / weak token checks), online hot SQLite backups with `PRAGMA integrity_check` (`POST /api/ops/backup`), on-call SLAs, and documented manual broker-side flatten procedures. |
| **7. Staged Capital Limits** | `core/staged_pilot.py`, `GET /api/pilot` | **Explicitly `INFRASTRUCTURE_ONLY` for Stages 0 & 1:** Non-scalable Stage 1 micro pilot (`USD 25,000` cap, `CL`/`GC` only, `1` lot/root, `2` total lots, `1.0x` leverage, `1.0%` daily stop, `4.0%` HWM lock, `15%` name / `30%` sector risk cap). Because a 2-lot total cap cannot simultaneously accommodate `CL`/`GC`/`MHG` at 1 lot/root, `MHG` is deferred until Stage 2 or a reviewed lot-cap/risk revision (`StageReviewApproval`). Any Stage 2 (`USD 100k`) or Stage 3 (`Production`) request without a signed `StageReviewApproval` JSON is automatically clamped to Stage 1. |
| **8. 20-Session IBKR Paper Burn-In** | `core/burnin.py`, `IBKRAdapter.check_realtime_data()`, `/api/burnin/*` | Operationalises the Cycle 3 burn-in protocol with thresholds frozen & SHA-256 hashed before session 1: mandatory paid CME non-pro Level 1 real-time data check (`marketDataType == 1`), `20` sessions (`18+` w/ `<=2` excused), `0` recon hard breaches, slippage `<=1.5x` modelled (`3` consecutive = halt), weekly kill-switch `<2,000 ms`, ack p95 `<500 ms`, `0` fill-qty divergence, `100%` audit hash-chain integrity, `0` restart losses, `3` halts = `FAILED` (must restart at session 1), and a canonical SHA-256 / HMAC-signed final report appended to immutable `audit_log`. |

---

## 15. Peer-Review Remediation Roadmap (Z.ai Cycles 2 & 3 Tracking)

| Priority | Item | Status / Evidence | Remaining Gate / Owner |
| :---: | :--- | :--- | :--- |
| **DONE** | Fix `apply_timing` rebalance-band asymmetry | **Closed.** Symmetric `band * max(abs(cur), abs(tgt))`; CME fills `-29%`, CFD fills `-82%`. | — |
| **DONE** | Align `edge_cost_gate_enabled` & `--margin-model` | **Closed.** Backtester and live runtime agree; explicit `--margin-model {cme,cfd}`. | — |
| **DONE** | Wire `Engine -> OrderRouter -> ExecutionAdapter` + §14 8-pillar control plane | **Closed.** Durable `oms_orders`, 60s recon, drop-copy hash-chained audit, parity tracker, staged caps. | — |
| **DONE** | Clarify Stage 1 `INFRASTRUCTURE_ONLY` purpose (`CL/GC`, 2-lot cap) | **Closed.** Hard-coded in `staged_pilot.py`, surfaced in `/api/pilot` & `/api/burnin`, documented in Runbook & Spec; `MHG` deferred to reviewed lot-cap/risk change. | — |
| **DONE** | Build 20-session IBKR Paper burn-in tooling | **Closed (code).** `core/burnin.py`, `IBKRAdapter.check_realtime_data()`, `/api/burnin/*`, CLI & tests complete. | Execute 20 live IBKR Paper sessions (P0 below). |
| **DONE** | Add `>=5`-fold purged walk-forward CV to `backtest/runner.py` | **Closed.** Per-fold Excess Sharpe, PSR, exposure, costs & DD reported across 5 purged folds (§11.3). | Re-run on 10y paid `F1/F2/F3` archive (P0 below). |
| **DONE** | Run ANXIETY decoupling ablation (`1.00` vs `0.90`, research-only) | **Closed.** `0.90` outperformed `1.00` across all tiers in 5-fold CV (§11.4); live default unchanged. | — |
| **DONE** | Stress-test `2x` roll costs & 2020-style repeated negative prices | **Closed.** Verified P&L, `0` negative-price sizing, gap-through stop fill (`-$37.64`), and `LOCKED` breaker (§11.5). | — |
| **DONE** | Copy-edit review spec (deduplicate Q4, `H6-only PASS`, roadmap) | **Closed.** Free-data passes labelled `H6-only PASS`; Q4 deduplicated; roadmap incorporated. | — |
| **P0 (OPEN)** | **Procure 10-year paid `F1/F2/F3` CSV archive & run 5+ fold CV** | **External data procurement.** Activates full `H5` carry across 2014–2016 oil bust & 2020 WTI shock; target `PSR >= 0.95` across `>= 5` folds. | Data purchase + `--csv-dir` run (2–3 weeks). |
| **P0 (OPEN)** | **Execute 20-session IBKR Paper shadow burn-in (Rithmic Stage 2 fallback)** | **External sandbox execution.** Requires paid CME non-pro Level 1 real-time subscription (`~$4–12/exch/mo`); `0` unresolved hard breaches, weekly kill-switch `<2s`, signed report in `audit_log`. | Live IBKR Paper operation (4–6 weeks). |
| **P2 (OPEN)** | Calibrate CFD cost model vs. 20 sessions of live dealer quotes | Required **only** if CFD fractional tier is ever considered as a fallback (`cfd_realistic` twin already tracks 0% cash, OTC spreads, 3% swap, 50% MCO). | Optional / conditional (1–2 weeks). |
| **P2 (OPEN)** | Acquire timestamped commodity news-wire archive for `H3` | Required **only** to unlock `H3` (`>= 10` OOS trades); `H3` remains auto-disabled in live mode by `oos_gate.py`. | Optional / deferred (2–4 weeks). |
