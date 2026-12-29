"""Bearer API key authentication, role enforcement, and strict tenant isolation."""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
from typing import Callable

from fastapi import HTTPException, Request

from .db import Database, utc_now

ROLE_RANK: dict[str, int] = {"read": 1, "write": 2, "admin": 3}
_DUMMY_HASH = "0" * 64


@dataclasses.dataclass(frozen=True)
class AuthContext:
    org_id: str
    org_slug: str
    plan: str
    role: str
    key_id: str


def hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def authenticate_bearer(request: Request, db: Database, *, min_role: str = "read") -> AuthContext:
    """Derive ``(org_id, role, key_id)`` exclusively from authenticated Bearer token."""

    if min_role not in ROLE_RANK:
        raise ValueError(f"invalid min_role {min_role!r}")

    auth_header = request.headers.get("authorization") or ""
    if not auth_header.startswith("Bearer "):
        raise HTTPException(
            status_code=401,
            detail="missing Bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token = auth_header[7:].strip()
    if not token:
        raise HTTPException(
            status_code=401,
            detail="empty Bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    presented_hash = hash_api_key(token)
    record = db.lookup_api_key_by_hash(presented_hash)
    if record is None:
        hmac.compare_digest(presented_hash, _DUMMY_HASH)
        raise HTTPException(
            status_code=401,
            detail="invalid Bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not hmac.compare_digest(record["key_hash"], presented_hash):
        raise HTTPException(
            status_code=401,
            detail="invalid Bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if record["revoked_at"] is not None:
        raise HTTPException(
            status_code=401,
            detail="API key has been revoked",
            headers={"WWW-Authenticate": "Bearer"},
        )

    expires_at = record["expires_at"]
    if expires_at is not None and str(expires_at) <= utc_now():
        raise HTTPException(
            status_code=401,
            detail="API key has expired",
            headers={"WWW-Authenticate": "Bearer"},
        )

    role = record["role"]
    if ROLE_RANK.get(role, 0) < ROLE_RANK[min_role]:
        raise HTTPException(
            status_code=403,
            detail=f"role {min_role!r} required; key has role {role!r}",
        )

    return AuthContext(
        org_id=record["org_id"],
        org_slug=record["org_slug"],
        plan=record["org_plan"],
        role=role,
        key_id=record["id"],
    )


def assert_org_match(auth: AuthContext, org_ref: str) -> None:
    """Block any cross-tenant path parameter referencing another organization."""

    if org_ref != auth.org_id and org_ref != auth.org_slug:
        raise HTTPException(status_code=403, detail="cross-tenant organization access denied")


def require_role(min_role: str = "read") -> Callable[[Request], AuthContext]:
    def dependency(request: Request) -> AuthContext:
        db: Database = request.app.state.db
        return authenticate_bearer(request, db, min_role=min_role)

    return dependency
