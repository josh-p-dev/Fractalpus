"""Behavioral tests for ZN-1 Cross-Seat Grounding Cache Router."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from fractalpus.world_fabric.cross_seat_grounding_router import (
    ACTION_INVALIDATE_AND_REFRESH,
    ACTION_REFRESH,
    ACTION_REUSE,
    CrossSeatGroundingRouter,
)
from fractalpus.world_fabric.dirty_region_hash_cache import (
    DirtyRegionHashCache,
    TileRegionRecord,
)
from fractalpus.world_fabric.freshness_decay import MODEL_SLUG_JEV_1_16_0
from fractalpus.world_fabric.jev_grounding_fanout_cache import (
    JevGroundingFanoutCache,
    JevGroundingResponse,
)
from fractalpus.world_fabric.surface_identity_tracker import SurfaceIdentityTracker


def _obs(
    surface_id: str,
    *,
    seat_id: str = "seat-a",
    native_handle: str = "0x1001",
    bounds: dict[str, float] | None = None,
    dpi: float = 96.0,
    class_name: str = "AppWindow",
    role: str = "window",
    ancestry: list[str] | None = None,
) -> dict[str, object]:
    return {
        "surface_id": surface_id,
        "seat_id": seat_id,
        "native_handle": native_handle,
        "bounds": bounds if bounds is not None else {"x1": 0, "y1": 0, "x2": 800, "y2": 600},
        "dpi": dpi,
        "class_name": class_name,
        "role": role,
        "ancestry": ancestry if ancestry is not None else ["desktop", "app"],
    }


def _tile(
    surface_id: str,
    tile_id: str = "tile-0",
    digest: str = "aaa111",
    frame_epoch: int = 1,
) -> TileRegionRecord:
    return TileRegionRecord(
        tile_id=tile_id,
        x=0,
        y=0,
        width=128,
        height=128,
        digest=digest,
        surface_id=surface_id,
        frame_epoch=frame_epoch,
    )


def test_cross_seat_router_reuses_same_logical_surface() -> None:
    router = CrossSeatGroundingRouter()
    d1 = router.route(
        seat_id="seat-a",
        surface_id="win-editor",
        query_key="btn-save",
        frame_version=1,
        observation=_obs("win-editor", seat_id="seat-a"),
    )
    assert d1.action == ACTION_REFRESH
    assert d1.execution_mode == "hosted_api"
    assert d1.is_local is False
    assert d1.model_slug == MODEL_SLUG_JEV_1_16_0

    router.record_resolved(
        seat_id="seat-a",
        surface_id="win-editor",
        query_key="btn-save",
        logical_surface_id=d1.logical_surface_id,
        frame_version=1,
    )

    d2 = router.route(
        seat_id="seat-b",
        surface_id="win-editor",
        query_key="btn-save",
        frame_version=1,
        observation=_obs("win-editor", seat_id="seat-b"),
    )
    assert d2.action == ACTION_REUSE
    assert d2.cross_seat_match is True
    assert d2.logical_surface_id == d1.logical_surface_id
    assert d2.execution_mode == "hosted_api"
    assert d2.is_local is False

    telemetry = router.snapshot_telemetry()
    assert telemetry.routes == 2
    assert telemetry.reuses == 1
    assert telemetry.cross_seat_reuses == 1
    assert telemetry.refreshes == 1
    assert telemetry.active_logical_surfaces == 1
    assert telemetry.execution_mode == "hosted_api"
    assert telemetry.is_local is False


def test_router_invalidates_on_surface_identity_changes() -> None:
    router = CrossSeatGroundingRouter(
        surface_tracker=SurfaceIdentityTracker(jitter_px=2.0)
    )
    d1 = router.route(
        seat_id="seat-a",
        surface_id="win-1",
        query_key="search",
        frame_version=1,
        observation=_obs("win-1", native_handle="0x42", dpi=96.0),
    )
    router.record_resolved(
        seat_id="seat-a",
        surface_id="win-1",
        query_key="search",
        logical_surface_id=d1.logical_surface_id,
        frame_version=1,
    )

    # Small jitter within 2px stays stable and reusable.
    d_jitter = router.route(
        seat_id="seat-b",
        surface_id="win-1",
        query_key="search",
        frame_version=1,
        observation=_obs(
            "win-1",
            seat_id="seat-b",
            native_handle="0x42",
            bounds={"x1": 1, "y1": 1, "x2": 801, "y2": 601},
            dpi=96.0,
        ),
    )
    assert d_jitter.action == ACTION_REUSE
    assert d_jitter.continuity_state == "stable"

    # Move beyond jitter triggers invalidation.
    d_moved = router.route(
        seat_id="seat-b",
        surface_id="win-1",
        query_key="search",
        frame_version=1,
        observation=_obs(
            "win-1",
            seat_id="seat-b",
            native_handle="0x42",
            bounds={"x1": 50, "y1": 50, "x2": 850, "y2": 650},
            dpi=96.0,
        ),
    )
    assert d_moved.action == ACTION_INVALIDATE_AND_REFRESH
    assert d_moved.continuity_state == "moved"
    assert d_moved.invalidated_reason == "moved"

    # DPI change triggers invalidation.
    router.record_resolved(
        seat_id="seat-b",
        surface_id="win-1",
        query_key="search",
        logical_surface_id=d_moved.logical_surface_id,
        frame_version=1,
    )
    d_dpi = router.route(
        seat_id="seat-c",
        surface_id="win-1",
        query_key="search",
        frame_version=1,
        observation=_obs(
            "win-1",
            seat_id="seat-c",
            native_handle="0x42",
            bounds={"x1": 50, "y1": 50, "x2": 850, "y2": 650},
            dpi=144.0,
        ),
    )
    assert d_dpi.action == ACTION_INVALIDATE_AND_REFRESH
    assert d_dpi.continuity_state == "dpi_changed"

    # Handle recycled to a different surface structure creates a new epoch & invalidates.
    d_recycled = router.route(
        seat_id="seat-c",
        surface_id="win-2",
        query_key="search",
        frame_version=1,
        observation=_obs(
            "win-2",
            seat_id="seat-c",
            native_handle="0x42",
            class_name="DialogWindow",
            role="dialog",
            dpi=144.0,
        ),
    )
    assert d_recycled.action == ACTION_INVALIDATE_AND_REFRESH
    assert d_recycled.continuity_state == "recycled"
    assert d_recycled.previous_logical_surface_id == d_dpi.logical_surface_id
    assert d_recycled.logical_surface_id != d_dpi.logical_surface_id

    telemetry = router.snapshot_telemetry()
    assert telemetry.surface_invalidations == 3


def test_router_invalidates_on_dirty_region_digest_change() -> None:
    dirty_cache = DirtyRegionHashCache()
    router = CrossSeatGroundingRouter(dirty_cache=dirty_cache)
    t1 = _tile("win-dirty", digest="digest-v1", frame_epoch=1)

    d1 = router.route(
        seat_id="seat-a",
        surface_id="win-dirty",
        query_key="panel",
        frame_version=1,
        tile_record=t1,
    )
    assert d1.action == ACTION_REFRESH
    assert d1.tile_cache_key is not None

    router.record_resolved(
        seat_id="seat-a",
        surface_id="win-dirty",
        query_key="panel",
        logical_surface_id=d1.logical_surface_id,
        tile_record=t1,
        payload={"bbox": [0, 0, 100, 40]},
        frame_version=1,
    )

    # Same digest -> cross-seat reuse.
    d2 = router.route(
        seat_id="seat-b",
        surface_id="win-dirty",
        query_key="panel",
        frame_version=1,
        tile_record=t1,
    )
    assert d2.action == ACTION_REUSE
    assert d2.cross_seat_match is True

    # Changed digest -> invalidate_and_refresh and tile evicted from dirty cache.
    t2 = _tile("win-dirty", digest="digest-v2", frame_epoch=2)
    d3 = router.route(
        seat_id="seat-b",
        surface_id="win-dirty",
        query_key="panel",
        frame_version=1,
        tile_record=t2,
    )
    assert d3.action == ACTION_INVALIDATE_AND_REFRESH
    assert d3.invalidated_reason == "dirty_region_changed"
    assert router.snapshot_telemetry().dirty_region_invalidations == 1


def test_concurrent_multi_seat_routing_is_thread_safe() -> None:
    router = CrossSeatGroundingRouter()
    seed = router.route(
        seat_id="seat-seed",
        surface_id="win-conc",
        query_key="btn-ok",
        frame_version=4,
        observation=_obs("win-conc", seat_id="seat-seed"),
    )
    router.record_resolved(
        seat_id="seat-seed",
        surface_id="win-conc",
        query_key="btn-ok",
        logical_surface_id=seed.logical_surface_id,
        frame_version=4,
    )

    seat_count = 16
    barrier = threading.Barrier(seat_count)

    def worker(idx: int) -> tuple[str, str, bool]:
        barrier.wait()
        decision = router.route(
            seat_id=f"seat-{idx}",
            surface_id="win-conc",
            query_key="btn-ok",
            frame_version=4,
            observation=_obs("win-conc", seat_id=f"seat-{idx}"),
        )
        return (decision.action, decision.logical_surface_id, decision.cross_seat_match)

    with ThreadPoolExecutor(max_workers=seat_count) as pool:
        results = list(pool.map(worker, range(seat_count)))

    assert all(action == ACTION_REUSE for action, _, _ in results)
    assert all(lsid == seed.logical_surface_id for _, lsid, _ in results)
    assert all(cross for _, _, cross in results)

    telemetry = router.snapshot_telemetry()
    assert telemetry.routes == 1 + seat_count
    assert telemetry.reuses == seat_count
    assert telemetry.cross_seat_reuses == seat_count


def test_fanout_cache_default_and_injected_router_and_backward_compat() -> None:
    default_cache = JevGroundingFanoutCache()
    assert isinstance(default_cache.cross_seat_router, CrossSeatGroundingRouter)

    injected_router = CrossSeatGroundingRouter()
    cache = JevGroundingFanoutCache(cross_seat_router=injected_router)
    assert cache.cross_seat_router is injected_router

    calls = 0

    def resolver(surface_id: str, query_key: str, frame_version: int) -> JevGroundingResponse:
        nonlocal calls
        calls += 1
        return JevGroundingResponse(
            bbox=(10, 20, 80, 30),
            label=f"call-{calls}",
            confidence=0.98,
            cost_usd=0.002,
            request_id=f"req-{calls}",
        )

    # Backward-compatible calls without observation/tile_record.
    r1 = cache.get_or_resolve("s-compat", "btn", resolver, seat_id="seat-1", frame_version=1)
    r2 = cache.get_or_resolve("s-compat", "btn", resolver, seat_id="seat-2", frame_version=1)
    assert calls == 1
    assert r1.hit is False
    assert r2.hit is True
    assert r2.surface_id == "s-compat"
    assert r1.receipt is not None
    assert r1.receipt.execution_mode == "hosted_api"
    assert r1.receipt.is_local is False


def test_fanout_cache_cross_seat_reuse_and_invalidations_via_router() -> None:
    cache = JevGroundingFanoutCache()
    calls = 0

    def resolver(surface_id: str, query_key: str, frame_version: int) -> JevGroundingResponse:
        nonlocal calls
        calls += 1
        return JevGroundingResponse(
            bbox=(15, 25, 90, 35),
            label=f"v{calls}",
            confidence=0.99,
            cost_usd=0.003,
            request_id=f"req-rt-{calls}",
        )

    t1 = _tile("win-shared", digest="tile-hash-1", frame_epoch=1)

    r1 = cache.get_or_resolve(
        "win-shared",
        "submit",
        resolver,
        seat_id="seat-a",
        frame_version=1,
        observation=_obs("win-shared", seat_id="seat-a", native_handle="0x777"),
        tile_record=t1,
    )
    assert calls == 1
    assert r1.hit is False
    assert r1.surface_id == "win-shared"
    assert r1.receipt is not None
    assert r1.receipt.is_local is False
    assert r1.receipt.execution_mode == "hosted_api"

    # Second seat with identical logical surface + tile digest reuses entry (1 hosted call).
    r2 = cache.get_or_resolve(
        "win-shared",
        "submit",
        resolver,
        seat_id="seat-b",
        frame_version=1,
        observation=_obs("win-shared", seat_id="seat-b", native_handle="0x777"),
        tile_record=t1,
    )
    assert calls == 1
    assert r2.hit is True
    assert r2.cross_seat_reuse is True
    assert r2.label == "v1"

    # Dirty-region hash change invalidates and forces a fresh hosted Jev call.
    t2 = _tile("win-shared", digest="tile-hash-2", frame_epoch=2)
    r3 = cache.get_or_resolve(
        "win-shared",
        "submit",
        resolver,
        seat_id="seat-c",
        frame_version=1,
        observation=_obs("win-shared", seat_id="seat-c", native_handle="0x777"),
        tile_record=t2,
    )
    assert calls == 2
    assert r3.hit is False
    assert r3.label == "v2"

    # Surface identity change (DPI change) invalidates and forces a fresh hosted Jev call.
    r4 = cache.get_or_resolve(
        "win-shared",
        "submit",
        resolver,
        seat_id="seat-d",
        frame_version=1,
        observation=_obs("win-shared", seat_id="seat-d", native_handle="0x777", dpi=192.0),
        tile_record=t2,
    )
    assert calls == 3
    assert r4.hit is False
    assert r4.label == "v3"
    assert r4.receipt is not None
    assert r4.receipt.execution_mode == "hosted_api"
    assert r4.receipt.is_local is False

    telemetry = cache.cross_seat_router.snapshot_telemetry()
    assert telemetry.cross_seat_reuses >= 1
    assert telemetry.dirty_region_invalidations >= 1
    assert telemetry.surface_invalidations >= 1
