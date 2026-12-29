/**
 * D1-backed cache, persistent monotonic invalidation fences, cross-isolate lease dedup,
 * bounded CAS retry on repo_latest, zero-increment atomic sliding-window rate limiting,
 * complete retention pruning, and upstream cooldown state.
 *
 * Accepts any Cloudflare D1-compatible binding (`prepare/bind/first/all/run/batch`).
 */

export const MAX_SCAN_CACHE_ROWS = 5000;
export const MAX_REPO_LATEST_ROWS = 5000;
export const DEFAULT_LEASE_TTL_MS = 20_000;
export const UPSTREAM_GITHUB_KEY = "github_api";

const RATE_WINDOW_MS = 60_000;
const MAX_CAS_RETRIES = 3;

export function slugFenceKey(fullNameLower) {
  return `slug:${String(fullNameLower || "").trim().toLowerCase()}`;
}

export function idFenceKey(githubRepoId) {
  return `id:${Number(githubRepoId)}`;
}

/**
 * Compute SHA-256 hex hash of client IP + salt so raw IPs are never stored in D1.
 *
 * @param {string} ip
 * @param {string} [salt]
 * @returns {Promise<string>}
 */
export async function hashClientIp(ip, salt = "wisemem-grader-v1") {
  const data = new TextEncoder().encode(`${salt}:${String(ip || "unknown")}`);
  const digest = await crypto.subtle.digest("SHA-256", data);
  const bytes = new Uint8Array(digest);
  let hex = "";
  for (let i = 0; i < bytes.length; i += 1) {
    hex += bytes[i].toString(16).padStart(2, "0");
  }
  return hex;
}

/**
 * Read current monotonic invalidation fence generations for a repository slug and/or ID.
 *
 * @param {any} db
 * @param {{ fullNameLower?: string | null, githubRepoId?: number | null }} params
 * @returns {Promise<{ slugKey: string, idKey: string, slugFenceGen: number, idFenceGen: number, maxInvalidatedAtMs: number }>}
 */
export async function getRepoFenceState(db, { fullNameLower = null, githubRepoId = null }) {
  const normName = typeof fullNameLower === "string" ? fullNameLower.trim().toLowerCase() : "";
  const sKey = normName ? slugFenceKey(normName) : "";
  const hasId =
    typeof githubRepoId === "number" && Number.isSafeInteger(githubRepoId) && githubRepoId > 0;
  const iKey = hasId ? idFenceKey(githubRepoId) : "";

  if (!db || (!sKey && !iKey)) {
    return { slugKey: sKey, idKey: iKey, slugFenceGen: 0, idFenceGen: 0, maxInvalidatedAtMs: 0 };
  }

  const keys = [sKey, iKey].filter(Boolean);
  const placeholders = keys.map(() => "?").join(", ");
  const res = await db
    .prepare(
      `SELECT repo_key, fence_gen, invalidated_at_ms
       FROM repo_fences
       WHERE repo_key IN (${placeholders})`,
    )
    .bind(...keys)
    .all();

  let slugFenceGen = 0;
  let idFenceGen = 0;
  let maxInvalidatedAtMs = 0;
  for (const row of res?.results || []) {
    const gen = Number(row?.fence_gen || 0);
    const inv = Number(row?.invalidated_at_ms || 0);
    if (inv > maxInvalidatedAtMs) {
      maxInvalidatedAtMs = inv;
    }
    if (sKey && row.repo_key === sKey) {
      slugFenceGen = gen;
    } else if (iKey && row.repo_key === iKey) {
      idFenceGen = gen;
    }
  }

  return { slugKey: sKey, idKey: iKey, slugFenceGen, idFenceGen, maxInvalidatedAtMs };
}

/**
 * Check whether an invalidation fence has advanced past a scan's starting baseline.
 *
 * @param {any} db
 * @param {{ fullNameLower?: string | null, githubRepoId?: number | null, slugFenceGen?: number, idFenceGen?: number }} params
 * @returns {Promise<boolean>}
 */
export async function isRepoFenced(
  db,
  { fullNameLower = null, githubRepoId = null, slugFenceGen = 0, idFenceGen = 0 },
) {
  if (!db) {
    return false;
  }
  const current = await getRepoFenceState(db, { fullNameLower, githubRepoId });
  if (current.slugKey && current.slugFenceGen > slugFenceGen) {
    return true;
  }
  if (current.idKey && current.idFenceGen > idFenceGen) {
    return true;
  }
  return false;
}

/**
 * Purge all cached scan reports, latest pointers, and active leases for a repository AND
 * atomically increment monotonic invalidation fences so in-flight scans can NEVER resurrect
 * a purged private/deleted repository (P0 privacy guarantee).
 *
 * @param {any} db
 * @param {{ fullNameLower?: string | null, githubRepoId?: number | null, nowMs?: number }} params
 */
