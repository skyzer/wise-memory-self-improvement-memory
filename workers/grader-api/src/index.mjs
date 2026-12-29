/**
 * Wise Memory Public Repo Grader & Dynamic SVG Badge Cloudflare Worker (api.wisemem.ai).
 *
 * Routes:
 * - OPTIONS *                        : Strict allowlist CORS preflight (204 / 403, Vary: Origin)
 * - GET/HEAD /healthz                : Service health & scanner version
 * - POST /api/scan                   : Public repo heuristic scan (JSON body)
 * - GET /api/scan/{owner}/{repo}     : Public repo heuristic scan (path params)
 * - GET/HEAD /api/badge/{owner}/{repo}.svg: Dynamic SVG readiness badge (originless OK)
 * - /v1/*, /api/orgs/*, /mcp, /webhooks/* : 501 (reserved for self-hosted cloud/)
 */

import {
  DEFAULT_LEASE_TTL_MS,
  acquireLease,
  checkRateLimit,
  getCachedScan,
  getLatestRepo,
  getRepoFenceState,
  getUpstreamCooldown,
  hashClientIp,
  invalidateRepo,
  invalidateSlug,
  isRepoFenced,
  publishScanResult,
  releaseLease,
  setUpstreamCooldown,
  touchCachedScan,
  upsertLatestRepo,
} from "./cache.mjs";
import { GitHubError, createGitHubClient } from "./github.mjs";
import {
  PUBLIC_GRADE_SCHEMA,
  SCANNER_VERSION,
  computeHeuristicGrade,
  renderBadgeSvg,
} from "./scoring.mjs";
import {
  HttpError,
  MAX_SCAN_REQUEST_BYTES,
  parseRepoSlug,
  readBoundedUtf8,
  safeDecodePathSegment,
  strictJsonParse,
  validateOwnerRepo,
} from "./validation.mjs";

const SERVICE_NAME = "wisemem-grader-api";
const SERVICE_VERSION = "1.1.0";
const MAX_STALE_BADGE_AGE_MS = 24 * 60 * 60 * 1000;

const DEFAULT_ALLOWED_ORIGINS = "https://wisemem.ai,https://wisemem.pages.dev";
const DEFAULT_BADGE_TTL_SECONDS = 300;
const DEFAULT_RATE_LIMIT_PER_MINUTE = 20;

const RESERVED_CLOUD_DETAIL =
  "This edge deployment serves the public Wise Memory Repo Grader and SVG Badges only. " +
  "Cloud Pro/Team endpoints (/v1/*, /api/orgs/*, /mcp, /webhooks/*) require self-hosting the full " +
  "Wise Memory Cloud backend (see cloud/README.md).";

/**
 * Parse Worker environment variables into normalized config.
 *
 * @param {Record<string, any>} env
 */
function readConfig(env) {
  const rawOrigins =
    typeof env?.GRADER_ALLOWED_ORIGINS === "string"
      ? env.GRADER_ALLOWED_ORIGINS
      : DEFAULT_ALLOWED_ORIGINS;
  const allowedOrigins = new Set(
    rawOrigins
      .split(/[\s,]+/)
      .map((item) => item.trim().replace(/\/+$/, "").toLowerCase())
      .filter(Boolean),
  );

  const ttlParsed = Number.parseInt(
    env?.BADGE_CACHE_TTL_SECONDS !== undefined ? String(env.BADGE_CACHE_TTL_SECONDS) : "",
    10,
  );
  const badgeCacheTtlSeconds = Number.isFinite(ttlParsed)
    ? Math.max(0, ttlParsed)
    : DEFAULT_BADGE_TTL_SECONDS;

  const rlParsed = Number.parseInt(
    env?.RATE_LIMIT_PER_MINUTE !== undefined ? String(env.RATE_LIMIT_PER_MINUTE) : "",
    10,
  );
  const rateLimitPerMinute = Number.isFinite(rlParsed)
    ? Math.max(1, rlParsed)
    : DEFAULT_RATE_LIMIT_PER_MINUTE;

  const githubToken = typeof env?.GITHUB_TOKEN === "string" ? env.GITHUB_TOKEN.trim() : "";
  const rateLimitSalt =
    typeof env?.RATE_LIMIT_SALT === "string" && env.RATE_LIMIT_SALT
      ? env.RATE_LIMIT_SALT
      : "wisemem-grader-v1";

  return {
    allowedOrigins,
    badgeCacheTtlSeconds,
    rateLimitPerMinute,
    githubToken,
    rateLimitSalt,
  };
}

/**
 * Append Origin to Vary without duplicating entries.
 *
 * @param {Headers} headers
 */
