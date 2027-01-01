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
    "BusChaosSuite",
    "ChaosGauntletReport",
    "ChaosProbe",
    "ChaosSuiteReport",
    "ImmuneShieldReport",
    "MultiShiftSoakReport",
    "ProbeResult",
    "ShiftSoakEvent",
    "compute_receipt_sha256",
    "discover_redteam_probes",
    "get_registered_probe",
    "main",
    "register_probe",
    "run_agentdojo_immune_shield",
    "run_chaos_gauntlet",
    "run_multi_shift_soak",
    "verify_immune_shield_report",
    "verify_receipt_sha256",
    "verify_report_chain",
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


_LAZY_SOAK_EXPORTS = {
    "MultiShiftSoakReport",
    "ShiftSoakEvent",
    "run_multi_shift_soak",
}


def __getattr__(name: str) -> Any:
    if name in _LAZY_RUNNER_EXPORTS:
        from . import gauntlet_runner

        return getattr(gauntlet_runner, name)
    if name in _LAZY_SHIELD_EXPORTS:
        from . import agentdojo_shield

        return getattr(agentdojo_shield, name)
    if name in _LAZY_SOAK_EXPORTS:
        from . import multi_shift_soak_harness

        return getattr(multi_shift_soak_harness, name)
    if name in {"BusChaosSuite", "ChaosSuiteReport", "verify_report_chain"}:
        from . import live_bus_fault_suite

        return getattr(live_bus_fault_suite, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _record_decision(
    producer: str,
    consumer: str,
    *,
    receipt_id: str,
    outcome: str,
    accepted: bool,
    crashed: bool = False,
) -> None:
    """Only a verified decision may advance from pending to an accepted outcome."""
    from fractalpus.effective_work import (
        DECISION_CONTRACT_SCHEMA,
        DECISION_EFFECT_SCHEMA,
    )
    from fractalpus.octopus_ledger.emitter import record_organ_activation

    # Let the canonical emitter validate all four gates and append the pair atomically.
    record_organ_activation(
        producer,
        phase="chaos",
        invoked=True,
        effective=accepted and not crashed,
        decision_contract={
            "schema_version": DECISION_CONTRACT_SCHEMA,
            "producer_id": producer,
            "identified_consumer": consumer,
            "activation_mechanism": consumer,
            "default_on": True,
        },
        decision_effect={
            "schema_version": DECISION_EFFECT_SCHEMA,
            "producer_id": producer,
            "consumer_id": consumer,
            "crashed": crashed,
            "behavioral_delta": {
                "changed": accepted,
                "before": "PENDING",
                "after": outcome,
                "receipt_id": receipt_id,
            },
        },
    )
