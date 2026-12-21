"""Fractalpus Python package — collision-free namespace and self-contained wheel."""
from __future__ import annotations

import importlib
import importlib.metadata
import json
import re
import sys
from pathlib import Path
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


def _read_version_from_plugin_json(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        ver = data.get("version")
        if isinstance(ver, str) and ver.strip():
            return ver.strip()
    except Exception:
        pass
    return None


def _read_version_from_pyproject(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        raw = path.read_text(encoding="utf-8")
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
    pkg_dir = Path(__file__).resolve().parent
    repo_dir = pkg_dir.parent

    # 1. Bundled wheel payload (_plugin_root/plugin.json).
    ver = _read_version_from_plugin_json(pkg_dir / "_plugin_root" / "plugin.json")
    if ver:
        return ver

    # 2. Local source checkout plugin.json (beats stale editable dist-info).
    ver = _read_version_from_plugin_json(repo_dir / "plugin.json")
    if ver:
        return ver

    # 3. Local source checkout pyproject.toml ([project].version).
    ver = _read_version_from_pyproject(repo_dir / "pyproject.toml")
    if ver:
        return ver

    # 4. Installed distribution metadata fallback.
    try:
        return importlib.metadata.version("fractalpus")
    except importlib.metadata.PackageNotFoundError:
        return "0.0.0"


__version__: str = _resolve_version()


def __getattr__(name: str) -> Any:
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
