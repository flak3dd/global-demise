"""Pre-trade sentiment gate: every enabled sentiment input must be present and fresh before NEW risk.

The gate never changes direction or size — it only answers "may this commodity open/add risk right now?".
Exits, stops, trims, rolls and margin reductions are never gated (callers only consult it for increases).

Freshness convention: an ``*_asof`` of ``None`` means "as of the bar itself" (synthetic feed / tests), so the
synthetic feed is always fresh and the balanced profile reproduces the pre-gate engine bit-for-bit.
Live-only sources (news wires, CFR conflict channel) have no history, so during warm-up replay they report
``n/a`` and do not block.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal

from macrosentiment.core.commodity import SPECS
from macrosentiment.core.features import CommodityBar, CommodityFeatures

SignalStatus = Literal["ok", "stale", "missing", "n/a", "degraded"]

# Roots whose fear channel has a real implied-vol source (OVX / GVZ / VIX / ETF option surfaces).
# Others run the documented RV stand-in, so IV / surface inputs are not applicable there.
IV_ROOTS: frozenset[str] = frozenset({"CL", "GC", "SI", "NG", "ES"})


@dataclass(frozen=True)
class SignalSpec:
    key: str
    short: str  # compact tag for fill reasons (must never contain the substring "stop")
    label: str
    used_for: str
    limit: timedelta | None  # staleness limit (None ⇒ presence/finite check only)
    required: bool  # blocks new entries when stale / missing
    live_only: bool = False


SIGNALS: tuple[SignalSpec, ...] = (
    SignalSpec("fear_iv30", "iv", "Fear slow: IV30 level (OVX/GVZ/ETF IV)", "F slow → F̃ → size (M_fear), regime, "
               "fear-rising timing gate, H1 panic entries", timedelta(hours=6), True),
    SignalSpec("fear_iv_surface", "srf", "Fear slow: IV term ratio + RR25 skew (ETF option surface)",
               "F slow → F̃ (same paths as IV30)", timedelta(hours=6), True),
    SignalSpec("fear_fast", "ff", "Fear fast: ΔIV, RV burst, impulse, news shock", "F → F̃, f_vel (fear-rising), "
               "H1 0m shock", None, True),
    SignalSpec("fear_composite", "ft", "Fear composite F̃ (incl. conflict ΔF)", "M_fear size, regime, M_corr, "
               "fear-rising gate", None, True),
    SignalSpec("greed_cot", "cot", "Greed: CFTC COT managed-money net %OI", "G → euphoria/crowded-short, "
               "H2a/H2a-S/H4a trims", timedelta(days=17), True),
    SignalSpec("greed_composite", "gt", "Greed composite G̃ (COT rank, curve, option flow, OI, stretch)",
               "euphoria regime, trims", None, True),
    SignalSpec("news_wires", "nw", "News wires (RSS) → news impulse + narrative clusters", "F fast news shock, "
               "H3 cluster entries, event-shock regime, credit-stress block", timedelta(minutes=15), True, True),
    SignalSpec("conflict_channel", "cf", "CFR conflict channel ΔF", "adds ≤0.15 to F (size/timing only; "
               "never direction — G1/H3 guard)", timedelta(days=7), True, True),
    SignalSpec("regime", "rg", "Regime state (CALM/ANXIOUS/PANIC/EUPHORIA)", "M_regime size, entry hypotheses",
               None, True),
    SignalSpec("macro_vix_dxy", "mx", "Macro overlay: VIX / DXY 20d", "structural-stress flag only", None, False),
    SignalSpec("inventory_z", "inv", "EIA/USDA inventory z", "structural-stress flag only", None, False),
)  # fmt: skip
SPEC_BY_KEY: dict[str, SignalSpec] = {s.key: s for s in SIGNALS}


@dataclass
class SignalCheck:
    key: str
    status: SignalStatus
    value: float | str | None
    age_min: float | None
    limit_min: float | None
    required: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "value": self.value,
            "age_min": self.age_min,
            "limit_min": self.limit_min,
            "required": self.required,
        }


@dataclass
class GateReport:
    ts: datetime | None
    checks: dict[str, SignalCheck] = field(default_factory=dict)

    @property
    def blocking(self) -> list[str]:
        return [k for k, c in self.checks.items() if c.required and c.status in ("stale", "missing")]

    @property
    def ok(self) -> bool:
        return not self.blocking

    def summary(self) -> str:
        """Compact ``key:value`` list for fill reasons / logs, e.g. ``iv:51.3,ff:0.42,...``."""
        parts: list[str] = []
        for s in SIGNALS:
            c = self.checks.get(s.key)
            if c is None or c.status == "n/a":
                continue
            v = c.value
            vs = f"{v:.3g}" if isinstance(v, float) else str(v)
            parts.append(f"{s.short}:{vs}" + ("" if c.status == "ok" else f"({c.status})"))
        return ",".join(parts)

    def as_dict(self) -> dict[str, dict[str, Any]]:
        return {k: c.as_dict() for k, c in self.checks.items()}


def _finite(x: Any) -> bool:
    return isinstance(x, int | float) and math.isfinite(float(x))


def _age(ref: datetime, asof: datetime | None) -> timedelta:
    if asof is None:
        return timedelta(0)
    return max(timedelta(0), ref - asof)


def _mins(td: timedelta | None) -> float | None:
    return None if td is None else round(td.total_seconds() / 60.0, 1)


def evaluate_sentiment(
    root: str,
    bar: CommodityBar,
    feats: CommodityFeatures,
    regime_state: str,
    *,
    live: bool,
    now: datetime | None = None,
    news_ok_at: datetime | None = None,
    news_live_source: bool = False,
    conflict_enabled: bool = False,
    conflict_asof: datetime | None = None,
    conflict_value: float | None = None,
    historical_archive: bool = False,
    conflict_gate_mode: str = "global",
    conflict_last_known_df: float | None = None,
    conflict_material_df: float = 0.05,
) -> GateReport:
    """Check every sentiment input for ``root`` at ``bar``.

    ``live`` — engine is past warm-up (live-only sources are checked); ``news_live_source`` — a real wire feed
    exists (the synthetic feed generates its news inline, so it is always fresh); ``now`` — wall clock for the
    wire freshness check (defaults to ``bar.ts``).
    """
    rep = GateReport(ts=bar.ts)
    ref = bar.ts

    def put(key: str, status: SignalStatus, value: float | str | None, age: timedelta | None) -> None:
        spec = SPEC_BY_KEY[key]
        rep.checks[key] = SignalCheck(key, status, value, _mins(age), _mins(spec.limit), spec.required)

    def fresh(key: str, present: bool, value: float | str | None, asof: datetime | None) -> None:
        spec = SPEC_BY_KEY[key]
        if not present:
            put(key, "missing", value, None)
            return
        age = _age(ref, asof)
        stale = spec.limit is not None and age > spec.limit
        put(key, "stale" if stale else "ok", value, age)

    # 1-2. Fear slow (implied vol) — only where an IV source exists.
    if root in IV_ROOTS:
        if historical_archive and bar.iv30_pct is None and feats.iv30_standin:
            # Historical archive without exchange IV series for this root (e.g. SI/NG): documented RV stand-in
            put("fear_iv30", "n/a", "rv_standin", None)
        else:
            iv_ok = bar.iv30_pct is not None and _finite(bar.iv30_pct) and not feats.iv30_standin
            fresh("fear_iv30", iv_ok, round(float(bar.iv30_pct), 2) if _finite(bar.iv30_pct) else None, bar.iv_asof)
        srf_ok = bar.iv_term_ratio is not None or bar.rr25 is not None
        if historical_archive and not srf_ok:
            # Historical archives lack daily option-chain RR25/term-ratio surfaces; never silently freeze IV roots.
            put("fear_iv_surface", "n/a", "archive", None)
        else:
            val = (
                round(float(bar.rr25), 2)
                if _finite(bar.rr25)
                else (round(float(bar.iv_term_ratio), 3) if _finite(bar.iv_term_ratio) else None)
            )
            fresh("fear_iv_surface", srf_ok, val, bar.options_asof)
    else:
        put("fear_iv30", "n/a", "rv_standin", None)
        put("fear_iv_surface", "n/a", None, None)

    # 3-4. Fear fast / composite.
    put(
        "fear_fast",
        "ok" if _finite(feats.f_fast) else "missing",
        round(feats.f_fast, 3) if _finite(feats.f_fast) else None,
        None,
    )
    put(
        "fear_composite",
        "ok" if _finite(feats.f_tilde) else "missing",
        round(feats.f_tilde, 3) if _finite(feats.f_tilde) else None,
        None,
    )

    # 5-6. Greed.
    spec = SPECS.get(root)
    cot_ok = bar.cot_mm_net_pct_oi is not None and _finite(bar.cot_mm_net_pct_oi)
    if historical_archive and not cot_ok and spec is not None and spec.asset_class != "commodity":
        # Financial futures use CFTC TFF rather than Disaggregated COT; do not freeze archive replay when absent.
        put("greed_cot", "n/a", "archive_tff", None)
    else:
        fresh("greed_cot", cot_ok, round(float(bar.cot_mm_net_pct_oi), 4) if cot_ok else None, bar.cot_asof)
    put(
        "greed_composite",
        "ok" if _finite(feats.g_tilde) else "missing",
        round(feats.g_tilde, 3) if _finite(feats.g_tilde) else None,
        None,
    )

    # 7. News wires (live-only freshness; synthetic feed generates news inline).
    if not live:
        put("news_wires", "n/a", "replay", None)
    elif not news_live_source:
        put("news_wires", "ok", round(bar.news_impulse, 3), timedelta(0))
    elif news_ok_at is None:
        put("news_wires", "missing", round(bar.news_impulse, 3), None)
    else:
        age = _age(now or ref, news_ok_at)
        lim = SPEC_BY_KEY["news_wires"].limit
        put("news_wires", "stale" if lim is not None and age > lim else "ok", round(bar.news_impulse, 3), age)

    # 8. Conflict channel (only when it is allowed to trade; live-only — no CFR history in replay).
    if not conflict_enabled:
        put("conflict_channel", "n/a", "off", None)
    elif not live:
        put("conflict_channel", "n/a", "replay", None)
    else:
        v = round(conflict_value, 3) if conflict_value is not None else None
        fresh("conflict_channel", conflict_asof is not None, v, conflict_asof)
        # Degraded mode (opt-in, MSA_CONFLICT_GATE_MODE=per_root): a stale/missing CFR feed contributes dF = 0
        # (MAX_AGE) everywhere; new risk stays blocked only where the last-known dF was material, so the outage
        # cannot hide a real conflict premium. Elsewhere the check is "degraded" (recorded, non-blocking).
        cc = rep.checks["conflict_channel"]
        if conflict_gate_mode == "per_root" and cc.status in ("stale", "missing"):
            lk = conflict_last_known_df
            if lk is not None and lk < conflict_material_df:
                cc.status = "degraded"
                cc.value = f"df0(last={lk:.3f})"

    # 9. Regime.
    put("regime", "ok" if regime_state else "missing", str(regime_state) if regime_state else None, None)

    # 10-11. Informational (recorded, never block).
    mx = bar.vix if _finite(bar.vix) else None
    put("macro_vix_dxy", "ok" if mx is not None else "missing", round(float(mx), 2) if mx is not None else None, None)
    inv = bar.inventory_z if _finite(bar.inventory_z) else None
    put("inventory_z", "ok" if inv is not None else "n/a", round(float(inv), 2) if inv is not None else None, None)
    return rep
