"""Autonomic Pre-Flight Worktree Isolation Guard (Issue #4937).

Pure Python 3.10+ stdlib only, zero PYTHONPATH required (`python -I` safe),
LF line endings, fast (<10ms; <1ms skip for non-shell tools).

Blocks branch creation and commits directly inside a primary git repo checkout
for non-L0/non-chief-of-staff agents, steering them to `git worktree add`.
Always allows isolated linked worktrees (`.git` file), `git worktree` ops,
read-only git commands, and L0/chief-of-staff fast-forward/release ops.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import types
from pathlib import Path
from typing import Any

_HOOKS_DIR = Path(__file__).resolve().parent.parent
_MODULE_CACHE: dict[str, Any] = {}

_SHELL_TOOLS: frozenset[str] = frozenset({
    "run_command",
    "bash",
    "shell",
    "powershell",
    "pwsh",
    "cmd",
    "execute_command",
})

_CD_CMDS: frozenset[str] = frozenset({
    "cd",
    "chdir",
    "set-location",
    "sl",
    "push-location",
    "pushd",
})

_GIT_EXES: frozenset[str] = frozenset({"git", "git.exe"})

_WORKTREE_ALLOWED_SUBCMDS: frozenset[str] = frozenset({
    "add",
    "list",
    "remove",
    "prune",
})

_READ_ONLY_GIT_SUBCMDS: frozenset[str] = frozenset({
    "status",
    "diff",
    "log",
    "rev-parse",
    "fetch",
    "show",
    "ls-files",
})

_COS_ROLES: frozenset[str] = frozenset({
    "chief_of_staff",
    "cos",
    "l0",
})


def _ensure_hooks_package() -> None:
    if "hooks" not in sys.modules:
        hooks_pkg = types.ModuleType("hooks")
        hooks_pkg.__path__ = [str(_HOOKS_DIR)]  # type: ignore[attr-defined]
        hooks_pkg.__package__ = "hooks"
        sys.modules["hooks"] = hooks_pkg


def _load_sibling_module(name: str) -> Any:
    """Lazy-load a module from `hooks/` without requiring PYTHONPATH."""
    cached = _MODULE_CACHE.get(name)
    if cached is not None:
        return cached
    _ensure_hooks_package()
    module_path = _HOOKS_DIR / f"{name}.py"
    cache_key = f"hooks.{name}"
    existing = sys.modules.get(cache_key)
    if existing is not None and getattr(existing, "__file__", None):
        try:
            if Path(existing.__file__).resolve() == module_path.resolve():
                _MODULE_CACHE[name] = existing
                return existing
        except OSError:
            pass
    spec = importlib.util.spec_from_file_location(cache_key, str(module_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load sibling hook module {name!r} from {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[cache_key] = module
    setattr(sys.modules["hooks"], name, module)
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(cache_key, None)
        raise
    _MODULE_CACHE[name] = module
    return module


def _extract_command_string(payload: dict[str, Any], event: Any | None) -> str:
    tool_input: dict[str, Any] = {}
    if event is not None and isinstance(getattr(event, "tool_input", None), dict):
        tool_input = event.tool_input
    else:
        for key in ("tool_input", "input", "parameters", "args"):
            val = payload.get(key)
            if isinstance(val, dict):
                tool_input = val
                break
        if not tool_input and isinstance(payload.get("toolCall"), dict):
            args = payload["toolCall"].get("args")
            if isinstance(args, dict):
                tool_input = args
    for key in ("CommandLine", "command", "command_line", "cmd", "script"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def _extract_initial_cwd(payload: dict[str, Any], event: Any | None) -> str:
    for source in (payload, event):
        if source is None:
            continue
        if isinstance(source, dict):
            for key in ("cwd", "workspace_root", "repo_root"):
                val = source.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
            for list_key in ("workspacePaths", "workspace_paths"):
                vals = source.get(list_key)
                if isinstance(vals, list) and vals and isinstance(vals[0], str) and vals[0].strip():
                    return vals[0].strip()
        else:
            ev_cwd = getattr(source, "cwd", "")
            if isinstance(ev_cwd, str) and ev_cwd.strip():
                return ev_cwd.strip()
            ws_paths = getattr(source, "workspace_paths", None)
            if isinstance(ws_paths, (list, tuple)) and ws_paths and isinstance(ws_paths[0], str) and ws_paths[0].strip():
                return ws_paths[0].strip()
    return os.getcwd()


def _resolve_path(base: Path, target: str) -> Path:
    raw = target.strip()
    if not raw:
        return base
    expanded = Path(raw).expanduser()
    if expanded.is_absolute():
        return expanded
    return base / expanded


def _basename_lower(token: str) -> str:
    return os.path.basename(token.replace("\\", "/")).lower()


def _parse_cd_target(tokens: list[str], strip_quotes: Any) -> str | None:
    if not tokens:
        return None
    cmd = _basename_lower(strip_quotes(tokens[0]))
    if cmd not in _CD_CMDS:
        return None
    args = tokens[1:]
    if not args:
        return None
    i = 0
    while i < len(args):
        raw = strip_quotes(args[i]).strip()
        low = raw.lower()
        if low in ("-path", "-literalpath"):
            if i + 1 < len(args):
                return strip_quotes(args[i + 1]).strip()
            return None
        if low.startswith(("-path:", "-literalpath:")):
            return raw.split(":", 1)[1].strip()
        if low == "/d" and cmd == "cd":
            i += 1
            continue
        if low.startswith("-"):
            i += 1
            continue
        return raw
    return None


def _classify_git_checkout(path: Path) -> tuple[str, Path | None]:
    """Walk up from `path` looking for `.git`.

    Returns:
      ("linked", repo_dir) if `.git` is a file (linked worktree).
      ("primary", repo_dir) if `.git` is a directory (primary checkout).
      ("none", None) if no `.git` was found.
    """
    try:
        cur = path.resolve()
    except OSError:
        cur = path
    for candidate in (cur, *cur.parents):
        dot_git = candidate / ".git"
        try:
            if dot_git.is_file():
                return ("linked", candidate)
            if dot_git.is_dir():
                return ("primary", candidate)
        except OSError:
            continue
    return ("none", None)


def _extract_agent_identity(
    payload: dict[str, Any],
    event: Any | None,
    repo_root: Path,
) -> tuple[str, str]:
    """Return `(level, role)` from payload/metadata/context or `.ops/shifts/` card."""
    level = ""
    role = ""

    def _pull_from(mapping: Any) -> None:
        nonlocal level, role
        if not isinstance(mapping, dict):
            return
        if not level:
            for key in ("level", "agent_level"):
                val = mapping.get(key)
                if isinstance(val, str) and val.strip():
                    level = val.strip()
                    break
        if not role:
            for key in ("role", "agent_role"):
                val = mapping.get(key)
                if isinstance(val, str) and val.strip():
                    role = val.strip()
                    break

    _pull_from(payload)
    for container in ("metadata", "context"):
        _pull_from(payload.get(container))

    if level or role:
        return (level, role)

    # Fast fail-open lookup in <repo_root>/.ops/shifts/
    shifts_dir = repo_root / ".ops" / "shifts"
    if not shifts_dir.is_dir():
        return ("", "")

    cid = ""
    if event is not None:
        cid = str(getattr(event, "conversation_id", "") or getattr(event, "session_id", "") or "").strip()
    if not cid:
        for key in ("conversation_id", "conversationId", "session_id", "sessionId"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                cid = val.strip()
                break
    if not cid:
        return ("", "")

    try:
        env = _load_sibling_module("_hook_envelope")
        safe_id = env.safe_cid(cid)
    except Exception:  # noqa: BLE001
        safe_id = "".join(c if (c.isalnum() or c in "_.-") else "_" for c in cid)

    direct_card = shifts_dir / f"{safe_id}.json"
    if direct_card.is_file():
        try:
            data = json.loads(direct_card.read_text(encoding="utf-8-sig"))
            _pull_from(data)
            return (level, role)
        except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError):
            pass

    try:
        with os.scandir(shifts_dir) as it:
            for entry in it:
                if not entry.name.endswith(".json") or not entry.is_file():
                    continue
                try:
                    data = json.loads(Path(entry.path).read_text(encoding="utf-8-sig"))
                except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(data, dict):
                    continue
                entry_cid = str(data.get("conversation_id") or data.get("session_id") or "").strip()
                if entry_cid and entry_cid == cid:
                    _pull_from(data)
                    return (level, role)
    except OSError:
        pass

    return ("", "")


def _is_l0_or_cos(level: str, role: str) -> bool:
    return level.strip().upper() == "L0" or role.strip().lower() in _COS_ROLES


def _parse_git_invocation(tokens: list[str], strip_quotes: Any) -> tuple[str | None, str, list[str]] | None:
    """Parse a git command segment.

    Returns `(git_c_dir, subcommand, sub_args)` or `None` if not a git command.
    """
    if not tokens:
        return None
    exe = _basename_lower(strip_quotes(tokens[0]))
    if exe not in _GIT_EXES:
        return None

    git_c_dir: str | None = None
    i = 1
    n = len(tokens)
    while i < n:
        tok = strip_quotes(tokens[i]).strip()
        if tok == "-C" and i + 1 < n:
            git_c_dir = strip_quotes(tokens[i + 1]).strip()
            i += 2
            continue
        if tok.startswith("-C") and len(tok) > 2:
            git_c_dir = tok[2:].strip()
            i += 1
            continue
        if tok in ("-c", "--git-dir", "--work-tree", "--namespace") and i + 1 < n:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return (git_c_dir, tok.lower(), [strip_quotes(t).strip() for t in tokens[i + 1 :]])
    return None


def _is_allowed_in_primary(subcmd: str, args: list[str], is_privileged: bool) -> bool:
    if subcmd == "worktree":
        return bool(args) and args[0].lower() in _WORKTREE_ALLOWED_SUBCMDS

    if subcmd in _READ_ONLY_GIT_SUBCMDS:
        return True

    if subcmd == "remote":
        return bool(not args or args[0] in ("-v", "--verbose"))

    if subcmd == "config":
        return bool(any(a in ("--get", "--get-all", "--get-regexp", "--list", "-l") for a in args))

    if subcmd == "branch":
        mutating_flags = ("-d", "-D", "--delete", "-m", "-M", "--move", "-c", "-C", "--copy", "--set-upstream-to", "-u")
        if any(a in mutating_flags for a in args):
            return False
        return bool(not args or all(a.startswith("-") for a in args))

    if is_privileged:
        if subcmd == "pull" and "--ff-only" in args:
            return True
        if subcmd == "merge" and "--ff-only" in args:
            return True
        if subcmd == "tag":
            return True
        if subcmd == "push" and len(args) >= 2 and args[0] == "origin" and args[1].startswith("v"):
            return True

    return True


def _is_blocked_mutation(subcmd: str, args: list[str]) -> str | None:
    if subcmd == "commit":
        return "git commit"
    if subcmd == "checkout" and any(a in ("-b", "-B") for a in args):
        return "git checkout -b/-B"
    if subcmd == "switch" and any(a in ("-c", "-C", "--create", "--force-create") for a in args):
        return "git switch -c/-C/--create"
    return None


def evaluate(payload: dict[str, Any], event: Any | None = None) -> dict[str, Any] | None:
    """Evaluate a PreToolUse payload and return a deny dict or None (allow)."""
    if not isinstance(payload, dict) or not payload:
        return None

    env = _load_sibling_module("_hook_envelope")
    if event is None:
        event = env.parse_hook_event(payload, default_event=env.EventType.PRE_TOOL_USE)

    tool_lower = str(getattr(event, "tool_name", "") or "").strip().lower()
    if tool_lower not in _SHELL_TOOLS:
        return None

    raw_cmd = _extract_command_string(payload, event)
    if not raw_cmd:
        return None

    # Fast check: skip parsing if neither `git` nor a directory change is possible.
    low_cmd = raw_cmd.lower()
    if "git" not in low_cmd:
        return None

    shell_split = _load_sibling_module("_shell_split")
    normalized = shell_split.normalize_ps_command(raw_cmd)
    segments = shell_split.split_shell_segments(normalized)
    if not segments:
        return None

    current_cwd = Path(_extract_initial_cwd(payload, event))

    for seg in segments:
        tokens, ok = shell_split.tokenize_shell_segment(seg)
        if not ok or not tokens:
            continue

        cd_target = _parse_cd_target(tokens, shell_split.strip_shell_quotes)
        if cd_target is not None:
            current_cwd = _resolve_path(current_cwd, cd_target)
            continue

        parsed_git = _parse_git_invocation(tokens, shell_split.strip_shell_quotes)
        if parsed_git is None:
            continue

        git_c_dir, subcmd, sub_args = parsed_git
        effective_dir = _resolve_path(current_cwd, git_c_dir) if git_c_dir else current_cwd

        blocked_op = _is_blocked_mutation(subcmd, sub_args)
        if blocked_op is None:
            continue

        checkout_kind, repo_root = _classify_git_checkout(effective_dir)
        if checkout_kind != "primary" or repo_root is None:
            continue

        level, role = _extract_agent_identity(payload, event, repo_root)
        is_privileged = _is_l0_or_cos(level, role)
        if _is_allowed_in_primary(subcmd, sub_args, is_privileged) and subcmd not in ("commit", "checkout", "switch"):
            continue

        role_desc = f"{level}/{role}".strip("/") or "unknown"
        reason = (
            f"[WORKTREE-ISOLATION-GUARD] BLOCKED `{blocked_op}` inside primary checkout "
            f"`{repo_root}` for role `{role_desc}`. "
            "Create and work in an isolated linked worktree instead: "
            "`git worktree add <worktree_path> -b <branch> origin/main`."
        )
        return env.format_hook_response(
            decision="deny",
            reason=reason,
            harness=event.harness,
            event_type=env.EventType.PRE_TOOL_USE,
        )

    return None


def handle_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Handle a raw PreToolUse payload, returning `{}` when allowed."""
    res = evaluate(payload)
    return res if isinstance(res, dict) else {}
