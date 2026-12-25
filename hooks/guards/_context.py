"""Core payload extraction and lazy module loading helpers for `hooks/guards`."""

from __future__ import annotations

import importlib
import importlib.util
import ntpath
import posixpath
import re
import sys
from pathlib import Path
from typing import Any, Callable, TypeVar


_HOOKS_DIR = Path(__file__).resolve().parent.parent


_SCRIPTS_DIR = _HOOKS_DIR.parent / "scripts"


def _load_hook_helper(name: str) -> Any:
    """Load a sibling helper module from `hooks/` without requiring PYTHONPATH."""
    if __package__:
        hooks_pkg = __package__.rsplit(".", 1)[0] if __package__.endswith(".guards") else __package__
        return importlib.import_module(f"{hooks_pkg}.{name}")
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    path = _HOOKS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load hook helper {name!r} from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


def _load_script_module(name: str) -> Any:
    """Load a sibling script module without mutating sys.path."""
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    path = _SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load script module {name!r} from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


_hook_envelope = _load_hook_helper("_hook_envelope")


_shell_split = _load_hook_helper("_shell_split")


def _get_config_loader() -> Any:
    """Lazily load and cache `scripts/config_loader.py` (honoring monkeypatches)."""
    existing = globals().get("config_loader")
    if existing is not None:
        return existing
    mod = _load_script_module("config_loader")
    globals()["config_loader"] = mod
    return mod


def _get_pcp_engine() -> Any:
    """Lazily load and cache `scripts/pcp_engine.py` (honoring monkeypatches)."""
    existing = globals().get("pcp_engine")
    if existing is not None:
        return existing
    mod = _load_script_module("pcp_engine")
    globals()["pcp_engine"] = mod
    return mod


_ID_KEYS: tuple[str, ...] = ("conversationId", "conversation_id", "session_id", "sessionId", "cid")


_COMMAND_TOOLS: frozenset[str] = frozenset({
    "run_command",
    "bash",
    "shell",
    "exec_command",
    "terminal",
    "powershell",
    "cmd",
})


_COMMAND_ARG_KEYS: tuple[str, ...] = ("CommandLine", "command", "cmd", "command_line", "script")


_SUBAGENT_TYPE_KEYS_LOWER: frozenset[str] = frozenset({
    "typename",
    "type_name",
    "subagent_type",
})


_ALLOWED_COORDINATOR_SUBAGENT_TYPES: frozenset[str] = frozenset({
    "research",
    "browser",
    "image-generator",
})


_T = TypeVar("_T")


_SAFE_CID_RE = re.compile(r"[^A-Za-z0-9_.-]+")


_DIRECT_EDIT_TOOLS = {
    "edit_file",
    "write_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_to_file",
    "Edit",
    "Write",
    "MultiEdit",
    "NotebookEdit",
    "apply_patch",
}


_DIRECT_EDIT_TOOLS_LOWER: frozenset[str] = frozenset(t.lower() for t in _DIRECT_EDIT_TOOLS)


_PATH_ARG_KEYS = (
    "Path",
    "path",
    "TargetFile",
    "file_path",
    "target_file",
    "filePath",
    "notebook_path",
)


_PATCH_ARG_KEYS: tuple[str, ...] = ("patch", "input", "content", "text")


_PATCH_FILE_RE = re.compile(
    r"^\*\*\*\s+(?:Update|Add|Delete)\s+File:\s*(.+?)\s*$",
    re.MULTILINE | re.IGNORECASE,
)


_PATCH_MOVE_RE = re.compile(
    r"^\*\*\*\s+Move\s+to:\s*(.+?)\s*$",
    re.MULTILINE | re.IGNORECASE,
)


_PATCH_UNIFIED_HEADER_RE = re.compile(
    r"^(?:---|\+\+\+)[ \t]+(.+?)\s*$",
    re.MULTILINE,
)


_PATCH_DIFF_GIT_RE = re.compile(
    r'^diff\s+--git\s+("(?:\\.|[^"])+"|\S+)\s+("(?:\\.|[^"])+"|\S+)\s*$',
    re.MULTILINE | re.IGNORECASE,
)


_PATCH_HUNK_RE = re.compile(r"^@@(?:\s|$)")


