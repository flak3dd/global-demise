"""Point-in-time provenance archive for world-risk inputs (world-risk hardening 2026-12-12).

Additive prov_* tables in the engine's own SQLite store. Every row is written once at decision time and never
rewritten, so a later audit can reconstruct what the engine saw: scored headlines (source, classifier version,
cluster id, explicit relevance), CFR channel snapshots, per-root per-bar regime inputs (F, F~, f_vel, G~,
news shock, conflict dF, news impulse, thresholds + calibration status), suppressed world-risk candidates with
their reasons, and feed-health transitions. Fills carry the decision_id of the bar that produced them.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

PROVENANCE_VERSION = "prov.v1"

PROV_SCHEMA = """
CREATE TABLE IF NOT EXISTS prov_news (
    item_id TEXT PRIMARY KEY, available_ts TEXT NOT NULL, publish_ts TEXT NOT NULL, source TEXT NOT NULL,
    tier1 INTEGER NOT NULL, classifier_version TEXT NOT NULL, geo_version TEXT NOT NULL, channel TEXT NOT NULL,
    cluster_id TEXT NOT NULL, commodities TEXT NOT NULL, relevant TEXT NOT NULL, fear_pressure TEXT NOT NULL,
    price_direction TEXT NOT NULL, urgency REAL NOT NULL, is_rumor INTEGER NOT NULL, is_retraction INTEGER NOT NULL,
    headline TEXT NOT NULL, run_id INTEGER
);
CREATE TABLE IF NOT EXISTS prov_cfr (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, channel_version TEXT NOT NULL, data_version INTEGER,
    n_observations INTEGER, enabled INTEGER, per_root TEXT NOT NULL, run_id INTEGER
);
CREATE TABLE IF NOT EXISTS prov_bar_inputs (
    decision_id TEXT PRIMARY KEY, ts TEXT NOT NULL, root TEXT NOT NULL, f REAL, f_tilde REAL, f_vel REAL,
    g_tilde REAL, news_shock REAL, news_impulse REAL, conflict_df REAL, world_risk_inputs INTEGER,
    regime TEXT, thresholds TEXT, calibration_status TEXT, structural_stress INTEGER, run_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_prov_bar_root_ts ON prov_bar_inputs(root, ts);
CREATE TABLE IF NOT EXISTS prov_suppressed (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, kind TEXT NOT NULL, root TEXT, ref_id TEXT,
    reason TEXT NOT NULL, data TEXT NOT NULL, run_id INTEGER
);
CREATE TABLE IF NOT EXISTS prov_feed_health (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, feed TEXT NOT NULL, status TEXT NOT NULL,
    age_min REAL, limit_min REAL, run_id INTEGER
);
"""


def decision_id(root: str, ts: datetime) -> str:
    return f"{root}:{ts.isoformat()}"


class ProvenanceArchive:
    def __init__(self, db: Any, run_id_fn: Any = None) -> None:
        self._db = db
        self._run_id = run_id_fn or (lambda: None)
        self._db.executescript(PROV_SCHEMA)

    def _j(self, x: Any) -> str:
        return json.dumps(x, default=str, sort_keys=True)

    def news(self, ni: Any, geo_version: str) -> None:
        self._db.execute(
            "INSERT OR IGNORE INTO prov_news VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                ni.item_id, ni.available_ts.isoformat(), ni.publish_ts.isoformat(), ni.source, int(ni.tier1),
                getattr(ni, "classifier_version", "unknown"), geo_version, ni.channel, ni.cluster_id,
                self._j(list(ni.commodities)), self._j(list(getattr(ni, "relevant", ()))), self._j(ni.fear_pressure),
                self._j(ni.price_direction), float(ni.urgency), int(ni.is_rumor), int(ni.is_retraction),
                ni.headline, self._run_id(),
            ),
        )

    def cfr(self, ts: datetime, channel_version: str, data_version: int, n_obs: int, enabled: bool,
            per_root: dict[str, Any]) -> None:
        self._db.execute(
            "INSERT INTO prov_cfr (ts, channel_version, data_version, n_observations, enabled, per_root, run_id) "
            "VALUES (?,?,?,?,?,?,?)",
            (ts.isoformat(), channel_version, data_version, n_obs, int(enabled), self._j(per_root), self._run_id()),
        )

    def bar(self, did: str, ts: datetime, root: str, feats: Any, news_impulse: float, wr_inputs: bool,
            regime: str, thresholds: dict[str, Any], calibration_status: str) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO prov_bar_inputs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                did, ts.isoformat(), root, feats.f, feats.f_tilde, feats.f_vel, feats.g_tilde, feats.news_shock,
                news_impulse, feats.conflict_f, int(wr_inputs), regime, self._j(thresholds), calibration_status,
                int(feats.structural_stress), self._run_id(),
            ),
        )

    def suppressed(self, ts: datetime, kind: str, root: str | None, ref_id: str | None, reason: str,
                   data: dict[str, Any] | None = None) -> None:
        self._db.execute(
            "INSERT INTO prov_suppressed (ts, kind, root, ref_id, reason, data, run_id) VALUES (?,?,?,?,?,?,?)",
            (ts.isoformat(), kind, root, ref_id, reason, self._j(data or {}), self._run_id()),
        )

    def feed(self, ts: datetime, feed: str, status: str, age_min: float | None, limit_min: float | None) -> None:
        self._db.execute(
            "INSERT INTO prov_feed_health (ts, feed, status, age_min, limit_min, run_id) VALUES (?,?,?,?,?,?)",
            (ts.isoformat(), feed, status, age_min, limit_min, self._run_id()),
        )
