"""Acceptance tests for the 3 triad ops meta-SmartScript packs.

Validates:
1. Schema & triad contract compliance for all 3 ``smartscripts/packs/triad/`` packs.
2. Real child pack resolution against ``discover_declarative_packs()`` or ``FLEET_SKILL_IDS``.
3. Typed port piping, unique ``output_namespace``, and strict DAG acyclicity.
4. Deterministic S0 -> S1 -> S2 cascade execution simulation (early-exit at S0,
   early-exit at S1 for ``act``/``hold``, and S2 escalation with ``provider_sort == "price"``).
"""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from fractalpus.smartscripts.fleet_ops import FLEET_SKILL_IDS
from fractalpus.smartscripts.pack_loader import (
    discover_declarative_packs,
    load_declarative_pack,
)

EXPECTED_TRIAD_OPS_PACK_IDS: tuple[str, ...] = (
    "triad-host-health-and-relief",
    "triad-ship-and-verify-pr",
    "triad-release-and-dogfood",
)

BANNED_MODEL_SUBSTRINGS: tuple[str, ...] = (
    "flash_lite",
    "flash-lite",
    "claude",
    "anthropic",
    "opus",
    "sonnet",
    "haiku",
    "hydrogen",
)

TIER_ORDER: dict[str, int] = {"S0": 0, "S1": 1, "S2": 2}
STEP_BINDING_RE = re.compile(r"\{\{steps\.([A-Za-z0-9_.-]+)\.outputs\.([A-Za-z0-9_.-]+)\}\}")


def _contains_key_recursive(obj: Any, target_key: str) -> bool:
    """Return True if *target_key* appears as a dict key anywhere in *obj*."""
    if isinstance(obj, dict):
        if target_key in obj:
            return True
        return any(_contains_key_recursive(v, target_key) for v in obj.values())
    if isinstance(obj, list):
        return any(_contains_key_recursive(item, target_key) for item in obj)
    return False


def _iter_strings(obj: Any) -> list[str]:
    """Collect all string values recursively from a JSON-like structure."""
    found: list[str] = []
    if isinstance(obj, str):
        found.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            found.extend(_iter_strings(v))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(_iter_strings(item))
    return found


def _simulate_triad_cascade(
    pack: dict[str, Any],
    *,
    s0_clean: bool,
    s1_outcome: str | None = None,
) -> dict[str, Any]:
    """Deterministic S0 -> S1 -> S2 cascade simulator over a loaded triad pack."""
    steps = pack["steps"]
    executed: list[str] = []
    skipped: list[str] = []
    exit_tier: str = "S0"
    estimated_cost_usd: float = 0.0
    receipt: dict[str, Any] = {}

    for step in steps:
        tier = str(step.get("tier", ""))
        step_id = str(step["step_id"])
        step_type = str(step.get("step_kind", step.get("type", step.get("kind", ""))))

        if tier == "S0":
            executed.append(step_id)
            if s0_clean:
                exit_tier = "S0"
            continue

        if s0_clean:
            skipped.append(step_id)
            continue

        if tier == "S1":
            executed.append(step_id)
            if step_type == "jev_s1_gate":
                chosen = s1_outcome or "hold"
                assert chosen in step.get("outcomes", []), (
                    f"Invalid s1_outcome {chosen!r} for step {step_id!r}"
                )
                receipt["s1_outcome"] = chosen
                estimated_cost_usd += 0.0001
                if chosen in ("act", "hold"):
                    exit_tier = "S1"
                    continue
                exit_tier = "S2"
            continue

        if tier == "S2":
            if receipt.get("s1_outcome") != "escalate":
                skipped.append(step_id)
                continue
            executed.append(step_id)
            exit_tier = "S2"
            estimated_cost_usd += 0.001
            receipt["s2_escalation"] = {
                "step_id": step_id,
                "model": pack["triad_meta"]["s2_model"],
                "provider_sort": step.get("provider_sort"),
                "early_exit": False,
            }

    return {
        "pack_id": pack.get("id") or pack.get("skill_id"),
        "exit_tier": exit_tier,
        "executed_steps": executed,
        "skipped_steps": skipped,
        "estimated_cost_usd": estimated_cost_usd,
        "receipt": receipt,
    }


def _load_triad_pack(pack_id: str) -> dict[str, Any]:
    return load_declarative_pack(pack_id, category="triad")


