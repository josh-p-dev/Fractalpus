"""Live OwnedBrowser tests for semantic CDP click-and-verify vertical slice."""

from __future__ import annotations

import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from fractalpus.cul.cdp_channel import (
    OwnedBrowser,
    find_chromium_executable,
    has_websockets,
)
from fractalpus.cul.hybrid_dispatch import cdp_semantic_click_and_verify

_TEST_HTML = b"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>CUL CDP Slice Test</title></head>
<body>
  <button id="btn-connected">Connect</button>
  <div id="status">idle</div>

  <button id="btn-noop">Noop</button>

  <section style="display:none">
    <button id="btn-hidden">Go</button>
  </section>

  <button class="dup">Duplicate</button>
  <button class="dup">Duplicate</button>

  <script>
    document.getElementById("btn-connected").addEventListener("click", () => {
      const s = document.getElementById("status");
      s.textContent = "connected";
      s.classList.add("active");
    });
  </script>
</body>
</html>
"""


class _FixtureServer:
    def __init__(self, html: bytes) -> None:
        self._html = html
        self.server: HTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.port: int = 0

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def url(self) -> str:
        return f"{self.origin}/"

    def __enter__(self) -> _FixtureServer:
        html = self._html

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        self.server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=2.0)


@pytest.mark.skipif(
    not find_chromium_executable() or not has_websockets(),
    reason="Chromium or websockets not available",
)
class TestCdpSemanticClickAndVerify:
    def _open_fixture(self) -> tuple[_FixtureServer, OwnedBrowser, str]:
        srv = _FixtureServer(_TEST_HTML)
        srv.__enter__()
        browser = OwnedBrowser(headless=True, startup_timeout=15.0)
        target = browser.new_target(srv.url)
        target_id = str(target["id"])
        time.sleep(0.3)
        return srv, browser, target_id

    def test_connected_button_clicks_and_verifies_state_change(self) -> None:
        srv, browser, target_id = self._open_fixture()
        try:
            res = cdp_semantic_click_and_verify(
                browser_ws_url=browser.browser_ws_url,
                target_id=target_id,
                origin=srv.origin,
                target="button:Connect",
                verify_selector="#status",
                expect_active_class="active",
                settle_timeout=3.0,
                owned_pids={browser.pid},
            )
        finally:
            browser.close()
            srv.__exit__(None, None, None)

        assert res["ok"] is True, res
        assert res["state_changed"] is True
        assert res["matched_count"] == 1
        assert res["focus_theft_events"] == 0
        if sys.platform == "win32":
            assert res["focus_theft_verified"] is True

    def test_disconnected_button_fails_closed(self) -> None:
        srv, browser, target_id = self._open_fixture()
        try:
            res = cdp_semantic_click_and_verify(
                browser_ws_url=browser.browser_ws_url,
                target_id=target_id,
                origin=srv.origin,
                target="button:Noop",
                verify_selector="#status",
                settle_timeout=0.5,
            )
        finally:
            browser.close()
            srv.__exit__(None, None, None)

        assert res["ok"] is False
        assert res["state_changed"] is False
        assert res["matched_count"] == 1

    def test_hidden_ancestor_button_fails_closed(self) -> None:
        srv, browser, target_id = self._open_fixture()
        try:
            res = cdp_semantic_click_and_verify(
                browser_ws_url=browser.browser_ws_url,
                target_id=target_id,
                origin=srv.origin,
                target="button:Go",
                settle_timeout=0.5,
            )
        finally:
            browser.close()
            srv.__exit__(None, None, None)

        assert res["ok"] is False
        assert "hidden" in str(res.get("error") or "").lower()

    def test_ambiguous_duplicate_buttons_fail_closed(self) -> None:
        srv, browser, target_id = self._open_fixture()
        try:
            res = cdp_semantic_click_and_verify(
                browser_ws_url=browser.browser_ws_url,
                target_id=target_id,
                origin=srv.origin,
                target="button:Duplicate",
                settle_timeout=0.5,
            )
        finally:
            browser.close()
            srv.__exit__(None, None, None)

        assert res["ok"] is False
        assert res["matched_count"] == 2
        assert "ambiguous" in str(res.get("error") or "").lower()

    def test_nonexistent_control_fails_closed(self) -> None:
        srv, browser, target_id = self._open_fixture()
        try:
            res = cdp_semantic_click_and_verify(
                browser_ws_url=browser.browser_ws_url,
                target_id=target_id,
                origin=srv.origin,
                target="button:DoesNotExist",
                settle_timeout=0.5,
            )
        finally:
            browser.close()
            srv.__exit__(None, None, None)

        assert res["ok"] is False
        assert res["matched_count"] == 0
        assert "not found" in str(res.get("error") or "").lower()

    def test_break_detect_repair_recover_drill(self) -> None:
        """Step 6: deliberate breakage -> FAIL -> repair -> PASS recovery."""
        broken_html = b"""<!doctype html>
<html><head><meta charset="utf-8"><title>Drill</title></head>
<body>
  <nav style="display:none"><button class="tab" data-tab="radar" type="button">Merge Radar</button></nav>
  <div id="tab-radar" class="tab-pane"></div>
</body></html>"""
        repaired_html = b"""<!doctype html>
<html><head><meta charset="utf-8"><title>Drill</title></head>
<body>
  <nav><button class="tab" data-tab="radar" type="button">Merge Radar</button></nav>
  <div id="tab-radar" class="tab-pane"></div>
  <script>
    document.querySelector('[data-tab="radar"]').addEventListener("click", () => {
      document.getElementById("tab-radar").classList.add("active");
    });
  </script>
</body></html>"""
        state = {"html": broken_html}

        class _DrillHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = state["html"]
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        srv = HTTPServer(("127.0.0.1", 0), _DrillHandler)
        port = int(srv.server_address[1])
        origin = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        browser = OwnedBrowser(headless=True, startup_timeout=15.0)
        try:
            # 1. Broken state -> FAIL
            t1 = browser.new_target(f"{origin}/")
            time.sleep(0.25)
            r_broken = cdp_semantic_click_and_verify(
                browser_ws_url=browser.browser_ws_url,
                target_id=str(t1["id"]),
                origin=origin,
                target="button:Merge Radar",
                verify_selector="#tab-radar",
                expect_active_class="active",
                settle_timeout=1.0,
                owned_pids={browser.pid},
            )
            assert r_broken["ok"] is False
            assert "hidden" in str(r_broken.get("error") or "").lower()

            # 2. Repaired state -> PASS
            state["html"] = repaired_html
            t2 = browser.new_target(f"{origin}/")
            time.sleep(0.25)
            r_fixed = cdp_semantic_click_and_verify(
                browser_ws_url=browser.browser_ws_url,
                target_id=str(t2["id"]),
                origin=origin,
                target="button:Merge Radar",
                verify_selector="#tab-radar",
                expect_active_class="active",
                settle_timeout=2.0,
                owned_pids={browser.pid},
            )
            assert r_fixed["ok"] is True, r_fixed
            assert r_fixed["state_changed"] is True
            assert r_fixed["focus_theft_events"] == 0
        finally:
            browser.close()
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=2.0)
