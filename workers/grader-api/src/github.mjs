/**
 * Hardened GitHub REST API shallow scanner for Cloudflare Workers.
 *
 * Security & budget guarantees:
 * - Hardcoded API_ORIGIN = "https://api.github.com" (SSRF-proof)
 * - Every fetch() uses redirect: "manual" AND immediately cancels & refuses any 3xx / opaqueredirect
 * - Confirmed 301/302/307/308 on repo metadata marks isMovedSlug=true (never eligible for stale fallback)
 * - Affirmative public visibility check: requires BOTH private === false AND visibility === "public"
 * - Per-request timeout + overall scan deadline (15s) enforced across BOTH headers AND body streaming
 * - Shared scanAbortController cancels in-flight siblings & halts queue on fatal denial/rate-limit/budget/deadline
 * - Cumulative upstream byte cap (2 MiB) separated from deterministic per-manifest cap (256 KiB)
 * - Strict validation of commit detail.files entries (malformed entries set partial=true, cacheable=false)
 * - Max 3 concurrent detail fetches (<= 12 detail commits, <= 18 total subrequests)
 */

import {
  EMPTY_REPO_HEAD_SHA,
  FIX_RE,
  MAX_MANIFEST_BYTES,
  MODEL_PROMPT_SUBJECT_RE,
  REVERT_RE,
  ROOT_MANIFEST_NAMES,
  buildScanReport,
  classifyRootTreeEntries,
  detectRunnersFromTree,
} from "./scoring.mjs";
import { HttpError, SHA_RE, isValidBranchName, validateOwnerRepo } from "./validation.mjs";

export const API_ORIGIN = "https://api.github.com";
export const MAX_TOTAL_BYTES = 2 * 1024 * 1024;
export const MAX_ERROR_BODY_BYTES = 8 * 1024;
export const MAX_DETAIL_COMMITS = 12;
export const MAX_DETAIL_CONCURRENCY = 3;
export const DEFAULT_SCAN_DEADLINE_MS = 15_000;
export const DEFAULT_REQUEST_TIMEOUT_MS = 8_000;
export const DEFAULT_COOLDOWN_MS = 60_000;
export const MIN_COOLDOWN_MS = 5_000;
export const MAX_COOLDOWN_MS = 15 * 60_000;
export const GITHUB_COMMIT_FILES_CAP = 300;

export class GitHubError extends HttpError {
  /**
   * @param {number} status
   * @param {string} detail
   * @param {{
   *   isRateLimited?: boolean,
   *   isPrivateOrMissing?: boolean,
   *   isTransient?: boolean,
   *   isRedirect?: boolean,
   *   isMovedSlug?: boolean,
   *   isAuthFailure?: boolean,
   *   isBudgetExhausted?: boolean,
   *   isTimeout?: boolean,
   *   cooldownUntilMs?: number,
   *   retryAfterSeconds?: number,
   *   githubRepoId?: number | null,
   *   headers?: Record<string, string>,
   * }} [options]
   */
  constructor(status, detail, options = {}) {
    const headers = { ...(options.headers || {}) };
    if (options.retryAfterSeconds && !headers["Retry-After"]) {
      headers["Retry-After"] = String(options.retryAfterSeconds);
    }
    super(status, detail, { headers });
    this.name = "GitHubError";
    this.isRateLimited = Boolean(options.isRateLimited);
    this.isPrivateOrMissing = Boolean(options.isPrivateOrMissing);
    this.isTransient = Boolean(options.isTransient);
    this.isRedirect = Boolean(options.isRedirect);
    this.isMovedSlug = Boolean(options.isMovedSlug);
    this.isAuthFailure = Boolean(options.isAuthFailure);
    this.isBudgetExhausted = Boolean(options.isBudgetExhausted);
    this.isTimeout = Boolean(options.isTimeout);
    this.cooldownUntilMs = options.cooldownUntilMs || 0;
    this.retryAfterSeconds = options.retryAfterSeconds || 0;
    this.githubRepoId =
      typeof options.githubRepoId === "number" && Number.isSafeInteger(options.githubRepoId)
        ? options.githubRepoId
        : null;
  }
}

/**
 * Determine whether a GitHub HTTP error response is confirmed rate-limiting.
 *
 * @param {number} status
 * @param {Headers} headers
 * @param {string} [bodyText]
 * @returns {boolean}
 */
export function detectGitHubRateLimit(status, headers, bodyText = "") {
  if (status === 429) {
    return true;
  }
  if (status === 403) {
    const remaining = (headers.get("x-ratelimit-remaining") || "").trim();
    const retryAfter = (headers.get("retry-after") || "").trim();
    if (remaining === "0" || retryAfter !== "") {
      return true;
    }
    const lower = String(bodyText || "").toLowerCase();
    if (
      lower.includes("rate limit") ||
      lower.includes("secondary rate limit") ||
      lower.includes("abuse detection")
    ) {
      return true;
    }
  }
  return false;
}

/**
 * Compute cooldown deadline from GitHub Retry-After / X-RateLimit-Reset headers.
 *
 * @param {Headers} headers
 * @param {number} nowMs
 * @returns {{ cooldownUntilMs: number, retryAfterSeconds: number }}
 */
export function parseRateLimitCooldown(headers, nowMs) {
  let deltaMs = DEFAULT_COOLDOWN_MS;
  const retryAfterRaw = (headers.get("retry-after") || "").trim();
  if (retryAfterRaw) {
    if (/^\d+$/.test(retryAfterRaw)) {
      deltaMs = Number(retryAfterRaw) * 1000;
    } else {
      const parsedDate = Date.parse(retryAfterRaw);
      if (Number.isFinite(parsedDate)) {
        deltaMs = parsedDate - nowMs;
      }
    }
  } else {
    const resetRaw = (headers.get("x-ratelimit-reset") || "").trim();
    if (/^\d+$/.test(resetRaw)) {
      const resetMs = Number(resetRaw) * 1000;
      deltaMs = resetMs - nowMs;
    }
  }

  const clampedMs = Math.max(MIN_COOLDOWN_MS, Math.min(MAX_COOLDOWN_MS, deltaMs));
  return {
    cooldownUntilMs: nowMs + clampedMs,
    retryAfterSeconds: Math.max(1, Math.ceil(clampedMs / 1000)),
  };
}

