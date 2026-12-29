/**
 * Pure heuristic scoring, runner detection, SVG badge rendering, and next-step guidance.
 *
 * Parity reference:
 * - src/wisemem/scan.py (_REVERT_RE, _FIX_RE, _MODEL_PROMPT_SUBJECT_RE, _MODEL_PROMPT_PATH_RE,
 *   _LOCKFILE_NAMES, _detect_runners, _runner_next_steps, scan_repo)
 * - cloud/wisemem_saas/grader.py (compute_heuristic_grade, render_badge_svg)
 */

export const SCAN_SCHEMA = "sim.scan.v1";
export const PUBLIC_GRADE_SCHEMA = "sim.public_grade.v1";
export const SCANNER_VERSION = "sim.scan.v1-github-shallow.v1";
export const MAX_MANIFEST_BYTES = 256 * 1024;
export const EMPTY_REPO_HEAD_SHA = "0000000000000000000000000000000000000000";

export const HEURISTIC_DISCLAIMER =
  "Heuristic git-history readiness grade (not a measured test evaluation). " +
  "Derived from shallow GitHub API commit history signals (up to 100 recent commits, " +
  "file inspection on up to 12 recent revert/fix/model-prompt commits), revert rate, " +
  "repeat-fix hotspots, model/prompt churn, and auto-detected test runners.";

// Unicode word-boundary regexes matching Python 3's Unicode-aware \b, \d (\p{Nd}),
// and case-folding (incl. Turkish dotted capital İ -> i) semantics.
export const REVERT_RE =
  /(?:^revert(?![\p{L}\p{N}_])|(?<![\p{L}\p{N}_])(?:reverts?|reverted|rollback|rolled back)(?![\p{L}\p{N}_]))/iu;
export const FIX_RE =
  /(?<![\p{L}\p{N}_])(?:fix(?:es|ed)?|regress(?:ion|ed|ing)?|hotfix|bugfix)(?![\p{L}\p{N}_])/iu;
export const MODEL_PROMPT_SUBJECT_RE =
  /(?<![\p{L}\p{N}_])(?:o[134]-(?=[\p{L}\p{N}_])|(?:gpt-\p{Nd}|claude[- ]?(?:3|4|sonnet|opus|haiku)|gemini[- ]?\p{Nd}|sonnet|opus|haiku|deepseek|qwen|llama[- ]?\p{Nd}|mistral|model[_ -]?id|system[_ -]?prompt|eval[_ -]?pack|replay[_ -]?pack)(?![\p{L}\p{N}_]))/iu;
export const MODEL_PROMPT_PATH_RE =
  /(?:^|\/)(?:prompts?|evals?|skills?)\/|(?:^|\/)skill\.md$|(?:^|[/_.-])prompts?(?:[/_.-]|$)/i;

/**
 * Normalize Turkish dotted capital İ (\u0130) to ASCII "i" so JS /iu matching aligns
 * with Python 3's Unicode case-insensitive regex matching (e.g. "FİX" matches).
 *
 * @param {string} text
 * @returns {string}
 */
export function normalizeForMatch(text) {
  return String(text ?? "").replace(/\u0130/g, "i");
}

export const LOCKFILE_NAMES = new Set([
  "package-lock.json",
  "pnpm-lock.yaml",
  "yarn.lock",
  "bun.lock",
  "bun.lockb",
  "go.sum",
  "cargo.lock",
  "poetry.lock",
  "uv.lock",
  "pipfile.lock",
  "composer.lock",
  "gemfile.lock",
  "changelog.md",
]);

export const ROOT_MANIFEST_NAMES = ["package.json", "pyproject.toml", "setup.cfg"];

const VITEST_CONFIGS = [
  "vitest.config.ts",
  "vitest.config.mts",
  "vitest.config.js",
  "vitest.config.mjs",
];

const JEST_CONFIGS = [
  "jest.config.ts",
  "jest.config.js",
  "jest.config.mjs",
  "jest.config.cjs",
];

const BADGE_COLORS = {
  A: "#10b981",
  B: "#22c55e",
  C: "#f59e0b",
  D: "#f97316",
  F: "#ef4444",
};

const SHLEX_UNSAFE_RE = /[^A-Za-z0-9_@%+=:,./-]/;

/**
 * Exact parity with Python's shlex.quote.
 *
 * @param {string} value
 * @returns {string}
 */
export function shlexQuote(value) {
  const s = String(value);
  if (s.length === 0) {
    return "''";
  }
  if (!SHLEX_UNSAFE_RE.test(s)) {
    return s;
  }
  return `'${s.replace(/'/g, "'\"'\"'")}'`;
}