def _extract_caller_id(payload: dict[str, Any], event: Any = None) -> str:
    """Extract canonical caller conversation/session ID consistently across harnesses."""
    if event is not None:
        conv_id = str(getattr(event, "conversation_id", "") or "").strip()
        if conv_id:
            return conv_id
    for key in ("conversationId", "conversation_id"):
        val = payload.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    if event is not None:
        sess_id = str(getattr(event, "session_id", "") or "").strip()
        if sess_id:
            return sess_id
    for key in ("session_id", "sessionId", "cid"):
        val = payload.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return ""


def _extract_tool_info(payload: dict[str, Any]) -> tuple[str | None, dict[str, Any], str]:
    """Return `(tool_name, tool_args, harness)` or `(None, {}, harness)` if PreInvocation."""
    event = _hook_envelope.parse_hook_event(payload)
    has_explicit_tool = (
        isinstance(payload.get("toolCall"), dict)
        or "tool_name" in payload
        or "tool" in payload
    )
    if isinstance(payload.get("toolCall"), dict):
        harness_tag = "antigravity"
    elif event.harness in (_hook_envelope.Harness.CODEX, _hook_envelope.Harness.CLAUDE_CODE):
        harness_tag = event.harness.value
    elif has_explicit_tool:
        harness_tag = "codex_or_generic"
    else:
        harness_tag = "antigravity"

    if has_explicit_tool:
        name = event.tool_name
        args = event.tool_input if isinstance(event.tool_input, dict) else {}
        if not args and isinstance(payload.get("input"), dict) and payload["input"]:
            args = payload["input"]
        return (name, args, harness_tag)

    # Respect explicit PreToolUse event even when tool field is absent (do not route to PreInvocation).
    if event.event_type == _hook_envelope.EventType.PRE_TOOL_USE:
        return ("", {}, harness_tag)

    return (None, {}, harness_tag)


def _extract_patch_texts(args: dict[str, Any], _depth: int = 0) -> list[str]:
    """Collect patch text strings across patch/input/content/text keys (incl. nested dicts)."""
    texts: list[str] = []
    if not isinstance(args, dict):
        return texts
    for key, val in args.items():
        if not isinstance(key, str) or key.lower() not in _PATCH_ARG_KEYS:
            continue
        if isinstance(val, str) and val:
            if val not in texts:
                texts.append(val)
        elif isinstance(val, dict) and _depth < 2:
            for nested in _extract_patch_texts(val, _depth + 1):
                if nested not in texts:
                    texts.append(nested)
    return texts


def _normalize_unified_diff_path(raw: str) -> str:
    """Normalize unified diff header paths (strips timestamps, quotes, and `a/`/`b/` prefixes)."""
    path = raw.split("\t", 1)[0].strip()
    if len(path) >= 2 and path[0] == path[-1] and path[0] in ('"', "'"):
        path = path[1:-1].strip()
    if not path or path.lower() == "/dev/null":
        return ""
    if (path.startswith("a/") or path.startswith("b/")) and len(path) > 2:
        path = path[2:].strip()
    if not path or path.lower() == "/dev/null":
        return ""
    return path


def _extract_target_paths(tool_name: str, args: dict[str, Any]) -> list[str]:
    """Extract target file path(s) from a direct edit tool call."""
    if tool_name.strip().lower() == "apply_patch":
        patch_texts = _extract_patch_texts(args)
        if not patch_texts:
            return []
        paths: list[str] = []

        def _add_path(raw: str) -> None:
            cleaned = raw.strip()
            if cleaned and cleaned.lower() != "/dev/null" and cleaned not in paths:
                paths.append(cleaned)

        for patch_text in patch_texts:
            in_hunk = False
            for line in patch_text.splitlines():
                m_file = _PATCH_FILE_RE.match(line)
                if m_file:
                    in_hunk = False
                    _add_path(_normalize_unified_diff_path(m_file.group(1)))
                    continue
                m_move = _PATCH_MOVE_RE.match(line)
                if m_move:
                    in_hunk = False
                    _add_path(_normalize_unified_diff_path(m_move.group(1)))
                    continue
                if line.lstrip().startswith("***"):
                    in_hunk = False
                    continue
                m_git = _PATCH_DIFF_GIT_RE.match(line)
                if m_git:
                    in_hunk = False
                    _add_path(_normalize_unified_diff_path(m_git.group(1)))
                    _add_path(_normalize_unified_diff_path(m_git.group(2)))
                    continue
                if _PATCH_HUNK_RE.match(line):
                    in_hunk = True
                    continue
                if not in_hunk:
                    m_uni = _PATCH_UNIFIED_HEADER_RE.match(line)
                    if m_uni:
                        _add_path(_normalize_unified_diff_path(m_uni.group(1)))
        return paths

    for key in _PATH_ARG_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return [val.strip()]
    return []


