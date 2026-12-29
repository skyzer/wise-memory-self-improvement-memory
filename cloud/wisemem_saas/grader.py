"""Public Repo Grader & Dynamic SVG Badge API (Codex P0-02, SSRF guardrails).

Endpoints:
- ``POST /api/scan`` (JSON body ``{"repo": "owner/repo"}`` or ``{"owner": "...", "repo": "..."}``)
- ``GET /api/scan/{owner}/{repo}``
- ``GET /api/badge/{owner}/{repo}.svg``

Security guarantees:
- Strict bounded regex validation on owner & repo names (rejects ``.``, ``..``,
  leading ``-``, trailing ``.git``, control chars, whitespace, and arbitrary URLs).
- Separated ``RepoFetcher`` protocol: production ``SandboxedGitHubFetcher`` checks
  public status via fixed ``https://api.github.com/repos/{owner}/{repo}``
  (asserting ``private is False``), shallow-clones fixed ``https://github.com/{owner}/{repo}.git``
  with ``http.followRedirects=false``, empty proxy env, isolated git config,
  ``GIT_LFS_SKIP_SMUDGE=1``, ``core.symlinks=false``, ``credential.helper=``,
  ``--depth=200 --no-recurse-submodules``, and ``start_new_session=True`` +
  process-group ``SIGKILL`` on timeout.
- Bounded concurrency semaphore, in-flight deduplication lock per ``owner/repo``,
  and per-client sliding-window rate limiter.
- Caches immutable results in ``scan_cache`` keyed by ``(github_repo_id, head_sha, scanner_version)``.
- Explicitly labels the grade as a heuristic git-history signal (never a test measurement).
"""

from __future__ import annotations

import collections
import dataclasses
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Protocol
from xml.sax.saxutils import escape as xml_escape

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from wisemem.core import SimError, TIME_FORMAT
from wisemem.scan import scan_repo

from .db import Database
from .http_utils import read_bounded_body
from .queries import strict_json_loads

router = APIRouter()

_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
_REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,120}$")
MAX_SCAN_REQUEST_BYTES = 16 * 1024

HEURISTIC_DISCLAIMER = (
    "Heuristic git-history readiness grade (not a measured test evaluation). "
    "Derived from read-only commit revert rate, repeat-fix hotspots, model/prompt churn, "
    "and auto-detected test runners."
)


def _parse_utc_timestamp(raw: str) -> datetime:
    text = str(raw).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def validate_owner_repo(owner: str, repo: str) -> tuple[str, str]:
    """Strictly validate GitHub owner and repository identifiers against SSRF & arg injection."""

    if not isinstance(owner, str) or not isinstance(repo, str):
        raise HTTPException(status_code=400, detail="owner and repo must be strings")
    if any(ord(c) < 32 or c.isspace() for c in owner) or any(ord(c) < 32 or c.isspace() for c in repo):
        raise HTTPException(status_code=400, detail="owner and repo must not contain whitespace or control characters")
    if not _OWNER_RE.fullmatch(owner):
        raise HTTPException(status_code=400, detail="invalid GitHub owner identifier")
    if (
        not _REPO_RE.fullmatch(repo)
        or repo in (".", "..")
        or ".." in repo
        or repo.startswith("-")
        or repo.endswith(".git")
    ):
        raise HTTPException(status_code=400, detail="invalid GitHub repository identifier")
    return owner, repo


def parse_repo_slug(slug: str) -> tuple[str, str]:
    if not isinstance(slug, str) or "://" in slug or "@" in slug or "\\" in slug:
        raise HTTPException(status_code=400, detail="provide a GitHub 'owner/repo' slug, not a URL")
    parts = slug.split("/")
    if len(parts) != 2:
        raise HTTPException(status_code=400, detail="repo must be formatted strictly as 'owner/repo'")
    return validate_owner_repo(parts[0], parts[1])


@dataclasses.dataclass(frozen=True)
class PublicRepoMeta:
    github_repo_id: int
    full_name: str
    owner: str
    repo: str
    default_branch: str
    head_sha: str


