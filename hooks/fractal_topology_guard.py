"""Cross-harness fractal topology guard (pure Python 3.10+ stdlib).

Enforces the Fractalpus `L0 -> L1 -> L2 -> L3 -> atomic subagents` delegation law across
Antigravity (`PreToolUse` and `PreInvocation`) and Codex/external hook payloads
(`tool_name`/`tool_input` and `tool`/`input`):
  - `L0` fans out to `L1` via `fractalpus bus launch-one --level L1 ...`
  - `L1` fans out to `L2` via `fractalpus bus launch-one --level L2 ...`
  - `L2` delegates multi-file/multi-concern work to `L3` (`fractalpus bus launch-one --level L3`)
    or atomic subagents (`invoke_subagent` / `swarm add`), keeping a 1-file sniper escape hatch
  - `L3` and `worker` may edit source files directly and use Mode B (`swarm add` / `invoke_subagent`)
  - Launches at depth > `L3` (`L4+`) are hard-blocked at all levels

Coordinators (`L0`/`L1`) may still edit orchestration metadata matching
`allowed_coordinator_edit_globs` (default `.ops/**`, `**/SHIFT_HANDOFF.*`,
`**/deliverable.md`, `**/DONE.json`, `**/*_brief.md`) and run non-`add`
swarm actions (`status`, `kill`, `model`, `title`, etc.).
"""
from __future__ import annotations

import json
import os
import posixpath
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import config_loader  # noqa: E402
import pcp_engine  # noqa: E402

_DEFAULT_TOPOLOGY: dict[str, Any] = {
    "fanout_law": {
        "L0": "org_bus:L1",
        "L1": "org_bus:L2",
        "L2": "org_bus:L3|swarm:worker",
        "L3": "swarm:subagent",
    },
    "enforce_topology_hook": True,
    "forbid_direct_code_edits_at": ["L0", "L1"],
    "allowed_coordinator_edit_globs": [
        ".ops/**",
        "**/SHIFT_HANDOFF.*",
        "**/deliverable.md",
        "**/DONE.json",
        "**/*_brief.md",
    ],
    "max_parallel_l1": 8,
    "max_parallel_l2_per_l1": 6,
    "max_workers_per_l2": 5,
    "max_parallel_l3_per_l2": 4,
    "max_subagents_per_l3": 4,
    "l2_direct_edit_soft_limit": 2,
    "l2_enforce_mode": "nudge",
}

_VALID_L2_ENFORCE_MODES: frozenset[str] = frozenset({"off", "nudge", "strict"})

_HARD_BLOCK_SWARM_ADD_LEVELS: frozenset[str] = frozenset({"L0", "L1"})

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
_CMD_SEGMENT_SPLIT_RE = re.compile(r"[;\r\n|&]+")
_NON_EXEC_PREFIXES: tuple[str, ...] = ("git ", "echo ", "write-output ", "printf ")
_ORG_BUS_CMD_RE = re.compile(r"(?:org_bus\.py\b|\bfractalpus\s+bus\b)", re.IGNORECASE)
_BUS_LAUNCH_SUBCMD_RE = re.compile(r"\blaunch(?:-[a-z0-9]+)?\b", re.IGNORECASE)
_LEVEL_FLAG_RE = re.compile(r"--level(?:=|\s+)(?P<val>[\"']?[A-Za-z0-9_-]+[\"']?)", re.IGNORECASE)
_DEPTH_LEVEL_RE = re.compile(r"^(?:l|level[-_\s]?)?(?P<num>\d+)$", re.IGNORECASE)

_DOC_BASENAMES: frozenset[str] = frozenset({"readme.md", "llms.txt", "changelog.md"})
_CODE_EXTENSIONS: frozenset[str] = frozenset({".py", ".ts", ".js", ".rs", ".go"})
_CONFIG_EXTENSIONS: frozenset[str] = frozenset({".json", ".toml", ".yaml", ".yml"})
_CODE_PREFIXES: tuple[str, ...] = ("scripts/", "hooks/", "src/", "crates/", "packages/", "lib/")
_TEST_PREFIXES: tuple[str, ...] = ("tests/", "test/")
_DOC_PREFIXES: tuple[str, ...] = ("docs/", "pcp/")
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

_RETIRED_SHIFT_STATUSES: frozenset[str] = frozenset({"retired", "completed", "done"})
_FIX_COMMIT_RE = re.compile(r"^fix(?:\(([^)]+)\))?!?:")
_PR_NUM_RE = re.compile(r"#(\d+)")
_PULSE_GIT_TIMEOUT_S = 1.5
_PULSE_LOG_LIMIT = 8
_PULSE_MAX_MANIFEST_DEPTH = 2
_PULSE_MAX_SCAN_ENTRIES = 200
_PULSE_SKIP_DIRS: frozenset[str] = frozenset({".git", "__pycache__", "node_modules", ".venv", "venv", "archive"})

_IMPULSE_EDIT_TOOLS: frozenset[str] = frozenset({
    "edit_file",
    "write_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_to_file",
})
_IMPULSE_GH_PR_CREATE_RE = re.compile(r"\bgh\s+pr\s+create\b", re.IGNORECASE)
_IMPULSE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("time.sleep()", re.compile(r"\btime\.sleep\s*\(")),
    ("asyncio.sleep()", re.compile(r"\basyncio\.sleep\s*\(")),
    ("retry logic", re.compile(r"\b(?:retry_count|max_retries)\b|@retry\b")),
    ("fallback", re.compile(r"fallback", re.IGNORECASE)),
    ("workaround", re.compile(r"workaround", re.IGNORECASE)),
    ("band-aid", re.compile(r"band[-_\s]?aid", re.IGNORECASE)),
    ("feature flag disabled", re.compile(r"FEATURE_FLAG[^\n]*False")),
    ("enabled=False", re.compile(r"enabled\s*=\s*False\b")),
    ("broad exception swallow", re.compile(r"except\s+Exception\s*:\s*pass\b")),
)


