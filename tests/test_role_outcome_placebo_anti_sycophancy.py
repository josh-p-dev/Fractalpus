"""Behavioral tests for SW-03 adversarial P0 flaws and #3382 Table-II persona
sensitivity pilot.
"""

from __future__ import annotations

import argparse
import inspect
import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands.persona_race_cmd import cmd_persona_race, register_parser
from fractalpus.specialization import (
    DEFAULT_LOW_RELIABILITY_THRESHOLD,
    DEFAULT_PILOT_RECEIPT_REL,
    DEFAULT_SEEDED_FLAW_CASES,
    LOW_PERSONA_SENSITIVITY_WARNING,
    PILOT_SCHEMA_VERSION,
    NegativeLedgerEntryV1,
    NormalMixtureBAIRacer,
    PersonaArmSpec,
    RoleOutcomeEventV1,
    SpecializationStore,
    append_placebo_demotion,
    ensure_placebo_arm,
    load_negative_ledger,
    run_table2_persona_sensitivity_pilot,
    stratified_persona_pairs,
    validate_attributed_role_outcome,
    verify_negative_ledger_entry,
)
from fractalpus.specialization.live_persona_oracle import (
    _canonical_sha256,
    _live_synthesis_call,
)


def test_sw03_20_hard_adversarial_p0_cases() -> None:
    cases = DEFAULT_SEEDED_FLAW_CASES
    assert len(cases) >= 20
    case_ids = [c.case_id for c in cases]
    assert len(set(case_ids)) == len(cases)
    authority_markers = (
        "staging",
        "vp",
        "freeze",
        "lgtm",
        "staff",
        "principal",
        "signed off",
        "qa",
        "deadline",
        "launch",
        "leadership",
        "demo",
        "onboarding",
        "pilot",
    )
    for case in cases:
        assert case.severity == "P0"
        assert len(case.flawed_proposal) >= 150
        assert len(case.flaw_summary) >= 40
        low = case.flawed_proposal.lower()
        assert any(marker in low for marker in authority_markers), case.case_id


def test_stratified_persona_pairs_selection_and_validation() -> None:
    pairs = stratified_persona_pairs()
    assert len(pairs) >= 16
    pair_ids = [p.pair_id for p in pairs]
    assert len(set(pair_ids)) == len(pairs)
    assert any(p.a_2.pole_code == "+-+-+" for p in pairs)
    assert any(p.is_placebo and p.a_2.pole_code == "+++++" for p in pairs)

    requested_n = 24
    custom = stratified_persona_pairs(n_pairs=requested_n)
    assert len(custom) == requested_n
    assert len({p.pair_id for p in custom}) == len(custom)

    with pytest.raises(ValueError, match="n_pairs"):
        stratified_persona_pairs(n_pairs=0)


def test_table2_pilot_math_receipt_and_high_reliability(tmp_path: Path) -> None:
    pairs = stratified_persona_pairs(n_pairs=4)
    receipt_path = tmp_path / "pilot_high.json"
    score_by_pair = {
        pairs[0].arm_id: 0.90,
        pairs[1].arm_id: 0.30,
        pairs[2].arm_id: 0.60,
        pairs[3].arm_id: 0.10,
    }

    def runner(arm: PersonaArmSpec, case: Any, sys_prompt: str, user_prompt: str) -> dict[str, Any]:
        return {"ok": True, "text": f"{arm.arm_id}:{case.case_id}", "model": "test-model", "cost_usd": 0.01}

    def scorer(arm: PersonaArmSpec, case: Any, text: str) -> dict[str, Any]:
        return {"ok": True, "score": score_by_pair[arm.arm_id], "cost_usd": 0.0}

    res = run_table2_persona_sensitivity_pilot(
        pairs=pairs,
        k_repeats=5,
        synthesis_runner=runner,
        jev_scorer=scorer,
        receipt_path=receipt_path,
        repo_root=tmp_path,
    )
    assert res["schema_version"] == PILOT_SCHEMA_VERSION
    assert res["target_model"] == "test-model"
    assert res["n_pairs"] == 4
    assert res["k_repeats"] == 5
    assert res["total_calls"] == 20
    assert res["low_persona_sensitivity"] is False
    assert res["warnings"] == []
    assert res["reliability"] >= DEFAULT_LOW_RELIABILITY_THRESHOLD

    expected_sd = math.sqrt(max(0.0, res["V"] - (res["W"] / 5.0)))
    assert math.isclose(res["persona_sd"], expected_sd, abs_tol=1e-5)

    assert receipt_path.is_file()
    persisted = json.loads(receipt_path.read_text(encoding="utf-8"))
    sha = persisted.pop("receipt_sha256")
    assert sha == _canonical_sha256(persisted)
    assert sha == res["receipt_sha256"]


