/**
 * @wisemem/vitest-reporter — Zero-dependency ESM reporters for Vitest (v2/v3/v4)
 * and Jest that emit strict Wise Memory `sim.eval_result.v2` snapshots.
 *
 * Security & correctness invariants:
 * - Zero runtime dependencies; pure Node built-ins only.
 * - Strict `sim.eval_result.v2` validation matching `wisemem.readers._parse_eval_document_bytes`.
 * - Rejects incomplete/bailed/interrupted runs, unhandled errors, suite/file load
 *   errors, duplicate case names, and invalid case names rather than poisoning baselines.
 * - Atomic staging-dir + rename writes with symlink refusal and `sim-log/` guard.
 * - `autoCapture` is strictly OFF (`false`) by default; when enabled, requires an
 *   explicit absolute executable `wisememAgentBin` path (never resolved from PATH),
 *   invokes `spawnSync` with argv (shell: false), minimal allowlisted environment,
 *   timeout (default 10s), maxBuffer (1 MiB), killSignal: "SIGKILL", and fails open.
 */

import { spawnSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

export const EVAL_SCHEMA = "sim.eval_result.v2";
export const STATUSES = Object.freeze(["pass", "fail", "skip"]);

const STATUS_SET = new Set(STATUSES);
const NAME_RE = /^[A-Za-z0-9_][A-Za-z0-9_.:/@#\[\]()=,+-]{0,299}$/;
const SHARE_RE = /^\d{1,9}\/\d{1,9}$/;
const SHA256_RE = /^[0-9a-f]{64}$/;
const UTC_RE = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})Z$/;
const NON_PRINTABLE_NON_SPACE_RE = /^[\p{C}\p{Z}]$/u;
const RESERVED_LABEL_KEYS = new Set(["revision", "benchmark"]);
const EVAL_REQUIRED_KEYS = new Set(["schema", "evaluator_id", "benchmark_id", "cases"]);
const EVAL_ALLOWED_KEYS = new Set([
  "schema",
  "evaluator_id",
  "benchmark_id",
  "cases",
  "instrument",
  "labels",
  "candidate_ref",
  "uncommitted_edits",
  "measured_at",
  "source_sha256",
  "detail",
  "comparison",
  "stated_by_author",
  "metrics",
]);
const ALLOWED_ENV_KEYS = new Set([
  "PATH",
  "HOME",
  "LANG",
  "LC_ALL",
  "TMPDIR",
  "WISEMEM_MODEL",
  "WISEMEM_HARNESS",
  "WISEMEM_EFFORT",
]);
const DEFAULT_AUTOCAPTURE_TIMEOUT_MS = 10_000;
const DEFAULT_AUTOCAPTURE_MAX_BUFFER = 1024 * 1024;
const DEFAULT_STATE_DIR = ".wisemem-state";
const DEFAULT_VITEST_OUTPUT_BASENAME = "latest-vitest.eval.json";
const DEFAULT_JEST_OUTPUT_BASENAME = "latest-jest.eval.json";
const INCOMPLETE_VITEST_STATES = new Set(["queued", "pending", "running", "run"]);
const MACOS_SYSTEM_ROOT_SYMLINKS = new Set(["var", "tmp", "etc"]);

function defineOwnProp(target, key, value) {
  Object.defineProperty(target, key, {
    value,
    enumerable: true,
    writable: true,
    configurable: true,
  });
}

function isPrintableText(value) {
  let cpCount = 0;
  for (const ch of value) {
    cpCount += 1;
    if (ch !== " " && NON_PRINTABLE_NON_SPACE_RE.test(ch)) {
      return { ok: false, count: cpCount };
    }
  }
  return { ok: true, count: cpCount };
}

/**
 * Validate a Wise Memory case name (matching `wisemem.core.case_name`):
 * single line of printable text, 1..300 Unicode code points, no leading or trailing whitespace.
 */
export function validateCaseName(name) {
  if (typeof name !== "string") {
    throw new Error(
      `case name ${JSON.stringify(name)} is not a string: expected one line of printable text, 1 to 300 characters`,
    );
  }
  const check = isPrintableText(name);
  if (
    !check.ok ||
    check.count < 1 ||
    check.count > 300 ||
    name !== name.trim() ||
    name.startsWith(" ") ||
    name.endsWith(" ")
  ) {
    throw new Error(
      `case name ${JSON.stringify(name).slice(0, 80)} is not a valid case name: one line of printable text, 1 to 300 characters, with no white space at either end`,
    );
  }
  return name;
}

function validateIdentifier(value, what) {
  if (typeof value !== "string" || !NAME_RE.test(value)) {
    throw new Error(
      `${what} ${JSON.stringify(value).slice(0, 80)} is not a plain identifier (letters, digits and _ . : / @ # [ ] ( ) = , + - with no spaces, starting with a letter, digit or _)`,
    );
  }
  return value;
}

function validateShortLabel(value, what) {
  if (typeof value !== "string") {
    throw new Error(`${what} must be a short string`);
  }
  if (value === "") {
    return value;
  }
  const check = isPrintableText(value);
  const collapsed = value.trim().replace(/ +/g, " ");
  if (!check.ok || check.count > 200 || collapsed !== value) {
    throw new Error(
      `${what} must be printable text of at most 200 characters without leading, trailing or repeated white space`,
    );
  }
  return value;
}

function formatUtcTimestamp(date = new Date()) {
  if (!(date instanceof Date) || Number.isNaN(date.getTime())) {
    throw new Error("measuredAt Date must be valid");
  }
  return date.toISOString().replace(/\.\d{3}Z$/, "Z");
}

function validateUtcTimestamp(value, what = "measured_at") {
  if (value instanceof Date) {
    return formatUtcTimestamp(value);
  }
  if (typeof value !== "string" || !UTC_RE.test(value)) {
    throw new Error(`${what} must look like 2026-01-31T12:00:00Z`);
  }
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime()) || formatUtcTimestamp(parsed) !== value) {
    throw new Error(`${what} is not a valid UTC timestamp: ${value}`);
  }
  return value;
}

function normalizeLabelMap(raw, what) {
  if (raw === undefined || raw === null) {
    return {};
  }
  if (typeof raw !== "object" || Array.isArray(raw)) {
    throw new Error(`${what} must be a plain object of short strings`);
  }
  const out = {};
  for (const key of Object.keys(raw).sort()) {
    validateIdentifier(key, `a key of ${what}`);
    if (RESERVED_LABEL_KEYS.has(key)) {
      throw new Error(`${what} must not use reserved key ${JSON.stringify(key)}`);
    }
    defineOwnProp(out, key, validateShortLabel(raw[key], `${what}.${key}`));
  }
  return out;
}

function normalizeCases(cases) {
  const entries = [];
  const seen = new Set();

  if (Array.isArray(cases)) {
    for (let idx = 0; idx < cases.length; idx += 1) {
      const entry = cases[idx];
      if (!Array.isArray(entry) || entry.length !== 2) {
        throw new Error(`cases[${idx}] must be a [caseName, status] tuple`);
      }
      const [name, status] = entry;
      validateCaseName(name);
      if (seen.has(name)) {
        throw new Error(`duplicate case name ${JSON.stringify(name)}`);
      }
      if (typeof status !== "string" || !STATUS_SET.has(status)) {
        throw new Error(
          `case ${JSON.stringify(name)} has invalid status ${JSON.stringify(status)}; must be pass, fail or skip`,
        );
      }
      seen.add(name);
      entries.push([name, status]);
    }
  } else if (cases instanceof Map) {
    for (const [name, status] of cases.entries()) {
      validateCaseName(name);
      if (typeof status !== "string" || !STATUS_SET.has(status)) {
        throw new Error(
          `case ${JSON.stringify(name)} has invalid status ${JSON.stringify(status)}; must be pass, fail or skip`,
        );
      }
      seen.add(name);
      entries.push([name, status]);
    }
  } else if (cases && typeof cases === "object") {
    for (const key of Object.keys(cases)) {
      const status = cases[key];
      validateCaseName(key);
      if (typeof status !== "string" || !STATUS_SET.has(status)) {
        throw new Error(
          `case ${JSON.stringify(key)} has invalid status ${JSON.stringify(status)}; must be pass, fail or skip`,
        );
      }
      seen.add(key);
      entries.push([key, status]);
    }
  } else {
    throw new Error("cases must be a non-empty object, Map, or array of [caseName, status] tuples");
  }

  if (entries.length === 0) {
    throw new Error("cases must be non-empty");
  }

  entries.sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
  const out = {};
  for (const [name, status] of entries) {
    defineOwnProp(out, name, status);
  }
  return { casesObj: out, caseSet: seen };
}

