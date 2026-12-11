"""20-session broker-sandbox shadow burn-in protocol (IBKR Paper primary, Rithmic fallback).

Operationalises the Z.ai Cycle-3 burn-in protocol on top of the §14 control plane:

* Acceptance thresholds are frozen and hashed when a burn-in run starts; they cannot change mid-run.
* Each session must pass a pre-market checklist (broker connectivity, real-time (not delayed) data, feed
  freshness, clock skew, audit-chain integrity, no uncertain orders, no security findings) before it may start.
* At session close, evidence (reconciliation, parity, ack latency, kill-switch drill, audit chain, restart
  recovery) is scored against the thresholds. A hard breach halts the session, it does not count toward the
  target, and a written root cause is required before the next session can start.
* Three halts inside one run = burn-in FAIL; the run must be restarted from session 1 with a new run id.
* The final report is a canonical JSON document with a SHA-256 digest (and an HMAC-SHA256 signature when a
  signing key is supplied), appended to the immutable ``audit_log``.

The burn-in is an INFRASTRUCTURE test. It validates the order path and controls; it does not validate alpha.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from macrosentiment.core.commodity import SPECS

STATE_KEY = "burnin_state"

SessionStatus = Literal["PASS", "HARD_BREACH", "EXCUSED"]
RunStatus = Literal["NOT_STARTED", "IN_PROGRESS", "HALTED_PENDING_RCA", "PASSED", "FAILED"]


@dataclass(frozen=True)
class BurnInThresholds:
    """Acceptance thresholds, fixed before session 1 (Z.ai Cycle-3 protocol, Table 4)."""

    target_sessions: int = 20
    min_passed_sessions: int = 18  # 18 passed + up to 2 excused also satisfies the target
    max_excused_sessions: int = 2
    max_halts: int = 3  # halts within one run => FAIL
    max_recon_hard_breaches_per_session: int = 0
    slippage_tolerance_mult: float = 1.5  # broker slippage <= 1.5x modelled (simulated) slippage
    slippage_floor_ticks: float = 1.0  # modelled slippage is never assumed below 1 tick
    consecutive_slippage_exceed_halt: int = 3  # 3 consecutive out-of-tolerance orders => hard breach
    kill_switch_max_ms: float = 2_000.0
    kill_drill_every_n_sessions: int = 5  # roughly weekly
    ack_latency_p95_max_ms: float = 500.0  # soft: logged and trended, not a hard breach
    max_fill_qty_divergence: float = 0.0
    max_clock_skew_ms: float = 2_000.0
    max_feed_age_min: float = 15.0
    require_realtime_data: bool = True  # IBKR paper shows 15-min delayed data without a CME subscription
    sandbox: str = "ibkr_paper"

    def digest(self) -> str:
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class PreMarketCheck:
    broker_connected: bool
    data_realtime: bool  # False if the broker reports delayed (e.g. 15-minute) market data
    feed_age_min: float | None
    clock_skew_ms: float | None
    audit_chain_ok: bool
    uncertain_orders: bool
    security_findings: tuple[str, ...] = ()

    def evaluate(self, th: BurnInThresholds) -> list[str]:
        fails: list[str] = []
        if not self.broker_connected:
            fails.append("broker_not_connected")
        if th.require_realtime_data and not self.data_realtime:
            fails.append("market_data_delayed_or_simulated (CME non-pro real-time subscription required)")
        if self.feed_age_min is None or self.feed_age_min > th.max_feed_age_min:
            fails.append(f"feed_stale(age={self.feed_age_min} min > {th.max_feed_age_min:g})")
        if self.clock_skew_ms is None or abs(self.clock_skew_ms) > th.max_clock_skew_ms:
            fails.append(f"clock_skew({self.clock_skew_ms} ms > {th.max_clock_skew_ms:g})")
        if not self.audit_chain_ok:
            fails.append("audit_chain_broken")
        if self.uncertain_orders:
            fails.append("uncertain_orders_pending_reconciliation")
        if self.security_findings:
            fails.append(f"security_findings({len(self.security_findings)})")
        return fails


@dataclass(frozen=True)
class OrderParitySample:
    root: str
    side: str
    status: str
    intended_price: float
    simulated_price: float
    broker_price: float
    simulated_qty: float
    broker_qty: float
    ack_latency_ms: float | None


@dataclass(frozen=True)
class SessionEvidence:
    session_date: str
    reconciliation_runs: int
    reconciliation_hard_breaches: int
    orders: tuple[OrderParitySample, ...] = ()
    kill_drill_latency_ms: float | None = None  # None = no drill this session
    kill_drill_flat_verified: bool = True
    audit_chain_ok: bool = True
    restart_order_state_losses: int = 0
    excused_reason: str | None = None  # exchange holiday / documented external outage


@dataclass
class SessionVerdict:
    session_date: str
    status: SessionStatus
    counts_toward_target: bool
    hard_breaches: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)


def _bps(price_from: float, price_to: float, side: str) -> float:
    if price_from <= 0.0 or price_to <= 0.0:
        return 0.0
    sgn = 1.0 if side.upper() == "BUY" else -1.0
    return sgn * (price_to - price_from) / price_from * 10_000.0


def slippage_exceeds(o: OrderParitySample, th: BurnInThresholds) -> tuple[bool, float, float]:
    """(exceeds, broker_slip_bps, allowed_bps). Modelled slippage = simulated fill vs intended, floored at N ticks."""
    broker_bps = _bps(o.intended_price, o.broker_price, o.side)
    modelled_bps = abs(_bps(o.intended_price, o.simulated_price, o.side)) if o.simulated_price > 0 else 0.0
    spec = SPECS.get(o.root)
    if spec is not None and o.intended_price > 0:
        modelled_bps = max(modelled_bps, th.slippage_floor_ticks * spec.tick / o.intended_price * 10_000.0)
    allowed = th.slippage_tolerance_mult * modelled_bps
    # Only ADVERSE slippage beyond tolerance counts; price improvement never breaches.
    return broker_bps > allowed + 1e-9, round(broker_bps, 3), round(allowed, 3)


def evaluate_session(
    ev: SessionEvidence,
    th: BurnInThresholds,
    *,
    consecutive_slippage_exceed: int = 0,
    sessions_since_kill_drill: int = 0,
) -> tuple[SessionVerdict, int]:
    """Score one session. Returns (verdict, updated consecutive slippage-exceedance count)."""
    if ev.excused_reason:
        return (
            SessionVerdict(ev.session_date, "EXCUSED", False, warnings=[f"excused: {ev.excused_reason}"]),
            consecutive_slippage_exceed,
        )

    breaches: list[str] = []
    warnings: list[str] = []

    if ev.reconciliation_runs <= 0:
        breaches.append("no_reconciliation_runs_recorded")
    if ev.reconciliation_hard_breaches > th.max_recon_hard_breaches_per_session:
        breaches.append(f"reconciliation_hard_breaches={ev.reconciliation_hard_breaches}")
    if not ev.audit_chain_ok:
        breaches.append("audit_hash_chain_broken")
    if ev.restart_order_state_losses > 0:
        breaches.append(f"restart_order_state_losses={ev.restart_order_state_losses}")

    consec = consecutive_slippage_exceed
    exceed_count = 0
    worst_slip = 0.0
    qty_div = 0
    lats: list[float] = []
    for o in ev.orders:
        if o.status in ("FILLED", "PARTIAL"):
            if abs(o.broker_qty - o.simulated_qty) > th.max_fill_qty_divergence + 1e-9:
                qty_div += 1
            exceeds, slip_bps, _ = slippage_exceeds(o, th)
            worst_slip = max(worst_slip, slip_bps)
            if exceeds:
                exceed_count += 1
                consec += 1
                if consec >= th.consecutive_slippage_exceed_halt:
                    breaches.append(f"slippage_out_of_tolerance_{consec}_consecutive_orders")
                    consec = 0
            else:
                consec = 0
        if o.ack_latency_ms is not None:
            lats.append(o.ack_latency_ms)
    if qty_div > 0:
        breaches.append(f"fill_qty_divergence_orders={qty_div}")
    if exceed_count:
        warnings.append(f"slippage_exceedances={exceed_count} (log + investigate)")

    p95 = sorted(lats)[max(0, math.ceil(0.95 * len(lats)) - 1)] if lats else None
    if p95 is not None and p95 > th.ack_latency_p95_max_ms:
        warnings.append(f"ack_latency_p95={p95:.0f}ms > {th.ack_latency_p95_max_ms:g}ms")

    drill_due = sessions_since_kill_drill + 1 >= th.kill_drill_every_n_sessions
    if ev.kill_drill_latency_ms is not None:
        if ev.kill_drill_latency_ms > th.kill_switch_max_ms:
            breaches.append(f"kill_switch_latency={ev.kill_drill_latency_ms:.0f}ms > {th.kill_switch_max_ms:g}ms")
        if not ev.kill_drill_flat_verified:
            breaches.append("kill_drill_did_not_reach_verified_flat")
    elif drill_due:
        breaches.append(f"kill_drill_overdue (required every {th.kill_drill_every_n_sessions} sessions)")

    status: SessionStatus = "HARD_BREACH" if breaches else "PASS"
    verdict = SessionVerdict(
        session_date=ev.session_date,
        status=status,
        counts_toward_target=status == "PASS",
        hard_breaches=breaches,
        warnings=warnings,
        metrics={
            "reconciliation_runs": ev.reconciliation_runs,
            "orders": len(ev.orders),
            "slippage_exceedances": exceed_count,
            "worst_adverse_slippage_bps": round(worst_slip, 3),
            "fill_qty_divergence_orders": qty_div,
            "ack_latency_p95_ms": p95,
            "kill_drill_latency_ms": ev.kill_drill_latency_ms,
        },
    )
    return verdict, consec


class BurnInLedger:
    """Persistent burn-in run state (SQLite ``state`` table) with every event mirrored to ``audit_log``."""

    def __init__(self, store: Any) -> None:
        self.store = store
        self.state: dict[str, Any] = store.get_state(STATE_KEY) or {"status": "NOT_STARTED"}

    # ---- helpers --------------------------------------------------------------------------
    def _save(self) -> None:
        self.store.put_state(STATE_KEY, self.state)
        self.store.commit()

    def _audit(self, kind: str, payload: dict[str, Any]) -> None:
        self.store.append_audit(ts=datetime.now(UTC).isoformat(), kind=kind, payload=payload)

    @property
    def thresholds(self) -> BurnInThresholds:
        return BurnInThresholds(**self.state["thresholds"])

    @property
    def status(self) -> RunStatus:
        return self.state.get("status", "NOT_STARTED")  # type: ignore[return-value]

    # ---- lifecycle --------------------------------------------------------------------------
    def start(self, *, operator: str, thresholds: BurnInThresholds | None = None, stage_purpose: str = "") -> dict:
        if self.status in ("IN_PROGRESS", "HALTED_PENDING_RCA"):
            raise ValueError(f"burn-in run {self.state.get('run_id')} already active ({self.status})")
        th = thresholds or BurnInThresholds()
        now = datetime.now(UTC).isoformat()
        run_id = hashlib.sha256(f"{now}|{operator}|{th.digest()}".encode()).hexdigest()[:16]
        self.state = {
            "run_id": run_id,
            "status": "IN_PROGRESS",
            "operator": operator,
            "started_at": now,
            "stage_purpose": stage_purpose,
            "thresholds": asdict(th),
            "thresholds_digest": th.digest(),
            "premarket_ok_for": None,
            "sessions": [],
            "halts": [],
            "consecutive_slippage_exceed": 0,
            "sessions_since_kill_drill": 0,
        }
        self._save()
        self._audit(
            "burnin_start",
            {k: self.state[k] for k in ("run_id", "operator", "thresholds", "thresholds_digest")},
        )
        return self.summary()

    def record_premarket(self, session_date: str, check: PreMarketCheck) -> list[str]:
        if self.status != "IN_PROGRESS":
            raise ValueError(f"cannot run pre-market check while burn-in is {self.status}")
        fails = check.evaluate(self.thresholds)
        self.state["premarket_ok_for"] = session_date if not fails else None
        self._save()
        self._audit(
            "burnin_premarket",
            {"run_id": self.state["run_id"], "session_date": session_date, "ok": not fails, "fails": fails,
             "check": asdict(check)},
        )
        return fails

    def close_session(self, ev: SessionEvidence) -> SessionVerdict:
        if self.status != "IN_PROGRESS":
            raise ValueError(f"cannot close a session while burn-in is {self.status}")
        if ev.session_date in {s["session_date"] for s in self.state["sessions"]}:
            raise ValueError(f"session {ev.session_date} already recorded")
        th = self.thresholds
        if not ev.excused_reason and self.state.get("premarket_ok_for") != ev.session_date:
            verdict = SessionVerdict(
                ev.session_date, "HARD_BREACH", False, hard_breaches=["premarket_check_not_passed_for_session"]
            )
        else:
            verdict, consec = evaluate_session(
                ev,
                th,
                consecutive_slippage_exceed=int(self.state["consecutive_slippage_exceed"]),
                sessions_since_kill_drill=int(self.state["sessions_since_kill_drill"]),
            )
            self.state["consecutive_slippage_exceed"] = consec
        if ev.kill_drill_latency_ms is not None:
            self.state["sessions_since_kill_drill"] = 0
        elif verdict.status == "PASS":
            self.state["sessions_since_kill_drill"] = int(self.state["sessions_since_kill_drill"]) + 1

        excused_used = sum(1 for s in self.state["sessions"] if s["status"] == "EXCUSED")
        if verdict.status == "EXCUSED" and excused_used >= th.max_excused_sessions:
            verdict.warnings.append(f"excused sessions exceed {th.max_excused_sessions}; extra excusals add nothing")

        self.state["sessions"].append(asdict(verdict) | {"kill_drill": ev.kill_drill_latency_ms is not None})
        self.state["premarket_ok_for"] = None
        if verdict.status == "HARD_BREACH":
            self.state["halts"].append({"session_date": ev.session_date, "breaches": verdict.hard_breaches,
                                        "root_cause": None})
            self.state["consecutive_slippage_exceed"] = 0
            if len(self.state["halts"]) >= th.max_halts:
                self.state["status"] = "FAILED"
            else:
                self.state["status"] = "HALTED_PENDING_RCA"
        elif self._exit_criteria_met():
            self.state["status"] = "PASSED"
        self._save()
        self._audit("burnin_session", {"run_id": self.state["run_id"], **asdict(verdict)})
        return verdict

    def resolve_halt(self, *, root_cause: str, fixed_by: str) -> dict:
        if self.status != "HALTED_PENDING_RCA":
            raise ValueError(f"no halt pending root-cause analysis (status={self.status})")
        if len(root_cause.strip()) < 20:
            raise ValueError("root cause must be a substantive written explanation (>= 20 chars)")
        self.state["halts"][-1]["root_cause"] = root_cause.strip()
        self.state["halts"][-1]["fixed_by"] = fixed_by
        self.state["status"] = "IN_PROGRESS"
        self._save()
        self._audit("burnin_halt_resolved", {"run_id": self.state["run_id"], **self.state["halts"][-1]})
        return self.summary()

    # ---- scoring ----------------------------------------------------------------------------
    def _counts(self) -> tuple[int, int, int]:
        sess = self.state.get("sessions", [])
        passed = sum(1 for s in sess if s["status"] == "PASS")
        excused = sum(1 for s in sess if s["status"] == "EXCUSED")
        drills = sum(1 for s in sess if s.get("kill_drill") and s["status"] == "PASS")
        return passed, excused, drills

    def _exit_criteria_met(self) -> bool:
        th = self.thresholds
        passed, excused, drills = self._counts()
        credited = passed + min(excused, th.max_excused_sessions)
        drills_needed = math.ceil(th.target_sessions / th.kill_drill_every_n_sessions)
        unresolved = any(h.get("root_cause") is None for h in self.state.get("halts", []))
        return (
            passed >= th.min_passed_sessions
            and credited >= th.target_sessions
            and drills >= drills_needed
            and not unresolved
        )

    def summary(self) -> dict[str, Any]:
        if self.status == "NOT_STARTED":
            return {"status": "NOT_STARTED"}
        th = self.thresholds
        passed, excused, drills = self._counts()
        return {
            "run_id": self.state["run_id"],
            "status": self.status,
            "sandbox": th.sandbox,
            "stage_purpose": self.state.get("stage_purpose", ""),
            "thresholds_digest": self.state["thresholds_digest"],
            "sessions_passed": passed,
            "sessions_excused": excused,
            "sessions_credited": passed + min(excused, th.max_excused_sessions),
            "sessions_target": th.target_sessions,
            "kill_drills_passed": drills,
            "kill_drills_required": math.ceil(th.target_sessions / th.kill_drill_every_n_sessions),
            "halts": len(self.state.get("halts", [])),
            "max_halts": th.max_halts,
            "pending_root_cause": self.status == "HALTED_PENDING_RCA",
            "exit_criteria_met": self._exit_criteria_met(),
        }

    def final_report(self, *, signer: str, signing_key: bytes | None = None) -> dict[str, Any]:
        if self.status not in ("PASSED", "FAILED"):
            raise ValueError(f"final report requires a PASSED or FAILED run (status={self.status})")
        body = {
            "report_type": "stage1_shadow_burnin",
            "scope_note": "Infrastructure test of the order path and control plane; NOT evidence of strategy alpha.",
            "generated_at": datetime.now(UTC).isoformat(),
            "signer": signer,
            "summary": self.summary(),
            "thresholds": self.state["thresholds"],
            "sessions": self.state["sessions"],
            "halts": self.state["halts"],
        }
        canonical = json.dumps(body, sort_keys=True, default=str).encode()
        digest = hashlib.sha256(canonical).hexdigest()
        signature = hmac.new(signing_key, canonical, hashlib.sha256).hexdigest() if signing_key else None
        report = body | {
            "sha256": digest,
            "hmac_sha256": signature,
            "signature_mode": "hmac_sha256" if signature else "digest_only_unsigned",
        }
        self._audit("burnin_report", {"run_id": self.state["run_id"], "sha256": digest, "hmac_sha256": signature,
                                      "signer": signer, "status": self.status})
        return report


def evidence_from_engine(
    engine: Any,
    *,
    session_date: str,
    since_iso: str,
    kill_drill_latency_ms: float | None = None,
    kill_drill_flat_verified: bool = True,
    excused_reason: str | None = None,
) -> SessionEvidence:
    """Collect session evidence from a running Engine (parity records, reconciliation audit, audit chain)."""
    recs = [r for r in engine.parity._records if r.ts >= since_iso and r.broker_status != "SIMULATED_ONLY"]
    orders = tuple(
        OrderParitySample(
            root=r.root,
            side=r.side,
            status=r.broker_status,
            intended_price=r.intended_price,
            simulated_price=r.simulated_price,
            broker_price=r.broker_price,
            simulated_qty=r.simulated_qty,
            broker_qty=r.broker_qty,
            ack_latency_ms=r.ack_latency_ms,
        )
        for r in recs
    )
    recon_rows = [a for a in engine.store.recent_audit(limit=5000, kind="reconciliation") if a["ts"] >= since_iso]
    breaches = 0
    for a in recon_rows:
        payload = a.get("payload") or {}
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except json.JSONDecodeError:
                payload = {}
        if payload.get("is_clean") is False:
            breaches += 1
    chain_ok, _, _ = engine.store.verify_audit_chain()
    return SessionEvidence(
        session_date=session_date,
        reconciliation_runs=len(recon_rows),
        reconciliation_hard_breaches=breaches,
        orders=orders,
        kill_drill_latency_ms=kill_drill_latency_ms,
        kill_drill_flat_verified=kill_drill_flat_verified,
        audit_chain_ok=chain_ok,
        excused_reason=excused_reason,
    )


def _cli_main(argv: list[str] | None = None) -> int:
    """Operator CLI for the 20-session IBKR Paper shadow burn-in protocol."""
    import argparse
    import os
    from pathlib import Path

    from macrosentiment.core.staged_pilot import PILOT_STAGES
    from macrosentiment.store import Store

    repo_root = Path(__file__).resolve().parents[4]
    ap = argparse.ArgumentParser(description="MacroSentiment α v3.2 — 20-session IBKR Paper shadow burn-in CLI")
    ap.add_argument(
        "--db",
        type=Path,
        default=repo_root / "data" / "macrosentiment_v32.sqlite3",
        help="Engine SQLite database path (persists burn-in state & immutable audit_log)",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Show current burn-in run status and frozen thresholds")

    p_start = sub.add_parser("start", help="Freeze acceptance thresholds and start a new 20-session burn-in run")
    p_start.add_argument("--operator", required=True, help="Operator / reviewer identifier")
    p_start.add_argument("--sandbox", default="ibkr_paper", help="Sandbox label (default: ibkr_paper)")
    p_start.add_argument("--target-sessions", type=int, default=20)
    p_start.add_argument("--min-passed", type=int, default=18)
    p_start.add_argument("--max-excused", type=int, default=2)
    p_start.add_argument("--max-halts", type=int, default=3)
    p_start.add_argument("--slippage-mult", type=float, default=1.5)
    p_start.add_argument("--kill-max-ms", type=float, default=2_000.0)
    p_start.add_argument("--kill-every", type=int, default=5)
    p_start.add_argument("--ack-p95-ms", type=float, default=500.0)
    p_start.add_argument("--stage", type=int, default=1, choices=(0, 1))

    p_pre = sub.add_parser("premarket", help="Record pre-market connectivity, realtime data & audit checklist")
    p_pre.add_argument("--session-date", required=True, help="Trading session date (YYYY-MM-DD)")
    p_pre.add_argument("--broker-connected", action="store_true")
    p_pre.add_argument("--data-realtime", action="store_true", help="Confirm paid CME L1 real-time data (not delayed)")
    p_pre.add_argument("--feed-age-min", type=float, default=0.5)
    p_pre.add_argument("--clock-skew-ms", type=float, default=25.0)
    p_pre.add_argument("--uncertain-orders", action="store_true")
    p_pre.add_argument("--security-finding", action="append", default=[])

    p_close = sub.add_parser("close-session", help="Evaluate and record one burn-in session")
    p_close.add_argument("--session-date", required=True, help="Trading session date (YYYY-MM-DD)")
    p_close.add_argument("--recon-runs", type=int, default=1)
    p_close.add_argument("--recon-breaches", type=int, default=0)
    p_close.add_argument("--kill-drill-ms", type=float, default=None)
    p_close.add_argument("--kill-flat-failed", action="store_true")
    p_close.add_argument("--restart-losses", type=int, default=0)
    p_close.add_argument("--excused-reason", default=None)
    p_close.add_argument("--orders-json", type=Path, default=None, help="Optional JSON list of OrderParitySample dicts")

    p_rca = sub.add_parser("resolve-halt", help="Record root-cause analysis (>=20 chars) to resume after a halt")
    p_rca.add_argument("--root-cause", required=True)
    p_rca.add_argument("--fixed-by", required=True)

    p_rep = sub.add_parser("report", help="Generate SHA-256 / HMAC-signed final report and write to audit_log")
    p_rep.add_argument("--signer", required=True)
    p_rep.add_argument("--signing-key-env", default="MSA_BURNIN_SIGNING_KEY")
    p_rep.add_argument("--out", type=Path, default=None, help="Optional path to write canonical JSON report")

    args = ap.parse_args(argv)
    store = Store(args.db)
    try:
        ledger = BurnInLedger(store)
        if args.cmd == "status":
            out = ledger.summary()
            if ledger.status != "NOT_STARTED":
                out["thresholds"] = ledger.state.get("thresholds")
            print(json.dumps(out, indent=2))
            return 0
        if args.cmd == "start":
            th = BurnInThresholds(
                target_sessions=args.target_sessions,
                min_passed_sessions=args.min_passed,
                max_excused_sessions=args.max_excused,
                max_halts=args.max_halts,
                slippage_tolerance_mult=args.slippage_mult,
                kill_switch_max_ms=args.kill_max_ms,
                kill_drill_every_n_sessions=args.kill_every,
                ack_latency_p95_max_ms=args.ack_p95_ms,
                sandbox=args.sandbox,
            )
            res = ledger.start(operator=args.operator, thresholds=th, stage_purpose=PILOT_STAGES[args.stage].purpose)
            print(json.dumps(res, indent=2))
            return 0
        if args.cmd == "premarket":
            chain_ok, _, _ = store.verify_audit_chain()
            chk = PreMarketCheck(
                broker_connected=args.broker_connected,
                data_realtime=args.data_realtime,
                feed_age_min=args.feed_age_min,
                clock_skew_ms=args.clock_skew_ms,
                audit_chain_ok=chain_ok,
                uncertain_orders=args.uncertain_orders,
                security_findings=tuple(args.security_finding),
            )
            fails = ledger.record_premarket(args.session_date, chk)
            print(json.dumps({"session_date": args.session_date, "ok": not fails, "fails": fails}, indent=2))
            return 0 if not fails else 2
        if args.cmd == "close-session":
            chain_ok, _, _ = store.verify_audit_chain()
            orders: list[OrderParitySample] = []
            if args.orders_json is not None:
                raw_orders = json.loads(args.orders_json.read_text(encoding="utf-8"))
                orders = [OrderParitySample(**row) for row in raw_orders]
            ev = SessionEvidence(
                session_date=args.session_date,
                reconciliation_runs=args.recon_runs,
                reconciliation_hard_breaches=args.recon_breaches,
                orders=tuple(orders),
                kill_drill_latency_ms=args.kill_drill_ms,
                kill_drill_flat_verified=not args.kill_flat_failed,
                audit_chain_ok=chain_ok,
                restart_order_state_losses=args.restart_losses,
                excused_reason=args.excused_reason,
            )
            verdict = ledger.close_session(ev)
            print(json.dumps({"verdict": asdict(verdict), "summary": ledger.summary()}, indent=2))
            return 0 if verdict.status != "HARD_BREACH" else 3
        if args.cmd == "resolve-halt":
            res = ledger.resolve_halt(root_cause=args.root_cause, fixed_by=args.fixed_by)
            print(json.dumps(res, indent=2))
            return 0
        if args.cmd == "report":
            key_raw = os.environ.get(args.signing_key_env)
            key = key_raw.encode("utf-8") if key_raw else None
            rep = ledger.final_report(signer=args.signer, signing_key=key)
            if args.out is not None:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(json.dumps(rep, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            print(json.dumps(rep, indent=2))
            return 0
        return 1
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(_cli_main())
