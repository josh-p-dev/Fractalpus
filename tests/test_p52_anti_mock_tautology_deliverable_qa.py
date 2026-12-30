"""Behavioral QA tests for anti-mock tautology gate and deliverable QA gate (P52-4)."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import anti_mock_gate_cmd, deliverable_qa_cmd
from fractalpus.quality.anti_mock_tautology_gate import (
    GateReport,
    _main,
    format_text_report,
    scan_source,
)
from fractalpus.quality.deliverable_qa_gate import (
    DeliverableQAReceiptV1,
    validate_deliverable_qa_receipt,
    verify_deliverable_qa,
    verify_receipt_signature,
)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_scan_source_rejects_tdd_theater_with_actionable_hints() -> None:
    """Rejects mock return-value, self-call, and stub-only theater with hints."""
    source = (
        "from unittest.mock import Mock, patch\n"
        "\n"
        "def test_mock_return_value_tautology():\n"
        "    m = Mock(return_value='ok')\n"
        "    assert m() == 'ok'\n"
        "\n"
        "def test_self_call_assert_tautology():\n"
        "    with patch('pkg.service.fetch', return_value=1) as mock_fetch:\n"
        "        mock_fetch()\n"
        "        mock_fetch.assert_called_once()\n"
        "\n"
        "def test_stub_only_missing_live_entrypoint():\n"
        "    with patch('pkg.service.run', return_value='stubbed'):\n"
        "        pass\n"
    )
    findings = scan_source(source, "tests/test_sample_theater.py")
    rule_ids = {f.rule_id for f in findings}

    assert {
        "TDD_THEATER_MOCK_RETURN_ASSERT",
        "TDD_THEATER_SELF_CALL_ASSERT",
        "TDD_THEATER_MISSING_LIVE_ENTRYPOINT",
    }.issubset(rule_ids)

    for finding in findings:
        assert finding.remediation_hint.strip()
        assert len(finding.remediation_hint.strip()) >= 15

    report = GateReport(
        ok=False,
        files_scanned=1,
        scanned_files=["tests/test_sample_theater.py"],
        findings=findings,
        counts_by_category={"TDD_THEATER": len(findings)},
    )
    rendered = format_text_report(report)
    assert "FAIL" in rendered
    assert "Hint:" in rendered


def test_scan_source_rejects_cement_registry_equality_pins() -> None:
    """Rejects exact == pins on __all__ and .keys() with remediation hints."""
    source = (
        "def test_cement_pins():\n"
        "    import sample_mod\n"
        "    registry = {'alpha': 1, 'beta': 2}\n"
        "    assert sample_mod.__all__ == ['alpha', 'beta']\n"
        "    assert set(registry.keys()) == {'alpha', 'beta'}\n"
    )
    findings = scan_source(source, "tests/test_sample_cement.py")
    rule_ids = {f.rule_id for f in findings}

    assert {"CEMENT_PIN_ALL_EXACT", "CEMENT_PIN_KEYS_EXACT"}.issubset(rule_ids)
    for finding in findings:
        assert finding.category == "CEMENT_PIN"
        assert finding.remediation_hint.strip()


def test_scan_source_accepts_real_behavioral_test() -> None:
    """Accepts real unmocked behavioral tests using subset/membership assertions."""
    source = (
        "def compute_total(items):\n"
        "    return sum(items)\n"
        "\n"
        "def test_behavioral_total_and_membership():\n"
        "    result = {'total': compute_total([2, 3, 5]), 'ok': True}\n"
        "    assert result['ok'] is True\n"
        "    assert result['total'] == 10\n"
        "    assert {'total', 'ok'}.issubset(result.keys())\n"
    )
    findings = scan_source(source, "tests/test_sample_behavioral.py")
    assert findings == []


def test_deliverable_qa_generates_signed_receipt_from_behavioral_checks(
    tmp_path: Path,
) -> None:
    """Generates a signed DeliverableQAReceiptV1 passing signature & validation."""
    artifact = tmp_path / "brief.md"
    content = (
        "# Release Verification Brief\n\n"
        "The live CLI dispatcher executed against real temporary files and "
        "confirmed deterministic JSON output, valid exit codes, and clean "
        "behavioral verification across all quality gate modules.\n"
    )
    artifact.write_text(content, encoding="utf-8")
    digest = _sha256_file(artifact)

    receipt = verify_deliverable_qa(
        kind="external_oss_bounty_pr",
        artifact_path=artifact,
        attested_sha256=digest,
        reviewer="independent-qa-reviewer",
        deterministic_only=True,
        behavioral_checks={
            "cli_dispatch": {"ok": True, "exit_code": 0, "command": "anti-mock-gate"},
            "ast_scan": {"ok": True, "findings": 0},
        },
    )

    assert isinstance(receipt, DeliverableQAReceiptV1)
    assert receipt.ok is True
    assert receipt.status == "pass"
    assert receipt.errors == []
    assert "behavioral_checks" in receipt.checks
    assert receipt.checks["behavioral_checks"]["ok"] is True
    assert receipt.checks["behavioral_checks"]["passed"] == 2
    assert verify_receipt_signature(receipt) is True

    valid, val_errors = validate_deliverable_qa_receipt(
        receipt,
        expected_content_sha256=digest,
        expected_kind="external_oss_bounty_pr",
    )
    assert valid is True
    assert val_errors == []


def test_deliverable_qa_fails_closed_on_failed_behavioral_check(
    tmp_path: Path,
) -> None:
    """Fails closed with BEHAVIORAL_CHECK_FAILED when any behavioral check has ok=False."""
    artifact = tmp_path / "brief_fail.md"
    content = (
        "# Release Verification Brief\n\n"
        "The live CLI dispatcher executed against real temporary files and "
        "recorded a failing behavioral check that must fail closed in QA.\n"
    )
    artifact.write_text(content, encoding="utf-8")
    digest = _sha256_file(artifact)

    receipt = verify_deliverable_qa(
        kind="external_oss_bounty_pr",
        artifact_path=artifact,
        attested_sha256=digest,
        reviewer="independent-qa-reviewer",
        deterministic_only=True,
        behavioral_checks={
            "cli_dispatch": {"ok": True, "exit_code": 0},
            "live_smoke": {"ok": False, "exit_code": 1, "detail": "nonzero exit"},
        },
    )

    assert receipt.ok is False
    assert receipt.status == "fail"
    assert "BEHAVIORAL_CHECK_FAILED" in receipt.errors
    assert receipt.checks["behavioral_checks"]["ok"] is False
    assert "live_smoke" in receipt.checks["behavioral_checks"]["failed"]
    assert verify_receipt_signature(receipt) is True

    valid, val_errors = validate_deliverable_qa_receipt(
        receipt,
        expected_content_sha256=digest,
        expected_kind="external_oss_bounty_pr",
    )
    assert valid is False
    assert "QA_RECEIPT_FAILED" in val_errors


def test_live_quality_entrypoints_dispatch_on_real_temp_files(
    tmp_path: Path,
    capsys: Any,
) -> None:
    """Exercises _main, anti_mock_gate_cmd, and deliverable_qa_cmd on real temp files."""
    clean_test = tmp_path / "test_clean_live.py"
    clean_test.write_text(
        "def add(a, b):\n"
        "    return a + b\n\n"
        "def test_add_real():\n"
        "    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )

    # 1. anti_mock_tautology_gate._main(["--json", ...])
    rc_main = _main(["--json", str(clean_test)])
    out_main = capsys.readouterr().out
    payload_main = json.loads(out_main)
    assert rc_main == 0
    assert payload_main["ok"] is True
    assert payload_main["files_scanned"] == 1
    assert payload_main["findings"] == []

    # 2. fractalpus.commands.anti_mock_gate_cmd
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="cmd")
    anti_mock_gate_cmd.register_parser(subparsers)
    parsed_amg = parser.parse_args(
        ["anti-mock-gate", "--files", str(clean_test), "--json"]
    )
    rc_cmd = parsed_amg.func(parsed_amg)
    out_cmd = capsys.readouterr().out
    payload_cmd = json.loads(out_cmd)
    assert rc_cmd == 0
    assert payload_cmd["ok"] is True
    assert payload_cmd["files_scanned"] == 1

    # 3. fractalpus.commands.deliverable_qa_cmd (verify + verify-receipt)
    artifact = tmp_path / "deliverable.md"
    content = (
        "# Live Deliverable Check\n\n"
        "This artifact verifies the live deliverable-qa CLI command dispatch "
        "including signed receipt creation and independent signature verification.\n"
    )
    artifact.write_text(content, encoding="utf-8")
    digest = _sha256_file(artifact)
    receipt_out = tmp_path / "qa_receipt.json"

    qa_parser = argparse.ArgumentParser(prog="fractalpus")
    qa_subparsers = qa_parser.add_subparsers(dest="cmd")
    deliverable_qa_cmd.register_parser(qa_subparsers)

    parsed_verify = qa_parser.parse_args(
        [
            "deliverable-qa",
            "verify",
            "--kind",
            "external_oss_bounty_pr",
            "--artifact",
            str(artifact),
            "--attested-sha256",
            digest,
            "--reviewer",
            "live-cli-verifier",
            "--deterministic",
            "--out",
            str(receipt_out),
            "--json",
        ]
    )
    rc_verify = parsed_verify.func(parsed_verify)
    out_verify = capsys.readouterr().out
    payload_verify = json.loads(out_verify)
    assert rc_verify == 0
    assert payload_verify["ok"] is True
    assert receipt_out.is_file()

    parsed_vr = qa_parser.parse_args(
        [
            "deliverable-qa",
            "verify-receipt",
            "--receipt",
            str(receipt_out),
            "--json",
        ]
    )
    rc_vr = parsed_vr.func(parsed_vr)
    out_vr = capsys.readouterr().out
    payload_vr = json.loads(out_vr)
    assert rc_vr == 0
    assert payload_vr["ok"] is True
    assert payload_vr["signature_valid"] is True
