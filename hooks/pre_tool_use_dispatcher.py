"""Single-process PreToolUse hook dispatcher.

Pure Python 3.10+ stdlib only, zero PYTHONPATH required, LF line endings.
Reads stdin once and runs active PreToolUse hooks in deterministic fail-closed order:
  1. guard_universal_safety (fail-closed, short-circuit on deny)
  2. fractal_topology_guard (fail-closed, short-circuit on deny)
  3. symbol_guard_hook --event pre (advisory, short-circuit if deny)
  4. dogfood_telemetry_hook --event pre (non-blocking telemetry + antibody advisory)
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import types
from typing import Any

_HOOKS_DIR = Path(__file__).resolve().parent
_MODULE_CACHE: dict[str, Any] = {}


def _ensure_hooks_package() -> None:
    if "hooks" not in sys.modules:
        hooks_pkg = types.ModuleType("hooks")
        hooks_pkg.__path__ = [str(_HOOKS_DIR)]  # type: ignore[attr-defined]
        hooks_pkg.__package__ = "hooks"
        sys.modules["hooks"] = hooks_pkg


def _load_sibling_module(name: str) -> Any:
    """Lazy-load a sibling module from `hooks/` without mutating `sys.path`."""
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


def _get_envelope() -> Any:
    return _load_sibling_module("_hook_envelope")


def _redact_single_line(text: str, max_len: int = 220) -> str:
    try:
        env = _get_envelope()
        redacted = str(env.redact_secret_text(text, max_len=max_len))
    except Exception:
        redacted = str(text)[:max_len]
    return " ".join(redacted.splitlines()).strip()


def _log_stderr(prefix: str, detail: str) -> None:
    try:
        sys.stderr.write(f"[pre_tool_use_dispatcher] {prefix}: {_redact_single_line(detail)}\n")
        sys.stderr.flush()
    except Exception:
        pass


_SAFETY_TOOLS: frozenset[str] = frozenset({
    "run_command",
    "read_file",
    "edit_file",
    "write_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    # Codex / external equivalents
    "bash",
    "read",
    "edit",
    "write",
    "multiedit",
    "apply_patch",
    "execute_command",
    "powershell",
    "pwsh",
    "shell",
    "cmd",
})

_TOPOLOGY_TOOLS: frozenset[str] = frozenset({
    "schedule",
    "edit_file",
    "write_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_to_file",
    "swarm",
    "run_command",
    "invoke_subagent",
    # Codex / external equivalents
    "bash",
    "edit",
    "write",
    "multiedit",
    "apply_patch",
    "execute_command",
    "powershell",
    "pwsh",
    "shell",
    "cmd",
    "agent",
    "task",
})

_SYMBOL_GUARD_TOOLS: frozenset[str] = frozenset({
    "edit_file",
    "write_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    # Codex / external equivalents
    "edit",
    "write",
    "multiedit",
    "apply_patch",
})

_TELEMETRY_TOOLS: frozenset[str] = frozenset({
    "run_command",
    "edit_file",
    "write_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    # Codex / external equivalents
    "bash",
    "edit",
    "write",
    "multiedit",
    "apply_patch",
    "execute_command",
    "powershell",
    "pwsh",
    "shell",
    "cmd",
})


def _is_deny_response(resp: Any) -> bool:
    if not isinstance(resp, dict):
        return False
    if str(resp.get("decision") or "").strip().lower() == "deny":
        return True
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict):
        if str(hso.get("permissionDecision") or "").strip().lower() == "deny":
            return True
        if str(hso.get("decision") or "").strip().lower() == "deny":
            return True
    return False


def _collect_advisories(
    resp: Any,
    additional_contexts: list[str],
    system_messages: list[str],
    extras: dict[str, Any],
) -> None:
    if not isinstance(resp, dict):
        return
    ac = resp.get("additionalContext")
    if isinstance(ac, str) and ac.strip() and ac.strip() not in additional_contexts:
        additional_contexts.append(ac.strip())
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict):
        hac = hso.get("additionalContext")
        if isinstance(hac, str) and hac.strip() and hac.strip() not in additional_contexts:
            additional_contexts.append(hac.strip())
    sm = resp.get("systemMessage")
    if isinstance(sm, str) and sm.strip() and sm.strip() not in system_messages:
        system_messages.append(sm.strip())
    if "symbolGuard" in resp and isinstance(resp["symbolGuard"], dict):
        extras["symbolGuard"] = resp["symbolGuard"]


def dispatch_pre_tool_use(payload: dict[str, Any]) -> dict[str, Any]:
    """Dispatch a parsed PreToolUse payload through all active guards in-process."""
    env = _get_envelope()
    if not isinstance(payload, dict) or not payload:
        return {}

    event = env.parse_hook_event(payload, default_event=env.EventType.PRE_TOOL_USE)
    tool_lower = str(event.tool_name or "").strip().lower()

    additional_contexts: list[str] = []
    system_messages: list[str] = []
    extras: dict[str, Any] = {}

    # 1. guard_universal_safety (fail-closed)
    if tool_lower in _SAFETY_TOOLS or tool_lower == "":
        try:
            safety_mod = _load_sibling_module("guard_universal_safety")
            safety_res = safety_mod._evaluate_hook_event(event)
            if isinstance(safety_res, dict) and str(safety_res.get("decision") or "").lower() == "deny":
                return env.format_hook_response(
                    decision="deny",
                    reason=str(safety_res.get("reason") or "Blocked by universal safety guard."),
                    harness=event.harness,
                    event_type=env.EventType.PRE_TOOL_USE,
                )
        except Exception as exc:
            detail = _redact_single_line(f"{type(exc).__name__}: {exc}")
            _log_stderr("guard_universal_safety failed (fail-closed)", detail)
            return env.format_hook_response(
                decision="deny",
                reason=f"[PRE-TOOL-USE DISPATCHER] FAIL-CLOSED: guard_universal_safety error ({detail}).",
                harness=event.harness,
                event_type=env.EventType.PRE_TOOL_USE,
            )

    # 2. fractal_topology_guard (fail-closed)
    if tool_lower in _TOPOLOGY_TOOLS:
        try:
            topo_mod = _load_sibling_module("fractal_topology_guard")
            topo_res = topo_mod.handle_payload(payload)
            if _is_deny_response(topo_res):
                return topo_res
            _collect_advisories(topo_res, additional_contexts, system_messages, extras)
        except Exception as exc:
            detail = _redact_single_line(f"{type(exc).__name__}: {exc}")
            _log_stderr("fractal_topology_guard failed (fail-closed)", detail)
            return env.format_hook_response(
                decision="deny",
                reason=f"[PRE-TOOL-USE DISPATCHER] FAIL-CLOSED: fractal_topology_guard error ({detail}).",
                harness=event.harness,
                event_type=env.EventType.PRE_TOOL_USE,
            )

    # 3. symbol_guard_hook (mode "pre")
    if tool_lower in _SYMBOL_GUARD_TOOLS:
        try:
            sym_mod = _load_sibling_module("symbol_guard_hook")
            sym_res = sym_mod.handle_payload(payload, event_override="pre")
            if _is_deny_response(sym_res):
                return sym_res
            _collect_advisories(sym_res, additional_contexts, system_messages, extras)
        except Exception as exc:
            _log_stderr("symbol_guard_hook degraded", f"{type(exc).__name__}: {exc}")

    # 4. dogfood_telemetry_hook (mode "pre", non-blocking)
    if tool_lower in _TELEMETRY_TOOLS:
        try:
            tel_mod = _load_sibling_module("dogfood_telemetry_hook")
            record, advisories, resolved_ops = tel_mod._process_internal(
                payload, ops_dir=None, event_hint="pre"
            )
            cid = record.get("conversation_id") or record.get("session_id") or "default"
            emitted = tel_mod._filter_and_update_cooldown(resolved_ops, str(cid), advisories)
            out_str = tel_mod._format_advisory_output(emitted, antibody_mode=True)
            if out_str and out_str != "{}":
                parsed_adv = json.loads(out_str)
                _collect_advisories(parsed_adv, additional_contexts, system_messages, extras)
        except Exception as exc:
            _log_stderr("dogfood_telemetry_hook degraded", f"{type(exc).__name__}: {exc}")

    merged_ac = "\n".join(additional_contexts)
    merged_sm = "\n".join(system_messages)
    resp = env.format_hook_response(
        decision="allow",
        harness=event.harness,
        event_type=env.EventType.PRE_TOOL_USE,
        additional_context=merged_ac,
        system_message=merged_sm,
    )
    if extras:
        resp.update(extras)
    return resp


def _read_stdin_raw() -> str:
    stream = getattr(sys, "stdin", None)
    if stream is None:
        return ""
    buf = getattr(stream, "buffer", None)
    if buf is not None:
        raw_bytes = buf.read()
        if not raw_bytes:
            return ""
        return raw_bytes.decode("utf-8-sig", errors="replace")
    return stream.read().lstrip("\ufeff")


def main() -> int:
    env = _get_envelope()
    try:
        raw = _read_stdin_raw()
        cleaned = raw.strip()
        if not cleaned:
            env.emit_response({})
            return 0
        try:
            parsed = json.loads(cleaned)
        except (json.JSONDecodeError, ValueError) as exc:
            detail = _redact_single_line(f"{type(exc).__name__}: {exc}")
            _log_stderr("invalid stdin JSON (fail-closed)", detail)
            env.emit_response(
                env.format_hook_response(
                    decision="deny",
                    reason=f"[PRE-TOOL-USE DISPATCHER] FAIL-CLOSED: malformed JSON on stdin ({detail}).",
                    harness=env.Harness.ANTIGRAVITY,
                    event_type=env.EventType.PRE_TOOL_USE,
                )
            )
            return 0
        if not isinstance(parsed, dict):
            detail = _redact_single_line(f"expected JSON object, got {type(parsed).__name__}")
            _log_stderr("invalid stdin payload (fail-closed)", detail)
            env.emit_response(
                env.format_hook_response(
                    decision="deny",
                    reason=f"[PRE-TOOL-USE DISPATCHER] FAIL-CLOSED: invalid stdin payload ({detail}).",
                    harness=env.Harness.ANTIGRAVITY,
                    event_type=env.EventType.PRE_TOOL_USE,
                )
            )
            return 0
        if not parsed:
            env.emit_response({})
            return 0
        env.emit_response(dispatch_pre_tool_use(parsed))
        return 0
    except Exception as exc:
        detail = _redact_single_line(f"{type(exc).__name__}: {exc}")
        _log_stderr("unhandled dispatcher exception (fail-closed)", detail)
        env.emit_response(
            env.format_hook_response(
                decision="deny",
                reason=f"[PRE-TOOL-USE DISPATCHER] FAIL-CLOSED: internal error ({detail}).",
                harness=env.Harness.ANTIGRAVITY,
                event_type=env.EventType.PRE_TOOL_USE,
            )
        )
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