def test_discover_declarative_packs_finds_all_triad_ops_packs() -> None:
    discovered = discover_declarative_packs(category="triad")
    for pack_id in EXPECTED_TRIAD_OPS_PACK_IDS:
        assert pack_id in discovered, f"Missing triad pack {pack_id!r} in discovered={sorted(discovered)}"
        assert discovered[pack_id].is_file(), f"Manifest path does not exist: {discovered[pack_id]}"


@pytest.mark.parametrize("pack_id", EXPECTED_TRIAD_OPS_PACK_IDS)
def test_schema_and_triad_meta_contract(pack_id: str) -> None:
    pack = _load_triad_pack(pack_id)

    assert pack.get("schema_version") == "smartscript.v2"
    assert pack.get("category") == "triad_ops"

    triad_meta = pack.get("triad_meta")
    assert isinstance(triad_meta, dict), f"{pack_id}: triad_meta must be a dict"
    assert triad_meta.get("is_triad_meta_pack") is True
    assert triad_meta.get("cascade_order") == ["S0", "S1", "S2"]
    assert triad_meta.get("early_exit_enabled") is True
    assert triad_meta.get("s1_model") == "jev-1.16.0"
    assert triad_meta.get("s2_model") == "deepseek/deepseek-v4.1-flash-1214:floor"

    assert not _contains_key_recursive(pack, "max_tokens"), (
        f"{pack_id}: max_tokens key is forbidden anywhere in the pack"
    )

    serialized_lower = json.dumps(pack).lower()
    for banned in BANNED_MODEL_SUBSTRINGS:
        assert banned not in serialized_lower, (
            f"{pack_id}: banned model substring {banned!r} found in serialized pack"
        )


@pytest.mark.parametrize("pack_id", EXPECTED_TRIAD_OPS_PACK_IDS)
def test_steps_ordering_and_tier_gate_contracts(pack_id: str) -> None:
    pack = _load_triad_pack(pack_id)
    steps = pack.get("steps")
    assert isinstance(steps, list) and len(steps) >= 3

    seen_ids: set[str] = set()
    prev_tier_rank = -1
    s0_sub_smartscripts = 0
    s1_jev_gates: list[dict[str, Any]] = []
    s2_deepseek_steps: list[dict[str, Any]] = []

    for expected_idx, step in enumerate(steps):
        assert isinstance(step, dict)
        assert step.get("step_index") == expected_idx, (
            f"{pack_id}: step_index must be strictly monotonic 0..N-1"
        )

        step_id = step.get("step_id")
        assert isinstance(step_id, str) and step_id.strip()
        assert step_id not in seen_ids, f"{pack_id}: duplicate step_id {step_id!r}"
        seen_ids.add(step_id)

        tier = step.get("tier")
        assert tier in TIER_ORDER, f"{pack_id}: invalid tier {tier!r} on step {step_id!r}"
        tier_rank = TIER_ORDER[tier]
        assert tier_rank >= prev_tier_rank, (
            f"{pack_id}: tier order regressed at step {step_id!r} ({tier})"
        )
        prev_tier_rank = tier_rank

        step_type = step.get("step_kind") or step.get("type") or step.get("kind")
        if tier == "S0" and step_type == "sub_smartscript":
            s0_sub_smartscripts += 1
        elif tier == "S1" and step_type == "jev_s1_gate":
            s1_jev_gates.append(step)
        elif tier == "S2" and step_type == "s2_deepseek_floor":
            s2_deepseek_steps.append(step)

    assert s0_sub_smartscripts >= 1, f"{pack_id}: must have at least one S0 sub_smartscript step"
    assert len(s1_jev_gates) == 1, f"{pack_id}: must have exactly one S1 jev_s1_gate step"
    assert s1_jev_gates[0].get("outcomes") == ["act", "hold", "escalate"]

    assert len(s2_deepseek_steps) == 1, f"{pack_id}: must have exactly one S2 s2_deepseek_floor step"
    assert s2_deepseek_steps[0].get("provider_sort") == "price"


