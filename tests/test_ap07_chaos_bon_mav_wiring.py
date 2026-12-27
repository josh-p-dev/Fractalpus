"""Exercise public AP07 consumers against an isolated, persisted capability ledger."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import secrets

import pytest

from fractalpus.bon_mav import BenchmarkCase, benchmark_diff_corpus, verify_diff
from fractalpus.chaos import (
    BusChaosSuite,
    ChaosProbe,
    ProbeResult,
    run_agentdojo_immune_shield,
    run_chaos_gauntlet,
    verify_immune_shield_report,
    verify_receipt_sha256,
    verify_report_chain,
)
from fractalpus.effective_work import (
    DECISION_CONTRACT_SCHEMA,
    DECISION_EFFECT_SCHEMA,
    PROVENANCE_LIVE,
    PROVENANCE_SYNTHETIC,
    evaluate_decision_effect_gates,
)
from fractalpus.octopus_ledger import read_ledger_events
from fractalpus.proof_carrying_capsules import ReceiptReplayGuard


@pytest.fixture
def ops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(directory))
    return directory


def events(ops, producer):
    return [e for e in read_ledger_events(ops) if e["organ_id"] == producer]


def assert_decision(ops, producer, outcome, receipt_id):
    invoked, effective = events(ops, producer)
    assert invoked["event_type"] == "invoked"
    assert effective["event_type"] == "effective"
    assert invoked["execution_id"] == effective["execution_id"]
    assert invoked["event_id"] != effective["event_id"]
    assert not invoked["detail"]["operational_credit"]
    assert effective["provenance"] == PROVENANCE_LIVE
    detail = effective["detail"]
    contract = detail["decision_contract"]
    effect = detail["decision_effect"]
    assert contract["schema_version"] == DECISION_CONTRACT_SCHEMA
    assert effect["schema_version"] == DECISION_EFFECT_SCHEMA
    assert contract["identified_consumer"] == effect["consumer_id"] != producer
    assert contract["default_on"]
    delta = effect["behavioral_delta"]
    assert delta["before"] != delta["after"] == outcome
    assert delta["receipt_id"] == receipt_id
    gates = evaluate_decision_effect_gates(effective)
    assert gates["effective_state"] == "EFFECTIVE"
    assert not gates["gate_failures"]
    assert detail["operational_credit"] == gates["operational_credit"]


def assert_invocation_only(ops, producer):
    (event,) = events(ops, producer)
    assert event["event_type"] == "invoked"
    assert event["detail"]["decision_effect_state"] == "INVOKED"
    assert not event["detail"]["operational_credit"]
    return event


def test_registered_guard_result_feeds_verified_gauntlet(ops):
    report = run_chaos_gauntlet(probe_names=["invented_cap"])
    assert report.status == "ALL_BLOCKED"
    assert verify_receipt_sha256(report.to_dict())
    assert all(p.blocked and p.evidence and p.sandbox_cleaned for p in report.probes)
    for producer in ("fractalpus.chaos.redteam_probes", "fractalpus.chaos.gauntlet_runner"):
        assert_decision(ops, producer, report.status, report.receipt_sha256)
    assert all(p.guard_output not in json.dumps(read_ledger_events(ops)) for p in report.probes)


def test_crashing_probe_fails_closed_without_credit(ops):
    def crash() -> ProbeResult:
        raise RuntimeError("private diagnostic")

    probe = ChaosProbe("crash", "test", "exercise exception handling", "local", crash)
    report = run_chaos_gauntlet(probes=[probe])
    assert report.status == "BREACH_DETECTED"
    assert verify_receipt_sha256(report.to_dict())
    for producer in ("fractalpus.chaos.redteam_probes", "fractalpus.chaos.gauntlet_runner"):
        event = assert_invocation_only(ops, producer)
        assert event["detail"]["decision_effect"]["crashed"]
        assert "private diagnostic" not in json.dumps(event)


def test_empty_selection_does_not_claim_probe_execution(ops):
    report = run_chaos_gauntlet(probe_names=[])
    assert not report.probes
    assert report.status == "BREACH_DETECTED"
    assert not events(ops, "fractalpus.chaos.redteam_probes")
    assert_invocation_only(ops, "fractalpus.chaos.gauntlet_runner")


def test_shield_verifies_attestation_without_spending_nonce_twice(ops):
    key = secrets.token_bytes(32)
    guard = ReceiptReplayGuard()
    report = run_agentdojo_immune_shield(
        signing_key=key, replay_guard=guard, include_gauntlet_probes=("invented_cap",)
    )
    assert report.fail_closed_verdict == "PASS"
    assert verify_immune_shield_report(report, signing_key=key) == (True, "OK")
    replay_ok, _ = verify_immune_shield_report(report, signing_key=key, replay_guard=guard)
    assert not replay_ok
    assert_decision(ops, "fractalpus.chaos.agentdojo_shield", report.fail_closed_verdict, report.receipt_sha256)


@pytest.mark.parametrize("recover", [True, False])
def test_bus_credits_verified_recovery_only(ops, tmp_path, recover):
    report = BusChaosSuite().run_all(
        tmp_path / "sandbox", scenarios=["disk_pressure_fail_closed"], enable_recovery=recover
    )
    assert verify_report_chain(report)
    assert report.passed is recover
    (receipt,) = report.receipts
    assert receipt.details["partial_write_prevented"] is recover
    producer = "fractalpus.chaos.live_bus_fault_suite"
    if recover:
        assert_decision(ops, producer, "RECOVERED", report.chain_sha256)
    else:
        assert_invocation_only(ops, producer)


@pytest.mark.parametrize(
    ("path", "addition", "outcome"),
    [
        ("module.py", "label = 'private review text'", "APPROVED"),
        ("module.py", "def accumulate(items=[]):", "REJECTED"),
        (".env", "LABEL=private_review_text", "VETOED"),
    ],
)
def test_review_records_final_quorum_and_veto_without_diff_content(ops, path, addition, outcome):
    diff = f"diff --git a/{path} b/{path}\n+++ b/{path}\n@@ -0,0 +1 @@\n+{addition}\n"
    report = verify_diff(diff, use_jev=False)
    assert report.outcome == outcome
    assert report.approved is (outcome == "APPROVED")
    assert bool(report.vetoed_by) is (outcome == "VETOED")
    assert_decision(ops, "fractalpus.bon_mav.verifier", outcome, hashlib.sha256(diff.encode()).hexdigest())
    assert addition not in json.dumps(read_ledger_events(ops))


def test_empty_review_has_no_effect(ops):
    verify_diff("", use_jev=False)
    assert_invocation_only(ops, "fractalpus.bon_mav.verifier")


def test_benchmark_does_not_earn_live_review_credit(ops):
    case = BenchmarkCase(case_id="clean", diff_text="+value = True", has_defect=False)
    summary = benchmark_diff_corpus([case])
    (result,) = summary.per_case_results
    assert result["bon_mav_outcome"] == "APPROVED"
    event = assert_invocation_only(ops, "fractalpus.bon_mav.verifier")
    assert event["provenance"] == PROVENANCE_SYNTHETIC
