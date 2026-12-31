"""Behavioral scaling tests for cross-agent packed UIA/Jev Vision grounding broadcast."""

from __future__ import annotations

import hashlib
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fractalpus.ghost_hands.perception import (
    AxElement,
    JevGroundingReceipt,
    broadcast_grounding_to_world_state,
    encode_png,
    lookup_reusable_grounding,
    pack_grounding_elements,
)
from fractalpus.ghost_hands.seat_runtime import CapturedFrame
from fractalpus.ghost_hands.world_state import WorldStateFabric


def _make_frame(seed: bytes, width: int = 16, height: int = 16) -> CapturedFrame:
    pixels = (seed * ((width * height * 3 // len(seed)) + 1))[: width * height * 3]
    png = encode_png(width, height, pixels, channels=3)
    return CapturedFrame(
        seat_id="seat-writer",
        surface_kind="desktop",
        png_bytes=png,
        width=width,
        height=height,
        timestamp_ns=time.time_ns(),
        frame_sha256=hashlib.sha256(png).hexdigest(),
    )


def test_pack_grounding_elements_readonly() -> None:
    ax = [
        AxElement(element_id="btn-1", role="button", name="Save", bbox=(10, 20, 80, 40)),
    ]
    receipt = JevGroundingReceipt(
        model="jev-1.16.0",
        execution_kind="hosted_api",
        redaction_applied=False,
        redacted_regions_count=0,
        frame_sha256="abc123",
        redacted_frame_sha256="abc123",
        target_mark_id=1,
        confidence=0.95,
        target_bbox_px=(10, 20, 70, 20),
    )
    packed = pack_grounding_elements(ax_elements=ax, jev_receipt=receipt)
    assert len(packed) == 2
    assert packed[0]["kind"] == "ax"
    assert packed[0]["read_only"] is True
    assert packed[1]["kind"] == "jev_vision"
    assert packed[1]["read_only"] is True
    assert packed[1]["bbox"] == [10, 20, 70, 20]


def test_concurrent_reader_seats_reuse_broadcast(tmp_path: Path) -> None:
    fabric = WorldStateFabric(storage_dir=tmp_path)
    try:
        frame = _make_frame(b"\x10\x20\x30")
        ax = [
            AxElement(element_id="ok-btn", role="button", name="OK", bbox=(5, 5, 50, 25)),
        ]
        packet = broadcast_grounding_to_world_state(
            fabric,
            "app:dialog",
            frame,
            ax_elements=ax,
            agent_id="seat-writer",
            pixel_delta=0.01,
            ttl_s=60.0,
        )
        assert packet.source_gear == "uia_readonly"
        assert len(packet.elements) == 1

        def _reader(idx: int) -> dict | None:
            return lookup_reusable_grounding(
                fabric,
                "app:dialog",
                frame_sha256=frame.frame_sha256,
                agent_id=f"seat-reader-{idx}",
                max_age_s=30.0,
                max_pixel_delta=0.05,
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(_reader, range(16)))

        assert all(res is not None for res in results)
        assert all(res["reused"] is True for res in results if res is not None)
        assert all(
            res["frame_hash"] == frame.frame_sha256 for res in results if res is not None
        )
        telemetry = fabric.telemetry_snapshot()
        assert telemetry.gear0_hits == 16
        assert telemetry.distinct_agents >= 16
    finally:
        fabric.close()


def test_staleness_gates_invalidate_reuse(tmp_path: Path) -> None:
    fabric = WorldStateFabric(storage_dir=tmp_path)
    try:
        frame = _make_frame(b"\x40\x50\x60")
        ax = [
            AxElement(element_id="nav-1", role="link", name="Home", bbox=(1, 1, 20, 10)),
        ]

        # Frame hash mismatch invalidates reuse.
        broadcast_grounding_to_world_state(fabric, "app:nav", frame, ax_elements=ax)
        assert (
            lookup_reusable_grounding(
                fabric, "app:nav", frame_sha256="deadbeef-mismatch"
            )
            is None
        )

        # Max age expiration invalidates reuse.
        broadcast_grounding_to_world_state(fabric, "app:nav", frame, ax_elements=ax)
        time.sleep(0.02)
        assert (
            lookup_reusable_grounding(
                fabric, "app:nav", frame_sha256=frame.frame_sha256, max_age_s=0.001
            )
            is None
        )

        # Pixel delta threshold invalidates reuse.
        broadcast_grounding_to_world_state(
            fabric, "app:nav", frame, ax_elements=ax, pixel_delta=0.25
        )
        assert (
            lookup_reusable_grounding(
                fabric,
                "app:nav",
                frame_sha256=frame.frame_sha256,
                max_pixel_delta=0.05,
            )
            is None
        )
    finally:
        fabric.close()
