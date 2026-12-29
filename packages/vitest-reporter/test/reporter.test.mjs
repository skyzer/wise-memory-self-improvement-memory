import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import DefaultExport, {
  EVAL_SCHEMA,
  WiseMemJestReporter,
  WiseMemVitestReporter,
  buildEvalDocument,
  buildSafeAutoCaptureEnv,
  runAutoCapture,
  validateAutoCaptureBinary,
  validateCaseName,
  writeEvalSnapshot,
} from "../index.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, "../../..");

function makeTmpDir(prefix = "wisemem-vitest-test-") {
  return fs.mkdtempSync(path.join(os.tmpdir(), prefix));
}

function assertValidInPythonWisemem(snapshotPath) {
  const srcDir = path.join(REPO_ROOT, "src");
  if (!fs.existsSync(path.join(srcDir, "wisemem", "readers.py"))) {
    return;
  }
  const pyCode = [
    "import sys, pathlib",
    "from wisemem.readers import _parse_eval_document_bytes",
    "p = pathlib.Path(sys.argv[1])",
    "res = _parse_eval_document_bytes(p.read_bytes(), name=p.name, file_mtime=p.stat().st_mtime)",
    "assert res['cases'], 'expected cases'",
    "print(res['evaluator'], res['benchmark'], len(res['cases']))",
  ].join("; ");
  const proc = spawnSync("python3", ["-c", pyCode, snapshotPath], {
    env: {
      ...process.env,
      PYTHONPATH: srcDir,
    },
    encoding: "utf8",
  });
  if (proc.error && proc.error.code === "ENOENT") {
    return;
  }
  assert.equal(
    proc.status,
    0,
    `Python wisemem._parse_eval_document_bytes failed:\nstdout: ${proc.stdout}\nstderr: ${proc.stderr}`,
  );
}

test("default export is WiseMemVitestReporter and EVAL_SCHEMA matches v2", () => {
  assert.equal(DefaultExport, WiseMemVitestReporter);
  assert.equal(EVAL_SCHEMA, "sim.eval_result.v2");
});

test("validateCaseName and buildEvalDocument enforce strict sim.eval_result.v2 contract", () => {
  assert.equal(validateCaseName("src/math.test.ts :: add :: handles negatives"), "src/math.test.ts :: add :: handles negatives");
  assert.equal(validateCaseName("x".repeat(300)), "x".repeat(300));

  for (const bad of [
    "",
    " ",
    " leading",
    "trailing ",
    "line1\nline2",
    "line1\rline2",
    "tab\there",
    "ctrl\u0007bell",
    "nbsp\u00a0space",
    "x".repeat(301),
    123,
  ]) {
    assert.throws(() => validateCaseName(bad), /case name/i);
  }

  // Rejects duplicate case IDs in entry list
  assert.throws(
    () =>
      buildEvalDocument({
        evaluatorId: "vitest",
        benchmarkId: "suite",
        cases: [
          ["a.test.ts :: same", "pass"],
          ["a.test.ts :: same", "fail"],
        ],
      }),
    /duplicate case name/i,
  );

  // Rejects empty cases
  assert.throws(
    () =>
      buildEvalDocument({
        evaluatorId: "vitest",
        benchmarkId: "suite",
        cases: {},
      }),
    /non-empty/i,
  );

  // Rejects invalid calendar date in measuredAt
  assert.throws(
    () =>
      buildEvalDocument({
        evaluatorId: "vitest",
        benchmarkId: "suite",
        cases: { "a :: b": "pass" },
        measuredAt: "2026-02-30T12:00:00Z",
      }),
    /UTC timestamp/i,
  );

  // Rejects detail pointing to unknown case
  assert.throws(
    () =>
      buildEvalDocument({
        evaluatorId: "vitest",
        benchmarkId: "suite",
        cases: { "a :: b": "pass" },
        detail: { "a :: missing": "1/2" },
      }),
    /unknown case/i,
  );

  // Rejects reserved key in instrument
  assert.throws(
    () =>
      buildEvalDocument({
        evaluatorId: "vitest",
        benchmarkId: "suite",
        cases: { "a :: b": "pass" },
        instrument: { benchmark: "nope" },
      }),
    /reserved key/i,
  );

  // Valid full document
  const doc = buildEvalDocument({
    evaluatorId: "vitest",
    benchmarkId: "frontend-unit",
    cases: [
      ["src/a.test.ts :: ok", "pass"],
      ["src/a.test.ts :: broken", "fail"],
    ],
    detail: { "src/a.test.ts :: broken": "1/2" },
    instrument: { node_version: process.version, vitest_version: "3.1.0" },
    candidateRef: "deadbeef",
    measuredAt: "2026-12-29T10:30:00Z",
  });
  assert.equal(doc.schema, EVAL_SCHEMA);
  assert.equal(doc.evaluator_id, "vitest");
  assert.equal(doc.benchmark_id, "frontend-unit");
  assert.equal(doc.measured_at, "2026-12-29T10:30:00Z");
  assert.equal(doc.candidate_ref, "deadbeef");
  assert.deepEqual(doc.stated_by_author, ["benchmark", "revision"]);
  assert.deepEqual(doc.detail, { "src/a.test.ts :: broken": "1/2" });
});

