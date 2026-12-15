"""Append-only engine-side research trial registry (the ``M`` counter for deflated Sharpe).

The Sentinel already keeps a pre-registered ``trials_registry`` table (``sentinel.conceptualiser``)
whose autoincrement ``trial_no`` feeds the Bailey & López de Prado deflated Sharpe ratio. Engine-side
research (walk-forward CV, the signal/LOMO suite, and the fear-layer ``(kappa, floor)`` calibration
grid) had no equivalent counter, so repeated re-fits on the same 18-year licensed sample stayed
invisible to DSR (``n_trials=1``) and significance was overstated. This module is that missing
persistent counter.

Every evaluated research configuration appends one row *before* its statistics are trusted::

    {"trial_no": 12, "ts": "2026-12-15T09:00:00Z", "kind": "walk_forward",
     "spec_hash": "9f1c...", "metric": "pooled_dsr", "threshold": 0.95,
     "observed": 0.41, "meta": {...}}

``trial_no`` is monotonic (previous count + 1 under an exclusive file lock), so
:meth:`TrialRegistry.count` is the honest research-expenditure counter ``M``. Re-running an identical
spec is a reproduction, not a new trial: :meth:`TrialRegistry.register` de-duplicates on
``(kind, spec_hash)`` by default.

The default path is ``<repo>/data/trial_registry.jsonl``; override with ``MSA_TRIAL_REGISTRY`` or an
explicit ``Path`` (tests use ``tmp_path``).
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[4]
DEFAULT_TRIAL_REGISTRY_PATH = _REPO_ROOT / "data" / "trial_registry.jsonl"


def resolve_trial_registry_path(path: Path | None = None) -> Path:
    """Resolve the registry path: explicit ``path`` > ``MSA_TRIAL_REGISTRY`` > repo default."""
    if path is not None:
        return Path(path).expanduser()
    env = (os.environ.get("MSA_TRIAL_REGISTRY") or "").strip()
    if env:
        return Path(env).expanduser()
    return DEFAULT_TRIAL_REGISTRY_PATH


def registry_spec_hash(spec: Mapping[str, Any]) -> str:
    """Stable sha256 over a canonicalised research spec (sorted keys, string-encoded leaves)."""
    blob = json.dumps(spec, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Read well-formed JSON-object rows; skip blank/corrupt lines (append-only crash safety)."""
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                rows.append(row)
    return rows


def append_jsonl_locked(path: Path, row: Mapping[str, Any]) -> dict[str, Any]:
    """Atomically append one JSON row under an exclusive advisory lock (single-writer discipline)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(dict(row), sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o644)
    try:
        try:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        except ImportError:  # pragma: no cover - non-POSIX fallback
            pass
        try:
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            try:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
            except ImportError:  # pragma: no cover
                pass
    finally:
        os.close(fd)
    return dict(row)


class TrialRegistry:
    """Append-only research-trial counter persisted as JSONL (``M`` for deflated Sharpe)."""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = resolve_trial_registry_path(Path(path) if path is not None else None)

    def records(self) -> list[dict[str, Any]]:
        return read_jsonl(self.path)

    def count(self) -> int:
        """Number of registered trials ``M`` (0 when the registry does not exist yet)."""
        return sum(1 for r in self.records() if isinstance(r.get("trial_no"), int))

    def register(
        self,
        *,
        kind: str,
        spec: Mapping[str, Any],
        metric: str,
        threshold: float,
        observed: float | None = None,
        meta: Mapping[str, Any] | None = None,
        dedupe: bool = True,
    ) -> dict[str, Any]:
        """Append one registered trial and return its row.

        ``dedupe=True`` treats an identical ``(kind, spec_hash)`` re-run as a reproduction and
        returns the existing row, keeping ``M`` from inflating on identical reruns. Distinct designs
        (different dataset span, folds, purge, parameters) always append.
        """
        sh = registry_spec_hash(spec)
        if dedupe:
            for row in self.records():
                if row.get("kind") == kind and row.get("spec_hash") == sh:
                    return row
        row: dict[str, Any] = {
            "trial_no": self.count() + 1,
            "ts": utc_now_iso(),
            "kind": kind,
            "spec_hash": sh,
            "metric": metric,
            "threshold": float(threshold),
            "observed": None if observed is None else float(observed),
            "meta": dict(meta or {}),
        }
        return append_jsonl_locked(self.path, row)

    def trial_count(self, *, include_pending: int = 0) -> int:
        """Honest ``M``: registered trials plus optional in-flight trials not yet appended."""
        return max(1, self.count() + max(0, int(include_pending)))
