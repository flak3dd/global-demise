"""Point-in-time release-time models, as-of vintage queries, and §8.3 event blackouts / pre-event trims (spec v3.2)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from macrosentiment.core.commodity import SPECS, add_bdays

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


# ---- Scheduled Tier-A Macro Release Calendars (WASDE, FOMC, OPEC+) ------------------------
# Published advance calendars (Federal Reserve FOMC, USDA WASDE, OPEC+ JMMC/Ministerial).
# Deterministic rule fallbacks handle years beyond the explicit table so pre-event trims
# remain active without manual calendar edits.

FOMC_ANNOUNCEMENT_DATES: frozenset[date] = frozenset(
    {
        # 2020-2024 historical (for PIT backtests)
        date(2020, 1, 29), date(2020, 3, 15), date(2020, 4, 29), date(2020, 6, 10),
        date(2020, 7, 29), date(2020, 9, 16), date(2020, 11, 5), date(2020, 12, 16),
        date(2021, 1, 27), date(2021, 3, 17), date(2021, 4, 28), date(2021, 6, 16),
        date(2021, 7, 28), date(2021, 9, 22), date(2021, 11, 3), date(2021, 12, 15),
        date(2022, 1, 26), date(2022, 3, 16), date(2022, 5, 4), date(2022, 6, 15),
        date(2022, 7, 27), date(2022, 9, 21), date(2022, 11, 2), date(2022, 12, 14),
        date(2023, 2, 1), date(2023, 3, 22), date(2023, 5, 3), date(2023, 6, 14),
        date(2023, 7, 26), date(2023, 9, 20), date(2023, 11, 1), date(2023, 12, 13),
        date(2024, 1, 31), date(2024, 3, 20), date(2024, 5, 1), date(2024, 6, 12),
        date(2024, 7, 31), date(2024, 9, 18), date(2024, 11, 7), date(2024, 12, 18),
        # 2025-2027 published Federal Reserve FOMC schedule (14:00 ET)
        date(2025, 1, 29), date(2025, 3, 19), date(2025, 5, 7), date(2025, 6, 18),
        date(2025, 7, 30), date(2025, 9, 17), date(2025, 10, 29), date(2025, 12, 10),
        date(2026, 1, 28), date(2026, 3, 18), date(2026, 4, 29), date(2026, 6, 17),
        date(2026, 7, 29), date(2026, 9, 16), date(2026, 10, 28), date(2026, 12, 9),
        date(2027, 1, 27), date(2027, 3, 17), date(2027, 4, 28), date(2027, 6, 9),
        date(2027, 7, 28), date(2027, 9, 15), date(2027, 10, 27), date(2027, 12, 8),
    }
)

WASDE_RELEASE_DATES: frozenset[date] = frozenset(
    {
        # 2024-2027 USDA WASDE monthly release dates (12:00 ET)
        date(2024, 1, 12), date(2024, 2, 8), date(2024, 3, 8), date(2024, 4, 11),
        date(2024, 5, 10), date(2024, 6, 12), date(2024, 7, 12), date(2024, 8, 12),
        date(2024, 9, 12), date(2024, 10, 11), date(2024, 11, 8), date(2024, 12, 10),
        date(2025, 1, 10), date(2025, 2, 11), date(2025, 3, 11), date(2025, 4, 10),
        date(2025, 5, 12), date(2025, 6, 12), date(2025, 7, 11), date(2025, 8, 12),
        date(2025, 9, 12), date(2025, 10, 9), date(2025, 11, 10), date(2025, 12, 9),
        date(2026, 1, 12), date(2026, 2, 10), date(2026, 3, 10), date(2026, 4, 9),
        date(2026, 5, 12), date(2026, 6, 11), date(2026, 7, 10), date(2026, 8, 12),
        date(2026, 9, 11), date(2026, 10, 9), date(2026, 11, 10), date(2026, 12, 10),
        date(2027, 1, 12), date(2027, 2, 9), date(2027, 3, 10), date(2027, 4, 9),
        date(2027, 5, 11), date(2027, 6, 10), date(2027, 7, 12), date(2027, 8, 12),
        date(2027, 9, 10), date(2027, 10, 12), date(2027, 11, 9), date(2027, 12, 10),
    }
)

OPEC_MINISTERIAL_DATES: frozenset[date] = frozenset(
    {
        # Scheduled OPEC+ Ministerial / JMMC decision dates (09:00 ET)
        date(2020, 3, 6), date(2020, 4, 9), date(2020, 6, 6), date(2020, 12, 3),
        date(2021, 1, 5), date(2021, 3, 4), date(2021, 4, 1), date(2021, 7, 18),
        date(2021, 10, 4), date(2021, 12, 2),
        date(2022, 2, 2), date(2022, 6, 2), date(2022, 8, 3), date(2022, 10, 5), date(2022, 12, 4),
        date(2023, 6, 4), date(2023, 11, 30),
        date(2024, 6, 2), date(2024, 12, 5),
        date(2025, 5, 28), date(2025, 11, 30),
        date(2026, 6, 1), date(2026, 12, 2),
        date(2027, 6, 1), date(2027, 12, 1),
    }
)


def _is_wasde_date(d: date, hol: frozenset[date]) -> bool:
    if d in WASDE_RELEASE_DATES:
        return True
    if 2024 <= d.year <= 2027:
        return False
    # Rule fallback outside 2024-2027: 8th business day of the month (~10th-12th calendar day)
    first = date(d.year, d.month, 1)
    bd = first
    if bd.weekday() >= 5 or bd in hol:
        bd = add_bdays(bd, 1, hol)
    target = add_bdays(bd, 7, hol)
    return d == target


# ---- §8.3 Scheduled Event Blackout & Pre-Event Existing-Position Trim ----------------------


@dataclass(frozen=True)
class EventWindowState:
    blackout: bool = False  # Tier A [-30m, +15m]: no new entries
    m_event: float = 1.0  # 0.5 during pre-event window (Tier A [-2h, -30m] or Tier B [-2h, +15m])
    active_event: str | None = None
    pre_event_trim: bool = False  # True during Tier A [-2h, -15m]: actively trim existing open gap exposure
    event_key: str = ""
    tier: str = ""  # "A" | "B" | ""
    minutes_to_release: float | None = None


def _easter(year: int) -> date:
    """Gregorian Easter Sunday (anonymous algorithm)."""
    a, b, c = year % 19, year // 100, year % 100
    d_, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d_ - g + 15) % 30
    i, k = c // 4, c % 4
    el = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * el) // 451
    month = (h + el - 7 * m + 114) // 31
    day = (h + el - 7 * m + 114) % 31 + 1
    return date(year, month, day)


def _is_good_friday(d: date) -> bool:
    return d == _easter(d.year) - timedelta(days=2)


def _nfp_release_date(year: int, month: int, hol: frozenset[date]) -> date:
    """BLS Employment Situation date: the first Friday of the month, which is still released on Good Friday; when the
    Friday is a fixed-date federal holiday it moves to the prior Thursday (Jul 4 / Dec 25) or, for Jan 1, to the next
    Friday."""
    first = date(year, month, 1)
    fri = first + timedelta(days=(4 - first.weekday()) % 7)
    if fri not in hol or _is_good_friday(fri):
        return fri
    if fri.month == 1 and fri.day == 1:
        return fri + timedelta(days=7)
    return fri - timedelta(days=1)


def _is_nfp_date(d: date, hol: frozenset[date]) -> bool:
    return d == _nfp_release_date(d.year, d.month, hol)


def _is_us_cpi_date(d: date, hol: frozenset[date]) -> bool:
    """Deterministic BLS US CPI release rule fallback (~8th business day of the month, 10th-14th, 08:30 ET)."""
    first = date(d.year, d.month, 1)
    bd = first if (first.weekday() < 5 and first not in hol) else add_bdays(first, 1, hol)
    target = add_bdays(bd, 7, hol)
    return d == target


def _is_cattle_on_feed_date(d: date, hol: frozenset[date]) -> bool:
    """USDA Cattle on Feed: typically the 3rd Friday of each month at 15:00 ET."""
    first = date(d.year, d.month, 1)
    third_fri = first + timedelta(days=(4 - first.weekday()) % 7 + 14)
    if third_fri in hol:
        third_fri = add_bdays(third_fri, -1, hol)
    return d == third_fri


def _tier_a_candidates_for_date(
    root: str,
    d: date,
    hol: frozenset[date] = frozenset(),
    *,
    extra_opec_dates: frozenset[date] = frozenset(),
    allow_weekend: bool = False,
) -> list[tuple[datetime, str, str]]:
    """Return all ``(release_utc, label, tier)`` events for ``root`` on ET calendar date ``d``.

    ``allow_weekend=True`` additionally returns explicitly dated weekend meetings (OPEC+ ministerial, emergency FOMC)
    so a Friday-close pre-event trim can see a Saturday/Sunday release before the next session opens.
    """
    weekend = d.weekday() >= 5
    if (d in hol and not _is_good_friday(d)) or (weekend and not allow_weekend):
        return []

    spec = SPECS.get(root)
    is_financial = spec is not None and spec.asset_class in ("equities", "fx", "rates")
    candidates: list[tuple[datetime, str, str]] = []
    if weekend:
        if root in ("CL", "RB", "HO") and (d in OPEC_MINISTERIAL_DATES or d in extra_opec_dates):
            candidates.append((_et(d, 9, 0), "OPEC+ Ministerial", "A"))
        if (root in ("GC", "SI", "HG", "CL", "PL") or is_financial) and d in FOMC_ANNOUNCEMENT_DATES:
            candidates.append((_et(d, 14, 0), "FOMC Rate Decision", "A"))
        return candidates

    # 1. EIA Weekly Petroleum Status (Wed 10:30 ET, holiday-shifted) -> CL, RB, HO Tier A
    if root in ("CL", "RB", "HO"):
        prev_fri = d - timedelta(days=(d.weekday() - 4) % 7 or 7)
        rel_utc, _ = eia_wpsr_available_ts(prev_fri, hol)
        candidates.append((rel_utc - INGEST_LATENCY, "EIA Weekly Petroleum", "A"))

    # 2. EIA Natural Gas Storage (Thu 10:30 ET, holiday-shifted) -> NG Tier A
    if root == "NG":
        prev_fri = d - timedelta(days=(d.weekday() - 4) % 7 or 7)
        rel_utc, _ = eia_storage_available_ts(prev_fri, hol)
        candidates.append((rel_utc - INGEST_LATENCY, "EIA NatGas Storage", "A"))

    # 3. USDA WASDE (12:00 ET, monthly) -> grains & oilseeds Tier A (prevents limit-lock gap traps)
    if root in ("ZC", "ZS", "ZW", "ZM", "ZL", "KE") and _is_wasde_date(d, hol):
        candidates.append((_et(d, 12, 0), "USDA WASDE", "A"))

    # 4. OPEC+ Ministerial / JMMC (09:00 ET) -> CL, RB, HO Tier A
    if root in ("CL", "RB", "HO") and (d in OPEC_MINISTERIAL_DATES or d in extra_opec_dates):
        candidates.append((_et(d, 9, 0), "OPEC+ Ministerial", "A"))

    # 5. FOMC Rate Decision (14:00 ET, 8x/yr) -> metals, crude, equities, FX, rates Tier A
    if (root in ("GC", "SI", "HG", "CL", "PL") or is_financial) and d in FOMC_ANNOUNCEMENT_DATES:
        candidates.append((_et(d, 14, 0), "FOMC Rate Decision", "A"))

    # 6. US Nonfarm Payrolls (1st Friday 08:30 ET) -> GC, SI, equities, FX, rates Tier A; others Tier B
    if _is_nfp_date(d, hol):
        tier = "A" if (root in ("GC", "SI") or is_financial) else "B"
        candidates.append((_et(d, 8, 30), "US Nonfarm Payrolls", tier))

    # 7. US CPI (monthly 08:30 ET) -> equities, FX, rates Tier A
    if is_financial and _is_us_cpi_date(d, hol):
        candidates.append((_et(d, 8, 30), "US CPI Release", "A"))

    # 8. USDA Export Sales (Thu 08:30 ET) & Crop Progress (Mon 16:00 ET Apr-Nov) -> grains Tier B
    if root in ("ZC", "ZS", "ZW", "ZM", "ZL", "KE"):
        if d.weekday() == 3:
            candidates.append((_et(d, 8, 30), "USDA Export Sales", "B"))
        if d.weekday() == 0 and 4 <= d.month <= 11:
            candidates.append((_et(d, 16, 0), "USDA Crop Progress", "B"))

    # 9. USDA Livestock reports (Cattle on Feed 3rd Fri 15:00 ET) -> livestock Tier B
    if root in ("LE", "GF", "HE") and _is_cattle_on_feed_date(d, hol):
        candidates.append((_et(d, 15, 0), "USDA Livestock Report", "B"))

    return candidates


def next_tier_a_event_on_date(
    root: str,
    d: date,
    hol: frozenset[date] = frozenset(),
    *,
    extra_opec_dates: frozenset[date] = frozenset(),
) -> tuple[bool, str, str]:
    """Return ``(has_tier_a, label, event_key)`` if ``root`` faces a Tier-A release on ET date ``d``."""
    for rel_utc, label, tier in _tier_a_candidates_for_date(root, d, hol, extra_opec_dates=extra_opec_dates):
        if tier == "A" and rel_utc.astimezone(ET).date() == d:
            return True, label, f"{root}:{label}:{d.isoformat()}"
    return False, "", ""


def next_tier_a_event_after_close(
    root: str,
    d_close: date,
    hol: frozenset[date] = frozenset(),
    *,
    extra_opec_dates: frozenset[date] = frozenset(),
) -> tuple[bool, str, str]:
    """Tier-A release that lands before the NEXT trading session opens: any calendar day after ``d_close`` up to and
    including the next business day (so a Friday close sees a Sunday OPEC+ meeting as well as Monday releases)."""
    nxt = add_bdays(d_close, 1, hol)
    d = d_close + timedelta(days=1)
    while d <= nxt:
        for rel_utc, label, tier in _tier_a_candidates_for_date(
            root, d, hol, extra_opec_dates=extra_opec_dates, allow_weekend=True
        ):
            if tier == "A" and rel_utc.astimezone(ET).date() == d:
                return True, label, f"{root}:{label}:{d.isoformat()}"
        d += timedelta(days=1)
    return False, "", ""


def scheduled_event_state(
    root: str,
    now_utc: datetime,
    hol: frozenset[date] = frozenset(),
    *,
    extra_opec_dates: frozenset[date] = frozenset(),
) -> EventWindowState:
    """Evaluate recurring Tier-A / Tier-B agency windows for ``root`` at ``now_utc`` (§8.3).

    Tier-A windows (EIA, WASDE, OPEC+, FOMC, NFP on GC/SI):
      * ``[-120m, -15m]`` before release: ``pre_event_trim=True`` and ``m_event=0.5`` (actively cuts
        *existing* open gap exposure ahead of the release, in addition to halving new target size).
      * ``[-30m, +15m]`` around release: ``blackout=True`` (no new risk-increasing entries).
    Tier-B windows:
      * ``[-120m, +15m]``: ``m_event=0.5`` for new sizing (no forced trim of existing positions).
    """
    et = now_utc.astimezone(ET)
    d = et.date()
    candidates = _tier_a_candidates_for_date(root, d, hol, extra_opec_dates=extra_opec_dates)
    if not candidates:
        return EventWindowState()

    best = EventWindowState()
    for rel_utc, label, tier in candidates:
        dt_min = (now_utc - rel_utc).total_seconds() / 60.0  # negative = before release
        ev_key = f"{root}:{label}:{rel_utc.astimezone(ET).date().isoformat()}"
        if tier == "A":
            if -30.0 <= dt_min <= 15.0:
                return EventWindowState(
                    blackout=True,
                    m_event=0.5,
                    active_event=label,
                    pre_event_trim=(-30.0 <= dt_min <= -15.0),
                    event_key=ev_key,
                    tier="A",
                    minutes_to_release=round(-dt_min, 1),
                )
            if -120.0 <= dt_min < -30.0:
                best = EventWindowState(
                    blackout=False,
                    m_event=0.5,
                    active_event=label,
                    pre_event_trim=True,
                    event_key=ev_key,
                    tier="A",
                    minutes_to_release=round(-dt_min, 1),
                )
        elif tier == "B" and -120.0 <= dt_min <= 15.0 and best.m_event > 0.5:
            best = EventWindowState(
                blackout=False,
                m_event=0.5,
                active_event=label,
                pre_event_trim=False,
                event_key=ev_key,
                tier="B",
                minutes_to_release=round(-dt_min, 1),
            )
    return best
