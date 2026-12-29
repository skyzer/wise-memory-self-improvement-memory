# `wisemem-pytest`

Standalone, opt-in pytest plugin for [Wise Memory](https://github.com/skyzer/wise-memory-self-improvement-memory) that writes strict `sim.eval_result.v2` snapshots.

## Why a separate package?

Installing core `wisemem` never auto-registers a `pytest11` entry point into unrelated Python projects. Install `wisemem-pytest` only where you want pytest snapshot capture, and activate it explicitly.

## Installation

```bash
pip install wisemem-pytest
```

## Trusted Activation Guard

To prevent an untrusted repository's `pytest.ini` / `pyproject.toml` `addopts = --wisemem ...` from silently writing files on your machine, **`wisemem-pytest` requires BOTH**:

1. An explicit flag (`--wisemem`, `--wisemem-output <path>`, or `--wisemem-capture`), **AND**
2. `WISEMEM_PYTEST_ENABLE=1` in the environment.

If a `--wisemem*` flag is passed without `WISEMEM_PYTEST_ENABLE=1`, the plugin emits a single warning to `stderr` and writes **zero files**.

```bash
WISEMEM_PYTEST_ENABLE=1 pytest --wisemem-output /tmp/results.eval.json
```

## CLI Options

| Flag | Default | Description |
| --- | --- | --- |
| `--wisemem` | off | Enable `sim.eval_result.v2` snapshot writing (writes `.wisemem-state/latest-pytest.eval.json` — or `<state-dir>/latest-pytest.eval.json` — unless `--wisemem-output` or `WISEMEM_PYTEST_OUTPUT` is set). |
| `--wisemem-output PATH` | `.wisemem-state/latest-pytest.eval.json` | Output snapshot path (implies `--wisemem`; must NOT be inside `sim-log/` or `--wisemem-store`). |
| `--wisemem-benchmark ID` | `pytest-suite` | Plain identifier written to `benchmark_id`. |
| `--wisemem-candidate-ref REF` | *(omitted)* | Optional revision identifier written to `candidate_ref`. |
| `--wisemem-capture` | off | **OFF by default.** After writing the snapshot, writes an immutable per-run copy in a private `0o700` temp dir and invokes `wisemem_agent.autocapture.capture_test` in-process (fail-open, never alters pytest exit code). |
| `--wisemem-store DIR` | `sim-log` | Wise Memory store directory used by `--wisemem-capture` and the output-path guard. |
| `--wisemem-state-dir DIR` | `.wisemem-state` | Capture state directory passed to `capture_test` when `--wisemem-capture` is enabled (kept strictly separate from `--wisemem-store`). |

## Phase Aggregation & Completeness Rules

Every collected test `nodeid` is aggregated across `setup`, `call`, and `teardown`:

- `setup` failed -> `"fail"`
- `setup` skipped (including `@pytest.mark.skip`, `xfail(run=False)`) -> `"skip"` (upgraded to `"fail"` if `teardown` fails)
- `call` passed -> `"pass"` (upgraded to `"fail"` if `teardown` fails!)
- `call` failed (including strict `XPASS` where `report.failed` is `True`) -> `"fail"`
- `call` skipped (including runtime `pytest.skip` and expected `xfail`) -> `"skip"` (upgraded to `"fail"` if `teardown` fails)
- `teardown` failed -> `"fail"`

### Reruns & Duplicate Collisions

- **Duplicate collected `nodeid`s** in `session.items` are refused cleanly so collisions never overwrite results silently.
- **Rerun plugins** emitting multiple attempts for the same collected `nodeid` are aggregated deterministically: status is `"fail"` if any attempt failed (else `"pass"` if any passed, else `"skip"`), and `detail[nodeid]` records `"<pass_n>/<total_n>"`.

### Incomplete Runs Are Refused

To avoid poisoning Wise Memory baselines with truncated suites, `wisemem-pytest` refuses to write a snapshot (emitting a warning and preserving pytest's exit code) when any of the following occurs:

- Collection errors (`pytest_collectreport` failed)
- Pytest internal errors or keyboard interrupts
- Abnormal exit status (`exitstatus not in (0, 1)`, including exit codes `2`, `3`, `4`, `5`)
- Truncated runs where collected tests did not execute (e.g., `-x` / `--maxfail`)
- `--collect-only` sessions
- Distributed `pytest-xdist` runs (e.g., `-n auto` / `-n 2` / `dsession` active; run without `-n` or use JUnit XML instead)
- Any `nodeid` that violates Wise Memory's single-line printable 1–300 character case-name rule

## Safety & Atomic Writes

- By default snapshots are written to `.wisemem-state/latest-pytest.eval.json` (auto-creating `.wisemem-state/` with `0o700` permissions while refusing symlinked ancestors) so generated reports never pollute Git worktree tracking during `capture-revert --if-reverted`.
- Snapshot output is validated byte-for-byte via `wisemem.readers._parse_eval_document_bytes` before atomic replacement.
- Writes use a private `0o700` sibling staging directory, `O_NOFOLLOW`, `fsync`, and `os.replace`, refusing symlinked ancestors/targets and refusing any destination inside `sim-log/`.
- When `--wisemem-capture` is enabled, `capture_test` receives an immutable per-run copy written in a private `0o700` temp directory (preserving exact bytes and `mtime`, cleaned up immediately afterward) so concurrent pytest runs never race on the shared output filename.
- Pytest's exit code is **never** modified.