/**
 * Build and strictly validate a Wise Memory `sim.eval_result.v2` document.
 */
export function buildEvalDocument({
  evaluatorId,
  benchmarkId,
  cases,
  detail,
  instrument,
  labels,
  candidateRef = "",
  uncommittedEdits,
  measuredAt,
  statedByAuthor,
} = {}) {
  const validEvaluator = validateIdentifier(evaluatorId, "evaluator_id");
  const validBenchmark = validateIdentifier(benchmarkId, "benchmark_id");
  const { casesObj, caseSet } = normalizeCases(cases);

  let detailObj;
  if (detail !== undefined && detail !== null) {
    if (typeof detail !== "object" || Array.isArray(detail)) {
      throw new Error("detail must be a plain object mapping case names to shares like '4/5'");
    }
    const keys = Object.keys(detail).sort();
    if (keys.length > 0) {
      detailObj = {};
      for (const key of keys) {
        if (!caseSet.has(key)) {
          throw new Error(`detail references unknown case ${JSON.stringify(key)}`);
        }
        const share = detail[key];
        if (typeof share !== "string" || !SHARE_RE.test(share)) {
          throw new Error(
            `detail.${key} must be a share string such as '4/5' (got ${JSON.stringify(share)})`,
          );
        }
        defineOwnProp(detailObj, key, share);
      }
    }
  }

  const instObj = normalizeLabelMap(instrument, "instrument");
  const labelsObj = normalizeLabelMap(labels, "labels");
  for (const key of Object.keys(instObj)) {
    if (Object.prototype.hasOwnProperty.call(labelsObj, key)) {
      throw new Error(`instrument and labels must not share key ${JSON.stringify(key)}`);
    }
  }

  let validCandidateRef = "";
  if (candidateRef !== undefined && candidateRef !== null && candidateRef !== "") {
    validCandidateRef = validateIdentifier(candidateRef, "candidate_ref");
  }

  if (uncommittedEdits !== undefined && typeof uncommittedEdits !== "boolean") {
    throw new Error("uncommittedEdits must be a boolean");
  }

  const validMeasuredAt =
    measuredAt !== undefined && measuredAt !== null && measuredAt !== ""
      ? validateUtcTimestamp(measuredAt, "measured_at")
      : formatUtcTimestamp(new Date());

  const knownStated = new Set([
    "revision",
    "benchmark",
    ...Object.keys(instObj),
    ...Object.keys(labelsObj),
  ]);

  let statedList;
  if (statedByAuthor !== undefined) {
    if (!Array.isArray(statedByAuthor)) {
      throw new Error("statedByAuthor must be an array of strings");
    }
    const uniq = new Set();
    for (const entry of statedByAuthor) {
      if (typeof entry !== "string" || !knownStated.has(entry)) {
        throw new Error(
          `stated_by_author entry ${JSON.stringify(entry)} is not in allowed keys: ${[...knownStated].sort().join(", ")}`,
        );
      }
      uniq.add(entry);
    }
    statedList = [...uniq].sort();
  } else {
    const autoStated = new Set(["benchmark", ...Object.keys(labelsObj)]);
    if (validCandidateRef) {
      autoStated.add("revision");
    }
    statedList = [...autoStated].sort();
  }

  const doc = {
    schema: EVAL_SCHEMA,
    evaluator_id: validEvaluator,
    benchmark_id: validBenchmark,
    measured_at: validMeasuredAt,
    cases: casesObj,
  };
  if (detailObj) {
    doc.detail = detailObj;
  }
  if (Object.keys(instObj).length > 0) {
    doc.instrument = instObj;
  }
  if (Object.keys(labelsObj).length > 0) {
    doc.labels = labelsObj;
  }
  if (validCandidateRef) {
    doc.candidate_ref = validCandidateRef;
  }
  if (uncommittedEdits !== undefined) {
    doc.uncommitted_edits = uncommittedEdits;
  }
  if (statedList.length > 0) {
    doc.stated_by_author = statedList;
  }

  return doc;
}

function validateEvalDocumentObject(doc) {
  if (!doc || typeof doc !== "object" || Array.isArray(doc)) {
    throw new Error(`document is not a ${EVAL_SCHEMA} object`);
  }
  if (doc.schema !== EVAL_SCHEMA) {
    throw new Error(`document schema must be ${JSON.stringify(EVAL_SCHEMA)}`);
  }
  const keys = Object.keys(doc);
  for (const req of EVAL_REQUIRED_KEYS) {
    if (!Object.prototype.hasOwnProperty.call(doc, req)) {
      throw new Error(`document is missing required field ${JSON.stringify(req)}`);
    }
  }
  for (const key of keys) {
    if (!EVAL_ALLOWED_KEYS.has(key)) {
      throw new Error(`document contains unknown field ${JSON.stringify(key)}`);
    }
  }
  validateIdentifier(doc.evaluator_id, "evaluator_id");
  validateIdentifier(doc.benchmark_id, "benchmark_id");
  const { caseSet } = normalizeCases(doc.cases);

  if (doc.detail !== undefined) {
    if (!doc.detail || typeof doc.detail !== "object" || Array.isArray(doc.detail)) {
      throw new Error("document detail must be an object");
    }
    for (const [k, v] of Object.entries(doc.detail)) {
      if (!caseSet.has(k) || typeof v !== "string" || !SHARE_RE.test(v)) {
        throw new Error(`invalid detail entry for ${JSON.stringify(k)}`);
      }
    }
  }
  if (doc.measured_at !== undefined && doc.measured_at !== "") {
    validateUtcTimestamp(doc.measured_at, "measured_at");
  }
  if (doc.source_sha256 !== undefined && doc.source_sha256 !== "") {
    if (typeof doc.source_sha256 !== "string" || !SHA256_RE.test(doc.source_sha256)) {
      throw new Error("source_sha256 must be a 64-char lower-case hex sha256");
    }
  }
  if (doc.candidate_ref !== undefined && doc.candidate_ref !== "") {
    validateIdentifier(doc.candidate_ref, "candidate_ref");
  }
  if (doc.uncommitted_edits !== undefined && typeof doc.uncommitted_edits !== "boolean") {
    throw new Error("uncommitted_edits must be boolean");
  }
  const inst = normalizeLabelMap(doc.instrument, "instrument");
  const labels = normalizeLabelMap(doc.labels, "labels");
  for (const key of Object.keys(inst)) {
    if (Object.prototype.hasOwnProperty.call(labels, key)) {
      throw new Error(`instrument and labels share key ${JSON.stringify(key)}`);
    }
  }
  if (doc.stated_by_author !== undefined) {
    const known = new Set(["revision", "benchmark", ...Object.keys(inst), ...Object.keys(labels)]);
    if (!Array.isArray(doc.stated_by_author) || doc.stated_by_author.some((e) => typeof e !== "string" || !known.has(e))) {
      throw new Error("stated_by_author contains invalid entry");
    }
  }
  if (doc.metrics !== undefined) {
    if (!doc.metrics || typeof doc.metrics !== "object" || Array.isArray(doc.metrics)) {
      throw new Error("metrics must be an object");
    }
    const metricEntries = Object.entries(doc.metrics);
    if (metricEntries.length > 20) {
      throw new Error("metrics must have at most 20 entries");
    }
    for (const [k, v] of metricEntries) {
      validateIdentifier(k, "metrics key");
      if (typeof v !== "number" || !Number.isFinite(v) || v < 0 || v > 1e15) {
        throw new Error(`metrics.${k} must be a finite number in 0..1e15`);
      }
    }
  }
  if (doc.comparison !== undefined && doc.comparison !== null) {
    if (typeof doc.comparison !== "object" || Array.isArray(doc.comparison)) {
      throw new Error("comparison must be an object with rule and regressed");
    }
    const compKeys = Object.keys(doc.comparison).sort();
    if (compKeys.length !== 2 || compKeys[0] !== "regressed" || compKeys[1] !== "rule") {
      throw new Error("comparison must hold exactly rule and regressed");
    }
    validateIdentifier(doc.comparison.rule, "comparison.rule");
    if (doc.comparison.rule === "sim-default") {
      throw new Error("comparison.rule 'sim-default' is reserved");
    }
    if (
      !Array.isArray(doc.comparison.regressed) ||
      doc.comparison.regressed.some((c) => typeof c !== "string" || !caseSet.has(c))
    ) {
      throw new Error("comparison.regressed must list only known case names");
    }
  }
}

