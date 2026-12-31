# Cloudflare Pages & Domain Redirect Setup (`wisemem.ai` + `wisememory.ai`)

Concise production setup for hosting `site/` on Cloudflare Pages under the canonical domain `https://wisemem.ai` and permanently redirecting `wisememory.ai` (apex + `www`) with full path and query-string preservation.

## 1. Register & Onboard Domains on Cloudflare Registrar

Cloudflare Registrar supports `.ai` domains at wholesale cost with free DNSSEC and Universal SSL:

1. In the Cloudflare dashboard, open **Domain Registration → Register domains**.
2. Register **`wisemem.ai`** (canonical primary domain) and **`wisememory.ai`** (secondary alias domain).
   - If either domain was registered elsewhere, add both zones to Cloudflare DNS and delegate their nameservers (or transfer them into Cloudflare Registrar).
3. On **both** zones (`wisemem.ai` and `wisememory.ai`), configure TLS:
   - **SSL/TLS → Overview**: select **Full (strict)**.
   - **SSL/TLS → Edge Certificates**: enable **Always Use HTTPS** and **Automatic HTTPS Rewrites**.

## 2. Connect Cloudflare Pages to `site/`

1. Go to **Workers & Pages → Create → Pages → Connect to Git**.
2. Select `skyzer/wise-memory-self-improvement-memory`.
3. Configure build settings:
   - **Production branch:** `main`
   - **Framework preset:** `None`
   - **Build command:** *(leave blank — `site/` is prebuilt static HTML/CSS/assets)*
   - **Build output directory:** `site`
4. Deploy and open the project's **Custom domains** tab:
   - Add **`wisemem.ai`** (Cloudflare automatically creates the proxied apex `CNAME` to `<project>.pages.dev` and provisions an edge certificate).
   - Optionally add **`www.wisemem.ai`** if you want `www.wisemem.ai` redirected to `https://wisemem.ai` via a Redirect Rule on the `wisemem.ai` zone (Section 4).
   - **Do NOT attach `wisememory.ai` as a Pages custom domain.** Serve redirects purely at the `wisememory.ai` zone edge so `wisememory.ai` never duplicates content or triggers loops.

## 3. Why Cloudflare Pages `_redirects` Cannot Do Cross-Domain Canonical Redirects

Cloudflare Pages `site/_redirects` matches **relative URL paths only** and has **no hostname predicate**:

- Writing `/* https://wisemem.ai/:splat 301` inside `site/_redirects` would apply equally to `wisemem.ai` itself and cause an **infinite 301 redirect loop** (or break static file serving if forced).
- Even for separate domains, `_redirects` only runs for requests routed into that Pages project and cannot scope rules by `http.host`.

Therefore, cross-domain redirects (`wisememory.ai` / `www.wisememory.ai` → `wisemem.ai`) **must** be configured as hostname-scoped **Cloudflare Redirect Rules** (Single Redirects) at the Cloudflare edge.

## 4. Configure Proxied DNS + Hostname-Scoped Redirect Rules

### Zone `wisememory.ai` (redirect apex + `www` to `wisemem.ai`)

1. **DNS → Records** — add originless proxied placeholder records so traffic reaches the Cloudflare edge (where Redirect Rules execute before any origin fetch):
   - `AAAA` record: Name `@`, IPv6 address `100::`, **Proxy status: Proxied** (orange cloud)
   - `AAAA` record: Name `www`, IPv6 address `100::`, **Proxy status: Proxied** (orange cloud)
   *(Alternatively, use `A` records pointing to `192.0.2.1` with **Proxied** enabled; Cloudflare terminates the request at the edge via the Redirect Rule.)*
2. **Rules → Overview → Redirect Rules → Create rule**:
   - **Rule name:** `Redirect wisememory.ai to wisemem.ai`
   - **When incoming requests match:** select **Custom filter expression** and enter:
     ```text
     (http.host eq "wisememory.ai") or (http.host eq "www.wisememory.ai")
     ```
   - **Then:**
     - **Type:** `Dynamic`
     - **Expression:**
       ```text
       concat("https://wisemem.ai", http.request.uri.path)
       ```
     - **Status code:** `301`
     - **Preserve query string:** **Checked (`true`)**
3. Click **Deploy**.

### Zone `wisemem.ai` (optional: canonicalize `www.wisemem.ai` → `wisemem.ai`)

If `www.wisemem.ai` is configured in DNS (proxied `AAAA` `100::` or a Cloudflare Pages custom domain):

