"""One-shot holdout discipline for design-contaminated research samples.

The 18-year licensed ``F1/F2/F3`` archive has already been used for design decisions (H5 carry
activation, fear-layer ``(kappa, floor)`` grids, ANXIETY ablations, H5/H6 decomposition), so every
walk-forward fold is in-sample with respect to researcher degrees of freedom. The only remaining
honest test is a contiguous holdout tail that is:

1. excluded from walk-forward fold building
   (``run_walk_forward_backtest(..., holdout_days=N)``), and
2. evaluated exactly once, with the evaluation receipt persisted to disk
   (``data/holdout_consumed.jsonl``) so a second "just one more tweak" pass is visibly blocked.

:class:`HoldoutAlreadyConsumed` is raised on reuse unless ``allow_reuse=True`` (the reuse is then
recorded in the receipt).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .trial_registry import (
    _REPO_ROOT,
    append_jsonl_locked,
    read_jsonl,
    registry_spec_hash,
    utc_now_iso,
)

DEFAULT_HOLDOUT_LOCK_PATH = _REPO_ROOT / "data" / "holdout_consumed.jsonl"


class HoldoutAlreadyConsumed(RuntimeError):
    """Raised when a holdout window is re-evaluated without ``allow_reuse``."""


def resolve_holdout_lock_path(path: Path | None = None) -> Path:
    """Resolve the receipt path: explicit ``path`` > ``MSA_HOLDOUT_LOCK`` > repo default."""
    if path is not None:
        return Path(path).expanduser()
    env = (os.environ.get("MSA_HOLDOUT_LOCK") or "").strip()
    if env:
        return Path(env).expanduser()
    return DEFAULT_HOLDOUT_LOCK_PATH


def holdout_spec_hash(
    *,
    dataset: str,
    preset: str,
    margin_model: str,
    window: str,
    days: int,
    config: Mapping[str, Any],
) -> str:
    """Stable hash identifying one holdout evaluation design + window."""
    return registry_spec_hash(
        {
            "kind": "holdout",
            "dataset": dataset,
            "preset": preset,
            "margin_model": margin_model,
            "window": window,
            "days": int(days),
            "config": dict(config),
        }
    )


@dataclass(frozen=True)
class HoldoutRecord:
    spec_hash: str
    label: str
    window: str
    days: int
    consumed_ts: str
    reuse: bool = False
    metrics: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "spec_hash": self.spec_hash,
            "label": self.label,
            "window": self.window,
            "days": self.days,
            "consumed_ts": self.consumed_ts,
            "reuse": self.reuse,
            "metrics": dict(self.metrics),
        }

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> HoldoutRecord:
        return cls(
            spec_hash=str(row.get("spec_hash") or ""),
            label=str(row.get("label") or ""),
            window=str(row.get("window") or ""),
            days=int(row.get("days") or 0),
            consumed_ts=str(row.get("consumed_ts") or ""),
            reuse=bool(row.get("reuse") or False),
            metrics=dict(row.get("metrics") or {}),
        )


class HoldoutLock:
    """Append-only one-shot holdout receipt store (default: ``<repo>/data/holdout_consumed.jsonl``)."""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = resolve_holdout_lock_path(Path(path) if path is not None else None)

    def records(self) -> list[HoldoutRecord]:
        return [HoldoutRecord.from_row(r) for r in read_jsonl(self.path)]

    def is_consumed(self, spec_hash: str | None = None) -> bool:
        rows = self.records()
        if spec_hash is None:
            return bool(rows)
        return any(r.spec_hash == spec_hash for r in rows)

    def consume(
        self,
        *,
        spec_hash: str,
        label: str,
        window: str,
        days: int,
        metrics: Mapping[str, Any] | None = None,
        allow_reuse: bool = False,
    ) -> HoldoutRecord:
        """Record one holdout evaluation; raises unless ``allow_reuse`` when already consumed."""
        prior_rows = self.records()
        already = bool(prior_rows)
        if already and not allow_reuse:
            prior = prior_rows[-1]
            raise HoldoutAlreadyConsumed(
                f"holdout already consumed at {prior.consumed_ts} (window={prior.window}, "
                f"spec_hash={prior.spec_hash[:12]}); pass allow_reuse=True only for an explicitly "
                "documented re-test"
            )
        row = HoldoutRecord(
            spec_hash=spec_hash,
            label=label,
            window=window,
            days=int(days),
            consumed_ts=utc_now_iso(),
            reuse=already,
            metrics=dict(metrics or {}),
        )
        append_jsonl_locked(self.path, row.as_dict())
        return row
