# MacroSentiment Alpha v3.2 (Commodities Edition) — Definitive Strategy, Architecture, Validation & Operations Specification

- **Document Role:** Single canonical strategy, quantitative specification, empirical validation dossier, governance design, and operational runbook (supersedes all prior v3.2 specs, strategy reviews, third-party memos, Sentinel concept docs, gap-trim notes, and standalone runbooks).
- **Strategy Version:** `v3.2.2` (Rebalanced Execution, Stitched Historical Backtester, PIT News Archive, Signal/LOMO Validation Suite, Closed-Loop Sentinel `v0.2-p3`, Institutional 8-Pillar Control Plane & 20-Session Burn-In Protocol)
- **As-Of Date:** 2026-12-16 (audited code `d52023b` & preserved artifacts in `data/*.json`)
- **Live Capital Status:** **BLOCKED — DO NOT FUND LIVE CAPITAL.**
  - Machine-enforced OOS gate ([data/oos_gate.json](data/oos_gate.json), `signature_mode=hmac_sha256`, `code_commit=d52023b`, `signal_suite_passed=false`): **`BLOCKED`** on both the 5-year free cache and the 18-year Barchart licensed curve (portfolio `-0.416` ExSh / `-16.20%` vs T-bills, `H5+H6` `-0.401` ExSh / `-13.16%` vs T-bills on `4,486` licensed sessions).
  - **18-year Barchart licensed curve (`2008-02-21 -> 2026-12-14`, `97.7%` strict pairwise-distinct `F1/F2/F3` carry; `99.7%` OOS carry; `44,936` COT PIT rows back to 2006):** Passing real F1/F2/F3 data exercises `H5` carry across `6/8` roots, **but fails the 13-check Signal/LOMO suite** ([data/signal_lomo_validation_licensed_250k_cme.json](data/signal_lomo_validation_licensed_250k_cme.json): `7` checks fail — `H5+H6` pooled ExSh `-0.317 < +0.50` [`Cal -0.196`, `DSR 0.003 @ M=20`], `PSR 0.204 < 0.95`, `mean_fold -0.177`, `2/5` positive folds, `CL 60.7% > 55%` concentration, LOMO `-CL = -0.390` / `-HG = -0.408 < +0.25`, and `H5+H6` fails synergy vs `H6-only +0.050` because `H5-only` is `-1.052`).
  - **5-year free cache (`2021-10-22 -> 2026-12-09`, `10.2%–10.3%` carry):** Fails the 13-check suite ([data/signal_lomo_validation_250k_cme.json](data/signal_lomo_validation_250k_cme.json): `7` checks fail — `10.2% < 80%` carry coverage, `H5+H6` pooled ExSh `+0.398 < +0.50`, `PSR 0.791 < 0.95`, `HG 99.7% > 55%`, LOMO `-HG = -0.318`).
  - Two **P0 gates** remain open: (1) achieve a positive, statistically significant, LOMO-resilient 13-check Signal/LOMO `PASS` on the licensed `F1/F2/F3` archive, and (2) execute the 20-session IBKR Paper shadow burn-in on paid CME real-time Level 1 data (`live_ibkr_paper_ready: false`).
- **Reference Codebase:** `backend/src/macrosentiment/` (Python 3.11, FastAPI, SQLite WAL, property-tested core, React 19 Web Console, SwiftUI iOS Companion, and `MSA-Sentinel v0.2-p3`)
- **Disclaimer:** This document describes a systematic quantitative research and paper-trading framework. It is not financial advice, an offer to manage capital, or a representation of audited live-account performance.

---

## 1. Executive Summary & Governing Thesis

**MacroSentiment Alpha v3.2 (Commodities Edition)** is a systematic, long/short multi-commodity futures strategy trading eight liquid CME/COMEX/NYMEX/CBOT markets across Energy, Metals, and Grains.

### 1.1 Core Principle: "Fear Sizes; Carry + Trend Directs"

1. **Directional alpha is strictly systematic carry + trend ($D_c \in [-1, 1]$):** The direction book blends seasonally adjusted futures curve roll yield (**H5 Carry**, 50%) and multi-horizon volatility-scaled time-series momentum (**H6 Trend**, 50%). **Sentiment, fear, news, conflict indices, and LLMs have zero input into the sign of the direction book.**
2. **Fear scales exposure downward ($M_{\text{fear}} \in [0.35, 1.0]$) and gates entry timing:** Implied volatility, term structure, 25-delta option skew, realized volatility bursts, corroborated news shocks, and point-in-time conflict pressure feed a per-commodity composite Fear index ($\tilde{F}_c$). Elevated fear hyperbolically shrinks sizing, drives a four-state dwell/hysteresis regime machine (`CALM`, `ANXIETY`, `PANIC`, `EUPHORIA`), and blocks risk-increasing entries whenever fear is actively accelerating.
3. **Crowding triggers asymmetric profit trims, never blind contrarian shorts:** Elevated greed/crowding ($\tilde{G}_c$) paired with price stretch triggers incremental reduce-only profit trims (**H2a**, **H2a-S**, **H4a**) capped at 25% of pre-trim size (under rebalanced `balanced`). Standalone contrarian shorting (**H2b**) is locked `research_only`.
4. **Rare-event tactical sleeves are isolated and risk-budgeted:** A dedicated tactical margin reserve (`10%` of equity) and open-risk ceiling (`1.5%` calm / `0.75%` if any root is in `PANIC`) govern demand/macro panic rebound longs (**H1**, executed in `F2`) and corroborated Tier-1 commodity narrative continuations (**H3**).
5. **Hard machine-enforced gates before live capital:** Non-paper adapters (`ibkr`, `tradovate`, `rithmic`) enforce an OOS excess-Sharpe promotion gate (`core/oos_gate.py`), staged non-scalable capital caps (`core/staged_pilot.py`, Stage 1 `INFRASTRUCTURE_ONLY`), end-to-end OMS/reconciliation/drop-copy audit (`broker/order_router.py`), and a 20-session IBKR Paper burn-in protocol (`core/burnin.py`).
6. **Live runs are locked against mid-session churn:** On `feed == "live"`, manual operator parameter edits are routed into isolated shadow/paper sleeves instead of corrupting the live track record, while `MSA-Sentinel v0.2-p3` runs closed-loop Walk-Forward PSR/DSR validation on real stitched bars and deploys only capped, auto-rollback-armed canary sleeves.

### 1.2 Verified System Scorecard (As of 2026-12-16)

| Dimension | Current Verified State | Code / Evidence Anchor |
| :--- | :--- | :--- |
| **Point-in-Time (PIT) Discipline** | Strictly causal `t-1` rolling statistics; CFTC COT gated at Fri 15:30 ET + 5m (`44,936` rows back to 2006 after removing `12k` cap); strictly-prior `t-1` IV/RR25/VIX/DXY; `7,447` PIT news items (`2019-01-03 -> 2026-12-11`) & `1.22M` 15m PIT GDELT buckets (`DATEADDED + 15m`) | `core/pit.py`, `core/features.py`, `data/news_archive.py`, `data/gdelt_archive.py`, `tests/test_warmup_pit.py` |
| **Roll-Adjusted Continuity & Barchart** | Additive Panama back-adjustment anchored to latest close; Barchart OnDemand client (`getHistory`, `getQuote`, `getFuturesOptions`) + licensed `F1/F2/F3` ingest (`97.7%` strict carry across 8 roots; 31/31 CME roots in `licensed_cme31` audited `PASS`) | `backtest/stitched_data.py`, `data/barchart.py`, `scripts/ingest_licensed_curve.py` |
| **Fear-Layer Value Add (Ablation)** | Post-follow-up (`kappa=0.50`, `$300`, fixed `concentration_cap`): `+0.04%`–`+1.12%` on `USD 250k` 5y (`-32.4%` CVaR95); `+1.51%`–`+3.72%` on `USD 10k` CME frac; `-1.56%` return delta with **`-15.0%` CVaR95 tail-risk reduction** on 18y licensed curve (`d52023b`) | `backtest/runner.py`, `broker/futures_paper.py`, `data/oos_gate.json` |
| **Rebalanced `ANXIETY` & Execution** | Frozen at `ANXIETY = 0.90` + patient bands (`0.25` / `4.0 ATR`) + `$300` min notional (initial free-sample decoupling; not re-tuned on licensed data — `0.95–1.00` led on 2026-12-15 free WF); next-open sensitivity in `§11.4a` | `core/risk.py`, `config.py` |
| **PIT News Archive & `H3` OOS** | `H3` evaluated causally on archived headlines: `+0.197` CME / `+0.195` CFD ExSh (`58` trades, 5y frac) and `+0.124` ExSh (`+0.36%`, `21` trades, 18y `$250k` licensed `d52023b`, note `64.4%` of news rows fall post-2023-12-11); drops `+0.22 -> +0.05` (`USD 10k` CME) under `--next-open` | `data/news_archive.py`, `data/oos_gate.json` |
| **Signal & LOMO Validation Suite** | Frozen 13-check gate (`criteria_digest e076afaf...`) **FAILS** on both 5y free cache (`10.2%` carry, `H5+H6` pooled ExSh `+0.398`, `HG` `99.7%`) and 18y Barchart licensed curve (`99.7%` carry, `H5+H6` pooled ExSh `-0.317`, `Cal -0.196`, `H6-only +0.050`, `H5-only -1.052`, `6/8` roots, `CL` `60.7%`) | `data/signal_lomo_validation_250k_cme.json`, `data/signal_lomo_validation_licensed_250k_cme.json` |
| **Pre-Registered Programmes (`M=34`)** | Commodity direction & commodity calendar-spread sleeves killed across `B1`, `C1`, `B1+C1`, `Option D1a/D1b`, `Option A`, `Option A-2`, and `Program E1` (`E1a -1.632`, `E1b -0.257`); `Program F1` (`M=30..34`) killed adverse-only (`+0.555`) & Schmitt-decoupled (`+0.559`) fear and confirmed existing coupled `F1_base` (`+0.733` ExSh, `PSR 0.979`, `5/5` folds, `TailRatio 2.3654`) beats pure vol-targeting (`F1_no_fear +0.508`, `TailRatio 2.4112`) by `+0.225` ExSh (`DSR 0.487@M=29` < `0.95`); **2023–2026 holdout UNTOUCHED** | `data/trial_registry.jsonl`, `data/option_a2_cme31_sleeves_preholdout.json`, `data/prereg_e1_roll_basis_mom.json`, `data/prereg_f1_adverse_fear.json`, `docs/PREREGISTRATION_F1_ADVERSE_FEAR.md` |
| **Governance & Gate Signing** | `signal_suite_passed=None` blocks promotion; `oos_gate.json` carries canonical `integrity_sha256`, `hmac_sha256`, `code_commit=d52023b`, `config_hash` (enforced on live path; unreadable key fails closed); `MSA_REQUIRE_OOS_GATE=0` honored only for `paper` / IBKR `DU*`/`DF*`; killed `direction_variant != "base"` blocked on live feeds/adapters; `Makefile` defaults strictly to `core8` | `core/oos_gate.py`, `engine.py`, `data/oos_gate.json`, `tests/test_audit_hygiene_guards.py` |
| **Institutional Control Plane & IBKR** | All 8 pre-production pillars + 20-session burn-in protocol + Web/iOS UI + preflight tool implemented; real-HTTP IBKR Client Portal wire-level audit `9/9` passed (`0.55 ms` kill); **0 burn-in sessions run** (`live_ibkr_paper_ready: false`) | `broker/order_router.py`, `broker/execution_adapter.py`, `core/burnin.py`, `data/independent_audit_report.json` |

