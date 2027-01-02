"""Tests for RSI-2A (#9660): real bandit quality, negative ledger ingestion, and outcome_hooks metadata."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from fractalpus.bus.retire_cells.outcome_hooks import (
    _record_active_bai_and_specialist_memory_on_retire,
)
from fractalpus.routing_economy import RoutingEconomy, record_routing_economy_outcome


def test_unverified_or_missing_quality_never_fabricates_pass(tmp_path: Path) -> None:
    state_path = tmp_path / "routing_economy_state.json"
    economy = RoutingEconomy(state_path=state_path)
    arm_id = economy.arms[0].arm_id

    res_missing = economy.record_outcome({}, arm_id, quality=None)
    assert res_missing["recorded"] is False
    assert res_missing["skipped_reason"] == "unverified_or_missing_quality"
    assert economy.arm_observations(arm_id) == 0

    res_unverified = economy.record_outcome({}, arm_id, quality=1.0, verified=False)
    assert res_unverified["recorded"] is False
    assert res_unverified["skipped_reason"] == "unverified_or_missing_quality"
    assert economy.arm_observations(arm_id) == 0

    facade_res = record_routing_economy_outcome(
        ops_dir=tmp_path,
        arm_id=arm_id,
        quality=None,
        state_path=state_path,
    )
    assert facade_res["recorded"] is False
    assert facade_res["skipped_reason"] == "unverified_or_missing_quality"
    assert facade_res["n"] == 0


def test_mixed_real_outcomes_produce_nonzero_variance(tmp_path: Path) -> None:
    state_path = tmp_path / "routing_economy_state.json"
    economy = RoutingEconomy(state_path=state_path)
    arm_id = economy.arms[0].arm_id

    record_routing_economy_outcome(
        ops_dir=tmp_path,
        arm_id=arm_id,
        quality=1.0,
        verified=True,
        state_path=state_path,
    )
    record_routing_economy_outcome(
        ops_dir=tmp_path,
        arm_id=arm_id,
        quality=0.0,
        verified=True,
        state_path=state_path,
    )

    reloaded = RoutingEconomy(state_path=state_path)
    stats = reloaded._racer.arm_stats(arm_id)
    assert stats["n"] >= 2
    assert reloaded._racer._arms[arm_id].m2 > 0.0


def test_negative_ledger_ingestion_feeds_variance(tmp_path: Path) -> None:
    state_path = tmp_path / "routing_economy_state.json"
    neg_path = tmp_path / "negative_ledger.jsonl"
    economy = RoutingEconomy(state_path=state_path)
    arm_id = economy.arms[0].arm_id

    neg_path.write_text(
        "\n".join(
            [
                json.dumps({"arm_id": arm_id, "quality": 0.0, "reason": "ci_bounce"}),
                json.dumps({"arm_id": arm_id, "reward_scalar": 0.2, "reason": "partial_fail"}),
                "not-json",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    res = record_routing_economy_outcome(
        ops_dir=tmp_path,
        arm_id=arm_id,
        quality=1.0,
        verified=True,
        state_path=state_path,
        negative_ledger_path=neg_path,
    )
    assert res["recorded"] is True
    assert res["negative_ledger_ingested"] == 2
    reloaded = RoutingEconomy(state_path=state_path)
    stats = reloaded._racer.arm_stats(arm_id)
    assert stats["n"] == 3
    assert reloaded._racer._arms[arm_id].m2 > 0.0


@pytest.mark.skip(reason="Deferred pending PlanContractV1 for outcome_hooks.py")
def test_outcome_hooks_preserves_zero_reward_and_metadata(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    captured: list[Any] = []

    def _fake_record(repo_root: Path, rec: Any) -> dict[str, Any]:
        captured.append(rec)
        return {"recorded": True, "effective": False, "bandit_entry": None}

    with (
        patch("fractalpus.roles.outcomes.record_role_outcome", side_effect=_fake_record),
        patch("fractalpus.squads.personality_chemistry.evolve_persona_from_signal"),
    ):
        _record_active_bai_and_specialist_memory_on_retire(
            target_ops=ops_dir,
            cid="test-cid-9660",
            role_val="builder",
            gear_val="active",
            task_family="rsi",
            overlay_ids=["builder"],
            squad_id="godot-gdscript-squad",
            hat_ids=[],
            specialist_id="builder",
            evidence={
                "outcome_verified": True,
                "reward_scalar": 0.0,
                "model": "test-model-v1",
                "candidate_sha": "abc1234",
                "verifier_verdict": "PASS_WITH_NOTES",
                "ci_verdict": "failed",
            },
            five_state="VERIFIED_PASS",
        )

    assert len(captured) == 1
    meta = captured[0].metadata
    assert meta["reward_scalar"] == 0.0
    assert meta["model"] == "test-model-v1"
    assert meta["candidate_sha"] == "abc1234"
    assert meta["verifier_verdict"] == "PASS_WITH_NOTES"
    assert meta["ci_verdict"] == "failed"
