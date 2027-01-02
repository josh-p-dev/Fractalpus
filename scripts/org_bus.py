"""Portable multi-level full-conversation bus for Fractalpus (L0 -> L1 -> L2 & Shift Rotations).

Thin facade over dynamically discovered cells in ``fractalpus.bus`` and
``fractalpus.bus_cells``. Zero hardcoded project IDs or repository paths.

Project ID resolution order (fail-closed if none found):
  1. Explicit ``--project-id`` CLI argument
  2. ``ANTIGRAVITY_PROJECT_ID`` environment variable
  3. ``config_loader`` (``.ops/fractalpus.json`` or legacy ``.ops/ORG_CONFIG.json``) -> ``antigravity_project_id``
  4. Manifest ``project_id`` (for ``launch`` / ``watch``)
"""
from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import pathlib
import sys
from typing import Any

_THIS_DIR = pathlib.Path(__file__).resolve().parent


def _unify_org_bus_module_aliases() -> None:
    """Keep ``scripts.org_bus`` and ``org_bus`` bound to one module object.

    Prevents a dual-module split when one caller imports ``scripts.org_bus``
    and another imports ``org_bus`` (with ``scripts/`` on ``sys.path``) or
    loads via ``_fractalpus_org_bus_loaded`` in the same process.
    """
    if __name__ not in ("scripts.org_bus", "org_bus", "_fractalpus_org_bus_loaded"):
        return
    current_mod = sys.modules.get(__name__)
    if current_mod is None:
        return
    sys.modules.setdefault("scripts.org_bus", current_mod)
    sys.modules.setdefault("org_bus", current_mod)
    scripts_pkg = sys.modules.get("scripts")
    if scripts_pkg is not None and not hasattr(scripts_pkg, "org_bus"):
        scripts_pkg.org_bus = current_mod


_unify_org_bus_module_aliases()


