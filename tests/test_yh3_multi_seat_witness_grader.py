"""Behavioral tests for multi_seat_witness_grader (YH-3, #7585)."""

from __future__ import annotations

import pytest

from fractalpus.eval import blind_witness_grader
from fractalpus.eval.blind_witness_grader import IsolationViolationError
from fractalpus.eval.multi_seat_witness_grader import (
    grade_multi_seat_witness,
    sanitize_seat_record,
)


def _clean_seat(seat_id: str, idx: int) -> dict[str, object]:
    return {
        "seat_id": seat_id,
        "claimed_rung": "live_verified",
        "unit_receipt_hashes": [f"unit-hash-{idx}"],
        "live_receipt_hashes": [f"live-hash-{idx}"],
        "window_ids": [f"win-{idx}"],
        "desktop_id": f"desk-{idx}",
        "focus_tokens": [f"focus-{idx}"],
        "output_dir": f"out/seat_{idx}",
        "artifact_hashes": {f"out/seat_{idx}/result.json": f"art-{idx}"},
        "session_tokens": [f"sess-{idx}"],
        "state_tokens": [f"state-{idx}"],
    }


def test_clean_isolated_multi_seat_returns_act() -> None:
    seats = [_clean_seat("seat-a", 1), _clean_seat("seat-b", 2)]
    verdict = grade_multi_seat_witness(seats)
    assert verdict["decision"] == "act"
    assert verdict["outcome"] == "act"
    assert verdict["seat_count"] == 2
    assert verdict["seat_violations"] == []
    assert verdict["cross_seat_violations"] == []
    assert len(verdict["receipt_digest"]) == 64


def test_empty_seats_fails_closed() -> None:
    verdict = grade_multi_seat_witness([])
    assert verdict["decision"] == "hold"
    assert verdict["reason"] == "no_seats_provided"


def test_strips_self_report_diff_and_identity_leakage() -> None:
    seat = _clean_seat("seat-a", 1)
    seat["builder_report"] = "100% verified LGTM"
    seat["diff"] = "+ some patch"
    seat["model_slug"] = "secret-model"
    seat["seat_model"] = "another-model"

    sanitized = sanitize_seat_record(seat, seat_index=0)
    assert "builder_report" in sanitized.stripped_fields
    assert "diff" in sanitized.stripped_fields
    assert "model_slug" in sanitized.stripped_fields
    assert "seat_model" in sanitized.stripped_fields

    with pytest.raises(IsolationViolationError):
        sanitize_seat_record(seat, seat_index=0, strict_reject=True)


def test_honesty_ladder_inflation_fails_closed() -> None:
    seat = _clean_seat("seat-a", 1)
    seat["claimed_rung"] = "live_verified"
    seat["live_receipt_hashes"] = []

    verdict = grade_multi_seat_witness([seat])
    assert verdict["decision"] == "hold"
    codes = [v["code"] for v in verdict["seat_violations"]]
    assert "honesty_ladder_inflation" in codes


def test_unknown_provenance_rung_escalates() -> None:
    seat = _clean_seat("seat-a", 1)
    seat["claimed_rung"] = "vibes_verified"

    verdict = grade_multi_seat_witness([seat])
    assert verdict["decision"] == "escalate"
    codes = [v["code"] for v in verdict["seat_violations"]]
    assert "unknown_provenance_rung" in codes


def test_cross_seat_window_desktop_focus_collision_holds() -> None:
    seat_a = _clean_seat("seat-a", 1)
    seat_b = _clean_seat("seat-b", 2)
    seat_b["window_ids"] = ["win-1"]
    seat_b["desktop_id"] = "desk-1"
    seat_b["focus_tokens"] = ["focus-1"]

    verdict = grade_multi_seat_witness([seat_a, seat_b])
    assert verdict["decision"] == "hold"
    codes = {v["code"] for v in verdict["cross_seat_violations"]}
    assert "window_collision" in codes
    assert "desktop_collision" in codes
    assert "focus_collision" in codes


def test_cross_seat_artifact_overwrite_and_token_leak_holds() -> None:
    seat_a = _clean_seat("seat-a", 1)
    seat_b = _clean_seat("seat-b", 2)
    seat_b["output_dir"] = "out/seat_1"
    seat_b["artifact_hashes"] = {"out/seat_1/result.json": "art-2"}
    seat_b["session_tokens"] = ["sess-1"]
    seat_b["state_tokens"] = ["state-1"]

    verdict = grade_multi_seat_witness([seat_a, seat_b])
    assert verdict["decision"] == "hold"
    codes = {v["code"] for v in verdict["cross_seat_violations"]}
    assert "output_dir_collision" in codes
    assert "artifact_overwrite" in codes
    assert "session_token_leak" in codes
    assert "state_token_leak" in codes


def test_blind_witness_grader_wiring() -> None:
    seats = [_clean_seat("seat-a", 1), _clean_seat("seat-b", 2)]
    verdict = blind_witness_grader.grade_multi_seat_witness(seats)
    assert verdict["decision"] == "act"
    assert verdict["seat_count"] == 2
