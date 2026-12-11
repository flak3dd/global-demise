"""I/O wrapper around the pure Analyst: loads archived / read-only inputs, runs the four P1 lenses and
appends dated results to ``effectiveness_snapshots`` and ``drift_checks``. Also builds the Lab's data."""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from typing import Any

from macrosentiment.alerts import AlertDispatcher

from . import analyst as A
from .archivist import Archivist, canon, content_hash, iso
from .challenger import LabData
from .config import SentinelSettings
from .readonly import ro_query

log = logging.getLogger("sentinel.lenses")

CORE_LEDGERS = ("full_v32", "no_fear_twin", "no_trim_twin", "passive_roll", "fractional_shadow", "tbill_cash")
# Optional shadows (added after initial schema): older engine runs do not carry them, so alignment uses
# CORE_LEDGERS and each optional book is scored only when present at every aligned mark.
PROFILE_LEDGERS = ("profile_active", "profile_patient")
REALISTIC_LEDGERS = ("cfd_realistic", "whole_contract_realistic")
LEDGERS = (*CORE_LEDGERS, *PROFILE_LEDGERS, *REALISTIC_LEDGERS)


def load_forecasts(settings: SentinelSettings) -> list[A.ForecastRow]:
    """Scored ForecastLog rows from world_intel.sqlite3, read-only."""
    try:
        rows = ro_query(
            settings.world_db,
            "SELECT root, horizon, p_up, mu, sd, ret, created_ts FROM outlook_forecasts "
            "WHERE scored=1 AND ret IS NOT NULL AND sd > 0 ORDER BY created_ts, id",
            busy_ms=settings.db_busy_ms,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("forecast log unreadable: %s", type(exc).__name__)
        return []
    out = []
    for r in rows:
        try:
            out.append(
                A.ForecastRow(str(r[0]), str(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5]), str(r[6]))
            )
        except (TypeError, ValueError):
            continue
    return out


def load_bars(arch: Archivist) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in arch.query(
            "SELECT root, event_ts, contract, close, panama_close, f_tilde, g_tilde, f_vel, "
            "direction, iv30_pct, regime, structural_stress FROM market_bars "
            "ORDER BY root, event_ts"
        )
    ]


def lab_data(settings: SentinelSettings, arch: Archivist) -> LabData:
    return LabData(bars=load_bars(arch), forecasts=load_forecasts(settings))


def ledger_curves(arch: Archivist) -> tuple[int | None, list[str], dict[str, list[float]]]:
    """Aligned per-book equity curves from the engine's own ledger marks (latest engine run)."""
    run = arch.scalar("SELECT MAX(run_id) FROM equity_marks WHERE source='engine_db'")
    if run is None:
        return None, [], {}
    rows = arch.query(
        "SELECT event_ts, book, equity FROM equity_marks WHERE source='engine_db' AND run_id=? ORDER BY event_ts",
        (run,),
    )
    by_ts: dict[str, dict[str, float]] = {}
    for r in rows:
        by_ts.setdefault(r["event_ts"], {})[r["book"]] = r["equity"]
    ts = [t for t in sorted(by_ts) if all(b in by_ts[t] for b in CORE_LEDGERS)]
    return int(run), ts, {b: [by_ts[t][b] for t in ts] for b in (*LEDGERS, "live") if all(b in by_ts[t] for t in ts)}


def _latest_state(arch: Archivist) -> dict[str, Any]:
    r = arch.query("SELECT state_json FROM telemetry WHERE engine_up=1 ORDER BY id DESC LIMIT 1")
    return json.loads(r[0]["state_json"]) if r else {}


