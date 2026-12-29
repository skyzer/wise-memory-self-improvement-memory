import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { DatabaseSync } from "node:sqlite";
import { describe, it } from "node:test";
import { fileURLToPath } from "node:url";

import {
  acquireLease,
  checkRateLimit,
  getCachedScan,
  getLatestRepo,
  getRepoFenceState,
  getUpstreamCooldown,
  hashClientIp,
  invalidateRepo,
  putCachedScan,
  releaseLease,
  setUpstreamCooldown,
  touchCachedScan,
  upsertLatestRepo,
} from "../src/cache.mjs";
import { createHandler } from "../src/index.mjs";
import {
  EMPTY_REPO_HEAD_SHA,
  FIX_RE,
  LOCKFILE_NAMES,
  MODEL_PROMPT_PATH_RE,
  MODEL_PROMPT_SUBJECT_RE,
  REVERT_RE,
  SCANNER_VERSION,
  cleanSingleLine,
  computeHeuristicGrade,
  detectRunnersFromTree,
  normalizeForMatch,
  renderBadgeSvg,
  runnerNextSteps,
} from "../src/scoring.mjs";
import {
  HttpError,
  MAX_SCAN_REQUEST_BYTES,
  parseRepoSlug,
  readBoundedUtf8,
  strictJsonParse,
  validateOwnerRepo,
} from "../src/validation.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const WORKER_ROOT = path.resolve(__dirname, "..");
const REPO_ROOT = path.resolve(WORKER_ROOT, "../..");
const MIGRATION_SQL = fs.readFileSync(
  path.join(WORKER_ROOT, "migrations", "0001_initial.sql"),
  "utf8",
);

const SHA_1 = "1".repeat(40);
const SHA_2 = "2".repeat(40);
const SHA_3 = "3".repeat(40);
const TREE_1 = "a".repeat(40);
const TREE_2 = "b".repeat(40);
const BLOB_PKG = "c".repeat(40);
const BLOB_PYPROJECT = "d".repeat(40);
const BLOB_SETUP_CFG = "e".repeat(40);

/**
 * Create a Cloudflare D1-compatible adapter backed by real in-memory SQLite (node:sqlite)
 * executing the exact migrations/0001_initial.sql schema, with read/write instrumentation.
 */
function createD1TestDb() {
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec(MIGRATION_SQL);

  const stats = { reads: 0, writes: 0, batches: 0 };

  function isWriteSql(sql) {
    return /^\s*(?:INSERT|UPDATE|DELETE|REPLACE|CREATE|DROP|ALTER)\b/i.test(sql);
  }

  function makeStatement(sql, params = []) {
    return {
      _sql: sql,
      _params: params,
      bind(...args) {
        return makeStatement(sql, args);
      },
      async first(colName) {
        stats.reads += 1;
        const stmt = sqlite.prepare(sql);
        const row = stmt.get(...params);
        if (!row) return null;
        if (colName !== undefined) return row[colName] ?? null;
        return { ...row };
      },
      async all() {
        if (isWriteSql(sql)) stats.writes += 1;
        else stats.reads += 1;
        const stmt = sqlite.prepare(sql);
        const rows = stmt.all(...params).map((r) => ({ ...r }));
        return { results: rows, success: true, meta: { changes: 0 } };
      },
      async run() {
        if (isWriteSql(sql)) stats.writes += 1;
        else stats.reads += 1;
        const stmt = sqlite.prepare(sql);
        const res = stmt.run(...params);
        return {
          results: [],
          success: true,
          meta: {
            changes: Number(res.changes || 0),
            last_row_id: Number(res.lastInsertRowid || 0),
          },
        };
      },
    };
  }

  return {
    sqlite,
    stats,
    resetStats() {
      stats.reads = 0;
      stats.writes = 0;
      stats.batches = 0;
    },
    prepare(sql) {
      return makeStatement(sql, []);
    },
    async batch(statements) {
      stats.batches += 1;
      const out = [];
      sqlite.exec("BEGIN IMMEDIATE");
      try {
        for (const st of statements) {
          const sql = st._sql;
          const params = st._params;
          const prep = sqlite.prepare(sql);
          if (isWriteSql(sql)) {
            stats.writes += 1;
            const res = prep.run(...params);
            out.push({
              results: [],
              success: true,
              meta: { changes: Number(res.changes || 0) },
            });
          } else {
            stats.reads += 1;
            const rows = prep.all(...params).map((r) => ({ ...r }));
            out.push({ results: rows, success: true, meta: { changes: 0 } });
          }
        }
        sqlite.exec("COMMIT");
      } catch (err) {
        sqlite.exec("ROLLBACK");
        throw err;
      }
      return out;
    },
  };
}

function makeHexSha(n) {
  return n.toString(16).padStart(40, "0");
}

