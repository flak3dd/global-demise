"""GROK outlook: deterministic, probabilistic price ranges and a low-confidence lean (analysis; not an order input).

Honest by construction:
* The credible part is the *range*: a volatility forecast from IV30, realised vol, current fear (F̃)
  and conflict pressure, turned into 68% / 95% bands for 1 and 5 trading days.
* The *direction lean* (carry, trend, conflicts, positioning) is shown with a deliberately small
  probability edge and a "low confidence" label: direction signals showed ~0 predictive power in testing.
* No LLM, no point target. Weights are illustrative and versioned with ``OUTLOOK_MODEL_VERSION``.
* Every forecast is logged with its timestamp and later scored (band coverage, direction hit rate) so the
  track record is visible (persisted per feed across restarts). The outlook itself never feeds F, regimes,
  sizing or trading; conflict data reaches trading only through ``core/conflict_channel.py``.
"""

from __future__ import annotations

import contextlib
import json
import math
import sqlite3
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from macrosentiment.sqlite_util import connect, retry_locked

OUTLOOK_MODEL_VERSION = "grok-outlook.v1"

# ---- Illustrative weights (v1) ---------------------------------------------------------------
VOL_W_IV = 0.55  # implied vol share of the base vol forecast
VOL_W_RV = 0.45  # realised (EWMA) vol share
FEAR_VOL_K = 0.12  # +12% vol per unit of positive F̃ (capped at F̃ = 3)
CONFLICT_VOL_K = 0.25  # +25% vol at conflict pressure 1.0
DIR_W = {"carry": 0.35, "trend": 0.35, "conflicts": 0.15, "positioning": 0.15}
LEAN_GAIN = 1.5
P_UP_EDGE = 0.06  # max |P(up) − 50%| = 6 pts — keeps the lean honest
DRIFT_FRAC = 0.10  # drift = lean × 10% of the horizon σ
Z68 = 0.9945
Z95 = 1.96
HORIZONS: tuple[tuple[str, int, timedelta], ...] = (("1d", 1, timedelta(days=1)), ("5d", 5, timedelta(days=7)))
LOG_EVERY = timedelta(hours=6)
MIN_LEAN_FOR_HIT = 0.05


@dataclass(frozen=True)
class OutlookInputs:
    root: str
    price: float  # held-contract close (display)
    panama: float  # back-adjusted close (scoring; immune to roll gaps)
    iv30_pct: float
    rv_ann: float  # fraction
    f_tilde: float
    carry: float  # H5 component, ~[-1, 1]
    trend: float  # H6 component, ~[-1, 1]
    cot_rank: float | None  # managed-money percentile, 0–1 (or 0–100)
    conflict_pressure: float  # 0–1
    conflict_dir: float  # signed exposure-weighted severity, ~[-1, 1]
    iv_standin: bool = False


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def compute_outlook(x: OutlookInputs) -> dict[str, Any]:
    iv = max(0.0, x.iv30_pct) / 100.0
    rv = max(0.0, x.rv_ann)
    if iv <= 0 and rv <= 0:
        rv = 0.25
    if iv <= 0:
        iv = rv
    if rv <= 0:
        rv = iv
    base = VOL_W_IV * iv + VOL_W_RV * rv
    fear_mult = 1.0 + FEAR_VOL_K * _clamp(x.f_tilde, 0.0, 3.0)
    conf_mult = 1.0 + CONFLICT_VOL_K * _clamp(x.conflict_pressure, 0.0, 1.0)
    sigma = base * fear_mult * conf_mult
    vol_drivers = [
        {"key": "iv", "label": "Implied vol (IV30)", "value": round(VOL_W_IV * iv * 100, 2)},
        {"key": "rv", "label": "Realised vol", "value": round(VOL_W_RV * rv * 100, 2)},
        {"key": "fear", "label": "Fear (F̃)", "value": round(base * (fear_mult - 1) * 100, 2)},
        {"key": "conflicts", "label": "Conflict pressure", "value": round(base * fear_mult * (conf_mult - 1) * 100, 2)},
    ]

    rank = x.cot_rank
    if rank is not None and rank > 1.5:
        rank = rank / 100.0
    positioning = -_clamp((rank - 0.5) * 2.0, -1.0, 1.0) if rank is not None else 0.0  # contrarian
    comps = {
        "carry": _clamp(x.carry, -1.0, 1.0),
        "trend": _clamp(x.trend, -1.0, 1.0),
        "conflicts": _clamp(x.conflict_dir, -1.0, 1.0),
        "positioning": positioning,
    }
    contrib = {k: DIR_W[k] * v for k, v in comps.items()}
    lean = math.tanh(LEAN_GAIN * sum(contrib.values()))
    p_up = 0.5 + P_UP_EDGE * lean
    dir_labels = {
        "carry": "Carry / roll yield (H5)",
        "trend": "Trend (H6)",
        "conflicts": "Conflicts (exposure side)",
        "positioning": "Positioning (COT, contrarian)",
    }
    dir_drivers = [{"key": k, "label": dir_labels[k], "value": round(v, 3)} for k, v in contrib.items()]

    horizons = []
    for name, days, _ in HORIZONS:
        sd = sigma * math.sqrt(days / 252.0)
        mu = lean * DRIFT_FRAC * sd
        p = x.price
        horizons.append(
            {
                "horizon": name,
                "days": days,
                "sd_pct": round(sd * 100, 3),
                "mid": round(p * math.exp(mu), 6),
                "lo68": round(p * math.exp(mu - Z68 * sd), 6),
                "hi68": round(p * math.exp(mu + Z68 * sd), 6),
                "lo95": round(p * math.exp(mu - Z95 * sd), 6),
                "hi95": round(p * math.exp(mu + Z95 * sd), 6),
                "_sd": sd,
                "_mu": mu,
            }
        )
    return {
        "root": x.root,
        "model_version": OUTLOOK_MODEL_VERSION,
        "price": x.price,
        "vol_ann_pct": round(sigma * 100, 2),
        "base_vol_ann_pct": round(base * 100, 2),
        "iv_standin": x.iv_standin,
        "vol_drivers": vol_drivers,
        "lean": round(lean, 3),
        "p_up": round(p_up, 4),
        "direction_drivers": dir_drivers,
        "horizons": horizons,
    }


