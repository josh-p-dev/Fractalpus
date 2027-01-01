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
        setattr(scripts_pkg, "org_bus", current_mod)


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


_BUS_MOD, _BUS_CELLS_MOD = _bootstrap_org_bus_cells()

# Re-export core shared helpers, optional dependency handles, and constants.
from fractalpus.bus_cells._shared import *  # noqa: E402,F401,F403
from fractalpus.bus_cells._shared import (  # noqa: E402
    BusUserError,
    config_loader,
    gh_board,
    graveyard_graph,
    org_bus_supervisor,
    pcp_engine,
)

# Re-export sibling board & supervisor symbols preserved on the org_bus namespace.
from graveyard_graph import (  # noqa: E402,F401
    BLACKBOARD_TYPED_SCHEMAS,
    LEGACY_BLACKBOARD_KINDS,
    TYPED_BLACKBOARD_KINDS,
    VALID_BLACKBOARD_KINDS,
    VALID_BLACKBOARD_STATUSES,
    VALID_GRAVEYARD_TRUST_TIERS,
    _BLACKBOARD_SEQ_LOCK,
    _assert_within_dir,
    _atomic_write_text,
    _blackboard_sort_key,
    _canonical_path,
    _find_blackboard_entry_file,
    _has_graveyard_receipt,
    _next_blackboard_stamp,
    _parse_iso_utc,
    _sanitize_scope_segment,
    _strip_win_extended_prefix,
    _utc_now_iso,
    _validate_blackboard_payload,
    _validate_blackboard_primitive,
    blackboard_clear,
    blackboard_read,
    blackboard_supersede,
    cmd_board_clear,
    cmd_board_post,
    cmd_board_read,
    format_scars_for_launch,
    query_active_scars,
    record_graveyard_scar,
    resolve_blackboard_dir,
    resolve_graveyard_path,
    supersede_graveyard_scar,
)
from org_bus_supervisor import (  # noqa: E402,F401
    _DEAD_CONV_STATES,
    _STEPS_REASON_RE,
    _TELEMETRY_BOOL_KEYS,
    _TELEMETRY_INT_KEYS,
    _add_telemetry_cli_args,
    _aggregate_child_telemetry,
    _build_manifest_entry_from_card,
    _collect_deduped_card_paths,
    _extract_telemetry_overrides,
    _extract_valid_telemetry,
    _format_rebind_notice,
    _has_recent_brain_or_swarm_activity,
    _is_finite_num,
    _is_live_conv_state,
    _merge_telemetry,
    _norm_dedup_path_key,
    _parse_optional_bool,
    _read_json_dict_quiet,
    _safe_cid,
    load_pcp_telemetry,
    render_shift_handoff_md,
    update_current_md,
)

# Zero-edit compat mirrors for tests monkeypatching org_bus._BLACKBOARD_* / blackboard_supersede.
_BLACKBOARD_LAST_NS = graveyard_graph._BLACKBOARD_LAST_NS
_BLACKBOARD_SEQ = graveyard_graph._BLACKBOARD_SEQ


def __getattr__(name: str) -> Any:
    """PEP 562 lazy dispatch into ``fractalpus.bus_cells``."""
    return _BUS_CELLS_MOD.resolve_symbol(name)


def __dir__() -> list[str]:
    names = set(globals().keys())
    names.update(_BUS_CELLS_MOD.list_exported_symbols())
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


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Portable Fractalpus Multi-Level Full-Conversation Bus",
        allow_abbrev=False,
    )
    ap.add_argument("--self-test", action="store_true")
    sub = ap.add_subparsers(dest="cmd")

    self_mod = sys.modules.get(__name__)
    prev_bus_mod = _BUS_MOD.set_org_bus_module(self_mod)
    prev_cells_mod = _BUS_CELLS_MOD.get_org_bus()
    _BUS_CELLS_MOD.set_org_bus_module(self_mod)

    _BUS_MOD.register_all_bus_commands(sub, org_bus_mod=self_mod)
    _BUS_CELLS_MOD.register_all_bus_cell_commands(sub, org_bus_mod=self_mod)

    args = ap.parse_args()
    if getattr(args, "cmd", None) == "watch" or getattr(args, "func", None) is cmd_watch:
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
    except BusUserError as exc:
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
    finally:
        _BUS_MOD.set_org_bus_module(prev_bus_mod)
        _BUS_CELLS_MOD.set_org_bus_module(prev_cells_mod)


# Re-export extracted cellular bus functions from fractalpus.bus.*
from fractalpus.bus.launch import (  # noqa: E402,F401
    _enforce_prelaunch_disk_guard,
    cmd_launch,
    cmd_launch_one,
)
from fractalpus.bus import launch as _launch  # noqa: E402
from fractalpus.bus_cells.conversation_create_cell import (  # noqa: E402
    prepend_preserving_leading_slash_command as _prepend_context,
)
from fractalpus.slash_command_format import (  # noqa: E402
    parse_leading_slash_command as _parse_leading_slash_command,
)
from fractalpus.bus.rebind import (  # noqa: E402,F401
    cmd_inbox,
    cmd_rebind,
    cmd_send,
    rebind_children,
)
from fractalpus.bus.retire import (  # noqa: E402,F401
    _run_post_retire_hooks,
    cmd_close_wave,
    cmd_retire,
    cmd_rotate,
    cmd_rotate_shift,
)
from fractalpus.bus.status import (  # noqa: E402,F401
    _build_status_tree,
    _load_and_merge_manifests,
    _load_shift_cards_map,
    cmd_blind_excerpt,
    cmd_metrics,
    cmd_prune_cards,
    cmd_status,
)
from fractalpus.bus.watch import (  # noqa: E402,F401
    _watch_parent_cid,
    cmd_watch,
)
from fractalpus.bus.worktrees import (  # noqa: E402,F401
    audit_worktrees,
    classify_worktrees,
    cmd_audit_worktrees,
)


def _format_launch_context(prefix: str, body: str) -> str:
    """Keep a [swarm](slashCommand;swarm) (or legacy /swarm) brief intact and put dispatch context before its closeout."""
    first_line, sep, _rest = body.partition("\n")
    cmd_name, remainder = _parse_leading_slash_command(first_line)
    if (
        sep
        and cmd_name == "swarm"
        and not remainder.strip()
        and prefix.startswith("## Pre-Dispatch Binding\n")
    ):
        brief, marker, closeout = body.rpartition(_launch._PUSH_CLOSEOUT_MARKER)
        if marker:
            return f"{brief.rstrip()}\n\n{prefix}\n\n{marker}{closeout}"
    return _prepend_context(prefix, body)


# Format before launch hashes the prompt, leaving the shared slash helper untouched.
if _launch.prepend_preserving_leading_slash_command is _prepend_context:
    _launch.prepend_preserving_leading_slash_command = _format_launch_context

if __name__ == "__main__":
    raise SystemExit(main())
