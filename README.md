# MacroSentiment α — Commodities Edition (v3.2)

> [!CAUTION]
> **LIVE CAPITAL STATUS: BLOCKED — DO NOT FUND LIVE CAPITAL.**
> Two P0 gates remain open: (1) **OOS Signal/LOMO gate fails** on both the 5-year free cache (`10.2%` carry) and the 18-year Barchart licensed curve (`99.7%` carry, pooled ExSh `-0.317 < +0.50`, `Cal -0.196`, `DSR 0.003 @ M=20`, [data/oos_gate.json](data/oos_gate.json) `signature_mode=hmac_sha256`, `approved_for_live: false`), and (2) the **20-session IBKR Paper burn-in has 0 sessions run** (`live_ibkr_paper_ready: false`).

Multi-commodity futures paper-trading & regime research console implementing [STRATEGY.md](STRATEGY.md) (**v3.2.2 — 2026-12-16**).

- **Backend (`backend/`):** Python 3.11 + FastAPI + SQLite WAL deterministic multi-commodity engine streaming all 8 CME/CBOT futures curves, causal `F`/`G` sentiment channels, per-commodity regimes (`θ_c`), futures margin, contract rolls, and 9 parallel comparison/ablation ledgers (plus dynamic canary/manual shadow sleeves) over `/ws`.
- **Frontend (`frontend/`):** React 19 + TypeScript + TradingView Lightweight Charts **Multi-Commodity Seismograph Console**.

> [!WARNING]
> **Paper trading & research framework — live capital is machine-blocked.**
> With `MSA_FEED=live` and `MSA_EXECUTION_ADAPTER=paper` (the CLI defaults), the engine ingests **live real-world CME/CBOT Globex futures curves, Cboe `OVX`/`GVZ` & ETF `25Δ` options skew, CFTC Disaggregated COT (PIT-gated), and 11 news wires (7 commodity/macro + 4 geopolitical)** while simulating all orders, margin, T-bill collateral interest, and calendar-spread rolls inside `FuturesPaperBroker`. An optional IBKR Client Portal execution adapter (`broker/execution_adapter.py`) exists for the gated paper burn-in (`DU*`/`DF*` accounts) and is hard-blocked on live `U*` accounts without an HMAC-signed, commit/config-bound `data/oos_gate.json`; `Tradovate` and `Rithmic` remain transport stubs.

---

## Quick Start

```bash
make install          # uv sync (backend) + npm install (frontend)
make                  # = make run = make live: build frontend & serve LIVE paper pilot at http://127.0.0.1:8000
# or for hot-reload UI development:
make dev              # live backend (:8000) + Vite (:5173)
# or for deterministic offline replay:
make synthetic        # synthetic 8-commodity curve + news generator at http://127.0.0.1:8000
make test && make lint
```

### Strategy profiles (`MSA_STRATEGY_PROFILE`)

```bash
make run              # balanced (default, core8) — rebalanced patient-style bands & wider stops at ×1.0 size
make run-all35        # opt-in 35-market UI/paper preview (isolated SQLite DB; unvalidated extended universe)
make run-pilot        # concentrated whole-lot pilot ($250k CME: CL, GC, HG active; other 5 watch-only)
make run-patient      # smaller positions held longer, higher entry bar, wider stops, slower trims
make run-active       # RESEARCH ONLY (OOS -7.69% vs T-bills, Sharpe -0.50, 3,424 fills — blocked from live)
```

All three use the same live feed and base risk (`MSA_SIGMA_TARGET=0.10`, `MSA_BOOK_RISK_FRAC=0.006`); the profile
scales them and sets every execution knob from one single-source-of-truth table in
`backend/src/macrosentiment/config.py` (`STRATEGY_PROFILES`). Any single knob can be overridden on top of a profile:

