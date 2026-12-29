export declare const EVAL_SCHEMA: "sim.eval_result.v2";
export declare const STATUSES: readonly ["pass", "fail", "skip"];

export type CaseStatus = "pass" | "fail" | "skip";

export interface EvalDocumentV2 {
  schema: "sim.eval_result.v2";
  evaluator_id: string;
  benchmark_id: string;
  measured_at: string;
  cases: Record<string, CaseStatus>;
  detail?: Record<string, string>;
  instrument?: Record<string, string>;
  labels?: Record<string, string>;
  candidate_ref?: string;
  uncommitted_edits?: boolean;
  stated_by_author?: string[];
}

export interface BuildEvalDocumentInput {
  evaluatorId: string;
  benchmarkId: string;
  cases: Record<string, CaseStatus> | Map<string, CaseStatus> | ReadonlyArray<readonly [string, CaseStatus]>;
  detail?: Record<string, string>;
  instrument?: Record<string, string>;
  labels?: Record<string, string>;
  candidateRef?: string;
  uncommittedEdits?: boolean;
  measuredAt?: string | Date;
  statedByAuthor?: string[];
}

export interface WriteEvalSnapshotOptions {
  storeDir?: string;
  createParent?: boolean;
}

export interface AutoCaptureOptions {
  wisememAgentBin: string;
  outputPath: string;
  storePath?: string;
  stateDir?: string;
  /** Repository root passed via `--repo-root` (defaults to `process.cwd()`). */
  repoRoot?: string;
  /** Published report path(s) passed via repeatable `--ignore-dirty` so reports never block exact revert checks. */
  ignoreDirty?: string[];
  timeoutMs?: number;
  maxBuffer?: number;
  extraArgs?: string[];
  env?: NodeJS.ProcessEnv;
}

export interface AutoCaptureResult {
  ok: boolean;
  status: number | null;
  signal: NodeJS.Signals | null;
  stdout: string;
  stderr: string;
  error: Error | null;
  argv: string[];
}

export interface WiseMemReporterOptions {
  outputPath?: string;
  output?: string;
  evaluatorId?: string;
  benchmarkId?: string;
  candidateRef?: string;
  rootDir?: string;
  repoRoot?: string;
  instrument?: Record<string, string>;
  labels?: Record<string, string>;
  storePath?: string;
  stateDir?: string;
  /** Strictly OFF (`false`) by default. Requires explicit absolute `wisememAgentBin`. */
  autoCapture?: boolean;
  wisememAgentBin?: string;
  autoCaptureTimeoutMs?: number;
  autoCaptureMaxBuffer?: number;
  autoCaptureExtraArgs?: string[];
}

export interface WiseMemJestReporterOptions extends WiseMemReporterOptions {
  jestVersion?: string;
}

export interface SnapshotResult {
  outputPath: string;
  document: EvalDocumentV2;
}

export declare function validateCaseName(name: string): string;
export declare function buildEvalDocument(input: BuildEvalDocumentInput): EvalDocumentV2;
export declare function writeEvalSnapshot(
  outputPath: string,
  doc: EvalDocumentV2,
  options?: WriteEvalSnapshotOptions,
): string;
export declare function validateAutoCaptureBinary(binPath: string): string;
export declare function buildSafeAutoCaptureEnv(sourceEnv?: NodeJS.ProcessEnv): Record<string, string>;
export declare function runAutoCapture(options: AutoCaptureOptions): AutoCaptureResult;

export declare class WiseMemVitestReporter {
  options: Required<
    Pick<
      WiseMemReporterOptions,
      | "outputPath"
      | "evaluatorId"
      | "benchmarkId"
      | "candidateRef"
      | "rootDir"
      | "repoRoot"
      | "instrument"
      | "storePath"
      | "stateDir"
      | "autoCapture"
      | "wisememAgentBin"
      | "autoCaptureTimeoutMs"
      | "autoCaptureMaxBuffer"
      | "autoCaptureExtraArgs"
    >
  > & { labels?: Record<string, string> };
  lastResult: SnapshotResult | null;
  lastError: Error | null;
  lastCaptureResult: AutoCaptureResult | { ok: false; error: Error } | null;

  constructor(options?: WiseMemReporterOptions);
  onInit(ctx: unknown): void;
  onTestRunStart(): void;
  onWatcherRerun(files?: string[], trigger?: string): void;
  onTestCaseResult(testCase: unknown): void;
  onTestRunEnd(testModules?: unknown[], unhandledErrors?: unknown[], reason?: string): void;
  onFinished(files?: unknown[], errors?: unknown[]): void;
}

export declare class WiseMemJestReporter {
  options: Required<
    Pick<
      WiseMemJestReporterOptions,
      | "outputPath"
      | "evaluatorId"
      | "benchmarkId"
      | "candidateRef"
      | "rootDir"
      | "repoRoot"
      | "jestVersion"
      | "instrument"
      | "storePath"
      | "stateDir"
      | "autoCapture"
      | "wisememAgentBin"
      | "autoCaptureTimeoutMs"
      | "autoCaptureMaxBuffer"
      | "autoCaptureExtraArgs"
    >
  > & { labels?: Record<string, string> };
  lastResult: SnapshotResult | null;
  lastError: Error | null;
  lastCaptureResult: AutoCaptureResult | { ok: false; error: Error } | null;

  constructor(globalConfigOrOptions?: Record<string, unknown> | WiseMemJestReporterOptions, reporterOptions?: WiseMemJestReporterOptions);
  onRunStart(results?: unknown, options?: unknown): void;
  onTestResult(test: unknown, testResult: unknown, aggregatedResult?: unknown): void;
  onRunComplete(contexts: unknown, results: unknown): void;
}

export default WiseMemVitestReporter;
