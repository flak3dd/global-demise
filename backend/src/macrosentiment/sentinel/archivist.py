"""② Archivist — Sentinel's own append-only, point-in-time store (data/sentinel.sqlite3).

* Every table carries ``event_ts`` (when it happened), ``publish_ts`` (when the source made it known)
  and ``available_ts`` (when Sentinel committed it). ``publish_ts <= available_ts`` is enforced.
* ``BEFORE UPDATE`` / ``BEFORE DELETE`` triggers abort on every table: rows are never edited.
  Corrections use the supersede pattern (a new row + an ``audit_log`` row naming the superseded id).
* ``hypotheses`` keeps versions (status changes) but a trigger refuses any version whose locked
  ``spec_hash`` differs from the registered one (pre-registration cannot be edited after the fact).
* ``mutations`` exists for schema parity with the design but refuses all inserts (no Applier), and
  ``decisions.applied_ts`` must be NULL.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from macrosentiment.sqlite_util import connect, retry_locked

TS = "event_ts TEXT NOT NULL, publish_ts TEXT NOT NULL, available_ts TEXT NOT NULL"
TS_CHECK = "CHECK (publish_ts <= available_ts AND length(event_ts) >= 19 AND length(available_ts) >= 19)"

TABLES: dict[str, str] = {
    "telemetry": f"""id INTEGER PRIMARY KEY AUTOINCREMENT, {TS}, engine_run_id INTEGER, feed_mode TEXT,
        breaker_state TEXT, engine_up INTEGER NOT NULL, bars_processed INTEGER, market_time TEXT,
        state_json TEXT NOT NULL, trades_json TEXT NOT NULL, ledgers_json TEXT NOT NULL, events_json TEXT NOT NULL,
        content_hash TEXT NOT NULL, {TS_CHECK}""",
    "feed_health": f"""id INTEGER PRIMARY KEY AUTOINCREMENT, {TS}, source TEXT NOT NULL, kind TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('ok','degraded','stale','error','down','unknown','closed')),
        staleness_min REAL, value REAL, {TS_CHECK}""",
    "breaker_marks": f"""id INTEGER PRIMARY KEY AUTOINCREMENT, {TS}, state TEXT NOT NULL, risk_scale REAL,
        dd_20d REAL, dd_hwm REAL, daily_stopped INTEGER, {TS_CHECK}""",
    "equity_marks": f"""id INTEGER PRIMARY KEY AUTOINCREMENT, {TS}, source TEXT NOT NULL, run_id INTEGER,
        book TEXT NOT NULL, equity REAL NOT NULL, UNIQUE (source, run_id, event_ts, book), {TS_CHECK}""",
    "market_bars": f"""id INTEGER PRIMARY KEY AUTOINCREMENT, {TS}, root TEXT NOT NULL, contract TEXT,
        close REAL NOT NULL, panama_close REAL, f_tilde REAL, g_tilde REAL, f_vel REAL, direction REAL,
        iv30_pct REAL, regime TEXT, structural_stress INTEGER, UNIQUE (root, event_ts), {TS_CHECK}""",
    "external_refs": f"""id INTEGER PRIMARY KEY AUTOINCREMENT, {TS}, source TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('peer','etf','index','cot','vol','engine')), root TEXT,
        metric TEXT NOT NULL, value REAL NOT NULL, provenance_url TEXT, fetch_ts TEXT NOT NULL, {TS_CHECK}""",
    "effectiveness_snapshots": f"""id INTEGER PRIMARY KEY AUTOINCREMENT, {TS}, ts TEXT NOT NULL, batch TEXT NOT NULL,
        lens TEXT NOT NULL, window_start TEXT, window_end TEXT, book TEXT NOT NULL, sharpe REAL, sortino REAL,
        calmar REAL, max_dd REAL, hit_rate REAL, turnover REAL, margin_util REAL, brier REAL, n_obs INTEGER,
        total_return REAL, excess_vs_tbill REAL, beats_tbill INTEGER, extra_json TEXT NOT NULL DEFAULT '{{}}',
        inputs_hash TEXT NOT NULL, {TS_CHECK}""",
    "drift_checks": f"""id INTEGER PRIMARY KEY AUTOINCREMENT, {TS}, batch TEXT NOT NULL, series TEXT NOT NULL,
        n INTEGER NOT NULL, k REAL, h REAL, s_pos REAL, s_neg REAL, alarm INTEGER NOT NULL, alarm_index INTEGER,
        mean REAL, sd REAL, inputs_hash TEXT NOT NULL, {TS_CHECK}""",
    "trials_registry": f"""trial_no INTEGER PRIMARY KEY AUTOINCREMENT, {TS}, hyp_id TEXT NOT NULL,
        spec_hash TEXT NOT NULL, metric TEXT NOT NULL, threshold REAL NOT NULL, kind TEXT NOT NULL, {TS_CHECK}""",
    "hypotheses": f"""id INTEGER PRIMARY KEY AUTOINCREMENT, {TS}, hyp_id TEXT NOT NULL, version INTEGER NOT NULL,
        created_ts TEXT NOT NULL, motivation TEXT NOT NULL, target TEXT NOT NULL, mutation_json TEXT NOT NULL,
        prior REAL NOT NULL, success_criteria_json TEXT NOT NULL, falsification TEXT NOT NULL,
        risk_budget_json TEXT NOT NULL, max_duration_days INTEGER NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('open','testing','falsified','recommended','retired','ambiguous')),
        origin TEXT NOT NULL CHECK (origin IN ('analyst','reference','operator','pivot')),
        spec_hash TEXT NOT NULL, trial_no INTEGER NOT NULL, UNIQUE (hyp_id, version), {TS_CHECK}""",
    "experiments": f"""id INTEGER PRIMARY KEY AUTOINCREMENT, {TS}, exp_id TEXT NOT NULL, hyp_id TEXT NOT NULL,
        opened_ts TEXT NOT NULL, closed_ts TEXT, mode TEXT NOT NULL CHECK (mode IN ('ledger','replay')),
        challenger_name TEXT NOT NULL, paired_champion_window TEXT, status TEXT NOT NULL,
        result_json TEXT NOT NULL DEFAULT '{{}}', correction_method TEXT, {TS_CHECK}""",
    "decisions": f"""id INTEGER PRIMARY KEY AUTOINCREMENT, {TS}, decision_id TEXT NOT NULL, exp_id TEXT NOT NULL,
        ts TEXT NOT NULL, outcome TEXT NOT NULL CHECK (outcome IN ('PROMOTE','EXTEND','FALSIFY','AMBIGUOUS')),
        gate_report_json TEXT NOT NULL, veto_deadline_ts TEXT,
        applied_ts TEXT CHECK (applied_ts IS NULL), {TS_CHECK}""",
    "mutations": f"""id INTEGER PRIMARY KEY AUTOINCREMENT, {TS}, mutation_id TEXT, decision_id TEXT, ts TEXT,
        api_call_json TEXT, snapshot_before_json TEXT, snapshot_after_json TEXT, canary INTEGER,
        rollback_state TEXT, {TS_CHECK}""",
    "proposals": f"""id INTEGER PRIMARY KEY AUTOINCREMENT, {TS}, proposal_id TEXT NOT NULL, decision_id TEXT NOT NULL,
        hyp_id TEXT NOT NULL, spec_hash TEXT NOT NULL, target TEXT NOT NULL, mutation_json TEXT NOT NULL,
        risk_budget_json TEXT NOT NULL, rollback_triggers_json TEXT NOT NULL,
        status TEXT NOT NULL CHECK (
            status IN ('proposed','veto_pending','canary_active','promoted','rolled_back','vetoed','rejected')
        ),
        veto_deadline_ts TEXT, gate_report_json TEXT NOT NULL DEFAULT '{{}}',
        stitch_report_json TEXT NOT NULL DEFAULT '{{}}', {TS_CHECK}""",
    "canary_runs": f"""id INTEGER PRIMARY KEY AUTOINCREMENT, {TS}, canary_id TEXT NOT NULL, proposal_id TEXT NOT NULL,
        decision_id TEXT NOT NULL, hyp_id TEXT NOT NULL, sleeve_id TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('active','promoted','rolled_back','aborted')),
        api_call_json TEXT NOT NULL DEFAULT '{{}}', snapshot_before_json TEXT NOT NULL DEFAULT '{{}}',
        snapshot_after_json TEXT NOT NULL DEFAULT '{{}}', risk_budget_json TEXT NOT NULL DEFAULT '{{}}',
        rollback_triggers_json TEXT NOT NULL DEFAULT '{{}}', metrics_json TEXT NOT NULL DEFAULT '{{}}',
        rollback_reason TEXT, {TS_CHECK}""",
    "pivots": f"""id INTEGER PRIMARY KEY AUTOINCREMENT, {TS}, pivot_id TEXT NOT NULL, ts TEXT NOT NULL,
        trigger TEXT NOT NULL, belief_before TEXT, belief_after TEXT, evidence_json TEXT NOT NULL,
        world_model_version_from INTEGER, world_model_version_to INTEGER, action TEXT NOT NULL,
        reversible INTEGER NOT NULL DEFAULT 1, {TS_CHECK}""",
    "world_model": f"""id INTEGER PRIMARY KEY AUTOINCREMENT, {TS}, version INTEGER NOT NULL UNIQUE,
        written_ts TEXT NOT NULL, body_md TEXT NOT NULL, written_by TEXT NOT NULL, {TS_CHECK}""",
    "interrupts": f"""id INTEGER PRIMARY KEY AUTOINCREMENT, {TS}, kind TEXT NOT NULL, severity TEXT NOT NULL,
        source TEXT, value REAL, {TS_CHECK}""",
    "audit_log": f"""id INTEGER PRIMARY KEY AUTOINCREMENT, {TS}, actor TEXT NOT NULL, action TEXT NOT NULL,
        payload_hash TEXT NOT NULL, superseded_by INTEGER, target_table TEXT, target_id INTEGER,
        payload_json TEXT NOT NULL DEFAULT '{{}}', {TS_CHECK}""",
}

EXTRA_SQL = [
    # pre-registration lock: a hypothesis version may change status, never its locked spec
    """CREATE TRIGGER IF NOT EXISTS hyp_spec_locked BEFORE INSERT ON hypotheses
       WHEN EXISTS (SELECT 1 FROM hypotheses h WHERE h.hyp_id = NEW.hyp_id AND h.spec_hash != NEW.spec_hash)
       BEGIN SELECT RAISE(ABORT, 'pre-registered spec is locked'); END""",
    "CREATE INDEX IF NOT EXISTS ix_tel_avail ON telemetry(available_ts)",
    "CREATE INDEX IF NOT EXISTS ix_eff_batch ON effectiveness_snapshots(batch)",
    "CREATE INDEX IF NOT EXISTS ix_bars_root ON market_bars(root, event_ts)",
    "CREATE INDEX IF NOT EXISTS ix_hyp ON hypotheses(hyp_id, version)",
    "CREATE INDEX IF NOT EXISTS ix_exp ON experiments(exp_id)",
    "CREATE INDEX IF NOT EXISTS ix_prop ON proposals(proposal_id, id)",
    "CREATE INDEX IF NOT EXISTS ix_canary ON canary_runs(canary_id, id)",
]

_NO_APPLIER_TRIGGER = (
    "CREATE TRIGGER IF NOT EXISTS mutations_no_applier BEFORE INSERT ON mutations "
    "BEGIN SELECT RAISE(ABORT, 'read-only sentinel: no Applier'); END"
)


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime | str | None) -> str:
    """Canonical UTC ISO-8601 (microseconds) so lexical order == time order."""
    if dt is None:
        dt = utcnow()
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="microseconds")


def canon(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def content_hash(obj: Any) -> str:
    return hashlib.sha256(canon(obj).encode()).hexdigest()


class AppendOnlyViolation(RuntimeError):
    pass


class Archivist:
    def __init__(self, path: Path | str, *, allow_mutations: bool = False) -> None:
        self.path = Path(path) if str(path) != ":memory:" else path
        self.allow_mutations = bool(allow_mutations)
        self._db = connect(path)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._init()

    def _init(self) -> None:
        with self._lock:
            for name, cols in TABLES.items():
                self._db.execute(f"CREATE TABLE IF NOT EXISTS {name} ({cols})")
                for op in ("UPDATE", "DELETE"):
                    self._db.execute(
                        f"CREATE TRIGGER IF NOT EXISTS {name}_no_{op.lower()} BEFORE {op} ON {name} "
                        f"BEGIN SELECT RAISE(ABORT, 'append-only: {op} on {name} refused'); END"
                    )
            for sql in EXTRA_SQL:
                self._db.execute(sql)
            if self.allow_mutations:
                # P3 closed-loop mode: allow append-only rows in `mutations` (UPDATE/DELETE still refused)
                self._db.execute("DROP TRIGGER IF EXISTS mutations_no_applier")
            else:
                self._db.execute(_NO_APPLIER_TRIGGER)
            self._db.commit()

    # ---- writes (INSERT only) ---------------------------------------------------------
    def append_many(
        self,
        table: str,
        rows: Iterable[Mapping[str, Any]],
        *,
        event_ts: datetime | str | None = None,
        publish_ts: datetime | str | None = None,
        or_ignore: bool = False,
    ) -> list[int]:
        """Insert rows in one transaction; ``available_ts`` is stamped at commit time by Sentinel."""
        if table not in TABLES:
            raise KeyError(table)
        rows = list(rows)
        if not rows:
            return []
        ids: list[int] = []

        def _do() -> None:
            ids.clear()
            avail = iso(utcnow())
            with self._lock:
                try:
                    for r in rows:
                        rec = dict(r)
                        rec.setdefault("event_ts", iso(event_ts) if event_ts is not None else avail)
                        rec["event_ts"] = iso(rec["event_ts"])
                        rec.setdefault("publish_ts", iso(publish_ts) if publish_ts is not None else avail)
                        rec["publish_ts"] = min(iso(rec["publish_ts"]), avail)
                        rec["available_ts"] = avail
                        cols = ",".join(rec)
                        q = ",".join("?" for _ in rec)
                        verb = "INSERT OR IGNORE" if or_ignore else "INSERT"
                        cur = self._db.execute(f"{verb} INTO {table} ({cols}) VALUES ({q})", list(rec.values()))
                        ids.append((cur.lastrowid or 0) if cur.rowcount > 0 else 0)
                    self._db.commit()
                except sqlite3.IntegrityError as exc:
                    self._db.rollback()
                    if "append-only" in str(exc) or "locked" in str(exc) or "Applier" in str(exc):
                        raise AppendOnlyViolation(str(exc)) from exc
                    raise
                except Exception:
                    self._db.rollback()
                    raise

        retry_locked(_do)
        return ids

    def append(self, table: str, row: Mapping[str, Any], **kw: Any) -> int:
        return self.append_many(table, [row], **kw)[0]

    def supersede(self, table: str, old_id: int, new_row: Mapping[str, Any], actor: str, reason: str) -> int:
        """Correction without editing: append the new row and an audit row linking old -> new."""
        new_id = self.append(table, new_row)
        payload = {"table": table, "old_id": old_id, "new_id": new_id, "reason": reason}
        self.append(
            "audit_log",
            {
                "actor": actor,
                "action": "supersede",
                "payload_hash": content_hash(payload),
                "superseded_by": new_id,
                "target_table": table,
                "target_id": old_id,
                "payload_json": canon(payload),
            },
        )
        return new_id

    def audit(self, actor: str, action: str, payload: Mapping[str, Any]) -> int:
        return self.append(
            "audit_log",
            {"actor": actor, "action": action, "payload_hash": content_hash(payload), "payload_json": canon(payload)},
        )

    # ---- reads ----------------------------------------------------------------------
    def query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._db.execute(sql, list(params)))

    def scalar(self, sql: str, params: Iterable[Any] = ()) -> Any:
        rows = self.query(sql, params)
        return rows[0][0] if rows else None

    def raw(self) -> sqlite3.Connection:
        """Direct connection (tests use it to prove UPDATE/DELETE are refused)."""
        return self._db

    def close(self) -> None:
        with self._lock:
            self._db.close()
