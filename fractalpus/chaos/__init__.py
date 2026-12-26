"""Executable Adversarial Red-Team Chaos Gauntlet for Fractalpus."""
from __future__ import annotations

from typing import Any

from .redteam_probes import (
    ChaosProbe,
    ProbeResult,
    discover_redteam_probes,
    get_registered_probe,
    register_probe,
)

__all__ = [
    "GAUNTLET_SCHEMA_VERSION",
    "ChaosGauntletReport",
    "ChaosProbe",
    "ImmuneShieldReport",
    "ProbeResult",
    "compute_receipt_sha256",
    "discover_redteam_probes",
    "get_registered_probe",
    "main",
    "register_probe",
    "run_agentdojo_immune_shield",
    "run_chaos_gauntlet",
    "verify_immune_shield_report",
    "verify_receipt_sha256",
]

_LAZY_RUNNER_EXPORTS = {
    "GAUNTLET_SCHEMA_VERSION",
    "ChaosGauntletReport",
    "compute_receipt_sha256",
    "main",
    "run_chaos_gauntlet",
    "verify_receipt_sha256",
}

_LAZY_SHIELD_EXPORTS = {
    "ImmuneShieldReport",
    "run_agentdojo_immune_shield",
    "verify_immune_shield_report",
}


def __getattr__(name: str) -> Any:
    if name in _LAZY_RUNNER_EXPORTS:
        from . import gauntlet_runner

        return getattr(gauntlet_runner, name)
    if name in _LAZY_SHIELD_EXPORTS:
        from . import agentdojo_shield

        return getattr(agentdojo_shield, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
