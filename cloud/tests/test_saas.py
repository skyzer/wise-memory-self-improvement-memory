"""Comprehensive test suite for Wise Memory Cloud (``wisemem-saas``)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import socket
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from wisemem.core import SCHEMA, SimError, TIME_FORMAT, attempt_sha256, validate_attempt
from wisemem_agent.sync import sync_store
from wisemem_agent.workbench import format_upgrade_plan_markdown, format_upgrade_plan_text
from wisemem_saas.app import create_app
from wisemem_saas.config import SaaSConfig
from wisemem_saas.db import Database
from wisemem_saas.github_app import PRFilesResult, pr_comment_marker
from wisemem_saas.grader import LocalFixtureFetcher, PublicRepoMeta, compute_heuristic_grade
from wisemem_saas.queries import is_attempt_reverified_under_model, is_dropped_trap_resolved, store_snapshot_etag


# -- helpers ------------------------------------------------------------------


def _make_attempt(
    *,
    attempt_id: str = "2026-12-01-a1b2c3d4",
    problem: str = "retry-timeout",
    what: str = "Retry HTTP 503 with exponential backoff",
    files: list[str] | None = None,
    predicted: list[str] | None = None,
    predicted_at: str = "2026-12-01T10:00:00Z",
    measured_at: str | None = "2026-12-01T10:05:00Z",
    results_time: str = "2026-12-01T10:04:00Z",
    kept: bool | None = True,
    note: str = "clean fix",
    model: str = "claude-3.5-sonnet",
    fixed: list[dict[str, str]] | None = None,
    missed: list[dict[str, str]] | None = None,
    regressed: list[dict[str, str]] | None = None,
    already_passing: list[str] | None = None,
    evaluator: str = "pytest",
    benchmark: str = "unit",
) -> dict[str, Any]:
    files = files if files is not None else ["src/retry.py"]
    predicted = predicted if predicted is not None else ["test_retry_timeout"]
    if measured_at is None or kept is None:
        raw: dict[str, Any] = {
            "schema": SCHEMA,
            "id": attempt_id,
            "problem": problem,
            "what": what,
            "files": files,
            "predicted": predicted,
            "predicted_at": predicted_at,
            "measured": None,
            "decided": None,
        }
        return validate_attempt(raw)

    fixed_rows = fixed if fixed is not None else [{"id": c, "was": "fail", "now": "pass"} for c in predicted]
    missed_rows = missed if missed is not None else []
    reg_rows = regressed if regressed is not None else []
    ap_rows = already_passing if already_passing is not None else []

    pass_count = len(fixed_rows) + len(ap_rows)
    fail_count = len(missed_rows) + sum(1 for r in reg_rows if r["now"] == "fail" and r["id"] not in {m["id"] for m in missed_rows})
    if pass_count + fail_count == 0:
        pass_count = 1

    raw = {
        "schema": SCHEMA,
        "id": attempt_id,
        "problem": problem,
        "what": what,
        "files": files,
        "predicted": predicted,
        "predicted_at": predicted_at,
        "measured": {
            "at": measured_at,
            "results_sha256": "a" * 64,
            "baseline_sha256": "b" * 64,
            "results_time": results_time,
            "results_time_from": "file",
            "prediction_written_after_results": results_time < predicted_at,
            "counts": {"pass": pass_count, "fail": fail_count, "skip": 0},
            "fixed": fixed_rows,
            "missed": missed_rows,
            "regressed": reg_rows,
            "also_improved": [],
            "already_passing": ap_rows,
            "setting": {
                "evaluator": evaluator,
                "benchmark": benchmark,
                "instrument": {"model": model},
                "labels": {"model": model},
                "revision": "abc1234",
                "baseline_revision": "abc1230",
                "uncommitted_edits": [],
                "comparison_rule": "sim-default",
                "stated_by_author": [],
            },
        },
        "decided": {
            "kept": kept,
            "at": measured_at,
            "note": note,
        },
    }
    return validate_attempt(raw)


class FakeGitHubClient:
    def __init__(self, *, files: list[str], truncated: bool = False) -> None:
        self.files = files
        self.truncated = truncated
        self.created_comments: list[dict[str, Any]] = []
        self.updated_comments: list[dict[str, Any]] = []
        self.remote_comments: list[dict[str, Any]] = []
        self._next_comment_id = 9001

    def list_pr_files(self, *, owner: str, repo: str, pr_number: int, installation_id: int) -> PRFilesResult:
        return PRFilesResult(files=list(self.files), truncated=self.truncated)

    def list_issue_comments(
        self,
        *,
        owner: str,
        repo: str,
        pr_number: int,
        installation_id: int,
    ) -> list[dict[str, Any]]:
        return [
            dict(c)
            for c in self.remote_comments
            if c.get("owner") == owner and c.get("repo") == repo and c.get("pr_number") == pr_number
        ]

    def create_issue_comment(self, *, owner: str, repo: str, pr_number: int, body: str, installation_id: int) -> int:
        cid = self._next_comment_id
        self._next_comment_id += 1
        rec = {"owner": owner, "repo": repo, "pr_number": pr_number, "comment_id": cid, "body": body}
        self.created_comments.append(rec)
        self.remote_comments.append(
            {
                "id": cid,
                "owner": owner,
                "repo": repo,
                "pr_number": pr_number,
                "body": body,
                "user": {"type": "Bot", "login": "wisemem-check[bot]"},
                "performed_via_github_app": {"id": 12345},
            }
        )
        return cid

    def update_issue_comment(self, *, owner: str, repo: str, comment_id: int, body: str, installation_id: int) -> None:
        self.updated_comments.append(
            {"owner": owner, "repo": repo, "comment_id": comment_id, "body": body}
        )
        for c in self.remote_comments:
            if c.get("id") == comment_id:
                c["body"] = body


class FakeStripeAPIClient:
    def __init__(self, line_items_by_session: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.line_items_by_session = dict(line_items_by_session or {})
        self.calls: list[str] = []

    def list_checkout_session_line_items(self, *, session_id: str) -> list[dict[str, Any]]:
        self.calls.append(session_id)
        return list(self.line_items_by_session.get(session_id, []))


def _sign_github(secret: str, raw: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()


def _sign_stripe(secret: str, raw: bytes, ts: int | None = None) -> str:
    stamp = int(time.time()) if ts is None else ts
    sig = hmac.new(secret.encode("utf-8"), f"{stamp}.".encode("utf-8") + raw, hashlib.sha256).hexdigest()
    return f"t={stamp},v1={sig}"


def _init_sample_git_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, env=env, check=True, capture_output=True)
    (repo_dir / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n', encoding="utf-8")
    (repo_dir / "CLAUDE.md").write_text("# Instructions\n- Keep retry backoff deterministic.\n", encoding="utf-8")
    (repo_dir / "src").mkdir()
    (repo_dir / "src" / "retry.py").write_text("def retry(): return 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, env=env, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial commit"], cwd=repo_dir, env=env, check=True, capture_output=True)

    (repo_dir / "src" / "retry.py").write_text("def retry(): return 2\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-am", "fix retry timeout handling"], cwd=repo_dir, env=env, check=True, capture_output=True)

    (repo_dir / "src" / "retry.py").write_text("def retry(): return 1\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-am", "Revert \"fix retry timeout handling\""], cwd=repo_dir, env=env, check=True, capture_output=True)

    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, env=env, text=True).strip()
    return sha


def _make_test_env(tmp_path: Path, *, rate_limit: int = 20):
    db_path = tmp_path / "saas.db"
    fixture_repo = tmp_path / "fixture_acme_app"
    head_sha = _init_sample_git_repo(fixture_repo)

    gh_secret = "gh-webhook-secret-0123456789abcdef0123456789"
    stripe_secret = "whsec_test_0123456789abcdef0123456789"
    cfg = SaaSConfig(
        database_url=f"sqlite:///{db_path}",
        github_webhook_secret=gh_secret,
        dashboard_base_url="https://app.wisemem.ai",
        stripe_webhook_secret=stripe_secret,
        stripe_price_map={"price_pro_v1": "pro", "price_team_v1": "team"},
        mcp_allowed_origins=("https://wisemem.ai", "https://app.wisemem.ai"),
        grader_max_concurrency=2,
        grader_rate_limit_per_minute=rate_limit,
    )
    db = Database(cfg.database_url)
    gh_client = FakeGitHubClient(files=["src/retry.py", "README.md"])
    fetcher = LocalFixtureFetcher({"acme/app": (4242, head_sha, fixture_repo)})
    app = create_app(config=cfg, db=db, github_client=gh_client, repo_fetcher=fetcher)

    org_a = db.create_org(slug="org-a", org_id="org_a", plan="free")
    org_b = db.create_org(slug="org-b", org_id="org_b", plan="pro")

    db.create_repo(
        org_id="org_a",
        repo_id="backend",
        full_name="acme/backend",
        github_repo_id=1001,
        installation_id=777,
        public_pr_comments_enabled=False,
        comment_detail_level="aggregate",
    )
    db.create_repo(
        org_id="org_a",
        repo_id="public-optin",
        full_name="acme/public-optin",
        github_repo_id=1002,
        installation_id=777,
        public_pr_comments_enabled=True,
        comment_detail_level="detailed",  # Must STILL stay aggregate-only on public repos!
    )
    db.create_repo(
        org_id="org_b",
        repo_id="secret-repo",
        full_name="beta/secret-repo",
        github_repo_id=2001,
        installation_id=888,
    )

    keys = {
        "a_read": "wm_a_read_secret_token_00000000000000000001",
        "a_write": "wm_a_write_secret_token_0000000000000000002",
        "a_admin": "wm_a_admin_secret_token_0000000000000000003",
        "a_expired": "wm_a_expired_token_000000000000000000000004",
        "a_revoked": "wm_a_revoked_token_000000000000000000000005",
        "b_write": "wm_b_write_secret_token_0000000000000000006",
    }
    db.create_api_key(org_id="org_a", raw_key=keys["a_read"], role="read", name="reader")
    db.create_api_key(org_id="org_a", raw_key=keys["a_write"], role="write", name="writer")
    db.create_api_key(org_id="org_a", raw_key=keys["a_admin"], role="admin", name="admin")
    db.create_api_key(
        org_id="org_a",
        raw_key=keys["a_expired"],
        role="write",
        name="expired",
        expires_at="2020-01-01T00:00:00Z",
    )
    revoked_row = db.create_api_key(org_id="org_a", raw_key=keys["a_revoked"], role="write", name="revoked")
    db.revoke_api_key("org_a", revoked_row["id"])
    db.create_api_key(org_id="org_b", raw_key=keys["b_write"], role="write", name="b-writer")

    return {
        "app": app,
        "client": TestClient(app),
        "db": db,
        "cfg": cfg,
        "gh_client": gh_client,
        "keys": keys,
        "org_a": org_a,
        "org_b": org_b,
        "gh_secret": gh_secret,
        "stripe_secret": stripe_secret,
        "head_sha": head_sha,
    }


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# -- 1. Auth, Roles, Composite FKs & Cross-Tenant Isolation -------------------


def test_auth_roles_expiry_revocation_and_cross_tenant_isolation(tmp_path: Path) -> None:
    env = _make_test_env(tmp_path)
    client: TestClient = env["client"]
    keys = env["keys"]
    db: Database = env["db"]

    assert client.get("/healthz").status_code == 200
    assert client.get("/v1/repos/backend/attempts").status_code == 401
    assert client.get("/v1/repos/backend/attempts", headers=_bearer("wrong-key")).status_code == 401
    assert client.get("/v1/repos/backend/attempts", headers=_bearer(keys["a_expired"])).status_code == 401
    assert client.get("/v1/repos/backend/attempts", headers=_bearer(keys["a_revoked"])).status_code == 401

    att = _make_attempt()
    # Read key cannot PUT attempts (403).
    r_forbidden = client.put(
        f"/v1/repos/backend/attempts/{att['id']}",
        headers=_bearer(keys["a_read"]),
        json=att,
    )
    assert r_forbidden.status_code == 403

    # Write key succeeds.
    r_put = client.put(
        f"/v1/repos/backend/attempts/{att['id']}",
        headers={**_bearer(keys["a_write"]), "If-None-Match": "*"},
        json=att,
    )
    assert r_put.status_code == 201
    assert r_put.headers["etag"] == f'"{attempt_sha256(att)}"'

    # Read key can list & read attempts.
    assert client.get("/v1/repos/backend/attempts", headers=_bearer(keys["a_read"])).status_code == 200

    # Cross-tenant isolation: Org A cannot touch Org B URLs or repos!
    assert client.get("/v1/orgs/org-b/why?problem=retry-timeout", headers=_bearer(keys["a_admin"])).status_code == 403
    assert client.get("/v1/orgs/org-b/dead-ends", headers=_bearer(keys["a_admin"])).status_code == 403
    assert client.get(
        "/api/orgs/org-b/upgrade-workbench?target_model=claude-4",
        headers=_bearer(keys["a_admin"]),
    ).status_code == 403
    assert client.get("/v1/repos/secret-repo/attempts", headers=_bearer(keys["a_admin"])).status_code == 404
    assert client.get("/v1/repos/backend/attempts", headers=_bearer(keys["b_write"])).status_code == 404

    # Composite FK enforcement at DB level: cannot insert attempt for org_b pointing to org_a's repo_id!
    with pytest.raises(sqlite3.IntegrityError):
        with db.transaction(write=True) as cur:
            cur.execute(
                """
                INSERT INTO attempts (
                    org_id, repo_id, attempt_id, problem, kept_state, recorded_model,
                    etag, payload_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("org_b", "backend", att["id"], att["problem"], "kept", "m", "e" * 64, "{}", "2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z"),
            )


# -- 2. Real wisemem_agent.sync.sync_store E2E + CAS / 409 / 412 --------------


