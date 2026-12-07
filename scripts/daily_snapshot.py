#!/usr/bin/env python3
"""Read-only daily snapshot of the live MSA paper trader (for the trademonitor agent).

Run from the project's uv env WITHOUT syncing it (so the live trader's venv is never touched):

    cd ~/global-demise/backend && uv run --no-sync python ../scripts/daily_snapshot.py

Writes ~/msa_snapshots/<YYYY-MM-DD AEDT>/ with trades.csv, closed_trades.csv, positions.csv, pnl.csv,
summary.json, settings.json, live_run_tail.log and SCHEMA.md.

Safety:
  * SQLite is opened read-only (``file:...?mode=ro`` URI) with a busy timeout; nothing is written to data/.
  * Live state (positions, P&L, closed trades) comes from GET-only calls to the local API (127.0.0.1:8000).
  * settings.json is allowlisted; any key matching KEY|SECRET|TOKEN|PASSWORD is dropped.
  * The log tail is scrubbed of key/token-looking strings, and every output file is re-scanned before exit
    (exit code 2 and the folder is marked FAILED if anything secret-looking survives).
  * The live trader is never restarted, signalled or modified.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

AEDT = ZoneInfo("Australia/Melbourne")
PROJECT = Path(__file__).resolve().parents[1]
DATA = PROJECT / "data"
DEFAULT_DB = DATA / "macrosentiment_v32.sqlite3"
SENTINEL_DB = DATA / "sentinel.sqlite3"
SENTINEL_PID = DATA / "sentinel.pid"
LOG = PROJECT / "live_run.log"
API = "http://127.0.0.1:8000"
OUT_ROOT = Path.home() / "msa_snapshots"
BUSY_MS = 5000

SECRET_KEY_RE = re.compile(r"KEY|SECRET|TOKEN|PASSWORD", re.I)
SETTINGS_ALLOW = (
    "host", "port", "db_path", "world_db_path", "starting_equity", "active_roots", "selected_root",
    "prefer_micro", "sigma_target_ann", "book_risk_frac", "tbill_rate", "seed", "feed", "bar_interval_s",
    "live_poll_s", "live_stale_grace_min", "warmup_days", "autostart", "history_len", "conflicts_enabled",
    "conflict_trading_enabled", "conflict_weight",
)  # fmt: skip
ENV_ALLOW = {
    "MSA_HOST", "MSA_PORT", "MSA_DB_PATH", "MSA_WORLD_DB_PATH", "MSA_STARTING_EQUITY", "MSA_ACTIVE_ROOTS",
    "MSA_SELECTED_ROOT", "MSA_PREFER_MICRO", "MSA_SIGMA_TARGET", "MSA_BOOK_RISK_FRAC", "MSA_TBILL_RATE",
    "MSA_SEED", "MSA_FEED", "MSA_BAR_INTERVAL_S", "MSA_LIVE_POLL_S", "MSA_LIVE_STALE_GRACE_MIN",
    "MSA_WARMUP_DAYS", "MSA_AUTOSTART", "MSA_HISTORY_LEN", "MSA_CONFLICTS", "MSA_CONFLICT_TRADING",
    "MSA_CONFLICT_WEIGHT", "MSA_FRONTEND_DIST",
}  # fmt: skip

# Log scrubbing: key=value style secrets, bearer tokens, vendor-prefixed keys, long opaque strings.
SCRUB = [
    (re.compile(r"(?i)\b([A-Z0-9_\-]*(?:api[-_]?key|apikey|token|secret|password|passwd|access[-_]?key|"
                r"authorization|helius[A-Z0-9_\-]*)[\"']?\s*[:=]\s*[\"']?)([^\s\"'&,;)]+)"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\b(bearer\s+)([A-Za-z0-9._~+/=\-]{8,})"), r"\1[REDACTED]"),
    (re.compile(r"\b(?:sk|xai|ghp|gho|ghs|pk|rk|AKIA)[-_]?[A-Za-z0-9_\-]{16,}\b"), "[REDACTED]"),
    (re.compile(r"\b[A-Za-z0-9_\-]{32,}\b"), "[REDACTED-LONG]"),
]  # fmt: skip
LEAK_PATTERNS = [
    re.compile(r"(?i)helius[a-z0-9_\-]*\s*[:=]\s*(?!\[REDACTED)[^\s\"',]+"),
    re.compile(r"(?i)api[-_]?key\s*[:=]\s*(?!\[REDACTED)[^\s\"',]+"),
    re.compile(r"(?i)(token|secret|password)\s*[:=]\s*(?!\[REDACTED)[^\s\"',]{6,}"),
    re.compile(r"\b(?:sk|xai|ghp|gho|ghs)[-_][A-Za-z0-9_\-]{16,}\b"),
]


def scrub(text: str) -> str:
    for rx, rep in SCRUB:
        text = rx.sub(rep, text)
    return text


def to_aedt(ts: str | None) -> str:
    if not ts:
        return ""
    try:
        d = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if d.tzinfo is None:
        d = d.replace(tzinfo=UTC)
    return d.astimezone(AEDT).isoformat(timespec="seconds")


def ro_connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=BUSY_MS / 1000)
    con.execute(f"PRAGMA busy_timeout={BUSY_MS}")
    con.execute("PRAGMA query_only=ON")
    con.row_factory = sqlite3.Row
    return con


def api_get(path: str, timeout: float = 15.0):
    with urllib.request.urlopen(API + path, timeout=timeout) as r:  # GET only
        return json.loads(r.read().decode("utf-8"))


def sh(*args: str) -> str:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return ""


def live_process() -> dict:
    """PID serving :8000, its start time and allowlisted MSA_* env (values of secret-like keys never read out)."""
    info: dict = {"pid": None, "started_local": None, "msa_env": {}, "engine_processes": []}
    pids = sh("lsof", "-nP", "-iTCP:8000", "-sTCP:LISTEN", "-t").split()
    for line in sh("ps", "-axo", "pid=,lstart=,command=").splitlines():
        if "-m macrosentiment" in line and "uv run" not in line and "/bin/sh" not in line:
            parts = line.split()
            info["engine_processes"].append({"pid": int(parts[0]), "started": " ".join(parts[1:6])})
    if pids:
        pid = int(pids[0])
        info["pid"] = pid
        lst = sh("ps", "-o", "lstart=", "-p", str(pid)).strip()
        if lst:
            try:
                info["started_local"] = datetime.strptime(lst, "%a %b %d %H:%M:%S %Y").replace(tzinfo=AEDT)
            except ValueError:
                pass
        envline = sh("ps", "-E", "-ww", "-o", "command=", "-p", str(pid))
        for tok in envline.split():
            m = re.match(r"^(MSA_[A-Z0-9_]+)=(.*)$", tok)
            if m and m.group(1) in ENV_ALLOW and not SECRET_KEY_RE.search(m.group(1)):
                info["msa_env"][m.group(1)] = m.group(2)
    return info


def effective_settings(msa_env: dict[str, str]) -> dict:
    """Settings.from_env() evaluated against ONLY the live process's allowlisted MSA_* vars."""
    sys.path.insert(0, str(PROJECT / "backend" / "src"))
    from macrosentiment.config import Settings  # noqa: PLC0415  (read-only import; config has no side effects)

    saved = dict(os.environ)
    try:
        for k in list(os.environ):
            if k.startswith("MSA_") or k in ("EIA_API_KEY", "FRED_API_KEY"):
                del os.environ[k]
        os.environ.update(msa_env)
        s = Settings.from_env()
    finally:
        os.environ.clear()
        os.environ.update(saved)
    out = {}
    for k in SETTINGS_ALLOW:
        if SECRET_KEY_RE.search(k) or not hasattr(s, k):
            continue
        v = getattr(s, k)
        out[k] = str(v) if isinstance(v, Path) else (list(v) if isinstance(v, tuple) else v)
    return out


