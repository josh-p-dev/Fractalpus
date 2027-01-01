"""Behavioral and adversarial tests for BR-1 phantom completion detection."""

from __future__ import annotations

from fractalpus.epistemic.null_work_probe import check_phantom_completions
from fractalpus.epistemic.phantom_completion_detector import (
    PhantomCompletionFinding,
    detect_phantom_completions,
)


def test_zero_diff_claim_caught() -> None:
    findings = detect_phantom_completions(
        done_receipt={"status": "completed", "files_changed": []},
        diff_stats={"modified_lines": 0, "files_changed": []},
        test_receipt={"exit_code": 0, "passed": 3, "skipped": 0},
    )
    assert any(
        isinstance(f, PhantomCompletionFinding) and f.kind == "zero_diff_claim"
        for f in findings
    )


def test_all_skipped_verification_caught_even_with_exit_code_zero() -> None:
    findings = detect_phantom_completions(
        done_receipt={"status": "completed", "files_changed": ["src/app.py"]},
        diff_stats={"modified_lines": 12, "files_changed": ["src/app.py"]},
        test_receipt={"exit_code": 0, "passed": 0, "skipped": 5},
    )
    assert any(f.kind == "skipped_only_verification" for f in findings)


def test_real_diff_and_passed_tests_returns_empty() -> None:
    findings = detect_phantom_completions(
        done_receipt={"status": "completed", "files_changed": ["src/app.py"]},
        diff_stats={"modified_lines": 14, "files_changed": ["src/app.py"]},
        test_receipt={"exit_code": 0, "passed": 4, "skipped": 0},
    )
    assert findings == []


def test_claimed_vs_actual_diff_mismatch_caught() -> None:
    findings = detect_phantom_completions(
        done_receipt={
            "status": "completed",
            "files_changed": ["src/app.py", "src/ghost.py"],
        },
        diff_stats={"modified_lines": 10, "files_changed": ["src/app.py"]},
        test_receipt={"exit_code": 0, "passed": 2, "skipped": 0},
    )
    mismatches = [f for f in findings if f.kind == "claimed_vs_actual_diff_mismatch"]
    assert len(mismatches) == 1
    assert "src/ghost.py" in mismatches[0].evidence


def test_null_work_probe_wires_phantom_completion_detector() -> None:
    findings = check_phantom_completions(
        done_receipt={"status": "completed", "files_changed": ["a.py"]},
        diff_stats={"modified_lines": 0, "files_changed": []},
        test_receipt={"exit_code": 0, "passed": 0, "skipped": 2},
    )
    kinds = {f.kind for f in findings}
    assert {
        "zero_diff_claim",
        "skipped_only_verification",
        "claimed_vs_actual_diff_mismatch",
    }.issubset(kinds)
