"""Behavioral tests for Ghost Hands world state, readiness probe, and mosaic recorder."""

from __future__ import annotations

import hashlib
import math
import struct
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.mosaic_recorder import (
    MosaicConfig,
    MosaicRecorder,
    PrivacyRailError,
    SeatFrameInput,
    composite_mosaic_frame,
    compute_mosaic_grid,
    decode_png_rgb,
    validate_capture_output_path,
)
from fractalpus.ghost_hands.readiness_probe import (
    WindowsReadinessSnapshot,
    build_readiness_recovery_plan,
    evaluate_creative_seat_readiness,
    probe_cpu_load,
    validate_readiness_snapshot,
)
from fractalpus.ghost_hands.world_state import (
    WorldStateFabric,
    diff_grounding_snapshots,
)


def _valid_readiness_dict(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "platform": "win32",
        "cpu_count": 8,
        "cpu_load_1m": 1.25,
        "cpu_load_source": "windows.GetSystemTimes",
        "gh_cli_path": "gh",
        "gh_cli_available": True,
        "orchestrator_exportable": True,
        "yield_gate_ready": True,
        "focus_guard_ready": True,
        "timed_out": False,
        "error": None,
    }
    data.update(overrides)
    return data


def _make_fabric(tmp_path: Path) -> WorldStateFabric:
    return WorldStateFabric(
        storage_dir=tmp_path / ".ops" / "ghost_hands" / "world_state",
        repo_root=tmp_path,
        default_ttl_s=60.0,
    )


