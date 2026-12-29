"""Dedicated Stateless Read-Only Remote MCP HTTP Dispatcher (``POST /mcp``).

Security guardrails (Codex Remote MCP):
- Does NOT reuse mutable ``wisemem_agent.mcp.MCPServer``.
- Pins ``MCP-Protocol-Version: 2025-03-26`` on every response.
- Validates ``Origin`` header against configured allowlist whenever ``Origin`` is present.
- Requires authenticated Bearer API key on EVERY request.
- Bounds request body (<= 128 KiB) and serialized response size (<= 512 KiB).
- Exposes ONLY 3 read-only tools:
  1. ``wisemem_why`` (args: ``repo_id``, optional ``files``, ``cases``, ``problem``)
  2. ``wisemem_tldr`` (args: ``repo_id``, optional ``problem``, ``files``, ``cases``, ``evaluator``)
  3. ``wisemem_upgrade_plan`` (args: ``repo_id``, REQUIRED explicit ``model``, optional ``evaluator``)
- Rejects unknown properties, unknown tools, write tools, and host filesystem paths;
  NEVER reads SaaS host ``$HOME`` or environment variables for model detection.
"""

from __future__ import annotations

import json
import shlex
from typing import Any, Mapping

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from wisemem.analysis import _attempt_flags
from wisemem.core import SimError, identifier

from .auth import AuthContext, authenticate_bearer
from .db import Database, extract_recorded_model
from .http_utils import REPO_ID_RE, read_bounded_body
from .queries import (
    ALL_AUDIT_FLAG_KEYS,
    is_attempt_reverified_under_model,
    strict_json_loads,
    tldr_over_attempts,
    why_over_attempts,
)

router = APIRouter()

MCP_PROTOCOL_VERSION = "2025-03-26"
MAX_MCP_REQUEST_BYTES = 128 * 1024
MAX_MCP_RESPONSE_BYTES = 512 * 1024
MAX_MCP_BATCH_SIZE = 20

_MCP_HEADERS = {"MCP-Protocol-Version": MCP_PROTOCOL_VERSION}

_TOOL_DEFS: list[dict[str, Any]] = [
    {
        "name": "wisemem_why",
        "description": "Read-only lookup of recorded attempts matching any supplied file, case, or problem in a repository.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["repo_id"],
            "properties": {
                "repo_id": {"type": "string"},
                "files": {"type": "array", "items": {"type": "string"}},
                "cases": {"type": "array", "items": {"type": "string"}},
                "problem": {"type": "string"},
            },
        },
    },
    {
        "name": "wisemem_tldr",
        "description": "Read-only laconic before/after pass-rate and metric delta summary for a repository.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["repo_id"],
            "properties": {
                "repo_id": {"type": "string"},
                "problem": {"type": "string"},
                "files": {"type": "array", "items": {"type": "string"}},
                "cases": {"type": "array", "items": {"type": "string"}},
                "evaluator": {"type": "string"},
            },
        },
    },
    {
        "name": "wisemem_upgrade_plan",
        "description": "Read-only model-upgrade re-verification plan for an explicit target model.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["repo_id", "model"],
            "properties": {
                "repo_id": {"type": "string"},
                "model": {"type": "string"},
                "evaluator": {"type": "string"},
            },
        },
    },
]

_ALLOWED_PROPS: dict[str, frozenset[str]] = {
    t["name"]: frozenset(t["inputSchema"]["properties"].keys()) for t in _TOOL_DEFS
}


def _mcp_json(payload: Mapping[str, Any] | list[dict[str, Any]], *, status_code: int = 200) -> JSONResponse:
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(encoded) > MAX_MCP_RESPONSE_BYTES:
        if isinstance(payload, list):
            correlated_errors: list[dict[str, Any]] = []
            for item in payload:
                raw_id = item.get("id") if isinstance(item, Mapping) else None
                safe_id = raw_id if (raw_id is None or type(raw_id) in (str, int)) else None
                correlated_errors.append({
                    "jsonrpc": "2.0",
                    "id": safe_id,
                    "error": {
                        "code": -32000,
                        "message": f"response exceeds maximum size ({MAX_MCP_RESPONSE_BYTES} bytes); narrow query filters or split batch",
                    },
                })
            return JSONResponse(status_code=200, content=correlated_errors, headers=_MCP_HEADERS)
        err_id = payload.get("id") if isinstance(payload, Mapping) else None
        safe_id = err_id if (err_id is None or type(err_id) in (str, int)) else None
        fallback = {
            "jsonrpc": "2.0",
            "id": safe_id,
            "error": {
                "code": -32000,
                "message": f"response exceeds maximum size ({MAX_MCP_RESPONSE_BYTES} bytes); narrow query filters",
            },
        }
        return JSONResponse(status_code=200, content=fallback, headers=_MCP_HEADERS)
    content: Any = dict(payload) if isinstance(payload, Mapping) else list(payload)
    return JSONResponse(status_code=status_code, content=content, headers=_MCP_HEADERS)