def makefile_run_env() -> dict[str, str]:
    """MSA_* defaults hard-coded in the Makefile's live targets (e.g. MSA_SIGMA_TARGET:-0.18)."""
    out: dict[str, str] = {}
    mk = PROJECT / "Makefile"
    if mk.exists():
        for k, v in re.findall(r"(MSA_[A-Z0-9_]+)=\$\$\{MSA_[A-Z0-9_]+:-([^}]*)\}", mk.read_text()):
            if k in ENV_ALLOW and not SECRET_KEY_RE.search(k):
                out.setdefault(k, v)
        for k, v in re.findall(r"\b(MSA_FEED)=(live)\b", mk.read_text()):
            out.setdefault(k, v)
    return out


def write_csv(path: Path, cols: list[str], rows: list[dict]) -> None:
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({c: ("" if r.get(c) is None else r.get(c)) for c in cols})


TRADE_COLS = ["fill_id", "run_id", "ts_utc", "ts_aedt", "symbol", "contract", "sleeve", "side", "qty", "price",
              "commission", "reason", "tag", "origin", "config_hash"]  # fmt: skip
CLOSED_COLS = ["id", "root", "exec_symbol", "contract", "sleeve", "hypothesis", "side", "qty", "entry_ts_utc",
               "entry_ts_aedt", "exit_ts_utc", "exit_ts_aedt", "entry_price", "exit_price", "gross_pnl", "fees",
               "net_pnl", "exit_reason"]  # fmt: skip
POS_COLS = ["id", "root", "exec_symbol", "contract", "sleeve", "hypothesis", "side", "qty", "point_value",
            "entry_price", "mark_price", "notional_usd", "unrealized_pnl", "stop_price", "target_price",
            "horizon_ts", "opened_at_utc", "opened_at_aedt", "open_stop_risk_usd", "trimmed_qty",
            "limit_locked"]  # fmt: skip
