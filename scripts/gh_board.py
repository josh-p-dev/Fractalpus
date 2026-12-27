"""Portable Jira-grade GitHub Issues, Native Sub-Issues (Epics) & Projects v2 CLI for Fractalpus.

Thin compatibility facade over dynamically discovered cells in
``fractalpus.board_cells``. Preserves 100% of public and private symbol
exports, monkeypatch propagation, CLI behavior, and zero-``PYTHONPATH``
execution (both in-repo and inside an isolated installed wheel).
"""
from __future__ import annotations

# ruff: noqa: F822

import importlib.util
import pathlib
import sys
from typing import Any

_THIS_DIR = pathlib.Path(__file__).resolve().parent


def _unify_gh_board_module_aliases() -> None:
    """Keep ``scripts.gh_board`` and ``gh_board`` bound to one module object."""
    if __name__ not in ("scripts.gh_board", "gh_board"):
        return
    current_mod = sys.modules.get(__name__)
    if current_mod is None:
        return
    sys.modules.setdefault("scripts.gh_board", current_mod)
    sys.modules.setdefault("gh_board", current_mod)
    # A cached dotted alias bypasses Python's normal parent binding.
    try:
        import scripts
    except ModuleNotFoundError as exc:
        if exc.name != "scripts":
            raise
        # Standalone wheel with only the scripts directory on sys.path.
        return
    scripts.gh_board = current_mod


_unify_gh_board_module_aliases()


def _load_pkg_init(pkg_name: str, init_path: pathlib.Path) -> Any:
    """Load a ``fractalpus.*`` package by file path when ``PYTHONPATH=""``."""
    existing = sys.modules.get(pkg_name)
    if existing is not None:
        existing_file = getattr(existing, "__file__", None)
        if existing_file and pathlib.Path(existing_file).resolve() == init_path.resolve():
            return existing
    spec = importlib.util.spec_from_file_location(
        pkg_name,
        str(init_path),
        submodule_search_locations=[str(init_path.parent)],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not create module spec for {init_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[pkg_name] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(pkg_name, None)
        raise
    return mod


def _bootstrap_board_cells() -> Any:
    """Bootstrap ``fractalpus.board_cells`` with active facade binding."""
    repo_root = _THIS_DIR.parent
    fp_init = repo_root / "fractalpus" / "__init__.py"
    try:
        if fp_init.is_file() and "fractalpus" not in sys.modules:
            _load_pkg_init("fractalpus", fp_init)
        import fractalpus.board_cells as cells_mod
    except ModuleNotFoundError as exc:
        if exc.name != "fractalpus._paths":
            raise
        # A partial wheel can still load the cells beside its _plugin_root.
        pkg_dir = fp_init.parent if fp_init.is_file() else repo_root.parent
        cells_mod = _load_pkg_init("fractalpus.board_cells", pkg_dir / "board_cells" / "__init__.py")

    cells_mod.set_facade_module(sys.modules.get(__name__))
    try:
        cells_mod.load_cell("_common")
    except (ImportError, ModuleNotFoundError) as exc:
        if exc.name not in {"fractalpus.subprocess_utils", "fractalpus._paths"}:
            raise
        import os
        from types import ModuleType

        def windows_silent_subprocess_kwargs() -> dict[str, int]:
            return {"creationflags": 0x08000000} if os.name == "nt" else {}

        # Only _common needs the optional helper. Keep its fallback local to this import.
        name = "fractalpus.subprocess_utils"
        fallback = ModuleType(name)
        fallback.windows_silent_subprocess_kwargs = windows_silent_subprocess_kwargs
        if sys.modules.setdefault(name, fallback) is not fallback:
            raise
        try:
            cells_mod.load_cell("_common")
        finally:
            if sys.modules.get(name) is fallback:
                del sys.modules[name]
    return cells_mod


_CELLS_MOD = _bootstrap_board_cells()

# Re-export all discovered cell symbols onto the facade namespace so direct
# attribute access, ``from gh_board import ...``, ``dir(gh_board)``, and
# monkeypatching behave identically to the pre-split monolith.
_SKIP_EXPORTS = frozenset({
    "__name__",
    "__doc__",
    "__package__",
    "__loader__",
    "__spec__",
    "__file__",
    "__cached__",
    "__builtins__",
    "__all__",
})
for _cell_stem in [
    s for s in _CELLS_MOD.discover_cell_names(include_private=True) if s.startswith("_")
] + _CELLS_MOD.discover_cell_names(include_private=False):
    _cell_mod = _CELLS_MOD.load_cell(_cell_stem)
    for _sym_name, _sym_val in vars(_cell_mod).items():
        if _sym_name in _SKIP_EXPORTS:
            continue
        globals().setdefault(_sym_name, _sym_val)


def __getattr__(name: str) -> Any:
    return _CELLS_MOD.resolve_symbol(name)


def __dir__() -> list[str]:
    return sorted(set(globals().keys()) | set(_CELLS_MOD.list_exported_symbols()))


# Preserve the monolith's wildcard surface, excluding new cell/bootstrap helpers.
__all__ = sorted(
    name for name in globals()
    if not name.startswith("_")
    and name not in {"Callable", "Iterator", "get_facade_module", "set_facade_module"}
)

main = _CELLS_MOD.resolve_symbol("main")

if __name__ == "__main__":
    raise SystemExit(main())
