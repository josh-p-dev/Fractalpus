"""Tests for cockpit mutation auth, CSRF/Origin gating, atomic audit ordering, and multi-repo SSE isolation (#8458)."""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from fractalpus.mission_control.multi_repo_cockpit import (
    MULTI_REPO_SSE_SCHEMA_VERSION,
    MultiRepoSSEMultiplexer,
    iter_multi_repo_sse_frames,
    poll_multi_repo_events,
)
from fractalpus.mission_control.server import (
    AUDIT_LOG_RELPATH,
    LEASE_STATE_RELPATH,
    create_cockpit_server,
    is_allowed_loopback_origin,
)


def _start_server(
    repo_root: Path,
    *,
    workspace_roots: list[Path] | None = None,
) -> tuple[Any, str, str, threading.Thread]:
    srv, _url, token = create_cockpit_server(
        repo_root=repo_root,
        host="127.0.0.1",
        port=0,
        include_prs=False,
        workspace_roots=workspace_roots,
    )
    host, port = srv.server_address[0], srv.server_address[1]
    base_url = f"http://{host}:{port}"
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, base_url, token, thread


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
) -> tuple[int, str]:
    req_headers = dict(headers or {})
    data = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


def _parse_sse_frames(body: str) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for block in body.strip().split("\n\n"):
        if not block.strip():
            continue
        ev_id = ""
        ev_name = ""
        data_raw = ""
        for line in block.splitlines():
            if line.startswith("id:"):
                ev_id = line[3:].strip()
            elif line.startswith("event:"):
                ev_name = line[6:].strip()
            elif line.startswith("data:"):
                data_raw = line[5:].strip()
        frames.append(
            {
                "id": ev_id,
                "event": ev_name,
                "data": json.loads(data_raw) if data_raw else None,
            }
        )
    return frames


@pytest.mark.parametrize(
    ("origin", "expected"),
    [
        ("http://127.0.0.1", True),
        ("http://127.0.0.1:8080", True),
        ("https://127.0.0.1:8443", True),
        ("http://localhost", True),
        ("http://localhost:3000", True),
        ("https://localhost:8443", True),
        ("http://[::1]", True),
        ("http://[::1]:9000", True),
        ("https://[::1]:9443", True),
        ("", False),
        ("null", False),
        ("https://evil.example", False),
        ("http://127.0.0.1.evil.example", False),
        ("http://localhost.evil.example", False),
        ("ftp://127.0.0.1:21", False),
        ("http://127.0.0.1:8080/path", False),
    ],
)
def test_is_allowed_loopback_origin(origin: str, expected: bool) -> None:
    assert is_allowed_loopback_origin(origin) is expected


def test_unauthenticated_post_pause_fails_closed(tmp_path: Path) -> None:
    srv, base_url, _token, _thread = _start_server(tmp_path)
    try:
        status, _body = _http_request(
            f"{base_url}/api/actions/pause",
            method="POST",
            headers={"Origin": "http://127.0.0.1:8080"},
            json_body={"reason": "test"},
        )
        assert status in {401, 403}
        assert not (tmp_path / AUDIT_LOG_RELPATH).exists()
        assert not (tmp_path / LEASE_STATE_RELPATH).exists()
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize(
    "auth_mode",
    ["bearer", "header", "cookie"],
)
def test_csrf_replay_evil_origin_rejected(tmp_path: Path, auth_mode: str) -> None:
    srv, base_url, token, _thread = _start_server(tmp_path)
    try:
        headers = {"Origin": "https://evil.example"}
        if auth_mode == "bearer":
            headers["Authorization"] = f"Bearer {token}"
        elif auth_mode == "header":
            headers["X-Fractalpus-Token"] = token
        else:
            headers["Cookie"] = f"fractalpus_token={token}"

        status, _body = _http_request(
            f"{base_url}/api/actions/pause",
            method="POST",
            headers=headers,
            json_body={"reason": "csrf"},
        )
        assert status == 403
        assert not (tmp_path / AUDIT_LOG_RELPATH).exists()
        assert not (tmp_path / LEASE_STATE_RELPATH).exists()
    finally:
        srv.shutdown()
        srv.server_close()


