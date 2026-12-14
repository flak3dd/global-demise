"""⑥ Challenger (P2/P3) — shadow books evaluated ENTIRELY OFFLINE on real stitched bars.

Two evaluation modes, both on archived point-in-time data:
* ``replay``  — a roll-gap-free fractional vol-targeted book on REAL stitched bars (via
  :func:`stitcher.stitch_bars`), rebalanced hourly with turnover + roll costs, using the engine's
  own pure sizing primitives (``m_fear``, ``REGIME_MULTIPLIER``). Champion = current parameters;
  challenger = one pre-registered parameter mutation; both are measured as excess over the
  ``tbill_cash`` hurdle, paired chronologically per period for Walk-Forward PSR/DSR gating.
* ``outlook`` — re-scores the logged ForecastLog with the mutated probability / range.

At most ``max_experiments`` (≤ 4) hypotheses are ``testing`` at once; the rest stay queued as ``open``.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from macrosentiment.config import DEFAULT_FEAR_FLOOR, DEFAULT_FEAR_KAPPA, STRATEGY_PROFILES
from macrosentiment.core.risk import REGIME_MULTIPLIER
from macrosentiment.core.sizing_c import m_fear

from .analyst import ForecastRow, cvar_tail_comparison, max_drawdown
from .archivist import Archivist, canon, iso
from .conceptualiser import SPECS, HypothesisSpec, latest_status, set_status
from .stitcher import StitchedBar, StitchedDataset, stitch_bars

COST_PER_TURNOVER = 0.0002  # 2 bp of notional per unit of turnover (commission + slippage proxy)
ROLL_COST_PER_UNIT = 0.00015  # 1.5 bp explicit calendar-spread roll cost when holding across a roll seam
TARGET_VOL = 0.10
MAX_W = 2.0
_BAL = STRATEGY_PROFILES["balanced"]
CHAMPION: dict[str, Any] = {
    "fear_kappa": DEFAULT_FEAR_KAPPA,
    "fear_floor": DEFAULT_FEAR_FLOOR,
    "regime_mult": {r.value: m for r, m in REGIME_MULTIPLIER.items()},
    "deadband": 0.0,
    "rebalance_band": _BAL.rebalance_band,
    "size_mult": _BAL.size_mult,
    "entry_threshold": _BAL.entry_threshold,
}


@dataclass
class LabData:
    bars: list[Mapping[str, Any]] = field(default_factory=list)
    forecasts: list[ForecastRow] = field(default_factory=list)
    stitched: StitchedDataset | None = None

    def stitched_dataset(self) -> StitchedDataset:
        if self.stitched is not None:
            return self.stitched
        return stitch_bars(self.bars)


@dataclass
class EvalResult:
    hyp_id: str
    mode: str
    n_periods: int
    n_decisions: int
    trading_days: int
    diffs: list[float]
    challenger_excess: list[float]
    champion_excess: list[float]
    summary: dict[str, Any]
    keys: list[str] = field(default_factory=list)
    stitch_stats: dict[str, Any] = field(default_factory=dict)


def _params(mutation: Mapping[str, Any]) -> dict[str, Any]:
    p: dict[str, Any] = {
        "fear_kappa": CHAMPION["fear_kappa"],
        "fear_floor": CHAMPION["fear_floor"],
        "regime_mult": dict(CHAMPION["regime_mult"]),
        "deadband": CHAMPION["deadband"],
        "rebalance_band": CHAMPION["rebalance_band"],
        "size_mult": CHAMPION["size_mult"],
        "entry_threshold": CHAMPION["entry_threshold"],
    }
    if "fear_kappa" in mutation:
        p["fear_kappa"] = float(mutation["fear_kappa"])
    if "fear_floor" in mutation:
        p["fear_floor"] = max(0.20, min(0.75, float(mutation["fear_floor"])))
    if "regime_mult" in mutation:
        p["regime_mult"].update({k: float(v) for k, v in mutation["regime_mult"].items()})
    if "deadband" in mutation:
        p["deadband"] = float(mutation["deadband"])
    if "rebalance_band" in mutation:
        p["rebalance_band"] = max(0.0, min(0.5, float(mutation["rebalance_band"])))
    if "size_mult" in mutation:
        p["size_mult"] = max(0.25, min(3.0, float(mutation["size_mult"])))
    if "entry_threshold" in mutation:
        p["entry_threshold"] = max(0.0, min(0.5, float(mutation["entry_threshold"])))
    return p


def hourly_panel(bars: Sequence[Mapping[str, Any]]) -> dict[str, list[StitchedBar]]:
    """Roll-stitched hourly rebalance panel (delegates to :func:`stitcher.stitch_bars`)."""
    return stitch_bars(bars).hourly_panel


def _weight(b: StitchedBar, p: Mapping[str, Any], w_prev: float = 0.0) -> float:
    d = b.direction
    if d is None or not math.isfinite(d) or abs(d) < p["deadband"]:
        return 0.0
    reg = str(b.regime or "calm")
    m_reg = p["regime_mult"].get(reg, 1.0)
    mf = m_fear(
        float(b.f_tilde or 0.0),
        kappa=float(p.get("fear_kappa", DEFAULT_FEAR_KAPPA)),
        floor=float(p.get("fear_floor", DEFAULT_FEAR_FLOOR)),
    )
    iv = b.iv30_pct
    vol = iv / 100.0 if iv and iv > 1 else 0.30
    raw_w = max(-MAX_W, min(MAX_W, d * m_reg * mf * (TARGET_VOL * p["size_mult"]) / vol))
    # Entry threshold blocks opening/increasing when |D| < entry_threshold; reductions always allowed
    eth = float(p.get("entry_threshold", 0.0))
    if eth > 0.0 and abs(d) < eth:
        if w_prev == 0.0 or (raw_w != 0.0 and (raw_w > 0) != (w_prev > 0)):
            raw_w = 0.0
        elif abs(raw_w) > abs(w_prev):
            raw_w = w_prev
    # No-trade rebalance band around current weight (never suppresses full exits or flips)
    band = float(p.get("rebalance_band", 0.0))
    if (
        band > 0.0
        and w_prev != 0.0
        and raw_w != 0.0
        and (raw_w > 0) == (w_prev > 0)
        and abs(raw_w - w_prev) <= band * max(abs(raw_w), abs(w_prev))
    ):
        return w_prev
    return raw_w


def replay_book(
    bars: Sequence[Mapping[str, Any]] | StitchedDataset,
    params: Mapping[str, Any],
) -> tuple[dict[str, float], int, float, dict[str, Any]]:
    """Per-period (hour-key) roll-gap-free excess return, #decisions, total turnover, and stitch stats."""
    ds = bars if isinstance(bars, StitchedDataset) else stitch_bars(bars)
    panel = ds.hourly_panel
    per: dict[str, float] = {}
    decisions = 0
    turnover = 0.0
    n_roots = max(1, len(panel))
    for seq in panel.values():
        w_prev = 0.0
        for a, b in zip(seq[:-1], seq[1:], strict=True):
            if b.held_ret is None or not math.isfinite(b.held_ret):
                continue
            w = _weight(a, params, w_prev)
            dw = abs(w - w_prev)
            if dw > 1e-6:
                decisions += 1
                turnover += dw
            # Held-contract return is strictly roll-gap-free; charge explicit roll cost if held across a seam
            roll_cost = ROLL_COST_PER_UNIT * abs(w) if b.rolled and abs(w) > 1e-6 else 0.0
            r = w * b.held_ret - COST_PER_TURNOVER * dw - roll_cost
            w_prev = w
            key = b.event_ts[:13]
            per[key] = per.get(key, 0.0) + r / n_roots
    return per, decisions, turnover / n_roots, ds.stats.as_dict()


