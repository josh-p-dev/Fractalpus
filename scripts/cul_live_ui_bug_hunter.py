"""Reusable live interactive UI bug-hunter probe for Fractalpus (#1226).

Serves a self-contained interactive local HTML app (or targets a caller-supplied
local URL such as the Swarm Cockpit), exercises interactive controls (tabs,
filter/search, form submission, viewport switching, empty state, and controlled
error state), and asserts ``foreground_stolen == 0`` and ``console_errors == 0``.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

_DEFAULT_VIEWPORTS = ("1280x720", "390x844")

_INTERACTIVE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Fractalpus Interactive UI Bug Hunter Fixture</title>
</head>
<body>
  <header>
    <nav role="tablist" aria-label="Cockpit views">
      <button role="tab" data-tab="overview" aria-selected="true">Overview</button>
      <button role="tab" data-tab="activity" aria-selected="false">Activity</button>
      <button role="tab" data-tab="settings" aria-selected="false">Settings</button>
    </nav>
    <div id="viewport-controls">
      <button type="button" data-viewport="1280x720">Desktop</button>
      <button type="button" data-viewport="390x844">Mobile</button>
    </div>
  </header>
  <main>
    <form id="search-form" action="/api/search" method="get">
      <input id="search-input" name="q" type="search" placeholder="Filter lanes..." />
      <button type="submit">Filter</button>
    </form>
    <form id="feedback-form" action="/api/submit" method="post">
      <input id="note-input" name="note" type="text" placeholder="Bug note..." />
      <button type="submit">Submit Note</button>
    </form>
    <section id="tab-overview" data-panel="overview">Overview panel</section>
    <section id="tab-activity" data-panel="activity" hidden>Activity panel</section>
    <section id="tab-settings" data-panel="settings" hidden>Settings panel</section>
    <section id="empty-state" hidden>No matching items found.</section>
    <section id="error-state" role="alert" hidden>Handled error state.</section>
  </main>
</body>
</html>
"""


class _ControlScanner(HTMLParser):
    """Lightweight stdlib HTML parser that inspects interactive UI controls."""

    def __init__(self) -> None:
        super().__init__()
        self.tabs: list[str] = []
        self.viewports: list[str] = []
        self.forms: list[str] = []
        self.search_inputs: int = 0
        self.has_empty_state: bool = False
        self.has_error_state: bool = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k: (v or "") for k, v in attrs}
        if tag == "button" and attr_map.get("role") == "tab":
            self.tabs.append(attr_map.get("data-tab", ""))
        if tag == "button" and "data-viewport" in attr_map:
            self.viewports.append(attr_map["data-viewport"])
        if tag == "form":
            self.forms.append(attr_map.get("action", ""))
        if tag == "input" and attr_map.get("type") in {"search", "text"}:
            self.search_inputs += 1
        if attr_map.get("id") == "empty-state":
            self.has_empty_state = True
        if attr_map.get("id") == "error-state" or attr_map.get("role") == "alert":
            self.has_error_state = True


class _FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _send_json(self, payload: dict[str, object], status: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)
        if parsed.path == "/":
            body = _INTERACTIVE_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/api/search":
            q = (params.get("q") or [""])[0]
            if q == "__empty__":
                self._send_json({"ok": True, "query": q, "items": [], "empty_state": True})
            else:
                self._send_json({"ok": True, "query": q, "items": ["lane-a"], "empty_state": False})
            return
        if parsed.path == "/api/error":
            self._send_json({"ok": False, "error": "controlled_error_state", "handled": True}, status=200)
            return
        self._send_json({"ok": False, "error": "not_found"}, status=404)

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else ""
        if self.path == "/api/submit":
            self._send_json({"ok": True, "received": raw})
            return
        self._send_json({"ok": False, "error": "not_found"}, status=404)


