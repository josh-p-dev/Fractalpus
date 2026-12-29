"""Behavioral tests for Self-Healing Spatial UI Memory & Layout-Drift Auto-Regrounding (#4422)."""

from __future__ import annotations

import struct
import zlib
from typing import Any

from fractalpus.ghost_hands.delta_verifier import DeltaVerifier
from fractalpus.ghost_hands.errors import KillSwitchError
from fractalpus.ghost_hands.layout_drift_healer import (
    LayoutDriftHealer,
    NormalizedSpatialAnchor,
    WindowGeometry,
    box_px_to_roi_norm_milli,
    compute_rel_box,
    compute_s0_relative_transform,
)
from fractalpus.ghost_hands.spatial_ui_memory import SpatialUIMemoryGraph
from fractalpus.ghost_hands.standing_authority import StandingAuthorityEnvelope


def _make_solid_png(width: int, height: int, rgb: tuple[int, int, int] = (32, 64, 96)) -> bytes:
    """Create a valid minimal 8-bit RGB PNG using pure stdlib."""
    raw_rows = bytearray()
    row = bytes([rgb[0], rgb[1], rgb[2]]) * width
    for _ in range(height):
        raw_rows.append(0)
        raw_rows.extend(row)

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows))
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def _seed_memory_with_anchor(
    *,
    window_id: str = "win_main",
    semantic_object_id: str = "btn_submit",
    semantic_label: str = "Submit Form",
    box_px: tuple[int, int, int, int] = (200, 100, 300, 150),
    geometry: WindowGeometry | None = None,
    visual_fingerprint: str = "fp_v1_abc",
    now_ms: int = 1_000,
) -> tuple[SpatialUIMemoryGraph, WindowGeometry]:
    geom = geometry or WindowGeometry(x=0, y=0, width=1000, height=500, dpi_scale=1.0)
    rel_box = compute_rel_box(box_px, geom)
    roi_milli = box_px_to_roi_norm_milli(box_px, geom)
    norm_anchor = NormalizedSpatialAnchor(
        semantic_object_id=semantic_object_id,
        window_id=window_id,
        semantic_label=semantic_label,
        rel_box=rel_box,
        box_px=box_px,
        window_geometry=geom,
        visual_fingerprint=visual_fingerprint,
        version=1,
        updated_at_ms=now_ms,
    )
    graph = SpatialUIMemoryGraph(default_ttl_ms=60_000)
    graph.upsert_observation(
        observation_id="obs_1",
        window_id=window_id,
        frame_hash="frame_hash_1",
        layout_version=1,
        dpi_scale=geom.dpi_scale,
        elements=[
            {
                "semantic_object_id": semantic_object_id,
                "roi_norm_milli": roi_milli,
                "element_fingerprint": visual_fingerprint,
                "metadata": norm_anchor.to_metadata(),
            }
        ],
        now_ms=now_ms,
    )
    return graph, geom