/**
 * Safely cancel a Response body stream so sockets are returned to the runtime pool.
 *
 * @param {Response} resp
 */
async function cancelResponseBody(resp) {
  try {
    if (resp && resp.body && !resp.bodyUsed) {
      await resp.body.cancel();
    }
  } catch {
    // Ignore stream cancellation errors.
  }
}

/**
 * Track cumulative bytes across all upstream GitHub responses in one scan.
 */
class ByteBudget {
  constructor(maxTotalBytes = MAX_TOTAL_BYTES) {
    this.maxTotalBytes = maxTotalBytes;
    this.reserved = 0;
    this.exhausted = false;
  }

  remaining() {
    return Math.max(0, this.maxTotalBytes - this.reserved);
  }

  /**
   * Synchronously reserve an exclusive byte slot BEFORE starting an awaited stream read
   * so concurrent readers can NEVER collectively read past `maxTotalBytes`.
   * Call `releaseUnused(actualBytesRead)` in `finally` to refund unused capacity.
   */
  reserveSlot(wantedBytes) {
    const rem = this.remaining();
    const granted = Math.min(Math.max(0, wantedBytes), rem);
    this.reserved += granted;
    const limitedByBudget = granted < wantedBytes;
    if (granted === 0 && wantedBytes > 0) {
      this.exhausted = true;
    }
    let released = false;
    return {
      granted,
      limitedByBudget,
      releaseUnused: (usedBytes) => {
        if (released) return;
        released = true;
        const clampedUsed = Math.max(0, Math.min(granted, usedBytes));
        const unused = granted - clampedUsed;
        this.reserved = Math.max(0, this.reserved - unused);
      },
    };
  }
}

/**
 * Race a single reader.read() (default or BYOB) call against an AbortSignal so slow bodies
 * cannot bypass per-request timeout, overall scan deadline, or sibling cancellation.
 *
 * @param {ReadableStreamDefaultReader<Uint8Array> | ReadableStreamBYOBReader} reader
 * @param {AbortSignal} signal
 * @param {Uint8Array | null} [byobView]
 */
function readChunkWithAbort(reader, signal, byobView = null) {
  if (signal.aborted) {
    const abortErr = new Error("Aborted");
    abortErr.name = "AbortError";
    return Promise.reject(abortErr);
  }

  let onAbort;
  const abortPromise = new Promise((_, reject) => {
    onAbort = () => {
      const abortErr = new Error("Aborted");
      abortErr.name = "AbortError";
      reject(abortErr);
    };
    signal.addEventListener("abort", onAbort, { once: true });
  });

  const readPromise = byobView
    ? /** @type {ReadableStreamBYOBReader} */ (reader).read(byobView)
    : /** @type {ReadableStreamDefaultReader<Uint8Array>} */ (reader).read();

  return Promise.race([readPromise, abortPromise]).finally(() => {
    if (onAbort) {
      signal.removeEventListener("abort", onAbort);
    }
  });
}

/**
 * Stream response bytes respecting:
 * - per-response byte cap (`maxItemBytes`)
 * - scan-wide cumulative byte cap (`budget`)
 * - active AbortSignal & overall scan deadline (`deadlineAtMs`)
 *
 * Explicitly separates deterministic per-item truncation (`perItemTruncated`) from
 * non-deterministic cumulative budget exhaustion (`budgetExhausted`).
 *
 * @param {Response} resp
 * @param {ByteBudget} budget
 * @param {{
 *   maxItemBytes: number,
 *   truncateAtCap?: boolean,
 *   signal: AbortSignal,
 *   deadlineAtMs: number,
 *   now: () => number,
 *   isTimedOut: () => boolean,
 * }} options
 * @returns {Promise<{ bytes: Uint8Array, perItemTruncated: boolean, budgetExhausted: boolean }>}
 */