/**
 * Collapse whitespace to single line and truncate with ellipsis.
 * Matches src/wisemem/scan.py:_clean_single_line exactly.
 *
 * @param {string} text
 * @param {number} [limit]
 * @returns {string}
 */
export function cleanSingleLine(text, limit = 160) {
  const collapsed = String(text ?? "").trim().replace(/\s+/g, " ");
  const codePoints = Array.from(collapsed);
  if (codePoints.length <= limit) {
    return collapsed;
  }
  return `${codePoints.slice(0, limit - 1).join("").trimEnd()}…`;
}

/**
 * Extract lowercase basename of a repository-relative path.
 *
 * @param {string} relPath
 * @returns {string}
 */
export function pathBasenameLower(relPath) {
  const cleaned = String(relPath ?? "").replace(/\/+$/, "");
  const idx = cleaned.lastIndexOf("/");
  return (idx === -1 ? cleaned : cleaned.slice(idx + 1)).toLowerCase();
}

/**
 * Extract regular files and non-symlink directories from a GitHub root Git Tree response.
 * Explicitly refuses symlinks (mode === "120000") and gitlink submodules (mode === "160000").
 *
 * @param {Array<{ path?: string, mode?: string, type?: string, sha?: string, size?: number }>} treeEntries
 */
export function classifyRootTreeEntries(treeEntries) {
  /** @type {Map<string, { path: string, mode: string, sha: string, size: number | null }>} */
  const regularFiles = new Map();
  /** @type {Set<string>} */
  const regularDirs = new Set();

  if (!Array.isArray(treeEntries)) {
    return { regularFiles, regularDirs };
  }

  for (const entry of treeEntries) {
    if (!entry || typeof entry.path !== "string" || entry.path.includes("/")) {
      continue;
    }
    // Explicitly refuse symlinks and submodules.
    if (entry.mode === "120000" || entry.mode === "160000") {
      continue;
    }
    if (
      entry.type === "blob" &&
      (entry.mode === "100644" || entry.mode === "100755")
    ) {
      regularFiles.set(entry.path, {
        path: entry.path,
        mode: entry.mode,
        sha: typeof entry.sha === "string" ? entry.sha : "",
        size: typeof entry.size === "number" ? entry.size : null,
      });
    } else if (entry.type === "tree" && entry.mode === "040000") {
      regularDirs.add(entry.path);
    }
  }

  return { regularFiles, regularDirs };
}

/**
 * Detect installed test runners from root tree entries and fetched regular manifests.
 * Preserves exact detection rules and ordering from src/wisemem/scan.py:_detect_runners:
 * vitest, jest, node-test, go-test, pytest, unittest.
 *
 * @param {Array<{ path?: string, mode?: string, type?: string, sha?: string, size?: number }>} treeEntries
 * @param {Record<string, string | null | undefined>} [manifests]
 * @returns {string[]}
 */
export function detectRunnersFromTree(treeEntries, manifests = {}) {
  const { regularFiles, regularDirs } = classifyRootTreeEntries(treeEntries);
  /** @type {string[]} */
  const runners = [];

  function add(name) {
    if (!runners.includes(name)) {
      runners.push(name);
    }
  }

  const pkgText =
    regularFiles.has("package.json") && typeof manifests["package.json"] === "string"
      ? manifests["package.json"]
      : null;

  if (pkgText !== null) {
    let pkg = {};
    try {
      pkg = JSON.parse(pkgText);
    } catch {
      pkg = {};
    }
    if (pkg && typeof pkg === "object" && !Array.isArray(pkg)) {
      /** @type {Record<string, unknown>} */
      const deps = Object.create(null);
      for (const key of ["dependencies", "devDependencies"]) {
        const section = pkg[key];
        if (section && typeof section === "object" && !Array.isArray(section)) {
          for (const [depName, depVer] of Object.entries(section)) {
            deps[depName] = depVer;
          }
        }
      }
      const scripts =
        pkg.scripts && typeof pkg.scripts === "object" && !Array.isArray(pkg.scripts)
          ? pkg.scripts
          : {};
      const scriptsBlob = Object.values(scripts)
        .map((v) => String(v))
        .join(" ");

      if (Object.hasOwn(deps, "vitest") || scriptsBlob.includes("vitest")) {
        add("vitest");
      }
      if (Object.hasOwn(deps, "jest") || scriptsBlob.includes("jest")) {
        add("jest");
      }
      if (scriptsBlob.includes("node --test") || scriptsBlob.includes("node:test")) {
        add("node-test");
      }
    }
  }

  for (const cfg of VITEST_CONFIGS) {
    if (regularFiles.has(cfg)) {
      add("vitest");
    }
  }
  for (const cfg of JEST_CONFIGS) {
    if (regularFiles.has(cfg)) {
      add("jest");
    }
  }

  if (regularFiles.has("go.mod")) {
    add("go-test");
  }

  const pyproject =
    regularFiles.has("pyproject.toml") && typeof manifests["pyproject.toml"] === "string"
      ? manifests["pyproject.toml"]
      : "";
  const setupCfg =
    regularFiles.has("setup.cfg") && typeof manifests["setup.cfg"] === "string"
      ? manifests["setup.cfg"]
      : "";

  if (
    regularFiles.has("pytest.ini") ||
    pyproject.includes("[tool.pytest") ||
    pyproject.toLowerCase().includes("pytest") ||
    setupCfg.includes("[tool:pytest]")
  ) {
    add("pytest");
  } else if (pyproject || regularDirs.has("tests")) {
    if (pyproject || regularFiles.has("setup.py")) {
      add("unittest");
    }
  }

  return runners;
}