def test_real_sync_store_end_to_end_and_cas_preconditions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _make_test_env(tmp_path)
    app = env["app"]
    client: TestClient = env["client"]
    keys = env["keys"]

    # Seed one remote-only attempt and one unmeasured attempt on server.
    remote_only = _make_attempt(attempt_id="2026-12-01-11111111", what="Remote fix on retry backoff")
    unm_remote = _make_attempt(
        attempt_id="2026-12-01-22222222",
        what="Initial prediction to be upgraded",
        measured_at=None,
        kept=None,
    )
    assert client.put(
        f"/v1/repos/backend/attempts/{remote_only['id']}",
        headers={**_bearer(keys["a_write"]), "If-None-Match": "*"},
        json=remote_only,
    ).status_code == 201
    r_unm = client.put(
        f"/v1/repos/backend/attempts/{unm_remote['id']}",
        headers={**_bearer(keys["a_write"]), "If-None-Match": "*"},
        json=unm_remote,
    )
    assert r_unm.status_code == 201

    # Conditional preconditions: If-None-Match: * on existing -> 412.
    r_412_inm = client.put(
        f"/v1/repos/backend/attempts/{remote_only['id']}",
        headers={**_bearer(keys["a_write"]), "If-None-Match": "*"},
        json=remote_only,
    )
    assert r_412_inm.status_code == 412

    # Stale If-Match -> 412.
    r_412_im = client.put(
        f"/v1/repos/backend/attempts/{remote_only['id']}",
        headers={**_bearer(keys["a_write"]), "If-Match": f'"{"0" * 64}"'},
        json=remote_only,
    )
    assert r_412_im.status_code == 412

    # Overwriting already-measured attempt with differing content -> 409.
    tampered = _make_attempt(attempt_id=remote_only["id"], what="Different content")
    r_409_mod = client.put(
        f"/v1/repos/backend/attempts/{remote_only['id']}",
        headers=_bearer(keys["a_write"]),
        json=tampered,
    )
    assert r_409_mod.status_code == 409

    # Snapshot mismatch -> 409.
    r_snap = client.get("/v1/repos/backend/attempts?snapshot=" + ("f" * 64), headers=_bearer(keys["a_read"]))
    assert r_snap.status_code == 409

    # Prepare local store with:
    # 1. A local-only dropped attempt
    # 2. A measured upgrade of unm_remote (identical prediction identity!)
    local_store = tmp_path / "local-sim-log"
    local_store.mkdir()
    local_only = _make_attempt(
        attempt_id="2026-12-01-33333333",
        what="Dropped local retry tweak",
        kept=False,
        note="Broke 503 circuit breaker",
        fixed=[],
        missed=[{"id": "test_retry_timeout", "was": "fail", "now": "fail"}],
        regressed=[{"id": "test_503_breaker", "was": "pass", "now": "fail"}],
    )
    upgraded_local = _make_attempt(
        attempt_id="2026-12-01-22222222",
        what="Initial prediction to be upgraded",
        kept=True,
        note="Measured locally",
    )
    (local_store / f"{local_only['id']}.json").write_text(json.dumps(local_only), encoding="utf-8")
    (local_store / f"{upgraded_local['id']}.json").write_text(json.dumps(upgraded_local), encoding="utf-8")

    # Spin up real uvicorn server on loopback ephemeral port and run real wisemem_agent.sync.sync_store!
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    uv_config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(uv_config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(50):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started

        monkeypatch.setenv("WISEMEM_SYNC_TEST_TOKEN", keys["a_write"])
        res = sync_store(
            local_store,
            remote=f"http://127.0.0.1:{port}/v1/repos/backend",
            token_env="WISEMEM_SYNC_TEST_TOKEN",
            direction="both",
            timeout=10.0,
        )
        assert res["ok"] is True
        assert res["pushed"] == ["2026-12-01-33333333"]
        assert res["pulled"] == ["2026-12-01-11111111"]
        assert res["upgraded_remote"] == ["2026-12-01-22222222"]
        assert res["conflicts"] == []
    finally:
        server.should_exit = True
        thread.join(timeout=5)

    # Verify cross-repo org /why and /dead-ends see the synced dropped attempt!
    r_why = client.get("/v1/orgs/org-a/why?file=src/retry.py", headers=_bearer(keys["a_read"]))
    assert r_why.status_code == 200
    assert r_why.json()["matched_count"] == 3
    assert len(r_why.json()["dropped"]) == 1

    r_dead = client.get("/v1/orgs/org-a/dead-ends", headers=_bearer(keys["a_read"]))
    assert r_dead.status_code == 200
    dead_body = r_dead.json()
    assert dead_body["count"] == 1
    assert dead_body["dead_ends"][0]["attempt_id"] == "2026-12-01-33333333"


# -- 3. GitHub App "Wise Check" Webhook ---------------------------------------


def test_github_webhook_hmac_dedup_confidentiality_and_comment_updates(tmp_path: Path) -> None:
    env = _make_test_env(tmp_path)
    client: TestClient = env["client"]
    gh_secret = env["gh_secret"]
    gh_client: FakeGitHubClient = env["gh_client"]
    keys = env["keys"]

    # Seed a dropped attempt with sensitive private note & case ID on public-optin repo.
    secret_note = "CONFIDENTIAL_CUSTOMER_LEAK_XYZ_999"
    secret_case = "test_secret_partner_northstar_ledger"
    dropped_att = _make_attempt(
        attempt_id="2026-12-01-44444444",
        what="Private prompt workaround for internal gateway",
        files=["src/retry.py"],
        predicted=[secret_case],
        kept=False,
        note=secret_note,
        fixed=[],
        missed=[{"id": secret_case, "was": "fail", "now": "fail"}],
        regressed=[{"id": "test_other_secret_case", "was": "pass", "now": "fail"}],
    )
    assert client.put(
        f"/v1/repos/public-optin/attempts/{dropped_att['id']}",
        headers=_bearer(keys["a_write"]),
        json=dropped_att,
    ).status_code == 201

    def make_pr_payload(*, repo_id: int, full_name: str, private: bool, pr_num: int = 12, sha: str = "a" * 40, action: str = "opened") -> bytes:
        return json.dumps({
            "action": action,
            "installation": {"id": 777},
            "repository": {"id": repo_id, "full_name": full_name, "private": private},
            "pull_request": {
                "number": pr_num,
                "head": {"sha": sha},
                "base": {"repo": {"id": repo_id}},
            },
        }).encode("utf-8")

    # 1. Invalid HMAC -> 401.
    raw_bad = make_pr_payload(repo_id=1001, full_name="acme/backend", private=False)
    r_bad_sig = client.post(
        "/webhooks/github",
        content=raw_bad,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "deliv-bad",
            "X-Hub-Signature-256": "sha256=deadbeef",
        },
    )
    assert r_bad_sig.status_code == 401

    # 2. Public repo WITHOUT opt-in -> skipped (consent_required), ZERO comments posted!
    raw_no_opt = make_pr_payload(repo_id=1001, full_name="acme/backend", private=False)
    r_skip = client.post(
        "/webhooks/github",
        content=raw_no_opt,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "deliv-no-opt",
            "X-Hub-Signature-256": _sign_github(gh_secret, raw_no_opt),
        },
    )
    assert r_skip.status_code == 200
    assert r_skip.json()["status"] == "skipped"
    assert r_skip.json()["reason"] == "consent_required"
    assert len(gh_client.created_comments) == 0

    # 3. Public repo WITH opt-in -> posts aggregate-only comment with honest heading, ZERO private leaks!
    gh_client.truncated = True
    raw_opt = make_pr_payload(repo_id=1002, full_name="acme/public-optin", private=False)
    r_ok = client.post(
        "/webhooks/github",
        content=raw_opt,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "deliv-opt-1",
            "X-Hub-Signature-256": _sign_github(gh_secret, raw_opt),
        },
    )
    assert r_ok.status_code == 200
    body_ok = r_ok.json()
    assert body_ok["status"] == "commented"
    assert body_ok["comment_action"] == "created"
    assert body_ok["detail_level"] == "aggregate"
    assert body_ok["truncated"] is True
    assert len(gh_client.created_comments) == 1
    posted = gh_client.created_comments[0]["body"]
    assert "## Wise Memory — Recorded Experiment History" in posted
    assert "Verified Fix Receipt" not in posted
    assert secret_note not in posted
    assert secret_case not in posted
    assert "src/retry.py" not in posted
    assert "truncated: true" in posted
    assert "https://app.wisemem.ai/orgs/org-a/repos/public-optin" in posted

    # 4. Duplicate delivery ID -> idempotent noop (no extra comment created or updated)!
    r_dup = client.post(
        "/webhooks/github",
        content=raw_opt,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "deliv-opt-1",
            "X-Hub-Signature-256": _sign_github(gh_secret, raw_opt),
        },
    )
    assert r_dup.status_code == 200
    assert r_dup.json()["status"] == "duplicate"
    assert len(gh_client.created_comments) == 1
    assert len(gh_client.updated_comments) == 0

    # 5. Subsequent synchronize event on same PR -> updates ONLY the stored bot comment ID!
    raw_sync = make_pr_payload(
        repo_id=1002,
        full_name="acme/public-optin",
        private=False,
        sha="b" * 40,
        action="synchronize",
    )
    r_upd = client.post(
        "/webhooks/github",
        content=raw_sync,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "deliv-opt-2",
            "X-Hub-Signature-256": _sign_github(gh_secret, raw_sync),
        },
    )
    assert r_upd.status_code == 200
    assert r_upd.json()["comment_action"] == "updated"
    assert len(gh_client.created_comments) == 1
    assert len(gh_client.updated_comments) == 1
    assert gh_client.updated_comments[0]["comment_id"] == gh_client.created_comments[0]["comment_id"]


# -- 4. Public Repo Grader & SVG Badge ----------------------------------------


def test_public_repo_grader_ssrf_guards_caching_badge_and_rate_limit(tmp_path: Path) -> None:
    env = _make_test_env(tmp_path, rate_limit=5)
    client: TestClient = env["client"]

    # Reject SSRF / regex attacks cleanly.
    bad_payloads = [
        {"repo": "../etc/passwd"},
        {"repo": "acme/-flag"},
        {"repo": "acme/repo.git"},
        {"repo": "https://github.com/acme/app"},
        {"repo": "http://169.254.169.254/latest"},
        {"owner": "acme", "repo": ".."},
        {"owner": "acme\n", "repo": "app"},
        {"owner": "-bad", "repo": "app"},
    ]
    for bad in bad_payloads:
        resp = client.post("/api/scan", json=bad)
        assert resp.status_code in (400, 422), f"expected rejection for {bad}, got {resp.status_code}"

    # Valid fixture scan -> produces heuristic grade, detects pytest & revert, caches in DB.
    r1 = client.post("/api/scan", json={"repo": "acme/app"})
    assert r1.status_code == 200
    data1 = r1.json()
    assert data1["cached"] is False
    assert data1["agent_readiness_grade"] in ("A", "B", "C", "D", "F")
    assert "Heuristic" in data1["heuristic_disclaimer"]
    assert "pytest" in data1["scan"]["detected_runners"]
    assert data1["scan"]["counts"]["revert_commits"] == 1
    try:
        import wisemem_agent.prune  # noqa: F401
        prune_installed = True
    except ImportError:
        prune_installed = False
    if prune_installed:
        assert data1["instruction_audit"]["available"] is True
        assert data1["instruction_audit"]["report"]["schema"] == "sim.prune.v1"
    else:
        assert data1["instruction_audit"]["available"] is False

    # Second call hits scan_cache keyed by (github_repo_id, head_sha, scanner_version).
    r2 = client.get("/api/scan/acme/app")
    assert r2.status_code == 200
    assert r2.json()["cached"] is True
    assert r2.json()["agent_readiness_grade"] == data1["agent_readiness_grade"]

    # SVG badge endpoint returns valid XML-escaped SVG.
    r_svg = client.get("/api/badge/acme/app.svg")
    assert r_svg.status_code == 200
    assert r_svg.headers["content-type"].startswith("image/svg+xml")
    assert "<svg " in r_svg.text
    assert f"Grade {data1['agent_readiness_grade']}" in r_svg.text

    # Rate limit triggers after limit (5 requests/min).
    for _ in range(3):
        client.get("/api/scan/acme/app")
    r_rl = client.get("/api/scan/acme/app")
    assert r_rl.status_code == 429


# -- 5. Interactive Model-Upgrade Workbench (Codex P2-22) ---------------------


def test_upgrade_workbench_separates_manual_review_from_test_measured_reverified(tmp_path: Path) -> None:
    env = _make_test_env(tmp_path)
    client: TestClient = env["client"]
    keys = env["keys"]

    # Attempt under older model (claude-3.5-sonnet) fixing test_retry_timeout.
    old_att = _make_attempt(
        attempt_id="2026-12-01-55555551",
        problem="retry-timeout",
        files=["src/retry.py"],
        predicted=["test_retry_timeout"],
        predicted_at="2026-12-01T10:00:00Z",
        measured_at="2026-12-01T10:05:00Z",
        results_time="2026-12-01T10:04:00Z",
        kept=True,
        model="claude-3.5-sonnet",
    )
    assert client.put(
        f"/v1/repos/backend/attempts/{old_att['id']}",
        headers=_bearer(keys["a_write"]),
        json=old_att,
    ).status_code == 201

    # Initially: reverified=False, review_status="pending_review".
    r_wb1 = client.get(
        "/api/orgs/org-a/upgrade-workbench?target_model=claude-4-sonnet",
        headers=_bearer(keys["a_read"]),
    )
    assert r_wb1.status_code == 200
    items1 = r_wb1.json()["items"]
    assert len(items1) == 1
    assert items1[0]["reverified"] is False
    assert items1[0]["review_status"] == "pending_review"

    # Manual acknowledgment MUST NOT mark reverified=True!
    r_rev = client.post(
        "/api/orgs/org-a/upgrade-workbench/reviews",
        headers=_bearer(keys["a_write"]),
        json={
            "repo_id": "backend",
            "attempt_id": old_att["id"],
            "target_model": "claude-4-sonnet",
            "review_status": "acknowledged",
            "note": "Queued for Friday regression branch",
        },
    )
    assert r_rev.status_code == 200

    r_wb2 = client.get(
        "/api/orgs/org-a/upgrade-workbench?target_model=claude-4-sonnet",
        headers=_bearer(keys["a_read"]),
    )
    item2 = r_wb2.json()["items"][0]
    assert item2["review_status"] == "acknowledged"
    assert item2["reverified"] is False  # Strictly separated!

    # A kept run under claude-4-sonnet with kept_without_fix (0 fixed cases) MUST NOT reverify!
    no_fix_att = _make_attempt(
        attempt_id="2026-12-02-55555552",
        problem="retry-timeout",
        files=["src/retry.py"],
        predicted=["test_retry_timeout"],
        predicted_at="2026-12-02T10:00:00Z",
        measured_at="2026-12-02T10:05:00Z",
        results_time="2026-12-02T10:04:00Z",
        kept=True,
        model="claude-4-sonnet",
        fixed=[],
        already_passing=["test_retry_timeout"],
    )
    assert client.put(
        f"/v1/repos/backend/attempts/{no_fix_att['id']}",
        headers=_bearer(keys["a_write"]),
        json=no_fix_att,
    ).status_code == 201

    r_wb3 = client.get(
        "/api/orgs/org-a/upgrade-workbench?target_model=claude-4-sonnet",
        headers=_bearer(keys["a_read"]),
    )
    item3 = next(i for i in r_wb3.json()["items"] if i["attempt_id"] == old_att["id"])
    assert item3["reverified"] is False  # kept_without_fix rejected!

    # A strictly newer clean kept run under claude-4-sonnet fixing test_retry_timeout DOES reverify!
    clean_verify = _make_attempt(
        attempt_id="2026-12-03-55555553",
        problem="retry-timeout",
        files=["src/retry.py", "src/client.py"],
        predicted=["test_retry_timeout"],
        predicted_at="2026-12-03T10:00:00Z",
        measured_at="2026-12-03T10:05:00Z",
        results_time="2026-12-03T10:04:00Z",
        kept=True,
        model="claude-4-sonnet",
    )
    assert client.put(
        f"/v1/repos/backend/attempts/{clean_verify['id']}",
        headers=_bearer(keys["a_write"]),
        json=clean_verify,
    ).status_code == 201

    r_wb4 = client.get(
        "/api/orgs/org-a/upgrade-workbench?target_model=claude-4-sonnet",
        headers=_bearer(keys["a_read"]),
    )
    item4 = next(i for i in r_wb4.json()["items"] if i["attempt_id"] == old_att["id"])
    assert item4["reverified"] is True
    assert item4["reverified_by_attempt_id"] == clean_verify["id"]
    assert item4["review_status"] == "acknowledged"


# -- 6. Stateless Read-Only Remote MCP (POST /mcp) ----------------------------


def test_remote_mcp_origin_auth_readonly_and_explicit_model_guards(tmp_path: Path) -> None:
    env = _make_test_env(tmp_path)
    client: TestClient = env["client"]
    keys = env["keys"]

    att = _make_attempt(attempt_id="2026-12-01-66666661", model="claude-3.5-sonnet")
    assert client.put(
        f"/v1/repos/backend/attempts/{att['id']}",
        headers=_bearer(keys["a_write"]),
        json=att,
    ).status_code == 201

    # Bad Origin -> 403.
    r_bad_origin = client.post(
        "/mcp",
        headers={**_bearer(keys["a_read"]), "Origin": "https://evil.example"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )
    assert r_bad_origin.status_code == 403

    # Unauthenticated -> 401.
    r_no_auth = client.post(
        "/mcp",
        headers={"Origin": "https://wisemem.ai"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )
    assert r_no_auth.status_code == 401

    # initialize & tools/list -> pinned protocol header + ONLY 3 read-only tools.
    r_init = client.post(
        "/mcp",
        headers={**_bearer(keys["a_read"]), "Origin": "https://wisemem.ai"},
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
    )
    assert r_init.status_code == 200
    assert r_init.headers["mcp-protocol-version"] == "2025-03-26"
    assert r_init.json()["result"]["protocolVersion"] == "2025-03-26"

    r_list = client.post(
        "/mcp",
        headers=_bearer(keys["a_read"]),
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )
    tool_names = [t["name"] for t in r_list.json()["result"]["tools"]]
    assert tool_names == ["wisemem_why", "wisemem_tldr", "wisemem_upgrade_plan"]

    # Write tool or unknown tool rejected.
    for bad_tool in ("wisemem_predict", "wisemem_measure", "evil_tool"):
        r_wt = client.post(
            "/mcp",
            headers=_bearer(keys["a_write"]),
            json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": bad_tool, "arguments": {}}},
        )
        assert r_wt.status_code == 200
        assert r_wt.json()["result"]["isError"] is True

    # Unknown properties rejected.
    r_extra = client.post(
        "/mcp",
        headers=_bearer(keys["a_read"]),
        json={
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "wisemem_why", "arguments": {"repo_id": "backend", "problem": "retry-timeout", "store_path": "/etc"}},
        },
    )
    assert r_extra.json()["result"]["isError"] is True

    # Filesystem path in repo_id or files rejected.
    r_path = client.post(
        "/mcp",
        headers=_bearer(keys["a_read"]),
        json={
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "wisemem_why", "arguments": {"repo_id": "../secret", "files": ["/etc/passwd"]}},
        },
    )
    assert r_path.json()["result"]["isError"] is True

    # Missing model on wisemem_upgrade_plan rejected (never falls back to host $HOME/env!).
    r_no_model = client.post(
        "/mcp",
        headers=_bearer(keys["a_read"]),
        json={
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "wisemem_upgrade_plan", "arguments": {"repo_id": "backend"}},
        },
    )
    assert r_no_model.json()["result"]["isError"] is True

    # Valid calls succeed for all 3 tools!
    r_why = client.post(
        "/mcp",
        headers=_bearer(keys["a_read"]),
        json={
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "wisemem_why", "arguments": {"repo_id": "backend", "files": ["src/retry.py"]}},
        },
    )
    assert r_why.json()["result"]["isError"] is False
    parsed_why = json.loads(r_why.json()["result"]["content"][0]["text"])
    assert parsed_why["matched_count"] == 1

    r_tldr = client.post(
        "/mcp",
        headers=_bearer(keys["a_read"]),
        json={
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {"name": "wisemem_tldr", "arguments": {"repo_id": "backend"}},
        },
    )
    assert r_tldr.json()["result"]["isError"] is False
    parsed_tldr = json.loads(r_tldr.json()["result"]["content"][0]["text"])
    assert parsed_tldr["counts"]["worked"] == 1

    r_up = client.post(
        "/mcp",
        headers=_bearer(keys["a_read"]),
        json={
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "wisemem_upgrade_plan", "arguments": {"repo_id": "backend", "model": "claude-4-sonnet"}},
        },
    )
    assert r_up.json()["result"]["isError"] is False
    parsed_up = json.loads(r_up.json()["result"]["content"][0]["text"])
    assert parsed_up["reference"]["auto_detected"] is False
    assert parsed_up["counts"]["different_setting_kept"] == 1


