"""Red-team regression tests for Issue #4508 (Astra Findings 7 & 8).

Covers:
- Finding 7: Drift healer freshness gate — expired or occluded anchors
  (``query.fresh=False`` / ``needs_reobserve``) must NEVER be returned as a
  ``cache_hit`` or ``healed_s0`` transform at confidence ``1.0``, and the
  evaluation timestamp (``now_ms``) must be forwarded to ``query_anchor``.
- Finding 8: Zero fabricated Jev receipts — hosted Jev responses lacking a
  genuine provider receipt ID must NEVER synthesize ``jev_box_<sha256>``;
  they must fail closed with ``provider_receipt_missing``, must NOT claim
  ``hosted_api`` success / ``hosted_jev_reground=True``, must NOT update
  spatial memory, and may store any local hash only in ``local_correlation_id``.
"""

from __future__ import annotations

import struct
import zlib
from types import SimpleNamespace
from typing import Any

from fractalpus.ghost_hands.delta_verifier import DeltaVerifier
from fractalpus.ghost_hands.layout_drift_healer import (
    LayoutDriftHealer,
    NormalizedSpatialAnchor,
    WindowGeometry,
    box_px_to_roi_norm_milli,
    compute_rel_box,
)
from fractalpus.ghost_hands.spatial_ui_memory import SpatialUIMemoryGraph


def _make_png(width: int = 800, height: int = 600, rgb: tuple[int, int, int] = (20, 40, 60)) -> bytes:
    """Create a valid minimal 8-bit RGB PNG using pure stdlib."""
    raw_rows = bytearray()
    row = bytes(rgb) * width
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


