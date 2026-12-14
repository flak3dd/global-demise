"""Sentinel supervisor: ``python -m macrosentiment.sentinel [run|once|status|gate|rollback]``.

Crash-only: all state lives in data/sentinel.sqlite3, so a restart resumes where it left off (cold-wake
reconciliation backfills ledger marks from the engine's read-only ledger). Its own PID file; refuses to
start twice. Every stage is wrapped: an error is logged and backed off, never raised into anything else.

Read-only stages (Observer, Referencer, Lenses) only ever GET + mode=ro SQLite.
Closed-loop canary deployments and auto-rollbacks flow exclusively through :class:`Applier`.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import SENTINEL_VERSION
from .applier import Applier
from .archivist import Archivist, iso
from .challenger import open_experiments
from .conceptualiser import conceptualise
from .config import SentinelSettings
from .lenses import lab_data, run_analysis
from .observer import Observer
from .readonly import ro_connect
from .referencer import Referencer
from .reviewer import review

log = logging.getLogger("sentinel")


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def acquire_pid(path: Path) -> None:
    if path.exists():
        try:
            old = int(path.read_text().strip() or 0)
        except ValueError:
            old = 0
        if old and old != os.getpid() and _pid_alive(old):
            raise SystemExit(f"sentinel already running (pid {old})")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(os.getpid()))


class Supervisor:
    def __init__(self, settings: SentinelSettings) -> None:
        self.s = settings
        self.arch = Archivist(settings.db_path, allow_mutations=settings.canary_enabled)
        self.obs = Observer(settings, self.arch)
        self.ref = Referencer(settings, self.arch)
        self.applier = Applier(settings, self.arch)
        self.next_due: dict[str, float] = {
            "observe": 0.0,
            "reference": 0.0,
            "analyse": 0.0,
            "lab": 0.0,
            "canary": 0.0,
        }
        self.fail: dict[str, int] = {}
        self.stop = False
        self.last: dict[str, Any] = {}

    def _stage(self, name: str, period: float, fn: Callable[[], Any]) -> None:
        now = time.monotonic()
        if now < self.next_due[name]:
            return
        try:
            t0 = time.monotonic()
            out = fn()
            self.fail[name] = 0
            self.next_due[name] = now + period
            self.last[name] = out
            log.info("%s ok in %.1fs: %s", name, time.monotonic() - t0, _brief(out))
        except Exception as exc:  # noqa: BLE001 - crash-only: log, back off, carry on
            n = self.fail.get(name, 0) + 1
            self.fail[name] = n
            back = min(self.s.max_backoff_s, 30.0 * 2 ** min(n, 10))
            self.next_due[name] = now + back
            log.exception("%s failed (%s); backing off %.0fs", name, type(exc).__name__, back)

    def observe(self) -> dict[str, Any]:
        r = self.obs.observe()
        roots = []
        if r.engine_up:
            st = json.loads(self.arch.query("SELECT state_json FROM telemetry ORDER BY id DESC LIMIT 1")[0][0])
            roots = sorted((st.get("commodities") or {}).keys())
            r.bars_added = self.obs.archive_bars(roots)
        if r.interrupts and "engine_down" not in r.interrupts:
            self.next_due["analyse"] = 0.0  # interrupt bus: analyse now
            self.next_due["canary"] = 0.0  # evaluate canary auto-rollback triggers immediately on interrupt
        return {
            "engine_up": r.engine_up,
            "telemetry_id": r.telemetry_id,
            "bars_added": r.bars_added,
            "marks_added": r.marks_added,
            "interrupts": r.interrupts,
        }

    def reference(self) -> dict[str, Any]:
        n_int = self.ref.internal_refs()
        n_etf = self.ref.etf_refs()
        div = self.ref.divergence()
        if div:
            self.next_due["analyse"] = 0.0
        return {"internal": n_int, "etf": n_etf, "divergent": div}

    def analyse(self) -> dict[str, Any]:
        rep = run_analysis(self.s, self.arch)
        cal = rep["calibration"].get("all", {})
        return {
            "brier": cal.get("brier"),
            "n": cal.get("n"),
            "cusum_alarms": [k for k, v in rep["cusum"].items() if v["alarm"]],
            "ledgers": {k: v.get("excess_vs_tbill") for k, v in rep["ledgers"].items()},
        }

    def lab(self) -> dict[str, Any]:
        new = conceptualise(self.arch)
        opened = open_experiments(self.arch, self.s.max_experiments)
        trials = 0
        r = self.arch.query("SELECT state_json FROM telemetry WHERE engine_up=1 ORDER BY id DESC LIMIT 1")
        if r:
            trials = int((json.loads(r[0][0]).get("engine") or {}).get("trials_count") or 0)
        data = lab_data(self.s, self.arch)
        decisions = review(
            self.arch,
            data,
            engine_trials=trials,
            min_days_replay=self.s.min_days_replay,
            min_decisions_replay=self.s.min_decisions_replay,
        )
        proposals = self.applier.propose_from_decisions(decisions)
        if proposals:
            self.next_due["canary"] = 0.0
        return {
            "registered": new,
            "opened": opened,
            "decisions": {d["hyp_id"]: d["outcome"] for d in decisions},
            "proposals": [p["proposal_id"] for p in proposals],
        }

    def canary(self) -> dict[str, Any]:
        return self.applier.tick()

    def tick(self) -> None:
        self._stage("observe", self.s.observe_s, self.observe)
        self._stage("reference", self.s.reference_s, self.reference)
        self._stage("analyse", self.s.analyse_s, self.analyse)
        self._stage("lab", self.s.lab_s, self.lab)
        self._stage("canary", self.s.canary_s, self.canary)

    def run(self, once: bool = False) -> None:
        self.arch.audit(
            "supervisor",
            "start",
            {"version": SENTINEL_VERSION, "pid": os.getpid(), "once": once, "canary_enabled": self.s.canary_enabled},
        )
        while not self.stop:
            self.tick()
            if once:
                break
            wake = min(self.next_due.values())
            # sleep in short slices so SIGTERM is honoured promptly; never longer than the 300 s supervisor beat
            end = time.monotonic() + max(1.0, min(self.s.observe_s, wake - time.monotonic()))
            while not self.stop and time.monotonic() < end:
                time.sleep(min(2.0, end - time.monotonic()) if end > time.monotonic() else 0)
        self.arch.audit("supervisor", "stop", {"pid": os.getpid()})
        self.arch.close()


def _brief(out: Any) -> str:
    s = json.dumps(out, default=str)
    return s if len(s) < 400 else s[:400] + "…"


def status(settings: SentinelSettings) -> dict[str, Any]:
    """Read-only summary of Sentinel's own store (never opens it for writing)."""
    pid = None
    if settings.pid_path.exists():
        try:
            pid = int(settings.pid_path.read_text().strip())
        except ValueError:
            pid = None
    out: dict[str, Any] = {
        "version": SENTINEL_VERSION,
        "pid": pid,
        "running": bool(pid and _pid_alive(pid)),
        "db": str(settings.db_path),
        "canary_enabled": settings.canary_enabled,
    }
    if not settings.db_path.exists():
        return out
    con = ro_connect(settings.db_path, settings.db_busy_ms)
    try:
        q = lambda sql: con.execute(sql).fetchall()  # noqa: E731
        existing_tables = {r[0] for r in q("SELECT name FROM sqlite_master WHERE type='table'")}
        all_tables = (
            "telemetry",
            "feed_health",
            "equity_marks",
            "market_bars",
            "external_refs",
            "effectiveness_snapshots",
            "drift_checks",
            "trials_registry",
            "hypotheses",
            "experiments",
            "decisions",
            "proposals",
            "canary_runs",
            "mutations",
            "interrupts",
        )
        out["counts"] = {t: (q(f"SELECT COUNT(*) FROM {t}")[0][0] if t in existing_tables else 0) for t in all_tables}
        last = q(
            "SELECT available_ts, engine_up, breaker_state, feed_mode, market_time FROM telemetry "
            "ORDER BY id DESC LIMIT 1"
        )
        out["last_observation"] = dict(last[0]) if last else None
        b = q("SELECT MAX(batch) FROM effectiveness_snapshots")[0][0]
        out["last_analysis"] = b
        rows = q(
            "SELECT h.hyp_id, h.status FROM hypotheses h JOIN (SELECT hyp_id, MAX(version) v FROM hypotheses "
            "GROUP BY hyp_id) m ON h.hyp_id=m.hyp_id AND h.version=m.v"
        )
        out["hypotheses"] = {r[0]: r[1] for r in rows}
        if "proposals" in existing_tables:
            prows = q(
                "SELECT p.proposal_id, p.hyp_id, p.status, p.veto_deadline_ts FROM proposals p "
                "JOIN (SELECT proposal_id, MAX(id) i FROM proposals GROUP BY proposal_id) m ON p.id=m.i"
            )
            out["proposals"] = [dict(r) for r in prows]
        else:
            out["proposals"] = []
        if "canary_runs" in existing_tables:
            crows = q(
                "SELECT c.canary_id, c.proposal_id, c.hyp_id, c.sleeve_id, c.state, c.rollback_reason, c.available_ts "
                "FROM canary_runs c JOIN (SELECT canary_id, MAX(id) i FROM canary_runs GROUP BY canary_id) m "
                "ON c.id=m.i ORDER BY c.id DESC"
            )
            out["canary_runs"] = [dict(r) for r in crows[:10]]
            out["active_canary"] = next((dict(r) for r in crows if r["state"] == "active"), None)
        else:
            out["canary_runs"] = []
            out["active_canary"] = None
        out["recent_interrupts"] = [
            dict(r) for r in q("SELECT available_ts, kind, source FROM interrupts ORDER BY id DESC LIMIT 5")
        ]
    finally:
        con.close()
    return out


