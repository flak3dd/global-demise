#!/usr/bin/env python3
"""Read-only background watchdog for the global-demise trading system.

Hard invariants:
  1. Never trades, signals processes, or opens network connections.
  2. Never edits the repository (any optional --state-file / --alert-log inside
     the repository root is structurally rejected with PermissionError).
  3. Never imports or executes repository code (100% Python stdlib only).
  4. Reads text files only (*.log, *.json, *.csv, *.pid), recomputes the
     accounting, risk, calibration, and ablation maths from scratch, and alerts
     when an invariant breaks or state changes.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import hashlib
import json
import math
import re
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from collections import Counter, deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

UTC = timezone.utc  # noqa: UP017 (keeps macOS system Python 3.9 compatibility)

DEFAULT_REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SENTINEL_LOG = DEFAULT_REPO_ROOT / "sentinel_run.log"
DEFAULT_BACKEND_LOG = DEFAULT_REPO_ROOT / "backend_live_run.log"
DEFAULT_DATA_DIR = DEFAULT_REPO_ROOT / "data"
DEFAULT_SNAPSHOTS_DIR = Path.home() / "msa_snapshots"

# Known CME / CBOT quote-point multipliers (USD per 1.0 price unit per contract)
# Used to independently audit closed_trades.csv gross P&L from entry/exit prices.
EXEC_POINT_VALUES: dict[str, float] = {
    "MCL": 100.0,
    "CL": 1_000.0,
    "MGC": 10.0,
    "GC": 100.0,
    "NG": 10_000.0,
    "QG": 2_500.0,
    "SIL": 1_000.0,
    "SI": 5_000.0,
    "MHG": 2_500.0,
    "HG": 25_000.0,
    "ZC": 50.0,   # 5,000 bu quoted in cents/bu -> $50 per 1.0 cent
    "ZS": 50.0,   # 5,000 bu quoted in cents/bu -> $50 per 1.0 cent
    "ZW": 50.0,   # 5,000 bu quoted in cents/bu -> $50 per 1.0 cent
}

MAX_GROSS_LEVERAGE_CAP = 3.0  # README §Strategy profiles: gross-notional <= 3x equity cap never changes
COIN_FLIP_BRIER = 0.25

# ---- Regex patterns ---------------------------------------------------------------------------

SENTINEL_OK_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d+)\s+"
    r"(?P<level>\w+)\s+sentinel:\s+(?P<kind>observe|reference|analyse|lab)\s+ok\s+in\s+"
    r"(?P<dur>[\d.]+)s:\s+(?P<payload>\{.*)\s*$"
)
SENTINEL_START_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d+)\s+INFO\s+sentinel:\s+"
    r"sentinel\s+(?P<version>\S+)\s+starting\s+pid=(?P<pid>\d+)"
)
SENTINEL_STOP_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d+)\s+INFO\s+sentinel:\s+"
    r"(?:signal\s+\d+:\s+stopping|sentinel\s+stopped\b)"
)
SENTINEL_REF_ERR_RE = re.compile(r"sentinel\.referencer:\s+ref\s+(?P<sym>[A-Z0-9_]+)\s+unavailable")
SENTINEL_WARN_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d+\s+WARNING\b")

HTTP_ACCESS_RE = re.compile(
    r'"(?P<method>GET|POST|PUT|DELETE|PATCH|OPTIONS|HEAD)\s+(?P<path>\S+)\s+HTTP/[\d.]+"\s+'
    r"(?P<status>[1-5]\d{2})\b"
)
WS_ACCEPT_RE = re.compile(r'"WebSocket\s+/ws[^"]*"\s+\[accepted\]')
SERVER_START_RE = re.compile(r"Started server process \[(?P<pid>\d+)\]")
SERVER_STOP_RE = re.compile(r"Finished server process \[(?P<pid>\d+)\]")
RELAUNCH_RE = re.compile(r"^===\s*relaunch\s+(?P<info>.+?)\s*===$")

RESTORE_BREAKER_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d+).*state restore:\s+breaker restored:\s+"
    r"(?P<state>[a-zA-Z0-9_]+)\s+\(hwm\s+(?P<hwm>[\d.]+),\s+daily_stopped=(?P<stopped>True|False)\)"
)
RESTORE_LOCKS_RE = re.compile(
    r"state restore:\s+episode locks restored:\s+(?P<consumed>\d+)\s+consumed,\s+(?P<cooldowns>\d+)\s+cooldowns"
)
RESTORE_HYP_RE = re.compile(r"state restore:\s+hypothesis\s+(?P<hyp>[A-Za-z0-9_\-]+)\s+stays disabled")
RESTORE_REGIME_RE = re.compile(
    r"state restore:\s+(?P<root>[A-Z]{2,4})\s+regime restored:\s+(?P<regime>[a-zA-Z0-9_]+)"
)
RESTORE_BOOK_RE = re.compile(
    r"state restore:\s+paper book restored:\s+(?P<positions>\d+)\s+open position\(s\),\s+cash\s+(?P<cash>[\d,.\-]+)"
)

ERROR_LINE_RE = re.compile(r"\b(ERROR|CRITICAL|Traceback|Exception)\b")
WARN_LINE_RE = re.compile(r"\bWARNING\b")

BENIGN_PROBE_PREFIXES = ("/v1/models", "/favicon.ico", "/robots.txt", "/.well-known")

# Secret scrubbing rules (aligned with daily_snapshot.py safety standards)
SECRET_SCRUB_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\b(bearer\s+)([A-Za-z0-9._~+/=\-]{8,})"), r"\1[REDACTED]"),
    (
        re.compile(
            r"(?i)\b([A-Z0-9_\-]*(?:api[-_]?key|apikey|token|secret|password|passwd|"
            r"access[-_]?key|authorization|helius[A-Z0-9_\-]*)[\"']?\s*[:=]\s*(?:bearer\s+)?[\"']?)"
            r"(?!\[REDACTED\])([^\s\"'&,;)]+)"
        ),
        r"\1[REDACTED]",
    ),
    (re.compile(r"\b(?:sk|xai|ghp|gho|ghs|pk|rk|AKIA)[-_]?[A-Za-z0-9_\-]{16,}\b"), "[REDACTED]"),
)


# ---- Guardrails & helpers ---------------------------------------------------------------------


def scrub_secrets(text: str) -> str:
    """Mask tokens, API keys, and bearer credentials before emitting text."""
    for rx, repl in SECRET_SCRUB_RULES:
        text = rx.sub(repl, text)
    return text


def assert_outside_repo(target: Path, repo_root: Path = DEFAULT_REPO_ROOT) -> Path:
    """Guarantee watchdog never writes any file inside the repository root."""
    resolved_target = target.expanduser().resolve()
    resolved_repo = repo_root.expanduser().resolve()
    if resolved_target == resolved_repo or resolved_repo in resolved_target.parents:
        raise PermissionError(
            f"Read-only watchdog refuses to write inside repository ({resolved_repo}): {resolved_target}"
        )
    return resolved_target


def parse_log_ts(ts_raw: str | None) -> datetime | None:
    """Parse 'YYYY-MM-DD HH:MM:SS,mmm' in local system timezone."""
    if not ts_raw:
        return None
    try:
        local_tz = datetime.now().astimezone().tzinfo
        dt = datetime.strptime(ts_raw.strip(), "%Y-%m-%d %H:%M:%S,%f")
        return dt.replace(tzinfo=local_tz)
    except ValueError:
        return None


def parse_iso_ts(ts_raw: str | None) -> datetime | None:
    if not ts_raw:
        return None
    try:
        dt = datetime.fromisoformat(ts_raw.strip().replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


# ---- Truncated-JSON salvage parser ------------------------------------------------------------

_SCALAR_NUM_KEY_RE = (
    r'"(?P<key>brier|n|telemetry_id|bars_added|marks_added|internal|etf)"\s*:\s*'
    r"(?P<val>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|null)(?=\s*[,}])"
)
_SCALAR_BOOL_KEY_RE = r'"(?P<key>engine_up)"\s*:\s*(?P<val>true|false)(?=\s*[,}])'
_LIST_KEY_RE = (
    r'"(?P<key>cusum_alarms|interrupts|divergent|registered|opened)"\s*:\s*(?P<val>\[[^\]]*\])'
)
_NESTED_DICT_OPEN_RE = re.compile(r'"(?P<dict_key>ledgers|decisions)"\s*:\s*\{(?P<body>.*)')
# Require trailing comma or closing brace so a half-truncated float like `"profile_patient": 0…`
# is NEVER misread as 0.0.
_KV_COMPLETE_RE = re.compile(
    r'"(?P<k>[^"]+)"\s*:\s*'
    r'(?P<v>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|"(?:[^"\\]|\\.)*"|true|false|null)\s*(?=[,}])'
)


def parse_possibly_truncated_json(raw: str) -> tuple[dict[str, Any] | None, bool]:
    """Parse a JSON object from sentinel_run.log, salvaging complete fields if truncated with '…'."""
    s = raw.strip()
    if not s.startswith("{"):
        return None, False

    explicitly_truncated = s.endswith("…") or s.endswith("...")
    if not explicitly_truncated:
        try:
            parsed = json.loads(s)
            if isinstance(parsed, dict):
                return parsed, False
        except json.JSONDecodeError:
            pass

    body = s.rstrip("…").rstrip(".")
    salvaged: dict[str, Any] = {}

    for m in re.finditer(_SCALAR_BOOL_KEY_RE, body):
        salvaged[m.group("key")] = m.group("val") == "true"

    for m in re.finditer(_SCALAR_NUM_KEY_RE, body):
        key, raw_val = m.group("key"), m.group("val")
        if raw_val == "null":
            salvaged[key] = None
        elif "." in raw_val or "e" in raw_val.lower():
            salvaged[key] = float(raw_val)
        else:
            salvaged[key] = int(raw_val)

    for m in re.finditer(_LIST_KEY_RE, body):
        try:
            arr = json.loads(m.group("val"))
            if isinstance(arr, list):
                salvaged[m.group("key")] = arr
        except json.JSONDecodeError:
            pass

    nested = _NESTED_DICT_OPEN_RE.search(body)
    if nested:
        dict_key = nested.group("dict_key")
        sub_body = nested.group("body")
        sub_dict: dict[str, Any] = {}
        for kv in _KV_COMPLETE_RE.finditer(sub_body):
            try:
                sub_dict[kv.group("k")] = json.loads(kv.group("v"))
            except json.JSONDecodeError:
                continue
        if sub_dict:
            salvaged[dict_key] = sub_dict

    if not salvaged:
        return None, True
    return salvaged, True


# ---- Data structures --------------------------------------------------------------------------


@dataclass
class AlertItem:
    severity: str  # "CRITICAL" | "WARN" | "CHANGE" | "INFO"
    code: str
    message: str

    def format_line(self) -> str:
        prefix = "ALERT" if self.severity in ("CRITICAL", "WARN") else self.severity
        if self.severity in ("CRITICAL", "WARN"):
            return f"{prefix}[{self.severity}] ({self.code}): {self.message}"
        return f"{prefix} ({self.code}): {self.message}"


@dataclass
class AccountingAudit:
    checked_files: list[str] = field(default_factory=list)
    snapshot_dir: str | None = None
    snapshot_time_utc: str | None = None
    oos_gate_approved: bool | None = None
    oos_gate_blockers: list[str] = field(default_factory=list)
    oos_gate_math_ok: bool | None = None
    backtest_files_checked: int = 0
    backtest_runs_checked: int = 0
    backtest_mismatches: list[str] = field(default_factory=list)
    positions_checked: int = 0
    position_mismatches: list[str] = field(default_factory=list)
    stop_breaches: list[str] = field(default_factory=list)
    total_open_stop_risk_usd: float | None = None
    gross_notional_usd: float | None = None
    gross_leverage_x: float | None = None
    portfolio_reconciled: bool | None = None
    portfolio_mismatches: list[str] = field(default_factory=list)
    closed_trades_checked: int = 0
    closed_trade_mismatches: list[str] = field(default_factory=list)
    pnl_rows_checked: int = 0
    pnl_mismatches: int = 0
    recomputed_max_dd_pct: float | None = None
    recomputed_sharpe_ann: float | None = None
    brier_rows_checked: int = 0
    brier_mismatches: list[str] = field(default_factory=list)
    sentinel_mutations_count: int | None = None
    trial_registry_count: int = 0
    trial_registry_latest_dsr: float | None = None
    holdout_evaluations: int = 0
    holdout_reuses: int = 0


@dataclass
class WatchdogSnapshot:
    # Sentinel log metrics
    sentinel_exists: bool = False
    sentinel_lines: int = 0
    sentinel_warnings: int = 0
    sentinel_errors: int = 0
    sentinel_version: str | None = None
    sentinel_last_start_pid: int | None = None
    sentinel_last_start_ts: str | None = None
    sentinel_last_stop_ts: str | None = None
    sentinel_stopped_after_start: bool = False
    sentinel_pid_file: int | None = None
    observe_count: int = 0
    engine_up_count: int = 0
    engine_down_count: int = 0
    bars_added_total: int = 0
    marks_added_total: int = 0
    zero_activity_streak: int = 0
    first_telemetry_id: int | None = None
    last_telemetry_id: int | None = None
    telemetry_gaps: int = 0
    telemetry_regressions: int = 0
    latest_observe: dict[str, Any] | None = None
    latest_observe_ts: str | None = None
    max_observe_dur_s: float = 0.0
    reference_count: int = 0
    latest_reference: dict[str, Any] | None = None
    latest_reference_ts: str | None = None
    divergent_counts: dict[str, int] = field(default_factory=dict)
    ref_url_errors: dict[str, int] = field(default_factory=dict)
    analyse_count: int = 0
    latest_analyse: dict[str, Any] | None = None
    latest_analyse_ts: str | None = None
    latest_analyse_truncated: bool = False
    prev_analyse: dict[str, Any] | None = None
    lab_count: int = 0
    latest_lab: dict[str, Any] | None = None
    latest_lab_ts: str | None = None
    prev_lab: dict[str, Any] | None = None
    observe_intervals_s: list[float] = field(default_factory=list)
    recent_24h_up: int = 0
    recent_24h_down: int = 0
    recent_24h_bars: int = 0
    recent_24h_marks: int = 0

    # Backend log metrics
    backend_exists: bool = False
    backend_lines: int = 0
    backend_health_ok: int = 0
    backend_health_non200: int = 0
    backend_api_2xx: int = 0
    backend_api_4xx: int = 0
    backend_probe_4xx: int = 0
    backend_4xx: int = 0
    backend_5xx: int = 0
    backend_warnings: int = 0
    backend_errors: int = 0
    backend_db_locked: int = 0
    backend_conflict_warn: int = 0
    backend_ws_accepted: int = 0
    server_starts: int = 0
    server_stops: int = 0
    unclean_restarts: int = 0
    active_server_pid: int | None = None
    latest_relaunch: str | None = None
    restored_breaker_state: str | None = None
    restored_breaker_hwm: float | None = None
    restored_daily_stopped: bool | None = None
    restored_locks_consumed: int | None = None
    restored_locks_cooldowns: int | None = None
    restored_disabled_hyps: list[str] = field(default_factory=list)
    restored_regimes: dict[str, str] = field(default_factory=dict)
    restored_open_positions: int | None = None
    restored_cash: float | None = None
    mutation_counts: dict[str, int] = field(default_factory=dict)
    recent_mutations: list[str] = field(default_factory=list)
    last_engine_control: str | None = None
    recent_error_lines: list[str] = field(default_factory=list)

    # Optional text-file accounting & governance audit
    audit: AccountingAudit = field(default_factory=AccountingAudit)

    def state_vector(self) -> dict[str, Any]:
        """Canonical state dictionary used for digest hashing & cross-run change detection."""
        return {
            "sentinel_errors": self.sentinel_errors,
            "sentinel_stopped_after_start": self.sentinel_stopped_after_start,
            "sentinel_last_start_pid": self.sentinel_last_start_pid,
            "sentinel_pid_file": self.sentinel_pid_file,
            "engine_up": (self.latest_observe or {}).get("engine_up"),
            "interrupts": (self.latest_observe or {}).get("interrupts"),
            "divergent": (self.latest_reference or {}).get("divergent"),
            "latest_analyse": self.latest_analyse,
            "latest_lab": self.latest_lab,
            "backend_5xx": self.backend_5xx,
            "backend_api_4xx": self.backend_api_4xx,
            "backend_errors": self.backend_errors,
            "backend_db_locked": self.backend_db_locked,
            "active_server_pid": self.active_server_pid,
            "restored_breaker_state": self.restored_breaker_state,
            "restored_daily_stopped": self.restored_daily_stopped,
            "restored_disabled_hyps": sorted(self.restored_disabled_hyps),
            "restored_regimes": self.restored_regimes,
            "mutation_counts": self.mutation_counts,
            "last_engine_control": self.last_engine_control,
            "oos_gate_approved": self.audit.oos_gate_approved,
            "oos_gate_blockers": self.audit.oos_gate_blockers,
            "trial_registry_count": self.audit.trial_registry_count,
            "trial_registry_latest_dsr": self.audit.trial_registry_latest_dsr,
            "holdout_evaluations": self.audit.holdout_evaluations,
            "holdout_reuses": self.audit.holdout_reuses,
            "snapshot_time_utc": self.audit.snapshot_time_utc,
            "portfolio_reconciled": self.audit.portfolio_reconciled,
            "stop_breaches": self.audit.stop_breaches,
        }

    def digest(self) -> str:
        raw = json.dumps(self.state_vector(), sort_keys=True, default=str)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


# ---- Incremental file tailer & log parsers ----------------------------------------------------


class _SentinelStreamParser:
    """Stateful line-by-line parser supporting both full reads and O(delta) byte tailing."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.snap = WatchdogSnapshot()
        self._prev_obs_dt: datetime | None = None
        self._recent_obs: deque[tuple[bool, int, int]] = deque(maxlen=288)  # ~24h at 5m cadence
        self._intervals: deque[float] = deque(maxlen=288)
        self._div_counter: Counter[str] = Counter()
        self._ref_err_counter: Counter[str] = Counter()
        self._err_buf: deque[str] = deque(maxlen=15)

    def feed_line(self, raw_line: str) -> None:
        s = self.snap
        s.sentinel_lines += 1
        line = raw_line.rstrip("\r\n")

        if SENTINEL_WARN_RE.match(line):
            s.sentinel_warnings += 1
        if ERROR_LINE_RE.search(line):
            s.sentinel_errors += 1
            self._err_buf.append(f"[sentinel] {scrub_secrets(line.strip())[:200]}")

        ref_err = SENTINEL_REF_ERR_RE.search(line)
        if ref_err:
            self._ref_err_counter[ref_err.group("sym")] += 1

        st_m = SENTINEL_START_RE.match(line)
        if st_m:
            s.sentinel_version = st_m.group("version")
            s.sentinel_last_start_pid = int(st_m.group("pid"))
            s.sentinel_last_start_ts = st_m.group("ts")
            s.sentinel_stopped_after_start = False
            return

        sp_m = SENTINEL_STOP_RE.match(line)
        if sp_m:
            s.sentinel_last_stop_ts = sp_m.group("ts")
            s.sentinel_stopped_after_start = True
            return

        ok_m = SENTINEL_OK_RE.match(line)
        if not ok_m:
            return

        ts = ok_m.group("ts")
        kind = ok_m.group("kind")
        dur = float(ok_m.group("dur"))
        payload, was_truncated = parse_possibly_truncated_json(ok_m.group("payload"))
        if payload is None:
            return

        if kind == "observe":
            s.observe_count += 1
            s.max_observe_dur_s = max(s.max_observe_dur_s, dur)
            s.latest_observe = payload
            s.latest_observe_ts = ts

            obs_dt = parse_log_ts(ts)
            if obs_dt is not None and self._prev_obs_dt is not None:
                delta_s = (obs_dt - self._prev_obs_dt).total_seconds()
                if delta_s >= 0:
                    self._intervals.append(delta_s)
            if obs_dt is not None:
                self._prev_obs_dt = obs_dt

            up = bool(payload.get("engine_up", False))
            if up:
                s.engine_up_count += 1
            else:
                s.engine_down_count += 1

            bars = int(payload.get("bars_added") or 0)
            marks = int(payload.get("marks_added") or 0)
            s.bars_added_total += bars
            s.marks_added_total += marks
            if up and bars == 0 and marks == 0:
                s.zero_activity_streak += 1
            elif bars > 0 or marks > 0:
                s.zero_activity_streak = 0

            self._recent_obs.append((up, bars, marks))

            tid = payload.get("telemetry_id")
            if isinstance(tid, int):
                if s.first_telemetry_id is None:
                    s.first_telemetry_id = tid
                if s.last_telemetry_id is not None:
                    if tid <= s.last_telemetry_id:
                        s.telemetry_regressions += 1
                    elif tid > s.last_telemetry_id + 1:
                        s.telemetry_gaps += tid - s.last_telemetry_id - 1
                s.last_telemetry_id = tid

        elif kind == "reference":
            s.reference_count += 1
            s.latest_reference = payload
            s.latest_reference_ts = ts
            for sym in payload.get("divergent") or []:
                if isinstance(sym, str):
                    self._div_counter[sym] += 1

        elif kind == "analyse":
            s.analyse_count += 1
            if s.latest_analyse is not None and (
                payload != s.latest_analyse or s.prev_analyse is None
            ):
                s.prev_analyse = s.latest_analyse
            s.latest_analyse = payload
            s.latest_analyse_ts = ts
            s.latest_analyse_truncated = was_truncated

        elif kind == "lab":
            s.lab_count += 1
            if s.latest_lab is not None and payload != s.latest_lab:
                s.prev_lab = s.latest_lab
            s.latest_lab = payload
            s.latest_lab_ts = ts

    def finalize_into(self, target: WatchdogSnapshot) -> None:
        s = self.snap
        target.sentinel_exists = True
        target.sentinel_lines = s.sentinel_lines
        target.sentinel_warnings = s.sentinel_warnings
        target.sentinel_errors = s.sentinel_errors
        target.sentinel_version = s.sentinel_version
        target.sentinel_last_start_pid = s.sentinel_last_start_pid
        target.sentinel_last_start_ts = s.sentinel_last_start_ts
        target.sentinel_last_stop_ts = s.sentinel_last_stop_ts
        target.sentinel_stopped_after_start = s.sentinel_stopped_after_start
        target.observe_count = s.observe_count
        target.engine_up_count = s.engine_up_count
        target.engine_down_count = s.engine_down_count
        target.bars_added_total = s.bars_added_total
        target.marks_added_total = s.marks_added_total
        target.zero_activity_streak = s.zero_activity_streak
        target.first_telemetry_id = s.first_telemetry_id
        target.last_telemetry_id = s.last_telemetry_id
        target.telemetry_gaps = s.telemetry_gaps
        target.telemetry_regressions = s.telemetry_regressions
        target.latest_observe = s.latest_observe
        target.latest_observe_ts = s.latest_observe_ts
        target.max_observe_dur_s = s.max_observe_dur_s
        target.reference_count = s.reference_count
        target.latest_reference = s.latest_reference
        target.latest_reference_ts = s.latest_reference_ts
        target.divergent_counts = dict(self._div_counter)
        target.ref_url_errors = dict(self._ref_err_counter)
        target.analyse_count = s.analyse_count
        target.latest_analyse = s.latest_analyse
        target.latest_analyse_ts = s.latest_analyse_ts
        target.latest_analyse_truncated = s.latest_analyse_truncated
        target.prev_analyse = s.prev_analyse
        target.lab_count = s.lab_count
        target.latest_lab = s.latest_lab
        target.latest_lab_ts = s.latest_lab_ts
        target.prev_lab = s.prev_lab
        target.observe_intervals_s = list(self._intervals)
        target.recent_24h_up = sum(1 for up, _, _ in self._recent_obs if up)
        target.recent_24h_down = sum(1 for up, _, _ in self._recent_obs if not up)
        target.recent_24h_bars = sum(b for _, b, _ in self._recent_obs)
        target.recent_24h_marks = sum(m for _, _, m in self._recent_obs)
        target.recent_error_lines.extend(self._err_buf)


