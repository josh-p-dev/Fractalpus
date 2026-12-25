"""Facade bridge and path resolution helpers for ``fractalpus.jev_cells``."""

from __future__ import annotations

from pathlib import Path
import sys
from typing import Any

_FACADE_FILE: Path | None = None

_FACADE_MODULE_NAMES: tuple[str, ...] = (
    "scripts.jev_adapter",
    "jev_adapter",
    "fractalpus.jev_adapter",
)


def register_facade_file(path: str | Path) -> None:
    """Register the facade ``jev_adapter.py`` file path for sibling script resolution."""
    global _FACADE_FILE
    _FACADE_FILE = Path(path).resolve()


def _resolve_scripts_dir() -> Path:
    """Resolve the repository ``scripts/`` directory without mutating ``sys.path``."""
    if _FACADE_FILE is not None:
        return _FACADE_FILE.parent

    repo_scripts = Path(__file__).resolve().parents[2] / "scripts"
    if repo_scripts.is_dir():
        return repo_scripts

    try:
        import fractalpus._paths as _paths_mod  # type: ignore[import-not-found]

        get_scripts_dir = getattr(_paths_mod, "get_scripts_dir", None)
        if callable(get_scripts_dir):
            resolved = Path(get_scripts_dir())
            if resolved.is_dir():
                return resolved
        paths_file = getattr(_paths_mod, "__file__", None)
        if paths_file:
            return Path(paths_file).resolve().parent
    except Exception:
        pass

    return repo_scripts


def _facade_attr(name: str, default: Any) -> Any:
    """Resolve a monkeypatchable attribute from loaded ``jev_adapter`` facade modules.

    Checks ``sys.modules`` in order: ``scripts.jev_adapter``, ``jev_adapter``,
    ``fractalpus.jev_adapter``. If any loaded module defines ``name`` with an
    object distinct from ``default``, returns that object; otherwise returns
    ``default``.
    """
    for mod_name in _FACADE_MODULE_NAMES:
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, name):
            val = getattr(mod, name)
            if val is not default:
                return val
    return default