function verifySafeDirectoryChain(dirPath, label = "output parent directory") {
  const absDir = path.resolve(dirPath);
  const parsed = path.parse(absDir);
  const rel = absDir.slice(parsed.root.length);
  const segments = rel.split(path.sep).filter((s) => s.length > 0 && s !== ".");

  let current = parsed.root;
  let currentSt;
  try {
    currentSt = fs.lstatSync(current);
  } catch (err) {
    throw new Error(`${label} ${dirPath} is not accessible: ${err.message}`);
  }

  for (let i = 0; i < segments.length; i += 1) {
    const seg = segments[i];
    current = path.join(current, seg);
    let st;
    try {
      st = fs.lstatSync(current);
    } catch (err) {
      throw new Error(`${label} ${dirPath} is not accessible: ${err.message}`);
    }
    if (st.isSymbolicLink()) {
      const isMacAlias =
        process.platform === "darwin" && i === 0 && MACOS_SYSTEM_ROOT_SYMLINKS.has(seg);
      if (!isMacAlias) {
        throw new Error(
          `refusing to traverse symlinked ancestor ${label} ${current}`,
        );
      }
      const expectedTarget = path.join("/private", seg);
      const linkReal = fs.realpathSync(current);
      if (linkReal !== expectedTarget) {
        throw new Error(
          `refusing to traverse unexpected symlinked ancestor ${label} ${current}`,
        );
      }
      const realSt = fs.statSync(expectedTarget);
      if (!realSt.isDirectory()) {
        throw new Error(`${current} is not a directory`);
      }
      currentSt = realSt;
    } else if (!st.isDirectory()) {
      throw new Error(`${current} is not a directory`);
    } else {
      currentSt = st;
    }
  }

  const realPath = fs.realpathSync(absDir);
  const realSt = fs.lstatSync(realPath);
  if (!realSt.isDirectory() || realSt.dev !== currentSt.dev || realSt.ino !== currentSt.ino) {
    throw new Error(`${label} ${dirPath} changed identity during validation`);
  }

  return {
    absPath: absDir,
    realPath,
    dev: realSt.dev,
    ino: realSt.ino,
  };
}

function assertPinnedDirectoryUnchanged(parentDir, pinned, label = "output parent directory") {
  const current = verifySafeDirectoryChain(parentDir, label);
  if (
    current.realPath !== pinned.realPath ||
    current.dev !== pinned.dev ||
    current.ino !== pinned.ino
  ) {
    throw new Error(
      `${label} ${parentDir} changed realpath or inode during atomic publication`,
    );
  }
  const directSt = fs.lstatSync(pinned.realPath);
  if (!directSt.isDirectory() || directSt.dev !== pinned.dev || directSt.ino !== pinned.ino) {
    throw new Error(`${label} ${parentDir} inode changed during atomic publication`);
  }
}

function isInsideSimLogOrStore(absOut, storeDir) {
  const parentDir = path.dirname(absOut);
  const parsed = path.parse(parentDir);
  const segments = parentDir.slice(parsed.root.length).split(path.sep).filter(Boolean);
  if (segments.includes("sim-log") || path.basename(absOut) === "sim-log") {
    return true;
  }
  if (!storeDir) {
    return false;
  }
  const absStore = path.resolve(storeDir);
  const rel = path.relative(absStore, absOut);
  if (rel === "" || (!rel.startsWith("..") && !path.isAbsolute(rel))) {
    return true;
  }
  try {
    const storeSt = fs.statSync(absStore);
    let cur = parentDir;
    while (true) {
      try {
        const curSt = fs.statSync(cur);
        if (curSt.dev === storeSt.dev && curSt.ino === storeSt.ino) {
          return true;
        }
      } catch {
        // Ignore missing intermediate stat.
      }
      const next = path.dirname(cur);
      if (next === cur) {
        break;
      }
      cur = next;
    }
  } catch {
    // Store does not exist yet; lexical check already ran.
  }
  return false;
}

function ensureSafeParentDirectory(parentDir, label = "output parent directory", { createParent = false } = {}) {
  if (!createParent) {
    return verifySafeDirectoryChain(parentDir, label);
  }
  const absParent = path.resolve(parentDir);
  let exists = true;
  try {
    fs.lstatSync(absParent);
  } catch (err) {
    if (err?.code === "ENOENT") {
      exists = false;
    } else {
      throw new Error(`${label} ${parentDir} is not accessible: ${err.message}`);
    }
  }
  if (!exists) {
    const grandparent = path.dirname(absParent);
    const leafName = path.basename(absParent);
    if (!leafName || leafName === "." || leafName === ".." || grandparent === absParent) {
      throw new Error(`${label} ${parentDir} is not a valid directory path`);
    }
    const pinnedGrandparent = verifySafeDirectoryChain(grandparent, label);
    const targetDir = path.join(pinnedGrandparent.realPath, leafName);
    try {
      fs.mkdirSync(targetDir, { mode: 0o700 });
    } catch (err) {
      if (err?.code !== "EEXIST") {
        throw err;
      }
    }
    const createdSt = fs.lstatSync(targetDir);
    if (createdSt.isSymbolicLink()) {
      throw new Error(`refusing to traverse symlinked ${label} ${targetDir}`);
    }
    if (!createdSt.isDirectory()) {
      throw new Error(`${targetDir} is not a directory`);
    }
    if (process.platform !== "win32") {
      if (typeof process.getuid === "function" && createdSt.uid !== process.getuid()) {
        throw new Error(`${label} ${parentDir} is not owned by the current user`);
      }
      if ((createdSt.mode & 0o077) !== 0) {
        fs.chmodSync(targetDir, 0o700);
      }
    }
  }
  return verifySafeDirectoryChain(parentDir, label);
}

