"""Fractalpus CLI — thin facade delegating to self-registering ``cli_cells``.

All subcommand implementations and helpers live in atomic ``< 500`` LOC modules
under ``fractalpus/commands/cli_cells/``, discovered dynamically via
``pkgutil.iter_modules``. PEP 562 ``__getattr__`` lazily resolves moved symbols
for full backward compatibility with callers, command cells, and test
monkeypatches.
"""
from __future__ import annotations

import argparse
import importlib
import importlib.util
import sys
from pathlib import Path
from typing import Any

# Ensure this checkout's repo root is importable without mutating sys.path
# (works with PYTHONPATH="" and takes precedence over other installed copies).
_REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_pkg_init(pkg_name: str, init_path: Path) -> Any:
    """Load a ``fractalpus.*`` package by file path when ``PYTHONPATH=""``."""
    existing = sys.modules.get(pkg_name)
    if existing is not None and Path(getattr(existing, "__file__", "")).resolve() == init_path.resolve():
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


def _bootstrap_cli_cells_packages() -> None:
    local_pkg = _REPO_ROOT / "fractalpus"
    local_cmds = local_pkg / "commands"
    local_cells = local_cmds / "cli_cells"
    if not (local_cells / "__init__.py").is_file():
        return
    for pkg_name, init_path in (
        ("fractalpus", local_pkg / "__init__.py"),
        ("fractalpus.commands", local_cmds / "__init__.py"),
        ("fractalpus.commands.cli_cells", local_cells / "__init__.py"),
    ):
        if init_path.is_file():
            _load_pkg_init(pkg_name, init_path)


try:
    import fractalpus.commands.cli_cells as _probe_cells  # noqa: F401
except ImportError:
    _bootstrap_cli_cells_packages()

from fractalpus.commands.cli_cells import (  # noqa: E402
    dispatch_cli_cells_passthrough,
    register_all_cli_cells,
    resolve_cli_cell_attr,
)
from fractalpus.commands.cli_cells._shared import (  # noqa: E402
    find_plugin_root,  # noqa: F401
    get_plugin_version,
    set_cli_module,
)

# Register this facade module at import time so cli_cells._cli_attr() honors
# monkeypatches applied to ``fractalpus_cli`` or ``scripts.fractalpus_cli``.
set_cli_module(sys.modules[__name__])


def build_parser() -> argparse.ArgumentParser:
    try:
        from fractalpus.commands.domain_router import (
            UnifiedHelpArgumentParser,
            enrich_domain_subparsers,
        )
    except ImportError:
        UnifiedHelpArgumentParser = argparse.ArgumentParser  # type: ignore[misc,assignment]
        enrich_domain_subparsers = None

    parser = UnifiedHelpArgumentParser(
        prog="fractalpus",
        description="Universal multi-level agent org OS & single-file model-tier CLI.",
    )
    parser._is_root_parser = True
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {get_plugin_version()}",
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="<command>")
    cell_registered_cmds: set[str] = set()
    try:
        import fractalpus.commands as _cmds_pkg

        cell_registered_cmds = _cmds_pkg.register_all_commands(sub)
        local_cmds_dir = _REPO_ROOT / "fractalpus" / "commands"
        pkg_cmds_dir = (
            Path(_cmds_pkg.__file__).resolve().parent
            if getattr(_cmds_pkg, "__file__", None)
            else None
        )
        if local_cmds_dir.is_dir() and pkg_cmds_dir != local_cmds_dir.resolve():
            local_specs = _cmds_pkg.discover_commands(package_dir=local_cmds_dir)
            for spec in sorted(local_specs.values(), key=lambda s: (s.priority, s.name)):
                if spec.name not in cell_registered_cmds and spec.register_parser is not None:
                    spec.register_parser(sub)
                    cell_registered_cmds.add(spec.name)
                    cell_registered_cmds.update(spec.aliases)
    except ImportError:
        cell_registered_cmds = set()

    register_all_cli_cells(sub, skip_cmds=cell_registered_cmds)
    if callable(enrich_domain_subparsers):
        enrich_domain_subparsers(parser)
    return parser