def _require_str(args: Mapping[str, Any], key: str, *, required: bool = True) -> str | None:
    if key not in args or args[key] is None:
        if required:
            raise SimError(f"missing required string argument {key!r}")
        return None
    val = args[key]
    if type(val) is not str:
        raise SimError(f"argument {key!r} must be a string")
    return val


def _require_str_list(args: Mapping[str, Any], key: str) -> list[str]:
    if key not in args or args[key] is None:
        return []
    val = args[key]
    if not isinstance(val, list) or not all(type(item) is str for item in val):
        raise SimError(f"argument {key!r} must be an array of strings")
    return list(val)


def _validate_mcp_repo_id(repo_id: str) -> str:
    if not REPO_ID_RE.fullmatch(repo_id) or repo_id in (".", "..") or ".." in repo_id:
        raise SimError(f"invalid repo_id {repo_id!r}; filesystem paths are not allowed")
    return repo_id


def _build_remote_upgrade_plan(
    *,
    repo_id: str,
    attempts: list[dict[str, Any]],
    target_model: str,
    evaluator: str | None = None,
) -> dict[str, Any]:
    clean_model = target_model.strip()
    if not clean_model or len(clean_model) > 120 or any(ord(c) < 32 for c in clean_model):
        raise SimError("argument 'model' must be a non-empty printable model identifier")
    norm_eval = identifier(evaluator, what="evaluator") if evaluator is not None else None

    unmeasured_count = sum(1 for att in attempts if att.get("measured") is None)
    all_kept = [
        att
        for att in attempts
        if att.get("measured") is not None and att.get("decided") is not None and att["decided"]["kept"]
    ]

    flagged_kept_for_human_review: list[dict[str, Any]] = []
    flagged_by_id: dict[str, dict[str, Any]] = {}
    for att in all_kept:
        if norm_eval is not None and att["measured"]["setting"]["evaluator"] != norm_eval:
            continue
        flags = _attempt_flags(att["measured"], att["decided"])
        if any(bool(flags.get(k)) for k in ALL_AUDIT_FLAG_KEYS):
            flagged_item = {
                "id": att["id"],
                "problem": att["problem"],
                "what": att["what"],
                "files": list(att["files"]),
                "flags": flags,
                "note": att["decided"]["note"],
            }
            flagged_kept_for_human_review.append(flagged_item)
            flagged_by_id[att["id"]] = flagged_item

    items: list[dict[str, Any]] = []
    by_problem: dict[str, dict[str, Any]] = {}
    all_files: set[str] = set()
    all_fixed_cases: set[str] = set()

    for att in all_kept:
        if norm_eval is not None and att["measured"]["setting"]["evaluator"] != norm_eval:
            continue
        rec_model = extract_recorded_model(att)
        if not rec_model or rec_model == clean_model:
            continue
        reverified, _ = is_attempt_reverified_under_model(att, all_kept, clean_model)
        if reverified:
            continue
        aid = att["id"]
        files = list(att["files"])
        fixed_cases = [row["id"] for row in att["measured"]["fixed"]]
        all_files.update(files)
        all_fixed_cases.update(fixed_cases)
        flags = _attempt_flags(att["measured"], att["decided"])
        flagged = flagged_by_id.get(aid)
        diff = {
            "evaluator": None,
            "benchmark": None,
            "instrument": {},
            "labels": {"model": {"actual": rec_model, "reference": clean_model}},
        }
        items.append({
            "id": aid,
            "problem": att["problem"],
            "what": att["what"],
            "files": files,
            "fixed_cases": fixed_cases,
            "recorded_model": rec_model,
            "target_model": clean_model,
            "diff": diff,
            "flags": flags,
            "overlapping_flags": flagged["flags"] if flagged is not None else None,
            "review_note": (
                f"Re-verify fixed cases under model {clean_model}."
                if fixed_cases
                else "No predicted cases were fixed in this earlier run; human review needed (no predict template emitted)."
            ),
        })
        if fixed_cases:
            group = by_problem.setdefault(att["problem"], {"files": set(), "cases": set(), "attempt_ids": []})
            group["files"].update(files)
            group["cases"].update(fixed_cases)
            group["attempt_ids"].append(aid)

    templates = []
    for slug, group in sorted(by_problem.items()):
        argv = [
            "wisemem", "predict",
            "--problem", slug,
            "--what", f"<TODO: describe re-verification under {clean_model}>",
        ]
        for path in sorted(group["files"]):
            argv.extend(["--file", path])
        for case in sorted(group["cases"]):
            argv.extend(["--predict", case])
        templates.append({
            "problem": slug,
            "source_attempt_ids": group["attempt_ids"],
            "files": sorted(group["files"]),
            "cases": sorted(group["cases"]),
            "command": " ".join(shlex.quote(arg) for arg in argv),
        })

    return {
        "schema": "sim.upgrade_plan.v1",
        "store": f"remote:{repo_id}",
        "repo_id": repo_id,
        "evaluator_filter": norm_eval,
        "reference": {
            "id": f"explicit:{clean_model}",
            "auto_detected": False,
            "model": clean_model,
        },
        "counts": {
            "different_setting_kept": len(items),
            "unique_files": len(all_files),
            "unique_fixed_cases": len(all_fixed_cases),
            "command_templates": len(templates),
            "flagged_kept_in_scope": len(flagged_kept_for_human_review),
            "unmeasured_evaluator_unknown": unmeasured_count,
        },
        "unique_files": sorted(all_files),
        "unique_fixed_cases": sorted(all_fixed_cases),
        "different_setting_from_reference": items,
        "command_templates": templates,
        "flagged_kept_for_human_review": flagged_kept_for_human_review,
    }


