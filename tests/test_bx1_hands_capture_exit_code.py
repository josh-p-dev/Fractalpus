"""Tests for _hands_exit_code capture and fail-closed parity (BX-1 #8273)."""

from __future__ import annotations

from fractalpus.commands.hands_cmd import _hands_exit_code


def test_hands_exit_code_zero_on_live_capture_payload() -> None:
    payload = {"captured": True, "task_success": True}
    assert _hands_exit_code("capture", payload) == 0


def test_hands_exit_code_nonzero_on_capture_failure() -> None:
    assert _hands_exit_code("capture", {"captured": False, "error": "no frame"}) == 1
    assert _hands_exit_code("capture", {"captured": True, "error": "partial"}) == 1
    assert _hands_exit_code("capture", {}) == 1


def test_hands_exit_code_preserves_ok_contract() -> None:
    assert _hands_exit_code("capture", {"ok": True}) == 0
    assert _hands_exit_code("capture", {"ok": False}) == 1
