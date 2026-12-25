#!/usr/bin/env python3
"""Standalone CLI wrapper for Fractalpus SingularityArena."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType


def _is_module_within(mod: ModuleType, expected_dir: Path) -> bool:
    """Return True if ``mod`` originates from inside ``expected_dir``."""
    try:
        expected_resolved = expected_dir.resolve()
        mod_file = getattr(mod, "__file__", None)
        if mod_file:
            return Path(mod_file).resolve().is_relative_to(expected_resolved)
        mod_path = getattr(mod, "__path__", None)
        if mod_path:
            paths = list(mod_path)
            return bool(paths) and all(
                Path(p).resolve().is_relative_to(expected_resolved) for p in paths
            )
    except (OSError, TypeError, ValueError):
        return False
    return False


def _restore_fractalpus_modules(snapshot: dict[str, ModuleType]) -> None:
    """Restore snapshotted ``fractalpus`` entries in ``sys.modules``."""
    for name in list(sys.modules):
        if name == "fractalpus" or name.startswith("fractalpus."):
            sys.modules.pop(name, None)
    sys.modules.update(snapshot)


def _load_package_from_dir(pkg_name: str, pkg_dir: Path) -> ModuleType:
    """Load a package (or synthetic namespace package) from ``pkg_dir``."""
    existing = sys.modules.get(pkg_name)
    if existing is not None and _is_module_within(existing, pkg_dir):
        return existing
    init_py = pkg_dir / "__init__.py"
    if init_py.is_file():
        spec = importlib.util.spec_from_file_location(
            pkg_name,
            init_py,
            submodule_search_locations=[str(pkg_dir)],
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not load package {pkg_name} from {init_py}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[pkg_name] = module
        spec.loader.exec_module(module)
        return module
    pkg = ModuleType(pkg_name)
    pkg.__path__ = [str(pkg_dir)]
    pkg.__package__ = pkg_name
    sys.modules[pkg_name] = pkg
    return pkg


def _load_arena_module(mod_name: str) -> ModuleType:
    full_name = f"fractalpus.arena.{mod_name}"
    repo_root = Path(__file__).resolve().parent.parent
    pkg_dir = repo_root / "fractalpus"
    arena_dir = pkg_dir / "arena"
    target = arena_dir / f"{mod_name}.py"
    if not target.is_file():
        raise ModuleNotFoundError(f"No module named {full_name!r}", name=full_name)

    existing_root = sys.modules.get("fractalpus")
    existing_arena = sys.modules.get("fractalpus.arena")
    existing_mod = sys.modules.get(full_name)
    if (
        existing_root is not None
        and _is_module_within(existing_root, pkg_dir)
        and existing_arena is not None
        and _is_module_within(existing_arena, arena_dir)
        and existing_mod is not None
        and _is_module_within(existing_mod, arena_dir)
    ):
        return existing_mod

    snapshot: dict[str, ModuleType] = {
        name: mod
        for name, mod in sys.modules.items()
        if name == "fractalpus" or name.startswith("fractalpus.")
    }
    restore_arena_attr = False
    had_arena_attr = False
    old_arena_attr: object = None
    try:
        if existing_root is None or not _is_module_within(existing_root, pkg_dir):
            for name in list(sys.modules):
                if name == "fractalpus" or name.startswith("fractalpus."):
                    sys.modules.pop(name, None)
            root_pkg = _load_package_from_dir("fractalpus", pkg_dir)
        else:
            root_pkg = existing_root
            restore_arena_attr = True
            had_arena_attr = hasattr(root_pkg, "arena")
            old_arena_attr = getattr(root_pkg, "arena", None)

        arena_now = sys.modules.get("fractalpus.arena")
        if arena_now is None or not _is_module_within(arena_now, arena_dir):
            for name in list(sys.modules):
                if name == "fractalpus.arena" or name.startswith("fractalpus.arena."):
                    sys.modules.pop(name, None)
            arena_pkg = _load_package_from_dir("fractalpus.arena", arena_dir)
            setattr(root_pkg, "arena", arena_pkg)
        else:
            arena_pkg = arena_now

        loaded = sys.modules.get(full_name)
        if loaded is not None and _is_module_within(loaded, arena_dir):
            setattr(arena_pkg, mod_name, loaded)
            return loaded

        spec = importlib.util.spec_from_file_location(full_name, target)
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not load module {full_name} from {target}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[full_name] = module
        spec.loader.exec_module(module)
        setattr(arena_pkg, mod_name, module)
        return module
    except BaseException:
        _restore_fractalpus_modules(snapshot)
        if restore_arena_attr and existing_root is not None:
            if had_arena_attr:
                setattr(existing_root, "arena", old_arena_attr)
            else:
                try:
                    delattr(existing_root, "arena")
                except AttributeError:
                    pass
        raise


_SIBLING_TARGET = (
    Path(__file__).resolve().parent.parent
    / "fractalpus"
    / "arena"
    / "singularity_arena.py"
)
if _SIBLING_TARGET.is_file():
    main = _load_arena_module("singularity_arena").main
else:
    from fractalpus.arena.singularity_arena import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
