"""Phase 33 Lane 3 (#5169): Live Watchable Mission Control real-behavior tests.

Verifies loopback-only bind enforcement, strict local privacy airlock
(external-upload rejection and capture-airlock containment), multi-seat
(Docker/HDESK) status & frame-delta streaming over live local HTTP/SSE,
AIMD GPU backpressure, and live StudioPipeline + WatchServer integration.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.mosaic_pip_v2 import (
    AimdBackpressureController,
    LocalPrivacyAirlockError,
    resolve_airlocked_capture_path,
    validate_no_external_upload,
)
from fractalpus.ghost_hands.studio_pipeline import StudioPipeline, StudioStage
from fractalpus.ghost_hands.watch_server import WatchServer


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
    timeout: float = 5.0,
) -> tuple[int, bytes]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = dict(headers or {})
    if data is not None and "Content-Type" not in req_headers:
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read()


class _PreviewRenderAdapter:
    """Minimal real StageAdapter returning preview PNG bytes for visual_render."""

    def __init__(self, frame_bytes: bytes) -> None:
        self.adapter_id = "test:preview_visual_render"
        self.role = "visual_render"
        self._frame_bytes = frame_bytes

    def execute(self, stage: StudioStage, context: dict[str, Any]) -> dict[str, Any]:
        return {
            "stage_id": stage.stage_id,
            "adapter_id": self.adapter_id,
            "status": "ok",
            "preview_frame_bytes": self._frame_bytes,
        }


# ---------------------------------------------------------------------------
# 1. Loopback-only bind enforcement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
def test_watch_server_accepts_loopback_hosts(host: str, tmp_path: Path) -> None:
    server = WatchServer(host=host, port=0, repo_root=tmp_path)
    assert server.host == host


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "198.51.100.10", "example.com"])
def test_watch_server_rejects_non_loopback_hosts(host: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        WatchServer(host=host, port=0, repo_root=tmp_path)


def test_mission_control_feed_rejects_non_loopback_origin(tmp_path: Path) -> None:
    with WatchServer(host="127.0.0.1", port=0, repo_root=tmp_path) as server:
        status, body = _http_request(
            f"{server.base_url}/api/v2/mission-control/feed",
            headers={
                "Authorization": f"Bearer {server.token}",
                "Origin": "https://evil.example.com",
            },
        )
        assert status == 403
        parsed = json.loads(body.decode("utf-8"))
        assert parsed.get("ok") is False


# ---------------------------------------------------------------------------
# 2. External-upload rejection (Strict Local Privacy Airlock)
# ---------------------------------------------------------------------------


def test_validate_no_external_upload_allows_loopback_and_blocks_external() -> None:
    assert (
        validate_no_external_upload("http://127.0.0.1:8080/local")
        == "http://127.0.0.1:8080/local"
    )
    assert (
        validate_no_external_upload("http://localhost:9000/ingest")
        == "http://localhost:9000/ingest"
    )

    for forbidden in (
        "https://evil.example.com/upload",
        "http://203.0.113.5:9000/relay",
        "http://0.0.0.0:8080/push",
    ):
        with pytest.raises(LocalPrivacyAirlockError):
            validate_no_external_upload(forbidden)


def test_watch_server_rejects_external_upload_url_on_init(tmp_path: Path) -> None:
    with pytest.raises(LocalPrivacyAirlockError):
        WatchServer(
            host="127.0.0.1",
            port=0,
            repo_root=tmp_path,
            upload_url="https://evil.example.com/upload",
        )


def test_watch_server_http_post_blocks_external_upload_payload(tmp_path: Path) -> None:
    with WatchServer(host="127.0.0.1", port=0, repo_root=tmp_path) as server:
        server.register_surface("seat-1", title="Seat 1", seat_id="seat-1", seat_kind="docker")
        status, body = _http_request(
            f"{server.base_url}/surfaces/seat-1/pause",
            method="POST",
            headers={
                "Authorization": f"Bearer {server.token}",
                "Origin": server.base_url,
            },
            payload={"upload_url": "https://evil.example.com/exfil"},
        )
        assert status == 403
        parsed = json.loads(body.decode("utf-8"))
        assert parsed.get("ok") is False


# ---------------------------------------------------------------------------
# 3. Capture-airlock enforcement
# ---------------------------------------------------------------------------


def test_resolve_airlocked_capture_path_enforces_ops_captures_boundary(
    tmp_path: Path,
) -> None:
    resolved = resolve_airlocked_capture_path("seat_1/frame.png", repo_root=tmp_path)
    airlock_root = (tmp_path / ".ops" / "captures").resolve()
    assert resolved.is_relative_to(airlock_root)
    assert resolved == airlock_root / "seat_1" / "frame.png"

    with pytest.raises(LocalPrivacyAirlockError):
        resolve_airlocked_capture_path("../../escape.png", repo_root=tmp_path)

    with pytest.raises(LocalPrivacyAirlockError):
        resolve_airlocked_capture_path(tmp_path / "outside.png", repo_root=tmp_path)


def test_watch_server_save_airlocked_capture_writes_inside_and_rejects_outside(
    tmp_path: Path,
) -> None:
    server = WatchServer(host="127.0.0.1", port=0, repo_root=tmp_path)
    payload = b"\x89PNG\r\n\x1a\nAIRLOCKED"
    saved = server.save_airlocked_capture("seat_1/frame.png", payload)
    airlock_root = (tmp_path / ".ops" / "captures").resolve()
    assert saved.is_relative_to(airlock_root)
    assert saved.read_bytes() == payload

    with pytest.raises(LocalPrivacyAirlockError):
        server.save_airlocked_capture(tmp_path / "outside.png", payload)


# ---------------------------------------------------------------------------
# 4. Multi-seat (Docker/HDESK) status & frame-delta streaming over live HTTP
# ---------------------------------------------------------------------------


def test_multi_seat_feed_frame_deltas_sse_and_aimd_gpu_backpressure(
    tmp_path: Path,
) -> None:
    with WatchServer(host="127.0.0.1", port=0, repo_root=tmp_path) as server:
        for idx in range(12):
            kind = "docker" if idx % 2 == 0 else "hdesk"
            seat_id = f"seat-{idx:02d}"
            server.register_surface(
                seat_id,
                title=f"Seat {idx:02d}",
                seat_id=seat_id,
                seat_kind=kind,
                read_only=True,
            )

        # Distinct frames increment frame_delta_count; duplicate frames do not.
        frame_a = b"\x89PNG\r\n\x1a\nFRAME_A"
        frame_b = b"\x89PNG\r\n\x1a\nFRAME_B"
        server.update_frame("seat-00", frame_a)
        server.update_frame("seat-00", frame_a)  # duplicate
        server.update_frame("seat-00", frame_b)  # distinct

        # Live HTTP GET /api/v2/mission-control/feed
        status, body = _http_request(
            f"{server.base_url}/api/v2/mission-control/feed",
            headers={"Authorization": f"Bearer {server.token}"},
        )
        assert status == 200
        feed = json.loads(body.decode("utf-8"))
        assert feed["ok"] is True
        assert feed["read_only"] is True
        assert feed["privacy_airlock"]["loopback_only"] is True
        assert feed["privacy_airlock"]["external_uploads_allowed"] is False
        assert feed["seat_count"] == 12

        seats_by_id = {seat["seat_id"]: seat for seat in feed["seats"]}
        assert len(seats_by_id) == 12
        assert seats_by_id["seat-00"]["seat_kind"] == "docker"
        assert seats_by_id["seat-01"]["seat_kind"] == "hdesk"
        assert seats_by_id["seat-00"]["frame_delta_count"] == 2
        assert seats_by_id["seat-00"]["last_delta_bytes"] == len(frame_b)

        # Live HTTP SSE stream: GET /api/v2/mission-control/stream.sse?max_events=1
        sse_status, sse_body = _http_request(
            f"{server.base_url}/api/v2/mission-control/stream.sse?max_events=1",
            headers={"Authorization": f"Bearer {server.token}"},
        )
        assert sse_status == 200
        data_lines = [
            line[len("data:") :].strip()
            for line in sse_body.decode("utf-8").splitlines()
            if line.startswith("data:")
        ]
        assert len(data_lines) >= 1
        sse_payload = json.loads(data_lines[0])
        assert sse_payload["seat_count"] == 12
        assert sse_payload["privacy_airlock"]["loopback_only"] is True

    # AIMD GPU backpressure
    aimd = AimdBackpressureController(initial_fps=6.0, max_gpu_percent=90.0)
    result = aimd.record_delivery(latency_ms=10.0, gpu_percent=95.0, sample_telemetry=False)
    assert "gpu_pressure" in result["pressure_sources"]
    assert aimd.current_target_fps() < 6.0


# ---------------------------------------------------------------------------
# 5. Live StudioPipeline + WatchServer + MosaicPipControlCenter integration
# ---------------------------------------------------------------------------


def test_studio_pipeline_live_watch_server_integration(tmp_path: Path) -> None:
    preview_bytes = b"\x89PNG\r\n\x1a\nFAKEFRAME"
    with WatchServer(host="127.0.0.1", port=0, repo_root=tmp_path) as server:
        pipeline = StudioPipeline(
            watch_server=server,
            repo_root=tmp_path,
            seat_id="studio-seat-1",
            seat_kind="hdesk",
        )
        pipeline.register_adapter(_PreviewRenderAdapter(preview_bytes), role="visual_render")

        receipts, _ = pipeline.run()
        assert len(receipts) > 0

        status, body = _http_request(
            f"{server.base_url}/api/v2/mission-control/feed",
            headers={"Authorization": f"Bearer {server.token}"},
        )
        assert status == 200
        feed = json.loads(body.decode("utf-8"))
        seats_by_id = {seat["seat_id"]: seat for seat in feed["seats"]}
        assert "studio-seat-1" in seats_by_id
        assert seats_by_id["studio-seat-1"]["seat_kind"] == "hdesk"
        assert seats_by_id["studio-seat-1"]["frame_delta_count"] >= 1

        saved = pipeline.mission_control.save_stage_capture("keyframe.png", b"data")
        airlock_root = (tmp_path / ".ops" / "captures").resolve()
        assert saved.is_relative_to(airlock_root)
        assert saved.read_bytes() == b"data"
