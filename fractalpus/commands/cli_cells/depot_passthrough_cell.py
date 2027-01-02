"""Cellular CLI pass-through for ``smartscript-depot >= 0.30.0`` subcommands.

Delegates ``fractalpus depot search|plan|bench`` directly to
``smartscript_depot.bridge.{search_cli,plan_cli,bench_cli}.main`` with zero
hardcoded pack lists and clean remediation errors when the installed
``smartscript-depot`` package is missing or too old.
"""

from __future__ import annotations

import argparse
import importlib
import json
import sys
from collections.abc import Callable, Sequence
from typing import Any

from fractalpus.commands.cli_cells._shared import _normalize_exit_code

MIN_PASSTHROUGH_DEPOT_VERSION_STR: str = "0.30.0"
PASSTHROUGH_UPGRADE_HINT: str = f'pip install --upgrade "smartscript-depot>={MIN_PASSTHROUGH_DEPOT_VERSION_STR}"'

PASSTHROUGH_TARGETS: dict[str, tuple[str, str]] = {
    "search": (
        "smartscript_depot.bridge.search_cli",
        "Search Smartscript-Depot packs and inspect capabilities and PQC trust badges.",
    ),
    "plan": (
        "smartscript_depot.bridge.plan_cli",
        "Run a zero-execution dry-run DAG and PQC trust planner for a pack.",
    ),
    "bench": (
        "smartscript_depot.bridge.bench_cli",
        "Profile cold/warm load, PQC verification, and dry-run plan latency for a pack.",
    ),
}

PASSTHROUGH_ACTIONS: frozenset[str] = frozenset(PASSTHROUGH_TARGETS)


def _emit_unavailable_error(
    action: str,
    module_path: str,
    detail: str,
    *,
    as_json: bool,
) -> int:
    message = (
        f"fractalpus depot {action} requires smartscript-depot >= {MIN_PASSTHROUGH_DEPOT_VERSION_STR} "
        f"({module_path} unavailable: {detail}). Upgrade with: {PASSTHROUGH_UPGRADE_HINT}"
    )
    if as_json:
        payload: dict[str, Any] = {
            "ok": False,
            "error_type": "DepotPassthroughUnavailable",
            "command": action,
            "module": module_path,
            "min_version": MIN_PASSTHROUGH_DEPOT_VERSION_STR,
            "hint": PASSTHROUGH_UPGRADE_HINT,
            "message": message,
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(message, file=sys.stderr)
    return 1


def _invoke_with_prog(
    module_obj: Any,
    main_fn: Callable[[Sequence[str]], Any],
    forwarded: list[str],
    *,
    prog_label: str,
) -> int:
    prev_argv = sys.argv
    patched: list[tuple[str, Any]] = []
    for attr_name in ("_build_parser", "build_parser"):
        orig_builder = getattr(module_obj, attr_name, None)
        if not callable(orig_builder):
            continue

        def _wrapped_builder(
            *b_args: Any,
            _orig: Any = orig_builder,
            _prog: str = prog_label,
            **b_kwargs: Any,
        ) -> Any:
            built_parser = _orig(*b_args, **b_kwargs)
            if hasattr(built_parser, "prog"):
                built_parser.prog = _prog
            return built_parser

        setattr(module_obj, attr_name, _wrapped_builder)
        patched.append((attr_name, orig_builder))

    sys.argv = [prog_label, *forwarded]
    try:
        return _normalize_exit_code(main_fn(forwarded))
    except SystemExit as exc:
        return _normalize_exit_code(exc.code)
    finally:
        sys.argv = prev_argv
        for attr_name, orig_builder in patched:
            setattr(module_obj, attr_name, orig_builder)


def dispatch_depot_passthrough(
    action: str,
    argv: Sequence[str] | None = None,
    *,
    as_json: bool = False,
) -> int:
    """Import and invoke ``smartscript_depot.bridge.{action}_cli.main``."""
    spec = PASSTHROUGH_TARGETS.get(action)
    if spec is None:
        return _emit_unavailable_error(
            action,
            f"smartscript_depot.bridge.{action}_cli",
            "unknown passthrough action",
            as_json=as_json,
        )
    module_path, _help_text = spec

    try:
        module_obj = importlib.import_module(module_path)
    except (ImportError, OSError) as exc:
        return _emit_unavailable_error(action, module_path, str(exc), as_json=as_json)

    main_fn = getattr(module_obj, "main", None)
    if not callable(main_fn):
        return _emit_unavailable_error(
            action,
            module_path,
            "module does not expose a callable main(argv) entrypoint",
            as_json=as_json,
        )

    forwarded = list(argv or ())
    if as_json and "--json" not in forwarded:
        forwarded.append("--json")

    return _invoke_with_prog(
        module_obj,
        main_fn,
        forwarded,
        prog_label=f"fractalpus depot {action}",
    )


def register_passthrough_parsers(
    depot_sub: argparse._SubParsersAction[argparse.ArgumentParser],
    handler: Callable[[argparse.Namespace], int],
) -> None:
    """Register ``search``, ``plan``, and ``bench`` pass-through subparsers."""
    for action, (_module_path, help_text) in PASSTHROUGH_TARGETS.items():
        parser = depot_sub.add_parser(
            action,
            help=help_text,
            add_help=False,
        )
        parser.set_defaults(func=handler, depot_command=action, passthrough_args=[])

        def _capture_all(
            arg_strings: Sequence[str] | None = None,
            namespace: argparse.Namespace | None = None,
            *,
            _action: str = action,
            _handler: Callable[[argparse.Namespace], int] = handler,
        ) -> tuple[argparse.Namespace, list[str]]:
            ns = namespace if namespace is not None else argparse.Namespace()
            forwarded = list(arg_strings or ())
            ns.func = _handler
            ns.depot_command = _action
            ns.passthrough_args = forwarded
            if "--json" in forwarded:
                ns.json = True
            return ns, []

        parser.parse_known_args = _capture_all  # type: ignore[method-assign]