test("writeEvalSnapshot writes atomically and refuses sim-log/ and symlink targets", (t) => {
  const dir = makeTmpDir();
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));

  const doc = buildEvalDocument({
    evaluatorId: "vitest",
    benchmarkId: "unit",
    cases: { "a.test.ts :: works": "pass" },
    measuredAt: "2026-12-29T10:30:00Z",
  });

  // 1) Refuses writing inside sim-log/
  const simLogDir = path.join(dir, "sim-log");
  fs.mkdirSync(simLogDir);
  assert.throws(
    () => writeEvalSnapshot(path.join(simLogDir, "out.eval.json"), doc),
    /sim-log/i,
  );
  assert.equal(fs.readdirSync(simLogDir).length, 0);

  // 2) Refuses writing to a symlink target
  const victim = path.join(dir, "victim.json");
  fs.writeFileSync(victim, "keep-me", "utf8");
  const symlinkPath = path.join(dir, "link.eval.json");
  fs.symlinkSync(victim, symlinkPath);
  assert.throws(() => writeEvalSnapshot(symlinkPath, doc), /symbolic link/i);
  assert.equal(fs.readFileSync(victim, "utf8"), "keep-me");

  // 3) Symlinked ancestor directory (immediate parent and grandparent) refused
  const realTargetDir = path.join(dir, "real-sub");
  fs.mkdirSync(path.join(realTargetDir, "nested"), { recursive: true });
  const linkDir = path.join(dir, "link-sub");
  fs.symlinkSync(realTargetDir, linkDir);
  assert.throws(
    () => writeEvalSnapshot(path.join(linkDir, "out.eval.json"), doc),
    /symlinked ancestor/i,
  );
  assert.throws(
    () => writeEvalSnapshot(path.join(linkDir, "nested", "out.eval.json"), doc),
    /symlinked ancestor/i,
  );

  // 4) Normal atomic write leaves zero stage directories behind
  const outPath = path.join(dir, "clean.eval.json");
  const written = writeEvalSnapshot(outPath, doc);
  assert.equal(written, outPath);
  assert.deepEqual(JSON.parse(fs.readFileSync(outPath, "utf8")), doc);
  assert.equal(
    fs.readdirSync(dir).filter((f) => f.startsWith(".wisemem-stage-")).length,
    0,
  );
  assertValidInPythonWisemem(outPath);
});

test("WiseMemVitestReporter captures Vitest v2/v3 task tree (pass, fail, skip, todo, nested suites)", (t) => {
  const dir = makeTmpDir();
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));

  const outPath = path.join(dir, "vitest-v2.eval.json");
  const reporter = new WiseMemVitestReporter({
    outputPath: outPath,
    benchmarkId: "vitest-core",
    rootDir: "/repo",
    candidateRef: "sha256-test",
  });

  assert.equal(reporter.options.autoCapture, false);

  reporter.onInit({ version: "3.1.2", config: { root: "/repo" } });
  const files = [
    {
      type: "suite",
      name: "src/math.test.ts",
      filepath: "/repo/src/math.test.ts",
      result: { state: "fail" },
      tasks: [
        {
          type: "suite",
          name: "arithmetic",
          result: { state: "fail" },
          tasks: [
            { type: "test", name: "adds numbers", mode: "run", result: { state: "pass" } },
            { type: "test", name: "divides by zero", mode: "run", result: { state: "fail", errors: [new Error("boom")] } },
            { type: "test", name: "skipped case", mode: "skip", result: { state: "skip" } },
            { type: "test", name: "todo case", mode: "todo", result: { state: "todo" } },
          ],
        },
        {
          type: "suite",
          name: "skipped suite",
          mode: "skip",
          tasks: [
            { type: "test", name: "inherits skip", mode: "run" },
          ],
        },
      ],
    },
  ];

  reporter.onFinished(files, []);

  assert.equal(reporter.lastError, null);
  assert.ok(fs.existsSync(outPath));
  const doc = JSON.parse(fs.readFileSync(outPath, "utf8"));
  assert.equal(doc.schema, EVAL_SCHEMA);
  assert.equal(doc.evaluator_id, "vitest");
  assert.equal(doc.benchmark_id, "vitest-core");
  assert.equal(doc.instrument.vitest_version, "3.1.2");
  assert.equal(doc.instrument.node_version, process.version);
  assert.deepEqual(doc.cases, {
    "src/math.test.ts :: arithmetic :: adds numbers": "pass",
    "src/math.test.ts :: arithmetic :: divides by zero": "fail",
    "src/math.test.ts :: arithmetic :: skipped case": "skip",
    "src/math.test.ts :: arithmetic :: todo case": "skip",
    "src/math.test.ts :: skipped suite :: inherits skip": "skip",
  });
  assertValidInPythonWisemem(outPath);
});

test("WiseMemVitestReporter supports Vitest v3/v4 onTestCaseResult + onTestRunEnd", (t) => {
  const dir = makeTmpDir();
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));

  const outPath = path.join(dir, "vitest-v4.eval.json");
  const reporter = new WiseMemVitestReporter({
    outputPath: outPath,
    benchmarkId: "vitest-v4-suite",
  });

  reporter.onInit({ version: "4.0.1" });
  reporter.onTestRunStart();

  const mod = {
    relativeModuleId: "tests/auth.test.ts",
    errors: () => [],
    state: () => "passed",
    children: [
      {
        type: "suite",
        name: "tokens",
        errors: () => [],
        children: [
          { type: "test", name: "issues jwt", result: () => ({ state: "passed" }) },
          { type: "test", name: "skips legacy", options: { mode: "skip" }, result: () => ({ state: "skipped" }) },
        ],
      },
    ],
  };

  reporter.onTestCaseResult({
    name: "issues jwt",
    module: mod,
    parent: { type: "suite", name: "tokens", parent: null },
    result: () => ({ state: "passed" }),
  });
  reporter.onTestRunEnd([mod], [], "passed");

  assert.equal(reporter.lastError, null);
  assert.ok(fs.existsSync(outPath));
  const doc = JSON.parse(fs.readFileSync(outPath, "utf8"));
  assert.deepEqual(doc.cases, {
    "tests/auth.test.ts :: tokens :: issues jwt": "pass",
    "tests/auth.test.ts :: tokens :: skips legacy": "skip",
  });
  assertValidInPythonWisemem(outPath);
});

