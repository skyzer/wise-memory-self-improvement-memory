# `@wisemem/vitest-reporter`

Zero-dependency ESM Vitest (v2 / v3 / v4) and Jest reporters for [Wise Memory](https://github.com/skyzer/wise-memory-self-improvement-memory) that emit strict `sim.eval_result.v2` snapshots.

## Features

- **Zero runtime dependencies** (pure Node.js ESM built-ins only).
- **Strict `sim.eval_result.v2` compliance** — validates identifiers, case names (single-line printable, 1–300 characters, no leading/trailing whitespace), UTC timestamps, and rejects duplicate case IDs.
- **Refuses incomplete runs** — unhandled errors, suite/file load failures (`testExecError`), interrupted runs (`wasInterrupted`, `reason === "interrupted"`), queued/pending/running modules with no completed tests, `reason === "failed"` runs with no failing test cases, or bailed/unrun tests never emit truncated snapshots that could poison baselines.
- **Atomic, symlink-safe writes** — defaults to `.wisemem-state/latest-vitest.eval.json` (Vitest) / `.wisemem-state/latest-jest.eval.json` (Jest) inside private `0o700` `.wisemem-state/`, pins the destination parent directory across validation, private `0o700` staging, and `rename`, refuses symlink targets/ancestors and parent inode swaps, and refuses writing inside `sim-log/`.
- **Vitest v2 watch-mode support** — resets per-run state in `onWatcherRerun()` so subsequent watch runs emit fresh snapshots cleanly.
- **Safe opt-in `autoCapture`** — strictly `false` by default; never resolves binaries from ambient `PATH`, validates the executable and every ancestor directory, passes an explicit `--repo-root`, `--ignore-dirty <outputPath>`, and an immutable per-run snapshot copy, and never forwards sync credentials such as `WISEMEM_TOKEN`.

## Usage with Vitest

```js
// vitest.config.ts
import { defineConfig } from "vitest/config";
import { WiseMemVitestReporter } from "@wisemem/vitest-reporter";

export default defineConfig({
  test: {
    reporters: [
      "default",
      new WiseMemVitestReporter({
        outputPath: ".wisemem-state/latest-vitest.eval.json",
        benchmarkId: "frontend-unit",
      }),
    ],
  },
});
```

Or via tuple config (default export is `WiseMemVitestReporter`):

```js
reporters: [
  "default",
  ["@wisemem/vitest-reporter", { outputPath: ".wisemem-state/latest-vitest.eval.json", benchmarkId: "frontend-unit" }],
]
```

## Usage with Jest

Create a 1-line ESM reporter entry file (e.g. `jest-wisemem-reporter.mjs`):

```js
export { WiseMemJestReporter as default } from "@wisemem/vitest-reporter";
```

Then configure Jest:

```js
// jest.config.mjs
export default {
  reporters: [
    "default",
    ["./jest-wisemem-reporter.mjs", { outputPath: ".wisemem-state/latest-jest.eval.json", benchmarkId: "jest-unit" }],
  ],
};
```

## Optional `autoCapture` (OFF by default)

`autoCapture` is **strictly `false` by default**. When you explicitly opt in:

- You **must** supply an explicit **absolute path** to a regular, non-world-writable executable file in `wisememAgentBin` with no symlinked ancestor directories (ambient `PATH` resolution and symlinks are refused).
- The reporter writes an immutable per-run snapshot copy in a private `0o700` temp directory (cleaned up immediately after `capture-test` returns) so concurrent test runs cannot race on the shared `outputPath`.
- The reporter invokes `wisememAgentBin` with an `argv` array (`shell: false`), explicit `--repo-root` (defaulting to `repoRoot || rootDir || process.cwd()`), `--ignore-dirty <outputPath>` (so even custom published report files inside the repo never block `capture-revert --if-reverted`), a minimal non-secret allowlisted environment (`PATH`, `HOME`, `LANG`, `LC_ALL`, `TMPDIR`, `WISEMEM_MODEL`, `WISEMEM_HARNESS`, `WISEMEM_EFFORT` — explicitly excluding sync credentials such as `WISEMEM_TOKEN`), `timeout` (default `10000` ms), `maxBuffer` (`1 MiB`), and `killSignal: "SIGKILL"`.
- Errors are caught fail-open so the reporter never breaks Vitest or Jest exit codes.

```js
new WiseMemVitestReporter({
  outputPath: ".wisemem-state/latest-vitest.eval.json",
  autoCapture: true,
  wisememAgentBin: "/usr/local/bin/wisemem-agent",
  storePath: "sim-log",
  stateDir: ".wisemem-state",
  repoRoot: process.cwd(),
});
```

## Exports

- `EVAL_SCHEMA` (`"sim.eval_result.v2"`)
- `validateCaseName(name)`
- `buildEvalDocument({ evaluatorId, benchmarkId, cases, detail, instrument, candidateRef, measuredAt })`
- `writeEvalSnapshot(outputPath, doc, options?)`
- `WiseMemVitestReporter` (also `default` export)
- `WiseMemJestReporter`
- `validateAutoCaptureBinary(binPath)`
- `buildSafeAutoCaptureEnv(sourceEnv?)`
- `runAutoCapture(options)`
