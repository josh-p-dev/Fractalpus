"""Backward-compatible thin facade for `fractalpus.supervisor`."""
from __future__ import annotations

import contextlib
import io
import importlib.util
import json
import pathlib
import sys
from typing import Any

_REPO_ROOT_PATH = pathlib.Path(__file__).resolve().parent.parent


def _load_sibling_loader() -> Any:
    """Load `scripts/_sibling_loader.py` without mutating `sys.path`."""
    try:
        import _sibling_loader as _sl  # type: ignore[import-not-found]
        return _sl
    except ImportError:
        existing = sys.modules.get("_sibling_loader")
        if existing is not None:
            return existing
        loader_path = pathlib.Path(__file__).resolve().parent / "_sibling_loader.py"
        spec = importlib.util.spec_from_file_location("_sibling_loader", loader_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load _sibling_loader from {loader_path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["_sibling_loader"] = mod
        try:
            spec.loader.exec_module(mod)
        except Exception:
            sys.modules.pop("_sibling_loader", None)
            raise
        return mod


_load_sibling_module = _load_sibling_loader().load_sibling_module


def _load_supervisor_package() -> Any:
    """Load `fractalpus.supervisor` package from the local repo without mutating `sys.path`."""
    import types

    pkg_root = _REPO_ROOT_PATH / "fractalpus"
    sup_dir = pkg_root / "supervisor"
    sup_init = sup_dir / "__init__.py"

    if "fractalpus" not in sys.modules:
        fp_pkg = types.ModuleType("fractalpus")
        fp_pkg.__path__ = [str(pkg_root)]
        fp_init = pkg_root / "__init__.py"
        if fp_init.is_file():
            fp_pkg.__file__ = str(fp_init)
        sys.modules["fractalpus"] = fp_pkg

    existing = sys.modules.get("fractalpus.supervisor")
    if existing is not None:
        return existing

    spec = importlib.util.spec_from_file_location(
        "fractalpus.supervisor",
        sup_init,
        submodule_search_locations=[str(sup_dir)],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load fractalpus.supervisor from {sup_init}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["fractalpus.supervisor"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop("fractalpus.supervisor", None)
        raise
    return mod


try:
    import fractalpus.supervisor as _sup
except ImportError:
    _sup = _load_supervisor_package()

__all__ = list(_sup.__all__)

for _name in dir(_sup):
    if _name.startswith("__") and _name.endswith("__"):
        continue
    globals()[_name] = getattr(_sup, _name)

del _name

_ORIG_CMD_ROTATE_SHIFT = _sup.cmd_rotate_shift


def _load_l0_goal_helpers() -> tuple[Any, Any]:
    """Load ``apply_l0_goal_prompt`` and ``load_active_l0_goal_contract`` without sys.path edits."""
    try:
        from fractalpus.bus_cells.conversation_create_cell import (
            apply_l0_goal_prompt,
            load_active_l0_goal_contract,
        )
        return apply_l0_goal_prompt, load_active_l0_goal_contract
    except Exception:
        import types

        pkg_root = _REPO_ROOT_PATH / "fractalpus"
        if "fractalpus" not in sys.modules:
            fp_pkg = types.ModuleType("fractalpus")
            fp_pkg.__path__ = [str(pkg_root)]
            sys.modules["fractalpus"] = fp_pkg
        cells_dir = pkg_root / "bus_cells"
        if "fractalpus.bus_cells" not in sys.modules:
            cells_spec = importlib.util.spec_from_file_location(
                "fractalpus.bus_cells",
                cells_dir / "__init__.py",
                submodule_search_locations=[str(cells_dir)],
            )
            if cells_spec is None or cells_spec.loader is None:
                raise ImportError(f"Cannot load fractalpus.bus_cells from {cells_dir}")
            cells_mod = importlib.util.module_from_spec(cells_spec)
            sys.modules["fractalpus.bus_cells"] = cells_mod
            cells_spec.loader.exec_module(cells_mod)
        mod = sys.modules["fractalpus.bus_cells"].load_cell("conversation_create_cell")
        return mod.apply_l0_goal_prompt, mod.load_active_l0_goal_contract


def _resolve_anchored_ops_dir(
    repo_root: pathlib.Path,
    ops_dir: pathlib.Path | str | None,
) -> pathlib.Path | None:
    """Anchor a relative ``ops_dir`` override to ``repo_root`` (never caller CWD)."""
    raw = str(ops_dir or "").strip()
    if not raw:
        return None
    p = pathlib.Path(raw)
    if p.is_absolute():
        return p
    return (repo_root / p).resolve()


def resolve_l0_rotation_continuity(
    repo_root: pathlib.Path | str,
    *,
    ops_dir: pathlib.Path | str | None = None,
    cfg: dict[str, Any] | None = None,
    explicit_goal: bool | str | None = None,
    load_config_fn: Any = None,
) -> dict[str, Any]:
    """Resolve and validate authoritative L0 model (e.g. ``gemini-4-carbon-high``) and active ``/goal`` directive."""
    root_path = pathlib.Path(repo_root).resolve()
    anchored_ops = _resolve_anchored_ops_dir(root_path, ops_dir)
    cl = _load_sibling_module("config_loader")
    loaded_cfg = cfg if isinstance(cfg, dict) else (
        load_config_fn(root_path) if callable(load_config_fn) else cl.load_config(root_path)
    )
    l0_model = cl.resolve_model("l0", cfg=loaded_cfg)
    banned, hit = cl.is_model_banned(l0_model, allow_l0=True, cfg=loaded_cfg)
    if banned:
        raise ValueError(
            f"Configured L0 model {l0_model!r} is banned for L0 rotation (substring {hit!r})."
        )
    allowed_l0 = {str(m).strip().lower() for m in cl.resolve_allowed_models(allow_l0=True, cfg=loaded_cfg)}
    if allowed_l0 and l0_model.strip().lower() not in allowed_l0:
        raise ValueError(
            f"Configured L0 model {l0_model!r} is not in allowed L0 models {sorted(allowed_l0)}."
        )

    _apply_goal, _load_contract = _load_l0_goal_helpers()
    contract = _load_contract(cwd=root_path, ops_dir=anchored_ops)
    explicit_str = explicit_goal.strip() if isinstance(explicit_goal, str) else ""
    goal_active = (contract is not None) or (explicit_goal is True) or bool(explicit_str)
    sample_prompt, goal_meta = _apply_goal(
        "",
        level="L0",
        allow_l0=True,
        cwd=root_path,
        ops_dir=anchored_ops,
        explicit_goal=explicit_goal,
        configured_l0_model=l0_model,
    )
    line_1 = str((goal_meta or {}).get("line_1") or "")
    return {
        "model": l0_model,
        "allow_l0": True,
        "goal_mode": goal_active,
        "l0_invoke_slash_goal_on_start": goal_active,
        "slash_goal_line_1": line_1,
        "active_goal_directive": (contract or {}).get("stop_condition") or explicit_str,
        "mission_revision": (contract or {}).get("revision"),
        "sample_prompt": sample_prompt if goal_active else "",
    }


def cmd_rotate_shift(
    args: Any,
    *,
    normalize_bus_level_fn: Any = None,
    format_level_display_fn: Any = None,
    **deps: Any,
) -> int:
    """Rotate shift and preserve L0 ``/goal`` line-1 invocation + configured ``models.l0`` continuity."""
    norm_fn = normalize_bus_level_fn or _sup._normalize_bus_level
    norm_role_level = norm_fn(getattr(args, "role_level", "L0"))
    if norm_role_level != "l0":
        return _ORIG_CMD_ROTATE_SHIFT(
            args,
            normalize_bus_level_fn=normalize_bus_level_fn,
            format_level_display_fn=format_level_display_fn,
            **deps,
        )

    # Validate L0 successor model & mission continuity BEFORE running lifecycle retirement.
    repo_root_arg = str(getattr(args, "repo_root", "") or "").strip()
    repo_root = pathlib.Path(repo_root_arg).resolve() if repo_root_arg else pathlib.Path.cwd().resolve()
    ops_dir_arg = str(getattr(args, "ops_dir", "") or "").strip() or None
    anchored_ops = _resolve_anchored_ops_dir(repo_root, ops_dir_arg)
    explicit_goal = getattr(args, "goal", None)
    load_cfg_fn = deps.get("load_config_fn")
    continuity = resolve_l0_rotation_continuity(
        repo_root,
        ops_dir=anchored_ops,
        explicit_goal=explicit_goal,
        load_config_fn=load_cfg_fn,
    )
    apply_goal_fn, _ = _load_l0_goal_helpers()

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = _ORIG_CMD_ROTATE_SHIFT(
            args,
            normalize_bus_level_fn=normalize_bus_level_fn,
            format_level_display_fn=format_level_display_fn,
            **deps,
        )
    raw_out = buf.getvalue()
    try:
        receipt = json.loads(raw_out)
    except ValueError:
        sys.stdout.write(raw_out)
        sys.stdout.flush()
        return rc

    if not isinstance(receipt, dict):
        sys.stdout.write(raw_out)
        sys.stdout.flush()
        return rc

    dry_run = bool(getattr(args, "dry_run", False))
    handoff_json_path = pathlib.Path(str(receipt.get("handoff_json") or ""))
    handoff_md_path = pathlib.Path(str(receipt.get("handoff_md") or ""))
    continuity_errors: list[str] = []

    if not dry_run:
        hf_data = _sup._read_json_dict_quiet(handoff_json_path) if handoff_json_path.is_file() else None
        if isinstance(hf_data, dict):
            hf_data["l0_model"] = continuity["model"]
            hf_data["goal_mode"] = bool(continuity["goal_mode"])
            hf_data["l0_invoke_slash_goal_on_start"] = bool(continuity["goal_mode"])
            if continuity["slash_goal_line_1"]:
                hf_data["l0_goal_line_1"] = continuity["slash_goal_line_1"]
            if continuity["active_goal_directive"]:
                hf_data["active_goal_directive"] = continuity["active_goal_directive"]
            hf_data["l0_successor_launch"] = {
                "level": "L0",
                "model": continuity["model"],
                "allow_l0_model": True,
                "goal_mode": bool(continuity["goal_mode"]),
                "prompt_line_1": continuity["slash_goal_line_1"],
            }
            write_json = deps.get("atomic_write_json_fn") or _sup._atomic_write_json
            write_json(handoff_json_path, hf_data)
            val_fn = deps.get("validate_packet_fn")
            if callable(val_fn):
                errs = val_fn(handoff_json_path, "handoff")
                receipt["handoff_errors"] = errs
                receipt["handoff_valid"] = len(errs) == 0
                if errs and rc == 0:
                    rc = 1
        else:
            continuity_errors.append(f"unreadable_handoff_json:{handoff_json_path}")

        md_text = ""
        if handoff_md_path.is_file():
            try:
                md_text = handoff_md_path.read_text(encoding="utf-8-sig")
            except OSError as exc:
                continuity_errors.append(f"unreadable_handoff_md:{handoff_md_path}:{exc}")
        else:
            continuity_errors.append(f"missing_handoff_md:{handoff_md_path}")

        if md_text:
            if continuity["goal_mode"]:
                md_text, _ = apply_goal_fn(
                    md_text,
                    level="L0",
                    allow_l0=True,
                    cwd=repo_root,
                    ops_dir=anchored_ops,
                    explicit_goal=explicit_goal,
                    title=str(getattr(args, "shift_id", "") or ""),
                    configured_l0_model=continuity["model"],
                )
            elif f"`{continuity['model']}`" not in md_text:
                md_text = f"{md_text.rstrip()}\n\n- **Configured L0 Model:** `{continuity['model']}`\n"
            _sup._atomic_write_text(handoff_md_path, md_text)

    if continuity_errors:
        receipt["l0_continuity_errors"] = continuity_errors
        receipt["handoff_valid"] = False
        rc = 1

    receipt["l0_continuity"] = {
        "model": continuity["model"],
        "allow_l0": True,
        "goal_mode": bool(continuity["goal_mode"]),
        "slash_goal_line_1": continuity["slash_goal_line_1"],
        "active_goal_directive": continuity["active_goal_directive"],
    }
    print(json.dumps(receipt, indent=2), flush=True)
    return rc


if "resolve_l0_rotation_continuity" not in __all__:
    __all__.append("resolve_l0_rotation_continuity")