@pytest.mark.parametrize("pack_id", EXPECTED_TRIAD_OPS_PACK_IDS)
def test_s0_sub_smartscripts_resolve_to_real_packs(pack_id: str) -> None:
    pack = _load_triad_pack(pack_id)
    all_declarative = set(discover_declarative_packs().keys())
    all_fleet = set(FLEET_SKILL_IDS)
    known_ids = all_declarative | all_fleet

    s0_refs: list[str] = []
    for step in pack["steps"]:
        step_type = step.get("step_kind") or step.get("type") or step.get("kind")
        if step.get("tier") == "S0" and step_type == "sub_smartscript":
            ref = step.get("sub_smartscript") or step.get("pack_id") or step.get("skill_id")
            assert isinstance(ref, str) and ref.strip(), (
                f"{pack_id}: S0 sub_smartscript step {step['step_id']!r} missing target id"
            )
            s0_refs.append(ref.strip())

    assert s0_refs, f"{pack_id}: expected at least one S0 sub_smartscript reference"
    for ref in s0_refs:
        assert ref in known_ids, (
            f"{pack_id}: unresolved sub_smartscript {ref!r} "
            "(not in discover_declarative_packs() or FLEET_SKILL_IDS)"
        )


@pytest.mark.parametrize("pack_id", EXPECTED_TRIAD_OPS_PACK_IDS)
def test_ports_namespaces_and_dag_acyclicity(pack_id: str) -> None:
    pack = _load_triad_pack(pack_id)
    ports = pack.get("ports")
    assert isinstance(ports, dict), f"{pack_id}: ports must be a dict"
    assert isinstance(ports.get("inputs"), (dict, list)) and len(ports["inputs"]) > 0
    assert isinstance(ports.get("outputs"), (dict, list)) and len(ports["outputs"]) > 0

    seen_namespaces: set[str] = set()
    earlier_step_ids: set[str] = set()

    for step in pack["steps"]:
        step_id = step["step_id"]
        ns = step.get("output_namespace")
        assert isinstance(ns, str) and ns.strip(), (
            f"{pack_id}: step {step_id!r} missing output_namespace"
        )
        assert ns not in seen_namespaces, (
            f"{pack_id}: duplicate output_namespace {ns!r}"
        )
        seen_namespaces.add(ns)

        input_bindings = step.get("input_bindings")
        if input_bindings is not None:
            for value in _iter_strings(input_bindings):
                for ref_step_id, _output_key in STEP_BINDING_RE.findall(value):
                    assert ref_step_id in earlier_step_ids, (
                        f"{pack_id}: step {step_id!r} binds to non-earlier step {ref_step_id!r}"
                    )

        earlier_step_ids.add(step_id)


@pytest.mark.parametrize("pack_id", EXPECTED_TRIAD_OPS_PACK_IDS)
def test_cascade_simulation_early_exits_and_escalation(pack_id: str) -> None:
    pack = _load_triad_pack(pack_id)

    try:
        from fractalpus.smartscripts import triad_composer
    except ImportError:
        triad_composer = None
    _ = triad_composer

    s0_step_ids = [s["step_id"] for s in pack["steps"] if s["tier"] == "S0"]
    s1_step_ids = [s["step_id"] for s in pack["steps"] if s["tier"] == "S1"]
    s2_step_ids = [s["step_id"] for s in pack["steps"] if s["tier"] == "S2"]

    # Case 1: S0 clean pass -> early-exit at S0 ($0 cost, S1/S2 skipped)
    res_s0 = _simulate_triad_cascade(pack, s0_clean=True)
    assert res_s0["exit_tier"] == "S0"
    assert res_s0["estimated_cost_usd"] == 0.0
    assert res_s0["executed_steps"] == s0_step_ids
    for sid in s1_step_ids + s2_step_ids:
        assert sid in res_s0["skipped_steps"]

    # Case 2: S0 anomaly -> S1 act/hold -> early-exit at S1 (S2 skipped)
    for outcome in ("act", "hold"):
        res_s1 = _simulate_triad_cascade(pack, s0_clean=False, s1_outcome=outcome)
        assert res_s1["exit_tier"] == "S1"
        assert res_s1["receipt"]["s1_outcome"] == outcome
        for sid in s0_step_ids + s1_step_ids:
            assert sid in res_s1["executed_steps"]
        for sid in s2_step_ids:
            assert sid in res_s1["skipped_steps"]

    # Case 3: S0 anomaly -> S1 escalate -> S2 executes with provider_sort == "price"
    res_s2 = _simulate_triad_cascade(pack, s0_clean=False, s1_outcome="escalate")
    assert res_s2["exit_tier"] == "S2"
    assert res_s2["receipt"]["s1_outcome"] == "escalate"
    for sid in s0_step_ids + s1_step_ids + s2_step_ids:
        assert sid in res_s2["executed_steps"]
    assert res_s2["receipt"]["s2_escalation"]["provider_sort"] == "price"