export async function invalidateRepo(
  db,
  { fullNameLower = null, githubRepoId = null, nowMs = Date.now() },
) {
  if (!db) {
    return;
  }

  const normName = typeof fullNameLower === "string" ? fullNameLower.trim().toLowerCase() : "";
  /** @type {Set<number>} */
  const repoIds = new Set();
  if (typeof githubRepoId === "number" && Number.isSafeInteger(githubRepoId) && githubRepoId > 0) {
    repoIds.add(githubRepoId);
  }

  if (normName) {
    const existing = await db
      .prepare("SELECT DISTINCT github_repo_id FROM repo_latest WHERE full_name_lower = ?")
      .bind(normName)
      .all();
    for (const row of existing?.results || []) {
      if (typeof row?.github_repo_id === "number" && Number.isSafeInteger(row.github_repo_id)) {
        repoIds.add(row.github_repo_id);
      }
    }
    const cachedIds = await db
      .prepare("SELECT DISTINCT github_repo_id FROM scan_cache WHERE lower(full_name) = ?")
      .bind(normName)
      .all();
    for (const row of cachedIds?.results || []) {
      if (typeof row?.github_repo_id === "number" && Number.isSafeInteger(row.github_repo_id)) {
        repoIds.add(row.github_repo_id);
      }
    }
  }

  const stmts = [];
  const primaryId = repoIds.size > 0 ? [...repoIds][0] : null;

  if (normName) {
    stmts.push(
      db
        .prepare(
          `INSERT INTO repo_fences (repo_key, github_repo_id, invalidated_at_ms, fence_gen)
           VALUES (?, ?, ?, 1)
           ON CONFLICT(repo_key) DO UPDATE SET
             github_repo_id = COALESCE(excluded.github_repo_id, repo_fences.github_repo_id),
             invalidated_at_ms = MAX(repo_fences.invalidated_at_ms, excluded.invalidated_at_ms),
             fence_gen = repo_fences.fence_gen + 1`,
        )
        .bind(slugFenceKey(normName), primaryId, nowMs),
    );
    stmts.push(db.prepare("DELETE FROM repo_latest WHERE full_name_lower = ?").bind(normName));
    stmts.push(db.prepare("DELETE FROM scan_cache WHERE lower(full_name) = ?").bind(normName));
    stmts.push(db.prepare("DELETE FROM scan_leases WHERE repo_key = ?").bind(normName));
  }

  for (const id of repoIds) {
    stmts.push(
      db
        .prepare(
          `INSERT INTO repo_fences (repo_key, github_repo_id, invalidated_at_ms, fence_gen)
           VALUES (?, ?, ?, 1)
           ON CONFLICT(repo_key) DO UPDATE SET
             github_repo_id = excluded.github_repo_id,
             invalidated_at_ms = MAX(repo_fences.invalidated_at_ms, excluded.invalidated_at_ms),
             fence_gen = repo_fences.fence_gen + 1`,
        )
        .bind(idFenceKey(id), id, nowMs),
    );
    stmts.push(db.prepare("DELETE FROM repo_latest WHERE github_repo_id = ?").bind(id));
    stmts.push(db.prepare("DELETE FROM scan_cache WHERE github_repo_id = ?").bind(id));
    stmts.push(db.prepare("DELETE FROM scan_leases WHERE repo_key LIKE ?").bind(`${id}:%`));
  }

  if (stmts.length > 0) {
    await db.batch(stmts);
  }
}

/**
 * Invalidate ONLY an old relocated/transferred repository slug (e.g. on 301/308 redirect or
 * canonical full_name mismatch), advancing the slug fence and deleting old-slug pointers
 * without destroying cache entries keyed under the repository's new canonical slug.
 *
 * @param {any} db
 * @param {{ fullNameLower: string, nowMs?: number }} params
 */
export async function invalidateSlug(db, { fullNameLower, nowMs = Date.now() }) {
  if (!db) {
    return;
  }
  const normName = String(fullNameLower || "").trim().toLowerCase();
  if (!normName) {
    return;
  }
  await db.batch([
    db
      .prepare(
        `INSERT INTO repo_fences (repo_key, github_repo_id, invalidated_at_ms, fence_gen)
         VALUES (?, NULL, ?, 1)
         ON CONFLICT(repo_key) DO UPDATE SET
           invalidated_at_ms = MAX(repo_fences.invalidated_at_ms, excluded.invalidated_at_ms),
           fence_gen = repo_fences.fence_gen + 1`,
      )
      .bind(slugFenceKey(normName), nowMs),
    db.prepare("DELETE FROM repo_latest WHERE full_name_lower = ?").bind(normName),
    db.prepare("DELETE FROM scan_cache WHERE lower(full_name) = ?").bind(normName),
  ]);
}

/**
 * Look up an immutable scan report by (github_repo_id, head_sha, scanner_version).
 *
 * @param {any} db
 * @param {{ githubRepoId: number, headSha: string, scannerVersion: string }} params
 */
export async function getCachedScan(db, { githubRepoId, headSha, scannerVersion }) {
  if (!db) {
    return null;
  }
  const row = await db
    .prepare(
      `SELECT github_repo_id, head_sha, scanner_version, full_name, grade, report_json,
              created_at_ms, last_accessed_at_ms
       FROM scan_cache
       WHERE github_repo_id = ? AND head_sha = ? AND scanner_version = ?`,
    )
    .bind(githubRepoId, headSha, scannerVersion)
    .first();

  if (!row || typeof row.report_json !== "string") {
    return null;
  }
  try {
    const report = JSON.parse(row.report_json);
    return { ...row, report };
  } catch {
    return null;
  }
}

