"""Hooks path helpers for Fractalpus (does not eagerly execute hook scripts)."""
from __future__ import annotations

from pathlib import Path

from .._paths import get_hooks_dir

__all__ = ["get_hooks_dir", "get_hook_path", "list_hooks"]


def get_hook_path(name: str) -> Path:
    """Return the path to a hook script in the active plugin `hooks/` directory."""
    if not name or "/" in name or "\\" in name or name in (".", "..") or Path(name).name != name:
        raise ValueError(f"Invalid hook name: {name!r}")
    filename = name if name.endswith(".py") else f"{name}.py"
    if filename.startswith((".", "_")):
        raise ValueError(f"Invalid hook name: {name!r}")
    return get_hooks_dir() / filename


def list_hooks() -> list[str]:
    """Return sorted hook script filenames in the active plugin `hooks/` directory."""
    hooks_dir = get_hooks_dir()
    if not hooks_dir.is_dir():
        return []
    return sorted(
        p.name
        for p in hooks_dir.iterdir()
        if p.is_file() and p.suffix == ".py" and not p.name.startswith("_")
    )
