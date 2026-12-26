"""Fast PreToolUse quality reflex guard for Octopus Harness edits.

Pure-stdlib, zero-side-effect-on-import guard cell that:
1. Extracts target file paths, edited content, and shell commands from
   PreToolUse hook payloads (supporting both camelCase and snake_case keys).
2. Delegates lazily to `fractalpus.octopus_reflexes.fast_reflex.run_fast_edit_reflex(...)`.
3. Fails closed (`decision="block"`) on Bucket-A `oss_shield` violations.
4. Emits crisp non-blocking advisories (`decision="allow"`) on
   `elegance_gate`, `anti_sandbag_auditor`, and `eval_firewall` contamination
   indicators.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any

from . import GuardContext, register_guard
from ._responses import _deny_response

# Pre-compiled pure-stdlib eval firewall contamination patterns (<1ms scan).
_EVAL_PATH_SEGMENT_RE = re.compile(
    r"(?:^|[\\/])(?:evals|holdout|holdouts|benchmark_fixtures|eval_fixtures)(?:[\\/]|$)",
    re.IGNORECASE,
)

_EVAL_CONTAMINATION_MARKER_RE = re.compile(
    r"\b(?:EVAL_BYPASS|HOLDOUT_LEAK|BENCHMARK_LEAK|EVAL_FIREWALL_OFF|disable_eval_firewall|skip_eval_firewall|bypass_eval_firewall)\b",
    re.IGNORECASE,
)

_EDIT_TOOL_NAMES: frozenset[str] = frozenset({
    "write",
    "edit",
    "write_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
    "multiedit",
    "notebookedit",
})

_PATH_KEYS: tuple[str, ...] = (
    "file_path",
    "filePath",
    "Path",
    "path",
    "TargetFile",
    "target_file",
    "targetFile",
    "notebook_path",
    "notebookPath",
)

_CONTENT_KEYS: tuple[str, ...] = (
    "content",
    "Content",
    "Replacement",
    "replacement",
    "ReplacementContent",
    "replacement_content",
    "CodeContent",
    "code_content",
    "new_string",
    "newString",
    "NewString",
    "new_source",
    "newSource",
    "text",
)

_COMMAND_KEYS: tuple[str, ...] = (
    "command",
    "CommandLine",
    "command_line",
    "commandLine",
    "cmd",
)


def _get_first_str(mapping: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, str) and val:
            return val
    return ""


def _extract_tool_args(payload: dict[str, Any]) -> dict[str, Any]:
    for key in ("tool_input", "toolInput", "args", "arguments", "input"):
        candidate = payload.get(key)
        if isinstance(candidate, dict):
            return candidate
    return {}


def _extract_tool_name(payload: dict[str, Any]) -> str:
    raw = payload.get("tool_name")
    if not isinstance(raw, str) or not raw:
        raw = payload.get("toolName")
    return raw.strip() if isinstance(raw, str) else ""


def _extract_repo_root(payload: dict[str, Any], tool_args: dict[str, Any]) -> Path:
    for mapping in (payload, tool_args):
        raw = _get_first_str(
            mapping,
            ("repo_root", "repoRoot", "cwd", "Cwd", "workspace_root", "workspaceRoot"),
        )
        if raw:
            return Path(raw)
    return Path(os.getcwd())


def _extract_ledger_path(payload: dict[str, Any], tool_args: dict[str, Any]) -> str | None:
    for mapping in (payload, tool_args):
        raw = _get_first_str(mapping, ("ledger_path", "ledgerPath"))
        if raw:
            return raw
    return None


def _extract_execution_id(payload: dict[str, Any], tool_args: dict[str, Any]) -> str | None:
    for mapping in (payload, tool_args):
        raw = _get_first_str(mapping, ("execution_id", "executionId"))
        if raw:
            return raw
    return None


def _collect_text_snippets(tool_args: dict[str, Any]) -> list[str]:
    snippets: list[str] = []
    for key in _CONTENT_KEYS:
        val = tool_args.get(key)
        if isinstance(val, str) and val:
            snippets.append(val)

    # Support multi_replace_file_content / MultiEdit chunk lists.
    for list_key in ("ReplacementChunks", "replacement_chunks", "edits"):
        chunks = tool_args.get(list_key)
        if isinstance(chunks, list):
            for chunk in chunks:
                if not isinstance(chunk, dict):
                    continue
                for key in _CONTENT_KEYS:
                    val = chunk.get(key)
                    if isinstance(val, str) and val:
                        snippets.append(val)

    cmd = _get_first_str(tool_args, _COMMAND_KEYS)
    if cmd:
        snippets.append(cmd)
    return snippets


def _extract_targets_and_contents(
    payload: dict[str, Any],
    tool_args: dict[str, Any],
) -> tuple[list[str], dict[str, str], str]:
    """Extract `(changed_files, file_contents, diff_text)` from a hook payload."""
    changed_files: list[str] = []
    file_contents: dict[str, str] = {}

    target_path = _get_first_str(tool_args, _PATH_KEYS)
    if not target_path:
        target_path = _get_first_str(payload, _PATH_KEYS)
    if target_path:
        changed_files.append(target_path)

    # Optional explicit changed_files list in payload/args.
    for mapping in (tool_args, payload):
        raw_files = mapping.get("changed_files") or mapping.get("changedFiles")
        if isinstance(raw_files, list):
            for item in raw_files:
                if isinstance(item, str) and item and item not in changed_files:
                    changed_files.append(item)

    snippets = _collect_text_snippets(tool_args)
    if not snippets:
        for key in _CONTENT_KEYS:
            val = payload.get(key)
            if isinstance(val, str) and val:
                snippets.append(val)
        cmd = _get_first_str(payload, _COMMAND_KEYS)
        if cmd:
            snippets.append(cmd)

    joined_content = "\n".join(snippets)
    if target_path and joined_content:
        file_contents[target_path] = joined_content

    raw_diff = _get_first_str(tool_args, ("diff_text", "diffText")) or _get_first_str(
        payload, ("diff_text", "diffText")
    )
    diff_text = raw_diff or joined_content
    return changed_files, file_contents, diff_text


def _check_eval_firewall(
    changed_files: list[str],
    diff_text: str,
) -> list[str]:
    """Return crisp eval-firewall contamination advisories (non-blocking)."""
    advisories: list[str] = []
    for path in changed_files:
        norm = path.replace("\\", "/")
        if _EVAL_PATH_SEGMENT_RE.search(norm):
            advisories.append(
                f"eval_firewall: target path `{path}` touches eval/holdout/benchmark fixture directory"
            )
    if diff_text:
        matched_markers: list[str] = []
        for match in _EVAL_CONTAMINATION_MARKER_RE.finditer(diff_text):
            token = match.group(0)
            if token not in matched_markers:
                matched_markers.append(token)
        if matched_markers:
            advisories.append(
                f"eval_firewall: contamination marker(s) detected: {', '.join(matched_markers)}"
            )
    return advisories


def _normalize_str_list(raw: Any) -> list[str]:
    if isinstance(raw, (list, tuple)):
        return [str(item).strip() for item in raw if str(item).strip()]
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    return []


def _extract_gate_advisories(reflex_obj: Any, reflex_dict: dict[str, Any]) -> list[str]:
    """Collect deduplicated advisories from FastReflexResult and its gate dicts."""
    collected: list[str] = []

    def _add(msg: str) -> None:
        cleaned = msg.strip()
        if cleaned and cleaned not in collected:
            collected.append(cleaned)

    for item in _normalize_str_list(getattr(reflex_obj, "advisories", None)):
        _add(item)
    for item in _normalize_str_list(reflex_dict.get("advisories")):
        _add(item)

    for gate_key in ("elegance_gate", "anti_sandbag"):
        gate_val = getattr(reflex_obj, gate_key, None)
        if gate_val is None:
            gate_val = reflex_dict.get(gate_key)
        if isinstance(gate_val, dict):
            for adv_key in ("advisories", "warnings", "findings", "reasons"):
                for item in _normalize_str_list(gate_val.get(adv_key)):
                    _add(f"{gate_key}: {item}")
        elif gate_val is not None:
            for adv_key in ("advisories", "warnings", "findings", "reasons"):
                for item in _normalize_str_list(getattr(gate_val, adv_key, None)):
                    _add(f"{gate_key}: {item}")
    return collected


def _extract_block_reasons(reflex_obj: Any, reflex_dict: dict[str, Any]) -> tuple[bool, list[str]]:
    """Return `(is_blocked, block_reasons)` from a FastReflexResult."""
    blocked = bool(getattr(reflex_obj, "blocked", reflex_dict.get("blocked", False)))
    reasons: list[str] = []

    for item in _normalize_str_list(getattr(reflex_obj, "block_reasons", None)):
        if item not in reasons:
            reasons.append(item)
    for item in _normalize_str_list(reflex_dict.get("block_reasons")):
        if item not in reasons:
            reasons.append(item)

    oss_val = getattr(reflex_obj, "oss_shield", None)
    if oss_val is None:
        oss_val = reflex_dict.get("oss_shield")
    if isinstance(oss_val, dict):
        if oss_val.get("blocked"):
            blocked = True
        for key in ("block_reasons", "reasons", "violations"):
            for item in _normalize_str_list(oss_val.get(key)):
                if item not in reasons:
                    reasons.append(item)
    elif oss_val is not None and getattr(oss_val, "blocked", False):
        blocked = True
        for key in ("block_reasons", "reasons", "violations"):
            for item in _normalize_str_list(getattr(oss_val, key, None)):
                if item not in reasons:
                    reasons.append(item)

    if reasons:
        blocked = True
    return blocked, reasons


def _invoke_fast_edit_reflex(
    *,
    repo_root: Path,
    changed_files: list[str],
    diff_text: str,
    file_contents: dict[str, str],
    ledger_path: str | None,
    execution_id: str | None,
) -> tuple[Any | None, dict[str, Any]]:
    """Lazily import and call `run_fast_edit_reflex`, keeping module import side-effect free."""
    try:
        from fractalpus.octopus_reflexes.fast_reflex import run_fast_edit_reflex
    except ImportError as exc:
        return None, {"available": False, "error": f"ImportError: {exc}"}

    kwargs: dict[str, Any] = {
        "repo_root": repo_root,
        "changed_files": changed_files or None,
        "diff_text": diff_text or None,
        "file_contents": file_contents or None,
        "ledger_path": ledger_path,
        "execution_id": execution_id,
    }
    result = run_fast_edit_reflex(**kwargs)
    to_dict = getattr(result, "to_dict", None)
    if callable(to_dict):
        reflex_dict = to_dict()
        if not isinstance(reflex_dict, dict):
            reflex_dict = {"raw": reflex_dict}
    elif isinstance(result, dict):
        reflex_dict = dict(result)
    else:
        reflex_dict = {
            "passed": bool(getattr(result, "passed", True)),
            "blocked": bool(getattr(result, "blocked", False)),
            "elapsed_ms": float(getattr(result, "elapsed_ms", 0.0)),
            "block_reasons": _normalize_str_list(getattr(result, "block_reasons", None)),
            "advisories": _normalize_str_list(getattr(result, "advisories", None)),
        }
    return result, reflex_dict


def evaluate_pre_tool_use(payload: dict[str, Any]) -> dict[str, Any]:
    """Evaluate a PreToolUse hook payload against Octopus fast quality reflexes.

    Returns:
        {
            "decision": "block" | "allow",
            "reason": str,
            "advisory": str,
            "reflex": dict[str, Any],
            "elapsed_ms": float,
        }
    """
    t0 = time.perf_counter()
    if not isinstance(payload, dict):
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return {
            "decision": "allow",
            "reason": "",
            "advisory": "",
            "reflex": {},
            "elapsed_ms": elapsed_ms,
        }

    tool_args = _extract_tool_args(payload)
    repo_root = _extract_repo_root(payload, tool_args)
    ledger_path = _extract_ledger_path(payload, tool_args)
    execution_id = _extract_execution_id(payload, tool_args)
    changed_files, file_contents, diff_text = _extract_targets_and_contents(payload, tool_args)

    eval_advisories = _check_eval_firewall(changed_files, diff_text)

    if not changed_files and not file_contents and not diff_text:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return {
            "decision": "allow",
            "reason": "",
            "advisory": "; ".join(eval_advisories),
            "reflex": {"skipped": True, "reason": "no_tool_content"},
            "elapsed_ms": elapsed_ms,
        }

    reflex_obj, reflex_dict = _invoke_fast_edit_reflex(
        repo_root=repo_root,
        changed_files=changed_files,
        diff_text=diff_text,
        file_contents=file_contents,
        ledger_path=ledger_path,
        execution_id=execution_id,
    )

    blocked = False
    block_reasons: list[str] = []
    advisories: list[str] = list(eval_advisories)

    if reflex_obj is not None:
        blocked, block_reasons = _extract_block_reasons(reflex_obj, reflex_dict)
        for item in _extract_gate_advisories(reflex_obj, reflex_dict):
            if item not in advisories:
                advisories.append(item)

    if eval_advisories:
        reflex_dict = dict(reflex_dict)
        reflex_dict["eval_firewall"] = {"advisories": list(eval_advisories)}

    decision = "block" if blocked else "allow"
    reason = "; ".join(block_reasons) if blocked else ""
    advisory = "; ".join(advisories)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    return {
        "decision": decision,
        "reason": reason,
        "advisory": advisory,
        "reflex": reflex_dict,
        "elapsed_ms": elapsed_ms,
    }


@register_guard(priority=90, phases=("PreToolUse",))
def check_octopus_quality_reflex(ctx: GuardContext) -> dict[str, Any] | None:
    """Registered PreToolUse guard cell.

    Blocks ONLY on genuine Bucket-A `oss_shield` violations returned by
    `evaluate_pre_tool_use`. Returns `None` on allow/advisory so existing
    topology guard self-tests and non-blocking flows are undisturbed.
    """
    if not ctx.is_direct_edit and not ctx.is_cmd:
        tool_name = (ctx.tool_name or "").strip().lower()
        if tool_name not in _EDIT_TOOL_NAMES:
            return None
    result = evaluate_pre_tool_use(ctx.payload)
    if result.get("decision") == "block":
        reason = result.get("reason") or "Octopus quality reflex blocked this tool call."
        return _deny_response(
            f"[OCTOPUS QUALITY REFLEX BLOCK] {reason}",
            ctx.harness,
        )
    return None


__all__ = [
    "check_octopus_quality_reflex",
    "evaluate_pre_tool_use",
]
