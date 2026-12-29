# Wise Memory Cloud (`wisemem-saas`)

Standalone multi-tenant FastAPI control plane for Wise Memory (`wisemem`). Keeps the core `wisemem` CLI wheel strictly zero-dependency while providing managed team sync, GitHub App PR history checks, public repository grading, model-upgrade workbench triage, stateless read-only remote MCP, and Stripe billing webhooks.

## Features & Endpoints

| Surface | Endpoints | Security / Architecture Highlights |
| --- | --- | --- |
| **Health** | `GET /healthz` | Zero tenant metadata leaked |
| **Sync-Compatible Attempts** | `GET/PUT /v1/repos/{repo_id}/attempts[/{id}]`, `GET/PUT /v1/repos/{repo_id}/v1/attempts[/{id}]`, `GET/PUT /v1/attempts[/{id}]` | 100% wire-compatible with `wisemem-agent sync --remote https://.../v1/repos/<repo>`, `ETag`, `If-None-Match`, `If-Match`, `409`/`412`, `snapshot` consistency |
| **Cross-Repo Team Queries** | `GET /v1/orgs/{org}/why`, `GET /v1/orgs/{org}/dead-ends` | Strict org isolation (`403` cross-tenant), in-memory query over DB rows |
| **GitHub App "Wise Check"** | `POST /webhooks/github` | <= 1 MiB bounded raw read, HMAC-SHA256, durable `webhook_deliveries` dedup, repo+installation binding, public-repo consent gate & aggregate-only default, fixed `https://api.github.com` origin, 3,000-file pagination cap, updates only stored bot comment ID |
| **Public Repo Grader & Badge** | `POST /api/scan`, `GET /api/scan/{owner}/{repo}`, `GET /api/badge/{owner}/{repo}.svg` | Bounded regex validation, sandboxed shallow clone (`http.followRedirects=false`, no proxy/symlinks/LFS, process-group `SIGKILL`), singleflight dedup, rate limiting, `scan_cache`, explicit heuristic disclaimer |
| **Model-Upgrade Workbench** | `GET /api/orgs/{org}/upgrade-workbench`, `POST /api/orgs/{org}/upgrade-workbench/reviews` | Strictly separates test-measured `reverified` (zero audit flags incl. `kept_without_fix`) from manual `review_status` (`pending_review` / `acknowledged` / `archived`) |
| **Stateless Read-Only MCP** | `POST /mcp` | Pinned `MCP-Protocol-Version: 2025-03-26`, Origin allowlist, Bearer auth on every request, 128 KiB req / 512 KiB resp cap, 3 read-only tools (`wisemem_why`, `wisemem_tldr`, `wisemem_upgrade_plan` with explicit `model`) |
| **Stripe Webhooks** | `POST /webhooks/stripe` | Raw-body HMAC-SHA256 (`t=...,v1=...`) with 300s tolerance, durable dedup, `STRIPE_PRICE_MAP` allowlist, org/customer binding verification |

## Local Development

```bash
# Install core wisemem + cloud package (with SQLite default)
pip install -e .. -e ".[dev]"

# Run server locally
DATABASE_URL=sqlite:///./wisemem_saas.db wisemem-saas --host 127.0.0.1 --port 8080

# Run full test suite via uv
uv run --with fastapi --with httpx --with pytest --with pydantic \
  --with .. --with . pytest tests -v
```

## Environment Variables

- `DATABASE_URL` — `sqlite:///wisemem_saas.db` (default) or `postgresql://user:pass@host:5432/db` (requires `wisemem-saas[postgres]`)
- `GITHUB_WEBHOOK_SECRET` — GitHub App webhook HMAC secret
- `GITHUB_API_TOKEN` — GitHub API bearer token for PR files / comments & public repo metadata
- `DASHBOARD_BASE_URL` — Base URL linked from aggregate PR comments (default: `https://app.wisemem.ai`)
- `STRIPE_WEBHOOK_SECRET` — Stripe webhook signing secret (`whsec_...`)
- `STRIPE_API_KEY` — Stripe secret API key (`sk_...`, required for authoritative Checkout Session `line_items` lookups when webhook payloads omit inline line items and `metadata.price_id`; missing or failing lookups return retryable HTTP `502` instead of permanent rejection)
- `STRIPE_PRICE_MAP` — JSON allowlist mapping Stripe price IDs to plan names (e.g. `{"price_pro":"pro","price_team":"team"}`)
- `MCP_ALLOWED_ORIGINS` — Comma-separated browser `Origin` allowlist for `POST /mcp`
- `GRADER_ALLOWED_ORIGINS` — Comma-separated browser `Origin` allowlist for Public Repo Grader CORS (`/api/scan`, `/api/badge`; defaults to `MCP_ALLOWED_ORIGINS`)
- `BADGE_CACHE_TTL_SECONDS` — Badge cache TTL & HTTP `Cache-Control` `max-age` in seconds (default: `300`; set `0` for `Cache-Control: no-store` and live revalidation on every request)
- `WEBHOOK_LEASE_SECONDS` — Webhook processing lease duration in seconds (default: `300`; retries during an active lease receive HTTP `503` with `Retry-After: 5`)
- `GRADER_MAX_CONCURRENCY` — Concurrent sandboxed clones (default: `4`)
- `GRADER_RATE_LIMIT_PER_MINUTE` — Per-client scan limit per 60s (default: `20`)

## Deploy on Railway / Docker

Build from the repository root so both `wisemem` and `cloud/` are bundled:

```bash
docker build -f cloud/Dockerfile -t wisemem-saas .
docker run -p 8080:8080 -e DATABASE_URL=sqlite:////data/wisemem.db wisemem-saas
```
