"""Executable epistemic verification and collective-intelligence organs.

Pure Python 3.10+ stdlib namespace with lazy ``__getattr__`` exports so Turn-0
imports stay fast (<5ms) with zero circular imports across:
- ``arrival_tablets``: <5ms C5 Executable Arrival Tablets
- ``null_work_probe``: Live Null-Work Counterexample Gate
- ``reopen_triggers``: Decision Reopen-Trigger Registry & cross-language probes
- ``capability_radar``: Stigmergic Capability Radar & consequence-chain ledger
- ``handoff_fidelity_verifier``: Lossless Shift-Handoff Fidelity Verifier
- ``p3_trial_harness``: Prediction P3 randomized A/B trial harness
- ``gen_crucible``: Five-arm generational crucible & judge qualification
- ``policy_tournament``: Speculative policy replay, flat-lease & extinction tracker
"""

# ruff: noqa: F401
from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fractalpus.epistemic import (
        arrival_tablets,
        capability_radar,
        gen_crucible,
        handoff_fidelity_verifier,
        null_work_probe,
        p3_trial_harness,
        policy_tournament,
        reopen_triggers,
    )
    from fractalpus.epistemic.arrival_tablets import (
        ArrivalTablet,
        FalsificationDiff,
        TabletSuiteReport,
        TabletVerdict,
        default_arrival_tablets,
        run_arrival_tablets,
    )
    from fractalpus.epistemic.capability_radar import (
        ActiveLaneContext,
        CapabilityBroadcastCard,
        CapabilityRadar,
        ConsequenceChainRecord,
        ConsequenceLedger,
        RadarPing,
    )
    from fractalpus.epistemic.gen_crucible import (
        ArmId,
        ArmTrialResult,
        ClusteredCI,
        CostAccounting,
        FiveArmCrucibleRunner,
        FiveArmReport,
        GenerationSnapshot,
        JudgeDisqualifiedError,
        JudgeQualifier,
        LostCivCrucible,
        NicheArchive,
        ReferenceStrictJudge,
        Step8AblationEvaluator,
        compute_clustered_ci,
        compute_sequential_e_value,
        default_calibration_suite,
    )
    from fractalpus.epistemic.handoff_fidelity_verifier import (
        FidelityFinding,
        HandoffFidelityReceipt,
        load_handoff_state,
        verify_handoff_fidelity,
    )
    from fractalpus.epistemic.null_work_probe import (
        probe_custom_runtime,
        run_null_work_probe,
    )
    from fractalpus.epistemic.p3_trial_harness import (
        ARMS,
        ArmSummary,
        P3TrialHarness,
        P3Verdict,
        TrialAssignment,
        TrialOpportunity,
        TrialOutcome,
    )
    from fractalpus.epistemic.policy_tournament import (
        BeliefExtinctionTracker,
        BeliefRecord,
        BlindDecompProtocol,
        BlindDecompReport,
        Blood2FLeaseTable,
        CeremonyAbolitionProposal,
        CompostDecision,
        ExtinctionReport,
        FlatLeaseDAGPolicy,
        NullNoOpPolicy,
        OrgEvent,
        PolicyAction,
        PolicyOutcome,
        SpeculativePolicyReplayEngine,
        StrictFourTierPolicy,
        TournamentReport,
        evaluate_flat_lease_challenge,
    )
    from fractalpus.epistemic.reopen_triggers import (
        CapabilityEvidence,
        CrossLanguageChallenge,
        CrossLanguageDefect,
        ProbeExecutionResult,
        ReopenCondition,
        ReopenTrigger,
        ReopenTriggerRegistry,
        TriggerEvaluationResult,
        evaluate_effectiveness_gate,
        extract_reopen_trigger_from_decision,
        run_probe_command,
    )

_SUBMODULES = frozenset(
    {
        "arrival_tablets",
        "capability_radar",
        "gen_crucible",
        "handoff_fidelity_verifier",
        "null_work_probe",
        "p3_trial_harness",
        "policy_tournament",
        "reopen_triggers",
    }
)