LEDGER_IDS = ["full_v32", "no_fear_twin", "no_trim_twin", "passive_roll", "tbill_cash", "fractional_shadow",
              "profile_active", "profile_patient", "whole_contract_realistic"]  # fmt: skip
PNL_COLS = ["source", "run_id", "ts_utc", "ts_aedt", "equity", "pnl_usd", "return_pct", "drawdown_pct"] + [
    f"ledger_{x}" for x in LEDGER_IDS
]

SCHEMA_MD = """# MSA daily snapshot — file and column reference

Folder: `~/msa_snapshots/<YYYY-MM-DD>/` (date = Australia/Melbourne date of the snapshot run).
Produced read-only by `scripts/daily_snapshot.py`. Times: `*_utc` = ISO-8601 UTC, `*_aedt` = Australia/Melbourne.
Money is USD. Quantities are in exec contracts (micros when `prefer_micro` is true: MCL = 1/10 CL, MGC = 1/10 GC).

## trades.csv — persistent fill ledger (SQLite `fills`, all runs)
| column | meaning |
|---|---|
| fill_id | row id in the `fills` table |
| run_id | engine run that recorded the fill (a new run starts at each trader restart) |
| ts_utc / ts_aedt | fill time (market time) |
| symbol | exec symbol traded (e.g. MCL, MGC) |
| contract | contract month as stored by the engine (e.g. CLF27; micro months match) |
| sleeve | `direction` (core book) or tactical sleeve id |
| side | BUY if qty > 0, SELL if qty < 0 |
| qty | signed contracts filled |
| price | fill price (quote units) |
| commission | fees charged for the fill (USD) |
| reason | engine reason (rebalance, roll, stop, trim, flatten…) |
| tag | hypothesis / ledger tag |
| origin | provenance: `live` (post-warm-up paper session), `replay` (warm-up replay), empty = row predates tagging |
| config_hash | effective-config hash in force when the row was written (matches `runs.config.config_hash`) |

## closed_trades.csv — closed round trips held in the live engine (GET /api/trades, last 500)
id, root, exec_symbol, contract, sleeve, hypothesis, side (LONG/SHORT), qty, entry_ts_utc, entry_ts_aedt,
exit_ts_utc, exit_ts_aedt, entry_price, exit_price, gross_pnl, fees, net_pnl (= gross − fees), exit_reason.

## positions.csv — open positions now (GET /api/state → portfolio.positions)
| column | meaning |
|---|---|
| id | position id (`sleeve:root`) |
| root / exec_symbol / contract | market, traded symbol, held contract month |
| sleeve / hypothesis | sleeve and hypothesis that opened it |
| side / qty | LONG/SHORT and signed contracts |
| point_value | USD per 1.0 price move per contract (exec contract) |
| entry_price / mark_price | average entry and current mark |
| notional_usd | abs(qty) × mark × point_value |
| unrealized_pnl | open P&L (USD) |
| stop_price / target_price / horizon_ts | protective stop, optional target, optional time exit |
| opened_at_utc / opened_at_aedt | open time |
| open_stop_risk_usd | USD lost if the stop fills |
| trimmed_qty | contracts trimmed by overlays |
| limit_locked | true if the market is limit-locked |
A header-only file means no open positions.

## pnl.csv — equity / P&L history
Rows with `source=db_equity` come from SQLite `equity` for the run that is serving the API (`run_id`);
the final row `source=api_live` is the live portfolio at snapshot time.
| column | meaning |
|---|---|
| source | db_equity or api_live |
| run_id | engine run |
| ts_utc / ts_aedt | mark time (market time; warm-up rows replay recent history point-in-time) |
| equity | core book (full v3.2) equity |
| pnl_usd | equity − starting_equity |
| return_pct | pnl_usd / starting_equity × 100 |
| drawdown_pct | (equity / running peak − 1) × 100 |
| ledger_* | equity of each parallel validation ledger: full_v32, no_fear_twin, no_trim_twin, passive_roll, tbill_cash, fractional_shadow, profile_active, profile_patient (strategy-profile shadows; blank before the profiles deploy), whole_contract_realistic (whole-contract shadow with realistic costs; blank before it deployed) |

## summary.json
snapshot_time_utc/aedt, market_time_utc/aedt, engine status/feed, live_run_id, equity, cash, starting_equity,
realized_pnl, unrealized_pnl, total_pnl, return_pct, open_positions (count + list), fills (live run / all runs),
closed_trades, cumulative fees / roll costs / T-bill interest, breaker state, ledgers, per-active-market targets
(target lots, fractional target, binding cap, session open), markets_open, engine_processes, caveats.

## settings.json
`effective_settings`: allowlisted `Settings` values evaluated with the live process's MSA_* env.
`live_process_msa_env`: allowlisted MSA_* vars of the process serving :8000. `makefile_run_defaults`: MSA_*
defaults in the Makefile live targets. Keys matching KEY|SECRET|TOKEN|PASSWORD are never written.

## sentinel_effectiveness.csv — MSA-Sentinel P1 lenses, latest analysis batch
Read-only from `data/sentinel.sqlite3`.
| column | meaning |
|---|---|
| batch_utc / batch_aedt | when Sentinel ran the analysis |
| lens | `calibration` (Brier of the outlook ForecastLog), `ledger` (book vs tbill_cash), `attribution:*` |
| book | `outlook:1d`/`5d`/`all`, a ledger id (full_v32 … tbill_cash) or `live` |
| window_start_utc / window_end_utc | data window used |
| n_obs | scored forecasts or equity marks used |
| total_return | book return over the window (fraction) |
| excess_vs_tbill / beats_tbill | total_return minus the tbill_cash ledger's return over the same marks; 1 if > 0 |
| sharpe / sortino / calmar / max_dd | annualised (252) on mark-to-mark returns |
| hit_rate | share of positive non-zero returns (ledgers) or direction hit-rate (calibration) |
| brier | Brier score of P(up) vs realised sign (calibration rows; 0.25 = coin flip) |
| detail_json | numeric detail (BSS vs coin/climatology, reliability/resolution, attribution buckets) |

## sentinel_hypotheses.csv — MSA-Sentinel P2 pre-registered hypotheses (latest version of each)
| column | meaning |
|---|---|
| hyp_id / version / status | open (queued), testing (≤ 4), falsified, recommended (marked only), ambiguous |
| target | `outlook` (ForecastLog re-score) or `replay` (offline fractional shadow book on archived bars) |
| primary_metric / primary_threshold | locked at registration in the append-only trials registry |
| trial_no / global_trial_counter_M | registry row; M = Sentinel + engine trials, feeds the deflated Sharpe |
| last_decision_outcome / last_decision_utc | PROMOTE / EXTEND / FALSIFY / AMBIGUOUS of the last review |
| maturity_pass / n_periods / trading_days | maturity gate (replay: ≥60 days & ≥200 decisions; outlook: ≥30 calls) |
| primary_pass / paired_psr / beats_champion / beats_tbill_cash | pre-registered primary gate |
| deflated_sharpe / dsr_sr / dsr_sr0 | DSR (Bailey & López de Prado) and its per-period SR and SR₀ benchmark |
| walk_forward_windows / bh_pass | sub-windows (of 4) with positive paired mean; Benjamini–Hochberg FDR result |

## sentinel_health.json
Sentinel PID/running, row counts per table, last observation (engine up, feed, breaker, market time) and its age,
engine-down observations in 24 h, per-feed status of the last pass, last breaker mark, latest CUSUM per series
(S⁺/S⁻, h, alarm), trial counter, hypothesis statuses, `recommended` list, recent interrupts, and
`applied_mutations` (always 0: Sentinel has no Applier).

## live_run_tail.log
Last 500 lines of `live_run.log`, scrubbed: key/token/secret/password values, bearer tokens, vendor-prefixed keys
and any opaque string of 32+ characters are replaced by `[REDACTED]` / `[REDACTED-LONG]`.
"""