---

## 2. System Architecture & Control Flow

```mermaid
flowchart LR
    subgraph Data["1. Market & PIT Data Layer"]
        CME["CME/CNBC F1·F2·F3 + Licensed CSVs"]
        COT["CFTC Disaggregated COT (Fri 15:30 ET PIT)"]
        IV["Cboe OVX/GVZ + OCC ETF Option Surfaces"]
        WIRES["11 RSS Wires + PIT News Archive + CFR Conflicts"]
    end

    subgraph Core["2. Deterministic Signal & Regime Engine"]
        FE["CommodityFeatureEngine (Strictly Causal t-1)"]
        REG["RegimeMachine (θ_c) + PanicKind Classifier"]
        SIG["H5+H6 Core | H2a/H2a-S/H4a Overlays | H1/H3 Tactical"]
    end

    subgraph Risk["3. Sizing, Hard Caps & Pre-Trade Gates"]
        SIZE["Vol-Target × M_fear × M_regime × M_cb × M_corr × M_event"]
        CAPS["Stop · Gap · Margin · 20% Name · 40% Sector · Lev · Stage Caps"]
        GATES["Sentiment Freshness · Edge-vs-Cost · OOS Gate · Sanity · CircuitBreaker"]
    end

    subgraph Exec["4. Execution, OMS & Accounting"]
        OMS["OrderRouter (Idempotent oms_orders · 60s Recon · Parity · Drop-Copy)"]
        ADAPT["PaperBroker | IBKR Client Portal | Tradovate | Rithmic"]
        TWIN["ParallelLedgerSuite (Ablation Twins + Manual/Canary Shadow Sleeves)"]
        AUD[("SQLite WAL + Hash-Chained audit_log")]
    end

    subgraph Gov["5. Governance (MSA-Sentinel v0.2-p3)"]
        OBS["Read-Only Observer (GET / RO SQLite) + Stitched Bar Lab"]
        REV["Walk-Forward PSR / DSR / BH-FDR Gatekeeper"]
        APP["Narrow-Surface Canary Applier (/api/canary/* + Auto-Rollback)"]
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
    GATES --> OMS
    OMS --> ADAPT
    ADAPT --> TWIN
    OMS --> AUD
    TWIN -. "GET-only / mode=ro" .-> OBS
    OBS --> REV
    REV --> APP
    APP -. "Gated /api/canary/* (X-API-Key)" .-> TWIN
```

---

## 3. Traded Universe, Contract Specifications & Continuous Series

Source of truth: `backend/src/macrosentiment/core/commodity.py` (`SPECS`).

| Root | Name | Sector | Full PV | Micro (PV) | Tick (Full USD) | Active Cycle | Skew Sign ($s_c$) | IV Index / ETF | CME Init. Margin (Micro) | CFD Margin (Max Lev) | Calm CFD Spread (bps) | Grain Limit |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :--- | :---: | :---: | :---: | :---: |
| **CL** | WTI Crude Oil | Energy | `1,000` bbl | `MCL` (`100`) | `0.01` (`$10`) | All 12 (`F..Z`) | `+1` | `OVX` / `USO` | `$6,600` (`$660`) | `10%` (`10x`) | `4.5` | — |
| **NG** | Henry Hub Nat Gas | Energy | `10,000` MMBtu | None | `0.001` (`$10`) | All 12 (`F..Z`) | `+1` | — / `UNG` | `$4,500` | `10%` (`10x`) | `18.0` | — |
| **GC** | COMEX Gold | Metals | `100` oz | `MGC` (`10`) | `0.10` (`$10`) | `G,J,M,Q,V,Z` | `+1` | `GVZ` / `GLD` | `$11,500` (`$1,150`) | `5%` (`20x`) | `2.0` | — |
| **SI** | COMEX Silver | Metals | `5,000` oz | `SIL` (`1,000`) | `0.005` (`$25`) | `H,K,N,U,Z` | `+1` | — / `SLV` | `$14,500` (`$2,900`) | `10%` (`10x`) | `8.0` | — |
| **HG** | COMEX Copper | Metals | `25,000` lb | `MHG` (`2,500`) | `0.0005` (`$12.50`) | `H,K,N,U,Z` | `-1` | — / None | `$7,500` (`$750`) | `10%` (`10x`) | `7.5` | — |
| **ZC** | CBOT Corn | Grains | `50` (`5,000` bu) | None | `0.25` (`$12.50`) | `H,K,N,U,Z` | `+1` | — / None | `$1,650` | `10%` (`10x`) | `15.0` | `35` c/bu |
| **ZS** | CBOT Soybeans | Grains | `50` (`5,000` bu) | None | `0.25` (`$12.50`) | `F,H,K,N,X` | `+1` | — / None | `$2,850` | `10%` (`10x`) | `14.0` | `85` c/bu |
| **ZW** | CBOT SRW Wheat | Grains | `50` (`5,000` bu) | None | `0.25` (`$12.50`) | `H,K,N,U,Z` | `+1` | — / None | `$2,250` | `10%` (`10x`) | `16.0` | `45` c/bu |

### 3.1 Roll Calendar, Panama Stitching & Negative-Price Guard
- **Roll schedule (`core/commodity.py::roll_date`):** Rolls `5` US business days before $\min(\text{LTD}, \text{FND})$. New `H1`/`H3` entries are blocked inside `in_roll_window` (`[roll_date - 1 bday, roll_date + 1 bday]`).
- **Additive Panama back-adjustment (`backtest/stitched_data.py`, `sentinel/stitcher.py`):** Exact roll gaps are accumulated into an additive offset anchored so `panama_close == close` at the latest bar. Point indicators (`EMA50`, `ATR20`, 1h fractals, TSMOM) read Panama levels so roll seams never manufacture fake volatility or signals.
- **Held-contract returns:** `held_ret_1d` and `pnl_pts_1d` are computed strictly on the outgoing held contract through roll date; unadjusted continuous seams strip the roll jump (`open - prev_close` or contract seam delta) out of returns and into the Panama offset.
- **Negative-price guard:** Prices $\le 0$ (e.g., WTI 2020-04-20 at `-$37.63`) remain valid economic bars: percentage return is set to `None` (`NaN`), additive point P&L is preserved, and target sizing forces `0` (`non_positive_price`).

---

## 4. Data Ingestion & Point-in-Time (PIT) Anti-Leakage Protocol

| Data Family | Live Source | Historical Backtest Source | PIT Release Rule / Guard |
| :--- | :--- | :--- | :--- |
| **Futures OHLCV (`F1/F2/F3`)** | CNBC Globex 1m/5m/1D + live quotes (upgrade to licensed CME feed before Stage 1 live) | CNBC 5y continuous `@ROOT.1` + listed curve, **or** licensed individual-contract CSVs (`--csv-dir`, via `scripts/ingest_licensed_curve.py` for Databento `GLBX.MDP3` / CSI / FirstRate) | Completed bars only (`ts <= now - 5s`); `stitch_continuous_roll_adjusted` strips roll seams |
| **CFTC Disaggregated COT** | CFTC Socrata API (`72hh-3qpy`, 6h refresh) | Paginated CFTC Socrata API (`4,384` rows across 5y) | `pit.cot_available_ts`: Tuesday as-of $\rightarrow$ **Friday 15:30 ET + 5m ingest latency** (holiday-shifted) |
| **Implied Volatility (`IV30`, Skew)** | Cboe live `OVX`/`GVZ` + delayed OCC ETF option chains (`USO`/`GLD`/`SLV`/`UNG`, 10m refresh) | Cboe `OVX`/`GVZ` daily CSV archives (`4,331` days); causal RV stand-in where absent | `pit_surface` and `prior_close_value` forbid leaking future option surfaces onto earlier bars |
| **Physical / Macro Overlays** | `.VIX`, `.DXY`, `@RB.1`, `@HO.1`; optional `EIA_API_KEY` / `FRED_API_KEY` | `.VIX`, `.DXY`, `@RB.1`, `@HO.1` daily archives | EIA WPSR: Wed 10:30 ET + 5m; EIA NG Storage: Thu 10:30 ET + 5m |
| **News Wires & PIT News Archive** | 11 sandboxed RSS wires (`<UNTRUSTED_DATA>` quarantine + 4-gram MinHash dedup, 60s poll) | **`data/historical_cache/news_archive.sqlite3`** (`data/news_archive.py`): **`6,351` timestamped headlines** (`2021-10-22` $\rightarrow$ `2026-12-11`) from Fed press JSON, EIA RSS, Google News commodity windows, and captured live `news_items` | Strictly causal replay (`prev_ts < available_ts <= bar.ts`) through `NarrativeClusterTracker`; rumor & retraction gated |
| **CFR Conflict Tracker** | CFR Global Conflict Tracker (6h poll, `world_intel.sqlite3`) | Disabled in historical backtests (`conflicts_enabled=False`; no multi-year archive) | Reads strictly `available_ts <= bar.ts`; stale (`> 7d`) observations drop to `ΔF = 0` |

**Causal statistics invariant (`core/features.py`):** Every `RollingZ`, `RollingOLSResidual`, `seasonal_norm`, `EMA50`, `ATR20`, and `RV_EWMA` scores bar $t$ strictly against state pushed from $t - 1$ and earlier. Daily settlement buffers push only at `bar.session_close == True` *after* emitting features.

---

## 5. Mathematical Specification of Features & Signals

Source of truth: `backend/src/macrosentiment/core/features.py`.

### 5.1 Direction Score $D_c \in [-1, 1]$ (`H5` Carry + `H6` Trend)
1. **H5 — Seasonally Adjusted Carry:**
   $$RY_c(t) = \frac{\ln(F_{c,1}(t) / F_{c,3}(t))}{\tau_{c,3}(t) - \tau_{c,1}(t)}, \quad RY^{\text{SA}}_c(t) = RY_c(t) - \hat{\mu}_{\text{month}}^{\text{PIT}}$$
   $$z_{\text{carry}} = \frac{RY^{\text{SA}}_c(t)}{\max(\sigma_{3y}(RY^{\text{SA}}_c),\, 0.03)}, \qquad C_c(t) = \tanh\!\left(\frac{z_{\text{carry}}}{2}\right)$$
2. **H6 — Volatility-Scaled Time-Series Momentum (TSMOM):** Over lookbacks $L \in \{21, 63, 252\}$ trading days with blended vol forecast $\sigma^{\text{fc}}_c = 0.5\,\sigma^{\text{RV}}_c + 0.5\,\sigma^{\text{IV30}}_c$ (or $\sigma^{\text{RV}}_c$ when IV absent):
   $$T_c(t) = \frac{1}{|L_{\text{avail}}|} \sum_{L \in L_{\text{avail}}} \tanh\!\left(\frac{r_{c,L}(t)}{\max(\sigma^{\text{fc}}_c(t)\sqrt{L/252},\, 10^{-4})}\right)$$
