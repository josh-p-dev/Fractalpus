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
import os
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


_DISPATCH_CACHE_VERSION = 1
_DISPATCH_INDEX_CACHE: dict[
    tuple[str, str],
    tuple[dict[str, tuple[int, int]], dict[str, list[str]], dict[str, list[str]]],
] = {}


def _dispatch_cache_path(kind: str, pkg_dir: pathlib.Path) -> pathlib.Path:
    """Return the per-directory persistent JSON cache file path (no absolute paths stored inside)."""
    import hashlib
    import tempfile

    override = os.environ.get("FRACTALPUS_CACHE_DIR", "").strip()
    cache_root = (
        pathlib.Path(override) / "org_bus_dispatch"
        if override
        else pathlib.Path(tempfile.gettempdir()) / "fractalpus_org_bus_dispatch"
    )
    digest = hashlib.sha256(str(pkg_dir.resolve()).encode("utf-8")).hexdigest()[:16]
    return cache_root / f"dispatch_v{_DISPATCH_CACHE_VERSION}_{kind}_{digest}.json"


def _load_dispatch_cache_file(
    cache_path: pathlib.Path,
) -> tuple[dict[str, tuple[int, int]], dict[str, list[str]]] | None:
    """Load and strictly validate a persistent dispatch cache JSON; return None on any error/corruption."""
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(raw, dict) or raw.get("version") != _DISPATCH_CACHE_VERSION:
        return None
    files = raw.get("files")
    if not isinstance(files, dict):
        return None
    stat_map: dict[str, tuple[int, int]] = {}
    file_cmds: dict[str, list[str]] = {}
    for fname, entry in files.items():
        if (
            not isinstance(fname, str)
            or not isinstance(entry, list)
            or len(entry) != 3
            or not isinstance(entry[0], int)
            or not isinstance(entry[1], int)
            or not isinstance(entry[2], list)
            or not all(isinstance(c, str) for c in entry[2])
        ):
            return None
        stat_map[fname] = (entry[0], entry[1])
        file_cmds[fname] = list(entry[2])
    return stat_map, file_cmds


def _write_dispatch_cache_file(
    cache_path: pathlib.Path,
    stat_map: dict[str, tuple[int, int]],
    file_cmds: dict[str, list[str]],
) -> None:
    """Atomically write the dispatch cache JSON; fail-open on read-only/unwritable environments."""
    import tempfile

    payload = {
        "version": _DISPATCH_CACHE_VERSION,
        "files": {
            fname: [stat_map[fname][0], stat_map[fname][1], file_cmds.get(fname, [])]
            for fname in sorted(stat_map)
        },
    }
    tmp_path: str | None = None
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            prefix=".dispatch_",
            suffix=".tmp",
            dir=str(cache_path.parent),
        )
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, separators=(",", ":"))
        os.replace(tmp_path, cache_path)
        tmp_path = None
    except OSError:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _build_command_index(file_cmds: dict[str, list[str]]) -> dict[str, list[str]]:
    """Build ``{command_name: sorted_claiming_stems}`` from per-file extracted command lists."""
    index: dict[str, list[str]] = {}
    for fname in sorted(file_cmds):
        stem = fname.removesuffix(".py")
        for cmd in file_cmds[fname]:
            stems = index.setdefault(cmd, [])
            if stem not in stems:
                stems.append(stem)
    return index


def _scan_dir_py_stats(pkg_dir: pathlib.Path) -> dict[str, tuple[int, int]]:
    """Return ``{filename: (mtime_ns, size)}`` for all non-underscore ``*.py`` files in ``pkg_dir``."""
    stats: dict[str, tuple[int, int]] = {}
    try:
        with os.scandir(pkg_dir) as it:
            for entry in it:
                name = entry.name
                if name.startswith("_") or not name.endswith(".py"):
                    continue
                try:
                    if not entry.is_file():
                        continue
                    st = entry.stat()
                except OSError:
                    continue
                stats[name] = (st.st_mtime_ns, st.st_size)
    except OSError:
        return {}
    return stats