_EXPORT_MAP: dict[str, str] = {
    # arrival_tablets
    "ArrivalTablet": "arrival_tablets",
    "FalsificationDiff": "arrival_tablets",
    "TabletSuiteReport": "arrival_tablets",
    "TabletVerdict": "arrival_tablets",
    "default_arrival_tablets": "arrival_tablets",
    "run_arrival_tablets": "arrival_tablets",
    # null_work_probe
    "probe_custom_runtime": "null_work_probe",
    "run_null_work_probe": "null_work_probe",
    # reopen_triggers
    "CapabilityEvidence": "reopen_triggers",
    "CrossLanguageChallenge": "reopen_triggers",
    "CrossLanguageDefect": "reopen_triggers",
    "ProbeExecutionResult": "reopen_triggers",
    "ReopenCondition": "reopen_triggers",
    "ReopenTrigger": "reopen_triggers",
    "ReopenTriggerRegistry": "reopen_triggers",
    "TriggerEvaluationResult": "reopen_triggers",
    "evaluate_effectiveness_gate": "reopen_triggers",
    "extract_reopen_trigger_from_decision": "reopen_triggers",
    "run_probe_command": "reopen_triggers",
    # capability_radar
    "ActiveLaneContext": "capability_radar",
    "CapabilityBroadcastCard": "capability_radar",
    "CapabilityRadar": "capability_radar",
    "ConsequenceChainRecord": "capability_radar",
    "ConsequenceLedger": "capability_radar",
    "RadarPing": "capability_radar",
    # handoff_fidelity_verifier
    "FidelityFinding": "handoff_fidelity_verifier",
    "HandoffFidelityReceipt": "handoff_fidelity_verifier",
    "load_handoff_state": "handoff_fidelity_verifier",
    "verify_handoff_fidelity": "handoff_fidelity_verifier",
    # p3_trial_harness
    "ARMS": "p3_trial_harness",
    "ArmSummary": "p3_trial_harness",
    "P3TrialHarness": "p3_trial_harness",
    "P3Verdict": "p3_trial_harness",
    "TrialAssignment": "p3_trial_harness",
    "TrialOpportunity": "p3_trial_harness",
    "TrialOutcome": "p3_trial_harness",
    # gen_crucible
    "ArmId": "gen_crucible",
    "ArmTrialResult": "gen_crucible",
    "ClusteredCI": "gen_crucible",
    "CostAccounting": "gen_crucible",
    "FiveArmCrucibleRunner": "gen_crucible",
    "FiveArmReport": "gen_crucible",
    "GenerationSnapshot": "gen_crucible",
    "JudgeDisqualifiedError": "gen_crucible",
    "JudgeQualifier": "gen_crucible",
    "LostCivCrucible": "gen_crucible",
    "NicheArchive": "gen_crucible",
    "ReferenceStrictJudge": "gen_crucible",
    "Step8AblationEvaluator": "gen_crucible",
    "compute_clustered_ci": "gen_crucible",
    "compute_sequential_e_value": "gen_crucible",
    "default_calibration_suite": "gen_crucible",
    # policy_tournament
    "BeliefExtinctionTracker": "policy_tournament",
    "BeliefRecord": "policy_tournament",
    "BlindDecompProtocol": "policy_tournament",
    "BlindDecompReport": "policy_tournament",
    "Blood2FLeaseTable": "policy_tournament",
    "CeremonyAbolitionProposal": "policy_tournament",
    "CompostDecision": "policy_tournament",
    "ExtinctionReport": "policy_tournament",
    "FlatLeaseDAGPolicy": "policy_tournament",
    "NullNoOpPolicy": "policy_tournament",
    "OrgEvent": "policy_tournament",
    "PolicyAction": "policy_tournament",
    "PolicyOutcome": "policy_tournament",
    "SpeculativePolicyReplayEngine": "policy_tournament",
    "StrictFourTierPolicy": "policy_tournament",
    "TournamentReport": "policy_tournament",
    "evaluate_flat_lease_challenge": "policy_tournament",
}

__all__ = sorted(_SUBMODULES | set(_EXPORT_MAP.keys()))


def __getattr__(name: str) -> Any:
    if name in _SUBMODULES:
        return importlib.import_module(f"{__name__}.{name}")
    mod_name = _EXPORT_MAP.get(name)
    if mod_name is not None:
        mod = importlib.import_module(f"{__name__}.{mod_name}")
        return getattr(mod, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals().keys()) | set(__all__))
