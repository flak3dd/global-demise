"""Keep the API token out of log files.

Installs a ``LogRecordFactory`` wrapper (applies to every logger, including uvicorn's access log, regardless of
which handlers are attached later) that replaces the exact token value - and any ``token=``/``api_key=`` query
value - with ``***`` in the message and its %-args. It never changes or reads the token for any other purpose.
"""

from __future__ import annotations

import logging
import re
from typing import Any

MASK = "***"
_QUERY_RE = re.compile(r"(?i)([?&](?:token|api_key|apikey|key)=)[^&\s\"'#]+")
_HEADER_RE = re.compile(r"(?i)(x-api-key['\"]?\s*[:=]\s*['\"]?)[^\s'\",;]+")

_installed_for: set[str] = set()
_orig_factory = logging.getLogRecordFactory()


def redact(text: str, secrets: set[str] | frozenset[str] = frozenset()) -> str:
    for s in secrets:
        if s and len(s) >= 6:
            text = text.replace(s, MASK)
    text = _QUERY_RE.sub(lambda m: m.group(1) + MASK, text)
    return _HEADER_RE.sub(lambda m: m.group(1) + MASK, text)


def _clean(v: Any) -> Any:
    return redact(v, _installed_for) if isinstance(v, str) else v


def install_token_redaction(token: str | None) -> None:
    """Idempotently mask ``token`` (and token-like query/header values) in all subsequently created log records."""
    if token:
        _installed_for.add(token)
    if getattr(logging.getLogRecordFactory(), "_msa_redacting", False):
        return
    base = logging.getLogRecordFactory()

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        rec = base(*args, **kwargs)
        if isinstance(rec.msg, str):
            rec.msg = _clean(rec.msg)
        if isinstance(rec.args, tuple):
            rec.args = tuple(_clean(a) for a in rec.args)
        elif isinstance(rec.args, dict):
            rec.args = {k: _clean(v) for k, v in rec.args.items()}
        return rec

    factory._msa_redacting = True  # type: ignore[attr-defined]
    logging.setLogRecordFactory(factory)
