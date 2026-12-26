"""Thin cellular hook runner for Fractalpus topology & execution guards.

Discovers and runs self-registering policy cells in `hooks/guards/` via
`hooks.guards.run_phase`. Preserves backward-compatible attribute access
through PEP 562 `__getattr__` without eagerly importing heavy modules.

Contract:
- Zero eager imports of `config_loader`, `pcp_engine`, `ast`, `subprocess`,
  or `self_test` at module load time.
- Fails closed on malformed stdin JSON or unhandled internal exceptions.
- Supports direct execution (`python -B hooks/fractal_topology_guard.py`) with
  `PYTHONPATH=""` and inside the installed plugin directory.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import sys
import types
from pathlib import Path
from typing import Any

# Ensure `hooks.guards` is importable when executed directly as a script with
# PYTHONPATH="" without mutating sys.path.
_HOOKS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _HOOKS_DIR.parent


def _bootstrap_guards_package() -> Any:
    existing = sys.modules.get("hooks.guards")
    guards_dir = _HOOKS_DIR / "guards"
    guards_init = guards_dir / "__init__.py"
    if existing is not None:
        return existing
    if "hooks" not in sys.modules:
        hooks_pkg = types.ModuleType("hooks")
        hooks_pkg.__path__ = [str(_HOOKS_DIR)]  # type: ignore[attr-defined]
        hooks_pkg.__package__ = "hooks"
        sys.modules["hooks"] = hooks_pkg
    spec = importlib.util.spec_from_file_location(
        "hooks.guards",
        str(guards_init),
        submodule_search_locations=[str(guards_dir)],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not create module spec for {guards_init}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hooks.guards"] = mod
    setattr(sys.modules["hooks"], "guards", mod)
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop("hooks.guards", None)
        raise
    return mod


if __package__ in (None, ""):
    _guards = _bootstrap_guards_package()
else:
    from . import guards as _guards  # noqa: E402

from hooks.guards._context import (  # noqa: E402
    _DIRECT_EDIT_TOOLS_LOWER,
    _extract_command_text,
    _extract_target_paths,
    _extract_tool_info,
    _get_config_loader,
    _get_pcp_engine,
    _hook_envelope,
    _is_command_tool,
)
from hooks.guards._responses import _allow_response, _fail_closed_response  # noqa: E402
from hooks.guards._roles import _resolve_velocity_tier  # noqa: E402
from hooks.guards._topology import (  # noqa: E402
    _load_topology,
    _resolve_workspace_root,
    resolve_caller_level,
)

# Ordered lazily searched sibling modules for PEP 562 backward-compatible re-exports.
_COMPAT_MODULES: tuple[str, ...] = (
    "_context",
    "_paths",
    "_shell",
    "_topology",
    "_roles",
    "_state",
    "_responses",
    "_cos_ps_lexer",
    "_cos_ps_parser",
    "cos_ops",
    "schedule_guard",
    "lease_escalation",
    "topology_ceiling",
    "shell_bypass",
    "portfolio_pulse",
    "contract_lock",
    "ops_guards",
    "impulse_gate",
    "l2_delegation",
    "pre_invocation",
)


def __getattr__(name: str) -> Any:
    """Lazy PEP 562 attribute resolution for backward compatibility."""
    if name == "config_loader":
        return _get_config_loader()
    if name == "pcp_engine":
        return _get_pcp_engine()
    if name == "_run_self_test":
        mod = importlib.import_module("hooks.guards.self_test")
        return mod._run_self_test
    for mod_name in _COMPAT_MODULES:
        mod = importlib.import_module(f"hooks.guards.{mod_name}")
        if hasattr(mod, name):
            return getattr(mod, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def handle_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Route `PreToolUse` and `PreInvocation` hook payloads through registered guard cells."""
    ws_root = _resolve_workspace_root(payload)
    topo = _load_topology(ws_root)
    try:
        from hooks.guards._paths import _resolve_spillover_ops_globs

        spillover_globs = _resolve_spillover_ops_globs(ws_root)
    except Exception:
        spillover_globs = []
    if spillover_globs:
        existing_globs = list(topo.get("allowed_coordinator_edit_globs") or [])
        seen_globs = set(existing_globs)
        for g in spillover_globs:
            if isinstance(g, str) and g.strip() and g not in seen_globs:
                seen_globs.add(g)
                existing_globs.append(g)
        topo["allowed_coordinator_edit_globs"] = existing_globs
    tool_name, args, harness = _extract_tool_info(payload)

    if not topo.get("enforce_topology_hook", True):
        return _allow_response(harness) if tool_name is not None else {}

    level = resolve_caller_level(payload, ws_root)
    forbid_edit_levels = set(topo.get("forbid_direct_code_edits_at") or [])
    fanout_law = topo.get("fanout_law") or {}
    law_val = str(fanout_law.get(level, "")).strip().lower()
    l2_mode = str(topo.get("l2_enforce_mode", "nudge")).lower()
    sniper_max_files = int(topo.get("sniper_max_files", 10))

    if tool_name is not None:
        if not tool_name:
            return _allow_response(harness)
        velocity_tier = _resolve_velocity_tier(payload, ws_root)
        is_cmd = _is_command_tool(tool_name)
        is_direct_edit = tool_name.strip().lower() in _DIRECT_EDIT_TOOLS_LOWER
        ctx = _guards.GuardContext(
            payload=payload,
            ws_root=ws_root,
            topo=topo,
            tool_name=tool_name,
            args=args,
            harness=harness,
            level=level,
            velocity_tier=velocity_tier,
            forbid_edit_levels=forbid_edit_levels,
            law_val=law_val,
            l2_mode=l2_mode,
            sniper_max_files=sniper_max_files,
            is_cmd=is_cmd,
            cmd_text=_extract_command_text(args) if is_cmd else "",
            is_direct_edit=is_direct_edit,
            extracted_targets=_extract_target_paths(tool_name, args) if is_direct_edit else [],
        )
        res = _guards.run_phase("PreToolUse", ctx)
        return res if res is not None else _allow_response(harness)

    ctx = _guards.GuardContext(
        payload=payload,
        ws_root=ws_root,
        topo=topo,
        tool_name=None,
        args=args,
        harness=harness,
        level=level,
        velocity_tier="L",
        forbid_edit_levels=forbid_edit_levels,
        law_val=law_val,
        l2_mode=l2_mode,
        sniper_max_files=sniper_max_files,
    )
    res = _guards.run_phase("PreInvocation", ctx)
    return res if res is not None else {}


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
        from hooks.guards.self_test import _run_self_test

        raise SystemExit(_run_self_test(sys.modules[__name__]))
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