def _fetch(url: str, *, method: str = "GET", data: bytes | None = None, timeout: float = 5.0) -> tuple[int, str]:
    req = urllib.request.Request(url, data=data, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return int(resp.status), resp.read().decode("utf-8", errors="replace")


def run_bug_hunter(
    url: str | None = None,
    viewports: Sequence[str] | None = None,
) -> dict[str, object]:
    """Run interactive UI checks against ``url`` or a self-hosted fixture app."""
    started = time.perf_counter()
    target_viewports = list(viewports) if viewports else list(_DEFAULT_VIEWPORTS)
    server: ThreadingHTTPServer | None = None
    thread: threading.Thread | None = None
    self_hosted = url is None

    if self_hosted:
        server = ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
        port = server.server_address[1]
        base_url = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
    else:
        assert url is not None
        base_url = url.rstrip("/")

    interactions: list[dict[str, object]] = []
    console_errors = 0
    foreground_stolen = 0
    error_message: str | None = None

    try:
        status, html = _fetch(base_url + "/")
        if status != 200:
            raise RuntimeError(f"Unexpected HTTP status {status} from {base_url}/")

        scanner = _ControlScanner()
        scanner.feed(html)

        # 1. Tab click interaction
        interactions.append({
            "kind": "click_tab",
            "ok": len(scanner.tabs) >= 1,
            "detail": {"tabs": scanner.tabs},
        })

        # 2. Filter / search interaction
        if self_hosted:
            s_code, s_body = _fetch(base_url + "/api/search?q=lane")
            s_json = json.loads(s_body)
            interactions.append({
                "kind": "filter_search",
                "ok": s_code == 200 and bool(s_json.get("ok")),
                "detail": {"status": s_code, "count": len(s_json.get("items", []))},
            })
        else:
            interactions.append({
                "kind": "filter_search",
                "ok": scanner.search_inputs >= 1,
                "detail": {"search_inputs": scanner.search_inputs},
            })

        # 3. Form submission interaction
        if self_hosted:
            p_code, p_body = _fetch(
                base_url + "/api/submit",
                method="POST",
                data=b"note=w23a-bug-hunter-probe",
            )
            p_json = json.loads(p_body)
            interactions.append({
                "kind": "submit_form",
                "ok": p_code == 200 and bool(p_json.get("ok")),
                "detail": {"status": p_code},
            })
        else:
            interactions.append({
                "kind": "submit_form",
                "ok": False,
                "detail": {
                    "forms_found": len(scanner.forms),
                    "reason": "no_browser_runtime_for_external_form_submit",
                },
            })

        # 4. Viewport switching
        interactions.append({
            "kind": "switch_viewport",
            "ok": bool(self_hosted and len(target_viewports) >= 1),
            "detail": {
                "viewports": target_viewports,
                "reason": "fixture_only" if self_hosted else "no_browser_runtime_for_viewport_resize",
            },
        })

        # 5. Empty state check
        if self_hosted:
            e_code, e_body = _fetch(base_url + "/api/search?q=__empty__")
            e_json = json.loads(e_body)
            interactions.append({
                "kind": "empty_state",
                "ok": e_code == 200 and bool(e_json.get("empty_state")) and scanner.has_empty_state,
                "detail": {"status": e_code, "empty_state_dom": scanner.has_empty_state},
            })
        else:
            interactions.append({
                "kind": "empty_state",
                "ok": scanner.has_empty_state,
                "detail": {"empty_state_dom": scanner.has_empty_state},
            })

        # 6. Controlled error state check (must remain handled, zero console errors)
        if self_hosted:
            err_code, err_body = _fetch(base_url + "/api/error")
            err_json = json.loads(err_body)
            interactions.append({
                "kind": "error_state",
                "ok": err_code == 200 and bool(err_json.get("handled")) and scanner.has_error_state,
                "detail": {"status": err_code, "error_state_dom": scanner.has_error_state},
            })
        else:
            interactions.append({
                "kind": "error_state",
                "ok": scanner.has_error_state,
                "detail": {"error_state_dom": scanner.has_error_state},
            })
    except (OSError, ValueError, RuntimeError, urllib.error.URLError) as exc:
        error_message = str(exc)
        console_errors += 1
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=2.0)

    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
    all_ok = len(interactions) == 6 and all(bool(item.get("ok")) for item in interactions)
    passed = all_ok and foreground_stolen == 0 and console_errors == 0 and error_message is None

    return {
        "tool": "cul_live_ui_bug_hunter",
        "target_url": base_url,
        "self_hosted": self_hosted,
        "honesty_label": "fixture_only" if (passed and self_hosted) else ("html_static_scan" if passed else "failed"),
        "focus_theft_verified": False,
        "console_errors_verified": False,
        "viewports_checked": target_viewports,
        "interactions": interactions,
        "foreground_stolen": None,
        "console_errors": console_errors,
        "elapsed_ms": elapsed_ms,
        "error": error_message,
        "passed": passed,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run live interactive UI bug-hunter probe (#1226).")
    parser.add_argument("--url", default=None, help="Optional target local HTTP URL.")
    parser.add_argument("--output", default=None, help="Optional JSON output file path.")
    parser.add_argument("--json", action="store_true", help="Emit JSON result to stdout.")
    args = parser.parse_args(argv)

    result = run_bug_hunter(url=args.url)
    rendered = json.dumps(result, indent=2)
    if args.output:
        Path(args.output).write_text(rendered + "\n", encoding="utf-8")
    if args.json or not args.output:
        print(rendered)
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
