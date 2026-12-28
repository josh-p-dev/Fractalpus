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
    assert ev["position_slot"] == "a_2"
    assert ev["overlay_id"] == "ovl-security-v1"
    assert ev["squad_id"] == "sq-security-v1"
    assert ev["semantic_task_family"] == "security_audit"


def test_3382_pilot_16_distinct_prompts_and_blinded_case_ids(tmp_path: Path) -> None:
    pairs = stratified_persona_pairs()
    prompts = [p.compile_system_prompt(include_pair_context=True) for p in pairs]
    assert len(set(prompts)) == len(pairs)

    seen_user_prompts: list[str] = []
    case = DEFAULT_SEEDED_FLAW_CASES[0]
    res = run_table2_persona_sensitivity_pilot(
        pairs=pairs[:2],
        k_repeats=2,
        case=case,
        synthesis_runner=lambda arm, c, sp, up: (
            seen_user_prompts.append(up) or {"ok": True, "text": f"{arm.arm_id} review", "model": "test-model"}
        ),
        jev_scorer=lambda arm, c, txt: 0.85 if arm.arm_id == pairs[0].arm_id else 0.25,
        target_model="test-model",
        receipt_path=tmp_path / "pilot_blind.json",
    )
    assert res["valid"] is True
    assert res["distinct_system_prompts"] == len(pairs[:2])
    assert seen_user_prompts
    for up in seen_user_prompts:
        assert case.case_id not in up
        assert case.flaw_kind not in up


def test_3382_pilot_fails_closed_on_zero_or_one_obs_and_model_mismatch(tmp_path: Path) -> None:
    pairs = stratified_persona_pairs(n_pairs=2)

    # 0 valid observations -> valid=False, INSUFFICIENT_OBSERVATIONS, low_persona_sensitivity=True
    res_zero = run_table2_persona_sensitivity_pilot(
        pairs=pairs,
        k_repeats=2,
        synthesis_runner=lambda arm, c, sp, up: {"ok": False, "text": "", "error": "boom"},
        jev_scorer=lambda arm, c, txt: 0.5,
        receipt_path=tmp_path / "pilot_zero.json",
    )
    assert res_zero["valid"] is False
    assert res_zero["valid_calls"] == 0
    assert res_zero["low_persona_sensitivity"] is True
    assert "INSUFFICIENT_OBSERVATIONS" in res_zero["warnings"]

    # Only 1 valid observation per pair -> valid=False, INSUFFICIENT_OBSERVATIONS
    calls_by_pair: dict[str, int] = {}

    def one_ok_runner(arm: PersonaArmSpec, c: Any, sp: str, up: str) -> dict[str, Any]:
        calls_by_pair[arm.arm_id] = calls_by_pair.get(arm.arm_id, 0) + 1
        if calls_by_pair[arm.arm_id] == 1:
            return {"ok": True, "text": "only first ok", "model": "req-model"}
        return {"ok": False, "text": "", "error": "timeout"}

    res_one = run_table2_persona_sensitivity_pilot(
        pairs=pairs,
        k_repeats=2,
        synthesis_runner=one_ok_runner,
        jev_scorer=lambda arm, c, txt: 0.9 if arm.arm_id == pairs[0].arm_id else 0.1,
        target_model="req-model",
        receipt_path=tmp_path / "pilot_one.json",
    )
    assert res_one["valid"] is False
    assert res_one["valid_calls"] == len(pairs)
    assert res_one["low_persona_sensitivity"] is True
    assert "INSUFFICIENT_OBSERVATIONS" in res_one["warnings"]

    # Returned model mismatch -> model_mismatch=True, MODEL_MISMATCH warning, valid=False
    res_mm = run_table2_persona_sensitivity_pilot(
        pairs=pairs,
        k_repeats=2,
        synthesis_runner=lambda arm, c, sp, up: {"ok": True, "text": "ok", "model": "other-model"},
        jev_scorer=lambda arm, c, txt: 0.9 if arm.arm_id == pairs[0].arm_id else 0.1,
        target_model="req-model",
        receipt_path=tmp_path / "pilot_mm.json",
    )
    assert res_mm["model_mismatch"] is True
    assert res_mm["observed_model"] == "other-model"
    assert "MODEL_MISMATCH" in res_mm["warnings"]
    assert res_mm["valid"] is False


