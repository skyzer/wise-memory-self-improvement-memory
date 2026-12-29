"""Strictly read-only auditor for agent instruction files (``wisemem-agent prune``).

Explicit filesystem & trust boundary:
- Strictly READ-ONLY: writes ZERO files anywhere on disk (never edits
  ``CLAUDE.md``, ``AGENTS.md``, ``GEMINI.md``, rules files, or ``--store``).
- Traverses ``repo_root`` and every nested directory strictly via descriptor-
  relative opens (``_open_dir_chain`` + ``O_DIRECTORY | O_NOFOLLOW`` +
  ``O_NOFOLLOW | O_NONBLOCK`` + ``fstat(S_ISREG)``).
- Refuses symlinked ``repo_root``/ancestors, symlinked explicit targets, and
  any path escaping ``repo_root`` (even when passed via ``files=``).
- Excludes ``.git``, ``node_modules``, ``.venv``, ``venv``, ``sim-log``, and
  ``.wisemem-state`` during discovery.
- Enforces hard caps on file count (``max_files``), per-file bytes
  (``max_file_bytes``), aggregate bytes (``max_total_bytes``), and dead-path
  reference probes (``max_ref_checks``).
- All line limits, approximate token estimates, staleness regexes, model-
  workaround patterns, and duplicate-bullet checks are heuristics — never
  measured Wise Memory test results.
"""

from __future__ import annotations

import errno
import os
import re
import shlex
import stat
from collections import defaultdict
from pathlib import Path
from typing import Any, Mapping, Sequence

from wisemem.analysis import _attempt_flags, _bound_markdown, _md_code, _md_escape
from wisemem.core import (
    _DIR_OPEN_FLAGS,
    _FILE_READ_FLAGS,
    SimError,
    _open_dir_chain,
    load_attempts,
    repository_path,
)

from .detect import detect_runtime
from .hooks import (
    _AUDIT_FLAG_KEYS,
    _attempt_order_key,
    _attempt_recorded_model,
    _attempt_reverified_under_model,
    _dropped_trap_resolved,
    _store_absent,
)

PRUNE_SCHEMA = "sim.prune.v1"
LINE_RULE_LIMIT = 60
MIN_DUPLICATE_BULLET_CHARS = 25
MAX_WALK_DEPTH = 16

EXCLUDED_DIRS = frozenset({
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "sim-log",
    ".wisemem-state",
})

_TOP_INSTRUCTION_NAMES = frozenset({"CLAUDE.md", "AGENTS.md", "GEMINI.md"})
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.+?)\s*$")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+[\"'][^\"']*[\"'])?\)")

_KNOWN_REPO_PREFIXES = (
    "src/",
    "docs/",
    "doc/",
    "tests/",
    "test/",
    "packages/",
    "scripts/",
    "lib/",
    "app/",
    "cmd/",
    "internal/",
    "pkg/",
    ".github/",
    ".claude/",
    ".cursor/",
    "config/",
    "examples/",
    "benchmarks/",
    "evals/",
    "bin/",
    "tools/",
    "api/",
    "web/",
    "server/",
    "client/",
)

_KNOWN_CODE_EXTENSIONS = frozenset({
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".go",
    ".rs",
    ".java",
    ".kt",
    ".rb",
    ".php",
    ".c",
    ".h",
    ".cpp",
    ".hpp",
    ".cs",
    ".swift",
    ".sh",
    ".bash",
    ".zsh",
    ".md",
    ".mdc",
    ".json",
    ".jsonc",
    ".yaml",
    ".yml",
    ".toml",
    ".xml",
    ".sql",
    ".html",
    ".css",
    ".scss",
    ".ini",
    ".cfg",
    ".tf",
    ".proto",
    ".graphql",
    ".vue",
    ".svelte",
})

_PLAIN_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:/@.-])"
    r"(\.?/?(?:"
    + "|".join(re.escape(prefix[:-1]) for prefix in _KNOWN_REPO_PREFIXES)
    + r")/[A-Za-z0-9_./:-]+)"
)

_LINE_ANCHOR_RE = re.compile(r"(?::\d+(?:-\d+)?|#L\d+(?:-L?\d+)?)$")
_DOMAIN_FIRST_SEG_RE = re.compile(r"^[A-Za-z0-9-]+\.(?:com|org|net|io|dev|ai|app|gov|edu|co|uk|de|fr|jp)$", re.IGNORECASE)

_DATED_SNAPSHOT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\bas of\s+(?:\d{4}(?:-\d{2}(?:-\d{2})?)?|"
        r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
        r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+\d{4})\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bcurrently\s+(?:migrating|in progress|broken|disabled|using|transitioning|rolling out)\b", re.IGNORECASE),
    re.compile(r"\b(?:temporarily|temporary workaround|temp workaround|short-term fix)\b", re.IGNORECASE),
    re.compile(r"\b(?:TODO|FIXME)\s*[:(-]?\s*remove\b", re.IGNORECASE),
    re.compile(r"\bshipped\s+(?:on|in)\s+\d{4}(?:-\d{2}(?:-\d{2})?)?\b", re.IGNORECASE),
    re.compile(r"\bremove\s+(?:this|workaround|hack)\s+(?:once|after|when)\b", re.IGNORECASE),
    re.compile(r"\buntil\s+(?:we\s+(?:finish|complete|migrate|upgrade)|v?\d+\.\d+|\d{4}-\d{2})\b", re.IGNORECASE),
)