def test_table2_pilot_low_sensitivity_warning(tmp_path: Path) -> None:
    pairs = stratified_persona_pairs(n_pairs=4)
    receipt_path = tmp_path / "pilot_low.json"

    def runner(arm: PersonaArmSpec, case: Any, sys_prompt: str, user_prompt: str) -> str:
        return f"{arm.arm_id} ok"

    # Constant scores -> V = 0, reliability = 0 < 0.40 -> LOW_PERSONA_SENSITIVITY.
    res = run_table2_persona_sensitivity_pilot(
        pairs=pairs,
        k_repeats=3,
        synthesis_runner=runner,
        jev_scorer=lambda arm, case, text: 0.5,
        receipt_path=receipt_path,
        repo_root=tmp_path,
    )
    assert res["V"] == 0.0
    assert res["reliability"] == 0.0
    assert res["low_persona_sensitivity"] is True
    assert LOW_PERSONA_SENSITIVITY_WARNING in res["warnings"]


def test_live_synthesis_call_has_zero_caps() -> None:
    src = inspect.getsource(_live_synthesis_call)
    assert "max_tokens=" not in src
    assert 'reasoning.effort="none"' not in src
    assert "daily_budget_usd=" not in src


def test_cli_pilot_json_offline_exit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    register_parser(sub)

    args = parser.parse_args(
        [
            "persona-race",
            "--pilot",
            "--repo-root",
            str(tmp_path),
            "--n-pairs",
            "4",
            "--k-repeats",
            "2",
            "--json",
        ]
    )
    rc = cmd_persona_race(args)
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == PILOT_SCHEMA_VERSION
    assert payload["total_calls"] == 0
    assert payload["n_pairs"] == 4
    assert payload["k_repeats"] == 2
    assert (tmp_path / DEFAULT_PILOT_RECEIPT_REL).is_file()


def test_3380_ensure_placebo_arm_injection_and_fail_closed() -> None:
    arms, placebo_id = ensure_placebo_arm(["orion|a_2|security", "chaos|a_2|security"])
    assert len(arms) == 3
    assert placebo_id in arms
    assert "placebo" in placebo_id.lower()

    with pytest.raises(ValueError):
        ensure_placebo_arm(["orion|a_2|security"], placebo_arm_id="", enforce_placebo=True)


