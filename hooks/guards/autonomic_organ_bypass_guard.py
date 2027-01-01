"""Pure-stdlib PreToolUse guard cell for autonomic organ/portal/HTTP bypasses.

Dynamically discovers Fractalpus organs, CLI commands, cells, portals, and
SmartScripts directly from the filesystem with ZERO hardcoded organ names and
ZERO `fractalpus.*` imports (passes `python -I -S -B` isolation canary).

NOTE: Intentionally does NOT call `@register_guard`. It is invoked directly by
`hooks/pre_tool_use_dispatcher.py` on both the post-native and pure-Python
fallback paths to prevent double-invocation and preserve advisory allows.

Pure Python 3.10+ stdlib only. LF line endings. Fail-open on internal errors.
"""

from __future__ import annotations

import ast
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import threading
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_HOOKS_DIR = Path(__file__).resolve().parent.parent

_SCHEMA_VERSION = "1.0"
_ESCAPE_MARKER_TAG = "[AUTONOMIC-ORGAN-ESCAPE-LOGGED]"
_MIN_ESCAPE_REASON_LEN = 12
_MAX_SCRIPT_READ_BYTES = 512 * 1024  # 512 KB

_WRITE_TOOLS: frozenset[str] = frozenset({
    "write_file",
    "write_to_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
    "apply_patch",
    "write",
    "edit",
    "multiedit",
})

_COMMAND_TOOLS: frozenset[str] = frozenset({
    "run_command",
    "bash",
    "shell",
    "powershell",
    "pwsh",
    "cmd",
    "execute_command",
    "exec_command",
    "terminal",
})

_PATH_ARG_KEYS: tuple[str, ...] = (
    "file_path",
    "path",
    "TargetFile",
    "target_file",
    "filename",
    "file",
    "filepath",
    "destination",
    "AbsolutePath",
)
_PATH_ARG_KEYS_LOWER: frozenset[str] = frozenset(k.lower() for k in _PATH_ARG_KEYS)

_CONTENT_ARG_KEYS: tuple[str, ...] = (
    "content",
    "Content",
    "CodeContent",
    "new_string",
    "new_str",
    "Replacement",
    "ReplacementContent",
    "text",
    "body",
    "patch",
)
_CONTENT_ARG_KEYS_LOWER: frozenset[str] = frozenset(k.lower() for k in _CONTENT_ARG_KEYS)

_COMMAND_ARG_KEYS: tuple[str, ...] = (
    "CommandLine",
    "command",
    "cmd",
    "command_line",
    "script",
)

_WS_ROOT_KEYS: tuple[str, ...] = (
    "cwd",
    "workspace",
    "workspace_root",
    "workspaceRoot",
    "workingDirectory",
    "working_directory",
)

_TRACKED_PREFIXES: tuple[str, ...] = (
    "fractalpus/",
    "hooks/",
    "tests/",
    "benchmarks/",
    "scripts/",
    "apps/",
    "crates/",
    "docs/",
    "skills/",
    "pcp/",
)

_ADHOC_PREFIXES: tuple[str, ...] = (
    "scratch/",
    "tmp/",
    "temp/",
    ".ops/scratch/",
)

_ADHOC_SUBSTRINGS: tuple[str, ...] = (
    "/scratch/",
    "/tmp/",
    "/temp/",
    "appdata/local/temp/",
    "/.ops/scratch/",
)

_ADHOC_BRAIN_RE = re.compile(r"antigravity/brain/[^/]+/scratch/", re.IGNORECASE)

_PATCH_FILE_RE = re.compile(
    r"^\*\*\*\s+(?:Add|Update)\s+File:\s*(.+?)\s*$",
    re.IGNORECASE,
)
_PATCH_MOVE_RE = re.compile(
    r"^\*\*\*\s+Move\s+to:\s*(.+?)\s*$",
    re.IGNORECASE,
)
_PATCH_DIFF_GIT_RE = re.compile(
    r'^diff\s+--git\s+("(?:\\.|[^"])+"|\S+)\s+("(?:\\.|[^"])+"|\S+)\s*$',
    re.IGNORECASE,
)
_PATCH_PLUS_HEADER_RE = re.compile(r"^\+\+\+[ \t]+(.+?)\s*$")
_PATCH_HUNK_RE = re.compile(r"^@@(?:\s|$)")

_SHELL_HTTP_TOOLS: frozenset[str] = frozenset({
    "curl",
    "wget",
    "invoke-restmethod",
    "iwr",
    "invoke-webrequest",
    "irm",
})

_HTTP_ENDPOINT_PATTERNS: tuple[str, ...] = (
    "openrouter.ai/api/",
    "api.typesafe.ai",
)

_HTTP_CLIENT_MODULES: tuple[str, ...] = (
    "urllib.request",
    "requests",
    "httpx",
    "aiohttp",
    "http.client",
    "urllib3",
)

_HTTP_CLIENT_TOKENS_RE = re.compile(
    r"\b(?:urllib\.request|urlopen|requests|httpx|aiohttp|http\.client|urllib3)\b"
)

_PYTHON_EXE_RE = re.compile(r"^(?:python(?:3(?:\.\d+)?)?|py)(?:\.exe)?$", re.IGNORECASE)

_PYTHON_FLAGS_NO_ARG: frozenset[str] = frozenset({
    "-B", "-I", "-u", "-O", "-OO", "-s", "-S", "-E", "-q", "-v", "-b", "-d", "-x", "-h", "-V",
})
_PYTHON_FLAGS_WITH_ARG: frozenset[str] = frozenset({"-W", "-X"})

_FILE_ESCAPE_RE = re.compile(
    r"^\s*#\s*FRACTALPUS_RAW_ADHOC_REASON\s*:\s*(.*)$",
    re.IGNORECASE | re.MULTILINE,
)

_CLI_ESCAPE_EQ_RE = re.compile(
    r"""--raw-adhoc-reason=(?:"([^"]*)"|'([^']*)'|(\S+))""",
    re.IGNORECASE,
)
_CLI_ESCAPE_SP_RE = re.compile(
    r"""--raw-adhoc-reason\s+(?:"([^"]*)"|'([^']*)'|(\S+))""",
    re.IGNORECASE,
)

_REGEX_FROM_ORGAN_RE = re.compile(
    r"^\s*from\s+fractalpus\.([A-Za-z_][A-Za-z0-9_]*)(?:\.[A-Za-z0-9_.]+)?\s+import\b",
)
_REGEX_IMPORT_ORGAN_RE = re.compile(
    r"^\s*import\s+(.+)$",
)
_REGEX_FROM_ROOT_RE = re.compile(
    r"^\s*from\s+fractalpus\s+import\s+(.+)$",
)
_REGEX_IMPORT_ITEM_RE = re.compile(
    r"fractalpus\.([A-Za-z_][A-Za-z0-9_]*)\b",
)

