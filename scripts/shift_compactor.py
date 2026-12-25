#!/usr/bin/env python3
"""Standalone CLI wrapper for fractalpus.consolidation.shift_compactor."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from typing import Any


def _is_module_under(mod: Any, base_dir: Path) -> bool:
    """Return True when *mod* resolves inside *base_dir*."""
    base_resolved = base_dir.resolve()
    mod_file = getattr(mod, "__file__", None)
    if mod_file:
        try:
            Path(mod_file).resolve().relative_to(base_resolved)
            return True
        except (OSError, ValueError):
            return False
    mod_paths = getattr(mod, "__path__", None)
    if mod_paths:
        for entry in mod_paths:
            try:
                Path(entry).resolve().relative_to(base_resolved)
                return True
            except (OSError, ValueError):
                continue
    return False


def _load_checkout_module(
    module_name: str,
    file_path: Path,
    *,
    search_locations: list[str] | None = None,
) -> Any:
    """Load a checkout module or package via spec_from_file_location."""
    existing = sys.modules.get(module_name)
    if existing is not None:
        existing_file = getattr(existing, "__file__", None)
        if existing_file and Path(existing_file).resolve() == file_path.resolve():
            return existing
    spec = importlib.util.spec_from_file_location(
        module_name,
        str(file_path),
        submodule_search_locations=search_locations,
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {module_name} from {file_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _load_checkout_main() -> Any:
    """Prefer sibling checkout shift_compactor.main without mutating sys.path."""
    repo_root = Path(__file__).resolve().parent.parent
    pkg_dir = repo_root / "fractalpus"
    consol_dir = pkg_dir / "consolidation"
    pkg_init = pkg_dir / "__init__.py"
    consol_init = consol_dir / "__init__.py"
    target_name = "fractalpus.consolidation.shift_compactor"
    target_path = consol_dir / "shift_compactor.py"

    if not (target_path.is_file() and pkg_init.is_file() and consol_init.is_file()):
        from fractalpus.consolidation.shift_compactor import main as installed_main

        return installed_main

    pkg_dir_resolved = pkg_dir.resolve()
    consol_dir_resolved = consol_dir.resolve()
    target_path_resolved = target_path.resolve()

    existing_pkg = sys.modules.get("fractalpus")
    existing_target = sys.modules.get(target_name)
    if (
        existing_pkg is not None
        and _is_module_under(existing_pkg, pkg_dir_resolved)
        and existing_target is not None
        and _is_module_under(existing_target, consol_dir_resolved)
    ):
        existing_file = getattr(existing_target, "__file__", None)
        if existing_file and Path(existing_file).resolve() == target_path_resolved:
            return existing_target.main

    saved_modules: dict[str, Any] = {
        name: mod
        for name, mod in list(sys.modules.items())
        if name == "fractalpus" or name.startswith("fractalpus.")
    }
    try:
        if existing_pkg is None or not _is_module_under(existing_pkg, pkg_dir_resolved):
            for name in list(saved_modules.keys()):
                sys.modules.pop(name, None)

        if "fractalpus" not in sys.modules:
            _load_checkout_module(
                "fractalpus",
                pkg_init,
                search_locations=[str(pkg_dir)],
            )

        existing_consol = sys.modules.get("fractalpus.consolidation")
        if existing_consol is None or not _is_module_under(existing_consol, consol_dir_resolved):
            for name in list(sys.modules.keys()):
                if name == "fractalpus.consolidation" or name.startswith(
                    "fractalpus.consolidation."
                ):
                    sys.modules.pop(name, None)
            _load_checkout_module(
                "fractalpus.consolidation",
                consol_init,
                search_locations=[str(consol_dir)],
            )

        target_mod = sys.modules.get(target_name)
        target_file = getattr(target_mod, "__file__", None) if target_mod is not None else None
        if not target_file or Path(target_file).resolve() != target_path_resolved:
            target_mod = _load_checkout_module(target_name, target_path)
        return target_mod.main
    except Exception:
        for name in list(sys.modules.keys()):
            if name == "fractalpus" or name.startswith("fractalpus."):
                sys.modules.pop(name, None)
        sys.modules.update(saved_modules)
        raise


main = _load_checkout_main()


if __name__ == "__main__":
    sys.exit(main())