/**
 * Touch last_accessed_at_ms on a scan_cache hit (and optionally reconcile a renamed
 * repository's canonical full_name/report_json + delete stale old-slug repo_latest rows),
 * fenced against concurrent invalidation, plus opportunistic maintenance cleanup.
 *
 * @param {any} db
 * @param {{
 *   githubRepoId: number,
 *   headSha: string,
 *   scannerVersion: string,
 *   nowMs: number,
 *   fullName?: string | null,
 *   fullNameLower?: string | null,
 *   reconciledReport?: Record<string, any> | null,
 *   slugFenceGen?: number,
 *   idFenceGen?: number,
 * }} params
 * @returns {Promise<{ fenced: boolean }>}
 */
export async function touchCachedScan(
  db,
  {
    githubRepoId,
    headSha,
    scannerVersion,
    nowMs,
    observedAtMs = nowMs,
    fullName = null,
    fullNameLower = null,
    reconciledReport = null,
    slugFenceGen = 0,
    idFenceGen = 0,
  },
) {
  if (!db) {
    return { fenced: false };
  }

  const sKey = fullNameLower ? slugFenceKey(fullNameLower) : "";
  const iKey = idFenceKey(githubRepoId);
  const currentBucket = Math.floor(nowMs / RATE_WINDOW_MS);

  const stmts = [];
  if (reconciledReport && fullName) {
    stmts.push(
      db
        .prepare(
          `UPDATE scan_cache
           SET full_name = ?,
               report_json = ?,
               last_accessed_at_ms = ?
           WHERE github_repo_id = ? AND head_sha = ? AND scanner_version = ?
             AND NOT EXISTS (
               SELECT 1 FROM repo_fences
               WHERE (repo_key = ? AND fence_gen > ?)
                  OR (repo_key = ? AND fence_gen > ?)
             )
             AND NOT EXISTS (
               SELECT 1 FROM repo_latest
               WHERE github_repo_id = ? AND full_name_lower != ? AND validated_at_ms > ?
             )`,
        )
        .bind(
          fullName,
          JSON.stringify(reconciledReport),
          nowMs,
          githubRepoId,
          headSha,
          scannerVersion,
          sKey,
          slugFenceGen,
          iKey,
          idFenceGen,
          githubRepoId,
          (fullNameLower || "").toLowerCase(),
          observedAtMs,
        ),
    );
  } else {
    stmts.push(
      db
        .prepare(
          `UPDATE scan_cache
           SET last_accessed_at_ms = ?
           WHERE github_repo_id = ? AND head_sha = ? AND scanner_version = ?
             AND NOT EXISTS (
               SELECT 1 FROM repo_fences
               WHERE (repo_key = ? AND fence_gen > ?)
                  OR (repo_key = ? AND fence_gen > ?)
             )`,
        )
        .bind(nowMs, githubRepoId, headSha, scannerVersion, sKey, slugFenceGen, iKey, idFenceGen),
    );
  }

  // Delete dangling old-slug repo_latest pointers ONLY when NOT fenced AND NOT superseded
  // by a strictly newer canonical repo_latest observation (compared against observedAtMs!).
  if (fullNameLower) {
    stmts.push(
      db
        .prepare(
          `DELETE FROM repo_latest
           WHERE github_repo_id = ? AND full_name_lower != ?
             AND validated_at_ms <= ?
             AND NOT EXISTS (
               SELECT 1 FROM repo_fences
               WHERE (repo_key = ? AND fence_gen > ?)
                  OR (repo_key = ? AND fence_gen > ?)
             )`,
        )
        .bind(githubRepoId, fullNameLower.toLowerCase(), observedAtMs, sKey, slugFenceGen, iKey, idFenceGen),
    );
  }

  // Opportunistic maintenance on cache-hit writes (keeps tables bounded even on 100% hit traffic).
  stmts.push(db.prepare("DELETE FROM scan_leases WHERE expires_at_ms < ?").bind(nowMs - 60_000));
  stmts.push(
    db.prepare("DELETE FROM rate_limits WHERE window_bucket < ?").bind(currentBucket - 5),
  );
  stmts.push(
    db
      .prepare(
        `SELECT EXISTS(
           SELECT 1 FROM repo_fences
           WHERE (repo_key = ? AND fence_gen > ?)
              OR (repo_key = ? AND fence_gen > ?)
         ) AS fenced`,
      )
      .bind(sKey, slugFenceGen, iKey, idFenceGen),
  );

  const results = await db.batch(stmts);
  const fenceRow = results[results.length - 1]?.results?.[0];
  return { fenced: Boolean(fenceRow && Number(fenceRow.fenced) === 1) };
}

/**
 * Store an immutable scan report and opportunistically prune old cache rows,
 * expired leases, and stale rate-limit buckets.
 *
 * @param {any} db
 * @param {{
 *   githubRepoId: number,
 *   headSha: string,
 *   scannerVersion: string,
 *   fullName: string,
 *   grade: string,
 *   report: Record<string, any>,
 *   nowMs: number,
 *   maxRows?: number,
 * }} params
 */
