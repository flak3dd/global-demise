# MacroSentiment Alpha v3.2 (Commodities Edition) — Strategy Technical Memorandum for Third-Party Review

- **Document Classification:** External Quantitative, Risk & Governance Review Dossier
- **Strategy Version:** v3.2.2 (Rebalanced Execution, Stitched Historical Backtester & OOS Live Promotion Gate)
- **As-Of Date:** 2026-12-11
- **Status:** Paper / Research Validation — **Live Capital Gate Currently `BLOCKED` on Default Fractional Tier (`data/oos_gate.json`); Whole-Lot Pilot (`USD 250k`) Passes `H5+H6` Only (`H3` Unproven)**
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
| **Fear-Layer Value Add (Ablation)** | Positive across 5-year stitched OOS (`+4.61%` on `USD 250k` whole-lot; `+0.72%` on `USD 10k` fractional) and 33.3k real bars | `backtest/runner.py`, `broker/futures_paper.py` |
| **Rebalanced `ANXIETY` & Execution** | Lifting `ANXIETY` cut `0.65 -> 0.90` + patient bands (`0.25` / `4.0 ATR`) lifted 33.3k-bar Sharpe `+2.83 -> +3.44` (-37% churn) and `USD 250k` 5y Excess Sharpe `+0.33 -> +0.47` | `core/risk.py`, `config.py`, `data/stitched_backtest_5y.json` |
| **Live Capital Readiness** | **NOT YET READY FOR LIVE FUNDING.** Fractional `USD 10k` fails OOS (`-3.84%` vs T-bills); `H3` has `0` historical OOS trades (`UNPROVEN`); historical back-month curve requires paid archive; live broker adapters are interface-ready but not yet order-routed in `Engine` | `data/oos_gate.json`, `core/oos_gate.py`, `broker/execution_adapter.py` |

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

| Strategy Run | Equity / Mode | Total Ret | vs T-Bills | Fear Ablation | Excess Sharpe (PSR) | `H5+H6` ExSh | Max DD | Fees / Fills | OOS Live Gate |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| Old `balanced` (`0.15 / 3.0 / anx=0.65`) | `USD 10k` Fractional (pre-fix) | `+15.01%` | `-4.12%` | `+0.44%` | `-0.49` | `-0.82` | `-1.24%` | `$234.5` / `2,229` | **BLOCKED** |
| New `balanced` (`0.25 / 4.0 / anx=0.90`) | `USD 10k` Fractional (pre-fix) | `+15.29%` | `-3.84%` | `+0.72%` | `-0.50` (`0.15`) | `-0.82` | `-1.05%` | `$219.6` / `2,074` | **BLOCKED** |
| **New `balanced` (post-fix: sym band + edge gate)** | **`USD 10k` Fractional (`cme`)** | **`+17.09%`** | **`-2.04%`** | **`+2.52%`** | **`-0.26` (`0.30`)** | **`-0.49`** | **`-1.00%`** | **`$158.7` / `1,480`** | **BLOCKED** |
| **New `balanced` (post-fix: sym band + edge gate)** | **`USD 10k` Fractional (`cfd`)** | **`+18.99%`** | **`-0.14%`** | **`+4.42%`** | **`-0.02` (`0.48`)** | **`-0.10`** | **`-0.88%`** | **`$42.5` / `378`** | **BLOCKED** |
| New `patient` (`0.35 / 5.0 / anx=0.90`) | `USD 10k` Fractional | `+17.59%` | `-1.54%` | `-0.05%` | `-0.41` | — | `-0.50%` | `$104.8` / `971` | **BLOCKED** |
| New `active` (`0.06 / 2.25 / anx=0.90`) | `USD 10k` Fractional | `+11.44%` | `-7.69%` | `+4.23%` | `-0.50` | — | `-3.17%` | `$356.5` / `3,424` | **BLOCKED** |
| Old `balanced` (`0.15 / 3.0 / anx=0.65`) | `USD 250k` Whole-Lot (`cme`) | `+20.33%` | `+1.20%` | `+4.36%` | `+0.33` (`0.75`) | `+0.30` | `-0.48%` | `$192.8` / `193` | `H5+H6` PASS (`H3` 0t) |
| **New `balanced` (post-fix, `0.25 / 4.0 / anx=0.90`)** | **`USD 250k` Whole-Lot (`cme`)** | **`+20.58%`** | **`+1.45%`** | **`+4.61%`** | **`+0.47` (`0.83`)** | **`+0.46`** | **`-0.36%`** | **`$122.4` / `131`** | **`H5+H6` PASS (`H3` 0t)** |

