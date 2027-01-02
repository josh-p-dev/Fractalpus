"""Live unmocked persistence tests for COMP-2 (#9922): deterministic RoleOutcomeV1 writes on retire."""

from __future__ import annotations

import json
import pathlib

from fractalpus.bus.retire_cells.outcome_hooks import (
    _record_active_bai_and_specialist_memory_on_retire,
)
from fractalpus.organ_probes.compounding_vitality_probe import (
    evaluate_compounding_vitality,
)
from fractalpus.roles.outcomes import (
    RoleOutcomeV1,
    load_bandit_state,
    record_role_outcome,
)


def _read_jsonl(path: pathlib.Path) -> list[dict[str, object]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_unverified_retirement_only_persists_honestly_without_bandit_credit(
    tmp_path: pathlib.Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    res = _record_active_bai_and_specialist_memory_on_retire(
        target_ops=ops_dir,
        cid="cid-unverified-retire-001",
        role_val="chief_of_staff",
        gear_val="active",
        task_family="ops_coordination",
        overlay_ids=[],
        squad_id="core-squad",
        hat_ids=[],
        specialist_id="chief_of_staff",
        evidence={"outcome_verified": False},
        five_state="UNVERIFIED_RETIREMENT_ONLY",
        observation_id="shift-unverified-001",
    )

    assert res["role_outcome_recorded"] is True
    assert res["role_outcome_effective"] is False
    assert res["role_outcome_verified"] is False
    assert res["bai_racer_updated"] is False
    assert res["persona_evolved"] is False

    roles_path = ops_dir / "roles" / "outcomes.jsonl"
    spec_path = ops_dir / "specialization" / "role_outcomes.jsonl"
    bandit_path = ops_dir / "roles" / "bandit_state.json"

    assert roles_path.is_file()
    assert spec_path.is_file()
    assert not bandit_path.exists()

    outcome_entries = _read_jsonl(roles_path)
    mirrored_entries = _read_jsonl(spec_path)
    assert outcome_entries
    assert mirrored_entries
    assert len(outcome_entries) == len(mirrored_entries)

    for row in (outcome_entries[-1], mirrored_entries[-1]):
        assert row["schema_version"] == "RoleOutcomeV1"
        assert row["role_id"] == "chief_of_staff"
        assert row["cid"] == "cid-unverified-retire-001"
        assert row["verified_pass"] is False
        assert row["first_pass_ci"] is False
        assert row["effective"] is False
        meta = row["metadata"]
        assert isinstance(meta, dict)
        assert meta["five_state"] == "UNVERIFIED_RETIREMENT_ONLY"
        assert meta["outcome_verified"] is False


def test_verified_pass_retire_persists_both_ledgers_and_updates_bandit(
    tmp_path: pathlib.Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    res = _record_active_bai_and_specialist_memory_on_retire(
        target_ops=ops_dir,
        cid="cid-verified-pass-001",
        role_val="builder",
        gear_val="active",
        task_family="bugfix",
        overlay_ids=["py-strict"],
        squad_id="core-squad",
        hat_ids=[],
        specialist_id="builder",
        evidence={
            "outcome_verified": True,
            "first_pass_ci": True,
            "done_sentinel_found": True,
            "done_sentinel_data": {"verdict": "pass"},
        },
        five_state="VERIFIED_PASS",
        observation_id="shift-verified-001",
    )

    assert res["role_outcome_recorded"] is True
    assert res["role_outcome_effective"] is True
    assert res["role_outcome_verified"] is True
    assert res["bai_racer_updated"] is True

    outcome_entries = _read_jsonl(ops_dir / "roles" / "outcomes.jsonl")
    mirrored_entries = _read_jsonl(ops_dir / "specialization" / "role_outcomes.jsonl")
    assert outcome_entries
    assert mirrored_entries
    assert len(outcome_entries) == len(mirrored_entries)

    for row in (outcome_entries[-1], mirrored_entries[-1]):
        assert row["verified_pass"] is True
        assert row["first_pass_ci"] is True
        assert row["effective"] is True
        assert row["metadata"]["five_state"] == "VERIFIED_PASS"
        assert row["metadata"]["outcome_verified"] is True

    bandit = load_bandit_state(tmp_path)
    assert "builder" in bandit
    assert bandit["builder"]["invocations"] == 1
    assert bandit["builder"]["effective_count"] == 1
    assert bandit["builder"]["alpha"] == 2.0
    assert bandit["builder"]["beta"] == 1.0


def test_direct_record_role_outcome_blocks_unverified_credit_and_always_mirrors(
    tmp_path: pathlib.Path,
) -> None:
    unverified = RoleOutcomeV1(
        role_id="reviewer",
        cid="cid-direct-unverified",
        verified_pass=True,
        first_pass_ci=True,
        effective=True,
        metadata={
            "five_state": "UNVERIFIED_RETIREMENT_ONLY",
            "outcome_verified": False,
        },
    )
    res = record_role_outcome(tmp_path, unverified, trigger_auto_evolve=False)
    assert res["recorded"] is True
    assert res["outcome_verified"] is False
    assert res["bandit_updated"] is False
    assert res["effective"] is False

    outcome_entries = _read_jsonl(tmp_path / ".ops" / "roles" / "outcomes.jsonl")
    mirrored_entries = _read_jsonl(tmp_path / ".ops" / "specialization" / "role_outcomes.jsonl")
    assert outcome_entries
    assert mirrored_entries
    assert len(outcome_entries) == len(mirrored_entries)
    assert outcome_entries[-1]["verified_pass"] is False
    assert outcome_entries[-1]["effective"] is False
    assert mirrored_entries[-1]["verified_pass"] is False
    assert mirrored_entries[-1]["effective"] is False
    assert load_bandit_state(tmp_path) == {}


def test_compounding_vitality_loop2_clears_missing_outcomes_after_unverified_retire(
    tmp_path: pathlib.Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'comp2'\n", encoding="utf-8")

    before = evaluate_compounding_vitality(tmp_path, strict=True)
    before_l2 = before["loops"]["specialization_outcomes"]
    assert "specialization:roles_outcomes_missing" in before_l2["violations"]
    assert "specialization:role_outcomes_missing" in before_l2["violations"]
    assert before_l2["roles_outcomes_count"] == 0
    assert before_l2["spec_outcomes_count"] == 0

    _record_active_bai_and_specialist_memory_on_retire(
        target_ops=ops_dir,
        cid="cid-probe-check-001",
        role_val="coordinator",
        gear_val="active",
        task_family="shift_closeout",
        overlay_ids=[],
        squad_id="core-squad",
        hat_ids=[],
        specialist_id="coordinator",
        evidence={"outcome_verified": False},
        five_state="UNVERIFIED_RETIREMENT_ONLY",
        observation_id="shift-probe-001",
    )

    after = evaluate_compounding_vitality(tmp_path, strict=True)
    after_l2 = after["loops"]["specialization_outcomes"]
    assert "specialization:roles_outcomes_missing" not in after_l2["violations"]
    assert "specialization:role_outcomes_missing" not in after_l2["violations"]
    assert after_l2["roles_outcomes_count"] > 0
    assert after_l2["spec_outcomes_count"] > 0
    assert after_l2["healthy"] is True
