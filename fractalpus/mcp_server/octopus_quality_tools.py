"""MCP tool adapters for Fractalpus Octopus Quality & Proof Reflexes.

Exposes three living MCP tools:
- ``octopus_quality_reflex``
- ``octopus_verify_proof_capsule``
- ``octopus_causal_replay``

Pure Python 3.10+ stdlib only, zero import-time side effects.
Does NOT mutate ``fractalpus.mcp_server.tools._TOOL_REGISTRY`` at import time;
call ``register_octopus_quality_tools()`` explicitly to opt in.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from fractalpus.mcp_server.tools import (
    _TOOL_REGISTRY,
    MCPToolError,
    MCPToolSpec,
    _json_safe,
    validate_safe_repo_path,
)

__all__ = [
    "OCTOPUS_QUALITY_REFLEX_MODES",
    "OCTOPUS_QUALITY_TOOL_SPECS",
    "list_octopus_quality_tools",
    "get_octopus_quality_tool",
    "register_octopus_quality_tools",
    "unregister_octopus_quality_tools",
    "call_octopus_quality_tool",
]

OCTOPUS_QUALITY_REFLEX_MODES: tuple[str, ...] = (
    "fast",
    "proof",
    "full",
)

_PATH_ARGUMENT_KEYS: tuple[str, ...] = (
    "ledger_path",
    "capsule_out_dir",
    "replay_out_dir",
    "capsule_path",
)


def _validate_optional_repo_path(
    args: dict[str, Any],
    field_name: str,
    repo_root: Path,
) -> Path | None:
    """Validate an optional filesystem path argument against ``repo_root``."""
    raw = args.get(field_name)
    if raw is None:
        return None
    if not isinstance(raw, (str, Path)):
        raise MCPToolError(f"Field '{field_name}' must be a path string when provided.")
    return validate_safe_repo_path(raw, repo_root, allow_none=False)


def _require_non_empty_str(args: dict[str, Any], field_name: str) -> str:
    value = args.get(field_name)
    if not isinstance(value, str) or not value.strip():
        raise MCPToolError(f"Field '{field_name}' is required and must be a non-empty string.")
    return value.strip()


def _validate_optional_str(
    args: dict[str, Any],
    field_name: str,
    *,
    default: str | None = None,
) -> str | None:
    value = args.get(field_name)
    if value is None:
        return default
    if not isinstance(value, str):
        raise MCPToolError(f"Field '{field_name}' must be a string when provided.")
    return value


def _validate_enum(
    args: dict[str, Any],
    field_name: str,
    allowed: tuple[str, ...],
    *,
    default: str,
) -> str:
    value = args.get(field_name)
    if value is None:
        return default
    if not isinstance(value, str) or value not in allowed:
        raise MCPToolError(
            f"Invalid '{field_name}': {value!r}. Must be one of: {', '.join(allowed)}."
        )
    return value


def _validate_optional_str_list(args: dict[str, Any], field_name: str) -> list[str] | None:
    value = args.get(field_name)
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise MCPToolError(f"Field '{field_name}' must be an array of strings when provided.")
    return list(value)


def _validate_optional_dict(args: dict[str, Any], field_name: str) -> dict[str, Any] | None:
    value = args.get(field_name)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise MCPToolError(f"Field '{field_name}' must be a JSON object when provided.")
    return dict(value)


def _validate_optional_str_dict(args: dict[str, Any], field_name: str) -> dict[str, str] | None:
    value = args.get(field_name)
    if value is None:
        return None
    if not isinstance(value, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    ):
        raise MCPToolError(
            f"Field '{field_name}' must be a JSON object mapping strings to strings when provided."
        )
    return dict(value)


def _validate_optional_dict_list(
    args: dict[str, Any],
    field_name: str,
) -> list[dict[str, Any]] | None:
    value = args.get(field_name)
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise MCPToolError(
            f"Field '{field_name}' must be an array of JSON objects when provided."
        )
    return [dict(item) for item in value]


def _validate_optional_scores(args: dict[str, Any], field_name: str) -> list[float] | None:
    value = args.get(field_name)
    if value is None:
        return None
    if not isinstance(value, list):
        raise MCPToolError(f"Field '{field_name}' must be an array of numbers when provided.")
    scores: list[float] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise MCPToolError(
                f"Field '{field_name}' must contain only finite numbers when provided."
            )
        num = float(item)
        if not math.isfinite(num):
            raise MCPToolError(
                f"Field '{field_name}' must contain only finite numbers when provided."
            )
        scores.append(num)
    return scores


def _validate_exit_code(args: dict[str, Any], field_name: str, *, default: int = 1) -> int:
    value = args.get(field_name)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise MCPToolError(f"Field '{field_name}' must be an integer when provided.")
    return value


def _finalize_json_result(payload: dict[str, Any]) -> dict[str, Any]:
    safe_result = _json_safe(payload)
    json.dumps(safe_result)
    return safe_result


def _load_reflex_deps() -> tuple[Any, Any]:
    """Lazily import OctopusReflexRunner and summarize_organ_ledger."""
    try:
        from fractalpus.octopus_reflexes.ledger import summarize_organ_ledger
        from fractalpus.octopus_reflexes.runner import OctopusReflexRunner
    except ImportError as exc:
        raise MCPToolError(f"fractalpus.octopus_reflexes.runner is not available: {exc}") from exc
    return OctopusReflexRunner, summarize_organ_ledger


def _handle_octopus_quality_reflex(
    args: dict[str, Any],
    repo_root: Path,
) -> dict[str, Any]:
    root = Path(repo_root).resolve()
    mode = _validate_enum(args, "mode", OCTOPUS_QUALITY_REFLEX_MODES, default="fast")

    resolved_ledger = _validate_optional_repo_path(args, "ledger_path", root)
    resolved_capsule_out_dir = _validate_optional_repo_path(args, "capsule_out_dir", root)
    resolved_replay_out_dir = _validate_optional_repo_path(args, "replay_out_dir", root)

    changed_files = _validate_optional_str_list(args, "changed_files")
    diff_text = _validate_optional_str(args, "diff_text")
    file_contents = _validate_optional_str_dict(args, "file_contents")
    scores = _validate_optional_scores(args, "scores")
    holdout_samples = _validate_optional_dict_list(args, "holdout_samples")
    claims = _validate_optional_dict_list(args, "claims")
    evidence_artifacts = _validate_optional_dict(args, "evidence_artifacts")
    failure_source = _validate_optional_str(args, "failure_source")
    failure_command = _validate_optional_str(args, "failure_command")
    failure_exit_code = _validate_exit_code(args, "failure_exit_code", default=1)
    failure_stdout = _validate_optional_str(args, "failure_stdout", default="") or ""
    failure_stderr = _validate_optional_str(args, "failure_stderr", default="") or ""
    trace_events = _validate_optional_dict_list(args, "trace_events")
    execution_id = _validate_optional_str(args, "execution_id")

    OctopusReflexRunner, summarize_organ_ledger = _load_reflex_deps()

    try:
        from fractalpus.octopus_reflexes.paths import diff_paths, evidence_paths, repo_path

        # Preflight the entire request before full mode can emit even fast receipts.
        for target in (
            *(changed_files or []), *(file_contents or {}),
            *diff_paths(diff_text or ""), *evidence_paths(evidence_artifacts),
        ):
            repo_path(root, target)
            validate_safe_repo_path(target, root, allow_none=False)
        runner = OctopusReflexRunner(root, ledger_path=resolved_ledger)
        if mode == "fast":
            res = runner.run_fast_edit(
                changed_files=changed_files,
                diff_text=diff_text,
                file_contents=file_contents,
                execution_id=execution_id,
            )
            payload = dict(res.to_dict())
            payload["mode"] = "fast"
            payload["ledger_path"] = str(runner.ledger_path)
            payload["ledger_summary"] = summarize_organ_ledger(runner.ledger_path)
            return _finalize_json_result(payload)

        if mode == "proof":
            res = runner.run_pre_pr_proof(
                changed_files=changed_files,
                diff_text=diff_text,
                scores=scores,
                holdout_samples=holdout_samples,
                claims=claims,
                evidence_artifacts=evidence_artifacts,
                capsule_out_dir=resolved_capsule_out_dir,
                execution_id=execution_id,
            )
            payload = dict(res.to_dict())
            payload["mode"] = "proof"
            payload["ledger_path"] = str(runner.ledger_path)
            payload["ledger_summary"] = summarize_organ_ledger(runner.ledger_path)
            return _finalize_json_result(payload)

        if mode == "full":
            res_dict = runner.run_full_suite(
                changed_files=changed_files,
                diff_text=diff_text,
                file_contents=file_contents,
                scores=scores,
                holdout_samples=holdout_samples,
                claims=claims,
                evidence_artifacts=evidence_artifacts,
                capsule_out_dir=resolved_capsule_out_dir,
                failure_source=failure_source,
                failure_command=failure_command,
                failure_exit_code=failure_exit_code,
                failure_stdout=failure_stdout,
                failure_stderr=failure_stderr,
                trace_events=trace_events,
                replay_out_dir=resolved_replay_out_dir,
                execution_id=execution_id,
            )
            payload = dict(res_dict)
            payload["mode"] = "full"
            return _finalize_json_result(payload)
    except ValueError as exc:
        raise MCPToolError(str(exc)) from exc

    raise MCPToolError(f"Unsupported octopus_quality_reflex mode: {mode!r}.")


def _handle_octopus_verify_proof_capsule(
    args: dict[str, Any],
    repo_root: Path,
) -> dict[str, Any]:
    root = Path(repo_root).resolve()
    resolved_ledger = _validate_optional_repo_path(args, "ledger_path", root)
    resolved_capsule_path = _validate_optional_repo_path(args, "capsule_path", root)
    capsule_payload = _validate_optional_dict(args, "capsule_payload")
    expected_file_sha256 = _validate_optional_str(args, "expected_file_sha256")
    execution_id = _validate_optional_str(args, "execution_id")

    if resolved_capsule_path is None and capsule_payload is None:
        raise MCPToolError(
            "At least one of 'capsule_path' or 'capsule_payload' is required."
        )

    OctopusReflexRunner, summarize_organ_ledger = _load_reflex_deps()

    try:
        runner = OctopusReflexRunner(root, ledger_path=resolved_ledger)
        res_dict = runner.verify_proof_capsule(
            capsule_path=resolved_capsule_path,
            capsule_payload=capsule_payload,
            expected_file_sha256=expected_file_sha256,
            execution_id=execution_id,
        )
    except ValueError as exc:
        raise MCPToolError(str(exc)) from exc

    payload = dict(res_dict)
    payload["ledger_path"] = str(runner.ledger_path)
    payload["ledger_summary"] = summarize_organ_ledger(runner.ledger_path)
    return _finalize_json_result(payload)


def _handle_octopus_causal_replay(
    args: dict[str, Any],
    repo_root: Path,
) -> dict[str, Any]:
    root = Path(repo_root).resolve()
    failure_source = _require_non_empty_str(args, "failure_source")

    resolved_ledger = _validate_optional_repo_path(args, "ledger_path", root)
    resolved_replay_out_dir = _validate_optional_repo_path(args, "replay_out_dir", root)

    command = _validate_optional_str(args, "command")
    exit_code = _validate_exit_code(args, "exit_code", default=1)
    stdout = _validate_optional_str(args, "stdout", default="") or ""
    stderr = _validate_optional_str(args, "stderr", default="") or ""
    changed_files = _validate_optional_str_list(args, "changed_files")
    trace_events = _validate_optional_dict_list(args, "trace_events")
    execution_id = _validate_optional_str(args, "execution_id")

    OctopusReflexRunner, summarize_organ_ledger = _load_reflex_deps()

    try:
        runner = OctopusReflexRunner(root, ledger_path=resolved_ledger)
        res = runner.run_failure_immune(
            failure_source=failure_source,
            command=command,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            changed_files=changed_files,
            trace_events=trace_events,
            replay_out_dir=resolved_replay_out_dir,
            execution_id=execution_id,
        )
    except ValueError as exc:
        raise MCPToolError(str(exc)) from exc

    payload = dict(res.to_dict())
    payload["ledger_path"] = str(runner.ledger_path)
    payload["ledger_summary"] = summarize_organ_ledger(runner.ledger_path)
    return _finalize_json_result(payload)


_OCTOPUS_QUALITY_REFLEX_SPEC = MCPToolSpec(
    name="octopus_quality_reflex",
    description=(
        "Run Fractalpus octopus quality reflexes (mode='fast', 'proof', or 'full') "
        "with honest capability-ledger receipts."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "mode": {
                "type": "string",
                "enum": list(OCTOPUS_QUALITY_REFLEX_MODES),
                "default": "fast",
                "description": "Reflex execution mode: 'fast', 'proof', or 'full'.",
            },
            "changed_files": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional list of changed file paths.",
            },
            "diff_text": {
                "type": "string",
                "description": "Optional unified diff text.",
            },
            "file_contents": {
                "type": "object",
                "additionalProperties": {"type": "string"},
                "description": "Optional mapping of relative file paths to contents.",
            },
            "scores": {
                "type": "array",
                "items": {"type": "number"},
                "description": "Optional calibration/nonconformity scores for conformal gating.",
            },
            "holdout_samples": {
                "type": "array",
                "items": {"type": "object"},
                "description": "Optional holdout sample dicts for contamination checks.",
            },
            "claims": {
                "type": "array",
                "items": {"type": "object"},
                "description": "Optional verification claims for proof_verifier.",
            },
            "evidence_artifacts": {
                "type": "object",
                "description": (
                    'Evidence by key. Strings are inline text. Use {"path":"logs/test.txt"} '
                    'for repository files.'
                ),
            },
            "capsule_out_dir": {
                "type": "string",
                "description": "Optional repo-relative directory for minted proof capsules.",
            },
            "failure_source": {
                "type": "string",
                "description": "Optional failure source label (used in mode='full').",
            },
            "failure_command": {
                "type": "string",
                "description": "Optional failing command string (used in mode='full').",
            },
            "failure_exit_code": {
                "type": "integer",
                "default": 1,
                "description": "Optional failing exit code (used in mode='full').",
            },
            "failure_stdout": {
                "type": "string",
                "description": "Optional failing command stdout (used in mode='full').",
            },
            "failure_stderr": {
                "type": "string",
                "description": "Optional failing command stderr (used in mode='full').",
            },
            "trace_events": {
                "type": "array",
                "items": {"type": "object"},
                "description": "Optional structured execution trace events.",
            },
            "replay_out_dir": {
                "type": "string",
                "description": "Optional repo-relative directory for causal replay bundles.",
            },
            "ledger_path": {
                "type": "string",
                "description": "Optional repo-relative capability ledger JSONL path.",
            },
            "execution_id": {
                "type": "string",
                "description": "Optional correlation execution ID.",
            },
        },
        "additionalProperties": False,
    },
    handler=_handle_octopus_quality_reflex,
    read_only=False,
    tags=("octopus", "quality", "reflex"),
)

_OCTOPUS_VERIFY_PROOF_CAPSULE_SPEC = MCPToolSpec(
    name="octopus_verify_proof_capsule",
    description=(
        "Verify a SHA-256 content-addressed proof capsule bundle from a repo-safe "
        "capsule_path or inline capsule_payload."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "capsule_path": {
                "type": "string",
                "description": "Repo-relative path to a proof capsule JSON file.",
            },
            "capsule_payload": {
                "type": "object",
                "description": "Inline proof capsule JSON payload object.",
            },
            "expected_file_sha256": {
                "type": "string",
                "description": "For capsule_path, pin the file to a trusted mint receipt's bundle_file_sha256.",
            },
            "ledger_path": {
                "type": "string",
                "description": "Optional repo-relative capability ledger JSONL path.",
            },
            "execution_id": {
                "type": "string",
                "description": "Optional correlation execution ID.",
            },
        },
        "additionalProperties": False,
    },
    handler=_handle_octopus_verify_proof_capsule,
    read_only=False,
    tags=("octopus", "proof", "capsule"),
)

_OCTOPUS_CAUSAL_REPLAY_SPEC = MCPToolSpec(
    name="octopus_causal_replay",
    description=(
        "Run the failure immune reflex and emit a sanitized deterministic causal "
        "replay bundle with ranked root-cause blame."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "failure_source": {
                "type": "string",
                "description": "Required identifier describing the source of the failure.",
            },
            "command": {
                "type": "string",
                "description": "Optional command string that failed.",
            },
            "exit_code": {
                "type": "integer",
                "default": 1,
                "description": "Exit code of the failing command (default 1).",
            },
            "stdout": {
                "type": "string",
                "default": "",
                "description": "Captured stdout from the failing command.",
            },
            "stderr": {
                "type": "string",
                "default": "",
                "description": "Captured stderr from the failing command.",
            },
            "changed_files": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional list of changed files related to the failure.",
            },
            "trace_events": {
                "type": "array",
                "items": {"type": "object"},
                "description": "Optional structured execution trace events.",
            },
            "replay_out_dir": {
                "type": "string",
                "description": "Optional repo-relative directory for causal replay bundles.",
            },
            "ledger_path": {
                "type": "string",
                "description": "Optional repo-relative capability ledger JSONL path.",
            },
            "execution_id": {
                "type": "string",
                "description": "Optional correlation execution ID.",
            },
        },
        "required": ["failure_source"],
        "additionalProperties": False,
    },
    handler=_handle_octopus_causal_replay,
    read_only=False,
    tags=("octopus", "immune", "causal_replay"),
)

OCTOPUS_QUALITY_TOOL_SPECS: tuple[MCPToolSpec, ...] = (
    _OCTOPUS_QUALITY_REFLEX_SPEC,
    _OCTOPUS_VERIFY_PROOF_CAPSULE_SPEC,
    _OCTOPUS_CAUSAL_REPLAY_SPEC,
)

_OCTOPUS_QUALITY_TOOL_MAP: dict[str, MCPToolSpec] = {
    spec.name: spec for spec in OCTOPUS_QUALITY_TOOL_SPECS
}


def list_octopus_quality_tools() -> list[dict[str, Any]]:
    """Return all octopus quality MCP tool definitions sorted deterministically by name."""
    return [
        spec.to_mcp_dict()
        for spec in sorted(OCTOPUS_QUALITY_TOOL_SPECS, key=lambda s: s.name)
    ]


def get_octopus_quality_tool(name: str) -> MCPToolSpec | None:
    """Return an octopus quality MCP tool spec by name, or ``None``."""
    return _OCTOPUS_QUALITY_TOOL_MAP.get(name)


def register_octopus_quality_tools() -> list[str]:
    """Explicit idempotent opt-in helper registering all octopus quality tools."""
    for spec in OCTOPUS_QUALITY_TOOL_SPECS:
        _TOOL_REGISTRY[spec.name] = spec
    return sorted(spec.name for spec in OCTOPUS_QUALITY_TOOL_SPECS)


def unregister_octopus_quality_tools() -> list[str]:
    """Remove all octopus quality tools from ``_TOOL_REGISTRY`` and return removed names."""
    removed: list[str] = []
    for spec in OCTOPUS_QUALITY_TOOL_SPECS:
        if _TOOL_REGISTRY.pop(spec.name, None) is not None:
            removed.append(spec.name)
    return sorted(removed)


def call_octopus_quality_tool(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Invoke an octopus quality MCP tool by name with fail-closed validation."""
    spec = _OCTOPUS_QUALITY_TOOL_MAP.get(name)
    if spec is None:
        raise MCPToolError(f"Unknown octopus quality MCP tool: '{name}'.")

    if arguments is not None and not isinstance(arguments, dict):
        raise MCPToolError("Tool arguments must be a JSON object.")

    args: dict[str, Any] = dict(arguments or {})
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()

    for key in _PATH_ARGUMENT_KEYS:
        if key in args and args[key] is not None:
            validate_safe_repo_path(args[key], root, allow_none=False)

    result = spec.handler(args, root)
    return _finalize_json_result(result)
