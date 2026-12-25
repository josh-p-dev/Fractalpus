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

from contextlib import contextmanager
from datetime import datetime, timezone
import ast
import hashlib
import importlib
import importlib.util
import json
import ntpath
import os
import posixpath
import random
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar

_HOOKS_DIR = Path(__file__).resolve().parent
_SCRIPTS_DIR = _HOOKS_DIR.parent / "scripts"


def _load_hook_helper(name: str) -> Any:
    """Load a sibling helper module from `hooks/` without requiring PYTHONPATH."""
    if __package__:
        return importlib.import_module(f"{__package__}.{name}")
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


def __getattr__(name: str) -> Any:
    """Support legacy attribute reads & monkeypatches on lazily loaded script modules."""
    if name == "config_loader":
        return _get_config_loader()
    if name == "pcp_engine":
        return _get_pcp_engine()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

_ID_KEYS: tuple[str, ...] = ("conversationId", "conversation_id", "session_id", "sessionId", "cid")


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


def _split_segments(cmd_text: str) -> list[str]:
    """Split shell command into quote-aware segments via `_shell_split`."""
    if not cmd_text:
        return []
    return _shell_split.split_shell_segments(cmd_text)


def _expand_command_candidates(cmd_text: str) -> list[str]:
    """Return `[cmd_text]` plus any wrapper-extracted inner commands (bounded depth)."""
    if not cmd_text:
        return []
    candidates = [cmd_text]
    for inner in _shell_split.detect_wrapper_commands(cmd_text):
        if inner and inner not in candidates:
            candidates.append(inner)
    return candidates


def _dequote_segment_tokens(seg: str) -> str:
    """Return a segment with outer quotes stripped per token for regex matching."""
    tokens, ok = _shell_split.tokenize_shell_segment(seg)
    if not tokens:
        return seg
    if ok:
        return " ".join(_shell_split.strip_shell_quotes(tok) for tok in tokens)
    # Fail-closed fallback on malformed quoting: drop quote chars so obfuscated tokens still match.
    return seg.replace('"', "").replace("'", "")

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
    "max_parallel_l1": None,
    "max_parallel_l2_per_l1": None,
    "max_workers_per_l2": None,
    "max_parallel_l3_per_l2": None,
    "max_subagents_per_l3": None,
    "l2_direct_edit_soft_limit": 2,
    "l2_enforce_mode": "nudge",
    "adaptive_depth": False,
    "sprint_max_files": 3,
    "sniper_max_files": 10,
    "direct_l1_cos_ops": True,
    "readonly_exempt_roles": ["researcher", "investigator", "skeptic", "verifier"],
    "high_risk_globs": [
        "hooks/**",
        ".github/workflows/**",
        "scripts/org_bus.py",
        "scripts/pcp_engine.py",
        "scripts/config_loader.py",
        "fractalpus.config.json",
        ".ops/fractalpus.json",
    ],
}

_CRITICAL_GOVERNANCE_GLOBS: tuple[str, ...] = (
    "hooks/**",
    "fractalpus.config.json",
    ".ops/fractalpus.json",
    "scripts/org_bus.py",
    "scripts/pcp_engine.py",
    "scripts/config_loader.py",
)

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
_NON_EXEC_PREFIXES: tuple[str, ...] = (
    "git ",
    "echo ",
    "write-output ",
    "printf ",
    "#",
    "set-content ",
    "pytest ",
    "rg ",
    "select-string ",
    "write-host ",
)
_PYTEST_MOD_PREFIX_RE = re.compile(r"^(?:python3?|py)\s+(?:-\S+\s+)*-m\s+pytest\b", re.IGNORECASE)
_ORG_BUS_CMD_RE = re.compile(
    r"(?:org_bus\.py\b|\bfractalpus(?:\.exe)?[\"']?\s+bus\b|fractalpus_cli\.py[\"']?\s+bus\b|-m\s+scripts\.org_bus\b|-m\s+fractalpus(?:\.cli)?\s+bus\b)",
    re.IGNORECASE,
)
_BUS_LAUNCH_SUBCMD_RE = re.compile(r"\blaunch(?:-[a-z0-9]+)?\b", re.IGNORECASE)
_ROTATE_SHIFT_RE = re.compile(r"(?:\brotate-shift\b|--rotate-shift\b)", re.IGNORECASE)
_LAUNCH_SNIPER_RE = re.compile(r"\blaunch-sniper\b", re.IGNORECASE)
_BUS_CONTROL_SUBCMD_RE = re.compile(
    r"\b(?:launch(?:-[a-z0-9]+)?|status|watch|inbox|send|validate|retire|done|rotate-shift|rebind|prune-cards|audit-worktrees)\b",
    re.IGNORECASE,
)
_PROMPT_LEVEL_CONTRACT_RE = re.compile(
    r"##\s+Level\s+Contract\s+(?:\u2014|\u00e2\u20ac\u201d|\u2013|--|-)\s+`(L[0-3])`",
    re.IGNORECASE,
)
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
_LEVEL_FLAG_RE = re.compile(
    r"[\"']?--lev(?:e(?:l)?)?[\"']?(?:=|\s+)(?P<val>[\"']?\$?[A-Za-z0-9_.-]+[\"']?)",
    re.IGNORECASE,
)
_PS_SCALAR_ASSIGN_RE = re.compile(
    r"^\s*\$(?P<var>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?P<val>\"[^\"]*\"|'[^']*'|[^\s;@()]+)\s*$"
)
_PS_ARRAY_ASSIGN_RE = re.compile(
    r"^\s*\$(?P<var>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*@\((?P<body>[^)]*)\)\s*$"
)
_PS_VAR_REF_RE = re.compile(r"[\$@]([A-Za-z_][A-Za-z0-9_]*)")
_DEPTH_LEVEL_RE = re.compile(r"^(?:l|level[-_\s]?)?(?P<num>\d+)$", re.IGNORECASE)
_SHA256_LINE_RE = re.compile(r"^[0-9a-fA-F]{64}[ \t]+\*?(.+?)\s*$")
_UNLOCK_LEVEL_L0_L1: frozenset[str] = frozenset({
    "l0", "level-0", "level_0", "level0", "level 0", "0",
    "l1", "level-1", "level_1", "level1", "level 1", "1",
})
_CONTRACT_FILENAME = "contract.sha256"
_CONTRACT_UNLOCK_FILENAME = "contract_unlock.json"
_T = TypeVar("_T")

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
    "Edit",
    "Write",
    "MultiEdit",
    "NotebookEdit",
    "apply_patch",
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
    cfg_loader = _get_config_loader()
    resolver = getattr(cfg_loader, "resolve_topology", None)
    raw: dict[str, Any] = {}
    raw_cfg_topo: dict[str, Any] = {}
    raw_cfg_adaptive: dict[str, Any] = {}
    try:
        cfg = cfg_loader.load_config(cwd_arg)
        if isinstance(cfg, dict):
            topo = cfg.get("topology")
            if isinstance(topo, dict):
                raw_cfg_topo = topo
            adaptive = cfg.get("adaptive_topology")
            if isinstance(adaptive, dict):
                raw_cfg_adaptive = adaptive
    except Exception:
        raw_cfg_topo = {}
        raw_cfg_adaptive = {}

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
    merged["high_risk_globs"] = list(_DEFAULT_TOPOLOGY["high_risk_globs"])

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
    ):
        has_key = int_key in raw or int_key in raw_cfg_topo
        val = raw.get(int_key) if int_key in raw else raw_cfg_topo.get(int_key)
        if has_key and val is None:
            merged[int_key] = None
        elif isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            merged[int_key] = None if val == 0 else val
    raw_soft = raw_cfg_topo.get("l2_direct_edit_soft_limit")
    if isinstance(raw_soft, int) and not isinstance(raw_soft, bool) and raw_soft >= 0:
        merged["l2_direct_edit_soft_limit"] = raw_soft
    else:
        val_soft = raw.get("l2_direct_edit_soft_limit")
        if isinstance(val_soft, int) and not isinstance(val_soft, bool) and val_soft >= 0:
            merged["l2_direct_edit_soft_limit"] = val_soft
    for _candidate_sniper_max in (
        raw_cfg_topo.get("sniper_max_files"),
        raw.get("sniper_max_files"),
        raw_cfg_adaptive.get("sniper_max_files"),
    ):
        if (
            isinstance(_candidate_sniper_max, int)
            and not isinstance(_candidate_sniper_max, bool)
            and _candidate_sniper_max >= 1
        ):
            merged["sniper_max_files"] = _candidate_sniper_max
            break
    raw_direct_l1_cos_ops = raw_cfg_adaptive.get("direct_l1_cos_ops")
    if isinstance(raw_direct_l1_cos_ops, bool):
        merged["direct_l1_cos_ops"] = raw_direct_l1_cos_ops
    mode_val = raw.get("l2_enforce_mode") if "l2_enforce_mode" in raw else raw_cfg_topo.get("l2_enforce_mode")
    if isinstance(mode_val, str):
        norm_mode = mode_val.strip().lower()
        if norm_mode in _VALID_L2_ENFORCE_MODES:
            merged["l2_enforce_mode"] = norm_mode
    ad_val = raw.get("adaptive_depth") if "adaptive_depth" in raw else raw_cfg_topo.get("adaptive_depth")
    if isinstance(ad_val, bool):
        merged["adaptive_depth"] = ad_val
    hr_val = raw.get("high_risk_globs") if "high_risk_globs" in raw else raw_cfg_topo.get("high_risk_globs")
    if isinstance(hr_val, list):
        merged["high_risk_globs"] = [
            str(g).strip() for g in hr_val if isinstance(g, str) and g.strip()
        ]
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
    loaded_pcp = globals().get("pcp_engine")
    if loaded_pcp is not None:
        try:
            resolved = loaded_pcp.resolve_workspace_root(cwd, ws_paths)
            if resolved is not None:
                return Path(resolved)
        except Exception:
            pass
    else:
        candidates: list[Path] = []
        if cwd and cwd.strip():
            candidates.append(Path(cwd))
        if isinstance(ws_paths, list):
            for item in ws_paths:
                if isinstance(item, str) and item.strip():
                    candidates.append(Path(item))
        if not candidates:
            try:
                candidates.append(Path.cwd())
            except OSError:
                pass
        for start in candidates:
            try:
                cur = start.resolve()
            except OSError:
                continue
            if cur.is_file():
                cur = cur.parent
            for anc in (cur, *cur.parents):
                if (anc / ".ops").is_dir() or (anc / ".git").exists():
                    return anc
        if candidates:
            try:
                return candidates[0].resolve()
            except OSError:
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
        if val in ("subagent", "worker", "swarm_worker", "invoke_subagent", "self"):
            return True
    for key in ("subagentType", "subagent_type"):
        val = str(payload.get(key) or "").strip().lower()
        if val:
            return True
    return False


