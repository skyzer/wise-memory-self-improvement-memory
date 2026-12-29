"""GitHub App "Wise Check" webhook receiver and PR comment updater.

Security guardrails (Codex P0-03, P1-20, P2-25):
- Reads bounded raw body (<= 1 MiB) BEFORE JSON parsing.
- Constant-time HMAC-SHA256 verification of ``X-Hub-Signature-256``.
- Durable replay/dedup inbox in ``webhook_deliveries`` persisted BEFORE side effects.
- Strict repository binding on ``(installation_id, github_repo_id, org_id, pr_base_repo_id)``.
- Confidentiality guard: public repos NEVER receive PR comments unless explicitly
  opted in via ``repos.public_pr_comments_enabled``.  When enabled, public repos
  ALWAYS emit ``aggregate`` counts only (NEVER raw notes, case IDs, prompts, or
  private file paths).  Detailed mode is allowed ONLY on explicitly opted-in private repos.
- Honest heading: ``Wise Memory — Recorded Experiment History``.
- Fixed-origin GitHub API client (``https://api.github.com`` only; never follows URLs
  from webhook payloads), paginating up to 3,000 PR files with explicit truncation notice,
  updating ONLY the stored bot comment ID in ``github_pr_comments``.
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import re
import time
from typing import Any, Mapping, Protocol

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from wisemem.analysis import _bound_markdown, _md_code, _md_escape

from .db import Database
from .http_utils import read_bounded_body
from .queries import has_any_audit_flag, strict_json_loads

router = APIRouter()

MAX_WEBHOOK_BYTES = 1024 * 1024
MAX_PR_FILES = 3000
PR_FILES_PER_PAGE = 100
MAX_PR_FILE_PAGES = MAX_PR_FILES // PR_FILES_PER_PAGE

_GH_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
_GH_REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_PR_ACTIONS = frozenset({"opened", "synchronize", "reopened"})
MAX_COMMENT_LIST_PAGES = 50
MAX_COMMENT_TAIL_PAGES = 20
PR_COMMENT_LEASE_WAIT_SECONDS = 5.0
PR_COMMENT_LEASE_POLL_SECONDS = 0.05
_LINK_LAST_PAGE_RE = re.compile(r'<[^>]*[?&]page=(\d+)(?:&[^>]*)?>;\s*rel="last"')


def _parse_last_page_from_link(link_header: str | None) -> int | None:
    if not link_header:
        return None
    m = _LINK_LAST_PAGE_RE.search(link_header)
    if not m:
        return None
    try:
        val = int(m.group(1))
    except ValueError:
        return None
    return val if val >= 1 else None


def pr_comment_marker(org_id: str) -> str:
    return f"<!-- wisemem-check:org={org_id} -->"


def _find_existing_bot_comment(comments: list[dict[str, Any]], marker: str) -> int | None:
    """Return comment ID of an existing bot/app-owned Wise Memory comment matching ``marker``."""

    for item in comments:
        if not isinstance(item, Mapping):
            continue
        cid = item.get("id")
        body = item.get("body")
        if type(cid) is not int or cid < 1 or not isinstance(body, str) or marker not in body:
            continue
        user = item.get("user")
        is_bot_user = isinstance(user, Mapping) and user.get("type") == "Bot"
        via_app = bool(item.get("performed_via_github_app"))
        if is_bot_user or via_app:
            return cid
    return None


def _validate_owner_repo_pair(full_name: str) -> tuple[str, str]:
    parts = full_name.split("/")
    if len(parts) != 2:
        raise ValueError(f"invalid repository full_name {full_name!r}")
    owner, name = parts
    if (
        not _GH_OWNER_RE.fullmatch(owner)
        or not _GH_REPO_RE.fullmatch(name)
        or name in (".", "..")
        or name.startswith("-")
        or name.endswith(".git")
        or ".." in name
    ):
        raise ValueError(f"invalid repository full_name {full_name!r}")
    return owner, name


@dataclasses.dataclass(frozen=True)
class PRFilesResult:
    files: list[str]
    truncated: bool


class GitHubAPIClient(Protocol):
    def list_pr_files(self, *, owner: str, repo: str, pr_number: int, installation_id: int) -> PRFilesResult: ...

    def list_issue_comments(self, *, owner: str, repo: str, pr_number: int, installation_id: int) -> list[dict[str, Any]]: ...

    def create_issue_comment(self, *, owner: str, repo: str, pr_number: int, body: str, installation_id: int) -> int: ...

    def update_issue_comment(self, *, owner: str, repo: str, comment_id: int, body: str, installation_id: int) -> None: ...


class FixedOriginGitHubAPIClient:
    """Production GitHub REST API client pinned strictly to ``https://api.github.com``."""

    API_ORIGIN = "https://api.github.com"

    def __init__(self, token: str = "", *, timeout: float = 10.0) -> None:
        self._token = token
        self._timeout = timeout

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "wisemem-cloud-wise-check/0.1",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _safe_pair(self, owner: str, repo: str) -> tuple[str, str]:
        return _validate_owner_repo_pair(f"{owner}/{repo}")

    def list_pr_files(self, *, owner: str, repo: str, pr_number: int, installation_id: int) -> PRFilesResult:
        safe_owner, safe_repo = self._safe_pair(owner, repo)
        if type(pr_number) is not int or pr_number < 1:
            raise ValueError("invalid pr_number")
        files: list[str] = []
        truncated = False
        with httpx.Client(follow_redirects=False, trust_env=False, timeout=self._timeout) as client:
            for page in range(1, MAX_PR_FILE_PAGES + 1):
                url = (
                    f"{self.API_ORIGIN}/repos/{safe_owner}/{safe_repo}"
                    f"/pulls/{pr_number}/files?per_page={PR_FILES_PER_PAGE}&page={page}"
                )
                resp = client.get(url, headers=self._headers())
                resp.raise_for_status()
                batch = resp.json()
                if not isinstance(batch, list):
                    raise ValueError("GitHub PR files endpoint returned non-list payload")
                for item in batch:
                    if isinstance(item, dict) and isinstance(item.get("filename"), str):
                        files.append(item["filename"])
                if len(batch) < PR_FILES_PER_PAGE:
                    break
                if page == MAX_PR_FILE_PAGES:
                    truncated = True
                    break
        if len(files) >= MAX_PR_FILES:
            files = files[:MAX_PR_FILES]
            truncated = True
        return PRFilesResult(files=files, truncated=truncated)

    def list_issue_comments(
        self,
        *,
        owner: str,
        repo: str,
        pr_number: int,
        installation_id: int,
    ) -> list[dict[str, Any]]:
        safe_owner, safe_repo = self._safe_pair(owner, repo)
        if type(pr_number) is not int or pr_number < 1:
            raise ValueError("invalid pr_number")

        def _fetch_page(client: httpx.Client, page_num: int) -> tuple[list[dict[str, Any]], int | None]:
            url = (
                f"{self.API_ORIGIN}/repos/{safe_owner}/{safe_repo}"
                f"/issues/{pr_number}/comments?per_page=100&page={page_num}"
            )
            resp = client.get(url, headers=self._headers())
            resp.raise_for_status()
            batch = resp.json()
            if not isinstance(batch, list):
                raise ValueError("GitHub issue comments endpoint returned non-list payload")
            parsed = [item for item in batch if isinstance(item, dict)]
            return parsed, _parse_last_page_from_link(resp.headers.get("link"))

        with httpx.Client(follow_redirects=False, trust_env=False, timeout=self._timeout) as client:
            first_batch, last_page = _fetch_page(client, 1)
            if len(first_batch) < 100:
                return first_batch

            if last_page is not None and last_page > 1:
                # Fetch tail pages newest-first so bot comments posted on PRs with >500 comments
                # are always discovered, while still preserving page 1 (PR-open comments).
                tail_comments: list[dict[str, Any]] = []
                lowest_tail = max(2, last_page - MAX_COMMENT_TAIL_PAGES + 1)
                for page in range(last_page, lowest_tail - 1, -1):
                    batch, _ = _fetch_page(client, page)
                    tail_comments.extend(reversed(batch))
                return tail_comments + first_batch

            # No Link rel="last" header: walk forward up to MAX_COMMENT_LIST_PAGES (5,000 comments).
            comments = list(first_batch)
            for page in range(2, MAX_COMMENT_LIST_PAGES + 1):
                batch, _ = _fetch_page(client, page)
                comments.extend(batch)
                if len(batch) < 100:
                    break
            return comments

    def create_issue_comment(self, *, owner: str, repo: str, pr_number: int, body: str, installation_id: int) -> int:
        safe_owner, safe_repo = self._safe_pair(owner, repo)
        if type(pr_number) is not int or pr_number < 1:
            raise ValueError("invalid pr_number")
        url = f"{self.API_ORIGIN}/repos/{safe_owner}/{safe_repo}/issues/{pr_number}/comments"
        with httpx.Client(follow_redirects=False, trust_env=False, timeout=self._timeout) as client:
            resp = client.post(url, headers=self._headers(), json={"body": body})
            resp.raise_for_status()
            data = resp.json()
            cid = data.get("id")
            if type(cid) is not int:
                raise ValueError("GitHub comment response missing integer id")
            return cid

    def update_issue_comment(self, *, owner: str, repo: str, comment_id: int, body: str, installation_id: int) -> None:
        safe_owner, safe_repo = self._safe_pair(owner, repo)
        if type(comment_id) is not int or comment_id < 1:
            raise ValueError("invalid comment_id")
        url = f"{self.API_ORIGIN}/repos/{safe_owner}/{safe_repo}/issues/comments/{comment_id}"
        with httpx.Client(follow_redirects=False, trust_env=False, timeout=self._timeout) as client:
            resp = client.patch(url, headers=self._headers(), json={"body": body})
            resp.raise_for_status()


