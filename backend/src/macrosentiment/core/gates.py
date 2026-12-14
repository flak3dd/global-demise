"""Canonical entry-gate names used by the utilisation / gate-block diagnostics.

Gate names used to be string literals at each call site, so a typo would silently create a new gate in the
logs. Every gate recorded by ``Engine._record_gate_block`` now has to be an :class:`EntryGate` member (or a
string that normalises to one); anything else raises ``ValueError``.
"""

from __future__ import annotations

from enum import StrEnum


class EntryGate(StrEnum):
    # Sizing caps (the binding constraint reported by ``target_contracts_detailed`` / ``_compute_root_target``)
    LOT_ROUNDING = "lot_rounding"
    LOT_STEP = "lot_step"
    STOP_CAP = "stop_cap"
    GAP_CAP = "gap_cap"
    MARGIN_CAP = "margin_cap"
    MARGIN_EXHAUSTED = "margin_exhausted"
    GROSS_NOTIONAL_CAP = "gross_notional_cap"
    CFD_MCO_BUFFER_CAP = "cfd_mco_buffer_cap"
    SECTOR_OR_NAME_CAP = "sector_or_name_cap"
    PILOT_STAGE_CAP = "pilot_stage_cap"
    WATCH_ONLY = "watch_only"
    NON_POSITIVE_PRICE = "non_positive_price"
    INVALID_INPUTS = "invalid_inputs"
    HOLD_BAND = "hold_band"
    MIN_ONE_LOT_RULE = "min_one_lot_rule"
    # Entry filters / timing
    ENTRY_THRESHOLD = "entry_threshold"
    GEO_ADVERSE_ENTRY_GATE = "geo_adverse_entry_gate"
    MANIFEST_CUSTOM_FILTER = "manifest_custom_filter"
    FEAR_RISING_TIMING_GATE = "fear_rising_timing_gate"
    # Pre-trade gates
    BREAKER = "breaker"
    BREAKER_HALTED = "breaker_halted"
    STALE_DATA = "stale_data"
    ROLL_WINDOW = "roll_window"
    EVENT_BLACKOUT = "event_blackout"
    SENTIMENT_GATE = "sentiment_gate"
    EDGE_BELOW_COST = "edge_below_cost"
    MARKET_SANITY = "market_sanity"
    MIN_TRADE_NOTIONAL = "min_trade_notional"


ENTRY_GATE_NAMES: frozenset[str] = frozenset(g.value for g in EntryGate)

_PREFIX_MAP: tuple[tuple[str, EntryGate], ...] = (
    ("lot_rounding", EntryGate.LOT_ROUNDING),
    ("lot_step", EntryGate.LOT_STEP),
    ("entry_threshold", EntryGate.ENTRY_THRESHOLD),
    ("pilot_", EntryGate.PILOT_STAGE_CAP),
    ("gross_notional_", EntryGate.GROSS_NOTIONAL_CAP),
)


def normalize_binding_gate(binding: str) -> EntryGate:
    """Map a raw ``binding_cap`` string (e.g. ``"lot_rounding (vol_target)"``) to its canonical gate.

    Raises ``ValueError`` for an unknown name so a typo cannot silently create a new gate in the logs.
    """
    for prefix, gate in _PREFIX_MAP:
        if binding.startswith(prefix):
            return gate
    return EntryGate(binding)
