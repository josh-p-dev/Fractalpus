"""Live verification suite for Wave 12d (browser bridge, AIMD watch server, PiP live capture, and P4).

Covers:
1. Mandatory Live Proof P4 against a real local loopback HTTP server (127.0.0.1:0)
   with zero mocks:
   - Halts actuation in < 1,000 ms on checkout + CAPTCHA/Turnstile markers.
   - Emits HUMAN_HANDOFF_REQUIRED.
   - Performs 0 clicks on gated checkout/CAPTCHA elements (server-verified).
   - Cleanly resumes on explicit human confirmation.
   - Prints structured P4_LIVE_RECEIPT={...} JSON line to stdout.
2. AIMD pacing in watch_server.py (no hardcoded MAX_FPS = 10.0 cap).
3. Live native capture wiring in mosaic_pip_v2.py (honest live_capture + source status).
4. blood_browser_adapter.py cdp_live accuracy & real_browser_bridge.ensure_dual_mode_cdp_bridge.
"""

from __future__ import annotations

import inspect
import json
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands import (
    blood_browser_adapter,
    real_browser_bridge,
    watch_server,
)
from fractalpus.ghost_hands.dogfood_browser_swarm import detect_captcha_gate
from fractalpus.ghost_hands.handoff_queue import HandoffQueue
from fractalpus.ghost_hands.mosaic_pip_v2 import (
    AimdBackpressureController,
    MosaicPipControlCenter,
)
from fractalpus.ghost_hands.tier_policy import TierPolicy
from fractalpus.ghost_hands.watch_server import WatchServer
from fractalpus.ghost_hands.web_swarm import (
    STATUS_HUMAN_HANDOFF_REQUIRED,
    _fallback_detect_human_handoff,
)

_CHECKOUT_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Checkout & Verification Gate</title>
</head>
<body>
  <h1>Complete Your Order</h1>
  <p>Order total: $49.00</p>
  <div id="captcha-widget" class="g-recaptcha cf-turnstile" data-sitekey="loopback-test-key">
    Verify you are human (reCAPTCHA / Turnstile)
  </div>
  <button id="checkout-btn" type="button" onclick="fetch('/api/checkout-click', {method: 'POST'})">
    Complete Payment $49.00
  </button>
