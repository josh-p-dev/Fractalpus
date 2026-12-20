"""Wave 18-C live Cockpit dogfood, CUL QA, and telemetry bridge tests.

Uses Python 3.10+ stdlib + ``pytest`` only (no ``pytest-asyncio`` required;
all async tests execute via ``asyncio.run(...)``). Zero Windows DXGI
dependency so tests pass on both Linux CI and Windows.
"""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cockpit.controls import ControlPlane
from fractalpus.cockpit.event_bus import EventBus
from fractalpus.cockpit.fleet_bridge import (
    FleetBridgeConfig,
    FleetTelemetryBridge,
    build_cockpit_stack,
)
from fractalpus.cockpit.server import CockpitServer
from fractalpus.cockpit.state_index import StateIndex
from fractalpus.cockpit.static_ui import render_cockpit_html
from fractalpus.cul import live_cockpit_qa
from fractalpus.cul.live_cockpit_qa import (
    audit_cockpit_html_sanity,
    extract_cockpit_dom_elements,
    index_cockpit_elements,
    mint_and_verify_wave_tablets,
    run_live_cockpit_qa,
)


def _file_snapshot(path: Path) -> tuple[bytes, int, str]:
    data = path.read_bytes()
    st = path.stat()
    return data, st.st_mtime_ns, hashlib.sha256(data).hexdigest()


