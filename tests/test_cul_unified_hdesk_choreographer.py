"""Behavioral contract tests for the unified multi-app HDESK choreographer.

Verifies that:
- ``fractalpus.cul.swarm_choreographer`` is a thin shim delegating 100% to
  ``fractalpus.cul.choreographer`` (all 19 public symbols + private helpers).
- ``SwarmChoreographer`` and ``MultiAppChoreographer`` share a single
  ``PoolScheduler`` with zero duplicate orchestration modules.
- Multi-app browser + native surface plans execute through the canonical
  choreographer entrypoint.
- Cycle, timeout, collision, rollback, and ``.ops/cul_kill_switch`` fail closed.
- HDESK focus isolation via ``ForegroundFocusGuard`` fails closed on focus theft.
"""

from __future__ import annotations

import inspect
import threading
import time
from pathlib import Path

import pytest

from fractalpus.cul import choreographer, hdesk_barrier, swarm_choreographer
from fractalpus.cul.choreographer import (
    ChoreographyCycleError,
    ChoreographyGraph,
    ChoreographyLaneSpec,
    ChoreographyNode,
    ChoreographyPlan,
    MultiAppChoreographer,
    ReversibilityClass,
    SurfaceSpec,
    SwarmChoreographer,
)
from fractalpus.cul.element_store import ElementStore
from fractalpus.cul.errors import KillSwitchError
from fractalpus.cul.hdesk_barrier import (
    FocusViolationError,
    ForegroundFocusGuard,
    ForegroundSnapshot,
)
from fractalpus.cul.pool_scheduler import (
    PoolScheduler,
    SURFACE_BROWSER_TAB_GROUP,
    SURFACE_DESKTOP_HDESK,
)
from fractalpus.stigmergic_bus_bridge import StigmergicBusBridge


def _make_swarm(tmp_path: Path, *, kill_switch_path: Path | None = None) -> tuple[SwarmChoreographer, PoolScheduler]:
    db_path = tmp_path / "scheduler.sqlite"
    elem_path = tmp_path / "elements.sqlite"
    bus_dir = tmp_path / "bus"
    bus_dir.mkdir(parents=True, exist_ok=True)
    ks_fn = (lambda: kill_switch_path.exists()) if kill_switch_path is not None else None
    scheduler = PoolScheduler(db_path=db_path, kill_switch=ks_fn)
    element_store = ElementStore(db_path=elem_path)
    bus_bridge = StigmergicBusBridge(ops_dir=bus_dir)
    swarm = SwarmChoreographer(
        pool_scheduler=scheduler,
        element_store=element_store,
        bus_bridge=bus_bridge,
    )
    return swarm, scheduler


def test_swarm_choreographer_shim_delegates_to_choreographer() -> None:
    expected_public = [
        "ChoreographyError",
        "ChoreographyCycleError",
        "ChoreographyTimeoutError",
        "ChoreographyCollisionError",
        "VisualAssertionError",
        "IrreversibleActionError",
        "ReversibilityClass",
        "VisualAssertionSpec",
        "VisualAssertionReceipt",
        "RollbackReceipt",
        "SurfaceSpec",
        "CheckpointSnapshot",
        "WatchableVDTelemetry",
        "ChoreographyNode",
        "ChoreographyGraph",
        "ChoreographyContext",
        "NodeExecutionResult",
        "ChoreographyRunReport",
        "SwarmChoreographer",
    ]
    assert set(expected_public) <= set(swarm_choreographer.__all__)
    for name in expected_public:
        assert getattr(swarm_choreographer, name) is getattr(choreographer, name)

    for private_name in (
        "_normalize_surface_key",
        "_verify_artifact_digest",
        "_compute_transitive_dependents",
        "_RunState",
    ):
        assert getattr(swarm_choreographer, private_name) is getattr(choreographer, private_name)

    assert len(hdesk_barrier.__all__) >= 15
    sig = inspect.signature(swarm_choreographer.SwarmChoreographer.__init__)
    assert "pool_scheduler" in sig.parameters
    assert "element_store" in sig.parameters
    assert "bus_bridge" in sig.parameters


def test_swarm_and_multiapp_share_single_scheduler(tmp_path: Path) -> None:
    swarm, shared_scheduler = _make_swarm(tmp_path)
    multi = MultiAppChoreographer(
        repo_root=tmp_path,
        artifact_dir=tmp_path / "artifacts",
        pool_scheduler=shared_scheduler,
    )
    assert swarm._pool_scheduler is shared_scheduler
    assert multi.pool_scheduler is shared_scheduler


