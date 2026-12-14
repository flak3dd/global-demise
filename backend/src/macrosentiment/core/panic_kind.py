"""Panic sub-type label: supply shock vs demand collapse vs macro liquidation (spec v3.2 §4.2)."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class PanicKind(Enum):
    SUPPLY_SHOCK = "supply_shock"  # price up, curve into steeper backwardation
    DEMAND_COLLAPSE = "demand_collapse"  # price down, curve into contango blowout
    MACRO_LIQUIDATION = "macro_liquidation"  # broad cross-commodity + cross-asset de-risking
    UNCLASSIFIED = "unclassified"


H1_ELIGIBLE_KINDS = frozenset({PanicKind.DEMAND_COLLAPSE, PanicKind.MACRO_LIQUIDATION})


@dataclass(frozen=True)
class KindParams:
    curve_z: float = 2.0  # |z| of 5-session change in seasonally adjusted roll yield
    ret_z: float = 1.0  # z of 5-session vol-normalised return
    breadth: float = 0.5  # share of universe in ANXIETY or PANIC
    breadth_ret_z: float = -0.5


def classify(
    d_ry_z: float,
    ret_z: float,
    breadth: float,
    macro_stress: bool,
    p: KindParams = KindParams(),
) -> PanicKind:
    """Label a Panic from the curve and price, never from F (F is direction-agnostic)."""
    if not all(math.isfinite(x) for x in (d_ry_z, ret_z, breadth)):
        return PanicKind.UNCLASSIFIED  # fail safe: UNCLASSIFIED blocks H1
    if d_ry_z >= p.curve_z and ret_z >= p.ret_z:
        return PanicKind.SUPPLY_SHOCK
    if d_ry_z <= -p.curve_z and ret_z <= -p.ret_z:
        return PanicKind.DEMAND_COLLAPSE
    if breadth >= p.breadth and macro_stress and ret_z <= p.breadth_ret_z:
        return PanicKind.MACRO_LIQUIDATION
    return PanicKind.UNCLASSIFIED


@dataclass
class PanicKindTracker:
    """One label per Panic episode_id (§4.2).

    UNCLASSIFIED may be upgraded once; a labelled episode never changes label.
    A contradicting label sets ``conflict``, blocking H1 for the rest of the episode.
    """

    labels: dict[str, PanicKind] = field(default_factory=dict)
    conflicts: set[str] = field(default_factory=set)

    def update(self, episode_id: str, kind: PanicKind) -> PanicKind:
        cur = self.labels.get(episode_id, PanicKind.UNCLASSIFIED)
        if cur is PanicKind.UNCLASSIFIED:
            self.labels[episode_id] = kind
        elif (
            kind is not PanicKind.UNCLASSIFIED
            and kind is not cur
            # DEMAND_COLLAPSE broadening into MACRO_LIQUIDATION (or back) keeps the episode H1-eligible; only a
            # contradiction involving SUPPLY_SHOCK is a genuine conflict. The first label is kept either way.
            and not (cur in H1_ELIGIBLE_KINDS and kind in H1_ELIGIBLE_KINDS)
        ):
            self.conflicts.add(episode_id)
        return self.labels[episode_id]

    def get(self, episode_id: str | None) -> PanicKind:
        if episode_id is None:
            return PanicKind.UNCLASSIFIED
        return self.labels.get(episode_id, PanicKind.UNCLASSIFIED)

    def has_conflict(self, episode_id: str | None) -> bool:
        return episode_id is not None and episode_id in self.conflicts

    def h1_eligible(self, episode_id: str) -> bool:
        return (
            self.labels.get(episode_id) in (PanicKind.DEMAND_COLLAPSE, PanicKind.MACRO_LIQUIDATION)
            and episode_id not in self.conflicts
        )

    def snapshot(self) -> dict[str, Any]:
        return {
            "labels": {k: v.value for k, v in self.labels.items()},
            "conflicts": sorted(self.conflicts),
        }

    @classmethod
    def restore(cls, snap: dict[str, Any]) -> PanicKindTracker:
        return cls(
            {k: PanicKind(v) for k, v in snap.get("labels", {}).items()},
            set(snap.get("conflicts", [])),
        )

