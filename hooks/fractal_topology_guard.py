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
import os
import posixpath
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
    sys.modules["hooks"].guards = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop("hooks.guards", None)
        raise
    return mod


if __package__ in (None, ""):
    _guards = _bootstrap_guards_package()
else:
    from . import guards as _guards

from hooks.guards._context import (
    _DIRECT_EDIT_TOOLS_LOWER,
    _extract_caller_id,
    _extract_command_text,
    _extract_target_paths,
    _extract_tool_info,
    _get_config_loader,
    _get_pcp_engine,
    _hook_envelope,
    _is_command_tool,
)
from hooks.guards._responses import _allow_response, _fail_closed_response
from hooks.guards._roles import _resolve_velocity_tier
from hooks.guards._topology import (
    _load_topology,
    _normalize_level,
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


def _read_shift_card_level(path: Path, conv_id: str, *, _max_depth: int = 2) -> str | None:
    """Read and normalize `level` / `pcp_level` from a verified shift card (following `$ref`)."""
    if not conv_id:
        return None
    cur_path = path
    visited: set[str] = set()
    for depth in range(_max_depth + 1):
        try:
            norm_key = os.path.normcase(os.path.normpath(str(cur_path.resolve(strict=False))))
        except (OSError, ValueError):
            return None
        if norm_key in visited:
            return None
        visited.add(norm_key)
        try:
            if not cur_path.is_file():
                return None
            data = json.loads(cur_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        ref_val = data.get("$ref")
        if isinstance(ref_val, str) and ref_val.strip():
            if depth >= _max_depth:
                return None
            ref_path = Path(ref_val.strip())
            if not ref_path.is_absolute():
                ref_path = cur_path.parent / ref_path
            cur_path = ref_path
            continue
        if str(data.get("conversation_id") or "").strip() != conv_id:
            return None
        raw_level = data.get("level") or data.get("pcp_level")
        if isinstance(raw_level, str) and raw_level.strip():
            return _normalize_level(raw_level)
        return None
    return None


def _collect_fallback_shifts_dirs(ws_root: Path | None) -> list[Path]:
    """Collect deduplicated candidate `shifts` directories across local and external ops roots."""
    dirs: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        try:
            key = os.path.normcase(os.path.normpath(str(p.resolve(strict=False))))
        except (OSError, ValueError):
            return
        if key not in seen:
            seen.add(key)
            dirs.append(p)

    if ws_root is not None:
        _add(ws_root / ".ops" / "shifts")

    for env_key in ("FRACTALPUS_OPS_DIR", "FRACTALPUS_SPILLOVER_OPS_DIR"):
        raw_ops = os.environ.get(env_key)
        if raw_ops and raw_ops.strip():
            _add(Path(raw_ops.strip()) / "shifts")

    cwd_arg = str(ws_root) if ws_root is not None else None
    try:
        cfg_loader = _get_config_loader()
        ops_root_fn = getattr(cfg_loader, "resolve_ops_root", None)
        if callable(ops_root_fn):
            try:
                ops_root = ops_root_fn(cwd=cwd_arg)
            except TypeError:
                ops_root = ops_root_fn(cwd_arg)
            if ops_root:
                _add(Path(str(ops_root)) / "shifts")
        paths_fn = getattr(cfg_loader, "resolve_paths", None)
        if callable(paths_fn):
            paths_cfg = paths_fn(cwd=cwd_arg)
            if isinstance(paths_cfg, dict):
                sdir_val = paths_cfg.get("shifts_dir")
                if isinstance(sdir_val, str) and sdir_val.strip():
                    _add(Path(sdir_val.strip()))
                ops_rt = paths_cfg.get("ops_runtime_dir")
                if isinstance(ops_rt, str) and ops_rt.strip():
                    _add(Path(ops_rt.strip()) / "shifts")
    except (ImportError, OSError, RuntimeError, TypeError, ValueError, AttributeError):
        ops_root = None

    if ws_root is not None:
        parent = ws_root.parent
        try:
            if parent.is_dir():
                _add(parent / f"{ws_root.name}-ops" / "shifts")
                for sib in sorted(parent.glob("*-ops"), key=lambda p: p.name):
                    if sib.is_dir():
                        _add(sib / "shifts")
        except OSError:
            pass

    return dirs


def _resolve_effective_caller_level(payload: dict[str, Any], ws_root: Path | None) -> str:
    """Resolve caller level, falling back to local/external ops shift cards when base returns L0."""
    level = resolve_caller_level(payload, ws_root)
    if level != "L0":
        return level

    for key in ("pcp_level", "shift_level"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            norm = _normalize_level(val)
            if norm != "L0":
                return norm

    conv_id = _extract_caller_id(payload)
    if not conv_id:
        return "L0"

    for sdir in _collect_fallback_shifts_dirs(ws_root):
        try:
            if not sdir.is_dir():
                continue
        except OSError:
            continue
        lvl = _read_shift_card_level(sdir / f"{conv_id}.json", conv_id)
        if lvl and lvl != "L0":
            return lvl
        try:
            children = sorted(sdir.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for child in children:
            try:
                if not child.is_dir():
                    continue
            except OSError:
                continue
            for name in (f"{conv_id}.json", "pcp_card.json"):
                lvl = _read_shift_card_level(child / name, conv_id)
                if lvl and lvl != "L0":
                    return lvl

    return "L0"


def _parse_optional_positive_int(raw: Any) -> int | None:
    """Parse an optional positive int cap; ``None``, ``bool``, non-numeric, or ``<= 0`` means unlimited."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


_L1_OWN_BRAIN_ALLOWED_FILENAMES: frozenset[str] = frozenset({"done.json", "deliverable.md"})
_L1_BLOCKED_SOURCE_SUFFIXES: frozenset[str] = frozenset(
    {
        ".py",
        ".pyi",
        ".blood",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".rs",
        ".go",
        ".java",
        ".c",
        ".cc",
        ".cpp",
        ".h",
        ".hpp",
        ".cs",
        ".sh",
        ".ps1",
    }
)


def _is_l1_own_brain_artifact_target(raw_target: str, caller_cid: str) -> bool:
    """Return True iff `raw_target` is an allowed closeout artifact inside caller's own brain dir.

    Enforces:
    - Cross-OS separator normalization (`/` and `\\`).
    - Case-insensitive matching on Windows (`os.name == "nt"`).
    - Strict rejection of any `..` traversal segment.
    - Exact scoping to `.gemini/antigravity/brain/<caller_cid>/`.
    - Explicit block on source-code file extensions.
    """
    if not raw_target or not caller_cid:
        return False
    if caller_cid in (".", "..") or "/" in caller_cid or "\\" in caller_cid:
        return False

    slash_path = raw_target.strip().replace("\\", "/")
    if not slash_path:
        return False
    raw_parts = [seg for seg in slash_path.split("/") if seg]
    if any(seg == ".." for seg in raw_parts):
        return False

    norm_path = posixpath.normpath(slash_path)
    parts = [seg for seg in norm_path.split("/") if seg and seg != "."]
    if any(seg == ".." for seg in parts):
        return False

    low_parts = [seg.lower() for seg in parts]
    cid_key = os.path.normcase(caller_cid)

    for idx in range(len(low_parts) - 4):
        if (
            low_parts[idx] == ".gemini"
            and low_parts[idx + 1] == "antigravity"
            and low_parts[idx + 2] == "brain"
        ):
            target_cid = parts[idx + 3]
            if os.path.normcase(target_cid) != cid_key:
                return False
            rel_parts = parts[idx + 4 :]
            if not rel_parts:
                return False
            filename_lower = rel_parts[-1].lower()
            suffix_lower = posixpath.splitext(filename_lower)[1]
            if suffix_lower in _L1_BLOCKED_SOURCE_SUFFIXES:
                return False
            if len(rel_parts) == 1 and filename_lower in _L1_OWN_BRAIN_ALLOWED_FILENAMES:
                return True
            return filename_lower in _L1_OWN_BRAIN_ALLOWED_FILENAMES
    return False


def _is_allowed_l1_own_brain_edit(
    payload: dict[str, Any],
    extracted_targets: list[str],
) -> bool:
    """Return True iff every target path is an allowed artifact inside the L1 caller's own brain dir."""
    if not extracted_targets:
        return False
    caller_cid = _extract_caller_id(payload)
    if not caller_cid:
        return False
    return all(_is_l1_own_brain_artifact_target(target, caller_cid) for target in extracted_targets)


def handle_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Route `PreToolUse` and `PreInvocation` hook payloads through registered guard cells."""
    ws_root = _resolve_workspace_root(payload)
    topo = _load_topology(ws_root)
    tool_name, args, harness = _extract_tool_info(payload)

    if not topo.get("enforce_topology_hook", True):
        return _allow_response(harness) if tool_name is not None else {}

    level = _resolve_effective_caller_level(payload, ws_root)
    forbid_edit_levels = set(topo.get("forbid_direct_code_edits_at") or [])
    fanout_law = topo.get("fanout_law") or {}
    law_val = str(fanout_law.get(level, "")).strip().lower()
    l2_mode = str(topo.get("l2_enforce_mode", "nudge")).lower()
    sniper_max_files = None

    if tool_name is not None:
        if not tool_name:
            return _allow_response(harness)
        velocity_tier = _resolve_velocity_tier(payload, ws_root)
        is_cmd = _is_command_tool(tool_name)
        is_direct_edit = tool_name.strip().lower() in _DIRECT_EDIT_TOOLS_LOWER
        extracted_targets = _extract_target_paths(tool_name, args) if is_direct_edit else []
        if is_direct_edit and level == "L1" and _is_allowed_l1_own_brain_edit(payload, extracted_targets):
            return _allow_response(harness)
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
            extracted_targets=extracted_targets,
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
        resp = handle_payload(payload)
        if (
            _hook_envelope.detect_harness(payload) == _hook_envelope.Harness.ANTIGRAVITY
            and _extract_tool_info(payload)[0] is not None
        ):
            resp = _hook_envelope.sanitize_antigravity_hook_response(resp)
        _hook_envelope.emit_response(resp)
    except (json.JSONDecodeError, ValueError) as exc:
        detail = _hook_envelope.redact_secret_text(f"{type(exc).__name__}: {exc}", max_len=200)
        sys.stderr.write(f"[fractal_topology_guard] ERROR: malformed JSON on stdin: {detail}\n")
        sys.stderr.flush()
        _hook_envelope.emit_response(
            _fail_closed_response(f"[FRACTAL-TOPOLOGY GUARD] FAIL-CLOSED: malformed JSON on stdin ({detail}).")
        )
    except Exception as exc:  # noqa: BLE001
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