# -- 7. Stripe Billing Webhook (Codex P1-20) ----------------------------------


def test_stripe_webhook_signature_tolerance_price_allowlist_and_lifecycle(tmp_path: Path) -> None:
    env = _make_test_env(tmp_path)
    client: TestClient = env["client"]
    db: Database = env["db"]
    secret = env["stripe_secret"]

    def post_stripe(payload: dict[str, Any], *, ts: int | None = None, sig_override: str | None = None):
        raw = json.dumps(payload).encode("utf-8")
        sig = sig_override if sig_override is not None else _sign_stripe(secret, raw, ts=ts)
        return client.post(
            "/webhooks/stripe",
            content=raw,
            headers={"Content-Type": "application/json", "Stripe-Signature": sig},
        )

    checkout_ev = {
        "id": "evt_checkout_1",
        "type": "checkout.session.completed",
        "created": 1700000100,
        "data": {
            "object": {
                "id": "cs_test_1",
                "payment_status": "paid",
                "customer": "cus_org_a_1",
                "subscription": "sub_org_a_1",
                "metadata": {"org_id": "org_a", "price_id": "price_pro_v1"},
            }
        },
    }

    # Invalid signature -> 401.
    assert post_stripe(checkout_ev, sig_override="t=1700000000,v1=bad").status_code == 401

    # Stale timestamp (> 300s) -> 401.
    assert post_stripe(checkout_ev, ts=int(time.time()) - 600).status_code == 401

    # Unallowlisted price ID -> 400.
    bad_price_ev = {
        "id": "evt_bad_price",
        "type": "checkout.session.completed",
        "created": 1700000101,
        "data": {
            "object": {
                "id": "cs_test_bad",
                "payment_status": "paid",
                "customer": "cus_org_a_1",
                "subscription": "sub_org_a_1",
                "metadata": {"org_id": "org_a", "price_id": "price_evil_free_enterprise"},
            }
        },
    }
    assert post_stripe(bad_price_ev).status_code == 400
    assert db.get_org("org_a")["plan"] == "free"

    # Valid checkout.session.completed -> upgrades org_a to pro.
    r_ok = post_stripe(checkout_ev)
    assert r_ok.status_code == 200
    assert db.get_org("org_a")["plan"] == "pro"
    assert db.get_org("org_a")["stripe_customer_id"] == "cus_org_a_1"

    # Duplicate replay -> idempotent noop.
    r_dup = post_stripe(checkout_ev)
    assert r_dup.status_code == 200
    assert r_dup.json()["status"] == "duplicate"

    # Cross-tenant mismatch (org_a customer claiming metadata.org_id=org_b) -> 403!
    hijack_ev = {
        "id": "evt_hijack_1",
        "type": "customer.subscription.updated",
        "data": {
            "object": {
                "id": "sub_org_a_1",
                "customer": "cus_org_a_1",
                "status": "active",
                "metadata": {"org_id": "org_b"},
                "items": {"data": [{"price": {"id": "price_team_v1"}}]},
            }
        },
    }
    assert post_stripe(hijack_ev).status_code == 403

    # Valid subscription upgrade -> team.
    upd_ev = {
        "id": "evt_sub_upd_1",
        "type": "customer.subscription.updated",
        "created": 1700000200,
        "data": {
            "object": {
                "id": "sub_org_a_1",
                "customer": "cus_org_a_1",
                "status": "active",
                "items": {"data": [{"price": {"id": "price_team_v1"}}]},
            }
        },
    }
    assert post_stripe(upd_ev).status_code == 200
    assert db.get_org("org_a")["plan"] == "team"

    # invoice.payment_failed -> past_due.
    fail_ev = {
        "id": "evt_inv_fail_1",
        "type": "invoice.payment_failed",
        "created": 1700000300,
        "data": {"object": {"customer": "cus_org_a_1", "subscription": "sub_org_a_1"}},
    }
    assert post_stripe(fail_ev).status_code == 200
    assert db.get_org("org_a")["subscription_status"] == "past_due"

    # customer.subscription.deleted -> downgrades to free + canceled.
    del_ev = {
        "id": "evt_sub_del_1",
        "type": "customer.subscription.deleted",
        "created": 1700000400,
        "data": {"object": {"id": "sub_org_a_1", "customer": "cus_org_a_1"}},
    }
    assert post_stripe(del_ev).status_code == 200
    org_after = db.get_org("org_a")
    assert org_after["plan"] == "free"
    assert org_after["subscription_status"] == "canceled"


# -- 8. Additional Hardening Checks (Pagination, MCP Env Isolation, Postgres Adapter) --


def test_pagination_mcp_env_isolation_and_postgres_placeholder_adapter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from wisemem_saas.db import _CursorAdapter

    adapter = _CursorAdapter(conn=None, dialect="postgres")
    assert adapter._adapt("SELECT * FROM attempts WHERE org_id = ? AND repo_id = ?") == (
        "SELECT * FROM attempts WHERE org_id = %s AND repo_id = %s"
    )

    env = _make_test_env(tmp_path)
    client: TestClient = env["client"]
    keys = env["keys"]

    # Seed 3 attempts and walk page-by-page using cursor `after` + `snapshot`.
    ids = ["2026-12-01-aaaaaaaa", "2026-12-01-bbbbbbbb", "2026-12-01-cccccccc"]
    for aid in ids:
        att = _make_attempt(attempt_id=aid)
        assert client.put(
            f"/v1/repos/backend/attempts/{aid}",
            headers=_bearer(keys["a_write"]),
            json=att,
        ).status_code == 201

    seen: list[str] = []
    after: str | None = None
    snapshot: str | None = None
    while True:
        params = ["limit=1"]
        if after:
            params.append(f"after={after}")
        if snapshot:
            params.append(f"snapshot={snapshot}")
        resp = client.get(f"/v1/repos/backend/attempts?{'&'.join(params)}", headers=_bearer(keys["a_read"]))
        assert resp.status_code == 200
        page = resp.json()
        snapshot = page["store_etag"]
        seen.extend(row["attempt"]["id"] for row in page["attempts"])
        if not page["has_more"]:
            break
        after = page["next_cursor"]
    assert seen == ids

    # Even if WISEMEM_MODEL is set in host env, remote MCP MUST require explicit `model` arg.
    monkeypatch.setenv("WISEMEM_MODEL", "host-leaked-model")
    r_mcp = client.post(
        "/mcp",
        headers=_bearer(keys["a_read"]),
        json={
            "jsonrpc": "2.0",
            "id": 99,
            "method": "tools/call",
            "params": {"name": "wisemem_upgrade_plan", "arguments": {"repo_id": "backend"}},
        },
    )
    assert r_mcp.status_code == 200
    assert r_mcp.json()["result"]["isError"] is True

    # Request > 128 KiB to /mcp is rejected with 413.
    oversized = b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"pad":"' + (b"x" * (130 * 1024)) + b'"}}'
    r_big = client.post(
        "/mcp",
        headers={**_bearer(keys["a_read"]), "Content-Type": "application/json"},
        content=oversized,
    )
    assert r_big.status_code == 413

    # Dotted repo names work on badge endpoint while `.git` suffix is still rejected.
    r_dot = client.get("/api/badge/acme/app.git.svg")
    assert r_dot.status_code == 400


