"""MSA-Sentinel (v0.2-p3): closed-loop research-to-canary pipeline for the live paper engine.

Observer -> Archivist -> Referencer -> Analyst -> Conceptualiser -> Challenger (real stitched bars)
-> Reviewer (Walk-Forward PSR/DSR) -> Applier (capped risk budgets, canary sleeves & auto-rollback).

Read-only stages (Observer, Referencer, Lenses) only ever GET and open engine DBs ``mode=ro``.
All engine mutations flow exclusively through the narrow ``sentinel/applier.py`` canary gate.
"""

SENTINEL_VERSION = "sentinel.v0.2-p3"
