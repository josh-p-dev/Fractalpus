#!/usr/bin/env python3
"""Pure-stdlib CLI entrypoint for the Fractalpus friction-to-PR pipeline."""

from __future__ import annotations

from collections.abc import Sequence
import importlib.util
from pathlib import Path
import sys
from types import ModuleType


def _ensure_package(pkg_name: str, pkg_dir: Path) -> ModuleType:
    existing = sys.modules.get(pkg_name)
    if existing is not None:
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
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(pkg_name, None)
            raise
        return module
    pkg = ModuleType(pkg_name)
    pkg.__path__ = [str(pkg_dir)]
    pkg.__package__ = pkg_name
    sys.modules[pkg_name] = pkg
    return pkg


def _load_arena_module(mod_name: str) -> ModuleType:
    full_name = f"fractalpus.arena.{mod_name}"
    existing = sys.modules.get(full_name)
    if existing is not None:
        return existing

    repo_root = Path(__file__).resolve().parent.parent
    pkg_dir = repo_root / "fractalpus"
    arena_dir = pkg_dir / "arena"
    target = arena_dir / f"{mod_name}.py"
    if not target.is_file():
        raise ModuleNotFoundError(f"No module named {full_name!r}", name=full_name)

    root_pkg = _ensure_package("fractalpus", pkg_dir)
    pkg_path = getattr(root_pkg, "__path__", None)
    if isinstance(pkg_path, list) and str(pkg_dir) not in pkg_path:
        pkg_path.append(str(pkg_dir))
    if "fractalpus.arena" not in sys.modules:
        arena_pkg = ModuleType("fractalpus.arena")
        arena_pkg.__path__ = [str(arena_dir)]
        arena_pkg.__package__ = "fractalpus.arena"
        sys.modules["fractalpus.arena"] = arena_pkg
        setattr(root_pkg, "arena", arena_pkg)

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
    setattr(sys.modules["fractalpus.arena"], mod_name, module)
    return module


def main(argv: Sequence[str] | None = None) -> int:
    """Invoke ``fractalpus.arena.friction_to_pr.main`` and return its exit code."""
    try:
        from fractalpus.arena.friction_to_pr import main as arena_main
    except ModuleNotFoundError as exc:
        if exc.name not in {
            "fractalpus",
            "fractalpus.arena",
            "fractalpus.arena.friction_to_pr",
        }:
            raise
        arena_main = _load_arena_module("friction_to_pr").main

    return int(arena_main(argv))


if __name__ == "__main__":
    raise SystemExit(main())
