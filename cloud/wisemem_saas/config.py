"""Configuration for Wise Memory Cloud (``wisemem-saas``)."""

from __future__ import annotations

import dataclasses
import json
import os
from typing import Mapping


def _parse_price_map(raw: str) -> dict[str, str]:
    text = raw.strip()
    if not text:
        return {}
    parsed = json.loads(text)
    if not isinstance(parsed, dict) or not all(
        isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
        for k, v in parsed.items()
    ):
        raise ValueError("STRIPE_PRICE_MAP must be a JSON object mapping Stripe price IDs to plan names")
    return {k.strip(): v.strip() for k, v in parsed.items()}


def _parse_origins(raw: str) -> tuple[str, ...]:
    items = [part.strip().rstrip("/").lower() for part in raw.split(",") if part.strip()]
    return tuple(items)


@dataclasses.dataclass(frozen=True)
class SaaSConfig:
    database_url: str = "sqlite:///wisemem_saas.db"
    github_webhook_secret: str = ""
    github_api_token: str = ""
    dashboard_base_url: str = "https://app.wisemem.ai"
    stripe_webhook_secret: str = ""
    stripe_api_key: str = ""
    stripe_price_map: Mapping[str, str] = dataclasses.field(default_factory=dict)
    mcp_allowed_origins: tuple[str, ...] = ("https://wisemem.ai", "https://app.wisemem.ai")
    grader_allowed_origins: tuple[str, ...] = ("https://wisemem.ai", "https://app.wisemem.ai")
    grader_max_concurrency: int = 4
    grader_rate_limit_per_minute: int = 20
    grader_clone_timeout: float = 30.0
    badge_cache_ttl_seconds: float = 300.0
    webhook_lease_seconds: float = 300.0
    max_attempts_per_repo: int = 10000
    scanner_version: str = "sim.scan.v1-grader.v1"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> SaaSConfig:
        src = os.environ if env is None else env
        origins_raw = src.get("MCP_ALLOWED_ORIGINS", "https://wisemem.ai,https://app.wisemem.ai")
        grader_origins_raw = src.get("GRADER_ALLOWED_ORIGINS", origins_raw)
        return cls(
            database_url=src.get("DATABASE_URL", "sqlite:///wisemem_saas.db").strip() or "sqlite:///wisemem_saas.db",
            github_webhook_secret=src.get("GITHUB_WEBHOOK_SECRET", "").strip(),
            github_api_token=src.get("GITHUB_API_TOKEN", "").strip(),
            dashboard_base_url=(src.get("DASHBOARD_BASE_URL", "https://app.wisemem.ai").strip() or "https://app.wisemem.ai").rstrip("/"),
            stripe_webhook_secret=src.get("STRIPE_WEBHOOK_SECRET", "").strip(),
            stripe_api_key=src.get("STRIPE_API_KEY", "").strip(),
            stripe_price_map=_parse_price_map(src.get("STRIPE_PRICE_MAP", "")),
            mcp_allowed_origins=_parse_origins(origins_raw),
            grader_allowed_origins=_parse_origins(grader_origins_raw),
            grader_max_concurrency=max(1, int(src.get("GRADER_MAX_CONCURRENCY", "4"))),
            grader_rate_limit_per_minute=max(1, int(src.get("GRADER_RATE_LIMIT_PER_MINUTE", "20"))),
            grader_clone_timeout=max(5.0, float(src.get("GRADER_CLONE_TIMEOUT", "30.0"))),
            badge_cache_ttl_seconds=max(0.0, float(src.get("BADGE_CACHE_TTL_SECONDS", "300.0"))),
            webhook_lease_seconds=max(1.0, float(src.get("WEBHOOK_LEASE_SECONDS", "300.0"))),
            max_attempts_per_repo=max(1, int(src.get("MAX_ATTEMPTS_PER_REPO", "10000"))),
            scanner_version=src.get("SCANNER_VERSION", "sim.scan.v1-grader.v1").strip() or "sim.scan.v1-grader.v1",
        )
