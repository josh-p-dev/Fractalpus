"""Self-registering PreToolUse guard cell for SmartScript ad-hoc shell interception.

Bridges `fractalpus.smartscripts.adhoc_interceptor` into
`hooks/fractal_topology_guard.py` -> `hooks/pre_tool_use_dispatcher.py` via
`hooks/guards` auto-discovery, with `<2ms` overhead and strict fail-open
semantics.

Pure Python 3.10+ stdlib only. Zero eager heavy imports. LF line endings.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_HOOKS_DIR = Path(__file__).resolve().parent.parent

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

_EXTRA_HANDLER_COMMAND_TOOLS: frozenset[str] = frozenset({
    "pwsh",
    "execute_command",
})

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

_INTERCEPTOR_MOD: Any = None
_HOOK_ENVELOPE_MOD: Any = None

_L0_ALLOW_PREFIX_RE = re.compile(
    r"^\s*fractalpus\s+(?:smartscripts|board|bus|status)\b",
    re.IGNORECASE,
)
_L0_MULTI_STEP_RE = re.compile(r"(?:;|&&|\|\|)")
_L0_OPS_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:exorcist|exorcise|worktree\s+remove|worktree\s+prune)\b", re.IGNORECASE), "exorcise-fast"),
    (re.compile(r"\b(?:feedback|redact(?:ed)?\s+draft)\b", re.IGNORECASE), "feedback-collect"),
    (re.compile(r"\b(?:upgrade|pip\s+install|git\s+pull\s+--ff-only)\b", re.IGNORECASE), "update-and-verify"),
    (re.compile(r"\b(?:doctor|setup|init-org|self-heal|heal)\b", re.IGNORECASE), "setup-and-heal"),
)


def _detect_level_marker(payload: dict[str, Any] | None) -> str:
    """Return normalized org level (e.g. 'L0') from payload or env, else ''."""
    if isinstance(payload, dict):
        for key in ("level", "org_level", "agent_level", "role_level"):
            raw = payload.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip().upper()
    env_val = os.environ.get("FRACTALPUS_LEVEL", "").strip().upper()
    return env_val


def _match_l0_adhoc_ops_nudge(cmd_text: str) -> tuple[str, str] | None:
    """Return ``(smartscript_id, guidance)`` when an L0 runs ad-hoc multi-step ops."""
    stripped = (cmd_text or "").strip()
    if not stripped or _L0_ALLOW_PREFIX_RE.match(stripped):
        return None
    if not _L0_MULTI_STEP_RE.search(stripped):
        return None
    for pattern, script_id in _L0_OPS_RULES:
        if pattern.search(stripped):
            reason = (
                f"[L0 OPS GUARD] Avoid ad-hoc multi-step ops directly at L0. "
                f"Run the 3-Gear SmartScript: `fractalpus smartscripts run {script_id}` "
                f"or delegate via `fractalpus bus launch-one --level L1 --role chief_of_staff`."
            )
            return script_id, reason
    return None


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
        except Exception:
            pass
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


def _get_interceptor() -> Any:
    """Lazily load and cache `fractalpus.smartscripts.adhoc_interceptor` (plugin-root first)."""
    global _INTERCEPTOR_MOD
    if _INTERCEPTOR_MOD is not None:
        return _INTERCEPTOR_MOD
    mod_name = "fractalpus.smartscripts.adhoc_interceptor"
    path = _REPO_ROOT / "fractalpus" / "smartscripts" / "adhoc_interceptor.py"
    if path.is_file():
        spec = importlib.util.spec_from_file_location(mod_name, path)
        if spec is not None and spec.loader is not None:
            mod = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = mod
            try:
                spec.loader.exec_module(mod)
                _INTERCEPTOR_MOD = mod
                return mod
            except Exception:
                sys.modules.pop(mod_name, None)
    try:
        from fractalpus.smartscripts import adhoc_interceptor as mod

        _INTERCEPTOR_MOD = mod
        return mod
    except Exception:
        pass
    try:
        mod = importlib.import_module(mod_name)
        _INTERCEPTOR_MOD = mod
        return mod
    except Exception:
        pass

    existing = sys.modules.get(mod_name)
    if existing is not None:
        _INTERCEPTOR_MOD = existing
        return existing

    raise ImportError(f"Cannot locate {mod_name} at {path}")


def _normalize_tool_base(tool_name: Any) -> str:
    norm = str(tool_name or "").strip().lower()
    return norm.rsplit(":", 1)[-1].rsplit("/", 1)[-1]


def _is_command_tool_name(tool_name: Any) -> bool:
    return _normalize_tool_base(tool_name) in _COMMAND_TOOLS


def _extract_cmd_text(args: Any) -> str:
    if not isinstance(args, dict):
        return ""
    for key in _COMMAND_ARG_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val
        if isinstance(val, list) and val:
            return " ".join(str(x) for x in val if isinstance(x, (str, int, float)))
    return ""


def _resolve_ws_root(payload: dict[str, Any], tool_args: dict[str, Any] | None = None) -> Path:
    """Resolve workspace root from payload fields, tool_input.cwd, or Path.cwd()."""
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

    if isinstance(tool_args, dict):
        for key in ("cwd", "Cwd", "workingDirectory", "working_directory"):
            val = tool_args.get(key)
            if isinstance(val, str) and val.strip():
                return Path(val.strip())

    tool_input = payload.get("tool_input")
    if isinstance(tool_input, dict):
        val = tool_input.get("cwd")
        if isinstance(val, str) and val.strip():
            return Path(val.strip())

    return Path.cwd()


def _extract_tool_and_harness(payload: dict[str, Any]) -> tuple[str, dict[str, Any], str]:
    """Extract `(tool_name, tool_args, harness_str)` cleanly in package or standalone mode."""
    if __package__:
        try:
            from ._context import _extract_tool_info

            name, args, harness_str = _extract_tool_info(payload)
            return (name or "", args if isinstance(args, dict) else {}, harness_str)
        except Exception:
            pass

    env = _get_hook_envelope()
    event = env.parse_hook_event(payload)
    if isinstance(payload.get("toolCall"), dict):
        harness_str = "antigravity"
    elif event.harness in (env.Harness.CODEX, env.Harness.CLAUDE_CODE):
        harness_str = event.harness.value
    elif "tool_name" in payload or "tool" in payload:
        harness_str = "codex_or_generic"
    else:
        harness_str = "antigravity"

    args = event.tool_input if isinstance(event.tool_input, dict) else {}
    if not args and isinstance(payload.get("input"), dict) and payload["input"]:
        args = payload["input"]
    return (event.tool_name or "", args, harness_str)


def _format_allow(harness_str: str) -> dict[str, Any]:
    env = _get_hook_envelope()
    target = _coerce_harness_enum(env, harness_str)
    return env.format_hook_response(
        decision="allow",
        harness=target,
        event_type=env.EventType.PRE_TOOL_USE,
    )


def _format_deny(reason: str, harness_str: str) -> dict[str, Any]:
    if __package__:
        try:
            from ._responses import _deny_response

            return _deny_response(reason, harness_str)
        except Exception:
            pass
    env = _get_hook_envelope()
    target = _coerce_harness_enum(env, harness_str)
    return env.format_hook_response(
        decision="deny",
        reason=reason,
        harness=target,
        event_type=env.EventType.PRE_TOOL_USE,
    )


def _format_advisory(reason: str, harness_str: str) -> dict[str, Any]:
    env = _get_hook_envelope()
    if __package__:
        try:
            from ._responses import _advisory_response

            return _advisory_response(
                reason,
                harness_str,
                event_type=env.EventType.PRE_TOOL_USE,
            )
        except Exception:
            pass
    target = _coerce_harness_enum(env, harness_str)
    return env.format_hook_response(
        decision="allow",
        harness=target,
        event_type=env.EventType.PRE_TOOL_USE,
        additional_context=reason,
        system_message=reason,
    )


def _coerce_harness_enum(env: Any, harness_str: str) -> Any:
    if harness_str == "antigravity":
        return env.Harness.ANTIGRAVITY
    if harness_str == env.Harness.CLAUDE_CODE.value:
        return env.Harness.CLAUDE_CODE
    return env.Harness.CODEX


def _resolve_primary_repo_root(start_path: Path) -> Path | None:
    """Pure-stdlib ``.git`` walk to locate primary repo root (zero subprocesses)."""
    try:
        current = start_path.resolve()
    except OSError:
        return None
    if current.is_file():
        current = current.parent
    for directory in (current, *current.parents):
        dot_git = directory / ".git"
        if dot_git.is_dir():
            return directory
        if dot_git.is_file():
            try:
                content = dot_git.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return directory
            gitdir_raw = ""
            for line in content.splitlines():
                stripped = line.strip()
                if stripped.lower().startswith("gitdir:"):
                    gitdir_raw = stripped.split(":", 1)[1].strip()
                    break
            if not gitdir_raw:
                return directory
            gitdir_path = Path(gitdir_raw)
            gitdir_path = (
                gitdir_path.resolve()
                if gitdir_path.is_absolute()
                else (directory / gitdir_path).resolve()
            )
            commondir_file = gitdir_path / "commondir"
            if commondir_file.is_file():
                try:
                    common_raw = commondir_file.read_text(
                        encoding="utf-8", errors="replace"
                    ).strip()
                except OSError:
                    common_raw = ""
                if common_raw:
                    common_path = Path(common_raw)
                    common_path = (
                        common_path.resolve()
                        if common_path.is_absolute()
                        else (gitdir_path / common_path).resolve()
                    )
                    return (
                        common_path.parent
                        if common_path.name == ".git"
                        else common_path
                    )
            if gitdir_path.name == ".git":
                return gitdir_path.parent
            for parent in gitdir_path.parents:
                if parent.name == ".git":
                    return parent.parent
            return gitdir_path.parent
    return None


def _has_ops_or_config(ws_path: Path, *, allow_config: bool = False) -> bool:
    """Return True if ``ws_path`` or its primary git repo root has ``.ops`` (or config)."""
    if (ws_path / ".ops").is_dir() or (
        allow_config and (ws_path / "fractalpus.config.json").is_file()
    ):
        return True
    primary = _resolve_primary_repo_root(ws_path)
    if primary is not None:
        return (primary / ".ops").is_dir() or (
            allow_config and (primary / "fractalpus.config.json").is_file()
        )
    return False


def _should_soften_deny(payload: Any, decision: Any) -> bool:
    """Return True when a deny must soften to advisory so agents are never trapped."""
    if str(getattr(decision, "mode", "advisory") or "advisory").strip().lower() != "enforce":
        return True
    if isinstance(payload, dict):
        for flag in ("smartscript_ran", "after_smartscript", "partial_coverage", "smartscript_completed"):
            if payload.get(flag) is True:
                return True
        raw_os = payload.get("objective_status")
        if isinstance(raw_os, str) and raw_os.strip().lower() in {"partial", "blocked"}:
            return True
    return False


def evaluate_pre_tool_use(payload: dict[str, Any]) -> dict[str, Any]:
    """Standalone PreToolUse entrypoint for SmartScript ad-hoc shell interception."""
    harness_str = "antigravity"
    try:
        if not isinstance(payload, dict):
            return _format_allow(harness_str)

        tool_name, tool_args, harness_str = _extract_tool_and_harness(payload)
        if not _is_command_tool_name(tool_name):
            return _format_allow(harness_str)

        cmd_text = _extract_cmd_text(tool_args)
        if not cmd_text.strip():
            return _format_allow(harness_str)

        ws_root = _resolve_ws_root(payload, tool_args)
        if not _has_ops_or_config(ws_root, allow_config=True):
            return _format_allow(harness_str)

        if _detect_level_marker(payload) == "L0":
            l0_hit = _match_l0_adhoc_ops_nudge(cmd_text)
            if l0_hit is not None:
                return _format_advisory(l0_hit[1], harness_str)

        interceptor = _get_interceptor()
        decision = interceptor.evaluate_shell_command(
            cmd_text,
            ws_root=ws_root,
            payload=payload,
        )
        action = str(getattr(decision, "action", "allow") or "allow").strip().lower()
        reason = str(getattr(decision, "reason", "") or "").strip()

        if action == "deny":
            if _should_soften_deny(payload, decision):
                return _format_advisory(reason, harness_str)
            return _format_deny(reason, harness_str)
        if action == "advisory":
            return _format_advisory(reason, harness_str)
        return _format_allow(harness_str)
    except Exception:
        try:
            return _format_allow(harness_str)
        except Exception:
            return {"decision": "allow"}


def _handle_pre_tool_use(ctx: Any) -> dict[str, Any] | None:
    """Registered PreToolUse guard cell handler (returns None to pass through)."""
    try:
        is_cmd = bool(getattr(ctx, "is_cmd", False))
        tool_base = _normalize_tool_base(getattr(ctx, "tool_name", ""))
        if not is_cmd and tool_base not in _EXTRA_HANDLER_COMMAND_TOOLS:
            return None

        cmd_text = str(getattr(ctx, "cmd_text", "") or "") if is_cmd else ""
        if not cmd_text.strip():
            cmd_text = _extract_cmd_text(getattr(ctx, "args", {}))
        if not cmd_text.strip():
            return None

        payload = getattr(ctx, "payload", None)
        args = getattr(ctx, "args", None)
        ws_root = getattr(ctx, "ws_root", None)
        resolved = _resolve_ws_root(payload, args) if isinstance(payload, dict) else None
        if isinstance(args, dict) and any(
            isinstance(args.get(k), str) and args.get(k).strip()
            for k in ("cwd", "Cwd", "workingDirectory", "working_directory")
        ):
            ws_path = resolved if resolved is not None else _resolve_ws_root({}, args)
        elif resolved is not None and isinstance(payload, dict) and any(
            payload.get(k) for k in (*_WS_ROOT_KEYS, "workspacePaths", "workspace_paths", "workspace_roots")
        ):
            ws_path = resolved
        elif ws_root is not None:
            ws_path = ws_root if isinstance(ws_root, Path) else Path(str(ws_root))
        else:
            return None
        if not _has_ops_or_config(ws_path, allow_config=False):
            return None

        if _detect_level_marker(payload if isinstance(payload, dict) else None) == "L0":
            l0_hit = _match_l0_adhoc_ops_nudge(cmd_text)
            if l0_hit is not None:
                raw_harness = getattr(ctx, "harness", "antigravity")
                harness_str = raw_harness.value if hasattr(raw_harness, "value") else str(raw_harness)
                return _format_advisory(l0_hit[1], harness_str)

        interceptor = _get_interceptor()
        decision = interceptor.evaluate_shell_command(
            cmd_text,
            ws_root=ws_path,
            payload=getattr(ctx, "payload", None),
        )
        action = str(getattr(decision, "action", "allow") or "allow").strip().lower()
        # run_phase stops on any response, including an advisory allow envelope.
        if action != "deny" or _should_soften_deny(getattr(ctx, "payload", None), decision):
            return None

        reason = str(getattr(decision, "reason", "") or "").strip()
        raw_harness = getattr(ctx, "harness", "antigravity")
        harness_str = raw_harness.value if hasattr(raw_harness, "value") else str(raw_harness)
        return _format_deny(reason, harness_str)
    except Exception:
        return None


if __package__:
    try:
        from . import register_guard as _register_guard

        _register_guard(
            priority=45,
            phases=("PreToolUse",),
            name="smartscript_adhoc_guard",
        )(_handle_pre_tool_use)
    except Exception:
        pass


def _main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}
    result = evaluate_pre_tool_use(payload)
    sys.stdout.write(json.dumps(result) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
