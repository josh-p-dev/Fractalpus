"""P35.2 — Shared `jev-1.16.0` UI Grounding & CC0 Asset Cache runtime tests."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
from fractalpus.ghost_hands.jev_vision_pyramid import (
    JevVisualPyramid,
    VisionSearchBudget,
    encode_png_rgb,
)
from fractalpus.ghost_hands.spatial_ui_memory import (
    SharedGroundingAssetCache,
    compute_cc0_asset_sha256,
)


def _make_synthetic_ui_png(width: int = 160, height: int = 120) -> bytes:
    """Build a deterministic synthetic RGB PNG with a painted button region."""
    rgb = bytearray(width * height * 3)
    for y in range(height):
        for x in range(width):
            idx = (y * width + x) * 3
            if 32 <= x < 96 and 40 <= y < 72:
                rgb[idx] = 45
                rgb[idx + 1] = 165
                rgb[idx + 2] = 240
            else:
                rgb[idx] = 24
                rgb[idx + 1] = 28
                rgb[idx + 2] = 36
    return encode_png_rgb(width, height, bytes(rgb))


def _make_deterministic_ask_pack(
    call_counter: list[int],
) -> Any:
    """Return a deterministic ``ask_pack_fn`` that counts every hosted Jev call."""

    def _ask_pack(
        _state: dict[str, Any],
        questions: list[dict[str, Any]],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        call_counter.append(len(questions))
        answers: dict[str, Any] = {}
        for q in questions:
            qtype = q.get("type")
            if qtype == "noul":
                answers[q["id"]] = {"noul": 0.96}
            elif qtype == "box":
                answers[q["id"]] = {
                    "top": 0.30,
                    "bottom": 0.62,
                    "left": 0.20,
                    "right": 0.60,
                    "confidence": 0.94,
                }
        return {
            "model": MODEL_SLUG_JEV_1_16_0,
            "answers": answers,
            "input_tokens": 640,
            "output_tokens": 96,
        }

    return _ask_pack


def test_shared_grounding_cross_seat_sub_ms_zero_cost_reuse(tmp_path: Path) -> None:
    """Seat 1 pays once; Seats 2..N (cross-container + host) reuse at $0.00 and <1ms."""
    png_bytes = _make_synthetic_ui_png()
    call_counter: list[int] = []
    ask_pack = _make_deterministic_ask_pack(call_counter)

    budget = VisionSearchBudget(max_requests=6, max_tiles=8, max_cost_usd=0.25)

    # Seat 1: Blender container discovers the target and populates the shared cache.
    seat1_cache = SharedGroundingAssetCache(
        tmp_path,
        seat_id="blender-seat-1",
        container_id="ctr-blender-1",
    )
    pyramid_seat1 = JevVisualPyramid(
        ask_pack_fn=ask_pack,
        coarse_grid=(1, 1),
        min_tile_side=0,
        default_budget=budget,
        shared_grounding_cache=seat1_cache,
        seat_id="blender-seat-1",
        container_id="ctr-blender-1",
    )

    res1 = pyramid_seat1.find_target(
        png_bytes,
        "render viewport button",
        app_origin="desktop://blender",
        route_pattern="/layout",
        viewport_hash="vp-1920x1080",
        force_stdlib=True,
    )

    assert not res1.abstained
    assert res1.requests_made > 0
    assert res1.estimated_cost_usd > 0.0
    assert len(res1.matches) >= 1
    seat1_calls = len(call_counter)
    assert seat1_calls > 0

    # Seat 2 (Chromium container) & Seat 3 (host): fresh cache instances over same shared dir.
    for consumer_seat, consumer_container in (
        ("chromium-seat-2", "ctr-chromium-2"),
        ("host-seat", "host"),
    ):
        consumer_cache = SharedGroundingAssetCache(
            tmp_path,
            seat_id=consumer_seat,
            container_id=consumer_container,
        )
        pyramid_consumer = JevVisualPyramid(
            ask_pack_fn=ask_pack,
            coarse_grid=(1, 1),
            min_tile_side=0,
            default_budget=budget,
            shared_grounding_cache=consumer_cache,
            seat_id=consumer_seat,
            container_id=consumer_container,
        )

        # First lookup: cross-container disk-loaded hit ($0.00, 0 requests).
        res_disk = pyramid_consumer.find_target(
            png_bytes,
            "render viewport button",
            app_origin="desktop://blender",
            route_pattern="/layout",
            viewport_hash="vp-1920x1080",
            force_stdlib=True,
        )
        assert not res_disk.abstained
        assert res_disk.requests_made == 0
        assert res_disk.estimated_cost_usd == 0.0
        assert res_disk.cost_usd_est == 0.0
        assert res_disk.answered_model == MODEL_SLUG_JEV_1_16_0
        assert len(res_disk.matches) == len(res1.matches)
        assert len(res_disk.vision_receipts) == 1
        receipt_disk = res_disk.vision_receipts[0]
        assert receipt_disk["cache_hit"] is True
        assert receipt_disk["source"] == "shared_grounding_cache"
        assert receipt_disk["origin_seat_id"] == "blender-seat-1"
        assert receipt_disk["saved_usd"] > 0.0

        # Second lookup: warm in-memory hit (<1.0 ms, $0.00, 0 requests).
        res_warm = pyramid_consumer.find_target(
            png_bytes,
            "render viewport button",
            app_origin="desktop://blender",
            route_pattern="/layout",
            viewport_hash="vp-1920x1080",
            force_stdlib=True,
        )
        assert res_warm.requests_made == 0
        assert res_warm.estimated_cost_usd == 0.0
        assert res_warm.cost_usd_est == 0.0
        assert res_warm.latency_ms < 1.0
        assert res_warm.answered_model == MODEL_SLUG_JEV_1_16_0
        receipt_warm = res_warm.vision_receipts[0]
        assert receipt_warm["cache_hit"] is True
        assert receipt_warm["source"] == "shared_grounding_cache"
        assert receipt_warm["origin_seat_id"] == "blender-seat-1"
        assert receipt_warm["saved_usd"] > 0.0

    # Hosted Jev ask_pack_fn must never have been called after Seat 1.
    assert len(call_counter) == seat1_calls


def test_cc0_asset_sha256_dedup_and_cross_seat_reuse(tmp_path: Path) -> None:
    """CC0 assets are SHA-256 deduplicated and reused across seats at $0.00 and <1ms."""
    cache_root = tmp_path / "shared_cache"
    asset_file = tmp_path / "cc0_synth_pad.wav"
    asset_file.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x01\x02\x03\x04" * 64)
    digest = compute_cc0_asset_sha256(asset_file)
    assert len(digest) == 64

    blender_cache = SharedGroundingAssetCache(
        cache_root,
        seat_id="blender-seat-1",
        container_id="ctr-blender-1",
    )
    entry = blender_cache.put_cc0_asset(
        sha256=digest,
        asset_name="cc0_synth_pad.wav",
        license_spdx="CC0-1.0",
        source_url="https://example.org/cc0/synth_pad.wav",
        shared_path=str(asset_file),
        byte_size=asset_file.stat().st_size,
        tags=("audio", "cc0", "pad"),
        origin_download_cost_usd=0.012,
        origin_download_latency_ms=420.0,
        provenance={"collector": "cc0-harvester"},
    )
    assert entry.sha256 == digest
    assert entry.origin_seat_id == "blender-seat-1"

    for consumer_seat, consumer_container in (
        ("daw-seat-2", "ctr-daw-2"),
        ("host-seat", "host"),
    ):
        consumer_cache = SharedGroundingAssetCache(
            cache_root,
            seat_id=consumer_seat,
            container_id=consumer_container,
        )
        # Cold disk-loaded hit
        fetched_disk, receipt_disk = consumer_cache.get_cc0_asset(digest)
        assert fetched_disk is not None
        assert fetched_disk.sha256 == digest
        assert fetched_disk.asset_name == "cc0_synth_pad.wav"
        assert fetched_disk.license_spdx == "CC0-1.0"
        assert receipt_disk.cache_hit is True
        assert receipt_disk.cost_usd == 0.0
        assert receipt_disk.saved_usd > 0.0
        assert receipt_disk.origin_seat_id == "blender-seat-1"

        # Warm in-memory hit (<1.0 ms)
        fetched_warm, receipt_warm = consumer_cache.get_cc0_asset(digest)
        assert fetched_warm is not None
        assert fetched_warm.sha256 == digest
        assert receipt_warm.cache_hit is True
        assert receipt_warm.cost_usd == 0.0
        assert receipt_warm.saved_usd > 0.0
        assert receipt_warm.latency_ms < 1.0

        snap = consumer_cache.telemetry_snapshot()
        assert snap["cc0_asset_hits"] >= 2
        assert snap["total_saved_usd"] > 0.0


def test_raw_image_payloads_rejected_fail_closed(tmp_path: Path) -> None:
    """put_grounding and put_cc0_asset reject raw bytes, base64 images, and forbidden keys."""
    cache = SharedGroundingAssetCache(
        tmp_path,
        seat_id="blender-seat-1",
        container_id="ctr-blender-1",
    )

    bad_payloads: list[dict[str, Any]] = [
        {"blob": b"\x89PNG\r\n\x1a\nrawbytes"},
        {"preview": "data:image/png;base64,AAAA"},
        {"inline_png": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwC"},
        {"screenshot_bytes": "not-allowed-key"},
    ]

    for bad in bad_payloads:
        with pytest.raises(ValueError):
            cache.put_grounding(
                app_surface="desktop://blender/layout",
                query="play button",
                visual_fingerprint="a" * 64,
                matches=[{"query": "play button", "bbox_px": (10, 10, 20, 20)}],
                origin_cost_usd=0.005,
                origin_latency_ms=120.0,
                metadata=bad,
            )

        with pytest.raises(ValueError):
            cache.put_cc0_asset(
                sha256="b" * 64,
                asset_name="bad_asset.glb",
                license_spdx="CC0-1.0",
                source_url="https://example.org/cc0/bad.glb",
                shared_path="/shared/bad.glb",
                byte_size=1024,
                provenance=bad,
            )


def test_concurrent_multi_seat_reads_and_writes_race_free(tmp_path: Path) -> None:
    """Concurrent Blender, Chromium, DAW, and host seats read/write race-free."""
    seats = [
        ("blender-seat-1", "ctr-blender-1"),
        ("chromium-seat-2", "ctr-chromium-2"),
        ("daw-seat-3", "ctr-daw-3"),
        ("host-seat", "host"),
    ]
    shared_fp = "c" * 64
    shared_asset_sha = "d" * 64

    # Seed one grounding and one CC0 asset so concurrent readers always observe hits.
    seed_cache = SharedGroundingAssetCache(
        tmp_path,
        seat_id="blender-seat-1",
        container_id="ctr-blender-1",
    )
    seed_cache.put_grounding(
        app_surface="desktop://studio/main",
        query="export button",
        visual_fingerprint=shared_fp,
        matches=[
            {
                "query": "export button",
                "bbox_px": (12, 16, 48, 24),
                "bbox_norm": (0.1, 0.3, 0.1, 0.4),
                "confidence": 0.95,
                "noul": 0.97,
                "tile_id": "r0c0",
            }
        ],
        origin_cost_usd=0.008,
        origin_latency_ms=250.0,
    )
    seed_cache.put_cc0_asset(
        sha256=shared_asset_sha,
        asset_name="studio_hdri.exr",
        license_spdx="CC0-1.0",
        source_url="https://example.org/cc0/studio_hdri.exr",
        shared_path="/shared/studio_hdri.exr",
        byte_size=4096,
        origin_download_cost_usd=0.015,
        origin_download_latency_ms=300.0,
    )

    def _worker(worker_idx: int) -> tuple[int, list[dict[str, Any]]]:
        seat_id, container_id = seats[worker_idx % len(seats)]
        cache = SharedGroundingAssetCache(
            tmp_path,
            seat_id=seat_id,
            container_id=container_id,
        )
        hits = 0
        for step in range(8):
            # Concurrent read of shared grounding
            g_entry, g_receipt = cache.get_grounding(
                app_surface="desktop://studio/main",
                query="export button",
                visual_fingerprint=shared_fp,
                model_slug=MODEL_SLUG_JEV_1_16_0,
            )
            assert g_entry is not None
            assert g_receipt.cache_hit is True
            assert g_receipt.cost_usd == 0.0
            hits += 1

            # Concurrent read of shared CC0 asset
            a_entry, a_receipt = cache.get_cc0_asset(shared_asset_sha)
            assert a_entry is not None
            assert a_receipt.cache_hit is True
            assert a_receipt.cost_usd == 0.0
            hits += 1

            # Concurrent write of per-worker grounding and CC0 asset
            fp = f"{worker_idx:02x}{step:02x}" + ("e" * 60)
            cache.put_grounding(
                app_surface=f"desktop://{seat_id}/view",
                query=f"control-{step}",
                visual_fingerprint=fp,
                matches=[{"query": f"control-{step}", "bbox_px": (1, 2, 10, 10)}],
                origin_cost_usd=0.002,
                origin_latency_ms=80.0,
            )
            sha = f"{worker_idx:02x}{step:02x}" + ("f" * 60)
            cache.put_cc0_asset(
                sha256=sha,
                asset_name=f"asset_{worker_idx}_{step}.glb",
                license_spdx="CC0-1.0",
                source_url=f"https://example.org/cc0/{worker_idx}_{step}.glb",
                shared_path=f"/shared/asset_{worker_idx}_{step}.glb",
                byte_size=512 + step,
                origin_download_cost_usd=0.004,
                origin_download_latency_ms=90.0,
            )

        receipts = cache.export_receipts()
        assert len(receipts) == 16
        for rec in receipts:
            assert rec["cache_hit"] is True
            assert rec["cost_usd"] == 0.0
            assert rec["consumer_seat_id"] == seat_id
        return hits, receipts

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(_worker, idx) for idx in range(8)]
        results = [fut.result() for fut in futures]

    assert len(results) == 8
    assert all(hits == 16 and len(receipts) == 16 for hits, receipts in results)
