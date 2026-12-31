"""Behavioral tests for Crystallizer Differential Oracle & Safe Strangler-Deleter."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest

from fractalpus.crystallizer.differential_oracle import (
    DEFAULT_E_VALUE_THRESHOLD,
    MIN_VECTORS_FLOOR,
    run_differential_oracle,
    verify_oracle_receipt,
)
from fractalpus.crystallizer.strangler_deleter import (
    DeletionCandidate,
    execute_strangler_deletion,
    plan_strangler_deletion,
    restore_from_rollback_receipt,
)


def _deterministic_int_vectors(count: int = MIN_VECTORS_FLOOR) -> list[dict[str, int]]:
    return [{"x": i, "y": i * 2} for i in range(count)]


def _good_fn(vec: dict[str, Any]) -> dict[str, Any]:
    return {"sum": vec["x"] + vec["y"], "ok": True}


def test_differential_oracle_parity_pass_and_deterministic_receipt() -> None:
    vectors = _deterministic_int_vectors()
    report_a = run_differential_oracle(_good_fn, _good_fn, recorded_vectors=vectors, seed=7)
    report_b = run_differential_oracle(_good_fn, _good_fn, recorded_vectors=vectors, seed=7)

    assert report_a.passed is True
    assert report_a.canonical_equivalence is True
    assert report_a.exact_matches == report_a.total_vectors == MIN_VECTORS_FLOOR
    assert report_a.mismatches == ()
    assert report_a.e_value_passed is True
    assert report_a.e_value >= DEFAULT_E_VALUE_THRESHOLD

    verified, reason = verify_oracle_receipt(report_a)
    assert verified is True
    assert reason == "verified"

    receipt_a = report_a.equivalence_receipt()
    receipt_b = report_b.equivalence_receipt()
    assert receipt_a["verified"] is True
    assert receipt_a["exact_matches"] == receipt_b["exact_matches"]
    assert receipt_a["mismatch_count"] == 0


def test_differential_oracle_rejects_output_mismatch() -> None:
    def drifted_fn(vec: dict[str, Any]) -> dict[str, Any]:
        return {"sum": vec["x"] + vec["y"] + (1 if vec["x"] == 5 else 0), "ok": True}

    report = run_differential_oracle(
        _good_fn,
        drifted_fn,
        recorded_vectors=_deterministic_int_vectors(),
    )
    assert report.passed is False
    assert report.canonical_equivalence is False
    assert len(report.mismatches) == 1
    assert report.mismatches[0].vector_index == 5

    verified, reason = verify_oracle_receipt(report)
    assert verified is False
    assert reason == "canonical_equivalence_failed"


@pytest.mark.parametrize(
    ("bad_value", "expected_tag"),
    [
        (float("nan"), "nan"),
        (float("inf"), "+inf"),
        (float("-inf"), "-inf"),
    ],
)
def test_differential_oracle_rejects_non_finite_outputs(
    bad_value: float, expected_tag: str
) -> None:
    def non_finite_fn(vec: dict[str, Any]) -> dict[str, Any]:
        if vec["x"] == 0:
            return {"score": bad_value}
        return {"score": float(vec["x"])}

    # Even when BOTH legacy and candidate emit the exact same NaN/Inf, fail closed.
    report = run_differential_oracle(
        non_finite_fn,
        non_finite_fn,
        recorded_vectors=_deterministic_int_vectors(),
    )
    assert report.passed is False
    assert report.canonical_equivalence is False
    assert len(report.mismatches) == 1
    assert expected_tag in report.mismatches[0].legacy_canonical
    assert expected_tag in report.mismatches[0].candidate_canonical

    verified, reason = verify_oracle_receipt(report)
    assert verified is False
    assert reason == "canonical_equivalence_failed"


def test_strangler_deleter_refuses_unverified_and_tampered_deletions(tmp_path: Path) -> None:
    legacy = tmp_path / "legacy_mod.py"
    legacy.write_text("def add(x, y):\n    return x + y\n", encoding="utf-8")

    # 1. Missing artifact_verified refuses deletion.
    report = run_differential_oracle(
        _good_fn,
        _good_fn,
        recorded_vectors=_deterministic_int_vectors(),
    )
    unverified_candidate = DeletionCandidate(
        module_path="legacy_mod.py",
        loc=2,
        invoked=5,
        replacement_path="compiled/legacy_mod.blood",
        replacement_kind="blood_s0",
        oracle_report=report,
        artifact_verified=False,
        observation_waves=1,
    )
    manifest = plan_strangler_deletion([unverified_candidate])
    assert manifest.status == "blocked"
    assert manifest.blocked_paths["legacy_mod.py"] == "replacement_artifact_unverified"

    receipt = execute_strangler_deletion([unverified_candidate], repo_root=tmp_path)
    assert receipt.status == "blocked"
    assert legacy.is_file()

    # 2. Tampered oracle report digest refuses deletion.
    tampered_report = dataclasses.replace(report, report_sha256="0" * 64)
    tampered_candidate = DeletionCandidate(
        module_path="legacy_mod.py",
        loc=2,
        invoked=5,
        replacement_path="compiled/legacy_mod.blood",
        replacement_kind="blood_s0",
        oracle_report=tampered_report,
        artifact_verified=True,
        observation_waves=1,
    )
    tampered_receipt = execute_strangler_deletion([tampered_candidate], repo_root=tmp_path)
    assert tampered_receipt.status == "blocked"
    assert tampered_receipt.blocked_paths["legacy_mod.py"] == (
        "oracle_receipt_invalid:receipt_sha256_mismatch"
    )
    assert legacy.is_file()

    # 3. Verified non-finite e_value injection refuses deletion.
    inf_report = dataclasses.replace(report, e_value=float("inf"))
    inf_candidate = DeletionCandidate(
        module_path="legacy_mod.py",
        loc=2,
        invoked=5,
        replacement_path="compiled/legacy_mod.blood",
        replacement_kind="blood_s0",
        oracle_report=inf_report,
        artifact_verified=True,
        observation_waves=1,
    )
    inf_manifest = plan_strangler_deletion([inf_candidate])
    assert inf_manifest.status == "blocked"
    assert inf_manifest.blocked_paths["legacy_mod.py"] == "e_value_below_threshold"


def test_strangler_deleter_executes_and_rolls_back_deterministically(tmp_path: Path) -> None:
    original_src = "def compute(x, y):\n    return x + y\n"
    legacy = tmp_path / "legacy_mod.py"
    legacy.write_text(original_src, encoding="utf-8")

    report = run_differential_oracle(
        _good_fn,
        _good_fn,
        recorded_vectors=_deterministic_int_vectors(),
    )
    candidate = DeletionCandidate(
        module_path="legacy_mod.py",
        loc=2,
        invoked=3,
        replacement_path="compiled/legacy_mod.blood",
        replacement_kind="blood_s0",
        oracle_report=report,
        artifact_verified=True,
        observation_waves=1,
    )

    receipt = execute_strangler_deletion([candidate], repo_root=tmp_path, ops_dir=tmp_path / ".ops")
    assert receipt.status == "deleted"
    assert not legacy.exists()
    assert receipt.receipt_path is not None
    assert Path(receipt.receipt_path).is_file()

    # Tampered rollback receipt must be rejected before writing anything.
    bad_receipt = dataclasses.replace(receipt, rollback_sha256="f" * 64)
    with pytest.raises(ValueError, match="Rollback receipt digest mismatch"):
        restore_from_rollback_receipt(bad_receipt, repo_root=tmp_path)
    assert not legacy.exists()

    # Valid rollback receipt restores exact original source.
    restored = restore_from_rollback_receipt(receipt, repo_root=tmp_path)
    assert restored == ("legacy_mod.py",)
    assert legacy.read_text(encoding="utf-8") == original_src
