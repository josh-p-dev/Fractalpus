"""Tests for BH-5C (#9474): Live Desktop Multimodal Crucible -> Signed FourGearRunReceipt."""

from __future__ import annotations

from dataclasses import replace

from fractalpus.ghost_hands.live_desktop_multimodal_crucible import (
    run_live_desktop_crucible,
    verify_crucible_receipt,
)


def _ok_focus(_payload: dict) -> dict:
    return {"ok": True, "allow": True, "decision": "allow", "reason_code": "CLEAR"}


def _fail_focus(_payload: dict) -> dict:
    return {
        "ok": True,
        "allow": False,
        "decision": "block_focus_steal",
        "reason_code": "TARGET_IS_FOREGROUND_HWND",
    }


def _ok_stage(app: str) -> dict:
    return {"ok": True, "status": "passed", "detail": f"ok:{app}"}


def _fail_stage(app: str) -> dict:
    return {"ok": False, "status": "failed", "detail": f"failed:{app}"}


def test_full_4_stage_live_verified_and_signature_valid() -> None:
    receipt = run_live_desktop_crucible(
        "notepad.exe",
        focus_guard_fn=_ok_focus,
        hardware_runner_fn=_ok_stage,
        perception_fn=_ok_stage,
        crosscheck_fn=_ok_stage,
        interactive_desktop_override=True,
        signing_key="test-secret-key",
        timestamp_utc="2027-01-01T00:00:00+00:00",
    )
    assert receipt.ok is True
    assert receipt.status == "live_verified"
    assert receipt.live_verified is True
    assert receipt.zero_focus_steal is True
    assert receipt.target_app == "notepad.exe"
    assert receipt.four_gear_receipt.live_verified is True
    assert receipt.four_gear_receipt.ok is True
    assert len(receipt.stage_results) == 4

    valid, reasons = verify_crucible_receipt(receipt, signing_key="test-secret-key")
    assert valid is True
    assert reasons == ()

    bad_key_ok, bad_key_reasons = verify_crucible_receipt(receipt, signing_key="wrong-key")
    assert bad_key_ok is False
    assert "signature_hmac_sha256 mismatch" in bad_key_reasons


def test_tampering_detected_on_all_critical_fields() -> None:
    base = run_live_desktop_crucible(
        "calc.exe",
        focus_guard_fn=_ok_focus,
        hardware_runner_fn=_ok_stage,
        perception_fn=_ok_stage,
        crosscheck_fn=_ok_stage,
        interactive_desktop_override=True,
        signing_key="k",
        timestamp_utc="2027-01-01T00:00:00+00:00",
    )
    for field_name, bad_val in (
        ("live_verified", False),
        ("zero_focus_steal", False),
        ("status", "skipped"),
        ("target_app", "notepad.exe"),
    ):
        tampered = replace(base, **{field_name: bad_val})
        valid, _ = verify_crucible_receipt(tampered, signing_key="k")
        assert valid is False, f"Tampering {field_name} should fail verification"

    tampered_fg = replace(base.four_gear_receipt, live_verified=False)
    tampered_nested = replace(base, four_gear_receipt=tampered_fg)
    valid, reasons = verify_crucible_receipt(tampered_nested, signing_key="k")
    assert valid is False
    assert any("four_gear_receipt" in r for r in reasons)


def test_headless_fallback_never_fakes_live_verified() -> None:
    receipt = run_live_desktop_crucible(
        "notepad.exe",
        interactive_desktop_override=False,
        signing_key="k",
    )
    assert receipt.ok is False
    assert receipt.live_verified is False
    assert receipt.status in {"skipped", "unavailable"}
    assert receipt.reason
    valid, _ = verify_crucible_receipt(receipt, signing_key="k")
    assert valid is True


def test_missing_live_runners_returns_unavailable() -> None:
    receipt = run_live_desktop_crucible(
        "notepad.exe",
        focus_guard_fn=_ok_focus,
        interactive_desktop_override=True,
        signing_key="k",
    )
    assert receipt.ok is False
    assert receipt.live_verified is False
    assert receipt.status == "unavailable"
    assert receipt.four_gear_receipt.live_verified is False


def test_zero_focus_steal_false_never_live_verified() -> None:
    receipt = run_live_desktop_crucible(
        "notepad.exe",
        focus_guard_fn=_fail_focus,
        hardware_runner_fn=_ok_stage,
        perception_fn=_ok_stage,
        crosscheck_fn=_ok_stage,
        interactive_desktop_override=True,
        signing_key="k",
    )
    assert receipt.ok is False
    assert receipt.live_verified is False
    assert receipt.zero_focus_steal is False


def test_failed_perception_never_live_verified() -> None:
    receipt = run_live_desktop_crucible(
        "notepad.exe",
        focus_guard_fn=_ok_focus,
        hardware_runner_fn=_ok_stage,
        perception_fn=_fail_stage,
        crosscheck_fn=_ok_stage,
        interactive_desktop_override=True,
        signing_key="k",
    )
    assert receipt.ok is False
    assert receipt.live_verified is False


def test_failed_crosscheck_never_live_verified() -> None:
    receipt = run_live_desktop_crucible(
        "notepad.exe",
        focus_guard_fn=_ok_focus,
        hardware_runner_fn=_ok_stage,
        perception_fn=_ok_stage,
        crosscheck_fn=_fail_stage,
        interactive_desktop_override=True,
        signing_key="k",
    )
    assert receipt.ok is False
    assert receipt.live_verified is False


def test_canon_law_1_stock_allowlist_and_bypass_rejection() -> None:
    bad_app = run_live_desktop_crucible("blender.exe", signing_key="k")
    assert bad_app.ok is False
    assert bad_app.live_verified is False
    assert bad_app.four_gear_receipt.canon_law_1_ok is False

    bad_flag = run_live_desktop_crucible(
        "notepad.exe",
        bypass_flags=["cdp_js"],
        signing_key="k",
    )
    assert bad_flag.ok is False
    assert bad_flag.live_verified is False
    assert bad_flag.four_gear_receipt.canon_law_1_ok is False

    bad_action = run_live_desktop_crucible(
        "calc.exe",
        hardware_action={"channel": "wm_settext"},
        signing_key="k",
    )
    assert bad_action.ok is False
    assert bad_action.live_verified is False
    assert bad_action.four_gear_receipt.canon_law_1_ok is False


def test_closed_loop_agent_wires_live_desktop_crucible_honestly() -> None:
    from fractalpus.ghost_hands.closed_loop_agent import ClosedLoopAgent

    agent = ClosedLoopAgent()
    headless_receipt = agent.run_live_desktop_crucible(
        "notepad.exe",
        interactive_desktop_override=False,
        signing_key="agent-key",
    )
    assert headless_receipt.ok is False
    assert headless_receipt.live_verified is False
    assert headless_receipt.status in {"skipped", "unavailable"}
    valid, reasons = verify_crucible_receipt(headless_receipt, signing_key="agent-key")
    assert valid is True
    assert reasons == ()

    unavailable_receipt = agent.run_live_desktop_crucible(
        "notepad.exe",
        focus_guard_fn=_ok_focus,
        interactive_desktop_override=True,
        signing_key="agent-key",
    )
    assert unavailable_receipt.ok is False
    assert unavailable_receipt.live_verified is False
    assert unavailable_receipt.status == "unavailable"
