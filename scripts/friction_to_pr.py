#!/usr/bin/env python3
"""Pure-stdlib CLI entrypoint for the Fractalpus friction-to-PR pipeline."""

from __future__ import annotations

from collections.abc import Sequence
import hashlib
import importlib
import importlib.util
from pathlib import Path
import sys
import threading
from types import ModuleType

_ISOLATED_LOAD_LOCK = threading.RLock()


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


def _ensure_package(pkg_name: str, pkg_dir: Path) -> ModuleType:
    existing = sys.modules.get(pkg_name)
    if existing is not None:
        return existing
    with _ISOLATED_LOAD_LOCK:
        existing = sys.modules.get(pkg_name)
        if existing is not None:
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
        if pkg_name not in sys.modules:
            sys.modules[pkg_name] = module
            try:
                spec.loader.exec_module(module)
            except BaseException:
                if sys.modules.get(pkg_name) is module:
                    sys.modules.pop(pkg_name, None)
                raise
        return sys.modules[pkg_name]


def _load_isolated_arena_module(
    mod_name: str, pkg_dir: Path, arena_dir: Path
) -> ModuleType:
    digest = hashlib.sha1(str(pkg_dir.resolve()).encode("utf-8")).hexdigest()[:12]
    synth_root = f"_fractalpus_local_{digest}"
    synth_arena = f"{synth_root}.arena"
    with _ISOLATED_LOAD_LOCK:
        if synth_root not in sys.modules:
            root_pkg = ModuleType(synth_root)
            root_pkg.__path__ = [str(pkg_dir)]
            root_pkg.__package__ = synth_root
            sys.modules.setdefault(synth_root, root_pkg)
        if synth_arena not in sys.modules:
            arena_pkg = ModuleType(synth_arena)
            arena_pkg.__path__ = [str(arena_dir)]
            arena_pkg.__package__ = synth_arena
            sys.modules.setdefault(synth_arena, arena_pkg)
            setattr(sys.modules[synth_root], "arena", sys.modules[synth_arena])
    return importlib.import_module(f"{synth_arena}.{mod_name}")


def _load_arena_module(mod_name: str, repo_root: Path | None = None) -> ModuleType:
    full_name = f"fractalpus.arena.{mod_name}"
    if repo_root is None and "fractalpus" in sys.modules:
        return importlib.import_module(full_name)
    root = Path(repo_root).resolve() if repo_root is not None else Path(__file__).resolve().parent.parent
    pkg_dir = root / "fractalpus"
    arena_dir = pkg_dir / "arena"

    existing_root = sys.modules.get("fractalpus")
    if existing_root is not None:
        if _module_is_under(existing_root, pkg_dir):
            return importlib.import_module(full_name)
        return _load_isolated_arena_module(mod_name, pkg_dir, arena_dir)

    root_pkg = _ensure_package("fractalpus", pkg_dir)
    arena_pkg = _ensure_package("fractalpus.arena", arena_dir)
    if not hasattr(root_pkg, "arena"):
        setattr(root_pkg, "arena", arena_pkg)
    return importlib.import_module(full_name)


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