3. **Combined Direction:** $D_c(t) = 0$ if $F_{c,1}(t) \le 0$, else $\text{clip}(0.5\,C_c(t) + 0.5\,T_c(t), -1, 1)$ (or `1.0×` the sole enabled leg when only `H5` or `H6` is enabled).

### 5.2 Composite Fear ($F_c$, $\tilde{F}_c$, Velocity $v_F$)
Two orthogonally timed channels with within-channel weight renormalization whenever an optional/out-of-hours input is absent:
- **Slow Fear ($F_{\text{slow}}$, 504d rolling, min 60d):** `0.40` $\ln(\text{IV30})$ $z$-score (seasonally adjusted for `NG`/`ZC`/`ZS`/`ZW`; RV stand-in if IV absent) + `0.35` causal 504d OLS residual of `IV1m/IV3m` on $\ln(\text{IV30})$ + `0.25` signed causal OLS residual of `RR25` on $\ln(\text{IV30})$ ($\times s_c$).
- **Fast Fear ($F_{\text{fast}}$, 60d intraday 5m):** `0.15` RTH intraday $\Delta \ln(\text{IV30})$ + `0.10` RV burst $z$-score + `0.10` asymmetric price impulse (`impulse_up`/`impulse_dn`) + `0.45` time-of-day normalized news-impulse EWMA (`halflife = 6` bars = 30m).
- **Blend, Conflict Channel & Velocity:**
  $$F_{\text{raw}} = z\big(0.55\,F_{\text{slow}} + 0.45\,F_{\text{fast}}\big), \qquad \Delta F_{\text{conflict}}(c, t) = \min\!\Big(0.15,\; 0.15 \cdot P_{\text{fear}}(c,t) + \sum_{\text{worsening}} 0.05\,e_c\,\max(0, 1 - \tfrac{\Delta t}{7\text{d}})\Big)$$
  $$F_c = F_{\text{raw}} + \Delta F_{\text{conflict}}, \qquad \tilde{F}_c = \text{EWMA}_{3\text{ bars}}(F_c), \qquad v_F(t) = 4 \cdot (\text{EWMA}(F_{\text{fast}})_t - \text{EWMA}(F_{\text{fast}})_{t-3})$$
- **IV variance share audit:** `iv_var_share` tracks exponentially weighted IV-family share against total fear (spec ceiling $\le 0.65$).

### 5.3 Composite Greed / Crowding ($\tilde{G}_c$), `structural_stress`, & Isolated Outlook
- **Greed ($\tilde{G}_c$):** `0.30` probit-ranked PIT COT MM net % OI + `0.20` $z(RY^{\text{SA}})$ + `0.15` 20d ETF flow imbalance + `0.10` $z(\Delta\ln\text{OI}_{20\text{d}}\cdot\text{sign}(r_{20\text{d}}))$ + `0.25` $z\big((\text{panama\_close}-\text{EMA}_{50})/\text{ATR}_{20}\big)$.
- **`structural_stress` flag:** `True` if any holds (with 5y percentile buffers requiring populated multi-year windows): `iv30 >= 5y p90`, `iv_term_ratio >= 5y p95`, $|z(RY^{\text{SA}})| \ge 2.0$, $|z(F_1-F_2)| \ge 2.0$, aligned seasonal inventory $|z| \ge 1.5$, `CL` 3-2-1 crack $z \ge 2.0$, `GC`/`SI` implied lease $z \ge 2.0$, `VIX >= 28` (`CL`/`HG`/`SI`), or 20d `DXY`/`TIPS` change $\ge$ 5y `p95` (`GC`/`SI`).
- **Display-only Outlook (`core/outlook.py`):** 1d/5d 68%/95% ranges recalibrated via realized standardized errors `[0.65, 1.85]` and directional probabilities calibrated OOS via L2 Platt / PAVA isotonic regression; probabilities are stripped from display whenever `n < 15` or OOS BSS fails to beat both a coin flip and climatology. Never enters trading logic.

---

## 6. Regime Detection & Panic Classification

Sources: `core/regime.py`, `core/panic_kind.py`.

| Parameter | Intraday Reference | Daily-Backtest Override (`runner.py`) | Function |
| :--- | :---: | :---: | :--- |
| `anx_enter` / `anx_exit` | `1.0` / `0.7` | Quantile-remapped (min 120 obs) | Enter/exit `ANXIETY` on $\tilde{F}_c$ |
| `panic_enter` | `2.2` | Quantile-remapped | Immediate `0m` entry into `PANIC` on unsmoothed $F_c$ |
| `panic_enter_fast` + `panic_vel_fast` | `1.8` & `1.5` $z$/hr | Quantile-remapped | Fast-shock immediate entry into `PANIC` |
| `panic_exit` / `panic_exit_dwell_min` | `1.4` / `60m` | `2,880m` (2 sessions) | Hysteresis dwell to leave `PANIC` |
| `euph_enter_g` / `euph_enter_f` | `1.5` / `0.0` | Quantile-remapped | Enter `EUPHORIA` when $\tilde{G}_c \ge 1.5$ and $\tilde{F}_c \le 0.0$ |
| `confirm_min` / `min_state_min` | `30m` / `60m` | `1,440m` / `2,880m` | Non-panic confirmation & minimum state dwell |
| `max_gap_min` / `max_missed_bars` | `15m` / `1` | `10,080m` (7d) | Reset pending transitions across data gaps |

**`PanicKind` classification (locked per episode; 24h merge window; declustered universe-wide via `[open, close + 2d]`):**
- `SUPPLY_SHOCK` ($\Delta RY^{\text{SA}}_{5\text{d}}\,z \ge +2.0$, $r_{5\text{d}}\,z \ge +1.0$): **blocks H1 longs**.
- `DEMAND_COLLAPSE` ($\Delta RY^{\text{SA}}_{5\text{d}}\,z \le -2.0$, $r_{5\text{d}}\,z \le -1.0$): **H1 eligible**.
- `MACRO_LIQUIDATION` (universe stress breadth $\ge 50\%$, `structural_stress`, $r_{5\text{d}}\,z \le -0.5$): **H1 eligible**.
- `UNCLASSIFIED` or conflicting label: **fail-safe blocks H1** for the remainder of the episode.

---

## 7. Complete Hypothesis Register

Source of truth: `backend/src/macrosentiment/core/signals.py`.

| ID | Name | Sleeve | Action | Contract | Entry Trigger | Stops / Targets / Horizon (Rebalanced `balanced`) | Lock / Cooldown | Live Status |
| :--- | :--- | :--- | :--- | :---: | :--- | :--- | :--- | :--- |
| **H5** | Seasonally Adjusted Carry | Core Direction | Long / Short | `F1` | Daily settlement rebalance (50% of $D_c$); gated by `entry_threshold = 0.06` & `rebalance_band = 0.25` | `4.0 × ATR_1d` broker disaster stop | — | Enabled (OOS-gated in live) |
| **H6** | 1 / 3 / 12m TSMOM Trend | Core Direction | Long / Short | `F1` | Daily settlement rebalance (50% of $D_c$); same timing/threshold gates | `4.0 × ATR_1d` broker disaster stop | — | Enabled (OOS-gated in live) |
| **H2a** | Euphoria Crowded-Long Trim | Overlay | `REDUCE` (Longs) | `F1` | `EUPHORIA` + `stretch >= 2.5` + `greed_rolling_over` | `8%` trim step (`25%` cumulative cap) | 1× / euphoria ep | Enabled |
| **H2a-S** | Crowded-Short Contango Trim | Overlay | `REDUCE` (Shorts) | `F1` | `crowded_short` + `stretch <= -2.5` + `greed_turning_up` | `8%` trim step (`25%` cumulative cap) | 1× / episode | Enabled |
| **H4a** | Swing Greed-Divergence Trim | Overlay | `REDUCE` | `F1` | Causal `t+2` 1h Panama fractal high/low divergence vs $\tilde{G}_c$ | `8%` trim step (`25%` cumulative cap) | 1× / swing | Enabled |
| **H1** | Demand/Macro Panic Rebound | Tactical | `LONG` | **`F2`** | `PANIC` + `h1_eligible` + `fear_decelerating` + 1h `price_holding` + `curve_not_breaking`; no roll/blackout/credit stress | `r = 0.15%`, `k_stop = 2.4 ATR_1d`, `2.5R` target, `12.5d` horizon, `2.0 ATR` trail | 1× / panic ep + 12h stop cooldown | Enabled (rare-event pilot) |
| **H3** | Commodity Narrative Playbook | Tactical | `LONG` / `SHORT` | `F1` | Corroborated non-rumor, non-retracted Tier-1 cluster (`urgency >= 0.65`) on allowed channel (`POLICY_OPEC`, `WEATHER_CROP`, `INFLATION`/`DEFLATION`, `DEMAND_SHOCK` ex-credit-stress; **`GEOPOLITICAL` strictly blocked**) + `post_shock_hold` | `r = 0.25%`, `k_stop = 3.0 ATR_1h`, `2.5R` target, `3.75d` horizon | 1× / cluster + 12h stop cooldown | Enabled in paper; OOS `PASS` on PIT news archive (`58` trades, `+0.20` ExSh), live blocked by `H5+H6` |
| **H2b** | Standalone Euphoria Short | Tactical | `SHORT` | `F1` | Unimplemented stub (`evaluate() -> None`) | Research-only until positive OOS net of roll costs | Gated unless `MSA_ENABLE_H2B=1` | **Disabled / Research-Only** |

---

## 8. Position Sizing, Rebalanced Profiles & Hard Risk Architecture

Sources: `core/sizing_c.py`, `core/risk.py`, `config.py`.

### 8.1 Multi-Layer Position Sizing Equation

Base risk targets (spec §7.1, guarded by `tests/test_strategy_profiles.py`): portfolio volatility target $\sigma^* =$ `10%` annualised (`MSA_SIGMA_TARGET=0.10`) and per-trade stop-risk fraction $r_{\text{book}} = 0.6\%$ (`MSA_BOOK_RISK_FRAC=0.006`).

$$Q^{\text{vt}}_c = \frac{E \cdot |D_c| \cdot \frac{\sigma^*_{\text{eff}}}{\sigma^{\text{fc}}_c}}{n_{\text{eff}} \cdot P_c \cdot \text{PV}_c} \cdot M_{\text{fear}}(\tilde{F}_c) \cdot M_{\text{regime}} \cdot M_{\text{cb}} \cdot M_{\text{corr}} \cdot M_{\text{event}}$$