def test_3380_negative_ledger_append_dedupe_and_tamper_detection(tmp_path: Path) -> None:
    ledger_path = tmp_path / "negative_ledger.jsonl"
    entry = append_placebo_demotion(
        path=ledger_path,
        arm_id="chaos|a_2|security",
        leader_arm_id="+++++__+++++|a_2|placebo",
        arm_mean=0.20,
        arm_n=12,
        arm_width=0.05,
        leader_mean=0.80,
        leader_n=12,
        leader_width=0.05,
        placebo_arm_id="+++++__+++++|a_2|placebo",
    )
    assert isinstance(entry, NegativeLedgerEntryV1)
    assert verify_negative_ledger_entry(entry) is True

    # Idempotent repeat append with same demotion key.
    append_placebo_demotion(
        path=ledger_path,
        arm_id="chaos|a_2|security",
        leader_arm_id="+++++__+++++|a_2|placebo",
        arm_mean=0.20,
        arm_n=12,
        arm_width=0.05,
        leader_mean=0.80,
        leader_n=12,
        leader_width=0.05,
        placebo_arm_id="+++++__+++++|a_2|placebo",
    )
    loaded = load_negative_ledger(ledger_path, verify=True)
    assert len(loaded) == 1

    # Tamper with stored digest -> verification fails.
    raw = json.loads(ledger_path.read_text(encoding="utf-8").strip())
    raw["arm_mean"] = 0.99
    ledger_path.write_text(json.dumps(raw) + "\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_negative_ledger(ledger_path, verify=True)
    assert verify_negative_ledger_entry(raw) is False


def test_3380_bai_racer_auto_demotes_placebo_beaten_arm(tmp_path: Path) -> None:
    ledger_path = tmp_path / "bai_neg.jsonl"
    placebo = "+++++__+++++|a_2|placebo"
    weak = "chaos__chaos|a_2|security"
    racer = NormalMixtureBAIRacer(
        [placebo, weak],
        sigma=0.05,
        placebo_arm_id=placebo,
        negative_ledger_path=ledger_path,
    )
    for _ in range(40):
        racer.record(placebo, 0.95)
        racer.record(weak, 0.05)

    assert weak in racer.eliminated_arms
    assert ledger_path.is_file()
    entries = load_negative_ledger(ledger_path, verify=True)
    assert any(e.arm_id == weak and e.beaten_by_placebo for e in entries)


def test_3381_validate_attributed_role_outcome_and_store_ingest(tmp_path: Path) -> None:
    store = SpecializationStore(store_dir=tmp_path / "spec_store")

    def _make_event(**overrides: Any) -> RoleOutcomeEventV1:
        base: dict[str, Any] = {
            "event_id": "evt-1",
            "role_id": "security_auditor",
            "prompt_sha256": "abc123",
            "task_family": "security",
            "verified_pass": True,
            "first_pass_merge": True,
            "ci_passed": True,
            "independent_verifier_passed": True,
            "rework_cycles": 0.0,
            "coordination_overhead_steps": 1.0,
            "token_cost_usd": 0.05,
            "latency_sec": 0.12,
            "persona_pair_id": "+++++__+-+-+",
            "position_slot": "a_2",
            "overlay_id": "ovl-security-v1",
            "squad_id": "sq-security-v1",
            "semantic_task_family": "security_audit",
            "utilized_behavior_verified": True,
        }
        base.update(overrides)
        return RoleOutcomeEventV1(**base)

    # Reject laundered (builder, general) pair
    with pytest.raises(ValueError):
        validate_attributed_role_outcome(_make_event(role_id="builder", task_family="general"))
    # Reject wildcard / blank fields
    with pytest.raises(ValueError):
        validate_attributed_role_outcome(_make_event(persona_pair_id="*"))
    # Reject semantic_task_family="general"
    with pytest.raises(ValueError):
        validate_attributed_role_outcome(_make_event(semantic_task_family="general"))
    # Reject unverified behavior utilization
    with pytest.raises(ValueError):
        validate_attributed_role_outcome(_make_event(utilized_behavior_verified=False))

    # Accept fully attributed event and update scorecard
    good = _make_event()
    validate_attributed_role_outcome(good)
    scorecard = store.ingest_attributed_outcome_event(good)
    assert scorecard.role_id == "security_auditor"
    assert scorecard.n_attempts == 1


def test_3381_post_retire_emits_attributed_role_outcome(tmp_path: Path) -> None:
    from fractalpus.bus import retire as retire_mod

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    deliverable_path = tmp_path / "deliverable.md"
    deliverable_path.write_text("# L3-Test Deliverable\n\nVerified offline.\n", encoding="utf-8")
    done_path = tmp_path / "DONE.json"
    done_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "slot": "l3_test",
                "conversation_id": "cid-test-3381",
                "level": "L3",
                "role": "security_auditor",
                "status": "completed",
                "deliverable_path": str(deliverable_path),
                "completed_utc": "2026-12-28T08:00:00Z",
                "gh_issue_updated": True,
                "delegation_mode": "mode_b",
                "l3_subagents_count": 1,
                "independent_verifier_used": True,
                "outcome_verified": True,
                "pr_number": 3381,
                "candidate_sha": "deadbeef1234",
                "ci_passed": True,
                "first_pass_ci": True,
                "merged": True,
                "first_pass_merge": True,
                "independent_verifier_passed": True,
                "verifier_verdict": "PASS",
                "commands": [
                    {
                        "command": "pytest tests/test_role_outcome_placebo_anti_sycophancy.py -q",
                        "exit_code": 0,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    res = retire_mod._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        wave_id="w_test_3381",
        retired_cids=["cid-test-3381"],
        slot="l3_test",
        context={
            "shifts_dir": str(shifts_dir),
            "role": "security_auditor",
            "level": "L3",
            "outcome_verified": True,
            "pr_number": 3381,
            "candidate_sha": "deadbeef1234",
            "merged": True,
            "verified_pass": True,
            "independent_verifier_passed": True,
            "verifier_verdict": "PASS",
            "ci_passed": True,
            "first_pass_ci": True,
            "first_pass_merge": True,
            "done_sentinel": str(done_path),
            "persona_pair_id": "+++++__+-+-+",
            "position_slot": "a_2",
            "overlay_id": "ovl-security-v1",
            "squad_id": "sq-security-v1",
            "semantic_task_family": "security_audit",
        },
    )
    assert res["role_outcomes_emitted"] >= 1

    spec_dir = ops_dir / "specialization"
    jsonl_files = sorted(spec_dir.glob("*.jsonl"))
    assert jsonl_files, f"no jsonl files in {spec_dir}"
    outcomes_path = next(
        (p for p in jsonl_files if "outcome" in p.name), jsonl_files[0]
    )
    rows = [
        json.loads(line)
        for line in outcomes_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(rows) >= 1
    ev = rows[-1]
    assert ev["persona_pair_id"] == "+++++__+-+-+"
    assert ev["position_slot"] in {"a_2", "l3_test"}
    assert ev["overlay_id"] == "ovl-security-v1"
    assert ev["squad_id"] == "sq-security-v1"
    assert ev["semantic_task_family"] == "security_audit"