def run_gate_check(settings: SentinelSettings, *, min_days: int | None = None, dry_run: bool = True) -> dict[str, Any]:
    """Run Walk-Forward PSR/DSR gates on real archived stitched bars and return the full report."""
    from .challenger import evaluate
    from .conceptualiser import TEMPLATES, default_canary_risk_budget, default_rollback_triggers
    from .lenses import load_forecasts
    from .reviewer import MIN_DECISIONS_REPLAY, primary
    from .stitcher import stitch_bars

    if dry_run:
        # Dry-run opens Sentinel DB read-only and evaluates every template on real stitched bars without writing
        con = ro_connect(settings.db_path, settings.db_busy_ms)
        try:
            bars = [
                dict(r)
                for r in con.execute(
                    "SELECT root, event_ts, contract, close, panama_close, f_tilde, g_tilde, f_vel, "
                    "direction, iv30_pct, regime, structural_stress FROM market_bars ORDER BY root, event_ts"
                ).fetchall()
            ]
            trials = int(
                con.execute("SELECT COUNT(*) FROM trials_registry WHERE category != 'quantile_remap'").fetchone()[0]
                or 0
            )
            tel = con.execute("SELECT state_json FROM telemetry WHERE engine_up=1 ORDER BY id DESC LIMIT 1").fetchone()
            eng_trials = int((json.loads(tel[0]).get("engine") or {}).get("trials_count") or 0) if tel else 0
        finally:
            con.close()
        ds = stitch_bars(bars)
        from .analyst import deflated_sharpe, walk_forward_psr_dsr
        from .challenger import LabData

        data = LabData(bars=bars, forecasts=load_forecasts(settings), stitched=ds)
        m_trials = trials + eng_trials
        eff_min_days = settings.min_days_replay if min_days is None else min_days
        results = []
        for spec in TEMPLATES:
            res = evaluate(spec, data)
            ok_p, p_rep = primary(spec, res)
            rb = default_canary_risk_budget(spec)
            wf = walk_forward_psr_dsr(
                res.challenger_excess,
                res.champion_excess,
                keys=res.keys,
                n_trials=m_trials,
                max_marginal_dd=None if spec.target == "outlook" else float(rb["max_marginal_dd"]),
                use_diffs_for_dsr=(spec.target == "outlook"),
            )
            series = res.challenger_excess if spec.target == "replay" else res.diffs
            d = deflated_sharpe(series, m_trials)
            is_mature = (
                res.n_periods >= 30
                if spec.target == "outlook"
                else (res.trading_days >= eff_min_days and res.n_decisions >= MIN_DECISIONS_REPLAY)
            )
            results.append(
                {
                    "hyp_id": spec.hyp_id,
                    "target": spec.target,
                    "mutation": spec.mutation,
                    "mature": is_mature,
                    "n_periods": res.n_periods,
                    "trading_days": res.trading_days,
                    "n_decisions": res.n_decisions,
                    "primary": {"pass": ok_p, **p_rep},
                    "walk_forward": wf.as_dict(),
                    "dsr": d,
                    "risk_budget": rb,
                    "rollback_triggers": default_rollback_triggers(spec),
                    "summary": res.summary,
                }
            )
        return {"dry_run": True, "trials_M": m_trials, "stitch_stats": ds.stats.as_dict(), "hypotheses": results}

    sup = Supervisor(settings)
    try:
        lab_res = sup.lab()
        can_res = sup.canary()
        return {"dry_run": False, "lab": lab_res, "canary": can_res}
    finally:
        sup.arch.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m macrosentiment.sentinel")
    ap.add_argument("cmd", nargs="?", default="run", choices=("run", "once", "status", "gate", "rollback"))
    ap.add_argument("--reason", default="operator_rollback", help="Reason for manual canary rollback")
    ap.add_argument("--apply", action="store_true", help="With `gate`: commit decisions/proposals and run canary tick")
    ap.add_argument("--min-days", type=int, default=None, help="Override min replay days for `gate` inspection")
    args = ap.parse_args(argv)
    settings = SentinelSettings.from_env()
    if args.cmd == "status":
        print(json.dumps(status(settings), indent=2, default=str))
        return 0
    if args.cmd == "gate":
        rep = run_gate_check(settings, min_days=args.min_days, dry_run=not args.apply)
        print(json.dumps(rep, indent=2, default=str))
        return 0
    if args.cmd == "rollback":
        arch = Archivist(settings.db_path, allow_mutations=True)
        try:
            res = Applier(settings, arch).rollback_active(reason=args.reason)
            print(json.dumps(res, indent=2, default=str))
            return 0 if res.get("rolled_back") else 1
        finally:
            arch.close()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stdout)
    acquire_pid(settings.pid_path)
    sup = Supervisor(settings)

    def _term(signum: int, _frame: Any) -> None:
        log.info("signal %s: stopping", signum)
        sup.stop = True

    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)
    log.info(
        "sentinel %s starting pid=%s db=%s engine=%s canary_enabled=%s",
        SENTINEL_VERSION,
        os.getpid(),
        settings.db_path,
        settings.engine_url,
        settings.canary_enabled,
    )
    try:
        sup.run(once=args.cmd == "once")
    finally:
        try:
            if settings.pid_path.exists() and settings.pid_path.read_text().strip() == str(os.getpid()):
                settings.pid_path.unlink()
        except OSError:
            pass
    log.info("sentinel stopped at %s", iso(None))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
