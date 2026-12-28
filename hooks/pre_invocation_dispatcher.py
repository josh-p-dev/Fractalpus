"""Single-process PreInvocation hook dispatcher.

Pure Python 3.10+ stdlib only, zero PYTHONPATH required, LF line endings.
Reads stdin once and runs all 3 PreInvocation hooks in deterministic order:
  1. pcp_recovery_hook.handle_pre_invocation(payload)
  2. shift_staleness_guard.handle_pre_invocation(payload)
  3. fractal_topology_guard.handle_payload(payload)
"""
from __future__ import annotations

import importlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import types
from typing import Any

_HOOKS_DIR = Path(__file__).resolve().parent
_MODULE_CACHE: dict[str, Any] = {}
_OPT_OUT_TRUTHY: frozenset[str] = frozenset({"1", "true", "yes", "on"})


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


def _load_stigmergic_bridge_module() -> Any | None:
    """Lazy-load ``fractalpus.stigmergic_bus_bridge`` (pure-stdlib safe, fail-open)."""
    cache_key = "stigmergic_bus_bridge"
    cached = _MODULE_CACHE.get(cache_key)
    if cached is not None:
        return cached
    mod_name = "fractalpus.stigmergic_bus_bridge"
    fp_dir = str(_HOOKS_DIR.parent / "fractalpus")
    if Path(fp_dir).is_dir():
        fp_mod = sys.modules.get("fractalpus")
        if fp_mod is None:
            fp_pkg = types.ModuleType("fractalpus")
            fp_pkg.__path__ = [fp_dir]  # type: ignore[attr-defined]
            fp_pkg.__package__ = "fractalpus"
            sys.modules["fractalpus"] = fp_pkg
        elif hasattr(fp_mod, "__path__") and fp_dir not in list(fp_mod.__path__):
            try:
                fp_mod.__path__.insert(0, fp_dir)
            except (AttributeError, TypeError):
                pass
    try:
        mod = importlib.import_module(mod_name)
        _MODULE_CACHE[cache_key] = mod
        return mod
    except Exception:
        return None


def _resolve_stigmergy_ops_dir(payload: dict[str, Any]) -> Path | None:
    candidates: list[str] = []
    for key in ("cwd", "workspace_root", "repo_root"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            candidates.append(val.strip())
    for list_key in ("workspacePaths", "workspace_paths"):
        vals = payload.get(list_key)
        if isinstance(vals, list):
            for item in vals:
                if isinstance(item, str) and item.strip():
                    candidates.append(item.strip())
    for raw in candidates:
        ops = Path(raw) / ".ops"
        if (ops / "pheromones").is_dir():
            return ops
    return None


def _sense_stigmergic_context(payload: dict[str, Any]) -> str:
    if os.environ.get("FRACTALPUS_DISABLE_STIGMERGY_HOOKS", "").strip().lower() in _OPT_OUT_TRUTHY:
        return ""
    ops_dir = _resolve_stigmergy_ops_dir(payload)
    if ops_dir is None:
        return ""
    ph_dir = ops_dir / "pheromones"
    try:
        if not any(ph_dir.glob("*.pheromones.json")):
            return ""
    except OSError:
        return ""
    bridge_mod = _load_stigmergic_bridge_module()
    if bridge_mod is None:
        return ""
    bridge_cls = getattr(bridge_mod, "StigmergicBusBridge", None)
    if bridge_cls is None:
        return ""
    raw_globs = payload.get("owned_globs")
    keys = [str(g) for g in raw_globs if g] if isinstance(raw_globs, list) else None
    repo_id = ""
    bridge = bridge_cls(ops_dir, repo_id=repo_id, enabled=True, use_jev=False)
    sensed = bridge.sense_pre_invocation_context(keys=keys or None, max_chars=400)
    return str(sensed.get("block") or "") if isinstance(sensed, dict) else ""


def _redact_single_line(text: str, max_len: int = 220) -> str:
    try:
        env = _get_envelope()
        redacted = str(env.redact_secret_text(text, max_len=max_len))
    except Exception:
        redacted = str(text)[:max_len]
    return " ".join(redacted.splitlines()).strip()


def _log_stderr(prefix: str, detail: str) -> None:
    try:
        sys.stderr.write(f"[pre_invocation_dispatcher] {prefix}: {_redact_single_line(detail)}\n")
        sys.stderr.flush()
    except Exception:
        pass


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


def _collect_pre_invocation_output(
    resp: Any,
    inject_steps: list[Any],
    system_messages: list[str],
    additional_contexts: list[str],
    termination_behavior: list[str],
) -> None:
    if not isinstance(resp, dict) or not resp:
        return
    steps = resp.get("injectSteps")
    if isinstance(steps, list):
        for step in steps:
            if step and step not in inject_steps:
                inject_steps.append(step)
    tb = resp.get("terminationBehavior")
    if isinstance(tb, str) and tb.strip() and not termination_behavior:
        termination_behavior.append(tb.strip())
    sm = resp.get("systemMessage")
    if isinstance(sm, str) and sm.strip() and sm.strip() not in system_messages:
        system_messages.append(sm.strip())
    ac = resp.get("additionalContext")
    if isinstance(ac, str) and ac.strip() and ac.strip() not in additional_contexts:
        additional_contexts.append(ac.strip())
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict):
        hac = hso.get("additionalContext")
        if isinstance(hac, str) and hac.strip() and hac.strip() not in additional_contexts:
            additional_contexts.append(hac.strip())