def run_analysis(
    settings: SentinelSettings,
    arch: Archivist,
    forecasts: Sequence[A.ForecastRow] | None = None,
    alerts: AlertDispatcher | None = None,
) -> dict[str, Any]:
    batch = iso(None)
    fc = list(forecasts) if forecasts is not None else load_forecasts(settings)
    eff_rows: list[dict[str, Any]] = []
    drift_rows: list[dict[str, Any]] = []
    report: dict[str, Any] = {"batch": batch, "calibration": {}, "cusum": {}, "ledgers": {}, "attribution": {}}

    # Lens 1 — Brier calibration of the ForecastLog
    fc_hash = content_hash([(r.root, r.horizon, r.created_ts, r.p_up, r.ret) for r in fc])
    for hz in sorted({r.horizon for r in fc}) + ["all"]:
        sub = [r for r in fc if hz == "all" or r.horizon == hz]
        cal = A.calibration_report(sub)
        report["calibration"][hz] = cal
        if cal.get("n"):
            eff_rows.append(
                {
                    "ts": batch,
                    "batch": batch,
                    "lens": "calibration",
                    "book": f"outlook:{hz}",
                    "window_start": min(r.created_ts for r in sub),
                    "window_end": max(r.created_ts for r in sub),
                    "brier": cal["brier"],
                    "hit_rate": cal["dir_hit"],
                    "n_obs": cal["n"],
                    "extra_json": canon(cal),
                    "inputs_hash": fc_hash,
                }
            )

    # Lens 2 — CUSUM drift: standardized forecast error and full_v32 − tbill returns
    for hz in sorted({r.horizon for r in fc}):
        z = A.standardized_errors([r for r in fc if r.horizon == hz])
        if len(z) >= 5:
            c = A.cusum(z)  # in-control N(0,1) if the range model is calibrated
            report["cusum"][f"outlook_z_{hz}"] = c.__dict__
            drift_rows.append(
                {
                    "batch": batch,
                    "series": f"outlook_z_{hz}",
                    "n": c.n,
                    "k": c.k,
                    "h": c.h,
                    "s_pos": c.s_pos,
                    "s_neg": c.s_neg,
                    "alarm": int(c.alarm),
                    "alarm_index": c.alarm_index,
                    "mean": c.mean,
                    "sd": c.sd,
                    "inputs_hash": fc_hash,
                }
            )

    run, ts, curves = ledger_curves(arch)
    led_hash = content_hash({"run": run, "ts": ts, "curves": curves})
    tb = curves.get("tbill_cash")
    if tb and len(ts) >= 2:
        for book in (*LEDGERS, "live"):
            if book not in curves:
                continue
            e = A.effectiveness(book, curves[book], tb)
            report["ledgers"][book] = e.as_dict()
            eff_rows.append(
                {
                    "ts": batch,
                    "batch": batch,
                    "lens": "ledger",
                    "book": book,
                    "window_start": ts[0],
                    "window_end": ts[-1],
                    "sharpe": e.sharpe,
                    "sortino": e.sortino,
                    "calmar": e.calmar,
                    "max_dd": e.max_dd,
                    "hit_rate": e.hit_rate,
                    "n_obs": e.n_obs,
                    "total_return": e.total_return,
                    "excess_vs_tbill": e.excess_vs_tbill,
                    "beats_tbill": None if e.beats_tbill is None else int(e.beats_tbill),
                    "extra_json": canon({"engine_run_id": run, "sharpe_excess": e.sharpe_excess}),
                    "inputs_hash": led_hash,
                }
            )
        diff = [
            a - b for a, b in zip(A.returns_from_equity(curves["full_v32"]), A.returns_from_equity(tb), strict=True)
        ]
        if len(diff) >= 3:
            sd = A._sd(diff)
            c = A.cusum(diff, mean=0.0, sd=sd if sd > 0 else 1.0)
            report["cusum"]["full_v32_minus_tbill"] = c.__dict__
            drift_rows.append(
                {
                    "batch": batch,
                    "series": "full_v32_minus_tbill",
                    "n": c.n,
                    "k": c.k,
                    "h": c.h,
                    "s_pos": c.s_pos,
                    "s_neg": c.s_neg,
                    "alarm": int(c.alarm),
                    "alarm_index": c.alarm_index,
                    "mean": c.mean,
                    "sd": c.sd,
                    "inputs_hash": led_hash,
                }
            )

    # Lens 4 — attribution: regime (bars), conflict channel (outlook calls), feed health
    bars = load_bars(arch)
    st = _latest_state(arch)
    reg = A.regime_attribution(bars)
    conf = A.conflict_attribution((st.get("world_channel") or {}).get("roots") or {}, fc)
    feeds = A.feed_attribution(
        [
            (r["source"], r["status"])
            for r in arch.query("SELECT source, status FROM feed_health WHERE available_ts >= ?", (iso(None)[:10],))
        ]
    )
    report["attribution"] = {"regime": reg, "conflict": conf, "feed": feeds}
    att_hash = content_hash(report["attribution"])
    for name, payload in report["attribution"].items():
        n = int(sum(v.get("n", 0) for v in payload.values()))
        eff_rows.append(
            {
                "ts": batch,
                "batch": batch,
                "lens": f"attribution:{name}",
                "book": "live",
                "n_obs": n,
                "extra_json": canon(payload),
                "inputs_hash": att_hash,
            }
        )

    prev_alarm = {
        r["series"]: r["alarm"]
        for r in arch.query(
            "SELECT d.series, d.alarm FROM drift_checks d JOIN (SELECT series, MAX(id) i FROM drift_checks "
            "GROUP BY series) m ON d.id = m.i"
        )
    }
    arch.append_many("effectiveness_snapshots", eff_rows)
    arch.append_many("drift_checks", drift_rows)
    for name, c in report["cusum"].items():
        if c["alarm"] and not prev_alarm.get(name):  # raise once on the transition into alarm
            peak_s = max(float(c["s_pos"]), float(c["s_neg"]))
            arch.append(
                "interrupts", {"kind": "cusum_alarm", "severity": "medium", "source": name, "value": peak_s}
            )
            if alerts is not None:
                alerts.dispatch(
                    kind="cusum_alarm",
                    severity="warn",
                    title=f"CUSUM Drift Alarm · {name}",
                    message=(
                        f"Two-sided CUSUM breached threshold h={c['h']} on {name} "
                        f"(S+={c['s_pos']:.2f}, S-={c['s_neg']:.2f}, n={c['n']})."
                    ),
                    dedup_key=f"cusum_alarm:{name}:{batch[:13]}",
                    data={"series": name, **c},
                )
    return report