export async function putCachedScan(
  db,
  {
    githubRepoId,
    headSha,
    scannerVersion,
    fullName,
    grade,
    report,
    nowMs,
    maxRows = MAX_SCAN_CACHE_ROWS,
  },
) {
  if (!db) {
    return;
  }

  const reportJson = JSON.stringify(report);
  const currentBucket = Math.floor(nowMs / RATE_WINDOW_MS);

  await db.batch([
    db
      .prepare(
        `INSERT INTO scan_cache (
           github_repo_id, head_sha, scanner_version, full_name, grade, report_json,
           created_at_ms, last_accessed_at_ms
         ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
         ON CONFLICT(github_repo_id, head_sha, scanner_version) DO UPDATE SET
           full_name = excluded.full_name,
           grade = excluded.grade,
           report_json = excluded.report_json,
           last_accessed_at_ms = excluded.last_accessed_at_ms`,
      )
      .bind(githubRepoId, headSha, scannerVersion, fullName, grade, reportJson, nowMs, nowMs),
    db
      .prepare(
        `DELETE FROM scan_cache
         WHERE rowid IN (
           SELECT rowid FROM scan_cache
           ORDER BY last_accessed_at_ms DESC, rowid DESC
           LIMIT -1 OFFSET ?
         )`,
      )
      .bind(Math.max(1, maxRows)),
    db.prepare("DELETE FROM scan_leases WHERE expires_at_ms < ?").bind(nowMs - 60_000),
    db.prepare("DELETE FROM rate_limits WHERE window_bucket < ?").bind(currentBucket - 5),
  ]);
}

/**
 * Atomically publish a completed scan result into scan_cache + repo_latest, fenced
 * against repo_fences AND verified against active scan_leases ownership.
 *
 * Guarantees that if invalidateRepo ran concurrently while this scan was in flight,
 * ZERO rows are written to scan_cache or repo_latest and `{ fenced: true }` is returned
 * so the caller aborts and denies the response instead of resurrecting a private repo!
 *
 * @param {any} db
 * @param {{
 *   githubRepoId: number,
 *   headSha: string,
 *   scannerVersion: string,
 *   fullName: string,
 *   fullNameLower: string,
 *   grade: string,
 *   report: Record<string, any>,
 *   nowMs: number,
 *   observedAtMs: number,
 *   expectedGeneration: number,
 *   slugFenceGen: number,
 *   idFenceGen: number,
 *   leaseKey: string,
 *   leaseToken: string,
 *   maxRows?: number,
 *   maxLatestRows?: number,
 * }} params
 * @returns {Promise<{ published: boolean, fenced: boolean, leaseValid: boolean }>}
 */
