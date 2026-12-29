"""End-to-end and unit tests for the standalone ``wisemem-pytest`` plugin."""

from __future__ import annotations

import importlib.metadata
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from wisemem.core import SimError
from wisemem.readers import EVAL_SCHEMA, _parse_eval_document_bytes, read_eval_json
from wisemem_pytest.plugin import (
    DEFAULT_OUTPUT_FILENAME,
    TRUST_ENV_VAR,
    WiseMemPytestPlugin,
    pytest_configure,
    write_eval_snapshot,
)


def _has_pytest11_entry_point() -> bool:
    eps = importlib.metadata.entry_points(group="pytest11")
    return any(ep.name == "wisemem" for ep in eps)


def _run_pytest_subprocess(
    cwd: Path,
    args: list[str],
    *,
    env_overrides: dict[str, str | None] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.pop(TRUST_ENV_VAR, None)
    env.pop("WISEMEM_PYTEST_OUTPUT", None)

    installed = _has_pytest11_entry_point()
    if not installed:
        repo_root = Path(__file__).resolve().parents[3]
        plugin_src = Path(__file__).resolve().parents[1] / "src"
        py_entries = [str(plugin_src), str(repo_root / "src")]
        existing_pp = env.get("PYTHONPATH", "")
        if existing_pp:
            py_entries.append(existing_pp)
        env["PYTHONPATH"] = os.pathsep.join(py_entries)

    if env_overrides:
        for key, val in env_overrides.items():
            if val is None:
                env.pop(key, None)
            else:
                env[key] = val

    cmd = [sys.executable, "-m", "pytest"]
    if not installed:
        cmd.extend(["-p", "wisemem_pytest.plugin"])
    cmd.extend(args)
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
    )


