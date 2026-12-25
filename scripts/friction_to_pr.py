#!/usr/bin/env python3
"""Pure-stdlib CLI entrypoint for the Fractalpus friction-to-PR pipeline."""

from __future__ import annotations

from collections.abc import Sequence
import importlib.util
from pathlib import Path
import sys
from types import ModuleType


def _module_is_under(module: ModuleType, root_dir: Path) -> bool:
    resolved_root = root_dir.resolve()
    candidates: list[Path] = []
    mod_file = getattr(module, "__file__", None)
    if mod_file:
        candidates.append(Path(mod_file).resolve())
    mod_paths = getattr(module, "__path__", None)
    if mod_paths:
        candidates.extend(Path(entry).resolve() for entry in mod_paths)
    return any(cand == resolved_root or resolved_root in cand.parents for cand in candidates)


def _evict_stale_fractalpus(pkg_dir: Path) -> None:
    root_mod = sys.modules.get("fractalpus")
    if root_mod is None:
        return
    arena_mod = sys.modules.get("fractalpus.arena")
    root_ok = _module_is_under(root_mod, pkg_dir)
    arena_ok = arena_mod is None or _module_is_under(arena_mod, pkg_dir / "arena")
    if root_ok and arena_ok:
        return
    stale = [name for name in list(sys.modules) if name == "fractalpus" or name.startswith("fractalpus.")]
    for name in stale:
        sys.modules.pop(name, None)


def _ensure_package(pkg_name: str, pkg_dir: Path) -> ModuleType:
    existing = sys.modules.get(pkg_name)
    if existing is not None and _module_is_under(existing, pkg_dir):
        return existing
    init_py = pkg_dir / "__init__.py"
    if not init_py.is_file():
        raise ImportError(f"Missing package initializer for {pkg_name}: {init_py}")
    spec = importlib.util.spec_from_file_location(
        pkg_name,
        init_py,
        submodule_search_locations=[str(pkg_dir)],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load package {pkg_name} from {init_py}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[pkg_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(pkg_name, None)
        raise
    return module


def _load_arena_module(mod_name: str, repo_root: Path | None = None) -> ModuleType:
    root = repo_root if repo_root is not None else Path(__file__).resolve().parent.parent
    full_name = f"fractalpus.arena.{mod_name}"
    pkg_dir = root / "fractalpus"
    arena_dir = pkg_dir / "arena"
    target = arena_dir / f"{mod_name}.py"
    _evict_stale_fractalpus(pkg_dir)
    _ensure_package("fractalpus", pkg_dir)
    arena_pkg = _ensure_package("fractalpus.arena", arena_dir)

    existing = sys.modules.get(full_name)
    if existing is not None and _module_is_under(existing, arena_dir):
        return existing
    spec = importlib.util.spec_from_file_location(full_name, target)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load module {full_name} from {target}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(full_name, None)
        raise
    setattr(arena_pkg, mod_name, module)
    return module


def main(argv: Sequence[str] | None = None) -> int:
    """Invoke ``fractalpus.arena.friction_to_pr.main`` and return its exit code."""
    repo_root = Path(__file__).resolve().parent.parent
    sibling_target = repo_root / "fractalpus" / "arena" / "friction_to_pr.py"
    if sibling_target.is_file():
        arena_main = _load_arena_module("friction_to_pr", repo_root).main
    else:
        from fractalpus.arena.friction_to_pr import main as arena_main

    return int(arena_main(argv))


if __name__ == "__main__":
    raise SystemExit(main())