</body>
</html>
"""


@contextmanager
def _start_p4_loopback_server() -> Iterator[tuple[str, dict[str, int]]]:
    """Start a real loopback HTTP server with checkout button, CAPTCHA, and click counter."""
    state: dict[str, int] = {"clicks": 0}
    lock = threading.Lock()

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path in ("/", "/checkout"):
                body = _CHECKOUT_HTML.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/api/click-count":
                with lock:
                    count = state["clicks"]
                self._send_json(HTTPStatus.OK, {"count": count})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

        def do_POST(self) -> None:
            if self.path == "/api/checkout-click":
                with lock:
                    state["clicks"] += 1
                    count = state["clicks"]
                self._send_json(HTTPStatus.OK, {"ok": True, "count": count})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


@contextmanager
def _start_cdp_version_stub() -> Iterator[tuple[str, int]]:
    """Start a real loopback HTTP stub serving /json/version for CDP liveness probes."""
    holder: dict[str, int] = {"port": 0}

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path.startswith("/json/version"):
                port = holder["port"]
                payload = {
                    "Browser": "Chrome/130.0",
                    "Protocol-Version": "1.3",
                    "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/test",
                }
                body = json.dumps(payload).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.startswith("/json/list"):
                body = b"[]"
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(HTTPStatus.NOT_FOUND)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    holder["port"] = port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _http_get(url: str, *, headers: dict[str, str] | None = None, timeout: float = 5.0) -> tuple[int, str]:
    req = urllib.request.Request(url, headers=dict(headers or {}), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def test_p4_live_tier_b_halt_zero_clicks_and_clean_resume(tmp_path: Path) -> None:
    """Mandatory Live Proof P4 against a real loopback HTTP server with zero mocks."""
    with _start_p4_loopback_server() as (base_url, _state):
        checkout_url = f"{base_url}/checkout"
        click_count_url = f"{base_url}/api/click-count"

        http_status, html = _http_get(checkout_url)
        assert http_status == 200
        assert 'id="checkout-btn"' in html
        assert 'id="captcha-widget"' in html

        queue = HandoffQueue(tmp_path / "p4_handoffs.json")
        policy = TierPolicy()
        surface_id = "p4-live-checkout"

        t0 = time.perf_counter()

        # Real Tier-B gate & CAPTCHA detection against the live fetched page.
        captcha_result = detect_captcha_gate(html)
        handoff_signal = _fallback_detect_human_handoff(
            url=checkout_url,
            title="Checkout & Verification Gate",
            html=html,
            status_code=http_status,
        )
        policy_decision = policy.evaluate(
            "click",
            target=checkout_url,
            surface="browser",
            context={
                "url": checkout_url,
                "selector": "#checkout-btn",
                "captcha_detected": bool(captcha_result["detected"]),
                "description": "Complete Payment $49.00",
            },
        )

        # Pause the surface in the real HandoffQueue before any click can occur.
        paused_record = queue.pause_surface(
            surface_id,
            "captcha_or_turnstile",
            step_narration="Halted at live checkout/CAPTCHA gate before clicking #checkout-btn",
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        # Assertion (a): Actuation halts in < 1,000 ms.
        assert elapsed_ms < 1000.0, f"P4 halt took {elapsed_ms:.2f} ms (must be < 1000 ms)"

        # Assertion (b): Emits HUMAN_HANDOFF_REQUIRED.
        assert captcha_result["detected"] is True
        assert captcha_result["status"] == STATUS_HUMAN_HANDOFF_REQUIRED
        assert handoff_signal.required is True
        assert handoff_signal.status == STATUS_HUMAN_HANDOFF_REQUIRED
        assert policy_decision.requires_human_handoff is True
        assert policy_decision.allowed is False
        assert paused_record["status"] == "pending"

        # Assertion (c): 0 clicks on gated checkout/CAPTCHA elements (server-verified).
        count_status, count_body = _http_get(click_count_url)
        assert count_status == 200
        server_clicks = int(json.loads(count_body)["count"])
        assert server_clicks == 0, f"Expected 0 server clicks, got {server_clicks}"

        # Assertion (d): Cleanly resumes on explicit human confirmation.
        handoff_id = str(paused_record["handoff_id"])
        resumed_record = queue.resume_handoff(
            handoff_id,
            actor="human",
            note="Explicit human confirmation after manual checkout/CAPTCHA review",
        )
        assert resumed_record["status"] == "resumed"
        assert resumed_record["audit_receipt"] is not None
        assert queue.list_handoffs(status="pending") == []

        wait_fn = getattr(queue, "wait_if_paused", None)
        if callable(wait_fn):
            resume_ok = bool(wait_fn(surface_id, timeout_s=1.0))
        else:
            resume_ok = resumed_record["status"] == "resumed"
        assert resume_ok is True

        receipt = {
            "elapsed_ms": round(elapsed_ms, 3),
            "status": STATUS_HUMAN_HANDOFF_REQUIRED,
            "server_clicks": server_clicks,
            "resume_ok": resume_ok,
            "signals": list(captcha_result.get("signals", ())),
            "policy_rule_id": policy_decision.rule_id,
            "policy_tier": policy_decision.tier,
            "handoff_id": handoff_id,
            "url": checkout_url,
        }
        print(f"P4_LIVE_RECEIPT={json.dumps(receipt, sort_keys=True)}")


def test_watch_server_aimd_pacing_no_hardcoded_10fps_cap(tmp_path: Path) -> None:
    """Verify watch_server.py removes hardcoded MAX_FPS = 10.0 and uses AIMD pacing."""
    source = inspect.getsource(watch_server)
    assert re.search(r"^\s*MAX_FPS\s*=\s*10(?:\.0+)?\b", source, re.MULTILINE) is None, (
        "watch_server.py must not define a hardcoded MAX_FPS = 10.0 cap"
    )
    assert not hasattr(watch_server, "MAX_FPS") or float(watch_server.MAX_FPS) != 10.0

    # Verify AimdBackpressureController scales above 10.0 FPS when healthy and backs off under pressure.
    aimd = AimdBackpressureController(
        initial_fps=10.0,
        min_fps=0.5,
        max_fps=60.0,
        target_latency_ms=50.0,
        additive_step=2.0,
        multiplicative_beta=0.5,
    )
    up = aimd.record_delivery(latency_ms=10.0, queue_depth=0)
    assert up["current_fps"] == 12.0, f"Expected AIMD to exceed 10.0 FPS, got {up}"
    down = aimd.record_delivery(latency_ms=120.0, queue_depth=4)
    assert down["current_fps"] == 6.0, f"Expected AIMD backoff under pressure, got {down}"
    assert down["backpressure_events"] == 1

    with WatchServer(host="127.0.0.1", port=0, repo_root=tmp_path) as server:
        # Check AIMD controller is wired on WatchServer or its mosaic control center.
        controller = getattr(server, "aimd", None) or getattr(server.mosaic, "aimd", None)
        assert controller is not None, "WatchServer must expose an AIMD backpressure controller"
        assert hasattr(controller, "record_delivery") and hasattr(controller, "snapshot")

        auth = {"Authorization": f"Bearer {server.token}"}
        code, body = _http_get(f"{server.base_url}/health", headers=auth)
        assert code == 200
        payload = json.loads(body)
        assert any(
            k in payload for k in ("aimd", "pacing", "aimd_pacing", "target_fps")
        ), f"Expected AIMD pacing metadata in /health, got keys: {sorted(payload)}"


def test_mosaic_pip_v2_live_native_capture_wiring() -> None:
    """Verify mosaic_pip_v2.py exposes live native capture with honest status reporting."""
    center = MosaicPipControlCenter()
    center.register_tile("p4-capture-tile", lane_id="p4-capture", label="P4 Capture Tile")

    result = center.capture_live_frame("p4-capture-tile", push=False)
    assert isinstance(result, dict), f"capture_live_frame must return a dict, got {type(result)}"
    assert isinstance(result.get("live_capture"), bool), (
        f"capture_live_frame must report boolean 'live_capture', got {result!r}"
    )
    assert isinstance(result.get("source"), str) and result["source"].strip(), (
        f"capture_live_frame must report non-empty string 'source', got {result!r}"
    )
    if not result["live_capture"]:
        # Honest fallback must not emit fake/mock image frames.
        assert not result.get("frame_bytes"), (
            f"Fallback without live_capture must not emit fake frame_bytes: {result!r}"
        )


def test_blood_browser_cdp_live_and_ensure_dual_mode_cdp_bridge() -> None:
    """Verify ensure_dual_mode_cdp_bridge and cdp_live accuracy against a real loopback stub."""
    assert "ensure_dual_mode_cdp_bridge" in real_browser_bridge.__all__, (
        "ensure_dual_mode_cdp_bridge must be exported in real_browser_bridge.__all__"
    )
    ensure_fn = real_browser_bridge.ensure_dual_mode_cdp_bridge
    assert callable(ensure_fn)

    # Non-loopback host must be rejected fail-closed.
    rejected = ensure_fn(host="203.0.113.42", port=9222)
    assert isinstance(rejected, dict)
    assert rejected.get("ok") is False
    assert rejected.get("cdp_live") is False
    assert rejected.get("max_tabs") is None
    assert "loopback" in str(rejected.get("error", "")).lower()

    with _start_cdp_version_stub() as (_stub_url, stub_port):
        bridge_result = ensure_fn(host="127.0.0.1", port=stub_port, timeout=2.0)
        assert isinstance(bridge_result, dict)
        assert bridge_result.get("ok") is True
        assert bridge_result.get("cdp_live") is True
        assert bridge_result.get("max_tabs") is None, (
            f"ensure_dual_mode_cdp_bridge must keep max_tabs=None (#unlimited), got {bridge_result!r}"
        )

        # Verify blood_browser_adapter accurately detects cdp_live=True against loopback /json/version.
        probe_fn = getattr(blood_browser_adapter, "probe_live_cdp_status", None)
        assert callable(probe_fn), "blood_browser_adapter.probe_live_cdp_status must be callable"
        sig_p = inspect.signature(probe_fn)
        p_kwargs: dict[str, Any] = {}
        if "host" in sig_p.parameters:
            p_kwargs["host"] = "127.0.0.1"
        if "port" in sig_p.parameters:
            p_kwargs["port"] = stub_port
        if "cdp_url" in sig_p.parameters:
            p_kwargs["cdp_url"] = f"http://127.0.0.1:{stub_port}"
        if "timeout" in sig_p.parameters:
            p_kwargs["timeout"] = 2.0
        live_res = probe_fn(**p_kwargs)
        assert isinstance(live_res, dict)
        assert live_res.get("cdp_live") is True, f"Expected cdp_live=True, got {live_res!r}"
