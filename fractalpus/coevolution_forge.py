# WAVE2-DELETE-SHIM: moved to benchmarks/rsi/coevolution_forge.py
"""Deprecated shim; import from ``benchmarks.rsi.coevolution_forge``."""

import importlib as _importlib
import sys as _sys

_mod = _importlib.import_module("benchmarks.rsi.coevolution_forge")
if __name__ == "__main__":
    raise SystemExit(_mod.main())
_sys.modules[__name__] = _mod