def test_codex_part_b_webhook_retry_cors_and_64bit_ids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _make_test_env(tmp_path)
    client: TestClient = env["client"]
    db: Database = env["db"]
    gh_client: FakeGitHubClient = env["gh_client"]
    gh_secret: str = env["gh_secret"]
    stripe_secret: str = env["stripe_secret"]

    # 1. Grader CORS preflight OPTIONS succeeds for allowed origin and rejects disallowed origin.
    r_opt_ok = client.options(
        "/api/scan",
        headers={
            "Origin": "https://wisemem.ai",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "Content-Type",
        },
    )
    assert r_opt_ok.status_code == 204
    assert r_opt_ok.headers.get("access-control-allow-origin") == "https://wisemem.ai"
    assert "POST" in (r_opt_ok.headers.get("access-control-allow-methods") or "")

    r_opt_bad = client.options(
        "/api/scan",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"},
    )
    assert r_opt_bad.status_code == 403

    # 2. Failed GitHub webhook marks delivery 'failed' and succeeds on retry with 64-bit comment_id!
    raw_gh = json.dumps({
        "action": "opened",
        "installation": {"id": 777},
        "repository": {"id": 1002, "full_name": "acme/public-optin", "private": False},
        "pull_request": {"number": 55, "head": {"sha": "c" * 40}, "base": {"repo": {"id": 1002}}},
    }).encode("utf-8")
    gh_headers = {
        "Content-Type": "application/json",
        "X-GitHub-Event": "pull_request",
        "X-GitHub-Delivery": "deliv-retry-1",
        "X-Hub-Signature-256": _sign_github(gh_secret, raw_gh),
    }

    orig_list = gh_client.list_pr_files
    calls = {"n": 0}

    def flaky_list(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient GitHub 503")
        return orig_list(**kwargs)

    gh_client.list_pr_files = flaky_list  # type: ignore[method-assign]
    gh_client._next_comment_id = 3_500_000_001  # 64-bit comment ID (> 2^31)

    r_fail = client.post("/webhooks/github", content=raw_gh, headers=gh_headers)
    assert r_fail.status_code == 502
    assert db.get_webhook_delivery(provider="github", delivery_id="deliv-retry-1")["status"] == "failed"

    r_retry = client.post("/webhooks/github", content=raw_gh, headers=gh_headers)
    assert r_retry.status_code == 200
    assert r_retry.json()["status"] == "commented"
    assert r_retry.json()["comment_id"] == 3_500_000_001

    # Once succeeded, a third delivery IS deduplicated.
    r_dup = client.post("/webhooks/github", content=raw_gh, headers=gh_headers)
    assert r_dup.status_code == 200
    assert r_dup.json()["status"] == "duplicate"

    # 3. Failed Stripe webhook marks delivery 'failed' and succeeds on retry.
    stripe_raw = json.dumps({
        "id": "evt_retry_1",
        "type": "invoice.payment_failed",
        "data": {"object": {"customer": "cus_retry", "metadata": {"org_id": "org_a"}}},
    }).encode("utf-8")
    stripe_headers = {
        "Content-Type": "application/json",
        "Stripe-Signature": _sign_stripe(stripe_secret, stripe_raw),
    }

    orig_apply = db.apply_stripe_billing_event
    s_calls = {"n": 0}

    def flaky_billing(*args, **kwargs):
        s_calls["n"] += 1
        if s_calls["n"] == 1:
            raise RuntimeError("transient DB error")
        return orig_apply(*args, **kwargs)

    monkeypatch.setattr(db, "apply_stripe_billing_event", flaky_billing)
    r_sfail = client.post("/webhooks/stripe", content=stripe_raw, headers=stripe_headers)
    assert r_sfail.status_code == 500
    assert db.get_webhook_delivery(provider="stripe", delivery_id="evt_retry_1")["status"] == "failed"

    r_sretry = client.post("/webhooks/stripe", content=stripe_raw, headers=stripe_headers)
    assert r_sretry.status_code == 200
    assert r_sretry.json()["status"] == "processed"
    assert db.get_org("org_a")["subscription_status"] == "past_due"


# -- 9. Round 2 Part B P1 & P2 Regression Suite -------------------------------


def test_p1_1_webhook_leases_expiry_ownership_and_post_claim_lookup_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_test_env(tmp_path)
    client: TestClient = env["client"]
    db: Database = env["db"]
    gh_secret: str = env["gh_secret"]
    stripe_secret: str = env["stripe_secret"]

    # 1. Lease mechanics: active lease blocks concurrent claim; expired lease is reclaimed; stale token rejected!
    t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    out1, tok1 = db.claim_webhook_delivery(
        provider="github",
        delivery_id="lease-test-1",
        payload_sha256="a" * 64,
        lease_seconds=60.0,
        now_dt=t0,
    )
    assert out1 == "claimed" and tok1 is not None
    # Active lease -> cannot reclaim at t0 + 30s, reports "in_progress" (NOT "completed"!).
    out_active, tok_active = db.claim_webhook_delivery(
        provider="github",
        delivery_id="lease-test-1",
        payload_sha256="a" * 64,
        lease_seconds=60.0,
        now_dt=t0 + timedelta(seconds=30),
    )
    assert out_active == "in_progress" and tok_active is None
    # Expired lease (simulating worker crash) -> reclaimed at t0 + 61s!
    out2, tok2 = db.claim_webhook_delivery(
        provider="github",
        delivery_id="lease-test-1",
        payload_sha256="a" * 64,
        lease_seconds=60.0,
        now_dt=t0 + timedelta(seconds=61),
    )
    assert out2 == "claimed" and tok2 is not None and tok2 != tok1
    # Stale worker (tok1) cannot clobber worker 2's delivery status!
    assert db.complete_webhook_delivery(
        provider="github", delivery_id="lease-test-1", lease_token=tok1, status="failed"
    ) is False
    # Current owner (tok2) completes cleanly!
    assert db.complete_webhook_delivery(
        provider="github", delivery_id="lease-test-1", lease_token=tok2, status="comment_created"
    ) is True
    assert db.get_webhook_delivery(provider="github", delivery_id="lease-test-1")["status"] == "comment_created"
    # Completed delivery reports "completed"!
    out_done, tok_done = db.claim_webhook_delivery(
        provider="github",
        delivery_id="lease-test-1",
        payload_sha256="a" * 64,
        lease_seconds=60.0,
        now_dt=t0 + timedelta(seconds=62),
    )
    assert out_done == "completed" and tok_done is None

    # 2. GitHub post-claim repo lookup failure -> 502 + 'failed' -> redelivery succeeds!
    raw_gh = json.dumps({
        "action": "opened",
        "installation": {"id": 777},
        "repository": {"id": 1002, "full_name": "acme/public-optin", "private": False},
        "pull_request": {"number": 88, "head": {"sha": "d" * 40}, "base": {"repo": {"id": 1002}}},
    }).encode("utf-8")
    gh_headers = {
        "Content-Type": "application/json",
        "X-GitHub-Event": "pull_request",
        "X-GitHub-Delivery": "deliv-lookup-err-1",
        "X-Hub-Signature-256": _sign_github(gh_secret, raw_gh),
    }
    orig_find = db.find_repo_by_github
    gh_calls = {"n": 0}

    def flaky_find(**kwargs):
        gh_calls["n"] += 1
        if gh_calls["n"] == 1:
            raise RuntimeError("transient DB disconnect during repo lookup")
        return orig_find(**kwargs)

    monkeypatch.setattr(db, "find_repo_by_github", flaky_find)
    r1 = client.post("/webhooks/github", content=raw_gh, headers=gh_headers)
    assert r1.status_code == 502
    assert db.get_webhook_delivery(provider="github", delivery_id="deliv-lookup-err-1")["status"] == "failed"

    r2 = client.post("/webhooks/github", content=raw_gh, headers=gh_headers)
    assert r2.status_code == 200
    assert r2.json()["status"] == "commented"

    # 3. Stripe post-claim org lookup failure -> 500 + 'failed' -> redelivery succeeds!
    stripe_raw = json.dumps({
        "id": "evt_lookup_err_1",
        "type": "invoice.payment_failed",
        "created": 1700001000,
        "data": {"object": {"customer": "cus_lookup", "metadata": {"org_id": "org_a"}}},
    }).encode("utf-8")
    stripe_headers = {
        "Content-Type": "application/json",
        "Stripe-Signature": _sign_stripe(stripe_secret, stripe_raw),
    }
    orig_get_org = db.get_org
    st_calls = {"n": 0}

    def flaky_org(org_id):
        st_calls["n"] += 1
        if st_calls["n"] == 1:
            raise RuntimeError("transient DB disconnect during org lookup")
        return orig_get_org(org_id)

    monkeypatch.setattr(db, "get_org", flaky_org)
    rs1 = client.post("/webhooks/stripe", content=stripe_raw, headers=stripe_headers)
    assert rs1.status_code == 500
    assert db.get_webhook_delivery(provider="stripe", delivery_id="evt_lookup_err_1")["status"] == "failed"

    rs2 = client.post("/webhooks/stripe", content=stripe_raw, headers=stripe_headers)
    assert rs2.status_code == 200
    assert rs2.json()["status"] == "processed"


def test_p1_2_and_p1_3_stripe_out_of_order_superseded_sub_unpaid_async_and_line_items(tmp_path: Path) -> None:
    env = _make_test_env(tmp_path)
    app = env["app"]
    client: TestClient = env["client"]
    db: Database = env["db"]
    secret: str = env["stripe_secret"]

    stripe_api = FakeStripeAPIClient({
        "cs_lookup_pro": [{"price": {"id": "price_pro_v1"}}],
        "cs_lookup_team": [{"price": {"id": "price_team_v1"}}],
    })
    app.state.stripe_client = stripe_api

    def post_stripe(payload: dict[str, Any]):
        raw = json.dumps(payload).encode("utf-8")
        return client.post(
            "/webhooks/stripe",
            content=raw,
            headers={"Content-Type": "application/json", "Stripe-Signature": _sign_stripe(secret, raw)},
        )

    # 1. Missing payment_status -> rejected 400 (fail-closed!).
    r_missing_ps = post_stripe({
        "id": "evt_missing_ps",
        "type": "checkout.session.completed",
        "created": 1700000010,
        "data": {
            "object": {
                "id": "cs_no_ps",
                "customer": "cus_a",
                "subscription": "sub_a",
                "metadata": {"org_id": "org_a", "price_id": "price_pro_v1"},
            }
        },
    })
    assert r_missing_ps.status_code == 400
    assert db.get_org("org_a")["plan"] == "free"

    # 2. Checkout with payment_status="unpaid" -> pending_payment, plan stays "free"!
    r_unpaid = post_stripe({
        "id": "evt_unpaid_1",
        "type": "checkout.session.completed",
        "created": 1700000100,
        "data": {
            "object": {
                "id": "cs_lookup_pro",
                "payment_status": "unpaid",
                "customer": "cus_a",
                "subscription": "sub_A",
                "metadata": {"org_id": "org_a"},
            }
        },
    })
    assert r_unpaid.status_code == 200
    org_after_unpaid = db.get_org("org_a")
    assert org_after_unpaid["plan"] == "free"
    assert org_after_unpaid["subscription_status"] == "pending_payment"

    # 3. Async payment failed -> payment_failed, plan STILL "free"!
    r_async_fail = post_stripe({
        "id": "evt_async_fail_1",
        "type": "checkout.session.async_payment_failed",
        "created": 1700000150,
        "data": {
            "object": {
                "id": "cs_lookup_pro",
                "customer": "cus_a",
                "subscription": "sub_A",
                "metadata": {"org_id": "org_a"},
            }
        },
    })
    assert r_async_fail.status_code == 200
    assert db.get_org("org_a")["plan"] == "free"
    assert db.get_org("org_a")["subscription_status"] == "payment_failed"

    # 4. Async payment succeeded WITHOUT inline line_items/price_id -> fetches via StripeAPIClient & activates sub_A!
    r_async_ok = post_stripe({
        "id": "evt_async_ok_1",
        "type": "checkout.session.async_payment_succeeded",
        "created": 1700000200,
        "data": {
            "object": {
                "id": "cs_lookup_pro",
                "customer": "cus_a",
                "subscription": "sub_A",
                "metadata": {"org_id": "org_a"},
            }
        },
    })
    assert r_async_ok.status_code == 200
    assert "cs_lookup_pro" in stripe_api.calls
    assert db.get_org("org_a")["plan"] == "pro"
    assert db.get_org("org_a")["subscription_status"] == "active"
    assert db.get_org("org_a")["stripe_subscription_id"] == "sub_A"

    # 5. Activate replacement subscription B (paid checkout using StripeAPIClient lookup, no_payment_required also tested!).
    r_sub_b = post_stripe({
        "id": "evt_sub_b_activate",
        "type": "checkout.session.completed",
        "created": 1700000300,
        "data": {
            "object": {
                "id": "cs_lookup_team",
                "payment_status": "no_payment_required",
                "customer": "cus_a",
                "subscription": "sub_B",
                "metadata": {"org_id": "org_a"},
            }
        },
    })
    assert r_sub_b.status_code == 200
    assert db.get_org("org_a")["plan"] == "team"
    assert db.get_org("org_a")["stripe_subscription_id"] == "sub_B"
    assert db.get_org("org_a")["subscription_status"] == "active"

    # 6. Deliver delayed deletion of old subscription A (even with a LATER created timestamp!) -> MUST NOT cancel B!
    r_del_a = post_stripe({
        "id": "evt_sub_a_deleted_late",
        "type": "customer.subscription.deleted",
        "created": 1700000350,
        "data": {"object": {"id": "sub_A", "customer": "cus_a"}},
    })
    assert r_del_a.status_code == 200
    assert r_del_a.json()["status"] == "ignored_superseded_subscription"
    org_still_b = db.get_org("org_a")
    assert org_still_b["plan"] == "team"
    assert org_still_b["subscription_status"] == "active"
    assert org_still_b["stripe_subscription_id"] == "sub_B"

    # 7. Delayed update & invoice failure for old subscription A -> ALSO ignored_superseded_subscription!
    r_upd_a = post_stripe({
        "id": "evt_sub_a_upd_late",
        "type": "customer.subscription.updated",
        "created": 1700000360,
        "data": {
            "object": {
                "id": "sub_A",
                "customer": "cus_a",
                "status": "past_due",
                "items": {"data": [{"price": {"id": "price_pro_v1"}}]},
            }
        },
    })
    assert r_upd_a.status_code == 200
    assert r_upd_a.json()["status"] == "ignored_superseded_subscription"

    r_inv_a = post_stripe({
        "id": "evt_inv_a_fail_late",
        "type": "invoice.payment_failed",
        "created": 1700000370,
        "data": {"object": {"customer": "cus_a", "subscription": "sub_A"}},
    })
    assert r_inv_a.status_code == 200
    assert r_inv_a.json()["status"] == "ignored_superseded_subscription"
    assert db.get_org("org_a")["subscription_status"] == "active"

    # 8. Out-of-order stale event (created < 1700000300) for sub_B -> ignored_stale!
    r_stale_b = post_stripe({
        "id": "evt_sub_b_stale",
        "type": "invoice.payment_failed",
        "created": 1700000250,
        "data": {"object": {"customer": "cus_a", "subscription": "sub_B"}},
    })
    assert r_stale_b.status_code == 200
    assert r_stale_b.json()["status"] == "ignored_stale"
    assert db.get_org("org_a")["subscription_status"] == "active"


def test_p1_4_unique_github_binding_and_legacy_migration_rejection(tmp_path: Path) -> None:
    env = _make_test_env(tmp_path)
    db: Database = env["db"]

    # Org B cannot bind the same (github_repo_id=1001, installation_id=777) already bound to Org A!
    with pytest.raises(sqlite3.IntegrityError):
        db.create_repo(
            org_id="org_b",
            repo_id="stolen-binding",
            full_name="beta/stolen",
            github_repo_id=1001,
            installation_id=777,
        )

    # Multiple repos without GitHub bindings (NULLs) ARE allowed.
    db.create_repo(org_id="org_a", repo_id="local-only-1", full_name="acme/local-1")
    db.create_repo(org_id="org_b", repo_id="local-only-2", full_name="beta/local-2")

    # Legacy DB with pre-existing duplicate GitHub bindings fails migration loudly with SimError!
    legacy_path = tmp_path / "legacy_dup.db"
    conn = sqlite3.connect(legacy_path)
    conn.executescript(
        """
        CREATE TABLE orgs (
            id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE, plan TEXT NOT NULL DEFAULT 'free',
            stripe_customer_id TEXT UNIQUE, stripe_subscription_id TEXT UNIQUE,
            subscription_status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL
        );
        CREATE TABLE repos (
            org_id TEXT NOT NULL, repo_id TEXT NOT NULL, full_name TEXT NOT NULL,
            github_repo_id BIGINT, installation_id BIGINT,
            public_pr_comments_enabled INTEGER NOT NULL DEFAULT 0,
            comment_detail_level TEXT NOT NULL DEFAULT 'aggregate',
            PRIMARY KEY (org_id, repo_id)
        );
        INSERT INTO orgs VALUES ('o1', 'o1', 'free', NULL, NULL, 'active', '2026-12-01T00:00:00Z');
        INSERT INTO orgs VALUES ('o2', 'o2', 'free', NULL, NULL, 'active', '2026-12-01T00:00:00Z');
        INSERT INTO repos VALUES ('o1', 'r1', 'acme/dup', 5555, 999, 0, 'aggregate');
        INSERT INTO repos VALUES ('o2', 'r2', 'acme/dup', 5555, 999, 0, 'aggregate');
        """
    )
    conn.commit()
    conn.close()

    with pytest.raises(SimError, match="ambiguous existing GitHub repository binding"):
        Database(f"sqlite:///{legacy_path}")

    # Clean legacy DB (no duplicates, missing new columns) migrates cleanly!
    clean_legacy_path = tmp_path / "legacy_clean.db"
    conn2 = sqlite3.connect(clean_legacy_path)
    conn2.executescript(
        """
        CREATE TABLE orgs (
            id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE, plan TEXT NOT NULL DEFAULT 'free',
            stripe_customer_id TEXT UNIQUE, stripe_subscription_id TEXT UNIQUE,
            subscription_status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL
        );
        CREATE TABLE webhook_deliveries (
            provider TEXT NOT NULL, delivery_id TEXT NOT NULL, payload_sha256 TEXT NOT NULL,
            status TEXT NOT NULL, received_at TEXT NOT NULL,
            PRIMARY KEY (provider, delivery_id)
        );
        """
    )
    conn2.commit()
    conn2.close()
    migrated = Database(f"sqlite:///{clean_legacy_path}")
    out, tok = migrated.claim_webhook_delivery(provider="github", delivery_id="m1", payload_sha256="b" * 64)
    assert out == "claimed" and tok is not None
    migrated.close()


def test_p1_5_non_blocking_async_handlers_do_not_stall_event_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _make_test_env(tmp_path)
    app = env["app"]
    gh_client: FakeGitHubClient = env["gh_client"]
    gh_secret: str = env["gh_secret"]

    orig_scan = app.state.grader.scan_public_repo

    def slow_scan(owner: str, repo: str, *, client_key: str):
        time.sleep(0.22)
        return orig_scan(owner, repo, client_key=client_key)

    monkeypatch.setattr(app.state.grader, "scan_public_repo", slow_scan)

    async def measure_timer_during_post_scan() -> tuple[int, float]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            t_start = time.monotonic()

            async def timer() -> float:
                await asyncio.sleep(0.04)
                return time.monotonic() - t_start

            scan_task = asyncio.create_task(ac.post("/api/scan", json={"repo": "acme/app"}))
            timer_task = asyncio.create_task(timer())
            timer_elapsed = await timer_task
            scan_resp = await scan_task
            return scan_resp.status_code, timer_elapsed

    status_code, timer_elapsed = asyncio.run(measure_timer_during_post_scan())
    assert status_code == 200
    assert timer_elapsed < 0.14, f"40ms async timer stalled to {timer_elapsed:.3f}s during 220ms POST /api/scan"

    # Also verify POST /webhooks/github does not stall the event loop during slow GitHub HTTP calls!
    orig_list = gh_client.list_pr_files

    def slow_list(**kwargs):
        time.sleep(0.22)
        return orig_list(**kwargs)

    gh_client.list_pr_files = slow_list  # type: ignore[method-assign]
    raw_gh = json.dumps({
        "action": "opened",
        "installation": {"id": 777},
        "repository": {"id": 1002, "full_name": "acme/public-optin", "private": False},
        "pull_request": {"number": 91, "head": {"sha": "e" * 40}, "base": {"repo": {"id": 1002}}},
    }).encode("utf-8")

    async def measure_timer_during_webhook() -> tuple[int, float]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            t_start = time.monotonic()

            async def timer() -> float:
                await asyncio.sleep(0.04)
                return time.monotonic() - t_start

            wh_task = asyncio.create_task(
                ac.post(
                    "/webhooks/github",
                    content=raw_gh,
                    headers={
                        "Content-Type": "application/json",
                        "X-GitHub-Event": "pull_request",
                        "X-GitHub-Delivery": "deliv-async-1",
                        "X-Hub-Signature-256": _sign_github(gh_secret, raw_gh),
                    },
                )
            )
            timer_task = asyncio.create_task(timer())
            timer_elapsed_wh = await timer_task
            wh_resp = await wh_task
            return wh_resp.status_code, timer_elapsed_wh

    wh_status, wh_timer = asyncio.run(measure_timer_during_webhook())
    assert wh_status == 200
    assert wh_timer < 0.14, f"40ms async timer stalled to {wh_timer:.3f}s during 220ms POST /webhooks/github"


def test_p2_6_and_p2_7_postgres_bigint_migrations_and_repo_row_locking(tmp_path: Path) -> None:
    from contextlib import contextmanager
    from wisemem_saas.db import _POSTGRES_BIGINT_MIGRATIONS

    executed_sql: list[str] = []

    class FakePgCursor:
        def execute(self, sql: str, params=()):
            executed_sql.append(sql)
            return self

        def close(self) -> None:
            pass

        def fetchone(self, sql: str, params=()):
            executed_sql.append(sql)
            if "GROUP BY github_repo_id" in sql:
                return None
            if "FROM repos WHERE org_id" in sql:
                return {"repo_id": "backend"}
            if "SELECT COUNT(*)" in sql:
                return {"cnt": 0}
            return None

        def fetchall(self, sql: str, params=()):
            executed_sql.append(sql)
            return []

        rowcount = 1

    pg_db = object.__new__(Database)
    pg_db.dialect = "postgres"
    pg_db.database_url = "postgresql://test"
    pg_db._lock = threading.RLock()
    pg_db._sqlite_conn = None
    pg_db._sqlite_path = None

    @contextmanager
    def fake_tx(*, write: bool = False, isolation: str | None = None):
        yield FakePgCursor()

    pg_db.transaction = fake_tx  # type: ignore[method-assign]
    pg_db.init_schema()

    for migration_sql in _POSTGRES_BIGINT_MIGRATIONS:
        assert migration_sql in executed_sql

    # Verify upsert_attempt_cas issues SELECT ... FROM repos ... FOR UPDATE on Postgres!
    executed_sql.clear()
    att = _make_attempt(attempt_id="2026-12-01-99999991")
    pg_db.upsert_attempt_cas(org_id="org_a", repo_id="backend", attempt=att, max_attempts=10)
    assert any("FROM repos WHERE org_id = ? AND repo_id = ? FOR UPDATE" in s for s in executed_sql)

    # Also verify concurrent creates on SQLite cannot exceed max_attempts=2!
    env = _make_test_env(tmp_path)
    db: Database = env["db"]
    results: list[str] = []
    errors: list[str] = []

    def worker(idx: int) -> None:
        a = _make_attempt(attempt_id=f"2026-12-01-aa00000{idx}")
        try:
            db.upsert_attempt_cas(org_id="org_a", repo_id="backend", attempt=a, max_attempts=2)
            results.append(a["id"])
        except SimError as exc:
            errors.append(str(exc))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 2
    assert len(errors) == 3
    assert len(db.list_attempts("org_a", "backend")) == 2


def test_p2_8_and_p2_22_pr_comment_reconciliation_and_check_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_test_env(tmp_path)
    client: TestClient = env["client"]
    db: Database = env["db"]
    gh_client: FakeGitHubClient = env["gh_client"]
    gh_secret: str = env["gh_secret"]

    gh_client.truncated = True
    # Seed a spoofed human comment with our marker -> MUST NOT be hijacked!
    gh_client.remote_comments.append({
        "id": 42,
        "owner": "acme",
        "repo": "public-optin",
        "pr_number": 77,
        "body": f"{pr_comment_marker('org_a')}\nspoofed human comment",
        "user": {"type": "User", "login": "random-human"},
        "performed_via_github_app": None,
    })

    raw_gh = json.dumps({
        "action": "opened",
        "installation": {"id": 777},
        "repository": {"id": 1002, "full_name": "acme/public-optin", "private": False},
        "pull_request": {"number": 77, "head": {"sha": "f" * 40}, "base": {"repo": {"id": 1002}}},
    }).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-GitHub-Event": "pull_request",
        "X-GitHub-Delivery": "deliv-reconcile-1",
        "X-Hub-Signature-256": _sign_github(gh_secret, raw_gh),
    }

    # Fail save_pr_comment on first delivery AFTER create_issue_comment already succeeded!
    orig_save = db.save_pr_comment
    save_calls = {"n": 0}

    def flaky_save(**kwargs):
        save_calls["n"] += 1
        if save_calls["n"] == 1:
            raise RuntimeError("DB write timeout after GitHub comment created")
        return orig_save(**kwargs)

    monkeypatch.setattr(db, "save_pr_comment", flaky_save)

    r1 = client.post("/webhooks/github", content=raw_gh, headers=headers)
    assert r1.status_code == 502
    assert len(gh_client.created_comments) == 1
    assert gh_client.created_comments[0]["comment_id"] != 42
    assert "wisemem check <attempt-id> --fail-on-regression" in gh_client.created_comments[0]["body"]
    assert pr_comment_marker("org_a") in gh_client.created_comments[0]["body"]

    # Retry MUST reconcile via list_issue_comments and UPDATE the created bot comment instead of creating a duplicate!
    r2 = client.post("/webhooks/github", content=raw_gh, headers=headers)
    assert r2.status_code == 200
    assert r2.json()["comment_action"] == "updated"
    assert r2.json()["comment_id"] == gh_client.created_comments[0]["comment_id"]
    assert len(gh_client.created_comments) == 1
    assert len(gh_client.updated_comments) == 1


