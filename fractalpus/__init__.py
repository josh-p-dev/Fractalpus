"""Fractalpus Python package — collision-free namespace and self-contained wheel."""
from __future__ import annotations

import os
import sys
from typing import TYPE_CHECKING, Any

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


if TYPE_CHECKING:
    __version__: str


def _read_version_from_plugin_json(path: str) -> str | None:
    if not os.path.isfile(path):
        return None
    try:
        import json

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
            import re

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


def _maybe_install_pythonw_silent_popen_guard(
    *,
    executable: str | None = None,
    platform_name: str | None = None,
) -> bool:
    """Install a process-wide silent Popen guard when running under pythonw.exe on Windows."""
    eff_os = os.name if platform_name is None else platform_name
    if eff_os != "nt":
        return False
    exe = sys.executable if executable is None else executable
    if str(exe or "").replace("\\", "/").rsplit("/", 1)[-1].lower() != "pythonw.exe":
        return False
    if os.environ.get(
        "FRACTALPUS_DISABLE_DAEMON_SILENT_SUBPROCESS", ""
    ).strip().lower() in {"1", "true", "yes", "on"}:
        return False

    import subprocess as _sp

    if getattr(_sp.Popen, "_fractalpus_silent_guard", False):
        return True

    _create_no_window = 0x08000000
    _detached_process = 0x00000008
    _create_new_console = 0x00000010
    _startf_useshowwindow = int(getattr(_sp, "STARTF_USESHOWWINDOW", 0x00000001))
    _sw_hide = int(getattr(_sp, "SW_HIDE", 0))

    def _apply(kwargs: dict[str, Any]) -> None:
        allow_console_window = bool(kwargs.pop("allow_console_window", False))
        if allow_console_window or os.environ.get(
            "FRACTALPUS_DISABLE_DAEMON_SILENT_SUBPROCESS", ""
        ).strip().lower() in {"1", "true", "yes", "on"}:
            return
        kwargs["creationflags"] = (
            int(kwargs.get("creationflags", 0) or 0)
            & ~(_detached_process | _create_new_console)
        ) | _create_no_window
        si = kwargs.get("startupinfo")
        if si is None and hasattr(_sp, "STARTUPINFO"):
            si = _sp.STARTUPINFO()
        if si is not None:
            si.dwFlags = int(getattr(si, "dwFlags", 0) or 0) | _startf_useshowwindow
            si.wShowWindow = _sw_hide
            kwargs["startupinfo"] = si

    current_popen = _sp.Popen
    if isinstance(current_popen, type):

        class _SilentPythonwPopen(current_popen):  # type: ignore[valid-type, misc]
            _fractalpus_silent_guard = True

            def __init__(self, *args: Any, **kwargs: Any) -> None:
                _apply(kwargs)
                super().__init__(*args, **kwargs)

        _sp.Popen = _SilentPythonwPopen  # type: ignore[misc]
    else:

        def _silent_popen_wrapper(*args: Any, **kwargs: Any) -> Any:
            _apply(kwargs)
            return current_popen(*args, **kwargs)

        _silent_popen_wrapper._fractalpus_silent_guard = True  # type: ignore[attr-defined]
        _sp.Popen = _silent_popen_wrapper  # type: ignore[misc]

    return True


_maybe_install_pythonw_silent_popen_guard()


def __getattr__(name: str) -> Any:
    if name == "__version__":
        val = _resolve_version()
        globals()["__version__"] = val
        return val
    if name in _PATHS_EXPORTS:
        import importlib

        paths_mod = importlib.import_module(f"{__name__}._paths")
        val = getattr(paths_mod, name)
        globals()[name] = val
        return val
    if name in _LAZY_SUBMODULES:
        import importlib

        fullname = f"{__name__}.{name}"
        importlib.import_module(fullname)
        mod = sys.modules[fullname]
        globals()[name] = mod
        return mod
    if name in _PUBLIC_API_EXPORTS:
        import importlib

        pub_mod = importlib.import_module(f"{__name__}.public_api")
        val = getattr(pub_mod, name)
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