def _is_swarm_add(tool_name: str, args: dict[str, Any]) -> bool:
    norm = tool_name.strip().lower()
    if norm == "swarm" or norm.endswith("_swarm") or norm.endswith(":swarm") or norm.endswith("/swarm"):
        return str(args.get("action") or "").strip().lower() == "add"
    return False


def _is_invoke_subagent(tool_name: str) -> bool:
    norm = str(tool_name or "").strip().lower()
    base = norm.rsplit(":", 1)[-1].rsplit("/", 1)[-1]
    return base == "invoke_subagent"


def _is_command_tool(tool_name: str) -> bool:
    norm = str(tool_name or "").strip().lower()
    base = norm.rsplit(":", 1)[-1].rsplit("/", 1)[-1]
    return base in _COMMAND_TOOLS


def _extract_command_text(args: dict[str, Any]) -> str:
    if not isinstance(args, dict):
        return ""
    for key in _COMMAND_ARG_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val
        if isinstance(val, list) and val:
            return " ".join(str(x) for x in val if isinstance(x, (str, int, float)))
    return ""


def _extract_subagent_type(args: dict[str, Any]) -> str:
    """Extract normalized lowercase subagent TypeName/subagent_type from args, or empty string."""
    if not isinstance(args, dict):
        return ""
    for key, val in args.items():
        if isinstance(key, str) and key.lower() in _SUBAGENT_TYPE_KEYS_LOWER:
            if isinstance(val, str) and val.strip():
                return val.strip().lower()
    return ""


def _extract_written_text(tool_name: str, tool_input: dict[str, Any]) -> str:
    """Extract only newly written/replacement content from an edit tool call."""
    parts: list[str] = []
    if tool_name == "edit_file":
        rep = tool_input.get("Replacement")
        if isinstance(rep, str) and rep:
            parts.append(rep)
        edits = tool_input.get("Edits")
        if isinstance(edits, list):
            for item in edits:
                if isinstance(item, dict):
                    item_rep = item.get("Replacement")
                    if isinstance(item_rep, str) and item_rep:
                        parts.append(item_rep)
    elif tool_name == "write_file":
        val = tool_input.get("Content")
        if isinstance(val, str) and val:
            parts.append(val)
    elif tool_name == "write_to_file":
        for key in ("CodeContent", "Content"):
            val = tool_input.get(key)
            if isinstance(val, str) and val:
                parts.append(val)
    elif tool_name == "replace_file_content":
        val = tool_input.get("ReplacementContent")
        if isinstance(val, str) and val:
            parts.append(val)
    elif tool_name == "multi_replace_file_content":
        chunks = tool_input.get("ReplacementChunks")
        if isinstance(chunks, list):
            for item in chunks:
                if isinstance(item, dict):
                    chunk_rep = item.get("ReplacementContent")
                    if isinstance(chunk_rep, str) and chunk_rep:
                        parts.append(chunk_rep)
    elif tool_name == "Edit":
        val = tool_input.get("new_string")
        if isinstance(val, str) and val:
            parts.append(val)
    elif tool_name == "Write":
        val = tool_input.get("content")
        if isinstance(val, str) and val:
            parts.append(val)
    elif tool_name == "MultiEdit":
        edits = tool_input.get("edits")
        if isinstance(edits, list):
            for item in edits:
                if isinstance(item, dict):
                    item_rep = item.get("new_string")
                    if isinstance(item_rep, str) and item_rep:
                        parts.append(item_rep)
    elif tool_name == "NotebookEdit":
        val = tool_input.get("new_source")
        if isinstance(val, str) and val:
            parts.append(val)
    elif tool_name == "apply_patch":
        for patch_text in _extract_patch_texts(tool_input):
            added = [
                line[1:]
                for line in patch_text.splitlines()
                if line.startswith("+") and not line.startswith("+++")
            ]
            parts.append("\n".join(added) if added else patch_text)
    return "\n".join(parts)
