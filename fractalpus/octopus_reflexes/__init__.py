"""Octopus Reflexes: fast, pure-stdlib deterministic guard organs."""

from __future__ import annotations

import importlib
from typing import Any

from fractalpus.octopus_reflexes.fast_reflex import (
    FastReflexResult,
    run_fast_edit_reflex,
)
from fractalpus.octopus_reflexes.ledger import (
    emit_organ_receipt,
    summarize_organ_ledger,
)

__all__ = [
    "emit_organ_receipt",
    "summarize_organ_ledger",
    "FastReflexResult",
    "run_fast_edit_reflex",
    "proof_reflex",
    "immune_reflex",
    "runner",
    "OctopusReflexRunner",
    "run_full_reflex_suite",
    "ProofReflexResult",
    "run_pre_pr_proof_reflex",
    "verify_proof_capsule_bundle",
    "ImmuneReflexResult",
    "run_failure_immune_reflex",
]

_LAZY_SUBMODULES: frozenset[str] = frozenset(
    {"proof_reflex", "immune_reflex", "runner"}
)

_LAZY_ATTRS: dict[str, str] = {
    "OctopusReflexRunner": "runner",
    "run_full_reflex_suite": "runner",
    "ProofReflexResult": "proof_reflex",
    "run_pre_pr_proof_reflex": "proof_reflex",
    "verify_proof_capsule_bundle": "proof_reflex",
    "ImmuneReflexResult": "immune_reflex",
    "run_failure_immune_reflex": "immune_reflex",
}


def __getattr__(name: str) -> Any:
    if name in _LAZY_SUBMODULES:
        return importlib.import_module(f"{__name__}.{name}")
    submodule_name = _LAZY_ATTRS.get(name)
    if submodule_name is not None:
        submodule = importlib.import_module(f"{__name__}.{submodule_name}")
        return getattr(submodule, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
