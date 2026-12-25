"""Deterministic test suite for Wave 7 multi-app swarm choreography."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

from fractalpus.budget.ledger import BudgetLedger
from fractalpus.cul.element_store import (
    DEFAULT_DRIFT_HALF_LIFE_SEC,
    ElementStore,
    compute_drift_decayed_confidence,
    compute_semantic_fingerprint,
)
from fractalpus.cul.errors import (
    BudgetExhaustedError,
    CulError,
    KillSwitchError,
    PermissionDeniedError,
)
from fractalpus.cul.pool_scheduler import (
    DEFAULT_TIER3_ESTIMATED_COST_USD,
    JEV_INPUT_USD_PER_MILLION_TOKENS,
    JEV_MEASURED_TEXT_P50_MS,
    JEV_MEASURED_VISION_P50_MS,
    JEV_MEASURED_VISION_P95_MS,
    JEV_MODEL_NAME,
    JEV_OUTPUT_USD_PER_MILLION_TOKENS,
    JEV_PRICING_TIER,
    SURFACE_BROWSER_TAB_GROUP,
    SURFACE_DESKTOP_HDESK,
    SURFACE_DESKTOP_WATCHABLE_VD,
    PoolScheduler,
    estimate_jev_cost_usd,
    probe_live_host_headroom,
)
from fractalpus.cul.swarm_choreographer import (
    CheckpointSnapshot,
    ChoreographyContext,
    ChoreographyCycleError,
    ChoreographyGraph,
    ChoreographyNode,
    IrreversibleActionError,
    ReversibilityClass,
    SurfaceSpec,
    SwarmChoreographer,
)
from fractalpus.pheromones import LeakageError
from fractalpus.stigmergic_bus_bridge import (
    ChoreographyWakeEvent,
    StigmergicBusBridge,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _synth_secret() -> str:
    return "sk-" + "proj-abc1234567890xyz987654321"


def _synth_local_path() -> str:
    return "C:" + "\\Users\\" + "alice_demo\\secret.txt"


def _canonical_sha256(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _wait_until(predicate: Any, timeout_s: float = 5.0, step_s: float = 0.002) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step_s)
    return bool(predicate())


@pytest.fixture()
def scheduler(tmp_path: Path) -> PoolScheduler:
    sched = PoolScheduler(
        tmp_path / "pool.db",
        desktop_hdesk_slots=16,
        desktop_watchable_vd_slots=8,
        browser_tab_group_slots=32,
        clipboard_slots=1,
    )
    try:
        yield sched
    finally:
        sched.close()


@pytest.fixture()
def element_store(tmp_path: Path) -> ElementStore:
    store = ElementStore(tmp_path / "elements.db")
    try:
        yield store
    finally:
        store.close()


@pytest.fixture()
def bus_bridge(tmp_path: Path) -> StigmergicBusBridge:
    return StigmergicBusBridge(
        tmp_path / ".ops",
        repo_id="w7_choreo_test",
        use_jev=False,
        telemetry_path=tmp_path / ".ops" / "telemetry.jsonl",
    )


# ---------------------------------------------------------------------------
# Section 1: 16-Slot Concurrent Heterogeneous Stress Test
# ---------------------------------------------------------------------------


def test_16_slot_heterogeneous_barrier_and_clipboard_guard_stress(
    tmp_path: Path,
    element_store: ElementStore,
    bus_bridge: StigmergicBusBridge,
) -> None:
    sched = PoolScheduler(
        tmp_path / "pool_16.db",
        desktop_hdesk_slots=8,
        browser_tab_group_slots=8,
        clipboard_slots=1,
    )
    try:
        choreographer = SwarmChoreographer(
            sched,
            element_store,
            bus_bridge,
            max_workers=16,
        )
        barrier = threading.Barrier(16)
        clip_lock = threading.Lock()
        active_clip = 0
        max_clip = 0
        clip_acquires = 0

        def _make_action(idx: int) -> Any:
            def _action(ctx: ChoreographyContext) -> dict[str, Any]:
                nonlocal active_clip, max_clip, clip_acquires
                barrier.wait(timeout=10.0)
                with ctx.clipboard_guard(ttl_sec=5.0, wait_timeout_sec=10.0):
                    with clip_lock:
                        active_clip += 1
                        clip_acquires += 1
                        if active_clip > max_clip:
                            max_clip = active_clip
                    try:
                        time.sleep(0.005)
                    finally:
                        with clip_lock:
                            active_clip -= 1
                return {"idx": idx, "lane": ctx.lane_id}

            return _action

        graph = ChoreographyGraph()
        for i in range(8):
            graph.add_node(
                ChoreographyNode(
                    node_id=f"desk_{i}",
                    lane_id=f"lane_desk_{i}",
                    surface=SurfaceSpec(
                        surface_kind=SURFACE_DESKTOP_HDESK,
                        surface_id=f"hdesk://desktop-{i}",
                        app_origin=f"app://desk-{i}.example.test",
                        needs_clipboard=False,
                    ),
                    action=_make_action(i),
                    timeout_s=15.0,
                )
            )
            graph.add_node(
                ChoreographyNode(
                    node_id=f"browser_{i}",
                    lane_id=f"lane_browser_{i}",
                    surface=SurfaceSpec(
                        surface_kind=SURFACE_BROWSER_TAB_GROUP,
                        surface_id=f"tab_group://group-{i}/tab-0",
                        app_origin=f"https://tab-{i}.example.test",
                        tab_group_id=f"group-{i}",
                        needs_clipboard=False,
                    ),
                    action=_make_action(8 + i),
                    timeout_s=15.0,
                )
            )

        report = choreographer.execute_graph(graph, run_id="run-16-slot-stress")
        assert report.status == "COMMITTED"
        assert len(report.node_results) == len(graph.nodes)
        assert all(res.status == "COMPLETED" for res in report.node_results.values())
        assert report.peak_concurrent_slots >= 16
        assert report.peak_concurrent_desktops >= 8
        assert report.peak_concurrent_browser_groups >= 8
        assert report.focus_collision_count == 0
        assert report.clipboard_collision_count == 0
        assert max_clip == 1
        assert clip_acquires == 16
        assert report.honesty_label == "unit_verified"

        stats = sched.stats()
        assert all(count == 0 for count in stats["surface_in_use"].values())
        assert stats["clipboard_in_use"] == 0
    finally:
        sched.close()


def test_scheduler_managed_needs_clipboard_exclusivity(
    scheduler: PoolScheduler,
    element_store: ElementStore,
    bus_bridge: StigmergicBusBridge,
) -> None:
    choreographer = SwarmChoreographer(
        scheduler,
        element_store,
        bus_bridge,
        max_workers=6,
    )
    clip_lock = threading.Lock()
    active_clip = 0
    max_clip = 0
    completed = 0

    def _action(_ctx: ChoreographyContext) -> dict[str, Any]:
        nonlocal active_clip, max_clip, completed
        with clip_lock:
            active_clip += 1
            if active_clip > max_clip:
                max_clip = active_clip
        try:
            time.sleep(0.01)
        finally:
            with clip_lock:
                active_clip -= 1
                completed += 1
        return {"ok": True}

    graph = ChoreographyGraph()
    for i in range(6):
        is_desktop = i % 2 == 0
        graph.add_node(
            ChoreographyNode(
                node_id=f"clip_node_{i}",
                lane_id=f"clip_lane_{i}",
                surface=SurfaceSpec(
                    surface_kind=(
                        SURFACE_DESKTOP_HDESK
                        if is_desktop
                        else SURFACE_BROWSER_TAB_GROUP
                    ),
                    surface_id=(
                        f"hdesk://clip-desktop-{i}"
                        if is_desktop
                        else f"tab_group://clip-group-{i}/tab-0"
                    ),
                    app_origin=f"https://clip-{i}.example.test",
                    needs_clipboard=True,
                ),
                action=_action,
                timeout_s=10.0,
            )
        )

    report = choreographer.execute_graph(graph, run_id="run-clip-managed")
    assert report.status == "COMMITTED"
    assert completed == 6
    assert max_clip == 1
    assert report.clipboard_collision_count == 0
    assert report.focus_collision_count == 0
    stats = scheduler.stats()
    assert stats["clipboard_in_use"] == 0
    assert stats["clipboard_leases_issued"] == 6
    assert all(count == 0 for count in stats["surface_in_use"].values())


# ---------------------------------------------------------------------------
# Section 2: PoolScheduler Multi-Surface Leasing & Invariants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_slots", [0, 2, -1, True])
def test_clipboard_slots_must_be_strictly_one(tmp_path: Path, bad_slots: Any) -> None:
    with pytest.raises(ValueError, match="clipboard_slots must be strictly 1"):
        PoolScheduler(tmp_path / "bad_pool.db", clipboard_slots=bad_slots)


def test_allow_foreground_steal_fails_closed(scheduler: PoolScheduler) -> None:
    before = scheduler.stats()["focus_collision_rejections"]
    with pytest.raises(PermissionDeniedError) as exc_info:
        scheduler.acquire_surface_lease(
            "worker-steal",
            "app://steal.example.test",
            SURFACE_DESKTOP_HDESK,
            "hdesk://desktop-steal",
            allow_foreground_steal=True,
        )
    assert exc_info.value.code == "FOCUS_COLLISION_FORBIDDEN"
    assert scheduler.stats()["focus_collision_rejections"] == before + 1


def test_same_surface_id_exclusivity_and_hdesk_normalization(
    scheduler: PoolScheduler,
) -> None:
    lease1 = scheduler.acquire_surface_lease(
        "worker-1",
        "app://ide.example.test",
        SURFACE_DESKTOP_HDESK,
        "hdesk://Desktop-1",
        lease_ttl_sec=5.0,
    )
    try:
        before_timeouts = scheduler.stats()["surface_contention_timeouts"]
        with pytest.raises(CulError) as exc_info:
            scheduler.acquire_surface_lease(
                "worker-2",
                "app://ide.example.test",
                SURFACE_DESKTOP_HDESK,
                "desktop-1",
                wait_timeout_sec=0.05,
            )
        assert exc_info.value.code == "SURFACE_SLOT_CONTENTION"
        assert scheduler.stats()["surface_contention_timeouts"] == before_timeouts + 1

        acquired_holder: list[Any] = []
        errors: list[BaseException] = []
        released_flag = threading.Event()
        waiter_started = threading.Event()

        def _contender() -> None:
            waiter_started.set()
            try:
                l2 = scheduler.acquire_surface_lease(
                    "worker-3",
                    "app://ide.example.test",
                    SURFACE_DESKTOP_HDESK,
                    "desktop-1",
                    wait_timeout_sec=3.0,
                )
                assert released_flag.is_set()
                acquired_holder.append(l2)
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=_contender)
        thread.start()
        assert waiter_started.wait(timeout=2.0)
        assert _wait_until(
            lambda: len(scheduler._surface_key_waiters.get("desktop-1", ())) == 1
        )
        released_flag.set()
        assert scheduler.release_surface_lease(lease1) is True
        thread.join(timeout=3.0)
        assert not errors
        assert len(acquired_holder) == 1
        lease2 = acquired_holder[0]
        try:
            assert lease2.fencing_token > lease1.fencing_token
        finally:
            scheduler.release_surface_lease(lease2)
    finally:
        scheduler.release_surface_lease(lease1)


def test_zero_starvation_fifo_fair_queueing_surface_and_clipboard(
    tmp_path: Path,
) -> None:
    sched = PoolScheduler(
        tmp_path / "fifo_pool.db",
        desktop_hdesk_slots=1,
        clipboard_slots=1,
    )
    try:
        # Part A: surface FIFO order
        surface_order: list[str] = []
        surface_order_lock = threading.Lock()
        surface_errors: list[BaseException] = []
        holder = sched.acquire_surface_lease(
            "holder",
            "app://fifo.example.test",
            SURFACE_DESKTOP_HDESK,
            "hdesk://fifo-1",
            lease_ttl_sec=10.0,
        )
        threads: list[threading.Thread] = []

        def _surface_worker(name: str) -> None:
            try:
                lease = sched.acquire_surface_lease(
                    name,
                    "app://fifo.example.test",
                    SURFACE_DESKTOP_HDESK,
                    "hdesk://fifo-1",
                    wait_timeout_sec=5.0,
                )
                try:
                    with surface_order_lock:
                        surface_order.append(name)
                finally:
                    sched.release_surface_lease(lease)
            except BaseException as exc:
                surface_errors.append(exc)

        for idx in range(4):
            wname = f"w{idx}"
            t = threading.Thread(target=_surface_worker, args=(wname,))
            t.start()
            threads.append(t)
            assert _wait_until(
                lambda expected=idx + 1: len(
                    sched._surface_key_waiters.get("fifo-1", ())
                )
                == expected
            )

        assert sched.release_surface_lease(holder) is True
        for t in threads:
            t.join(timeout=5.0)
            assert not t.is_alive()
        assert not surface_errors
        assert surface_order == ["w0", "w1", "w2", "w3"]

        # Part B: clipboard FIFO order
        clip_order: list[str] = []
        clip_order_lock = threading.Lock()
        clip_errors: list[BaseException] = []
        clip_holder = sched.acquire_clipboard_lease(
            "clip-holder",
            "hdesk://fifo-1",
            lease_ttl_sec=10.0,
        )
        clip_threads: list[threading.Thread] = []

        def _clip_worker(name: str) -> None:
            try:
                lease = sched.acquire_clipboard_lease(
                    name,
                    "hdesk://fifo-1",
                    wait_timeout_sec=5.0,
                )
                try:
                    with clip_order_lock:
                        clip_order.append(name)
                finally:
                    sched.release_clipboard_lease(lease)
            except BaseException as exc:
                clip_errors.append(exc)

        for idx in range(4):
            cname = f"c{idx}"
            t = threading.Thread(target=_clip_worker, args=(cname,))
            t.start()
            clip_threads.append(t)
            assert _wait_until(
                lambda expected=idx + 1: len(sched._clipboard_waiters) == expected
            )

        assert sched.release_clipboard_lease(clip_holder) is True
        for t in clip_threads:
            t.join(timeout=5.0)
            assert not t.is_alive()
        assert not clip_errors
        assert clip_order == ["c0", "c1", "c2", "c3"]
    finally:
        sched.close()


def test_stale_fencing_token_rejected_and_validate_surface_lease(
    scheduler: PoolScheduler,
) -> None:
    l1 = scheduler.acquire_surface_lease(
        "worker-1",
        "app://fence.example.test",
        SURFACE_DESKTOP_HDESK,
        "hdesk://fence-1",
        lease_ttl_sec=5.0,
    )
    assert scheduler.validate_surface_lease(l1) is True
    assert scheduler.release_surface_lease(l1) is True
    assert scheduler.validate_surface_lease(l1) is False

    l2 = scheduler.acquire_surface_lease(
        "worker-2",
        "app://fence.example.test",
        SURFACE_DESKTOP_HDESK,
        "hdesk://fence-1",
        lease_ttl_sec=5.0,
    )
    try:
        assert l2.fencing_token > l1.fencing_token
        assert scheduler.release_surface_lease(l1) is False
        forged_surface = type(l2)(
            lease_id=l2.lease_id,
            worker_id=l2.worker_id,
            app_origin=l2.app_origin,
            surface_kind=l2.surface_kind,
            surface_id=l2.surface_id,
            fencing_token=l2.fencing_token - 1,
            acquired_at=l2.acquired_at,
            expires_at=l2.expires_at,
            focus_isolated=l2.focus_isolated,
        )
        assert scheduler.release_surface_lease(forged_surface) is False
        assert scheduler.validate_surface_lease(forged_surface) is False
        assert scheduler.validate_surface_lease(l2) is True
    finally:
        assert scheduler.release_surface_lease(l2) is True

    c1 = scheduler.acquire_clipboard_lease("worker-1", "hdesk://fence-1")
    assert scheduler.release_clipboard_lease(c1) is True
    c2 = scheduler.acquire_clipboard_lease("worker-2", "hdesk://fence-1")
    try:
        assert c2.fencing_token > c1.fencing_token
        assert scheduler.release_clipboard_lease(c1) is False
        forged_clip = type(c2)(
            lease_id=c2.lease_id,
            worker_id=c2.worker_id,
            surface_id=c2.surface_id,
            fencing_token=c2.fencing_token - 1,
            acquired_at=c2.acquired_at,
            expires_at=c2.expires_at,
        )
        assert scheduler.release_clipboard_lease(forged_clip) is False
    finally:
        assert scheduler.release_clipboard_lease(c2) is True


def test_ttl_expiry_auto_reclamation_surface_and_clipboard(
    scheduler: PoolScheduler,
) -> None:
    s1 = scheduler.acquire_surface_lease(
        "worker-exp-1",
        "app://ttl.example.test",
        SURFACE_DESKTOP_HDESK,
        "hdesk://ttl-1",
        lease_ttl_sec=0.08,
    )
    time.sleep(0.12)
    assert scheduler.validate_surface_lease(s1) is False
    s2 = scheduler.acquire_surface_lease(
        "worker-exp-2",
        "app://ttl.example.test",
        SURFACE_DESKTOP_HDESK,
        "hdesk://ttl-1",
        lease_ttl_sec=5.0,
        wait_timeout_sec=0.0,
    )
    try:
        assert s2.fencing_token > s1.fencing_token
        assert scheduler.release_surface_lease(s1) is False
    finally:
        assert scheduler.release_surface_lease(s2) is True

    c1 = scheduler.acquire_clipboard_lease(
        "clip-exp-1",
        "hdesk://ttl-1",
        lease_ttl_sec=0.08,
    )
    time.sleep(0.12)
    c2 = scheduler.acquire_clipboard_lease(
        "clip-exp-2",
        "hdesk://ttl-1",
        lease_ttl_sec=5.0,
        wait_timeout_sec=0.0,
    )
    try:
        assert c2.fencing_token > c1.fencing_token
        assert scheduler.release_clipboard_lease(c1) is False
    finally:
        assert scheduler.release_clipboard_lease(c2) is True


def test_watchable_vd_telemetry_active_to_idle_no_focus_theft(
    scheduler: PoolScheduler,
) -> None:
    vd_id = "vd-watch-1"
    lease = scheduler.acquire_surface_lease(
        "vd-worker",
        "app://sheet.example.test",
        SURFACE_DESKTOP_WATCHABLE_VD,
        f"watchable_vd://{vd_id}/desktop-1",
        watchable_vd_id=vd_id,
    )
    try:
        vd_active = scheduler.stats()["watchable_vd_status"][vd_id]
        assert vd_active["status"] == "ACTIVE"
        assert vd_active["focus_stolen"] is False
        assert vd_active["fencing_token"] == lease.fencing_token
    finally:
        assert scheduler.release_surface_lease(lease) is True

    vd_idle = scheduler.stats()["watchable_vd_status"][vd_id]
    assert vd_idle["status"] == "IDLE"
    assert vd_idle["focus_stolen"] is False


# ---------------------------------------------------------------------------
# Section 3: StigmergicBusBridge Zero-Polling Cross-App Handoffs & DAGs
# ---------------------------------------------------------------------------


def test_zero_polling_browser_to_hdesk_handoff_under_100ms(
    bus_bridge: StigmergicBusBridge,
) -> None:
    run_id = "run-zero-poll-1"
    topic = "research.findings"
    payload = {"doc_id": "d-42", "summary": "verified findings", "score": 0.95}
    sub_id = bus_bridge.subscribe_lane("hdesk_lane", [topic], run_id=run_id)
    try:
        waiter_ready = threading.Event()
        received: list[ChoreographyWakeEvent | None] = []
        wake_ts: list[float] = []

        def _waiter() -> None:
            waiter_ready.set()
            ev = bus_bridge.wait_for_lane_wakeup(
                "hdesk_lane",
                topic=topic,
                run_id=run_id,
                timeout_s=2.0,
            )
            wake_ts.append(time.perf_counter())
            received.append(ev)

        thread = threading.Thread(target=_waiter)
        thread.start()
        assert waiter_ready.wait(timeout=2.0)
        time.sleep(0.01)

        pub_ts = time.perf_counter()
        artifact = bus_bridge.publish_choreography_artifact(
            run_id,
            topic,
            payload,
            source_lane="browser_lane",
            source_surface=SURFACE_BROWSER_TAB_GROUP,
            verified=True,
            fencing_token=11,
        )
        thread.join(timeout=2.0)
        assert not thread.is_alive()
        assert len(received) == 1 and received[0] is not None
        event = received[0]
        latency_ms = (wake_ts[0] - pub_ts) * 1000.0
        assert latency_ms < 100.0
        assert event.llm_tokens_used == 0
        assert event.pheromone_kind == "attract"
        assert event.artifact is not None
        assert event.artifact.payload == payload
        assert event.artifact.content_sha256 == _canonical_sha256(payload)
        assert event.artifact.content_sha256 == artifact.content_sha256

        signal = bus_bridge.blackboard.sense(f"choreo:{run_id}:{topic}")
        assert signal.attract > 0.0

        persisted = bus_bridge.list_choreography_artifacts(run_id, verified_only=True)
        assert len(persisted) == 1
        assert persisted[0].artifact_id == artifact.artifact_id
        assert persisted[0].payload == payload
    finally:
        bus_bridge.unsubscribe_lane(sub_id)


def test_multihop_dag_fan_out_fan_in_to_watchable_vd(
    scheduler: PoolScheduler,
    element_store: ElementStore,
    bus_bridge: StigmergicBusBridge,
) -> None:
    choreographer = SwarmChoreographer(
        scheduler,
        element_store,
        bus_bridge,
        max_workers=4,
    )
    research_barrier = threading.Barrier(2)

    def _research_a(_ctx: ChoreographyContext) -> dict[str, Any]:
        research_barrier.wait(timeout=5.0)
        return {"source": "browser_a", "rows": [1, 2]}

    def _research_b(_ctx: ChoreographyContext) -> dict[str, Any]:
        research_barrier.wait(timeout=5.0)
        return {"source": "browser_b", "rows": [3, 4]}

    def _ide_merge(ctx: ChoreographyContext) -> dict[str, Any]:
        pa = ctx.upstream_artifacts["topic.a"].payload
        pb = ctx.upstream_artifacts["topic.b"].payload
        merged_rows = list(pa["rows"]) + list(pb["rows"])
        return {"merged_rows": merged_rows, "count": len(merged_rows)}

    def _vd_verify(ctx: ChoreographyContext) -> dict[str, Any]:
        merged = ctx.upstream_artifacts["topic.merged"].payload
        assert merged["merged_rows"] == [1, 2, 3, 4]
        assert merged["count"] == 4
        return {"verified": True, "total": merged["count"]}

    graph = ChoreographyGraph()
    graph.add_node(
        ChoreographyNode(
            node_id="research_a",
            lane_id="browser_lane_a",
            surface=SurfaceSpec(
                surface_kind=SURFACE_BROWSER_TAB_GROUP,
                surface_id="tab_group://ra/tab-0",
                app_origin="https://ra.example.test",
            ),
            action=_research_a,
            produces_topic="topic.a",
            target_lanes=("ide_lane",),
        )
    )
    graph.add_node(
        ChoreographyNode(
            node_id="research_b",
            lane_id="browser_lane_b",
            surface=SurfaceSpec(
                surface_kind=SURFACE_BROWSER_TAB_GROUP,
                surface_id="tab_group://rb/tab-0",
                app_origin="https://rb.example.test",
            ),
            action=_research_b,
            produces_topic="topic.b",
            target_lanes=("ide_lane",),
        )
    )
    graph.add_node(
        ChoreographyNode(
            node_id="ide_merge",
            lane_id="ide_lane",
            surface=SurfaceSpec(
                surface_kind=SURFACE_DESKTOP_HDESK,
                surface_id="hdesk://ide-main",
                app_origin="app://ide.example.test",
            ),
            action=_ide_merge,
            depends_on=("research_a", "research_b"),
            consumes_topics=("topic.a", "topic.b"),
            produces_topic="topic.merged",
            target_lanes=("vd_lane",),
        )
    )
    graph.add_node(
        ChoreographyNode(
            node_id="vd_verify",
            lane_id="vd_lane",
            surface=SurfaceSpec(
                surface_kind=SURFACE_DESKTOP_WATCHABLE_VD,
                surface_id="watchable_vd://vd-verify-1/desktop-0",
                app_origin="app://sheet.example.test",
                watchable_vd_id="vd-verify-1",
            ),
            action=_vd_verify,
            depends_on=("ide_merge",),
            consumes_topics=("topic.merged",),
        )
    )

    report = choreographer.execute_graph(graph, run_id="run-fan-out-in")
    assert report.status == "COMMITTED"
    assert report.handoff_events_delivered >= 3
    assert report.focus_collision_count == 0
    assert report.clipboard_collision_count == 0
    assert report.node_results["vd_verify"].output == {"verified": True, "total": 4}
    vd_statuses = [ev.status for ev in report.watchable_vd_telemetry]
    assert "ACTIVE" in vd_statuses
    assert "COMPLETED" in vd_statuses
    assert vd_statuses.index("ACTIVE") < vd_statuses.index("COMPLETED")
    assert all(ev.focus_stolen is False for ev in report.watchable_vd_telemetry)


def test_deposit_choreography_hazard_repel_wakeup(
    bus_bridge: StigmergicBusBridge,
) -> None:
    run_id = "run-hazard-1"
    topic = "editor.save"
    sub_id = bus_bridge.subscribe_lane("observer_lane", [topic], run_id=run_id)
    try:
        entry = bus_bridge.deposit_choreography_hazard(
            run_id,
            topic,
            source_lane="editor_lane",
            reason="modal dialog blocked save",
            strength=2.0,
            requires_human_handoff=True,
        )
        assert entry.kind == "repel"
        assert "[HUMAN_HANDOFF]" in entry.reason
        event = bus_bridge.wait_for_lane_wakeup(
            "observer_lane",
            topic=topic,
            run_id=run_id,
            timeout_s=1.0,
        )
        assert event is not None
        assert event.pheromone_kind == "repel"
        assert event.artifact is None
        assert "[HUMAN_HANDOFF]" in event.reason
        signal = bus_bridge.blackboard.sense(f"choreo:{run_id}:{topic}")
        assert signal.repel > 0.0
    finally:
        bus_bridge.unsubscribe_lane(sub_id)


def test_bridge_leakage_error_fail_closed(bus_bridge: StigmergicBusBridge) -> None:
    secret = _synth_secret()
    local_path = _synth_local_path()

    with pytest.raises(LeakageError):
        bus_bridge.publish_choreography_artifact(
            "run-leak-1",
            "topic.bad",
            {"api_key": secret},
            source_lane="browser_lane",
        )
    with pytest.raises(LeakageError):
        bus_bridge.publish_choreography_artifact(
            "run-leak-2",
            "topic.bad",
            {"paths": [local_path]},
            source_lane="browser_lane",
        )
    with pytest.raises(LeakageError):
        bus_bridge.subscribe_lane(secret, ["topic.ok"])
    with pytest.raises(LeakageError):
        bus_bridge.subscribe_lane("clean_lane", [local_path])
    with pytest.raises(LeakageError):
        bus_bridge.deposit_choreography_hazard(
            "run-leak-3",
            "topic.bad",
            source_lane="clean_lane",
            reason=f"leaked {secret}",
        )
    with pytest.raises(LeakageError):
        bus_bridge.deposit_choreography_hazard(
            "run-leak-4",
            "topic.bad",
            source_lane=local_path,
            reason="safe reason",
        )


# ---------------------------------------------------------------------------
# Section 4: Transactional UI Checkpoints & Isolated Lane Failure Rollback
# ---------------------------------------------------------------------------


def test_lane_failure_lifo_rollback_and_sibling_isolation(
    scheduler: PoolScheduler,
    element_store: ElementStore,
    bus_bridge: StigmergicBusBridge,
) -> None:
    choreographer = SwarmChoreographer(
        scheduler,
        element_store,
        bus_bridge,
        max_workers=4,
        isolate_lane_failures=True,
    )
    rb_lock = threading.Lock()
    rollback_log: list[tuple[str, dict[str, Any], str]] = []

    def _make_rb(node_id: str) -> Any:
        def _rb(cp: CheckpointSnapshot, exc: BaseException | None) -> None:
            with rb_lock:
                rollback_log.append(
                    (node_id, dict(cp.state_snapshot), type(exc).__name__ if exc else "")
                )

        return _rb

    def _a_step1(ctx: ChoreographyContext) -> dict[str, Any]:
        ctx.record_state("file", "draft.md")
        ctx.record_state("step", 1)
        return {"step": 1}

    def _a_step2(ctx: ChoreographyContext) -> dict[str, Any]:
        ctx.record_state("file", "draft.md")
        ctx.record_state("step", 2)
        raise RuntimeError("step2 boom")

    graph = ChoreographyGraph()
    graph.add_node(
        ChoreographyNode(
            node_id="a_step1",
            lane_id="lane_a",
            surface=SurfaceSpec(
                surface_kind=SURFACE_DESKTOP_HDESK,
                surface_id="hdesk://lane-a",
                app_origin="app://editor-a.example.test",
            ),
            action=_a_step1,
            rollback=_make_rb("a_step1"),
        )
    )
    graph.add_node(
        ChoreographyNode(
            node_id="a_step2",
            lane_id="lane_a",
            surface=SurfaceSpec(
                surface_kind=SURFACE_DESKTOP_HDESK,
                surface_id="hdesk://lane-a",
                app_origin="app://editor-a.example.test",
            ),
            action=_a_step2,
            depends_on=("a_step1",),
            rollback=_make_rb("a_step2"),
        )
    )
    graph.add_node(
        ChoreographyNode(
            node_id="a_step3",
            lane_id="lane_a",
            surface=SurfaceSpec(
                surface_kind=SURFACE_DESKTOP_HDESK,
                surface_id="hdesk://lane-a",
                app_origin="app://editor-a.example.test",
            ),
            action=lambda _ctx: {"step": 3},
            depends_on=("a_step2",),
        )
    )
    graph.add_node(
        ChoreographyNode(
            node_id="b_work",
            lane_id="lane_b",
            surface=SurfaceSpec(
                surface_kind=SURFACE_BROWSER_TAB_GROUP,
                surface_id="tab_group://lane-b/tab-0",
                app_origin="https://b.example.test",
            ),
            action=lambda _ctx: {"ok": "b"},
        )
    )
    graph.add_node(
        ChoreographyNode(
            node_id="c_work",
            lane_id="lane_c",
            surface=SurfaceSpec(
                surface_kind=SURFACE_BROWSER_TAB_GROUP,
                surface_id="tab_group://lane-c/tab-0",
                app_origin="https://c.example.test",
            ),
            action=lambda _ctx: {"ok": "c"},
        )
    )

    run_id = "run-lane-a-fail"
    report = choreographer.execute_graph(graph, run_id=run_id)
    assert report.status == "PARTIAL_ROLLBACK"
    assert [entry[0] for entry in rollback_log] == ["a_step2", "a_step1"]
    assert rollback_log[0][1] == {"file": "draft.md", "step": 2}
    assert rollback_log[0][2] == "RuntimeError"
    assert rollback_log[1][1] == {"file": "draft.md", "step": 1}
    assert rollback_log[1][2] == "RuntimeError"

    cp_by_node = {cp.node_id: cp for cp in report.checkpoints}
    assert cp_by_node["a_step1"].status == "ROLLED_BACK"
    assert cp_by_node["a_step2"].status == "ROLLED_BACK"
    assert cp_by_node["b_work"].status == "COMMITTED"
    assert cp_by_node["c_work"].status == "COMMITTED"

    assert report.node_results["a_step3"].status == "SKIPPED_UPSTREAM_FAILED"
    assert set(report.isolated_sibling_nodes) == {"b_work", "c_work"}
    assert report.node_results["b_work"].status == "COMPLETED"
    assert report.node_results["c_work"].status == "COMPLETED"

    hazard_signal = bus_bridge.blackboard.sense(f"choreo:{run_id}:node.a_step2")
    assert hazard_signal.repel > 0.0


def test_lane_timeout_lifo_rollback_and_sibling_isolation(
    scheduler: PoolScheduler,
    element_store: ElementStore,
    bus_bridge: StigmergicBusBridge,
) -> None:
    choreographer = SwarmChoreographer(
        scheduler,
        element_store,
        bus_bridge,
        max_workers=3,
        isolate_lane_failures=True,
    )
    unblock = threading.Event()
    rollback_order: list[str] = []
    rb_lock = threading.Lock()

    def _make_rb(nid: str) -> Any:
        def _rb(_cp: CheckpointSnapshot, _exc: BaseException | None) -> None:
            with rb_lock:
                rollback_order.append(nid)

        return _rb

    try:
        graph = ChoreographyGraph()
        graph.add_node(
            ChoreographyNode(
                node_id="a_t1",
                lane_id="lane_a_to",
                surface=SurfaceSpec(
                    surface_kind=SURFACE_DESKTOP_HDESK,
                    surface_id="hdesk://lane-a-to",
                    app_origin="app://to.example.test",
                ),
                action=lambda ctx: (ctx.record_state("ok", True), {"step": 1})[1],
                rollback=_make_rb("a_t1"),
            )
        )
        graph.add_node(
            ChoreographyNode(
                node_id="a_t2",
                lane_id="lane_a_to",
                surface=SurfaceSpec(
                    surface_kind=SURFACE_DESKTOP_HDESK,
                    surface_id="hdesk://lane-a-to",
                    app_origin="app://to.example.test",
                ),
                action=lambda _ctx: unblock.wait(timeout=5.0),
                depends_on=("a_t1",),
                rollback=_make_rb("a_t2"),
                timeout_s=0.15,
            )
        )
        graph.add_node(
            ChoreographyNode(
                node_id="b_ok",
                lane_id="lane_b_ok",
                surface=SurfaceSpec(
                    surface_kind=SURFACE_BROWSER_TAB_GROUP,
                    surface_id="tab_group://lane-b-ok/tab-0",
                    app_origin="https://b-ok.example.test",
                ),
                action=lambda _ctx: {"ok": True},
            )
        )

        report = choreographer.execute_graph(graph, run_id="run-lane-timeout")
        assert report.status == "PARTIAL_ROLLBACK"
        assert report.node_results["a_t2"].status == "TIMED_OUT"
        assert rollback_order == ["a_t2", "a_t1"]
        assert report.isolated_sibling_nodes == ("b_ok",)
    finally:
        unblock.set()


def test_atomic_all_or_nothing_rollback(
    scheduler: PoolScheduler,
    element_store: ElementStore,
    bus_bridge: StigmergicBusBridge,
) -> None:
    choreographer = SwarmChoreographer(
        scheduler,
        element_store,
        bus_bridge,
        max_workers=4,
    )
    b_done = threading.Event()
    rollback_log: list[str] = []
    rb_lock = threading.Lock()

    def _make_rb(nid: str) -> Any:
        def _rb(_cp: CheckpointSnapshot, _exc: BaseException | None) -> None:
            with rb_lock:
                rollback_log.append(nid)

        return _rb

    def _b_action(ctx: ChoreographyContext) -> dict[str, Any]:
        ctx.record_state("b", "committed_locally")
        b_done.set()
        return {"b": True}

    def _a_step2(ctx: ChoreographyContext) -> dict[str, Any]:
        assert b_done.wait(timeout=5.0)
        ctx.record_state("a", 2)
        raise RuntimeError("atomic abort")

    graph = ChoreographyGraph()
    graph.add_node(
        ChoreographyNode(
            node_id="b_step1",
            lane_id="lane_b",
            surface=SurfaceSpec(
                surface_kind=SURFACE_BROWSER_TAB_GROUP,
                surface_id="tab_group://atomic-b/tab-0",
                app_origin="https://atomic-b.example.test",
            ),
            action=_b_action,
            rollback=_make_rb("b_step1"),
        )
    )
    graph.add_node(
        ChoreographyNode(
            node_id="a_step1",
            lane_id="lane_a",
            surface=SurfaceSpec(
                surface_kind=SURFACE_DESKTOP_HDESK,
                surface_id="hdesk://atomic-a",
                app_origin="app://atomic-a.example.test",
            ),
            action=lambda ctx: (ctx.record_state("a", 1), {"a": 1})[1],
            rollback=_make_rb("a_step1"),
        )
    )
    graph.add_node(
        ChoreographyNode(
            node_id="a_step2",
            lane_id="lane_a",
            surface=SurfaceSpec(
                surface_kind=SURFACE_DESKTOP_HDESK,
                surface_id="hdesk://atomic-a",
                app_origin="app://atomic-a.example.test",
            ),
            action=_a_step2,
            depends_on=("a_step1",),
            rollback=_make_rb("a_step2"),
        )
    )

    report = choreographer.execute_graph(
        graph,
        run_id="run-atomic-rb",
        atomic_all_or_nothing=True,
    )
    assert report.status == "ROLLED_BACK"
    assert report.isolated_sibling_nodes == ()
    assert set(rollback_log) == {"a_step2", "a_step1", "b_step1"}
    cp_by_node = {cp.node_id: cp for cp in report.checkpoints}
    assert cp_by_node["a_step1"].status == "ROLLED_BACK"
    assert cp_by_node["a_step2"].status == "ROLLED_BACK"
    assert cp_by_node["b_step1"].status == "ROLLED_BACK"


def test_irreversible_external_fails_closed_before_execution(
    scheduler: PoolScheduler,
    element_store: ElementStore,
    bus_bridge: StigmergicBusBridge,
) -> None:
    choreographer = SwarmChoreographer(scheduler, element_store, bus_bridge)
    executed: list[str] = []

    graph = ChoreographyGraph()
    graph.add_node(
        ChoreographyNode(
            node_id="n1_safe",
            lane_id="lane_1",
            surface=SurfaceSpec(
                surface_kind=SURFACE_BROWSER_TAB_GROUP,
                surface_id="tab_group://irr/tab-0",
                app_origin="https://irr.example.test",
            ),
            action=lambda _ctx: (executed.append("n1_safe"), {"ok": True})[1],
            reversibility=ReversibilityClass.REVERSIBLE_LOCAL_UI,
        )
    )
    graph.add_node(
        ChoreographyNode(
            node_id="n2_irrev",
            lane_id="lane_1",
            surface=SurfaceSpec(
                surface_kind=SURFACE_BROWSER_TAB_GROUP,
                surface_id="tab_group://irr/tab-0",
                app_origin="https://irr.example.test",
            ),
            action=lambda _ctx: (executed.append("n2_irrev"), {"sent": True})[1],
            depends_on=("n1_safe",),
            reversibility=ReversibilityClass.IRREVERSIBLE_EXTERNAL,
        )
    )

    with pytest.raises(IrreversibleActionError):
        choreographer.execute_graph(graph, run_id="run-irrev-blocked")
    assert executed == []

    report = choreographer.execute_graph(
        graph,
        run_id="run-irrev-allowed",
        allow_irreversible=True,
    )
    assert report.status == "COMMITTED"
    assert executed == ["n1_safe", "n2_irrev"]


def test_graph_cycle_and_missing_dependency_fail_closed() -> None:
    dummy_surface = SurfaceSpec(
        surface_kind=SURFACE_BROWSER_TAB_GROUP,
        surface_id="tab_group://cycle/tab-0",
        app_origin="https://cycle.example.test",
    )

    g_self = ChoreographyGraph().add_node(
        ChoreographyNode(
            node_id="self",
            lane_id="l1",
            surface=dummy_surface,
            action=lambda _ctx: None,
            depends_on=("self",),
        )
    )
    with pytest.raises(ChoreographyCycleError):
        g_self.validate()

    g_cycle = ChoreographyGraph()
    g_cycle.add_node(
        ChoreographyNode(
            node_id="a",
            lane_id="l1",
            surface=dummy_surface,
            action=lambda _ctx: None,
            depends_on=("b",),
        )
    )
    g_cycle.add_node(
        ChoreographyNode(
            node_id="b",
            lane_id="l1",
            surface=dummy_surface,
            action=lambda _ctx: None,
            depends_on=("a",),
        )
    )
    with pytest.raises(ChoreographyCycleError):
        g_cycle.validate()

    g_missing = ChoreographyGraph().add_node(
        ChoreographyNode(
            node_id="orphan",
            lane_id="l1",
            surface=dummy_surface,
            action=lambda _ctx: None,
            depends_on=("does_not_exist",),
        )
    )
    with pytest.raises(ChoreographyCycleError):
        g_missing.validate()


def test_kill_switch_propagates_after_unwinding_and_releasing_leases(
    tmp_path: Path,
    element_store: ElementStore,
    bus_bridge: StigmergicBusBridge,
) -> None:
    killed = threading.Event()
    sched = PoolScheduler(
        tmp_path / "kill_pool.db",
        kill_switch=killed.is_set,
    )
    try:
        choreographer = SwarmChoreographer(
            sched,
            element_store,
            bus_bridge,
            max_workers=2,
        )
        rolled_back: list[str] = []

        def _n1(ctx: ChoreographyContext) -> dict[str, Any]:
            ctx.record_state("created", True)
            killed.set()
            return {"ok": True}

        graph = ChoreographyGraph()
        graph.add_node(
            ChoreographyNode(
                node_id="n1_before_kill",
                lane_id="kill_lane",
                surface=SurfaceSpec(
                    surface_kind=SURFACE_DESKTOP_HDESK,
                    surface_id="hdesk://kill-1",
                    app_origin="app://kill.example.test",
                ),
                action=_n1,
                rollback=lambda cp, _exc: rolled_back.append(cp.node_id),
            )
        )
        graph.add_node(
            ChoreographyNode(
                node_id="n2_hits_kill",
                lane_id="kill_lane",
                surface=SurfaceSpec(
                    surface_kind=SURFACE_DESKTOP_HDESK,
                    surface_id="hdesk://kill-1",
                    app_origin="app://kill.example.test",
                ),
                action=lambda _ctx: {"never": True},
                depends_on=("n1_before_kill",),
            )
        )

        with pytest.raises(KillSwitchError):
            choreographer.execute_graph(graph, run_id="run-kill-switch")

        assert rolled_back == ["n1_before_kill"]
        stats = sched.stats()
        assert all(count == 0 for count in stats["surface_in_use"].values())
        assert stats["clipboard_in_use"] == 0
    finally:
        sched.close()


# ---------------------------------------------------------------------------
# Section 5: ElementStore Semantic Fingerprinting, Drift Decay & Migration
# ---------------------------------------------------------------------------


def test_semantic_fingerprint_stability_and_discrimination() -> None:
    fp_kv = compute_semantic_fingerprint(
        "Button",
        'id=btn-99123 data-action="export_csv" aria-label="Export 12345678-1234-1234-1234-1234567890ab" tabindex=3',
        "  Export   CSV ",
        app_family="editor_suite",
        semantic_intent="export_document",
    )
    fp_json = compute_semantic_fingerprint(
        "button",
        json.dumps(
            {
                "id": "btn-445566",
                "data-action": "export_csv",
                "aria-label": "Export deadbeef0123456789abcdef01234567",
                "timestamp": "1700000000",
            }
        ),
        "export csv",
        app_family="EDITOR_SUITE",
        semantic_intent="EXPORT_DOCUMENT",
    )
    assert len(fp_kv) >= 32
    assert fp_kv == fp_kv.lower()
    int(fp_kv, 16)
    assert fp_kv == fp_json

    fp_diff_family = compute_semantic_fingerprint(
        "button",
        'data-action="export_csv" aria-label="Export"',
        "export csv",
        app_family="browser_suite",
        semantic_intent="export_document",
    )
    fp_diff_intent = compute_semantic_fingerprint(
        "button",
        'data-action="export_csv" aria-label="Export"',
        "export csv",
        app_family="editor_suite",
        semantic_intent="delete_document",
    )
    assert fp_diff_family != fp_kv
    assert fp_diff_intent != fp_kv


def test_cross_app_element_reuse_via_choreographer(
    scheduler: PoolScheduler,
    element_store: ElementStore,
    bus_bridge: StigmergicBusBridge,
) -> None:
    choreographer = SwarmChoreographer(
        scheduler,
        element_store,
        bus_bridge,
        max_workers=2,
    )
    resolved_holder: list[Any] = []

    def _browser_register(ctx: ChoreographyContext) -> dict[str, Any]:
        rec = ctx.register_verified_element(
            "save_btn",
            role_tag="button",
            attrs='data-action="save_doc" aria-label="Save Document"',
            visible_text="Save",
            bbox=[10, 20, 100, 40],
        )
        return {"fp": rec.semantic_fingerprint}

    def _hdesk_resolve(ctx: ChoreographyContext) -> dict[str, Any]:
        anchor = ctx.resolve_shared_element(
            role_tag="button",
            attrs=json.dumps(
                {
                    "id": "native-save-777",
                    "data-action": "save_doc",
                    "aria-label": "Save Document",
                }
            ),
            visible_text="Save",
        )
        resolved_holder.append(anchor)
        return {"reused": anchor is not None}

    graph = ChoreographyGraph()
    graph.add_node(
        ChoreographyNode(
            node_id="browser_reg",
            lane_id="browser_lane",
            surface=SurfaceSpec(
                surface_kind=SURFACE_BROWSER_TAB_GROUP,
                surface_id="tab_group://el/tab-0",
                app_origin="https://docs.example.test",
                route_pattern="/editor",
                app_family="editor_suite",
            ),
            action=_browser_register,
            produces_topic="el.ready",
            target_lanes=("hdesk_lane",),
        )
    )
    graph.add_node(
        ChoreographyNode(
            node_id="hdesk_use",
            lane_id="hdesk_lane",
            surface=SurfaceSpec(
                surface_kind=SURFACE_DESKTOP_HDESK,
                surface_id="hdesk://el-ide",
                app_origin="app://ide.example.test",
                route_pattern="/workspace",
                app_family="editor_suite",
            ),
            action=_hdesk_resolve,
            depends_on=("browser_reg",),
            consumes_topics=("el.ready",),
        )
    )

    report = choreographer.execute_graph(graph, run_id="run-cross-app-el")
    assert report.status == "COMMITTED"
    assert report.semantic_element_reuses >= 1
    assert len(resolved_holder) == 1 and resolved_holder[0] is not None
    anchor = resolved_holder[0]
    assert anchor.exact_fingerprint_match is True
    assert anchor.cross_app_reuse is True
    assert anchor.shared_reuse_count == 1


def test_drift_half_life_decay_failure_penalty_and_reuse_refresh(
    element_store: ElementStore,
) -> None:
    hl = 1000.0
    assert compute_drift_decayed_confidence(1.0, 0.0, half_life_sec=hl) == 1.0
    assert compute_drift_decayed_confidence(1.0, hl, half_life_sec=hl) == 0.5
    assert compute_drift_decayed_confidence(1.0, 2.0 * hl, half_life_sec=hl) == 0.25
    assert (
        compute_drift_decayed_confidence(1.0, 0.0, half_life_sec=hl, fail_count=1)
        == 0.65
    )
    assert (
        compute_drift_decayed_confidence(1.0, 0.0, half_life_sec=hl, fail_count=2)
        == 0.4225
    )

    t0 = 1_700_000_000.0
    element_store.upsert(
        "https://docs.example.test",
        "/editor",
        "publish_btn",
        role_tag="button",
        attrs='data-action="publish"',
        visible_text="Publish",
        last_verified_at=t0,
        app_family="editor_suite",
        base_confidence=1.0,
        drift_half_life_sec=hl,
    )
    assert (
        element_store.get_decayed_confidence(
            "https://docs.example.test", "/editor", "publish_btn", now=t0
        )
        == 1.0
    )
    assert (
        element_store.get_decayed_confidence(
            "https://docs.example.test", "/editor", "publish_btn", now=t0 + hl
        )
        == 0.5
    )
    assert (
        element_store.get_decayed_confidence(
            "https://docs.example.test", "/editor", "publish_btn", now=t0 + 2.0 * hl
        )
        == 0.25
    )

    fails = element_store.record_failure(
        "https://docs.example.test", "/editor", "publish_btn"
    )
    assert fails == 1
    assert (
        element_store.get_decayed_confidence(
            "https://docs.example.test", "/editor", "publish_btn", now=t0
        )
        == 0.65
    )

    new_count = element_store.record_shared_reuse(
        "https://docs.example.test",
        "/editor",
        "publish_btn",
        now=t0 + 3.0 * hl,
    )
    assert new_count == 1
    refreshed = element_store.get(
        "https://docs.example.test", "/editor", "publish_btn"
    )
    assert refreshed is not None
    assert refreshed.fail_count == 0
    assert refreshed.demoted is False
    assert refreshed.shared_reuse_count == 1
    assert (
        element_store.get_decayed_confidence(
            "https://docs.example.test",
            "/editor",
            "publish_btn",
            now=t0 + 3.0 * hl,
        )
        == 1.0
    )


def test_legacy_wal_sqlite_migration(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_elements.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE ui_elements_meta (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                app_origin TEXT NOT NULL,
                route_pattern TEXT NOT NULL,
                element_key TEXT NOT NULL,
                role_tag TEXT NOT NULL,
                attrs TEXT NOT NULL DEFAULT '',
                visible_text TEXT NOT NULL DEFAULT '',
                bbox_json TEXT,
                viewport_hash TEXT NOT NULL DEFAULT '',
                locator_json TEXT,
                use_count INTEGER NOT NULL DEFAULT 0,
                fail_count INTEGER NOT NULL DEFAULT 0,
                demoted INTEGER NOT NULL DEFAULT 0,
                last_verified_at REAL NOT NULL,
                UNIQUE(app_origin, route_pattern, element_key)
            )
            """
        )
        conn.execute(
            """
            INSERT INTO ui_elements_meta (
                app_origin, route_pattern, element_key, role_tag,
                attrs, visible_text, bbox_json, viewport_hash, locator_json,
                use_count, fail_count, demoted, last_verified_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "https://legacy.example.test",
                "/old",
                "legacy_btn",
                "button",
                'data-action="old"',
                "Old Button",
                json.dumps([1, 2, 3, 4]),
                "vp-old",
                json.dumps({"css": "#old"}),
                3,
                0,
                0,
                1_700_000_000.0,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    store = ElementStore(db_path)
    try:
        check_conn = sqlite3.connect(str(db_path))
        try:
            cols = {
                row[1]
                for row in check_conn.execute(
                    "PRAGMA table_info(ui_elements_meta)"
                ).fetchall()
            }
            indexes = {
                row[1]
                for row in check_conn.execute(
                    "PRAGMA index_list(ui_elements_meta)"
                ).fetchall()
            }
        finally:
            check_conn.close()

        expected_cols = {
            "semantic_fingerprint",
            "app_family",
            "base_confidence",
            "drift_half_life_sec",
            "shared_reuse_count",
        }
        assert expected_cols.issubset(cols)
        assert "idx_ui_elements_semantic_fp" in indexes

        legacy = store.get("https://legacy.example.test", "/old", "legacy_btn")
        assert legacy is not None
        assert legacy.visible_text == "Old Button"
        assert legacy.semantic_fingerprint == ""
        assert legacy.app_family == ""
        assert legacy.base_confidence == 1.0
        assert legacy.drift_half_life_sec == DEFAULT_DRIFT_HALF_LIFE_SEC
        assert legacy.shared_reuse_count == 0

        now_ts = time.time()
        store.upsert(
            "https://new.example.test",
            "/v2",
            "new_btn",
            role_tag="button",
            attrs='data-action="sync"',
            visible_text="Sync",
            last_verified_at=now_ts,
            app_family="editor_suite",
        )
        hits = store.lookup_shared_anchor(
            role_tag="button",
            attrs='data-action="sync"',
            visible_text="Sync",
            app_family="editor_suite",
            requesting_app_origin="app://ide.example.test",
            now=now_ts,
        )
        assert len(hits) == 1
        assert hits[0].exact_fingerprint_match is True
        assert hits[0].cross_app_reuse is True
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Section 6: Live bridge.create_swarm_choreographer & Borax WIRED_LIVE Check
# ---------------------------------------------------------------------------


def test_bridge_create_swarm_choreographer_live_dag(
    scheduler: PoolScheduler,
    element_store: ElementStore,
    bus_bridge: StigmergicBusBridge,
) -> None:
    choreographer = bus_bridge.create_swarm_choreographer(
        scheduler,
        element_store,
        max_workers=8,
    )
    assert isinstance(choreographer, SwarmChoreographer)

    graph = ChoreographyGraph()
    graph.add_node(
        ChoreographyNode(
            node_id="b_src",
            lane_id="b_lane",
            surface=SurfaceSpec(
                surface_kind=SURFACE_BROWSER_TAB_GROUP,
                surface_id="tab_group://live/tab-0",
                app_origin="https://live.example.test",
            ),
            action=lambda _ctx: {"payload": "live-data"},
            produces_topic="live.step1",
            target_lanes=("h_lane",),
        )
    )
    graph.add_node(
        ChoreographyNode(
            node_id="h_mid",
            lane_id="h_lane",
            surface=SurfaceSpec(
                surface_kind=SURFACE_DESKTOP_HDESK,
                surface_id="hdesk://live-mid",
                app_origin="app://live-ide.example.test",
            ),
            action=lambda ctx: {
                "transformed": ctx.upstream_artifacts["live.step1"].payload[
                    "payload"
                ].upper()
            },
            depends_on=("b_src",),
            consumes_topics=("live.step1",),
            produces_topic="live.step2",
            target_lanes=("vd_lane",),
        )
    )
    graph.add_node(
        ChoreographyNode(
            node_id="vd_end",
            lane_id="vd_lane",
            surface=SurfaceSpec(
                surface_kind=SURFACE_DESKTOP_WATCHABLE_VD,
                surface_id="watchable_vd://vd-live/desktop-0",
                app_origin="app://live-sheet.example.test",
                watchable_vd_id="vd-live",
            ),
            action=lambda ctx: ctx.upstream_artifacts["live.step2"].payload,
            depends_on=("h_mid",),
            consumes_topics=("live.step2",),
        )
    )

    report = choreographer.execute_graph(graph, run_id="run-bridge-live")
    assert report.status == "COMMITTED"
    assert report.node_results["vd_end"].output == {"transformed": "LIVE-DATA"}
    assert report.handoff_events_delivered >= 2
    assert report.focus_collision_count == 0
    assert report.clipboard_collision_count == 0
    assert report.honesty_label == "unit_verified"
    assert any(ev.status == "COMPLETED" for ev in report.watchable_vd_telemetry)


def test_borax_stub_audit_all_four_modules_wired_live() -> None:
    audit_script = REPO_ROOT / "scripts" / "borax_stub_audit.py"
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(audit_script),
            "--repo-root",
            str(REPO_ROOT),
            "--json",
            "--strict",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"borax_stub_audit failed (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout[:2000]}\nSTDERR:\n{proc.stderr[:2000]}"
    )
    data = json.loads(proc.stdout)
    scorecard_by_module = {
        entry["module"]: entry for entry in data["wiring_scorecard"]
    }
    required_modules = (
        "fractalpus.cul.swarm_choreographer",
        "fractalpus.cul.pool_scheduler",
        "fractalpus.cul.element_store",
        "fractalpus.stigmergic_bus_bridge",
    )
    for mod in required_modules:
        assert mod in scorecard_by_module, f"Missing module in scorecard: {mod}"
        entry = scorecard_by_module[mod]
        assert entry["status"] == "WIRED_LIVE", f"{mod} status={entry['status']}"
        assert entry["stub_alarm_count"] == 0, (
            f"{mod} stub_alarm_count={entry['stub_alarm_count']}"
        )


# ---------------------------------------------------------------------------
# Section 7: Hosted jev-1.16.0 Pricing & BudgetLedger Integration
# ---------------------------------------------------------------------------


def test_jev_pricing_estimator_and_validation() -> None:
    assert JEV_MODEL_NAME == "jev-1.16.0"
    assert JEV_PRICING_TIER == "TypeSafe Std 2027"
    assert JEV_INPUT_USD_PER_MILLION_TOKENS == 0.042
    assert JEV_OUTPUT_USD_PER_MILLION_TOKENS == 0.0
    assert estimate_jev_cost_usd(1_000_000, 500_000) == pytest.approx(0.042)
    assert DEFAULT_TIER3_ESTIMATED_COST_USD == pytest.approx(0.000084)
    assert estimate_jev_cost_usd(0, 0) == 0.0

    for bad_val in (-1, True, False, 1.5):
        with pytest.raises(ValueError):
            estimate_jev_cost_usd(input_tokens=bad_val)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            estimate_jev_cost_usd(input_tokens=10, output_tokens=bad_val)  # type: ignore[arg-type]


def test_pool_scheduler_check_budget_uses_jev_default_cost(tmp_path: Path) -> None:
    sched = PoolScheduler(tmp_path / "jev_default_budget.db", paid_budget_usd=0.0001)
    try:
        # 0.0001 covers DEFAULT_TIER3_ESTIMATED_COST_USD (0.000084), not legacy 0.01.
        sched.check_budget(3)
    finally:
        sched.close()

    sched_low = PoolScheduler(tmp_path / "jev_low_budget.db", paid_budget_usd=0.00005)
    try:
        with pytest.raises(BudgetExhaustedError):
            sched_low.check_budget(3)
    finally:
        sched_low.close()


def test_pool_scheduler_budget_ledger_commit_rollback_and_input_tokens(
    tmp_path: Path,
) -> None:
    sched = PoolScheduler(tmp_path / "ledger_ops.db", paid_budget_usd=0.01)
    try:
        scope = sched.budget_scope_key
        assert sched.execute("w1", "https://api.example.test", 3, lambda: "ok") == "ok"
        assert sched.budget_ledger.current_spend(scope) == pytest.approx(
            DEFAULT_TIER3_ESTIMATED_COST_USD
        )
        assert sched.remaining_paid_budget_usd == pytest.approx(
            0.01 - DEFAULT_TIER3_ESTIMATED_COST_USD
        )

        # Runtime failure rolls back reservation (zero additional spend committed).
        with pytest.raises(RuntimeError, match="transient failure"):
            sched.execute(
                "w2",
                "https://api.example.test",
                3,
                lambda: (_ for _ in ()).throw(RuntimeError("transient failure")),
                estimated_cost_usd=0.002,
            )
        assert sched.budget_ledger.current_spend(scope) == pytest.approx(
            DEFAULT_TIER3_ESTIMATED_COST_USD
        )

        # TerminalUIError also rolls back reservation.
        with pytest.raises(PermissionDeniedError):
            sched.execute(
                "w3",
                "https://api.example.test",
                3,
                lambda: (_ for _ in ()).throw(PermissionDeniedError("denied")),
                estimated_cost_usd=0.002,
            )
        assert sched.budget_ledger.current_spend(scope) == pytest.approx(
            DEFAULT_TIER3_ESTIMATED_COST_USD
        )

        # input_tokens charges exact jev-1.16.0 estimate via BudgetLedger.
        expected_tok_cost = estimate_jev_cost_usd(10_000)
        sched.execute(
            "w4",
            "https://api.example.test",
            3,
            lambda: "vision",
            input_tokens=10_000,
        )
        assert sched.budget_ledger.current_spend(scope) == pytest.approx(
            DEFAULT_TIER3_ESTIMATED_COST_USD + expected_tok_cost
        )

        stats = sched.stats()
        assert stats["budget_backend"] == "BudgetLedger"
        assert stats["budget_scope_key"] == scope
        assert stats["jev_pricing_model"] == "jev-1.16.0"
        assert stats["jev_pricing_tier"] == "TypeSafe Std 2027"
        assert stats["jev_input_usd_per_1m_tokens"] == 0.042
        assert stats["jev_output_usd_per_1m_tokens"] == 0.0
        assert stats["jev_hosted_api"] is True
        assert stats["jev_measured_latency_ms"] == {
            "text_p50": JEV_MEASURED_TEXT_P50_MS,
            "vision_p50": JEV_MEASURED_VISION_P50_MS,
            "vision_p95": JEV_MEASURED_VISION_P95_MS,
        }
    finally:
        sched.close()


def test_pool_scheduler_shared_external_budget_ledger_lifecycle(tmp_path: Path) -> None:
    shared_ledger = BudgetLedger(tmp_path / "shared_budget.sqlite")
    try:
        scope = "cul:tier3:shared-jev"
        shared_ledger.set_cap(scope, 0.001)
        sched_a = PoolScheduler(
            tmp_path / "sched_a.db",
            budget_ledger=shared_ledger,
            budget_scope_key=scope,
        )
        sched_b = PoolScheduler(
            tmp_path / "sched_b.db",
            budget_ledger=shared_ledger,
            budget_scope_key=scope,
        )
        try:
            sched_a.execute(
                "wa",
                "https://shared.example.test",
                3,
                lambda: "a",
                estimated_cost_usd=0.0006,
            )
            assert sched_b.remaining_paid_budget_usd == pytest.approx(0.0004)
            with pytest.raises(BudgetExhaustedError):
                sched_b.execute(
                    "wb",
                    "https://shared.example.test",
                    3,
                    lambda: "b",
                    estimated_cost_usd=0.0005,
                )
        finally:
            sched_a.close()
            sched_b.close()

        # Closing schedulers must NOT close the externally owned BudgetLedger.
        assert shared_ledger.current_spend(scope) == pytest.approx(0.0006)
        snap = shared_ledger.snapshot(scope)
        assert snap.available_usd == pytest.approx(0.0004)
    finally:
        shared_ledger.close()


def test_pool_scheduler_memory_mode_budget_ledger_cleanup() -> None:
    sched = PoolScheduler(":memory:", paid_budget_usd=0.001)
    try:
        sched.execute(
            "mem-w1",
            "https://mem.example.test",
            3,
            lambda: "mem-ok",
            estimated_cost_usd=0.0002,
        )
        assert sched.remaining_paid_budget_usd == pytest.approx(0.0008)
        temp_dir_ref = sched._budget_temp_dir
        assert temp_dir_ref is not None
        temp_dir_path = Path(temp_dir_ref.name)
    finally:
        sched.close()
    assert not temp_dir_path.exists()


# ---------------------------------------------------------------------------
# Section 8: Zero Invented Static Caps (Dynamic Unlimited Defaults)
# ---------------------------------------------------------------------------


def test_dynamic_unlimited_defaults_and_host_headroom_probe(tmp_path: Path) -> None:
    sched = PoolScheduler(tmp_path / "unlimited_default.db")
    try:
        stats = sched.stats()
        assert stats["surface_capacity"] == {
            SURFACE_DESKTOP_HDESK: None,
            SURFACE_DESKTOP_WATCHABLE_VD: None,
            SURFACE_BROWSER_TAB_GROUP: None,
        }
        headroom = stats["host_headroom"]
        assert isinstance(headroom, dict)
        assert "cpu_count" in headroom
        assert "ram_total_bytes" in headroom
        assert "ram_available_bytes" in headroom
        assert headroom == probe_live_host_headroom() or headroom["cpu_count"] == probe_live_host_headroom()["cpu_count"]
    finally:
        sched.close()

    # Explicit large capacities are honored verbatim without downward clamping.
    sched_large = PoolScheduler(
        tmp_path / "large_caps.db",
        desktop_hdesk_slots=64,
        desktop_watchable_vd_slots=64,
        browser_tab_group_slots=64,
    )
    try:
        assert sched_large.stats()["surface_capacity"] == {
            SURFACE_DESKTOP_HDESK: 64,
            SURFACE_DESKTOP_WATCHABLE_VD: 64,
            SURFACE_BROWSER_TAB_GROUP: 64,
        }
    finally:
        sched_large.close()


def test_24_concurrent_heterogeneous_slots_without_static_cap(
    tmp_path: Path,
    element_store: ElementStore,
    bus_bridge: StigmergicBusBridge,
) -> None:
    sched = PoolScheduler(tmp_path / "pool_24_dynamic.db")
    try:
        choreographer = bus_bridge.create_swarm_choreographer(
            sched,
            element_store,
            max_workers=None,
        )
        assert isinstance(choreographer, SwarmChoreographer)
        barrier = threading.Barrier(24)

        def _make_action(idx: int) -> Any:
            def _action(ctx: ChoreographyContext) -> dict[str, Any]:
                barrier.wait(timeout=10.0)
                return {"idx": idx, "lane": ctx.lane_id}

            return _action

        graph = ChoreographyGraph()
        for i in range(12):
            graph.add_node(
                ChoreographyNode(
                    node_id=f"dyn_desk_{i}",
                    lane_id=f"dyn_lane_desk_{i}",
                    surface=SurfaceSpec(
                        surface_kind=SURFACE_DESKTOP_HDESK,
                        surface_id=f"hdesk://dyn-desktop-{i}",
                        app_origin=f"app://dyn-desk-{i}.example.test",
                    ),
                    action=_make_action(i),
                    timeout_s=15.0,
                )
            )
            graph.add_node(
                ChoreographyNode(
                    node_id=f"dyn_browser_{i}",
                    lane_id=f"dyn_lane_browser_{i}",
                    surface=SurfaceSpec(
                        surface_kind=SURFACE_BROWSER_TAB_GROUP,
                        surface_id=f"tab_group://dyn-group-{i}/tab-0",
                        app_origin=f"https://dyn-tab-{i}.example.test",
                    ),
                    action=_make_action(12 + i),
                    timeout_s=15.0,
                )
            )

        report = choreographer.execute_graph(graph, run_id="run-24-dynamic")
        assert report.status == "COMMITTED"
        assert len(report.node_results) == len(graph.nodes)
        assert report.peak_concurrent_slots >= 24
        assert report.peak_concurrent_desktops >= 12
        assert report.peak_concurrent_browser_groups >= 12
        assert report.focus_collision_count == 0
        assert report.clipboard_collision_count == 0
        assert report.honesty_label == "unit_verified"

        stats = sched.stats()
        assert all(count == 0 for count in stats["surface_in_use"].values())
        assert stats["clipboard_in_use"] == 0
    finally:
        sched.close()

    # Explicit max_workers=64 is stored verbatim without downward clamping.
    sched_64 = PoolScheduler(tmp_path / "pool_64.db")
    try:
        ch_64 = bus_bridge.create_swarm_choreographer(
            sched_64, element_store, max_workers=64
        )
        assert ch_64._max_workers == 64
    finally:
        sched_64.close()


def test_pool_scheduler_paid_spent_usd_reconciliation_compat(tmp_path: Path) -> None:
    sched = PoolScheduler(tmp_path / "reconcile.db", paid_budget_usd=0.10)
    try:
        scope = sched.budget_scope_key
        sched.execute(
            "w-est",
            "https://reconcile.example.test",
            3,
            lambda: "ok",
            estimated_cost_usd=0.01,
        )
        assert sched.stats()["paid_spent_usd"] == pytest.approx(0.01)
        assert sched.budget_ledger.current_spend(scope) == pytest.approx(0.01)

        # Positive reconciliation (mirrors CulModalityRouter actual > estimated).
        with sched._budget_lock:
            sched._paid_spent_usd = max(0.0, sched._paid_spent_usd + 0.04)
        assert sched.stats()["paid_spent_usd"] == pytest.approx(0.05)
        assert sched.remaining_paid_budget_usd == pytest.approx(0.05)
        assert sched.budget_ledger.current_spend(scope) == pytest.approx(0.05)

        # Negative reconciliation refund (actual < estimated).
        with sched._budget_lock:
            sched._paid_spent_usd = max(0.0, sched._paid_spent_usd - 0.03)
        assert sched.stats()["paid_spent_usd"] == pytest.approx(0.02)
        assert sched.remaining_paid_budget_usd == pytest.approx(0.08)

        # Subsequent positive delta first offsets negative adjustment without double-charging ledger.
        with sched._budget_lock:
            sched._paid_spent_usd = max(0.0, sched._paid_spent_usd + 0.02)
        assert sched.stats()["paid_spent_usd"] == pytest.approx(0.04)
        assert sched.remaining_paid_budget_usd == pytest.approx(0.06)
        assert sched.budget_ledger.current_spend(scope) == pytest.approx(0.05)
    finally:
        sched.close()