async function readResponseBytesBounded(
  resp,
  budget,
  { maxItemBytes, truncateAtCap = false, signal, deadlineAtMs, now, isTimedOut },
) {
  if (signal.aborted || now() > deadlineAtMs) {
    await cancelResponseBody(resp);
    if (isTimedOut() || now() > deadlineAtMs) {
      throw new GitHubError(504, "upstream GitHub request timed out", {
        isTransient: true,
        isTimeout: true,
      });
    }
    throw new GitHubError(502, "upstream GitHub request aborted", { isTransient: true });
  }

  // Reserve an exclusive byte slot synchronously BEFORE any await so concurrent readers
  // can NEVER receive more than `budget.maxTotalBytes` bytes across the entire scan!
  const slot = budget.reserveSlot(maxItemBytes);
  let itemTotal = 0;
  /** @type {Array<{ releaseUnused: (n: number) => void }>} */
  const probeSlots = [];
  let probeBytesUsed = 0;
  try {
    if (slot.granted === 0 && maxItemBytes > 0) {
      budget.exhausted = true;
      await cancelResponseBody(resp);
      if (truncateAtCap) {
        return { bytes: new Uint8Array(0), perItemTruncated: false, budgetExhausted: true };
      }
      throw new GitHubError(502, "upstream GitHub response exceeded cumulative byte budget", {
        isTransient: true,
        isBudgetExhausted: true,
      });
    }

    const clRaw = resp.headers.get("content-length");
    if (!truncateAtCap && clRaw !== null && /^\s*\d+\s*$/.test(clRaw)) {
      const declared = Number(clRaw.trim());
      if (declared > slot.granted) {
        await cancelResponseBody(resp);
        if (slot.limitedByBudget) {
          budget.exhausted = true;
          throw new GitHubError(502, "upstream GitHub response exceeded cumulative byte budget", {
            isTransient: true,
            isBudgetExhausted: true,
          });
        }
        throw new GitHubError(502, "upstream GitHub response exceeded byte limit", {
          isTransient: true,
        });
      }
    }

    if (!resp.body) {
      return { bytes: new Uint8Array(0), perItemTruncated: false, budgetExhausted: false };
    }

    let reader;
    let useByob = false;
    try {
      reader = resp.body.getReader({ mode: "byob" });
      useByob = true;
    } catch {
      reader = resp.body.getReader();
    }
    /** @type {Uint8Array[]} */
    const chunks = [];
    let perItemTruncated = false;
    let budgetExhausted = false;

    try {
      while (true) {
        if (signal.aborted || now() > deadlineAtMs) {
          await reader.cancel().catch(() => {});
          if (isTimedOut() || now() > deadlineAtMs) {
            throw new GitHubError(504, "upstream GitHub request timed out", {
              isTransient: true,
              isTimeout: true,
            });
          }
          throw new GitHubError(502, "upstream GitHub request aborted", { isTransient: true });
        }

        const remainingInSlot = slot.granted - itemTotal;
        let currentProbeSlot = null;
        if (remainingInSlot <= 0) {
          if (slot.limitedByBudget) {
            await reader.cancel().catch(() => {});
            budget.exhausted = true;
            if (truncateAtCap) {
              budgetExhausted = true;
              break;
            }
            throw new GitHubError(502, "upstream GitHub response exceeded cumulative byte budget", {
              isTransient: true,
              isBudgetExhausted: true,
            });
          }
          // Reserve the single EOF-probe byte explicitly so concurrent readers can NEVER
          // pull even 1 unreserved byte past maxTotalBytes!
          currentProbeSlot = budget.reserveSlot(1);
          if (currentProbeSlot.granted === 0) {
            await reader.cancel().catch(() => {});
            budget.exhausted = true;
            if (truncateAtCap) {
              budgetExhausted = true;
              break;
            }
            throw new GitHubError(502, "upstream GitHub response exceeded cumulative byte budget", {
              isTransient: true,
              isBudgetExhausted: true,
            });
          }
          probeSlots.push(currentProbeSlot);
        }
        // For BYOB readers, allocate a view bounded strictly by remainingInSlot (or 1 reserved probe byte).
        let byobView = null;
        if (useByob) {
          const readCap = remainingInSlot > 0 ? Math.min(65536, remainingInSlot) : 1;
          byobView = new Uint8Array(readCap);
        }

        let readRes;
        try {
          readRes = await readChunkWithAbort(reader, signal, byobView);
        } catch (err) {
          await reader.cancel().catch(() => {});
          if (isTimedOut() || now() > deadlineAtMs) {
            throw new GitHubError(504, "upstream GitHub request timed out", {
              isTransient: true,
              isTimeout: true,
            });
          }
          if (err?.name === "AbortError") {
            throw new GitHubError(502, "upstream GitHub request aborted", { isTransient: true });
          }
          throw new GitHubError(
            502,
            `upstream GitHub response stream failed: ${err?.message || err}`,
            { isTransient: true },
          );
        }

        const { done, value } = readRes;
        if (done) {
          if (currentProbeSlot) {
            currentProbeSlot.releaseUnused(0);
          }
          break;
        }
        if (!value || value.byteLength === 0) {
          if (currentProbeSlot) {
            currentProbeSlot.releaseUnused(0);
          }
          continue;
        }

        if (currentProbeSlot) {
          probeBytesUsed += Math.min(1, value.byteLength);
          currentProbeSlot.releaseUnused(Math.min(1, value.byteLength));
        }

        if (now() > deadlineAtMs || signal.aborted) {
          await reader.cancel().catch(() => {});
          if (isTimedOut() || now() > deadlineAtMs) {
            throw new GitHubError(504, "upstream GitHub request timed out", {
              isTransient: true,
              isTimeout: true,
            });
          }
          throw new GitHubError(502, "upstream GitHub request aborted", { isTransient: true });
        }

        if (value.byteLength > remainingInSlot) {
          if (remainingInSlot > 0) {
            const slice = value.slice(0, remainingInSlot);
            chunks.push(slice);
            itemTotal += slice.byteLength;
          }
          await reader.cancel().catch(() => {});
          if (truncateAtCap) {
            if (slot.limitedByBudget) {
              budget.exhausted = true;
              budgetExhausted = true;
            } else {
              perItemTruncated = true;
            }
            break;
          }
          if (slot.limitedByBudget) {
            budget.exhausted = true;
            throw new GitHubError(502, "upstream GitHub response exceeded cumulative byte budget", {
              isTransient: true,
              isBudgetExhausted: true,
            });
          }
          throw new GitHubError(502, "upstream GitHub response exceeded byte limit", {
            isTransient: true,
          });
        }

        chunks.push(useByob ? value.slice() : value);
        itemTotal += value.byteLength;
      }
    } finally {
      try {
        reader.releaseLock();
      } catch {
        // Ignore if stream already released.
      }
    }

    const combined = new Uint8Array(itemTotal);
    let offset = 0;
    for (const chunk of chunks) {
      combined.set(chunk, offset);
      offset += chunk.byteLength;
    }
    return { bytes: combined, perItemTruncated, budgetExhausted };
  } finally {
    slot.releaseUnused(itemTotal);
    for (const ps of probeSlots) {
      ps.releaseUnused(0);
    }
    void probeBytesUsed;
  }
}