def test_3382_stratified_pairs_rejects_above_domain_max() -> None:
    with pytest.raises(ValueError, match="1024"):
        stratified_persona_pairs(n_pairs=1025)


def test_3380_placebo_demotion_despite_high_uncertainty_third_arm(tmp_path: Path) -> None:
    ledger_path = tmp_path / "neg_third.jsonl"
    placebo = "+++++__+++++|a_2|placebo"
    weak = "-----__-----|a_2|security"
    noisy = "+-+-+__+++++|a_2|security"
    racer = NormalMixtureBAIRacer(
        [placebo, weak, noisy],
        sigma=0.1,
        placebo_arm_id=placebo,
        negative_ledger_path=ledger_path,
    )
    # Record the noisy third arm FIRST at 0.99 (n=1, wide CS) so it is the global
    # leader and cannot separate weak, forcing placebo-only elimination.
    racer.record(noisy, 0.99)
    for _ in range(30):
        racer.record(placebo, 0.92)
        racer.record(weak, 0.08)

    assert weak in racer.eliminated_arms
    entries = load_negative_ledger(ledger_path, verify=True)
    assert any(e.arm_id == weak and e.beaten_by_placebo for e in entries)


def test_p1_1_mixed_legacy_and_8tuple_scorecards_lookup_and_overlays(tmp_path: Path) -> None:
    from fractalpus.specialization.models import RoleOutcomeEventV1, RoleScorecardV1
    from fractalpus.specialization.overlays import _overlay_outcome_stats
    from fractalpus.specialization.selector import _lookup_scorecard
    from fractalpus.specialization.store import SpecializationStore

    store = SpecializationStore(tmp_path / "spec", resolve_worktree=False, auto_evolve=False)
    legacy_card = RoleScorecardV1(
        role_id="builder",
        prompt_sha256="sha1",
        task_family="security",
        n_attempts=2,
        n_verified=1,
    )
    attr_event = RoleOutcomeEventV1(
        event_id="ev-attr-1",
        outcome_link_id="link-1",
        receipt_id="rcpt-1",
        conversation_id="cid-attr-1",
        role_id="builder",
        overlay_ids=("sec-hardening",),
        prompt_sha256="sha2",
        task_family="security",
        verified_pass=True,
        first_pass_merge=True,
        ci_passed=True,
        independent_verifier_passed=True,
        utilized_behavior_verified=True,
        persona_pair_id="pairA",
        position_slot="a_2",
        overlay_id="sec-hardening",
        squad_id="sec-squad",
        semantic_task_family="security",
    )
    store.ingest_outcome_event(attr_event)
    scorecards = store.load_scorecards()
    scorecards[("builder", "sha1", "security")] = legacy_card

    found = _lookup_scorecard(scorecards, "builder", "sha2", "security")
    assert found is not None
    assert found.role_id == "builder"

    n_ov, rate_ov = _overlay_outcome_stats("sec-hardening", [], scorecards)
    assert n_ov == 1
    assert rate_ov == 1.0


def test_p1_2_multi_squad_replace_role_outcome_preserves_both_squads(tmp_path: Path) -> None:
    from fractalpus.bus_cells.routing_telemetry_cell import _replace_role_outcome
    from fractalpus.specialization.models import RoleOutcomeEventV1
    from fractalpus.specialization.store import SpecializationStore

    store = SpecializationStore(tmp_path / "spec", resolve_worktree=False, auto_evolve=False)
    ev_a = RoleOutcomeEventV1(
        event_id="ev-a",
        outcome_link_id="l-a",
        receipt_id="r-a",
        conversation_id="cid-a",
        role_id="builder",
        overlay_ids=("ov-a",),
        prompt_sha256="shared-sha",
        task_family="security",
        verified_pass=True,
        utilized_behavior_verified=True,
        persona_pair_id="pair-a",
        position_slot="a_1",
        overlay_id="ov-a",
        squad_id="squad-alpha",
        semantic_task_family="security",
    )
    ev_b = RoleOutcomeEventV1(
        event_id="ev-b",
        outcome_link_id="l-b",
        receipt_id="r-b",
        conversation_id="cid-b",
        role_id="builder",
        overlay_ids=("ov-b",),
        prompt_sha256="shared-sha",
        task_family="security",
        verified_pass=False,
        utilized_behavior_verified=True,
        persona_pair_id="pair-b",
        position_slot="a_1",
        overlay_id="ov-b",
        squad_id="squad-beta",
        semantic_task_family="security",
    )
    _replace_role_outcome(store, ev_a, {"outcome_verified": True})
    _replace_role_outcome(store, ev_b, {"outcome_verified": True})
    cards = store.load_scorecards()
    squad_ids = {sc.squad_id for sc in cards.values()}
    assert squad_ids == {"squad-alpha", "squad-beta"}