- **Hyperbolic Fear Damper:** $M_{\text{fear}}(\tilde{F}) = \text{clip}\!\big(1 / (1 + \kappa \max(\tilde{F}, 0)),\; 0.35,\; 1.0\big)$ with default $\kappa = 0.50$ (`DEFAULT_FEAR_KAPPA`, re-confirmed 2026-12-14 on the post-concentration-fix composite tail + walk-forward-Sharpe criterion; see §13.2).
- **Rebalanced Regime Multipliers (`core/risk.py::REGIME_MULTIPLIER`):** `CALM = 1.00`, **`ANXIETY = 0.90`** (`MSA_ANXIETY_MULT=0.90`), `EUPHORIA = 0.50`, `PANIC = 0.35`.
- **Diversification & Co-Stress:** $n_{\text{eff}} = \text{clip}(N / (1 + (N-1)\bar{\rho}), 1, N)$; $M_{\text{corr}} = 1.0$ (Calm/Euphoria), $1/\sqrt{k}$ (Anxiety), $1/k$ (Panic) across $k$ co-stressed sector peers.
- **Scheduled Event Scaling (`core/pit.py`):** Tier A events impose `[-30m, +15m]` entry blackout and `0.5` pre-event sizing (`[-2h, -30m]`); Tier B imposes `0.5` sizing (`[-2h, +15m]`).

### 8.2 Hard Risk Caps (Minimum Always Wins)
1. **Disaster Stop-Risk Cap:** $Q^{\text{stop}}_c = \dfrac{E \cdot r_{\text{eff}} \cdot M_{\text{cb}} \cdot M_{\text{regime}} \cdot M_{\text{corr}} \cdot M_{\text{event}}}{k_{\text{stop}} \cdot \text{ATR}_{1\text{d}} \cdot \text{PV}_c}$.
2. **Beyond-Stop Tail-Gap Cap:** $Q^{\text{gap}}_c = \dfrac{E \cdot g_{\max} \cdot M_{\text{cb}} \cdot M_{\text{corr}} \cdot M_{\text{event}}}{\sigma_{\text{gap}} \cdot \text{ATR}_{1\text{d}} \cdot \text{PV}_c}$ ($g_{\max} = 2\%$ balanced; CBOT grains enforce $\sigma_{\text{gap}} = \max(3.0,\, 2 \cdot \text{daily\_limit} / \text{ATR}_{1\text{d}})$).
3. **Initial Margin Cap & Tactical Reserve:** Total initial margin $\le 40\%$ (`10%` reserved for tactical, `30%` for direction). CME stresses margin `1.5x` in `ANXIETY`/`PANIC`; CFD mode uses `5%` Gold / `10%` other roots with an internal `2.0x` Margin Close-Out buffer.
4. **Gross Notional Leverage Cap:** $\le 3.0\times$ equity (`cme`), $\le 5.0\times$ equity (`cfd`).
5. **Concentration Caps (`core/risk.py::concentration_cap`):** Single-commodity open stop-risk $\le 20\%$ of book risk budget; single-sector open stop-risk $\le 40\%$. The book risk budget is `equity × book_risk_frac × book_risk_budget_roots(n_active)` where `book_risk_budget_roots = max(n_active, 1/0.20)` (8 on the full book, 5 on the 3-root CL/GC/HG pilot). The earlier anchor `max(n_eff, 1)` made the 20% name cap equal only `0.2 × n_eff` of one trade's stop-risk budget (≈`0.4×` on the pilot), which silently clipped single-trade size (943 `sector_or_name_cap` blocks on the pilot; fixed 2026-12-14, §13.2).
6. **Tactical Open-Risk Cap:** $\le 1.5\%$ of equity (`0.75%` if any commodity is in `PANIC`).
7. **Symmetric Timing & Turnover Gate (`core/sizing_c.py::apply_timing`):** Blocks opening/increasing when $|D_c| < 0.06$ or when `fear_rising` is `True`; skips resizes within symmetric relative no-trade band `band * max(abs(cur), abs(tgt))` (`25%` under `balanced`).
8. **Pre-Event Existing-Position Trim (implemented):** `core/pit.py::scheduled_event_state` flags `pre_event_trim` in `[-120m, -15m]` before Tier-A releases (EIA Petroleum / NatGas storage, USDA WASDE, OPEC+ Ministerial, FOMC, and US Nonfarm Payrolls — **NFP is Tier A only for `GC`/`SI`; it is Tier B, sizing-only, for every other root**). `FuturesPaperBroker.apply_pre_event_trim` then cuts the existing direction-book position to the tighter of `keep_mult × |qty|` (default `0.50`, `MSA_PRE_EVENT_KEEP_MULT`) and the gap-safe ceiling `equity × 2% / (max(gap_sigma, 4) × ATR_1d × PV)`; CBOT grains with a daily limit and 1-lot whole-lot positions over the gap budget are flattened rather than carried into a limit-lock; fractional dust below half the gap budget is not churned. The trim is reduce-only and exempt from `min_trade_notional` and the edge-vs-cost gate; it fires once per `(root, event_key)`, is enabled by default (`MSA_PRE_EVENT_TRIM=1`) and is **required** by `check_live_trading_allowed`. Still open: post-event rebuild timing (the book simply re-enters through the normal daily rebalance) and calendar coverage beyond the listed releases.

### 8.3 Strategy Profiles (`config.py::STRATEGY_PROFILES`) & 3-Slider Budget (`groups-v1`)

| Parameter | `active` | `balanced` **(Default)** | `patient` |
| :--- | :---: | :---: | :---: |
| `size_mult` ($\times \sigma^*$) / `risk_mult` ($\times r_{\text{book}}$) | `1.75` / `1.75` | **`1.00` / `1.00`** | `0.50` / `1.00` |
| `rebalance_band` / `entry_threshold` | `0.06` / `0.00` | **`0.25` / `0.06`** | `0.35` / `0.12` |
| `h3_min_urgency` / `dir_k_stop` (ATR) | `0.50` / `2.25` | **`0.65` / `4.00`** | `0.75` / `5.00` |
| `tactical_horizon_mult` / `tactical_k_stop_mult` | `0.50` / `0.80` | **`1.25` / `1.20`** | `2.50` / `1.50` |
| `tactical_target_r` / `trail_atr_mult` | `1.5R` / `1.00` | **`2.5R` / `2.00`** | `3.0R` / `2.75` |
| `trim_frac` / `trim_max_cum` | `0.15` / `0.40` | **`0.08` / `0.25`** | `0.05` / `0.20` |
| `max_margin_frac` / `tactical_reserve_frac` / `max_gap_loss_frac` | `0.70` / `0.175` / `0.035` | **`0.40` / `0.10` / `0.020`** | `0.40` / `0.10` / `0.020` |
| `min_lot_frac` / `hold_frac` | `0.60` / `None` | **`0.60` / `0.50`** | `0.40` / `0.75` |

The console exposes a 100-point 3-slider weight budget (`margin`, `risk`, `tempo`, `groups-v1`); uniform `33.33 / 33.33 / 33.33` reproduces the preset identically. On live-locked runs, manual slider edits route into isolated shadow sleeves (§10.1).

### 8.4 Dual-Horizon Portfolio Circuit Breaker (`core/risk.py::CircuitBreaker`)

| State / Rule | Trigger | $M_{\text{cb}}$ | Recovery Path |
| :--- | :--- | :---: | :--- |
| **`NORMAL`** | Default | `1.0` | — |
| **CME Daily Loss Stop** | Intraday DD $\ge 2.0\%$ from 18:00 ET session start (`1.0%` in Stage 1) | `0.0` (session) | Auto-clears at next CME 18:00 ET boundary |
| **`RISK_HALVED`** | 20d DD $> 3.0\%$ **or** HWM DD $> 6.0\%$ | `0.5` | Returns to `NORMAL` when 20d DD $\le 0$ and HWM DD $\le 6\%$ |
| **`HALTED`** | 20d DD $> 5.0\%$, probation DD $> 2.5\%$, recon breach, clock skew, or runaway rate | `0.0` | Transitions to `PROBATION` after `24h` (`72h` if `PANIC`) |
| **`PROBATION`** | Post-halt or post-manual-reset | `0.5` | Requires `10` closed trades, positive PnL vs anchor, 20d DD $\le 3\%$ |
| **`LOCKED`** | HWM DD $> 10.0\%$ (`4.0%` Stage 1), non-finite equity, or Kill Switch | `0.0` | **Permanent across restarts** until explicit `POST /api/breaker/reset` |

---

## 9. Pre-Trade Gates, Execution Adapters & Cost Models

### 9.1 Three Independent Pre-Trade Gates
1. **Sentiment Freshness Gate (`core/sentiment_gate.py`):** Blocks risk-increasing entries (`OPEN`, `ADD`, risk leg of `FLIP`, `H1`/`H3`) if `IV30`/surface `> 6h`, `COT > 17d`, live news `> 15m`, or conflict channel `> 7d`. Exits, stops, trims, and rolls are never blocked.
2. **Edge-vs-Cost Suppression Gate (`core/edge_cost.py`):** Suppresses risk-increasing entries whenever expected gross edge (prior annual IR `0.45` over 21d scaled by $|D_c|$; `0.08` win-edge for tactical) divided by round-trip fees + slippage ticks falls below `edge_cost_min_ratio` (`1.0`). De-risking trades are never suppressed.
3. **OOS Excess-Sharpe Live Promotion Gate (`core/oos_gate.py`):** Enforced whenever `MSA_EXECUTION_ADAPTER != "paper"` and `MSA_REQUIRE_OOS_GATE=1`: requires `oos_days >= 252`, portfolio excess Sharpe & return vs T-bills `> 0`, `H5+H6` excess Sharpe & return `> 0`, and `H3` `trades >= 10` with positive excess Sharpe/return (otherwise `H3` is auto-disabled on live boot and blocked with HTTP `409`).

### 9.2 Execution Adapters & Cost / Collateral Accounting (`broker/`)
- **Adapters (`broker/execution_adapter.py`):** Unified `ExecutionAdapter` supporting `PaperExecutionAdapter` (wrapping `FuturesPaperBroker`), `IBKRAdapter` (with live HTTP `IBKRClientPortalTransport`, conid resolution, bracket OCO orders, reply-confirmation handling, `marketDataType == 1` / field `6509` real-time verification, and cancel/flatten), `TradovateAdapter`, and `RithmicAdapter`. Live adapters disable fractional mode (integer contracts only) and default `margin_model="cme"`.
- **CME Futures Costs:** `$0.85/side` micros (`MCL`, `MGC`, `SIL`, `MHG`), `$2.25/side` fulls (`NG`, `ZC`, `ZS`, `ZW`); fractional paper applies `$0.10` min commission and skips routine risk-increasing / same-side resizes `< $300` notional (`DEFAULT_MIN_TRADE_NOTIONAL`, adopted 2026-12-14; exits, overlay/pre-event trims and breaker / margin-call de-risking are exempt). Slippage: `0.5` tick (`CALM`/`EUPHORIA`), `1.5` (`ANXIETY`), `3.0` (`PANIC`). Calendar rolls charge 2-side commission + 1-tick spread slippage.
- **CFD Model (`margin_model="cfd"`):** Calm full spreads (`2.0–18.0 bps`) scaled `1.0x`/`1.25x`/`2.25x`/`4.5x` across regimes, plus `3.0%` p.a. financing markup on undated CFDs. Unencumbered cash accrues `4.25%` p.a. T-bill yield (`/ 252`) in `cme` mode (`0%` in `cfd_realistic` twin).

---

## 10. Governance, Live Config Lock & MSA-Sentinel (`v0.2-p3`)