/**
 * Generate actionable next-step commands tailored to the primary detected test runner.
 * Exact parity with src/wisemem/scan.py:_runner_next_steps.
 *
 * @param {string[]} runners
 * @param {string} topFile
 * @returns {string[]}
 */
export function runnerNextSteps(runners, topFile) {
  const sampleFile = topFile ? shlexQuote(topFile) : "src/app.py";
  const primary = Array.isArray(runners) && runners.length > 0 ? runners[0] : "generic";
  const steps = [
    `wisemem predict --problem my-fix --what "Describe the change" --file ${sampleFile} --predict <failing-case>`,
  ];

  if (primary === "pytest") {
    steps.push("pytest --junitxml=after.xml  # compare against baseline.xml from before your edit");
    steps.push(
      "wisemem measure <id> --results after.xml --baseline baseline.xml --format junit --kept  # or --dropped --note '...'",
    );
  } else if (primary === "vitest") {
    steps.push("npx vitest run --reporter=junit --outputFile=after.xml  # compare against baseline.xml");
    steps.push(
      "wisemem measure <id> --results after.xml --baseline baseline.xml --format junit --kept  # or --dropped --note '...'",
    );
  } else if (primary === "jest") {
    steps.push("npx jest --reporters=default --reporters=jest-junit  # write baseline.xml and after.xml");
    steps.push(
      "wisemem measure <id> --results after.xml --baseline baseline.xml --format junit --kept  # or --dropped --note '...'",
    );
  } else if (primary === "go-test") {
    steps.push("go test -json ./... > after.jsonl; test_rc=$?  # keep JSON output even when tests fail");
    steps.push(
      "wisemem-convert go-test --input after.jsonl --output after.eval.json --evaluator-id go-test --benchmark-id suite",
    );
    steps.push(
      "wisemem measure <id> --results after.eval.json --baseline baseline.eval.json --kept  # or --dropped --note '...'",
    );
  } else if (primary === "node-test") {
    steps.push("node --test --test-reporter=tap > after.tap; test_rc=$?  # keep TAP output even when tests fail");
    steps.push(
      "wisemem-convert node-test --input after.tap --output after.eval.json --evaluator-id node-test --benchmark-id suite",
    );
    steps.push(
      "wisemem measure <id> --results after.eval.json --baseline baseline.eval.json --kept  # or --dropped --note '...'",
    );
  } else {
    steps.push("Run your test/eval suite before and after the edit (JUnit XML or wisemem-convert -> eval-json)");
    steps.push(
      "wisemem measure <id> --results after.xml --baseline baseline.xml --format junit --kept  # or --dropped --note '...'",
    );
  }

  steps.push(
    "wisemem-agent init --apply  # auto-discover installed agents (Claude Code, Codex, Gemini, Antigravity) & wire zero-noise AGENTS.md + hooks",
  );
  return steps;
}

/**
 * Compute explicit heuristic A-F agent-readiness grade and signed breakdown.
 * Exact formula parity with cloud/wisemem_saas/grader.py:compute_heuristic_grade.
 *
 * @param {{ counts?: Record<string, number>, detected_runners?: string[] }} scanReport
 */
