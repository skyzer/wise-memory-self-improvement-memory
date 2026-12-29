"""Shared HTTP security helpers (strict bounded body reading, repo ID validation)."""

from __future__ import annotations

import re

from fastapi import HTTPException, Request

REPO_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


def validate_repo_id(repo_id: str) -> str:
    if (
        not isinstance(repo_id, str)
        or not REPO_ID_RE.fullmatch(repo_id)
        or repo_id in (".", "..")
        or ".." in repo_id
    ):
        raise HTTPException(status_code=400, detail="invalid repo_id")
    return repo_id


async def read_bounded_body(request: Request, *, max_bytes: int) -> bytes:
    """Read raw HTTP body bytes incrementally, aborting with 413 if exceeding ``max_bytes``."""

    cl_raw = request.headers.get("content-length")
    if cl_raw is not None:
        try:
            declared = int(cl_raw)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid Content-Length header") from exc
        if declared < 0 or declared > max_bytes:
            raise HTTPException(status_code=413, detail=f"request body exceeds {max_bytes} bytes")

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(status_code=413, detail=f"request body exceeds {max_bytes} bytes")
        chunks.append(chunk)
    return b"".join(chunks)
