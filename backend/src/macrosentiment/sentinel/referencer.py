"""③ Referencer (P1) — external and internal reference series, parsed ONLY into fixed numeric schemas.

* Internal refs: the engine's own IV30 and conflict pressure per root (from the sanitized telemetry).
* External refs (optional, ``SENTINEL_ONLINE_REFS``): daily closes of liquid ETF proxies (USO, GLD, …)
  from a public chart endpoint. Only ``timestamp[]`` and ``close[]`` numbers are read; every value goes
  through :func:`quarantine.parse_external_ref`, which rejects text. Raw payloads are never stored.
* Refs are divergence flags only (design §3.3) — they are never evidence in a promotion gate.
"""

from __future__ import annotations

import json
import logging
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from typing import Any

from .archivist import Archivist, iso, utcnow
from .config import SentinelSettings
from .quarantine import SchemaViolation, num, parse_external_ref

log = logging.getLogger("sentinel.referencer")

ETF_PROXY = {"CL": "USO", "GC": "GLD", "SI": "SLV", "NG": "UNG", "HG": "CPER", "ZC": "CORN", "ZS": "SOYB", "ZW": "WEAT"}
CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}"


def parse_chart_closes(payload: Any) -> list[tuple[int, float]]:
    """Fixed schema: chart.result[0].timestamp[int] + indicators.quote[0].close[number]. Text ⇒ reject."""
    try:
        res = payload["chart"]["result"][0]
        ts = res["timestamp"]
        closes = res["indicators"]["quote"][0]["close"]
    except (KeyError, IndexError, TypeError) as exc:
        raise SchemaViolation("chart payload shape") from exc
    if not isinstance(ts, list) or not isinstance(closes, list):
        raise SchemaViolation("chart arrays")
    out = []
    for t, c in zip(ts, closes, strict=False):
        if c is None:
            continue
        if isinstance(t, bool) or not isinstance(t, int):
            raise SchemaViolation("timestamp not int")
        out.append((t, float(num(c, field="close"))))
    return out


class Referencer:
    def __init__(self, settings: SentinelSettings, archivist: Archivist) -> None:
        self.s = settings
        self.arch = archivist

    def internal_refs(self) -> int:
        row = self.arch.query("SELECT event_ts, state_json FROM telemetry WHERE engine_up=1 ORDER BY id DESC LIMIT 1")
        if not row:
            return 0
        ev, st = row[0]["event_ts"], json.loads(row[0]["state_json"])
        now = iso(utcnow())
        recs = []
        for root, c in (st.get("commodities") or {}).items():
            if c.get("iv30_pct") is not None:
                recs.append(
                    {
                        "source": "engine_state",
                        "kind": "vol",
                        "root": root,
                        "metric": "iv30_pct",
                        "value": c["iv30_pct"],
                    }
                )
        for root, c in ((st.get("world_channel") or {}).get("roots") or {}).items():
            if c.get("pressure") is not None:
                recs.append(
                    {
                        "source": "engine_state",
                        "kind": "index",
                        "root": root,
                        "metric": "conflict_pressure",
                        "value": c["pressure"],
                    }
                )
        rows = []
        for r in recs:
            try:
                p = parse_external_ref(r)
            except SchemaViolation:
                continue
            rows.append({**p, "provenance_url": None, "fetch_ts": now, "event_ts": ev, "publish_ts": ev})
        return len(self.arch.append_many("external_refs", rows))

    def _fetch_chart(self, sym: str) -> list[tuple[int, float]]:
        url = CHART_URL.format(sym=urllib.parse.quote(sym)) + "?range=1mo&interval=1d"
        req = urllib.request.Request(url, method="GET", headers={"User-Agent": "Mozilla/5.0 (sentinel)"})
        with urllib.request.urlopen(req, timeout=self.s.http_timeout_s) as resp:
            body = resp.read(2_000_000)
        return parse_chart_closes(json.loads(body.decode("utf-8")))

    def etf_refs(self) -> int:
        if not self.s.online_refs:
            return 0
        added = 0
        for root, sym in ETF_PROXY.items():
            try:
                pts = self._fetch_chart(sym)
            except Exception as exc:  # noqa: BLE001 - external failures only log
                log.info("ref %s unavailable: %s", sym, type(exc).__name__)
                self.arch.append("feed_health", {"source": f"ref_{sym}", "kind": "provider", "status": "error"})
                continue
            fetch = iso(utcnow())
            have = {
                r[0]
                for r in self.arch.query(
                    "SELECT event_ts FROM external_refs WHERE source='yahoo_chart' AND root=? AND metric='close'",
                    (root,),
                )
            }
            rows = []
            for t, c in pts:
                ev = iso(datetime.fromtimestamp(t, UTC))
                if ev in have:
                    continue
                p = parse_external_ref(
                    {"source": "yahoo_chart", "kind": "etf", "root": root, "metric": "close", "value": c}
                )
                rows.append(
                    {
                        **p,
                        "provenance_url": CHART_URL.format(sym=sym),
                        "fetch_ts": fetch,
                        "event_ts": ev,
                        "publish_ts": fetch,
                    }
                )
            added += len(self.arch.append_many("external_refs", rows))
        return added

    def divergence(self, threshold: float = 0.03) -> list[str]:
        """Flag roots whose latest 1-day ETF move and the engine's archived close move disagree in sign
        by more than ``threshold`` total. A flag is an interrupt for the Analyst only."""
        flagged = []
        for root in ETF_PROXY:
            ref = self.arch.query(
                "SELECT event_ts, value FROM external_refs WHERE source='yahoo_chart' AND root=? "
                "AND metric='close' ORDER BY event_ts DESC LIMIT 2",
                (root,),
            )
            if len(ref) < 2:
                continue
            day = ref[0]["event_ts"][:10]
            prev = ref[1]["event_ts"][:10]
            b1 = self.arch.query(
                "SELECT close FROM market_bars WHERE root=? AND substr(event_ts,1,10)=? ORDER BY event_ts DESC LIMIT 1",
                (root, day),
            )
            b0 = self.arch.query(
                "SELECT close FROM market_bars WHERE root=? AND substr(event_ts,1,10)=? ORDER BY event_ts DESC LIMIT 1",
                (root, prev),
            )
            if not b0 or not b1 or not b0[0][0] or not ref[1]["value"]:
                continue
            r_eng = b1[0][0] / b0[0][0] - 1.0
            r_ref = ref[0]["value"] / ref[1]["value"] - 1.0
            if r_eng * r_ref < 0 and abs(r_eng - r_ref) > threshold:
                seen = self.arch.scalar(
                    "SELECT COUNT(*) FROM interrupts WHERE kind='reference_divergence' AND source=? AND value=?",
                    (root, r_eng - r_ref),
                )
                if seen:  # same divergence already raised: don't re-interrupt every 15 minutes
                    continue
                flagged.append(root)
                self.arch.append(
                    "interrupts",
                    {"kind": "reference_divergence", "severity": "medium", "source": root, "value": r_eng - r_ref},
                )
        return flagged
