"""Behavioral hardening tests for SmartScript v2 canary & graduation pipeline (#6286)."""

from __future__ import annotations

import math

import pytest

from fractalpus.smartscripts.canary import (
    compare_shadow_vs_baseline,
    validate_canary_pass_gate,
)
from fractalpus.smartscripts.graduation_pipeline import (
    GraduatedSkillReceipt,
    ShadowVerifyResult,
    mine_and_graduate,
    validate_graduation_promotion_gate,
)


def test_canary_pass_gate_valid_green_metrics() -> None:
    ok, reason = validate_canary_pass_gate(
        {"samples": 5, "pass_rate": 1.0, "error_rate": 0.0, "latency_ms": 12.5}
    )
    assert ok is True
    assert reason == "ok"

    ok2, reason2 = validate_canary_pass_gate(
        {"samples": [1, 2, 3], "pass_rate": 0.9, "error_rate": 0.1},
        min_samples=3,
        min_pass_rate=0.85,
        max_error_rate=0.1,
    )
    assert ok2 is True
    assert reason2 == "ok"


@pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf])
def test_canary_pass_gate_rejects_non_finite_metrics(bad_value: float) -> None:
    ok, reason = validate_canary_pass_gate(
        {"samples": 2, "pass_rate": bad_value, "error_rate": 0.0}
    )
    assert ok is False
    assert "non_finite" in reason

    ok_err, reason_err = validate_canary_pass_gate(
        {"samples": 2, "pass_rate": 1.0, "error_rate": bad_value}
    )
    assert ok_err is False
    assert "non_finite" in reason_err

    ok_other, reason_other = validate_canary_pass_gate(
        {"samples": 2, "pass_rate": 1.0, "custom_score": bad_value}
    )
    assert ok_other is False
    assert "non_finite" in reason_other


def test_canary_pass_gate_rejects_bool_as_number() -> None:
    ok, reason = validate_canary_pass_gate({"samples": True, "pass_rate": 1.0})
    assert ok is False
    assert "bool_as_number" in reason

    ok2, reason2 = validate_canary_pass_gate({"samples": 2, "pass_rate": True})
    assert ok2 is False
    assert "bool_as_number" in reason2

    ok3, reason3 = validate_canary_pass_gate({"samples": 2, "error_rate": False})
    assert ok3 is False
    assert "bool_as_number" in reason3


def test_canary_pass_gate_rejects_missing_empty_samples_and_out_of_range_rates() -> None:
    assert validate_canary_pass_gate(None)[0] is False
    assert validate_canary_pass_gate({})[0] is False
    assert validate_canary_pass_gate({"pass_rate": 1.0})[0] is False
    assert validate_canary_pass_gate({"samples": [], "pass_rate": 1.0})[0] is False
    assert validate_canary_pass_gate({"samples": 0, "pass_rate": 1.0})[0] is False
    assert validate_canary_pass_gate({"samples": 2, "pass_rate": 1.5})[0] is False
    assert validate_canary_pass_gate({"samples": 2, "pass_rate": -0.1})[0] is False
    assert validate_canary_pass_gate({"samples": 2, "error_rate": 1.1})[0] is False
    assert validate_canary_pass_gate({"samples": 2, "error_rate": -0.01})[0] is False
    assert validate_canary_pass_gate({"samples": 2, "pass_rate": 1.0}, min_pass_rate=math.nan)[0] is False
    assert validate_canary_pass_gate({"samples": 2, "error_rate": 0.0}, max_error_rate=math.inf)[0] is False
    assert validate_canary_pass_gate({"samples": 2, "pass_rate": 1.0}, min_samples=True)[0] is False


def test_compare_shadow_vs_baseline_flags_bool_vs_int_and_nan() -> None:
    r_bool = compare_shadow_vs_baseline("demo-skill", {"ok": 1}, {"ok": True})
    assert r_bool.matched is False
    assert r_bool.divergence_kind == "type_mismatch"

    r_nan = compare_shadow_vs_baseline("demo-skill", {"v": math.nan}, {"v": math.nan})
    assert r_nan.matched is False


def test_graduation_promotion_gate_accepts_valid_green_receipt() -> None:
    receipt = {
        "skill_id": "wal-motif-abc123",
        "status": "graduated",
        "pass_rate": 1.0,
        "error_rate": 0.0,
        "score": 0.98,
        "duration_ms": 14.2,
        "shadow_verify": {"passed": True, "rolled_back": False, "duration_ms": 10.0},
        "canary_receipt": {"passed": True, "score": 0.99},
    }
    ok, reason = validate_graduation_promotion_gate(receipt)
    assert ok is True
    assert reason == "ok"


def test_graduation_promotion_gate_blocks_unverified_missing_and_mismatched() -> None:
    base = {
        "skill_id": "wal-motif-abc123",
        "status": "graduated",
        "shadow_verify": {"passed": True, "rolled_back": False},
        "canary_receipt": {"passed": True},
    }

    assert validate_graduation_promotion_gate(None)[0] is False
    assert validate_graduation_promotion_gate({**base, "status": "skipped"})[0] is False
    assert validate_graduation_promotion_gate({**base, "status": ""})[0] is False
    assert validate_graduation_promotion_gate({**base, "shadow_verify": None})[0] is False
    assert validate_graduation_promotion_gate({**base, "shadow_verify": {"passed": False}})[0] is False
    assert validate_graduation_promotion_gate({**base, "shadow_verify": {"passed": True, "rolled_back": True}})[0] is False
    assert validate_graduation_promotion_gate({**base, "canary_receipt": None})[0] is False
    assert validate_graduation_promotion_gate({**base, "canary_receipt": {"passed": False, "recovered": False}})[0] is False
    assert validate_graduation_promotion_gate({**base, "score": math.nan})[0] is False
    assert validate_graduation_promotion_gate({**base, "threshold": math.inf})[0] is False
    assert validate_graduation_promotion_gate({**base, "pass_rate": True})[0] is False
    assert validate_graduation_promotion_gate(base, min_pass_rate=math.nan)[0] is False
    assert validate_graduation_promotion_gate(base, max_error_rate=-math.inf)[0] is False

    dataclass_receipt = GraduatedSkillReceipt(
        skill_id="wal-motif-xyz",
        motif_sha256="deadbeef",
        version=1,
        script_sha256="cafebabe",
        manifest_path="v1.manifest.json",
        script_path="v1.py",
        status="graduated",
        occurrences=3,
        distinct_sessions=2,
        shadow_verify=ShadowVerifyResult(
            passed=True, skill_id="wal-motif-xyz", version=1, script_sha256="cafebabe"
        ),
    )
    ok_no_canary, reason_no_canary = validate_graduation_promotion_gate(
        dataclass_receipt, require_canary_receipt=True
    )
    assert ok_no_canary is False
    assert reason_no_canary == "missing_canary_receipt"

    ok_shadow_only, _ = validate_graduation_promotion_gate(
        dataclass_receipt, require_canary_receipt=False
    )
    assert ok_shadow_only is True


@pytest.mark.parametrize("bad_timeout", [math.nan, math.inf, -math.inf, 0.0, -5.0, True])
def test_mine_and_graduate_rejects_invalid_timeout(bad_timeout: float, tmp_path) -> None:
    wal = tmp_path / "wal.jsonl"
    wal.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="timeout_sec"):
        mine_and_graduate(
            wal,
            store_dir=tmp_path / "store",
            repo_root=tmp_path,
            timeout_sec=bad_timeout,
        )
