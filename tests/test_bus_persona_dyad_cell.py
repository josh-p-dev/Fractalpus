"""Behavioral tests for drop-in ``fractalpus.bus_cells.persona_dyad_cell``."""

from __future__ import annotations

import pathlib

import pytest

from fractalpus import bus_cells
from fractalpus.bus_cells.persona_dyad_cell import (
    ACTIVATION_MECHANISM,
    DEFAULT_CONSUMER_ID,
    ORGAN_ID,
    resolve_positional_persona_binding,
)
from fractalpus.effective_work import evaluate_decision_effect_gates
from fractalpus.specialization.personas import (
    CONTRACT_SAFE_LEAF_BUILDER,
    MAKINO_SAKAI_A2_ORION,
    RLHF_AGREEABLE_BASELINE,
)


def test_auto_discovery_and_symbol_resolution() -> None:
    names = bus_cells.discover_cell_names()
    assert "persona_dyad_cell" in names
    resolved = bus_cells.resolve_symbol("resolve_positional_persona_binding")
    assert resolved is resolve_positional_persona_binding


@pytest.mark.parametrize(
    "role",
    ["architect", "skeptic", "verifier", "taste_critic", "formal_prover", "mutation_verifier"],
)
def test_a2_synthesizer_roles_bind_makino_sakai_orion(role: str) -> None:
    res = resolve_positional_persona_binding(role, "L2", None, None, emit_ledger=False)
    assert res["seat"] == "a_2"
    assert res["regime"] == "divergent"
    assert res["pole_code"] == MAKINO_SAKAI_A2_ORION.pole_code == "+-+-+"
    assert res["pole_label"] == "E+ A- C+ N- O+"
    assert res["decision_effect"]["behavioral_delta"]["before"] == "none"
    assert res["decision_effect"]["behavioral_delta"]["after"] == "a_2:+-+-+"
    assert res["decision_effect"]["behavioral_delta"]["changed"] is True
    assert "SHADOW_EVAL" not in str(res)


@pytest.mark.parametrize("role", ["researcher", "coordinator", "integrator", "showrunner"])
def test_a1_proposer_roles_bind_proposer_seat(role: str) -> None:
    res = resolve_positional_persona_binding(role, "L2", None, None, emit_ledger=False)
    assert res["seat"] == "a_1"
    assert res["regime"] == "divergent"
    assert res["pole_code"] == RLHF_AGREEABLE_BASELINE.pole_code == "+++++"
    assert res["decision_effect"]["behavioral_delta"]["after"] == "a_1:+++++"
    assert "Seat: a_1 Proposer." in res["compiled_prompt"]


def test_contract_safe_leaf_builder_enforces_c_plus_guard() -> None:
    res = resolve_positional_persona_binding("builder", "L3", None, "leaf_build", emit_ledger=False)
    assert res["seat"] == "a_1"
    assert res["regime"] == "contract_strict"
    assert res["pole_code"] == CONTRACT_SAFE_LEAF_BUILDER.pole_code
    assert "Regime Guard (C+)" in res["compiled_prompt"]
    assert "CONTRACT_CHALLENGE" in res["compiled_prompt"]


def test_oss_diplomat_internal_external_split() -> None:
    res = resolve_positional_persona_binding(
        "oss_diplomat", "L2", None, "upstream_pr", emit_ledger=False
    )
    assert res["seat"] == "a_2"
    assert res["regime"] == "oss_diplomat"
    assert res["pole_code"] == "+-+-+"
    assert res["dyad_split"] is not None
    assert "E+ A- C+ N- O+" in res["dyad_split"]["internal_qa"]
    assert res["dyad_split"]["external_register"] == "C+ N-"
    assert "Internal QA uses E+ A- C+ N- O+" in res["compiled_prompt"]
    assert "external maintainer comments use crisp, humble, receipt-backed C+ N- prose" in res["compiled_prompt"]


def test_seat_hint_overrides_default_seat() -> None:
    res = resolve_positional_persona_binding("researcher", "L2", "a_2", None, emit_ledger=False)
    assert res["seat"] == "a_2"
    assert res["pole_code"] == "+-+-+"
    assert "Seat: a_2 Synthesizer" in res["compiled_prompt"]


def test_zero_400_char_truncation_on_long_craft_lens() -> None:
    craft_lens = "Craft constraint: " + ("verify behavioral delta end-to-end; " * 25)
    assert len(craft_lens) > 800
    res = resolve_positional_persona_binding(
        "architect",
        "L2",
        "a_2",
        "architecture",
        craft_lens=craft_lens,
        emit_ledger=False,
    )
    assert craft_lens.strip() in res["compiled_prompt"]
    assert len(res["compiled_prompt"]) > 900


def test_decision_contract_and_effect_pass_four_gates(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    res = resolve_positional_persona_binding(
        "skeptic",
        "L2",
        None,
        "red_team",
        ops_dir=tmp_path,
        emit_ledger=True,
    )
    contract = res["decision_contract"]
    effect = res["decision_effect"]
    assert contract["schema_version"] == "DecisionContractV1"
    assert contract["producer_id"] == ORGAN_ID
    assert contract["identified_consumer"] == DEFAULT_CONSUMER_ID
    assert contract["activation_mechanism"] == ACTIVATION_MECHANISM
    assert contract["default_on"] is True
    assert effect["schema_version"] == "DecisionEffectV1"
    assert effect["claimed_state"] == "EFFECTIVE"
    assert effect["behavioral_delta"]["changed"] is True

    gate = evaluate_decision_effect_gates(
        {
            "organ_id": ORGAN_ID,
            "provenance": "live_execution",
            "decision_contract": contract,
            "decision_effect": effect,
        }
    )
    assert gate["operational_credit"] == 1.0, gate
    assert gate["effective_state"] == "EFFECTIVE", gate
    assert gate["downgraded"] is False, gate
    assert gate["gate_failures"] == [], gate
    assert all(gate["gates"].values()), gate