test("WiseMemVitestReporter refuses unhandled errors, bailed/incomplete runs, file errors, and duplicates", (t) => {
  const dir = makeTmpDir();
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));

  // 1) Unhandled errors
  const outErr = path.join(dir, "unhandled.eval.json");
  const rErr = new WiseMemVitestReporter({ outputPath: outErr });
  rErr.onFinished(
    [{ type: "suite", name: "a.test.ts", tasks: [{ type: "test", name: "t1", mode: "run", result: { state: "pass" } }] }],
    [new Error("unhandled rejection")],
  );
  assert.ok(rErr.lastError);
  assert.equal(fs.existsSync(outErr), false);

  // 2) Bailed / unrun test (no result on mode: "run")
  const outBail = path.join(dir, "bailed.eval.json");
  const rBail = new WiseMemVitestReporter({ outputPath: outBail });
  rBail.onFinished(
    [
      {
        type: "suite",
        name: "a.test.ts",
        tasks: [
          { type: "test", name: "t1", mode: "run", result: { state: "fail" } },
          { type: "test", name: "t2", mode: "run" },
        ],
      },
    ],
    [],
  );
  assert.ok(rBail.lastError);
  assert.equal(fs.existsSync(outBail), false);

  // 3) Interrupted v4 run
  const outInt = path.join(dir, "interrupted.eval.json");
  const rInt = new WiseMemVitestReporter({ outputPath: outInt });
  rInt.onTestRunEnd(
    [
      {
        relativeModuleId: "a.test.ts",
        errors: () => [],
        children: [{ type: "test", name: "t1", result: () => ({ state: "passed" }) }],
      },
    ],
    [],
    "interrupted",
  );
  assert.ok(rInt.lastError);
  assert.equal(fs.existsSync(outInt), false);

  // 4) File load/import error
  const outFileErr = path.join(dir, "file-err.eval.json");
  const rFileErr = new WiseMemVitestReporter({ outputPath: outFileErr });
  rFileErr.onFinished(
    [{ type: "suite", name: "broken.test.ts", result: { state: "fail", errors: [new Error("syntax")] }, tasks: [] }],
    [],
  );
  assert.ok(rFileErr.lastError);
  assert.equal(fs.existsSync(outFileErr), false);

  // 5) Duplicate full test names rejected cleanly
  const outDup = path.join(dir, "dup.eval.json");
  const rDup = new WiseMemVitestReporter({ outputPath: outDup });
  rDup.onFinished(
    [
      {
        type: "suite",
        name: "dup.test.ts",
        tasks: [
          { type: "test", name: "same name", mode: "run", result: { state: "pass" } },
          { type: "test", name: "same name", mode: "run", result: { state: "fail" } },
        ],
      },
    ],
    [],
  );
  assert.match(rDup.lastError?.message ?? "", /duplicate test name/i);
  assert.equal(fs.existsSync(outDup), false);
});

test("WiseMemJestReporter captures results end-to-end and refuses incomplete/interrupted/duplicate runs", (t) => {
  const dir = makeTmpDir();
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));

  const outPath = path.join(dir, "jest-ok.eval.json");
  const reporter = new WiseMemJestReporter(
    { rootDir: "/repo" },
    { outputPath: outPath, benchmarkId: "jest-unit", jestVersion: "29.7.0" },
  );
  assert.equal(reporter.options.autoCapture, false);

  const suite = {
    testFilePath: "/repo/src/parser.test.js",
    testResults: [
      { ancestorTitles: ["Parser"], title: "parses valid input", status: "passed" },
      { ancestorTitles: ["Parser"], title: "rejects bad syntax", status: "failed" },
      { ancestorTitles: ["Parser"], title: "pending spec", status: "pending" },
      { ancestorTitles: ["Parser"], title: "todo spec", status: "todo" },
    ],
  };

  reporter.onRunStart();
  reporter.onTestResult({}, suite, {});
  reporter.onRunComplete(new Set(), {
    wasInterrupted: false,
    numRuntimeErrorTestSuites: 0,
    numTotalTestSuites: 1,
    numTotalTests: 4,
    testResults: [suite],
  });

  assert.equal(reporter.lastError, null);
  assert.ok(fs.existsSync(outPath));
  const doc = JSON.parse(fs.readFileSync(outPath, "utf8"));
  assert.equal(doc.schema, EVAL_SCHEMA);
  assert.equal(doc.evaluator_id, "jest");
  assert.equal(doc.benchmark_id, "jest-unit");
  assert.equal(doc.instrument.jest_version, "29.7.0");
  assert.deepEqual(doc.cases, {
    "src/parser.test.js :: Parser :: parses valid input": "pass",
    "src/parser.test.js :: Parser :: rejects bad syntax": "fail",
    "src/parser.test.js :: Parser :: pending spec": "skip",
    "src/parser.test.js :: Parser :: todo spec": "skip",
  });
  assertValidInPythonWisemem(outPath);

  // Refuses testExecError
  const outExecErr = path.join(dir, "jest-exec-err.eval.json");
  const rExec = new WiseMemJestReporter({ outputPath: outExecErr });
  rExec.onRunComplete(new Set(), {
    wasInterrupted: false,
    numRuntimeErrorTestSuites: 1,
    testResults: [{ testFilePath: "/repo/broken.test.js", testExecError: new Error("syntax error"), testResults: [] }],
  });
  assert.ok(rExec.lastError);
  assert.equal(fs.existsSync(outExecErr), false);

  // Refuses wasInterrupted: true
  const outInt = path.join(dir, "jest-int.eval.json");
  const rInt = new WiseMemJestReporter({ outputPath: outInt });
  rInt.onRunComplete(new Set(), {
    wasInterrupted: true,
    numRuntimeErrorTestSuites: 0,
    testResults: [suite],
  });
  assert.ok(rInt.lastError);
  assert.equal(fs.existsSync(outInt), false);

  // Refuses duplicate full test names
  const outDup = path.join(dir, "jest-dup.eval.json");
  const rDup = new WiseMemJestReporter({ outputPath: outDup, rootDir: "/repo" });
  rDup.onRunComplete(new Set(), {
    wasInterrupted: false,
    numRuntimeErrorTestSuites: 0,
    testResults: [
      {
        testFilePath: "/repo/dup.test.js",
        testResults: [
          { ancestorTitles: ["Suite"], title: "dup", status: "passed" },
          { ancestorTitles: ["Suite"], title: "dup", status: "failed" },
        ],
      },
    ],
  });
  assert.match(rDup.lastError?.message ?? "", /duplicate test name/i);
  assert.equal(fs.existsSync(outDup), false);
});