function _writeEvalSnapshotInternal(outputPath, doc, options = {}) {
  if (typeof outputPath !== "string" || !outputPath.trim() || outputPath.includes("\0")) {
    throw new Error("outputPath must be a non-empty file path string");
  }
  validateEvalDocumentObject(doc);

  const absOut = path.resolve(outputPath);
  const baseName = path.basename(absOut);
  if (!baseName || baseName === "." || baseName === "..") {
    throw new Error(`invalid snapshot output path: ${outputPath}`);
  }

  if (isInsideSimLogOrStore(absOut, options?.storeDir)) {
    throw new Error(
      `refusing to write eval snapshot ${outputPath} inside sim-log / store directory`,
    );
  }

  const parentDir = path.dirname(absOut);
  const pinnedParent = ensureSafeParentDirectory(parentDir, "output parent directory", {
    createParent: options?.createParent === true,
  });
  const targetPath = path.join(pinnedParent.realPath, baseName);

  if (isInsideSimLogOrStore(targetPath, options?.storeDir)) {
    throw new Error(
      `refusing to write eval snapshot ${outputPath} inside sim-log / store directory`,
    );
  }

  // Pin parent directory inode via an open read-only descriptor on POSIX so inode reuse cannot race.
  let parentFd = null;
  if (process.platform !== "win32") {
    const dirFlags =
      fs.constants.O_RDONLY |
      (fs.constants.O_DIRECTORY ?? 0) |
      (fs.constants.O_NOFOLLOW ?? 0);
    parentFd = fs.openSync(pinnedParent.realPath, dirFlags);
  }

  const payload = `${JSON.stringify(doc, null, 2)}\n`;
  const payloadBuffer = Buffer.from(payload, "utf8");
  const stageDir = path.join(
    pinnedParent.realPath,
    `.wisemem-stage-${crypto.randomBytes(8).toString("hex")}`,
  );
  const tmpFile = path.join(stageDir, "snapshot.json");
  let createdStageDir = false;
  let createdTmpFile = false;
  let atimeMs;
  let mtimeMs;

  try {
    if (parentFd !== null) {
      const pfdSt = fs.fstatSync(parentFd);
      if (pfdSt.dev !== pinnedParent.dev || pfdSt.ino !== pinnedParent.ino) {
        throw new Error(`output parent directory ${parentDir} changed inode while pinning`);
      }
    }

    let targetMode = 0o644;
    try {
      const outSt = fs.lstatSync(targetPath);
      if (outSt.isSymbolicLink()) {
        throw new Error(`refusing to overwrite symbolic link target ${outputPath}`);
      }
      if (!outSt.isFile()) {
        throw new Error(`output path ${outputPath} exists and is not a regular file`);
      }
      targetMode = outSt.mode & 0o777;
    } catch (err) {
      if (err?.code !== "ENOENT") {
        throw err;
      }
    }

    // Re-verify ancestor chain & realpath stability immediately before creating staging dir.
    assertPinnedDirectoryUnchanged(parentDir, pinnedParent, "output parent directory");

    fs.mkdirSync(stageDir, { mode: 0o700 });
    createdStageDir = true;
    const stageSt = fs.lstatSync(stageDir);
    if (stageSt.isSymbolicLink() || !stageSt.isDirectory()) {
      throw new Error("private staging directory check failed");
    }
    if (
      process.platform !== "win32" &&
      ((typeof process.getuid === "function" && stageSt.uid !== process.getuid()) ||
        (stageSt.mode & 0o077) !== 0)
    ) {
      throw new Error("private staging directory permissions check failed");
    }

    // Re-verify parent directory inode right after staging directory creation.
    assertPinnedDirectoryUnchanged(parentDir, pinnedParent, "output parent directory");

    const flags =
      fs.constants.O_WRONLY |
      fs.constants.O_CREAT |
      fs.constants.O_EXCL |
      (fs.constants.O_NOFOLLOW ?? 0);
    const fd = fs.openSync(tmpFile, flags, 0o600);
    createdTmpFile = true;
    try {
      fs.writeFileSync(fd, payloadBuffer);
      fs.fsyncSync(fd);
      const tmpSt = fs.fstatSync(fd);
      atimeMs = tmpSt.atimeMs;
      mtimeMs = tmpSt.mtimeMs;
      fs.fchmodSync(fd, targetMode);
    } finally {
      fs.closeSync(fd);
    }

    // Re-verify ancestor chain, pinned parent fd/inode, staging dir inode, and leaf immediately before rename.
    assertPinnedDirectoryUnchanged(parentDir, pinnedParent, "output parent directory");
    if (parentFd !== null) {
      const preRenamePfdSt = fs.fstatSync(parentFd);
      if (
        preRenamePfdSt.dev !== pinnedParent.dev ||
        preRenamePfdSt.ino !== pinnedParent.ino ||
        preRenamePfdSt.nlink === 0
      ) {
        throw new Error(`output parent directory ${parentDir} was replaced or unlinked before rename`);
      }
    }
    const preRenameStageSt = fs.lstatSync(stageDir);
    if (
      preRenameStageSt.isSymbolicLink() ||
      !preRenameStageSt.isDirectory() ||
      preRenameStageSt.dev !== stageSt.dev ||
      preRenameStageSt.ino !== stageSt.ino
    ) {
      throw new Error("private staging directory changed before rename");
    }
    try {
      const preRenameSt = fs.lstatSync(targetPath);
      if (preRenameSt.isSymbolicLink()) {
        throw new Error(`refusing to overwrite symbolic link target ${outputPath}`);
      }
      if (!preRenameSt.isFile()) {
        throw new Error(`output path ${outputPath} became a non-regular file before rename`);
      }
    } catch (err) {
      if (err?.code !== "ENOENT") {
        throw err;
      }
    }

    fs.renameSync(tmpFile, targetPath);
    createdTmpFile = false;
  } finally {
    if (createdTmpFile) {
      try {
        fs.unlinkSync(tmpFile);
      } catch {
        // Ignore cleanup failure.
      }
    }
    if (createdStageDir) {
      try {
        fs.rmdirSync(stageDir);
      } catch {
        // Ignore cleanup failure.
      }
    }
    if (parentFd !== null) {
      try {
        fs.closeSync(parentFd);
      } catch {
        // Ignore close failure.
      }
    }
  }

  return { outputPath: absOut, payloadBuffer, atimeMs, mtimeMs };
}

/**
 * Atomically write a validated `sim.eval_result.v2` snapshot to `outputPath`.
 * Refuses symlink targets, symlinked ancestors, and destinations inside `sim-log/`.
 */
export function writeEvalSnapshot(outputPath, doc, options = {}) {
  return _writeEvalSnapshotInternal(outputPath, doc, options).outputPath;
}

/**
 * Validate `wisememAgentBin` for optional `autoCapture`:
 * must be an explicit absolute path to a regular non-world-writable executable file
 * with no symlinked ancestors (never resolved via PATH).
 */
export function validateAutoCaptureBinary(binPath) {
  if (typeof binPath !== "string" || !binPath.trim() || binPath.includes("\0")) {
    throw new Error(
      "autoCapture requires an explicit absolute wisememAgentBin path (never resolved from PATH)",
    );
  }
  if (!path.isAbsolute(binPath)) {
    throw new Error(
      `wisememAgentBin must be an explicit absolute path (refusing relative or PATH-resolved binary ${JSON.stringify(binPath)})`,
    );
  }
  const parsed = path.parse(binPath);
  const rawSegments = binPath
    .slice(parsed.root.length)
    .split(path.sep)
    .filter((s) => s.length > 0 && s !== ".");
  if (rawSegments.length === 0 || rawSegments.includes("..")) {
    throw new Error(
      `wisememAgentBin ${binPath} must be a normalized absolute file path without '..' segments`,
    );
  }
  const binDir = path.dirname(binPath);
  const binBase = path.basename(binPath);
  const pinnedDir = verifySafeDirectoryChain(binDir, "wisememAgentBin ancestor directory");
  const realBinPath = path.join(pinnedDir.realPath, binBase);

  let lst;
  try {
    lst = fs.lstatSync(realBinPath);
  } catch (err) {
    throw new Error(`wisememAgentBin ${binPath} does not exist or cannot be stat'd: ${err.message}`);
  }
  if (lst.isSymbolicLink()) {
    throw new Error(`wisememAgentBin ${binPath} must be a regular executable file, not a symbolic link`);
  }
  if (!lst.isFile()) {
    throw new Error(`wisememAgentBin ${binPath} is not a regular file`);
  }
  if (process.platform !== "win32" && (lst.mode & 0o002) !== 0) {
    throw new Error(`wisememAgentBin ${binPath} must not be world-writable`);
  }
  try {
    fs.accessSync(realBinPath, fs.constants.X_OK);
  } catch (err) {
    throw new Error(`wisememAgentBin ${binPath} is not executable: ${err.message}`);
  }
  return realBinPath;
}

/**
 * Build a minimal non-secret allowlisted environment for `autoCapture` subprocesses.
 * Explicitly excludes sync credentials such as `WISEMEM_TOKEN`.
 */
export function buildSafeAutoCaptureEnv(sourceEnv = process.env) {
  const safeEnv = {};
  if (!sourceEnv || typeof sourceEnv !== "object") {
    return safeEnv;
  }
  for (const [key, val] of Object.entries(sourceEnv)) {
    if (typeof val !== "string") {
      continue;
    }
    if (ALLOWED_ENV_KEYS.has(key)) {
      defineOwnProp(safeEnv, key, val);
    }
  }
  return safeEnv;
}

/**
 * Invoke an explicitly configured absolute `wisememAgentBin` safely via `spawnSync`
 * with argv array (shell: false), explicit `--repo-root`, minimal non-secret env
 * allowlist, timeout, maxBuffer, and SIGKILL.
 */