/**
 * Run async tasks over an array with a strict concurrency cap and cooperative early stop.
 *
 * @template T, R
 * @param {T[]} items
 * @param {number} concurrency
 * @param {(item: T, index: number) => Promise<R>} worker
 * @param {() => boolean} [shouldStop]
 * @returns {Promise<{ results: R[], skippedCount: number }>}
 */
async function mapWithConcurrency(items, concurrency, worker, shouldStop) {
  const results = new Array(items.length);
  let nextIdx = 0;
  let startedCount = 0;
  const workerCount = Math.min(Math.max(1, concurrency), items.length);

  async function runWorker() {
    while (true) {
      if (shouldStop && shouldStop()) {
        return;
      }
      const current = nextIdx;
      nextIdx += 1;
      if (current >= items.length) {
        return;
      }
      startedCount += 1;
      results[current] = await worker(items[current], current);
    }
  }

  const workers = [];
  for (let i = 0; i < workerCount; i += 1) {
    workers.push(runWorker());
  }
  await Promise.all(workers);
  return { results, skippedCount: Math.max(0, items.length - startedCount) };
}

/**
 * Create a hardened GitHub REST API client bound to https://api.github.com.
 *
 * @param {{
 *   token?: string,
 *   fetchImpl?: typeof fetch,
 *   now?: () => number,
 *   scanDeadlineMs?: number,
 *   requestTimeoutMs?: number,
 *   maxTotalBytes?: number,
 * }} [options]
 */