class TestWorldStateFabric:
    def test_record_lookup_invalidate_and_evict_expired(self, tmp_path: Path) -> None:
        fabric = _make_fabric(tmp_path)
        try:
            entry = fabric.record_discovery(
                "surface:editor",
                "click_save",
                (10, 20, 110, 60),
                {"action": "click"},
                agent_id="agent-a",
                frame_hash="fh-1",
                ttl_s=30.0,
            )
            assert entry.epoch >= 1
            hit = fabric.lookup("surface:editor", "click_save", frame_hash="fh-1")
            assert hit is not None
            assert hit.target_bbox == (10, 20, 110, 60)
            assert hit.hits == 1

            removed = fabric.invalidate("surface:editor", "click_save")
            assert removed == 1
            assert fabric.lookup("surface:editor", "click_save") is None

            fabric.record_discovery(
                "surface:editor",
                "short_lived",
                (0, 0, 10, 10),
                {"action": "noop"},
                ttl_s=1.0,
            )
            evicted = fabric.evict_expired(now=time.time() + 10.0)
            assert evicted == 1
            assert fabric.lookup("surface:editor", "short_lived") is None
        finally:
            fabric.close()

    def test_monotonic_epoch_gating_and_frame_hash_invalidation(
        self, tmp_path: Path
    ) -> None:
        fabric = _make_fabric(tmp_path)
        try:
            first = fabric.record_discovery(
                "surface:panel",
                "open_menu",
                (1, 2, 30, 40),
                {"action": "click"},
                frame_hash="hash-a",
                epoch=5,
            )
            assert first.epoch == 5

            # Older epoch write is rejected and existing entry is preserved.
            kept = fabric.record_discovery(
                "surface:panel",
                "open_menu",
                (9, 9, 90, 90),
                {"action": "click"},
                frame_hash="hash-old",
                epoch=3,
            )
            assert kept.epoch == 5
            assert kept.target_bbox == (1, 2, 30, 40)

            # min_epoch gating hides older entries without deleting them.
            assert (
                fabric.lookup(
                    "surface:panel",
                    "open_menu",
                    frame_hash="hash-a",
                    min_epoch=6,
                )
                is None
            )
            assert (
                fabric.lookup(
                    "surface:panel",
                    "open_menu",
                    frame_hash="hash-a",
                    min_epoch=5,
                )
                is not None
            )

            # Mismatched frame_hash invalidates and evicts the entry.
            assert (
                fabric.lookup("surface:panel", "open_menu", frame_hash="hash-b")
                is None
            )
            assert fabric.lookup("surface:panel", "open_menu") is None
        finally:
            fabric.close()

    def test_grounding_snapshot_broadcast_and_max_pixel_delta_gating(
        self, tmp_path: Path
    ) -> None:
        fabric = _make_fabric(tmp_path)
        try:
            elements = [
                {"id": "btn-1", "label": "Run", "bbox": [10, 10, 60, 30]},
                {"id": "txt-1", "label": "Query", "bbox": [10, 40, 200, 70]},
            ]
            entry = fabric.broadcast_grounding_snapshot(
                "surface:browser",
                "frame-100",
                elements,
                agent_id="agent-scout",
                pixel_delta=0.25,
            )
            assert entry.action_spec["read_only"] is True

            snap = fabric.lookup_grounding_snapshot(
                "surface:browser",
                frame_hash="frame-100",
                agent_id="agent-worker",
                max_pixel_delta=0.5,
            )
            assert snap is not None
            assert snap["reused"] is True
            assert len(snap["elements"]) == 2
            assert snap["elements"][0]["id"] == "btn-1"

            # Exceeding max_pixel_delta returns None and invalidates snapshot.
            assert (
                fabric.lookup_grounding_snapshot(
                    "surface:browser",
                    frame_hash="frame-100",
                    max_pixel_delta=0.1,
                )
                is None
            )
            assert fabric.lookup_grounding_snapshot("surface:browser") is None
        finally:
            fabric.close()

    def test_save_runtime_smartscript_rejects_tracked_repo_dirs(
        self, tmp_path: Path
    ) -> None:
        fabric = _make_fabric(tmp_path)
        try:
            for dirname in ("fractalpus", "scripts", "tests", "crates"):
                with pytest.raises(ValueError, match="tracked source directory"):
                    fabric.save_runtime_smartscript(
                        "demo",
                        {"steps": []},
                        target_dir=tmp_path / dirname,
                    )
            saved = fabric.save_runtime_smartscript(
                "demo",
                {"steps": ["click"]},
            )
            assert saved.is_file()
            loaded = fabric.load_runtime_smartscript("demo")
            assert loaded == {"steps": ["click"]}
        finally:
            fabric.close()

    def test_diff_grounding_snapshots_added_removed_changed_unchanged(self) -> None:
        before = {
            "elements": [
                {"id": "keep", "label": "OK"},
                {"id": "mod", "label": "Old", "enabled": True},
                {"id": "gone", "label": "Delete"},
            ]
        }
        after = {
            "elements": [
                {"id": "keep", "label": "OK"},
                {"id": "mod", "label": "New", "enabled": False},
                {"id": "new", "label": "Create"},
            ]
        }
        diff = diff_grounding_snapshots(before, after)
        assert diff["has_changes"] is True
        assert diff["unchanged_count"] == 1
        assert [item["id"] for item in diff["added"]] == ["new"]
        assert [item["id"] for item in diff["removed"]] == ["gone"]
        assert len(diff["changed"]) == 1
        assert diff["changed"][0]["key"] == "id:mod"
        assert diff["changed"][0]["changed_fields"] == ["enabled", "label"]

    @pytest.mark.parametrize(
        ("surface_key", "intent", "agent_id"),
        [
            ("", "click", "agent-a"),
            ("   ", "click", "agent-a"),
            ("surface:x", "", "agent-a"),
            ("surface:x", "   ", "agent-a"),
            ("surface:x", "click", ""),
            ("surface:x", "click", "   "),
        ],
    )
    def test_validation_rejects_empty_identifiers(
        self, tmp_path: Path, surface_key: str, intent: str, agent_id: str
    ) -> None:
        fabric = _make_fabric(tmp_path)
        try:
            with pytest.raises(ValueError):
                fabric.record_discovery(
                    surface_key,
                    intent,
                    (0, 0, 10, 10),
                    {"action": "click"},
                    agent_id=agent_id,
                )
        finally:
            fabric.close()


