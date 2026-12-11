#!/usr/bin/env python3
"""IBKR Paper Session-1 Pre-Flight Verification & Setup Tool (MacroSentiment α v3.2.2).

Audits all hard operational prerequisites before launching Session 1 of the 20-session
IBKR Paper shadow burn-in (Z.ai Cycle 3 protocol + §14 institutional control plane):

1. Stage 1 scope guard: ``MSA_LIVE_PILOT_STAGE`` in {0, 1} (``INFRASTRUCTURE_ONLY``, CL/GC, 2-lot cap).
2. Paper account safety guard: ``MSA_BROKER_ACCOUNT_ID`` starts with IBKR paper prefix (``DU`` / ``DF``).
3. Credential & host hygiene: ``MSA_API_TOKEN_FILE`` (mode 0600, >= 24 chars), loopback bind, signing key.
4. Host NTP / clock skew check (< 2,000 ms hard halt ceiling; warns > 250 ms).
5. IBKR Client Portal / Gateway TCP reachability + real-time CME Level 1 data check (``marketDataType == 1``,
   catching the 15-minute delayed-data trap that invalidates the 5-minute fear layer).
6. Local engine readiness: ``/api/health``, ``/api/audit/verify``, ``/api/pilot``, and ``/api/burnin``.

Usage:
    python3 scripts/ibkr_burnin_preflight.py
    python3 scripts/ibkr_burnin_preflight.py --json
    python3 scripts/ibkr_burnin_preflight.py --write-env-template .env.ibkr_burnin.example
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import ssl
import stat
import subprocess
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

CheckLevel = Literal["PASS", "WARN", "FAIL"]

ENV_TEMPLATE = """# MacroSentiment α v3.2.2 — Stage 1 IBKR Paper Shadow Burn-In Environment Template
# Scope: INFRASTRUCTURE_ONLY (CL / GC micros, 1 lot/root, 2 total lots, $25,000 non-scalable cap).
# Validates order path, reconciliation, drop-copy audit & kill-switch — NOT alpha or copper diversification.

# 1. Execution adapter & IBKR Paper account (MUST use paper prefix DU* or DF* — NEVER live U*)
MSA_EXECUTION_ADAPTER=ibkr
MSA_BROKER_ACCOUNT_ID=DU0000000
MSA_LIVE_PILOT_STAGE=1
MSA_FEED=live
MSA_ACTIVE_ROOTS=CL,GC
MSA_PREFER_MICRO=1
MSA_FRACTIONAL=0
MSA_MARGIN_MODEL=cme
MSA_STARTING_EQUITY=25000
MSA_STRATEGY_PROFILE=balanced

# 2. Control-plane safety ceilings (§14)
MSA_HOST=127.0.0.1
MSA_PORT=8000
MSA_RECONCILE_INTERVAL_S=60
MSA_MAX_CLOCK_SKEW_MS=2000
MSA_MAX_ORDERS_PER_MIN=20
MSA_EDGE_COST_GATE=1
MSA_REQUIRE_OOS_GATE=0

# 3. Secrets (store in mode 0600 files; NEVER commit to git)
# python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > /tmp/msa_api.token && chmod 600 /tmp/msa_api.token
MSA_API_TOKEN_FILE=/path/to/secure/api.token
# Optional HMAC key for signing the final 20-session burn-in report in audit_log:
# export MSA_BURNIN_SIGNING_KEY="$(cat /path/to/secure/burnin.key)"