test("autoCapture defaults OFF, rejects relative/PATH/symlink binaries, and runs absolute binary safely fail-open", (t) => {
  const dir = makeTmpDir();
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));

  // 1) Relative and ambient PATH names rejected
  assert.throws(() => validateAutoCaptureBinary("wisemem-agent"), /explicit absolute path/i);
  assert.throws(() => validateAutoCaptureBinary("./wisemem-agent"), /explicit absolute path/i);
  assert.throws(() => validateAutoCaptureBinary(""), /explicit absolute/i);

  // 2) Non-executable file rejected
  const nonExec = path.join(dir, "not-exec.sh");
  fs.writeFileSync(nonExec, "#!/bin/sh\nexit 0\n", { mode: 0o644 });
  assert.throws(() => validateAutoCaptureBinary(nonExec), /not executable/i);

  // 3) Symlink binary and symlinked ancestor directory rejected (P2-14)
  const realBinDir = path.join(dir, "real-bin-dir");
  fs.mkdirSync(realBinDir);
  const realBin = path.join(realBinDir, "real-agent.sh");
  fs.writeFileSync(realBin, "#!/bin/sh\nexit 0\n", { mode: 0o755 });
  const linkBin = path.join(dir, "link-agent.sh");
  fs.symlinkSync(realBin, linkBin);
  assert.throws(() => validateAutoCaptureBinary(linkBin), /symbolic link/i);

  const linkBinDir = path.join(dir, "link-bin-dir");
  fs.symlinkSync(realBinDir, linkBinDir);
  assert.throws(
    () => validateAutoCaptureBinary(path.join(linkBinDir, "real-agent.sh")),
    /symlinked ancestor/i,
  );
  assert.throws(
    () => validateAutoCaptureBinary(`${realBinDir}${path.sep}..${path.sep}real-bin-dir${path.sep}real-agent.sh`),
    /\.\./,
  );
  const worldWritableBin = path.join(realBinDir, "world-writable.sh");
  fs.writeFileSync(worldWritableBin, "#!/bin/sh\nexit 0\n", { mode: 0o777 });
  fs.chmodSync(worldWritableBin, 0o777);
  assert.throws(() => validateAutoCaptureBinary(worldWritableBin), /world-writable/i);

  // 4) Minimal non-secret allowlisted env strips sync credentials (WISEMEM_TOKEN) & unrelated secrets (P2-14)
  const safeEnv = buildSafeAutoCaptureEnv({
    PATH: "/usr/bin:/bin",
    HOME: "/Users/tester",
    LANG: "en_US.UTF-8",
    LC_ALL: "C",
    TMPDIR: "/tmp",
    WISEMEM_MODEL: "gpt-5",
    WISEMEM_HARNESS: "codex",
    WISEMEM_EFFORT: "high",
    WISEMEM_TOKEN: "sync-secret-token-must-not-leak",
    WISEMEM_API_KEY: "api-secret-must-not-leak",
    AWS_SECRET_ACCESS_KEY: "super-secret",
    NODE_OPTIONS: "--require /evil.js",
    LD_PRELOAD: "/evil.so",
  });
  assert.deepEqual(safeEnv, {
    PATH: "/usr/bin:/bin",
    HOME: "/Users/tester",
    LANG: "en_US.UTF-8",
    LC_ALL: "C",
    TMPDIR: "/tmp",
    WISEMEM_MODEL: "gpt-5",
    WISEMEM_HARNESS: "codex",
    WISEMEM_EFFORT: "high",
  });
  assert.equal("WISEMEM_TOKEN" in safeEnv, false);
  assert.equal("WISEMEM_API_KEY" in safeEnv, false);

  // 5) Real absolute executable invoked with argv array (zero shell!), --repo-root,
  //    per-run immutable snapshot path (distinct from outPath), and minimal non-secret env
  const captureLog = path.join(dir, "capture-log.json");
  const fakeBin = path.join(dir, "fake-wisemem-agent");
  fs.writeFileSync(
    fakeBin,
    `#!${process.execPath}\n` +
      `const fs = require("node:fs");\n` +
      `const path = require("node:path");\n` +
      `const argv = process.argv.slice(2);\n` +
      `const resIdx = argv.indexOf("--results");\n` +
      `const resPath = resIdx >= 0 ? argv[resIdx + 1] : "";\n` +
      `const resBody = resPath && fs.existsSync(resPath) ? fs.readFileSync(resPath, "utf8") : "";\n` +
      `const parentDir = resPath ? path.dirname(resPath) : "";\n` +
      `const parentMode = parentDir ? (fs.statSync(parentDir).mode & 0o777) : 0;\n` +
      `fs.writeFileSync(${JSON.stringify(captureLog)}, JSON.stringify({ argv, resPath, resBody, parentDir, parentMode, envKeys: Object.keys(process.env).sort() }));\n` +
      `process.exit(0);\n`,
    { mode: 0o755 },
  );

  // Path containing spaces/metacharacters to confirm zero shell interpolation
  const weirdDir = path.join(dir, "sub $(touch pwn)");
  fs.mkdirSync(weirdDir);
  const outPath = path.join(weirdDir, "snap.eval.json");

  const reporter = new WiseMemVitestReporter({
    outputPath: outPath,
    benchmarkId: "cap-suite",
    storePath: path.join(dir, "custom-store"),
    stateDir: path.join(dir, "custom-state"),
    repoRoot: dir,
    autoCapture: true,
    wisememAgentBin: fakeBin,
  });

  const prevSecret = process.env.TEST_AMBIENT_SECRET;
  const prevToken = process.env.WISEMEM_TOKEN;
  const prevModel = process.env.WISEMEM_MODEL;
  process.env.TEST_AMBIENT_SECRET = "must-not-leak";
  process.env.WISEMEM_TOKEN = "secret-sync-token";
  process.env.WISEMEM_MODEL = "claude-sonnet";
  try {
    reporter.onFinished(
      [{ type: "suite", name: "ok.test.ts", tasks: [{ type: "test", name: "passes", mode: "run", result: { state: "pass" } }] }],
      [],
    );
  } finally {
    if (prevSecret === undefined) delete process.env.TEST_AMBIENT_SECRET;
    else process.env.TEST_AMBIENT_SECRET = prevSecret;
    if (prevToken === undefined) delete process.env.WISEMEM_TOKEN;
    else process.env.WISEMEM_TOKEN = prevToken;
    if (prevModel === undefined) delete process.env.WISEMEM_MODEL;
    else process.env.WISEMEM_MODEL = prevModel;
  }

  assert.equal(reporter.lastError, null);
  assert.equal(reporter.lastCaptureResult?.ok, true);
  assert.ok(fs.existsSync(captureLog));
  const logged = JSON.parse(fs.readFileSync(captureLog, "utf8"));
  // P2-25: immutable per-run snapshot is distinct from shared outPath and cleaned up afterward
  assert.notEqual(logged.resPath, outPath);
  assert.equal(logged.resBody, fs.readFileSync(outPath, "utf8"));
  assert.equal(logged.parentMode, 0o700);
  assert.equal(fs.existsSync(logged.parentDir), false);
  // P1-3 & R2-05: explicit --repo-root and --ignore-dirty <outputPath> passed to wisemem-agent capture-test
  assert.deepEqual(logged.argv, [
    "--store",
    path.join(dir, "custom-store"),
    "capture-test",
    "--state-dir",
    path.join(dir, "custom-state"),
    "--repo-root",
    path.resolve(dir),
    "--results",
    logged.resPath,
    "--format",
    "eval-json",
    "--ignore-dirty",
    path.resolve(outPath),
  ]);
  // P2-14: WISEMEM_TOKEN never forwarded, WISEMEM_MODEL IS forwarded
  assert.equal(logged.envKeys.includes("TEST_AMBIENT_SECRET"), false);
  assert.equal(logged.envKeys.includes("WISEMEM_TOKEN"), false);
  assert.equal(logged.envKeys.includes("WISEMEM_MODEL"), true);
  assert.equal(fs.existsSync(path.join(dir, "pwn")), false);

  // 5b) Direct runAutoCapture defaults --repo-root to process.cwd()
  const directRes = runAutoCapture({
    wisememAgentBin: fakeBin,
    outputPath: outPath,
    storePath: path.join(dir, "s"),
    stateDir: path.join(dir, "st"),
  });
  assert.equal(directRes.ok, true);
  const repoRootIdx = directRes.argv.indexOf("--repo-root");
  assert.ok(repoRootIdx >= 0);
  assert.equal(directRes.argv[repoRootIdx + 1], path.resolve(process.cwd()));

  // 5c) WiseMemJestReporter also passes immutable per-run snapshot & --repo-root
  const jestCaptureLog = path.join(dir, "jest-capture-log.json");
  const jestFakeBin = path.join(dir, "jest-fake-agent");
  fs.writeFileSync(
    jestFakeBin,
    `#!${process.execPath}\n` +
      `const fs = require("node:fs");\n` +
      `const path = require("node:path");\n` +
      `const argv = process.argv.slice(2);\n` +
      `const resPath = argv[argv.indexOf("--results") + 1];\n` +
      `fs.writeFileSync(${JSON.stringify(jestCaptureLog)}, JSON.stringify({ argv, resPath, resBody: fs.readFileSync(resPath, "utf8"), parentDir: path.dirname(resPath), parentMode: fs.statSync(path.dirname(resPath)).mode & 0o777 }));\n` +
      `process.exit(0);\n`,
    { mode: 0o755 },
  );
  const jestOut = path.join(dir, "jest-cap.eval.json");
  const rJestCap = new WiseMemJestReporter({
    outputPath: jestOut,
    repoRoot: dir,
    autoCapture: true,
    wisememAgentBin: jestFakeBin,
  });
  rJestCap.onRunComplete(new Set(), {
    wasInterrupted: false,
    numRuntimeErrorTestSuites: 0,
    testResults: [
      {
        testFilePath: path.join(dir, "a.test.js"),
        testResults: [{ ancestorTitles: [], title: "ok", status: "passed" }],
      },
    ],
  });
  assert.equal(rJestCap.lastError, null);
  assert.equal(rJestCap.lastCaptureResult?.ok, true);
  const jestLogged = JSON.parse(fs.readFileSync(jestCaptureLog, "utf8"));
  assert.notEqual(jestLogged.resPath, jestOut);
  assert.equal(jestLogged.resBody, fs.readFileSync(jestOut, "utf8"));
  assert.equal(jestLogged.parentMode, 0o700);
  assert.equal(fs.existsSync(jestLogged.parentDir), false);
  assert.equal(
    jestLogged.argv[jestLogged.argv.indexOf("--repo-root") + 1],
    path.resolve(dir),
  );
  assert.equal(
    jestLogged.argv[jestLogged.argv.indexOf("--ignore-dirty") + 1],
    path.resolve(jestOut),
  );

  // 6) Failing / hanging binary fails open and NEVER throws from reporter
  const hangBin = path.join(dir, "hang-agent");
  fs.writeFileSync(
    hangBin,
    `#!${process.execPath}\nsetTimeout(() => {}, 30000);\n`,
    { mode: 0o755 },
  );
  const outTimeout = path.join(dir, "timeout.eval.json");
  const rTimeout = new WiseMemJestReporter({
    outputPath: outTimeout,
    autoCapture: true,
    wisememAgentBin: hangBin,
    autoCaptureTimeoutMs: 150,
  });
  rTimeout.onRunComplete(new Set(), {
    wasInterrupted: false,
    numRuntimeErrorTestSuites: 0,
    testResults: [
      {
        testFilePath: "/repo/a.test.js",
        testResults: [{ ancestorTitles: [], title: "ok", status: "passed" }],
      },
    ],
  });
  assert.equal(rTimeout.lastError, null);
  assert.ok(fs.existsSync(outTimeout));
  assert.equal(rTimeout.lastCaptureResult?.ok, false);
  assert.equal(rTimeout.lastCaptureResult?.signal, "SIGKILL");

  // 7) Relative binary inside autoCapture fails open without throwing out of reporter
  const outRelBin = path.join(dir, "relbin.eval.json");
  const rRel = new WiseMemVitestReporter({
    outputPath: outRelBin,
    autoCapture: true,
    wisememAgentBin: "wisemem-agent",
  });
  rRel.onFinished(
    [{ type: "suite", name: "ok.test.ts", tasks: [{ type: "test", name: "passes", mode: "run", result: { state: "pass" } }] }],
    [],
  );
  assert.equal(rRel.lastError, null);
  assert.ok(fs.existsSync(outRelBin));
  assert.equal(rRel.lastCaptureResult?.ok, false);
  assert.match(rRel.lastCaptureResult?.error?.message ?? "", /explicit absolute path/i);

  // 8) Direct runAutoCapture returns non-zero cleanly without throwing on failing exit
  const failBin = path.join(dir, "fail-agent");
  fs.writeFileSync(failBin, `#!${process.execPath}\nprocess.exit(7);\n`, { mode: 0o755 });
  const failRes = runAutoCapture({ wisememAgentBin: failBin, outputPath: outRelBin });
  assert.equal(failRes.ok, false);
  assert.equal(failRes.status, 7);
});

