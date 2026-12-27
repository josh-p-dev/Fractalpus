"""Behavioral tests for Rev 71 Operation Ouroboros Metabolic Ledger & CLI."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import importlib
import json
import math
from pathlib import Path
import sys
from typing import Any

import pytest

from fractalpus.budget.ledger import BudgetLedger
from fractalpus.commands import discover_commands, get_command_spec
from fractalpus.metabolic import (
    ALLOWED_TRANSITIONS,
    LIFECYCLE_STATES,
    VALID_CHANNELS,
    InvalidTransitionError,
    LifecycleState,
    MetabolicLedger,
    OpportunityEV,
    OpportunityNotFoundError,
    compute_metabolic_autopoiesis_ratio,
    compute_net_ev_usd,
    rank_opportunities_by_ev,
    run_post_wave_consolidation,
    scrub_opportunity_payload,
)


def _make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    spec = get_command_spec("metabolic")
    assert spec is not None
    assert spec.register_parser is not None
    spec.register_parser(subparsers)
    return parser


def _run_cli(
    argv: list[str],
    capsys: pytest.CaptureFixture[str],
) -> tuple[int, dict[str, Any]]:
    parser = _make_parser()
    args = parser.parse_args(argv)
    rc = int(args.func(args))
    captured = capsys.readouterr()
    return rc, json.loads(captured.out)


def _make_synthetic_secrets() -> tuple[str, str]:
    openai_like = "sk-" + "test" + "1234567890" + "abcdefghij"
    github_like = "ghp_" + ("a1b2" * 6)
    return openai_like, github_like


def test_opportunity_ev_validation_and_roundtrip() -> None:
    opp = OpportunityEV(
        opportunity_id="opp-convex-1",
        channel="oss_bounty",
        payout_usd=500.0,
        p_win_jev=0.5,
        competition_penalty=0.2,
        est_compute_usd=25.0,
        title="Fix parser bug",
        source_url="https://example.org/issue/1",
        metadata={"lang": "python"},
        tools_forged_count=2,
        portals_composed_ids=("portal-a", "portal-b"),
        epistemic_yield_score=4.5,
    )
    expected_ev = compute_net_ev_usd(500.0, 0.5, 0.2, 25.0)
    assert math.isclose(expected_ev, 175.0, abs_tol=1e-6)
    assert opp.net_ev_usd == expected_ev
    assert opp.is_positive_ev() is True

    as_dict = opp.to_dict()
    assert as_dict["tools_forged_count"] == 2
    assert list(as_dict["portals_composed_ids"]) == ["portal-a", "portal-b"]
    assert math.isclose(as_dict["epistemic_yield_score"], 4.5)

    rebuilt = OpportunityEV.from_dict(as_dict)
    assert rebuilt == opp

    neg = OpportunityEV(
        opportunity_id="opp-neg",
        channel="micro_saas",
        payout_usd=10.0,
        p_win_jev=0.1,
        competition_penalty=0.5,
        est_compute_usd=5.0,
    )
    assert neg.is_positive_ev() is False

    invalid_cases: list[dict[str, Any]] = [
        {"opportunity_id": ""},
        {"channel": "invalid_channel"},
        {"payout_usd": -1.0},
        {"payout_usd": float("nan")},
        {"payout_usd": float("inf")},
        {"p_win_jev": -0.01},
        {"p_win_jev": 1.01},
        {"competition_penalty": -0.1},
        {"competition_penalty": 1.5},
        {"est_compute_usd": -0.5},
        {"tools_forged_count": -1},
        {"epistemic_yield_score": -0.2},
        {"epistemic_yield_score": float("nan")},
    ]
    base: dict[str, Any] = {
        "opportunity_id": "opp-valid",
        "channel": "security_contest",
        "payout_usd": 100.0,
        "p_win_jev": 0.5,
        "competition_penalty": 0.1,
        "est_compute_usd": 1.0,
    }
    for patch in invalid_cases:
        params = dict(base)
        params.update(patch)
        with pytest.raises((ValueError, TypeError)):
            OpportunityEV(**params)


def test_rank_opportunities_by_ev_and_filter() -> None:
    low = OpportunityEV(
        opportunity_id="opp-low",
        channel="oss_bounty",
        payout_usd=100.0,
        p_win_jev=0.2,
        competition_penalty=0.0,
        est_compute_usd=10.0,
    )
    tie_b = OpportunityEV(
        opportunity_id="opp-tie-b",
        channel="security_contest",
        payout_usd=200.0,
        p_win_jev=0.5,
        competition_penalty=0.0,
        est_compute_usd=0.0,
    )
    tie_a = OpportunityEV(
        opportunity_id="opp-tie-a",
        channel="security_contest",
        payout_usd=200.0,
        p_win_jev=0.5,
        competition_penalty=0.0,
        est_compute_usd=0.0,
    )
    high = OpportunityEV(
        opportunity_id="opp-high",
        channel="micro_saas",
        payout_usd=500.0,
        p_win_jev=0.5,
        competition_penalty=0.0,
        est_compute_usd=10.0,
    )

    ranked = rank_opportunities_by_ev([low, tie_b, high, tie_a])
    assert [o.opportunity_id for o in ranked] == ["opp-high", "opp-tie-a", "opp-tie-b", "opp-low"]

    filtered = rank_opportunities_by_ev([low, tie_b, high, tie_a], min_net_ev_usd=50.0)
    assert [o.opportunity_id for o in filtered] == ["opp-high", "opp-tie-a", "opp-tie-b"]


def test_lifecycle_states_full_path_and_invalid_transitions(tmp_path: Path) -> None:
    expected_states = {
        "DISCOVERED",
        "VOI_ADMITTED",
        "SANDBOX_SOLVING",
        "TRIPLE_LOCK_VERIFIED",
        "QUEUED_FOR_FOUNDER",
        "SUBMITTED",
        "PAID_OUT",
        "DISCARDED_NO_POC",
    }
    assert set(LIFECYCLE_STATES) == expected_states
    assert expected_states.issubset(ALLOWED_TRANSITIONS)
    assert ALLOWED_TRANSITIONS[LifecycleState.PAID_OUT.value] == frozenset()
    assert ALLOWED_TRANSITIONS[LifecycleState.DISCARDED_NO_POC.value] == frozenset()
    assert {"oss_bounty", "security_contest", "micro_saas"} == set(VALID_CHANNELS)

    db_path = tmp_path / "metabolic.db"
    jsonl_path = tmp_path / "metabolic.jsonl"
    ops_dir = tmp_path / "ops"
    ledger = MetabolicLedger(
        db_path=db_path,
        jsonl_path=jsonl_path,
        ops_dir=ops_dir,
        provenance="synthetic_test",
    )
    try:
        opp = OpportunityEV(
            opportunity_id="opp-life-1",
            channel="oss_bounty",
            payout_usd=250.0,
            p_win_jev=0.8,
            competition_penalty=0.1,
            est_compute_usd=5.0,
        )
        created = ledger.register_opportunity(opp)
        assert created["state"] == LifecycleState.DISCOVERED.value

        with pytest.raises(InvalidTransitionError):
            ledger.transition("opp-life-1", LifecycleState.PAID_OUT, reason="skip", actual_payout_usd=100.0)

        with pytest.raises(OpportunityNotFoundError):
            ledger.transition("opp-missing", LifecycleState.VOI_ADMITTED, reason="missing")

        steps = (
            LifecycleState.VOI_ADMITTED,
            LifecycleState.SANDBOX_SOLVING,
            LifecycleState.TRIPLE_LOCK_VERIFIED,
            LifecycleState.QUEUED_FOR_FOUNDER,
            LifecycleState.SUBMITTED,
        )
        for step in steps:
            updated = ledger.transition("opp-life-1", step, reason=f"to-{step.value}")
            assert updated["state"] == step.value

        paid = ledger.transition(
            "opp-life-1",
            LifecycleState.PAID_OUT,
            reason="settled",
            actual_payout_usd=240.0,
            tools_forged_delta=1,
            portals_composed_ids=("portal-win",),
            epistemic_yield_delta=3.0,
        )
        assert paid["state"] == LifecycleState.PAID_OUT.value
        assert math.isclose(paid["realized_payout_usd"], 240.0)
        assert paid["tools_forged_count"] == 1
        assert "portal-win" in paid["portals_composed_ids"]
        assert math.isclose(paid["epistemic_yield_score"], 3.0)

        with pytest.raises(InvalidTransitionError):
            ledger.transition("opp-life-1", LifecycleState.DISCARDED_NO_POC, reason="terminal")

        transitions = ledger.get_transitions("opp-life-1")
        assert transitions[-1]["to_state"] == LifecycleState.PAID_OUT.value
        assert jsonl_path.exists()
        assert jsonl_path.read_text(encoding="utf-8").strip()
    finally:
        ledger.close()

    reopened = MetabolicLedger(db_path=db_path, ops_dir=ops_dir, provenance="synthetic_test")
    try:
        persisted = reopened.get_opportunity("opp-life-1")
        assert persisted is not None
        assert persisted["state"] == LifecycleState.PAID_OUT.value
        assert math.isclose(persisted["realized_payout_usd"], 240.0)
    finally:
        reopened.close()


def test_voi_gate_and_asymmetric_convexity_yield_on_discard(tmp_path: Path) -> None:
    db_path = tmp_path / "voi.db"
    ops_dir = tmp_path / "ops"
    ledger = MetabolicLedger(db_path=db_path, ops_dir=ops_dir, provenance="synthetic_test")
    try:
        good = OpportunityEV(
            opportunity_id="opp-good",
            channel="security_contest",
            payout_usd=400.0,
            p_win_jev=0.5,
            competition_penalty=0.0,
            est_compute_usd=20.0,
        )
        bad = OpportunityEV(
            opportunity_id="opp-bad",
            channel="oss_bounty",
            payout_usd=10.0,
            p_win_jev=0.1,
            competition_penalty=0.5,
            est_compute_usd=15.0,
        )
        ledger.register_opportunity(good)
        ledger.register_opportunity(bad)

        admitted = ledger.admit_by_voi("opp-good", min_net_ev_usd=10.0)
        assert admitted["state"] == LifecycleState.VOI_ADMITTED.value

        active_yield = ledger.record_epistemic_yield(
            "opp-good",
            tools_forged_delta=2,
            portals_composed_ids=("portal-x",),
            epistemic_yield_delta=1.5,
            reason="mid-hunt tool forged",
        )
        assert active_yield["tools_forged_count"] == 2
        assert "portal-x" in active_yield["portals_composed_ids"]

        discarded = ledger.admit_by_voi("opp-bad", min_net_ev_usd=0.0)
        assert discarded["state"] == LifecycleState.DISCARDED_NO_POC.value

        yielded_discard = ledger.record_epistemic_yield(
            "opp-bad",
            tools_forged_delta=3,
            portals_composed_ids=("portal-discard-1", "portal-discard-2"),
            epistemic_yield_delta=6.25,
            reason="battle-forged harness kept after discard",
        )
        assert yielded_discard["state"] == LifecycleState.DISCARDED_NO_POC.value
        assert yielded_discard["tools_forged_count"] == 3
        assert set(yielded_discard["portals_composed_ids"]) == {
            "portal-discard-1",
            "portal-discard-2",
        }
        assert math.isclose(yielded_discard["epistemic_yield_score"], 6.25)
    finally:
        ledger.close()


def test_autopoiesis_ratio_window_and_post_wave_consolidation(tmp_path: Path) -> None:
    db_path = tmp_path / "ratio.db"
    ops_dir = tmp_path / "ops"
    ledger = MetabolicLedger(db_path=db_path, ops_dir=ops_dir, provenance="synthetic_test")
    try:
        opp_paid = OpportunityEV(
            opportunity_id="opp-paid",
            channel="oss_bounty",
            payout_usd=100.0,
            p_win_jev=1.0,
            competition_penalty=0.0,
            est_compute_usd=0.0,
        )
        opp_disc = OpportunityEV(
            opportunity_id="opp-disc",
            channel="security_contest",
            payout_usd=500.0,
            p_win_jev=0.2,
            competition_penalty=0.0,
            est_compute_usd=10.0,
        )
        ledger.register_opportunity(opp_paid)
        for st in (
            LifecycleState.VOI_ADMITTED,
            LifecycleState.SANDBOX_SOLVING,
            LifecycleState.TRIPLE_LOCK_VERIFIED,
            LifecycleState.QUEUED_FOR_FOUNDER,
            LifecycleState.SUBMITTED,
        ):
            ledger.transition("opp-paid", st)
        ledger.transition(
            "opp-paid",
            LifecycleState.PAID_OUT,
            actual_payout_usd=100.0,
            tools_forged_delta=1,
            portals_composed_ids=("portal-1",),
            epistemic_yield_delta=2.0,
        )

        ledger.register_opportunity(opp_disc)
        ledger.transition(
            "opp-disc",
            LifecycleState.DISCARDED_NO_POC,
            tools_forged_delta=2,
            portals_composed_ids=("portal-2",),
            epistemic_yield_delta=5.0,
        )

        zero_compute = compute_metabolic_autopoiesis_ratio(ledger, window_days=30.0)
        assert zero_compute["infinite_roi"] is True
        assert zero_compute["self_sustaining"] is True
        assert math.isclose(zero_compute["verified_revenue_usd"], 100.0)
        assert math.isclose(zero_compute["realized_payout_usd"], 100.0)
        assert zero_compute["tools_forged_count"] == 3
        assert set(zero_compute["portals_composed_ids"]) == {"portal-1", "portal-2"}
        assert math.isclose(zero_compute["epistemic_yield_score"], 7.0)

        ledger.record_compute_spend(
            opportunity_id="opp-paid",
            amount_usd=25.0,
            model="test-model",
            input_tokens=100,
            output_tokens=50,
            timestamp=1000.0,
        )
        ledger.record_compute_spend(
            opportunity_id="opp-disc",
            amount_usd=50.0,
            model="test-model",
            input_tokens=200,
            output_tokens=100,
        )

        current_ratio = ledger.compute_metabolic_autopoiesis_ratio(window_days=30.0)
        assert current_ratio["infinite_roi"] is False
        assert math.isclose(current_ratio["total_compute_usd"], 50.0)
        assert math.isclose(current_ratio["autopoiesis_ratio"], 2.0)
        assert current_ratio["self_sustaining"] is True

        future_ratio = compute_metabolic_autopoiesis_ratio(
            ledger,
            window_days=1.0,
            now_ts=200_000_000_0.0,
        )
        assert math.isclose(future_ratio["verified_revenue_usd"], 0.0)
        assert math.isclose(future_ratio["total_compute_usd"], 0.0)
        assert future_ratio["tools_forged_count"] == 0
        assert math.isclose(future_ratio["epistemic_yield_score"], 0.0)
    finally:
        ledger.close()

    consolidated = run_post_wave_consolidation(
        repo_root=tmp_path,
        window_days=30.0,
        db_path=db_path,
        ops_dir=ops_dir,
        provenance="synthetic_test",
    )
    assert isinstance(consolidated, dict)
    assert consolidated.get("tools_forged_count") == 3
    assert set(consolidated.get("portals_composed_ids", ())) == {"portal-1", "portal-2"}
    assert math.isclose(float(consolidated.get("epistemic_yield_score", 0.0)), 7.0)

    cap_ledger = ops_dir / "capability_ledger.jsonl"
    assert cap_ledger.exists()
    events = [json.loads(line) for line in cap_ledger.read_text(encoding="utf-8").splitlines() if line]
    assert events


def test_scrub_opportunity_payload_redacts_tokens() -> None:
    openai_like, github_like = _make_synthetic_secrets()
    payload = {
        "title": f"Leak {openai_like}",
        "nested": [f"token={github_like}", "clean text"],
        "meta": {"note": f"Bearer {openai_like}"},
    }
    scrubbed = scrub_opportunity_payload(payload)
    serialized = json.dumps(scrubbed)
    assert openai_like not in serialized
    assert github_like not in serialized
    assert "clean text" in serialized


def test_cli_discovery_ledger_actions_and_sibling_delegation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = discover_commands()
    assert "metabolic" in registry

    db_path = tmp_path / "cli_metabolic.db"
    ops_dir = tmp_path / "cli_ops"

    rc, dry_reg = _run_cli(
        [
            "metabolic",
            "ledger",
            "--action",
            "register",
            "--opportunity-id",
            "opp-dry",
            "--channel",
            "oss_bounty",
            "--payout-usd",
            "50",
            "--p-win-jev",
            "0.5",
            "--competition-penalty",
            "0.0",
            "--est-compute-usd",
            "5",
            "--dry-run",
            "--json",
            "--db-path",
            str(db_path),
            "--ops-dir",
            str(ops_dir),
        ],
        capsys,
    )
    assert rc == 0
    assert dry_reg["provenance"] == "dry_run"
    assert dry_reg["dry_run"] is True

    rc, reg = _run_cli(
        [
            "metabolic",
            "ledger",
            "--action",
            "register",
            "--opportunity-id",
            "opp-cli-1",
            "--channel",
            "oss_bounty",
            "--payout-usd",
            "300",
            "--p-win-jev",
            "0.5",
            "--competition-penalty",
            "0.0",
            "--est-compute-usd",
            "10",
            "--tools-forged-count",
            "1",
            "--portals-composed",
            "portal-a,portal-b",
            "--epistemic-yield-score",
            "2.5",
            "--json",
            "--db-path",
            str(db_path),
            "--ops-dir",
            str(ops_dir),
        ],
        capsys,
    )
    assert rc == 0
    assert reg["status"] == "registered"
    assert reg["opportunity"]["tools_forged_count"] == 1

    rc, listed = _run_cli(
        [
            "metabolic",
            "ledger",
            "--action",
            "list",
            "--json",
            "--db-path",
            str(db_path),
            "--ops-dir",
            str(ops_dir),
        ],
        capsys,
    )
    assert rc == 0
    assert [item["opportunity_id"] for item in listed["opportunities"]] == ["opp-cli-1"]

    for target_state in (
        "VOI_ADMITTED",
        "SANDBOX_SOLVING",
        "TRIPLE_LOCK_VERIFIED",
        "QUEUED_FOR_FOUNDER",
    ):
        rc, trans = _run_cli(
            [
                "metabolic",
                "ledger",
                "--action",
                "transition",
                "--opportunity-id",
                "opp-cli-1",
                "--to-state",
                target_state,
                "--tools-forged-count",
                "1" if target_state == "QUEUED_FOR_FOUNDER" else "0",
                "--portals-composed",
                "portal-c" if target_state == "QUEUED_FOR_FOUNDER" else "",
                "--epistemic-yield-score",
                "1.5" if target_state == "QUEUED_FOR_FOUNDER" else "0",
                "--json",
                "--db-path",
                str(db_path),
                "--ops-dir",
                str(ops_dir),
            ],
            capsys,
        )
        assert rc == 0
        assert trans["opportunity"]["state"] == target_state

    # Installed OURO-02 sibling delegation (real entrypoints)
    rc, queue_resp = _run_cli(
        [
            "metabolic",
            "queue",
            "--json",
            "--db-path",
            str(db_path),
            "--ops-dir",
            str(ops_dir),
        ],
        capsys,
    )
    assert rc == 0
    assert queue_resp["status"] == "delegated"
    assert queue_resp["sibling"] == "triple_lock_gate"
    assert [item["opportunity_id"] for item in queue_resp["queued_opportunities"]] == ["opp-cli-1"]

    for subcmd, expected_sibling in (
        ("scout", "bounty_scout"),
        ("hunt", "sandbox_solver"),
        ("audit", "poc_security_sniper"),
        ("dossier", "r7_submission_dossier"),
    ):
        rc, sib_resp = _run_cli(
            [
                "metabolic",
                subcmd,
                "--json",
                "--db-path",
                str(db_path),
                "--ops-dir",
                str(ops_dir),
            ],
            capsys,
        )
        assert rc == 0
        assert sib_resp["status"] == "delegated"
        assert sib_resp["sibling"] == expected_sibling

    # Absent sibling fallback isolated via sys.modules=None
    for subcmd, expected_sibling in (
        ("queue", "triple_lock_gate"),
        ("scout", "bounty_scout"),
        ("hunt", "sandbox_solver"),
        ("audit", "poc_security_sniper"),
        ("dossier", "r7_submission_dossier"),
    ):
        with monkeypatch.context() as mp:
            mp.setitem(sys.modules, f"fractalpus.metabolic.{expected_sibling}", None)
            rc, absent_resp = _run_cli(
                [
                    "metabolic",
                    subcmd,
                    "--json",
                    "--db-path",
                    str(db_path),
                    "--ops-dir",
                    str(ops_dir),
                ],
                capsys,
            )
        assert rc == 0
        assert absent_resp["status"] == "sibling_not_installed"
        assert absent_resp["sibling"] == expected_sibling
        if subcmd == "queue":
            assert [item["opportunity_id"] for item in absent_resp["queued_opportunities"]] == ["opp-cli-1"]

    for action in ("summary", "ratio", "consolidate"):
        rc, resp = _run_cli(
            [
                "metabolic",
                "ledger",
                "--action",
                action,
                "--json",
                "--db-path",
                str(db_path),
                "--ops-dir",
                str(ops_dir),
            ],
            capsys,
        )
        assert rc == 0
        assert resp["action"] == action


def test_dry_run_read_only_does_not_create_missing_db_and_reads_existing_default(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing_db = tmp_path / "never_created" / "metabolic.db"
    ops_dir = tmp_path / "dry_ops"

    for argv in (
        ["metabolic", "ledger", "--action", "list", "--dry-run", "--json", "--db-path", str(missing_db), "--ops-dir", str(ops_dir)],
        ["metabolic", "ledger", "--action", "summary", "--dry-run", "--json", "--db-path", str(missing_db), "--ops-dir", str(ops_dir)],
        ["metabolic", "ledger", "--action", "ratio", "--dry-run", "--json", "--db-path", str(missing_db), "--ops-dir", str(ops_dir)],
        ["metabolic", "queue", "--dry-run", "--json", "--db-path", str(missing_db), "--ops-dir", str(ops_dir)],
    ):
        rc, payload = _run_cli(argv, capsys)
        assert rc == 0
        assert payload["dry_run"] is True
        assert not missing_db.exists()

    # Existing default ledger (resolved via --ops-dir without --db-path) is read by queue --dry-run
    default_ops = tmp_path / "default_ops"
    ledger = MetabolicLedger(ops_dir=default_ops, provenance="live_execution")
    try:
        opp = OpportunityEV(
            opportunity_id="opp-default-q",
            channel="oss_bounty",
            payout_usd=100.0,
            p_win_jev=0.8,
            competition_penalty=0.0,
            est_compute_usd=5.0,
        )
        ledger.register_opportunity(opp)
        for st in (
            LifecycleState.VOI_ADMITTED,
            LifecycleState.SANDBOX_SOLVING,
            LifecycleState.TRIPLE_LOCK_VERIFIED,
            LifecycleState.QUEUED_FOR_FOUNDER,
        ):
            ledger.transition("opp-default-q", st)
    finally:
        ledger.close()

    rc, q_resp = _run_cli(
        ["metabolic", "queue", "--dry-run", "--json", "--ops-dir", str(default_ops)],
        capsys,
    )
    assert rc == 0
    assert [o["opportunity_id"] for o in q_resp["queued_opportunities"]] == ["opp-default-q"]


def test_transition_dry_run_validation_parity(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing_db = tmp_path / "missing_trans.db"
    ops_dir = tmp_path / "ops_trans"

    # Missing opportunity on non-existent DB fails without creating DB
    rc, err_missing = _run_cli(
        [
            "metabolic", "ledger", "--action", "transition",
            "--opportunity-id", "opp-nope", "--to-state", "VOI_ADMITTED",
            "--dry-run", "--json", "--db-path", str(missing_db), "--ops-dir", str(ops_dir),
        ],
        capsys,
    )
    assert rc == 1
    assert err_missing["status"] == "error"
    assert not missing_db.exists()

    # Seed real opportunity
    db_path = tmp_path / "trans.db"
    ledger = MetabolicLedger(db_path=db_path, ops_dir=ops_dir, provenance="live_execution")
    try:
        ledger.register_opportunity(
            OpportunityEV(
                opportunity_id="opp-t1",
                channel="oss_bounty",
                payout_usd=200.0,
                p_win_jev=0.5,
                competition_penalty=0.0,
                est_compute_usd=5.0,
            )
        )
    finally:
        ledger.close()

    # Illegal transition DISCOVERED -> PAID_OUT fails in dry-run
    rc, err_illegal = _run_cli(
        [
            "metabolic", "ledger", "--action", "transition",
            "--opportunity-id", "opp-t1", "--to-state", "PAID_OUT",
            "--actual-payout-usd", "200.0",
            "--dry-run", "--json", "--db-path", str(db_path), "--ops-dir", str(ops_dir),
        ],
        capsys,
    )
    assert rc == 1
    assert err_illegal["status"] == "error"

    # Negative actual_payout_usd fails in dry-run
    rc, err_neg = _run_cli(
        [
            "metabolic", "ledger", "--action", "transition",
            "--opportunity-id", "opp-t1", "--to-state", "VOI_ADMITTED",
            "--actual-payout-usd", "-5.0",
            "--dry-run", "--json", "--db-path", str(db_path), "--ops-dir", str(ops_dir),
        ],
        capsys,
    )
    assert rc == 1
    assert err_neg["status"] == "error"

    # Valid transition dry-run succeeds without mutating DB
    rc, ok_dry = _run_cli(
        [
            "metabolic", "ledger", "--action", "transition",
            "--opportunity-id", "opp-t1", "--to-state", "VOI_ADMITTED",
            "--dry-run", "--json", "--db-path", str(db_path), "--ops-dir", str(ops_dir),
        ],
        capsys,
    )
    assert rc == 0
    assert ok_dry["status"] == "dry_run"
    assert ok_dry["from_state"] == "DISCOVERED"
    assert ok_dry["to_state"] == "VOI_ADMITTED"

    check_ledger = MetabolicLedger(db_path=db_path, ops_dir=ops_dir, provenance="live_execution")
    try:
        persisted = check_ledger.get_opportunity("opp-t1")
        assert persisted is not None
        assert persisted["state"] == LifecycleState.DISCOVERED.value
        for st in (
            LifecycleState.VOI_ADMITTED,
            LifecycleState.SANDBOX_SOLVING,
            LifecycleState.TRIPLE_LOCK_VERIFIED,
            LifecycleState.QUEUED_FOR_FOUNDER,
            LifecycleState.SUBMITTED,
        ):
            check_ledger.transition("opp-t1", st)
    finally:
        check_ledger.close()

    # PAID_OUT without actual_payout_usd fails in dry-run
    rc, err_no_payout = _run_cli(
        [
            "metabolic", "ledger", "--action", "transition",
            "--opportunity-id", "opp-t1", "--to-state", "PAID_OUT",
            "--dry-run", "--json", "--db-path", str(db_path), "--ops-dir", str(ops_dir),
        ],
        capsys,
    )
    assert rc == 1
    assert err_no_payout["status"] == "error"


def test_installed_and_absent_sibling_delegation_and_telemetry(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / "sib_ops"
    db_path = tmp_path / "sib.db"

    # 1. Absent sibling emits effective=False in capability ledger
    with monkeypatch.context() as mp:
        mp.setitem(sys.modules, "fractalpus.metabolic.bounty_scout", None)
        rc, absent_resp = _run_cli(
            ["metabolic", "scout", "--json", "--db-path", str(db_path), "--ops-dir", str(ops_dir)],
            capsys,
        )
    assert rc == 0
    assert absent_resp["status"] == "sibling_not_installed"
    cap_file = ops_dir / "capability_ledger.jsonl"
    assert cap_file.exists()
    absent_events = [json.loads(line) for line in cap_file.read_text(encoding="utf-8").splitlines() if line]
    assert not any(ev.get("stage") == "effective" for ev in absent_events)

    # 2. Installed sibling via temp module in tmp_path + sys.path (zero private monkeypatches)
    pkg_dir = tmp_path / "sib_pkg"
    sub_dir = pkg_dir / "fractalpus" / "metabolic"
    sub_dir.mkdir(parents=True)

    import fractalpus.metabolic as metabolic_pkg

    orig_path = list(metabolic_pkg.__path__)
    monkeypatch.setattr(metabolic_pkg, "__path__", [str(sub_dir), *orig_path])

    signatures = [
        ("kw_only", "def run(*, dry_run=False):\n    return {'status': 'ok', 'sig': 'kw_only', 'dry_run': dry_run}\n"),
        ("var_kw", "def run(**kwargs):\n    return {'status': 'ok', 'sig': 'var_kw', 'dry_run': kwargs.get('dry_run')}\n"),
        ("args_only", "def run(args):\n    return {'status': 'ok', 'sig': 'args_only', 'dry_run': bool(args.dry_run)}\n"),
        ("ledger_and_dry", "def run(ledger=None, dry_run=False):\n    return {'status': 'ok', 'sig': 'ledger_and_dry', 'dry_run': dry_run, 'has_ledger': ledger is not None}\n"),
        ("args_ledger_dry", "def run(args, ledger=None, dry_run=False):\n    return {'status': 'ok', 'sig': 'args_ledger_dry', 'dry_run': dry_run, 'has_args': args is not None}\n"),
    ]
    mod_name = "fractalpus.metabolic.bounty_scout"
    mod_file = sub_dir / "bounty_scout.py"

    for label, code in signatures:
        mod_file.write_text(code, encoding="utf-8")
        sys.modules.pop(mod_name, None)
        importlib.invalidate_caches()
        rc, resp = _run_cli(
            ["metabolic", "scout", "--dry-run", "--json", "--db-path", str(db_path), "--ops-dir", str(ops_dir)],
            capsys,
        )
        assert rc == 0, f"failed for {label}"
        assert resp["sig"] == label
        assert resp["dry_run"] is True

    # Zero-arg run() must NOT execute when --dry-run is passed, but works when live
    mod_file.write_text(
        "CALLED = False\ndef run():\n    global CALLED\n    CALLED = True\n    return {'status': 'ok', 'sig': 'zero_arg'}\n",
        encoding="utf-8",
    )
    sys.modules.pop(mod_name, None)
    importlib.invalidate_caches()
    rc, dry_zero = _run_cli(
        ["metabolic", "scout", "--dry-run", "--json", "--db-path", str(db_path), "--ops-dir", str(ops_dir)],
        capsys,
    )
    assert rc == 0
    assert dry_zero["status"] == "dry_run_not_supported"
    assert sys.modules[mod_name].CALLED is False

    rc, live_zero = _run_cli(
        ["metabolic", "scout", "--json", "--db-path", str(db_path), "--ops-dir", str(ops_dir)],
        capsys,
    )
    assert rc == 0
    assert live_zero["sig"] == "zero_arg"
    assert sys.modules[mod_name].CALLED is True

    # Failing delegate emits effective=False and propagates error
    fail_ops = tmp_path / "fail_ops"
    mod_file.write_text(
        "def run(*, dry_run=False):\n    raise RuntimeError('delegate exploded')\n",
        encoding="utf-8",
    )
    sys.modules.pop(mod_name, None)
    importlib.invalidate_caches()
    with pytest.raises(RuntimeError, match="delegate exploded"):
        _run_cli(
            ["metabolic", "scout", "--json", "--db-path", str(db_path), "--ops-dir", str(fail_ops)],
            capsys,
        )
    fail_cap = fail_ops / "capability_ledger.jsonl"
    assert fail_cap.exists()
    fail_events = [json.loads(line) for line in fail_cap.read_text(encoding="utf-8").splitlines() if line]
    assert not any(ev.get("stage") == "effective" for ev in fail_events)
    sys.modules.pop(mod_name, None)


def test_concurrent_competing_writers_and_outbox_recovery(tmp_path: Path) -> None:
    db_path = tmp_path / "concurrent.db"
    jsonl_path = tmp_path / "concurrent.jsonl"
    ops_dir = tmp_path / "concurrent_ops"

    def _worker(worker_idx: int) -> None:
        ledger = MetabolicLedger(
            db_path=db_path,
            jsonl_path=jsonl_path,
            ops_dir=ops_dir,
            provenance="live_execution",
        )
        try:
            opp_id = f"opp-worker-{worker_idx}"
            ledger.register_opportunity(
                OpportunityEV(
                    opportunity_id=opp_id,
                    channel="oss_bounty",
                    payout_usd=100.0 + worker_idx,
                    p_win_jev=0.5,
                    competition_penalty=0.0,
                    est_compute_usd=2.0,
                )
            )
            ledger.transition(opp_id, LifecycleState.VOI_ADMITTED, reason="admit")
            ledger.record_compute_spend(
                opportunity_id=opp_id,
                amount_usd=1.25,
                model="test-model",
                input_tokens=100,
                output_tokens=50,
            )
        finally:
            ledger.close()

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(_worker, range(12)))

    verifier = MetabolicLedger(
        db_path=db_path,
        jsonl_path=jsonl_path,
        ops_dir=ops_dir,
        provenance="live_execution",
    )
    try:
        items = verifier.list_opportunities()
        assert {item["opportunity_id"] for item in items} == {f"opp-worker-{i}" for i in range(12)}
        assert all(item["state"] == LifecycleState.VOI_ADMITTED.value for item in items)
        ratio = compute_metabolic_autopoiesis_ratio(verifier, window_days=30.0)
        assert math.isclose(ratio["total_compute_usd"], 15.0, abs_tol=1e-6)
    finally:
        verifier.close()

    # Outbox recovery after simulated unwritable JSONL path (directory blocking file)
    blocked_db = tmp_path / "outbox.db"
    blocked_jsonl = tmp_path / "blocked_jsonl"
    blocked_jsonl.mkdir()  # unwritable as a file

    outbox_ledger = MetabolicLedger(
        db_path=blocked_db,
        jsonl_path=blocked_jsonl,
        ops_dir=ops_dir,
        provenance="live_execution",
    )
    try:
        with pytest.raises(OSError):
            outbox_ledger.register_opportunity(
                OpportunityEV(
                    opportunity_id="opp-outbox-1",
                    channel="oss_bounty",
                    payout_usd=50.0,
                    p_win_jev=0.5,
                    competition_penalty=0.0,
                    est_compute_usd=1.0,
                )
            )
        for _ in range(2):
            with pytest.raises(OSError):
                outbox_ledger.record_compute_spend(
                    opportunity_id="opp-outbox-1",
                    amount_usd=3.0,
                    model="test-model",
                    idempotency_key="spend-idem-1",
                )
        ratio_after_retry = compute_metabolic_autopoiesis_ratio(outbox_ledger, window_days=30.0)
        assert math.isclose(ratio_after_retry["total_compute_usd"], 3.0, abs_tol=1e-6)

        # Unblock JSONL path and flush outbox
        blocked_jsonl.rmdir()
        flushed = outbox_ledger.flush_jsonl_outbox()
        assert flushed >= 2
        assert blocked_jsonl.is_file()
        lines = [json.loads(line) for line in blocked_jsonl.read_text(encoding="utf-8").splitlines() if line]
        assert len(lines) >= 2
    finally:
        outbox_ledger.close()


def test_budget_ledger_real_settlement_integration(tmp_path: Path) -> None:
    budget_db = tmp_path / "budget.db"
    metabolic_db = tmp_path / "metabolic_budget.db"
    ops_dir = tmp_path / "budget_ops"

    budget = BudgetLedger(budget_db, default_cap_usd=100.0)
    ledger = MetabolicLedger(
        db_path=metabolic_db,
        ops_dir=ops_dir,
        budget_ledger=budget,
        provenance="live_execution",
    )
    try:
        ledger.register_opportunity(
            OpportunityEV(
                opportunity_id="opp-budget-1",
                channel="security_contest",
                payout_usd=200.0,
                p_win_jev=0.5,
                competition_penalty=0.0,
                est_compute_usd=5.0,
            )
        )
        res = budget.reserve("metabolic_agent", "metabolic_test", 5.0)
        ledger.record_compute_spend(
            opportunity_id="opp-budget-1",
            amount_usd=3.5,
            model="test-model",
            budget_reservation_id=res.reservation_id,
        )
        ratio = compute_metabolic_autopoiesis_ratio(ledger, window_days=30.0)
        assert math.isclose(ratio["total_compute_usd"], 3.5, abs_tol=1e-6)
    finally:
        ledger.close()
        budget.close()


def test_ledger_p1_p2_regressions(tmp_path: Path) -> None:
    db_path = tmp_path / "regressions.db"
    ops_dir = tmp_path / "reg_ops"

    # 1. Fabricated net_ev_usd rejected
    with pytest.raises(ValueError):
        OpportunityEV(
            opportunity_id="opp-fake-ev",
            channel="oss_bounty",
            payout_usd=10.0,
            p_win_jev=0.1,
            competition_penalty=0.0,
            est_compute_usd=2.0,
            net_ev_usd=500.0,
        )

    # 2. Strict from_dict validation
    base_dict = {
        "opportunity_id": "opp-fd",
        "channel": "oss_bounty",
        "payout_usd": 100.0,
        "p_win_jev": 0.5,
        "competition_penalty": 0.0,
        "est_compute_usd": 1.0,
    }
    for bad_patch in (
        {"tools_forged_count": -0.3},
        {"epistemic_yield_score": True},
        {"portals_composed_ids": "abc"},
    ):
        d = dict(base_dict)
        d.update(bad_patch)
        with pytest.raises((ValueError, TypeError)):
            OpportunityEV.from_dict(d)

    ledger = MetabolicLedger(db_path=db_path, ops_dir=ops_dir, provenance="live_execution")
    try:
        # 3. Stale VoI CAS rejection
        ledger.register_opportunity(
            OpportunityEV(
                opportunity_id="opp-cas",
                channel="oss_bounty",
                payout_usd=10.0,
                p_win_jev=0.1,
                competition_penalty=0.5,
                est_compute_usd=5.0,
            )
        )
        ledger.transition("opp-cas", LifecycleState.VOI_ADMITTED, expected_from_state=LifecycleState.DISCOVERED)
        with pytest.raises(InvalidTransitionError):
            ledger.transition("opp-cas", LifecycleState.DISCARDED_NO_POC, expected_from_state=LifecycleState.DISCOVERED)

        # 4. PAID_OUT requires explicit actual_payout_usd
        ledger.register_opportunity(
            OpportunityEV(
                opportunity_id="opp-pay",
                channel="oss_bounty",
                payout_usd=100.0,
                p_win_jev=1.0,
                competition_penalty=0.0,
                est_compute_usd=0.0,
            )
        )
        for st in (
            LifecycleState.VOI_ADMITTED,
            LifecycleState.SANDBOX_SOLVING,
            LifecycleState.TRIPLE_LOCK_VERIFIED,
            LifecycleState.QUEUED_FOR_FOUNDER,
            LifecycleState.SUBMITTED,
        ):
            ledger.transition("opp-pay", st)
        with pytest.raises(ValueError):
            ledger.transition("opp-pay", LifecycleState.PAID_OUT)
        with pytest.raises(ValueError):
            ledger.transition("opp-pay", LifecycleState.PAID_OUT, actual_payout_usd=-1.0)
        with pytest.raises(ValueError):
            ledger.transition("opp-pay", LifecycleState.PAID_OUT, actual_payout_usd=True)  # type: ignore[arg-type]

        # 5. Strict > for self_sustaining and tiny spend not infinite_roi
        ledger.transition("opp-pay", LifecycleState.PAID_OUT, actual_payout_usd=10.0)
        ledger.record_compute_spend(opportunity_id="opp-pay", amount_usd=0.00000042, model="jev-1.16.0")
        tiny_ratio = compute_metabolic_autopoiesis_ratio(ledger, window_days=30.0)
        assert tiny_ratio["infinite_roi"] is False
        assert tiny_ratio["self_sustaining"] is True

        ledger.record_compute_spend(opportunity_id="opp-pay", amount_usd=10.0 - 0.00000042, model="test-model")
        equal_ratio = compute_metabolic_autopoiesis_ratio(ledger, window_days=30.0)
        assert equal_ratio["self_sustaining"] is False

        # 6. Opportunity ID privacy scrubbing
        openai_like, _ = _make_synthetic_secrets()
        raw_id = f"opp-leak-{openai_like}"
        created_scrub = ledger.register_opportunity(
            OpportunityEV(
                opportunity_id=raw_id,
                channel="oss_bounty",
                payout_usd=10.0,
                p_win_jev=0.5,
                competition_penalty=0.0,
                est_compute_usd=1.0,
            )
        )
        assert openai_like not in created_scrub["opportunity_id"]
    finally:
        ledger.close()

    # 7. Provenance isolation: synthetic rows excluded from live ratio
    syn_ledger = MetabolicLedger(db_path=db_path, ops_dir=ops_dir, provenance="synthetic_test")
    try:
        syn_ledger.register_opportunity(
            OpportunityEV(
                opportunity_id="opp-syn-only",
                channel="oss_bounty",
                payout_usd=9999.0,
                p_win_jev=1.0,
                competition_penalty=0.0,
                est_compute_usd=0.0,
            )
        )
        for st in (
            LifecycleState.VOI_ADMITTED,
            LifecycleState.SANDBOX_SOLVING,
            LifecycleState.TRIPLE_LOCK_VERIFIED,
            LifecycleState.QUEUED_FOR_FOUNDER,
            LifecycleState.SUBMITTED,
        ):
            syn_ledger.transition("opp-syn-only", st)
        syn_ledger.transition("opp-syn-only", LifecycleState.PAID_OUT, actual_payout_usd=9999.0)
    finally:
        syn_ledger.close()

    live_check = MetabolicLedger(db_path=db_path, ops_dir=ops_dir, provenance="live_execution")
    try:
        live_ratio = compute_metabolic_autopoiesis_ratio(live_check, window_days=30.0)
        assert live_ratio["verified_revenue_usd"] < 1000.0
    finally:
        live_check.close()