function appendVaryOrigin(headers) {
  const existing = headers.get("vary");
  if (!existing) {
    headers.set("Vary", "Origin");
    return;
  }
  const parts = existing
    .split(",")
    .map((p) => p.trim().toLowerCase())
    .filter(Boolean);
  if (!parts.includes("origin")) {
    headers.set("Vary", `${existing}, Origin`);
  }
}

/**
 * Apply universal security headers, Vary: Origin, and strict allowlist CORS to every response.
 *
 * @param {Response} response
 * @param {string} rawOrigin
 * @param {Set<string>} allowedOrigins
 * @param {{ isSvg?: boolean }} [options]
 * @returns {Response}
 */
function finalizeResponse(response, rawOrigin, allowedOrigins, { isSvg = false } = {}) {
  const headers = new Headers(response.headers);
  appendVaryOrigin(headers);

  const normOrigin = rawOrigin.replace(/\/+$/, "").toLowerCase();
  if (rawOrigin && allowedOrigins.has(normOrigin)) {
    headers.set("Access-Control-Allow-Origin", rawOrigin);
  }

  headers.set("X-Content-Type-Options", "nosniff");
  headers.set("Referrer-Policy", "no-referrer");
  if (isSvg) {
    headers.set("Content-Security-Policy", "default-src 'none'; sandbox");
  } else {
    headers.set("X-Frame-Options", "DENY");
    if (!headers.has("Cache-Control")) {
      headers.set("Cache-Control", "no-store");
    }
  }

  return new Response(response.body, {
    status: response.status,
    statusText: response.statusText,
    headers,
  });
}

/**
 * Build a JSON response with UTF-8 content type.
 *
 * @param {number} status
 * @param {unknown} payload
 * @param {Record<string, string>} [extraHeaders]
 */
function jsonResponse(status, payload, extraHeaders = {}) {
  const headers = new Headers(extraHeaders);
  headers.set("Content-Type", "application/json; charset=utf-8");
  return new Response(JSON.stringify(payload), { status, headers });
}

/**
 * Build an SVG badge response with hardened headers and explicit cache policy.
 *
 * @param {string} grade
 * @param {string} cacheControl
 */
function svgBadgeResponse(grade, cacheControl) {
  const svg = renderBadgeSvg(grade);
  return new Response(svg, {
    status: 200,
    headers: {
      "Content-Type": "image/svg+xml; charset=utf-8",
      "Cache-Control": cacheControl,
      "X-Content-Type-Options": "nosniff",
      "Content-Security-Policy": "default-src 'none'; sandbox",
    },
  });
}

/**
 * Extract client IP address from Cloudflare headers (hashed before any D1 storage).
 *
 * @param {Request} request
 * @returns {string}
 */
function extractClientIp(request) {
  const cfIp = (request.headers.get("cf-connecting-ip") || "").trim();
  if (cfIp) {
    return cfIp;
  }
  const xff = (request.headers.get("x-forwarded-for") || "").trim();
  if (xff) {
    const first = xff.split(",")[0].trim();
    if (first) {
      return first;
    }
  }
  return "unknown";
}

/**
 * Check whether pathname hits a reserved Cloud Pro/Team route.
 *
 * @param {string} pathname
 * @returns {boolean}
 */
function isReservedCloudPath(pathname) {
  return (
    pathname === "/mcp" ||
    pathname.startsWith("/mcp/") ||
    pathname === "/v1" ||
    pathname.startsWith("/v1/") ||
    pathname === "/api/orgs" ||
    pathname.startsWith("/api/orgs/") ||
    pathname === "/webhooks" ||
    pathname.startsWith("/webhooks/")
  );
}

/**
 * Parse /api/scan/{owner}/{repo} path params strictly.
 *
 * @param {string} pathname
 * @returns {{ owner: string, repo: string } | null}
 */
function matchScanPath(pathname) {
  if (!pathname.startsWith("/api/scan/")) {
    return null;
  }
  const tail = pathname.slice("/api/scan/".length);
  const parts = tail.split("/");
  if (parts.length !== 2) {
    return null;
  }
  const owner = safeDecodePathSegment(parts[0]);
  const repo = safeDecodePathSegment(parts[1]);
  return validateOwnerRepo(owner, repo);
}

/**
 * Parse /api/badge/{owner}/{repo}.svg path params strictly.
 *
 * @param {string} pathname
 * @returns {{ owner: string, repo: string } | null}
 */
function matchBadgePath(pathname) {
  if (!pathname.startsWith("/api/badge/") || !pathname.endsWith(".svg")) {
    return null;
  }
  const tail = pathname.slice("/api/badge/".length, -".svg".length);
  const parts = tail.split("/");
  if (parts.length !== 2) {
    return null;
  }
  const owner = safeDecodePathSegment(parts[0]);
  const repo = safeDecodePathSegment(parts[1]);
  return validateOwnerRepo(owner, repo);
}

