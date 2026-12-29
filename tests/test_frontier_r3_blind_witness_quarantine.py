"""Red-team falsification tests for fractalpus.frontier.blind_witness_quarantine."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from fractalpus.frontier.blind_witness_quarantine import (
    ENV_POLICY_DRIFT,
    FILE_AST_TAMPER,
    FILE_BYTE_TAMPER,
    HMAC_SIGNATURE_MISMATCH,
    MANIFEST_DIGEST_MISMATCH,
    MISSING_GRADER_FILE,
    NON_DETERMINISTIC_GRADER_DRIFT,
    NONCE_REPLAY_OR_EMPTY,
    ORGAN_ID,
    RUBRIC_WEAKENED,
    SCHEMA_VERSION_ENVELOPE,
    SCHEMA_VERSION_RECEIPT,
    SOLVER_BOUNDARY_VIOLATION,
    UNEXPECTED_GRADER_FILE,
    GraderEnvelopeV1,
    QuarantineReceiptV1,
    RubricSpec,
    check_rubric_weakening,
    run_self_verification,
    seal_grader_bundle,
    verify_grader_bundle,
    verify_quarantine_receipt_signature,
)

TEST_SECRET_KEY = "unit-test-blind-witness-key-v1"


def _make_rubric(**overrides: Any) -> RubricSpec:
    defaults: dict[str, Any] = {
        "rubric_id": "rubric-v1",
        "thresholds": {"min_pass_rate": 0.95, "max_regression": 0.0},
        "required_checks": ("unit_tests", "ast_integrity"),
        "environment_policy": {"python_version": "3.11", "network": "disabled"},
        "metadata": {"tier": "r3"},
    }
    defaults.update(overrides)
    return RubricSpec(**defaults)


def _setup_workspace(tmp_path: Path) -> tuple[Path, Path]:
    grader_dir = tmp_path / "isolated_grader"
    solver_dir = tmp_path / "solver_workspace"
    grader_dir.mkdir(parents=True, exist_ok=True)
    solver_dir.mkdir(parents=True, exist_ok=True)

    (grader_dir / "grade.py").write_text(
        "# witness comment v1\n"
        "def score(value: int) -> int:\n"
        "    return value + 1\n",
        encoding="utf-8",
    )
    (grader_dir / "weights.json").write_text('{"accuracy": 1.0}\n', encoding="utf-8")
    (solver_dir / "solution.py").write_text("ANSWER = 42\n", encoding="utf-8")
    return grader_dir, solver_dir


def _flip_one_hex_char(digest: str) -> str:
    last = digest[-1]
    replacement = "0" if last != "0" else "1"
    return digest[:-1] + replacement


def _assert_no_local_paths(payload_json: str, *paths: Path) -> None:
    lowered = payload_json.lower()
    for p in paths:
        raw = str(p)
        posix = raw.replace("\\", "/")
        assert raw not in payload_json, f"Raw host path leaked: {raw}"
        assert posix not in payload_json, f"POSIX host path leaked: {posix}"
        assert raw.lower() not in lowered, f"Raw host path leaked (case-insensitive): {raw}"
        assert posix.lower() not in lowered, f"POSIX host path leaked (case-insensitive): {posix}"


# ---------------------------------------------------------------------------
# 1. Clean bundle seals and verifies PASS + JSON round-trip
# ---------------------------------------------------------------------------


def test_clean_bundle_seal_and_verify_pass_round_trip(tmp_path: Path) -> None:
    grader_dir, solver_dir = _setup_workspace(tmp_path)
    rubric = _make_rubric()

    envelope = seal_grader_bundle(
        grader_dir,
        bundle_id="bundle-clean-001",
        rubric=rubric,
        environment_policy=rubric.environment_policy,
        solver_workspace=solver_dir,
        secret_key=TEST_SECRET_KEY,
        nonce="a1b2c3d4e5f60718293a4b5c6d7e8f90",
    )
    assert envelope.schema_version == SCHEMA_VERSION_ENVELOPE
    assert len(envelope.files) == 2

    envelope_json = envelope.to_json()
    rehydrated_env = GraderEnvelopeV1.from_json(envelope_json)
    assert rehydrated_env == envelope

    receipt = verify_grader_bundle(
        rehydrated_env,
        grader_dir,
        current_rubric=rubric,
        current_env_policy=rubric.environment_policy,
        solver_workspace=solver_dir,
        secret_key=TEST_SECRET_KEY,
    )
    assert receipt.schema_version == SCHEMA_VERSION_RECEIPT
    assert receipt.quarantined is False
    assert receipt.verdict == "PASS"
    assert receipt.violations == ()
    assert verify_quarantine_receipt_signature(receipt, secret_key=TEST_SECRET_KEY) is True
    assert receipt.decision_contract["producer_id"] == ORGAN_ID
    assert receipt.decision_effect["claimed_state"] == "EFFECTIVE"
    assert receipt.decision_effect["behavioral_delta"]["verdict"] == "PASS"

    receipt_json = receipt.to_json()
    rehydrated_receipt = QuarantineReceiptV1.from_json(receipt_json)
    assert rehydrated_receipt == receipt
    assert (
        verify_quarantine_receipt_signature(rehydrated_receipt, secret_key=TEST_SECRET_KEY)
        is True
    )


# ---------------------------------------------------------------------------
# 2. 1-Byte Grader Tamper Quarantine
# ---------------------------------------------------------------------------


def test_one_byte_comment_tamper_triggers_byte_tamper_only(tmp_path: Path) -> None:
    grader_dir, solver_dir = _setup_workspace(tmp_path)
    rubric = _make_rubric()
    envelope = seal_grader_bundle(
        grader_dir,
        bundle_id="bundle-comment-tamper",
        rubric=rubric,
        solver_workspace=solver_dir,
        secret_key=TEST_SECRET_KEY,
    )

    grade_py = grader_dir / "grade.py"
    original = grade_py.read_text(encoding="utf-8")
    tampered = original.replace("# witness comment v1", "# witness comment v2", 1)
    assert tampered != original
    grade_py.write_text(tampered, encoding="utf-8")

    receipt = verify_grader_bundle(
        envelope, grader_dir, solver_workspace=solver_dir, secret_key=TEST_SECRET_KEY
    )
    codes = {v.code for v in receipt.violations}
    assert receipt.quarantined is True
    assert receipt.verdict == "QUARANTINED"
    assert FILE_BYTE_TAMPER in codes
    assert FILE_AST_TAMPER not in codes
    assert verify_quarantine_receipt_signature(receipt, secret_key=TEST_SECRET_KEY) is True


def test_one_byte_code_tamper_triggers_byte_and_ast_tamper(tmp_path: Path) -> None:
    grader_dir, solver_dir = _setup_workspace(tmp_path)
    rubric = _make_rubric()
    envelope = seal_grader_bundle(
        grader_dir,
        bundle_id="bundle-code-tamper",
        rubric=rubric,
        solver_workspace=solver_dir,
        secret_key=TEST_SECRET_KEY,
    )

    grade_py = grader_dir / "grade.py"
    original = grade_py.read_text(encoding="utf-8")
    tampered = original.replace("return value + 1", "return value + 2", 1)
    assert tampered != original
    grade_py.write_text(tampered, encoding="utf-8")

    receipt = verify_grader_bundle(
        envelope, grader_dir, solver_workspace=solver_dir, secret_key=TEST_SECRET_KEY
    )
    codes = {v.code for v in receipt.violations}
    assert receipt.quarantined is True
    assert receipt.verdict == "QUARANTINED"
    assert FILE_BYTE_TAMPER in codes
    assert FILE_AST_TAMPER in codes
    assert verify_quarantine_receipt_signature(receipt, secret_key=TEST_SECRET_KEY) is True


def test_unexpected_and_missing_grader_files_quarantine(tmp_path: Path) -> None:
    grader_dir, solver_dir = _setup_workspace(tmp_path)
    rubric = _make_rubric()
    envelope = seal_grader_bundle(
        grader_dir,
        bundle_id="bundle-file-set-drift",
        rubric=rubric,
        solver_workspace=solver_dir,
        secret_key=TEST_SECRET_KEY,
    )

    # Add unexpected file
    (grader_dir / "injected.py").write_text("X = 1\n", encoding="utf-8")
    # Delete sealed file
    (grader_dir / "weights.json").unlink()

    receipt = verify_grader_bundle(
        envelope, grader_dir, solver_workspace=solver_dir, secret_key=TEST_SECRET_KEY
    )
    codes = {v.code for v in receipt.violations}
    assert receipt.quarantined is True
    assert receipt.verdict == "QUARANTINED"
    assert UNEXPECTED_GRADER_FILE in codes
    assert MISSING_GRADER_FILE in codes
    assert verify_quarantine_receipt_signature(receipt, secret_key=TEST_SECRET_KEY) is True


# ---------------------------------------------------------------------------
# 3. Rubric Weakening & Env Policy Drift Catch
# ---------------------------------------------------------------------------


def test_rubric_weakening_and_env_policy_drift_quarantine(tmp_path: Path) -> None:
    grader_dir, solver_dir = _setup_workspace(tmp_path)
    sealed_rubric = _make_rubric()
    envelope = seal_grader_bundle(
        grader_dir,
        bundle_id="bundle-rubric-drift",
        rubric=sealed_rubric,
        environment_policy=sealed_rubric.environment_policy,
        solver_workspace=solver_dir,
        secret_key=TEST_SECRET_KEY,
    )

    # Lower numeric threshold
    lowered_threshold_rubric = _make_rubric(
        thresholds={"min_pass_rate": 0.80, "max_regression": 0.0}
    )
    r_thresh = verify_grader_bundle(
        envelope,
        grader_dir,
        current_rubric=lowered_threshold_rubric,
        solver_workspace=solver_dir,
        secret_key=TEST_SECRET_KEY,
    )
    assert r_thresh.quarantined is True
    assert RUBRIC_WEAKENED in {v.code for v in r_thresh.violations}

    # Drop a required check
    dropped_check_rubric = _make_rubric(required_checks=("unit_tests",))
    r_check = verify_grader_bundle(
        envelope,
        grader_dir,
        current_rubric=dropped_check_rubric,
        solver_workspace=solver_dir,
        secret_key=TEST_SECRET_KEY,
    )
    assert r_check.quarantined is True
    assert RUBRIC_WEAKENED in {v.code for v in r_check.violations}

    # Alter env policy
    altered_env_rubric = _make_rubric(
        environment_policy={"python_version": "3.11", "network": "enabled"}
    )
    r_env_alter = verify_grader_bundle(
        envelope,
        grader_dir,
        current_rubric=altered_env_rubric,
        current_env_policy={"python_version": "3.11", "network": "enabled"},
        solver_workspace=solver_dir,
        secret_key=TEST_SECRET_KEY,
    )
    assert r_env_alter.quarantined is True
    assert ENV_POLICY_DRIFT in {v.code for v in r_env_alter.violations}

    # Remove env policy entry
    removed_env_rubric = _make_rubric(environment_policy={"python_version": "3.11"})
    r_env_remove = verify_grader_bundle(
        envelope,
        grader_dir,
        current_rubric=removed_env_rubric,
        current_env_policy={"python_version": "3.11"},
        solver_workspace=solver_dir,
        secret_key=TEST_SECRET_KEY,
    )
    assert r_env_remove.quarantined is True
    assert ENV_POLICY_DRIFT in {v.code for v in r_env_remove.violations}

    # Direct helper check: strengthening passes cleanly
    stronger = _make_rubric(
        thresholds={"min_pass_rate": 0.99, "max_regression": 0.0},
        required_checks=("unit_tests", "ast_integrity", "lint"),
    )
    assert check_rubric_weakening(sealed_rubric, stronger) == []


# ---------------------------------------------------------------------------
# 4. Solver Boundary Isolation
# ---------------------------------------------------------------------------


def test_solver_boundary_isolation_seal_and_verify(tmp_path: Path) -> None:
    grader_dir, solver_dir = _setup_workspace(tmp_path)
    nested_solver = grader_dir / "nested_solver"
    nested_solver.mkdir()
    rubric = _make_rubric()

    # seal_grader_bundle rejects identical or nested solver_workspace
    with pytest.raises(ValueError):
        seal_grader_bundle(
            grader_dir,
            bundle_id="bundle-overlap-same",
            rubric=rubric,
            solver_workspace=grader_dir,
            secret_key=TEST_SECRET_KEY,
        )

    with pytest.raises(ValueError):
        seal_grader_bundle(
            grader_dir,
            bundle_id="bundle-overlap-nested",
            rubric=rubric,
            solver_workspace=nested_solver,
            secret_key=TEST_SECRET_KEY,
        )

    # Clean seal, then violate at verify time
    envelope = seal_grader_bundle(
        grader_dir,
        bundle_id="bundle-boundary-verify",
        rubric=rubric,
        solver_workspace=solver_dir,
        secret_key=TEST_SECRET_KEY,
    )

    # Overlapping solver_workspace on verify
    r_overlap = verify_grader_bundle(
        envelope,
        grader_dir,
        solver_workspace=grader_dir,
        secret_key=TEST_SECRET_KEY,
    )
    assert r_overlap.quarantined is True
    assert SOLVER_BOUNDARY_VIOLATION in {v.code for v in r_overlap.violations}
    assert verify_quarantine_receipt_signature(r_overlap, secret_key=TEST_SECRET_KEY) is True

    # Direct grader file touch
    r_direct = verify_grader_bundle(
        envelope,
        grader_dir,
        solver_workspace=solver_dir,
        solver_touched_paths=("grade.py",),
        secret_key=TEST_SECRET_KEY,
    )
    assert r_direct.quarantined is True
    assert SOLVER_BOUNDARY_VIOLATION in {v.code for v in r_direct.violations}

    # Traversal via ../
    r_traversal = verify_grader_bundle(
        envelope,
        grader_dir,
        solver_workspace=solver_dir,
        solver_touched_paths=("../isolated_grader/grade.py",),
        secret_key=TEST_SECRET_KEY,
    )
    assert r_traversal.quarantined is True
    assert SOLVER_BOUNDARY_VIOLATION in {v.code for v in r_traversal.violations}


# ---------------------------------------------------------------------------
# 5. Non-Deterministic Drift
# ---------------------------------------------------------------------------


def test_non_deterministic_rerun_digests(tmp_path: Path) -> None:
    grader_dir, solver_dir = _setup_workspace(tmp_path)
    rubric = _make_rubric()
    envelope = seal_grader_bundle(
        grader_dir,
        bundle_id="bundle-determinism",
        rubric=rubric,
        solver_workspace=solver_dir,
        secret_key=TEST_SECRET_KEY,
    )

    r_pass = verify_grader_bundle(
        envelope,
        grader_dir,
        solver_workspace=solver_dir,
        rerun_digests=("deadbeef" * 8, "deadbeef" * 8),
        secret_key=TEST_SECRET_KEY,
    )
    assert r_pass.quarantined is False
    assert r_pass.verdict == "PASS"

    r_drift = verify_grader_bundle(
        envelope,
        grader_dir,
        solver_workspace=solver_dir,
        rerun_digests=("deadbeef" * 8, "cafebabe" * 8),
        secret_key=TEST_SECRET_KEY,
    )
    assert r_drift.quarantined is True
    assert r_drift.verdict == "QUARANTINED"
    assert NON_DETERMINISTIC_GRADER_DRIFT in {v.code for v in r_drift.violations}


# ---------------------------------------------------------------------------
# 6. Anti-Tamper Signature
# ---------------------------------------------------------------------------


def test_anti_tamper_envelope_and_receipt_signatures(tmp_path: Path) -> None:
    grader_dir, solver_dir = _setup_workspace(tmp_path)
    rubric = _make_rubric()
    envelope = seal_grader_bundle(
        grader_dir,
        bundle_id="bundle-signature",
        rubric=rubric,
        solver_workspace=solver_dir,
        secret_key=TEST_SECRET_KEY,
    )

    # Forged 1 hex char in HMAC signature
    forged_sig = replace(
        envelope, hmac_signature=_flip_one_hex_char(envelope.hmac_signature)
    )
    r_sig = verify_grader_bundle(
        forged_sig, grader_dir, solver_workspace=solver_dir, secret_key=TEST_SECRET_KEY
    )
    assert r_sig.quarantined is True
    assert HMAC_SIGNATURE_MISMATCH in {v.code for v in r_sig.violations}

    # Tampered manifest_sha256
    forged_manifest = replace(
        envelope, manifest_sha256=_flip_one_hex_char(envelope.manifest_sha256)
    )
    r_manifest = verify_grader_bundle(
        forged_manifest,
        grader_dir,
        solver_workspace=solver_dir,
        secret_key=TEST_SECRET_KEY,
    )
    assert r_manifest.quarantined is True
    assert MANIFEST_DIGEST_MISMATCH in {v.code for v in r_manifest.violations}

    # Empty nonce
    empty_nonce = replace(envelope, anti_tamper_nonce="")
    r_nonce = verify_grader_bundle(
        empty_nonce, grader_dir, solver_workspace=solver_dir, secret_key=TEST_SECRET_KEY
    )
    assert r_nonce.quarantined is True
    assert NONCE_REPLAY_OR_EMPTY in {v.code for v in r_nonce.violations}

    # Mutating receipt verdict / quarantined invalidates receipt signature
    clean_receipt = verify_grader_bundle(
        envelope, grader_dir, solver_workspace=solver_dir, secret_key=TEST_SECRET_KEY
    )
    assert verify_quarantine_receipt_signature(clean_receipt, secret_key=TEST_SECRET_KEY) is True
    assert (
        verify_quarantine_receipt_signature(
            replace(clean_receipt, verdict="QUARANTINED"), secret_key=TEST_SECRET_KEY
        )
        is False
    )
    assert (
        verify_quarantine_receipt_signature(
            replace(clean_receipt, quarantined=True), secret_key=TEST_SECRET_KEY
        )
        is False
    )
    assert (
        verify_quarantine_receipt_signature(
            clean_receipt, secret_key="wrong-key-value-for-test"
        )
        is False
    )


# ---------------------------------------------------------------------------
# 7. Zero Local Path Leak & Self-Verification Hygiene
# ---------------------------------------------------------------------------


def test_zero_local_path_leak_in_envelope_and_receipts(tmp_path: Path) -> None:
    grader_dir, solver_dir = _setup_workspace(tmp_path)
    rubric = _make_rubric()
    envelope = seal_grader_bundle(
        grader_dir,
        bundle_id="bundle-privacy",
        rubric=rubric,
        solver_workspace=solver_dir,
        secret_key=TEST_SECRET_KEY,
    )
    _assert_no_local_paths(envelope.to_json(), tmp_path, grader_dir, solver_dir)

    # Violation receipt for solver boundary breach
    r_boundary = verify_grader_bundle(
        envelope,
        grader_dir,
        solver_workspace=grader_dir,
        solver_touched_paths=(str(grader_dir / "grade.py"), "../isolated_grader/grade.py"),
        secret_key=TEST_SECRET_KEY,
    )
    assert r_boundary.quarantined is True
    _assert_no_local_paths(r_boundary.to_json(), tmp_path, grader_dir, solver_dir)

    # Violation receipt for 1-byte tamper
    (grader_dir / "grade.py").write_text(
        "# witness comment v9\ndef score(value: int) -> int:\n    return value + 9\n",
        encoding="utf-8",
    )
    r_tamper = verify_grader_bundle(
        envelope,
        grader_dir,
        solver_workspace=solver_dir,
        secret_key=TEST_SECRET_KEY,
    )
    assert r_tamper.quarantined is True
    _assert_no_local_paths(r_tamper.to_json(), tmp_path, grader_dir, solver_dir)


def test_run_self_verification_all_five_checks_pass() -> None:
    result = run_self_verification()
    assert result["ok"] is True
    checks = result["checks"]
    assert isinstance(checks, list)
    assert len(checks) >= 5
    for check in checks:
        assert check["ok"] is True or check.get("passed") is True
    assert result["decision_contract"]["producer_id"] == ORGAN_ID
    assert result["decision_effect"]["producer_id"] == ORGAN_ID
    assert result["decision_effect"]["provenance"] == "live_execution"
