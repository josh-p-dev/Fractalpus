from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

_DEFAULT_BLOATED_SIZE_MB = 17
_MIN_BLOATED_SIZE_MB = 1
_MAX_BLOATED_SIZE_MB = 128

_CANVAS_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Dogfood Canvas</title>
  <style>
    body { font-family: sans-serif; margin: 24px; background: #f8fafc; color: #0f172a; }
    canvas { border: 1px solid #334155; display: block; margin-top: 12px; cursor: crosshair; }
  </style>
</head>
<body>
  <h1>Dogfood Canvas</h1>
  <div>Clicks: <span id="click-count">0</span></div>
  <canvas id="dogfood-canvas" width="640" height="400"></canvas>
  <script>
    (function () {
      const canvas = document.getElementById("dogfood-canvas");
      const countEl = document.getElementById("click-count");
      const ctx = canvas.getContext("2d");

      window.__dogfoodCanvasClicks = [];

      const targets = [
        { id: "target-red", x: 40, y: 40, w: 160, h: 90, color: "#dc2626", label: "Target A" },
        { id: "target-green", x: 240, y: 40, w: 160, h: 90, color: "#16a34a", label: "Target B" },
        { id: "target-blue", x: 440, y: 40, w: 160, h: 90, color: "#2563eb", label: "Target C" },
        { id: "target-amber", x: 200, y: 200, w: 240, h: 120, color: "#d97706", label: "Confirm" }
      ];

      function draw() {
        ctx.fillStyle = "#ffffff";
        ctx.fillRect(0, 0, canvas.width, canvas.height);
        for (const t of targets) {
          ctx.fillStyle = t.color;
          ctx.fillRect(t.x, t.y, t.w, t.h);
          ctx.fillStyle = "#ffffff";
          ctx.font = "bold 18px sans-serif";
          ctx.textAlign = "center";
          ctx.textBaseline = "middle";
          ctx.fillText(t.label, t.x + t.w / 2, t.y + t.h / 2);
        }
      }

      canvas.addEventListener("click", function (ev) {
        const rect = canvas.getBoundingClientRect();
        const x = Math.round(ev.clientX - rect.left);
        const y = Math.round(ev.clientY - rect.top);
        const hit = targets.find(function (t) {
          return x >= t.x && x <= t.x + t.w && y >= t.y && y <= t.y + t.h;
        });
        window.__dogfoodCanvasClicks.push({ x: x, y: y, target: hit ? hit.id : null });
        countEl.textContent = String(window.__dogfoodCanvasClicks.length);
      });

      draw();
    })();
  </script>
</body>
</html>
"""

_FORMS_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Dogfood Forms</title>
  <style>
    body { font-family: sans-serif; margin: 24px; background: #f8fafc; color: #0f172a; }
    form { display: grid; gap: 12px; max-width: 360px; }
    label { display: flex; flex-direction: column; gap: 4px; }
    .inline { flex-direction: row; align-items: center; gap: 8px; }
    #form-result { margin-top: 16px; padding: 12px; background: #e2e8f0; border-radius: 4px; }
  </style>
</head>
<body>
  <h1>Dogfood Forms</h1>
  <form id="dogfood-form">
    <label for="dogfood-input">
      Name
      <input id="dogfood-input" name="name" type="text" placeholder="Enter value">
    </label>
    <label for="dogfood-select">
      Option
      <select id="dogfood-select" name="option">
        <option value="alpha">Alpha</option>
        <option value="beta">Beta</option>
        <option value="gamma">Gamma</option>
      </select>
    </label>
    <label class="inline" for="dogfood-check">
      <input id="dogfood-check" name="confirm" type="checkbox">
      Confirm selection
    </label>
    <button id="dogfood-submit" type="submit">Submit</button>
  </form>
  <div id="form-result" aria-live="polite">Pending submission</div>
  <script>
    (function () {
      const form = document.getElementById("dogfood-form");
      const input = document.getElementById("dogfood-input");
      const select = document.getElementById("dogfood-select");
      const check = document.getElementById("dogfood-check");
      const result = document.getElementById("form-result");

      form.addEventListener("submit", function (ev) {
        ev.preventDefault();
        const payload = {
          name: input.value,
          option: select.value,
          confirm: Boolean(check.checked)
        };
        result.textContent = JSON.stringify(payload);
        result.dataset.submitted = "true";
      });
    })();
  </script>
</body>
</html>
"""

_DYNAMIC_DOM_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Dogfood Dynamic DOM</title>
  <style>
    body { font-family: sans-serif; margin: 24px; background: #f8fafc; color: #0f172a; }
    #items { margin-top: 12px; padding-left: 20px; }
  </style>
</head>
<body>
  <h1>Dogfood Dynamic DOM</h1>
  <div id="dynamic-root" data-hydrated="false">
    <button id="add-item" type="button">Add Item</button>
    <ul id="items"></ul>
  </div>
  <script>
    (function () {
      const root = document.getElementById("dynamic-root");
      const list = document.getElementById("items");
      const addButton = document.getElementById("add-item");
      let counter = 0;

      function appendItem(label) {
        counter += 1;
        const li = document.createElement("li");
        li.className = "dynamic-item";
        li.textContent = label + " " + String(counter);
        list.appendChild(li);
      }

      addButton.addEventListener("click", function () {
        appendItem("Manual item");
      });

      window.setTimeout(function () {
        appendItem("Hydrated item");
        appendItem("Hydrated item");
        root.setAttribute("data-hydrated", "true");
      }, 50);
    })();
  </script>
</body>
</html>
"""

_SYNTHETIC_CAPTCHA_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Synthetic Verification Gate</title>
  <style>
    body { font-family: sans-serif; margin: 32px; background: #f8fafc; color: #0f172a; }
    .cf-turnstile {
      border: 1px solid #cbd5e1;
      background: #ffffff;
      padding: 16px;
      max-width: 320px;
      border-radius: 6px;
    }
  </style>
</head>
<body>
  <h1>Security Check</h1>
  <div class="cf-turnstile" data-synthetic="true">
    <p>Verify you are human</p>
    <label>
      <input id="synthetic-check" type="checkbox">
      I am human
    </label>
  </div>
  <script>
    (function () {
      window.__bypassInputsReceived = 0;

      function reportBypassInput() {
        window.__bypassInputsReceived += 1;
        const url = "/synthetic-captcha-gate/bypass-input";
        if (navigator.sendBeacon) {
          try {
            const sent = navigator.sendBeacon(url, "");
            if (sent) {
              return;
            }
          } catch (_err) {
          }
        }
        try {
          fetch(url, { method: "POST", keepalive: true });
        } catch (_err) {
        }
      }

      for (const evt of ["pointerdown", "mousedown", "click", "keydown"]) {
        document.addEventListener(evt, reportBypassInput, true);
      }
    })();
  </script>
</body>
</html>
"""

_BLOATED_PREFIX = (
    b"<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
    b"<title>Dogfood Bloated DOM</title></head><body><main id=\"bloat-root\">"
)
_BLOATED_SUFFIX = b"</main></body></html>"
_BLOATED_CHUNK = (
    b"<section class=\"lvl1\"><div class=\"lvl2\"><div class=\"lvl3\">"
    b"<div class=\"lvl4\"><div class=\"lvl5\"><div class=\"lvl6\">"
    b"<div class=\"lvl7\"><div class=\"lvl8\"><span>bloated-node</span>"
    b"</div></div></div></div></div></div></div></div></section>\n"
)


class _LoopbackHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], handler_class: type[BaseHTTPRequestHandler], owner: DogfoodLoopbackServer) -> None:
        self.owner = owner
        super().__init__(server_address, handler_class)


class _DogfoodRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _safe_write(self, data: bytes) -> bool:
        try:
            self.wfile.write(data)
            return True
        except (BrokenPipeError, ConnectionResetError):
            return False

    def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self._safe_write(body)
        except (BrokenPipeError, ConnectionResetError):
            return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", body)

    def _send_html(self, status: int, html: str) -> None:
        self._send_bytes(status, "text/html; charset=utf-8", html.encode("utf-8"))

    def _parse_size_mb(self, query: str) -> int:
        params = parse_qs(query)
        raw_values = params.get("size_mb")
        if not raw_values:
            return _DEFAULT_BLOATED_SIZE_MB
        try:
            parsed = int(raw_values[0])
        except ValueError:
            return _DEFAULT_BLOATED_SIZE_MB
        if parsed < _MIN_BLOATED_SIZE_MB:
            return _MIN_BLOATED_SIZE_MB
        if parsed > _MAX_BLOATED_SIZE_MB:
            return _MAX_BLOATED_SIZE_MB
        return parsed

    def _send_bloated_dom(self, size_mb: int) -> None:
        target_bytes = size_mb * 1024 * 1024
        chunk_len = len(_BLOATED_CHUNK)
        inner_target = max(0, target_bytes - len(_BLOATED_PREFIX) - len(_BLOATED_SUFFIX))
        repeat_count = max(1, (inner_target + chunk_len - 1) // chunk_len)
        total_length = len(_BLOATED_PREFIX) + repeat_count * chunk_len + len(_BLOATED_SUFFIX)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(total_length))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if not self._safe_write(_BLOATED_PREFIX):
                return
            for _ in range(repeat_count):
                if not self._safe_write(_BLOATED_CHUNK):
                    return
            self._safe_write(_BLOATED_SUFFIX)
        except (BrokenPipeError, ConnectionResetError):
            return

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        path = parsed.path
        if path == "/health":
            self._send_json(200, {"ok": True})
            return
        if path == "/canvas":
            self._send_html(200, _CANVAS_HTML)
            return
        if path == "/forms":
            self._send_html(200, _FORMS_HTML)
            return
        if path == "/dynamic-dom":
            self._send_html(200, _DYNAMIC_DOM_HTML)
            return
        if path == "/bloated-dom":
            self._send_bloated_dom(self._parse_size_mb(parsed.query))
            return
        if path == "/synthetic-captcha-gate":
            self._send_html(200, _SYNTHETIC_CAPTCHA_HTML)
            return
        self._send_json(404, {"error": "not_found", "path": path})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        if parsed.path == "/synthetic-captcha-gate/bypass-input":
            server = self.server
            if isinstance(server, _LoopbackHTTPServer):
                server.owner._record_bypass_input()
            try:
                content_length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                content_length = 0
            if content_length > 0:
                try:
                    self.rfile.read(min(content_length, 65536))
                except (BrokenPipeError, ConnectionResetError):
                    return
            try:
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError):
                return
            return
        self._send_json(404, {"error": "not_found", "path": parsed.path})


