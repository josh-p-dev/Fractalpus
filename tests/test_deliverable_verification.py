"""Tests for deliverable-aware DONE.json receipt verification in scripts/jev_gates.py."""

from __future__ import annotations

from pathlib import Path
import sys

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import jev_gates  # noqa: E402


def test_positive_valid_verification_and_existing_deliverable(tmp_path: Path) -> None:
    deliverable = tmp_path / "out.py"
    deliverable.write_text("print('ok')\n", encoding="utf-8")

    done_payload = {
        "status": "completed",
        "verification": {
            "command": "pytest tests/test_out.py -q",
            "exit_code": 0,
            "passed": 5,
            "failed": 0,
        },
        "expected_deliverables": [str(deliverable)],
    }
    result = jev_gates.audit_done_receipt(done_payload, live=False)
    assert result["claims_match_receipts"] is True


def test_negative_passing_tests_but_missing_deliverable(tmp_path: Path) -> None:
    missing = tmp_path / "missing_file.py"

    done_payload = {
        "status": "completed",
        "tests_passed": 5,
        "tests_failed": 0,
        "pytest_exit_code": 0,
        "expected_deliverables": [str(missing)],
    }
    result = jev_gates.audit_done_receipt(done_payload, live=False)
    assert result["claims_match_receipts"] is False
    assert str(missing) in result.get("missing_deliverables", [])


def test_no_change_justified_with_rationale_allows_missing_deliverable(tmp_path: Path) -> None:
    missing = tmp_path / "not_created.py"

    done_payload = {
        "status": "completed",
        "tests_passed": 3,
        "tests_failed": 0,
        "no_change_justified": True,
        "rationale": "Already implemented in prior commit; verified by test suite.",
        "expected_deliverables": [str(missing)],
    }
    result = jev_gates.audit_done_receipt(done_payload, live=False)
    assert result["claims_match_receipts"] is True


def test_no_change_justified_without_rationale_fails(tmp_path: Path) -> None:
    missing = tmp_path / "not_created.py"

    done_payload = {
        "status": "completed",
        "tests_passed": 3,
        "tests_failed": 0,
        "no_change_justified": True,
        "expected_deliverables": [str(missing)],
    }
    result = jev_gates.audit_done_receipt(done_payload, live=False)
    assert result["claims_match_receipts"] is False


def test_receipt_recognition_sha_git_pr(tmp_path: Path) -> None:
    deliverable = tmp_path / "artifact.md"
    deliverable.write_text("# Artifact\n", encoding="utf-8")

    for field, value in [
        ("deliverable_sha256", "a" * 64),
        ("git_sha", "1234567890abcdef"),
        ("pr_url", "https://github.com/josh-p-dev/Fractalpus/pull/999"),
    ]:
        done_payload = {
            "status": "completed",
            field: value,
            "expected_deliverables": [str(deliverable)],
        }
        result = jev_gates.audit_done_receipt(done_payload, live=False)
        assert result["claims_match_receipts"] is True, f"Expected True for {field}"
