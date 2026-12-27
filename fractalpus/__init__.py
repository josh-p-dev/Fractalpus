"""Fractalpus Python package — collision-free namespace and self-contained wheel."""
from __future__ import annotations

import importlib
import json
import os
import re
import sys
from typing import Any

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
    "public_api",
    "API_VERSION",
    "PUBLIC_API_SYMBOLS",
    "OrgHealthSnapshot",
    "MigrationReport",
    "OnboardingReport",
    "FractalpusOrg",
    "quick_onboard",
    "migrate_repo_schema",
]

_LAZY_SUBMODULES = frozenset(
    {
        "cli",
        "org_bus",
        "gh_board",
        "config_loader",
        "migrations",
        "hooks",
        "public_api",
    }
)

_PATHS_EXPORTS = frozenset(
    {
        "get_plugin_root",
        "get_scripts_dir",
        "get_hooks_dir",
    }
)

_PUBLIC_API_EXPORTS = frozenset(
    {
        "API_VERSION",
        "PUBLIC_API_SYMBOLS",
        "OrgHealthSnapshot",
        "MigrationReport",
        "OnboardingReport",
        "FractalpusOrg",
        "quick_onboard",
        "migrate_repo_schema",
    }
)


def _read_version_from_plugin_json(path: str) -> str | None:
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        ver = data.get("version")
        if isinstance(ver, str) and ver.strip():
            return ver.strip()
    except Exception:
        pass
    return None


def _read_version_from_pyproject(path: str) -> str | None:
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            raw = fh.read()
    except OSError:
        return None
    try:
        import tomllib  # type: ignore[import-not-found]

        data = tomllib.loads(raw)
        project = data.get("project")
        if isinstance(project, dict):
            ver = project.get("version")
            if isinstance(ver, str) and ver.strip():
                return ver.strip()
    except Exception:
        pass
    in_project = False
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_project = stripped == "[project]"
            continue
        if in_project:
            m = re.match(r'^version\s*=\s*["\']([^"\']+)["\']\s*$', stripped)
            if m:
                return m.group(1).strip()
    return None


def _resolve_version() -> str:
    pkg_dir = os.path.dirname(os.path.realpath(__file__))
    repo_dir = os.path.dirname(pkg_dir)

    # 1. Bundled wheel payload (_plugin_root/plugin.json).
    ver = _read_version_from_plugin_json(os.path.join(pkg_dir, "_plugin_root", "plugin.json"))
    if ver:
        return ver

    # 2. Local source checkout plugin.json (beats stale editable dist-info).
    ver = _read_version_from_plugin_json(os.path.join(repo_dir, "plugin.json"))
    if ver:
        return ver

    # 3. Local source checkout pyproject.toml ([project].version).
    ver = _read_version_from_pyproject(os.path.join(repo_dir, "pyproject.toml"))
    if ver:
        return ver

    # 4. Installed distribution metadata fallback.
    try:
        import importlib.metadata as _importlib_metadata

        return _importlib_metadata.version("fractalpus")
    except Exception:
        return "0.0.0"


__version__: str = _resolve_version()


def __getattr__(name: str) -> Any:
    if name in _PATHS_EXPORTS:
        paths_mod = importlib.import_module(f"{__name__}._paths")
        val = getattr(paths_mod, name)
        globals()[name] = val
        return val
    if name in _LAZY_SUBMODULES:
        fullname = f"{__name__}.{name}"
        importlib.import_module(fullname)
        mod = sys.modules[fullname]
        globals()[name] = mod
        return mod
    if name in _PUBLIC_API_EXPORTS:
        pub_mod = importlib.import_module(f"{__name__}.public_api")
        val = getattr(pub_mod, name)
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
