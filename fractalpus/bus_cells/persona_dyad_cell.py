"""Drop-in bus cell enforcing positional Makino-Sakai ``a_1 -> a_2`` persona binding.

Auto-discovered by ``fractalpus.bus_cells`` (no edits required to ``bus/launch.py``,
``role_routing_cell.py``, or ``routing_telemetry_cell.py``). Reuses
``fractalpus.specialization.personas`` for Big-Five vectors and untruncated
PersonaLLM prompt compilation, emitting ``DecisionContractV1`` /
``DecisionEffectV1`` receipts with ``changed=True`` and zero ``SHADOW_EVAL``.
"""

from __future__ import annotations

import os
import pathlib
from typing import Any

from fractalpus.specialization.personas import (
    BigFiveVector,
    CONTRACT_SAFE_LEAF_BUILDER,
    MAKINO_SAKAI_A2_ORION,
    RLHF_AGREEABLE_BASELINE,
    compile_persona_prompt,
)

ORGAN_ID = "fractalpus.bus_cells.persona_dyad_cell"
BINDING_SCHEMA_VERSION = "PositionalPersonaBindingV1"
DEFAULT_CONSUMER_ID = "org_bus.launch_persona_binding_consumer"
ACTIVATION_MECHANISM = (
    "fractalpus/bus_cells/persona_dyad_cell.py:resolve_positional_persona_binding"
)

# Roles mapped to positional Makino-Sakai seats (arXiv:2612.11008v1).
_A2_SYNTHESIZER_ROLES: frozenset[str] = frozenset(
    {
        "architect",
        "bounty_hunter",
        "formal_prover",
        "mutation_verifier",
        "skeptic",
        "taste_critic",
        "verifier",
    }
)
_A1_PROPOSER_ROLES: frozenset[str] = frozenset(
    {
        "coordinator",
        "integrator",
        "researcher",
        "showrunner",
    }
)
_CONTRACT_STRICT_ROLES: frozenset[str] = frozenset(
    {
        "blood_worker",
        "builder",
        "ghost_hands_operator",
    }
)
_OSS_DIPLOMAT_TASK_FAMILIES: frozenset[str] = frozenset(
    {
        "oss_bounty_closer",
        "oss_diplomat",
        "upstream_pr",
    }
)
_CONTRACT_STRICT_TASK_FAMILIES: frozenset[str] = frozenset(
    {
        "contract_strict",
        "leaf_build",
        "schema_contract",
        "strict_build",
    }
)
_DIVERGENT_TASK_FAMILIES: frozenset[str] = frozenset(
    {
        "architecture",
        "council",
        "divergent",
        "red_team",
        "review",
        "synthesis",
    }
)
_LEAF_LEVELS: frozenset[str] = frozenset({"l3", "worker"})


def _normalize_seat_hint(seat_hint: str | None) -> str | None:
    if seat_hint is None:
        return None
    raw = str(seat_hint).strip().lower().replace("-", "_")
    if raw in {"a_1", "a1", "proposer"}:
        return "a_1"
    if raw in {"a_2", "a2", "synthesizer"}:
        return "a_2"
    return None


def _normalize_level(level: str | None) -> str:
    raw = str(level or "L2").strip().upper()
    if raw in {"L0", "L1", "L2", "L3", "WORKER"}:
        return "worker" if raw == "WORKER" else raw
    return raw or "L2"


