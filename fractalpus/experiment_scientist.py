# WAVE2-DELETE-SHIM: Consolidated into fractalpus.rsi.experiment.
"""Deprecated shim; import from ``fractalpus.rsi.experiment``."""

from __future__ import annotations

from fractalpus.evolve_engine import promote_winner
from fractalpus.rsi.experiment import (
    VALID_VERDICTS, ExperimentReceipt, ExperimentScientist,
    PreRegisteredHypothesis, _default_score, _load_benchmark_input, main,
)

__all__ = [
    "VALID_VERDICTS", "PreRegisteredHypothesis", "ExperimentReceipt",
    "ExperimentScientist", "_load_benchmark_input", "_default_score", "main",
    "promote_winner",
]

if __name__ == "__main__":
    raise SystemExit(main())
