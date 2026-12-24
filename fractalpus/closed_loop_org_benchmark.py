# WAVE2-DELETE-SHIM: moved to benchmarks/rsi/closed_loop_org_benchmark.py
"""Deprecated shim; import from ``benchmarks.rsi.closed_loop_org_benchmark``."""

import importlib as _importlib
import sys as _sys

_mod = _importlib.import_module("benchmarks.rsi.closed_loop_org_benchmark")
_sys.modules[__name__] = _mod