_SCHEMA = """
CREATE TABLE IF NOT EXISTS outlook_forecasts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_ts TEXT NOT NULL,      -- market time the forecast was made (point-in-time)
    wall_ts TEXT NOT NULL,
    feed TEXT NOT NULL,
    session TEXT NOT NULL,
    phase TEXT NOT NULL DEFAULT 'forward',  -- 'warmup' (replayed history, still point-in-time) or 'forward'
    model_version TEXT NOT NULL,
    root TEXT NOT NULL,
    horizon TEXT NOT NULL,
    target_ts TEXT NOT NULL,
    panama0 REAL NOT NULL,
    price0 REAL NOT NULL,
    sd REAL NOT NULL,
    mu REAL NOT NULL,
    lean REAL NOT NULL,
    p_up REAL NOT NULL,
    lo68 REAL NOT NULL, hi68 REAL NOT NULL, lo95 REAL NOT NULL, hi95 REAL NOT NULL,
    scored INTEGER NOT NULL DEFAULT 0,
    panama_t REAL, ret REAL, in68 INTEGER, in95 INTEGER, dir_hit INTEGER
);
CREATE INDEX IF NOT EXISTS ix_outlook_open ON outlook_forecasts (session, scored, target_ts);
"""

# Columns added after v1 shipped (idempotent migration).
_MIGRATIONS = (
    ("slot", "INTEGER"),  # 6h market-time bucket; with feed/model/root/horizon it identifies one forecast
    ("inputs", "TEXT NOT NULL DEFAULT '{}'"),  # JSON of the OutlookInputs + versions used
    ("scored_ts", "TEXT"),  # market time of the bar that scored it
    ("scored_wall_ts", "TEXT"),
)

_SLOT_S = int(LOG_EVERY.total_seconds())