# 4. IBKR Client Portal / Gateway connection (requires paid CME/NYMEX/COMEX non-pro Level 1 real-time data!)
IBKR_HOST=127.0.0.1
IBKR_PORT=5000
"""


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: CheckLevel
    detail: str
    remediation: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def is_ibkr_paper_account(account_id: str) -> bool:
    """True when ``account_id`` matches Interactive Brokers paper-account prefixes (DU* / DF*)."""
    aid = account_id.strip().upper()
    return bool(re.fullmatch(r"(DU|DF)[0-9A-Z]{5,12}", aid))


def check_stage1_scope(env: dict[str, str]) -> CheckResult:
    stage_raw = env.get("MSA_LIVE_PILOT_STAGE", "1").strip()
    try:
        stage = int(stage_raw)
    except ValueError:
        return CheckResult(
            "stage1_scope",
            "FAIL",
            f"Invalid MSA_LIVE_PILOT_STAGE={stage_raw!r}",
            "Set MSA_LIVE_PILOT_STAGE=0 (shadow-only) or 1 (Stage 1 INFRASTRUCTURE_ONLY, CL/GC, 2-lot cap).",
        )
    if stage not in (0, 1):
        return CheckResult(
            "stage1_scope",
            "FAIL",
            f"MSA_LIVE_PILOT_STAGE={stage} exceeds Stage 1 burn-in ceiling",
            "Burn-in must run at Stage 0 or Stage 1 (CL/GC, 1 lot/root, 2 total lots, $25k cap).",
        )
    roots = [r.strip().upper() for r in env.get("MSA_ACTIVE_ROOTS", "CL,GC").split(",") if r.strip()]
    unexpected = [r for r in roots if r not in ("CL", "GC")]
    if unexpected:
        return CheckResult(
            "stage1_scope",
            "FAIL",
            f"MSA_ACTIVE_ROOTS contains roots outside Stage 1 INFRASTRUCTURE_ONLY universe: {unexpected}",
            "Set MSA_ACTIVE_ROOTS=CL,GC (adding MHG requires a signed StageReviewApproval revising the 2-lot cap).",
        )
    return CheckResult(
        "stage1_scope",
        "PASS",
        f"Stage {stage} INFRASTRUCTURE_ONLY · roots={','.join(roots)} · 1 lot/root · 2 total lots · $25k cap",
    )


def check_ibkr_account_config(env: dict[str, str]) -> CheckResult:
    adapter = env.get("MSA_EXECUTION_ADAPTER", "paper").strip().lower()
    acct = env.get("MSA_BROKER_ACCOUNT_ID", "").strip()
    if adapter != "ibkr":
        return CheckResult(
            "ibkr_account",
            "FAIL",
            f"MSA_EXECUTION_ADAPTER={adapter!r} (expected 'ibkr' for IBKR Paper burn-in)",
            "Set MSA_EXECUTION_ADAPTER=ibkr and MSA_BROKER_ACCOUNT_ID=DUxxxxxxx (IBKR Paper).",
        )
    if not acct:
        return CheckResult(
            "ibkr_account",
            "FAIL",
            "MSA_BROKER_ACCOUNT_ID is unset",
            "Set MSA_BROKER_ACCOUNT_ID to your IBKR Paper account ID (DU* or DF*).",
        )
    if not is_ibkr_paper_account(acct):
        return CheckResult(
            "ibkr_account",
            "FAIL",
            f"Account {acct!r} does NOT have an IBKR paper prefix (DU*/DF*) — refusing potential live account!",
            "Use an IBKR Paper account (DU* / DF*) for the 20-session burn-in; never burn in on a live U* account.",
        )
    return CheckResult("ibkr_account", "PASS", f"adapter=ibkr · paper account={acct}")


def check_security_posture(env: dict[str, str]) -> CheckResult:
    host = env.get("MSA_HOST", "127.0.0.1").strip()
    tok_file = env.get("MSA_API_TOKEN_FILE", "").strip()
    tok_env = env.get("MSA_API_TOKEN", "").strip()
    issues: list[str] = []
    warns: list[str] = []

    if host not in ("127.0.0.1", "localhost", "::1"):
        warns.append(f"non-loopback MSA_HOST={host!r}")

    if tok_file:
        p = Path(tok_file).expanduser()
        if not p.is_file():
            issues.append(f"MSA_API_TOKEN_FILE does not exist ({p})")
        else:
            try:
                mode = stat.S_IMODE(p.stat().st_mode)
                if mode & 0o077:
                    issues.append(f"token file permissions too open ({oct(mode)}; require 0600)")
                tok = p.read_text(encoding="utf-8").strip().splitlines()[0].strip()
                if len(tok) < 24:
                    issues.append(f"token length {len(tok)} < 24 chars")
            except Exception as exc:  # noqa: BLE001
                issues.append(f"unreadable token file ({exc.__class__.__name__})")
    elif tok_env:
        if len(tok_env) < 24:
            issues.append(f"MSA_API_TOKEN length {len(tok_env)} < 24 chars")
        warns.append("using MSA_API_TOKEN env var instead of mode-0600 MSA_API_TOKEN_FILE")
    else:
        issues.append("neither MSA_API_TOKEN_FILE nor MSA_API_TOKEN is configured")

    if not env.get("MSA_BURNIN_SIGNING_KEY"):
        warns.append("MSA_BURNIN_SIGNING_KEY unset (final report will be SHA-256 digest-only, not HMAC-signed)")

    if issues:
        return CheckResult(
            "security_posture",
            "FAIL",
            "; ".join(issues),
            "Generate a >=32-byte token into a chmod 600 file and export MSA_API_TOKEN_FILE.",
        )
    if warns:
        return CheckResult("security_posture", "WARN", "; ".join(warns))
    return CheckResult("security_posture", "PASS", f"host={host} · mode-0600 token file verified · HMAC key set")


def probe_host_clock_skew_ms() -> CheckResult:
    """Measure local NTP offset via chronyc (Linux) or sntp (macOS)."""
    # Try chronyc first (Linux production hosts)
    try:
        out = subprocess.check_output(["chronyc", "tracking"], text=True, stderr=subprocess.DEVNULL, timeout=4)
        m = re.search(r"System time\s*:\s*([0-9.]+)\s+seconds\s+(fast|slow)", out)
        if m:
            ms = float(m.group(1)) * 1000.0
            status: CheckLevel = "FAIL" if ms > 2000.0 else ("WARN" if ms > 250.0 else "PASS")
            return CheckResult("host_clock_ntp", status, f"chronyc offset={ms:.1f} ms ({m.group(2)})")
    except Exception:  # noqa: BLE001
        pass

    # Fallback to sntp on macOS
    try:
        out = subprocess.check_output(["sntp", "time.apple.com"], text=True, stderr=subprocess.STDOUT, timeout=5)
        m = re.search(r"([+-][0-9.]+)\s+\+/-\s+([0-9.]+)", out)
        if m:
            ms = abs(float(m.group(1))) * 1000.0
            status = "FAIL" if ms > 2000.0 else ("WARN" if ms > 250.0 else "PASS")
            return CheckResult("host_clock_ntp", status, f"sntp offset={ms:.1f} ms (limit < 2,000 ms)")
    except Exception as exc:  # noqa: BLE001
        return CheckResult(
            "host_clock_ntp",
            "WARN",
            f"NTP probe unavailable in current environment ({exc.__class__.__name__})",
            "Run `sntp time.apple.com` (macOS) or `chronyc tracking` (Linux) and verify offset < 250 ms.",
        )
    return CheckResult(
        "host_clock_ntp",
        "WARN",
        "Could not parse NTP offset",
        "Verify host NTP offset < 250 ms before Session 1.",
    )


def _http_json(url: str, *, headers: dict[str, str] | None = None, timeout: float = 3.0) -> Any:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    ctx = ssl._create_unverified_context() if url.startswith("https://127.0.0.1") or url.startswith("https://localhost") else None
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:  # noqa: S310
        return json.loads(resp.read().decode("utf-8"))


def check_ibkr_gateway(host: str, port: int) -> list[CheckResult]:
    results: list[CheckResult] = []
    try:
        with socket.create_connection((host, port), timeout=2.5):
            results.append(CheckResult("ibkr_gateway_tcp", "PASS", f"TCP reachable at {host}:{port}"))
    except OSError as exc:
        results.append(
            CheckResult(
                "ibkr_gateway_tcp",
                "FAIL",
                f"Cannot reach IBKR Gateway/Client Portal at {host}:{port} ({exc.__class__.__name__})",
                "Start IBKR Client Portal Gateway (:5000) or IB Gateway Paper (:4002) and authenticate.",
            )
        )
        results.append(
            CheckResult(
                "ibkr_realtime_cme_data",
                "FAIL",
                "Cannot verify CME real-time data subscription while gateway is unreachable",
                "Ensure paid non-professional CME/COMEX/NYMEX Level 1 data subscription is active (marketDataType == 1).",
            )
        )
        return results

    # Probe Client Portal auth & real-time market data type when port looks like Client Portal (HTTPS/HTTP)
    base_candidates = (f"https://{host}:{port}", f"http://{host}:{port}")
    auth_ok = False
    for base in base_candidates:
        try:
            st = _http_json(f"{base}/v1/api/iserver/auth/status", timeout=2.5)
            if isinstance(st, dict) and st.get("authenticated"):
                auth_ok = True
                snap = _http_json(
                    f"{base}/v1/api/iserver/marketdata/snapshot?fields=marketDataType,realtime,delayed",
                    timeout=2.5,
                )
                row = snap[0] if isinstance(snap, list) and snap else (snap if isinstance(snap, dict) else {})
                mdt = row.get("marketDataType", row.get("market_data_type"))
                if row.get("delayed") is True or (mdt is not None and int(mdt) != 1):
                    results.append(
                        CheckResult(
                            "ibkr_realtime_cme_data",
                            "FAIL",
                            f"IBKR returned DELAYED/non-live market data (marketDataType={mdt}, delayed={row.get('delayed')})",
                            "Activate paid non-pro CME/NYMEX/COMEX Level 1 subscription in IBKR Client Portal; "
                            "15-min delayed data corrupts the 5m fear layer and invalidates burn-in.",
                        )
                    )
                elif mdt == 1 or row.get("realtime") is True:
                    results.append(
                        CheckResult("ibkr_realtime_cme_data", "PASS", "IBKR confirmed live real-time data (type=1)")
                    )
                else:
                    results.append(
                        CheckResult(
                            "ibkr_realtime_cme_data",
                            "WARN",
                            "Gateway authenticated, but snapshot did not report marketDataType=1",
                            "Verify live quotes (not yellow delayed 'D' badge) on MCL & MGC in TWS/Portal before Session 1.",
                        )
                    )
                break
        except Exception:  # noqa: BLE001
            continue

    if not auth_ok:
        results.append(
            CheckResult(
                "ibkr_realtime_cme_data",
                "WARN",
                f"TCP open on {host}:{port}, but Client Portal HTTPS auth/snapshot check did not respond (TWS socket mode?)",
                "Confirm live CME non-pro Level 1 subscription is active and run POST /api/burnin/premarket before Session 1.",
            )
        )
    return results


def check_local_engine(engine_url: str) -> list[CheckResult]:
    out: list[CheckResult] = []
    base = engine_url.rstrip("/")
    try:
        health = _http_json(f"{base}/api/health", timeout=2.5)
        out.append(
            CheckResult(
                "engine_health",
                "PASS",
                f"status={health.get('status')} · mode={health.get('mode')} · feed={health.get('feed')} · roots={health.get('active_roots')}",
            )
        )
    except Exception as exc:  # noqa: BLE001
        out.append(
            CheckResult(
                "engine_health",
                "WARN",
                f"Engine not reachable at {base} ({exc.__class__.__name__})",
                "Start the engine with the Stage 1 IBKR Paper env before Session 1.",
            )
        )
        return out

    try:
        audit = _http_json(f"{base}/api/audit/verify", timeout=2.5)
        if audit.get("ok") is True:
            out.append(CheckResult("audit_hash_chain", "PASS", f"SHA-256 chain verified ({audit.get('entries')} entries)"))
        else:
            out.append(
                CheckResult(
                    "audit_hash_chain",
                    "FAIL",
                    f"Audit chain verification failed: {audit}",
                    "Do NOT start burn-in until immutable audit_log integrity is restored.",
                )
            )
    except Exception as exc:  # noqa: BLE001
        out.append(CheckResult("audit_hash_chain", "WARN", f"/api/audit/verify unreachable ({exc.__class__.__name__})"))

    try:
        pilot = _http_json(f"{base}/api/pilot", timeout=2.5)
        sec = pilot.get("security_findings") or []
        unc = bool(pilot.get("has_uncertain_orders"))
        if sec or unc:
            out.append(
                CheckResult(
                    "engine_pilot_posture",
                    "FAIL",
                    f"uncertain_orders={unc} · security_findings={sec}",
                    "Resolve uncertain orders via POST /api/broker/reconnect and clear all security findings.",
                )
            )
        else:
            out.append(
                CheckResult(
                    "engine_pilot_posture",
                    "PASS",
                    f"stage={pilot.get('requested_stage')} · adapter={pilot.get('execution_adapter')} · 0 uncertain orders · 0 security findings",
                )
            )
    except Exception as exc:  # noqa: BLE001
        out.append(CheckResult("engine_pilot_posture", "WARN", f"/api/pilot unreachable ({exc.__class__.__name__})"))

    try:
        bi = _http_json(f"{base}/api/burnin", timeout=2.5)
        st = bi.get("status", "UNKNOWN")
        out.append(
            CheckResult(
                "burnin_ledger",
                "PASS" if st in ("NOT_STARTED", "IN_PROGRESS", "PASSED") else "FAIL",
                f"status={st} · sessions={bi.get('sessions_credited', 0)}/{bi.get('sessions_target', 20)} · halts={bi.get('halts', 0)}/{bi.get('max_halts', 3)}",
            )
        )
    except Exception as exc:  # noqa: BLE001
        out.append(CheckResult("burnin_ledger", "WARN", f"/api/burnin unreachable ({exc.__class__.__name__})"))

    return out


def run_preflight(
    *,
    env: dict[str, str] | None = None,
    ibkr_host: str | None = None,
    ibkr_port: int | None = None,
    engine_url: str = "http://127.0.0.1:8000",
    skip_network: bool = False,
) -> dict[str, Any]:
    e = dict(os.environ) if env is None else dict(env)
    host = ibkr_host or e.get("IBKR_HOST", "127.0.0.1")
    port = ibkr_port if ibkr_port is not None else int(e.get("IBKR_PORT", "5000"))

    checks: list[CheckResult] = [
        check_stage1_scope(e),
        check_ibkr_account_config(e),
        check_security_posture(e),
    ]
    if not skip_network:
        checks.append(probe_host_clock_skew_ms())
        checks.extend(check_ibkr_gateway(host, port))
        checks.extend(check_local_engine(engine_url))

    fails = [c for c in checks if c.status == "FAIL"]
    warns = [c for c in checks if c.status == "WARN"]
    return {
        "ts_utc": datetime.now(UTC).isoformat(),
        "ready_for_session_1": len(fails) == 0,
        "fail_count": len(fails),
        "warn_count": len(warns),
        "checks": [c.as_dict() for c in checks],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="IBKR Paper Session-1 Pre-Flight Verification & Setup Tool")
    ap.add_argument("--ibkr-host", default=None, help="IBKR Gateway/Client Portal host (default: $IBKR_HOST or 127.0.0.1)")
    ap.add_argument("--ibkr-port", type=int, default=None, help="IBKR port (default: $IBKR_PORT or 5000)")
    ap.add_argument("--engine-url", default="http://127.0.0.1:8000", help="Local MacroSentiment API base URL")
    ap.add_argument("--skip-network", action="store_true", help="Only validate local env/config checks")
    ap.add_argument("--json", action="store_true", help="Output structured JSON report")
    ap.add_argument("--write-env-template", type=Path, default=None, help="Write safe Stage 1 IBKR Paper env template")
    args = ap.parse_args(argv)

    if args.write_env_template is not None:
        args.write_env_template.parent.mkdir(parents=True, exist_ok=True)
        args.write_env_template.write_text(ENV_TEMPLATE, encoding="utf-8")
        print(f"Wrote Stage 1 IBKR Paper env template -> {args.write_env_template}")
        return 0

    rep = run_preflight(
        ibkr_host=args.ibkr_host,
        ibkr_port=args.ibkr_port,
        engine_url=args.engine_url,
        skip_network=args.skip_network,
    )
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        print("MacroSentiment α v3.2.2 — IBKR Paper Session 1 Pre-Flight Checklist")
        print("=" * 72)
        for c in rep["checks"]:
            icon = {"PASS": "PASS", "WARN": "WARN", "FAIL": "FAIL"}[c["status"]]
            print(f"[{icon}] {c['name']:24s} | {c['detail']}")
            if c.get("remediation"):
                print(f"       -> {c['remediation']}")
        print("=" * 72)
        verdict = "READY FOR SESSION 1" if rep["ready_for_session_1"] else f"BLOCKED ({rep['fail_count']} hard failure(s))"
        print(f"Verdict: {verdict} (warnings: {rep['warn_count']})")
        print("\nNext commands once PASS:")
        print("  1. Freeze thresholds:  POST /api/burnin/start  {\"operator\":\"<name>\",\"sandbox\":\"ibkr_paper\"}")
        print("  2. Pre-market gate:    POST /api/burnin/premarket  {\"session_date\":\"YYYY-MM-DD\"}")
        print("  3. Post-session score: POST /api/burnin/close-session  {\"session_date\":\"YYYY-MM-DD\"}")
    return 0 if rep["ready_for_session_1"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
