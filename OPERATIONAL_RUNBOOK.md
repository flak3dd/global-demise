# MacroSentiment Alpha v3.2 — Operational Resilience & Live-Trading Runbook

**Document Class:** Pre-Production & Production Operations Runbook  
**System:** MacroSentiment Alpha v3.2 — Multi-Commodity Futures Edition  
**Scope:** Pillars 1–8 institutional controls (order routing, reconciliation, kill-switch, drop-copy audit, shadow parity, operational resilience, staged capital governance, data licensing & calendar verification).

> [!CAUTION]
> **Live Capital Prerequisite:** This runbook governs the software control plane. **Real money MUST NOT be routed** until (a) licensed CME/exchange market data and official product expiry/FND calendars replace public CNBC feeds, (b) a real broker sandbox burn-in (`IBKR`, `Tradovate`, or `Rithmic`) achieves clean shadow-to-live parity with all divergences explained, and (c) the `H5+H6` OOS gate (`data/oos_gate.json`) passes on a licensed multi-contract (`F1/F2/F3`) historical archive.

---

## 1. Clock Synchronization (NTP / Chrony)

Order timestamps, CME 18:00 ET session cutoffs, scheduled event blackouts (`[-30m, +15m]`), and drop-copy audit correlation require tightly synchronized UTC clocks.