def render_pr_comment(
    *,
    detail_level: str,
    changed_files_count: int,
    truncated: bool,
    touched_files_with_history: int,
    dropped_attempts: list[Mapping[str, Any]],
    flagged_kept_attempts: list[Mapping[str, Any]],
    kept_attempts: list[Mapping[str, Any]],
    unmeasured_attempts: list[Mapping[str, Any]],
    dashboard_url: str,
    marker: str | None = None,
) -> str:
    """Render honest PR comment Markdown.

    In ``aggregate`` mode (default & mandatory for public repos), emits ONLY
    aggregate counts and the authenticated dashboard URL — ZERO raw notes,
    case IDs, prompts, attempt descriptions, or file paths.
    """

    lines: list[str] = []
    if marker:
        lines.append(marker)
    lines.extend([
        "## Wise Memory — Recorded Experiment History",
        "",
        "| Signal | Count |",
        "| --- | ---: |",
        f"| PR changed files inspected | {changed_files_count} |",
        f"| Touched files with recorded history | {touched_files_with_history} |",
        f"| Prior dropped attempts on touched files | {len(dropped_attempts)} |",
        f"| Audit-flagged kept attempts on touched files | {len(flagged_kept_attempts)} |",
        f"| Total kept attempts on touched files | {len(kept_attempts)} |",
        f"| Unmeasured predictions on touched files | {len(unmeasured_attempts)} |",
        "",
    ])
    if truncated:
        lines.append(
            f"> **Note:** GitHub limits PR file inspection to {MAX_PR_FILES:,} files (`truncated: true`). "
            "Run `wisemem check <attempt-id> --fail-on-regression` in CI for complete coverage."
        )
        lines.append("")

    if detail_level == "detailed":
        if dropped_attempts:
            lines.append("### Dropped attempts touching these files")
            lines.append("")
            for att in dropped_attempts[:20]:
                note = f" — {_md_escape(att['decided']['note'])}" if att.get("decided", {}).get("note") else ""
                lines.append(f"- {_md_code(att['id'])} ({_md_code(att['problem'])}): {_md_escape(att['what'])}{note}")
            lines.append("")
        if flagged_kept_attempts:
            lines.append("### Audit-flagged kept attempts touching these files")
            lines.append("")
            for att in flagged_kept_attempts[:20]:
                lines.append(f"- {_md_code(att['id'])} ({_md_code(att['problem'])}): {_md_escape(att['what'])}")
            lines.append("")
    else:
        lines.append(
            "_Aggregate summary only (private notes, case names, and file paths are withheld from PR comments)._"
        )
        lines.append("")

    lines.append(f"Inspect full experiment history in your authenticated dashboard: {dashboard_url}")
    return _bound_markdown("\n".join(lines) + "\n")