/**
 * Safely reconcile a cached scan report when a repository was transferred/renamed to a
 * new canonical full_name while retaining the same (github_repo_id, head_sha).
 *
 * @param {Record<string, any>} cachedReport
 * @param {{ fullName: string, owner: string, repo: string }} meta
 */
function reconcileReportMetadata(cachedReport, meta) {
  const canonicalBadgeUrl = `/api/badge/${meta.owner}/${meta.repo}.svg`;
  const needsUpdate =
    cachedReport.full_name !== meta.fullName ||
    cachedReport.badge_url !== canonicalBadgeUrl ||
    (cachedReport.scan && cachedReport.scan.repo !== meta.repo);

  if (!needsUpdate) {
    return { report: { ...cachedReport, cached: true }, changed: false };
  }

  const nextScan = cachedReport.scan
    ? { ...cachedReport.scan, repo: meta.repo }
    : cachedReport.scan;
  const nextReport = {
    ...cachedReport,
    full_name: meta.fullName,
    badge_url: canonicalBadgeUrl,
    scan: nextScan,
  };
  return { report: { ...nextReport, cached: true }, persistedReport: { ...nextReport, cached: false }, changed: true };
}

/**
 * Never let a D1 purge error mask a confirmed upstream access denial (403/404) or
 * convert it into a transient error eligible for stale badge fallback.
 */
async function safeInvalidateRepo(db, params) {
  try {
    await invalidateRepo(db, params);
  } catch {
    // Preserve original denial error.
  }
}

async function safeInvalidateSlug(db, params) {
  try {
    await invalidateSlug(db, params);
  } catch {
    // Preserve original redirect/move error.
  }
}

async function safeSetCooldown(db, params) {
  try {
    await setUpstreamCooldown(db, params);
  } catch {
    // Preserve original rate-limit error.
  }
}

/**
 * Create the Cloudflare Worker fetch handler with optional dependency injection for tests.
 *
 * @param {{
 *   fetchImpl?: typeof fetch,
 *   now?: () => number,
 *   sleep?: (ms: number) => Promise<void>,
 *   randomToken?: () => string,
 *   scanDeadlineMs?: number,
 *   requestTimeoutMs?: number,
 *   maxTotalBytes?: number,
 *   leaseTtlMs?: number,
 *   leasePollAttempts?: number,
 *   leasePollDelayMs?: number,
 * }} [deps]
 */
