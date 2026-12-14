"""SQLite WAL persistence for PIT records, news items, trials registry, rolls, ledgers, and recovery (§9)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from macrosentiment.sqlite_util import connect, retry_locked

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    config TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    level TEXT NOT NULL,
    message TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    ts TEXT NOT NULL,
    symbol TEXT NOT NULL,
    contract TEXT NOT NULL DEFAULT '',
    sleeve TEXT NOT NULL DEFAULT 'direction',
    qty INTEGER NOT NULL,
    price REAL NOT NULL,
    commission REAL NOT NULL,
    reason TEXT NOT NULL,
    tag TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rolls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    ts TEXT NOT NULL,
    root TEXT NOT NULL,
    from_contract TEXT NOT NULL,
    to_contract TEXT NOT NULL,
    qty INTEGER NOT NULL,
    state TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pit_records (
    series TEXT NOT NULL,
    event_ts TEXT NOT NULL,
    publish_ts TEXT NOT NULL,
    available_ts TEXT NOT NULL,
    vintage INTEGER NOT NULL DEFAULT 0,
    value REAL NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (series, event_ts, vintage)
);
CREATE TABLE IF NOT EXISTS news_items (
    item_id TEXT PRIMARY KEY,
    publish_ts TEXT NOT NULL,
    available_ts TEXT NOT NULL,
    source TEXT NOT NULL,
    headline TEXT NOT NULL,
    channel TEXT NOT NULL,
    commodities TEXT NOT NULL,
    urgency REAL NOT NULL,
    cluster_id TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trials_registry (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    phase TEXT NOT NULL,
    category TEXT NOT NULL,
    commodity TEXT NOT NULL,
    params TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS equity (
    run_id INTEGER NOT NULL,
    ts TEXT NOT NULL,
    equity REAL NOT NULL,
    ledgers TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (run_id, ts)
);
CREATE TABLE IF NOT EXISTS state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE TABLE IF NOT EXISTS alert_devices (
    device_token TEXT PRIMARY KEY,
    bundle_id TEXT NOT NULL DEFAULT 'ai.macrosentiment.ios',
    sandbox INTEGER NOT NULL DEFAULT 0,
    device_name TEXT NOT NULL DEFAULT '',
    enabled_kinds TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE TABLE IF NOT EXISTS audit_log (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    config_hash TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS audit_log_no_update BEFORE UPDATE ON audit_log BEGIN
    SELECT RAISE(ABORT, 'audit_log is immutable');
END;
CREATE TRIGGER IF NOT EXISTS audit_log_no_delete BEFORE DELETE ON audit_log BEGIN
    SELECT RAISE(ABORT, 'audit_log is immutable');
END;
CREATE TABLE IF NOT EXISTS oms_orders (
    client_order_id TEXT PRIMARY KEY,
    broker_order_id TEXT NOT NULL DEFAULT '',
    stop_order_id TEXT NOT NULL DEFAULT '',
    target_order_id TEXT NOT NULL DEFAULT '',
    root TEXT NOT NULL,
    exec_symbol TEXT NOT NULL,
    contract TEXT NOT NULL,
    sleeve TEXT NOT NULL,
    hypothesis TEXT NOT NULL,
    side TEXT NOT NULL,
    qty INTEGER NOT NULL,
    filled_qty INTEGER NOT NULL DEFAULT 0,
    avg_fill_price REAL NOT NULL DEFAULT 0.0,
    stop_price REAL NOT NULL DEFAULT 0.0,
    target_price REAL,
    status TEXT NOT NULL,
    reject_reason TEXT NOT NULL DEFAULT '',
    created_ts TEXT NOT NULL,
    updated_ts TEXT NOT NULL,
    data TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS drop_copy_fills (
    fill_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    exec_symbol TEXT NOT NULL,
    contract TEXT NOT NULL,
    side TEXT NOT NULL,
    qty INTEGER NOT NULL,
    price REAL NOT NULL,
    commission REAL NOT NULL,
    ts TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'broker_drop_copy',
    ingested_ts TEXT NOT NULL,
    raw_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TRIGGER IF NOT EXISTS drop_copy_no_update BEFORE UPDATE ON drop_copy_fills BEGIN
    SELECT RAISE(ABORT, 'drop_copy_fills is immutable');
END;
CREATE TRIGGER IF NOT EXISTS drop_copy_no_delete BEFORE DELETE ON drop_copy_fills BEGIN
    SELECT RAISE(ABORT, 'drop_copy_fills is immutable');
END;
CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id, id);
CREATE INDEX IF NOT EXISTS idx_pit_avail ON pit_records(series, available_ts);
CREATE INDEX IF NOT EXISTS idx_audit_kind ON audit_log(kind, seq);
CREATE INDEX IF NOT EXISTS idx_oms_status ON oms_orders(status);
"""