def _process_github_webhook(
    *,
    cfg: Any,
    db: Database,
    gh_client: GitHubAPIClient,
    raw: bytes,
    delivery_id: str,
    event: str,
) -> tuple[int, dict[str, Any], dict[str, str]]:
    # 4. Persist durable replay/dedup record with expiring lease BEFORE side effects.
    payload_sha = hashlib.sha256(raw).hexdigest()
    claim_outcome, lease_token = db.claim_webhook_delivery(
        provider="github",
        delivery_id=delivery_id,
        payload_sha256=payload_sha,
        status="processing",
        lease_seconds=cfg.webhook_lease_seconds,
    )
    if claim_outcome == "in_progress":
        return (
            503,
            {
                "error": "webhook delivery already in progress; retry shortly",
                "status": "in_progress",
                "delivery_id": delivery_id,
            },
            {"Retry-After": "5"},
        )
    if claim_outcome != "claimed" or lease_token is None:
        return 200, {"status": "duplicate", "delivery_id": delivery_id}, {}

    try:
        # 5. Parse JSON strictly.
        try:
            payload = strict_json_loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            db.complete_webhook_delivery(
                provider="github", delivery_id=delivery_id, lease_token=lease_token, status="invalid_json"
            )
            return 400, {"error": f"invalid JSON payload: {exc}"}, {}

        if not isinstance(payload, dict):
            db.complete_webhook_delivery(
                provider="github", delivery_id=delivery_id, lease_token=lease_token, status="invalid_payload"
            )
            return 400, {"error": "webhook payload must be a JSON object"}, {}

        if event == "ping":
            db.complete_webhook_delivery(
                provider="github", delivery_id=delivery_id, lease_token=lease_token, status="processed_ping"
            )
            return 200, {"status": "ok", "event": "ping", "delivery_id": delivery_id}, {}

        # 6. pull_request event handling.
        action = payload.get("action")
        if action not in _PR_ACTIONS:
            db.complete_webhook_delivery(
                provider="github", delivery_id=delivery_id, lease_token=lease_token, status="ignored_action"
            )
            return 200, {"status": "ignored", "reason": "unsupported_action", "action": action}, {}

        installation = payload.get("installation")
        repo_obj = payload.get("repository")
        pr_obj = payload.get("pull_request")
        if not (isinstance(installation, dict) and isinstance(repo_obj, dict) and isinstance(pr_obj, dict)):
            db.complete_webhook_delivery(
                provider="github", delivery_id=delivery_id, lease_token=lease_token, status="invalid_payload"
            )
            return 400, {"error": "missing installation, repository, or pull_request object"}, {}

        installation_id = installation.get("id")
        github_repo_id = repo_obj.get("id")
        full_name = repo_obj.get("full_name")
        repo_private = repo_obj.get("private")
        pr_number = pr_obj.get("number")
        pr_head = pr_obj.get("head") if isinstance(pr_obj.get("head"), dict) else {}
        head_sha = pr_head.get("sha")
        pr_base = pr_obj.get("base") if isinstance(pr_obj.get("base"), dict) else {}
        pr_base_repo = pr_base.get("repo") if isinstance(pr_base.get("repo"), dict) else {}
        pr_base_repo_id = pr_base_repo.get("id")

        if (
            type(installation_id) is not int
            or type(github_repo_id) is not int
            or type(pr_number) is not int
            or type(full_name) is not str
            or type(head_sha) is not str
            or type(pr_base_repo_id) is not int
        ):
            db.complete_webhook_delivery(
                provider="github", delivery_id=delivery_id, lease_token=lease_token, status="invalid_payload"
            )
            return 400, {"error": "malformed pull_request metadata fields"}, {}

        if pr_base_repo_id != github_repo_id:
            db.complete_webhook_delivery(
                provider="github", delivery_id=delivery_id, lease_token=lease_token, status="ignored_repo_mismatch"
            )
            return 200, {"status": "ignored", "reason": "base_repo_mismatch"}, {}

        try:
            owner, repo_name = _validate_owner_repo_pair(full_name)
        except ValueError:
            db.complete_webhook_delivery(
                provider="github", delivery_id=delivery_id, lease_token=lease_token, status="invalid_repo_name"
            )
            return 400, {"error": "invalid repository full_name"}, {}

        # Bind strictly via (github_repo_id, installation_id) -> org_id.
        bound_repo = db.find_repo_by_github(github_repo_id=github_repo_id, installation_id=installation_id)
        if bound_repo is None:
            db.complete_webhook_delivery(
                provider="github", delivery_id=delivery_id, lease_token=lease_token, status="ignored_unbound"
            )
            return 200, {"status": "ignored", "reason": "unbound_repository"}, {}

        # Confidentiality guard (Codex P0-03): fail-closed on public repos unless explicitly opted in.
        is_private = repo_private is True
        if not is_private and not bool(bound_repo["public_pr_comments_enabled"]):
            db.complete_webhook_delivery(
                provider="github", delivery_id=delivery_id, lease_token=lease_token, status="skipped_consent_required"
            )
            return (
                200,
                {
                    "status": "skipped",
                    "reason": "consent_required",
                    "repo_id": bound_repo["repo_id"],
                },
                {},
            )

        # Public repos ALWAYS stay aggregate-only; detailed mode requires private repo + explicit setting.
        if is_private and bound_repo["comment_detail_level"] == "detailed":
            effective_detail = "detailed"
        else:
            effective_detail = "aggregate"

        pr_files_res = gh_client.list_pr_files(
            owner=owner,
            repo=repo_name,
            pr_number=pr_number,
            installation_id=installation_id,
        )
        changed_set = set(pr_files_res.files)

        stored_attempts = db.list_attempts(bound_repo["org_id"], bound_repo["repo_id"])
        touched_files: set[str] = set()
        dropped: list[dict[str, Any]] = []
        flagged_kept: list[dict[str, Any]] = []
        kept: list[dict[str, Any]] = []
        unmeasured: list[dict[str, Any]] = []

        for row in stored_attempts:
            att = row["attempt"]
            overlap = set(att["files"]) & changed_set
            if not overlap:
                continue
            touched_files.update(overlap)
            dec = att.get("decided")
            if dec is None:
                unmeasured.append(att)
            elif dec["kept"]:
                kept.append(att)
                if has_any_audit_flag(att):
                    flagged_kept.append(att)
            else:
                dropped.append(att)

        marker = pr_comment_marker(bound_repo["org_id"])
        dashboard_url = f"{cfg.dashboard_base_url}/orgs/{bound_repo['org_slug']}/repos/{bound_repo['repo_id']}"
        comment_body = render_pr_comment(
            detail_level=effective_detail,
            changed_files_count=len(pr_files_res.files),
            truncated=pr_files_res.truncated,
            touched_files_with_history=len(touched_files),
            dropped_attempts=dropped,
            flagged_kept_attempts=flagged_kept,
            kept_attempts=kept,
            unmeasured_attempts=unmeasured,
            dashboard_url=dashboard_url,
            marker=marker,
        )

        # Coordinate PR comment lookup/create/update/save across worker processes via durable DB lease.
        deadline = time.monotonic() + PR_COMMENT_LEASE_WAIT_SECONDS
        pr_lease_token: str | None = None
        pr_slot_row: dict[str, Any] | None = None
        while True:
            slot_state, pr_lease_token, pr_slot_row = db.acquire_pr_comment_lease(
                org_id=bound_repo["org_id"],
                github_repo_id=github_repo_id,
                pr_number=pr_number,
                head_sha=head_sha,
                lease_seconds=cfg.webhook_lease_seconds,
            )
            if slot_state == "acquired" and pr_lease_token is not None:
                break
            if time.monotonic() >= deadline:
                db.complete_webhook_delivery(
                    provider="github",
                    delivery_id=delivery_id,
                    lease_token=lease_token,
                    status="failed",
                )
                return (
                    503,
                    {
                        "error": "PR comment update already in progress on another worker; retry shortly",
                        "status": "in_progress",
                        "delivery_id": delivery_id,
                    },
                    {"Retry-After": "5"},
                )
            time.sleep(PR_COMMENT_LEASE_POLL_SECONDS)

        saved_pr_comment = False
        try:
            stored_cid = int(pr_slot_row.get("comment_id") or 0) if pr_slot_row is not None else 0
            if stored_cid > 0:
                comment_id = stored_cid
                gh_client.update_issue_comment(
                    owner=owner,
                    repo=repo_name,
                    comment_id=comment_id,
                    body=comment_body,
                    installation_id=installation_id,
                )
                action_taken = "updated"
            else:
                existing_bot_cid: int | None = None
                if hasattr(gh_client, "list_issue_comments"):
                    remote_comments = gh_client.list_issue_comments(
                        owner=owner,
                        repo=repo_name,
                        pr_number=pr_number,
                        installation_id=installation_id,
                    )
                    existing_bot_cid = _find_existing_bot_comment(remote_comments, marker)
                if existing_bot_cid is not None:
                    comment_id = existing_bot_cid
                    gh_client.update_issue_comment(
                        owner=owner,
                        repo=repo_name,
                        comment_id=comment_id,
                        body=comment_body,
                        installation_id=installation_id,
                    )
                    action_taken = "updated"
                else:
                    if not db.has_pr_comment_lease(
                        org_id=bound_repo["org_id"],
                        github_repo_id=github_repo_id,
                        pr_number=pr_number,
                        lease_token=pr_lease_token,
                    ):
                        db.complete_webhook_delivery(
                            provider="github",
                            delivery_id=delivery_id,
                            lease_token=lease_token,
                            status="failed",
                        )
                        return (
                            503,
                            {"error": "PR comment lease expired before comment creation; safe to retry"},
                            {"Retry-After": "5"},
                        )
                    comment_id = gh_client.create_issue_comment(
                        owner=owner,
                        repo=repo_name,
                        pr_number=pr_number,
                        body=comment_body,
                        installation_id=installation_id,
                    )
                    action_taken = "created"

            try:
                db.save_pr_comment(
                    org_id=bound_repo["org_id"],
                    github_repo_id=github_repo_id,
                    pr_number=pr_number,
                    comment_id=comment_id,
                    head_sha=head_sha,
                    lease_token=pr_lease_token,
                )
            except Exception as save_exc:
                if "lease expired" in str(save_exc).lower():
                    db.complete_webhook_delivery(
                        provider="github",
                        delivery_id=delivery_id,
                        lease_token=lease_token,
                        status="failed",
                    )
                    return (
                        503,
                        {"error": "PR comment lease expired before saving comment id; safe to retry"},
                        {"Retry-After": "5"},
                    )
                raise
            saved_pr_comment = True
        finally:
            if not saved_pr_comment and pr_lease_token is not None:
                try:
                    db.release_pr_comment_lease(
                        org_id=bound_repo["org_id"],
                        github_repo_id=github_repo_id,
                        pr_number=pr_number,
                        lease_token=pr_lease_token,
                    )
                except Exception:
                    pass

        db.complete_webhook_delivery(
            provider="github",
            delivery_id=delivery_id,
            lease_token=lease_token,
            status=f"comment_{action_taken}",
        )
    except Exception as exc:
        try:
            db.complete_webhook_delivery(
                provider="github",
                delivery_id=delivery_id,
                lease_token=lease_token,
                status="failed",
            )
        except Exception:
            pass
        return 502, {"error": f"GitHub webhook processing failed; safe to retry: {exc}"}, {}

    return (
        200,
        {
            "status": "commented",
            "comment_action": action_taken,
            "comment_id": comment_id,
            "detail_level": effective_detail,
            "truncated": pr_files_res.truncated,
            "counts": {
                "changed_files": len(pr_files_res.files),
                "touched_files_with_history": len(touched_files),
                "dropped": len(dropped),
                "flagged_kept": len(flagged_kept),
                "kept": len(kept),
                "unmeasured": len(unmeasured),
            },
        },
        {},
    )