def eval_replay(spec: HypothesisSpec, data: LabData) -> EvalResult:
    ds = data.stitched_dataset()
    champ, n_dec_c, turn_c, st_stats = replay_book(ds, CHAMPION)
    chall, n_dec, turn_ch, _ = replay_book(ds, _params(spec.mutation))
    keys = sorted(set(champ) & set(chall))
    c_ex = [chall[k] for k in keys]
    k_ex = [champ[k] for k in keys]
    diffs = [a - b for a, b in zip(c_ex, k_ex, strict=True)]
    days = len({k[:10] for k in keys})
    eq_c = [1.0]
    eq_k = [1.0]
    for rc, rk in zip(c_ex, k_ex, strict=True):
        eq_c.append(eq_c[-1] * max(1e-9, 1.0 + rc))
        eq_k.append(eq_k[-1] * max(1e-9, 1.0 + rk))
    ch_mdd = max_drawdown(eq_c)
    cp_mdd = max_drawdown(eq_k)
    turn_ratio = (turn_ch / turn_c) if turn_c > 1e-12 else (1.0 if turn_ch <= 1e-12 else 99.0)
    tail_cmp = cvar_tail_comparison(c_ex, k_ex, alpha=0.05)
    summary = {
        "challenger_excess_total": sum(c_ex),
        "champion_excess_total": sum(k_ex),
        "paired_mean": sum(diffs) / len(diffs) if diffs else 0.0,
        "challenger_max_dd": ch_mdd,
        "champion_max_dd": cp_mdd,
        "marginal_dd": ch_mdd - cp_mdd,
        "challenger_cvar_95": tail_cmp["challenger_cvar"],
        "champion_cvar_95": tail_cmp["champion_cvar"],
        "cvar_reduction_pct": tail_cmp["cvar_reduction_pct"],
        "cvar_tail_ok": tail_cmp["tail_risk_ok"],
        "champion_decisions": n_dec_c,
        "challenger_turnover": turn_ch,
        "champion_turnover": turn_c,
        "turnover_ratio": turn_ratio,
        "cost_per_turnover": COST_PER_TURNOVER,
        "roll_cost_per_unit": ROLL_COST_PER_UNIT,
        "rolls_stitched": st_stats["n_rolls_stitched"],
        "unadjusted_seams_repaired": st_stats["n_unadjusted_seams_repaired"],
    }
    return EvalResult(
        spec.hyp_id, "replay", len(keys), n_dec, days, diffs, c_ex, k_ex, summary, keys=keys, stitch_stats=st_stats
    )