1. **Rules → Overview → Redirect Rules → Create rule**:
   - **Rule name:** `Canonicalize www.wisemem.ai to apex`
   - **Custom filter expression:**
     ```text
     (http.host eq "www.wisemem.ai" and not starts_with(http.request.uri.path, "/.well-known/acme-challenge/"))
     ```
     *(Excluding `/.well-known/acme-challenge/` ensures Cloudflare Pages HTTP DCV certificate issuance and renewal for `www.wisemem.ai` are never intercepted by the 301 redirect.)*
   - **Type:** `Dynamic`
   - **Expression:**
     ```text
     concat("https://wisemem.ai", http.request.uri.path)
     ```
   - **Status code:** `301`
   - **Preserve query string:** **Checked (`true`)**

## 5. Verification Checklist (`curl -I`)

Run every check below once DNS and Universal SSL certificates show **Active**:

```bash
# 1. HTTPS apex alias -> HTTP 301 to canonical apex
curl -sSI https://wisememory.ai/ | grep -iE '^(HTTP/|location:)'
# Expected: HTTP/2 301  +  location: https://wisemem.ai/

# 2. HTTPS www alias -> HTTP 301 to canonical apex
curl -sSI https://www.wisememory.ai/ | grep -iE '^(HTTP/|location:)'
# Expected: HTTP/2 301  +  location: https://wisemem.ai/

# 3. HTTP (port 80) alias -> redirects cleanly to HTTPS canonical URL
curl -sSI http://wisememory.ai/ | grep -iE '^(HTTP/|location:)'
curl -sSI http://www.wisememory.ai/ | grep -iE '^(HTTP/|location:)'
# Expected: 301 to https://wisemem.ai/ (or 301 https upgrade followed by 301 to https://wisemem.ai/)

# 4. Deep path + query string preservation
curl -sSI "https://wisememory.ai/docs/benchmark?ref=hn&trial=86" | grep -iE '^(HTTP/|location:)'
# Expected: HTTP/2 301  +  location: https://wisemem.ai/docs/benchmark?ref=hn&trial=86

# 5. Primary domain loop-prevention check (MUST return 200 directly, NEVER 301)
curl -sSI https://wisemem.ai/ | grep -iE '^(HTTP/|location:)'
# Expected: HTTP/2 200  (no location header)

# 6. End-to-end bounded redirect trace (verifies <= 2 hops and zero redirect loops)
curl -sSI -L --max-redirs 3 "http://www.wisememory.ai/?utm_source=verify" | grep -iE '^(HTTP/|location:)'
# Expected: ends cleanly at HTTP/2 200 on https://wisemem.ai/?utm_source=verify
```

## 6. Deploying `api.wisemem.ai` on Cloudflare Workers Free + D1 (`workers/grader-api/`)

Run the Public Repo Grader (`POST /api/scan`, `GET /api/scan/{owner}/{repo}`), Dynamic SVG Badges (`GET /api/badge/{owner}/{repo}.svg`), and `/healthz` directly on Cloudflare's **Workers Free + D1** tier ($0/mo):

```bash
cd workers/grader-api

# 1. Create the D1 cache database (once per Cloudflare account)
npx wrangler d1 create wisemem-grader-cache
# Paste the returned database_id into workers/grader-api/wrangler.jsonc

# 2. Apply schema migrations to remote D1
npx wrangler d1 migrations apply wisemem-grader-cache --remote

# 3. (Recommended) Add a public-repo-only GitHub PAT to raise upstream quota from 60/hr -> 5,000/hr
npx wrangler secret put GITHUB_TOKEN

# 4. Deploy Worker + Custom Domain route (api.wisemem.ai)
npx wrangler deploy
```

- **Honest edge scope:** The Workers Free deployment serves only the Public Repo Grader & Dynamic SVG Badges (`/api/scan`, `/api/badge/*.svg`, `/healthz`). Non-grader Cloud Pro/Team routes (`/v1/*`, `/api/orgs/*`, `/mcp`, `/webhooks/*`) intentionally return `501 Not Implemented` so the edge grader never silently shadows the full multi-tenant `cloud/` control plane.
- **Full `cloud/` SaaS on Cloudflare Containers ($5/mo Workers Paid):** When upgrading to full team sync, GitHub App (`Wise Check`), Model-Upgrade Workbench, Remote MCP, and Stripe billing, enable Cloudflare Workers Paid ($5/mo) and deploy `cloud/Dockerfile` on Cloudflare Containers (or self-host via `docker build -f cloud/Dockerfile -t wisemem-saas .`).