def test_import_is_side_effect_free(tmp_path: Path) -> None:
    env = dict(os.environ)
    env.pop(TRUST_ENV_VAR, None)
    if not _has_pytest11_entry_point():
        repo_root = Path(__file__).resolve().parents[3]
        plugin_src = Path(__file__).resolve().parents[1] / "src"
        env["PYTHONPATH"] = os.pathsep.join([str(plugin_src), str(repo_root / "src")])
    proc = subprocess.run(
        [sys.executable, "-c", "import wisemem_pytest, wisemem_pytest.plugin; print(wisemem_pytest.__version__)"],
        cwd=str(tmp_path),
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert proc.returncode == 0
    assert proc.stdout.strip() == "1.1.0"
    assert proc.stderr == ""
    assert list(tmp_path.iterdir()) == []


def test_untrusted_activation_writes_zero_files_cli_and_ini(tmp_path: Path) -> None:
    (tmp_path / "test_ok.py").write_text("def test_one():\n    assert 1 + 1 == 2\n", encoding="utf-8")
    out_file = tmp_path / "untrusted.eval.json"

    # 1) Explicit CLI --wisemem without WISEMEM_PYTEST_ENABLE=1 writes ZERO files.
    proc = _run_pytest_subprocess(tmp_path, ["--wisemem", "--wisemem-output", str(out_file)])
    assert proc.returncode == 0
    assert not out_file.exists()
    assert not (tmp_path / DEFAULT_OUTPUT_FILENAME).exists()
    assert TRUST_ENV_VAR in proc.stderr

    # 2) Untrusted repository pytest.ini with addopts = --wisemem writes ZERO files.
    (tmp_path / "pytest.ini").write_text(
        f"[pytest]\naddopts = --wisemem --wisemem-output {out_file.name}\n",
        encoding="utf-8",
    )
    proc_ini = _run_pytest_subprocess(tmp_path, [])
    assert proc_ini.returncode == 0
    assert not out_file.exists()
    assert not (tmp_path / DEFAULT_OUTPUT_FILENAME).exists()
    assert TRUST_ENV_VAR in proc_ini.stderr


def test_dormant_when_flags_omitted_even_with_trust_env(tmp_path: Path) -> None:
    (tmp_path / "test_ok.py").write_text("def test_one():\n    assert True\n", encoding="utf-8")
    proc = _run_pytest_subprocess(tmp_path, [], env_overrides={TRUST_ENV_VAR: "1"})
    assert proc.returncode == 0
    assert not (tmp_path / DEFAULT_OUTPUT_FILENAME).exists()
    assert "wisemem-pytest:" not in proc.stderr


def test_trusted_run_captures_all_phases_and_preserves_exit_code(tmp_path: Path) -> None:
    (tmp_path / "test_phases.py").write_text(
        """
import pytest


@pytest.fixture
def broken_setup():
    raise RuntimeError("boom in setup")


@pytest.fixture
def broken_teardown():
    yield "ok"
    raise RuntimeError("boom in teardown")


def test_pass():
    assert 2 + 2 == 4


def test_fail():
    assert 2 + 2 == 5


@pytest.mark.skip(reason="static skip")
def test_skip_mark():
    assert False


def test_skip_runtime():
    pytest.skip("runtime skip")


@pytest.mark.xfail(reason="expected bug")
def test_xfail_expected():
    assert False


@pytest.mark.xfail(run=False, reason="not executed")
def test_xfail_no_run():
    assert False


@pytest.mark.xfail(strict=True, reason="strict xpass must fail")
def test_xpass_strict():
    assert True


@pytest.mark.xfail(strict=False, reason="non-strict xpass passes")
def test_xpass_nonstrict():
    assert True


def test_setup_error(broken_setup):
    assert True


def test_teardown_error(broken_teardown):
    # Call phase passes, teardown fails -> MUST be classified as fail!
    assert broken_teardown == "ok"
""".lstrip(),
        encoding="utf-8",
    )
    out_file = tmp_path / "phases.eval.json"
    proc = _run_pytest_subprocess(
        tmp_path,
        [
            "--wisemem",
            "--wisemem-output",
            str(out_file),
            "--wisemem-benchmark",
            "phase-suite",
            "--wisemem-candidate-ref",
            "abc1234",
        ],
        env_overrides={TRUST_ENV_VAR: "1"},
    )
    # Failing tests MUST still return exit code 1 (never altered by plugin).
    assert proc.returncode == 1
    assert out_file.is_file()

    raw = out_file.read_bytes()
    parsed = _parse_eval_document_bytes(raw, name=out_file.name, file_mtime=out_file.stat().st_mtime)
    doc = json.loads(raw.decode("utf-8"))

    assert doc["schema"] == EVAL_SCHEMA
    assert doc["evaluator_id"] == "pytest"
    assert doc["benchmark_id"] == "phase-suite"
    assert doc["candidate_ref"] == "abc1234"
    assert "pytest_version" in doc["instrument"]
    assert "python_version" in doc["instrument"]
    assert parsed["evaluator"] == "pytest"
    assert parsed["benchmark"] == "phase-suite"
    assert parsed["revision"] == "abc1234"
    assert parsed["time"][1] == "document"

    assert doc["cases"] == {
        "test_phases.py::test_pass": "pass",
        "test_phases.py::test_fail": "fail",
        "test_phases.py::test_skip_mark": "skip",
        "test_phases.py::test_skip_runtime": "skip",
        "test_phases.py::test_xfail_expected": "skip",
        "test_phases.py::test_xfail_no_run": "skip",
        "test_phases.py::test_xpass_strict": "fail",
        "test_phases.py::test_xpass_nonstrict": "pass",
        "test_phases.py::test_setup_error": "fail",
        "test_phases.py::test_teardown_error": "fail",
    }


def test_passing_runs_exit_zero_and_compare_via_read_eval_json(tmp_path: Path) -> None:
    test_file = tmp_path / "test_calc.py"
    test_file.write_text(
        "def test_add():\n    assert 1 + 1 == 2\n\ndef test_sub():\n    assert 2 - 1 == 0\n",
        encoding="utf-8",
    )
    baseline = tmp_path / "baseline.eval.json"
    proc_base = _run_pytest_subprocess(
        tmp_path,
        ["--wisemem-output", str(baseline)],
        env_overrides={TRUST_ENV_VAR: "1"},
    )
    assert proc_base.returncode == 1
    assert baseline.is_file()

    # Fix test_sub -> passing run must exit 0.
    test_file.write_text(
        "def test_add():\n    assert 1 + 1 == 2\n\ndef test_sub():\n    assert 2 - 1 == 1\n",
        encoding="utf-8",
    )
    results = tmp_path / "results.eval.json"
    proc_res = _run_pytest_subprocess(
        tmp_path,
        ["--wisemem-output", str(results)],
        env_overrides={TRUST_ENV_VAR: "1"},
    )
    assert proc_res.returncode == 0
    assert results.is_file()

    reading = read_eval_json(results, baseline)
    assert reading["before"] == {"test_calc.py::test_add": "pass", "test_calc.py::test_sub": "fail"}
    assert reading["after"] == {"test_calc.py::test_add": "pass", "test_calc.py::test_sub": "pass"}
    assert reading["regressed"] == []


def test_collection_error_refuses_partial_snapshot(tmp_path: Path) -> None:
    (tmp_path / "test_good.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    (tmp_path / "test_broken.py").write_text("def test_bad(:\n    pass\n", encoding="utf-8")

    out_normal = tmp_path / "broken_normal.eval.json"
    proc = _run_pytest_subprocess(
        tmp_path,
        ["--wisemem-output", str(out_normal)],
        env_overrides={TRUST_ENV_VAR: "1"},
    )
    assert proc.returncode == 2
    assert not out_normal.exists()
    assert "incomplete" in proc.stderr.lower()

    # Even with --continue-on-collection-errors (where good tests still run), collection error MUST refuse!
    out_cont = tmp_path / "broken_cont.eval.json"
    proc_cont = _run_pytest_subprocess(
        tmp_path,
        ["--continue-on-collection-errors", "--wisemem-output", str(out_cont)],
        env_overrides={TRUST_ENV_VAR: "1"},
    )
    assert proc_cont.returncode == 1
    assert not out_cont.exists()
    assert "collection error" in proc_cont.stderr.lower()


def test_interrupted_and_truncated_runs_refuse_partial_snapshot(tmp_path: Path) -> None:
    # 1) -x stops after first failure -> second collected test never executes -> MUST refuse.
    (tmp_path / "test_trunc.py").write_text(
        "def test_first():\n    assert False\n\ndef test_second():\n    assert True\n",
        encoding="utf-8",
    )
    out_x = tmp_path / "trunc.eval.json"
    proc_x = _run_pytest_subprocess(
        tmp_path,
        ["-x", "--wisemem-output", str(out_x)],
        env_overrides={TRUST_ENV_VAR: "1"},
    )
    assert proc_x.returncode == 1
    assert not out_x.exists()
    assert "never executed" in proc_x.stderr.lower()

    # 2) pytest.exit() mid-session -> exitstatus 2 -> MUST refuse.
    exit_dir = tmp_path / "exit_case"
    exit_dir.mkdir()
    (exit_dir / "test_abort.py").write_text(
        "import pytest\n\ndef test_abort():\n    pytest.exit('user abort')\n",
        encoding="utf-8",
    )
    out_exit = exit_dir / "abort.eval.json"
    proc_exit = _run_pytest_subprocess(
        exit_dir,
        ["--wisemem-output", str(out_exit)],
        env_overrides={TRUST_ENV_VAR: "1"},
    )
    assert proc_exit.returncode == 2
    assert not out_exit.exists()
    assert "incomplete" in proc_exit.stderr.lower()

    # 3) --collect-only -> MUST refuse.
    out_collect = tmp_path / "collect.eval.json"
    proc_collect = _run_pytest_subprocess(
        tmp_path,
        ["--collect-only", "--wisemem-output", str(out_collect)],
        env_overrides={TRUST_ENV_VAR: "1"},
    )
    assert proc_collect.returncode == 0
    assert not out_collect.exists()


def test_duplicate_collected_nodeid_collision_refused(tmp_path: Path) -> None:
    (tmp_path / "test_dup.py").write_text("def test_one():\n    assert True\n", encoding="utf-8")
    (tmp_path / "conftest.py").write_text(
        "def pytest_collection_modifyitems(items):\n"
        "    if items:\n"
        "        items.append(items[0])\n",
        encoding="utf-8",
    )
    out_file = tmp_path / "dup.eval.json"
    proc = _run_pytest_subprocess(
        tmp_path,
        ["--wisemem-output", str(out_file)],
        env_overrides={TRUST_ENV_VAR: "1"},
    )
    assert proc.returncode == 0
    assert not out_file.exists()
    assert "duplicate collected nodeid" in proc.stderr.lower()


def test_rerun_attempts_aggregate_deterministically_with_share_detail(tmp_path: Path) -> None:
    plugin = WiseMemPytestPlugin(output_path=tmp_path / "rerun.eval.json")
    plugin.pytest_collection_finish(
        SimpleNamespace(
            items=[
                SimpleNamespace(nodeid="test_flaky.py::test_retry_fail_then_pass"),
                SimpleNamespace(nodeid="test_flaky.py::test_retry_all_pass"),
            ]
        )
    )

    def _rep(nodeid: str, when: str, outcome: str) -> SimpleNamespace:
        return SimpleNamespace(
            nodeid=nodeid,
            when=when,
            outcome=outcome,
            passed=(outcome == "passed"),
            failed=(outcome == "failed"),
            skipped=(outcome == "skipped"),
        )

    # Attempt 1: fail (rerun), Attempt 2: pass -> status "fail", detail "1/2"
    nid_flaky = "test_flaky.py::test_retry_fail_then_pass"
    plugin.pytest_runtest_logreport(_rep(nid_flaky, "setup", "passed"))
    plugin.pytest_runtest_logreport(_rep(nid_flaky, "call", "rerun"))
    plugin.pytest_runtest_logreport(_rep(nid_flaky, "teardown", "passed"))
    plugin.pytest_runtest_logreport(_rep(nid_flaky, "setup", "passed"))
    plugin.pytest_runtest_logreport(_rep(nid_flaky, "call", "passed"))
    plugin.pytest_runtest_logreport(_rep(nid_flaky, "teardown", "passed"))

    # Two passing attempts -> status "pass", detail "2/2"
    nid_stable = "test_flaky.py::test_retry_all_pass"
    for _ in range(2):
        plugin.pytest_runtest_logreport(_rep(nid_stable, "setup", "passed"))
        plugin.pytest_runtest_logreport(_rep(nid_stable, "call", "passed"))
        plugin.pytest_runtest_logreport(_rep(nid_stable, "teardown", "passed"))

    doc = plugin.build_document(exitstatus=0)
    assert doc["cases"][nid_flaky] == "fail"
    assert doc["detail"][nid_flaky] == "1/2"
    assert doc["cases"][nid_stable] == "pass"
    assert doc["detail"][nid_stable] == "2/2"

    written = write_eval_snapshot(tmp_path / "rerun.eval.json", doc)
    raw = written.read_bytes()
    parsed = _parse_eval_document_bytes(raw, name=written.name, file_mtime=written.stat().st_mtime)
    assert parsed["detail"] == {nid_flaky: "1/2", nid_stable: "2/2"}


def test_invalid_case_name_refused(tmp_path: Path) -> None:
    plugin = WiseMemPytestPlugin(output_path=tmp_path / "badname.eval.json")
    long_nid = "test_a.py::" + ("x" * 305)
    plugin.pytest_collection_finish(SimpleNamespace(items=[SimpleNamespace(nodeid=long_nid)]))
    for when in ("setup", "call", "teardown"):
        plugin.pytest_runtest_logreport(
            SimpleNamespace(
                nodeid=long_nid,
                when=when,
                outcome="passed",
                passed=True,
                failed=False,
                skipped=False,
            )
        )
    with pytest.raises(SimError, match="not a case name"):
        plugin.build_document(exitstatus=0)


def test_output_guard_blocks_sim_log_and_symlink_targets(tmp_path: Path) -> None:
    sim_log = tmp_path / "sim-log"
    sim_log.mkdir()
    sample_doc = {
        "schema": EVAL_SCHEMA,
        "evaluator_id": "pytest",
        "benchmark_id": "suite",
        "measured_at": "2026-12-29T10:00:00Z",
        "cases": {"test_a.py::test_ok": "pass"},
        "instrument": {"pytest_version": "8.0.0", "python_version": "3.13.0"},
        "stated_by_author": ["benchmark"],
    }

    with pytest.raises(SimError, match="sim-log"):
        write_eval_snapshot(sim_log / "out.eval.json", sample_doc)

    # Also test symlink destination refusal.
    victim = tmp_path / "victim.json"
    victim.write_text("original", encoding="utf-8")
    link = tmp_path / "link.eval.json"
    link.symlink_to(victim)

    with pytest.raises(SimError, match="symbolic link"):
        write_eval_snapshot(link, sample_doc)
    assert victim.read_text(encoding="utf-8") == "original"


def test_optional_auto_capture_off_by_default_and_fail_open(tmp_path: Path) -> None:
    (tmp_path / "test_cap.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")

    # Provide a fake wisemem_agent.autocapture package in a stub dir prepended to PYTHONPATH.
    stub_pkg = tmp_path / "stub_src" / "wisemem_agent"
    stub_pkg.mkdir(parents=True)
    marker = tmp_path / "captured.json"
    (stub_pkg / "__init__.py").write_text("", encoding="utf-8")
    (stub_pkg / "autocapture.py").write_text(
        "import json, os, stat\n"
        "from pathlib import Path\n\n"
        "def capture_test(store, *, results, fmt='eval-json', benchmark=''):\n"
        "    if os.environ.get('STUB_CAPTURE_FAIL') == '1':\n"
        "        raise RuntimeError('capture boom')\n"
        "    res_path = Path(results)\n"
        "    parent_mode = stat.S_IMODE(res_path.parent.stat().st_mode)\n"
        "    st = res_path.stat()\n"
        f"    Path({str(marker)!r}).write_text(json.dumps({{'store': str(store), 'results': str(res_path), 'results_bytes': res_path.read_text(encoding='utf-8'), 'mtime_ns': st.st_mtime_ns, 'parent_mode': parent_mode, 'parent_dir': str(res_path.parent), 'fmt': fmt, 'benchmark': benchmark}}), encoding='utf-8')\n",
        encoding="utf-8",
    )

    out_no_cap = tmp_path / "no_cap.eval.json"
    stub_entries = [str(tmp_path / "stub_src")]
    existing_pp = os.environ.get("PYTHONPATH", "")
    if existing_pp:
        stub_entries.append(existing_pp)
    elif not _has_pytest11_entry_point():
        stub_entries.extend(
            [
                str(Path(__file__).resolve().parents[1] / "src"),
                str(Path(__file__).resolve().parents[3] / "src"),
            ]
        )
    stub_pp = os.pathsep.join(stub_entries)

    # 1) Without --wisemem-capture: capture_test is NOT invoked.
    proc1 = _run_pytest_subprocess(
        tmp_path,
        ["--wisemem-output", str(out_no_cap)],
        env_overrides={TRUST_ENV_VAR: "1", "PYTHONPATH": stub_pp},
    )
    assert proc1.returncode == 0
    assert out_no_cap.is_file()
    assert not marker.exists()

    # 2) With --wisemem-capture + WISEMEM_PYTEST_ENABLE=1: capture_test IS invoked.
    out_cap = tmp_path / "cap.eval.json"
    proc2 = _run_pytest_subprocess(
        tmp_path,
        [
            "--wisemem-output",
            str(out_cap),
            "--wisemem-capture",
            "--wisemem-store",
            str(tmp_path / "my-store"),
            "--wisemem-benchmark",
            "cap-bench",
        ],
        env_overrides={TRUST_ENV_VAR: "1", "PYTHONPATH": stub_pp},
    )
    assert proc2.returncode == 0
    assert out_cap.is_file()
    assert marker.is_file()
    payload = json.loads(marker.read_text(encoding="utf-8"))
    # P2-25: capture_test MUST receive an immutable per-run snapshot distinct from shared out_cap,
    # preserving exact bytes and mtime inside a private 0o700 temp directory cleaned up afterward.
    assert payload["results"] != str(out_cap)
    assert payload["results_bytes"] == out_cap.read_text(encoding="utf-8")
    assert payload["mtime_ns"] == out_cap.stat().st_mtime_ns
    assert payload["parent_mode"] == 0o700
    assert not Path(payload["parent_dir"]).exists()
    assert payload["store"] == str(tmp_path / "my-store")
    assert payload["fmt"] == "eval-json"
    assert payload["benchmark"] == "cap-bench"

    # 3) If capture_test raises, plugin fails open and NEVER alters pytest's exit code.
    out_fail_open = tmp_path / "fail_open.eval.json"
    proc3 = _run_pytest_subprocess(
        tmp_path,
        ["--wisemem-output", str(out_fail_open), "--wisemem-capture"],
        env_overrides={TRUST_ENV_VAR: "1", "PYTHONPATH": stub_pp, "STUB_CAPTURE_FAIL": "1"},
    )
    assert proc3.returncode == 0
    assert out_fail_open.is_file()
    assert "fail-open" in proc3.stderr.lower()


def test_real_autocapture_integration_when_available(tmp_path: Path) -> None:
    """Verify end-to-end compatibility with real ``wisemem_agent.autocapture.capture_test``."""

    try:
        from wisemem_agent.autocapture import capture_status  # type: ignore[import-not-found]
    except ImportError:
        pytest.skip("wisemem_agent.autocapture not present in installed wisemem")

    test_file = tmp_path / "test_live_cap.py"
    test_file.write_text(
        "def test_alpha():\n    assert True\n\ndef test_beta():\n    assert True\n",
        encoding="utf-8",
    )
    store_dir = tmp_path / "sim-log"
    state_dir = tmp_path / "capture-state"
    snap1 = tmp_path / "run1.eval.json"

    proc1 = _run_pytest_subprocess(
        tmp_path,
        [
            "--wisemem-output",
            str(snap1),
            "--wisemem-capture",
            "--wisemem-store",
            str(store_dir),
            "--wisemem-state-dir",
            str(state_dir),
        ],
        env_overrides={TRUST_ENV_VAR: "1"},
    )
    assert proc1.returncode == 0
    assert snap1.is_file()
    st1 = capture_status(state_dir)
    assert st1["state_exists"] is True
    assert st1["baseline"] is not None
    assert st1["baseline"]["case_count"] == 2

    # Introduce a regression -> pytest exits 1 and autocapture stages a pending regression.
    test_file.write_text(
        "def test_alpha():\n    assert True\n\ndef test_beta():\n    assert False\n",
        encoding="utf-8",
    )
    snap2 = tmp_path / "run2.eval.json"
    proc2 = _run_pytest_subprocess(
        tmp_path,
        [
            "--wisemem-output",
            str(snap2),
            "--wisemem-capture",
            "--wisemem-store",
            str(store_dir),
            "--wisemem-state-dir",
            str(state_dir),
        ],
        env_overrides={TRUST_ENV_VAR: "1"},
    )
    assert proc2.returncode == 1
    assert snap2.is_file()
    st2 = capture_status(state_dir)
    assert st2["counts"]["pending_runs"] == 1
    assert st2["pending_runs"][0]["regressed"] == ["test_live_cap.py::test_beta"]


def test_default_output_path_lives_inside_private_wisemem_state_and_refuses_symlinks(tmp_path: Path) -> None:
    """P2-17: default snapshot is .wisemem-state/latest-pytest.eval.json with 0o700 parent outside repo root."""

    assert DEFAULT_OUTPUT_FILENAME == ".wisemem-state/latest-pytest.eval.json"
    (tmp_path / "test_def.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")

    proc = _run_pytest_subprocess(
        tmp_path,
        ["--wisemem"],
        env_overrides={TRUST_ENV_VAR: "1"},
    )
    assert proc.returncode == 0
    default_out = tmp_path / DEFAULT_OUTPUT_FILENAME
    assert default_out.is_file()
    assert not (tmp_path / ".wisemem-pytest.eval.json").exists()
    assert stat.S_IMODE((tmp_path / ".wisemem-state").stat().st_mode) == 0o700
    doc = json.loads(default_out.read_text(encoding="utf-8"))
    assert doc["cases"] == {"test_def.py::test_ok": "pass"}

    # Refuses when .wisemem-state is a symlink.
    sym_dir = tmp_path / "sym_repo"
    sym_dir.mkdir()
    real_target = tmp_path / "real_target"
    real_target.mkdir()
    (sym_dir / ".wisemem-state").symlink_to(real_target)
    (sym_dir / "test_s.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")

    proc_sym = _run_pytest_subprocess(
        sym_dir,
        ["--wisemem"],
        env_overrides={TRUST_ENV_VAR: "1"},
    )
    assert proc_sym.returncode == 0
    assert not (real_target / "latest-pytest.eval.json").exists()
    assert "symbolic link" in proc_sym.stderr.lower()

    # Refuses when an ancestor of the default parent is a symlink.
    anc_real = tmp_path / "anc_real"
    anc_real.mkdir()
    anc_link = tmp_path / "anc_link"
    anc_link.symlink_to(anc_real)
    sample_doc = {
        "schema": EVAL_SCHEMA,
        "evaluator_id": "pytest",
        "benchmark_id": "suite",
        "measured_at": "2026-12-29T10:00:00Z",
        "cases": {"test_a.py::test_ok": "pass"},
        "instrument": {"pytest_version": "8.0.0", "python_version": "3.13.0"},
        "stated_by_author": ["benchmark"],
    }
    with pytest.raises(SimError, match="symbolic link"):
        write_eval_snapshot(
            anc_link / ".wisemem-state" / "latest-pytest.eval.json",
            sample_doc,
            create_parent=True,
        )
    assert not (anc_real / ".wisemem-state").exists()


def test_xdist_distributed_runs_refused_and_workers_skipped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """P2-25: xdist workers stay silent and xdist controllers cleanly refuse to emit partial snapshots."""

    monkeypatch.setenv(TRUST_ENV_VAR, "1")

    class _FakePM:
        def __init__(self, *, has_dsession: bool = False) -> None:
            self._has_dsession = has_dsession
            self.registered: list[tuple[object, str | None]] = []

        def hasplugin(self, name: str) -> bool:
            return name == "dsession" and self._has_dsession

        def register(self, plugin: object, name: str | None = None) -> None:
            self.registered.append((plugin, name))

    def _make_config(*, worker: bool = False, has_dsession: bool = False, numprocesses: object = None) -> SimpleNamespace:
        opts = {
            "wisemem": True,
            "wisemem_output": str(tmp_path / "xdist.eval.json"),
            "wisemem_capture": False,
            "wisemem_benchmark": "suite",
            "wisemem_candidate_ref": "",
            "wisemem_store": str(tmp_path / "sim-log"),
            "wisemem_state_dir": str(tmp_path / ".wisemem-state"),
        }
        cfg = SimpleNamespace(
            rootpath=tmp_path,
            option=SimpleNamespace(collectonly=False, numprocesses=numprocesses, tx=None),
            pluginmanager=_FakePM(has_dsession=has_dsession),
            getoption=lambda key, default=None: opts.get(key, default),
        )
        if worker:
            cfg.workerinput = {"workerid": "gw0"}
        return cfg

    # 1) Worker node skips silently without registering or warning.
    worker_cfg = _make_config(worker=True, numprocesses=2)
    pytest_configure(worker_cfg)
    assert worker_cfg.pluginmanager.registered == []
    assert capsys.readouterr().err == ""

    # 2) Controller with active numprocesses (int, "auto", "logical") or dsession refuses with clear warning.
    for case in (
        {"has_dsession": True, "numprocesses": None},
        {"has_dsession": False, "numprocesses": 2},
        {"has_dsession": False, "numprocesses": "auto"},
        {"has_dsession": False, "numprocesses": "logical"},
    ):
        ctrl_cfg = _make_config(**case)
        pytest_configure(ctrl_cfg)
        assert ctrl_cfg.pluginmanager.registered == []
        err = capsys.readouterr().err
        assert "pytest-xdist" in err
        assert "junit xml" in err.lower()
        assert not (tmp_path / "xdist.eval.json").exists()

    # 3) Late-registered dsession (detected at pytest_sessionfinish) also refuses without writing.
    late_out = tmp_path / "late-xdist.eval.json"
    late_cfg = _make_config(has_dsession=False, numprocesses=None)
    plugin = WiseMemPytestPlugin(output_path=late_out, config=late_cfg)
    plugin.pytest_runtest_logreport(
        SimpleNamespace(nodeid="test_a.py::test_1", when="setup", outcome="passed", passed=True, failed=False, skipped=False)
    )
    plugin.pytest_runtest_logreport(
        SimpleNamespace(nodeid="test_a.py::test_1", when="call", outcome="passed", passed=True, failed=False, skipped=False)
    )
    plugin.pytest_runtest_logreport(
        SimpleNamespace(nodeid="test_a.py::test_1", when="teardown", outcome="passed", passed=True, failed=False, skipped=False)
    )
    late_cfg.pluginmanager._has_dsession = True
    plugin.pytest_sessionfinish(SimpleNamespace(config=late_cfg), exitstatus=0)
    assert not late_out.exists()
    assert plugin.last_refusal_reason is not None
    assert "pytest-xdist" in plugin.last_refusal_reason
    assert "pytest-xdist" in capsys.readouterr().err

    # 4) numprocesses=0 ("-n 0", in-process non-distributed) is NOT blocked.
    inproc_cfg = _make_config(has_dsession=False, numprocesses=0)
    pytest_configure(inproc_cfg)
    assert len(inproc_cfg.pluginmanager.registered) == 1
    assert capsys.readouterr().err == ""


def test_per_run_immutable_snapshot_isolated_from_shared_output_overwrite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2-25: overwriting shared output_path cannot alter the immutable snapshot passed to autocapture."""

    monkeypatch.setenv(TRUST_ENV_VAR, "1")
    shared_out = tmp_path / "shared.eval.json"
    observed: dict[str, object] = {}

    def _fake_invoke_autocapture(**kwargs: object) -> None:
        cap_path = Path(str(kwargs["output_path"]))
        # Simulate a concurrent pytest run overwriting the shared output filename!
        shared_out.write_text('{"overwritten": true}\n', encoding="utf-8")
        observed["path"] = cap_path
        observed["parent"] = cap_path.parent
        observed["bytes"] = cap_path.read_bytes()
        observed["parent_mode"] = stat.S_IMODE(cap_path.parent.stat().st_mode)

    monkeypatch.setattr("wisemem_pytest.plugin._invoke_autocapture", _fake_invoke_autocapture)

    plugin = WiseMemPytestPlugin(
        output_path=shared_out,
        auto_capture=True,
        store_path=tmp_path / "sim-log",
        state_dir=tmp_path / ".wisemem-state",
    )
    plugin.pytest_collection_finish(SimpleNamespace(items=[SimpleNamespace(nodeid="test_iso.py::test_ok")]))
    for when in ("setup", "call", "teardown"):
        plugin.pytest_runtest_logreport(
            SimpleNamespace(nodeid="test_iso.py::test_ok", when=when, outcome="passed", passed=True, failed=False, skipped=False)
        )

    plugin.pytest_sessionfinish(SimpleNamespace(), exitstatus=0)

    assert observed["path"] != shared_out
    assert observed["parent_mode"] == 0o700
    assert json.loads(bytes(observed["bytes"]).decode("utf-8"))["cases"] == {"test_iso.py::test_ok": "pass"}
    # Private temp dir MUST be cleaned up after _invoke_autocapture returns.
    assert not Path(str(observed["parent"])).exists()


def test_default_output_does_not_block_git_exact_revert_detection(tmp_path: Path) -> None:
    """P2-17 end-to-end: default .wisemem-state/latest-pytest.eval.json never blocks capture-revert --if-reverted."""

    try:
        from wisemem_agent.autocapture import _verify_exact_revert, capture_status  # type: ignore[import-not-found]
    except ImportError:
        pytest.skip("wisemem_agent.autocapture not present in installed wisemem")

    git_check = subprocess.run(["git", "--version"], capture_output=True, text=True)
    if git_check.returncode != 0:
        pytest.skip("git not available")

    repo = tmp_path / "git_repo"
    repo.mkdir()
    git_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")
    }
    git_env["GIT_CONFIG_NOSYSTEM"] = "1"
    git_env["GIT_CONFIG_GLOBAL"] = "/dev/null"

    def _git(*args: str) -> None:
        r = subprocess.run(
            ["git", *args],
            cwd=str(repo),
            env=git_env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert r.returncode == 0

    _git("init", "-b", "main")
    _git("config", "user.name", "WiseMem Test")
    _git("config", "user.email", "test@example.com")

    # Ignore standard Python/pytest caches, deliberately NOT ignoring .wisemem-state/
    # to prove autocapture itself excludes .wisemem-state/latest-pytest.eval.json!
    (repo / ".gitignore").write_text(".pytest_cache/\n__pycache__/\n", encoding="utf-8")
    test_file = repo / "test_revert.py"
    good_src = "def test_ok():\n    assert 1 + 1 == 2\n"
    bad_src = "def test_ok():\n    assert 1 + 1 == 3\n"
    test_file.write_text(good_src, encoding="utf-8")
    _git("add", ".gitignore", "test_revert.py")
    _git("commit", "-m", "initial passing test")

    # 1) Baseline run using default output (.wisemem-state/latest-pytest.eval.json) + --wisemem-capture
    p1 = _run_pytest_subprocess(
        repo,
        ["--wisemem", "--wisemem-capture"],
        env_overrides={TRUST_ENV_VAR: "1"},
    )
    assert p1.returncode == 0
    assert (repo / DEFAULT_OUTPUT_FILENAME).is_file()
    assert not (repo / ".wisemem-pytest.eval.json").exists()

    # 2) Regression run -> stages pending regression whose dirty_files must ONLY contain test_revert.py
    test_file.write_text(bad_src, encoding="utf-8")
    p2 = _run_pytest_subprocess(
        repo,
        ["--wisemem", "--wisemem-capture"],
        env_overrides={TRUST_ENV_VAR: "1"},
    )
    assert p2.returncode == 1
    st = capture_status(repo / ".wisemem-state")
    assert st["counts"]["pending_runs"] == 1
    run_id = st["pending_runs"][0]["run_id"]
    journal = json.loads((repo / ".wisemem-state" / "runs" / f"{run_id}.json").read_text(encoding="utf-8"))
    assert [d["path"] for d in journal["dirty_files"]] == ["test_revert.py"]

    # 3) Revert ONLY test_revert.py (leaving .wisemem-state/latest-pytest.eval.json in place!)
    test_file.write_text(good_src, encoding="utf-8")
    reverted_ok, reason, _details = _verify_exact_revert(
        repo,
        store=repo / "sim-log",
        state_dir=repo / ".wisemem-state",
        recorded_head_sha=journal["head_sha"],
        recorded_dirty_files=journal["dirty_files"],
    )
    assert reverted_ok is True, reason


def test_custom_output_inside_repo_does_not_block_git_exact_revert_detection(tmp_path: Path) -> None:
    """R2-05: custom --wisemem-output inside repo is passed via ignore_dirty and never blocks capture-revert --if-reverted."""

    try:
        from wisemem_agent.autocapture import capture_revert, capture_status  # type: ignore[import-not-found]
    except ImportError:
        pytest.skip("wisemem_agent.autocapture not present in installed wisemem")

    git_check = subprocess.run(["git", "--version"], capture_output=True, text=True)
    if git_check.returncode != 0:
        pytest.skip("git not available")

    repo = tmp_path / "git_repo_custom"
    repo.mkdir()
    git_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")
    }
    git_env["GIT_CONFIG_NOSYSTEM"] = "1"
    git_env["GIT_CONFIG_GLOBAL"] = "/dev/null"

    def _git(*args: str) -> None:
        r = subprocess.run(
            ["git", *args],
            cwd=str(repo),
            env=git_env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert r.returncode == 0

    _git("init", "-b", "main")
    _git("config", "user.name", "WiseMem Test")
    _git("config", "user.email", "test@example.com")

    (repo / ".gitignore").write_text(".pytest_cache/\n__pycache__/\n", encoding="utf-8")
    test_file = repo / "test_custom_revert.py"
    good_src = "def test_ok():\n    assert 2 + 2 == 4\n"
    bad_src = "def test_ok():\n    assert 2 + 2 == 5\n"
    test_file.write_text(good_src, encoding="utf-8")
    _git("add", ".gitignore", "test_custom_revert.py")
    _git("commit", "-m", "initial passing test")

    custom_report = repo / "reports" / "custom-pytest.eval.json"
    custom_report.parent.mkdir(parents=True)

    # 1) Baseline run writing custom report inside repo + --wisemem-capture
    p1 = _run_pytest_subprocess(
        repo,
        ["--wisemem-output", str(custom_report), "--wisemem-capture"],
        env_overrides={TRUST_ENV_VAR: "1"},
    )
    assert p1.returncode == 0
    assert custom_report.is_file()

    # 2) Regression run -> dirty_files must ONLY contain test_custom_revert.py, NOT reports/custom-pytest.eval.json!
    test_file.write_text(bad_src, encoding="utf-8")
    p2 = _run_pytest_subprocess(
        repo,
        ["--wisemem-output", str(custom_report), "--wisemem-capture"],
        env_overrides={TRUST_ENV_VAR: "1"},
    )
    assert p2.returncode == 1
    st = capture_status(repo / ".wisemem-state")
    assert st["counts"]["pending_runs"] == 1
    assert st["pending_runs"][0]["dirty_files"] == ["test_custom_revert.py"]

    # 3) Revert ONLY test_custom_revert.py while leaving custom_report untouched in repo -> capture_revert finalizes!
    test_file.write_text(good_src, encoding="utf-8")
    fin = capture_revert(
        repo / "sim-log",
        state_dir=repo / ".wisemem-state",
        repo_root=repo,
        if_reverted=True,
        allow_home_config=False,
    )
    assert fin["status"] == "finalized"
    assert custom_report.is_file()

