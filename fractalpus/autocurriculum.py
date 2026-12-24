# WAVE2-DELETE-SHIM: moved to benchmarks/rsi/autocurriculum.py
"""Deprecated shim; import from ``benchmarks.rsi.autocurriculum``."""

import importlib as _importlib
import sys as _sys

_mod = _importlib.import_module("benchmarks.rsi.autocurriculum")
if __name__ == "__main__":
    raise SystemExit(_mod.main(_sys.argv[1:]))
_sys.modules[__name__] = _mod
