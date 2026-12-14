"""Execution adapter for declarative StrategyManifests across isolated shadow sleeves and 5y backtests.

Bridges :mod:`macrosentiment.core.strategy_spec` into the runtime without altering live core behavior:

* :class:`CausalWorldRiskTracker` tracks per-root geopolitical escalation windows, de-escalation relief
  clears, and trailing 30-day CFR pressure baselines strictly point-in-time (``available_ts <= ts``).
* :class:`DeclarativeShadowRuntime` attaches to an isolated :class:`ManagedShadowSleeve` so a compiled
  manifest runs its custom direction weights, fear sizing, asymmetric World Risk cuts, and declarative
  tactical rules (with stop/target/horizon accounting) on live bars at $0 capital risk.
* :class:`ManifestRuleHypothesis` adapts a compiled manifest's ``tactical_rules`` into a standard
  :class:`Hypothesis` for full-engine causal backtests in :mod:`macrosentiment.backtest.runner`.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from macrosentiment.core.commodity import SPECS
from macrosentiment.core.edge_cost import estimate_tactical_edge_cost
from macrosentiment.core.features import CommodityBar, CommodityFeatures
from macrosentiment.core.regime import Regime
from macrosentiment.core.risk import REGIME_MULTIPLIER, position_size
from macrosentiment.core.signals import (
    Action,
    Candidate,
    EpisodeLocks,
    Hypothesis,
    SignalContext,
)
from macrosentiment.core.sizing_c import (
    apply_timing,
    grain_gap_sigma,
    m_fear,
    target_contracts_detailed,
)
from macrosentiment.core.strategy_spec import (
    CompiledStrategy,
    WorldRiskContext,
)
from macrosentiment.data.sentiment_live import ScoredNewsItem

# Minimum tactical regime multiplier for short-horizon shock-catalyst rules so whole-lot tiers
# are not rounded down to 0 during PANIC (still strictly capped by stop_atr, gap_cap, and reserve).
# Research-only catalyst manifests floor the tactical regime multiplier here (never above PANIC's own 0.35 x ~1.4):
# a production manifest keeps its declared regime_mult (0.70 used to silently DOUBLE PANIC exposure).
SHOCK_CATALYST_MIN_REGIME_MULT = 0.50


@dataclass
class _GeoEscalationState:
    ts: datetime
    side: int
    tier1: bool
    explicit_match: bool
    exposure: float
    score: float


class CausalWorldRiskTracker:
    """Strictly causal per-root World Risk tracker fed by PIT news arrivals and CFR pressure."""

    def __init__(self, pressure_window_days: int = 30) -> None:
        self._pressure_window = timedelta(days=max(1, int(pressure_window_days)))
        self._esc: dict[str, _GeoEscalationState] = {}
        self._pressure_hist: dict[str, deque[tuple[datetime, float]]] = {}
        self._latest_pressure: dict[str, tuple[datetime, float]] = {}

    def ingest_news(self, item: ScoredNewsItem) -> list[str]:
        """Process one causal ``ScoredNewsItem``; returns roots whose active adverse shock was cleared by relief."""
        if item.channel != "GEOPOLITICAL" or item.is_rumor or item.is_retraction:
            return []

        cleared: list[str] = []
        rel_set = set(item.relevant)
        for root in item.commodities:
            fp = float(item.fear_pressure.get(root, 0.0))
            side = int(item.price_direction.get(root, 0))
            if fp < 0.0:
                # Verified non-negated de-escalation / ceasefire relief clears active adverse window.
                if root in self._esc:
                    del self._esc[root]
                cleared.append(root)
                continue
            if fp <= 0.0 or side == 0:
                continue

            explicit = root in rel_set
            # Infer exposure weight in [0, 1] from fear_pressure (escalation base = 0.80).
            exposure = max(0.0, min(1.0, fp / 0.80))
            score = fp * float(item.urgency) * (1.25 if item.tier1 else 1.0) * (1.15 if explicit else 0.75)
            prev = self._esc.get(root)
            if prev is not None and item.available_ts < prev.ts:
                continue  # never rewind causal state
            if prev is None or (item.available_ts - prev.ts) > timedelta(hours=12) or score >= prev.score:
                self._esc[root] = _GeoEscalationState(
                    ts=item.available_ts,
                    side=side,
                    tier1=bool(item.tier1),
                    explicit_match=explicit,
                    exposure=round(exposure, 4),
                    score=score,
                )
        return cleared

    def record_pressure(self, root: str, ts: datetime, pressure: float) -> float:
        """Record causal CFR conflict pressure in [0, 1]; returns excess above trailing baseline."""
        p = max(0.0, min(1.0, float(pressure)))
        hist = self._pressure_hist.setdefault(root, deque(maxlen=400))
        cutoff = ts - self._pressure_window
        while hist and hist[0][0] < cutoff:
            hist.popleft()
        baseline = (sum(v for _, v in hist) / len(hist)) if hist else p
        delta = max(0.0, p - baseline)
        if not hist or ts >= hist[-1][0]:
            hist.append((ts, p))
            self._latest_pressure[root] = (ts, p)
        return round(delta, 4)

    def pressure_delta(self, root: str, ts: datetime) -> tuple[float, float]:
        """Return ``(current_pressure, excess_over_30d_baseline)`` as of ``ts``."""
        latest = self._latest_pressure.get(root)
        if latest is None or latest[0] > ts:
            return 0.0, 0.0
        cur_p = latest[1]
        hist = self._pressure_hist.get(root)
        if not hist:
            return cur_p, 0.0
        cutoff = ts - self._pressure_window
        vals = [v for t, v in hist if cutoff <= t < ts]
        if not vals:
            return cur_p, 0.0
        base = sum(vals) / len(vals)
        return cur_p, round(max(0.0, cur_p - base), 4)

    def context_for(
        self,
        root: str,
        ts: datetime,
        *,
        window_days: int = 5,
        require_explicit: bool = False,
    ) -> WorldRiskContext:
        """Build a strictly causal :class:`WorldRiskContext` for ``root`` at ``ts``."""
        cur_p, p_delta = self.pressure_delta(root, ts)
        st = self._esc.get(root)
        if st is None or st.ts > ts:
            return WorldRiskContext(pressure=cur_p, pressure_delta=p_delta)
        age_d = (ts - st.ts).total_seconds() / 86_400.0
        active = age_d <= float(window_days) and (not require_explicit or st.explicit_match)
        if not active:
            return WorldRiskContext(pressure=cur_p, pressure_delta=p_delta, age_days=round(age_d, 3))
        return WorldRiskContext(
            active=True,
            side=st.side,
            tier1=st.tier1,
            explicit_match=st.explicit_match,
            exposure=st.exposure,
            pressure=cur_p,
            pressure_delta=p_delta,
            age_days=round(age_d, 3),
        )


@dataclass
class ShadowTacticalPosition:
    """Isolated paper tactical position owned by a declarative shadow sleeve."""

    key: str
    rule_id: str
    root: str
    contract: str
    qty: float  # signed contracts
    entry_price: float
    mark_price: float
    stop_price: float
    target_price: float
    opened_at: datetime
    expires_at: datetime
    cluster_id: str | None = None
    point_value: float = 1.0

    @property
    def unrealized_pnl(self) -> float:
        return (self.mark_price - self.entry_price) * self.qty * self.point_value

    def view(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "root": self.root,
            "contract": self.contract,
            "qty": round(self.qty, 4),
            "entry_price": round(self.entry_price, 4),
            "mark_price": round(self.mark_price, 4),
            "stop_price": round(self.stop_price, 4),
            "target_price": round(self.target_price, 4),
            "unrealized_pnl": round(self.unrealized_pnl, 2),
            "expires_at": self.expires_at.isoformat(),
        }


@dataclass
class DeclarativeShadowRuntime:
    """Stateful execution runtime attached to a manifest-backed ``ManagedShadowSleeve``."""

    compiled: CompiledStrategy
    locks: EpisodeLocks = field(default_factory=EpisodeLocks)
    rule_cooldowns: dict[tuple[str, str], datetime] = field(default_factory=dict)
    open_tactical: dict[str, ShadowTacticalPosition] = field(default_factory=dict)
    tactical_trades: int = 0
    tactical_realized_pnl: float = 0.0
    tactical_fees: float = 0.0

    def unrealized_tactical_pnl(self) -> float:
        return sum(p.unrealized_pnl for p in self.open_tactical.values())

    def compute_direction_target(
        self,
        *,
        features: CommodityFeatures,
        regime: Regime,
        equity: float,
        price: float,
        atr: float,
        point_value: float,
        n_eff: float,
        margin_per_contract: float,
        m_cb: float,
        m_corr: float,
        m_event: float,
        fear_rising: bool,
        entry_ok: bool,
        cur_qty: float,
        base_sigma_target: float,
        base_book_risk_frac: float,
        risk_scale: float,
        lot_step: float | None,
        world_risk: WorldRiskContext | None = None,
    ) -> float:
        """Compute signed target contracts for this manifest's direction book."""
        from macrosentiment.broker.futures_paper import gate_increase

        manifest = self.compiled.manifest
        sprof = self.compiled.to_strategy_profile()
        spec = SPECS[features.root]

        d_val, adv_mult, filter_ok = self.compiled.evaluate_direction(
            features,
            regime=regime.value,
            direction_position=cur_qty,
            world_risk=world_risk,
        )
        fs = manifest.fear_sizing
        mf = m_fear(features.f_tilde, kappa=fs.fear_kappa, floor=fs.fear_floor)
        m_reg = fs.regime_mult.get(regime.value, REGIME_MULTIPLIER[regime])
        gap_sig = grain_gap_sigma(spec, atr)

        # Asymmetric adverse-shock risk shaping: scale down size ONLY when shock opposes sign(D_c).
        # Whole-lot-safe mode avoids force-liquidating a 1-lot winner to 0 on Tier-2 chatter; instead
        # it blocks new adverse entries/adds and requires a Tier-1 shock to cut an existing whole lot.
        adverse_active = adv_mult < 0.999
        whole_lot_protect = (
            lot_step is None
            and adverse_active
            and manifest.world_risk.whole_lot_safe_adverse
            and not (world_risk is not None and world_risk.tier1)
        )
        eff_adv_scale = 1.0 if whole_lot_protect else adv_mult

        raw_whole, _, _ = target_contracts_detailed(
            equity=max(equity, 1.0),
            direction=d_val,
            sigma_target_ann=base_sigma_target * sprof.size_mult * risk_scale * eff_adv_scale,
            sigma_fc_ann=max(features.vol_fc_ann, 0.05),
            price=price,
            point_value=point_value,
            n_eff=n_eff,
            stop_atr=atr,
            k_stop=sprof.dir_k_stop,
            daily_atr=atr,
            risk_frac=base_book_risk_frac * sprof.risk_mult * risk_scale * eff_adv_scale,
            margin_per_contract=margin_per_contract,
            margin_available=max(0.0, sprof.max_margin_frac - sprof.tactical_reserve_frac) * max(equity, 1.0),
            m_fear_c=mf,
            m_regime=m_reg,
            m_cb=m_cb,
            m_corr=m_corr,
            m_event=m_event,
            max_gap_loss_frac=sprof.max_gap_loss_frac,
            gap_sigma=gap_sig,
            min_lot_frac=sprof.min_lot_frac,
            hold_qty=cur_qty if lot_step else int(cur_qty),
            hold_frac=sprof.hold_frac,
            lot_step=lot_step,
        )

        # In whole-lot-safe adverse mode, block new adverse entries/adds while preserving an existing lot.
        allow_increase = entry_ok and filter_ok and abs(d_val) >= sprof.entry_threshold and not whole_lot_protect
        if lot_step:
            gated = gate_increase(cur_qty, raw_whole, allow_increase)
            return float(
                apply_timing(cur_qty, gated, fear_rising, band=sprof.rebalance_band, min_change=lot_step)
            )
        cur_i = int(cur_qty)
        gated_i = int(gate_increase(float(cur_i), float(raw_whole), allow_increase))
        return float(apply_timing(cur_i, gated_i, fear_rising, band=sprof.rebalance_band))

    def mark_and_exit_tactical(
        self,
        *,
        bar: CommodityBar,
        regime: Regime,
        retracted_clusters: set[str],
        prefer_micro: bool,
        margin_model: str,
        book_cash_setter: Any,
    ) -> float:
        """Mark open shadow tactical positions on ``bar``, trigger stops/targets/horizons, return net realized PnL."""
        from macrosentiment.broker.futures_paper import SLIPPAGE_TICKS, cfd_spread_bps, fee_per_contract

        spec = SPECS[bar.root]
        net_realized = 0.0
        to_close: list[tuple[str, float, str]] = []

        for key, pos in self.open_tactical.items():
            if pos.root != bar.root:
                continue
            px_close = bar.f2 if pos.contract == bar.second_contract else bar.close
            px_open = bar.open + (bar.f2 - bar.close) if pos.contract == bar.second_contract else bar.open
            px_hi = bar.high + (bar.f2 - bar.close) if pos.contract == bar.second_contract else bar.high
            px_lo = bar.low + (bar.f2 - bar.close) if pos.contract == bar.second_contract else bar.low
            pos.mark_price = px_close

            if bar.limit_locked:
                continue
            if pos.cluster_id and pos.cluster_id in retracted_clusters:
                to_close.append((key, px_close, "retraction"))
            elif pos.qty > 0 and px_lo <= pos.stop_price:
                to_close.append((key, min(px_open, pos.stop_price), "stop"))
            elif pos.qty < 0 and px_hi >= pos.stop_price:
                to_close.append((key, max(px_open, pos.stop_price), "stop"))
            elif (pos.qty > 0 and px_hi >= pos.target_price) or (pos.qty < 0 and px_lo <= pos.target_price):
                to_close.append((key, pos.target_price, "target"))
            elif bar.ts >= pos.expires_at:
                to_close.append((key, px_close, "horizon"))

        for key, exit_ref, reason in to_close:
            pos = self.open_tactical.pop(key)
            abs_q = abs(pos.qty)
            slip_pts = SLIPPAGE_TICKS.get(regime, 1.0) * spec.tick
            if margin_model == "cfd":
                spread_half = exit_ref * (cfd_spread_bps(spec, regime) / 20_000.0)
                fee = 0.0
            else:
                spread_half = 0.0
                fee = abs_q * fee_per_contract(spec, prefer_micro)
            # Closing long sells below ref; closing short buys above ref
            exit_px = exit_ref - (slip_pts + spread_half) if pos.qty > 0 else exit_ref + (slip_pts + spread_half)
            gross = (exit_px - pos.entry_price) * pos.qty * pos.point_value
            net = gross - fee
            self.tactical_realized_pnl += net
            self.tactical_fees += fee
            self.tactical_trades += 1
            net_realized += net
            book_cash_setter(net)
            if reason == "stop":
                self.locks.start_cooldown(f"RULE:{pos.rule_id}", pos.root, bar.ts)

        return net_realized

    def evaluate_tactical(
        self,
        *,
        ctx: SignalContext,
        equity: float,
        world_risk: WorldRiskContext | None,
        prefer_micro: bool,
        margin_model: str,
        lot_step: float | None,
        m_cb: float,
        m_event: float,
        risk_scale: float,
        edge_cost_gate_enabled: bool,
        book_cash_setter: Any,
        apply_overlay_trim_fn: Any,
    ) -> list[str]:
        """Evaluate declarative tactical/overlay rules inside the isolated shadow sleeve."""
        from macrosentiment.broker.futures_paper import (
            SLIPPAGE_TICKS,
            cfd_spread_bps,
            fee_per_contract,
            stressed_margin,
        )

        cands = self.compiled.evaluate_tactical_rules(ctx, world_risk=world_risk)
        if not cands:
            return []

        spec = SPECS[ctx.root]
        pv = spec.exec_point_value(prefer_micro)
        sprof = self.compiled.to_strategy_profile()
        rule_map = {r.spec.id: r.spec for r in self.compiled.tactical_rules}
        opened: list[str] = []

        for cand in cands:
            rule_id = cand.hypothesis.split(":", 1)[1] if ":" in cand.hypothesis else cand.hypothesis
            rspec = rule_map.get(rule_id)
            ok, _ = self.locks.can_enter(cand.hypothesis, cand.lock_key, ctx.bar.ts)
            if not ok:
                continue
            cd_until = self.rule_cooldowns.get((rule_id, ctx.root))
            if cd_until is not None and ctx.bar.ts < cd_until:
                continue

            if cand.action is Action.REDUCE:
                apply_overlay_trim_fn(ctx.root, cand.contract, ctx.bar.close, ctx.regime, cand.reduce_fraction)
                self.locks.consume(cand.hypothesis, cand.lock_key)
                if rspec and rspec.cooldown_days > 0:
                    self.rule_cooldowns[(rule_id, ctx.root)] = ctx.bar.ts + timedelta(days=rspec.cooldown_days)
                opened.append(f"REDUCE:{rule_id}")
                continue

            pos_key = f"{ctx.root}:{rule_id}"
            if pos_key in self.open_tactical:
                continue

            ref_px = ctx.bar.f2 if cand.contract == ctx.features.second_contract else ctx.bar.close
            if ref_px <= 0.0:
                continue
            atr_d = ctx.features.atr_1d or max(ref_px * 0.018, spec.tick * 10)
            mpc = stressed_margin(spec, ctx.regime, prefer_micro, price=ref_px, margin_model=margin_model)
            tac_budget = max(0.0, sprof.tactical_reserve_frac * max(equity, 1.0))
            used_tac_margin = sum(
                abs(p.qty)
                * stressed_margin(
                    SPECS[p.root], ctx.regime, prefer_micro, price=p.mark_price, margin_model=margin_model
                )
                for p in self.open_tactical.values()
            )
            tac_free = max(0.0, tac_budget - used_tac_margin)
            max_by_margin = (
                tac_free / mpc if (lot_step and mpc > 0) else (math.floor(tac_free / mpc) if mpc > 0 else 0)
            )
            base_mreg = self.compiled.manifest.fear_sizing.regime_mult.get(
                ctx.regime.value, REGIME_MULTIPLIER[ctx.regime]
            )
            eff_mreg = (
                max(base_mreg, SHOCK_CATALYST_MIN_REGIME_MULT) if self.compiled.manifest.research_only else base_mreg
            )

            units = position_size(
                equity=max(equity, 1.0),
                risk_frac=cand.risk_frac * sprof.risk_mult * risk_scale,
                stop_atr=cand.stop_atr,
                k_stop=cand.k_stop,
                point_value=pv,
                daily_atr=atr_d,
                m_regime=eff_mreg,
                m_cb=m_cb,
                m_event=m_event,
                max_gap_loss_frac=sprof.max_gap_loss_frac,
                gap_sigma=grain_gap_sigma(spec, atr_d),
                max_units=max_by_margin,
                lot_step=lot_step,
            )
            if units <= 0:
                continue

            signed_u = units if cand.action is Action.LONG else -units
            ec = estimate_tactical_edge_cost(
                spec=spec,
                regime=ctx.regime,
                price=ref_px,
                qty=signed_u,
                stop_atr=cand.stop_atr,
                k_stop=cand.k_stop,
                target_r=cand.target_r,
                prefer_micro=prefer_micro,
                lot_step=lot_step,
                gate_enabled=edge_cost_gate_enabled,
                margin_model=margin_model,
                horizon_days=max(1.0, cand.horizon.total_seconds() / 86_400.0),
            )
            if ec.suppressed:
                continue

            slip_pts = SLIPPAGE_TICKS.get(ctx.regime, 1.0) * spec.tick
            if margin_model == "cfd":
                spread_half = ref_px * (cfd_spread_bps(spec, ctx.regime) / 20_000.0)
                entry_fee = 0.0
            else:
                spread_half = 0.0
                entry_fee = abs(signed_u) * fee_per_contract(spec, prefer_micro)
            entry_px = ref_px + (slip_pts + spread_half) if signed_u > 0 else ref_px - (slip_pts + spread_half)
            s_dist = cand.k_stop * cand.stop_atr
            stop_px = max(spec.tick, entry_px - s_dist) if signed_u > 0 else entry_px + s_dist
            target_px = (
                entry_px + cand.target_r * s_dist
                if signed_u > 0
                else max(spec.tick, entry_px - cand.target_r * s_dist)
            )
            cid = cand.lock_key.split(":cluster:")[1] if ":cluster:" in cand.lock_key else None

            self.open_tactical[pos_key] = ShadowTacticalPosition(
                key=pos_key,
                rule_id=rule_id,
                root=ctx.root,
                contract=cand.contract,
                qty=signed_u,
                entry_price=entry_px,
                mark_price=ref_px,
                stop_price=stop_px,
                target_price=target_px,
                opened_at=ctx.bar.ts,
                expires_at=ctx.bar.ts + cand.horizon,
                cluster_id=cid,
                point_value=pv,
            )
            self.tactical_fees += entry_fee
            book_cash_setter(-entry_fee)
            self.locks.consume(cand.hypothesis, cand.lock_key)
            if rspec and rspec.cooldown_days > 0:
                self.rule_cooldowns[(rule_id, ctx.root)] = ctx.bar.ts + timedelta(days=rspec.cooldown_days)
            opened.append(f"{cand.action.value}:{rule_id}")

        return opened

    def view(self) -> dict[str, Any]:
        return {
            "strategy_id": self.compiled.manifest.id,
            "strategy_hash": self.compiled.strategy_hash,
            "world_risk_mode": self.compiled.manifest.world_risk.mode,
            "adverse_cut_mult": self.compiled.manifest.world_risk.adverse_cut_mult,
            "tactical_trades": self.tactical_trades,
            "tactical_realized_pnl": round(self.tactical_realized_pnl, 2),
            "tactical_unrealized_pnl": round(self.unrealized_tactical_pnl(), 2),
            "tactical_fees": round(self.tactical_fees, 2),
            "open_tactical": [p.view() for p in self.open_tactical.values()],
        }