test("WiseMemVitestReporter onWatcherRerun resets state so subsequent Vitest v2 watch runs emit fresh snapshots (P2-25)", (t) => {
  const dir = makeTmpDir();
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));

  const outPath = path.join(dir, "watch.eval.json");
  const reporter = new WiseMemVitestReporter({
    outputPath: outPath,
    benchmarkId: "vitest-watch",
    rootDir: "/repo",
  });

  reporter.onInit({ version: "2.1.9", config: { root: "/repo" } });

  // Run 1: refused due to unhandled error -> sets _emitted=true and lastError
  reporter.onFinished(
    [
      {
        type: "suite",
        name: "src/app.test.ts",
        filepath: "/repo/src/app.test.ts",
        tasks: [{ type: "test", name: "works", mode: "run", result: { state: "pass" } }],
      },
    ],
    [new Error("initial watch syntax error")],
  );
  assert.ok(reporter.lastError);
  assert.equal(fs.existsSync(outPath), false);

  // Watch rerun 2: user fixes syntax error -> Vitest v2 invokes onWatcherRerun then onFinished
  reporter.onWatcherRerun(["/repo/src/app.test.ts"], "/repo/src/app.ts");
  reporter.onFinished(
    [
      {
        type: "suite",
        name: "src/app.test.ts",
        filepath: "/repo/src/app.test.ts",
        tasks: [{ type: "test", name: "works", mode: "run", result: { state: "fail" } }],
      },
    ],
    [],
  );
  assert.equal(reporter.lastError, null);
  assert.ok(fs.existsSync(outPath));
  assert.deepEqual(JSON.parse(fs.readFileSync(outPath, "utf8")).cases, {
    "src/app.test.ts :: works": "fail",
  });

  // Watch rerun 3: user fixes test -> onWatcherRerun allows emitting updated passing snapshot
  reporter.onWatcherRerun(["/repo/src/app.test.ts"], "/repo/src/app.ts");
  reporter.onFinished(
    [
      {
        type: "suite",
        name: "src/app.test.ts",
        filepath: "/repo/src/app.test.ts",
        tasks: [{ type: "test", name: "works", mode: "run", result: { state: "pass" } }],
      },
    ],
    [],
  );
  assert.equal(reporter.lastError, null);
  assert.deepEqual(JSON.parse(fs.readFileSync(outPath, "utf8")).cases, {
    "src/app.test.ts :: works": "pass",
  });
  assertValidInPythonWisemem(outPath);
});

