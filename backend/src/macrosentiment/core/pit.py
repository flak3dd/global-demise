"""Point-in-time release-time models, as-of vintage queries, and §8.3 event blackouts (spec v3.2)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from macrosentiment.core.commodity import add_bdays

ET = ZoneInfo("America/New_York")
INGEST_LATENCY = timedelta(minutes=5)  # p95 ingest latency stand-in (spec v3.2 Appendix B)


def _et(d: date, hh: int, mm: int) -> datetime:
    return datetime.combine(d, time(hh, mm), ET).astimezone(UTC)


def _shift(d: date, lo: date, hol: frozenset[date]) -> date:
    """Fallback holiday rule: shift forward one bday per weekday holiday in [lo, d]."""
    n = sum(1 for h in hol if lo <= h <= d and h.weekday() < 5)
    for _ in range(n):
        d = add_bdays(d, 1, hol)
    return d


def cot_available_ts(
    asof_tuesday: date,
    hol: frozenset[date] = frozenset(),
    overrides: dict[date, datetime] | None = None,
) -> tuple[datetime, str]:
    """CFTC Commitments of Traders: Tuesday close -> Friday 15:30 ET + ingest latency."""
    if asof_tuesday.weekday() != 1:
        raise ValueError("COT as-of date must be a Tuesday")
    if overrides and asof_tuesday in overrides:
        return overrides[asof_tuesday].astimezone(UTC) + INGEST_LATENCY, "schedule"
    rel = _shift(asof_tuesday + timedelta(days=3), asof_tuesday - timedelta(days=1), hol)
    return _et(rel, 15, 30) + INGEST_LATENCY, "rule_fallback"


def eia_wpsr_available_ts(
    week_ending_friday: date,
    hol: frozenset[date] = frozenset(),
    overrides: dict[date, datetime] | None = None,
) -> tuple[datetime, str]:
    """EIA Weekly Petroleum Status Report: week ending Friday -> Wednesday 10:30 ET + latency."""
    if overrides and week_ending_friday in overrides:
        return overrides[week_ending_friday].astimezone(UTC) + INGEST_LATENCY, "schedule"
    wed = week_ending_friday + timedelta(days=5)
    return _et(_shift(wed, wed - timedelta(days=2), hol), 10, 30) + INGEST_LATENCY, "rule_fallback"


def eia_storage_available_ts(
    week_ending_friday: date,
    hol: frozenset[date] = frozenset(),
    overrides: dict[date, datetime] | None = None,
) -> tuple[datetime, str]:
    """EIA Weekly Natural Gas Storage Report: week ending Friday -> Thursday 10:30 ET + latency."""
    if overrides and week_ending_friday in overrides:
        return overrides[week_ending_friday].astimezone(UTC) + INGEST_LATENCY, "schedule"
    thu = week_ending_friday + timedelta(days=6)
    return _et(_shift(thu, thu - timedelta(days=3), hol), 10, 30) + INGEST_LATENCY, "rule_fallback"


@dataclass(frozen=True)
class PITRecord:
    series: str
    event_ts: datetime
    publish_ts: datetime
    available_ts: datetime
    value: float
    vintage: int = 0


def asof(records: list[PITRecord], series: str, decision_ts: datetime) -> PITRecord | None:
    """Latest event visible at ``decision_ts``, using the latest vintage available by then."""
    vis = [r for r in records if r.series == series and r.available_ts <= decision_ts]
    if not vis:
        return None
    latest_event = max(r.event_ts for r in vis)
    return max((r for r in vis if r.event_ts == latest_event), key=lambda r: r.vintage)


# ---- §8.3 Scheduled Event Blackout & Pre-Event Multiplier ---------------------------------


@dataclass(frozen=True)
class EventWindowState:
    blackout: bool = False  # Tier A [-30m, +15m]: no new entries
    m_event: float = 1.0  # 0.5 during pre-event window (Tier A [-2h, -30m] or Tier B [-2h, +15m])
    active_event: str | None = None


def scheduled_event_state(
    root: str,
    now_utc: datetime,
    hol: frozenset[date] = frozenset(),
) -> EventWindowState:
    """Evaluate recurring Tier-A / Tier-B agency windows for ``root`` at ``now_utc`` (§8.3)."""
    et = now_utc.astimezone(ET)
    d = et.date()
    if d in hol or d.weekday() >= 5:
        return EventWindowState()

    candidates: list[tuple[datetime, str, str]] = []  # (release_utc, name, tier)

    # EIA Weekly Petroleum Status (Wed 10:30 ET, shifts on Mon/Tue/Wed holiday) -> CL Tier A
    if root == "CL":
        prev_fri = d - timedelta(days=(d.weekday() - 4) % 7 or 7)
        rel_utc, _ = eia_wpsr_available_ts(prev_fri, hol)
        candidates.append((rel_utc - INGEST_LATENCY, "EIA Weekly Petroleum", "A"))

    # EIA Natural Gas Storage (Thu 10:30 ET) -> NG Tier A
    if root == "NG":
        prev_fri = d - timedelta(days=(d.weekday() - 4) % 7 or 7)
        rel_utc, _ = eia_storage_available_ts(prev_fri, hol)
        candidates.append((rel_utc - INGEST_LATENCY, "EIA NatGas Storage", "A"))

    # USDA Export Sales (Thu 08:30 ET) & Crop Progress (Mon 16:00 ET Apr-Nov) -> grains Tier B
    if root in ("ZC", "ZS", "ZW"):
        if d.weekday() == 3:
            candidates.append((_et(d, 8, 30), "USDA Export Sales", "B"))
        if d.weekday() == 0 and 4 <= d.month <= 11:
            candidates.append((_et(d, 16, 0), "USDA Crop Progress", "B"))

    # NFP (first Friday of month, 08:30 ET) -> GC/SI Tier A, others Tier B
    if d.weekday() == 4 and 1 <= d.day <= 7:
        tier = "A" if root in ("GC", "SI") else "B"
        candidates.append((_et(d, 8, 30), "US Nonfarm Payrolls", tier))

    best = EventWindowState()
    for rel_utc, label, tier in candidates:
        dt_min = (now_utc - rel_utc).total_seconds() / 60.0  # negative = before release
        if tier == "A":
            if -30.0 <= dt_min <= 15.0:
                return EventWindowState(blackout=True, m_event=0.5, active_event=label)
            if -120.0 <= dt_min < -30.0:
                best = EventWindowState(blackout=False, m_event=0.5, active_event=label)
        elif tier == "B" and -120.0 <= dt_min <= 15.0 and best.m_event > 0.5:
            best = EventWindowState(blackout=False, m_event=0.5, active_event=label)
    return best

