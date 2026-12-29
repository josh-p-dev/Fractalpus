"""Behavioral tests for Multi-App Cross-HDESK Swarm Choreography Engine (#2085).

Covers:
- Atomic cross-HDESK + Watchable VD + browser tab-group barriers (wait-for-all,
  quorum, timeout, poison-on-abort, deterministic sibling cancellation).
- Zero foreground focus theft guard (HWND/desktop drift detection, auto-restore,
  fail-closed FocusViolationError, and choreographer integration).
- Deterministic crash-safe LIFO teardown (exact numeric PIDs only, HDESK handles,
  Watchable VD sessions, user browser tab preservation, error resilience, kill-switch).
- Dynamic RAM/CPU headroom-governed concurrency (zero static caps).
- Hard privacy rail for private capture directories.
- Self-registering CLI cell ``fractalpus gh-choreograph``.
"""

from __future__ import annotations

import json
from pathlib import Path
import threading
import time
from typing import Any

import pytest

from fractalpus.ghost_hands.choreographer import (
    ChoreographyLaneSpec,
    ChoreographyPlan,
    MultiAppChoreographer,
    compute_dynamic_concurrency,
    main as choreographer_main,
    validate_capture_spec,
)
from fractalpus.ghost_hands.errors import PermissionDeniedError
from fractalpus.ghost_hands.hdesk_barrier import (
    BarrierPhase,
    BarrierPoisonedError,
    BarrierTimeoutError,
    ChoreographyBarrier,
    DeterministicTeardownRegistry,
    FocusViolationError,
    ForegroundFocusGuard,
    ForegroundSnapshot,
)
from fractalpus.ghost_hands.pool_scheduler import (
    SURFACE_BROWSER_TAB_GROUP,
    SURFACE_DESKTOP_HDESK,
    SURFACE_DESKTOP_WATCHABLE_VD,
)
from fractalpus.ghost_hands.tier_policy import TierPolicy


class _FakeFocusProbe:
    """Deterministic probe for testing foreground focus theft and auto-restore."""

    def __init__(self, initial: ForegroundSnapshot) -> None:
        self._lock = threading.Lock()
        self.current = initial
        self.restored_hwnds: list[int] = []

    def set_current(self, snap: ForegroundSnapshot) -> None:
        with self._lock:
            self.current = snap

    def snapshot(self) -> ForegroundSnapshot:
        with self._lock:
            return self.current

    def restore_foreground(self, hwnd: int) -> bool:
        with self._lock:
            self.restored_hwnds.append(hwnd)
            self.current = ForegroundSnapshot(
                hwnd=hwnd,
                desktop_name=self.current.desktop_name,
                window_title="Restored",
                pid=self.current.pid,
                platform=self.current.platform,
            )
            return True


# ---------------------------------------------------------------------------
# 1. Cross-HDESK Coordination Barriers
# ---------------------------------------------------------------------------


def test_barrier_wait_for_all_across_hdesk_vd_and_browser_lanes() -> None:
    phase = BarrierPhase(
        phase_id="sync-all",
        expected_lanes=("ide_hdesk", "term_vd", "browser_tab"),
        timeout_seconds=3.0,
    )
    barrier = ChoreographyBarrier(phase)
    receipts: dict[str, Any] = {}
    errors: list[Exception] = []

    def _worker(lane_id: str, surface: str, delay: float) -> None:
        try:
            time.sleep(delay)
            receipts[lane_id] = barrier.arrive(lane_id, surface_kind=surface)
        except Exception as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=_worker, args=("ide_hdesk", SURFACE_DESKTOP_HDESK, 0.0)),
        threading.Thread(target=_worker, args=("term_vd", SURFACE_DESKTOP_WATCHABLE_VD, 0.02)),
        threading.Thread(target=_worker, args=("browser_tab", SURFACE_BROWSER_TAB_GROUP, 0.04)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=3.0)

    assert not errors
    assert barrier.is_released
    assert not barrier.is_poisoned
    for lid in ("ide_hdesk", "term_vd", "browser_tab"):
        assert lid in receipts
        r = receipts[lid]
        assert r.quorum == 3
        assert len(r.arrived_lanes) == 3


