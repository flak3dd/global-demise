"""Warm-up replay must not attach data that was not yet observable (point-in-time look-ahead fix)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime

from macrosentiment.data.commodities_feed import pit_surface, prior_close_value


@dataclass
class _Surf:
    as_of: datetime
    iv30_pct: float = 25.0


def test_surface_only_visible_from_its_as_of():
    surf = _Surf(as_of=datetime(2026, 12, 7, 6, 0, tzinfo=UTC))
    assert pit_surface(surf, datetime(2026, 12, 3, 19, 30, tzinfo=UTC)) is None  # earlier replay bar: look-ahead
    assert pit_surface(surf, datetime(2026, 12, 7, 6, 0, tzinfo=UTC)) is surf  # exactly as-of is observable
    assert pit_surface(surf, datetime(2026, 12, 7, 8, 53, tzinfo=UTC)) is surf
    assert pit_surface(None, datetime(2026, 12, 7, tzinfo=UTC)) is None


def test_prior_close_is_strictly_before_the_date():
    hist = {date(2026, 12, 1): 30.0, date(2026, 12, 2): 31.0, date(2026, 12, 4): 29.5}
    assert prior_close_value(hist, date(2026, 12, 4)) == (date(2026, 12, 2), 31.0)  # same-day close not yet known
    assert prior_close_value(hist, date(2026, 12, 7)) == (date(2026, 12, 4), 29.5)
    assert prior_close_value(hist, date(2026, 12, 1)) is None
    assert prior_close_value({}, date(2026, 12, 1)) is None