function makeJsonResponse(body, status = 200, headers = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

function createEnv(db, extra = {}) {
  return {
    DB: db,
    GRADER_ALLOWED_ORIGINS: "https://wisemem.ai,https://wisemem.pages.dev",
    BADGE_CACHE_TTL_SECONDS: "300",
    RATE_LIMIT_PER_MINUTE: "20",
    ...extra,
  };
}

/**
 * Helper to build a standard mocked GitHub API fetch function for a public repo.
 */
function createMockGitHubFetch({
  repoMeta = {
    id: 4242,
    full_name: "acme/demo",
    private: false,
    visibility: "public",
    default_branch: "main",
  },
  commits = [
    {
      sha: SHA_1,
      parents: [{ sha: SHA_2 }],
      commit: {
        message: "Revert \"break auth\"\n\nThis reverts commit 1234",
        tree: { sha: TREE_1 },
        committer: { date: "2026-12-20T10:00:00Z" },
      },
    },
    {
      sha: SHA_2,
      parents: [{ sha: SHA_3 }],
      commit: {
        message: "fix: tighten claude-3.7-sonnet prompt parser",
        tree: { sha: TREE_2 },
        committer: { date: "2026-12-19T10:00:00Z" },
      },
    },
    {
      sha: SHA_3,
      parents: [],
      commit: {
        message: "fix: second bugfix on auth module",
        tree: { sha: TREE_2 },
        committer: { date: "2026-12-18T10:00:00Z" },
      },
    },
  ],
  tree = {
    truncated: false,
    tree: [
      { path: "package.json", mode: "100644", type: "blob", sha: BLOB_PKG, size: 120 },
      { path: "pyproject.toml", mode: "100644", type: "blob", sha: BLOB_PYPROJECT, size: 80 },
      { path: "tests", mode: "040000", type: "tree", sha: makeHexSha(99) },
    ],
  },
  blobs = {
    [BLOB_PKG]: JSON.stringify({ devDependencies: { vitest: "^2.0.0" } }),
    [BLOB_PYPROJECT]: "[tool.pytest.ini_options]\naddopts = '-q'\n",
  },
  commitDetails = {
    [SHA_1]: {
      files: [{ filename: "src/auth.py" }, { filename: "package-lock.json" }],
    },
    [SHA_2]: {
      files: [{ filename: "src/auth.py" }, { filename: "prompts/system.md" }],
    },
    [SHA_3]: {
      files: [{ filename: "src/auth.py" }, { filename: "src/utils.py" }],
    },
  },
  overrides = {},
} = {}) {
  const calls = [];
  let inFlight = 0;
  let maxInFlight = 0;

  async function fetchImpl(url, init) {
    assert.equal(init?.redirect, "manual", `fetch must pass redirect: "manual" for ${url}`);
    const parsed = new URL(url);
    assert.equal(parsed.origin, "https://api.github.com", `unexpected origin ${parsed.origin}`);

    const pathWithQuery = `${parsed.pathname}${parsed.search}`;
    calls.push({ url, pathWithQuery, headers: init?.headers || {} });
    inFlight += 1;
    maxInFlight = Math.max(maxInFlight, inFlight);

    try {
      if (overrides[pathWithQuery]) {
        const handler = overrides[pathWithQuery];
        return typeof handler === "function" ? await handler(url, init) : handler.clone();
      }
      if (overrides[parsed.pathname]) {
        const handler = overrides[parsed.pathname];
        return typeof handler === "function" ? await handler(url, init) : handler.clone();
      }

      const [owner, repo] = repoMeta.full_name.split("/");
      const repoBase = `/repos/${owner}/${repo}`;
      const lowerPath = parsed.pathname.toLowerCase();
      const lowerBase = repoBase.toLowerCase();

      if (lowerPath === lowerBase) {
        return makeJsonResponse(repoMeta);
      }
      if (lowerPath === `${lowerBase}/commits`) {
        return makeJsonResponse(commits);
      }
      if (lowerPath.startsWith(`${lowerBase}/git/trees/`)) {
        return makeJsonResponse(tree);
      }
      if (lowerPath.startsWith(`${lowerBase}/git/blobs/`)) {
        const sha = parsed.pathname.split("/").pop();
        if (Object.hasOwn(blobs, sha)) {
          return new Response(blobs[sha], {
            status: 200,
            headers: { "Content-Type": "application/vnd.github.raw+json" },
          });
        }
        return makeJsonResponse({ message: "Not Found" }, 404);
      }
      if (lowerPath.startsWith(`${lowerBase}/commits/`)) {
        const sha = parsed.pathname.split("/").pop();
        if (Object.hasOwn(commitDetails, sha)) {
          return makeJsonResponse(commitDetails[sha]);
        }
        return makeJsonResponse({ files: [] });
      }
      return makeJsonResponse({ message: "Not Found" }, 404);
    } finally {
      inFlight -= 1;
    }
  }

  return {
    fetchImpl,
    calls,
    getMaxInFlight: () => maxInFlight,
  };
}

// ============================================================================
// 1. Golden Cross-Language Parity Fixtures (Verified directly against Python)
// ============================================================================
describe("Cross-language parity with Python grader.py & scan.py", () => {
  it("matches Python validate_owner_repo, parse_repo_slug, regexes, grade, next_steps, and SVG", () => {
    const ownerRepoCases = [
      ["pydantic", "pydantic"],
      ["a", "b"],
      ["a".repeat(39), "repo_1.2-3"],
      ["a".repeat(40), "repo"],
      ["-bad", "repo"],
      ["bad-", "repo"],
      ["owner", "-bad"],
      ["owner", "."],
      ["owner", ".."],
      ["owner", "foo..bar"],
      ["owner", "repo.git"],
      ["owner", "repo.GIT"],
      ["ow ner", "repo"],
      ["owner", "re\npo"],
      ["owner\x00", "repo"],
      ["owner/sub", "repo"],
      [123, "repo"],
      ["owner", null],
    ];

    const slugCases = [
      "pydantic/pydantic",
      "openclaw/openclaw",
      "https://github.com/pydantic/pydantic",
      "git@github.com:pydantic/pydantic",
      "owner\\repo",
      "owner/repo/extra",
      "owner",
      "owner/repo.git",
      "owner/..",
      "-owner/repo",
      "owner/-repo",
    ];

    const subjectCases = [
      "Revert \"Add feature\"",
      "reverts commit abc",
      "reverted broken change",
      "rollback release v1",
      "rolled back hotfix",
      "normal feature commit",
      "fix: handle null",
      "fixes #123",
      "fixed crash",
      "regression in parser",
      "regressed latency",
      "hotfix billing",
      "bugfix cache",
      "switch to gpt-4o",
      "upgrade claude-3.7-sonnet",
      "try claude 4 opus",
      "test gemini-2.5",
      "eval o3-mini",
      "try deepseek and qwen",
      "llama-3 benchmark",
      "update system_prompt",
      "tune model-id",
      "add eval_pack",
      "add replay-pack",
      "add mistral support",
      "hello world",
      "修复fix问题",
      "回滚revert测试",
      "中文gpt-4o测试",
      "caféfix",
      "eval o3- ",
      "修复 fix 问题",
    ];

    const pathCases = [
      "prompts/system.md",
      "src/prompt/v1.txt",
      "evals/case1.json",
      "skills/foo/SKILL.md",
      "SKILL.md",
      "src/user_prompt.txt",
      "src/my-prompts/a.md",
      "src/main.py",
      "docs/readme.md",
    ];

    const gradeCases = [
      { counts: { revert_commits: 0, hotspot_files_total: 0, model_or_prompt_commits: 0 }, detected_runners: ["pytest"] },
      { counts: { revert_commits: 0, hotspot_files_total: 0, model_or_prompt_commits: 0 }, detected_runners: [] },
      { counts: { revert_commits: 8, hotspot_files_total: 6376, model_or_prompt_commits: 125 }, detected_runners: ["vitest"] },
      { counts: { revert_commits: 20, hotspot_files_total: 440, model_or_prompt_commits: 5 }, detected_runners: ["pytest"] },
      { counts: { revert_commits: 4, hotspot_files_total: 63, model_or_prompt_commits: 0 }, detected_runners: ["pytest"] },
      { counts: { revert_commits: 1, hotspot_files_total: 92, model_or_prompt_commits: 53 }, detected_runners: ["pytest"] },
      { counts: { revert_commits: 2, hotspot_files_total: 5, model_or_prompt_commits: 3 }, detected_runners: ["go-test"] },
      { counts: { revert_commits: 100, hotspot_files_total: 100, model_or_prompt_commits: 100 }, detected_runners: [] },
      { counts: { revert_commits: 1, hotspot_files_total: 3, model_or_prompt_commits: 0 }, detected_runners: [] },
    ];

    const nextStepCases = [
      { runners: ["pytest"], topFile: "src/app.py" },
      { runners: ["vitest"], topFile: "src/my file.ts" },
      { runners: ["jest"], topFile: "src/it's.js" },
      { runners: ["go-test"], topFile: "pkg/server.go" },
      { runners: ["node-test"], topFile: "" },
      { runners: [], topFile: "a;rm -rf /" },
    ];

    const pyScript = `
import json, sys, types
sys.path.insert(0, ${JSON.stringify(path.join(REPO_ROOT, "src"))})
sys.path.insert(0, ${JSON.stringify(path.join(REPO_ROOT, "cloud"))})

# Lightweight stdlib stubs so cloud/wisemem_saas/grader.py pure helpers execute with stdlib python3 only.
httpx_mod = types.ModuleType("httpx")
httpx_mod.Client = object
httpx_mod.HTTPError = Exception
sys.modules["httpx"] = httpx_mod

fastapi_mod = types.ModuleType("fastapi")
class HTTPException(Exception):
    def __init__(self, status_code, detail):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
class APIRouter:
    def post(self, *a, **k): return lambda f: f
    def get(self, *a, **k): return lambda f: f
fastapi_mod.APIRouter = APIRouter
fastapi_mod.HTTPException = HTTPException
fastapi_mod.Request = object
sys.modules["fastapi"] = fastapi_mod

fastapi_resp = types.ModuleType("fastapi.responses")
fastapi_resp.JSONResponse = object
fastapi_resp.Response = object
sys.modules["fastapi.responses"] = fastapi_resp

starlette_mod = types.ModuleType("starlette")
starlette_conc = types.ModuleType("starlette.concurrency")
starlette_conc.run_in_threadpool = lambda *a, **k: None
sys.modules["starlette"] = starlette_mod
sys.modules["starlette.concurrency"] = starlette_conc

pkg = types.ModuleType("wisemem_saas")
pkg.__path__ = [${JSON.stringify(path.join(REPO_ROOT, "cloud", "wisemem_saas"))}]
sys.modules["wisemem_saas"] = pkg

db_mod = types.ModuleType("wisemem_saas.db")
db_mod.Database = object
db_mod.extract_recorded_model = lambda *a, **k: None
sys.modules["wisemem_saas.db"] = db_mod

from wisemem import scan as py_scan
from wisemem_saas import grader as py_grader

payload = json.loads(sys.stdin.read())
out = {
    "owner_repo": [],
    "slugs": [],
    "subjects": [],
    "paths": [],
    "lockfiles": sorted(py_scan._LOCKFILE_NAMES),
    "grades": [],
    "next_steps": [],
    "svgs": {},
}

for o, r in payload["ownerRepoCases"]:
    try:
        res = py_grader.validate_owner_repo(o, r)
        out["owner_repo"].append({"ok": True, "value": list(res)})
    except HTTPException as exc:
        out["owner_repo"].append({"ok": False, "status": exc.status_code})

for s in payload["slugCases"]:
    try:
        res = py_grader.parse_repo_slug(s)
        out["slugs"].append({"ok": True, "value": list(res)})
    except HTTPException as exc:
        out["slugs"].append({"ok": False, "status": exc.status_code})

for subj in payload["subjectCases"]:
    out["subjects"].append({
        "revert": bool(py_scan._REVERT_RE.search(subj)),
        "fix": bool(py_scan._FIX_RE.search(subj)),
        "model_prompt": bool(py_scan._MODEL_PROMPT_SUBJECT_RE.search(subj)),
    })

for p in payload["pathCases"]:
    out["paths"].append(bool(py_scan._MODEL_PROMPT_PATH_RE.search(p)))

for gc in payload["gradeCases"]:
    g = py_grader.compute_heuristic_grade(gc)
    out["grades"].append({"grade": g["grade"], "score": g["score"], "breakdown": g["breakdown"]})

for nc in payload["nextStepCases"]:
    out["next_steps"].append(py_scan._runner_next_steps(nc["runners"], nc["topFile"]))

for g in ["A", "B", "C", "D", "F", "unscanned", "Z"]:
    out["svgs"][g] = py_grader.render_badge_svg(g)

print(json.dumps(out))
`;

    const rawOut = execFileSync("python3", ["-c", pyScript], {
      input: JSON.stringify({
        ownerRepoCases,
        slugCases,
        subjectCases,
        pathCases,
        gradeCases,
        nextStepCases,
      }),
      encoding: "utf8",
    });
    const py = JSON.parse(rawOut);

    // 1. validateOwnerRepo parity
    ownerRepoCases.forEach(([o, r], idx) => {
      let jsRes;
      try {
        const val = validateOwnerRepo(o, r);
        jsRes = { ok: true, value: [val.owner, val.repo] };
      } catch (err) {
        jsRes = { ok: false, status: err.status };
      }
      assert.deepStrictEqual(jsRes, py.owner_repo[idx], `validateOwnerRepo mismatch at ${idx}`);
    });

    // 2. parseRepoSlug parity
    slugCases.forEach((s, idx) => {
      let jsRes;
      try {
        const val = parseRepoSlug(s);
        jsRes = { ok: true, value: [val.owner, val.repo] };
      } catch (err) {
        jsRes = { ok: false, status: err.status };
      }
      assert.deepStrictEqual(jsRes, py.slugs[idx], `parseRepoSlug mismatch for ${s}`);
    });

    // 3. Regex & lockfiles parity
    subjectCases.forEach((subj, idx) => {
      assert.deepStrictEqual(
        {
          revert: REVERT_RE.test(subj),
          fix: FIX_RE.test(subj),
          model_prompt: MODEL_PROMPT_SUBJECT_RE.test(subj),
        },
        py.subjects[idx],
        `subject regex mismatch for: ${subj}`,
      );
    });
    pathCases.forEach((p, idx) => {
      assert.equal(MODEL_PROMPT_PATH_RE.test(p), py.paths[idx], `path regex mismatch for: ${p}`);
    });
    assert.deepStrictEqual([...LOCKFILE_NAMES].sort(), py.lockfiles);

    // 4. Grade, score, and signed breakdown parity (including verified benchmark snapshots)
    gradeCases.forEach((gc, idx) => {
      const jsGrade = computeHeuristicGrade(gc);
      assert.deepStrictEqual(
        { grade: jsGrade.grade, score: jsGrade.score, breakdown: jsGrade.breakdown },
        py.grades[idx],
        `grade mismatch at ${idx}`,
      );
    });

    // Explicitly verify site/app.js benchmark snapshots match
    assert.equal(computeHeuristicGrade(gradeCases[2]).grade, "F");
    assert.equal(computeHeuristicGrade(gradeCases[2]).score, 40);
    assert.equal(computeHeuristicGrade(gradeCases[3]).grade, "F");
    assert.equal(computeHeuristicGrade(gradeCases[3]).score, 45);
    assert.equal(computeHeuristicGrade(gradeCases[4]).grade, "D");
    assert.equal(computeHeuristicGrade(gradeCases[4]).score, 65);
    assert.equal(computeHeuristicGrade(gradeCases[5]).grade, "D");
    assert.equal(computeHeuristicGrade(gradeCases[5]).score, 65);

    // 5. Next steps parity
    nextStepCases.forEach((nc, idx) => {
      assert.deepStrictEqual(
        runnerNextSteps(nc.runners, nc.topFile),
        py.next_steps[idx],
        `nextSteps mismatch at ${idx}`,
      );
    });

    // 6. SVG byte-for-byte parity
    for (const [gradeKey, pySvg] of Object.entries(py.svgs)) {
      assert.equal(renderBadgeSvg(gradeKey), pySvg, `SVG mismatch for ${gradeKey}`);
    }
  });

  it("enforces exact runner detection ordering and refuses mode 120000 symlinks", () => {
    // All runners together -> exact order: vitest, jest, node-test, go-test, pytest
    const allTree = [
      { path: "package.json", mode: "100644", type: "blob", sha: BLOB_PKG },
      { path: "go.mod", mode: "100644", type: "blob", sha: makeHexSha(10) },
      { path: "pytest.ini", mode: "100644", type: "blob", sha: makeHexSha(11) },
    ];
    const allRunners = detectRunnersFromTree(allTree, {
      "package.json": JSON.stringify({
        devDependencies: { jest: "^29.0.0", vitest: "^2.0.0" },
        scripts: { test: "node --test" },
      }),
    });
    assert.deepStrictEqual(allRunners, ["vitest", "jest", "node-test", "go-test", "pytest"]);

    // unittest fallback when tests/ + setup.py exist without pytest
    const unittestTree = [
      { path: "tests", mode: "040000", type: "tree", sha: makeHexSha(12) },
      { path: "setup.py", mode: "100644", type: "blob", sha: makeHexSha(13) },
    ];
    assert.deepStrictEqual(detectRunnersFromTree(unittestTree, {}), ["unittest"]);

    // Symlink entries (mode === "120000") MUST be refused for manifests, configs, and tests/
    const symlinkTree = [
      { path: "package.json", mode: "120000", type: "blob", sha: BLOB_PKG },
      { path: "vitest.config.ts", mode: "120000", type: "blob", sha: makeHexSha(20) },
      { path: "jest.config.js", mode: "120000", type: "blob", sha: makeHexSha(21) },
      { path: "go.mod", mode: "120000", type: "blob", sha: makeHexSha(22) },
      { path: "pytest.ini", mode: "120000", type: "blob", sha: makeHexSha(23) },
      { path: "pyproject.toml", mode: "120000", type: "blob", sha: BLOB_PYPROJECT },
      { path: "tests", mode: "120000", type: "blob", sha: makeHexSha(24) },
      { path: "setup.py", mode: "120000", type: "blob", sha: makeHexSha(25) },
    ];
    assert.deepStrictEqual(
      detectRunnersFromTree(symlinkTree, {
        "package.json": '{"devDependencies":{"vitest":"1.0.0"}}',
        "pyproject.toml": "[tool.pytest.ini_options]",
      }),
      [],
    );
  });

  it("strictly XML-escapes custom badge labels against SVG/XSS injection", () => {
    const svg = renderBadgeSvg("A", `Wise <script>&"bad"'</script>`);
    assert.ok(!svg.includes("<script>"));
    assert.ok(svg.includes("&lt;script&gt;&amp;&quot;bad&quot;&#39;&lt;/script&gt;"));
  });

  it("matches Python _detect_runners on temp filesystem fixtures including symlinks", () => {
    const pyScript = `
import json, os, sys, tempfile
from pathlib import Path
sys.path.insert(0, ${JSON.stringify(path.join(REPO_ROOT, "src"))})
from wisemem.scan import _detect_runners

cases = {}
with tempfile.TemporaryDirectory() as td:
    root = Path(td)

    # Case 1: all runners combined
    d1 = root / "all"
    d1.mkdir()
    (d1 / "package.json").write_text(json.dumps({
        "devDependencies": {"jest": "29", "vitest": "2"},
        "scripts": {"test": "node --test"}
    }))
    (d1 / "go.mod").write_text("module example.com/x\\n")
    (d1 / "pytest.ini").write_text("[pytest]\\n")
    cases["all"] = _detect_runners(d1)

    # Case 2: unittest only via tests/ + setup.py
    d2 = root / "unittest"
    d2.mkdir()
    (d2 / "tests").mkdir()
    (d2 / "setup.py").write_text("from setuptools import setup\\n")
    cases["unittest"] = _detect_runners(d2)

    # Case 3: tests/ alone (no pyproject.toml or setup.py) -> []
    d3 = root / "tests_only"
    d3.mkdir()
    (d3 / "tests").mkdir()
    cases["tests_only"] = _detect_runners(d3)

    # Case 4: symlinks refused
    d4 = root / "symlinks"
    d4.mkdir()
    target = root / "outside.json"
    target.write_text('{"devDependencies":{"vitest":"1"}}')
    os.symlink(target, d4 / "package.json")
    os.symlink(target, d4 / "pytest.ini")
    cases["symlinks"] = _detect_runners(d4)

print(json.dumps(cases))
`;
    const pyCases = JSON.parse(execFileSync("python3", ["-c", pyScript], { encoding: "utf8" }));

    assert.deepStrictEqual(
      detectRunnersFromTree(
        [
          { path: "package.json", mode: "100644", type: "blob", sha: BLOB_PKG },
          { path: "go.mod", mode: "100644", type: "blob", sha: makeHexSha(1) },
          { path: "pytest.ini", mode: "100644", type: "blob", sha: makeHexSha(2) },
        ],
        {
          "package.json": JSON.stringify({
            devDependencies: { jest: "29", vitest: "2" },
            scripts: { test: "node --test" },
          }),
        },
      ),
      pyCases.all,
    );
    assert.deepStrictEqual(
      detectRunnersFromTree([
        { path: "tests", mode: "040000", type: "tree", sha: makeHexSha(3) },
        { path: "setup.py", mode: "100644", type: "blob", sha: makeHexSha(4) },
      ]),
      pyCases.unittest,
    );
    assert.deepStrictEqual(
      detectRunnersFromTree([{ path: "tests", mode: "040000", type: "tree", sha: makeHexSha(3) }]),
      pyCases.tests_only,
    );
    assert.deepStrictEqual(
      detectRunnersFromTree(
        [
          { path: "package.json", mode: "120000", type: "blob", sha: BLOB_PKG },
          { path: "pytest.ini", mode: "120000", type: "blob", sha: makeHexSha(5) },
        ],
        { "package.json": '{"devDependencies":{"vitest":"1"}}' },
      ),
      pyCases.symlinks,
    );
  });
});

// ============================================================================
// 2. Strict Body Streaming & JSON Parsing Guardrails
// ============================================================================
describe("Strict UTF-8 body reader & strict JSON parser", () => {
  it("rejects oversized bodies with 413 both with and without Content-Length", async () => {
    const over = "a".repeat(MAX_SCAN_REQUEST_BYTES + 1);
    const reqWithCl = new Request("https://api.wisemem.ai/api/scan", {
      method: "POST",
      headers: { "Content-Length": String(over.length) },
      body: over,
    });
    await assert.rejects(
      () => readBoundedUtf8(reqWithCl),
      (err) => err instanceof HttpError && err.status === 413,
    );

    // Streaming body WITHOUT Content-Length header
    const chunkedStream = new ReadableStream({
      start(controller) {
        const chunk = new Uint8Array(4096).fill(0x61);
        for (let i = 0; i < 6; i += 1) controller.enqueue(chunk);
        controller.close();
      },
    });
    const reqNoCl = new Request("https://api.wisemem.ai/api/scan", {
      method: "POST",
      body: chunkedStream,
      duplex: "half",
    });
    await assert.rejects(
      () => readBoundedUtf8(reqNoCl),
      (err) => err instanceof HttpError && err.status === 413,
    );

    // Lying small Content-Length header with oversized stream
    const lyingStream = new ReadableStream({
      start(controller) {
        controller.enqueue(new Uint8Array(MAX_SCAN_REQUEST_BYTES + 50).fill(0x62));
        controller.close();
      },
    });
    const reqLyingCl = new Request("https://api.wisemem.ai/api/scan", {
      method: "POST",
      headers: { "Content-Length": "10" },
      body: lyingStream,
      duplex: "half",
    });
    await assert.rejects(
      () => readBoundedUtf8(reqLyingCl),
      (err) => err instanceof HttpError && err.status === 413,
    );
  });

  it("rejects invalid UTF-8 byte sequences with 400", async () => {
    const badUtf8 = new Uint8Array([0x7b, 0x22, 0xff, 0xfe, 0x22, 0x7d]);
    const req = new Request("https://api.wisemem.ai/api/scan", {
      method: "POST",
      body: badUtf8,
    });
    await assert.rejects(
      () => readBoundedUtf8(req),
      (err) => err instanceof HttpError && err.status === 400,
    );
  });

  it("rejects duplicate keys, escaped duplicate keys, __proto__ dupes, lone surrogates, non-finite numbers, and depth > 32", () => {
    const badPayloads = [
      '{"repo":"a/b","repo":"c/d"}',
      '{"repo":"a/b","\\u0072epo":"c/d"}',
      '{"__proto__":1,"__proto__":2}',
      '{"a":{"b":1,"b":2}}',
      '{"repo":"\\ud800"}',
      '{"repo":"\\udfff"}',
      '{"repo":"\\ud83dabc"}',
      '{"n":1e500}',
      '{"n":-1e500}',
      '{"n":NaN}',
      '{"n":Infinity}',
      "[".repeat(33) + "]".repeat(33),
      '{"a":'.repeat(33) + "1" + "}".repeat(33),
      '{"a":1} trailing',
    ];
    for (const raw of badPayloads) {
      assert.throws(
        () => strictJsonParse(raw),
        (err) => err instanceof HttpError && err.status === 400,
        `expected 400 for payload: ${raw.slice(0, 40)}`,
      );
    }

    // Valid surrogate pair & depth 32 succeed cleanly
    const emojiParsed = strictJsonParse('{"emoji":"\\ud83d\\ude00","n":42,"ok":true}');
    assert.equal(emojiParsed.emoji, "😀");
    assert.equal(emojiParsed.n, 42);
    const depth32 = strictJsonParse("[".repeat(32) + "]".repeat(32));
    assert.ok(Array.isArray(depth32));
  });
});

// ============================================================================
// 3. Mocked GitHub API + Full Worker Integration Tests
// ============================================================================
describe("Worker GitHub shallow scanner & security invariants", () => {
  it("performs public scan, caches result, and makes ONLY 2 GitHub calls on cache hit", async () => {
    const db = createD1TestDb();
    let nowMs = 1_700_000_000_000;
    const mock = createMockGitHubFetch();
    const worker = createHandler({ fetchImpl: mock.fetchImpl, now: () => nowMs });
    const env = createEnv(db);

    const res1 = await worker.fetch(
      new Request("https://api.wisemem.ai/api/scan", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Origin: "https://wisemem.ai",
          "CF-Connecting-IP": "198.51.100.10",
        },
        body: JSON.stringify({ repo: "acme/demo" }),
      }),
      env,
    );

    assert.equal(res1.status, 200);
    assert.equal(res1.headers.get("access-control-allow-origin"), "https://wisemem.ai");
    assert.equal(res1.headers.get("vary"), "Origin");

    const body1 = await res1.json();
    assert.equal(body1.schema, "sim.public_grade.v1");
    assert.equal(body1.github_repo_id, 4242);
    assert.equal(body1.full_name, "acme/demo");
    assert.equal(body1.head_sha, SHA_1);
    assert.equal(body1.scanner_version, SCANNER_VERSION);
    assert.equal(body1.cached, false);
    assert.equal(body1.badge_url, "/api/badge/acme/demo.svg");
    assert.equal(body1.instruction_audit.available, false);
    assert.match(body1.heuristic_disclaimer, /shallow GitHub API/i);

    assert.equal(body1.scan.schema, "sim.scan.v1");
    assert.equal(body1.scan.window.scan_mode, "github_api_shallow");
    assert.equal(body1.scan.window.commits_scanned, 3);
    assert.equal(body1.scan.window.files_inspected_commits, 3);
    assert.equal(body1.scan.window.partial, false);
    assert.deepStrictEqual(body1.scan.window.warnings, []);
    assert.deepStrictEqual(body1.scan.detected_runners, ["vitest", "pytest"]);
    assert.equal(body1.scan.counts.revert_commits, 1);
    assert.equal(body1.scan.counts.fix_commits, 2);
    assert.equal(body1.scan.counts.model_or_prompt_commits, 1);
    assert.equal(body1.scan.counts.hotspot_files_total, 1);
    // package-lock.json must be excluded from hotspots, only src/auth.py qualifies
    assert.equal(body1.scan.hotspots[0].file, "src/auth.py");
    assert.equal(body1.scan.hotspots[0].revert_commits, 1);
    assert.equal(body1.scan.hotspots[0].fix_commits, 2);
    assert.equal(body1.scan.recent_reverts.length, 1);
    assert.equal(body1.scan.recent_reverts[0].sha, SHA_1.slice(0, 10));
    assert.ok(mock.getMaxInFlight() <= 3, "must never exceed concurrency 3");

    // 1 repo + 1 commits + 1 root tree + 2 manifests + 3 commit details = 8 calls
    assert.equal(mock.calls.length, 8);

    // Second request (GET /api/scan/acme/demo) -> CACHE HIT with ONLY 2 GitHub calls!
    const callsBeforeHit = mock.calls.length;
    nowMs += 5_000;
    const res2 = await worker.fetch(
      new Request("https://api.wisemem.ai/api/scan/acme/demo", {
        method: "GET",
        headers: { "CF-Connecting-IP": "198.51.100.10" },
      }),
      env,
    );
    assert.equal(res2.status, 200);
    const body2 = await res2.json();
    assert.equal(body2.cached, true);
    assert.equal(body2.agent_readiness_grade, body1.agent_readiness_grade);
    assert.equal(mock.calls.length - callsBeforeHit, 2, "cache hit must issue ONLY 2 GitHub API calls");
  });

  it("pins head_sha and head_tree_sha BEFORE filtering merge commits", async () => {
    const db = createD1TestDb();
    const MERGE_SHA = makeHexSha(100);
    const MERGE_TREE = makeHexSha(101);
    const CHILD_SHA = makeHexSha(102);
    const CHILD_TREE = makeHexSha(103);

    const mock = createMockGitHubFetch({
      commits: [
        {
          sha: MERGE_SHA,
          parents: [{ sha: CHILD_SHA }, { sha: makeHexSha(104) }],
          commit: {
            message: "Merge pull request #99 from acme/feat",
            tree: { sha: MERGE_TREE },
            committer: { date: "2026-12-21T00:00:00Z" },
          },
        },
        {
          sha: CHILD_SHA,
          parents: [],
          commit: {
            message: "feat: initial clean commit",
            tree: { sha: CHILD_TREE },
            committer: { date: "2026-12-20T00:00:00Z" },
          },
        },
      ],
      tree: {
        truncated: false,
        tree: [{ path: "go.mod", mode: "100644", type: "blob", sha: makeHexSha(200), size: 30 }],
      },
      blobs: {},
      commitDetails: {},
    });

    const worker = createHandler({ fetchImpl: mock.fetchImpl });
    const res = await worker.fetch(
      new Request("https://api.wisemem.ai/api/scan/acme/demo"),
      createEnv(db),
    );
    assert.equal(res.status, 200);
    const body = await res.json();

    assert.equal(body.head_sha, MERGE_SHA, "head_sha must be pinned to commits[0] merge commit");
    assert.equal(body.scan.window.commits_scanned, 1, "merge commit must be excluded from commits_scanned");
    assert.ok(
      mock.calls.some((c) => c.pathWithQuery.includes(`/git/trees/${MERGE_TREE}`)),
      "root tree lookup must use commits[0].commit.tree.sha",
    );
    assert.deepStrictEqual(body.scan.detected_runners, ["go-test"]);
  });

  it("handles empty repositories (409 and 200 []) cleanly with explicit warning", async () => {
    for (const mode of ["409", "empty_array"]) {
      const db = createD1TestDb();
      const mock = createMockGitHubFetch({
        commits: [],
        overrides:
          mode === "409"
            ? {
                "/repos/acme/demo/commits": () =>
                  makeJsonResponse({ message: "Git Repository is empty." }, 409),
              }
            : {},
      });
      const worker = createHandler({ fetchImpl: mock.fetchImpl });
      const res = await worker.fetch(
        new Request("https://api.wisemem.ai/api/scan/acme/demo"),
        createEnv(db),
      );
      assert.equal(res.status, 200);
      const body = await res.json();
      assert.equal(body.head_sha, EMPTY_REPO_HEAD_SHA);
      assert.equal(body.scan.window.commits_scanned, 0);
      assert.equal(body.scan.window.files_inspected_commits, 0);
      assert.equal(body.scan.window.partial, false);
      assert.ok(
        body.scan.window.warnings.includes("Repository has no commits on default branch"),
        `missing empty repo warning in mode=${mode}`,
      );
      assert.equal(body.agent_readiness_grade, "B");
      assert.equal(body.heuristic_score, 85);
      assert.equal(mock.calls.length, 2, "empty repo must not request trees or blobs");
    }
  });

  it("sets partial=true with explicit warnings on truncated tree, 300-file commit, and >12 matching commits", async () => {
    const db = createD1TestDb();
    const commits = [];
    const commitDetails = {};
    for (let i = 1; i <= 15; i += 1) {
      const sha = makeHexSha(500 + i);
      commits.push({
        sha,
        parents: [{ sha: makeHexSha(600 + i) }],
        commit: {
          message: `fix: regression fix #${i}`,
          tree: { sha: TREE_1 },
          committer: { date: "2026-12-20T00:00:00Z" },
        },
      });
      commitDetails[sha] = {
        files:
          i === 1
            ? Array.from({ length: 300 }, (_, k) => ({ filename: `src/f${k}.py` }))
            : [{ filename: "src/f0.py" }],
      };
    }

    const mock = createMockGitHubFetch({
      commits,
      tree: {
        truncated: true,
        tree: [{ path: "pytest.ini", mode: "100644", type: "blob", sha: makeHexSha(700), size: 10 }],
      },
      blobs: {},
      commitDetails,
    });

    const worker = createHandler({ fetchImpl: mock.fetchImpl });
    const res = await worker.fetch(
      new Request("https://api.wisemem.ai/api/scan/acme/demo"),
      createEnv(db),
    );
    assert.equal(res.status, 200);
    const body = await res.json();

    assert.equal(body.scan.window.partial, true);
    assert.equal(body.scan.window.commits_scanned, 15);
    assert.equal(body.scan.window.files_inspected_commits, 12, "must cap detail fetches at 12");
    assert.ok(mock.calls.length <= 18, `expected <= 18 total subrequests, got ${mock.calls.length}`);
    assert.ok(mock.getMaxInFlight() <= 3, `expected max concurrency <= 3, got ${mock.getMaxInFlight()}`);

    const joinedWarnings = body.scan.window.warnings.join(" | ");
    assert.match(joinedWarnings, /truncated/i);
    assert.match(joinedWarnings, /12 of 15/);
    assert.match(joinedWarnings, /300-file/);
  });

  it("sets partial=true on detail fetch error and refuses to poison scan_cache", async () => {
    const db = createD1TestDb();
    const mock = createMockGitHubFetch({
      overrides: {
        [`/repos/acme/demo/commits/${SHA_2}`]: () => makeJsonResponse({ message: "boom" }, 500),
      },
    });
    const worker = createHandler({ fetchImpl: mock.fetchImpl });
    const res = await worker.fetch(
      new Request("https://api.wisemem.ai/api/scan/acme/demo"),
      createEnv(db),
    );
    assert.equal(res.status, 200);
    const body = await res.json();
    assert.equal(body.scan.window.partial, true);
    assert.equal(body.scan.window.files_inspected_commits, 2);
    assert.ok(body.scan.window.warnings.some((w) => w.includes(SHA_2.slice(0, 10))));

    // Transient detail failure must NOT poison immutable scan_cache
    const cached = await getCachedScan(db, {
      githubRepoId: 4242,
      headSha: SHA_1,
      scannerVersion: SCANNER_VERSION,
    });
    assert.equal(cached, null);
  });

  it("never fetches blob for mode 120000 symlink manifests", async () => {
    const db = createD1TestDb();
    const mock = createMockGitHubFetch({
      tree: {
        truncated: false,
        tree: [
          { path: "package.json", mode: "120000", type: "blob", sha: BLOB_PKG, size: 40 },
          { path: "pyproject.toml", mode: "120000", type: "blob", sha: BLOB_PYPROJECT, size: 40 },
          { path: "setup.cfg", mode: "120000", type: "blob", sha: BLOB_SETUP_CFG, size: 40 },
        ],
      },
    });
    const worker = createHandler({ fetchImpl: mock.fetchImpl });
    const res = await worker.fetch(
      new Request("https://api.wisemem.ai/api/scan/acme/demo"),
      createEnv(db),
    );
    assert.equal(res.status, 200);
    const body = await res.json();
    assert.deepStrictEqual(body.scan.detected_runners, []);
    assert.equal(
      mock.calls.filter((c) => c.pathWithQuery.includes("/git/blobs/")).length,
      0,
      "must never fetch symlinked manifests",
    );
  });

  it("refuses upstream HTTP redirects (3xx Response and fetch redirect TypeError)", async () => {
    const db = createD1TestDb();
    const mock301 = createMockGitHubFetch({
      overrides: {
        "/repos/acme/demo": () =>
          new Response("", { status: 301, headers: { Location: "https://evil.example/repo" } }),
      },
    });
    const worker1 = createHandler({ fetchImpl: mock301.fetchImpl });
    const res1 = await worker1.fetch(
      new Request("https://api.wisemem.ai/api/scan/acme/demo", {
        headers: { Origin: "https://wisemem.ai" },
      }),
      createEnv(db),
    );
    assert.equal(res1.status, 502);
    assert.equal(res1.headers.get("vary"), "Origin");
    assert.equal(res1.headers.get("access-control-allow-origin"), "https://wisemem.ai");
    assert.match((await res1.json()).detail, /redirect/i);

    const worker2 = createHandler({
      fetchImpl: async () => {
        throw new TypeError("redirect mode is set to error");
      },
    });
    const res2 = await worker2.fetch(
      new Request("https://api.wisemem.ai/api/scan/acme/demo"),
      createEnv(db),
    );
    assert.equal(res2.status, 502);
    assert.match((await res2.json()).detail, /redirect/i);
  });

  it("distinguishes GitHub rate-limit 403/429 (sets cooldown, preserves cache, never serves stale JSON) from genuine 403/404 (P0 purges cache)", async () => {
    const db = createD1TestDb();
    let nowMs = 1_700_000_000_000;
    const env = createEnv(db);

    // 1. Populate cache while repo is public.
    const initialMock = createMockGitHubFetch();
    const workerInit = createHandler({ fetchImpl: initialMock.fetchImpl, now: () => nowMs });
    const okRes = await workerInit.fetch(
      new Request("https://api.wisemem.ai/api/scan/acme/demo"),
      env,
    );
    assert.equal(okRes.status, 200);
    assert.notEqual(
      await getCachedScan(db, { githubRepoId: 4242, headSha: SHA_1, scannerVersion: SCANNER_VERSION }),
      null,
    );

    // 2. GitHub returns 403 with x-ratelimit-remaining: 0 -> sets cooldown, returns 503, DOES NOT purge cache, DOES NOT serve stale scan JSON!
    nowMs += 1_000;
    const rlMock = createMockGitHubFetch({
      overrides: {
        "/repos/acme/demo": () =>
          makeJsonResponse({ message: "API rate limit exceeded" }, 403, {
            "x-ratelimit-remaining": "0",
            "retry-after": "30",
          }),
      },
    });
    const workerRl = createHandler({ fetchImpl: rlMock.fetchImpl, now: () => nowMs });
    const rlRes = await workerRl.fetch(
      new Request("https://api.wisemem.ai/api/scan/acme/demo", {
        headers: { Origin: "https://wisemem.ai" },
      }),
      env,
    );
    assert.equal(rlRes.status, 503);
    assert.equal(rlRes.headers.get("retry-after"), "30");
    assert.equal(rlRes.headers.get("vary"), "Origin");
    assert.equal(rlRes.headers.get("access-control-allow-origin"), "https://wisemem.ai");

    // Cache MUST remain intact after rate-limiting (not purged)
    assert.notEqual(
      await getCachedScan(db, { githubRepoId: 4242, headSha: SHA_1, scannerVersion: SCANNER_VERSION }),
      null,
    );
    const cd = await getUpstreamCooldown(db, { nowMs });
    assert.equal(cd.active, true);

    // Subsequent /api/scan during active cooldown MUST short-circuit 503 (0 GitHub calls, NEVER stale JSON)
    const callsDuringCooldown = rlMock.calls.length;
    const cdRes = await workerRl.fetch(
      new Request("https://api.wisemem.ai/api/scan/acme/demo"),
      env,
    );
    assert.equal(cdRes.status, 503);
    assert.equal(rlMock.calls.length, callsDuringCooldown, "cooldown must short-circuit GitHub calls");

    // Badge during cooldown (after fresh TTL expired) serves bounded stale aggregate grade letter only!
    nowMs += 10_000; // still inside 30s cooldown; test with short badge TTL=5s so fresh check falls through to cooldown
    const badgeCooldownRes = await workerRl.fetch(
      new Request("https://api.wisemem.ai/api/badge/acme/demo.svg"),
      createEnv(db, { BADGE_CACHE_TTL_SECONDS: "5" }),
    );
    assert.equal(badgeCooldownRes.status, 200);
    const badgeSvg = await badgeCooldownRes.text();
    assert.match(badgeSvg, /Grade [ABCDF]/);

    // 3. Advance past cooldown; GitHub now returns private: false, visibility: "internal" -> P0 MUST purge cache!
    nowMs += 60_000;
    const internalMock = createMockGitHubFetch({
      repoMeta: {
        id: 4242,
        full_name: "acme/demo",
        private: false,
        visibility: "internal",
        default_branch: "main",
      },
    });
    const workerInternal = createHandler({ fetchImpl: internalMock.fetchImpl, now: () => nowMs });
    const privRes = await workerInternal.fetch(
      new Request("https://api.wisemem.ai/api/scan/acme/demo"),
      env,
    );
    assert.equal(privRes.status, 403);
    assert.equal(
      await getCachedScan(db, { githubRepoId: 4242, headSha: SHA_1, scannerVersion: SCANNER_VERSION }),
      null,
      "P0: scan_cache must be purged on internal/private repo",
    );
    assert.equal(
      await getLatestRepo(db, { fullNameLower: "acme/demo", scannerVersion: SCANNER_VERSION }),
      null,
      "P0: repo_latest must be purged on internal/private repo",
    );

    // 4. Advance clock past the invalidation timestamp, re-populate cache, then test genuine 404 (no github_repo_id returned by GitHub) -> P0 purges cache by full_name!
    nowMs += 1000;
    const okRes2 = await workerInit.fetch(
      new Request("https://api.wisemem.ai/api/scan/acme/demo"),
      env,
    );
    assert.equal(okRes2.status, 200);

    const notFoundMock = createMockGitHubFetch({
      overrides: {
        "/repos/acme/demo": () => makeJsonResponse({ message: "Not Found" }, 404),
      },
    });
    const worker404 = createHandler({ fetchImpl: notFoundMock.fetchImpl, now: () => nowMs + 1000 });
    const nfRes = await worker404.fetch(
      new Request("https://api.wisemem.ai/api/scan/acme/demo"),
      env,
    );
    assert.equal(nfRes.status, 404);
    assert.equal(
      await getCachedScan(db, { githubRepoId: 4242, headSha: SHA_1, scannerVersion: SCANNER_VERSION }),
      null,
      "P0: scan_cache must be purged on confirmed 404",
    );
    assert.equal(
      await getLatestRepo(db, { fullNameLower: "acme/demo", scannerVersion: SCANNER_VERSION }),
      null,
      "P0: repo_latest must be purged on confirmed 404",
    );
  });

  it("caps oversized manifests at 256 KiB, enforces cumulative byte cap, handles 429 & non-rate-limit 403, and forwards optional GITHUB_TOKEN", async () => {
    const db = createD1TestDb();
    let nowMs = 1_700_000_000_000;

    // 1. Oversized manifest (> 256 KiB) is truncated at 256 KiB with warning, and Authorization header is sent when GITHUB_TOKEN is set
    let cancelledOversized = false;
    const oversizedStream = new ReadableStream({
      start(controller) {
        const prefix = new TextEncoder().encode('{"devDependencies":{"vitest":"1.0"},"pad":"');
        controller.enqueue(prefix);
        const chunk = new Uint8Array(64 * 1024).fill(0x61);
        for (let i = 0; i < 6; i += 1) controller.enqueue(chunk);
        controller.close();
      },
      cancel() {
        cancelledOversized = true;
      },
    });
    const mockOversized = createMockGitHubFetch({
      tree: {
        truncated: false,
        tree: [
          { path: "package.json", mode: "100644", type: "blob", sha: BLOB_PKG, size: 400_000 },
        ],
      },
      overrides: {
        [`/repos/acme/demo/git/blobs/${BLOB_PKG}`]: () =>
          new Response(oversizedStream, { status: 200 }),
      },
    });
    const worker1 = createHandler({ fetchImpl: mockOversized.fetchImpl, now: () => nowMs });
    const res1 = await worker1.fetch(
      new Request("https://api.wisemem.ai/api/scan", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ owner: "acme", repo: "demo" }),
      }),
      createEnv(db, { GITHUB_TOKEN: "ghp_test_token_123" }),
    );
    assert.equal(res1.status, 200);
    const body1 = await res1.json();
    assert.equal(cancelledOversized, true, "oversized manifest stream must be cancelled at 256 KiB");
    assert.equal(body1.scan.window.partial, true);
    assert.ok(body1.scan.window.warnings.some((w) => w.includes("256 KiB")));
    assert.equal(mockOversized.calls[0].headers.Authorization, "Bearer ghp_test_token_123");

    // 2. Cumulative byte cap exceeded on repo metadata cancels body and returns 502
    let cancelledBudget = false;
    const hugeMetaStream = new ReadableStream({
      start(controller) {
        controller.enqueue(new Uint8Array(64 * 1024).fill(0x7b));
        controller.enqueue(new Uint8Array(64 * 1024).fill(0x7b));
        controller.close();
      },
      cancel() {
        cancelledBudget = true;
      },
    });
    const workerBudget = createHandler({
      fetchImpl: async () => new Response(hugeMetaStream, { status: 200 }),
      maxTotalBytes: 32 * 1024,
      now: () => nowMs,
    });
    const budgetRes = await workerBudget.fetch(
      new Request("https://api.wisemem.ai/api/scan/acme/demo"),
      createEnv(createD1TestDb()),
    );
    assert.equal(budgetRes.status, 502);
    assert.equal(cancelledBudget, true);

    // 3. HTTP 429 sets cooldown without purging cache; genuine non-rate-limit 403 purges cache
    const db2 = createD1TestDb();
    await putCachedScan(db2, {
      githubRepoId: 4242,
      headSha: SHA_1,
      scannerVersion: SCANNER_VERSION,
      fullName: "acme/demo",
      grade: "A",
      report: { agent_readiness_grade: "A" },
      nowMs,
    });
    await upsertLatestRepo(db2, {
      fullNameLower: "acme/demo",
      scannerVersion: SCANNER_VERSION,
      githubRepoId: 4242,
      headSha: SHA_1,
      grade: "A",
      nowMs,
      expectedGeneration: 0,
    });

    const mock429 = createMockGitHubFetch({
      overrides: {
        "/repos/acme/demo": () =>
          makeJsonResponse({ message: "Too Many Requests" }, 429, { "retry-after": "20" }),
      },
    });
    const w429 = createHandler({ fetchImpl: mock429.fetchImpl, now: () => nowMs });
    const r429 = await w429.fetch(
      new Request("https://api.wisemem.ai/api/scan/acme/demo"),
      createEnv(db2),
    );
    assert.equal(r429.status, 503);
    assert.equal(r429.headers.get("retry-after"), "20");
    assert.notEqual(
      await getCachedScan(db2, { githubRepoId: 4242, headSha: SHA_1, scannerVersion: SCANNER_VERSION }),
      null,
      "429 rate-limit must preserve scan_cache",
    );

    // Bounded stale badge beyond 24h returns unscanned + no-store during cooldown
    const past24h = nowMs + 25 * 60 * 60 * 1000;
    await setUpstreamCooldown(db2, {
      cooldownUntilMs: past24h + 60_000,
      reason: "rate limit",
      nowMs: past24h,
    });
    const wOldBadge = createHandler({ fetchImpl: mock429.fetchImpl, now: () => past24h });
    const oldBadgeRes = await wOldBadge.fetch(
      new Request("https://api.wisemem.ai/api/badge/acme/demo.svg"),
      createEnv(db2),
    );
    assert.equal(oldBadgeRes.status, 200);
    assert.equal(oldBadgeRes.headers.get("cache-control"), "no-store");
    assert.ok((await oldBadgeRes.text()).includes("unscanned"));

    // Genuine non-rate-limit 403 (after cooldown expires) purges cache
    const afterCooldown = past24h + 120_000;
    const mock403Denied = createMockGitHubFetch({
      overrides: {
        "/repos/acme/demo": () =>
          makeJsonResponse({ message: "Repository access blocked" }, 403, {
            "x-ratelimit-remaining": "4999",
          }),
      },
    });
    const w403 = createHandler({ fetchImpl: mock403Denied.fetchImpl, now: () => afterCooldown });
    const r403 = await w403.fetch(
      new Request("https://api.wisemem.ai/api/scan/acme/demo"),
      createEnv(db2),
    );
    assert.equal(r403.status, 403);
    assert.equal(
      await getCachedScan(db2, { githubRepoId: 4242, headSha: SHA_1, scannerVersion: SCANNER_VERSION }),
      null,
      "genuine 403 must purge scan_cache",
    );
    assert.equal(
      await getLatestRepo(db2, { fullNameLower: "acme/demo", scannerVersion: SCANNER_VERSION }),
      null,
      "genuine 403 must purge repo_latest",
    );
  });
});

