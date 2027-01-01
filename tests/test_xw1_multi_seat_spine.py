"""Behavioral tests for XW-1 Unified Multi-Seat Spine (Issue #7502, Epic #7496)."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.desktop_pool.chrome_profile_pool import ChromeProfilePool
from fractalpus.ghost_hands.hardware_choreographer import (
    STAGE_B_PAUSED,
    ChoreographyStatus,
    ChoreographyStep,
    HardwareInputKind,
    PerceptualFrame,
    StageBPausedError,
)
from fractalpus.ghost_hands.multi_seat_spine import (
    MultiSeatSpine,
    SpineTaskSpec,
)
from fractalpus.ghost_hands.orchestrator import (
    GhostHandsOrchestrator,
    OrchestratorConfig,
    dispatch_orchestrator,
)
from fractalpus.runtime.headroom_broker import (
    CrossProjectHeadroomBroker,
    MachineHeadroomSample,
)
from fractalpus.world_fabric.shared_grounding_cache import SharedGroundingCache


def _make_toggle_observer(label: str):
    state = {"tick": 0}

    def observe() -> PerceptualFrame:
        state["tick"] += 1
        payload = (b"\x00" * 64) if state["tick"] % 2 == 1 else (b"\xff" * 64)
        return PerceptualFrame(payload=payload, label=label, width=8, height=2)

    return observe


def _noop_dispatch(_step: ChoreographyStep) -> None:
    return None


def _make_spine(tmp_path: Path) -> MultiSeatSpine:
    broker = CrossProjectHeadroomBroker(
        state_file=tmp_path / "headroom_state.json",
        headroom_sampler=lambda windows: MachineHeadroomSample(
            cpu_pct=15.0,
            ram_pct=35.0,
            ram_available_mb=16384.0,
            ram_total_mb=32768.0,
            source="unit_test",
            timestamp=1700000000.0,
            active_429_windows=tuple(windows),
        ),
    )
    pool = ChromeProfilePool(profile_root=tmp_path / "profiles", headroom_broker=broker)
    cache = SharedGroundingCache()
    return MultiSeatSpine(profile_pool=pool, grounding_cache=cache)


def test_shared_grounding_cache_reuse_across_seats(tmp_path: Path) -> None:
    """Seat A populates a grounding box; Seat B reuses it as a cross-agent hit."""
    spine = _make_spine(tmp_path)
    step = ChoreographyStep(
        step_id="click-submit",
        kind=HardwareInputKind.MOUSE_CLICK,
        params={"x": 100, "y": 200},
    )

    spec_a = SpineTaskSpec(
        seat_id="seat-a",
        agent_id="agent-a",
        surface_id="browser-main",
        steps=(step,),
        tab_group_label="group-a",
        grounding_box_id="submit-btn",
        grounding_bbox=(80, 180, 40, 24),
        grounding_label="Submit",
    )
    receipt_a = spine.run_seat(spec_a, observe=_make_toggle_observer("a"), dispatch=_noop_dispatch)
    assert receipt_a.ok is True
    assert receipt_a.grounding_hit is False
    assert receipt_a.grounding_cross_agent_reuse is False
    assert receipt_a.lease_released is True
    assert receipt_a.tab_group_id is not None
    assert len(receipt_a.perceptual_deltas) == 1
    assert receipt_a.perceptual_deltas[0].passed is True

    spec_b = SpineTaskSpec(
        seat_id="seat-b",
        agent_id="agent-b",
        surface_id="browser-main",
        steps=(step,),
        grounding_box_id="submit-btn",
    )
    receipt_b = spine.run_seat(spec_b, observe=_make_toggle_observer("b"), dispatch=_noop_dispatch)
    assert receipt_b.ok is True
    assert receipt_b.grounding_hit is True
    assert receipt_b.grounding_cross_agent_reuse is True
    assert receipt_b.lease_released is True

    snap = spine.grounding_cache.snapshot()
    assert snap.cross_agent_reuse_hits >= 1
    assert spine.profile_pool.snapshot()["active_lease_count"] == 0


def test_canon_law_1_rejects_banned_driver_and_command(tmp_path: Path) -> None:
    """Banned shortcut drivers and commands are rejected before lease acquisition."""
    spine = _make_spine(tmp_path)
    bad_driver_spec = SpineTaskSpec(
        seat_id="seat-cdp",
        agent_id="agent-cdp",
        surface_id="browser-cdp",
        input_driver="cdp",
        steps=(ChoreographyStep(step_id="s1", kind=HardwareInputKind.MOUSE_CLICK),),
    )
    r_driver = spine.run_seat(bad_driver_spec, observe=_make_toggle_observer("cdp"), dispatch=_noop_dispatch)
    assert r_driver.ok is False
    assert r_driver.status == ChoreographyStatus.REJECTED_BYPASS.value
    assert r_driver.lease_id is None
    assert any("cdp" in rule for rule in r_driver.matched_rules)

    bad_cmd_spec = SpineTaskSpec(
        seat_id="seat-bpy",
        agent_id="agent-bpy",
        surface_id="blender",
        steps=(
            ChoreographyStep(
                step_id="s2",
                kind=HardwareInputKind.KEY_PRESS,
                command="blender --background --python render.py",
            ),
        ),
    )
    r_cmd = spine.run_seat(bad_cmd_spec, observe=_make_toggle_observer("bpy"), dispatch=_noop_dispatch)
    assert r_cmd.ok is False
    assert r_cmd.status == ChoreographyStatus.REJECTED_BYPASS.value
    assert "headless_background" in r_cmd.matched_rules
    assert spine.profile_pool.snapshot()["active_lease_count"] == 0


def test_stage_b_paused_blocked(tmp_path: Path) -> None:
    """Stage B (#5610) cannot be enabled on spine init or per-seat spec."""
    assert STAGE_B_PAUSED is True
    with pytest.raises(StageBPausedError):
        MultiSeatSpine(
            profile_pool=ChromeProfilePool(profile_root=tmp_path / "p"),
            stage="stage_b",
        )

    spine = _make_spine(tmp_path)
    spec = SpineTaskSpec(
        seat_id="seat-b-stage",
        agent_id="agent-b",
        surface_id="surf",
        stage="stage_b",
    )
    receipt = spine.run_seat(spec, observe=_make_toggle_observer("sb"), dispatch=_noop_dispatch)
    assert receipt.ok is False
    assert receipt.status == ChoreographyStatus.STAGE_B_PAUSED.value
    assert receipt.lease_id is None


def test_tier_b_pause_isolation_across_seats(tmp_path: Path) -> None:
    """Pausing Seat A's persisted profile dir blocks Seat A but never affects Seat B."""
    spine = _make_spine(tmp_path)
    profile_a = tmp_path / "profiles" / "profile-seat-a"
    profile_b = tmp_path / "profiles" / "profile-seat-b"

    # Acquire Seat A long enough to persist a Tier-B pause flag, then release.
    acq_a = spine.profile_pool.acquire_profile(
        "agent-a",
        requested_profile_dir=profile_a,
        cleanup_temp_dir=False,
    )
    assert acq_a.admitted and acq_a.lease is not None
    pause_res = spine.pause_seat_tier_b(
        acq_a.lease.lease_id,
        reason="CAPTCHA challenge",
        category="captcha",
    )
    assert pause_res["ok"] is True
    spine.profile_pool.release_profile(acq_a.lease.lease_id)

    dispatched: list[str] = []

    def _track_dispatch(seat_label: str):
        def _dispatch(_step: ChoreographyStep) -> None:
            dispatched.append(seat_label)

        return _dispatch

    step = ChoreographyStep(step_id="type-ok", kind=HardwareInputKind.KEY_PRESS)
    spec_a = SpineTaskSpec(
        seat_id="seat-a",
        agent_id="agent-a",
        surface_id="surf-a",
        steps=(step,),
        requested_profile_dir=profile_a,
        cleanup_temp_dir=False,
    )
    spec_b = SpineTaskSpec(
        seat_id="seat-b",
        agent_id="agent-b",
        surface_id="surf-b",
        steps=(step,),
        requested_profile_dir=profile_b,
        cleanup_temp_dir=False,
    )

    report = spine.run_batch(
        [spec_a, spec_b],
        observe_factory=lambda s: _make_toggle_observer(s.seat_id),
        dispatch_factory=lambda s: _track_dispatch(s.seat_id),
    )
    by_seat = {r.seat_id: r for r in report.seat_receipts}
    assert by_seat["seat-a"].tier_b_paused is True
    assert by_seat["seat-a"].status == "paused_tier_b"
    assert by_seat["seat-a"].lease_released is True
    assert "seat-a" not in dispatched

    assert by_seat["seat-b"].ok is True
    assert by_seat["seat-b"].tier_b_paused is False
    assert "seat-b" in dispatched
    assert report.paused_count == 1
    assert report.succeeded_count == 1
    assert spine.profile_pool.snapshot()["active_lease_count"] == 0


def test_lease_released_on_dispatch_error(tmp_path: Path) -> None:
    """When hardware dispatch raises, the seat returns an error receipt and releases its lease."""
    spine = _make_spine(tmp_path)

    def _boom(_step: ChoreographyStep) -> None:
        raise RuntimeError("hardware input fault")

    spec = SpineTaskSpec(
        seat_id="seat-err",
        agent_id="agent-err",
        surface_id="surf-err",
        steps=(ChoreographyStep(step_id="fail", kind=HardwareInputKind.MOUSE_CLICK),),
    )
    receipt = spine.run_seat(spec, observe=_make_toggle_observer("err"), dispatch=_boom)
    assert receipt.ok is False
    assert receipt.status == ChoreographyStatus.ERROR.value
    assert receipt.lease_released is True
    assert spine.profile_pool.snapshot()["active_lease_count"] == 0


def test_orchestrator_wiring_end_to_end(tmp_path: Path) -> None:
    """GhostHandsOrchestrator exposes and executes MultiSeatSpine end-to-end."""
    spine = _make_spine(tmp_path)
    orch = GhostHandsOrchestrator(
        config=OrchestratorConfig(repo_root=str(tmp_path)),
        spine=spine,
    )
    assert "multi_seat_spine" in orch.status()["wired_modules"]

    specs = (
        SpineTaskSpec(
            seat_id="orch-1",
            agent_id="agent-1",
            surface_id="orch-surf",
            steps=(ChoreographyStep(step_id="s1", kind=HardwareInputKind.MOUSE_CLICK),),
        ),
        SpineTaskSpec(
            seat_id="orch-2",
            agent_id="agent-2",
            surface_id="orch-surf",
            steps=(ChoreographyStep(step_id="s2", kind=HardwareInputKind.KEY_PRESS),),
        ),
    )
    report = orch.run_multi_seat_spine(
        specs,
        observe_factory=lambda s: _make_toggle_observer(s.seat_id),
        dispatch_factory=lambda _s: _noop_dispatch,
    )
    assert report.ok is True
    assert report.seat_count == 2
    assert report.succeeded_count == 2
    assert report.stage_b_paused is True
    payload = report.to_dict()
    assert payload["pool_snapshot"]["active_lease_count"] == 0

    dispatched = dispatch_orchestrator(
        "multi-seat-spine",
        repo_root=str(tmp_path),
        spine=spine,
        specs=specs[:1],
        observe_factory=lambda s: _make_toggle_observer(s.seat_id),
        dispatch_factory=lambda _s: _noop_dispatch,
    )
    assert dispatched["ok"] is True
    assert dispatched["succeeded_count"] == 1