def _load_topology(ws_root: Path | None) -> dict[str, Any]:
    """Load effective topology settings via `config_loader.resolve_topology`."""
    cwd_arg = str(ws_root) if ws_root is not None else None
    resolver = getattr(config_loader, "resolve_topology", None)
    raw: dict[str, Any] = {}
    raw_cfg_topo: dict[str, Any] = {}
    try:
        cfg = config_loader.load_config(cwd_arg)
        topo = cfg.get("topology") if isinstance(cfg, dict) else None
        if isinstance(topo, dict):
            raw_cfg_topo = topo
    except Exception:
        raw_cfg_topo = {}

    if callable(resolver):
        try:
            loaded = resolver(cwd=cwd_arg)
            if isinstance(loaded, dict):
                raw = loaded
        except Exception:
            raw = {}
    else:
        raw = dict(raw_cfg_topo)

    merged = dict(_DEFAULT_TOPOLOGY)
    merged["fanout_law"] = dict(_DEFAULT_TOPOLOGY["fanout_law"])
    merged["forbid_direct_code_edits_at"] = list(_DEFAULT_TOPOLOGY["forbid_direct_code_edits_at"])
    merged["allowed_coordinator_edit_globs"] = list(_DEFAULT_TOPOLOGY["allowed_coordinator_edit_globs"])

    if isinstance(raw_cfg_topo.get("fanout_law"), dict):
        for k, v in raw_cfg_topo["fanout_law"].items():
            key = str(k).strip().upper()
            if key == "L3" and isinstance(v, str) and v.strip():
                merged["fanout_law"][key] = v.strip()
    if isinstance(raw.get("fanout_law"), dict):
        for k, v in raw["fanout_law"].items():
            merged["fanout_law"][str(k).upper()] = str(v)
    if isinstance(raw.get("enforce_topology_hook"), bool):
        merged["enforce_topology_hook"] = raw["enforce_topology_hook"]
    if isinstance(raw.get("forbid_direct_code_edits_at"), list):
        merged["forbid_direct_code_edits_at"] = [
            _normalize_level(item) for item in raw["forbid_direct_code_edits_at"]
        ]
    if isinstance(raw.get("allowed_coordinator_edit_globs"), list):
        merged["allowed_coordinator_edit_globs"] = [
            str(g) for g in raw["allowed_coordinator_edit_globs"] if isinstance(g, str) and g.strip()
        ]
    for int_key in (
        "max_parallel_l1",
        "max_parallel_l2_per_l1",
        "max_workers_per_l2",
        "max_parallel_l3_per_l2",
        "max_subagents_per_l3",
        "l2_direct_edit_soft_limit",
    ):
        val = raw.get(int_key) if int_key in raw else raw_cfg_topo.get(int_key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 1:
            merged[int_key] = val
    mode_val = raw.get("l2_enforce_mode") if "l2_enforce_mode" in raw else raw_cfg_topo.get("l2_enforce_mode")
    if isinstance(mode_val, str):
        norm_mode = mode_val.strip().lower()
        if norm_mode in _VALID_L2_ENFORCE_MODES:
            merged["l2_enforce_mode"] = norm_mode
    return merged


def _normalize_level(raw: Any) -> str:
    """Normalize arbitrary level string to `L0`, `L1`, `L2`, `L3`, or `worker` (fail-closed to `L0`)."""
    text = str(raw or "").strip().lower()
    if text in ("l0", "level-0", "level_0", "level0", "level 0", "0"):
        return "L0"
    if text in ("l1", "level-1", "level_1", "level1", "level 1", "1"):
        return "L1"
    if text in ("l2", "level-2", "level_2", "level2", "level 2", "2"):
        return "L2"
    if text in ("l3", "level-3", "level_3", "level3", "level 3", "3"):
        return "L3"
    if text in ("worker", "swarm", "swarm_worker"):
        return "worker"
    return "L0"


def _resolve_workspace_root(payload: dict[str, Any]) -> Path | None:
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
    ws_paths = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else None
    try:
        resolved = pcp_engine.resolve_workspace_root(cwd, ws_paths)
        if resolved is not None:
            return Path(resolved)
    except Exception:
        pass
    if cwd and cwd.strip():
        return Path(cwd)
    return None


def _is_explicit_subagent_payload(payload: dict[str, Any]) -> bool:
    """Return True only when payload explicitly identifies a Mode B leaf subagent/worker."""
    for flag in ("isSubagent", "is_subagent", "isWorker", "is_worker", "subagent"):
        if payload.get(flag) is True:
            return True
    for key in ("callerType", "caller_type", "agentType", "agent_type"):
        val = str(payload.get(key) or "").strip().lower()
        if val in ("subagent", "worker", "swarm_worker"):
            return True
    return False


def resolve_caller_level(payload: dict[str, Any], ws_root: Path | None) -> str:
    """Resolve caller level from payload keys, environment, or PCP shift card."""
    for key in ("level", "pcpLevel", "shiftLevel"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return _normalize_level(val)

    for env_key in ("FRACTALPUS_LEVEL", "PCP_LEVEL"):
        val = os.environ.get(env_key)
        if val and val.strip():
            return _normalize_level(val)

    conv_id = str(payload.get("conversationId") or "").strip()
    art_dir = payload.get("artifactDirectoryPath")
    art_path = Path(art_dir) if isinstance(art_dir, str) and art_dir.strip() else None
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else (str(ws_root) if ws_root else None)
    ws_paths = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else None

    try:
        result = pcp_engine.resolve_shift_card(
            conversation_id=conv_id,
            artifact_dir=art_path,
            cwd=cwd,
            workspace_paths=ws_paths,
        )
        if isinstance(result, tuple):
            card = result[0] if len(result) > 0 else None
            source = str(result[1]) if len(result) > 1 else ""
        else:
            card = result
            source = ""
        if source != "interactive_default" and isinstance(card, dict) and card.get("level"):
            return _normalize_level(card.get("level"))
    except Exception:
        return "L0"

    # Mode B leaf subagent handling (ONLY when caller has no shift card of its own).
    # Fail closed to L0 for unknown top-level conversations and L0/L1/unknown parents.
    parent_cid = str(
        payload.get("parentConversationId") or payload.get("parent_conversation_id") or ""
    ).strip()
    if parent_cid:
        try:
            p_result = pcp_engine.resolve_shift_card(
                conversation_id=parent_cid,
                artifact_dir=None,
                cwd=cwd,
                workspace_paths=ws_paths,
            )
            if isinstance(p_result, tuple):
                p_card = p_result[0] if len(p_result) > 0 else None
                p_source = str(p_result[1]) if len(p_result) > 1 else ""
            else:
                p_card = p_result
                p_source = ""
            if p_source != "interactive_default" and isinstance(p_card, dict) and p_card.get("level"):
                parent_lvl = _normalize_level(p_card.get("level"))
                if parent_lvl in ("L2", "L3"):
                    return "worker"
        except Exception:
            return "L0"
        return "L0"

    if _is_explicit_subagent_payload(payload):
        return "worker"

    return "L0"


def _compile_glob(pattern: str) -> re.Pattern[str]:
    """Compile a POSIX glob supporting `**/`, `**`, `*`, and `?`."""
    norm = pattern.replace("\\", "/").strip()
    if norm.startswith("./"):
        norm = norm[2:]
    out: list[str] = ["^"]
    i = 0
    n = len(norm)
    while i < n:
        if norm[i : i + 3] == "**/":
            out.append("(?:.*/)?")
            i += 3
        elif norm[i : i + 2] == "**":
            out.append(".*")
            i += 2
        elif norm[i] == "*":
            out.append("[^/]*")
            i += 1
        elif norm[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(norm[i]))
            i += 1
    out.append("$")
    flags = re.IGNORECASE if os.name == "nt" else 0
    return re.compile("".join(out), flags)


def _resolve_target_path(path_str: str, ws_root: Path | None) -> Path | None:
    """Normalize separators and resolve `path_str` against `ws_root` when relative."""
    raw = path_str.replace("\\", "/").strip()
    if not raw:
        return None
    try:
        p = Path(raw)
        if p.is_absolute() or ws_root is None:
            return p.resolve(strict=False)
        return (ws_root / p).resolve(strict=False)
    except (OSError, ValueError):
        return None


def _path_is_within(child: Path, parent: Path) -> bool:
    """Return True if `child` equals or lies inside `parent` (separator-safe)."""
    try:
        c = os.path.normcase(os.path.normpath(str(child.resolve(strict=False))))
        p = os.path.normcase(os.path.normpath(str(parent.resolve(strict=False))))
    except (OSError, ValueError):
        return False
    p_prefix = p.rstrip("\\/") + os.sep
    return c == p or c.startswith(p_prefix)


def _resolve_allowed_coordinator_dirs(payload: dict[str, Any], ws_root: Path | None) -> list[Path]:
    """Dynamically resolve allowed coordinator runtime dirs (excluding `ws_root` and its ancestors)."""
    raw_dirs: list[str] = []
    cwd_arg = str(ws_root) if ws_root is not None else None
    resolver = getattr(config_loader, "resolve_paths", None)
    if callable(resolver):
        try:
            paths_cfg = resolver(cwd=cwd_arg)
            if isinstance(paths_cfg, dict):
                for key in ("ops_runtime_dir", "shifts_dir"):
                    val = paths_cfg.get(key)
                    if isinstance(val, str) and val.strip():
                        raw_dirs.append(val.strip())
        except Exception:
            pass

    art_dir = payload.get("artifactDirectoryPath")
    if isinstance(art_dir, str) and art_dir.strip():
        raw_dirs.append(art_dir.strip())

    allowed: list[Path] = []
    for raw in raw_dirs:
        resolved = _resolve_target_path(raw, ws_root)
        if resolved is None:
            continue
        if ws_root is not None and _path_is_within(ws_root, resolved):
            continue
        allowed.append(resolved)
    return allowed


def _candidate_paths(path_str: str, ws_root: Path | None) -> list[str]:
    """Build normalized POSIX candidate strings for glob matching (traversal-safe)."""
    raw = path_str.replace("\\", "/").strip()
    if not raw:
        return []
    abs_p = _resolve_target_path(raw, ws_root)
    if ws_root is not None and abs_p is not None:
        try:
            abs_root = ws_root.resolve(strict=False)
            rel = abs_p.relative_to(abs_root)
            return [rel.as_posix()]
        except ValueError:
            return [abs_p.as_posix()]
        except OSError:
            pass
    norm = posixpath.normpath(raw)
    if norm.startswith("./"):
        norm = norm[2:]
    return [norm] if norm and norm != "." else []


def is_allowed_coordinator_path(
    path_str: str,
    allowed_globs: list[str],
    ws_root: Path | None,
    *,
    allowed_dirs: list[Path] | None = None,
) -> bool:
    """Return True if `path_str` matches an allowed glob or runtime coordinator directory."""
    if allowed_dirs:
        target_path = _resolve_target_path(path_str, ws_root)
        if target_path is not None:
            for d in allowed_dirs:
                if _path_is_within(target_path, d):
                    return True
    candidates = _candidate_paths(path_str, ws_root)
    if not candidates:
        return False
    compiled = [_compile_glob(g) for g in allowed_globs]
    for pat in compiled:
        for cand in candidates:
            if pat.match(cand):
                return True
    return False


def _extract_tool_info(payload: dict[str, Any]) -> tuple[str | None, dict[str, Any], str]:
    """Return `(tool_name, tool_args, harness)` or `(None, {}, harness)` if PreInvocation."""
    if isinstance(payload.get("toolCall"), dict):
        tc = payload["toolCall"]
        name = tc.get("name")
        args = tc.get("args")
        return (str(name) if name is not None else "", args if isinstance(args, dict) else {}, "antigravity")

    if "tool_name" in payload or "tool" in payload:
        name = payload.get("tool_name") if "tool_name" in payload else payload.get("tool")
        tool_input = payload.get("tool_input")
        generic_input = payload.get("input")
        if isinstance(tool_input, dict) and tool_input:
            args = tool_input
        elif isinstance(generic_input, dict) and generic_input:
            args = generic_input
        elif isinstance(tool_input, dict):
            args = tool_input
        elif isinstance(generic_input, dict):
            args = generic_input
        else:
            args = {}
        return (str(name) if name is not None else "", args, "codex_or_generic")

    return (None, {}, "antigravity")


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


def _iter_bus_launch_level_values(cmd_text: str) -> list[str]:
    """Extract `--level` argument values from `org_bus.py` / `fractalpus bus` launch segments."""
    if not cmd_text:
        return []
    values: list[str] = []
    for seg in _CMD_SEGMENT_SPLIT_RE.split(cmd_text):
        stripped = seg.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(_NON_EXEC_PREFIXES):
            continue
        if not _ORG_BUS_CMD_RE.search(stripped):
            continue
        if not _BUS_LAUNCH_SUBCMD_RE.search(stripped):
            continue
        for match in _LEVEL_FLAG_RE.finditer(stripped):
            val = match.group("val").strip().strip("\"'")
            if val:
                values.append(val)
    return values


def _detect_forbidden_depth_launch(cmd_text: str) -> str | None:
    """Return offending level token when a command attempts to launch depth > L3 (L4+)."""
    for val in _iter_bus_launch_level_values(cmd_text):
        m = _DEPTH_LEVEL_RE.match(val)
        if m and int(m.group("num")) > 3:
            return val
    return None


def _detect_l3_launch(cmd_text: str) -> bool:
    """Return True when a command launches an L3 conversation via org_bus."""
    for val in _iter_bus_launch_level_values(cmd_text):
        m = _DEPTH_LEVEL_RE.match(val)
        if m and int(m.group("num")) == 3:
            return True
    return False


def _is_l3_delegation_call(tool_name: str, args: dict[str, Any]) -> tuple[bool, bool]:
    """Return `(is_delegation, is_verifier)` for an L2 tool call."""
    if _is_swarm_add(tool_name, args):
        label = " ".join(str(args.get(k) or "") for k in ("name", "Role", "role")).lower()
        return (True, "verif" in label or "skeptic" in label)
    if _is_invoke_subagent(tool_name):
        label = " ".join(str(args.get(k) or "") for k in ("Role", "role", "name")).lower()
        return (True, "verif" in label or "skeptic" in label)
    if _is_command_tool(tool_name):
        cmd_text = _extract_command_text(args)
        if _detect_l3_launch(cmd_text):
            low = cmd_text.lower()
            return (True, "verif" in low or "skeptic" in low)
    return (False, False)


def _is_strict_org_bus_law(law_val: str) -> bool:
    """Return True when `law_val` mandates `org_bus:` exclusively (no `swarm:` option)."""
    parts = [p.strip().lower() for p in str(law_val or "").split("|") if p.strip()]
    if not parts:
        return False
    return any(p.startswith("org_bus:") for p in parts) and not any(p.startswith("swarm:") for p in parts)


def _classify_concern_bucket(norm_path: str) -> str | None:
    """Deterministically map a normalized file path to `tests`, `docs`, `config`, or `code`."""
    p = norm_path.replace("\\", "/").strip().lstrip("./").lower()
    if not p:
        return None
    parts = [seg for seg in p.split("/") if seg]
    basename = parts[-1] if parts else p
    ext = posixpath.splitext(basename)[1]

    if (
        p.startswith(_TEST_PREFIXES)
        or any(seg in ("tests", "test") for seg in parts[:-1])
        or (basename.startswith("test_") and ext == ".py")
        or basename.endswith("_test.py")
    ):
        return "tests"
    if (
        p.startswith(_DOC_PREFIXES)
        or any(seg in ("docs", "pcp") for seg in parts[:-1])
        or basename in _DOC_BASENAMES
        or ext == ".md"
    ):
        return "docs"
    if ext in _CONFIG_EXTENSIONS:
        return "config"
    if (
        p.startswith(_CODE_PREFIXES)
        or any(seg in ("scripts", "hooks", "src", "crates", "packages", "lib") for seg in parts[:-1])
        or ext in _CODE_EXTENSIONS
    ):
        return "code"
    return None


def _default_l2_state() -> dict[str, Any]:
    return {
        "edited_files": [],
        "concern_buckets": [],
        "l3_delegations": 0,
        "verifier_spawned": False,
        "pending_nudge": False,
    }


def _l2_temp_state_path(payload: dict[str, Any]) -> Path:
    raw_cid = str(payload.get("conversationId") or "default").strip() or "default"
    safe_cid = _SAFE_CID_RE.sub("_", raw_cid)[:64] or "default"
    return Path(tempfile.gettempdir()) / f"fractalpus_topology_l2_{safe_cid}.json"


def _l2_state_path(payload: dict[str, Any]) -> Path:
    art_dir = payload.get("artifactDirectoryPath")
    if isinstance(art_dir, str) and art_dir.strip():
        return Path(art_dir.strip()) / "scratch" / ".topology_l2_state.json"
    return _l2_temp_state_path(payload)


def _normalize_l2_state(raw: dict[str, Any] | None) -> dict[str, Any]:
    state = _default_l2_state()
    if not isinstance(raw, dict):
        return state
    if isinstance(raw.get("edited_files"), list):
        state["edited_files"] = [str(x) for x in raw["edited_files"] if isinstance(x, str) and x]
    if isinstance(raw.get("concern_buckets"), list):
        state["concern_buckets"] = [str(x) for x in raw["concern_buckets"] if isinstance(x, str) and x]
    l3_del = raw.get("l3_delegations")
    if isinstance(l3_del, int) and not isinstance(l3_del, bool) and l3_del >= 0:
        state["l3_delegations"] = l3_del
    if isinstance(raw.get("verifier_spawned"), bool):
        state["verifier_spawned"] = raw["verifier_spawned"]
    if isinstance(raw.get("pending_nudge"), bool):
        state["pending_nudge"] = raw["pending_nudge"]
    return state


def _l2_state_freshness_key(state: dict[str, Any], mtime_ns: int) -> tuple[int, int, int, int, int]:
    """Rank L2 sidecar candidates so a fresher fallback beats a stale primary."""
    return (
        len(state.get("edited_files") or []),
        int(state.get("l3_delegations") or 0),
        1 if state.get("verifier_spawned") else 0,
        int(mtime_ns),
        1 if state.get("pending_nudge") else 0,
    )


def _load_l2_state(payload: dict[str, Any]) -> dict[str, Any]:
    primary = _l2_state_path(payload)
    candidates: list[Path] = [primary]
    temp_path = _l2_temp_state_path(payload)
    if temp_path != primary and str(payload.get("conversationId") or "").strip():
        candidates.append(temp_path)

    best_state: dict[str, Any] | None = None
    best_key: tuple[int, int, int, int, int] | None = None
    for cand in candidates:
        try:
            if not cand.is_file():
                continue
            raw = _read_json_dict_quiet(cand)
            if raw is None:
                continue
            mtime_ns = cand.stat().st_mtime_ns
        except OSError:
            continue
        norm = _normalize_l2_state(raw)
        key = _l2_state_freshness_key(norm, mtime_ns)
        if best_key is None or key > best_key:
            best_key = key
            best_state = norm

    return best_state if best_state is not None else _default_l2_state()


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".topo_l2_", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _save_l2_state(payload: dict[str, Any], state: dict[str, Any]) -> None:
    primary = _l2_state_path(payload)
    try:
        _atomic_write_json(primary, state)
        return
    except OSError:
        temp_path = _l2_temp_state_path(payload)
        if temp_path != primary:
            try:
                _atomic_write_json(temp_path, state)
            except OSError:
                pass


def _resolve_is_sniper(payload: dict[str, Any], ws_root: Path | None) -> bool:
    """Return True if payload or caller's shift card sets `\"sniper\": true`."""
    if payload.get("sniper") is True:
        return True
    if payload.get("sniper") is False:
        return False
    conv_id = str(payload.get("conversationId") or "").strip()
    art_dir = payload.get("artifactDirectoryPath")
    art_path = Path(art_dir) if isinstance(art_dir, str) and art_dir.strip() else None
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else (str(ws_root) if ws_root else None)
    ws_paths = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else None
    try:
        result = pcp_engine.resolve_shift_card(
            conversation_id=conv_id,
            artifact_dir=art_path,
            cwd=cwd,
            workspace_paths=ws_paths,
        )
        card = result[0] if isinstance(result, tuple) and result else result
        return isinstance(card, dict) and card.get("sniper") is True
    except Exception:
        return False


def _build_l4_block_message(bad_level: str) -> str:
    return (
        f"[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: Depth > L3 (L4+) is forbidden "
        f"(attempted `--level {bad_level}`). Maximum conversation depth is L3; "
        'use Mode B atomic subagents via `invoke_subagent` or `swarm{action:"add"}` inside L3.'
    )


def _build_l2_pre_invocation_reminder(topo: dict[str, Any]) -> str:
    max_l3 = topo.get("max_parallel_l3_per_l2", 4)
    max_sub = topo.get("max_subagents_per_l3", 4)
    soft = topo.get("l2_direct_edit_soft_limit", 2)
    return (
        "[FRACTAL-TOPOLOGY GUARD] L2->L3 Decomposition Contract:\n"
        f"- Sniper escape hatch: 1-file single-concern edit (< {soft} files) may stay direct at L2.\n"
        f'- Mode B (atomic subagents): >= {soft} files or >= 2 concerns -> `invoke_subagent` / `swarm{{action:"add"}}` (max {max_sub} per L3).\n'
        f"- Mode A (independent L3): >= 5 files or deep slices -> `fractalpus bus launch-one --level L3 ...` (max {max_l3} per L2). "
        "Mandatory read-only verifier separation (builder never grades own homework)."
    )


def _build_l2_pending_nudge(state: dict[str, Any], topo: dict[str, Any]) -> str:
    files = list(state.get("edited_files") or [])
    buckets = list(state.get("concern_buckets") or [])
    max_l3 = topo.get("max_parallel_l3_per_l2", 4)
    return (
        f"[FRACTAL-TOPOLOGY L2->L3 NUDGE] Direct L2 edits crossed threshold "
        f"(files={len(files)}: {', '.join(files[:5])}; concerns={', '.join(buckets) or 'none'}; l3_delegations=0).\n"
        f"Mode A (deep / >=5-file slice): fractalpus bus launch-one --level L3 "
        f"--role builder --auto-role-layer --slot <slot> --title \"<title>\" --epic <N> --issue <M> "
        f"--brief-file <brief.md> --output-dir <dir> (max {max_l3})\n"
        'Mode B (2-4 files / orthogonal concerns): `invoke_subagent` or `swarm{action:"add", '
        'workspace:"inherit", name:"l3-impl|l3-test|l3-docs|l3-verifier", ...}`\n'
        "Independent verifier rule: spawn a read-only `verifier` / `skeptic` subagent — the builder never grades its own homework."
    )


def _build_l2_strict_block_message(state: dict[str, Any], topo: dict[str, Any]) -> str:
    files = list(state.get("edited_files") or [])
    buckets = list(state.get("concern_buckets") or [])
    return (
        f"[FRACTAL-TOPOLOGY GUARD] STRICT L2->L3 BLOCK: Direct L2 edits crossed threshold "
        f"(files={len(files)}: {', '.join(files[:5])}; concerns={', '.join(buckets) or 'none'}; l3_delegations=0).\n"
        "Delegate at least one L3 / atomic subagent before continuing:\n"
        "  Mode A: fractalpus bus launch-one --level L3 --role builder --auto-role-layer ...\n"
        '  Mode B: `invoke_subagent` or `swarm{action:"add", workspace:"inherit", name:"l3-impl|l3-test|l3-verifier", ...}`\n'
        "Independent verifier rule: spawn a read-only `verifier` / `skeptic` subagent — the builder never grades its own homework."
    )


def _target_level_for(level: str, topo: dict[str, Any]) -> str:
    law = str(topo.get("fanout_law", {}).get(level, "")).strip()
    for part in law.split("|"):
        part = part.strip()
        if part.lower().startswith("org_bus:") and ":" in part:
            _, target = part.split(":", 1)
            target = target.strip().upper()
            if target in ("L1", "L2", "L3"):
                return target
    if level == "L0":
        return "L1"
    if level == "L1":
        return "L2"
    return "L3"


def build_guard_message(
    level: str,
    violation_kind: str,
    target: str,
    topo: dict[str, Any],
) -> str:
    """Build actionable `[FRACTAL-TOPOLOGY GUARD]` message for blocks and reminders."""
    next_level = _target_level_for(level, topo)
    law = str(topo.get("fanout_law", {}).get(level, f"org_bus:{next_level}"))
    max_l1 = topo.get("max_parallel_l1", 8)
    max_l2 = topo.get("max_parallel_l2_per_l1", 6)
    max_w = topo.get("max_workers_per_l2", 5)
    role_choices = (
        "chief_of_staff|researcher|architect|builder|coordinator|verifier|integrator|skeptic"
        if next_level == "L1"
        else "chief_of_staff|researcher|architect|builder|verifier|integrator|skeptic"
    )
    cmd = (
        f"fractalpus bus launch-one --level {next_level} "
        f"--role <{role_choices}> --auto-role-layer "
        f'--slot <slot> --title "<title>" --epic <N> --issue <M> --brief-file <brief.md> --output-dir <dir>'
    )
    gh_plan = (
        "GitHub Issues Law: Plan on GitHub Epics & Sub-Issues (`fractalpus board`) BEFORE spawning waves; "
        "bind every L1/L2 to a distinct `--epic <N> --issue <M>` + disjoint file boundary; "
        "sync status & receipts on claim (`in-progress`), PR open (`in-review`), and merge (`close`/SHA)."
    )
    why = (
        "Why: isolated context windows, zero context rot, independent /swarm boards, "
        f"and true massive L0 -> L1 -> L2 -> worker parallelism "
        f"(live fan-out budgets: max_parallel_l1={max_l1}, "
        f"max_parallel_l2_per_l1={max_l2}, max_workers_per_l2={max_w})."
    )
    if violation_kind == "reminder":
        return (
            f"[FRACTAL-TOPOLOGY GUARD] Active caller level is {level} (`{law}`). "
            f"Delegate code edits and worker fan-out to {next_level} via:\n"
            f"  {cmd}\n"
            f"{gh_plan}\n"
            f"{why}"
        )
    if violation_kind == "swarm_add":
        return (
            f'[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: {level} must not call flat `swarm{{action:"add"}}` '
            f"(effective law: `{law}`; unconditionally blocked at L0/L1). "
            f"Launch an independent {next_level} conversation instead:\n"
            f"  {cmd}\n"
            f"Non-`add` swarm actions (status, kill, model, models, title) remain allowed. "
            f"L2 owns intra-L2 `/swarm` worker boards.\n"
            f"{gh_plan}\n"
            f"{why}"
        )
    return (
        f"[FRACTAL-TOPOLOGY GUARD] {level} must not edit `{target}` directly (`{law}`). "
        f"Delegate implementation to {next_level} instead:\n"
        f"  {cmd}\n"
        f"{gh_plan}\n"
        f"{why}"
    )


def _read_json_dict_quiet(path: Path) -> dict[str, Any] | None:
    """Read a JSON object from `path` with UTF-8 BOM tolerance, returning None on failure."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _is_entry_retired(entry: dict[str, Any]) -> bool:
    """Return True if a shift card or manifest entry is retired, completed, done, or has a done sentinel."""
    status = str(entry.get("status") or "").strip().lower()
    if status in _RETIRED_SHIFT_STATUSES or bool(entry.get("retired_utc")) or entry.get("archived") is True:
        return True
    raw_sentinel = entry.get("done_sentinel")
    if isinstance(raw_sentinel, str) and raw_sentinel.strip():
        try:
            if Path(raw_sentinel.strip()).is_file():
                return True
        except OSError:
            pass
    return False


def _iter_bounded_manifests(root: Path, *, max_depth: int = _PULSE_MAX_MANIFEST_DEPTH) -> list[Path]:
    """Scan `root` up to `max_depth` directory levels for `manifest*.json` files (bounded I/O)."""
    if not root.is_dir():
        return []
    found: list[Path] = []
    scanned = 0
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack and scanned < _PULSE_MAX_SCAN_ENTRIES:
        cur_dir, depth = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                for ent in it:
                    scanned += 1
                    if scanned > _PULSE_MAX_SCAN_ENTRIES:
                        break
                    name_low = ent.name.lower()
                    try:
                        if ent.is_file(follow_symlinks=False):
                            if name_low.startswith("manifest") and name_low.endswith(".json"):
                                found.append(Path(ent.path))
                        elif depth < max_depth and ent.is_dir(follow_symlinks=False):
                            if name_low not in _PULSE_SKIP_DIRS:
                                stack.append((Path(ent.path), depth + 1))
                    except OSError:
                        continue
        except OSError:
            continue
    return found


def _count_active_shifts(
    ws_root: Path,
    *,
    cfg: dict[str, Any] | None = None,
    shifts_dir: Path | None = None,
) -> int:
    """Count distinct active shift cards and bounded active manifest entries (local FS only)."""
    paths_cfg: dict[str, Any] = {}
    resolver = getattr(config_loader, "resolve_paths", None)
    if callable(resolver):
        try:
            resolved = resolver(cwd=str(ws_root), cfg=cfg)
            if isinstance(resolved, dict):
                paths_cfg = resolved
        except Exception:
            paths_cfg = {}

    eff_shifts_dir: Path | None
    if shifts_dir is not None:
        eff_shifts_dir = Path(shifts_dir)
    else:
        raw_sd = paths_cfg.get("shifts_dir")
        eff_shifts_dir = _resolve_target_path(str(raw_sd), ws_root) if isinstance(raw_sd, str) and raw_sd.strip() else None

    eff_ops_dir: Path | None
    if shifts_dir is not None and cfg is None:
        eff_ops_dir = None
    else:
        raw_od = paths_cfg.get("ops_runtime_dir")
        eff_ops_dir = _resolve_target_path(str(raw_od), ws_root) if isinstance(raw_od, str) and raw_od.strip() else None

    active_ids: set[str] = set()

    if eff_shifts_dir is not None and eff_shifts_dir.is_dir():
        try:
            card_paths = sorted(eff_shifts_dir.glob("*.json"))
        except OSError:
            card_paths = []
        for card_path in card_paths[:_PULSE_MAX_SCAN_ENTRIES]:
            if not card_path.is_file():
                continue
            card = _read_json_dict_quiet(card_path)
            if card is None or _is_entry_retired(card):
                continue
            cid = str(card.get("conversation_id") or card_path.stem).strip()
            if cid:
                active_ids.add(cid)

    if eff_ops_dir is not None and eff_ops_dir.is_dir():
        for mpath in _iter_bounded_manifests(eff_ops_dir, max_depth=_PULSE_MAX_MANIFEST_DEPTH):
            manifest = _read_json_dict_quiet(mpath)
            if manifest is None:
                continue
            m_status = str(manifest.get("status") or "").strip().lower()
            if m_status in _RETIRED_SHIFT_STATUSES or bool(manifest.get("retired_utc")) or manifest.get("archived") is True:
                continue
            convs = manifest.get("conversations")
            if not isinstance(convs, list):
                continue
            for item in convs:
                if not isinstance(item, dict) or _is_entry_retired(item):
                    continue
                cid = str(item.get("conversation_id") or "").strip()
                if cid:
                    active_ids.add(cid)
                else:
                    slot = str(item.get("slot") or "").strip()
                    if slot:
                        active_ids.add(f"{mpath}:{slot}")

    return len(active_ids)


def _extract_commit_subject(raw_line: str) -> str:
    line = str(raw_line or "").strip()
    if "\x1f" in line:
        parts = line.split("\x1f", 2)
        if len(parts) >= 2:
            return parts[1].strip()
    return line


def _fetch_recent_commit_lines(ws_root: Path) -> list[str] | None:
    """Run at most one bounded local `git log` call (zero network / zero `gh`)."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(ws_root), "log", "-n", str(_PULSE_LOG_LIMIT), "--format=%H%x1f%s%x1f%P"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_PULSE_GIT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return [line for line in (proc.stdout or "").splitlines() if line.strip()]


def evaluate_portfolio_pulse(
    ws_root: Path,
    *,
    cfg: dict[str, Any] | None = None,
    shifts_dir: Path | None = None,
    commits: list[str] | None = None,
    streak_threshold: int = 3,
) -> dict[str, Any]:
    """Classify consecutive leading `fix(...)` commits with merge-train awareness (offline-only)."""
    root = Path(ws_root)
    threshold = max(1, int(streak_threshold))
    raw_lines = commits if commits is not None else _fetch_recent_commit_lines(root)
    if not raw_lines:
        return {
            "state": "quiet",
            "message": "",
            "streak": 0,
            "active_shifts": 0,
            "distinct_scopes": 0,
            "distinct_prs": 0,
            "repeated_scopes": [],
            "repeated_prs": [],
            "reason": "no_commits" if commits is not None else "git_unavailable",
        }

    fix_commits: list[dict[str, Any]] = []
    for raw_line in raw_lines:
        subj = _extract_commit_subject(raw_line)
        if not subj:
            break
        m = _FIX_COMMIT_RE.match(subj)
        if not m:
            break
        scope = (m.group(1) or "").strip().lower()
        prs = sorted(set(_PR_NUM_RE.findall(subj)))
        fix_commits.append({"subject": subj, "scope": scope, "prs": prs})

    streak = len(fix_commits)
    if streak < threshold:
        return {
            "state": "quiet",
            "message": "",
            "streak": streak,
            "active_shifts": 0,
            "distinct_scopes": 0,
            "distinct_prs": 0,
            "repeated_scopes": [],
            "repeated_prs": [],
            "reason": "below_threshold",
        }

    active_shifts = _count_active_shifts(root, cfg=cfg, shifts_dir=shifts_dir)
    scope_counts: dict[str, int] = {}
    pr_commit_counts: dict[str, int] = {}
    scoped_count = 0
    pr_commit_total = 0

    for fc in fix_commits:
        scope = fc["scope"]
        if scope:
            scoped_count += 1
            scope_counts[scope] = scope_counts.get(scope, 0) + 1
        if fc["prs"]:
            pr_commit_total += 1
            for pr in fc["prs"]:
                pr_commit_counts[pr] = pr_commit_counts.get(pr, 0) + 1

    repeated_scopes = sorted(s for s, c in scope_counts.items() if c > 1)
    repeated_prs = sorted(p for p, c in pr_commit_counts.items() if c > 1)
    distinct_scopes = len(scope_counts)
    distinct_prs = len(pr_commit_counts)

    is_disambiguated = (not repeated_scopes) and (not repeated_prs) and (
        (distinct_prs >= threshold and pr_commit_total == streak)
        or (distinct_scopes >= threshold and scoped_count == streak)
    )

    if active_shifts >= 2 and is_disambiguated:
        msg = (
            f"[PORTFOLIO PULSE: merge-train active "
            f"(active_shifts={active_shifts}, streak={streak} distinct fixes)]"
        )
        return {
            "state": "merge_train_suppressed",
            "message": msg,
            "streak": streak,
            "active_shifts": active_shifts,
            "distinct_scopes": distinct_scopes,
            "distinct_prs": distinct_prs,
            "repeated_scopes": [],
            "repeated_prs": [],
            "reason": "merge_train_distinct_fixes",
        }

    reasons: list[str] = []
    if repeated_scopes:
        reasons.append(f"repeated_scope={','.join(repeated_scopes)}")
    if repeated_prs:
        reasons.append(f"repeated_pr={','.join('#' + p for p in repeated_prs)}")
    if not is_disambiguated and not repeated_scopes and not repeated_prs:
        reasons.append("unscoped_without_distinct_prs")
    if active_shifts < 2:
        reasons.append(f"active_shifts={active_shifts}<2")
    reason_str = ";".join(reasons) if reasons else "consecutive_fixes"
    msg = (
        f"[PORTFOLIO PULSE WARNING] {streak} consecutive fix commits detected "
        f"(active_shifts={active_shifts}, {reason_str}). "
        "Stop and diagnose the root cause instead of stacking band-aid fixes."
    )
    return {
        "state": "thrashing_warning",
        "message": msg,
        "streak": streak,
        "active_shifts": active_shifts,
        "distinct_scopes": distinct_scopes,
        "distinct_prs": distinct_prs,
        "repeated_scopes": repeated_scopes,
        "repeated_prs": repeated_prs,
        "reason": reason_str,
    }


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
    return "\n".join(parts)


def _format_impulse_gate(reason: str) -> str:
    return (
        f"[IMPULSE-GATE — CURE THE SOURCE] Trigger: {reason}\n"
        "1) Original end-user outcome?\n"
        "2) First upstream causal failure observed?\n"
        "3) Does this diff cure the source or tape a band-aid / temporarily disable replaced code?"
    )


def evaluate_impulse_gate(tool_name: str, tool_input: dict[str, Any]) -> str:
    """Return a non-deadlocking 3-line Cure-the-Source self-audit when an impulse pattern fires."""
    if not isinstance(tool_input, dict):
        return ""
    norm = str(tool_name or "").strip()
    if norm == "run_command":
        for key in ("CommandLine", "command", "cmd"):
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                if _IMPULSE_GH_PR_CREATE_RE.search(val):
                    return _format_impulse_gate("gh pr create")
                return ""
        return ""
    if norm in _IMPULSE_EDIT_TOOLS:
        written = _extract_written_text(norm, tool_input)
        if not written:
            return ""
        for label, pat in _IMPULSE_PATTERNS:
            if pat.search(written):
                return _format_impulse_gate(label)
    return ""


def _allow_response(harness: str) -> dict[str, Any]:
    return {"decision": "allow"} if harness == "antigravity" else {}


def _deny_response(reason: str, harness: str) -> dict[str, Any]:
    if harness == "antigravity":
        return {"decision": "deny", "reason": reason}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def handle_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Route `PreToolUse` and `PreInvocation` hook payloads."""
    ws_root = _resolve_workspace_root(payload)
    topo = _load_topology(ws_root)
    tool_name, args, harness = _extract_tool_info(payload)

    if not topo.get("enforce_topology_hook", True):
        return _allow_response(harness) if tool_name is not None else {}

    level = resolve_caller_level(payload, ws_root)
    forbid_edit_levels = set(topo.get("forbid_direct_code_edits_at") or [])
    fanout_law = topo.get("fanout_law") or {}
    law_val = str(fanout_law.get(level, "")).strip().lower()

    if tool_name is not None:
        if _is_command_tool(tool_name):
            cmd_text = _extract_command_text(args)
            blocked_lvl = _detect_forbidden_depth_launch(cmd_text)
            if blocked_lvl is not None:
                return _deny_response(_build_l4_block_message(blocked_lvl), harness)

        if tool_name.strip().lower() in _DIRECT_EDIT_TOOLS_LOWER and level in forbid_edit_levels:
            allowed_globs = list(topo.get("allowed_coordinator_edit_globs") or [])
            allowed_dirs = _resolve_allowed_coordinator_dirs(payload, ws_root)
            targets = _extract_target_paths(tool_name, args)
            if not targets:
                msg = build_guard_message(
                    level,
                    "direct_edit",
                    f"{tool_name} (missing target path)",
                    topo,
                )
                return _deny_response(msg, harness)
            for target in targets:
                if not is_allowed_coordinator_path(
                    target,
                    allowed_globs,
                    ws_root,
                    allowed_dirs=allowed_dirs,
                ):
                    msg = build_guard_message(level, "direct_edit", target, topo)
                    return _deny_response(msg, harness)
            return _allow_response(harness)

        if _is_swarm_add(tool_name, args) and (
            level in _HARD_BLOCK_SWARM_ADD_LEVELS or _is_strict_org_bus_law(law_val)
        ):
            msg = build_guard_message(level, "swarm_add", "swarm:add", topo)
            return _deny_response(msg, harness)

        if level == "L2" and topo.get("l2_enforce_mode", "nudge") != "off":
            is_del, is_verif = _is_l3_delegation_call(tool_name, args)
            if is_del:
                state = _load_l2_state(payload)
                state["l3_delegations"] = int(state.get("l3_delegations") or 0) + 1
                state["pending_nudge"] = False
                if is_verif:
                    state["verifier_spawned"] = True
                _save_l2_state(payload, state)
            elif tool_name.strip().lower() in _DIRECT_EDIT_TOOLS_LOWER:
                targets = _extract_target_paths(tool_name, args)
                if targets:
                    allowed_globs = list(topo.get("allowed_coordinator_edit_globs") or [])
                    allowed_dirs = _resolve_allowed_coordinator_dirs(payload, ws_root)
                    tracked_any = False
                    state = _load_l2_state(payload)
                    edited_files = list(state.get("edited_files") or [])
                    concern_buckets = list(state.get("concern_buckets") or [])
                    for target in targets:
                        if is_allowed_coordinator_path(
                            target,
                            allowed_globs,
                            ws_root,
                            allowed_dirs=allowed_dirs,
                        ):
                            continue
                        cands = _candidate_paths(target, ws_root)
                        norm_target = cands[0] if cands else target.replace("\\", "/").strip()
                        if not norm_target:
                            continue
                        tracked_any = True
                        if norm_target not in edited_files:
                            edited_files.append(norm_target)
                        bucket = _classify_concern_bucket(norm_target)
                        if bucket and bucket not in concern_buckets:
                            concern_buckets.append(bucket)
                    if tracked_any:
                        state["edited_files"] = edited_files
                        state["concern_buckets"] = concern_buckets
                        soft_limit = int(topo.get("l2_direct_edit_soft_limit", 2))
                        l2_mode = str(topo.get("l2_enforce_mode", "nudge")).lower()
                        crossed = (
                            len(edited_files) >= soft_limit or len(concern_buckets) >= 2
                        ) and int(state.get("l3_delegations") or 0) == 0
                        if crossed:
                            is_sniper = len(edited_files) <= 2 and _resolve_is_sniper(payload, ws_root)
                            if not is_sniper:
                                if l2_mode == "strict":
                                    _save_l2_state(payload, state)
                                    return _deny_response(_build_l2_strict_block_message(state, topo), harness)
                                if l2_mode == "nudge":
                                    state["pending_nudge"] = True
                        _save_l2_state(payload, state)

        impulse_msg = evaluate_impulse_gate(tool_name, args)
        if impulse_msg:
            return {
                "injectSteps": [{"systemMessage": {"systemMessage": impulse_msg}}],
                "terminationBehavior": "",
            }

        return _allow_response(harness)

    # PreInvocation mode
    inv_num = int(payload.get("invocationNum") or 0)
    if (level in forbid_edit_levels or _is_strict_org_bus_law(law_val)) and inv_num == 0:
        msg = build_guard_message(level, "reminder", level, topo)
        if ws_root is not None:
            pulse = evaluate_portfolio_pulse(ws_root)
            pulse_msg = str(pulse.get("message") or "").strip()
            if pulse_msg:
                msg = f"{msg}\n{pulse_msg}"
        return {
            "injectSteps": [{"systemMessage": {"systemMessage": msg}}],
            "terminationBehavior": "",
        }

    if level == "L2" and topo.get("l2_enforce_mode", "nudge") != "off":
        state = _load_l2_state(payload)
        if state.get("pending_nudge"):
            nudge_msg = _build_l2_pending_nudge(state, topo)
            state["pending_nudge"] = False
            _save_l2_state(payload, state)
            if inv_num == 0:
                nudge_msg = f"{_build_l2_pre_invocation_reminder(topo)}\n{nudge_msg}"
            return {
                "injectSteps": [{"systemMessage": {"systemMessage": nudge_msg}}],
                "terminationBehavior": "",
            }
        if inv_num == 0:
            return {
                "injectSteps": [{"systemMessage": {"systemMessage": _build_l2_pre_invocation_reminder(topo)}}],
                "terminationBehavior": "",
            }

    return {}


def _run_self_test() -> int:
    with tempfile.TemporaryDirectory() as td:
        repo = Path(td) / "demo_repo"
        repo.mkdir(parents=True)
        cwd = str(repo)

        # 1. L0 direct edit src/app.py -> deny + [FRACTAL-TOPOLOGY GUARD] + launch-one --level L1
        r1 = handle_payload({
            "cwd": cwd,
            "level": "L0",
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "app.py")}},
        })
        assert r1.get("decision") == "deny", r1
        assert "[FRACTAL-TOPOLOGY GUARD]" in r1["reason"], r1
        assert "fractalpus bus launch-one --level L1" in r1["reason"], r1
        assert "python -B scripts/org_bus.py" not in r1["reason"], r1

        # 2. L1 direct edit crates/core/lib.rs -> deny + launch-one --level L2
        r2 = handle_payload({
            "cwd": cwd,
            "level": "L1",
            "toolCall": {"name": "write_file", "args": {"Path": str(repo / "crates" / "core" / "lib.rs")}},
        })
        assert r2.get("decision") == "deny", r2
        assert "fractalpus bus launch-one --level L2" in r2["reason"], r2
        assert "python -B scripts/org_bus.py" not in r2["reason"], r2

        # 3. L0 flat swarm add -> deny + launch-one --level L1
        r3 = handle_payload({
            "cwd": cwd,
            "level": "L0",
            "toolCall": {"name": "swarm", "args": {"action": "add", "name": "helper"}},
        })
        assert r3.get("decision") == "deny", r3
        assert "fractalpus bus launch-one --level L1" in r3["reason"], r3
        assert "python -B scripts/org_bus.py" not in r3["reason"], r3

        # 4. L1 flat swarm add -> deny + launch-one --level L2
        r4 = handle_payload({
            "cwd": cwd,
            "level": "L1",
            "toolCall": {"name": "swarm", "args": {"action": "add", "name": "helper"}},
        })
        assert r4.get("decision") == "deny", r4
        assert "fractalpus bus launch-one --level L2" in r4["reason"], r4
        assert "python -B scripts/org_bus.py" not in r4["reason"], r4

        # 5. L0/L1 allowed metadata paths -> allow
        for rel in (
            ".ops/CURRENT.md",
            "dir/SHIFT_HANDOFF.md",
            "dir/deliverable.md",
            "dir/DONE.json",
            "dir/task_brief.md",
        ):
            for lvl in ("L0", "L1"):
                ra = handle_payload({
                    "cwd": cwd,
                    "level": lvl,
                    "toolCall": {"name": "edit_file", "args": {"Path": str(repo / rel)}},
                })
                assert ra.get("decision") == "allow", f"{lvl} {rel}: {ra}"

        # 6. L1 swarm status -> allow
        r6 = handle_payload({
            "cwd": cwd,
            "level": "L1",
            "toolCall": {"name": "swarm", "args": {"action": "status"}},
        })
        assert r6.get("decision") == "allow", r6

        # 7. L2 and worker direct edit src/app.py and swarm add -> allow
        for lvl in ("L2", "worker"):
            re_ok = handle_payload({
                "cwd": cwd,
                "level": lvl,
                "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "app.py")}},
            })
            rs_ok = handle_payload({
                "cwd": cwd,
                "level": lvl,
                "toolCall": {"name": "swarm", "args": {"action": "add", "name": "w1"}},
            })
            assert re_ok.get("decision") == "allow", f"{lvl} edit: {re_ok}"
            assert rs_ok.get("decision") == "allow", f"{lvl} swarm: {rs_ok}"

        # 8. enforce_topology_hook: false via temp repo .ops/fractalpus.json -> allow
        ops_dir = repo / ".ops"
        ops_dir.mkdir(parents=True, exist_ok=True)
        (ops_dir / "fractalpus.json").write_text(
            json.dumps({"topology": {"enforce_topology_hook": False}}),
            encoding="utf-8",
        )
        r8 = handle_payload({
            "cwd": cwd,
            "level": "L0",
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "app.py")}},
        })
        assert r8.get("decision") == "allow", r8
        (ops_dir / "fractalpus.json").unlink()

        # 9. PreInvocation turn start (invocationNum=0) for L0/L1/L2 injects; invocationNum=1 or L3/worker -> {}
        for lvl in ("L0", "L1"):
            r9 = handle_payload({"cwd": cwd, "level": lvl, "invocationNum": 0})
            msg9 = r9["injectSteps"][0]["systemMessage"]["systemMessage"]
            assert "[FRACTAL-TOPOLOGY GUARD]" in msg9, r9
            assert "fractalpus board" in msg9 and "Epics & Sub-Issues" in msg9, msg9
            assert "python -B scripts/org_bus.py" not in msg9, msg9
            assert handle_payload({"cwd": cwd, "level": lvl, "invocationNum": 1}) == {}
        l2_rem_art = Path(td) / "art_l2_rem"
        r9_l2 = handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(l2_rem_art),
            "invocationNum": 0,
        })
        msg9_l2 = r9_l2["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "[FRACTAL-TOPOLOGY GUARD]" in msg9_l2 and "L2->L3" in msg9_l2, r9_l2
        assert "Mode A" in msg9_l2 and "Mode B" in msg9_l2 and "verifier" in msg9_l2.lower(), msg9_l2
        assert "fractalpus bus launch-one --level L3" in msg9_l2, msg9_l2
        assert "python -B scripts/org_bus.py" not in msg9_l2, msg9_l2
        assert handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(l2_rem_art),
            "invocationNum": 1,
        }) == {}
        for lvl in ("L3", "worker"):
            assert handle_payload({"cwd": cwd, "level": lvl, "invocationNum": 0}) == {}

        # 10. Codex tool_name / tool_input payload format -> hookSpecificOutput.permissionDecision == "deny"
        r10 = handle_payload({
            "cwd": cwd,
            "level": "L0",
            "tool_name": "Edit",
            "tool_input": {"file_path": str(repo / "src" / "app.py")},
        })
        assert r10.get("hookSpecificOutput", {}).get("permissionDecision") == "deny", r10

        # 11. Hard-block L0/L1 swarm add even when fanout_law is overridden to swarm:worker
        ops_dir.mkdir(parents=True, exist_ok=True)
        (ops_dir / "fractalpus.json").write_text(
            json.dumps({"topology": {"fanout_law": {"L0": "swarm:worker", "L1": "swarm:worker"}}}),
            encoding="utf-8",
        )
        for lvl, expected in (("L0", "L1"), ("L1", "L2")):
            r11 = handle_payload({
                "cwd": cwd,
                "level": lvl,
                "toolCall": {"name": "swarm", "args": {"action": "add", "name": "bypass-attempt"}},
            })
            assert r11.get("decision") == "deny", f"{lvl} override bypass: {r11}"
            assert f"fractalpus bus launch-one --level {expected} --role <" in r11["reason"], r11
            assert "--auto-role-layer" in r11["reason"], r11
            assert "python -B scripts/org_bus.py" not in r11["reason"], r11
        (ops_dir / "fractalpus.json").unlink()

        # 12. Portfolio pulse (offline merge-train awareness & anti-neutering)
        shifts_dir = Path(td) / "shifts"
        shifts_dir.mkdir()
        done_file = Path(td) / "sentinel.done"
        done_file.write_text("{}", encoding="utf-8")
        (shifts_dir / "a.json").write_text(json.dumps({"conversation_id": "cid-a", "status": "active"}), encoding="utf-8")
        (shifts_dir / "b.json").write_text(json.dumps({"conversation_id": "cid-b", "status": "active"}), encoding="utf-8")
        (shifts_dir / "retired.json").write_text(json.dumps({"conversation_id": "cid-r", "status": "retired"}), encoding="utf-8")
        (shifts_dir / "retired_utc.json").write_text(json.dumps({"conversation_id": "cid-ru", "status": "active", "retired_utc": "2026-12-18T00:00:00Z"}), encoding="utf-8")
        (shifts_dir / "archived.json").write_text(json.dumps({"conversation_id": "cid-arch", "status": "active", "archived": True}), encoding="utf-8")
        (shifts_dir / "archive").mkdir()
        (shifts_dir / "archive" / "nested.json").write_text(json.dumps({"conversation_id": "cid-nested", "status": "active"}), encoding="utf-8")
        (shifts_dir / "done.json").write_text(json.dumps({"conversation_id": "cid-d", "status": "active", "done_sentinel": str(done_file)}), encoding="utf-8")
        (shifts_dir / "bad.json").write_text("{corrupt", encoding="utf-8")

        p_quiet = evaluate_portfolio_pulse(
            repo,
            shifts_dir=shifts_dir,
            commits=["fix(a): one (#1)", "fix(b): two (#2)", "feat(c): break streak (#3)"],
        )
        assert p_quiet["state"] == "quiet" and p_quiet["message"] == "", p_quiet

        p_train_pr = evaluate_portfolio_pulse(
            repo,
            shifts_dir=shifts_dir,
            commits=["fix(a): one (#1)", "fix(b): two (#2)", "fix(c): three (#3)"],
        )
        assert p_train_pr["state"] == "merge_train_suppressed", p_train_pr
        assert "merge-train active (active_shifts=2, streak=3 distinct fixes)" in p_train_pr["message"], p_train_pr

        p_train_scope = evaluate_portfolio_pulse(
            repo,
            shifts_dir=shifts_dir,
            commits=["fix(hooks): one", "fix(bus): two", "fix(cli): three"],
        )
        assert p_train_scope["state"] == "merge_train_suppressed", p_train_scope

        p_rep_scope = evaluate_portfolio_pulse(
            repo,
            shifts_dir=shifts_dir,
            commits=["fix(hooks): one (#1)", "fix(hooks): two (#2)", "fix(bus): three (#3)"],
        )
        assert p_rep_scope["state"] == "thrashing_warning" and "[PORTFOLIO PULSE WARNING]" in p_rep_scope["message"], p_rep_scope

        p_rep_pr = evaluate_portfolio_pulse(
            repo,
            shifts_dir=shifts_dir,
            commits=["fix(a): one (#7)", "fix(b): two (#7)", "fix(c): three (#9)"],
        )
        assert p_rep_pr["state"] == "thrashing_warning" and "repeated_pr=#7" in p_rep_pr["reason"], p_rep_pr

        p_unscoped = evaluate_portfolio_pulse(
            repo,
            shifts_dir=shifts_dir,
            commits=["fix: one", "fix: two", "fix: three"],
        )
        assert p_unscoped["state"] == "thrashing_warning", p_unscoped

        solo_shifts = Path(td) / "solo_shifts"
        solo_shifts.mkdir()
        (solo_shifts / "only.json").write_text(json.dumps({"conversation_id": "cid-only", "status": "active"}), encoding="utf-8")
        p_solo = evaluate_portfolio_pulse(
            repo,
            shifts_dir=solo_shifts,
            commits=["fix(a): one (#1)", "fix(b): two (#2)", "fix(c): three (#3)"],
        )
        assert p_solo["state"] == "thrashing_warning" and "active_shifts=1<2" in p_solo["reason"], p_solo

        # Bounded manifest scan (depth <= 2) with deduplication & archive exclusion
        ops_rt = Path(td) / "ops_rt"
        (ops_rt / "wave1").mkdir(parents=True)
        (ops_rt / "wave1" / "manifest_l1.json").write_text(
            json.dumps({"status": "active", "conversations": [{"conversation_id": "cid-a", "slot": "a"}, {"conversation_id": "cid-m", "slot": "m"}]}),
            encoding="utf-8",
        )
        (ops_rt / "wave1" / "manifest_archived.json").write_text(
            json.dumps({"status": "active", "archived": True, "conversations": [{"conversation_id": "cid-m-arch", "slot": "ma"}]}),
            encoding="utf-8",
        )
        (ops_rt / "archive").mkdir()
        (ops_rt / "archive" / "manifest_old.json").write_text(
            json.dumps({"status": "active", "conversations": [{"conversation_id": "cid-m-old", "slot": "mo"}]}),
            encoding="utf-8",
        )
        assert _count_active_shifts(
            repo,
            cfg={"paths": {"shifts_dir": str(solo_shifts), "ops_runtime_dir": str(ops_rt)}},
        ) == 3

        # Fail-open on non-git repo
        assert evaluate_portfolio_pulse(repo, shifts_dir=shifts_dir)["state"] == "quiet"

        # 13. Impulse-Gate (advisory, non-deadlocking, hard-blocks take precedence)
        for tname, targs in (
            ("edit_file", {"Path": str(repo / "src" / "a.py"), "Target": "x = 1", "Replacement": "time.sleep(0.5)"}),
            ("edit_file", {"Path": str(repo / "src" / "a.py"), "Edits": [{"Target": "a", "Replacement": "await asyncio.sleep(1)"}]}),
            ("write_file", {"Path": str(repo / "src" / "a.py"), "Content": "max_retries = 3"}),
            ("write_to_file", {"TargetFile": str(repo / "src" / "a.py"), "CodeContent": "# workaround"}),
            ("replace_file_content", {"TargetFile": str(repo / "src" / "a.py"), "ReplacementContent": "use_fallback = True"}),
            ("multi_replace_file_content", {"TargetFile": str(repo / "src" / "a.py"), "ReplacementChunks": [{"ReplacementContent": "except Exception:\n    pass"}]}),
            ("write_file", {"Path": str(repo / "src" / "a.py"), "Content": "FEATURE_FLAG_V2 = False"}),
            ("write_file", {"Path": str(repo / "src" / "a.py"), "Content": "enabled = False"}),
            ("write_file", {"Path": str(repo / "src" / "a.py"), "Content": "# quick band-aid"}),
            ("run_command", {"CommandLine": "gh pr create --title test"}),
        ):
            ig = evaluate_impulse_gate(tname, targs)
            assert "[IMPULSE-GATE — CURE THE SOURCE]" in ig, (tname, targs, ig)
            assert "1) Original end-user outcome?" in ig and "3) Does this diff cure the source" in ig, ig

        # Removing a workaround in Target does NOT trigger
        assert evaluate_impulse_gate(
            "edit_file",
            {"Path": str(repo / "src" / "a.py"), "Target": "time.sleep(5)  # workaround", "Replacement": "return real_result()"},
        ) == ""

        # L0 hard-block takes precedence over Impulse-Gate
        r13_block = handle_payload({
            "cwd": cwd,
            "level": "L0",
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "a.py"), "Replacement": "time.sleep(1)"}},
        })
        assert r13_block.get("decision") == "deny", r13_block

        # L2 impulse edit -> advisory injectSteps with terminationBehavior == ""
        imp_art = Path(td) / "art_l2_imp"
        r13_adv = handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(imp_art),
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "a.py"), "Replacement": "time.sleep(1)"}},
        })
        assert r13_adv.get("terminationBehavior") == "" and "injectSteps" in r13_adv, r13_adv
        assert "[IMPULSE-GATE — CURE THE SOURCE]" in r13_adv["injectSteps"][0]["systemMessage"]["systemMessage"], r13_adv

        # L2 healthy edit stays allow (Codex stays {})
        assert handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(imp_art),
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "a.py"), "Replacement": "return 42"}},
        }) == {"decision": "allow"}
        assert handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(imp_art),
            "tool_name": "edit_file",
            "tool_input": {"Path": str(repo / "src" / "a.py"), "Replacement": "return 42"},
        }) == {}

        # 14. L3 normalization & permissions
        for raw_l3 in ("L3", "l3", "level-3", "level_3", "level3", "level 3", "3"):
            assert _normalize_level(raw_l3) == "L3", raw_l3
            assert handle_payload({
                "cwd": cwd,
                "level": raw_l3,
                "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "x.py")}},
            }) == {"decision": "allow"}
            assert handle_payload({
                "cwd": cwd,
                "level": raw_l3,
                "toolCall": {"name": "swarm", "args": {"action": "add", "name": "sub-1"}},
            }) == {"decision": "allow"}
            assert handle_payload({
                "cwd": cwd,
                "level": raw_l3,
                "toolCall": {"name": "invoke_subagent", "args": {"Role": "Verifier"}},
            }) == {"decision": "allow"}

        # 15. L2->L3 sidecar tracker (nudge, delegation unlock, sniper hatch, strict mode)
        nudge_art = Path(td) / "art_l2_nudge"
        assert handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(nudge_art),
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "scripts" / "a.py")}},
        }) == {"decision": "allow"}
        assert handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(nudge_art),
            "invocationNum": 1,
        }) == {}
        # Second file crosses soft_limit=2 -> allowed in nudge mode, sets pending_nudge
        assert handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(nudge_art),
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "tests" / "test_a.py")}},
        }) == {"decision": "allow"}
        nudge_state = _load_l2_state({"artifactDirectoryPath": str(nudge_art)})
        assert nudge_state["pending_nudge"] is True
        assert sorted(nudge_state["concern_buckets"]) == ["code", "tests"], nudge_state
        nudge_out = handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(nudge_art),
            "invocationNum": 2,
        })
        nudge_msg = nudge_out["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "[FRACTAL-TOPOLOGY L2->L3 NUDGE]" in nudge_msg, nudge_msg
        assert "fractalpus bus launch-one --level L3" in nudge_msg and "invoke_subagent" in nudge_msg, nudge_msg
        assert "python -B scripts/org_bus.py" not in nudge_msg, nudge_msg
        assert _load_l2_state({"artifactDirectoryPath": str(nudge_art)})["pending_nudge"] is False
        assert handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(nudge_art),
            "invocationNum": 3,
        }) == {}

        # Delegation via org_bus launch-one --level L3 unlocks & verifier flag recorded
        handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(nudge_art),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "python -B scripts/org_bus.py launch-one --level L3 --role verifier"}},
        })
        post_del = _load_l2_state({"artifactDirectoryPath": str(nudge_art)})
        assert post_del["l3_delegations"] == 1 and post_del["verifier_spawned"] is True, post_del

        # Sniper escape hatch allows 2 files without nudge
        sniper_art = Path(td) / "art_l2_sniper"
        for fname in ("scripts/s1.py", "scripts/s2.py"):
            assert handle_payload({
                "cwd": cwd,
                "level": "L2",
                "sniper": True,
                "artifactDirectoryPath": str(sniper_art),
                "toolCall": {"name": "edit_file", "args": {"Path": str(repo / fname)}},
            }) == {"decision": "allow"}
        assert _load_l2_state({"artifactDirectoryPath": str(sniper_art)})["pending_nudge"] is False

        # Strict mode blocks crossing edit until delegation
        strict_art = Path(td) / "art_l2_strict"
        ops_dir.mkdir(parents=True, exist_ok=True)
        (ops_dir / "fractalpus.json").write_text(
            json.dumps({"topology": {"l2_enforce_mode": "strict"}}),
            encoding="utf-8",
        )
        assert handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(strict_art),
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "scripts" / "x.py")}},
        }) == {"decision": "allow"}
        strict_deny = handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(strict_art),
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "scripts" / "y.py")}},
        })
        assert strict_deny.get("decision") == "deny", strict_deny
        assert "[FRACTAL-TOPOLOGY GUARD] STRICT L2->L3 BLOCK" in strict_deny["reason"], strict_deny
        assert "fractalpus bus launch-one --level L3" in strict_deny["reason"], strict_deny
        assert "python -B scripts/org_bus.py" not in strict_deny["reason"], strict_deny
        assert handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(strict_art),
            "toolCall": {"name": "invoke_subagent", "args": {"Role": "l3-impl"}},
        }) == {"decision": "allow"}
        assert handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(strict_art),
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "scripts" / "y.py")}},
        }) == {"decision": "allow"}
        (ops_dir / "fractalpus.json").unlink()

        # 16. Hard-block L4+ launches at ANY level
        for lvl in ("L0", "L1", "L2", "L3", "worker"):
            for bad_cmd in (
                "python -B scripts/org_bus.py launch-one --level L4 --role builder",
                "fractalpus bus launch --level level-5",
            ):
                blk = handle_payload({
                    "cwd": cwd,
                    "level": lvl,
                    "toolCall": {"name": "run_command", "args": {"CommandLine": bad_cmd}},
                })
                assert blk.get("decision") == "deny", (lvl, bad_cmd, blk)
                assert "HARD BLOCK: Depth > L3 (L4+) is forbidden" in blk["reason"], blk

    print("PASS: all 16 fractal_topology_guard checks verified.")
    return 0


def main() -> None:
    if len(sys.argv) == 2 and sys.argv[1] == "--self-test":
        raise SystemExit(_run_self_test())
    try:
        stdin_buf = getattr(sys.stdin, "buffer", None)
        if stdin_buf is not None:
            raw = stdin_buf.read().decode("utf-8-sig", errors="replace")
        else:
            raw = sys.stdin.read().lstrip("\ufeff")
        if not raw.strip():
            sys.stdout.write("{}")
            return
        payload = json.loads(raw)
        sys.stdout.write(json.dumps(handle_payload(payload)))
    except Exception:
        sys.stdout.write("{}")


if __name__ == "__main__":
    main()