def _read_cloned_head_sha(repo_dir: Path, *, timeout: float = 5.0) -> str:
    """Read and validate the exact ``HEAD`` commit SHA of a cloned repository."""

    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HTTPException(status_code=502, detail=f"could not inspect cloned HEAD SHA: {exc}") from exc
    sha = (proc.stdout or "").strip()
    if proc.returncode != 0 or not _SHA_RE.fullmatch(sha):
        raise HTTPException(status_code=502, detail="cloned repository has invalid HEAD SHA")
    return sha


class RepoFetcher(Protocol):
    def resolve_public_repo(self, owner: str, repo: str) -> PublicRepoMeta: ...

    def clone_repo(self, meta: PublicRepoMeta, dest_dir: Path, *, timeout: float) -> str | None: ...


class SandboxedGitHubFetcher:
    """Isolated public-repo metadata resolver and hardened shallow git cloner."""

    API_ORIGIN = "https://api.github.com"
    GIT_ORIGIN = "https://github.com"

    def __init__(self, *, token: str = "", api_timeout: float = 10.0) -> None:
        self._token = token
        self._api_timeout = api_timeout

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "wisemem-cloud-grader/0.1",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def resolve_public_repo(self, owner: str, repo: str) -> PublicRepoMeta:
        safe_owner, safe_repo = validate_owner_repo(owner, repo)
        try:
            with httpx.Client(follow_redirects=False, trust_env=False, timeout=self._api_timeout) as client:
                meta_resp = client.get(f"{self.API_ORIGIN}/repos/{safe_owner}/{safe_repo}", headers=self._headers())
                if meta_resp.status_code == 404:
                    raise HTTPException(status_code=404, detail="public GitHub repository not found")
                if meta_resp.status_code != 200:
                    raise HTTPException(
                        status_code=502,
                        detail=f"GitHub metadata lookup returned HTTP {meta_resp.status_code}",
                    )
                data = meta_resp.json()
                if not isinstance(data, dict) or type(data.get("private")) is not bool:
                    raise HTTPException(status_code=502, detail="unexpected repository metadata from GitHub")
                if data["private"] is True:
                    raise HTTPException(status_code=403, detail="only public GitHub repositories can be scanned")
                gh_id = data.get("id")
                full_name = data.get("full_name")
                default_branch = data.get("default_branch")
                if (
                    type(gh_id) is not int
                    or type(full_name) is not str
                    or type(default_branch) is not str
                    or not _BRANCH_RE.fullmatch(default_branch)
                    or default_branch.startswith("-")
                    or ".." in default_branch
                ):
                    raise HTTPException(status_code=502, detail="unexpected repository metadata from GitHub")

                commit_resp = client.get(
                    f"{self.API_ORIGIN}/repos/{safe_owner}/{safe_repo}/commits/{default_branch}",
                    headers=self._headers(),
                )
                if commit_resp.status_code != 200:
                    raise HTTPException(status_code=502, detail="could not resolve default branch HEAD SHA")
                commit_data = commit_resp.json()
                head_sha = commit_data.get("sha") if isinstance(commit_data, dict) else None
                if type(head_sha) is not str or not _SHA_RE.fullmatch(head_sha):
                    raise HTTPException(status_code=502, detail="invalid HEAD SHA returned by GitHub")

                return PublicRepoMeta(
                    github_repo_id=gh_id,
                    full_name=full_name,
                    owner=safe_owner,
                    repo=safe_repo,
                    default_branch=default_branch,
                    head_sha=head_sha,
                )
        except HTTPException:
            raise
        except (httpx.HTTPError, OSError, TimeoutError, ValueError) as exc:
            raise HTTPException(status_code=502, detail=f"upstream GitHub metadata request failed: {exc}") from exc

    def clone_repo(self, meta: PublicRepoMeta, dest_dir: Path, *, timeout: float) -> str:
        safe_owner, safe_repo = validate_owner_repo(meta.owner, meta.repo)
        clone_url = f"{self.GIT_ORIGIN}/{safe_owner}/{safe_repo}.git"
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_LFS_SKIP_SMUDGE": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "HTTP_PROXY": "",
            "HTTPS_PROXY": "",
            "ALL_PROXY": "",
            "NO_PROXY": "*",
            "http_proxy": "",
            "https_proxy": "",
            "all_proxy": "",
            "no_proxy": "*",
        }
        cmd = [
            "git",
            "-c", "http.followRedirects=false",
            "-c", "core.symlinks=false",
            "-c", "core.fsmonitor=false",
            "-c", f"core.hooksPath={os.devnull}",
            "-c", "credential.helper=",
            "-c", "protocol.allow=user",
            "-c", "protocol.https.allow=always",
            "-c", "protocol.http.allow=never",
            "-c", "protocol.file.allow=never",
            "-c", "protocol.ssh.allow=never",
            "-c", "protocol.git.allow=never",
            "-c", "protocol.ext.allow=never",
            "clone",
            "--depth=200",
            "--single-branch",
            "--branch", meta.default_branch,
            "--no-recurse-submodules",
            "--",
            clone_url,
            str(dest_dir),
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            raise HTTPException(status_code=502, detail=f"sandboxed git clone failed to start: {exc}") from exc
        try:
            _, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            raise HTTPException(status_code=504, detail=f"repository clone timed out after {timeout:g}s") from exc
        except OSError as exc:
            raise HTTPException(status_code=502, detail=f"sandboxed git clone failed: {exc}") from exc
        if proc.returncode != 0:
            err_msg = stderr.decode("utf-8", errors="replace").strip()[:300]
            raise HTTPException(status_code=502, detail=f"sandboxed git clone failed: {err_msg}")
        return _read_cloned_head_sha(dest_dir)


class LocalFixtureFetcher:
    """Deterministic local fixture fetcher for tests (copies a local git repo fixture)."""

    def __init__(self, fixtures: Mapping[str, tuple[int, str, Path]]) -> None:
        # Map lowercase "owner/repo" -> (github_repo_id, head_sha, local_git_repo_path)
        self._fixtures = {k.lower(): v for k, v in fixtures.items()}

    def resolve_public_repo(self, owner: str, repo: str) -> PublicRepoMeta:
        safe_owner, safe_repo = validate_owner_repo(owner, repo)
        key = f"{safe_owner}/{safe_repo}".lower()
        if key not in self._fixtures:
            raise HTTPException(status_code=404, detail=f"fixture repository {safe_owner}/{safe_repo} not found")
        gh_id, head_sha, _ = self._fixtures[key]
        return PublicRepoMeta(
            github_repo_id=gh_id,
            full_name=f"{safe_owner}/{safe_repo}",
            owner=safe_owner,
            repo=safe_repo,
            default_branch="main",
            head_sha=head_sha,
        )

    def clone_repo(self, meta: PublicRepoMeta, dest_dir: Path, *, timeout: float) -> None:
        key = f"{meta.owner}/{meta.repo}".lower()
        _, _, src_path = self._fixtures[key]
        shutil.copytree(src_path, dest_dir, symlinks=False)


class SlidingWindowRateLimiter:
    """Per-client sliding-window rate limiter (requests per 60 seconds)."""

    def __init__(self, max_requests: int, window_seconds: float = 60.0) -> None:
        self._max = max(1, max_requests)
        self._window = window_seconds
        self._lock = threading.Lock()
        self._buckets: dict[str, collections.deque[float]] = {}

    def check(self, client_key: str) -> bool:
        now = time.monotonic()
        cutoff = now - self._window
        with self._lock:
            bucket = self._buckets.setdefault(client_key, collections.deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self._max:
                return False
            bucket.append(now)
            return True


def _run_optional_instruction_audit(repo_dir: Path) -> dict[str, Any]:
    """Run read-only instruction audit if ``wisemem_agent.prune.audit_instructions`` is available."""

    try:
        from wisemem_agent.prune import audit_instructions  # type: ignore[import-not-found]
    except ImportError:
        return {
            "available": False,
            "note": "Instruction audit (wisemem_agent.prune) is not installed in this runtime.",
        }
    try:
        result = audit_instructions(repo_dir, allow_home_config=False)
        return {"available": True, "report": result}
    except Exception as exc:  # pragma: no cover - defensive fallback
        return {"available": False, "note": f"Instruction audit skipped: {exc}"}


def compute_heuristic_grade(scan_report: Mapping[str, Any]) -> dict[str, Any]:
    """Compute an explicit heuristic A-F agent-readiness grade from git scan signals."""

    counts = scan_report["counts"]
    runners = scan_report["detected_runners"]
    reverts = int(counts.get("revert_commits", 0))
    hotspots = int(counts.get("hotspot_files_total", 0))
    model_churn = int(counts.get("model_or_prompt_commits", 0))

    revert_penalty = min(30, reverts * 5)
    hotspot_penalty = min(25, hotspots * 2)
    churn_penalty = min(15, model_churn * 2)
    no_runner_penalty = 0 if runners else 15
    runner_bonus = 10 if runners else 0

    raw_score = 100 - revert_penalty - hotspot_penalty - churn_penalty - no_runner_penalty + runner_bonus
    score = max(0, min(100, raw_score))

    if score >= 90:
        grade = "A"
    elif score >= 80:
        grade = "B"
    elif score >= 70:
        grade = "C"
    elif score >= 60:
        grade = "D"
    else:
        grade = "F"

    return {
        "grade": grade,
        "score": score,
        "heuristic": True,
        "heuristic_disclaimer": HEURISTIC_DISCLAIMER,
        "breakdown": {
            "base": 100,
            "revert_penalty": -revert_penalty,
            "hotspot_penalty": -hotspot_penalty,
            "model_prompt_churn_penalty": -churn_penalty,
            "no_runner_penalty": -no_runner_penalty,
            "detected_runner_bonus": runner_bonus,
        },
    }


def render_badge_svg(grade: str, label: str = "Wise Memory") -> str:
    """Render an XML-escaped dynamic SVG readiness badge."""

    colors = {
        "A": "#10b981",
        "B": "#22c55e",
        "C": "#f59e0b",
        "D": "#f97316",
        "F": "#ef4444",
    }
    clean_grade = grade if grade in colors else "unscanned"
    badge_text = f"Grade {clean_grade}" if clean_grade in colors else "unscanned"
    color = colors.get(clean_grade, "#64748b")

    safe_label = xml_escape(label)
    safe_value = xml_escape(badge_text)
    left_w = 96
    right_w = 78 if clean_grade in colors else 82
    total_w = left_w + right_w

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{total_w}" height="20" role="img" '
        f'aria-label="{safe_label}: {safe_value}">'
        f"<title>{safe_label}: {safe_value}</title>"
        '<linearGradient id="s" x2="0" y2="100%">'
        '<stop offset="0" stop-color="#bbb" stop-opacity=".1"/>'
        '<stop offset="1" stop-opacity=".1"/>'
        "</linearGradient>"
        f'<clipPath id="r"><rect width="{total_w}" height="20" rx="3" fill="#fff"/></clipPath>'
        '<g clip-path="url(#r)">'
        f'<rect width="{left_w}" height="20" fill="#1e293b"/>'
        f'<rect x="{left_w}" width="{right_w}" height="20" fill="{color}"/>'
        f'<rect width="{total_w}" height="20" fill="url(#s)"/>'
        "</g>"
        '<g fill="#fff" text-anchor="middle" font-family="ui-monospace,SFMono-Regular,Menlo,monospace" font-size="11">'
        f'<text x="{left_w / 2:.1f}" y="14">{safe_label}</text>'
        f'<text x="{left_w + right_w / 2:.1f}" y="14" font-weight="bold">{safe_value}</text>'
        "</g>"
        "</svg>"
    )


class GraderService:
    """Coordinates rate limiting, in-flight deduplication, bounded concurrency, scanning, and caching."""

    def __init__(
        self,
        *,
        db: Database,
        fetcher: RepoFetcher,
        scanner_version: str,
        max_concurrency: int = 4,
        rate_limit_per_minute: int = 20,
        clone_timeout: float = 30.0,
        badge_cache_ttl_seconds: float = 300.0,
    ) -> None:
        self._db = db
        self._fetcher = fetcher
        self._scanner_version = scanner_version
        self._sem = threading.BoundedSemaphore(max(1, max_concurrency))
        self._rate_limiter = SlidingWindowRateLimiter(rate_limit_per_minute)
        self._clone_timeout = clone_timeout
        self._badge_cache_ttl_seconds = max(0.0, badge_cache_ttl_seconds)
        self._inflight_guard = threading.Lock()
        self._inflight_locks: dict[str, threading.Lock] = {}

    @property
    def badge_cache_ttl_seconds(self) -> float:
        return self._badge_cache_ttl_seconds

    def _get_repo_lock(self, key: str) -> threading.Lock:
        with self._inflight_guard:
            lock = self._inflight_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._inflight_locks[key] = lock
            return lock

    def scan_public_repo(self, owner: str, repo: str, *, client_key: str) -> dict[str, Any]:
        safe_owner, safe_repo = validate_owner_repo(owner, repo)
        if not self._rate_limiter.check(client_key):
            raise HTTPException(status_code=429, detail="rate limit exceeded; retry in 60 seconds")

        dedup_key = f"{safe_owner}/{safe_repo}".lower()
        repo_lock = self._get_repo_lock(dedup_key)

        with repo_lock:
            try:
                meta = self._fetcher.resolve_public_repo(safe_owner, safe_repo)
            except HTTPException:
                raise
            except (httpx.HTTPError, OSError, TimeoutError) as exc:
                raise HTTPException(status_code=502, detail=f"upstream repository metadata fetch failed: {exc}") from exc
            cached = self._db.get_scan_cache(
                github_repo_id=meta.github_repo_id,
                head_sha=meta.head_sha,
                scanner_version=self._scanner_version,
            )
            if cached is not None:
                self._db.touch_scan_cache(
                    github_repo_id=meta.github_repo_id,
                    head_sha=meta.head_sha,
                    scanner_version=self._scanner_version,
                )
                out = dict(cached["report"])
                out["cached"] = True
                return out

            acquired = self._sem.acquire(timeout=5.0)
            if not acquired:
                raise HTTPException(status_code=503, detail="scan workers saturated; retry shortly")
            try:
                with tempfile.TemporaryDirectory(prefix="wisemem-grade-") as tmpdir:
                    clone_dir = Path(tmpdir) / "repo"
                    try:
                        self._fetcher.clone_repo(meta, clone_dir, timeout=self._clone_timeout)
                    except HTTPException:
                        raise
                    except (httpx.HTTPError, OSError, TimeoutError) as exc:
                        raise HTTPException(status_code=502, detail=f"upstream repository clone failed: {exc}") from exc
                    actual_head_sha = _read_cloned_head_sha(clone_dir)
                    if actual_head_sha != meta.head_sha:
                        cached_actual = self._db.get_scan_cache(
                            github_repo_id=meta.github_repo_id,
                            head_sha=actual_head_sha,
                            scanner_version=self._scanner_version,
                        )
                        if cached_actual is not None:
                            self._db.touch_scan_cache(
                                github_repo_id=meta.github_repo_id,
                                head_sha=actual_head_sha,
                                scanner_version=self._scanner_version,
                            )
                            out = dict(cached_actual["report"])
                            out["cached"] = True
                            return out
                    try:
                        scan_report = scan_repo(clone_dir, max_commits=200, top=10, timeout=20.0)
                    except SimError as exc:
                        raise HTTPException(status_code=422, detail=f"repository scan refused: {exc}") from exc
                    instruction_audit = _run_optional_instruction_audit(clone_dir)
            finally:
                self._sem.release()

            grade_info = compute_heuristic_grade(scan_report)
            report: dict[str, Any] = {
                "schema": "sim.public_grade.v1",
                "github_repo_id": meta.github_repo_id,
                "full_name": meta.full_name,
                "head_sha": actual_head_sha,
                "scanner_version": self._scanner_version,
                "cached": False,
                "agent_readiness_grade": grade_info["grade"],
                "heuristic_score": grade_info["score"],
                "heuristic_disclaimer": grade_info["heuristic_disclaimer"],
                "grade_breakdown": grade_info["breakdown"],
                "scan": scan_report,
                "instruction_audit": instruction_audit,
                "badge_url": f"/api/badge/{safe_owner}/{safe_repo}.svg",
            }
            self._db.put_scan_cache(
                github_repo_id=meta.github_repo_id,
                head_sha=actual_head_sha,
                scanner_version=self._scanner_version,
                full_name=meta.full_name,
                grade=grade_info["grade"],
                report=report,
            )
            return report

    def get_badge_grade(self, owner: str, repo: str, *, client_key: str) -> str:
        safe_owner, safe_repo = validate_owner_repo(owner, repo)
        latest = self._db.get_latest_scan_by_full_name(
            full_name=f"{safe_owner}/{safe_repo}",
            scanner_version=self._scanner_version,
        )
        if latest is not None and self._badge_cache_ttl_seconds > 0:
            try:
                created_dt = _parse_utc_timestamp(str(latest["created_at"]))
                age_seconds = (datetime.now(timezone.utc) - created_dt).total_seconds()
            except ValueError:
                age_seconds = self._badge_cache_ttl_seconds
            if age_seconds < self._badge_cache_ttl_seconds:
                return str(latest["grade"])
        try:
            report = self.scan_public_repo(safe_owner, safe_repo, client_key=client_key)
            return str(report["agent_readiness_grade"])
        except HTTPException as exc:
            if latest is not None and exc.status_code not in (403, 404):
                return str(latest["grade"])
            return "unscanned"
        except (httpx.HTTPError, OSError, TimeoutError):
            if latest is not None:
                return str(latest["grade"])
            return "unscanned"


def _client_ip(request: Request) -> str:
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


@router.post("/api/scan")
async def post_scan(request: Request) -> JSONResponse:
    raw = await read_bounded_body(request, max_bytes=MAX_SCAN_REQUEST_BYTES)
    try:
        body = strict_json_loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise HTTPException(status_code=400, detail=f"invalid JSON: {exc}") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="request body must be a JSON object")

    if "owner" in body and "repo" in body:
        owner, repo = validate_owner_repo(body["owner"], body["repo"])
    elif "repo" in body and isinstance(body["repo"], str):
        owner, repo = parse_repo_slug(body["repo"])
    else:
        raise HTTPException(status_code=400, detail="provide {'repo': 'owner/repo'} or {'owner': '...', 'repo': '...'}")

    grader: GraderService = request.app.state.grader
    try:
        report = await run_in_threadpool(grader.scan_public_repo, owner, repo, client_key=_client_ip(request))
    except (httpx.HTTPError, OSError, TimeoutError) as exc:
        return JSONResponse(status_code=502, content={"error": f"upstream GitHub request failed: {exc}"})
    return JSONResponse(status_code=200, content=report)


