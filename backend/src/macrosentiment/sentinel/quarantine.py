"""Read≠Act quarantine (hardening #2).

Anything that leaves the engine or an external source is projected into a FIXED schema of finite
numbers and short categorical tokens before it reaches the Archivist, Analyst or Laboratory.
Free text (news, headlines, event messages, labels, URLs in payloads) is dropped, and a value that
should be numeric but arrives as text is REJECTED rather than coerced, so no prose can ever flow
into a component whose output could influence a recommendation.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any

TOKEN_RE = re.compile(r"^[A-Za-z0-9_:.+\-]{1,40}$")


class SchemaViolation(ValueError):
    pass


def num(v: Any, *, field: str = "value", allow_none: bool = False) -> float | None:
    """Strict numeric: int/float (not bool, not str), finite. Text is rejected, never parsed."""
    if v is None and allow_none:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise SchemaViolation(f"{field}: expected number, got {type(v).__name__}")
    f = float(v)
    if not math.isfinite(f):
        raise SchemaViolation(f"{field}: non-finite")
    return f


def token(v: Any, *, field: str = "token", allow_none: bool = True) -> str | None:
    """Short categorical identifier (e.g. 'anxiety', 'CLF27'); anything prose-like is rejected."""
    if v is None and allow_none:
        return None
    if not isinstance(v, str) or not TOKEN_RE.match(v):
        raise SchemaViolation(f"{field}: not a categorical token")
    return v


def flag(v: Any, *, field: str = "flag") -> int | None:
    if v is None:
        return None
    if not isinstance(v, bool):
        raise SchemaViolation(f"{field}: expected bool")
    return int(v)


def project(record: Mapping[str, Any], schema: Mapping[str, str], *, strict: bool = True) -> dict[str, Any]:
    """Project ``record`` onto ``schema`` ({field: 'num'|'num?'|'tok'|'flag'}); unknown keys are dropped.

    strict=True: a type mismatch raises SchemaViolation. strict=False: the offending field becomes None
    (used for best-effort telemetry where one bad field must not lose the whole observation).
    """
    out: dict[str, Any] = {}
    for key, kind in schema.items():
        v = record.get(key)
        try:
            if kind == "num":
                out[key] = num(v, field=key, allow_none=False)
            elif kind == "num?":
                out[key] = num(v, field=key, allow_none=True)
            elif kind == "tok":
                out[key] = token(v, field=key)
            elif kind == "flag":
                out[key] = flag(v, field=key)
            else:  # pragma: no cover - programming error
                raise KeyError(kind)
        except SchemaViolation:
            if strict:
                raise
            out[key] = None
    return out


# ---- external reference rows (Referencer) -------------------------------------------------------
EXTERNAL_REF_SCHEMA = {"source": "tok", "kind": "tok", "root": "tok", "metric": "tok", "value": "num"}
REF_KINDS = {"peer", "etf", "index", "cot", "vol", "engine"}


def parse_external_ref(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Fixed numeric schema for any external datum; raises on text values or unknown kind."""
    if not isinstance(raw, Mapping):
        raise SchemaViolation("external ref must be a mapping")
    rec = project(raw, EXTERNAL_REF_SCHEMA, strict=True)
    if rec["kind"] not in REF_KINDS:
        raise SchemaViolation("kind not in fixed set")
    if rec["source"] is None or rec["metric"] is None:
        raise SchemaViolation("source/metric required")
    return rec


# ---- provider health strings -> categorical status ---------------------------------------------
def provider_status(text: Any) -> str:
    """Map the engine's provider_health string to a fixed status; the string itself is discarded."""
    if not isinstance(text, str):
        return "unknown"
    t = text.strip().lower()
    for key in ("ok", "degraded", "stale", "error", "down"):
        if t.startswith(key):
            return key
    if "fail" in t or "exception" in t:
        return "error"
    return "unknown"