def test_p1_3_lock_timeout_never_overwrites_racer_and_concurrent_rmw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from fractalpus.bus.retire import _record_active_bai_and_specialist_memory_on_retire

    ops_dir = tmp_path / ".ops"
    racer_path = ops_dir / "specialization" / "bai_racer_state.json"
    arm = "pair1|a_2|security"
    initial = NormalMixtureBAIRacer([arm], enforce_placebo=True)
    for _ in range(5):
        initial.record(arm, 0.9)
    initial.save(racer_path)

    def _boom_update(*_args: object, **_kwargs: object) -> tuple[NormalMixtureBAIRacer, dict[str, object]]:
        raise TimeoutError("simulated lock timeout")

    monkeypatch.setattr(NormalMixtureBAIRacer, "update_atomic", classmethod(_boom_update))
    res = _record_active_bai_and_specialist_memory_on_retire(
        target_ops=ops_dir,
        cid="cid-timeout",
        role_val="builder",
        gear_val="active",
        task_family="security",
        overlay_ids=["ov1"],
        squad_id="sq1",
        hat_ids=[],
        specialist_id="builder:ov1",
        evidence={"outcome_verified": True, "reward_scalar": 0.1},
        five_state="VERIFIED_PASS",
        persona_pair_id="pair1",
        position_slot="a_2",
    )
    assert res["bai_racer_updated"] is False
    monkeypatch.undo()
    reloaded = NormalMixtureBAIRacer.load(racer_path)
    assert reloaded._arms[arm].n == 5

    # Concurrent two-writer RMW regression test
    def _writer(prefix: str) -> None:
        for i in range(5):
            NormalMixtureBAIRacer.update_atomic(
                racer_path,
                lambda r, idx=i: r.record(arm, 0.8, observation_id=f"{prefix}-{idx}"),
            )

    t1 = threading.Thread(target=_writer, args=("w1",))
    t2 = threading.Thread(target=_writer, args=("w2",))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    final = NormalMixtureBAIRacer.load(racer_path)
    assert final._arms[arm].n == 15


def test_p1_4_bai_partitions_comparisons_by_seat_and_task_family() -> None:
    docs_arm = "pairA|a_2|docs"
    sec_arm = "pairA|a_2|security"
    racer = NormalMixtureBAIRacer([docs_arm, sec_arm], sigma=0.1, enforce_placebo=False)
    for _ in range(20):
        racer.record(docs_arm, 0.95)
    racer.record(sec_arm, 0.10)
    assert sec_arm not in racer.eliminated_arms
    assert sec_arm in racer.active_arms


def test_p1_5_and_6_utilization_veto_and_placebo_precedence(tmp_path: Path) -> None:
    from fractalpus.bus.retire import (
        _has_utilization_veto,
        _record_active_bai_and_specialist_memory_on_retire,
        _resolve_role_outcome_attribution,
    )

    assert _has_utilization_veto({"utilized_behavior_verified": False}) is True
    assert _has_utilization_veto({"done_sentinel_data": {"utilization": {"utilized_behavior_verified": False}}}) is True
    assert _has_utilization_veto({"utilized_behavior_verified": True}) is False

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    vetoed = _record_active_bai_and_specialist_memory_on_retire(
        target_ops=ops_dir,
        cid="cid-veto",
        role_val="builder",
        gear_val="active",
        task_family="security",
        overlay_ids=["ov1"],
        squad_id="sq1",
        hat_ids=[],
        specialist_id="builder:ov1",
        evidence={"outcome_verified": True, "reward_scalar": 1.0},
        five_state="VERIFIED_PASS",
        persona_pair_id="pair1",
        position_slot="a_2",
        utilized_behavior_verified=False,
    )
    assert vetoed["bai_racer_updated"] is False
    assert vetoed["bai_racer_skipped_reason"] == "utilized_behavior_vetoed"

    attr_rejected = _record_active_bai_and_specialist_memory_on_retire(
        target_ops=ops_dir,
        cid="cid-rej",
        role_val="builder",
        gear_val="active",
        task_family="general",
        overlay_ids=[],
        squad_id="",
        hat_ids=[],
        specialist_id="builder",
        evidence={"outcome_verified": True, "reward_scalar": 1.0},
        five_state="VERIFIED_PASS",
        attribution_rejected=True,
    )
    assert attr_rejected["bai_racer_updated"] is False
    assert attr_rejected["bai_racer_skipped_reason"] == "attribution_rejected"

    placebo_attr = _resolve_role_outcome_attribution(
        card={"selection_arm": "placebo", "task_family": "general"},
        pre_dispatch_binding={},
        squad_overlay={},
        ctx={},
        done_data=None,
        owned_globs=(),
        role_val="builder",
        level_val="L3",
        slot="a_2",
        resolved_wave_id="w1",
    )
    assert placebo_attr["is_placebo"] is True
    assert placebo_attr["persona_pair_id"] == "placebo"


