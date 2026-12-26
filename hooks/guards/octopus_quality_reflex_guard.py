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
import sys
import time
from pathlib import Path
from typing import Any

from . import GuardContext, register_guard
from ._context import _extract_command_text, _extract_target_paths, _extract_written_text, _is_command_tool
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

def _get_first_str(mapping: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, str) and val:
            return val
    return ""


def _extract_tool_args(payload: dict[str, Any]) -> dict[str, Any]:
    tool_call = payload.get("toolCall")
    if isinstance(tool_call, dict) and isinstance(tool_call.get("args"), dict):
        return tool_call["args"]
    for key in ("tool_input", "toolInput", "args", "arguments", "input"):
        candidate = payload.get(key)
        if isinstance(candidate, dict):
            return candidate
    return {}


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
    for list_key in ("ReplacementChunks", "replacement_chunks", "edits", "Edits"):
        chunks = tool_args.get(list_key)
        if isinstance(chunks, list):
            for chunk in chunks:
                if not isinstance(chunk, dict):
                    continue
                for key in _CONTENT_KEYS:
                    val = chunk.get(key)
                    if isinstance(val, str) and val:
                        snippets.append(val)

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

    snippets = _collect_text_snippets(tool_args) or _collect_text_snippets(payload)
    joined_content = "\n".join(snippets)
    if joined_content:
        file_contents[target_path or "inline"] = joined_content

    raw_diff = _get_first_str(tool_args, ("diff_text", "diffText")) or _get_first_str(
        payload, ("diff_text", "diffText")
    )
    return changed_files, file_contents, raw_diff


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

    command = (
        _extract_command_text(tool_args) or _get_first_str(tool_args, ("commandLine",))
        or _extract_command_text(payload) or _get_first_str(payload, ("commandLine",))
    )
    tool_call = payload.get("toolCall")
    name = _get_first_str(payload, ("tool_name", "toolName", "tool"))
    if isinstance(tool_call, dict):
        name = _get_first_str(tool_call, ("name",)) or name
    if not command and (_is_command_tool(name) or name.lower() == "execute_command"):
        command = _get_first_str(payload, ("tool_input", "toolInput", "input", "args"))
    if name.lower() == "apply_patch":
        changed_files.extend(_extract_target_paths("apply_patch", tool_args))
        file_contents = {"inline": _extract_written_text("apply_patch", tool_args)}

    if not (changed_files or file_contents or diff_text or command):
        return {
            "decision": "allow",
            "reason": "",
            "advisory": "",
            "reflex": {"skipped": True, "reason": "no_tool_content"},
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    try:
        from fractalpus.octopus_reflexes.fast_reflex import run_fast_edit_reflex

        result = run_fast_edit_reflex(
            repo_root=repo_root,
            changed_files=changed_files,
            diff_text=diff_text or None,
            file_contents=file_contents,
            command=command or None,
            ledger_path=ledger_path,
            execution_id=execution_id,
            pre_tool_use=True,
        )
        reflex_dict = result.to_dict()
        blocked = result.blocked or not result.passed or result.oss_shield["blocked"]
        block_reasons = result.block_reasons
        advisories = [*result.advisories, *result.ledger_warnings]
    except Exception as exc:
        # The scanner may have failed on secret input. Never echo the exception text.
        return {
            "decision": "block",
            "reason": f"Mandatory Bucket-A scan failed ({type(exc).__name__}).",
            "advisory": "",
            "reflex": {"blocked": True, "error": type(exc).__name__},
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    eval_advisories = _check_eval_firewall(
        changed_files, "\n".join(filter(None, (diff_text, command, *file_contents.values())))
    )
    advisories.extend(eval_advisories)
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

    Blocks on Bucket-A violations or failure of the mandatory scanner in
    `evaluate_pre_tool_use`. Returns `None` on allow/advisory so existing
    topology guard self-tests and non-blocking flows are undisturbed.
    """
    if not ctx.is_direct_edit and not ctx.is_cmd:
        tool_name = (ctx.tool_name or "").strip().lower()
        if tool_name not in _EDIT_TOOL_NAMES and tool_name != "execute_command":
            return None
    payload = {**ctx.payload, "tool_name": ctx.tool_name}
    if ctx.args:
        payload["tool_input"] = ctx.args
    result = evaluate_pre_tool_use(payload)
    for message in result["reflex"].get("ledger_warnings", ()):
        print(f"[octopus_quality_reflex] {message}", file=sys.stderr)
    if result.get("decision") == "block":
        reason = result.get("reason") or "Octopus quality reflex blocked this tool call."
        return _deny_response(
            f"[OCTOPUS QUALITY REFLEX BLOCK] {reason}",
            ctx.harness,
        )
    return None


def report_post_edit_advisories(
    payload: dict[str, Any], tool_name: str, tool_args: dict[str, Any]
) -> None:
    """Analyze the saved sources, never a partial replacement snippet."""
    targets = _extract_target_paths(tool_name, tool_args)
    if not targets:
        target = _get_first_str(tool_args, _PATH_KEYS)
        targets = [target] if target else []
    if not targets:
        return
    from fractalpus.octopus_reflexes.fast_reflex import run_fast_edit_reflex

    result = run_fast_edit_reflex(
        repo_root=_extract_repo_root(payload, tool_args),
        changed_files=targets,
        ledger_path=_extract_ledger_path(payload, tool_args),
        execution_id=_extract_execution_id(payload, tool_args),
        pre_tool_use=False,
    )
    for message in (*result.advisories, *result.ledger_warnings):
        print(f"[post_tool_use] {message}", file=sys.stderr)


__all__ = [
    "check_octopus_quality_reflex",
    "evaluate_pre_tool_use",
    "report_post_edit_advisories",
]