class _BackendStreamParser:
    """Stateful line-by-line parser for backend_live_run.log."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.snap = WatchdogSnapshot()
        self._server_running = False
        self._mut_counter: Counter[str] = Counter()
        self._recent_muts: deque[str] = deque(maxlen=12)
        self._err_buf: deque[str] = deque(maxlen=15)

    def _reset_restore_context(self) -> None:
        s = self.snap
        s.restored_breaker_state = None
        s.restored_breaker_hwm = None
        s.restored_daily_stopped = None
        s.restored_locks_consumed = None
        s.restored_locks_cooldowns = None
        s.restored_disabled_hyps = []
        s.restored_regimes = {}
        s.restored_open_positions = None
        s.restored_cash = None
        s.last_engine_control = None

    def feed_line(self, raw_line: str) -> None:
        s = self.snap
        s.backend_lines += 1
        line = raw_line.rstrip("\r\n")

        rel_m = RELAUNCH_RE.match(line)
        if rel_m:
            s.latest_relaunch = rel_m.group("info")
            return

        start_m = SERVER_START_RE.search(line)
        if start_m:
            if self._server_running:
                s.unclean_restarts += 1
            self._server_running = True
            s.server_starts += 1
            s.active_server_pid = int(start_m.group("pid"))
            self._reset_restore_context()
            return

        stop_m = SERVER_STOP_RE.search(line)
        if stop_m:
            self._server_running = False
            s.server_stops += 1
            if s.active_server_pid == int(stop_m.group("pid")):
                s.active_server_pid = None
            return

        if WS_ACCEPT_RE.search(line):
            s.backend_ws_accepted += 1
            return

        http_m = HTTP_ACCESS_RE.search(line)
        if http_m:
            method = http_m.group("method")
            full_path = http_m.group("path")
            clean_path = full_path.split("?", 1)[0]
            code = int(http_m.group("status"))

            if clean_path in ("/health", "/api/health"):
                if code == 200:
                    s.backend_health_ok += 1
                else:
                    s.backend_health_non200 += 1

            is_probe = clean_path.startswith(BENIGN_PROBE_PREFIXES)
            if 200 <= code < 300 and clean_path.startswith("/api/"):
                s.backend_api_2xx += 1
            elif 400 <= code < 500:
                s.backend_4xx += 1
                if is_probe or clean_path == "/health":
                    s.backend_probe_4xx += 1
                elif clean_path.startswith("/api/"):
                    s.backend_api_4xx += 1
            elif 500 <= code < 600:
                s.backend_5xx += 1

            if method in ("POST", "PUT", "DELETE", "PATCH"):
                key = f"{method} {clean_path}"
                self._mut_counter[key] += 1
                self._recent_muts.append(f"{key} -> {code}")
                if clean_path.startswith("/api/engine/") and 200 <= code < 300:
                    s.last_engine_control = clean_path.rsplit("/", 1)[-1]
            return

        # Engine state-restore lines
        if "state restore:" in line:
            b_m = RESTORE_BREAKER_RE.search(line)
            if b_m:
                s.restored_breaker_state = b_m.group("state")
                s.restored_breaker_hwm = float(b_m.group("hwm"))
                s.restored_daily_stopped = b_m.group("stopped") == "True"
                return
            l_m = RESTORE_LOCKS_RE.search(line)
            if l_m:
                s.restored_locks_consumed = int(l_m.group("consumed"))
                s.restored_locks_cooldowns = int(l_m.group("cooldowns"))
                return
            h_m = RESTORE_HYP_RE.search(line)
            if h_m:
                hyp = h_m.group("hyp")
                if hyp not in s.restored_disabled_hyps:
                    s.restored_disabled_hyps.append(hyp)
                return
            r_m = RESTORE_REGIME_RE.search(line)
            if r_m:
                s.restored_regimes[r_m.group("root")] = r_m.group("regime")
                return
            p_m = RESTORE_BOOK_RE.search(line)
            if p_m:
                s.restored_open_positions = int(p_m.group("positions"))
                s.restored_cash = float(p_m.group("cash").replace(",", ""))
                return

        if WARN_LINE_RE.search(line):
            s.backend_warnings += 1
            if "database is locked" in line:
                s.backend_db_locked += 1
            if "conflict tracker refresh failed" in line:
                s.backend_conflict_warn += 1

        if ERROR_LINE_RE.search(line):
            s.backend_errors += 1
            self._err_buf.append(f"[backend] {scrub_secrets(line.strip())[:200]}")

    def finalize_into(self, target: WatchdogSnapshot) -> None:
        s = self.snap
        target.backend_exists = True
        target.backend_lines = s.backend_lines
        target.backend_health_ok = s.backend_health_ok
        target.backend_health_non200 = s.backend_health_non200
        target.backend_api_2xx = s.backend_api_2xx
        target.backend_api_4xx = s.backend_api_4xx
        target.backend_probe_4xx = s.backend_probe_4xx
        target.backend_4xx = s.backend_4xx
        target.backend_5xx = s.backend_5xx
        target.backend_warnings = s.backend_warnings
        target.backend_errors = s.backend_errors
        target.backend_db_locked = s.backend_db_locked
        target.backend_conflict_warn = s.backend_conflict_warn
        target.backend_ws_accepted = s.backend_ws_accepted
        target.server_starts = s.server_starts
        target.server_stops = s.server_stops
        target.unclean_restarts = s.unclean_restarts
        target.active_server_pid = s.active_server_pid
        target.latest_relaunch = s.latest_relaunch
        target.restored_breaker_state = s.restored_breaker_state
        target.restored_breaker_hwm = s.restored_breaker_hwm
        target.restored_daily_stopped = s.restored_daily_stopped
        target.restored_locks_consumed = s.restored_locks_consumed
        target.restored_locks_cooldowns = s.restored_locks_cooldowns
        target.restored_disabled_hyps = list(s.restored_disabled_hyps)
        target.restored_regimes = dict(s.restored_regimes)
        target.restored_open_positions = s.restored_open_positions
        target.restored_cash = s.restored_cash
        target.mutation_counts = dict(self._mut_counter)
        target.recent_mutations = list(self._recent_muts)
        target.last_engine_control = s.last_engine_control
        target.recent_error_lines.extend(self._err_buf)


class IncrementalLogTailer:
    """Maintains byte-offset cursors across --watch polls so unchanged/appended logs cost O(delta)."""

    def __init__(self) -> None:
        self._sentinel_parser = _SentinelStreamParser()
        self._sentinel_sig: tuple[int, int] | None = None
        self._sentinel_offset: int = 0
        self.sentinel_rotated: bool = False

        self._backend_parser = _BackendStreamParser()
        self._backend_sig: tuple[int, int] | None = None
        self._backend_offset: int = 0
        self.backend_rotated: bool = False

    def _consume(self, path: Path, parser: Any, sig: tuple[int, int] | None, offset: int) -> tuple[bool, tuple[int, int] | None, int, bool]:
        if not path.is_file():
            parser.reset()
            return False, None, 0, False
        st = path.stat()
        cur_sig = (st.st_dev, st.st_ino)
        rotated = False
        if sig is not None and (cur_sig != sig or st.st_size < offset):
            parser.reset()
            offset = 0
            rotated = True
        elif sig is None:
            parser.reset()
            offset = 0

        if st.st_size > offset:
            with path.open("rb") as fh:
                fh.seek(offset)
                chunk = fh.read()
            # Only advance up to the last complete newline so partial writes are re-read cleanly
            last_nl = chunk.rfind(b"\n")
            if last_nl != -1:
                complete = chunk[: last_nl + 1]
                offset += len(complete)
                for line in complete.decode("utf-8", errors="replace").splitlines():
                    parser.feed_line(line)
            elif sig is None:
                # Single-line file without trailing newline
                offset += len(chunk)
                parser.feed_line(chunk.decode("utf-8", errors="replace"))
        return True, cur_sig, offset, rotated

    def update_into(self, sentinel_log: Path, backend_log: Path, snap: WatchdogSnapshot) -> None:
        ok_s, self._sentinel_sig, self._sentinel_offset, self.sentinel_rotated = self._consume(
            sentinel_log, self._sentinel_parser, self._sentinel_sig, self._sentinel_offset
        )
        if ok_s:
            self._sentinel_parser.finalize_into(snap)

        ok_b, self._backend_sig, self._backend_offset, self.backend_rotated = self._consume(
            backend_log, self._backend_parser, self._backend_sig, self._backend_offset
        )
        if ok_b:
            self._backend_parser.finalize_into(snap)


def parse_sentinel_log(path: Path, snap: WatchdogSnapshot) -> None:
    if not path.is_file():
        return
    parser = _SentinelStreamParser()
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            parser.feed_line(line)
    parser.finalize_into(snap)


def parse_backend_log(path: Path, snap: WatchdogSnapshot) -> None:
    if not path.is_file():
        return
    parser = _BackendStreamParser()
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            parser.feed_line(line)
    parser.finalize_into(snap)


# ---- Pure text-file governance & double-entry accounting auditor ------------------------------


def _find_latest_snapshot_dir(snapshots_root: Path | None) -> Path | None:
    if snapshots_root is None or not snapshots_root.is_dir():
        return None
    date_dir_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")
    candidates = [
        d for d in snapshots_root.iterdir()
        if d.is_dir() and date_dir_re.match(d.name) and (d / "summary.json").is_file()
    ]
    return max(candidates, key=lambda p: p.name) if candidates else None


def audit_text_artifacts(
    snap: WatchdogSnapshot,
    data_dir: Path | None = DEFAULT_DATA_DIR,
    snapshots_dir: Path | None = DEFAULT_SNAPSHOTS_DIR,
) -> None:
    """Read-only verification of text JSON/CSV files (PID, OOS gate, backtest JSONs, daily snapshots)."""
    audit = snap.audit

    # 1. data/sentinel.pid + data/oos_gate.json + data/stitched_backtest_5y*.json
    if data_dir is not None and data_dir.is_dir():
        pid_file = data_dir / "sentinel.pid"
        if pid_file.is_file():
            audit.checked_files.append(str(pid_file.name))
            try:
                snap.sentinel_pid_file = int(pid_file.read_text(encoding="utf-8").strip())
            except ValueError:
                snap.sentinel_pid_file = -1

        oos_path = data_dir / "oos_gate.json"
        if oos_path.is_file():
            audit.checked_files.append(oos_path.name)
            try:
                oos = json.loads(oos_path.read_text(encoding="utf-8"))
                audit.oos_gate_approved = bool(oos.get("approved_for_live", False))
                audit.oos_gate_blockers = list(oos.get("blockers") or [])
                p_ret = float(oos.get("portfolio_return_pct", 0.0))
                tb_ret = float(oos.get("tbill_return_pct", 0.0))
                vs_tb = float(oos.get("vs_tbill_pct", 0.0))
                math_ok = abs((p_ret - tb_ret) - vs_tb) <= 0.03

                comps = oos.get("components") or {}
                any_comp_failed = False
                for cname, cdata in comps.items():
                    if not isinstance(cdata, dict):
                        continue
                    c_pass = bool(cdata.get("passed", False))
                    c_sr = float(cdata.get("excess_sharpe_vs_tbill", 0.0))
                    c_er = float(cdata.get("excess_return_pct", 0.0))
                    expected_pass = (c_sr > 0.0) and (c_er > 0.0)
                    if c_pass != expected_pass:
                        math_ok = False
                    if not c_pass:
                        any_comp_failed = True
                        if not audit.oos_gate_blockers:
                            audit.oos_gate_blockers.append(f"{cname} failed OOS gate")

                if audit.oos_gate_approved and (any_comp_failed or audit.oos_gate_blockers):
                    math_ok = False
                audit.oos_gate_math_ok = math_ok
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                audit.oos_gate_math_ok = False

        reg_path = data_dir / "trial_registry.jsonl"
        if reg_path.is_file():
            audit.checked_files.append(reg_path.name)
            try:
                t_rows = [
                    json.loads(ln)
                    for ln in reg_path.read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
                valid_rows = [r for r in t_rows if isinstance(r, dict) and isinstance(r.get("trial_no"), int)]
                audit.trial_registry_count = len(valid_rows)
                if valid_rows and valid_rows[-1].get("observed") is not None:
                    audit.trial_registry_latest_dsr = round(float(valid_rows[-1]["observed"]), 4)
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                pass

        ho_path = data_dir / "holdout_consumed.jsonl"
        if ho_path.is_file():
            audit.checked_files.append(ho_path.name)
            try:
                h_rows = [
                    json.loads(ln)
                    for ln in ho_path.read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
                valid_h = [r for r in h_rows if isinstance(r, dict)]
                audit.holdout_evaluations = len(valid_h)
                audit.holdout_reuses = sum(1 for r in valid_h if bool(r.get("reuse", False)))
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                pass

        for bt_path in sorted(data_dir.glob("stitched_backtest_5y*.json")):
            audit.backtest_files_checked += 1
            audit.checked_files.append(bt_path.name)
            try:
                bt = json.loads(bt_path.read_text(encoding="utf-8"))
                for res in bt.get("results") or []:
                    if not isinstance(res, dict):
                        continue
                    audit.backtest_runs_checked += 1
                    lbl = f"{bt_path.name}:{res.get('label', '?')}"
                    fe = float(res["final_equity"])
                    tpnl = float(res["trading_pnl_ex_tbill"])
                    tb_int = float(res["tbill_interest"])
                    implied_start = fe - (tpnl + tb_int)
                    if implied_start <= 0:
                        audit.backtest_mismatches.append(f"{lbl} non-positive implied start equity")
                        continue
                    calc_ret = (fe / implied_start - 1.0) * 100.0
                    if abs(calc_ret - float(res["total_ret_pct"])) > 0.05:
                        audit.backtest_mismatches.append(
                            f"{lbl} total_ret_pct={res['total_ret_pct']} != {calc_ret:.2f}"
                        )
                    calc_vs = float(res["total_ret_pct"]) - float(res["tbill_ret_pct"])
                    if abs(calc_vs - float(res["vs_tbill_pct"])) > 0.05:
                        audit.backtest_mismatches.append(
                            f"{lbl} vs_tbill_pct={res['vs_tbill_pct']} != {calc_vs:.2f}"
                        )
                    reg_pct = res.get("regime_pct") or {}
                    if reg_pct:
                        reg_sum = sum(float(v) for v in reg_pct.values())
                        if abs(reg_sum - 100.0) > 0.25:
                            audit.backtest_mismatches.append(
                                f"{lbl} regime_pct sum={reg_sum:.2f} != 100.0"
                            )
            except (OSError, KeyError, ValueError, TypeError, json.JSONDecodeError) as exc:
                audit.backtest_mismatches.append(f"{bt_path.name}: {exc}")

    # 2. Latest daily snapshot folder (~/msa_snapshots/<YYYY-MM-DD>/)
    latest_snap = _find_latest_snapshot_dir(snapshots_dir)
    if latest_snap is None:
        return

    audit.snapshot_dir = str(latest_snap)
    summary_path = latest_snap / "summary.json"
    summary: dict[str, Any] = {}
    try:
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        audit.checked_files.append(f"{latest_snap.name}/summary.json")
        audit.snapshot_time_utc = summary.get("snapshot_time_utc")
    except (OSError, json.JSONDecodeError) as exc:
        audit.portfolio_reconciled = False
        audit.portfolio_mismatches.append(f"summary.json unreadable: {exc}")
        return

    # 2a. positions.csv double-entry & stop-risk verification
    pos_path = latest_snap / "positions.csv"
    sum_pos_notional = 0.0
    sum_pos_upnl = 0.0
    sum_stop_risk = 0.0
    has_positions_csv = pos_path.is_file()
    if has_positions_csv:
        audit.checked_files.append(f"{latest_snap.name}/positions.csv")
        with pos_path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            for row in csv.DictReader(fh):
                audit.positions_checked += 1
                pid = row.get("id", f"row-{audit.positions_checked}")
                side = (row.get("side") or "").upper()
                qty = float(row["qty"])
                pv = float(row["point_value"])
                entry = float(row["entry_price"])
                mark = float(row["mark_price"])
                rec_notional = float(row["notional_usd"])
                rec_upnl = float(row["unrealized_pnl"])

                if (side == "LONG" and qty <= 0) or (side == "SHORT" and qty >= 0):
                    audit.position_mismatches.append(f"{pid}: side={side} inconsistent with qty={qty}")

                calc_notional = abs(qty) * mark * pv
                calc_upnl = qty * (mark - entry) * pv
                if abs(calc_notional - rec_notional) > 0.05:
                    audit.position_mismatches.append(
                        f"{pid}: notional {rec_notional} != |qty|*mark*pv ({calc_notional:.2f})"
                    )
                if abs(calc_upnl - rec_upnl) > 0.05:
                    audit.position_mismatches.append(
                        f"{pid}: unrealized_pnl {rec_upnl} != qty*(mark-entry)*pv ({calc_upnl:.2f})"
                    )

                stop_raw = (row.get("stop_price") or "").strip()
                risk_raw = (row.get("open_stop_risk_usd") or "").strip()
                if stop_raw:
                    stop = float(stop_raw)
                    sign = 1.0 if qty > 0 else -1.0
                    dist_to_stop = sign * (mark - stop)
                    if dist_to_stop < -1e-9:
                        audit.stop_breaches.append(
                            f"{pid} ({side} mark={mark} breached stop={stop})"
                        )
                    calc_risk = max(0.0, dist_to_stop * abs(qty) * pv)
                    sum_stop_risk += calc_risk
                    if risk_raw and abs(calc_risk - float(risk_raw)) > 0.05:
                        audit.position_mismatches.append(
                            f"{pid}: open_stop_risk_usd {risk_raw} != {calc_risk:.2f}"
                        )

                sum_pos_notional += rec_notional
                sum_pos_upnl += rec_upnl
        audit.total_open_stop_risk_usd = round(sum_stop_risk, 2)

    # 2b. Portfolio-level cash/equity/P&L/leverage reconciliation
    try:
        eq = float(summary["equity"])
        cash = float(summary["cash"])
        start_eq = float(summary["starting_equity"])
        rpnl = float(summary["realized_pnl"])
        upnl = float(summary["unrealized_pnl"])
        tpnl = float(summary["total_pnl"])
        ret_pct = float(summary["return_pct"])
        gross_not = float(summary.get("gross_notional") or 0.0)
        audit.gross_notional_usd = round(gross_not, 2)
        if eq > 0:
            audit.gross_leverage_x = round(gross_not / eq, 4)
            if audit.gross_leverage_x > MAX_GROSS_LEVERAGE_CAP + 1e-6:
                audit.portfolio_mismatches.append(
                    f"gross leverage {audit.gross_leverage_x:.3f}x exceeds 3.0x hard cap"
                )

        if abs((cash + upnl) - eq) > 0.05:
            audit.portfolio_mismatches.append(f"cash+unrealized ({cash + upnl:.2f}) != equity ({eq:.2f})")
        if abs((rpnl + upnl) - tpnl) > 0.05:
            audit.portfolio_mismatches.append(
                f"realized+unrealized ({rpnl + upnl:.2f}) != total_pnl ({tpnl:.2f})"
            )
        if abs((start_eq + tpnl) - eq) > 0.05:
            audit.portfolio_mismatches.append(
                f"starting_equity+total_pnl ({start_eq + tpnl:.2f}) != equity ({eq:.2f})"
            )
        calc_ret_pct = (eq / start_eq - 1.0) * 100.0 if start_eq > 0 else 0.0
        if abs(calc_ret_pct - ret_pct) > 0.005:
            audit.portfolio_mismatches.append(
                f"return_pct ({ret_pct:.4f}) != recomputed ({calc_ret_pct:.4f})"
            )
        if has_positions_csv:
            pos_tol = max(0.05, 0.01 * max(1, audit.positions_checked))
            if abs(sum_pos_notional - gross_not) > pos_tol:
                audit.portfolio_mismatches.append(
                    f"sum(positions.notional_usd) ({sum_pos_notional:.2f}) != gross_notional ({gross_not:.2f})"
                )
            if abs(sum_pos_upnl - upnl) > pos_tol:
                audit.portfolio_mismatches.append(
                    f"sum(positions.unrealized_pnl) ({sum_pos_upnl:.2f}) != unrealized_pnl ({upnl:.2f})"
                )
        audit.portfolio_reconciled = (
            len(audit.portfolio_mismatches) == 0 and len(audit.position_mismatches) == 0
        )
    except (KeyError, TypeError, ValueError) as exc:
        audit.portfolio_reconciled = False
        audit.portfolio_mismatches.append(f"summary field error: {exc}")

    # 2c. closed_trades.csv round-trip P&L verification
    closed_path = latest_snap / "closed_trades.csv"
    if closed_path.is_file():
        audit.checked_files.append(f"{latest_snap.name}/closed_trades.csv")
        with closed_path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            for row in csv.DictReader(fh):
                audit.closed_trades_checked += 1
                cid = row.get("id", f"closed-{audit.closed_trades_checked}")
                gross = float(row["gross_pnl"])
                fees = float(row["fees"])
                net = float(row["net_pnl"])
                if abs((gross - fees) - net) > 0.02:
                    audit.closed_trade_mismatches.append(
                        f"{cid}: net_pnl ({net}) != gross_pnl - fees ({gross - fees:.2f})"
                    )
                sym = (row.get("exec_symbol") or "").strip()
                pv_opt = EXEC_POINT_VALUES.get(sym)
                if pv_opt is not None:
                    side = (row.get("side") or "").upper()
                    sign = -1.0 if side == "SHORT" else 1.0
                    qty_abs = abs(float(row["qty"]))
                    entry_p = float(row["entry_price"])
                    exit_p = float(row["exit_price"])
                    calc_gross = sign * qty_abs * (exit_p - entry_p) * pv_opt
                    if abs(calc_gross - gross) > 0.05:
                        audit.closed_trade_mismatches.append(
                            f"{cid}: gross_pnl ({gross}) != price_move*qty*pv ({calc_gross:.2f})"
                        )

    # 2d. pnl.csv equity curve, running HWM drawdown, and annualized Sharpe recomputation
    pnl_path = latest_snap / "pnl.csv"
    if pnl_path.is_file() and summary.get("starting_equity"):
        audit.checked_files.append(f"{latest_snap.name}/pnl.csv")
        start_eq = float(summary["starting_equity"])
        peak = -math.inf
        max_dd = 0.0
        prev_eq: float | None = None
        step_rets: list[float] = []
        with pnl_path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            for row in csv.DictReader(fh):
                audit.pnl_rows_checked += 1
                eq = float(row["equity"])
                peak = max(peak, eq)
                calc_pnl = round(eq - start_eq, 2)
                calc_ret = round((eq / start_eq - 1.0) * 100.0, 4)
                calc_dd = round((eq / peak - 1.0) * 100.0, 4) if peak > 0 else 0.0
                max_dd = min(max_dd, calc_dd)
                if (
                    abs(calc_pnl - float(row["pnl_usd"])) > 0.03
                    or abs(calc_ret - float(row["return_pct"])) > 0.002
                    or abs(calc_dd - float(row["drawdown_pct"])) > 0.002
                ):
                    audit.pnl_mismatches += 1
                if prev_eq is not None and prev_eq > 0:
                    step_rets.append(eq / prev_eq - 1.0)
                prev_eq = eq
        audit.recomputed_max_dd_pct = round(max_dd, 4)
        nz_rets = [r for r in step_rets if abs(r) > 1e-12]
        if len(nz_rets) >= 2:
            sd = statistics.stdev(nz_rets)
            if sd > 0:
                audit.recomputed_sharpe_ann = round(
                    (statistics.mean(nz_rets) / sd) * math.sqrt(252.0), 4
                )

    # 2e. sentinel_effectiveness.csv Murphy Brier decomposition & ledger hurdle verification
    eff_path = latest_snap / "sentinel_effectiveness.csv"
    if eff_path.is_file():
        audit.checked_files.append(f"{latest_snap.name}/sentinel_effectiveness.csv")
        with eff_path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            eff_rows = list(csv.DictReader(fh))
        tbill_ret: float | None = None
        for r in eff_rows:
            if r.get("lens") == "ledger" and r.get("book") == "tbill_cash" and r.get("total_return"):
                tbill_ret = float(r["total_return"])
                break
        for r in eff_rows:
            lens = r.get("lens")
            book = r.get("book", "?")
            if lens == "calibration" and r.get("brier"):
                audit.brier_rows_checked += 1
                brier = float(r["brier"])
                try:
                    detail = json.loads(r.get("detail_json") or "{}")
                except json.JSONDecodeError:
                    detail = {}
                ybar = detail.get("base_rate_up")
                if isinstance(ybar, (int, float)):
                    calc_unc = ybar * (1.0 - ybar)
                    calc_bss_coin = 1.0 - brier / COIN_FLIP_BRIER
                    calc_bss_clim = 1.0 - brier / calc_unc if calc_unc > 0 else 0.0
                    if abs(calc_unc - float(detail.get("uncertainty", calc_unc))) > 1e-6:
                        audit.brier_mismatches.append(f"{book}: uncertainty != y_bar*(1-y_bar)")
                    if abs(calc_bss_coin - float(detail.get("bss_vs_coin", calc_bss_coin))) > 1e-6:
                        audit.brier_mismatches.append(f"{book}: bss_vs_coin != 1 - brier/0.25")
                    if calc_unc > 0 and abs(calc_bss_clim - float(detail.get("bss_vs_climatology", calc_bss_clim))) > 1e-6:
                        audit.brier_mismatches.append(f"{book}: bss_vs_climatology mismatch")
            elif lens == "ledger" and tbill_ret is not None and r.get("total_return"):
                tr = float(r["total_return"])
                rec_ex = float(r["excess_vs_tbill"])
                rec_beats = int(r["beats_tbill"])
                calc_ex = tr - tbill_ret
                calc_beats = 1 if calc_ex > 0 else 0
                if abs(calc_ex - rec_ex) > 1e-7 or calc_beats != rec_beats:
                    audit.brier_mismatches.append(f"ledger:{book} excess_vs_tbill mismatch")

    # 2f. sentinel_health.json read-only mutation invariant
    sh_path = latest_snap / "sentinel_health.json"
    if sh_path.is_file():
        audit.checked_files.append(f"{latest_snap.name}/sentinel_health.json")
        try:
            sh_data = json.loads(sh_path.read_text(encoding="utf-8"))
            audit.sentinel_mutations_count = int(sh_data.get("applied_mutations", 0))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            pass


# ---- Maths recomputation ----------------------------------------------------------------------


def recompute_maths(
    snap: WatchdogSnapshot, now: datetime | None = None
) -> dict[str, Any]:
    """Recompute calibration, ablation alpha, uptime, cadence, error-rate, and accounting maths."""
    now_dt = now or datetime.now().astimezone()
    maths: dict[str, Any] = {}

    # 1. Sentinel uptime, observation cadence & staleness
    if snap.observe_count > 0:
        maths["sentinel_uptime_pct"] = round(
            (snap.engine_up_count / snap.observe_count) * 100.0, 3
        )
        obs_24h = snap.recent_24h_up + snap.recent_24h_down
        if obs_24h > 0:
            maths["sentinel_uptime_24h_pct"] = round(
                (snap.recent_24h_up / obs_24h) * 100.0, 3
            )
            maths["bars_added_24h"] = snap.recent_24h_bars
            maths["marks_added_24h"] = snap.recent_24h_marks
        if snap.observe_intervals_s:
            maths["observe_median_interval_s"] = round(
                statistics.median(snap.observe_intervals_s), 2
            )
            maths["observe_max_gap_s"] = round(max(snap.observe_intervals_s), 2)

        obs_dt = parse_log_ts(snap.latest_observe_ts)
        if obs_dt is not None:
            maths["last_observe_age_s"] = round(
                max(0.0, (now_dt - obs_dt).total_seconds()), 1
            )

    # 2. Sentinel calibration (Brier + BSS vs 0.25 coin flip) & §11.1 ablation attribution
    if snap.latest_analyse:
        cur = snap.latest_analyse
        prev = snap.prev_analyse or {}
        brier = cur.get("brier")
        prev_brier = prev.get("brier")
        maths["brier"] = brier
        if isinstance(brier, (int, float)):
            maths["bss_vs_coin"] = round(1.0 - (brier / COIN_FLIP_BRIER), 6)
            maths["beats_coin_flip"] = brier < COIN_FLIP_BRIER
        if isinstance(brier, (int, float)) and isinstance(prev_brier, (int, float)):
            maths["brier_delta"] = round(brier - prev_brier, 8)
        maths["n"] = cur.get("n")
        if isinstance(cur.get("n"), int) and isinstance(prev.get("n"), int):
            maths["n_delta"] = cur["n"] - prev["n"]
        maths["cusum_alarms"] = cur.get("cusum_alarms", [])

        ledgers = cur.get("ledgers")
        if isinstance(ledgers, dict) and ledgers:
            num_led = {k: float(v) for k, v in ledgers.items() if isinstance(v, (int, float))}
            if num_led:
                best_k = max(num_led, key=num_led.get)  # type: ignore[arg-type]
                worst_k = min(num_led, key=num_led.get)  # type: ignore[arg-type]
                maths["ledger_best"] = (best_k, round(num_led[best_k], 8))
                maths["ledger_worst"] = (worst_k, round(num_led[worst_k], 8))
                maths["ledger_spread"] = round(num_led[best_k] - num_led[worst_k], 8)

                # §11.1 Strategy ablation & hurdle deltas (in percentage points)
                full = num_led.get("full_v32")
                if full is not None:
                    if "tbill_cash" in num_led:
                        maths["excess_vs_tbill_pct"] = round((full - num_led["tbill_cash"]) * 100.0, 4)
                    if "no_fear_twin" in num_led:
                        maths["fear_ablation_alpha_pct"] = round(
                            (full - num_led["no_fear_twin"]) * 100.0, 4
                        )
                    if "no_trim_twin" in num_led:
                        maths["trim_overlay_alpha_pct"] = round(
                            (full - num_led["no_trim_twin"]) * 100.0, 4
                        )
                    if "passive_roll" in num_led:
                        maths["vs_passive_roll_pct"] = round(
                            (full - num_led["passive_roll"]) * 100.0, 4
                        )
                    if "fractional_shadow" in num_led:
                        maths["lot_rounding_drag_pct"] = round(
                            (full - num_led["fractional_shadow"]) * 100.0, 4
                        )

    # 3. Backend HTTP & mutation metrics (separating real /api/* 4xx from external scanner probes)
    if snap.backend_lines > 0:
        maths["backend_5xx_rate"] = round(snap.backend_5xx / snap.backend_lines, 6)
        maths["backend_http_err_count"] = snap.backend_4xx + snap.backend_5xx
        maths["backend_api_4xx_count"] = snap.backend_api_4xx
        maths["backend_probe_4xx_count"] = snap.backend_probe_4xx
        api_total = snap.backend_api_2xx + snap.backend_api_4xx + snap.backend_5xx
        if api_total > 0:
            maths["backend_api_error_rate"] = round(
                (snap.backend_api_4xx + snap.backend_5xx) / api_total, 6
            )
        maths["backend_mutations_total"] = sum(snap.mutation_counts.values())

    # 4. Snapshot & governance accounting highlights
    aud = snap.audit
    if aud.gross_leverage_x is not None:
        maths["snapshot_gross_leverage_x"] = aud.gross_leverage_x
    if aud.total_open_stop_risk_usd is not None:
        maths["snapshot_open_stop_risk_usd"] = aud.total_open_stop_risk_usd
    if aud.recomputed_max_dd_pct is not None:
        maths["snapshot_max_dd_pct"] = aud.recomputed_max_dd_pct
    if aud.recomputed_sharpe_ann is not None:
        maths["snapshot_sharpe_ann"] = aud.recomputed_sharpe_ann

    return maths


# ---- Structured alert & change detector -------------------------------------------------------


def detect_alert_items(
    snap: WatchdogSnapshot,
    prev_snap: WatchdogSnapshot | None = None,
    prev_state: dict[str, Any] | None = None,
    stale_seconds: float | None = 900.0,
    now: datetime | None = None,
) -> list[AlertItem]:
    """Evaluate active invariant breaches and exact state changes."""
    items: list[AlertItem] = []
    now_dt = now or datetime.now().astimezone()

    # 1. File availability & Sentinel liveness
    if not snap.sentinel_exists:
        items.append(AlertItem("CRITICAL", "sentinel_missing", "sentinel_run.log not found"))
    if not snap.backend_exists:
        items.append(AlertItem("CRITICAL", "backend_missing", "backend_live_run.log not found"))

    if snap.sentinel_stopped_after_start:
        items.append(
            AlertItem(
                "WARN",
                "sentinel_stopped",
                f"sentinel logged stop at {snap.sentinel_last_stop_ts} with no subsequent start",
            )
        )

    if (
        snap.sentinel_pid_file is not None
        and snap.sentinel_last_start_pid is not None
        and not snap.sentinel_stopped_after_start
        and snap.sentinel_pid_file != snap.sentinel_last_start_pid
    ):
        items.append(
            AlertItem(
                "WARN",
                "sentinel_pid_mismatch",
                f"data/sentinel.pid ({snap.sentinel_pid_file}) != sentinel_run.log starting pid ({snap.sentinel_last_start_pid})",
            )
        )

    if stale_seconds is not None and snap.latest_observe_ts:
        obs_dt = parse_log_ts(snap.latest_observe_ts)
        if obs_dt is not None:
            age_s = (now_dt - obs_dt).total_seconds()
            if age_s > stale_seconds:
                items.append(
                    AlertItem(
                        "WARN",
                        "sentinel_stale",
                        f"last sentinel observation is {age_s:.0f}s old (> {stale_seconds:.0f}s threshold)",
                    )
                )

    # 2. Sentinel live observation, reference, CUSUM, calibration & hypothesis gates
    if snap.latest_observe:
        if not snap.latest_observe.get("engine_up", False):
            items.append(AlertItem("CRITICAL", "engine_down", "sentinel reports engine_up=false"))
        interrupts = snap.latest_observe.get("interrupts") or []
        if interrupts:
            items.append(
                AlertItem("CRITICAL", "sentinel_interrupts", f"sentinel interrupts active: {interrupts}")
            )

    if snap.telemetry_regressions > 0:
        items.append(
            AlertItem(
                "WARN",
                "telemetry_regression",
                f"telemetry_id regressed/duplicated {snap.telemetry_regressions} time(s)",
            )
        )

    if snap.latest_reference:
        divergent = snap.latest_reference.get("divergent") or []
        if divergent:
            items.append(
                AlertItem("WARN", "reference_divergent", f"reference divergent symbols: {divergent}")
            )

    if snap.latest_analyse:
        brier = snap.latest_analyse.get("brier")
        if isinstance(brier, (int, float)) and brier > COIN_FLIP_BRIER + 0.005:
            items.append(
                AlertItem(
                    "WARN",
                    "brier_degraded",
                    f"outlook Brier score {brier:.6f} exceeds 0.25 coin-flip baseline",
                )
            )

    if snap.latest_lab:
        decisions = snap.latest_lab.get("decisions") or {}
        if isinstance(decisions, dict):
            promoted = [h for h, d in decisions.items() if d == "PROMOTE"]
            if promoted:
                items.append(
                    AlertItem("INFO", "lab_promote", f"Sentinel P2 lab marked PROMOTE: {promoted}")
                )

    # 3. Backend circuit breaker, daily stop, operator control, and HTTP 5xx
    if snap.restored_breaker_state and snap.restored_breaker_state != "normal":
        sev = "CRITICAL" if snap.restored_breaker_state in ("halted", "locked") else "WARN"
        items.append(
            AlertItem(
                sev,
                "breaker_non_normal",
                f"engine restored in breaker state '{snap.restored_breaker_state}' (hwm={snap.restored_breaker_hwm})",
            )
        )
    if snap.restored_daily_stopped:
        items.append(
            AlertItem("CRITICAL", "daily_stopped", "engine restored with daily_stopped=True")
        )
    if snap.last_engine_control in ("pause", "flatten", "kill"):
        sev = "CRITICAL" if snap.last_engine_control in ("flatten", "kill") else "WARN"
        items.append(
            AlertItem(
                sev,
                "operator_control",
                f"active server received operator control POST /api/engine/{snap.last_engine_control}",
            )
        )
    if snap.backend_5xx > 0:
        items.append(
            AlertItem("WARN", "backend_5xx", f"backend_live_run.log contains {snap.backend_5xx} HTTP 5xx response(s)")
        )

    # 4. Text-file accounting & governance invariant violations
    aud = snap.audit
    if aud.oos_gate_math_ok is False:
        items.append(
            AlertItem("CRITICAL", "oos_gate_inconsistent", "data/oos_gate.json failed independent math/gate verification")
        )
    if aud.holdout_reuses > 0:
        items.append(
            AlertItem(
                "CRITICAL",
                "holdout_reused",
                f"data/holdout_consumed.jsonl records {aud.holdout_reuses} holdout reuse(s) across {aud.holdout_evaluations} evaluation(s)",
            )
        )
    if aud.backtest_mismatches:
        items.append(
            AlertItem(
                "CRITICAL",
                "backtest_math_mismatch",
                f"backtest JSON math mismatch: {aud.backtest_mismatches[0]}",
            )
        )
    if aud.stop_breaches:
        items.append(
            AlertItem("CRITICAL", "stop_breach", f"open position breached stop_price: {aud.stop_breaches}")
        )
    if aud.portfolio_reconciled is False:
        reasons = aud.portfolio_mismatches + aud.position_mismatches
        items.append(
            AlertItem(
                "CRITICAL",
                "accounting_mismatch",
                f"snapshot double-entry mismatch ({len(reasons)} issue(s)): {reasons[0] if reasons else 'unknown'}",
            )
        )
    if aud.closed_trade_mismatches:
        items.append(
            AlertItem(
                "CRITICAL",
                "closed_trade_mismatch",
                f"closed_trades.csv P&L mismatch: {aud.closed_trade_mismatches[0]}",
            )
        )
    if aud.pnl_mismatches > 0:
        items.append(
            AlertItem(
                "WARN",
                "pnl_curve_mismatch",
                f"pnl.csv had {aud.pnl_mismatches} row(s) failing equity/return/drawdown recomputation",
            )
        )
    if aud.brier_mismatches:
        items.append(
            AlertItem(
                "WARN",
                "brier_decomp_mismatch",
                f"sentinel_effectiveness.csv math mismatch: {aud.brier_mismatches[0]}",
            )
        )
    if aud.sentinel_mutations_count not in (None, 0):
        items.append(
            AlertItem(
                "CRITICAL",
                "sentinel_mutation_violation",
                f"sentinel_health.json reports applied_mutations={aud.sentinel_mutations_count} (expected 0)",
            )
        )

    # 5. Delta / change detection against previous in-memory snapshot or saved state vector
    baseline = prev_snap.state_vector() if prev_snap is not None else prev_state
    if prev_snap is not None:
        if snap.sentinel_errors > prev_snap.sentinel_errors:
            d = snap.sentinel_errors - prev_snap.sentinel_errors
            items.append(AlertItem("CHANGE", "new_sentinel_errors", f"+{d} new error line(s) in sentinel_run.log"))
        if snap.backend_5xx > prev_snap.backend_5xx:
            d = snap.backend_5xx - prev_snap.backend_5xx
            items.append(AlertItem("CHANGE", "new_backend_5xx", f"+{d} new 5xx response(s) in backend_live_run.log"))
        if snap.backend_errors > prev_snap.backend_errors:
            d = snap.backend_errors - prev_snap.backend_errors
            items.append(AlertItem("CHANGE", "new_backend_errors", f"+{d} new error line(s) in backend_live_run.log"))
        if snap.backend_db_locked > prev_snap.backend_db_locked:
            d = snap.backend_db_locked - prev_snap.backend_db_locked
            items.append(AlertItem("CHANGE", "new_db_locked", f"+{d} new SQLite 'database is locked' warning(s)"))

    if baseline is not None:
        cur_vec = snap.state_vector()
        if prev_snap is None:
            # Cross-run state-file comparison for monotonic counters
            for key, code, label in (
                ("sentinel_errors", "new_sentinel_errors", "error line(s) in sentinel_run.log"),
                ("backend_5xx", "new_backend_5xx", "5xx response(s) in backend_live_run.log"),
                ("backend_errors", "new_backend_errors", "error line(s) in backend_live_run.log"),
                ("backend_db_locked", "new_db_locked", "SQLite 'database is locked' warning(s)"),
            ):
                old_v = int(baseline.get(key) or 0)
                new_v = int(cur_vec.get(key) or 0)
                if new_v > old_v:
                    items.append(AlertItem("CHANGE", code, f"+{new_v - old_v} new {label}"))

        if cur_vec.get("latest_analyse") != baseline.get("latest_analyse"):
            old_alarms = set((baseline.get("latest_analyse") or {}).get("cusum_alarms") or [])
            new_alarms = set((cur_vec.get("latest_analyse") or {}).get("cusum_alarms") or [])
            added = sorted(new_alarms - old_alarms)
            cleared = sorted(old_alarms - new_alarms)
            detail = "sentinel analyse metrics updated"
            if added or cleared:
                detail += f" (cusum added={added}, cleared={cleared})"
            items.append(AlertItem("CHANGE", "analyse_updated", detail))

        if cur_vec.get("latest_lab") != baseline.get("latest_lab"):
            items.append(AlertItem("CHANGE", "lab_updated", "sentinel P2 hypothesis lab decisions updated"))

        if cur_vec.get("restored_breaker_state") != baseline.get("restored_breaker_state"):
            items.append(
                AlertItem(
                    "CHANGE",
                    "breaker_changed",
                    f"breaker state changed: {baseline.get('restored_breaker_state')} -> {cur_vec.get('restored_breaker_state')}",
                )
            )

        if cur_vec.get("active_server_pid") != baseline.get("active_server_pid"):
            items.append(
                AlertItem(
                    "CHANGE",
                    "server_pid_changed",
                    f"backend server PID changed: {baseline.get('active_server_pid')} -> {cur_vec.get('active_server_pid')}",
                )
            )

        if cur_vec.get("mutation_counts") != baseline.get("mutation_counts"):
            old_m = baseline.get("mutation_counts") or {}
            new_m = cur_vec.get("mutation_counts") or {}
            diffs = [
                f"{k} (+{new_m[k] - int(old_m.get(k, 0))})"
                for k in sorted(new_m)
                if new_m[k] != int(old_m.get(k, 0))
            ]
            items.append(
                AlertItem("CHANGE", "api_mutations", f"new state-mutating API call(s): {', '.join(diffs) or 'reset'}")
            )

        if cur_vec.get("restored_regimes") != baseline.get("restored_regimes"):
            items.append(
                AlertItem(
                    "CHANGE",
                    "regimes_changed",
                    f"restored regimes changed: {baseline.get('restored_regimes')} -> {cur_vec.get('restored_regimes')}",
                )
            )

        if cur_vec.get("oos_gate_approved") != baseline.get("oos_gate_approved"):
            items.append(
                AlertItem(
                    "CHANGE",
                    "oos_gate_changed",
                    f"oos_gate approved_for_live changed: {baseline.get('oos_gate_approved')} -> {cur_vec.get('oos_gate_approved')}",
                )
            )

        if cur_vec.get("trial_registry_count") != baseline.get("trial_registry_count"):
            items.append(
                AlertItem(
                    "CHANGE",
                    "trial_registry_changed",
                    f"trial_registry count M changed: {baseline.get('trial_registry_count')} -> {cur_vec.get('trial_registry_count')} "
                    f"(latest_dsr={cur_vec.get('trial_registry_latest_dsr')})",
                )
            )

        if cur_vec.get("snapshot_time_utc") != baseline.get("snapshot_time_utc"):
            items.append(
                AlertItem(
                    "CHANGE",
                    "new_snapshot",
                    f"daily snapshot updated: {baseline.get('snapshot_time_utc')} -> {cur_vec.get('snapshot_time_utc')}",
                )
            )

    return items


def detect_alerts(
    snap: WatchdogSnapshot,
    prev_snap: WatchdogSnapshot | None = None,
    stale_seconds: float | None = None,
) -> list[str]:
    """Return flat alert strings (backward-compatible wrapper around detect_alert_items)."""
    return [
        item.format_line()
        for item in detect_alert_items(snap, prev_snap=prev_snap, stale_seconds=stale_seconds)
    ]


# ---- High-level check orchestration & formatting ----------------------------------------------


def run_check(
    sentinel_log: Path = DEFAULT_SENTINEL_LOG,
    backend_log: Path = DEFAULT_BACKEND_LOG,
    prev_snap: WatchdogSnapshot | None = None,
    *,
    data_dir: Path | None = DEFAULT_DATA_DIR,
    snapshots_dir: Path | None = DEFAULT_SNAPSHOTS_DIR,
    logs_only: bool = False,
    stale_seconds: float | None = 900.0,
    prev_state: dict[str, Any] | None = None,
    tailer: IncrementalLogTailer | None = None,
    now: datetime | None = None,
) -> tuple[WatchdogSnapshot, dict[str, Any], list[str]]:
    """Run a single strictly read-only watchdog pass over logs and text artifacts."""
    snap = WatchdogSnapshot()
    if tailer is not None:
        tailer.update_into(sentinel_log, backend_log, snap)
    else:
        parse_sentinel_log(sentinel_log, snap)
        parse_backend_log(backend_log, snap)

    if not logs_only:
        audit_text_artifacts(snap, data_dir=data_dir, snapshots_dir=snapshots_dir)

    maths = recompute_maths(snap, now=now)
    items = detect_alert_items(
        snap,
        prev_snap=prev_snap,
        prev_state=prev_state,
        stale_seconds=stale_seconds,
        now=now,
    )
    if tailer is not None:
        if tailer.sentinel_rotated:
            items.append(AlertItem("CHANGE", "sentinel_rotated", "sentinel_run.log rotated or truncated"))
        if tailer.backend_rotated:
            items.append(AlertItem("CHANGE", "backend_rotated", "backend_live_run.log rotated or truncated"))

    alerts = [it.format_line() for it in items]
    return snap, maths, alerts


def build_json_payload(
    snap: WatchdogSnapshot, maths: dict[str, Any], alerts: list[str]
) -> dict[str, Any]:
    has_crit = any("ALERT[CRITICAL]" in a for a in alerts)
    has_warn = any("ALERT[WARN]" in a or a.startswith("ALERT:") for a in alerts)
    status = "CRITICAL" if has_crit else ("WARN" if has_warn else "OK")
    return {
        "checked_at_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "digest": snap.digest(),
        "status": status,
        "sentinel": {
            "exists": snap.sentinel_exists,
            "lines": snap.sentinel_lines,
            "warnings": snap.sentinel_warnings,
            "errors": snap.sentinel_errors,
            "version": snap.sentinel_version,
            "pid_log": snap.sentinel_last_start_pid,
            "pid_file": snap.sentinel_pid_file,
            "stopped_after_start": snap.sentinel_stopped_after_start,
            "observe_count": snap.observe_count,
            "latest_observe_ts": snap.latest_observe_ts,
            "latest_observe": snap.latest_observe,
            "telemetry_range": [snap.first_telemetry_id, snap.last_telemetry_id],
            "telemetry_gaps": snap.telemetry_gaps,
            "telemetry_regressions": snap.telemetry_regressions,
            "zero_activity_streak": snap.zero_activity_streak,
            "latest_reference_ts": snap.latest_reference_ts,
            "latest_reference": snap.latest_reference,
            "divergent_history": snap.divergent_counts,
            "ref_url_errors": snap.ref_url_errors,
            "latest_analyse_ts": snap.latest_analyse_ts,
            "latest_analyse_truncated": snap.latest_analyse_truncated,
            "latest_analyse": snap.latest_analyse,
            "latest_lab_ts": snap.latest_lab_ts,
            "latest_lab": snap.latest_lab,
        },
        "backend": {
            "exists": snap.backend_exists,
            "lines": snap.backend_lines,
            "active_server_pid": snap.active_server_pid,
            "server_starts": snap.server_starts,
            "unclean_restarts": snap.unclean_restarts,
            "latest_relaunch": snap.latest_relaunch,
            "health_200": snap.backend_health_ok,
            "health_non200": snap.backend_health_non200,
            "api_2xx": snap.backend_api_2xx,
            "api_4xx": snap.backend_api_4xx,
            "probe_4xx": snap.backend_probe_4xx,
            "http_5xx": snap.backend_5xx,
            "ws_accepted": snap.backend_ws_accepted,
            "warnings": snap.backend_warnings,
            "db_locked_warnings": snap.backend_db_locked,
            "conflict_tracker_warnings": snap.backend_conflict_warn,
            "errors": snap.backend_errors,
            "restored_state": {
                "breaker_state": snap.restored_breaker_state,
                "breaker_hwm": snap.restored_breaker_hwm,
                "daily_stopped": snap.restored_daily_stopped,
                "locks_consumed": snap.restored_locks_consumed,
                "locks_cooldowns": snap.restored_locks_cooldowns,
                "disabled_hypotheses": snap.restored_disabled_hyps,
                "regimes": snap.restored_regimes,
                "open_positions": snap.restored_open_positions,
                "cash": snap.restored_cash,
            },
            "mutation_counts": snap.mutation_counts,
            "recent_mutations": snap.recent_mutations,
            "last_engine_control": snap.last_engine_control,
        },
        "accounting_audit": asdict(snap.audit),
        "maths": maths,
        "alerts": alerts,
        "recent_errors": snap.recent_error_lines,
    }


def format_report(
    snap: WatchdogSnapshot, maths: dict[str, Any], alerts: list[str]
) -> str:
    has_crit = any("ALERT[CRITICAL]" in a for a in alerts)
    has_warn = any("ALERT[WARN]" in a or a.startswith("ALERT:") for a in alerts)
    badge = "CRITICAL" if has_crit else ("WARN" if has_warn else "OK")

    age_str = (
        f"{maths['last_observe_age_s']}s ago"
        if "last_observe_age_s" in maths
        else "n/a"
    )
    trunc_note = " (salvaged truncated JSON)" if snap.latest_analyse_truncated else ""
    lines = [
        f"=== global-demise watchdog [{badge}] (digest={snap.digest()}) ===",
        (
            f"sentinel_run.log : lines={snap.sentinel_lines} obs={snap.observe_count} "
            f"up={maths.get('sentinel_uptime_pct', 'n/a')}% "
            f"24h_up={maths.get('sentinel_uptime_24h_pct', 'n/a')}% "
            f"tid={snap.last_telemetry_id} (gaps={snap.telemetry_gaps}) "
            f"warns={snap.sentinel_warnings} errs={snap.sentinel_errors} "
            f"last_obs={snap.latest_observe_ts} ({age_str})"
        ),
        (
            f"backend_live_run : lines={snap.backend_lines} pid={snap.active_server_pid} "
            f"health_200={snap.backend_health_ok} api_2xx={snap.backend_api_2xx} "
            f"api_4xx={snap.backend_api_4xx} probe_4xx={snap.backend_probe_4xx} "
            f"5xx={snap.backend_5xx} ws={snap.backend_ws_accepted} "
            f"db_locked={snap.backend_db_locked} errs={snap.backend_errors}"
        ),
    ]

    if snap.restored_breaker_state is not None or snap.restored_open_positions is not None:
        reg_summary = (
            ", ".join(f"{k}:{v}" for k, v in sorted(snap.restored_regimes.items()))
            or "none"
        )
        hyps_off = ",".join(snap.restored_disabled_hyps) or "none"
        lines.append(
            f"engine_restore   : breaker={snap.restored_breaker_state} (hwm={snap.restored_breaker_hwm}, "
            f"daily_stopped={snap.restored_daily_stopped}) book_pos={snap.restored_open_positions} "
            f"cash={snap.restored_cash} disabled_hyps=[{hyps_off}] regimes=[{reg_summary}]"
        )

    if snap.latest_analyse:
        lines.append(
            f"calibration_math : n={maths.get('n')} brier={maths.get('brier')} "
            f"bss_coin={maths.get('bss_vs_coin')} Δbrier={maths.get('brier_delta', 0.0)} "
            f"cusum={maths.get('cusum_alarms')}{trunc_note}"
        )
        lines.append(
            f"ablation_alpha   : vs_tbill={maths.get('excess_vs_tbill_pct', 'n/a')}% "
            f"fear_alpha={maths.get('fear_ablation_alpha_pct', 'n/a')}% "
            f"trim_alpha={maths.get('trim_overlay_alpha_pct', 'n/a')}% "
            f"vs_passive={maths.get('vs_passive_roll_pct', 'n/a')}% "
            f"best={maths.get('ledger_best')} spread={maths.get('ledger_spread')}"
        )

    aud = snap.audit
    if aud.checked_files:
        snap_name = Path(aud.snapshot_dir).name if aud.snapshot_dir else "none"
        lines.append(
            f"text_audit       : files={len(aud.checked_files)} oos_approved={aud.oos_gate_approved} "
            f"oos_math_ok={aud.oos_gate_math_ok} bt_runs={aud.backtest_runs_checked} "
            f"(bt_err={len(aud.backtest_mismatches)}) snapshot={snap_name} "
            f"reconciled={aud.portfolio_reconciled} pos={aud.positions_checked} "
            f"lev={aud.gross_leverage_x}x stop_risk=${aud.total_open_stop_risk_usd} "
            f"pnl_rows={aud.pnl_rows_checked} (err={aud.pnl_mismatches}) "
            f"trials={aud.trial_registry_count}(dsr={aud.trial_registry_latest_dsr}) "
            f"holdout={aud.holdout_evaluations}(reuse={aud.holdout_reuses})"
        )

    if alerts:
        lines.append("--- alerts & changes ---")
        lines.extend(f"  {a}" for a in alerts)
    else:
        lines.append("status: OK (no alerts)")
    return "\n".join(lines)


# ---- External state / alert persistence (strictly outside repo) & notifications ---------------


def _load_external_state(path: Path) -> tuple[str | None, dict[str, Any] | None]:
    safe = assert_outside_repo(path)
    if not safe.is_file():
        return None, None
    try:
        raw = json.loads(safe.read_text(encoding="utf-8"))
        return raw.get("digest"), raw.get("state_vector")
    except (OSError, json.JSONDecodeError, AttributeError):
        return None, None


def _save_external_state(path: Path, snap: WatchdogSnapshot) -> None:
    safe = assert_outside_repo(path)
    safe.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "saved_at_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "digest": snap.digest(),
        "state_vector": snap.state_vector(),
    }
    tmp = safe.with_suffix(safe.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    tmp.replace(safe)


def _append_alert_log(path: Path, payload: dict[str, Any]) -> None:
    safe = assert_outside_repo(path)
    safe.parent.mkdir(parents=True, exist_ok=True)
    with safe.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, default=str) + "\n")


def _send_macos_notification(title: str, body: str) -> None:
    """Opt-in macOS banner notification using osascript argv passing (immune to shell injection)."""
    if sys.platform != "darwin" or not Path("/usr/bin/osascript").is_file():
        return
    clean_title = scrub_secrets(title)[:80]
    clean_body = scrub_secrets(body)[:220]
    script = "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run"
    with contextlib.suppress(OSError):
        subprocess.run(
            ["/usr/bin/osascript", "-e", script, clean_title, clean_body],
            check=False,
            capture_output=True,
            timeout=5.0,
        )


# ---- Built-in deterministic self-test suite ---------------------------------------------------


class _WatchdogSelfTests(unittest.TestCase):
    def test_truncated_json_salvage_never_misparses_partial_float(self) -> None:
        raw = (
            '{"brier": 0.2495, "n": 1271, "cusum_alarms": ["outlook_z_1d", "full_v32_minus_tbill"], '
            '"ledgers": {"full_v32": 0.001, "no_fear_twin": 0.006, "tbill_cash": 0.0, "profile_patient": 0…'
        )
        parsed, truncated = parse_possibly_truncated_json(raw)
        self.assertTrue(truncated)
        assert parsed is not None
        self.assertAlmostEqual(parsed["brier"], 0.2495)
        self.assertEqual(parsed["n"], 1271)
        self.assertEqual(parsed["cusum_alarms"], ["outlook_z_1d", "full_v32_minus_tbill"])
        # "profile_patient": 0… was truncated mid-number and MUST NOT be misparsed as 0.0
        self.assertNotIn("profile_patient", parsed["ledgers"])
        self.assertAlmostEqual(parsed["ledgers"]["full_v32"], 0.001)
        self.assertAlmostEqual(parsed["ledgers"]["no_fear_twin"], 0.006)

    def test_repo_immutability_guard_blocks_repo_paths(self) -> None:
        with self.assertRaises(PermissionError):
            assert_outside_repo(DEFAULT_REPO_ROOT / "data" / "watchdog_state.json")
        with self.assertRaises(PermissionError):
            assert_outside_repo(DEFAULT_REPO_ROOT / "watchdog_state.json")

    def test_secret_scrubber_redacts_tokens(self) -> None:
        dirty = "GET /ws?token=supersecret12345 Authorization: Bearer abcdefghijklmnop sk-1234567890abcdefghij"
        clean = scrub_secrets(dirty)
        self.assertNotIn("supersecret12345", clean)
        self.assertNotIn("abcdefghijklmnop", clean)
        self.assertNotIn("sk-1234567890abcdefghij", clean)

    def test_double_entry_audit_and_incremental_tailing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            s_log = root / "sentinel_run.log"
            b_log = root / "backend_live_run.log"
            d_dir = root / "data"
            snaps = root / "snapshots"
            day_dir = snaps / "2026-12-14"
            d_dir.mkdir()
            day_dir.mkdir(parents=True)

            (d_dir / "sentinel.pid").write_text("999\n", encoding="utf-8")
            (d_dir / "oos_gate.json").write_text(
                json.dumps(
                    {
                        "portfolio_return_pct": 19.54,
                        "tbill_return_pct": 19.13,
                        "vs_tbill_pct": 0.41,
                        "approved_for_live": False,
                        "components": {
                            "H5+H6": {
                                "passed": False,
                                "excess_sharpe_vs_tbill": -0.12,
                                "excess_return_pct": -0.34,
                            }
                        },
                        "blockers": ["H5+H6 failed"],
                    }
                ),
                encoding="utf-8",
            )

            # Valid snapshot CSVs + JSON
            (day_dir / "summary.json").write_text(
                json.dumps(
                    {
                        "snapshot_time_utc": "2026-12-14T05:00:00+00:00",
                        "equity": 10010.0,
                        "cash": 10000.0,
                        "starting_equity": 10000.0,
                        "realized_pnl": 0.0,
                        "unrealized_pnl": 10.0,
                        "total_pnl": 10.0,
                        "return_pct": 0.1,
                        "gross_notional": 850.0,
                    }
                ),
                encoding="utf-8",
            )
            (day_dir / "positions.csv").write_text(
                "id,root,exec_symbol,contract,sleeve,hypothesis,side,qty,point_value,entry_price,mark_price,"
                "notional_usd,unrealized_pnl,stop_price,target_price,horizon_ts,opened_at_utc,opened_at_aedt,"
                "open_stop_risk_usd,trimmed_qty,limit_locked\n"
                "dir-CL-1,CL,MCL,CLF27,direction,H5+H6,LONG,0.1,100.0,84.0,85.0,850.0,10.0,80.0,,,,,50.0,0,False\n",
                encoding="utf-8",
            )
            (day_dir / "closed_trades.csv").write_text(
                "id,root,exec_symbol,contract,sleeve,hypothesis,side,qty,entry_ts_utc,entry_ts_aedt,"
                "exit_ts_utc,exit_ts_aedt,entry_price,exit_price,gross_pnl,fees,net_pnl,exit_reason\n"
                "tac-CL-2,CL,MCL,CLF27,tactical,H3,LONG,0.1,,,,,80.0,81.0,10.0,0.1,9.9,target\n",
                encoding="utf-8",
            )
            (day_dir / "pnl.csv").write_text(
                "source,run_id,ts_utc,ts_aedt,equity,pnl_usd,return_pct,drawdown_pct\n"
                "db_equity,1,2026-12-14T04:00:00Z,,10000.0,0.0,0.0,0.0\n"
                "api_live,1,2026-12-14T05:00:00Z,,10010.0,10.0,0.1,0.0\n",
                encoding="utf-8",
            )

            now = parse_log_ts("2026-12-14 16:30:20,000")
            s_log.write_text(
                "2026-12-14 16:25:00,000 INFO sentinel: sentinel v0.1 starting pid=999 db=x engine=y\n"
                '2026-12-14 16:30:16,000 INFO sentinel: observe ok in 0.1s: {"engine_up": true, "telemetry_id": 1, "bars_added": 2, "marks_added": 1, "interrupts": []}\n'
                '2026-12-14 16:30:17,000 INFO sentinel: analyse ok in 0.4s: {"brier": 0.24, "n": 100, "cusum_alarms": [], "ledgers": {"full_v32": 0.02, "no_fear_twin": 0.01, "tbill_cash": 0.005}}\n',
                encoding="utf-8",
            )
            b_log.write_text(
                "INFO:     Started server process [1234]\n"
                "2026-12-14 16:20:00,000 INFO macrosentiment.engine: state restore: breaker restored: normal (hwm 10010.00, daily_stopped=False)\n"
                'INFO:     127.0.0.1:50000 - "GET /health HTTP/1.1" 200 OK\n'
                'INFO:     127.0.0.1:50001 - "GET /v1/models HTTP/1.1" 404 Not Found\n',
                encoding="utf-8",
            )

            tailer = IncrementalLogTailer()
            snap1, maths1, alerts1 = run_check(
                s_log, b_log, data_dir=d_dir, snapshots_dir=snaps, tailer=tailer, now=now
            )
            self.assertEqual(alerts1, [])
            self.assertTrue(snap1.audit.portfolio_reconciled)
            self.assertEqual(snap1.backend_health_ok, 1)
            self.assertEqual(snap1.backend_probe_4xx, 1)
            self.assertEqual(snap1.backend_api_4xx, 0)
            self.assertAlmostEqual(maths1["bss_vs_coin"], 0.04)
            self.assertAlmostEqual(maths1["fear_ablation_alpha_pct"], 1.0)
            self.assertAlmostEqual(maths1["excess_vs_tbill_pct"], 1.5)

            # Append an operator pause + engine_up=false and verify incremental tailer catches both
            with s_log.open("a", encoding="utf-8") as fh:
                fh.write(
                    '2026-12-14 16:30:19,000 INFO sentinel: observe ok in 0.1s: {"engine_up": false, "telemetry_id": 2, "bars_added": 0, "marks_added": 0, "interrupts": ["engine_down"]}\n'
                )
            with b_log.open("a", encoding="utf-8") as fh:
                fh.write('INFO:     127.0.0.1:50002 - "POST /api/engine/pause HTTP/1.1" 200 OK\n')

            snap2, _, alerts2 = run_check(
                s_log,
                b_log,
                prev_snap=snap1,
                data_dir=d_dir,
                snapshots_dir=snaps,
                tailer=tailer,
                now=now,
            )
            joined = "\n".join(alerts2)
            self.assertIn("engine_down", joined)
            self.assertIn("operator_control", joined)
            self.assertIn("api_mutations", joined)
            self.assertEqual(snap2.observe_count, 2)


def run_self_tests() -> int:
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(_WatchdogSelfTests)
    result = unittest.TextTestRunner(stream=sys.stdout, verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


# ---- CLI entrypoint ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only forensic watchdog for global-demise logs and text snapshots."
    )
    parser.add_argument(
        "--sentinel-log",
        type=Path,
        default=DEFAULT_SENTINEL_LOG,
        help="Path to sentinel_run.log",
    )
    parser.add_argument(
        "--backend-log",
        type=Path,
        default=DEFAULT_BACKEND_LOG,
        help="Path to backend_live_run.log",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=DEFAULT_DATA_DIR,
        help="Path to data/ directory for text JSON/PID audit (never opens SQLite binaries)",
    )
    parser.add_argument(
        "--snapshots-dir",
        type=Path,
        default=DEFAULT_SNAPSHOTS_DIR,
        help="Path to ~/msa_snapshots directory for double-entry CSV/JSON audit",
    )
    parser.add_argument(
        "--logs-only",
        action="store_true",
        help="Check sentinel_run.log and backend_live_run.log only (skip JSON/CSV artifact audit)",
    )
    parser.add_argument(
        "--stale-seconds",
        type=float,
        default=900.0,
        help="Alert if last sentinel observation is older than N seconds (0 disables; default: 900)",
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Continuously tail logs in the background and alert whenever state or maths change",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=30.0,
        help="Polling interval in seconds when --watch is enabled (default: 30)",
    )
    parser.add_argument(
        "--heartbeat-every",
        type=int,
        default=0,
        help="In --watch mode, emit a compact heartbeat every N quiet polls (0 = quiet unless changed)",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=None,
        help="Optional state JSON path OUTSIDE the repo to detect changes across one-shot runs",
    )
    parser.add_argument(
        "--alert-log",
        type=Path,
        default=None,
        help="Optional append-only JSONL alert path OUTSIDE the repo",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output structured JSON report instead of human-readable dashboard",
    )
    parser.add_argument(
        "--notify",
        action="store_true",
        help="Send macOS Notification Center banner on alerts/changes",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run built-in deterministic unit tests and exit",
    )
    args = parser.parse_args(argv)

    if args.self_test:
        return run_self_tests()

    # Validate external output paths upfront before doing work
    if args.state_file is not None:
        assert_outside_repo(args.state_file)
    if args.alert_log is not None:
        assert_outside_repo(args.alert_log)

    stale_s = args.stale_seconds if args.stale_seconds > 0 else None
    tailer = IncrementalLogTailer() if args.watch else None
    prev_snap: WatchdogSnapshot | None = None
    prev_digest: str | None = None
    ext_prev_state: dict[str, Any] | None = None

    if args.state_file is not None:
        prev_digest, ext_prev_state = _load_external_state(args.state_file)

    quiet_polls = 0
    try:
        while True:
            snap, maths, alerts = run_check(
                args.sentinel_log,
                args.backend_log,
                prev_snap=prev_snap,
                data_dir=args.data_dir,
                snapshots_dir=args.snapshots_dir,
                logs_only=args.logs_only,
                stale_seconds=stale_s,
                prev_state=ext_prev_state if prev_snap is None else None,
                tailer=tailer,
            )
            cur_digest = snap.digest()
            changed = (prev_digest is not None and cur_digest != prev_digest) or any(
                a.startswith("CHANGE") for a in alerts
            )
            should_emit = (not args.watch) or (prev_digest is None) or changed or bool(alerts)

            if should_emit:
                quiet_polls = 0
                payload = build_json_payload(snap, maths, alerts)
                if args.json:
                    print(json.dumps(payload, indent=2, default=str), flush=True)
                else:
                    print(format_report(snap, maths, alerts), flush=True)

                if alerts and args.alert_log is not None:
                    _append_alert_log(args.alert_log, payload)
                if alerts and args.notify:
                    _send_macos_notification(
                        f"global-demise watchdog [{payload['status']}]",
                        "; ".join(alerts[:3]),
                    )
            else:
                quiet_polls += 1
                if args.heartbeat_every > 0 and quiet_polls % args.heartbeat_every == 0:
                    now_s = datetime.now().astimezone().isoformat(timespec="seconds")
                    print(
                        f"[heartbeat {now_s}] digest={cur_digest} obs={snap.observe_count} "
                        f"tid={snap.last_telemetry_id} status=OK",
                        flush=True,
                    )

            if args.state_file is not None and (cur_digest != prev_digest or prev_digest is None):
                _save_external_state(args.state_file, snap)

            if not args.watch:
                has_crit_or_warn = any(a.startswith("ALERT") for a in alerts)
                return 1 if has_crit_or_warn else 0

            prev_snap = snap
            prev_digest = cur_digest
            time.sleep(max(1.0, args.interval))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