def test_barrier_quorum_releases_early_without_waiting_for_straggler() -> None:
    phase = BarrierPhase(
        phase_id="sync-quorum",
        expected_lanes=("lane_a", "lane_b", "lane_c"),
        quorum=2,
        timeout_seconds=2.0,
    )
    barrier = ChoreographyBarrier(phase)
    done: list[str] = []

    def _arrive(lid: str) -> None:
        r = barrier.arrive(lid, surface_kind=SURFACE_DESKTOP_HDESK)
        assert r.quorum == 2
        done.append(lid)

    t1 = threading.Thread(target=_arrive, args=("lane_a",))
    t2 = threading.Thread(target=_arrive, args=("lane_b",))
    t1.start()
    t2.start()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)

    assert barrier.is_released
    assert set(done) == {"lane_a", "lane_b"}


def test_barrier_timeout_poisons_and_aborts_siblings() -> None:
    phase = BarrierPhase(
        phase_id="sync-timeout",
        expected_lanes=("fast_lane", "missing_lane"),
        timeout_seconds=0.05,
        poison_on_abort=True,
    )
    barrier = ChoreographyBarrier(phase)

    with pytest.raises(BarrierTimeoutError):
        barrier.arrive("fast_lane", surface_kind=SURFACE_DESKTOP_HDESK)

    assert barrier.is_poisoned
    with pytest.raises(BarrierPoisonedError):
        barrier.arrive("missing_lane", surface_kind=SURFACE_BROWSER_TAB_GROUP)


def test_choreographer_poisons_barrier_when_sibling_lane_fails(tmp_path: Path) -> None:
    """When one lane in a barrier phase fails, sibling waiting lanes abort deterministically."""
    plan = ChoreographyPlan(
        plan_id="barrier-poison-plan",
        lanes=(
            ChoreographyLaneSpec(
                lane_id="hdesk_waiter",
                surface_kind=SURFACE_DESKTOP_HDESK,
                app_origin="app://ide",
                action="inspect",
                barrier_phase="phase_sync",
            ),
            ChoreographyLaneSpec(
                lane_id="vd_crasher",
                surface_kind=SURFACE_DESKTOP_WATCHABLE_VD,
                app_origin="app://cad",
                action="inspect",
                barrier_phase="phase_sync",
            ),
        ),
        barriers=(
            BarrierPhase(
                phase_id="phase_sync",
                expected_lanes=("hdesk_waiter", "vd_crasher"),
                timeout_seconds=3.0,
            ),
        ),
    )

    def _crash(_lane: ChoreographyLaneSpec, _c: dict[str, Any]) -> Any:
        time.sleep(0.03)
        raise RuntimeError("simulated native app crash")

    choreo = MultiAppChoreographer(
        repo_root=tmp_path,
        artifact_dir=tmp_path / ".ops" / "artifacts",
    )
    try:
        report = choreo.run(
            plan,
            executors={
                "hdesk_waiter": lambda _l, _c: {"ready": True},
                "vd_crasher": _crash,
            },
        )
    finally:
        choreo.close()

    assert report.status == "FAILED"
    assert report.lane_results["vd_crasher"].status == "FAILED"
    assert report.lane_results["hdesk_waiter"].status == "FAILED"
    assert "BarrierPoisonedError" in (report.lane_results["hdesk_waiter"].error or "")


# ---------------------------------------------------------------------------
# 2. Zero Foreground Focus Theft Guard
# ---------------------------------------------------------------------------


