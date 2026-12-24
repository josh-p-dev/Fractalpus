# WAVE2-DELETE-SHIM: moved to benchmarks/rsi/rsi_live_transfer_benchmark.py
from __future__ import annotations

import importlib
from pathlib import Path
import sys

_ROOT = str(Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

_mod = importlib.import_module("benchmarks.rsi.rsi_live_transfer_benchmark")
if __name__ == "__main__":
    raise SystemExit(_mod.main())
_SKIP = {"__name__", "__package__", "__spec__", "__file__", "__cached__", "__loader__"}
globals().update({k: v for k, v in vars(_mod).items() if k not in _SKIP})
sys.modules[__name__] = _mod
