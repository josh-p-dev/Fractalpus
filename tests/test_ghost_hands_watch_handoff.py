"""End-to-end tests for Watch Ghost Hands PiP server, handoff queue, OS notifier, and CLI."""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from fractalpus.ghost_hands.handoff_queue import HandoffQueue, normalize_wall_reason
from fractalpus.ghost_hands.os_notifier import NotificationReceipt, notify_tier_b_pause
from fractalpus.ghost_hands.watch_server import WatchServer, validate_loopback_host

WORKTREE_ROOT = Path(__file__).resolve().parent.parent

# Minimal valid JPEG payload (SOI .. EOI) with non-blank marker bytes.
SAMPLE_JPEG = (
    b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    b"\xff\xdb\x00C\x00"
    + bytes([16] * 64)
    + b"\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00"
    b"\xff\xc4\x00\x14\x00\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    b"\xff\xda\x00\x08\x01\x01\x00\x00?\x00\xbf\x00\xff\xd9"
)


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    payload: dict[str, object] | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, str], bytes]:
    req_headers = dict(headers or {})
    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read()


def _run_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{WORKTREE_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(WORKTREE_ROOT)
    )
    return subprocess.run(
        [sys.executable, "-m", "fractalpus", *args],
        cwd=str(cwd or WORKTREE_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )


def _parse_mjpeg_frames(raw: bytes, boundary: bytes = b"frame") -> list[bytes]:
    parts = raw.split(b"--" + boundary)
    frames: list[bytes] = []
    for part in parts:
        if not part or part.strip() in (b"", b"--"):
            continue
        sep = b"\r\n\r\n"
        idx = part.find(sep)
        if idx == -1:
            sep = b"\n\n"
            idx = part.find(sep)
        if idx == -1:
            continue
        body = part[idx + len(sep) :]
        if body.endswith(b"\r\n"):
            body = body[:-2]
        elif body.endswith(b"\n"):
            body = body[:-1]
        if body:
            frames.append(body)
    return frames


def _parse_sse_events(raw: bytes) -> list[dict[str, object]]:
    text = raw.decode("utf-8")
    events: list[dict[str, object]] = []
    for block in re.split(r"\r?\n\r?\n", text):
        data_lines = [
            line[5:].lstrip()
            for line in block.splitlines()
            if line.startswith("data:")
        ]
        if not data_lines:
            continue
        events.append(json.loads("\n".join(data_lines)))
    return events


# ---------------------------------------------------------------------------
# 1. WatchServer security, self-contained UI, and real streaming
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_host", ["0.0.0.0", "::", "192.0.2.10", "8.8.8.8", ""])
def test_watch_server_rejects_non_loopback_hosts_before_bind(
    tmp_path: Path, bad_host: str
) -> None:
    with pytest.raises(ValueError):
        validate_loopback_host(bad_host)

    with pytest.raises(ValueError):
        WatchServer(host=bad_host, port=0, repo_root=tmp_path)


def test_watch_server_binds_loopback_and_requires_auth_on_all_endpoints(
    tmp_path: Path,
) -> None:
    queue = HandoffQueue(repo_root=tmp_path)
    with WatchServer(host="127.0.0.1", port=0, handoff_queue=queue, repo_root=tmp_path) as server:
        assert server.is_running
        assert server.server_port > 0
        assert server.base_url.startswith("http://127.0.0.1:")

        endpoints: list[tuple[str, str]] = [
            ("GET", "/"),
            ("GET", "/api/status"),
            ("GET", "/api/handoffs"),
            ("GET", "/surfaces/s1/stream.mjpeg"),
            ("GET", "/surfaces/s1/stream.sse"),
            ("POST", "/surfaces/s1/pause"),
            ("POST", "/kill-switch"),
        ]

        for method, path in endpoints:
            status_missing, _, _ = _http_request(
                f"{server.base_url}{path}",
                method=method,
                payload={} if method == "POST" else None,
            )
            assert status_missing == 401, f"Expected 401 without token on {method} {path}"

            status_invalid, _, _ = _http_request(
                f"{server.base_url}{path}?token=not-the-right-token",
                method=method,
                headers={"Authorization": "Bearer wrong-token"},
                payload={} if method == "POST" else None,
            )
            assert status_invalid == 401, f"Expected 401 with bad token on {method} {path}"


def test_watch_server_serves_self_contained_ui_for_bearer_and_query_token(
    tmp_path: Path,
) -> None:
    queue = HandoffQueue(repo_root=tmp_path)
    with WatchServer(host="127.0.0.1", port=0, handoff_queue=queue, repo_root=tmp_path) as server:
        status_q, headers_q, body_q = _http_request(server.authenticated_url)
        assert status_q == 200
        assert "text/html" in headers_q.get("Content-Type", headers_q.get("content-type", ""))
        html_q = body_q.decode("utf-8")

        status_b, _, body_b = _http_request(
            f"{server.base_url}/",
            headers={"Authorization": f"Bearer {server.token}"},
        )
        assert status_b == 200
        html_b = body_b.decode("utf-8")

        for html in (html_q, html_b):
            assert not re.search(
                r"""<script[^>]+src\s*=\s*["']https?://""", html, re.IGNORECASE
            )
            assert not re.search(
                r"""<link[^>]+href\s*=\s*["']https?://""", html, re.IGNORECASE
            )
            assert "Focus Protected: Desktop 1 Untouched" in html
            for label in ("Pause", "Take Control", "Resume", "Kill Switch"):
                assert label in html


def test_watch_server_real_mjpeg_and_sse_streaming(tmp_path: Path) -> None:
    queue = HandoffQueue(repo_root=tmp_path)
    with WatchServer(
        host="127.0.0.1",
        port=0,
        handoff_queue=queue,
        repo_root=tmp_path,
        target_fps=6.0,
    ) as server:
        server.register_surface(
            "s1",
            title="Surface 1",
            status="AUTONOMOUS",
            step_narration="Opening target view",
        )
        updated = server.update_frame(
            "s1",
            SAMPLE_JPEG,
            content_type="image/jpeg",
            step_narration="Frame pushed",
        )
        assert updated is True

        start = time.monotonic()
        status_mjpeg, headers_mjpeg, body_mjpeg = _http_request(
            f"{server.base_url}/surfaces/s1/stream.mjpeg?max_frames=3&fps=6",
            headers={"Authorization": f"Bearer {server.token}"},
            timeout=5.0,
        )
        elapsed = time.monotonic() - start
        assert status_mjpeg == 200
        ctype = headers_mjpeg.get("Content-Type", headers_mjpeg.get("content-type", ""))
        assert "multipart/x-mixed-replace" in ctype

        frames = _parse_mjpeg_frames(body_mjpeg)
        assert len(frames) == 3
        for frame in frames:
            assert frame == SAMPLE_JPEG
            assert len(frame) > 20
        assert (len(frames) / max(elapsed, 0.001)) >= 2.0

        def push_sse_update() -> None:
            time.sleep(0.15)
            server.set_surface_status(
                "s1",
                "VERIFIED",
                step_narration="Frame verified",
            )

        updater = threading.Thread(target=push_sse_update, daemon=True)
        updater.start()
        status_sse, headers_sse, body_sse = _http_request(
            f"{server.base_url}/surfaces/s1/stream.sse?max_events=2",
            headers={"Authorization": f"Bearer {server.token}"},
            timeout=5.0,
        )
        updater.join(timeout=1.0)
        assert status_sse == 200
        sse_ctype = headers_sse.get("Content-Type", headers_sse.get("content-type", ""))
        assert "text/event-stream" in sse_ctype

        events = _parse_sse_events(body_sse)
        assert len(events) == 2
        assert all(isinstance(ev, dict) for ev in events)


# ---------------------------------------------------------------------------
# 2. Dual-surface Tier-B pause isolation & resume (HTTP + CLI)
# ---------------------------------------------------------------------------


def test_dual_surface_isolation_and_http_resume(tmp_path: Path) -> None:
    canonical, category = normalize_wall_reason("login")
    assert canonical == "missing_login_or_mfa"
    assert category == "auth_mfa_captcha_kyc"

    queue = HandoffQueue(repo_root=tmp_path)
    store_path = tmp_path / ".ops" / "ghost_hands_handoffs.json"

    with WatchServer(host="127.0.0.1", port=0, handoff_queue=queue, repo_root=tmp_path) as server:
        server.register_surface("surface-a", title="Surface A", status="AUTONOMOUS")
        server.register_surface("surface-b", title="Surface B", status="AUTONOMOUS")

        handoff = queue.pause_surface(
            "surface-b",
            "login",
            step_narration="SSO challenge detected",
            notes="Waiting for MFA",
        )
        assert handoff["wall_reason"] == "missing_login_or_mfa"
        assert handoff["wall_category"] == "auth_mfa_captcha_kyc"
        assert handoff["scope_isolated"] is True
        assert handoff["status"] == "pending"

        persisted = json.loads(store_path.read_text(encoding="utf-8"))
        records = (
            persisted
            if isinstance(persisted, list)
            else persisted.get("handoffs", [])
        )
        matching = [r for r in records if r["handoff_id"] == handoff["handoff_id"]]
        assert len(matching) == 1
        assert matching[0]["scope_isolated"] is True
        assert matching[0]["wall_reason"] == "missing_login_or_mfa"

        surface_a_done = threading.Event()
        surface_b_resumed = threading.Event()
        surface_b_wait_result: list[bool] = []

        def run_surface_a() -> None:
            assert queue.wait_for_surface("surface-a", timeout=1.0, poll_interval=0.02) is True
            surface_a_done.set()

        def run_surface_b() -> None:
            res = queue.wait_for_surface("surface-b", timeout=5.0, poll_interval=0.02)
            surface_b_wait_result.append(res)
            if res:
                surface_b_resumed.set()

        thread_a = threading.Thread(target=run_surface_a, daemon=True)
        thread_b = threading.Thread(target=run_surface_b, daemon=True)
        thread_a.start()
        thread_b.start()

        assert surface_a_done.wait(timeout=1.5), "Surface A must finish while Surface B is paused"
        time.sleep(0.15)
        assert not surface_b_resumed.is_set(), "Surface B must remain blocked while pending"

        status, _, body = _http_request(
            f"{server.base_url}/handoffs/{handoff['handoff_id']}/resume",
            method="POST",
            headers={"Authorization": f"Bearer {server.token}"},
            payload={"actor": "operator", "note": "MFA completed"},
        )
        assert status == 200
        resp_json = json.loads(body.decode("utf-8"))
        assert resp_json["ok"] is True
        assert resp_json["handoff"]["status"] == "resumed"
        assert resp_json["handoff"]["audit_receipt"] is not None

        assert surface_b_resumed.wait(timeout=2.0), "HTTP resume must unblock Surface B"
        thread_a.join(timeout=1.0)
        thread_b.join(timeout=1.0)
        assert surface_b_wait_result == [True]

        persisted_after = json.loads(store_path.read_text(encoding="utf-8"))
        records_after = (
            persisted_after
            if isinstance(persisted_after, list)
            else persisted_after.get("handoffs", [])
        )
        final_rec = next(r for r in records_after if r["handoff_id"] == handoff["handoff_id"])
        assert final_rec["status"] == "resumed"
        assert final_rec["audit_receipt"]["action"] == "resume"
        assert final_rec["audit_receipt"]["actor"] == "operator"


def test_cli_resume_unblocks_paused_surface_thread_and_persists_receipt(
    tmp_path: Path,
) -> None:
    queue = HandoffQueue(repo_root=tmp_path)
    handoff = queue.pause_surface(
        "surface-b",
        "login",
        step_narration="Login required",
    )
    hid = handoff["handoff_id"]

    resumed_flag = threading.Event()
    wait_results: list[bool] = []

    def waiter() -> None:
        ok = queue.wait_for_surface("surface-b", timeout=45.0, poll_interval=0.05)
        wait_results.append(ok)
        if ok:
            resumed_flag.set()

    t = threading.Thread(target=waiter, daemon=True)
    t.start()
    time.sleep(0.15)
    assert not resumed_flag.is_set()

    proc = _run_cli("hands", "resume", hid, "--repo", str(tmp_path), "--json")
    assert proc.returncode == 0, f"CLI resume failed: stderr={proc.stderr} stdout={proc.stdout}"
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["handoff"]["status"] == "resumed"
    assert data["handoff"]["audit_receipt"] is not None

    assert resumed_flag.wait(timeout=3.0), "CLI resume must unblock waiting thread"
    t.join(timeout=1.0)
    assert wait_results == [True]


# ---------------------------------------------------------------------------
# 3. CLI end-to-end & kill switch
# ---------------------------------------------------------------------------


def test_cli_handoffs_abort_and_http_kill_switch(tmp_path: Path) -> None:
    queue = HandoffQueue(repo_root=tmp_path)
    h_pending = queue.pause_surface("s-pending", "login", step_narration="Auth wall")
    h_resumed = queue.pause_surface("s-resumed", "captcha", step_narration="Captcha wall")
    queue.resume_handoff(h_resumed["handoff_id"], actor="human", note="solved")
    h_abort = queue.pause_surface("s-abort", "payment", step_narration="Checkout wall")

    abort_proc = _run_cli(
        "hands",
        "abort",
        h_abort["handoff_id"],
        "--repo",
        str(tmp_path),
        "--reason",
        "cancelled",
        "--json",
    )
    assert abort_proc.returncode == 0, f"CLI abort failed: {abort_proc.stderr}"
    abort_data = json.loads(abort_proc.stdout)
    assert abort_data["ok"] is True
    assert abort_data["handoff"]["status"] == "aborted"
    assert abort_data["handoff"]["audit_receipt"] is not None
    assert abort_data["handoff"]["audit_receipt"]["reason"] == "cancelled"

    list_proc = _run_cli("hands", "handoffs", "--repo", str(tmp_path), "--json")
    assert list_proc.returncode == 0, f"CLI handoffs failed: {list_proc.stderr}"
    list_data = json.loads(list_proc.stdout)
    assert list_data["ok"] is True
    assert list_data["count"] == 3
    by_id = {item["handoff_id"]: item for item in list_data["handoffs"]}
    assert by_id[h_pending["handoff_id"]]["status"] == "pending"
    assert by_id[h_resumed["handoff_id"]]["status"] == "resumed"
    assert by_id[h_abort["handoff_id"]]["status"] == "aborted"

    with WatchServer(host="127.0.0.1", port=0, handoff_queue=queue, repo_root=tmp_path) as server:
        server.register_surface("s1", title="S1", status="AUTONOMOUS")
        status, _, body = _http_request(
            f"{server.base_url}/kill-switch",
            method="POST",
            headers={"Authorization": f"Bearer {server.token}"},
            payload={},
        )
        assert status == 200
        ks_data = json.loads(body.decode("utf-8"))
        assert ks_data["ok"] is True
        assert ks_data["kill_switch_engaged"] is True
        assert server.kill_switch_engaged is True
        kill_switch_file = tmp_path / ".ops" / "ghost_hands_kill_switch"
        assert kill_switch_file.is_file()


# ---------------------------------------------------------------------------
# 4. Cross-OS non-blocking notifier
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("platform_name", "binary_name", "expect_token"),
    [
        ("win32", "powershell", "powershell"),
        ("darwin", "osascript", "osascript"),
        ("linux", "notify-send", "notify-send"),
    ],
)
def test_os_notifier_cross_os_dispatch(
    platform_name: str, binary_name: str, expect_token: str
) -> None:
    calls: list[tuple[list[str], dict[str, object]]] = []

    def fake_popen(cmd: list[str], **kwargs: object) -> object:
        calls.append((list(cmd), dict(kwargs)))
        return object()

    def fake_which(name: str) -> str | None:
        return f"/usr/bin/{name}" if binary_name in name.lower() else None

    stderr_buf = io.StringIO()
    receipt = notify_tier_b_pause(
        surface_id="surface-b",
        handoff_id="h-123",
        wall_reason="missing_login_or_mfa",
        step_narration="SSO sign-in wall",
        platform_name=platform_name,
        popen_fn=fake_popen,
        which_fn=fake_which,
        stderr_stream=stderr_buf,
    )
    assert isinstance(receipt, NotificationReceipt)
    assert receipt.dispatched is True
    assert receipt.fallback_used is False
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert expect_token in cmd[0].lower()
    if platform_name == "win32":
        assert "creationflags" in kwargs
        expected_flag = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        assert int(kwargs["creationflags"]) == expected_flag