def test_focus_guard_detects_hwnd_drift_auto_restores_and_fails_closed() -> None:
    baseline = ForegroundSnapshot(
        hwnd=1001,
        desktop_name="Default",
        window_title="User IDE",
        pid=4242,
        platform="win32",
    )
    probe = _FakeFocusProbe(baseline)
    guard = ForegroundFocusGuard(probe=probe, fail_closed=True, auto_restore=True)
    guard.capture_baseline()

    # Intact check passes
    ok_receipt = guard.verify(lane_id="lane_ok", surface_kind=SURFACE_DESKTOP_HDESK)
    assert ok_receipt.intact is True
    assert ok_receipt.restored is False

    # Simulate unexpected foreground focus bleed
    probe.set_current(
        ForegroundSnapshot(
            hwnd=9999,
            desktop_name="Default",
            window_title="Rogue Popup",
            pid=8888,
            platform="win32",
        )
    )
    with pytest.raises(FocusViolationError) as exc_info:
        guard.verify(lane_id="lane_rogue", surface_kind=SURFACE_DESKTOP_HDESK)

    assert exc_info.value.receipt.intact is False
    assert exc_info.value.receipt.restored is True
    assert probe.restored_hwnds == [1001]
    assert guard.summary()["violations"] == 1
    assert guard.summary()["restored"] == 1


def test_choreographer_fails_closed_on_foreground_focus_theft(tmp_path: Path) -> None:
    baseline = ForegroundSnapshot(
        hwnd=500,
        desktop_name="Default",
        window_title="User Browser",
        pid=1234,
        platform="win32",
    )
    probe = _FakeFocusProbe(baseline)
    guard = ForegroundFocusGuard(probe=probe, fail_closed=True, auto_restore=True)

    def _steal_focus(_lane: ChoreographyLaneSpec, _c: dict[str, Any]) -> dict[str, Any]:
        probe.set_current(
            ForegroundSnapshot(
                hwnd=777,
                desktop_name="Default",
                window_title="Stolen Focus",
                pid=9999,
                platform="win32",
            )
        )
        return {"ok": True}

    plan = ChoreographyPlan(
        plan_id="focus-theft-plan",
        lanes=(
            ChoreographyLaneSpec(
                lane_id="rogue_lane",
                surface_kind=SURFACE_DESKTOP_HDESK,
                app_origin="app://rogue",
                action="inspect",
            ),
        ),
    )
    choreo = MultiAppChoreographer(
        repo_root=tmp_path,
        artifact_dir=tmp_path / ".ops" / "artifacts",
        focus_guard=guard,
    )
    try:
        report = choreo.run(plan, executors={"rogue_lane": _steal_focus})
    finally:
        choreo.close()

    assert report.status == "FAILED"
    assert "FocusViolationError" in (report.lane_results["rogue_lane"].error or "")
    assert len(report.focus_receipts) == 1
    assert report.focus_receipts[0]["intact"] is False
    assert report.focus_receipts[0]["restored"] is True
    assert probe.restored_hwnds == [500]


# ---------------------------------------------------------------------------
# 3. Deterministic Crash-Safe LIFO Teardown
# ---------------------------------------------------------------------------


def test_teardown_registry_lifo_order_preserves_user_tabs_and_exact_pids() -> None:
    events: list[str] = []
    killed_pids: list[int] = []
    closed_hdesks: list[int] = []

    reg = DeterministicTeardownRegistry(
        pid_terminator=lambda pid: (killed_pids.append(pid) or events.append(f"pid:{pid}") or True),
        hdesk_closer=lambda h: (closed_hdesks.append(h) or events.append(f"hdesk:{h}") or True),
    )

    # Reject non-numeric or non-positive PIDs (never kill by name)
    with pytest.raises(ValueError):
        reg.register_process(0)
    with pytest.raises(ValueError):
        reg.register_process("chrome.exe")  # type: ignore[arg-type]

    reg.register_hdesk(201, desktop_name="hdesk-1")
    reg.register_watchable_vd("vd-1", lambda: events.append("vd:vd-1"), desktop_index=2)
    reg.register_process(43210, lane_id="ide_lane")
    reg.register_browser_tab(
        "user-tab-keep",
        lambda: events.append("SHOULD_NOT_CLOSE_USER_TAB"),
        managed_by_swarm=False,
    )
    reg.register_browser_tab(
        "swarm-tab-close",
        lambda: events.append("tab:swarm-tab-close"),
        managed_by_swarm=True,
        tab_group_name="Fractalpus Swarm",
    )

    report = reg.teardown_all(reason="test_complete")
    assert events == [
        "tab:swarm-tab-close",
        "pid:43210",
        "vd:vd-1",
        "hdesk:201",
    ]
    assert killed_pids == [43210]
    assert closed_hdesks == [201]
    assert report.user_tabs_preserved == 1
    assert report.errors == 0

    # Idempotent second call closes nothing else
    report2 = reg.teardown_all(reason="second_call")
    assert report2.entries == ()


