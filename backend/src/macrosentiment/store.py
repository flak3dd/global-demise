"""SQLite WAL persistence for PIT records, news items, trials registry, rolls, ledgers, and recovery (§9)."""

from __future__ import annotations

import json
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
CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id, id);
CREATE INDEX IF NOT EXISTS idx_pit_avail ON pit_records(series, available_ts);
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
    ) -> None:
        self._db.execute(
            "INSERT INTO fills (run_id, ts, symbol, contract, sleeve, qty, price, commission, reason, tag, "
            "origin, config_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                self.run_id, ts, symbol, contract, sleeve, qty, price, commission, reason, tag,
                self.origin, self.config_hash,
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
        row = self._db.execute("SELECT COUNT(*) FROM trials_registry").fetchone()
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

    def commit(self) -> None:
        retry_locked(self._db.commit)

    def close(self) -> None:
        self._db.commit()
        self._db.close()
