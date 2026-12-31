"""Research swarm content extraction and bitemporal pyramid helpers."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fractalpus.octopus_ledger import record_organ_activation

from .content_extractor import (
    DEFAULT_JEV_BATCH_CHAR_BUDGET,
    ExtractedContent,
    allocate_dynamic_excerpts,
    extract_main_content,
    truncate_at_sentence_boundary,
)
from .feasibility_probe import (
    FeasibilityProbeReceiptV1,
    Phase1ProxyGateDecision,
    compute_receipt_sha256,
    detect_external_targets,
    detect_proxy_or_simulation_plan,
    evaluate_phase1_proxy_gate,
    run_feasibility_probe,
    verify_receipt_integrity,
)

try:
    from .bitemporal_pyramid import DEFAULT_PYRAMID_PATH, refresh_pyramid
except ImportError:  # pragma: no cover - sibling module may be added concurrently
    DEFAULT_PYRAMID_PATH = None  # type: ignore[assignment]
    refresh_pyramid = None  # type: ignore[assignment]

__all__ = [
    "DEFAULT_JEV_BATCH_CHAR_BUDGET",
    "DEFAULT_PYRAMID_PATH",
    "ExtractedContent",
    "FeasibilityProbeReceiptV1",
    "Phase1ProxyGateDecision",
    "allocate_dynamic_excerpts",
    "compute_receipt_sha256",
    "detect_external_targets",
    "detect_proxy_or_simulation_plan",
    "enforce_phase1_feasibility_gate",
    "evaluate_phase1_proxy_gate",
    "extract_main_content",
    "refresh_pyramid",
    "run_feasibility_probe",
    "truncate_at_sentence_boundary",
    "verify_receipt_integrity",
]


@contextmanager
def _research_decision(
    producer: str, surface: str, event: str, consumer: Callable[..., Any]
) -> Iterator[dict[str, int]]:
    """Record actual persisted record or excerpt length changes, never source text."""
    delta: dict[str, int] = {}
    completed = False
    try:
        yield delta
        completed = True
    finally:
        effective = completed and delta.get("before") != delta.get("after")
        record_organ_activation(
            producer,
            phase=surface,
            invoked=True,
            effective=effective,
            provenance="live_execution",
            detail={"surface": surface, "event": event},
            decision_contract={
                "schema_version": "DecisionContractV1",
                "producer_id": producer,
                "identified_consumer": f"{consumer.__module__}.{consumer.__qualname__}",
                "activation_mechanism": surface,
                "default_on": True,
            },
            decision_effect={
                "schema_version": "DecisionEffectV1",
                "claimed_state": "EFFECTIVE" if effective else "INVOKED",
                "crashed": not completed,
                "behavioral_delta": delta if effective else {},
            },
        )


def enforce_phase1_feasibility_gate(
    mission_brief: str,
    plan_text: str,
    receipt: FeasibilityProbeReceiptV1 | Mapping[str, Any] | str | Path | None = None,
    *,
    auto_probe: bool = False,
    provenance: str = "live_execution",
) -> Phase1ProxyGateDecision:
    """Enforce the Phase 1 fail-closed real-target feasibility gate inside research orchestration."""
    with _research_decision(
        "phase1_feasibility_probe_gate",
        "phase1_plan_gate",
        "enforce_phase1_feasibility_gate",
        enforce_phase1_feasibility_gate,
    ) as delta:
        resolved_receipt = receipt
        if resolved_receipt is None and auto_probe:
            targets = detect_external_targets(f"{mission_brief}\n{plan_text}")
            if targets:
                resolved_receipt = run_feasibility_probe(
                    target_name=targets[0],
                    detected_targets=targets,
                )
        decision = evaluate_phase1_proxy_gate(
            mission_brief=mission_brief,
            plan_text=plan_text,
            receipt=resolved_receipt,
            provenance=provenance,
        )
        delta["before"] = 1
        delta["after"] = 1 if decision.approved else 0
        return decision