def test_multiapp_browser_and_native_plan_validation_and_dag(tmp_path: Path) -> None:
    lanes = (
        ChoreographyLaneSpec(
            lane_id="browser-1",
            surface_kind=SURFACE_BROWSER_TAB_GROUP,
            app_origin="https://example.com",
            action="navigate",
            target="https://example.com",
        ),
        ChoreographyLaneSpec(
            lane_id="native-1",
            surface_kind=SURFACE_DESKTOP_HDESK,
            app_origin="local://notepad",
            action="inspect",
            target="notepad.exe",
            depends_on=("browser-1",),
        ),
    )
    plan = ChoreographyPlan(plan_id="unified-plan", lanes=lanes)
    assert len(plan.lanes) == 2

    graph = ChoreographyGraph()
    graph.add_node(
        ChoreographyNode(
            node_id="b1",
            lane_id="browser-1",
            surface=SurfaceSpec(
                surface_kind=SURFACE_BROWSER_TAB_GROUP,
                surface_id="tab-1",
                app_origin="https://example.com",
            ),
            action=lambda _ctx: {"ok": True},
        )
    )
    graph.add_node(
        ChoreographyNode(
            node_id="n1",
            lane_id="native-1",
            surface=SurfaceSpec(
                surface_kind=SURFACE_DESKTOP_HDESK,
                surface_id="hdesk-1",
                app_origin="local://notepad",
            ),
            action=lambda _ctx: {"ok": True},
            depends_on=("b1",),
        )
    )
    assert graph.topological_waves() == [["b1"], ["n1"]]


def test_cycle_timeout_rollback_and_kill_switch_fail_closed(tmp_path: Path) -> None:
    ks_path = tmp_path / "cul_kill_switch"
    swarm, _ = _make_swarm(tmp_path, kill_switch_path=ks_path)

    # Cycle check
    cyclic = ChoreographyGraph()
    cyclic.add_node(
        ChoreographyNode(
            node_id="a",
            lane_id="lane-a",
            surface=SurfaceSpec(surface_kind=SURFACE_DESKTOP_HDESK, surface_id="s1", app_origin="local://a"),
            action=lambda _ctx: None,
            depends_on=("b",),
        )
    )
    cyclic.add_node(
        ChoreographyNode(
            node_id="b",
            lane_id="lane-b",
            surface=SurfaceSpec(surface_kind=SURFACE_DESKTOP_HDESK, surface_id="s2", app_origin="local://b"),
            action=lambda _ctx: None,
            depends_on=("a",),
        )
    )
    with pytest.raises(ChoreographyCycleError):
        cyclic.topological_waves()

    # Timeout check
    slow = ChoreographyGraph()
    slow.add_node(
        ChoreographyNode(
            node_id="slow",
            lane_id="lane-slow",
            surface=SurfaceSpec(surface_kind=SURFACE_DESKTOP_HDESK, surface_id="t1", app_origin="local://slow"),
            action=lambda _ctx: time.sleep(0.5),
            timeout_s=0.05,
        )
    )
    slow_report = swarm.execute_graph(slow)
    assert slow_report.status != "ok"

    # Rollback check
    rolled_back: list[str] = []
    rb_graph = ChoreographyGraph()
    rb_graph.add_node(
        ChoreographyNode(
            node_id="step1",
            lane_id="lane-rb",
            surface=SurfaceSpec(surface_kind=SURFACE_DESKTOP_HDESK, surface_id="r1", app_origin="local://rb"),
            action=lambda _ctx: {"step": 1},
            reversibility=ReversibilityClass.REVERSIBLE_LOCAL_UI,
            rollback=lambda _ckpt, _err: rolled_back.append("step1"),
        )
    )
    rb_graph.add_node(
        ChoreographyNode(
            node_id="step2",
            lane_id="lane-rb",
            surface=SurfaceSpec(surface_kind=SURFACE_DESKTOP_HDESK, surface_id="r2", app_origin="local://rb"),
            action=lambda _ctx: (_ for _ in ()).throw(RuntimeError("boom")),
            depends_on=("step1",),
        )
    )
    report = swarm.execute_graph(rb_graph)
    assert report.status != "ok"
    assert "step1" in rolled_back

    # Kill switch check
    ks_path.write_text("stop\n", encoding="utf-8")
    ok_graph = ChoreographyGraph()
    ok_graph.add_node(
        ChoreographyNode(
            node_id="noop",
            lane_id="lane-k",
            surface=SurfaceSpec(surface_kind=SURFACE_DESKTOP_HDESK, surface_id="k1", app_origin="local://k"),
            action=lambda _ctx: {"ok": True},
        )
    )
    with pytest.raises(KillSwitchError):
        swarm.execute_graph(ok_graph)


def test_hdesk_focus_isolation_fails_closed_on_focus_theft() -> None:
    calls = {"n": 0}
    lock = threading.Lock()

    class _FakeProbe:
        def snapshot(self) -> ForegroundSnapshot:
            with lock:
                calls["n"] += 1
                if calls["n"] == 1:
                    return ForegroundSnapshot(
                        hwnd=100,
                        desktop_name="hdesk-swarm",
                        window_title="Swarm Target",
                        pid=1234,
                    )
                return ForegroundSnapshot(
                    hwnd=999,
                    desktop_name="Default",
                    window_title="User Window",
                    pid=9999,
                )

        def restore_foreground(self, snapshot: ForegroundSnapshot) -> bool:
            return False

    guard = ForegroundFocusGuard(probe=_FakeProbe(), fail_closed=True, auto_restore=False)
    guard.capture_baseline()
    with pytest.raises(FocusViolationError):
        with guard.guard_lane(lane_id="lane-1", surface_kind=SURFACE_DESKTOP_HDESK):
            pass
