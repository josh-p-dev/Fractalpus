"""Latency, plain-English rendering, and Bucket-A redaction tests for ZI1 Control Room stream."""

from __future__ import annotations

import json
import math
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.hud.control_room_stream import (
    ControlRoomFrameStreamer,
    build_mission_control_frame,
    render_mission_control_frame,
    stream_mission_control_frames,
)

_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_JARGON_RE = re.compile(
    r"\b(?:cid=|parent_cid=|hdesk_name|budget_reservation_id|pre_dispatch_binding)\b",
    re.IGNORECASE,
)
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\")
_POSIX_HOME_RE = re.compile(r"/(?:Users|home)/")
_SECRET_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9]{10,}|Bearer\s+[A-Za-z0-9._\-]{8,})",
    re.IGNORECASE,
)


def _iter_strings(obj: Any) -> list[str]:
    out: list[str] = []
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for val in obj.values():
            out.extend(_iter_strings(val))
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            out.extend(_iter_strings(item))
    return out


def _assert_no_bucket_a_leaks(payload: Any) -> None:
    for text in _iter_strings(payload):
        assert not _UUID_RE.search(text), f"UUID leaked: {text!r}"
        assert not _JARGON_RE.search(text), f"Internal jargon leaked: {text!r}"
        assert not _WIN_PATH_RE.search(text), f"Windows path leaked: {text!r}"
        assert not _POSIX_HOME_RE.search(text), f"POSIX home path leaked: {text!r}"
        assert not _SECRET_RE.search(text), f"Secret leaked: {text!r}"


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _seed_realistic_ops(tmp_path: Path) -> Path:
    ops = tmp_path / ".ops"
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    fake_win_path = "C:" + "\\Users\\" + "alice\\secret.txt"
    fake_posix_path = "/home/" + "alice/notes.md"
    fake_secret = "sk-" + "test1234567890abcdef"
    fake_uuid = "12345678-1234-5678-1234-567812345678"

    _write_json(
        ops / "world_state.json",
        {
            "status": f"live {fake_win_path}",
            "updated_at": now_iso,
            "cache_hits": 85,
            "cache_misses": 15,
        },
    )
    _write_json(
        ops / "capability_ledger.json",
        {
            "status": f"live {fake_posix_path}",
            "zero_cost_hits": 42,
            "total_calls": 50,
        },
    )
    _write_json(
        ops / "ghost_hands_leases.json",
        {
            "leases": [
                {
                    "kind": "desktop",
                    "status": "active",
                    "hdesk_name": f"fractalpus_desktop_{fake_uuid}",
                },
                {
                    "kind": "browser",
                    "status": "active",
                    "tab_id": "tab-42",
                },
                {
                    "kind": "desktop",
                    "status": "released",
                    "hdesk_name": "old_desktop",
                },
            ]
        },
    )
    _write_json(
        ops / "shifts" / "l1_hud.json",
        {
            "conversation_id": fake_uuid,
            "slot": "l1_hud",
            "level": "l1",
            "title": f"HUD Wave cid={fake_uuid} {fake_secret}",
            "epic": "Control Room",
            "status": "running",
        },
    )
    _write_json(
        ops / "bus_directory.json",
        {
            "entries": {
                "@l3-impl": {
                    "conversation_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                    "parent_cid": fake_uuid,
                    "slot": "l3_impl",
                    "level": "l3",
                    "title": "Mission Control Streamer",
                    "epic": "Control Room",
                    "status": "in-review",
                }
            }
        },
    )
    return ops


def test_stream_latency_under_50ms_p95_and_plain_english(tmp_path: Path) -> None:
    _seed_realistic_ops(tmp_path)
    streamer = ControlRoomFrameStreamer(tmp_path)

    latencies_ms: list[float] = []
    frames: list[dict[str, Any]] = []
    for _ in range(25):
        t0 = time.perf_counter()
        frame = streamer.next_frame()
        rendered = render_mission_control_frame(frame)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        latencies_ms.append(dt_ms)
        frames.append(frame)
        _assert_no_bucket_a_leaks(frame)
        _assert_no_bucket_a_leaks(rendered)

    latencies_ms.sort()
    p95_idx = min(len(latencies_ms) - 1, math.ceil(0.95 * len(latencies_ms)) - 1)
    p95_ms = latencies_ms[p95_idx]
    assert p95_ms < 50.0, f"p95 latency too high: {p95_ms:.2f}ms (all={latencies_ms})"

    sample_text = render_mission_control_frame(frames[-1])
    assert "World-State Fabric:" in sample_text
    assert "cache hit rate: 85%" in sample_text
    assert "$0 SmartScript hit rate: 84%" in sample_text
    assert "Active desktop/browser leases: 2 active (1 desktop, 1 browser)" in sample_text
    assert "Active tentacles: 1 wave, 2 lanes (1 running, 1 in review)" in sample_text


def test_stream_mission_control_frames_helper(tmp_path: Path) -> None:
    _seed_realistic_ops(tmp_path)
    frames = list(stream_mission_control_frames(tmp_path, count=12))
    assert len(frames) == 12
    assert [f["frame_index"] for f in frames] == list(range(12))
    _assert_no_bucket_a_leaks(frames)


def test_graceful_defaults_when_ops_missing(tmp_path: Path) -> None:
    frame = build_mission_control_frame(tmp_path)
    _assert_no_bucket_a_leaks(frame)
    assert frame["world_state_fabric"]["status"] == "unavailable"
    assert frame["world_state_fabric"]["freshness_label"] == "unknown"
    assert frame["world_state_fabric"]["cache_hit_rate"] is None
    assert frame["smartscript_ledger"]["status"] == "unavailable"
    assert frame["smartscript_ledger"]["hit_rate"] is None
    assert frame["leases"]["status"] == "unavailable"
    assert frame["leases"]["summary"] == "0 active"

    rendered = render_mission_control_frame(frame)
    _assert_no_bucket_a_leaks(rendered)
    assert "unknown" in rendered
    assert "n/a" in rendered
    assert "0 active" in rendered


def test_mtime_cache_invalidation_on_file_update(tmp_path: Path) -> None:
    ops = _seed_realistic_ops(tmp_path)
    streamer = ControlRoomFrameStreamer(tmp_path)

    first = streamer.next_frame()
    assert first["smartscript_ledger"]["hit_rate"] == 0.84

    ledger_path = ops / "capability_ledger.json"
    _write_json(
        ledger_path,
        {
            "status": "live",
            "zero_cost_hits": 95,
            "total_calls": 100,
        },
    )
    st = ledger_path.stat()
    os.utime(ledger_path, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))

    second = streamer.next_frame()
    assert second["smartscript_ledger"]["hit_rate"] == 0.95
