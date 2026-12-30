"""Behavioral tests for Chromium Windows/NTFS Docker bind-mount atomic rename cure.

Covers Canon Law 1 container-local download staging (``/tmp/gh_downloads`` ->
``/downloads``), incomplete temp-file rejection, magic-byte verification,
background rename stabilization, and live entrypoints in
``docker_seat_runtime`` and ``real_browser_bridge``.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import threading
import time
from pathlib import Path

import pytest

from fractalpus.ghost_hands.docker_seat_runtime import (
    CHROMIUM_LOCAL_DOWNLOAD_DIR,
    CHROMIUM_MOUNT_DOWNLOAD_DIR,
    DockerSeatRuntime,
    build_chromium_atomic_download_mounts,
    build_chromium_local_download_setup_script,
    finalize_staged_downloads,
    is_incomplete_chromium_download,
    verify_asset_magic_bytes,
)
from fractalpus.ghost_hands.real_browser_bridge import (
    _BaseRealBrowser,
    configure_chromium_download_preferences,
)


def _jpeg_bytes(payload: bytes = b"fake-jpeg-scan-data-0123456789") -> bytes:
    return b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01" + payload + b"\xff\xd9"


@pytest.mark.parametrize(
    "filename",
    [
        "texture.jpg.crdownload",
        "TEXTURE.JPG.CRDOWNLOAD",
        ".org.chromium.Chromium.abc123",
        ".com.google.Chrome.xyz789",
        "archive.zip.part",
        "asset.blend.tmp",
        ".~lock.texture.jpg",
    ],
)
def test_is_incomplete_chromium_download_rejects_temp_names(filename: str) -> None:
    assert is_incomplete_chromium_download(filename) is True


@pytest.mark.parametrize(
    "filename",
    [
        "rusty_metal_02_diff_1k.jpg",
        "wood_floor_nor_gl_2k.png",
        "studio_small_09_4k.exr",
        "scene_export.blend",
        "pack_v1.zip",
    ],
)
def test_is_incomplete_chromium_download_accepts_finalized_names(filename: str) -> None:
    assert is_incomplete_chromium_download(filename) is False


def test_finalize_staged_downloads_never_promotes_incomplete_files(tmp_path: Path) -> None:
    staging = tmp_path / "gh_downloads"
    target = tmp_path / "downloads"
    staging.mkdir()

    jpeg = _jpeg_bytes()
    (staging / "partial.jpg.crdownload").write_bytes(jpeg)
    (staging / ".org.chromium.Chromium.abc123").write_bytes(jpeg)
    (staging / ".com.google.Chrome.xyz").write_bytes(jpeg)
    (staging / "chunk.bin.part").write_bytes(jpeg)
    (staging / "work.tmp").write_bytes(jpeg)
    (staging / ".~hidden.jpg").write_bytes(jpeg)

    receipts = finalize_staged_downloads(
        staging,
        target,
        timeout_s=0.1,
        poll_interval_s=0.02,
    )

    assert receipts == []
    assert list(target.iterdir()) == []


@pytest.mark.parametrize(
    ("filename", "content", "expected_format"),
    [
        ("photo.jpg", _jpeg_bytes(), "jpeg"),
        ("sprite.png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRfake", "png"),
        ("env.exr", b"\x76\x2f\x31\x01\x02\x00\x00\x00exrheader", "exr"),
        ("bundle.zip", b"PK\x03\x04\x14\x00\x00\x00zipbody", "zip"),
        ("model.blend", b"BLENDER-v306REND", "blend"),
        ("thumb.webp", b"RIFF\x24\x00\x00\x00WEBPVP8 fake", "webp"),
        ("click.wav", b"RIFF\x24\x00\x00\x00WAVEfmt fake", "wav"),
    ],
)
def test_verify_asset_magic_bytes_accepts_real_formats(
    tmp_path: Path,
    filename: str,
    content: bytes,
    expected_format: str,
) -> None:
    asset = tmp_path / filename
    asset.write_bytes(content)

    result = verify_asset_magic_bytes(asset)

    assert result["valid"] is True
    assert result["magic_verified"] is True
    assert result["detected_format"] == expected_format
    assert result["size_bytes"] == len(content)


def test_verify_asset_magic_bytes_rejects_empty_corrupt_and_html_404(tmp_path: Path) -> None:
    staging = tmp_path / "gh_downloads"
    target = tmp_path / "downloads"
    staging.mkdir()

    empty_file = staging / "empty.jpg"
    empty_file.write_bytes(b"")

    corrupt_file = staging / "corrupt.jpg"
    corrupt_file.write_bytes(b"\x01\x02\x03\x04not-an-image-at-all")

    html_404_file = staging / "rusty_metal_02_diff_1k.jpg"
    html_404_file.write_bytes(
        b"<!DOCTYPE html><html><head><title>404 Not Found</title></head>"
        b"<body><h1>404 Not Found</h1></body></html>"
    )

    for bad_path in (empty_file, corrupt_file, html_404_file):
        result = verify_asset_magic_bytes(bad_path)
        assert result["valid"] is False
        assert result["magic_verified"] is False

    receipts = finalize_staged_downloads(
        staging,
        target,
        timeout_s=0.1,
        poll_interval_s=0.02,
    )
    assert receipts == []
    assert list(target.iterdir()) == []


def test_finalize_staged_downloads_waits_for_atomic_rename_and_verifies_sha256(
    tmp_path: Path,
) -> None:
    staging = tmp_path / "gh_downloads"
    target = tmp_path / "downloads"
    staging.mkdir()

    payload = _jpeg_bytes(b"rusty-metal-diff-1k-verified-payload" * 4)
    expected_sha = hashlib.sha256(payload).hexdigest()
    temp_path = staging / ".org.chromium.Chromium.tmp123"
    final_path = staging / "rusty_metal_02_diff_1k.jpg"

    # Pre-seed an existing baseline file that must be excluded.
    baseline_file = staging / "already_present.png"
    baseline_file.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRbaseline")

    temp_path.write_bytes(payload[:32])

    def _finish_download() -> None:
        time.sleep(0.08)
        temp_path.write_bytes(payload)
        time.sleep(0.06)
        os.replace(temp_path, final_path)

    worker = threading.Thread(target=_finish_download, daemon=True)
    worker.start()

    receipts = finalize_staged_downloads(
        staging,
        target,
        baseline_names={"already_present.png"},
        timeout_s=5.0,
        poll_interval_s=0.03,
    )
    worker.join(timeout=2.0)

    assert len(receipts) == 1
    receipt = receipts[0]
    assert receipt["name"] == "rusty_metal_02_diff_1k.jpg"
    assert receipt["size_bytes"] == len(payload)
    assert receipt["sha256"] == expected_sha
    assert receipt["detected_format"] == "jpeg"
    assert receipt["magic_verified"] is True

    promoted = Path(receipt["path"])
    assert promoted == target / "rusty_metal_02_diff_1k.jpg"
    assert promoted.read_bytes() == payload
    assert not (target / "already_present.png").exists()
    assert not any(is_incomplete_chromium_download(p.name) for p in target.iterdir())


def test_build_chromium_atomic_download_mounts_targets_mount_dir_only(tmp_path: Path) -> None:
    host_dir = tmp_path / "host_downloads"
    mounts = build_chromium_atomic_download_mounts(host_dir)

    assert mounts == [f"{host_dir}:{CHROMIUM_MOUNT_DOWNLOAD_DIR}"]
    assert all(f":{CHROMIUM_LOCAL_DOWNLOAD_DIR}" not in spec for spec in mounts)


def test_setup_script_and_docker_seat_runtime_stage_config() -> None:
    script = build_chromium_local_download_setup_script()
    assert CHROMIUM_LOCAL_DOWNLOAD_DIR in script
    assert CHROMIUM_MOUNT_DOWNLOAD_DIR in script
    assert "/root/Downloads" in script
    assert "ln -sfn" in script

    runtime = DockerSeatRuntime()
    cfg = runtime.stage_chromium_download_config()
    assert cfg["local_dir"] == CHROMIUM_LOCAL_DOWNLOAD_DIR
    assert cfg["mount_dir"] == CHROMIUM_MOUNT_DOWNLOAD_DIR
    assert "/root/Downloads" in cfg["setup_script"]


def test_configure_chromium_download_preferences_preserves_existing_keys(
    tmp_path: Path,
) -> None:
    prefs_dir = tmp_path / "Default"
    prefs_dir.mkdir(parents=True)
    prefs_file = prefs_dir / "Preferences"
    prefs_file.write_text(
        json.dumps(
            {
                "profile": {"name": "SwarmSeat"},
                "download": {"extensions_to_open": "pdf"},
            }
        ),
        encoding="utf-8",
    )

    returned = configure_chromium_download_preferences(tmp_path)
    assert returned == prefs_file

    data = json.loads(prefs_file.read_text(encoding="utf-8"))
    assert data["profile"]["name"] == "SwarmSeat"
    assert data["download"]["extensions_to_open"] == "pdf"
    assert data["download"]["default_directory"] == CHROMIUM_LOCAL_DOWNLOAD_DIR
    assert data["download"]["prompt_for_download"] is False
    assert data["savefile"]["default_directory"] == CHROMIUM_LOCAL_DOWNLOAD_DIR


def test_base_real_browser_staging_and_finalization_end_to_end_and_canon_law_1(
    tmp_path: Path,
) -> None:
    class _DummyBrowser(_BaseRealBrowser):
        def __init__(self, profile_dir: Path) -> None:
            self.profile_dir = profile_dir

    profile_dir = tmp_path / "profile"
    staging_dir = tmp_path / "gh_downloads"
    mount_dir = tmp_path / "downloads"
    staging_dir.mkdir()

    browser = _DummyBrowser(profile_dir)
    stage_info = browser.configure_download_staging(
        download_dir=str(staging_dir),
        target_mount_dir=str(mount_dir),
    )
    assert stage_info["download_dir"] == str(staging_dir)
    assert stage_info["target_mount_dir"] == str(mount_dir)
    assert stage_info["preferences_path"] is not None
    assert Path(stage_info["preferences_path"]).is_file()

    payload = _jpeg_bytes(b"end-to-end-browser-bridge-asset")
    (staging_dir / "material_albedo.jpg").write_bytes(payload)

    receipts = browser.finalize_downloads(
        staging_dir=staging_dir,
        target_mount_dir=mount_dir,
        timeout_s=2.0,
        poll_interval_s=0.02,
    )
    assert len(receipts) == 1
    assert receipts[0]["name"] == "material_albedo.jpg"
    assert receipts[0]["magic_verified"] is True
    assert (mount_dir / "material_albedo.jpg").read_bytes() == payload

    # Canon Law 1: ZERO urllib / curl / CDP Runtime.evaluate bypasses in staging helpers.
    for fn in (
        configure_chromium_download_preferences,
        _BaseRealBrowser.configure_download_staging,
        _BaseRealBrowser.finalize_downloads,
        finalize_staged_downloads,
    ):
        src = inspect.getsource(fn)
        assert "urllib" not in src
        assert "curl" not in src
        assert "Runtime.evaluate" not in src