def test_s0_relative_transform_dpi_scale_window_move_and_resize_zero_network() -> None:
    """$0 S0 deterministic relative-anchor transform handles DPI, move, and resize with zero API calls."""
    called = False

    def _forbidden_jev(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError("Hosted Jev must NOT be called for linear S0 geometry drift")

    graph, orig_geom = _seed_memory_with_anchor(
        box_px=(200, 100, 300, 150),
        geometry=WindowGeometry(x=0, y=0, width=1000, height=500, dpi_scale=1.0),
    )
    healer = LayoutDriftHealer(memory_graph=graph, ask_pack_fn=_forbidden_jev)

    # 1) Window move + resize (2x width/height, shifted origin)
    moved_resized = WindowGeometry(x=100, y=50, width=2000, height=1000, dpi_scale=1.0)
    res_resize = healer.heal(
        semantic_object_id="btn_submit",
        window_id="win_main",
        current_geometry=moved_resized,
        semantic_label="Submit Form",
        current_visual_fingerprint="fp_v1_abc",
        now_ms=2_000,
    )
    assert res_resize.healed is True
    assert res_resize.status == "healed_s0"
    assert res_resize.resolved_box == (500, 250, 700, 350)
    assert res_resize.receipt.heal_source == "s0_relative_transform"
    assert res_resize.receipt.hosted_jev_reground is False
    assert res_resize.receipt.jev_receipt_id is None
    assert res_resize.receipt.cost_usd == 0.0
    assert res_resize.memory_updated is True
    assert called is False

    # 2) DPI scaling change (1.0 -> 1.5 with logical bounds unchanged)
    dpi_box = compute_s0_relative_transform(
        (200, 100, 300, 150),
        orig_geom,
        WindowGeometry(x=0, y=0, width=1000, height=500, dpi_scale=1.5),
    )
    assert dpi_box == (300, 150, 450, 225)

    # 3) Subsequent replay at the same moved/resized geometry hits cache directly
    replay = healer.heal(
        semantic_object_id="btn_submit",
        window_id="win_main",
        current_geometry=moved_resized,
        semantic_label="Submit Form",
        current_visual_fingerprint="fp_v1_abc",
        now_ms=3_000,
    )
    assert replay.healed is True
    assert replay.status == "cache_hit"
    assert replay.resolved_box == (500, 250, 700, 350)
    assert healer.metrics.s0_transform_recoveries == 1
    assert healer.metrics.cache_hits == 1
    assert called is False


def test_zero_delta_verifier_triggers_hosted_jev_reground_and_updates_cache() -> None:
    """Zero-delta in DeltaVerifier -> hosted jev-1.16.0 box escalation -> atomic memory update -> cache hit."""
    graph, geom = _seed_memory_with_anchor(
        box_px=(100, 100, 200, 150),
        geometry=WindowGeometry(x=0, y=0, width=800, height=600, dpi_scale=1.25),
    )
    jev_calls: list[dict[str, Any]] = []

    def _fake_hosted_jev(state: dict[str, Any], questions: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        jev_calls.append({"state": state, "questions": questions, "kwargs": kwargs})
        assert questions[0]["type"] == "box"
        return {
            "status": "ok",
            "call_id": "jev_rcpt_998877",
            "cost_usd": 0.0024,
            "answer": {
                "reground_box": {
                    "box_px": [400, 250, 520, 310],
                    "confidence": 0.94,
                }
            },
        }

    healer = LayoutDriftHealer(memory_graph=graph, ask_pack_fn=_fake_hosted_jev)
    verifier = DeltaVerifier(drift_healer=healer)

    identical_png = _make_solid_png(800, 600, (10, 20, 30))
    delta_res = verifier.verify(
        before_png=identical_png,
        after_png=identical_png,
        before_uia={"title": "Dashboard", "value": "idle"},
        after_uia={"title": "Dashboard", "value": "idle"},
        drift_context={
            "semantic_object_id": "btn_submit",
            "window_id": "win_main",
            "current_geometry": geom,
            "semantic_label": "Submit Form",
            "current_visual_fingerprint": "fp_v2_restructured",
            "now_ms": 5_000,
        },
    )

    assert delta_res.verified is False
    assert delta_res.drift_heal_result is not None
    heal_dict = delta_res.drift_heal_result
    assert heal_dict["healed"] is True
    assert heal_dict["status"] == "healed_jev_vision"
    assert heal_dict["resolved_box"] == [400, 250, 520, 310]
    assert heal_dict["memory_updated"] is True

    receipt = heal_dict["receipt"]
    assert receipt["hosted_jev_reground"] is True
    assert receipt["jev_receipt_id"] == "jev_rcpt_998877"
    assert receipt["old_box"] == [100, 100, 200, 150]
    assert receipt["new_box"] == [400, 250, 520, 310]
    assert receipt["drift_px"] > 0.0
    assert receipt["dpi_scale"] == 1.25
    assert receipt["heal_source"] == "hosted_jev_vision"
    assert receipt["execution_kind"] == "hosted_api"
    assert delta_res.execution_kind == "hosted_api"
    assert len(jev_calls) == 1

    # Verify atomic update persisted in SpatialUIMemoryGraph & snapshot round-trip
    queried = graph.query_anchor("btn_submit", window_id="win_main", now_ms=5_500)
    assert queried.fresh is True
    assert queried.anchor is not None
    assert queried.anchor.metadata["box_px"] == [400, 250, 520, 310]
    assert queried.anchor.metadata["last_drift_receipt"]["jev_receipt_id"] == "jev_rcpt_998877"
    restored = SpatialUIMemoryGraph.from_snapshot(graph.export_snapshot())
    assert restored.query_anchor("btn_submit", window_id="win_main", now_ms=5_500).fresh is True

    # Subsequent replay hits cache directly without re-escalating to hosted Jev
    replay = graph.heal_drifted_anchor(
        semantic_object_id="btn_submit",
        window_id="win_main",
        current_geometry=geom,
        healer=healer,
        semantic_label="Submit Form",
        current_visual_fingerprint="fp_v2_restructured",
        now_ms=6_000,
    )
    assert replay.healed is True
    assert replay.status == "cache_hit"
    assert replay.resolved_box == (400, 250, 520, 310)
    assert len(jev_calls) == 1
    assert healer.metrics.hosted_jev_recoveries == 1
    assert healer.metrics.cache_hits == 1


def test_fail_closed_on_low_confidence_and_standing_authority_hard_walls() -> None:
    """Fail-closed on low Jev confidence, all Standing Human Authority hard walls, and kill switch."""
    graph, geom = _seed_memory_with_anchor()
    frame = _make_solid_png(1000, 500, (40, 40, 40))

    # 1) Low confidence from hosted Jev -> fail-closed, memory NOT updated
    def _low_conf_jev(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "status": "ok",
            "call_id": "jev_low_conf_01",
            "cost_usd": 0.001,
            "answer": {
                "reground_box": {
                    "box_px": [300, 200, 400, 250],
                    "confidence": 0.31,
                }
            },
        }

    healer = LayoutDriftHealer(
        memory_graph=graph,
        standing_authority=StandingAuthorityEnvelope(enabled=True),
        min_confidence=0.75,
        ask_pack_fn=_low_conf_jev,
    )
    low_conf_res = healer.heal(
        semantic_object_id="btn_submit",
        window_id="win_main",
        current_geometry=geom,
        zero_delta_triggered=True,
        screenshot_png=frame,
        now_ms=2_000,
    )
    assert low_conf_res.healed is False
    assert low_conf_res.status == "escalated_fail_closed"
    assert low_conf_res.resolved_box is None
    assert low_conf_res.memory_updated is False
    assert "low_confidence" in (low_conf_res.escalation_reason or "")

    # 2) Standing Human Authority hard walls (payment, login/MFA, captcha, keystore)
    wall_cases = [
        ("click", "Confirm wire transfer checkout payment $500", {}),
        ("click", "Enter MFA OTP login code", {}),
        ("click", "Complete Cloudflare Turnstile CAPTCHA", {}),
        ("read", "Open wallet keystore credentials.json", {}),
    ]
    for action_kind, ui_text, ctx in wall_cases:
        wall_res = healer.heal(
            semantic_object_id="btn_submit",
            window_id="win_main",
            current_geometry=geom,
            action_kind=action_kind,
            ui_text=ui_text,
            context=ctx,
            screenshot_png=frame,
            now_ms=3_000,
        )
        assert wall_res.healed is False
        assert wall_res.status == "escalated_fail_closed"
        assert wall_res.hard_wall_triggered is not None
        assert wall_res.resolved_box is None

    # 3) Kill switch fail-closed
    def _raise_kill_switch() -> bool:
        raise KillSwitchError("emergency stop")

    ks_healer = LayoutDriftHealer(
        memory_graph=graph,
        kill_switch_check=_raise_kill_switch,
    )
    ks_res = ks_healer.heal(
        semantic_object_id="btn_submit",
        window_id="win_main",
        current_geometry=geom,
        now_ms=4_000,
    )
    assert ks_res.healed is False
    assert ks_res.status == "escalated_fail_closed"
    assert ks_res.hard_wall_triggered == "kill_switch"
    assert ks_healer.metrics.fail_closed_escalations == 1

    # Verify metrics accounting on primary healer
    assert healer.metrics.fail_closed_escalations == 1 + len(wall_cases)
    assert healer.metrics.hosted_jev_recoveries == 0
    assert healer.metrics.to_dict() == {
        "cache_hits": 0,
        "s0_transform_recoveries": 0,
        "hosted_jev_recoveries": 0,
        "fail_closed_escalations": 5,
    }
