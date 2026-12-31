"""Behavioral E2E tests for readiness_probe, mosaic_recorder, and control_room_stream."""

from __future__ import annotations

import hashlib
import json
import math
import os
import struct
from pathlib import Path

import pytest

from fractalpus.ghost_hands import mosaic_recorder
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
from fractalpus.ghost_hands.readiness_probe import (
    WindowsReadinessSnapshot,
    find_gh_cli,
    probe_cpu_load,
    probe_windows_readiness,
    validate_readiness_snapshot,
)
from fractalpus.hud.control_room_stream import (
    HEALTH_BADGES,
    SCHEMA_VERSION,
    UNASSIGNED_EPIC_LABEL,
    collect_control_room_snapshot,
    emit_control_room_jsonl,
    format_control_room_jsonl,
    render_control_room_plain_english,
    render_control_room_view,
    stream_control_room_events,
)


def _solid_rgb(width: int, height: int, r: int, g: int, b: int) -> bytes:
    return bytes((r, g, b)) * (width * height)


# ---------------------------------------------------------------------------
# readiness_probe.py
# ---------------------------------------------------------------------------


def test_probe_cpu_load_returns_finite_non_negative_value() -> None:
    load_1m, source = probe_cpu_load()
    assert isinstance(load_1m, float)
    assert math.isfinite(load_1m)
    assert load_1m >= 0.0
    assert isinstance(source, str) and source.strip()


def test_find_gh_cli_null_byte_and_env_candidate_discovery(tmp_path: Path) -> None:
    assert find_gh_cli(path_override="bad\x00path") is None

    fake_gh = tmp_path / "GitHub CLI" / "gh.exe"
    fake_gh.parent.mkdir(parents=True, exist_ok=True)
    fake_gh.write_bytes(b"")

    found = find_gh_cli(
        path_override=str(tmp_path / "empty_bin"),
        env={"ProgramFiles": str(tmp_path)},
    )
    assert found == str(fake_gh)

    missing = find_gh_cli(
        path_override=str(tmp_path / "empty_bin"),
        env={},
    )
    assert missing is None


def test_probe_windows_readiness_snapshot_validates_cleanly() -> None:
    snap = probe_windows_readiness(path_override="")
    assert isinstance(snap, WindowsReadinessSnapshot)
    assert snap.cpu_count >= 1
    assert math.isfinite(snap.cpu_load_1m) and snap.cpu_load_1m >= 0.0

    result = validate_readiness_snapshot(snap)
    assert result.ok is True
    assert result.reasons == ()
    assert result.to_dict() == {"ok": True, "reasons": []}


def test_validate_readiness_snapshot_fail_closed_cases() -> None:
    assert validate_readiness_snapshot({}).ok is False
    assert "empty_snapshot" in validate_readiness_snapshot({}).reasons

    assert validate_readiness_snapshot("not-a-snapshot").ok is False
    assert "invalid_snapshot_type" in validate_readiness_snapshot("not-a-snapshot").reasons

    bad = {
        "platform": "",
        "cpu_count": 0,
        "cpu_load_1m": float("nan"),
        "cpu_load_source": "",
        "gh_cli_available": True,
        "gh_cli_path": "",
        "orchestrator_exportable": "yes",
        "yield_gate_ready": 1,
        "focus_guard_ready": "true",
        "timestamp_ns": 100,
    }
    res = validate_readiness_snapshot(bad, now_ns=500, max_age_ns=200)
    assert res.ok is False
    for expected in (
        "invalid_platform",
        "invalid_cpu_count",
        "invalid_cpu_load_1m",
        "invalid_cpu_load_source",
        "missing_gh_cli_path",
        "invalid_orchestrator_exportable",
        "invalid_yield_gate_ready",
        "invalid_focus_guard_ready",
        "stale_timestamp",
    ):
        assert expected in res.reasons

    future_snap = {
        "platform": "win32",
        "cpu_count": 4,
        "cpu_load_1m": 0.5,
        "cpu_load_source": "test",
        "gh_cli_available": False,
        "gh_cli_path": None,
        "orchestrator_exportable": True,
        "timestamp_ns": 999,
    }
    future_res = validate_readiness_snapshot(future_snap, now_ns=500, max_age_ns=100)
    assert future_res.ok is False
    assert "future_timestamp" in future_res.reasons


# ---------------------------------------------------------------------------
# mosaic_recorder.py
# ---------------------------------------------------------------------------