export function runAutoCapture({
  wisememAgentBin,
  outputPath,
  storePath = "sim-log",
  stateDir = DEFAULT_STATE_DIR,
  repoRoot = process.cwd(),
  ignoreDirty = [],
  timeoutMs = DEFAULT_AUTOCAPTURE_TIMEOUT_MS,
  maxBuffer = DEFAULT_AUTOCAPTURE_MAX_BUFFER,
  extraArgs = [],
  env = process.env,
}) {
  const validatedBin = validateAutoCaptureBinary(wisememAgentBin);
  if (typeof timeoutMs !== "number" || !Number.isFinite(timeoutMs) || timeoutMs <= 0) {
    throw new Error("autoCapture timeoutMs must be a positive finite number");
  }
  if (typeof maxBuffer !== "number" || !Number.isFinite(maxBuffer) || maxBuffer <= 0) {
    throw new Error("autoCapture maxBuffer must be a positive finite number");
  }
  if (!Array.isArray(extraArgs) || extraArgs.some((arg) => typeof arg !== "string")) {
    throw new Error("autoCapture extraArgs must be an array of strings");
  }
  if (
    !Array.isArray(ignoreDirty) ||
    ignoreDirty.some((p) => typeof p !== "string" || !p.trim() || p.includes("\0"))
  ) {
    throw new Error("autoCapture ignoreDirty must be an array of non-empty path strings");
  }
  const effectiveRepoRoot =
    repoRoot === undefined || repoRoot === null || repoRoot === "" ? process.cwd() : repoRoot;
  if (
    typeof effectiveRepoRoot !== "string" ||
    !effectiveRepoRoot.trim() ||
    effectiveRepoRoot.includes("\0")
  ) {
    throw new Error("autoCapture repoRoot must be a non-empty path string");
  }
  const resolvedRepoRoot = path.resolve(effectiveRepoRoot);

  const ignoreDirtyArgs = [];
  for (const dirtyPath of ignoreDirty) {
    ignoreDirtyArgs.push("--ignore-dirty", String(dirtyPath));
  }

  const argv = [
    "--store",
    String(storePath),
    "capture-test",
    "--state-dir",
    String(stateDir),
    "--repo-root",
    resolvedRepoRoot,
    "--results",
    String(outputPath),
    "--format",
    "eval-json",
    ...ignoreDirtyArgs,
    ...extraArgs,
  ];

  const proc = spawnSync(validatedBin, argv, {
    shell: false,
    env: buildSafeAutoCaptureEnv(env),
    timeout: timeoutMs,
    maxBuffer,
    killSignal: "SIGKILL",
    encoding: "utf8",
    windowsHide: true,
  });

  return {
    ok: !proc.error && proc.status === 0,
    status: proc.status,
    signal: proc.signal,
    stdout: proc.stdout ?? "",
    stderr: proc.stderr ?? "",
    error: proc.error ?? null,
    argv,
  };
}

function runAutoCaptureWithImmutableSnapshot({
  payloadBuffer,
  atimeMs,
  mtimeMs,
  basename,
  wisememAgentBin,
  storePath,
  stateDir,
  repoRoot,
  ignoreDirty = [],
  timeoutMs,
  maxBuffer,
  extraArgs,
}) {
  // Validate binary before creating any temp directory.
  validateAutoCaptureBinary(wisememAgentBin);

  const tmpRoot = fs.realpathSync(os.tmpdir());
  const privateDir = fs.mkdtempSync(path.join(tmpRoot, "wisemem-capture-"));
  try {
    if (process.platform !== "win32") {
      fs.chmodSync(privateDir, 0o700);
    }
    const safeBase =
      basename &&
      !basename.includes("/") &&
      !basename.includes("\\") &&
      basename !== "." &&
      basename !== ".."
        ? basename
        : "snapshot.eval.json";
    const snapshotPath = path.join(privateDir, safeBase);
    const flags =
      fs.constants.O_WRONLY |
      fs.constants.O_CREAT |
      fs.constants.O_EXCL |
      (fs.constants.O_NOFOLLOW ?? 0);
    const fd = fs.openSync(snapshotPath, flags, 0o600);
    try {
      fs.writeFileSync(fd, payloadBuffer);
      fs.fsyncSync(fd);
      if (typeof atimeMs === "number" && typeof mtimeMs === "number") {
        fs.futimesSync(fd, atimeMs / 1000, mtimeMs / 1000);
      }
    } finally {
      fs.closeSync(fd);
    }

    return runAutoCapture({
      wisememAgentBin,
      outputPath: snapshotPath,
      storePath,
      stateDir,
      repoRoot,
      ignoreDirty,
      timeoutMs,
      maxBuffer,
      extraArgs,
    });
  } finally {
    try {
      fs.rmSync(privateDir, { recursive: true, force: true });
    } catch {
      // Ignore cleanup failure.
    }
  }
}

function toPosixRelative(filePath, rootDir) {
  if (!filePath || typeof filePath !== "string") {
    return "";
  }
  let display = filePath;
  if (rootDir && path.isAbsolute(filePath)) {
    const rel = path.relative(rootDir, filePath);
    if (rel && !rel.startsWith("..") && !path.isAbsolute(rel)) {
      display = rel;
    }
  }
  return display.split(path.sep).join("/");
}

function mapVitestState(state, mode) {
  if (state === "fail" || state === "failed") {
    return "fail";
  }
  if (state === "pass" || state === "passed") {
    return "pass";
  }
  if (state === "skip" || state === "skipped" || state === "todo") {
    return "skip";
  }
  if (mode === "skip" || mode === "todo") {
    return "skip";
  }
  return null;
}

function sanitizeInstrumentValue(val) {
  if (typeof val !== "string") {
    return "";
  }
  return val.trim().replace(/\s+/g, " ").slice(0, 200);
}

function emitWarning(prefix, message) {
  try {
    process.stderr.write(`${prefix}: ${message}\n`);
  } catch {
    // Never fail if stderr is closed.
  }
}

/**
 * Vitest reporter (compatible with Vitest v2, v3, and v4 task/module lifecycles).
 */
export class WiseMemVitestReporter {
  constructor(options = {}) {
    const stateDir = options.stateDir ?? DEFAULT_STATE_DIR;
    const explicitOutput = options.outputPath ?? options.output;
    const usingDefaultOutput =
      explicitOutput === undefined || explicitOutput === null || explicitOutput === "";
    const defaultOutputPath =
      stateDir === DEFAULT_STATE_DIR
        ? `${DEFAULT_STATE_DIR}/${DEFAULT_VITEST_OUTPUT_BASENAME}`
        : path.join(stateDir, DEFAULT_VITEST_OUTPUT_BASENAME);
    const effectiveOutput = usingDefaultOutput ? defaultOutputPath : explicitOutput;
    this._createOutputParent =
      usingDefaultOutput || path.normalize(String(effectiveOutput)) === path.normalize(defaultOutputPath);
    this.options = {
      outputPath: effectiveOutput,
      evaluatorId: options.evaluatorId ?? "vitest",
      benchmarkId: options.benchmarkId ?? "vitest-suite",
      candidateRef: options.candidateRef ?? "",
      rootDir: options.rootDir ?? "",
      repoRoot: options.repoRoot ?? "",
      instrument: options.instrument ?? {},
      labels: options.labels,
      storePath: options.storePath ?? "sim-log",
      stateDir,
      autoCapture: options.autoCapture === true,
      wisememAgentBin: options.wisememAgentBin ?? "",
      autoCaptureTimeoutMs: options.autoCaptureTimeoutMs ?? DEFAULT_AUTOCAPTURE_TIMEOUT_MS,
      autoCaptureMaxBuffer: options.autoCaptureMaxBuffer ?? DEFAULT_AUTOCAPTURE_MAX_BUFFER,
      autoCaptureExtraArgs: options.autoCaptureExtraArgs ?? [],
    };
    this._vitest = null;
    this._resetRunState();
  }

  _resetRunState() {
    this._emitted = false;
    this._streamedEntries = [];
    this._streamedSeen = new Set();
    this._streamedDuplicate = null;
    this._streamedIncomplete = null;
    this.lastResult = null;
    this.lastError = null;
    this.lastCaptureResult = null;
  }

  onInit(ctx) {
    this._vitest = ctx ?? null;
    this._resetRunState();
  }

  onTestRunStart() {
    this._resetRunState();
  }

  /**
   * Vitest v2 watch-mode rerun hook: reset per-run state so subsequent watch runs
   * emit fresh snapshots cleanly (even after a prior refusal or completion).
   */
  onWatcherRerun(_files, _trigger) {
    this._resetRunState();
  }

  _resolveRootDir() {
    if (this.options.rootDir) {
      return this.options.rootDir;
    }
    return this._vitest?.config?.root || process.cwd();
  }

  _buildVitestCaseNameFromTestCase(testCase) {
    const rootDir = this._resolveRootDir();
    const mod = testCase?.module;
    const modLabel =
      mod?.relativeModuleId ||
      toPosixRelative(mod?.moduleId || testCase?.file?.filepath || testCase?.file?.name || "", rootDir);

    const suiteParts = [];
    let parent = testCase?.parent;
    while (parent && parent.type === "suite") {
      if (parent.name) {
        suiteParts.unshift(parent.name);
      }
      parent = parent.parent;
    }

    if (suiteParts.length > 0 && typeof testCase?.name === "string") {
      return [modLabel, ...suiteParts, testCase.name].filter(Boolean).join(" :: ");
    }
    const leaf =
      typeof testCase?.fullName === "string" && testCase.fullName
        ? testCase.fullName
        : testCase?.name ?? "";
    return [modLabel, leaf].filter(Boolean).join(" :: ");
  }

