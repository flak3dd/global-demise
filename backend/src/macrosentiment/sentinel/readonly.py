"""Read-only access to the live engine: GET-only HTTP and ``mode=ro`` SQLite. Nothing here can write.

* :class:`EngineClient` only ever issues ``GET`` (enforced in :meth:`_get`; there is no other verb),
  every call has a timeout, and failures raise :class:`EngineUnavailable` for the caller to log.
* :func:`ro_connect` opens SQLite with a ``file:...?mode=ro`` URI, ``PRAGMA query_only=ON`` and a
  busy timeout, so a Sentinel read can neither write nor hold a write lock on the engine's files.
"""

from __future__ import annotations

import json
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


class EngineUnavailable(RuntimeError):
    pass


class ReadOnlyViolation(RuntimeError):
    pass


class EngineClient:
    ALLOWED_PATHS = ("/api/state", "/api/trades", "/api/events", "/api/history", "/api/health", "/api/outlook/")

    def __init__(self, base_url: str, timeout_s: float = 10.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s

    def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        if not any(path == p or (p.endswith("/") and path.startswith(p)) for p in self.ALLOWED_PATHS):
            raise ReadOnlyViolation(f"path not allowlisted: {path}")
        url = self.base_url + path + ("?" + urllib.parse.urlencode(params) if params else "")
        req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
        if req.get_method() != "GET":  # belt and braces: Sentinel has no other verb
            raise ReadOnlyViolation("only GET is permitted")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise EngineUnavailable(f"{path}: {type(exc).__name__}") from exc

    def state(self) -> dict[str, Any]:
        return self._get("/api/state")

    def trades(self, limit: int = 500) -> list[dict[str, Any]]:
        return self._get("/api/trades", {"limit": limit})

    def events(self, limit: int = 200) -> list[dict[str, Any]]:
        return self._get("/api/events", {"limit": limit})

    def history(self, root: str, limit: int = 5000) -> list[dict[str, Any]]:
        return self._get("/api/history", {"root": root, "limit": limit})


def ro_connect(path: Path | str, busy_ms: int = 5000) -> sqlite3.Connection:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(str(p))
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=busy_ms / 1000.0, check_same_thread=False)
    con.execute(f"PRAGMA busy_timeout={int(busy_ms)}")
    con.execute("PRAGMA query_only=ON")
    con.row_factory = sqlite3.Row
    return con


def ro_query(path: Path | str, sql: str, params: tuple[Any, ...] = (), busy_ms: int = 5000) -> list[sqlite3.Row]:
    """One short read; the connection is closed immediately so no snapshot is held against the engine."""
    if not sql.lstrip().upper().startswith(("SELECT", "WITH", "PRAGMA TABLE_INFO")):
        raise ReadOnlyViolation("only SELECT is permitted on engine databases")
    con = ro_connect(path, busy_ms)
    try:
        return list(con.execute(sql, params))
    finally:
        con.close()
