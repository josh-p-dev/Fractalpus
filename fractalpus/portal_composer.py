"""Think With Portals: cellular facade delegating to ``fractalpus.portal_composer_cells``."""

from __future__ import annotations

from fractalpus import portal_composer_cells as _cells

__all__ = list(_cells.__all__)
globals().update({name: getattr(_cells, name) for name in _cells.__all__})
main = _cells.main

if __name__ == "__main__":
    raise SystemExit(main())
