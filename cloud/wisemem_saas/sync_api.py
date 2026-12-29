"""Multi-tenant Sync-Compatible Attempt API & Cross-Repo Team Queries.

Exact wire-protocol compatibility with ``wisemem_agent.sync.sync_store``:
- ``GET /v1/repos/{repo_id}/attempts``
- ``GET /v1/repos/{repo_id}/v1/attempts`` (direct target for ``wisemem-agent sync --remote https://.../v1/repos/<repo>``)
- ``GET /v1/attempts`` (scoped to ``?repo=<repo_id>`` or org's default repository)
- Matching ``GET .../attempts/{attempt_id}`` and ``PUT .../attempts/{attempt_id}``
- Cross-repo team queries: ``GET /v1/orgs/{org}/why`` and ``GET /v1/orgs/{org}/dead-ends``
"""

from __future__ import annotations

import json
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from wisemem.core import ID_RE, MAX_ATTEMPT_BYTES, PROBLEM_RE, SimError, repository_path

from .auth import AuthContext, assert_org_match, require_role
from .db import (
    AttemptConflictError,
    Database,
    PreconditionFailedError,
    QuotaExceededError,
)
from .http_utils import read_bounded_body, validate_repo_id
from .queries import (
    is_dropped_trap_resolved,
    store_snapshot_etag,
    strict_json_loads,
    why_over_attempts,
)

router = APIRouter()

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
DEFAULT_PAGE_LIMIT = 100
MAX_PAGE_LIMIT = 500
MAX_PAGE_BYTES = 4 * 1024 * 1024


def _resolve_repo(db: Database, auth: AuthContext, repo_id: str | None) -> dict[str, Any]:
    if repo_id is not None:
        clean_id = validate_repo_id(repo_id)
        repo = db.get_repo(auth.org_id, clean_id)
        if repo is None:
            raise HTTPException(status_code=404, detail=f"repository {clean_id!r} not found")
        return repo
    repo = db.get_default_repo(auth.org_id)
    if repo is None:
        raise HTTPException(
            status_code=400,
            detail="no default repository configured for org; specify ?repo=<repo_id> or use /v1/repos/<repo_id>",
        )
    return repo


def _list_attempts_impl(
    request: Request,
    auth: AuthContext,
    repo_id: str | None,
    *,
    limit: int,
    offset: int | None,
    after: str | None,
    snapshot: str | None,
    problem: str | None,
    decision: str | None,
) -> JSONResponse:
    db: Database = request.app.state.db
    repo = _resolve_repo(db, auth, repo_id)

    if after is not None and offset is not None:
        return JSONResponse(status_code=400, content={"error": "cannot combine 'after' cursor and 'offset'"})
    if after is not None and not ID_RE.fullmatch(after):
        return JSONResponse(status_code=400, content={"error": "invalid 'after' attempt id cursor"})
    if limit < 1 or limit > MAX_PAGE_LIMIT:
        return JSONResponse(status_code=400, content={"error": f"limit must be 1..{MAX_PAGE_LIMIT}"})
    eff_offset = 0 if offset is None else offset
    if eff_offset < 0:
        return JSONResponse(status_code=400, content={"error": "offset must be >= 0"})
    if decision is not None and decision not in ("kept", "dropped", "unmeasured"):
        return JSONResponse(status_code=400, content={"error": "decision must be kept, dropped or unmeasured"})

    page = db.list_attempts_page(
        auth.org_id,
        repo["repo_id"],
        limit=limit,
        offset=eff_offset,
        after=after,
        snapshot=snapshot,
        problem=problem,
        decision=decision,
        max_page_bytes=MAX_PAGE_BYTES,
    )
    if page["snapshot_mismatch"]:
        return JSONResponse(
            status_code=409,
            content={
                "error": "store snapshot changed during pagination; restart from first page",
                "store_etag": page["store_etag"],
            },
        )

    return JSONResponse(
        status_code=200,
        content={
            "attempts": page["attempts"],
            "total": page["total"],
            "limit": page["limit"],
            "offset": page["offset"],
            "has_more": page["has_more"],
            "next_offset": page["next_offset"],
            "next_cursor": page["next_cursor"],
            "store_etag": page["store_etag"],
        },
    )


def _get_attempt_impl(request: Request, auth: AuthContext, repo_id: str | None, attempt_id: str) -> JSONResponse:
    if not ID_RE.fullmatch(attempt_id):
        return JSONResponse(status_code=400, content={"error": "invalid attempt id"})
    db: Database = request.app.state.db
    repo = _resolve_repo(db, auth, repo_id)
    found = db.get_attempt(auth.org_id, repo["repo_id"], attempt_id)
    if found is None:
        return JSONResponse(status_code=404, content={"error": f"no attempt {attempt_id}"})
    return JSONResponse(
        status_code=200,
        content={"attempt": found["attempt"], "etag": found["etag"]},
        headers={"ETag": f'"{found["etag"]}"'},
    )


