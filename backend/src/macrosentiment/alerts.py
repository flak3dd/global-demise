"""First-class mobile & push alerting: Webhooks, Telegram Bot API, and Apple Push Notification Service (APNs).

Instant actionable notifications for:
* ``stale_feed`` — live market feed / bar validation stall while a session is open
* ``breaker_transition`` — portfolio circuit breaker state change, daily 2% stop, or kill switch
* ``upcoming_roll`` — open futures position approaching contract roll date or executing a calendar roll
* ``disaster_stop`` — protective disaster stop or margin-call liquidation fill
* ``cusum_alarm`` — Sentinel two-sided tabular CUSUM drift alarm
* ``engine_down`` — Sentinel loses contact with engine API

Design invariants:
* Zero extra Python runtime dependencies (stdlib ``urllib`` + ``hmac`` + ``openssl``/``curl --http2`` for APNs).
* Non-blocking on hot paths (dispatches on a bounded daemon thread; failures are logged and recorded, never raised).
* Secret hygiene: bot tokens and webhook signing secrets are registered with ``log_hygiene`` and masked in status APIs.
* Per-key cooldown deduplication prevents alert storms while allowing distinct state transitions through immediately.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from macrosentiment.log_hygiene import install_token_redaction

log = logging.getLogger(__name__)

ALERT_KINDS: tuple[str, ...] = (
    "stale_feed",
    "breaker_transition",
    "upcoming_roll",
    "disaster_stop",
    "cusum_alarm",
    "engine_down",
    "test",
)

DEFAULT_ACTIONS: dict[str, str] = {
    "stale_feed": "Verify CME/Cboe live feed health; new risk entries are auto-frozen while stale.",
    "breaker_transition": "Inspect drawdown metrics & open risk; manual RESET required if LOCKED.",
    "upcoming_roll": "Check calendar spread liquidity & verify roll execution before window closes.",
    "disaster_stop": "Review stopped symbol, residual exposure, and circuit breaker headroom immediately.",
    "cusum_alarm": "Inspect Sentinel drift_checks & calibration reliability before sizing up.",
    "engine_down": "Check backend process health and server logs; Sentinel is continuing cold-wake capture.",
    "test": "No action needed — alert channel verification succeeded.",
}

_SEVERITY_EMOJI = {"critical": "🚨", "warn": "⚠️", "info": "ℹ️"}
_TOKEN_HEX_RE = re.compile(r"^[0-9a-fA-F]{32,256}$")


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _der_to_raw_ecdsa(der: bytes, size: int = 32) -> bytes:
    """Convert ASN.1 DER ECDSA signature (SEQUENCE { INTEGER r, INTEGER s }) to raw r||s bytes for ES256 JWT."""
    if len(der) < 8 or der[0] != 0x30:
        raise ValueError("invalid DER ECDSA signature")
    idx = 2
    if der[1] & 0x80:
        len_bytes = der[1] & 0x7F
        idx = 2 + len_bytes
    if der[idx] != 0x02:
        raise ValueError("expected ASN.1 INTEGER for r")
    r_len = der[idx + 1]
    r_raw = der[idx + 2 : idx + 2 + r_len]
    idx = idx + 2 + r_len
    if der[idx] != 0x02:
        raise ValueError("expected ASN.1 INTEGER for s")
    s_len = der[idx + 1]
    s_raw = der[idx + 2 : idx + 2 + s_len]
    r_int = int.from_bytes(r_raw, "big")
    s_int = int.from_bytes(s_raw, "big")
    return r_int.to_bytes(size, "big") + s_int.to_bytes(size, "big")


def build_apns_jwt(key_path: Path, key_id: str, team_id: str, *, issued_at: int | None = None) -> str:
    """Sign an APNs provider ES256 JWT using the Apple ``.p8`` AuthKey via system ``openssl``."""
    iat = int(time.time()) if issued_at is None else int(issued_at)
    header = _b64url(json.dumps({"alg": "ES256", "kid": key_id}, separators=(",", ":")).encode("utf-8"))
    claims = _b64url(json.dumps({"iss": team_id, "iat": iat}, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header}.{claims}".encode("ascii")
    proc = subprocess.run(
        ["openssl", "dgst", "-sha256", "-sign", str(key_path)],
        input=signing_input,
        capture_output=True,
        timeout=5,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError(f"openssl ES256 signing failed: {proc.stderr.decode('utf-8', 'replace').strip()}")
    sig_raw = _der_to_raw_ecdsa(proc.stdout, size=32)
    return f"{header}.{claims}.{_b64url(sig_raw)}"


def sign_webhook_body(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class Alert:
    kind: str
    severity: str  # "info" | "warn" | "critical"
    title: str
    message: str
    action: str = ""
    source: str = "engine"
    dedup_key: str | None = None
    data: dict[str, Any] = field(default_factory=dict)
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    ts: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def resolved_action(self) -> str:
        return self.action or DEFAULT_ACTIONS.get(self.kind, "Review console status.")

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["action"] = self.resolved_action()
        return d


@dataclass(frozen=True)
class DeliveryOutcome:
    channel: str  # "webhook" | "telegram" | "apns"
    target: str  # masked destination label
    ok: bool
    status_code: int | None = None
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AlertConfig:
    enabled: bool = True
    webhook_urls: tuple[str, ...] = ()
    webhook_secret: str | None = None
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    apns_key_path: Path | None = None
    apns_key_id: str | None = None
    apns_team_id: str | None = None
    apns_bundle_id: str = "ai.macrosentiment.ios"
    apns_sandbox: bool = False
    apns_device_tokens: tuple[str, ...] = ()
    apns_relay_url: str | None = None
    cooldown_s: float = 300.0
    roll_alert_days: int = 3
    timeout_s: float = 8.0
    enabled_kinds: tuple[str, ...] = ALERT_KINDS

    @property
    def telegram_configured(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_chat_id)

    @property
    def apns_direct_configured(self) -> bool:
        return bool(self.apns_key_path and self.apns_key_id and self.apns_team_id and self.apns_bundle_id)

    @property
    def apns_configured(self) -> bool:
        return self.apns_direct_configured or bool(self.apns_relay_url)

    @property
    def any_channel_configured(self) -> bool:
        return bool(self.webhook_urls or self.telegram_configured or self.apns_configured)

    @classmethod
    def from_env(cls, *, prefix: str = "MSA") -> AlertConfig:
        def _get(name: str, fallback_prefix: str = "MSA") -> str | None:
            v = os.environ.get(f"{prefix}_{name}")
            if v is None and prefix != fallback_prefix:
                v = os.environ.get(f"{fallback_prefix}_{name}")
            return v.strip() if v and v.strip() else None

        def _bool(name: str, default: bool) -> bool:
            raw = _get(name)
            return default if raw is None else raw.lower() in {"1", "true", "yes", "on"}

        def _float(name: str, default: float) -> float:
            raw = _get(name)
            try:
                return float(raw) if raw is not None else default
            except ValueError:
                return default

        def _int(name: str, default: int) -> int:
            raw = _get(name)
            try:
                return int(raw) if raw is not None else default
            except ValueError:
                return default

        urls_raw = _get("ALERT_WEBHOOK_URLS") or _get("ALERT_WEBHOOK_URL") or ""
        urls = tuple(u.strip() for u in urls_raw.split(",") if u.strip())
        toks_raw = _get("APNS_DEVICE_TOKENS") or ""
        toks = tuple(t.strip() for t in toks_raw.split(",") if t.strip())
        kinds_raw = _get("ALERT_KINDS")
        kinds = (
            tuple(k.strip().lower() for k in kinds_raw.split(",") if k.strip())
            if kinds_raw
            else ALERT_KINDS
        )
        key_path_raw = _get("APNS_KEY_PATH")
        return cls(
            enabled=_bool("ALERTS_ENABLED", True),
            webhook_urls=urls,
            webhook_secret=_get("ALERT_WEBHOOK_SECRET"),
            telegram_bot_token=_get("TELEGRAM_BOT_TOKEN"),
            telegram_chat_id=_get("TELEGRAM_CHAT_ID"),
            apns_key_path=Path(key_path_raw).expanduser() if key_path_raw else None,
            apns_key_id=_get("APNS_KEY_ID"),
            apns_team_id=_get("APNS_TEAM_ID"),
            apns_bundle_id=_get("APNS_BUNDLE_ID") or "ai.macrosentiment.ios",
            apns_sandbox=_bool("APNS_SANDBOX", False),
            apns_device_tokens=toks,
            apns_relay_url=_get("APNS_RELAY_URL"),
            cooldown_s=max(0.0, _float("ALERT_COOLDOWN_S", 300.0)),
            roll_alert_days=max(1, _int("ROLL_ALERT_DAYS", 3)),
            timeout_s=max(1.0, _float("ALERT_TIMEOUT_S", 8.0)),
            enabled_kinds=kinds,
        )


def _mask_url(url: str) -> str:
    try:
        p = urllib.parse.urlparse(url)
        host = p.hostname or "webhook"
        return f"{p.scheme}://{host}/…"
    except ValueError:
        return "webhook"


def _mask_token(tok: str) -> str:
    if len(tok) <= 8:
        return "***"
    return f"{tok[:4]}…{tok[-4:]}"


def format_webhook_payload(alert: Alert) -> dict[str, Any]:
    """Structured JSON payload compatible with custom webhooks, Slack (`text`), and Discord (`content`)."""
    emoji = _SEVERITY_EMOJI.get(alert.severity, "•")
    summary = f"{emoji} [{alert.severity.upper()}] {alert.title} — {alert.message}\nAction: {alert.resolved_action()}"
    return {
        "schema": "msa-alert.v1",
        "text": summary,
        "content": summary,
        "alert": alert.as_dict(),
    }


def format_telegram_payload(alert: Alert, chat_id: str) -> dict[str, Any]:
    """Telegram Bot API ``sendMessage`` payload with clean HTML formatting."""
    emoji = _SEVERITY_EMOJI.get(alert.severity, "•")

    def esc(s: str) -> str:
        return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    lines = [
        f"{emoji} <b>{esc(alert.title)}</b>",
        f"<code>{esc(alert.kind.upper())}</code> · <b>{esc(alert.severity.upper())}</b> · {esc(alert.source)}",
        esc(alert.message),
        f"<b>Action:</b> {esc(alert.resolved_action())}",
    ]
    return {
        "chat_id": chat_id,
        "text": "\n".join(lines),
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }


def format_apns_payload(alert: Alert) -> dict[str, Any]:
    """Apple Push Notification Service (APNs) JSON payload with actionable category & interruption level."""
    interruption = "time-sensitive" if alert.severity in ("critical", "warn") else "active"
    return {
        "aps": {
            "alert": {
                "title": alert.title,
                "subtitle": f"{alert.kind.replace('_', ' ').upper()} · {alert.severity.upper()}",
                "body": f"{alert.message} — {alert.resolved_action()}",
            },
            "sound": "default",
            "interruption-level": interruption,
            "category": f"MSA_{alert.kind.upper()}",
            "thread-id": f"msa-{alert.kind}",
        },
        "msa": alert.as_dict(),
    }


def _http_post_json(
    url: str,
    body: bytes,
    headers: dict[str, str],
    timeout_s: float,
) -> tuple[int, str]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return int(resp.status), resp.read().decode("utf-8", "replace")[:200]
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", "replace")[:200]
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 0, f"{type(exc).__name__}: {exc}"


HttpPostFn = Callable[[str, bytes, dict[str, str], float], tuple[int, str]]
ApnsSendFn = Callable[[str, str, bool, bytes, str, float], tuple[int, str]]


def _default_apns_http2_send(
    device_token: str,
    bundle_id: str,
    sandbox: bool,
    body: bytes,
    jwt_token: str,
    timeout_s: float,
) -> tuple[int, str]:
    """Send an APNs HTTP/2 push via ``curl --http2`` (no third-party Python HTTP/2 library needed)."""
    host = "api.sandbox.push.apple.com" if sandbox else "api.push.apple.com"
    url = f"https://{host}/3/device/{device_token}"
    cmd = [
        "curl",
        "--silent",
        "--show-error",
        "--http2",
        "--max-time",
        str(max(1, int(timeout_s))),
        "-w",
        "\n%{http_code}",
        "-H",
        f"authorization: bearer {jwt_token}",
        "-H",
        f"apns-topic: {bundle_id}",
        "-H",
        "apns-push-type: alert",
        "-H",
        "apns-priority: 10",
        "-H",
        "content-type: application/json",
        "-d",
        body.decode("utf-8"),
        url,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout_s + 2.0, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return 0, f"{type(exc).__name__}: {exc}"
    raw = proc.stdout.decode("utf-8", "replace")
    parts = raw.rsplit("\n", 1)
    code_s = parts[-1].strip() if parts else ""
    body_s = parts[0].strip() if len(parts) == 2 else ""
    try:
        code = int(code_s)
    except ValueError:
        return 0, proc.stderr.decode("utf-8", "replace").strip()[:200] or "curl failed"
    return code, body_s[:200]


class AlertDispatcher:
    """Multi-channel alert router with cooldown deduplication, APNs device registry, and async dispatch."""

    def __init__(
        self,
        config: AlertConfig,
        *,
        store: Any | None = None,
        source: str = "engine",
        http_post: HttpPostFn | None = None,
        apns_send: ApnsSendFn | None = None,
        jwt_builder: Callable[[Path, str, str], str] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.source = source
        self._http_post: HttpPostFn = http_post or _http_post_json
        self._apns_send: ApnsSendFn = apns_send or _default_apns_http2_send
        self._jwt_builder = jwt_builder or build_apns_jwt
        self._clock = clock or time.monotonic
        self._lock = threading.RLock()
        self._last_sent: dict[str, float] = {}
        self._history: deque[dict[str, Any]] = deque(maxlen=100)
        self._devices: dict[str, dict[str, Any]] = {}
        self._jwt_cache: tuple[float, str] | None = None
        self._sent_total = 0
        self._failed_total = 0
        self._deduped_total = 0

        if config.telegram_bot_token:
            install_token_redaction(config.telegram_bot_token)
        if config.webhook_secret:
            install_token_redaction(config.webhook_secret)

        for tok in config.apns_device_tokens:
            self._devices[tok] = {
                "device_token": tok,
                "bundle_id": config.apns_bundle_id,
                "sandbox": config.apns_sandbox,
                "device_name": "env",
                "enabled_kinds": list(ALERT_KINDS),
            }
        if store is not None and hasattr(store, "list_alert_devices"):
            try:
                for dev in store.list_alert_devices():
                    self._devices[dev["device_token"]] = dev
            except Exception:
                log.exception("failed to reload registered APNs devices from store")

    @classmethod
    def from_env(cls, *, store: Any | None = None, source: str = "engine", prefix: str = "MSA") -> AlertDispatcher:
        return cls(AlertConfig.from_env(prefix=prefix), store=store, source=source)

    # ---- APNs device registry ------------------------------------------------------------------
    def register_device(
        self,
        device_token: str,
        *,
        bundle_id: str | None = None,
        sandbox: bool | None = None,
        device_name: str = "",
        enabled_kinds: list[str] | None = None,
    ) -> dict[str, Any]:
        tok = device_token.strip().replace(" ", "").replace("<", "").replace(">", "")
        if not _TOKEN_HEX_RE.match(tok):
            raise ValueError("Invalid APNs device token (expected 32-256 hex characters).")
        rec = {
            "device_token": tok,
            "bundle_id": (bundle_id or self.config.apns_bundle_id).strip() or "ai.macrosentiment.ios",
            "sandbox": self.config.apns_sandbox if sandbox is None else bool(sandbox),
            "device_name": device_name.strip()[:80],
            "enabled_kinds": [k for k in (enabled_kinds or list(ALERT_KINDS)) if k in ALERT_KINDS],
        }
        with self._lock:
            self._devices[tok] = rec
        if self.store is not None and hasattr(self.store, "upsert_alert_device"):
            self.store.upsert_alert_device(
                tok,
                bundle_id=rec["bundle_id"],
                sandbox=rec["sandbox"],
                device_name=rec["device_name"],
                enabled_kinds=rec["enabled_kinds"],
            )
        return {**rec, "device_token": _mask_token(tok)}

    def unregister_device(self, device_token: str) -> bool:
        tok = device_token.strip()
        with self._lock:
            existed = self._devices.pop(tok, None) is not None
        if self.store is not None and hasattr(self.store, "remove_alert_device"):
            existed = self.store.remove_alert_device(tok) or existed
        return existed

    def device_count(self) -> int:
        with self._lock:
            return len(self._devices)

    # ---- Dispatch ------------------------------------------------------------------------------
    def _apns_jwt(self) -> str:
        now = self._clock()
        with self._lock:
            if self._jwt_cache is not None and now - self._jwt_cache[0] < 45 * 60:
                return self._jwt_cache[1]
        assert self.config.apns_key_path and self.config.apns_key_id and self.config.apns_team_id
        tok = self._jwt_builder(self.config.apns_key_path, self.config.apns_key_id, self.config.apns_team_id)
        with self._lock:
            self._jwt_cache = (now, tok)
        return tok

    def _deliver_all(self, alert: Alert) -> list[DeliveryOutcome]:
        outcomes: list[DeliveryOutcome] = []
        cfg = self.config

        # 1. Generic / Slack / Discord Webhooks
        if cfg.webhook_urls:
            body = json.dumps(format_webhook_payload(alert), separators=(",", ":"), default=str).encode("utf-8")
            headers = {
                "Content-Type": "application/json",
                "User-Agent": "MacroSentiment-Alert/3.2",
                "X-MSA-Alert-Kind": alert.kind,
                "X-MSA-Alert-Severity": alert.severity,
            }
            if cfg.webhook_secret:
                headers["X-MSA-Signature"] = sign_webhook_body(cfg.webhook_secret, body)
            for url in cfg.webhook_urls:
                code, err = self._http_post(url, body, headers, cfg.timeout_s)
                ok = 200 <= code < 300
                outcomes.append(
                    DeliveryOutcome(
                        "webhook", _mask_url(url), ok, code or None, None if ok else (err or f"HTTP {code}")
                    )
                )

        # 2. Telegram Bot API
        if cfg.telegram_configured and cfg.telegram_bot_token and cfg.telegram_chat_id:
            url = f"https://api.telegram.org/bot{cfg.telegram_bot_token}/sendMessage"
            body = json.dumps(
                format_telegram_payload(alert, cfg.telegram_chat_id), separators=(",", ":")
            ).encode("utf-8")
            code, err = self._http_post(url, body, {"Content-Type": "application/json"}, cfg.timeout_s)
            ok = 200 <= code < 300
            outcomes.append(
                DeliveryOutcome(
                    "telegram",
                    f"chat:{_mask_token(cfg.telegram_chat_id)}",
                    ok,
                    code or None,
                    None if ok else (err or f"HTTP {code}"),
                )
            )

        # 3. Apple Push Notification Service (APNs direct HTTP/2 or relay)
        with self._lock:
            devices = list(self._devices.values())
        if devices and cfg.apns_configured:
            apns_obj = format_apns_payload(alert)
            apns_body = json.dumps(apns_obj, separators=(",", ":"), default=str).encode("utf-8")
            if cfg.apns_relay_url:
                relay_body = json.dumps(
                    {
                        "devices": [
                            {"token": d["device_token"], "bundle_id": d["bundle_id"], "sandbox": d["sandbox"]}
                            for d in devices
                            if not d.get("enabled_kinds") or alert.kind in d["enabled_kinds"]
                        ],
                        "payload": apns_obj,
                    },
                    separators=(",", ":"),
                    default=str,
                ).encode("utf-8")
                code, err = self._http_post(
                    cfg.apns_relay_url, relay_body, {"Content-Type": "application/json"}, cfg.timeout_s
                )
                ok = 200 <= code < 300
                outcomes.append(
                    DeliveryOutcome(
                        "apns", _mask_url(cfg.apns_relay_url), ok, code or None, None if ok else (err or f"HTTP {code}")
                    )
                )
            elif cfg.apns_direct_configured:
                try:
                    jwt_tok = self._apns_jwt()
                except Exception as exc:
                    outcomes.append(DeliveryOutcome("apns", "apns-jwt", False, None, str(exc)))
                    jwt_tok = ""
                if jwt_tok:
                    for dev in devices:
                        kinds = dev.get("enabled_kinds") or []
                        if kinds and alert.kind not in kinds:
                            continue
                        code, err = self._apns_send(
                            dev["device_token"],
                            dev["bundle_id"],
                            bool(dev["sandbox"]),
                            apns_body,
                            jwt_tok,
                            cfg.timeout_s,
                        )
                        ok = 200 <= code < 300
                        outcomes.append(
                            DeliveryOutcome(
                                "apns",
                                _mask_token(dev["device_token"]),
                                ok,
                                code or None,
                                None if ok else (err or f"HTTP {code}"),
                            )
                        )

        with self._lock:
            for o in outcomes:
                if o.ok:
                    self._sent_total += 1
                else:
                    self._failed_total += 1
                    log.warning("alert delivery failed (%s -> %s): %s", o.channel, o.target, o.error)
            self._history.appendleft(
                {
                    "alert": alert.as_dict(),
                    "deliveries": [o.as_dict() for o in outcomes],
                }
            )
        return outcomes

    def dispatch(
        self,
        *,
        kind: str,
        severity: str,
        title: str,
        message: str,
        action: str = "",
        dedup_key: str | None = None,
        data: dict[str, Any] | None = None,
        wait: bool = False,
        force: bool = False,
    ) -> list[DeliveryOutcome]:
        """Route an alert to all configured channels. Returns outcomes when ``wait=True``, else ``[]``."""
        cfg = self.config
        if not cfg.enabled:
            return []
        if not force and kind not in cfg.enabled_kinds:
            return []

        key = dedup_key or f"{kind}:{title}"
        now = self._clock()
        with self._lock:
            if not force and cfg.cooldown_s > 0.0:
                prev = self._last_sent.get(key)
                if prev is not None and (now - prev) < cfg.cooldown_s:
                    self._deduped_total += 1
                    return []
            self._last_sent[key] = now

        alert = Alert(
            kind=kind,
            severity=severity,
            title=title,
            message=message,
            action=action,
            source=self.source,
            dedup_key=key,
            data=data or {},
        )

        # Even if no external transport is configured, record the alert in history so UI/API can inspect it.
        if not cfg.any_channel_configured:
            with self._lock:
                self._history.appendleft({"alert": alert.as_dict(), "deliveries": []})
            return []

        if wait:
            return self._deliver_all(alert)

        t = threading.Thread(target=self._deliver_all, args=(alert,), name=f"msa-alert-{kind}", daemon=True)
        t.start()
        return []

    def send_test(self, *, message: str = "End-to-end alert channel test from MacroSentiment α.") -> dict[str, Any]:
        outcomes = self.dispatch(
            kind="test",
            severity="info",
            title="MacroSentiment α · Test Alert",
            message=message,
            dedup_key=f"test:{uuid.uuid4().hex[:8]}",
            wait=True,
            force=True,
        )
        return {
            "ok": all(o.ok for o in outcomes) if outcomes else True,
            "channels_attempted": len(outcomes),
            "deliveries": [o.as_dict() for o in outcomes],
            "note": (
                "No external alert channels configured (set MSA_ALERT_WEBHOOK_URLS, MSA_TELEGRAM_BOT_TOKEN/"
                "MSA_TELEGRAM_CHAT_ID, or MSA_APNS_*)."
                if not outcomes
                else f"Dispatched to {len(outcomes)} target(s)."
            ),
        }

    def history(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._history)[: max(1, limit)]

    def status(self) -> dict[str, Any]:
        cfg = self.config
        with self._lock:
            devs = [
                {
                    "token": _mask_token(d["device_token"]),
                    "bundle_id": d["bundle_id"],
                    "sandbox": bool(d["sandbox"]),
                    "device_name": d.get("device_name", ""),
                }
                for d in self._devices.values()
            ]
            return {
                "enabled": cfg.enabled,
                "source": self.source,
                "cooldown_s": cfg.cooldown_s,
                "roll_alert_days": cfg.roll_alert_days,
                "enabled_kinds": list(cfg.enabled_kinds),
                "channels": {
                    "webhooks": {
                        "configured": bool(cfg.webhook_urls),
                        "count": len(cfg.webhook_urls),
                        "targets": [_mask_url(u) for u in cfg.webhook_urls],
                        "signed": bool(cfg.webhook_secret),
                    },
                    "telegram": {
                        "configured": cfg.telegram_configured,
                        "chat": _mask_token(cfg.telegram_chat_id) if cfg.telegram_chat_id else None,
                    },
                    "apns": {
                        "configured": cfg.apns_configured,
                        "mode": "relay" if cfg.apns_relay_url else ("direct" if cfg.apns_direct_configured else "none"),
                        "bundle_id": cfg.apns_bundle_id,
                        "sandbox": cfg.apns_sandbox,
                        "registered_devices": len(devs),
                        "devices": devs,
                    },
                },
                "stats": {
                    "sent": self._sent_total,
                    "failed": self._failed_total,
                    "deduped": self._deduped_total,
                    "recent_count": len(self._history),
                },
            }