_HOOK_ENVELOPE_MOD: Any = None
_GHOST_HANDS_BROWSER_GUARD_MOD: Any = None
_SUBAGENT_TOOLS: frozenset[str] = frozenset({
    "invoke_subagent",
    "agent",
    "task",
})
_CACHE_LOCK = threading.Lock()
_DISCOVERY_CACHE: dict[tuple[str, str], tuple[tuple[Any, ...], dict[str, Any]]] = {}


def _log_guard_exc(context: str, exc: BaseException) -> None:
    """Emit a structured diagnostic line to stderr without masking fatal exits."""
    sys.stderr.write(
        f"[autonomic_organ_bypass_guard] {context}: {type(exc).__name__}: {exc}\n"
    )


def _get_ghost_hands_browser_guard() -> Any:
    """Lazily load ``ghost_hands_browser_guard.py`` under package or standalone execution."""
    global _GHOST_HANDS_BROWSER_GUARD_MOD
    if _GHOST_HANDS_BROWSER_GUARD_MOD is not None:
        return _GHOST_HANDS_BROWSER_GUARD_MOD
    if __package__:
        try:
            from . import ghost_hands_browser_guard as gh_mod

            _GHOST_HANDS_BROWSER_GUARD_MOD = gh_mod
            return gh_mod
        except ImportError as exc:
            _log_guard_exc("relative_import_ghost_hands_browser_guard", exc)
    existing = sys.modules.get("ghost_hands_browser_guard")
    if existing is not None:
        _GHOST_HANDS_BROWSER_GUARD_MOD = existing
        return existing
    path = Path(__file__).resolve().parent / "ghost_hands_browser_guard.py"
    spec = importlib.util.spec_from_file_location("ghost_hands_browser_guard", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load ghost_hands_browser_guard from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ghost_hands_browser_guard"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop("ghost_hands_browser_guard", None)
        raise
    _GHOST_HANDS_BROWSER_GUARD_MOD = mod
    return mod


def _get_hook_envelope() -> Any:
    """Lazily load `hooks/_hook_envelope.py` under both package and standalone execution."""
    global _HOOK_ENVELOPE_MOD
    if _HOOK_ENVELOPE_MOD is not None:
        return _HOOK_ENVELOPE_MOD
    if __package__:
        try:
            from ._context import _hook_envelope as env_mod

            _HOOK_ENVELOPE_MOD = env_mod
            return env_mod
        except ImportError as exc:
            _log_guard_exc("relative_import_hook_envelope", exc)
    existing = sys.modules.get("_hook_envelope")
    if existing is not None:
        _HOOK_ENVELOPE_MOD = existing
        return existing
    path = _HOOKS_DIR / "_hook_envelope.py"
    spec = importlib.util.spec_from_file_location("_hook_envelope", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load _hook_envelope from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_hook_envelope"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop("_hook_envelope", None)
        raise
    _HOOK_ENVELOPE_MOD = mod
    return mod


def _coerce_harness_enum(env: Any, harness_str: str) -> Any:
    low = str(harness_str or "").strip().lower()
    if low == "antigravity":
        return env.Harness.ANTIGRAVITY
    if low == env.Harness.CLAUDE_CODE.value:
        return env.Harness.CLAUDE_CODE
    return env.Harness.CODEX


def _format_deny(reason: str, harness_str: str) -> dict[str, Any]:
    env = _get_hook_envelope()
    target = _coerce_harness_enum(env, harness_str)
    return env.format_hook_response(
        decision="deny",
        reason=reason,
        harness=target,
        event_type=env.EventType.PRE_TOOL_USE,
    )


def _format_escape_allow(message: str, harness_str: str) -> dict[str, Any]:
    env = _get_hook_envelope()
    target = _coerce_harness_enum(env, harness_str)
    return env.format_hook_response(
        decision="allow",
        harness=target,
        event_type=env.EventType.PRE_TOOL_USE,
        additional_context=message,
        system_message=message,
    )


def _normalize_tool_base(tool_name: Any) -> str:
    norm = str(tool_name or "").strip().lower()
    return norm.rsplit(":", 1)[-1].rsplit("/", 1)[-1]


def _extract_tool_and_harness(
    payload: dict[str, Any],
    event: Any | None = None,
) -> tuple[str, dict[str, Any], str, str]:
    """Return `(tool_name, tool_args, harness_str, conversation_id)`."""
    if __package__ and event is None:
        try:
            from ._context import _extract_tool_info

            name, args, harness_str = _extract_tool_info(payload)
            cid = str(
                payload.get("conversationId")
                or payload.get("conversation_id")
                or payload.get("session_id")
                or payload.get("sessionId")
                or ""
            )
            return (name or "", args if isinstance(args, dict) else {}, harness_str, cid)
        except (ImportError, AttributeError, TypeError, ValueError) as exc:
            _log_guard_exc("extract_tool_info_fallback", exc)

    env = _get_hook_envelope()
    ev = event if event is not None else env.parse_hook_event(payload)
    if isinstance(payload.get("toolCall"), dict):
        harness_str = "antigravity"
    elif getattr(ev, "harness", None) in (env.Harness.CODEX, env.Harness.CLAUDE_CODE):
        harness_str = ev.harness.value
    elif "tool_name" in payload or "tool" in payload:
        harness_str = "codex_or_generic"
    else:
        harness_str = "antigravity"

    args = getattr(ev, "tool_input", None)
    if not isinstance(args, dict):
        args = {}
    if not args and isinstance(payload.get("input"), dict) and payload["input"]:
        args = payload["input"]
    tool_name = str(getattr(ev, "tool_name", "") or "")
    cid = str(
        getattr(ev, "conversation_id", "")
        or getattr(ev, "session_id", "")
        or payload.get("conversationId")
        or payload.get("conversation_id")
        or payload.get("session_id")
        or payload.get("sessionId")
        or ""
    )
    return (tool_name, args, harness_str, cid)


def _resolve_explicit_ws_root(
    payload: dict[str, Any],
    tool_args: dict[str, Any] | None = None,
    event: Any | None = None,
) -> Path | None:
    """Return explicit workspace root from payload/args/event, or None if unspecified."""
    if isinstance(tool_args, dict):
        for key in ("cwd", "Cwd", "workingDirectory", "working_directory"):
            val = tool_args.get(key)
            if isinstance(val, str) and val.strip():
                return Path(val.strip())

    for key in _WS_ROOT_KEYS:
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return Path(val.strip())

    for list_key in ("workspacePaths", "workspace_paths", "workspace_roots"):
        vals = payload.get(list_key)
        if isinstance(vals, list) and vals:
            first = vals[0]
            if isinstance(first, str) and first.strip():
                return Path(first.strip())

    tool_input = payload.get("tool_input")
    if isinstance(tool_input, dict):
        for key in ("cwd", "Cwd", "workingDirectory", "working_directory"):
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                return Path(val.strip())

    if event is not None:
        ev_cwd = getattr(event, "cwd", "")
        if isinstance(ev_cwd, str) and ev_cwd.strip():
            return Path(ev_cwd.strip())
        ev_ws = getattr(event, "workspace_paths", None)
        if isinstance(ev_ws, list) and ev_ws:
            first = ev_ws[0]
            if isinstance(first, str) and first.strip():
                return Path(first.strip())

    return None


def _resolve_effective_ops_dir(
    ws_root: Path | None,
    explicit_ops_dir: Path | None,
) -> Path | None:
    """Resolve `.ops` dir without falling back to parent plugin's `.ops` for another workspace."""
    if explicit_ops_dir is not None:
        return Path(explicit_ops_dir)
    if ws_root is not None:
        return ws_root / ".ops"
    return _REPO_ROOT / ".ops"


# ---------------------------------------------------------------------------
# Dynamic Filesystem Capability Discovery
# ---------------------------------------------------------------------------


def clear_discovery_cache() -> None:
    """Clear the cached filesystem capability discovery table."""
    with _CACHE_LOCK:
        _DISCOVERY_CACHE.clear()


def _dir_fingerprint(path: Path, *, include_subdirs: bool = False) -> tuple[Any, ...]:
    """Fast `st_mtime_ns` + child count/mtime fingerprint for cache invalidation."""
    try:
        st = path.stat()
        dir_mtime = st.st_mtime_ns
    except OSError:
        return (False, 0, 0, 0)

    count = 0
    max_child_mtime = 0
    sub_fingerprints: list[tuple[str, int, int]] = []
    try:
        with os.scandir(path) as it:
            for entry in it:
                count += 1
                try:
                    c_st = entry.stat(follow_symlinks=False)
                    c_mtime = c_st.st_mtime_ns
                    if c_mtime > max_child_mtime:
                        max_child_mtime = c_mtime
                    if include_subdirs and entry.is_dir(follow_symlinks=False):
                        sub_count = 0
                        sub_max = c_mtime
                        try:
                            with os.scandir(entry.path) as sub_it:
                                for sub_entry in sub_it:
                                    sub_count += 1
                                    try:
                                        s_mtime = sub_entry.stat(follow_symlinks=False).st_mtime_ns
                                        if s_mtime > sub_max:
                                            sub_max = s_mtime
                                    except OSError:
                                        pass
                        except OSError:
                            pass
                        sub_fingerprints.append((entry.name, sub_count, sub_max))
                except OSError:
                    pass
    except OSError:
        return (True, dir_mtime, count, max_child_mtime)

    if include_subdirs and sub_fingerprints:
        sub_fingerprints.sort()
        return (True, dir_mtime, count, max_child_mtime, tuple(sub_fingerprints))
    return (True, dir_mtime, count, max_child_mtime)


def _watched_fingerprint(repo_root: Path, ops_dir: Path | None) -> tuple[Any, ...]:
    pkg_dir = repo_root / "fractalpus"
    cmds_dir = pkg_dir / "commands"
    cli_cells_dir = cmds_dir / "cli_cells"
    portals_dir = pkg_dir / "smartscripts" / "auto_composer_packs"
    smartscripts_dir = (ops_dir / "smartscripts") if ops_dir is not None else None
    return (
        _dir_fingerprint(pkg_dir),
        _dir_fingerprint(cmds_dir),
        _dir_fingerprint(cli_cells_dir),
        _dir_fingerprint(portals_dir),
        _dir_fingerprint(smartscripts_dir, include_subdirs=True) if smartscripts_dir is not None else (False, 0, 0, 0),
    )


def _read_json_safe(path: Path) -> Any:
    try:
        raw = path.read_text(encoding="utf-8-sig")
        return json.loads(raw)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        _log_guard_exc(f"read_json_safe:{path}", exc)
        return None


def _collect_string_tokens(obj: Any, out: list[str], _depth: int = 0) -> None:
    if _depth > 6:
        return
    if isinstance(obj, str):
        if obj:
            out.append(obj)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str) and k:
                out.append(k)
            _collect_string_tokens(v, out, _depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            _collect_string_tokens(item, out, _depth + 1)


def _text_mentions_organ(text_lower: str, organ: str) -> bool:
    """Word-boundary token match on `organ`, `organ.replace('_', '-')`, or `fractalpus.<organ>`."""
    if not text_lower or not organ:
        return False
    dotted = f"fractalpus.{organ}"
    if dotted in text_lower:
        return True
    variants = {organ, organ.replace("_", "-")}
    for variant in variants:
        if not variant:
            continue
        pat = rf"(?<![a-z0-9_]){re.escape(variant)}(?![a-z0-9_])"
        if re.search(pat, text_lower):
            return True
    return False


def _is_ephemeral_jit_smartscript(sid: str, data: dict[str, Any] | None = None) -> bool:
    """Return True for unpromoted auto-compiled JIT SmartScripts.

    Explicitly promoted/graduated SmartScripts (``promoted: true``,
    ``tier == "graduated"``, or ``status == "promoted"``) are never treated as
    ephemeral.
    """
    if isinstance(data, dict):
        if data.get("promoted") is True:
            return False
        tier = str(data.get("tier") or "").strip().lower()
        if tier in {"graduated", "promoted", "curated", "canonical"}:
            return False
        status = str(data.get("status") or "").strip().lower()
        if status in {"promoted", "graduated"}:
            return False

    sid_lower = sid.strip().lower()
    if sid_lower.startswith("jit-") or "-jit-" in sid_lower:
        return True

    if isinstance(data, dict):
        for field in ("origin", "source", "kind", "provenance"):
            val = str(data.get(field) or "").strip().lower()
            if val and ("autonomic_jit" in val or "jit_distill" in val or val in {"jit", "autonomic-jit"}):
                return True
        workflow_name = str(data.get("workflow_name") or "").strip().lower()
        if workflow_name.startswith("autonomic jit "):
            return True

    return False


def _scan_capabilities_uncached(repo_root: Path, ops_dir: Path | None) -> dict[str, Any]:
    organs: set[str] = set()
    commands: dict[str, str] = {}
    cells: dict[str, str] = {}
    portals: dict[str, dict[str, Any]] = {}
    smartscripts: dict[str, dict[str, Any]] = {}

    pkg_dir = repo_root / "fractalpus"

    # (a) <repo_root>/fractalpus/*/__init__.py
    if pkg_dir.is_dir():
        try:
            with os.scandir(pkg_dir) as it:
                for entry in it:
                    name = entry.name
                    if name.startswith("_") or name == "__pycache__":
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False) and (Path(entry.path) / "__init__.py").is_file():
                            organs.add(name)
                    except OSError:
                        pass
        except OSError:
            pass

    # (b) <repo_root>/fractalpus/commands/*_cmd.py
    cmds_dir = pkg_dir / "commands"
    if cmds_dir.is_dir():
        try:
            with os.scandir(cmds_dir) as it:
                for entry in it:
                    name = entry.name
                    if name.startswith("_") or not name.endswith("_cmd.py"):
                        continue
                    try:
                        if entry.is_file(follow_symlinks=False):
                            organ_key = name[:-7]  # strip "_cmd.py"
                            if organ_key:
                                verb = f"fractalpus {organ_key.replace('_', '-')}"
                                commands[organ_key] = verb
                                organs.add(organ_key)
                    except OSError:
                        pass
        except OSError:
            pass

    # (c) <repo_root>/fractalpus/commands/*_cell.py and cli_cells/*_cell.py
    for cell_dir in (cmds_dir, cmds_dir / "cli_cells"):
        if not cell_dir.is_dir():
            continue
        try:
            with os.scandir(cell_dir) as it:
                for entry in it:
                    name = entry.name
                    if name.startswith("_") or not name.endswith("_cell.py"):
                        continue
                    try:
                        if entry.is_file(follow_symlinks=False):
                            organ_key = name[:-8]  # strip "_cell.py"
                            if organ_key:
                                verb = f"fractalpus {organ_key.replace('_', '-')}"
                                cells[organ_key] = verb
                                organs.add(organ_key)
                    except OSError:
                        pass
        except OSError:
            pass

    # (e) <ops_dir>/smartscripts/*.json and one-level subdir manifests
    # Scan SmartScripts before portals so portals can link to matching SmartScript IDs.
    ss_dir = (ops_dir / "smartscripts") if ops_dir is not None else None
    if ss_dir is not None and ss_dir.is_dir():
        json_files: list[Path] = []
        try:
            with os.scandir(ss_dir) as it:
                for entry in it:
                    try:
                        if entry.is_file(follow_symlinks=False) and entry.name.endswith(".json"):
                            json_files.append(Path(entry.path))
                        elif entry.is_dir(follow_symlinks=False) and not entry.name.startswith("_"):
                            with os.scandir(entry.path) as sub_it:
                                for sub_entry in sub_it:
                                    try:
                                        if sub_entry.is_file(follow_symlinks=False) and sub_entry.name.endswith(".json"):
                                            json_files.append(Path(sub_entry.path))
                                    except OSError:
                                        pass
                    except OSError:
                        pass
        except OSError:
            pass

        for jf in sorted(json_files):
            data = _read_json_safe(jf)
            if not isinstance(data, dict):
                continue

            if jf.name == "capability_index.json" and isinstance(data.get("skills"), list):
                for skill in data["skills"]:
                    if not isinstance(skill, dict):
                        continue
                    sid = str(skill.get("skill_id") or skill.get("id") or "").strip()
                    if not sid or _is_ephemeral_jit_smartscript(sid, skill):
                        continue
                    tokens: list[str] = []
                    _collect_string_tokens(skill, tokens)
                    smartscripts[sid] = {
                        "id": sid,
                        "command": f"fractalpus smartscripts run {sid}",
                        "source": str(jf),
                        "text_lower": " ".join(tokens).lower(),
                    }
                continue

            sid = str(
                data.get("skill_id")
                or data.get("id")
                or data.get("smartscript_id")
                or data.get("name")
                or jf.stem
            ).strip()
            if not sid or _is_ephemeral_jit_smartscript(sid, data):
                continue
            tokens = []
            _collect_string_tokens(data, tokens)
            explicit_cmd = data.get("command")
            cmd = (
                explicit_cmd.strip()
                if isinstance(explicit_cmd, str) and explicit_cmd.strip()
                else f"fractalpus smartscripts run {sid}"
            )
            smartscripts[sid] = {
                "id": sid,
                "command": cmd,
                "source": str(jf),
                "text_lower": " ".join(tokens).lower(),
            }

    # (d) <repo_root>/fractalpus/smartscripts/auto_composer_packs/*.portal.json
    portals_dir = pkg_dir / "smartscripts" / "auto_composer_packs"
    if portals_dir.is_dir():
        try:
            portal_files = sorted(
                Path(e.path)
                for e in os.scandir(portals_dir)
                if e.is_file(follow_symlinks=False) and e.name.endswith(".portal.json")
            )
        except OSError:
            portal_files = []

        for pf in portal_files:
            data = _read_json_safe(pf)
            if not isinstance(data, dict):
                continue
            stem_id = pf.name[:-len(".portal.json")]
            pid = str(
                data.get("id")
                or data.get("portal_id")
                or data.get("name")
                or stem_id
            ).strip()
            if not pid:
                continue

            explicit_cmd = data.get("command")
            if isinstance(explicit_cmd, str) and explicit_cmd.strip():
                portal_cmd = explicit_cmd.strip()
            elif pid in smartscripts:
                portal_cmd = f"fractalpus smartscripts run {pid}"
            elif stem_id in smartscripts:
                portal_cmd = f"fractalpus smartscripts run {stem_id}"
            else:
                portal_cmd = "fractalpus compose"

            tokens = []
            _collect_string_tokens(data, tokens)
            portals[pid] = {
                "id": pid,
                "command": portal_cmd,
                "source": str(pf),
                "text_lower": " ".join(tokens).lower(),
            }

    # Build organ -> canonical command map with exact precedence:
    # 1. Matching *_cmd.py -> fractalpus <organ.replace('_', '-')>
    # 2. Matching portal or SmartScript reference -> portal/smartscript command
    # 3. Fallback -> fractalpus compose
    organ_commands: dict[str, str] = {}
    for organ in sorted(organs):
        if organ in commands:
            organ_commands[organ] = commands[organ]
            continue

        matched_cmd = ""
        for pinfo in portals.values():
            if _text_mentions_organ(pinfo["text_lower"], organ):
                matched_cmd = pinfo["command"]
                break
        if not matched_cmd:
            for sinfo in smartscripts.values():
                if _text_mentions_organ(sinfo["text_lower"], organ):
                    matched_cmd = sinfo["command"]
                    break

        organ_commands[organ] = matched_cmd if matched_cmd else "fractalpus compose"

    return {
        "organs": sorted(organs),
        "commands": commands,
        "cells": cells,
        "portals": portals,
        "smartscripts": smartscripts,
        "organ_commands": organ_commands,
        "repo_root": str(repo_root),
        "ops_dir": str(ops_dir) if ops_dir is not None else "",
    }


def discover_capabilities(
    repo_root: Path | None = None,
    ops_dir: Path | None = None,
) -> dict[str, Any]:
    """Discover Fractalpus organs, commands, cells, portals, and SmartScripts dynamically."""
    resolved_repo = Path(repo_root).resolve() if repo_root is not None else _REPO_ROOT.resolve()
    resolved_ops = Path(ops_dir).resolve() if ops_dir is not None else None
    cache_key = (str(resolved_repo), str(resolved_ops) if resolved_ops is not None else "")
    fp = _watched_fingerprint(resolved_repo, resolved_ops)

    with _CACHE_LOCK:
        cached = _DISCOVERY_CACHE.get(cache_key)
        if cached is not None and cached[0] == fp:
            return cached[1]

    result = _scan_capabilities_uncached(resolved_repo, resolved_ops)
    with _CACHE_LOCK:
        _DISCOVERY_CACHE[cache_key] = (fp, result)
    return result


# ---------------------------------------------------------------------------
# Path Classification & Extraction
# ---------------------------------------------------------------------------


def _normalize_path_str(raw: str) -> str:
    norm = raw.strip().replace("\\", "/").lower()
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _is_tracked_repo_path(
    raw_path: str,
    repo_root: Path,
    ws_root: Path | None,
) -> bool:
    norm = _normalize_path_str(raw_path)
    if not norm:
        return False

    for prefix in _TRACKED_PREFIXES:
        if norm.startswith(prefix):
            return True

    # Check absolute paths inside resolved repo_root or ws_root
    try:
        p = Path(raw_path.strip())
        if p.is_absolute():
            resolved_p = p.resolve(strict=False)
            for root in (repo_root, ws_root):
                if root is None:
                    continue
                try:
                    rel = resolved_p.relative_to(root.resolve(strict=False))
                except ValueError:
                    continue
                rel_norm = rel.as_posix().lower()
                for prefix in _TRACKED_PREFIXES:
                    if rel_norm.startswith(prefix):
                        return True
    except (OSError, ValueError):
        pass

    return False


def _is_adhoc_py_path(
    raw_path: str,
    repo_root: Path,
    ws_root: Path | None,
) -> bool:
    if not raw_path or not raw_path.strip():
        return False
    if _is_tracked_repo_path(raw_path, repo_root, ws_root):
        return False
    norm = _normalize_path_str(raw_path)
    if not norm.endswith(".py"):
        return False
    if any(norm.startswith(prefix) for prefix in _ADHOC_PREFIXES):
        return True
    if any(sub in norm for sub in _ADHOC_SUBSTRINGS):
        return True
    if _ADHOC_BRAIN_RE.search(norm):
        return True
    return False


def _normalize_unified_diff_path(raw: str) -> str:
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


def _extract_patch_sections(patch_text: str) -> list[tuple[str, str]]:
    """Parse patch text into `(target_path, added_lines_text)` pairs."""
    sections: list[tuple[str, list[str]]] = []
    current_path = ""
    current_lines: list[str] = []
    in_hunk = False

    def _flush() -> None:
        nonlocal current_path, current_lines
        if current_path:
            sections.append((current_path, current_lines))
        current_path = ""
        current_lines = []

    for line in patch_text.splitlines():
        m_file = _PATCH_FILE_RE.match(line)
        if m_file:
            _flush()
            current_path = _normalize_unified_diff_path(m_file.group(1))
            in_hunk = False
            continue
        m_move = _PATCH_MOVE_RE.match(line)
        if m_move:
            moved = _normalize_unified_diff_path(m_move.group(1))
            if moved:
                current_path = moved
            in_hunk = False
            continue
        if line.lstrip().startswith("***"):
            in_hunk = False
            continue
        m_git = _PATCH_DIFF_GIT_RE.match(line)
        if m_git:
            _flush()
            current_path = _normalize_unified_diff_path(m_git.group(2)) or _normalize_unified_diff_path(m_git.group(1))
            in_hunk = False
            continue
        if _PATCH_HUNK_RE.match(line):
            in_hunk = True
            continue
        if not in_hunk:
            m_plus = _PATCH_PLUS_HEADER_RE.match(line)
            if m_plus:
                p = _normalize_unified_diff_path(m_plus.group(1))
                if p and p != current_path:
                    if current_path and current_lines:
                        _flush()
                    current_path = p
                continue
        if line.startswith("+") and not line.startswith("+++ "):
            current_lines.append(line[1:])

    _flush()
    return [(p, "\n".join(lines)) for p, lines in sections if p]


def _extract_target_paths_from_args(args: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    if not isinstance(args, dict):
        return paths
    for key, val in args.items():
        if isinstance(key, str) and key.lower() in _PATH_ARG_KEYS_LOWER:
            if isinstance(val, str) and val.strip():
                p = val.strip()
                if p not in paths:
                    paths.append(p)
    return paths


def _extract_write_content_from_args(args: dict[str, Any]) -> str:
    parts: list[str] = []
    if not isinstance(args, dict):
        return ""
    for key, val in args.items():
        if not isinstance(key, str):
            continue
        kl = key.lower()
        if kl in _CONTENT_ARG_KEYS_LOWER and isinstance(val, str) and val:
            parts.append(val)
        elif kl == "edits" and isinstance(val, list):
            for item in val:
                if isinstance(item, dict):
                    for ek in ("Replacement", "new_string", "new_str", "ReplacementContent"):
                        ev = item.get(ek)
                        if isinstance(ev, str) and ev:
                            parts.append(ev)
        elif kl == "replacementchunks" and isinstance(val, list):
            for item in val:
                if isinstance(item, dict):
                    ev = item.get("ReplacementContent")
                    if isinstance(ev, str) and ev:
                        parts.append(ev)
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# AST & Regex Inspection
# ---------------------------------------------------------------------------


def _extract_file_escape_reason(text: str) -> str | None:
    """Return raw reason string if `# FRACTALPUS_RAW_ADHOC_REASON:` marker is present, else None."""
    if not text:
        return None
    m = _FILE_ESCAPE_RE.search(text)
    if not m:
        return None
    return m.group(1).strip()


def _extract_cli_escape_reason(cmd_text: str) -> str | None:
    """Return raw reason string if `--raw-adhoc-reason` flag is present, else None."""
    if not cmd_text:
        return None
    m_eq = _CLI_ESCAPE_EQ_RE.search(cmd_text)
    if m_eq:
        return (m_eq.group(1) or m_eq.group(2) or m_eq.group(3) or "").strip()
    m_sp = _CLI_ESCAPE_SP_RE.search(cmd_text)
    if m_sp:
        return (m_sp.group(1) or m_sp.group(2) or m_sp.group(3) or "").strip()
    if re.search(r"--raw-adhoc-reason\b", cmd_text, re.IGNORECASE):
        return ""
    return None


def _inspect_code_ast(code: str, organs_set: set[str]) -> tuple[list[str], list[str]] | None:
    """Inspect Python source via `ast.parse`. Returns `(matched_organs, http_hits)` or None on SyntaxError."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None

    matched_organs: set[str] = set()
    http_endpoints: set[str] = set()
    has_http_client = False

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.name or ""
                if name.startswith("fractalpus."):
                    parts = name.split(".")
                    if len(parts) >= 2 and parts[1] in organs_set:
                        matched_organs.add(parts[1])
                if any(name == mod or name.startswith(mod + ".") for mod in _HTTP_CLIENT_MODULES):
                    has_http_client = True
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "fractalpus":
                for alias in node.names:
                    if alias.name in organs_set:
                        matched_organs.add(alias.name)
            elif mod.startswith("fractalpus."):
                parts = mod.split(".")
                if len(parts) >= 2 and parts[1] in organs_set:
                    matched_organs.add(parts[1])
            if any(mod == m or mod.startswith(m + ".") for m in _HTTP_CLIENT_MODULES):
                has_http_client = True
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            val_low = node.value.lower()
            for ep in _HTTP_ENDPOINT_PATTERNS:
                if ep in val_low:
                    http_endpoints.add(ep)
        elif isinstance(node, ast.Name):
            if node.id in ("urlopen", "requests", "httpx", "aiohttp", "urllib3"):
                has_http_client = True
        elif isinstance(node, ast.Attribute):
            if node.attr == "urlopen":
                has_http_client = True

    http_hits = sorted(http_endpoints) if (has_http_client and http_endpoints) else []
    return (sorted(matched_organs), http_hits)


def _inspect_code_regex_fallback(code: str, organs_set: set[str]) -> tuple[list[str], list[str]]:
    """Line-based regex fallback when `ast.parse` raises `SyntaxError` on partial edits/patches."""
    matched_organs: set[str] = set()
    http_endpoints: set[str] = set()
    has_http_client = False

    for raw_line in code.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        m_from_org = _REGEX_FROM_ORGAN_RE.match(stripped)
        if m_from_org:
            organ = m_from_org.group(1)
            if organ in organs_set:
                matched_organs.add(organ)

        m_from_root = _REGEX_FROM_ROOT_RE.match(stripped)
        if m_from_root:
            rhs = m_from_root.group(1).split("#", 1)[0]
            rhs = rhs.replace("(", " ").replace(")", " ")
            for item in rhs.split(","):
                token = item.strip().split(" as ", 1)[0].strip()
                if token in organs_set:
                    matched_organs.add(token)

        m_imp = _REGEX_IMPORT_ORGAN_RE.match(stripped)
        if m_imp:
            rhs = m_imp.group(1).split("#", 1)[0]
            for m_item in _REGEX_IMPORT_ITEM_RE.finditer(rhs):
                organ = m_item.group(1)
                if organ in organs_set:
                    matched_organs.add(organ)

        low = stripped.lower()
        for ep in _HTTP_ENDPOINT_PATTERNS:
            if ep in low:
                http_endpoints.add(ep)
        if _HTTP_CLIENT_TOKENS_RE.search(stripped):
            has_http_client = True

    http_hits = sorted(http_endpoints) if (has_http_client and http_endpoints) else []
    return (sorted(matched_organs), http_hits)


def _inspect_python_code(code: str, organs_set: set[str]) -> tuple[list[str], list[str]]:
    if not code:
        return ([], [])
    ast_result = _inspect_code_ast(code, organs_set)
    if ast_result is not None:
        return ast_result
    return _inspect_code_regex_fallback(code, organs_set)


# ---------------------------------------------------------------------------
# Shell Command Splitting & Tokenization
# ---------------------------------------------------------------------------


def _split_chained_commands(cmd_text: str) -> list[str]:
    """Split chained commands on `;`, `&&`, `||`, `|`, and `\\n` respecting quotes."""
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(cmd_text)

    while i < n:
        ch = cmd_text[i]
        if quote is not None:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                buf.append(cmd_text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue

        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue

        if ch == "`" and i + 1 < n:
            buf.append(ch)
            buf.append(cmd_text[i + 1])
            i += 2
            continue

        if ch in (";", "\n", "\r"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 1
            continue

        if ch == "&" and i + 1 < n and cmd_text[i + 1] == "&":
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 2
            continue

        if ch == "|":
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            if i + 1 < n and cmd_text[i + 1] == "|":
                i += 2
            else:
                i += 1
            continue

        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _tokenize_segment(segment: str) -> list[str]:
    """Quote-aware shell tokenizer (preserves Windows backslashes)."""
    tokens: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    in_token = False
    i = 0
    n = len(segment)

    while i < n:
        ch = segment[i]
        if quote is not None:
            if ch == "\\" and quote == '"' and i + 1 < n and cmd_is_escapable(segment[i + 1]):
                buf.append(segment[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
                i += 1
                continue
            buf.append(ch)
            i += 1
            continue

        if ch in ("'", '"'):
            quote = ch
            in_token = True
            i += 1
            continue

        if ch.isspace():
            if in_token:
                tokens.append("".join(buf))
                buf = []
                in_token = False
            i += 1
            continue

        buf.append(ch)
        in_token = True
        i += 1

    if in_token:
        tokens.append("".join(buf))
    return tokens


def cmd_is_escapable(next_ch: str) -> bool:
    return next_ch in ('"', "\\", "$", "`")


def _token_basename_lower(token: str) -> str:
    clean = token.replace("\\", "/").rstrip("/")
    return clean.rsplit("/", 1)[-1].lower()


def _is_shell_http_tool(tokens: list[str]) -> bool:
    if not tokens:
        return False
    base = _token_basename_lower(tokens[0])
    if base.endswith(".exe"):
        base = base[:-4]
    return base in _SHELL_HTTP_TOOLS


def _is_python_exe(token: str) -> bool:
    base = _token_basename_lower(token)
    return bool(_PYTHON_EXE_RE.match(base))


def _parse_python_invocation(tokens: list[str]) -> tuple[str | None, str | None]:
    """Return `(inline_code, script_path)` for a Python command segment."""
    if not tokens or not _is_python_exe(tokens[0]):
        return (None, None)

    base = _token_basename_lower(tokens[0])
    is_py_launcher = base in ("py", "py.exe")
    i = 1
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == "--":
            i += 1
            break
        if tok == "-m":
            return (None, None)
        if tok == "-c":
            if i + 1 < n:
                return (tokens[i + 1], None)
            return (None, None)
        if tok.startswith("-c") and len(tok) > 2:
            return (tok[2:], None)
        if tok in _PYTHON_FLAGS_WITH_ARG:
            i += 2
            continue
        if len(tok) > 2 and tok[:2] in _PYTHON_FLAGS_WITH_ARG:
            i += 1
            continue
        if tok in _PYTHON_FLAGS_NO_ARG:
            i += 1
            continue
        if is_py_launcher and re.match(r"^-\d+(?:\.\d+)?(?:-\d+)?$", tok):
            i += 1
            continue
        if tok.startswith("-") and tok != "-":
            i += 1
            continue
        return (None, tok)

    if i < n:
        return (None, tokens[i])
    return (None, None)


# ---------------------------------------------------------------------------
# Audit Logging & Response Builders
# ---------------------------------------------------------------------------


def _append_capability_gap_log(
    ops_dir: Path | None,
    *,
    surface: str,
    tool_name: str,
    target: str,
    matched_kind: str,
    matched_organs: list[str],
    reason: str,
    conversation_id: str,
) -> None:
    """Append exactly ONE JSONL line if and only if `ops_dir` already exists on disk."""
    if ops_dir is None or not ops_dir.is_dir():
        return
    record = {
        "schema_version": _SCHEMA_VERSION,
        "timestamp_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "surface": surface,
        "tool_name": tool_name,
        "target": target,
        "matched_kind": matched_kind,
        "matched_organs": matched_organs,
        "reason": reason,
        "conversation_id": conversation_id,
    }
    log_path = ops_dir / "capability_gaps.jsonl"
    try:
        env = _get_hook_envelope()
        env.append_jsonl_locked(log_path, record)
    except Exception:
        try:
            line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
            with open(log_path, "ab") as fh:
                fh.write(line)
                fh.flush()
        except (OSError, TypeError, ValueError) as exc:
            _log_guard_exc(f"append_capability_gap_log_fallback:{log_path}", exc)


def _build_organ_deny_reason(
    matched_organs: list[str],
    organ_commands: dict[str, str],
    *,
    target: str,
    short_reason: bool = False,
) -> str:
    refs: list[str] = []
    for organ in matched_organs:
        cmd = organ_commands.get(organ, "fractalpus compose")
        verb = f"fractalpus {organ.replace('_', '-')}"
        if cmd == "fractalpus compose":
            refs.append(f"fractalpus.{organ} -> `{cmd}` (or `{verb}`)")
        else:
            refs.append(f"fractalpus.{organ} -> `{cmd}`")
    msg = (
        f"[AUTONOMIC-ORGAN-BYPASS-GUARD] Blocked ad-hoc bypass importing "
        f"{', '.join(refs)} in `{target}`. "
        f"Use the canonical CLI/portal command instead, or add an audited escape hatch "
        f"(`# FRACTALPUS_RAW_ADHOC_REASON: <reason>` or `--raw-adhoc-reason \"<reason>\"`)."
    )
    if short_reason:
        msg += f" Provided escape reason is too short (minimum {_MIN_ESCAPE_REASON_LEN} characters)."
    return msg


def _build_http_deny_reason(
    endpoints: list[str],
    *,
    target: str,
    short_reason: bool = False,
) -> str:
    ep_str = ", ".join(endpoints)
    msg = (
        f"[AUTONOMIC-ORGAN-BYPASS-GUARD] Blocked raw HTTP bypass to {ep_str} in `{target}`. "
        f"Route requests through `OpenRouterClient` / `jev_adapter` / `BudgetLedger` "
        f"or canonical CLI commands (`fractalpus intel`, `fractalpus jev-craft`), "
        f"or provide an audited escape hatch (`# FRACTALPUS_RAW_ADHOC_REASON: <reason>` "
        f"or `--raw-adhoc-reason \"<reason>\"`)."
    )
    if short_reason:
        msg += f" Provided escape reason is too short (minimum {_MIN_ESCAPE_REASON_LEN} characters)."
    return msg


def _decide_on_findings(
    *,
    matched_organs: list[str],
    http_hits: list[str],
    escape_reason: str | None,
    organ_commands: dict[str, str],
    harness_str: str,
    ops_dir: Path | None,
    surface: str,
    tool_name: str,
    target: str,
    conversation_id: str,
    pending_escapes: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    if not matched_organs and not http_hits:
        return None

    matched_kind = (
        "organ_and_raw_http"
        if (matched_organs and http_hits)
        else ("organ_import" if matched_organs else "raw_http")
    )

    if escape_reason is not None and len(escape_reason.strip()) >= _MIN_ESCAPE_REASON_LEN:
        clean_reason = escape_reason.strip()
        msg = (
            f"{_ESCAPE_MARKER_TAG} Allowed audited ad-hoc bypass ({matched_kind}) "
            f"for `{target}`: {clean_reason}"
        )
        if pending_escapes is not None:
            pending_escapes.append(
                {
                    "surface": surface,
                    "tool_name": tool_name,
                    "target": target,
                    "matched_kind": matched_kind,
                    "matched_organs": matched_organs,
                    "reason": clean_reason,
                    "conversation_id": conversation_id,
                    "msg": msg,
                }
            )
            return None
        _append_capability_gap_log(
            ops_dir,
            surface=surface,
            tool_name=tool_name,
            target=target,
            matched_kind=matched_kind,
            matched_organs=matched_organs,
            reason=clean_reason,
            conversation_id=conversation_id,
        )
        return _format_escape_allow(msg, harness_str)

    short_reason = escape_reason is not None
    if matched_organs:
        deny_msg = _build_organ_deny_reason(
            matched_organs,
            organ_commands,
            target=target,
            short_reason=short_reason,
        )
    else:
        deny_msg = _build_http_deny_reason(
            http_hits,
            target=target,
            short_reason=short_reason,
        )
    return _format_deny(deny_msg, harness_str)


def _flush_pending_escapes(
    pending_escapes: list[dict[str, Any]],
    *,
    ops_dir: Path | None,
    harness_str: str,
) -> dict[str, Any] | None:
    if not pending_escapes:
        return None
    for rec in pending_escapes:
        _append_capability_gap_log(
            ops_dir,
            surface=rec["surface"],
            tool_name=rec["tool_name"],
            target=rec["target"],
            matched_kind=rec["matched_kind"],
            matched_organs=rec["matched_organs"],
            reason=rec["reason"],
            conversation_id=rec["conversation_id"],
        )
    combined_msg = "\n".join(rec["msg"] for rec in pending_escapes)
    return _format_escape_allow(combined_msg, harness_str)


# ---------------------------------------------------------------------------
# Tool-Specific Evaluators
# ---------------------------------------------------------------------------


def _evaluate_write_tool(
    tool_name: str,
    tool_base: str,
    tool_args: dict[str, Any],
    *,
    caps: dict[str, Any],
    resolved_repo_root: Path,
    ws_root: Path | None,
    effective_ops_dir: Path | None,
    harness_str: str,
    conversation_id: str,
) -> dict[str, Any] | None:
    organs_set = set(caps["organs"])
    organ_commands = caps["organ_commands"]

    if tool_base == "apply_patch":
        patch_texts: list[str] = []
        for k, v in tool_args.items():
            if isinstance(k, str) and k.lower() in ("patch", "input", "content", "text") and isinstance(v, str) and v:
                patch_texts.append(v)
        pending_escapes: list[dict[str, Any]] = []
        for patch_text in patch_texts:
            sections = _extract_patch_sections(patch_text)
            for path_str, added_text in sections:
                if not _is_adhoc_py_path(path_str, resolved_repo_root, ws_root):
                    continue
                matched_organs, http_hits = _inspect_python_code(added_text, organs_set)
                if not matched_organs and not http_hits:
                    continue
                escape_reason = _extract_file_escape_reason(added_text)
                decision = _decide_on_findings(
                    matched_organs=matched_organs,
                    http_hits=http_hits,
                    escape_reason=escape_reason,
                    organ_commands=organ_commands,
                    harness_str=harness_str,
                    ops_dir=effective_ops_dir,
                    surface="write_patch",
                    tool_name=tool_name,
                    target=path_str,
                    conversation_id=conversation_id,
                    pending_escapes=pending_escapes,
                )
                if decision is not None:
                    return decision
        return _flush_pending_escapes(
            pending_escapes,
            ops_dir=effective_ops_dir,
            harness_str=harness_str,
        )

    target_paths = _extract_target_paths_from_args(tool_args)
    adhoc_paths = [p for p in target_paths if _is_adhoc_py_path(p, resolved_repo_root, ws_root)]
    if not adhoc_paths:
        return None

    content = _extract_write_content_from_args(tool_args)
    if not content:
        return None

    matched_organs, http_hits = _inspect_python_code(content, organs_set)
    if not matched_organs and not http_hits:
        return None

    escape_reason = _extract_file_escape_reason(content)
    return _decide_on_findings(
        matched_organs=matched_organs,
        http_hits=http_hits,
        escape_reason=escape_reason,
        organ_commands=organ_commands,
        harness_str=harness_str,
        ops_dir=effective_ops_dir,
        surface="write_file",
        tool_name=tool_name,
        target=adhoc_paths[0],
        conversation_id=conversation_id,
    )


def _extract_cmd_text(args: dict[str, Any]) -> str:
    if not isinstance(args, dict):
        return ""
    for key in _COMMAND_ARG_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val
        if isinstance(val, list) and val:
            return " ".join(str(x) for x in val if isinstance(x, (str, int, float)))
    return ""


def _read_script_capped(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        with open(path, "rb") as fh:
            raw = fh.read(_MAX_SCRIPT_READ_BYTES)
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return None


def _evaluate_command_tool(
    tool_name: str,
    tool_args: dict[str, Any],
    *,
    caps: dict[str, Any],
    resolved_repo_root: Path,
    ws_root: Path | None,
    effective_ops_dir: Path | None,
    harness_str: str,
    conversation_id: str,
) -> dict[str, Any] | None:
    cmd_text = _extract_cmd_text(tool_args)
    if not cmd_text.strip():
        return None

    organs_set = set(caps["organs"])
    organ_commands = caps["organ_commands"]
    cwd = ws_root if ws_root is not None else Path.cwd()
    pending_escapes: list[dict[str, Any]] = []

    for segment in _split_chained_commands(cmd_text):
        tokens = _tokenize_segment(segment)
        if not tokens:
            continue
        seg_cli_escape = _extract_cli_escape_reason(segment)

        # Raw shell HTTP bypasses (curl, wget, irm, iwr, Invoke-RestMethod, Invoke-WebRequest)
        if _is_shell_http_tool(tokens):
            seg_low = segment.lower()
            hits = [ep for ep in _HTTP_ENDPOINT_PATTERNS if ep in seg_low]
            if hits:
                decision = _decide_on_findings(
                    matched_organs=[],
                    http_hits=hits,
                    escape_reason=seg_cli_escape,
                    organ_commands=organ_commands,
                    harness_str=harness_str,
                    ops_dir=effective_ops_dir,
                    surface="shell_http",
                    tool_name=tool_name,
                    target=tokens[0],
                    conversation_id=conversation_id,
                    pending_escapes=pending_escapes,
                )
                if decision is not None:
                    return decision
            continue

        inline_code, script_path = _parse_python_invocation(tokens)
        if inline_code is not None:
            matched_organs, http_hits = _inspect_python_code(inline_code, organs_set)
            if matched_organs or http_hits:
                escape_reason = seg_cli_escape
                if escape_reason is None:
                    escape_reason = _extract_file_escape_reason(inline_code)
                decision = _decide_on_findings(
                    matched_organs=matched_organs,
                    http_hits=http_hits,
                    escape_reason=escape_reason,
                    organ_commands=organ_commands,
                    harness_str=harness_str,
                    ops_dir=effective_ops_dir,
                    surface="python_inline",
                    tool_name=tool_name,
                    target="python -c",
                    conversation_id=conversation_id,
                    pending_escapes=pending_escapes,
                )
                if decision is not None:
                    return decision
            continue

        if script_path is not None:
            p = Path(script_path)
            resolved_script = p if p.is_absolute() else (cwd / p)
            if not (
                _is_adhoc_py_path(script_path, resolved_repo_root, ws_root)
                or _is_adhoc_py_path(str(resolved_script), resolved_repo_root, ws_root)
            ):
                continue
            code = _read_script_capped(resolved_script)
            if not code:
                continue
            matched_organs, http_hits = _inspect_python_code(code, organs_set)
            if matched_organs or http_hits:
                escape_reason = seg_cli_escape
                if escape_reason is None:
                    escape_reason = _extract_file_escape_reason(code)
                decision = _decide_on_findings(
                    matched_organs=matched_organs,
                    http_hits=http_hits,
                    escape_reason=escape_reason,
                    organ_commands=organ_commands,
                    harness_str=harness_str,
                    ops_dir=effective_ops_dir,
                    surface="python_script",
                    tool_name=tool_name,
                    target=script_path,
                    conversation_id=conversation_id,
                    pending_escapes=pending_escapes,
                )
                if decision is not None:
                    return decision

    return _flush_pending_escapes(
        pending_escapes,
        ops_dir=effective_ops_dir,
        harness_str=harness_str,
    )


# ---------------------------------------------------------------------------
# Public Entrypoint
# ---------------------------------------------------------------------------


def evaluate_pre_tool_use(
    payload: dict[str, Any],
    event: Any | None = None,
    *,
    repo_root: Path | None = None,
    ops_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Evaluate a PreToolUse payload for ad-hoc organ/portal/HTTP bypasses.

    Returns:
      - `None` when allowed without advisory.
      - Harness-formatted `deny` dict when blocked.
      - Harness-formatted `allow` dict with `[AUTONOMIC-ORGAN-ESCAPE-LOGGED]` on valid escape hatch.
    """
    try:
        if not isinstance(payload, dict):
            return None

        tool_name, tool_args, harness_str, conversation_id = _extract_tool_and_harness(payload, event)
        tool_base = _normalize_tool_base(tool_name)
        if tool_base in _SUBAGENT_TOOLS:
            resolved_repo_root = Path(repo_root).resolve() if repo_root is not None else _REPO_ROOT.resolve()
            ws_root = _resolve_explicit_ws_root(payload, tool_args, event)
            effective_ops_dir = _resolve_effective_ops_dir(ws_root, ops_dir)
            gh_mod = _get_ghost_hands_browser_guard()
            return gh_mod.evaluate_pre_tool_use(
                payload,
                event=event,
                repo_root=resolved_repo_root,
                ops_dir=effective_ops_dir,
            )

        is_write = tool_base in _WRITE_TOOLS
        is_cmd = tool_base in _COMMAND_TOOLS
        if not is_write and not is_cmd:
            return None

        resolved_repo_root = Path(repo_root).resolve() if repo_root is not None else _REPO_ROOT.resolve()
        ws_root = _resolve_explicit_ws_root(payload, tool_args, event)
        effective_ops_dir = _resolve_effective_ops_dir(ws_root, ops_dir)

        caps = discover_capabilities(repo_root=resolved_repo_root, ops_dir=effective_ops_dir)

        if is_write:
            return _evaluate_write_tool(
                tool_name,
                tool_base,
                tool_args,
                caps=caps,
                resolved_repo_root=resolved_repo_root,
                ws_root=ws_root,
                effective_ops_dir=effective_ops_dir,
                harness_str=harness_str,
                conversation_id=conversation_id,
            )

        return _evaluate_command_tool(
            tool_name,
            tool_args,
            caps=caps,
            resolved_repo_root=resolved_repo_root,
            ws_root=ws_root,
            effective_ops_dir=effective_ops_dir,
            harness_str=harness_str,
            conversation_id=conversation_id,
        )
    except Exception as exc:
        _log_guard_exc("evaluate_pre_tool_use", exc)
        return None