export function createGitHubClient(options = {}) {
  const token = typeof options.token === "string" ? options.token.trim() : "";
  const fetchImpl = options.fetchImpl || globalThis.fetch.bind(globalThis);
  const now = options.now || (() => Date.now());
  const scanDeadlineMs = options.scanDeadlineMs ?? DEFAULT_SCAN_DEADLINE_MS;
  const requestTimeoutMs = options.requestTimeoutMs ?? DEFAULT_REQUEST_TIMEOUT_MS;
  const maxTotalBytes = options.maxTotalBytes ?? MAX_TOTAL_BYTES;

  function buildHeaders(accept = "application/vnd.github+json") {
    /** @type {Record<string, string>} */
    const headers = {
      Accept: accept,
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "wisemem-grader-api/1.1",
    };
    if (token) {
      headers.Authorization = `Bearer ${token}`;
    }
    return headers;
  }

  /**
   * Execute a single GitHub API fetch and consume its response while keeping the
   * per-request timeout, overall deadline, and optional scanAbortSignal active
   * through the ENTIRE body-streaming lifecycle.
   *
   * @template T
   * @param {string} pathAndQuery
   * @param {{
   *   deadlineAtMs: number,
   *   accept?: string,
   *   isRepoMetadata?: boolean,
   *   scanAbortSignal?: AbortSignal,
   * }} ctx
   * @param {(resp: Response, helpers: { signal: AbortSignal, isTimedOut: () => boolean }) => Promise<T>} consumer
   * @returns {Promise<T>}
   */
  async function withDeadlineRequest(
    pathAndQuery,
    { deadlineAtMs, accept, isRepoMetadata = false, scanAbortSignal },
    consumer,
  ) {
    if (!pathAndQuery.startsWith("/")) {
      throw new GitHubError(502, "internal error: invalid GitHub API path", { isTransient: true });
    }
    const targetUrl = new URL(pathAndQuery, API_ORIGIN);
    if (targetUrl.origin !== API_ORIGIN) {
      throw new GitHubError(502, "refused non-GitHub upstream URL", { isTransient: true });
    }

    if (scanAbortSignal?.aborted) {
      throw new GitHubError(502, "upstream GitHub request aborted", { isTransient: true });
    }

    const remainingMs = deadlineAtMs - now();
    if (remainingMs <= 0) {
      throw new GitHubError(504, "GitHub API scan deadline exceeded", {
        isTransient: true,
        isTimeout: true,
      });
    }
    const effectiveTimeoutMs = Math.min(requestTimeoutMs, remainingMs);

    const controller = new AbortController();
    let timedOut = false;
    const onParentAbort = () => controller.abort();
    if (scanAbortSignal) {
      scanAbortSignal.addEventListener("abort", onParentAbort, { once: true });
    }
    const timer = setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, effectiveTimeoutMs);

    let resp;
    try {
      try {
        resp = await fetchImpl(targetUrl.toString(), {
          method: "GET",
          headers: buildHeaders(accept),
          redirect: "manual",
          signal: controller.signal,
        });
      } catch (err) {
        if (timedOut || now() > deadlineAtMs) {
          throw new GitHubError(504, "upstream GitHub request timed out", {
            isTransient: true,
            isTimeout: true,
          });
        }
        if (err?.name === "AbortError") {
          throw new GitHubError(502, "upstream GitHub request aborted", { isTransient: true });
        }
        const msg = String(err?.message || err || "network error");
        if (msg.toLowerCase().includes("redirect")) {
          throw new GitHubError(502, "upstream GitHub redirect refused", {
            isTransient: false,
            isRedirect: true,
            isMovedSlug: isRepoMetadata,
          });
        }
        throw new GitHubError(502, `upstream GitHub request failed: ${msg}`, {
          isTransient: true,
        });
      }

      if (resp.type === "opaqueredirect" || (resp.status >= 300 && resp.status < 400)) {
        const status = resp.status;
        await cancelResponseBody(resp);
        const moved =
          isRepoMetadata &&
          (resp.type === "opaqueredirect" ||
            status === 301 ||
            status === 302 ||
            status === 307 ||
            status === 308);
        throw new GitHubError(
          502,
          moved
            ? `upstream GitHub redirect (HTTP ${status}) refused; repository may have moved`
            : "upstream GitHub redirect refused",
          {
            isTransient: false,
            isRedirect: true,
            isMovedSlug: moved,
          },
        );
      }

      return await consumer(resp, {
        signal: controller.signal,
        isTimedOut: () => timedOut,
      });
    } finally {
      clearTimeout(timer);
      if (scanAbortSignal) {
        scanAbortSignal.removeEventListener("abort", onParentAbort);
      }
    }
  }

  /**
   * Inspect a non-200 GitHub response, cancelling/bounding its body and classifying
   * rate-limiting vs private/missing vs auth-failure vs transient errors.
   *
   * @param {Response} resp
   * @param {ByteBudget} budget
   * @param {string} contextLabel
   * @param {{ signal: AbortSignal, deadlineAtMs: number, isTimedOut: () => boolean }} helpers
   * @returns {Promise<never>}
   */
  async function handleErrorResponse(resp, budget, contextLabel, helpers) {
    // Immediately signal sibling cancellation on confirmed header-level 429/rate-limit
    // BEFORE reading any delayed error body so queued requests cannot start during body read!
    if (detectGitHubRateLimit(resp.status, resp.headers, "")) {
      const { cooldownUntilMs, retryAfterSeconds } = parseRateLimitCooldown(resp.headers, now());
      const earlyErr = new GitHubError(503, "GitHub API rate limit exceeded; retry shortly", {
        isRateLimited: true,
        isTransient: true,
        cooldownUntilMs,
        retryAfterSeconds,
      });
      if (helpers.onImmediateFatal) {
        helpers.onImmediateFatal(earlyErr);
      }
      await cancelResponseBody(resp);
      throw earlyErr;
    }

    let snippet = "";
    if (resp.status === 403 || resp.status === 429) {
      try {
        const { bytes } = await readResponseBytesBounded(resp, budget, {
          maxItemBytes: MAX_ERROR_BODY_BYTES,
          truncateAtCap: true,
          signal: helpers.signal,
          deadlineAtMs: helpers.deadlineAtMs,
          now,
          isTimedOut: helpers.isTimedOut,
        });
        snippet = new TextDecoder("utf-8", { fatal: false }).decode(bytes);
      } catch {
        await cancelResponseBody(resp);
      }
    } else {
      await cancelResponseBody(resp);
    }

    if (detectGitHubRateLimit(resp.status, resp.headers, snippet)) {
      const { cooldownUntilMs, retryAfterSeconds } = parseRateLimitCooldown(resp.headers, now());
      const rlErr = new GitHubError(503, "GitHub API rate limit exceeded; retry shortly", {
        isRateLimited: true,
        isTransient: true,
        cooldownUntilMs,
        retryAfterSeconds,
      });
      if (helpers.onImmediateFatal) {
        helpers.onImmediateFatal(rlErr);
      }
      throw rlErr;
    }

    if (resp.status === 401) {
      const err401 = new GitHubError(502, "GitHub API authentication failed (HTTP 401)", {
        isTransient: false,
        isAuthFailure: true,
      });
      if (helpers.onImmediateFatal) {
        helpers.onImmediateFatal(err401);
      }
      throw err401;
    }

    if (resp.status === 404) {
      const err404 = new GitHubError(404, "public GitHub repository not found", {
        isPrivateOrMissing: true,
      });
      if (helpers.onImmediateFatal) {
        helpers.onImmediateFatal(err404);
      }
      throw err404;
    }
    if (resp.status === 403) {
      const err403 = new GitHubError(403, "only public GitHub repositories can be scanned", {
        isPrivateOrMissing: true,
      });
      if (helpers.onImmediateFatal) {
        helpers.onImmediateFatal(err403);
      }
      throw err403;
    }

    throw new GitHubError(502, `${contextLabel} returned HTTP ${resp.status}`, {
      isTransient: true,
    });
  }

  /**
   * Fetch and parse a JSON payload from GitHub API within the cumulative byte budget
   * and full-lifecycle timeout/deadline.
   *
   * @param {string} pathAndQuery
   * @param {{
   *   deadlineAtMs: number,
   *   budget: ByteBudget,
   *   maxItemBytes?: number,
   *   contextLabel: string,
   *   allow409Empty?: boolean,
   *   isRepoMetadata?: boolean,
   *   scanAbortSignal?: AbortSignal,
   * }} opts
   */
  async function fetchJson(
    pathAndQuery,
    {
      deadlineAtMs,
      budget,
      maxItemBytes = maxTotalBytes,
      contextLabel,
      allow409Empty = false,
      isRepoMetadata = false,
      scanAbortSignal,
      onImmediateFatal,
    },
  ) {
    return withDeadlineRequest(
      pathAndQuery,
      {
        deadlineAtMs,
        accept: "application/vnd.github+json",
        isRepoMetadata,
        scanAbortSignal,
      },
      async (resp, helpers) => {
        if (allow409Empty && resp.status === 409) {
          await cancelResponseBody(resp);
          return { emptyRepo409: true, data: null };
        }

        if (resp.status !== 200) {
          await handleErrorResponse(resp, budget, contextLabel, {
            ...helpers,
            deadlineAtMs,
            onImmediateFatal,
          });
        }

        const { bytes } = await readResponseBytesBounded(resp, budget, {
          maxItemBytes,
          truncateAtCap: false,
          signal: helpers.signal,
          deadlineAtMs,
          now,
          isTimedOut: helpers.isTimedOut,
        });

        try {
          const text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
          return { emptyRepo409: false, data: JSON.parse(text) };
        } catch {
          throw new GitHubError(502, `invalid JSON returned by GitHub during ${contextLabel}`, {
            isTransient: true,
          });
        }
      },
    );
  }

  /**
   * Steps 1 & 2: Resolve public repository metadata AND default-branch commit list (2 calls).
   *
   * - Affirmatively requires BOTH private === false AND visibility === "public".
   * - Verifies canonical full_name matches requested owner/repo (case-insensitively).
   * - Pins head_sha and head_tree_sha from commits[0] BEFORE any merge commit filtering.
   *
   * @param {string} owner
   * @param {string} repo
   */
  async function resolvePublicRepoAndCommits(owner, repo) {
    const { owner: safeOwner, repo: safeRepo } = validateOwnerRepo(owner, repo);
    const deadlineAtMs = now() + scanDeadlineMs;
    const budget = new ByteBudget(maxTotalBytes);

    // Step 1: GET /repos/{owner}/{repo}
    const repoPath = `/repos/${encodeURIComponent(safeOwner)}/${encodeURIComponent(safeRepo)}`;
    const { data: repoData } = await fetchJson(repoPath, {
      deadlineAtMs,
      budget,
      maxItemBytes: 512 * 1024,
      contextLabel: "GitHub metadata lookup",
      isRepoMetadata: true,
    });

    if (!repoData || typeof repoData !== "object" || Array.isArray(repoData)) {
      throw new GitHubError(502, "unexpected repository metadata from GitHub", {
        isTransient: true,
      });
    }

    if (typeof repoData.private !== "boolean") {
      throw new GitHubError(502, "unexpected repository metadata from GitHub", {
        isTransient: true,
      });
    }

    const ghId = repoData.id;
    const safeGhId = Number.isSafeInteger(ghId) && ghId > 0 ? ghId : null;

    // P0: Affirmatively require BOTH private === false AND visibility === "public".
    // Missing, null, or non-"public" visibility MUST be rejected and NEVER serve cached reports.
    if (repoData.private !== false || repoData.visibility !== "public") {
      throw new GitHubError(403, "only public GitHub repositories can be scanned", {
        isPrivateOrMissing: true,
        githubRepoId: safeGhId,
      });
    }

    const fullName = repoData.full_name;
    const defaultBranch = repoData.default_branch;
    if (
      safeGhId === null ||
      typeof fullName !== "string" ||
      !fullName ||
      !isValidBranchName(defaultBranch)
    ) {
      throw new GitHubError(502, "unexpected repository metadata from GitHub", {
        isTransient: true,
      });
    }

    // Reject canonical slug mismatch (transferred/renamed repo served without redirect).
    if (fullName.toLowerCase() !== `${safeOwner}/${safeRepo}`.toLowerCase()) {
      throw new GitHubError(404, "repository slug does not match canonical GitHub full_name", {
        isPrivateOrMissing: false,
        isMovedSlug: true,
        isTransient: false,
        githubRepoId: safeGhId,
      });
    }

    // Step 2: GET /repos/{owner}/{repo}/commits?sha={default_branch}&per_page=100
    const commitsPath =
      `${repoPath}/commits?sha=${encodeURIComponent(defaultBranch)}&per_page=100`;
    let emptyRepo409;
    let commitsData;
    try {
      const res = await fetchJson(commitsPath, {
        deadlineAtMs,
        budget,
        maxItemBytes: 1024 * 1024,
        contextLabel: "GitHub commits lookup",
        allow409Empty: true,
      });
      emptyRepo409 = res.emptyRepo409;
      commitsData = res.data;
    } catch (err) {
      // P0-2: Propagate safeGhId into commits-stage errors so 403/404 ALWAYS fences id:<safeGhId>
      if (err instanceof GitHubError && err.githubRepoId === null && safeGhId !== null) {
        err.githubRepoId = safeGhId;
      }
      throw err;
    }

    if (emptyRepo409 || (Array.isArray(commitsData) && commitsData.length === 0)) {
      return {
        meta: {
          githubRepoId: safeGhId,
          fullName,
          owner: safeOwner,
          repo: safeRepo,
          defaultBranch,
          headSha: EMPTY_REPO_HEAD_SHA,
          headTreeSha: null,
          isEmpty: true,
        },
        rawCommits: [],
        deadlineAtMs,
        budget,
      };
    }

    if (!Array.isArray(commitsData)) {
      throw new GitHubError(502, "unexpected commits payload from GitHub", {
        isTransient: true,
      });
    }

    // CRITICAL: Pin head_sha and head_tree_sha BEFORE filtering merge commits!
    const headCommit = commitsData[0];
    const headSha = headCommit && typeof headCommit.sha === "string" ? headCommit.sha : "";
    const headTreeSha =
      headCommit &&
      headCommit.commit &&
      headCommit.commit.tree &&
      typeof headCommit.commit.tree.sha === "string"
        ? headCommit.commit.tree.sha
        : "";

    if (!SHA_RE.test(headSha) || !SHA_RE.test(headTreeSha)) {
      throw new GitHubError(502, "invalid HEAD SHA or tree SHA returned by GitHub", {
        isTransient: true,
      });
    }

    return {
      meta: {
        githubRepoId: safeGhId,
        fullName,
        owner: safeOwner,
        repo: safeRepo,
        defaultBranch,
        headSha,
        headTreeSha,
        isEmpty: false,
      },
      rawCommits: commitsData,
      deadlineAtMs,
      budget,
    };
  }

  /**
   * Steps 3, 4, 5 (cache miss only): Inspect root tree, regular root manifests,
   * and up to 12 recent revert/fix/model-prompt non-merge commit details.
   *
   * Returns `{ scan, cacheable }`: `cacheable` is false on ANY non-deterministic degradation
   * (transient fetch error, rate limit, cumulative byte exhaustion, malformed detail entries,
   * or scan deadline breach).
   *
   * @param {{
   *   meta: {
   *     githubRepoId: number,
   *     fullName: string,
   *     owner: string,
   *     repo: string,
   *     defaultBranch: string,
   *     headSha: string,
   *     headTreeSha: string | null,
   *     isEmpty: boolean,
   *   },
   *   rawCommits: any[],
   *   deadlineAtMs: number,
   *   budget: ByteBudget,
   *   onRateLimit?: (err: GitHubError) => Promise<void> | void,
   * }} resolved
   */
  async function performShallowScan(resolved) {
    const { meta, rawCommits, deadlineAtMs, budget, onRateLimit } = resolved;

    if (meta.isEmpty) {
      const scan = buildScanReport({
        repo: meta.repo,
        nonMergeCommits: [],
        commitFilesBySha: new Map(),
        detectedRunners: [],
        partial: false,
        warnings: ["Repository has no commits on default branch"],
        maxCommits: 100,
      });
      return { scan, cacheable: now() <= deadlineAtMs };
    }

    const repoPath = `/repos/${encodeURIComponent(meta.owner)}/${encodeURIComponent(meta.repo)}`;
    let partial = false;
    let cacheable = true;
    /** @type {string[]} */
    const warnings = [];

    const scanAbortController = new AbortController();
    /** @type {{ stopped: boolean, fatalError: Error | null, stopReason: string }} */
    const abortState = { stopped: false, fatalError: null, stopReason: "" };

    function triggerStop(reason, fatalError = null) {
      if (!abortState.stopped) {
        abortState.stopped = true;
        abortState.stopReason = reason;
      }
      if (fatalError && !abortState.fatalError) {
        abortState.fatalError = fatalError;
      }
      if (!scanAbortController.signal.aborted) {
        scanAbortController.abort();
      }
    }

    // Step 3: Non-recursive root Git Tree
    const treePath = `${repoPath}/git/trees/${encodeURIComponent(meta.headTreeSha)}`;
    const { data: treeData } = await fetchJson(treePath, {
      deadlineAtMs,
      budget,
      maxItemBytes: 512 * 1024,
      contextLabel: "GitHub root tree lookup",
      scanAbortSignal: scanAbortController.signal,
      onImmediateFatal: (fatalErr) => triggerStop(fatalErr.detail, fatalErr.isRateLimited ? null : fatalErr),
    });

    if (!treeData || typeof treeData !== "object" || !Array.isArray(treeData.tree)) {
      throw new GitHubError(502, "unexpected root tree payload from GitHub", {
        isTransient: true,
      });
    }

    if (treeData.truncated === true) {
      partial = true;
      warnings.push(
        "Root git tree response was truncated by GitHub API; runner detection may be incomplete",
      );
    }

    const { regularFiles } = classifyRootTreeEntries(treeData.tree);

    // Step 4: Fetch ONLY existing regular non-symlink root manifests by immutable blob_sha
    /** @type {Record<string, string>} */
    const manifests = {};
    const manifestTargets = ROOT_MANIFEST_NAMES.map((name) => regularFiles.get(name)).filter(
      (entry) => Boolean(entry && SHA_RE.test(entry.sha)),
    );

    const manifestRun = await mapWithConcurrency(
      manifestTargets,
      MAX_DETAIL_CONCURRENCY,
      async (entry) => {
        const blobPath = `${repoPath}/git/blobs/${encodeURIComponent(entry.sha)}`;
        try {
          const { bytes, perItemTruncated, budgetExhausted } = await withDeadlineRequest(
            blobPath,
            {
              deadlineAtMs,
              accept: "application/vnd.github.raw+json",
              scanAbortSignal: scanAbortController.signal,
            },
            async (resp, helpers) => {
              if (resp.status !== 200) {
                await handleErrorResponse(resp, budget, `GitHub manifest blob (${entry.path})`, {
                  ...helpers,
                  deadlineAtMs,
                  onImmediateFatal: (fatalErr) =>
                    triggerStop(fatalErr.detail, fatalErr.isRateLimited ? null : fatalErr),
                });
              }
              return readResponseBytesBounded(resp, budget, {
                maxItemBytes: MAX_MANIFEST_BYTES,
                truncateAtCap: true,
                signal: helpers.signal,
                deadlineAtMs,
                now,
                isTimedOut: helpers.isTimedOut,
              });
            },
          );

          manifests[entry.path] = new TextDecoder("utf-8", { fatal: false }).decode(bytes);
          if (budgetExhausted) {
            partial = true;
            cacheable = false;
            warnings.push(
              `Manifest ${entry.path} truncated because cumulative scan byte budget was exhausted`,
            );
            triggerStop("cumulative byte budget exhausted");
          } else if (perItemTruncated || (entry.size !== null && entry.size > MAX_MANIFEST_BYTES)) {
            partial = true;
            warnings.push(`Manifest ${entry.path} exceeded 256 KiB cap and was truncated`);
          }
        } catch (err) {
          if (
            err instanceof GitHubError &&
            (err.isPrivateOrMissing || err.isRedirect || err.isAuthFailure)
          ) {
            triggerStop("fatal denial", err);
            return;
          }
          partial = true;
          cacheable = false;
          if (err instanceof GitHubError && err.isRateLimited) {
            triggerStop("GitHub rate limit");
            if (onRateLimit) {
              await onRateLimit(err);
            }
          } else if (
            (err instanceof GitHubError && (err.isBudgetExhausted || err.isTimeout)) ||
            now() > deadlineAtMs
          ) {
            triggerStop(err?.detail || "scan budget or deadline exceeded");
          }
          warnings.push(
            `Could not fetch manifest ${entry.path}: ${err?.detail || err?.message || "fetch error"}`,
          );
        }
      },
      () => abortState.stopped,
    );

    if (abortState.fatalError) {
      throw abortState.fatalError;
    }
    if (manifestRun.skippedCount > 0) {
      partial = true;
      cacheable = false;
      warnings.push(
        `Skipped ${manifestRun.skippedCount} manifest fetch(es) after ${abortState.stopReason || "early stop"}`,
      );
    }

    const detectedRunners = detectRunnersFromTree(treeData.tree, manifests);

    // Step 5: Filter non-merge commits, classify subjects, fetch up to 12 detail commits
    /** @type {Array<{ sha: string, dateIso: string, subject: string, matches: boolean }>} */
    const nonMergeCommits = [];
    for (const item of rawCommits) {
      if (!item || typeof item !== "object") {
        continue;
      }
      if (Array.isArray(item.parents) && item.parents.length > 1) {
        continue;
      }
      const sha = typeof item.sha === "string" ? item.sha : "";
      if (!SHA_RE.test(sha)) {
        continue;
      }
      const rawMsg =
        item.commit && typeof item.commit.message === "string" ? item.commit.message : "";
      const subject = rawMsg.split(/\r?\n/, 1)[0] || "";
      const dateIso =
        (item.commit && item.commit.committer && typeof item.commit.committer.date === "string"
          ? item.commit.committer.date
          : "") ||
        (item.commit && item.commit.author && typeof item.commit.author.date === "string"
          ? item.commit.author.date
          : "");

      const matches =
        REVERT_RE.test(subject.replace(/\u0130/g, "i")) ||
        FIX_RE.test(subject.replace(/\u0130/g, "i")) ||
        MODEL_PROMPT_SUBJECT_RE.test(subject.replace(/\u0130/g, "i"));

      nonMergeCommits.push({ sha, dateIso, subject, matches });
    }

    const matchingCommits = nonMergeCommits.filter((c) => c.matches);
    if (matchingCommits.length > MAX_DETAIL_COMMITS) {
      partial = true;
      warnings.push(
        `File details inspected for ${MAX_DETAIL_COMMITS} of ${matchingCommits.length} matching revert/fix/model-prompt commits (shallow API budget)`,
      );
    }

    const detailTargets = matchingCommits.slice(0, MAX_DETAIL_COMMITS);
    /** @type {Map<string, string[]>} */
    const commitFilesBySha = new Map();

    const detailRun = await mapWithConcurrency(
      detailTargets,
      MAX_DETAIL_CONCURRENCY,
      async (commit) => {
        const commitPath = `${repoPath}/commits/${encodeURIComponent(commit.sha)}`;
        try {
          const { data: detail } = await fetchJson(commitPath, {
            deadlineAtMs,
            budget,
            maxItemBytes: 512 * 1024,
            contextLabel: `GitHub commit detail (${commit.sha.slice(0, 10)})`,
            scanAbortSignal: scanAbortController.signal,
            onImmediateFatal: (fatalErr) =>
              triggerStop(fatalErr.detail, fatalErr.isRateLimited ? null : fatalErr),
          });
          if (!detail || typeof detail !== "object" || !Array.isArray(detail.files)) {
            partial = true;
            cacheable = false;
            warnings.push(`Commit detail ${commit.sha.slice(0, 10)} returned unexpected file list`);
            return;
          }

          /** @type {string[]} */
          const files = [];
          let hasMalformedEntry = false;
          for (const entry of detail.files) {
            if (!entry || typeof entry !== "object" || typeof entry.filename !== "string") {
              hasMalformedEntry = true;
              break;
            }
            const trimmed = entry.filename.trim();
            if (!trimmed) {
              hasMalformedEntry = true;
              break;
            }
            files.push(trimmed);
          }

          if (hasMalformedEntry) {
            partial = true;
            cacheable = false;
            warnings.push(
              `Commit detail ${commit.sha.slice(0, 10)} contained malformed file entries`,
            );
            return;
          }

          if (detail.files.length >= GITHUB_COMMIT_FILES_CAP) {
            partial = true;
            warnings.push(
              `Commit ${commit.sha.slice(0, 10)} reached GitHub's ${GITHUB_COMMIT_FILES_CAP}-file response limit; hotspot counts may be incomplete`,
            );
          }
          commitFilesBySha.set(commit.sha, files);
        } catch (err) {
          if (
            err instanceof GitHubError &&
            (err.isPrivateOrMissing || err.isRedirect || err.isAuthFailure)
          ) {
            triggerStop("fatal denial", err);
            return;
          }
          partial = true;
          cacheable = false;
          if (err instanceof GitHubError && err.isRateLimited) {
            triggerStop("GitHub rate limit");
            if (onRateLimit) {
              await onRateLimit(err);
            }
          } else if (
            (err instanceof GitHubError && (err.isBudgetExhausted || err.isTimeout)) ||
            now() > deadlineAtMs
          ) {
            triggerStop(err?.detail || "scan budget or deadline exceeded");
          }
          warnings.push(
            `Detail fetch failed for commit ${commit.sha.slice(0, 10)}: ${err?.detail || err?.message || "fetch error"}`,
          );
        }
      },
      () => abortState.stopped,
    );

    if (abortState.fatalError) {
      throw abortState.fatalError;
    }
    if (detailRun.skippedCount > 0) {
      partial = true;
      cacheable = false;
      warnings.push(
        `Skipped ${detailRun.skippedCount} detail fetch(es) after ${abortState.stopReason || "early stop"}`,
      );
    }

    if (budget.exhausted) {
      partial = true;
      cacheable = false;
      warnings.push("Scan exhausted cumulative upstream byte budget; result is not cached");
    }

    if (now() > deadlineAtMs) {
      partial = true;
      cacheable = false;
      warnings.push("Scan exceeded overall deadline before completion");
    }

    const scan = buildScanReport({
      repo: meta.repo,
      nonMergeCommits,
      commitFilesBySha,
      detectedRunners,
      partial,
      warnings,
      maxCommits: 100,
    });

    return { scan, cacheable };
  }

  return {
    resolvePublicRepoAndCommits,
    performShallowScan,
  };
}
