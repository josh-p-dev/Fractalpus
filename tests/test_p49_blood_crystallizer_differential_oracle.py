"""P49-2 E2E tests for Blood transpiler, Differential Equivalence Oracle, and Strangler Deletion."""

from __future__ import annotations

import hashlib
import json
import random
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from fractalpus.crystallizer.blood_transpiler import (
    BloodTranspileResult,
    transpile_python_to_blood,
)
from fractalpus.crystallizer.differential_oracle import (
    DEFAULT_E_VALUE_THRESHOLD,
    DEFAULT_MIN_VECTORS,
    DifferentialMismatch,
    run_differential_oracle,
    verify_oracle_receipt,
)
from fractalpus.crystallizer.pipeline import FourRungCrystallizer
from fractalpus.crystallizer.strangler_deleter import (
    DeletionCandidate,
    StranglerRollbackReceipt,
    execute_strangler_deletion,
    restore_from_rollback_receipt,
)

_PURE_S0_PYTHON = """\
def clamp_score(value: int, lo: int, hi: int) -> int:
    if value < lo:
        return lo
    if value > hi:
        return hi
    return value


def weighted_sum(a: int, b: int) -> int:
    total: int = 0
    for i in range(4):
        total += a + b + i
    return total
"""


def _legacy_score(payload: dict[str, int]) -> dict[str, int]:
    val = payload["value"]
    lo = payload["lo"]
    hi = payload["hi"]
    clamped = lo if val < lo else (min(val, hi))
    total = sum(payload["a"] + payload["b"] + i for i in range(4))
    return {"clamped": clamped, "weighted": total}


def _candidate_score_exact(payload: dict[str, int]) -> dict[str, int]:
    return _legacy_score(payload)


def _candidate_score_divergent(payload: dict[str, int]) -> dict[str, int]:
    res = _legacy_score(payload)
    if payload["value"] % 7 == 0:
        res["clamped"] += 1
    return res


def _fuzz_score_vector(rng: random.Random, _idx: int) -> dict[str, int]:
    lo = rng.randint(-50, 0)
    hi = rng.randint(1, 50)
    return {
        "value": rng.randint(-100, 100),
        "lo": lo,
        "hi": hi,
        "a": rng.randint(-20, 20),
        "b": rng.randint(-20, 20),
    }


def _affirm_judge(_payload: Any) -> dict[str, Any]:
    return {
        "verdict": "proceed",
        "covers_goal": True,
        "missing_safety_gate": False,
    }


# ---------------------------------------------------------------------------
# (a) transpile_python_to_blood
# ---------------------------------------------------------------------------


def test_transpile_pure_s0_python_emits_deterministic_crate_and_signatures() -> None:
    res1: BloodTranspileResult = transpile_python_to_blood(
        _PURE_S0_PYTHON,
        module_name="scoring_kernel",
        verify_cli=False,
    )
    res2: BloodTranspileResult = transpile_python_to_blood(
        _PURE_S0_PYTHON,
        module_name="scoring_kernel",
        verify_cli=False,
    )

    assert res1.ast_valid is True
    assert res1.diagnostics == ()
    assert res1.function_names == ("clamp_score", "weighted_sum")
    assert res1.source_sha256 == res2.source_sha256
    assert len(res1.source_sha256) == 64
    assert "namespace " in res1.blood_source
    assert "fn clamp_score(" in res1.blood_source
    assert "fn weighted_sum(" in res1.blood_source
    assert "std.Unsafe" not in res1.blood_source
    assert res1.function_signatures == res2.function_signatures
    assert len(res1.function_signatures) == 2
    assert isinstance(res1.crate_manifest, str)
    assert res1.crate_manifest == res2.crate_manifest
    assert 'name: "scoring_kernel"' in res1.crate_manifest


@pytest.mark.parametrize(
    ("bad_source", "expected_diag_fragment"),
    [
        ("def f(x: int) -> int:\n    return eval('x + 1')\n", "forbidden_call:eval"),
        ("import subprocess\ndef f() -> int:\n    return 1\n", "forbidden_import:subprocess"),
        ("import os\ndef f() -> int:\n    return 1\n", "forbidden_import:os"),
        ("async def f(x: int) -> int:\n    return x\n", "forbidden_construct:async_def"),
        ("def f() -> int:\n    # std.Unsafe\n    return 1\n", "forbidden_token:std.Unsafe"),
    ],
)
def test_transpile_rejects_impure_or_unsupported_constructs(
    bad_source: str,
    expected_diag_fragment: str,
) -> None:
    res = transpile_python_to_blood(
        bad_source,
        module_name="impure_candidate",
        verify_cli=False,
    )
    assert res.ast_valid is False
    assert any(expected_diag_fragment in diag for diag in res.diagnostics)