def _dispatch_readonly_tool(db: Database, auth: AuthContext, name: str, args: Mapping[str, Any]) -> Any:
    if name not in _ALLOWED_PROPS:
        raise SimError(f"unknown or disallowed tool {name!r}; remote MCP exposes read-only tools only")
    extra = sorted(set(args.keys()) - _ALLOWED_PROPS[name])
    if extra:
        raise SimError(f"unknown argument(s) for {name}: {', '.join(extra)}")

    repo_id = _validate_mcp_repo_id(_require_str(args, "repo_id", required=True) or "")
    repo = db.get_repo(auth.org_id, repo_id)
    if repo is None:
        raise SimError(f"repository {repo_id!r} not found for authenticated organization")

    rows = db.list_attempts(auth.org_id, repo_id)
    attempts = [row["attempt"] for row in rows]

    if name == "wisemem_why":
        return why_over_attempts(
            rows,
            files=_require_str_list(args, "files"),
            cases=_require_str_list(args, "cases"),
            problem=_require_str(args, "problem", required=False),
        )
    if name == "wisemem_tldr":
        return tldr_over_attempts(
            attempts,
            problem=_require_str(args, "problem", required=False),
            files=_require_str_list(args, "files"),
            cases=_require_str_list(args, "cases"),
            evaluator=_require_str(args, "evaluator", required=False),
        )
    if name == "wisemem_upgrade_plan":
        model = _require_str(args, "model", required=True)
        assert model is not None
        return _build_remote_upgrade_plan(
            repo_id=repo_id,
            attempts=attempts,
            target_model=model,
            evaluator=_require_str(args, "evaluator", required=False),
        )
    raise SimError(f"unknown tool {name!r}")  # pragma: no cover


def _is_jsonrpc_response(msg: Any) -> bool:
    """Return True if ``msg`` is a valid JSON-RPC 2.0 response object (result or error, no method)."""

    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" in msg:
        return False
    if "id" not in msg:
        return False
    req_id = msg.get("id")
    if req_id is not None and type(req_id) not in (str, int):
        return False
    has_result = "result" in msg
    has_error = "error" in msg
    if has_result == has_error:
        return False
    if has_error:
        err = msg["error"]
        if not isinstance(err, dict) or type(err.get("code")) is not int or type(err.get("message")) is not str:
            return False
    return True


