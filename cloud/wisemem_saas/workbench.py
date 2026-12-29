"""Interactive Model-Upgrade Workbench API (Codex P2-22).

Strictly separates:
- ``reverified`` (bool): computed solely by pure test-measured evidence predicate
  (``is_attempt_reverified_under_model`` requiring matching problem/evaluator/benchmark,
  files superset, all fixed cases passing, strictly newer ``measured.at`` & ``results_time``,
  and ZERO audit flags INCLUDING ``kept_without_fix``).
- ``review_status`` (``pending_review`` | ``acknowledged`` | ``archived``):
  human manual triage state persisted in ``workbench_reviews``.  Acknowledging or
  archiving an item NEVER marks it ``reverified``.
"""

from __future__ import annotations

import shlex
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from wisemem.analysis import _attempt_flags
from wisemem.core import ID_RE, SimError

from .auth import AuthContext, assert_org_match, require_role
from .db import Database, extract_recorded_model
from .http_utils import validate_repo_id
from .queries import is_attempt_reverified_under_model

router = APIRouter()

WORKBENCH_SCHEMA = "sim.upgrade_workbench.v1"
VALID_REVIEW_STATUSES = frozenset({"pending_review", "acknowledged", "archived"})


class ReviewUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo_id: str = Field(min_length=1, max_length=100)
    attempt_id: str = Field(min_length=1, max_length=64)
    target_model: str = Field(min_length=1, max_length=120)
    review_status: str
    note: str = Field(default="", max_length=600)


def _predict_template(problem: str, files: list[str], cases: list[str], target_model: str) -> str:
    argv = [
        "wisemem",
        "predict",
        "--problem",
        problem,
        "--what",
        f"<TODO: re-verify workaround under {target_model}>",
    ]
    for path in files:
        argv.extend(["--file", path])
    for case in cases:
        argv.extend(["--predict", case])
    return " ".join(shlex.quote(arg) for arg in argv)


@router.get("/api/orgs/{org}/upgrade-workbench")
def get_upgrade_workbench(
    org: str,
    request: Request,
    target_model: str = Query(min_length=1, max_length=120),
    repo_id: str | None = None,
    auth: AuthContext = Depends(require_role("read")),
) -> JSONResponse:
    assert_org_match(auth, org)
    clean_model = target_model.strip()
    if not clean_model or any(ord(c) < 32 for c in clean_model):
        raise HTTPException(status_code=400, detail="target_model must be a printable non-empty string")
    clean_repo = validate_repo_id(repo_id) if repo_id is not None else None

    db: Database = request.app.state.db
    rows = db.list_org_attempts(auth.org_id, repo_id=clean_repo)
    reviews = db.list_workbench_reviews(org_id=auth.org_id, target_model=clean_model, repo_id=clean_repo)

    # Group kept attempts by repository so reverification stays scoped to the same repo.
    kept_by_repo: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        att = row["attempt"]
        if att["measured"] is not None and att["decided"] is not None and att["decided"]["kept"]:
            kept_by_repo.setdefault(row["repo_id"], []).append(att)

    items: list[dict[str, Any]] = []
    for row in rows:
        att = row["attempt"]
        meas = att.get("measured")
        dec = att.get("decided")
        if meas is None or dec is None or not dec["kept"]:
            continue
        rec_model = extract_recorded_model(att)
        if not rec_model or rec_model == clean_model:
            continue

        r_id = row["repo_id"]
        reverified, reverified_by = is_attempt_reverified_under_model(
            att,
            kept_by_repo.get(r_id, []),
            clean_model,
        )
        review_row = reviews.get((r_id, att["id"]))
        review_status = review_row["review_status"] if review_row is not None else "pending_review"
        review_note = review_row["note"] if review_row is not None else ""
        review_updated_at = review_row["updated_at"] if review_row is not None else None

        fixed_cases = [m["id"] for m in meas["fixed"]]
        flags = _attempt_flags(meas, dec)
        items.append({
            "repo_id": r_id,
            "repo_full_name": row["repo_full_name"],
            "attempt_id": att["id"],
            "problem": att["problem"],
            "what": att["what"],
            "files": list(att["files"]),
            "recorded_model": rec_model,
            "target_model": clean_model,
            "fixed_cases": fixed_cases,
            "flags": flags,
            # Strictly test-measured status (NEVER mutated by manual review_status):
            "reverified": reverified,
            "reverified_by_attempt_id": reverified_by,
            # Strictly human triage state:
            "review_status": review_status,
            "review_note": review_note,
            "review_updated_at": review_updated_at,
            "reverify_command": (
                _predict_template(att["problem"], list(att["files"]), fixed_cases, clean_model)
                if fixed_cases
                else None
            ),
        })

    summary = {
        "total_cross_model_kept": len(items),
        "reverified_count": sum(1 for item in items if item["reverified"]),
        "needs_reverification_count": sum(1 for item in items if not item["reverified"]),
        "pending_review_count": sum(1 for item in items if item["review_status"] == "pending_review"),
        "acknowledged_count": sum(1 for item in items if item["review_status"] == "acknowledged"),
        "archived_count": sum(1 for item in items if item["review_status"] == "archived"),
    }

    return JSONResponse(
        status_code=200,
        content={
            "schema": WORKBENCH_SCHEMA,
            "org_id": auth.org_id,
            "org_slug": auth.org_slug,
            "target_model": clean_model,
            "repo_filter": clean_repo,
            "note": (
                "reverified is strictly test-measured (matching problem, evaluator, benchmark, files superset, "
                "all fixed cases passing, strictly newer timestamps, zero audit flags including kept_without_fix). "
                "review_status tracks human triage only and never changes reverified."
            ),
            "summary": summary,
            "items": items,
        },
    )


@router.post("/api/orgs/{org}/upgrade-workbench/reviews")
def upsert_workbench_review(
    org: str,
    body: ReviewUpdateRequest,
    request: Request,
    auth: AuthContext = Depends(require_role("write")),
) -> JSONResponse:
    assert_org_match(auth, org)
    clean_repo = validate_repo_id(body.repo_id)
    if not ID_RE.fullmatch(body.attempt_id):
        raise HTTPException(status_code=400, detail="invalid attempt_id")
    if body.review_status not in VALID_REVIEW_STATUSES:
        raise HTTPException(status_code=400, detail="review_status must be pending_review, acknowledged, or archived")
    clean_model = body.target_model.strip()
    if not clean_model or any(ord(c) < 32 for c in clean_model):
        raise HTTPException(status_code=400, detail="invalid target_model")

    db: Database = request.app.state.db
    try:
        saved = db.upsert_workbench_review(
            org_id=auth.org_id,
            repo_id=clean_repo,
            attempt_id=body.attempt_id,
            target_model=clean_model,
            review_status=body.review_status,
            note=body.note.strip(),
        )
    except SimError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    return JSONResponse(
        status_code=200,
        content={
            "org_id": auth.org_id,
            "repo_id": saved["repo_id"],
            "attempt_id": saved["attempt_id"],
            "target_model": saved["target_model"],
            "review_status": saved["review_status"],
            "note": saved["note"],
            "updated_at": saved["updated_at"],
            "warning": "Manual review state updated only; test-measured reverified status is unchanged.",
        },
    )