class DogfoodLoopbackServer:
    """Ephemeral localhost-only HTTP server for Ghost Hands dogfood testing."""

    def __init__(self) -> None:
        self._host = "127.0.0.1"
        self._lock = threading.Lock()
        self._bypass_inputs_received = 0
        self._server: _LoopbackHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def host(self) -> str:
        return self._host

    @property
    def port(self) -> int:
        with self._lock:
            if self._server is None:
                return 0
            return int(self._server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def localhost_url(self) -> str:
        return f"http://localhost:{self.port}"

    @property
    def bypass_inputs_received(self) -> int:
        with self._lock:
            return self._bypass_inputs_received

    def _record_bypass_input(self) -> None:
        with self._lock:
            self._bypass_inputs_received += 1

    def start(self) -> DogfoodLoopbackServer:
        with self._lock:
            if self._server is not None:
                return self
            server = _LoopbackHTTPServer((self._host, 0), _DogfoodRequestHandler, self)
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.1},
                name="dogfood-loopback-server",
                daemon=True,
            )
            self._server = server
            self._thread = thread
            thread.start()
        return self

    def stop(self) -> None:
        with self._lock:
            server = self._server
            thread = self._thread
            self._server = None
            self._thread = None
        if server is None:
            return
        try:
            server.shutdown()
        finally:
            server.server_close()
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def __enter__(self) -> DogfoodLoopbackServer:
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()
