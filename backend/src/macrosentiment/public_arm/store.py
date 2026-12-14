"""Isolated SQLite WAL store for the Public Strategy Arm.

Uses its own database file (default ``data/public_strategy_arm.sqlite3``) completely separate
from the private live engine database, Sentinel research DB, and World Intel DB.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from macrosentiment.core.strategy_spec import CompiledStrategy, discover_manifests

HANDLE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS authors (
    author_id TEXT PRIMARY KEY,
    handle TEXT UNIQUE NOT NULL,
    display_name TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('author', 'admin')),
    key_prefix TEXT NOT NULL,
    key_salt TEXT NOT NULL,
    key_hash TEXT NOT NULL,
    created_ts TEXT NOT NULL,
    disabled INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_authors_key_prefix ON authors(key_prefix);

CREATE TABLE IF NOT EXISTS strategies (
    strategy_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES authors(author_id),
    name TEXT NOT NULL,
    description TEXT NOT NULL,
    version TEXT NOT NULL,
    visibility TEXT NOT NULL DEFAULT 'public' CHECK(visibility IN ('public', 'unlisted')),
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'archived', 'flagged')),
    latest_revision INTEGER NOT NULL DEFAULT 1,
    strategy_hash TEXT NOT NULL,
    manifest_yaml TEXT NOT NULL,
    manifest_json TEXT NOT NULL,
    world_risk_mode TEXT NOT NULL,
    n_tactical_rules INTEGER NOT NULL,
    universe_json TEXT NOT NULL,
    shadow_sleeve_id TEXT,
    created_ts TEXT NOT NULL,
    updated_ts TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_strategies_owner ON strategies(owner_id);
CREATE INDEX IF NOT EXISTS idx_strategies_status ON strategies(status, visibility);

CREATE TABLE IF NOT EXISTS strategy_revisions (
    revision_id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_id TEXT NOT NULL REFERENCES strategies(strategy_id) ON DELETE CASCADE,
    revision_num INTEGER NOT NULL,
    author_id TEXT NOT NULL REFERENCES authors(author_id),
    strategy_hash TEXT NOT NULL,
    version TEXT NOT NULL,
    change_note TEXT NOT NULL DEFAULT '',
    manifest_yaml TEXT NOT NULL,
    manifest_json TEXT NOT NULL,
    created_ts TEXT NOT NULL,
    UNIQUE(strategy_id, revision_num)
);

CREATE INDEX IF NOT EXISTS idx_revisions_strategy ON strategy_revisions(strategy_id, revision_num DESC);

CREATE TABLE IF NOT EXISTS backtest_jobs (
    job_id TEXT PRIMARY KEY,
    strategy_id TEXT NOT NULL REFERENCES strategies(strategy_id) ON DELETE CASCADE,
    revision_num INTEGER NOT NULL,
    strategy_hash TEXT NOT NULL,
    requested_by TEXT NOT NULL REFERENCES authors(author_id),
    status TEXT NOT NULL CHECK(status IN ('queued', 'running', 'completed', 'failed')),
    tier TEXT NOT NULL,
    margin_model TEXT NOT NULL,
    fractional INTEGER NOT NULL,
    walk_forward INTEGER NOT NULL,
    n_folds INTEGER NOT NULL,
    created_ts TEXT NOT NULL,
    started_ts TEXT,
    finished_ts TEXT,
    result_json TEXT,
    error TEXT
);

CREATE INDEX IF NOT EXISTS idx_jobs_strategy ON backtest_jobs(strategy_id, created_ts DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON backtest_jobs(status);
"""


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _hash_key(api_key: str, salt: str) -> str:
    return hashlib.sha256(f"{salt}:{api_key}".encode()).hexdigest()


def _safe_float(val: Any, ndigits: int = 4) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return round(float(val), ndigits)
    return None