| Knob | env override | balanced | active *(research only)* | patient |
|---|---|---|---|---|
| size multiplier (× vol target `MSA_SIGMA_TARGET`) | `MSA_SIZE_MULT` | 1.0 | 1.75 | 0.5 |
| stop-risk multiplier (× `MSA_BOOK_RISK_FRAC` and tactical risk; hard cap) | `MSA_RISK_MULT` | 1.0 | 1.75 | 1.0 |
| rebalance no-trade band | `MSA_REBALANCE_BAND` | 0.25 | 0.06 | 0.35 |
| direction entry threshold \|D\| (open/add only) | `MSA_ENTRY_THRESHOLD` | 0.06 | 0.0 | 0.12 |
| H3 narrative urgency to enter | `MSA_H3_MIN_URGENCY` | 0.65 | 0.50 | 0.75 |
| direction stop (daily ATRs) | `MSA_DIR_K_STOP` | 4.0 | 2.25 | 5.0 |
| tactical horizon × (H1 10d / H3 3d) | `MSA_TACTICAL_HORIZON_MULT` | 1.25 | 0.5 | 2.5 |
| tactical stop × (H1 2.0 / H3 2.5 ATR) | `MSA_TACTICAL_K_STOP_MULT` | 1.20 | 0.8 | 1.5 |
| tactical profit target (R) | `MSA_TACTICAL_TARGET_R` | 2.5 | 1.5 | 3.0 |
| tactical trailing stop (stop-ATRs) | `MSA_TRAIL_ATR_MULT` | 2.0 | 1.0 | 2.75 |
| overlay trim step / cumulative cap | `MSA_TRIM_FRAC` / `MSA_TRIM_MAX_CUM` | 0.08 / 0.25 | 0.15 / 0.40 | 0.05 / 0.20 |
| margin cap / tactical reserve (of equity) | `MSA_MAX_MARGIN_FRAC` / `MSA_TACTICAL_RESERVE_FRAC` | 0.40 / 0.10 | 0.70 / 0.175 | 0.40 / 0.10 |
| gap-loss cap per position | `MSA_MAX_GAP_LOSS_FRAC` | 0.02 | 0.035 | 0.02 |
| tactical open-risk cap × (1.5% calm / 0.75% panic) | `MSA_TACTICAL_RISK_CAP_MULT` | 1.0 | 1.75 | 1.0 |
| hold 1 lot when fractional target ≥ (stop/gap/margin caps must still allow 1 lot) | `MSA_MIN_LOT_FRAC` | 0.6 | 0.6 | 0.4 |
| exit hysteresis (lots) | `MSA_HOLD_FRAC` | 0.50 | off | 0.75 |