### 10.1 Live-Run Parameter Lock & Isolated Shadow/Canary Sleeves
- **Anti-churn lock (`config.py::is_live_locked`, `engine.py`):** Automatically locked on `feed == "live"` (`MSA_LIVE_CONFIG_LOCK`). Any manual call to `/api/profile*` or `/api/hypotheses/{hid}` leaves live `base_profile`, `profile`, `broker`, `hypotheses`, and `config_hash` untouched and routes the candidate parameters into an isolated `ManagedShadowSleeve` (`shadow_manual_<hash8>`, capped at 4 active manual sleeves) inside `ParallelLedgerSuite`.
- **Ablation twins & intervention telemetry:** Lockstep counterfactual books (`full_v32`, `tbill_cash`, `passive_roll`, `no_fear_twin`, `no_trim_twin`, `fractional_shadow`, `profile_active`, `profile_patient`, `whole_contract_realistic`) plus manual `operator_flatten` separation (`intervention_rate`, `operator_net_pnl`, `system_net_pnl`).

### 10.2 MSA-Sentinel Closed-Loop Research-to-Canary Pipeline (`sentinel/`)
Sentinel runs as an isolated crash-only supervisor (`data/sentinel.sqlite3`, all tables append-only with triple PIT timestamps and `BEFORE UPDATE`/`DELETE` abort triggers):
1. **Read-Only Observation & Stitching (`readonly.py`, `observer.py`, `referencer.py`, `stitcher.py`):** `GET`-only HTTP + `mode=ro` SQLite. Stitches real archived `market_bars`, repairing unadjusted roll seams and recording `StitchStats`.
2. **Pre-Registered Lab & Walk-Forward Gating (`conceptualiser.py`, `challenger.py`, `reviewer.py`):** Locks immutable `spec_hash` into `trials_registry` (tracking global trial expenditure $M$); evaluates up to 4 concurrent challengers offline on stitched bars (2 bps turnover + 1.5 bps roll cost) through maturity -> primary paired PSR ($\ge 0.95$) -> Benjamini–Hochberg FDR ($q \le 0.10$) -> purged 4-fold Walk-Forward PSR/DSR ($\text{DSR} \ge 0.95$, $\ge 3/4$ folds, anti-outlier balance $\le 85\%$) -> risk-envelope check.
3. **Narrow-Surface Canary Applier & Auto-Rollback (`applier.py`):** Exclusively allowlisted to `POST /api/canary/{apply,rollback,promote}` with `X-API-Key`.
   - **Hard risk ceilings:** `canary_risk_scale <= 0.50` (default `0.25`), `max_size_mult <= 1.50`, `max_risk_mult <= 1.50`, `max_margin_frac <= 0.50`, `max_canary_dd <= 5%` (default `3%`), `max_marginal_dd <= 2%` (default `1.5%`).
   - **Change budget:** Single active canary at a time, $\le 2$ promotions/month, 7-day cooldown, configurable veto window (`24h` default).
   - **Eight deterministic auto-rollback triggers:** `max_canary_dd`, `max_marginal_dd`, `underperformance_vs_champion` (`-1.5%`), `sharpe_deficit` (`> 0.75` after `>= 20` marks), `breaker_escalation`, `cusum_negative_drift`, `data_fault`, and `max_duration_expired` (`30d`). One-command rollback (`make sentinel-rollback` / `POST /api/canary/rollback`) cleanly retires the canary sleeve or reverts a promoted live snapshot back to its exact prior `config_hash`. Sentinel can **never** unlock a `LOCKED` breaker, change equity, or submit direct orders.

---

## 11. Empirical Validation Results (Verified Code Runs — Dec 2026)

All numbers below were produced directly by the current codebase on real recorded bars and causal stitched historical archives (synthetic test feed carries zero artificial drift).

### 11.1 Real Recorded Globex Intraday Bars (`data/sentinel.sqlite3`)
Sample: `33,332` real recorded Globex bars across 8 roots (`38` trading days, `8` unadjusted contract rolls repaired by `sentinel/stitcher.py`, `2 bps` turnover + `1.5 bps` roll cost):

| Configuration | `ANXIETY` Mult | Excess Return | Ann. Sharpe | Max DD | Decisions |
| :--- | :---: | :---: | :---: | :---: | :---: |
| Pre-rebalance (`band=0.15`, `entry=0.00`) | `0.65` | `+0.480%` | `+2.83` | `-0.280%` | `380` |
| Rebalanced (`band=0.25`, `entry=0.06`) | `0.65` | `+0.556%` | `+3.28` | `-0.264%` | `267` |
| **Rebalanced Default (`balanced`)** | **`0.90`** | **`+0.605%`** | **`+3.44`** | **`-0.268%`** | **`241` (-37%)** |
| Rebalanced (`band=0.25`, `entry=0.06`) | `1.00` | `+0.635%` | `+3.54` | `-0.269%` | `238` |

*(38 trading days is strictly below the 60-day maturity bar; Sentinel `gate` currently promotes `0` hypotheses against `trials_M = 245`.)*

### 11.2 Five-Year Stitched CME / CFD Backtests (`2021-10-22` $\rightarrow$ `2026-12-09`)
Dataset: `cnbc_continuous_roll_adjusted+listed_curve+cftc_pit+cboe_iv` (`252` warmup days + **`1,038` OOS sessions**; `4,384` PIT COT rows; `4,331` Cboe OVX/GVZ days; T-bill hurdle `+19.13%`). **Free-data carry disclosure:** Only `10.3%` of single-run `1,038` OOS bars (`10.2%` across the `1,033`-bar 5-fold pooled CV window) have distinct listed `F2`/`F3` contracts (`89.7%–89.8%` have `F2 = F3 = F1` $\Rightarrow$ `H5` inactive).

**Pre-follow-up baseline table `[SUPERSEDED by post-follow-up defaults below]`:**

| Strategy Run (Rebalanced `balanced`, `anx=0.90`) | Equity / Mode | Total Ret | vs T-Bills | Fear Ablation | Excess Sharpe (PSR) | Max DD | Fills / Fees | OOS Gate |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| Pre-fix (`asym band`, no edge gate) | `USD 10k` Frac (`cme`) | `+15.29%` | `-3.84%` | `+0.72%` | `-0.499` (`0.155`) | `-1.05%` | `2,074` / `$219.6` | **BLOCKED** |
| **Post-fix (sym band + edge gate)** | **`USD 10k` Frac (`cme`)** | **`+17.09%`** | **`-2.04%`** | **`+2.52%`** | **`-0.262` (`0.297`)** | **`-1.00%`** | **`1,480` (-29%) / `$158.7`** | **BLOCKED** |
| **Post-fix (sym band + edge gate)** | **`USD 10k` Frac (`cfd`)** | **`+18.99%`** | **`-0.14%`** | **`+4.42%`** | **`-0.021` (`0.483`)** | **`-0.88%`** | **`378` (-82%) / `$42.5`** | **BLOCKED** |
| Old `balanced` (`0.15 / 3.0 / anx=0.65`) | `USD 250k` Whole (`cme`) | `+20.33%` | `+1.20%` | `+4.36%` | `+0.33` (`0.75`) | `-0.48%` | `193` / `$192.8` | `H6-only PASS` |
| **Post-fix Rebalanced `balanced`** | **`USD 250k` Whole (`cme`)** | **`+20.58%`** | **`+1.45%`** | **`+4.61%`** | **`+0.475` (`0.835`)** | **`-0.36%`** | **`131` / `$122.4`** | **`H6-only PASS` (`H5` inactive)** |

**Post-follow-up live defaults (2026-12-14; `kappa=0.50`, `min_trade_notional=$300`, fixed `concentration_cap` budget — §13.2).** Same OOS window and dataset; re-run on `113346c` + follow-up code via `backtest.runner.run_stitched_backtest`:

| Strategy Run (`balanced`, `anx=0.90`, `kappa=0.50`) | Equity / Mode | Total Ret | vs T-Bills | Fear Ablation | Excess Sharpe (PSR) | Max DD / CVaR95 | Vol / Gross Util | Fills / Fees | Backtest Gate Label |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `$100` min notional (prior default) | `USD 10k` Frac (`cme`) | `+15.27%` | `-3.86%` | `-1.06%` | `-0.434` (`0.189`) | `-1.39%` / `0.268%` | `18.0%` / `4.6%` | `1,703` / `$181.1` | **BLOCKED** |
| **`$300` min notional (live default)** | **`USD 10k` Frac (`cme`)** | **`+20.26%`** | **`+1.13%`** | **`+3.72%`** | **`+0.148` (`0.618`)** | **`-0.91%` / `0.252%`** | **`16.3%` / `4.0%`** | **`632` (-63%) / `$69.1`** | `H6-only PASS` (`H5` inactive) |
| `$100` min notional (prior default) | `USD 10k` Frac (`cfd`) | `+17.58%` | `-1.55%` | `+1.25%` | `-0.244` (`0.311`) | `-1.08%` / `0.181%` | `12.7%` / `1.4%` | `599` / `$64.6` | **BLOCKED** |
| **`$300` min notional (live default)** | **`USD 10k` Frac (`cfd`)** | **`+19.22%`** | **`+0.09%`** | **`+2.68%`** | **`+0.021` (`0.517`)** | **`-0.93%` / `0.170%`** | **`11.4%` / `1.2%`** | **`270` (-55%) / `$28.8`** | `H6-only PASS` (`H5` inactive) |
| **Live default, 8 roots** | **`USD 250k` Whole (`cme`)** | **`+21.53%`** | **`+2.40%`** | **`+1.12%`** | **`+0.595` (`0.886`)** | **`-0.50%` / `0.116%`** | **`8.2%` / `0.8%`** | **`261` / `$257.0`** | `H6-only PASS` (`H5` inactive) |
| **Concentrated pilot `CL/GC/HG`** | **`USD 250k` Whole (`cme`)** | **`+19.44%`** | **`+0.31%`** | **`+1.75%`** | **`+0.057` (`0.546`)** | **`-0.86%` / `0.175%`** | **`12.3%` / `1.7%`** | **`528` / `$473.4`** | `H6-only PASS` (`H5` inactive) |

*A `H6-only PASS` label is the backtest's component verdict only. Live promotion stays `BLOCKED`: `data/oos_gate.json` was not regenerated in this follow-up (it still records the `BLOCKED` `H5+H6` verdict from §11.3), and both external P0 gates in §13 remain open. The Vol/Gross utilisation columns are realised annualised vol / average gross notional as a share of the `10%` vol target and the leverage cap.*

### 11.3 PIT Historical News Archive & `H3` OOS Evaluation (`data/stitched_backtest_5y_h3_*.json`)
Replaying **`6,351` strictly PIT-gated headlines** (`data/historical_cache/news_archive.sqlite3`, `2021-10-22` $\rightarrow$ `2026-12-11`) causally over the `1,038` OOS sessions (`USD 10k` fractional):

