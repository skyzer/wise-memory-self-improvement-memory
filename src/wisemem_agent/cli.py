"""``wisemem-agent``: opt-in companion CLI for universal hooks, auto model-switch detection, instruction pruning, auto-capture, outer-loop evolve, sync & upgrade planning.

Explicit authority by subcommand:
- ``pre-edit`` / ``session-start`` / ``discover`` / ``upgrade-plan`` / ``prune`` / ``evolve context`` / ``capture-status``: strictly read-only.
- ``hook-config``: stdout-only by default; writes ONLY when ``--write <path>`` is passed.
- ``init``: dry-run by default; writes ONLY when ``--apply`` is passed.
- ``record``: records a measurement into ``--store`` with auto-detected harness & model labels.
- ``capture-start`` / ``capture-test`` / ``capture-revert``: transactional state inside ``--state-dir`` (outside ``--store``) plus normal attempts inside ``--store``.
- ``evolve step``: runs explicit-argv evaluator (no shell, no git checkout) and records one measured attempt in ``--store``.
- ``sync``: network client to ``--remote`` + transactional writes inside ``--store``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from wisemem import __version__
from wisemem.core import SimError

from .autocapture import (
    CAPTURE_FORMATS,
    capture_revert,
    capture_start,
    capture_status,
    capture_test,
    format_capture_status_text,
)
from .detect import discover_agents, format_discover_text
from .evolve import (
    EVOLVE_FORMATS,
    EVOLVE_POLICIES,
    evolve_context,
    evolve_step,
    format_evolve_context_markdown,
    format_evolve_context_text,
    format_evolve_step_text,
)
from .hooks import (
    build_agents_md_block,
    build_hook_config,
    build_skill_md,
    format_claude_hook_output,
    format_codex_hook_output,
    format_gemini_hook_output,
    format_init_text,
    init_agent_integrations,
    pre_edit,
    session_start,
    write_agents_md,
    write_hook_config,
    write_skill_file,
)
from .prune import audit_instructions, format_prune_markdown, format_prune_text
from .record import record_measurement
from .sync import sync_store
from .workbench import build_upgrade_plan, format_upgrade_plan_markdown, format_upgrade_plan_text


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="wisemem-agent",
        description="Opt-in Wise Memory companion for zero-noise hooks, automatic model-switch detection, sync and upgrade planning.",
    )
    root.add_argument("--version", action="version", version=f"wisemem-agent {__version__}")
    root.add_argument("--store", type=Path, default=Path("sim-log"), help="directory of attempt files (default: ./sim-log)")
    sub = root.add_subparsers(dest="command", required=True)

    pe = sub.add_parser("pre-edit", help="read-only zero-noise pre-edit context lookup for coding-agent hooks")
    pe.add_argument("--file", action="append", default=[], help="explicit repository path(s) to look up")
    pe.add_argument("--repo-root", type=Path, default=None, help="repository root used to contain paths (default: cwd)")
    pe.add_argument("--mode", choices=("risk-only", "all"), default="risk-only", help="risk-only (default, silent when clean) or all")
    pe.add_argument("--model", default=None, help="override active model instead of auto-detecting")
    pe.add_argument("--harness", default=None, help="override active harness instead of auto-detecting")
    pe.add_argument("--no-home-config", action="store_true", help="do not read local harness config files in $HOME")
    pe.add_argument("--output", choices=("text", "claude-hook-json", "gemini-hook-json", "json"), default="text")
    pe.add_argument("--fail-open", action="store_true", help="log errors to stderr and exit 0 so editor hooks never block")

    ss = sub.add_parser("session-start", help="read-only automatic model-switch & regression-trap check at session start")
    ss.add_argument("--model", default=None, help="override active model instead of auto-detecting")
    ss.add_argument("--harness", default=None, help="override active harness instead of auto-detecting")
    ss.add_argument("--no-home-config", action="store_true", help="do not read local harness config files in $HOME")
    ss.add_argument("--output", choices=("text", "claude-hook-json", "codex-hook-json", "gemini-hook-json", "json"), default="text")
    ss.add_argument("--fail-open", action="store_true", help="log errors to stderr and exit 0 so startup hooks never block")

    dc = sub.add_parser("discover", help="auto-discover installed coding agents, active model, and hook/AGENTS.md wiring")
    dc.add_argument("--repo-root", type=Path, default=None, help="repository root to inspect (default: cwd)")
    dc.add_argument("--output", choices=("text", "json"), default="text")

    ini = sub.add_parser("init", help="auto-discover installed agents and wire zero-noise hooks + AGENTS.md (dry-run by default)")
    ini.add_argument("--repo-root", type=Path, default=None, help="repository root for project-scoped files (default: cwd)")
    ini.add_argument("--scope", choices=("project", "global", "both"), default="project")
    ini.add_argument("--apply", action="store_true", help="write the planned config & AGENTS.md updates (otherwise dry-run)")
    ini.add_argument("--no-fail-open", action="store_true", help="omit --fail-open from generated hook commands")
    ini.add_argument("--output", choices=("text", "json"), default="text")

    hc = sub.add_parser("hook-config", help="print (or explicitly write) opt-in hook/MCP/AGENTS.md/SKILL.md config for a coding agent")
    hc.add_argument("--target", choices=("claude-code", "codex", "codex-hooks", "gemini", "agents-md", "skill-md", "all"), default="claude-code")
    hc.add_argument("--no-fail-open", action="store_true", help="omit --fail-open from generated hook commands")
    hc.add_argument("--with-autocapture", action="store_true", help="opt-in: include fail-open PostToolUse/AfterTool capture-revert hook")
    hc.add_argument("--state-dir", default=".wisemem-state", help="state directory path used with --with-autocapture (default: .wisemem-state)")
    hc.add_argument("--write", type=Path, default=None, help="explicitly merge snippet into this JSON settings, AGENTS.md, or SKILL.md file")

    rec = sub.add_parser("record", help="measure an attempt while auto-stamping active harness & model labels")
    rec.add_argument("attempt", help="attempt id from `wisemem predict`")
    rec.add_argument("--results", type=Path, required=True, help="results file with the change")
    rec.add_argument("--baseline", type=Path, required=True, help="baseline results file without the change")
    rec.add_argument("--format", dest="fmt", choices=("eval-json", "junit", "go-test", "node-test"), default="eval-json")
    dec = rec.add_mutually_exclusive_group(required=True)
    dec.add_argument("--kept", action="store_true", help="mark attempt as kept by the author")
    dec.add_argument("--dropped", action="store_true", help="mark attempt as dropped by the author")
    rec.add_argument("--note", default="", help="short single-line author note")
    rec.add_argument("--benchmark", default="", help="benchmark identifier (for junit/go-test/node-test)")
    rec.add_argument("--revision", default="", help="candidate revision")
    rec.add_argument("--baseline-revision", default="", help="baseline revision")
    rec.add_argument("--evaluator-id", default="", help="evaluator identifier (for go-test/node-test)")
    rec.add_argument("--measured-at", default="", help="explicit UTC timestamp YYYY-MM-DDTHH:MM:SSZ (for go-test/node-test)")
    rec.add_argument("--metric", action="append", default=[], metavar="KEY=NUM", help="optional candidate metric (go-test/node-test)")
    rec.add_argument("--baseline-metric", action="append", default=[], metavar="KEY=NUM", help="optional baseline metric (go-test/node-test)")
    rec.add_argument("--model", default=None, help="override active model instead of auto-detecting")
    rec.add_argument("--harness", default=None, help="override active harness instead of auto-detecting")
    rec.add_argument("--no-home-config", action="store_true", help="do not read local harness config files in $HOME")
    rec.add_argument("--output", choices=("text", "json"), default="text")

    sy = sub.add_parser("sync", help="additive bidirectional sync with a wisemem-server remote")
    sy.add_argument("--remote", required=True, help="base URL of wisemem-server (https://, or http:// on loopback)")
    sy.add_argument("--token-env", default="WISEMEM_TOKEN", help="environment variable holding bearer token (default: WISEMEM_TOKEN)")
    sy.add_argument("--direction", choices=("both", "push", "pull"), default="both")
    sy.add_argument("--dry-run", action="store_true", help="compute sync actions without writing locally or remotely")
    sy.add_argument("--allow-insecure-http", action="store_true", help="allow plain http:// to non-loopback remotes")
    sy.add_argument("--use-env-proxy", action="store_true", help="honour HTTP(S)_PROXY environment variables")
    sy.add_argument("--timeout", type=float, default=15.0, help="per-request network timeout in seconds (default: 15)")
    sy.add_argument("--output", choices=("text", "json"), default="text")

    up = sub.add_parser("upgrade-plan", help="build a re-verification checklist (auto-detects active model if --reference omitted)")
    up.add_argument("--reference", default=None, metavar="ATTEMPT", help="optional measured attempt id; auto-detects active model if omitted")
    up.add_argument("--model", default=None, help="override active model when --reference is omitted")
    up.add_argument("--harness", default=None, help="override active harness when --reference is omitted")
    up.add_argument("--no-home-config", action="store_true", help="do not read local harness config files in $HOME")
    up.add_argument("--evaluator", default=None, help="optional evaluator id filter for measured attempts")
    up.add_argument("--output", choices=("text", "markdown", "json"), default="text")

    pr = sub.add_parser("prune", help="read-only CLAUDE.md / AGENTS.md / rules bloat, dead-path & stale-workaround auditor")
    pr.add_argument("--repo-root", type=Path, default=None, help="repository root to inspect (default: cwd)")
    pr.add_argument("--file", action="append", default=[], help="explicit instruction file(s) inside repo-root to audit")
    pr.add_argument("--max-files", type=int, default=50, help="maximum instruction files to inspect (default: 50)")
    pr.add_argument("--max-file-bytes", type=int, default=256 * 1024, help="maximum bytes per file (default: 262144)")
    pr.add_argument("--max-total-bytes", type=int, default=2 * 1024 * 1024, help="maximum aggregate bytes (default: 2097152)")
    pr.add_argument("--max-ref-checks", type=int, default=500, help="maximum dead-path reference checks (default: 500)")
    pr.add_argument("--model", default=None, help="override active model for store cross-reference")
    pr.add_argument("--harness", default=None, help="override active harness for store cross-reference")
    pr.add_argument("--no-home-config", action="store_true", help="do not read local harness config files in $HOME")
    pr.add_argument("--output", choices=("text", "markdown", "json"), default="text")

    ev = sub.add_parser("evolve", help="safe outer-loop harness optimizer bridge (CRSI / Meta-Harness)")
    ev_sub = ev.add_subparsers(dest="evolve_command", required=True)

    ev_ctx = ev_sub.add_parser("context", help="read-only compact history brief for an outer-loop optimizer")
    ev_ctx.add_argument("--problem", default=None, help="optional problem slug filter")
    ev_ctx.add_argument("--file", action="append", default=[], help="optional repository file filter(s)")
    ev_ctx.add_argument("--case", action="append", default=[], help="optional case id filter(s)")
    ev_ctx.add_argument("--model", default=None, help="override active model instead of auto-detecting")
    ev_ctx.add_argument("--harness", default=None, help="override active harness instead of auto-detecting")
    ev_ctx.add_argument("--no-home-config", action="store_true", help="do not read local harness config files in $HOME")
    ev_ctx.add_argument("--output", choices=("text", "markdown", "json"), default="text")

    ev_step = ev_sub.add_parser("step", help="pre-register, run explicit-argv evaluator, score and record one attempt (no shell, no git checkout)")
    ev_step.add_argument("--problem", required=True, help="problem slug")
    ev_step.add_argument("--what", required=True, help="short description of the candidate change")
    ev_step.add_argument("--file", action="append", required=True, help="repository path(s) touched by the candidate")
    ev_step.add_argument("--predict", action="append", required=True, metavar="CASE", help="predicted case(s) to fix")
    ev_step.add_argument("--baseline", type=Path, required=True, help="baseline results file")
    ev_step.add_argument("--results", type=Path, default=None, help="fresh non-existing output path for candidate results (or use {results} placeholder in eval argv)")
    ev_step.add_argument("--format", dest="fmt", choices=EVOLVE_FORMATS, default="eval-json")
    ev_step.add_argument("--policy", choices=EVOLVE_POLICIES, default="zero-regression")
    ev_step.add_argument("--timeout", type=float, default=300.0, help="evaluator timeout in seconds (default: 300)")
    ev_step.add_argument(
        "--allow-exit-code",
        dest="allow_exit_codes",
        action="append",
        type=int,
        default=None,
        metavar="CODE",
        help="allowed evaluator exit code(s) in 0..125 (repeatable; default: 0 and 1)",
    )
    ev_step.add_argument("--cwd", type=Path, default=None, help="working directory for evaluator process")
    ev_step.add_argument("--benchmark", default="", help="benchmark identifier")
    ev_step.add_argument("--revision", default="", help="candidate revision")
    ev_step.add_argument("--baseline-revision", default="", help="baseline revision")
    ev_step.add_argument("--evaluator-id", default="", help="evaluator identifier")
    ev_step.add_argument("--note", default="", help="optional author note")
    ev_step.add_argument("--model", default=None, help="override active model")
    ev_step.add_argument("--harness", default=None, help="override active harness")
    ev_step.add_argument("--no-home-config", action="store_true", help="do not read local harness config files in $HOME")
    ev_step.add_argument("--output", choices=("text", "json"), default="text")
    ev_step.add_argument("eval_argv", nargs=argparse.REMAINDER, help="explicit evaluator argv after '--' (e.g. -- pytest --junitxml={results})")

    cs = sub.add_parser("capture-start", help="honestly pre-register a prediction into --store and --state-dir before running tests")
    cs.add_argument("--state-dir", type=Path, default=Path(".wisemem-state"), help="capture state directory OUTSIDE --store (default: .wisemem-state)")
    cs.add_argument("--repo-root", type=Path, default=None, help="repository root (default: cwd)")
    cs.add_argument("--problem", required=True, help="problem slug")
    cs.add_argument("--what", required=True, help="short description of the planned change")
    cs.add_argument("--file", action="append", required=True, help="repository path(s) being edited")
    cs.add_argument("--predict", action="append", required=True, metavar="CASE", help="predicted case(s) to fix")
    cs.add_argument("--output", choices=("text", "json"), default="text")

    ct = sub.add_parser("capture-test", help="ingest one test run into --state-dir, detect regressions via core score(), and stage pending journals")
    ct.add_argument("--state-dir", type=Path, default=Path(".wisemem-state"), help="capture state directory OUTSIDE --store (default: .wisemem-state)")
    ct.add_argument("--results", type=Path, required=True, help="test results file")
    ct.add_argument("--format", dest="fmt", choices=CAPTURE_FORMATS, default="eval-json")
    ct.add_argument("--repo-root", type=Path, default=None, help="repository root (default: cwd)")
    ct.add_argument(
        "--ignore-dirty",
        action="append",
        default=[],
        metavar="PATH",
        help="repeatable file path (e.g. generated report output) to exclude from git dirty-file snapshotting",
    )
    ct.add_argument("--benchmark", default="", help="benchmark identifier")
    ct.add_argument("--evaluator-id", default="", help="evaluator identifier")
    ct.add_argument("--revision", default="", help="candidate revision")
    ct.add_argument("--auto-keep", action="store_true", help="auto-record a kept attempt ONLY when a pre-registered prediction fixed >=1 case with 0 regressions")
    ct.add_argument("--reset-baseline", action="store_true", help="explicitly replace the baseline snapshot in --state-dir")
    ct.add_argument("--problem", default=None, help="optional fallback problem slug for retrospective regression journals")
    ct.add_argument("--model", default=None, help="override active model")
    ct.add_argument("--harness", default=None, help="override active harness")
    ct.add_argument("--no-home-config", action="store_true", help="do not read local harness config files in $HOME")
    ct.add_argument("--fail-open", action="store_true", help="log errors to stderr and exit 0 for hook/runner usage")
    ct.add_argument("--output", choices=("text", "json"), default="text")

    cr = sub.add_parser("capture-revert", help="finalize a staged pending regression as a dropped attempt into --store (idempotent & crash-recoverable)")
    cr.add_argument("--state-dir", type=Path, default=Path(".wisemem-state"), help="capture state directory OUTSIDE --store (default: .wisemem-state)")
    cr.add_argument("--repo-root", type=Path, default=None, help="repository root (default: cwd)")
    cr.add_argument("--run-id", default=None, help="explicit pending run id (defaults to latest pending regression)")
    cr.add_argument("--if-reverted", action="store_true", help="hook mode: only record if HEAD is unchanged and staged files match HEAD blobs exactly")
    cr.add_argument("--note", default="", help="optional concise note explaining why the attempt was dropped")
    cr.add_argument("--problem", default=None, help="optional problem slug override for retrospective capture")
    cr.add_argument("--no-retrospective", action="store_true", help="refuse to finalize runs that lacked a pre-registered capture-start prediction")
    cr.add_argument("--model", default=None, help="override active model")
    cr.add_argument("--harness", default=None, help="override active harness")
    cr.add_argument("--no-home-config", action="store_true", help="do not read local harness config files in $HOME")
    cr.add_argument("--fail-open", action="store_true", help="log errors to stderr and exit 0 for hook usage")
    cr.add_argument("--output", choices=("text", "json", "gemini-hook-json"), default="text")

    cst = sub.add_parser("capture-status", help="read-only inspection of --state-dir baseline, pending prediction, and run journals")
    cst.add_argument("--state-dir", type=Path, default=Path(".wisemem-state"), help="capture state directory OUTSIDE --store (default: .wisemem-state)")
    cst.add_argument("--output", choices=("text", "json"), default="text")
    return root


def _format_sync_text(result: dict) -> str:
    lines = [
        f"# Wise Memory Sync ({result['direction']}{' dry-run' if result['dry_run'] else ''})",
        f"remote: {result['remote']}",
        f"pushed: {len(result['pushed'])}, pulled: {len(result['pulled'])}, "
        f"upgraded remote: {len(result['upgraded_remote'])}, upgraded local: {len(result['upgraded_local'])}, "
        f"unchanged: {len(result['unchanged'])}, conflicts: {len(result['conflicts'])}",
        result["note"],
    ]
    for conflict in result["conflicts"]:
        lines.append(f"CONFLICT {conflict['id']} ({conflict['side']}): {conflict['reason']}")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "pre-edit":
            stdin_text = None if args.file else (None if sys.stdin.isatty() else sys.stdin.read(256 * 1024 + 1))
            try:
                res = pre_edit(
                    args.store,
                    files=args.file,
                    stdin_text=stdin_text,
                    repo_root=args.repo_root,
                    mode=args.mode,
                    model_override=args.model,
                    harness_override=args.harness,
                    allow_home_config=not args.no_home_config,
                )
            except Exception as exc:
                if not args.fail_open and not isinstance(exc, (SimError, OSError)):
                    raise
                print(f"wisemem-agent: {exc}", file=sys.stderr)
                if args.fail_open:
                    if args.output == "gemini-hook-json":
                        sys.stdout.write("{}\n")
                    return 0
                return 2
            if args.output == "json":
                sys.stdout.write(json.dumps(res, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
            elif args.output == "claude-hook-json":
                out = format_claude_hook_output(res, event="PreToolUse")
                if out:
                    sys.stdout.write(out)
            elif args.output == "gemini-hook-json":
                sys.stdout.write(format_gemini_hook_output(res, event="BeforeTool"))
            else:
                if res["context"]:
                    sys.stdout.write(res["context"])
            return 0

        if args.command == "session-start":
            stdin_text = None if sys.stdin.isatty() else sys.stdin.read(256 * 1024 + 1)
            try:
                res = session_start(
                    args.store,
                    stdin_text=stdin_text,
                    model_override=args.model,
                    harness_override=args.harness,
                    allow_home_config=not args.no_home_config,
                )
            except Exception as exc:
                if not args.fail_open and not isinstance(exc, (SimError, OSError)):
                    raise
                print(f"wisemem-agent: {exc}", file=sys.stderr)
                if args.fail_open:
                    if args.output == "gemini-hook-json":
                        sys.stdout.write("{}\n")
                    return 0
                return 2
            if args.output == "json":
                sys.stdout.write(json.dumps(res, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
            elif args.output == "claude-hook-json":
                out = format_claude_hook_output(res, event="SessionStart")
                if out:
                    sys.stdout.write(out)
            elif args.output == "codex-hook-json":
                out = format_codex_hook_output(res, event="SessionStart")
                if out:
                    sys.stdout.write(out)
            elif args.output == "gemini-hook-json":
                sys.stdout.write(format_gemini_hook_output(res, event="BeforeAgent"))
            else:
                if res["context"]:
                    sys.stdout.write(res["context"])
            return 0

        if args.command == "discover":
            report = discover_agents(repo_root=args.repo_root)
            if args.output == "json":
                sys.stdout.write(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
            else:
                sys.stdout.write(format_discover_text(report))
            return 0

        if args.command == "init":
            report = init_agent_integrations(
                repo_root=args.repo_root,
                store=str(args.store),
                scope=args.scope,
                apply=args.apply,
                fail_open=not args.no_fail_open,
            )
            if args.output == "json":
                sys.stdout.write(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
            else:
                sys.stdout.write(format_init_text(report))
            return 0

        if args.command == "hook-config":
            if args.target == "agents-md":
                block = build_agents_md_block(store=str(args.store))
                if args.write is not None:
                    written = write_agents_md(args.write, block)
                    sys.stdout.write(json.dumps(written, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
                else:
                    sys.stdout.write(block)
                return 0
            if args.target == "skill-md":
                skill_doc = build_skill_md(store=str(args.store))
                if args.write is not None:
                    written = write_skill_file(args.write, skill_doc)
                    sys.stdout.write(json.dumps(written, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
                else:
                    sys.stdout.write(skill_doc)
                return 0
            snippet = build_hook_config(
                target=args.target,
                store=str(args.store),
                fail_open=not args.no_fail_open,
                with_autocapture=args.with_autocapture,
                state_dir=args.state_dir,
            )
            if args.write is not None:
                written = write_hook_config(args.write, snippet)
                sys.stdout.write(json.dumps(written, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
            else:
                sys.stdout.write(json.dumps(snippet, indent=2, ensure_ascii=False) + "\n")
            return 0

        if args.command == "record":
            res = record_measurement(
                args.store,
                args.attempt,
                results=args.results,
                baseline=args.baseline,
                fmt=args.fmt,
                kept=bool(args.kept),
                note=args.note,
                benchmark=args.benchmark,
                revision=args.revision,
                baseline_revision=args.baseline_revision,
                evaluator_id=args.evaluator_id,
                measured_at=args.measured_at,
                metrics=args.metric,
                baseline_metrics=args.baseline_metric,
                model_override=args.model,
                harness_override=args.harness,
                allow_home_config=not args.no_home_config,
            )
            if args.output == "json":
                sys.stdout.write(json.dumps(res, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
            else:
                att = res["attempt"]
                rt = res["runtime"]
                m = att["measured"]
                tag = f"{rt['harness'] or 'unknown'}/{rt['model'] or 'unknown'}"
                sys.stdout.write(
                    f"recorded {att['id']} ({'KEPT' if att['decided']['kept'] else 'DROPPED'}; runtime {tag}): "
                    f"{len(m['fixed'])} fixed, {len(m['missed'])} missed, {len(m['regressed'])} regressed\n"
                )
            return 0

        if args.command == "sync":
            result = sync_store(
                args.store,
                remote=args.remote,
                token_env=args.token_env,
                direction=args.direction,
                dry_run=args.dry_run,
                allow_insecure_http=args.allow_insecure_http,
                use_env_proxy=args.use_env_proxy,
                timeout=args.timeout,
            )
            if args.output == "json":
                sys.stdout.write(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
            else:
                sys.stdout.write(_format_sync_text(result))
            return 0 if result["ok"] else 1

        if args.command == "upgrade-plan":
            plan = build_upgrade_plan(
                args.store,
                reference_id=args.reference,
                evaluator=args.evaluator,
                model_override=args.model,
                harness_override=args.harness,
                allow_home_config=not args.no_home_config,
            )
            if args.output == "json":
                sys.stdout.write(json.dumps(plan, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
            elif args.output == "markdown":
                sys.stdout.write(format_upgrade_plan_markdown(plan))
            else:
                sys.stdout.write(format_upgrade_plan_text(plan))
            return 0

        if args.command == "prune":
            report = audit_instructions(
                repo_root=args.repo_root or Path.cwd(),
                store=args.store,
                files=args.file,
                max_files=args.max_files,
                max_file_bytes=args.max_file_bytes,
                max_total_bytes=args.max_total_bytes,
                max_ref_checks=args.max_ref_checks,
                model_override=args.model,
                harness_override=args.harness,
                allow_home_config=not args.no_home_config,
            )
            if args.output == "json":
                sys.stdout.write(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
            elif args.output == "markdown":
                sys.stdout.write(format_prune_markdown(report))
            else:
                sys.stdout.write(format_prune_text(report))
            return 0

        if args.command == "evolve":
            if args.evolve_command == "context":
                report = evolve_context(
                    args.store,
                    problem=args.problem,
                    files=args.file,
                    cases=args.case,
                    model_override=args.model,
                    harness_override=args.harness,
                    allow_home_config=not args.no_home_config,
                )
                if args.output == "json":
                    sys.stdout.write(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
                elif args.output == "markdown":
                    sys.stdout.write(format_evolve_context_markdown(report))
                else:
                    sys.stdout.write(format_evolve_context_text(report))
                return 0
            if args.evolve_command == "step":
                eval_argv = list(args.eval_argv)
                if eval_argv and eval_argv[0] == "--":
                    eval_argv = eval_argv[1:]
                res = evolve_step(
                    args.store,
                    problem=args.problem,
                    what=args.what,
                    files=args.file,
                    predicted=args.predict,
                    baseline=args.baseline,
                    eval_argv=eval_argv,
                    results_path=args.results,
                    fmt=args.fmt,
                    policy=args.policy,
                    timeout=args.timeout,
                    allowed_exit_codes=tuple(args.allow_exit_codes) if args.allow_exit_codes is not None else (0, 1),
                    cwd=args.cwd,
                    benchmark=args.benchmark,
                    revision=args.revision,
                    baseline_revision=args.baseline_revision,
                    evaluator_id=args.evaluator_id,
                    note=args.note,
                    model_override=args.model,
                    harness_override=args.harness,
                    allow_home_config=not args.no_home_config,
                )
                if args.output == "json":
                    sys.stdout.write(json.dumps(res, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
                else:
                    sys.stdout.write(format_evolve_step_text(res))
                return 0 if res["status"] in ("kept", "dropped") else 1
            raise SimError(f"unknown evolve subcommand: {args.evolve_command}")  # pragma: no cover

        if args.command == "capture-start":
            res = capture_start(
                args.store,
                state_dir=args.state_dir,
                problem=args.problem,
                what=args.what,
                files=args.file,
                predicted=args.predict,
                repo_root=args.repo_root if args.repo_root is not None else Path.cwd(),
            )
            if args.output == "json":
                sys.stdout.write(json.dumps(res, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
            else:
                sys.stdout.write(
                    f"capture-start: registered {res['attempt_id']} [{res['pending_prediction']['problem']}]\n"
                )
            return 0

        if args.command == "capture-test":
            try:
                res = capture_test(
                    args.store,
                    state_dir=args.state_dir,
                    results=args.results,
                    fmt=args.fmt,
                    repo_root=args.repo_root if args.repo_root is not None else Path.cwd(),
                    ignore_dirty=args.ignore_dirty,
                    benchmark=args.benchmark,
                    evaluator_id=args.evaluator_id,
                    revision=args.revision,
                    auto_keep=args.auto_keep,
                    reset_baseline=args.reset_baseline,
                    problem=args.problem,
                    model_override=args.model,
                    harness_override=args.harness,
                    allow_home_config=not args.no_home_config,
                )
            except Exception as exc:
                if not args.fail_open and not isinstance(exc, (SimError, OSError)):
                    raise
                print(f"wisemem-agent: {exc}", file=sys.stderr)
                return 0 if args.fail_open else 2
            if args.output == "json":
                sys.stdout.write(json.dumps(res, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
            else:
                status = res["status"]
                extra = f" ({res['run_id']})" if res.get("run_id") else (f" ({res['attempt_id']})" if res.get("attempt_id") else "")
                sys.stdout.write(f"capture-test: {status}{extra}\n")
            return 0

        if args.command == "capture-revert":
            try:
                res = capture_revert(
                    args.store,
                    state_dir=args.state_dir,
                    repo_root=args.repo_root if args.repo_root is not None else Path.cwd(),
                    run_id=args.run_id,
                    if_reverted=args.if_reverted,
                    note=args.note,
                    problem=args.problem,
                    allow_retrospective=not args.no_retrospective,
                    model_override=args.model,
                    harness_override=args.harness,
                    allow_home_config=not args.no_home_config,
                )
            except Exception as exc:
                if not args.fail_open and not isinstance(exc, (SimError, OSError)):
                    raise
                print(f"wisemem-agent: {exc}", file=sys.stderr)
                if args.fail_open:
                    if args.output == "gemini-hook-json":
                        sys.stdout.write("{}\n")
                    return 0
                return 2
            if args.output == "json":
                sys.stdout.write(json.dumps(res, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
            elif args.output == "gemini-hook-json":
                if res["status"] == "conflict":
                    print(f"wisemem-agent: {res.get('reason', 'capture-revert conflict')}", file=sys.stderr)
                sys.stdout.write("{}\n")
            else:
                if res["status"] != "noop":
                    aid = f" ({res['attempt_id']})" if res.get("attempt_id") else ""
                    sys.stdout.write(f"capture-revert: {res['status']}{aid}\n")
            return 1 if (res["status"] == "conflict" and not args.fail_open) else 0

        if args.command == "capture-status":
            report = capture_status(args.state_dir)
            if args.output == "json":
                sys.stdout.write(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
            else:
                sys.stdout.write(format_capture_status_text(report))
            return 0

        raise SimError(f"unknown command: {args.command}")  # pragma: no cover
    except (SimError, OSError) as exc:
        print(f"wisemem-agent: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