**Key empirical takeaways:**
1. **Rebalancing strictly improved performance on every metric:** On the `USD 250k` whole-lot pilot, moving from old `balanced` to rebalanced `balanced` increased Excess Sharpe by **+42%** (`+0.33 -> +0.47`, `PSR 0.75 -> 0.83`), increased `H5+H6` Excess Sharpe by **+53%** (`+0.30 -> +0.46`), cut Max DD by **25%** (`-0.48% -> -0.36%`), cut fees by **37%** (`$192.8 -> $122.4`), and cut fills by **32%** (`193 -> 131`).
2. **Fear-Layer protection is the core positive contributor:** On `USD 250k`, keeping `M_fear` + `PANIC` sizing protection contributed **`+4.61%`** over the `no_fear` ablation twin, turning a net negative baseline into positive excess return over T-bills.
3. **Why `USD 10k` fractional fails while `USD 250k` whole-lot passes:** At `USD 10k`, fractional micro-rebalancing executes `~2,074` fills (`2.20%` of equity lost in `USD 0.10` min-commissions + slippage alone), whereas whole-lot execution at `USD 250k` with `hold_frac=0.50` executes only `131` fills (`0.049%` of equity in fees).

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

# 3. Reproduce the 5-year stitched CME historical backtest, ANXIETY sweep & Sentinel 33.3k-bar replay
cd backend && uv run python -m macrosentiment.backtest \
  --years 5 --profile balanced --sweep-anxiety --write-gate \
  --json-out ../data/stitched_backtest_5y.json

# 4. Run on purchased multi-contract individual-delivery CSVs (activates full historical F1/F2/F3 carry)
cd backend && uv run python -m macrosentiment.backtest \
  --csv-dir /path/to/databento_or_csi_csvs --equity 250000 --whole-lots --write-gate

