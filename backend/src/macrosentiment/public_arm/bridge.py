"""Sanitized narrow bridge from the Public Strategy Arm to the Private Execution Engine.

Two-Plane invariant:
  - This client is strictly restricted to TWO upstream endpoints:
      1. ``POST /api/strategies/shadow`` (isolated $0 live capital shadow paper sleeve)
      2. ``GET  /api/sleeves``           (read shadow sleeve performance, immediately sanitized)
  - It NEVER calls ``/api/engine/*``, ``/api/breaker/*``, ``/api/canary/*``, ``/api/oms/*``,
    ``/api/fills``, or ``/api/state``.
  - Every shadow sleeve record returned to public callers is passed through
    ``sanitize_sleeve_telemetry`` which strips USD equity, starting equity, raw contract
    positions, broker identifiers, and dollar PnL.
"""

from __future__ import annotations

from typing import Any

import httpx


def _round_opt(val: Any, ndigits: int = 3) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return round(float(val), ndigits)
    return None


def sanitize_sleeve_telemetry(raw: dict[str, Any]) -> dict[str, Any]:
    """Project one upstream shadow sleeve dict into public-safe percentage & count telemetry."""
    meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    rt = raw.get("strategy_runtime") if isinstance(raw.get("strategy_runtime"), dict) else {}
    positions = raw.get("positions") if isinstance(raw.get("positions"), dict) else {}
    open_tacticals = rt.get("open_tactical") if isinstance(rt.get("open_tactical"), list) else []
    tactical_rules = rt.get("tactical_rules") if isinstance(rt.get("tactical_rules"), list) else []

    strategy_id = meta.get("strategy_id") or rt.get("strategy_id")
    strategy_hash = meta.get("strategy_hash") or rt.get("strategy_hash") or raw.get("config_hash")

    return {
        "sleeve_id": str(raw.get("sleeve_id", "")),
        "label": str(raw.get("label", "")),
        "status": str(raw.get("status", "unknown")),
        "created_ts": str(raw.get("created_ts", "")),
        "strategy_id": str(strategy_id) if strategy_id else None,
        "strategy_version": str(meta.get("strategy_version", "")) or None,
        "strategy_author": str(meta.get("strategy_author", "")) or None,
        "strategy_hash": str(strategy_hash) if strategy_hash else None,
        "return_pct": _round_opt(raw.get("return_pct"), 3),
        "max_dd_pct": _round_opt(raw.get("max_dd_pct"), 3),
        "trades": int(raw.get("trades", 0) or 0),
        "open_positions_count": len(positions),
        "world_risk_mode": str(rt.get("world_risk_mode", "")) or None,
        "tactical_trades": int(rt.get("tactical_trades", 0) or 0),
        "open_tactical_count": len(open_tacticals),
        "tactical_rules_count": len(tactical_rules),
        "capital_at_risk_usd": 0.0,
    }


class UpstreamBridgeError(RuntimeError):
    """Raised when the optional private-engine shadow bridge is unreachable or rejects a push."""


class UpstreamEngineBridge:
    """Narrow HTTP client linking Public Strategy Arm → Private Engine shadow-sleeve endpoints only."""

    def __init__(
        self,
        base_url: str | None = None,
        api_token: str | None = None,
        *,
        timeout_s: float = 10.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/") if base_url else None
        self.api_token = api_token
        self.timeout_s = timeout_s
        self._transport = transport

    @property
    def enabled(self) -> bool:
        return bool(self.base_url)

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if self.api_token:
            headers["X-API-Key"] = self.api_token
        return headers

    def _client(self) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url or "",
            headers=self._headers(),
            timeout=self.timeout_s,
            transport=self._transport,
        )

    def deploy_shadow(self, manifest_yaml: str, *, risk_scale: float = 1.0) -> dict[str, Any]:
        """Push a validated YAML manifest into an isolated $0-capital shadow sleeve on the private engine."""
        if not self.enabled:
            raise UpstreamBridgeError("Upstream shadow bridge is not configured (set MSA_PRIVATE_ENGINE_URL)")
        clamped_scale = max(0.05, min(1.0, float(risk_scale)))
        try:
            with self._client() as client:
                resp = client.post(
                    "/api/strategies/shadow",
                    json={"manifest": manifest_yaml, "format": "yaml", "risk_scale": clamped_scale},
                )
        except httpx.HTTPError as exc:
            raise UpstreamBridgeError(f"Upstream shadow engine unreachable: {exc}") from exc

        if resp.status_code >= 400:
            detail = resp.text[:300]
            raise UpstreamBridgeError(f"Upstream shadow engine rejected manifest ({resp.status_code}): {detail}")

        data = resp.json()
        sleeve = data.get("sleeve") if isinstance(data.get("sleeve"), dict) else {}
        return {
            "sleeve_id": str(data.get("sleeve_id") or sleeve.get("sleeve_id") or ""),
            "strategy_id": str(data.get("strategy_id") or ""),
            "strategy_hash": str(data.get("strategy_hash") or ""),
            "live_untouched": True,
            "capital_at_risk_usd": 0.0,
            "telemetry": sanitize_sleeve_telemetry(sleeve) if sleeve else None,
        }

    def fetch_sanitized_shadow_sleeves(self) -> list[dict[str, Any]]:
        """Fetch active manifest shadow sleeves from the private engine and strip all private fields."""
        if not self.enabled:
            return []
        try:
            with self._client() as client:
                resp = client.get("/api/sleeves")
        except httpx.HTTPError as exc:
            raise UpstreamBridgeError(f"Upstream shadow engine unreachable: {exc}") from exc

        if resp.status_code >= 400:
            raise UpstreamBridgeError(f"Upstream /api/sleeves returned {resp.status_code}")

        payload = resp.json()
        raw_sleeves = payload.get("sleeves") if isinstance(payload, dict) else []
        if not isinstance(raw_sleeves, list):
            return []

        sanitized: list[dict[str, Any]] = []
        for item in raw_sleeves:
            if not isinstance(item, dict):
                continue
            meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
            if meta.get("source") != "strategy_manifest" and not item.get("strategy_runtime"):
                continue
            sanitized.append(sanitize_sleeve_telemetry(item))
        return sanitized
