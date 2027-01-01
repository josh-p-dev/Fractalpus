"""Behavioral tests for CB-1 #8305: Bandit live-outcome truth & boot hydration."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.routing.decision_ledger import record_routing_ledger_outcome
from fractalpus.specialization.bandit import ContextualSpecializationBandit


def test_record_routing_ledger_outcome_verified_dual_writes(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    row = record_routing_ledger_outcome(
        source="retire",
        passed=True,
        role="builder",
        model_tier="worker",
        model="gemini-helium-low",
        task_family="bugfix",
        token_cost_usd=0.05,
        conversation_id="cid-cb1-1",
        wave_id="wave-cb1",
        ops_dir=ops_dir,
        pr_number=8305,
        candidate_sha="abc1234",
    )

    assert row["model"] == "gemini-helium-low"
    assert row["pr_number"] == 8305
    assert row["candidate_sha"] == "abc1234"
    assert row["outcome_verified"] is True
    assert row["verified_pass"] is True
    assert row["ci_passed"] is True

    ledger_path = ops_dir / "routing_ledger.jsonl"
    assert ledger_path.is_file()
    persisted = json.loads(ledger_path.read_text(encoding="utf-8").strip())
    assert persisted["outcome_verified"] is True
    assert persisted["pr_number"] == 8305
    assert persisted["candidate_sha"] == "abc1234"

    tier_outcomes_path = ops_dir / "tier_outcomes.jsonl"
    assert tier_outcomes_path.is_file()
    tier_row = json.loads(tier_outcomes_path.read_text(encoding="utf-8").strip())
    assert tier_row["outcome_verified"] is True
    assert tier_row["model"] == "gemini-helium-low"

    thompson_path = ops_dir / "routing" / "thompson_state.json"
    assert thompson_path.is_file()
    state = json.loads(thompson_path.read_text(encoding="utf-8"))
    assert state["total_verified_samples"] == 1
    assert state["arms"]["builder|worker|bugfix"]["n_observations"] == 1
    assert state["arms"]["builder|worker|bugfix"]["alpha"] == 2.0


def test_record_routing_ledger_outcome_unverified_does_not_claim_verified(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    row = record_routing_ledger_outcome(
        source="retire",
        passed=True,
        role="builder",
        model_tier="worker",
        model="gemini-helium-low",
        ops_dir=ops_dir,
    )

    assert row["outcome_verified"] is False
    assert row["verified_pass"] is False
    assert row["utilized_behavior_verified"] is False
    assert not (ops_dir / "tier_outcomes.jsonl").exists()
    assert not (ops_dir / "routing" / "thompson_state.json").exists()


def test_record_routing_ledger_outcome_verified_non_pr(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    row = record_routing_ledger_outcome(
        source="retire",
        passed=True,
        role="verifier",
        model_tier="worker",
        model="gemini-helium-low",
        ops_dir=ops_dir,
        verified_non_pr_outcome=True,
        verifier_verdict="PASS",
    )

    assert row["outcome_verified"] is True
    assert row["verified_non_pr_outcome"] is True
    assert row["verifier_verdict"] == "PASS"
    assert row["independent_verifier_passed"] is True
    assert (ops_dir / "tier_outcomes.jsonl").is_file()
    assert (ops_dir / "routing" / "thompson_state.json").is_file()


def test_bandit_hydrates_routing_ledger_on_boot(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    ledger_path = ops_dir / "routing_ledger.jsonl"
    # Mix malformed historical rows with real verified rows
    record_routing_ledger_outcome(
        source="retire",
        passed=True,
        role="builder",
        model_tier="worker",
        model="gemini-helium-low",
        task_family="cb1",
        ops_dir=ops_dir,
        pr_number=8305,
        candidate_sha="deadbeef",
    )
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write("{not valid json\n")
        fh.write("\n")

    bandit = ContextualSpecializationBandit(ops_dir=ops_dir)
    assert bandit.routing_ledger_samples >= 1
    arm = bandit.get_arm_state("builder", (), "worker", "cb1")
    assert arm.n_observations >= 1


def test_bandit_no_ops_dir_stays_cold(monkeypatch) -> None:
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    bandit = ContextualSpecializationBandit()
    assert bandit.routing_ledger_samples == 0