export async function publishScanResult(
  db,
  {
    githubRepoId,
    headSha,
    scannerVersion,
    fullName,
    fullNameLower,
    grade,
    report,
    nowMs,
    observedAtMs,
    requestStartedAtMs = 0,
    slugFenceGen,
    idFenceGen,
    leaseKey,
    leaseToken,
    maxRows = MAX_SCAN_CACHE_ROWS,
    maxLatestRows = MAX_REPO_LATEST_ROWS,
  },
) {
  if (!db) {
    return { published: true, fenced: false, leaseValid: true };
  }

  const keyLower = fullNameLower.toLowerCase();
  const sKey = slugFenceKey(keyLower);
  const iKey = idFenceKey(githubRepoId);
  const reportJson = JSON.stringify(report);
  const currentBucket = Math.floor(nowMs / RATE_WINDOW_MS);

  // Fence condition blocks publication if EITHER:
  // (a) slug or id fence_gen advanced past baseline, OR
  // (b) an invalidation for this slug or id occurred at/after requestStartedAtMs
  //     (prevents transfer resurrection where id wasn't known before GitHub I/O!).
  const notFencedSql = `NOT EXISTS (
    SELECT 1 FROM repo_fences
    WHERE (repo_key = ? AND (fence_gen > ? OR (? > 0 AND invalidated_at_ms >= ?)))
       OR (repo_key = ? AND (fence_gen > ? OR (? > 0 AND invalidated_at_ms >= ?)))
  )`;
  const fenceBind = [
    sKey,
    slugFenceGen,
    requestStartedAtMs,
    requestStartedAtMs,
    iKey,
    idFenceGen,
    requestStartedAtMs,
    requestStartedAtMs,
  ];
  const validLeaseSql = `EXISTS (
    SELECT 1 FROM scan_leases
    WHERE repo_key = ? AND lease_token = ? AND expires_at_ms > ?
  )`;
  const leaseBind = [leaseKey, leaseToken, nowMs];

  // Single atomic D1 batch transaction covering scan_cache, repo_latest, stale-slug delete,
  // retention pruning, and fence+lease verification (zero split-transaction race!).
  const batchRes = await db.batch([
    // 1. Atomic fenced + unexpired-lease-checked write into scan_cache
    db
      .prepare(
        `INSERT INTO scan_cache (
           github_repo_id, head_sha, scanner_version, full_name, grade, report_json,
           created_at_ms, last_accessed_at_ms
         )
         SELECT ?, ?, ?, ?, ?, ?, ?, ?
         WHERE ${notFencedSql} AND ${validLeaseSql}
         ON CONFLICT(github_repo_id, head_sha, scanner_version) DO UPDATE SET
           full_name = excluded.full_name,
           grade = excluded.grade,
           report_json = excluded.report_json,
           last_accessed_at_ms = excluded.last_accessed_at_ms`,
      )
      .bind(
        githubRepoId,
        headSha,
        scannerVersion,
        fullName,
        grade,
        reportJson,
        nowMs,
        nowMs,
        ...fenceBind,
        ...leaseBind,
      ),
    // 2. Delete any older stale repo_latest rows from previous transferred slugs for this repo_id
    db
      .prepare(
        `DELETE FROM repo_latest
         WHERE github_repo_id = ?
           AND full_name_lower != ?
           AND validated_at_ms <= ?
           AND ${notFencedSql}
           AND ${validLeaseSql}`,
      )
      .bind(githubRepoId, keyLower, observedAtMs, ...fenceBind, ...leaseBind),
    // 3. Atomic fenced + unexpired-lease-checked upsert into repo_latest (newer observedAtMs ALWAYS wins)
    db
      .prepare(
        `INSERT INTO repo_latest (
           full_name_lower, scanner_version, github_repo_id, head_sha, grade,
           validated_at_ms, generation
         )
         SELECT ?, ?, ?, ?, ?, ?, 1
         WHERE ${notFencedSql} AND ${validLeaseSql}
         ON CONFLICT(full_name_lower, scanner_version) DO UPDATE SET
           github_repo_id = excluded.github_repo_id,
           head_sha = excluded.head_sha,
           grade = excluded.grade,
           validated_at_ms = excluded.validated_at_ms,
           generation = repo_latest.generation + 1
         WHERE excluded.validated_at_ms >= repo_latest.validated_at_ms`,
      )
      .bind(
        keyLower,
        scannerVersion,
        githubRepoId,
        headSha,
        grade,
        observedAtMs,
        ...fenceBind,
        ...leaseBind,
      ),
    // 4. Retention pruning for scan_cache, repo_latest, expired scan_leases, and stale rate_limits
    db
      .prepare(
        `DELETE FROM scan_cache
         WHERE rowid IN (
           SELECT rowid FROM scan_cache
           ORDER BY last_accessed_at_ms DESC, rowid DESC
           LIMIT -1 OFFSET ?
         )`,
      )
      .bind(Math.max(1, maxRows)),
    db
      .prepare(
        `DELETE FROM repo_latest
         WHERE rowid IN (
           SELECT rowid FROM repo_latest
           ORDER BY validated_at_ms DESC, rowid DESC
           LIMIT -1 OFFSET ?
         )`,
      )
      .bind(Math.max(1, maxLatestRows)),
    db.prepare("DELETE FROM scan_leases WHERE expires_at_ms < ?").bind(nowMs - 60_000),
    db.prepare("DELETE FROM rate_limits WHERE window_bucket < ?").bind(currentBucket - 5),
    // 5. Verify fence and unexpired lease ownership inside the exact same transaction
    db
      .prepare(
        `SELECT
           EXISTS(
             SELECT 1 FROM repo_fences
             WHERE (repo_key = ? AND (fence_gen > ? OR (? > 0 AND invalidated_at_ms >= ?)))
                OR (repo_key = ? AND (fence_gen > ? OR (? > 0 AND invalidated_at_ms >= ?)))
           ) AS fenced,
           EXISTS(
             SELECT 1 FROM scan_leases
             WHERE repo_key = ? AND lease_token = ? AND expires_at_ms > ?
           ) AS lease_valid`,
      )
      .bind(...fenceBind, ...leaseBind),
  ]);

  const statusRow = batchRes[batchRes.length - 1]?.results?.[0];
  const fenced = Boolean(statusRow && Number(statusRow.fenced) === 1);
  const leaseValid = Boolean(statusRow && Number(statusRow.lease_valid) === 1);
  const cacheWritten = Number(batchRes[0]?.meta?.changes || 0) > 0;

  if (fenced || !leaseValid) {
    return { published: false, fenced, leaseValid };
  }

  return { published: cacheWritten, fenced: false, leaseValid: true };
}

/**
 * Look up the latest validated metadata pointer for a repository slug & scanner version.
 *
 * @param {any} db
 * @param {{ fullNameLower: string, scannerVersion: string }} params
 */
export async function getLatestRepo(db, { fullNameLower, scannerVersion }) {
  if (!db) {
    return null;
  }
  const row = await db
    .prepare(
      `SELECT full_name_lower, scanner_version, github_repo_id, head_sha, grade,
              validated_at_ms, generation
       FROM repo_latest
       WHERE full_name_lower = ? AND scanner_version = ?`,
    )
    .bind(fullNameLower.toLowerCase(), scannerVersion)
    .first();
  return row || null;
}

/**
 * Atomically upsert repo_latest with:
 * - bounded CAS retry (up to 3 retries) so a strictly newer HEAD observation deterministically
 *   wins even when two scans start on the same generation
 * - monotonic invalidation fence protection (repo_fences)
 * - optional active lease verification (scan_leases)
 * - retention pruning for repo_latest (maxLatestRows)
 *
 * @param {any} db
 * @param {{
 *   fullNameLower: string,
 *   scannerVersion: string,
 *   githubRepoId: number,
 *   headSha: string,
 *   grade: string,
 *   nowMs: number,
 *   expectedGeneration?: number | null,
 *   slugFenceGen?: number | null,
 *   idFenceGen?: number | null,
 *   leaseKey?: string | null,
 *   leaseToken?: string | null,
 *   maxLatestRows?: number,
 * }} params
 * @returns {Promise<{ updated: boolean, fenced: boolean }>}
 */
