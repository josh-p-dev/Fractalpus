# WAVE2-DELETE-SHIM: Consolidated into fractalpus.rsi.experiment.
"""Deprecated shim; import from ``fractalpus.rsi.experiment``."""

from __future__ import annotations

import sys

from fractalpus.rsi.experiment import (
    AnytimeConfig, AnytimeScientist, BettingEProcess, ScientistCycleReceipt,
    StoppedEBHController, VerdictType, _require_finite_float, _run_self_test, main,
)

__all__ = [
    "VerdictType", "AnytimeConfig", "BettingEProcess", "StoppedEBHController",
    "ScientistCycleReceipt", "AnytimeScientist", "_run_self_test",
    "_require_finite_float", "main",
]

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
