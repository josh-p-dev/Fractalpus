"""Fractalpus Python package — collision-free namespace and self-contained wheel."""
from __future__ import annotations

import importlib
import importlib.metadata
import json
import sys
from typing import Any

from ._paths import get_hooks_dir, get_plugin_root, get_scripts_dir

__all__ = [
    "__version__",
    "get_plugin_root",
    "get_scripts_dir",
    "get_hooks_dir",
    "cli",
    "org_bus",
    "gh_board",
    "config_loader",
    "migrations",
    "hooks",
]

_LAZY_SUBMODULES = frozenset(
    {
        "cli",
        "org_bus",
        "gh_board",
        "config_loader",
        "migrations",
        "hooks",
    }
)


def _resolve_version() -> str:
    try:
        return importlib.metadata.version("fractalpus")
    except importlib.metadata.PackageNotFoundError:
        plugin_json = get_plugin_root() / "plugin.json"
        if plugin_json.is_file():
            try:
                data = json.loads(plugin_json.read_text(encoding="utf-8"))
                ver = data.get("version")
                if isinstance(ver, str) and ver.strip():
                    return ver.strip()
            except Exception:
                pass
        return "0.0.0"


__version__: str = _resolve_version()


def __getattr__(name: str) -> Any:
    if name in _LAZY_SUBMODULES:
        fullname = f"{__name__}.{name}"
        importlib.import_module(fullname)
        mod = sys.modules[fullname]
        globals()[name] = mod
        return mod
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