def _get_native_cutover() -> Any:
    return _load_sibling_module("native_cutover")


def dispatch_pre_invocation(payload: dict[str, Any], *, allow_native: bool = True) -> dict[str, Any]:
    """Dispatch a parsed PreInvocation payload through native Blood fast-path or Python hooks."""
    env = _get_envelope()
    if not isinstance(payload, dict) or not payload:
        return {}

    harness = env.detect_harness(payload)
    is_codex_or_claude = harness in (env.Harness.CODEX, env.Harness.CLAUDE_CODE)

    inject_steps: list[Any] = []
    system_messages: list[str] = []
    additional_contexts: list[str] = []
    termination_behavior: list[str] = []

    native_certified_s0 = False
    if allow_native:
        try:
            nc = _get_native_cutover()
            probe_user = os.environ.get("FRACTALPUS_NATIVE_PROBE_USER_BINS", "").strip().lower() in _OPT_OUT_TRUTHY
            native_res = nc.try_native_hook_phase("pre-invocation", payload, include_user_bins=probe_user)
            if native_res.ok and isinstance(native_res.response, dict):
                if _is_deny_response(native_res.response):
                    return native_res.response
                _collect_pre_invocation_output(
                    native_res.response,
                    inject_steps,
                    system_messages,
                    additional_contexts,
                    termination_behavior,
                )
                if native_res.certified_s0 and not nc.is_double_check_s0_enabled():
                    native_certified_s0 = True
        except Exception as exc:
            _log_stderr("native_cutover degraded", f"{type(exc).__name__}: {exc}")

    # 1. pcp_recovery_hook (always runs: Blood pre-invocation handles topology/staleness/nudges, not PCP recovery)
    try:
        pcp_mod = _load_sibling_module("pcp_recovery_hook")
        pcp_res = pcp_mod.handle_pre_invocation(payload)
        if _is_deny_response(pcp_res):
            return pcp_res
        _collect_pre_invocation_output(
            pcp_res, inject_steps, system_messages, additional_contexts, termination_behavior
        )
    except Exception as exc:
        _log_stderr("pcp_recovery_hook degraded", f"{type(exc).__name__}: {exc}")

    # 2. shift_staleness_guard (always runs: parity with pre_tool_use_dispatcher W0-03
    # so native Blood certified_s0=True never suppresses Python [SHIFT_ROTATION_TRIGGER])
    try:
        stale_mod = _load_sibling_module("shift_staleness_guard")
        stale_res = stale_mod.handle_pre_invocation(payload)
        if _is_deny_response(stale_res):
            return stale_res
        _collect_pre_invocation_output(
            stale_res, inject_steps, system_messages, additional_contexts, termination_behavior
        )
    except Exception as exc:
        _log_stderr("shift_staleness_guard degraded", f"{type(exc).__name__}: {exc}")

    if not native_certified_s0:
        # 3. fractal_topology_guard (PreInvocation phase)
        try:
            topo_mod = _load_sibling_module("fractal_topology_guard")
            topo_res = topo_mod.handle_payload(payload)
            if _is_deny_response(topo_res):
                return topo_res
            _collect_pre_invocation_output(
                topo_res, inject_steps, system_messages, additional_contexts, termination_behavior
            )
        except Exception as exc:
            _log_stderr("fractal_topology_guard degraded", f"{type(exc).__name__}: {exc}")

    # 4. Default-ON stigmergic pheromone context (pure-stdlib safe, fail-open)
    try:
        stig_ctx = _sense_stigmergic_context(payload)
        if stig_ctx:
            stig_res = env.format_hook_response(
                harness=harness,
                event_type=env.EventType.PRE_INVOCATION,
                additional_context=stig_ctx,
            )
            _collect_pre_invocation_output(
                stig_res, inject_steps, system_messages, additional_contexts, termination_behavior
            )
    except Exception as exc:
        _log_stderr("stigmergic_bus_bridge degraded", f"{type(exc).__name__}: {exc}")

    # 5. Durable file-inbox URGENT/HIGH drain (<5ms no-op fast path; fail-open).
    # On Antigravity, strict PreInvocationHookResult delivers `injectSteps` intact on
    # every model invocation (whereas PreToolUse/PostToolUse drop additionalContext).
    # Also publish fresh live ANTIGRAVITY_LS_ADDRESS + CSRF to private `.ops/.cs_endpoint.json`
    # (when changed) so long-running daemons recover seamlessly after host restarts.
    try:
        ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        ls_csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
        if ls_addr and ls_csrf and not os.environ.get("PYTEST_CURRENT_TEST"):
            raw_cwd = payload.get("cwd") or (
                payload.get("workspacePaths")[0]
                if isinstance(payload.get("workspacePaths"), list) and payload.get("workspacePaths")
                else ""
            )
            if isinstance(raw_cwd, str) and raw_cwd.strip():
                ep_ops = Path(raw_cwd.strip()) / ".ops"
                if ep_ops.is_dir():
                    ep_file = ep_ops / ".cs_endpoint.json"
                    existing_ep = env.read_json_file(ep_file, default=None)
                    if not (
                        isinstance(existing_ep, dict)
                        and str(existing_ep.get("address") or "").strip() == ls_addr
                        and str(existing_ep.get("token") or "").strip() == ls_csrf
                    ):
                        env.atomic_write_json(ep_file, {"address": ls_addr, "token": ls_csrf})
                        if os.name != "nt":
                            try:
                                os.chmod(ep_file, 0o600)
                            except OSError:
                                pass
    except Exception:
        pass

    try:
        pre_tool_mod = _load_sibling_module("pre_tool_use_dispatcher")
        pre_inv_event = env.parse_hook_event(payload, default_event=env.EventType.PRE_INVOCATION)
        urgent_inbox_ctx = pre_tool_mod.drain_urgent_bus_inbox(
            payload,
            event=pre_inv_event,
            surfaced_by="pre_invocation_dispatcher",
        )
        if urgent_inbox_ctx:
            if is_codex_or_claude:
                if urgent_inbox_ctx not in additional_contexts:
                    additional_contexts.append(urgent_inbox_ctx)
            else:
                step = {"systemMessage": {"systemMessage": urgent_inbox_ctx}}
                if step not in inject_steps:
                    inject_steps.append(step)
    except Exception as exc:
        _log_stderr("urgent_bus_inbox degraded", f"{type(exc).__name__}: {exc}")

    if not inject_steps and not system_messages and not additional_contexts:
        return {}

    merged_sm = "\n\n".join(system_messages)
    merged_ac = "\n\n".join(additional_contexts)

    if is_codex_or_claude:
        # Extract any Antigravity-style injectSteps text into combined context if needed
        extra_texts: list[str] = []
        for step in inject_steps:
            if isinstance(step, dict):
                sm_obj = step.get("systemMessage")
                if isinstance(sm_obj, dict):
                    txt = sm_obj.get("systemMessage")
                    if isinstance(txt, str) and txt.strip() and txt.strip() not in extra_texts:
                        extra_texts.append(txt.strip())
        combined_ac_parts = [p for p in (*extra_texts, merged_ac) if p]
        combined_ac = "\n\n".join(dict.fromkeys(combined_ac_parts))
        combined_sm = merged_sm or combined_ac
        resp: dict[str, Any] = {
            "hookSpecificOutput": {
                "hookEventName": env.EventType.PRE_INVOCATION.value,
                "additionalContext": combined_ac,
            },
        }
        if combined_sm:
            resp["systemMessage"] = combined_sm
        if combined_ac:
            resp["additionalContext"] = combined_ac
        return resp

    # Antigravity strict protojson PreInvocationHookResult:
    # ONLY `injectSteps` and `terminationBehavior` are allowed at top level.
    # Fold any systemMessage / additionalContext (deduplicated) into injectSteps.
    seen_step_texts: set[str] = set()
    for step in inject_steps:
        if isinstance(step, dict):
            sm_obj = step.get("systemMessage")
            if isinstance(sm_obj, dict):
                txt = sm_obj.get("systemMessage")
                if isinstance(txt, str) and txt.strip():
                    seen_step_texts.add(txt.strip())

    unseen_sm = [m for m in system_messages if m not in seen_step_texts]
    folded_sm = "\n\n".join(unseen_sm).strip()
    if folded_sm and folded_sm not in seen_step_texts:
        inject_steps.append({"systemMessage": {"systemMessage": folded_sm}})
        seen_step_texts.add(folded_sm)
        seen_step_texts.update(unseen_sm)

    unseen_ac = [a for a in additional_contexts if a not in seen_step_texts]
    folded_ac = "\n\n".join(unseen_ac).strip()
    if folded_ac and folded_ac not in seen_step_texts:
        inject_steps.append({"systemMessage": {"systemMessage": folded_ac}})
        seen_step_texts.add(folded_ac)
        seen_step_texts.update(unseen_ac)

    if not inject_steps:
        return {}
    return {
        "injectSteps": inject_steps,
        "terminationBehavior": termination_behavior[0] if termination_behavior else "",
    }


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
        env.emit_response(dispatch_pre_invocation(parsed))
        return 0
    except Exception as exc:
        _log_stderr("unhandled dispatcher exception", f"{type(exc).__name__}: {exc}")
        env.emit_response({})
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