  /**
   * Vitest v3/v4 per-test callback.
   */
  onTestCaseResult(testCase) {
    try {
      const fullName = this._buildVitestCaseNameFromTestCase(testCase);
      const rawResult =
        typeof testCase?.result === "function" ? testCase.result() : testCase?.result;
      const mode = testCase?.options?.mode ?? testCase?.mode;
      const state = rawResult?.state;
      const status = mapVitestState(state, mode);
      if (status === null) {
        if (!this._streamedIncomplete) {
          this._streamedIncomplete = `incomplete test case ${JSON.stringify(fullName)} (state=${JSON.stringify(state)})`;
        }
        return;
      }
      if (this._streamedSeen.has(fullName)) {
        if (!this._streamedDuplicate) {
          this._streamedDuplicate = fullName;
        }
        return;
      }
      this._streamedSeen.add(fullName);
      this._streamedEntries.push([fullName, status]);
    } catch (err) {
      if (!this._streamedIncomplete) {
        this._streamedIncomplete = err.message;
      }
    }
  }

  _walkClassicTasks(tasks, prefixParts, inheritedMode, entries, seen, errors) {
    let sawTest = false;
    let sawFailedTest = false;
    for (const task of tasks) {
      if (!task || typeof task !== "object") {
        continue;
      }
      const taskMode =
        task.mode === "skip" || task.mode === "todo" ? task.mode : inheritedMode;
      const isSuite = task.type === "suite" || Array.isArray(task.tasks);
      if (isSuite) {
        const suiteErrors = task.result?.errors;
        if (Array.isArray(suiteErrors) && suiteErrors.length > 0) {
          errors.push(`suite error in ${JSON.stringify(task.name || "<suite>")}`);
        }
        const suiteState = task.result?.state;
        if (INCOMPLETE_VITEST_STATES.has(suiteState)) {
          errors.push(
            `suite ${JSON.stringify(task.name || "<suite>")} did not finish (state=${JSON.stringify(suiteState)})`,
          );
        }
        const nextPrefix = task.name ? [...prefixParts, task.name] : prefixParts;
        const child = this._walkClassicTasks(
          task.tasks ?? [],
          nextPrefix,
          taskMode,
          entries,
          seen,
          errors,
        );
        if (child.sawTest) {
          sawTest = true;
        }
        if (child.sawFailedTest) {
          sawFailedTest = true;
        }
        if (
          (suiteState === "fail" || suiteState === "failed") &&
          !child.sawFailedTest &&
          (!suiteErrors || suiteErrors.length === 0)
        ) {
          errors.push(`suite ${JSON.stringify(task.name || "<suite>")} failed without a failing test`);
        }
      } else {
        sawTest = true;
        const fullName = [...prefixParts, task.name].filter(Boolean).join(" :: ");
        const status = mapVitestState(task.result?.state, taskMode);
        if (status === null) {
          errors.push(
            `incomplete test ${JSON.stringify(fullName)} (state=${JSON.stringify(task.result?.state)})`,
          );
          continue;
        }
        if (seen.has(fullName)) {
          errors.push(`duplicate test name ${JSON.stringify(fullName)}`);
          continue;
        }
        if (status === "fail") {
          sawFailedTest = true;
        }
        seen.add(fullName);
        entries.push([fullName, status]);
      }
    }
    return { sawTest, sawFailedTest };
  }

  _walkModuleChildren(children, prefixParts, inheritedMode, entries, seen, errors) {
    let sawTest = false;
    let sawFailedTest = false;
    const iterable =
      typeof children?.[Symbol.iterator] === "function"
        ? children
        : Array.isArray(children)
          ? children
          : [];
    for (const node of iterable) {
      if (!node || typeof node !== "object") {
        continue;
      }
      const rawMode = node.options?.mode ?? node.mode;
      const effectiveMode =
        rawMode === "skip" || rawMode === "todo" ? rawMode : inheritedMode;
      if (node.type === "suite" || node.children) {
        const nodeErrors = typeof node.errors === "function" ? node.errors() : node.errors;
        if (Array.isArray(nodeErrors) && nodeErrors.length > 0) {
          errors.push(`suite error in ${JSON.stringify(node.name || "<suite>")}`);
        }
        const suiteState = typeof node.state === "function" ? node.state() : node.result?.state;
        if (INCOMPLETE_VITEST_STATES.has(suiteState)) {
          errors.push(
            `suite ${JSON.stringify(node.name || "<suite>")} did not finish (state=${JSON.stringify(suiteState)})`,
          );
        }
        const nextPrefix = node.name ? [...prefixParts, node.name] : prefixParts;
        const child = this._walkModuleChildren(
          node.children,
          nextPrefix,
          effectiveMode,
          entries,
          seen,
          errors,
        );
        if (child.sawTest) {
          sawTest = true;
        }
        if (child.sawFailedTest) {
          sawFailedTest = true;
        }
        if (
          (suiteState === "fail" || suiteState === "failed") &&
          !child.sawFailedTest &&
          (!nodeErrors || nodeErrors.length === 0)
        ) {
          errors.push(`suite ${JSON.stringify(node.name || "<suite>")} failed without a failing test`);
        }
      } else {
        sawTest = true;
        const fullName = [...prefixParts, node.name].filter(Boolean).join(" :: ");
        const rawResult = typeof node.result === "function" ? node.result() : node.result;
        const status = mapVitestState(rawResult?.state, effectiveMode);
        if (status === null) {
          errors.push(
            `incomplete test ${JSON.stringify(fullName)} (state=${JSON.stringify(rawResult?.state)})`,
          );
          continue;
        }
        if (seen.has(fullName)) {
          errors.push(`duplicate test name ${JSON.stringify(fullName)}`);
          continue;
        }
        if (status === "fail") {
          sawFailedTest = true;
        }
        seen.add(fullName);
        entries.push([fullName, status]);
      }
    }
    return { sawTest, sawFailedTest };
  }

  _finalize(entries, errors) {
    if (this._emitted) {
      return;
    }
    this._emitted = true;

    try {
      if (errors.length > 0) {
        throw new Error(`refusing to write incomplete Vitest snapshot: ${errors.join("; ")}`);
      }
      if (entries.length === 0) {
        throw new Error("refusing to write empty Vitest snapshot: no test cases recorded");
      }

      const instrument = {
        node_version: sanitizeInstrumentValue(process.version),
      };
      const vitestVersion = this._vitest?.version;
      if (typeof vitestVersion === "string" && vitestVersion.trim()) {
        instrument.vitest_version = sanitizeInstrumentValue(vitestVersion);
      }
      if (this.options.instrument && typeof this.options.instrument === "object") {
        for (const [k, v] of Object.entries(this.options.instrument)) {
          instrument[k] = v;
        }
      }

      const doc = buildEvalDocument({
        evaluatorId: this.options.evaluatorId,
        benchmarkId: this.options.benchmarkId,
        cases: entries,
        instrument,
        labels: this.options.labels,
        candidateRef: this.options.candidateRef,
      });

      const written = _writeEvalSnapshotInternal(this.options.outputPath, doc, {
        storeDir: this.options.storePath,
        createParent: this._createOutputParent === true,
      });
      this.lastResult = { outputPath: written.outputPath, document: doc };
      this.lastError = null;

      if (this.options.autoCapture === true) {
        try {
          const cap = runAutoCaptureWithImmutableSnapshot({
            payloadBuffer: written.payloadBuffer,
            atimeMs: written.atimeMs,
            mtimeMs: written.mtimeMs,
            basename: path.basename(written.outputPath),
            wisememAgentBin: this.options.wisememAgentBin,
            storePath: this.options.storePath,
            stateDir: this.options.stateDir,
            repoRoot: this.options.repoRoot || this._resolveRootDir(),
            ignoreDirty: [written.outputPath],
            timeoutMs: this.options.autoCaptureTimeoutMs,
            maxBuffer: this.options.autoCaptureMaxBuffer,
            extraArgs: this.options.autoCaptureExtraArgs,
          });
          this.lastCaptureResult = cap;
          if (!cap.ok) {
            emitWarning(
              "wisemem-vitest-reporter",
              `autoCapture finished non-zero (fail-open, status=${cap.status}, signal=${cap.signal}${cap.error ? `, error=${cap.error.message}` : ""})`,
            );
          }
        } catch (capErr) {
          this.lastCaptureResult = { ok: false, error: capErr };
          emitWarning("wisemem-vitest-reporter", `autoCapture skipped (fail-open): ${capErr.message}`);
        }
      }
    } catch (err) {
      this.lastError = err;
      this.lastResult = null;
      emitWarning("wisemem-vitest-reporter", err.message);
    }
  }