def _extract_level_contract_from_payload(payload: dict[str, Any]) -> str | None:
    """Extract level from prompt/message `## Level Contract — `L<0-3>`` header on cold start."""
    texts: list[str] = []
    for key in (
        "prompt",
        "message",
        "userMessage",
        "user_message",
        "input",
        "initialPrompt",
        "lastUserMessage",
    ):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            texts.append(val)
    msgs = payload.get("messages")
    if isinstance(msgs, list):
        for entry in msgs:
            if not isinstance(entry, dict):
                continue
            for mkey in ("content", "text"):
                mval = entry.get(mkey)
                if isinstance(mval, str) and mval.strip():
                    texts.append(mval)
                elif isinstance(mval, list):
                    for part in mval:
                        if isinstance(part, dict):
                            ptxt = part.get("text")
                            if isinstance(ptxt, str) and ptxt.strip():
                                texts.append(ptxt)
    for text in texts:
        m = _PROMPT_LEVEL_CONTRACT_RE.search(text)
        if m:
            return _normalize_level(m.group(1))
    return None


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

    conv_id = _extract_caller_id(payload)
    art_dir = payload.get("artifactDirectoryPath")
    art_path = Path(art_dir) if isinstance(art_dir, str) and art_dir.strip() else None
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else (str(ws_root) if ws_root else None)
    ws_paths = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else None

    def _call_resolve_shift_card() -> tuple[dict[str, Any] | None, str]:
        result = _get_pcp_engine().resolve_shift_card(
            conversation_id=conv_id,
            artifact_dir=art_path,
            cwd=cwd,
            workspace_paths=ws_paths,
        )
        if isinstance(result, tuple):
            c = result[0] if len(result) > 0 else None
            s = str(result[1]) if len(result) > 1 else ""
        else:
            c = result
            s = ""
        return (c if isinstance(c, dict) else None), s

    try:
        card, source = _call_resolve_shift_card()
        if source != "interactive_default" and card is not None and card.get("level"):
            return _normalize_level(card.get("level"))
    except Exception:
        return "L0"

    # Cold-start race fix: on invocationNum == 0 with a non-empty conversationId,
    # perform ONE bounded 40ms retry before inspecting prompt/message fallback.
    if conv_id:
        try:
            inv_num = int(payload.get("invocationNum") or 0)
        except (ValueError, TypeError):
            inv_num = 1
        if inv_num == 0:
            time.sleep(0.04)
            try:
                retry_card, retry_source = _call_resolve_shift_card()
                if retry_source != "interactive_default" and retry_card is not None and retry_card.get("level"):
                    return _normalize_level(retry_card.get("level"))
            except Exception:
                return "L0"
            fallback_lvl = _extract_level_contract_from_payload(payload)
            if fallback_lvl is not None:
                return fallback_lvl

    # Mode B leaf subagent handling (ONLY when caller has no shift card of its own).
    # Fail closed to L0 for unknown top-level conversations and L0/L1/unknown parents.
    parent_cid = ""
    for p_key in ("parentConversationId", "parent_conversation_id", "parent_cid", "parentId"):
        p_val = payload.get(p_key)
        if isinstance(p_val, str) and p_val.strip():
            parent_cid = p_val.strip()
            break
    if parent_cid:
        try:
            p_result = _get_pcp_engine().resolve_shift_card(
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
            if (p_source == "interactive_default" or not isinstance(p_card, dict)) and art_path is not None:
                cand_arts: list[Path] = [art_path]
                sibling_art = art_path.parent / parent_cid
                if sibling_art != art_path and sibling_art.is_dir():
                    cand_arts.append(sibling_art)
                for cand_art in cand_arts:
                    retry_result = _get_pcp_engine().resolve_shift_card(
                        conversation_id=parent_cid,
                        artifact_dir=cand_art,
                        cwd=cwd,
                        workspace_paths=ws_paths,
                    )
                    if isinstance(retry_result, tuple):
                        r_card = retry_result[0] if len(retry_result) > 0 else None
                        r_source = str(retry_result[1]) if len(retry_result) > 1 else ""
                    else:
                        r_card = retry_result
                        r_source = ""
                    if (
                        r_source != "interactive_default"
                        and isinstance(r_card, dict)
                        and r_card.get("conversation_id") in (None, "", parent_cid)
                    ):
                        p_card = r_card
                        p_source = r_source
                        break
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


def _strip_extended_length_prefix(raw: str) -> str:
    """Strip Windows extended-length prefixes (`\\\\?\\`, `//?/`, `\\\\?\\UNC\\`, `//?/UNC/`)."""
    s = raw.replace("\\", "/")
    low = s.lower()
    if low.startswith("//?/unc/"):
        return "//" + s[8:]
    if low.startswith("//?/"):
        return s[4:]
    return s


def _resolve_target_path(path_str: str, ws_root: Path | None) -> Path | None:
    """Normalize separators and resolve `path_str` against `ws_root` when relative."""
    raw = _strip_extended_length_prefix(path_str).strip()
    if not raw:
        return None
    try:
        p = Path(raw)
        if p.is_absolute() or ws_root is None:
            return p.resolve(strict=False)
        return (ws_root / p).resolve(strict=False)
    except (OSError, ValueError):
        return None


def _norm_path_key(path: Path) -> str:
    """Return a separator- and case-normalized string key for exact path comparison."""
    return os.path.normcase(os.path.normpath(str(path.resolve(strict=False))))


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
    resolver = getattr(_get_config_loader(), "resolve_paths", None)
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
    raw = _strip_extended_length_prefix(path_str).strip()
    if not raw:
        return []
    abs_p = _resolve_target_path(raw, ws_root)
    if ws_root is not None and abs_p is not None:
        try:
            abs_root = ws_root.resolve(strict=False)
            rel = abs_p.relative_to(abs_root)
            return [rel.as_posix()]
        except ValueError:
            cands = [abs_p.as_posix()]
            for parent in abs_p.parents:
                if (parent / ".git").exists():
                    try:
                        cands.append(abs_p.relative_to(parent).as_posix())
                    except ValueError:
                        pass
                    break
            return cands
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


def _parse_ps_variables(cmd_text: str) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Parse simple PowerShell scalar and array assignments from `cmd_text`."""
    scalar_vars: dict[str, str] = {}
    array_vars: dict[str, list[str]] = {}
    # Split on statement separators (not parentheses) so PowerShell `@(...)` arrays stay intact.
    for seg in re.split(r"[;\r\n]+", cmd_text):
        stripped = seg.strip()
        if not stripped:
            continue
        m_arr = _PS_ARRAY_ASSIGN_RE.match(stripped)
        if m_arr:
            var_name = m_arr.group("var").lower()
            body = m_arr.group("body")
            tokens: list[str] = []
            for raw_tok in body.split(","):
                tok = raw_tok.strip().strip("\"'")
                if tok:
                    tokens.append(tok)
            if tokens:
                array_vars[var_name] = tokens
            continue
        m_sc = _PS_SCALAR_ASSIGN_RE.match(stripped)
        if m_sc:
            var_name = m_sc.group("var").lower()
            val = m_sc.group("val").strip().strip("\"'")
            if val:
                scalar_vars[var_name] = val
    return scalar_vars, array_vars


def _is_non_exec_segment(stripped: str) -> bool:
    low = stripped.lower()
    if low.startswith(_NON_EXEC_PREFIXES):
        return True
    if _PYTEST_MOD_PREFIX_RE.match(stripped):
        return True
    return False


def _normalize_line_continuations(cmd_text: str) -> str:
    """Join POSIX (``\\``) and PowerShell (`` ` ``) line continuations without inserting whitespace."""
    if not cmd_text:
        return ""
    return re.sub(r"[`\\][ \t]*\r?\n", "", cmd_text)


def _strip_unquoted_shell_comment(segment: str) -> str:
    """Strip an unquoted `# ...` comment from a single shell command segment."""
    if not segment or "#" not in segment:
        return segment
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(segment):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and not in_single:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            continue
        if ch == "#" and not in_single and not in_double:
            if idx == 0 or segment[idx - 1].isspace():
                return segment[:idx].rstrip()
    return segment


def _extract_level_values_from_candidate(cand: str, scalar_vars: dict[str, str]) -> list[str]:
    """Extract `--level` values from a bus launch candidate, handling quoted flags & values."""
    vals: list[str] = []
    tokens, ok = _shell_split.tokenize_shell_segment(cand)
    if ok and tokens:
        i = 0
        while i < len(tokens):
            tok = _shell_split.strip_shell_quotes(tokens[i])
            low = tok.lower()
            raw_val: str | None = None
            if low in ("--lev", "--leve", "--level") and i + 1 < len(tokens):
                raw_val = _shell_split.strip_shell_quotes(tokens[i + 1]).strip()
                i += 2
            elif "=" in tok:
                flag_part, val_part = tok.split("=", 1)
                if flag_part.lower() in ("--lev", "--leve", "--level"):
                    raw_val = _shell_split.strip_shell_quotes(val_part).strip()
                i += 1
            else:
                i += 1
            if raw_val:
                resolved = scalar_vars.get(raw_val[1:].lower()) if raw_val.startswith("$") else raw_val
                if resolved:
                    vals.append(resolved)
        if vals:
            return vals
    for match in _LEVEL_FLAG_RE.finditer(cand):
        raw_val = match.group("val").strip().strip("\"'")
        if not raw_val:
            continue
        resolved = scalar_vars.get(raw_val[1:].lower()) if raw_val.startswith("$") else raw_val
        if resolved:
            vals.append(resolved)
    return vals


def _iter_bus_launch_level_values(cmd_text: str) -> list[str]:
    """Extract `--level` argument values from `org_bus.py` / `fractalpus bus` launch segments."""
    if not cmd_text:
        return []
    values: list[str] = []
    for raw_cmd in _expand_command_candidates(cmd_text):
        norm_cmd = _shell_split.normalize_ps_command(_normalize_line_continuations(raw_cmd))
        scalar_vars, array_vars = _parse_ps_variables(norm_cmd)
        for seg in _split_segments(norm_cmd):
            stripped = _strip_unquoted_shell_comment(seg.strip())
            if not stripped or _is_non_exec_segment(stripped):
                continue
            dequoted = _dequote_segment_tokens(stripped)
            if not _ORG_BUS_CMD_RE.search(dequoted):
                continue
            candidates: list[str] = [stripped]
            for v_match in _PS_VAR_REF_RE.finditer(dequoted):
                v_key = v_match.group(1).lower()
                if v_key in array_vars:
                    candidates.append(stripped + " " + " ".join(array_vars[v_key]))
            for cand in candidates:
                cand_deq = _dequote_segment_tokens(cand)
                if not _BUS_LAUNCH_SUBCMD_RE.search(cand_deq):
                    continue
                values.extend(_extract_level_values_from_candidate(cand, scalar_vars))
    return values


def _extract_subagent_type(args: dict[str, Any]) -> str:
    """Extract normalized lowercase subagent TypeName/subagent_type from args, or empty string."""
    if not isinstance(args, dict):
        return ""
    for key, val in args.items():
        if isinstance(key, str) and key.lower() in _SUBAGENT_TYPE_KEYS_LOWER:
            if isinstance(val, str) and val.strip():
                return val.strip().lower()
    return ""


def _iter_bus_launch_events(cmd_text: str) -> list[dict[str, Any]]:
    """Extract launch/rotate-shift events (subcmd, level values, flags) from `org_bus` segments."""
    if not cmd_text:
        return []
    events: list[dict[str, Any]] = []
    for raw_cmd in _expand_command_candidates(cmd_text):
        norm_cmd = _shell_split.normalize_ps_command(_normalize_line_continuations(raw_cmd))
        scalar_vars, array_vars = _parse_ps_variables(norm_cmd)
        for seg in _split_segments(norm_cmd):
            stripped = _strip_unquoted_shell_comment(seg.strip())
            if not stripped or _is_non_exec_segment(stripped):
                continue
            dequoted = _dequote_segment_tokens(stripped)
            if not _ORG_BUS_CMD_RE.search(dequoted):
                continue
            candidates: list[str] = [stripped]
            for v_match in _PS_VAR_REF_RE.finditer(dequoted):
                v_key = v_match.group(1).lower()
                if v_key in array_vars:
                    candidates.append(stripped + " " + " ".join(array_vars[v_key]))
            matched_subcmd = ""
            is_rotate = False
            is_sniper = False
            is_help = False
            has_manifest = False
            levels: list[str] = []
            seen_levels: set[str] = set()
            for cand in candidates:
                cand_deq = _dequote_segment_tokens(cand)
                sub_m = _BUS_LAUNCH_SUBCMD_RE.search(cand_deq)
                cand_rotate = bool(_ROTATE_SHIFT_RE.search(cand_deq))
                if not sub_m and not cand_rotate:
                    continue
                if sub_m and not matched_subcmd:
                    matched_subcmd = sub_m.group(0).lower()
                if cand_rotate:
                    is_rotate = True
                if _LAUNCH_SNIPER_RE.search(cand_deq):
                    is_sniper = True
                if re.search(r"(?:^|\s)(?:--help|-h)(?:\s|$)", cand_deq):
                    is_help = True
                if re.search(
                    r"(?:^|\s)--manifest(?:=|\s+)(?:\"[^\"]+\"|'[^']+'|[^\s;|&\"'-][^\s;|&]*)",
                    cand_deq,
                    re.IGNORECASE,
                ):
                    has_manifest = True
                for resolved in _extract_level_values_from_candidate(cand, scalar_vars):
                    if resolved and resolved.lower() not in seen_levels:
                        seen_levels.add(resolved.lower())
                        levels.append(resolved)
            if matched_subcmd or is_rotate:
                events.append({
                    "subcmd": matched_subcmd or "rotate-shift",
                    "levels": levels,
                    "is_rotate": is_rotate,
                    "is_sniper": is_sniper,
                    "is_help": is_help,
                    "has_manifest": has_manifest,
                })
    return events


def _detect_forbidden_depth_launch(cmd_text: str) -> str | None:
    """Return offending level token when a command attempts to launch depth > L3 (L4+)."""
    for val in _iter_bus_launch_level_values(cmd_text):
        m = _DEPTH_LEVEL_RE.match(val)
        if m and int(m.group("num")) > 3:
            return val
    return None


def _detect_illegal_tier_launch(
    caller_level: str,
    cmd_text: str,
    *,
    allow_l1_to_l3: bool = False,
) -> tuple[str, str] | None:
    """Enforce exact tier-adjacency launch physics.

    Returns `(error_code, reason)` on violation, or `None` when allowed.
    Checks L4+ depth > L3 at ANY level first.
    """
    if not cmd_text:
        return None
    blocked_l4 = _detect_forbidden_depth_launch(cmd_text)
    if blocked_l4 is not None:
        return ("L4_FORBIDDEN", _build_l4_block_message(blocked_l4))

    caller = _normalize_level(caller_level)
    events = _iter_bus_launch_events(cmd_text)
    if not events:
        return None

    for ev in events:
        subcmd = str(ev["subcmd"])
        is_rotate = bool(ev["is_rotate"])
        raw_levels = list(ev["levels"])

        if caller in ("L3", "worker"):
            target_desc = f"--level {raw_levels[0]}" if raw_levels else f"`{subcmd}`"
            return (
                "TIER_LAUNCH_FORBIDDEN_AT_LEAF",
                f"[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: {caller} must not call bus `{subcmd}` "
                f"(attempted {target_desc}). {caller} delegates strictly via "
                '`swarm{action:"add", workspace:"inherit"}` or `invoke_subagent`.',
            )

        for raw_val in raw_levels:
            m = _DEPTH_LEVEL_RE.match(raw_val)
            if not m:
                continue
            target_num = int(m.group("num"))
            target_lbl = f"L{target_num}"

            if caller == "L0" and target_num in (2, 3):
                return (
                    "TIER_SKIP_L0",
                    f"[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: L0 cannot launch `--level {target_lbl}` "
                    f"via `{subcmd}` (tier-skipping is forbidden). "
                    "Replace with: `fractalpus bus launch-one --level L1 ...` "
                    "(or `fractalpus bus launch --manifest <MANIFEST.json>` targeting L1; "
                    "`--level L0` is allowed for shift rotation).",
                )

            if caller == "L1":
                if target_num == 0 or (target_num == 3 and not allow_l1_to_l3):
                    return (
                        "TIER_ADJACENCY_L1",
                        f"[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: L1 cannot launch `--level {target_lbl}` "
                        f"via `{subcmd}`. "
                        "Replace with: `fractalpus bus launch-one --level L2 ...` "
                        "(or `fractalpus bus launch-sniper ...`, or `--level L1` with `rotate-shift`).",
                    )
                if target_num == 1 and not is_rotate:
                    return (
                        "TIER_ADJACENCY_L1",
                        f"[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: L1 cannot launch `--level L1` "
                        f"via `{subcmd}` without `rotate-shift`. "
                        "Replace with: `fractalpus bus launch-one --level L2 ...` "
                        "(or `fractalpus bus launch-sniper ...`, or pass `rotate-shift` for shift rotation).",
                    )

            if caller == "L2":
                if target_num in (0, 1):
                    return (
                        "TIER_ADJACENCY_L2",
                        f"[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: L2 cannot launch `--level {target_lbl}` "
                        f"via `{subcmd}`. "
                        "Replace with: `fractalpus bus launch-one --level L3 ...` "
                        "(or `fractalpus bus launch-sniper ...`, or `--level L2` with `rotate-shift`).",
                    )
                if target_num == 2 and not is_rotate:
                    return (
                        "TIER_ADJACENCY_L2",
                        f"[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: L2 cannot launch `--level L2` "
                        f"via `{subcmd}` without `rotate-shift`. "
                        "Replace with: `fractalpus bus launch-one --level L3 ...` "
                        "(or `fractalpus bus launch-sniper ...`, or pass `rotate-shift` for shift rotation).",
                    )

    return None


def _is_exempt_bus_control_cmd(cmd_text: str) -> bool:
    """Return True if all non-empty non-comment segments are exempt org_bus control commands."""
    if not cmd_text or not cmd_text.strip():
        return False
    cmd_text = _normalize_line_continuations(cmd_text)
    saw_bus = False
    for seg in _split_segments(cmd_text):
        stripped = _strip_unquoted_shell_comment(seg.strip())
        if not stripped:
            continue
        deq = _dequote_segment_tokens(stripped)
        if _ORG_BUS_CMD_RE.search(deq) and _BUS_CONTROL_SUBCMD_RE.search(deq):
            saw_bus = True
            continue
        return False
    return saw_bus


_READONLY_QUOTED_STR_RE = re.compile(r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'')
_READONLY_SHELL_NAV_RE = re.compile(
    r"^(?:set-location|cd|get-childitem|ls|dir|test-path|write-output|echo|pwd|"
    r"get-content|cat|type|select-string|rg)(?:\s|$)",
    re.IGNORECASE,
)
_READONLY_FRACTALPUS_PREFIX_RE = re.compile(
    r"^(?:fractalpus|(?:python3?|py)\s+(?:-[BI]\s+)*-m\s+fractalpus(?:\.cli)?)\s+(.+)$",
    re.IGNORECASE,
)
_READONLY_FRACTALPUS_SUBCMD_RE = re.compile(
    r"^(?:(?:status|version|--version|metrics|vitals|top|"
    r"models\s+show|bus\s+status|board\s+(?:list|show|board|audit)|gear\s+show|"
    r"upgrade\s+(?:--check|--dry-run))(?:\s|$)|"
    r"doctor(?:\s+(?!.*(?:--fix|--repair|--apply|--write|-f\b)).*)?$)",
    re.IGNORECASE,
)
_READONLY_GH_RE = re.compile(
    r"^gh\s+(?:pr\s+(?:list|view|status|checks)|issue\s+(?:list|view|status)|"
    r"run\s+(?:list|view)|release\s+(?:list|view))(?:\s|$)",
    re.IGNORECASE,
)
_READONLY_GIT_RE = re.compile(
    r"^git\s+(?:-C\s+\S+\s+)?(status|log|diff|show|branch|rev-parse|worktree|remote)(?:\s+(.*))?$",
    re.IGNORECASE,
)
_READONLY_GIT_BRANCH_MUT_RE = re.compile(
    r"(?:^|\s)(?:-[dDmMcC]\b|--(?:delete|move|copy|edit-description|set-upstream-to|unset-upstream)\b)",
)
_READONLY_GIT_WORKTREE_LIST_RE = re.compile(r"^list(?:\s|$)", re.IGNORECASE)
_READONLY_GIT_REMOTE_RO_RE = re.compile(r"^(?:-v|--verbose|show(?:\s+\S+)?)$", re.IGNORECASE)
_READONLY_GIT_DIFF_OUT_RE = re.compile(r"(?:^|\s)--output(?:=|\s)", re.IGNORECASE)


def _is_exempt_readonly_meta_cmd(cmd_text: str) -> bool:
    """Return True if every non-empty segment is a strict read-only/meta command without unsafe redirects or subshells."""
    if not cmd_text or not cmd_text.strip():
        return False
    norm = _normalize_line_continuations(cmd_text)
    if "$(" in norm or "`" in norm:
        return False
    unquoted = _READONLY_QUOTED_STR_RE.sub("", norm)
    for redir_m in re.finditer(r"(?:>>?|[0-9&]>>?)\s*(\S*)", unquoted):
        target = redir_m.group(1)
        if not target or ".." in target or not re.match(r"^(?:\.[/\\])?\.local[/\\]\S+$", target):
            return False
    # Remove validated safe .local/ redirects before matching strict read-only command segments.
    norm = re.sub(r"(?:>>?|[0-9&]>>?)\s*(?:\.[/\\])?\.local[/\\]\S+", "", norm)
    saw_cmd = False
    for seg in _split_segments(norm):
        stripped = _strip_unquoted_shell_comment(seg.strip())
        if not stripped:
            continue
        saw_cmd = True
        if _READONLY_SHELL_NAV_RE.match(stripped):
            continue
        if _READONLY_GH_RE.match(stripped):
            continue
        fp_m = _READONLY_FRACTALPUS_PREFIX_RE.match(stripped)
        if fp_m:
            sub = fp_m.group(1).strip()
            if _READONLY_FRACTALPUS_SUBCMD_RE.match(sub):
                continue
            return False
        git_m = _READONLY_GIT_RE.match(stripped)
        if git_m:
            subcmd = git_m.group(1).lower()
            rest = (git_m.group(2) or "").strip()
            if subcmd == "branch" and _READONLY_GIT_BRANCH_MUT_RE.search(rest):
                return False
            if subcmd == "worktree" and not _READONLY_GIT_WORKTREE_LIST_RE.match(rest):
                return False
            if subcmd == "remote" and rest and not _READONLY_GIT_REMOTE_RO_RE.match(rest):
                return False
            if subcmd == "diff" and _READONLY_GIT_DIFF_OUT_RE.search(rest):
                return False
            continue
        return False
    return saw_cmd


def _count_launch_one_calls(cmd_text: str) -> int:
    """Count `launch-one` subcommand invocations inside `cmd_text`."""
    return sum(1 for ev in _iter_bus_launch_events(cmd_text) if ev["subcmd"] == "launch-one")


def _is_legal_child_launch(
    caller_level: str,
    cmd_text: str,
    *,
    allow_l1_to_l3: bool = False,
) -> bool:
    """Return True if `cmd_text` launches a legal direct child (`L1->L2`, `L1->L3` when allowed, `L2->L3`, `launch-sniper`, or `launch --manifest`)."""
    caller = _normalize_level(caller_level)
    if caller == "L1":
        expected_nums = {2, 3} if allow_l1_to_l3 else {2}
    elif caller == "L2":
        expected_nums = {3}
    else:
        return False
    for ev in _iter_bus_launch_events(cmd_text):
        if ev["is_rotate"] or ev.get("is_help"):
            continue
        if ev["is_sniper"] and not ev["levels"]:
            return True
        if ev["subcmd"] == "launch" and not ev["levels"] and ev.get("has_manifest"):
            return True
        for raw_val in ev["levels"]:
            m = _DEPTH_LEVEL_RE.match(raw_val)
            if m and int(m.group("num")) in expected_nums:
                return True
    return False


_SHELL_WRITE_SKIP_PREFIXES: tuple[str, ...] = (
    "#",
    "pytest ",
    "rg ",
    "select-string ",
    "write-host ",
    "git ",
)
_PS_WRITE_CMDLET_RE = re.compile(
    r"^\s*(?:set-content|add-content|out-file)\b(.*)$",
    re.IGNORECASE,
)
_PS_NEW_ITEM_VALUE_RE = re.compile(
    r"^\s*new-item\b(?=.*\s-value\b)(.*)$",
    re.IGNORECASE,
)
_PS_PATH_ARG_RE = re.compile(
    r"(?:-(?:literal|file)?path|-name)\s+(?P<val>\"[^\"]+\"|'[^']+'|[^\s;|&]+)",
    re.IGNORECASE,
)
_PS_WRITE_VALUE_FLAGS: frozenset[str] = frozenset({
    "-value",
    "-encoding",
    "-delimiter",
    "-width",
    "-stream",
    "-credential",
    "-filter",
    "-include",
    "-exclude",
    "-inputobject",
    "-itemtype",
    "-type",
    "-newline",
})
_TEE_CMD_RE = re.compile(
    r"^\s*tee(?:\s+-[a-zA-Z]+)*\s+(?P<val>\"[^\"]+\"|'[^']+'|[^\s;|&]+)",
    re.IGNORECASE,
)
_CAT_HEREDOC_REDIRECT_RE = re.compile(
    r"\bcat\s+<<-?\s*['\"]?[A-Za-z_][A-Za-z0-9_]*['\"]?\s*>>?\s*(?P<val>\"[^\"]+\"|'[^']+'|[^\s;|&]+)",
    re.IGNORECASE,
)
_SHELL_REDIRECT_RE = re.compile(
    r"(?:^|[^0-9>&=-])>>?(?![=>])\s*(?P<val>\"[^\"]+\"|'[^']+'|[^\s;|&]+)"
)
_PS_HERE_STRING_RE = re.compile(
    r'@"\r?\n(?:.*?\r?\n)?"@|@\'\r?\n(?:.*?\r?\n)?\'@',
    re.DOTALL,
)
_READ_ONLY_REDIRECT_CMD_RE = re.compile(
    r"^\s*(?:gh\s+(?:issue|pr)\s+(?:list|view)|git\s+(?:log|status|diff|show))(?:\s|$)",
    re.IGNORECASE,
)
_TEMP_REDIRECT_TARGET_RE = re.compile(
    r"^(?:\$env:(?:TEMP|TMP)[\\/]|/tmp/)",
    re.IGNORECASE,
)
_PATH_TRAVERSAL_SEG_RE = re.compile(r"(?:^|[\\/])\.\.(?:[\\/]|$)")
_INLINE_PY_CMD_RE = re.compile(
    r"^(?:python3?|py)(?:\.exe)?\s+(?:-\S+\s+)*-c\b",
    re.IGNORECASE,
)
_INLINE_PY_WRITE_RE = re.compile(
    r"(?:\.write_text\s*\(|\.write_bytes\s*\(|\bopen\s*\([^)]*,\s*['\"][wa+x][bt+]?['\"])",
    re.IGNORECASE,
)
_INLINE_PY_WRITE_OPEN_MODE_RE = re.compile(r"[wax+]", re.IGNORECASE)
_INLINE_PY_DANGEROUS_CALLS: frozenset[str] = frozenset({"eval", "exec", "compile", "__import__"})
_IGNORED_REDIRECT_TARGETS: frozenset[str] = frozenset({
    "/dev/null",
    "$null",
    "nul",
    "stdout",
    "stderr",
})


def _extract_ps_write_target(rest: str) -> str | None:
    """Extract target file path from a PowerShell write cmdlet argument list.

    Honors `-Path`, `-LiteralPath`, `-FilePath`, `-Name`, and skips value-taking
    flags (like `-Encoding UTF8`, `-Value ...`) so flag values are never misread
    as positional target paths.
    """
    m_path = _PS_PATH_ARG_RE.search(rest)
    if m_path:
        return m_path.group("val")
    tokens, ok = _shell_split.tokenize_shell_segment(rest)
    if not ok:
        # Fail-closed fallback on malformed quoting.
        tokens = re.findall(r"\"[^\"]+\"|'[^']+'|[^\s]+", rest)
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        unq = _shell_split.strip_shell_quotes(tok)
        low = unq.lower()
        if low.startswith("-"):
            if ":" in low:
                i += 1
                continue
            if low in ("-path", "-literalpath", "-filepath", "-name") and i + 1 < len(tokens):
                return tokens[i + 1]
            if low in _PS_WRITE_VALUE_FLAGS and i + 1 < len(tokens):
                i += 2
                continue
            i += 1
            continue
        return tok
    return None


def _is_abs_path_cross_platform(raw: str) -> bool:
    """Return True if `raw` is an absolute POSIX or Windows path."""
    s = _strip_extended_length_prefix(raw).strip()
    if not s:
        return False
    return os.path.isabs(s) or ntpath.isabs(s) or posixpath.isabs(s)


def _eval_static_path_expr(node: ast.AST, env: dict[str, str | None]) -> str | None:
    """Resolve a strictly static constant string or `Path(...)` join expression, or None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return env.get(node.id)
    if isinstance(node, ast.Call):
        func = node.func
        is_path_ctor = (
            (isinstance(func, ast.Name) and func.id in ("Path", "PurePath", "PosixPath", "WindowsPath"))
            or (
                isinstance(func, ast.Attribute)
                and func.attr in ("Path", "PurePath", "PosixPath", "WindowsPath")
                and isinstance(func.value, ast.Name)
                and func.value.id == "pathlib"
            )
        )
        if is_path_ctor and node.args and not node.keywords:
            parts: list[str] = []
            for arg in node.args:
                val = _eval_static_path_expr(arg, env)
                if val is None:
                    return None
                parts.append(val)
            return "/".join(p.replace("\\", "/") for p in parts) if parts else None
        if isinstance(func, ast.Attribute) and func.attr == "join" and isinstance(func.value, ast.Attribute) and func.value.attr == "path":
            parts = []
            for arg in node.args:
                val = _eval_static_path_expr(arg, env)
                if val is None:
                    return None
                parts.append(val)
            return "/".join(p.replace("\\", "/") for p in parts) if parts else None
        return None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        left = _eval_static_path_expr(node.left, env)
        right = _eval_static_path_expr(node.right, env)
        if left is None or right is None:
            return None
        return left.rstrip("\\/") + "/" + right.lstrip("\\/")
    return None


def _is_safe_ops_only_inline_py_write(
    stripped_seg: str,
    ws_root: Path | None,
    allowed_dirs: list[Path] | None,
) -> bool:
    """Return True iff every write target in an inline Python segment is strictly static and inside `allowed_dirs` outside `ws_root`."""
    if not allowed_dirs:
        return False
    tokens, ok = _shell_split.tokenize_shell_segment(stripped_seg)
    if not ok or not tokens:
        return False
    code: str | None = None
    for idx, tok in enumerate(tokens[1:], start=1):
        if _shell_split.strip_shell_quotes(tok) == "-c":
            if idx + 1 < len(tokens):
                code = _shell_split.strip_shell_quotes(tokens[idx + 1])
            break
    if not code:
        return False
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return False

    # Build unambiguous single-assignment map for static path variables.
    env: dict[str, str | None] = {}
    assign_counts: dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _INLINE_PY_DANGEROUS_CALLS:
                return False
            if isinstance(node.func, ast.Attribute) and node.func.attr == "chdir":
                return False
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    assign_counts[tgt.id] = assign_counts.get(tgt.id, 0) + 1
        elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
            assign_counts[node.target.id] = assign_counts.get(node.target.id, 0) + 2

    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if assign_counts.get(name, 0) == 1:
                env[name] = _eval_static_path_expr(node.value, env)

    write_targets: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in ("write_text", "write_bytes"):
            resolved_expr = _eval_static_path_expr(func.value, env)
            if resolved_expr is None:
                return False
            write_targets.append(resolved_expr)
            continue
        is_builtin_open = isinstance(func, ast.Name) and func.id == "open"
        is_io_open = (
            isinstance(func, ast.Attribute)
            and func.attr == "open"
            and isinstance(func.value, ast.Name)
            and func.value.id == "io"
        )
        is_path_open = isinstance(func, ast.Attribute) and func.attr == "open" and not is_io_open
        if is_builtin_open or is_io_open or is_path_open:
            mode_node: ast.AST | None = None
            target_node: ast.AST | None = None
            if is_path_open:
                target_node = func.value
                if node.args:
                    mode_node = node.args[0]
            else:
                if node.args:
                    target_node = node.args[0]
                if len(node.args) >= 2:
                    mode_node = node.args[1]
            for kw in node.keywords:
                if kw.arg == "mode":
                    mode_node = kw.value
                elif kw.arg == "file" and not is_path_open and target_node is None:
                    target_node = kw.value
            if mode_node is None:
                # Default open() mode is read-only.
                continue
            if not (isinstance(mode_node, ast.Constant) and isinstance(mode_node.value, str)):
                return False
            if not _INLINE_PY_WRITE_OPEN_MODE_RE.search(mode_node.value):
                continue
            if target_node is None:
                return False
            resolved_expr = _eval_static_path_expr(target_node, env)
            if resolved_expr is None:
                return False
            write_targets.append(resolved_expr)

    if not write_targets:
        return False

    for raw_target in write_targets:
        cleaned = raw_target.strip()
        if not cleaned or _PATH_TRAVERSAL_SEG_RE.search(cleaned):
            return False
        if not _is_abs_path_cross_platform(cleaned):
            return False
        resolved_path = _resolve_target_path(cleaned, ws_root)
        if resolved_path is None:
            return False
        if ws_root is not None and _path_is_within(resolved_path, ws_root):
            return False
        if not any(_path_is_within(resolved_path, d) for d in allowed_dirs):
            return False
    return True


def _detect_shell_file_write_bypass(
    cmd_text: str,
    allowed_globs: list[str],
    ws_root: Path | None,
    *,
    allowed_dirs: list[Path] | None = None,
) -> str | None:
    """Return offending target path if `cmd_text` directly writes a non-allowed file via shell."""
    if not cmd_text:
        return None

    def _is_disallowed(raw_target: str) -> str | None:
        cleaned = _shell_split.strip_shell_quotes(raw_target.strip())
        if not cleaned or cleaned.startswith("&"):
            return None
        if cleaned.lower() in _IGNORED_REDIRECT_TARGETS:
            return None
        if is_allowed_coordinator_path(cleaned, allowed_globs, ws_root, allowed_dirs=allowed_dirs):
            return None
        return cleaned

    def _is_allowed_temp_redirect(cmd_prefix: str, raw_target: str) -> bool:
        cleaned = _shell_split.strip_shell_quotes(raw_target.strip())
        if not cleaned or _PATH_TRAVERSAL_SEG_RE.search(cleaned):
            return False
        if not _TEMP_REDIRECT_TARGET_RE.match(cleaned):
            return False
        return bool(_READ_ONLY_REDIRECT_CMD_RE.match(cmd_prefix))

    for raw_cmd in _expand_command_candidates(cmd_text):
        # Strip PowerShell multi-line here-strings (@"..."@ and @'...'@) before splitting
        # on newlines/semicolons so body text (e.g. '>', '->', '=>', '=') is not misparsed
        # as shell redirects, while preserving commands after the closing "@ or '@.
        sanitized_cmd = _shell_split.normalize_ps_command(_PS_HERE_STRING_RE.sub("", raw_cmd))

        for seg in _split_segments(sanitized_cmd):
            stripped = seg.strip()
            if not stripped:
                continue
            low = stripped.lower()
            if low.startswith(_SHELL_WRITE_SKIP_PREFIXES) or _PYTEST_MOD_PREFIX_RE.match(stripped):
                continue

            m_ps = _PS_WRITE_CMDLET_RE.match(stripped) or _PS_NEW_ITEM_VALUE_RE.match(stripped)
            if m_ps:
                target_tok = _extract_ps_write_target(m_ps.group(1))
                if target_tok:
                    bad = _is_disallowed(target_tok)
                    if bad:
                        return bad
                continue

            m_tee = _TEE_CMD_RE.match(stripped)
            if m_tee:
                bad = _is_disallowed(m_tee.group("val"))
                if bad:
                    return bad
                continue

            m_heredoc = _CAT_HEREDOC_REDIRECT_RE.search(stripped)
            if m_heredoc:
                bad = _is_disallowed(m_heredoc.group("val"))
                if bad:
                    return bad
                continue

            if _INLINE_PY_CMD_RE.match(stripped) and _INLINE_PY_WRITE_RE.search(stripped):
                if not _is_safe_ops_only_inline_py_write(stripped, ws_root, allowed_dirs):
                    return "<inline-python-write>"
                continue

            # Strip quoted strings before scanning for shell `>` / `>>` redirects
            # so arguments like `rg 'a > b'`, `echo 'x > y'`, or `python -c "print(i>=0)"`
            # don't false-positive, while keeping real redirects outside quotes enforced.
            unquoted = _READONLY_QUOTED_STR_RE.sub(" ", stripped)
            if _shell_split.is_python_redirect_or_comparison(stripped) and ">" not in unquoted:
                continue
            for m_red in _SHELL_REDIRECT_RE.finditer(unquoted):
                target = m_red.group("val")
                cmd_prefix = unquoted[: m_red.start()]
                if _is_allowed_temp_redirect(cmd_prefix, target):
                    continue
                bad = _is_disallowed(target)
                if bad:
                    return bad

    return None


def _detect_l3_launch(cmd_text: str) -> bool:
    """Return True when a command launches an L3 conversation via org_bus."""
    for val in _iter_bus_launch_level_values(cmd_text):
        m = _DEPTH_LEVEL_RE.match(val)
        if m and int(m.group("num")) == 3:
            return True
    return False


def _is_l3_delegation_call(
    tool_name: str,
    args: dict[str, Any],
    *,
    l2_enforce_mode: str = "nudge",
) -> tuple[bool, bool]:
    """Return `(is_delegation, is_verifier)` for an L2 tool call.

    In `strict` mode, ONLY `org_bus` `--level L3` launches count as L3 delegations
    (`invoke_subagent` and `swarm:add` do NOT unlock direct L2 edits).
    """
    strict = str(l2_enforce_mode or "nudge").strip().lower() == "strict"
    if not strict:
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
        "unbranched_cmd_steps": 0,
        "child_launches": 0,
        "launch_one_calls": 0,
        "subagent_spawns": 0,
    }


def _l2_temp_state_path(payload: dict[str, Any]) -> Path:
    raw_cid = _extract_caller_id(payload)
    if raw_cid:
        safe_id = _hook_envelope.safe_cid(raw_cid)[:64] or "default"
        return Path(tempfile.gettempdir()) / f"fractalpus_topology_l2_{safe_id}.json"
    ws_key = ""
    cwd_val = payload.get("cwd")
    if isinstance(cwd_val, str) and cwd_val.strip():
        ws_key = cwd_val.strip()
    else:
        ws_paths = payload.get("workspacePaths")
        if isinstance(ws_paths, list):
            for item in ws_paths:
                if isinstance(item, str) and item.strip():
                    ws_key = item.strip()
                    break
    if ws_key:
        norm_ws = _strip_extended_length_prefix(ws_key).rstrip("/").lower()
        ws_hash = hashlib.sha256(norm_ws.encode("utf-8")).hexdigest()[:12]
        return Path(tempfile.gettempdir()) / f"fractalpus_topology_l2_default_{ws_hash}.json"
    return Path(tempfile.gettempdir()) / "fractalpus_topology_l2_default.json"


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
    for int_key in (
        "l3_delegations",
        "unbranched_cmd_steps",
        "child_launches",
        "launch_one_calls",
        "subagent_spawns",
    ):
        val = raw.get(int_key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            state[int_key] = val
    if isinstance(raw.get("verifier_spawned"), bool):
        state["verifier_spawned"] = raw["verifier_spawned"]
    if isinstance(raw.get("pending_nudge"), bool):
        state["pending_nudge"] = raw["pending_nudge"]
    return state


def _l2_state_freshness_key(state: dict[str, Any], mtime_ns: int) -> tuple[int, int, int, int, int, int]:
    """Rank sidecar candidates so a fresher fallback beats a stale primary."""
    return (
        len(state.get("edited_files") or []),
        int(state.get("l3_delegations") or 0) + int(state.get("child_launches") or 0) + int(state.get("subagent_spawns") or 0),
        int(state.get("unbranched_cmd_steps") or 0) + int(state.get("launch_one_calls") or 0),
        1 if state.get("verifier_spawned") else 0,
        int(mtime_ns),
        1 if state.get("pending_nudge") else 0,
    )


def _load_l2_state(payload: dict[str, Any]) -> dict[str, Any]:
    primary = _l2_state_path(payload)
    candidates: list[Path] = [primary]
    temp_path = _l2_temp_state_path(payload)
    if temp_path != primary and _extract_caller_id(payload):
        candidates.append(temp_path)

    best_state: dict[str, Any] | None = None
    best_key: tuple[int, int, int, int, int, int] | None = None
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


def _l2_state_lock_path(payload: dict[str, Any]) -> Path:
    primary = _l2_state_path(payload)
    return primary.with_suffix(primary.suffix + ".lock")


@contextmanager
def _l2_state_lock(lock_path: Path, timeout_s: float = 2.0) -> Iterator[None]:
    """Cross-process bounded file lock (msvcrt on Windows, fcntl on POSIX); fails closed on timeout."""
    fh = None
    locked = False
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + max(0.05, float(timeout_s))
        delay = 0.005
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    if fh is None:
                        fh = open(lock_path, "a+b")
                    fh.seek(0, os.SEEK_END)
                    if fh.tell() == 0:
                        fh.write(b"\0")
                        fh.flush()
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except (PermissionError, OSError):
                    if fh is not None:
                        try:
                            fh.close()
                        except (PermissionError, OSError):
                            pass
                        fh = None
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(delay * random.uniform(0.5, 1.5))
                    delay = min(0.05, delay * 1.5)
        else:
            import fcntl

            while True:
                try:
                    if fh is None:
                        fh = open(lock_path, "a+b")
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except (PermissionError, OSError):
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(delay * random.uniform(0.5, 1.5))
                    delay = min(0.05, delay * 1.5)
        if not locked:
            raise TimeoutError(f"Timed out acquiring topology state lock: {lock_path}")
        yield
    finally:
        if fh is not None:
            if locked:
                try:
                    if os.name == "nt":
                        import msvcrt

                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except (PermissionError, OSError):
                    pass
            try:
                fh.close()
            except (PermissionError, OSError):
                pass


def _atomic_write_json(path: Path, data: dict[str, Any], *, max_attempts: int = 8) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".topo_l2_", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        last_err: OSError | None = None
        for attempt in range(max(1, int(max_attempts))):
            try:
                os.replace(tmp_path, path)
                return
            except (PermissionError, OSError) as exc:
                last_err = exc
                if attempt + 1 >= max_attempts:
                    raise
                time.sleep(min(0.05, 0.005 * (attempt + 1)))
        if last_err is not None:
            raise last_err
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


def _modify_l2_state(
    payload: dict[str, Any],
    mutator: Callable[[dict[str, Any]], tuple[bool, _T]],
) -> tuple[dict[str, Any], _T]:
    """Perform a cross-process locked read-modify-write cycle on L2 sidecar state."""
    primary_lock = _l2_state_lock_path(payload)
    try:
        primary_lock.parent.mkdir(parents=True, exist_ok=True)
        lock_path = primary_lock
    except OSError:
        temp_path = _l2_temp_state_path(payload)
        lock_path = temp_path.with_suffix(temp_path.suffix + ".lock")
    with _l2_state_lock(lock_path):
        state = _load_l2_state(payload)
        should_save, result = mutator(state)
        if should_save:
            _save_l2_state(payload, state)
        return state, result


def _matches_any_glob(
    path_str: str,
    globs: list[str] | tuple[str, ...],
    ws_root: Path | None,
) -> bool:
    """Return True if `path_str` matches any glob in `globs`."""
    candidates = _candidate_paths(path_str, ws_root)
    if not candidates:
        return False
    compiled = [_compile_glob(g) for g in globs if isinstance(g, str) and g.strip()]
    for pat in compiled:
        for cand in candidates:
            if pat.match(cand):
                return True
    return False


def _is_critical_governance_path(path_str: str, ws_root: Path | None) -> bool:
    """Return True if `path_str` matches a critical governance or hook file."""
    return _matches_any_glob(path_str, _CRITICAL_GOVERNANCE_GLOBS, ws_root)


def _resolve_shift_card_dict(payload: dict[str, Any], ws_root: Path | None) -> dict[str, Any] | None:
    """Resolve the caller's shift card dictionary via `pcp_engine.resolve_shift_card`."""
    conv_id = _extract_caller_id(payload)
    art_dir = payload.get("artifactDirectoryPath")
    art_path = Path(art_dir) if isinstance(art_dir, str) and art_dir.strip() else None
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else (str(ws_root) if ws_root else None)
    ws_paths = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else None
    try:
        result = _get_pcp_engine().resolve_shift_card(
            conversation_id=conv_id,
            artifact_dir=art_path,
            cwd=cwd,
            workspace_paths=ws_paths,
        )
        card = result[0] if isinstance(result, tuple) and result else result
        return card if isinstance(card, dict) else None
    except Exception:
        return None


def _resolve_sniper_context(payload: dict[str, Any], ws_root: Path | None) -> tuple[bool, list[str]]:
    """Return `(is_sniper, sniper_files)` from payload and/or shift card.

    Recognizes explicit `sniper: true` as well as `role == "sniper"` (or
    `composable_role == "sniper"`, case-insensitive). An explicit
    `payload["sniper"] is False` override always disables sniper mode.
    """
    if payload.get("sniper") is False:
        return False, []
    card = _resolve_shift_card_dict(payload, ws_root)
    payload_role = str(payload.get("role") or "").strip().lower()
    payload_comp_role = str(payload.get("composable_role") or "").strip().lower()
    card_role = str(card.get("role") or "").strip().lower() if isinstance(card, dict) else ""
    card_comp_role = str(card.get("composable_role") or "").strip().lower() if isinstance(card, dict) else ""
    is_sniper = (
        payload.get("sniper") is True
        or payload_role == "sniper"
        or payload_comp_role == "sniper"
        or (
            payload.get("sniper") is None
            and isinstance(card, dict)
            and (
                card.get("sniper") is True
                or card_role == "sniper"
                or card_comp_role == "sniper"
            )
        )
    )
    if not is_sniper:
        return False, []
    raw_files = payload.get("sniper_files")
    if not isinstance(raw_files, list) and isinstance(card, dict):
        raw_files = card.get("sniper_files")
    sniper_files = [
        str(f).strip() for f in (raw_files or []) if isinstance(f, str) and str(f).strip()
    ] if isinstance(raw_files, list) else []
    return True, sniper_files


def _resolve_is_sniper(payload: dict[str, Any], ws_root: Path | None) -> bool:
    """Return True if payload or caller's shift card indicates sniper mode."""
    is_sniper, _ = _resolve_sniper_context(payload, ws_root)
    return is_sniper


def _resolve_velocity_tier(payload: dict[str, Any], ws_root: Path | None) -> str:
    """Resolve Adaptive Velocity Gearing tier: 'S', 'M', or 'L' (default 'L')."""
    card = _resolve_shift_card_dict(payload, ws_root)
    raw_tier = str(payload.get("tier") or (card.get("tier") if isinstance(card, dict) else "") or "").strip().upper()
    if raw_tier == "S" or _resolve_is_sniper(payload, ws_root):
        return "S"
    if (
        raw_tier == "M"
        or payload.get("single_slice") is True
        or (isinstance(card, dict) and card.get("single_slice") is True)
    ):
        return "M"
    return "L"


def _is_cos_role_value(val: Any) -> bool:
    """Return True if `val` normalizes to `chief_of_staff` (case-insensitive, `-` -> `_`)."""
    return str(val or "").strip().lower().replace("-", "_") == "chief_of_staff"


def _resolve_is_chief_of_staff(payload: dict[str, Any], ws_root: Path | None) -> bool:
    """Return True if payload or a non-default shift card has role `chief_of_staff` / `chief-of-staff`."""
    if _is_cos_role_value(payload.get("role")) or _is_cos_role_value(payload.get("composable_role")):
        return True
    conv_id = _extract_caller_id(payload)
    art_dir = payload.get("artifactDirectoryPath")
    art_path = Path(art_dir) if isinstance(art_dir, str) and art_dir.strip() else None
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else (str(ws_root) if ws_root else None)
    ws_paths = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else None
    try:
        result = _get_pcp_engine().resolve_shift_card(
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
        if source != "interactive_default" and isinstance(card, dict):
            if _is_cos_role_value(card.get("role")) or _is_cos_role_value(card.get("composable_role")):
                return True
    except Exception:
        return False
    return False


_COS_FRACTALPUS_SUBCMDS = (
    r"(?:board|bus|borax|status|version|models|config|metrics|vitals|train|doctor|"
    r"gear|ship|release|upgrade|install|init|capabilities|fleet|crosscheck|watch|top|"
    r"peer-review|rsi)"
)
_COS_FP_BIN = (
    r'(?:"(?:[^"]*[/\\])?fractalpus(?:\.exe)?"'
    r'|\'(?:[^\']*[/\\])?fractalpus(?:\.exe)?\''
    r'|(?:[^\s"\']*[/\\])?fractalpus(?:\.exe)?)'
)
_COS_PY_BIN = (
    r'(?:"(?:[^"]*[/\\])?(?:python3?|py)(?:\.exe)?"'
    r'|\'(?:[^\']*[/\\])?(?:python3?|py)(?:\.exe)?\''
    r'|(?:[^\s"\']*[/\\])?(?:python3?|py)(?:\.exe)?)'
)
_COS_PY_OPTS = r"(?:-(?:[BuEsSIOvqbPd]+|3(?:\.\d+)?|[WX]\s+\S+)\s+)*"
_COS_PY_SCRIPTS = (
    r"(?:org_bus|org_vitals|borax|borax_stub_audit|anti_theater_guard|"
    r"check_public_hygiene|check_release_parity|clean_room_acceptance|"
    r"live_activation_verify|oss_shield_check|behavioral_crosscheck|"
    r"merge_train|fractalpus_cli|quick_onboard|board|gh_board|ci_router|"
    r"release|bump_version|version_bump|fractal_topology_guard)"
)
_COS_PY_SCRIPT_ARG = (
    rf'(?:"(?:[^"]*[/\\])?{_COS_PY_SCRIPTS}\.py"'
    rf'|\'(?:[^\']*[/\\])?{_COS_PY_SCRIPTS}\.py\''
    rf'|(?:[^\s"\']*[/\\])?{_COS_PY_SCRIPTS}\.py)'
)

_GIT_PATH_VAL = r'(?:"[^"]*"|\'[^\']*\'|[^\s;&|"\']+)'
_GIT_CFG_VAL = r'(?:"[^"]*"|\'[^\']*\'|[^\s;&|"\'=]+(?:=(?:"[^"]*"|\'[^\']*\'|[^\s;&|"\']+))?)'
_GIT_GLOBAL_OPTS = (
    rf"(?:(?:"
    rf"-C\s+{_GIT_PATH_VAL}"
    rf"|-c\s+{_GIT_CFG_VAL}"
    rf"|--(?:git-dir|work-tree|namespace|exec-path|super-prefix|config-env)(?:=|\s+){_GIT_PATH_VAL}"
    rf"|--(?:no-pager|paginate|bare|no-replace-objects|literal-pathspecs|glob-pathspecs|noglob-pathspecs|icase-pathspecs|no-optional-locks|no-lazy-fetch)"
    rf"|-p"
    rf")\s+)*"
)

_COS_OPS_CMD_RE = re.compile(
    rf"^(?:(?:set-location|cd|pushd|popd|rg|pytest|ls|dir|cat|type|head|tail|pwd|whoami|echo|write-output|write-host|"
    rf"select-string|select-object|sort-object|format-table|format-list|convertfrom-json|convertto-json|out-string|"
    rf"get-content|get-childitem|get-item|test-path|measure-object)(?:\s|$)|"
    rf"gh\s+(?:pr\s+(?:merge|view|checks|list)|issue|run|release)(?:\s|$)|"
    rf"git\s+{_GIT_GLOBAL_OPTS}(?:pull(?:\s+[^;&|]+)?\s+--ff-only|pull\s+--ff-only|tag|worktree\s+(?:remove|prune|list)|branch\s+-D|status|log|diff|show|rev-parse|add|commit|push)(?:\s|$)|"
    rf"{_COS_FP_BIN}\s+{_COS_FRACTALPUS_SUBCMDS}(?:\s|$)|"
    rf"{_COS_PY_BIN}\s+{_COS_PY_OPTS}(?:"
    rf"-m\s+(?:pytest|scripts\.org_bus|fractalpus\.rsi\.immutable_rails|fractalpus(?:\.cli)?\s+{_COS_FRACTALPUS_SUBCMDS})"
    rf"|{_COS_PY_SCRIPT_ARG}"
    rf")(?:\s|$))",
    re.IGNORECASE,
)

_QUOTED_MSG_ARG_RE = re.compile(
    r"((?:--body|--title|--message|-m|-b|-t)(?:\s+|=))(?:\"(?:\\.|[^\"\\])*\"|'[^']*')",
    re.IGNORECASE,
)

_GIT_PUSH_RE = re.compile(rf"\bgit\s+{_GIT_GLOBAL_OPTS}push\b(?P<args>[^\r\n]*)", re.IGNORECASE)
_GIT_PUSH_ORIGIN_TAG_RE = re.compile(
    rf"\bgit\s+{_GIT_GLOBAL_OPTS}push(?:\s+(?:-u|--set-upstream))?\s+origin\s+"
    rf"(?:(?:refs/tags/)?v[^\s:;&|]+|(?:refs/heads/)?(?:release/[^\s:;&|]+|chore/release-[^\s:;&|]+))\s*$",
    re.IGNORECASE,
)
_GIT_PUSH_DELETE_BRANCH = r"(?!-)(?!.*\.\.)(?!.*(?:/\.|\.$|\.lock$))[A-Za-z0-9._/-]+"
_GIT_PUSH_ORIGIN_DELETE_RE = re.compile(
    rf"^\s*git\s+{_GIT_GLOBAL_OPTS}push\s+"
    rf"(?:origin\s+(?:--delete|-d)|(?:--delete|-d)\s+origin)\s+"
    rf"(?P<del_branch>{_GIT_PUSH_DELETE_BRANCH})\s*$",
    re.IGNORECASE,
)
_GIT_PUSH_FORBIDDEN_RE = re.compile(
    r"(?:--force(?:-with-lease|-if-includes)?|(?:^|\s)-[a-zA-Z]*f[a-zA-Z]*\b|\b(?:main|master)\b|:)",
    re.IGNORECASE,
)
_PROTECTED_BRANCH_NAMES: frozenset[str] = frozenset({"main", "master", "head"})

_COS_MAX_WRAPPER_DEPTH = 6
_COS_ASSIGN_RE = re.compile(r"^\s*\$[A-Za-z_][A-Za-z0-9_]*\s*=(?!=)(?P<rhs>.*)$", re.DOTALL)
_COS_FOREACH_RE = re.compile(r"^foreach-object(?=\s|\{|$)", re.IGNORECASE)
_COS_WHERE_RE = re.compile(r"^where-object(?=\s|\{|$)", re.IGNORECASE)
_COS_IF_KW_RE = re.compile(r"^(?:if|elseif)(?=\s|\()", re.IGNORECASE)
_COS_ELSE_KW_RE = re.compile(r"^else(?=\s|\{|$)", re.IGNORECASE)
_COS_UNSAFE_CMD_WORD_RE = re.compile(
    r"(?<![A-Za-z0-9_./\\-])"
    r"(?:invoke-expression|iex|set-content|add-content|out-file|new-item|remove-item|"
    r"clear-content|copy-item|move-item|rename-item|set-item|tee-object)"
    r"(?![A-Za-z0-9_./\\-])",
    re.IGNORECASE,
)
_COS_PS_VAR_ATOM_RE = re.compile(
    r"^\$(?:\?|\$|\^|env:[A-Za-z_][A-Za-z0-9_]*|[A-Za-z_][A-Za-z0-9_]*)"
    r"(?:\.[A-Za-z_][A-Za-z0-9_]*)*$",
    re.IGNORECASE,
)
_COS_NUM_ATOM_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_COS_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_COS_COMP_OPS: frozenset[str] = frozenset({
    "-eq", "-ne", "-gt", "-lt", "-ge", "-le",
    "-ceq", "-cne", "-cgt", "-clt", "-cge", "-cle",
    "-ieq", "-ine", "-igt", "-ilt", "-ige", "-ile",
    "-like", "-notlike", "-clike", "-cnotlike", "-ilike", "-inotlike",
    "-match", "-notmatch", "-cmatch", "-cnotmatch", "-imatch", "-inotmatch",
    "-in", "-notin", "-contains", "-notcontains",
    "-cin", "-cnotin", "-ccontains", "-cnotcontains",
    "-iin", "-inotin", "-icontains", "-inotcontains",
})
_COS_LOGIC_OPS: frozenset[str] = frozenset({"-and", "-or", "-xor"})


def _strip_quoted_msg_args(cmd_text: str) -> str:
    """Replace quoted values for message/body/title flags with empty quotes."""
    if not cmd_text:
        return cmd_text

    def _repl(match: re.Match[str]) -> str:
        prefix = match.group(1)
        full = match.group(0)
        quote = full[len(prefix)]
        return f"{prefix}{quote}{quote}"

    return _QUOTED_MSG_ARG_RE.sub(_repl, cmd_text)


def _has_cos_unsafe_syntax(text: str) -> bool:
    """Return True if `text` contains `$(...)` subshells, unquoted redirects, or unsafe cmdlets."""
    if not text:
        return False
    n = len(text)
    i = 0
    in_single = False
    in_double = False
    unquoted: list[str] = []
    while i < n:
        ch = text[i]
        if in_single:
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "`" and i + 1 < n:
                i += 2
                continue
            if ch == "\\" and i + 1 < n and text[i + 1] in ('"', "\\"):
                i += 2
                continue
            if ch == "$" and i + 1 < n and text[i + 1] == "(":
                return True
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "`" and i + 1 < n:
            i += 2
            continue
        if ch == "\\" and i + 1 < n and text[i + 1] in ("'", '"', "\\", "`"):
            i += 2
            continue
        if ch == "$" and i + 1 < n and text[i + 1] == "(":
            return True
        if (
            ch == "2"
            and i + 3 < n
            and text[i : i + 4] == "2>&1"
            and (i == 0 or not text[i - 1].isalnum())
            and (i + 4 == n or text[i + 4] in " \t\r\n;|&)")
        ):
            unquoted.append(" ")
            i += 4
            continue
        if ch == ">":
            return True
        if ch == "'":
            in_single = True
            unquoted.append(" ")
            i += 1
            continue
        if ch == '"':
            in_double = True
            unquoted.append(" ")
            i += 1
            continue
        unquoted.append(ch)
        i += 1
    return _COS_UNSAFE_CMD_WORD_RE.search("".join(unquoted)) is not None


def _split_cos_segments(text: str) -> list[str] | None:
    """Split command text at depth-0 `;`, `|`, `||`, `&&`, and newlines.

    Respects quotes, escapes, PowerShell comments, and keeps `(...)` / `{...}`
    balanced and intact. Returns `None` on unbalanced quotes, parens, or braces.
    """
    segments: list[str] = []
    buf: list[str] = []
    n = len(text)
    i = 0
    in_single = False
    in_double = False
    paren_depth = 0
    brace_depth = 0

    def _flush() -> None:
        seg = "".join(buf).strip()
        if seg:
            segments.append(seg)
        buf.clear()

    while i < n:
        ch = text[i]
        if in_single:
            buf.append(ch)
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            if ch in ("`", "\\") and i + 1 < n:
                buf.append(ch)
                buf.append(text[i + 1])
                i += 2
                continue
            buf.append(ch)
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "`" and i + 1 < n:
            buf.append(ch)
            buf.append(text[i + 1])
            i += 2
            continue
        if ch == "\\" and i + 1 < n and text[i + 1] in ("'", '"', ";", "|", "&", "\\", "(", ")", "{", "}", "\n"):
            buf.append(ch)
            buf.append(text[i + 1])
            i += 2
            continue
        if ch == "#" and (i == 0 or text[i - 1].isspace() or text[i - 1] in ";|(&{"):
            while i < n and text[i] not in ("\r", "\n"):
                i += 1
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        if ch == "(":
            paren_depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ")":
            paren_depth -= 1
            if paren_depth < 0:
                return None
            buf.append(ch)
            i += 1
            continue
        if ch == "{":
            brace_depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == "}":
            brace_depth -= 1
            if brace_depth < 0:
                return None
            buf.append(ch)
            i += 1
            continue
        if paren_depth == 0 and brace_depth == 0:
            if ch == "\r":
                _flush()
                i += 2 if i + 1 < n and text[i + 1] == "\n" else 1
                continue
            if ch in ("\n", ";"):
                _flush()
                i += 1
                continue
            if ch == "|":
                _flush()
                i += 2 if i + 1 < n and text[i + 1] == "|" else 1
                continue
            if ch == "&" and i + 1 < n and text[i + 1] == "&":
                _flush()
                i += 2
                continue
        buf.append(ch)
        i += 1

    if in_single or in_double or paren_depth != 0 or brace_depth != 0:
        return None
    _flush()
    return segments


def _extract_balanced_block(text: str, start: int, open_ch: str, close_ch: str) -> tuple[str, int] | None:
    """Extract balanced `(inner)` or `{inner}` starting at `start`, returning `(inner, next_idx)`."""
    n = len(text)
    if start >= n or text[start] != open_ch:
        return None
    depth = 0
    in_single = False
    in_double = False
    i = start
    while i < n:
        ch = text[i]
        if in_single:
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            if ch in ("`", "\\") and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "`" and i + 1 < n:
            i += 2
            continue
        if ch == "\\" and i + 1 < n and text[i + 1] in ("'", '"', "\\", open_ch, close_ch):
            i += 2
            continue
        if ch == "#" and (i == 0 or text[i - 1].isspace() or text[i - 1] in ";|(&{"):
            while i < n and text[i] not in ("\r", "\n"):
                i += 1
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return text[start + 1 : i], i + 1
        i += 1
    return None


def _split_top_level_by_char(text: str, sep: str) -> list[str] | None:
    """Split `text` on `sep` at quote/paren/brace depth 0, or None on imbalance."""
    parts: list[str] = []
    buf: list[str] = []
    n = len(text)
    i = 0
    in_single = False
    in_double = False
    paren_depth = 0
    brace_depth = 0
    while i < n:
        ch = text[i]
        if in_single:
            buf.append(ch)
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            if ch in ("`", "\\") and i + 1 < n:
                buf.append(ch)
                buf.append(text[i + 1])
                i += 2
                continue
            buf.append(ch)
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "`" and i + 1 < n:
            buf.append(ch)
            buf.append(text[i + 1])
            i += 2
            continue
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch == "(":
            paren_depth += 1
        elif ch == ")":
            paren_depth -= 1
            if paren_depth < 0:
                return None
        elif ch == "{":
            brace_depth += 1
        elif ch == "}":
            brace_depth -= 1
            if brace_depth < 0:
                return None
        elif ch == sep and paren_depth == 0 and brace_depth == 0:
            parts.append("".join(buf).strip())
            buf.clear()
            i += 1
            continue
        buf.append(ch)
        i += 1
    if in_single or in_double or paren_depth != 0 or brace_depth != 0:
        return None
    parts.append("".join(buf).strip())
    return parts


def _split_top_level_logic_ops(expr: str) -> list[str] | None:
    """Split a PowerShell condition expression on top-level `-and`/`-or`/`-xor`."""
    parts: list[str] = []
    buf: list[str] = []
    n = len(expr)
    i = 0
    in_single = False
    in_double = False
    paren_depth = 0
    brace_depth = 0
    while i < n:
        ch = expr[i]
        if in_single:
            buf.append(ch)
            if ch == "'":
                if i + 1 < n and expr[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            if ch in ("`", "\\") and i + 1 < n:
                buf.append(ch)
                buf.append(expr[i + 1])
                i += 2
                continue
            buf.append(ch)
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "`" and i + 1 < n:
            buf.append(ch)
            buf.append(expr[i + 1])
            i += 2
            continue
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch == "(":
            paren_depth += 1
        elif ch == ")":
            paren_depth -= 1
            if paren_depth < 0:
                return None
        elif ch == "{":
            brace_depth += 1
        elif ch == "}":
            brace_depth -= 1
            if brace_depth < 0:
                return None
        elif ch == "-" and paren_depth == 0 and brace_depth == 0:
            prev_ok = i == 0 or expr[i - 1].isspace() or expr[i - 1] == ")"
            if prev_ok:
                m = re.match(r"^-(?:and|or|xor)(?=\s|\(|$)", expr[i:], re.IGNORECASE)
                if m:
                    parts.append("".join(buf).strip())
                    buf.clear()
                    i += m.end()
                    continue
        buf.append(ch)
        i += 1
    if in_single or in_double or paren_depth != 0 or brace_depth != 0:
        return None
    parts.append("".join(buf).strip())
    return parts


def _is_safe_ps_quoted_literal(tok: str) -> bool:
    """Return True if `tok` is a single balanced quoted string literal without `$(` subshells."""
    if len(tok) < 2:
        return False
    quote = tok[0]
    if quote == "'":
        if tok[-1] != "'":
            return False
        i = 1
        while i < len(tok) - 1:
            if tok[i] == "'":
                if i + 1 < len(tok) - 1 and tok[i + 1] == "'":
                    i += 2
                    continue
                return False
            i += 1
        return True
    if quote == '"':
        if tok[-1] != '"':
            return False
        i = 1
        while i < len(tok) - 1:
            if tok[i] in ("`", "\\") and i + 1 < len(tok) - 1:
                i += 2
                continue
            if tok[i] == "$" and i + 1 < len(tok) and tok[i + 1] == "(":
                return False
            if tok[i] == '"':
                return False
            i += 1
        return True
    return False


def _is_safe_ps_atom(tok: str, depth: int) -> bool:
    """Return True if `tok` is a safe PowerShell value atom (var, literal, array, or safe sub-expr)."""
    if depth > _COS_MAX_WRAPPER_DEPTH:
        return False
    s = tok.strip()
    if not s:
        return False
    if _COS_PS_VAR_ATOM_RE.match(s) or _COS_NUM_ATOM_RE.match(s):
        return True
    if _is_safe_ps_quoted_literal(s):
        return True
    if s.startswith("@("):
        blk = _extract_balanced_block(s, 1, "(", ")")
        if blk is None or s[blk[1] :].strip():
            return False
        inner = blk[0].strip()
        if not inner:
            return True
        items = _split_top_level_by_char(inner, ",")
        if items is None:
            return False
        return all(_is_safe_ps_atom(item, depth + 1) for item in items if item)
    if s.startswith("("):
        blk = _extract_balanced_block(s, 0, "(", ")")
        if blk is not None and not s[blk[1] :].strip():
            return _is_safe_cos_condition(blk[0], depth + 1)
    return False


def _tokenize_ps_expr(expr: str) -> list[str] | None:
    """Tokenize a simple PowerShell expression keeping quotes, `(...)`, and `@(...)` grouped."""
    tokens: list[str] = []
    n = len(expr)
    i = 0
    while i < n:
        while i < n and expr[i].isspace():
            i += 1
        if i >= n:
            break
        start = i
        ch = expr[i]
        if ch == "'":
            i += 1
            while i < n:
                if expr[i] == "'":
                    if i + 1 < n and expr[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            else:
                return None
            tokens.append(expr[start:i])
            continue
        if ch == '"':
            i += 1
            while i < n:
                if expr[i] in ("`", "\\") and i + 1 < n:
                    i += 2
                    continue
                if expr[i] == '"':
                    i += 1
                    break
                i += 1
            else:
                return None
            tokens.append(expr[start:i])
            continue
        if ch == "@" and i + 1 < n and expr[i + 1] == "(":
            blk = _extract_balanced_block(expr, i + 1, "(", ")")
            if blk is None:
                return None
            tokens.append(expr[start : blk[1]])
            i = blk[1]
            continue
        if ch == "(":
            blk = _extract_balanced_block(expr, i, "(", ")")
            if blk is None:
                return None
            tokens.append(expr[start : blk[1]])
            i = blk[1]
            continue
        if ch in ("{", "}", ";", "|"):
            return None
        while i < n and not expr[i].isspace() and expr[i] not in ("(", ")", "{", "}", ";", "|", "'", '"'):
            i += 1
        tokens.append(expr[start:i])
    return tokens


def _is_safe_cos_condition(expr: str, depth: int) -> bool:
    """Validate a PowerShell `if`/`elseif`/`Where-Object` condition expression fail-closed."""
    if depth > _COS_MAX_WRAPPER_DEPTH:
        return False
    s = expr.strip()
    if not s or _has_cos_unsafe_syntax(s):
        return False
    # Reject top-level command separators inside conditions.
    top_parts = _split_cos_segments(s)
    if top_parts is None or len(top_parts) != 1:
        return False
    logic_parts = _split_top_level_logic_ops(s)
    if logic_parts is None:
        return False
    if len(logic_parts) > 1:
        if any(not p for p in logic_parts):
            return False
        return all(_is_safe_cos_condition(p, depth + 1) for p in logic_parts)

    m_not = re.match(r"^(?:-not(?=\s|\()|!)\s*(.+)$", s, re.IGNORECASE | re.DOTALL)
    if m_not:
        return _is_safe_cos_condition(m_not.group(1), depth + 1)

    if s.startswith("("):
        blk = _extract_balanced_block(s, 0, "(", ")")
        if blk is not None and not s[blk[1] :].strip():
            return _is_safe_cos_condition(blk[0], depth + 1)

    tokens = _tokenize_ps_expr(s)
    if tokens:
        if len(tokens) == 1 and _is_safe_ps_atom(tokens[0], depth + 1):
            return True
        if (
            len(tokens) == 3
            and _is_safe_ps_atom(tokens[0], depth + 1)
            and tokens[1].lower() in _COS_COMP_OPS
            and _is_safe_ps_atom(tokens[2], depth + 1)
        ):
            return True

    # Fallback: allow a single non-assignment exempt CoS command (e.g. `Test-Path $wt`).
    if _COS_ASSIGN_RE.match(s):
        return False
    if any(ch in s for ch in ("{", "}")):
        return False
    return _is_exempt_cos_ops_cmd(s, _depth=depth + 1)


def _is_safe_cos_assignment_rhs(rhs: str, depth: int) -> bool:
    """Validate the right-hand side of a PowerShell `$var = <rhs>` statement."""
    if depth > _COS_MAX_WRAPPER_DEPTH:
        return False
    s = rhs.strip()
    if not s or _has_cos_unsafe_syntax(s):
        return False
    if _is_safe_ps_atom(s, depth + 1):
        return True
    if _COS_ASSIGN_RE.match(s):
        return False
    if s.startswith("("):
        blk = _extract_balanced_block(s, 0, "(", ")")
        if blk is not None and not s[blk[1] :].strip():
            inner = blk[0].strip()
            return _is_safe_cos_assignment_rhs(inner, depth + 1) or _is_exempt_cos_ops_cmd(
                inner, _depth=depth + 1
            )
    return _is_exempt_cos_ops_cmd(s, _depth=depth + 1)


def _is_safe_where_object(seg: str, depth: int) -> bool:
    """Validate `Where-Object` in both scriptblock and property-comparison forms."""
    if depth > _COS_MAX_WRAPPER_DEPTH:
        return False
    m = _COS_WHERE_RE.match(seg)
    if not m:
        return False
    rest = seg[m.end() :].strip()
    if not rest:
        return False
    m_fs = re.match(r"^-filterscript(?:\s+|$)", rest, re.IGNORECASE)
    if m_fs:
        rest = rest[m_fs.end() :].strip()
    if rest.startswith("{"):
        blk = _extract_balanced_block(rest, 0, "{", "}")
        if blk is None or rest[blk[1] :].strip():
            return False
        body = blk[0].strip()
        if not body:
            return False
        return _is_safe_cos_condition(body, depth + 1) or _is_exempt_cos_ops_cmd(body, _depth=depth + 1)
    if _has_cos_unsafe_syntax(rest) or any(ch in rest for ch in ("{", "}")):
        return False
    tokens = _tokenize_ps_expr(rest)
    if not tokens:
        return False
    idx = 0
    if tokens[idx].lower() == "-property":
        idx += 1
        if idx >= len(tokens):
            return False
    prop_tok = tokens[idx]
    if not _COS_IDENT_RE.match(prop_tok):
        return False
    remaining = tokens[idx + 1 :]
    if not remaining:
        return True
    if len(remaining) == 2 and remaining[0].lower() in _COS_COMP_OPS and _is_safe_ps_atom(remaining[1], depth + 1):
        return True
    return False


def _is_safe_foreach_object(seg: str, depth: int) -> bool:
    """Validate `ForEach-Object` by recursively validating every `{ ... }` scriptblock."""
    if depth > _COS_MAX_WRAPPER_DEPTH:
        return False
    m = _COS_FOREACH_RE.match(seg)
    if not m:
        return False
    rest = seg[m.end() :].strip()
    if not rest:
        return False
    blocks: list[str] = []
    pos = 0
    n = len(rest)
    saw_member = False
    while pos < n:
        while pos < n and rest[pos].isspace():
            pos += 1
        if pos >= n:
            break
        m_flag = re.match(r"^-(?:begin|process|end)(?=\s|\{)", rest[pos:], re.IGNORECASE)
        if m_flag:
            pos += m_flag.end()
            while pos < n and rest[pos].isspace():
                pos += 1
            blk = _extract_balanced_block(rest, pos, "{", "}")
            if blk is None:
                return False
            blocks.append(blk[0])
            pos = blk[1]
            continue
        m_mem = re.match(r"^-membername\s+([A-Za-z_][A-Za-z0-9_]*)\b", rest[pos:], re.IGNORECASE)
        if m_mem and not blocks:
            saw_member = True
            pos += m_mem.end()
            continue
        if rest[pos] == "{":
            blk = _extract_balanced_block(rest, pos, "{", "}")
            if blk is None:
                return False
            blocks.append(blk[0])
            pos = blk[1]
            continue
        return False
    if saw_member and not blocks:
        return True
    if not blocks:
        return False
    return all(_is_exempt_cos_ops_cmd(b, _depth=depth + 1) for b in blocks)


def _is_safe_if_chain(seg: str, depth: int) -> bool:
    """Validate `if (...) { ... } [elseif (...) { ... }]* [else { ... }]` (and standalone clauses)."""
    if depth > _COS_MAX_WRAPPER_DEPTH:
        return False
    pos = 0
    n = len(seg)
    clauses = 0
    saw_else = False
    while pos < n:
        while pos < n and seg[pos].isspace():
            pos += 1
        if pos >= n:
            break
        rem = seg[pos:]
        m_if = _COS_IF_KW_RE.match(rem)
        if m_if and not saw_else:
            kw = m_if.group(0).lower()
            if kw == "if" and clauses > 0:
                return False
            pos += m_if.end()
            while pos < n and seg[pos].isspace():
                pos += 1
            cond_blk = _extract_balanced_block(seg, pos, "(", ")")
            if cond_blk is None:
                return False
            cond_expr, pos = cond_blk
            while pos < n and seg[pos].isspace():
                pos += 1
            body_blk = _extract_balanced_block(seg, pos, "{", "}")
            if body_blk is None:
                return False
            body_text, pos = body_blk
            if not _is_safe_cos_condition(cond_expr, depth + 1):
                return False
            if not _is_exempt_cos_ops_cmd(body_text, _depth=depth + 1):
                return False
            clauses += 1
            continue
        m_else = _COS_ELSE_KW_RE.match(rem)
        if m_else and not saw_else:
            pos += m_else.end()
            while pos < n and seg[pos].isspace():
                pos += 1
            body_blk = _extract_balanced_block(seg, pos, "{", "}")
            if body_blk is None:
                return False
            body_text, pos = body_blk
            if not _is_exempt_cos_ops_cmd(body_text, _depth=depth + 1):
                return False
            clauses += 1
            saw_else = True
            continue
        return False
    return clauses > 0


def _is_safe_cos_git_push(scrubbed_seg: str, m_push: re.Match[str]) -> bool:
    """Allow safe tag/release pushes and non-protected branch deletes only."""
    m_del = _GIT_PUSH_ORIGIN_DELETE_RE.match(scrubbed_seg)
    if m_del:
        raw_branch = m_del.group("del_branch")
        low_branch = raw_branch.lower()
        if low_branch.startswith("refs/"):
            if not low_branch.startswith("refs/heads/"):
                return False
            norm_branch = raw_branch[len("refs/heads/") :]
        else:
            norm_branch = raw_branch
        if not norm_branch or norm_branch.startswith("/") or norm_branch.endswith("/"):
            return False
        if norm_branch.lower() in _PROTECTED_BRANCH_NAMES:
            return False
        return True
    push_args = m_push.group("args") or ""
    if _GIT_PUSH_FORBIDDEN_RE.search(push_args):
        return False
    return _GIT_PUSH_ORIGIN_TAG_RE.search(scrubbed_seg) is not None


def _is_exempt_cos_ops_cmd(cmd_text: str, *, _depth: int = 0) -> bool:
    """Return True if every command segment is a read-only/git/gh/board/bus/borax/worktree ops command."""
    if _depth > _COS_MAX_WRAPPER_DEPTH:
        return False
    if not cmd_text or not cmd_text.strip():
        return False
    norm_cmd = _normalize_line_continuations(cmd_text)
    segments = _split_cos_segments(norm_cmd)
    if not segments:
        return False
    for seg in segments:
        if _COS_FOREACH_RE.match(seg):
            if not _is_safe_foreach_object(seg, _depth):
                return False
            continue
        if _COS_WHERE_RE.match(seg):
            if not _is_safe_where_object(seg, _depth):
                return False
            continue
        if _COS_IF_KW_RE.match(seg) or _COS_ELSE_KW_RE.match(seg):
            if not _is_safe_if_chain(seg, _depth):
                return False
            continue
        m_assign = _COS_ASSIGN_RE.match(seg)
        if m_assign:
            if not _is_safe_cos_assignment_rhs(m_assign.group("rhs"), _depth):
                return False
            continue
        if _has_cos_unsafe_syntax(seg):
            return False
        if _COS_OPS_CMD_RE.search(seg) is None:
            return False
        scrubbed_seg = _strip_quoted_msg_args(seg)
        m_push = _GIT_PUSH_RE.search(scrubbed_seg)
        if m_push and not _is_safe_cos_git_push(scrubbed_seg, m_push):
            return False
    return True


def _glob_top_level_pkg(glob_str: str) -> str | None:
    """Return the single top-level directory/package for a glob, or None if root/wildcard."""
    norm = glob_str.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm or norm.startswith("/"):
        return None
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return None
    first = parts[0]
    if any(ch in first for ch in ("*", "?", "[")):
        return None
    return first.lower()


def _is_adaptive_sprint_allowed(
    payload: dict[str, Any],
    ws_root: Path | None,
    topo: dict[str, Any],
    product_targets: list[str],
) -> bool:
    """Return True iff `topology.adaptive_depth` is True and caller is a safe single-pkg Sprint."""
    if topo.get("adaptive_depth") is not True:
        return False
    card = _resolve_shift_card_dict(payload, ws_root)
    raw_tier = payload.get("execution_tier")
    if raw_tier is None and isinstance(card, dict):
        raw_tier = card.get("execution_tier")
    if str(raw_tier or "").strip().lower() != "sprint":
        return False

    raw_globs = payload.get("owned_globs")
    if not isinstance(raw_globs, list) and isinstance(card, dict):
        raw_globs = card.get("owned_globs")
    if not isinstance(raw_globs, list):
        return False
    owned_globs = [str(g).strip() for g in raw_globs if isinstance(g, str) and str(g).strip()]
    if not owned_globs or len(owned_globs) > 15:
        return False

    pkgs: set[str] = set()
    for g in owned_globs:
        pkg = _glob_top_level_pkg(g)
        if pkg is None:
            return False
        pkgs.add(pkg)
    if len(pkgs) != 1:
        return False

    high_risk_globs = list(topo.get("high_risk_globs") or _DEFAULT_TOPOLOGY["high_risk_globs"])
    sprint_max_files = int(topo.get("sprint_max_files") or _DEFAULT_TOPOLOGY["sprint_max_files"])
    if len(product_targets) > sprint_max_files:
        return False
    for g in owned_globs:
        if _matches_any_glob(g, high_risk_globs, ws_root):
            return False
    for target in product_targets:
        if _matches_any_glob(target, high_risk_globs, ws_root):
            return False
        if not _matches_any_glob(target, owned_globs, ws_root):
            return False
    return True


def _is_post_compaction(payload: dict[str, Any]) -> bool:
    """Return True when payload signals a post-compaction / checkpoint resumption turn."""
    for flag in ("postCompaction", "compacted", "isPostCompaction"):
        if payload.get(flag) is True:
            return True
    ckpt = payload.get("checkpointNum")
    if isinstance(ckpt, int) and not isinstance(ckpt, bool) and ckpt > 0:
        return True
    return False


def _build_pre_invocation_pulse(
    level: str,
    pulse_msg: str = "",
    *,
    sniper_max_files: int = 10,
) -> str:
    """Return a crisp single-line PreInvocation pulse (zero newlines)."""
    cap = max(1, int(sniper_max_files))
    if level == "L0":
        base = "[FRACTAL-TOPOLOGY GUARD] L0 | GREEN | delegate via fractalpus bus launch-one --level L1"
    elif level == "L1":
        base = (
            f"[FRACTAL-TOPOLOGY GUARD] L1 | GREEN | >={cap + 1} files: launch-one --level L2 | "
            f"1-{cap} files: launch-sniper --sniper-file <f>"
        )
    else:
        base = (
            f"[FRACTAL-TOPOLOGY GUARD] L2 | GREEN | >={cap + 1} files: launch-one --level L3 | "
            f"1-{cap} files: launch-sniper --sniper-file <f>"
        )
    clean_pulse = " ".join(pulse_msg.splitlines()).strip() if pulse_msg else ""
    return f"{base} | {clean_pulse}" if clean_pulse else base


def _format_fanout_cap(val: Any) -> str:
    """Format a fan-out width cap where `0`/`None` means unbounded (physics-bounded)."""
    if val is None or (isinstance(val, int) and not isinstance(val, bool) and val <= 0):
        return "unbounded (physics-bounded)"
    return str(val)


def _format_max_suffix(val: Any, unit: str = "") -> str:
    """Format a parenthetical cap suffix without ever emitting `max 0` or `max None`."""
    if val is None or (isinstance(val, int) and not isinstance(val, bool) and val <= 0):
        return "(physics-bounded by disjointness & host/budget backpressure)"
    tail = f" {unit}" if unit else ""
    return f"(max {val}{tail})"


def _build_l2_strict_swarm_add_block_message(topo: dict[str, Any]) -> str:
    max_l3 = topo.get("max_parallel_l3_per_l2")
    return (
        '[FRACTAL-TOPOLOGY GUARD] STRICT L2->L3 BLOCK: L2 must not call native `swarm{action:"add"}` '
        'when `l2_enforce_mode == "strict"`.\n'
        "Launch an independent Mode A top-level L3 conversation instead:\n"
        "  fractalpus bus launch-one --level L3 --role builder --auto-role-layer "
        '--slot <slot> --title "<title>" --epic <N> --issue <M> --brief-file <brief.md> --output-dir <dir> '
        f"{_format_max_suffix(max_l3, 'per L2')}\n"
        "`invoke_subagent` remains available for read-only lookups."
    )


def _build_l2_soft_limit_zero_block_message(target: str, topo: dict[str, Any]) -> str:
    max_l3 = topo.get("max_parallel_l3_per_l2")
    return (
        f"[FRACTAL-TOPOLOGY GUARD] STRICT L2->L3 BLOCK: Direct L2 product edit to `{target}` is forbidden "
        "when `l2_enforce_mode == \"strict\"` and `l2_direct_edit_soft_limit=0`.\n"
        "Delegate ALL product edits via Mode A top-level L3:\n"
        "  fractalpus bus launch-one --level L3 --role builder --auto-role-layer "
        '--slot <slot> --title "<title>" --epic <N> --issue <M> --brief-file <brief.md> --output-dir <dir> '
        f"{_format_max_suffix(max_l3, 'per L2')}"
    )


def _build_contract_lock_deny_message(pinned_path: str, manifest_path: Path, detail: str = "") -> str:
    suffix = f" ({detail})" if detail else ""
    return (
        f"[FRACTAL-TOPOLOGY GUARD] IMMUTABLE CONTRACT LOCK: `{pinned_path}` is pinned by "
        f"`{_CONTRACT_FILENAME}` (`{manifest_path.as_posix()}`){suffix}. "
        "Edits to contract-pinned files are denied at ALL levels (L0/L1/L2/L3/worker) "
        "unless an explicit L1/L0 unlock token is provided with BOTH a non-empty `Reason` "
        "and a non-expired ISO-8601 UTC `Expiry` "
        "(via payload `contractUnlock`/`contract_unlock`, `.ops/contract_unlock.json`, "
        "or `<artifactDirectoryPath>/scratch/contract_unlock.json`)."
    )


def _find_contract_manifests(targets: list[Path], ws_root: Path | None) -> list[Path]:
    """Locate `contract.sha256` files under `ws_root`, `ws_root/.ops`, and target ancestors."""
    seen: set[str] = set()
    found: list[Path] = []

    def _check(candidate: Path) -> None:
        try:
            key = _norm_path_key(candidate)
            if key in seen:
                return
            if candidate.is_file():
                seen.add(key)
                found.append(candidate)
        except OSError:
            pass

    ws_key: str | None = None
    if ws_root is not None:
        ws_resolved = ws_root.resolve(strict=False)
        ws_key = _norm_path_key(ws_resolved)
        _check(ws_resolved / _CONTRACT_FILENAME)
        _check(ws_resolved / ".ops" / _CONTRACT_FILENAME)
        for t in targets:
            cur = t.resolve(strict=False).parent
            if not _path_is_within(cur, ws_resolved):
                continue
            for _ in range(32):
                _check(cur / _CONTRACT_FILENAME)
                if _norm_path_key(cur) == ws_key:
                    break
                parent = cur.parent
                if parent == cur:
                    break
                cur = parent
    return found


def _parse_contract_sha256(manifest_path: Path, ws_root: Path | None) -> dict[str, tuple[str, Path]]:
    """Parse `<64-hex>  <relpath>` / `<64-hex> *<relpath>` entries into `{norm_key: (display_rel, manifest_path)}`."""
    pinned: dict[str, tuple[str, Path]] = {}
    try:
        content = manifest_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return pinned

    manifest_dir = manifest_path.resolve(strict=False).parent
    is_root_ops = False
    if ws_root is not None:
        ws_ops = (ws_root.resolve(strict=False) / ".ops").resolve(strict=False)
        is_root_ops = _norm_path_key(manifest_dir) == _norm_path_key(ws_ops)
    base_dir = ws_root.resolve(strict=False) if (is_root_ops and ws_root is not None) else manifest_dir

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m = _SHA256_LINE_RE.match(line)
        if not m:
            continue
        raw_rel = _strip_extended_length_prefix(m.group(1)).strip()
        if not raw_rel:
            continue
        rel_path = Path(raw_rel)
        try:
            resolved = rel_path.resolve(strict=False) if rel_path.is_absolute() else (base_dir / rel_path).resolve(strict=False)
        except (OSError, ValueError):
            continue
        display = raw_rel.lstrip("./")
        pinned[_norm_path_key(resolved)] = (display, manifest_path)
        if is_root_ops and not rel_path.is_absolute() and not display.lower().startswith(".ops/"):
            alt = (manifest_dir / rel_path).resolve(strict=False)
            try:
                if alt.is_file():
                    pinned[_norm_path_key(alt)] = (display, manifest_path)
            except OSError:
                pass
    return pinned


def _parse_utc_iso_expiry(raw: Any) -> datetime | None:
    """Parse an ISO-8601 UTC timestamp (supporting trailing `Z`); fail closed on invalid/naive."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc)


def _is_valid_unlock_authority(token: dict[str, Any]) -> bool:
    for key in ("unlocked_by", "level", "authorized_by"):
        val = token.get(key)
        if isinstance(val, str) and val.strip().lower() in _UNLOCK_LEVEL_L0_L1:
            return True
    return False


def _token_matches_target(
    token: dict[str, Any],
    target_key: str,
    display_rel: str,
    ws_root: Path | None,
) -> bool:
    candidates: list[str] = []
    for key in ("path", "target", "file", "contract_path"):
        val = token.get(key)
        if isinstance(val, str) and val.strip():
            candidates.append(val.strip())
    paths_val = token.get("paths")
    if isinstance(paths_val, list):
        for item in paths_val:
            if isinstance(item, str) and item.strip():
                candidates.append(item.strip())
    if not candidates:
        return False
    disp_norm = _strip_extended_length_prefix(display_rel).strip().lstrip("./").lower()
    for raw in candidates:
        if raw == "*":
            return True
        raw_norm = _strip_extended_length_prefix(raw).strip().lstrip("./").lower()
        if raw_norm == disp_norm:
            return True
        resolved = _resolve_target_path(raw, ws_root)
        if resolved is not None and _norm_path_key(resolved) == target_key:
            return True
    return False


def _load_unlock_tokens(payload: dict[str, Any], ws_root: Path | None) -> tuple[list[dict[str, Any]], bool]:
    """Collect unlock token dicts from payload, `.ops/contract_unlock.json`, and scratch.

    Returns `(tokens, saw_corrupt_json)`.
    """
    tokens: list[dict[str, Any]] = []
    saw_corrupt = False

    def _extend_from_obj(obj: Any) -> None:
        if isinstance(obj, dict):
            tokens.append(obj)
        elif isinstance(obj, list):
            for item in obj:
                if isinstance(item, dict):
                    tokens.append(item)

    for key in ("contractUnlock", "contract_unlock"):
        if key in payload:
            _extend_from_obj(payload.get(key))

    token_files: list[Path] = []
    if ws_root is not None:
        token_files.append(ws_root / ".ops" / _CONTRACT_UNLOCK_FILENAME)
    art_dir = payload.get("artifactDirectoryPath")
    if isinstance(art_dir, str) and art_dir.strip():
        token_files.append(Path(art_dir.strip()) / "scratch" / _CONTRACT_UNLOCK_FILENAME)

    for tf in token_files:
        try:
            if not tf.is_file():
                continue
            raw_text = tf.read_text(encoding="utf-8-sig")
            data = json.loads(raw_text)
        except (OSError, ValueError, TypeError):
            saw_corrupt = True
            continue
        if isinstance(data, (dict, list)):
            _extend_from_obj(data)
        else:
            saw_corrupt = True
    return tokens, saw_corrupt


def _check_contract_lock(
    target_strs: list[str],
    payload: dict[str, Any],
    ws_root: Path | None,
) -> str | None:
    """Return a denial message if any target is pinned by `contract.sha256` without a valid L1/L0 unlock."""
    if not target_strs:
        return None
    resolved_targets: list[Path] = []
    for raw in target_strs:
        p = _resolve_target_path(raw, ws_root)
        if p is not None:
            resolved_targets.append(p)
    if not resolved_targets:
        return None

    manifests = _find_contract_manifests(resolved_targets, ws_root)
    if not manifests:
        return None

    pinned: dict[str, tuple[str, Path]] = {}
    for mf in manifests:
        pinned.update(_parse_contract_sha256(mf, ws_root))
    if not pinned:
        return None

    matches: list[tuple[str, str, Path]] = []
    for t_path in resolved_targets:
        t_key = _norm_path_key(t_path)
        if t_key in pinned:
            display_rel, mf_path = pinned[t_key]
            matches.append((t_key, display_rel, mf_path))
    if not matches:
        return None

    tokens, saw_corrupt = _load_unlock_tokens(payload, ws_root)
    now_utc = datetime.now(timezone.utc)

    for t_key, display_rel, mf_path in matches:
        unlocked = False
        detail = "corrupt unlock JSON" if saw_corrupt else ""
        for tok in tokens:
            if not _token_matches_target(tok, t_key, display_rel, ws_root):
                continue
            if not _is_valid_unlock_authority(tok):
                detail = "unlock token must be authorized by L0/L1"
                continue
            reason_val = tok.get("reason") if "reason" in tok else tok.get("Reason")
            if not isinstance(reason_val, str) or not reason_val.strip():
                detail = "unlock token missing non-empty Reason"
                continue
            expiry_raw = tok.get("expiry") if "expiry" in tok else tok.get("Expiry")
            expiry_dt = _parse_utc_iso_expiry(expiry_raw)
            if expiry_dt is None:
                detail = "unlock token missing/invalid ISO-8601 UTC Expiry"
                continue
            if expiry_dt <= now_utc:
                detail = "unlock token expired"
                continue
            unlocked = True
            break
        if not unlocked:
            return _build_contract_lock_deny_message(display_rel, mf_path, detail=detail)
    return None


def _build_l4_block_message(bad_level: str) -> str:
    return (
        f"[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: Depth > L3 (L4+) is forbidden "
        f"(attempted `--level {bad_level}`). Maximum conversation depth is L3; "
        'use Mode B atomic subagents via `invoke_subagent` or `swarm{action:"add"}` inside L3.'
    )


def _build_l2_pre_invocation_reminder(topo: dict[str, Any]) -> str:
    max_l3 = topo.get("max_parallel_l3_per_l2")
    max_sub = topo.get("max_subagents_per_l3")
    soft = topo.get("l2_direct_edit_soft_limit", 2)
    return (
        "[FRACTAL-TOPOLOGY GUARD] L2->L3 Decomposition Contract:\n"
        f"- Sniper escape hatch: 1-file single-concern edit (< {soft} files) may stay direct at L2.\n"
        f'- Mode B (atomic subagents): >= {soft} files or >= 2 concerns -> `invoke_subagent` / `swarm{{action:"add"}}` {_format_max_suffix(max_sub, "per L3")}.\n'
        f"- Mode A (independent L3): >= 5 files or deep slices -> `fractalpus bus launch-one --level L3 ...` {_format_max_suffix(max_l3, 'per L2')}. "
        "Mandatory read-only verifier separation (builder never grades own homework)."
    )


def _build_l2_pending_nudge(state: dict[str, Any], topo: dict[str, Any]) -> str:
    files = list(state.get("edited_files") or [])
    buckets = list(state.get("concern_buckets") or [])
    max_l3 = topo.get("max_parallel_l3_per_l2")
    return (
        f"[FRACTAL-TOPOLOGY L2->L3 NUDGE] Direct L2 edits crossed threshold "
        f"(files={len(files)}: {', '.join(files[:5])}; concerns={', '.join(buckets) or 'none'}; l3_delegations=0).\n"
        f"Mode A (deep / >=5-file slice): fractalpus bus launch-one --level L3 "
        f"--role builder --auto-role-layer --slot <slot> --title \"<title>\" --epic <N> --issue <M> "
        f"--brief-file <brief.md> --output-dir <dir> {_format_max_suffix(max_l3)}\n"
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
    max_l1 = topo.get("max_parallel_l1")
    max_l2 = topo.get("max_parallel_l2_per_l1")
    max_w = topo.get("max_workers_per_l2")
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
        "and physics-bounded parallelism (by disjointness & host/budget backpressure; "
        f"fan-out budgets: max_parallel_l1={_format_fanout_cap(max_l1)}, "
        f"max_parallel_l2_per_l1={_format_fanout_cap(max_l2)}, "
        f"max_workers_per_l2={_format_fanout_cap(max_w)})."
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
            f"L3 owns intra-L3 `/swarm` worker boards.\n"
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
    resolver = getattr(_get_config_loader(), "resolve_paths", None)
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


def _has_child_shift_card(
    ws_root: Path | None,
    parent_cid: str,
    *,
    cfg: dict[str, Any] | None = None,
    shifts_dir: Path | None = None,
) -> bool:
    """Return True if any active, retired, or archived child shift card matches `parent_cid`."""
    target_parent = str(parent_cid or "").strip()
    if not target_parent:
        return False

    eff_shifts_dir: Path | None = None
    if shifts_dir is not None:
        eff_shifts_dir = Path(shifts_dir)
    elif ws_root is not None:
        paths_cfg: dict[str, Any] = {}
        resolver = getattr(_get_config_loader(), "resolve_paths", None)
        if callable(resolver):
            try:
                resolved = resolver(cwd=str(ws_root), cfg=cfg)
                if isinstance(resolved, dict):
                    paths_cfg = resolved
            except Exception:
                paths_cfg = {}
        raw_sd = paths_cfg.get("shifts_dir")
        if isinstance(raw_sd, str) and raw_sd.strip():
            eff_shifts_dir = _resolve_target_path(str(raw_sd), ws_root)

    if eff_shifts_dir is None or not eff_shifts_dir.is_dir():
        return False

    candidate_dirs = [eff_shifts_dir]
    archive_dir = eff_shifts_dir / "archive"
    if archive_dir.is_dir():
        candidate_dirs.append(archive_dir)

    scanned = 0
    for sdir in candidate_dirs:
        try:
            card_paths = sorted(sdir.glob("*.json"))
        except OSError:
            continue
        for card_path in card_paths:
            if scanned >= _PULSE_MAX_SCAN_ENTRIES:
                return False
            scanned += 1
            if not card_path.is_file():
                continue
            card = _read_json_dict_quiet(card_path)
            if card is None:
                continue
            for p_key in ("parent_conversation_id", "parentConversationId", "parent_cid", "parentId"):
                p_val = str(card.get(p_key) or "").strip()
                if p_val and p_val == target_parent:
                    return True
    return False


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


_IMPULSE_STATE: dict[str, dict[str, int]] = {}


def reset_impulse_gate_state(session_id: str | None = None) -> None:
    """Clear in-memory impulse-gate escalation counts (all sessions or one session)."""
    if session_id is None:
        _IMPULSE_STATE.clear()
    else:
        _IMPULSE_STATE.pop(str(session_id), None)


def _format_impulse_gate(reason: str, *, escalation_level: str = "whisper", count: int = 1) -> str:
    """Format helpful-peer coaching message for whisper -> yell -> block escalation."""
    next_action = (
        "Run the failing command or read the exact primary source, fix the root cause, "
        "and verify with a targeted test instead of adding a workaround."
    )
    if escalation_level == "block":
        return (
            f"[IMPULSE-GATE — CURE THE SOURCE] [BLOCK ({count}x)] Trigger: {reason}\n"
            f"1) Original end-user outcome? Failure family: band-aid/silent-swallow masking real defects.\n"
            f"2) Why it matters: repeated stubs hide upstream failures and compound rework.\n"
            f"3) Does this diff cure the source or mask it? Next action: {next_action}"
        )
    if escalation_level == "yell":
        return (
            f"[IMPULSE-GATE — CURE THE SOURCE] [YELL ({count}x)] Trigger: {reason}\n"
            f"1) Original end-user outcome? Failure family: band-aid/workaround instead of root cure.\n"
            f"2) Why it matters: a third hit triggers a hard block.\n"
            f"3) Does this diff cure the source or mask it? Next action: {next_action}"
        )
    return (
        f"[IMPULSE-GATE — CURE THE SOURCE] [WHISPER ({count}x)] Trigger: {reason}\n"
        f"1) Original end-user outcome? Prevents band-aid/silent-failure regressions.\n"
        f"2) Why it matters: fix the upstream cause or confirm why this is intentional.\n"
        f"3) Does this diff cure the source or mask it? Next action: {next_action}"
    )


def _record_impulse_hit(session_id: str, signature: str, state_path: Path | None = None) -> tuple[int, str]:
    """Increment per-session/per-signature impulse counter and return (count, escalation_level)."""
    sid = str(session_id or "default")
    sig = str(signature or "unknown")
    bucket: dict[str, int]
    if state_path is not None:
        data: dict[str, dict[str, int]] = {}
        try:
            if state_path.is_file():
                loaded = json.loads(state_path.read_text(encoding="utf-8-sig"))
                if isinstance(loaded, dict):
                    data = loaded
        except Exception:
            data = {}
        bucket = dict(data.get(sid) or {})
        count = int(bucket.get(sig) or 0) + 1
        bucket[sig] = count
        data[sid] = bucket
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except OSError:
            pass
    else:
        bucket = _IMPULSE_STATE.setdefault(sid, {})
        count = int(bucket.get(sig) or 0) + 1
        bucket[sig] = count

    if count >= 3:
        return count, "block"
    if count == 2:
        return count, "yell"
    return count, "whisper"


def impulse_gate_decision(
    tool_name: str,
    tool_input: dict[str, Any],
    *,
    session_id: str | None = None,
    state_path: Path | None = None,
) -> dict[str, Any]:
    """Evaluate stateful whisper -> yell -> block impulse gate for a tool call."""
    if not isinstance(tool_input, dict):
        return {"level": "allow", "signature": "", "count": 0, "message": "", "block": False}
    norm = str(tool_name or "").strip()
    matched_reason = ""
    if _is_command_tool(norm):
        cmd_text = _extract_command_text(tool_input)
        if cmd_text and _IMPULSE_GH_PR_CREATE_RE.search(cmd_text):
            matched_reason = "gh pr create"
    elif norm in _IMPULSE_EDIT_TOOLS:
        written = _extract_written_text(norm, tool_input)
        if written:
            for label, pat in _IMPULSE_PATTERNS:
                if pat.search(written):
                    matched_reason = label
                    break
    if not matched_reason:
        return {"level": "allow", "signature": "", "count": 0, "message": "", "block": False}

    sid = session_id if session_id is not None else "default"
    count, esc_level = _record_impulse_hit(sid, matched_reason, state_path=state_path)
    msg = _format_impulse_gate(matched_reason, escalation_level=esc_level, count=count)
    return {
        "level": esc_level,
        "signature": matched_reason,
        "count": count,
        "message": msg,
        "block": esc_level == "block",
    }


def _run_fail_closed_pre_pr_gate(ws_root: Path | None) -> str | None:
    """Fast diff-scoped fail-closed pre-PR gate for ``gh pr create``.

    Returns a HARD BLOCK message if changed files fail ``anti_theater_guard`` or
    ``check_public_hygiene``. Returns ``None`` when ``ws_root`` is not a git repo,
    has no changed files, or passes all diff-scoped checks (letting execution
    continue to ``evaluate_impulse_gate``).
    """
    if ws_root is None:
        return None
    root = Path(ws_root)
    if not (root / ".git").exists():
        return None

    changed: set[str] = set()
    for git_args in (
        ("git", "diff", "--name-only"),
        ("git", "diff", "--cached", "--name-only"),
        ("git", "diff", "--name-only", "origin/main...HEAD"),
    ):
        try:
            proc = subprocess.run(
                list(git_args),
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
        except Exception:
            return None
        if proc.returncode == 0 and proc.stdout:
            for line in proc.stdout.splitlines():
                rel = line.strip().replace("\\", "/")
                if rel and (root / rel).is_file():
                    changed.add(rel)

    if not changed:
        return None

    failures: list[str] = []
    plugin_root = Path(__file__).resolve().parent.parent

    # 1. Diff-scoped anti_theater_guard (including --tdd-slop-guard for test files)
    changed_py = sorted(p for p in changed if p.endswith(".py"))
    atg_script = root / "scripts" / "anti_theater_guard.py"
    if not atg_script.is_file():
        atg_script = plugin_root / "scripts" / "anti_theater_guard.py"
    if changed_py and atg_script.is_file():
        atg_cmd = [
            sys.executable,
            "-I",
            "-B",
            str(atg_script),
            "--repo-root",
            str(root),
            "--strict",
            "--format",
            "json",
        ]
        try:
            proc = subprocess.run(
                atg_cmd,
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode != 0:
                detail = (proc.stdout or proc.stderr or "").strip()[:500]
                failures.append(f"anti_theater_guard (exit {proc.returncode}): {detail}")
        except Exception:
            pass

    # 2. Diff-scoped public hygiene check
    hygiene_script = root / "scripts" / "check_public_hygiene.py"
    if not hygiene_script.is_file():
        hygiene_script = plugin_root / "scripts" / "check_public_hygiene.py"
    if hygiene_script.is_file():
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-B", str(hygiene_script), "--repo", str(root)],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode != 0:
                detail = (proc.stdout or proc.stderr or "").strip()[:500]
                failures.append(f"check_public_hygiene (exit {proc.returncode}): {detail}")
        except Exception:
            pass

    if not failures:
        return None
    joined = " | ".join(failures)
    return (
        f"[PRE-PR GATE — HARD BLOCK] Diff-scoped pre-PR checks failed before `gh pr create`: "
        f"{joined}. Fix the violations above and re-run."
    )


def evaluate_impulse_gate(
    tool_name: str,
    tool_input: dict[str, Any],
    *,
    session_id: str | None = None,
    state_path: Path | None = None,
) -> str:
    """Return stateful whisper -> yell -> block coaching message when an impulse pattern fires."""
    decision = impulse_gate_decision(
        tool_name,
        tool_input,
        session_id=session_id,
        state_path=state_path,
    )
    return str(decision.get("message") or "")


_L0_OPS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("gh run view", re.compile(r"\bgh\s+run\s+view\b", re.IGNORECASE)),
    ("gh api .../logs", re.compile(r"\bgh\s+api\b[^\r\n;&|]*/logs\b", re.IGNORECASE)),
    ("gh pr merge", re.compile(r"\bgh\s+pr\s+merge\b", re.IGNORECASE)),
    ("pytest", re.compile(r"(?:^|[;&|\r\n]\s*)(?:(?:python3?|py)\s+(?:-\S+\s+)*-m\s+)?pytest\b", re.IGNORECASE)),
    ("git commit", re.compile(rf"\bgit\s+{_GIT_GLOBAL_OPTS}commit\b", re.IGNORECASE)),
    ("git push", _GIT_PUSH_RE),
    ("bus retire", re.compile(r"\bbus\s+retire\b(?![^\r\n;&|]*--archive\b)", re.IGNORECASE)),
    ("polling loop", re.compile(r"\b(?:while|for|foreach)\b[\s\S]*?\b(?:sleep|Start-Sleep)\b", re.IGNORECASE)),
    (
        "gh pr checks loop",
        re.compile(
            r"(?:\b(?:while|for|foreach)\b[\s\S]*?\bgh\s+pr\s+checks\b|\bgh\s+pr\s+checks\b[\s\S]*?\bgh\s+pr\s+checks\b)",
            re.IGNORECASE,
        ),
    ),
)

_L0_OPS_STATE: dict[str, int] = {}


def reset_l0_ops_guard_state(session_id: str | None = None) -> None:
    """Clear in-memory L0 ops-surface guard escalation counts."""
    if session_id is None:
        _L0_OPS_STATE.clear()
    else:
        sid = str(session_id)
        _L0_OPS_STATE.pop(sid, None)
        prefix = f"{sid}::"
        for k in [key for key in _L0_OPS_STATE if key.startswith(prefix)]:
            _L0_OPS_STATE.pop(k, None)


def _match_l0_ops_surface(cmd_text: str) -> str:
    """Return the matched ops/scraping command label at L0, or empty string if allowed."""
    if not cmd_text or not cmd_text.strip():
        return ""
    for raw_cmd in _expand_command_candidates(cmd_text):
        scrubbed = _READONLY_QUOTED_STR_RE.sub('""', _strip_quoted_msg_args(raw_cmd))
        for label, pat in _L0_OPS_PATTERNS:
            if pat.search(scrubbed):
                return label
    return ""


def _record_l0_ops_hit(
    session_id: str,
    pattern_label: str = "",
    *,
    state_path: Path | None = None,
) -> tuple[int, str]:
    """Increment per-(session_id, pattern_label) L0 ops-surface hit counter and return (count, escalation_level)."""
    sid = str(session_id or "default")
    key = f"{sid}::{pattern_label}" if pattern_label else sid
    if state_path is not None:
        data: dict[str, int] = {}
        try:
            if state_path.is_file():
                loaded = json.loads(state_path.read_text(encoding="utf-8-sig"))
                if isinstance(loaded, dict):
                    data = {str(k): int(v) for k, v in loaded.items()}
        except Exception:
            data = {}
        count = int(data.get(key) or 0) + 1
        data[key] = count
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except OSError:
            pass
    else:
        count = int(_L0_OPS_STATE.get(key) or 0) + 1
        _L0_OPS_STATE[key] = count

    if count >= 3:
        return count, "block"
    if count == 2:
        return count, "yell"
    return count, "whisper"


def _format_l0_ops_guard(reason: str, *, escalation_level: str, count: int) -> str:
    """Format a 1-line L0 ops-surface redirect to chief_of_staff."""
    return (
        f"[L0-OPS GUARD] [{escalation_level.upper()} ({count}x)] `{reason}` belongs to "
        f"`chief_of_staff`; delegate it via `fractalpus bus launch-one --level L1 --role chief_of_staff`."
    )


def l0_ops_guard_decision(
    cmd_text: str,
    *,
    session_id: str | None = None,
    state_path: Path | None = None,
) -> dict[str, Any]:
    """Evaluate stateful whisper -> yell -> block L0 ops-surface guard for a shell command."""
    matched_reason = _match_l0_ops_surface(cmd_text)
    if not matched_reason:
        return {"level": "allow", "signature": "", "count": 0, "message": "", "block": False}
    sid = session_id if session_id is not None else "default"
    count, esc_level = _record_l0_ops_hit(sid, matched_reason, state_path=state_path)
    msg = _format_l0_ops_guard(matched_reason, escalation_level=esc_level, count=count)
    return {
        "level": esc_level,
        "signature": matched_reason,
        "count": count,
        "message": msg,
        "block": esc_level == "block",
    }


_L1_EXECUTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pytest", re.compile(r"(?:^|[;&|\r\n]\s*)(?:(?:python3?|py)\s+(?:-\S+\s+)*-m\s+)?pytest\b", re.IGNORECASE)),
    ("git commit", re.compile(rf"\bgit\s+{_GIT_GLOBAL_OPTS}commit\b", re.IGNORECASE)),
    ("git push", _GIT_PUSH_RE),
    ("gh pr merge", re.compile(r"\bgh\s+pr\s+merge\b", re.IGNORECASE)),
    ("gh run rerun", re.compile(r"\bgh\s+run\s+rerun\b", re.IGNORECASE)),
    ("gh issue close", re.compile(r"\bgh\s+issue\s+close\b", re.IGNORECASE)),
    ("merge_train.py / fractalpus train", re.compile(r"(?:\bmerge_train\.py\b|\bfractalpus\s+train\b)", re.IGNORECASE)),
    ("invoke_astra_portable.py", re.compile(r"\binvoke_astra_portable\.py\b", re.IGNORECASE)),
    ("polling loop", re.compile(r"\b(?:while|for|foreach)\b[\s\S]*?\b(?:sleep|Start-Sleep)\b", re.IGNORECASE)),
)

_L1_EXEC_STATE: dict[str, int] = {}


def reset_l1_execution_guard_state(session_id: str | None = None) -> None:
    """Clear in-memory L1 execution-surface guard escalation counts."""
    if session_id is None:
        _L1_EXEC_STATE.clear()
    else:
        _L1_EXEC_STATE.pop(str(session_id), None)


def _match_l1_execution_surface(cmd_text: str) -> str:
    """Return matched direct-execution command label at L1, or empty string if allowed/exempt."""
    if not cmd_text or not cmd_text.strip():
        return ""
    if _is_exempt_bus_control_cmd(cmd_text) or _is_exempt_readonly_meta_cmd(cmd_text):
        return ""
    scrubbed = _strip_quoted_msg_args(cmd_text)
    for label, pat in _L1_EXECUTION_PATTERNS:
        if pat.search(scrubbed):
            return label
    return ""


def _record_l1_exec_hit(session_id: str, state_path: Path | None = None) -> tuple[int, str]:
    """Increment per-session L1 execution-surface hit counter and return (count, escalation_level)."""
    sid = str(session_id or "default")
    if state_path is not None:
        data: dict[str, int] = {}
        try:
            if state_path.is_file():
                loaded = json.loads(state_path.read_text(encoding="utf-8-sig"))
                if isinstance(loaded, dict):
                    data = {str(k): int(v) for k, v in loaded.items()}
        except Exception:
            data = {}
        count = int(data.get(sid) or 0) + 1
        data[sid] = count
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except OSError:
            pass
    else:
        count = int(_L1_EXEC_STATE.get(sid) or 0) + 1
        _L1_EXEC_STATE[sid] = count

    if count >= 3:
        return count, "block"
    if count == 2:
        return count, "yell"
    return count, "whisper"


def _format_l1_execution_guard(reason: str, *, escalation_level: str, count: int) -> str:
    """Format a 1-line L1 execution-surface redirect to parallel L2 lanes or chief_of_staff."""
    return (
        f"[L1-EXEC GUARD] [{escalation_level.upper()} ({count}x)] `{reason}` must not run directly at L1; "
        "spawn parallel `--level L2` lanes via `fractalpus bus launch --manifest <MANIFEST.json>` "
        "(or delegate ops to `chief_of_staff`)."
    )


def l1_execution_guard_decision(
    cmd_text: str,
    *,
    session_id: str | None = None,
    state_path: Path | None = None,
) -> dict[str, Any]:
    """Evaluate stateful whisper -> yell -> block L1 execution guard for a shell command."""
    matched_reason = _match_l1_execution_surface(cmd_text)
    if not matched_reason:
        return {"level": "allow", "signature": "", "count": 0, "message": "", "block": False}
    sid = session_id if session_id is not None else "default"
    count, esc_level = _record_l1_exec_hit(sid, state_path=state_path)
    msg = _format_l1_execution_guard(matched_reason, escalation_level=esc_level, count=count)
    return {
        "level": esc_level,
        "signature": matched_reason,
        "count": count,
        "message": msg,
        "block": esc_level == "block",
    }


def build_compact_preinvocation_reminder(
    level: str,
    *,
    state_changed: bool = False,
    escalation_level: str = "",
    detail: str = "",
) -> str:
    """Return a concise 1-line PreInvocation reminder on normal turns; expand only on change/escalation."""
    lvl = _normalize_level(level)
    esc = str(escalation_level or "").strip().lower()
    if not state_changed and esc not in {"whisper", "yell", "block"}:
        return f"[FRACTAL {lvl}] Batch parallel calls; stay inside owned_globs; verify with primary receipts."
    extra = f" {detail.strip()}" if detail and detail.strip() else ""
    tag = f"ESCALATE:{esc.upper()}" if esc in {"whisper", "yell", "block"} else "STATE-CHANGE"
    return (
        f"[FRACTAL {lvl} | {tag}] Review the prior signal before continuing.{extra}\n"
        "Next action: fix the root cause on the exact failing line and re-run the targeted test."
    )


def _allow_response(harness: str) -> dict[str, Any]:
    return {"decision": "allow"} if harness == "antigravity" else {}


def _deny_response(reason: str, harness: str) -> dict[str, Any]:
    if harness == "antigravity":
        return _hook_envelope.format_hook_response(
            decision="deny",
            reason=reason,
            harness=_hook_envelope.Harness.ANTIGRAVITY,
            event_type=_hook_envelope.EventType.PRE_TOOL_USE,
        )
    target_harness = (
        _hook_envelope.Harness.CLAUDE_CODE
        if harness == _hook_envelope.Harness.CLAUDE_CODE.value
        else _hook_envelope.Harness.CODEX
    )
    return _hook_envelope.format_hook_response(
        decision="deny",
        reason=reason,
        harness=target_harness,
        event_type=_hook_envelope.EventType.PRE_TOOL_USE,
    )


def _advisory_response(
    message: str,
    harness: str,
    *,
    event_type: Any = None,
) -> dict[str, Any]:
    """Emit advisory/whisper/pulse using harness-appropriate schema (never leak `injectSteps` to Codex/Claude)."""
    ev_type = event_type if event_type is not None else _hook_envelope.EventType.PRE_INVOCATION
    if harness in (_hook_envelope.Harness.CODEX.value, _hook_envelope.Harness.CLAUDE_CODE.value):
        target_harness = (
            _hook_envelope.Harness.CLAUDE_CODE
            if harness == _hook_envelope.Harness.CLAUDE_CODE.value
            else _hook_envelope.Harness.CODEX
        )
        return _hook_envelope.format_hook_response(
            decision="allow",
            harness=target_harness,
            event_type=ev_type,
            additional_context=message,
            system_message=message,
        )
    if harness == "codex_or_generic":
        return _hook_envelope.format_hook_response(
            decision="allow",
            harness=_hook_envelope.Harness.CODEX,
            event_type=ev_type,
            additional_context=message,
            system_message=message,
        )
    return _hook_envelope.format_hook_response(
        decision="allow",
        harness=_hook_envelope.Harness.ANTIGRAVITY,
        event_type=_hook_envelope.EventType.PRE_INVOCATION,
        system_message=message,
    )


_SAFE_TEARDOWN_SEGMENT_RE = re.compile(
    r"^\s*(?:vastai\s+(?:stop|show)\b|scp\b)",
    re.IGNORECASE,
)
_SAFE_TEARDOWN_FORBIDDEN_RE = re.compile(r"(?:>>?|\$\(|`)")


def _is_safe_teardown_cmd(cmd_text: str) -> bool:
    """Return True iff every non-empty shell segment is an authorized safe-teardown command.

    Allowed safe-teardown commands: ``vastai stop ...``, ``vastai show ...``, ``scp ...``.
    Rejects chained destructive/non-teardown commands, redirections, and command substitutions.
    """
    if not cmd_text or not cmd_text.strip():
        return False
    if _SAFE_TEARDOWN_FORBIDDEN_RE.search(cmd_text):
        return False
    segments = [seg.strip() for seg in _split_segments(cmd_text) if seg.strip()]
    if not segments:
        return False
    return all(_SAFE_TEARDOWN_SEGMENT_RE.match(seg) for seg in segments)


def _find_active_ops_leases(ws_root: Path | None) -> tuple[list[dict[str, Any]], str]:
    """Return ``(active_leases, error_msg)`` under ``<ws_root>/.ops/leases/*.json``."""
    if ws_root is None:
        return [], ""
    try:
        if not (ws_root / ".ops" / "leases").is_dir():
            return [], ""
    except OSError:
        return [], ""
    try:
        ops_lease = _load_script_module("ops_lease")
        return list(ops_lease.find_active_leases(ws_root)), ""
    except Exception as exc:
        return [], f"{type(exc).__name__}: {exc}"


def _lease_entitled_for_teardown(
    lease: dict[str, Any],
    *,
    caller_cid: str,
    cmd_text: str,
) -> bool:
    """Require explicit shell lease entitlement and owner/target matching for teardown."""
    if lease.get("lease_shell") is not True:
        return False
    owner_cid = str(lease.get("owner_cid") or "").strip()
    if owner_cid and caller_cid and owner_cid != caller_cid:
        # Allow if target_box explicitly matches the command target.
        target_box = str(lease.get("target_box") or "").strip()
        target_id = target_box.rsplit("/", 1)[-1].rsplit(":", 1)[-1]
        if not target_id or target_id.lower() == "local" or target_id not in cmd_text:
            return False
    return True


def _record_lease_escalation(
    ws_root: Path | None,
    payload: dict[str, Any],
    *,
    level: str,
    reason: str,
    active_leases: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, str]:
    """Append a structured parent auto-escalation event; returns ``(event, error_msg)``."""
    if ws_root is None or not active_leases:
        return None, ""
    cid = _extract_caller_id(payload)
    event: dict[str, Any] = {
        "event": "lease_hard_block_escalation",
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "conversation_id": cid,
        "level": level,
        "reason": reason,
        "active_lease_ids": [str(item.get("lease_id") or "") for item in active_leases],
        "target_boxes": [str(item.get("target_box") or "") for item in active_leases],
        "owner_cids": [str(item.get("owner_cid") or "") for item in active_leases],
    }
    esc_path = ws_root / ".ops" / "leases" / "escalations.jsonl"
    try:
        esc_path.parent.mkdir(parents=True, exist_ok=True)
        with esc_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event) + "\n")
    except OSError as exc:
        return None, f"{type(exc).__name__}: {exc}"
    return event, ""


def _deny_with_lease_escalation(
    reason: str,
    harness: str,
    *,
    ws_root: Path | None,
    payload: dict[str, Any],
    level: str,
    active_leases: list[dict[str, Any]],
    lease_error: str = "",
) -> dict[str, Any]:
    """Return a deny response, truthfully reporting lease discovery or escalation status."""
    if lease_error:
        reason = f"{reason}\n[LEASE DISCOVERY ERROR] Failed to inspect active leases: {lease_error}"
    if active_leases:
        event, esc_err = _record_lease_escalation(
            ws_root,
            payload,
            level=level,
            reason=reason,
            active_leases=active_leases,
        )
        ids = ", ".join(str(item.get("lease_id") or "?") for item in active_leases)
        if event is not None:
            reason = (
                f"{reason}\n[LEASE AUTO-ESCALATION] Active lease(s) detected ({ids}); "
                "parent escalation recorded in .ops/leases/escalations.jsonl."
            )
        else:
            reason = (
                f"{reason}\n[LEASE AUTO-ESCALATION FAILED] Active lease(s) detected ({ids}); "
                f"failed to persist escalation to .ops/leases/escalations.jsonl: {esc_err}"
            )
    return _deny_response(reason, harness)


_BUS_CHILD_WAIT_SCHEDULE_RE = re.compile(
    r"(?:done\.json\b|bus\s+child|child\s+shift|org_bus|fractalpus\s+bus|launch-one|launch-sniper|"
    r"\b(?:fallback|merge|watch|bus|slot)\b|\bl[123]_[a-z0-9_]*|"
    r"(?:wait(?:ing)?|poll(?:ing)?|check(?:ing)?)\s+(?:for\s+)?(?:l[123]\b|child\b|children\b|shifts?\b|sniper\b|deliverable\.md))",
    re.IGNORECASE,
)

_BUS_CHILD_WAIT_SCHEDULE_BLOCK_REASON = (
    "Do not use blind schedule() timers to wait for bus children — use "
    "fractalpus bus watch --parent-cid <cid> --shifts-dir <dir> --wake-mode any "
    "(WaitMsBeforeAsync=500), which wakes in ~2s."
)


def _is_bus_child_wait_schedule(
    tool_name: str | None,
    args: dict[str, Any],
    payload: dict[str, Any],
) -> bool:
    """Return True if `schedule` with DurationSeconds is used to wait on a bus child/DONE.json."""
    if str(tool_name or "").strip().lower() != "schedule":
        return False
    if args.get("CronExpression") or args.get("cron_expression"):
        return False
    dur = args.get("DurationSeconds")
    if dur is None:
        dur = args.get("duration_seconds")
    if dur is None:
        return False
    timer_cond = args.get("TimerCondition")
    if timer_cond is None:
        timer_cond = args.get("timer_condition")
    if isinstance(timer_cond, str) and timer_cond.strip():
        return True
    parts: list[str] = []
    for key in ("Prompt", "prompt"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val)
    for key in ("prompt", "context"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val)
    text = " ".join(parts)
    if not text:
        return False
    return bool(_BUS_CHILD_WAIT_SCHEDULE_RE.search(text))


def handle_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Route `PreToolUse` and `PreInvocation` hook payloads."""
    ws_root = _resolve_workspace_root(payload)
    topo = _load_topology(ws_root)
    tool_name, args, harness = _extract_tool_info(payload)

    if not topo.get("enforce_topology_hook", True):
        return _allow_response(harness) if tool_name is not None else {}

    level = resolve_caller_level(payload, ws_root)
    velocity_tier = _resolve_velocity_tier(payload, ws_root)
    forbid_edit_levels = set(topo.get("forbid_direct_code_edits_at") or [])
    fanout_law = topo.get("fanout_law") or {}
    law_val = str(fanout_law.get(level, "")).strip().lower()
    l2_mode = str(topo.get("l2_enforce_mode", "nudge")).lower()
    sniper_max_files = int(topo.get("sniper_max_files", 10))

    if tool_name is not None:
        if not tool_name:
            return _allow_response(harness)
        if level in ("L0", "L1", "L2") and _is_bus_child_wait_schedule(tool_name, args, payload):
            return _deny_response(_BUS_CHILD_WAIT_SCHEDULE_BLOCK_REASON, harness)
        active_leases, lease_error = _find_active_ops_leases(ws_root)
        caller_cid = _extract_caller_id(payload)
        if _is_command_tool(tool_name):
            cmd_text = _extract_command_text(args)
            if active_leases and _is_safe_teardown_cmd(cmd_text):
                # Re-read right before authorization to guard against concurrent revocation/expiry.
                fresh_leases, fresh_err = _find_active_ops_leases(ws_root)
                active_leases, lease_error = fresh_leases, fresh_err
                if not fresh_err and any(
                    _lease_entitled_for_teardown(lease, caller_cid=caller_cid, cmd_text=cmd_text)
                    for lease in fresh_leases
                ):
                    return _allow_response(harness)
            tier_block = _detect_illegal_tier_launch(
                level,
                cmd_text,
                allow_l1_to_l3=(velocity_tier == "M"),
            )
            if tier_block is not None:
                _tier_code, tier_reason = tier_block
                return _deny_with_lease_escalation(
                    tier_reason,
                    harness,
                    ws_root=ws_root,
                    payload=payload,
                    level=level,
                    active_leases=active_leases,
                    lease_error=lease_error,
                )

            allowed_globs = list(topo.get("allowed_coordinator_edit_globs") or [])
            allowed_dirs = _resolve_allowed_coordinator_dirs(payload, ws_root)
            is_sniper_ctx, sniper_files = _resolve_sniper_context(payload, ws_root)
            is_l2_sniper = level == "L2" and is_sniper_ctx
            is_declared_l1_sniper = level == "L1" and is_sniper_ctx and bool(sniper_files)

            # Shell file-write bypass guard (L0 always; L1 scoped to sniper_files if declared sniper; non-sniper L2 in strict mode)
            if level in ("L0", "L1") or (level == "L2" and l2_mode == "strict" and not is_l2_sniper):
                effective_shell_globs = allowed_globs + sniper_files if is_declared_l1_sniper else allowed_globs
                bad_write = _detect_shell_file_write_bypass(
                    cmd_text,
                    effective_shell_globs,
                    ws_root,
                    allowed_dirs=allowed_dirs,
                )
                if bad_write is not None:
                    return _deny_with_lease_escalation(
                        build_guard_message(level, "direct_edit", bad_write, topo),
                        harness,
                        ws_root=ws_root,
                        payload=payload,
                        level=level,
                        active_leases=active_leases,
                        lease_error=lease_error,
                    )

            anti_serial_msg = ""
            unbranched_deny: str | None = None
            if level in ("L0", "L1", "L2"):
                n_launch_one = _count_launch_one_calls(cmd_text)
                is_child_launch = _is_legal_child_launch(
                    level,
                    cmd_text,
                    allow_l1_to_l3=(velocity_tier == "M"),
                )
                is_exempt_bus = _is_exempt_bus_control_cmd(cmd_text)
                is_exempt_readonly = _is_exempt_readonly_meta_cmd(cmd_text)
                raw_role = payload.get("role")
                if not raw_role:
                    _card = _resolve_shift_card_dict(payload, ws_root)
                    if isinstance(_card, dict):
                        raw_role = _card.get("role")
                caller_role = str(raw_role or "").strip().lower()
                readonly_roles = {
                    str(r).strip().lower()
                    for r in (topo.get("readonly_exempt_roles") or _DEFAULT_TOPOLOGY["readonly_exempt_roles"])
                    if str(r).strip()
                }
                is_exempt_readonly_role = caller_role in readonly_roles
                l2_is_del, l2_is_verif = (
                    _is_l3_delegation_call(tool_name, args, l2_enforce_mode=l2_mode)
                    if (level == "L2" and l2_mode != "off")
                    else (False, False)
                )
                is_cos_ops = (
                    (
                        (level == "L1" and bool(topo.get("direct_l1_cos_ops", True)))
                        or level == "L2"
                    )
                    and _resolve_is_chief_of_staff(payload, ws_root)
                    and _is_exempt_cos_ops_cmd(cmd_text)
                )
                track_unbranched = (
                    (
                        (level == "L1" and not is_declared_l1_sniper and not is_cos_ops and not is_exempt_readonly and not is_exempt_readonly_role)
                        or (level == "L2" and not is_l2_sniper and not is_cos_ops and not is_exempt_readonly and not is_exempt_readonly_role)
                    )
                    and not is_exempt_bus
                    and not is_child_launch
                )
                if n_launch_one > 0 or is_child_launch or l2_is_del or track_unbranched:
                    def _update_cmd_state(st: dict[str, Any]) -> tuple[bool, tuple[str | None, str]]:
                        changed = False
                        deny_msg: str | None = None
                        warn_msg = ""
                        if n_launch_one > 0:
                            lo_calls = int(st.get("launch_one_calls") or 0) + n_launch_one
                            st["launch_one_calls"] = lo_calls
                            changed = True
                            if lo_calls >= 2:
                                next_lvl = _target_level_for(level, topo)
                                warn_msg = (
                                    f"[ANTI-SERIAL FAN-OUT GUARD] Detected {lo_calls} separate "
                                    f"`launch-one` calls at {level}. Batch parallel {next_lvl} lanes via "
                                    "`fractalpus bus launch --manifest <MANIFEST.json>`."
                                )
                        if is_child_launch:
                            st["child_launches"] = int(st.get("child_launches") or 0) + 1
                            changed = True
                        if l2_is_del:
                            st["l3_delegations"] = int(st.get("l3_delegations") or 0) + 1
                            st["pending_nudge"] = False
                            if l2_is_verif:
                                st["verifier_spawned"] = True
                            changed = True
                        if track_unbranched and int(st.get("child_launches") or 0) == 0:
                            steps = int(st.get("unbranched_cmd_steps") or 0) + 1
                            st["unbranched_cmd_steps"] = steps
                            changed = True
                            if steps >= 8:
                                caller_cid = _extract_caller_id(payload)
                                if caller_cid and _has_child_shift_card(ws_root, caller_cid):
                                    st["child_launches"] = 1
                                    return True, (None, warn_msg)
                                child_lvl = "L2" if level == "L1" else "L3"
                                if level == "L2":
                                    deny_msg = (
                                        f"[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: {level} executed {steps} "
                                        "non-exempt shell commands with zero child launches. "
                                        "Fan out `--level L3` lanes via `fractalpus bus launch-one --level L3` "
                                        "or `fractalpus bus launch --manifest <MANIFEST.json>` "
                                        "(or use sniper mode for `< 4`-file hotfixes)."
                                    )
                                else:
                                    deny_msg = (
                                        f"[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: {level} executed {steps} "
                                        "non-exempt shell commands with zero child launches. "
                                        f"Fan out `--level {child_lvl}` lanes first via "
                                        "`fractalpus bus launch --manifest <MANIFEST.json>`."
                                    )
                        return changed, (deny_msg, warn_msg)

                    _, (unbranched_deny, anti_serial_msg) = _modify_l2_state(payload, _update_cmd_state)
                if unbranched_deny is not None:
                    return _deny_with_lease_escalation(
                        unbranched_deny,
                        harness,
                        ws_root=ws_root,
                        payload=payload,
                        level=level,
                        active_leases=active_leases,
                        lease_error=lease_error,
                    )

            if level == "L0":
                sid = _extract_caller_id(payload) or "default"
                art_dir = payload.get("artifactDirectoryPath")
                ops_state_path = (
                    Path(art_dir) / "l0_ops_guard_state.json"
                    if isinstance(art_dir, str) and art_dir.strip()
                    else None
                )
                ops_dec = l0_ops_guard_decision(cmd_text, session_id=sid, state_path=ops_state_path)
                if ops_dec["block"]:
                    return _deny_with_lease_escalation(
                        ops_dec["message"],
                        harness,
                        ws_root=ws_root,
                        payload=payload,
                        level=level,
                        active_leases=active_leases,
                        lease_error=lease_error,
                    )
                if ops_dec["message"]:
                    return _advisory_response(
                        ops_dec["message"],
                        harness,
                        event_type=_hook_envelope.EventType.PRE_TOOL_USE,
                    )
            elif level == "L1" and not is_declared_l1_sniper and not is_cos_ops:
                sid = _extract_caller_id(payload) or "default"
                art_dir = payload.get("artifactDirectoryPath")
                l1_state_path = (
                    Path(art_dir) / "l1_exec_guard_state.json"
                    if isinstance(art_dir, str) and art_dir.strip()
                    else None
                )
                l1_dec = l1_execution_guard_decision(cmd_text, session_id=sid, state_path=l1_state_path)
                if l1_dec["block"]:
                    return _deny_with_lease_escalation(
                        l1_dec["message"],
                        harness,
                        ws_root=ws_root,
                        payload=payload,
                        level=level,
                        active_leases=active_leases,
                        lease_error=lease_error,
                    )
                if l1_dec["message"]:
                    return _advisory_response(
                        l1_dec["message"],
                        harness,
                        event_type=_hook_envelope.EventType.PRE_TOOL_USE,
                    )

            if anti_serial_msg:
                return _advisory_response(
                    anti_serial_msg,
                    harness,
                    event_type=_hook_envelope.EventType.PRE_TOOL_USE,
                )

            if _IMPULSE_GH_PR_CREATE_RE.search(cmd_text):
                pre_pr_block = _run_fail_closed_pre_pr_gate(ws_root)
                if pre_pr_block:
                    return _deny_with_lease_escalation(
                        pre_pr_block,
                        harness,
                        ws_root=ws_root,
                        payload=payload,
                        level=level,
                        active_leases=active_leases,
                        lease_error=lease_error,
                    )

        # Close invoke_subagent(TypeName="self") & non-allowlisted TypeName bypass at L0/L1/non-sniper L2
        if _is_invoke_subagent(tool_name):
            is_l2_sniper_sub = level == "L2" and _resolve_is_sniper(payload, ws_root)
            if level in ("L0", "L1") or (level == "L2" and not is_l2_sniper_sub):
                sub_type = _extract_subagent_type(args)
                if sub_type and (sub_type == "self" or sub_type not in _ALLOWED_COORDINATOR_SUBAGENT_TYPES):
                    next_lvl = _target_level_for(level, topo)
                    allowlist_str = ", ".join(sorted(_ALLOWED_COORDINATOR_SUBAGENT_TYPES))
                    return _deny_with_lease_escalation(
                        f"[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: {level} must not call "
                        f'`invoke_subagent(TypeName="{sub_type}")`. '
                        f"Allowed coordinator subagent types: {allowlist_str}. "
                        f"Delegate implementation via `fractalpus bus launch-one --level {next_lvl} ...`.",
                        harness,
                        ws_root=ws_root,
                        payload=payload,
                        level=level,
                        active_leases=active_leases,
                        lease_error=lease_error,
                    )

        is_direct_edit = tool_name.strip().lower() in _DIRECT_EDIT_TOOLS_LOWER
        if is_direct_edit:
            extracted_targets = _extract_target_paths(tool_name, args)
            if extracted_targets:
                lock_deny = _check_contract_lock(extracted_targets, payload, ws_root)
                if lock_deny is not None:
                    return _deny_with_lease_escalation(
                        lock_deny,
                        harness,
                        ws_root=ws_root,
                        payload=payload,
                        level=level,
                        active_leases=active_leases,
                        lease_error=lease_error,
                    )
        else:
            extracted_targets = []

        if is_direct_edit and level in forbid_edit_levels:
            allowed_globs = list(topo.get("allowed_coordinator_edit_globs") or [])
            allowed_dirs = _resolve_allowed_coordinator_dirs(payload, ws_root)
            if not extracted_targets:
                msg = build_guard_message(
                    level,
                    "direct_edit",
                    f"{tool_name} (missing target path)",
                    topo,
                )
                return _deny_with_lease_escalation(
                    msg,
                    harness,
                    ws_root=ws_root,
                    payload=payload,
                    level=level,
                    active_leases=active_leases,
                    lease_error=lease_error,
                )

            if level == "L1":
                l1_is_sniper, l1_sniper_files = _resolve_sniper_context(payload, ws_root)
                if l1_is_sniper:
                    l1_product_targets: list[str] = []
                    for target in extracted_targets:
                        if is_allowed_coordinator_path(
                            target,
                            allowed_globs,
                            ws_root,
                            allowed_dirs=allowed_dirs,
                        ):
                            continue
                        cands = _candidate_paths(target, ws_root)
                        norm_target = cands[0] if cands else _strip_extended_length_prefix(target).strip()
                        if norm_target:
                            l1_product_targets.append(norm_target)
                    if not l1_product_targets:
                        return _allow_response(harness)
                    if l1_sniper_files:
                        for norm_target in l1_product_targets:
                            if not _matches_any_glob(norm_target, l1_sniper_files, ws_root):
                                return _deny_response(
                                    f"HARD BLOCK: Sniper L1 edit '{norm_target}' is not in declared sniper_files.",
                                    harness,
                                )

                        def _track_l1_sniper_edit(st: dict[str, Any]) -> tuple[bool, str | None]:
                            edited_files = list(st.get("edited_files") or [])
                            for norm_target in l1_product_targets:
                                if norm_target not in edited_files:
                                    edited_files.append(norm_target)
                            if len(edited_files) > sniper_max_files:
                                return False, (
                                    f"HARD BLOCK: Sniper L1 edit cap exceeded ({len(edited_files)} > {sniper_max_files} files). "
                                    "Delegate via `fractalpus bus launch-one --level L2`."
                                )
                            st["edited_files"] = edited_files
                            return True, None

                        _, l1_sniper_deny = _modify_l2_state(payload, _track_l1_sniper_edit)
                        if l1_sniper_deny is not None:
                            return _deny_response(l1_sniper_deny, harness)
                        return _allow_response(harness)
                    for norm_target in l1_product_targets:
                        if _is_critical_governance_path(norm_target, ws_root):
                            return _deny_response(
                                f"HARD BLOCK: Legacy sniper L1 edit denied on critical governance/hook file '{norm_target}'.",
                                harness,
                            )

            if velocity_tier == "S":
                card = _resolve_shift_card_dict(payload, ws_root)
                raw_globs = payload.get("owned_globs")
                if not isinstance(raw_globs, list) and isinstance(card, dict):
                    raw_globs = card.get("owned_globs")
                allowed_sniper_globs = [
                    str(g).strip() for g in (raw_globs or []) if isinstance(g, str) and str(g).strip()
                ]
                if not allowed_sniper_globs:
                    _, sniper_files = _resolve_sniper_context(payload, ws_root)
                    allowed_sniper_globs = sniper_files
                product_targets: list[str] = []
                for target in extracted_targets:
                    if is_allowed_coordinator_path(
                        target,
                        allowed_globs,
                        ws_root,
                        allowed_dirs=allowed_dirs,
                    ):
                        continue
                    cands = _candidate_paths(target, ws_root)
                    norm_target = cands[0] if cands else _strip_extended_length_prefix(target).strip()
                    if norm_target:
                        product_targets.append(norm_target)
                if (
                    allowed_sniper_globs
                    and len(product_targets) <= sniper_max_files
                    and all(
                        _matches_any_glob(nt, allowed_sniper_globs, ws_root)
                        and not _is_critical_governance_path(nt, ws_root)
                        for nt in product_targets
                    )
                ):
                    return _allow_response(harness)

            for target in extracted_targets:
                if not is_allowed_coordinator_path(
                    target,
                    allowed_globs,
                    ws_root,
                    allowed_dirs=allowed_dirs,
                ):
                    msg = build_guard_message(level, "direct_edit", target, topo)
                    return _deny_response(msg, harness)
            return _allow_response(harness)

        if _is_swarm_add(tool_name, args):
            l2_sprint_ok = level == "L2" and _is_adaptive_sprint_allowed(payload, ws_root, topo, [])
            if level in _HARD_BLOCK_SWARM_ADD_LEVELS:
                msg = build_guard_message(level, "swarm_add", "swarm:add", topo)
                return _deny_response(msg, harness)
            if _is_strict_org_bus_law(law_val) and not l2_sprint_ok:
                msg = build_guard_message(level, "swarm_add", "swarm:add", topo)
                return _deny_response(msg, harness)
            if level == "L2" and l2_mode == "strict" and not l2_sprint_ok:
                return _deny_response(_build_l2_strict_swarm_add_block_message(topo), harness)

        # Mode A L3 multi-file solo-builder physics (NOT worker)
        if level == "L3":
            if _is_swarm_add(tool_name, args) or _is_invoke_subagent(tool_name):
                def _inc_l3_sub(st: dict[str, Any]) -> tuple[bool, None]:
                    st["subagent_spawns"] = int(st.get("subagent_spawns") or 0) + 1
                    return True, None

                _modify_l2_state(payload, _inc_l3_sub)
            elif is_direct_edit and extracted_targets:
                allowed_globs = list(topo.get("allowed_coordinator_edit_globs") or [])
                allowed_dirs = _resolve_allowed_coordinator_dirs(payload, ws_root)
                l3_product_targets: list[str] = []
                for target in extracted_targets:
                    if is_allowed_coordinator_path(
                        target,
                        allowed_globs,
                        ws_root,
                        allowed_dirs=allowed_dirs,
                    ):
                        continue
                    cands = _candidate_paths(target, ws_root)
                    norm_target = cands[0] if cands else _strip_extended_length_prefix(target).strip()
                    if norm_target:
                        l3_product_targets.append(norm_target)
                if l3_product_targets:
                    def _track_l3_edit(st: dict[str, Any]) -> tuple[bool, str | None]:
                        edited_files = list(st.get("edited_files") or [])
                        for norm_target in l3_product_targets:
                            if norm_target not in edited_files:
                                edited_files.append(norm_target)
                        st["edited_files"] = edited_files
                        if len(edited_files) >= 3 and int(st.get("subagent_spawns") or 0) == 0:
                            return True, (
                                f"[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: L3 solo-builder attempted "
                                f"{len(edited_files)} distinct product files ({', '.join(edited_files[:5])}) "
                                "with `subagent_spawns=0`. "
                                'Fan out atomic workers first via `swarm{action:"add", workspace:"inherit"}` '
                                "or `invoke_subagent`."
                            )
                        return True, None

                    _, l3_deny = _modify_l2_state(payload, _track_l3_edit)
                    if l3_deny is not None:
                        return _deny_response(l3_deny, harness)

        if level == "L2" and l2_mode != "off":
            if _is_command_tool(tool_name):
                is_del, is_verif = (False, False)
            else:
                is_del, is_verif = _is_l3_delegation_call(tool_name, args, l2_enforce_mode=l2_mode)
            if is_del:
                def _inc_del(st: dict[str, Any]) -> tuple[bool, None]:
                    st["l3_delegations"] = int(st.get("l3_delegations") or 0) + 1
                    st["pending_nudge"] = False
                    if is_verif:
                        st["verifier_spawned"] = True
                    return True, None

                _modify_l2_state(payload, _inc_del)
            elif is_direct_edit and extracted_targets:
                allowed_globs = list(topo.get("allowed_coordinator_edit_globs") or [])
                allowed_dirs = _resolve_allowed_coordinator_dirs(payload, ws_root)
                soft_limit = int(topo.get("l2_direct_edit_soft_limit", 2))
                product_targets: list[str] = []
                for target in extracted_targets:
                    if is_allowed_coordinator_path(
                        target,
                        allowed_globs,
                        ws_root,
                        allowed_dirs=allowed_dirs,
                    ):
                        continue
                    cands = _candidate_paths(target, ws_root)
                    norm_target = cands[0] if cands else _strip_extended_length_prefix(target).strip()
                    if norm_target:
                        product_targets.append(norm_target)

                if product_targets:
                    if _is_adaptive_sprint_allowed(payload, ws_root, topo, product_targets):
                        return _allow_response(harness)

                    is_sniper, sniper_files = _resolve_sniper_context(payload, ws_root)
                    if is_sniper:
                        if sniper_files:
                            for norm_target in product_targets:
                                if not _matches_any_glob(norm_target, sniper_files, ws_root):
                                    return _deny_response(
                                        f"HARD BLOCK: Sniper L2 edit '{norm_target}' is not in declared sniper_files.",
                                        harness,
                                    )
                        else:
                            for norm_target in product_targets:
                                if _is_critical_governance_path(norm_target, ws_root):
                                    return _deny_response(
                                        f"HARD BLOCK: Legacy sniper L2 edit denied on critical governance/hook file '{norm_target}'.",
                                        harness,
                                    )

                        effective_cap = sniper_max_files if sniper_files else min(3, sniper_max_files)

                        def _track_sniper_edit(st: dict[str, Any]) -> tuple[bool, str | None]:
                            edited_files = list(st.get("edited_files") or [])
                            concern_buckets = list(st.get("concern_buckets") or [])
                            for norm_target in product_targets:
                                if norm_target not in edited_files:
                                    edited_files.append(norm_target)
                                bucket = _classify_concern_bucket(norm_target)
                                if bucket and bucket not in concern_buckets:
                                    concern_buckets.append(bucket)
                            if len(edited_files) > effective_cap:
                                return False, (
                                    f"HARD BLOCK: Sniper L2 edit cap exceeded ({len(edited_files)} > {effective_cap} files). "
                                    "Delegate via `fractalpus bus launch-one --level L3`."
                                )
                            st["edited_files"] = edited_files
                            st["concern_buckets"] = concern_buckets
                            return True, None

                        _, sniper_deny = _modify_l2_state(payload, _track_sniper_edit)
                        if sniper_deny is not None:
                            return _deny_response(sniper_deny, harness)
                        return _allow_response(harness)

                    if l2_mode == "strict" and soft_limit == 0:
                        return _deny_response(
                            _build_l2_soft_limit_zero_block_message(product_targets[0], topo),
                            harness,
                        )

                    def _track_edit(st: dict[str, Any]) -> tuple[bool, str | None]:
                        edited_files = list(st.get("edited_files") or [])
                        concern_buckets = list(st.get("concern_buckets") or [])
                        for norm_target in product_targets:
                            if norm_target not in edited_files:
                                edited_files.append(norm_target)
                            bucket = _classify_concern_bucket(norm_target)
                            if bucket and bucket not in concern_buckets:
                                concern_buckets.append(bucket)
                        st["edited_files"] = edited_files
                        st["concern_buckets"] = concern_buckets
                        crossed = (
                            len(edited_files) >= soft_limit or len(concern_buckets) >= 2
                        ) and int(st.get("l3_delegations") or 0) == 0
                        if crossed:
                            is_sniper = len(edited_files) <= 2 and _resolve_is_sniper(payload, ws_root)
                            if not is_sniper:
                                if l2_mode == "strict":
                                    return True, _build_l2_strict_block_message(st, topo)
                                if l2_mode == "nudge":
                                    st["pending_nudge"] = True
                        return True, None

                    _, deny_msg = _modify_l2_state(payload, _track_edit)
                    if deny_msg is not None:
                        return _deny_response(deny_msg, harness)

        impulse_msg = evaluate_impulse_gate(tool_name, args)
        if impulse_msg:
            return _advisory_response(
                impulse_msg,
                harness,
                event_type=_hook_envelope.EventType.PRE_TOOL_USE,
            )

        return _allow_response(harness)

    # PreInvocation mode
    inv_num = int(payload.get("invocationNum") or 0)
    post_compact = _is_post_compaction(payload)
    if (level in forbid_edit_levels or _is_strict_org_bus_law(law_val)) and (inv_num == 0 or post_compact):
        pulse_msg = ""
        if ws_root is not None:
            pulse = evaluate_portfolio_pulse(ws_root)
            pulse_msg = str(pulse.get("message") or "").strip()
        if post_compact:
            msg = build_guard_message(level, "reminder", level, topo)
            if pulse_msg:
                msg = f"{msg}\n{pulse_msg}"
        else:
            msg = _build_pre_invocation_pulse(level, pulse_msg, sniper_max_files=sniper_max_files)
        return _advisory_response(
            msg,
            harness,
            event_type=_hook_envelope.EventType.PRE_INVOCATION,
        )

    if level == "L2" and topo.get("l2_enforce_mode", "nudge") != "off":
        def _consume_nudge(st: dict[str, Any]) -> tuple[bool, str | None]:
            if st.get("pending_nudge"):
                nudge = _build_l2_pending_nudge(st, topo)
                st["pending_nudge"] = False
                return True, nudge
            return False, None

        _, nudge_msg = _modify_l2_state(payload, _consume_nudge)
        if nudge_msg is not None:
            if inv_num == 0 or post_compact:
                nudge_msg = f"{_build_l2_pre_invocation_reminder(topo)}\n{nudge_msg}"
            return _advisory_response(
                nudge_msg,
                harness,
                event_type=_hook_envelope.EventType.PRE_INVOCATION,
            )
        if post_compact:
            return _advisory_response(
                _build_l2_pre_invocation_reminder(topo),
                harness,
                event_type=_hook_envelope.EventType.PRE_INVOCATION,
            )
        if inv_num == 0:
            return _advisory_response(
                _build_pre_invocation_pulse("L2", sniper_max_files=sniper_max_files),
                harness,
                event_type=_hook_envelope.EventType.PRE_INVOCATION,
            )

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

        # 7. Strict 4-tier default denies L2 direct edit and native swarm add; worker -> allow
        r7_l2_edit = handle_payload({
            "cwd": cwd,
            "level": "L2",
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "app.py")}},
        })
        r7_l2_swarm = handle_payload({
            "cwd": cwd,
            "level": "L2",
            "toolCall": {"name": "swarm", "args": {"action": "add", "name": "w1"}},
        })
        assert r7_l2_edit.get("decision") == "deny", f"L2 edit: {r7_l2_edit}"
        assert r7_l2_swarm.get("decision") == "deny", f"L2 swarm: {r7_l2_swarm}"
        re_ok = handle_payload({
            "cwd": cwd,
            "level": "worker",
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "app.py")}},
        })
        rs_ok = handle_payload({
            "cwd": cwd,
            "level": "worker",
            "toolCall": {"name": "swarm", "args": {"action": "add", "name": "w1"}},
        })
        assert re_ok.get("decision") == "allow", f"worker edit: {re_ok}"
        assert rs_ok.get("decision") == "allow", f"worker swarm: {rs_ok}"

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

        # 9. PreInvocation 1-line pulse (invocationNum=0) & full reminder on postCompaction; invocationNum=1 or L3/worker -> {}
        for lvl, expected_pulse in (
            ("L0", "[FRACTAL-TOPOLOGY GUARD] L0 | GREEN | delegate via fractalpus bus launch-one --level L1"),
            ("L1", "[FRACTAL-TOPOLOGY GUARD] L1 | GREEN | >=11 files: launch-one --level L2 | 1-10 files: launch-sniper --sniper-file <f>"),
        ):
            r9 = handle_payload({"cwd": cwd, "level": lvl, "invocationNum": 0})
            msg9 = r9["injectSteps"][0]["systemMessage"]["systemMessage"]
            assert msg9 == expected_pulse, msg9
            assert "\n" not in msg9, msg9
            assert handle_payload({"cwd": cwd, "level": lvl, "invocationNum": 1}) == {}
            r9_pc = handle_payload({"cwd": cwd, "level": lvl, "invocationNum": 1, "postCompaction": True})
            msg9_pc = r9_pc["injectSteps"][0]["systemMessage"]["systemMessage"]
            assert "fractalpus board" in msg9_pc and "Epics & Sub-Issues" in msg9_pc and "\n" in msg9_pc, msg9_pc
        l2_rem_art = Path(td) / "art_l2_rem"
        r9_l2 = handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(l2_rem_art),
            "invocationNum": 0,
        })
        msg9_l2 = r9_l2["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert msg9_l2 == "[FRACTAL-TOPOLOGY GUARD] L2 | GREEN | >=11 files: launch-one --level L3 | 1-10 files: launch-sniper --sniper-file <f>", msg9_l2
        assert "\n" not in msg9_l2, msg9_l2
        r9_l2_pc = handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(l2_rem_art),
            "invocationNum": 1,
            "checkpointNum": 2,
        })
        msg9_l2_pc = r9_l2_pc["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "Active caller level is L2 (`org_bus:L3`)" in msg9_l2_pc and "fractalpus bus launch-one --level L3" in msg9_l2_pc and "verifier" in msg9_l2_pc.lower(), msg9_l2_pc
        assert "fractalpus bus launch-one --level L3" in msg9_l2_pc, msg9_l2_pc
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

        # L3 impulse edit -> advisory injectSteps with terminationBehavior == ""
        imp_art = Path(td) / "art_l3_imp"
        r13_adv = handle_payload({
            "cwd": cwd,
            "level": "L3",
            "artifactDirectoryPath": str(imp_art),
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "a.py"), "Replacement": "time.sleep(1)"}},
        })
        assert r13_adv.get("terminationBehavior") == "" and "injectSteps" in r13_adv, r13_adv
        assert "[IMPULSE-GATE — CURE THE SOURCE]" in r13_adv["injectSteps"][0]["systemMessage"]["systemMessage"], r13_adv

        # L3 healthy edit stays allow (Codex stays {})
        assert handle_payload({
            "cwd": cwd,
            "level": "L3",
            "artifactDirectoryPath": str(imp_art),
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "a.py"), "Replacement": "return 42"}},
        }) == {"decision": "allow"}
        assert handle_payload({
            "cwd": cwd,
            "level": "L3",
            "artifactDirectoryPath": str(imp_art),
            "tool_name": "edit_file",
            "tool_input": {"Path": str(repo / "src" / "a.py"), "Replacement": "return 42"},
        }) == {}

        # 14. L3 normalization & permissions
        l3_norm_art = Path(td) / "art_l3_norm"
        for raw_l3 in ("L3", "l3", "level-3", "level_3", "level3", "level 3", "3"):
            assert _normalize_level(raw_l3) == "L3", raw_l3
            assert handle_payload({
                "cwd": cwd,
                "level": raw_l3,
                "artifactDirectoryPath": str(l3_norm_art),
                "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "x.py")}},
            }) == {"decision": "allow"}
            assert handle_payload({
                "cwd": cwd,
                "level": raw_l3,
                "artifactDirectoryPath": str(l3_norm_art),
                "toolCall": {"name": "swarm", "args": {"action": "add", "name": "sub-1"}},
            }) == {"decision": "allow"}
            assert handle_payload({
                "cwd": cwd,
                "level": raw_l3,
                "artifactDirectoryPath": str(l3_norm_art),
                "toolCall": {"name": "invoke_subagent", "args": {"Role": "Verifier"}},
            }) == {"decision": "allow"}

        # 15. L2->L3 sidecar tracker (nudge, delegation unlock, sniper hatch, strict mode)
        ops_dir.mkdir(parents=True, exist_ok=True)
        (ops_dir / "fractalpus.json").write_text(
            json.dumps({"topology": {"l2_enforce_mode": "nudge", "l2_direct_edit_soft_limit": 2}}),
            encoding="utf-8",
        )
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

        # Strict mode blocks L2 swarm add, blocks crossing edit until delegation, and allows invoke_subagent
        strict_art = Path(td) / "art_l2_strict"
        ops_dir.mkdir(parents=True, exist_ok=True)
        (ops_dir / "fractalpus.json").write_text(
            json.dumps({"topology": {"l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 2}}),
            encoding="utf-8",
        )
        strict_swarm = handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(strict_art),
            "toolCall": {"name": "swarm", "args": {"action": "add", "name": "native-w"}},
        })
        assert strict_swarm.get("decision") == "deny", strict_swarm
        assert "fractalpus bus launch-one --level L3" in strict_swarm["reason"], strict_swarm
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
        }).get("decision") == "deny"
        assert handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(strict_art),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "fractalpus bus launch-one --level L3 --role builder"}},
        }).get("decision") == "allow"
        assert handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(strict_art),
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "scripts" / "y.py")}},
        }) == {"decision": "allow"}

        # Strict mode with l2_direct_edit_soft_limit=0:
        # (a) valid sniper L2 is ALLOWED
        # (b) non-sniper L2 is DENIED with l2_direct_edit_soft_limit=0 and launch-one --level L3
        soft0_art = Path(td) / "art_l2_soft0"
        (ops_dir / "fractalpus.json").write_text(
            json.dumps({"topology": {"l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 0}}),
            encoding="utf-8",
        )
        assert _load_topology(repo)["l2_direct_edit_soft_limit"] == 0
        handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(soft0_art),
            "toolCall": {"name": "invoke_subagent", "args": {"Role": "l3-impl"}},
        })
        soft0_sniper_ok = handle_payload({
            "cwd": cwd,
            "level": "L2",
            "sniper": True,
            "artifactDirectoryPath": str(soft0_art),
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "scripts" / "first.py")}},
        })
        assert soft0_sniper_ok.get("decision") == "allow", soft0_sniper_ok
        soft0_deny = handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(soft0_art),
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "scripts" / "second.py")}},
        })
        assert soft0_deny.get("decision") == "deny", soft0_deny
        assert "l2_direct_edit_soft_limit=0" in soft0_deny["reason"], soft0_deny
        assert "fractalpus bus launch-one --level L3" in soft0_deny["reason"], soft0_deny
        (ops_dir / "fractalpus.json").unlink()

        # 16. Hard-block L4+ launches at ANY level + P2 regex/bypass/false-positive checks
        for lvl in ("L0", "L1", "L2", "L3", "worker"):
            for bad_cmd in (
                "python -B scripts/org_bus.py launch-one --level L4 --role builder",
                "fractalpus bus launch --level level-5",
                "python -m scripts.org_bus launch-one --lev=L4",
                "python -m fractalpus.cli bus launch-one --level L4",
                '$lvl = "L4"; fractalpus bus launch-one --level $lvl',
                '$a = @("--level", "L4"); fractalpus bus launch-one @a',
            ):
                blk = handle_payload({
                    "cwd": cwd,
                    "level": lvl,
                    "toolCall": {"name": "run_command", "args": {"CommandLine": bad_cmd}},
                })
                assert blk.get("decision") == "deny", (lvl, bad_cmd, blk)
                assert "HARD BLOCK: Depth > L3 (L4+) is forbidden" in blk["reason"], blk

        benign_art = Path(td) / "art_l2_benign"
        ops_dir.mkdir(parents=True, exist_ok=True)
        (ops_dir / "fractalpus.json").write_text(
            json.dumps({"topology": {"l2_enforce_mode": "nudge", "l2_direct_edit_soft_limit": 2}}),
            encoding="utf-8",
        )
        for benign_cmd in (
            "# fractalpus bus launch-one --level L4",
            "pytest -k l4_block # fractalpus bus launch-one --level L4",
            "python -m pytest tests/test_guard.py -k 'fractalpus bus launch-one --level L4'",
            "rg 'fractalpus bus launch-one --level L4' hooks/",
            "Select-String 'fractalpus bus launch-one --level L4' hooks/fractal_topology_guard.py",
            "Write-Host 'fractalpus bus launch-one --level L4'",
            "Set-Content note.txt 'fractalpus bus launch-one --level L4'",
        ):
            ok_cmd = handle_payload({
                "cwd": cwd,
                "level": "L2",
                "artifactDirectoryPath": str(benign_art),
                "toolCall": {"name": "run_command", "args": {"CommandLine": benign_cmd}},
            })
            assert ok_cmd.get("decision") == "allow", (benign_cmd, ok_cmd)
        (ops_dir / "fractalpus.json").unlink()

        assert _strip_extended_length_prefix(r"\\?\C:\repo\src\a.py") == "C:/repo/src/a.py"
        assert _strip_extended_length_prefix(r"\\?\UNC\server\share\a.py") == "//server/share/a.py"

        # 17. Immutable contract lock (contract.sha256)
        fake_hash = "a" * 64
        (repo / _CONTRACT_FILENAME).write_text(f"# pinned\n{fake_hash}  src/locked.py\n", encoding="utf-8")
        (ops_dir / _CONTRACT_FILENAME).write_text(f"{fake_hash} *.ops/CURRENT.md\n", encoding="utf-8")
        for lvl in ("L0", "L1", "L2", "L3", "worker"):
            cd_deny = handle_payload({
                "cwd": cwd,
                "level": lvl,
                "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "locked.py")}},
            })
            assert cd_deny.get("decision") == "deny" and "contract.sha256" in cd_deny["reason"], (lvl, cd_deny)
        # apply_patch pinned target denied
        ap_deny = handle_payload({
            "cwd": cwd,
            "level": "L3",
            "toolCall": {"name": "apply_patch", "args": {"patch": "*** Begin Patch\n*** Update File: src/locked.py\n*** End Patch"}},
        })
        assert ap_deny.get("decision") == "deny" and "contract.sha256" in ap_deny["reason"], ap_deny
        # L0 allowed coordinator path still blocked when pinned
        l0_ops_deny = handle_payload({
            "cwd": cwd,
            "level": "L0",
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / ".ops" / "CURRENT.md")}},
        })
        assert l0_ops_deny.get("decision") == "deny" and "contract.sha256" in l0_ops_deny["reason"], l0_ops_deny
        # Bad unlock tokens fail closed (expired, missing reason, non-L1, corrupt JSON)
        for bad_tok in (
            {"path": "src/locked.py", "unlocked_by": "L1", "Reason": "ok", "Expiry": "2020-01-01T00:00:00Z"},
            {"path": "src/locked.py", "unlocked_by": "L1", "Reason": "  ", "Expiry": "2099-01-01T00:00:00Z"},
            {"path": "src/locked.py", "unlocked_by": "L2", "Reason": "ok", "Expiry": "2099-01-01T00:00:00Z"},
            {"path": "src/locked.py", "unlocked_by": "invalid_role", "Reason": "ok", "Expiry": "2099-01-01T00:00:00Z"},
        ):
            bd = handle_payload({
                "cwd": cwd,
                "level": "L3",
                "contractUnlock": bad_tok,
                "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "locked.py")}},
            })
            assert bd.get("decision") == "deny", (bad_tok, bd)
        (ops_dir / _CONTRACT_UNLOCK_FILENAME).write_text("{corrupt", encoding="utf-8")
        assert handle_payload({
            "cwd": cwd,
            "level": "L3",
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "locked.py")}},
        }).get("decision") == "deny"
        # Valid L1 unlock token allows edit
        (ops_dir / _CONTRACT_UNLOCK_FILENAME).write_text(
            json.dumps({
                "path": "src/locked.py",
                "unlocked_by": "L1",
                "Reason": "Approved contract bump",
                "Expiry": "2099-01-01T00:00:00Z",
            }),
            encoding="utf-8",
        )
        lock_art = Path(td) / "art_l3_lock"
        assert handle_payload({
            "cwd": cwd,
            "level": "L3",
            "artifactDirectoryPath": str(lock_art),
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "locked.py")}},
        }).get("decision") == "allow"
        (ops_dir / _CONTRACT_UNLOCK_FILENAME).unlink()
        (ops_dir / _CONTRACT_FILENAME).unlink()
        (repo / _CONTRACT_FILENAME).unlink()

        # 18. P1-B6 atomic write retry + _l2_state_lock / _modify_l2_state
        retry_path = Path(td) / "retry_state.json"
        orig_replace = os.replace
        calls = {"n": 0}

        def _flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
            calls["n"] += 1
            if calls["n"] < 3:
                raise PermissionError("simulated transient lock")
            orig_replace(src, dst)

        os.replace = _flaky_replace  # type: ignore[assignment]
        try:
            _atomic_write_json(retry_path, {"ok": True})
        finally:
            os.replace = orig_replace  # type: ignore[assignment]
        assert calls["n"] == 3 and json.loads(retry_path.read_text(encoding="utf-8")) == {"ok": True}

    print("PASS: all 18 fractal_topology_guard checks verified.")
    return 0


def _fail_closed_response(reason: str, payload: Any = None) -> dict[str, Any]:
    """Build a fail-closed deny response understood by both Antigravity and Codex/Claude."""
    safe_reason = _hook_envelope.redact_secret_text(reason, max_len=360)
    if isinstance(payload, dict):
        detected = _hook_envelope.detect_harness(payload)
        if detected == _hook_envelope.Harness.ANTIGRAVITY:
            return _hook_envelope.format_hook_response(
                decision="deny",
                reason=safe_reason,
                harness=_hook_envelope.Harness.ANTIGRAVITY,
                event_type=_hook_envelope.EventType.PRE_TOOL_USE,
            )
    return _hook_envelope.format_hook_response(
        decision="deny",
        reason=safe_reason,
        harness=_hook_envelope.Harness.CODEX,
        event_type=_hook_envelope.EventType.PRE_TOOL_USE,
    )


def _read_stdin_raw() -> str:
    """Read UTF-8 stdin text (stripping BOM), letting I/O errors propagate to `main()`."""
    stdin_buf = getattr(sys.stdin, "buffer", None)
    if stdin_buf is not None:
        raw_bytes = stdin_buf.read()
        if not raw_bytes:
            return ""
        return raw_bytes.decode("utf-8-sig", errors="replace")
    return sys.stdin.read().lstrip("\ufeff")


def main() -> None:
    if len(sys.argv) == 2 and sys.argv[1] == "--self-test":
        raise SystemExit(_run_self_test())
    payload: Any = None
    try:
        raw = _read_stdin_raw()
        cleaned = raw.strip()
        if not cleaned:
            _hook_envelope.emit_response({})
            return
        parsed = json.loads(cleaned)
        if not isinstance(parsed, dict):
            detail = _hook_envelope.redact_secret_text(
                f"expected JSON object, got {type(parsed).__name__}",
                max_len=200,
            )
            sys.stderr.write(f"[fractal_topology_guard] ERROR: invalid stdin payload: {detail}\n")
            sys.stderr.flush()
            _hook_envelope.emit_response(
                _fail_closed_response(f"[FRACTAL-TOPOLOGY GUARD] FAIL-CLOSED: invalid stdin payload ({detail}).")
            )
            return
        payload = parsed
        _hook_envelope.emit_response(handle_payload(payload))
    except (json.JSONDecodeError, ValueError) as exc:
        detail = _hook_envelope.redact_secret_text(f"{type(exc).__name__}: {exc}", max_len=200)
        sys.stderr.write(f"[fractal_topology_guard] ERROR: malformed JSON on stdin: {detail}\n")
        sys.stderr.flush()
        _hook_envelope.emit_response(
            _fail_closed_response(f"[FRACTAL-TOPOLOGY GUARD] FAIL-CLOSED: malformed JSON on stdin ({detail}).")
        )
    except Exception as exc:
        detail = _hook_envelope.redact_secret_text(f"{type(exc).__name__}: {exc}", max_len=200)
        sys.stderr.write(f"[fractal_topology_guard] ERROR: unhandled guard exception: {detail}\n")
        sys.stderr.flush()
        _hook_envelope.emit_response(
            _fail_closed_response(
                f"[FRACTAL-TOPOLOGY GUARD] FAIL-CLOSED: internal guard error ({detail}).",
                payload=payload,
            )
        )


if __name__ == "__main__":
    main()