export function computeHeuristicGrade(scanReport) {
  const counts = scanReport?.counts || {};
  const runners = Array.isArray(scanReport?.detected_runners) ? scanReport.detected_runners : [];

  const reverts = Math.trunc(Number(counts.revert_commits || 0));
  const hotspots = Math.trunc(Number(counts.hotspot_files_total || 0));
  const modelChurn = Math.trunc(Number(counts.model_or_prompt_commits || 0));

  const revertPenalty = Math.min(30, reverts * 5);
  const hotspotPenalty = Math.min(25, hotspots * 2);
  const churnPenalty = Math.min(15, modelChurn * 2);
  const noRunnerPenalty = runners.length > 0 ? 0 : 15;
  const runnerBonus = runners.length > 0 ? 10 : 0;

  const rawScore =
    100 - revertPenalty - hotspotPenalty - churnPenalty - noRunnerPenalty + runnerBonus;
  const score = Math.max(0, Math.min(100, rawScore));

  let grade;
  if (score >= 90) {
    grade = "A";
  } else if (score >= 80) {
    grade = "B";
  } else if (score >= 70) {
    grade = "C";
  } else if (score >= 60) {
    grade = "D";
  } else {
    grade = "F";
  }

  return {
    grade,
    score,
    heuristic: true,
    heuristic_disclaimer: HEURISTIC_DISCLAIMER,
    breakdown: {
      base: 100,
      revert_penalty: revertPenalty === 0 ? 0 : -revertPenalty,
      hotspot_penalty: hotspotPenalty === 0 ? 0 : -hotspotPenalty,
      model_prompt_churn_penalty: churnPenalty === 0 ? 0 : -churnPenalty,
      no_runner_penalty: noRunnerPenalty === 0 ? 0 : -noRunnerPenalty,
      detected_runner_bonus: runnerBonus,
    },
  };
}

/**
 * Strict XML escaping for SVG text and attribute values.
 *
 * @param {string} value
 * @returns {string}
 */