# 5. Inspect the current machine-enforced OOS live promotion gate verdict
cat data/oos_gate.json
```

### Specific Questions Requested from External Review
1. **Alpha sufficiency vs. diversification:** Given realized volatility is `< 2%` and 5 of 8 markets sit at zero lots at `USD 250k` whole-lot sizing (`sigma_target = 0.10`), should the pilot either (a) restrict the universe to micro-listed markets (`MCL`, `MGC`, `SIL`, `MHG`), (b) raise minimum pilot equity / `book_risk_frac` to unlock grains & natural gas, or (c) evaluate CFD fractional execution net of dealer financing/spreads?
2. **Carry + Trend balance:** Once 10-year individual-contract `F1/F2/F3` data is loaded via `--csv-dir`, does `H5` Carry materially diversify `H6` Trend across post-2022 mean-reverting commodity regimes?
3. **Fear-Layer parametrization:** Is the hyperbolic damper (`kappa = 0.5`, `floor = 0.35`) combined with `ANXIETY = 0.90` and `PANIC = 0.35` optimal, or does double-counting between `M_fear` and `REGIME_MULTIPLIER` still over-compress risk during moderate volatility regimes?
4. **Live-execution readiness bar:** Software control planes for all 8 institutional pillars are now implemented and verified (see Section 14 and `OPERATIONAL_RUNBOOK.md`). What external empirical/operational evidence (10-year `F1/F2/F3` licensed data pass, shadow burn-in duration, broker sandbox fill-parity threshold) should gate Stage 1 micro-pilot funding?

---

## 14. Institutional Pre-Production Control Plane (Implemented & Verified 2026-12-11)

All eight institutional pre-production readiness controls have been built into the runtime engine and verified end-to-end in `backend/tests/test_preproduction_readiness.py` (5 comprehensive integration suites; **234 / 234 total backend tests passing**, **0 ruff errors**, clean TypeScript/Vite build):

| Pillar | Implementation | Key Enforcement & Verification |
| :--- | :--- | :--- |
| **1. End-to-End Order Path** | `broker/order_router.py`, `broker/execution_adapter.py`, `engine.py` | Routes live direction rebalances, tactical entries, calendar rolls, and kills through `Engine -> OrderRouter -> ExecutionAdapter` (`IBKRAdapter`, `TradovateAdapter`, `RithmicAdapter`). Persists `oms_orders` in SQLite; blocks duplicate `client_order_id`s across restarts; converts in-flight `SUBMITTING` to `UNKNOWN` on crash/restart and freezes new orders until `POST /api/broker/reconnect` resolves state; syncs exact partial-fill qty; isolates rejects. |
| **2. Independent Reconciliation** | `OrderRouter.reconcile_now()`, `GET/POST /api/reconcile` | Compares internal ledger vs. broker positions, missing stops, open orders (`get_open_orders`), executions, drop-copy fills, cash, equity, margin, and cumulative fees on a `60s` schedule (`MSA_RECONCILE_INTERVAL_S`) and after reconnects. Any tolerance breach automatically halts the engine (`CircuitBreaker = HALTED`). |
| **3. Kill-Switch & Loss Controls** | `Engine.kill()`, `OrderRouter.emergency_cancel_and_flatten()`, `core/ops_resilience.py` | Locks `CircuitBreaker` (`LOCKED`, restart-persistent) before network I/O; cancels open orders and market-flattens all broker positions with bounded retries under impaired connectivity, recording `KillSwitchLatencyReport` (`cancel_latency_ms`, `flatten_latency_ms`, `total_latency_ms`). Guards against stale bars, crossed bid/ask, inverted OHLC, `>25%` fat-finger prints, margin hikes, and runaway order rates (`MSA_MAX_ORDERS_PER_MIN=20`). |
| **4. Drop-Copy & Immutable Audit** | `store.py` (`audit_log`, `drop_copy_fills`), `/api/drop-copy`, `/api/audit`, `/api/audit/verify` | Write-once SQLite tables protected by `BEFORE UPDATE` and `BEFORE DELETE` `ABORT` triggers plus SHA-256 hash chaining (`prev_hash -> entry_hash`). Independently ingests idempotent broker drop-copy reports and records configs, risk checks, order decisions, acks, fills, reconciliations, kills, clock checks, and operator interventions. |
| **5. Shadow-to-Live Parity** | `broker/parity.py` (`ParityTracker`), `GET /api/parity` | Tracks intended vs. simulated vs. broker-observed qty, price, slippage bps, fees, and ack latency per `client_order_id`, attributing structured divergence causes (`qty_divergence`, `slippage_divergence`, `fee_divergence`, `partial_fill`, `broker_rejected`, `uncertain_disconnect`). |
| **6. Operational Resilience** | `core/ops_resilience.py`, `store.py::backup_to`, `api/app.py`, `OPERATIONAL_RUNBOOK.md` | Enforces clock skew halt (`MSA_MAX_CLOCK_SKEW_MS=2000`), FastAPI control rate limiting (`120/min` -> HTTP `429`), startup security audit (`0.0.0.0` / weak token checks), online hot SQLite backups with `PRAGMA integrity_check` (`POST /api/ops/backup`), on-call SLAs, and documented manual broker-side flatten procedures. |
| **7. Staged Capital Limits** | `core/staged_pilot.py`, `GET /api/pilot` | Non-scalable Stage 1 micro pilot (`USD 25,000` cap, `CL`/`GC` only, `1` lot/root, `2` total lots, `1.0x` leverage, `1.0%` daily stop, `4.0%` HWM lock, `15%` name / `30%` sector risk cap). Any request for Stage 2 (`USD 100k`) or Stage 3 (`Production`) without a valid signed `StageReviewApproval` JSON (`data/stage_approval.json`) is automatically clamped to Stage 1. |
| **8. Independent Validation** | `backtest/runner.py`, `core/sizing_c.py`, `OPERATIONAL_RUNBOOK.md` | Fixed asymmetric `apply_timing` band, aligned `edge_cost_gate_enabled=True` & explicit `--margin-model {cme,cfd}`, resolved all failing tests (`234/234` pass), documented commercial data licensing matrix and quarterly exchange FND/LTD calendar reconciliation procedure. |