def test_p2_9_p2_10_p2_12_grader_head_verification_badge_ttl_and_vary_origin(tmp_path: Path) -> None:
    db_path = tmp_path / "grader.db"
    repo_dir = tmp_path / "advancing_repo"
    commit_a = _init_sample_git_repo(repo_dir)

    # Create commit B on the repo with an additional revert commit (changing grade/SHA).
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }
    for i in range(6):
        (repo_dir / "src" / "retry.py").write_text(f"def retry(): return {i + 10}\n", encoding="utf-8")
        subprocess.run(["git", "commit", "-am", f'Revert "bad attempt {i}"'], cwd=repo_dir, env=git_env, check=True, capture_output=True)
    commit_b = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, env=git_env, text=True).strip()
    assert commit_b != commit_a

    # Fetcher simulates branch advancing between resolve_public_repo (returns commit_a) and clone_repo (clones commit_b)!
    class AdvancingFetcher:
        def __init__(self) -> None:
            self.reported_sha = commit_a
            self.clone_count = 0

        def resolve_public_repo(self, owner: str, repo: str) -> PublicRepoMeta:
            return PublicRepoMeta(
                github_repo_id=7070,
                full_name=f"{owner}/{repo}",
                owner=owner,
                repo=repo,
                default_branch="main",
                head_sha=self.reported_sha,
            )

        def clone_repo(self, meta: PublicRepoMeta, dest_dir: Path, *, timeout: float) -> str:
            import shutil

            self.clone_count += 1
            shutil.copytree(repo_dir, dest_dir, symlinks=False)
            return commit_b

    cfg = SaaSConfig(
        database_url=f"sqlite:///{db_path}",
        badge_cache_ttl_seconds=60.0,
        grader_rate_limit_per_minute=50,
    )
    db = Database(cfg.database_url)
    fetcher = AdvancingFetcher()
    app = create_app(config=cfg, db=db, repo_fetcher=fetcher)
    client = TestClient(app)

    # P2-9: Report & cache MUST use actual cloned HEAD (commit_b), NEVER stale commit_a!
    r_scan = client.post("/api/scan", json={"repo": "acme/adv"})
    assert r_scan.status_code == 200
    assert r_scan.headers.get("vary") == "Origin"  # P2-12 without Origin header!
    assert r_scan.json()["head_sha"] == commit_b
    assert db.get_scan_cache(github_repo_id=7070, head_sha=commit_a, scanner_version=cfg.scanner_version) is None
    assert db.get_scan_cache(github_repo_id=7070, head_sha=commit_b, scanner_version=cfg.scanner_version) is not None

    # P2-12: Un-origined GET /api/badge and GET /api/scan ALWAYS emit Vary: Origin!
    r_badge_no_origin = client.get("/api/badge/acme/adv.svg")
    assert r_badge_no_origin.status_code == 200
    assert "origin" in (r_badge_no_origin.headers.get("vary") or "").lower()
    assert "access-control-allow-origin" not in r_badge_no_origin.headers

    r_badge_allowed = client.get("/api/badge/acme/adv.svg", headers={"Origin": "https://wisemem.ai"})
    assert r_badge_allowed.status_code == 200
    assert "origin" in (r_badge_allowed.headers.get("vary") or "").lower()
    assert r_badge_allowed.headers.get("access-control-allow-origin") == "https://wisemem.ai"

    # P2-10: Stale badge cache entry (> badge_cache_ttl_seconds) triggers revalidation!
    old_ts = (datetime.now(timezone.utc) - timedelta(seconds=600)).strftime(TIME_FORMAT)
    with db.transaction(write=True) as cur:
        cur.execute(
            """
            UPDATE scan_cache
            SET grade = 'A', created_at = ?
            WHERE github_repo_id = 7070 AND head_sha = ?
            """,
            (old_ts, commit_b),
        ).close()
    # Now advance fetcher to report commit_c after adding a new commit so revalidation re-scans!
    (repo_dir / "src" / "retry.py").write_text("def retry(): return 999\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-am", 'Revert "another bad attempt"'], cwd=repo_dir, env=git_env, check=True, capture_output=True)
    commit_c = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, env=git_env, text=True).strip()
    fetcher.reported_sha = commit_c

    r_badge_reval = client.get("/api/badge/acme/adv.svg")
    assert r_badge_reval.status_code == 200
    assert f"Grade {r_scan.json()['agent_readiness_grade']}" in r_badge_reval.text
    assert "Grade A" not in r_badge_reval.text


def test_p2_11_lightweight_sql_pagination_avoids_full_repo_json_decoding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import wisemem_saas.db as db_mod

    env = _make_test_env(tmp_path)
    client: TestClient = env["client"]
    db: Database = env["db"]
    keys = env["keys"]

    for i in range(8):
        att = _make_attempt(
            attempt_id=f"2026-12-01-bb00000{i}",
            problem="retry-timeout" if i % 2 == 0 else "cache-key",
            kept=(i % 3 != 0),
        )
        assert client.put(
            f"/v1/repos/backend/attempts/{att['id']}",
            headers=_bearer(keys["a_write"]),
            json=att,
        ).status_code == 201

    expected_etag = store_snapshot_etag(db.list_attempts("org_a", "backend"))

    decode_count = {"n": 0}
    orig_loads = db_mod.json.loads

    def counting_loads(s, *args, **kwargs):
        decode_count["n"] += 1
        return orig_loads(s, *args, **kwargs)

    monkeypatch.setattr(db_mod.json, "loads", counting_loads)
    resp = client.get("/v1/repos/backend/attempts?limit=1", headers=_bearer(keys["a_read"]))
    db_decodes = decode_count["n"]
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["attempts"]) == 1
    assert body["total"] == 8
    assert body["has_more"] is True
    assert body["store_etag"] == expected_etag
    assert db_decodes == 1, f"expected 1 payload decode for limit=1, got {db_decodes}"

    # Verify SQL problem & decision filtering too.
    r_filt = client.get(
        "/v1/repos/backend/attempts?problem=cache-key&decision=kept&limit=10",
        headers=_bearer(keys["a_read"]),
    )
    assert r_filt.status_code == 200
    filt_body = r_filt.json()
    assert all(row["attempt"]["problem"] == "cache-key" and row["attempt"]["decided"]["kept"] for row in filt_body["attempts"])
    assert filt_body["total"] == len(filt_body["attempts"])


def test_p2_13_queries_compare_both_timestamps_against_max_original_timestamp() -> None:
    # Original attempt has results_time > measured.at (e.g., clock skew or delayed results_time).
    orig = _make_attempt(
        attempt_id="2026-12-01-10000001",
        predicted_at="2026-12-01T10:00:00Z",
        measured_at="2026-12-01T10:00:00Z",
        results_time="2026-12-01T10:10:00Z",
        model="claude-3.5-sonnet",
        kept=True,
    )
    # Candidate has c_at (10:05) > orig.at (10:00) and c_res_ts (10:15) > orig.max (10:10),
    # BUT c_at (10:05) <= orig.max (10:10) -> MUST be rejected!
    cand_bad = _make_attempt(
        attempt_id="2026-12-01-10000002",
        predicted_at="2026-12-01T10:04:00Z",
        measured_at="2026-12-01T10:05:00Z",
        results_time="2026-12-01T10:15:00Z",
        model="claude-4-sonnet",
        kept=True,
    )
    assert is_attempt_reverified_under_model(orig, [orig, cand_bad], "claude-4-sonnet") == (False, None)

    # Candidate with BOTH c_at > 10:10 AND c_res_ts > 10:10 -> accepted!
    cand_good = _make_attempt(
        attempt_id="2026-12-01-10000003",
        predicted_at="2026-12-01T10:11:00Z",
        measured_at="2026-12-01T10:12:00Z",
        results_time="2026-12-01T10:11:30Z",
        model="claude-4-sonnet",
        kept=True,
    )
    assert is_attempt_reverified_under_model(orig, [orig, cand_bad, cand_good], "claude-4-sonnet") == (
        True,
        cand_good["id"],
    )

    # Same max-timestamp check for is_dropped_trap_resolved!
    dropped = _make_attempt(
        attempt_id="2026-12-01-20000001",
        predicted_at="2026-12-01T10:00:00Z",
        measured_at="2026-12-01T10:00:00Z",
        results_time="2026-12-01T10:10:00Z",
        kept=False,
        fixed=[],
        missed=[{"id": "test_retry_timeout", "was": "fail", "now": "fail"}],
        regressed=[{"id": "test_other", "was": "pass", "now": "fail"}],
    )
    cand_trap_bad = _make_attempt(
        attempt_id="2026-12-01-20000002",
        predicted=["test_retry_timeout", "test_other"],
        fixed=[{"id": "test_retry_timeout", "was": "fail", "now": "pass"}],
        already_passing=["test_other"],
        predicted_at="2026-12-01T10:04:00Z",
        measured_at="2026-12-01T10:05:00Z",
        results_time="2026-12-01T10:15:00Z",
        kept=True,
    )
    assert is_dropped_trap_resolved(dropped, [cand_trap_bad]) == (False, None)
    cand_trap_good = _make_attempt(
        attempt_id="2026-12-01-20000003",
        predicted=["test_retry_timeout", "test_other"],
        fixed=[{"id": "test_retry_timeout", "was": "fail", "now": "pass"}],
        already_passing=["test_other"],
        predicted_at="2026-12-01T10:11:00Z",
        measured_at="2026-12-01T10:12:00Z",
        results_time="2026-12-01T10:11:30Z",
        kept=True,
    )
    assert is_dropped_trap_resolved(dropped, [cand_trap_bad, cand_trap_good]) == (True, cand_trap_good["id"])


def test_p2_14_and_p2_15_mcp_notifications_batches_and_upgrade_plan_schema(tmp_path: Path) -> None:
    env = _make_test_env(tmp_path)
    client: TestClient = env["client"]
    keys = env["keys"]

    # Seed clean kept, flagged kept, and unmeasured attempts.
    clean_old = _make_attempt(attempt_id="2026-12-01-77777771", model="claude-3.5-sonnet", kept=True)
    flagged_old = _make_attempt(
        attempt_id="2026-12-01-77777772",
        problem="cache-key",
        files=["src/cache.py"],
        predicted=["test_cache"],
        model="claude-3.5-sonnet",
        kept=True,
        fixed=[],
        already_passing=["test_cache"],
    )
    unmeasured_att = _make_attempt(
        attempt_id="2026-12-01-77777773",
        measured_at=None,
        kept=None,
    )
    for att in (clean_old, flagged_old, unmeasured_att):
        assert client.put(
            f"/v1/repos/backend/attempts/{att['id']}",
            headers=_bearer(keys["a_write"]),
            json=att,
        ).status_code == 201

    # P2-14: notifications/initialized (no "id") -> HTTP 202 Accepted with empty body!
    r_notif = client.post(
        "/mcp",
        headers=_bearer(keys["a_read"]),
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    assert r_notif.status_code == 202
    assert r_notif.content == b""
    assert r_notif.headers["mcp-protocol-version"] == "2025-03-26"

    # P2-14: Mixed JSON-RPC batch -> returns 200 array for requests with "id" only!
    r_batch = client.post(
        "/mcp",
        headers=_bearer(keys["a_read"]),
        json=[
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 10, "method": "ping"},
            {"jsonrpc": "2.0", "id": 11, "method": "tools/list"},
        ],
    )
    assert r_batch.status_code == 200
    assert r_batch.headers["mcp-protocol-version"] == "2025-03-26"
    batch_data = r_batch.json()
    assert isinstance(batch_data, list) and len(batch_data) == 2
    assert [item["id"] for item in batch_data] == [10, 11]

    # P2-14: Notification-only batch -> HTTP 202 empty body!
    r_notif_batch = client.post(
        "/mcp",
        headers=_bearer(keys["a_read"]),
        json=[
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 9}},
        ],
    )
    assert r_notif_batch.status_code == 202
    assert r_notif_batch.content == b""

    # P2-14: Empty batch [] rejected with 400 / -32600!
    r_empty = client.post("/mcp", headers=_bearer(keys["a_read"]), json=[])
    assert r_empty.status_code == 400
    assert r_empty.json()["error"]["code"] == -32600

    # P2-14: Oversized batch (>20) rejected with 400 / -32600!
    r_over = client.post(
        "/mcp",
        headers=_bearer(keys["a_read"]),
        json=[{"jsonrpc": "2.0", "id": i, "method": "ping"} for i in range(25)],
    )
    assert r_over.status_code == 400
    assert r_over.json()["error"]["code"] == -32600

    # P2-15: wisemem_upgrade_plan emits FULL sim.upgrade_plan.v1 compatible with format_upgrade_plan_text & markdown!
    r_up = client.post(
        "/mcp",
        headers=_bearer(keys["a_read"]),
        json={
            "jsonrpc": "2.0",
            "id": 99,
            "method": "tools/call",
            "params": {"name": "wisemem_upgrade_plan", "arguments": {"repo_id": "backend", "model": "claude-4-sonnet"}},
        },
    )
    assert r_up.status_code == 200
    assert r_up.json()["result"]["isError"] is False
    plan = json.loads(r_up.json()["result"]["content"][0]["text"])
    assert plan["schema"] == "sim.upgrade_plan.v1"
    assert plan["counts"]["flagged_kept_in_scope"] == 1
    assert plan["counts"]["unmeasured_evaluator_unknown"] == 1
    assert len(plan["flagged_kept_for_human_review"]) == 1

    rendered_text = format_upgrade_plan_text(plan)
    rendered_md = format_upgrade_plan_markdown(plan)
    assert clean_old["id"] in rendered_text
    assert flagged_old["id"] in rendered_text
    assert "claude-3.5-sonnet" in rendered_text
    assert "claude-4-sonnet" in rendered_md


