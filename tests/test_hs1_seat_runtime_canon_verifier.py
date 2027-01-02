"""Tests for Canon Law 1 hardware-only seat dispatch and isolated teardown verifier (HS-1, #9358)."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from fractalpus.ghost_hands.seat_runtime import (
    HardwareInputEvent,
    HardwareInputReceipt,
    NativeWindowsVirtualDesktopSeat,
    SeatRuntimeManager,
    dispatch_seat_runtime,
)
from fractalpus.ghost_hands.seat_runtime_canon_verifier import (
    detect_seat_runtime_bypass_markers,
    verify_seat_dispatch_canon,
    verify_seat_runtime_canon,
    verify_seat_teardown_isolation,
)

FIXED_UTC = datetime(2027, 1, 1, 12, 30, 0, tzinfo=timezone.utc)
FIXED_UTC_ISO = FIXED_UTC.isoformat()


def _fixed_clock() -> datetime:
    return FIXED_UTC


def _make_clean_event() -> HardwareInputEvent:
    return HardwareInputEvent(
        kind="mouse_click",
        x=320,
        y=240,
        button="left",
        metadata={"source": "canon_test"},
    )


def _make_clean_receipt(seat: NativeWindowsVirtualDesktopSeat) -> HardwareInputReceipt:
    return HardwareInputReceipt(
        seat_id=seat.seat_id,
        surface_kind=seat.surface_kind,
        event_kind="mouse_click",
        executed=True,
        hardware_path="win32_sendinput",
        yielded_to_human=False,
        yield_latency_us=4.2,
        timestamp_ns=123456789,
        details={"desktop_index": seat.desktop_index},
    )


class TestCleanCanonVerification:
    def test_clean_dispatch_and_isolated_teardown_passes(self) -> None:
        manager = SeatRuntimeManager()
        seat = manager.create_seat("native_windows_virtual_desktop", desktop_index=2)
        assert isinstance(seat, NativeWindowsVirtualDesktopSeat)

        event = _make_clean_event()
        receipt = _make_clean_receipt(seat)
        assert manager.release_seat(seat.seat_id) is True

        report = verify_seat_runtime_canon(
            seat=seat,
            manager=manager,
            event=event,
            receipt=receipt,
            commands=("sendinput --desktop 2",),
            config={"mode": "hardware_only"},
            metadata={"owner": "hs1_test"},
            clock=_fixed_clock,
        )

        assert report.passed is True
        assert report.violations == ()
        assert len(report.sha384_digest) == 96
        assert all(c in "0123456789abcdef" for c in report.sha384_digest)
        assert report.verified_at_utc == FIXED_UTC_ISO
        assert report.dispatch_report is not None
        assert report.dispatch_report.passed is True
        assert report.dispatch_report.verified_at_utc == FIXED_UTC_ISO
        assert report.teardown_report is not None
        assert report.teardown_report.passed is True
        assert report.teardown_report.verified_at_utc == FIXED_UTC_ISO

    def test_naive_clock_normalized_to_utc(self) -> None:
        naive = datetime(2027, 1, 1, 12, 30, 0)
        report = verify_seat_dispatch_canon(
            event=_make_clean_event(),
            hardware_path="win32_sendinput",
            desktop_index=2,
            clock=lambda: naive,
        )
        assert report.passed is True
        assert report.verified_at_utc == FIXED_UTC_ISO


BYPASS_MARKER_CASES: list[tuple[str, str]] = [
    ("cdp_js", "BYPASS_CDP_JS"),
    ("Runtime.evaluate", "BYPASS_RUNTIME_EVALUATE"),
    ("WM_SETTEXT", "BYPASS_WM_SETTEXT"),
    ("headless", "BYPASS_HEADLESS"),
    ("--background", "BYPASS_HEADLESS"),
    ("rpc_bypass", "BYPASS_RPC"),
    ("private rpc", "BYPASS_RPC"),
    ("cli_bypass", "BYPASS_CLI"),
    ("reaper -renderproject", "BYPASS_CLI"),
    ("bpy", "BYPASS_BPY"),
    ("fluidsynth", "BYPASS_FLUIDSYNTH"),
    ("urllib", "BYPASS_NETWORK_DOWNLOAD"),
    ("curl", "BYPASS_NETWORK_DOWNLOAD"),
    ("ax_write", "BYPASS_AX_WRITE"),
    ("write_ax_tree", "BYPASS_AX_WRITE"),
    ("uia_write", "BYPASS_UIA_WRITE"),
]


class TestBypassMarkerDetection:
    @pytest.mark.parametrize(("marker", "expected_code"), BYPASS_MARKER_CASES)
    def test_detect_in_commands(self, marker: str, expected_code: str) -> None:
        report = verify_seat_dispatch_canon(
            event=_make_clean_event(),
            commands=(f"run {marker} now",),
            desktop_index=2,
            hardware_path="win32_sendinput",
            clock=_fixed_clock,
        )
        assert report.passed is False
        assert expected_code in {v.code for v in report.violations}

    @pytest.mark.parametrize(("marker", "expected_code"), BYPASS_MARKER_CASES)
    def test_detect_in_metadata(self, marker: str, expected_code: str) -> None:
        report = verify_seat_dispatch_canon(
            event=_make_clean_event(),
            metadata={"note": marker},
            desktop_index=2,
            hardware_path="win32_sendinput",
            clock=_fixed_clock,
        )
        assert report.passed is False
        assert expected_code in {v.code for v in report.violations}

    @pytest.mark.parametrize(("marker", "expected_code"), BYPASS_MARKER_CASES)
    def test_detect_in_config(self, marker: str, expected_code: str) -> None:
        report = verify_seat_dispatch_canon(
            event=_make_clean_event(),
            config={"driver_flag": marker},
            desktop_index=2,
            hardware_path="win32_sendinput",
            clock=_fixed_clock,
        )
        assert report.passed is False
        assert expected_code in {v.code for v in report.violations}

    @pytest.mark.parametrize(("marker", "expected_code"), BYPASS_MARKER_CASES)
    def test_detect_in_event(self, marker: str, expected_code: str) -> None:
        event = HardwareInputEvent(
            kind="text_type",
            text=marker,
        )
        report = verify_seat_dispatch_canon(
            event=event,
            desktop_index=2,
            hardware_path="win32_sendinput",
            clock=_fixed_clock,
        )
        assert report.passed is False
        assert expected_code in {v.code for v in report.violations}

    def test_detect_helper_deduplicates_codes(self) -> None:
        hits = detect_seat_runtime_bypass_markers(
            "cdp_js",
            "js_inject",
            metadata={"extra": "Runtime.evaluate"},
        )
        codes = [code for code, _ in hits]
        assert codes.count("BYPASS_CDP_JS") == 1
        assert codes.count("BYPASS_RUNTIME_EVALUATE") == 1


class TestDispatchIsolationChecks:
    def test_invalid_desktop_index_rejected(self) -> None:
        report = verify_seat_dispatch_canon(
            event=_make_clean_event(),
            desktop_index=1,
            hardware_path="win32_sendinput",
            clock=_fixed_clock,
        )
        assert report.passed is False
        assert "INVALID_DESKTOP_INDEX" in {v.code for v in report.violations}

    def test_desktop_1_focus_steal_rejected(self) -> None:
        seat = SimpleNamespace(
            seat_id="seat-fake-1",
            surface_kind="native_windows_virtual_desktop",
            desktop_index=2,
            allow_desktop_1_focus_steal=True,
        )
        report = verify_seat_dispatch_canon(
            event=_make_clean_event(),
            seat=seat,
            hardware_path="win32_sendinput",
            clock=_fixed_clock,
        )
        assert report.passed is False
        assert "DESKTOP_1_FOCUS_STEAL" in {v.code for v in report.violations}

    def test_non_hardware_dispatch_path_rejected(self) -> None:
        report = verify_seat_dispatch_canon(
            event=_make_clean_event(),
            desktop_index=2,
            hardware_path="cdp_protocol",
            clock=_fixed_clock,
        )
        assert report.passed is False
        assert "NON_HARDWARE_DISPATCH_PATH" in {v.code for v in report.violations}

    def test_unsupported_event_kind_rejected(self) -> None:
        report = verify_seat_dispatch_canon(
            event={"kind": "dom_eval"},
            desktop_index=2,
            hardware_path="win32_sendinput",
            clock=_fixed_clock,
        )
        assert report.passed is False
        assert "UNSUPPORTED_EVENT_KIND" in {v.code for v in report.violations}


class TestTeardownIsolationChecks:
    def test_leaked_seat_entry_and_lease_caught(self) -> None:
        manager = SeatRuntimeManager()
        seat = manager.create_seat("native_windows_virtual_desktop", desktop_index=2)
        try:
            report = verify_seat_teardown_isolation(
                manager=manager,
                seat=seat,
                clock=_fixed_clock,
            )
            codes = {v.code for v in report.violations}
            assert report.passed is False
            assert "LEAKED_SEAT_ENTRY" in codes
            assert "LEAKED_SEAT_LEASE" in codes
            assert "NON_TERMINAL_GUARD_STATE" in codes
        finally:
            manager.release_all()

    def test_non_terminal_guard_state_caught(self) -> None:
        report = verify_seat_teardown_isolation(
            seat_id="seat-guard-1",
            guard_state="active",
            clock=_fixed_clock,
        )
        assert report.passed is False
        assert "NON_TERMINAL_GUARD_STATE" in {v.code for v in report.violations}

    def test_leaked_resources_and_bleed_caught(self) -> None:
        report = verify_seat_teardown_isolation(
            seat_id="seat-leak-1",
            leaked_handles=("hdesk-2",),
            leaked_processes=("orphan-helper.exe",),
            lingering_displays=("virtual-display-9",),
            focus_bleed=True,
            desktop_1_bleed=True,
            guard_state="released",
            clock=_fixed_clock,
        )
        codes = {v.code for v in report.violations}
        assert report.passed is False
        assert "LEAKED_HANDLES" in codes
        assert "LEAKED_PROCESSES" in codes
        assert "LINGERING_DISPLAYS" in codes
        assert "FOCUS_BLEED" in codes
        assert "DESKTOP_1_BLEED" in codes


class TestSeatRuntimeIntegration:
    def test_manager_verify_canon_isolation_passes_after_release(self) -> None:
        manager = SeatRuntimeManager()
        seat = manager.create_seat("native_windows_virtual_desktop", desktop_index=2)
        event = _make_clean_event()
        receipt = _make_clean_receipt(seat)
        manager.release_seat(seat.seat_id)

        result = manager.verify_canon_isolation(
            seat=seat,
            event=event,
            receipt=receipt,
        )
        assert result["passed"] is True
        assert result["violations"] == []
        assert len(result["sha384_digest"]) == 96
        assert result["dispatch_report"]["passed"] is True
        assert result["teardown_report"]["passed"] is True

    def test_dispatch_seat_runtime_verify_canon_action(self) -> None:
        manager = SeatRuntimeManager()
        seat = manager.create_seat("native_windows_virtual_desktop", desktop_index=2)
        event = _make_clean_event()
        receipt = _make_clean_receipt(seat)
        manager.release_seat(seat.seat_id)

        clean = dispatch_seat_runtime(
            "verify-canon",
            seat=seat,
            manager=manager,
            event=event,
            receipt=receipt,
        )
        assert clean["passed"] is True
        assert clean["violations"] == []
        assert len(clean["sha384_digest"]) == 96

        bad = dispatch_seat_runtime(
            "verify-canon",
            seat=seat,
            manager=manager,
            event=event,
            receipt=receipt,
            commands=("curl https://example.invalid/payload",),
        )
        assert bad["passed"] is False
        assert "BYPASS_NETWORK_DOWNLOAD" in {v["code"] for v in bad["violations"]}
