"""Per-tenant API-key authentication & RBAC for the Public Strategy Arm."""

from __future__ import annotations

import hmac
from dataclasses import dataclass
from typing import Literal

from fastapi import HTTPException

from macrosentiment.public_arm.store import PublicArmStore

Role = Literal["viewer", "author", "admin"]


@dataclass(frozen=True, slots=True)
class Principal:
    author_id: str
    handle: str
    display_name: str
    role: Role

    @property
    def is_authenticated(self) -> bool:
        return self.role in ("author", "admin")

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


ANONYMOUS_VIEWER = Principal(
    author_id="anonymous",
    handle="viewer",
    display_name="Anonymous Viewer",
    role="viewer",
)


def extract_bearer_or_api_key(authorization: str | None, x_api_key: str | None) -> str | None:
    """Extract credential from `Authorization: Bearer <token>` or `X-API-Key` header."""
    if authorization:
        parts = authorization.strip().split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
            return parts[1].strip()
    if x_api_key and x_api_key.strip():
        return x_api_key.strip()
    return None


def resolve_principal(
    store: PublicArmStore,
    *,
    authorization: str | None,
    x_api_key: str | None,
    admin_token: str | None = None,
) -> Principal:
    """Resolve request headers into a Principal.

    - Missing credentials → ``ANONYMOUS_VIEWER`` (read-only access to public endpoints).
    - Invalid/unknown credentials → ``401 Unauthorized`` (never silently downgrade invalid tokens).
    - Matching ``admin_token`` → built-in ``system`` admin principal.
    - Matching author API key → that author's principal.
    """
    token = extract_bearer_or_api_key(authorization, x_api_key)
    if token is None:
        return ANONYMOUS_VIEWER

    if admin_token and hmac.compare_digest(token, admin_token):
        return Principal(
            author_id="system",
            handle="macrosentiment",
            display_name="Platform Admin",
            role="admin",
        )

    rec = store.authenticate_key(token)
    if rec is None:
        raise HTTPException(status_code=401, detail="Invalid or revoked Public Arm API key")
    role: Role = "admin" if rec["role"] == "admin" else "author"
    return Principal(
        author_id=rec["author_id"],
        handle=rec["handle"],
        display_name=rec["display_name"],
        role=role,
    )


def require_author(principal: Principal) -> Principal:
    if not principal.is_authenticated:
        raise HTTPException(
            status_code=401,
            detail="Author API key required (supply Authorization: Bearer <key> or X-API-Key)",
        )
    return principal


def require_admin(principal: Principal) -> Principal:
    if not principal.is_admin:
        raise HTTPException(status_code=403, detail="Admin privileges required")
    return principal


def assert_owner_or_admin(principal: Principal, owner_id: str) -> None:
    require_author(principal)
    if not principal.is_admin and principal.author_id != owner_id:
        raise HTTPException(
            status_code=403,
            detail="Forbidden: only the strategy owner or a platform admin may modify this strategy",
        )