# ---------------------------------------------------------------------------
# (b) run_differential_oracle + verify_oracle_receipt + equivalence_receipt
# ---------------------------------------------------------------------------


def test_differential_oracle_passes_and_receipt_verifies(tmp_path: Path) -> None:
    report = run_differential_oracle(
        _legacy_score,
        _candidate_score_exact,
        fuzz_generator=_fuzz_score_vector,
        min_vectors=DEFAULT_MIN_VECTORS,
        e_value_threshold=DEFAULT_E_VALUE_THRESHOLD,
        seed=123,
        ops_dir=tmp_path / "ops",
    )

    assert report.passed is True
    assert report.canonical_equivalence is True
    assert report.total_vectors >= DEFAULT_MIN_VECTORS
    assert report.exact_matches == report.total_vectors
    assert report.mismatches == ()
    assert report.e_value_passed is True
    assert report.perturbation_consequential is True

    ok, reason = verify_oracle_receipt(report)
    assert ok is True
    assert reason == "verified"

    eq_receipt = report.equivalence_receipt()
    assert eq_receipt["passed"] is True
    assert eq_receipt["report_sha256"] == report.report_sha256
    assert eq_receipt["total_vectors"] == report.total_vectors


def test_differential_oracle_rejects_mismatch_and_tampered_receipt() -> None:
    bad_report = run_differential_oracle(
        _legacy_score,
        _candidate_score_divergent,
        fuzz_generator=_fuzz_score_vector,
        min_vectors=DEFAULT_MIN_VECTORS,
        seed=7,
    )

    assert bad_report.passed is False
    assert bad_report.canonical_equivalence is False
    assert len(bad_report.mismatches) > 0
    assert isinstance(bad_report.mismatches[0], DifferentialMismatch)

    good_report = run_differential_oracle(
        _legacy_score,
        _candidate_score_exact,
        fuzz_generator=_fuzz_score_vector,
        min_vectors=DEFAULT_MIN_VECTORS,
        seed=7,
    )
    tampered = replace(good_report, report_sha256="0" * 64)
    ok, reason = verify_oracle_receipt(tampered)
    assert ok is False
    assert "sha256" in reason.lower() or "mismatch" in reason.lower()


# ---------------------------------------------------------------------------
# (c) execute_strangler_deletion + restore_from_rollback_receipt
# ---------------------------------------------------------------------------