async def _put_attempt_impl(request: Request, auth: AuthContext, repo_id: str | None, attempt_id: str) -> JSONResponse:
    if not ID_RE.fullmatch(attempt_id):
        return JSONResponse(status_code=400, content={"error": "invalid attempt id"})
    db: Database = request.app.state.db
    repo = await run_in_threadpool(_resolve_repo, db, auth, repo_id)

    ctype = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if ctype != "application/json":
        return JSONResponse(status_code=415, content={"error": "Content-Type must be application/json"})

    raw = await read_bounded_body(request, max_bytes=MAX_ATTEMPT_BYTES)
    try:
        body = strict_json_loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        return JSONResponse(status_code=400, content={"error": f"invalid JSON: {exc}"})

    if not isinstance(body, dict) or body.get("id") != attempt_id:
        return JSONResponse(status_code=400, content={"error": "attempt JSON 'id' must match URL path id"})

    raw_inm = request.headers.get("if-none-match")
    raw_im = request.headers.get("if-match")
    if raw_inm is not None and raw_im is not None:
        return JSONResponse(status_code=400, content={"error": "cannot combine If-Match and If-None-Match"})

    expected_sha: str | None = None
    allow_create = True
    if raw_inm is not None:
        if raw_inm.strip() != "*":
            return JSONResponse(status_code=400, content={"error": "only If-None-Match: * is supported"})
        expected_sha = ""
    elif raw_im is not None:
        cand = raw_im.strip()
        if cand.startswith("W/"):
            return JSONResponse(status_code=400, content={"error": "weak ETags are not supported in If-Match"})
        stripped = cand[1:-1] if len(cand) >= 2 and cand[0] == '"' and cand[-1] == '"' else cand
        if not _SHA256_RE.fullmatch(stripped):
            return JSONResponse(status_code=400, content={"error": "If-Match must contain a 64-hex-character SHA-256 ETag"})
        expected_sha = stripped
        allow_create = False

    max_attempts = request.app.state.config.max_attempts_per_repo
    try:
        result = await run_in_threadpool(
            db.upsert_attempt_cas,
            org_id=auth.org_id,
            repo_id=repo["repo_id"],
            attempt=body,
            expected_sha256=expected_sha,
            allow_create=allow_create,
            max_attempts=max_attempts,
        )
    except PreconditionFailedError as exc:
        return JSONResponse(status_code=412, content={"error": str(exc)})
    except AttemptConflictError as exc:
        return JSONResponse(status_code=409, content={"error": str(exc)})
    except QuotaExceededError as exc:
        return JSONResponse(status_code=400, content={"error": str(exc)})
    except SimError as exc:
        return JSONResponse(status_code=400, content={"error": str(exc)})

    status_code = 201 if result["status"] == "created" else 200
    return JSONResponse(status_code=status_code, content=result, headers={"ETag": f'"{result["etag"]}"'})


# -- Repo-scoped endpoints (/v1/repos/{repo_id}/attempts) ---------------------


@router.get("/v1/repos/{repo_id}/attempts")
def list_repo_attempts(
    repo_id: str,
    request: Request,
    auth: AuthContext = Depends(require_role("read")),
    limit: int = DEFAULT_PAGE_LIMIT,
    offset: int | None = None,
    after: str | None = None,
    snapshot: str | None = None,
    problem: str | None = None,
    decision: str | None = None,
) -> JSONResponse:
    return _list_attempts_impl(
        request, auth, repo_id,
        limit=limit, offset=offset, after=after, snapshot=snapshot, problem=problem, decision=decision,
    )


@router.get("/v1/repos/{repo_id}/attempts/{attempt_id}")
def get_repo_attempt(
    repo_id: str,
    attempt_id: str,
    request: Request,
    auth: AuthContext = Depends(require_role("read")),
) -> JSONResponse:
    return _get_attempt_impl(request, auth, repo_id, attempt_id)


@router.put("/v1/repos/{repo_id}/attempts/{attempt_id}")
async def put_repo_attempt(
    repo_id: str,
    attempt_id: str,
    request: Request,
    auth: AuthContext = Depends(require_role("write")),
) -> JSONResponse:
    return await _put_attempt_impl(request, auth, repo_id, attempt_id)


# -- Direct wisemem-agent sync aliases (/v1/repos/{repo_id}/v1/attempts) ------
# Supports `wisemem-agent sync --remote https://api.wisemem.ai/v1/repos/<repo>`


@router.get("/v1/repos/{repo_id}/v1/attempts")
def list_repo_attempts_sync_alias(
    repo_id: str,
    request: Request,
    auth: AuthContext = Depends(require_role("read")),
    limit: int = DEFAULT_PAGE_LIMIT,
    offset: int | None = None,
    after: str | None = None,
    snapshot: str | None = None,
    problem: str | None = None,
    decision: str | None = None,
) -> JSONResponse:
    return _list_attempts_impl(
        request, auth, repo_id,
        limit=limit, offset=offset, after=after, snapshot=snapshot, problem=problem, decision=decision,
    )


@router.get("/v1/repos/{repo_id}/v1/attempts/{attempt_id}")
def get_repo_attempt_sync_alias(
    repo_id: str,
    attempt_id: str,
    request: Request,
    auth: AuthContext = Depends(require_role("read")),
) -> JSONResponse:
    return _get_attempt_impl(request, auth, repo_id, attempt_id)


