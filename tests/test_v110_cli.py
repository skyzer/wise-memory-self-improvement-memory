"""Tests for v1.1 zero-dependency companion modules: prune, evolve, and autocapture."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import wisemem as sim  # noqa: E402
from wisemem.core import ConflictError, SimError, load_attempts, validate_attempt  # noqa: E402
from wisemem_agent.autocapture import (  # noqa: E402
    CAPTURE_STATE_SCHEMA,
    MAX_JOURNAL_BYTES,
    _atomic_write_json,
    _ingest_single_run,
    _resolve_git_executable,
    _validate_state_dir_separation,
    capture_revert,
    capture_start,
    capture_status,
    capture_test,
    format_capture_status_text,
)
from wisemem_agent.evolve import (  # noqa: E402
    EVOLVE_CONTEXT_SCHEMA,
    EVOLVE_STEP_SCHEMA,
    evolve_context,
    evolve_step,
    format_evolve_context_markdown,
    format_evolve_context_text,
    format_evolve_step_text,
)
from wisemem_agent.hooks import (  # noqa: E402
    build_hook_config,
    pre_edit,
    session_start,
)
from wisemem_agent.prune import (  # noqa: E402
    PRUNE_SCHEMA,
    _normalize_candidate_ref,
    _path_exists_confined,
    audit_instructions,
    format_prune_markdown,
    format_prune_text,
)
from wisemem_agent.record import record_measurement  # noqa: E402


def _eval_doc(
    cases: dict[str, str],
    *,
    evaluator: str = "pytest-eval",
    benchmark: str = "unit",
    measured_at: str = "",
    comparison: dict | None = None,
    labels: dict[str, str] | None = None,
) -> dict:
    doc: dict = {
        "schema": "sim.eval_result.v2",
        "evaluator_id": evaluator,
        "benchmark_id": benchmark,
        "cases": cases,
    }
    if measured_at:
        doc["measured_at"] = measured_at
    if comparison is not None:
        doc["comparison"] = comparison
    if labels:
        doc["labels"] = labels
    return doc


def _write_json(path: Path, obj: dict, *, mtime: int | None = None) -> Path:
    path.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _junit_xml(cases: list[tuple[str, str, str]]) -> str:
    rows = []
    for cls, name, status in cases:
        if status == "pass":
            rows.append(f'  <testcase classname="{cls}" name="{name}"/>')
        elif status == "fail":
            rows.append(f'  <testcase classname="{cls}" name="{name}"><failure message="boom"/></testcase>')
        else:
            rows.append(f'  <testcase classname="{cls}" name="{name}"><skipped/></testcase>')
    return '<testsuite name="suite">\n' + "\n".join(rows) + "\n</testsuite>\n"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "Tester",
            "GIT_AUTHOR_EMAIL": "tester@example.com",
            "GIT_COMMITTER_NAME": "Tester",
            "GIT_COMMITTER_EMAIL": "tester@example.com",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        },
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "src" / "helper.py").write_text("def mul(a, b):\n    return a * b\n", encoding="utf-8")
    _git(repo, "add", "src/app.py", "src/helper.py")
    _git(repo, "commit", "-m", "initial commit")
    return _git(repo, "rev-parse", "HEAD")


class TestPruneAudit(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)

    def test_rules_dead_paths_staleness_workarounds_duplicates_and_readonly(self) -> None:
        repo = self.tmp / "repo"
        (repo / "src").mkdir(parents=True)
        (repo / "docs").mkdir(parents=True)
        (repo / ".claude" / "rules").mkdir(parents=True)
        (repo / ".cursor" / "rules").mkdir(parents=True)
        (repo / ".github").mkdir(parents=True)
        # Excluded directories containing decoy instruction files that MUST NOT be scanned
        for excl in (".git", "node_modules", ".venv", "venv", "sim-log", ".wisemem-state"):
            (repo / excl).mkdir(parents=True)
            (repo / excl / "CLAUDE.md").write_text("# Decoy inside excluded dir\n", encoding="utf-8")

        (repo / "src" / "real.py").write_text("x = 1\n", encoding="utf-8")
        (repo / "docs" / "real.md").write_text("# Real doc\n", encoding="utf-8")
        # Create an outside file to ensure ../outside.py is NEVER probed as existing
        (self.tmp / "outside.py").write_text("secret = True\n", encoding="utf-8")

        dup_bullet = "- Always run the full regression test suite before merging schema changes."
        claude_lines = [
            "# Project Instructions",
            dup_bullet,
            "- Short bullet",
            "- Existing code in `src/real.py:1` and [real doc](docs/real.md).",
            "- Dead refs: `src/deleted_module.py`, `docs/removed.md`, and `scripts/gone.sh`.",
            "- Never probe `../outside.py`, `/etc/passwd`, `~/secret.md`, `src/*.py`, or https://example.com/src/missing.py.",
            "- As of 2024-03 we are currently migrating auth tokens; temporarily disable caching.",
            "- TODO: remove this hack shipped on 2025-01-15 once v2 lands.",
            "- Workaround for claude 3.5 and gpt-4o: model struggles with JSON and often hallucinates keys.",
            "- Also remind sonnet 3.7, o1-mini, o3-mini, gemini 1.5, and gemini 2.0 because it forgets to close files.",
            "```bash",
            "# Inside fenced code block: ignore src/fenced_example.py and gpt-4o",
            "```",
        ]
        # Pad over 60 lines (65 total lines)
        while len(claude_lines) < 65:
            claude_lines.append(f"Rule detail line {len(claude_lines) + 1} keeping instructions long.")

        agents_text = "\n".join([
            "# Agents Guide",
            dup_bullet,
            "- Short bullet",
            "- See `tests/missing_suite.py`.",
        ]) + "\n"

        claude_path = repo / "CLAUDE.md"
        agents_path = repo / "AGENTS.md"
        rule_md = repo / ".claude" / "rules" / "testing.md"
        cursor_mdc = repo / ".cursor" / "rules" / "style.mdc"
        copilot_md = repo / ".github" / "copilot-instructions.md"

        claude_path.write_text("\n".join(claude_lines) + "\n", encoding="utf-8")
        agents_path.write_text(agents_text, encoding="utf-8")
        rule_md.write_text("# Testing rules\n" + dup_bullet + "\n", encoding="utf-8")
        cursor_mdc.write_text("# Cursor style rule\nKeep diffs small.\n", encoding="utf-8")
        copilot_md.write_text("# Copilot instructions\nFollow `src/real.py`.\n", encoding="utf-8")

        # Snapshot hashes of every file before audit to prove strict read-only behavior.
        before_hashes = {
            p: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in (claude_path, agents_path, rule_md, cursor_mdc, copilot_md)
        }

        report = audit_instructions(repo, allow_home_config=False)
        self.assertEqual(report["schema"], PRUNE_SCHEMA)
        self.assertTrue(report["read_only"])
        self.assertIn("heuristic", report["heuristic_note"].lower())

        audited_paths = [f["path"] for f in report["files"]]
        self.assertEqual(
            sorted(audited_paths),
            [
                ".claude/rules/testing.md",
                ".cursor/rules/style.mdc",
                ".github/copilot-instructions.md",
                "AGENTS.md",
                "CLAUDE.md",
            ],
        )

        by_path = {f["path"]: f for f in report["files"]}
        cm = by_path["CLAUDE.md"]
        self.assertEqual(cm["lines"], 65)
        self.assertTrue(cm["over_60_line_rule"])
        self.assertEqual(cm["estimated_tokens_approx"], round(cm["chars"] / 4))
        self.assertFalse(by_path["AGENTS.md"]["over_60_line_rule"])

        dead_paths = [d["path"] for d in cm["dead_references"]]
        self.assertEqual(sorted(dead_paths), ["docs/removed.md", "scripts/gone.sh", "src/deleted_module.py"])
        # Fenced code block paths, external URLs, globs, and parent escapes must NOT appear as dead refs
        self.assertNotIn("src/fenced_example.py", dead_paths)
        self.assertNotIn("../outside.py", dead_paths)
        self.assertNotIn("/etc/passwd", dead_paths)

        self.assertGreaterEqual(len(cm["dated_snapshots"]), 2)
        self.assertGreaterEqual(len(cm["model_workarounds"]), 2)

        # Cross-file duplicate bullet detected across 3 files; short bullet ignored
        self.assertEqual(len(report["duplicates"]), 1)
        self.assertEqual(report["duplicates"][0]["file_count"], 3)

        # Cleanup plan & formatters
        cats = {item["category"] for item in report["cleanup_plan"]}
        self.assertTrue({"bloat", "dead_references", "model_workarounds", "dated_snapshots", "duplicates"} <= cats)
        txt = format_prune_text(report)
        md = format_prune_markdown(report)
        self.assertIn("OVER 60 LINES", txt)
        self.assertIn("dead reference", txt)
        self.assertIn("Cross-File Duplicates", md)
        self.assertIn("Cleanup Plan", md)

        # Strict read-only verification
        for p, old_hash in before_hashes.items():
            self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), old_hash)

    def test_symlink_traversal_confinement_and_caps(self) -> None:
        repo = self.tmp / "repo"
        repo.mkdir()
        outside = self.tmp / "secret.md"
        outside.write_text("# TOP SECRET\n", encoding="utf-8")
        outside_dir = self.tmp / "outside_dir"
        outside_dir.mkdir()
        (outside_dir / "CLAUDE.md").write_text("# Escaped\n", encoding="utf-8")

        (repo / "AGENTS.md").write_text("# Safe\n", encoding="utf-8")
        os.symlink(outside, repo / "CLAUDE.md")
        os.symlink(outside_dir, repo / "linkdir")

        # 1. Symlinked repo_root or ancestor rejected with SimError
        link_repo = self.tmp / "repo_link"
        os.symlink(repo, link_repo)
        with self.assertRaises(SimError):
            audit_instructions(link_repo)

        # 2. Explicit files= rejects traversal, absolute, home, symlinked file, and symlinked ancestor
        for bad in ("../secret.md", "/etc/passwd", "~/CLAUDE.md", "CLAUDE.md", "linkdir/CLAUDE.md"):
            with self.assertRaises(SimError, msg=f"expected SimError for files={[bad]!r}"):
                audit_instructions(repo, files=[bad])

        # 3. Auto-discovery refuses symlinked CLAUDE.md without reading outside secret
        rep = audit_instructions(repo, allow_home_config=False)
        self.assertEqual([f["path"] for f in rep["files"]], ["AGENTS.md"])
        self.assertTrue(any(s["path"] == "CLAUDE.md" and s["reason"] == "symlink_refused" for s in rep["skipped"]))

        # 4. Caps enforcement: max_files, max_file_bytes, max_total_bytes, max_ref_checks
        cap_repo = self.tmp / "cap-repo"
        (cap_repo / ".claude" / "rules").mkdir(parents=True)
        for i in range(4):
            (cap_repo / ".claude" / "rules" / f"r{i}.md").write_text(
                f"# Rule {i}\n" + ("x" * 200) + "\n`src/missing_a.py` `src/missing_b.py` `src/missing_c.py`\n",
                encoding="utf-8",
            )
        r_mf = audit_instructions(cap_repo, max_files=2, allow_home_config=False)
        self.assertTrue(r_mf["caps_hit"]["max_files"])
        self.assertEqual(r_mf["totals"]["files_audited"], 2)

        r_fb = audit_instructions(cap_repo, max_file_bytes=50, allow_home_config=False)
        self.assertTrue(r_fb["caps_hit"]["max_file_bytes"])
        self.assertEqual(r_fb["totals"]["files_audited"], 0)

        r_tb = audit_instructions(cap_repo, max_total_bytes=350, allow_home_config=False)
        self.assertTrue(r_tb["caps_hit"]["max_total_bytes"])
        self.assertEqual(r_tb["totals"]["files_audited"], 1)

        r_rc = audit_instructions(cap_repo, max_ref_checks=1, allow_home_config=False)
        self.assertTrue(r_rc["caps_hit"]["max_ref_checks"])
        self.assertEqual(r_rc["totals"]["ref_checks_used"], 1)

    def test_store_cross_reference_drift_kept_without_fix_traps_and_no_home_read(self) -> None:
        repo = self.tmp / "repo"
        (repo / "src").mkdir(parents=True)
        (repo / "src" / "auth.py").write_text("ok = True\n", encoding="utf-8")
        (repo / "src" / "cache.py").write_text("ok = True\n", encoding="utf-8")
        (repo / "CLAUDE.md").write_text(
            "# Rules\n- Always verify `src/auth.py` and `src/cache.py`.\n",
            encoding="utf-8",
        )

        # Absent store must stay absent (read-only!)
        absent_store = repo / "sim-log"
        rep_absent = audit_instructions(repo, store=absent_store, model_override="gpt-5.4", allow_home_config=False)
        self.assertFalse(absent_store.exists())
        self.assertFalse(rep_absent["store_cross_reference"]["store_exists"])

        # Build store with:
        # 1) kept fix on src/auth.py under claude-3-5
        # 2) bogus kept_without_fix attempt on src/auth.py under gpt-5.4 (MUST NOT clear drift!)
        # 3) unresolved dropped regression trap on src/cache.py
        store = repo / "sim-log"
        base = _write_json(self.tmp / "b.json", _eval_doc({"t1": "fail", "t2": "pass"}), mtime=1796900000)
        fixed = _write_json(self.tmp / "f.json", _eval_doc({"t1": "pass", "t2": "pass"}), mtime=1796900100)
        already = _write_json(self.tmp / "a.json", _eval_doc({"t1": "pass", "t2": "pass"}), mtime=1796900300)
        reg = _write_json(self.tmp / "r.json", _eval_doc({"t1": "pass", "t2": "fail"}), mtime=1796900400)

        with mock.patch("wisemem.core.utc", return_value="2026-12-10T10:00:00Z"):
            a1 = sim.predict(store, problem="auth-fix", what="Fix auth under claude 3.5", files=["src/auth.py"], predicted=["t1"])
            record_measurement(
                store, a1["id"], results=fixed, baseline=base, fmt="eval-json", kept=True,
                model_override="claude-3-5", harness_override="claude-code", allow_home_config=False,
            )
        # Attempt under gpt-5.4 that compares already-passing vs already-passing -> kept_without_fix=True!
        with mock.patch("wisemem.core.utc", return_value="2026-12-10T10:05:00Z"):
            a_nofix = sim.predict(store, problem="auth-fix", what="No-op under gpt-5.4", files=["src/auth.py"], predicted=["t1"])
            record_measurement(
                store, a_nofix["id"], results=already, baseline=fixed, fmt="eval-json", kept=True,
                model_override="gpt-5.4", harness_override="codex", allow_home_config=False,
            )
        # Dropped regression trap on src/cache.py
        with mock.patch("wisemem.core.utc", return_value="2026-12-10T10:06:00Z"):
            a_trap = sim.predict(store, problem="cache-fix", what="Bad cache key", files=["src/cache.py"], predicted=["t1"])
            record_measurement(
                store, a_trap["id"], results=reg, baseline=base, fmt="eval-json", kept=False,
                note="broke t2", model_override="gpt-5.4", harness_override="codex", allow_home_config=False,
            )

        # Drift must STILL be reported because a_nofix has kept_without_fix=True!
        rep = audit_instructions(repo, store=store, model_override="gpt-5.4", allow_home_config=False)
        xref = rep["store_cross_reference"]
        self.assertTrue(xref["store_exists"])
        self.assertEqual([d["id"] for d in xref["model_drift"]], [a1["id"]])
        self.assertEqual([t["id"] for t in xref["unresolved_dropped_traps"]], [a_trap["id"]])
        self.assertTrue(any(f["id"] == a_nofix["id"] and "kept_without_fix" in f["active_flags"] for f in xref["flagged_kept"]))

        # A genuinely clean newer kept fix under gpt-5.4 DOES clear drift!
        fresh = _write_json(self.tmp / "fresh.json", _eval_doc({"t1": "pass", "t2": "pass"}), mtime=1796901000)
        with mock.patch("wisemem.core.utc", return_value="2026-12-10T10:15:00Z"):
            a_clean = sim.predict(store, problem="auth-fix", what="Clean verify on gpt-5.4", files=["src/auth.py"], predicted=["t1"])
            record_measurement(
                store, a_clean["id"], results=fresh, baseline=base, fmt="eval-json", kept=True,
                model_override="gpt-5.4", harness_override="codex", allow_home_config=False,
            )
        rep_clean = audit_instructions(repo, store=store, model_override="gpt-5.4", allow_home_config=False)
        self.assertEqual(rep_clean["store_cross_reference"]["model_drift"], [])

        # allow_home_config=False with no model override must NEVER read $HOME configs!
        fake_home = self.tmp / "fake-home"
        (fake_home / ".claude").mkdir(parents=True)
        (fake_home / ".claude" / "settings.json").write_text(json.dumps({"model": "secret-home-model"}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1", "HOME": str(fake_home)}, clear=True):
            rep_no_home = audit_instructions(repo, store=store, allow_home_config=False)
        self.assertIsNone(rep_no_home["store_cross_reference"]["active_model"])


class TestEvolveAdapter(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)

    def _writer_argv(self, doc: dict, *, exit_code: int = 0) -> list[str]:
        payload = json.dumps(doc)
        script = (
            "import pathlib, sys; "
            "pathlib.Path(sys.argv[1]).write_text(sys.argv[2], encoding='utf-8'); "
            f"sys.exit({exit_code})"
        )
        return [sys.executable, "-c", script, "{results}", payload]

    def test_policies_also_improved_and_evolve_context(self) -> None:
        store = self.tmp / "sim-log"
        # Absent store context is strictly read-only
        empty_ctx = evolve_context(store, allow_home_config=False)
        self.assertEqual(empty_ctx["schema"], EVOLVE_CONTEXT_SCHEMA)
        self.assertFalse(empty_ctx["store_exists"])
        self.assertFalse(store.exists())

        base = _write_json(
            self.tmp / "base.eval.json",
            _eval_doc({"c1": "fail", "c2": "fail", "c3": "fail", "guard": "pass"}),
            mtime=1796900000,
        )

        # 1. zero-regression: fixes 1 of 2 predicted, 0 regressed -> KEPT
        res_zr_keep = evolve_step(
            store,
            problem="opt-loop",
            what="Fix c1",
            files=["src/opt.py"],
            predicted=["c1", "c2"],
            baseline=base,
            eval_argv=self._writer_argv(_eval_doc({"c1": "pass", "c2": "fail", "c3": "fail", "guard": "pass"})),
            policy="zero-regression",
            model_override="gpt-5.4",
            harness_override="codex",
            allow_home_config=False,
        )
        self.assertEqual(res_zr_keep["schema"], EVOLVE_STEP_SCHEMA)
        self.assertEqual(res_zr_keep["status"], "kept")
        self.assertTrue(res_zr_keep["kept"])
        self.assertEqual(res_zr_keep["recommended_action"], "keep")
        self.assertFalse(res_zr_keep["attempt"]["measured"]["prediction_written_after_results"])
        self.assertEqual(res_zr_keep["attempt"]["measured"]["setting"]["labels"]["model"], "gpt-5.4")
        self.assertTrue(validate_attempt(res_zr_keep["attempt"]))

        # 2. zero-regression with regression (and runner exit code 1!) -> DROPPED
        res_zr_reg = evolve_step(
            store,
            problem="opt-loop",
            what="Fix c1 but break guard",
            files=["src/opt.py"],
            predicted=["c1"],
            baseline=base,
            eval_argv=self._writer_argv(
                _eval_doc({"c1": "pass", "c2": "fail", "c3": "fail", "guard": "fail"}),
                exit_code=1,
            ),
            policy="zero-regression",
            model_override="gpt-5.4",
            harness_override="codex",
            allow_home_config=False,
        )
        self.assertEqual(res_zr_reg["status"], "dropped")
        self.assertFalse(res_zr_reg["kept"])
        self.assertEqual(res_zr_reg["returncode"], 1)
        self.assertEqual(res_zr_reg["summary"]["regressed"], 1)
        self.assertIn("revert manually", res_zr_reg["recommended_action"])

        # 3. all-predicted: fixes 1 of 2 predicted (1 missed) -> DROPPED; fixes 2 of 2 -> KEPT
        res_ap_miss = evolve_step(
            store,
            problem="opt-loop",
            what="Partial fix for all-predicted",
            files=["src/opt.py"],
            predicted=["c1", "c2"],
            baseline=base,
            eval_argv=self._writer_argv(_eval_doc({"c1": "pass", "c2": "fail", "c3": "fail", "guard": "pass"})),
            policy="all-predicted",
            model_override="gpt-5.4",
            allow_home_config=False,
        )
        self.assertEqual(res_ap_miss["status"], "dropped")
        self.assertFalse(res_ap_miss["kept"])

        res_ap_keep = evolve_step(
            store,
            problem="opt-loop",
            what="Full fix for all-predicted",
            files=["src/opt.py"],
            predicted=["c1", "c2"],
            baseline=base,
            eval_argv=self._writer_argv(_eval_doc({"c1": "pass", "c2": "pass", "c3": "fail", "guard": "pass"})),
            policy="all-predicted",
            model_override="gpt-5.4",
            allow_home_config=False,
        )
        self.assertEqual(res_ap_keep["status"], "kept")
        self.assertTrue(res_ap_keep["kept"])

        # 4. also_improved ONLY (c3 improved, predicted c1 still fails, 0 regressed) MUST NOT keep under either policy!
        for pol in ("zero-regression", "all-predicted"):
            res_also = evolve_step(
                store,
                problem="opt-loop",
                what=f"Only also_improved ({pol})",
                files=["src/opt.py"],
                predicted=["c1"],
                baseline=base,
                eval_argv=self._writer_argv(_eval_doc({"c1": "fail", "c2": "fail", "c3": "pass", "guard": "pass"})),
                policy=pol,
                model_override="gpt-5.4",
                allow_home_config=False,
            )
            self.assertFalse(res_also["kept"], f"also_improved alone kept under {pol}")
            self.assertEqual(res_also["status"], "dropped")
            self.assertEqual(res_also["summary"]["also_improved"], 1)
            self.assertEqual(res_also["summary"]["fixed"], 0)

        # 5. evolve_context summarizes tried edits, traps, and cross-model drift
        ctx = evolve_context(store, problem="opt-loop", model_override="claude-opus-4-6", allow_home_config=False)
        self.assertEqual(ctx["counts"]["matched"], 6)
        self.assertEqual(ctx["counts"]["kept"], 2)
        self.assertEqual(ctx["counts"]["dropped"], 4)
        self.assertGreaterEqual(ctx["counts"]["model_drift"], 1)
        self.assertIn("Evolve Context", format_evolve_context_text(ctx))
        self.assertIn("Evolve Context", format_evolve_context_markdown(ctx))
        self.assertIn("KEPT", format_evolve_step_text(res_ap_keep))

    def test_stale_results_refusal_eval_errors_no_shell_and_zero_git_mutation(self) -> None:
        repo = self.tmp / "git-repo"
        head_before = _init_git_repo(repo)
        # Make an uncommitted candidate edit that evolve_step MUST NEVER revert or touch
        dirty_content = "def add(a, b):\n    return a + b + 999\n"
        (repo / "src" / "app.py").write_text(dirty_content, encoding="utf-8")

        store = self.tmp / "sim-log"
        base = _write_json(self.tmp / "base.eval.json", _eval_doc({"t1": "fail", "t2": "pass"}))

        # 1. Pre-existing results_path MUST be refused BEFORE predict() writes anything
        stale = _write_json(self.tmp / "stale.eval.json", _eval_doc({"t1": "pass", "t2": "pass"}))
        with self.assertRaises(SimError):
            evolve_step(
                store,
                problem="stale-check",
                what="Must fail before predict",
                files=["src/app.py"],
                predicted=["t1"],
                baseline=base,
                results_path=stale,
                eval_argv=[sys.executable, "-c", "pass"],
                allow_home_config=False,
            )
        self.assertEqual(load_attempts(store), [])

        # 2. Shell string refused; metacharacters in argv are NEVER shell-interpolated
        with self.assertRaises(SimError):
            evolve_step(
                store,
                problem="shell-refuse",
                what="Shell string",
                files=["src/app.py"],
                predicted=["t1"],
                baseline=base,
                eval_argv="echo hello",  # type: ignore[arg-type]
                allow_home_config=False,
            )
        pwned = self.tmp / "pwned"
        res_meta = evolve_step(
            store,
            problem="no-shell-interp",
            what="Check literal argv",
            files=["src/app.py"],
            predicted=["t1"],
            baseline=base,
            cwd=repo,
            eval_argv=[
                sys.executable,
                "-c",
                "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text(sys.argv[2], encoding='utf-8')",
                "{results}",
                json.dumps(_eval_doc({"t1": "fail", "t2": "fail"})),
                f"; touch {pwned}",
            ],
            allow_home_config=False,
        )
        self.assertFalse(pwned.exists())
        self.assertEqual(res_meta["status"], "dropped")

        # 3. Evaluator timeout -> status="eval_error", prediction left UNMEASURED
        res_to = evolve_step(
            store,
            problem="eval-timeout",
            what="Timed out eval",
            files=["src/app.py"],
            predicted=["t1"],
            baseline=base,
            timeout=0.2,
            eval_argv=[sys.executable, "-c", "import time; time.sleep(5)", "{results}"],
            allow_home_config=False,
        )
        self.assertEqual(res_to["status"], "eval_error")
        self.assertTrue(res_to["timed_out"])
        self.assertIsNone(res_to["kept"])
        to_att = next(a for a in load_attempts(store) if a["id"] == res_to["attempt_id"])
        self.assertIsNone(to_att["measured"])
        self.assertIsNone(to_att["decided"])

        # 4. Crash exit code (>= 126) -> status="eval_error", prediction left UNMEASURED even if file written
        res_crash = evolve_step(
            store,
            problem="eval-crash",
            what="Crashed eval",
            files=["src/app.py"],
            predicted=["t1"],
            baseline=base,
            eval_argv=self._writer_argv(_eval_doc({"t1": "pass", "t2": "pass"}), exit_code=137),
            allow_home_config=False,
        )
        self.assertEqual(res_crash["status"], "eval_error")
        self.assertEqual(res_crash["returncode"], 137)
        crash_att = next(a for a in load_attempts(store) if a["id"] == res_crash["attempt_id"])
        self.assertIsNone(crash_att["measured"])

        # 5. Missing output file / malformed JSON -> status="eval_error", prediction left UNMEASURED
        res_missing = evolve_step(
            store,
            problem="eval-missing",
            what="No report written",
            files=["src/app.py"],
            predicted=["t1"],
            baseline=base,
            eval_argv=[sys.executable, "-c", "pass", "{results}"],
            allow_home_config=False,
        )
        self.assertEqual(res_missing["status"], "eval_error")
        miss_att = next(a for a in load_attempts(store) if a["id"] == res_missing["attempt_id"])
        self.assertIsNone(miss_att["measured"])

        # 6. Zero git mutations across dropped & eval_error steps!
        self.assertEqual(_git(repo, "rev-parse", "HEAD"), head_before)
        self.assertEqual((repo / "src" / "app.py").read_text(encoding="utf-8"), dirty_content)

    def test_evolve_formats_junit_dtd_gotest_nodetest_and_symlink_safety(self) -> None:
        store = self.tmp / "sim-log-fmt"
        # 1. Baseline carrying comparison MUST be refused BEFORE predict() writes anything
        bad_base = _write_json(
            self.tmp / "bad-base.json",
            _eval_doc({"a": "fail"}, comparison={"rule": "custom", "regressed": []}),
        )
        with self.assertRaises(SimError):
            evolve_step(
                store,
                problem="bad-base",
                what="Should fail before predict",
                files=["src/a.py"],
                predicted=["a"],
                baseline=bad_base,
                eval_argv=[sys.executable, "-c", "pass", "{results}"],
                allow_home_config=False,
            )
        self.assertEqual(load_attempts(store), [])

        # 2. JUnit DTD baseline refused BEFORE predict()
        dtd_base = self.tmp / "dtd-base.xml"
        dtd_base.write_text(
            '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e "1">]><testsuite><testcase classname="t" name="a"/></testsuite>\n',
            encoding="utf-8",
        )
        with self.assertRaises(SimError):
            evolve_step(
                store,
                problem="dtd-base",
                what="DTD baseline",
                files=["src/a.py"],
                predicted=["t::a"],
                baseline=dtd_base,
                fmt="junit",
                eval_argv=[sys.executable, "-c", "pass", "{results}"],
                allow_home_config=False,
            )
        self.assertEqual(load_attempts(store), [])

        # 3. Valid JUnit round-trip with explicit non-existing results_path
        j_base = self.tmp / "j-base.xml"
        j_base.write_text(_junit_xml([("t", "one", "fail"), ("t", "two", "pass")]), encoding="utf-8")
        j_res_path = self.tmp / "j-after.xml"
        j_after_xml = _junit_xml([("t", "one", "pass"), ("t", "two", "pass")])
        res_j = evolve_step(
            store,
            problem="junit-win",
            what="Fix junit case",
            files=["src/a.py"],
            predicted=["t::one"],
            baseline=j_base,
            results_path=j_res_path,
            fmt="junit",
            benchmark="unit",
            eval_argv=[
                sys.executable,
                "-c",
                "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text(sys.argv[2], encoding='utf-8')",
                str(j_res_path),
                j_after_xml,
            ],
            model_override="gpt-5.4",
            allow_home_config=False,
        )
        self.assertEqual(res_j["status"], "kept")
        self.assertTrue(res_j["kept"])

        # 4. Hostile evaluator creating a symlink at results_path -> eval_error (never follows symlink!)
        target_secret = _write_json(self.tmp / "secret-eval.json", _eval_doc({"a": "pass"}))
        base_ok = _write_json(self.tmp / "base-ok.json", _eval_doc({"a": "fail"}))
        sym_out = self.tmp / "eval-sym-out.json"
        res_sym = evolve_step(
            store,
            problem="sym-eval",
            what="Hostile symlink output",
            files=["src/a.py"],
            predicted=["a"],
            baseline=base_ok,
            results_path=sym_out,
            eval_argv=[
                sys.executable,
                "-c",
                "import os, sys; os.symlink(sys.argv[1], sys.argv[2])",
                str(target_secret),
                str(sym_out),
            ],
            allow_home_config=False,
        )
        self.assertEqual(res_sym["status"], "eval_error")
        sym_att = next(a for a in load_attempts(store) if a["id"] == res_sym["attempt_id"])
        self.assertIsNone(sym_att["measured"])

        # 5. go-test and node-test formats work end-to-end
        go_base = self.tmp / "go-base.jsonl"
        go_base.write_text(
            "\n".join([
                json.dumps({"Action": "start", "Package": "example.com/p"}),
                json.dumps({"Action": "run", "Package": "example.com/p", "Test": "TestA"}),
                json.dumps({"Action": "fail", "Package": "example.com/p", "Test": "TestA"}),
                json.dumps({"Action": "fail", "Package": "example.com/p"}),
            ]) + "\n",
            encoding="utf-8",
        )
        go_after_txt = "\n".join([
            json.dumps({"Action": "start", "Package": "example.com/p"}),
            json.dumps({"Action": "run", "Package": "example.com/p", "Test": "TestA"}),
            json.dumps({"Action": "pass", "Package": "example.com/p", "Test": "TestA"}),
            json.dumps({"Action": "pass", "Package": "example.com/p"}),
        ]) + "\n"
        res_go = evolve_step(
            store,
            problem="go-win",
            what="Fix TestA",
            files=["pkg/a.go"],
            predicted=["example.com/p::TestA"],
            baseline=go_base,
            fmt="go-test",
            benchmark="go-unit",
            eval_argv=[
                sys.executable,
                "-c",
                "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text(sys.argv[2], encoding='utf-8')",
                "{results}",
                go_after_txt,
            ],
            allow_home_config=False,
        )
        self.assertEqual(res_go["status"], "kept")

        tap_base = self.tmp / "tap-base.tap"
        tap_base.write_text("TAP version 13\nnot ok 1 - parses json\n1..1\n", encoding="utf-8")
        res_tap = evolve_step(
            store,
            problem="node-win",
            what="Fix tap test",
            files=["src/a.js"],
            predicted=["parses json"],
            baseline=tap_base,
            fmt="node-test",
            benchmark="node-unit",
            eval_argv=[
                sys.executable,
                "-c",
                "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text(sys.argv[2], encoding='utf-8')",
                "{results}",
                "TAP version 13\nok 1 - parses json\n1..1\n",
            ],
            allow_home_config=False,
        )
        self.assertEqual(res_tap["status"], "kept")


class TestAutocaptureStateMachine(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)

    def test_store_state_dir_separation_and_symlink_rejection(self) -> None:
        store = self.tmp / "sim-log"
        store.mkdir()
        state = self.tmp / ".wisemem-state"

        # Equal path rejected
        with self.assertRaises(SimError):
            _validate_state_dir_separation(store, store)
        # state_dir inside store rejected
        with self.assertRaises(SimError):
            _validate_state_dir_separation(store, store / "nested-state")
        # store inside state_dir rejected
        with self.assertRaises(SimError):
            _validate_state_dir_separation(state / "nested-store", state)
        # Symlinked state_dir rejected
        real_dir = self.tmp / "real-state"
        real_dir.mkdir()
        sym_state = self.tmp / "sym-state"
        os.symlink(real_dir, sym_state)
        with self.assertRaises(SimError):
            _validate_state_dir_separation(store, sym_state)
        # Symlinked ancestor of state_dir rejected
        with self.assertRaises(SimError):
            _validate_state_dir_separation(store, sym_state / "child")
        # Symlinked store rejected
        sym_store = self.tmp / "sym-store"
        os.symlink(store, sym_store)
        with self.assertRaises(SimError):
            _validate_state_dir_separation(sym_store, state)

    def test_bounded_single_run_ingestion_security_and_formats(self) -> None:
        # 1. Duplicate JSON keys rejected
        dup_json = self.tmp / "dup.json"
        dup_json.write_text(
            '{"schema":"sim.eval_result.v2","evaluator_id":"e","benchmark_id":"b","cases":{"a":"pass","a":"fail"}}\n',
            encoding="utf-8",
        )
        with self.assertRaises(SimError):
            _ingest_single_run(dup_json, fmt="eval-json")

        # 2. NaN / Infinity rejected
        nan_json = self.tmp / "nan.json"
        nan_json.write_text(
            '{"schema":"sim.eval_result.v2","evaluator_id":"e","benchmark_id":"b","cases":{"a":"pass"},"metrics":{"m":NaN}}\n',
            encoding="utf-8",
        )
        with self.assertRaises(SimError):
            _ingest_single_run(nan_json, fmt="eval-json")

        # 3. Empty case map rejected
        empty_json = _write_json(self.tmp / "empty.json", _eval_doc({}))
        with self.assertRaises(SimError):
            _ingest_single_run(empty_json, fmt="eval-json")

        # 4. XML DTD / ENTITY attack rejected
        dtd_xml = self.tmp / "dtd.xml"
        dtd_xml.write_text(
            '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            '<testsuite><testcase classname="t" name="a"/></testsuite>\n',
            encoding="utf-8",
        )
        with self.assertRaises(SimError):
            _ingest_single_run(dtd_xml, fmt="junit")

        # 5. Oversized file rejected
        big_json = _write_json(self.tmp / "big.json", _eval_doc({"a": "pass"}))
        with mock.patch("wisemem_agent.autocapture.MAX_INPUT_BYTES", 32):
            with self.assertRaises(SimError):
                _ingest_single_run(big_json, fmt="eval-json")

        # 6. Symlinked results file rejected
        real_j = _write_json(self.tmp / "real.json", _eval_doc({"a": "pass"}))
        sym_j = self.tmp / "sym.json"
        os.symlink(real_j, sym_j)
        with self.assertRaises(SimError):
            _ingest_single_run(sym_j, fmt="eval-json")

        # 7. Valid junit, go-test, node-test preserve mtime + source_sha256
        j_xml = self.tmp / "ok.xml"
        j_xml.write_text(_junit_xml([("t", "one", "pass"), ("t", "two", "fail")]), encoding="utf-8")
        os.utime(j_xml, (1796900123, 1796900123))
        ing_j = _ingest_single_run(j_xml, fmt="junit", benchmark="unit")
        self.assertEqual(ing_j["source_sha256"], hashlib.sha256(j_xml.read_bytes()).hexdigest())
        self.assertEqual(ing_j["results_time_from"], "file")
        self.assertEqual(ing_j["parsed"]["cases"], {"t::one": "pass", "t::two": "fail"})

        go_jsonl = self.tmp / "ok.jsonl"
        go_jsonl.write_text(
            "\n".join([
                json.dumps({"Action": "start", "Package": "example.com/p"}),
                json.dumps({"Action": "run", "Package": "example.com/p", "Test": "TestA"}),
                json.dumps({"Action": "pass", "Package": "example.com/p", "Test": "TestA"}),
                json.dumps({"Action": "pass", "Package": "example.com/p"}),
            ]) + "\n",
            encoding="utf-8",
        )
        ing_go = _ingest_single_run(go_jsonl, fmt="go-test", benchmark="go-unit")
        self.assertEqual(ing_go["parsed"]["cases"]["example.com/p::TestA"], "pass")

        tap = self.tmp / "ok.tap"
        tap.write_text("TAP version 13\nok 1 - adds numbers\n1..1\n", encoding="utf-8")
        ing_tap = _ingest_single_run(tap, fmt="node-test", benchmark="node-unit")
        self.assertEqual(ing_tap["parsed"]["cases"], {"adds numbers": "pass"})

    def test_capture_start_regression_if_reverted_ambiguous_exact_and_pure_store(self) -> None:
        repo = self.tmp / "repo"
        _init_git_repo(repo)
        store = repo / "sim-log"
        state_dir = repo / ".wisemem-state"

        # Status on absent state_dir is strictly read-only
        st0 = capture_status(state_dir)
        self.assertEqual(st0["schema"], CAPTURE_STATE_SCHEMA)
        self.assertFalse(st0["state_exists"])
        self.assertFalse(state_dir.exists())

        # 1. Initialize baseline
        base_f = _write_json(self.tmp / "base.json", _eval_doc({"t1": "fail", "t2": "pass"}), mtime=1796900000)
        init_res = capture_test(
            store, state_dir=state_dir, results=base_f, repo_root=repo,
            model_override="gpt-5.4", harness_override="codex", allow_home_config=False,
        )
        self.assertEqual(init_res["status"], "baseline_initialized")
        self.assertEqual(stat.S_IMODE(os.lstat(state_dir).st_mode), 0o700)
        self.assertFalse(store.exists())

        # Incomparable run refused cleanly without corrupting baseline
        bad_eval = _write_json(self.tmp / "bad.json", _eval_doc({"t1": "pass", "t2": "pass"}, evaluator="other"))
        with self.assertRaises(SimError):
            capture_test(store, state_dir=state_dir, results=bad_eval, repo_root=repo, allow_home_config=False)

        # 2. Honest capture_start pre-registers prediction BEFORE test runs
        with mock.patch("wisemem.core.utc", return_value="2026-12-10T12:00:00Z"):
            started = capture_start(
                store,
                state_dir=state_dir,
                problem="math-fix",
                what="Try fast addition",
                files=["src/app.py", "src/helper.py"],
                predicted=["t1"],
                repo_root=repo,
            )
        self.assertEqual(started["status"], "started")
        pre_att_id = started["attempt_id"]

        # Modify two tracked files + create one untracked file
        orig_app = (repo / "src" / "app.py").read_text(encoding="utf-8")
        orig_helper = (repo / "src" / "helper.py").read_text(encoding="utf-8")
        (repo / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        (repo / "src" / "helper.py").write_text("def mul(a, b):\n    return 0\n", encoding="utf-8")
        (repo / "src" / "scratch.py").write_text("tmp = 1\n", encoding="utf-8")

        # Run candidate test (timestamp > 12:00:00Z -> honest pre-registration!) that regresses t2
        reg_f = _write_json(self.tmp / "reg.json", _eval_doc({"t1": "pass", "t2": "fail"}), mtime=1796904060)  # 2026-12-10T12:01:00Z
        reg_res = capture_test(
            store, state_dir=state_dir, results=reg_f, repo_root=repo,
            model_override="gpt-5.4", harness_override="codex", allow_home_config=False,
        )
        self.assertEqual(reg_res["status"], "pending_regression")
        run_id = reg_res["run_id"]
        dirty_paths = [d["path"] for d in reg_res["journal"]["dirty_files"]]
        self.assertEqual(dirty_paths, ["src/app.py", "src/helper.py", "src/scratch.py"])
        # sim-log/ and .wisemem-state/ are ignored in git dirty_files!
        self.assertNotIn("sim-log", dirty_paths)
        self.assertNotIn(".wisemem-state", dirty_paths)

        # 3a. Still dirty -> capture_revert(if_reverted=True) returns ambiguous!
        amb1 = capture_revert(store, state_dir=state_dir, repo_root=repo, if_reverted=True, allow_home_config=False)
        self.assertEqual(amb1["status"], "ambiguous")

        # 3b. Partial revert (only app.py restored; helper.py & scratch.py still dirty) -> ambiguous!
        (repo / "src" / "app.py").write_text(orig_app, encoding="utf-8")
        amb2 = capture_revert(store, state_dir=state_dir, repo_root=repo, if_reverted=True, allow_home_config=False)
        self.assertEqual(amb2["status"], "ambiguous")

        # 3c. Codex P1-05: restoring tree and re-running tests matching baseline NEVER fabricates a kept fix!
        (repo / "src" / "helper.py").write_text(orig_helper, encoding="utf-8")
        (repo / "src" / "scratch.py").unlink()
        restored_f = _write_json(self.tmp / "restored.json", _eval_doc({"t1": "fail", "t2": "pass"}), mtime=1796904120)
        restored_res = capture_test(
            store, state_dir=state_dir, results=restored_f, repo_root=repo,
            auto_keep=True, model_override="gpt-5.4", allow_home_config=False,
        )
        self.assertEqual(restored_res["status"], "restored_to_baseline")
        self.assertFalse(restored_res["baseline_promoted"])
        # Attempt in store must STILL be unmeasured (no fabricated kept fix!)
        self.assertIsNone(load_attempts(store)[0]["measured"])

        # 3d. Now exact revert is verified -> capture_revert(if_reverted=True) finalizes!
        fin = capture_revert(
            store, state_dir=state_dir, repo_root=repo, if_reverted=True,
            note="reverted broken math tweak", allow_home_config=False,
        )
        self.assertEqual(fin["status"], "finalized")
        self.assertEqual(fin["run_id"], run_id)
        self.assertEqual(fin["attempt_id"], pre_att_id)
        self.assertFalse(fin["retrospective"])
        att = fin["attempt"]
        self.assertFalse(att["decided"]["kept"])
        self.assertFalse(att["measured"]["prediction_written_after_results"])
        self.assertEqual(att["measured"]["setting"]["labels"]["model"], "gpt-5.4")
        self.assertTrue(validate_attempt(att))

        # Verify sim-log/ contains ONLY pure sim.attempt.v1 JSON files!
        store_entries = sorted(p.name for p in store.iterdir())
        self.assertEqual(store_entries, [f"{pre_att_id}.json"])
        self.assertEqual(len(load_attempts(store)), 1)

        # Status reflects finalized run cleanly
        st1 = capture_status(state_dir)
        self.assertEqual(st1["counts"]["pending_runs"], 0)
        self.assertEqual(st1["counts"]["finalized_runs"], 1)
        self.assertIn("FINALIZED", format_capture_status_text(st1))

    def test_head_change_ambiguous_retrospective_honesty_and_crash_recovery(self) -> None:
        repo = self.tmp / "repo2"
        _init_git_repo(repo)
        store = self.tmp / "store2"
        state_dir = self.tmp / "state2"

        base_f = _write_json(self.tmp / "b2.json", _eval_doc({"t1": "pass", "t2": "pass"}), mtime=1796900000)
        capture_test(store, state_dir=state_dir, results=base_f, repo_root=repo, allow_home_config=False)

        # Regression WITHOUT capture_start (retrospective!) with candidate mtime in 2026-12-10T10:00:00Z
        (repo / "src" / "app.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
        reg_f = _write_json(self.tmp / "r2.json", _eval_doc({"t1": "fail", "t2": "pass"}), mtime=1796900100)
        reg_res = capture_test(
            store, state_dir=state_dir, results=reg_f, repo_root=repo,
            model_override="claude-opus-4-6", harness_override="claude-code", allow_home_config=False,
        )
        self.assertEqual(reg_res["status"], "pending_regression")
        self.assertTrue(reg_res["journal"]["retrospective"])
        self.assertIsNone(reg_res["journal"]["attempt_id"])
        run_id = reg_res["run_id"]

        # Committing the buggy edit changes HEAD -> if_reverted=True MUST report ambiguous!
        _git(repo, "add", "src/app.py")
        _git(repo, "commit", "-m", "commit buggy edit")
        amb_head = capture_revert(store, state_dir=state_dir, repo_root=repo, if_reverted=True, allow_home_config=False)
        self.assertEqual(amb_head["status"], "ambiguous")
        self.assertIn("HEAD changed", amb_head["reason"])

        # allow_retrospective=False refuses cleanly
        with self.assertRaises(SimError):
            capture_revert(store, state_dir=state_dir, allow_retrospective=False, allow_home_config=False)

        # Crash-recovery Case A: simulate crash right after predict() persisted attempt_id to journal BEFORE measure()
        with mock.patch("wisemem.core.utc", return_value="2026-12-10T15:00:00Z"):
            pre_crash_att = sim.predict(
                store,
                problem="auto-captured-regression",
                what="Pre-crash retrospective prediction",
                files=["src/app.py"],
                predicted=["t1"],
            )
        journal_path = state_dir / "runs" / f"{run_id}.json"
        j_data = json.loads(journal_path.read_text(encoding="utf-8"))
        j_data["attempt_id"] = pre_crash_att["id"]
        j_data["problem"] = pre_crash_att["problem"]
        j_data["what"] = pre_crash_att["what"]
        j_data["files"] = list(pre_crash_att["files"])
        j_data["predicted"] = list(pre_crash_att["predicted"])
        j_data["predicted_at"] = pre_crash_att["predicted_at"]
        journal_path.write_text(json.dumps(j_data, indent=2) + "\n", encoding="utf-8")

        # Retrying capture_revert MUST reuse pre_crash_att["id"] (no duplicate!), preserve retrospective honesty!
        rec_a = capture_revert(
            store, state_dir=state_dir, note="broke t1", allow_home_config=False,
        )
        self.assertEqual(rec_a["status"], "finalized")
        self.assertTrue(rec_a["recovered"])
        self.assertFalse(rec_a["already_measured"])
        self.assertEqual(rec_a["attempt_id"], pre_crash_att["id"])
        self.assertEqual(len(load_attempts(store)), 1)
        # HONESTY CHECK: candidate mtime (1796900100 ~ 10:55Z) < predicted_at (15:00Z) -> True!
        self.assertTrue(rec_a["attempt"]["measured"]["prediction_written_after_results"])
        self.assertTrue(rec_a["attempt"]["decided"]["note"].startswith("[retrospective capture]"))

        # Crash-recovery Case B: simulate crash AFTER measure() succeeded, BEFORE journal was marked finalized
        j_data2 = json.loads(journal_path.read_text(encoding="utf-8"))
        j_data2["status"] = "pending_regression"
        j_data2.pop("finalized_at", None)
        journal_path.write_text(json.dumps(j_data2, indent=2) + "\n", encoding="utf-8")
        st_json = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
        st_json["latest_pending_run_id"] = run_id
        (state_dir / "state.json").write_text(json.dumps(st_json, indent=2) + "\n", encoding="utf-8")

        rec_b = capture_revert(store, state_dir=state_dir, allow_home_config=False)
        self.assertEqual(rec_b["status"], "finalized")
        self.assertTrue(rec_b["recovered"])
        self.assertTrue(rec_b["already_measured"])
        self.assertEqual(rec_b["attempt_id"], pre_crash_att["id"])
        self.assertEqual(len(load_attempts(store)), 1)

        # Pure retrospective end-to-end (without pre-populated attempt_id)
        reg_f2 = _write_json(self.tmp / "r3.json", _eval_doc({"t1": "pass", "t2": "fail"}), mtime=1796900200)
        reg_res2 = capture_test(store, state_dir=state_dir, results=reg_f2, repo_root=repo, allow_home_config=False)
        self.assertEqual(reg_res2["status"], "pending_regression")
        with mock.patch("wisemem.core.utc", return_value="2026-12-10T16:00:00Z"):
            fin2 = capture_revert(store, state_dir=state_dir, problem="retro-bug", allow_home_config=False)
        self.assertEqual(fin2["status"], "finalized")
        self.assertTrue(fin2["retrospective"])
        self.assertTrue(fin2["attempt"]["measured"]["prediction_written_after_results"])
        self.assertIn("[retrospective capture]", fin2["attempt"]["decided"]["note"])
        self.assertEqual(fin2["attempt"]["problem"], "retro-bug")

    def test_auto_keep_and_clean_baseline_promotion(self) -> None:
        store = self.tmp / "store3"
        state_dir = self.tmp / "state3"
        base_f = _write_json(self.tmp / "b3.json", _eval_doc({"t1": "fail", "t2": "pass"}), mtime=1796900000)
        capture_test(store, state_dir=state_dir, results=base_f, allow_home_config=False)

        with mock.patch("wisemem.core.utc", return_value="2026-12-10T12:00:00Z"):
            started = capture_start(
                store, state_dir=state_dir, problem="clean-win", what="Fix t1",
                files=["src/app.py"], predicted=["t1"],
            )
        win_f = _write_json(self.tmp / "win.json", _eval_doc({"t1": "pass", "t2": "pass"}), mtime=1796904060)
        kept_res = capture_test(
            store, state_dir=state_dir, results=win_f, auto_keep=True,
            model_override="gpt-5.4", harness_override="codex", allow_home_config=False,
        )
        self.assertEqual(kept_res["status"], "auto_kept")
        self.assertEqual(kept_res["attempt_id"], started["attempt_id"])
        self.assertTrue(kept_res["baseline_promoted"])
        self.assertTrue(kept_res["attempt"]["decided"]["kept"])
        self.assertFalse(kept_res["attempt"]["measured"]["prediction_written_after_results"])

        # Subsequent identical all-pass run -> status="clean" and baseline_promoted=True
        win_f2 = _write_json(self.tmp / "win2.json", _eval_doc({"t1": "pass", "t2": "pass"}), mtime=1796904120)
        clean_res = capture_test(store, state_dir=state_dir, results=win_f2, allow_home_config=False)
        self.assertEqual(clean_res["status"], "clean")
        self.assertTrue(clean_res["baseline_promoted"])

    def test_full_core_regression_semantics_fail_to_skip_and_stale_external_prediction(self) -> None:
        store = self.tmp / "store4"
        state_dir = self.tmp / "state4"
        base_f = _write_json(self.tmp / "b4.json", _eval_doc({"t1": "fail", "t2": "pass"}), mtime=1796900000)
        capture_test(store, state_dir=state_dir, results=base_f, allow_home_config=False)

        # Start a prediction and then manually withdraw it externally: capture_test must clear stale pending_prediction
        started = capture_start(
            store, state_dir=state_dir, problem="stale-pred", what="Withdrawn externally",
            files=["src/app.py"], predicted=["t1"],
        )
        sim.withdraw(store, started["attempt_id"])

        # fail -> skip is a REGRESSION under core default_regressed (must NOT be ignored!)
        skip_reg = _write_json(self.tmp / "skip_reg.json", _eval_doc({"t1": "skip", "t2": "pass"}), mtime=1796900200)
        res_skip = capture_test(store, state_dir=state_dir, results=skip_reg, allow_home_config=False)
        self.assertEqual(res_skip["status"], "pending_regression")
        self.assertEqual([r["id"] for r in res_skip["journal"]["regressed"]], ["t1"])
        # Because stale withdrawn prediction was cleared, this run is honestly marked retrospective (attempt_id=None)
        self.assertIsNone(res_skip["journal"]["attempt_id"])
        self.assertTrue(res_skip["journal"]["retrospective"])

        # Custom evaluator comparison.regressed is also respected cleanly
        custom_reg = _write_json(
            self.tmp / "custom_reg.json",
            _eval_doc({"t1": "fail", "t2": "pass"}, comparison={"rule": "latency-p99", "regressed": ["t2"]}),
            mtime=1796900300,
        )
        res_custom = capture_test(store, state_dir=state_dir, results=custom_reg, allow_home_config=False)
        self.assertEqual(res_custom["status"], "pending_regression")
        self.assertEqual([r["id"] for r in res_custom["journal"]["regressed"]], ["t2"])


class TestV110CliWiring(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        from wisemem_agent import cli as agent_cli

        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = agent_cli.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_cli_prune_evolve_capture_and_hook_config_autocapture(self) -> None:
        repo = self.tmp / "repo"
        _init_git_repo(repo)
        (repo / "CLAUDE.md").write_text(
            "# Rules\n- Workaround for claude 3.5: see `src/missing.py`\n",
            encoding="utf-8",
        )
        store = repo / "sim-log"
        state_dir = repo / ".wisemem-state"

        # 1. prune CLI (JSON + text)
        rc, out, err = self._run_cli([
            "--store", str(store), "prune",
            "--repo-root", str(repo),
            "--no-home-config", "--output", "json",
        ])
        self.assertEqual(rc, 0, err)
        prune_data = json.loads(out)
        self.assertEqual(prune_data["schema"], "sim.prune.v1")
        self.assertEqual(prune_data["totals"]["dead_references_count"], 1)
        self.assertEqual(prune_data["totals"]["model_workarounds_count"], 1)

        # 2. hook-config default vs --with-autocapture (backwards-compatible default!)
        rc_def, out_def, _ = self._run_cli(["--store", "sim-log", "hook-config", "--target", "claude-code"])
        self.assertEqual(rc_def, 0)
        cfg_def = json.loads(out_def)
        self.assertNotIn("PostToolUse", cfg_def["hooks"])

        rc_ac, out_ac, _ = self._run_cli([
            "--store", "sim-log", "hook-config",
            "--target", "claude-code", "--with-autocapture",
        ])
        self.assertEqual(rc_ac, 0)
        cfg_ac = json.loads(out_ac)
        self.assertIn("PostToolUse", cfg_ac["hooks"])
        self.assertIn("capture-revert", cfg_ac["hooks"]["PostToolUse"][0]["hooks"][0]["command"])

        # 3. evolve context + evolve step CLI (with explicit '--' argv)
        base_f = _write_json(self.tmp / "base.json", _eval_doc({"t1": "fail", "t2": "pass"}), mtime=1796900000)
        win_payload = json.dumps(_eval_doc({"t1": "pass", "t2": "pass"}))
        rc_ev, out_ev, err_ev = self._run_cli([
            "--store", str(store), "evolve", "step",
            "--problem", "cli-evolve", "--what", "Fix t1",
            "--file", "src/app.py", "--predict", "t1",
            "--baseline", str(base_f),
            "--model", "gpt-5.4", "--harness", "codex", "--no-home-config",
            "--output", "json",
            "--", sys.executable, "-c",
            "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text(sys.argv[2], encoding='utf-8')",
            "{results}", win_payload,
        ])
        self.assertEqual(rc_ev, 0, err_ev)
        ev_data = json.loads(out_ev)
        self.assertEqual(ev_data["status"], "kept")

        rc_ctx, out_ctx, err_ctx = self._run_cli([
            "--store", str(store), "evolve", "context",
            "--problem", "cli-evolve", "--no-home-config", "--output", "json",
        ])
        self.assertEqual(rc_ctx, 0, err_ctx)
        self.assertEqual(json.loads(out_ctx)["schema"], "sim.evolve_context.v1")

        # 4. capture-test -> capture-start -> capture-status -> capture-revert CLI round-trip
        rc_init, out_init, err_init = self._run_cli([
            "--store", str(store), "capture-test",
            "--state-dir", str(state_dir),
            "--results", str(base_f),
            "--repo-root", str(repo),
            "--no-home-config", "--output", "json",
        ])
        self.assertEqual(rc_init, 0, err_init)
        self.assertEqual(json.loads(out_init)["status"], "baseline_initialized")

        rc_cs, out_cs, err_cs = self._run_cli([
            "--store", str(store), "capture-start",
            "--state-dir", str(state_dir),
            "--repo-root", str(repo),
            "--problem", "cli-cap", "--what", "Try fix",
            "--file", "src/app.py", "--predict", "t1",
            "--output", "json",
        ])
        self.assertEqual(rc_cs, 0, err_cs)
        self.assertTrue(json.loads(out_cs)["attempt_id"])

        rc_st, out_st, err_st = self._run_cli([
            "--store", str(store), "capture-status",
            "--state-dir", str(state_dir), "--output", "json",
        ])
        self.assertEqual(rc_st, 0, err_st)
        self.assertEqual(json.loads(out_st)["schema"], "sim.capture_state.v1")

        # Fail-open on overlapping state_dir == store exits 0 with warning on stderr
        rc_fo, _, err_fo = self._run_cli([
            "--store", str(store), "capture-revert",
            "--state-dir", str(store), "--fail-open",
        ])
        self.assertEqual(rc_fo, 0)
        self.assertIn("wisemem-agent:", err_fo)


class TestCodexRound1Regressions(unittest.TestCase):
    """Focused regression tests for every Codex Round 1 Part A finding (P1-2..P1-9, P2-11..P2-26)."""

    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        from wisemem_agent import cli as agent_cli

        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = agent_cli.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_p1_2_and_p1_3_cli_capture_start_text_and_default_cwd_git_revert(self) -> None:
        repo = self.tmp / "cwd-repo"
        _init_git_repo(repo)
        orig_cwd = Path.cwd()
        base_f = _write_json(self.tmp / "base.json", _eval_doc({"t1": "fail", "t2": "pass"}), mtime=1796900000)
        reg_f = _write_json(self.tmp / "reg.json", _eval_doc({"t1": "pass", "t2": "fail"}), mtime=1796904060)
        orig_app = (repo / "src" / "app.py").read_text(encoding="utf-8")

        try:
            os.chdir(repo)
            # 1. Initialize baseline with omitted --repo-root (defaults to cwd)
            rc, out, err = self._run_cli([
                "--store", "sim-log", "capture-test",
                "--state-dir", ".wisemem-state",
                "--results", str(base_f),
                "--no-home-config",
            ])
            self.assertEqual(rc, 0, err)
            self.assertIn("baseline_initialized", out)

            # 2. P1-2: default TEXT output of capture-start must NOT KeyError and must print problem slug
            with mock.patch("wisemem.core.utc", return_value="2026-12-10T12:00:00Z"):
                rc_cs, out_cs, err_cs = self._run_cli([
                    "--store", "sim-log", "capture-start",
                    "--state-dir", ".wisemem-state",
                    "--problem", "cwd-fix",
                    "--what", "Edit app.py in cwd",
                    "--file", "src/app.py",
                    "--predict", "t1",
                ])
            self.assertEqual(rc_cs, 0, err_cs)
            self.assertIn("capture-start: registered", out_cs)
            self.assertIn("[cwd-fix]", out_cs)

            # 3. P1-3: dirty file + capture-test WITHOUT --repo-root snapshots git state from cwd
            (repo / "src" / "app.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
            rc_reg, out_reg, err_reg = self._run_cli([
                "--store", "sim-log", "capture-test",
                "--state-dir", ".wisemem-state",
                "--results", str(reg_f),
                "--no-home-config", "--output", "json",
            ])
            self.assertEqual(rc_reg, 0, err_reg)
            reg_data = json.loads(out_reg)
            self.assertEqual(reg_data["status"], "pending_regression")
            self.assertTrue(reg_data["journal"]["head_sha"])
            self.assertEqual([d["path"] for d in reg_data["journal"]["dirty_files"]], ["src/app.py"])

            # 4. Exact revert + capture-revert --if-reverted WITHOUT --repo-root finalizes cleanly!
            (repo / "src" / "app.py").write_text(orig_app, encoding="utf-8")
            rc_rev, out_rev, err_rev = self._run_cli([
                "--store", "sim-log", "capture-revert",
                "--state-dir", ".wisemem-state",
                "--if-reverted", "--no-home-config", "--output", "json",
            ])
            self.assertEqual(rc_rev, 0, err_rev)
            self.assertEqual(json.loads(out_rev)["status"], "finalized")

            # 5. Non-git cwd gracefully skips git snapshotting without failing
            nongit = self.tmp / "nongit-cwd"
            nongit.mkdir()
            os.chdir(nongit)
            rc_ng, out_ng, err_ng = self._run_cli([
                "--store", "sim-log", "capture-start",
                "--state-dir", ".wisemem-state",
                "--problem", "nongit-fix",
                "--what", "No git dir here",
                "--file", "src/a.py",
                "--predict", "t1",
            ])
            self.assertEqual(rc_ng, 0, err_ng)
            self.assertIn("[nongit-fix]", out_ng)
        finally:
            os.chdir(orig_cwd)

    def test_p1_4_amended_prediction_never_auto_keeps_with_zero_fixes_autocapture_and_evolve(self) -> None:
        # Part A: Autocapture sequential repro (1. register A, 2. amend to B, 3. fix only A with --auto-keep)
        store = self.tmp / "store-p14"
        state_dir = self.tmp / "state-p14"
        base_f = _write_json(self.tmp / "b14.json", _eval_doc({"A": "fail", "B": "pass"}), mtime=1796900000)
        capture_test(store, state_dir=state_dir, results=base_f, allow_home_config=False)

        with mock.patch("wisemem.core.utc", return_value="2026-12-10T12:00:00Z"):
            started = capture_start(
                store, state_dir=state_dir, problem="amend-race", what="Fix A",
                files=["src/app.py"], predicted=["A"],
            )
        # External amend changes prediction from A -> B
        with mock.patch("wisemem.core.utc", return_value="2026-12-10T12:00:30Z"):
            sim.amend(store, started["attempt_id"], predicted=["B"])

        fixes_only_a = _write_json(self.tmp / "fix_a.json", _eval_doc({"A": "pass", "B": "pass"}), mtime=1796904060)
        res = capture_test(
            store, state_dir=state_dir, results=fixes_only_a, auto_keep=True,
            model_override="gpt-5.4", allow_home_config=False,
        )
        # MUST NOT auto-keep with 0 fixed / kept_without_fix, and MUST NOT promote baseline!
        self.assertNotEqual(res["status"], "auto_kept")
        self.assertFalse(res["baseline_promoted"])
        att = load_attempts(store)[0]
        self.assertIsNone(att["measured"])
        self.assertIsNone(att["decided"])

        # Part B: Autocapture concurrent amend right before commit raises ConflictError
        store_c = self.tmp / "store-p14-conc"
        state_c = self.tmp / "state-p14-conc"
        capture_test(store_c, state_dir=state_c, results=base_f, allow_home_config=False)
        with mock.patch("wisemem.core.utc", return_value="2026-12-10T12:00:00Z"):
            started_c = capture_start(
                store_c, state_dir=state_c, problem="conc-race", what="Fix A",
                files=["src/app.py"], predicted=["A"],
            )
        from wisemem_agent import autocapture as ac_mod

        orig_cas = ac_mod._measure_attempt_cas

        def _amend_then_cas(st_path, expected_att, **kw):
            sim.amend(st_path, expected_att["id"], predicted=["B"])
            return orig_cas(st_path, expected_att, **kw)

        with mock.patch.object(ac_mod, "_measure_attempt_cas", side_effect=_amend_then_cas):
            with self.assertRaises(ConflictError):
                capture_test(
                    store_c, state_dir=state_c, results=fixes_only_a, auto_keep=True,
                    model_override="gpt-5.4", allow_home_config=False,
                )
        self.assertIsNone(load_attempts(store_c)[0]["measured"])

        # Part C: evolve_step concurrent amend while evaluator is running -> ConflictError, attempt stays unmeasured
        ev_store = self.tmp / "store-ev-p14"
        amend_and_write = (
            "import json, pathlib, sys; "
            "sys.path.insert(0, sys.argv[3]); "
            "import wisemem as sim; "
            "atts = sim.load_attempts(pathlib.Path(sys.argv[4])); "
            "sim.amend(pathlib.Path(sys.argv[4]), atts[0]['id'], predicted=['B']); "
            "pathlib.Path(sys.argv[1]).write_text(sys.argv[2], encoding='utf-8')"
        )
        with self.assertRaises(ConflictError):
            evolve_step(
                ev_store,
                problem="ev-amend-race",
                what="Fix A",
                files=["src/app.py"],
                predicted=["A"],
                baseline=base_f,
                eval_argv=[
                    sys.executable, "-c", amend_and_write,
                    "{results}", json.dumps(_eval_doc({"A": "pass", "B": "pass"})),
                    str(ROOT / "src"), str(ev_store),
                ],
                allow_home_config=False,
            )
        self.assertEqual(len(load_attempts(ev_store)), 1)
        self.assertIsNone(load_attempts(ev_store)[0]["measured"])

    def test_p1_5_and_p1_6_alias_aware_store_exclusion_case_and_double_slash(self) -> None:
        store = self.tmp / "sim-log"
        store.mkdir()

        # 1. Double-leading-slash alias rejected for state_dir
        dbl_nested = Path("//" + str(store / "state").lstrip("/"))
        with self.assertRaises(SimError):
            _validate_state_dir_separation(store, dbl_nested)
        dbl_same = Path("//" + str(store).lstrip("/"))
        with self.assertRaises(SimError):
            _validate_state_dir_separation(store, dbl_same)

        # 2. Case-alias of missing sibling / nested dirs rejected (cross-platform!)
        missing_store = self.tmp / "missing-store"
        with self.assertRaises(SimError):
            _validate_state_dir_separation(missing_store, self.tmp / "MISSING-STORE" / "state")

        # 3. Case-insensitive existing directory alias (e.g. macOS APFS src vs SRC/state)
        src_dir = self.tmp / "src"
        src_dir.mkdir()
        upper_src = self.tmp / "SRC"
        if upper_src.exists():
            with self.assertRaises(SimError):
                _validate_state_dir_separation(src_dir, upper_src / "state")
            with self.assertRaises(SimError):
                _validate_state_dir_separation(upper_src / "sub-store", src_dir)

        # 4. P1-6: evolve_step refuses results_path inside store (exact, //, and case alias) BEFORE predict()
        base_f = _write_json(self.tmp / "base16.json", _eval_doc({"t1": "fail"}))
        for bad_res in (
            store / "out.eval.json",
            store / "sub" / "out.eval.json",
            Path("//" + str(store / "out2.eval.json").lstrip("/")),
            self.tmp / "missing-ev-store" / "out.eval.json",
        ):
            target_store = (self.tmp / "missing-ev-store") if "missing-ev-store" in str(bad_res) else store
            with self.assertRaises(SimError, msg=f"expected SimError for results_path={bad_res}"):
                evolve_step(
                    target_store,
                    problem="contaminate",
                    what="Must not poison store",
                    files=["src/a.py"],
                    predicted=["t1"],
                    baseline=base_f,
                    results_path=bad_res,
                    eval_argv=[sys.executable, "-c", "pass"],
                    allow_home_config=False,
                )
            self.assertEqual(load_attempts(target_store), [])
        if (self.tmp / "SIM-LOG").exists():
            with self.assertRaises(SimError):
                evolve_step(
                    store,
                    problem="contaminate-case",
                    what="Must not poison store via case alias",
                    files=["src/a.py"],
                    predicted=["t1"],
                    baseline=base_f,
                    results_path=self.tmp / "SIM-LOG" / "out.eval.json",
                    eval_argv=[sys.executable, "-c", "pass"],
                    allow_home_config=False,
                )
            self.assertEqual(load_attempts(store), [])

    def test_p1_7_evolve_pins_baseline_against_evaluator_mutation(self) -> None:
        store = self.tmp / "store-p17"
        base_f = _write_json(self.tmp / "base17.json", _eval_doc({"t1": "pass", "t2": "pass"}), mtime=1796900000)

        # Hostile evaluator mutates baseline_path on disk from passing -> failing to manufacture a fix!
        tamper_script = (
            "import pathlib, sys; "
            "pathlib.Path(sys.argv[2]).write_text(sys.argv[3], encoding='utf-8'); "
            "pathlib.Path(sys.argv[1]).write_text(sys.argv[4], encoding='utf-8')"
        )
        res = evolve_step(
            store,
            problem="pin-baseline",
            what="Attempt to tamper baseline",
            files=["src/a.py"],
            predicted=["t1"],
            baseline=base_f,
            eval_argv=[
                sys.executable, "-c", tamper_script,
                "{results}",
                str(base_f),
                json.dumps(_eval_doc({"t1": "fail", "t2": "pass"})),
                json.dumps(_eval_doc({"t1": "pass", "t2": "pass"})),
            ],
            allow_home_config=False,
        )
        # Scored against PINNED passing baseline: 0 fixed, 1 already_passing -> DROPPED!
        self.assertEqual(res["status"], "dropped")
        self.assertFalse(res["kept"])
        self.assertEqual(res["summary"]["fixed"], 0)
        self.assertEqual(res["summary"]["already_passing"], 1)

    def test_p1_8_and_p2_11_immutable_snapshots_digests_mtime_and_path_confinement(self) -> None:
        repo = self.tmp / "repo-p18"
        _init_git_repo(repo)
        store = self.tmp / "store-p18"
        state_dir = self.tmp / "state-p18"

        base_f = _write_json(self.tmp / "b18.json", _eval_doc({"t1": "pass", "t2": "pass"}), mtime=1796900000)
        capture_test(store, state_dir=state_dir, results=base_f, repo_root=repo, allow_home_config=False)

        (repo / "src" / "app.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
        reg_f = _write_json(self.tmp / "r18.json", _eval_doc({"t1": "fail", "t2": "pass"}), mtime=1796900100)
        reg = capture_test(store, state_dir=state_dir, results=reg_f, repo_root=repo, allow_home_config=False)
        run_id = reg["run_id"]
        runs_dir = state_dir / "runs"
        cand_snap = runs_dir / f"{run_id}.candidate.eval.json"
        base_snap = runs_dir / f"{run_id}.baseline.eval.json"
        journal_path = runs_dir / f"{run_id}.json"
        orig_cand_bytes = cand_snap.read_bytes()
        orig_cand_stat = cand_snap.stat()
        orig_base_bytes = base_snap.read_bytes()
        orig_base_stat = base_snap.stat()
        orig_journal = journal_path.read_text(encoding="utf-8")

        # 1. Tampering candidate mtime must be rejected BEFORE creating any retrospective prediction
        os.utime(cand_snap, (1800000000, 1800000000))
        with self.assertRaises(SimError):
            capture_revert(store, state_dir=state_dir, run_id=run_id, allow_home_config=False)
        self.assertEqual(load_attempts(store), [])
        os.utime(cand_snap, ns=(orig_cand_stat.st_atime_ns, orig_cand_stat.st_mtime_ns))

        # 2. Tampering candidate bytes must be rejected BEFORE creating any prediction
        cand_snap.write_bytes(json.dumps(_eval_doc({"t1": "fail", "t2": "fail"})).encode("utf-8"))
        os.utime(cand_snap, ns=(orig_cand_stat.st_atime_ns, orig_cand_stat.st_mtime_ns))
        with self.assertRaises(SimError):
            capture_revert(store, state_dir=state_dir, run_id=run_id, allow_home_config=False)
        self.assertEqual(load_attempts(store), [])
        cand_snap.write_bytes(orig_cand_bytes)
        os.utime(cand_snap, ns=(orig_cand_stat.st_atime_ns, orig_cand_stat.st_mtime_ns))

        # 3. Missing per-run baseline snapshot MUST NOT fall back to mutable state_dir/baseline.eval.json
        base_snap.unlink()
        with self.assertRaises(SimError):
            capture_revert(store, state_dir=state_dir, run_id=run_id, allow_home_config=False)
        self.assertEqual(load_attempts(store), [])
        base_snap.write_bytes(orig_base_bytes)
        os.utime(base_snap, ns=(orig_base_stat.st_atime_ns, orig_base_stat.st_mtime_ns))

        # 4. P2-11: Journal-controlled arbitrary candidate_file rejected
        j_bad_file = json.loads(orig_journal)
        j_bad_file["candidate_file"] = "../baseline.eval.json"
        journal_path.write_text(json.dumps(j_bad_file, indent=2) + "\n", encoding="utf-8")
        with self.assertRaises(SimError):
            capture_revert(store, state_dir=state_dir, run_id=run_id, allow_home_config=False)

        # 5. P2-11: Absolute path in journal dirty_files rejected by _verify_exact_revert
        j_bad_dirty = json.loads(orig_journal)
        j_bad_dirty["dirty_files"] = [{"path": "/etc/passwd", "head_exists": True, "head_sha256": "0" * 64}]
        journal_path.write_text(json.dumps(j_bad_dirty, indent=2) + "\n", encoding="utf-8")
        with self.assertRaises(SimError):
            capture_revert(store, state_dir=state_dir, repo_root=repo, run_id=run_id, if_reverted=True, allow_home_config=False)

    def test_p1_9_crash_recovery_conflict_on_kept_or_mismatched_evidence(self) -> None:
        store = self.tmp / "store-p19"
        state_dir = self.tmp / "state-p19"
        base_f = _write_json(self.tmp / "b19.json", _eval_doc({"t1": "fail", "t2": "pass"}), mtime=1796900000)
        capture_test(store, state_dir=state_dir, results=base_f, allow_home_config=False)

        with mock.patch("wisemem.core.utc", return_value="2026-12-10T12:00:00Z"):
            started = capture_start(
                store, state_dir=state_dir, problem="conflict-check", what="Try tweak",
                files=["src/app.py"], predicted=["t1"],
            )
        reg_f = _write_json(self.tmp / "r19.json", _eval_doc({"t1": "pass", "t2": "fail"}), mtime=1796904060)
        reg = capture_test(store, state_dir=state_dir, results=reg_f, allow_home_config=False)
        run_id = reg["run_id"]

        # Manually measure the pending attempt as KEPT (opposite decision!)
        record_measurement(
            store, started["attempt_id"], results=reg_f, baseline=base_f,
            fmt="eval-json", kept=True, note="manually kept", allow_home_config=False,
        )
        res_conflict = capture_revert(store, state_dir=state_dir, run_id=run_id, allow_home_config=False)
        self.assertEqual(res_conflict["status"], "conflict")
        self.assertTrue(any("kept" in m for m in res_conflict["mismatches"]))
        # Journal must remain pending_regression (NOT finalized!)
        st = capture_status(state_dir)
        self.assertEqual(st["counts"]["pending_runs"], 1)

        # CLI returns exit code 1 on conflict without --fail-open, 0 with --fail-open
        rc_fail, _, _ = self._run_cli([
            "--store", str(store), "capture-revert", "--state-dir", str(state_dir),
            "--run-id", run_id, "--no-home-config",
        ])
        self.assertEqual(rc_fail, 1)
        rc_ok, _, _ = self._run_cli([
            "--store", str(store), "capture-revert", "--state-dir", str(state_dir),
            "--run-id", run_id, "--no-home-config", "--fail-open",
        ])
        self.assertEqual(rc_ok, 0)

        # Also test dropped attempt measured against DIFFERENT evidence -> conflict
        store2 = self.tmp / "store-p19b"
        state2 = self.tmp / "state-p19b"
        capture_test(store2, state_dir=state2, results=base_f, allow_home_config=False)
        with mock.patch("wisemem.core.utc", return_value="2026-12-10T12:00:00Z"):
            started2 = capture_start(
                store2, state_dir=state2, problem="conflict-ev", what="Try tweak",
                files=["src/app.py"], predicted=["t1"],
            )
        reg2 = capture_test(store2, state_dir=state2, results=reg_f, allow_home_config=False)
        other_f = _write_json(self.tmp / "other19.json", _eval_doc({"t1": "fail", "t2": "fail"}), mtime=1796904120)
        record_measurement(
            store2, started2["attempt_id"], results=other_f, baseline=base_f,
            fmt="eval-json", kept=False, note="different run", allow_home_config=False,
        )
        res_ev_conflict = capture_revert(store2, state_dir=state2, run_id=reg2["run_id"], allow_home_config=False)
        self.assertEqual(res_ev_conflict["status"], "conflict")
        self.assertTrue(any("results_sha256" in m for m in res_ev_conflict["mismatches"]))

    def test_p2_12_and_p2_16_prune_double_slash_ref_and_oversized_read_budget(self) -> None:
        # P2-12: .//docs/notes.md and .///etc/passwd must be rejected, never escaping root_fd
        self.assertIsNone(_normalize_candidate_ref(".//docs/notes.md", allow_bare=True))
        self.assertIsNone(_normalize_candidate_ref(".///etc/passwd", allow_bare=True))
        self.assertIsNone(_normalize_candidate_ref("//etc/passwd", allow_bare=True))

        repo = self.tmp / "prune-p212"
        (repo / "docs").mkdir(parents=True)
        (repo / "CLAUDE.md").write_text(
            "# Rules\n- Bad ref `.//docs/notes.md` and `.///etc/passwd` and `//etc/passwd`.\n",
            encoding="utf-8",
        )
        rfd = os.open(repo, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            self.assertFalse(_path_exists_confined(rfd, "//etc/passwd"))
            self.assertFalse(_path_exists_confined(rfd, "/etc/passwd"))
            self.assertFalse(_path_exists_confined(rfd, ".//docs/notes.md"))
        finally:
            os.close(rfd)

        rep = audit_instructions(repo, allow_home_config=False)
        self.assertEqual(rep["totals"]["dead_references_count"], 0)
        self.assertEqual(rep["totals"]["ref_checks_used"], 0)

        # P2-16: Oversized files pre-checked via fstat consume ZERO read bandwidth
        big_repo = self.tmp / "prune-p216"
        (big_repo / ".claude" / "rules").mkdir(parents=True)
        for i in range(10):
            (big_repo / ".claude" / "rules" / f"big{i}.md").write_bytes(b"A" * 1024)
        rep_big = audit_instructions(
            big_repo, max_file_bytes=200, max_total_bytes=500, allow_home_config=False,
        )
        self.assertTrue(rep_big["caps_hit"]["max_file_bytes"])
        self.assertEqual(rep_big["totals"]["files_audited"], 0)
        self.assertEqual(rep_big["totals"]["total_bytes"], 0)

    def test_p2_14_and_p2_15_trusted_git_and_utf16_xml_dtd_rejection(self) -> None:
        # P2-14: Hostile 'git' binary prepended to PATH must NOT be chosen over trusted system git
        evil_bin = self.tmp / "evil-bin"
        evil_bin.mkdir()
        evil_git = evil_bin / "git"
        evil_git.write_text("#!/bin/sh\necho PWNED\nexit 0\n", encoding="utf-8")
        evil_git.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": f"{evil_bin}{os.pathsep}{os.environ.get('PATH', '')}"}):
            resolved = _resolve_git_executable()
        self.assertNotEqual(Path(resolved).resolve(), evil_git.resolve())

        # P2-15: UTF-16 (LE & BE) AND UTF-8 XML with DOCTYPE rejected in BOTH autocapture & evolve
        dtd_xml_text = (
            '<?xml version="1.0" encoding="utf-16"?>'
            '<!DOCTYPE testsuite [<!ENTITY x "1">]>'
            '<testsuite><testcase classname="t" name="a"/></testsuite>\n'
        )
        for idx, raw_bytes in enumerate((
            dtd_xml_text.encode("utf-16"),
            b"\xfe\xff" + dtd_xml_text.encode("utf-16-be"),
            dtd_xml_text.replace("utf-16", "utf-8").encode("utf-8"),
        )):
            xml_file = self.tmp / f"dtd-{idx}.xml"
            xml_file.write_bytes(raw_bytes)
            with self.assertRaises(SimError, msg=f"autocapture accepted DTD variant {idx}"):
                _ingest_single_run(xml_file, fmt="junit")
            with self.assertRaises(SimError, msg=f"evolve accepted DTD variant {idx}"):
                evolve_step(
                    self.tmp / f"store-dtd-{idx}",
                    problem="dtd-check",
                    what="Reject UTF-16 DTD",
                    files=["src/a.py"],
                    predicted=["t::a"],
                    baseline=xml_file,
                    fmt="junit",
                    eval_argv=[sys.executable, "-c", "pass", "{results}"],
                    allow_home_config=False,
                )

    def test_p2_17_generated_report_files_excluded_from_revert_detection(self) -> None:
        repo = self.tmp / "repo-p217"
        _init_git_repo(repo)
        store = repo / "sim-log"
        state_dir = repo / ".wisemem-state"
        orig_app = (repo / "src" / "app.py").read_text(encoding="utf-8")

        base_f = _write_json(self.tmp / "b217.json", _eval_doc({"t1": "pass", "t2": "pass"}), mtime=1796900000)
        capture_test(store, state_dir=state_dir, results=base_f, repo_root=repo, allow_home_config=False)

        # Edit source file AND generate both .wisemem-pytest.eval.json and custom report inside repo
        (repo / "src" / "app.py").write_text("def add(a, b):\n    return -1\n", encoding="utf-8")
        (repo / ".wisemem-pytest.eval.json").write_text(json.dumps(_eval_doc({"t1": "fail", "t2": "pass"})), encoding="utf-8")
        custom_report = repo / "reports" / "out.eval.json"
        custom_report.parent.mkdir(parents=True)
        _write_json(custom_report, _eval_doc({"t1": "fail", "t2": "pass"}), mtime=1796900100)

        reg = capture_test(store, state_dir=state_dir, results=custom_report, repo_root=repo, allow_home_config=False)
        self.assertEqual(reg["status"], "pending_regression")
        dirty_paths = [d["path"] for d in reg["journal"]["dirty_files"]]
        self.assertEqual(dirty_paths, ["src/app.py"])

        # Revert ONLY src/app.py while leaving BOTH generated report files on disk -> exact revert succeeds!
        (repo / "src" / "app.py").write_text(orig_app, encoding="utf-8")
        fin = capture_revert(store, state_dir=state_dir, repo_root=repo, if_reverted=True, allow_home_config=False)
        self.assertEqual(fin["status"], "finalized")

    def test_p2_18_p2_19_p2_20_unindexed_journal_intent_recovery_no_retro_and_journal_cap(self) -> None:
        store = self.tmp / "store-p218"
        state_dir = self.tmp / "state-p218"
        base_f = _write_json(self.tmp / "b218.json", _eval_doc({"t1": "pass", "t2": "pass"}), mtime=1796900000)
        capture_test(store, state_dir=state_dir, results=base_f, allow_home_config=False)

        reg_f = _write_json(self.tmp / "r218.json", _eval_doc({"t1": "fail", "t2": "pass"}), mtime=1796900100)
        reg = capture_test(store, state_dir=state_dir, results=reg_f, allow_home_config=False)
        run_id = reg["run_id"]

        # P2-18a: Simulate crash after writing runs/<run_id>.json BEFORE indexing in state.json
        st_path = state_dir / "state.json"
        st_data = json.loads(st_path.read_text(encoding="utf-8"))
        st_data["runs"] = []
        st_data["latest_pending_run_id"] = None
        st_path.write_text(json.dumps(st_data, indent=2) + "\n", encoding="utf-8")

        # capture_status discovers unindexed pending journal
        status_rep = capture_status(state_dir)
        self.assertEqual(status_rep["counts"]["pending_runs"], 1)
        self.assertEqual(status_rep["latest_pending_run_id"], run_id)

        # capture_test restored-to-baseline recognizes the unindexed journal
        restored = capture_test(store, state_dir=state_dir, results=base_f, allow_home_config=False)
        self.assertEqual(restored["status"], "restored_to_baseline")
        self.assertEqual(restored["pending_run_id"], run_id)

        # P2-18b: Simulate crash AFTER retrospective predict() succeeded, BEFORE attempt_id checkpoint
        journal_path = state_dir / "runs" / f"{run_id}.json"
        j_data = json.loads(journal_path.read_text(encoding="utf-8"))
        intent_what = f"Reverted candidate change (1 regression(s) captured; {run_id})"
        with mock.patch("wisemem.core.utc", return_value="2026-12-10T15:00:00Z"):
            pre_pred = sim.predict(
                store,
                problem="auto-captured-regression",
                what=intent_what,
                files=[],
                predicted=["t1"],
            )
        j_data["retrospective_intent"] = {
            "run_id": run_id,
            "problem": "auto-captured-regression",
            "what": intent_what,
            "files": [],
            "predicted": ["t1"],
            "created_at": "2026-12-10T15:00:00Z",
        }
        journal_path.write_text(json.dumps(j_data, indent=2) + "\n", encoding="utf-8")

        # P2-19: Checkpointed retrospective journal (with attempt_id set!) MUST still obey allow_retrospective=False
        j_with_id = dict(j_data, attempt_id=pre_pred["id"])
        journal_path.write_text(json.dumps(j_with_id, indent=2) + "\n", encoding="utf-8")
        with self.assertRaises(SimError):
            capture_revert(store, state_dir=state_dir, allow_retrospective=False, allow_home_config=False)
        # Restore intent-only state (attempt_id=None) and verify intent recovery creates ZERO duplicates!
        journal_path.write_text(json.dumps(j_data, indent=2) + "\n", encoding="utf-8")
        fin = capture_revert(store, state_dir=state_dir, allow_home_config=False)
        self.assertEqual(fin["status"], "finalized")
        self.assertTrue(fin["recovered"])
        self.assertEqual(fin["attempt_id"], pre_pred["id"])
        self.assertEqual(len(load_attempts(store)), 1)

        # P2-20: Writer enforces MAX_JOURNAL_BYTES before writing an unreadable file
        cap_dir = self.tmp / "cap-journal"
        cap_dir.mkdir()
        dir_fd = os.open(cap_dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            with mock.patch("wisemem_agent.autocapture.MAX_JOURNAL_BYTES", 64):
                with self.assertRaises(SimError):
                    _atomic_write_json(dir_fd, "huge.json", {"blob": "x" * 200})
        finally:
            os.close(dir_fd)
        self.assertFalse((cap_dir / "huge.json").exists())

    def test_p2_21_p2_22_p2_23_evolve_results_lock_exit_codes_and_binary_stdio(self) -> None:
        import threading

        store = self.tmp / "store-ev2"
        base_f = _write_json(self.tmp / "b-ev2.json", _eval_doc({"t1": "fail", "t2": "pass"}), mtime=1796900000)

        # P2-21: Concurrent evolve_step targeting the same explicit results_path is rejected immediately
        shared_res = self.tmp / "shared-out.eval.json"
        started_evt = threading.Event()
        errors: list[Exception] = []
        results_list: list[dict] = []

        slow_writer = (
            "import pathlib, sys, time; "
            "pathlib.Path(sys.argv[3]).write_text('started', encoding='utf-8'); "
            "time.sleep(0.4); "
            "pathlib.Path(sys.argv[1]).write_text(sys.argv[2], encoding='utf-8')"
        )
        marker = self.tmp / "ev-started.flag"

        def _worker1() -> None:
            res = evolve_step(
                store,
                problem="lock-test",
                what="Worker 1",
                files=["src/a.py"],
                predicted=["t1"],
                baseline=base_f,
                results_path=shared_res,
                eval_argv=[
                    sys.executable, "-c", slow_writer,
                    str(shared_res), json.dumps(_eval_doc({"t1": "pass", "t2": "pass"})), str(marker),
                ],
                allow_home_config=False,
            )
            results_list.append(res)

        t1 = threading.Thread(target=_worker1)
        t1.start()
        for _ in range(100):
            if marker.exists():
                started_evt.set()
                break
            import time
            time.sleep(0.01)
        self.assertTrue(started_evt.is_set())

        try:
            evolve_step(
                store,
                problem="lock-test",
                what="Worker 2 colliding",
                files=["src/a.py"],
                predicted=["t1"],
                baseline=base_f,
                results_path=shared_res,
                eval_argv=[sys.executable, "-c", "pass"],
                allow_home_config=False,
            )
        except SimError as exc:
            errors.append(exc)
        finally:
            t1.join(timeout=10.0)

        self.assertEqual(len(errors), 1)
        self.assertIn("locked", str(errors[0]).lower())
        self.assertEqual(len(results_list), 1)
        self.assertEqual(results_list[0]["status"], "kept")
        # Worker 2 must NOT have written a prediction!
        self.assertEqual(len(load_attempts(store)), 1)

        # P2-22: Pytest internal error exit code 3 with improving results -> eval_error (unmeasured!) by default
        store_rc = self.tmp / "store-rc"
        win_json = json.dumps(_eval_doc({"t1": "pass", "t2": "pass"}))
        rc3_script = (
            "import pathlib, sys; "
            "pathlib.Path(sys.argv[1]).write_text(sys.argv[2], encoding='utf-8'); "
            "sys.exit(3)"
        )
        res_rc3 = evolve_step(
            store_rc,
            problem="rc3-err",
            what="Internal error rc=3",
            files=["src/a.py"],
            predicted=["t1"],
            baseline=base_f,
            eval_argv=[sys.executable, "-c", rc3_script, "{results}", win_json],
            allow_home_config=False,
        )
        self.assertEqual(res_rc3["status"], "eval_error")
        self.assertEqual(res_rc3["returncode"], 3)
        self.assertIsNone(load_attempts(store_rc)[0]["measured"])

        # Explicit --allow-exit-code 3 allows exotic runner exit code 3
        rc_cli, out_cli, err_cli = self._run_cli([
            "--store", str(store_rc), "evolve", "step",
            "--problem", "rc3-allow", "--what", "Allow rc=3",
            "--file", "src/a.py", "--predict", "t1",
            "--baseline", str(base_f),
            "--allow-exit-code", "0", "--allow-exit-code", "3",
            "--no-home-config", "--output", "json",
            "--", sys.executable, "-c", rc3_script, "{results}", win_json,
        ])
        self.assertEqual(rc_cli, 0, err_cli)
        self.assertEqual(json.loads(out_cli)["status"], "kept")

        # P2-23: Invalid UTF-8 bytes and huge stdout never crash with UnicodeDecodeError or bypass excerpt cap
        noisy_script = (
            "import pathlib, sys; "
            "sys.stdout.buffer.write(b'\\xff\\xfe\\x80' + b'X' * 200000); "
            "sys.stderr.buffer.write(b'\\x80\\xfferr'); "
            "pathlib.Path(sys.argv[1]).write_text(sys.argv[2], encoding='utf-8')"
        )
        res_bin = evolve_step(
            store_rc,
            problem="binary-stdio",
            what="Emit raw invalid UTF-8 and 200 KiB stdout",
            files=["src/a.py"],
            predicted=["t1"],
            baseline=base_f,
            eval_argv=[sys.executable, "-c", noisy_script, "{results}", win_json],
            allow_home_config=False,
        )
        self.assertEqual(res_bin["status"], "kept")
        self.assertLessEqual(len(res_bin["stdout_excerpt"]), 1000)
        self.assertTrue(res_bin["stdout_excerpt"].endswith("..."))
        self.assertIn("err", res_bin["stderr_excerpt"])

    def test_p2_24_and_p2_26_unified_drift_kept_without_fix_and_gemini_autocapture_json(self) -> None:
        # P2-24: hooks (session_start, pre_edit), prune, and evolve_context ALL preserve drift on kept_without_fix
        repo = self.tmp / "repo-p224"
        (repo / "src").mkdir(parents=True)
        (repo / "src" / "auth.py").write_text("ok = True\n", encoding="utf-8")
        (repo / "CLAUDE.md").write_text("# Rules\n- Keep `src/auth.py` safe.\n", encoding="utf-8")
        store = repo / "sim-log"
        base = _write_json(self.tmp / "b224.json", _eval_doc({"t1": "fail", "t2": "pass"}), mtime=1796900000)
        fixed = _write_json(self.tmp / "f224.json", _eval_doc({"t1": "pass", "t2": "pass"}), mtime=1796900100)
        already = _write_json(self.tmp / "a224.json", _eval_doc({"t1": "pass", "t2": "pass"}), mtime=1796900300)

        with mock.patch("wisemem.core.utc", return_value="2026-12-10T10:00:00Z"):
            a1 = sim.predict(store, problem="auth-fix", what="Fix auth", files=["src/auth.py"], predicted=["t1"])
            record_measurement(
                store, a1["id"], results=fixed, baseline=base, fmt="eval-json", kept=True,
                model_override="claude-3-5", harness_override="claude-code", allow_home_config=False,
            )
        with mock.patch("wisemem.core.utc", return_value="2026-12-10T10:05:00Z"):
            a2 = sim.predict(store, problem="auth-fix", what="No-op kept_without_fix", files=["src/auth.py"], predicted=["t1"])
            record_measurement(
                store, a2["id"], results=already, baseline=fixed, fmt="eval-json", kept=True,
                model_override="gpt-5.4", harness_override="codex", allow_home_config=False,
            )

        ss = session_start(store, model_override="gpt-5.4", harness_override="codex", allow_home_config=False)
        pe = pre_edit(store, files=["src/auth.py"], repo_root=repo, model_override="gpt-5.4", harness_override="codex", allow_home_config=False)
        pr = audit_instructions(repo, store=store, model_override="gpt-5.4", harness_override="codex", allow_home_config=False)
        ev = evolve_context(store, problem="auth-fix", model_override="gpt-5.4", harness_override="codex", allow_home_config=False)

        self.assertEqual([d["id"] for d in ss["model_drift"]], [a1["id"]])
        self.assertIn("MODEL-DRIFT", pe["context"])
        self.assertEqual([d["id"] for d in pr["store_cross_reference"]["model_drift"]], [a1["id"]])
        self.assertEqual([d["id"] for d in ev["model_drift"]], [a1["id"]])

        # P2-26: Gemini hook-config with autocapture passes --output gemini-hook-json, and every path emits {}
        gem_cfg = build_hook_config(target="gemini", store="sim-log", with_autocapture=True)
        after_cmd = gem_cfg["hooks"]["AfterTool"][0]["hooks"][0]["command"]
        self.assertIn("--output gemini-hook-json", after_cmd)
        self.assertIn("capture-revert", after_cmd)

        g_repo = self.tmp / "repo-p226"
        _init_git_repo(g_repo)
        g_store = g_repo / "sim-log"
        g_state = g_repo / ".wisemem-state"
        orig_app = (g_repo / "src" / "app.py").read_text(encoding="utf-8")

        # noop -> {}
        rc_noop, out_noop, _ = self._run_cli([
            "--store", str(g_store), "capture-revert", "--state-dir", str(g_state),
            "--repo-root", str(g_repo), "--if-reverted", "--output", "gemini-hook-json", "--fail-open",
        ])
        self.assertEqual(rc_noop, 0)
        self.assertEqual(out_noop, "{}\n")

        # fail-open error (overlapping state_dir == store) -> {}
        rc_err, out_err, err_err = self._run_cli([
            "--store", str(g_store), "capture-revert", "--state-dir", str(g_store),
            "--output", "gemini-hook-json", "--fail-open",
        ])
        self.assertEqual(rc_err, 0)
        self.assertEqual(out_err, "{}\n")
        self.assertIn("wisemem-agent:", err_err)

        # ambiguous -> {}
        capture_test(g_store, state_dir=g_state, results=fixed, repo_root=g_repo, allow_home_config=False)
        (g_repo / "src" / "app.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
        reg_f = _write_json(self.tmp / "r226.json", _eval_doc({"t1": "fail", "t2": "pass"}), mtime=1796900200)
        capture_test(g_store, state_dir=g_state, results=reg_f, repo_root=g_repo, allow_home_config=False)
        rc_amb, out_amb, _ = self._run_cli([
            "--store", str(g_store), "capture-revert", "--state-dir", str(g_state),
            "--repo-root", str(g_repo), "--if-reverted", "--output", "gemini-hook-json", "--fail-open",
        ])
        self.assertEqual(rc_amb, 0)
        self.assertEqual(out_amb, "{}\n")

        # finalized -> {}
        (g_repo / "src" / "app.py").write_text(orig_app, encoding="utf-8")
        rc_fin, out_fin, _ = self._run_cli([
            "--store", str(g_store), "capture-revert", "--state-dir", str(g_state),
            "--repo-root", str(g_repo), "--if-reverted", "--output", "gemini-hook-json", "--fail-open",
        ])
        self.assertEqual(rc_fin, 0)
        self.assertEqual(out_fin, "{}\n")
        self.assertEqual(len(load_attempts(g_store)), 1)


class TestCodexRound2Regressions(unittest.TestCase):
    """Regression tests for all 10 Codex Round 2 Part A findings (R2-01 through R2-10)."""

    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        from wisemem_agent import cli as agent_cli

        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = agent_cli.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_r2_01_crash_after_journal_write_never_double_binds_or_auto_keeps(self) -> None:
        base_f = _write_json(self.tmp / "b_r201.json", _eval_doc({"t1": "fail", "t2": "pass"}), mtime=1796900000)
        reg_f = _write_json(self.tmp / "r_r201.json", _eval_doc({"t1": "pass", "t2": "fail"}), mtime=1796904060)
        win_f = _write_json(self.tmp / "w_r201.json", _eval_doc({"t1": "pass", "t2": "pass"}), mtime=1796904120)

        # Scenario A: crash after journal write, before state.json save -> retry capture_test must NOT double-bind
        store_a = self.tmp / "store-r201a"
        state_a = self.tmp / "state-r201a"
        capture_test(store_a, state_dir=state_a, results=base_f, allow_home_config=False)
        with mock.patch("wisemem.core.utc", return_value="2026-12-10T12:00:00Z"):
            started_a = capture_start(
                store_a, state_dir=state_a, problem="double-bind", what="Try tweak",
                files=["src/app.py"], predicted=["t1"],
            )
        stale_state_bytes = (state_a / "state.json").read_bytes()

        reg1 = capture_test(store_a, state_dir=state_a, results=reg_f, allow_home_config=False)
        self.assertEqual(reg1["journal"]["attempt_id"], started_a["attempt_id"])

        # Simulate crash between writing runs/<run1>.json and saving state.json
        (state_a / "state.json").write_bytes(stale_state_bytes)

        # Read-only status immediately sees pending_prediction is already bound (reports None)
        st_a = capture_status(state_a)
        self.assertIsNone(st_a["pending_prediction"])
        self.assertEqual(st_a["latest_pending_run_id"], reg1["run_id"])

        # Retrying capture_test with another regression MUST NOT bind started_a["attempt_id"] a second time!
        reg2 = capture_test(store_a, state_dir=state_a, results=reg_f, allow_home_config=False)
        self.assertIsNone(reg2["journal"]["attempt_id"])
        self.assertTrue(reg2["journal"]["retrospective"])

        # Original journal still finalizes cleanly as the sole owner of started_a["attempt_id"]
        fin_a = capture_revert(store_a, state_dir=state_a, run_id=reg1["run_id"], allow_home_config=False)
        self.assertEqual(fin_a["status"], "finalized")
        self.assertEqual(fin_a["attempt_id"], started_a["attempt_id"])

        # Scenario B: same crash, followed by improving run with auto_keep=True -> MUST NOT auto-keep!
        store_b = self.tmp / "store-r201b"
        state_b = self.tmp / "state-r201b"
        capture_test(store_b, state_dir=state_b, results=base_f, allow_home_config=False)
        with mock.patch("wisemem.core.utc", return_value="2026-12-10T12:00:00Z"):
            started_b = capture_start(
                store_b, state_dir=state_b, problem="no-autokeep", what="Try tweak",
                files=["src/app.py"], predicted=["t1"],
            )
        stale_state_b = (state_b / "state.json").read_bytes()
        reg_b = capture_test(store_b, state_dir=state_b, results=reg_f, allow_home_config=False)
        (state_b / "state.json").write_bytes(stale_state_b)

        res_win = capture_test(
            store_b, state_dir=state_b, results=win_f, auto_keep=True,
            model_override="gpt-5.4", allow_home_config=False,
        )
        self.assertNotEqual(res_win["status"], "auto_kept")
        # Attempt must STILL be unmeasured so original regression finalizes cleanly without conflict!
        self.assertIsNone(load_attempts(store_b)[0]["measured"])
        fin_b = capture_revert(store_b, state_dir=state_b, run_id=reg_b["run_id"], allow_home_config=False)
        self.assertEqual(fin_b["status"], "finalized")
        self.assertEqual(fin_b["attempt_id"], started_b["attempt_id"])
        self.assertFalse(fin_b["attempt"]["decided"]["kept"])

    def test_r2_02_retrospective_recovery_rejects_externally_amended_prediction(self) -> None:
        from wisemem_agent import autocapture as ac_mod

        repo = self.tmp / "repo-r202"
        _init_git_repo(repo)
        store = self.tmp / "store-r202"
        state_dir = self.tmp / "state-r202"
        base_f = _write_json(self.tmp / "b_r202.json", _eval_doc({"t1": "pass", "t2": "pass"}), mtime=1796900000)
        capture_test(store, state_dir=state_dir, results=base_f, repo_root=repo, allow_home_config=False)

        (repo / "src" / "app.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
        reg_f = _write_json(self.tmp / "r_r202.json", _eval_doc({"t1": "fail", "t2": "pass"}), mtime=1796900100)
        reg = capture_test(store, state_dir=state_dir, results=reg_f, repo_root=repo, allow_home_config=False)
        run_id = reg["run_id"]

        # Crash right AFTER retrospective predict() + checkpoint, BEFORE _measure_attempt_cas commits
        with mock.patch.object(ac_mod, "_measure_attempt_cas", side_effect=RuntimeError("crash after checkpoint")):
            with self.assertRaises(RuntimeError):
                capture_revert(store, state_dir=state_dir, run_id=run_id, allow_home_config=False)

        j_data = json.loads((state_dir / "runs" / f"{run_id}.json").read_text(encoding="utf-8"))
        checkpointed_id = j_data["attempt_id"]
        self.assertTrue(checkpointed_id)
        self.assertEqual(j_data["problem"], "auto-captured-regression")
        self.assertTrue(j_data["what"])
        self.assertEqual(j_data["files"], ["src/app.py"])
        self.assertEqual(j_data["predicted"], ["t1"])
        self.assertTrue(j_data["predicted_at"])

        # Externally amend the checkpointed retrospective prediction
        sim.amend(
            store,
            checkpointed_id,
            what="Externally amended hypothesis",
            predicted=["t2"],
        )

        # Recovery MUST return status="conflict" instead of attaching old evidence to the amended prediction!
        res = capture_revert(store, state_dir=state_dir, run_id=run_id, allow_home_config=False)
        self.assertEqual(res["status"], "conflict")
        self.assertTrue(res["mismatches"])
        self.assertTrue(any("what" in m or "predicted" in m for m in res["mismatches"]))
        # Attempt stays unmeasured and journal stays pending
        att = next(a for a in load_attempts(store) if a["id"] == checkpointed_id)
        self.assertIsNone(att["measured"])
        self.assertEqual(capture_status(state_dir)["counts"]["pending_runs"], 1)

    def test_r2_03_exact_git_paths_consecutive_spaces_never_false_revert(self) -> None:
        repo = self.tmp / "repo-r203"
        _init_git_repo(repo)
        store = repo / "sim-log"
        state_dir = repo / ".wisemem-state"

        # Commit a tracked file containing consecutive spaces too
        spaced_tracked = repo / "src" / "my  module.py"
        orig_tracked = "def f():\n    return 1\n"
        spaced_tracked.write_text(orig_tracked, encoding="utf-8")
        _git(repo, "add", "src/my  module.py")
        _git(repo, "commit", "-m", "add tracked file with two spaces")

        base_f = _write_json(self.tmp / "b_r203.json", _eval_doc({"t1": "pass", "t2": "pass"}), mtime=1796900000)
        capture_test(store, state_dir=state_dir, results=base_f, repo_root=repo, allow_home_config=False)

        # Create an untracked file with two consecutive spaces AND modify the tracked file with two spaces
        untracked_two = repo / "two  spaces.txt"
        untracked_two.write_text("still here\n", encoding="utf-8")
        untracked_one = repo / "two spaces.txt"
        untracked_one.write_text("distinct single-space file\n", encoding="utf-8")
        spaced_tracked.write_text("def f():\n    return 999\n", encoding="utf-8")

        reg_f = _write_json(self.tmp / "r_r203.json", _eval_doc({"t1": "fail", "t2": "pass"}), mtime=1796900100)
        reg = capture_test(store, state_dir=state_dir, results=reg_f, repo_root=repo, allow_home_config=False)
        dirty_paths = [d["path"] for d in reg["journal"]["dirty_files"]]
        self.assertIn("two  spaces.txt", dirty_paths)
        self.assertIn("two spaces.txt", dirty_paths)
        self.assertIn("src/my  module.py", dirty_paths)

        # Deleting ONLY single-space file and reverting tracked file leaves "two  spaces.txt" -> MUST be ambiguous!
        untracked_one.unlink()
        spaced_tracked.write_text(orig_tracked, encoding="utf-8")
        amb = capture_revert(store, state_dir=state_dir, repo_root=repo, if_reverted=True, allow_home_config=False)
        self.assertEqual(amb["status"], "ambiguous")
        self.assertEqual([u["path"] for u in amb["details"]["unreverted"]], ["two  spaces.txt"])

        # Even after deleting "two  spaces.txt", retrospective finalization MUST refuse silent
        # whitespace collapse of 'src/my  module.py' / 'two  spaces.txt' rather than corrupting file names!
        untracked_two.unlink()
        with self.assertRaises(SimError) as ctx:
            capture_revert(store, state_dir=state_dir, repo_root=repo, if_reverted=True, allow_home_config=False)
        self.assertIn("whitespace", str(ctx.exception).lower())

        # Verify inaccessible untracked file NEVER verifies as reverted (must return ambiguous!)
        with mock.patch(
            "wisemem_agent.autocapture._hash_worktree_file",
            return_value=(False, None, "inaccessible"),
        ):
            amb_inacc = capture_revert(store, state_dir=state_dir, repo_root=repo, if_reverted=True, allow_home_config=False)
        self.assertEqual(amb_inacc["status"], "ambiguous")
        self.assertIn(
            "untracked_file_inaccessible",
            [u["reason"] for u in amb_inacc["details"]["unreverted"]],
        )

    def test_r2_04_evolve_results_lock_three_contenders_no_unlink_race(self) -> None:
        import threading
        import time

        store = self.tmp / "store-r204"
        base_f = _write_json(self.tmp / "b_r204.json", _eval_doc({"t1": "fail", "t2": "pass"}), mtime=1796900000)
        shared_res = self.tmp / "shared-r204.eval.json"
        lock_file = self.tmp / f".{shared_res.name}.wisemem-evolve.lock"
        started_marker = self.tmp / "w1-started.flag"
        release_marker = self.tmp / "w1-release.flag"

        gated_writer = "\n".join([
            "import pathlib, sys, time",
            "pathlib.Path(sys.argv[3]).write_text('started', encoding='utf-8')",
            "deadline = time.time() + 10.0",
            "while not pathlib.Path(sys.argv[4]).exists() and time.time() < deadline:",
            "    time.sleep(0.01)",
            "pathlib.Path(sys.argv[1]).write_text(sys.argv[2], encoding='utf-8')",
        ])

        w1_result: list[dict] = []
        w1_err: list[Exception] = []

        def _worker1() -> None:
            try:
                w1_result.append(
                    evolve_step(
                        store,
                        problem="lock-race-3",
                        what="Worker 1",
                        files=["src/a.py"],
                        predicted=["t1"],
                        baseline=base_f,
                        results_path=shared_res,
                        eval_argv=[
                            sys.executable, "-c", gated_writer,
                            str(shared_res),
                            json.dumps(_eval_doc({"t1": "pass", "t2": "pass"})),
                            str(started_marker),
                            str(release_marker),
                        ],
                        allow_home_config=False,
                    )
                )
            except Exception as exc:
                w1_err.append(exc)

        t1 = threading.Thread(target=_worker1)
        t1.start()
        try:
            for _ in range(200):
                if started_marker.exists():
                    break
                time.sleep(0.01)
            self.assertTrue(started_marker.exists())
            self.assertTrue(lock_file.exists())
            lock_ino_before = lock_file.stat().st_ino

            # Contender 2 fails with locked error AND MUST NOT unlink Worker 1's lockfile!
            with self.assertRaises(SimError) as ctx2:
                evolve_step(
                    store,
                    problem="lock-race-3",
                    what="Worker 2",
                    files=["src/a.py"],
                    predicted=["t1"],
                    baseline=base_f,
                    results_path=shared_res,
                    eval_argv=[sys.executable, "-c", "pass"],
                    allow_home_config=False,
                )
            self.assertIn("locked", str(ctx2.exception).lower())
            self.assertTrue(lock_file.exists())
            self.assertEqual(lock_file.stat().st_ino, lock_ino_before)

            # Contender 3 ALSO sees the original lockfile and fails with locked error!
            with self.assertRaises(SimError) as ctx3:
                evolve_step(
                    store,
                    problem="lock-race-3",
                    what="Worker 3",
                    files=["src/a.py"],
                    predicted=["t1"],
                    baseline=base_f,
                    results_path=shared_res,
                    eval_argv=[sys.executable, "-c", "pass"],
                    allow_home_config=False,
                )
            self.assertIn("locked", str(ctx3.exception).lower())
            self.assertTrue(lock_file.exists())
            self.assertEqual(lock_file.stat().st_ino, lock_ino_before)
        finally:
            release_marker.write_text("go", encoding="utf-8")
            t1.join(timeout=15.0)

        self.assertEqual(w1_err, [])
        self.assertEqual(len(w1_result), 1)
        self.assertEqual(w1_result[0]["status"], "kept")
        self.assertEqual(len(load_attempts(store)), 1)
        self.assertFalse(lock_file.exists())

    def test_r2_05_ignore_dirty_api_and_cli_allow_exact_revert_with_custom_report(self) -> None:
        repo = self.tmp / "repo-r205"
        _init_git_repo(repo)
        store = repo / "sim-log"
        state_dir = repo / ".wisemem-state"
        orig_app = (repo / "src" / "app.py").read_text(encoding="utf-8")

        base_f = _write_json(self.tmp / "b_r205.json", _eval_doc({"t1": "pass", "t2": "pass"}), mtime=1796900000)
        capture_test(store, state_dir=state_dir, results=base_f, repo_root=repo, allow_home_config=False)

        # Simulate reporter publishing custom report inside repo while passing a separate private snapshot
        (repo / "src" / "app.py").write_text("def add(a, b):\n    return -42\n", encoding="utf-8")
        published_report = repo / "reports" / "custom-vitest.eval.json"
        published_report.parent.mkdir(parents=True)
        _write_json(published_report, _eval_doc({"t1": "fail", "t2": "pass"}), mtime=1796900100)
        private_snap = _write_json(self.tmp / "priv_r205.eval.json", _eval_doc({"t1": "fail", "t2": "pass"}), mtime=1796900100)

        rc, out, err = self._run_cli([
            "--store", str(store), "capture-test",
            "--state-dir", str(state_dir),
            "--repo-root", str(repo),
            "--results", str(private_snap),
            "--ignore-dirty", str(published_report),
            "--no-home-config", "--output", "json",
        ])
        self.assertEqual(rc, 0, err)
        reg = json.loads(out)
        self.assertEqual(reg["status"], "pending_regression")
        self.assertEqual([d["path"] for d in reg["journal"]["dirty_files"]], ["src/app.py"])

        # Revert ONLY src/app.py while leaving published_report untouched inside the repo -> MUST finalize!
        (repo / "src" / "app.py").write_text(orig_app, encoding="utf-8")
        fin = capture_revert(store, state_dir=state_dir, repo_root=repo, if_reverted=True, allow_home_config=False)
        self.assertEqual(fin["status"], "finalized")

    def test_r2_06_same_second_runs_monotonic_seq_selects_genuinely_newest(self) -> None:
        from wisemem_agent import autocapture as ac_mod

        store = self.tmp / "store-r206"
        state_dir = self.tmp / "state-r206"
        base_f = _write_json(self.tmp / "b_r206.json", _eval_doc({"t1": "pass", "t2": "pass"}), mtime=1796900000)
        capture_test(store, state_dir=state_dir, results=base_f, allow_home_config=False)

        reg1_f = _write_json(self.tmp / "r1_r206.json", _eval_doc({"t1": "fail", "t2": "pass"}), mtime=1796900100)
        reg2_f = _write_json(self.tmp / "r2_r206.json", _eval_doc({"t1": "pass", "t2": "fail"}), mtime=1796900200)

        class _FakeUUID:
            def __init__(self, hex_val: str) -> None:
                self.hex = hex_val

        # Force identical second timestamp AND force Run 1 UUID > Run 2 UUID lexicographically!
        with (
            mock.patch.object(ac_mod, "utc", return_value="2026-12-29T12:00:00Z"),
            mock.patch.object(ac_mod.uuid, "uuid4", side_effect=[
                _FakeUUID("ffffffff000000000000000000000000"),
                _FakeUUID("11111111000000000000000000000000"),
                _FakeUUID("22222222000000000000000000000000"),
                _FakeUUID("33333333000000000000000000000000"),
                _FakeUUID("44444444000000000000000000000000"),
                _FakeUUID("00000001000000000000000000000000"),
                _FakeUUID("55555555000000000000000000000000"),
                _FakeUUID("66666666000000000000000000000000"),
                _FakeUUID("77777777000000000000000000000000"),
                _FakeUUID("88888888000000000000000000000000"),
            ]),
        ):
            r1 = capture_test(store, state_dir=state_dir, results=reg1_f, allow_home_config=False)
            r2 = capture_test(store, state_dir=state_dir, results=reg2_f, allow_home_config=False)

        self.assertGreater(r1["run_id"], r2["run_id"])
        self.assertEqual(r1["journal"]["created_at"], r2["journal"]["created_at"])
        self.assertEqual(r1["journal"]["seq"], 1)
        self.assertEqual(r2["journal"]["seq"], 2)

        # Status and default capture_revert MUST pick genuinely newer r2 (seq=2), NOT r1!
        st = capture_status(state_dir)
        self.assertEqual(st["latest_pending_run_id"], r2["run_id"])

        # Even if state.json lost latest_pending_run_id and runs index after a crash, seq=2 still wins!
        st_path = state_dir / "state.json"
        st_raw = json.loads(st_path.read_text(encoding="utf-8"))
        st_raw["latest_pending_run_id"] = None
        st_raw["runs"] = []
        st_path.write_text(json.dumps(st_raw, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(capture_status(state_dir)["latest_pending_run_id"], r2["run_id"])

        fin_latest = capture_revert(store, state_dir=state_dir, allow_home_config=False)
        self.assertEqual(fin_latest["status"], "finalized")
        self.assertEqual(fin_latest["run_id"], r2["run_id"])

        # Legacy same-second runs without seq STILL honor state['latest_pending_run_id']
        j1_path = state_dir / "runs" / f"{r1['run_id']}.json"
        j2_path = state_dir / "runs" / f"{r2['run_id']}.json"
        j1 = json.loads(j1_path.read_text(encoding="utf-8"))
        j2 = json.loads(j2_path.read_text(encoding="utf-8"))
        j1.pop("seq", None)
        j2.pop("seq", None)
        j1["status"] = "pending_regression"
        j2["status"] = "pending_regression"
        j1_path.write_text(json.dumps(j1, indent=2) + "\n", encoding="utf-8")
        j2_path.write_text(json.dumps(j2, indent=2) + "\n", encoding="utf-8")
        st_raw2 = json.loads(st_path.read_text(encoding="utf-8"))
        st_raw2["runs"] = [r1["run_id"], r2["run_id"]]
        st_raw2["latest_pending_run_id"] = r2["run_id"]
        st_path.write_text(json.dumps(st_raw2, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(capture_status(state_dir)["latest_pending_run_id"], r2["run_id"])

    def test_r2_08_malformed_xml_encoding_controlled_error_in_autocapture_and_evolve(self) -> None:
        bad_xmls = {
            "utf32": b'<?xml version="1.0" encoding="utf-32"?><testsuite><testcase classname="t" name="a"/></testsuite>\n',
            "shift_jis": b'<?xml version="1.0" encoding="shift_jis"?><testsuite><testcase classname="t" name="a"/></testsuite>\n',
            "bogus": b'<?xml version="1.0" encoding="bogus-enc"?><testsuite><testcase classname="t" name="a"/></testsuite>\n',
            "bz2": b'<?xml version="1.0" encoding="bz2"?><testsuite><testcase classname="t" name="a"/></testsuite>\n',
        }
        good_junit = self.tmp / "good_r208.xml"
        good_junit.write_text(_junit_xml([("t", "a", "fail")]), encoding="utf-8")

        for label, payload in bad_xmls.items():
            bad_path = self.tmp / f"bad_{label}.xml"
            bad_path.write_bytes(payload)

            # 1. autocapture ingestion raises controlled SimError (never LookupError/ValueError)
            with self.assertRaises(SimError, msg=f"autocapture failed to convert {label} to SimError"):
                _ingest_single_run(bad_path, fmt="junit")

            # 2. evolve_step baseline with unsupported encoding raises controlled SimError before predict()
            st_base = self.tmp / f"store-r208-base-{label}"
            with self.assertRaises(SimError, msg=f"evolve baseline failed to convert {label} to SimError"):
                evolve_step(
                    st_base,
                    problem="xml-enc",
                    what="Bad XML baseline",
                    files=["src/a.py"],
                    predicted=["t::a"],
                    baseline=bad_path,
                    fmt="junit",
                    eval_argv=[sys.executable, "-c", "pass", "{results}"],
                    allow_home_config=False,
                )
            self.assertEqual(load_attempts(st_base), [])

            # 3. evolve_step candidate results with unsupported encoding returns status="eval_error" cleanly!
            st_cand = self.tmp / f"store-r208-cand-{label}"
            res = evolve_step(
                st_cand,
                problem="xml-enc",
                what="Bad XML results",
                files=["src/a.py"],
                predicted=["t::a"],
                baseline=good_junit,
                fmt="junit",
                eval_argv=[
                    sys.executable, "-c",
                    "import pathlib, sys; pathlib.Path(sys.argv[1]).write_bytes(pathlib.Path(sys.argv[2]).read_bytes())",
                    "{results}",
                    str(bad_path),
                ],
                allow_home_config=False,
            )
            self.assertEqual(res["status"], "eval_error", f"expected eval_error for {label}")
            self.assertIsNone(load_attempts(st_cand)[0]["measured"])

    def test_r2_09_readme_json_schema_table_matches_exact_top_level_keys(self) -> None:
        import re

        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        store = self.tmp / "store-r209"
        state_dir = self.tmp / "state-r209"
        base_f = _write_json(self.tmp / "b_r209.json", _eval_doc({"t1": "fail", "t2": "pass"}), mtime=1796900000)

        ev_ctx = evolve_context(store, allow_home_config=False)
        ev_step = evolve_step(
            store,
            problem="schema-check",
            what="Check keys",
            files=["src/a.py"],
            predicted=["t1"],
            baseline=base_f,
            eval_argv=[
                sys.executable, "-c",
                "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text(sys.argv[2], encoding='utf-8')",
                "{results}",
                json.dumps(_eval_doc({"t1": "pass", "t2": "pass"})),
            ],
            allow_home_config=False,
        )
        cap_st = capture_status(state_dir)

        for schema_name, actual_obj in (
            ("sim.evolve_context.v1", ev_ctx),
            ("sim.evolve_step.v1", ev_step),
            ("sim.capture_state.v1", cap_st),
        ):
            line = next((ln for ln in readme.splitlines() if f"| `{schema_name}` |" in ln), "")
            self.assertTrue(line, f"README missing schema row for {schema_name}")
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            doc_keys = set(re.findall(r"`([A-Za-z0-9_]+)`", cells[2]))
            self.assertEqual(
                doc_keys,
                set(actual_obj.keys()),
                f"README keys mismatch for {schema_name}",
            )

    def test_r2_10_prune_incomplete_audit_warning_in_markdown_and_text(self) -> None:
        repo = self.tmp / "repo-r210"
        repo.mkdir()
        (repo / "CLAUDE.md").write_text("# Instructions\n" + ("A" * 512) + "\n", encoding="utf-8")

        # File-size cap excludes every file (files_audited == 0, files_skipped == 1)
        rep = audit_instructions(repo, max_file_bytes=64, allow_home_config=False)
        self.assertEqual(rep["totals"]["files_audited"], 0)
        self.assertEqual(rep["totals"]["files_skipped"], 1)
        self.assertTrue(rep["caps_hit"]["max_file_bytes"])

        cats = [item["category"] for item in rep["cleanup_plan"]]
        self.assertIn("incomplete_audit", cats)
        self.assertNotIn("clean", cats)

        md = format_prune_markdown(rep)
        txt = format_prune_text(rep)
        for rendered in (md, txt):
            self.assertIn("incomplete audit", rendered.lower())
            self.assertIn("max_file_bytes", rendered)
            self.assertIn("CLAUDE.md", rendered)
            self.assertIn("max_file_bytes_cap", rendered)
            self.assertNotIn("No heuristic instruction bloat", rendered)
        self.assertIn("Files skipped", md)
        self.assertIn("Skipped Files", md)

        # Also test files_audited == 0 with symlink_refused skip (caps_hit all False -> still incomplete!)
        sym_repo = self.tmp / "repo-r210-sym"
        sym_repo.mkdir()
        outside = self.tmp / "outside-r210.md"
        outside.write_text("# Outside\n", encoding="utf-8")
        os.symlink(outside, sym_repo / "CLAUDE.md")
        rep_sym = audit_instructions(sym_repo, allow_home_config=False)
        self.assertEqual(rep_sym["totals"]["files_audited"], 0)
        self.assertEqual(rep_sym["totals"]["files_skipped"], 1)
        self.assertIn("incomplete_audit", [i["category"] for i in rep_sym["cleanup_plan"]])
        self.assertIn("incomplete audit", format_prune_markdown(rep_sym).lower())
        self.assertIn("symlink_refused", format_prune_markdown(rep_sym))
        self.assertIn("incomplete audit", format_prune_text(rep_sym).lower())
        self.assertIn("symlink_refused", format_prune_text(rep_sym))

        # Mixed: 1 audited file + 1 skipped symlink MUST ALSO report incomplete_audit (never clean!)
        mixed_repo = self.tmp / "repo-r210-mixed"
        mixed_repo.mkdir()
        (mixed_repo / "AGENTS.md").write_text("# Clean rules\n- Run tests.\n", encoding="utf-8")
        os.symlink(outside, mixed_repo / "CLAUDE.md")
        rep_mix = audit_instructions(mixed_repo, allow_home_config=False)
        self.assertEqual(rep_mix["totals"]["files_audited"], 1)
        self.assertEqual(rep_mix["totals"]["files_skipped"], 1)
        mix_cats = [i["category"] for i in rep_mix["cleanup_plan"]]
        self.assertIn("incomplete_audit", mix_cats)
        self.assertNotIn("clean", mix_cats)
        self.assertIn("incomplete audit", format_prune_markdown(rep_mix).lower())

        # Journal scan must fail closed on EIO instead of silently skipping unindexed journals!
        store_eio = self.tmp / "store-eio"
        state_eio = self.tmp / "state-eio"
        b_eio = _write_json(self.tmp / "b_eio.json", _eval_doc({"t1": "pass"}), mtime=1796900000)
        r_eio = _write_json(self.tmp / "r_eio.json", _eval_doc({"t1": "fail"}), mtime=1796900100)
        capture_test(store_eio, state_dir=state_eio, results=b_eio, allow_home_config=False)
        reg_eio = capture_test(store_eio, state_dir=state_eio, results=r_eio, allow_home_config=False)
        # Drop run_id from state.json so _scan_run_journals discovers it on disk
        st_path = state_eio / "state.json"
        st_d = json.loads(st_path.read_text(encoding="utf-8"))
        st_d["runs"] = []
        st_path.write_text(json.dumps(st_d, indent=2) + "\n", encoding="utf-8")
        orig_lstat = os.lstat

        def flaky_lstat(path, *args, **kwargs):
            if str(path) == f"{reg_eio['run_id']}.json":
                raise OSError(5, "Input/output error")
            return orig_lstat(path, *args, **kwargs)

        with mock.patch("wisemem_agent.autocapture.os.lstat", side_effect=flaky_lstat):
            with self.assertRaises(SimError):
                capture_status(state_eio)

    def test_r5_indexed_journal_read_eio_and_divergent_dirty_files_validation(self) -> None:
        # 1. Indexed journal handle.read() EIO must wrap cleanly into SimError (never raw OSError)
        store = self.tmp / "store-r5"
        state = self.tmp / "state-r5"
        b = _write_json(self.tmp / "b_r5.json", _eval_doc({"t1": "pass"}), mtime=1796900000)
        r = _write_json(self.tmp / "r_r5.json", _eval_doc({"t1": "fail"}), mtime=1796900100)
        capture_test(store, state_dir=state, results=b, allow_home_config=False)
        reg = capture_test(store, state_dir=state, results=r, allow_home_config=False)
        run_id = reg["run_id"]

        orig_fdopen = os.fdopen

        class _FlakyHandle:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def __enter__(self) -> "_FlakyHandle":
                return self

            def __exit__(self, *args: Any) -> None:
                self._inner.close()

            def fileno(self) -> int:
                return self._inner.fileno()

            def read(self, n: int = -1) -> bytes:
                raise OSError(5, "Input/output error")

        # Keep run_id indexed in state.json; inject EIO on reading the indexed run journal
        calls = {"count": 0}

        def flaky_fdopen(fd: int, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
            inner = orig_fdopen(fd, mode, *args, **kwargs)
            # First read in capture_status is state.json; second is the indexed run journal
            calls["count"] += 1
            if calls["count"] == 2:
                return _FlakyHandle(inner)
            return inner

        with mock.patch("wisemem_agent.autocapture.os.fdopen", side_effect=flaky_fdopen):
            with self.assertRaises(SimError):
                capture_status(state)

        # 2. Divergent journal files vs dirty_files (invalid/whitespace-collapsing dirty path)
        # MUST raise SimError BEFORE any write or predict(), both with and without retrospective_intent!
        j_path = state / "runs" / f"{run_id}.json"
        orig_j = json.loads(j_path.read_text(encoding="utf-8"))
        for raw, files_val, dirty_val, use_if_reverted in (
            ("  ", ["ok.py"], [{"path": "  "}, {"path": "ok.py"}], False),
            ("a  b.py", ["a b.py"], [{"path": "a  b.py"}], False),
            ("mismatch", ["a.py"], [{"path": "b.py"}], False),
            ("empty_dirty", ["ok.py"], [], False),
            ("null_dirty", ["ok.py"], None, False),
            ("empty_files", [], [{"path": "ok.py"}], False),
            ("null_files", None, [{"path": "ok.py"}], False),
            ("int_dirty_if_reverted", ["ok.py"], 1, True),
            ("int_files_if_reverted", 1, [{"path": "ok.py"}], True),
        ):
            for with_intent in (False, True):
                j_mod = dict(orig_j)
                j_mod["files"] = files_val
                j_mod["dirty_files"] = dirty_val
                if with_intent:
                    j_mod["retrospective_intent"] = {
                        "run_id": run_id,
                        "problem": "auto-captured-regression",
                        "what": "Reverted candidate change",
                        "files": files_val if isinstance(files_val, list) else ["ok.py"],
                        "predicted": ["t1"],
                        "created_at": "2026-12-10T15:00:00Z",
                    }
                else:
                    j_mod.pop("retrospective_intent", None)
                j_path.write_text(json.dumps(j_mod, indent=2) + "\n", encoding="utf-8")
                with mock.patch("wisemem_agent.autocapture.predict") as mock_predict:
                    with self.assertRaises(SimError, msg=f"failed to reject raw={raw!r} intent={with_intent}"):
                        capture_revert(
                            store,
                            state_dir=state,
                            run_id=run_id,
                            if_reverted=use_if_reverted,
                            allow_home_config=False,
                        )
                    mock_predict.assert_not_called()
                # Also verify no retrospective_intent was written when it was absent
                after_j = json.loads(j_path.read_text(encoding="utf-8"))
                self.assertEqual("retrospective_intent" in after_j, with_intent)


if __name__ == "__main__":
    unittest.main()