// ============================================================================
// 4. Real SQLite D1 Cache, Leases, Generation CAS, Badge Zero-Write, Rate Limit
// ============================================================================
describe("D1 SQLite storage invariants (migrations/0001_initial.sql)", () => {
  it("prevents stale overwrite via generation CAS and isolates scanner_version", async () => {
    const db = createD1TestDb();

    // Initial write -> generation 1
    const r1 = await upsertLatestRepo(db, {
      fullNameLower: "acme/demo",
      scannerVersion: SCANNER_VERSION,
      githubRepoId: 4242,
      headSha: SHA_1,
      grade: "B",
      nowMs: 1000,
      expectedGeneration: 0,
    });
    assert.equal(r1.updated, true);

    // Concurrent newer scan advances generation 1 -> 2 with SHA_2
    const r2 = await upsertLatestRepo(db, {
      fullNameLower: "acme/demo",
      scannerVersion: SCANNER_VERSION,
      githubRepoId: 4242,
      headSha: SHA_2,
      grade: "A",
      nowMs: 2000,
      expectedGeneration: 1,
    });
    assert.equal(r2.updated, true);

    // Slower older scan holding expectedGeneration=1 and SHA_1 (nowMs 1500 < 2000) MUST NOT overwrite SHA_2!
    const stale = await upsertLatestRepo(db, {
      fullNameLower: "acme/demo",
      scannerVersion: SCANNER_VERSION,
      githubRepoId: 4242,
      headSha: SHA_1,
      grade: "F",
      nowMs: 1500,
      expectedGeneration: 1,
    });
    assert.equal(stale.updated, false);

    let latest = await getLatestRepo(db, {
      fullNameLower: "acme/demo",
      scannerVersion: SCANNER_VERSION,
    });
    assert.equal(latest.head_sha, SHA_2);
    assert.equal(latest.grade, "A");
    assert.equal(latest.generation, 2);

    // Strictly newer scan (nowMs 2500 > 2000) that raced on the same expectedGeneration=1 MUST retry CAS and WIN!
    const newerRace = await upsertLatestRepo(db, {
      fullNameLower: "acme/demo",
      scannerVersion: SCANNER_VERSION,
      githubRepoId: 4242,
      headSha: SHA_3,
      grade: "C",
      nowMs: 2500,
      expectedGeneration: 1,
    });
    assert.equal(newerRace.updated, true);

    latest = await getLatestRepo(db, {
      fullNameLower: "acme/demo",
      scannerVersion: SCANNER_VERSION,
    });
    assert.equal(latest.head_sha, SHA_3);
    assert.equal(latest.grade, "C");
    assert.equal(latest.generation, 3);

    // Scanner version isolation
    await putCachedScan(db, {
      githubRepoId: 4242,
      headSha: SHA_1,
      scannerVersion: "other.version.v0",
      fullName: "acme/demo",
      grade: "F",
      report: { agent_readiness_grade: "F" },
      nowMs: 1000,
    });
    assert.equal(
      await getCachedScan(db, {
        githubRepoId: 4242,
        headSha: SHA_1,
        scannerVersion: SCANNER_VERSION,
      }),
      null,
    );
  });

  it("enforces cross-isolate leases, expiry takeover, and token-checked release", async () => {
    const db = createD1TestDb();
    const key = `4242:${SHA_1}:${SCANNER_VERSION}`;

    const a = await acquireLease(db, { repoKey: key, leaseToken: "tok-a", nowMs: 1000, ttlMs: 20_000 });
    assert.equal(a.acquired, true);

    // Second isolate cannot acquire active lease
    const b = await acquireLease(db, { repoKey: key, leaseToken: "tok-b", nowMs: 5000, ttlMs: 20_000 });
    assert.equal(b.acquired, false);

    // Wrong token cannot release active lease
    await releaseLease(db, { repoKey: key, leaseToken: "tok-b" });
    const c = await acquireLease(db, { repoKey: key, leaseToken: "tok-c", nowMs: 6000, ttlMs: 20_000 });
    assert.equal(c.acquired, false);

    // After expiry, new isolate takes over cleanly
    const d = await acquireLease(db, { repoKey: key, leaseToken: "tok-d", nowMs: 25_000, ttlMs: 20_000 });
    assert.equal(d.acquired, true);

    // Correct token releases cleanly
    await releaseLease(db, { repoKey: key, leaseToken: "tok-d" });
    const e = await acquireLease(db, { repoKey: key, leaseToken: "tok-e", nowMs: 26_000, ttlMs: 20_000 });
    assert.equal(e.acquired, true);
  });

  it("serves waiter from cache when concurrent lease holder populates scan_cache", async () => {
    const db = createD1TestDb();
    const nowMs = 1_700_000_000_000;
    const leaseKey = `4242:${SHA_1}:${SCANNER_VERSION}`;

    // Pre-hold lease as another isolate
    await acquireLease(db, { repoKey: leaseKey, leaseToken: "holder", nowMs, ttlMs: 20_000 });

    const mock = createMockGitHubFetch();
    let sleepCalls = 0;
    const worker = createHandler({
      fetchImpl: mock.fetchImpl,
      now: () => nowMs,
      leasePollAttempts: 3,
      leasePollDelayMs: 1,
      sleep: async () => {
        sleepCalls += 1;
        if (sleepCalls === 1) {
          // Simulate winner completing scan & populating cache
          await putCachedScan(db, {
            githubRepoId: 4242,
            headSha: SHA_1,
            scannerVersion: SCANNER_VERSION,
            fullName: "acme/demo",
            grade: "A",
            report: {
              schema: "sim.public_grade.v1",
              github_repo_id: 4242,
              full_name: "acme/demo",
              head_sha: SHA_1,
              scanner_version: SCANNER_VERSION,
              cached: false,
              agent_readiness_grade: "A",
              heuristic_score: 95,
            },
            nowMs,
          });
        }
      },
    });

    const res = await worker.fetch(
      new Request("https://api.wisemem.ai/api/scan/acme/demo"),
      createEnv(db),
    );
    assert.equal(res.status, 200);
    const body = await res.json();
    assert.equal(body.cached, true);
    assert.equal(body.agent_readiness_grade, "A");
    assert.equal(mock.calls.length, 2, "waiter must not issue duplicate Steps 3-5 GitHub calls");
  });

  it("performs ZERO D1 writes and ZERO GitHub calls on fresh badge hit, and never caches unscanned", async () => {
    const db = createD1TestDb();
    let nowMs = 1_700_000_000_000;
    const mock = createMockGitHubFetch();
    const worker = createHandler({ fetchImpl: mock.fetchImpl, now: () => nowMs });
    const env = createEnv(db);

    // Populate via scan first
    const scanRes = await worker.fetch(
      new Request("https://api.wisemem.ai/api/scan/acme/demo"),
      env,
    );
    assert.equal(scanRes.status, 200);
    const expectedGrade = (await scanRes.json()).agent_readiness_grade;

    // Reset D1 stats & GitHub call log, advance 60s (< 300s TTL)
    db.resetStats();
    const ghCountBefore = mock.calls.length;
    nowMs += 60_000;

    // Originless badge request (GitHub README embed)
    const badgeRes = await worker.fetch(
      new Request("https://api.wisemem.ai/api/badge/acme/demo.svg"),
      env,
    );
    assert.equal(badgeRes.status, 200);
    assert.equal(badgeRes.headers.get("content-type"), "image/svg+xml; charset=utf-8");
    assert.equal(badgeRes.headers.get("x-content-type-options"), "nosniff");
    assert.equal(badgeRes.headers.get("content-security-policy"), "default-src 'none'; sandbox");
    assert.equal(badgeRes.headers.get("cache-control"), "public, max-age=240");
    assert.equal(badgeRes.headers.get("vary"), "Origin");
    assert.equal(badgeRes.headers.get("access-control-allow-origin"), null);
    assert.ok((await badgeRes.text()).includes(`Grade ${expectedGrade}`));

    assert.equal(db.stats.writes, 0, "fresh badge hit MUST perform 0 D1 writes");
    assert.equal(mock.calls.length, ghCountBefore, "fresh badge hit MUST perform 0 GitHub calls");

    // Unscanned badge on 404 repo MUST return Cache-Control: no-store AND purge cache!
    nowMs += 400_000; // exceed 300s TTL
    const nfMock = createMockGitHubFetch({
      overrides: {
        "/repos/acme/demo": () => makeJsonResponse({ message: "Not Found" }, 404),
      },
    });
    const workerNf = createHandler({ fetchImpl: nfMock.fetchImpl, now: () => nowMs });
    const nfBadge = await workerNf.fetch(
      new Request("https://api.wisemem.ai/api/badge/acme/demo.svg"),
      env,
    );
    assert.equal(nfBadge.status, 200);
    assert.equal(nfBadge.headers.get("cache-control"), "no-store");
    assert.ok((await nfBadge.text()).includes("unscanned"));
    assert.equal(
      await getLatestRepo(db, { fullNameLower: "acme/demo", scannerVersion: SCANNER_VERSION }),
      null,
      "confirmed 404 badge must invalidate repo_latest",
    );
    assert.equal(
      await getCachedScan(db, { githubRepoId: 4242, headSha: SHA_1, scannerVersion: SCANNER_VERSION }),
      null,
      "confirmed 404 badge must invalidate scan_cache",
    );

    // Uncached repo during transient 502 MUST return unscanned with Cache-Control: no-store (never cached 5m!)
    const errMock = createMockGitHubFetch({
      overrides: {
        "/repos/acme/demo": () => makeJsonResponse({ message: "Bad Gateway" }, 502),
      },
    });
    const workerErr = createHandler({ fetchImpl: errMock.fetchImpl, now: () => nowMs });
    const errBadge = await workerErr.fetch(
      new Request("https://api.wisemem.ai/api/badge/acme/demo.svg"),
      env,
    );
    assert.equal(errBadge.status, 200);
    assert.equal(errBadge.headers.get("cache-control"), "no-store");
    assert.ok((await errBadge.text()).includes("unscanned"));
  });

  it("enforces two-bucket weighted sliding-window rate limit using hashed client IPs", async () => {
    const db = createD1TestDb();
    const rawIp = "203.0.113.77";
    const clientHash = await hashClientIp(rawIp, "test-salt");
    assert.equal(clientHash.length, 64);
    assert.ok(!clientHash.includes(rawIp));

    const t0 = 600_000; // exact start of bucket 10
    for (let i = 0; i < 3; i += 1) {
      const r = await checkRateLimit(db, { clientHash, limitPerMinute: 3, nowMs: t0 + i * 100 });
      assert.equal(r.allowed, true);
    }
    const denied = await checkRateLimit(db, { clientHash, limitPerMinute: 3, nowMs: t0 + 1000 });
    assert.equal(denied.allowed, false);
    assert.ok(denied.retryAfterSeconds >= 1 && denied.retryAfterSeconds <= 60);

    // Halfway into next bucket (weight 0.5 * 3 = 1.5), 1 more request allowed, 2nd denied
    const halfNext = t0 + 60_000 + 30_000;
    assert.equal((await checkRateLimit(db, { clientHash, limitPerMinute: 3, nowMs: halfNext })).allowed, true);
    assert.equal((await checkRateLimit(db, { clientHash, limitPerMinute: 3, nowMs: halfNext + 1 })).allowed, false);

    // Confirm raw IP is never persisted in rate_limits
    const rows = db.sqlite.prepare("SELECT client_hash FROM rate_limits").all();
    assert.ok(rows.length > 0);
    for (const row of rows) {
      assert.equal(row.client_hash, clientHash);
    }
  });

  it("prunes scan_cache rows beyond maxRows retention bound", async () => {
    const db = createD1TestDb();
    for (let i = 1; i <= 5; i += 1) {
      await putCachedScan(db, {
        githubRepoId: i,
        headSha: makeHexSha(i),
        scannerVersion: SCANNER_VERSION,
        fullName: `org/repo${i}`,
        grade: "A",
        report: { id: i },
        nowMs: 1000 * i,
        maxRows: 3,
      });
    }
    const countRow = db.sqlite.prepare("SELECT COUNT(*) AS n FROM scan_cache").get();
    assert.equal(countRow.n, 3);
    // Most recent 3 (ids 3, 4, 5) remain
    assert.equal(
      await getCachedScan(db, { githubRepoId: 1, headSha: makeHexSha(1), scannerVersion: SCANNER_VERSION }),
      null,
    );
    assert.notEqual(
      await getCachedScan(db, { githubRepoId: 5, headSha: makeHexSha(5), scannerVersion: SCANNER_VERSION }),
      null,
    );
  });
});