| Mode | Portfolio Ret (vs T-Bills) | Portfolio ExSh (PSR) | `H5+H6` ExSh / Ret (`Trades`) | **`H3` ExSh / Ret (`Trades`)** | Fear / Trim Ablation | `data/oos_gate.json` Verdict |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`cme` Fractional** | `+16.72%` (`-2.41%`) | `-0.385` (`0.216`) | `-0.746` / `-3.92%` (`1,318`) | **`+0.197` / `+0.28%` (`58`, PASS)** | `+0.89%` / `+0.60%` | **BLOCKED** (`H5+H6` + portfolio fail) |
| **`cfd` Fractional** *(current `oos_gate.json`)* | `+19.54%` (`+0.41%`) | `+0.092` (`0.574`) | `-0.116` / `-0.34%` (`345`) | **`+0.195` / `+0.28%` (`58`, PASS)** | `+3.71%` / `+3.42%` | **BLOCKED** (`H5+H6` fail) |

### 11.4 Purged 5-Fold Walk-Forward CV, Signal-Arm Isolation & LOMO Validation Suite
Executed via `make backtest-signal-suite` (`n_folds=5`, `purge=5d`, `1,033` total OOS days, frozen 13-check criteria digest `e076afafdc9f...`):

| Tier / Arm | Full ExSh (PSR) | Full vs T-Bills | Full Max DD | 5-Fold Pooled ExSh (`PSR`) | Mean Fold ExSh (`Pos Folds`) | Worst Fold DD | Fills |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`USD 250k` Whole (`cme`) — `H5-only`** | `+0.160` (`0.627`) | `+0.37%` | `-0.31%` | `+0.207` (`0.666`) | `+0.092` (`1/5`) | `-0.32%` | `11` |
| **`USD 250k` Whole (`cme`) — `H6-only`** | `-0.200` (`0.342`) | `-0.91%` | `-0.62%` | `-0.189` (`0.351`) | `-0.114` (`2/5`) | `-0.61%` | `266` |
| **`USD 250k` Whole (`cme`) — `H5+H6`** | **`+0.632` (`0.903`)** | **`+1.89%`** | **`-0.36%`** | **`+0.415` (`0.801`)** | **`+0.453` (`3/5`)** | **`-0.27%`** | **`127`** |
| `USD 10k` Frac (`cme`) — `H5-only` | `+0.020` (`0.517`) | `+0.08%` | `-2.57%` | `-0.093` (`0.425`) | `-0.041` (`0/5`) | `-2.70%` | `184` |
| `USD 10k` Frac (`cme`) — `H6-only` | `-0.665` (`0.088`) | `-6.38%` | `-2.96%` | `-0.365` (`0.230`) | `-0.398` (`2/5`) | `-1.94%` | `2,036` |
| `USD 10k` Frac (`cme`) — `H5+H6` | `-0.214` (`0.332`) | `-1.65%` | `-0.88%` | `-0.023` (`0.481`) | `+0.035` (`3/5`) | `-0.87%` | `1,509` |

**Re-run on audited code (`d52023b` with full 2006+ COT pagination, `remap_samples()`, roll-cost reconciliation & `M>=20` floor, 2026-12-16):**
- **5y free cache (`10.2%` carry, [data/signal_lomo_validation_250k_cme.json](data/signal_lomo_validation_250k_cme.json), `4e450b8`):** `USD 250k` whole-lot CME full run `Ret=+22.31%` (`vsTB=+3.18%`, `ExSh=+0.98`, `PSR=0.98`, `167` fills); 5-fold Signal/LOMO `H5-only +0.666` (`PSR 0.932`), `H6-only -0.056`, `H5+H6 +0.398` (`PSR 0.791`, `3/5` pos folds, `4/8` active roots, `HG 99.7%` concentration, LOMO `-HG = -0.318`) — **FAIL** (`7/13` checks fail).
- **18y Barchart licensed curve (`99.7%` OOS carry, `44,936` COT PIT rows, [data/signal_lomo_validation_licensed_250k_cme.json](data/signal_lomo_validation_licensed_250k_cme.json), `d52023b`):** `USD 250k` whole-lot CME (`2009-02-20 -> 2026-12-14`, `4,486d`) full run `Ret=+96.88%` (`vsTB=-16.20%`, `ExSh=-0.42`, `PSR=0.04`, `MaxDD=-1.11%`, `VolUtil=10.6%`, `2,099` fills, `H3 21t +0.12sr`); 5-fold Signal/LOMO `H5-only -1.052` (`PSR 0.005`, `0/5` pos folds), `H6-only +0.050` (`PSR 0.562`, `DSR 0.041@M=20`, `3/5` pos folds, `Top1=HG 39.8%`), `H5+H6 -0.317` (`Cal -0.196`, `PSR 0.204`, `DSR 0.003@M=20`, `2/5` pos folds, `6/8` active roots, `CL 60.7%` concentration fail, LOMO `-CL = -0.390`, `-HG = -0.408`, `-ZC = +0.175`) — **FAIL** (`7/13` checks fail, including `H5+H6` failing synergy vs `H6-only`).

**Leave-One-Market-Out (LOMO) & 13-Check Gate Blockers:**
- On the 5y free-data `USD 250k` run (`4/8` active roots: `CL`, `GC`, `HG`, `ZC`), dropping `HG` (`99.7%` of positive PnL) collapses pooled ExSh `+0.398 -> -0.318` (fails `>= +0.25`).
- On the 18y licensed-curve `USD 250k` run (`6/8` active roots: `CL`, `GC`, `NG`, `SI`, `HG`, `ZC`), `H6-only` is marginally positive (`+0.050`, `3/5` pos folds) once pre-2016 COT truncation is fixed, while `H5` carry drags combined `H5+H6` down to `-0.317` (`LOMO -CL = -0.390`, `-HG = -0.408`; only dropping `ZC` reaches `+0.175`), and `CL` accounts for `60.7%` of positive PnL (`> 55%` ceiling).

### 11.4a Same-Close vs Next-Open Fill Sensitivity (`--next-open`, 2026-12-15)
All fills in `§11.2`/`§11.4` above assume execution at the signal settlement bar's close (`--next-open` off). Running with `--next-open` (charging the `close -> next_day.open` overnight gap symmetrically on both the live book and ablation twins):

| Run / Dataset | Same-Close Ret (`vsTB`) | Next-Open Ret (`vsTB`) | Same-Close ExSh (`PSR`) | Next-Open ExSh (`PSR`) | Delta (`ExSh` / `Ret`) | Other Shift |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| **`USD 250k` Whole (`cme`, 5y free)** | `+22.31%` (`+3.18%`) | `+21.93%` (`+2.80%`) | `+0.98` (`0.98`) | `+0.84` (`0.96`) | `-0.14` / `-0.38pp` | `MaxDD -0.34% -> -0.31%` |
| **`USD 250k` 5-Fold `H5+H6` (`§11.4`, 5y free)** | — | — | `+0.398` (`0.791`) | `+0.306` (`0.733`) | `-0.092` | `LOMO -HG -0.318 -> -0.451` |
| **`USD 10k` Frac (`cme`, 5y free)** | `+21.59%` (`+2.46%`) | `+21.90%` (`+2.77%`) | `+0.33` (`0.75`) | `+0.37` (`0.77`) | `+0.04` / `+0.31pp` | `H3 37t +0.22sr -> +0.05sr` |
| **`USD 10k` Frac (`cfd`, 0% T-bill cash, 5y)** | `+1.97%` (`-17.16%`) | `+2.11%` (`-17.02%`) | `-3.50` (`0.00`) | `-3.45` (`0.00`) | `+0.05` / `+0.14pp` | `H3 30t +0.08sr -> -0.06sr` |
| **`USD 10k` Frac (`cme`, 18y Barchart)** | `+87.19%` (`-25.89%`) | `+87.31%` (`-25.77%`) | `-0.41` (`0.04`) | `-0.41` (`0.04`) | `0.00` / `+0.12pp` | `MaxDD -2.48% -> -2.89%` |

*(Note: Under current code, `margin_model="cfd"` accrues `0%` T-bill interest on idle cash, matching regulated retail CFD accounts, while `vsTB` benchmarks against the `+19.13%` T-bill cash hurdle.)*

### 11.5 `ANXIETY` Decoupling Ablation (`1.00` vs `0.90`, Research-Only)
Holding `M_regime(ANXIETY) = 1.00` (leaving `M_fear` alone) **degraded 5-fold CV Mean Excess Sharpe across every tier** (`USD 250k`: `+0.422 -> +0.322`; `USD 10k` CME: `+0.047 -> -0.055`; `USD 10k` CFD: `-0.477 -> -0.606`), worsened worst-fold DD, and increased fills. **Live default remains `ANXIETY = 0.90`.**

### 11.6 Stress Suite: `2x` Roll Costs & April-2020 Negative-Price Gap Drill
- **Doubled (`2x`) roll costs:** `USD 250k` whole-lot shifts `-0.005` Excess Sharpe (`-$41.02` over `13` rolls, DD unchanged at `-0.36%`); `USD 10k` fractional shifts `-0.039` Sharpe (`-$29.94` over `107` rolls).
- **Active-long CL 2020 gap drill (`7 MCL @ $18.27`, stop `$11.07`, gaps open at `-$37.63`, followed by `-$14.20`, `-$2.50`, `+$10.01`):** Broker disaster stop fills immediately at `-$37.64` (exact point P&L `-$39,142.95`), `CircuitBreaker` transitions directly `normal -> locked` (`-15.65%` HWM DD), target contracts remain strictly `0/3` across all negative sessions and stay flat (`breaker_halted`) on recovery, with zero `NaN`/`Inf` values.

### 11.7 Independent Reproduction & Real-HTTP IBKR Wire Audit (`data/independent_audit_report.json`)
`scripts/independent_audit.py` independently verified from raw code & data:
- Full A/B reproduction of symmetric rebalance band + edge-cost gate (`USD 10k` CME `-28.6%` fills / `+180 bps`; `USD 10k` CFD `-81.8%` fills / `+370 bps`) and field-by-field alignment between `BacktestConfig` and `Settings.from_env()` for IBKR (`ibkr_aligned = True` across all 8 risk/execution parameters).
- **Real-HTTP IBKR Client Portal Wire Audit (`9/9` passed):** (1) auth + `6509` real-time vs delayed gate, (2) bracket entry conid + reply confirm, (3) clean reconciliation with working broker stop, (4) parity shadow price independence from broker fill, (5) standalone `reduceOnly` exit leaving zero dangling stops, (6) drop-copy mismatch automatically halting engine, (7) crash `SUBMITTING -> UNKNOWN` freeze + duplicate block + reconnect recovery, (8) kill-switch flatten (`0.55 ms` local HTTP) + restart-persistent `LOCKED` breaker + verified SHA-256 audit chain, (9) burn-in frozen criteria + delayed-data rejection.
- **Honest live gateway probe:** `live_ibkr_paper_ready: false` (no local TWS/IB Gateway/Client Portal running on ports `7497`/`4002`/`5000` yet).

---

## 12. Institutional Pre-Production Control Plane & Operational Runbook

All eight institutional controls are implemented in code and governed by the operational procedures below. **Real money MUST NOT be routed** until licensed CME data + exchange calendars, 10-year `F1/F2/F3` signal validation, and the 20-session IBKR Paper burn-in all pass.

### 12.1 Eight Pre-Production Control Pillars

