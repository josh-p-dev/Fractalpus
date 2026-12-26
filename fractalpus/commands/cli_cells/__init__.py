"""Dynamic discovery and dispatch for cellular CLI modules under ``cli_cells``."""

from __future__ import annotations

import importlib
import inspect
import pkgutil
import sys
import threading
import types
import warnings
from pathlib import Path
from typing import Any

_DEFAULT_PRIORITY = 100
_UNSET = object()

_REGISTRY_LOCK = threading.Lock()
_RELOAD_LOCK = threading.RLock()
_CELL_MODULES: list[types.ModuleType] | None = None
_HELPER_MODULES: list[types.ModuleType] | None = None
_DISCOVERY_ERRORS: list[dict[str, str]] = []


def clear_cli_cell_cache() -> None:
    """Clear cached cell and helper discovery state."""
    global _CELL_MODULES, _HELPER_MODULES
    with _REGISTRY_LOCK:
        _CELL_MODULES = None
        _HELPER_MODULES = None
        _DISCOVERY_ERRORS.clear()


def _record_discovery_error(
    module_name: str,
    exc: BaseException,
    *,
    strict: bool,
    sink: list[dict[str, str]] | None = None,
) -> None:
    entry = {
        "module": module_name,
        "type": type(exc).__name__,
        "error": str(exc),
    }
    if sink is not None:
        sink.append(entry)
    else:
        with _REGISTRY_LOCK:
            _DISCOVERY_ERRORS.append(entry)
    warnings.warn(
        f"Failed to load CLI cell '{module_name}': {type(exc).__name__}: {exc}",
        RuntimeWarning,
        stacklevel=3,
    )
    if strict:
        if sink is not None:
            with _REGISTRY_LOCK:
                _DISCOVERY_ERRORS.append(entry)
        raise exc


def _cell_priority(mod: types.ModuleType) -> int:
    raw = getattr(mod, "PRIORITY", _DEFAULT_PRIORITY)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return _DEFAULT_PRIORITY


def _iter_submodule_names(*, include_private: bool) -> list[str]:
    pkg_dir = str(Path(__file__).resolve().parent)
    names: list[str] = []
    for info in pkgutil.iter_modules([pkg_dir]):
        if info.ispkg:
            continue
        name = info.name
        if name == "__init__":
            continue
        if include_private:
            if not name.startswith("_"):
                continue
        else:
            if name.startswith("_"):
                continue
        names.append(name)
    names.sort()
    return names


def _load_submodule(stem: str, *, reload: bool) -> types.ModuleType:
    full_name = f"{__name__}.{stem}"
    if reload:
        with _RELOAD_LOCK:
            mod = importlib.import_module(full_name)
            return importlib.reload(mod)
    return importlib.import_module(full_name)


def discover_cli_cells(reload: bool = False, strict: bool = False) -> list[types.ModuleType]:
    """Discover non-underscore CLI cell modules in deterministic priority order."""
    global _CELL_MODULES
    if not reload:
        with _REGISTRY_LOCK:
            if _CELL_MODULES is not None:
                return list(_CELL_MODULES)

    loaded: list[types.ModuleType] = []
    local_errors: list[dict[str, str]] = []
    for stem in _iter_submodule_names(include_private=False):
        full_name = f"{__name__}.{stem}"
        try:
            mod = _load_submodule(stem, reload=reload)
            loaded.append(mod)
        except Exception as exc:
            _record_discovery_error(full_name, exc, strict=strict, sink=local_errors)

    loaded.sort(key=lambda m: (_cell_priority(m), m.__name__))
    with _REGISTRY_LOCK:
        _CELL_MODULES = loaded
        if reload:
            _DISCOVERY_ERRORS[:] = local_errors
        elif local_errors:
            _DISCOVERY_ERRORS.extend(local_errors)
    return list(loaded)


def _discover_helper_modules(reload: bool = False) -> list[types.ModuleType]:
    """Discover private ``_*.py`` helper modules for backward-compatible attribute resolution."""
    global _HELPER_MODULES
    if not reload:
        with _REGISTRY_LOCK:
            if _HELPER_MODULES is not None:
                return list(_HELPER_MODULES)

    loaded: list[types.ModuleType] = []
    local_errors: list[dict[str, str]] = []
    for stem in _iter_submodule_names(include_private=True):
        full_name = f"{__name__}.{stem}"
        try:
            mod = _load_submodule(stem, reload=reload)
            loaded.append(mod)
        except Exception as exc:
            _record_discovery_error(full_name, exc, strict=False, sink=local_errors)

    with _REGISTRY_LOCK:
        _HELPER_MODULES = loaded
        if local_errors:
            _DISCOVERY_ERRORS.extend(local_errors)
    return list(loaded)


def _accepts_skip_cmds(fn: Any) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    params = list(sig.parameters.values())
    positional = [
        p
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if len(positional) >= 2:
        return True
    if any(p.name == "skip_cmds" and p.kind == inspect.Parameter.KEYWORD_ONLY for p in params):
        return True
    if any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params):
        return True
    return False


def register_all_cli_cells(subparsers: Any, *, skip_cmds: set[str] | frozenset[str] | None = None) -> list[str]:
    """Invoke ``register_parser`` on all discovered CLI cell modules."""
    registered: list[str] = []
    skip_set = set(skip_cmds) if skip_cmds is not None else set()
    for mod in discover_cli_cells():
        fn = getattr(mod, "register_parser", None)
        if not callable(fn):
            continue
        if _accepts_skip_cmds(fn):
            fn(subparsers, skip_set)
        else:
            fn(subparsers)
        registered.append(mod.__name__)
    return registered


def dispatch_cli_cells_passthrough(raw_argv: list[str]) -> int | None:
    """Dispatch ``raw_argv`` through cell ``passthrough_dispatch`` hooks in PRIORITY order."""
    for mod in discover_cli_cells():
        fn = getattr(mod, "passthrough_dispatch", None)
        if not callable(fn):
            continue
        result = fn(raw_argv)
        if result is not None:
            return int(result)
    return None


def resolve_cli_cell_attr(name: str) -> Any:
    """Resolve an exported attribute from discovered cells, then ``_*.py`` helper modules.

    Raises ``AttributeError`` if no module exports ``name`` via ``BACKWARD_COMPAT_EXPORTS``.
    """
    for mod in discover_cli_cells():
        exports = getattr(mod, "BACKWARD_COMPAT_EXPORTS", ())
        if name in exports and hasattr(mod, name):
            return getattr(mod, name)
    for mod in _discover_helper_modules():
        exports = getattr(mod, "BACKWARD_COMPAT_EXPORTS", ())
        if name in exports and hasattr(mod, name):
            return getattr(mod, name)
    raise AttributeError(f"CLI cells do not export attribute {name!r}")


def get_cli_cell_discovery_errors() -> list[dict[str, str]]:
    """Return a copy of recorded CLI cell discovery errors."""
    with _REGISTRY_LOCK:
        return [dict(entry) for entry in _DISCOVERY_ERRORS]


__all__ = [
    "clear_cli_cell_cache",
    "discover_cli_cells",
    "dispatch_cli_cells_passthrough",
    "get_cli_cell_discovery_errors",
    "register_all_cli_cells",
    "resolve_cli_cell_attr",
]