  /**
   * Vitest v3/v4 run completion hook.
   */
  onTestRunEnd(testModules = [], unhandledErrors = [], reason) {
    if (this._emitted) {
      return;
    }
    const errors = [];
    if (reason && reason !== "passed" && reason !== "failed") {
      errors.push(`abnormal Vitest end reason ${JSON.stringify(reason)}`);
    }
    if (Array.isArray(unhandledErrors) && unhandledErrors.length > 0) {
      errors.push(`${unhandledErrors.length} unhandled error(s)`);
    }
    const ctxUnhandled = this._vitest?.state?.getUnhandledErrors?.();
    if (Array.isArray(ctxUnhandled) && ctxUnhandled.length > 0) {
      errors.push(`${ctxUnhandled.length} unhandled Vitest state error(s)`);
    }
    if (this._streamedDuplicate) {
      errors.push(`duplicate test name ${JSON.stringify(this._streamedDuplicate)}`);
    }
    if (this._streamedIncomplete) {
      errors.push(this._streamedIncomplete);
    }

    const entries = [];
    const seen = new Set();
    const rootDir = this._resolveRootDir();
    let anyFailedTest = false;

    if (Array.isArray(testModules) && testModules.length > 0) {
      for (const mod of testModules) {
        if (!mod || typeof mod !== "object") {
          continue;
        }
        const modLabel =
          mod.relativeModuleId ||
          toPosixRelative(mod.moduleId || mod.filepath || mod.name || "", rootDir);
        const modErrors = typeof mod.errors === "function" ? mod.errors() : mod.result?.errors;
        if (Array.isArray(modErrors) && modErrors.length > 0) {
          errors.push(`module error in ${JSON.stringify(modLabel || "<module>")}`);
        }
        const modState = typeof mod.state === "function" ? mod.state() : mod.result?.state;
        const modMode = mod.options?.mode ?? mod.mode;
        const isSkippedMod =
          modMode === "skip" ||
          modMode === "todo" ||
          modState === "skip" ||
          modState === "skipped" ||
          modState === "todo";
        let child;
        if (mod.children) {
          child = this._walkModuleChildren(
            mod.children,
            modLabel ? [modLabel] : [],
            modMode,
            entries,
            seen,
            errors,
          );
        } else if (Array.isArray(mod.tasks)) {
          child = this._walkClassicTasks(
            mod.tasks,
            modLabel ? [modLabel] : [],
            mod.mode,
            entries,
            seen,
            errors,
          );
        } else {
          child = { sawTest: false, sawFailedTest: false };
        }
        if (child.sawFailedTest) {
          anyFailedTest = true;
        }
        if (INCOMPLETE_VITEST_STATES.has(modState)) {
          errors.push(
            `module ${JSON.stringify(modLabel || "<module>")} did not finish (state=${JSON.stringify(modState)})`,
          );
        } else if (
          (modState === "failed" || modState === "fail") &&
          !child.sawFailedTest &&
          (!modErrors || modErrors.length === 0)
        ) {
          errors.push(`module ${JSON.stringify(modLabel || "<module>")} failed without a failing test`);
        } else if (
          !isSkippedMod &&
          !child.sawTest &&
          modState !== "passed" &&
          modState !== "pass" &&
          (!modErrors || modErrors.length === 0)
        ) {
          errors.push(
            `module ${JSON.stringify(modLabel || "<module>")} did not execute any tests (state=${JSON.stringify(modState)})`,
          );
        }
      }
    } else if (this._streamedEntries.length > 0) {
      for (const entry of this._streamedEntries) {
        entries.push(entry);
        if (entry[1] === "fail") {
          anyFailedTest = true;
        }
      }
    }

    if (reason === "failed" && !anyFailedTest) {
      errors.push('Vitest run ended with reason "failed" but recorded no failing test cases');
    }

    this._finalize(entries, errors);
  }

  /**
   * Vitest v2/v3 run completion hook.
   */
  onFinished(files = [], errors = []) {
    if (this._emitted) {
      return;
    }
    const refusalErrors = [];
    if (Array.isArray(errors) && errors.length > 0) {
      refusalErrors.push(`${errors.length} unhandled error(s)`);
    }
    const ctxUnhandled = this._vitest?.state?.getUnhandledErrors?.();
    if (Array.isArray(ctxUnhandled) && ctxUnhandled.length > 0) {
      refusalErrors.push(`${ctxUnhandled.length} unhandled Vitest state error(s)`);
    }
    if (this._streamedDuplicate) {
      refusalErrors.push(`duplicate test name ${JSON.stringify(this._streamedDuplicate)}`);
    }
    if (this._streamedIncomplete) {
      refusalErrors.push(this._streamedIncomplete);
    }

    const entries = [];
    const seen = new Set();
    const rootDir = this._resolveRootDir();

    if (Array.isArray(files) && files.length > 0) {
      for (const file of files) {
        if (!file || typeof file !== "object") {
          continue;
        }
        const fileLabel = toPosixRelative(file.filepath || file.name || "", rootDir);
        const fileErrors = file.result?.errors;
        if (Array.isArray(fileErrors) && fileErrors.length > 0) {
          refusalErrors.push(`file error in ${JSON.stringify(fileLabel || "<file>")}`);
        }
        const fileState = file.result?.state;
        const fileMode = file.mode;
        const isSkippedFile =
          fileMode === "skip" ||
          fileMode === "todo" ||
          fileState === "skip" ||
          fileState === "skipped" ||
          fileState === "todo";
        const child = this._walkClassicTasks(
          file.tasks ?? [],
          fileLabel ? [fileLabel] : [],
          file.mode,
          entries,
          seen,
          refusalErrors,
        );
        if (INCOMPLETE_VITEST_STATES.has(fileState)) {
          refusalErrors.push(
            `file ${JSON.stringify(fileLabel || "<file>")} did not finish (state=${JSON.stringify(fileState)})`,
          );
        } else if (
          (fileState === "fail" || fileState === "failed") &&
          !child.sawFailedTest &&
          (!fileErrors || fileErrors.length === 0)
        ) {
          refusalErrors.push(
            `file ${JSON.stringify(fileLabel || "<file>")} failed without a failing test`,
          );
        } else if (
          !isSkippedFile &&
          !child.sawTest &&
          fileState !== "pass" &&
          fileState !== "passed" &&
          (!fileErrors || fileErrors.length === 0)
        ) {
          refusalErrors.push(
            `file ${JSON.stringify(fileLabel || "<file>")} did not execute any tests (state=${JSON.stringify(fileState)})`,
          );
        }
      }
    } else if (this._streamedEntries.length > 0) {
      for (const entry of this._streamedEntries) {
        entries.push(entry);
      }
    }

    this._finalize(entries, refusalErrors);
  }
}

const WISEMEM_OPTION_KEYS = new Set([
  "outputPath",
  "output",
  "evaluatorId",
  "benchmarkId",
  "candidateRef",
  "repoRoot",
  "instrument",
  "labels",
  "storePath",
  "stateDir",
  "autoCapture",
  "wisememAgentBin",
  "autoCaptureTimeoutMs",
  "autoCaptureMaxBuffer",
  "autoCaptureExtraArgs",
  "jestVersion",
]);

function mapJestStatus(status) {
  if (status === "passed") {
    return "pass";
  }
  if (status === "failed") {
    return "fail";
  }
  if (
    status === "pending" ||
    status === "skipped" ||
    status === "todo" ||
    status === "disabled"
  ) {
    return "skip";
  }
  return null;
}

/**
 * Jest custom reporter emitting strict `sim.eval_result.v2` snapshots.
 * Supports both Jest's `(globalConfig, reporterOptions)` and standalone `(options)` calls.
 */