export function createHandler(deps = {}) {
  const now = deps.now || (() => Date.now());
  const sleep =
    deps.sleep ||
    ((ms) => new Promise((resolve) => setTimeout(resolve, ms)));
  const randomToken =
    deps.randomToken ||
    (() =>
      typeof crypto.randomUUID === "function"
        ? crypto.randomUUID()
        : `${Date.now()}-${Math.random().toString(16).slice(2)}`);
  const leaseTtlMs = deps.leaseTtlMs ?? DEFAULT_LEASE_TTL_MS;
  const leasePollAttempts = deps.leasePollAttempts ?? 4;
  const leasePollDelayMs = deps.leasePollDelayMs ?? 250;

  /**
   * Handle GitHub errors consistently: record cooldown on rate limit, purge cache +
   * advance fence on private/missing, purge old slug on confirmed redirect/move.
   */
  async function handleGitHubFailure(err, { db, fullNameLower, knownRepoId = null }) {
    if (!(err instanceof GitHubError)) {
      return;
    }
    const ts = now();
    if (err.isRateLimited) {
      await safeSetCooldown(db, {
        cooldownUntilMs: err.cooldownUntilMs,
        reason: err.detail,
        nowMs: ts,
      });
    } else if (err.isPrivateOrMissing) {
      await safeInvalidateRepo(db, {
        fullNameLower,
        githubRepoId: err.githubRepoId ?? knownRepoId,
        nowMs: ts,
      });
    } else if (err.isMovedSlug) {
      await safeInvalidateSlug(db, {
        fullNameLower,
        nowMs: ts,
      });
    }
  }

  /**
   * Execute a verified public repository scan (Steps 1-5 + D1 caching + fence + lease dedup).
   *
   * P0 invariants:
   * - ALWAYS verifies private === false AND visibility === "public" before serving full scan JSON.
   * - NEVER serves stale cached scan JSON if public status cannot be established.
   * - ALWAYS purges D1 cache + bumps monotonic repo_fences on confirmed 403/404/private/internal.
   * - NEVER lets an in-flight scan resurrect a purged repository or deliver HTTP 200 after fencing.
   */
  async function executeScan({ owner, repo, db, github }) {
    const fullNameLower = `${owner}/${repo}`.toLowerCase();

    // Check recorded upstream GitHub rate-limit cooldown BEFORE calling GitHub.
    const cooldown = await getUpstreamCooldown(db, { nowMs: now() });
    if (cooldown.active) {
      throw new HttpError(503, "GitHub API temporarily rate-limited; retry shortly", {
        headers: { "Retry-After": String(cooldown.retryAfterSeconds) },
        code: "UPSTREAM_COOLDOWN",
      });
    }

    // Capture requestStartedAtMs + slug fence generation (+ id fence if known) BEFORE GitHub I/O.
    const requestStartedAtMs = now();
    const initialSlugFence = await getRepoFenceState(db, { fullNameLower });
    const priorLatest = await getLatestRepo(db, {
      fullNameLower,
      scannerVersion: SCANNER_VERSION,
    });
    const expectedGeneration = priorLatest ? Number(priorLatest.generation) : 0;
    const priorRepoId = priorLatest ? Number(priorLatest.github_repo_id) : null;
    const initialIdFence =
      priorRepoId && Number.isSafeInteger(priorRepoId) && priorRepoId > 0
        ? await getRepoFenceState(db, { githubRepoId: priorRepoId })
        : { idFenceGen: 0 };

    // Steps 1 & 2: Resolve public status & HEAD commits (2 GitHub API calls).
    let resolved;
    try {
      resolved = await github.resolvePublicRepoAndCommits(owner, repo);
    } catch (err) {
      await handleGitHubFailure(err, { db, fullNameLower });
      throw err;
    }

    // Record observation timestamp right AFTER GitHub actually confirmed HEAD!
    const observedAtMs = now();
    const { meta } = resolved;

    // Capture repo-id fence generation right after githubRepoId is resolved, and abort
    // immediately if ANY invalidation occurred for this slug OR repo_id during Steps 1-2.
    const postResolveFence = await getRepoFenceState(db, {
      fullNameLower,
      githubRepoId: meta.githubRepoId,
    });
    const slugFenceGen = initialSlugFence.slugFenceGen;
    const idFenceGen =
      priorRepoId && meta.githubRepoId === priorRepoId
        ? initialIdFence.idFenceGen
        : postResolveFence.idFenceGen;
    const invalidatedDuringResolve =
      postResolveFence.slugFenceGen > slugFenceGen ||
      (priorRepoId && meta.githubRepoId === priorRepoId && postResolveFence.idFenceGen > idFenceGen) ||
      postResolveFence.maxInvalidatedAtMs >= requestStartedAtMs;
    if (invalidatedDuringResolve) {
      throw new HttpError(403, "repository access invalidated during scan", {
        code: "FENCED_INVALIDATION",
      });
    }

    // Helper for fenced cache-hit response with transfer metadata reconciliation.
    async function serveCacheHit(cachedRow) {
      if (now() > resolved.deadlineAtMs) {
        throw new HttpError(504, "GitHub API scan deadline exceeded", {
          code: "SCAN_DEADLINE",
        });
      }
      const reconciled = reconcileReportMetadata(cachedRow.report, meta);
      const hitNow = now();
      const touchRes = await touchCachedScan(db, {
        githubRepoId: meta.githubRepoId,
        headSha: meta.headSha,
        scannerVersion: SCANNER_VERSION,
        nowMs: hitNow,
        observedAtMs,
        fullName: reconciled.changed ? meta.fullName : null,
        fullNameLower,
        reconciledReport: reconciled.changed ? reconciled.persistedReport : null,
        slugFenceGen,
        idFenceGen,
      });
      if (touchRes.fenced || now() > resolved.deadlineAtMs) {
        if (touchRes.fenced) {
          throw new HttpError(403, "repository access invalidated during scan", {
            code: "FENCED_INVALIDATION",
          });
        }
        throw new HttpError(504, "GitHub API scan deadline exceeded", {
          code: "SCAN_DEADLINE",
        });
      }
      const latestRes = await upsertLatestRepo(db, {
        fullNameLower,
        scannerVersion: SCANNER_VERSION,
        githubRepoId: meta.githubRepoId,
        headSha: meta.headSha,
        grade: String(reconciled.report.agent_readiness_grade || cachedRow.grade),
        nowMs: observedAtMs,
        expectedGeneration,
        slugFenceGen,
        idFenceGen,
        deadlineAtMs: resolved.deadlineAtMs,
        nowFn: now,
      });
      if (latestRes.fenced) {
        throw new HttpError(403, "repository access invalidated during scan", {
          code: "FENCED_INVALIDATION",
        });
      }
      if (latestRes.deadlineExceeded) {
        throw new HttpError(504, "GitHub API scan deadline exceeded", {
          code: "SCAN_DEADLINE",
        });
      }
      return { report: reconciled.report, validatedAtMs: observedAtMs };
    }

    // Immutable cache check by (github_repo_id, head_sha, scanner_version).
    const cached = await getCachedScan(db, {
      githubRepoId: meta.githubRepoId,
      headSha: meta.headSha,
      scannerVersion: SCANNER_VERSION,
    });
    if (cached && cached.report) {
      return serveCacheHit(cached);
    }

    // Cross-isolate lease deduplication for (github_repo_id, head_sha, scanner_version).
    const leaseKey = `${meta.githubRepoId}:${meta.headSha}:${SCANNER_VERSION}`;
    const leaseToken = randomToken();
    let lease = await acquireLease(db, {
      repoKey: leaseKey,
      leaseToken,
      nowMs: now(),
      ttlMs: leaseTtlMs,
    });

    if (!lease.acquired) {
      for (let attempt = 0; attempt < leasePollAttempts; attempt += 1) {
        if (now() >= resolved.deadlineAtMs) {
          break;
        }
        await sleep(leasePollDelayMs);

        if (await isRepoFenced(db, { fullNameLower, githubRepoId: meta.githubRepoId, slugFenceGen, idFenceGen })) {
          throw new HttpError(403, "repository access invalidated during scan", {
            code: "FENCED_INVALIDATION",
          });
        }

        const populated = await getCachedScan(db, {
          githubRepoId: meta.githubRepoId,
          headSha: meta.headSha,
          scannerVersion: SCANNER_VERSION,
        });
        if (populated && populated.report) {
          return serveCacheHit(populated);
        }
        lease = await acquireLease(db, {
          repoKey: leaseKey,
          leaseToken,
          nowMs: now(),
          ttlMs: leaseTtlMs,
        });
        if (lease.acquired) {
          break;
        }
      }

      if (!lease.acquired) {
        throw new HttpError(503, "scan already in progress for this repository; retry shortly", {
          headers: { "Retry-After": "3" },
          code: "LEASE_CONTENTION",
        });
      }
    }

    try {
      // Double-check fence & cache right after acquiring lease.
      if (await isRepoFenced(db, { fullNameLower, githubRepoId: meta.githubRepoId, slugFenceGen, idFenceGen })) {
        throw new HttpError(403, "repository access invalidated during scan", {
          code: "FENCED_INVALIDATION",
        });
      }
      const rechecked = await getCachedScan(db, {
        githubRepoId: meta.githubRepoId,
        headSha: meta.headSha,
        scannerVersion: SCANNER_VERSION,
      });
      if (rechecked && rechecked.report) {
        return serveCacheHit(rechecked);
      }

      // Steps 3, 4, 5: Root tree, regular manifests, and up to 12 detail commits.
      let scanResult;
      try {
        scanResult = await github.performShallowScan({
          ...resolved,
          onRateLimit: async (rateErr) => {
            await safeSetCooldown(db, {
              cooldownUntilMs: rateErr.cooldownUntilMs,
              reason: rateErr.detail,
              nowMs: now(),
            });
          },
        });
      } catch (err) {
        await handleGitHubFailure(err, {
          db,
          fullNameLower,
          knownRepoId: meta.githubRepoId,
        });
        throw err;
      }

      const { scan, cacheable } = scanResult;
      const gradeInfo = computeHeuristicGrade(scan);
      const report = {
        schema: PUBLIC_GRADE_SCHEMA,
        github_repo_id: meta.githubRepoId,
        full_name: meta.fullName,
        head_sha: meta.headSha,
        scanner_version: SCANNER_VERSION,
        cached: false,
        agent_readiness_grade: gradeInfo.grade,
        heuristic_score: gradeInfo.score,
        heuristic_disclaimer: gradeInfo.heuristic_disclaimer,
        grade_breakdown: gradeInfo.breakdown,
        scan,
        instruction_audit: {
          available: false,
          note: "Instruction audit (wisemem_agent.prune) is not installed in the edge grader runtime; run `uvx --from wisemem wisemem-agent prune` locally.",
        },
        badge_url: `/api/badge/${owner}/${repo}.svg`,
      };

      const withinDeadline = now() <= resolved.deadlineAtMs;

      if (cacheable && withinDeadline) {
        // Atomic single-transaction fenced + unexpired-lease-checked publication:
        // cannot resurrect a purged private repo even across transfers!
        const pub = await publishScanResult(db, {
          githubRepoId: meta.githubRepoId,
          headSha: meta.headSha,
          scannerVersion: SCANNER_VERSION,
          fullName: meta.fullName,
          fullNameLower,
          grade: gradeInfo.grade,
          report,
          nowMs: now(),
          observedAtMs,
          requestStartedAtMs,
          slugFenceGen,
          idFenceGen,
          leaseKey,
          leaseToken,
        });
        if (pub.fenced || !pub.leaseValid) {
          throw new HttpError(403, "repository access invalidated during scan", {
            code: "FENCED_INVALIDATION",
          });
        }
      } else {
        // Non-cacheable degraded scan: STILL verify invalidation fence before returning JSON!
        const endFence = await getRepoFenceState(db, {
          fullNameLower,
          githubRepoId: meta.githubRepoId,
        });
        if (
          endFence.slugFenceGen > slugFenceGen ||
          endFence.idFenceGen > idFenceGen ||
          endFence.maxInvalidatedAtMs >= requestStartedAtMs
        ) {
          throw new HttpError(403, "repository access invalidated during scan", {
            code: "FENCED_INVALIDATION",
          });
        }
      }

      return { report, validatedAtMs: observedAtMs };
    } finally {
      await releaseLease(db, { repoKey: leaseKey, leaseToken }).catch(() => {});
    }
  }

  /**
   * Handle GET/HEAD /api/badge/{owner}/{repo}.svg.
   *
   * - Within BADGE_CACHE_TTL_SECONDS: returns cached grade with 0 D1 writes and 0 GitHub calls,
   *   capping Cache-Control max-age strictly to remaining TTL seconds (no-store if < 1s left).
   * - On confirmed 403/404/401/private/redirect/invalidation: returns "unscanned" with no-store.
   * - On explicitly transient failure/cooldown: re-verifies repo_latest & repo_fences in D1,
   *   then serves bounded stale aggregate grade capped to remaining 24h stale bound (or
   *   "unscanned" with Cache-Control: no-store if invalidated or < 1s remains).
   */
  async function handleBadge({ owner, repo, request, db, config, github }) {
    const fullNameLower = `${owner}/${repo}`.toLowerCase();
    const nowMs = now();

    const latest = await getLatestRepo(db, {
      fullNameLower,
      scannerVersion: SCANNER_VERSION,
    });

    // Fresh cached badge hit: ZERO D1 writes and ZERO GitHub API calls!
    // Re-read now() AFTER D1 lookup so max-age never exceeds remaining TTL.
    const freshTtlMs = config.badgeCacheTtlSeconds * 1000;
    if (latest && freshTtlMs > 0) {
      const checkAfterRead = now();
      const ageMs = checkAfterRead - Number(latest.validated_at_ms);
      if (ageMs >= 0 && ageMs < freshTtlMs) {
        const remainingSeconds = Math.floor((freshTtlMs - ageMs) / 1000);
        const cc = remainingSeconds >= 1 ? `public, max-age=${remainingSeconds}` : "no-store";
        return svgBadgeResponse(String(latest.grade), cc);
      }
    }

    /**
     * Re-verify repo_latest and repo_fences before serving a bounded stale badge so a
     * concurrent 404/private invalidation is NEVER overridden by an earlier snapshot.
     */
    async function verifiedStaleFallback(allowCacheHeader = true) {
      if (!latest) {
        return svgBadgeResponse("unscanned", "no-store");
      }
      try {
        const currentLatest = db
          ? await getLatestRepo(db, { fullNameLower, scannerVersion: SCANNER_VERSION })
          : latest;
        if (!currentLatest) {
          return svgBadgeResponse("unscanned", "no-store");
        }
        const validatedAtMs = Number(currentLatest.validated_at_ms);
        if (db) {
          const fence = await getRepoFenceState(db, {
            fullNameLower,
            githubRepoId: Number(currentLatest.github_repo_id) || null,
          });
          if (fence.maxInvalidatedAtMs > 0 && fence.maxInvalidatedAtMs >= validatedAtMs) {
            return svgBadgeResponse("unscanned", "no-store");
          }
        }
        const checkNow = now();
        const ageMs = checkNow - validatedAtMs;
        const remainingStaleMs = MAX_STALE_BADGE_AGE_MS - ageMs;
        const remainingStaleSeconds = Math.floor(remainingStaleMs / 1000);
        if (ageMs < 0 || remainingStaleSeconds < 1) {
          return svgBadgeResponse("unscanned", "no-store");
        }
        if (!allowCacheHeader) {
          return svgBadgeResponse(String(currentLatest.grade), "no-store");
        }
        const staleMaxAge = Math.min(60, config.badgeCacheTtlSeconds, remainingStaleSeconds);
        const cc = staleMaxAge >= 1 ? `public, max-age=${staleMaxAge}` : "no-store";
        return svgBadgeResponse(String(currentLatest.grade), cc);
      } catch {
        return svgBadgeResponse("unscanned", "no-store");
      }
    }

    // Fast path if upstream GitHub API is already in cooldown (0 rate-limit writes needed).
    const cooldown = await getUpstreamCooldown(db, { nowMs });
    if (cooldown.active) {
      return verifiedStaleFallback(true);
    }

    // Rate-limit live upstream badge refreshes.
    const clientHash = await hashClientIp(extractClientIp(request), config.rateLimitSalt);
    const rl = await checkRateLimit(db, {
      clientHash,
      limitPerMinute: config.rateLimitPerMinute,
      nowMs,
    });
    if (!rl.allowed) {
      return verifiedStaleFallback(false);
    }

    try {
      const { report, validatedAtMs } = await executeScan({ owner, repo, db, github });
      const grade = String(report.agent_readiness_grade || "unscanned");
      const remainingMs = freshTtlMs - Math.max(0, now() - validatedAtMs);
      const remainingSeconds = Math.floor(remainingMs / 1000);
      const cc =
        grade !== "unscanned" && freshTtlMs > 0 && remainingSeconds >= 1
          ? `public, max-age=${Math.min(config.badgeCacheTtlSeconds, remainingSeconds)}`
          : "no-store";
      return svgBadgeResponse(grade, cc);
    } catch (err) {
      // ONLY explicitly transient upstream failures, cooldowns, or lease contention are
      // eligible for bounded stale fallback. Confirmed denials (401/403/404), redirects,
      // fenced invalidations, and unknown errors ALWAYS return unscanned + no-store!
      const eligibleForStale =
        (err instanceof GitHubError && err.isTransient === true) ||
        (err instanceof HttpError &&
          (err.code === "UPSTREAM_COOLDOWN" || err.code === "LEASE_CONTENTION"));
      if (eligibleForStale) {
        return verifiedStaleFallback(true);
      }
      return svgBadgeResponse("unscanned", "no-store");
    }
  }

  /**
   * Worker fetch entrypoint.
   *
   * @param {Request} request
   * @param {Record<string, any>} [env]
   * @param {any} [ctx]
   * @returns {Promise<Response>}
   */
  async function fetch(request, env = {}, ctx = undefined) {
    void ctx;
    const config = readConfig(env);
    const rawOrigin = (request.headers.get("origin") || "").trim();
    const normOrigin = rawOrigin.replace(/\/+$/, "").toLowerCase();

    try {
      const url = new URL(request.url);
      const { pathname } = url;
      const method = request.method.toUpperCase();

      // Strict CORS preflight for OPTIONS *
      if (method === "OPTIONS") {
        if (!rawOrigin || !config.allowedOrigins.has(normOrigin)) {
          return finalizeResponse(
            jsonResponse(403, { detail: "Origin not allowed for Repo Grader CORS" }),
            rawOrigin,
            config.allowedOrigins,
          );
        }
        const preflight = new Response(null, {
          status: 204,
          headers: {
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
            "Access-Control-Max-Age": "600",
            "Cache-Control": "no-store",
          },
        });
        return finalizeResponse(preflight, rawOrigin, config.allowedOrigins);
      }

      // GET/HEAD /healthz
      if (pathname === "/healthz") {
        if (method !== "GET" && method !== "HEAD") {
          return finalizeResponse(
            jsonResponse(405, { detail: "method not allowed" }, { Allow: "GET, HEAD, OPTIONS" }),
            rawOrigin,
            config.allowedOrigins,
          );
        }
        const resp =
          method === "HEAD"
            ? new Response(null, {
                status: 200,
                headers: { "Content-Type": "application/json; charset=utf-8" },
              })
            : jsonResponse(200, {
                status: "ok",
                service: SERVICE_NAME,
                scanner_version: SCANNER_VERSION,
                version: SERVICE_VERSION,
              });
        return finalizeResponse(resp, rawOrigin, config.allowedOrigins);
      }

      // Reserved Cloud Pro/Team endpoints -> explicit 501
      if (isReservedCloudPath(pathname)) {
        return finalizeResponse(
          jsonResponse(501, { detail: RESERVED_CLOUD_DETAIL }),
          rawOrigin,
          config.allowedOrigins,
        );
      }

      const db = env?.DB || null;
      const github = createGitHubClient({
        token: config.githubToken,
        fetchImpl: deps.fetchImpl,
        now,
        scanDeadlineMs: deps.scanDeadlineMs,
        requestTimeoutMs: deps.requestTimeoutMs,
        maxTotalBytes: deps.maxTotalBytes,
      });

      // POST /api/scan
      if (pathname === "/api/scan") {
        if (method !== "POST") {
          return finalizeResponse(
            jsonResponse(405, { detail: "method not allowed" }, { Allow: "POST, OPTIONS" }),
            rawOrigin,
            config.allowedOrigins,
          );
        }

        const rawBody = await readBoundedUtf8(request, MAX_SCAN_REQUEST_BYTES);
        const body = strictJsonParse(rawBody);
        if (!body || typeof body !== "object" || Array.isArray(body)) {
          throw new HttpError(400, "request body must be a JSON object");
        }

        let target;
        if (Object.hasOwn(body, "owner") && Object.hasOwn(body, "repo")) {
          target = validateOwnerRepo(body.owner, body.repo);
        } else if (Object.hasOwn(body, "repo") && typeof body.repo === "string") {
          target = parseRepoSlug(body.repo);
        } else {
          throw new HttpError(
            400,
            "provide {'repo': 'owner/repo'} or {'owner': '...', 'repo': '...'}",
          );
        }

        const clientHash = await hashClientIp(extractClientIp(request), config.rateLimitSalt);
        const rl = await checkRateLimit(db, {
          clientHash,
          limitPerMinute: config.rateLimitPerMinute,
          nowMs: now(),
        });
        if (!rl.allowed) {
          throw new HttpError(429, "rate limit exceeded; retry in 60 seconds", {
            headers: { "Retry-After": String(rl.retryAfterSeconds) },
          });
        }

        const { report } = await executeScan({
          owner: target.owner,
          repo: target.repo,
          db,
          github,
        });
        return finalizeResponse(jsonResponse(200, report), rawOrigin, config.allowedOrigins);
      }

      // GET /api/scan/{owner}/{repo}
      if (pathname.startsWith("/api/scan/")) {
        if (method !== "GET") {
          return finalizeResponse(
            jsonResponse(405, { detail: "method not allowed" }, { Allow: "GET, OPTIONS" }),
            rawOrigin,
            config.allowedOrigins,
          );
        }
        const matched = matchScanPath(pathname);
        if (!matched) {
          return finalizeResponse(
            jsonResponse(404, { detail: "not found" }),
            rawOrigin,
            config.allowedOrigins,
          );
        }

        const clientHash = await hashClientIp(extractClientIp(request), config.rateLimitSalt);
        const rl = await checkRateLimit(db, {
          clientHash,
          limitPerMinute: config.rateLimitPerMinute,
          nowMs: now(),
        });
        if (!rl.allowed) {
          throw new HttpError(429, "rate limit exceeded; retry in 60 seconds", {
            headers: { "Retry-After": String(rl.retryAfterSeconds) },
          });
        }

        const { report } = await executeScan({
          owner: matched.owner,
          repo: matched.repo,
          db,
          github,
        });
        return finalizeResponse(jsonResponse(200, report), rawOrigin, config.allowedOrigins);
      }

      // GET/HEAD /api/badge/{owner}/{repo}.svg
      if (pathname.startsWith("/api/badge/")) {
        if (method !== "GET" && method !== "HEAD") {
          return finalizeResponse(
            jsonResponse(405, { detail: "method not allowed" }, { Allow: "GET, HEAD, OPTIONS" }),
            rawOrigin,
            config.allowedOrigins,
          );
        }
        const matched = matchBadgePath(pathname);
        if (!matched) {
          return finalizeResponse(
            jsonResponse(404, { detail: "not found" }),
            rawOrigin,
            config.allowedOrigins,
          );
        }
        const svgResp = await handleBadge({
          owner: matched.owner,
          repo: matched.repo,
          request,
          db,
          config,
          github,
        });
        const finalSvg =
          method === "HEAD"
            ? new Response(null, { status: svgResp.status, headers: svgResp.headers })
            : svgResp;
        return finalizeResponse(finalSvg, rawOrigin, config.allowedOrigins, { isSvg: true });
      }

      return finalizeResponse(
        jsonResponse(404, { detail: "not found" }),
        rawOrigin,
        config.allowedOrigins,
      );
    } catch (err) {
      if (err instanceof HttpError) {
        return finalizeResponse(
          jsonResponse(err.status, { detail: err.detail }, err.headers),
          rawOrigin,
          config.allowedOrigins,
        );
      }
      return finalizeResponse(
        jsonResponse(500, { detail: "internal server error" }),
        rawOrigin,
        config.allowedOrigins,
      );
    }
  }

  return { fetch };
}

export default createHandler();