@router.post("/webhooks/github")
async def github_webhook(request: Request) -> JSONResponse:
    cfg = request.app.state.config
    db: Database = request.app.state.db
    gh_client: GitHubAPIClient = request.app.state.github_client

    secret = cfg.github_webhook_secret
    if not secret:
        return JSONResponse(status_code=503, content={"error": "GITHUB_WEBHOOK_SECRET is not configured"})

    # 1. Read bounded raw bytes BEFORE parsing JSON.
    raw = await read_bounded_body(request, max_bytes=MAX_WEBHOOK_BYTES)

    # 2. Constant-time HMAC-SHA256 verification.
    sig = (request.headers.get("x-hub-signature-256") or "").strip()
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    if not sig or not hmac.compare_digest(sig, expected):
        return JSONResponse(status_code=401, content={"error": "invalid X-Hub-Signature-256 signature"})

    # 3. Require non-empty delivery ID and valid event header.
    delivery_id = (request.headers.get("x-github-delivery") or "").strip()
    event = (request.headers.get("x-github-event") or "").strip()
    if not delivery_id or len(delivery_id) > 128:
        return JSONResponse(status_code=400, content={"error": "missing or invalid X-GitHub-Delivery header"})
    if event not in ("ping", "pull_request"):
        return JSONResponse(status_code=200, content={"status": "ignored", "reason": "unsupported_event", "event": event})

    status_code, content, extra_headers = await run_in_threadpool(
        _process_github_webhook,
        cfg=cfg,
        db=db,
        gh_client=gh_client,
        raw=raw,
        delivery_id=delivery_id,
        event=event,
    )
    return JSONResponse(status_code=status_code, content=content, headers=extra_headers or None)