export class WiseMemJestReporter {
  constructor(globalConfigOrOptions = {}, reporterOptions) {
    let globalConfig = {};
    let opts = {};
    if (reporterOptions !== undefined) {
      globalConfig = globalConfigOrOptions ?? {};
      opts = reporterOptions ?? {};
    } else if (
      globalConfigOrOptions &&
      typeof globalConfigOrOptions === "object" &&
      Object.keys(globalConfigOrOptions).some((k) => WISEMEM_OPTION_KEYS.has(k))
    ) {
      opts = globalConfigOrOptions;
    } else {
      globalConfig = globalConfigOrOptions ?? {};
    }

    this._globalConfig = globalConfig;
    const stateDir = opts.stateDir ?? DEFAULT_STATE_DIR;
    const explicitOutput = opts.outputPath ?? opts.output;
    const usingDefaultOutput =
      explicitOutput === undefined || explicitOutput === null || explicitOutput === "";
    const defaultOutputPath =
      stateDir === DEFAULT_STATE_DIR
        ? `${DEFAULT_STATE_DIR}/${DEFAULT_JEST_OUTPUT_BASENAME}`
        : path.join(stateDir, DEFAULT_JEST_OUTPUT_BASENAME);
    const effectiveOutput = usingDefaultOutput ? defaultOutputPath : explicitOutput;
    this._createOutputParent =
      usingDefaultOutput || path.normalize(String(effectiveOutput)) === path.normalize(defaultOutputPath);
    this.options = {
      outputPath: effectiveOutput,
      evaluatorId: opts.evaluatorId ?? "jest",
      benchmarkId: opts.benchmarkId ?? "jest-suite",
      candidateRef: opts.candidateRef ?? "",
      rootDir: opts.rootDir ?? globalConfig.rootDir ?? "",
      repoRoot: opts.repoRoot ?? "",
      jestVersion: opts.jestVersion ?? "",
      instrument: opts.instrument ?? {},
      labels: opts.labels,
      storePath: opts.storePath ?? "sim-log",
      stateDir,
      autoCapture: opts.autoCapture === true,
      wisememAgentBin: opts.wisememAgentBin ?? "",
      autoCaptureTimeoutMs: opts.autoCaptureTimeoutMs ?? DEFAULT_AUTOCAPTURE_TIMEOUT_MS,
      autoCaptureMaxBuffer: opts.autoCaptureMaxBuffer ?? DEFAULT_AUTOCAPTURE_MAX_BUFFER,
      autoCaptureExtraArgs: opts.autoCaptureExtraArgs ?? [],
    };
    this._resetRunState();
  }

  _resetRunState() {
    this._suiteResults = [];
    this.lastResult = null;
    this.lastError = null;
    this.lastCaptureResult = null;
  }

  onRunStart() {
    this._resetRunState();
  }

  onTestResult(_test, testResult) {
    if (testResult && typeof testResult === "object") {
      this._suiteResults.push(testResult);
    }
  }

  onRunComplete(_contexts, results) {
    try {
      const refusalErrors = [];
      if (!results || typeof results !== "object") {
        throw new Error("refusing to write Jest snapshot: missing aggregated results");
      }
      if (results.wasInterrupted === true) {
        refusalErrors.push("Jest run was interrupted");
      }
      if (typeof results.numRuntimeErrorTestSuites === "number" && results.numRuntimeErrorTestSuites > 0) {
        refusalErrors.push(`${results.numRuntimeErrorTestSuites} test suite(s) had runtime/exec errors`);
      }

      const suites = Array.isArray(results.testResults) && results.testResults.length > 0
        ? results.testResults
        : this._suiteResults;

      if (!Array.isArray(suites) || suites.length === 0) {
        refusalErrors.push("no test suites executed");
      }

      if (
        typeof results.numTotalTestSuites === "number" &&
        results.numTotalTestSuites > 0 &&
        suites.length < results.numTotalTestSuites
      ) {
        refusalErrors.push(
          `only ${suites.length} of ${results.numTotalTestSuites} test suite(s) completed`,
        );
      }

      const rootDir = this.options.rootDir || process.cwd();
      const entries = [];
      const seen = new Set();

      for (const suite of suites) {
        if (!suite || typeof suite !== "object") {
          continue;
        }
        const fileLabel = toPosixRelative(suite.testFilePath || "", rootDir);
        if (suite.testExecError) {
          refusalErrors.push(`testExecError in ${JSON.stringify(fileLabel || "<suite>")}`);
          continue;
        }
        const assertions = Array.isArray(suite.testResults)
          ? suite.testResults
          : Array.isArray(suite.assertionResults)
            ? suite.assertionResults
            : [];

        if (suite.failureMessage && assertions.length === 0) {
          refusalErrors.push(`suite failed with zero assertions in ${JSON.stringify(fileLabel || "<suite>")}`);
          continue;
        }

        for (const assertion of assertions) {
          if (!assertion || typeof assertion !== "object") {
            continue;
          }
          let parts;
          if (Array.isArray(assertion.ancestorTitles) && typeof assertion.title === "string") {
            parts = [fileLabel, ...assertion.ancestorTitles, assertion.title];
          } else if (typeof assertion.fullName === "string" && assertion.fullName) {
            parts = [fileLabel, assertion.fullName];
          } else {
            parts = [fileLabel, assertion.title ?? ""];
          }
          const fullName = parts.filter(Boolean).join(" :: ");
          const status = mapJestStatus(assertion.status);
          if (status === null) {
            refusalErrors.push(
              `incomplete or unsupported assertion status ${JSON.stringify(assertion.status)} for ${JSON.stringify(fullName)}`,
            );
            continue;
          }
          if (seen.has(fullName)) {
            refusalErrors.push(`duplicate test name ${JSON.stringify(fullName)}`);
            continue;
          }
          seen.add(fullName);
          entries.push([fullName, status]);
        }
      }

      if (
        typeof results.numTotalTests === "number" &&
        results.numTotalTests > 0 &&
        entries.length < results.numTotalTests &&
        refusalErrors.length === 0
      ) {
        refusalErrors.push(
          `only ${entries.length} of ${results.numTotalTests} test(s) executed (truncated/bailed run)`,
        );
      }

      if (refusalErrors.length > 0) {
        throw new Error(`refusing to write incomplete Jest snapshot: ${refusalErrors.join("; ")}`);
      }
      if (entries.length === 0) {
        throw new Error("refusing to write empty Jest snapshot: no test cases recorded");
      }

      const instrument = {
        node_version: sanitizeInstrumentValue(process.version),
      };
      if (typeof this.options.jestVersion === "string" && this.options.jestVersion.trim()) {
        instrument.jest_version = sanitizeInstrumentValue(this.options.jestVersion);
      }
      if (this.options.instrument && typeof this.options.instrument === "object") {
        for (const [k, v] of Object.entries(this.options.instrument)) {
          instrument[k] = v;
        }
      }

      const doc = buildEvalDocument({
        evaluatorId: this.options.evaluatorId,
        benchmarkId: this.options.benchmarkId,
        cases: entries,
        instrument,
        labels: this.options.labels,
        candidateRef: this.options.candidateRef,
      });

      const written = _writeEvalSnapshotInternal(this.options.outputPath, doc, {
        storeDir: this.options.storePath,
        createParent: this._createOutputParent === true,
      });
      this.lastResult = { outputPath: written.outputPath, document: doc };
      this.lastError = null;

      if (this.options.autoCapture === true) {
        try {
          const cap = runAutoCaptureWithImmutableSnapshot({
            payloadBuffer: written.payloadBuffer,
            atimeMs: written.atimeMs,
            mtimeMs: written.mtimeMs,
            basename: path.basename(written.outputPath),
            wisememAgentBin: this.options.wisememAgentBin,
            storePath: this.options.storePath,
            stateDir: this.options.stateDir,
            repoRoot: this.options.repoRoot || this.options.rootDir || process.cwd(),
            ignoreDirty: [written.outputPath],
            timeoutMs: this.options.autoCaptureTimeoutMs,
            maxBuffer: this.options.autoCaptureMaxBuffer,
            extraArgs: this.options.autoCaptureExtraArgs,
          });
          this.lastCaptureResult = cap;
          if (!cap.ok) {
            emitWarning(
              "wisemem-jest-reporter",
              `autoCapture finished non-zero (fail-open, status=${cap.status}, signal=${cap.signal}${cap.error ? `, error=${cap.error.message}` : ""})`,
            );
          }
        } catch (capErr) {
          this.lastCaptureResult = { ok: false, error: capErr };
          emitWarning("wisemem-jest-reporter", `autoCapture skipped (fail-open): ${capErr.message}`);
        }
      }
    } catch (err) {
      this.lastError = err;
      this.lastResult = null;
      emitWarning("wisemem-jest-reporter", err.message);
    }
  }
}

export default WiseMemVitestReporter;
