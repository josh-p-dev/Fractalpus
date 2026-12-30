"""Real live loopback tests for Watchable Mosaic & PiP Control Center v2 (#4424)."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.mosaic_pip_v2 import (
    HARD_WALL_TYPES,
    AimdBackpressureController,
)
from fractalpus.ghost_hands.os_notifier import NotificationReceipt, notify_tier_b_pause
from fractalpus.ghost_hands.watch_server import WatchServer


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = dict(headers or {})
    if payload is not None and "Content-Type" not in req_headers:
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read()


def test_loopback_only_enforcement(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="non-loopback"):
        WatchServer(host="0.0.0.0", port=0, repo_root=tmp_path)
    with pytest.raises(ValueError, match="non-loopback"):
        WatchServer(host="203.0.113.42", port=0, repo_root=tmp_path)


def test_unlimited_tiles_and_aimd_backpressure(tmp_path: Path) -> None:
    """Verify >=16 concurrent tiles register cleanly (zero invented caps) and AIMD adapts."""
    aimd = AimdBackpressureController(
        initial_fps=6.0,
        min_fps=0.5,
        max_fps=20.0,
        target_latency_ms=50.0,
        additive_step=1.0,
        multiplicative_beta=0.5,
    )
    snap_fast = aimd.record_delivery(latency_ms=10.0, queue_depth=0)
    assert snap_fast["current_fps"] == 7.0
    assert snap_fast["backpressure_events"] == 0

    snap_slow = aimd.record_delivery(latency_ms=120.0, queue_depth=4)
    assert snap_slow["current_fps"] == 3.5
    assert snap_slow["backpressure_events"] == 1

    with WatchServer(host="127.0.0.1", port=0, repo_root=tmp_path) as server:
        for idx in range(16):
            server.mosaic.register_tile(
                f"lane-{idx:02d}",
                lane_id=f"gh-lane-{idx:02d}",
                label=f"Ghost Lane {idx:02d}",
                surface="browser" if idx % 2 == 0 else "desktop",
            )
            server.mosaic.push_frame(
                f"lane-{idx:02d}",
                f"JPEG-FRAME-{idx}".encode("ascii"),
                encode_latency_ms=12.0,
            )

        auth = {"Authorization": f"Bearer {server.token}"}
        code, _, body = _http_request(f"{server.base_url}/api/v2/mosaic/state", headers=auth)
        assert code == 200
        state = json.loads(body.decode("utf-8"))
        assert state["ok"] is True
        assert state["tile_count"] == 16
        assert len(state["tiles"]) == 16
        assert state["focus_stolen"] is False
        assert state["cursor_stolen"] is False
        assert all(t["focus_stolen"] is False and t["cursor_stolen"] is False for t in state["tiles"])


def test_full_live_e2e_mosaic_pip_tier_b_take_control_resume_complete(tmp_path: Path) -> None:
    """Full live loopback E2E: >=2 tiles -> MJPEG/SSE -> Tier-B pause -> 403 CSRF -> Take-Control -> Resume -> Complete."""
    fired_notifications: list[dict[str, Any]] = []

    def _recording_notifier(
        surface_id: str,
        handoff_id: str,
        wall_reason: str,
        *,
        step_narration: str = "",
        audio_cue: bool = False,
    ) -> NotificationReceipt:
        receipt = NotificationReceipt(
            backend="test_notifier",
            dispatched=True,
            fallback_used=False,
            title=f"Paused {surface_id}",
            message=f"{wall_reason}: {step_narration}",
            surface_id=surface_id,
            handoff_id=handoff_id,
            timestamp_utc="2026-12-29T00:00:00Z",
            audio_cue_requested=audio_cue,
            focus_stolen=False,
            cursor_stolen=False,
        )
        fired_notifications.append(receipt.to_dict())
        return receipt

    with WatchServer(
        host="127.0.0.1",
        port=0,
        repo_root=tmp_path,
        notifier=_recording_notifier,
    ) as server:
        server.mosaic.register_tile("tile-a", lane_id="lane-a", label="Checkout Browser", surface="browser")
        server.mosaic.register_tile("tile-b", lane_id="lane-b", label="Desktop IDE", surface="desktop")
        server.mosaic.push_frame("tile-a", b"\xff\xd8\xff\xe0FAKEJPEG-A1", content_type="image/jpeg")
        server.mosaic.push_frame("tile-b", b"\xff\xd8\xff\xe0FAKEJPEG-B1", content_type="image/jpeg")

        auth = {"Authorization": f"Bearer {server.token}"}
        csrf_headers = {
            "Authorization": f"Bearer {server.token}",
            "X-CSRF-Token": server.csrf_token,
            "Origin": f"http://127.0.0.1:{server.server_port}",
        }

        # 1. Verify Mosaic HTML UI serves cleanly on loopback.
        code, _, html_body = _http_request(f"{server.base_url}/mosaic", headers=auth)
        assert code == 200
        assert b"Ghost Hands Mosaic &amp; PiP Control Center v2" in html_body
        assert b"focus_stolen=false" in html_body

        # 2. Verify live MJPEG stream for tile-a.
        code, headers, mjpeg_body = _http_request(
            f"{server.base_url}/api/v2/mosaic/tile/tile-a/mjpeg?max_frames=2",
            headers=auth,
        )
        assert code == 200
        assert "multipart/x-mixed-replace" in headers.get("Content-Type", "")
        assert mjpeg_body.count(b"--frame\r\n") == 2
        assert b"FAKEJPEG-A1" in mjpeg_body

        # 3. Verify live SSE delta stream reports >=2 tiles and zero focus/cursor steal.
        code, headers, sse_body = _http_request(
            f"{server.base_url}/api/v2/mosaic/events?max_events=1",
            headers=auth,
        )
        assert code == 200
        assert "text/event-stream" in headers.get("Content-Type", "")
        first_line = sse_body.decode("utf-8").splitlines()[0]
        assert first_line.startswith("data: ")
        sse_payload = json.loads(first_line[6:])
        assert sse_payload["tile_count"] == 2
        assert sse_payload["focus_stolen"] is False
        assert sse_payload["cursor_stolen"] is False

        # 4. Reject missing CSRF token (403) and non-loopback Origin (403).
        code_no_csrf, _, _ = _http_request(
            f"{server.base_url}/api/v2/mosaic/tile/tile-a/pause",
            method="POST",
            headers=auth,
            payload={"wall_type": "captcha_turnstile"},
        )
        assert code_no_csrf == 403

        code_bad_origin, _, _ = _http_request(
            f"{server.base_url}/api/v2/mosaic/tile/tile-a/pause",
            method="POST",
            headers={**csrf_headers, "Origin": "https://evil.example.com"},
            payload={"wall_type": "captcha_turnstile"},
        )
        assert code_bad_origin == 403

        # 5. Trigger Tier-B pause with valid CSRF -> fires os_notifier + auto-pins PiP.
        code_pause, _, body_pause = _http_request(
            f"{server.base_url}/api/v2/mosaic/tile/tile-a/pause",
            method="POST",
            headers=csrf_headers,
            payload={
                "wall_type": "captcha_turnstile",
                "reason": "Cloudflare Turnstile challenge detected",
                "audio_cue": True,
            },
        )
        assert code_pause == 200
        pause_data = json.loads(body_pause.decode("utf-8"))
        assert pause_data["tile"]["state"] == "tier_b_paused"
        assert pause_data["tile"]["pip_pinned"] is True
        assert pause_data["receipt"]["csrf_token_verified"] is True
        assert pause_data["focus_stolen"] is False
        assert pause_data["cursor_stolen"] is False
        assert len(fired_notifications) == 1
        assert fired_notifications[0]["audio_cue_requested"] is True

        # 6a. Take-Control before worker ack -> honest takeover_pending (202 Accepted).
        code_take, _, body_take = _http_request(
            f"{server.base_url}/api/v2/mosaic/tile/tile-a/take-control",
            method="POST",
            headers=csrf_headers,
            payload={"actor": "human", "reason": "Solving Turnstile"},
        )
        assert code_take == 202
        take_data = json.loads(body_take.decode("utf-8"))
        assert take_data["tile"]["state"] == "takeover_pending"
        assert take_data["handoff_status"] == "pending_worker_ack"
        assert take_data["worker_acknowledged"] is False
        assert take_data["control_transfer_completed"] is False
        assert take_data["receipt"]["from_state"] == "tier_b_paused"
        assert take_data["receipt"]["to_state"] == "takeover_pending"

        # 6b. Worker acknowledges suspension -> completes transfer to human_in_control.
        code_ack, _, body_ack = _http_request(
            f"{server.base_url}/api/v2/mosaic/tile/tile-a/ack-suspension",
            method="POST",
            headers=csrf_headers,
            payload={
                "worker_id": "worker-tile-a",
                "epoch": take_data["tile"]["handoff_epoch"],
                "reason": "Suspended before next click",
            },
        )
        assert code_ack == 200
        ack_data = json.loads(body_ack.decode("utf-8"))
        assert ack_data["tile"]["state"] == "human_in_control"
        assert ack_data["handoff_status"] == "acknowledged"
        assert ack_data["worker_acknowledged"] is True
        assert ack_data["control_transfer_completed"] is True
        assert ack_data["receipt"]["from_state"] == "takeover_pending"
        assert ack_data["receipt"]["to_state"] == "human_in_control"

        # 7. Resume (human_in_control -> autonomous).
        code_resume, _, body_resume = _http_request(
            f"{server.base_url}/api/v2/mosaic/tile/tile-a/resume",
            method="POST",
            headers=csrf_headers,
            payload={"actor": "human", "reason": "Turnstile solved"},
        )
        assert code_resume == 200
        resume_data = json.loads(body_resume.decode("utf-8"))
        assert resume_data["tile"]["state"] == "autonomous"
        assert resume_data["receipt"]["from_state"] == "human_in_control"
        assert resume_data["receipt"]["to_state"] == "autonomous"

        # 8. Complete resumed lane (autonomous -> completed) with auditable receipt.
        code_done, _, body_done = _http_request(
            f"{server.base_url}/api/v2/mosaic/tile/tile-a/complete",
            method="POST",
            headers=csrf_headers,
            payload={"actor": "ghost_hands", "reason": "Checkout verified"},
        )
        assert code_done == 200
        done_data = json.loads(body_done.decode("utf-8"))
        assert done_data["tile"]["state"] == "completed"
        assert done_data["receipt"]["to_state"] == "completed"

        # 9. Verify PiP pin/unpin on tile-b preserves zero focus/cursor steal.
        code_pip, _, body_pip = _http_request(
            f"{server.base_url}/api/v2/mosaic/tile/tile-b/pip",
            method="POST",
            headers=csrf_headers,
            payload={"pinned": True},
        )
        assert code_pip == 200
        pip_data = json.loads(body_pip.decode("utf-8"))
        assert pip_data["active_pip_tile_id"] == "tile-b"
        assert pip_data["focus_stolen"] is False
        assert pip_data["cursor_stolen"] is False


def test_all_five_hard_walls_and_invalid_transitions_return_409(tmp_path: Path) -> None:
    """All 5 Standing Human Authority hard walls pause cleanly; invalid transitions return 409."""
    expected_walls = {
        "captcha_turnstile",
        "login_mfa",
        "kyc",
        "financial_spend",
        "keystore_secrets",
    }
    assert HARD_WALL_TYPES == expected_walls

    with WatchServer(host="127.0.0.1", port=0, repo_root=tmp_path, notifier=lambda *a, **kw: {"ok": True}) as server:
        csrf_headers = {
            "Authorization": f"Bearer {server.token}",
            "X-CSRF-Token": server.csrf_token,
        }
        for wall in sorted(expected_walls):
            tid = f"wall-tile-{wall}"
            server.mosaic.register_tile(tid, label=wall)
            code, _, body = _http_request(
                f"{server.base_url}/api/v2/mosaic/tile/{tid}/pause",
                method="POST",
                headers=csrf_headers,
                payload={"wall_type": wall},
            )
            assert code == 200
            data = json.loads(body.decode("utf-8"))
            assert data["tile"]["state"] == "tier_b_paused"
            assert data["tile"]["wall_type"] == wall

            # Pausing an already paused tile -> 409 Conflict.
            code_dup, _, _ = _http_request(
                f"{server.base_url}/api/v2/mosaic/tile/{tid}/pause",
                method="POST",
                headers=csrf_headers,
                payload={"wall_type": wall},
            )
            assert code_dup == 409

        # Unknown wall -> 400 Bad Request.
        server.mosaic.register_tile("tile-check")
        code_bad_wall, _, _ = _http_request(
            f"{server.base_url}/api/v2/mosaic/tile/tile-check/pause",
            method="POST",
            headers=csrf_headers,
            payload={"wall_type": "not_a_real_wall"},
        )
        assert code_bad_wall == 400

        # Take-control on autonomous tile -> 409 Conflict.
        code_bad_take, _, _ = _http_request(
            f"{server.base_url}/api/v2/mosaic/tile/tile-check/take-control",
            method="POST",
            headers=csrf_headers,
            payload={},
        )
        assert code_bad_take == 409

        # Resume on autonomous tile -> 409 Conflict.
        code_bad_resume, _, _ = _http_request(
            f"{server.base_url}/api/v2/mosaic/tile/tile-check/resume",
            method="POST",
            headers=csrf_headers,
            payload={},
        )
        assert code_bad_resume == 409


def test_os_notifier_audio_cue_and_zero_focus_steal() -> None:
    """Verify os_notifier supports audio_cue across OSes and safe stderr fallback."""
    spawned: list[list[str]] = []

    def _fake_popen(cmd: list[str], **_kwargs: Any) -> object:
        spawned.append(cmd)
        return object()

    win_receipt = notify_tier_b_pause(
        "tile-win",
        "rcpt-1",
        "financial_spend",
        step_narration="Confirm payment",
        audio_cue=True,
        platform_name="win32",
        popen_fn=_fake_popen,
        which_fn=lambda name: "powershell.exe" if name == "powershell" else None,
    )
    assert win_receipt.dispatched is True
    assert win_receipt.audio_cue_requested is True
    assert win_receipt.focus_stolen is False
    assert win_receipt.cursor_stolen is False
    assert "ms-winsoundevent:Notification.Default" in spawned[-1][-1]

    buf = io.StringIO()
    fallback_receipt = notify_tier_b_pause(
        "tile-headless",
        "rcpt-2",
        "login_mfa",
        audio_cue=True,
        platform_name="linux",
        which_fn=lambda _name: None,
        stderr_stream=buf,
    )
    assert fallback_receipt.fallback_used is True
    assert fallback_receipt.focus_stolen is False
    assert fallback_receipt.cursor_stolen is False
    assert "login_mfa" in buf.getvalue()