export async function upsertLatestRepo(
  db,
  {
    fullNameLower,
    scannerVersion,
    githubRepoId,
    headSha,
    grade,
    nowMs,
    expectedGeneration = null,
    slugFenceGen = null,
    idFenceGen = null,
    leaseKey = null,
    leaseToken = null,
    deadlineAtMs = null,
    nowFn = () => Date.now(),
    maxLatestRows = MAX_REPO_LATEST_ROWS,
  },
) {
  if (!db) {
    return { updated: false, fenced: false, deadlineExceeded: false };
  }

  const key = fullNameLower.toLowerCase();
  const useFence = typeof slugFenceGen === "number" || typeof idFenceGen === "number";
  const sKey = slugFenceKey(key);
  const iKey = idFenceKey(githubRepoId);
  const sGen = typeof slugFenceGen === "number" ? slugFenceGen : 0;
  const iGen = typeof idFenceGen === "number" ? idFenceGen : 0;
  const useLease = Boolean(leaseKey && leaseToken);

  const fenceClause = useFence
    ? `NOT EXISTS (
         SELECT 1 FROM repo_fences
         WHERE (repo_key = ? AND fence_gen > ?)
            OR (repo_key = ? AND fence_gen > ?)
       )`
    : "1 = 1";
  const leaseClause = useLease
    ? `EXISTS (
         SELECT 1 FROM scan_leases
         WHERE repo_key = ? AND lease_token = ? AND expires_at_ms > ?
       )`
    : "1 = 1";
  // P1-3: Refuse recreating/advancing an old-slug pointer if a strictly newer canonical
  // observation already exists for the same github_repo_id under a different slug.
  const noNewerOtherSlugClause = `NOT EXISTS (
    SELECT 1 FROM repo_latest
    WHERE github_repo_id = ? AND full_name_lower != ? AND validated_at_ms > ?
  )`;

  const extraWhereParams = () => {
    const out = [];
    if (useFence) {
      out.push(sKey, sGen, iKey, iGen);
    }
    if (useLease) {
      out.push(leaseKey, leaseToken, nowFn());
    }
    out.push(githubRepoId, key, nowMs);
    return out;
  };

  let curExpected = expectedGeneration;

  for (let attempt = 0; attempt <= MAX_CAS_RETRIES; attempt += 1) {
    if (deadlineAtMs !== null && nowFn() > deadlineAtMs) {
      return { updated: false, fenced: false, deadlineExceeded: true };
    }
    let stmt;
    if (curExpected === 0) {
      stmt = db
        .prepare(
          `INSERT INTO repo_latest (
             full_name_lower, scanner_version, github_repo_id, head_sha, grade,
             validated_at_ms, generation
           )
           SELECT ?, ?, ?, ?, ?, ?, 1
           WHERE ${fenceClause} AND ${leaseClause} AND ${noNewerOtherSlugClause}
           ON CONFLICT(full_name_lower, scanner_version) DO UPDATE SET
             github_repo_id = excluded.github_repo_id,
             head_sha = excluded.head_sha,
             grade = excluded.grade,
             validated_at_ms = excluded.validated_at_ms,
             generation = repo_latest.generation + 1
           WHERE excluded.validated_at_ms > repo_latest.validated_at_ms`,
        )
        .bind(key, scannerVersion, githubRepoId, headSha, grade, nowMs, ...extraWhereParams());
    } else if (typeof curExpected === "number" && curExpected >= 1) {
      stmt = db
        .prepare(
          `INSERT INTO repo_latest (
             full_name_lower, scanner_version, github_repo_id, head_sha, grade,
             validated_at_ms, generation
           )
           SELECT ?, ?, ?, ?, ?, ?, ?
           WHERE ${fenceClause} AND ${leaseClause} AND ${noNewerOtherSlugClause}
           ON CONFLICT(full_name_lower, scanner_version) DO UPDATE SET
             github_repo_id = excluded.github_repo_id,
             head_sha = excluded.head_sha,
             grade = excluded.grade,
             validated_at_ms = excluded.validated_at_ms,
             generation = repo_latest.generation + 1
           WHERE repo_latest.generation = ?
             AND excluded.validated_at_ms >= repo_latest.validated_at_ms`,
        )
        .bind(
          key,
          scannerVersion,
          githubRepoId,
          headSha,
          grade,
          nowMs,
          curExpected + 1,
          ...extraWhereParams(),
          curExpected,
        );
    } else {
      stmt = db
        .prepare(
          `INSERT INTO repo_latest (
             full_name_lower, scanner_version, github_repo_id, head_sha, grade,
             validated_at_ms, generation
           )
           SELECT ?, ?, ?, ?, ?, ?, 1
           WHERE ${fenceClause} AND ${leaseClause} AND ${noNewerOtherSlugClause}
           ON CONFLICT(full_name_lower, scanner_version) DO UPDATE SET
             github_repo_id = excluded.github_repo_id,
             head_sha = excluded.head_sha,
             grade = excluded.grade,
             validated_at_ms = excluded.validated_at_ms,
             generation = repo_latest.generation + 1
           WHERE excluded.validated_at_ms >= repo_latest.validated_at_ms`,
        )
        .bind(key, scannerVersion, githubRepoId, headSha, grade, nowMs, ...extraWhereParams());
    }

    const pruneStmt = db
      .prepare(
        `DELETE FROM repo_latest
         WHERE rowid IN (
           SELECT rowid FROM repo_latest
           ORDER BY validated_at_ms DESC, rowid DESC
           LIMIT -1 OFFSET ?
         )`,
      )
      .bind(Math.max(1, maxLatestRows));

    const batchRes = await db.batch([stmt, pruneStmt]);
    const changes = Number(batchRes[0]?.meta?.changes || 0);
    if (changes > 0) {
      return { updated: true, fenced: false, deadlineExceeded: false };
    }

    // Check if aborted due to invalidation fence.
    if (useFence) {
      const fenced = await isRepoFenced(db, {
        fullNameLower: key,
        githubRepoId,
        slugFenceGen: sGen,
        idFenceGen: iGen,
      });
      if (fenced) {
        return { updated: false, fenced: true, deadlineExceeded: false };
      }
    }

    // Check deadline before any retry.
    if (deadlineAtMs !== null && nowFn() > deadlineAtMs) {
      return { updated: false, fenced: false, deadlineExceeded: true };
    }

    // If lease was lost (e.g. expired or invalidated), stop immediately.
    if (useLease) {
      const leaseRow = await db
        .prepare("SELECT lease_token, expires_at_ms FROM scan_leases WHERE repo_key = ?")
        .bind(leaseKey)
        .first();
      if (!leaseRow || leaseRow.lease_token !== leaseToken || Number(leaseRow.expires_at_ms) <= nowFn()) {
        return { updated: false, fenced: false, deadlineExceeded: false };
      }
    }

    // Re-read current repo_latest: if our observation timestamp is strictly newer than the
    // winning concurrent row, retry CAS on the new generation so newer HEAD deterministically wins.
    const existing = await getLatestRepo(db, { fullNameLower: key, scannerVersion });
    if (!existing) {
      curExpected = 0;
      continue;
    }
    if (nowMs > Number(existing.validated_at_ms)) {
      curExpected = Number(existing.generation);
      continue;
    }
    return { updated: false, fenced: false, deadlineExceeded: false };
  }

  return { updated: false, fenced: false, deadlineExceeded: false };
}

