"""Integration tests for ZW-1 World-State Fabric HUD bridge and Control Room stream."""

from __future__ import annotations

import copy
import json
import re
import time
from pathlib import Path
from typing import Any

from fractalpus.hud.control_room_stream import (
    ControlRoomFrameStreamer,
    build_mission_control_frame,
    render_mission_control_frame,
)
from fractalpus.hud.world_fabric_hud_bridge import (
    build_world_fabric_narrator_input,
    collect_world_fabric_hud_telemetry,
    render_world_fabric_hud_summary,
)
from fractalpus.world_fabric.shared_grounding_cache import SharedGroundingCache
from fractalpus.world_fabric.tile_coherence_validator import (
    TileCoherenceValidator,
    TileFrameStamp,
)

_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_JARGON_RE = re.compile(
    r"\b(?:cid|parent_cid|hdesk_name|budget_reservation_id|pre_dispatch_binding)\b",
    re.IGNORECASE,
)
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\")
_POSIX_HOME_RE = re.compile(r"/(?:Users|home)/")
_SECRET_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9]{10,}|Bearer\s+[A-Za-z0-9._\-]{8,})",
    re.IGNORECASE,
)


def _assert_no_bucket_a_leaks(text: str) -> None:
    assert not _UUID_RE.search(text), f"UUID leaked: {text!r}"
    assert not _JARGON_RE.search(text), f"Internal jargon leaked: {text!r}"
    assert not _WIN_PATH_RE.search(text), f"Windows path leaked: {text!r}"
    assert not _POSIX_HOME_RE.search(text), f"POSIX home path leaked: {text!r}"
    assert not _SECRET_RE.search(text), f"Secret leaked: {text!r}"


def test_live_grounding_cache_and_coherence_flow_into_stream_under_50ms(tmp_path: Path) -> None:
    cache = SharedGroundingCache(tile_size=64, cold_baseline_latency_ms=200.0)
    cache.put("surface-1", "btn-save", (10, 10, 80, 40), agent_id="agent-a", label="Save")
    cache.get("surface-1", "btn-save", agent_id="agent-b")
    cache.get("surface-1", "btn-save", agent_id="agent-c")
    cache.get("surface-1", "missing-box", agent_id="agent-c")

    validator = TileCoherenceValidator()
    validator.validate(
        TileFrameStamp(
            surface_id="surface-1",
            tile_id="t-0",
            epoch=1,
            gen=1,
            content_hash="abc123",
            seat_id="seat-1",
            updated_ms=100,
            ttl_ms=5000,
        ),
        now_ms=110,
    )

    streamer = ControlRoomFrameStreamer(
        tmp_path,
        grounding_cache=cache,
        coherence_validator=validator,
    )

    t0 = time.perf_counter()
    frame = streamer.next_frame()
    rendered = render_mission_control_frame(frame)
    dt_ms = (time.perf_counter() - t0) * 1000.0

    assert dt_ms < 50.0, f"frame collection exceeded 50ms: {dt_ms:.2f}ms"
    telemetry = frame["world_fabric_telemetry"]
    assert telemetry["status"] == "live"
    assert telemetry["elapsed_ms"] >= 0.0
    assert telemetry["grounding_cache"]["status"] == "live"
    assert telemetry["grounding_cache"]["cross_agent_reuse_hits"] >= 1
    assert telemetry["tile_coherence"]["status"] == "live"
    assert telemetry["tile_coherence"]["tracked_tiles"] == 1
    assert telemetry["tile_coherence"]["coherence_status"] == "coherent"
    assert telemetry["roi"]["estimated_calls_saved"] >= 1
    assert "Fabric Grounding (live):" in rendered
    assert "tiles coherent (1 tracked, 0 evicted)" in rendered
    _assert_no_bucket_a_leaks(rendered)


def test_plain_english_redacts_uuids_jargon_secrets_and_host_paths(tmp_path: Path) -> None:
    fake_win = "C:" + "\\Users\\" + "dev\\private\\state.json"
    fake_posix = "/home/" + "dev/secret/cache.json"
    fake_uuid = "11111111-2222-3333-4444-555555555555"
    fake_secret = "sk-" + "live1234567890abcdef"

    ops = tmp_path / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "status": f"live parent_cid={fake_uuid} hdesk_name=desk1 {fake_win} {fake_secret}",
        "hits": 9,
        "misses": 1,
        "estimated_calls_saved": 9,
        "estimated_ms_saved": 1800.0,
        "backend": f"cid={fake_uuid} {fake_posix}",
    }
    (ops / "world_fabric_telemetry.json").write_text(json.dumps(payload), encoding="utf-8")

    telemetry = collect_world_fabric_hud_telemetry(tmp_path)
    summary = render_world_fabric_hud_summary(telemetry)
    narration = build_world_fabric_narrator_input(telemetry)

    _assert_no_bucket_a_leaks(telemetry["plain_english"])
    _assert_no_bucket_a_leaks(summary)
    _assert_no_bucket_a_leaks(narration["headline"])
    _assert_no_bucket_a_leaks(narration["summary"])


def test_graceful_degradation_when_ops_absent_or_malformed(tmp_path: Path) -> None:
    missing_telemetry = collect_world_fabric_hud_telemetry(tmp_path)
    assert missing_telemetry["status"] == "unavailable"
    assert missing_telemetry["grounding_cache"]["status"] == "unavailable"
    assert missing_telemetry["tile_coherence"]["status"] == "unavailable"
    assert missing_telemetry["degraded_reasons"] == []
    _assert_no_bucket_a_leaks(missing_telemetry["plain_english"])

    ops = tmp_path / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    (ops / "world_fabric_telemetry.json").write_text("{not-valid-json", encoding="utf-8")
    (ops / "tile_coherence_snapshot.json").write_text("[1, 2, 3]", encoding="utf-8")

    malformed = collect_world_fabric_hud_telemetry(tmp_path)
    assert malformed["status"] == "degraded"
    assert malformed["degraded_reasons"]
    _assert_no_bucket_a_leaks(malformed["plain_english"])

    frame = build_mission_control_frame(tmp_path)
    rendered = render_mission_control_frame(frame)
    assert "Fabric Grounding (degraded):" in rendered
    _assert_no_bucket_a_leaks(rendered)


def test_read_only_no_mutation_of_ops_or_input_snapshot(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    snap_path = ops / "world_fabric_telemetry.json"
    original_text = json.dumps({"hits": 4, "misses": 1, "estimated_calls_saved": 4})
    snap_path.write_text(original_text, encoding="utf-8")
    before_mtime = snap_path.stat().st_mtime_ns

    input_snap: dict[str, Any] = {
        "status": "live",
        "hits": 7,
        "misses": 3,
        "tile_coherence": {"status": "live", "tracked_tiles": 2, "invalid_tiles": 0},
    }
    input_copy = copy.deepcopy(input_snap)

    result = collect_world_fabric_hud_telemetry(tmp_path, fabric_snapshot=input_snap)
    assert result["status"] == "live"
    assert input_snap == input_copy
    assert snap_path.read_text(encoding="utf-8") == original_text
    assert snap_path.stat().st_mtime_ns == before_mtime
