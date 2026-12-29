"""Jev 1.16.0 Pack Optimizer & Auto-Tuner package (Jevception SS-04).

Preserves 100% backwards compatibility with the sibling ``tuner.py`` module
(re-exporting all legacy symbols dynamically without modifying ``tuner.py``)
while exposing the Wave-4A autonomic tuner cells:
- ``outcome_collector``: delayed ground-truth ledger & calibration drift telemetry
- ``node_eval_harness``: 9-jaggedness-mode craft linter, autofixer & blinded evaluator
- ``promotion_manager``: SHA-256 shadow-canary promotion & atomic N-1 rollback
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from types import ModuleType
from typing import Any

from . import node_eval_harness, outcome_collector, promotion_manager  # noqa: F401
from .node_eval_harness import (  # noqa: F401
    JAGGEDNESS_MODES,
    AutofixResult,
    BlindedEvalResult,
    JaggednessFinding,
    LintReport,
    autofix_pack_jaggedness,
    evaluate_pack_blinded,
    lint_pack_jaggedness,
)
from .outcome_collector import (  # noqa: F401
    DecisionRecord,
    OutcomeCollector,
    ReconciliationReceipt,
    compute_brier_score,
    compute_ece,
)
from .promotion_manager import (  # noqa: F401
    PromotionDecision,
    PromotionManager,
    PromotionRecord,
    compute_pack_hash,
)

_LEGACY_MODULE_NAME = "fractalpus.jev_cells._tuner_legacy"
_LEGACY_PATH = Path(__file__).resolve().parent.parent / "tuner.py"


def _load_legacy_tuner() -> ModuleType:
    existing = sys.modules.get(_LEGACY_MODULE_NAME)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(_LEGACY_MODULE_NAME, _LEGACY_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load legacy tuner module from {_LEGACY_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[_LEGACY_MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


_legacy_tuner = _load_legacy_tuner()

_LEGACY_EXPORTS: list[str] = []
for _attr_name, _attr_val in vars(_legacy_tuner).items():
    if _attr_name.startswith("__") and _attr_name.endswith("__"):
        continue
    if _attr_name not in globals():
        globals()[_attr_name] = _attr_val
    _LEGACY_EXPORTS.append(_attr_name)


def __getattr__(name: str) -> Any:
    if hasattr(_legacy_tuner, name):
        return getattr(_legacy_tuner, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = sorted(
    set(_LEGACY_EXPORTS)
    | {
        "AutofixResult",
        "BlindedEvalResult",
        "DecisionRecord",
        "JAGGEDNESS_MODES",
        "JaggednessFinding",
        "LintReport",
        "OutcomeCollector",
        "PromotionDecision",
        "PromotionManager",
        "PromotionRecord",
        "ReconciliationReceipt",
        "autofix_pack_jaggedness",
        "compute_brier_score",
        "compute_ece",
        "compute_pack_hash",
        "evaluate_pack_blinded",
        "lint_pack_jaggedness",
        "node_eval_harness",
        "outcome_collector",
        "promotion_manager",
    }
)
