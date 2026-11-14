"""⑥ Challenger (P2) — shadow books evaluated ENTIRELY OFFLINE (no engine ledger is created or touched).

Two evaluation modes, both on archived point-in-time data:
* ``replay``  — a simplified fractional (no lot-rounding) vol-targeted book on archived engine bars,
  rebalanced hourly with costs, using the engine's own pure sizing primitives (``m_fear``,
  ``REGIME_MULTIPLIER``). Champion = current parameters; challenger = one mutation; both are measured
  as excess over the ``tbill_cash`` hurdle, and paired per period.
* ``outlook`` — re-scores the logged ForecastLog with the mutated probability / range.

At most ``max_experiments`` (≤ 4) hypotheses are ``testing`` at once; the rest stay queued as ``open``.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from statistics import NormalDist
from typing import Any

from macrosentiment.core.risk import REGIME_MULTIPLIER
from macrosentiment.core.sizing_c import m_fear

from .analyst import ForecastRow, max_drawdown
from .archivist import Archivist, canon, iso
from .conceptualiser import SPECS, HypothesisSpec, latest_status, set_status

_N = NormalDist()
COST_PER_TURNOVER = 0.0002  # 2 bp of notional per unit of turnover (commission + slippage proxy)
TARGET_VOL = 0.10
MAX_W = 2.0
CHAMPION = {"fear_kappa": 0.5, "regime_mult": {r.value: m for r, m in REGIME_MULTIPLIER.items()}, "deadband": 0.0}


@dataclass
class LabData:
    bars: list[Mapping[str, Any]] = field(default_factory=list)
    forecasts: list[ForecastRow] = field(default_factory=list)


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


def _params(mutation: Mapping[str, Any]) -> dict[str, Any]:
    p = {
        "fear_kappa": CHAMPION["fear_kappa"],
        "regime_mult": dict(CHAMPION["regime_mult"]),
        "deadband": CHAMPION["deadband"],
    }
    if "fear_kappa" in mutation:
        p["fear_kappa"] = float(mutation["fear_kappa"])
    if "regime_mult" in mutation:
        p["regime_mult"].update({k: float(v) for k, v in mutation["regime_mult"].items()})
    if "deadband" in mutation:
        p["deadband"] = float(mutation["deadband"])
    return p


def hourly_panel(bars: Sequence[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
    """Last bar of every UTC hour per root (rebalance points)."""
    out: dict[str, dict[str, Mapping[str, Any]]] = {}
    for b in bars:
        out.setdefault(str(b["root"]), {})[str(b["event_ts"])[:13]] = b
    return {r: [h[k] for k in sorted(h)] for r, h in out.items()}


def _weight(b: Mapping[str, Any], p: Mapping[str, Any]) -> float:
    d = b.get("direction")
    if d is None or not math.isfinite(d) or abs(d) < p["deadband"]:
        return 0.0
    reg = str(b.get("regime") or "calm")
    m_reg = p["regime_mult"].get(reg, 1.0)
    mf = m_fear(float(b.get("f_tilde") or 0.0), kappa=p["fear_kappa"])
    iv = b.get("iv30_pct")
    vol = iv / 100.0 if iv and iv > 1 else 0.30
    return max(-MAX_W, min(MAX_W, d * m_reg * mf * TARGET_VOL / vol))


def replay_book(bars: Sequence[Mapping[str, Any]], params: Mapping[str, Any]) -> tuple[dict[str, float], int]:
    """Per-period (hour-key) excess return over T-bills, summed across roots (equal risk), plus #decisions."""
    panel = hourly_panel(bars)
    per: dict[str, float] = {}
    decisions = 0
    n_roots = max(1, len(panel))
    for seq in panel.values():
        w_prev = 0.0
        for a, b in zip(seq[:-1], seq[1:], strict=True):
            pa = a.get("panama_close") or a.get("close")
            pb = b.get("panama_close") or b.get("close")
            if not pa or not pb or pa <= 0 or pb <= 0:
                continue
            w = _weight(a, params)
            if abs(w - w_prev) > 1e-6:
                decisions += 1
            r = w * math.log(pb / pa) - COST_PER_TURNOVER * abs(w - w_prev)
            w_prev = w
            key = str(b["event_ts"])[:13]
            per[key] = per.get(key, 0.0) + r / n_roots
    return per, decisions


def eval_replay(spec: HypothesisSpec, data: LabData) -> EvalResult:
    champ, n_dec_c = replay_book(data.bars, CHAMPION)
    chall, n_dec = replay_book(data.bars, _params(spec.mutation))
    keys = sorted(set(champ) & set(chall))
    c_ex = [chall[k] for k in keys]
    k_ex = [champ[k] for k in keys]
    diffs = [a - b for a, b in zip(c_ex, k_ex, strict=True)]
    days = len({k[:10] for k in keys})
    eq_c = [1.0]
    for r in c_ex:
        eq_c.append(eq_c[-1] * math.exp(r))
    summary = {
        "challenger_excess_total": sum(c_ex),
        "champion_excess_total": sum(k_ex),
        "paired_mean": sum(diffs) / len(diffs) if diffs else 0.0,
        "challenger_max_dd": max_drawdown(eq_c),
        "champion_decisions": n_dec_c,
        "cost_per_turnover": COST_PER_TURNOVER,
    }
    return EvalResult(spec.hyp_id, "replay", len(keys), n_dec, days, diffs, c_ex, k_ex, summary)


def _nll(ret: float, mu: float, sd: float) -> float:
    sd = max(sd, 1e-9)
    return 0.5 * math.log(2 * math.pi * sd * sd) + (ret - mu) ** 2 / (2 * sd * sd)


def eval_outlook(spec: HypothesisSpec, data: LabData) -> EvalResult:
    rows = sorted([r for r in data.forecasts if r.ret != 0 and r.sd > 0], key=lambda r: r.created_ts)
    m = spec.mutation
    diffs, ch_score, cp_score = [], [], []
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
    days = len({r.created_ts[:10] for r in rows})
    summary = {
        "champion_loss": -sum(cp_score) / max(1, len(rows)),
        "challenger_loss": -sum(ch_score) / max(1, len(rows)),
    }
    if "p_up_shrink" in m and rows:
        summary["challenger_bss_vs_coin"] = 1.0 - summary["challenger_loss"] / 0.25
        summary["champion_bss_vs_coin"] = 1.0 - summary["champion_loss"] / 0.25
    return EvalResult(spec.hyp_id, "outlook", len(rows), len(rows), days, diffs, ch_score, cp_score, summary)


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
        mode = "replay"  # Sentinel never opens engine ledgers: every challenger is an offline shadow book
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
                "correction_method": "BH-FDR+DSR",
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
                    **res.summary,
                }
            ),
            "correction_method": "BH-FDR+DSR",
        },
    )