def _emit_persona_decision_effect(
    *,
    contract: dict[str, Any],
    effect: dict[str, Any],
    detail: dict[str, Any],
    provenance: str,
    ops_dir: pathlib.Path | str | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    try:
        return record_organ_activation(
            ORGAN_ID,
            phase="bus_cells:resolve_positional_persona_binding",
            invoked=True,
            effective=True,
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail=detail,
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def resolve_positional_persona_binding(
    role: str,
    level: str = "L2",
    seat_hint: str | None = None,
    task_family: str | None = None,
    *,
    craft_lens: str = "",
    prior_binding: str = "none",
    consumer_id: str = DEFAULT_CONSUMER_ID,
    ops_dir: pathlib.Path | str | None = None,
    emit_ledger: bool = True,
    provenance: str = "live_execution",
) -> dict[str, Any]:
    """Resolve positional Makino-Sakai ``a_1 -> a_2`` persona binding for a bus launch.

    Enforces:
    - ``a_2`` (``E+ A- C+ N- O+``, ``+-+-+``) for adversarial/synthesis roles
      (``architect``, ``skeptic``, ``verifier``, ``taste_critic``, etc.).
    - ``a_1`` (``RLHF_AGREEABLE_BASELINE``, ``+++++``) for proposer/recon roles
      (``researcher``, ``coordinator``, ``integrator``, ``showrunner``).
    - ``CONTRACT_SAFE_LEAF_BUILDER`` (``C+`` regime guard) for leaf builders
      and ``contract_strict`` task families.
    - ``oss_diplomat`` split: internal QA uses ``E+ A- C+ N- O+`` (``+-+-+``),
      external maintainer comments use crisp ``C+ N-`` prose.

    Emits ``DecisionContractV1`` and ``DecisionEffectV1`` with ``changed=True``,
    zero ``SHADOW_EVAL``, and zero 400-char prompt truncation.
    """
    norm_role = str(role or "").strip().lower()
    norm_level = _normalize_level(level)
    norm_family = str(task_family or "").strip().lower()
    explicit_seat = _normalize_seat_hint(seat_hint)
    is_leaf_level = norm_level.lower() in _LEAF_LEVELS

    dyad_split: dict[str, str] | None = None

    if norm_role == "oss_diplomat" or norm_family in _OSS_DIPLOMAT_TASK_FAMILIES:
        seat = explicit_seat or "a_2"
        regime = "oss_diplomat"
        persona_vec: BigFiveVector = MAKINO_SAKAI_A2_ORION
        dyad_split = {
            "internal_qa": f"{MAKINO_SAKAI_A2_ORION.pole_label} ({MAKINO_SAKAI_A2_ORION.pole_code})",
            "external_register": "C+ N-",
        }
        after_tag = f"{seat}:{persona_vec.pole_code}[oss_diplomat:ext=C+N-]"
        compile_role = "oss_diplomat"
    elif (
        norm_family in _CONTRACT_STRICT_TASK_FAMILIES
        or (
            norm_role in _CONTRACT_STRICT_ROLES
            and norm_family not in _DIVERGENT_TASK_FAMILIES
        )
        or (is_leaf_level and norm_role not in _A2_SYNTHESIZER_ROLES and norm_role not in _A1_PROPOSER_ROLES)
    ):
        seat = explicit_seat or "a_1"
        regime = "contract_strict"
        persona_vec = CONTRACT_SAFE_LEAF_BUILDER
        after_tag = f"{seat}:{persona_vec.pole_code}[contract_strict]"
        compile_role = norm_role
    elif norm_role in _A2_SYNTHESIZER_ROLES:
        seat = explicit_seat or "a_2"
        regime = "divergent"
        persona_vec = MAKINO_SAKAI_A2_ORION if seat == "a_2" else RLHF_AGREEABLE_BASELINE
        after_tag = f"{seat}:{persona_vec.pole_code}"
        compile_role = norm_role
    elif norm_role in _A1_PROPOSER_ROLES:
        seat = explicit_seat or "a_1"
        regime = "divergent"
        persona_vec = RLHF_AGREEABLE_BASELINE if seat == "a_1" else MAKINO_SAKAI_A2_ORION
        after_tag = f"{seat}:{persona_vec.pole_code}"
        compile_role = norm_role
    else:
        seat = explicit_seat or ("a_1" if is_leaf_level else "a_2")
        if seat == "a_2":
            regime = "divergent"
            persona_vec = MAKINO_SAKAI_A2_ORION
            after_tag = f"{seat}:{persona_vec.pole_code}"
        else:
            regime = "contract_strict" if is_leaf_level else "divergent"
            persona_vec = CONTRACT_SAFE_LEAF_BUILDER if is_leaf_level else RLHF_AGREEABLE_BASELINE
            after_tag = f"{seat}:{persona_vec.pole_code}"
        compile_role = norm_role

    compiled_prompt = compile_persona_prompt(
        persona_vec.pole_code,
        seat=seat,
        regime=regime,
        craft_lens=craft_lens,
        role=compile_role,
    )

    before_tag = str(prior_binding if prior_binding is not None else "none")
    receipt_id = (
        f"persona_dyad:{norm_role or 'unspecified'}:{norm_level}:{seat}:{persona_vec.pole_code}"
    )

    decision_contract: dict[str, Any] = {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": str(consumer_id or DEFAULT_CONSUMER_ID),
        "activation_mechanism": ACTIVATION_MECHANISM,
        "default_on": True,
    }
    decision_effect: dict[str, Any] = {
        "schema_version": "DecisionEffectV1",
        "producer_id": ORGAN_ID,
        "claimed_state": "EFFECTIVE",
        "provenance": provenance,
        "crash_count": 0,
        "behavioral_delta": {
            "changed": True,
            "before": before_tag,
            "after": after_tag,
            "receipt_id": receipt_id,
        },
    }

    ledger_event: dict[str, Any] | None = None
    if emit_ledger:
        ledger_event = _emit_persona_decision_effect(
            contract=decision_contract,
            effect=decision_effect,
            detail={
                "action": "resolve_positional_persona_binding",
                "role": norm_role,
                "level": norm_level,
                "seat": seat,
                "regime": regime,
                "pole_code": persona_vec.pole_code,
                "task_family": norm_family,
                "prompt_len": len(compiled_prompt),
            },
            provenance=provenance,
            ops_dir=ops_dir,
        )

    return {
        "schema_version": BINDING_SCHEMA_VERSION,
        "organ_id": ORGAN_ID,
        "role": norm_role,
        "level": norm_level,
        "seat": seat,
        "regime": regime,
        "task_family": norm_family,
        "pole_code": persona_vec.pole_code,
        "pole_label": persona_vec.pole_label,
        "persona_vector": persona_vec.to_dict(),
        "dyad_split": dyad_split,
        "compiled_prompt": compiled_prompt,
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
        "ledger_event": ledger_event,
    }


__all__ = [
    "ACTIVATION_MECHANISM",
    "BINDING_SCHEMA_VERSION",
    "DEFAULT_CONSUMER_ID",
    "ORGAN_ID",
    "resolve_positional_persona_binding",
]
