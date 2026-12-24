# WAVE2-DELETE-SHIM: moved to benchmarks/rsi/closed_loop_org_benchmark.py
"""Deprecated shim; import from ``benchmarks.rsi.closed_loop_org_benchmark``."""
import importlib.util as _iu, sys as _sys
from pathlib import Path as _P

_MOD_NAME = "benchmarks.rsi.closed_loop_org_benchmark"
_mod = _sys.modules.get(_MOD_NAME)
if _mod is None:
    _spec = _iu.spec_from_file_location(_MOD_NAME, _P(__file__).resolve().parents[1] / "benchmarks/rsi/closed_loop_org_benchmark.py")
    assert _spec is not None and _spec.loader is not None
    _mod = _iu.module_from_spec(_spec)
    _sys.modules[_MOD_NAME] = _mod
    _spec.loader.exec_module(_mod)
_sys.modules[__name__] = _mod
