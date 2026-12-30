"""P42 tests for HDESK human-input yield preemption, 0px focus invariance, and Canon Law 1."""

from __future__ import annotations

import statistics

import pytest

from fractalpus.ghost_hands.desktop_matrix import (
    DesktopMatrix,
    DesktopTier,
    InputActionKind,
    InputActionSpec,
)
from fractalpus.ghost_hands.win_hdesk_studio_bridge import (
    CanonLaw1ViolationError,
    HumanTakeoverActiveError,
)
from fractalpus.ghost_hands.window_isolation_guard import (
    HUMAN_INPUT_YIELD_BUDGET_US,
    AtomicHumanInputYieldProbe,
    Desktop1Snapshot,
    DesktopLeakError,
    HumanInputYieldTelemetry,
    WindowIsolationGuard,
    WindowSnapshot,
    enforce_canon_law_1_hardened,
)

# ---------------------------------------------------------------------------
# 1. <= 14.2us Fast-Path Human-Input Yield Preemption
# ---------------------------------------------------------------------------


def test_atomic_probe_clear_vs_signaled() -> None:
    probe = AtomicHumanInputYieldProbe()
    assert not probe.is_human_input_active

    clear_tel = probe.check_yield_fast_path()
    assert isinstance(clear_tel, HumanInputYieldTelemetry)
    assert clear_tel.yield_triggered is False
    assert clear_tel.human_input_seq == 0
    assert clear_tel.budget_us == HUMAN_INPUT_YIELD_BUDGET_US

    seq = probe.signal_human_input(source="hardware_mouse")
    assert seq == 1
    assert probe.is_human_input_active is True

    sig_tel = probe.check_yield_fast_path()
    assert sig_tel.yield_triggered is True
    assert sig_tel.human_input_seq == 1
    assert sig_tel.source == "hardware_mouse"

    with pytest.raises(HumanTakeoverActiveError):
        probe.assert_no_human_input_yield(action="mouse_click")

    probe.clear_human_input()
    assert not probe.is_human_input_active
    cleared_tel = probe.check_yield_fast_path()
    assert cleared_tel.yield_triggered is False


def test_atomic_probe_input_tick_provider_triggers_yield() -> None:
    ticks = [100]

    def tick_provider() -> int | None:
        return ticks[0]

    probe = AtomicHumanInputYieldProbe(input_tick_provider=tick_provider)
    first = probe.check_yield_fast_path()
    assert first.yield_triggered is False

    ticks[0] = 105
    second = probe.check_yield_fast_path()
    assert second.yield_triggered is True
    assert second.last_input_tick_ms == 105


def test_atomic_probe_fast_path_latency_within_budget() -> None:
    probe = AtomicHumanInputYieldProbe()
    # Warm up to avoid cold-start noise on CI runners.
    for _ in range(50):
        probe.check_yield_fast_path()

    samples = [probe.check_yield_fast_path() for _ in range(200)]
    elapsed_values = [s.elapsed_us for s in samples]
    median_us = statistics.median(elapsed_values)
    assert median_us <= HUMAN_INPUT_YIELD_BUDGET_US
    assert any(s.within_budget for s in samples)


def test_window_isolation_guard_launch_raises_on_human_yield() -> None:
    probe = AtomicHumanInputYieldProbe()
    probe.signal_human_input(source="hardware_keyboard")

    with (
        WindowIsolationGuard(dry_run=True, human_input_probe=probe) as guard,
        pytest.raises(HumanTakeoverActiveError),
    ):
        guard.launch(["notepad.exe"])


def test_desktop_matrix_dispatch_input_preempts_on_human_yield() -> None:
    probe = AtomicHumanInputYieldProbe()
    probe.signal_human_input(source="hardware_mouse")
    matrix = DesktopMatrix(human_input_probe=probe)

    spec = InputActionSpec(
        action=InputActionKind.LEFT_CLICK,
        hwnd=1001,
        tier=DesktopTier.ISOLATED_HDESK,
        x=10,
        y=20,
    )
    receipt = matrix.dispatch_input(spec)
    assert receipt.ok is False
    assert receipt.dispatched is False
    assert receipt.preempted is True
    assert receipt.abstained is True

    with pytest.raises(HumanTakeoverActiveError):
        matrix.dispatch_input(spec, raise_on_human_yield=True)


def test_desktop_matrix_dispatch_input_batch_preempts_on_human_yield() -> None:
    probe = AtomicHumanInputYieldProbe()
    probe.signal_human_input(source="hardware_mouse")
    matrix = DesktopMatrix(human_input_probe=probe)

    spec = InputActionSpec(
        action=InputActionKind.LEFT_CLICK,
        hwnd=1001,
        tier=DesktopTier.ISOLATED_HDESK,
        x=10,
        y=20,
    )
    result = matrix.dispatch_input_batch([spec])
    assert result["preempted"] is True


# ---------------------------------------------------------------------------
# 2. Strict 0px Desktop-1 Focus-Steal Invariance
# ---------------------------------------------------------------------------


