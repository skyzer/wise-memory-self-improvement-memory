# Wise Memory Public Repo Grader Worker (`api.wisemem.ai`)

Production-hardened Cloudflare Worker + D1 edge API serving the public Wise Memory Repo Grader and dynamic SVG badges with **zero runtime npm dependencies**.

## Endpoints

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/healthz` | Health check, service version, and `scanner_version` (`sim.scan.v1-github-shallow.v1`) |
| `POST` | `/api/scan` | Shallow public GitHub repo scan (`{"repo":"owner/repo"}` or `{"owner":"...","repo":"..."}`) |
| `GET` | `/api/scan/{owner}/{repo}` | Shallow public GitHub repo scan via path parameters |
| `GET` | `/api/badge/{owner}/{repo}.svg` | Dynamic XML-escaped SVG readiness badge (originless embeds supported; 0 D1 writes on fresh cache hit) |
| `*` | `/v1/*`, `/api/orgs/*`, `/mcp`, `/webhooks/*` | Returns `501` pointing to self-hosted `cloud/` deployment |

## Security & Architecture Highlights

- **Strict SSRF & Input Guardrails**: Regex-validated `owner`/`repo` identifiers (parity with `cloud/wisemem_saas/grader.py`), hardcoded `https://api.github.com` origin, `redirect: "manual"` with immediate refusal & body cancellation on any `3xx` redirect (including `301`/`308` transfer invalidation), strict streaming UTF-8 body cap (16 KiB -> `413`, UTF-8 BOM rejected), and RFC 8259 strict JSON parser rejecting duplicate keys, non-finite numbers, lone UTF-16 surrogates, and nesting depth > 32.
- **Public-Only Visibility Enforcement & Monotonic Invalidation Fences**: Affirmatively requires BOTH `private === false` AND `visibility === "public"` on `/api/scan` before serving or reusing cached reports. Confirmed `403`/`404`/non-public responses immediately purge `repo_latest`, `scan_cache`, and `scan_leases` AND increment persistent `repo_fences` so concurrent in-flight scans can never resurrect purged private repositories.
- **Rate-Limit vs. Access-Denied Separation**: Confirmed GitHub rate limits (`429` or `403` with `x-ratelimit-remaining: 0`, `retry-after`, or rate-limit body) record an `upstream_state` cooldown (`503`) without purging valid cached grades. Non-transient errors (`401`, `403`, `404`, redirects) are never eligible for stale badge fallback.
- **Bounded Subrequest, Deadline & Memory Budgets**: Pin `head_sha` and `head_tree_sha` prior to merge-commit filtering; inspect non-recursive root tree (refusing `120000` symlinks) + up to 3 regular manifests (256 KiB cap each) + up to 12 matching revert/fix/model-prompt commits (concurrency <= 3, cumulative 2 MiB byte cap, 15s scan deadline enforced through body streaming, sibling abort on fatal denial/budget/rate-limit). Non-deterministic degradation sets `window.partial = true` with explicit `window.warnings` and never poisons immutable `scan_cache`.
- **D1 Concurrency, Retention & Cache Safety**: Bounded CAS retry on `repo_latest.generation` ensures newer HEAD observations deterministically win races; expiring `scan_leases` deduplicate cross-isolate scans; zero-increment conditional sliding-window rate limits hash IPs with SHA-256; bounded `Cache-Control` TTLs never extend badge lifetime past fresh or 24h stale limits.

## Testing Locally (Zero Dependencies)

Requires Node.js >= 22:

```bash
cd workers/grader-api
npm test
```

## Local Development with Wrangler + D1

1. Apply the D1 migration locally:

```bash
npx wrangler d1 migrations apply wisemem-grader-cache --local
```

2. Run the Worker locally:

```bash
npx wrangler dev
```

3. Verify locally:

```bash
curl -s http://127.0.0.1:8787/healthz
curl -s -X POST http://127.0.0.1:8787/api/scan \
  -H "Content-Type: application/json" \
  -d '{"repo":"pydantic/pydantic"}'
curl -s http://127.0.0.1:8787/api/badge/pydantic/pydantic.svg
```

## Production Provisioning & Deploy

1. Create the D1 database once and copy the returned `database_id` into `wrangler.jsonc`:

```bash
npx wrangler d1 create wisemem-grader-cache
```

2. Apply migrations to the remote D1 database:

```bash
npx wrangler d1 migrations apply wisemem-grader-cache --remote
```

3. *(Recommended)* Configure an optional read-only public GitHub token secret to raise GitHub API limits from 60 req/hr to 5,000 req/hr:

```bash
npx wrangler secret put GITHUB_TOKEN
```

*(Optional)* Configure a custom rate-limit IP hashing salt:

```bash
npx wrangler secret put RATE_LIMIT_SALT
```

4. Deploy the Worker to `api.wisemem.ai`:

```bash
npx wrangler deploy
```

## Configuration (`wrangler.jsonc`)

- `GRADER_ALLOWED_ORIGINS`: Comma-separated strict CORS allowlist (default: `https://wisemem.ai,https://wisemem.pages.dev`)
- `BADGE_CACHE_TTL_SECONDS`: Fresh badge TTL in seconds (default: `300`)
- `RATE_LIMIT_PER_MINUTE`: Per-client weighted sliding-window limit per minute (default: `20`)
- `GITHUB_TOKEN` *(secret)*: Optional GitHub personal access token / fine-grained read-only public token
- `RATE_LIMIT_SALT` *(secret)*: Optional salt for SHA-256 IP hashing in `rate_limits`
