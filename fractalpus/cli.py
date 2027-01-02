"""Thin lazy CLI entry point for Fractalpus (`fractalpus = fractalpus.cli:main`).

Delegates zero-heavy-import version/help fast-paths, Blood S0 native binary
fast-dispatch, and lazy subcommand routing to ``fractalpus.cli_fastpath`` while
preserving 100% backward compatibility for all ``fractalpus.cli`` symbols and
``scripts/fractalpus_cli.py`` monkeypatch hooks.
"""
from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import argparse

_cli_mod_cache: Any = None


def _get_cli_mod() -> Any:
    global _cli_mod_cache
    if _cli_mod_cache is None:
        from ._paths import load_plugin_script

        _cli_mod_cache = load_plugin_script("fractalpus_cli")
    return _cli_mod_cache


def build_parser() -> argparse.ArgumentParser:
    from .cli_fastpath import build_parser_full

    return build_parser_full(get_cli_mod=_get_cli_mod)


def main(argv: list[str] | None = None) -> int:
    effective_argv = list(sys.argv[1:] if argv is None else argv)

    from .cli_fastpath import (
        dispatch_lazy_cli,
        try_fast_version_or_help,
        try_native_s0_fast_dispatch,
    )

    try:
        fast_rc = try_fast_version_or_help(effective_argv)
        if fast_rc is not None:
            return int(fast_rc)

        native_rc = try_native_s0_fast_dispatch(effective_argv)
        if native_rc is not None:
            return int(native_rc)

        return int(dispatch_lazy_cli(effective_argv, get_cli_mod=lambda: _get_cli_mod()))
    except Exception as exc:
        from .commands.cli_error_hints import (
            format_error_hint,
            is_verbose_error_mode,
            match_error_hint,
            resolve_nonzero_exit_code,
        )

        hint = match_error_hint(exc)
        if hint is None:
            raise
        verbose = is_verbose_error_mode(effective_argv)
        sys.stderr.write(format_error_hint(hint, exc, verbose=verbose))
        return resolve_nonzero_exit_code(exc)


def __getattr__(name: str) -> Any:
    if name.startswith("__") and name.endswith("__"):
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from .cli_fastpath import resolve_fastpath_attr

    try:
        return resolve_fastpath_attr(name)
    except AttributeError:
        pass
    cli_mod = _get_cli_mod()
    if name == "_cli_mod":
        return cli_mod
    return getattr(cli_mod, name)


def __dir__() -> list[str]:
    from .cli_fastpath import _FASTPATH_EXPORTED_ATTRS

    return sorted(set(globals()) | set(_FASTPATH_EXPORTED_ATTRS) | set(dir(_get_cli_mod())))


if __name__ == "__main__":
    raise SystemExit(main())