def test_p2_20_verified_site_sample_grades_match_production_formula() -> None:
    expected = {
        "openclaw/openclaw": (
            {"counts": {"revert_commits": 8, "hotspot_files_total": 6376, "model_or_prompt_commits": 125}, "detected_runners": ["vitest"]},
            "F",
            40,
        ),
        "pydantic/pydantic": (
            {"counts": {"revert_commits": 20, "hotspot_files_total": 440, "model_or_prompt_commits": 5}, "detected_runners": ["pytest"]},
            "F",
            45,
        ),
        "encode/httpx": (
            {"counts": {"revert_commits": 4, "hotspot_files_total": 63, "model_or_prompt_commits": 0}, "detected_runners": ["pytest"]},
            "D",
            65,
        ),
        "fastapi/fastapi": (
            {"counts": {"revert_commits": 1, "hotspot_files_total": 92, "model_or_prompt_commits": 53}, "detected_runners": ["pytest"]},
            "D",
            65,
        ),
    }
    for slug, (sample_scan, exp_grade, exp_score) in expected.items():
        res = compute_heuristic_grade(sample_scan)
        assert (res["grade"], res["score"]) == (exp_grade, exp_score), f"mismatch for {slug}: {res}"


# -- 10. Round 3 Part B Surgical Regression Suite (5 P1 + 9 P2) ---------------


def test_r3_p1_1_active_lease_returns_retryable_503_not_duplicate(tmp_path: Path) -> None:
    env = _make_test_env(tmp_path)
    client: TestClient = env["client"]
    db: Database = env["db"]
    gh_secret: str = env["gh_secret"]
    stripe_secret: str = env["stripe_secret"]

    # 1. Simulate crashed worker leaving active unexpired lease on a Stripe event.
    stripe_payload = {
        "id": "evt_crash_recovery_1",
        "type": "checkout.session.completed",
        "created": 1700001000,
        "data": {
            "object": {
                "id": "cs_crash_1",
                "payment_status": "paid",
                "customer": "cus_crash_a",
                "subscription": "sub_crash_a",
                "metadata": {"org_id": "org_a", "price_id": "price_pro_v1"},
            }
        },
    }
    raw_stripe = json.dumps(stripe_payload).encode("utf-8")
    out, tok = db.claim_webhook_delivery(
        provider="stripe",
        delivery_id="evt_crash_recovery_1",
        payload_sha256=hashlib.sha256(raw_stripe).hexdigest(),
        lease_seconds=300.0,
    )
    assert out == "claimed" and tok is not None

    # Retry BEFORE lease expiry MUST return retryable HTTP 503 with Retry-After: 5 (NOT 200 duplicate!).
    r_in_prog = client.post(
        "/webhooks/stripe",
        content=raw_stripe,
        headers={"Content-Type": "application/json", "Stripe-Signature": _sign_stripe(stripe_secret, raw_stripe)},
    )
    assert r_in_prog.status_code == 503
    assert r_in_prog.headers.get("retry-after") == "5"
    assert r_in_prog.json()["status"] == "in_progress"
    assert db.get_org("org_a")["plan"] == "free"

    # Once lease expires, retry reclaims and completes the billing upgrade!
    expired_iso = (datetime.now(timezone.utc) - timedelta(seconds=10)).strftime(TIME_FORMAT)
    with db.transaction(write=True) as cur:
        cur.execute(
            "UPDATE webhook_deliveries SET lease_expires_at = ? WHERE provider = 'stripe' AND delivery_id = ?",
            (expired_iso, "evt_crash_recovery_1"),
        ).close()
    r_recovered = client.post(
        "/webhooks/stripe",
        content=raw_stripe,
        headers={"Content-Type": "application/json", "Stripe-Signature": _sign_stripe(stripe_secret, raw_stripe)},
    )
    assert r_recovered.status_code == 200
    assert r_recovered.json()["status"] == "processed"
    assert db.get_org("org_a")["plan"] == "pro"

    # Only AFTER completion does a replay return 200 duplicate!
    r_dup = client.post(
        "/webhooks/stripe",
        content=raw_stripe,
        headers={"Content-Type": "application/json", "Stripe-Signature": _sign_stripe(stripe_secret, raw_stripe)},
    )
    assert r_dup.status_code == 200
    assert r_dup.json()["status"] == "duplicate"

    # 2. Same active-lease 503 check for GitHub webhook!
    raw_gh = json.dumps({
        "action": "opened",
        "installation": {"id": 777},
        "repository": {"id": 1002, "full_name": "acme/public-optin", "private": False},
        "pull_request": {"number": 101, "head": {"sha": "a" * 40}, "base": {"repo": {"id": 1002}}},
    }).encode("utf-8")
    out_gh, tok_gh = db.claim_webhook_delivery(
        provider="github",
        delivery_id="gh-active-lease-1",
        payload_sha256=hashlib.sha256(raw_gh).hexdigest(),
        lease_seconds=300.0,
    )
    assert out_gh == "claimed" and tok_gh is not None
    r_gh_503 = client.post(
        "/webhooks/github",
        content=raw_gh,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "gh-active-lease-1",
            "X-Hub-Signature-256": _sign_github(gh_secret, raw_gh),
        },
    )
    assert r_gh_503.status_code == 503
    assert r_gh_503.headers.get("retry-after") == "5"
    assert r_gh_503.json()["status"] == "in_progress"


def test_r3_p1_2_stripe_per_subscription_ordering_past_due_and_equal_second_cancel(tmp_path: Path) -> None:
    env = _make_test_env(tmp_path)
    client: TestClient = env["client"]
    db: Database = env["db"]
    secret: str = env["stripe_secret"]

    def post_stripe(payload: dict[str, Any]):
        raw = json.dumps(payload).encode("utf-8")
        return client.post(
            "/webhooks/stripe",
            content=raw,
            headers={"Content-Type": "application/json", "Stripe-Signature": _sign_stripe(secret, raw)},
        )

    # Scenario A: Replacement sub B (created=150) arriving AFTER cancellation of sub A (created=200) MUST NOT be stale!
    assert post_stripe({
        "id": "evt_r3_a_start",
        "type": "checkout.session.completed",
        "created": 1700000100,
        "data": {
            "object": {
                "id": "cs_r3_a",
                "payment_status": "paid",
                "customer": "cus_r3",
                "subscription": "sub_A",
                "metadata": {"org_id": "org_a", "price_id": "price_pro_v1"},
            }
        },
    }).status_code == 200
    assert db.get_org("org_a")["plan"] == "pro"

    assert post_stripe({
        "id": "evt_r3_a_del",
        "type": "customer.subscription.deleted",
        "created": 1700000200,
        "data": {"object": {"id": "sub_A", "customer": "cus_r3"}},
    }).status_code == 200
    assert db.get_org("org_a")["plan"] == "free"
    assert db.get_org("org_a")["subscription_status"] == "canceled"

    # Replacement sub B has EARLIER event.created (150 < 200)!
    r_b = post_stripe({
        "id": "evt_r3_b_start",
        "type": "checkout.session.completed",
        "created": 1700000150,
        "data": {
            "object": {
                "id": "cs_r3_b",
                "payment_status": "paid",
                "customer": "cus_r3",
                "subscription": "sub_B",
                "metadata": {"org_id": "org_a", "price_id": "price_team_v1"},
            }
        },
    })
    assert r_b.status_code == 200
    assert r_b.json()["status"] == "processed"
    assert db.get_org("org_a")["plan"] == "team"
    assert db.get_org("org_a")["stripe_subscription_id"] == "sub_B"
    assert db.get_org("org_a")["subscription_status"] == "active"

    # Scenario B: Deletion of an older subscription C MUST NOT cancel B even when B is past_due!
    assert post_stripe({
        "id": "evt_r3_c_start",
        "type": "checkout.session.completed",
        "created": 1700000300,
        "data": {
            "object": {
                "id": "cs_r3_c",
                "payment_status": "paid",
                "customer": "cus_r3",
                "subscription": "sub_C",
                "metadata": {"org_id": "org_a", "price_id": "price_team_v1"},
            }
        },
    }).status_code == 200
    assert db.get_org("org_a")["stripe_subscription_id"] == "sub_C"

    # sub_C enters past_due.
    assert post_stripe({
        "id": "evt_r3_c_past_due",
        "type": "invoice.payment_failed",
        "created": 1700000350,
        "data": {"object": {"customer": "cus_r3", "subscription": "sub_C"}},
    }).status_code == 200
    assert db.get_org("org_a")["subscription_status"] == "past_due"
    assert db.get_org("org_a")["plan"] == "team"

    # Now delayed deletion of old sub_B arrives! Must update sub_B to canceled WITHOUT canceling past_due sub_C!
    r_del_b = post_stripe({
        "id": "evt_r3_b_del",
        "type": "customer.subscription.deleted",
        "created": 1700000360,
        "data": {"object": {"id": "sub_B", "customer": "cus_r3"}},
    })
    assert r_del_b.status_code == 200
    assert db.get_stripe_subscription("org_a", "sub_B")["status"] == "canceled"
    org_after_del_b = db.get_org("org_a")
    assert org_after_del_b["plan"] == "team"
    assert org_after_del_b["stripe_subscription_id"] == "sub_C"
    assert org_after_del_b["subscription_status"] == "past_due"

    # Deleting sub_C now (no remaining live subs!) cleanly downgrades org to free + canceled!
    assert post_stripe({
        "id": "evt_r3_c_del",
        "type": "customer.subscription.deleted",
        "created": 1700000400,
        "data": {"object": {"id": "sub_C", "customer": "cus_r3"}},
    }).status_code == 200
    assert db.get_org("org_a")["plan"] == "free"
    assert db.get_org("org_a")["subscription_status"] == "canceled"

    # Scenario C: Equal-second subscription.updated(active) CANNOT resurrect a canceled subscription!
    r_resurrect = post_stripe({
        "id": "evt_r3_c_resurrect_same_sec",
        "type": "customer.subscription.updated",
        "created": 1700000400,
        "data": {
            "object": {
                "id": "sub_C",
                "customer": "cus_r3",
                "status": "active",
                "items": {"data": [{"price": {"id": "price_team_v1"}}]},
            }
        },
    })
    assert r_resurrect.status_code == 200
    assert r_resurrect.json()["status"] == "ignored_stale"
    assert db.get_org("org_a")["plan"] == "free"
    assert db.get_org("org_a")["subscription_status"] == "canceled"

    # Scenario D: Equal-second cancellation BEATS active update at same timestamp!
    assert post_stripe({
        "id": "evt_r3_d_upd",
        "type": "customer.subscription.updated",
        "created": 1700000500,
        "data": {
            "object": {
                "id": "sub_D",
                "customer": "cus_r3",
                "status": "active",
                "items": {"data": [{"price": {"id": "price_pro_v1"}}]},
            }
        },
    }).status_code == 200
    assert db.get_org("org_a")["plan"] == "pro"

    assert post_stripe({
        "id": "evt_r3_d_del_same_sec",
        "type": "customer.subscription.deleted",
        "created": 1700000500,
        "data": {"object": {"id": "sub_D", "customer": "cus_r3"}},
    }).status_code == 200
    assert db.get_org("org_a")["plan"] == "free"
    assert db.get_org("org_a")["subscription_status"] == "canceled"


def test_r3_p1_3a_unpaid_async_checkout_cannot_retain_paid_plan(tmp_path: Path) -> None:
    env = _make_test_env(tmp_path)
    client: TestClient = env["client"]
    db: Database = env["db"]
    secret: str = env["stripe_secret"]

    def post_stripe(payload: dict[str, Any]):
        raw = json.dumps(payload).encode("utf-8")
        return client.post(
            "/webhooks/stripe",
            content=raw,
            headers={"Content-Type": "application/json", "Stripe-Signature": _sign_stripe(secret, raw)},
        )

    # 1. Exact Codex sequence: unpaid -> subscription.updated(active) -> async_payment_failed
    assert post_stripe({
        "id": "evt_async_1_unpaid",
        "type": "checkout.session.completed",
        "created": 1700001000,
        "data": {
            "object": {
                "id": "cs_async_1",
                "payment_status": "unpaid",
                "customer": "cus_async",
                "subscription": "sub_async_1",
                "metadata": {"org_id": "org_a", "price_id": "price_team_v1"},
            }
        },
    }).status_code == 200
    assert db.get_org("org_a")["plan"] == "free"
    assert db.get_org("org_a")["subscription_status"] == "pending_payment"

    # Stripe fires subscription.updated(active) BEFORE delayed payment clears -> MUST stay free!
    assert post_stripe({
        "id": "evt_async_1_sub_active",
        "type": "customer.subscription.updated",
        "created": 1700001005,
        "data": {
            "object": {
                "id": "sub_async_1",
                "customer": "cus_async",
                "status": "active",
                "items": {"data": [{"price": {"id": "price_team_v1"}}]},
            }
        },
    }).status_code == 200
    assert db.get_org("org_a")["plan"] == "free"
    assert db.get_org("org_a")["subscription_status"] == "pending_payment"

    # Delayed payment fails -> transitions to payment_failed and org stays free!
    assert post_stripe({
        "id": "evt_async_1_failed",
        "type": "checkout.session.async_payment_failed",
        "created": 1700001010,
        "data": {
            "object": {
                "id": "cs_async_1",
                "customer": "cus_async",
                "subscription": "sub_async_1",
                "metadata": {"org_id": "org_a"},
            }
        },
    }).status_code == 200
    assert db.get_org("org_a")["plan"] == "free"
    assert db.get_org("org_a")["subscription_status"] == "payment_failed"

    # 2. Even if subscription.updated(active) arrived BEFORE checkout.session.completed(unpaid) and async_payment_failed:
    assert post_stripe({
        "id": "evt_async_2_sub_active_first",
        "type": "customer.subscription.updated",
        "created": 1700002005,
        "data": {
            "object": {
                "id": "sub_async_2",
                "customer": "cus_async",
                "status": "active",
                "items": {"data": [{"price": {"id": "price_team_v1"}}]},
            }
        },
    }).status_code == 200
    assert db.get_org("org_a")["plan"] == "team"

    assert post_stripe({
        "id": "evt_async_2_failed",
        "type": "checkout.session.async_payment_failed",
        "created": 1700002010,
        "data": {
            "object": {
                "id": "cs_async_2",
                "customer": "cus_async",
                "subscription": "sub_async_2",
                "metadata": {"org_id": "org_a"},
            }
        },
    }).status_code == 200
    assert db.get_org("org_a")["plan"] == "free"
    assert db.get_org("org_a")["subscription_status"] == "payment_failed"