test("R2-05: Vitest & Jest default to .wisemem-state/latest-*.eval.json (0o700) and pass --ignore-dirty for custom paths", (t) => {
  const dir = makeTmpDir();
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));

  const vDefault = new WiseMemVitestReporter();
  assert.equal(vDefault.options.outputPath, ".wisemem-state/latest-vitest.eval.json");
  const jDefault = new WiseMemJestReporter();
  assert.equal(jDefault.options.outputPath, ".wisemem-state/latest-jest.eval.json");

  // Default output inside a fresh custom stateDir auto-creates parent with 0o700 and refuses symlinks
  const customStateDir = path.join(dir, ".wisemem-state");
  const vRun = new WiseMemVitestReporter({ stateDir: customStateDir, rootDir: dir });
  vRun.onFinished(
    [{ type: "suite", name: "a.test.ts", tasks: [{ type: "test", name: "ok", mode: "run", result: { state: "pass" } }] }],
    [],
  );
  assert.equal(vRun.lastError, null);
  const expectedVitestOut = path.join(customStateDir, "latest-vitest.eval.json");
  assert.ok(fs.existsSync(expectedVitestOut));
  if (process.platform !== "win32") {
    assert.equal(fs.statSync(customStateDir).mode & 0o777, 0o700);
  }
  assertValidInPythonWisemem(expectedVitestOut);

  const jRun = new WiseMemJestReporter({ stateDir: customStateDir, rootDir: dir });
  jRun.onRunComplete(new Set(), {
    wasInterrupted: false,
    numRuntimeErrorTestSuites: 0,
    testResults: [
      {
        testFilePath: path.join(dir, "a.test.js"),
        testResults: [{ ancestorTitles: [], title: "ok", status: "passed" }],
      },
    ],
  });
  assert.equal(jRun.lastError, null);
  const expectedJestOut = path.join(customStateDir, "latest-jest.eval.json");
  assert.ok(fs.existsSync(expectedJestOut));
  assertValidInPythonWisemem(expectedJestOut);

  // Refuses when default stateDir is a symlink
  const realTarget = path.join(dir, "real-state");
  fs.mkdirSync(realTarget);
  const symState = path.join(dir, "sym-state");
  fs.symlinkSync(realTarget, symState);
  const vSym = new WiseMemVitestReporter({ stateDir: symState, rootDir: dir });
  vSym.onFinished(
    [{ type: "suite", name: "a.test.ts", tasks: [{ type: "test", name: "ok", mode: "run", result: { state: "pass" } }] }],
    [],
  );
  assert.ok(vSym.lastError);
  assert.equal(fs.existsSync(path.join(realTarget, "latest-vitest.eval.json")), false);

  // End-to-end git revert verification with real wisemem_agent.cli for BOTH default & custom repo-inside outputs
  const srcDir = path.join(REPO_ROOT, "src");
  const gitCheck = spawnSync("git", ["--version"], { encoding: "utf8" });
  const pyCheck = spawnSync("python3", ["--version"], { encoding: "utf8" });
  if (fs.existsSync(path.join(srcDir, "wisemem_agent", "cli.py")) && gitCheck.status === 0 && pyCheck.status === 0) {
    const wrapperBin = path.join(dir, "wisemem-agent-real");
    fs.writeFileSync(
      wrapperBin,
      `#!/bin/sh\nPYTHONPATH=${JSON.stringify(srcDir)} exec python3 -m wisemem_agent.cli "$@"\n`,
      { mode: 0o755 },
    );

    const gitEnv = {
      ...process.env,
      GIT_AUTHOR_NAME: "Tester",
      GIT_AUTHOR_EMAIL: "tester@example.com",
      GIT_COMMITTER_NAME: "Tester",
      GIT_COMMITTER_EMAIL: "tester@example.com",
      GIT_CONFIG_NOSYSTEM: "1",
      GIT_CONFIG_GLOBAL: os.devnull,
    };

    for (const mode of ["default", "custom"]) {
      const repo = path.join(dir, `git-repo-${mode}`);
      fs.mkdirSync(path.join(repo, "src"), { recursive: true });
      const appFile = path.join(repo, "src", "app.js");
      fs.writeFileSync(appFile, "export const ok = true;\n", "utf8");
      assert.equal(spawnSync("git", ["-C", repo, "init", "-b", "main"], { env: gitEnv }).status, 0);
      assert.equal(spawnSync("git", ["-C", repo, "add", "src/app.js"], { env: gitEnv }).status, 0);
      assert.equal(spawnSync("git", ["-C", repo, "commit", "-m", "init"], { env: gitEnv }).status, 0);

      const storeDir = path.join(repo, "sim-log");
      const stateDir = path.join(repo, ".wisemem-state");
      const customOut = path.join(repo, "reports", "vitest-out.eval.json");
      if (mode === "custom") {
        fs.mkdirSync(path.dirname(customOut), { recursive: true });
      }
      const repOpts = {
        ...(mode === "custom" ? { outputPath: customOut } : {}),
        rootDir: repo,
        repoRoot: repo,
        storePath: storeDir,
        stateDir,
        autoCapture: true,
        wisememAgentBin: wrapperBin,
      };

      // 1) Baseline run
      const rep1 = new WiseMemVitestReporter(repOpts);
      rep1.onFinished(
        [{ type: "suite", name: "a.test.ts", tasks: [{ type: "test", name: "works", mode: "run", result: { state: "pass" } }] }],
        [],
      );
      assert.equal(rep1.lastError, null);
      assert.equal(rep1.lastCaptureResult?.ok, true, rep1.lastCaptureResult?.stderr);

      // 2) Edit src/app.js and fail test -> pending regression must ONLY record src/app.js as dirty!
      fs.writeFileSync(appFile, "export const ok = false;\n", "utf8");
      const rep2 = new WiseMemVitestReporter(repOpts);
      rep2.onFinished(
        [{ type: "suite", name: "a.test.ts", tasks: [{ type: "test", name: "works", mode: "run", result: { state: "fail" } }] }],
        [],
      );
      assert.equal(rep2.lastError, null);
      assert.equal(rep2.lastCaptureResult?.ok, true, rep2.lastCaptureResult?.stderr);

      // 3) Revert ONLY src/app.js while leaving published report in place -> capture-revert --if-reverted MUST finalize!
      fs.writeFileSync(appFile, "export const ok = true;\n", "utf8");
      const revProc = spawnSync(
        "python3",
        [
          "-m",
          "wisemem_agent.cli",
          "--store",
          storeDir,
          "capture-revert",
          "--state-dir",
          stateDir,
          "--repo-root",
          repo,
          "--if-reverted",
          "--no-home-config",
          "--output",
          "json",
        ],
        { env: { ...process.env, PYTHONPATH: srcDir }, encoding: "utf8" },
      );
      assert.equal(revProc.status, 0, revProc.stderr);
      const revData = JSON.parse(revProc.stdout);
      assert.equal(revData.status, "finalized", `mode=${mode}: ${revProc.stdout}`);
    }
  }
});

