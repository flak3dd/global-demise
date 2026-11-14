"""MSA-Sentinel (design v0.1, phases P0-P2): a strictly read-only supervisor for the live paper engine.

Observer -> Archivist -> Referencer -> Analyst -> Conceptualiser -> Challenger -> Reviewer.
There is deliberately NO Applier: Sentinel never POSTs to the engine, never writes the engine's
databases, and never touches its config, process or circuit breaker. A promotion only marks a
hypothesis ``recommended`` in Sentinel's own store for a human to act on.
"""

SENTINEL_VERSION = "sentinel.v0.1-p2"