class Store:
    def __init__(self, path: Path | str) -> None:
        self._db = connect(path)
        retry_locked(lambda: self._db.executescript(_SCHEMA))
        self._migrate_columns()
        self.run_id: int = 0
        # Provenance stamped on every new fill/trade/equity row (the engine flips origin to 'live' after warm-up).
        self.origin: str = "replay"
        self.config_hash: str | None = None
        row = self._db.execute("SELECT entry_hash FROM audit_log ORDER BY seq DESC LIMIT 1").fetchone()
        self._last_audit_hash: str = str(row[0]) if row else ("0" * 64)
        # The audit chain is read-modify-write on ``_last_audit_hash``; the engine (warm-up/step thread) and the API
        # (request threads) both append, so serialise appends or two writers can link to the same prev_hash.
        self._audit_lock = threading.RLock()

    def _migrate_columns(self) -> None:
        """Idempotently add v3.2 columns when opening an older SQLite database."""
        fill_cols = {r[1] for r in self._db.execute("PRAGMA table_info(fills)").fetchall()}
        if "contract" not in fill_cols:
            self._db.execute("ALTER TABLE fills ADD COLUMN contract TEXT NOT NULL DEFAULT ''")
        if "sleeve" not in fill_cols:
            self._db.execute("ALTER TABLE fills ADD COLUMN sleeve TEXT NOT NULL DEFAULT 'direction'")
        eq_cols = {r[1] for r in self._db.execute("PRAGMA table_info(equity)").fetchall()}
        if "ledgers" not in eq_cols:
            self._db.execute("ALTER TABLE equity ADD COLUMN ledgers TEXT NOT NULL DEFAULT '{}'")
        # Provenance tags (additive, nullable: rows written before this migration stay NULL = "untagged"; nothing is
        # ever rewritten). origin: 'replay' (warm-up replay / backtest) | 'live' (post-warm-up, paper-live session).
        for table in ("fills", "trades", "equity"):
            cols = {r[1] for r in self._db.execute(f"PRAGMA table_info({table})").fetchall()}
            if "origin" not in cols:
                self._db.execute(f"ALTER TABLE {table} ADD COLUMN origin TEXT DEFAULT NULL")
            if "config_hash" not in cols:
                self._db.execute(f"ALTER TABLE {table} ADD COLUMN config_hash TEXT DEFAULT NULL")
        # World-risk provenance link (additive, nullable): the prov_bar_inputs.decision_id behind the fill.
        fill_cols = {r[1] for r in self._db.execute("PRAGMA table_info(fills)").fetchall()}
        if "decision_id" not in fill_cols:
            self._db.execute("ALTER TABLE fills ADD COLUMN decision_id TEXT DEFAULT NULL")
        self._db.commit()

    def start_run(self, config: dict[str, Any]) -> int:
        cur = self._db.execute("INSERT INTO runs (config) VALUES (?)", (json.dumps(config, default=str),))
        self._db.commit()
        self.run_id = int(cur.lastrowid or 0)
        return self.run_id

    def add_event(self, ts: str, kind: str, level: str, message: str, data: dict[str, Any]) -> int:
        cur = self._db.execute(
            "INSERT INTO events (run_id, ts, kind, level, message, data) VALUES (?,?,?,?,?,?)",
            (self.run_id, ts, kind, level, message, json.dumps(data, default=str)),
        )
        return int(cur.lastrowid or 0)

    def add_fill(
        self,
        ts: str,
        symbol: str,
        qty: float,
        price: float,
        commission: float,
        reason: str,
        tag: str,
        contract: str = "",
        sleeve: str = "direction",
        decision_id: str | None = None,
    ) -> None:
        self._db.execute(
            "INSERT INTO fills (run_id, ts, symbol, contract, sleeve, qty, price, commission, reason, tag, "
            "origin, config_hash, decision_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                self.run_id, ts, symbol, contract, sleeve, qty, price, commission, reason, tag,
                self.origin, self.config_hash, decision_id,
            ),
        )

    def add_trade(self, data: dict[str, Any]) -> None:
        self._db.execute(
            "INSERT INTO trades (run_id, data, origin, config_hash) VALUES (?, ?, ?, ?)",
            (self.run_id, json.dumps(data, default=str), self.origin, self.config_hash),
        )

    def add_roll(
        self,
        ts: str,
        root: str,
        from_contract: str,
        to_contract: str,
        qty: float,
        state: str,
        data: dict[str, Any],
    ) -> None:
        self._db.execute(
            "INSERT INTO rolls (run_id, ts, root, from_contract, to_contract, qty, state, data) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                self.run_id,
                ts,
                root,
                from_contract,
                to_contract,
                qty,
                state,
                json.dumps(data, default=str),
            ),
        )

    def add_pit_record(
        self,
        series: str,
        event_ts: str,
        publish_ts: str,
        available_ts: str,
        value: float,
        vintage: int = 0,
        source: str = "",
    ) -> None:
        self._db.execute(
            "INSERT OR IGNORE INTO pit_records "
            "(series, event_ts, publish_ts, available_ts, vintage, value, source) VALUES (?,?,?,?,?,?,?)",
            (series, event_ts, publish_ts, available_ts, vintage, value, source),
        )

    def add_news_item(
        self,
        item_id: str,
        publish_ts: str,
        available_ts: str,
        source: str,
        headline: str,
        channel: str,
        commodities: list[str],
        urgency: float,
        cluster_id: str,
        data: dict[str, Any],
    ) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO news_items "
            "(item_id, publish_ts, available_ts, source, headline, channel, commodities, urgency, cluster_id, data) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                item_id,
                publish_ts,
                available_ts,
                source,
                headline,
                channel,
                json.dumps(commodities),
                urgency,
                cluster_id,
                json.dumps(data, default=str),
            ),
        )

    def add_trial(self, ts: str, phase: str, category: str, commodity: str, params: dict[str, Any]) -> int:
        cur = self._db.execute(
            "INSERT INTO trials_registry (ts, phase, category, commodity, params) VALUES (?,?,?,?,?)",
            (ts, phase, category, commodity, json.dumps(params, default=str)),
        )
        return int(cur.lastrowid or 0)

    def count_trials(self) -> int:
        """Research-expenditure counter (feeds Sentinel's trials_M). Engine-restart regime calibrations
        (``category='quantile_remap'``) are infrastructure logs, not strategy trials, and are excluded."""
        row = self._db.execute("SELECT COUNT(*) FROM trials_registry WHERE category != 'quantile_remap'").fetchone()
        return int(row[0]) if row else 0

    def add_equity(self, ts: str, equity: float, ledgers: dict[str, float] | None = None) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO equity (run_id, ts, equity, ledgers, origin, config_hash) VALUES (?,?,?,?,?,?)",
            (self.run_id, ts, equity, json.dumps(ledgers or {}), self.origin, self.config_hash),
        )

    def put_state(self, key: str, value: dict[str, Any]) -> None:
        self._db.execute(
            "INSERT INTO state (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
            "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ', 'now')",
            (key, json.dumps(value, default=str)),
        )

    def get_state(self, key: str) -> dict[str, Any] | None:
        row = self._db.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def upsert_alert_device(
        self,
        device_token: str,
        *,
        bundle_id: str = "ai.macrosentiment.ios",
        sandbox: bool = False,
        device_name: str = "",
        enabled_kinds: list[str] | None = None,
    ) -> None:
        retry_locked(
            lambda: self._db.execute(
                "INSERT INTO alert_devices (device_token, bundle_id, sandbox, device_name, enabled_kinds) "
                "VALUES (?,?,?,?,?) "
                "ON CONFLICT(device_token) DO UPDATE SET bundle_id=excluded.bundle_id, sandbox=excluded.sandbox, "
                "device_name=excluded.device_name, enabled_kinds=excluded.enabled_kinds, "
                "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ', 'now')",
                (
                    device_token,
                    bundle_id,
                    int(bool(sandbox)),
                    device_name,
                    json.dumps(enabled_kinds or []),
                ),
            )
        )
        self.commit()

    def remove_alert_device(self, device_token: str) -> bool:
        cur = retry_locked(
            lambda: self._db.execute("DELETE FROM alert_devices WHERE device_token = ?", (device_token,))
        )
        self.commit()
        return bool(cur.rowcount)

    def list_alert_devices(self) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT device_token, bundle_id, sandbox, device_name, enabled_kinds, updated_at "
            "FROM alert_devices ORDER BY updated_at DESC"
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                kinds = json.loads(r[4] or "[]")
            except ValueError:
                kinds = []
            out.append(
                {
                    "device_token": str(r[0]),
                    "bundle_id": str(r[1]),
                    "sandbox": bool(r[2]),
                    "device_name": str(r[3]),
                    "enabled_kinds": kinds if isinstance(kinds, list) else [],
                    "updated_at": str(r[5]),
                }
            )
        return out

    def recent_events(self, limit: int = 200) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT id, ts, kind, level, message, data FROM events WHERE run_id = ? ORDER BY id DESC LIMIT ?",
            (self.run_id, limit),
        ).fetchall()
        return [
            {
                "id": r[0],
                "ts": r[1],
                "kind": r[2],
                "level": r[3],
                "message": r[4],
                "data": json.loads(r[5]),
            }
            for r in rows
        ]

    def recent_trades(self, limit: int = 200, origin: str | None = None) -> list[dict[str, Any]]:
        """Closed trades of this run, newest first. ``origin`` ('live' | 'replay') filters by provenance tag."""
        if origin is None:
            rows = self._db.execute(
                "SELECT data FROM trades WHERE run_id = ? ORDER BY id DESC LIMIT ?",
                (self.run_id, limit),
            ).fetchall()
        else:
            rows = self._db.execute(
                "SELECT data FROM trades WHERE run_id = ? AND origin = ? ORDER BY id DESC LIMIT ?",
                (self.run_id, origin, limit),
            ).fetchall()
        return [json.loads(r[0]) for r in rows]

    def counts_by_origin(self, table: str = "fills", run_id: int | None = None) -> dict[str, int]:
        """Row counts per provenance tag ('untagged' = rows that predate the origin column) for fills/trades/equity.

        ``run_id=None`` pools every run - use the tag (not the pooled total) when judging live paper performance."""
        if table not in {"fills", "trades", "equity"}:
            raise ValueError(f"unsupported table {table!r}")
        where, args = ("", ()) if run_id is None else ("WHERE run_id = ?", (run_id,))
        rows = self._db.execute(
            f"SELECT COALESCE(origin, 'untagged'), COUNT(*) FROM {table} {where} GROUP BY 1", args
        ).fetchall()
        return {str(k): int(n) for k, n in rows}

    def recent_news(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT data FROM news_items ORDER BY available_ts DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [json.loads(r[0]) for r in rows]

    # ---- Immutable Audit Trail, Durable OMS Orders, Drop-Copy & Online Backup ----------------

    def append_audit(
        self,
        *,
        ts: str,
        kind: str,
        payload: dict[str, Any],
        config_hash: str | None = None,
    ) -> tuple[int, str]:
        """Append a tamper-evident, hash-chained record to the immutable ``audit_log`` table."""
        cfg_h = config_hash if config_hash is not None else (self.config_hash or "")
        canon = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        with self._audit_lock:
            prev_h = self._last_audit_hash
            material = f"{prev_h}|{self.run_id}|{ts}|{kind}|{cfg_h}|{canon}".encode()
            entry_h = hashlib.sha256(material).hexdigest()
            cur = retry_locked(
                lambda: self._db.execute(
                    "INSERT INTO audit_log (run_id, ts, kind, config_hash, payload, prev_hash, entry_hash) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (self.run_id, ts, kind, cfg_h, canon, prev_h, entry_h),
                )
            )
            self._last_audit_hash = entry_h
        return int(cur.lastrowid or 0), entry_h

    def recent_audit(self, limit: int = 200, kind: str | None = None) -> list[dict[str, Any]]:
        if kind:
            rows = self._db.execute(
                "SELECT seq, run_id, ts, kind, config_hash, payload, prev_hash, entry_hash "
                "FROM audit_log WHERE kind = ? ORDER BY seq DESC LIMIT ?",
                (kind, limit),
            ).fetchall()
        else:
            rows = self._db.execute(
                "SELECT seq, run_id, ts, kind, config_hash, payload, prev_hash, entry_hash "
                "FROM audit_log ORDER BY seq DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "seq": int(r[0]),
                "run_id": int(r[1]),
                "ts": str(r[2]),
                "kind": str(r[3]),
                "config_hash": str(r[4]),
                "payload": json.loads(r[5]),
                "prev_hash": str(r[6]),
                "entry_hash": str(r[7]),
            }
            for r in reversed(rows)
        ]

    def verify_audit_chain(self) -> tuple[bool, int, str]:
        """Verify cryptographic integrity of the entire ``audit_log`` hash chain."""
        with self._audit_lock:
            rows = self._db.execute(
                "SELECT seq, run_id, ts, kind, config_hash, payload, prev_hash, entry_hash FROM audit_log "
                "ORDER BY seq ASC"
            ).fetchall()
        expected_prev = "0" * 64
        for r in rows:
            seq, run_id, ts, kind, cfg_h, payload, prev_h, entry_h = r
            if prev_h != expected_prev:
                return False, int(seq), f"broken prev_hash at seq={seq}"
            material = f"{prev_h}|{run_id}|{ts}|{kind}|{cfg_h}|{payload}".encode()
            recomputed = hashlib.sha256(material).hexdigest()
            if recomputed != entry_h:
                return False, int(seq), f"entry_hash mismatch at seq={seq}"
            expected_prev = entry_h
        return True, len(rows), "ok"

    def upsert_oms_order(self, rec: dict[str, Any]) -> None:
        retry_locked(
            lambda: self._db.execute(
                "INSERT INTO oms_orders "
                "(client_order_id, broker_order_id, stop_order_id, target_order_id, root, exec_symbol, contract, "
                "sleeve, hypothesis, side, qty, filled_qty, avg_fill_price, stop_price, target_price, status, "
                "reject_reason, created_ts, updated_ts, data) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(client_order_id) DO UPDATE SET "
                "broker_order_id=excluded.broker_order_id, stop_order_id=excluded.stop_order_id, "
                "target_order_id=excluded.target_order_id, filled_qty=excluded.filled_qty, "
                "avg_fill_price=excluded.avg_fill_price, stop_price=excluded.stop_price, "
                "target_price=excluded.target_price, status=excluded.status, "
                "reject_reason=excluded.reject_reason, updated_ts=excluded.updated_ts, data=excluded.data",
                (
                    rec["client_order_id"],
                    rec.get("broker_order_id", ""),
                    rec.get("stop_order_id", ""),
                    rec.get("target_order_id", ""),
                    rec["root"],
                    rec["exec_symbol"],
                    rec["contract"],
                    rec["sleeve"],
                    rec["hypothesis"],
                    rec["side"],
                    int(rec["qty"]),
                    int(rec.get("filled_qty", 0)),
                    float(rec.get("avg_fill_price", 0.0)),
                    float(rec.get("stop_price", 0.0)),
                    rec.get("target_price"),
                    rec["status"],
                    rec.get("reject_reason", ""),
                    rec["created_ts"],
                    rec["updated_ts"],
                    json.dumps(rec.get("data", {}), default=str),
                ),
            )
        )

    def load_oms_orders(self) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT client_order_id, broker_order_id, stop_order_id, target_order_id, root, exec_symbol, contract, "
            "sleeve, hypothesis, side, qty, filled_qty, avg_fill_price, stop_price, target_price, status, "
            "reject_reason, created_ts, updated_ts, data FROM oms_orders ORDER BY created_ts ASC"
        ).fetchall()
        return [
            {
                "client_order_id": str(r[0]),
                "broker_order_id": str(r[1]),
                "stop_order_id": str(r[2]),
                "target_order_id": str(r[3]),
                "root": str(r[4]),
                "exec_symbol": str(r[5]),
                "contract": str(r[6]),
                "sleeve": str(r[7]),
                "hypothesis": str(r[8]),
                "side": str(r[9]),
                "qty": int(r[10]),
                "filled_qty": int(r[11]),
                "avg_fill_price": float(r[12]),
                "stop_price": float(r[13]),
                "target_price": float(r[14]) if r[14] is not None else None,
                "status": str(r[15]),
                "reject_reason": str(r[16]),
                "created_ts": str(r[17]),
                "updated_ts": str(r[18]),
                "data": json.loads(r[19] or "{}"),
            }
            for r in rows
        ]

    def ingest_drop_copy_fill(
        self,
        *,
        fill_id: str,
        order_id: str,
        exec_symbol: str,
        contract: str,
        side: str,
        qty: int,
        price: float,
        commission: float,
        ts: str,
        source: str = "broker_drop_copy",
        raw: dict[str, Any] | None = None,
    ) -> bool:
        """Independently ingest an execution report into immutable ``drop_copy_fills`` (idempotent on ``fill_id``)."""
        now_iso = datetime.now(UTC).isoformat()
        cur = retry_locked(
            lambda: self._db.execute(
                "INSERT OR IGNORE INTO drop_copy_fills "
                "(fill_id, order_id, exec_symbol, contract, side, qty, price, commission, ts, source, ingested_ts, "
                "raw_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    fill_id,
                    order_id,
                    exec_symbol,
                    contract,
                    side.upper(),
                    int(qty),
                    float(price),
                    float(commission),
                    ts,
                    source,
                    now_iso,
                    json.dumps(raw or {}, default=str),
                ),
            )
        )
        inserted = bool(cur.rowcount)
        if inserted:
            self.append_audit(
                ts=now_iso,
                kind="drop_copy",
                payload={
                    "fill_id": fill_id,
                    "order_id": order_id,
                    "exec_symbol": exec_symbol,
                    "contract": contract,
                    "side": side.upper(),
                    "qty": int(qty),
                    "price": float(price),
                    "commission": float(commission),
                    "exec_ts": ts,
                    "source": source,
                },
            )
        self.commit()
        return inserted

    def list_drop_copy_fills(self, limit: int = 500) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT fill_id, order_id, exec_symbol, contract, side, qty, price, commission, ts, source, ingested_ts "
            "FROM drop_copy_fills ORDER BY ts DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            {
                "fill_id": str(r[0]),
                "order_id": str(r[1]),
                "exec_symbol": str(r[2]),
                "contract": str(r[3]),
                "side": str(r[4]),
                "qty": int(r[5]),
                "price": float(r[6]),
                "commission": float(r[7]),
                "ts": str(r[8]),
                "source": str(r[9]),
                "ingested_ts": str(r[10]),
            }
            for r in reversed(rows)
        ]

    def backup_to(self, dest_path: Path | str) -> dict[str, Any]:
        """Hot online SQLite backup via ``sqlite3.Connection.backup`` + ``PRAGMA integrity_check``."""
        target = Path(dest_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        self.commit()
        dst = sqlite3.connect(str(target))
        try:
            self._db.backup(dst)
            chk = dst.execute("PRAGMA integrity_check").fetchone()
            ok = bool(chk and str(chk[0]).lower() == "ok")
        finally:
            dst.close()
        return {
            "path": str(target),
            "bytes": target.stat().st_size if target.exists() else 0,
            "integrity_ok": ok,
            "ts": datetime.now(UTC).isoformat(),
        }

    def commit(self) -> None:
        retry_locked(self._db.commit)

    def close(self) -> None:
        self._db.commit()
        self._db.close()