def _get_dispatch_index(kind: str, pkg_dir: pathlib.Path) -> dict[str, list[str]]:
    """Return an mtime+size-validated ``{command: sorted_stems}`` index for ``pkg_dir``."""
    resolved_dir = str(pkg_dir.resolve())
    cache_key = (kind, resolved_dir)
    current_stats = _scan_dir_py_stats(pkg_dir)
    if not current_stats:
        _DISPATCH_INDEX_CACHE.pop(cache_key, None)
        return {}

    mem = _DISPATCH_INDEX_CACHE.get(cache_key)
    cached_stats: dict[str, tuple[int, int]] | None = None
    cached_file_cmds: dict[str, list[str]] | None = None
    cached_index: dict[str, list[str]] | None = None
    from_disk = False
    cache_path: pathlib.Path | None = None

    if mem is not None:
        cached_stats, cached_file_cmds, cached_index = mem
        if cached_stats == current_stats:
            return cached_index
    else:
        cache_path = _dispatch_cache_path(kind, pkg_dir)
        disk = _load_dispatch_cache_file(cache_path)
        if disk is not None:
            cached_stats, cached_file_cmds = disk
            from_disk = True
            if cached_stats == current_stats:
                cached_index = _build_command_index(cached_file_cmds)
                _DISPATCH_INDEX_CACHE[cache_key] = (current_stats, cached_file_cmds, cached_index)
                return cached_index

    extractor = _ast_extract_bus_commands if kind == "bus" else _ast_extract_cell_commands
    new_file_cmds: dict[str, list[str]] = {}
    for fname in sorted(current_stats):
        cur_stat = current_stats[fname]
        if (
            cached_stats is not None
            and cached_file_cmds is not None
            and cached_stats.get(fname) == cur_stat
            and fname in cached_file_cmds
        ):
            new_file_cmds[fname] = cached_file_cmds[fname]
        else:
            new_file_cmds[fname] = sorted(extractor(pkg_dir / fname))

    new_index = _build_command_index(new_file_cmds)
    _DISPATCH_INDEX_CACHE[cache_key] = (current_stats, new_file_cmds, new_index)
    if cache_path is None:
        cache_path = _dispatch_cache_path(kind, pkg_dir)
    if not from_disk or cached_stats != current_stats:
        _write_dispatch_cache_file(cache_path, current_stats, new_file_cmds)
    return new_index


def _ast_extract_bus_commands(path: pathlib.Path) -> set[str]:
    """Extract all bus command names and aliases declared in ``path`` in a single AST pass."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    except (OSError, SyntaxError):
        return set()

    cmds: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            fn_name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
            if fn_name in ("register_bus_command", "BusCommandSpec"):
                if node.args:
                    cmds.update(_literal_string_values(node.args[0]))
                for kw in node.keywords:
                    if kw.arg in ("names", "name", "aliases"):
                        cmds.update(_literal_string_values(kw.value))
    return cmds


def _ast_module_claims_bus_command(path: pathlib.Path, target_cmd: str) -> bool:
    """Return True if ``path`` declares a bus command or alias matching ``target_cmd``."""
    return target_cmd in _ast_extract_bus_commands(path)


def _find_bus_command_module(target_cmd: str, pkg_dir: pathlib.Path) -> str | None:
    """Locate the ``fractalpus.bus.<stem>`` module owning ``target_cmd`` via mtime-cached dispatch index."""
    if not pkg_dir.is_dir():
        return None
    index = _get_dispatch_index("bus", pkg_dir)
    stems = index.get(target_cmd)
    if not stems:
        return None
    normalized = target_cmd.replace("-", "_")
    for preferred in (normalized, target_cmd):
        if preferred in stems:
            return preferred
    return stems[0]


def _ast_extract_cell_commands(path: pathlib.Path) -> set[str]:
    """Extract all subcommand names and aliases added by ``register_subparser`` in a bus_cell."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    except (OSError, SyntaxError):
        return set()

    cmds: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "register_subparser":
            for inner in ast.walk(node):
                if (
                    isinstance(inner, ast.Call)
                    and isinstance(inner.func, ast.Attribute)
                    and inner.func.attr == "add_parser"
                ):
                    if inner.args:
                        cmds.update(_literal_string_values(inner.args[0]))
                    for kw in inner.keywords:
                        if kw.arg == "aliases":
                            cmds.update(_literal_string_values(kw.value))
    return cmds