def _nll(ret: float, mu: float, sd: float) -> float:
    sd = max(sd, 1e-9)
    return 0.5 * math.log(2 * math.pi * sd * sd) + (ret - mu) ** 2 / (2 * sd * sd)


def eval_outlook(spec: HypothesisSpec, data: LabData) -> EvalResult:
    rows = sorted([r for r in data.forecasts if r.ret != 0 and r.sd > 0], key=lambda r: r.created_ts)
    m = spec.mutation
    diffs, ch_score, cp_score, keys = [], [], [], []
    for r in rows:
        o = 1.0 if r.ret > 0 else 0.0
        if "p_up_shrink" in m:
            p2 = 0.5 + float(m["p_up_shrink"]) * (r.p_up - 0.5)
            base, chal = (r.p_up - o) ** 2, (p2 - o) ** 2
        else:
            mult = float(m.get("sd_mult", 1.0))
            base, chal = _nll(r.ret, r.mu, r.sd), _nll(r.ret, r.mu, r.sd * mult)
        diffs.append(base - chal)  # > 0 ⇔ challenger better (lower loss)
        ch_score.append(-chal)
        cp_score.append(-base)
        keys.append(r.created_ts)
    days = len({r.created_ts[:10] for r in rows})
    summary = {
        "champion_loss": -sum(cp_score) / max(1, len(rows)),
        "challenger_loss": -sum(ch_score) / max(1, len(rows)),
    }
    if "p_up_shrink" in m and rows:
        summary["challenger_bss_vs_coin"] = 1.0 - summary["challenger_loss"] / 0.25
        summary["champion_bss_vs_coin"] = 1.0 - summary["champion_loss"] / 0.25
    return EvalResult(spec.hyp_id, "outlook", len(rows), len(rows), days, diffs, ch_score, cp_score, summary, keys=keys)


def evaluate(spec: HypothesisSpec, data: LabData) -> EvalResult:
    return eval_outlook(spec, data) if spec.target == "outlook" else eval_replay(spec, data)


def testing_ids(arch: Archivist) -> list[str]:
    return [h for h, r in latest_status(arch).items() if r["status"] == "testing"]


def open_experiments(
    arch: Archivist, max_experiments: int = 4, specs: Mapping[str, HypothesisSpec] = SPECS
) -> list[str]:
    """Promote queued ``open`` hypotheses to ``testing`` until the concurrency cap (≤ 4) is reached."""
    cap = max(1, min(4, int(max_experiments)))
    active = testing_ids(arch)
    opened = []
    for hyp_id, r in latest_status(arch).items():
        if len(active) >= cap:
            break
        if r["status"] != "open" or hyp_id not in specs:
            continue
        spec = specs[hyp_id]
        set_status(arch, spec, "testing")
        mode = "replay"  # Sentinel evaluates challengers on archived stitched bars before canary deployment
        arch.append(
            "experiments",
            {
                "exp_id": f"exp-{hyp_id}",
                "hyp_id": hyp_id,
                "opened_ts": iso(None),
                "closed_ts": None,
                "mode": mode,
                "challenger_name": f"chall-{hyp_id}",
                "paired_champion_window": None,
                "status": "running",
                "result_json": "{}",
                "correction_method": "BH-FDR+WF-PSR+DSR",
            },
        )
        active.append(hyp_id)
        opened.append(hyp_id)
    assert len(testing_ids(arch)) <= cap
    return opened


def record_result(arch: Archivist, res: EvalResult, status: str, closed: bool) -> None:
    window = None
    if res.n_periods:
        window = f"n={res.n_periods};days={res.trading_days}"
    arch.append(
        "experiments",
        {
            "exp_id": f"exp-{res.hyp_id}",
            "hyp_id": res.hyp_id,
            "opened_ts": iso(None),
            "closed_ts": iso(None) if closed else None,
            "mode": "replay",
            "challenger_name": f"chall-{res.hyp_id}",
            "paired_champion_window": window,
            "status": status,
            "result_json": canon(
                {
                    "mode": res.mode,
                    "n_periods": res.n_periods,
                    "n_decisions": res.n_decisions,
                    "trading_days": res.trading_days,
                    "stitch_stats": res.stitch_stats,
                    **res.summary,
                }
            ),
            "correction_method": "BH-FDR+WF-PSR+DSR",
        },
    )