### Runtime Enforcement
- **Config:** `MSA_MAX_CLOCK_SKEW_MS=2000` (default `2,000 ms`, configurable in [config.py](file:///Users/adminuser/global-demise/backend/src/macrosentiment/config.py)).
- **Check:** `Engine.check_clock(reference_utc)` compares local UTC wall clock against broker/exchange server timestamps via [ops_resilience.py](file:///Users/adminuser/global-demise/backend/src/macrosentiment/core/ops_resilience.py).
- **Action on Breach:** Skew `> 2,000 ms` immediately records an immutable `clock_sync` audit entry, pauses the engine, and escalates `CircuitBreaker` to `HALTED` (blocking all new risk-increasing orders).

### Host Verification Commands
```bash
# Linux (systemd / chrony — production host)
chronyc tracking            # Verify "System time" offset < 50 ms and Leap status = Normal
chronyc sources -v          # Confirm >= 3 reachable stratum 1/2 NTP peers

# macOS (staging / operator workstation)
sntp time.apple.com         # Verify offset < 0.050s
```
- **Alert threshold:** Warn at `> 250 ms` drift (host monitoring); hard application halt at `> 2,000 ms`.
- **Forbidden practice:** Never adjust system clock backwards while the trading process is running (use slewing only via `chronyd`); stop the engine first if a step adjustment is required.

---

## 2. Feed Freshness & Market-Quality Alarms

### Automated Guards
1. **Sentiment Freshness Gate** ([sentiment_gate.py](file:///Users/adminuser/global-demise/backend/src/macrosentiment/core/sentiment_gate.py)): Blocks all risk-increasing entries (`OPEN`, `ADD`, risk leg of `FLIP`, `H1`/`H3`) whenever any required source is missing or stale:
   - `IV30` & Option Skew/Term Surface: max age `<= 6 hours`
   - CFTC Disaggregated COT: max age `<= 17 days`
   - Live News Wires: max age `<= 15 minutes`
   - Conflict Channel (when enabled): max age `<= 7 days`
   - *Exits, broker stops, trims, and calendar rolls are never blocked by staleness.*
2. **Market Sanity Guard** ([ops_resilience.py](file:///Users/adminuser/global-demise/backend/src/macrosentiment/core/ops_resilience.py) -> `check_market_sanity`): Runs before every live direction rebalance and flags:
   - Crossed bid/ask (`bid >= ask`)
   - Non-positive prices or inverted OHLC (`high < low`, `close` outside `[low, high]`)
   - Fat-finger single-bar price jumps (`> 25%` vs. prior close)
   - Stale bar timestamps (`> 15 min` old in live mode)
   - On fault: blocks order submission, emits `market_sanity_fault` error event, and writes an immutable `risk_check` entry to `audit_log`.
3. **Alert Dispatch** ([alerts.py](file:///Users/adminuser/global-demise/backend/src/macrosentiment/alerts.py)): Pushes SEV-1/SEV-2 alerts to registered iOS APNs devices and webhooks (`GET /api/alerts/status`, `GET /api/alerts/history`, `POST /api/alerts/test`).

---

## 3. Rate Limits, Duplicate Prevention & Runaway-Order Controls

| Control Layer | Implementation | Default Bound | Breach Behavior |
| :--- | :--- | :--- | :--- |
| **Control API Rate Limit** | `SlidingWindowRateLimiter` in [app.py](file:///Users/adminuser/global-demise/backend/src/macrosentiment/api/app.py) | `120 req / 60s` per client IP | HTTP `429 Too Many Requests` |
| **OMS Runaway Order Limit** | `OrderRouter` in [order_router.py](file:///Users/adminuser/global-demise/backend/src/macrosentiment/broker/order_router.py) (`MSA_MAX_ORDERS_PER_MIN`) | `20 orders / 60s` | Rejects order locally (`runaway_order_rate_limit`) + triggers `HALTED` breaker |
| **Duplicate Submission Guard** | Deterministic SHA-256 `client_order_id` persisted in `oms_orders` | Exact idempotency across restarts | Silently blocks duplicate wire submission, increments `duplicate_blocks` |
| **In-Flight Uncertainty Freeze** | `OrderRouter.has_uncertain_orders` (`SUBMITTING` / `UNKNOWN`) | `0` uncertain orders allowed | Blocks all new orders locally until `POST /api/broker/reconnect` reconciles state |

---

## 4. API-Key & Broker Credential Protection

### Token Provisioning & Rotation
1. **Never pass tokens on the command line or commit them to git.** Store the operator token in a root/service-owned secret file with mode `0600`:
   ```bash
   python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > /etc/macrosentiment/api.token
   chmod 600 /etc/macrosentiment/api.token
   chown macrosentiment:macrosentiment /etc/macrosentiment/api.token
   export MSA_API_TOKEN_FILE=/etc/macrosentiment/api.token
   ```
2. **Startup Security Audit:** `audit_runtime_security()` runs automatically on `Engine.__init__()` and surfaces findings at `GET /api/pilot` (`security_findings`). Production deployment MUST have `security_findings == []`:
   - `MSA_HOST=0.0.0.0` without `MSA_API_TOKEN` / `MSA_API_TOKEN_FILE` -> **CRITICAL**
   - Token shorter than 24 characters -> **HIGH**
   - Live adapter (`ibkr`/`tradovate`/`rithmic`) without operator token -> **CRITICAL**
3. **Network Binding:** Bind the FastAPI service to `127.0.0.1` or a private Tailscale/WireGuard interface behind TLS termination; never expose port `8000` to the public internet.
4. **Rotation Cadence:** Rotate `MSA_API_TOKEN_FILE` and broker API keys every **90 days** (or immediately on operator offboarding/suspected leak). After rotation, restart service, update Sentinel's token file, and verify `401` on the old token.
5. **Broker Credential Hygiene:**
   - Restrict broker API credentials to **order routing + account read** only (disable withdrawals, wire transfers, and ACH permissions at the clearing firm).
   - Separate `DEMO`/`PAPER` credentials from `LIVE` credentials in distinct secret files and hosts.

---

## 5. Reconciliation, Drop-Copy & Immutable Audit Trail

### Scheduled & Post-Reconnect Reconciliation
- **Interval:** `MSA_RECONCILE_INTERVAL_S=60` (every `60s` in live loop) plus automatically after every `POST /api/broker/reconnect`.
- **On-Demand Check:** `POST /api/reconcile` (authenticated) and `GET /api/reconcile` (read latest report).
- **Checked Dimensions & Tolerances** ([execution_adapter.py](file:///Users/adminuser/global-demise/backend/src/macrosentiment/broker/execution_adapter.py) -> `ReconciliationTolerances`):
  - **Positions:** `|local_qty - broker_qty| <= 1e-4` (exact lot match) and every non-zero broker position MUST carry an active broker-resident stop order (`missing_stops == []`).
  - **Open Orders:** Every open broker order must exist in `oms_orders` (`orphan_broker_orders == []`); no local working order may vanish from broker (`missing_broker_orders == []`).
  - **Executions & Drop-Copy:** Broker fills compared against `known_fill_ids` (`untracked_fills == []`) and independently ingested `drop_copy_fills` (`drop_copy_mismatches == []`).
  - **Cash / Equity / Margin / Fees:**
    - Cash diff `<= max($25, 5 bps of equity)`
    - Equity diff `<= max($50, 10 bps of equity)`
    - Initial margin diff `<= max($100, 1% of margin)`
    - Cumulative fee diff `<= max($5, 1% of fees)`
- **Automatic Halt:** Any breach on any dimension (`report.is_clean == False`) immediately halts the engine (`status = "paused"`, `CircuitBreaker = HALTED`), emits a `control_halt` event + audit record, and requires operator investigation + clean `POST /api/reconcile` before resuming.

### Independent Drop-Copy & Hash-Chained Audit Trail
- **Drop-Copy Ingest:** Independent clearing/FIX/broker drop-copy feed posts execution reports to `POST /api/drop-copy` (idempotent on `fill_id`). Stored in `drop_copy_fills` (SQLite `BEFORE UPDATE` and `BEFORE DELETE` triggers enforce write-once immutability).
- **Immutable Audit Trail:** Every config boot, risk check, order decision, ack, fill, reconciliation report, kill-switch report, clock check, and operator intervention (`flatten`, `breaker_reset`) is appended to `audit_log` with SHA-256 hash chaining (`prev_hash -> entry_hash`) and DB triggers blocking `UPDATE`/`DELETE`.
- **Integrity Verification:** Run daily (and after any incident):
  ```bash
  curl -sf http://127.0.0.1:8000/api/audit/verify
  # Expected: {"ok": true, "entries": <N>, "detail": "ok"}
  ```

---

## 6. Backup, Recovery & Restart Procedure

### Online Hot Backup
```bash
# Trigger atomic SQLite hot backup + PRAGMA integrity_check via API
curl -sf -X POST -H "X-API-Key: $(cat /etc/macrosentiment/api.token)" \
  "http://127.0.0.1:8000/api/ops/backup?dest=/var/backups/macrosentiment/engine_$(date -u +%Y%m%dT%H%M%SZ).sqlite3"
```
- **Schedule:** Hourly hot backups during Globex trading hours + daily encrypted off-host archive (`rclone`/`restic` to object storage with 7-year retention for `audit_log` and `drop_copy_fills`).
- **Verification:** Confirm `"integrity_ok": true` in backup JSON response.

### Safe Process Restart & Crash Recovery
1. On startup, `OrderRouter` reloads `oms_orders` from SQLite ([order_router.py](file:///Users/adminuser/global-demise/backend/src/macrosentiment/broker/order_router.py)).
2. Any order left in `SUBMITTING` state across a crash is automatically transitioned to `UNKNOWN`, setting `has_uncertain_orders = True` and **freezing all new order submissions**.
3. `CircuitBreaker` state (`LOCKED`/`HALTED`/`PROBATION`, HWM, daily loss anchor) is restored from `engine_state` (a `LOCKED` breaker remains `LOCKED` across restarts).
4. **Operator Recovery Sequence:**
   ```bash
   # 1. Verify audit chain integrity
   curl -sf http://127.0.0.1:8000/api/audit/verify
   # 2. Reconnect broker adapter, resolve UNKNOWN orders against broker open orders & fills, and run reconciliation
   curl -sf -X POST -H "X-API-Key: $(cat /etc/macrosentiment/api.token)" http://127.0.0.1:8000/api/broker/reconnect
   # 3. Inspect pilot/reconcile status before restarting execution
   curl -sf http://127.0.0.1:8000/api/reconcile
   curl -sf http://127.0.0.1:8000/api/pilot
   ```

---

## 7. Staged Capital Limits & Review Governance

Implemented in [staged_pilot.py](file:///Users/adminuser/global-demise/backend/src/macrosentiment/core/staged_pilot.py) and enforced in `Engine._compute_root_target()` and `Engine.__init__()` whenever `execution_adapter.is_live == True`.

| Stage | Name | Effective Equity Cap | Max Lots / Root | Max Total Lots | Allowed Roots | Gross Lev Cap | Daily Loss Stop | HWM Lock DD | Name / Sector Risk Cap | Promotion Requirement |
| :---: | :--- | :---: | :---: | :---: | :--- | :---: | :---: | :---: | :---: | :--- |
| **0** | `STAGE_0_SHADOW_PARITY` | `\$25,000` | `1` | `2` | `CL`, `GC` | `1.0x` | `1.0%` | `4.0%` | `15%` / `30%` | Default burn-in (zero live orders) |
| **1** | `STAGE_1_MICRO_PILOT` | **`\$25,000` (non-scalable)** | **`1`** | **`2`** | **`CL`, `GC`** (`MCL`, `MGC`) | **`1.0x`** | **`1.0%`** | **`4.0%`** | **`15%` / `30%`** | OOS gate pass + clean shadow parity |
| **2** | `STAGE_2_LIMITED_LIVE` | `\$100,000` | `2` | `6` | `CL`, `GC`, `SI`, `HG` | `2.0x` | `1.5%` | `6.0%` | `18%` / `35%` | **Signed `StageReviewApproval` JSON** |
| **3** | `STAGE_3_PRODUCTION` | Uncapped | Uncapped | Uncapped | All 8 roots | `3.0x` | `2.0%` | `10.0%` | `20%` / `40%` | **Signed `StageReviewApproval` JSON** |

- **Stage 1 Explicit Purpose (`INFRASTRUCTURE_ONLY`):** Stage 0 and Stage 1 (`CL`/`GC`, `1` lot/root, `2` total lots) are **strictly broker-infrastructure and control-plane validation stages** — NOT strategy-performance or diversification tests. Because a 2-lot total cap cannot simultaneously hold `CL`, `GC`, and `HG` (`MHG`) at `1` lot/root, adding `MHG` is explicitly deferred until Stage 2 or a reviewed revision of the lot cap and risk budget via signed `StageReviewApproval`.
- **Fail-Safe Enforcement:** Requesting `MSA_LIVE_PILOT_STAGE=2` or `3` without a valid `MSA_STAGE_APPROVAL_PATH` (`data/stage_approval.json` containing `max_stage_approved`, `reviewer`, `review_date`, `evidence_hash`) is **automatically clamped down to Stage 1**.
- **Stage 1 Minimum Lot Note:** Because Stage 1 enforces strict `15%` single-name risk on `\$25,000` effective equity (`0.5%` per-trade risk × 4-ATR stops), elevated-volatility regimes will intentionally round `MCL`/`MGC` to `0` contracts rather than violating the hard risk ceiling. Never override `min_lot_frac` to force a trade past hard stop-risk or concentration caps.
- **Shadow-to-Live Parity Review (`GET /api/parity`):** Before promoting Stage 0 -> Stage 1 or Stage 1 -> Stage 2, every order with `divergence_tags != []` (`qty_divergence`, `slippage_divergence`, `fee_divergence`, `partial_fill`, `broker_rejected`, `uncertain_disconnect`) must be investigated and documented in the promotion review packet.

### 7.1 20-Session IBKR Paper Shadow Burn-In Protocol (`core/burnin.py`)

Primary sandbox: **IBKR Paper Trading** (fallback for Stage 2+: **Rithmic Paper via FCM**). **Non-negotiable prerequisite:** Active paid non-professional CME/CBOT/COMEX/NYMEX Level 1 market-data subscription (`IBKRAdapter.check_realtime_data()` verifies `marketDataType == 1`; delayed 15-minute data automatically fails the pre-market gate).

#### Frozen Pre-Run Acceptance Thresholds (Hashed Before Session 1)

| Metric | Acceptance Threshold | Breach Consequence |
| :--- | :--- | :--- |
| **Sessions Completed** | `20` passed (or `>= 18` passed + `<= 2` excused) | Extend or re-run |
| **Reconciliation Hard Breaches** | `0` per session across all 20 sessions | Hard breach -> halt engine + RCA; session does not count |
| **Slippage Divergence** | Broker adverse slippage `<= 1.5x` modelled (floored at `1.0` tick) | Log + investigate; `3` consecutive orders = hard breach + halt |
| **Weekly Kill-Switch Drill** | Total cancel-to-flatten latency `< 2,000 ms` + verified flat (every `5` sessions) | Hard breach -> halt + fix + re-run drill |
| **Ack Latency p95** | `< 500 ms` | Soft warning (logged & trended) |
| **Fill-Quantity Divergence** | `0` per order | Hard breach + halt |
| **Drop-Copy Audit Chain** | `100%` SHA-256 chain verified | Hard breach + halt |
| **Crash-Restart Order Loss** | `0` order-state losses | Hard breach + halt |
| **Max Halts per Run** | `< 3` halts (`3` halts = **burn-in FAIL**) | Must restart from Session 1 with a new `run_id` |

#### Operational Commands (API & CLI)
```bash
# 1. Freeze acceptance thresholds before Session 1 (API or CLI)
curl -sf -X POST -H "X-API-Key: $(cat /etc/macrosentiment/api.token)" \
  -H "Content-Type: application/json" \
  -d '{"operator":"ops_lead","sandbox":"ibkr_paper"}' \
  http://127.0.0.1:8000/api/burnin/start

# 2. Daily pre-market check (auto-verifies IBKR realtime data, feed age, clock skew, audit chain & security)
curl -sf -X POST -H "X-API-Key: $(cat /etc/macrosentiment/api.token)" \
  -H "Content-Type: application/json" \
  -d '{"session_date":"2026-12-14"}' \
  http://127.0.0.1:8000/api/burnin/premarket

# 3. Post-session scoring (auto-extracts parity & reconciliation evidence from running engine)
curl -sf -X POST -H "X-API-Key: $(cat /etc/macrosentiment/api.token)" \
  -H "Content-Type: application/json" \
  -d '{"session_date":"2026-12-14","kill_drill_latency_ms":640.0,"kill_drill_flat_verified":true}' \
  http://127.0.0.1:8000/api/burnin/close-session

# 4. Generate canonical SHA-256 / HMAC-signed final report (appended to immutable audit_log)
MSA_BURNIN_SIGNING_KEY="$(cat /etc/macrosentiment/burnin.key)" \
  curl -sf -X POST -H "X-API-Key: $(cat /etc/macrosentiment/api.token)" \
  -H "Content-Type: application/json" \
  -d '{"signer":"risk_officer","out_path":"data/burnin_final_report.json"}' \
  http://127.0.0.1:8000/api/burnin/report

# Offline / standalone CLI equivalent:
cd backend && uv run python -m macrosentiment.core.burnin status
```

---

## 8. On-Call Ownership & Escalation Matrix

| Severity | Examples | Primary Owner | Ack SLA | Mitigation Target | Required Escalation |
| :--- | :--- | :--- | :---: | :---: | :--- |
| **SEV-1 (Critical)** | Reconciliation mismatch (`is_clean=False`), `UNKNOWN` order on disconnect, `LOCKED` breaker, kill-switch failure, unauthorized API access, broker margin call | Trading Ops On-Call (Primary) | **5 min** | **15 min** (flat & verified) | Risk Officer + Engineering Lead immediately |
| **SEV-2 (High)** | Clock skew `> 2s`, feed stale `> 15m` during RTH, runaway order limiter tripped, broker reconnect loop, audit chain warning | Trading Ops On-Call (Primary) | **15 min** | **60 min** | Engineering Lead if unresolved in 30 min |
| **SEV-3 (Medium)** | Single bar sanity fault (order blocked cleanly), single hot-backup failure, non-blocking shadow parity fee drift | Platform Engineering | **4 hours** | Next Globex open | Weekly Risk Review |

---

## 9. Manual Emergency Shutdown & Broker-Side Flatten Procedures

### Tier 1 — Application Kill Switch (Preferred, Measured Latency)
Locks `CircuitBreaker` (`LOCKED`) and sets `status = "killed"` **before** issuing broker network calls, cancels all working orders with bounded retries, and submits market flatten orders for every open broker position:
```bash
curl -sf -X POST -H "X-API-Key: $(cat /etc/macrosentiment/api.token)" \
  http://127.0.0.1:8000/api/engine/kill
```
Verify flat state and inspect kill-switch latency breakdown:
```bash
curl -sf http://127.0.0.1:8000/api/pilot | jq '.last_kill_report'
curl -sf -X POST -H "X-API-Key: $(cat /etc/macrosentiment/api.token)" http://127.0.0.1:8000/api/reconcile
```

### Tier 2 — Host Process Termination
If the API is unresponsive or hung:
```bash
# Stop trading engine and Sentinel supervisor immediately
sudo systemctl stop macrosentiment-engine macrosentiment-sentinel
# Or if containerized:
docker compose stop engine sentinel
```
Then immediately proceed to **Tier 3** to confirm zero working orders and zero open positions directly at the clearing broker.

### Tier 3 — Out-of-Band Direct Broker Cancel & Flatten (Host/Network Down)
Use the broker's native GUI or emergency trading desk phone line directly (bypassing our host completely):
- **Interactive Brokers (IBKR):**
  1. Open TWS / IBKR Client Portal Web -> **Orders** -> click **Cancel All Orders**.
  2. Open **Portfolio** -> right-click -> **Close All Positions** (Market / Adaptive Urgent).
  3. Confirm `Net Liquidation`, `Open Orders = 0`, and `Positions = 0` in Account Window.
  4. If TWS/Portal unreachable: call IBKR Trade Desk emergency line with account ID and request immediate Cancel-All + Market Flatten on all CME/COMEX/NYMEX/CBOT futures.
- **Tradovate:**
  1. Log into `trader.tradovate.com` -> select live account -> click **Exit at Mkt & Cxl** in the Positions module.
  2. Enable **Daily Account Lockout** in Risk Settings until post-mortem completes.
- **Rithmic:**
  1. Open R|Trader Pro -> **Order Book** -> **Cancel All** -> **Positions** -> **Flatten All**.
  2. Call FCM 24-hour Futures Risk Desk to set account to **Liquidation Only / Disabled** until sign-off.

**Post-Kill Requirement:** A `LOCKED` breaker persists across restarts and can ONLY be moved to `PROBATION` (`0.5x` risk scale for 10 clean trades) via explicit operator audit action `POST /api/breaker/reset` with `reviewer` and `note` after root-cause sign-off.

---

## 10. Data Licensing & Exchange Product Calendar Matrix (Independent Validation)

### Data Source Licensing Status

| Data Feed | Current Source in Codebase | Permitted Use | Required Upgrade Before Stage 1 Live |
| :--- | :--- | :--- | :--- |
| **Intraday & Daily Futures OHLCV (`F1/F2/F3`)** | Public CNBC Quote API (`live_feed.py`, `backtest/data.py`) | Research / Paper ONLY (non-commercial, no SLA, missing historical back months) | **Licensed CME Market Data** (IBKR CME Bundle, Rithmic Market Data, or Databento `GLBX.MDP3`) |
| **Historical Multi-Contract Archive (`10y+`)** | Cached 5y CNBC front-month + listed curve (`data/historical_cache/`) | Preliminary `H6` trend & `M_fear` validation only (`H5` carry inactive on older years) | Purchased individual-contract CSV archive (Databento / CSI Unfair Advantage / FirstRate) loaded via `--csv-dir` |
| **Implied Volatility (`OVX`, `GVZ`, Options)** | Public Cboe CSVs + live Yahoo/Cboe chains | Research / Paper ONLY | Licensed Cboe / CME Options on Futures settlement & live Greeks feed |
| **Positioning (COT)** | Public CFTC Disaggregated Futures-Only CSVs | Public domain (U.S. Government — commercial use permitted) | Retain official CFTC API with automated Friday 15:30 ET checksum & latency monitoring |
| **Macro & News Wires** | Public FRED / RSS feeds | Research / Paper ONLY (`H3` blocked by OOS gate) | Licensed Dow Jones / Reuters / Bloomberg machine-readable wire archive before ever enabling `H3` |

### Exchange Product Calendar Accuracy Audit
`core/commodity.py` computes active contracts, Last Trading Day (`LTD`), First Notice Day (`FND`), and roll dates (`roll_date = FND - 5 business days` for physical delivery; `LTD - 5 business days` for cash-settled) using deterministic CME/NYMEX/COMEX/CBOT rules and NYSE/US federal holiday approximations (`core/pit.py::us_holidays`).

**Mandatory Pre-Release Calendar Verification Procedure:**
1. Before every quarterly contract cycle (and prior to Stage 1 live activation), download the official **CME Group Product Calendar CSV** (`Reference Data API` / `cmegroup.com/tools-information/calendars/expiration-calendar.html`) for all active roots (`CL`/`MCL`, `GC`/`MGC`, `NG`, `SI`/`SIL`, `HG`/`MHG`, `ZC`, `ZS`, `ZW`).
2. Compare `held_contract()`, `roll_date()`, and `in_roll_window()` output for the next 12 months against exchange-published **First Notice Day (FND)** and **Last Trading Day (LTD)** dates, explicitly verifying:
   - Good Friday, Juneteenth, and early-close holiday shifts;
   - Physical-delivery contracts (`CL`, `GC`, `SI`, `HG`, `ZC`, `ZS`, `ZW`) roll strictly **before** FND (zero delivery risk);
   - Micro contracts (`MCL`, `MGC`, `SIL`, `MHG`) whose expiry rules differ from full-size contracts (e.g., `MCL` cash-settled vs. `CL` physically delivered — ensure micro rolls follow the earlier of `CL` FND or `MCL` LTD!).
3. Run the calendar verification command:
   ```bash
   cd backend && uv run python -c "
   from datetime import date, timedelta
   from macrosentiment.core.commodity import SPECS, held_contract, holidays_for_range, roll_date
   hol = holidays_for_range(2026, 2028)
   for root, spec in SPECS.items():
       seen = set()
       d = date(2026, 12, 1)
       for _ in range(365):
           y, m = held_contract(spec, d, hol=hol)
           if (y, m) not in seen:
               seen.add((y, m))
               print(f'{root} ({spec.exec_symbol(True)}): {y}-{m:02d} roll={roll_date(spec, y, m, hol=hol)}')
           d += timedelta(days=1)
   "
   ```