_MODEL_WORKAROUND_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:"
        r"claude[- ]?3(?:\.[057])?|"
        r"sonnet[- ]?3(?:\.[57])?|"
        r"opus[- ]?3(?:\.0)?|"
        r"haiku[- ]?3(?:\.5)?|"
        r"gpt-4o(?:-mini)?|"
        r"gpt-4(?:-turbo|-\d{4})?|"
        r"gpt-3\.5|"
        r"o1(?:-mini|-preview)?|"
        r"o3-mini|"
        r"gemini[- ]?1\.5|"
        r"gemini[- ]?2\.0|"
        r"deepseek[- ]?v2|"
        r"llama[- ]?3(?:\.[012])?"
        r")\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:"
        r"workaround\s+for|"
        r"model\s+struggles\s+with|"
        r"model\s+tends\s+to|"
        r"models?\s+often\s+(?:forget|hallucinate|fail|miss|skip|ignore)|"
        r"hallucinates?|"
        r"forgets?\s+to|"
        r"always\s+remind\s+(?:the\s+)?(?:model|claude|gpt|gemini|llm)"
        r")\b",
        re.IGNORECASE,
    ),
)

_HEURISTIC_NOTE = (
    "Heuristic read-only audit only: the 60-line guideline, approximate token counts "
    "(round(chars / 4)), dated-snapshot regexes, model-workaround regexes, and duplicate-bullet "
    "checks are heuristics — not measured Wise Memory test evaluations. Verify any removal on a "
    "branch with tests before deleting instructions."
)


def _single_line(text: str, *, limit: int = 160) -> str:
    clean = " ".join(_CONTROL_RE.sub(" ", text).split())
    if len(clean) > limit:
        return clean[: max(0, limit - 3)].rstrip() + "..."
    return clean


def _validate_positive_int(value: Any, *, name: str) -> int:
    if type(value) is bool or not isinstance(value, int) or value < 1:
        raise SimError(f"{name} must be a positive integer")
    return value


def _is_instruction_file(rel_parts: tuple[str, ...]) -> bool:
    """Return True if repo-relative path segments match a supported agent instruction file."""

    if not rel_parts:
        return False
    leaf = rel_parts[-1]
    if leaf in _TOP_INSTRUCTION_NAMES:
        return True
    if rel_parts == (".github", "copilot-instructions.md"):
        return True
    if len(rel_parts) >= 3 and rel_parts[0] == ".cursor" and rel_parts[1] == "rules":
        return leaf.endswith((".mdc", ".md"))
    if len(rel_parts) >= 3 and rel_parts[0] == ".claude" and rel_parts[1] == "rules":
        return leaf.endswith(".md")
    return False


def _validate_explicit_rel_path(raw: str) -> tuple[str, tuple[str, ...]]:
    """Validate and split a user-supplied repo-relative file path, rejecting escapes."""

    if type(raw) is not str or not raw.strip() or "\x00" in raw or "\n" in raw or "\r" in raw:
        raise SimError(f"instruction file path {raw!r} must be a non-empty relative path inside repo_root")
    cleaned = raw.strip()
    if cleaned.startswith(("/", "\\", "~")) or re.match(r"^[A-Za-z]:", cleaned):
        raise SimError(f"instruction file path {raw!r} escapes repo_root")
    if "\\" in cleaned:
        raise SimError(f"instruction file path {raw!r} must use forward slashes inside repo_root")
    raw_parts = Path(cleaned).parts
    if ".." in raw_parts:
        raise SimError(f"instruction file path {raw!r} must not contain '..'")
    parts = tuple(part for part in raw_parts if part not in ("", "."))
    if not parts:
        raise SimError(f"instruction file path {raw!r} must name a file inside repo_root")
    return "/".join(parts), parts