def _handle_rpc_message(
    msg: Any,
    *,
    db: Database,
    auth: AuthContext,
) -> tuple[dict[str, Any] | None, int]:
    """Process one JSON-RPC 2.0 message, returning ``(response_dict_or_none, http_status)``."""

    if _is_jsonrpc_response(msg):
        return None, 202

    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or type(msg.get("method")) is not str:
        raw_id = msg.get("id") if isinstance(msg, dict) else None
        safe_id = raw_id if (raw_id is None or type(raw_id) in (str, int)) else None
        return (
            {"jsonrpc": "2.0", "id": safe_id, "error": {"code": -32600, "message": "invalid JSON-RPC 2.0 request"}},
            400,
        )

    method = msg["method"]
    is_notification = "id" not in msg
    req_id = msg.get("id")

    if not is_notification and req_id is not None and type(req_id) not in (str, int):
        return (
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "request 'id' must be string, int, or null"}},
            400,
        )

    params = msg.get("params", {})
    if params is None:
        params = {}
    if not isinstance(params, dict):
        if is_notification:
            return (
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32602, "message": "params must be a JSON object"}},
                400,
            )
        return (
            {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "params must be a JSON object"}},
            400,
        )

    # JSON-RPC 2.0 & MCP 2025-03-26 notifications carry no "id" and receive NO JSON-RPC response body.
    if is_notification:
        return None, 202

    if method == "initialize":
        return (
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "wisemem-cloud-mcp", "version": "0.1.0"},
                },
            },
            200,
        )

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}, 200

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": _TOOL_DEFS}}, 200

    if method == "tools/call":
        tool_name = params.get("name")
        tool_args = params.get("arguments", {})
        if type(tool_name) is not str or not isinstance(tool_args, dict):
            return (
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "tools/call requires string 'name' and object 'arguments'"},
                },
                200,
            )
        try:
            result = _dispatch_readonly_tool(db, auth, tool_name, tool_args)
        except SimError as exc:
            return (
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": str(exc)}], "isError": True},
                },
                200,
            )
        rendered = json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False)
        return (
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": rendered}], "isError": False},
            },
            200,
        )

    return (
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"method not found: {method}"},
        },
        200,
    )


def _execute_mcp_payload(
    payload: Any,
    *,
    db: Database,
    auth: AuthContext,
) -> tuple[dict[str, Any] | list[dict[str, Any]] | None, int]:
    if isinstance(payload, list):
        if len(payload) == 0:
            return (
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "empty JSON-RPC batch"}},
                400,
            )
        if len(payload) > MAX_MCP_BATCH_SIZE:
            return (
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": f"JSON-RPC batch exceeds max size ({MAX_MCP_BATCH_SIZE})"},
                },
                400,
            )
        responses: list[dict[str, Any]] = []
        for item in payload:
            resp, _ = _handle_rpc_message(item, db=db, auth=auth)
            if resp is not None:
                responses.append(resp)
        if not responses:
            return None, 202
        return responses, 200

    return _handle_rpc_message(payload, db=db, auth=auth)


@router.post("/mcp")
async def remote_mcp(request: Request) -> Response:
    cfg = request.app.state.config
    db: Database = request.app.state.db

    # 1. Validate Origin against allowlist whenever Origin header is present.
    origin = request.headers.get("origin")
    if origin is not None:
        norm_origin = origin.strip().rstrip("/").lower()
        if norm_origin not in cfg.mcp_allowed_origins:
            return JSONResponse(
                status_code=403,
                content={"error": f"Origin {origin!r} is not in MCP allowlist"},
                headers=_MCP_HEADERS,
            )

    # 2. Authenticate Bearer API key on EVERY request.
    auth = await run_in_threadpool(authenticate_bearer, request, db, min_role="read")

    # 3. Bound request body strictly (<= 128 KiB).
    raw = await read_bounded_body(request, max_bytes=MAX_MCP_REQUEST_BYTES)
    try:
        msg = strict_json_loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        return _mcp_json(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"parse error: {exc}"}},
            status_code=400,
        )

    result_payload, status_code = await run_in_threadpool(_execute_mcp_payload, msg, db=db, auth=auth)
    if result_payload is None:
        return Response(status_code=202, content=b"", headers=_MCP_HEADERS)
    return _mcp_json(result_payload, status_code=status_code)
