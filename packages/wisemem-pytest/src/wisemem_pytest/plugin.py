"""Wise Memory pytest plugin — strict ``sim.eval_result.v2`` snapshot capture.

Design & security invariants:
- **Zero side effects on import**: importing this module defines only pure
  constants, dataclasses, helpers, and pytest hook functions.
- **Trusted activation guard**: passing ``--wisemem``, ``--wisemem-output``, or
  ``--wisemem-capture`` (including via an untrusted repository's ``pytest.ini``
  ``addopts``) performs ZERO filesystem writes and ZERO autocapture calls unless
  ``WISEMEM_PYTEST_ENABLE=1`` is explicitly set in the environment.
- **Accurate phase aggregation**: tracks ``setup``, ``call``, and ``teardown``
  per ``nodeid`` so setup failures, teardown failures (even after a passing
  ``call``), strict ``XPASS`` failures, skips, and expected ``xfail`` skips are
  classified faithfully.
- **Incomplete-run refusal**: collection errors, internal errors, keyboard
  interrupts, non-(0, 1) exit codes, ``--collect-only``, duplicate collected
  ``nodeid`` collisions, or truncated runs (e.g. ``-x`` / ``--maxfail``) refuse
  to write a misleading partial snapshot.
- **Rerun aggregation**: if a single collected ``nodeid`` executes multiple
  attempts (e.g. via a rerun plugin), the outcome is marked ``"fail"`` if any
  attempt failed (else ``"pass"`` if any passed, else ``"skip"``) and ``detail``
  records the deterministic share ``"<pass_n>/<total_n>"``.
- **Atomic, symlink-safe writes outside ``sim-log/``**: validates the exact
  rendered JSON bytes against ``wisemem.readers._parse_eval_document_bytes``
  before atomically replacing the target via a private ``0o700`` staging
  directory and ``O_NOFOLLOW`` descriptors.
- **Fail-open exit preservation**: never alters pytest's exit status.
"""

from __future__ import annotations

import errno
import inspect
import json
import os
import platform
import shutil
import stat
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import pytest

from wisemem.core import (
    FAIL,
    PASS,
    SKIP,
    SimError,
    _open_dir_chain,
    case_name,
    identifier,
    short_text,
    utc,
)
from wisemem.readers import EVAL_SCHEMA, _parse_eval_document_bytes

TRUST_ENV_VAR = "WISEMEM_PYTEST_ENABLE"
OUTPUT_ENV_VAR = "WISEMEM_PYTEST_OUTPUT"
DEFAULT_STATE_DIR = ".wisemem-state"
DEFAULT_OUTPUT_BASENAME = "latest-pytest.eval.json"
DEFAULT_OUTPUT_FILENAME = f"{DEFAULT_STATE_DIR}/{DEFAULT_OUTPUT_BASENAME}"
DEFAULT_BENCHMARK_ID = "pytest-suite"
DEFAULT_STORE_DIR = "sim-log"
EVALUATOR_ID = "pytest"

_DIR_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_NOFOLLOW_TMP_FLAGS = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
_ALLOWED_EXIT_CODES = frozenset({0, 1})


def is_trusted_environment(env: Mapping[str, str] | None = None) -> bool:
    """Return True only when ``WISEMEM_PYTEST_ENABLE=1`` is explicitly set."""

    source = os.environ if env is None else env
    return source.get(TRUST_ENV_VAR) == "1"


def _is_inside_store(out_abs: Path, store_abs: Path | None) -> bool:
    """Reject writing snapshots inside any ``sim-log`` directory or the configured store."""

    parent_parts = out_abs.parent.parts
    if "sim-log" in parent_parts or out_abs.name == "sim-log":
        return True
    if store_abs is None:
        return False
    norm_out = Path(os.path.normpath(str(out_abs)))
    norm_store = Path(os.path.normpath(str(store_abs)))
    try:
        norm_out.relative_to(norm_store)
        return True
    except ValueError:
        pass
    try:
        store_st = os.lstat(store_abs)
    except OSError:
        return False
    store_key = (store_st.st_dev, store_st.st_ino)
    cur = out_abs
    while True:
        try:
            cur_st = os.lstat(cur)
        except OSError:
            pass
        else:
            if (cur_st.st_dev, cur_st.st_ino) == store_key:
                return True
        if cur.parent == cur:
            break
        cur = cur.parent
    return False


