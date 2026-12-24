"""Module entrypoint for `python -m fractalpus.rsi`."""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
