# Design: separating the news/CFR poller from the trading engine (world-risk hardening 2026-12-12)

Status: DESIGN ONLY (not implemented on this branch). Implemented now: PIT archive tables (prov_*), fill decision_id
linkage, feed-stall alerts inside the engine. Separation touches the live process topology and launch scripts, so it
needs its own change + restart approval.

## Today
engine.py polls RSS wires (poll_live_commodity_wires) and syncs CFR (WorldIntel.sync_channel) inside the trading
process. A slow or hanging feed shares the event loop/thread budget with bar processing; feed state lives in memory.

## Target
1. msa-ingest process (python -m macrosentiment.ingest): owns RSS polling, classification (msa-news.v2) and CFR
   polling. Writes append-only rows to data/ingest.sqlite3 (WAL): ingest_news (same columns as prov_news +
   ingest_seq), ingest_cfr (snapshot rows), ingest_health (per-feed heartbeat: last_ok_ts, last_error, n_items).
2. Engine reads with a monotonic cursor (ingest_seq > last_seen) each bar; available_ts is the ingest write time,
   so replay is point-in-time by construction. Engine keeps writing prov_* (what it actually consumed).
3. Health: engine treats a missing/old ingest heartbeat as news_wires/conflict_channel stale -> the existing gate
   (or the tested per_root degraded mode) applies; exits/reductions are never gated.
4. Alerts: both processes emit feed_degraded / feed_recovered events; Sentinel already tails events, add a rule
   "feed_degraded open > 30 min -> page". Dedup keys feed:<name>:<status> (same as the in-engine alert).
5. Ops: separate PID file data/ingest.pid, make ingest / ingest-stop, log rotation via log_hygiene.

## Rollout
shadow (ingest runs, engine still polls; compare item sets daily) -> switch engine to cursor reads -> remove
in-engine polling. Each step is a restart and needs Greg's explicit approval.