def _open_or_create_parent_dir(parent: Path, *, create_parent: bool) -> int:
    """Open ``parent`` via no-follow traversal, optionally creating the leaf directory ``0o700``."""

    try:
        return _open_dir_chain(parent)
    except FileNotFoundError as exc:
        if not create_parent:
            raise SimError(f"output parent directory {parent} does not exist") from exc

    if not parent.name or parent.name in (".", ".."):
        raise SimError(f"output parent directory {parent} is not a valid directory path")

    try:
        grandparent_fd = _open_dir_chain(parent.parent)
    except FileNotFoundError as exc:
        raise SimError(f"output parent directory {parent} does not exist") from exc

    try:
        try:
            os.mkdir(parent.name, 0o700, dir_fd=grandparent_fd)
        except FileExistsError:
            pass
        try:
            parent_fd = os.open(parent.name, _DIR_OPEN_FLAGS, dir_fd=grandparent_fd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                try:
                    is_link = stat.S_ISLNK(os.lstat(parent.name, dir_fd=grandparent_fd).st_mode)
                except OSError:
                    is_link = exc.errno == errno.ELOOP
                if is_link:
                    raise SimError(
                        f"output parent directory {parent} is a symbolic link; symlinks are refused"
                    ) from exc
                raise SimError(f"output parent directory {parent} is not a directory") from exc
            raise
        try:
            st = os.fstat(parent_fd)
            if not stat.S_ISDIR(st.st_mode):
                raise SimError(f"output parent directory {parent} is not a directory")
            if st.st_uid != os.geteuid():
                raise SimError(f"output parent directory {parent} is not owned by the current user")
            if (stat.S_IMODE(st.st_mode) & 0o077) != 0:
                os.fchmod(parent_fd, 0o700)
        except BaseException:
            os.close(parent_fd)
            raise
        return parent_fd
    finally:
        os.close(grandparent_fd)


def _write_eval_snapshot_with_meta(
    output_path: Path,
    document: Mapping[str, Any],
    *,
    store_path: Path | None = None,
    create_parent: bool = False,
) -> tuple[Path, bytes, tuple[int, int]]:
    """Validate and atomically write a ``sim.eval_result.v2`` file, returning ``(path, bytes, (atime_ns, mtime_ns))``."""

    out_abs = output_path if output_path.is_absolute() else (Path.cwd() / output_path)
    if not out_abs.name or out_abs.name in (".", ".."):
        raise SimError(f"--wisemem-output {output_path} is not a valid file path")

    store_abs: Path | None = None
    if store_path is not None:
        store_abs = store_path if store_path.is_absolute() else (Path.cwd() / store_path)

    if _is_inside_store(out_abs, store_abs):
        raise SimError(
            f"refusing to write eval snapshot {output_path} inside store / sim-log directory"
        )

    rendered = (
        json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
    ).encode("utf-8")

    out_parent_fd = _open_or_create_parent_dir(out_abs.parent, create_parent=create_parent)

    stage_name = f".wisemem-pytest-stage-{uuid.uuid4().hex[:12]}"
    staged_file = "snapshot.json"
    stage_fd: int | None = None
    created_stage_dir = False
    created_staged_file = False
    written_bytes = rendered
    times_ns: tuple[int, int] = (0, 0)
    try:
        file_mode = 0o644
        try:
            out_st = os.lstat(out_abs.name, dir_fd=out_parent_fd)
        except FileNotFoundError:
            out_st = None
        if out_st is not None:
            if stat.S_ISLNK(out_st.st_mode):
                raise SimError(f"output path {output_path} is a symbolic link; refusing to overwrite")
            if not stat.S_ISREG(out_st.st_mode):
                raise SimError(f"output path {output_path} is not a regular file")
            file_mode = stat.S_IMODE(out_st.st_mode)

        os.mkdir(stage_name, 0o700, dir_fd=out_parent_fd)
        created_stage_dir = True
        stage_fd = os.open(stage_name, _DIR_OPEN_FLAGS, dir_fd=out_parent_fd)
        stage_st = os.fstat(stage_fd)
        if stage_st.st_uid != os.geteuid() or (stat.S_IMODE(stage_st.st_mode) & 0o077) != 0:
            raise SimError("private staging directory permissions check failed")

        try:
            tmp_fd = os.open(staged_file, _NOFOLLOW_TMP_FLAGS, 0o600, dir_fd=stage_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise SimError("staged snapshot path is a symbolic link") from exc
            raise
        created_staged_file = True
        with os.fdopen(tmp_fd, "w+b") as handle:
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
            handle.seek(0)
            written_bytes = handle.read()
            tmp_st = os.fstat(handle.fileno())
            _parse_eval_document_bytes(written_bytes, name=out_abs.name, file_mtime=tmp_st.st_mtime)
            os.fchmod(handle.fileno(), file_mode)
            times_ns = (tmp_st.st_atime_ns, tmp_st.st_mtime_ns)

        # Re-check target immediately before replacement to guard against symlink race.
        try:
            pre_replace_st = os.lstat(out_abs.name, dir_fd=out_parent_fd)
        except FileNotFoundError:
            pre_replace_st = None
        if pre_replace_st is not None and stat.S_ISLNK(pre_replace_st.st_mode):
            raise SimError(f"output path {output_path} became a symbolic link; refusing to overwrite")

        os.replace(staged_file, out_abs.name, src_dir_fd=stage_fd, dst_dir_fd=out_parent_fd)
        created_staged_file = False
    finally:
        if stage_fd is not None:
            if created_staged_file:
                try:
                    os.unlink(staged_file, dir_fd=stage_fd)
                except OSError:
                    pass
            os.close(stage_fd)
        if created_stage_dir:
            try:
                os.rmdir(stage_name, dir_fd=out_parent_fd)
            except OSError:
                pass
        os.close(out_parent_fd)

    return out_abs, written_bytes, times_ns


def write_eval_snapshot(
    output_path: Path,
    document: Mapping[str, Any],
    *,
    store_path: Path | None = None,
    create_parent: bool = False,
) -> Path:
    """Validate and atomically write a ``sim.eval_result.v2`` JSON file outside ``sim-log/``."""

    out_abs, _, _ = _write_eval_snapshot_with_meta(
        output_path,
        document,
        store_path=store_path,
        create_parent=create_parent,
    )
    return out_abs


def _write_private_capture_snapshot(
    data: bytes,
    *,
    times_ns: tuple[int, int],
    basename: str,
) -> tuple[Path, Path]:
    """Write an immutable per-run snapshot inside a private ``0o700`` temp directory."""

    tmp_root = os.path.realpath(tempfile.gettempdir())
    private_dir = Path(tempfile.mkdtemp(prefix="wisemem-pytest-cap-", dir=tmp_root))
    try:
        os.chmod(private_dir, 0o700)
        safe_name = (
            basename
            if basename and "/" not in basename and "\\" not in basename and basename not in (".", "..")
            else "snapshot.eval.json"
        )
        dir_fd = _open_dir_chain(private_dir)
        try:
            fd = os.open(safe_name, _NOFOLLOW_TMP_FLAGS, 0o600, dir_fd=dir_fd)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
                if os.utime in os.supports_fd:
                    os.utime(handle.fileno(), ns=times_ns)
            snap_path = private_dir / safe_name
            if os.utime not in os.supports_fd:
                os.utime(snap_path, ns=times_ns)
        finally:
            os.close(dir_fd)
        return private_dir, snap_path
    except BaseException:
        shutil.rmtree(private_dir, ignore_errors=True)
        raise


def _is_xdist_worker(config: Any) -> bool:
    """Return True when running inside a ``pytest-xdist`` worker process."""

    return (
        getattr(config, "workerinput", None) is not None
        or getattr(config, "slaveinput", None) is not None
    )


def _is_xdist_controller(config: Any) -> bool:
    """Return True when running as a distributed ``pytest-xdist`` controller."""

    if _is_xdist_worker(config):
        return False
    pm = getattr(config, "pluginmanager", None)
    if pm is not None:
        hasplugin = getattr(pm, "hasplugin", None)
        if callable(hasplugin) and bool(hasplugin("dsession")):
            return True
    option = getattr(config, "option", None)
    if option is None:
        return False
    tx = getattr(option, "tx", None)
    if tx:
        return True
    numprocesses = getattr(option, "numprocesses", None)
    if numprocesses is None:
        return False
    if isinstance(numprocesses, bool):
        return numprocesses
    if isinstance(numprocesses, int):
        return numprocesses > 0
    if isinstance(numprocesses, str):
        cleaned = numprocesses.strip().lower()
        if not cleaned or cleaned == "0":
            return False
        if cleaned in ("auto", "logical"):
            return True
        try:
            return int(cleaned) > 0
        except ValueError:
            return True
    return True


@dataclass
class _AttemptRecord:
    """Single setup/call/teardown execution cycle for one pytest ``nodeid``."""

    setup: str | None = None
    call: str | None = None
    teardown: str | None = None
    rerun: bool = False


def _phase_status(report: Any) -> tuple[str | None, bool]:
    """Map a pytest ``TestReport`` to ``('pass'|'fail'|'skip'|None, is_rerun)``."""

    outcome = getattr(report, "outcome", None)
    if outcome == "rerun":
        return FAIL, True
    if bool(getattr(report, "failed", False)):
        return FAIL, False
    if bool(getattr(report, "skipped", False)):
        return SKIP, False
    if bool(getattr(report, "passed", False)):
        return PASS, False
    return None, False


def _resolve_attempt(attempt: _AttemptRecord) -> tuple[str | None, str | None]:
    """Collapse a single ``setup``/``call``/``teardown`` cycle into a final Wise Memory status."""

    if attempt.setup == FAIL:
        return FAIL, None
    if attempt.teardown == FAIL:
        return FAIL, None
    if attempt.call is not None:
        return attempt.call, None
    if attempt.setup == SKIP:
        return SKIP, None
    return None, "missing call/skip outcome after passing setup"


def _invoke_autocapture(
    *,
    output_path: Path,
    published_output_path: Path | None = None,
    store_path: Path,
    state_dir: Path,
    repo_root: Path | None,
    benchmark_id: str,
    evaluator_id: str,
    candidate_ref: str,
) -> Any:
    """Invoke ``wisemem_agent.autocapture.capture_test`` in-process when explicitly opted in."""

    from wisemem_agent import autocapture  # type: ignore[import-not-found]

    capture_fn = getattr(autocapture, "capture_test")
    sig = inspect.signature(capture_fn)
    params = sig.parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    candidates: dict[str, Any] = {
        "store": store_path,
        "store_path": store_path,
        "state_dir": state_dir,
        "repo_root": repo_root,
        "results": output_path,
        "results_path": output_path,
        "eval_path": output_path,
        "snapshot": output_path,
        "snapshot_path": output_path,
        "fmt": "eval-json",
        "format": "eval-json",
        "benchmark": benchmark_id,
        "benchmark_id": benchmark_id,
        "evaluator": evaluator_id,
        "evaluator_id": evaluator_id,
        "revision": candidate_ref,
        "candidate_ref": candidate_ref,
    }
    if published_output_path is not None:
        candidates["ignore_dirty"] = [published_output_path]
    kwargs: dict[str, Any] = {}
    for pname, param in params.items():
        if pname in candidates and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            kwargs[pname] = candidates[pname]
    if not kwargs and has_var_kw:
        kwargs = {
            "store": store_path,
            "state_dir": state_dir,
            "results": output_path,
            "fmt": "eval-json",
        }
    return capture_fn(**kwargs)


class WiseMemPytestPlugin:
    """Active pytest session recorder registered only when explicitly enabled & trusted."""

    def __init__(
        self,
        *,
        output_path: Path,
        benchmark_id: str = DEFAULT_BENCHMARK_ID,
        candidate_ref: str = "",
        auto_capture: bool = False,
        store_path: Path | None = None,
        state_dir: Path | None = None,
        repo_root: Path | None = None,
        collect_only: bool = False,
        create_output_parent: bool | None = None,
        config: Any = None,
    ) -> None:
        self.output_path = output_path
        self.benchmark_id = benchmark_id
        self.candidate_ref = candidate_ref
        self.auto_capture = auto_capture
        self.store_path = store_path if store_path is not None else Path(DEFAULT_STORE_DIR)
        self.state_dir = state_dir if state_dir is not None else Path(DEFAULT_STATE_DIR)
        self.repo_root = repo_root
        self.collect_only = collect_only
        if create_output_parent is None:
            self.create_output_parent = output_path == Path(DEFAULT_OUTPUT_FILENAME)
        else:
            self.create_output_parent = bool(create_output_parent)
        self._config = config

        self._collected_nodeids: list[str] = []
        self._duplicate_collected: list[str] = []
        self._attempts: dict[str, list[_AttemptRecord]] = {}
        self._collection_errors: list[str] = []
        self._unknown_outcomes: list[str] = []
        self._internal_error = False
        self._interrupted = False
        self._incomplete_reasons: list[str] = []

        self.last_written_path: Path | None = None
        self.last_document: dict[str, Any] | None = None
        self.last_refusal_reason: str | None = None

    @staticmethod
    def _warn(message: str) -> None:
        sys.stderr.write(f"wisemem-pytest: {message}\n")

    def pytest_collection_finish(self, session: Any) -> None:
        seen: set[str] = set()
        self._collected_nodeids = []
        self._duplicate_collected = []
        for item in getattr(session, "items", []) or []:
            nid = getattr(item, "nodeid", "")
            if nid in seen:
                self._duplicate_collected.append(nid)
            else:
                seen.add(nid)
                self._collected_nodeids.append(nid)

    def pytest_collectreport(self, report: Any) -> None:
        if bool(getattr(report, "failed", False)):
            nid = getattr(report, "nodeid", "") or "<collection>"
            self._collection_errors.append(str(nid))

    def pytest_internalerror(self, excrepr: Any, excinfo: Any) -> None:
        self._internal_error = True

    def pytest_keyboard_interrupt(self, excinfo: Any) -> None:
        self._interrupted = True

    def pytest_runtest_logreport(self, report: Any) -> None:
        nodeid = getattr(report, "nodeid", "")
        when = getattr(report, "when", "")
        if when not in ("setup", "call", "teardown"):
            return
        status, is_rerun = _phase_status(report)
        if status is None:
            self._unknown_outcomes.append(f"{nodeid} ({when}={getattr(report, 'outcome', None)!r})")
            return

        attempts = self._attempts.setdefault(nodeid, [])
        if when == "setup":
            attempts.append(_AttemptRecord(setup=status, rerun=is_rerun))
        elif when == "call":
            if not attempts:
                attempts.append(_AttemptRecord(call=status, rerun=is_rerun))
            elif attempts[-1].call is not None or attempts[-1].teardown is not None:
                # Rerun plugin emitted an extra call phase without a new setup phase.
                attempts.append(
                    _AttemptRecord(
                        setup=attempts[-1].setup or PASS,
                        call=status,
                        rerun=is_rerun,
                    )
                )
            else:
                attempts[-1].call = status
                if is_rerun:
                    attempts[-1].rerun = True
        else:  # teardown
            if not attempts:
                attempts.append(_AttemptRecord(teardown=status, rerun=is_rerun))
            elif attempts[-1].teardown is not None:
                if status == FAIL:
                    attempts[-1].teardown = FAIL
            else:
                attempts[-1].teardown = status
                if is_rerun:
                    attempts[-1].rerun = True

    def build_document(self, *, exitstatus: int | None = None) -> dict[str, Any]:
        """Validate completeness, aggregate phases, and return a strict ``sim.eval_result.v2`` dict."""

        reasons: list[str] = list(self._incomplete_reasons)
        if self.collect_only:
            reasons.append("collect-only session ran no tests")
        if self._internal_error:
            reasons.append("pytest internal error occurred")
        if self._interrupted:
            reasons.append("session was interrupted by keyboard interrupt")
        if self._collection_errors:
            sample = ", ".join(self._collection_errors[:5])
            reasons.append(f"collection error(s) in: {sample}")
        if self._duplicate_collected:
            sample = ", ".join(self._duplicate_collected[:5])
            reasons.append(f"duplicate collected nodeid(s): {sample}")
        if self._unknown_outcomes:
            sample = ", ".join(self._unknown_outcomes[:5])
            reasons.append(f"unrecognized test report outcome(s): {sample}")
        if exitstatus is not None and int(exitstatus) not in _ALLOWED_EXIT_CODES:
            reasons.append(f"abnormal pytest exitstatus {int(exitstatus)}")

        if self._collected_nodeids:
            missing = [nid for nid in self._collected_nodeids if nid not in self._attempts]
            if missing:
                sample = ", ".join(missing[:5])
                reasons.append(
                    f"{len(missing)} collected test(s) never executed (truncated/bailed run, e.g. {sample})"
                )

        if reasons:
            raise SimError("refusing to write incomplete pytest snapshot: " + "; ".join(reasons))

        if not self._attempts:
            raise SimError("refusing to write empty pytest snapshot: no test cases recorded")

        bench_id = identifier(self.benchmark_id, what="--wisemem-benchmark")
        cand_ref = (
            identifier(self.candidate_ref, what="--wisemem-candidate-ref")
            if self.candidate_ref
            else ""
        )

        cases: dict[str, str] = {}
        detail: dict[str, str] = {}
        for nodeid, attempt_list in self._attempts.items():
            validated_id = case_name(nodeid, what="pytest nodeid")
            if not attempt_list:
                raise SimError(f"incomplete test lifecycle for {validated_id!r}: no phase reports")
            if attempt_list[-1].teardown is None and not attempt_list[-1].rerun:
                raise SimError(
                    f"incomplete test lifecycle for {validated_id!r}: missing teardown report"
                )
            outcomes: list[str] = []
            for attempt in attempt_list:
                resolved, err = _resolve_attempt(attempt)
                if resolved is None:
                    raise SimError(f"incomplete test lifecycle for {validated_id!r}: {err}")
                outcomes.append(resolved)
            if len(outcomes) == 1:
                cases[validated_id] = outcomes[0]
            else:
                pass_n = sum(1 for item in outcomes if item == PASS)
                total_n = len(outcomes)
                if any(item == FAIL for item in outcomes):
                    cases[validated_id] = FAIL
                elif pass_n > 0:
                    cases[validated_id] = PASS
                else:
                    cases[validated_id] = SKIP
                detail[validated_id] = f"{pass_n}/{total_n}"

        instrument = {
            "pytest_version": short_text(str(pytest.__version__), what="instrument.pytest_version", limit=200),
            "python_version": short_text(platform.python_version(), what="instrument.python_version", limit=200),
        }
        stated = ["benchmark"]
        if cand_ref:
            stated.append("revision")

        document: dict[str, Any] = {
            "schema": EVAL_SCHEMA,
            "evaluator_id": EVALUATOR_ID,
            "benchmark_id": bench_id,
            "measured_at": utc(),
            "cases": dict(sorted(cases.items())),
            "instrument": instrument,
            "stated_by_author": sorted(stated),
        }
        if detail:
            document["detail"] = dict(sorted(detail.items()))
        if cand_ref:
            document["candidate_ref"] = cand_ref
        return document

    def pytest_sessionfinish(self, session: Any, exitstatus: int) -> None:
        cfg = getattr(session, "config", None) or self._config
        if cfg is not None and _is_xdist_controller(cfg):
            msg = (
                "refusing to emit snapshot: distributed pytest-xdist runs are unsupported "
                "for complete-suite verification (run without -n or use JUnit XML)"
            )
            self.last_refusal_reason = msg
            self._warn(msg)
            return

        try:
            document = self.build_document(exitstatus=int(exitstatus))
            written, written_bytes, times_ns = _write_eval_snapshot_with_meta(
                self.output_path,
                document,
                store_path=self.store_path,
                create_parent=self.create_output_parent,
            )
            self.last_document = document
            self.last_written_path = written
            self.last_refusal_reason = None
        except Exception as exc:
            self.last_refusal_reason = str(exc)
            self._warn(str(exc))
            return

        if self.auto_capture and is_trusted_environment():
            private_dir: Path | None = None
            try:
                private_dir, private_snapshot = _write_private_capture_snapshot(
                    written_bytes,
                    times_ns=times_ns,
                    basename=written.name,
                )
                _invoke_autocapture(
                    output_path=private_snapshot,
                    published_output_path=written,
                    store_path=self.store_path,
                    state_dir=self.state_dir,
                    repo_root=self.repo_root,
                    benchmark_id=document["benchmark_id"],
                    evaluator_id=EVALUATOR_ID,
                    candidate_ref=self.candidate_ref,
                )
            except Exception as exc:
                self._warn(f"auto-capture skipped (fail-open): {exc}")
            finally:
                if private_dir is not None:
                    shutil.rmtree(private_dir, ignore_errors=True)


def pytest_addoption(parser: Any) -> None:
    group = parser.getgroup("wisemem", "Wise Memory sim.eval_result.v2 snapshot capture")
    group.addoption(
        "--wisemem",
        action="store_true",
        default=False,
        help=(
            f"Write a Wise Memory sim.eval_result.v2 snapshot (default: {DEFAULT_OUTPUT_FILENAME}; "
            f"requires {TRUST_ENV_VAR}=1)."
        ),
    )
    group.addoption(
        "--wisemem-output",
        action="store",
        default=None,
        metavar="PATH",
        help=(
            f"Destination path for the sim.eval_result.v2 snapshot (default: {DEFAULT_OUTPUT_FILENAME}; "
            f"implies --wisemem; requires {TRUST_ENV_VAR}=1; must not be inside sim-log/)."
        ),
    )
    group.addoption(
        "--wisemem-benchmark",
        action="store",
        default=DEFAULT_BENCHMARK_ID,
        metavar="ID",
        help=f"Benchmark identifier recorded in the snapshot (default: {DEFAULT_BENCHMARK_ID}).",
    )
    group.addoption(
        "--wisemem-candidate-ref",
        action="store",
        default="",
        metavar="REF",
        help="Optional candidate revision identifier recorded as candidate_ref.",
    )
    group.addoption(
        "--wisemem-capture",
        action="store_true",
        default=False,
        help=(
            f"OFF by default. After writing the snapshot, invoke wisemem_agent.autocapture.capture_test "
            f"in-process fail-open (requires {TRUST_ENV_VAR}=1)."
        ),
    )
    group.addoption(
        "--wisemem-store",
        action="store",
        default=DEFAULT_STORE_DIR,
        metavar="DIR",
        help=f"Wise Memory store directory for --wisemem-capture and output-path guard (default: {DEFAULT_STORE_DIR}).",
    )
    group.addoption(
        "--wisemem-state-dir",
        action="store",
        default=DEFAULT_STATE_DIR,
        metavar="DIR",
        help=f"Capture state directory for --wisemem-capture (must be separate from --wisemem-store; default: {DEFAULT_STATE_DIR}).",
    )


def pytest_configure(config: Any) -> None:
    # Under pytest-xdist, worker nodes never emit snapshots.
    if _is_xdist_worker(config):
        return

    opt_enable = bool(config.getoption("wisemem", default=False))
    opt_output = config.getoption("wisemem_output", default=None)
    opt_capture = bool(config.getoption("wisemem_capture", default=False))
    if not (opt_enable or opt_output or opt_capture):
        return

    if not is_trusted_environment():
        sys.stderr.write(
            f"wisemem-pytest: disabled — set {TRUST_ENV_VAR}=1 to trust this repository "
            f"and allow writing eval snapshots (zero files written).\n"
        )
        return

    if _is_xdist_controller(config):
        sys.stderr.write(
            "wisemem-pytest: refusing to emit snapshot — distributed pytest-xdist runs "
            "are unsupported for complete-suite verification (run without -n or use JUnit XML).\n"
        )
        return

    raw_state_dir = str(config.getoption("wisemem_state_dir", default=DEFAULT_STATE_DIR))
    env_output = os.environ.get(OUTPUT_ENV_VAR)
    using_default_output = not (opt_output or env_output)
    if using_default_output:
        if raw_state_dir == DEFAULT_STATE_DIR:
            output_path = Path(DEFAULT_OUTPUT_FILENAME)
        else:
            output_path = Path(raw_state_dir) / DEFAULT_OUTPUT_BASENAME
    else:
        output_path = Path(str(opt_output or env_output))

    rootpath = getattr(config, "rootpath", None)
    plugin = WiseMemPytestPlugin(
        output_path=output_path,
        benchmark_id=str(config.getoption("wisemem_benchmark", default=DEFAULT_BENCHMARK_ID)),
        candidate_ref=str(config.getoption("wisemem_candidate_ref", default="")),
        auto_capture=opt_capture,
        store_path=Path(str(config.getoption("wisemem_store", default=DEFAULT_STORE_DIR))),
        state_dir=Path(raw_state_dir),
        repo_root=Path(rootpath) if rootpath is not None else Path.cwd(),
        collect_only=bool(getattr(config.option, "collectonly", False)),
        create_output_parent=using_default_output,
        config=config,
    )
    config._wisemem_pytest_plugin = plugin
    config.pluginmanager.register(plugin, name="wisemem_pytest_session")


def pytest_unconfigure(config: Any) -> None:
    plugin = getattr(config, "_wisemem_pytest_plugin", None)
    if plugin is not None:
        config.pluginmanager.unregister(plugin)
        delattr(config, "_wisemem_pytest_plugin")