def test_strangler_deletion_refuses_missing_failed_and_tampered_receipts(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    legacy_file = repo_root / "pkg" / "legacy_scoring.py"
    legacy_file.parent.mkdir(parents=True, exist_ok=True)
    legacy_file.write_text(_PURE_S0_PYTHON, encoding="utf-8")

    # 1. Missing oracle report
    missing_cand = DeletionCandidate(
        module_path="pkg/legacy_scoring.py",
        loc=12,
        invoked=50,
        replacement_path="kernels/scoring.blood",
        replacement_kind="blood",
        oracle_report=None,
        artifact_verified=True,
        observation_waves=2,
    )
    res_missing = execute_strangler_deletion([missing_cand], repo_root=repo_root)
    assert res_missing.status == "blocked"
    assert legacy_file.is_file()

    # 2. Failed/mismatched oracle report
    bad_oracle = run_differential_oracle(
        _legacy_score,
        _candidate_score_divergent,
        fuzz_generator=_fuzz_score_vector,
        min_vectors=DEFAULT_MIN_VECTORS,
        seed=11,
    )
    failed_cand = DeletionCandidate(
        module_path="pkg/legacy_scoring.py",
        loc=12,
        invoked=50,
        replacement_path="kernels/scoring.blood",
        replacement_kind="blood",
        oracle_report=bad_oracle,
        artifact_verified=True,
        observation_waves=2,
    )
    res_failed = execute_strangler_deletion([failed_cand], repo_root=repo_root)
    assert res_failed.status == "blocked"
    assert legacy_file.is_file()

    # 3. Tampered report_sha256
    good_oracle = run_differential_oracle(
        _legacy_score,
        _candidate_score_exact,
        fuzz_generator=_fuzz_score_vector,
        min_vectors=DEFAULT_MIN_VECTORS,
        seed=11,
    )
    tampered_oracle = replace(good_oracle, report_sha256="f" * 64)
    tampered_cand = DeletionCandidate(
        module_path="pkg/legacy_scoring.py",
        loc=12,
        invoked=50,
        replacement_path="kernels/scoring.blood",
        replacement_kind="blood",
        oracle_report=tampered_oracle,
        artifact_verified=True,
        observation_waves=2,
    )
    res_tampered = execute_strangler_deletion([tampered_cand], repo_root=repo_root)
    assert res_tampered.status == "blocked"
    assert "oracle_receipt_invalid" in res_tampered.blocked_paths["pkg/legacy_scoring.py"]
    assert legacy_file.is_file()


def test_strangler_deletion_deletes_persists_receipt_and_restores_exact_sha256(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    ops_dir = tmp_path / "ops"
    legacy_file = repo_root / "pkg" / "legacy_scoring.py"
    legacy_file.parent.mkdir(parents=True, exist_ok=True)
    legacy_file.write_text(_PURE_S0_PYTHON, encoding="utf-8")
    expected_sha = hashlib.sha256(_PURE_S0_PYTHON.encode("utf-8")).hexdigest()

    oracle = run_differential_oracle(
        _legacy_score,
        _candidate_score_exact,
        fuzz_generator=_fuzz_score_vector,
        min_vectors=DEFAULT_MIN_VECTORS,
        seed=19,
    )
    cand = DeletionCandidate(
        module_path="pkg/legacy_scoring.py",
        loc=12,
        invoked=100,
        replacement_path="kernels/scoring.blood",
        replacement_kind="blood",
        oracle_report=oracle,
        artifact_verified=True,
        observation_waves=2,
    )

    receipt: StranglerRollbackReceipt = execute_strangler_deletion(
        [cand],
        repo_root=repo_root,
        ops_dir=ops_dir,
    )
    assert receipt.status == "deleted"
    assert not legacy_file.exists()
    assert len(receipt.retired_modules) == 1
    assert receipt.retired_modules[0].original_sha256 == expected_sha
    assert receipt.receipt_path is not None
    receipt_file = Path(receipt.receipt_path)
    assert receipt_file.is_file()
    persisted = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert persisted["status"] == "deleted"
    assert persisted["rollback_sha256"] == receipt.rollback_sha256

    restored = restore_from_rollback_receipt(receipt, repo_root=repo_root)
    assert restored == ("pkg/legacy_scoring.py",)
    assert legacy_file.is_file()
    restored_text = legacy_file.read_text(encoding="utf-8")
    assert hashlib.sha256(restored_text.encode("utf-8")).hexdigest() == expected_sha


# ---------------------------------------------------------------------------
# (d) Live FourRungCrystallizer.run_module(...) E2E dispatch
# ---------------------------------------------------------------------------


def test_four_rung_crystallizer_run_module_promoted_and_blocked_paths(
    tmp_path: Path,
) -> None:
    crystallizer = FourRungCrystallizer(
        ops_dir=tmp_path / "ops",
        judge_fn=_affirm_judge,
        min_vectors=DEFAULT_MIN_VECTORS,
        e_value_threshold=DEFAULT_E_VALUE_THRESHOLD,
    )

    promoted_report = crystallizer.run_module(
        "pkg/scoring_kernel.py",
        _PURE_S0_PYTHON,
        target_backend="blood",
        legacy_fn=_legacy_score,
        candidate_fn=_candidate_score_exact,
        fuzz_generator=_fuzz_score_vector,
        invoked=42,
        observation_waves=2,
        verify_blood_cli=False,
        seed=31,
    )
    assert promoted_report.promoted is True
    assert promoted_report.blood_result is not None
    assert promoted_report.blood_result.ast_valid is True
    assert promoted_report.oracle_report is not None
    assert promoted_report.oracle_report.passed is True
    assert promoted_report.deletion_manifest is not None
    assert promoted_report.deletion_manifest.status == "approved_delete"

    blocked_report = crystallizer.run_module(
        "pkg/scoring_kernel.py",
        _PURE_S0_PYTHON,
        target_backend="blood",
        legacy_fn=_legacy_score,
        candidate_fn=_candidate_score_divergent,
        fuzz_generator=_fuzz_score_vector,
        invoked=42,
        observation_waves=2,
        verify_blood_cli=False,
        seed=31,
    )
    assert blocked_report.promoted is False
    assert blocked_report.oracle_report is not None
    assert blocked_report.oracle_report.passed is False
    assert blocked_report.deletion_manifest is not None
    assert blocked_report.deletion_manifest.status == "blocked"