@router.get("/api/scan/{owner}/{repo}")
async def get_scan(owner: str, repo: str, request: Request) -> JSONResponse:
    safe_owner, safe_repo = validate_owner_repo(owner, repo)
    grader: GraderService = request.app.state.grader
    try:
        report = await run_in_threadpool(grader.scan_public_repo, safe_owner, safe_repo, client_key=_client_ip(request))
    except (httpx.HTTPError, OSError, TimeoutError) as exc:
        return JSONResponse(status_code=502, content={"error": f"upstream GitHub request failed: {exc}"})
    return JSONResponse(status_code=200, content=report)


@router.get("/api/badge/{owner}/{repo}.svg")
async def get_badge(owner: str, repo: str, request: Request) -> Response:
    safe_owner, safe_repo = validate_owner_repo(owner, repo)
    grader: GraderService = request.app.state.grader
    try:
        grade = await run_in_threadpool(grader.get_badge_grade, safe_owner, safe_repo, client_key=_client_ip(request))
    except (httpx.HTTPError, OSError, TimeoutError) as exc:
        return JSONResponse(status_code=502, content={"error": f"upstream GitHub request failed: {exc}"})
    svg = render_badge_svg(grade)
    ttl_int = int(grader.badge_cache_ttl_seconds)
    cache_control = "no-store" if ttl_int <= 0 else f"public, max-age={ttl_int}"
    return Response(
        content=svg,
        media_type="image/svg+xml; charset=utf-8",
        headers={
            "Cache-Control": cache_control,
            "X-Content-Type-Options": "nosniff",
        },
    )