test("R2-07: WiseMemVitestReporter refuses partial snapshots when any module/file is queued, pending, running, or failed without failing tests", (t) => {
  const dir = makeTmpDir();
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));

  const passedMod = {
    relativeModuleId: "src/a.test.ts",
    errors: () => [],
    state: () => "passed",
    children: [{ type: "test", name: "works", result: () => ({ state: "passed" }) }],
  };

  // 1) Passed module alongside queued, pending, or running module with zero children (reason="passed" AND reason="failed")
  for (const badState of ["queued", "pending", "running"]) {
    for (const reason of ["passed", "failed"]) {
      const out = path.join(dir, `v4-${badState}-${reason}.eval.json`);
      const rep = new WiseMemVitestReporter({ outputPath: out });
      const incompleteMod = {
        relativeModuleId: "src/b.test.ts",
        errors: () => [],
        state: () => badState,
        children: [],
      };
      rep.onTestRunEnd([passedMod, incompleteMod], [], reason);
      assert.ok(rep.lastError, `expected refusal for module state=${badState}, reason=${reason}`);
      assert.equal(fs.existsSync(out), false);
    }
  }

  // 2) reason="failed" when all recorded tests passed (no failing test captured) -> MUST refuse
  const outReasonFailed = path.join(dir, "v4-reason-failed-no-fail.eval.json");
  const repReasonFailed = new WiseMemVitestReporter({ outputPath: outReasonFailed });
  repReasonFailed.onTestRunEnd([passedMod], [], "failed");
  assert.ok(repReasonFailed.lastError);
  assert.equal(fs.existsSync(outReasonFailed), false);

  // 3) Classic onFinished: passed file alongside queued/pending/running/run/unstarted file with zero tasks -> MUST refuse
  const passedFile = {
    type: "suite",
    name: "src/a.test.ts",
    filepath: "/repo/src/a.test.ts",
    mode: "run",
    result: { state: "pass" },
    tasks: [{ type: "test", name: "works", mode: "run", result: { state: "pass" } }],
  };
  for (const badState of ["queued", "pending", "running", "run", undefined]) {
    const out = path.join(dir, `classic-${String(badState)}.eval.json`);
    const rep = new WiseMemVitestReporter({ outputPath: out, rootDir: "/repo" });
    const unexecutedFile = {
      type: "suite",
      name: "src/b.test.ts",
      filepath: "/repo/src/b.test.ts",
      mode: "run",
      ...(badState !== undefined ? { result: { state: badState } } : {}),
      tasks: [],
    };
    rep.onFinished([passedFile, unexecutedFile], []);
    assert.ok(rep.lastError, `expected refusal in onFinished for state=${String(badState)}`);
    assert.equal(fs.existsSync(out), false);
  }
});
