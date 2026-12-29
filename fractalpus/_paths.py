"""Path resolution and single-instance script loader for Fractalpus (stdlib only)."""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType

_PKG_DIR = Path(__file__).resolve().parent


def _has_plugin_markers(path: Path) -> bool:
    return (path / "fractalpus.config.json").is_file() or (path / "pcp").is_dir()


def _has_full_plugin_markers(path: Path) -> bool:
    return (path / "fractalpus.config.json").is_file() and (path / "scripts").is_dir()


def get_plugin_root() -> Path:
    """Resolve the active Fractalpus plugin root directory.

    Precedence:
      1. `FRACTALPUS_ROOT` or `PLUGIN_ROOT` env var (if set and contains plugin markers).
      2. Bundled wheel payload (`fractalpus/_plugin_root`).
      3. Repo checkout / editable install (`<pkg_dir>/..`).
      4. Legacy wheel data-files share dir (`<sys.prefix>/share/fractalpus`).
      5. Fallback (`<pkg_dir>/..`).
    """
    for env_key in ("FRACTALPUS_ROOT", "PLUGIN_ROOT"):
        env_root = os.environ.get(env_key, "").strip()
        if env_root:
            candidate = Path(env_root).expanduser()
            if _has_plugin_markers(candidate):
                return candidate

    bundled = _PKG_DIR / "_plugin_root"
    if _has_full_plugin_markers(bundled):
        return bundled

    checkout = _PKG_DIR.parent
    if _has_full_plugin_markers(checkout):
        return checkout

    legacy_share = Path(sys.prefix) / "share" / "fractalpus"
    if _has_plugin_markers(legacy_share):
        return legacy_share

    return checkout


def get_scripts_dir() -> Path:
    """Return the active plugin `scripts/` directory."""
    return get_plugin_root() / "scripts"


def get_hooks_dir() -> Path:
    """Return the active plugin `hooks/` directory."""
    return get_plugin_root() / "hooks"


def load_plugin_script(module_name: str, *, alias: str | None = None) -> ModuleType:
    """Load `<plugin_root>/scripts/<module_name>.py` with single-instance identity.

    Appends the resolved scripts directory to `sys.path` (without prepending at
    index 0) so bare sibling imports inside runtime scripts (`import
    config_loader`, `import pcp_engine`, `import gh_board`) resolve to the same
    single module instances without shadowing stdlib or installed packages.
    """
    scripts_dir = get_scripts_dir()
    script_path = (scripts_dir / f"{module_name}.py").resolve()
    if not script_path.is_file():
        raise ImportError(f"Fractalpus script module not found: {script_path}")

    scripts_dir_str = str(scripts_dir)
    if scripts_dir_str not in sys.path:
        sys.path.append(scripts_dir_str)

    existing = sys.modules.get(module_name)
    if existing is not None:
        existing_file = getattr(existing, "__file__", None)
        if existing_file:
            try:
                if Path(existing_file).resolve() == script_path:
                    if alias:
                        sys.modules[alias] = existing
                    return existing
            except OSError:
                pass

    spec = importlib.util.spec_from_file_location(module_name, script_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not create module spec for {script_path}")

    mod = importlib.util.module_from_spec(spec)
    prev_mod = sys.modules.get(module_name)
    prev_alias = sys.modules.get(alias) if alias else None
    sys.modules[module_name] = mod
    if alias:
        sys.modules[alias] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        if prev_mod is None:
            sys.modules.pop(module_name, None)
        else:
            sys.modules[module_name] = prev_mod
        if alias:
            if prev_alias is None:
                sys.modules.pop(alias, None)
            else:
                sys.modules[alias] = prev_alias
        raise

    return mod