class TestReadinessProbe:
    def test_probe_cpu_load_returns_finite_non_negative_float_and_source(self) -> None:
        load_1m, source = probe_cpu_load()
        assert isinstance(load_1m, float)
        assert math.isfinite(load_1m)
        assert load_1m >= 0.0
        assert isinstance(source, str)
        assert source.strip()

    def test_validate_readiness_snapshot_fails_closed(self) -> None:
        assert not validate_readiness_snapshot({}).ok
        assert not validate_readiness_snapshot("not-a-snapshot").ok  # type: ignore[arg-type]
        assert not validate_readiness_snapshot(
            _valid_readiness_dict(cpu_count=True)
        ).ok
        assert not validate_readiness_snapshot(
            _valid_readiness_dict(cpu_load_1m=-0.1)
        ).ok
        assert not validate_readiness_snapshot(
            _valid_readiness_dict(timed_out=True)
        ).ok
        assert not validate_readiness_snapshot(
            _valid_readiness_dict(error="probe crashed")
        ).ok
        assert not validate_readiness_snapshot(
            _valid_readiness_dict(timestamp_ns=2000),
            now_ns=1000,
        ).ok
        assert not validate_readiness_snapshot(
            _valid_readiness_dict(timestamp_ns=100),
            now_ns=1000,
            max_age_ns=500,
        ).ok
        assert validate_readiness_snapshot(
            _valid_readiness_dict(timestamp_ns=900),
            now_ns=1000,
            max_age_ns=500,
        ).ok

    def test_evaluate_creative_seat_readiness_states(self) -> None:
        assert evaluate_creative_seat_readiness("s1", None).state == "unverified"
        assert (
            evaluate_creative_seat_readiness("s1", {}).state == "unavailable"
        )
        assert (
            evaluate_creative_seat_readiness(
                "s1", _valid_readiness_dict(), window_alive=False
            ).state
            == "unavailable"
        )
        assert (
            evaluate_creative_seat_readiness(
                "s1", _valid_readiness_dict(), lease_active=False
            ).state
            == "unavailable"
        )
        assert (
            evaluate_creative_seat_readiness(
                "s1", _valid_readiness_dict(orchestrator_exportable=False)
            ).state
            == "unavailable"
        )
        assert (
            evaluate_creative_seat_readiness(
                "s1", _valid_readiness_dict(gh_cli_available=False)
            ).state
            == "degraded"
        )
        assert (
            evaluate_creative_seat_readiness(
                "s1", _valid_readiness_dict(yield_gate_ready=False)
            ).state
            == "degraded"
        )
        assert (
            evaluate_creative_seat_readiness(
                "s1", _valid_readiness_dict(focus_guard_ready=False)
            ).state
            == "degraded"
        )

        snap = WindowsReadinessSnapshot(**_valid_readiness_dict())
        live = evaluate_creative_seat_readiness(
            "s1", snap, window_alive=True, lease_active=True
        )
        assert live.state == "live_verified"
        assert live.live_verified is True

    def test_build_readiness_recovery_plan_aggregates_deterministically(self) -> None:
        s_ok = evaluate_creative_seat_readiness(
            "seat-ok", _valid_readiness_dict(), window_alive=True, lease_active=True
        )
        s_deg = evaluate_creative_seat_readiness(
            "seat-deg", _valid_readiness_dict(gh_cli_available=False)
        )
        s_unavail = evaluate_creative_seat_readiness(
            "seat-down", _valid_readiness_dict(), window_alive=False
        )
        plan = build_readiness_recovery_plan([s_ok, s_deg, s_unavail])
        assert plan["total_seats"] == 3
        assert plan["all_live_verified"] is False
        assert plan["state_counts"]["live_verified"] == 1
        assert plan["state_counts"]["degraded"] == 1
        assert plan["state_counts"]["unavailable"] == 1
        assert plan["state_counts"]["unverified"] == 0
        assert [item["seat_id"] for item in plan["recovery_queue"]] == [
            "seat-deg",
            "seat-down",
        ]