/**
 * Acquire an expiring cross-isolate deduplication lease on scan_leases.
 *
 * @param {any} db
 * @param {{ repoKey: string, leaseToken: string, nowMs: number, ttlMs?: number }} params
 * @returns {Promise<{ acquired: boolean, expiresAtMs: number }>}
 */
export async function acquireLease(
  db,
  { repoKey, leaseToken, nowMs, ttlMs = DEFAULT_LEASE_TTL_MS },
) {
  if (!db) {
    return { acquired: true, expiresAtMs: nowMs + ttlMs };
  }

  const expiresAtMs = nowMs + ttlMs;
  const results = await db.batch([
    db
      .prepare(
        `INSERT INTO scan_leases (repo_key, lease_token, expires_at_ms)
         VALUES (?, ?, ?)
         ON CONFLICT(repo_key) DO UPDATE SET
           lease_token = excluded.lease_token,
           expires_at_ms = excluded.expires_at_ms
         WHERE scan_leases.expires_at_ms <= ?`,
      )
      .bind(repoKey, leaseToken, expiresAtMs, nowMs),
    db
      .prepare("SELECT lease_token, expires_at_ms FROM scan_leases WHERE repo_key = ?")
      .bind(repoKey),
  ]);

  const row = results?.[1]?.results?.[0] || null;
  return {
    acquired: Boolean(row && row.lease_token === leaseToken),
    expiresAtMs: Number(row?.expires_at_ms || 0),
  };
}

/**
 * Release a scan lease ONLY if still owned by leaseToken.
 *
 * @param {any} db
 * @param {{ repoKey: string, leaseToken: string }} params
 */
export async function releaseLease(db, { repoKey, leaseToken }) {
  if (!db) {
    return;
  }
  await db
    .prepare("DELETE FROM scan_leases WHERE repo_key = ? AND lease_token = ?")
    .bind(repoKey, leaseToken)
    .run();
}

/**
 * Atomic two-bucket weighted sliding-window rate limiter on rate_limits.
 *
 * Exact integer math computes maxCurrent = floor((limit * 60_000 - prevCount * remainingMs) / 60_000)
 * and executes a SINGLE atomic conditional upsert (`WHERE rate_limits.count < maxCurrent`),
 * guaranteeing rejected requests perform ZERO net quota increments!
 *
 * @param {any} db
 * @param {{ clientHash: string, limitPerMinute: number, nowMs: number }} params
 * @returns {Promise<{ allowed: boolean, retryAfterSeconds: number, remaining: number }>}
 */
