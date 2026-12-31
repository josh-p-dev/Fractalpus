"""Behavioral tests for StageA-1: Cold Unseen-App Live Execution Proof (#5510)."""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.ghost_hands.browser_farm import BrowserFarm
from fractalpus.ghost_hands.browser_farm import (
    CanonLawViolationError as BrowserFarmCanonLawViolationError,
)
from fractalpus.ghost_hands.closed_loop_agent import (
    CanonLawViolationError as ClosedLoopCanonLawViolationError,
)
from fractalpus.ghost_hands.closed_loop_agent import (
    ClosedLoopAgent,
    InputActionSpec,
    ObservationFrame,
    compute_pixel_delta_ratio,
    encode_png_rgb,
)
from fractalpus.ghost_hands.mosaic_recorder import PrivacyRailError
from fractalpus.ghost_hands.perception import extract_readonly_ax_elements
from fractalpus.ghost_hands.seat_runtime import (
    CanonLawViolationError as SeatCanonLawViolationError,
)
from fractalpus.ghost_hands.seat_runtime import NativeWindowsVirtualDesktopSeat
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from scripts.config_loader import MODEL_SLUG_JEV_1_16_0
from scripts.run_ghost_hands_stage_a_proof import (
    _normalize_win32_uia_tree,
    bgr_buffer_to_png_rgb,
    run_stage_a_proof,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "run_ghost_hands_stage_a_proof.py"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
REQUIRED_MANIFEST_KEYS = frozenset(
    {
        "seat_id",
        "label",
        "capture_source",
        "before_png",
        "after_png",
        "png_path",
        "gear",
        "latency_ms",
        "pixel_delta_ratio",
    }
)


def _assert_valid_png_file(path_value: str | Path) -> bytes:
    path = Path(path_value)
    assert path.is_file(), f"Expected PNG file to exist: {path}"
    data = path.read_bytes()
    assert data.startswith(PNG_SIGNATURE), f"File is not a valid PNG: {path}"
    assert len(data) > len(PNG_SIGNATURE)
    return data


def _assert_receipt_contract(receipt: dict, *, expected_min_apps: int, expected_profiles: int) -> None:
    assert receipt["passed"] is True
    assert receipt["mode"] == "portable"
    assert receipt["model_slug"] == MODEL_SLUG_JEV_1_16_0
    assert receipt["dual_surface_verified"] is True

    unseen_apps = receipt["unseen_apps_tested"]
    assert isinstance(unseen_apps, list)
    assert len(unseen_apps) >= expected_min_apps
    for app in unseen_apps:
        assert app["capture_source"] == "portable_synthetic"
        assert app.get("surface_kind")
        assert app.get("hardware_driver")
        assert "jev_call_id" in app
        assert app["gear0_hit_on_second_step"] is True
        assert app["pixel_delta_ratio"] > 0.0
        before_bytes = _assert_valid_png_file(app["before_png"])
        after_bytes = _assert_valid_png_file(app["after_png"])
        measured_delta = compute_pixel_delta_ratio(before_bytes, after_bytes)
        assert measured_delta > 0.0

    chrome_profiles = receipt["chrome_profiles_tested"]
    assert isinstance(chrome_profiles, list)
    assert len(chrome_profiles) >= expected_profiles
    for profile in chrome_profiles:
        assert profile["capture_source"] == "portable_synthetic"
        assert profile["hardware_action_verified"] is True
        assert profile.get("hardware_driver")
        assert "jev_call_id" in profile
        _assert_valid_png_file(profile["before_png"])
        _assert_valid_png_file(profile["after_png"])
        png_path = profile.get("png_path") or profile.get("frame_png")
        assert png_path, f"Chrome profile entry missing PNG path: {profile}"
        _assert_valid_png_file(png_path)

    popup = receipt["popup_recovery"]
    assert popup["capture_source"] == "portable_synthetic"
    assert popup["popup_recovered"] is True
    assert popup["hard_wall_paused"] is True
    assert popup["hard_wall_dispatched"] is False
    assert popup.get("hardware_driver")
    assert "jev_call_id" in popup
    assert popup["all_hard_walls_paused"] is True

    native_surface = receipt["native_windows_surface"]
    assert native_surface["desktop_index"] == 2
    assert native_surface["desktop_1_protected"] is True
    assert native_surface["focus_stolen"] is False
    assert native_surface["within_14us_budget"] is True
    assert native_surface["yield_latency_median_us"] <= 14.0
    assert native_surface["sendinput_struct_verified"] is True
    assert native_surface["real_uia_element_count"] >= 0

    isolation = receipt["desktop_1_isolation"]
    assert isolation["desktop_1_protected"] is True
    assert isolation["focus_stolen"] is False

    neg_checks = receipt["canon_law_1_negative_checks"]
    assert neg_checks["all_blocked"] is True

    gear0 = receipt["world_state_gear0_writeback"]
    assert gear0["gear0_hit_on_second_lookup"] is True

    gates = receipt["gates"]
    assert gates["anti_app_overfit_gate_ok"] is True
    assert gates["no_cul_gate_ok"] is True
    assert gates["zero_app_mentions_in_ghost_hands"] is True

    manifest = receipt["seat_frames_manifest"]
    assert isinstance(manifest, list)
    assert len(manifest) >= expected_min_apps
    for entry in manifest:
        assert REQUIRED_MANIFEST_KEYS.issubset(entry.keys())
        assert entry["capture_source"] == "portable_synthetic"
        _assert_valid_png_file(entry["before_png"])
        _assert_valid_png_file(entry["after_png"])
        _assert_valid_png_file(entry["png_path"])


def test_stage_a_portable_proof_python_api(tmp_path: Path) -> None:
    output_dir = tmp_path / "stage_a_api"
    receipt = run_stage_a_proof(
        output_dir=output_dir,
        mode="portable",
        min_apps=5,
        chrome_profiles=3,
        repo_root=REPO_ROOT,
    )

    _assert_receipt_contract(receipt, expected_min_apps=5, expected_profiles=3)

    receipt_path = output_dir / "stage_a_proof_receipt.json"
    assert receipt_path.is_file()
    disk_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert disk_receipt["passed"] is True
    assert disk_receipt["model_slug"] == MODEL_SLUG_JEV_1_16_0
    assert len(disk_receipt["unseen_apps_tested"]) == len(receipt["unseen_apps_tested"])
    assert len(disk_receipt["chrome_profiles_tested"]) == len(receipt["chrome_profiles_tested"])


def test_stage_a_portable_proof_cli_subprocess(tmp_path: Path) -> None:
    cli_out = tmp_path / "stage_a_cli"
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--output-dir",
            str(cli_out),
            "--mode",
            "portable",
            "--min-apps",
            "5",
            "--chrome-profiles",
            "3",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode == 0, f"CLI failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"
    payload = json.loads(proc.stdout)
    _assert_receipt_contract(payload, expected_min_apps=5, expected_profiles=3)

    receipt_path = cli_out / "stage_a_proof_receipt.json"
    assert receipt_path.is_file()
    disk_payload = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert disk_payload["passed"] is True


@pytest.mark.parametrize("tracked_subdir", ["fractalpus", "scripts"])
def test_stage_a_privacy_rail_blocks_tracked_repo_dirs(tracked_subdir: str) -> None:
    forbidden_dir = REPO_ROOT / tracked_subdir / "stage_a_forbidden"
    assert not forbidden_dir.exists()

    with pytest.raises(PrivacyRailError):
        run_stage_a_proof(
            output_dir=forbidden_dir,
            mode="portable",
            min_apps=5,
            chrome_profiles=3,
            repo_root=REPO_ROOT,
        )
    assert not forbidden_dir.exists()

    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--output-dir",
            str(forbidden_dir),
            "--mode",
            "portable",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode != 0
    assert not forbidden_dir.exists()


@pytest.mark.parametrize("bypass_action", ["runtime_evaluate", "wm_settext", "cli_bypass"])
def test_canon_law_1_direct_negative_checks(tmp_path: Path, bypass_action: str) -> None:
    # 1. NativeWindowsVirtualDesktopSeat
    seat = NativeWindowsVirtualDesktopSeat(
        seat_id="test-seat-canon",
        desktop_index=2,
        allow_desktop_1_focus_steal=False,
    )
    with pytest.raises(SeatCanonLawViolationError):
        seat.send_hardware_input({"kind": bypass_action})

    # 2. BrowserFarm forbidden action + --remote-debugging-port
    farm = BrowserFarm(profiles_root=tmp_path / "profiles", repo_root=REPO_ROOT)
    lease = farm.provision_profile("canon_test_agent")
    try:
        farm_action = "runtime.evaluate" if bypass_action == "runtime_evaluate" else bypass_action
        with pytest.raises(BrowserFarmCanonLawViolationError):
            farm.send_hardware_action(lease.lease_id, farm_action)

        with pytest.raises(BrowserFarmCanonLawViolationError):
            farm.launch_browser(
                lease.lease_id,
                urls=["about:blank"],
                dry_run=True,
                extra_args=["--remote-debugging-port=9222"],
            )
    finally:
        farm.release_profile(lease.lease_id, cleanup_dir=True)

    # 3. ClosedLoopAgent(strict_canon_law=True)
    obs = ObservationFrame(
        window_title="Canon Law Test Window",
        frame_png=encode_png_rgb(4, 4, b"\x10\x20\x30" * 16),
    )
    agent = ClosedLoopAgent(
        observer=lambda: obs,
        strict_canon_law=True,
    )
    with pytest.raises(ClosedLoopCanonLawViolationError):
        agent.step(InputActionSpec(intent="Attempt bypass", action_type=bypass_action))


def test_real_png_pixel_delta_verification(tmp_path: Path) -> None:
    output_dir = tmp_path / "stage_a_delta"
    receipt = run_stage_a_proof(
        output_dir=output_dir,
        mode="portable",
        min_apps=5,
        chrome_profiles=3,
        repo_root=REPO_ROOT,
    )
    assert receipt["passed"] is True

    for app in receipt["unseen_apps_tested"]:
        before_bytes = _assert_valid_png_file(app["before_png"])
        after_bytes = _assert_valid_png_file(app["after_png"])
        assert compute_pixel_delta_ratio(before_bytes, after_bytes) > 0.0
        assert compute_pixel_delta_ratio(before_bytes, before_bytes) == 0.0
        assert compute_pixel_delta_ratio(after_bytes, after_bytes) == 0.0

    # Independent synthetic encode_png_rgb check
    frame_a = encode_png_rgb(4, 4, b"\x00\x00\x00" * 16)
    frame_b = encode_png_rgb(4, 4, b"\xff\xff\xff" + b"\x00\x00\x00" * 15)
    assert compute_pixel_delta_ratio(frame_a, frame_a) == 0.0
    assert compute_pixel_delta_ratio(frame_a, frame_b) == pytest.approx(1.0 / 16.0)


def test_zero_overfit_no_tested_app_mentions_in_ghost_hands(tmp_path: Path) -> None:
    output_dir = tmp_path / "stage_a_overfit"
    receipt = run_stage_a_proof(
        output_dir=output_dir,
        mode="portable",
        min_apps=5,
        chrome_profiles=3,
        repo_root=REPO_ROOT,
    )
    assert receipt["passed"] is True

    ghost_hands_dir = REPO_ROOT / "fractalpus" / "ghost_hands"
    source_files = sorted(ghost_hands_dir.rglob("*.py"))
    assert source_files

    app_tokens: set[str] = set()
    for app in receipt["unseen_apps_tested"]:
        for key in ("slug", "name", "app_slug", "app_name"):
            raw = app.get(key)
            if isinstance(raw, str) and raw.strip():
                cleaned = raw.strip().lower()
                app_tokens.add(cleaned)
                if cleaned.endswith(".exe"):
                    app_tokens.add(cleaned[:-4])
    assert app_tokens, "Expected tested app entries to expose slug/name metadata"

    for py_file in source_files:
        text_lower = py_file.read_text(encoding="utf-8").lower()
        for token in app_tokens:
            pattern = re.compile(rf"\b{re.escape(token)}\b")
            assert not pattern.search(text_lower), (
                f"Overfit violation: tested app token {token!r} found in {py_file}"
            )


def _read_png_dimensions(png_bytes: bytes) -> tuple[int, int]:
    assert png_bytes.startswith(PNG_SIGNATURE)
    w = int.from_bytes(png_bytes[16:20], "big")
    h = int.from_bytes(png_bytes[20:24], "big")
    return w, h


def test_bgr_buffer_to_png_rgb_channel_swap_stride_orientation_and_downscale() -> None:
    # 1. 3x2 image: row_bytes=9, 4-byte aligned stride=12 (3 bytes padding per row).
    # Top row: pure Blue in BGR (255, 0, 0) -> RGB (0, 0, 255).
    # Bottom row: pure Red in BGR (0, 0, 255) -> RGB (255, 0, 0).
    top_row = bytes([255, 0, 0] * 3) + b"\x99\x88\x77"
    bot_row = bytes([0, 0, 255] * 3) + b"\x66\x55\x44"
    bgr_top_down = top_row + bot_row
    png_td = bgr_buffer_to_png_rgb(bgr_top_down, 3, 2, stride=12, top_down=True)
    assert _read_png_dimensions(png_td) == (3, 2)

    expected_rgb = bytes([0, 0, 255] * 3 + [255, 0, 0] * 3)
    expected_png = encode_png_rgb(3, 2, expected_rgb)
    assert compute_pixel_delta_ratio(png_td, expected_png) == 0.0

    # 2. Bottom-up DIB with rows reversed should match the exact same RGB image.
    bgr_bottom_up = bot_row + top_row
    png_bu = bgr_buffer_to_png_rgb(bgr_bottom_up, 3, 2, stride=12, top_down=False)
    assert compute_pixel_delta_ratio(png_bu, expected_png) == 0.0

    # 3. Downscaling to max_width/max_height preserves aspect ratio and stays within bounds.
    w, h = 800, 600
    stride = ((w * 3 + 3) // 4) * 4
    buf = bytearray(stride * h)
    png_scaled = bgr_buffer_to_png_rgb(buf, w, h, stride=stride, max_width=640, max_height=360)
    out_w, out_h = _read_png_dimensions(png_scaled)
    assert out_w <= 640 and out_h <= 360
    assert out_w == 480 and out_h == 360


def test_stage_a_proof_zero_hollowing_patterns() -> None:
    source = SCRIPT_PATH.read_text(encoding="utf-8")

    for forbidden in ("PostMessageW", "SetWindowPos", "WM_CLOSE", "Activate {slug}"):
        assert forbidden not in source, (
            f"Hollowing pattern {forbidden!r} found in {SCRIPT_PATH}"
        )

    tree = ast.parse(source, filename=str(SCRIPT_PATH))

    imported_model_slug = False
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "scripts.config_loader"
            and any(alias.name == "MODEL_SLUG_JEV_1_16_0" for alias in node.names)
        ):
            imported_model_slug = True

        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert node.value != MODEL_SLUG_JEV_1_16_0, (
                f"Hardcoded duplicate model slug literal {MODEL_SLUG_JEV_1_16_0!r} "
                f"found in {SCRIPT_PATH}"
            )

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
            node.name == "_actuator" or node.name.endswith("_actuator")
        ):
            segment = ast.get_source_segment(source, node) or ""
            assert "win32_sendinput" not in segment, (
                f"Stub actuator {node.name!r} must not reference 'win32_sendinput'"
            )
            for child in ast.walk(node):
                if isinstance(child, ast.Constant) and isinstance(child.value, str):
                    assert "win32_sendinput" not in child.value, (
                        f"Stub actuator {node.name!r} must not reference 'win32_sendinput'"
                    )

    assert imported_model_slug, (
        f"Expected {SCRIPT_PATH} to import MODEL_SLUG_JEV_1_16_0 from scripts.config_loader"
    )


def test_normalize_win32_uia_tree_nodes_to_children() -> None:
    nodes = [
        {"role": "window", "name": "Sample Window", "bbox_px": (0, 0, 800, 600)},
        {"role": "button", "name": "OK", "bbox_px": (10, 10, 80, 30)},
    ]
    raw_with_nodes = {"read_only": True, "nodes": nodes}
    normalized = _normalize_win32_uia_tree(raw_with_nodes)
    assert normalized["role"] == "desktop"
    assert normalized["name"] == "Windows Desktop"
    assert normalized["children"] == nodes

    ax_elements = extract_readonly_ax_elements(normalized)
    assert len(ax_elements) >= len(nodes)
    assert all(bool(el.readonly) for el in ax_elements)

    existing = {"role": "window", "name": "Existing", "children": [{"role": "button", "name": "Run"}]}
    assert _normalize_win32_uia_tree(existing) is existing

