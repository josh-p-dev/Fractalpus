"""Behavioral tests for Ghost Hands isolated browser farm and mosaic recorder."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.browser_farm import (
    BrowserFarm,
    BrowserFarmError,
    CanonLawViolationError,
    HardwareActionReceipt,
    HeadroomSnapshot,
    TabGroupSpec,
    dispatch_browser_farm,
    probe_browser_headroom,
)
from fractalpus.ghost_hands.mosaic_recorder import (
    MosaicConfig,
    MosaicRecorder,
    MosaicRecorderError,
    PrivacyRailError,
    SeatFrameInput,
    composite_mosaic_frame,
    compute_mosaic_grid,
    decode_png_rgb,
    dispatch_mosaic_recorder,
    encode_rgb_png,
    validate_capture_output_path,
)
from fractalpus.ghost_hands.runtime import WIRED_ORGAN_IDS, GhostHandsRuntime


def _solid_rgb(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    return bytes(rgb) * (width * height)


def _pixel_at(rgb_bytes: bytes, width: int, x: int, y: int) -> tuple[int, int, int]:
    offset = (y * width + x) * 3
    return (rgb_bytes[offset], rgb_bytes[offset + 1], rgb_bytes[offset + 2])


# ---------------------------------------------------------------------------
# browser_farm.py behavioral tests
# ---------------------------------------------------------------------------


def test_browser_farm_profile_isolation_and_release_cleanup(tmp_path: Path) -> None:
    farm = BrowserFarm(profiles_root=tmp_path / "profiles", repo_root=tmp_path)

    lease_a = farm.provision_profile("agent-alpha", window_bounds=(10, 20, 800, 600))
    lease_b = farm.provision_profile("agent-beta", window_bounds=(820, 20, 800, 600))

    dir_a = Path(lease_a.user_data_dir)
    dir_b = Path(lease_b.user_data_dir)
    assert dir_a != dir_b
    assert dir_a.is_dir()
    assert dir_b.is_dir()
    assert dir_a.parent == tmp_path / "profiles"

    marker_a = dir_a / "ghost_hands_lease.json"
    assert marker_a.is_file()
    marker_data = json.loads(marker_a.read_text(encoding="utf-8"))
    assert marker_data["lease_id"] == lease_a.lease_id
    assert marker_data["agent_id"] == "agent-alpha"
    assert marker_data["active"] is True

    release_result = farm.release_profile(lease_a.lease_id, cleanup_dir=True)
    assert release_result["ok"] is True
    assert release_result["released"] is True
    assert release_result["cleaned_dir"] is True
    assert not dir_a.exists()
    assert lease_a.active is False
    assert dir_b.exists()

    with pytest.raises(BrowserFarmError):
        farm.send_hardware_action(lease_a.lease_id, "mouse_move", {"x": 10, "y": 10})


@pytest.mark.parametrize(
    "personal_path",
    [
        Path.home() / "AppData" / "Local" / "Google" / "Chrome" / "User Data",
        Path.home() / ".config" / "google-chrome",
        Path.home() / "Library" / "Application Support" / "Google" / "Chrome",
    ],
)
def test_browser_farm_rejects_personal_chrome_profile_dirs(
    personal_path: Path,
    tmp_path: Path,
) -> None:
    with pytest.raises(BrowserFarmError):
        BrowserFarm(profiles_root=personal_path, repo_root=tmp_path)


def test_launch_browser_dry_run_flags_and_rejects_remote_debugging(tmp_path: Path) -> None:
    farm = BrowserFarm(profiles_root=tmp_path / "profiles", repo_root=tmp_path)
    lease = farm.provision_profile("agent-launch", window_bounds=(50, 60, 1024, 768))

    launch = farm.launch_browser(
        lease.lease_id,
        urls=["https://example.com"],
        dry_run=True,
    )
    assert launch["ok"] is True
    assert launch["dry_run"] is True
    cmd = launch["command"]
    assert f"--user-data-dir={lease.user_data_dir}" in cmd
    assert "--no-first-run" in cmd
    assert "--no-default-browser-check" in cmd
    assert "--new-window" in cmd
    assert "--window-position=50,60" in cmd
    assert "--window-size=1024,768" in cmd
    assert "https://example.com" in cmd

    for forbidden_flag in (
        "--remote-debugging-port=9222",
        "--remote-debugging-port",
        "--remote-debugging-pipe",
    ):
        with pytest.raises(CanonLawViolationError):
            farm.launch_browser(
                lease.lease_id,
                dry_run=True,
                extra_args=[forbidden_flag],
            )

    assert len(farm.violation_audit_log) == 3
    assert all(
        entry["reason"] == "forbidden_remote_debugging_flag"
        for entry in farm.violation_audit_log
    )


def test_open_tab_group_registers_and_dispatches_hardware_driver(tmp_path: Path) -> None:
    farm = BrowserFarm(profiles_root=tmp_path / "profiles", repo_root=tmp_path)
    lease = farm.provision_profile("agent-tabs")
    dispatched: list[tuple[str, str, dict[str, Any]]] = []

    def driver(lease_id: str, action_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        dispatched.append((lease_id, action_type, dict(payload)))
        return {"ok": True, "driver": "test_hw_driver", "focus_steal_prevented": True}

    spec = TabGroupSpec(
        tab_group_id="tg_research",
        title="Research",
        color="green",
        urls=("https://example.com/a", "https://example.com/b"),
        isolated_window=True,
    )
    result = farm.open_tab_group(lease.lease_id, spec, hardware_driver=driver)
    assert result["ok"] is True
    assert result["tab_group"]["tab_group_id"] == "tg_research"
    assert len(result["receipts"]) == 1 + (2 * 3)
    action_sequence = [action for _, action, _ in dispatched]
    assert action_sequence == [
        "focus_isolated_window",
        "key_combo",
        "type_text",
        "key_press",
        "key_combo",
        "type_text",
        "key_press",
    ]


@pytest.mark.parametrize(
    ("action_type", "payload"),
    [
        ("mouse_move", {"x": 120, "y": 240}),
        ("mouse_click", {"x": 120, "y": 240, "button": "left"}),
        ("key_press", {"key": "Return"}),
        ("type_text", {"text": "hello world"}),
        ("focus_isolated_window", {"window_id": "win-1"}),
    ],
)
def test_send_hardware_action_allows_hardware_only_actions(
    tmp_path: Path,
    action_type: str,
    payload: dict[str, Any],
) -> None:
    farm = BrowserFarm(profiles_root=tmp_path / "profiles", repo_root=tmp_path)
    lease = farm.provision_profile("agent-hw")

    receipt = farm.send_hardware_action(lease.lease_id, action_type, payload)
    assert isinstance(receipt, HardwareActionReceipt)
    assert receipt.ok is True
    assert receipt.focus_steal_prevented is True
    assert receipt.lease_id == lease.lease_id
    assert receipt.action_type == action_type
    assert receipt.payload == payload


@pytest.mark.parametrize(
    "forbidden_action",
    [
        "Runtime.evaluate",
        "Page.addScriptToEvaluateOnNewDocument",
        "cdp_js_inject",
        "urllib_download",
        "wm_settext",
        "cli_bypass",
    ],
)
def test_send_hardware_action_rejects_forbidden_hollowing_actions(
    tmp_path: Path,
    forbidden_action: str,
) -> None:
    farm = BrowserFarm(profiles_root=tmp_path / "profiles", repo_root=tmp_path)
    lease = farm.provision_profile("agent-guard")

    with pytest.raises(CanonLawViolationError):
        farm.send_hardware_action(lease.lease_id, forbidden_action, {"expr": "1+1"})

    assert len(farm.violation_audit_log) == 1
    assert farm.violation_audit_log[0]["reason"] == "forbidden_hollowing_action"
    assert farm.violation_audit_log[0]["action_type"] == forbidden_action


def test_send_hardware_action_rejects_nested_forbidden_payload_markers(tmp_path: Path) -> None:
    farm = BrowserFarm(profiles_root=tmp_path / "profiles", repo_root=tmp_path)
    lease = farm.provision_profile("agent-nested-guard")

    nested_payload = {
        "steps": [
            {"meta": {"command": "call Runtime.evaluate to bypass UI"}},
        ]
    }
    with pytest.raises(CanonLawViolationError):
        farm.send_hardware_action(lease.lease_id, "type_text", nested_payload)

    assert len(farm.violation_audit_log) == 1
    assert farm.violation_audit_log[0]["reason"] == "forbidden_payload_marker"
    assert farm.violation_audit_log[0]["detail"] == "runtime.evaluate"


def test_read_only_perception_does_not_mutate_state(tmp_path: Path) -> None:
    farm = BrowserFarm(profiles_root=tmp_path / "profiles", repo_root=tmp_path)
    lease = farm.provision_profile("agent-observe", window_bounds=(0, 0, 640, 480))
    before_status = farm.status()

    result = farm.read_only_perception(
        lease.lease_id,
        reader=lambda active_lease: {
            "seat_id": active_lease.seat_id,
            "bounds": list(active_lease.window_bounds),
        },
    )
    after_status = farm.status()

    assert result["ok"] is True
    assert result["read_only"] is True
    assert result["observation"]["seat_id"] == lease.seat_id
    assert result["observation"]["bounds"] == [0, 0, 640, 480]
    assert after_status["active_count"] == before_status["active_count"]
    assert after_status["violation_count"] == before_status["violation_count"]


def test_probe_browser_headroom_live_and_scales_inversely() -> None:
    small_footprint = probe_browser_headroom(per_browser_ram_mb=64.0)
    large_footprint = probe_browser_headroom(per_browser_ram_mb=1024.0)

    assert isinstance(small_footprint, HeadroomSnapshot)
    assert small_footprint.recommended_concurrency >= 1
    assert small_footprint.free_ram_mb > 0
    assert small_footprint.cpu_count >= 1
    assert large_footprint.recommended_concurrency >= 1
    assert small_footprint.recommended_concurrency > large_footprint.recommended_concurrency


def test_dispatch_browser_farm_end_to_end(tmp_path: Path) -> None:
    farm = BrowserFarm(profiles_root=tmp_path / "profiles", repo_root=tmp_path)

    status_before = dispatch_browser_farm("status", farm=farm)
    assert status_before["ok"] is True
    assert status_before["active_count"] == 0

    headroom = dispatch_browser_farm("headroom", {"per_browser_ram_mb": 256.0}, farm=farm)
    assert headroom["ok"] is True
    assert headroom["headroom"]["recommended_concurrency"] >= 1

    provisioned = dispatch_browser_farm(
        "provision",
        {"agent_id": "dispatch-worker", "window_bounds": [0, 0, 960, 540]},
        farm=farm,
    )
    assert provisioned["ok"] is True
    lease_id = provisioned["lease"]["lease_id"]

    launched = dispatch_browser_farm(
        "launch",
        {"lease_id": lease_id, "urls": ["https://example.com"], "dry_run": True},
        farm=farm,
    )
    assert launched["ok"] is True
    assert launched["dry_run"] is True

    tab_group = dispatch_browser_farm(
        "open_tab_group",
        {
            "lease_id": lease_id,
            "tab_group_id": "tg_dispatch",
            "title": "Dispatch Group",
            "urls": ["https://example.com/1"],
        },
        farm=farm,
    )
    assert tab_group["ok"] is True
    assert tab_group["tab_group"]["tab_group_id"] == "tg_dispatch"

    hw_receipt = dispatch_browser_farm(
        "hardware_action",
        {
            "lease_id": lease_id,
            "action_type": "mouse_click",
            "payload": {"x": 42, "y": 84},
        },
        farm=farm,
    )
    assert hw_receipt["ok"] is True
    assert hw_receipt["focus_steal_prevented"] is True

    released = dispatch_browser_farm(
        "release",
        {"lease_id": lease_id, "cleanup_dir": True},
        farm=farm,
    )
    assert released["ok"] is True
    assert released["released"] is True
    assert dispatch_browser_farm("status", farm=farm)["active_count"] == 0


# ---------------------------------------------------------------------------
# mosaic_recorder.py behavioral tests
# ---------------------------------------------------------------------------


def test_validate_capture_output_path_allows_private_zones_and_blocks_tracked_dirs(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]

    ops_capture = repo_root / ".ops" / "captures" / "test.mp4"
    tmp_capture = tmp_path / "test.mp4"

    assert validate_capture_output_path(ops_capture, repo_root=repo_root) == ops_capture.resolve()
    assert validate_capture_output_path(tmp_capture, repo_root=repo_root) == tmp_capture.resolve()

    for forbidden in (
        repo_root / "fractalpus" / "out.mp4",
        repo_root / "scripts" / "out.mp4",
        repo_root / "tests" / "out.mp4",
        repo_root / "docs" / "out.mp4",
        repo_root / "out.mp4",
    ):
        with pytest.raises(PrivacyRailError):
            validate_capture_output_path(forbidden, repo_root=repo_root)


@pytest.mark.parametrize(
    ("seat_count", "expected_grid"),
    [
        (1, (1, 1)),
        (2, (2, 1)),
        (4, (2, 2)),
        (6, (3, 2)),
        (9, (3, 3)),
        (16, (4, 4)),
    ],
)
def test_compute_mosaic_grid_layouts(
    seat_count: int,
    expected_grid: tuple[int, int],
) -> None:
    assert compute_mosaic_grid(seat_count) == expected_grid


@pytest.mark.parametrize("bad_count", [0, -1, -8])
def test_compute_mosaic_grid_rejects_non_positive(bad_count: int) -> None:
    with pytest.raises(MosaicRecorderError):
        compute_mosaic_grid(bad_count)


def test_encode_and_decode_png_rgb_roundtrip_pixel_accuracy() -> None:
    width, height = 4, 3
    pixels = [
        (255, 0, 0),
        (0, 255, 0),
        (0, 0, 255),
        (255, 255, 0),
        (0, 255, 255),
        (255, 0, 255),
        (12, 34, 56),
        (78, 90, 123),
        (200, 100, 50),
        (10, 20, 30),
        (250, 250, 250),
        (0, 0, 0),
    ]
    raw_rgb = b"".join(bytes(px) for px in pixels)
    png_bytes = encode_rgb_png(raw_rgb, width, height)
    decoded_rgb, dec_w, dec_h = decode_png_rgb(png_bytes)

    assert (dec_w, dec_h) == (width, height)
    assert decoded_rgb == raw_rgb


def test_composite_mosaic_frame_2x2_quadrant_center_pixels() -> None:
    red = (220, 20, 30)
    green = (30, 210, 40)
    blue = (25, 60, 230)
    yellow = (240, 220, 20)

    cfg = MosaicConfig(
        tile_width=40,
        tile_height=40,
        border_px=2,
        hud_height=0,
        show_hud=False,
    )
    seats = [
        SeatFrameInput(seat_id="s1", rgb_bytes=_solid_rgb(16, 16, red), width=16, height=16),
        SeatFrameInput(seat_id="s2", rgb_bytes=_solid_rgb(16, 16, green), width=16, height=16),
        SeatFrameInput(seat_id="s3", rgb_bytes=_solid_rgb(16, 16, blue), width=16, height=16),
        SeatFrameInput(seat_id="s4", rgb_bytes=_solid_rgb(16, 16, yellow), width=16, height=16),
    ]

    png_bytes, out_w, out_h, cols, rows = composite_mosaic_frame(seats, cfg)
    assert (cols, rows) == (2, 2)
    decoded_rgb, dec_w, dec_h = decode_png_rgb(png_bytes)
    assert (dec_w, dec_h) == (out_w, out_h)

    # Centers of each of the 4 quadrants:
    # border=2, tile=40 -> col0 x=[2..42) center=22, col1 x=[44..84) center=64
    assert _pixel_at(decoded_rgb, out_w, 22, 22) == red
    assert _pixel_at(decoded_rgb, out_w, 64, 22) == green
    assert _pixel_at(decoded_rgb, out_w, 22, 64) == blue
    assert _pixel_at(decoded_rgb, out_w, 64, 64) == yellow


def test_mosaic_recorder_png_and_mp4_finalize_and_privacy_rail(tmp_path: Path) -> None:
    fake_repo = tmp_path / "repo"
    fake_repo.mkdir()
    recorder = MosaicRecorder(
        MosaicConfig(tile_width=32, tile_height=24, border_px=2, hud_height=4, fps=5),
        repo_root=fake_repo,
    )

    frame_1 = [
        SeatFrameInput(seat_id="s1", rgb_bytes=_solid_rgb(8, 8, (200, 10, 10)), width=8, height=8),
        SeatFrameInput(seat_id="s2", rgb_bytes=_solid_rgb(8, 8, (10, 200, 10)), width=8, height=8),
    ]
    frame_2 = [
        SeatFrameInput(seat_id="s1", rgb_bytes=_solid_rgb(8, 8, (10, 10, 200)), width=8, height=8),
        SeatFrameInput(seat_id="s2", rgb_bytes=_solid_rgb(8, 8, (200, 200, 10)), width=8, height=8),
    ]

    meta_1 = recorder.record_frame(frame_1)
    meta_2 = recorder.record_frame(frame_2)
    assert meta_1["frame_index"] == 0
    assert meta_2["frame_index"] == 1
    assert meta_2["seat_count"] == 2

    latest_png_path = tmp_path / "latest.png"
    saved_png = recorder.save_latest_png(latest_png_path)
    assert saved_png.is_file()
    raw_png = saved_png.read_bytes()
    assert raw_png.startswith(b"\x89PNG\r\n\x1a\n")
    _, png_w, png_h = decode_png_rgb(raw_png)
    assert png_w == meta_2["width"]
    assert png_h == meta_2["height"]

    # Tracked repo path must be refused BEFORE creating any file or directory.
    forbidden_mp4 = fake_repo / "fractalpus" / "illegal.mp4"
    with pytest.raises(PrivacyRailError):
        recorder.finalize_mp4(forbidden_mp4)
    assert not forbidden_mp4.exists()

    mp4_path = tmp_path / "mosaic.mp4"
    receipt = recorder.finalize_mp4(mp4_path)
    assert receipt.ok is True
    assert Path(receipt.output_path).is_file()
    mp4_bytes = mp4_path.read_bytes()
    assert b"ftyp" in mp4_bytes[:32]
    assert receipt.bytes_written == len(mp4_bytes)
    assert receipt.bytes_written > 0
    assert receipt.sha256 == hashlib.sha256(mp4_bytes).hexdigest()
    assert receipt.frame_count == 2
    assert receipt.seat_count == 2
    assert receipt.encoder in {"ffmpeg", "fallback_container"}


def test_dispatch_mosaic_recorder_end_to_end(tmp_path: Path) -> None:
    fake_repo = tmp_path / "repo"
    fake_repo.mkdir()
    recorder = MosaicRecorder(
        MosaicConfig(tile_width=32, tile_height=24, border_px=2, hud_height=4, fps=5),
        repo_root=fake_repo,
    )

    status_resp = dispatch_mosaic_recorder("status", recorder=recorder)
    assert status_resp["ok"] is True
    assert status_resp["status"]["frame_count"] == 0

    layout_resp = dispatch_mosaic_recorder("layout", {"seat_count": 6}, recorder=recorder)
    assert layout_resp["ok"] is True
    assert (layout_resp["grid_cols"], layout_resp["grid_rows"]) == (3, 2)

    valid_path = tmp_path / "dispatch_mosaic.mp4"
    val_resp = dispatch_mosaic_recorder(
        "validate_path",
        {"output_path": str(valid_path), "repo_root": str(fake_repo)},
        recorder=recorder,
    )
    assert val_resp["ok"] is True
    assert Path(val_resp["output_path"]) == valid_path.resolve()

    rec_resp = dispatch_mosaic_recorder(
        "record_frame",
        {
            "seat_frames": [
                {
                    "seat_id": "seat-1",
                    "rgb_bytes": _solid_rgb(8, 8, (180, 40, 40)),
                    "width": 8,
                    "height": 8,
                },
                {
                    "seat_id": "seat-2",
                    "rgb_bytes": _solid_rgb(8, 8, (40, 180, 40)),
                    "width": 8,
                    "height": 8,
                },
            ]
        },
        recorder=recorder,
    )
    assert rec_resp["ok"] is True
    assert rec_resp["frame_index"] == 0
    assert rec_resp["seat_count"] == 2

    fin_resp = dispatch_mosaic_recorder(
        "finalize_mp4",
        {"output_path": str(valid_path)},
        recorder=recorder,
    )
    assert fin_resp["ok"] is True
    assert fin_resp["receipt"]["frame_count"] == 1
    assert fin_resp["receipt"]["seat_count"] == 2
    assert valid_path.is_file()


def test_runtime_wires_browser_farm_and_mosaic_recorder(tmp_path: Path) -> None:
    runtime = GhostHandsRuntime(repo_root=tmp_path)

    assert "fractalpus.ghost_hands.browser_farm" in WIRED_ORGAN_IDS
    assert "fractalpus.ghost_hands.mosaic_recorder" in WIRED_ORGAN_IDS

    initial_status = runtime.status()
    assert "fractalpus.ghost_hands.browser_farm" in initial_status["wired_organs"]
    assert "fractalpus.ghost_hands.mosaic_recorder" in initial_status["wired_organs"]
    assert initial_status["browser_farm_initialized"] is False
    assert initial_status["mosaic_recorder_initialized"] is False

    farm_status = runtime.dispatch_browser_farm("status")
    assert farm_status["ok"] is True
    assert farm_status["active_count"] == 0

    headroom = runtime.probe_browser_farm_headroom()
    assert isinstance(headroom, HeadroomSnapshot)
    assert headroom.free_ram_mb >= 0
    assert headroom.recommended_concurrency >= 1

    layout = runtime.dispatch_mosaic_recorder("layout", {"seat_count": 4})
    assert layout["ok"] is True
    assert (layout["grid_cols"], layout["grid_rows"]) == (2, 2)

    final_status = runtime.status()
    assert final_status["browser_farm_initialized"] is True
    assert final_status["mosaic_recorder_initialized"] is True