Active lifts every hard cap (margin, reserve, gap loss, stop-risk, tactical open risk) by exactly its ×1.75 size
multiplier; patient keeps balanced's caps (its ×0.5 vol target makes it smaller). The gross-notional ≤ 3× equity
cap never changes. Every run also carries two shadow ledgers,
`profile_active` and `profile_patient` (whole-lot direction books at each profile's parameters), next to the
existing twins, so the profiles can be compared live without running them.

### Fractional contracts (`MSA_FRACTIONAL`, live default)

With small paper accounts every whole-lot target floors to 0 (at \$10k, CL's vol-target is ≈ 0.04 MCL). In
fractional mode the direction book and tactical sleeve keep the fractional size, rounded toward 0 to
`MSA_LOT_STEP` (0.001) exec contracts — still micros where listed, so P&L, notional and margin are
`qty × price × micro point value` exactly. The vol-target, stop, gap, margin and 3× gross-notional caps all still
apply. Whole-lot helpers are off (`min_lot_frac` "hold 1 micro" rule and `hold_frac` exit buffer); the profile's
rebalance band stays relative (`band × |target|`, floor = 1 lot step) and fills under
`MSA_MIN_TRADE_NOTIONAL` are skipped (exits/flips to flat always go through, and **risk-reducing trims are exempt**
— refusing a de-risking fill to save commission inverts the intent of the threshold). Commission is the per-contract
fee (\$0.85 micro / \$2.25 full) × |qty|, with a `MSA_MIN_COMMISSION` floor per fill. Overlay trims cut the active profile's trim step (8% under `balanced`) of the
position in lot steps; rolls carry the fractional quantity. The `profile_active` / `profile_patient` shadows size
in lot steps too; `fractional_shadow` is kept but now largely duplicates the live book.

The §11.1 ablation twins (`no_fear_twin`, `no_trim_twin`, `passive_roll`) take the same `MSA_LOT_STEP` and a
lot-step no-trade band, so they size in the **same units as the live book**. This matters: with whole-lot sizing
every vol-targeted twin target floored to 0 on a small account, leaving all four comparison ledgers flat at their
T-bill accrual and silently turning the central v3.2 ablation into "strategy vs cash". `tbill_cash` alone stays
whole-lot, because it is flat by construction and serves as the cash hurdle.

`GET /api/state` also reports `portfolio.intervention_rate`, `portfolio.operator_flatten_trades`,
`portfolio.operator_net_pnl` and `portfolio.system_net_pnl`, computed from the closed-trade book: the share of exits
that were `operator_flatten` versus system exits, with the two P&L totals kept separate. Operator flattens are an
overlay on the strategy, not evidence about it, so they should be excluded from strategy attribution and watched as
a health metric.

### Pre-trade sentiment gate

Before any **new or larger** position (direction book or tactical H1/H3), every enabled sentiment input for that
commodity must be present and fresh: IV30 (≤ 6 h, roots with an IV source), ETF option surface (≤ 6 h), fast and
composite fear, CFTC COT (≤ 17 days from report date), composite greed, news wires (≤ 15 min, live), the CFR
conflict channel (≤ 7 days, when it trades) and the regime state. A stale or missing input blocks the entry
(`sentiment_gate` event); exits, stops, trims, rolls and margin reductions are never blocked. Risk-increasing fills
record the inputs in their reason (`… |sig iv:…,cot:…`), and `/api/state` → `commodities[root].signals` shows
each input's status, value, age and limit.

---

## Universe & Micro Pilot (STRATEGY.md §3, §7, §11.1)

All **8 CME/CBOT commodity futures roots** are streamed, curve-stitched, COT/options-scored, and regime-classified continuously:

| Root | Commodity | Sector | Micro / Exec | Roll Cycle | Skew Sign `s_c` | Default Mode |
|---|---|---|---|---|---|---|
| `CL` | WTI Crude Oil | Energy | `MCL` (`100` bbl) | Monthly (`F..Z`) | `+1` (upside disruption call skew) | **Active Pilot** |
| `GC` | Gold | Metals | `MGC` (`10` oz) | `G J M Q V Z` | `+1` (safe-haven call skew) | **Active Pilot** |
| `NG` | Henry Hub Nat Gas | Energy | `NG` (`10,000` MMBtu) | Monthly (`F..Z`) | `+1` (winter freeze call skew) | Watch-Only (toggleable) |
| `SI` | Silver | Metals | `SIL` (`1,000` oz) | `H K N U Z` | `+1` | Watch-Only (toggleable) |
| `HG` | Copper | Metals | `MHG` (`2,500` lb) | `H K N U Z` | **`-1`** (macro demand downside put skew) | Watch-Only (toggleable) |
| `ZC` | Corn | Grains | `ZC` (`5,000` bu) | `H K N U Z` | `+1` (drought call skew) | Watch-Only (toggleable) |
| `ZS` | Soybeans | Grains | `ZS` (`5,000` bu) | `F H K N X` | `+1` | Watch-Only (toggleable) |
| `ZW` | Chicago SRW Wheat | Grains | `ZW` (`5,000` bu) | `H K N U Z` | `+1` | Watch-Only (toggleable) |

Operators can click any commodity in the **Universe Strip** to inspect its curve/oscillator/chart and toggle any market between **Active Execution** and **Watch-Only** via `POST /api/commodities/{root}`.

---

## Real-World Live Data & Sentiment Stack (`MSA_FEED=live`)

1. **CME/CBOT Futures Term Structure & 5m Globex Bars (`ts-api.cnbc.com`):**
   - Pulls daily (`1D`) settlement history and live `5M` Globex bars across `F1` (`held_contract`), `F2`, and `F3` per root plus `.VIX`, `.DXY`, `@RB.1`, and `@HO.1` (`3-2-1` crack spread & implied gold/silver lease rate).
   - Sanitizes deferred-month settlement-only sentinel bars while preserving legitimate negative WTI prices (`validate_commodity_bar`).
2. **Cboe Volatility Indices & `25Δ` Option Skew (`cdn.cboe.com`):**
   - Ingests `OVX` (`CL`) and `GVZ` (`GC`) histories + live quotes and computes live `IV30`, `IV1m/IV3m` term ratio, and `25Δ` call-minus-put risk reversals (`RR25`) from delayed OCC option chains on `USO`, `GLD`, `SLV`, and `UNG` (with causal realised-vol fallback & weight renormalisation where absent).
3. **CFTC Disaggregated COT with Strict Point-in-Time (`available_ts`) Gating (`publicreporting.cftc.gov`):**
   - Queries Tuesday Managed Money long/short/OI and gates visibility through `pit.cot_available_ts()` (Friday `15:30 ET + 5m`, holiday-shifted) into `PITRecord`s (`asof()`).
4. **Sandboxed Multi-Wire Commodity News & Narrative Clustering:**
   - Polls 11 public RSS feeds every 60 s (EIA Press, Federal Reserve, OilPrice, CNBC Top & Economy, MarketWatch Pulse, Google News Commodities, plus the GROK G1 geopolitical wires Al Jazeera, France 24, UN News and the U.S. State Department) under hard HTTP timeouts. Per-wire health shows in the console (`wire_*`).
   - Wraps raw text inside `<UNTRUSTED_DATA>`, quarantines prompt-injection patterns, deduplicates syndicated wires via 4-gram MinHash shingles, classifies into closed commodity channels (`POLICY_OPEC`, `SUPPLY_DISRUPTION`, `INVENTORY_SURPRISE`, `WEATHER_CROP`, `MACRO_RATES_USD`, `GEOPOLITICAL`, `IDIOSYNCRATIC`), and invalidates positions on cluster retractions.

5. **GROK World — CFR Global Conflict Tracker, live headlines and the conflict channel:**
   - CFR conflict pages are polled politely (≤ every 6 h, ETag/If-Modified-Since); structured fields, headlines and links only. Every refresh is stored point-in-time in `data/world_intel.sqlite3` (daily snapshots + status-change history with `available_ts`).
   - Live wire headlines are linked to conflicts by actor regexes (`conflict_tracker.EXPOSURE_RULES`) and shown with clickable source links in the World tab (conflict side panel and the commodity focus "Live headlines" list).
   - **Conflict channel (affects trading, capped):** per-market conflict pressure (supply/haven exposure in full, demand-side at half) plus a decaying bump when a linked conflict turns *Worsening* is added to the fear composite: `ΔF = min(0.15, weight · P)`, `weight = MSA_CONFLICT_WEIGHT` (0.15). It raises F/F̃ — so Anxiety/Panic become more likely and `M_fear`/`M_regime` shrink positions — but never changes direction (H5 carry + H6 trend) and no language model sets direction or size. Point-in-time: only conflict observations with `available_ts ≤` bar time are used; stale (> 7 d) data stops counting. `MSA_CONFLICT_TRADING=0` restores the previous engine exactly. The weights are illustrative and **not validated out of sample** (`conflict-channel.v1`).
   - **GROK outlook track record is persistent:** every forecast (root, 1d/5d, issue time, 68/95% bands, lean, inputs + versions) and its score live in `world_intel.sqlite3`, survive restarts (pending forecasts are reloaded and scored when they mature) and are kept separate per feed (`live` vs `synthetic`).

---

## Architecture

```mermaid
flowchart LR
    Curves["CME/CBOT F1·F2·F3<br/>+ 5m Globex"] --> Val["validate_commodity_bar<br/>+ PIT Gate"]
    COT["CFTC COT (PIT)<br/>+ Cboe OVX/GVZ/RR25"] --> Val
    Wires["7 RSS Wires<br/>Sandboxed + MinHash"] --> Val
    Val --> FE["CommodityFeatureEngine<br/>F_slow · F_fast · G · D_c"]
    FE --> RM["RegimeMachine (θ_c)<br/>+ PanicKindTracker"]
    RM --> SG["H5·H6 Direction Book<br/>+ H1·H2a·H2a-S·H4a·H3"]
    SG --> SZ["sizing_c + Margin<br/>+ 2% Daily / Dual Breaker"]
    SZ --> BR["FuturesPaperBroker<br/>+ 6 Parallel Ledgers"]
    BR --> DB[("SQLite WAL<br/>macrosentiment_v32.sqlite3")]
    BR & RM --> WS["FastAPI REST + /ws"]
    WS --> UI["v3.2 Seismograph Console"]
```

### Parallel Validation Ledgers (§11.1)

Every run maintains **6 simultaneous books** on identical prices and slippage:
1. `full_v32` — Full v3.2 system (`H5+H6` direction book + `M_fear` + `apply_timing` + overlays/tacticals + circuit breaker).
2. `no_fear_twin` — `H5+H6` direction book with `M_fear = 1`, `w_iv = 0`, and no `apply_timing`.
3. `no_trim_twin` — Full fear sizing & timing, with the profile's `H2a`/`H2a-S`/`H4a` overlay trims (8% step / 25% cap under `balanced`) disabled.
4. `passive_roll` — Equal-risk passive long futures roll benchmark.
5. `tbill_cash` — Risk-free collateral T-bill yield hurdle.
6. `fractional_shadow` — Un-floored fractional contracts isolating pure signal alpha from \$250k whole-lot rounding.

---

## API Summary

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/health`, `/api/state`, `/api/history?root=CL`, `/api/events`, `/api/trades`, `/api/news` | Read-only snapshots & per-commodity history |
| `GET` | `/api/conflicts`, `/api/conflicts/{slug}`, `/api/outlook/{root}` | CFR conflicts ⨝ live regimes, conflict-channel ΔF per market, live headlines per market, GROK outlook + persistent track record |
| `POST` | `/api/commodities/select` | `{"root": "GC"}` — switch inspected commodity |
| `POST` | `/api/commodities/{root}` | `{"active": true}` — toggle commodity between Active Execution & Watch-Only |
| `POST` | `/api/hypotheses/{hid}` | `{"enabled": false}` — toggle `H5`, `H6`, `H1`, `H2a`, `H2a-S`, `H4a`, `H3` (`H2b` returns `409`) |
| `POST` | `/api/engine/start` · `pause` · `speed` · `flatten` · `kill` | Engine lifecycle & emergency flatten/lock |
| `POST` | `/api/breaker/reset` | `{"confirm": "RESET", "reviewer": "...", "note": "..."}` — transition `HALTED`/`LOCKED` → `PROBATION` |
| `WS` | `/ws` | Real-time `hello`, `tick` (`bars` map across universe), and `status` frames |

---

## Configuration (`MSA_*` Environment Variables)

| Variable | Default | Purpose |
|---|---|---|
| `MSA_HOST` / `MSA_PORT` | `127.0.0.1` / `8000` | Non-loopback binding requires `MSA_API_TOKEN` |
| `MSA_API_TOKEN` | unset | Guards all `POST` endpoints (`X-API-Key`) and `/ws?token=` |
| `MSA_API_TOKEN_FILE` | unset | Path to a `0600` file whose first line is the token (preferred: keeps the secret out of `ps`/argv and shell history; wins over `MSA_API_TOKEN`; a set-but-unreadable file is a hard error). Log lines mask the token and any `?token=` value. Example: `install -m 600 /dev/null data/.api_token && $EDITOR data/.api_token`, then `MSA_API_TOKEN_FILE=data/.api_token make backend` |
| `MSA_ENABLE_H2B` | `0` | `1` promotes `H2b` (Standalone Euphoria Tactical Short) out of research-only so the audited `POST /api/hypotheses/H2b` toggle can enable it |
| `MSA_FEED` | `live` (default for `make`, `python -m macrosentiment`, `create_app()`) / `synthetic` (tests, `make synthetic`) | `live` connects to CME/CBOT, Cboe, CFTC, and RSS wires |
| `MSA_CONFLICTS` | `1` | Poll the CFR Global Conflict Tracker (≤ every 6 h) |
| `MSA_CONFLICT_TRADING` | `1` | Conflict channel on: capped ΔF ≤ 0.15 on fear for exposed markets. `0` = previous behaviour, bit-identical |
| `MSA_CONFLICT_WEIGHT` | `0.15` | ΔF per unit of conflict pressure (the 0.15 cap applies regardless) |
| `MSA_WORLD_DB_PATH` | `data/world_intel.sqlite3` | CFR cache/snapshots + outlook forecast log |
| `MSA_STARTING_EQUITY` | `250000` | Single-source-of-truth §11.1 whole-lot pilot equity (USD); set `10000` for small-account fractional paper research |
| `MSA_PILOT_CONCENTRATED` | `0` | `1` concentrates active execution on `CL,GC,HG` (whole-lot pilot) with `NG,SI,ZC,ZS,ZW` watch-only |
| `MSA_PRE_EVENT_TRIM` | `1` | Trim existing open gap exposure before Tier-A releases (EIA, WASDE, OPEC+, FOMC, and NFP for GC/SI only; NFP is Tier B, sizing-only, for other roots); required before live capital |
| `MSA_FEAR_KAPPA` / `MSA_FEAR_FLOOR` | `0.50` / `0.35` | `M_fear` hyperbolic scale & floor; kappa 0.50 re-confirmed 2026-12-14 on the post-fix composite tail-risk + walk-forward-Sharpe criterion (`--calibrate-fear`, CVaR95 non-worsening gate; STRATEGY.md §13.2) |
| `MSA_UNIVERSE` | unset (`core8`) | Extended universes (`commodities17`, `financials14`, `cme31`, `all35`) are strictly opt-in; plain `make` / `make live` / `make dev` launch on validated `core8` only |
| `MSA_ACTIVE_ROOTS` | all 8 (`CL,GC,NG,SI,HG,ZC,ZS,ZW`) | Comma-separated active execution roots (`MCL` + `MGC` … when `MSA_PREFER_MICRO=true`) |
| `MSA_FRACTIONAL` | `1` (`make`/live; `Settings()` default off) | Fractional-contract paper mode — see below. `0` = whole lots, as before |
| `MSA_LOT_STEP` | `0.001` | Fractional quantity step (exec contracts) |
| `MSA_MIN_TRADE_NOTIONAL` | `300` | Fractional mode: skip routine opens/resizes smaller than this (USD notional); exits, trims and breaker/margin de-risking always fill. $300 adopted 2026-12-14 (see STRATEGY.md §13.1) |
| `MSA_MIN_COMMISSION` | `0.10` | Fractional mode: per-fill commission floor (USD); otherwise per-contract fee × \|qty\| |
| `MSA_SELECTED_ROOT` | `CL` | Default focused commodity in the console |
| `MSA_PREFER_MICRO` | `true` | Execute via `MCL`/`MGC`/`SIL`/`MHG` micro contracts where available |
| `MSA_SIGMA_TARGET` | `0.10` | Portfolio annualised volatility target (`10%`) |
| `MSA_TBILL_RATE` | `0.0425` | Collateral cash T-bill rate & implied lease rate input |
| `EIA_API_KEY` / `FRED_API_KEY` | unset | Optional official EIA v2 weekly inventory & FRED macro series enrichment |
| `BARCHART_API_KEY` / `BARCHART_API_KEY_FILE` | unset | Optional [Barchart OnDemand](https://www.barchart.com/ondemand/api) key (`MSA_BARCHART_API_KEY` also accepted). Makes Barchart the primary source for daily/5m/1m futures bars, batch quotes and CME-group futures-option surfaces (IV30, term ratio, RR25 for all 8 roots, incl. `HG`/`ZC`/`ZS`/`ZW`), with automatic per-call fallback to CNBC / Cboe (requires recent coverage). The `_FILE` variant (first line of a `0600` file; set-but-unreadable/empty is a hard error) wins and keeps the key out of `ps`/shell history. The key is never logged (redacted) and never part of `config_hash`. Also used by `ingest_licensed_curve.py fetch-barchart` and the stitched backtest fetcher when set. |
| `BARCHART_BASE_URL` | `https://ondemand.websol.barchart.com` | Override the Barchart OnDemand host (`https://*.barchart.com` enforced; e.g. `https://marketdata.websol.barchart.com`) |
| `MSA_BARCHART_OPTIONS` | `1` | `0` skips Barchart `getFuturesOptions` (e.g. a key without options entitlement); Cboe ETF surfaces remain the fallback |

---

## Running two copies / "database is locked"

Only one instance can serve a port. `make run` now checks the port *before* opening any database and exits with a clear
message if another instance is already serving (stop it, or set `MSA_PORT`). All SQLite connections use WAL with a 15 s
busy timeout and retry, the outlook log commits after every step, and shutdown closes the world DB handles.