class TestMosaicRecorder:
    def test_validate_capture_output_path_allows_private_and_rejects_disallowed(
        self, tmp_path: Path
    ) -> None:
        repo_root = tmp_path / "repo"
        repo_root.mkdir()

        allowed_ops = repo_root / ".ops" / "captures" / "clip.mp4"
        assert validate_capture_output_path(allowed_ops, repo_root=repo_root) == allowed_ops.resolve()

        allowed_tmp = Path(tempfile.gettempdir()) / "wg3_mosaic_test_clip.mp4"
        assert validate_capture_output_path(allowed_tmp, repo_root=repo_root) == allowed_tmp.resolve()

        for bad in (
            "",
            "   ",
            "clip\x00.mp4",
            "https://example.invalid/out.mp4",
            "http://example.invalid/out.mp4",
            "s3://bucket/out.mp4",
            "gs://bucket/out.mp4",
            "file:///tmp/out.mp4",
            "\\\\server\\share\\out.mp4",
            "//server/share/out.mp4",
            repo_root,
            repo_root / "fractalpus" / "out.mp4",
            repo_root / "tests" / "out.mp4",
        ):
            with pytest.raises(PrivacyRailError):
                validate_capture_output_path(bad, repo_root=repo_root)

    def test_compute_mosaic_grid_and_composite_frame_even_h264_dimensions(self) -> None:
        assert compute_mosaic_grid(1) == (1, 1)
        assert compute_mosaic_grid(2) == (2, 1)
        assert compute_mosaic_grid(4) == (2, 2)
        assert compute_mosaic_grid(5) == (3, 2)

        seat = SeatFrameInput(
            seat_id="s1",
            rgb_bytes=bytes((20, 120, 220)) * (3 * 3),
            width=3,
            height=3,
            gear="G1",
        )
        cfg = MosaicConfig(tile_width=31, tile_height=19, border_px=1, hud_height=4)
        png_bytes, out_w, out_h, cols, rows = composite_mosaic_frame([seat], config=cfg)
        assert cols == 1
        assert rows == 1
        assert out_w % 2 == 0
        assert out_h % 2 == 0
        assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        _, dec_w, dec_h = decode_png_rgb(png_bytes)
        assert (dec_w, dec_h) == (out_w, out_h)
        # Verify PNG IHDR dimensions match returned dimensions.
        ihdr_w, ihdr_h = struct.unpack(">II", png_bytes[16:24])
        assert (ihdr_w, ihdr_h) == (out_w, out_h)

    def test_mosaic_recorder_record_frame_and_finalize_mp4_receipt(
        self, tmp_path: Path
    ) -> None:
        cfg = MosaicConfig(tile_width=64, tile_height=48, border_px=2, hud_height=8, fps=5)
        recorder = MosaicRecorder(config=cfg, repo_root=tmp_path)
        seats = [
            SeatFrameInput(
                seat_id="a",
                rgb_bytes=bytes((10, 200, 100)) * (4 * 4),
                width=4,
                height=4,
                gear="G0",
            ),
            SeatFrameInput(
                seat_id="b",
                rgb_bytes=bytes((200, 80, 40)) * (4 * 4),
                width=4,
                height=4,
                gear="G2",
            ),
        ]
        meta = recorder.record_frame(seats)
        assert meta["frame_index"] == 0
        assert meta["seat_count"] == 2
        assert meta["width"] % 2 == 0
        assert meta["height"] % 2 == 0

        out_mp4 = tmp_path / ".ops" / "captures" / "mosaic.mp4"
        receipt = recorder.finalize_mp4(out_mp4)
        assert receipt.ok is True
        assert out_mp4.is_file()
        raw = out_mp4.read_bytes()
        assert receipt.bytes_written == len(raw)
        assert receipt.sha256 == hashlib.sha256(raw).hexdigest()
        assert receipt.frame_count == 1
        assert receipt.seat_count == 2
