"""Fractalpus Cerebellum package: motif mining, distillation, ledger, and lazy healing/canary exports."""

from __future__ import annotations

import importlib
from typing import Any

from fractalpus.cerebellum.distiller import (
    CerebellumDistiller,
    DistillationReceipt,
)
from fractalpus.cerebellum.evolution_ledger import (
    EvolutionLedger,
    LedgerEntry,
)
from fractalpus.cerebellum.motif_miner import (
    MotifCandidate,
    MotifMiner,
    SECURITY_PROMOTION_DENIED,
)

__all__ = [
    "CanaryVerdict",
    "CerebellumDistiller",
    "DistillationReceipt",
    "EvolutionLedger",
    "HealReceipt",
    "LedgerEntry",
    "MotifCandidate",
    "MotifMiner",
    "SECURITY_PROMOTION_DENIED",
    "SelfHealer",
    "ShadowCanary",
]

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "SelfHealer": ("fractalpus.cerebellum.self_healer", "SelfHealer"),
    "HealReceipt": ("fractalpus.cerebellum.self_healer", "HealReceipt"),
    "ShadowCanary": ("fractalpus.cerebellum.shadow_canary", "ShadowCanary"),
    "CanaryVerdict": ("fractalpus.cerebellum.shadow_canary", "CanaryVerdict"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    module = importlib.import_module(module_name)
    value = getattr(module, attr_name)
    globals()[name] = value
    return value
