"""Behavioral tests for causal blame attribution, DecisionEffectV1 credit, and backlog custody."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.bus import retire as bus_retire
from fractalpus.calibration.brier_tracker import (
    load_outcomes,
    record_causal_blame_outcome,
    sync_causal_blame_to_brier,
)
from fractalpus.causal_replay import (
    CAUSAL_BLAME_LEDGER_FILENAME,
    append_causal_blame_record,
    build_retire_causal_blame_record,
    compute_failure_signature,
    load_causal_blame_records,
)
from fractalpus.effective_work import (
    STATUS_INTEGRATION_GAP,
    STATUS_UNREALIZED_POTENTIAL,
    load_integration_backlog,
    upsert_integration_backlog,
)
from fractalpus.octopus_reflexes.immune_reflex import run_failure_immune_reflex


def _read_jsonl(path: Path) -> list[dict[str, object]]:
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_retire_causal_blame_updates_brier_and_thompson_on_verified_defect(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    cid = "11111111-2222-4333-8444-555555555555"

    res = bus_retire._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        wave_id="blame-wave-1",
        retired_cids=[cid],
        context={
            "active_gear": "high",
            "level": "L2",
            "role": "builder",
            "pr_number": 901,
            "candidate_sha": "abc901",
            "ci_passed": True,
            "merged": True,
            "predicted_defect_prob": 0.2,
            "decision_effect": {
                "producer_id": "worker_builder",
                "claimed_state": "EFFECTIVE",
                "default_on": True,
                "activation_mechanism": "post_retire_hook",
                "provenance": "live_execution",
            },
            "downstream_consumed": False,
        },
    )

    assert res["causal_blame_records_emitted"] == 1
    assert res["brier_outcomes_emitted"] == 1

    blame_rows = load_causal_blame_records(ops_dir)
    assert len(blame_rows) == 1
    blame = blame_rows[0]
    assert blame["primary_blame_node"] == "downstream_consumption"
    assert blame["actual_defect"] is True
    assert blame["operational_credit"] == 0.0
    assert blame["counterfactual_reproduced"] is True

    outcomes, quarantined = load_outcomes(ops_dir / "calibration_outcomes.jsonl")
    assert not quarantined
    assert len(outcomes) == 1
    assert outcomes[0].persona == "builder:high"
    assert outcomes[0].actual_defect is True
    assert outcomes[0].predicted_prob == pytest.approx(0.2)
    assert outcomes[0].evidence_ref == f"causal_blame:{blame['blame_id']}"

    # Idempotent sync does not duplicate already-ingested causal blame rows.
    assert sync_causal_blame_to_brier(ops_dir) == 0


def test_bare_retirement_does_not_pollute_causal_blame_or_brier(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    cid = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"

    res = bus_retire._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        wave_id="bare-retire-wave",
        retired_cids=[cid],
        context={"role": "builder", "active_gear": "medium"},
    )

    assert res["causal_blame_records_emitted"] == 0
    assert res["brier_outcomes_emitted"] == 0
    assert not (ops_dir / CAUSAL_BLAME_LEDGER_FILENAME).exists()
    outcomes, _ = load_outcomes(ops_dir / "calibration_outcomes.jsonl")
    assert outcomes == []

    # Direct record_causal_blame_outcome also rejects unverified blame records.
    unverified = build_retire_causal_blame_record(
        conversation_id=cid,
        outcome_verified=False,
        retirement_only=True,
    )
    assert record_causal_blame_outcome(
        unverified, outcomes_path=ops_dir / "calibration_outcomes.jsonl"
    ) is None


def test_merge_only_without_downstream_consumption_receives_zero_operational_credit() -> None:
    # Plain merge without DecisionEffectV1 proof never earns operational_credit.
    plain_merge = bus_retire._extract_verified_outcome_evidence(
        {"pr_number": 77, "merged": True},
        {},
        False,
    )
    assert plain_merge["operational_credit"] == 0.0
    assert plain_merge["decision_effect_state"] == "UNVERIFIED_MERGE_ONLY"

    # Declared DecisionEffectV1 lacking consumer / behavioral delta rejects merge credit.
    rejected_effect = bus_retire._extract_verified_outcome_evidence(
        {},
        {
            "pr_number": 78,
            "merged": True,
            "ci_passed": True,
            "decision_effect": {
                "producer_id": "causal_replay",
                "claimed_state": "EFFECTIVE",
                "default_on": True,
                "activation_mechanism": "bus_retire",
                "provenance": "live_execution",
            },
        },
        False,
    )
    assert rejected_effect["operational_credit"] == 0.0
    assert rejected_effect["verified_pass"] is False
    assert rejected_effect["reward_scalar"] == 0.0
    assert rejected_effect["decision_effect_enforced"] is True

    # Complete 4-gate DecisionEffectV1 with distinct consumer + behavioral delta earns credit.
    accepted_effect = bus_retire._extract_verified_outcome_evidence(
        {},
        {
            "pr_number": 79,
            "merged": True,
            "ci_passed": True,
            "decision_contract": {
                "producer_id": "causal_replay",
                "identified_consumer": "brier_tracker",
                "activation_mechanism": "bus_retire",
                "default_on": True,
            },
            "decision_effect": {
                "claimed_state": "EFFECTIVE",
                "provenance": "live_execution",
                "behavioral_delta": {
                    "metric": "brier_outcomes_written",
                    "before": 0,
                    "after": 1,
                    "observed_by": "brier_tracker",
                    "provenance": "live_execution",
                },
            },
        },
        False,
    )
    assert accepted_effect["operational_credit"] == 1.0
    assert accepted_effect["verified_pass"] is True
    assert accepted_effect["reward_scalar"] == 1.0
    assert accepted_effect["decision_effect_state"] == "EFFECTIVE"


def test_pareto_bandit_does_not_credit_unpassed_merge_only_row(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    bus_retire._update_pareto_bandit_on_retire(
        target_ops=ops_dir,
        shift_records=[
            {
                "conversation_id": "merge-only-1",
                "model": "test-worker-arm",
                "outcome_verified": True,
                "merged": True,
                "passed": False,
                "actual_usd": 0.1,
            }
        ],
    )
    state = json.loads((ops_dir / "routing" / "pareto_bandit_state.json").read_text(encoding="utf-8"))
    assert state["arms"]["test-worker-arm"]["direct_mean"] == pytest.approx(0.0)


def test_transactional_backlog_custody_transfer_preserves_open_items_and_history(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    retiring_cid = "22222222-3333-4444-8555-666666666666"

    upsert_integration_backlog(
        ops_dir,
        [
            {
                "organ_id": "organ.gap_a",
                "classification": STATUS_INTEGRATION_GAP,
                "gap_type": STATUS_INTEGRATION_GAP,
                "owner": f"worker:{retiring_cid}",
                "status": "open",
            },
            {
                "organ_id": "organ.unrealized_b",
                "classification": STATUS_UNREALIZED_POTENTIAL,
                "gap_type": STATUS_INTEGRATION_GAP,
                "owner": retiring_cid,
                "status": "open",
            },
            {
                "organ_id": "organ.other_owner",
                "classification": STATUS_UNREALIZED_POTENTIAL,
                "gap_type": STATUS_INTEGRATION_GAP,
                "owner": "worker:still-alive",
                "status": "open",
            },
        ],
        source="stage2_seed",
    )

    res = bus_retire._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        wave_id="custody-wave",
        retired_cids=[retiring_cid],
        context={
            "staged_backlog_items": [
                {
                    "organ_id": "organ.staged_on_retire",
                    "classification": STATUS_UNREALIZED_POTENTIAL,
                    "gap_type": STATUS_INTEGRATION_GAP,
                }
            ]
        },
    )

    assert res["backlog_transferred_count"] == 3
    transfer = res["backlog_custody_transfer"]
    assert transfer["ok"] is True
    assert transfer["preserved_open_count"] == 4

    after = load_integration_backlog(ops_dir)
    entries = after["entries"]
    expected_ids = (
        "organ.gap_a",
        "organ.unrealized_b",
        "organ.other_owner",
        "organ.staged_on_retire",
    )
    assert len(entries) >= len(expected_ids)
    for expected_id in expected_ids:
        assert expected_id in entries
    assert entries["organ.gap_a"]["owner"] == "org"
    assert entries["organ.gap_a"]["previous_owners"] == [f"worker:{retiring_cid}"]
    assert entries["organ.gap_a"]["operational_credit"] == 0.0
    assert entries["organ.gap_a"]["compost_eligible"] is False
    assert entries["organ.unrealized_b"]["owner"] == "org"
    assert entries["organ.unrealized_b"]["previous_owners"] == [retiring_cid]
    assert entries["organ.other_owner"]["owner"] == "worker:still-alive"
    assert entries["organ.staged_on_retire"]["owner"] == "org"
    assert entries["organ.staged_on_retire"]["previous_owners"] == [f"worker:{retiring_cid}"]


def test_corrupt_integration_backlog_fails_closed_without_overwrite(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    backlog_file = ops_dir / "integration_backlog.json"
    backlog_file.write_text("{not valid json", encoding="utf-8")

    res = bus_retire._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        wave_id="corrupt-wave",
        retired_cids=["33333333-4444-4555-8666-777777777777"],
    )

    assert res["backlog_custody_transfer"]["ok"] is False
    assert backlog_file.read_text(encoding="utf-8") == "{not valid json"


def test_immune_reflex_consumes_prior_causal_blame_on_repeated_signature(tmp_path: Path) -> None:
    # Line numbers differ across runs, but signature stays identical.
    first = run_failure_immune_reflex(
        repo_root=tmp_path,
        failure_source="pytest",
        command="pytest -q tests/test_calc.py",
        exit_code=1,
        stderr='File "tests/test_calc.py", line 10, in test_sum\nAssertionError: expected 4 got 3\n',
        changed_files=["src/calc.py"],
    )
    second = run_failure_immune_reflex(
        repo_root=tmp_path,
        failure_source="pytest",
        command="pytest -q tests/test_calc.py",
        exit_code=1,
        stderr='File "tests/test_calc.py", line 27, in test_sum\nAssertionError: expected 4 got 3\n',
        changed_files=["src/calc.py"],
    )

    assert first.recurring_blame["is_repeated_signature"] is False
    assert first.recurring_blame["repeat_count"] == 1
    assert second.recurring_blame["is_repeated_signature"] is True
    assert second.recurring_blame["repeat_count"] == 2
    assert second.recurring_blame["failure_signature"] == first.recurring_blame["failure_signature"]
    assert first.replay_id in second.recurring_blame["prior_blame_ids"]
    assert any("Repeated failure signature" in act for act in second.recommended_actions)
    assert (Path(second.bundle_dir) / "recurring_blame.json").is_file()

    # Cross-check persisted causal blame records in .ops/causal_blame.jsonl.
    rows = load_causal_blame_records(
        tmp_path / ".ops",
        failure_signature=first.recurring_blame["failure_signature"],
    )
    assert len(rows) == 2

    # Inject a manual prior blame record with matching signature and verify aggregation.
    sig = compute_failure_signature(
        failure_category="pytest_assertion",
        failure_source="pytest",
        error_signals=[{"kind": "exception", "summary": "AssertionError: expected 4 got 3"}],
    )
    append_causal_blame_record(
        tmp_path / ".ops",
        {
            "blame_id": "manual-prior-blame",
            "source": "pytest",
            "failure_signature": sig,
            "blame_scores": [{"node_id": "change_0", "label": "src/calc.py", "responsibility": 1.0}],
        },
    )
    assert len(_read_jsonl(tmp_path / ".ops" / CAUSAL_BLAME_LEDGER_FILENAME)) == 3


def test_astra_pass1_regressions_custody_vetoes_and_signatures(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)

    # 1. Malformed backlog entry fails closed without erasing existing entries.
    backlog_path = ops_dir / "integration_backlog.json"
    bad_payload = {"schema_version": "1.0", "entries": {"good": {"owner": "worker:r1", "status": "open"}, "bad": "oops"}}
    backlog_path.write_text(json.dumps(bad_payload), encoding="utf-8")
    bad_res = bus_retire._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        retired_cids=["r1"],
    )
    assert bad_res["ok"] is False
    assert bad_res["backlog_custody_transfer"]["ok"] is False
    assert json.loads(backlog_path.read_text(encoding="utf-8")) == bad_payload

    # 2. Staged item cannot steal live worker custody or reopen resolved item.
    good_payload = {
        "schema_version": "1.0",
        "entries": {
            "live.item": {"item_id": "live.item", "owner": "worker:alive", "status": "open"},
            "done.item": {"item_id": "done.item", "owner": "worker:r1", "status": "resolved"},
        },
    }
    backlog_path.write_text(json.dumps(good_payload), encoding="utf-8")
    bus_retire._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        retired_cids=["r1"],
        context={
            "staged_backlog_items": [
                {"organ_id": "live.item"},
                {"organ_id": "done.item"},
                {"organ_id": "new.item", "depends_on": ["dep.a"], "reason": "staged", "rel_path": "x.py"},
            ]
        },
    )
    after = load_integration_backlog(ops_dir)["entries"]
    assert after["live.item"]["owner"] == "worker:alive"
    assert after["done.item"]["status"] == "resolved"
    assert after["new.item"]["depends_on"] == ["dep.a"]
    assert after["new.item"]["reason"] == "staged"

    # 3. Confirmed retired CIDs omit excluded root and include confirmed descendants.
    confirmed = bus_retire._extract_confirmed_retired_cids(
        "root-skip",
        {"retired": "", "skipped_shift_successors": ["root-skip"], "retired_descendants": ["child-1"]},
    )
    assert confirmed == ["child-1"]

    # 4. Contradictory nested veto, default_on=False, and plural decision_effects fail closed.
    ev_nested = bus_retire._extract_verified_outcome_evidence(
        {"pr_number": 50, "default_on": False},
        {
            "pr_number": 50,
            "merged": True,
            "ci_passed": True,
            "decision_contract": {
                "producer_id": "p1",
                "identified_consumer": "c1",
                "activation_mechanism": "hook",
                "default_on": True,
            },
            "decision_effect": {
                "claimed_state": "EFFECTIVE",
                "downstream_consumed": False,
                "provenance": "live_execution",
            },
        },
        False,
    )
    assert ev_nested["operational_credit"] == 0.0
    assert ev_nested["reward_scalar"] == 0.0

    ev_plural = bus_retire._extract_verified_outcome_evidence(
        {},
        {"pr_number": 51, "merged": True, "decision_effects": [{"claimed_state": "INVOKED"}]},
        False,
    )
    assert ev_plural["decision_effect_enforced"] is True
    assert ev_plural["operational_credit"] == 0.0
    assert ev_plural["reward_scalar"] == 0.0

    # 5. Clean merged PR without verifier/CI does not fabricate verifier_rejection or ci_failure.
    clean_blame = build_retire_causal_blame_record(
        conversation_id="clean-1",
        outcome_verified=True,
        verified_pass=True,
        merged=True,
    )
    assert clean_blame["actual_defect"] is False
    assert clean_blame["primary_blame_node"] == ""

    # 6. Rollback of consumed effect blames rollback_event, not downstream_consumption.
    rb_blame = build_retire_causal_blame_record(
        conversation_id="rb-1",
        outcome_verified=True,
        verified_pass=False,
        rolled_back=True,
        decision_effect_enforced=True,
        operational_credit=0.0,
    )
    assert rb_blame["primary_blame_node"] == "rollback_event"

    # 7. Unforecasted outcome is not scored with a fabricated 0.5 probability.
    cal_path = ops_dir / "cal_check.jsonl"
    assert record_causal_blame_outcome(clean_blame, outcomes_path=cal_path) is None
    assert not cal_path.exists()

    # 8. Silent failures of distinct commands have distinct signatures.
    sig_pytest = compute_failure_signature(
        failure_category="command_failure",
        failure_source="shell",
        error_signals=[{"kind": "exit_code", "summary": "non-zero exit code 1"}],
        command="pytest -q",
    )
    sig_npm = compute_failure_signature(
        failure_category="command_failure",
        failure_source="shell",
        error_signals=[{"kind": "exit_code", "summary": "non-zero exit code 1"}],
        command="npm run lint",
    )
    assert sig_pytest != sig_npm
