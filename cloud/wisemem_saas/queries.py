"""Pure in-memory read-only queries & evidence predicates over DB-backed attempts.

Avoids writing tenant attempt files to any shared temp directory on disk while
preserving 100% compatibility with ``wisemem.analysis`` schemas (``sim.why.v1``,
``sim.tldr.v1``) and strict test-measured reverification semantics.
"""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any, Mapping, Sequence

from wisemem.analysis import (
    TLDR_SCHEMA,
    WHY_SCHEMA,
    _attempt_cases,
    _attempt_flags,
    _compute_metrics_delta,
    _compute_pass_rate,
)
from wisemem.core import (
    PROBLEM_RE,
    SimError,
    attempt_sha256,
    case_name,
    identifier,
    repository_path,
)

from .db import extract_recorded_model

ALL_AUDIT_FLAG_KEYS: tuple[str, ...] = (
    "has_regressions",
    "kept_without_fix",
    "prediction_written_after_results",
    "uncommitted_edits",
)


def strict_json_loads(raw: str) -> Any:
    """Parse JSON rejecting duplicate keys, NaN/Infinity, and lone UTF-16 surrogates."""

    def no_dupes(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in pairs:
            if key in out:
                raise ValueError(f"duplicate JSON key: {key!r}")
            out[key] = value
        return out

    def no_const(token: str) -> Any:
        raise ValueError(f"non-standard JSON constant: {token}")

    def finite_float(token: str) -> float:
        val = float(token)
        if not math.isfinite(val):
            raise ValueError(f"non-finite JSON number: {token}")
        return val

    parsed = json.loads(raw, object_pairs_hook=no_dupes, parse_constant=no_const, parse_float=finite_float)
    stack: list[Any] = [parsed]
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            try:
                cur.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise ValueError("JSON string contains lone UTF-16 surrogate") from exc
        elif isinstance(cur, list):
            stack.extend(cur)
        elif isinstance(cur, dict):
            stack.extend(cur.keys())
            stack.extend(cur.values())
    return parsed


def store_snapshot_etag(entries: Sequence[Mapping[str, Any]]) -> str:
    """Compute snapshot ETag identical to ``wisemem_cloud.server._store_snapshot_etag``."""

    pairs = sorted(
        ([row["attempt"]["id"], row.get("etag") or attempt_sha256(row["attempt"])] for row in entries),
        key=lambda item: item[0],
    )
    canonical = json.dumps(pairs, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def passing_cases(attempt: Mapping[str, Any]) -> set[str]:
    measured = attempt.get("measured")
    if not isinstance(measured, Mapping):
        return set()
    return (
        {row["id"] for row in measured.get("fixed", [])}
        | set(measured.get("already_passing", []))
        | {row["id"] for row in measured.get("also_improved", [])}
    )


def has_any_audit_flag(attempt: Mapping[str, Any]) -> bool:
    flags = _attempt_flags(attempt.get("measured"), attempt.get("decided"))
    return any(bool(flags.get(k)) for k in ALL_AUDIT_FLAG_KEYS)


def is_attempt_reverified_under_model(
    attempt: Mapping[str, Any],
    all_kept: Sequence[Mapping[str, Any]],
    target_model: str,
) -> tuple[bool, str | None]:
    """Pure test-measured evidence predicate for model-upgrade reverification.

    Returns ``(True, verifying_attempt_id)`` ONLY when a strictly newer clean
    kept run under ``target_model`` satisfies ALL of:
    - Matching problem, evaluator, and benchmark
    - Files superset of ``attempt['files']``
    - Every fixed case of ``attempt`` (must be non-empty) passes in the verifying run
    - Strictly newer ``measured.at`` AND strictly newer ``measured.results_time``
      (against ``max(attempt.measured.at, attempt.measured.results_time)``)
    - ZERO audit flags on the verifying run INCLUDING ``kept_without_fix``,
      ``has_regressions``, ``prediction_written_after_results``, and ``uncommitted_edits``.

    Manual workbench reviews (``acknowledged`` / ``archived``) NEVER influence this predicate.
    """

    measured = attempt.get("measured")
    if not isinstance(measured, Mapping):
        return False, None
    fixed_cases = {row["id"] for row in measured.get("fixed", [])}
    if not fixed_cases:
        return False, None
    att_setting = measured.get("setting")
    if not isinstance(att_setting, Mapping):
        return False, None

    att_at = str(measured.get("at") or "")
    att_res_ts = str(measured.get("results_time") or "")
    att_latest = max(att_at, att_res_ts)
    att_files = set(attempt.get("files", []))
    att_eval = att_setting.get("evaluator")
    att_bench = att_setting.get("benchmark")

    for cand in all_kept:
        if cand.get("id") == attempt.get("id"):
            continue
        if cand.get("problem") != attempt.get("problem"):
            continue
        if extract_recorded_model(cand) != target_model:
            continue
        c_meas = cand.get("measured")
        c_dec = cand.get("decided")
        if not isinstance(c_meas, Mapping) or not isinstance(c_dec, Mapping) or not c_dec.get("kept"):
            continue
        c_at = str(c_meas.get("at") or "")
        c_res_ts = str(c_meas.get("results_time") or "")
        if c_at <= att_latest or c_res_ts <= att_latest:
            continue
        c_flags = _attempt_flags(c_meas, c_dec)
        if any(bool(c_flags.get(k)) for k in ALL_AUDIT_FLAG_KEYS):
            continue
        c_setting = c_meas.get("setting")
        if not isinstance(c_setting, Mapping):
            continue
        if c_setting.get("evaluator") != att_eval or c_setting.get("benchmark") != att_bench:
            continue
        if not att_files.issubset(set(cand.get("files", []))):
            continue
        if fixed_cases.issubset(passing_cases(cand)):
            return True, str(cand["id"])
    return False, None


def is_dropped_trap_resolved(
    dropped_attempt: Mapping[str, Any],
    all_kept: Sequence[Mapping[str, Any]],
) -> tuple[bool, str | None]:
    """Return ``(True, resolving_attempt_id)`` when a strictly newer clean kept fix resolves a dropped trap."""

    measured = dropped_attempt.get("measured")
    if not isinstance(measured, Mapping):
        return False, None
    att_setting = measured.get("setting")
    if not isinstance(att_setting, Mapping):
        return False, None

    att_at = str(measured.get("at") or "")
    att_res_ts = str(measured.get("results_time") or "")
    att_latest = max(att_at, att_res_ts)
    att_files = set(dropped_attempt.get("files", []))
    att_eval = att_setting.get("evaluator")
    att_bench = att_setting.get("benchmark")
    required_passing = {row["id"] for row in measured.get("regressed", [])} | set(dropped_attempt.get("predicted", []))

    for cand in all_kept:
        if cand.get("problem") != dropped_attempt.get("problem"):
            continue
        c_meas = cand.get("measured")
        c_dec = cand.get("decided")
        if not isinstance(c_meas, Mapping) or not isinstance(c_dec, Mapping) or not c_dec.get("kept"):
            continue
        c_at = str(c_meas.get("at") or "")
        c_res_ts = str(c_meas.get("results_time") or "")
        if c_at <= att_latest or c_res_ts <= att_latest:
            continue
        c_flags = _attempt_flags(c_meas, c_dec)
        if any(bool(c_flags.get(k)) for k in ALL_AUDIT_FLAG_KEYS):
            continue
        c_setting = c_meas.get("setting")
        if not isinstance(c_setting, Mapping):
            continue
        if c_setting.get("evaluator") != att_eval or c_setting.get("benchmark") != att_bench:
            continue
        if not att_files.issubset(set(cand.get("files", []))):
            continue
        if required_passing.issubset(passing_cases(cand)):
            return True, str(cand["id"])
    return False, None


def why_over_attempts(
    attempts_with_meta: Sequence[Mapping[str, Any]],
    *,
    files: Sequence[str] = (),
    cases: Sequence[str] = (),
    problem: str | None = None,
    include_repo_meta: bool = False,
) -> dict[str, Any]:
    """In-memory equivalent of ``wisemem.analysis.why`` over DB rows."""

    if problem is not None:
        if not isinstance(problem, str) or not PROBLEM_RE.fullmatch(problem):
            raise SimError("problem must be a short slug such as flaky-retry-on-timeout (a-z, 0-9, hyphens)")
    if not files and not cases and problem is None:
        raise SimError("give at least one of file, case, or problem")
    norm_files = sorted({repository_path(path) for path in files})
    norm_cases = sorted({case_name(item, what="case") for item in cases})
    file_set, case_set = set(norm_files), set(norm_cases)

    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    unmeasured: list[dict[str, Any]] = []

    ordered = sorted(
        attempts_with_meta,
        key=lambda row: (row["attempt"]["predicted_at"], row["attempt"]["id"]),
    )
    for row in ordered:
        attempt = row["attempt"]
        matched_problem = bool(problem is not None and attempt["problem"] == problem)
        matched_files = sorted(set(attempt["files"]) & file_set)
        matched_cases = sorted(_attempt_cases(attempt) & case_set)
        if not (matched_problem or matched_files or matched_cases):
            continue
        item: dict[str, Any] = {
            "id": attempt["id"],
            "problem": attempt["problem"],
            "what": attempt["what"],
            "files": list(attempt["files"]),
            "predicted": list(attempt["predicted"]),
            "predicted_at": attempt["predicted_at"],
            "matched_on": {"problem": matched_problem, "files": matched_files, "cases": matched_cases},
            "measured": attempt["measured"],
            "decided": attempt["decided"],
            "flags": _attempt_flags(attempt["measured"], attempt["decided"]),
        }
        if include_repo_meta:
            item["repo_id"] = row.get("repo_id")
            item["repo_full_name"] = row.get("repo_full_name")
        if attempt["decided"] is None:
            unmeasured.append(item)
        elif attempt["decided"]["kept"]:
            kept.append(item)
        else:
            dropped.append(item)

    return {
        "schema": WHY_SCHEMA,
        "query": {"problem": problem, "files": norm_files, "cases": norm_cases},
        "total_attempts_in_store": len(ordered),
        "matched_count": len(kept) + len(dropped) + len(unmeasured),
        "kept": kept,
        "dropped": dropped,
        "unmeasured": unmeasured,
    }


def tldr_over_attempts(
    attempts: Sequence[Mapping[str, Any]],
    *,
    problem: str | None = None,
    files: Sequence[str] = (),
    cases: Sequence[str] = (),
    evaluator: str | None = None,
) -> dict[str, Any]:
    """In-memory equivalent of ``wisemem.analysis.tldr`` over DB attempts."""

    if problem is not None and not PROBLEM_RE.fullmatch(problem):
        raise SimError("problem must be a short slug such as flaky-retry-on-timeout (a-z, 0-9, hyphens)")
    norm_files = sorted({repository_path(path) for path in files})
    norm_cases = sorted({case_name(item, what="case") for item in cases})
    norm_eval = identifier(evaluator, what="evaluator") if evaluator is not None else None

    ordered = sorted(attempts, key=lambda item: (item["predicted_at"], item["id"]))
    has_selector = problem is not None or bool(norm_files) or bool(norm_cases)
    file_set, case_set = set(norm_files), set(norm_cases)

    matched: list[Mapping[str, Any]] = []
    for attempt in ordered:
        if has_selector:
            ok_prob = problem is not None and attempt["problem"] == problem
            ok_file = bool(set(attempt["files"]) & file_set)
            ok_case = bool(_attempt_cases(attempt) & case_set)
            if not (ok_prob or ok_file or ok_case):
                continue
        matched.append(attempt)

    unmeasured_count = sum(1 for item in matched if item["measured"] is None)
    measured_list = [item for item in matched if item["measured"] is not None]
    if norm_eval is not None:
        measured_list = [item for item in measured_list if item["measured"]["setting"]["evaluator"] == norm_eval]

    what_worked: list[dict[str, Any]] = []
    what_hurt_or_did_not_help: list[dict[str, Any]] = []

    for attempt in measured_list:
        meas = attempt["measured"]
        dec = attempt["decided"]
        pass_rate = _compute_pass_rate(meas)
        metrics = _compute_metrics_delta(meas)
        fixed_n = len(meas["fixed"])
        pred_n = len(attempt["predicted"])
        reg_n = len(meas["regressed"])
        kept = bool(dec["kept"])

        if kept and fixed_n > 0 and reg_n == 0:
            status_tag = "kept"
            bucket = what_worked
        elif not kept:
            status_tag = "dropped"
            bucket = what_hurt_or_did_not_help
        elif reg_n > 0 and fixed_n == 0:
            status_tag = "kept, 0 fixed & regressed"
            bucket = what_hurt_or_did_not_help
        elif reg_n > 0:
            status_tag = "kept, regressed"
            bucket = what_hurt_or_did_not_help
        else:
            status_tag = "kept, 0 fixed"
            bucket = what_hurt_or_did_not_help

        bucket.append({
            "id": attempt["id"],
            "problem": attempt["problem"],
            "what": attempt["what"],
            "files": list(attempt["files"]),
            "kept": kept,
            "status_tag": status_tag,
            "predicted_count": pred_n,
            "fixed_count": fixed_n,
            "missed_count": len(meas["missed"]),
            "regressed_count": reg_n,
            "pass_rate": pass_rate,
            "metrics": metrics,
            "prediction_written_after_results": bool(meas["prediction_written_after_results"]),
            "note": dec["note"],
        })

    return {
        "schema": TLDR_SCHEMA,
        "query": {"problem": problem, "files": norm_files, "cases": norm_cases, "evaluator": norm_eval},
        "counts": {
            "total_in_store": len(ordered),
            "measured_in_scope": len(measured_list),
            "worked": len(what_worked),
            "hurt_or_no_gain": len(what_hurt_or_did_not_help),
            "unmeasured_in_scope": unmeasured_count,
        },
        "what_hurt_or_did_not_help": what_hurt_or_did_not_help,
        "what_worked": what_worked,
    }
