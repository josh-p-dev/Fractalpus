"""Tests for the Ghost Hands hybrid browser + desktop proof bundle demo."""

from __future__ import annotations

import json
import struct
import subprocess
import sys
import zlib
from pathlib import Path
from unittest import mock

import pytest

from fractalpus.ghost_hands.cdp_channel import find_chromium_executable
from fractalpus.ghost_hands.crucibles.hybrid_browser_desktop_demo import (
    HybridDemoConfig,
    capture_hwnd_png,
    compute_interior_pixel_delta,
    resolve_ghost_hands_cli,
    run_hybrid_browser_desktop_demo,
    validate_proof_bundle_dir,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_rgb_png(
    path: Path,
    width: int,
    height: int,
    bg: tuple[int, int, int] = (240, 240, 240),
    rect: tuple[int, int, int, int, tuple[int, int, int]] | None = None,
) -> Path:
    """Write a minimal valid 8-bit RGB PNG using only stdlib struct + zlib."""
    rows = bytearray()
    for y in range(height):
        rows.append(0)  # PNG filter type: None
        for x in range(width):
            color = bg
            if rect is not None:
                rx0, ry0, rx1, ry1, rcolor = rect
                if rx0 <= x < rx1 and ry0 <= y < ry1:
                    color = rcolor
            rows.extend(color)

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(rows))
    png = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")
    path.write_bytes(png)
    return path


def test_validate_proof_bundle_dir_accepts_default_and_custom(tmp_path: Path) -> None:
    captures_root = (tmp_path / ".ops" / "captures").resolve()

    default_dir = validate_proof_bundle_dir(tmp_path, None)
    assert default_dir.resolve().is_relative_to(captures_root)
    assert default_dir.exists()

    custom_rel = Path(".ops") / "captures" / "custom-bundle"
    custom_dir = validate_proof_bundle_dir(tmp_path, custom_rel)
    assert custom_dir.resolve() == (captures_root / "custom-bundle").resolve()
    assert custom_dir.exists()


def test_validate_proof_bundle_dir_rejects_traversal_and_external(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        validate_proof_bundle_dir(tmp_path, Path(".ops/captures/../../outside"))

    external_dir = tmp_path.parent / "outside-captures"
    with pytest.raises(ValueError):
        validate_proof_bundle_dir(tmp_path, external_dir)


def test_resolve_ghost_hands_cli_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_cli = tmp_path / "custom-ghost-hands-cli.exe"
    fake_cli.write_bytes(b"stub")
    monkeypatch.setenv("FRACTALPUS_GHOST_HANDS_CLI", str(fake_cli))

    resolved = resolve_ghost_hands_cli(tmp_path)
    assert resolved is not None
    assert resolved.resolve() == fake_cli.resolve()


def test_resolve_ghost_hands_cli_repo_release_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRACTALPUS_GHOST_HANDS_CLI", raising=False)
    release_cli = tmp_path / "crates" / "fractalpus-ghost-hands" / "target" / "release" / "ghost-hands-cli.exe"
    release_cli.parent.mkdir(parents=True, exist_ok=True)
    release_cli.write_bytes(b"stub")

    resolved = resolve_ghost_hands_cli(tmp_path)
    assert resolved is not None
    assert resolved.resolve() == release_cli.resolve()


def test_capture_hwnd_png_falls_back_on_cli_timeout(tmp_path: Path) -> None:
    out_path = tmp_path / "capture.png"
    fake_cli = tmp_path / "ghost-hands-cli.exe"
    fake_cli.write_bytes(b"stub")

    def _fake_print_window(hwnd: int, dest: Path) -> dict[str, object]:
        _write_rgb_png(dest, 40, 40, bg=(20, 120, 200))
        return {
            "ok": True,
            "path": str(dest),
            "backend": "win32_printwindow_gdi",
            "width": 40,
            "height": 40,
            "non_blank": True,
        }

    with (
        mock.patch(
            "fractalpus.ghost_hands.crucibles.hybrid_browser_desktop_demo.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=[str(fake_cli)], timeout=0.5),
        ) as mock_run,
        mock.patch(
            "fractalpus.ghost_hands.crucibles.hybrid_browser_desktop_demo._capture_hwnd_print_window",
            side_effect=_fake_print_window,
        ) as mock_pw,
    ):
        result = capture_hwnd_png(12345, out_path, cli_path=fake_cli, timeout_sec=0.5)

    assert mock_run.called
    assert mock_pw.called
    assert out_path.exists() and out_path.stat().st_size > 0
    assert isinstance(result, dict)
    assert "timeout" in str(result).lower() or "print_window" in str(result).lower() or result.get("ok") is True


def test_compute_interior_pixel_delta_identical_and_changed(tmp_path: Path) -> None:
    before = _write_rgb_png(tmp_path / "before.png", 100, 100, bg=(255, 255, 255))
    same = _write_rgb_png(tmp_path / "same.png", 100, 100, bg=(255, 255, 255))
    after = _write_rgb_png(
        tmp_path / "after.png",
        100,
        100,
        bg=(255, 255, 255),
        rect=(30, 30, 70, 70, (10, 90, 220)),
    )

    same_delta = compute_interior_pixel_delta(before, same)
    assert same_delta["changed_pixels"] == 0
    assert same_delta["passed"] is False

    diff_delta = compute_interior_pixel_delta(before, after)
    assert diff_delta["changed_pixels"] > 0
    assert diff_delta["non_blank_after"] is True
    assert diff_delta["passed"] is True


@pytest.mark.parametrize("subcommand", [["ghost-hands", "demo", "--help"], ["hands", "demo", "--help"]])
def test_cli_demo_help_wiring(subcommand: list[str]) -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "scripts.fractalpus_cli", *subcommand],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr: {proc.stderr}"
    assert "--proof-bundle" in proc.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="Live Win32 HWND hybrid demo requires Windows")
def test_live_hybrid_browser_desktop_demo_end_to_end(tmp_path: Path) -> None:
    if find_chromium_executable() is None:
        pytest.skip("No Chromium/Edge executable available")

    (tmp_path / ".ops" / "captures").mkdir(parents=True, exist_ok=True)
    receipt = run_hybrid_browser_desktop_demo(HybridDemoConfig(repo_root=tmp_path, run_jev_check=False))

    assert receipt["live_verified"] is True
    assert receipt["browser"]["interior_delta"]["passed"] is True
    assert receipt["desktop"]["interior_delta"]["passed"] is True
    assert receipt["desktop"]["app_kind"] != "notepad"

    bundle_dir = Path(receipt["bundle_dir"])
    for png_name in ("browser_before.png", "browser_after.png", "desktop_before.png", "desktop_after.png"):
        png_path = bundle_dir / png_name
        assert png_path.exists(), f"Missing {png_name}"
        assert png_path.stat().st_size > 0, f"Empty {png_name}"

    assert (bundle_dir / "index.html").exists()
    assert (bundle_dir / "receipt.json").exists()

    smartscript_path = bundle_dir / "workflow.smartscript.json"
    assert smartscript_path.exists()
    smartscript = json.loads(smartscript_path.read_text(encoding="utf-8"))
    assert smartscript.get("schema") == "smartscript.v2" or smartscript.get("version") == "2.0"