def _wait_for_file(path: Path, timeout_s: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if path.is_file():
            raw = path.read_text(encoding="utf-8").strip()
            if raw:
                return json.loads(raw)
        time.sleep(0.05)
    raise TimeoutError(f"Timed out waiting for ready file {path.name}")


def _http_get(host: str, port: int, path: str, timeout: float = 5.0) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        body = resp.read()
        headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, headers, body
    finally:
        conn.close()


def _probe_sse(host: str, port: int, endpoint: str, timeout: float = 5.0) -> tuple[int, str, str]:
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", endpoint, headers={"Accept": "text/event-stream"})
        resp = conn.getresponse()
        ctype = (resp.getheader("Content-Type") or "").lower()
        first_line = ""
        if resp.status == 200 and ctype.startswith("text/event-stream"):
            first_line = resp.readline(4096).decode("utf-8", errors="replace").strip()
        return resp.status, ctype, first_line
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. FleetTelemetryBridge
# ---------------------------------------------------------------------------


def test_fleet_bridge_read_only_and_idempotent(tmp_path: Path) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    card = shifts_dir / "shift_alpha.json"
    card.write_text(
        json.dumps(
            {
                "conversation_id": "lane-alpha",
                "level": "L3",
                "role": "worker",
                "status": "active",
                "cost_usd": None,
            }
        ),
        encoding="utf-8",
    )
    before = _file_snapshot(card)

    event_bus = EventBus(tmp_path / "events.jsonl")
    state_index = StateIndex(tmp_path / "state.sqlite3")
    try:
        bridge = FleetTelemetryBridge(
            config=FleetBridgeConfig(shifts_dir=shifts_dir),
            event_bus=event_bus,
            state_index=state_index,
        )
        emitted_first = bridge.poll_once()
        emitted_second = bridge.poll_once()

        after = _file_snapshot(card)
        assert emitted_first == 1
        assert emitted_second == 0
        assert after == before
    finally:
        state_index.close()


def test_fleet_bridge_null_vs_zero_cost_semantics(tmp_path: Path) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()

    (shifts_dir / "shift_null.json").write_text(
        json.dumps({"conversation_id": "lane-null", "status": "active"}),
        encoding="utf-8",
    )
    (shifts_dir / "shift_explicit_null.json").write_text(
        json.dumps({"conversation_id": "lane-exp-null", "status": "active", "cost_usd": None}),
        encoding="utf-8",
    )
    (shifts_dir / "shift_zero.json").write_text(
        json.dumps({"conversation_id": "lane-zero", "status": "active", "cost_usd": 0}),
        encoding="utf-8",
    )

    events_path = tmp_path / "events.jsonl"
    event_bus = EventBus(events_path)
    state_index = StateIndex(tmp_path / "state.sqlite3")
    try:
        bridge = FleetTelemetryBridge(
            config=FleetBridgeConfig(shifts_dir=shifts_dir),
            event_bus=event_bus,
            state_index=state_index,
        )
        assert bridge.poll_once() == 3

        rows = [
            json.loads(line)
            for line in events_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        by_lane = {r["lane_id"]: r for r in rows}
        assert by_lane["lane-null"]["cost_usd"] is None
        assert by_lane["lane-exp-null"]["cost_usd"] is None
        assert by_lane["lane-zero"]["cost_usd"] == 0.0
        assert isinstance(by_lane["lane-zero"]["cost_usd"], float)
    finally:
        state_index.close()


def test_fleet_bridge_malformed_json_resilience(tmp_path: Path) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    (shifts_dir / "corrupt.json").write_text("{not valid json", encoding="utf-8")
    (shifts_dir / "valid.json").write_text(
        json.dumps({"conversation_id": "lane-valid", "status": "active"}),
        encoding="utf-8",
    )

    event_bus = EventBus(tmp_path / "events.jsonl")
    state_index = StateIndex(tmp_path / "state.sqlite3")
    try:
        bridge = FleetTelemetryBridge(
            config=FleetBridgeConfig(shifts_dir=shifts_dir),
            event_bus=event_bus,
            state_index=state_index,
        )
        assert bridge.poll_once() == 1
    finally:
        state_index.close()


def test_fleet_bridge_live_sse_delivery(tmp_path: Path) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    (shifts_dir / "shift_live.json").write_text(
        json.dumps({"conversation_id": "lane-live", "status": "active"}),
        encoding="utf-8",
    )

    async def _run() -> None:
        stack = build_cockpit_stack(
            shifts_dir, host="127.0.0.1", port=0, poll_interval_s=0.1, sse_keepalive_s=0.1
        )
        host, port = await stack.start()
        try:
            for endpoint in ("/api/stream", "/api/events"):
                status, ctype, first_line = await asyncio.to_thread(
                    _probe_sse, host, port, endpoint
                )
                assert status == 200, f"{endpoint} returned {status}"
                assert ctype.startswith("text/event-stream")
                assert first_line.startswith((":", "event:", "data:", "id:"))
        finally:
            await stack.stop()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. fractalpus cockpit serve CLI
# ---------------------------------------------------------------------------


def test_cockpit_serve_rejects_non_loopback_host(tmp_path: Path) -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "cockpit",
            "serve",
            "--host",
            "0.0.0.0",
            "--port",
            "0",
            "--shifts-dir",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode != 0


def test_cockpit_serve_ephemeral_loopback_boot_and_shutdown(tmp_path: Path) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    ready_file = tmp_path / "ready.json"

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "cockpit",
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            "0",
            "--shifts-dir",
            str(shifts_dir),
            "--ready-file",
            str(ready_file),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        ready = _wait_for_file(ready_file, timeout_s=10.0)
        assert ready["host"] == "127.0.0.1"
        assert isinstance(ready["port"], int) and ready["port"] > 0

        status, _hdrs, body = _http_get("127.0.0.1", ready["port"], "/api/vitals")
        assert status == 200
        payload = json.loads(body.decode("utf-8"))
        assert isinstance(payload, dict)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


# ---------------------------------------------------------------------------
# 3. live_cockpit_qa.py
# ---------------------------------------------------------------------------


def test_extract_and_audit_cockpit_html() -> None:
    html = render_cockpit_html()
    elements = extract_cockpit_dom_elements(html)
    assert len(elements) > 0

    good_audit = audit_cockpit_html_sanity(html)
    assert good_audit["passed"] is True

    bad_unbalanced = "<!doctype html><html><body><script>new EventSource('/api/events');</body></html>"
    assert audit_cockpit_html_sanity(bad_unbalanced)["passed"] is False

    bad_external = (
        "<!doctype html><html><head><script src='https://evil.example.com/x.js'></script></head>"
        "<body><script>new EventSource('/api/events');</script></body></html>"
    )
    assert audit_cockpit_html_sanity(bad_external)["passed"] is False

    bad_missing_sse = "<!doctype html><html><body><script>console.log('hi');</script></body></html>"
    assert audit_cockpit_html_sanity(bad_missing_sse)["passed"] is False


def test_index_cockpit_elements_bm25f_and_latency_keys() -> None:
    html = render_cockpit_html()
    result = index_cockpit_elements(html)
    assert result["passed"] is True
    assert result["indexed_count"] > 0
    assert result["missing_queries"] == []

    latency = result["bm25f_query_latency_ms"]
    for key in ("median_ms", "p95_ms", "max_ms", "total_ms", "per_query_ms"):
        assert key in latency, f"Missing latency key: {key}"


def test_run_cul_router_benchmark() -> None:
    html = render_cockpit_html()
    res = live_cockpit_qa.run_cul_router_benchmark(html)
    assert res["tasks_scheduled"] >= 1
    assert res["tasks_succeeded"] >= 1
    assert res["local_tier_hit_rate"] == 1.0
    tier_dist = res["tier_distribution"]
    for tier in ("tier0", "tier1", "tier2", "tier3"):
        assert tier in tier_dist
    assert tier_dist["tier3"] == 0
    assert res["estimated_cost_usd"] == 0.0


def test_resolve_cul_cli_binary_env_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_fp = tmp_path / "cul_from_fp"
    bin_legacy = tmp_path / "cul_from_legacy"
    bin_fp.write_text("", encoding="utf-8")
    bin_legacy.write_text("", encoding="utf-8")

    monkeypatch.setenv("FRACTALPUS_CUL_BIN", str(bin_fp))
    monkeypatch.setenv("CUL_CLI_BIN", str(bin_legacy))
    resolved = live_cockpit_qa.resolve_cul_cli_binary()
    assert resolved is not None and resolved.resolve() == bin_fp.resolve()

    monkeypatch.delenv("FRACTALPUS_CUL_BIN", raising=False)
    resolved_legacy = live_cockpit_qa.resolve_cul_cli_binary()
    assert resolved_legacy is not None and resolved_legacy.resolve() == bin_legacy.resolve()


def test_probe_rust_dxgi_cul_headless_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRACTALPUS_CUL_BIN", raising=False)
    monkeypatch.delenv("CUL_CLI_BIN", raising=False)

    res_skip = live_cockpit_qa.probe_rust_dxgi_cul(skip_cul_bin=True)
    assert res_skip["available"] is False
    assert res_skip.get("reason")

    res_missing = live_cockpit_qa.probe_rust_dxgi_cul(cul_bin_path="nonexistent_cul_binary_w18c")
    assert res_missing["available"] is False
    assert res_missing.get("reason")


def test_probe_rust_dxgi_cul_mocked_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bin = tmp_path / "cul-cli"
    fake_bin.write_text("", encoding="utf-8")
    shot_path = tmp_path / "capture.png"
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 120
    shot_path.write_bytes(png_bytes)

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "status" in cmd:
            payload = {"backend": "dxgi", "windows": [{"hwnd": 42, "title": "Cockpit"}]}
        else:
            payload = {"ok": True, "path": str(shot_path), "width": 1280, "height": 720}
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout=json.dumps(payload), stderr=""
        )

    monkeypatch.setattr(subprocess, "run", _fake_run)
    res = live_cockpit_qa.probe_rust_dxgi_cul(
        cul_bin_path=fake_bin,
        hwnd="42",
        screenshot_path=shot_path,
    )
    assert res["available"] is True
    assert res["capture_bytes"] == len(png_bytes)


def test_probe_native_bridge_roundtrip() -> None:
    res = live_cockpit_qa.probe_native_bridge_roundtrip()
    assert res["is_dxgi"] is False
    assert res.get("passed", res.get("ok", True)) is True


def test_run_live_cockpit_qa_in_process_server(tmp_path: Path) -> None:
    async def _run() -> dict[str, Any]:
        event_bus = EventBus(tmp_path / "events.jsonl")
        state_index = StateIndex(tmp_path / "state.sqlite3")
        controls = ControlPlane(tmp_path / "controls", event_bus=event_bus, state_index=state_index)
        server = CockpitServer(
            event_bus, state_index, controls, host="127.0.0.1", port=0, sse_keepalive_s=0.1
        )
        await event_bus.start()
        host, port = await server.start()
        try:
            return await asyncio.to_thread(run_live_cockpit_qa, f"http://{host}:{port}")
        finally:
            await server.stop()
            await event_bus.stop()
            state_index.close()

    report = asyncio.run(_run())
    assert report["passed"] is True
    checks = report["checks"]
    assert checks["api_vitals"]["status"] == 200
    assert checks["api_lanes"]["status"] == 200
    assert checks["sse_stream"]["passed"] is True
    assert checks["security_bad_host"]["status"] == 403
    assert checks["security_bad_origin"]["status"] == 403
    assert checks["disposable_sandbox_probe"]["passed"] is True


def test_mint_and_verify_wave_tablets(tmp_path: Path, monkeypatch) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"privacy": {"airgap_mode": False}, "federated_tablets": {"export_enabled": True}}),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    res = mint_and_verify_wave_tablets(tmp_path)
    assert res["signed_bundles_verified"] >= 3
    assert res["all_verified"] is True
    for item in res.get("bundles", []):
        assert item.get("hygiene_violations", []) == []


