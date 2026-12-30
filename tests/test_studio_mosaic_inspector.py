"""Behavioral tests for Watchable Preview Live Studio Mosaic & Privacy-Airlocked Artifact Inspector (#5031)."""

from __future__ import annotations

import hashlib
import inspect
import json
import subprocess
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands, gh_studio_mosaic_cmd
from fractalpus.ghost_hands.crucibles import studio_mosaic_inspector as smi
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    _decode_rgb_png,
    _encode_rgb_png,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError


def _make_solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    buf = bytearray([rgb[0], rgb[1], rgb[2]] * (width * height))
    return _encode_rgb_png(width, height, buf)


@pytest.mark.parametrize(
    ("seat_count", "expected_cols", "expected_rows"),
    [
        (1, 1, 1),
        (3, 2, 2),
        (12, 4, 3),
    ],
)
def test_mosaic_manifest_dynamic_grid_and_arbitrary_seats(
    tmp_path: Path,
    seat_count: int,
    expected_cols: int,
    expected_rows: int,
) -> None:
    """Multi-pane mosaic scales dynamically across 1, 3, and 12 seats with zero invented caps."""
    capture_dir = tmp_path / ".ops" / "captures" / f"mosaic_{seat_count}"
    manifest = smi.build_studio_mosaic_manifest(
        seat_count=seat_count,
        capture_dir=capture_dir,
        repo_root=tmp_path,
    )

    assert manifest["read_only"] is True
    assert manifest["airlock_verified"] is True
    assert manifest["grid"]["seat_count"] == seat_count
    assert manifest["grid"]["cols"] == expected_cols
    assert manifest["grid"]["rows"] == expected_rows
    assert len(manifest["panes"]) == seat_count
    assert manifest["host_headroom"]["seat_capacity"]["recommended_seats"] >= 0
    assert Path(manifest["manifest_path"]).is_file()

    if seat_count >= 3:
        apps = [p["app"] for p in manifest["panes"][:3]]
        assert apps == ["chrome", "blender", "reaper"]


def test_mosaic_renders_composite_preview_png_from_airlocked_captures(tmp_path: Path) -> None:
    """When pane PNG captures exist inside .ops/captures/, a composite grid PNG is rendered."""
    cap_dir = tmp_path / ".ops" / "captures" / "studio_preview"
    cap_dir.mkdir(parents=True, exist_ok=True)

    p1 = cap_dir / "chrome.png"
    p2 = cap_dir / "blender.png"
    p3 = cap_dir / "reaper.png"
    p1.write_bytes(_make_solid_png(32, 24, (20, 120, 220)))
    p2.write_bytes(_make_solid_png(32, 24, (230, 130, 30)))
    p3.write_bytes(_make_solid_png(32, 24, (40, 210, 120)))

    manifest = smi.build_studio_mosaic_manifest(
        seats=[
            {"seat_id": "chrome-1", "app": "chrome", "display": ":2", "capture_path": p1},
            {"seat_id": "blender-2", "app": "blender", "display": ":3", "capture_path": p2},
            {"seat_id": "reaper-3", "app": "reaper", "display": ":4", "capture_path": p3},
        ],
        capture_dir=cap_dir,
        repo_root=tmp_path,
    )

    comp_path = Path(manifest["composite_png_path"])
    assert comp_path.is_file()
    assert comp_path.parent == cap_dir.resolve()
    raw = comp_path.read_bytes()
    assert manifest["composite_png_sha256"] == hashlib.sha256(raw).hexdigest()
    decoded = _decode_rgb_png(raw)
    assert decoded is not None
    w, h, _ = decoded
    assert (w, h) == (64, 48)


@pytest.mark.parametrize(
    "bad_target",
    [
        "https://example.com/upload.png",
        "http://evil.local/capture.png",
        "s3://bucket/private-capture.png",
        "gs://bucket/private-capture.png",
        "ftp://host/capture.png",
        ".ops/captures/../../fractalpus/escape.png",
        "fractalpus/source_file.png",
        ".ops/receipts/not_in_captures.json",
        "\\\\server\\share\\capture.png",
    ],
)
def test_privacy_airlock_rejects_urls_traversals_and_non_capture_paths(
    tmp_path: Path,
    bad_target: str,
) -> None:
    """Airlock fails closed on external URLs, '..' traversals, UNC paths, and non-captures paths."""
    with pytest.raises(PrivatePathViolationError):
        smi.validate_airlocked_capture_path(bad_target, repo_root=tmp_path)


def test_privacy_airlock_rejects_tracked_git_path(tmp_path: Path) -> None:
    """Airlock rejects any file inside .ops/captures/ that is tracked by git."""
    subprocess.run(["git", "init", str(tmp_path)], check=True, capture_output=True)
    tracked = tmp_path / ".ops" / "captures" / "tracked_leak.png"
    tracked.parent.mkdir(parents=True, exist_ok=True)
    tracked.write_bytes(_make_solid_png(8, 8, (255, 0, 0)))
    subprocess.run(
        ["git", "-C", str(tmp_path), "add", "-f", ".ops/captures/tracked_leak.png"],
        check=True,
        capture_output=True,
    )

    with pytest.raises(PrivatePathViolationError, match="Tracked git path"):
        smi.validate_airlocked_capture_path(tracked, repo_root=tmp_path)


def test_inspect_airlocked_artifacts_emits_verified_receipt(tmp_path: Path) -> None:
    """Artifact inspector hashes every airlocked file and writes a structured JSON receipt."""
    cap_dir = tmp_path / ".ops" / "captures" / "inspect_case"
    cap_dir.mkdir(parents=True, exist_ok=True)
    sample = cap_dir / "pane_0.png"
    sample_bytes = _make_solid_png(16, 16, (10, 200, 90))
    sample.write_bytes(sample_bytes)

    receipt_path = cap_dir / "receipt.json"
    receipt = smi.inspect_airlocked_artifacts(
        capture_dir=cap_dir,
        output_path=receipt_path,
        repo_root=tmp_path,
    )

    assert receipt["passed"] is True
    assert receipt["airlock_audit"]["violation_count"] == 0
    assert receipt["airlock_audit"]["verified_count"] == 1
    assert receipt["artifacts"][0]["sha256"] == hashlib.sha256(sample_bytes).hexdigest()
    assert receipt_path.is_file()
    persisted = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert persisted["receipt_sha256"] == receipt["receipt_sha256"]


def test_no_invented_hard_caps_in_module_source() -> None:
    """Guardrail: studio_mosaic_inspector must contain zero hardcoded seat/pane caps."""
    src = inspect.getsource(smi)
    for forbidden in ("MAX_PANES", "MAX_SEATS", "HARD_CAP_"):
        assert forbidden not in src


def test_cli_command_registration_probe_and_inspect(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """gh-studio-mosaic auto-registers in fractalpus.commands and executes probe & inspect."""
    cmds = discover_commands()
    assert "gh-studio-mosaic" in cmds

    rc_probe = gh_studio_mosaic_cmd.main(["--probe-only", "--seats", "6", "--json"])
    assert rc_probe == 0
    probe_out = json.loads(capsys.readouterr().out)
    assert probe_out["read_only"] is True
    assert probe_out["requested_seats"] == 6
    assert probe_out["airlock_root"] == ".ops/captures"

    rc_inspect = gh_studio_mosaic_cmd.main(["--inspect-artifacts", "--json"])
    assert rc_inspect == 0
    inspect_out = json.loads(capsys.readouterr().out)
    assert inspect_out["passed"] is True
    assert inspect_out["airlock_audit"]["violation_count"] == 0
