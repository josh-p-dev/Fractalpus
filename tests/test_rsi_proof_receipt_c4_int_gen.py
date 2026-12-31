"""Regression tests for C4 integer generation checks in proof_receipt.py (#6305)."""

from __future__ import annotations

from typing import Any

import pytest

from fractalpus.rsi.proof_receipt import TIER1_MAX_ELAPSED_MS, _eval_condition_4


def _base_bundle(
    *,
    target_generation: Any = 78,
    loaded_generation: Any = 78,
) -> dict[str, Any]:
    return {
        "live_activation": {
            "release_tag": "v3.9.0",
            "target_generation": target_generation,
            "generation_digest": "sha256:newdigest",
            "prior_generation_digest": "sha256:olddigest",
            "caller_role": "verifier",
            "serving_pid": 12345,
            "upgrader_pid": 67890,
            "generation_state": "active",
            "reload_required": False,
            "loaded_generation": loaded_generation,
            "loaded_generation_digest": "sha256:newdigest",
            "live_contract_canaries": {
                "ok": True,
                "elapsed_ms": 120.0,
            },
            "win32_popup_canary": {
                "ok": True,
                "popup_count": 0,
            },
        }
    }


def test_c4_integer_generations_match_passes() -> None:
    result = _eval_condition_4(_base_bundle(target_generation=78, loaded_generation=78))
    assert result["status"] == "PASS"
    assert result["passed"] is True
    assert result["target_generation"] == "78"
    assert result["violations"] == []
    assert result["reasons"] == []


def test_c4_integer_generation_mismatch_fails() -> None:
    result = _eval_condition_4(_base_bundle(target_generation=78, loaded_generation=77))
    assert result["status"] == "FAIL"
    assert result["passed"] is False
    assert "loaded_generation_mismatch" in result["violations"]


@pytest.mark.parametrize("bad_value", [None, True, False, 0, -5, "", "   "])
def test_c4_invalid_target_and_loaded_generations_rejected(bad_value: Any) -> None:
    result = _eval_condition_4(
        _base_bundle(target_generation=bad_value, loaded_generation=bad_value)
    )
    assert result["passed"] is False
    assert "missing_target_generation" in result["reasons"]
    assert "missing_loaded_generation" in result["violations"]


@pytest.mark.parametrize("bad_value", [None, True, False, 0, -1])
def test_c4_invalid_loaded_generation_with_valid_target_fails(bad_value: Any) -> None:
    result = _eval_condition_4(
        _base_bundle(target_generation=78, loaded_generation=bad_value)
    )
    assert result["status"] == "FAIL"
    assert result["passed"] is False
    assert "loaded_generation_mismatch" in result["violations"]


def test_c4_string_and_int_generation_match_passes() -> None:
    result = _eval_condition_4(_base_bundle(target_generation="78", loaded_generation=78))
    assert result["status"] == "PASS"
    assert result["passed"] is True
    assert result["target_generation"] == "78"

    result_rev = _eval_condition_4(
        _base_bundle(target_generation=78, loaded_generation="78")
    )
    assert result_rev["status"] == "PASS"
    assert result_rev["passed"] is True
    assert result_rev["target_generation"] == "78"


def test_tier1_max_elapsed_ms_unchanged() -> None:
    assert TIER1_MAX_ELAPSED_MS == 5000.0
