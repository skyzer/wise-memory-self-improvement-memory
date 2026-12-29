#!/usr/bin/env python3
"""Deterministic latency & byte-overhead benchmark for Wise Memory's risk-only hooks.

Constructs isolated temporary stores (0 attempts / absent, 20 attempts, and 200
attempts — mixing clean kept fixes, dropped regressions, and cross-model kept
workarounds, plus a clean-only 20-attempt store for session-start silence) and
measures BOTH:

1. In-process Python call latency (min, median, p95, max, mean in ms over N=50
   iterations after warmup) via ``wisemem_agent.hooks.session_start``,
   ``wisemem_agent.hooks.pre_edit``, and standalone ``wisemem.analysis.why`` +
   ``format_why_text``.
2. Real CLI subprocess invocation latency (min, median, p95, max, mean in ms
   over N=15 iterations after warmup) via ``python3 -m wisemem_agent.cli`` with
   ``--no-home-config`` (hooks) and ``python3 -m wisemem.cli`` (standalone
   ``why``), with isolated env vars so runs are reproducible across machines.
3. Exact stdout byte counts and context character counts across output formats
   (``text``, ``claude-hook-json``, ``codex-hook-json``, ``gemini-hook-json``)
   and comparators (``pre-edit --mode risk-only``, 4,000-char capped
   ``pre-edit --mode all``, and uncapped standalone ``wisemem why --file ...``),
   alongside an explicitly labelled heuristic ``approx_tokens_chars_div_4``
   (``len(chars) / 4``, NOT an exact model tokenizer count).

Zero third-party dependencies (Python 3.11+ stdlib only).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import wisemem  # noqa: E402
from wisemem.analysis import format_why_text, why  # noqa: E402
from wisemem.core import SCHEMA, import_attempt  # noqa: E402
from wisemem_agent.hooks import (  # noqa: E402
    MAX_COMPACT_CONTEXT_CHARS,
    MAX_CONTEXT_CHARS,
    format_claude_hook_output,
    format_codex_hook_output,
    format_gemini_hook_output,
    pre_edit,
    session_start,
)

BENCHMARK_SCHEMA = "wisemem.hooks_benchmark.v1"
ACTIVE_MODEL = "gpt-5.4"
PRIOR_MODEL = "claude-sonnet-4-5"
SECOND_PRIOR_MODEL = "gemini-2.5-pro"
ACTIVE_HARNESS = "codex"
CLEAN_FILE = "src/clean_service.py"
FLAGGED_FILE = "src/voice_controller.py"

_MODEL_ENV_KEYS_TO_STRIP = (
    "WISEMEM_MODEL",
    "WISEMEM_HARNESS",
    "WISEMEM_EFFORT",
    "ANTHROPIC_MODEL",
    "CLAUDE_MODEL",
    "OPENAI_MODEL",
    "CODEX_MODEL",
    "GEMINI_MODEL",
    "AGENT_MODEL",
    "LLM_MODEL",
    "OPENROUTER_MODEL",
    "OLLAMA_MODEL",
    "DEEPSEEK_MODEL",
    "QWEN_MODEL",
    "XAI_MODEL",
    "MISTRAL_MODEL",
    "BEDROCK_MODEL",
    "VERTEX_MODEL",
    "OPENCODE_MODEL",
    "OPENCODE_CONFIG_CONTENT",
)


def _deterministic_sha(tag: str) -> str:
    return hashlib.sha256(tag.encode("utf-8")).hexdigest()


def _make_attempt(
    *,
    index: int,
    problem: str,
    what: str,
    files: list[str],
    predicted_case: str,
    kept: bool,
    model: str,
    harness: str = "claude-code",
    regressed_case: str | None = None,
    note: str = "",
    base_time: datetime,
) -> dict[str, Any]:
    pred_dt = base_time + timedelta(minutes=index * 5)
    res_dt = pred_dt + timedelta(seconds=30)
    meas_dt = pred_dt + timedelta(seconds=45)
    aid_suffix = hashlib.sha256(f"wisemem-hook-bench-{index}-{problem}".encode("utf-8")).hexdigest()[:8]
    attempt_id = f"{pred_dt.strftime('%Y-%m-%d')}-{aid_suffix}"

    fixed = [{"id": predicted_case, "was": "fail", "now": "pass"}]
    regressed = [{"id": regressed_case, "was": "pass", "now": "fail"}] if regressed_case else []
    before_pass = 19
    before_fail = 1
    after_pass = before_pass + 1 - (1 if regressed_case else 0)
    after_fail = before_fail - 1 + (1 if regressed_case else 0)

    return {
        "schema": SCHEMA,
        "id": attempt_id,
        "problem": problem,
        "what": what,
        "files": sorted(set(files)),
        "predicted": [predicted_case],
        "predicted_at": pred_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "measured": {
            "at": meas_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "results_sha256": _deterministic_sha(f"res-{attempt_id}"),
            "baseline_sha256": _deterministic_sha(f"base-{attempt_id}"),
            "results_time": res_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "results_time_from": "document",
            "prediction_written_after_results": False,
            "before_counts": {"pass": before_pass, "fail": before_fail, "skip": 0},
            "counts": {"pass": after_pass, "fail": after_fail, "skip": 0},
            "fixed": fixed,
            "missed": [],
            "regressed": regressed,
            "also_improved": [],
            "already_passing": [],
            "setting": {
                "evaluator": "pytest",
                "benchmark": "unit-suite",
                "instrument": {},
                "labels": {"harness": harness, "model": model},
                "revision": f"rev{index:04d}",
                "baseline_revision": f"base{index:04d}",
                "uncommitted_edits": [],
                "comparison_rule": "sim-default",
                "stated_by_author": ["harness", "model"],
            },
        },
        "decided": {
            "kept": kept,
            "at": meas_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "note": note,
        },
    }


def _populate_store(
    store: Path,
    *,
    total_attempts: int,
    clean_only: bool = False,
) -> dict[str, int]:
    """Populate a deterministic valid sim-log store and return exact fixture counts."""

    base_time = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
    attempts: list[dict[str, Any]] = []
    idx = 0

    if clean_only:
        clean_file_count = min(3, total_attempts)
        for j in range(clean_file_count):
            attempts.append(
                _make_attempt(
                    index=idx,
                    problem=f"clean-service-fix-{j + 1}",
                    what=f"Handle edge case {j + 1} cleanly in clean_service",
                    files=[CLEAN_FILE],
                    predicted_case=f"test_clean_service_case_{j + 1}",
                    kept=True,
                    model=ACTIVE_MODEL,
                    harness=ACTIVE_HARNESS,
                    note="Verified clean under active model",
                    base_time=base_time,
                )
            )
            idx += 1
        while len(attempts) < total_attempts:
            k = len(attempts)
            attempts.append(
                _make_attempt(
                    index=idx,
                    problem=f"module-clean-{k:03d}",
                    what=f"Fix deterministic parser check #{k}",
                    files=[f"src/module_{k:03d}.py"],
                    predicted_case=f"test_module_{k:03d}_ok",
                    kept=True,
                    model=ACTIVE_MODEL,
                    harness=ACTIVE_HARNESS,
                    note="Clean pass under active model",
                    base_time=base_time,
                )
            )
            idx += 1
        for att in attempts:
            import_attempt(store, att)
        return {
            "total_attempts": len(attempts),
            "clean_kept_active_model": len(attempts),
            "dropped_regressions": 0,
            "cross_model_kept": 0,
            "clean_file_attempts": clean_file_count,
            "flagged_file_attempts": 0,
        }

    # Mixed realistic store: clean kept fixes + dropped regressions + cross-model kept workarounds.
    if total_attempts == 20:
        clean_file_n = 3
        flagged_clean_n = 2
        flagged_dropped_n = 2
        flagged_drift_n = 1
        other_dropped_n = 1
        other_drift_n = 2
    elif total_attempts == 200:
        clean_file_n = 5
        flagged_clean_n = 3
        flagged_dropped_n = 2
        flagged_drift_n = 1
        other_dropped_n = 13
        other_drift_n = 14
    else:
        raise ValueError(f"unsupported fixture size: {total_attempts}")

    # 1. Clean kept fixes on CLEAN_FILE under ACTIVE_MODEL (0 risks -> risk-only emits 0 bytes!).
    for j in range(clean_file_n):
        attempts.append(
            _make_attempt(
                index=idx,
                problem=f"clean-service-case-{j + 1}",
                what=f"Normalize retry backoff bucket #{j + 1} in clean_service",
                files=[CLEAN_FILE],
                predicted_case=f"test_clean_service_case_{j + 1}",
                kept=True,
                model=ACTIVE_MODEL,
                harness=ACTIVE_HARNESS,
                note="Clean kept fix verified on active model",
                base_time=base_time,
            )
        )
        idx += 1

    # 2. Flagged file (FLAGGED_FILE): mix of dropped regressions, cross-model kept workaround, and clean kept fixes.
    for j in range(flagged_dropped_n):
        attempts.append(
            _make_attempt(
                index=idx,
                problem=f"voice-silence-trap-{j + 1}",
                what=f"Increase global silence timeout to {10 + j * 2}s across all call states",
                files=[FLAGGED_FILE],
                predicted_case=f"test_account_lookup_pause_{j + 1}",
                kept=False,
                model=PRIOR_MODEL,
                harness="claude-code",
                regressed_case=f"test_voicemail_hangup_{j + 1}",
                note="Global silence increase traps voicemail bots; gate pause extension on lookup intent instead",
                base_time=base_time,
            )
        )
        idx += 1

    for j in range(flagged_drift_n):
        attempts.append(
            _make_attempt(
                index=idx,
                problem=f"voice-intent-guard-{j + 1}",
                what="Hold turn timer only when caller utters lookup phrase before silence",
                files=[FLAGGED_FILE],
                predicted_case=f"test_intent_lookup_hold_{j + 1}",
                kept=True,
                model=PRIOR_MODEL,
                harness="claude-code",
                note="Verified workaround on prior model; needs re-verification on model upgrade",
                base_time=base_time,
            )
        )
        idx += 1

    for j in range(flagged_clean_n):
        attempts.append(
            _make_attempt(
                index=idx,
                problem=f"voice-metrics-label-{j + 1}",
                what=f"Emit structured latency histogram bucket #{j + 1}",
                files=[FLAGGED_FILE],
                predicted_case=f"test_voice_metrics_label_{j + 1}",
                kept=True,
                model=ACTIVE_MODEL,
                harness=ACTIVE_HARNESS,
                note="Already verified under active model",
                base_time=base_time,
            )
        )
        idx += 1

    # 3. Other dropped regressions across other repo files.
    for j in range(other_dropped_n):
        attempts.append(
            _make_attempt(
                index=idx,
                problem=f"auth-retry-trap-{j + 1:02d}",
                what=f"Disable jitter on token refresh retry #{j + 1}",
                files=[f"src/auth_retry_{j + 1:02d}.py"],
                predicted_case=f"test_auth_retry_fast_{j + 1:02d}",
                kept=False,
                model=PRIOR_MODEL,
                harness="claude-code",
                regressed_case=f"test_auth_thundering_herd_{j + 1:02d}",
                note="Removing jitter triggers 429 burst under load",
                base_time=base_time,
            )
        )
        idx += 1

    # 4. Other cross-model kept workarounds across other repo files.
    for j in range(other_drift_n):
        prior_m = PRIOR_MODEL if j % 2 == 0 else SECOND_PRIOR_MODEL
        prior_h = "claude-code" if j % 2 == 0 else "gemini-cli"
        attempts.append(
            _make_attempt(
                index=idx,
                problem=f"legacy-workaround-{j + 1:02d}",
                what=f"Add explicit JSON fence repair prompt guard #{j + 1}",
                files=[f"src/prompt_guard_{j + 1:02d}.py"],
                predicted_case=f"test_json_fence_repair_{j + 1:02d}",
                kept=True,
                model=prior_m,
                harness=prior_h,
                note="Workaround for older model output formatting",
                base_time=base_time,
            )
        )
        idx += 1

    # 5. Fill remaining slots with clean kept fixes under ACTIVE_MODEL.
    other_clean_n = 0
    while len(attempts) < total_attempts:
        other_clean_n += 1
        attempts.append(
            _make_attempt(
                index=idx,
                problem=f"service-clean-fix-{other_clean_n:03d}",
                what=f"Handle pagination cursor boundary #{other_clean_n}",
                files=[f"src/service_mod_{other_clean_n:03d}.py"],
                predicted_case=f"test_pagination_cursor_{other_clean_n:03d}",
                kept=True,
                model=ACTIVE_MODEL,
                harness=ACTIVE_HARNESS,
                note="Clean pass under active model",
                base_time=base_time,
            )
        )
        idx += 1

    for att in attempts:
        import_attempt(store, att)

    return {
        "total_attempts": len(attempts),
        "clean_kept_active_model": clean_file_n + flagged_clean_n + other_clean_n,
        "dropped_regressions": flagged_dropped_n + other_dropped_n,
        "cross_model_kept": flagged_drift_n + other_drift_n,
        "clean_file_attempts": clean_file_n,
        "flagged_file_attempts": flagged_dropped_n + flagged_drift_n + flagged_clean_n,
    }


def _summarize_ms(samples_ms: list[float]) -> dict[str, float]:
    ordered = sorted(samples_ms)
    n = len(ordered)
    p95_idx = min(n - 1, max(0, math.ceil(0.95 * n) - 1))
    return {
        "samples": n,
        "min_ms": round(ordered[0], 3),
        "median_ms": round(statistics.median(ordered), 3),
        "p95_ms": round(ordered[p95_idx], 3),
        "max_ms": round(ordered[-1], 3),
        "mean_ms": round(statistics.fmean(ordered), 3),
    }


def _time_in_process(fn: Callable[[], Any], *, iterations: int, warmup: int) -> tuple[Any, dict[str, float]]:
    last: Any = None
    for _ in range(warmup):
        last = fn()
    samples: list[float] = []
    for _ in range(iterations):
        t0 = time.perf_counter_ns()
        last = fn()
        t1 = time.perf_counter_ns()
        samples.append((t1 - t0) / 1_000_000.0)
    return last, _summarize_ms(samples)


def _clean_env() -> dict[str, str]:
    env = dict(os.environ)
    for key in _MODEL_ENV_KEYS_TO_STRIP:
        env.pop(key, None)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{existing_pp}" if existing_pp else str(SRC_DIR)
    env["PYTHONUTF8"] = "1"
    return env


def _time_subprocess(
    cli_args: list[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    iterations: int,
    warmup: int,
    cli_module: str = "wisemem_agent.cli",
) -> tuple[bytes, dict[str, float]]:
    cmd = [sys.executable, "-m", cli_module, *cli_args]
    last_stdout = b""
    for _ in range(warmup):
        proc = subprocess.run(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"CLI warmup failed ({proc.returncode}): {cmd}\nstderr: {proc.stderr.decode('utf-8', 'replace')}")
        last_stdout = proc.stdout

    samples: list[float] = []
    for _ in range(iterations):
        t0 = time.perf_counter_ns()
        proc = subprocess.run(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, check=False)
        t1 = time.perf_counter_ns()
        if proc.returncode != 0:
            raise RuntimeError(f"CLI run failed ({proc.returncode}): {cmd}\nstderr: {proc.stderr.decode('utf-8', 'replace')}")
        samples.append((t1 - t0) / 1_000_000.0)
        last_stdout = proc.stdout
    return last_stdout, _summarize_ms(samples)


def _format_in_process_output(
    result: Mapping[str, Any],
    *,
    subcommand: str,
    output_format: str,
) -> str:
    if output_format == "text":
        return str(result.get("context", ""))
    if output_format == "claude-hook-json":
        event = "SessionStart" if subcommand == "session-start" else "PreToolUse"
        return format_claude_hook_output(result, event=event)
    if output_format == "codex-hook-json":
        return format_codex_hook_output(result, event="SessionStart")
    if output_format == "gemini-hook-json":
        event = "BeforeAgent" if subcommand == "session-start" else "BeforeTool"
        return format_gemini_hook_output(result, event=event)
    raise ValueError(f"unsupported output format: {output_format}")


def _measure_case(
    *,
    name: str,
    subcommand: str,
    store: Path,
    repo_root: Path,
    output_format: str,
    mode: str | None = None,
    file_path: str | None = None,
    env: Mapping[str, str],
    in_proc_iters: int,
    in_proc_warmup: int,
    subproc_iters: int,
    subproc_warmup: int,
) -> dict[str, Any]:
    if subcommand == "session-start":
        cli_module = "wisemem_agent.cli"

        def _call() -> dict[str, Any]:
            return session_start(
                store,
                model_override=ACTIVE_MODEL,
                harness_override=ACTIVE_HARNESS,
                allow_home_config=False,
            )

        cli_args = [
            "--store",
            str(store),
            "session-start",
            "--model",
            ACTIVE_MODEL,
            "--harness",
            ACTIVE_HARNESS,
            "--no-home-config",
            "--output",
            output_format,
            "--fail-open",
        ]
    elif subcommand == "pre-edit":
        assert mode is not None and file_path is not None
        cli_module = "wisemem_agent.cli"

        def _call() -> dict[str, Any]:
            return pre_edit(
                store,
                files=[file_path],
                repo_root=repo_root,
                mode=mode,
                model_override=ACTIVE_MODEL,
                harness_override=ACTIVE_HARNESS,
                allow_home_config=False,
            )

        cli_args = [
            "--store",
            str(store),
            "pre-edit",
            "--file",
            file_path,
            "--repo-root",
            str(repo_root),
            "--mode",
            mode,
            "--model",
            ACTIVE_MODEL,
            "--harness",
            ACTIVE_HARNESS,
            "--no-home-config",
            "--output",
            output_format,
            "--fail-open",
        ]
    elif subcommand == "why":
        assert file_path is not None and output_format == "text"
        cli_module = "wisemem.cli"

        def _call() -> dict[str, Any]:
            report = why(store, files=[file_path])
            return {"context": format_why_text(report), "why": report}

        cli_args = [
            "--store",
            str(store),
            "why",
            "--file",
            file_path,
            "--output",
            "text",
        ]
    else:
        raise ValueError(f"unknown subcommand: {subcommand}")

    def _call_and_render() -> tuple[dict[str, Any], str]:
        res = _call()
        rendered = _format_in_process_output(res, subcommand=subcommand, output_format=output_format)
        return res, rendered

    (res_obj, in_proc_stdout_str), in_proc_stats = _time_in_process(
        _call_and_render,
        iterations=in_proc_iters,
        warmup=in_proc_warmup,
    )
    in_proc_stdout_bytes = in_proc_stdout_str.encode("utf-8")

    cli_stdout_bytes, subproc_stats = _time_subprocess(
        cli_args,
        cwd=repo_root,
        env=env,
        iterations=subproc_iters,
        warmup=subproc_warmup,
        cli_module=cli_module,
    )

    if cli_stdout_bytes != in_proc_stdout_bytes:
        raise AssertionError(
            f"CLI stdout mismatch for {name}: in_process={len(in_proc_stdout_bytes)}B vs cli={len(cli_stdout_bytes)}B"
        )

    context_str = str(res_obj.get("context", ""))
    context_chars = len(context_str)
    stdout_bytes = len(cli_stdout_bytes)
    stdout_chars = len(cli_stdout_bytes.decode("utf-8"))

    return {
        "name": name,
        "subcommand": subcommand,
        "mode": mode,
        "file": file_path,
        "output_format": output_format,
        "stdout_bytes": stdout_bytes,
        "context_chars": context_chars,
        "approx_tokens_chars_div_4": round(context_chars / 4.0, 2),
        "stdout_approx_tokens_chars_div_4": round(stdout_chars / 4.0, 2),
        "in_process_ms": in_proc_stats,
        "subprocess_ms": subproc_stats,
    }


def run_benchmark(
    *,
    in_proc_iters: int = 50,
    in_proc_warmup: int = 3,
    subproc_iters: int = 15,
    subproc_warmup: int = 1,
) -> dict[str, Any]:
    env = _clean_env()

    with tempfile.TemporaryDirectory(prefix="wisemem-hooks-bench-") as td:
        root = Path(td)
        repo_root = root / "repo"
        (repo_root / "src").mkdir(parents=True)
        (repo_root / CLEAN_FILE).write_text("# clean service\n", encoding="utf-8")
        (repo_root / FLAGGED_FILE).write_text("# voice controller\n", encoding="utf-8")

        absent_store = root / "absent-sim-log"
        clean_store_20 = root / "clean-sim-log-20"
        store_20 = root / "sim-log-20"
        store_200 = root / "sim-log-200"

        fixtures = {
            "absent_0": {
                "total_attempts": 0,
                "clean_kept_active_model": 0,
                "dropped_regressions": 0,
                "cross_model_kept": 0,
                "clean_file_attempts": 0,
                "flagged_file_attempts": 0,
            },
            "clean_20": _populate_store(clean_store_20, total_attempts=20, clean_only=True),
            "populated_20": _populate_store(store_20, total_attempts=20, clean_only=False),
            "populated_200": _populate_store(store_200, total_attempts=200, clean_only=False),
        }

        scenarios: list[tuple[str, str, Path, str, str | None, str | None]] = [
            # 1. Absent store across all hook output formats
            ("absent_session_start_text", "session-start", absent_store, "text", None, None),
            ("absent_session_start_claude", "session-start", absent_store, "claude-hook-json", None, None),
            ("absent_session_start_codex", "session-start", absent_store, "codex-hook-json", None, None),
            ("absent_session_start_gemini", "session-start", absent_store, "gemini-hook-json", None, None),
            ("absent_pre_edit_text", "pre-edit", absent_store, "text", "risk-only", CLEAN_FILE),
            ("absent_pre_edit_claude", "pre-edit", absent_store, "claude-hook-json", "risk-only", CLEAN_FILE),
            ("absent_pre_edit_gemini", "pre-edit", absent_store, "gemini-hook-json", "risk-only", CLEAN_FILE),
            # 2. Clean populated store (20 attempts, all verified under active model, 0 traps)
            ("clean_20_session_start_text", "session-start", clean_store_20, "text", None, None),
            ("clean_20_session_start_claude", "session-start", clean_store_20, "claude-hook-json", None, None),
            ("clean_20_session_start_codex", "session-start", clean_store_20, "codex-hook-json", None, None),
            ("clean_20_session_start_gemini", "session-start", clean_store_20, "gemini-hook-json", None, None),
            # 3. Mixed 20-attempt store: session-start + clean file vs flagged file (risk-only vs capped all vs standalone why)
            ("store_20_session_start_text", "session-start", store_20, "text", None, None),
            ("store_20_session_start_claude", "session-start", store_20, "claude-hook-json", None, None),
            ("store_20_session_start_codex", "session-start", store_20, "codex-hook-json", None, None),
            ("store_20_session_start_gemini", "session-start", store_20, "gemini-hook-json", None, None),
            ("store_20_clean_file_risk_only_text", "pre-edit", store_20, "text", "risk-only", CLEAN_FILE),
            ("store_20_clean_file_risk_only_claude", "pre-edit", store_20, "claude-hook-json", "risk-only", CLEAN_FILE),
            ("store_20_clean_file_risk_only_gemini", "pre-edit", store_20, "gemini-hook-json", "risk-only", CLEAN_FILE),
            ("store_20_clean_file_all_text", "pre-edit", store_20, "text", "all", CLEAN_FILE),
            ("store_20_clean_file_standalone_why_text", "why", store_20, "text", None, CLEAN_FILE),
            ("store_20_flagged_file_risk_only_text", "pre-edit", store_20, "text", "risk-only", FLAGGED_FILE),
            ("store_20_flagged_file_risk_only_claude", "pre-edit", store_20, "claude-hook-json", "risk-only", FLAGGED_FILE),
            ("store_20_flagged_file_risk_only_gemini", "pre-edit", store_20, "gemini-hook-json", "risk-only", FLAGGED_FILE),
            ("store_20_flagged_file_all_text", "pre-edit", store_20, "text", "all", FLAGGED_FILE),
            ("store_20_flagged_file_standalone_why_text", "why", store_20, "text", None, FLAGGED_FILE),
            # 4. Mixed 200-attempt store: session-start + clean file vs flagged file (risk-only vs capped all vs standalone why)
            ("store_200_session_start_text", "session-start", store_200, "text", None, None),
            ("store_200_session_start_claude", "session-start", store_200, "claude-hook-json", None, None),
            ("store_200_session_start_codex", "session-start", store_200, "codex-hook-json", None, None),
            ("store_200_session_start_gemini", "session-start", store_200, "gemini-hook-json", None, None),
            ("store_200_clean_file_risk_only_text", "pre-edit", store_200, "text", "risk-only", CLEAN_FILE),
            ("store_200_clean_file_risk_only_claude", "pre-edit", store_200, "claude-hook-json", "risk-only", CLEAN_FILE),
            ("store_200_clean_file_risk_only_gemini", "pre-edit", store_200, "gemini-hook-json", "risk-only", CLEAN_FILE),
            ("store_200_clean_file_all_text", "pre-edit", store_200, "text", "all", CLEAN_FILE),
            ("store_200_clean_file_standalone_why_text", "why", store_200, "text", None, CLEAN_FILE),
            ("store_200_flagged_file_risk_only_text", "pre-edit", store_200, "text", "risk-only", FLAGGED_FILE),
            ("store_200_flagged_file_risk_only_claude", "pre-edit", store_200, "claude-hook-json", "risk-only", FLAGGED_FILE),
            ("store_200_flagged_file_risk_only_gemini", "pre-edit", store_200, "gemini-hook-json", "risk-only", FLAGGED_FILE),
            ("store_200_flagged_file_all_text", "pre-edit", store_200, "text", "all", FLAGGED_FILE),
            ("store_200_flagged_file_standalone_why_text", "why", store_200, "text", None, FLAGGED_FILE),
        ]

        results: dict[str, dict[str, Any]] = {}
        for name, subcmd, st, out_fmt, mode, fp in scenarios:
            results[name] = _measure_case(
                name=name,
                subcommand=subcmd,
                store=st,
                repo_root=repo_root,
                output_format=out_fmt,
                mode=mode,
                file_path=fp,
                env=env,
                in_proc_iters=in_proc_iters,
                in_proc_warmup=in_proc_warmup,
                subproc_iters=subproc_iters,
                subproc_warmup=subproc_warmup,
            )

    # Guardrail assertions: verify zero-noise invariants honestly.
    assert results["absent_session_start_text"]["stdout_bytes"] == 0
    assert results["absent_session_start_claude"]["stdout_bytes"] == 0
    assert results["absent_session_start_codex"]["stdout_bytes"] == 0
    assert results["absent_session_start_gemini"]["stdout_bytes"] == 3  # "{}\n"
    assert results["clean_20_session_start_text"]["stdout_bytes"] == 0
    assert results["clean_20_session_start_gemini"]["stdout_bytes"] == 3
    assert results["store_20_clean_file_risk_only_text"]["stdout_bytes"] == 0
    assert results["store_20_clean_file_risk_only_gemini"]["stdout_bytes"] == 3
    assert results["store_20_clean_file_all_text"]["stdout_bytes"] > 0
    assert results["store_20_clean_file_standalone_why_text"]["stdout_bytes"] > 0
    assert results["store_200_clean_file_risk_only_text"]["stdout_bytes"] == 0
    assert results["store_200_clean_file_risk_only_gemini"]["stdout_bytes"] == 3
    assert results["store_200_clean_file_all_text"]["stdout_bytes"] > 0
    assert results["store_200_clean_file_standalone_why_text"]["stdout_bytes"] > 0
    assert 0 < results["store_20_flagged_file_risk_only_text"]["stdout_bytes"] < results["store_20_flagged_file_all_text"]["stdout_bytes"]
    assert 0 < results["store_20_flagged_file_risk_only_text"]["stdout_bytes"] < results["store_20_flagged_file_standalone_why_text"]["stdout_bytes"]
    assert 0 < results["store_200_flagged_file_risk_only_text"]["stdout_bytes"] < results["store_200_flagged_file_all_text"]["stdout_bytes"]
    assert 0 < results["store_200_flagged_file_risk_only_text"]["stdout_bytes"] < results["store_200_flagged_file_standalone_why_text"]["stdout_bytes"]
    assert results["store_200_flagged_file_all_text"]["context_chars"] <= MAX_CONTEXT_CHARS
    assert results["store_200_flagged_file_standalone_why_text"]["stdout_bytes"] > results["store_200_flagged_file_all_text"]["stdout_bytes"]

    def _reduction_pct(small: int, large: int) -> float:
        return round(((large - small) / large) * 100.0, 2) if large > 0 else 0.0

    summary = {
        "absent_store_stdout_bytes": {
            "text": results["absent_session_start_text"]["stdout_bytes"],
            "claude_hook_json": results["absent_session_start_claude"]["stdout_bytes"],
            "codex_hook_json": results["absent_session_start_codex"]["stdout_bytes"],
            "gemini_hook_json": results["absent_session_start_gemini"]["stdout_bytes"],
        },
        "absent_store_session_start_median_ms": {
            "text": {
                "in_process": results["absent_session_start_text"]["in_process_ms"]["median_ms"],
                "subprocess": results["absent_session_start_text"]["subprocess_ms"]["median_ms"],
            },
            "claude_hook_json": {
                "in_process": results["absent_session_start_claude"]["in_process_ms"]["median_ms"],
                "subprocess": results["absent_session_start_claude"]["subprocess_ms"]["median_ms"],
            },
            "codex_hook_json": {
                "in_process": results["absent_session_start_codex"]["in_process_ms"]["median_ms"],
                "subprocess": results["absent_session_start_codex"]["subprocess_ms"]["median_ms"],
            },
            "gemini_hook_json": {
                "in_process": results["absent_session_start_gemini"]["in_process_ms"]["median_ms"],
                "subprocess": results["absent_session_start_gemini"]["subprocess_ms"]["median_ms"],
            },
        },
        "clean_file_20_attempts": {
            "risk_only_text_bytes": results["store_20_clean_file_risk_only_text"]["stdout_bytes"],
            "risk_only_context_chars": results["store_20_clean_file_risk_only_text"]["context_chars"],
            "risk_only_gemini_bytes": results["store_20_clean_file_risk_only_gemini"]["stdout_bytes"],
            "capped_all_mode_text_bytes": results["store_20_clean_file_all_text"]["stdout_bytes"],
            "capped_all_mode_context_chars": results["store_20_clean_file_all_text"]["context_chars"],
            "standalone_why_text_bytes": results["store_20_clean_file_standalone_why_text"]["stdout_bytes"],
            "standalone_why_context_chars": results["store_20_clean_file_standalone_why_text"]["context_chars"],
            "byte_reduction_vs_capped_all_pct": _reduction_pct(
                results["store_20_clean_file_risk_only_text"]["stdout_bytes"],
                results["store_20_clean_file_all_text"]["stdout_bytes"],
            ),
            "byte_reduction_vs_standalone_why_pct": _reduction_pct(
                results["store_20_clean_file_risk_only_text"]["stdout_bytes"],
                results["store_20_clean_file_standalone_why_text"]["stdout_bytes"],
            ),
        },
        "clean_file_200_attempts": {
            "risk_only_text_bytes": results["store_200_clean_file_risk_only_text"]["stdout_bytes"],
            "risk_only_context_chars": results["store_200_clean_file_risk_only_text"]["context_chars"],
            "risk_only_gemini_bytes": results["store_200_clean_file_risk_only_gemini"]["stdout_bytes"],
            "capped_all_mode_text_bytes": results["store_200_clean_file_all_text"]["stdout_bytes"],
            "capped_all_mode_context_chars": results["store_200_clean_file_all_text"]["context_chars"],
            "standalone_why_text_bytes": results["store_200_clean_file_standalone_why_text"]["stdout_bytes"],
            "standalone_why_context_chars": results["store_200_clean_file_standalone_why_text"]["context_chars"],
            "byte_reduction_vs_capped_all_pct": _reduction_pct(
                results["store_200_clean_file_risk_only_text"]["stdout_bytes"],
                results["store_200_clean_file_all_text"]["stdout_bytes"],
            ),
            "byte_reduction_vs_standalone_why_pct": _reduction_pct(
                results["store_200_clean_file_risk_only_text"]["stdout_bytes"],
                results["store_200_clean_file_standalone_why_text"]["stdout_bytes"],
            ),
        },
        "flagged_file_20_attempts": {
            "risk_only_text_bytes": results["store_20_flagged_file_risk_only_text"]["stdout_bytes"],
            "risk_only_context_chars": results["store_20_flagged_file_risk_only_text"]["context_chars"],
            "capped_all_mode_text_bytes": results["store_20_flagged_file_all_text"]["stdout_bytes"],
            "capped_all_mode_context_chars": results["store_20_flagged_file_all_text"]["context_chars"],
            "standalone_why_text_bytes": results["store_20_flagged_file_standalone_why_text"]["stdout_bytes"],
            "standalone_why_context_chars": results["store_20_flagged_file_standalone_why_text"]["context_chars"],
            "byte_reduction_vs_capped_all_pct": _reduction_pct(
                results["store_20_flagged_file_risk_only_text"]["stdout_bytes"],
                results["store_20_flagged_file_all_text"]["stdout_bytes"],
            ),
            "byte_reduction_vs_standalone_why_pct": _reduction_pct(
                results["store_20_flagged_file_risk_only_text"]["stdout_bytes"],
                results["store_20_flagged_file_standalone_why_text"]["stdout_bytes"],
            ),
        },
        "flagged_file_200_attempts": {
            "risk_only_text_bytes": results["store_200_flagged_file_risk_only_text"]["stdout_bytes"],
            "risk_only_context_chars": results["store_200_flagged_file_risk_only_text"]["context_chars"],
            "capped_all_mode_text_bytes": results["store_200_flagged_file_all_text"]["stdout_bytes"],
            "capped_all_mode_context_chars": results["store_200_flagged_file_all_text"]["context_chars"],
            "standalone_why_text_bytes": results["store_200_flagged_file_standalone_why_text"]["stdout_bytes"],
            "standalone_why_context_chars": results["store_200_flagged_file_standalone_why_text"]["context_chars"],
            "byte_reduction_vs_capped_all_pct": _reduction_pct(
                results["store_200_flagged_file_risk_only_text"]["stdout_bytes"],
                results["store_200_flagged_file_all_text"]["stdout_bytes"],
            ),
            "byte_reduction_vs_standalone_why_pct": _reduction_pct(
                results["store_200_flagged_file_risk_only_text"]["stdout_bytes"],
                results["store_200_flagged_file_standalone_why_text"]["stdout_bytes"],
            ),
        },
        "median_latency_ms": {
            "absent_session_start_text_in_process": results["absent_session_start_text"]["in_process_ms"]["median_ms"],
            "absent_session_start_text_subprocess": results["absent_session_start_text"]["subprocess_ms"]["median_ms"],
            "absent_session_start_claude_in_process": results["absent_session_start_claude"]["in_process_ms"]["median_ms"],
            "absent_session_start_claude_subprocess": results["absent_session_start_claude"]["subprocess_ms"]["median_ms"],
            "absent_session_start_codex_in_process": results["absent_session_start_codex"]["in_process_ms"]["median_ms"],
            "absent_session_start_codex_subprocess": results["absent_session_start_codex"]["subprocess_ms"]["median_ms"],
            "absent_session_start_gemini_in_process": results["absent_session_start_gemini"]["in_process_ms"]["median_ms"],
            "absent_session_start_gemini_subprocess": results["absent_session_start_gemini"]["subprocess_ms"]["median_ms"],
            "store_20_clean_pre_edit_in_process": results["store_20_clean_file_risk_only_text"]["in_process_ms"]["median_ms"],
            "store_20_clean_pre_edit_subprocess": results["store_20_clean_file_risk_only_text"]["subprocess_ms"]["median_ms"],
            "store_20_clean_standalone_why_in_process": results["store_20_clean_file_standalone_why_text"]["in_process_ms"]["median_ms"],
            "store_20_clean_standalone_why_subprocess": results["store_20_clean_file_standalone_why_text"]["subprocess_ms"]["median_ms"],
            "store_20_flagged_pre_edit_in_process": results["store_20_flagged_file_risk_only_text"]["in_process_ms"]["median_ms"],
            "store_20_flagged_pre_edit_subprocess": results["store_20_flagged_file_risk_only_text"]["subprocess_ms"]["median_ms"],
            "store_20_flagged_standalone_why_in_process": results["store_20_flagged_file_standalone_why_text"]["in_process_ms"]["median_ms"],
            "store_20_flagged_standalone_why_subprocess": results["store_20_flagged_file_standalone_why_text"]["subprocess_ms"]["median_ms"],
            "store_200_clean_pre_edit_in_process": results["store_200_clean_file_risk_only_text"]["in_process_ms"]["median_ms"],
            "store_200_clean_pre_edit_subprocess": results["store_200_clean_file_risk_only_text"]["subprocess_ms"]["median_ms"],
            "store_200_clean_standalone_why_in_process": results["store_200_clean_file_standalone_why_text"]["in_process_ms"]["median_ms"],
            "store_200_clean_standalone_why_subprocess": results["store_200_clean_file_standalone_why_text"]["subprocess_ms"]["median_ms"],
            "store_200_flagged_pre_edit_in_process": results["store_200_flagged_file_risk_only_text"]["in_process_ms"]["median_ms"],
            "store_200_flagged_pre_edit_subprocess": results["store_200_flagged_file_risk_only_text"]["subprocess_ms"]["median_ms"],
            "store_200_flagged_standalone_why_in_process": results["store_200_flagged_file_standalone_why_text"]["in_process_ms"]["median_ms"],
            "store_200_flagged_standalone_why_subprocess": results["store_200_flagged_file_standalone_why_text"]["subprocess_ms"]["median_ms"],
            "store_200_session_start_in_process": results["store_200_session_start_text"]["in_process_ms"]["median_ms"],
            "store_200_session_start_subprocess": results["store_200_session_start_text"]["subprocess_ms"]["median_ms"],
        },
    }

    return {
        "schema": BENCHMARK_SCHEMA,
        "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "environment": {
            "wisemem_version": wisemem.__version__,
            "python_version": platform.python_version(),
            "python_implementation": platform.python_implementation(),
            "os": platform.system(),
            "os_release": platform.release(),
            "platform": platform.platform(),
            "machine": platform.machine(),
            "cpu_count": os.cpu_count(),
            "cli_invocation": "python3 -m wisemem_agent.cli ... --no-home-config (hooks) / python3 -m wisemem.cli ... why --output text (standalone why)",
            "no_home_config": True,
        },
        "methodology": {
            "in_process_iterations": in_proc_iters,
            "in_process_warmup": in_proc_warmup,
            "subprocess_iterations": subproc_iters,
            "subprocess_warmup": subproc_warmup,
            "p95_method": "nearest_rank",
            "active_model": ACTIVE_MODEL,
            "prior_models": [PRIOR_MODEL, SECOND_PRIOR_MODEL],
            "hook_all_mode_max_chars": MAX_CONTEXT_CHARS,
            "hook_risk_only_max_chars": MAX_COMPACT_CONTEXT_CHARS,
            "comparator_note": (
                "pre-edit --mode all prepends the untrusted-data framing header and caps output at "
                f"{MAX_CONTEXT_CHARS} characters; standalone `wisemem why --file ...` "
                "(`format_why_text(why(...))`) emits uncapped full `why` output with no hook header."
            ),
            "utf8_bytes_vs_chars_note": (
                "stdout_bytes measures exact UTF-8 bytes emitted on stdout; context_chars measures "
                "Python string length of the context payload (em-dashes such as '—' encode to 3 UTF-8 "
                "bytes per 1 character, so stdout_bytes can slightly exceed context_chars)."
            ),
            "token_estimate_note": (
                "approx_tokens_chars_div_4 and stdout_approx_tokens_chars_div_4 are simple "
                "len(chars) / 4 heuristics, NOT exact BPE/SentencePiece model tokenizer counts."
            ),
            "gemini_empty_envelope_note": (
                "Gemini CLI JSON hooks require a valid JSON object even when silent, so empty "
                "gemini-hook-json responses emit exactly 3 bytes ('{}\\n') with 0 context characters."
            ),
        },
        "fixtures": fixtures,
        "summary": summary,
        "results": results,
    }


def format_markdown_table(report: Mapping[str, Any]) -> str:
    """Generate the Part 4 Markdown table directly from a saved benchmark report."""

    r = report["results"]
    s = report["summary"]

    def _fmt_int(n: int) -> str:
        return f"{n:,}"

    def _fmt_ms(val: float) -> str:
        return f"{val:.3f} ms"

    rows = [
        (
            "Absent store (`session-start`)",
            "`text`",
            f"**{r['absent_session_start_text']['stdout_bytes']} B**",
            _fmt_int(r["absent_session_start_text"]["context_chars"]),
            "—",
            "—",
            _fmt_ms(r["absent_session_start_text"]["in_process_ms"]["median_ms"]),
            _fmt_ms(r["absent_session_start_text"]["subprocess_ms"]["median_ms"]),
        ),
        (
            "Absent store (`session-start`)",
            "`claude-hook-json`",
            f"**{r['absent_session_start_claude']['stdout_bytes']} B**",
            _fmt_int(r["absent_session_start_claude"]["context_chars"]),
            "—",
            "—",
            _fmt_ms(r["absent_session_start_claude"]["in_process_ms"]["median_ms"]),
            _fmt_ms(r["absent_session_start_claude"]["subprocess_ms"]["median_ms"]),
        ),
        (
            "Absent store (`session-start`)",
            "`codex-hook-json`",
            f"**{r['absent_session_start_codex']['stdout_bytes']} B**",
            _fmt_int(r["absent_session_start_codex"]["context_chars"]),
            "—",
            "—",
            _fmt_ms(r["absent_session_start_codex"]["in_process_ms"]["median_ms"]),
            _fmt_ms(r["absent_session_start_codex"]["subprocess_ms"]["median_ms"]),
        ),
        (
            "Absent store (`session-start`)",
            "`gemini-hook-json`",
            f"**{r['absent_session_start_gemini']['stdout_bytes']} B** (`{{}}\\n`)",
            _fmt_int(r["absent_session_start_gemini"]["context_chars"]),
            "—",
            "—",
            _fmt_ms(r["absent_session_start_gemini"]["in_process_ms"]["median_ms"]),
            _fmt_ms(r["absent_session_start_gemini"]["subprocess_ms"]["median_ms"]),
        ),
        (
            "Clean file, 20-attempt store (`pre-edit`)",
            f"`risk-only` (`text`; `{s['clean_file_20_attempts']['risk_only_gemini_bytes']} B` Gemini)",
            f"**{r['store_20_clean_file_risk_only_text']['stdout_bytes']} B**",
            _fmt_int(r["store_20_clean_file_risk_only_text"]["context_chars"]),
            f"**-{s['clean_file_20_attempts']['byte_reduction_vs_capped_all_pct']:.2f}%** (vs. {_fmt_int(s['clean_file_20_attempts']['capped_all_mode_text_bytes'])} B)",
            f"**-{s['clean_file_20_attempts']['byte_reduction_vs_standalone_why_pct']:.2f}%** (vs. {_fmt_int(s['clean_file_20_attempts']['standalone_why_text_bytes'])} B)",
            _fmt_ms(r["store_20_clean_file_risk_only_text"]["in_process_ms"]["median_ms"]),
            _fmt_ms(r["store_20_clean_file_risk_only_text"]["subprocess_ms"]["median_ms"]),
        ),
        (
            "Clean file, 200-attempt store (`pre-edit`)",
            f"`risk-only` (`text`; `{s['clean_file_200_attempts']['risk_only_gemini_bytes']} B` Gemini)",
            f"**{r['store_200_clean_file_risk_only_text']['stdout_bytes']} B**",
            _fmt_int(r["store_200_clean_file_risk_only_text"]["context_chars"]),
            f"**-{s['clean_file_200_attempts']['byte_reduction_vs_capped_all_pct']:.2f}%** (vs. {_fmt_int(s['clean_file_200_attempts']['capped_all_mode_text_bytes'])} B)",
            f"**-{s['clean_file_200_attempts']['byte_reduction_vs_standalone_why_pct']:.2f}%** (vs. {_fmt_int(s['clean_file_200_attempts']['standalone_why_text_bytes'])} B)",
            _fmt_ms(r["store_200_clean_file_risk_only_text"]["in_process_ms"]["median_ms"]),
            _fmt_ms(r["store_200_clean_file_risk_only_text"]["subprocess_ms"]["median_ms"]),
        ),
        (
            "Flagged file, 20-attempt store (`pre-edit`)",
            "`risk-only` (`text`)",
            f"**{_fmt_int(r['store_20_flagged_file_risk_only_text']['stdout_bytes'])} B**",
            _fmt_int(r["store_20_flagged_file_risk_only_text"]["context_chars"]),
            f"**-{s['flagged_file_20_attempts']['byte_reduction_vs_capped_all_pct']:.2f}%** (vs. {_fmt_int(s['flagged_file_20_attempts']['capped_all_mode_text_bytes'])} B)",
            f"**-{s['flagged_file_20_attempts']['byte_reduction_vs_standalone_why_pct']:.2f}%** (vs. {_fmt_int(s['flagged_file_20_attempts']['standalone_why_text_bytes'])} B)",
            _fmt_ms(r["store_20_flagged_file_risk_only_text"]["in_process_ms"]["median_ms"]),
            _fmt_ms(r["store_20_flagged_file_risk_only_text"]["subprocess_ms"]["median_ms"]),
        ),
        (
            "Flagged file, 200-attempt store (`pre-edit`)",
            "`risk-only` (`text`)",
            f"**{_fmt_int(r['store_200_flagged_file_risk_only_text']['stdout_bytes'])} B**",
            _fmt_int(r["store_200_flagged_file_risk_only_text"]["context_chars"]),
            f"**-{s['flagged_file_200_attempts']['byte_reduction_vs_capped_all_pct']:.2f}%** (vs. {_fmt_int(s['flagged_file_200_attempts']['capped_all_mode_text_bytes'])} B)",
            f"**-{s['flagged_file_200_attempts']['byte_reduction_vs_standalone_why_pct']:.2f}%** (vs. {_fmt_int(s['flagged_file_200_attempts']['standalone_why_text_bytes'])} B)",
            _fmt_ms(r["store_200_flagged_file_risk_only_text"]["in_process_ms"]["median_ms"]),
            _fmt_ms(r["store_200_flagged_file_risk_only_text"]["subprocess_ms"]["median_ms"]),
        ),
        (
            "Flagged file, 200-attempt store (`pre-edit --mode all`)",
            "`all` (`text`, 4,000-char hook cap)",
            f"{_fmt_int(r['store_200_flagged_file_all_text']['stdout_bytes'])} B",
            _fmt_int(r["store_200_flagged_file_all_text"]["context_chars"]),
            "baseline (capped hook)",
            "—",
            _fmt_ms(r["store_200_flagged_file_all_text"]["in_process_ms"]["median_ms"]),
            _fmt_ms(r["store_200_flagged_file_all_text"]["subprocess_ms"]["median_ms"]),
        ),
        (
            "Flagged file, 200-attempt store (standalone `wisemem why`)",
            "`text` (uncapped `format_why_text`)",
            f"{_fmt_int(r['store_200_flagged_file_standalone_why_text']['stdout_bytes'])} B",
            _fmt_int(r["store_200_flagged_file_standalone_why_text"]["context_chars"]),
            "—",
            "baseline (standalone `why`)",
            _fmt_ms(r["store_200_flagged_file_standalone_why_text"]["in_process_ms"]["median_ms"]),
            _fmt_ms(r["store_200_flagged_file_standalone_why_text"]["subprocess_ms"]["median_ms"]),
        ),
        (
            "200-attempt store (`session-start`)",
            "`text` (drift + traps + flagged index)",
            f"{_fmt_int(r['store_200_session_start_text']['stdout_bytes'])} B",
            _fmt_int(r["store_200_session_start_text"]["context_chars"]),
            "—",
            "—",
            _fmt_ms(r["store_200_session_start_text"]["in_process_ms"]["median_ms"]),
            _fmt_ms(r["store_200_session_start_text"]["subprocess_ms"]["median_ms"]),
        ),
    ]

    lines = [
        "| Scenario | Format / Mode | Exact Stdout Bytes | Context Chars | Reduction vs. Capped `pre-edit --mode all` | Reduction vs. Standalone `wisemem why` | In-Process Median (ms) | Subprocess Median (ms) |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark Wise Memory risk-only hook latency and byte overhead.")
    parser.add_argument("--out", type=Path, default=None, help="Optional JSON output file path")
    parser.add_argument("--in-process-iters", type=int, default=50, help="In-process timing iterations (default: 50)")
    parser.add_argument("--subprocess-iters", type=int, default=15, help="CLI subprocess timing iterations (default: 15)")
    parser.add_argument(
        "--markdown-table",
        action="store_true",
        help="Print the Part 4 Markdown table generated from the benchmark report",
    )
    args = parser.parse_args(argv)

    report = run_benchmark(
        in_proc_iters=args.in_process_iters,
        subproc_iters=args.subprocess_iters,
    )
    rendered = json.dumps(report, indent=2, sort_keys=False, ensure_ascii=False) + "\n"
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered, encoding="utf-8")
        print(f"Wrote hook benchmark report to {args.out}")
    elif not args.markdown_table:
        sys.stdout.write(rendered)

    if args.markdown_table:
        sys.stdout.write(format_markdown_table(report))

    s = report["summary"]
    lat = s["median_latency_ms"]
    print(
        f"Absent store bytes: text={s['absent_store_stdout_bytes']['text']}B, "
        f"claude={s['absent_store_stdout_bytes']['claude_hook_json']}B, "
        f"codex={s['absent_store_stdout_bytes']['codex_hook_json']}B, "
        f"gemini={s['absent_store_stdout_bytes']['gemini_hook_json']}B"
    )
    print(
        f"Clean file (200 attempts): risk-only={s['clean_file_200_attempts']['risk_only_text_bytes']}B "
        f"vs capped pre-edit --mode all={s['clean_file_200_attempts']['capped_all_mode_text_bytes']}B "
        f"(-{s['clean_file_200_attempts']['byte_reduction_vs_capped_all_pct']}%) / "
        f"standalone wisemem why={s['clean_file_200_attempts']['standalone_why_text_bytes']}B "
        f"(-{s['clean_file_200_attempts']['byte_reduction_vs_standalone_why_pct']}%)"
    )
    print(
        f"Flagged file (200 attempts): risk-only={s['flagged_file_200_attempts']['risk_only_text_bytes']}B "
        f"({s['flagged_file_200_attempts']['risk_only_context_chars']} chars) "
        f"vs capped pre-edit --mode all={s['flagged_file_200_attempts']['capped_all_mode_text_bytes']}B "
        f"(-{s['flagged_file_200_attempts']['byte_reduction_vs_capped_all_pct']}%) / "
        f"standalone wisemem why={s['flagged_file_200_attempts']['standalone_why_text_bytes']}B "
        f"(-{s['flagged_file_200_attempts']['byte_reduction_vs_standalone_why_pct']}%)"
    )
    print(
        f"Median latency (200 attempts, flagged pre-edit): "
        f"in-process={lat['store_200_flagged_pre_edit_in_process']}ms, "
        f"subprocess={lat['store_200_flagged_pre_edit_subprocess']}ms"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