def _read_file_via_root_fd(
    root_fd: int,
    parts: tuple[str, ...],
    *,
    rel_display: str,
    max_file_bytes: int,
    max_remaining_bytes: int,
) -> tuple[bytes | None, str | None, int]:
    """Open and read a regular non-symlink file strictly beneath ``root_fd``.

    Pre-checks ``fstat(fd).st_size`` BEFORE reading so oversized files consume
    zero read bandwidth, and returns ``(raw_bytes, err_reason, bytes_read)`` so
    every byte actually read is accounted against the aggregate byte budget.
    """

    cur_fd = root_fd
    opened_fds: list[int] = []
    try:
        for seg in parts[:-1]:
            try:
                next_fd = os.open(seg, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
            except FileNotFoundError as exc:
                raise SimError(f"instruction file {rel_display!r} does not exist inside repo_root") from exc
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise SimError(
                        f"instruction file {rel_display!r} traverses a symbolic link or non-directory inside repo_root"
                    ) from exc
                raise SimError(f"cannot open ancestor of {rel_display!r}: {exc}") from exc
            opened_fds.append(next_fd)
            cur_fd = next_fd

        leaf = parts[-1]
        try:
            st = os.lstat(leaf, dir_fd=cur_fd)
        except FileNotFoundError as exc:
            raise SimError(f"instruction file {rel_display!r} does not exist inside repo_root") from exc
        except OSError as exc:
            raise SimError(f"cannot stat {rel_display!r}: {exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise SimError(f"instruction file {rel_display!r} is a symbolic link; refusing to read symlink")
        if not stat.S_ISREG(st.st_mode):
            raise SimError(f"instruction file {rel_display!r} is not a regular file")

        try:
            file_fd = os.open(leaf, _FILE_READ_FLAGS, dir_fd=cur_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise SimError(f"instruction file {rel_display!r} is a symbolic link; refusing to read symlink") from exc
            raise SimError(f"cannot open {rel_display!r}: {exc}") from exc

        with os.fdopen(file_fd, "rb") as handle:
            fst = os.fstat(handle.fileno())
            if not stat.S_ISREG(fst.st_mode):
                raise SimError(f"instruction file {rel_display!r} is not a regular file")
            if fst.st_size > max_file_bytes:
                return None, "max_file_bytes_cap", 0
            if fst.st_size > max_remaining_bytes:
                return None, "max_total_bytes_cap", 0
            read_limit = min(max_file_bytes, max_remaining_bytes)
            raw = handle.read(read_limit + 1)
            bytes_read = len(raw)
            if bytes_read > max_file_bytes:
                return None, "max_file_bytes_cap", bytes_read
            if bytes_read > max_remaining_bytes:
                return None, "max_total_bytes_cap", bytes_read
            return raw, None, bytes_read
    finally:
        for fd in reversed(opened_fds):
            os.close(fd)


def _split_confined_rel_parts(rel_path: str) -> list[str] | None:
    """Validate a strictly relative repo path and return its non-empty path segments, or ``None``."""

    if (
        type(rel_path) is not str
        or not rel_path
        or "\x00" in rel_path
        or "\\" in rel_path
        or rel_path.startswith(("/", "~"))
        or re.match(r"^[A-Za-z]:", rel_path)
    ):
        return None
    try:
        norm = repository_path(rel_path)
    except SimError:
        return None
    if norm.startswith(("/", "\\", "~")) or Path(norm).is_absolute() or re.match(r"^[A-Za-z]:", norm):
        return None
    parts = norm.split("/")
    if not parts or any(not seg or seg in (".", "..") or "/" in seg or "\\" in seg for seg in parts):
        return None
    return parts


def _path_exists_confined(root_fd: int, rel_path: str) -> bool:
    """Verify via descriptor-relative ``O_NOFOLLOW`` traversal whether ``rel_path`` exists inside ``root_fd``."""

    parts = _split_confined_rel_parts(rel_path)
    if not parts:
        return False

    cur_fd = root_fd
    opened_fds: list[int] = []
    try:
        for seg in parts[:-1]:
            try:
                next_fd = os.open(seg, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
            except OSError:
                return False
            opened_fds.append(next_fd)
            cur_fd = next_fd
        try:
            st = os.lstat(parts[-1], dir_fd=cur_fd)
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode):
            return False
        return stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)
    finally:
        for fd in reversed(opened_fds):
            os.close(fd)


def _is_existing_dir_confined(root_fd: int, rel_path: str) -> bool:
    parts = _split_confined_rel_parts(rel_path)
    if not parts:
        return False
    cur_fd = root_fd
    opened_fds: list[int] = []
    try:
        for seg in parts:
            try:
                next_fd = os.open(seg, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
            except OSError:
                return False
            opened_fds.append(next_fd)
            cur_fd = next_fd
        return True
    finally:
        for fd in reversed(opened_fds):
            os.close(fd)


def _normalize_candidate_ref(token: str, *, allow_bare: bool) -> str | None:
    """Return a clean repo-relative path candidate or ``None`` if not a valid safe path reference."""

    if not token or len(token) > 260:
        return None
    cand = token.strip().strip("\"'()[]<>")
    cand = cand.rstrip(".,;:!?")
    if not cand:
        return None
    # Reject URLs, mailto, anchors, globs, template placeholders, env vars, escapes, and non-repo prefixes.
    lower = cand.lower()
    if (
        "://" in cand
        or lower.startswith(("mailto:", "http:", "https:", "file:", "tel:", "data:", "#"))
        or any(ch in cand for ch in ("*", "?", "{", "}", "<", ">", "$", "|", "\x00", "\n", "\r", "\\", " ", "\t"))
        or "..." in cand
        or cand.startswith(("/", "~", "-", "="))
        or re.match(r"^[A-Za-z]:", cand)
    ):
        return None

    # Strip optional :line or #L12 suffix on files.
    cand = _LINE_ANCHOR_RE.sub("", cand)
    if "#" in cand:
        cand = cand.split("#", 1)[0]
    if not cand:
        return None
    if cand.startswith("./"):
        cand = cand[2:]
    cand = cand.rstrip("/")
    if not cand:
        return None
    # Reject anchored/escape paths AFTER stripping './' (e.g. './/docs/notes.md' -> '/docs/notes.md').
    if cand.startswith(("/", "\\", "~")) or re.match(r"^[A-Za-z]:", cand) or Path(cand).is_absolute():
        return None

    parts = Path(cand).parts
    if not parts or ".." in parts or any(p in ("", ".") or "/" in p or "\\" in p for p in parts):
        return None
    if "@" in cand:
        return None
    if _DOMAIN_FIRST_SEG_RE.fullmatch(parts[0]):
        return None

    normalized = "/".join(parts)
    if normalized.startswith(("/", "\\", "~")) or Path(normalized).is_absolute():
        return None
    try:
        normalized = repository_path(normalized)
    except SimError:
        return None
    if normalized.startswith(("/", "\\", "~")) or Path(normalized).is_absolute():
        return None
    if "/" in normalized:
        starts_known = any(normalized.startswith(prefix) or (normalized + "/") == prefix for prefix in _KNOWN_REPO_PREFIXES)
        ext = Path(parts[-1]).suffix.lower()
        has_known_ext = ext in _KNOWN_CODE_EXTENSIONS
        if not (starts_known or has_known_ext):
            return None
        # Reject numeric fractions or common non-path slash pairs like "4/5" or "a/b.py" only when non-path.
        if all(seg.isdigit() for seg in parts):
            return None
        return normalized

    if not allow_bare:
        return None
    ext = Path(normalized).suffix.lower()
    if ext not in _KNOWN_CODE_EXTENSIONS:
        return None
    # Skip version-like or schema-like dotted tokens (e.g. v1.1.0, sim.prune.v1).
    if re.match(r"^v?\d+\.\d+", normalized) or normalized.count(".") > 2:
        return None
    return normalized


def _extract_line_references(line: str) -> list[str]:
    """Extract ordered unique safe relative path candidates from one non-fenced Markdown line."""

    found: list[str] = []
    seen: set[str] = set()

    def add(raw_tok: str, *, allow_bare: bool) -> None:
        norm = _normalize_candidate_ref(raw_tok, allow_bare=allow_bare)
        if norm and norm not in seen:
            seen.add(norm)
            found.append(norm)

    # 1. Markdown links [label](target)
    for match in _MD_LINK_RE.finditer(line):
        add(match.group(1), allow_bare=True)

    # 2. Inline code spans `...`
    for match in _INLINE_CODE_RE.finditer(line):
        span = match.group(1).strip()
        if not span:
            continue
        tokens = span.split()
        if len(tokens) == 1:
            add(tokens[0], allow_bare=True)
        else:
            for tok in tokens:
                add(tok, allow_bare=False)

    # 3. Plain-prose explicit repo-prefixed paths outside links/backticks
    stripped_links = _MD_LINK_RE.sub(" ", line)
    stripped_code = _INLINE_CODE_RE.sub(" ", stripped_links)
    for match in _PLAIN_PATH_RE.finditer(stripped_code):
        add(match.group(1), allow_bare=False)

    return found


def _store_rel_prefix(repo_root: Path, store: Path | None) -> tuple[str, ...] | None:
    if store is None:
        return None
    try:
        repo_res = repo_root.resolve()
        store_abs = store if store.is_absolute() else (Path.cwd() / store)
        store_res = store_abs.resolve()
        rel = store_res.relative_to(repo_res)
    except (OSError, ValueError):
        return None
    parts = tuple(p for p in rel.parts if p not in ("", "."))
    return parts or None


def _discover_instruction_files(
    root_fd: int,
    *,
    extra_excluded_prefix: tuple[str, ...] | None,
    max_files: int,
) -> tuple[list[tuple[str, tuple[str, ...]]], list[dict[str, str]], bool, bool]:
    """Descriptor-walk ``root_fd`` with ``O_NOFOLLOW`` and return matched instruction files."""

    discovered: list[tuple[str, tuple[str, ...]]] = []
    skipped: list[dict[str, str]] = []
    truncated_files = False
    truncated_depth = False

    def walk(dir_fd: int, rel_parts: tuple[str, ...], depth: int) -> None:
        nonlocal truncated_files, truncated_depth
        if depth > MAX_WALK_DEPTH:
            truncated_depth = True
            return
        try:
            entries = sorted(os.listdir(dir_fd))
        except OSError as exc:
            skipped.append({"path": "/".join(rel_parts) or ".", "reason": f"dir_list_error:{exc.errno or 'os'}"})
            return
        for name in entries:
            child_parts = (*rel_parts, name)
            if name in EXCLUDED_DIRS:
                continue
            if extra_excluded_prefix is not None and child_parts == extra_excluded_prefix:
                continue
            rel_str = "/".join(child_parts)
            try:
                st = os.lstat(name, dir_fd=dir_fd)
            except OSError as exc:
                skipped.append({"path": rel_str, "reason": f"stat_error:{exc.errno or 'os'}"})
                continue
            if stat.S_ISLNK(st.st_mode):
                if _is_instruction_file(child_parts) or child_parts in (
                    (".claude",),
                    (".claude", "rules"),
                    (".cursor",),
                    (".cursor", "rules"),
                    (".github",),
                ):
                    skipped.append({"path": rel_str, "reason": "symlink_refused"})
                continue
            if stat.S_ISDIR(st.st_mode):
                try:
                    sub_fd = os.open(name, _DIR_OPEN_FLAGS, dir_fd=dir_fd)
                except OSError as exc:
                    skipped.append({"path": rel_str, "reason": f"dir_open_error:{exc.errno or 'os'}"})
                    continue
                try:
                    walk(sub_fd, child_parts, depth + 1)
                finally:
                    os.close(sub_fd)
            elif stat.S_ISREG(st.st_mode):
                if _is_instruction_file(child_parts):
                    if len(discovered) >= max_files:
                        truncated_files = True
                        skipped.append({"path": rel_str, "reason": "max_files_cap"})
                    else:
                        discovered.append((rel_str, child_parts))

    walk(root_fd, (), 0)
    return discovered, skipped, truncated_files, truncated_depth


def _matches_mentioned(
    attempt_files: Sequence[str],
    mentioned_files: set[str],
    mentioned_dirs: set[str],
) -> list[str]:
    matched: set[str] = set()
    for path in attempt_files:
        if path in mentioned_files:
            matched.add(path)
            continue
        for d in mentioned_dirs:
            if path.startswith(d + "/"):
                matched.add(path)
                break
    return sorted(matched)


def _cross_reference_store(
    store: Path,
    *,
    repo_root: Path,
    mentioned_files: set[str],
    mentioned_dirs: set[str],
    model_override: str | None,
    harness_override: str | None,
    allow_home_config: bool,
) -> dict[str, Any]:
    detected = detect_runtime(
        repo_root=repo_root,
        model_override=model_override,
        harness_override=harness_override,
        allow_home_config=allow_home_config,
    )
    active_model = detected.get("model")

    if _store_absent(store):
        return {
            "store": str(store),
            "store_exists": False,
            "runtime": detected,
            "active_model": active_model,
            "mentioned_files": sorted(mentioned_files),
            "model_drift": [],
            "unresolved_dropped_traps": [],
            "flagged_kept": [],
        }

    attempts = sorted(load_attempts(store), key=_attempt_order_key)
    all_kept = [
        att
        for att in attempts
        if att.get("measured") is not None and att.get("decided") is not None and att["decided"]["kept"]
    ]
    all_dropped = [att for att in attempts if att.get("decided") is not None and not att["decided"]["kept"]]

    model_drift: list[dict[str, Any]] = []
    if active_model:
        for att in all_kept:
            matched_files = _matches_mentioned(att["files"], mentioned_files, mentioned_dirs)
            if not matched_files:
                continue
            rec_model = _attempt_recorded_model(att)
            if not rec_model or rec_model == active_model:
                continue
            if _attempt_reverified_under_model(att, all_kept, active_model):
                continue
            flags = _attempt_flags(att["measured"], att["decided"])
            model_drift.append({
                "id": att["id"],
                "problem": att["problem"],
                "recorded_model": rec_model,
                "active_model": active_model,
                "files": list(att["files"]),
                "matched_files": matched_files,
                "fixed_cases": [r["id"] for r in att["measured"].get("fixed", [])],
                "flags": flags,
                "what": att["what"],
            })

    unresolved_traps: list[dict[str, Any]] = []
    for att in all_dropped:
        measured = att.get("measured")
        if not measured or not measured.get("regressed"):
            continue
        matched_files = _matches_mentioned(att["files"], mentioned_files, mentioned_dirs)
        if not matched_files:
            continue
        if _dropped_trap_resolved(att, all_kept):
            continue
        unresolved_traps.append({
            "id": att["id"],
            "problem": att["problem"],
            "files": list(att["files"]),
            "matched_files": matched_files,
            "regressed": [r["id"] for r in measured["regressed"]],
            "note": att["decided"].get("note", ""),
            "what": att["what"],
        })

    flagged_kept: list[dict[str, Any]] = []
    for att in all_kept:
        matched_files = _matches_mentioned(att["files"], mentioned_files, mentioned_dirs)
        if not matched_files:
            continue
        flags = _attempt_flags(att["measured"], att["decided"])
        active_flags = [k for k in _AUDIT_FLAG_KEYS if flags.get(k)]
        if active_flags:
            flagged_kept.append({
                "id": att["id"],
                "problem": att["problem"],
                "files": list(att["files"]),
                "matched_files": matched_files,
                "active_flags": active_flags,
                "what": att["what"],
            })

    return {
        "store": str(store),
        "store_exists": True,
        "runtime": detected,
        "active_model": active_model,
        "mentioned_files": sorted(mentioned_files),
        "model_drift": model_drift,
        "unresolved_dropped_traps": unresolved_traps,
        "flagged_kept": flagged_kept,
    }


def _build_cleanup_plan(
    file_reports: Sequence[Mapping[str, Any]],
    duplicates: Sequence[Mapping[str, Any]],
    store_xref: Mapping[str, Any] | None,
    store: Path | None,
    *,
    skipped: Sequence[Mapping[str, str]] = (),
    caps_hit: Mapping[str, bool] | None = None,
) -> list[dict[str, Any]]:
    plan: list[dict[str, Any]] = []
    q_store = shlex.quote(str(store)) if store is not None else "sim-log"
    active_caps = [k for k, v in (caps_hit or {}).items() if v]
    is_incomplete = bool(active_caps) or len(skipped) > 0

    if is_incomplete:
        parts: list[str] = []
        if len(skipped) > 0:
            parts.append(f"{len(skipped)} file(s) skipped")
        if active_caps:
            parts.append(f"caps hit: {', '.join(active_caps)}")
        detail = "; ".join(parts)
        plan.append({
            "priority": "high",
            "category": "incomplete_audit",
            "files": [str(item["path"]) for item in skipped],
            "action": (
                f"Incomplete audit ({detail}). Inspect skipped files or re-run with higher limits "
                "before treating instruction files as clean."
            ),
        })

    over_60 = [f["path"] for f in file_reports if f["over_60_line_rule"]]
    if over_60:
        plan.append({
            "priority": "high",
            "category": "bloat",
            "files": over_60,
            "action": (
                "Move domain-specific runbooks and long procedures out of always-loaded instruction files "
                "into path-scoped `.claude/rules/` (or `.cursor/rules/`) files so top-level instructions stay <= 60 lines."
            ),
        })

    dead_files = [f["path"] for f in file_reports if f["dead_references"]]
    if dead_files:
        total_dead = sum(len(f["dead_references"]) for f in file_reports)
        plan.append({
            "priority": "high",
            "category": "dead_references",
            "files": dead_files,
            "action": (
                f"Remove or update {total_dead} dead path reference(s) pointing to files/directories "
                "that no longer exist in the repository."
            ),
        })

    workaround_files = [f["path"] for f in file_reports if f["model_workarounds"]]
    if workaround_files:
        plan.append({
            "priority": "medium",
            "category": "model_workarounds",
            "files": workaround_files,
            "action": (
                f"Re-verify model-specific workarounds on a branch using "
                f"`wisemem-agent --store {q_store} upgrade-plan` and test measurements before deleting them."
            ),
        })

    dated_files = [f["path"] for f in file_reports if f["dated_snapshots"]]
    if dated_files:
        plan.append({
            "priority": "medium",
            "category": "dated_snapshots",
            "files": dated_files,
            "action": (
                "Review dated snapshot / temporary-workaround notes and remove completed migration caveats "
                "after verifying with tests."
            ),
        })

    if duplicates:
        dup_files = sorted({loc["path"] for item in duplicates for loc in item["files"]})
        plan.append({
            "priority": "medium",
            "category": "duplicates",
            "files": dup_files,
            "action": (
                f"Consolidate {len(duplicates)} duplicated instruction bullet(s) into one canonical source "
                "or scoped `.claude/rules/` file."
            ),
        })

    if store_xref and store_xref.get("store_exists"):
        drift = store_xref.get("model_drift") or []
        if drift:
            drift_files = sorted({p for item in drift for p in item["matched_files"]})
            plan.append({
                "priority": "high",
                "category": "store_model_drift",
                "files": drift_files,
                "action": (
                    f"Run `wisemem-agent --store {q_store} upgrade-plan` to re-verify {len(drift)} kept attempt(s) "
                    "on referenced files that were only verified under an older model."
                ),
            })
        traps = store_xref.get("unresolved_dropped_traps") or []
        if traps:
            trap_files = sorted({p for item in traps for p in item["matched_files"]})
            plan.append({
                "priority": "high",
                "category": "store_regression_traps",
                "files": trap_files,
                "action": (
                    f"Inspect {len(traps)} unresolved dropped regression trap(s) via "
                    f"`wisemem --store {q_store} why --file <path>` before pruning rules protecting those files."
                ),
            })

    if not plan:
        plan.append({
            "priority": "low",
            "category": "clean",
            "files": [f["path"] for f in file_reports],
            "action": "No heuristic instruction bloat, dead paths, or staleness signals detected.",
        })
    return plan


def audit_instructions(
    repo_root: Path,
    *,
    store: Path | None = None,
    files: Sequence[str] = (),
    max_files: int = 50,
    max_file_bytes: int = 256 * 1024,
    max_total_bytes: int = 2 * 1024 * 1024,
    max_ref_checks: int = 500,
    model_override: str | None = None,
    harness_override: str | None = None,
    allow_home_config: bool = True,
) -> dict[str, Any]:
    """Audit agent instruction files strictly read-only inside ``repo_root``."""

    max_files = _validate_positive_int(max_files, name="max_files")
    max_file_bytes = _validate_positive_int(max_file_bytes, name="max_file_bytes")
    max_total_bytes = _validate_positive_int(max_total_bytes, name="max_total_bytes")
    max_ref_checks = _validate_positive_int(max_ref_checks, name="max_ref_checks")

    repo_path = Path(repo_root)
    store_path = Path(store) if store is not None else None
    try:
        root_fd = _open_dir_chain(repo_path)
    except FileNotFoundError as exc:
        raise SimError(f"repository root {repo_path} does not exist") from exc

    caps_hit = {
        "max_files": False,
        "max_file_bytes": False,
        "max_total_bytes": False,
        "max_ref_checks": False,
        "max_walk_depth": False,
    }
    skipped: list[dict[str, str]] = []
    file_reports: list[dict[str, Any]] = []
    bullet_occurrences: dict[str, list[dict[str, Any]]] = defaultdict(list)
    bullet_samples: dict[str, str] = {}
    mentioned_files: set[str] = set()
    mentioned_dirs: set[str] = set()
    ref_exists_cache: dict[str, bool] = {}
    ref_checks_used = 0
    total_bytes_read = 0

    try:
        if files:
            targets: list[tuple[str, tuple[str, ...]]] = []
            seen_targets: set[str] = set()
            for raw in files:
                rel_str, parts = _validate_explicit_rel_path(raw)
                if rel_str in seen_targets:
                    continue
                seen_targets.add(rel_str)
                if len(targets) >= max_files:
                    caps_hit["max_files"] = True
                    skipped.append({"path": rel_str, "reason": "max_files_cap"})
                    continue
                targets.append((rel_str, parts))
        else:
            extra_excl = _store_rel_prefix(repo_path, store_path)
            targets, disc_skipped, trunc_files, trunc_depth = _discover_instruction_files(
                root_fd,
                extra_excluded_prefix=extra_excl,
                max_files=max_files,
            )
            skipped.extend(disc_skipped)
            if trunc_files:
                caps_hit["max_files"] = True
            if trunc_depth:
                caps_hit["max_walk_depth"] = True

        for rel_str, parts in targets:
            remaining = max_total_bytes - total_bytes_read
            if remaining <= 0:
                caps_hit["max_total_bytes"] = True
                skipped.append({"path": rel_str, "reason": "max_total_bytes_cap"})
                continue
            raw, err_reason, bytes_read = _read_file_via_root_fd(
                root_fd,
                parts,
                rel_display=rel_str,
                max_file_bytes=max_file_bytes,
                max_remaining_bytes=remaining,
            )
            total_bytes_read += bytes_read
            if err_reason is not None or raw is None:
                if err_reason == "max_total_bytes_cap":
                    caps_hit["max_total_bytes"] = True
                    skipped.append({"path": rel_str, "reason": "max_total_bytes_cap"})
                else:
                    caps_hit["max_file_bytes"] = True
                    skipped.append({"path": rel_str, "reason": "max_file_bytes_cap"})
                continue

            text = raw.decode("utf-8", errors="replace")
            lines = text.splitlines()
            line_count = len(lines)
            char_count = len(text)
            word_count = len(text.split())
            est_tokens = round(char_count / 4)

            try:
                mentioned_files.add(repository_path(rel_str))
            except SimError:
                pass

            dead_refs: list[dict[str, Any]] = []
            seen_dead: set[str] = set()
            dated_snapshots: list[dict[str, Any]] = []
            model_workarounds: list[dict[str, Any]] = []
            file_mentioned: set[str] = set()
            in_fence = False

            for lineno, line in enumerate(lines, 1):
                if _FENCE_RE.match(line):
                    in_fence = not in_fence
                    continue
                if in_fence:
                    continue

                # Dead-path reference detection (confined strictly inside root_fd)
                for ref in _extract_line_references(line):
                    try:
                        norm_repo_ref = repository_path(ref)
                    except SimError:
                        continue
                    if not _split_confined_rel_parts(norm_repo_ref):
                        continue
                    file_mentioned.add(norm_repo_ref)
                    mentioned_files.add(norm_repo_ref)
                    if norm_repo_ref in ref_exists_cache:
                        exists = ref_exists_cache[norm_repo_ref]
                    elif ref_checks_used >= max_ref_checks:
                        caps_hit["max_ref_checks"] = True
                        exists = True  # Stop probing once cap reached; never fabricate dead refs
                    else:
                        ref_checks_used += 1
                        exists = _path_exists_confined(root_fd, norm_repo_ref)
                        ref_exists_cache[norm_repo_ref] = exists
                        if exists and _is_existing_dir_confined(root_fd, norm_repo_ref):
                            mentioned_dirs.add(norm_repo_ref)
                    if not exists and norm_repo_ref not in seen_dead:
                        seen_dead.add(norm_repo_ref)
                        dead_refs.append({"path": norm_repo_ref, "line": lineno})

                # Dated snapshots / temporary migration notes
                for pat in _DATED_SNAPSHOT_PATTERNS:
                    m = pat.search(line)
                    if m:
                        dated_snapshots.append({
                            "line": lineno,
                            "match": m.group(0),
                            "excerpt": _single_line(line),
                        })
                        break

                # Older / specific model workarounds
                for pat in _MODEL_WORKAROUND_PATTERNS:
                    m = pat.search(line)
                    if m:
                        model_workarounds.append({
                            "line": lineno,
                            "match": m.group(0),
                            "excerpt": _single_line(line),
                        })
                        break

                # Cross-file duplicate bullet tracking
                bm = _BULLET_RE.match(line)
                if bm:
                    raw_bullet = bm.group(1).strip()
                    norm_bullet = " ".join(raw_bullet.lower().split()).rstrip(".")
                    if len(norm_bullet) >= MIN_DUPLICATE_BULLET_CHARS:
                        bullet_samples.setdefault(norm_bullet, _single_line(raw_bullet, limit=160))
                        bullet_occurrences[norm_bullet].append({"path": rel_str, "line": lineno})

            file_reports.append({
                "path": rel_str,
                "bytes": len(raw),
                "lines": line_count,
                "chars": char_count,
                "words": word_count,
                "estimated_tokens_approx": est_tokens,
                "over_60_line_rule": line_count > LINE_RULE_LIMIT,
                "dead_references": dead_refs,
                "dated_snapshots": dated_snapshots,
                "model_workarounds": model_workarounds,
                "mentioned_files": sorted(file_mentioned),
            })
    finally:
        os.close(root_fd)

    duplicates: list[dict[str, Any]] = []
    for norm_bullet, locs in bullet_occurrences.items():
        distinct_files = {loc["path"] for loc in locs}
        if len(distinct_files) >= 2:
            duplicates.append({
                "text": bullet_samples[norm_bullet],
                "normalized": norm_bullet,
                "file_count": len(distinct_files),
                "files": locs,
            })
    duplicates.sort(key=lambda item: (-item["file_count"], item["normalized"]))

    store_xref: dict[str, Any] | None = None
    if store_path is not None:
        store_xref = _cross_reference_store(
            store_path,
            repo_root=repo_path,
            mentioned_files=mentioned_files,
            mentioned_dirs=mentioned_dirs,
            model_override=model_override,
            harness_override=harness_override,
            allow_home_config=allow_home_config,
        )

    cleanup_plan = _build_cleanup_plan(
        file_reports,
        duplicates,
        store_xref,
        store_path,
        skipped=skipped,
        caps_hit=caps_hit,
    )

    return {
        "schema": PRUNE_SCHEMA,
        "read_only": True,
        "repo_root": repo_path.resolve().name or str(repo_path),
        "heuristic_note": _HEURISTIC_NOTE,
        "limits": {
            "max_files": max_files,
            "max_file_bytes": max_file_bytes,
            "max_total_bytes": max_total_bytes,
            "max_ref_checks": max_ref_checks,
            "line_rule_limit": LINE_RULE_LIMIT,
        },
        "caps_hit": caps_hit,
        "totals": {
            "files_audited": len(file_reports),
            "files_skipped": len(skipped),
            "total_bytes": total_bytes_read,
            "total_lines": sum(f["lines"] for f in file_reports),
            "total_chars": sum(f["chars"] for f in file_reports),
            "total_words": sum(f["words"] for f in file_reports),
            "total_estimated_tokens_approx": sum(f["estimated_tokens_approx"] for f in file_reports),
            "over_60_line_rule_count": sum(1 for f in file_reports if f["over_60_line_rule"]),
            "dead_references_count": sum(len(f["dead_references"]) for f in file_reports),
            "dated_snapshots_count": sum(len(f["dated_snapshots"]) for f in file_reports),
            "model_workarounds_count": sum(len(f["model_workarounds"]) for f in file_reports),
            "duplicates_count": len(duplicates),
            "ref_checks_used": ref_checks_used,
        },
        "files": file_reports,
        "duplicates": duplicates,
        "skipped": skipped,
        "store_cross_reference": store_xref,
        "cleanup_plan": cleanup_plan,
    }


def format_prune_text(report: Mapping[str, Any]) -> str:
    t = report["totals"]
    caps_hit = report.get("caps_hit") or {}
    active_caps = [k for k, v in caps_hit.items() if v]
    skipped = report.get("skipped") or []
    is_incomplete = bool(active_caps) or t["files_skipped"] > 0

    lines = [
        f"# Wise Memory Instruction Audit (read-only) — {report['repo_root']}",
        str(report["heuristic_note"]),
        (
            f"audited: {t['files_audited']} file(s), {t['files_skipped']} skipped, {t['total_lines']} lines, "
            f"~{t['total_estimated_tokens_approx']} approx tokens (chars/4 heuristic); "
            f"{t['over_60_line_rule_count']} over 60 lines, "
            f"{t['dead_references_count']} dead ref(s), "
            f"{t['dated_snapshots_count']} dated snapshot(s), "
            f"{t['model_workarounds_count']} model workaround(s), "
            f"{t['duplicates_count']} cross-file duplicate(s)."
        ),
    ]

    if is_incomplete:
        cap_str = ", ".join(active_caps) if active_caps else "none"
        lines.append(
            f"WARNING — INCOMPLETE AUDIT: {t['files_audited']} file(s) audited, "
            f"{t['files_skipped']} file(s) skipped; caps_hit: {cap_str}"
        )

    if not report["files"]:
        lines.append("(no instruction files audited)")
    else:
        lines += ["", "## Files"]
        for item in report["files"]:
            flag = " [OVER 60 LINES]" if item["over_60_line_rule"] else ""
            lines.append(
                f"- {item['path']}: {item['lines']} lines, {item['words']} words, "
                f"~{item['estimated_tokens_approx']} approx tokens{flag}"
            )
            for ref in item["dead_references"]:
                lines.append(f"    dead reference (L{ref['line']}): {ref['path']}")
            for ds in item["dated_snapshots"]:
                lines.append(f"    dated snapshot (L{ds['line']}, {ds['match']!r}): {ds['excerpt']}")
            for mw in item["model_workarounds"]:
                lines.append(f"    model workaround (L{mw['line']}, {mw['match']!r}): {mw['excerpt']}")

    if skipped:
        lines += ["", f"## Skipped files ({len(skipped)})"]
        for item in skipped:
            lines.append(f"- {item['path']}: {item['reason']}")

    if report["duplicates"]:
        lines += ["", f"## Cross-file duplicates ({len(report['duplicates'])})"]
        for dup in report["duplicates"]:
            locs = ", ".join(f"{loc['path']}:L{loc['line']}" for loc in dup["files"])
            lines.append(f"- ({dup['file_count']} files: {locs}): {dup['text']}")

    xref = report.get("store_cross_reference")
    if isinstance(xref, Mapping):
        lines += ["", f"## Store cross-reference ({xref['store']})"]
        if not xref["store_exists"]:
            lines.append("  (store does not exist; read-only audit did not create it)")
        else:
            lines.append(
                f"  active model: {xref['active_model'] or 'unknown'}; "
                f"{len(xref['model_drift'])} unverified model-drift item(s), "
                f"{len(xref['unresolved_dropped_traps'])} unresolved dropped trap(s), "
                f"{len(xref['flagged_kept'])} flagged kept attempt(s)"
            )
            for item in xref["model_drift"]:
                lines.append(
                    f"  - MODEL-DRIFT {item['id']} [{item['problem']}] "
                    f"(recorded under {item['recorded_model']}, active {item['active_model']}): "
                    f"{', '.join(item['matched_files'])}"
                )
            for trap in xref["unresolved_dropped_traps"]:
                lines.append(
                    f"  - DROPPED-TRAP {trap['id']} [{trap['problem']}] "
                    f"({', '.join(trap['matched_files'])}): regressed {', '.join(trap['regressed'])}"
                )

    if report["cleanup_plan"]:
        lines += ["", "## Read-only cleanup plan"]
        for idx, step in enumerate(report["cleanup_plan"], 1):
            lines.append(f"  {idx}. [{step['priority']}] ({step['category']}): {step['action']}")
    return "\n".join(lines) + "\n"


def format_prune_markdown(report: Mapping[str, Any]) -> str:
    t = report["totals"]
    caps_hit = report.get("caps_hit") or {}
    active_caps = [k for k, v in caps_hit.items() if v]
    skipped = report.get("skipped") or []
    is_incomplete = bool(active_caps) or t["files_skipped"] > 0

    lines = [
        f"## Wise Memory — Instruction Audit ({_md_code(str(report['repo_root']))})",
        "",
        f"_{_md_escape(str(report['heuristic_note']))}_",
        "",
    ]

    if is_incomplete:
        cap_codes = ", ".join(_md_code(k) for k in active_caps) if active_caps else "none"
        lines += [
            (
                f"> **Incomplete Audit:** {t['files_audited']} file(s) audited, "
                f"{t['files_skipped']} file(s) skipped; caps hit: {cap_codes}. "
                "Do not treat this report as a clean audit until skipped files are inspected."
            ),
            "",
        ]

    lines += [
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Files audited | {t['files_audited']} |",
        f"| Files skipped | {t['files_skipped']} |",
        f"| Caps hit | {', '.join(_md_code(k) for k in active_caps) if active_caps else 'none'} |",
        f"| Total lines | {t['total_lines']} |",
        f"| Approx tokens (chars/4 heuristic) | ~{t['total_estimated_tokens_approx']} |",
        f"| Files over 60-line guideline | {t['over_60_line_rule_count']} |",
        f"| Dead path references | {t['dead_references_count']} |",
        f"| Dated snapshots | {t['dated_snapshots_count']} |",
        f"| Model workaround cues | {t['model_workarounds_count']} |",
        f"| Cross-file duplicate bullets | {t['duplicates_count']} |",
    ]

    if report["files"]:
        lines += ["", "### Audited Files", "", "| File | Lines | Approx Tokens | Over 60 | Dead Refs | Dated | Model Workarounds |", "| --- | ---: | ---: | :---: | ---: | ---: | ---: |"]
        for item in report["files"]:
            lines.append(
                f"| {_md_code(str(item['path']))} | {item['lines']} | ~{item['estimated_tokens_approx']} | "
                f"{'YES' if item['over_60_line_rule'] else 'no'} | {len(item['dead_references'])} | "
                f"{len(item['dated_snapshots'])} | {len(item['model_workarounds'])} |"
            )

    if skipped:
        lines += ["", "### Skipped Files", "", "| File | Reason |", "| --- | --- |"]
        for item in skipped:
            lines.append(f"| {_md_code(str(item['path']))} | {_md_code(str(item['reason']))} |")

    if report["duplicates"]:
        lines += ["", "### Cross-File Duplicates", ""]
        for dup in report["duplicates"]:
            locs = ", ".join(f"{_md_code(str(loc['path']))}:L{loc['line']}" for loc in dup["files"])
            lines.append(f"- ({dup['file_count']} files: {locs}): {_md_escape(str(dup['text']))}")

    xref = report.get("store_cross_reference")
    if isinstance(xref, Mapping) and xref.get("store_exists"):
        lines += ["", f"### Store Cross-Reference ({_md_code(str(xref['store']))})", ""]
        lines.append(
            f"- **Active model:** {_md_code(str(xref['active_model'] or 'unknown'))} | "
            f"**Unverified drift:** {len(xref['model_drift'])} | "
            f"**Unresolved dropped traps:** {len(xref['unresolved_dropped_traps'])}"
        )
        for item in xref["model_drift"]:
            lines.append(
                f"- **MODEL-DRIFT** {_md_code(str(item['id']))} ({_md_code(str(item['problem']))}): "
                f"verified under {_md_code(str(item['recorded_model']))}, active {_md_code(str(item['active_model']))}"
            )
        for trap in xref["unresolved_dropped_traps"]:
            lines.append(
                f"- **DROPPED-TRAP** {_md_code(str(trap['id']))} ({_md_code(str(trap['problem']))}): "
                f"regressed {', '.join(_md_code(str(r)) for r in trap['regressed'])}"
            )

    if report["cleanup_plan"]:
        lines += ["", "### Cleanup Plan (Read-Only)", ""]
        for idx, step in enumerate(report["cleanup_plan"], 1):
            lines.append(
                f"{idx}. **[{_md_escape(str(step['priority']))}]** ({_md_code(str(step['category']))}): "
                f"{_md_escape(str(step['action']))}"
            )

    return _bound_markdown("\n".join(lines) + "\n")
