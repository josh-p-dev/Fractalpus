"""Thin lazy CLI entry point for Fractalpus (`fractalpus = fractalpus.cli:main`).

Delegates zero-heavy-import version/help fast-paths, Blood S0 native binary
fast-dispatch, and lazy subcommand routing to ``fractalpus.cli_fastpath`` while
preserving 100% backward compatibility for all ``fractalpus.cli`` symbols and
``scripts/fractalpus_cli.py`` monkeypatch hooks.
"""
from __future__ import annotations

import os
import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import argparse

_cli_mod_cache: Any = None
_fastpath_mod_cache: Any = None


def _get_cli_mod() -> Any:
    global _cli_mod_cache
    if _cli_mod_cache is None:
        from ._paths import load_plugin_script

        _cli_mod_cache = load_plugin_script("fractalpus_cli")
    return _cli_mod_cache


def _get_fastpath_mod() -> Any:
    global _fastpath_mod_cache
    if _fastpath_mod_cache is None:
        from . import cli_fastpath

        _fastpath_mod_cache = cli_fastpath
    return _fastpath_mod_cache


def _extract_version_line_fast(raw: str, *, key: str) -> str | None:
    needle = f'"{key}"'
    idx = raw.find(needle)
    if idx == -1:
        return None
    colon = raw.find(":", idx + len(needle))
    if colon == -1:
        return None
    q1 = raw.find('"', colon + 1)
    if q1 == -1:
        return None
    q2 = raw.find('"', q1 + 1)
    if q2 == -1:
        return None
    ver = raw[q1 + 1 : q2].strip()
    return ver or None


def _try_inline_version_fast(argv: list[str]) -> int | None:
    """Zero-extra-import ``--version`` / ``-V`` fast-path when ``cli_fastpath`` is unloaded."""
    if argv != ["--version"] and argv != ["-V"]:
        return None
    if "fractalpus.cli_fastpath" in sys.modules:
        return None

    candidates: list[str] = []
    for env_key in ("FRACTALPUS_ROOT", "PLUGIN_ROOT"):
        env_root = os.environ.get(env_key, "").strip()
        if env_root:
            candidates.append(os.path.realpath(os.path.expanduser(env_root)))
    pkg_dir = os.path.dirname(os.path.realpath(__file__))
    candidates.append(os.path.join(pkg_dir, "_plugin_root"))
    candidates.append(os.path.dirname(pkg_dir))
    candidates.append(os.path.realpath(os.path.join(sys.prefix, "share", "fractalpus")))

    for root in candidates:
        meta_path = os.path.join(root, "plugin.json")
        if not os.path.isfile(meta_path):
            continue
        try:
            with open(meta_path, encoding="utf-8-sig") as fh:
                ver = _extract_version_line_fast(fh.read(), key="version")
        except OSError:
            continue
        if ver:
            try:
                sys.stdout.write(f"fractalpus {ver}\n")
                sys.stdout.flush()
            except BrokenPipeError:
                return 0
            return 0
    return None


def build_parser() -> argparse.ArgumentParser:
    return _get_fastpath_mod().build_parser_full(get_cli_mod=_get_cli_mod)


def main(argv: list[str] | None = None) -> int:
    effective_argv = list(sys.argv[1:] if argv is None else argv)

    inline_rc = _try_inline_version_fast(effective_argv)
    if inline_rc is not None:
        return int(inline_rc)

    fp = _get_fastpath_mod()

    try:
        fast_rc = fp.try_fast_version_or_help(effective_argv)
        if fast_rc is not None:
            return int(fast_rc)

        native_rc = fp.try_native_s0_fast_dispatch(effective_argv)
        if native_rc is not None:
            return int(native_rc)

        return int(fp.dispatch_lazy_cli(effective_argv, get_cli_mod=lambda: _get_cli_mod()))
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
    fp = _get_fastpath_mod()

    try:
        return fp.resolve_fastpath_attr(name)
    except AttributeError:
        pass
    cli_mod = _get_cli_mod()
    if name == "_cli_mod":
        return cli_mod
    return getattr(cli_mod, name)


def __dir__() -> list[str]:
    fp = _get_fastpath_mod()

    return sorted(set(globals()) | set(fp._FASTPATH_EXPORTED_ATTRS) | set(dir(_get_cli_mod())))


if __name__ == "__main__":
    raise SystemExit(main())
