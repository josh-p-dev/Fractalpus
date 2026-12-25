"""Single-process PostToolUse hook dispatcher.

Pure Python 3.10+ stdlib only, zero PYTHONPATH required, LF line endings.
Reads stdin once and runs active PostToolUse hooks in deterministic order:
  1. post_tool_use (DONE.json notifications, spool filter, reread_spool telemetry)
  2. symbol_guard_hook --event post
  3. dogfood_telemetry_hook --event post
"""
from __future__ import annotations

from contextlib import redirect_stdout
import importlib.util
import io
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
    if not module_path.is_file():
        raise FileNotFoundError(str(module_path))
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
        sys.stderr.write(f"[post_tool_use_dispatcher] {prefix}: {_redact_single_line(detail)}\n")
        sys.stderr.flush()
    except Exception:
        pass


def _warn_degraded(hook_name: str, exc: BaseException) -> None:
    _log_stderr(f"{hook_name} degraded", f"{type(exc).__name__}: {exc}")


_POST_TOOL_USE_TOOLS: frozenset[str] = frozenset({
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "run_command",
    # Codex / external equivalents
    "write",
    "edit",
    "multiedit",
    "multi_edit",
    "apply_patch",
    "str_replace_editor",
    "create_file",
    "update_file",
    "patch_file",
    "bash",
    "execute_command",
    "shell",
    "powershell",
    "pwsh",
    "cmd",
    "exec_command",
    "terminal",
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
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "run_command",
    # Codex / external equivalents
    "write",
    "edit",
    "multiedit",
    "apply_patch",
    "bash",
    "execute_command",
    "shell",
    "powershell",
    "pwsh",
    "cmd",
    "exec_command",
    "terminal",
})


def _collect_post_output(
    resp: Any,
    additional_contexts: list[str],
    system_messages: list[str],
    inject_steps: list[Any],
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
    steps = resp.get("injectSteps")
    if isinstance(steps, list):
        for step in steps:
            if step not in inject_steps:
                inject_steps.append(step)
    if "symbolGuard" in resp and isinstance(resp["symbolGuard"], dict):
        extras["symbolGuard"] = resp["symbolGuard"]


def dispatch_post_tool_use(payload: dict[str, Any]) -> dict[str, Any]:
    """Dispatch a parsed PostToolUse payload through all active post-hooks in-process."""
    env = _get_envelope()
    if not isinstance(payload, dict) or not payload:
        return {}

    event = env.parse_hook_event(payload, default_event=env.EventType.POST_TOOL_USE)
    tool_lower = str(event.tool_name or "").strip().lower()
    is_codex_or_claude = event.harness in (env.Harness.CODEX, env.Harness.CLAUDE_CODE)

    additional_contexts: list[str] = []
    system_messages: list[str] = []
    inject_steps: list[Any] = []
    extras: dict[str, Any] = {}

    # 1. post_tool_use (capture any stdout JSON emitted by optional spool filter)
    if tool_lower in _POST_TOOL_USE_TOOLS:
        try:
            ptu_mod = _load_sibling_module("post_tool_use")
            buf = io.StringIO()
            with redirect_stdout(buf):
                ptu_mod.handle_post_tool_use(payload)
            captured = buf.getvalue().strip()
            if captured:
                for line in captured.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        parsed_line = json.loads(line)
                    except (json.JSONDecodeError, ValueError):
                        continue
                    _collect_post_output(
                        parsed_line, additional_contexts, system_messages, inject_steps, extras
                    )
        except Exception as exc:
            _log_stderr("post_tool_use degraded", f"{type(exc).__name__}: {exc}")

    # 2. symbol_guard_hook (mode "post")
    if tool_lower in _SYMBOL_GUARD_TOOLS:
        try:
            sym_mod = _load_sibling_module("symbol_guard_hook")
            sym_res = sym_mod.handle_payload(payload, event_override="post")
            _collect_post_output(
                sym_res, additional_contexts, system_messages, inject_steps, extras
            )
        except Exception as exc:
            _log_stderr("symbol_guard_hook degraded", f"{type(exc).__name__}: {exc}")

    # 3. dogfood_telemetry_hook (mode "post")
    if tool_lower in _TELEMETRY_TOOLS:
        try:
            tel_mod = _load_sibling_module("dogfood_telemetry_hook")
            _, advisories, _ = tel_mod._process_internal(
                payload, ops_dir=None, event_hint="post"
            )
            out_str = tel_mod._format_advisory_output(advisories, antibody_mode=False)
            if out_str:
                parsed_adv = json.loads(out_str)
                _collect_post_output(
                    parsed_adv, additional_contexts, system_messages, inject_steps, extras
                )
        except Exception as exc:
            _log_stderr("dogfood_telemetry_hook degraded", f"{type(exc).__name__}: {exc}")

    # 4. Optional _stop_push_hook / stop_push_hook (L0 Comms-v2 cellular hook-in; silent skip if absent)
    stop_mod = None
    try:
        stop_mod = _load_sibling_module("_stop_push_hook")
    except (FileNotFoundError, ImportError):
        try:
            stop_mod = _load_sibling_module("stop_push_hook")
        except (FileNotFoundError, ImportError):
            stop_mod = None
        except Exception as exc:
            stop_mod = None
            _warn_degraded("stop_push_hook", exc)
    except Exception as exc:
        stop_mod = None
        _warn_degraded("_stop_push_hook", exc)
    if stop_mod is not None:
        handler = getattr(stop_mod, "handle_post_tool_or_stop", None) or getattr(
            stop_mod, "handle_event", None
        )
        if callable(handler):
            try:
                stop_res = handler(payload)
                if isinstance(stop_res, dict):
                    _collect_post_output(
                        stop_res, additional_contexts, system_messages, inject_steps, extras
                    )
                    if "triggered" in stop_res:
                        if stop_res.get("triggered"):
                            extras["commsPush"] = stop_res
                    else:
                        for key, val in stop_res.items():
                            if key not in (
                                "additionalContext",
                                "hookSpecificOutput",
                                "systemMessage",
                                "injectSteps",
                                "symbolGuard",
                            ):
                                extras[key] = val
            except Exception as exc:
                _warn_degraded("stop_push_hook", exc)

    resp: dict[str, Any] = {}
    merged_ac = "\n".join(additional_contexts)
    merged_sm = "\n".join(system_messages)
    if merged_ac:
        resp["additionalContext"] = merged_ac
    if merged_sm:
        resp["systemMessage"] = merged_sm
    if inject_steps:
        resp["injectSteps"] = inject_steps
    if is_codex_or_claude and merged_ac:
        resp["hookSpecificOutput"] = {
            "hookEventName": env.EventType.POST_TOOL_USE.value,
            "additionalContext": merged_ac,
        }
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
            _log_stderr("invalid stdin JSON", f"{type(exc).__name__}: {exc}")
            env.emit_response({})
            return 0
        if not isinstance(parsed, dict) or not parsed:
            env.emit_response({})
            return 0
        env.emit_response(dispatch_post_tool_use(parsed))
        return 0
    except Exception as exc:
        _log_stderr("unhandled dispatcher exception", f"{type(exc).__name__}: {exc}")
        env.emit_response({})
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
