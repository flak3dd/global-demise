"""``python -m macrosentiment`` — launch the v3.2 Commodities Edition server (defaults to the live paper feed)."""

from __future__ import annotations

import errno
import ipaddress
import logging
import os
import socket
import sys

import uvicorn

from macrosentiment import __init__ as _pkg  # noqa: F401
from macrosentiment.api.app import create_app
from macrosentiment.config import Settings
from macrosentiment.log_hygiene import install_token_redaction

log = logging.getLogger("macrosentiment")


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def port_in_use(host: str, port: int) -> bool:
    """True when ``host:port`` cannot be bound (another app instance is already serving there)."""
    fam = socket.AF_INET6 if ":" in host else socket.AF_INET
    probe = "127.0.0.1" if host in ("0.0.0.0", "localhost") else ("::1" if host == "::" else host)
    with socket.socket(fam, socket.SOCK_STREAM) as c:  # something already answering? (covers wildcard binds)
        c.settimeout(0.5)
        if c.connect_ex((probe, port)) == 0:
            return True
    with socket.socket(fam, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
        except OSError as exc:
            return exc.errno in (errno.EADDRINUSE, errno.EACCES)
    return False


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # CLI server runs live real-world paper trading by default unless MSA_FEED overrides it
    settings = Settings.from_env(default_feed="live")
    install_token_redaction(settings.api_token)  # token must never reach log files (uvicorn access log, ws ?token=)
    install_token_redaction(settings.barchart_api_key)
    install_token_redaction(settings.barchart_api_key)  # Barchart carries its key in the URL query string
    if not _is_loopback(settings.host) and settings.api_token is None:
        sys.exit(
            f"Refusing to bind {settings.host} without MSA_API_TOKEN: control endpoints "
            "(kill switch, breaker reset) would be unauthenticated on the network."
        )
    # Pre-flight: fail fast BEFORE the engine opens its SQLite files or starts warm-up threads. Previously a
    # second instance warmed up, failed to bind, then lingered holding DB handles ("database is locked").
    if port_in_use(settings.host, settings.port):
        sys.exit(
            f"Port {settings.port} on {settings.host} is already in use — another MacroSentiment instance is "
            f"probably running (open http://{settings.host}:{settings.port}). Stop it first, or set MSA_PORT."
        )
    try:
        uvicorn.run(create_app(settings), host=settings.host, port=settings.port, log_level="info")
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
        if code:
            # Startup failed after the lifespan ran (e.g. bind race). The lifespan already closed the DBs;
            # exit hard so non-daemon warm-up / CFR threads cannot keep the process alive.
            log.error("server startup failed (exit %s); exiting", code)
            logging.shutdown()
            os._exit(code)
        raise


if __name__ == "__main__":
    main()
