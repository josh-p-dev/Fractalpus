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
]

_LAZY_SUBMODULES: frozenset[str] = frozenset(
    {"proof_reflex", "immune_reflex", "runner"}
)


def __getattr__(name: str) -> Any:
    if name in _LAZY_SUBMODULES:
        return importlib.import_module(f"{__name__}.{name}")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
