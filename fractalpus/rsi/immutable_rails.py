"""Fail-closed immutable safety rails guard (exit code 3) for RSI mutations."""

from __future__ import annotations

from fractalpus.rsi import immutable_rails_cells as _cells

rails_facade = _cells.rails_facade

__all__ = list(_cells.__all__)

globals().update({name: getattr(_cells, name) for name in _cells.__all__})

main = _cells.main

if __name__ == "__main__":
    raise SystemExit(main())