export async function checkRateLimit(db, { clientHash, limitPerMinute, nowMs }) {
  const limit = Math.max(1, Math.trunc(Number(limitPerMinute) || 20));
  if (!db) {
    return { allowed: true, retryAfterSeconds: 0, remaining: limit - 1 };
  }

  const currentBucket = Math.floor(nowMs / RATE_WINDOW_MS);
  const prevBucket = currentBucket - 1;
  const elapsedMs = Math.max(0, Math.min(RATE_WINDOW_MS, nowMs - currentBucket * RATE_WINDOW_MS));
  const remainingMsInWindow = RATE_WINDOW_MS - elapsedMs;
  const limitScaled = limit * RATE_WINDOW_MS;

  // Single-statement atomic admission & increment: SQLite evaluates prev_count AND curr_count
  // inside the SAME statement, eliminating bucket-boundary TOCTOU races AND guaranteeing
  // rejected requests perform ZERO quota increments!
  const batchRes = await db.batch([
    db
      .prepare(
        `INSERT INTO rate_limits (client_hash, window_bucket, count)
         SELECT ?, ?, 1
         WHERE NOT EXISTS (
           SELECT 1 FROM rate_limits WHERE client_hash = ? AND window_bucket > ?
         )
         AND (COALESCE((SELECT count FROM rate_limits WHERE client_hash = ? AND window_bucket = ?), 0) * ? + ?) <= ?
         ON CONFLICT(client_hash, window_bucket) DO UPDATE SET
           count = rate_limits.count + 1
         WHERE NOT EXISTS (
           SELECT 1 FROM rate_limits WHERE client_hash = ? AND window_bucket > ?
         )
         AND (COALESCE((SELECT count FROM rate_limits WHERE client_hash = ? AND window_bucket = ?), 0) * ? + (rate_limits.count + 1) * ?) <= ?`,
      )
      .bind(
        clientHash,
        currentBucket,
        clientHash,
        currentBucket,
        clientHash,
        prevBucket,
        remainingMsInWindow,
        RATE_WINDOW_MS,
        limitScaled,
        clientHash,
        currentBucket,
        clientHash,
        prevBucket,
        remainingMsInWindow,
        RATE_WINDOW_MS,
        limitScaled,
      ),
    db
      .prepare(
        `SELECT window_bucket, count
         FROM rate_limits
         WHERE client_hash = ? AND window_bucket IN (?, ?)`,
      )
      .bind(clientHash, prevBucket, currentBucket),
    db.prepare("DELETE FROM rate_limits WHERE window_bucket < ?").bind(currentBucket - 5),
    db.prepare("DELETE FROM scan_leases WHERE expires_at_ms < ?").bind(nowMs - 60_000),
  ]);

  const changes = Number(batchRes?.[0]?.meta?.changes || 0);
  let prevCount = 0;
  let newCurr = 0;
  for (const row of batchRes?.[1]?.results || []) {
    if (row.window_bucket === prevBucket) {
      prevCount = Number(row.count || 0);
    } else if (row.window_bucket === currentBucket) {
      newCurr = Number(row.count || 0);
    }
  }

  const maxCurrent = Math.max(
    0,
    Math.floor((limitScaled - prevCount * remainingMsInWindow) / RATE_WINDOW_MS),
  );

  if (changes === 0) {
    let retryAfterSeconds;
    if (newCurr + 1 > limit || prevCount <= 0) {
      retryAfterSeconds = Math.max(1, Math.min(60, Math.ceil(remainingMsInWindow / 1000)));
    } else {
      const maxRemainingMs = Math.floor(((limit - newCurr - 1) * RATE_WINDOW_MS) / prevCount);
      const targetElapsedMs = RATE_WINDOW_MS - maxRemainingMs;
      const waitMs = Math.max(1000, targetElapsedMs - elapsedMs);
      retryAfterSeconds = Math.max(1, Math.min(60, Math.ceil(waitMs / 1000)));
    }
    return { allowed: false, retryAfterSeconds, remaining: 0 };
  }

  return {
    allowed: true,
    retryAfterSeconds: 0,
    remaining: Math.max(0, maxCurrent - newCurr),
  };
}

/**
 * Check whether upstream GitHub API is currently in a recorded cooldown window.
 *
 * @param {any} db
 * @param {{ key?: string, nowMs: number }} params
 */
export async function getUpstreamCooldown(db, { key = UPSTREAM_GITHUB_KEY, nowMs }) {
  if (!db) {
    return { active: false, cooldownUntilMs: 0, retryAfterSeconds: 0, reason: "" };
  }
  const row = await db
    .prepare("SELECT cooldown_until_ms, reason, updated_at_ms FROM upstream_state WHERE key = ?")
    .bind(key)
    .first();
  if (row && Number(row.cooldown_until_ms) > nowMs) {
    const cooldownUntilMs = Number(row.cooldown_until_ms);
    return {
      active: true,
      cooldownUntilMs,
      retryAfterSeconds: Math.max(1, Math.ceil((cooldownUntilMs - nowMs) / 1000)),
      reason: String(row.reason || "GitHub API rate limit cooldown"),
    };
  }
  return { active: false, cooldownUntilMs: 0, retryAfterSeconds: 0, reason: "" };
}

/**
 * Record an upstream cooldown window (never shortening an already longer active cooldown).
 *
 * @param {any} db
 * @param {{ key?: string, cooldownUntilMs: number, reason: string, nowMs: number }} params
 */
export async function setUpstreamCooldown(
  db,
  { key = UPSTREAM_GITHUB_KEY, cooldownUntilMs, reason, nowMs },
) {
  if (!db) {
    return;
  }
  await db
    .prepare(
      `INSERT INTO upstream_state (key, cooldown_until_ms, reason, updated_at_ms)
       VALUES (?, ?, ?, ?)
       ON CONFLICT(key) DO UPDATE SET
         cooldown_until_ms = MAX(upstream_state.cooldown_until_ms, excluded.cooldown_until_ms),
         reason = excluded.reason,
         updated_at_ms = excluded.updated_at_ms`,
    )
    .bind(key, cooldownUntilMs, String(reason || "rate limited"), nowMs)
    .run();
}