| Pillar | Code Anchor | Enforcement & Default Bounds |
| :--- | :--- | :--- |
| **1. End-to-End OMS Order Path** | `broker/order_router.py`, `broker/execution_adapter.py` | Routes live rebalances, tacticals, rolls, and kills through `Engine -> OrderRouter -> ExecutionAdapter`. Persists `oms_orders` in SQLite; SHA-256 `client_order_id` blocks duplicates across restarts; crash-stranded `SUBMITTING` orders transition to `UNKNOWN` and freeze new orders until `POST /api/broker/reconnect` resolves state. |
| **2. Independent Reconciliation** | `OrderRouter.reconcile_now()`, `/api/reconcile` | Runs every `60s` (`MSA_RECONCILE_INTERVAL_S`) and post-reconnect. Checks positions (`<= 1e-4`), mandatory broker-resident protective stops, open orders (`orphan`/`missing == []`), fills & drop-copy (`mismatches == []`), cash (`max($25, 5 bps)`), equity (`max($50, 10 bps)`), margin (`max($100, 1%)`), and fees (`max($5, 1%)`). Any breach auto-halts (`CircuitBreaker = HALTED`). |
| **3. Kill-Switch & Market Sanity** | `Engine.kill()`, `core/ops_resilience.py` | Locks `CircuitBreaker = LOCKED` *before* network I/O; cancels working orders + market-flattens with bounded retries and `KillSwitchLatencyReport`. Guards against crossed bid/ask, inverted OHLC, `> 25%` fat-finger jumps, stale bars (`> 15m`), and runaway order rate (`MSA_MAX_ORDERS_PER_MIN=20` -> local reject + `HALTED`). |
| **4. Drop-Copy & Immutable Audit** | `store.py`, `/api/drop-copy`, `/api/audit/verify` | Write-once `drop_copy_fills` and SHA-256 hash-chained `audit_log` (`prev_hash -> entry_hash`) protected by SQLite `BEFORE UPDATE`/`DELETE` `ABORT` triggers. Verify daily via `GET /api/audit/verify`. |
| **5. Shadow-to-Live Parity** | `broker/parity.py`, `GET /api/parity` | Tracks intended vs simulated vs broker-observed qty, price, slippage bps, fees, and ack latency per `client_order_id` with structured divergence tags (`qty_divergence`, `slippage_divergence`, `fee_divergence`, `partial_fill`, `broker_rejected`, `uncertain_disconnect`). |
| **6. Operational Resilience** | `core/ops_resilience.py`, `api/app.py`, `alerts.py` | Clock skew hard halt (`MSA_MAX_CLOCK_SKEW_MS=2000`; host NTP warn `> 250 ms`), FastAPI sliding-window rate limit (`120 req/60s` -> HTTP `429`), startup security audit (`0.0.0.0`/short-token CRITICAL flags), online hot SQLite backups (`POST /api/ops/backup` with `PRAGMA integrity_check`), APNs/Telegram/webhook SEV-1/2 dispatch. |
| **7. Staged Capital Limits** | `core/staged_pilot.py`, `GET /api/pilot` | Hard-enforced in `Engine` whenever `execution_adapter.is_live`: Stage 0 & Stage 1 (`CL`/`GC`, `1` lot/root, `2` total lots, `$25k` non-scalable, `1.0x` lev, `1.0%` daily stop, `4.0%` HWM lock, `15%`/`30%` name/sector cap) are strictly **`INFRASTRUCTURE_ONLY`** (validating routing/recon/kill-switch, NOT alpha or `MHG` diversification). Requesting Stage 2 (`$100k`, `CL/GC/SI/HG`, `6` lots) or Stage 3 (all 8 roots) without a signed `StageReviewApproval` JSON (`data/stage_approval.json`) auto-clamps to Stage 1. |
| **8. 20-Session IBKR Paper Burn-In** | `core/burnin.py`, `/api/burnin/*`, `scripts/ibkr_burnin_preflight.py`, Web/iOS Burn-In panels | Freezes & SHA-256 hashes acceptance criteria before Session 1; requires paid CME non-pro Level 1 real-time data (`marketDataType == 1` / field `6509` live; delayed data fails pre-market gate); outputs canonical SHA-256 / HMAC-signed final report into `audit_log`. |

### 12.2 20-Session IBKR Paper Burn-In Frozen Thresholds (`core/burnin.py`)

| Criterion | Frozen Acceptance Threshold | Breach Consequence |
| :--- | :--- | :--- |
| Sessions Completed | `20` passed (`>= 18` passed + `<= 2` excused) | Extend or re-run |
| Reconciliation Hard Breaches | `0` per session across all 20 sessions | Hard breach -> halt + RCA; session invalid |
| Slippage Divergence | Adverse slippage `<= 1.5x` modelled (floored at `1.0` tick) | Log + RCA; `3` consecutive = hard breach + halt |
| Weekly Kill-Switch Drill (every 5 sessions) | Cancel-to-flatten `< 2,000 ms` + verified flat | Hard breach -> halt + fix + re-run drill |
| Ack Latency p95 / Fill-Qty Divergence | `< 500 ms` (soft warn) / `0` qty divergence (hard) | Hard breach -> halt |
| Drop-Copy Audit Chain & Crash Recovery | `100%` SHA-256 chain valid; `0` restart order losses | Hard breach -> halt |
| Max Halts per Burn-In Run | `< 3` halts (`3` halts = **burn-in FAIL**) | Must restart from Session 1 with new `run_id` |

### 12.3 Operations, Security, Recovery & Emergency Flatten Procedures
- **Clock sync:** Run `chronyd` (`chronyc tracking` offset `< 50 ms`, `>= 3` stratum 1/2 peers) or macOS `sntp time.apple.com`; never step clock backwards while running.
- **Credential hygiene:** Provision `0600` `MSA_API_TOKEN_FILE` (`>= 24` chars, rotated every 90d), bind `127.0.0.1` or private VPN/TLS, restrict broker keys to order routing + read-only (no withdrawals), separate `DU*`/`DF*` paper keys from `U*` live keys, and confirm `security_findings == []` at `GET /api/pilot`.
- **Backup & crash recovery:** Hourly hot backups via `POST /api/ops/backup?dest=...` (`integrity_ok: true`) + daily encrypted off-host archive (7-year retention for `audit_log` and `drop_copy_fills`). On crash restart, verify `GET /api/audit/verify`, execute `POST /api/broker/reconnect` to resolve `UNKNOWN` orders and reconcile, and inspect `GET /api/reconcile` and `GET /api/pilot` before resuming.
- **On-call SLAs:** **SEV-1** (recon mismatch, `UNKNOWN` order, `LOCKED` breaker, kill-switch failure, margin call): ack `5m`, flat & verified `15m`. **SEV-2** (clock skew `> 2s`, feed stale `> 15m`, runaway limiter): ack `15m`, mitigate `60m`. **SEV-3** (single sanity block, non-blocking parity drift): ack `4h`.
- **Emergency Shutdown Tiers:**
  - **Tier 1 (API Kill Switch):** `POST /api/engine/kill` (locks breaker first, cancels all working orders, market-flattens, logs `last_kill_report`), then verify via `POST /api/reconcile`.
  - **Tier 2 (Host Stop):** `systemctl stop macrosentiment-engine macrosentiment-sentinel` (or `docker compose stop`), then immediately verify Tier 3.
  - **Tier 3 (Out-of-Band Direct Broker Flatten):** IBKR TWS/Portal **Cancel All Orders** -> **Close All Positions** (or IBKR Trade Desk emergency phone); Tradovate **Exit at Mkt & Cxl** + **Daily Account Lockout**; Rithmic R|Trader Pro **Cancel All** + **Flatten All** + FCM Risk Desk **Liquidation Only**.
- **Data Licensing & Quarterly Calendar Verification:** Replace public CNBC/Cboe feeds with licensed CME Market Data (`IBKR CME Bundle`, `Rithmic`, or Databento `GLBX.MDP3`) and cross-check `held_contract()` / `roll_date()` against official CME Group Product Calendar FND/LTD tables quarterly (explicitly verifying Good Friday/Juneteenth shifts and micro vs full expiry differences such as cash-settled `MCL` vs physically delivered `CL`).

---

## 13. Open Limitations & Remediation Roadmap

| Priority | Item | Current Reality / Remaining Gate |
| :---: | :--- | :--- |
| **P0 (OPEN)** | **Clear 13-check Signal/LOMO Suite on Licensed 10y+ `F1/F2/F3` Archive** | Barchart Premier 18y archive (`data/licensed_curve`, `97.7%` strict carry across all 8 roots) was ingested and audited (`READY=True`), unlocking `H5` carry on `99.7%` of OOS bars (`6/8` active roots), **but the 13-check Signal/LOMO suite still FAILS** (`pooled ExSh -0.317 < +0.50`, `Cal -0.196`, `PSR 0.204 < 0.95`, `DSR 0.003 @ M=20`, `CL 60.7%`, LOMO `-CL = -0.390` / `-HG = -0.408`). Live capital remains **BLOCKED** (signed `hmac_sha256` gate on `d52023b`). |
| **P0 (OPEN)** | **Execute 20-session IBKR Paper Shadow Burn-In** | All code, 9/9 wire tests, preflight CLI (`make burnin-preflight`), and Web/iOS burn-in UI are ready, but live IBKR Gateway/TWS has not yet been connected (`live_ibkr_paper_ready: false`, `0/20` sessions). Requires paid CME non-pro Level 1 data, `20` sessions, `0` hard breaches, weekly `< 2s` kill drills, and signed report in `audit_log`. |
| **P1 (OPEN)** | **Resolve `USD 250k` whole-lot breadth vs equity tier** | At `USD 250k` (`sigma_target=0.10`, `book_risk_frac=0.006`), `2/8` roots (`ZS`, `ZW`) still floor to `0` whole lots even on 18y licensed carry (`10.6%` vol util on 18y / `6.5%`–`8.2%` on 5y vs `10%` target). Do **not** raise `sigma_target` or lift `ANXIETY` to mask underutilisation; resolve via higher pilot equity (`core/capital_tier.py`) or signal refinement. |
| **P2 (DONE)** | **Pre-event existing-position trim (`core/pit.py`, `futures_paper.py`, `engine.py`)** | Implemented scheduled Tier-A calendar (EIA Petroleum/NatGas, USDA WASDE, OPEC+ Ministerial, FOMC, NFP — **NFP is Tier A only for `GC`/`SI`; Tier B, sizing-only, for other roots**) + reduce-only `apply_pre_event_trim` cutting existing exposure into the 2% gap / grain limit-lock cap; required before live capital (`MSA_PRE_EVENT_TRIM=1`). |
| **P2 (OPEN)** | **Validate Conflict Channel & Calibrate CFD Quotes** | `conflict_channel.py` weights (`0.15` / cap `0.15`) are unvalidated OOS; CFD spreads/financing remain uncalibrated against 20 sessions of live dealer quotes (only needed if CFD fallback is ever pursued). |