def test_p1_7_8_and_p2_oracle_model_honesty_and_case_coverage(tmp_path: Path) -> None:
    from fractalpus.specialization.live_persona_oracle import (
        SeededFlawCase,
        _live_synthesis_call,
        run_table2_persona_sensitivity_pilot,
    )

    seen_kwargs: dict[str, object] = {}

    class _FakeClient:
        def ask_text(self, _prompt: str, **kwargs: object) -> object:
            seen_kwargs.update(kwargs)
            return type("R", (), {"ok": True, "text": "ok", "model": "m1"})()

    pairs = stratified_persona_pairs(n_pairs=2)
    cases = [
        SeededFlawCase("c1", "security", "auth", "bypass", "p1"),
        SeededFlawCase("c2", "security", "auth", "bypass", "p2"),
    ]
    _live_synthesis_call(
        _FakeClient(),
        pairs[0],
        cases[0],
        "sys",
        "usr",
        target_model="m1",
    )
    assert seen_kwargs.get("use_cache") is False

    # Duplicate arm IDs rejected
    with pytest.raises(ValueError, match="Duplicate arm_id"):
        run_table2_persona_sensitivity_pilot(
            pairs=[pairs[0], pairs[0]],
            cases=cases,
            k_repeats=2,
            receipt_path=tmp_path / "dup.json",
            allow_live_clients=False,
        )

    # Mixed models without target_model flagged as MODEL_MISMATCH
    res_mixed = run_table2_persona_sensitivity_pilot(
        pairs=pairs,
        cases=cases,
        k_repeats=2,
        receipt_path=tmp_path / "mixed.json",
        allow_live_clients=False,
        synthesis_runner=lambda p, _c, _s, _u: {
            "ok": True,
            "text": "ok",
            "model": "model-a" if p.arm_id == pairs[0].arm_id else "model-b",
        },
        jev_scorer=lambda p, _c, _t: {"ok": True, "score": 0.9 if p.arm_id == pairs[0].arm_id else 0.2},
    )
    assert res_mixed["model_mismatch"] is True
    assert res_mixed["valid"] is False

    # Missing model ID on scored call flagged as MODEL_MISMATCH
    res_missing = run_table2_persona_sensitivity_pilot(
        pairs=pairs,
        cases=cases,
        k_repeats=2,
        receipt_path=tmp_path / "missing_model.json",
        allow_live_clients=False,
        synthesis_runner=lambda _p, _c, _s, _u: {"ok": True, "text": "ok", "model": ""},
        jev_scorer=lambda _p, _c, _t: {"ok": True, "score": 0.8},
    )
    assert res_missing["model_mismatch"] is True
    assert res_missing["valid"] is False


def test_p2_negative_ledger_rejects_malformed_recognized_schema(tmp_path: Path) -> None:
    ledger_path = tmp_path / "neg_malformed.jsonl"
    ledger_path.write_text(
        '{"schema_version": "unrelated_v1", "foo": "bar"}\n'
        '{"schema_version": "negative_ledger_entry_v1", "arm_id": "a1"}\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="missing required"):
        load_negative_ledger(ledger_path, verify=True)