def test_concurrent_guards_hold_zero_px_invariance() -> None:
    clean_snap = Desktop1Snapshot(
        windows=(WindowSnapshot(hwnd=100, pid=10, title="User Editor", bounds=(0, 0, 800, 600)),),
        foreground_hwnd=100,
        foreground_pid=10,
    )

    with (
        WindowIsolationGuard(dry_run=True, name="hdesk_a", snapshot_fn=lambda: clean_snap) as g1,
        WindowIsolationGuard(dry_run=True, name="hdesk_b", snapshot_fn=lambda: clean_snap) as g2,
    ):
        for guard in (g1, g2):
            audit = guard.verify_zero_px_focus_invariance()
            assert audit.invariant_held is True
            assert audit.leaked_pixel_area == 0
            assert audit.foreground_stolen_by_pid is None


def test_leaked_window_bounds_triggers_desktop_leak_error() -> None:
    before = Desktop1Snapshot(
        windows=(WindowSnapshot(hwnd=100, pid=10, title="User Editor", bounds=(0, 0, 800, 600)),),
        foreground_hwnd=100,
        foreground_pid=10,
    )
    after = Desktop1Snapshot(
        windows=(
            WindowSnapshot(hwnd=100, pid=10, title="User Editor", bounds=(0, 0, 800, 600)),
            WindowSnapshot(hwnd=200, pid=777, title="Leaked Studio", bounds=(10, 10, 410, 310)),
        ),
        foreground_hwnd=100,
        foreground_pid=10,
    )
    matrix = DesktopMatrix()
    with pytest.raises(DesktopLeakError):
        matrix.verify_desktop1_focus_invariance(
            before,
            after,
            tracked_pids=[777],
            raise_on_violation=True,
        )
    assert matrix.last_focus_audit is not None
    assert matrix.last_focus_audit.invariant_held is False
    assert matrix.last_focus_audit.leaked_pixel_area == 120_000


def test_foreground_steal_triggers_desktop_leak_error() -> None:
    before = Desktop1Snapshot(
        windows=(WindowSnapshot(hwnd=100, pid=10, title="User Editor", bounds=(0, 0, 800, 600)),),
        foreground_hwnd=100,
        foreground_pid=10,
    )
    after = Desktop1Snapshot(
        windows=(WindowSnapshot(hwnd=100, pid=10, title="User Editor", bounds=(0, 0, 800, 600)),),
        foreground_hwnd=500,
        foreground_pid=888,
    )
    matrix = DesktopMatrix()
    with pytest.raises(DesktopLeakError):
        matrix.verify_desktop1_focus_invariance(
            before,
            after,
            tracked_pids=[888],
            raise_on_violation=True,
        )
    assert matrix.last_focus_audit is not None
    assert matrix.last_focus_audit.foreground_stolen_by_pid == 888


def test_desktop_matrix_verify_desktop1_focus_invariance_clean() -> None:
    snap = Desktop1Snapshot(
        windows=(WindowSnapshot(hwnd=100, pid=10, title="User Editor", bounds=(0, 0, 800, 600)),),
        foreground_hwnd=100,
        foreground_pid=10,
    )
    matrix = DesktopMatrix()
    audit = matrix.verify_desktop1_focus_invariance(snap, snap, tracked_pids=[999])
    assert audit.invariant_held is True
    assert audit.leaked_pixel_area == 0
    assert audit.foreground_stolen_by_pid is None


# ---------------------------------------------------------------------------
# 3. Canon Law 1 (Hybrid Read / Hardware Write) Enforcement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "action_kind",
    [
        "read_uia",
        "read_ax",
        "read_pixels",
        "hardware_input",
        "mouse_click",
        "keyboard_input",
        "process_launch",
    ],
)
def test_canon_law_1_permits_read_and_hardware_actions(action_kind: str) -> None:
    matrix = DesktopMatrix()
    verdict_fn = enforce_canon_law_1_hardened("benign_action", action_kind=action_kind)
    verdict_mx = matrix.validate_canon_law_1("benign_action", action_kind=action_kind)
    assert verdict_fn.allowed is True
    assert verdict_mx.allowed is True


_BANNED_BYPASSES = [
    "WM_SETTEXT",
    "Runtime.evaluate",
    "blender --background --python script.py",
    "import bpy",
    "fluidsynth -ni font.sf2 song.mid",
    "reaper -renderproject proj.rpp",
    "curl https://example.com/file.bin",
    'urllib.request.urlopen("https://example.com")',
    "private_rpc",
    "osc_bypass",
    "xmlrpc.client",
]


@pytest.mark.parametrize("payload", _BANNED_BYPASSES)
def test_canon_law_1_blocks_banned_bypasses_all_entrypoints(payload: str) -> None:
    with pytest.raises(CanonLaw1ViolationError):
        enforce_canon_law_1_hardened(payload, action_kind="hardware_input", surface="desktop")

    with (
        WindowIsolationGuard(dry_run=True) as guard,
        pytest.raises(CanonLaw1ViolationError),
    ):
        guard.launch(payload)

    matrix = DesktopMatrix()
    spec = InputActionSpec(
        action=InputActionKind.TYPE_UNICODE,
        hwnd=1001,
        tier=DesktopTier.ISOLATED_HDESK,
        text=payload,
    )
    with pytest.raises(CanonLaw1ViolationError):
        matrix.dispatch_input(spec)
