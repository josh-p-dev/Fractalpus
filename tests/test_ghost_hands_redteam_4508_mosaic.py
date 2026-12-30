"""Red-team regression tests for Issue #4508 Findings 5 & 6.

Finding 5 — Mosaic v2 live wiring & acknowledged handoff:
  - WatchServer wires production ``register_tile()`` calls and live frame updates
    into ``MosaicPipControlCenter`` (no disconnected registries).
  - Pre-existing pending handoffs sync into Mosaic v2 tiles on WatchServer startup.
  - Takeover NEVER claims ``control_transfer_completed=True`` until the worker
    acknowledges suspension for the active handoff epoch.

Finding 6 — Fail-closed ``HUMAN_CONTROL`` ownership lock in ``swarm_mosaic``:
  - An in-flight worker returning (or raising) after takeover CANNOT overwrite
    ``HUMAN_CONTROL`` with ``COMPLETED`` or ``FAILED``.
  - A takeover arriving between ``wait_if_paused()`` and ``RUNNING`` assignment is
    NOT lost.
  - Cooperative suspension acknowledgment and ``begin_action()`` ownership gates
    fail closed at action boundaries.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.handoff_queue import HandoffQueue
from fractalpus.ghost_hands.swarm_mosaic import (
    GhostHandsSwarmOrchestrator,
    HumanControlActiveError,
    SurfaceKind,
    SurfaceStatus,
    WatchableMosaicServer,
)
from fractalpus.ghost_hands.watch_server import WatchServer

SAMPLE_JPEG = (
    b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    b"\xff\xdb\x00C\x00"
    + bytes([32] * 64)
    + b"\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00"
    b"\xff\xda\x00\x08\x01\x01\x00\x00?\x00\xbf\x00\xff\xd9"
)


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, str], bytes]:
    req_headers = dict(headers or {})
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    if payload is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read()


# ---------------------------------------------------------------------------
# Finding 6 — HUMAN_CONTROL fail-closed lock in GhostHandsSwarmOrchestrator
# ---------------------------------------------------------------------------


def test_redteam_running_worker_cannot_overwrite_human_control_with_completed() -> None:
    orch = GhostHandsSwarmOrchestrator()
    surface = orch.register_surface("s-live", SurfaceKind.BROWSER_TAB_GROUP, "Live Tab")

    entered = threading.Event()
    release_worker = threading.Event()

    def slow_worker(s: Any) -> str:
        entered.set()
        assert release_worker.wait(timeout=5.0)
        return "worker-late-result"

    runner = threading.Thread(
        target=lambda: orch.run_swarm([surface], worker_fn=slow_worker),
        daemon=True,
    )
    runner.start()
    assert entered.wait(timeout=3.0)

    taken = orch.take_control("s-live")
    assert taken.status == SurfaceStatus.HUMAN_CONTROL
    assert taken.handoff_status == "pending_worker_ack"
    assert taken.worker_acknowledged_suspension is False
    assert taken.control_transfer_completed is False

    # Worker finishes AFTER takeover without acknowledging first.
    release_worker.set()
    runner.join(timeout=5.0)
    assert not runner.is_alive()

    final = orch.get_surface("s-live")
    assert final is not None
    assert final.status == SurfaceStatus.HUMAN_CONTROL
    assert final.result is None
    assert final.worker_acknowledged_suspension is True
    assert final.handoff_status == "acknowledged"
    assert final.control_transfer_completed is True

    # Only explicit human resume transitions ownership out of HUMAN_CONTROL.
    resumed = orch.resume_surface("s-live")
    assert resumed.status == SurfaceStatus.RUNNING
    assert resumed.handoff_status == "resumed"
    assert resumed.control_transfer_completed is False


def test_redteam_failing_worker_cannot_overwrite_human_control_with_failed() -> None:
    orch = GhostHandsSwarmOrchestrator()
    surface = orch.register_surface("s-fail", SurfaceKind.HDESK, "Desktop")

    entered = threading.Event()
    release_worker = threading.Event()

    def failing_worker(s: Any) -> str:
        entered.set()
        assert release_worker.wait(timeout=5.0)
        raise RuntimeError("boom after takeover")

    runner = threading.Thread(
        target=lambda: orch.run_swarm([surface], worker_fn=failing_worker),
        daemon=True,
    )
    runner.start()
    assert entered.wait(timeout=3.0)

    orch.take_control("s-fail")
    release_worker.set()
    runner.join(timeout=5.0)
    assert not runner.is_alive()

    final = orch.get_surface("s-fail")
    assert final is not None
    assert final.status == SurfaceStatus.HUMAN_CONTROL
    assert final.error is None
    assert final.control_transfer_completed is True
    assert any("Suppressed FAILED overwrite" in line for line in final.logs)


def test_redteam_takeover_between_wait_and_running_is_not_lost() -> None:
    orch = GhostHandsSwarmOrchestrator()
    surface = orch.register_surface("s-race", SurfaceKind.BROWSER_TAB_GROUP, "Race Tab")

    injected = threading.Event()
    worker_invoked = threading.Event()
    real_wait = orch.wait_if_paused

    def racy_wait(surface_id: str, timeout: float | None = None) -> bool:
        result = real_wait(surface_id, timeout=timeout)
        # Inject takeover strictly AFTER wait_if_paused returns and BEFORE RUNNING is set.
        if surface_id == "s-race" and not injected.is_set():
            injected.set()
            orch.take_control(surface_id)
        return result

    orch.wait_if_paused = racy_wait  # type: ignore[method-assign]

    def worker(s: Any) -> str:
        worker_invoked.set()
        return "done-after-resume"

    runner = threading.Thread(
        target=lambda: orch.run_swarm([surface], worker_fn=worker),
        daemon=True,
    )
    runner.start()

    assert injected.wait(timeout=3.0)
    time.sleep(0.15)
    assert not worker_invoked.is_set(), "Worker must NOT start while HUMAN_CONTROL is locked"

    held = orch.get_surface("s-race")
    assert held is not None
    assert held.status == SurfaceStatus.HUMAN_CONTROL
    assert held.worker_acknowledged_suspension is True
    assert held.control_transfer_completed is True

    # Explicit human resume releases the worker to finish normally.
    orch.resume_surface("s-race")
    runner.join(timeout=5.0)
    assert not runner.is_alive()
    assert worker_invoked.is_set()
    assert held.status == SurfaceStatus.COMPLETED
    assert held.result == "done-after-resume"


def test_redteam_begin_action_gate_and_stale_epoch_protection() -> None:
    orch = GhostHandsSwarmOrchestrator()
    orch.register_surface("s-act", SurfaceKind.HDESK, "Action Gate")

    initial_epoch = orch.begin_action("s-act", action_name="click_submit")
    orch.take_control("s-act")

    try:
        orch.begin_action("s-act", expected_epoch=initial_epoch, action_name="click_submit")
        raise AssertionError("Expected HumanControlActiveError while under HUMAN_CONTROL")
    except HumanControlActiveError:
        pass

    surface = orch.get_surface("s-act")
    assert surface is not None
    assert surface.status == SurfaceStatus.HUMAN_CONTROL
    assert surface.worker_acknowledged_suspension is True
    assert surface.control_transfer_completed is True

    orch.resume_surface("s-act")
    # Old epoch from before takeover/resume must still be rejected.
    try:
        orch.begin_action("s-act", expected_epoch=initial_epoch, action_name="stale_click")
        raise AssertionError("Expected HumanControlActiveError for stale epoch")
    except HumanControlActiveError:
        pass

    # Current epoch succeeds.
    new_epoch = orch.begin_action("s-act", action_name="fresh_click")
    assert new_epoch > initial_epoch


def test_redteam_mosaic_swarm_http_take_control_honest_pending_and_ack() -> None:
    orch = GhostHandsSwarmOrchestrator()
    surface = orch.register_surface("s-http", SurfaceKind.BROWSER_TAB_GROUP, "HTTP Tile")

    entered = threading.Event()
    release_worker = threading.Event()

    def active_worker(s: Any) -> str:
        entered.set()
        assert release_worker.wait(timeout=5.0)
        return "should-be-suppressed"

    runner = threading.Thread(
        target=lambda: orch.run_swarm([surface], worker_fn=active_worker),
        daemon=True,
    )
    runner.start()
    assert entered.wait(timeout=3.0)

    with WatchableMosaicServer(orch, host="127.0.0.1", port=0) as server:
        headers = {"Authorization": f"Bearer {server.token}"}
        base = f"http://127.0.0.1:{server.port}"

        code_take, _, body_take = _http_request(
            f"{base}/api/surfaces/s-http/take-control",
            method="POST",
            headers=headers,
        )
        assert code_take == 202
        take_data = json.loads(body_take.decode("utf-8"))
        assert take_data["status"] == SurfaceStatus.HUMAN_CONTROL.value
        assert take_data["handoff_status"] == "pending_worker_ack"
        assert take_data["worker_acknowledged_suspension"] is False
        assert take_data["control_transfer_completed"] is False

        # Stale epoch ack rejected with 409 Conflict.
        code_stale, _, _ = _http_request(
            f"{base}/api/surfaces/s-http/ack-suspension",
            method="POST",
            headers=headers,
            payload={"worker_id": "w-1", "epoch": take_data["handoff_epoch"] + 99},
        )
        assert code_stale == 409

        # Matching epoch ack completes control transfer honestly.
        code_ack, _, body_ack = _http_request(
            f"{base}/api/surfaces/s-http/ack-suspension",
            method="POST",
            headers=headers,
            payload={"worker_id": "w-1", "epoch": take_data["handoff_epoch"]},
        )
        assert code_ack == 200
        ack_data = json.loads(body_ack.decode("utf-8"))
        assert ack_data["status"] == SurfaceStatus.HUMAN_CONTROL.value
        assert ack_data["handoff_status"] == "acknowledged"
        assert ack_data["worker_acknowledged_suspension"] is True
        assert ack_data["control_transfer_completed"] is True
        assert ack_data["worker_ack_by"] == "w-1"

    release_worker.set()
    runner.join(timeout=5.0)
    assert not runner.is_alive()
    final = orch.get_surface("s-http")
    assert final is not None
    assert final.status == SurfaceStatus.HUMAN_CONTROL
    assert final.result is None


# ---------------------------------------------------------------------------
# Finding 5 — WatchServer wires register_tile() & live frames to Mosaic v2
# ---------------------------------------------------------------------------


def test_redteam_watch_server_wires_register_tile_and_live_frames_to_mosaic_v2(
    tmp_path: Path,
) -> None:
    # Pre-existing pending handoff must sync into Mosaic v2 at startup.
    queue = HandoffQueue(repo_root=tmp_path)
    queue.pause_surface("pre-paused", "captcha", step_narration="Turnstile on startup")

    with WatchServer(host="127.0.0.1", port=0, handoff_queue=queue, repo_root=tmp_path) as server:
        register_calls: list[str] = []
        orig_register = server.mosaic.register_tile

        def spy_register(tile_id: str, **kwargs: Any) -> dict[str, Any]:
            register_calls.append(tile_id)
            return orig_register(tile_id, **kwargs)

        server.mosaic.register_tile = spy_register  # type: ignore[method-assign]

        # Production surface registration must invoke mosaic.register_tile().
        server.register_surface("live-a", title="Live Surface A", status="AUTONOMOUS")
        assert "live-a" in register_calls

        # Pushing a frame for an unregistered surface must auto-register tile & push frame.
        server.update_frame("live-b", SAMPLE_JPEG, content_type="image/jpeg", step_narration="Frame 1")
        assert "live-b" in register_calls

        auth = {"Authorization": f"Bearer {server.token}"}

        code_state, _, body_state = _http_request(f"{server.base_url}/api/v2/mosaic/state", headers=auth)
        assert code_state == 200
        state = json.loads(body_state.decode("utf-8"))
        by_id = {t["tile_id"]: t for t in state["tiles"]}
        assert "pre-paused" in by_id
        assert by_id["pre-paused"]["state"] == "tier_b_paused"
        assert "live-a" in by_id
        assert "live-b" in by_id
        assert by_id["live-b"]["has_frame"] is True
        assert by_id["live-b"]["frame_seq"] == 1

        code_status, _, body_status = _http_request(f"{server.base_url}/api/status", headers=auth)
        assert code_status == 200
        assert json.loads(body_status.decode("utf-8"))["mosaic_tile_count"] == 3

        code_mjpeg, _, mjpeg_body = _http_request(
            f"{server.base_url}/api/v2/mosaic/tile/live-b/mjpeg?max_frames=1",
            headers=auth,
        )
        assert code_mjpeg == 200
        assert SAMPLE_JPEG in mjpeg_body


def test_redteam_watch_server_takeover_requires_worker_ack_and_blocks_overwrite(
    tmp_path: Path,
) -> None:
    with WatchServer(
        host="127.0.0.1",
        port=0,
        repo_root=tmp_path,
        notifier=lambda *a, **kw: {"dispatched": True},
    ) as server:
        server.register_surface("s-ack", title="Checkout Flow", status="AUTONOMOUS")
        auth = {"Authorization": f"Bearer {server.token}"}
        csrf = {
            "Authorization": f"Bearer {server.token}",
            "X-CSRF-Token": server.csrf_token,
        }

        # 1. Pause surface -> Mosaic v2 tile pauses with pending_worker_ack.
        code_pause, _, body_pause = _http_request(
            f"{server.base_url}/surfaces/s-ack/pause",
            method="POST",
            headers=auth,
            payload={"wall_reason": "captcha", "step_narration": "Turnstile wall"},
        )
        assert code_pause == 200
        handoff_id = json.loads(body_pause.decode("utf-8"))["handoff"]["handoff_id"]

        # 2. Takeover WITHOUT worker ack MUST report pending (202), NOT completed!
        code_take, _, body_take = _http_request(
            f"{server.base_url}/surfaces/s-ack/take-control",
            method="POST",
            headers=auth,
            payload={"wall_reason": "captcha"},
        )
        assert code_take == 202
        take_data = json.loads(body_take.decode("utf-8"))
        assert take_data["handoff_status"] == "pending_worker_ack"
        assert take_data["worker_acknowledged"] is False
        assert take_data["control_transfer_completed"] is False
        assert take_data["mosaic_tile"]["state"] == "takeover_pending"
        epoch = take_data["mosaic_tile"]["handoff_epoch"]

        # 3. Non-human status updates & re-registration CANNOT strip takeover_pending.
        server.set_surface_status("s-ack", "VERIFIED")
        server.set_surface_status("s-ack", "AUTONOMOUS")
        server.register_surface("s-ack", title="Checkout Flow", status="AUTONOMOUS")
        state_mid = server.mosaic.get_state_snapshot()
        tile_mid = next(t for t in state_mid["tiles"] if t["tile_id"] == "s-ack")
        assert tile_mid["state"] == "takeover_pending"

        code_complete, _, _ = _http_request(
            f"{server.base_url}/api/v2/mosaic/tile/s-ack/complete",
            method="POST",
            headers=csrf,
            payload={},
        )
        assert code_complete == 409

        # 4. Stale epoch ack rejected with 409 Conflict.
        code_stale, _, _ = _http_request(
            f"{server.base_url}/surfaces/s-ack/ack-suspension",
            method="POST",
            headers=auth,
            payload={"worker_id": "worker-1", "epoch": epoch + 1},
        )
        assert code_stale == 409

        # 5. Valid worker suspension ack completes control transfer to human_in_control.
        code_ack, _, body_ack = _http_request(
            f"{server.base_url}/surfaces/s-ack/ack-suspension",
            method="POST",
            headers=auth,
            payload={"worker_id": "worker-1", "epoch": epoch},
        )
        assert code_ack == 200
        ack_data = json.loads(body_ack.decode("utf-8"))
        assert ack_data["tile"]["state"] == "human_in_control"
        assert ack_data["handoff_status"] == "acknowledged"
        assert ack_data["worker_acknowledged"] is True
        assert ack_data["control_transfer_completed"] is True
        assert ack_data["tile"]["worker_ack_by"] == "worker-1"

        # 6. Worker updates STILL cannot overwrite human_in_control.
        server.set_surface_status("s-ack", "VERIFIED")
        server.set_surface_status("s-ack", "AUTONOMOUS")
        state_locked = server.mosaic.get_state_snapshot()
        tile_locked = next(t for t in state_locked["tiles"] if t["tile_id"] == "s-ack")
        assert tile_locked["state"] == "human_in_control"

        # 7. Explicit human resume releases BOTH WatchServer surface and Mosaic v2 tile.
        code_res, _, _ = _http_request(
            f"{server.base_url}/handoffs/{handoff_id}/resume",
            method="POST",
            headers=auth,
            payload={"actor": "human", "note": "Solved challenge"},
        )
        assert code_res == 200
        state_after = server.mosaic.get_state_snapshot()
        tile_after = next(t for t in state_after["tiles"] if t["tile_id"] == "s-ack")
        assert tile_after["state"] == "autonomous"
        assert tile_after["handoff_status"] == "resumed"


def test_redteam_pre_acked_takeover_and_kill_switch_sync(tmp_path: Path) -> None:
    with WatchServer(
        host="127.0.0.1",
        port=0,
        repo_root=tmp_path,
        notifier=lambda *a, **kw: {"dispatched": True},
    ) as server:
        server.register_surface("s-pre", title="Pre-Ack", status="AUTONOMOUS")
        csrf = {
            "Authorization": f"Bearer {server.token}",
            "X-CSRF-Token": server.csrf_token,
        }

        code_p, _, body_p = _http_request(
            f"{server.base_url}/api/v2/mosaic/tile/s-pre/pause",
            method="POST",
            headers=csrf,
            payload={"wall_type": "login_mfa"},
        )
        assert code_p == 200
        epoch = json.loads(body_p.decode("utf-8"))["tile"]["handoff_epoch"]

        # Worker acknowledges BEFORE operator clicks Take Control.
        code_a, _, _ = _http_request(
            f"{server.base_url}/api/v2/mosaic/tile/s-pre/ack-suspension",
            method="POST",
            headers=csrf,
            payload={"worker_id": "w-pre", "epoch": epoch},
        )
        assert code_a == 200

        # Take Control completes immediately (200 OK) because ack matches current epoch.
        code_t, _, body_t = _http_request(
            f"{server.base_url}/api/v2/mosaic/tile/s-pre/take-control",
            method="POST",
            headers=csrf,
            payload={"actor": "human"},
        )
        assert code_t == 200
        t_data = json.loads(body_t.decode("utf-8"))
        assert t_data["tile"]["state"] == "human_in_control"
        assert t_data["control_transfer_completed"] is True
        assert t_data["worker_acknowledged"] is True

        # Kill switch syncs Mosaic v2 tile to error.
        code_ks, _, _ = _http_request(
            f"{server.base_url}/kill-switch",
            method="POST",
            headers={"Authorization": f"Bearer {server.token}"},
            payload={},
        )
        assert code_ks == 200
        snap = server.mosaic.get_state_snapshot()
        tile = next(t for t in snap["tiles"] if t["tile_id"] == "s-pre")
        assert tile["state"] == "error"


def test_redteam_production_watch_server_calls_register_tile() -> None:
    watch_src = (
        Path(__file__).resolve().parent.parent / "fractalpus" / "ghost_hands" / "watch_server.py"
    ).read_text(encoding="utf-8")
    assert ".register_tile(" in watch_src