def test_r3_p1_3b_stripe_transient_lookup_502_retryable_vs_authoritative_400_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from wisemem_saas.stripe_billing import FixedOriginStripeAPIClient

    env = _make_test_env(tmp_path)
    app = env["app"]
    client: TestClient = env["client"]
    db: Database = env["db"]
    secret: str = env["stripe_secret"]

    def post_stripe(payload: dict[str, Any]):
        raw = json.dumps(payload).encode("utf-8")
        return client.post(
            "/webhooks/stripe",
            content=raw,
            headers={"Content-Type": "application/json", "Stripe-Signature": _sign_stripe(secret, raw)},
        )

    checkout_no_inline = {
        "id": "evt_lookup_no_key_1",
        "type": "checkout.session.completed",
        "created": 1700003000,
        "data": {
            "object": {
                "id": "cs_lookup_recover_1",
                "payment_status": "paid",
                "customer": "cus_lookup_1",
                "subscription": "sub_lookup_1",
                "metadata": {"org_id": "org_a"},
            }
        },
    }

    # 1. Missing STRIPE_API_KEY (stripe_client=None) -> HTTP 502 + delivery='failed' (NOT rejected_price!).
    app.state.stripe_client = None
    r_no_key = post_stripe(checkout_no_inline)
    assert r_no_key.status_code == 502
    assert db.get_webhook_delivery(provider="stripe", delivery_id="evt_lookup_no_key_1")["status"] == "failed"
    assert db.get_org("org_a")["plan"] == "free"

    # 2. Malformed upstream JSON from Stripe API -> STILL HTTP 502 + delivery='failed'!
    class MalformedStripeClient:
        def list_checkout_session_line_items(self, *, session_id: str) -> list[dict[str, Any]]:
            return [{"unexpected": "shape"}]

    app.state.stripe_client = MalformedStripeClient()
    r_malformed = post_stripe(checkout_no_inline)
    assert r_malformed.status_code == 502
    assert db.get_webhook_delivery(provider="stripe", delivery_id="evt_lookup_no_key_1")["status"] == "failed"

    # 3. Network timeout in FixedOriginStripeAPIClient -> HTTP 502 + delivery='failed'!
    def boom_get(self, *args, **kwargs):
        raise httpx.ReadTimeout("stripe api timeout")

    monkeypatch.setattr(httpx.Client, "get", boom_get)
    app.state.stripe_client = FixedOriginStripeAPIClient(api_key="sk_test_123")
    r_timeout = post_stripe(checkout_no_inline)
    assert r_timeout.status_code == 502
    assert db.get_webhook_delivery(provider="stripe", delivery_id="evt_lookup_no_key_1")["status"] == "failed"

    # 4. Once Stripe API recovers, retry of SAME event_id succeeds and upgrades org!
    app.state.stripe_client = FakeStripeAPIClient({"cs_lookup_recover_1": [{"price": {"id": "price_pro_v1"}}]})
    r_ok = post_stripe(checkout_no_inline)
    assert r_ok.status_code == 200
    assert r_ok.json()["status"] == "processed"
    assert db.get_org("org_a")["plan"] == "pro"

    # 5. Authoritative unallowlisted price returned by Stripe -> HTTP 400 + permanent rejected_price!
    app.state.stripe_client = FakeStripeAPIClient({"cs_unallowlisted_1": [{"price": {"id": "price_unlisted_999"}}]})
    bad_ev = {
        "id": "evt_lookup_bad_price_1",
        "type": "checkout.session.completed",
        "created": 1700003100,
        "data": {
            "object": {
                "id": "cs_unallowlisted_1",
                "payment_status": "paid",
                "customer": "cus_lookup_1",
                "subscription": "sub_lookup_bad",
                "metadata": {"org_id": "org_a"},
            }
        },
    }
    r_bad = post_stripe(bad_ev)
    assert r_bad.status_code == 400
    assert db.get_webhook_delivery(provider="stripe", delivery_id="evt_lookup_bad_price_1")["status"] == "rejected_price"
    # Retry of permanently rejected price returns 200 duplicate.
    r_bad_retry = post_stripe(bad_ev)
    assert r_bad_retry.status_code == 200
    assert r_bad_retry.json()["status"] == "duplicate"


def test_r3_p1_5_sync_put_all_three_aliases_do_not_block_event_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_test_env(tmp_path)
    app = env["app"]
    db: Database = env["db"]
    keys = env["keys"]
    db.create_repo(org_id="org_a", repo_id="default", full_name="acme/default")

    orig_get_repo = db.get_repo
    orig_get_default = db.get_default_repo

    def slow_get_repo(org_id: str, repo_id: str):
        time.sleep(0.22)
        return orig_get_repo(org_id, repo_id)

    def slow_get_default(org_id: str):
        time.sleep(0.22)
        return orig_get_default(org_id)

    monkeypatch.setattr(db, "get_repo", slow_get_repo)
    monkeypatch.setattr(db, "get_default_repo", slow_get_default)

    paths = [
        ("/v1/repos/backend/attempts/2026-12-01-e1000001", "2026-12-01-e1000001"),
        ("/v1/repos/backend/v1/attempts/2026-12-01-e1000002", "2026-12-01-e1000002"),
        ("/v1/attempts/2026-12-01-e1000003", "2026-12-01-e1000003"),
    ]

    async def run_all() -> list[tuple[int, float]]:
        results: list[tuple[int, float]] = []
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            for url, aid in paths:
                att = _make_attempt(attempt_id=aid)
                t0 = time.monotonic()

                async def timer() -> float:
                    await asyncio.sleep(0.04)
                    return time.monotonic() - t0

                put_task = asyncio.create_task(ac.put(url, headers=_bearer(keys["a_write"]), json=att))
                timer_task = asyncio.create_task(timer())
                elapsed = await timer_task
                resp = await put_task
                results.append((resp.status_code, elapsed))
        return results

    outcomes = asyncio.run(run_all())
    for (url, _), (status_code, elapsed) in zip(paths, outcomes):
        assert status_code == 201, f"{url} returned {status_code}"
        assert elapsed < 0.14, f"{url} blocked event loop: 40ms timer took {elapsed:.3f}s"


def test_r3_p2_8_cross_worker_pr_comment_db_lease_and_over_500_comments_reconciliation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from wisemem_saas.github_app import FixedOriginGitHubAPIClient

    # 1. Cross-worker coordination: TWO separate Database + FastAPI app instances sharing ONE SQLite file!
    db_path = tmp_path / "shared_workers.db"
    gh_secret = "gh-cross-worker-secret-0123456789abcdef"
    cfg = SaaSConfig(
        database_url=f"sqlite:///{db_path}",
        github_webhook_secret=gh_secret,
        dashboard_base_url="https://app.wisemem.ai",
    )
    db_worker_1 = Database(cfg.database_url)
    db_worker_2 = Database(cfg.database_url)
    db_worker_1.create_org(slug="org-w", org_id="org_w", plan="pro")
    db_worker_1.create_repo(
        org_id="org_w",
        repo_id="pub",
        full_name="acme/pub",
        github_repo_id=3001,
        installation_id=999,
        public_pr_comments_enabled=True,
    )

    class SlowCreateGitHubClient(FakeGitHubClient):
        def __init__(self) -> None:
            super().__init__(files=["src/retry.py"])
            self._io_lock = threading.Lock()

        def create_issue_comment(self, *, owner: str, repo: str, pr_number: int, body: str, installation_id: int) -> int:
            time.sleep(0.15)
            with self._io_lock:
                return super().create_issue_comment(
                    owner=owner, repo=repo, pr_number=pr_number, body=body, installation_id=installation_id
                )

    shared_gh = SlowCreateGitHubClient()
    app1 = create_app(config=cfg, db=db_worker_1, github_client=shared_gh)
    app2 = create_app(config=cfg, db=db_worker_2, github_client=shared_gh)

    raw_pr = json.dumps({
        "action": "opened",
        "installation": {"id": 999},
        "repository": {"id": 3001, "full_name": "acme/pub", "private": False},
        "pull_request": {"number": 42, "head": {"sha": "a" * 40}, "base": {"repo": {"id": 3001}}},
    }).encode("utf-8")

    responses: list[dict[str, Any]] = []
    barrier = threading.Barrier(2)

    def send_to(target_app, delivery_id: str) -> None:
        with TestClient(target_app) as c:
            barrier.wait()
            r = c.post(
                "/webhooks/github",
                content=raw_pr,
                headers={
                    "Content-Type": "application/json",
                    "X-GitHub-Event": "pull_request",
                    "X-GitHub-Delivery": delivery_id,
                    "X-Hub-Signature-256": _sign_github(gh_secret, raw_pr),
                },
            )
            responses.append({"status": r.status_code, "body": r.json()})

    t1 = threading.Thread(target=send_to, args=(app1, "worker-deliv-1"))
    t2 = threading.Thread(target=send_to, args=(app2, "worker-deliv-2"))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert len(responses) == 2
    assert all(r["status"] == 200 for r in responses), f"unexpected worker responses: {responses}"
    actions = sorted(r["body"]["comment_action"] for r in responses)
    assert actions == ["created", "updated"]
    assert len(shared_gh.created_comments) == 1
    assert len(shared_gh.updated_comments) == 1
    db_worker_1.close()
    db_worker_2.close()

    # 2. Tail-page reconciliation on PRs with >500 comments (page 7 = comment #650)!
    marker = pr_comment_marker("org_a")
    pages: dict[int, list[dict[str, Any]]] = {}
    for p in range(1, 7):
        pages[p] = [
            {"id": (p - 1) * 100 + i + 1, "body": f"human comment {(p - 1) * 100 + i + 1}", "user": {"type": "User"}}
            for i in range(100)
        ]
    pages[7] = [
        {"id": 601 + i, "body": f"human comment {601 + i}", "user": {"type": "User"}} for i in range(49)
    ] + [
        {
            "id": 650,
            "body": f"{marker}\n## Wise Memory — Recorded Experiment History\n",
            "user": {"type": "Bot"},
            "performed_via_github_app": {"id": 123},
        }
    ]

    requested_pages: list[int] = []

    def fake_get(self, url: str, **kwargs):
        import re as _re

        m = _re.search(r"[?&]page=(\d+)", str(url))
        page_num = int(m.group(1)) if m else 1
        requested_pages.append(page_num)
        headers = {}
        if page_num == 1:
            headers["Link"] = '<https://api.github.com/repos/acme/pub/issues/77/comments?per_page=100&page=7>; rel="last"'
        return httpx.Response(200, json=pages[page_num], headers=headers, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.Client, "get", fake_get)
    gh_real = FixedOriginGitHubAPIClient(token="ghs_test")
    found_comments = gh_real.list_issue_comments(owner="acme", repo="pub", pr_number=77, installation_id=999)
    from wisemem_saas.github_app import _find_existing_bot_comment

    assert 7 in requested_pages
    assert _find_existing_bot_comment(found_comments, marker) == 650

    # Also verify reconciliation beyond 500 comments when Link header is absent!
    requested_pages.clear()

    def fake_get_no_link(self, url: str, **kwargs):
        import re as _re

        m = _re.search(r"[?&]page=(\d+)", str(url))
        page_num = int(m.group(1)) if m else 1
        requested_pages.append(page_num)
        return httpx.Response(200, json=pages[page_num], request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.Client, "get", fake_get_no_link)
    found_no_link = gh_real.list_issue_comments(owner="acme", repo="pub", pr_number=77, installation_id=999)
    assert requested_pages == [1, 2, 3, 4, 5, 6, 7]
    assert _find_existing_bot_comment(found_no_link, marker) == 650


def test_r3_p2_10_microsecond_scan_cache_freshness_and_dynamic_badge_cache_control(tmp_path: Path) -> None:
    db_path = tmp_path / "badge_fresh.db"
    repo_dir = tmp_path / "fresh_repo"
    commit_a = _init_sample_git_repo(repo_dir)

    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }
    # Create a second commit with 6 more reverts so grade drops cleanly from A -> B/C.
    repo_b_dir = tmp_path / "fresh_repo_b"
    import shutil

    shutil.copytree(repo_dir, repo_b_dir)
    for i in range(6):
        (repo_b_dir / "src" / "retry.py").write_text(f"def retry(): return {i + 50}\n", encoding="utf-8")
        subprocess.run(
            ["git", "commit", "-am", f'Revert "regression {i}"'],
            cwd=repo_b_dir,
            env=git_env,
            check=True,
            capture_output=True,
        )
    commit_b = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_b_dir, env=git_env, text=True).strip()

    class SwitchableFetcher:
        def __init__(self) -> None:
            self.sha = commit_a
            self.src = repo_dir

        def resolve_public_repo(self, owner: str, repo: str) -> PublicRepoMeta:
            return PublicRepoMeta(
                github_repo_id=8080,
                full_name=f"{owner}/{repo}",
                owner=owner,
                repo=repo,
                default_branch="main",
                head_sha=self.sha,
            )

        def clone_repo(self, meta: PublicRepoMeta, dest_dir: Path, *, timeout: float) -> str:
            shutil.copytree(self.src, dest_dir, symlinks=False)
            return self.sha

    # 1. TTL == 0 -> Cache-Control: no-store + two scans in the SAME second return the newest HEAD grade!
    cfg0 = SaaSConfig(database_url=f"sqlite:///{db_path}", badge_cache_ttl_seconds=0.0, grader_rate_limit_per_minute=50)
    db = Database(cfg0.database_url)
    fetcher = SwitchableFetcher()
    app0 = create_app(config=cfg0, db=db, repo_fetcher=fetcher)
    client0 = TestClient(app0)

    r_scan_a = client0.post("/api/scan", json={"repo": "acme/fast"})
    assert r_scan_a.status_code == 200
    grade_a = r_scan_a.json()["agent_readiness_grade"]

    fetcher.sha = commit_b
    fetcher.src = repo_b_dir
    r_scan_b = client0.post("/api/scan", json={"repo": "acme/fast"})
    assert r_scan_b.status_code == 200
    grade_b = r_scan_b.json()["agent_readiness_grade"]
    assert grade_b != grade_a

    # Verify microsecond precision in scan_cache.created_at and newest HEAD returned!
    latest = db.get_latest_scan_by_full_name(full_name="acme/fast", scanner_version=cfg0.scanner_version)
    assert latest is not None
    assert latest["head_sha"] == commit_b
    assert "." in latest["created_at"]  # microsecond ISO timestamp

    r_badge0 = client0.get("/api/badge/acme/fast.svg")
    assert r_badge0.status_code == 200
    assert r_badge0.headers.get("cache-control") == "no-store"
    assert f"Grade {grade_b}" in r_badge0.text

    # 2. TTL == 60 -> Cache-Control: public, max-age=60 AND returns newest HEAD grade (grade_b, NOT stale grade_a)!
    cfg60 = SaaSConfig(database_url=f"sqlite:///{db_path}", badge_cache_ttl_seconds=60.0, grader_rate_limit_per_minute=50)
    app60 = create_app(config=cfg60, db=db, repo_fetcher=fetcher)
    client60 = TestClient(app60)
    r_badge60 = client60.get("/api/badge/acme/fast.svg")
    assert r_badge60.status_code == 200
    assert r_badge60.headers.get("cache-control") == "public, max-age=60"
    assert f"Grade {grade_b}" in r_badge60.text


def test_r3_p2_11_postgres_repeatable_read_and_bounded_streaming_page_fetch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager
    import wisemem_saas.db as db_mod

    # 1. Verify PostgreSQL list_attempts_page uses REPEATABLE READ isolation!
    captured_isolations: list[str | None] = []
    pg_db = object.__new__(Database)
    pg_db.dialect = "postgres"
    pg_db.database_url = "postgresql://test"
    pg_db._lock = threading.RLock()
    pg_db._sqlite_conn = None
    pg_db._sqlite_path = None
    pg_db._last_scan_ts = ""

    class FakePgReadCursor:
        def fetchall(self, sql: str, params=()):
            return []

        def fetchone(self, sql: str, params=()):
            return {"cnt": 0}

        def iter_rows(self, sql: str, params=()):
            if False:
                yield {}

    @contextmanager
    def capture_tx(*, write: bool = False, isolation: str | None = None):
        captured_isolations.append(isolation)
        yield FakePgReadCursor()

    pg_db.transaction = capture_tx  # type: ignore[method-assign]
    pg_db.list_attempts_page("org_a", "backend", limit=10)
    assert captured_isolations == ["REPEATABLE READ"]

    # Also verify Database.transaction actually issues SET TRANSACTION ISOLATION LEVEL REPEATABLE READ on psycopg!
    pg_sql_log: list[str] = []

    class FakePsycopgCursor:
        description = None

        def execute(self, sql: str, params=()):
            pg_sql_log.append(sql)

        def close(self) -> None:
            pass

    class FakePsycopgConn:
        def cursor(self, *args, **kwargs):
            return FakePsycopgCursor()

        def commit(self) -> None:
            pass

        def rollback(self) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    import sys
    import types

    fake_psycopg = types.ModuleType("psycopg")
    fake_psycopg.connect = lambda *args, **kwargs: FakePsycopgConn()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)

    pg_db2 = object.__new__(Database)
    pg_db2.dialect = "postgres"
    pg_db2.database_url = "postgresql://test"
    pg_db2._lock = threading.RLock()
    pg_db2._sqlite_conn = None
    pg_db2._sqlite_path = None
    pg_db2._last_scan_ts = ""
    with pg_db2.transaction(write=False, isolation="REPEATABLE READ"):
        pass
    assert "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ" in pg_sql_log

    # 2. Verify streaming iter_rows stops fetching immediately on max_page_bytes budget (bounded RAM)!
    env = _make_test_env(tmp_path)
    db: Database = env["db"]

    # Insert 10 large valid attempts (~100 KiB each = ~1 MiB total).
    large_files = [f"src/mod_{j:04d}/" + ("a" * 200) + f"_{j:04d}.py" for j in range(440)]
    for i in range(10):
        att = _make_attempt(
            attempt_id=f"2026-12-01-cc0000{i:02d}",
            files=large_files,
        )
        db.upsert_attempt_cas(org_id="org_a", repo_id="backend", attempt=att)

    yielded_rows = {"count": 0, "bytes": 0}
    orig_iter_rows = db_mod._CursorAdapter.iter_rows

    def counting_iter_rows(self, sql: str, params=()):
        gen = orig_iter_rows(self, sql, params)
        try:
            for row in gen:
                yielded_rows["count"] += 1
                yielded_rows["bytes"] += len(str(row.get("payload_json", "")).encode("utf-8"))
                yield row
        finally:
            gen.close()

    monkeypatch.setattr(db_mod._CursorAdapter, "iter_rows", counting_iter_rows)
    page = db.list_attempts_page("org_a", "backend", limit=500, max_page_bytes=220_000)
    assert page["snapshot_mismatch"] is False
    assert len(page["attempts"]) == 2
    assert page["has_more"] is True
    assert page["next_cursor"] == "2026-12-01-cc000001"
    # Stopped immediately after reading the 3rd row (2 emitted + 1 lookahead that tripped budget), NOT all 10!
    assert yielded_rows["count"] == 3, f"expected 3 rows streamed, got {yielded_rows['count']}"


