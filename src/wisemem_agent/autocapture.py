"""Crash-recoverable, audit-honest auto-capture state machine (``wisemem-agent capture-*``).

Explicit filesystem & integrity invariants:
- **Strict store/state-dir separation**: ``state_dir`` and ``store`` may never be
  equal, nested inside each other in either direction, or traverse/target any
  symbolic link. No lock file, baseline file, or run journal is EVER written
  inside ``--store``.
- **Exclusive locking & atomic persistence**: serializes state-machine mutations
  via an exclusive ``flock`` on ``<state_dir>/.lock`` (always ordered BEFORE any
  inner ``--store`` lock), writes JSON/eval files atomically via ``O_NOFOLLOW``
  temp files (``0o600``) + ``os.replace``, and creates ``state_dir`` / ``runs/``
  with ``0o700`` permissions.
- **Bounded single-run ingestion**: reads a single regular non-symlink file via
  ``O_NOFOLLOW | O_NONBLOCK`` (<= 16 MiB), enforces strict JSON (rejecting
  duplicate keys / ``NaN`` / ``Infinity``) or DTD-free XML (rejecting
  ``<!DOCTYPE`` / ``<!ENTITY``), preserves original ``fstat`` mtime +
  ``source_sha256``, validates via ``_parse_eval_document_bytes``, and rejects
  empty case maps.
- **Audit honesty**:
  - ``capture_start`` pre-registers the prediction honestly via
    ``wisemem.core.predict(...)`` before tests run.
  - Restoring the tree to baseline after a failing run is classified as
    ``restored_to_baseline`` and NEVER fabricates a kept fix.
  - Retrospective ``capture_revert`` creates the prediction honestly at revert
    time without backdating timestamps or touching candidate file mtime (so
    ``prediction_written_after_results`` remains honest), persists ``attempt_id``
    to the journal BEFORE calling ``measure(...)`` for crash recovery, and tags
    the note with ``[retrospective capture]``.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
import xml.etree.ElementTree as ElementTree
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence
from xml.parsers import expat

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from wisemem import core as _core
from wisemem.core import (
    _DIR_OPEN_FLAGS,
    _FILE_CREATE_FLAGS,
    _FILE_READ_FLAGS,
    FAIL,
    PASS,
    PROBLEM_RE,
    SCHEMA,
    SKIP,
    ConflictError,
    SimError,
    _open_dir_chain,
    _prediction,
    _prediction_identity,
    attempt_sha256,
    identifier,
    import_attempt,
    load_attempts,
    predict,
    repository_path,
    score,
    short_text,
    utc,
    validate_attempt,
)
from wisemem.readers import EVAL_SCHEMA, JUNIT, _parse_eval_document_bytes, _statuses, read_eval_json
from wisemem.scan import _validate_local_git_boundary
from wisemem_cloud.converters import MAX_INPUT_BYTES, _parse_go_test, _parse_node_test_tap

from .detect import detect_runtime
from .hooks import _strict_json_loads
from .record import _stamp_runtime_labels

CAPTURE_STATE_SCHEMA = "sim.capture_state.v1"
CAPTURE_RUN_SCHEMA = "sim.capture_run.v1"
CAPTURE_FORMATS = ("eval-json", "junit", "go-test", "node-test")
MAX_JOURNAL_BYTES = 4 * 1024 * 1024

_RUN_ID_RE = re.compile(r"^run-[A-Za-z0-9_-]{4,80}$")
_LOCK_OPEN_FLAGS = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
_GIT_TIMEOUT_S = 20.0
_MAX_WORKTREE_HASH_BYTES = MAX_INPUT_BYTES
_TRUSTED_GIT_PATHS = (
    "/usr/bin/git",
    "/opt/homebrew/bin/git",
    "/usr/local/bin/git",
    "/bin/git",
)
_GENERATED_REPORT_FILES = frozenset({
    ".wisemem-pytest.eval.json",
    ".wisemem-vitest.eval.json",
    ".wisemem-jest.eval.json",
})


# -- path separation, no-follow dir management, locking & atomic writes -------


def _normalize_leading_slashes(raw_str: str) -> str:
    if os.name == "posix" and raw_str.startswith("//"):
        return "/" + raw_str.lstrip("/")
    return raw_str


def _inspect_nofollow_path_chain(
    path: Path,
    *,
    label: str,
    allow_non_dir_leaf: bool = False,
) -> tuple[Path, list[tuple[int, int]], tuple[str, ...]]:
    """Inspect ``path`` component-by-component without following user symlinks.

    Returns ``(canonical_path, existing_inodes, missing_tail)`` where:
    - ``canonical_path`` has duplicate POSIX leading slashes collapsed, ``.``/``..``
      resolved across existing prefixes, and macOS ``/var``, ``/tmp``, ``/etc``
      mapped to ``/private/<name>`` (mirroring ``wisemem.core._open_dir_chain``).
    - ``existing_inodes`` holds ``(st_dev, st_ino)`` for root and every existing
      component along the path chain.
    - ``missing_tail`` holds the non-existent path components after the deepest
      existing directory.
    """

    raw_str = _normalize_leading_slashes(os.fspath(path))
    raw = Path(raw_str)
    abs_p = raw if raw.is_absolute() else (Path.cwd() / raw)
    abs_str = _normalize_leading_slashes(os.fspath(abs_p))
    abs_p = Path(abs_str)
    anchor = abs_p.anchor or "/"
    if os.name == "posix" and anchor.startswith("//"):
        anchor = "/"
    raw_parts = [p for p in abs_p.parts[1:] if p not in ("", ".")]
    if not raw_parts:
        raise SimError(f"{label} {path} is not a valid path")

    cur_fd = os.open(anchor, _DIR_OPEN_FLAGS)
    root_st = os.fstat(cur_fd)
    existing_inodes: list[tuple[int, int]] = [(root_st.st_dev, root_st.st_ino)]
    resolved_stack: list[str] = []
    missing_tail: list[str] = []
    still_existing = True
    try:
        for idx, part in enumerate(raw_parts):
            is_last = idx == len(raw_parts) - 1
            if part == "..":
                if not still_existing:
                    raise SimError(f"{label} {path} contains '..' after a non-existent segment")
                if resolved_stack:
                    resolved_stack.pop()
                    existing_inodes.pop()
                os.close(cur_fd)
                cur_fd = os.open(anchor, _DIR_OPEN_FLAGS)
                for seg in resolved_stack:
                    nxt = os.open(seg, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
                    os.close(cur_fd)
                    cur_fd = nxt
                continue

            if not still_existing:
                resolved_stack.append(part)
                missing_tail.append(part)
                continue

            try:
                st = os.lstat(part, dir_fd=cur_fd)
            except FileNotFoundError:
                still_existing = False
                resolved_stack.append(part)
                missing_tail.append(part)
                continue
            except OSError as exc:
                raise SimError(f"cannot inspect {label} component {part!r}: {exc}") from exc

            if stat.S_ISLNK(st.st_mode):
                if idx == 0 and not resolved_stack and sys.platform == "darwin" and part in ("var", "tmp", "etc"):
                    priv_fd = os.open("private", _DIR_OPEN_FLAGS, dir_fd=cur_fd)
                    try:
                        priv_st = os.fstat(priv_fd)
                        next_fd = os.open(part, _DIR_OPEN_FLAGS, dir_fd=priv_fd)
                        next_st = os.fstat(next_fd)
                    finally:
                        os.close(priv_fd)
                    os.close(cur_fd)
                    cur_fd = next_fd
                    resolved_stack.extend(["private", part])
                    existing_inodes.append((priv_st.st_dev, priv_st.st_ino))
                    existing_inodes.append((next_st.st_dev, next_st.st_ino))
                    continue
                cur_display = Path(anchor).joinpath(*resolved_stack, part)
                raise SimError(f"{label} path {cur_display} is a symbolic link; symlinks are refused")

            if not stat.S_ISDIR(st.st_mode):
                if allow_non_dir_leaf and is_last:
                    resolved_stack.append(part)
                    existing_inodes.append((st.st_dev, st.st_ino))
                    continue
                cur_display = Path(anchor).joinpath(*resolved_stack, part)
                raise SimError(f"{label} path {cur_display} is not a directory")

            try:
                next_fd = os.open(part, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    cur_display = Path(anchor).joinpath(*resolved_stack, part)
                    raise SimError(f"{label} path {cur_display} is a symbolic link or non-directory") from exc
                raise SimError(f"cannot open {label} {path}: {exc}") from exc
            fst = os.fstat(next_fd)
            os.close(cur_fd)
            cur_fd = next_fd
            resolved_stack.append(part)
            existing_inodes.append((fst.st_dev, fst.st_ino))
    finally:
        os.close(cur_fd)

    if not resolved_stack:
        raise SimError(f"{label} {path} resolves to filesystem root")
    return Path(anchor).joinpath(*resolved_stack), existing_inodes, tuple(missing_tail)


def _canonical_nofollow_path(path: Path, *, label: str) -> Path:
    """Resolve ``path`` to a canonical symlink-free path, rejecting any symlinked ancestor/target."""

    canon, _, _ = _inspect_nofollow_path_chain(path, label=label, allow_non_dir_leaf=False)
    return canon


def _validate_disjoint_paths(
    path_a: Path,
    path_b: Path,
    *,
    label_a: str,
    label_b: str,
    allow_non_dir_leaf_b: bool = False,
) -> tuple[Path, Path]:
    """Enforce alias-aware separation between ``path_a`` and ``path_b``.

    Catches lexical equality/nesting, ``//`` double-leading-slash aliases,
    case-insensitive filesystem aliases (e.g. ``src`` vs ``SRC`` on macOS)
    along BOTH ancestor chains, existing prefixes of missing leaf directories,
    and symlinked ancestors/leaves.
    """

    canon_a, inodes_a, tail_a = _inspect_nofollow_path_chain(path_a, label=label_a, allow_non_dir_leaf=False)
    canon_b, inodes_b, tail_b = _inspect_nofollow_path_chain(
        path_b,
        label=label_b,
        allow_non_dir_leaf=allow_non_dir_leaf_b,
    )

    if canon_a == canon_b:
        raise SimError(f"{label_b} ({path_b}) must not be the same path as {label_a} ({path_a})")
    if canon_a in canon_b.parents:
        raise SimError(f"{label_b} ({path_b}) must not be nested inside {label_a} ({path_a})")
    if canon_b in canon_a.parents:
        raise SimError(f"{label_a} ({path_a}) must not be nested inside {label_b} ({path_b})")

    last_a = inodes_a[-1]
    last_b = inodes_b[-1]

    # Existing path_a is equal to or an ancestor of path_b (including via case/mount aliases).
    if not tail_a and last_a in inodes_b:
        raise SimError(f"{label_b} ({path_b}) overlaps or is nested inside {label_a} ({path_a})")
    # Existing path_b is equal to or an ancestor of path_a.
    if not tail_b and last_b in inodes_a:
        raise SimError(f"{label_a} ({path_a}) overlaps or is nested inside {label_b} ({path_b})")
    # Both have missing tails below the exact same existing directory inode: compare folded tails.
    if tail_a and tail_b and last_a == last_b:
        folded_a = tuple(os.path.normcase(seg).casefold() for seg in tail_a)
        folded_b = tuple(os.path.normcase(seg).casefold() for seg in tail_b)
        prefix_len = min(len(folded_a), len(folded_b))
        if folded_a[:prefix_len] == folded_b[:prefix_len]:
            raise SimError(f"{label_b} ({path_b}) overlaps or nests with {label_a} ({path_a})")

    return canon_a, canon_b


def _validate_state_dir_separation(store: Path, state_dir: Path) -> tuple[Path, Path]:
    """Enforce strict separation between ``store`` and ``state_dir`` (no overlap, nesting, aliases, or symlinks)."""

    return _validate_disjoint_paths(store, state_dir, label_a="store", label_b="state_dir")


def _ensure_private_dir_chain(path: Path) -> int:
    """Open or create ``path`` component-by-component with ``O_NOFOLLOW`` and ``0o700`` permissions."""

    canon = _canonical_nofollow_path(path, label="state_dir")
    anchor = canon.anchor or "/"
    parts = [p for p in canon.parts[1:] if p not in ("", ".")]
    cur_fd = os.open(anchor, _DIR_OPEN_FLAGS)
    try:
        for idx, part in enumerate(parts):
            try:
                next_fd = os.open(part, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
            except FileNotFoundError:
                os.mkdir(part, 0o700, dir_fd=cur_fd)
                next_fd = os.open(part, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
                os.fchmod(next_fd, 0o700)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise SimError(f"{canon} traverses a symbolic link or non-directory") from exc
                raise SimError(f"cannot open state directory {canon}: {exc}") from exc
            os.close(cur_fd)
            cur_fd = next_fd
            if idx == len(parts) - 1:
                st = os.fstat(cur_fd)
                if not stat.S_ISDIR(st.st_mode):
                    raise SimError(f"state_dir {canon} is not a directory")
                if st.st_uid != os.geteuid():
                    raise SimError(f"state_dir {canon} is not owned by the current user")
                if (stat.S_IMODE(st.st_mode) & 0o077) != 0:
                    os.fchmod(cur_fd, 0o700)
        return cur_fd
    except BaseException:
        os.close(cur_fd)
        raise


def _ensure_runs_dir_fd(state_fd: int) -> int:
    try:
        runs_fd = os.open("runs", _DIR_OPEN_FLAGS, dir_fd=state_fd)
    except FileNotFoundError:
        os.mkdir("runs", 0o700, dir_fd=state_fd)
        runs_fd = os.open("runs", _DIR_OPEN_FLAGS, dir_fd=state_fd)
        os.fchmod(runs_fd, 0o700)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise SimError("state_dir/runs is a symbolic link or non-directory") from exc
        raise SimError(f"cannot open state_dir/runs: {exc}") from exc
    st = os.fstat(runs_fd)
    if st.st_uid != os.geteuid():
        os.close(runs_fd)
        raise SimError("state_dir/runs is not owned by the current user")
    if (stat.S_IMODE(st.st_mode) & 0o077) != 0:
        os.fchmod(runs_fd, 0o700)
    return runs_fd


@contextmanager
def _locked_state_dir(state_dir: Path, *, create: bool) -> Iterator[tuple[int, Path] | tuple[None, Path]]:
    """Open ``state_dir`` safely and hold an exclusive ``flock`` on ``<state_dir>/.lock``."""

    canon = _canonical_nofollow_path(state_dir, label="state_dir")
    if create:
        state_fd = _ensure_private_dir_chain(canon)
    else:
        try:
            state_fd = _open_dir_chain(canon)
        except FileNotFoundError:
            yield None, canon
            return

    lock_fd: int | None = None
    try:
        try:
            lock_fd = os.open(".lock", _LOCK_OPEN_FLAGS, 0o600, dir_fd=state_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise SimError(f"{canon}/.lock is a symbolic link") from exc
            raise SimError(f"cannot open state lock in {canon}: {exc}") from exc
        lst = os.fstat(lock_fd)
        if not stat.S_ISREG(lst.st_mode):
            raise SimError(f"{canon}/.lock is not a regular file")
        if fcntl is not None:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
        yield state_fd, canon
    finally:
        if lock_fd is not None:
            if fcntl is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            os.close(lock_fd)
        os.close(state_fd)


def _validate_state_filename(filename: str) -> None:
    if (
        type(filename) is not str
        or not filename
        or "/" in filename
        or "\\" in filename
        or "\x00" in filename
        or filename in (".", "..")
    ):
        raise SimError(f"invalid state filename {filename!r}")


def _atomic_write_bytes(
    dir_fd: int,
    filename: str,
    payload: bytes,
    *,
    times_ns: tuple[int, int] | None = None,
) -> None:
    """Atomically write ``payload`` to ``filename`` inside ``dir_fd`` with ``0o600`` and no symlinks."""

    _validate_state_filename(filename)
    tmp_name = f".{filename}.{uuid.uuid4().hex[:8]}.tmp"
    created_tmp = False
    try:
        try:
            existing = os.lstat(filename, dir_fd=dir_fd)
        except FileNotFoundError:
            existing = None
        if existing is not None and stat.S_ISLNK(existing.st_mode):
            raise SimError(f"{filename} in state_dir is a symbolic link; refusing to overwrite")

        fd = os.open(tmp_name, _FILE_CREATE_FLAGS, 0o600, dir_fd=dir_fd)
        created_tmp = True
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
            os.fchmod(handle.fileno(), 0o600)
            if times_ns is not None and os.utime in os.supports_fd:
                os.utime(handle.fileno(), ns=times_ns)
        if times_ns is not None and os.utime not in os.supports_fd:
            os.utime(tmp_name, ns=times_ns, dir_fd=dir_fd)
        os.replace(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        created_tmp = False
    finally:
        if created_tmp:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass


def _atomic_write_json(dir_fd: int, filename: str, obj: Mapping[str, Any]) -> None:
    _validate_state_filename(filename)
    payload = (json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    if len(payload) > MAX_JOURNAL_BYTES:
        raise SimError(
            f"{filename} in state_dir exceeds maximum journal size ({len(payload)} > {MAX_JOURNAL_BYTES} bytes)"
        )
    _atomic_write_bytes(dir_fd, filename, payload)


def _read_bytes_in_dir(dir_fd: int, filename: str, *, max_bytes: int = MAX_INPUT_BYTES) -> tuple[bytes, int, int] | None:
    _validate_state_filename(filename)
    try:
        fd = os.open(filename, _FILE_READ_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SimError(f"{filename} in state_dir is a symbolic link") from exc
        raise SimError(f"cannot read {filename} in state_dir: {exc}") from exc
    try:
        with os.fdopen(fd, "rb") as handle:
            fst = os.fstat(handle.fileno())
            if not stat.S_ISREG(fst.st_mode):
                raise SimError(f"{filename} in state_dir is not a regular file")
            raw = handle.read(max_bytes + 1)
            if len(raw) > max_bytes:
                raise SimError(f"{filename} in state_dir exceeds maximum size ({max_bytes} bytes)")
            return raw, fst.st_atime_ns, fst.st_mtime_ns
    except OSError as exc:
        raise SimError(f"cannot read {filename} in state_dir: {exc}") from exc


def _read_json_in_dir(dir_fd: int, filename: str) -> dict[str, Any] | None:
    res = _read_bytes_in_dir(dir_fd, filename, max_bytes=MAX_JOURNAL_BYTES)
    if res is None:
        return None
    raw, _, _ = res
    try:
        parsed = _strict_json_loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise SimError(f"corrupt state file {filename}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise SimError(f"corrupt state file {filename}: expected JSON object")
    return parsed


# -- bounded single-run ingestion ---------------------------------------------


def _reject_xml_dtd_expat(raw: bytes, *, name: str) -> None:
    """Encoding-independent XML DTD/ENTITY pre-scan via expat (blocks UTF-8, UTF-16, etc.)."""

    def _forbid(*_args: Any) -> None:
        raise SimError(f"{name}: XML DTD/ENTITY declarations are forbidden")

    def _forbid_ext(*_args: Any) -> int:
        raise SimError(f"{name}: XML DTD/ENTITY declarations are forbidden")

    xml_parser = expat.ParserCreate()
    xml_parser.StartDoctypeDeclHandler = _forbid
    xml_parser.EntityDeclHandler = _forbid
    xml_parser.UnparsedEntityDeclHandler = _forbid
    xml_parser.NotationDeclHandler = _forbid
    xml_parser.ExternalEntityRefHandler = _forbid_ext
    try:
        xml_parser.Parse(raw, True)
    except SimError:
        raise
    except (ElementTree.ParseError, expat.ExpatError, LookupError, ValueError, UnicodeError) as exc:
        raise SimError(f"{name} is not a JUnit XML report: {exc}") from exc


def _parse_junit_bytes_safe(raw: bytes, *, name: str) -> dict[str, str]:
    """Parse JUnit XML bytes with encoding-independent DTD/ENTITY rejection."""

    _reject_xml_dtd_expat(raw, name=name)
    try:
        root = ElementTree.fromstring(raw)
    except (ElementTree.ParseError, expat.ExpatError, LookupError, ValueError, UnicodeError) as exc:
        raise SimError(f"{name} is not a JUnit XML report: {exc}") from exc
    if root is None:
        raise SimError(f"{name} is not a JUnit XML report")

    cases: dict[str, str] = {}
    for case in root.iter("testcase"):
        classname, cname = case.get("classname") or "", case.get("name") or ""
        ident = f"{classname}::{cname}" if classname else cname
        if ident in cases:
            raise SimError(f"not comparable: {name} lists {ident} twice")
        failed = case.find("failure") is not None or case.find("error") is not None
        cases[ident] = FAIL if failed else SKIP if case.find("skipped") is not None else PASS
    return _statuses(cases, where=name)


def _ingest_single_run(
    path: Path,
    fmt: str = "eval-json",
    *,
    benchmark: str = "",
    evaluator_id: str = "",
    revision: str = "",
) -> dict[str, Any]:
    """Read and validate one single run file via ``O_NOFOLLOW | O_NONBLOCK`` (<= 16 MiB)."""

    if fmt not in CAPTURE_FORMATS:
        raise SimError(f"unsupported format {fmt!r}; choose one of {', '.join(CAPTURE_FORMATS)}")
    if benchmark:
        identifier(benchmark, what="--benchmark")
    if evaluator_id:
        identifier(evaluator_id, what="--evaluator-id")
    if revision:
        identifier(revision, what="--revision")

    abs_p = Path(path)
    if not abs_p.is_absolute():
        abs_p = Path.cwd() / abs_p
    if not abs_p.name or abs_p.name in (".", ".."):
        raise SimError(f"results path {path} is not a valid file path")

    try:
        parent_fd = _open_dir_chain(abs_p.parent)
    except FileNotFoundError as exc:
        raise SimError(f"results parent directory {path.parent} does not exist") from exc

    try:
        try:
            fd = os.open(abs_p.name, _FILE_READ_FLAGS, dir_fd=parent_fd)
        except FileNotFoundError as exc:
            raise SimError(f"results file {path} does not exist") from exc
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise SimError(f"results file {path} is a symbolic link; refusing to read symlink") from exc
            raise SimError(f"cannot open results file {path}: {exc}") from exc

        with os.fdopen(fd, "rb") as handle:
            fst = os.fstat(handle.fileno())
            if not stat.S_ISREG(fst.st_mode):
                raise SimError(f"results file {path} is not a regular file")
            raw = handle.read(MAX_INPUT_BYTES + 1)
            if len(raw) > MAX_INPUT_BYTES:
                raise SimError(f"results file {path} exceeds maximum size ({MAX_INPUT_BYTES} bytes)")
            if not raw.strip():
                raise SimError(f"results file {path} is empty")
            atime_ns = fst.st_atime_ns
            mtime_ns = fst.st_mtime_ns
            mtime = fst.st_mtime
    finally:
        os.close(parent_fd)

    raw_sha256 = hashlib.sha256(raw).hexdigest()

    if fmt == "eval-json":
        try:
            text = raw.decode("utf-8")
            _strict_json_loads(text)
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise SimError(f"{abs_p.name} is not strict JSON: {exc}") from exc
        parsed = _parse_eval_document_bytes(raw, name=abs_p.name, file_mtime=mtime)
        doc_bytes = raw
    else:
        if fmt == "junit":
            cases = _parse_junit_bytes_safe(raw, name=abs_p.name)
            detail: dict[str, str] = {}
            ev_id = evaluator_id or JUNIT
        elif fmt == "go-test":
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise SimError(f"{abs_p.name} is not valid UTF-8: {exc}") from exc
            cases, detail = _parse_go_test(text)
            ev_id = evaluator_id or "go-test"
        else:
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise SimError(f"{abs_p.name} is not valid UTF-8: {exc}") from exc
            cases, detail = _parse_node_test_tap(text)
            ev_id = evaluator_id or "node-test"

        bm_id = benchmark or "suite"
        stated = {"benchmark"}
        doc: dict[str, Any] = {
            "schema": EVAL_SCHEMA,
            "evaluator_id": ev_id,
            "benchmark_id": bm_id,
            "cases": cases,
            "source_sha256": raw_sha256,
        }
        if revision:
            doc["candidate_ref"] = revision
            stated.add("revision")
        if detail:
            doc["detail"] = detail
        doc["stated_by_author"] = sorted(stated)
        doc_bytes = (json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        parsed = _parse_eval_document_bytes(doc_bytes, name=abs_p.name, file_mtime=mtime)

    if not parsed["cases"]:
        raise SimError(f"{abs_p.name} has no cases")

    return {
        "doc_bytes": doc_bytes,
        "parsed": parsed,
        "source_sha256": parsed["sha256"],
        "atime_ns": atime_ns,
        "mtime_ns": mtime_ns,
        "results_time": parsed["time"][0],
        "results_time_from": parsed["time"][1],
        "fmt": fmt,
    }


# -- git inspection helper ----------------------------------------------------


def _is_trusted_executable(cand: Path, *, allow_symlink_in_trusted_root: bool) -> bool:
    try:
        lst = os.lstat(cand)
    except OSError:
        return False
    if stat.S_ISLNK(lst.st_mode):
        if not allow_symlink_in_trusted_root:
            return False
    elif not stat.S_ISREG(lst.st_mode):
        return False
    try:
        real = cand.resolve(strict=True)
        rst = os.stat(real)
        pst = os.stat(real.parent)
    except OSError:
        return False
    if not stat.S_ISREG(rst.st_mode) or not os.access(real, os.X_OK):
        return False
    if (stat.S_IMODE(rst.st_mode) & 0o002) != 0 or (stat.S_IMODE(pst.st_mode) & 0o002) != 0:
        return False
    if hasattr(os, "geteuid") and rst.st_uid not in (0, os.geteuid()):
        return False
    return True


def _resolve_git_executable() -> str:
    """Resolve ``git`` from trusted system locations before falling back to a sanitized PATH lookup."""

    for std_path in _TRUSTED_GIT_PATHS:
        cand = Path(std_path)
        if _is_trusted_executable(cand, allow_symlink_in_trusted_root=True):
            return str(cand.resolve())

    cwd_res: Path | None = None
    try:
        cwd_res = Path.cwd().resolve()
    except OSError:
        cwd_res = None

    safe_dirs: list[str] = []
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry or entry == "." or not os.path.isabs(entry):
            continue
        p = Path(entry)
        try:
            dir_fd = _open_dir_chain(p)
        except (SimError, OSError):
            continue
        try:
            dst = os.fstat(dir_fd)
        finally:
            os.close(dir_fd)
        if (stat.S_IMODE(dst.st_mode) & 0o002) != 0:
            continue
        try:
            p_res = p.resolve()
        except OSError:
            continue
        if cwd_res is not None and (p_res == cwd_res or cwd_res in p_res.parents):
            continue
        safe_dirs.append(str(p_res))

    found = shutil.which("git", path=os.pathsep.join(safe_dirs)) if safe_dirs else None
    if found:
        cand = Path(found)
        if _is_trusted_executable(cand, allow_symlink_in_trusted_root=False):
            return str(cand)

    raise SimError("trusted git executable not found")


def _run_git_safe(repo: Path, args: Sequence[str], *, allow_failure: bool = False) -> tuple[int, bytes]:
    git_exe = _resolve_git_executable()
    repo_resolved = repo.resolve()
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_LAZY_FETCH": "1",
    })
    if repo_resolved != repo_resolved.parent:
        env["GIT_CEILING_DIRECTORIES"] = str(repo_resolved.parent)
    try:
        proc = subprocess.run(
            [
                git_exe,
                "-C",
                str(repo),
                "--no-pager",
                "-c",
                "core.quotepath=false",
                "-c",
                "core.fsmonitor=false",
                "-c",
                f"core.hooksPath={os.devnull}",
                "-c",
                "protocol.allow=never",
                "-c",
                "protocol.file.allow=never",
                "-c",
                "protocol.http.allow=never",
                "-c",
                "protocol.https.allow=never",
                "-c",
                "protocol.ssh.allow=never",
                "-c",
                "protocol.git.allow=never",
                "-c",
                "protocol.ext.allow=never",
                "-c",
                "credential.helper=",
                *args,
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=_GIT_TIMEOUT_S,
            check=False,
        )
    except FileNotFoundError as exc:
        raise SimError("trusted git executable not found") from exc
    except subprocess.TimeoutExpired as exc:
        raise SimError(f"git command timed out after {_GIT_TIMEOUT_S:g}s") from exc
    if proc.returncode != 0 and not allow_failure:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise SimError(err or f"git exited with code {proc.returncode}")
    return proc.returncode, proc.stdout


def _validate_git_repo(repo_root: Path) -> Path:
    repo_path = Path(repo_root)
    try:
        st = os.lstat(repo_path)
    except OSError as exc:
        raise SimError(f"repository path {repo_path} does not exist") from exc
    if stat.S_ISLNK(st.st_mode):
        raise SimError(f"repository path {repo_path} is a symbolic link; pass the real directory")
    if not stat.S_ISDIR(st.st_mode):
        raise SimError(f"repository path {repo_path} is not a directory")
    try:
        rfd = _open_dir_chain(repo_path)
    except FileNotFoundError as exc:
        raise SimError(f"repository path {repo_path} does not exist") from exc
    os.close(rfd)
    dot_git = _validate_local_git_boundary(repo_path)
    repo_resolved = repo_path.resolve()
    dot_git_resolved = dot_git.resolve()
    _, meta_raw = _run_git_safe(
        repo_path,
        ["rev-parse", "--is-inside-work-tree", "--show-toplevel", "--absolute-git-dir", "--git-common-dir"],
    )
    meta_lines = meta_raw.decode("utf-8", errors="replace").splitlines()
    if len(meta_lines) != 4 or meta_lines[0].strip() != "true":
        raise SimError(f"{repo_path} is not inside a git work tree")
    top = Path(meta_lines[1].strip()).resolve()
    abs_git = Path(meta_lines[2].strip()).resolve()
    raw_common = Path(meta_lines[3].strip())
    common = (raw_common if raw_common.is_absolute() else (repo_path / raw_common)).resolve()
    if top != repo_resolved or abs_git != dot_git_resolved or common != dot_git_resolved:
        raise SimError(f"{repo_path} resolves git metadata outside repo_root; pass a standalone repository root")
    return repo_path


def _ignored_repo_prefixes(repo_root: Path, store: Path, state_dir: Path) -> tuple[str, ...]:
    repo_res = repo_root.resolve()
    prefixes: list[str] = []
    for cand in (store, state_dir):
        abs_c = cand if cand.is_absolute() else (Path.cwd() / cand)
        try:
            rel = abs_c.resolve().relative_to(repo_res)
        except (OSError, ValueError):
            continue
        rel_str = rel.as_posix().strip("/")
        if rel_str and rel_str != ".":
            prefixes.append(rel_str)
    return tuple(prefixes)


def _validate_ignore_dirty(ignore_dirty: Sequence[Path | str]) -> tuple[str, ...]:
    if isinstance(ignore_dirty, (str, bytes, os.PathLike)):
        raise SimError("ignore_dirty must be a sequence of paths")
    cleaned: list[str] = []
    for item in ignore_dirty:
        if item is None:
            continue
        if not isinstance(item, (str, os.PathLike)):
            raise SimError(f"ignore_dirty entry {item!r} must be a path")
        raw = os.fspath(item)
        if not isinstance(raw, str) or "\x00" in raw:
            raise SimError(f"ignore_dirty entry {item!r} must be a string path without NUL bytes")
        if raw:
            cleaned.append(raw)
    return tuple(cleaned)


def _ignored_repo_files(
    repo_root: Path,
    results_path: Path | None = None,
    ignore_dirty: Sequence[Path | str] = (),
) -> frozenset[str]:
    ignored: set[str] = set(_GENERATED_REPORT_FILES)
    repo_res = repo_root.resolve()
    candidates: list[Path | str] = []
    if results_path is not None:
        candidates.append(results_path)
    candidates.extend(_validate_ignore_dirty(ignore_dirty))

    for cand in candidates:
        cand_p = Path(cand)
        rel: Path | None = None
        if cand_p.is_absolute():
            try:
                rel = cand_p.resolve().relative_to(repo_res)
            except (OSError, ValueError):
                rel = None
        else:
            for base in (Path.cwd(), repo_res):
                try:
                    rel = (base / cand_p).resolve().relative_to(repo_res)
                    break
                except (OSError, ValueError):
                    continue
        if rel is not None:
            rel_str = rel.as_posix().strip("/")
            if rel_str and rel_str != ".":
                ignored.add(rel_str)
    return frozenset(ignored)


def _is_ignored_rel(rel_path: str, prefixes: Sequence[str], ignored_files: frozenset[str] = frozenset()) -> bool:
    if rel_path in ignored_files:
        return True
    for pref in prefixes:
        if rel_path == pref or rel_path.startswith(pref + "/"):
            return True
    return False


def _validate_exact_git_rel_path(rel_path: Any) -> tuple[str, list[str]]:
    """Validate an exact repo-relative Git path without collapsing whitespace."""

    if (
        type(rel_path) is not str
        or not rel_path
        or len(rel_path) > 4096
        or "\\" in rel_path
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in rel_path)
    ):
        raise SimError(f"invalid repository path {rel_path!r}")
    if rel_path.startswith(("/", "~")) or Path(rel_path).is_absolute() or re.match(r"^[A-Za-z]:", rel_path):
        raise SimError(f"repository path {rel_path!r} must be relative")
    parts = rel_path.split("/")
    if not parts or any(not seg or seg in (".", "..") or "/" in seg or "\\" in seg for seg in parts):
        raise SimError(f"repository path {rel_path!r} contains invalid segments")
    return rel_path, parts


def _hash_worktree_file(root_fd: int, rel_path: str) -> tuple[bool, str | None, str]:
    """Return ``(exists, sha256_or_None, kind)`` for exact ``rel_path`` safely inside ``root_fd``."""

    try:
        _, parts = _validate_exact_git_rel_path(rel_path)
    except SimError:
        return False, None, "invalid"
    cur_fd = root_fd
    opened: list[int] = []
    try:
        for seg in parts[:-1]:
            try:
                nxt = os.open(seg, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
            except FileNotFoundError:
                return False, None, "absent"
            except OSError:
                return False, None, "inaccessible"
            opened.append(nxt)
            cur_fd = nxt
        leaf = parts[-1]
        try:
            st = os.lstat(leaf, dir_fd=cur_fd)
        except FileNotFoundError:
            return False, None, "absent"
        except OSError:
            return False, None, "inaccessible"
        if stat.S_ISLNK(st.st_mode):
            return True, None, "symlink"
        if not stat.S_ISREG(st.st_mode):
            return True, None, "non_regular"
        try:
            fd = os.open(leaf, _FILE_READ_FLAGS, dir_fd=cur_fd)
        except OSError:
            return False, None, "inaccessible"
        with os.fdopen(fd, "rb") as handle:
            fst = os.fstat(handle.fileno())
            if not stat.S_ISREG(fst.st_mode):
                return True, None, "non_regular"
            if fst.st_size > _MAX_WORKTREE_HASH_BYTES:
                return True, None, "oversized"
            hasher = hashlib.sha256()
            total = 0
            while True:
                chunk = handle.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > _MAX_WORKTREE_HASH_BYTES:
                    return True, None, "oversized"
                hasher.update(chunk)
            return True, hasher.hexdigest(), "regular"
    finally:
        for fd in reversed(opened):
            os.close(fd)


def _head_blob_info(repo: Path, head_sha: str | None, rel_path: str) -> tuple[bool, str | None, str | None]:
    """Return ``(head_exists, head_sha256, head_blob_oid)`` for ``HEAD:<rel_path>``."""

    if not head_sha:
        return False, None, None
    spec = f"HEAD:{rel_path}"
    rc, oid_raw = _run_git_safe(repo, ["rev-parse", "--verify", "-q", spec], allow_failure=True)
    if rc != 0:
        return False, None, None
    blob_oid = oid_raw.decode("ascii", errors="replace").strip()
    if not blob_oid:
        return False, None, None
    rc_sz, sz_raw = _run_git_safe(repo, ["cat-file", "-s", blob_oid], allow_failure=True)
    if rc_sz != 0:
        return True, None, blob_oid
    try:
        blob_size = int(sz_raw.decode("ascii").strip())
    except ValueError:
        return True, None, blob_oid
    if blob_size > _MAX_WORKTREE_HASH_BYTES:
        return True, None, blob_oid
    rc_cat, blob_bytes = _run_git_safe(repo, ["cat-file", "-p", blob_oid], allow_failure=True)
    if rc_cat != 0:
        return True, None, blob_oid
    return True, hashlib.sha256(blob_bytes).hexdigest(), blob_oid


def _parse_porcelain_z(raw: bytes) -> list[tuple[str, str]]:
    """Parse ``git status --porcelain=v1 -z -uall`` into ``[(xy_status, path), ...]``."""

    entries: list[tuple[str, str]] = []
    tokens = raw.split(b"\x00")
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if not tok:
            continue
        if len(tok) < 4 or tok[2:3] != b" ":
            continue
        xy = tok[:2].decode("ascii", errors="replace")
        path = tok[3:].decode("utf-8", errors="replace")
        entries.append((xy, path))
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            if i < len(tokens) and tokens[i]:
                old_path = tokens[i].decode("utf-8", errors="replace")
                entries.append((xy, old_path))
                i += 1
    return entries


def _inspect_git_state(
    repo_root: Path | None,
    *,
    store: Path,
    state_dir: Path,
    results_path: Path | None = None,
    ignore_dirty: Sequence[Path | str] = (),
    require_git: bool = False,
) -> dict[str, Any]:
    if repo_root is None:
        if require_git:
            raise SimError("repo_root is required to verify git revert state")
        return {"is_git": False, "head_sha": None, "dirty_files": [], "has_unverifiable_dirty_paths": False}

    repo_path = Path(repo_root)
    try:
        st = os.lstat(repo_path)
    except OSError as exc:
        raise SimError(f"repository path {repo_path} does not exist") from exc
    if stat.S_ISLNK(st.st_mode):
        raise SimError(f"repository path {repo_path} is a symbolic link; pass the real directory")
    if not stat.S_ISDIR(st.st_mode):
        raise SimError(f"repository path {repo_path} is not a directory")
    if not require_git:
        try:
            os.lstat(repo_path / ".git")
        except FileNotFoundError:
            return {"is_git": False, "head_sha": None, "dirty_files": [], "has_unverifiable_dirty_paths": False}

    validated = _validate_git_repo(repo_path)
    rc_head, head_raw = _run_git_safe(validated, ["rev-parse", "--verify", "HEAD"], allow_failure=True)
    head_sha = head_raw.decode("ascii", errors="replace").strip() if rc_head == 0 else None

    _, status_raw = _run_git_safe(validated, ["status", "--porcelain=v1", "-z", "-uall"])
    ignored_prefixes = _ignored_repo_prefixes(validated, store, state_dir)
    ignored_files = _ignored_repo_files(validated, results_path, ignore_dirty=ignore_dirty)

    root_fd = _open_dir_chain(validated)
    dirty_files: list[dict[str, Any]] = []
    seen: set[str] = set()
    has_unverifiable_dirty_paths = False
    try:
        for xy, raw_rel in _parse_porcelain_z(status_raw):
            rel = raw_rel.rstrip("/")
            if not rel or rel in seen or _is_ignored_rel(rel, ignored_prefixes, ignored_files):
                continue
            try:
                exact_rel, _ = _validate_exact_git_rel_path(rel)
            except SimError:
                has_unverifiable_dirty_paths = True
                continue
            if exact_rel in seen or _is_ignored_rel(exact_rel, ignored_prefixes, ignored_files):
                continue
            seen.add(exact_rel)
            wt_exists, wt_sha256, wt_kind = _hash_worktree_file(root_fd, exact_rel)
            head_exists, head_sha256, head_blob_oid = _head_blob_info(validated, head_sha, exact_rel)
            dirty_files.append({
                "path": exact_rel,
                "status": xy,
                "wt_exists": wt_exists,
                "wt_sha256": wt_sha256,
                "wt_kind": wt_kind,
                "head_exists": head_exists,
                "head_sha256": head_sha256,
                "head_blob_oid": head_blob_oid,
            })
    finally:
        os.close(root_fd)

    dirty_files.sort(key=lambda item: item["path"])
    return {
        "is_git": True,
        "head_sha": head_sha,
        "dirty_files": dirty_files,
        "has_unverifiable_dirty_paths": has_unverifiable_dirty_paths,
    }


def _verify_exact_revert(
    repo_root: Path,
    *,
    store: Path,
    state_dir: Path,
    recorded_head_sha: str | None,
    recorded_dirty_files: Sequence[Mapping[str, Any]],
    has_unverifiable_dirty_paths: bool = False,
) -> tuple[bool, str, dict[str, Any]]:
    """Verify HEAD unchanged AND every recorded dirty file matches HEAD (or deleted if untracked)."""

    if recorded_head_sha is not None and not isinstance(recorded_head_sha, str):
        raise SimError("corrupt regression journal: head_sha must be a string or null")
    if not isinstance(recorded_dirty_files, (list, tuple)):
        raise SimError("corrupt regression journal: dirty_files must be a list")
    if not recorded_head_sha:
        return False, "cannot verify revert: no baseline HEAD SHA was recorded when the regression occurred", {}
    if has_unverifiable_dirty_paths:
        return False, "cannot verify revert: working tree contained unsupported dirty path(s)", {}
    if not recorded_dirty_files:
        return False, "cannot verify revert: no dirty working-tree files were recorded when the regression occurred", {}

    validated_entries: list[tuple[str, Mapping[str, Any]]] = []
    for entry in recorded_dirty_files:
        if not isinstance(entry, Mapping) or "path" not in entry:
            raise SimError("corrupt dirty_files entry in capture journal")
        exact_rel, _ = _validate_exact_git_rel_path(entry["path"])
        validated_entries.append((exact_rel, entry))

    validated = _validate_git_repo(repo_root)
    rc_head, head_raw = _run_git_safe(validated, ["rev-parse", "--verify", "HEAD"], allow_failure=True)
    current_head = head_raw.decode("ascii", errors="replace").strip() if rc_head == 0 else None
    if current_head != recorded_head_sha:
        return (
            False,
            f"HEAD changed from {recorded_head_sha[:12]} to {(current_head or 'none')[:12]}; refusing to guess revert",
            {"recorded_head_sha": recorded_head_sha, "current_head_sha": current_head},
        )

    _, status_raw = _run_git_safe(validated, ["status", "--porcelain=v1", "-z", "-uall"])
    ignored_prefixes = _ignored_repo_prefixes(validated, store, state_dir)
    ignored_files = _ignored_repo_files(validated)
    currently_dirty = {
        raw_rel.rstrip("/")
        for _, raw_rel in _parse_porcelain_z(status_raw)
        if raw_rel.rstrip("/") and not _is_ignored_rel(raw_rel.rstrip("/"), ignored_prefixes, ignored_files)
    }

    root_fd = _open_dir_chain(validated)
    unreverted: list[dict[str, Any]] = []
    try:
        for rel, entry in validated_entries:
            wt_exists, wt_sha256, wt_kind = _hash_worktree_file(root_fd, rel)
            if entry.get("head_exists"):
                expected_sha = entry.get("head_sha256")
                if not expected_sha or not wt_exists or wt_kind != "regular" or wt_sha256 != expected_sha:
                    unreverted.append({"path": rel, "reason": "working_tree_differs_from_HEAD"})
                elif rel in currently_dirty:
                    unreverted.append({"path": rel, "reason": "still_dirty_in_git_index"})
            else:
                if wt_kind != "absent" or rel in currently_dirty:
                    reason = (
                        "untracked_file_inaccessible"
                        if wt_kind == "inaccessible"
                        else "untracked_file_still_present"
                    )
                    unreverted.append({"path": rel, "reason": reason})
    finally:
        os.close(root_fd)

    if unreverted:
        paths_txt = ", ".join(item["path"] for item in unreverted[:5])
        return (
            False,
            f"recorded candidate change is not cleanly reverted ({paths_txt})",
            {"unreverted": unreverted},
        )

    return True, "all recorded candidate files match HEAD and HEAD is unchanged", {"head_sha": current_head}


# -- state helpers ------------------------------------------------------------


def _default_state() -> dict[str, Any]:
    return {
        "schema": CAPTURE_STATE_SCHEMA,
        "baseline": None,
        "pending_prediction": None,
        "latest_pending_run_id": None,
        "next_run_seq": 1,
        "runs": [],
    }


def _journal_seq(journal: Mapping[str, Any]) -> int:
    raw_seq = journal.get("seq")
    return raw_seq if type(raw_seq) is int and raw_seq >= 0 else 0


def _journal_order_key(run_id: str, journal: Mapping[str, Any]) -> tuple[int, str, str]:
    return (_journal_seq(journal), str(journal.get("created_at") or ""), run_id)


def _load_state(state_fd: int) -> dict[str, Any]:
    loaded = _read_json_in_dir(state_fd, "state.json")
    if loaded is None:
        return _default_state()
    if loaded.get("schema") != CAPTURE_STATE_SCHEMA:
        raise SimError(f"unsupported capture state schema: {loaded.get('schema')!r}")
    return loaded


def _save_state(state_fd: int, state: Mapping[str, Any]) -> None:
    _atomic_write_json(state_fd, "state.json", state)


def _write_baseline(state_fd: int, ingested: Mapping[str, Any], *, initialized_at: str | None = None) -> dict[str, Any]:
    now = utc()
    parsed = ingested["parsed"]
    _atomic_write_bytes(
        state_fd,
        "baseline.eval.json",
        ingested["doc_bytes"],
        times_ns=(ingested["atime_ns"], ingested["mtime_ns"]),
    )
    meta = {
        "file": "baseline.eval.json",
        "source_sha256": ingested["source_sha256"],
        "results_time": ingested["results_time"],
        "results_time_from": ingested["results_time_from"],
        "evaluator": parsed["evaluator"],
        "benchmark": parsed["benchmark"],
        "case_count": len(parsed["cases"]),
        "initialized_at": initialized_at or now,
        "updated_at": now,
    }
    _atomic_write_json(state_fd, "baseline_meta.json", meta)
    return meta


def _read_eval_pair_via_temp(
    *,
    cand_bytes: bytes,
    cand_times_ns: tuple[int, int],
    base_bytes: bytes,
    base_times_ns: tuple[int, int],
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="wisemem-capture-cmp-") as td:
        td_path = Path(td)
        cand_p = td_path / "candidate.eval.json"
        base_p = td_path / "baseline.eval.json"
        cand_p.write_bytes(cand_bytes)
        base_p.write_bytes(base_bytes)
        os.utime(cand_p, ns=cand_times_ns)
        os.utime(base_p, ns=base_times_ns)
        return read_eval_json(cand_p, base_p)


def _load_run_journal(runs_fd: int, run_id: str) -> dict[str, Any] | None:
    if not _RUN_ID_RE.fullmatch(run_id):
        raise SimError(f"invalid run_id {run_id!r}")
    return _read_json_in_dir(runs_fd, f"{run_id}.json")


def _scan_run_journals(runs_fd: int, state: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Return every valid run journal in ``runs/`` (reconciling unindexed journals on disk)."""

    indexed_order: list[str] = []
    seen: set[str] = set()
    for rid in state.get("runs") or []:
        if isinstance(rid, str) and _RUN_ID_RE.fullmatch(rid) and rid not in seen:
            seen.add(rid)
            indexed_order.append(rid)

    unindexed: list[tuple[str, dict[str, Any]]] = []
    discovered: dict[str, dict[str, Any]] = {}
    for rid in indexed_order:
        try:
            journal = _load_run_journal(runs_fd, rid)
        except OSError as exc:
            raise SimError(f"could not read run journal {rid}.json in state_dir/runs: {exc}") from exc
        if journal is not None:
            discovered[rid] = journal

    try:
        entries = sorted(os.listdir(runs_fd))
    except OSError as exc:
        raise SimError(f"could not list run journals in state_dir/runs: {exc}") from exc

    for entry in entries:
        if not entry.endswith(".json"):
            continue
        rid = entry[:-5]
        if not _RUN_ID_RE.fullmatch(rid) or rid in discovered:
            continue
        try:
            st = os.lstat(entry, dir_fd=runs_fd)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise SimError(f"could not inspect run journal {entry} in state_dir/runs: {exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise SimError(f"{entry} in state_dir/runs is a symbolic link")
        if not stat.S_ISREG(st.st_mode):
            continue
        try:
            journal = _load_run_journal(runs_fd, rid)
        except OSError as exc:
            raise SimError(f"could not read run journal {entry} in state_dir/runs: {exc}") from exc
        if journal is not None:
            discovered[rid] = journal
            unindexed.append((rid, journal))

    unindexed.sort(key=lambda item: _journal_order_key(item[0], item[1]))
    ordered_ids = [rid for rid in indexed_order if rid in discovered] + [rid for rid, _ in unindexed]
    return [(rid, discovered[rid]) for rid in ordered_ids]


def _next_run_seq(state_fd: int, state: Mapping[str, Any]) -> int:
    max_seq = 0
    raw_next = state.get("next_run_seq")
    if type(raw_next) is int and raw_next > 1:
        max_seq = max(max_seq, raw_next - 1)
    try:
        runs_fd = os.open("runs", _DIR_OPEN_FLAGS, dir_fd=state_fd)
    except FileNotFoundError:
        return max_seq + 1
    try:
        for _rid, journal in _scan_run_journals(runs_fd, state):
            jseq = _journal_seq(journal)
            if jseq > max_seq:
                max_seq = jseq
    finally:
        os.close(runs_fd)
    return max_seq + 1


def _find_latest_pending_run(state_fd: int, state: Mapping[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    try:
        runs_fd = os.open("runs", _DIR_OPEN_FLAGS, dir_fd=state_fd)
    except FileNotFoundError:
        return None, None
    try:
        scanned = _scan_run_journals(runs_fd, state)
        by_id = {rid: journal for rid, journal in scanned}
        pending = [(rid, j) for rid, j in scanned if j.get("status") == "pending_regression"]
        if not pending:
            return None, None
        indexed_set = {rid for rid in (state.get("runs") or []) if isinstance(rid, str)}
        latest = state.get("latest_pending_run_id")
        if isinstance(latest, str) and latest in by_id and by_id[latest].get("status") == "pending_regression":
            latest_j = by_id[latest]
            latest_seq = _journal_seq(latest_j)
            latest_key = _journal_order_key(latest, latest_j)
            newer = [
                (rid, j)
                for rid, j in pending
                if rid != latest
                and (
                    _journal_seq(j) > latest_seq
                    or (
                        rid not in indexed_set
                        and _journal_seq(j) == latest_seq
                        and (
                            str(j.get("created_at") or "") > str(latest_j.get("created_at") or "")
                            or (latest_seq == 0 and _journal_order_key(rid, j) >= latest_key)
                        )
                    )
                )
            ]
            if newer:
                return max(newer, key=lambda item: _journal_order_key(item[0], item[1]))
            return latest, latest_j
        return max(pending, key=lambda item: _journal_order_key(item[0], item[1]))
    finally:
        os.close(runs_fd)


def _reconcile_state_runs(state_fd: int, state: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    """Reconcile ``state['runs']``, ``next_run_seq``, ``latest_pending_run_id``, and bound ``pending_prediction``."""

    try:
        runs_fd = os.open("runs", _DIR_OPEN_FLAGS, dir_fd=state_fd)
    except FileNotFoundError:
        state["latest_pending_run_id"] = None
        return None, None
    try:
        scanned = _scan_run_journals(runs_fd, state)
    finally:
        os.close(runs_fd)

    # Determine latest pending run BEFORE updating state['runs'] so crash-orphaned unindexed runs are detected.
    latest_id, latest_j = _find_latest_pending_run(state_fd, state)

    state["runs"] = [rid for rid, _ in scanned]
    max_seq = 0
    raw_next = state.get("next_run_seq")
    if type(raw_next) is int and raw_next > 1:
        max_seq = max(max_seq, raw_next - 1)
    bound_attempt_ids: set[str] = set()
    for _rid, journal in scanned:
        jseq = _journal_seq(journal)
        if jseq > max_seq:
            max_seq = jseq
        aid = journal.get("attempt_id")
        if isinstance(aid, str) and aid:
            bound_attempt_ids.add(aid)
    state["next_run_seq"] = max_seq + 1

    # R2-01: clear active pending_prediction if ANY run journal (pending or finalized) already binds it.
    pend = state.get("pending_prediction")
    if isinstance(pend, Mapping):
        pend_id = pend.get("attempt_id")
        if isinstance(pend_id, str) and pend_id in bound_attempt_ids:
            state["pending_prediction"] = None

    state["latest_pending_run_id"] = latest_id
    return latest_id, latest_j


def _measure_attempt_cas(
    store: Path,
    expected_attempt: Mapping[str, Any],
    *,
    reading: Mapping[str, Any],
    kept: bool,
    note: str = "",
) -> dict[str, Any]:
    """Atomically commit a measurement inside the core store lock ONLY if ``expected_attempt`` is unchanged."""

    if not store.exists():
        raise SimError(f"no attempt {expected_attempt['id']} in {store}")
    note_clean = short_text(note, what="--note") if note else ""
    expected_etag = attempt_sha256(expected_attempt)
    now = _core.utc()
    candidate: dict[str, Any] = {
        "schema": expected_attempt["schema"],
        "id": expected_attempt["id"],
        "problem": expected_attempt["problem"],
        "what": expected_attempt["what"],
        "files": list(expected_attempt["files"]),
        "predicted": list(expected_attempt["predicted"]),
        "predicted_at": expected_attempt["predicted_at"],
        "measured": {
            "at": now,
            "setting": reading["setting"],
            "results_sha256": reading["results_sha256"],
            "baseline_sha256": reading["baseline_sha256"],
            "results_time": reading["results_time"],
            "results_time_from": reading["results_time_from"],
            "prediction_written_after_results": reading["results_time"] < expected_attempt["predicted_at"],
            **score(expected_attempt["predicted"], reading),
        },
        "decided": {"kept": bool(kept), "at": now, "note": note_clean},
    }
    validated = validate_attempt(candidate)
    try:
        import_attempt(store, validated, expected_sha256=expected_etag, allow_create=False)
    except ConflictError as exc:
        raise ConflictError(
            f"attempt {expected_attempt['id']} was amended, measured, or withdrawn concurrently; "
            "refusing to commit stale decision"
        ) from exc
    return validated


def _pending_prediction_identity(pending: Mapping[str, Any]) -> tuple[Any, ...]:
    return (
        SCHEMA,
        str(pending.get("attempt_id") or ""),
        str(pending.get("problem") or ""),
        str(pending.get("what") or ""),
        tuple(pending.get("files") or ()),
        tuple(pending.get("predicted") or ()),
        str(pending.get("started_at") or ""),
    )


def _verify_run_snapshots(runs_fd: int, target_run_id: str, journal: Mapping[str, Any]) -> dict[str, Any]:
    """Require both per-run immutable snapshots and verify digests, timestamps, and regressed cases."""

    cand_fname = f"{target_run_id}.candidate.eval.json"
    base_fname = f"{target_run_id}.baseline.eval.json"
    if journal.get("candidate_file") is not None and journal.get("candidate_file") != cand_fname:
        raise SimError(
            f"capture run {target_run_id} journal candidate_file {journal.get('candidate_file')!r} "
            f"does not match expected {cand_fname!r}"
        )
    if journal.get("baseline_file") is not None and journal.get("baseline_file") != base_fname:
        raise SimError(
            f"capture run {target_run_id} journal baseline_file {journal.get('baseline_file')!r} "
            f"does not match expected {base_fname!r}"
        )

    cand_snap = _read_bytes_in_dir(runs_fd, cand_fname)
    if cand_snap is None:
        raise SimError(f"missing immutable candidate snapshot {cand_fname} for run {target_run_id}")
    base_snap = _read_bytes_in_dir(runs_fd, base_fname)
    if base_snap is None:
        raise SimError(f"missing immutable baseline snapshot {base_fname} for run {target_run_id}")

    cand_bytes, cand_atime_ns, cand_mtime_ns = cand_snap
    base_bytes, base_atime_ns, base_mtime_ns = base_snap

    cand_raw_sha = hashlib.sha256(cand_bytes).hexdigest()
    base_raw_sha = hashlib.sha256(base_bytes).hexdigest()
    exp_cand_raw_sha = journal.get("candidate_raw_sha256")
    exp_base_raw_sha = journal.get("baseline_raw_sha256")
    if exp_cand_raw_sha is not None and cand_raw_sha != exp_cand_raw_sha:
        raise SimError(
            f"candidate snapshot integrity mismatch for run {target_run_id}: "
            f"expected raw sha256 {exp_cand_raw_sha}, got {cand_raw_sha}"
        )
    if exp_base_raw_sha is not None and base_raw_sha != exp_base_raw_sha:
        raise SimError(
            f"baseline snapshot integrity mismatch for run {target_run_id}: "
            f"expected raw sha256 {exp_base_raw_sha}, got {base_raw_sha}"
        )

    reading = _read_eval_pair_via_temp(
        cand_bytes=cand_bytes,
        cand_times_ns=(cand_atime_ns, cand_mtime_ns),
        base_bytes=base_bytes,
        base_times_ns=(base_atime_ns, base_mtime_ns),
    )

    exp_cand_sha = journal.get("candidate_sha256")
    exp_base_sha = journal.get("baseline_sha256")
    if not exp_cand_sha or reading["results_sha256"] != exp_cand_sha:
        raise SimError(
            f"candidate evidence sha256 mismatch for run {target_run_id}: "
            f"expected {exp_cand_sha!r}, got {reading['results_sha256']!r}"
        )
    if not exp_base_sha or reading["baseline_sha256"] != exp_base_sha:
        raise SimError(
            f"baseline evidence sha256 mismatch for run {target_run_id}: "
            f"expected {exp_base_sha!r}, got {reading['baseline_sha256']!r}"
        )
    exp_res_time = journal.get("results_time")
    if not exp_res_time or reading["results_time"] != exp_res_time:
        raise SimError(
            f"candidate evidence results_time mismatch for run {target_run_id}: "
            f"expected {exp_res_time!r}, got {reading['results_time']!r}"
        )
    exp_res_time_from = journal.get("results_time_from")
    if exp_res_time_from is not None and reading["results_time_from"] != exp_res_time_from:
        raise SimError(
            f"candidate evidence results_time_from mismatch for run {target_run_id}: "
            f"expected {exp_res_time_from!r}, got {reading['results_time_from']!r}"
        )
    exp_regressed = sorted(r["id"] for r in (journal.get("regressed") or []) if isinstance(r, Mapping) and "id" in r)
    if sorted(reading["regressed"]) != exp_regressed:
        raise SimError(
            f"regressed case set mismatch for run {target_run_id}: "
            f"expected {exp_regressed}, got {sorted(reading['regressed'])}"
        )
    return reading


def _journal_prediction_identity(journal: Mapping[str, Any]) -> tuple[Any, ...]:
    """Construct the exact ``_prediction_identity`` tuple checkpointed inside ``journal``."""

    files = journal.get("files")
    predicted = journal.get("predicted")
    return (
        SCHEMA,
        journal.get("attempt_id"),
        journal.get("problem"),
        journal.get("what"),
        tuple(files) if isinstance(files, list) else None,
        tuple(predicted) if isinstance(predicted, list) else None,
        journal.get("predicted_at"),
    )


def _check_prediction_match(existing: Mapping[str, Any], journal: Mapping[str, Any]) -> list[str]:
    """Verify ``_prediction_identity(existing)`` matches ``journal``'s checkpointed prediction fields.

    Applies to BOTH pre-registered and retrospective checkpointed runs so externally
    amended predictions can never be silently attached to stale regression evidence.
    """

    mismatches: list[str] = []
    if existing.get("id") != journal.get("attempt_id"):
        mismatches.append("prediction attempt_id mismatch")
    if existing.get("problem") != journal.get("problem"):
        mismatches.append("prediction problem changed")
    if existing.get("what") != journal.get("what"):
        mismatches.append("prediction what changed")
    if not isinstance(journal.get("files"), list) or list(existing.get("files") or []) != list(journal.get("files") or []):
        mismatches.append("prediction files changed")
    if not isinstance(journal.get("predicted"), list) or list(existing.get("predicted") or []) != list(journal.get("predicted") or []):
        mismatches.append("prediction predicted cases changed")
    if not journal.get("predicted_at") or existing.get("predicted_at") != journal.get("predicted_at"):
        mismatches.append("prediction predicted_at changed")
    if not mismatches and _prediction_identity(existing) != _journal_prediction_identity(journal):
        mismatches.append("prediction identity mismatch")
    return mismatches


def _check_measured_recovery_match(existing: Mapping[str, Any], journal: Mapping[str, Any]) -> list[str]:
    """Return mismatch descriptions when an already-measured store attempt conflicts with ``journal``."""

    mismatches: list[str] = []
    decided = existing.get("decided")
    measured = existing.get("measured")
    if not isinstance(decided, Mapping) or decided.get("kept") is not False:
        mismatches.append("decided.kept is not False")
    if not isinstance(measured, Mapping):
        mismatches.append("measured block missing")
        return mismatches

    if measured.get("results_sha256") != journal.get("candidate_sha256"):
        mismatches.append(
            f"results_sha256 mismatch ({measured.get('results_sha256')!r} != {journal.get('candidate_sha256')!r})"
        )
    if measured.get("baseline_sha256") != journal.get("baseline_sha256"):
        mismatches.append(
            f"baseline_sha256 mismatch ({measured.get('baseline_sha256')!r} != {journal.get('baseline_sha256')!r})"
        )
    if journal.get("results_time") is not None and measured.get("results_time") != journal.get("results_time"):
        mismatches.append(
            f"results_time mismatch ({measured.get('results_time')!r} != {journal.get('results_time')!r})"
        )
    stored_reg = sorted(r["id"] for r in (measured.get("regressed") or []) if isinstance(r, Mapping) and "id" in r)
    journal_reg = sorted(r["id"] for r in (journal.get("regressed") or []) if isinstance(r, Mapping) and "id" in r)
    if stored_reg != journal_reg:
        mismatches.append(f"regressed set mismatch ({stored_reg} != {journal_reg})")

    mismatches.extend(_check_prediction_match(existing, journal))
    return mismatches


# -- public operations --------------------------------------------------------


def capture_start(
    store: Path,
    *,
    state_dir: Path,
    problem: str,
    what: str,
    files: Sequence[str],
    predicted: Sequence[str],
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Honestly pre-register a prediction in ``--store`` and stage it in ``state_dir``."""

    store = Path(store)
    state_dir = Path(state_dir)
    _validate_state_dir_separation(store, state_dir)

    with _locked_state_dir(state_dir, create=True) as (state_fd, _canon):
        assert state_fd is not None
        git_info = _inspect_git_state(repo_root, store=store, state_dir=state_dir, require_git=False)
        attempt = predict(store, problem=problem, what=what, files=files, predicted=predicted)
        state = _load_state(state_fd)
        pending = {
            "attempt_id": attempt["id"],
            "problem": attempt["problem"],
            "what": attempt["what"],
            "files": list(attempt["files"]),
            "predicted": list(attempt["predicted"]),
            "head_sha": git_info["head_sha"],
            "started_at": attempt["predicted_at"],
        }
        state["pending_prediction"] = pending
        _save_state(state_fd, state)

    return {
        "schema": CAPTURE_STATE_SCHEMA,
        "status": "started",
        "attempt_id": attempt["id"],
        "pending_prediction": pending,
        "attempt": attempt,
    }


def capture_test(
    store: Path,
    *,
    state_dir: Path,
    results: Path,
    fmt: str = "eval-json",
    repo_root: Path | None = None,
    ignore_dirty: Sequence[Path | str] = (),
    benchmark: str = "",
    evaluator_id: str = "",
    revision: str = "",
    auto_keep: bool = False,
    reset_baseline: bool = False,
    problem: str | None = None,
    model_override: str | None = None,
    harness_override: str | None = None,
    allow_home_config: bool = True,
) -> dict[str, Any]:
    """Ingest one test run, compare against immutable baseline, and stage regressions or clean outcomes."""

    store = Path(store)
    state_dir = Path(state_dir)
    results = Path(results)
    _validate_state_dir_separation(store, state_dir)
    clean_ignore_dirty = _validate_ignore_dirty(ignore_dirty)
    if problem is not None:
        if not isinstance(problem, str) or not PROBLEM_RE.fullmatch(problem):
            raise SimError("--problem is a short slug such as flaky-retry-on-timeout (a-z, 0-9, hyphens)")

    ingested = _ingest_single_run(
        results,
        fmt=fmt,
        benchmark=benchmark,
        evaluator_id=evaluator_id,
        revision=revision,
    )
    detected = detect_runtime(
        repo_root=repo_root,
        model_override=model_override,
        harness_override=harness_override,
        allow_home_config=allow_home_config,
    )

    with _locked_state_dir(state_dir, create=True) as (state_fd, _canon):
        assert state_fd is not None
        state = _load_state(state_fd)
        # Reconcile any unindexed run journals on disk BEFORE binding or auto-keeping pending_prediction (R2-01).
        state_before = json.dumps(state, sort_keys=True)
        _reconcile_state_runs(state_fd, state)
        if json.dumps(state, sort_keys=True) != state_before:
            _save_state(state_fd, state)
        base_read = _read_bytes_in_dir(state_fd, "baseline.eval.json")

        # 1. Initialize or explicitly reset immutable baseline.
        if base_read is None or reset_baseline:
            if ingested["parsed"]["comparison"] is not None:
                raise SimError("baseline run must not carry a 'comparison' field")
            if all(status == SKIP for status in ingested["parsed"]["cases"].values()):
                raise SimError("cannot initialize baseline: every case is a skip")
            baseline_meta = _write_baseline(state_fd, ingested)
            state["baseline"] = baseline_meta
            _save_state(state_fd, state)
            return {
                "schema": CAPTURE_STATE_SCHEMA,
                "status": "baseline_initialized",
                "baseline": baseline_meta,
                "runtime": detected,
            }

        base_bytes, base_atime_ns, base_mtime_ns = base_read
        # 2. Full core comparison against immutable baseline (refuses incomparable runs cleanly).
        reading = _read_eval_pair_via_temp(
            cand_bytes=ingested["doc_bytes"],
            cand_times_ns=(ingested["atime_ns"], ingested["mtime_ns"]),
            base_bytes=base_bytes,
            base_times_ns=(base_atime_ns, base_mtime_ns),
        )

        pending_pred = state.get("pending_prediction")
        matching_pred: dict[str, Any] | None = None
        if isinstance(pending_pred, Mapping) and pending_pred.get("attempt_id"):
            # Reload live attempt from --store: clear if measured/withdrawn, or sync if amended externally.
            existing_attempts = load_attempts(store)
            matching_pred = next((a for a in existing_attempts if a["id"] == pending_pred["attempt_id"]), None)
            if matching_pred is None or matching_pred.get("measured") is not None:
                pending_pred = None
                matching_pred = None
                state["pending_prediction"] = None
                _save_state(state_fd, state)
            elif _prediction_identity(matching_pred) != _pending_prediction_identity(pending_pred):
                synced_pending = {
                    "attempt_id": matching_pred["id"],
                    "problem": matching_pred["problem"],
                    "what": matching_pred["what"],
                    "files": list(matching_pred["files"]),
                    "predicted": list(matching_pred["predicted"]),
                    "head_sha": pending_pred.get("head_sha"),
                    "started_at": matching_pred["predicted_at"],
                }
                pending_pred = synced_pending
                state["pending_prediction"] = synced_pending
                _save_state(state_fd, state)
        active_predicted: list[str] = list(matching_pred["predicted"]) if matching_pred is not None else []
        scored = score(active_predicted, reading)

        # 3. Restored-to-baseline protection (scans runs/ including any unindexed pending journal).
        latest_pending_id, _ = _find_latest_pending_run(state_fd, state)
        if (
            latest_pending_id is not None
            and reading["before"] == reading["after"]
            and not scored["fixed"]
            and not scored["regressed"]
            and not scored["also_improved"]
        ):
            return {
                "schema": CAPTURE_STATE_SCHEMA,
                "status": "restored_to_baseline",
                "pending_run_id": latest_pending_id,
                "baseline_promoted": False,
                "summary": {
                    "fixed": 0,
                    "regressed": 0,
                    "also_improved": 0,
                    "counts": scored["counts"],
                },
                "runtime": detected,
            }

        # 4. Regression detected (full core semantics) -> write immutable run journal.
        if scored["regressed"]:
            git_info = _inspect_git_state(
                repo_root,
                store=store,
                state_dir=state_dir,
                results_path=results,
                ignore_dirty=clean_ignore_dirty,
                require_git=False,
            )
            run_seq = _next_run_seq(state_fd, state)
            run_id = f"run-{utc().replace(':', '').replace('-', '')}-{uuid.uuid4().hex[:8]}"
            runs_fd = _ensure_runs_dir_fd(state_fd)
            cand_fname = f"{run_id}.candidate.eval.json"
            base_fname = f"{run_id}.baseline.eval.json"
            wrote_cand = False
            wrote_base = False
            try:
                has_pre_reg = matching_pred is not None
                dirty_paths = [d["path"] for d in git_info["dirty_files"]]
                journal: dict[str, Any] = {
                    "schema": CAPTURE_RUN_SCHEMA,
                    "run_id": run_id,
                    "seq": run_seq,
                    "status": "pending_regression",
                    "created_at": utc(),
                    "baseline_file": base_fname,
                    "candidate_file": cand_fname,
                    "baseline_sha256": reading["baseline_sha256"],
                    "candidate_sha256": reading["results_sha256"],
                    "baseline_raw_sha256": hashlib.sha256(base_bytes).hexdigest(),
                    "candidate_raw_sha256": hashlib.sha256(ingested["doc_bytes"]).hexdigest(),
                    "results_time": reading["results_time"],
                    "results_time_from": reading["results_time_from"],
                    "regressed": scored["regressed"],
                    "fixed": scored["fixed"],
                    "missed": scored["missed"],
                    "also_improved": scored["also_improved"],
                    "counts": scored["counts"],
                    "dirty_files": git_info["dirty_files"],
                    "has_unverifiable_dirty_paths": bool(git_info.get("has_unverifiable_dirty_paths")),
                    "head_sha": git_info["head_sha"],
                    "attempt_id": matching_pred["id"] if has_pre_reg else None,
                    "retrospective": not has_pre_reg,
                    "problem": matching_pred["problem"] if has_pre_reg else problem,
                    "what": matching_pred["what"] if has_pre_reg else None,
                    "files": list(matching_pred["files"]) if has_pre_reg else dirty_paths,
                    "predicted": list(matching_pred["predicted"]) if has_pre_reg else [],
                    "predicted_at": matching_pred["predicted_at"] if has_pre_reg else None,
                    "runtime": detected,
                }
                _atomic_write_bytes(
                    runs_fd,
                    cand_fname,
                    ingested["doc_bytes"],
                    times_ns=(ingested["atime_ns"], ingested["mtime_ns"]),
                )
                wrote_cand = True
                _atomic_write_bytes(
                    runs_fd,
                    base_fname,
                    base_bytes,
                    times_ns=(base_atime_ns, base_mtime_ns),
                )
                wrote_base = True
                _atomic_write_json(runs_fd, f"{run_id}.json", journal)
            except BaseException:
                if wrote_cand:
                    try:
                        os.unlink(cand_fname, dir_fd=runs_fd)
                    except OSError:
                        pass
                if wrote_base:
                    try:
                        os.unlink(base_fname, dir_fd=runs_fd)
                    except OSError:
                        pass
                raise
            finally:
                os.close(runs_fd)

            _reconcile_state_runs(state_fd, state)
            if run_id not in state["runs"]:
                state["runs"].append(run_id)
            state["next_run_seq"] = max(int(state.get("next_run_seq") or 1), run_seq + 1)
            state["latest_pending_run_id"] = run_id
            if matching_pred is not None:
                # Bound to this run journal; clear active pending_prediction to prevent double-binding.
                state["pending_prediction"] = None
            _save_state(state_fd, state)
            return {
                "schema": CAPTURE_STATE_SCHEMA,
                "status": "pending_regression",
                "run_id": run_id,
                "journal": journal,
                "runtime": detected,
            }

        # 5. No regressions: optional auto-keep ONLY when live pre-registered prediction fixed >= 1 case,
        #    committed atomically under the store lock via compare-and-swap on prediction identity.
        if auto_keep and matching_pred is not None and len(scored["fixed"]) >= 1:
            _stamp_runtime_labels(reading, detected)
            measured_attempt = _measure_attempt_cas(
                store,
                matching_pred,
                reading=reading,
                kept=True,
                note="auto-kept by capture-test (0 regressions)",
            )
            promoted = False
            if ingested["parsed"]["comparison"] is None and set(reading["before"]) == set(reading["after"]):
                init_at = (state.get("baseline") or {}).get("initialized_at")
                state["baseline"] = _write_baseline(state_fd, ingested, initialized_at=init_at)
                promoted = True
            state["pending_prediction"] = None
            _save_state(state_fd, state)
            return {
                "schema": CAPTURE_STATE_SCHEMA,
                "status": "auto_kept",
                "attempt_id": measured_attempt["id"],
                "attempt": measured_attempt,
                "baseline_promoted": promoted,
                "runtime": detected,
            }

        # 6. Clean run (not auto-kept): safely promote baseline ONLY when no unmeasured pending
        #    prediction is active, zero fails, no comparison, compatible exact case set, and
        #    explicitly improving or identical.
        promoted = False
        improved_or_identical = (
            bool(scored["fixed"])
            or bool(scored["also_improved"])
            or reading["before"] == reading["after"]
        )
        if (
            matching_pred is None
            and scored["counts"][FAIL] == 0
            and ingested["parsed"]["comparison"] is None
            and set(reading["before"]) == set(reading["after"])
            and improved_or_identical
        ):
            init_at = (state.get("baseline") or {}).get("initialized_at")
            state["baseline"] = _write_baseline(state_fd, ingested, initialized_at=init_at)
            _save_state(state_fd, state)
            promoted = True

        return {
            "schema": CAPTURE_STATE_SCHEMA,
            "status": "clean",
            "baseline_promoted": promoted,
            "summary": {
                "fixed": len(scored["fixed"]),
                "missed": len(scored["missed"]),
                "regressed": 0,
                "also_improved": len(scored["also_improved"]),
                "counts": scored["counts"],
            },
            "runtime": detected,
        }


def capture_revert(
    store: Path,
    *,
    state_dir: Path,
    repo_root: Path | None = None,
    run_id: str | None = None,
    if_reverted: bool = False,
    note: str = "",
    problem: str | None = None,
    allow_retrospective: bool = True,
    model_override: str | None = None,
    harness_override: str | None = None,
    allow_home_config: bool = True,
) -> dict[str, Any]:
    """Finalize a staged pending regression as a dropped attempt in ``--store`` (crash-recoverable)."""

    store = Path(store)
    state_dir = Path(state_dir)
    _validate_state_dir_separation(store, state_dir)
    if problem is not None:
        if not isinstance(problem, str) or not PROBLEM_RE.fullmatch(problem):
            raise SimError("--problem is a short slug such as flaky-retry-on-timeout (a-z, 0-9, hyphens)")
    if note:
        short_text(note, what="--note")
    if run_id is not None and not _RUN_ID_RE.fullmatch(run_id):
        raise SimError(f"invalid run_id {run_id!r}")

    with _locked_state_dir(state_dir, create=False) as (state_fd, _canon):
        if state_fd is None:
            return {
                "schema": CAPTURE_STATE_SCHEMA,
                "status": "noop",
                "reason": "no capture state directory exists",
            }
        state = _load_state(state_fd)

        try:
            runs_fd = os.open("runs", _DIR_OPEN_FLAGS, dir_fd=state_fd)
        except FileNotFoundError:
            return {
                "schema": CAPTURE_STATE_SCHEMA,
                "status": "noop",
                "reason": "no pending regression runs",
            }

        try:
            if run_id is not None:
                journal = _load_run_journal(runs_fd, run_id)
                if journal is None:
                    raise SimError(f"no capture run {run_id!r} in {state_dir}")
                if journal.get("status") == "finalized":
                    return {
                        "schema": CAPTURE_STATE_SCHEMA,
                        "status": "already_finalized",
                        "run_id": run_id,
                        "attempt_id": journal.get("attempt_id"),
                    }
                target_run_id = run_id
            else:
                target_run_id, journal = _find_latest_pending_run(state_fd, state)
                if target_run_id is None or journal is None:
                    return {
                        "schema": CAPTURE_STATE_SCHEMA,
                        "status": "noop",
                        "reason": "no pending regression runs",
                    }

            # Enforce --no-retrospective BEFORE either crash-recovery or fresh-prediction branches.
            if not allow_retrospective and (journal.get("retrospective") or journal.get("attempt_id") is None):
                raise SimError(
                    f"capture run {target_run_id} is retrospective and allow_retrospective=False"
                )

            # Validate journal files & dirty_files structure BEFORE revert verification,
            # snapshot reads, retrospective_intent recovery, or fresh retrospective creation.
            attempt_id_raw = journal.get("attempt_id")
            if attempt_id_raw is not None and not isinstance(attempt_id_raw, str):
                raise SimError("corrupt regression journal: attempt_id must be a string or null")

            raw_files_field = journal.get("files")
            if not isinstance(raw_files_field, list):
                raise SimError("corrupt regression journal: files must be a list")
            for fpath in raw_files_field:
                if not isinstance(fpath, str):
                    raise SimError(f"invalid non-string file path in regression journal files: {fpath!r}")

            raw_dirty_field = journal.get("dirty_files")
            if not isinstance(raw_dirty_field, list):
                raise SimError("corrupt regression journal: dirty_files must be a list")
            raw_dirty_paths: list[str] = []
            for entry in raw_dirty_field:
                if not isinstance(entry, Mapping) or "path" not in entry:
                    raise SimError(f"corrupt regression journal: invalid dirty_files entry {entry!r}")
                if not isinstance(entry["path"], str):
                    raise SimError(
                        f"invalid non-string file path in regression journal dirty_files: {entry['path']!r}"
                    )
                raw_dirty_paths.append(entry["path"])

            if attempt_id_raw is None and raw_files_field != raw_dirty_paths:
                raise SimError(
                    f"corrupt regression journal: files {raw_files_field!r} "
                    f"do not match dirty_files {raw_dirty_paths!r}"
                )

            if if_reverted:
                ok_rev, rev_reason, rev_details = _verify_exact_revert(
                    repo_root if repo_root is not None else Path.cwd(),
                    store=store,
                    state_dir=state_dir,
                    recorded_head_sha=journal.get("head_sha"),
                    recorded_dirty_files=raw_dirty_field,
                    has_unverifiable_dirty_paths=bool(journal.get("has_unverifiable_dirty_paths")),
                )
                if not ok_rev:
                    return {
                        "schema": CAPTURE_STATE_SCHEMA,
                        "status": "ambiguous",
                        "run_id": target_run_id,
                        "reason": rev_reason,
                        "details": rev_details,
                    }

            # Require both per-run immutable snapshots and verify digests, timestamps & regressed set
            # BEFORE creating or measuring any attempt in --store.
            reading = _verify_run_snapshots(runs_fd, target_run_id, journal)

            # Crash-recoverable attempt lookup / creation.
            attempt_id: str | None = attempt_id_raw
            recovered = False
            target_attempt: dict[str, Any] | None = None

            if attempt_id is not None:
                existing_attempts = load_attempts(store)
                existing = next((a for a in existing_attempts if a["id"] == attempt_id), None)
                if existing is None:
                    raise SimError(f"capture run {target_run_id} references missing attempt {attempt_id} in {store}")
                if existing["measured"] is not None:
                    mismatches = _check_measured_recovery_match(existing, journal)
                    if mismatches:
                        return {
                            "schema": CAPTURE_STATE_SCHEMA,
                            "status": "conflict",
                            "run_id": target_run_id,
                            "attempt_id": attempt_id,
                            "reason": (
                                f"attempt {attempt_id} in {store} was measured incompatibly with "
                                f"run {target_run_id}: {'; '.join(mismatches)}"
                            ),
                            "mismatches": mismatches,
                        }
                    # Previous execution succeeded in committing this exact drop and crashed before finalizing journal.
                    journal["status"] = "finalized"
                    journal["finalized_at"] = utc()
                    journal.pop("retrospective_intent", None)
                    _atomic_write_json(runs_fd, f"{target_run_id}.json", journal)
                    _reconcile_state_runs(state_fd, state)
                    _save_state(state_fd, state)
                    return {
                        "schema": CAPTURE_STATE_SCHEMA,
                        "status": "finalized",
                        "recovered": True,
                        "already_measured": True,
                        "retrospective": bool(journal.get("retrospective")),
                        "run_id": target_run_id,
                        "attempt_id": attempt_id,
                        "attempt": existing,
                    }
                pred_mismatches = _check_prediction_match(existing, journal)
                if pred_mismatches:
                    kind_label = "retrospective" if journal.get("retrospective") else "pre-registered"
                    return {
                        "schema": CAPTURE_STATE_SCHEMA,
                        "status": "conflict",
                        "run_id": target_run_id,
                        "attempt_id": attempt_id,
                        "reason": (
                            f"{kind_label} attempt {attempt_id} changed since checkpointing run {target_run_id}: "
                            f"{'; '.join(pred_mismatches)}"
                        ),
                        "mismatches": pred_mismatches,
                    }
                recovered = bool(journal.get("retrospective"))
                target_attempt = existing
            else:
                # Validate ALL original journal/dirty file paths against core repository_path
                # BEFORE either retrospective recovery or fresh retrospective creation so invalid
                # or whitespace-collapsing filenames can never be silently altered.
                validated_retro_files: list[str] = []
                seen_eff_files: dict[str, str] = {}
                for fpath in raw_files_field:
                    norm_f = repository_path(fpath)
                    if norm_f != fpath:
                        raise SimError(
                            f"cannot record retrospective attempt without altering filename {fpath!r} "
                            f"(core repository_path normalizes it to {norm_f!r}); "
                            "pre-register an explicit attempt or rename the file to avoid ambiguous whitespace collapse"
                        )
                    prev_raw = seen_eff_files.get(norm_f)
                    if prev_raw is not None and prev_raw != fpath:
                        raise SimError(
                            f"distinct dirty paths {prev_raw!r} and {fpath!r} collide under core repository_path"
                        )
                    seen_eff_files[norm_f] = fpath
                    validated_retro_files.append(norm_f)

                intent = journal.get("retrospective_intent")
                if intent is not None and not isinstance(intent, Mapping):
                    raise SimError("corrupt regression journal: retrospective_intent must be a JSON object")
                if isinstance(intent, Mapping):
                    eff_problem = str(intent["problem"])
                    eff_what = str(intent["what"])
                    raw_intent_files = intent.get("files")
                    if not isinstance(raw_intent_files, list):
                        raise SimError("corrupt retrospective_intent: files must be a list")
                    eff_files = list(raw_intent_files)
                    if eff_files != validated_retro_files:
                        raise SimError(
                            f"retrospective intent files {eff_files!r} do not match validated journal files {validated_retro_files!r}"
                        )
                    eff_predicted = list(intent.get("predicted") or [])
                    intent_created_at = str(intent.get("created_at") or "")
                    bound_other_ids = {
                        j.get("attempt_id")
                        for rid, j in _scan_run_journals(runs_fd, state)
                        if rid != target_run_id and isinstance(j.get("attempt_id"), str) and j.get("attempt_id")
                    }
                    existing_attempts = load_attempts(store)
                    matched = [
                        a
                        for a in existing_attempts
                        if a.get("measured") is None
                        and a.get("id") not in bound_other_ids
                        and a.get("problem") == eff_problem
                        and a.get("what") == eff_what
                        and list(a.get("files") or []) == eff_files
                        and list(a.get("predicted") or []) == eff_predicted
                        and str(a.get("predicted_at") or "") >= intent_created_at
                    ]
                    if matched:
                        created_att = matched[-1]
                        recovered = True
                    else:
                        created_att = predict(
                            store,
                            problem=eff_problem,
                            what=eff_what,
                            files=eff_files,
                            predicted=eff_predicted,
                        )
                else:
                    eff_problem = problem or journal.get("problem") or "auto-captured-regression"
                    eff_files = validated_retro_files
                    eff_predicted = list(journal.get("predicted") or [])
                    if not eff_predicted:
                        eff_predicted = [r["id"] for r in (journal.get("also_improved") or [])]
                    if not eff_predicted:
                        eff_predicted = [r["id"] for r in (journal.get("regressed") or [])]
                    eff_what = journal.get("what") or (
                        f"Reverted candidate change ({len(journal.get('regressed') or [])} regression(s) captured; {target_run_id})"
                    )
                    norm_pred = _prediction(
                        problem=eff_problem,
                        what=eff_what,
                        files=eff_files,
                        predicted=eff_predicted,
                    )
                    # Persist recoverable intent BEFORE calling predict() so crashes between
                    # predict() and attempt_id checkpointing never create duplicate predictions.
                    journal["retrospective_intent"] = {
                        "run_id": target_run_id,
                        "problem": norm_pred["problem"],
                        "what": norm_pred["what"],
                        "files": list(norm_pred["files"]),
                        "predicted": list(norm_pred["predicted"]),
                        "created_at": _core.utc(),
                    }
                    _atomic_write_json(runs_fd, f"{target_run_id}.json", journal)
                    # Honest retrospective prediction written NOW (never backdated, never touching candidate mtime).
                    created_att = predict(
                        store,
                        problem=norm_pred["problem"],
                        what=norm_pred["what"],
                        files=norm_pred["files"],
                        predicted=norm_pred["predicted"],
                    )

                attempt_id = created_att["id"]
                target_attempt = created_att
                journal["attempt_id"] = attempt_id
                journal["retrospective"] = True
                journal["problem"] = created_att["problem"]
                journal["what"] = created_att["what"]
                journal["files"] = list(created_att["files"])
                journal["predicted"] = list(created_att["predicted"])
                journal["predicted_at"] = created_att["predicted_at"]
                journal.pop("retrospective_intent", None)
                # Crash-recovery checkpoint: persist attempt_id BEFORE committing measurement.
                _atomic_write_json(runs_fd, f"{target_run_id}.json", journal)

            if model_override is not None or harness_override is not None:
                eff_runtime = detect_runtime(
                    repo_root=repo_root,
                    model_override=model_override,
                    harness_override=harness_override,
                    allow_home_config=allow_home_config,
                )
            elif isinstance(journal.get("runtime"), Mapping) and (
                journal["runtime"].get("model") or journal["runtime"].get("harness")
            ):
                eff_runtime = dict(journal["runtime"])
            else:
                eff_runtime = detect_runtime(
                    repo_root=repo_root,
                    allow_home_config=allow_home_config,
                )

            _stamp_runtime_labels(reading, eff_runtime)

            if journal.get("retrospective"):
                if note:
                    final_note = note if note.startswith("[retrospective capture]") else f"[retrospective capture] {note}"
                else:
                    final_note = "[retrospective capture] reverted after regression"
            else:
                final_note = note or "reverted after regression"

            assert attempt_id is not None and target_attempt is not None
            measured_attempt = _measure_attempt_cas(
                store,
                target_attempt,
                reading=reading,
                kept=False,
                note=final_note,
            )

            # Only finalize AFTER atomic measurement commit succeeds.
            journal["status"] = "finalized"
            journal["finalized_at"] = utc()
            journal["problem"] = measured_attempt["problem"]
            journal["what"] = measured_attempt["what"]
            journal["files"] = list(measured_attempt["files"])
            journal["predicted"] = list(measured_attempt["predicted"])
            journal["predicted_at"] = measured_attempt["predicted_at"]
            journal.pop("retrospective_intent", None)
            _atomic_write_json(runs_fd, f"{target_run_id}.json", journal)
            _reconcile_state_runs(state_fd, state)
            _save_state(state_fd, state)

            return {
                "schema": CAPTURE_STATE_SCHEMA,
                "status": "finalized",
                "recovered": recovered,
                "already_measured": False,
                "retrospective": bool(journal.get("retrospective")),
                "run_id": target_run_id,
                "attempt_id": attempt_id,
                "attempt": measured_attempt,
                "runtime": eff_runtime,
            }
        finally:
            os.close(runs_fd)


def capture_status(state_dir: Path) -> dict[str, Any]:
    """Read-only inspection of baseline, pending prediction, and pending/finalized run journals."""

    canon = _canonical_nofollow_path(state_dir, label="state_dir")
    try:
        state_fd = _open_dir_chain(canon)
    except FileNotFoundError:
        return {
            "schema": CAPTURE_STATE_SCHEMA,
            "state_exists": False,
            "state_dir": str(state_dir),
            "baseline": None,
            "pending_prediction": None,
            "latest_pending_run_id": None,
            "pending_runs": [],
            "finalized_runs": [],
            "counts": {"pending_runs": 0, "finalized_runs": 0, "total_runs": 0},
        }

    try:
        state = _load_state(state_fd)
        pending_runs: list[dict[str, Any]] = []
        finalized_runs: list[dict[str, Any]] = []
        latest_pending_id: str | None = state.get("latest_pending_run_id")
        pending_pred = state.get("pending_prediction")
        try:
            runs_fd = os.open("runs", _DIR_OPEN_FLAGS, dir_fd=state_fd)
        except FileNotFoundError:
            runs_fd = None
        if runs_fd is not None:
            bound_attempt_ids: set[str] = set()
            try:
                scanned = _scan_run_journals(runs_fd, state)
                for _rid, journal in scanned:
                    aid = journal.get("attempt_id")
                    if isinstance(aid, str) and aid:
                        bound_attempt_ids.add(aid)
                    summary = {
                        "run_id": journal["run_id"],
                        "seq": _journal_seq(journal),
                        "status": journal["status"],
                        "created_at": journal.get("created_at"),
                        "finalized_at": journal.get("finalized_at"),
                        "attempt_id": journal.get("attempt_id"),
                        "retrospective": bool(journal.get("retrospective")),
                        "regressed_count": len(journal.get("regressed") or []),
                        "regressed": [r["id"] for r in (journal.get("regressed") or [])],
                        "head_sha": journal.get("head_sha"),
                        "dirty_files": [d["path"] for d in (journal.get("dirty_files") or [])],
                    }
                    if journal.get("status") == "pending_regression":
                        pending_runs.append(summary)
                    else:
                        finalized_runs.append(summary)
            finally:
                os.close(runs_fd)
            if isinstance(pending_pred, Mapping) and pending_pred.get("attempt_id") in bound_attempt_ids:
                pending_pred = None
            latest_pending_id, _ = _find_latest_pending_run(state_fd, state)

        return {
            "schema": CAPTURE_STATE_SCHEMA,
            "state_exists": True,
            "state_dir": str(state_dir),
            "baseline": state.get("baseline"),
            "pending_prediction": pending_pred,
            "latest_pending_run_id": latest_pending_id,
            "pending_runs": pending_runs,
            "finalized_runs": finalized_runs,
            "counts": {
                "pending_runs": len(pending_runs),
                "finalized_runs": len(finalized_runs),
                "total_runs": len(pending_runs) + len(finalized_runs),
            },
        }
    finally:
        os.close(state_fd)


def format_capture_status_text(report: Mapping[str, Any]) -> str:
    if not report["state_exists"]:
        return f"# Wise Memory Capture Status ({report['state_dir']})\n(not initialized)\n"
    base = report.get("baseline")
    pred = report.get("pending_prediction")
    c = report["counts"]
    lines = [
        f"# Wise Memory Capture Status ({report['state_dir']})",
        (
            f"baseline: {base['evaluator']}/{base['benchmark']} ({base['case_count']} cases, sha256 {base['source_sha256'][:12]})"
            if base
            else "baseline: none"
        ),
        (
            f"pending prediction: {pred['attempt_id']} [{pred['problem']}] ({len(pred['predicted'])} case(s))"
            if pred
            else "pending prediction: none"
        ),
        f"runs: {c['pending_runs']} pending regression(s), {c['finalized_runs']} finalized",
    ]
    for run in report["pending_runs"]:
        lines.append(
            f"  - [PENDING] {run['run_id']}: {run['regressed_count']} regressed "
            f"({', '.join(run['regressed'][:4])}); attempt={run['attempt_id'] or 'retrospective'}"
        )
    for run in report["finalized_runs"]:
        lines.append(
            f"  - [FINALIZED] {run['run_id']}: attempt={run['attempt_id']} "
            f"({'retrospective' if run['retrospective'] else 'pre-registered'})"
        )
    return "\n".join(lines) + "\n"