// ============================================================================
// 5. CORS, Security Headers, Reserved 501, Healthz, and Error Parity
// ============================================================================
describe("Routes, CORS allowlist, Vary: Origin, and global error handling", () => {
  it("handles OPTIONS preflight (204 allowed, 403 disallowed/missing) with Vary: Origin", async () => {
    const worker = createHandler();
    const env = createEnv(createD1TestDb());

    for (const allowedOrigin of ["https://wisemem.ai", "https://wisemem.pages.dev"]) {
      const ok = await worker.fetch(
        new Request("https://api.wisemem.ai/api/scan", {
          method: "OPTIONS",
          headers: { Origin: allowedOrigin },
        }),
        env,
      );
      assert.equal(ok.status, 204);
      assert.equal(ok.headers.get("access-control-allow-origin"), allowedOrigin);
      assert.equal(ok.headers.get("access-control-allow-methods"), "GET, POST, OPTIONS");
      assert.equal(ok.headers.get("access-control-allow-headers"), "Content-Type");
      assert.equal(ok.headers.get("vary"), "Origin");
    }

    for (const badHeaders of [{ Origin: "https://evil.example" }, {}]) {
      const bad = await worker.fetch(
        new Request("https://api.wisemem.ai/api/scan", {
          method: "OPTIONS",
          headers: badHeaders,
        }),
        env,
      );
      assert.equal(bad.status, 403);
      assert.equal(bad.headers.get("access-control-allow-origin"), null);
      assert.equal(bad.headers.get("vary"), "Origin");
      assert.ok((await bad.json()).detail);
    }
  });

  it("preserves Vary: Origin and strict CORS on 200, 400, 403, 404, 413, 429, 500, 501, 502, 503", async () => {
    const db = createD1TestDb();
    const env = createEnv(db, { RATE_LIMIT_PER_MINUTE: "2" });
    const mock = createMockGitHubFetch();
    const worker = createHandler({ fetchImpl: mock.fetchImpl, now: () => 1_700_000_000_000 });
    const originHeaders = { Origin: "https://wisemem.ai" };

    // 200 /healthz
    const r200 = await worker.fetch(
      new Request("https://api.wisemem.ai/healthz", { headers: originHeaders }),
      env,
    );
    assert.equal(r200.status, 200);
    assert.equal(r200.headers.get("vary"), "Origin");
    assert.equal(r200.headers.get("access-control-allow-origin"), "https://wisemem.ai");
    assert.deepStrictEqual(await r200.json(), {
      status: "ok",
      service: "wisemem-grader-api",
      scanner_version: SCANNER_VERSION,
      version: "1.1.0",
    });

    // 400 duplicate JSON key
    const r400 = await worker.fetch(
      new Request("https://api.wisemem.ai/api/scan", {
        method: "POST",
        headers: { ...originHeaders, "Content-Type": "application/json" },
        body: '{"repo":"a/b","repo":"c/d"}',
      }),
      env,
    );
    assert.equal(r400.status, 400);
    assert.equal(r400.headers.get("vary"), "Origin");
    assert.equal(r400.headers.get("access-control-allow-origin"), "https://wisemem.ai");

    // 413 oversized POST
    const r413 = await worker.fetch(
      new Request("https://api.wisemem.ai/api/scan", {
        method: "POST",
        headers: { ...originHeaders, "Content-Type": "application/json" },
        body: "x".repeat(MAX_SCAN_REQUEST_BYTES + 10),
      }),
      env,
    );
    assert.equal(r413.status, 413);
    assert.equal(r413.headers.get("vary"), "Origin");
    assert.equal(r413.headers.get("access-control-allow-origin"), "https://wisemem.ai");

    // 404 unknown route
    const r404 = await worker.fetch(
      new Request("https://api.wisemem.ai/does-not-exist", { headers: originHeaders }),
      env,
    );
    assert.equal(r404.status, 404);
    assert.deepStrictEqual(await r404.json(), { detail: "not found" });
    assert.equal(r404.headers.get("vary"), "Origin");
    assert.equal(r404.headers.get("access-control-allow-origin"), "https://wisemem.ai");

    // 501 reserved Cloud Pro/Team routes
    for (const p of ["/v1/attempts", "/api/orgs/acme", "/mcp", "/webhooks/github"]) {
      const r501 = await worker.fetch(
        new Request(`https://api.wisemem.ai${p}`, { headers: originHeaders }),
        env,
      );
      assert.equal(r501.status, 501, `expected 501 for ${p}`);
      assert.equal(r501.headers.get("vary"), "Origin");
      assert.equal(r501.headers.get("access-control-allow-origin"), "https://wisemem.ai");
      assert.match((await r501.json()).detail, /cloud\//i);
    }

    // 429 rate limit on 3rd scan request (limit=2)
    const rlHeaders = { ...originHeaders, "CF-Connecting-IP": "198.51.100.99" };
    assert.equal(
      (await worker.fetch(new Request("https://api.wisemem.ai/api/scan/acme/demo", { headers: rlHeaders }), env)).status,
      200,
    );
    assert.equal(
      (await worker.fetch(new Request("https://api.wisemem.ai/api/scan/acme/demo", { headers: rlHeaders }), env)).status,
      200,
    );
    const r429 = await worker.fetch(
      new Request("https://api.wisemem.ai/api/scan/acme/demo", { headers: rlHeaders }),
      env,
    );
    assert.equal(r429.status, 429);
    assert.equal(r429.headers.get("vary"), "Origin");
    assert.equal(r429.headers.get("access-control-allow-origin"), "https://wisemem.ai");
    assert.ok(r429.headers.get("retry-after"));

    // 500 unexpected DB exception still preserves {detail}, Vary: Origin, and CORS
    const brokenDb = {
      prepare() {
        throw new Error("simulated D1 crash");
      },
    };
    const r500 = await worker.fetch(
      new Request("https://api.wisemem.ai/api/scan/acme/demo", { headers: originHeaders }),
      createEnv(brokenDb),
    );
    assert.equal(r500.status, 500);
    assert.deepStrictEqual(await r500.json(), { detail: "internal server error" });
    assert.equal(r500.headers.get("vary"), "Origin");
    assert.equal(r500.headers.get("access-control-allow-origin"), "https://wisemem.ai");

    // Disallowed origin NEVER receives Access-Control-Allow-Origin
    const rBadOrigin = await worker.fetch(
      new Request("https://api.wisemem.ai/healthz", {
        headers: { Origin: "https://evil.example" },
      }),
      env,
    );
    assert.equal(rBadOrigin.status, 200);
    assert.equal(rBadOrigin.headers.get("vary"), "Origin");
    assert.equal(rBadOrigin.headers.get("access-control-allow-origin"), null);
  });
});

// ============================================================================
// 6. Codex Review Regression Suite (Findings #1-#7, #9-#15)
// ============================================================================
describe("Codex review regressions (P0/P1/P2)", () => {
  it("P0-1: rejects metadata missing visibility or non-public visibility without serving cached JSON", async () => {
    const db = createD1TestDb();
    const env = createEnv(db);
    const seedMock = createMockGitHubFetch();
    const workerSeed = createHandler({ fetchImpl: seedMock.fetchImpl, now: () => 1_000_000 });
    const seeded = await workerSeed.fetch(new Request("https://api.wisemem.ai/api/scan/acme/demo"), env);
    assert.equal(seeded.status, 200);

    for (const metaPayload of [
      { id: 4242, full_name: "acme/demo", private: false, default_branch: "main" }, // missing visibility
      { id: 4242, full_name: "acme/demo", private: false, visibility: "internal", default_branch: "main" },
    ]) {
      // Re-seed cache first so each probe proves cached JSON is NEVER served
      await putCachedScan(db, {
        githubRepoId: 4242,
        headSha: SHA_1,
        scannerVersion: SCANNER_VERSION,
        fullName: "acme/demo",
        grade: "A",
        report: { agent_readiness_grade: "A", scan: { hotspots: [{ file: "secret.py" }] } },
        nowMs: 1_000_000,
      });
      const mock = createMockGitHubFetch({
        overrides: {
          "/repos/acme/demo": () => makeJsonResponse(metaPayload, 200),
        },
      });
      const w = createHandler({ fetchImpl: mock.fetchImpl, now: () => 1_005_000 });
      const res = await w.fetch(new Request("https://api.wisemem.ai/api/scan/acme/demo"), env);
      assert.equal(res.status, 403);
      assert.equal(
        await getCachedScan(db, { githubRepoId: 4242, headSha: SHA_1, scannerVersion: SCANNER_VERSION }),
        null,
        "non-public / missing-visibility response must purge cache",
      );
    }
  });

  it("P0-2: in-flight scan CANNOT resurrect a purged private repository across repo_fences", async () => {
    const db = createD1TestDb();
    const env = createEnv(db);
    let releaseDetail;
    const detailGate = new Promise((r) => { releaseDetail = r; });
    let detailStarted;
    const detailEntered = new Promise((r) => { detailStarted = r; });

    const baseMock = createMockGitHubFetch();
    const fetchA = async (url, init) => {
      if (String(url).includes("/commits/")) {
        const u = new URL(String(url));
        if (!u.searchParams.has("per_page")) {
          detailStarted();
          await detailGate;
        }
      }
      return baseMock.fetchImpl(url, init);
    };
    const workerA = createHandler({ fetchImpl: fetchA, now: () => 1_000_000 });
    const scanAPromise = workerA.fetch(new Request("https://api.wisemem.ai/api/scan/acme/demo"), env);

    await detailEntered;

    // Concurrent request discovers repo went private -> 403 + purges cache + bumps repo_fences!
    const privMock = createMockGitHubFetch({
      overrides: {
        "/repos/acme/demo": () =>
          makeJsonResponse({ id: 4242, full_name: "acme/demo", private: true, visibility: "private", default_branch: "main" }, 200),
      },
    });
    const workerB = createHandler({ fetchImpl: privMock.fetchImpl, now: () => 1_001_000 });
    const resB = await workerB.fetch(new Request("https://api.wisemem.ai/api/scan/acme/demo"), env);
    assert.equal(resB.status, 403);

    releaseDetail();
    const resA = await scanAPromise;
    assert.equal(resA.status, 403, "fenced in-flight scan must NOT return HTTP 200 full JSON");
    assert.equal(
      await getCachedScan(db, { githubRepoId: 4242, headSha: SHA_1, scannerVersion: SCANNER_VERSION }),
      null,
      "fenced in-flight scan must NOT resurrect scan_cache",
    );
    assert.equal(
      await getLatestRepo(db, { fullNameLower: "acme/demo", scannerVersion: SCANNER_VERSION }),
      null,
      "fenced in-flight scan must NOT resurrect repo_latest",
    );
  });

  it("P1-3: invalidates moved slug on 301 and reconciles transferred canonical name on cache hit", async () => {
    const db = createD1TestDb();
    const env = createEnv(db);
    let nowMs = 1_000_000;

    // Seed under oldowner/oldrepo
    const oldMock = createMockGitHubFetch({
      owner: "oldowner",
      repo: "oldrepo",
      repoMeta: { id: 7777, full_name: "oldowner/oldrepo", private: false, visibility: "public", default_branch: "main" },
    });
    const wOld = createHandler({ fetchImpl: oldMock.fetchImpl, now: () => nowMs });
    const rOld = await wOld.fetch(new Request("https://api.wisemem.ai/api/scan/oldowner/oldrepo"), env);
    assert.equal(rOld.status, 200);

    // Request old slug after 301 transfer -> must return unscanned badge + delete old slug pointer!
    nowMs += 400_000;
    const movedMock = createMockGitHubFetch({
      owner: "oldowner",
      repo: "oldrepo",
      overrides: {
        "/repos/oldowner/oldrepo": () =>
          new Response(null, { status: 301, headers: { Location: "https://api.github.com/repositories/7777" } }),
      },
    });
    const wMoved = createHandler({ fetchImpl: movedMock.fetchImpl, now: () => nowMs });
    const bMoved = await wMoved.fetch(new Request("https://api.wisemem.ai/api/badge/oldowner/oldrepo.svg"), env);
    assert.equal(bMoved.status, 200);
    assert.equal(bMoved.headers.get("cache-control"), "no-store");
    assert.ok((await bMoved.text()).includes("unscanned"));
    assert.equal(
      await getLatestRepo(db, { fullNameLower: "oldowner/oldrepo", scannerVersion: SCANNER_VERSION }),
      null,
    );

    // Re-seed oldowner/oldrepo in repo_latest and scan under newowner/newrepo -> reconciles full_name & deletes old latest!
    await putCachedScan(db, {
      githubRepoId: 7777,
      headSha: SHA_1,
      scannerVersion: SCANNER_VERSION,
      fullName: "oldowner/oldrepo",
      grade: "A",
      report: {
        schema: "sim.public_grade.v1",
        github_repo_id: 7777,
        full_name: "oldowner/oldrepo",
        head_sha: SHA_1,
        scanner_version: SCANNER_VERSION,
        agent_readiness_grade: "A",
        badge_url: "/api/badge/oldowner/oldrepo.svg",
        scan: { repo: "oldrepo", window: { scan_mode: "github_api_shallow" }, counts: {}, detected_runners: [], hotspots: [], recent_reverts: [], next_steps: [] },
      },
      nowMs,
    });
    await upsertLatestRepo(db, {
      fullNameLower: "oldowner/oldrepo",
      scannerVersion: SCANNER_VERSION,
      githubRepoId: 7777,
      headSha: SHA_1,
      grade: "A",
      nowMs,
    });
    const newMock = createMockGitHubFetch({
      owner: "newowner",
      repo: "newrepo",
      repoMeta: { id: 7777, full_name: "newowner/newrepo", private: false, visibility: "public", default_branch: "main" },
    });
    const wNew = createHandler({ fetchImpl: newMock.fetchImpl, now: () => nowMs + 1000 });
    const rNew = await wNew.fetch(new Request("https://api.wisemem.ai/api/scan/newowner/newrepo"), env);
    assert.equal(rNew.status, 200);
    const bodyNew = await rNew.json();
    assert.equal(bodyNew.full_name, "newowner/newrepo");
    assert.equal(bodyNew.badge_url, "/api/badge/newowner/newrepo.svg");
    assert.equal(bodyNew.scan.repo, "newrepo");
    assert.equal(
      await getLatestRepo(db, { fullNameLower: "oldowner/oldrepo", scannerVersion: SCANNER_VERSION }),
      null,
    );
  });

  it("P1-4: never falls back to stale badge on HTTP 401 or when D1 purge fails after 403", async () => {
    const db = createD1TestDb();
    const env = createEnv(db);
    let nowMs = 1_000_000;
    const seedMock = createMockGitHubFetch();
    const wSeed = createHandler({ fetchImpl: seedMock.fetchImpl, now: () => nowMs });
    assert.equal((await wSeed.fetch(new Request("https://api.wisemem.ai/api/scan/acme/demo"), env)).status, 200);

    // HTTP 401 after TTL expiry -> unscanned + no-store
    nowMs += 400_000;
    const authFailMock = createMockGitHubFetch({
      overrides: { "/repos/acme/demo": () => makeJsonResponse({ message: "Bad credentials" }, 401) },
    });
    const w401 = createHandler({ fetchImpl: authFailMock.fetchImpl, now: () => nowMs });
    const b401 = await w401.fetch(new Request("https://api.wisemem.ai/api/badge/acme/demo.svg"), env);
    assert.equal(b401.headers.get("cache-control"), "no-store");
    assert.ok((await b401.text()).includes("unscanned"));

    // 403 denial where D1 batch purge throws -> still unscanned + no-store (never stale grade!)
    const throwingDb = {
      ...db,
      prepare: db.prepare.bind(db),
      async batch(stmts) {
        if (stmts.some((s) => /DELETE FROM repo_latest/i.test(s._sql))) {
          throw new Error("simulated D1 purge error");
        }
        return db.batch(stmts);
      },
    };
    const privMock = createMockGitHubFetch({
      overrides: { "/repos/acme/demo": () => makeJsonResponse({ message: "Forbidden" }, 403) },
    });
    const w403 = createHandler({ fetchImpl: privMock.fetchImpl, now: () => nowMs });
    const b403 = await w403.fetch(
      new Request("https://api.wisemem.ai/api/badge/acme/demo.svg"),
      createEnv(throwingDb),
    );
    assert.equal(b403.headers.get("cache-control"), "no-store");
    assert.ok((await b403.text()).includes("unscanned"));
  });

  it("P1-5: enforces overall scan deadline through delayed response bodies", async () => {
    const db = createD1TestDb();
    const env = createEnv(db);
    const baseMock = createMockGitHubFetch();
    const slowBodyFetch = async (url, init) => {
      const resp = await baseMock.fetchImpl(url, init);
      if (String(url).includes("/commits/") && !String(url).includes("per_page=")) {
        const body = new ReadableStream({
          start(controller) {
            const t = setTimeout(() => {
              controller.enqueue(new TextEncoder().encode(JSON.stringify({ files: [{ filename: "a.py" }] })));
              controller.close();
            }, 120);
            init?.signal?.addEventListener("abort", () => {
              clearTimeout(t);
              controller.error(new DOMException("Aborted", "AbortError"));
            });
          },
        });
        return new Response(body, { status: 200, headers: { "Content-Type": "application/json" } });
      }
      return resp;
    };
    const wSlow = createHandler({
      fetchImpl: slowBodyFetch,
      scanDeadlineMs: 25,
      requestTimeoutMs: 25,
    });
    const res = await wSlow.fetch(new Request("https://api.wisemem.ai/api/scan/acme/demo"), env);
    assert.equal(res.status, 200);
    const body = await res.json();
    assert.equal(body.scan.window.partial, true);
    assert.equal(
      await getCachedScan(db, { githubRepoId: 4242, headSha: SHA_1, scannerVersion: SCANNER_VERSION }),
      null,
      "timed-out body scan must NOT poison immutable scan_cache",
    );
  });

  it("P1-6: cumulative byte budget exhaustion marks partial & refuses immutable cache", async () => {
    const db = createD1TestDb();
    const env = createEnv(db);
    const bigPkg = JSON.stringify({ dependencies: { vitest: "1.0.0" }, pad: "x".repeat(4000) });
    const mock = createMockGitHubFetch({
      overrides: {
        [`/repos/acme/demo/git/blobs/${BLOB_PKG}`]: () =>
          new Response(bigPkg, { status: 200, headers: { "Content-Type": "text/plain" } }),
      },
    });
    const wTiny = createHandler({ fetchImpl: mock.fetchImpl, maxTotalBytes: 2500 });
    const res = await wTiny.fetch(new Request("https://api.wisemem.ai/api/scan/acme/demo"), env);
    assert.equal(res.status, 200);
    const body = await res.json();
    assert.equal(body.scan.window.partial, true);
    assert.equal(body.scan.window.scan_mode, "github_api_shallow");
    assert.equal(
      await getCachedScan(db, { githubRepoId: 4242, headSha: SHA_1, scannerVersion: SCANNER_VERSION }),
      null,
      "budget-exhausted scan must NOT be cached in scan_cache",
    );
  });

  it("P2-10: rejected sliding-window rate-limit requests perform ZERO quota increments", async () => {
    const db = createD1TestDb();
    const clientHash = "a".repeat(64);
    const t0 = 600_000;
    // Fill prev bucket with 15 of 20 requests
    for (let i = 0; i < 15; i += 1) {
      assert.equal((await checkRateLimit(db, { clientHash, limitPerMinute: 20, nowMs: t0 })).allowed, true);
    }
    // 10s into next bucket: prev weight = 50/60 * 15 = 12.5 -> maxCurrent = floor(20 - 12.5) = 7
    const t1 = t0 + 60_000 + 10_000;
    for (let i = 0; i < 7; i += 1) {
      assert.equal((await checkRateLimit(db, { clientHash, limitPerMinute: 20, nowMs: t1 })).allowed, true);
    }
    // Next 5 rejected requests MUST NOT increment current bucket above 7!
    for (let i = 0; i < 5; i += 1) {
      assert.equal((await checkRateLimit(db, { clientHash, limitPerMinute: 20, nowMs: t1 })).allowed, false);
    }
    const row = db.sqlite
      .prepare("SELECT count FROM rate_limits WHERE client_hash = ? AND window_bucket = ?")
      .get(clientHash, Math.floor(t1 / 60_000));
    assert.equal(row.count, 7);
  });

  it("P2-12: caps badge Cache-Control max-age strictly to remaining TTL and stale bound", async () => {
    const db = createD1TestDb();
    const env = createEnv(db, { BADGE_CACHE_TTL_SECONDS: "300" });
    await upsertLatestRepo(db, {
      fullNameLower: "acme/demo",
      scannerVersion: SCANNER_VERSION,
      githubRepoId: 4242,
      headSha: SHA_1,
      grade: "A",
      nowMs: 1_000_000,
    });
    // 0.5s remaining on fresh TTL -> must emit no-store, NEVER max-age=300!
    const wFreshEdge = createHandler({ fetchImpl: createMockGitHubFetch().fetchImpl, now: () => 1_299_500 });
    const bFresh = await wFreshEdge.fetch(new Request("https://api.wisemem.ai/api/badge/acme/demo.svg"), env);
    assert.equal(bFresh.headers.get("cache-control"), "no-store");

    // 0.5s remaining on 24h stale bound during 502 -> must emit unscanned + no-store!
    const failMock = createMockGitHubFetch({
      overrides: { "/repos/acme/demo": () => makeJsonResponse({ message: "fail" }, 502) },
    });
    const wStaleEdge = createHandler({ fetchImpl: failMock.fetchImpl, now: () => 1_000_000 + 86_400_000 - 500 });
    const bStale = await wStaleEdge.fetch(new Request("https://api.wisemem.ai/api/badge/acme/demo.svg"), env);
    assert.equal(bStale.headers.get("cache-control"), "no-store");
    assert.ok((await bStale.text()).includes("unscanned"));
  });

  it("P2-13: malformed commit detail files ([{}, null]) mark partial & refuse cache", async () => {
    const db = createD1TestDb();
    const env = createEnv(db);
    const badMock = createMockGitHubFetch({
      overrides: {
        [`/repos/acme/demo/commits/${SHA_1}`]: () => makeJsonResponse({ files: [{}, null] }, 200),
      },
    });
    const w = createHandler({ fetchImpl: badMock.fetchImpl, now: () => 1_000_000 });
    const res = await w.fetch(new Request("https://api.wisemem.ai/api/scan/acme/demo"), env);
    assert.equal(res.status, 200);
    const body = await res.json();
    assert.equal(body.scan.window.partial, true);
    assert.ok(body.scan.window.warnings.some((wMsg) => /malformed/i.test(wMsg)));
    assert.equal(
      await getCachedScan(db, { githubRepoId: 4242, headSha: SHA_1, scannerVersion: SCANNER_VERSION }),
      null,
    );
  });

  it("P2-14: stops scheduling remaining detail commits immediately on fatal 403", async () => {
    const db = createD1TestDb();
    const env = createEnv(db);
    const shas = Array.from({ length: 8 }, (_, i) => (i + 1).toString(16).repeat(40));
    const commits = shas.map((sha) => ({
      sha,
      parents: [{ sha: "0".repeat(40) }],
      commit: { message: "fix: bug", committer: { date: "2026-12-20T00:00:00Z" }, tree: { sha: TREE_1 } },
    }));
    let detailCalls = 0;
    const mockFetch = async (url) => {
      const u = new URL(String(url));
      if (u.pathname === "/repos/acme/demo") {
        return makeJsonResponse({ id: 4242, full_name: "acme/demo", private: false, visibility: "public", default_branch: "main" }, 200);
      }
      if (u.pathname === "/repos/acme/demo/commits") {
        return makeJsonResponse(commits, 200);
      }
      if (u.pathname.startsWith("/repos/acme/demo/git/trees/")) {
        return makeJsonResponse({ tree: [], truncated: false }, 200);
      }
      if (u.pathname.startsWith("/repos/acme/demo/commits/")) {
        detailCalls += 1;
        return makeJsonResponse({ message: "Forbidden" }, 403);
      }
      return makeJsonResponse({}, 404);
    };
    const w = createHandler({ fetchImpl: mockFetch, now: () => 1_000_000 });
    const res = await w.fetch(new Request("https://api.wisemem.ai/api/scan/acme/demo"), env);
    assert.equal(res.status, 403);
    assert.ok(detailCalls <= 3, `expected early abort (<=3 in-flight detail calls), got ${detailCalls}`);
  });

  it("P2-15: rejects UTF-8 BOM JSON, matches Python Unicode \\b / İ / Arabic digits, and truncates emoji without lone surrogates", () => {
    assert.throws(() => strictJsonParse("\uFEFF{}"), (err) => err instanceof HttpError && err.status === 400);
    assert.equal(FIX_RE.test(normalizeForMatch("修复fix问题")), false);
    assert.equal(FIX_RE.test(normalizeForMatch("FİX: issue")), true);
    assert.equal(MODEL_PROMPT_SUBJECT_RE.test(normalizeForMatch("upgrade gpt-٣")), true);
    const truncated = cleanSingleLine(`Revert ${"a".repeat(151)}😀zzz`, 160);
    assert.doesNotMatch(truncated, /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/);
    assert.ok(truncated.endsWith("😀…"));
  });

  it("P0-2b: transfer invalidation during Steps 1-2 fences publication via requestStartedAtMs", async () => {
    const db = createD1TestDb();
    const env = createEnv(db);
    let nowMs = 1_000_000;
    let releaseMeta;
    const metaGate = new Promise((r) => { releaseMeta = r; });
    let onMetaEntered;
    const metaStarted = new Promise((r) => { onMetaEntered = r; });

    const newMock = createMockGitHubFetch({
      owner: "newowner",
      repo: "newrepo",
      repoMeta: { id: 8888, full_name: "newowner/newrepo", private: false, visibility: "public", default_branch: "main" },
    });
    const fetchA = async (url, init) => {
      if (new URL(String(url)).pathname === "/repos/newowner/newrepo") {
        onMetaEntered();
        await metaGate;
      }
      return newMock.fetchImpl(url, init);
    };
    const wA = createHandler({ fetchImpl: fetchA, now: () => nowMs });
    const pA = wA.fetch(new Request("https://api.wisemem.ai/api/scan/newowner/newrepo"), env);
    await metaStarted;

    // While newowner/newrepo metadata is in flight, oldowner/oldrepo (same repo_id 8888!) goes private -> invalidates id:8888!
    nowMs = 1_000_500;
    await invalidateRepo(db, { fullNameLower: "oldowner/oldrepo", githubRepoId: 8888, nowMs });

    nowMs = 1_001_000;
    releaseMeta();
    const resA = await pA;
    assert.equal(resA.status, 403, "invalidated repo_id during resolve MUST block resurrection");
    assert.equal(
      await getCachedScan(db, { githubRepoId: 8888, headSha: SHA_1, scannerVersion: SCANNER_VERSION }),
      null,
    );
    assert.equal(
      await getLatestRepo(db, { fullNameLower: "newowner/newrepo", scannerVersion: SCANNER_VERSION }),
      null,
    );
  });

  it("P2-14b: immediate 429 cancels detail queue BEFORE delayed error body finishes", async () => {
    const db = createD1TestDb();
    const env = createEnv(db);
    const shas = Array.from({ length: 12 }, (_, i) => (i + 1).toString(16).repeat(40));
    const commits = shas.map((sha) => ({
      sha,
      parents: [{ sha: "0".repeat(40) }],
      commit: { message: "fix: issue", committer: { date: "2026-12-20T00:00:00Z" }, tree: { sha: TREE_1 } },
    }));
    let detailCalls = 0;
    const mockFetch = async (url, init) => {
      const u = new URL(String(url));
      if (u.pathname === "/repos/acme/demo") {
        return makeJsonResponse({ id: 4242, full_name: "acme/demo", private: false, visibility: "public", default_branch: "main" }, 200);
      }
      if (u.pathname === "/repos/acme/demo/commits") {
        return makeJsonResponse(commits, 200);
      }
      if (u.pathname.startsWith("/repos/acme/demo/git/trees/")) {
        return makeJsonResponse({ tree: [], truncated: false }, 200);
      }
      if (u.pathname.startsWith("/repos/acme/demo/commits/")) {
        detailCalls += 1;
        const slowBody = new ReadableStream({
          start(controller) {
            const t = setTimeout(() => {
              controller.enqueue(new TextEncoder().encode('{"message":"rate limit"}'));
              controller.close();
            }, 60);
            init?.signal?.addEventListener("abort", () => {
              clearTimeout(t);
              controller.error(new DOMException("Aborted", "AbortError"));
            });
          },
        });
        return new Response(slowBody, {
          status: 429,
          headers: { "Retry-After": "30", "Content-Type": "application/json" },
        });
      }
      return makeJsonResponse({}, 404);
    };
    const w = createHandler({ fetchImpl: mockFetch, now: () => 1_000_000 });
    const res = await w.fetch(new Request("https://api.wisemem.ai/api/scan/acme/demo"), env);
    assert.equal(res.status, 200);
    const body = await res.json();
    assert.equal(body.scan.window.partial, true);
    assert.ok(detailCalls <= 3, `expected 429 to abort queue immediately (<=3 calls), got ${detailCalls}`);
    assert.equal(
      await getCachedScan(db, { githubRepoId: 4242, headSha: shas[0], scannerVersion: SCANNER_VERSION }),
      null,
    );
  });

  it("P0-2c/P1-3b/P1-5b/P2-10b: commits-stage 403 fences repo_id, delayed old-slug hit preserves newer canonical pointer, CAS honors deadline, and obsolete rate-limit bucket rejected", async () => {
    const db = createD1TestDb();
    const env = createEnv(db);

    // P0-2c: commits-stage 403 carries safeGhId and fences id:9999
    let t = 1_000_000;
    const commits403Mock = createMockGitHubFetch({
      owner: "neworg",
      repo: "moved",
      repoMeta: { id: 9999, full_name: "neworg/moved", private: false, visibility: "public", default_branch: "main" },
      overrides: {
        "/repos/neworg/moved/commits": () => makeJsonResponse({ message: "Forbidden" }, 403),
      },
    });
    const wC = createHandler({ fetchImpl: commits403Mock.fetchImpl, now: () => t });
    assert.equal((await wC.fetch(new Request("https://api.wisemem.ai/api/scan/neworg/moved"), env)).status, 403);
    const idFence = await getRepoFenceState(db, { githubRepoId: 9999 });
    assert.equal(idFence.idFenceGen, 1);

    // P1-3b: touchCachedScan with older observedAtMs CANNOT delete newer canonical repo_latest pointer
    await upsertLatestRepo(db, {
      fullNameLower: "neworg/moved",
      scannerVersion: SCANNER_VERSION,
      githubRepoId: 9999,
      headSha: SHA_1,
      grade: "A",
      nowMs: 2_000_000,
    });
    await touchCachedScan(db, {
      githubRepoId: 9999,
      headSha: SHA_1,
      scannerVersion: SCANNER_VERSION,
      nowMs: 2_500_000,
      observedAtMs: 1_500_000,
      fullName: "oldorg/orig",
      fullNameLower: "oldorg/orig",
      reconciledReport: { full_name: "oldorg/orig" },
    });
    assert.ok(
      await getLatestRepo(db, { fullNameLower: "neworg/moved", scannerVersion: SCANNER_VERSION }),
      "delayed old-slug hit must NOT delete newer canonical pointer",
    );

    // P1-5b: upsertLatestRepo aborts before retrying when deadline exceeded
    const exp = await upsertLatestRepo(db, {
      fullNameLower: "neworg/moved",
      scannerVersion: SCANNER_VERSION,
      githubRepoId: 9999,
      headSha: SHA_2,
      grade: "C",
      nowMs: 2_600_000,
      expectedGeneration: 1,
      deadlineAtMs: 2_599_999,
      nowFn: () => 2_600_000,
    });
    assert.equal(exp.deadlineExceeded, true);
    assert.equal(exp.updated, false);

    // P2-10b: obsolete prior-bucket rate-limit write rejected after newer bucket exists
    const ch = "b".repeat(64);
    assert.equal((await checkRateLimit(db, { clientHash: ch, limitPerMinute: 1, nowMs: 660_000 })).allowed, true);
    assert.equal((await checkRateLimit(db, { clientHash: ch, limitPerMinute: 1, nowMs: 659_999 })).allowed, false);
  });

  it("P1-6b: BYOB bounded reads physically prevent 3 concurrent readers from pulling > maxTotalBytes", async () => {
    const db = createD1TestDb();
    const env = createEnv(db);
    let actualPulledBytes = 0;
    const MAX_CAP = 2000;
    const shas = Array.from({ length: 3 }, (_, i) => (i + 1).toString(16).repeat(40));
    const commits = shas.map((sha) => ({
      sha,
      parents: [{ sha: "0".repeat(40) }],
      commit: { message: "fix: test", committer: { date: "2026-12-20T00:00:00Z" }, tree: { sha: TREE_1 } },
    }));

    function makeByteStream(payloadBytes) {
      let offset = 0;
      return new ReadableStream({
        type: "bytes",
        pull(controller) {
          if (offset >= payloadBytes.byteLength) {
            controller.close();
            if (controller.byobRequest) {
              controller.byobRequest.respond(0);
            }
            return;
          }
          const view = controller.byobRequest?.view;
          const maxPull = view ? view.byteLength : 1024;
          const count = Math.min(maxPull, payloadBytes.byteLength - offset);
          actualPulledBytes += count;
          if (view) {
            const dst = new Uint8Array(view.buffer, view.byteOffset, count);
            dst.set(payloadBytes.subarray(offset, offset + count));
            offset += count;
            controller.byobRequest.respond(count);
          } else {
            controller.enqueue(payloadBytes.subarray(offset, offset + count));
            offset += count;
          }
        },
      });
    }

    const enc = new TextEncoder();
    const mockFetch = async (url) => {
      const u = new URL(String(url));
      if (u.pathname === "/repos/acme/demo") {
        const b = enc.encode(JSON.stringify({ id: 4242, full_name: "acme/demo", private: false, visibility: "public", default_branch: "main" }));
        return new Response(makeByteStream(b), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (u.pathname === "/repos/acme/demo/commits") {
        const b = enc.encode(JSON.stringify(commits));
        return new Response(makeByteStream(b), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (u.pathname.startsWith("/repos/acme/demo/git/trees/")) {
        const b = enc.encode(JSON.stringify({ tree: [], truncated: false }));
        return new Response(makeByteStream(b), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      if (u.pathname.startsWith("/repos/acme/demo/commits/")) {
        const b = enc.encode(JSON.stringify({ files: [{ filename: "a.py" }], pad: "x".repeat(4000) }));
        return new Response(makeByteStream(b), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      return makeJsonResponse({}, 404);
    };

    const w = createHandler({ fetchImpl: mockFetch, maxTotalBytes: MAX_CAP, now: () => 1_000_000 });
    const res = await w.fetch(new Request("https://api.wisemem.ai/api/scan/acme/demo"), env);
    assert.equal(res.status, 200);
    const body = await res.json();
    assert.equal(body.scan.window.partial, true);
    assert.ok(actualPulledBytes <= MAX_CAP, `expected <= ${MAX_CAP} pulled bytes, got ${actualPulledBytes}`);
    assert.equal(
      await getCachedScan(db, { githubRepoId: 4242, headSha: shas[0], scannerVersion: SCANNER_VERSION }),
      null,
    );
  });

  it("P1-6c: exact 2 MiB boundary across 3 concurrent BYOB manifests/details never pulls > maxTotalBytes", async () => {
    const db = createD1TestDb();
    const env = createEnv(db);
    const enc = new TextEncoder();
    const MAX_CAP = 2 * 1024 * 1024;
    let totalPulled = 0;

    function byteStream(payload) {
      let off = 0;
      return new ReadableStream({
        type: "bytes",
        pull(controller) {
          if (off >= payload.byteLength) {
            controller.close();
            if (controller.byobRequest) controller.byobRequest.respond(0);
            return;
          }
          const req = controller.byobRequest;
          const n = Math.min(req ? req.view.byteLength : 65536, payload.byteLength - off);
          totalPulled += n;
          if (req) {
            new Uint8Array(req.view.buffer, req.view.byteOffset, n).set(payload.subarray(off, off + n));
            off += n;
            req.respond(n);
          } else {
            controller.enqueue(payload.subarray(off, off + n));
            off += n;
          }
        },
      });
    }

    const metaB = enc.encode(JSON.stringify({ id: 4242, full_name: "acme/demo", private: false, visibility: "public", default_branch: "main" }));
    const shas = Array.from({ length: 3 }, (_, i) => (i + 1).toString(16).repeat(40));
    const treeEntries = [
      { path: "package.json", mode: "100644", type: "blob", sha: BLOB_PKG, size: 262145 },
      { path: "pyproject.toml", mode: "100644", type: "blob", sha: BLOB_PYPROJECT, size: 262145 },
      { path: "setup.cfg", mode: "100644", type: "blob", sha: BLOB_SETUP_CFG, size: 262145 },
    ];
    const treeB = enc.encode(JSON.stringify({ tree: treeEntries, truncated: false }).padEnd(500 * 1024, " "));
    const targetCommitsLen = MAX_CAP - (metaB.byteLength + treeB.byteLength + 3 * 262144);
    const commitsB = enc.encode(JSON.stringify(shas.map((sha) => ({
      sha,
      parents: [{ sha: "0".repeat(40) }],
      commit: { message: "fix: bug", committer: { date: "2026-12-20T00:00:00Z" }, tree: { sha: TREE_1 } },
    }))).padEnd(targetCommitsLen, " "));
    const manifestB = enc.encode("{}".padEnd(262145, " "));

    const mockFetch = async (url) => {
      const p = new URL(String(url)).pathname;
      if (p === "/repos/acme/demo") return new Response(byteStream(metaB), { status: 200, headers: { "Content-Type": "application/json" } });
      if (p === "/repos/acme/demo/commits") return new Response(byteStream(commitsB), { status: 200, headers: { "Content-Type": "application/json" } });
      if (p.startsWith("/repos/acme/demo/git/trees/")) return new Response(byteStream(treeB), { status: 200, headers: { "Content-Type": "application/json" } });
      if (p.startsWith("/repos/acme/demo/git/blobs/")) return new Response(byteStream(manifestB), { status: 200, headers: { "Content-Type": "text/plain" } });
      return makeJsonResponse({ files: [] }, 200);
    };

    const w = createHandler({ fetchImpl: mockFetch, maxTotalBytes: MAX_CAP, now: () => 1_000_000 });
    const res = await w.fetch(new Request("https://api.wisemem.ai/api/scan/acme/demo"), env);
    assert.equal(res.status, 200);
    assert.ok(totalPulled <= MAX_CAP, `expected <= ${MAX_CAP} physically pulled bytes, got ${totalPulled}`);
  });
});