def test_r3_p2_12_grader_upstream_errors_502_and_vary_origin_on_500_502(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from wisemem_saas.grader import SandboxedGitHubFetcher

    db_path = tmp_path / "grader_err.db"
    cfg = SaaSConfig(database_url=f"sqlite:///{db_path}", grader_rate_limit_per_minute=50)
    db = Database(cfg.database_url)

    # 1. Timeout in SandboxedGitHubFetcher -> handled 502 JSON + Vary: Origin + CORS!
    import wisemem_saas.grader as grader_mod

    class TimeoutHTTPXClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args) -> None:
            pass

        def get(self, *args, **kwargs):
            raise httpx.ReadTimeout("GitHub metadata timeout")

    monkeypatch.setattr(grader_mod.httpx, "Client", TimeoutHTTPXClient)
    app_timeout = create_app(config=cfg, db=db, repo_fetcher=SandboxedGitHubFetcher())
    client_t = TestClient(app_timeout)

    r_scan_post = client_t.post(
        "/api/scan",
        json={"repo": "acme/timeout"},
        headers={"Origin": "https://wisemem.ai"},
    )
    assert r_scan_post.status_code == 502
    assert "origin" in (r_scan_post.headers.get("vary") or "").lower()
    assert r_scan_post.headers.get("access-control-allow-origin") == "https://wisemem.ai"

    r_scan_get = client_t.get("/api/scan/acme/timeout")
    assert r_scan_get.status_code == 502
    assert "origin" in (r_scan_get.headers.get("vary") or "").lower()
    assert "access-control-allow-origin" not in r_scan_get.headers

    # Badge gracefully falls back to unscanned SVG with Vary: Origin + CORS.
    r_badge_t = client_t.get("/api/badge/acme/timeout.svg", headers={"Origin": "https://wisemem.ai"})
    assert r_badge_t.status_code == 200
    assert "origin" in (r_badge_t.headers.get("vary") or "").lower()
    assert r_badge_t.headers.get("access-control-allow-origin") == "https://wisemem.ai"

    # 2. Unhandled RuntimeError escaping on /api/scan and /api/badge -> handled 500 JSON WITH Vary: Origin + CORS!
    class CrashingFetcher:
        def resolve_public_repo(self, owner: str, repo: str) -> PublicRepoMeta:
            raise RuntimeError("unexpected internal crash")

        def clone_repo(self, meta: PublicRepoMeta, dest_dir: Path, *, timeout: float) -> None:
            raise RuntimeError("unexpected internal crash")

    app_crash = create_app(config=cfg, db=db, repo_fetcher=CrashingFetcher())
    client_c = TestClient(app_crash)

    r_500_scan = client_c.get("/api/scan/acme/boom", headers={"Origin": "https://wisemem.ai"})
    assert r_500_scan.status_code == 500
    assert "origin" in (r_500_scan.headers.get("vary") or "").lower()
    assert r_500_scan.headers.get("access-control-allow-origin") == "https://wisemem.ai"

    # Force crash inside get_badge_grade too.
    monkeypatch.setattr(app_crash.state.grader, "get_badge_grade", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    r_500_badge = client_c.get("/api/badge/acme/boom.svg", headers={"Origin": "https://wisemem.ai"})
    assert r_500_badge.status_code == 500
    assert "origin" in (r_500_badge.headers.get("vary") or "").lower()
    assert r_500_badge.headers.get("access-control-allow-origin") == "https://wisemem.ai"


def test_r3_p2_14_and_p2_15_mcp_oversized_batch_correlation_response_only_202_and_note_parity(
    tmp_path: Path,
) -> None:
    from wisemem.analysis import audit as local_audit

    env = _make_test_env(tmp_path)
    client: TestClient = env["client"]
    keys = env["keys"]

    # 1. Response-only batch -> HTTP 202 Accepted with empty body!
    r_resp_batch = client.post(
        "/mcp",
        headers=_bearer(keys["a_read"]),
        json=[
            {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}},
            {"jsonrpc": "2.0", "id": "r2", "error": {"code": -32000, "message": "client error"}},
        ],
    )
    assert r_resp_batch.status_code == 202
    assert r_resp_batch.content == b""
    assert r_resp_batch.headers["mcp-protocol-version"] == "2025-03-26"

    # Single JSON-RPC response -> HTTP 202 empty body!
    r_resp_single = client.post(
        "/mcp",
        headers=_bearer(keys["a_read"]),
        json={"jsonrpc": "2.0", "id": 7, "result": {}},
    )
    assert r_resp_single.status_code == 202
    assert r_resp_single.content == b""

    # Mixed notification + response batch -> HTTP 202 empty body!
    r_mixed_202 = client.post(
        "/mcp",
        headers=_bearer(keys["a_read"]),
        json=[
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 9, "result": {}},
        ],
    )
    assert r_mixed_202.status_code == 202
    assert r_mixed_202.content == b""

    # 2. Oversized batch (3 individually valid ~225 KB responses = ~675 KB > 512 KiB) preserves per-request id correlation!
    big_files = [f"src/pkg_{j:03d}/" + ("f" * 160) + f"_{j:03d}.py" for j in range(120)]
    for idx in range(10):
        big_att = _make_attempt(
            attempt_id=f"2026-12-01-dd0000{idx:02d}",
            problem="big-payload",
            files=big_files,
            note="valid large attempt for batch size test",
        )
        assert client.put(
            f"/v1/repos/backend/attempts/{big_att['id']}",
            headers=_bearer(keys["a_write"]),
            json=big_att,
        ).status_code == 201

    # Verify a single call succeeds (~240 KB < 512 KiB).
    single_call = {
        "jsonrpc": "2.0",
        "id": "single-1",
        "method": "tools/call",
        "params": {"name": "wisemem_why", "arguments": {"repo_id": "backend", "problem": "big-payload"}},
    }
    r_single_ok = client.post("/mcp", headers=_bearer(keys["a_read"]), json=single_call)
    assert r_single_ok.status_code == 200
    assert r_single_ok.json()["id"] == "single-1"
    assert r_single_ok.json()["result"]["isError"] is False
    assert 180_000 < len(r_single_ok.content) < 512 * 1024

    # Batch 3 of them -> > 512 KiB -> correlated JSON-RPC error array with all 3 request IDs preserved!
    batch_ids: list[Any] = ["req-a", 42, "req-c"]
    batch_req = [
        {
            "jsonrpc": "2.0",
            "id": rid,
            "method": "tools/call",
            "params": {"name": "wisemem_why", "arguments": {"repo_id": "backend", "problem": "big-payload"}},
        }
        for rid in batch_ids
    ]
    r_over_batch = client.post("/mcp", headers=_bearer(keys["a_read"]), json=batch_req)
    assert r_over_batch.status_code == 200
    assert r_over_batch.headers["mcp-protocol-version"] == "2025-03-26"
    err_arr = r_over_batch.json()
    assert isinstance(err_arr, list) and len(err_arr) == 3
    assert [item["id"] for item in err_arr] == batch_ids
    assert all(item["error"]["code"] == -32000 for item in err_arr)

    # 3. P2-15: flagged_kept_for_human_review[] includes 'note' matching local analysis.audit() verbatim!
    flagged_att = _make_attempt(
        attempt_id="2026-12-01-ee000001",
        problem="flagged-note-parity",
        files=["src/flag.py"],
        predicted=["test_flag"],
        model="claude-3.5-sonnet",
        kept=True,
        fixed=[],
        already_passing=["test_flag"],
        note="kept for observability despite zero fixes",
    )
    assert client.put(
        f"/v1/repos/backend/attempts/{flagged_att['id']}",
        headers=_bearer(keys["a_write"]),
        json=flagged_att,
    ).status_code == 201

    r_up = client.post(
        "/mcp",
        headers=_bearer(keys["a_read"]),
        json={
            "jsonrpc": "2.0",
            "id": 100,
            "method": "tools/call",
            "params": {"name": "wisemem_upgrade_plan", "arguments": {"repo_id": "backend", "model": "claude-4-sonnet"}},
        },
    )
    assert r_up.status_code == 200
    plan = json.loads(r_up.json()["result"]["content"][0]["text"])
    remote_flagged = [x for x in plan["flagged_kept_for_human_review"] if x["id"] == flagged_att["id"]]
    assert len(remote_flagged) == 1
    assert remote_flagged[0]["note"] == "kept for observability despite zero fixes"

    # Compare exact schema keys & values against local wisemem.analysis.audit()!
    local_store = tmp_path / "parity_store"
    local_store.mkdir()
    (local_store / f"{flagged_att['id']}.json").write_text(json.dumps(flagged_att), encoding="utf-8")
    local_rep = local_audit(local_store)
    assert remote_flagged[0] == local_rep["flagged_kept"][0]


def test_r4_final_stripe_ordering_unscoped_checkout_micros_lease_pr_save_and_grader_502(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import wisemem_saas.grader as grader_mod
    from datetime import datetime, timedelta, timezone
    from wisemem_saas.grader import SandboxedGitHubFetcher

    env = _make_test_env(tmp_path)
    client: TestClient = env["client"]
    db: Database = env["db"]
    stripe_secret: str = env["stripe_secret"]
    gh_secret: str = env["gh_secret"]
    gh_client: FakeGitHubClient = env["gh_client"]

    def post_stripe(event_obj: dict[str, Any]):
        raw = json.dumps(event_obj).encode("utf-8")
        return client.post(
            "/webhooks/stripe",
            content=raw,
            headers={"Content-Type": "application/json", "Stripe-Signature": _sign_stripe(stripe_secret, raw)},
        )

    # 1. Exact Codex P1-2 sequence: A paid(100) -> B invoice.payment_failed(175) -> B paid(150) -> A canceled(200)
    #    Expected final org state: Team / past_due on sub_B!
    assert post_stripe({
        "id": "evt_r4_a_paid",
        "type": "checkout.session.completed",
        "created": 100,
        "data": {"object": {
            "id": "cs_r4_a", "customer": "cus_r4", "subscription": "sub_r4_a",
            "payment_status": "paid", "metadata": {"org_id": "org_a", "price_id": "price_pro_v1"},
        }},
    }).status_code == 200
    assert db.get_org("org_a")["plan"] == "pro"

    assert post_stripe({
        "id": "evt_r4_b_inv_fail",
        "type": "invoice.payment_failed",
        "created": 175,
        "data": {"object": {"customer": "cus_r4", "subscription": "sub_r4_b"}},
    }).status_code == 200

    assert post_stripe({
        "id": "evt_r4_b_paid",
        "type": "checkout.session.completed",
        "created": 150,
        "data": {"object": {
            "id": "cs_r4_b", "customer": "cus_r4", "subscription": "sub_r4_b",
            "payment_status": "paid", "metadata": {"org_id": "org_a", "price_id": "price_team_v1"},
        }},
    }).status_code == 200

    assert post_stripe({
        "id": "evt_r4_a_cancel",
        "type": "customer.subscription.deleted",
        "created": 200,
        "data": {"object": {"id": "sub_r4_a", "customer": "cus_r4"}},
    }).status_code == 200

    org_after = db.get_org("org_a")
    assert org_after["plan"] == "team"
    assert org_after["stripe_subscription_id"] == "sub_r4_b"
    assert org_after["subscription_status"] == "past_due"

    # 2. Unscoped checkout (subscription=None): async_payment_failed + unpaid checkout at same timestamp
    #    MUST NOT grant unpaid plan AND MUST NOT revoke unrelated active sub_r4_b!
    assert post_stripe({
        "id": "evt_r4_unscoped_fail",
        "type": "checkout.session.async_payment_failed",
        "created": 300,
        "data": {"object": {"id": "cs_unscoped_1", "customer": "cus_r4", "subscription": None, "metadata": {"org_id": "org_a"}}},
    }).status_code == 200
    assert post_stripe({
        "id": "evt_r4_unscoped_unpaid",
        "type": "checkout.session.completed",
        "created": 300,
        "data": {"object": {
            "id": "cs_unscoped_1", "customer": "cus_r4", "subscription": None,
            "payment_status": "unpaid", "metadata": {"org_id": "org_a", "price_id": "price_team_v1"},
        }},
    }).status_code == 200
    org_still = db.get_org("org_a")
    assert org_still["plan"] == "team"
    assert org_still["stripe_subscription_id"] == "sub_r4_b"

    # 3. Microsecond webhook lease: 1-second lease MUST NOT be reclaimed 2ms later!
    t0 = datetime(2026, 12, 29, 12, 0, 0, 999000, tzinfo=timezone.utc)
    outcome1, tok1 = db.claim_webhook_delivery(
        provider="stripe", delivery_id="deliv_micros", payload_sha256="a" * 64, lease_seconds=1.0, now_dt=t0
    )
    assert outcome1 == "claimed" and tok1 is not None
    outcome2, tok2 = db.claim_webhook_delivery(
        provider="stripe", delivery_id="deliv_micros", payload_sha256="a" * 64,
        lease_seconds=1.0, now_dt=t0 + timedelta(milliseconds=2),
    )
    assert outcome2 == "in_progress" and tok2 is None
    outcome3, tok3 = db.claim_webhook_delivery(
        provider="stripe", delivery_id="deliv_micros", payload_sha256="a" * 64,
        lease_seconds=1.0, now_dt=t0 + timedelta(seconds=1, milliseconds=1),
    )
    assert outcome3 == "claimed" and tok3 is not None

    # 4. Expired PR comment lease refuses save_pr_comment instead of overwriting successor!
    st1, ltok1, _ = db.acquire_pr_comment_lease(
        org_id="org_a", github_repo_id=1002, pr_number=777, head_sha="a" * 40, lease_seconds=1.0, now_dt=t0
    )
    assert st1 == "acquired" and ltok1 is not None
    st2, ltok2, _ = db.acquire_pr_comment_lease(
        org_id="org_a", github_repo_id=1002, pr_number=777, head_sha="a" * 40,
        lease_seconds=60.0, now_dt=t0 + timedelta(seconds=2),
    )
    assert st2 == "acquired" and ltok2 is not None
    db.save_pr_comment(
        org_id="org_a", github_repo_id=1002, pr_number=777, comment_id=55555, head_sha="a" * 40, lease_token=ltok2
    )
    with pytest.raises(Exception, match="lease expired"):
        db.save_pr_comment(
            org_id="org_a", github_repo_id=1002, pr_number=777, comment_id=99999, head_sha="a" * 40, lease_token=ltok1
        )
    assert db.get_pr_comment(org_id="org_a", github_repo_id=1002, pr_number=777)["comment_id"] == 55555

    # 5. Malformed upstream GitHub metadata ({} or []) returns 502 (not 403)!
    class MalformedMetaClient:
        def __init__(self, *args, **kwargs) -> None:
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args) -> None:
            pass
        def get(self, *args, **kwargs):
            return httpx.Response(200, json=[])

    monkeypatch.setattr(grader_mod.httpx, "Client", MalformedMetaClient)
    app_bad = create_app(config=SaaSConfig(database_url=f"sqlite:///{tmp_path / 'badmeta.db'}"), repo_fetcher=SandboxedGitHubFetcher())
    r_bad = TestClient(app_bad).post("/api/scan", json={"repo": "acme/malformed"})
    assert r_bad.status_code == 502