export function escapeXml(value) {
  return String(value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

/**
 * Render an XML-escaped dynamic SVG readiness badge matching cloud/wisemem_saas/grader.py.
 *
 * @param {string} grade
 * @param {string} [label]
 * @returns {string}
 */
export function renderBadgeSvg(grade, label = "Wise Memory") {
  const validGrade = typeof grade === "string" && Object.hasOwn(BADGE_COLORS, grade);
  const cleanGrade = validGrade ? grade : "unscanned";
  const badgeText = validGrade ? `Grade ${cleanGrade}` : "unscanned";
  const color = validGrade ? BADGE_COLORS[cleanGrade] : "#64748b";

  const safeLabel = escapeXml(label);
  const safeValue = escapeXml(badgeText);
  const leftW = 96;
  const rightW = validGrade ? 78 : 82;
  const totalW = leftW + rightW;

  return (
    `<svg xmlns="http://www.w3.org/2000/svg" width="${totalW}" height="20" role="img" ` +
    `aria-label="${safeLabel}: ${safeValue}">` +
    `<title>${safeLabel}: ${safeValue}</title>` +
    `<linearGradient id="s" x2="0" y2="100%">` +
    `<stop offset="0" stop-color="#bbb" stop-opacity=".1"/>` +
    `<stop offset="1" stop-opacity=".1"/>` +
    `</linearGradient>` +
    `<clipPath id="r"><rect width="${totalW}" height="20" rx="3" fill="#fff"/></clipPath>` +
    `<g clip-path="url(#r)">` +
    `<rect width="${leftW}" height="20" fill="#1e293b"/>` +
    `<rect x="${leftW}" width="${rightW}" height="20" fill="${color}"/>` +
    `<rect width="${totalW}" height="20" fill="url(#s)"/>` +
    `</g>` +
    `<g fill="#fff" text-anchor="middle" font-family="ui-monospace,SFMono-Regular,Menlo,monospace" font-size="11">` +
    `<text x="${(leftW / 2).toFixed(1)}" y="14">${safeLabel}</text>` +
    `<text x="${(leftW + rightW / 2).toFixed(1)}" y="14" font-weight="bold">${safeValue}</text>` +
    `</g>` +
    `</svg>`
  );
}

/**
 * Aggregate non-merge commit history and inspected commit file lists into a sim.scan.v1 report.
 *
 * @param {{
 *   repo: string,
 *   nonMergeCommits: Array<{ sha: string, dateIso: string, subject: string }>,
 *   commitFilesBySha: Map<string, string[]>,
 *   detectedRunners: string[],
 *   partial: boolean,
 *   warnings: string[],
 *   maxCommits?: number,
 *   top?: number
 * }} params
 */
export function buildScanReport({
  repo,
  nonMergeCommits,
  commitFilesBySha,
  detectedRunners,
  partial,
  warnings,
  maxCommits = 100,
  top = 10,
}) {
  let commitsScanned = 0;
  let revertCommits = 0;
  let fixCommits = 0;
  let modelOrPromptCommits = 0;
  /** @type {Array<{ sha: string, date: string, subject: string, files: string[] }>} */
  const recentReverts = [];

  /** @type {Map<string, number>} */
  const fileTotal = new Map();
  /** @type {Map<string, number>} */
  const fileFix = new Map();
  /** @type {Map<string, number>} */
  const fileRevert = new Map();
  /** @type {Map<string, string[]>} */
  const fileSamples = new Map();

  for (const commit of nonMergeCommits) {
    commitsScanned += 1;
    const sha = commit.sha;
    const dateIso = commit.dateIso || "";
    const subject = commit.subject || "";
    const files = commitFilesBySha.get(sha) || [];

    const normSubject = normalizeForMatch(subject);
    const isRevert = REVERT_RE.test(normSubject);
    const isFix = FIX_RE.test(normSubject);
    const isModelPrompt =
      MODEL_PROMPT_SUBJECT_RE.test(normSubject) ||
      files.some((f) => MODEL_PROMPT_PATH_RE.test(f));

    if (isRevert) {
      revertCommits += 1;
      if (recentReverts.length < top) {
        recentReverts.push({
          sha: sha.slice(0, 10),
          date: dateIso.slice(0, 10),
          subject: cleanSingleLine(subject, 160),
          files: files.slice(0, 5),
        });
      }
    }
    if (isFix) {
      fixCommits += 1;
    }
    if (isModelPrompt) {
      modelOrPromptCommits += 1;
    }

    const cleanSubj = cleanSingleLine(subject, 100);
    for (const rel of files) {
      if (!rel || LOCKFILE_NAMES.has(pathBasenameLower(rel))) {
        continue;
      }
      fileTotal.set(rel, (fileTotal.get(rel) || 0) + 1);
      if (isRevert) {
        fileRevert.set(rel, (fileRevert.get(rel) || 0) + 1);
      }
      if (isFix) {
        fileFix.set(rel, (fileFix.get(rel) || 0) + 1);
      }
      if (isRevert || isFix) {
        let samples = fileSamples.get(rel);
        if (!samples) {
          samples = [];
          fileSamples.set(rel, samples);
        }
        if (samples.length < 3) {
          samples.push(`${sha.slice(0, 8)} ${cleanSubj}`);
        }
      }
    }
  }

  /** @type {string[]} */
  const candidates = [];
  for (const path of fileTotal.keys()) {
    const revCount = fileRevert.get(path) || 0;
    const fixCount = fileFix.get(path) || 0;
    if (revCount >= 1 || fixCount >= 2) {
      candidates.push(path);
    }
  }

  candidates.sort((a, b) => {
    const revDiff = (fileRevert.get(b) || 0) - (fileRevert.get(a) || 0);
    if (revDiff !== 0) return revDiff;
    const fixDiff = (fileFix.get(b) || 0) - (fileFix.get(a) || 0);
    if (fixDiff !== 0) return fixDiff;
    const totalDiff = (fileTotal.get(b) || 0) - (fileTotal.get(a) || 0);
    if (totalDiff !== 0) return totalDiff;
    return a < b ? -1 : a > b ? 1 : 0;
  });

  const hotspots = candidates.slice(0, top).map((path) => ({
    file: path,
    revert_commits: fileRevert.get(path) || 0,
    fix_commits: fileFix.get(path) || 0,
    total_commits: fileTotal.get(path) || 0,
    sample_commits: fileSamples.get(path) || [],
  }));

  const topFile = hotspots.length > 0 ? hotspots[0].file : "";
  const nextSteps = runnerNextSteps(detectedRunners, topFile);

  return {
    schema: SCAN_SCHEMA,
    repo,
    read_only: true,
    note: "Git commit history heuristic scan via GitHub API (read-only; shallow history signals, not measured Wise Memory evaluations).",
    window: {
      scan_mode: "github_api_shallow",
      max_commits: maxCommits,
      commits_scanned: commitsScanned,
      files_inspected_commits: commitFilesBySha.size,
      partial: Boolean(partial),
      warnings: [...warnings],
    },
    counts: {
      revert_commits: revertCommits,
      fix_commits: fixCommits,
      model_or_prompt_commits: modelOrPromptCommits,
      hotspot_files_total: candidates.length,
    },
    detected_runners: [...detectedRunners],
    hotspots,
    recent_reverts: recentReverts,
    next_steps: nextSteps,
  };
}