def sanitize_backtest_payload(
    raw_result: dict[str, Any],
    raw_wf: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Strip all USD balances/cash/fees and project strictly percentage/ratio/count metrics."""
    hyp_summary: dict[str, dict[str, Any]] = {}
    raw_hyps = raw_result.get("hypotheses")
    if isinstance(raw_hyps, dict):
        for hyp_id, stats in raw_hyps.items():
            if not isinstance(stats, dict):
                continue
            hyp_summary[str(hyp_id)] = {
                "trades": int(stats.get("trades", 0) or 0),
                "win_rate": _safe_float(stats.get("win_rate"), 4),
                "avg_r": _safe_float(stats.get("avg_r"), 4),
            }

    sanitized: dict[str, Any] = {
        "dataset": str(raw_result.get("dataset", "")),
        "margin_model": str(raw_result.get("margin_model", "cfd")),
        "fractional": bool(raw_result.get("fractional", True)),
        "n_days": int(raw_result.get("n_days", 0) or 0),
        "total_return_pct": _safe_float(raw_result.get("total_return_pct"), 3),
        "cagr_pct": _safe_float(raw_result.get("cagr_pct"), 3),
        "sharpe": _safe_float(raw_result.get("sharpe"), 3),
        "sortino": _safe_float(raw_result.get("sortino"), 3),
        "calmar": _safe_float(raw_result.get("calmar"), 3),
        "max_dd_pct": _safe_float(raw_result.get("max_dd_pct"), 3),
        "ann_vol_pct": _safe_float(raw_result.get("ann_vol_pct"), 3),
        "trades": int(raw_result.get("trades", 0) or 0),
        "win_rate": _safe_float(raw_result.get("win_rate"), 4),
        "profit_factor": _safe_float(raw_result.get("profit_factor"), 3),
        "hypotheses": hyp_summary,
    }

    if isinstance(raw_wf, dict):
        oos_gate = raw_wf.get("oos_gate") if isinstance(raw_wf.get("oos_gate"), dict) else {}
        folds_out = []
        raw_folds = raw_wf.get("folds")
        if isinstance(raw_folds, list):
            for fold in raw_folds:
                if not isinstance(fold, dict):
                    continue
                folds_out.append(
                    {
                        "fold": int(fold.get("fold", 0) or 0),
                        "test_return_pct": _safe_float(fold.get("test_return_pct"), 3),
                        "test_sharpe": _safe_float(fold.get("test_sharpe"), 3),
                        "test_max_dd_pct": _safe_float(fold.get("test_max_dd_pct"), 3),
                        "test_trades": int(fold.get("test_trades", 0) or 0),
                    }
                )
        raw_reasons = oos_gate.get("reasons")
        sanitized["walk_forward"] = {
            "n_folds": int(raw_wf.get("n_folds", len(folds_out)) or 0),
            "median_test_sharpe": _safe_float(raw_wf.get("median_test_sharpe"), 3),
            "min_test_sharpe": _safe_float(raw_wf.get("min_test_sharpe"), 3),
            "mean_test_return_pct": _safe_float(raw_wf.get("mean_test_return_pct"), 3),
            "oos_passed": bool(oos_gate.get("passed", raw_wf.get("oos_passed", False))),
            "oos_reasons": [str(r) for r in raw_reasons] if isinstance(raw_reasons, list) else [],
            "folds": folds_out,
        }
    return sanitized


class PublicArmStore:
    """Thread-safe SQLite WAL persistence for multi-tenant public strategies and sanitized jobs."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(_SCHEMA_SQL)
            self._conn.commit()
            self._ensure_system_author()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _ensure_system_author(self) -> None:
        row = self._conn.execute("SELECT author_id FROM authors WHERE author_id = 'system'").fetchone()
        if row is not None:
            return
        salt = secrets.token_hex(16)
        # Disabled key — system author cannot authenticate externally.
        self._conn.execute(
            """
            INSERT INTO authors (
                author_id, handle, display_name, role, key_prefix, key_salt, key_hash, created_ts, disabled
            ) VALUES ('system', 'macrosentiment', 'MacroSentiment Official', 'admin', 'disabled', ?, ?, ?, 1)
            """,
            (salt, _hash_key(secrets.token_hex(32), salt), _utc_now()),
        )
        self._conn.commit()

    # ---- Authors & API Keys ---------------------------------------------------------------
    def create_author(
        self,
        handle: str,
        display_name: str,
        *,
        role: str = "author",
    ) -> tuple[dict[str, Any], str]:
        clean_handle = handle.strip().lower()
        if not HANDLE_RE.match(clean_handle):
            raise ValueError("handle must match ^[a-z0-9][a-z0-9_-]{1,31}$")
        clean_name = display_name.strip() or clean_handle
        if len(clean_name) > 80:
            raise ValueError("display_name must be <= 80 characters")
        if role not in ("author", "admin"):
            raise ValueError("role must be 'author' or 'admin'")

        author_id = f"auth_{secrets.token_hex(6)}"
        api_key = f"msa_pub_{secrets.token_urlsafe(32)}"
        key_prefix = api_key[:16]
        key_salt = secrets.token_hex(16)
        key_hash = _hash_key(api_key, key_salt)
        now = _utc_now()

        with self._lock:
            try:
                self._conn.execute(
                    """
                    INSERT INTO authors (
                        author_id, handle, display_name, role, key_prefix, key_salt, key_hash, created_ts, disabled
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
                    """,
                    (author_id, clean_handle, clean_name, role, key_prefix, key_salt, key_hash, now),
                )
                self._conn.commit()
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"Author handle '{clean_handle}' is already registered") from exc

        return (
            {
                "author_id": author_id,
                "handle": clean_handle,
                "display_name": clean_name,
                "role": role,
                "created_ts": now,
            },
            api_key,
        )

    def authenticate_key(self, api_key: str) -> dict[str, Any] | None:
        if not api_key or len(api_key) < 16:
            return None
        prefix = api_key[:16]
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT author_id, handle, display_name, role, key_salt, key_hash, disabled
                FROM authors
                WHERE key_prefix = ? AND disabled = 0
                """,
                (prefix,),
            ).fetchall()
        for row in rows:
            expected = row["key_hash"]
            actual = _hash_key(api_key, row["key_salt"])
            if hmac.compare_digest(expected, actual):
                return {
                    "author_id": row["author_id"],
                    "handle": row["handle"],
                    "display_name": row["display_name"],
                    "role": row["role"],
                }
        return None

    def count_author_strategies(self, author_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM strategies WHERE owner_id = ? AND status != 'archived'",
                (author_id,),
            ).fetchone()
            return int(row["c"]) if row else 0

    def counts(self) -> dict[str, int]:
        with self._lock:
            authors = self._conn.execute("SELECT COUNT(*) AS c FROM authors WHERE disabled = 0").fetchone()["c"]
            strategies = self._conn.execute(
                "SELECT COUNT(*) AS c FROM strategies WHERE status = 'active'"
            ).fetchone()["c"]
            revisions = self._conn.execute("SELECT COUNT(*) AS c FROM strategy_revisions").fetchone()["c"]
            jobs = self._conn.execute("SELECT COUNT(*) AS c FROM backtest_jobs").fetchone()["c"]
        return {
            "authors": int(authors),
            "active_strategies": int(strategies),
            "revisions": int(revisions),
            "backtest_jobs": int(jobs),
        }

    # ---- Strategies & Immutable Revisions -------------------------------------------------
    def seed_from_directory(self, strategies_dir: Path) -> int:
        """Seed built-in YAML manifests from disk under the 'system' author if absent."""
        if not strategies_dir.is_dir():
            return 0
        seeded = 0
        for path, compiled in discover_manifests(strategies_dir):
            sid = compiled.manifest.id
            with self._lock:
                exists = self._conn.execute("SELECT 1 FROM strategies WHERE strategy_id = ?", (sid,)).fetchone()
                if exists is not None:
                    continue
            raw_yaml = path.read_text(encoding="utf-8")
            self.create_strategy(
                owner_id="system",
                compiled=compiled,
                manifest_yaml=raw_yaml,
                visibility="public",
                change_note=f"Seeded canonical manifest from {path.name}",
            )
            seeded += 1
        return seeded

    def create_strategy(
        self,
        *,
        owner_id: str,
        compiled: CompiledStrategy,
        manifest_yaml: str,
        visibility: str = "public",
        change_note: str = "Initial revision",
    ) -> dict[str, Any]:
        if visibility not in ("public", "unlisted"):
            raise ValueError("visibility must be 'public' or 'unlisted'")
        m = compiled.manifest
        now = _utc_now()
        manifest_json = json.dumps(m.canonical_dict(), sort_keys=True)
        universe_json = json.dumps(list(m.universe))

        with self._lock:
            try:
                self._conn.execute(
                    """
                    INSERT INTO strategies (
                        strategy_id, owner_id, name, description, version, visibility, status,
                        latest_revision, strategy_hash, manifest_yaml, manifest_json,
                        world_risk_mode, n_tactical_rules, universe_json, created_ts, updated_ts
                    ) VALUES (?, ?, ?, ?, ?, ?, 'active', 1, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        m.id,
                        owner_id,
                        m.name,
                        m.description,
                        m.version,
                        visibility,
                        compiled.strategy_hash,
                        manifest_yaml,
                        manifest_json,
                        m.world_risk.mode,
                        len(compiled.tactical_rules),
                        universe_json,
                        now,
                        now,
                    ),
                )
                self._conn.execute(
                    """
                    INSERT INTO strategy_revisions (
                        strategy_id, revision_num, author_id, strategy_hash, version,
                        change_note, manifest_yaml, manifest_json, created_ts
                    ) VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        m.id,
                        owner_id,
                        compiled.strategy_hash,
                        m.version,
                        change_note[:240],
                        manifest_yaml,
                        manifest_json,
                        now,
                    ),
                )
                self._conn.commit()
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"Strategy '{m.id}' already exists") from exc

        rec = self.get_strategy(m.id)
        assert rec is not None
        return rec

    def update_strategy(
        self,
        strategy_id: str,
        *,
        actor_id: str,
        compiled: CompiledStrategy,
        manifest_yaml: str,
        visibility: str | None = None,
        change_note: str = "",
    ) -> dict[str, Any]:
        m = compiled.manifest
        if m.id != strategy_id:
            raise ValueError(f"Manifest id '{m.id}' does not match route strategy_id '{strategy_id}'")
        now = _utc_now()
        manifest_json = json.dumps(m.canonical_dict(), sort_keys=True)
        universe_json = json.dumps(list(m.universe))

        with self._lock:
            cur = self._conn.execute(
                "SELECT latest_revision, visibility FROM strategies WHERE strategy_id = ?",
                (strategy_id,),
            ).fetchone()
            if cur is None:
                raise KeyError(strategy_id)
            next_rev = int(cur["latest_revision"]) + 1
            eff_vis = visibility if visibility in ("public", "unlisted") else cur["visibility"]
            self._conn.execute(
                """
                UPDATE strategies
                SET name = ?, description = ?, version = ?, visibility = ?,
                    latest_revision = ?, strategy_hash = ?, manifest_yaml = ?, manifest_json = ?,
                    world_risk_mode = ?, n_tactical_rules = ?, universe_json = ?, updated_ts = ?
                WHERE strategy_id = ?
                """,
                (
                    m.name,
                    m.description,
                    m.version,
                    eff_vis,
                    next_rev,
                    compiled.strategy_hash,
                    manifest_yaml,
                    manifest_json,
                    m.world_risk.mode,
                    len(compiled.tactical_rules),
                    universe_json,
                    now,
                    strategy_id,
                ),
            )
            self._conn.execute(
                """
                INSERT INTO strategy_revisions (
                    strategy_id, revision_num, author_id, strategy_hash, version,
                    change_note, manifest_yaml, manifest_json, created_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    strategy_id,
                    next_rev,
                    actor_id,
                    compiled.strategy_hash,
                    m.version,
                    (change_note or f"Revision {next_rev}")[:240],
                    manifest_yaml,
                    manifest_json,
                    now,
                ),
            )
            self._conn.commit()

        rec = self.get_strategy(strategy_id)
        assert rec is not None
        return rec

    def set_strategy_status(self, strategy_id: str, status: str) -> dict[str, Any]:
        if status not in ("active", "archived", "flagged"):
            raise ValueError("status must be 'active', 'archived', or 'flagged'")
        with self._lock:
            cur = self._conn.execute(
                "UPDATE strategies SET status = ?, updated_ts = ? WHERE strategy_id = ?",
                (status, _utc_now(), strategy_id),
            )
            if cur.rowcount == 0:
                raise KeyError(strategy_id)
            self._conn.commit()
        rec = self.get_strategy(strategy_id)
        assert rec is not None
        return rec

    def set_shadow_sleeve_id(self, strategy_id: str, sleeve_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE strategies SET shadow_sleeve_id = ?, updated_ts = ? WHERE strategy_id = ?",
                (sleeve_id, _utc_now(), strategy_id),
            )
            self._conn.commit()

    def _row_to_strategy(self, row: sqlite3.Row, *, include_body: bool) -> dict[str, Any]:
        out: dict[str, Any] = {
            "strategy_id": row["strategy_id"],
            "owner_id": row["owner_id"],
            "owner_handle": row["owner_handle"],
            "owner_display_name": row["owner_display_name"],
            "name": row["name"],
            "description": row["description"],
            "version": row["version"],
            "visibility": row["visibility"],
            "status": row["status"],
            "latest_revision": int(row["latest_revision"]),
            "strategy_hash": row["strategy_hash"],
            "world_risk_mode": row["world_risk_mode"],
            "n_tactical_rules": int(row["n_tactical_rules"]),
            "universe": json.loads(row["universe_json"]),
            "shadow_sleeve_id": row["shadow_sleeve_id"],
            "created_ts": row["created_ts"],
            "updated_ts": row["updated_ts"],
        }
        if include_body:
            out["manifest_yaml"] = row["manifest_yaml"]
            out["manifest"] = json.loads(row["manifest_json"])
        return out

    def get_strategy(self, strategy_id: str, *, include_body: bool = True) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT s.*, a.handle AS owner_handle, a.display_name AS owner_display_name
                FROM strategies s
                JOIN authors a ON a.author_id = s.owner_id
                WHERE s.strategy_id = ?
                """,
                (strategy_id,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_strategy(row, include_body=include_body)

    def list_strategies(
        self,
        *,
        viewer_author_id: str | None = None,
        is_admin: bool = False,
        include_archived: bool = False,
    ) -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if not include_archived:
            clauses.append("s.status = 'active'")
        if not is_admin:
            if viewer_author_id and viewer_author_id != "anonymous":
                clauses.append("(s.visibility = 'public' OR s.owner_id = ?)")
                params.append(viewer_author_id)
            else:
                clauses.append("s.visibility = 'public'")
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT s.*, a.handle AS owner_handle, a.display_name AS owner_display_name
                FROM strategies s
                JOIN authors a ON a.author_id = s.owner_id
                {where_sql}
                ORDER BY s.updated_ts DESC, s.strategy_id ASC
                """,
                params,
            ).fetchall()
        return [self._row_to_strategy(r, include_body=False) for r in rows]

    def list_revisions(self, strategy_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT r.revision_num, r.author_id, a.handle AS author_handle,
                       r.strategy_hash, r.version, r.change_note, r.created_ts
                FROM strategy_revisions r
                JOIN authors a ON a.author_id = r.author_id
                WHERE r.strategy_id = ?
                ORDER BY r.revision_num DESC
                """,
                (strategy_id,),
            ).fetchall()
        return [
            {
                "revision_num": int(r["revision_num"]),
                "author_id": r["author_id"],
                "author_handle": r["author_handle"],
                "strategy_hash": r["strategy_hash"],
                "version": r["version"],
                "change_note": r["change_note"],
                "created_ts": r["created_ts"],
            }
            for r in rows
        ]

    # ---- Backtest Jobs & Sanitized Results ------------------------------------------------
    def create_backtest_job(
        self,
        *,
        strategy_id: str,
        revision_num: int,
        strategy_hash: str,
        requested_by: str,
        tier: str,
        margin_model: str,
        fractional: bool,
        walk_forward: bool,
        n_folds: int,
    ) -> dict[str, Any]:
        job_id = f"bt_{secrets.token_hex(6)}"
        now = _utc_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO backtest_jobs (
                    job_id, strategy_id, revision_num, strategy_hash, requested_by, status,
                    tier, margin_model, fractional, walk_forward, n_folds, created_ts
                ) VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    strategy_id,
                    revision_num,
                    strategy_hash,
                    requested_by,
                    tier,
                    margin_model,
                    1 if fractional else 0,
                    1 if walk_forward else 0,
                    n_folds,
                    now,
                ),
            )
            self._conn.commit()
        job = self.get_backtest_job(job_id)
        assert job is not None
        return job

    def mark_job_running(self, job_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE backtest_jobs SET status = 'running', started_ts = ? WHERE job_id = ?",
                (_utc_now(), job_id),
            )
            self._conn.commit()

    def mark_job_completed(self, job_id: str, sanitized_result: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE backtest_jobs
                SET status = 'completed', finished_ts = ?, result_json = ?, error = NULL
                WHERE job_id = ?
                """,
                (_utc_now(), json.dumps(sanitized_result, sort_keys=True), job_id),
            )
            self._conn.commit()

    def mark_job_failed(self, job_id: str, error: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE backtest_jobs
                SET status = 'failed', finished_ts = ?, error = ?
                WHERE job_id = ?
                """,
                (_utc_now(), error[:500], job_id),
            )
            self._conn.commit()

    def _row_to_job(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "job_id": row["job_id"],
            "strategy_id": row["strategy_id"],
            "revision_num": int(row["revision_num"]),
            "strategy_hash": row["strategy_hash"],
            "requested_by": row["requested_by"],
            "status": row["status"],
            "tier": row["tier"],
            "margin_model": row["margin_model"],
            "fractional": bool(row["fractional"]),
            "walk_forward": bool(row["walk_forward"]),
            "n_folds": int(row["n_folds"]),
            "created_ts": row["created_ts"],
            "started_ts": row["started_ts"],
            "finished_ts": row["finished_ts"],
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
            "error": row["error"],
        }

    def get_backtest_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM backtest_jobs WHERE job_id = ?", (job_id,)).fetchone()
        return self._row_to_job(row) if row is not None else None

    def latest_completed_jobs_by_strategy(self) -> dict[str, dict[str, Any]]:
        """Return the latest completed sanitized backtest job per strategy_id."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT j.*
                FROM backtest_jobs j
                INNER JOIN (
                    SELECT strategy_id, MAX(finished_ts) AS max_fin
                    FROM backtest_jobs
                    WHERE status = 'completed'
                    GROUP BY strategy_id
                ) latest
                ON j.strategy_id = latest.strategy_id AND j.finished_ts = latest.max_fin
                WHERE j.status = 'completed'
                """
            ).fetchall()
        return {r["strategy_id"]: self._row_to_job(r) for r in rows}
