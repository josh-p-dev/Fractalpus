"""Behavioral fault-injection tests for transactional visual assertions & rollback in SwarmChoreographer."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID, estimate_hosted_jev_cost_usd
from fractalpus.cul.element_store import ElementStore
from fractalpus.cul.jev_vision_pyramid import (
    compute_dhash_64,
    encode_png_rgb,
    load_png_rgb,
)
from fractalpus.cul.pool_scheduler import PoolScheduler, SURFACE_DESKTOP_HDESK
from fractalpus.cul.swarm_choreographer import (
    CheckpointSnapshot,
    ChoreographyContext,
    ChoreographyGraph,
    ChoreographyNode,
    SurfaceSpec,
    SwarmChoreographer,
    VisualAssertionSpec,
)
from fractalpus.stigmergic_bus_bridge import StigmergicBusBridge


def _make_clean_png(width: int = 64, height: int = 64) -> bytes:
    """Create a deterministic horizontal gradient PNG in memory (no modal)."""
    rgb = bytearray(width * height * 3)
    for y in range(height):
        for x in range(width):
            idx = (y * width + x) * 3
            rgb[idx] = int((x / max(1, width - 1)) * 255)
            rgb[idx + 1] = 180
            rgb[idx + 2] = int((y / max(1, height - 1)) * 200)
    return encode_png_rgb(width, height, bytes(rgb))


def _make_modal_png(width: int = 64, height: int = 64) -> bytes:
    """Create a visually distinct error-modal PNG with inverted gradient & center box."""
    rgb = bytearray(width * height * 3)
    for y in range(height):
        for x in range(width):
            idx = (y * width + x) * 3
            in_modal = 12 <= x < width - 12 and 12 <= y < height - 12
            if in_modal:
                rgb[idx] = 240
                rgb[idx + 1] = 240
                rgb[idx + 2] = 240
            else:
                rgb[idx] = int(((width - 1 - x) / max(1, width - 1)) * 255)
                rgb[idx + 1] = 30
                rgb[idx + 2] = 30
    return encode_png_rgb(width, height, bytes(rgb))


def _make_deps(tmp_path: Path) -> tuple[PoolScheduler, ElementStore, StigmergicBusBridge]:
    scheduler = PoolScheduler(tmp_path / "scheduler.db")
    store = ElementStore(tmp_path / "elements.db")
    bus = StigmergicBusBridge(tmp_path / "ops", enabled=True, use_jev=False)
    return scheduler, store, bus


def _surface(surface_id: str, origin: str = "app://test") -> SurfaceSpec:
    return SurfaceSpec(
        surface_kind=SURFACE_DESKTOP_HDESK,
        surface_id=surface_id,
        app_origin=origin,
    )


def test_backward_compatibility_without_visual_assertions(tmp_path: Path) -> None:
    scheduler, store, bus = _make_deps(tmp_path)
    choreo = SwarmChoreographer(scheduler, store, bus)
    executed: list[str] = []

    graph = ChoreographyGraph()
    graph.add_node(
        ChoreographyNode(
            node_id="step_a",
            lane_id="lane_a",
            surface=_surface("hdesk://a"),
            action=lambda ctx: executed.append("step_a") or {"ok": True},
        )
    )
    graph.add_node(
        ChoreographyNode(
            node_id="step_b",
            lane_id="lane_b",
            surface=_surface("hdesk://b"),
            depends_on=("step_a",),
            action=lambda ctx: executed.append("step_b") or {"ok": True},
        )
    )

    report = choreo.execute_graph(graph, run_id="run-compat")
    assert report.status == "COMMITTED"
    assert executed == ["step_a", "step_b"]
    assert report.visual_assertion_receipts == ()
    assert report.rollback_receipts == ()
    assert report.rolled_back_nodes == ()


def test_pre_assertion_modal_aborts_under_100ms_and_rolls_back_lifo(
    tmp_path: Path,
) -> None:
    scheduler, store, bus = _make_deps(tmp_path)
    choreo = SwarmChoreographer(scheduler, store, bus)

    modal_png = _make_modal_png()
    modal_dhash = compute_dhash_64(modal_png)
    rollback_order: list[str] = []
    captured_states: dict[str, dict[str, Any]] = {}
    actions_ran: list[str] = []

    def make_rollback(name: str):
        def _rb(cp: CheckpointSnapshot, exc: BaseException | None) -> None:
            rollback_order.append(name)
            captured_states[name] = dict(cp.state_snapshot)

        return _rb

    def action_a(ctx: ChoreographyContext) -> dict[str, Any]:
        actions_ran.append("node_a")
        ctx.record_state("draft_saved", True)
        return {"draft_id": "d-1"}

    def action_b(ctx: ChoreographyContext) -> dict[str, Any]:
        actions_ran.append("node_b")
        return {"submitted": True}

    def action_c(ctx: ChoreographyContext) -> dict[str, Any]:
        actions_ran.append("node_c")
        return {"downstream_done": True}

    graph = ChoreographyGraph()
    graph.add_node(
        ChoreographyNode(
            node_id="node_a",
            lane_id="lane_1",
            surface=_surface("hdesk://lane1"),
            action=action_a,
            rollback=make_rollback("node_a"),
        )
    )
    graph.add_node(
        ChoreographyNode(
            node_id="node_b",
            lane_id="lane_1",
            surface=_surface("hdesk://lane1"),
            depends_on=("node_a",),
            action=action_b,
            rollback=make_rollback("node_b"),
            pre_visual_assertion=VisualAssertionSpec(
                forbidden_dhashes=(modal_dhash,),
                forbidden_max_distance=6,
                capture_frame=lambda _ctx: modal_png,
                label="reject_error_modal_before_submit",
            ),
        )
    )
    graph.add_node(
        ChoreographyNode(
            node_id="node_c",
            lane_id="lane_2",
            surface=_surface("hdesk://lane2"),
            depends_on=("node_b",),
            action=action_c,
        )
    )

    report = choreo.execute_graph(graph, run_id="run-pre-modal")

    assert report.status == "ROLLED_BACK"
    assert actions_ran == ["node_a"]
    assert report.node_results["node_c"].status == "SKIPPED_UPSTREAM_FAILED"
    assert rollback_order == ["node_b", "node_a"]
    assert captured_states["node_a"] == {"draft_saved": True}

    failed_receipts = [r for r in report.visual_assertion_receipts if not r.passed]
    assert len(failed_receipts) == 1
    receipt = failed_receipts[0]
    assert receipt.phase == "pre"
    assert receipt.check_mode == "forbidden_signature"
    assert receipt.matched_forbidden_dhash == modal_dhash
    assert receipt.abort_latency_ms is not None
    assert receipt.abort_latency_ms < 100.0

    assert len(report.rollback_receipts) == 2
    assert [r.node_id for r in report.rollback_receipts] == ["node_b", "node_a"]
    assert all(r.status == "ROLLED_BACK" for r in report.rollback_receipts)


def test_post_assertion_dhash_drift_aborts_and_rolls_back(tmp_path: Path) -> None:
    scheduler, store, bus = _make_deps(tmp_path)
    choreo = SwarmChoreographer(scheduler, store, bus)

    clean_png = _make_clean_png()
    modal_png = _make_modal_png()
    clean_dhash = compute_dhash_64(clean_png)

    rolled_back: list[str] = []
    downstream_ran = False

    def action_a(ctx: ChoreographyContext) -> dict[str, Any]:
        ctx.record_state("temp_file", "pending")
        return {"ok": True}

    def action_b(_ctx: ChoreographyContext) -> dict[str, Any]:
        nonlocal downstream_ran
        downstream_ran = True
        return {"ok": True}

    graph = ChoreographyGraph()
    graph.add_node(
        ChoreographyNode(
            node_id="node_a",
            lane_id="lane_a",
            surface=_surface("hdesk://a"),
            action=action_a,
            rollback=lambda cp, exc: rolled_back.append(cp.node_id),
            post_visual_assertion=VisualAssertionSpec(
                expected_dhash=clean_dhash,
                max_dhash_distance=4,
                capture_frame=lambda _ctx: modal_png,
                label="expect_clean_screen_after_action",
            ),
        )
    )
    graph.add_node(
        ChoreographyNode(
            node_id="node_b",
            lane_id="lane_b",
            surface=_surface("hdesk://b"),
            depends_on=("node_a",),
            action=action_b,
        )
    )

    report = choreo.execute_graph(graph, run_id="run-post-drift")

    assert report.status == "ROLLED_BACK"
    assert not downstream_ran
    assert report.node_results["node_b"].status == "SKIPPED_UPSTREAM_FAILED"
    assert rolled_back == ["node_a"]

    failed = [r for r in report.visual_assertion_receipts if not r.passed]
    assert len(failed) == 1
    assert failed[0].phase == "post"
    assert failed[0].check_mode == "local_dhash"
    assert failed[0].abort_latency_ms is not None
    assert failed[0].abort_latency_ms < 100.0


def test_post_assertion_min_dhash_distance_catches_stuck_screen(tmp_path: Path) -> None:
    scheduler, store, bus = _make_deps(tmp_path)
    choreo = SwarmChoreographer(scheduler, store, bus)

    clean_png = _make_clean_png()
    clean_dhash = compute_dhash_64(clean_png)

    graph = ChoreographyGraph()
    graph.add_node(
        ChoreographyNode(
            node_id="stuck_node",
            lane_id="lane_a",
            surface=_surface("hdesk://a"),
            action=lambda _ctx: {"clicked": True},
            rollback=lambda _cp, _exc: None,
            post_visual_assertion=VisualAssertionSpec(
                expected_dhash=clean_dhash,
                min_dhash_distance=4,
                capture_frame=lambda _ctx: clean_png,
            ),
        )
    )

    report = choreo.execute_graph(graph, run_id="run-stuck")
    assert report.status == "ROLLED_BACK"
    assert len(report.visual_assertion_receipts) == 1
    assert "dhash_distance_below_min" in (
        report.visual_assertion_receipts[0].failure_reason or ""
    )


def test_jev_noul_redacts_sensitive_regions_and_rolls_back_on_low_score(
    tmp_path: Path,
) -> None:
    scheduler, store, bus = _make_deps(tmp_path)
    clean_png = _make_clean_png(64, 64)
    seen_payloads: list[dict[str, Any]] = []

    def fake_ask_pack(state, questions, **kwargs):
        asset_bytes = kwargs["assets"]["frame.png"]
        w, h, rgb = load_png_rgb(asset_bytes, force_stdlib=True)
        seen_payloads.append(
            {
                "model": kwargs.get("model"),
                "width": w,
                "height": h,
                "rgb": rgb,
                "enable_images": kwargs.get("enable_images"),
            }
        )
        return SimpleNamespace(
            status="ok",
            answer={"visual_ok": 0.15},
            call_id="jev-call-test-001",
            input_tokens=1500,
            output_tokens=10,
        )

    choreo = SwarmChoreographer(scheduler, store, bus, jev_ask_pack=fake_ask_pack)
    rolled_back: list[str] = []

    graph = ChoreographyGraph()
    graph.add_node(
        ChoreographyNode(
            node_id="guarded",
            lane_id="lane_a",
            surface=_surface("hdesk://a"),
            action=lambda _ctx: {"ok": True},
            rollback=lambda cp, _exc: rolled_back.append(cp.node_id),
            post_visual_assertion=VisualAssertionSpec(
                sensitive_regions=((8, 8, 16, 16),),
                jev_noul_prompt="Is the main workspace free of error modals?",
                jev_noul_min_score=0.70,
                capture_frame=lambda _ctx: clean_png,
            ),
        )
    )

    report = choreo.execute_graph(graph, run_id="run-jev-redaction")
    assert report.status == "ROLLED_BACK"
    assert rolled_back == ["guarded"]

    assert len(seen_payloads) == 1
    payload = seen_payloads[0]
    assert payload["model"] == HOSTED_JEV_MODEL_ID
    assert payload["enable_images"] is True

    # Verify pixel inside redacted box (12, 12) is #000000 while outside (0, 0) is preserved.
    w = payload["width"]
    rgb = payload["rgb"]
    redacted_idx = (12 * w + 12) * 3
    assert rgb[redacted_idx : redacted_idx + 3] == b"\x00\x00\x00"
    outside_idx = 0
    assert rgb[outside_idx : outside_idx + 3] != b"\x00\x00\x00"

    receipt = report.visual_assertion_receipts[0]
    assert receipt.check_mode == "jev_noul"
    assert receipt.redacted_region_count == 1
    assert receipt.jev_call_id == "jev-call-test-001"
    assert receipt.jev_noul_score == pytest.approx(0.15)
    assert receipt.estimated_cost_usd == estimate_hosted_jev_cost_usd(1500, 10)
    assert receipt.abort_latency_ms is not None
    assert receipt.abort_latency_ms < 100.0


def test_jev_unkeyed_deterministic_fallback_modes(tmp_path: Path) -> None:
    scheduler, store, bus = _make_deps(tmp_path)
    clean_png = _make_clean_png(32, 32)

    def unkeyed_ask_pack(state, questions, **kwargs):
        return SimpleNamespace(
            status="unavailable",
            answer=None,
            call_id=None,
            input_tokens=None,
            output_tokens=None,
        )

    choreo = SwarmChoreographer(scheduler, store, bus, jev_ask_pack=unkeyed_ask_pack)

    # Default jev_fail_closed=False falls back deterministically to pass.
    graph_open = ChoreographyGraph()
    graph_open.add_node(
        ChoreographyNode(
            node_id="fallback_pass",
            lane_id="lane_a",
            surface=_surface("hdesk://a"),
            action=lambda _ctx: {"ok": True},
            post_visual_assertion=VisualAssertionSpec(
                jev_noul_prompt="No error modal?",
                jev_fail_closed=False,
                capture_frame=lambda _ctx: clean_png,
            ),
        )
    )
    report_open = choreo.execute_graph(graph_open, run_id="run-fallback-open")
    assert report_open.status == "COMMITTED"
    assert report_open.visual_assertion_receipts[0].check_mode == "jev_fallback"
    assert report_open.visual_assertion_receipts[0].passed is True

    # Opt-in jev_fail_closed=True fails closed and rolls back.
    graph_closed = ChoreographyGraph()
    graph_closed.add_node(
        ChoreographyNode(
            node_id="fallback_fail",
            lane_id="lane_a",
            surface=_surface("hdesk://a"),
            action=lambda _ctx: {"ok": True},
            rollback=lambda _cp, _exc: None,
            post_visual_assertion=VisualAssertionSpec(
                jev_noul_prompt="No error modal?",
                jev_fail_closed=True,
                capture_frame=lambda _ctx: clean_png,
            ),
        )
    )
    report_closed = choreo.execute_graph(graph_closed, run_id="run-fallback-closed")
    assert report_closed.status == "ROLLED_BACK"
    assert report_closed.visual_assertion_receipts[0].check_mode == "jev_fallback"
    assert report_closed.visual_assertion_receipts[0].passed is False


def test_matching_visual_pre_and_post_assertions_commit(tmp_path: Path) -> None:
    scheduler, store, bus = _make_deps(tmp_path)
    choreo = SwarmChoreographer(scheduler, store, bus)

    clean_png = _make_clean_png()
    modal_png = _make_modal_png()
    clean_dhash = compute_dhash_64(clean_png)
    modal_dhash = compute_dhash_64(modal_png)

    graph = ChoreographyGraph()
    graph.add_node(
        ChoreographyNode(
            node_id="verified_step",
            lane_id="lane_a",
            surface=_surface("hdesk://a"),
            action=lambda _ctx: {"ok": True},
            pre_visual_assertion=VisualAssertionSpec(
                expected_dhash=clean_dhash,
                max_dhash_distance=2,
                forbidden_dhashes=(modal_dhash,),
                capture_frame=lambda _ctx: clean_png,
            ),
            post_visual_assertion=VisualAssertionSpec(
                expected_dhash=clean_dhash,
                max_dhash_distance=2,
                capture_frame=lambda _ctx: clean_png,
            ),
        )
    )

    report = choreo.execute_graph(graph, run_id="run-commit-verified")
    assert report.status == "COMMITTED"
    assert len(report.visual_assertion_receipts) == 2
    assert all(r.passed for r in report.visual_assertion_receipts)
    assert report.rollback_receipts == ()


def test_require_frame_fails_closed_when_missing(tmp_path: Path) -> None:
    scheduler, store, bus = _make_deps(tmp_path)
    choreo = SwarmChoreographer(scheduler, store, bus)

    graph = ChoreographyGraph()
    graph.add_node(
        ChoreographyNode(
            node_id="needs_frame",
            lane_id="lane_a",
            surface=_surface("hdesk://a"),
            action=lambda _ctx: {"ok": True},
            rollback=lambda _cp, _exc: None,
            pre_visual_assertion=VisualAssertionSpec(
                require_frame=True,
                capture_frame=lambda _ctx: None,
            ),
        )
    )

    report = choreo.execute_graph(graph, run_id="run-missing-frame")
    assert report.status == "ROLLED_BACK"
    assert report.visual_assertion_receipts[0].check_mode == "skipped_no_frame"
    assert report.visual_assertion_receipts[0].failure_reason == "missing_frame"