def _ast_cell_claims_subcommand(path: pathlib.Path, target_cmd: str) -> bool:
    """Return True if a bus_cell defines ``register_subparser`` adding ``target_cmd``."""
    return target_cmd in _ast_extract_cell_commands(path)


def _find_bus_cell_command_module(target_cmd: str, cells_dir: pathlib.Path) -> str | None:
    """Locate the ``fractalpus.bus_cells.<stem>`` module owning ``target_cmd`` via mtime-cached dispatch index."""
    if not cells_dir.is_dir():
        return None
    index = _get_dispatch_index("bus_cells", cells_dir)
    stems = index.get(target_cmd)
    return stems[0] if stems else None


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


_READONLY_NATIVE_BUS_COMMANDS: frozenset[str] = frozenset({"status", "inbox", "directory"})


def _try_native_readonly_bus(argv: list[str]) -> int | None:
    """Fast-route read-only bus queries to verified ``fractalpus-native bus``.

    Returns exit code ``0`` when the native binary succeeds, or ``None`` to fall
    back cleanly to the Python bus implementation whenever the binary is absent,
    unverified, stale, disabled, times out, returns non-zero, or emits invalid JSON.
    """
    if not argv or any(tok in ("-h", "--help", "--self-test") for tok in argv):
        return None
    cmd = argv[0]
    if cmd not in _READONLY_NATIVE_BUS_COMMANDS:
        return None
    rest = [tok for tok in argv[1:] if tok not in ("--native", "--fast")]
    try:
        from fractalpus.cli_native_portal import (
            _BUS_DIRECTORY_NATIVE_SUBCOMMANDS,
            _BUS_STATUS_PYTHON_ONLY_FLAGS,
            _BUS_STATUS_PYTHON_ONLY_PREFIXES,
            _win_kwargs,
            has_yin_yang_s1_s2_flags,
            is_native_disabled,
            resolve_native_binary,
        )
    except (ImportError, OSError, ValueError):
        return None

    if is_native_disabled() or has_yin_yang_s1_s2_flags(argv):
        return None

    if cmd == "directory":
        sub = rest[0] if rest else ""
        if sub not in _BUS_DIRECTORY_NATIVE_SUBCOMMANDS:
            return None
    elif cmd == "status" and any(
        tok in _BUS_STATUS_PYTHON_ONLY_FLAGS
        or tok.startswith(_BUS_STATUS_PYTHON_ONLY_PREFIXES)
        for tok in rest
    ):
        return None

    exe, _sha, _reason = resolve_native_binary(_THIS_DIR.parent)
    if exe is None:
        return None

    import subprocess

    raw_timeout = os.environ.get("FRACTALPUS_NATIVE_PORTAL_TIMEOUT_S", "").strip()
    try:
        timeout_s = max(0.1, float(raw_timeout)) if raw_timeout else 2.0
    except ValueError:
        timeout_s = 2.0

    forward_args = ["bus", cmd, *rest]
    try:
        proc = subprocess.run(
            [str(exe), *forward_args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **_win_kwargs(),
        )
    except (subprocess.TimeoutExpired, OSError):
        return None

    if proc.returncode != 0:
        return None
    stdout_text = proc.stdout or ""
    if not stdout_text.strip():
        return None
    if "--json" in forward_args:
        try:
            json.loads(stdout_text)
        except (ValueError, TypeError):
            return None
    sys.stdout.write(stdout_text)
    sys.stdout.flush()
    if proc.stderr:
        sys.stderr.write(proc.stderr)
        sys.stderr.flush()
    return 0


def main() -> int:
    raw_argv = sys.argv[1:]
    if raw_argv and raw_argv[0] in _READONLY_NATIVE_BUS_COMMANDS:
        native_rc = _try_native_readonly_bus(raw_argv)
        if native_rc is not None:
            return native_rc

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