def main(argv: list[str] | None = None, *, _domain_resolved: bool = False) -> int:
    set_cli_module(sys.modules[__name__])
    try:
        from fractalpus.commands._shared import set_cli_module as _set_cmd_cli_module

        _set_cmd_cli_module(sys.modules[__name__])
    except ImportError:
        pass

    raw_argv = list(sys.argv[1:] if argv is None else argv)

    if not _domain_resolved:
        try:
            from fractalpus.commands.domain_router import (
                dispatch_stack_profile,
                format_root_help,
                is_root_help_request,
                maybe_emit_deprecation_hint,
                resolve_domain_argv,
            )
        except ImportError:
            dispatch_stack_profile = None
            format_root_help = None
            is_root_help_request = None
            maybe_emit_deprecation_hint = None
            resolve_domain_argv = None

        if callable(is_root_help_request) and callable(format_root_help):
            is_help, show_all = is_root_help_request(raw_argv)
            if is_help:
                try:
                    sys.stdout.write(format_root_help(show_all=show_all))
                    sys.stdout.flush()
                except BrokenPipeError:
                    return 0
                return 0

        had_lab_prefix = bool(raw_argv) and raw_argv[0] == "lab"
        if callable(resolve_domain_argv):
            raw_argv, legacy_hint = resolve_domain_argv(raw_argv)
            if callable(maybe_emit_deprecation_hint):
                maybe_emit_deprecation_hint(legacy_hint)

        if had_lab_prefix and raw_argv and raw_argv[0] != "lab":
            import fractalpus.cli as _fcli

            return int(_fcli.main(raw_argv))

        if raw_argv and raw_argv[0] == "stack-profile" and callable(dispatch_stack_profile):
            return int(dispatch_stack_profile(raw_argv[1:]))

    if raw_argv and raw_argv[0] == "init-org":
        raw_argv[0] = "init"

    if raw_argv:
        try:
            from fractalpus.commands import dispatch_passthrough as _cell_dispatch_passthrough
        except ImportError:
            _cell_dispatch_passthrough = None
        if _cell_dispatch_passthrough is not None:
            cell_rc = _cell_dispatch_passthrough(raw_argv[0], raw_argv[1:])
            if cell_rc is not None:
                return int(cell_rc)

        cli_cell_rc = dispatch_cli_cells_passthrough(raw_argv)
        if cli_cell_rc is not None:
            return int(cli_cell_rc)

        if len(raw_argv) >= 2 and raw_argv[0] in {"hands", "ghost-hands", "cul"} and raw_argv[1] in {"web-rag", "scout", "multitab"}:
            from fractalpus.commands.hands_cmd import dispatch_cul_passthrough

            return dispatch_cul_passthrough(raw_argv)

    parser = build_parser()
    args = parser.parse_args(raw_argv)
    return int(args.func(args))


_COMPAT_CELL_MODULES = (
    "fractalpus.commands.hands_cmd",
    "fractalpus.commands.profile_cmd",
    "fractalpus.commands.gear_cmd",
    "fractalpus.commands.architect_cmd",
)


_LAZY_STDLIB_MODULES = frozenset(
    {"urllib", "hashlib", "hmac", "subprocess", "shutil", "json", "os", "re", "stat", "tempfile", "time"}
)


def __getattr__(name: str) -> Any:
    """PEP 562 lazy attribute resolution for stdlib shims and extracted cells."""
    if name == "urllib":
        import urllib
        import urllib.error
        import urllib.parse
        import urllib.request

        globals()["urllib"] = urllib
        return urllib
    if name in _LAZY_STDLIB_MODULES:
        mod = importlib.import_module(name)
        globals()[name] = mod
        return mod
    for mod_name in _COMPAT_CELL_MODULES:
        try:
            mod = importlib.import_module(mod_name)
        except Exception:
            continue
        exports = getattr(mod, "BACKWARD_COMPAT_EXPORTS", None)
        if exports is not None and name in exports:
            return getattr(mod, name)
    try:
        return resolve_cli_cell_attr(name)
    except AttributeError:
        pass
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


if __name__ == "__main__":
    raise SystemExit(main())