class ManifestRuleHypothesis(Hypothesis):
    """Engine-compatible ``Hypothesis`` adapter executing a manifest's declarative ``tactical_rules``."""

    def __init__(
        self,
        compiled: CompiledStrategy,
        world_risk_tracker: CausalWorldRiskTracker | None = None,
    ) -> None:
        super().__init__(
            id="MANIFEST_RULES",
            name=f"Declarative Rules ({compiled.manifest.id})",
            action=Action.LONG,
            track="Track 1 — Declarative Manifest Sleeve",
            description=f"Compiled tactical/overlay rules from manifest {compiled.manifest.id}.",
            enabled=bool(compiled.tactical_rules),
            implemented=True,
            research_only=False,
        )
        self.compiled = compiled
        self.world_risk_tracker = world_risk_tracker
        self._rule_cooldowns: dict[tuple[str, str], datetime] = {}
        self._rule_map = {r.spec.id: r.spec for r in compiled.tactical_rules}

    def record_rule_fill(self, hypothesis: str, root: str, ts: datetime) -> None:
        """Start per-rule cooldown only when a declarative rule candidate actually fills."""
        rule_id = hypothesis.split(":", 1)[1] if ":" in hypothesis else hypothesis
        rspec = self._rule_map.get(rule_id)
        if rspec and rspec.cooldown_days > 0:
            self._rule_cooldowns[(rule_id, root)] = ts + timedelta(days=rspec.cooldown_days)

    def evaluate(self, ctx: SignalContext) -> Candidate | None:
        if not self.compiled.tactical_rules:
            return None
        wr = (
            self.world_risk_tracker.context_for(
                ctx.root,
                ctx.bar.ts,
                window_days=self.compiled.manifest.world_risk.adverse_window_days,
                require_explicit=self.compiled.manifest.world_risk.require_explicit_match_for_shock,
            )
            if self.world_risk_tracker is not None
            else None
        )
        cands = self.compiled.evaluate_tactical_rules(ctx, world_risk=wr)
        for cand in cands:
            rule_id = cand.hypothesis.split(":", 1)[1] if ":" in cand.hypothesis else cand.hypothesis
            cd_until = self._rule_cooldowns.get((rule_id, ctx.root))
            if cd_until is not None and ctx.bar.ts < cd_until:
                continue
            return cand
        return None
