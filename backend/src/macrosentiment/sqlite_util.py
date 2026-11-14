"""Shared SQLite connection policy: WAL, a generous busy timeout, and retry on ``database is locked``.

Two app processes (or two connections in one process) on the same file used to fail with
``sqlite3.OperationalError: database is locked`` because writers gave up after SQLite's default
5 s and one connection kept a write transaction open. Every connection now waits up to
``BUSY_TIMEOUT_MS`` for the lock, and short write blocks can be retried with :func:`retry_locked`.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

log = logging.getLogger(__name__)

BUSY_TIMEOUT_MS = 15_000
T = TypeVar("T")


def connect(path: Path | str) -> sqlite3.Connection:
    """Open a thread-shareable connection with WAL + busy_timeout (parents created on demand)."""
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), check_same_thread=False, timeout=BUSY_TIMEOUT_MS / 1000.0)
    db.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    retry_locked(lambda: db.execute("PRAGMA journal_mode=WAL"))
    db.execute("PRAGMA synchronous=NORMAL")
    return db


def is_locked(exc: BaseException) -> bool:
    return isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc).lower()


def retry_locked(fn: Callable[[], T], attempts: int = 5, base_delay_s: float = 0.2) -> T:
    """Run ``fn``; on ``database is locked`` back off and retry (``attempts`` total tries)."""
    for i in range(attempts):
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            if not is_locked(exc) or i == attempts - 1:
                raise
            delay = base_delay_s * (2**i)
            log.info("sqlite busy (%s); retry %d/%d in %.1fs", exc, i + 1, attempts - 1, delay)
            time.sleep(delay)
    raise RuntimeError("unreachable")  # pragma: no cover
