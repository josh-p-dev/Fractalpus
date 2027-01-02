"""Shared helpers for cellular CLI command modules."""

from __future__ import annotations

import importlib
import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fractalpus.doctor_cells._common import (
        DEFAULT_TMP_ENV_VAR,
        SKIP_DIR_NAMES,
        iter_repo_files,
        resolve_ops_tmp_dir,
        should_skip_scan_path,
    )

_LAZY_DOCTOR_COMMON_EXPORTS: frozenset[str] = frozenset(
    {
        "DEFAULT_TMP_ENV_VAR",
        "SKIP_DIR_NAMES",
        "iter_repo_files",
        "resolve_ops_tmp_dir",
        "should_skip_scan_path",
    }
)


def __getattr__(name: str) -> Any:
    if name in _LAZY_DOCTOR_COMMON_EXPORTS:
        from fractalpus.doctor_cells import _common as _doctor_common

        value = getattr(_doctor_common, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals().keys()) | set(__all__))


__all__ = [
    "DEFAULT_TMP_ENV_VAR",
    "SKIP_DIR_NAMES",
    "get_cli_module",
    "iter_repo_files",
    "resolve_ops_tmp_dir",
    "set_cli_module",
    "should_skip_scan_path",
]

_CLI_MODULE: ModuleType | None = None


def set_cli_module(mod: ModuleType | None) -> None:
    """Register the active ``fractalpus_cli`` module for command cells."""
    global _CLI_MODULE
    _CLI_MODULE = mod


def _load_cli_by_path() -> ModuleType:
    """Load ``scripts/fractalpus_cli.py`` by file path when ``scripts`` is unimportable."""
    global _CLI_MODULE
    pkg_root = Path(__file__).resolve().parents[1]
    candidates = (
        pkg_root.parent / "scripts" / "fractalpus_cli.py",
        pkg_root / "_plugin_root" / "scripts" / "fractalpus_cli.py",
        pkg_root / "scripts" / "fractalpus_cli.py",
    )
    for candidate in candidates:
        if not candidate.is_file():
            continue
        module_name = "_fractalpus_cli_loaded"
        existing = sys.modules.get(module_name)
        if existing is not None:
            _CLI_MODULE = existing
            return existing
        spec = importlib.util.spec_from_file_location(module_name, str(candidate))
        if spec is None or spec.loader is None:
            continue
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(module_name, None)
            raise
        _CLI_MODULE = module
        return module
    raise ModuleNotFoundError("Could not locate fractalpus_cli.py via package or path fallback")


def get_cli_module() -> ModuleType:
    """Lazily return ``scripts.fractalpus_cli`` to avoid circular imports
    and preserve monkeypatchability on module attributes (e.g. ``subprocess``,
    ``find_plugin_root``, ``urllib``).
    """
    if _CLI_MODULE is not None:
        return _CLI_MODULE

    for key in ("scripts.fractalpus_cli", "fractalpus_cli"):
        mod = sys.modules.get(key)
        if mod is not None:
            return mod

    main_mod = sys.modules.get("__main__")
    if main_mod is not None:
        main_file = str(getattr(main_mod, "__file__", "")).replace("\\", "/")
        if (
            hasattr(main_mod, "cmd_status")
            and hasattr(main_mod, "cmd_doctor")
            and main_file.endswith("/fractalpus_cli.py")
        ):
            return main_mod

    return _load_cli_by_path()
