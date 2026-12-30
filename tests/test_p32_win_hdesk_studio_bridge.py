"""Behavioral tests for the Windows HDESK Studio Bridge and WindowIsolationGuard integration."""

from __future__ import annotations

import statistics

import pytest

from fractalpus.ghost_hands.errors import CulError
from fractalpus.ghost_hands.win_hdesk_studio_bridge import (
    ACTIVE_SCAR_ID,
    HUMAN_YIELD_BUDGET_US,
    IS_WINDOWS,
    CanonLaw1ViolationError,
    FocusStealAuditResult,
    FocusStealViolationError,
    HumanTakeoverActiveError,
    HumanYieldEvent,
    HumanYieldPreemptionGate,
    StudioBridgeError,
    StudioBridgeReceipt,
    WinHdeskLease,
    WinHdeskStudioBridge,
    enforce_canon_law_1,
    verify_zero_px_desktop1_invariance,
)
from fractalpus.ghost_hands.window_isolation_guard import (
    Desktop1Snapshot,
    WindowIsolationGuard,
    WindowSnapshot,
)

# ---------------------------------------------------------------------------
# Exception hierarchy & constants
# ---------------------------------------------------------------------------


def test_studio_bridge_exception_hierarchy() -> None:
    assert issubclass(StudioBridgeError, CulError)
    assert issubclass(CanonLaw1ViolationError, StudioBridgeError)
    assert issubclass(HumanTakeoverActiveError, StudioBridgeError)
    assert issubclass(FocusStealViolationError, StudioBridgeError)


# ---------------------------------------------------------------------------
# 1. Lease lifecycle (dry-run portable degradation & live Windows HDESK)
# ---------------------------------------------------------------------------


def test_lease_lifecycle_dry_run_portable_degradation() -> None:
    bridge = WinHdeskStudioBridge(hdesk_name="fp_test_dry_run", dry_run=True)
    lease = bridge.acquire_lease()

    assert isinstance(lease, WinHdeskLease)
    assert lease.hdesk_name == "fp_test_dry_run"
    assert lease.portable_degraded is True
    assert lease.native_hdesk_active is False
    assert lease.active is True
    assert lease.closed_ns is None

    receipt = bridge.close()

    assert isinstance(receipt, StudioBridgeReceipt)
    assert receipt.lease_id == lease.lease_id
    assert receipt.hdesk_name == "fp_test_dry_run"
    assert receipt.portable_degraded is True
    assert receipt.native_hdesk_active is False
    assert receipt.cleaned_up is True
    assert lease.active is False
    assert lease.closed_ns is not None


def test_lease_lifecycle_context_manager_dry_run() -> None:
    with WinHdeskStudioBridge(dry_run=True) as bridge:
        verdict = bridge.validate_action(
            ["notepad.exe"], action_kind="process_launch", surface="desktop"
        )
        assert verdict.allowed is True

    receipt = bridge.close()
    assert receipt.cleaned_up is True
    assert receipt.canon_law_1_checks >= 1


@pytest.mark.skipif(not IS_WINDOWS, reason="Live Win32 HDESK requires Windows")
def test_lease_lifecycle_live_windows_hdesk() -> None:
    bridge = WinHdeskStudioBridge(dry_run=False)
    lease = bridge.acquire_lease()
    try:
        assert isinstance(lease, WinHdeskLease)
        assert lease.native_hdesk_active is True
        assert lease.portable_degraded is False
        assert lease.hdesk_handle != 0
        assert lease.active is True
    finally:
        receipt = bridge.close()

    assert isinstance(receipt, StudioBridgeReceipt)
    assert receipt.native_hdesk_active is True
    assert receipt.portable_degraded is False
    assert receipt.cleaned_up is True
    assert lease.active is False
    assert lease.closed_ns is not None


# ---------------------------------------------------------------------------
# 2. 0px Desktop-1 focus-steal invariance
# ---------------------------------------------------------------------------


def test_zero_px_desktop1_invariance_clean() -> None:
    before = Desktop1Snapshot(
        windows=(WindowSnapshot(hwnd=101, pid=10, title="IDE"),),
        foreground_hwnd=101,
        foreground_pid=10,
    )
    after = Desktop1Snapshot(
        windows=(
            WindowSnapshot(hwnd=101, pid=10, title="IDE"),
            WindowSnapshot(hwnd=102, pid=20, title="Background Tool"),
        ),
        foreground_hwnd=101,
        foreground_pid=10,
    )

    result = verify_zero_px_desktop1_invariance(before, after, tracked_pids={999})

    assert isinstance(result, FocusStealAuditResult)
    assert result.invariant_held is True
    assert result.leaked_pixel_area == 0
    assert result.leaked_hwnds == ()
    assert result.foreground_stolen_by_pid is None


def test_zero_px_desktop1_invariance_leaked_window_by_tracked_pid() -> None:
    before = Desktop1Snapshot(
        windows=(WindowSnapshot(hwnd=101, pid=10, title="IDE"),),
        foreground_hwnd=101,
        foreground_pid=10,
    )
    after = Desktop1Snapshot(
        windows=(
            WindowSnapshot(hwnd=101, pid=10, title="IDE"),
            WindowSnapshot(hwnd=303, pid=999, title="Leaked Studio Popup"),
        ),
        foreground_hwnd=101,
        foreground_pid=10,
    )

    result = verify_zero_px_desktop1_invariance(before, after, tracked_pids={999})

    assert result.invariant_held is False
    assert result.leaked_pixel_area > 0
    assert 303 in result.leaked_hwnds
    assert result.foreground_stolen_by_pid is None


