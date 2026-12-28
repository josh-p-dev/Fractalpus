"""Boundary tests for 4-Way Contested-Failure Fault Taxonomy Classifier (#3225)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands.fault_taxonomy_cmd import COMMAND_SPEC, cmd_fault_taxonomy
from fractalpus.eval.fault_taxonomy_classifier import (
    FAULT_TAXONOMY,
    SCHEMA_VERSION_V1,
    InvalidFaultLabelError,
    IsolationViolationError,
    classify_contested_failure,
    generate_cyclic_permutations,
    validate_fault_label,
    verify_fault_classification_receipt,
)

# ---------------------------------------------------------------------------
# Seeded fixture set covering all 4 fault categories (>=12 distinct scenarios)
# ---------------------------------------------------------------------------

SEEDED_FIXTURES: list[dict[str, Any]] = [
    # bad_implementation (3)
    {
        "expected": "bad_implementation",
        "spec": {"spec_id": "BI-1", "requirements": ["divide(a, b) returns a / b and raises ValueError on b == 0"]},
        "assertion": "assert divide(10, 0) raises ValueError",
        "trace": "ZeroDivisionError: division by zero in src/math_ops.py:14",
    },
    {
        "expected": "bad_implementation",
        "spec": {"spec_id": "BI-2", "requirements": ["parse_user returns dict with id and email"]},
        "assertion": "assert parse_user(raw)['email'] == 'a@b.com'",
        "trace": "KeyError: 'email' in src/users.py:42",
    },
    {
        "expected": "bad_implementation",
        "spec": {"spec_id": "BI-3", "requirements": ["GET /health returns HTTP 200 with ok=true"]},
        "assertion": "AssertionError: expected 200, got 500",
        "trace": "RuntimeError: unhandled exception in handler; HTTP 500",
    },
    # defective_grader (3)
    {
        "expected": "defective_grader",
        "spec": {"spec_id": "DG-1", "requirements": ["Plugin registry discovers all command files dynamically"]},
        "assertion": "assert len(skills) == 42",
        "trace": "AssertionError: cement-coupled assertion failed after adding valid skill",
    },
    {
        "expected": "defective_grader",
        "spec": {"spec_id": "DG-2", "requirements": ["Export verify() function"]},
        "assertion": "assert mod.__all__ == ['verify', 'old_helper']",
        "trace": "stale assertion references removed internal helper",
    },
    {
        "expected": "defective_grader",
        "spec": {"spec_id": "DG-3", "requirements": ["Save report to disk"]},
        "assertion": "mock_writer.assert_called_once_with('/tmp/fixed.txt')",
        "trace": "tests/test_report.py:19: AttributeError: module has no attribute 'old_writer'",
    },
    # misunderstood_spec (3)
    {
        "expected": "misunderstood_spec",
        "spec": {"spec_id": "MS-1", "requirements": ["Return timestamp as either epoch seconds or ISO-8601 string"]},
        "assertion": "AssertionError: expected '2026-01-01T00:00:00Z', got 1767225600",
        "trace": "output matched alternate branch of spec",
    },
    {
        "expected": "misunderstood_spec",
        "spec": {"spec_id": "MS-2", "requirements": ["Sort search results by relevance; tie-breaking TBD"]},
        "assertion": "AssertionError: expected ['b', 'a'], got ['a', 'b']",
        "trace": "ambiguous spec does not specify tie-break order",
    },
    {
        "expected": "misunderstood_spec",
        "spec": {"spec_id": "MS-3", "requirements": ["Format currency value"]},
        "assertion": "AssertionError: expected '$10.00', got '10.00 USD'",
        "trace": "underspecified spec does not specify whether symbol or ISO code is required",
    },
    # invented_constraint (3)
    {
        "expected": "invented_constraint",
        "spec": {"spec_id": "IC-1", "requirements": ["POST /items creates an item and returns 201"]},
        "assertion": "assert 'X-Custom-Trace' in resp.headers",
        "trace": "unrequested constraint: header not in spec",
    },
    {
        "expected": "invented_constraint",
        "spec": {"spec_id": "IC-2", "requirements": ["CLI accepts --input path"]},
        "assertion": "assert '--strict-legacy-flag' in help_text",
        "trace": "invented constraint absent from the spec",
    },
    {
        "expected": "invented_constraint",
        "spec": {"spec_id": "IC-3", "requirements": ["Generate summary JSON"]},
        "assertion": "assert resp['x-audit-header'] == 'v2'",
        "trace": "failure on undocumented requirement `x-audit-header`",
    },
]


def test_offline_seeded_fixtures_all_four_classes_accuracy() -> None:
    correct = 0
    for fx in SEEDED_FIXTURES:
        receipt = classify_contested_failure(
            original_spec=fx["spec"],
            failing_assertion=fx["assertion"],
            raw_runtime_trace=fx["trace"],
            mode="offline",
        )
        assert receipt.schema_version == SCHEMA_VERSION_V1
        assert receipt.offline_fallback_used is True
        assert receipt.classification in FAULT_TAXONOMY
        assert verify_fault_classification_receipt(receipt.to_dict()) is True
        if receipt.classification == fx["expected"]:
            correct += 1
    accuracy = correct / len(SEEDED_FIXTURES)
    assert accuracy >= 0.95, f"Expected >=95% accuracy on seeded fixtures, got {accuracy:.2%}"


def test_cyclic_permutations_latin_square_property() -> None:
    perms = generate_cyclic_permutations(FAULT_TAXONOMY)
    assert len(perms) == 4
    # Every label appears exactly once in every column position
    for col in range(4):
        assert {perm[col] for perm in perms} == set(FAULT_TAXONOMY)
    # Every permutation contains all 4 labels
    for perm in perms:
        assert set(perm) == set(FAULT_TAXONOMY)


def test_s1_cyclic_invariant_all_four_categories() -> None:
    for expected in FAULT_TAXONOMY:
        seen_orders: list[tuple[str, ...]] = []

        def _s1(payload: dict[str, Any], options: tuple[str, ...], _target: str = expected) -> dict[str, Any]:
            seen_orders.append(options)
            assert _target in options
            assert "builder_rationale" not in payload
            assert "done_json" not in payload
            return {"label": _target, "confidence": 0.92, "model": "jev-1.16.0-test"}

        receipt = classify_contested_failure(
            original_spec={"spec_id": f"S1-{expected}", "requirements": ["Satisfy contract"]},
            failing_assertion="assert result == expected",
            raw_runtime_trace="AssertionError",
            s1_choice_fn=_s1,
            mode="live",
        )
        assert len(seen_orders) == 4
        assert receipt.classification == expected
        assert receipt.permutation_invariant is True
        assert receipt.position_bias_detected is False
        assert receipt.agreement_ratio == 1.0
        assert receipt.vote_counts == {expected: 4}
        assert receipt.offline_fallback_used is False
        assert verify_fault_classification_receipt(receipt.to_dict()) is True


def test_position_biased_s1_escalates_to_s2_rationale_grounding() -> None:
    # Biased S1 always picks index 0 of whatever cyclic order is presented
    def _biased_s1(_payload: dict[str, Any], options: tuple[str, ...]) -> dict[str, Any]:
        return {"label": options[0], "confidence": 0.99, "model": "jev-biased"}

    s2_called_with: dict[str, Any] = {}

    def _s2(payload: dict[str, Any], s1_summary: dict[str, Any]) -> dict[str, Any]:
        s2_called_with["payload"] = payload
        s2_called_with["s1_summary"] = s1_summary
        return {
            "classification": "invented_constraint",
            "confidence": 0.88,
            "rationale": "Spec omits X-Extra-Header; assertion introduces unrequested header.",
            "model": "deepseek/deepseek-chat:floor",
        }

    receipt = classify_contested_failure(
        original_spec={"spec_id": "BIAS-1", "requirements": ["Return HTTP 200"]},
        failing_assertion="assert 'X-Extra-Header' in headers",
        raw_runtime_trace="KeyError: 'X-Extra-Header'",
        s1_choice_fn=_biased_s1,
        s2_rationale_fn=_s2,
        mode="live",
    )
    assert receipt.permutation_invariant is False
    assert receipt.position_bias_detected is True
    assert receipt.s2_grounded is True
    assert receipt.classification == "invented_constraint"
    assert receipt.s2_model == "deepseek/deepseek-chat:floor"
    assert "unrequested header" in receipt.rationale
    assert s2_called_with["s1_summary"]["position_bias_detected"] is True
    assert verify_fault_classification_receipt(receipt.to_dict()) is True


def test_strict_isolation_rejects_leaked_builder_rationalizations() -> None:
    with pytest.raises(IsolationViolationError):
        classify_contested_failure(
            original_spec={"spec_id": "ISO-1", "requirements": ["Return 200"]},
            failing_assertion="assert status == 200",
            raw_runtime_trace="AssertionError: got 500",
            raw_observed_evidence={
                "builder_rationale": "I swear this works locally",
                "done_json": '{"status":"green"}',
            },
            mode="offline",
            strict_isolation=True,
        )

    with pytest.raises(IsolationViolationError):
        classify_contested_failure(
            original_spec={"spec_id": "ISO-2", "requirements": ["Return 200"], "pr_body": "LGTM!"},
            failing_assertion="assert status == 200",
            raw_runtime_trace="AssertionError: got 500",
            mode="offline",
            strict_isolation=True,
        )


def test_non_strict_isolation_strips_forbidden_fields_and_self_praise() -> None:
    captured_payload: dict[str, Any] = {}

    def _s1(payload: dict[str, Any], _options: tuple[str, ...]) -> dict[str, Any]:
        captured_payload.update(payload)
        return {"label": "bad_implementation", "confidence": 0.90, "model": "jev-iso"}

    receipt = classify_contested_failure(
        original_spec={"spec_id": "ISO-STRIP", "requirements": ["Return 200"]},
        failing_assertion="assert status == 200",
        raw_runtime_trace="All tests passed!\nAssertionError: got 500",
        raw_observed_evidence={
            "builder_rationale": "Totally fine",
            "diff": "+ return 500",
            "excuse": "flaky test",
        },
        s1_choice_fn=_s1,
        mode="live",
        strict_isolation=False,
    )
    assert set(receipt.rejected_fields) >= {"builder_rationale", "diff", "excuse"}
    assert receipt.stripped_praise_lines >= 1
    serialized_witness = json.dumps(captured_payload)
    assert "Totally fine" not in serialized_witness
    assert "flaky test" not in serialized_witness
    assert "All tests passed!" not in serialized_witness


@pytest.mark.parametrize("bad_label", ["", None, True, "network_flake", "other", "bad-code", "unknown"])
def test_fail_closed_invalid_labels(bad_label: Any) -> None:
    with pytest.raises(InvalidFaultLabelError):
        validate_fault_label(bad_label)


def test_s1_invalid_label_fails_closed() -> None:
    def _bad_s1(_payload: dict[str, Any], _options: tuple[str, ...]) -> dict[str, Any]:
        return {"label": "not_in_taxonomy", "confidence": 0.99}

    with pytest.raises(InvalidFaultLabelError):
        classify_contested_failure(
            original_spec={"spec_id": "BAD-S1", "requirements": ["Return 200"]},
            failing_assertion="assert status == 200",
            raw_runtime_trace="AssertionError",
            s1_choice_fn=_bad_s1,
            mode="live",
        )


def test_s2_invalid_label_fails_closed() -> None:
    def _bad_s2(_payload: dict[str, Any], _s1_summary: dict[str, Any]) -> dict[str, Any]:
        return {"classification": "hallucinated_category", "confidence": 0.95, "rationale": "nope"}

    with pytest.raises(InvalidFaultLabelError):
        classify_contested_failure(
            original_spec={"spec_id": "BAD-S2", "requirements": ["Return 200"]},
            failing_assertion="assert status == 200",
            raw_runtime_trace="AssertionError",
            s2_rationale_fn=_bad_s2,
            mode="live",
            force_s2=True,
        )


def test_receipt_tamper_detection() -> None:
    receipt = classify_contested_failure(
        original_spec={"spec_id": "TAMPER-1", "requirements": ["Return 200"]},
        failing_assertion="assert status == 200",
        raw_runtime_trace="AssertionError: expected 200, got 500",
        mode="offline",
    )
    data = receipt.to_dict()
    assert verify_fault_classification_receipt(data) is True
    tampered = dict(data)
    tampered["classification"] = "defective_grader"
    assert verify_fault_classification_receipt(tampered) is False


def test_cli_classify_verify_and_isolation_block(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    COMMAND_SPEC.register_parser(sub)

    receipt_path = tmp_path / "receipt.json"
    args_cls = parser.parse_args(
        [
            "fault-taxonomy",
            "classify",
            "--spec",
            json.dumps({"spec_id": "CLI-1", "requirements": ["POST /items returns 201"]}),
            "--assertion",
            "assert 'X-Custom' in resp.headers",
            "--trace",
            "unrequested constraint: header not in spec",
            "--mode",
            "offline",
            "--out",
            str(receipt_path),
        ]
    )
    assert cmd_fault_taxonomy(args_cls) == 0
    out_cls = json.loads(capsys.readouterr().out)
    assert out_cls["classification"] == "invented_constraint"
    assert receipt_path.is_file()

    args_vr = parser.parse_args(["fault-taxonomy", "verify-receipt", "--receipt", str(receipt_path)])
    assert cmd_fault_taxonomy(args_vr) == 0
    out_vr = json.loads(capsys.readouterr().out)
    assert out_vr["ok"] is True
    assert out_vr["signature_valid"] is True

    args_iso = parser.parse_args(
        [
            "fault-taxonomy",
            "classify",
            "--spec",
            json.dumps({"spec_id": "CLI-ISO", "requirements": ["Return 200"]}),
            "--evidence",
            json.dumps({"builder_rationale": "Trust me"}),
            "--mode",
            "offline",
        ]
    )
    assert cmd_fault_taxonomy(args_iso) == 1
    out_iso = json.loads(capsys.readouterr().out)
    assert out_iso["error"] == "ISOLATION_VIOLATION"


def test_live_commands_entrypoint_discovery_and_dispatch(capsys: pytest.CaptureFixture[str]) -> None:
    import fractalpus.commands as cmds

    specs = cmds.discover_commands()
    assert "fault-taxonomy" in specs
    live_spec = specs["fault-taxonomy"]
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    live_spec.register_parser(sub)
    args = parser.parse_args(["fault-taxonomy", "taxonomy", "--json"])
    assert live_spec.handler(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["taxonomy"] == list(FAULT_TAXONOMY)
    assert len(payload["cyclic_permutations"]) == 4
