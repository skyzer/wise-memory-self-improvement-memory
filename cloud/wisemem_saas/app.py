"""FastAPI application factory and CLI entrypoint for Wise Memory Cloud (``wisemem-saas``)."""

from __future__ import annotations

import argparse
import os
from typing import Sequence

import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from . import __version__
from .config import SaaSConfig
from .db import Database
from .github_app import FixedOriginGitHubAPIClient, GitHubAPIClient, router as github_router
from .grader import GraderService, RepoFetcher, SandboxedGitHubFetcher, router as grader_router
from .mcp_http import router as mcp_router
from .stripe_billing import FixedOriginStripeAPIClient, StripeAPIClient, router as stripe_router
from .sync_api import router as sync_router
from .workbench import router as workbench_router


def _append_vary_origin(response: Response) -> None:
    existing_vary = response.headers.get("vary")
    if existing_vary:
        parts = [p.strip().lower() for p in existing_vary.split(",") if p.strip()]
        if "origin" not in parts:
            response.headers["Vary"] = f"{existing_vary}, Origin"
    else:
        response.headers["Vary"] = "Origin"


def create_app(
    *,
    config: SaaSConfig | None = None,
    db: Database | None = None,
    github_client: GitHubAPIClient | None = None,
    repo_fetcher: RepoFetcher | None = None,
    stripe_client: StripeAPIClient | None = None,
) -> FastAPI:
    cfg = config if config is not None else SaaSConfig.from_env()
    database = db if db is not None else Database(cfg.database_url)
    gh_client: GitHubAPIClient = (
        github_client
        if github_client is not None
        else FixedOriginGitHubAPIClient(token=cfg.github_api_token)
    )
    fetcher: RepoFetcher = (
        repo_fetcher
        if repo_fetcher is not None
        else SandboxedGitHubFetcher(token=cfg.github_api_token)
    )
    st_client: StripeAPIClient | None = (
        stripe_client
        if stripe_client is not None
        else (FixedOriginStripeAPIClient(api_key=cfg.stripe_api_key) if cfg.stripe_api_key else None)
    )
    grader = GraderService(
        db=database,
        fetcher=fetcher,
        scanner_version=cfg.scanner_version,
        max_concurrency=cfg.grader_max_concurrency,
        rate_limit_per_minute=cfg.grader_rate_limit_per_minute,
        clone_timeout=cfg.grader_clone_timeout,
        badge_cache_ttl_seconds=cfg.badge_cache_ttl_seconds,
    )

    app = FastAPI(
        title="Wise Memory Cloud",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.config = cfg
    app.state.db = database
    app.state.github_client = gh_client
    app.state.stripe_client = st_client
    app.state.grader = grader

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        path = request.url.path
        is_public_grader = path == "/api/scan" or path.startswith("/api/scan/") or path.startswith("/api/badge/")
        raw_origin = (request.headers.get("origin") or "").strip()
        norm_origin = raw_origin.rstrip("/").lower()
        allowed_origins = set(cfg.grader_allowed_origins)

        if is_public_grader and request.method == "OPTIONS":
            if not raw_origin or norm_origin not in allowed_origins:
                resp = JSONResponse(status_code=403, content={"error": "Origin not allowed for Repo Grader CORS"})
                _append_vary_origin(resp)
                resp.headers.setdefault("X-Content-Type-Options", "nosniff")
                resp.headers.setdefault("X-Frame-Options", "DENY")
                resp.headers.setdefault("Referrer-Policy", "no-referrer")
                resp.headers.setdefault("Cache-Control", "no-store")
                return resp
            resp = Response(status_code=204)
            resp.headers["Access-Control-Allow-Origin"] = raw_origin
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
            resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
            resp.headers["Access-Control-Max-Age"] = "600"
            _append_vary_origin(resp)
            resp.headers["X-Content-Type-Options"] = "nosniff"
            resp.headers["X-Frame-Options"] = "DENY"
            resp.headers["Referrer-Policy"] = "no-referrer"
            resp.headers["Cache-Control"] = "no-store"
            return resp

        try:
            response = await call_next(request)
        except Exception:
            response = JSONResponse(status_code=500, content={"error": "internal server error"})
        if is_public_grader:
            _append_vary_origin(response)
            if raw_origin and norm_origin in allowed_origins:
                response.headers["Access-Control-Allow-Origin"] = raw_origin
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.get("/healthz")
    def healthz() -> JSONResponse:
        return JSONResponse(status_code=200, content={"status": "ok", "service": "wisemem-saas", "version": __version__})

    app.include_router(sync_router)
    app.include_router(github_router)
    app.include_router(grader_router)
    app.include_router(workbench_router)
    app.include_router(mcp_router)
    app.include_router(stripe_router)

    return app


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wisemem-saas", description="Run Wise Memory Cloud FastAPI server.")
    parser.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"), help="bind host")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8080")), help="bind port")
    args = parser.parse_args(argv)
    app = create_app()
    uvicorn.run(app, host=args.host, port=args.port, server_header=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