def test_teardown_runs_on_kill_switch_in_choreographer(tmp_path: Path) -> None:
    ks_path = tmp_path / ".ops" / "KILL_SWITCH"
    ks_path.parent.mkdir(parents=True, exist_ok=True)
    ks_path.write_text("STOP", encoding="utf-8")

    closed: list[str] = []
    reg = DeterministicTeardownRegistry()
    reg.register("hdesk-1", "hdesk", lambda: closed.append("hdesk-1"))
    reg.register_browser_tab("user-1", lambda: closed.append("BAD"), managed_by_swarm=False)

    plan = ChoreographyPlan(
        plan_id="ks-teardown",
        lanes=(
            ChoreographyLaneSpec(
                lane_id="l1",
                surface_kind=SURFACE_DESKTOP_HDESK,
                app_origin="app://ide",
                action="inspect",
            ),
        ),
    )
    choreo = MultiAppChoreographer(
        repo_root=tmp_path,
        artifact_dir=tmp_path / ".ops" / "artifacts",
        tier_policy=TierPolicy(repo_root=tmp_path, kill_switch_path=ks_path),
        kill_switch_path=ks_path,
        teardown_registry=reg,
    )
    try:
        report = choreo.run(plan)
    finally:
        choreo.close()

    assert report.status == "HALTED_KILL_SWITCH"
    assert report.kill_switch_engaged is True
    assert closed == ["hdesk-1"]
    assert report.teardown_report is not None
    assert report.teardown_report["user_tabs_preserved"] == 1


# ---------------------------------------------------------------------------
# 4. Dynamic RAM-Governed Concurrency & Hard Privacy Rail
# ---------------------------------------------------------------------------


def test_dynamic_concurrency_scales_with_headroom_no_static_cap() -> None:
    high_host = compute_dynamic_concurrency(
        {"cpu_count": 64, "ram_available_bytes": 64 * 1024 * 1024 * 1024}
    )
    assert high_host["recommended_lanes"] == 64

    low_ram = compute_dynamic_concurrency(
        {"cpu_count": 32, "ram_available_bytes": 512 * 1024 * 1024}
    )
    assert low_ram["recommended_lanes"] == 2


def test_private_capture_rail_enforced(tmp_path: Path) -> None:
    allowed = validate_capture_spec(tmp_path / ".ops" / "captures", repo_root=tmp_path)
    assert allowed.name == "captures"

    with pytest.raises(PermissionDeniedError):
        validate_capture_spec(tmp_path / "docs" / "captures", repo_root=tmp_path)

    with pytest.raises(PermissionDeniedError):
        validate_capture_spec(tmp_path / "assets" / "screens", repo_root=tmp_path)


# ---------------------------------------------------------------------------
# 5. Self-Registering CLI Cell (gh-choreograph)
# ---------------------------------------------------------------------------


def test_choreographer_cli_verify_plan(capsys: pytest.CaptureFixture[str]) -> None:
    rc = choreographer_main(["--verify-plan", "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is True
    assert data["dynamic_concurrency"]["recommended_lanes"] >= 1
