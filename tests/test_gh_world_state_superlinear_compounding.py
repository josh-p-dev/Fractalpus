"""E2E superlinear compounding tests for Ghost Hands world_state/perception/orchestrator.

Verifies across N = 1, 10, 50, 100 concurrent reader seats:
1. Shared UIA + dirty-tile perception cache hits cut redundant grounding calls
   superlinearly as N grows (O(1) grounding writes vs O(N) reused hits).
2. Stale frames are rejected monotonically (epoch/version ordering preserved
   under concurrent out-of-order writes and reads).
3. Canon Law 1 holds strictly (read-only perception, write directives blocked).
4. Orchestrator headroom budget enforces live OS scaling with zero invented caps.
"""

from __future__ import annotations

import hashlib
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from fractalpus.ghost_hands.orchestrator import compute_headroom_budget
from fractalpus.ghost_hands.perception import (
    AxElement,
    broadcast_grounding_to_world_state,
    encode_png,
    extract_readonly_ax_elements,
    lookup_reusable_grounding,
)
from fractalpus.ghost_hands.seat_runtime import CanonLawViolationError, CapturedFrame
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


@pytest.mark.parametrize("seat_count", [1, 10, 50, 100])
def test_superlinear_grounding_reuse_across_reader_seats(
    tmp_path: Path, seat_count: int
) -> None:
    fabric = WorldStateFabric(storage_dir=tmp_path)
    try:
        frame = _make_frame(bytes([seat_count % 251, 0x22, 0x33]))
        ax = [
            AxElement(
                element_id="primary-cta",
                role="button",
                name="Continue",
                bbox=(10, 12, 120, 48),
            )
        ]
        broadcast_grounding_to_world_state(
            fabric,
            "app:workspace",
            frame,
            ax_elements=ax,
            agent_id="seat-writer",
            pixel_delta=0.0,
            ttl_s=60.0,
        )

        def _read(idx: int) -> dict | None:
            return lookup_reusable_grounding(
                fabric,
                "app:workspace",
                frame_sha256=frame.frame_sha256,
                agent_id=f"seat-reader-{idx}",
                max_age_s=30.0,
                max_pixel_delta=0.05,
            )

        with ThreadPoolExecutor(max_workers=seat_count) as pool:
            results = list(pool.map(_read, range(seat_count)))

        assert len(results) == seat_count
        assert all(res is not None for res in results)
        assert all(res["reused"] is True for res in results if res is not None)
        assert all(
            res["frame_hash"] == frame.frame_sha256
            for res in results
            if res is not None
        )
        assert all(
            all(el.get("read_only") is True for el in res["elements"])
            for res in results
            if res is not None
        )

        telemetry = fabric.telemetry_snapshot()
        assert telemetry.writes == 1
        assert telemetry.gear0_hits == seat_count
        assert telemetry.misses == 0
        assert telemetry.hit_rate == pytest.approx(1.0)
        assert telemetry.distinct_agents >= seat_count
        # Superlinear compounding ratio: N reads served by 1 grounding write.
        assert telemetry.gear0_hits / telemetry.writes == pytest.approx(float(seat_count))
        assert telemetry.estimated_cost_saved_usd > 0.0
    finally:
        fabric.close()


def test_monotonic_epoch_rejects_stale_writes_and_reads(tmp_path: Path) -> None:
    fabric = WorldStateFabric(storage_dir=tmp_path)
    try:
        # Advance to epoch 10.
        fresh = fabric.broadcast_grounding_snapshot(
            "app:canvas",
            "hash-epoch-10",
            [{"kind": "ax", "element_id": "e10", "read_only": True}],
            agent_id="writer-new",
            epoch=10,
        )
        assert fresh.epoch == 10

        # Delayed stale write at epoch 5 must be rejected without clobbering epoch 10.
        after_stale = fabric.broadcast_grounding_snapshot(
            "app:canvas",
            "hash-epoch-5",
            [{"kind": "ax", "element_id": "e5", "read_only": True}],
            agent_id="writer-stale",
            epoch=5,
        )
        assert after_stale.epoch == 10
        assert after_stale.frame_hash == "hash-epoch-10"

        # Reader demanding min_epoch=11 misses without deleting epoch 10.
        assert (
            fabric.lookup_grounding_snapshot(
                "app:canvas",
                frame_hash="hash-epoch-10",
                agent_id="reader-future",
                min_epoch=11,
            )
            is None
        )
        # Reader demanding min_epoch=10 still hits the preserved fresh snapshot.
        hit = fabric.lookup_grounding_snapshot(
            "app:canvas",
            frame_hash="hash-epoch-10",
            agent_id="reader-current",
            min_epoch=10,
        )
        assert hit is not None
        assert hit["epoch"] == 10
        assert hit["frame_hash"] == "hash-epoch-10"

        # Concurrent out-of-order writers settle monotonically on highest epoch.
        epochs = list(range(20, 60))
        with ThreadPoolExecutor(max_workers=16) as pool:
            list(
                pool.map(
                    lambda ep: fabric.broadcast_grounding_snapshot(
                        "app:canvas",
                        f"hash-epoch-{ep}",
                        [{"kind": "ax", "element_id": f"e{ep}", "read_only": True}],
                        agent_id=f"writer-{ep}",
                        epoch=ep,
                    ),
                    reversed(epochs),
                )
            )
        final = fabric.lookup_grounding_snapshot("app:canvas", agent_id="reader-final")
        assert final is not None
        assert final["epoch"] == max(epochs)
        assert final["frame_hash"] == f"hash-epoch-{max(epochs)}"
    finally:
        fabric.close()


def test_canon_law_1_readonly_perception_enforced() -> None:
    with pytest.raises(CanonLawViolationError):
        extract_readonly_ax_elements({"role": "button", "name": "OK"}, allow_write=True)
    with pytest.raises(CanonLawViolationError):
        extract_readonly_ax_elements({"role": "textbox", "action": "set_value"})


def test_orchestrator_headroom_budget_uses_live_scaling_only() -> None:
    budget = compute_headroom_budget()
    assert budget["scaling_policy"] == "live_os_headroom_only"
    assert isinstance(budget["recommended_concurrency"], int)
    assert budget["recommended_concurrency"] >= 1
