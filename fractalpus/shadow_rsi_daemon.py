# WAVE2-DELETE-SHIM
"""Backward-compat shim re-exporting from ``fractalpus.rsi.daemon``."""

import sys

from fractalpus.rsi.daemon import (
    ShadowCycleReport,
    ShadowProposal,
    ShadowRSIDaemon,
    _build_parser,
    main,
)

__all__ = [
    "ShadowCycleReport",
    "ShadowProposal",
    "ShadowRSIDaemon",
    "_build_parser",
    "main",
]

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