def _load_pkg_init(pkg_name: str, init_path: pathlib.Path) -> Any:
    """Load a ``fractalpus.*`` package by file path when ``PYTHONPATH=""``."""
    existing = sys.modules.get(pkg_name)
    if existing is not None and pathlib.Path(getattr(existing, "__file__", "")).resolve() == init_path.resolve():
        return existing
    spec = importlib.util.spec_from_file_location(
        pkg_name,
        str(init_path),
        submodule_search_locations=[str(init_path.parent)],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not create module spec for {init_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[pkg_name] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(pkg_name, None)
        raise
    return mod


def format_import_error(exc: BaseException) -> str:
    """Format an ImportError/ModuleNotFoundError without masking its real cause."""
    exc_type = type(exc).__name__
    missing_mod = getattr(exc, "name", None)
    msg = str(exc).strip()
    parts = [exc_type]
    if missing_mod:
        parts.append(f"module={missing_mod}")
    if msg:
        parts.append(msg)
    return ": ".join(parts)


def _bootstrap_org_bus_cells() -> tuple[Any, Any]:
    """Bootstrap ``fractalpus.bus`` and ``fractalpus.bus_cells`` with active facade binding."""
    self_mod = sys.modules.get(__name__)
    canonical_mod = self_mod
    # Never let a synthetic path-loader alias (e.g. live_probes `_lp_path_*`) clobber
    # an already-imported canonical org_bus facade binding used by monkeypatching tests.
    if __name__ not in ("scripts.org_bus", "org_bus", "_fractalpus_org_bus_loaded", "__main__"):
        this_file = pathlib.Path(__file__).resolve()
        for alias in ("scripts.org_bus", "org_bus", "_fractalpus_org_bus_loaded"):
            cand = sys.modules.get(alias)
            cand_file = getattr(cand, "__file__", None)
            if cand is not None and cand_file and pathlib.Path(cand_file).resolve() == this_file:
                canonical_mod = cand
                break
    # When _paths is unavailable, the package initializer cannot run. Let the
    # cells resolve their own checkout or wheel roots from a namespace package.
    root = _THIS_DIR.parent
    pkg_dir = root.parent if root.name == "_plugin_root" else root / "fractalpus"
    if "fractalpus" not in sys.modules and pkg_dir.is_dir():
        try:
            importlib.import_module("fractalpus._paths")
        except (ImportError, ModuleNotFoundError):
            from importlib.machinery import ModuleSpec

            spec = ModuleSpec("fractalpus", loader=None, is_package=True)
            spec.submodule_search_locations = [str(pkg_dir)]
            sys.modules.setdefault("fractalpus", importlib.util.module_from_spec(spec))

    bus_init = _THIS_DIR.parent / "fractalpus" / "bus" / "__init__.py"
    try:
        if bus_init.is_file():
            bus_mod = _load_pkg_init("fractalpus.bus", bus_init)
        else:
            import fractalpus.bus as bus_mod  # type: ignore[no-redef]
    except ImportError as exc:
        raise ImportError(
            f"Failed to import fractalpus.bus ({format_import_error(exc)})",
            name=getattr(exc, "name", None),
        ) from exc
    bus_mod.set_org_bus_module(canonical_mod)

    cells_init = _THIS_DIR.parent / "fractalpus" / "bus_cells" / "__init__.py"
    try:
        if cells_init.is_file():
            cells_mod = _load_pkg_init("fractalpus.bus_cells", cells_init)
        else:
            import fractalpus.bus_cells as cells_mod  # type: ignore[no-redef]
    except ImportError as exc:
        raise ImportError(
            f"Failed to import fractalpus.bus_cells ({format_import_error(exc)})",
            name=getattr(exc, "name", None),
        ) from exc
    cells_mod.set_org_bus_module(canonical_mod)
    return bus_mod, cells_mod


_BUS_MOD: Any | None = None
_BUS_CELLS_MOD: Any | None = None


def _ensure_bootstrapped() -> tuple[Any, Any]:
    """Lazily bootstrap ``fractalpus.bus`` and ``fractalpus.bus_cells`` on first use."""
    global _BUS_MOD, _BUS_CELLS_MOD
    if _BUS_MOD is None or _BUS_CELLS_MOD is None:
        _BUS_MOD, _BUS_CELLS_MOD = _bootstrap_org_bus_cells()
    return _BUS_MOD, _BUS_CELLS_MOD


# Optional dependency handles resolved lazily via PEP 562 __getattr__.
_LAZY_SHARED_DEPS: frozenset[str] = frozenset({
    "BusUserError",
    "config_loader",
    "gh_board",
    "graveyard_graph",
    "org_bus_supervisor",
    "pcp_engine",
})

# Sibling board & supervisor symbols preserved on the org_bus namespace lazily.
_LAZY_GRAVEYARD_EXPORTS: frozenset[str] = frozenset({
    "BLACKBOARD_TYPED_SCHEMAS",
    "LEGACY_BLACKBOARD_KINDS",
    "TYPED_BLACKBOARD_KINDS",
    "VALID_BLACKBOARD_KINDS",
    "VALID_BLACKBOARD_STATUSES",
    "VALID_GRAVEYARD_TRUST_TIERS",
    "_BLACKBOARD_LAST_NS",
    "_BLACKBOARD_SEQ",
    "_BLACKBOARD_SEQ_LOCK",
    "_assert_within_dir",
    "_atomic_write_text",
    "_blackboard_sort_key",
    "_canonical_path",
    "_find_blackboard_entry_file",
    "_has_graveyard_receipt",
    "_next_blackboard_stamp",
    "_parse_iso_utc",
    "_sanitize_scope_segment",
    "_strip_win_extended_prefix",
    "_utc_now_iso",
    "_validate_blackboard_payload",
    "_validate_blackboard_primitive",
    "blackboard_clear",
    "blackboard_read",
    "blackboard_supersede",
    "cmd_board_clear",
    "cmd_board_post",
    "cmd_board_read",
    "format_scars_for_launch",
    "query_active_scars",
    "record_graveyard_scar",
    "resolve_blackboard_dir",
    "resolve_graveyard_path",
    "supersede_graveyard_scar",
})

_LAZY_SUPERVISOR_EXPORTS: frozenset[str] = frozenset({
    "_DEAD_CONV_STATES",
    "_STEPS_REASON_RE",
    "_TELEMETRY_BOOL_KEYS",
    "_TELEMETRY_INT_KEYS",
    "_add_telemetry_cli_args",
    "_aggregate_child_telemetry",
    "_build_manifest_entry_from_card",
    "_collect_deduped_card_paths",
    "_extract_telemetry_overrides",
    "_extract_valid_telemetry",
    "_format_rebind_notice",
    "_has_recent_brain_or_swarm_activity",
    "_is_finite_num",
    "_is_live_conv_state",
    "_merge_telemetry",
    "_norm_dedup_path_key",
    "_parse_optional_bool",
    "_read_json_dict_quiet",
    "_safe_cid",
    "load_pcp_telemetry",
    "render_shift_handoff_md",
    "update_current_md",
})

# Extracted cellular bus functions resolved lazily via PEP 562 __getattr__.
_LAZY_BUS_EXPORTS: dict[str, tuple[str, str | None]] = {
    "_enforce_prelaunch_disk_guard": ("fractalpus.bus.launch", "_enforce_prelaunch_disk_guard"),
    "cmd_launch": ("fractalpus.bus.launch", "cmd_launch"),
    "cmd_launch_one": ("fractalpus.bus.launch", "cmd_launch_one"),
    "_launch": ("fractalpus.bus.launch", None),
    "_prepend_context": (
        "fractalpus.bus_cells.conversation_create_cell",
        "prepend_preserving_leading_slash_command",
    ),
    "_parse_leading_slash_command": (
        "fractalpus.slash_command_format",
        "parse_leading_slash_command",
    ),
    "cmd_inbox": ("fractalpus.bus.rebind", "cmd_inbox"),
    "cmd_rebind": ("fractalpus.bus.rebind", "cmd_rebind"),
    "cmd_send": ("fractalpus.bus.rebind", "cmd_send"),
    "rebind_children": ("fractalpus.bus.rebind", "rebind_children"),
    "_run_post_retire_hooks": ("fractalpus.bus.retire", "_run_post_retire_hooks"),
    "cmd_close_wave": ("fractalpus.bus.retire", "cmd_close_wave"),
    "cmd_retire": ("fractalpus.bus.retire", "cmd_retire"),
    "cmd_rotate": ("fractalpus.bus.retire", "cmd_rotate"),
    "cmd_rotate_shift": ("fractalpus.bus.retire", "cmd_rotate_shift"),
    "_build_status_tree": ("fractalpus.bus.status", "_build_status_tree"),
    "_load_and_merge_manifests": ("fractalpus.bus.status", "_load_and_merge_manifests"),
    "_load_shift_cards_map": ("fractalpus.bus.status", "_load_shift_cards_map"),
    "cmd_blind_excerpt": ("fractalpus.bus.status", "cmd_blind_excerpt"),
    "cmd_metrics": ("fractalpus.bus.status", "cmd_metrics"),
    "cmd_prune_cards": ("fractalpus.bus.status", "cmd_prune_cards"),
    "cmd_status": ("fractalpus.bus.status", "cmd_status"),
    "_watch_parent_cid": ("fractalpus.bus.watch", "_watch_parent_cid"),
    "cmd_watch": ("fractalpus.bus.watch", "cmd_watch"),
    "audit_worktrees": ("fractalpus.bus.worktrees", "audit_worktrees"),
    "classify_worktrees": ("fractalpus.bus.worktrees", "classify_worktrees"),
    "cmd_audit_worktrees": ("fractalpus.bus.worktrees", "cmd_audit_worktrees"),
}


def _ensure_launch_context_hook(launch_mod: Any) -> None:
    """Attach ``_format_launch_context`` onto ``fractalpus.bus.launch`` once loaded."""
    prepend_fn = importlib.import_module(
        "fractalpus.bus_cells.conversation_create_cell"
    ).prepend_preserving_leading_slash_command
    if getattr(launch_mod, "prepend_preserving_leading_slash_command", None) is prepend_fn:
        launch_mod.prepend_preserving_leading_slash_command = _format_launch_context


def __getattr__(name: str) -> Any:
    """PEP 562 lazy dispatch for shared helpers, optional deps, sibling helpers, bus commands, and ``bus_cells``."""
    _bus_mod, bus_cells_mod = _ensure_bootstrapped()
    if name in _LAZY_SHARED_DEPS:
        return importlib.import_module("fractalpus.bus_cells._shared").__getattr__(name)
    if name in _LAZY_GRAVEYARD_EXPORTS:
        import graveyard_graph as _gg
        return getattr(_gg, name)
    if name in _LAZY_SUPERVISOR_EXPORTS:
        import org_bus_supervisor as _obs
        return getattr(_obs, name)
    if name in _LAZY_BUS_EXPORTS:
        mod_name, attr_name = _LAZY_BUS_EXPORTS[name]
        mod = importlib.import_module(mod_name)
        if mod_name == "fractalpus.bus.launch":
            _ensure_launch_context_hook(mod)
        return mod if attr_name is None else getattr(mod, attr_name)
    shared_mod = importlib.import_module("fractalpus.bus_cells._shared")
    if name in shared_mod.__dict__:
        return shared_mod.__dict__[name]
    return bus_cells_mod.resolve_symbol(name)


def __dir__() -> list[str]:
    _bus_mod, bus_cells_mod = _ensure_bootstrapped()
    shared_mod = importlib.import_module("fractalpus.bus_cells._shared")
    names = set(globals().keys())
    names.update(shared_mod.__dict__.keys())
    names.update(_LAZY_SHARED_DEPS)
    names.update(_LAZY_GRAVEYARD_EXPORTS)
    names.update(_LAZY_SUPERVISOR_EXPORTS)
    names.update(_LAZY_BUS_EXPORTS.keys())
    names.update(bus_cells_mod.list_exported_symbols())
    return sorted(names)


class _ManifestCompatAction(argparse.Action):
    """Store a single string on first occurrence, promoting to list[str] on 2nd+."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        current = getattr(namespace, self.dest, None)
        if not current:
            setattr(namespace, self.dest, values)
        elif isinstance(current, list):
            current.append(values)
        else:
            setattr(namespace, self.dest, [current, values])


def _extract_cli_subcommand(argv: list[str]) -> str | None:
    """Return the requested subcommand token when present, else None.

    Returns None for ``--self-test``, top-level ``-h``/``--help`` before a
    subcommand, or invocations with no positional subcommand token.
    """
    if "--self-test" in argv:
        return None
    for tok in argv:
        if tok in ("-h", "--help"):
            return None
        if tok.startswith("-"):
            continue
        return tok
    return None


def _literal_string_values(node: ast.AST) -> set[str]:
    """Extract constant string literals from a string, tuple, list, or set AST node."""
    values: set[str] = set()
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        values.add(node.value)
    elif isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        for elt in node.elts:
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                values.add(elt.value)
    return values


def _ast_module_claims_bus_command(path: pathlib.Path, target_cmd: str) -> bool:
    """Return True if ``path`` declares a bus command or alias matching ``target_cmd``."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    except (OSError, SyntaxError):
        return False

    def _call_matches(call: ast.Call) -> bool:
        if call.args and target_cmd in _literal_string_values(call.args[0]):
            return True
        for kw in call.keywords:
            if kw.arg in ("names", "name", "aliases") and target_cmd in _literal_string_values(kw.value):
                return True
        return False

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            fn_name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
            if fn_name in ("register_bus_command", "BusCommandSpec") and _call_matches(node):
                return True
    return False


def _find_bus_command_module(target_cmd: str, pkg_dir: pathlib.Path) -> str | None:
    """Locate the ``fractalpus.bus.<stem>`` module owning ``target_cmd`` via AST scan."""
    if not pkg_dir.is_dir():
        return None
    normalized = target_cmd.replace("-", "_")
    candidates = [
        pkg_dir / f"{normalized}.py",
        pkg_dir / f"{target_cmd}.py",
    ]
    checked: set[pathlib.Path] = set()
    for cand in candidates:
        if cand.is_file() and not cand.name.startswith("_"):
            checked.add(cand)
            if _ast_module_claims_bus_command(cand, target_cmd):
                return cand.stem
    for py_file in sorted(pkg_dir.glob("*.py"), key=lambda p: p.name):
        if py_file in checked or py_file.name.startswith("_"):
            continue
        if _ast_module_claims_bus_command(py_file, target_cmd):
            return py_file.stem
    return None


def _ast_cell_claims_subcommand(path: pathlib.Path, target_cmd: str) -> bool:
    """Return True if a bus_cell defines ``register_subparser`` adding ``target_cmd``."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    except (OSError, SyntaxError):
        return False
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "register_subparser":
            for inner in ast.walk(node):
                if isinstance(inner, ast.Call) and isinstance(inner.func, ast.Attribute) and inner.func.attr == "add_parser":
                    if inner.args and target_cmd in _literal_string_values(inner.args[0]):
                        return True
                    for kw in inner.keywords:
                        if kw.arg == "aliases" and target_cmd in _literal_string_values(kw.value):
                            return True
    return False


def _find_bus_cell_command_module(target_cmd: str, cells_dir: pathlib.Path) -> str | None:
    """Locate the ``fractalpus.bus_cells.<stem>`` module owning ``target_cmd`` via AST scan."""
    if not cells_dir.is_dir():
        return None
    for py_file in sorted(cells_dir.glob("*.py"), key=lambda p: p.name):
        if py_file.name.startswith("_"):
            continue
        if _ast_cell_claims_subcommand(py_file, target_cmd):
            return py_file.stem
    return None


def _register_single_subcommand(
    sub: Any,
    target_cmd: str,
    bus_mod: Any,
    bus_cells_mod: Any,
    self_mod: Any,
) -> bool:
    """Lazily register only the module/cell that owns ``target_cmd``."""
    bus_dir = _THIS_DIR.parent / "fractalpus" / "bus"
    stem = _find_bus_command_module(target_cmd, bus_dir)
    if stem is not None:
        module_name = f"fractalpus.bus.{stem}"
        captured: list[Any] = []
        bus_mod._CAPTURE_STACK.append(captured)
        try:
            mod = importlib.import_module(module_name)
        finally:
            bus_mod._CAPTURE_STACK.pop()
        specs = bus_mod._collect_module_specs(mod, captured, module_name, bus_dir / f"{stem}.py")
        existing = set(getattr(sub, "choices", {}) or {})
        for spec in specs:
            if any(name in existing for name in spec.names):
                continue
            bus_mod._invoke_register(spec.register, sub, org_bus_mod=self_mod)
            existing.update(spec.names)
        if target_cmd in (getattr(sub, "choices", {}) or {}):
            return True

    cells_dir = _THIS_DIR.parent / "fractalpus" / "bus_cells"
    cell_stem = _find_bus_cell_command_module(target_cmd, cells_dir)
    if cell_stem is not None:
        mod = bus_cells_mod.load_cell(cell_stem)
        fn = getattr(mod, "register_subparser", None)
        if callable(fn):
            fn(sub, self_mod)
        if target_cmd in (getattr(sub, "choices", {}) or {}):
            return True

    return False


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Portable Fractalpus Multi-Level Full-Conversation Bus",
        allow_abbrev=False,
    )
    ap.add_argument("--self-test", action="store_true")
    sub = ap.add_subparsers(dest="cmd")

    bus_mod, bus_cells_mod = _ensure_bootstrapped()
    self_mod = sys.modules.get(__name__)
    prev_bus_mod = bus_mod.set_org_bus_module(self_mod)
    prev_cells_mod = bus_cells_mod.get_org_bus()
    bus_cells_mod.set_org_bus_module(self_mod)

    target_cmd = _extract_cli_subcommand(sys.argv[1:])
    registered_lazily = False
    if target_cmd is not None:
        registered_lazily = _register_single_subcommand(
            sub, target_cmd, bus_mod, bus_cells_mod, self_mod
        )
    if not registered_lazily:
        bus_mod.register_all_bus_commands(sub, org_bus_mod=self_mod)
        bus_cells_mod.register_all_bus_cell_commands(sub, org_bus_mod=self_mod)

    args = ap.parse_args()
    if getattr(args, "cmd", None) == "watch" or (
        "cmd_watch" in globals() and getattr(args, "func", None) is globals()["cmd_watch"]
    ):
        has_m = bool(getattr(args, "manifest", None))
        has_r = bool(getattr(args, "registry_json", None))
        if has_m and has_r:
            ap.error("argument --registry-json: not allowed with argument --manifest")
        for _attr in ("manifest", "registry_json"):
            _val = getattr(args, _attr, None)
            if isinstance(_val, list):
                if len(_val) == 0:
                    setattr(args, _attr, None)
                elif len(_val) == 1:
                    setattr(args, _attr, _val[0])
    if args.self_test:
        return _BUS_CELLS_MOD.resolve_symbol("_run_self_test")()
    if not getattr(args, "func", None):
        ap.print_help()
        return 2
    try:
        return args.func(args)
    except ImportError as exc:
        print(
            json.dumps({
                "ok": False,
                "error": format_import_error(exc),
                "error_type": type(exc).__name__,
                "missing_module": getattr(exc, "name", None),
                "hint": "Check installed fractalpus wheel/plugin parity or run fractalpus upgrade.",
            }),
            file=sys.stderr,
            flush=True,
        )
        return 1
    except Exception as exc:
        if type(exc).__name__ == "BusUserError":
            print(
                json.dumps({
                    "ok": False,
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "hint": getattr(exc, "hint", ""),
                }),
                file=sys.stderr,
                flush=True,
            )
            return int(getattr(exc, "exit_code", 2) or 2)
        raise
    finally:
        _BUS_MOD.set_org_bus_module(prev_bus_mod)
        _BUS_CELLS_MOD.set_org_bus_module(prev_cells_mod)


def _format_launch_context(prefix: str, body: str) -> str:
    """Keep a [swarm](slashCommand;swarm) (or legacy /swarm) brief intact and put dispatch context before its closeout."""
    parse_fn = importlib.import_module("fractalpus.slash_command_format").parse_leading_slash_command
    launch_mod = importlib.import_module("fractalpus.bus.launch")
    prepend_fn = importlib.import_module(
        "fractalpus.bus_cells.conversation_create_cell"
    ).prepend_preserving_leading_slash_command
    first_line, sep, _rest = body.partition("\n")
    cmd_name, remainder = parse_fn(first_line)
    if (
        sep
        and cmd_name == "swarm"
        and not remainder.strip()
        and prefix.startswith("## Pre-Dispatch Binding\n")
    ):
        brief, marker, closeout = body.rpartition(launch_mod._PUSH_CLOSEOUT_MARKER)
        if marker:
            return f"{brief.rstrip()}\n\n{prefix}\n\n{marker}{closeout}"
    return prepend_fn(prefix, body)

if __name__ == "__main__":
    raise SystemExit(main())