### 13.1 Nine-Point Institutional Audit & Empirical Calibration (2026-12-14)
*(Baseline recorded at commit `113346c`. Figures below are the pre-follow-up measurements; where §13.2 changed a default or re-measured a number, §13.2 and the §11.2 post-follow-up table supersede them.)*
1. **Daily Utilisation & Gate-Block Logging:** `Engine` now publishes `realised_vol_ann / target_vol_ann`, `gross_notional / cap`, `underutilized` (`< 20%`), and per-gate `entry_gate_blocks` on every daily settlement (`utilisation_report` + `audit_log` + `StateSnapshot.portfolio`). On free 5y OOS data, utilisation is `5.7%` vol / `0.4%` gross cap on `$250k` whole-lot (blocked `7,712` times by `lot_rounding` because absent H5 carry halves `|D|`), and `11.1%–15.8%` vol on `$10k` fractional. Accidental `MSA_SIGMA_TARGET=0.90` / `3x` Makefile backtest target removed.
2. **Honest Carry Claim & Concentrated Pilot:** `OOSGateReport` and `BacktestResult` now carry `h5_carry_active`, `h5_carry_active_pct`, and `effective_direction_label` (`H6-only` whenever `< 80%` carry coverage). Added `PILOT_CONCENTRATED_ROOTS = ("CL", "GC", "HG")` (`MSA_PILOT_CONCENTRATED=1`, `make run-pilot`, `backtest --pilot-roots`).
3. **Small-Size Fractional Churn & `active` Guard:** Routine daily fractional same-side partial resizes now respect `min_trade_notional` (exits, overlay trims, pre-event trims, and breaker cuts remain exempt). On `$10k` CME fractional, lifting `min_trade_notional` to `$300` cut fills `1,765 -> 507` (`-71%`), fees `$187.10 -> $56.40`, and improved 5y return by `+558 bps` (`-5.52% -> +0.06%` vs T-bills, Excess Sharpe `-0.72 -> +0.02`). `active` profile is locked in `RESEARCH_ONLY_PROFILES` and blocked from live capital in `check_live_trading_allowed`.
4. **`ANXIETY` Locked at `0.90`:** `REGIME_MULTIPLIER[Regime.ANXIETY] == Settings.anxiety_mult == 0.90`.
5. **Small Trims Proven via Profile-Parity Twin & Controlled A/B (`--ablate-trims`):** Fixed `no_trim_twin` / `no_fear_twin` to inherit active `StrategyProfile` mechanics. Controlled A/B of small `8% / 25%` trims vs trims-OFF yielded `dRet = +0.000%` (`$250k` whole-lot) and `dRet = -0.060%` / `dExSh = -0.015` (`$10k` CFD) — trims remain small (`8% / 25%`) and are not inflated without positive OOS proof.
6. **`H3` & `H2b` Disabled Live; `H1` Capped:** `H3` is auto-disabled on live boot unless its OOS gate clears `>= 10` trades and positive excess Sharpe (`strategies/balanced_v32.yaml` & `patient_v32.yaml` set `H3: false`); `H2b` stays `research_only`; `H1` stays bounded by `10%` tactical reserve and `1.5%` (`0.75%` panic) open-risk cap.
7. **`M_fear` OOS Calibration with CVaR Tail-Risk Criterion (`--calibrate-fear`):** Added `cvar_tail_risk` gate in `sentinel/reviewer.py` (fear-layer mutations cannot promote if 95% CVaR worsens) and purged 5-fold walk-forward OOS calibrator `calibrate_fear_layer_oos`. On `$250k` CME 5y OOS (`no_fear` CVaR95 `0.1710%`): `kappa=0.50` achieves the lowest tail loss (`CVaR95 0.0708%`, `-58.6%` reduction, full ExSh `+0.607`), `kappa=0.35` minimizes composite tail+Sharpe loss (`CVaR95 0.0736%`, `-57.0%`, WF pooled ExSh `+0.591`, median `+1.098`), while `kappa=0.25` lifts WF pooled ExSh to `+0.708` at `+12.6%` higher tail loss (`0.0797%`). `floor` is invariant across `[0.25, 0.50]`.
8. **Pre-Event Existing-Position Trim:** Active on EIA, WASDE, OPEC+, FOMC, and NFP (Tier A for `GC`/`SI` only) releases (reduces `$250k` CME 95% CVaR from `0.078% -> 0.071%`, `-9%` tail loss, and enforces grain limit-lock / 2% gap safety; mandatory for live execution).
9. **Parameter Single Source of Truth:** Removed the silent `if prof != STRATEGY_PROFILES["balanced"]` skip in `engine.py` (which had bypassed `8%/25%` trims and `2.5R` tactical targets at runtime under `balanced`), unified `signals.py` defaults to `STRATEGY_PROFILES["balanced"]`, aligned `Settings.starting_equity = PILOT_STARTING_EQUITY = 250_000.0`, and synced `README.md` with `STRATEGY_PROFILES`.

### 13.2 Follow-Up Remediation, Governance Hardening & Licensed-Curve Audit (2026-12-14 $\rightarrow$ 2026-12-15)
1. **Concentration Budget & Post-Follow-Up Defaults (`kappa=0.50`, `$300` notional):** Fixed `book_risk_budget_roots` in `core/risk.py::concentration_cap` (`max(n_active, 5)` instead of `max(n_eff, 1)`), adopted `DEFAULT_MIN_TRADE_NOTIONAL = 300.0` (cutting `$10k` CME fills `1,703 -> 632`, `-3.86% -> +1.13%` vs T-bills), and re-confirmed `kappa = 0.50` on `--calibrate-fear`.
2. **Governance Hardening (`core/oos_gate.py`, `engine.py`):** Closed three live-gate gaps before burn-in: (a) `signal_suite_passed=None` now blocks `approved_for_live` and `check_live_trading_allowed`; (b) `oos_gate.json` requires canonical `integrity_sha256`, `hmac_sha256` on the live path (`require_hmac=True`), `code_commit` + `config_hash` matching on load, and fails closed if `MSA_OOS_GATE_SIGNING_KEY_FILE` is unreadable/empty; (c) `MSA_REQUIRE_OOS_GATE=0` is ignored by `Engine` unless `execution_adapter == "paper"` or IBKR `DU*`/`DF*` paper account.
3. **Barchart & Ingest Hardening (`data/barchart.py`, `scripts/ingest_licensed_curve.py`):** Added HTTPS `*.barchart.com` URL validation, bounded retry/backoff + pagination + per-contract checkpoints + `_ingest_manifest.json`, removed `--api-key` CLI flag, fixed `>=900k` volume parsing, and tightened `audit_csv_dir` to require pairwise-distinct `F1/F2/F3`, per-root carry `>= 80%`, and `>= 10`-year span.
4. **Next-Open Sensitivity & Twin/Calmar Parity:** Added `--next-open` fill sensitivity mode (with symmetric twin gap adjustment in `ShadowSleeveBook` / `runner.py`), aligned `check_min_account` default `book_k_stop=4.0`, and aligned Sentinel `effectiveness()` Calmar to excess CAGR over T-bills.
5. **2026-12-16 P0 Backtest & Governance Audit Remediation (`d52023b`):** (a) Restored `Makefile` default `backend`/`dev`/`live` launch targets to `core8` (`MSA_UNIVERSE` strictly opt-in); (b) removed the `12,000`-row CFTC COT truncation and dynamic `--csv-dir` `10y` cutoff (`8,560 -> 44,936` COT rows back to 2006); (c) threaded `BacktestConfig.prefer_micro` through `_run_window` / trial hashes / `fill_slip_usd`, reconciled per-root roll spread costs (`eng.broker.rolls`), switched regime quantile calibration in backtest windows to `remap_samples()`, and exempted intrabar stops/targets from `--next-open` close-to-next-open gap shifts; (d) enforced `DEFAULT_MIN_TRIALS_FLOOR = 20` across all campaign runners/CLI and registered Option A-2's `$1M` (`prefer_micro=False`: `A2_fin14_C1 +0.733` ExSh, `PSR=0.979`, **`DSR=0.550@M=20` < `0.95`**, commodities `-0.421` / `-0.324`, holdout untouched) and `$250k` fractional tiers in `data/trial_registry.jsonl`; (e) regenerated and HMAC-SHA256-signed `data/oos_gate.json` on clean commit `d52023b` (`config_hash=164fe8873b2beb93`).

---

## 14. Reproducible Verification Commands & API Reference

### 14.1 Verification & Operations CLI
```bash
# 1. Run full backend test suite, static lint, and frontend typecheck
cd backend && uv run pytest -q && uv run ruff check src tests
cd frontend && npm run typecheck

# 2. Run 5-fold purged CV, signal-arm isolation, LOMO suite, ANXIETY/trim ablations, M_fear CVaR calibration & stress suite
make backtest-signal-suite
make backtest-cv
make backtest-ablate-anxiety
make backtest-ablate-trims
make backtest-calibrate-fear
make backtest-stress

# 3. Ingest & audit a licensed 10-year F1/F2/F3 archive (Barchart / Databento / CSI / FirstRate)
python3 scripts/ingest_licensed_curve.py fetch-databento --start 2015-01-01 --output-dir data/licensed_curve
python3 scripts/ingest_licensed_curve.py audit --csv-dir data/licensed_curve
cd backend && MSA_OOS_GATE_SIGNING_KEY_FILE=../data/.oos_gate_signing.key uv run python -m macrosentiment.backtest \
  --csv-dir ../data/licensed_curve --equity 250000 --whole-lots --margin-model cme \
  --folds 5 --purge-days 5 --signal-suite --write-gate

# 4. Run independent reproduction + IBKR wire-level audit & Stage 1 Session-1 preflight
make independent-audit
make burnin-preflight
make burnin-status

# 5. Operate MSA-Sentinel closed-loop research-to-canary pipeline
make sentinel-status
make sentinel-gate          # dry-run Walk-Forward PSR/DSR gates on real stitched bars
make sentinel-rollback      # one-command rollback of active canary or promoted snapshot
```

### 14.2 HTTP & WebSocket API Surface (`backend/src/macrosentiment/api/app.py`)
- **State & Market Reads (`GET`):** `/health`, `/api/health`, `/api/state`, `/api/history`, `/api/ticks`, `/api/fills`, `/api/equity`, `/api/events`, `/api/trades`, `/api/news`, `/api/conflicts`, `/api/conflicts/{slug}`, `/api/outlook/{root}`, `/ws`
- **Governance, Validation & Control Plane (`GET`):** `/api/oos-gate`, `/api/pilot`, `/api/burnin`, `/api/reconcile`, `/api/parity`, `/api/audit`, `/api/audit/verify`, `/api/drop-copy`, `/api/capital-tiers`, `/api/sentinel`, `/api/sleeves`, `/api/canary`, `/api/alerts/status`, `/api/alerts/history`
- **Operator & Burn-In Mutations (`POST`/`DELETE`, `X-API-Key`):** `/api/engine/{start,pause,speed,flatten,kill}`, `/api/breaker/reset`, `/api/commodities/{select,{root}}`, `/api/hypotheses/{hid}`, `/api/profile`, `/api/profile/{reset,preset,weights,weights/reset}`, `/api/sleeves/{sleeve_id}/retire`, `/api/burnin/{start,premarket,close-session,resolve-halt,report}`, `/api/reconcile`, `/api/broker/reconnect`, `/api/drop-copy`, `/api/ops/backup`, `/api/alerts/{devices,test}`
- **Sentinel-Only Gated Canary Surface (`POST`, `X-API-Key`):** `/api/canary/apply`, `/api/canary/rollback`, `/api/canary/promote`