def test_zero_px_desktop1_invariance_foreground_focus_steal() -> None:
    before = Desktop1Snapshot(
        windows=(WindowSnapshot(hwnd=101, pid=10, title="IDE"),),
        foreground_hwnd=101,
        foreground_pid=10,
    )
    after = Desktop1Snapshot(
        windows=(WindowSnapshot(hwnd=101, pid=10, title="IDE"),),
        foreground_hwnd=505,
        foreground_pid=777,
    )

    result = verify_zero_px_desktop1_invariance(before, after, tracked_pids={777})

    assert result.invariant_held is False
    assert result.foreground_changed is True
    assert result.foreground_stolen_by_pid == 777
    assert result.foreground_stolen_hwnd == 505


# ---------------------------------------------------------------------------
# 3. <= 14.2us Human-input yield preemption gate ([scar-2e3d776bb389])
# ---------------------------------------------------------------------------


def test_human_yield_preemption_gate_blocks_until_released() -> None:
    assert HUMAN_YIELD_BUDGET_US == 14.2
    assert ACTIVE_SCAR_ID == "scar-2e3d776bb389"

    gate = HumanYieldPreemptionGate()
    assert gate.is_human_takeover_active is False
    assert gate.is_worker_paused is False

    # Worker may act before any human hardware input.
    gate.assert_worker_may_act(action="mouse_click")

    event = gate.on_human_hardware_input(source="mouse_move")
    assert isinstance(event, HumanYieldEvent)
    assert event.detected is True
    assert event.yielded is True
    assert event.latency_us >= 0.0
    assert event.scar_id == "scar-2e3d776bb389"
    assert gate.is_human_takeover_active is True
    assert gate.is_worker_paused is True

    # Worker must never overwrite human takeover while active.
    with pytest.raises(HumanTakeoverActiveError):
        gate.assert_worker_may_act(action="keyboard_input")

    gate.release_human_takeover()
    assert gate.is_human_takeover_active is False
    assert gate.is_worker_paused is False
    gate.assert_worker_may_act(action="keyboard_input")


def test_human_yield_preemption_gate_median_latency_within_budget() -> None:
    gate = HumanYieldPreemptionGate()
    # Warm-up pass
    gate.on_human_hardware_input()
    gate.release_human_takeover()

    latencies: list[float] = []
    for _ in range(25):
        event = gate.on_human_hardware_input(source="keyboard_input")
        latencies.append(event.latency_us)
        gate.release_human_takeover()

    median_us = statistics.median(latencies)
    assert median_us <= HUMAN_YIELD_BUDGET_US


# ---------------------------------------------------------------------------
# 4. Canon Law 1 enforcement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("command_or_action", "action_kind", "surface"),
    [
        ("inspect_tree", "read_uia", "desktop"),
        ("inspect_ax_node", "read_ax", "desktop"),
        ("capture_region", "read_pixels", "desktop"),
        ("click 420 310", "hardware_input", "desktop"),
        (["notepad.exe", "notes.txt"], "process_launch", "desktop"),
    ],
)
def test_canon_law_1_permits_readonly_perception_and_hardware_actions(
    command_or_action: list[str] | str,
    action_kind: str,
    surface: str,
) -> None:
    verdict = enforce_canon_law_1(
        command_or_action, action_kind=action_kind, surface=surface
    )
    assert verdict.allowed is True
    assert verdict.violated_rule is None


@pytest.mark.parametrize(
    "banned_command",
    [
        "SendMessageW(hwnd, WM_SETTEXT, 0, 'hello')",
        ["blender", "--background", "--python", "render.py"],
        "python -c 'import bpy; bpy.ops.render.render()'",
        ["fluidsynth", "-ni", "soundfont.sf2", "song.mid"],
        ["reaper", "-renderproject", "mix.rpp"],
        "cdp.send('Runtime.evaluate', expression='document.querySelector(\"button\").click()')",
        "python -c 'import urllib.request; urllib.request.urlopen(\"http://localhost/click\")'",
        "curl -X POST http://localhost:8080/api/click",
        "python -c 'import tkinter; root = tkinter.Tk()'",
        "root = Tk()",
    ],
)
def test_canon_law_1_rejects_banned_bypasses(
    banned_command: list[str] | str,
) -> None:
    with pytest.raises(CanonLaw1ViolationError):
        enforce_canon_law_1(
            banned_command, action_kind="process_launch", surface="desktop"
        )


# ---------------------------------------------------------------------------
# 5. Real WindowIsolationGuard runtime integration
# ---------------------------------------------------------------------------


def test_window_isolation_guard_runtime_bridge_integration() -> None:
    with WindowIsolationGuard(dry_run=True, fail_on_leak=False) as guard:
        # Lease acquired on __enter__
        assert guard.studio_bridge is not None
        assert guard.yield_gate is guard.studio_bridge.yield_gate

        # Canon Law 1 enforced on launch(...)
        with pytest.raises(CanonLaw1ViolationError):
            guard.launch(["blender", "--background", "--python", "headless.py"])

        # Human takeover preemption enforced on launch(...)
        guard.yield_gate.on_human_hardware_input(source="mouse_click")
        with pytest.raises(HumanTakeoverActiveError):
            guard.launch(["notepad.exe"])
        guard.yield_gate.release_human_takeover()

        # check_leaks() populates guard.last_focus_audit
        report = guard.check_leaks()
        assert report.has_leak is False
        assert isinstance(guard.last_focus_audit, FocusStealAuditResult)
        assert guard.last_focus_audit.invariant_held is True
        assert guard.last_focus_audit.leaked_pixel_area == 0

    # __exit__ populates guard.last_bridge_receipt with cleaned_up=True
    assert isinstance(guard.last_bridge_receipt, StudioBridgeReceipt)
    assert guard.last_bridge_receipt.cleaned_up is True
    assert guard.last_bridge_receipt.portable_degraded is True
