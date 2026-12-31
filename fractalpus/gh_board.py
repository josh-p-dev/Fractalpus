"""Direct facade wiring for ``fractalpus.board_cells``."""
from __future__ import annotations

import sys as _sys
from typing import Any as _Any

from fractalpus import board_cells as _board_cells
from fractalpus.board_cells import cli as _board_cli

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


main = _board_cli.main


def __getattr__(name: str) -> _Any:
    return _board_cells.resolve_symbol(name)


def __dir__() -> list[str]:
    return sorted(set(globals().keys()) | set(_board_cells.list_exported_symbols()))


_existing_facade = _board_cells.get_facade_module()
if _existing_facade is not None and __name__ != "__main__":
    _sys.modules[__name__] = _existing_facade
    _parent_pkg = _sys.modules.get("fractalpus")
    if _parent_pkg is not None:
        setattr(_parent_pkg, "gh_board", _existing_facade)
else:
    for _cell_stem in [
        s for s in _board_cells.discover_cell_names(include_private=True) if s.startswith("_")
    ] + _board_cells.discover_cell_names(include_private=False):
        _cell_mod = _board_cells.load_cell(_cell_stem)
        for _sym_name, _sym_val in vars(_cell_mod).items():
            if _sym_name in _SKIP_EXPORTS:
                continue
            globals().setdefault(_sym_name, _sym_val)

    __all__ = sorted(
        name
        for name in globals()
        if not name.startswith("_")
        and name not in {"Callable", "Iterator", "get_facade_module", "set_facade_module"}
    )

    _self = _sys.modules.get(__name__)
    _board_cells.set_facade_module(_self)
    if _self is not None and __name__ != "__main__":
        _sys.modules.setdefault("gh_board", _self)
        _existing_scripts = _sys.modules.get("scripts")
        if _existing_scripts is not None:
            _existing_scripts_file = getattr(_existing_scripts, "__file__", None)
            if _existing_scripts_file:
                try:
                    from pathlib import Path as _Path

                    from fractalpus._paths import get_scripts_dir as _get_scripts_dir

                    if _Path(_existing_scripts_file).resolve().parent == _get_scripts_dir().resolve():
                        _sys.modules.setdefault("scripts.gh_board", _self)
                        _existing_scripts.gh_board = _self
                except OSError:
                    pass


if __name__ == "__main__":
    raise SystemExit(main())