def _seed_graph(
    *,
    window_id: str = "win_main",
    semantic_object_id: str = "btn_submit",
    box_px: tuple[int, int, int, int] = (160, 120, 240, 180),
    geometry: WindowGeometry | None = None,
    visual_fingerprint: str = "fp_seed_v1",
    ttl_ms: int = 10_000,
    now_ms: int = 1_000,
) -> tuple[SpatialUIMemoryGraph, WindowGeometry]:
    geom = geometry or WindowGeometry(x=0, y=0, width=800, height=600, dpi_scale=1.0)
    rel_box = compute_rel_box(box_px, geom)
    roi_milli = box_px_to_roi_norm_milli(box_px, geom)
    norm_anchor = NormalizedSpatialAnchor(
        semantic_object_id=semantic_object_id,
        window_id=window_id,
        semantic_label="Submit",
        rel_box=rel_box,
        box_px=box_px,
        window_geometry=geom,
        visual_fingerprint=visual_fingerprint,
        version=1,
        updated_at_ms=now_ms,
    )
    graph = SpatialUIMemoryGraph(default_ttl_ms=ttl_ms)
    graph.upsert_observation(
        observation_id="obs_seed",
        window_id=window_id,
        frame_hash="fh_seed",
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


def test_finding7_expired_anchor_never_cache_hits_or_reprojects_s0() -> None:
    """Expired anchor (via forwarded now_ms) must NEVER return stale box at confidence 1.0."""
    graph, geom = _seed_graph(ttl_ms=5_000, now_ms=1_000)
    healer = LayoutDriftHealer(memory_graph=graph)

    # Confirm the memory graph genuinely marks it expired at now_ms=6_000.
    q_expired = graph.query_anchor("btn_submit", window_id="win_main", now_ms=6_000)
    assert q_expired.found is True
    assert q_expired.fresh is False
    assert q_expired.status == "needs_reobserve"
    assert q_expired.reason == "anchor_expired"

    # Same geometry, expired anchor, no screenshot -> must fail closed and require re-observation.
    res_same = healer.heal(
        semantic_object_id="btn_submit",
        window_id="win_main",
        current_geometry=geom,
        current_visual_fingerprint="fp_seed_v1",
        now_ms=6_000,
    )
    assert res_same.healed is False
    assert res_same.status == "escalated_fail_closed"
    assert res_same.resolved_box is None
    assert res_same.receipt.confidence == 0.0
    assert res_same.receipt.heal_source == "fail_closed"
    assert "needs_reobserve" in (res_same.escalation_reason or "")
    assert "anchor_expired" in (res_same.escalation_reason or "")
    assert res_same.memory_updated is False

    # Changed geometry (DPI/resize), expired anchor, no screenshot -> must NOT run S0 reprojection.
    resized = WindowGeometry(x=50, y=25, width=1600, height=1200, dpi_scale=1.5)
    res_s0_blocked = healer.heal(
        semantic_object_id="btn_submit",
        window_id="win_main",
        current_geometry=resized,
        current_visual_fingerprint="fp_seed_v1",
        now_ms=6_500,
    )
    assert res_s0_blocked.healed is False
    assert res_s0_blocked.status == "escalated_fail_closed"
    assert res_s0_blocked.resolved_box is None
    assert res_s0_blocked.receipt.confidence == 0.0
    assert "anchor_expired" in (res_s0_blocked.escalation_reason or "")
    assert res_s0_blocked.memory_updated is False

    assert healer.metrics.cache_hits == 0
    assert healer.metrics.s0_transform_recoveries == 0
    assert healer.metrics.fail_closed_escalations == 2


def test_finding7_occluded_anchor_never_cache_hits_and_forces_reobservation() -> None:
    """Occluded anchor (query.fresh=False, anchor_occluded) must NEVER return stale box at confidence 1.0."""
    graph, geom = _seed_graph(ttl_ms=60_000, now_ms=1_000)
    graph.push_modal_overlay(
        layer_id="modal_confirm",
        window_id="win_main",
        roi_norm_milli=(0, 0, 1000, 1000),
        now_ms=2_000,
    )
    q_occ = graph.query_anchor("btn_submit", window_id="win_main", now_ms=2_500)
    assert q_occ.found is True
    assert q_occ.fresh is False
    assert q_occ.reason == "anchor_occluded"

    healer = LayoutDriftHealer(memory_graph=graph)
    res_no_shot = healer.heal(
        semantic_object_id="btn_submit",
        window_id="win_main",
        current_geometry=geom,
        current_visual_fingerprint="fp_seed_v1",
        now_ms=2_500,
    )
    assert res_no_shot.healed is False
    assert res_no_shot.status == "escalated_fail_closed"
    assert res_no_shot.resolved_box is None
    assert res_no_shot.receipt.confidence == 0.0
    assert "anchor_occluded" in (res_no_shot.escalation_reason or "")
    assert res_no_shot.memory_updated is False

    # Even with geometry change, S0 transform must stay blocked on occluded anchor.
    moved = WindowGeometry(x=100, y=50, width=800, height=600, dpi_scale=1.0)
    res_moved = healer.heal(
        semantic_object_id="btn_submit",
        window_id="win_main",
        current_geometry=moved,
        current_visual_fingerprint="fp_seed_v1",
        now_ms=2_600,
    )
    assert res_moved.healed is False
    assert res_moved.status == "escalated_fail_closed"
    assert res_moved.resolved_box is None
    assert res_moved.receipt.confidence == 0.0
    assert healer.metrics.cache_hits == 0
    assert healer.metrics.s0_transform_recoveries == 0


def test_finding7_now_ms_is_forwarded_to_query_anchor() -> None:
    """Healer must forward evaluation now_ms directly to memory_graph.query_anchor."""
    seen_now_ms: list[int | None] = []

    class _SpyMemory:
        def query_anchor(
            self,
            semantic_object_id: str,
            *,
            window_id: str | None = None,
            now_ms: int | None = None,
        ) -> Any:
            seen_now_ms.append(now_ms)
            return SimpleNamespace(
                found=True,
                fresh=False,
                status="needs_reobserve",
                reason="anchor_expired",
                anchor=SimpleNamespace(
                    roi_norm_milli=(200, 200, 300, 300),
                    dpi_scale=1.0,
                    element_fingerprint="fp_spy",
                    layout_version=1,
                    occluded=False,
                    metadata={
                        "window_geometry": {"x": 0, "y": 0, "width": 800, "height": 600, "dpi_scale": 1.0},
                        "box_px": [160, 120, 240, 180],
                        "rel_box": [0.2, 0.2, 0.3, 0.3],
                        "visual_fingerprint": "fp_spy",
                        "drift_version": 1,
                    },
                ),
            )

    healer = LayoutDriftHealer(memory_graph=_SpyMemory())
    res = healer.heal(
        semantic_object_id="btn_submit",
        window_id="win_main",
        current_geometry=WindowGeometry(x=0, y=0, width=800, height=600, dpi_scale=1.0),
        now_ms=42_424,
    )
    assert seen_now_ms == [42_424]
    assert res.healed is False
    assert res.resolved_box is None
    assert res.receipt.confidence == 0.0


def test_finding7_expired_anchor_forces_fresh_reobserve_when_screenshot_supplied() -> None:
    """When expired anchor is healed with screenshot + genuine Jev receipt, it re-observes instead of returning cache_hit."""
    graph, geom = _seed_graph(ttl_ms=5_000, now_ms=1_000)
    jev_calls = 0

    def _fresh_jev(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal jev_calls
        jev_calls += 1
        return {
            "status": "ok",
            "provider_receipt_id": "jev_real_reobs_001",
            "cost_usd": 0.002,
            "answer": {"reground_box": {"box_px": [420, 300, 520, 360], "confidence": 0.91}},
        }

    healer = LayoutDriftHealer(memory_graph=graph, ask_pack_fn=_fresh_jev)
    res = healer.heal(
        semantic_object_id="btn_submit",
        window_id="win_main",
        current_geometry=geom,
        current_visual_fingerprint="fp_seed_v1",
        screenshot_png=_make_png(),
        now_ms=10_000,
    )
    assert jev_calls == 1
    assert res.healed is True
    assert res.status == "healed_jev_vision"
    assert res.resolved_box == (420, 300, 520, 360)
    assert res.receipt.jev_receipt_id == "jev_real_reobs_001"
    assert res.receipt.hosted_jev_reground is True
    assert res.receipt.execution_kind == "hosted_api"
    assert res.receipt.confidence == 0.91
    assert res.memory_updated is True


def test_finding8_missing_provider_receipt_never_fabricates_jev_box_and_fails_closed() -> None:
    """Hosted Jev response lacking a real receipt ID must NOT fabricate jev_box_* or update memory."""
    graph, geom = _seed_graph(ttl_ms=60_000, now_ms=1_000)
    frame = _make_png()

    missing_receipt_responses: list[Any] = [
        {
            "status": "ok",
            "cost_usd": 0.0019,
            "answer": {"reground_box": {"box_px": [350, 220, 450, 280], "confidence": 0.96}},
        },
        {
            "status": "ok",
            "jev_receipt_id": "   ",
            "receipt_id": "",
            "call_id": None,
            "request_id": "  ",
            "cost_usd": 0.0019,
            "answer": {"reground_box": {"box_px": [350, 220, 450, 280], "confidence": 0.96}},
        },
        SimpleNamespace(
            status="ok",
            answer={"reground_box": {"box_px": [350, 220, 450, 280], "confidence": 0.96}},
            cost_usd=0.0019,
            jev_receipt_id=None,
            receipt_id=None,
            call_id=None,
            request_id=None,
        ),
    ]

    for idx, fake_resp in enumerate(missing_receipt_responses):
        healer = LayoutDriftHealer(
            memory_graph=graph,
            ask_pack_fn=lambda *_a, _r=fake_resp, **_k: _r,
        )
        res = healer.heal(
            semantic_object_id="btn_submit",
            window_id="win_main",
            current_geometry=geom,
            zero_delta_triggered=True,
            screenshot_png=frame,
            now_ms=2_000 + idx,
        )
        assert res.healed is False
        assert res.status == "escalated_fail_closed"
        assert res.resolved_box is None
        assert res.resolved_roi_norm_milli is None
        assert res.memory_updated is False
        assert "provider_receipt_missing" in (res.escalation_reason or "")

        receipt = res.receipt
        assert receipt.jev_receipt_id is None
        assert "jev_box_" not in str(receipt.to_dict())
        assert receipt.hosted_jev_reground is False
        assert receipt.execution_kind != "hosted_api"
        assert receipt.execution_kind == "unverified_hosted_response"
        assert receipt.confidence == 0.0
        assert "provider_receipt_missing" in receipt.reason
        assert receipt.local_correlation_id is not None
        assert receipt.local_correlation_id.startswith("corr_")
        assert receipt.local_correlation_id != receipt.jev_receipt_id

        assert healer.metrics.hosted_jev_recoveries == 0
        assert healer.metrics.fail_closed_escalations == 1

    # Spatial memory must remain completely untouched with original anchor box.
    after = graph.query_anchor("btn_submit", window_id="win_main", now_ms=3_000)
    assert after.fresh is True
    assert after.anchor is not None
    assert after.anchor.metadata["box_px"] == [160, 120, 240, 180]
    assert "last_drift_receipt" not in after.anchor.metadata


def test_finding8_delta_verifier_does_not_claim_hosted_api_on_missing_receipt() -> None:
    """DeltaVerifier must not propagate execution_kind='hosted_api' when receipt is missing."""
    graph, geom = _seed_graph(ttl_ms=60_000, now_ms=1_000)
    frame = _make_png()

    def _no_receipt_jev(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "status": "ok",
            "cost_usd": 0.002,
            "answer": {"reground_box": {"box_px": [300, 200, 420, 260], "confidence": 0.99}},
        }

    healer = LayoutDriftHealer(memory_graph=graph, ask_pack_fn=_no_receipt_jev)
    verifier = DeltaVerifier(drift_healer=healer)
    delta = verifier.verify(
        before_png=frame,
        after_png=frame,
        drift_context={
            "semantic_object_id": "btn_submit",
            "window_id": "win_main",
            "current_geometry": geom,
            "now_ms": 2_000,
        },
    )
    assert delta.verified is False
    assert delta.execution_kind != "hosted_api"
    assert delta.drift_heal_result is not None
    assert delta.drift_heal_result["healed"] is False
    assert delta.drift_heal_result["memory_updated"] is False
    assert delta.drift_heal_result["receipt"]["jev_receipt_id"] is None
    assert delta.drift_heal_result["receipt"]["hosted_jev_reground"] is False
    assert "provider_receipt_missing" in delta.drift_heal_result["receipt"]["reason"]
    assert "jev_box_" not in str(delta.drift_heal_result)


def test_finding8_genuine_provider_receipt_succeeds_end_to_end() -> None:
    """Genuine provider receipt ID succeeds cleanly and keeps local_correlation_id separate."""
    graph, geom = _seed_graph(ttl_ms=60_000, now_ms=1_000)
    frame = _make_png()

    def _valid_jev(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "status": "ok",
            "request_id": "req_genuine_4508_xyz",
            "cost_usd": 0.0025,
            "answer": {"reground_box": {"box_px": [380, 240, 480, 300], "confidence": 0.93}},
        }

    healer = LayoutDriftHealer(memory_graph=graph, ask_pack_fn=_valid_jev)
    res = healer.heal(
        semantic_object_id="btn_submit",
        window_id="win_main",
        current_geometry=geom,
        zero_delta_triggered=True,
        screenshot_png=frame,
        now_ms=2_000,
    )
    assert res.healed is True
    assert res.status == "healed_jev_vision"
    assert res.resolved_box == (380, 240, 480, 300)
    assert res.memory_updated is True
    assert res.receipt.jev_receipt_id == "req_genuine_4508_xyz"
    assert res.receipt.hosted_jev_reground is True
    assert res.receipt.execution_kind == "hosted_api"
    assert res.receipt.confidence == 0.93
    assert res.receipt.local_correlation_id is not None
    assert res.receipt.local_correlation_id.startswith("corr_")
    assert res.receipt.local_correlation_id != res.receipt.jev_receipt_id

    queried = graph.query_anchor("btn_submit", window_id="win_main", now_ms=2_500)
    assert queried.fresh is True
    assert queried.anchor is not None
    assert queried.anchor.metadata["box_px"] == [380, 240, 480, 300]
    assert queried.anchor.metadata["last_drift_receipt"]["jev_receipt_id"] == "req_genuine_4508_xyz"