def _slot(ts: datetime) -> int:
    return int(ts.timestamp() // _SLOT_S)


def _parse(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


class ForecastLog:
    """Persistent SQLite log of every outlook, scored once its horizon has elapsed (in market time).

    * Survives restarts: forecasts are committed after every step, and on start-up every still-unscored
      forecast for this feed is reloaded so it matures and is scored by the first bar at/after its target.
    * One forecast per (feed, model version, root, horizon, 6h market-time slot): replaying the same history
      (live warm-up, deterministic synthetic replay) never double-counts.
    * The track record is per feed (``live`` and ``synthetic`` are never mixed) across all sessions.
    """

    def __init__(self, db_path: Path, feed: str, session: str) -> None:
        self._db = connect(db_path)
        self.feed = feed
        self.session = session
        self._lock = threading.RLock()
        retry_locked(lambda: self._db.executescript(_SCHEMA))
        self._migrate()
        self._last_slot: dict[str, int] = {}
        self._record_cache: dict[str, dict[str, Any]] = {}
        self._dirty = True
        self._pending: dict[str, list[tuple[datetime, int, float, float, float, float]]] = {}
        self._pending_ids: set[int] = set()
        self._pending_commit = False
        self.reloaded_pending = self._load_pending()

    # ---- persistence -----------------------------------------------------------------------
    def _migrate(self) -> None:
        cols = {r[1] for r in self._db.execute("PRAGMA table_info(outlook_forecasts)").fetchall()}
        with self._lock:
            for name, decl in _MIGRATIONS:
                if name not in cols:
                    sql = f"ALTER TABLE outlook_forecasts ADD COLUMN {name} {decl}"
                    retry_locked(lambda q=sql: self._db.execute(q))
            rows = self._db.execute("SELECT id, created_ts FROM outlook_forecasts WHERE slot IS NULL").fetchall()
            if rows:
                self._db.executemany(
                    "UPDATE outlook_forecasts SET slot=? WHERE id=?", [(_slot(_parse(ts)), i) for i, ts in rows]
                )
            # Drop duplicates (keep the first) before the uniqueness constraint goes on.
            self._db.execute(
                "DELETE FROM outlook_forecasts WHERE id NOT IN (SELECT MIN(id) FROM outlook_forecasts "
                "GROUP BY feed, model_version, root, horizon, slot)"
            )
            self._db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_outlook_slot ON outlook_forecasts "
                "(feed, model_version, root, horizon, slot)"
            )
            self._db.execute("CREATE INDEX IF NOT EXISTS ix_outlook_feed ON outlook_forecasts (feed, scored, root)")
            retry_locked(self._db.commit)

    def _load_pending(self) -> int:
        rows = self._db.execute(
            "SELECT id, root, target_ts, panama0, sd, mu, lean FROM outlook_forecasts "
            "WHERE feed=? AND model_version=? AND scored=0",
            (self.feed, OUTLOOK_MODEL_VERSION),
        ).fetchall()
        for fid, root, target, p0, sd, mu, lean in rows:
            self._add_pending(root, (_parse(target), int(fid), p0, sd, mu, lean))
        return len(rows)

    def _add_pending(self, root: str, item: tuple[datetime, int, float, float, float, float]) -> None:
        if item[1] in self._pending_ids:
            return
        self._pending_ids.add(item[1])
        self._pending.setdefault(root, []).append(item)

    # ---- logging & scoring -----------------------------------------------------------------
    def maybe_log(
        self,
        now: datetime,
        wall: datetime,
        out: dict[str, Any],
        panama: float,
        phase: str = "forward",
        inputs: dict[str, Any] | None = None,
    ) -> bool:
        """Log one forecast per root per 6h market-time slot. Returns True when a new row was written."""
        root = out["root"]
        slot = _slot(now)
        if self._last_slot.get(root) == slot:
            return False
        if panama <= 0 or out["price"] <= 0:
            return False
        self._last_slot[root] = slot
        payload = json.dumps({**(inputs or {}), "model_version": out["model_version"]}, default=str, sort_keys=True)
        wrote = False
        with self._lock:
            for (name, _, dt), h in zip(HORIZONS, out["horizons"], strict=True):
                target = now + dt
                cur = self._db.execute(
                    "INSERT OR IGNORE INTO outlook_forecasts (created_ts, wall_ts, feed, session, phase, "
                    "model_version, root, horizon, target_ts, panama0, price0, sd, mu, lean, p_up, "
                    "lo68, hi68, lo95, hi95, slot, inputs) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        now.isoformat(),
                        wall.isoformat(),
                        self.feed,
                        self.session,
                        phase,
                        out["model_version"],
                        root,
                        name,
                        target.isoformat(),
                        panama,
                        out["price"],
                        h["_sd"],
                        h["_mu"],
                        out["lean"],
                        out["p_up"],
                        h["lo68"],
                        h["hi68"],
                        h["lo95"],
                        h["hi95"],
                        slot,
                        payload,
                    ),
                )
                if cur.rowcount:
                    wrote = True
                    self._add_pending(root, (target, int(cur.lastrowid or 0), panama, h["_sd"], h["_mu"], out["lean"]))
                else:
                    # Already logged by an earlier session (history replay): keep the original; re-arm it if unscored.
                    row = self._db.execute(
                        "SELECT id, target_ts, panama0, sd, mu, lean, scored FROM outlook_forecasts WHERE feed=? AND "
                        "model_version=? AND root=? AND horizon=? AND slot=?",
                        (self.feed, out["model_version"], root, name, slot),
                    ).fetchone()
                    if row and not row[6]:
                        self._add_pending(root, (_parse(row[1]), int(row[0]), row[2], row[3], row[4], row[5]))
            if wrote:
                self._pending_commit = True
                self._dirty = True
        return wrote

    def score(self, root: str, now: datetime, panama: float, wall: datetime | None = None) -> int:
        """Score every matured, unscored forecast for ``root`` (any session of this feed) against ``panama``."""
        pend = self._pending.get(root)
        if panama <= 0 or not pend:
            return 0
        due = [p for p in pend if p[0] <= now]
        if not due:
            return 0
        self._pending[root] = [p for p in pend if p[0] > now]
        updates = []
        wall_s = (wall or datetime.now(UTC)).isoformat()
        for _, fid, p0, sd, mu, lean in due:
            self._pending_ids.discard(fid)
            r = math.log(panama / p0) if p0 > 0 else 0.0
            z = abs(r - mu) / sd if sd > 0 else 0.0
            hit = None if abs(lean) < MIN_LEAN_FOR_HIT or r == 0 else int((r > 0) == (lean > 0))
            updates.append((panama, r, int(z <= Z68), int(z <= Z95), hit, now.isoformat(), wall_s, fid))
        with self._lock:
            self._db.executemany(
                "UPDATE outlook_forecasts SET scored=1, panama_t=?, ret=?, in68=?, in95=?, dir_hit=?, scored_ts=?, "
                "scored_wall_ts=? WHERE id=? AND scored=0",
                updates,
            )
            self._pending_commit = True
            self._dirty = True
        return len(updates)

    def flush(self) -> None:
        """Commit buffered inserts/scores. Called after every world step so no write transaction stays open
        (a never-committed transaction here is what made the conflict tracker hit ``database is locked``)."""
        with self._lock:
            if self._pending_commit:
                retry_locked(self._db.commit)
                self._pending_commit = False

    def n_pending(self) -> int:
        return sum(len(v) for v in self._pending.values())

    def track_record(self, root: str | None = None) -> dict[str, Any]:
        key = root or "*"
        with self._lock:
            if not self._dirty and key in self._record_cache:
                return self._record_cache[key]
            if self._dirty:
                self._record_cache.clear()
                self._dirty = False
            where = "feed=? AND model_version=?" + (" AND root=?" if root else "")
            args: list[Any] = [self.feed, OUTLOOK_MODEL_VERSION] + ([root] if root else [])
            rows = self._db.execute(
                "SELECT horizon, COUNT(*), SUM(in68), SUM(in95), SUM(CASE WHEN dir_hit IS NOT NULL THEN 1 ELSE 0 END), "
                "SUM(COALESCE(dir_hit, 0)), SUM(CASE WHEN phase='forward' THEN 1 ELSE 0 END) "
                f"FROM outlook_forecasts WHERE {where} AND scored=1 GROUP BY horizon",
                args,
            ).fetchall()
            pending, n_sessions, first_ts = self._db.execute(
                "SELECT SUM(CASE WHEN scored=0 THEN 1 ELSE 0 END), COUNT(DISTINCT session), MIN(created_ts) "
                f"FROM outlook_forecasts WHERE {where}",
                args,
            ).fetchone()
        by = {}
        for h, n, i68, i95, dn, dh, nf in rows:
            by[h] = {
                "horizon": h,
                "n": int(n),
                "n_forward": int(nf or 0),
                "cover68": round((i68 or 0) / n, 3) if n else None,
                "cover95": round((i95 or 0) / n, 3) if n else None,
                "dir_n": int(dn or 0),
                "dir_hit": round((dh or 0) / dn, 3) if dn else None,
            }
        rec = {
            "scope": root or "all",
            "feed": self.feed,
            "pending": int(pending or 0),
            "persistent": True,
            "n_sessions": int(n_sessions or 0),
            "since": first_ts,
            "horizons": [
                by.get(
                    name,
                    {
                        "horizon": name,
                        "n": 0,
                        "n_forward": 0,
                        "cover68": None,
                        "cover95": None,
                        "dir_n": 0,
                        "dir_hit": None,
                    },
                )
                for name, _, _ in HORIZONS
            ],
        }
        with self._lock:
            self._record_cache[key] = rec
        return rec

    def close(self) -> None:
        with self._lock:
            with contextlib.suppress(sqlite3.Error):
                retry_locked(self._db.commit)
            self._db.close()
