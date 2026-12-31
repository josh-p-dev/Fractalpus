"""Regression tests for Condition 4 integer generation handling in proof_receipt."""

from __future__ import annotations

import pytest

from fractalpus.rsi.proof_receipt import _eval_condition_4


def _base_live_activation(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "release_tag": "v3.9.0",
        "target_generation": 78,
        "loaded_generation": 78,
        "generation_digest": "sha256:newgen",
        "prior_generation_digest": "sha256:oldgen",
        "loaded_generation_digest": "sha256:newgen",
        "caller_role": "serving",
        "serving_pid": 4242,
        "upgrader_pid": 1111,
        "generation_state": "active",
        "reload_required": False,
        "live_contract_canaries": {"ok": True, "elapsed_ms": 120.0},
        "win32_popup_canary": {"ok": True, "popup_count": 0},
    }
    payload.update(overrides)
    return payload


def test_c4_integer_generations_equal_pass() -> None:
    res = _eval_condition_4({"live_activation": _base_live_activation(target_generation=78, loaded_generation=78)})
    assert res["status"] == "PASS"
    assert res["passed"] is True
    assert res["violations"] == []
    assert res["reasons"] == []


def test_c4_integer_generations_mismatch_fails() -> None:
    res = _eval_condition_4({"live_activation": _base_live_activation(target_generation=78, loaded_generation=77)})
    assert res["status"] == "FAIL"
    assert res["passed"] is False
    assert "loaded_generation_mismatch" in res["violations"]


@pytest.mark.parametrize("bad_value", [None, True, False, 0, -5, ""])
def test_c4_invalid_target_generation_reports_missing(bad_value: object) -> None:
    res = _eval_condition_4(
        {"live_activation": _base_live_activation(target_generation=bad_value, loaded_generation=78)}
    )
    assert res["passed"] is False
    assert "missing_target_generation" in res["reasons"]


@pytest.mark.parametrize("bad_value", [None, True, False, 0, -5, ""])
def test_c4_invalid_loaded_generation_reports_violation(bad_value: object) -> None:
    res = _eval_condition_4(
        {"live_activation": _base_live_activation(target_generation=78, loaded_generation=bad_value)}
    )
    assert res["status"] == "FAIL"
    assert res["passed"] is False
    assert "loaded_generation_mismatch" in res["violations"]


def test_c4_both_missing_loaded_and_target_generation() -> None:
    res = _eval_condition_4(
        {"live_activation": _base_live_activation(target_generation=None, loaded_generation=None)}
    )
    assert res["passed"] is False
    assert "missing_target_generation" in res["reasons"]
    assert "missing_loaded_generation" in res["violations"]


def test_c4_string_and_int_matching_generation_passes() -> None:
    res = _eval_condition_4(
        {"live_activation": _base_live_activation(target_generation="78", loaded_generation=78)}
    )
    assert res["status"] == "PASS"
    assert res["passed"] is True
    assert res["violations"] == []