def test_missing_origin_with_valid_token_rejected(tmp_path: Path) -> None:
    srv, base_url, token, _thread = _start_server(tmp_path)
    try:
        status, _body = _http_request(
            f"{base_url}/api/actions/approve",
            method="POST",
            headers={"Authorization": f"Bearer {token}"},
            json_body={"reason": "no-origin"},
        )
        assert status == 403
        assert not (tmp_path / AUDIT_LOG_RELPATH).exists()
        assert not (tmp_path / LEASE_STATE_RELPATH).exists()
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize("action", ["approve", "pause", "rollback"])
def test_valid_mutation_actions_succeed_and_write_audit_and_lease(tmp_path: Path, action: str) -> None:
    srv, base_url, token, _thread = _start_server(tmp_path)
    try:
        status, body = _http_request(
            f"{base_url}/api/actions/{action}",
            method="POST",
            headers={
                "Origin": "http://127.0.0.1:8080",
                "Authorization": f"Bearer {token}",
            },
            json_body={"reason": f"test-{action}"},
        )
        assert status == 200
        receipt = json.loads(body)
        assert receipt["ok"] is True
        assert receipt["action"] == action
        assert receipt["audit_id"]
        assert receipt["timestamp_utc"]

        audit_path = tmp_path / AUDIT_LOG_RELPATH
        lease_path = tmp_path / LEASE_STATE_RELPATH
        assert audit_path.is_file()
        assert lease_path.is_file()

        audit_lines = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert any(entry["audit_id"] == receipt["audit_id"] and entry["action"] == action for entry in audit_lines)

        lease = json.loads(lease_path.read_text(encoding="utf-8"))
        assert lease["last_action"] == action
        assert lease["last_audit_id"] == receipt["audit_id"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_atomic_audit_before_lease_write_ordering(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    orig_replace = os.replace
    replace_targets: list[Path] = []
    observed: dict[str, Any] = {}

    def spy_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        dst_path = Path(dst)
        replace_targets.append(dst_path)
        if dst_path == tmp_path / LEASE_STATE_RELPATH:
            audit_path = tmp_path / AUDIT_LOG_RELPATH
            assert audit_path.is_file(), "Audit log MUST exist before lease state is written"
            entries = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            assert entries, "Audit log MUST contain the entry before lease write"
            lease_payload = json.loads(Path(src).read_text(encoding="utf-8"))
            observed["audit_id_in_log"] = entries[-1]["audit_id"]
            observed["audit_id_in_lease"] = lease_payload["last_audit_id"]
        orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)

    srv, base_url, token, _thread = _start_server(tmp_path)
    try:
        status, body = _http_request(
            f"{base_url}/api/actions/pause",
            method="POST",
            headers={
                "Origin": "http://localhost:9000",
                "X-Fractalpus-Token": token,
            },
            json_body={"reason": "ordering"},
        )
        assert status == 200
        receipt = json.loads(body)
        assert replace_targets == [tmp_path / AUDIT_LOG_RELPATH, tmp_path / LEASE_STATE_RELPATH]
        assert observed["audit_id_in_log"] == receipt["audit_id"]
        assert observed["audit_id_in_lease"] == receipt["audit_id"]
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize("action", ["approve", "pause", "rollback"])
def test_get_mutation_endpoints_rejected_with_405(tmp_path: Path, action: str) -> None:
    srv, base_url, token, _thread = _start_server(tmp_path)
    try:
        status, _body = _http_request(
            f"{base_url}/api/actions/{action}?token={token}",
            method="GET",
        )
        assert status == 405
        assert not (tmp_path / AUDIT_LOG_RELPATH).exists()
        assert not (tmp_path / LEASE_STATE_RELPATH).exists()
    finally:
        srv.shutdown()
        srv.server_close()


def test_multi_repo_sse_isolation_python_api(tmp_path: Path) -> None:
    healthy_repo = tmp_path / "healthy-repo"
    (healthy_repo / ".ops").mkdir(parents=True)
    missing_repo = tmp_path / "missing-repo"

    batch = poll_multi_repo_events(workspace_roots=[healthy_repo, missing_repo], since_seq=0)
    assert batch["schema_version"] == MULTI_REPO_SSE_SCHEMA_VERSION
    events = batch["events"]
    assert len(events) == 2

    by_slug = {ev["repo_slug"]: ev for ev in events}
    assert by_slug["healthy-repo"]["event"] == "repo_update"
    assert by_slug["healthy-repo"]["status"] == "healthy"
    assert by_slug["missing-repo"]["event"] == "repo_degraded"
    assert by_slug["missing-repo"]["degraded_organ_alerts"]

    mux = MultiRepoSSEMultiplexer(workspace_roots=[healthy_repo, missing_repo])
    frames = list(mux.iter_sse_frames(once=True))
    assert len(frames) == 2
    conv_frames = list(iter_multi_repo_sse_frames(workspace_roots=[healthy_repo, missing_repo], once=True))
    assert len(conv_frames) == 2


def test_multi_repo_sse_stream_http_endpoint(tmp_path: Path) -> None:
    healthy_repo = tmp_path / "alpha-healthy"
    (healthy_repo / ".ops").mkdir(parents=True)
    corrupt_repo = tmp_path / "beta-corrupt"
    (corrupt_repo / ".ops").mkdir(parents=True)
    (corrupt_repo / ".ops" / "autopilot_daemon.json").write_text("{not-valid-json", encoding="utf-8")

    srv, base_url, token, _thread = _start_server(
        tmp_path,
        workspace_roots=[healthy_repo, corrupt_repo],
    )
    try:
        status, body = _http_request(
            f"{base_url}/api/multi-repo/stream?once=1&token={token}",
            method="GET",
        )
        assert status == 200
        frames = _parse_sse_frames(body)
        assert len(frames) == 2
        by_slug = {f["data"]["repo_slug"]: f for f in frames}
        assert by_slug["alpha-healthy"]["event"] == "repo_update"
        assert by_slug["alpha-healthy"]["data"]["status"] == "healthy"
        assert by_slug["beta-corrupt"]["event"] == "repo_degraded"
        assert by_slug["beta-corrupt"]["data"]["error"]
    finally:
        srv.shutdown()
        srv.server_close()
