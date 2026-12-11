"""Operational resilience guards: clock sync, crossed/stale market detection, rate limiting & security audit."""

from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

from macrosentiment.core.features import CommodityBar

DEFAULT_MAX_CLOCK_SKEW_MS = 2_000.0
DEFAULT_MAX_JUMP_FRAC = 0.25  # 25% single-bar jump triggers fat-finger / bad-print quarantine


@dataclass(frozen=True)
class ClockSyncStatus:
    checked_at: str
    reference_source: str
    skew_ms: float
    max_allowed_ms: float
    ok: bool

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def check_clock_sync(
    *,
    local_utc: datetime | None = None,
    reference_utc: datetime,
    reference_source: str = "broker_server",
    max_allowed_ms: float = DEFAULT_MAX_CLOCK_SKEW_MS,
) -> ClockSyncStatus:
    """Measure local wall-clock skew against an authoritative exchange/broker/NTP UTC timestamp."""
    now = local_utc or datetime.now(UTC)
    skew_ms = (now - reference_utc).total_seconds() * 1000.0
    return ClockSyncStatus(
        checked_at=now.isoformat(),
        reference_source=reference_source,
        skew_ms=round(skew_ms, 2),
        max_allowed_ms=max_allowed_ms,
        ok=abs(skew_ms) <= max_allowed_ms,
    )


@dataclass(frozen=True)
class MarketSanityResult:
    ok: bool
    faults: list[str]


def check_market_sanity(
    bar: CommodityBar,
    *,
    prev_close: float | None = None,
    bid: float | None = None,
    ask: float | None = None,
    now_utc: datetime | None = None,
    max_stale_min: float | None = None,
    max_jump_frac: float = DEFAULT_MAX_JUMP_FRAC,
) -> MarketSanityResult:
    """Detect crossed quotes, inverted OHLC, stale timestamps, and fat-finger price prints before ordering."""
    faults: list[str] = []
    if bid is not None and ask is not None:
        if not (math.isfinite(bid) and math.isfinite(ask)):
            faults.append("non_finite_bid_ask")
        elif bid > ask:
            faults.append(f"crossed_market(bid={bid}>ask={ask})")
    if not all(math.isfinite(x) for x in (bar.open, bar.high, bar.low, bar.close)):
        faults.append("non_finite_ohlc")
    elif bar.high < bar.low or bar.low > min(bar.open, bar.close) or bar.high < max(bar.open, bar.close):
        faults.append("inverted_ohlc")
    if prev_close is not None and prev_close > 0.0 and bar.close > 0.0:
        jump = abs(bar.close - prev_close) / prev_close
        if jump > max_jump_frac:
            faults.append(f"price_jump({jump * 100.0:.1f}%>{max_jump_frac * 100.0:.0f}%)")
    if now_utc is not None and max_stale_min is not None:
        age_min = (now_utc - bar.ts).total_seconds() / 60.0
        if age_min > max_stale_min:
            faults.append(f"stale_bar({age_min:.1f}m>{max_stale_min:.1f}m)")
    return MarketSanityResult(ok=not faults, faults=faults)


class SlidingWindowRateLimiter:
    """In-memory sliding-window rate limiter protecting control API endpoints and order submission."""

    def __init__(self, max_events: int, window_s: float) -> None:
        self.max_events = max(1, int(max_events))
        self.window_s = max(0.1, float(window_s))
        self._buckets: dict[str, deque[float]] = {}

    def allow(self, key: str = "global", *, now_mono: float | None = None) -> bool:
        t = time.monotonic() if now_mono is None else now_mono
        q = self._buckets.setdefault(key, deque())
        cutoff = t - self.window_s
        while q and q[0] <= cutoff:
            q.popleft()
        if len(q) >= self.max_events:
            return False
        q.append(t)
        return True

    def count(self, key: str = "global", *, now_mono: float | None = None) -> int:
        t = time.monotonic() if now_mono is None else now_mono
        q = self._buckets.get(key)
        if not q:
            return 0
        cutoff = t - self.window_s
        while q and q[0] <= cutoff:
            q.popleft()
        return len(q)


def audit_runtime_security(
    *,
    host: str,
    api_token: str | None,
    execution_adapter: str,
) -> list[str]:
    """Return security posture findings (e.g. non-loopback or live execution without API key auth)."""
    findings: list[str] = []
    is_loopback = host in ("127.0.0.1", "localhost", "::1")
    if not is_loopback and not api_token:
        findings.append(f"Control API bound to non-loopback host {host!r} without MSA_API_TOKEN/MSA_API_TOKEN_FILE")
    if execution_adapter != "paper" and not api_token:
        findings.append(f"Live execution adapter {execution_adapter!r} configured without API authentication token")
    if api_token is not None and len(api_token) < 16:
        findings.append("API token length < 16 chars; rotate to >= 32-byte random secret")
    return findings
