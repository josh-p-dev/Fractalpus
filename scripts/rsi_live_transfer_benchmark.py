# WAVE2-DELETE-SHIM: moved to benchmarks/rsi/rsi_live_transfer_benchmark.py
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

_TARGET = Path(__file__).resolve().parents[1] / "benchmarks" / "rsi" / "rsi_live_transfer_benchmark.py"
_MOD_NAME = "benchmarks.rsi.rsi_live_transfer_benchmark"
_mod = sys.modules.get(_MOD_NAME)
if _mod is None:
    _spec = importlib.util.spec_from_file_location(_MOD_NAME, _TARGET)
    assert _spec is not None and _spec.loader is not None
    _mod = importlib.util.module_from_spec(_spec)
    sys.modules[_MOD_NAME] = _mod
    _spec.loader.exec_module(_mod)
if __name__ == "__main__":
    raise SystemExit(_mod.main())
_SKIP = {"__name__", "__package__", "__spec__", "__file__", "__cached__", "__loader__"}
globals().update({k: v for k, v in vars(_mod).items() if k not in _SKIP})
sys.modules[__name__] = _mod
