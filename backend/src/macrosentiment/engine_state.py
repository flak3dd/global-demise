"""Durable engine state: capture / restore of the risk-critical pieces so a restart cannot clear them.

What is persisted (``state`` table, key ``engine_state``): circuit breaker (+ its 20-day equity window),
episode locks / post-stop cooldowns, hypothesis toggles, active roots, the paper broker (cash, open positions with
stops, cumulative costs), per-commodity regime / panic-kind / episode trackers, and the engine status.

Restore rules are *monotone toward caution*: where the saved and the freshly warmed-up value disagree, the more
restrictive one wins (breaker severity, regime multiplier, union of locks). Restoring never re-enables a
hypothesis, never loosens a breaker state and never restores runtime profile edits (profiles are deliberately
re-read from the launch configuration; the saved profile is recorded for the audit trail only).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from macrosentiment.core.panic_kind import PanicKindTracker
from macrosentiment.core.regime import Regime
from macrosentiment.core.risk import REGIME_MULTIPLIER, BreakerState, CircuitBreaker
from macrosentiment.core.signals import EpisodeLocks, EpisodeTracker

if TYPE_CHECKING:
    from macrosentiment.engine import Engine

log = logging.getLogger(__name__)

STATE_KEY = "engine_state"
STATE_VERSION = 1
MAX_POSITION_AGE = timedelta(days=30)  # older saved books are treated as stale and not restored

_SEVERITY = {
    BreakerState.NORMAL: 0,
    BreakerState.PROBATION: 1,
    BreakerState.RISK_HALVED: 1,
    BreakerState.HALTED: 2,
    BreakerState.LOCKED: 3,
}


def capture(eng: Engine) -> dict[str, Any]:
    """JSON-serialisable snapshot of the durable state."""
    return {
        "version": STATE_VERSION,
        "saved_wall_ts": datetime.now(UTC).isoformat(),
        "feed": eng.settings.feed,
        "market_time": eng.market_time.isoformat() if eng.market_time else None,
        "status": eng.status,
        "config_hash": eng.config_hash,
        "live_config_locked": eng.live_config_locked,
        "sizing_overrides": eng._sizing_overrides(),
        "profile_record": {  # audit trail only - NOT restored
            "name": eng.base_profile.name,
            "base": eng.base_profile.as_dict(),
            "weights": dict(eng.profile_weights),
        },
        "breaker": eng.breaker.snapshot(),
        "eq_20d": [round(float(x), 4) for x in eng._eq_20d],
        "locks": eng.locks.snapshot(),
        "hypotheses": {hid: bool(h.enabled) for hid, h in eng.hypotheses.items()},
        "active_roots": sorted(eng.active_roots),
        "broker": eng.broker.snapshot(),
        "slots": {
            root: {
                "regime": slot.regime.snapshot(),
                "panic_kind": slot.panic_kind.snapshot(),
                "panic_ep": slot.panic_ep.snapshot(),
                "euph_ep": slot.euph_ep.snapshot(),
                "cshort_ep": slot.cshort_ep.snapshot(),
            }
            for root, slot in eng.slots.items()
        },
    }


def _parse_ts(raw: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(raw) if raw else None
    except ValueError:
        return None


def restore(eng: Engine, saved: dict[str, Any] | None) -> list[str]:
    """Apply ``saved`` onto a freshly warmed-up engine. Returns human-readable notes (also logged as an event)."""
    if not saved:
        return ["no saved engine_state: nothing to restore"]
    if saved.get("version") != STATE_VERSION:
        return [f"saved engine_state version {saved.get('version')!r} != {STATE_VERSION}: skipped"]
    if saved.get("feed") != eng.settings.feed:
        return [f"saved feed {saved.get('feed')!r} != current {eng.settings.feed!r}: skipped"]

    notes: list[str] = []

    # --- circuit breaker: more restrictive of (saved, replay) wins; HWM never goes down ----------------------
    try:
        sb = CircuitBreaker.from_snapshot(saved["breaker"])
        cur = eng.breaker
        if _SEVERITY[sb.state] >= _SEVERITY[cur.state]:
            # copy the dynamic fields onto the live object: its configured thresholds are kept
            for f in (
                "state",
                "session_start_equity",
                "daily_stopped",
                "probation_start_equity",
                "anchor_peak",
                "cooldown_until",
                "probation_trades",
                "opportunities_total",
                "opportunities_starved",
            ):
                setattr(cur, f, getattr(sb, f))
            cur.hwm = max(sb.hwm, cur.hwm)
            notes.append(f"breaker restored: {cur.state.value} (hwm {cur.hwm:.2f}, daily_stopped={cur.daily_stopped})")
        else:
            cur.hwm = max(cur.hwm, sb.hwm)
            notes.append(
                f"breaker kept: warm-up state {cur.state.value} is more restrictive than saved {sb.state.value}"
            )
        win = [float(x) for x in saved.get("eq_20d", []) if float(x) > 0]
        if win:
            eng._eq_20d.clear()
            eng._eq_20d.extend(win)
    except (KeyError, TypeError, ValueError) as exc:
        notes.append(f"breaker restore FAILED ({exc.__class__.__name__}); keeping warm-up state")

    # --- episode locks: union (consumed keys, latest cooldown) ----------------------------------------------
    try:
        locks = EpisodeLocks.from_snapshot(saved.get("locks", {}))
        locks._consumed |= eng.locks._consumed
        for k, until in eng.locks._cooldown_until.items():
            if k not in locks._cooldown_until or until > locks._cooldown_until[k]:
                locks._cooldown_until[k] = until
        eng.locks = locks
        notes.append(f"episode locks restored: {len(locks._consumed)} consumed, {len(locks._cooldown_until)} cooldowns")
    except (KeyError, TypeError, ValueError) as exc:
        notes.append(f"lock restore FAILED ({exc.__class__.__name__})")

    # --- hypothesis toggles: only ever *disable* (never re-enable something an operator turned off) ---------
    for hid, enabled in saved.get("hypotheses", {}).items():
        hyp = eng.hypotheses.get(hid)
        if hyp is not None and hyp.enabled and not enabled:
            hyp.enabled = False
            notes.append(f"hypothesis {hid} stays disabled (saved state)")

    # --- active roots (preserve operator toggles on previously known roots; keep newly added universe roots active) ---
    saved_slot_keys = set((saved.get("slots") or {}).keys())
    saved_active = {r for r in saved.get("active_roots", []) if r in eng.slots}
    if saved_active:
        newly_added = {r for r in eng.active_roots if saved_slot_keys and r not in saved_slot_keys}
        merged_roots = saved_active | newly_added
        if merged_roots != eng.active_roots:
            notes.append(f"active roots restored: {sorted(merged_roots)} (was {sorted(eng.active_roots)})")
            eng.active_roots = merged_roots

    # --- per-commodity regime / panic-kind / episodes -------------------------------------------------------
    now = eng.market_time
    for root, ss in saved.get("slots", {}).items():
        slot = eng.slots.get(root)
        if slot is None:
            continue
        try:
            rs = ss.get("regime")
            if rs and now is not None:
                saved_state = Regime(rs["state"])
                if REGIME_MULTIPLIER[saved_state] < REGIME_MULTIPLIER[slot.regime.state]:
                    # Mutate the replay-warmed machine in place: its own clock (``_last_ts``) must stay the replay
                    # clock - re-anchoring it to the saved wall/market time makes the next live bar non-monotonic
                    # ("Timestamps must be monotonic") because live 1-minute bars fill the gap after warm-up.
                    m = slot.regime
                    m.state = saved_state
                    m._active_in_state_min = float(rs.get("active_in_state_min", 0.0))
                    m._clear_pending()
                    notes.append(f"{root} regime restored: {saved_state.value} (replay had less restrictive state)")
            if "panic_kind" in ss:
                pk = PanicKindTracker.restore(ss["panic_kind"])
                pk.labels.update({k: v for k, v in slot.panic_kind.labels.items() if k not in pk.labels})
                pk.conflicts |= slot.panic_kind.conflicts
                slot.panic_kind = pk
            for attr in ("panic_ep", "euph_ep", "cshort_ep"):
                snap = ss.get(attr)
                if snap and int(snap.get("seq", 0)) >= getattr(slot, attr).seq:
                    setattr(slot, attr, EpisodeTracker.from_snapshot(snap))
        except (KeyError, TypeError, ValueError) as exc:
            notes.append(f"{root} tracker restore FAILED ({exc.__class__.__name__})")

    # --- paper book (cash + open positions with their stops) ----------------------------------------------------
    saved_at = _parse_ts(saved.get("saved_wall_ts"))
    book = saved.get("broker")
    if book and saved_at is not None and datetime.now(UTC) - saved_at <= MAX_POSITION_AGE:
        try:
            n = eng.broker.restore_state(book)
            notes.append(f"paper book restored: {n} open position(s), cash {eng.broker.cash:,.2f}")
        except (KeyError, TypeError, ValueError) as exc:
            notes.append(f"paper book restore FAILED ({exc.__class__.__name__}); keeping warm-up book")
    elif book:
        notes.append("saved paper book is older than 30 days: not restored")

    if saved.get("status") == "killed":
        eng.status = "killed"
        notes.append("status 'killed' restored (kill switch survives restart)")
    return notes