def test_failed_qa_does_not_mint_pass_receipt(tmp_path: Path, monkeypatch) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"privacy": {"airgap_mode": False}, "federated_tablets": {"export_enabled": True}}),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    fail_dir = tmp_path / "fail_tabs"
    live_cockpit_qa.mint_and_verify_wave_tablets(fail_dir, qa_passed=False)
    eval_receipt = json.loads(
        (fail_dir / "w18_dogfood_singularity_loop.json").read_text(encoding="utf-8")
    )
    assert eval_receipt["payload"]["outcome"] == "fail"

    skipped_dir = tmp_path / "skipped"
    rc = live_cockpit_qa.main(
        [
            "--base-url",
            "http://evil.example.com",
            "--tablets-dir",
            str(skipped_dir),
            "--skip-cul-bin",
            "--json",
        ]
    )
    assert rc != 0
    assert (not skipped_dir.exists()) or list(skipped_dir.iterdir()) == []


def test_run_live_cockpit_qa_redacts_url_credentials(tmp_path: Path) -> None:
    res = run_live_cockpit_qa("http://user:pw@evil.example.com:9999/path?token=TEST_ONLY")
    assert res["passed"] is False
    serialized = json.dumps(res)
    for secret in ("TEST_ONLY", "pw", "user"):
        assert secret not in serialized

    receipt_path = tmp_path / "receipt.json"
    rc = live_cockpit_qa.main(
        [
            "--base-url",
            "http://user:pw@evil.example.com/?token=TEST_ONLY",
            "--skip-cul-bin",
            "--receipt-out",
            str(receipt_path),
        ]
    )
    assert rc != 0
    receipt_text = receipt_path.read_text(encoding="utf-8")
    for secret in ("TEST_ONLY", "pw", "user"):
        assert secret not in receipt_text