@router.put("/v1/repos/{repo_id}/v1/attempts/{attempt_id}")
async def put_repo_attempt_sync_alias(
    repo_id: str,
    attempt_id: str,
    request: Request,
    auth: AuthContext = Depends(require_role("write")),
) -> JSONResponse:
    return await _put_attempt_impl(request, auth, repo_id, attempt_id)


# -- Default-repo / ?repo= sync endpoints (/v1/attempts) ----------------------


@router.get("/v1/attempts")
def list_default_attempts(
    request: Request,
    auth: AuthContext = Depends(require_role("read")),
    repo: str | None = None,
    limit: int = DEFAULT_PAGE_LIMIT,
    offset: int | None = None,
    after: str | None = None,
    snapshot: str | None = None,
    problem: str | None = None,
    decision: str | None = None,
) -> JSONResponse:
    return _list_attempts_impl(
        request, auth, repo,
        limit=limit, offset=offset, after=after, snapshot=snapshot, problem=problem, decision=decision,
    )


@router.get("/v1/attempts/{attempt_id}")
def get_default_attempt(
    attempt_id: str,
    request: Request,
    auth: AuthContext = Depends(require_role("read")),
    repo: str | None = None,
) -> JSONResponse:
    return _get_attempt_impl(request, auth, repo, attempt_id)


@router.put("/v1/attempts/{attempt_id}")
async def put_default_attempt(
    attempt_id: str,
    request: Request,
    auth: AuthContext = Depends(require_role("write")),
    repo: str | None = None,
) -> JSONResponse:
    return await _put_attempt_impl(request, auth, repo, attempt_id)


# -- Cross-repo org-level team queries ----------------------------------------


@router.get("/v1/orgs/{org}/why")
def org_why(
    org: str,
    request: Request,
    auth: AuthContext = Depends(require_role("read")),
    file: list[str] = Query(default=[]),
    case: list[str] = Query(default=[]),
    problem: str | None = None,
    repo_id: str | None = None,
) -> JSONResponse:
    assert_org_match(auth, org)
    db: Database = request.app.state.db
    clean_repo = validate_repo_id(repo_id) if repo_id is not None else None
    rows = db.list_org_attempts(auth.org_id, repo_id=clean_repo)
    try:
        report = why_over_attempts(
            rows,
            files=file,
            cases=case,
            problem=problem,
            include_repo_meta=True,
        )
    except SimError as exc:
        return JSONResponse(status_code=400, content={"error": str(exc)})
    report["org_id"] = auth.org_id
    report["org_slug"] = auth.org_slug
    return JSONResponse(status_code=200, content=report)


@router.get("/v1/orgs/{org}/dead-ends")
def org_dead_ends(
    org: str,
    request: Request,
    auth: AuthContext = Depends(require_role("read")),
    repo_id: str | None = None,
    problem: str | None = None,
    file: list[str] = Query(default=[]),
    include_resolved: bool = True,
) -> JSONResponse:
    assert_org_match(auth, org)
    db: Database = request.app.state.db
    clean_repo = validate_repo_id(repo_id) if repo_id is not None else None
    if problem is not None and not PROBLEM_RE.fullmatch(problem):
        return JSONResponse(status_code=400, content={"error": "invalid problem slug"})
    try:
        file_filter = {repository_path(p) for p in file}
    except SimError as exc:
        return JSONResponse(status_code=400, content={"error": str(exc)})
    rows = db.list_org_attempts(auth.org_id, repo_id=clean_repo)

    # Group kept attempts per repo so resolution checks stay scoped to the same repository.
    kept_by_repo: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        att = row["attempt"]
        if att["measured"] is not None and att["decided"] is not None and att["decided"]["kept"]:
            kept_by_repo.setdefault(row["repo_id"], []).append(att)

    items: list[dict[str, Any]] = []
    for row in rows:
        att = row["attempt"]
        dec = att.get("decided")
        meas = att.get("measured")
        if dec is None or dec["kept"] or meas is None:
            continue
        if problem is not None and att["problem"] != problem:
            continue
        if file_filter and not (set(att["files"]) & file_filter):
            continue
        resolved, resolved_by = is_dropped_trap_resolved(att, kept_by_repo.get(row["repo_id"], []))
        if resolved and not include_resolved:
            continue
        items.append({
            "repo_id": row["repo_id"],
            "repo_full_name": row["repo_full_name"],
            "attempt_id": att["id"],
            "problem": att["problem"],
            "what": att["what"],
            "files": list(att["files"]),
            "predicted": list(att["predicted"]),
            "regressed": list(meas["regressed"]),
            "missed": list(meas["missed"]),
            "note": dec["note"],
            "decided_at": dec["at"],
            "resolved": resolved,
            "resolved_by_attempt_id": resolved_by,
        })

    return JSONResponse(
        status_code=200,
        content={
            "schema": "sim.dead_ends.v1",
            "org_id": auth.org_id,
            "org_slug": auth.org_slug,
            "count": len(items),
            "unresolved_count": sum(1 for item in items if not item["resolved"]),
            "dead_ends": items,
        },
    )