def test_validate_capture_output_path_privacy_rail(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    # Allowed: inside <repo>/.ops/captures/
    allowed_ops = repo / ".ops" / "captures" / "mosaic.png"
    assert validate_capture_output_path(allowed_ops, repo_root=repo) == allowed_ops.resolve()

    # Allowed: inside system temp dir
    allowed_tmp = Path(os.environ.get("TEMP", tmp_path)) / "fractalpus_vk3_test_mosaic.png"
    if allowed_tmp.parent.exists():
        assert validate_capture_output_path(allowed_tmp, repo_root=repo) == allowed_tmp.resolve()

    # Rejected: empty / null byte / repo root / tracked dirs / escaping path
    with pytest.raises(PrivacyRailError):
        validate_capture_output_path("", repo_root=repo)
    with pytest.raises(PrivacyRailError):
        validate_capture_output_path(str(allowed_ops) + "\x00.png", repo_root=repo)
    with pytest.raises(PrivacyRailError):
        validate_capture_output_path(repo, repo_root=repo)
    for tracked in ("fractalpus", "scripts", "docs", "tests", ".github", "crates", "pcp"):
        with pytest.raises(PrivacyRailError):
            validate_capture_output_path(repo / tracked / "leak.png", repo_root=repo)
    with pytest.raises(PrivacyRailError):
        validate_capture_output_path(repo / ".ops" / "captures" / ".." / ".." / "fractalpus" / "leak.png", repo_root=repo)


def test_stdlib_png_roundtrip_without_pillow(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mosaic_recorder, "_PILImage", None)
    rgb = _solid_rgb(4, 3, 12, 180, 240)
    png = encode_rgb_png(rgb, 4, 3)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")

    decoded_rgb, w, h = decode_png_rgb(png)
    assert (w, h) == (4, 3)
    assert decoded_rgb == rgb


def test_compute_mosaic_grid_and_composite_frame() -> None:
    assert compute_mosaic_grid(1) == (1, 1)
    assert compute_mosaic_grid(2) == (2, 1)
    assert compute_mosaic_grid(3) == (2, 2)
    assert compute_mosaic_grid(5) == (3, 2)

    with pytest.raises(MosaicRecorderError):
        compute_mosaic_grid(0)

    cfg = MosaicConfig(tile_width=16, tile_height=12, border_px=1, hud_height=4, fps=5)
    seats = [
        SeatFrameInput(seat_id="s1", gear="G0", rgb_bytes=_solid_rgb(8, 8, 255, 0, 0), width=8, height=8),
        SeatFrameInput(seat_id="s2", gear="G1", rgb_bytes=_solid_rgb(8, 8, 0, 255, 0), width=8, height=8),
        SeatFrameInput(seat_id="s3", gear="G2"),
    ]
    png_bytes, out_w, out_h, cols, rows = composite_mosaic_frame(seats, cfg)
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert (cols, rows) == (2, 2)
    assert out_w % 2 == 0 and out_h % 2 == 0


def test_mosaic_recorder_end_to_end_png_and_mp4(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    captures = repo / ".ops" / "captures"
    cfg = MosaicConfig(tile_width=16, tile_height=12, border_px=1, hud_height=4, fps=4)
    recorder = MosaicRecorder(config=cfg, repo_root=repo)

    meta = recorder.record_frame(
        [
            SeatFrameInput(seat_id="a", gear="G0", rgb_bytes=_solid_rgb(4, 4, 10, 20, 30), width=4, height=4),
            SeatFrameInput(seat_id="b", gear="G3", rgb_bytes=_solid_rgb(4, 4, 200, 50, 60), width=4, height=4),
        ]
    )
    assert meta["frame_index"] == 0
    assert meta["seat_count"] == 2

    png_path = recorder.save_latest_png(captures / "latest.png")
    assert png_path.is_file()
    assert png_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")

    # Exercise fallback ISO BMFF container deterministically
    monkeypatch.setattr(mosaic_recorder.shutil, "which", lambda _name: None)
    receipt = recorder.finalize_mp4(captures / "mosaic.mp4")
    assert receipt.ok is True
    assert receipt.encoder == "fallback_container"
    assert receipt.ffmpeg_available is False
    mp4_bytes = Path(receipt.output_path).read_bytes()
    assert receipt.bytes_written == len(mp4_bytes)
    assert receipt.sha256 == hashlib.sha256(mp4_bytes).hexdigest()
    # Verify ftyp box header
    box_size, box_type = struct.unpack(">I4s", mp4_bytes[:8])
    assert box_size > 8 and box_type == b"ftyp"


def test_dispatch_mosaic_recorder_actions(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    status_res = dispatch_mosaic_recorder("status", {"repo_root": str(repo)})
    assert status_res["ok"] is True
    assert status_res["status"]["frame_count"] == 0

    layout_res = dispatch_mosaic_recorder("layout", {"seat_count": 4, "repo_root": str(repo)})
    assert layout_res["grid_cols"] == 2 and layout_res["grid_rows"] == 2

    with pytest.raises(PrivacyRailError):
        dispatch_mosaic_recorder(
            "validate_path",
            {"output_path": str(repo / "tests" / "bad.png"), "repo_root": str(repo)},
        )


# ---------------------------------------------------------------------------
# control_room_stream.py
# ---------------------------------------------------------------------------


def _seed_ops_tree(repo_root: Path) -> None:
    ops = repo_root / ".ops"
    shifts = ops / "shifts"
    inbox = ops / "bus_inbox"
    shifts.mkdir(parents=True, exist_ok=True)
    inbox.mkdir(parents=True, exist_ok=True)

    l1_cid = "11111111-1111-4111-8111-111111111111"
    l3_cid = "22222222-2222-4222-8222-222222222222"
    (shifts / "l1_vk.json").write_text(
        json.dumps(
            {
                "conversation_id": l1_cid,
                "slot": "l1_vk",
                "level": "L1",
                "role": "coordinator",
                "title": "VK Stream Lead",
                "epic": "VK-Wave",
                "status": "active",
            }
        ),
        encoding="utf-8",
    )
    (shifts / "l3_vk3.json").write_text(
        json.dumps(
            {
                "conversation_id": l3_cid,
                "parent_cid": l1_cid,
                "slot": "l3_vk3",
                "level": "L3",
                "role": "builder",
                "title": "VK-3 Builder",
                "branch": "feat/vk-3-stream",
                "status": "in-review",
            }
        ),
        encoding="utf-8",
    )
    (ops / "alerts.jsonl").write_text(
        json.dumps(
            {
                "severity": "info",
                "category": "update",
                "message": f"Updated lane {l3_cid} parent_cid={l1_cid}",
                "conversation_id": l3_cid,
            }
        )
        + "\n",
        encoding="utf-8",
    )


def test_control_room_snapshot_stream_and_jsonl_are_read_only(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _seed_ops_tree(repo)

    before_files = sorted(str(p.relative_to(repo)) for p in repo.rglob("*"))

    prs = [
        {
            "number": 42,
            "title": "VK-3 mosaic stream",
            "headRefName": "feat/vk-3-stream",
            "state": "OPEN",
            "url": "https://example.invalid/pr/42",
        }
    ]
    snapshot = collect_control_room_snapshot(repo, pr_snapshot=prs)
    assert snapshot["schema_version"] == SCHEMA_VERSION
    assert snapshot["summary"]["total_epics"] == 1
    assert snapshot["summary"]["total_agents"] == 2
    assert snapshot["summary"]["open_prs"] == 1
    assert set(HEALTH_BADGES).issubset(snapshot["summary"]["badge_counts"].keys())
    assert snapshot["epics"][0]["name"] == "VK-Wave"

    events = list(stream_control_room_events(repo, pr_snapshot=prs))
    event_types = [ev["event_type"] for ev in events]
    assert "control_room.summary" in event_types
    assert "control_room.epic" in event_types
    assert "control_room.agent" in event_types
    assert "control_room.alert" in event_types

    jsonl_text = format_control_room_jsonl(snapshot)
    parsed_lines = [json.loads(line) for line in jsonl_text.splitlines()]
    assert len(parsed_lines) == len(events)

    emitted = emit_control_room_jsonl(repo, pr_snapshot=prs)
    assert len(emitted.splitlines()) == len(events)

    after_files = sorted(str(p.relative_to(repo)) for p in repo.rglob("*"))
    assert before_files == after_files


def test_render_control_room_strips_uuids_and_jargon_by_default(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _seed_ops_tree(repo)

    snapshot = collect_control_room_snapshot(repo)
    plain = render_control_room_plain_english(snapshot)
    assert "Control Room [" in plain
    assert "11111111-1111-4111-8111-111111111111" not in plain
    assert "22222222-2222-4222-8222-222222222222" not in plain
    assert "parent_cid=" not in plain

    detailed = render_control_room_view(snapshot, verbose=True)
    assert "11111111-1111-4111-8111-111111111111" in detailed
    assert "parent_cid=" in detailed
    assert "Sources (progressive detail):" in detailed

    empty_plain = render_control_room_view(tmp_path / "empty_repo")
    assert "No active multi-agent waves found right now." in empty_plain
    assert UNASSIGNED_EPIC_LABEL not in empty_plain