def test_os_notifier_missing_binary_falls_back_to_stderr_without_raising() -> None:
    stderr_buf = io.StringIO()
    receipt = notify_tier_b_pause(
        surface_id="surface-b",
        handoff_id="h-456",
        wall_reason="captcha_or_turnstile",
        step_narration="Verify human",
        platform_name="linux",
        which_fn=lambda _name: None,
        stderr_stream=stderr_buf,
    )
    assert receipt.backend == "stderr_fallback"
    assert receipt.dispatched is False
    assert receipt.fallback_used is True
    output = stderr_buf.getvalue()
    assert "surface-b" in output
    assert "h-456" in output


# ---------------------------------------------------------------------------
# 5. Zero standalone banned prefix naming across all 5 files
# ---------------------------------------------------------------------------


def test_zero_legacy_prefix_naming_across_feature_files() -> None:
    # Build pattern dynamically so this test file contains zero standalone matches itself.
    pattern = re.compile(r"\b(?:" + "c" + "ul" + "|" + "c" + "uld" + r")\b", re.IGNORECASE)
    files = [
        WORKTREE_ROOT / "fractalpus" / "ghost_hands" / "handoff_queue.py",
        WORKTREE_ROOT / "fractalpus" / "ghost_hands" / "os_notifier.py",
        WORKTREE_ROOT / "fractalpus" / "ghost_hands" / "watch_server.py",
        WORKTREE_ROOT / "fractalpus" / "commands" / "hands_watch_cmd.py",
        WORKTREE_ROOT / "tests" / "test_ghost_hands_watch_handoff.py",
    ]
    hits: dict[str, list[tuple[int, str]]] = {}
    for file_path in files:
        assert file_path.is_file(), f"Missing expected feature file: {file_path}"
        content = file_path.read_text(encoding="utf-8")
        file_hits: list[tuple[int, str]] = []
        for lineno, line in enumerate(content.splitlines(), start=1):
            if pattern.search(line):
                file_hits.append((lineno, line.strip()))
        if file_hits:
            hits[str(file_path.relative_to(WORKTREE_ROOT))] = file_hits
    assert hits == {}, f"Unexpected standalone legacy naming found: {hits}"