EFF_COLS = ["batch_utc", "batch_aedt", "lens", "book", "window_start_utc", "window_end_utc", "n_obs", "total_return",
            "excess_vs_tbill", "beats_tbill", "sharpe", "sortino", "calmar", "max_dd", "hit_rate", "brier",
            "detail_json"]  # fmt: skip
HYP_COLS = ["hyp_id", "version", "status", "target", "origin", "primary_metric", "primary_threshold", "trial_no",
            "global_trial_counter_M", "created_utc", "last_decision_outcome", "last_decision_utc", "maturity_pass",
            "n_periods", "trading_days", "primary_pass", "paired_psr", "beats_champion", "beats_tbill_cash",
            "deflated_sharpe", "dsr_sr", "dsr_sr0", "walk_forward_windows", "bh_pass"]  # fmt: skip


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def export_sentinel(tmp: Path, now_utc: datetime, engine_trials: int, caveats: list[str]) -> None:
    """sentinel_effectiveness.csv (latest analysis batch), sentinel_hypotheses.csv (trial counter, DSR, status)
    and sentinel_health.json, all read from data/sentinel.sqlite3 with a mode=ro connection."""
    pid = None
    if SENTINEL_PID.exists():
        try:
            pid = int(SENTINEL_PID.read_text().strip())
        except ValueError:
            pid = None
    health: dict = {"snapshot_time_utc": now_utc.isoformat(timespec="seconds"), "sentinel_pid": pid,
                    "sentinel_running": _pid_alive(pid), "store": "data/sentinel.sqlite3"}  # fmt: skip
    if not SENTINEL_DB.exists():
        caveats.append("Sentinel store not found; sentinel_* files are empty.")
        write_csv(tmp / "sentinel_effectiveness.csv", EFF_COLS, [])
        write_csv(tmp / "sentinel_hypotheses.csv", HYP_COLS, [])
        (tmp / "sentinel_health.json").write_text(json.dumps(health, indent=2) + "\n")
        return
    con = ro_connect(SENTINEL_DB)
    try:
        q = lambda sql, a=(): [dict(r) for r in con.execute(sql, a)]  # noqa: E731
        batch = (q("SELECT MAX(batch) b FROM effectiveness_snapshots")[0] or {}).get("b")
        eff = []
        for r in q("SELECT * FROM effectiveness_snapshots WHERE batch=? ORDER BY id", (batch,)) if batch else []:
            eff.append({"batch_utc": r["batch"], "batch_aedt": to_aedt(r["batch"]), "lens": r["lens"],
                        "book": r["book"],
                        "window_start_utc": r["window_start"], "window_end_utc": r["window_end"], "n_obs": r["n_obs"],
                        "total_return": r["total_return"], "excess_vs_tbill": r["excess_vs_tbill"],
                        "beats_tbill": r["beats_tbill"], "sharpe": r["sharpe"], "sortino": r["sortino"],
                        "calmar": r["calmar"], "max_dd": r["max_dd"], "hit_rate": r["hit_rate"], "brier": r["brier"],
                        "detail_json": scrub(r["extra_json"] or "{}")})  # fmt: skip
        write_csv(tmp / "sentinel_effectiveness.csv", EFF_COLS, eff)

        n_trials = q("SELECT COUNT(*) n FROM trials_registry")[0]["n"]
        m_global = n_trials + engine_trials
        hyps = q("SELECT h.* FROM hypotheses h JOIN (SELECT hyp_id, MAX(version) v FROM hypotheses GROUP BY hyp_id) m "
                 "ON h.hyp_id=m.hyp_id AND h.version=m.v ORDER BY h.trial_no")  # fmt: skip
        trials = {r["trial_no"]: r for r in q("SELECT * FROM trials_registry")}
        hrows = []
        for h in hyps:
            d = q("SELECT outcome, ts, gate_report_json FROM decisions WHERE exp_id=? ORDER BY id DESC LIMIT 1",
                  (f"exp-{h['hyp_id']}",))  # fmt: skip
            g = json.loads(d[0]["gate_report_json"]) if d else {}
            t = trials.get(h["trial_no"], {})
            hrows.append({
                "hyp_id": h["hyp_id"], "version": h["version"], "status": h["status"], "target": h["target"],
                "origin": h["origin"], "primary_metric": t.get("metric"), "primary_threshold": t.get("threshold"),
                "trial_no": h["trial_no"], "global_trial_counter_M": m_global, "created_utc": h["created_ts"],
                "last_decision_outcome": d[0]["outcome"] if d else "", "last_decision_utc": d[0]["ts"] if d else "",
                "maturity_pass": (g.get("maturity") or {}).get("pass"),
                "n_periods": (g.get("maturity") or {}).get("n_periods"),
                "trading_days": (g.get("maturity") or {}).get("trading_days"),
                "primary_pass": (g.get("primary") or {}).get("pass"),
                "paired_psr": (g.get("primary") or {}).get("paired_psr"),
                "beats_champion": (g.get("primary") or {}).get("beats_champion"),
                "beats_tbill_cash": (g.get("primary") or {}).get("beats_tbill_cash"),
                "deflated_sharpe": (g.get("dsr") or {}).get("dsr"), "dsr_sr": (g.get("dsr") or {}).get("sr"),
                "dsr_sr0": (g.get("dsr") or {}).get("sr0"),
                "walk_forward_windows": (g.get("walk_forward") or {}).get("windows_passed"),
                "bh_pass": (g.get("bh_fdr") or {}).get("pass"),
            })  # fmt: skip
        write_csv(tmp / "sentinel_hypotheses.csv", HYP_COLS, hrows)

        tables = ("telemetry", "feed_health", "breaker_marks", "equity_marks", "market_bars", "external_refs",
                  "effectiveness_snapshots", "drift_checks", "trials_registry", "hypotheses", "experiments",
                  "decisions", "interrupts", "audit_log", "mutations")  # fmt: skip
        last = q("SELECT available_ts, engine_up, feed_mode, breaker_state, bars_processed, market_time "
                 "FROM telemetry ORDER BY id DESC LIMIT 1")  # fmt: skip
        last_avail = last[0]["available_ts"] if last else None
        feeds = q("SELECT source, kind, status, staleness_min FROM feed_health WHERE available_ts = "
                  "(SELECT MAX(available_ts) FROM feed_health WHERE kind IN ('provider','root_bar'))")  # fmt: skip
        drift_batch = (q("SELECT MAX(batch) b FROM drift_checks")[0] or {}).get("b")
        health.update({
            "row_counts": {t: q(f"SELECT COUNT(*) n FROM {t}")[0]["n"] for t in tables},
            "observations_today": q("SELECT COUNT(*) n FROM telemetry WHERE available_ts >= ?",
                                    (now_utc.strftime("%Y-%m-%d"),))[0]["n"],
            "last_observation": dict(last[0], available_aedt=to_aedt(last_avail)) if last else None,
            "observation_age_min": round((now_utc - datetime.fromisoformat(last_avail)).total_seconds() / 60, 1)
            if last_avail else None,
            "engine_down_observations_24h": q("SELECT COUNT(*) n FROM telemetry WHERE engine_up=0 AND "
                                              "available_ts >= datetime('now','-1 day')")[0]["n"],
            "feed_status_last_pass": {r["source"]: r["status"] for r in feeds},
            "last_breaker": (q("SELECT state, risk_scale, dd_20d, dd_hwm FROM breaker_marks ORDER BY id DESC LIMIT 1")
                             or [None])[0],
            "last_analysis_batch_utc": batch, "last_analysis_batch_aedt": to_aedt(batch),
            "cusum": q("SELECT series, n, s_pos, s_neg, h, alarm, alarm_index FROM drift_checks WHERE batch=?",
                       (drift_batch,)) if drift_batch else [],
            "trial_counter": {"sentinel_trials": n_trials, "engine_trials": engine_trials, "global_M": m_global},
            "hypothesis_status": {h["hyp_id"]: h["status"] for h in hyps},
            "recommended": [h["hyp_id"] for h in hyps if h["status"] == "recommended"],
            "recent_interrupts": q("SELECT available_ts, kind, severity, source FROM interrupts "
                                   "ORDER BY id DESC LIMIT 10"),
            "applied_mutations": q("SELECT COUNT(*) n FROM mutations")[0]["n"],
        })  # fmt: skip
        if not health["sentinel_running"]:
            caveats.append("Sentinel process is not running (store exported as of its last pass).")
    finally:
        con.close()
    (tmp / "sentinel_health.json").write_text(json.dumps(health, indent=2, default=str) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out-root", type=Path, default=OUT_ROOT)
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument(
        "--origin", choices=("all", "live", "replay", "untagged"), default="all",
        help="filter fills/equity rows by provenance tag (live = post-warm-up paper session; replay = warm-up replay; "
        "untagged = rows written before tagging existed). Default: all (previous behaviour).",
    )
    args = ap.parse_args()

    now_utc = datetime.now(UTC)
    now_aedt = now_utc.astimezone(AEDT)
    day = now_aedt.strftime("%Y-%m-%d")
    final = args.out_root / day
    tmp = args.out_root / f".{day}.partial"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    caveats: list[str] = []

    # ---- live API (GET only) --------------------------------------------------------------
    state = api_get("/api/state")
    closed = api_get("/api/trades?limit=500")
    portfolio = state.get("portfolio", {})
    engine = state.get("engine", {})
    proc = live_process()

    # ---- SQLite (read-only) ---------------------------------------------------------------
    con = ro_connect(args.db)
    runs = [dict(r) for r in con.execute("SELECT id, started_at FROM runs ORDER BY id")]
    live_run = runs[-1]["id"] if runs else None
    if proc.get("started_local") and runs:
        st = proc["started_local"].astimezone(UTC)
        cands = [r for r in runs if datetime.fromisoformat(r["started_at"].replace("Z", "+00:00")) >= st]
        if cands:
            live_run = cands[0]["id"]
    fills = [dict(r) for r in con.execute("SELECT * FROM fills ORDER BY ts, id")]
    eq_cols = {r[1] for r in con.execute("PRAGMA table_info(equity)")}
    eq_sel = "run_id, ts, equity, ledgers" + (", origin" if "origin" in eq_cols else "")
    eq_rows = [
        dict(r) for r in con.execute(f"SELECT {eq_sel} FROM equity WHERE run_id=? ORDER BY ts", (live_run,))
    ]
    if args.origin != "all":  # rows with a NULL/absent origin predate tagging
        want = None if args.origin == "untagged" else args.origin
        fills = [f for f in fills if f.get("origin") == want]
        eq_rows = [e for e in eq_rows if e.get("origin") == want]
        caveats.append(f"--origin {args.origin}: fills/equity rows filtered by provenance tag.")
    con.close()

    # trades.csv
    trows = [
        {
            "fill_id": f["id"], "run_id": f["run_id"], "ts_utc": f["ts"], "ts_aedt": to_aedt(f["ts"]),
            "symbol": f["symbol"], "contract": f.get("contract", ""), "sleeve": f.get("sleeve", ""),
            "side": "BUY" if f["qty"] > 0 else "SELL", "qty": f["qty"], "price": f["price"],
            "commission": f["commission"], "reason": f["reason"], "tag": f["tag"],
            "origin": f.get("origin") or "", "config_hash": f.get("config_hash") or "",
        }
        for f in fills
    ]  # fmt: skip
    write_csv(tmp / "trades.csv", TRADE_COLS, trows)

    # closed_trades.csv
    crow = []
    for t in closed:
        t = dict(t)
        t["entry_ts_utc"], t["exit_ts_utc"] = t.get("entry_ts"), t.get("exit_ts")
        t["entry_ts_aedt"], t["exit_ts_aedt"] = to_aedt(t.get("entry_ts")), to_aedt(t.get("exit_ts"))
        crow.append(t)
    write_csv(tmp / "closed_trades.csv", CLOSED_COLS, crow)

    # positions.csv
    prow = []
    for p in portfolio.get("positions", []):
        p = dict(p)
        p["opened_at_utc"], p["opened_at_aedt"] = p.get("opened_at"), to_aedt(p.get("opened_at"))
        prow.append(p)
    write_csv(tmp / "positions.csv", POS_COLS, prow)

    # pnl.csv
    start_eq = float(portfolio.get("starting_equity") or 250_000.0)
    peak = -float("inf")
    pnl_rows = []

    def pnl_row(source: str, run_id, ts: str, eq: float, ledgers: dict) -> dict:
        nonlocal peak
        peak = max(peak, eq)
        r = {
            "source": source, "run_id": run_id, "ts_utc": ts, "ts_aedt": to_aedt(ts), "equity": round(eq, 2),
            "pnl_usd": round(eq - start_eq, 2), "return_pct": round((eq / start_eq - 1) * 100, 4),
            "drawdown_pct": round((eq / peak - 1) * 100, 4) if peak > 0 else 0.0,
        }  # fmt: skip
        for lid in LEDGER_IDS:
            v = ledgers.get(lid)
            r[f"ledger_{lid}"] = round(float(v), 2) if v is not None else None
        return r

    for e in eq_rows:
        try:
            led = json.loads(e.get("ledgers") or "{}")
        except json.JSONDecodeError:
            led = {}
        pnl_rows.append(pnl_row("db_equity", e["run_id"], e["ts"], float(e["equity"]), led))
    live_led = {lg["id"]: lg["equity"] for lg in portfolio.get("ledgers", []) if "id" in lg}
    pnl_rows.append(pnl_row("api_live", live_run, now_utc.isoformat(timespec="seconds"),
                            float(portfolio.get("equity", 0.0)), live_led))  # fmt: skip
    write_csv(tmp / "pnl.csv", PNL_COLS, pnl_rows)

    # ---- summary.json ---------------------------------------------------------------------
    comms = state.get("commodities", {})
    markets_open = sorted(r for r, c in comms.items() if c.get("session_open"))
    active = engine.get("active_roots", [])
    targets = {
        r: {
            "exec_symbol": comms[r].get("exec_symbol"), "held_contracts": comms[r].get("held_contracts"),
            "target_contracts": comms[r].get("target_contracts"),
            "fractional_target": comms[r].get("fractional_target"),
            "fractional_target_full": comms[r].get("fractional_target_full"),
            "binding_cap": comms[r].get("binding_cap"), "regime": (comms[r].get("regime") or {}).get("state"),
            "session_open": comms[r].get("session_open"), "min_equity_one_lot": comms[r].get("min_equity_one_lot"),
        }
        for r in active if r in comms
    }  # fmt: skip
    live_fills = [f for f in fills if f["run_id"] == live_run]
    if not fills:
        caveats.append("No fills recorded yet in the persistent ledger (trades.csv is header-only).")
    if not markets_open:
        caveats.append("All tracked futures sessions are closed at snapshot time (weekend/holiday): prices are last marks.")
    if not portfolio.get("positions"):
        caveats.append("No open positions.")
    if len(proc["engine_processes"]) > 1:
        caveats.append(
            f"{len(proc['engine_processes'])} engine processes are running against the project; only PID "
            f"{proc['pid']} serves the API on :8000. Snapshot uses that process's run ({live_run})."
        )
    summary = {
        "snapshot_time_utc": now_utc.isoformat(timespec="seconds"),
        "snapshot_time_aedt": now_aedt.isoformat(timespec="seconds"),
        "market_time_utc": engine.get("market_time"),
        "market_time_aedt": to_aedt(engine.get("market_time")),
        "engine_status": engine.get("status"), "feed": engine.get("feed"), "mode": engine.get("mode"),
        "spec_version": engine.get("spec_version"), "prefer_micro": engine.get("prefer_micro"),
        "active_roots": active, "live_run_id": live_run, "api_pid": proc["pid"],
        "equity": portfolio.get("equity"), "cash": portfolio.get("cash"),
        "starting_equity": start_eq, "realized_pnl": portfolio.get("realized_pnl"),
        "unrealized_pnl": portfolio.get("unrealized_pnl"),
        "total_pnl": round(float(portfolio.get("equity", start_eq)) - start_eq, 2),
        "return_pct": round((float(portfolio.get("equity", start_eq)) / start_eq - 1) * 100, 4),
        "open_positions_count": len(portfolio.get("positions", [])),
        "open_positions": [
            {k: p.get(k) for k in ("root", "exec_symbol", "contract", "side", "qty", "unrealized_pnl")}
            for p in portfolio.get("positions", [])
        ],
        "fills_live_run": len(live_fills), "fills_all_runs": len(fills), "closed_trades": len(closed),
        "trade_count": len(fills),
        "cumulative_fees": portfolio.get("cumulative_fees"),
        "cumulative_roll_costs": portfolio.get("cumulative_roll_costs"),
        "cumulative_tbill_interest": portfolio.get("cumulative_tbill_interest"),
        "gross_notional": portfolio.get("gross_notional"),
        "breaker": {k: state.get("breaker", {}).get(k) for k in ("state", "risk_scale", "hwm", "dd_20d", "dd_hwm", "daily_stopped")},
        "ledgers": portfolio.get("ledgers", []),
        "targets": targets, "markets_open": markets_open,
        "engine_processes": proc["engine_processes"],
        "caveats": caveats,
        "files": ["trades.csv", "closed_trades.csv", "positions.csv", "pnl.csv", "summary.json", "settings.json",
                  "live_run_tail.log", "SCHEMA.md", "sentinel_effectiveness.csv", "sentinel_hypotheses.csv",
                  "sentinel_health.json"],
    }  # fmt: skip
    (tmp / "summary.json").write_text(json.dumps(summary, indent=2, default=str) + "\n")

    # ---- settings.json --------------------------------------------------------------------
    settings = {
        "effective_settings": effective_settings(proc["msa_env"]),
        "live_process_msa_env": proc["msa_env"],
        "makefile_run_defaults": makefile_run_env(),
        "api_auth_required": engine.get("auth_required"),
        "note": "Allowlisted fields only; keys matching KEY|SECRET|TOKEN|PASSWORD are never exported.",
    }
    settings = {k: v for k, v in settings.items() if not SECRET_KEY_RE.search(k)}
    (tmp / "settings.json").write_text(json.dumps(settings, indent=2, default=str) + "\n")

    # ---- live_run_tail.log ----------------------------------------------------------------
    if LOG.exists():
        with LOG.open("r", errors="replace") as f:
            lines = f.readlines()[-500:]
        (tmp / "live_run_tail.log").write_text(scrub("".join(lines)))
    else:
        (tmp / "live_run_tail.log").write_text("(live_run.log not found)\n")
        caveats.append("live_run.log not found.")

    # ---- MSA-Sentinel exports (read-only on data/sentinel.sqlite3) ---------------------------
    export_sentinel(tmp, now_utc, int(engine.get("trials_count") or 0), caveats)
    if caveats:  # re-write summary so Sentinel caveats are included
        summary["caveats"] = caveats
        (tmp / "summary.json").write_text(json.dumps(summary, indent=2, default=str) + "\n")

    (tmp / "SCHEMA.md").write_text(SCHEMA_MD)

    # ---- leak check: patterns + exact values of secret-like env vars in THIS process ----------
    secret_vals = [v for k, v in os.environ.items() if SECRET_KEY_RE.search(k) and len(v) >= 8]
    leaks = []
    for p in sorted(tmp.iterdir()):
        txt = p.read_text(errors="replace")
        if any(rx.search(txt) for rx in LEAK_PATTERNS) or any(v in txt for v in secret_vals):
            leaks.append(p.name)
    if leaks:
        (tmp / "FAILED_SECRET_CHECK").write_text("secret-looking content in: " + ", ".join(leaks) + "\n")
        print(f"ERROR: secret-looking content in {leaks}; snapshot left at {tmp}", file=sys.stderr)
        return 2

    if final.exists():  # never silently overwrite an earlier snapshot from the same day
        final.rename(args.out_root / f"{day}.bak-{now_aedt.strftime('%H%M%S')}")
    tmp.rename(final)
    print(f"snapshot written: {final}")
    print(json.dumps({k: summary[k] for k in ("equity", "total_pnl", "open_positions_count", "trade_count",
                                              "closed_trades", "live_run_id", "caveats")}, indent=1))  # fmt: skip
    return 0


if __name__ == "__main__":
    sys.exit(main())
