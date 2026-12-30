"""Deterministic benchmark scenarios and multi-app fixture server for Ghost Hands Crucible."""

from __future__ import annotations

import ctypes
import json
import os
import re
import signal
import subprocess
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from html import escape as html_escape
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

STILL_ACTIVE = 259
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_TERMINATE = 0x0001


@dataclass(frozen=True)
class FocusSnapshot:
    """Non-intrusive snapshot of the active foreground window."""

    platform: str
    supported: bool
    handle: int | None
    title: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "supported": self.supported,
            "handle": self.handle,
            "title": self.title,
        }


@dataclass
class StepExecutionResult:
    """Recorded execution metrics and focus state for a single scenario step."""

    step_id: str
    description: str
    passed: bool
    grounding_latency_ms: float
    action_latency_ms: float
    step_latency_ms: float
    focus_before: FocusSnapshot
    focus_after: FocusSnapshot
    focus_stolen: bool
    error: str | None = None
    capture_payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "description": self.description,
            "passed": self.passed,
            "grounding_latency_ms": self.grounding_latency_ms,
            "action_latency_ms": self.action_latency_ms,
            "step_latency_ms": self.step_latency_ms,
            "focus_before": self.focus_before.to_dict(),
            "focus_after": self.focus_after.to_dict(),
            "focus_stolen": self.focus_stolen,
            "error": self.error,
            "capture_payload": dict(self.capture_payload),
        }


@dataclass
class ScenarioContext:
    """Mutable runtime context passed across steps of a scenario."""

    base_url: str
    temp_dir: Path
    state: dict[str, Any] = field(default_factory=dict)
    tracked_pids: list[int] = field(default_factory=list)

    def register_pid(self, pid: int) -> None:
        numeric_pid = int(pid)
        if numeric_pid > 0 and numeric_pid not in self.tracked_pids:
            self.tracked_pids.append(numeric_pid)


@dataclass(frozen=True)
class ScenarioStep:
    """A single grounded action step within a benchmark scenario."""

    step_id: str
    description: str
    ground: Callable[[ScenarioContext], dict[str, Any]]
    act: Callable[[ScenarioContext, dict[str, Any]], dict[str, Any]]


@dataclass(frozen=True)
class ScenarioSpec:
    """Specification of a registered Ghost Hands benchmark scenario."""

    scenario_id: str
    description: str
    app_surface: str
    steps: tuple[ScenarioStep, ...]


def capture_focus_snapshot() -> FocusSnapshot:
    """Capture the current foreground window without stealing focus."""
    if sys.platform == "win32":
        try:
            user32 = ctypes.windll.user32
            hwnd = int(user32.GetForegroundWindow())
            title = ""
            if hwnd:
                length = int(user32.GetWindowTextLengthW(hwnd))
                if length > 0:
                    buf = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, buf, length + 1)
                    title = buf.value
            return FocusSnapshot(
                platform=sys.platform,
                supported=True,
                handle=hwnd,
                title=title,
            )
        except Exception:  # noqa: BLE001
            return FocusSnapshot(
                platform=sys.platform,
                supported=False,
                handle=None,
                title="",
            )
    return FocusSnapshot(
        platform=sys.platform,
        supported=False,
        handle=None,
        title="",
    )


def is_pid_alive(pid: int) -> bool:
    """Return True if the exact OS process with the given numeric PID is alive."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            if not ok:
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def terminate_pid(pid: int) -> None:
    """Terminate only the exact numeric PID. Never touches unrelated processes."""
    if not isinstance(pid, int) or pid <= 0:
        return
    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
        if not handle:
            return
        try:
            kernel32.TerminateProcess(handle, 1)
        finally:
            kernel32.CloseHandle(handle)
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return


class _FormActionParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.form_action: str | None = None
        self.form_method: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "form" and self.form_action is None:
            attr_map = {k.lower(): (v or "") for k, v in attrs}
            self.form_action = attr_map.get("action") or None
            self.form_method = attr_map.get("method") or None


def _http_request(
    url: str,
    *,
    method: str = "GET",
    json_body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> tuple[int, str, str]:
    req_headers = dict(headers or {})
    data: bytes | None = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
        req_headers.setdefault("Accept", "application/json")
    req = Request(url, data=data, headers=req_headers, method=method)
    with urlopen(req, timeout=timeout) as resp:
        status = int(resp.status)
        content_type = str(resp.headers.get("Content-Type", ""))
        body = resp.read().decode("utf-8")
        return status, content_type, body


class _FixtureStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._workspace_seq = 0
        self._notes_seq = 0
        self._workspace_items: dict[str, dict[str, Any]] = {}
        self._notes: dict[str, dict[str, Any]] = {}

    def create_workspace_item(self, title: str) -> dict[str, Any]:
        with self._lock:
            self._workspace_seq += 1
            item_id = f"item-{self._workspace_seq}"
            record = {
                "id": item_id,
                "title": title,
                "status": "open",
            }
            self._workspace_items[item_id] = record
            return dict(record)

    def list_workspace_items(self, status: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            items = [dict(v) for v in self._workspace_items.values()]
        if status:
            items = [item for item in items if item["status"] == status]
        return items

    def get_workspace_item(self, item_id: str) -> dict[str, Any] | None:
        with self._lock:
            item = self._workspace_items.get(item_id)
            return dict(item) if item is not None else None

    def transition_workspace_item(self, item_id: str, new_status: str | None) -> dict[str, Any] | None:
        with self._lock:
            item = self._workspace_items.get(item_id)
            if item is None:
                return None
            if new_status:
                item["status"] = new_status
            elif item["status"] == "open":
                item["status"] = "done"
            return dict(item)

    def create_note(self, source_item_id: str, title: str, body: str) -> dict[str, Any]:
        with self._lock:
            self._notes_seq += 1
            note_id = f"note-{self._notes_seq}"
            record = {
                "id": note_id,
                "source_item_id": source_item_id,
                "title": title,
                "body": body,
            }
            self._notes[note_id] = record
            return dict(record)

    def list_notes(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(v) for v in self._notes.values()]

    def get_note(self, note_id: str) -> dict[str, Any] | None:
        with self._lock:
            note = self._notes.get(note_id)
            return dict(note) if note is not None else None


def _make_handler(store: _FixtureStore) -> type[BaseHTTPRequestHandler]:
    class _FixtureHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_html(self, status: int, html: str) -> None:
            raw = html.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_payload(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8")
            content_type = (self.headers.get("Content-Type") or "").lower()
            if "application/json" in content_type:
                parsed = json.loads(raw) if raw.strip() else {}
                return parsed if isinstance(parsed, dict) else {}
            if "application/x-www-form-urlencoded" in content_type:
                qs = parse_qs(raw, keep_blank_values=True)
                return {k: v[0] if v else "" for k, v in qs.items()}
            try:
                parsed = json.loads(raw)
                return parsed if isinstance(parsed, dict) else {}
            except json.JSONDecodeError:
                qs = parse_qs(raw, keep_blank_values=True)
                return {k: v[0] if v else "" for k, v in qs.items()}

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)

            if path == "/health":
                self._send_json(200, {"ok": True})
                return

            if path == "/workspace":
                html = (
                    '<!doctype html><html><body>'
                    '<main data-app="workspace">'
                    '<h1>Workspace</h1>'
                    '<form action="/workspace/items" method="post">'
                    '<input name="title" type="text" />'
                    '<button type="submit">Create</button>'
                    '</form>'
                    '</main></body></html>'
                )
                self._send_html(200, html)
                return

            if path == "/workspace/items":
                status_filter = query.get("status", [None])[0]
                items = store.list_workspace_items(status=status_filter)
                rows = "".join(
                    f'<tr data-item-id="{html_escape(item["id"])}" '
                    f'data-status="{html_escape(item["status"])}">'
                    f'<td>{html_escape(item["id"])}</td>'
                    f'<td>{html_escape(item["title"])}</td>'
                    f'<td>{html_escape(item["status"])}</td>'
                    "</tr>"
                    for item in items
                )
                html = (
                    '<!doctype html><html><body>'
                    '<main data-app="workspace">'
                    f'<table><tbody>{rows}</tbody></table>'
                    '</main></body></html>'
                )
                self._send_html(200, html)
                return

            if path == "/workspace/api/items":
                status_filter = query.get("status", [None])[0]
                self._send_json(200, {"items": store.list_workspace_items(status=status_filter)})
                return

            match_ws_item = re.fullmatch(r"/workspace/api/items/([^/]+)", path)
            if match_ws_item:
                item = store.get_workspace_item(match_ws_item.group(1))
                if item is None:
                    self._send_json(404, {"error": "not_found"})
                else:
                    self._send_json(200, item)
                return

            if path == "/notes":
                html = (
                    '<!doctype html><html><body>'
                    '<main data-app="notes">'
                    '<h1>Notes</h1>'
                    '<form action="/notes/items" method="post">'
                    '<input name="source_item_id" type="text" />'
                    '<input name="title" type="text" />'
                    '<textarea name="body"></textarea>'
                    '<button type="submit">Save Note</button>'
                    '</form>'
                    '</main></body></html>'
                )
                self._send_html(200, html)
                return

            if path == "/notes/items":
                notes = store.list_notes()
                rows = "".join(
                    f'<tr data-note-id="{html_escape(note["id"])}" '
                    f'data-source-item-id="{html_escape(note["source_item_id"])}">'
                    f'<td>{html_escape(note["id"])}</td>'
                    f'<td>{html_escape(note["source_item_id"])}</td>'
                    f'<td>{html_escape(note["title"])}</td>'
                    f'<td>{html_escape(note["body"])}</td>'
                    "</tr>"
                    for note in notes
                )
                html = (
                    '<!doctype html><html><body>'
                    '<main data-app="notes">'
                    f'<table><tbody>{rows}</tbody></table>'
                    '</main></body></html>'
                )
                self._send_html(200, html)
                return

            if path == "/notes/api/items":
                self._send_json(200, {"notes": store.list_notes()})
                return

            match_note = re.fullmatch(r"/notes/api/items/([^/]+)", path)
            if match_note:
                note = store.get_note(match_note.group(1))
                if note is None:
                    self._send_json(404, {"error": "not_found"})
                else:
                    self._send_json(200, note)
                return

            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            payload = self._read_payload()

            if path == "/workspace/items":
                title = str(payload.get("title", "")).strip() or "Untitled"
                item = store.create_workspace_item(title=title)
                accept = (self.headers.get("Accept") or "").lower()
                if "text/html" in accept and "application/json" not in accept:
                    html = (
                        '<!doctype html><html><body>'
                        f'<div data-item-id="{html_escape(item["id"])}" '
                        f'data-status="{html_escape(item["status"])}">'
                        f'{html_escape(item["title"])}</div>'
                        '</body></html>'
                    )
                    self._send_html(201, html)
                    return
                self._send_json(201, item)
                return

            match_transition = re.fullmatch(r"/workspace/items/([^/]+)/transition", path)
            if match_transition:
                item_id = match_transition.group(1)
                new_status = payload.get("status")
                updated = store.transition_workspace_item(
                    item_id,
                    str(new_status) if new_status is not None else None,
                )
                if updated is None:
                    self._send_json(404, {"error": "not_found"})
                else:
                    self._send_json(200, updated)
                return

            if path == "/notes/items":
                source_item_id = str(payload.get("source_item_id", ""))
                title = str(payload.get("title", "")).strip() or "Untitled Note"
                body = str(payload.get("body", ""))
                note = store.create_note(
                    source_item_id=source_item_id,
                    title=title,
                    body=body,
                )
                self._send_json(201, note)
                return

            self._send_json(404, {"error": "not_found"})

    return _FixtureHandler


class MultiAppFixtureServer:
    """Thread-safe local HTTP fixture server hosting /workspace and /notes apps."""

    def __init__(self) -> None:
        self._store = _FixtureStore()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0
        self.base_url: str = ""

    def __enter__(self) -> MultiAppFixtureServer:  # noqa: PYI034
        handler_cls = _make_handler(self._store)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self._server = server
        self.port = int(server.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        thread = threading.Thread(
            target=server.serve_forever,
            name="ghost_hands-fixture-server",
            daemon=True,
        )
        self._thread = thread
        thread.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: object,
    ) -> None:
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        try:
            if server is not None:
                server.shutdown()
        finally:
            if server is not None:
                server.server_close()
            if thread is not None:
                thread.join(timeout=5.0)


# ---------------------------------------------------------------------------
# Scenario 1: web-workspace-crud (5 steps)
# ---------------------------------------------------------------------------


def _ws_step1_ground(ctx: ScenarioContext) -> dict[str, Any]:
    return {"url": f"{ctx.base_url}/workspace"}


def _ws_step1_act(ctx: ScenarioContext, grounded: dict[str, Any]) -> dict[str, Any]:
    status, _ct, body = _http_request(grounded["url"])
    if status != 200:
        raise AssertionError(f"Expected 200 from /workspace, got {status}")
    if 'data-app="workspace"' not in body:
        raise AssertionError("Missing workspace app marker")
    parser = _FormActionParser()
    parser.feed(body)
    if parser.form_action != "/workspace/items":
        raise AssertionError(f"Unexpected form action: {parser.form_action!r}")
    ctx.state["workspace_form_action"] = parser.form_action
    return {"status": status, "form_action": parser.form_action}


def _ws_step2_ground(ctx: ScenarioContext) -> dict[str, Any]:
    action = ctx.state["workspace_form_action"]
    return {"url": f"{ctx.base_url}{action}", "title": "Crucible Workspace Task"}


def _ws_step2_act(ctx: ScenarioContext, grounded: dict[str, Any]) -> dict[str, Any]:
    status, _ct, body = _http_request(
        grounded["url"],
        method="POST",
        json_body={"title": grounded["title"]},
    )
    if status != 201:
        raise AssertionError(f"Expected 201 from POST /workspace/items, got {status}")
    created = json.loads(body)
    if created.get("status") != "open":
        raise AssertionError(f"Expected initial status 'open', got {created!r}")
    ctx.state["workspace_item_id"] = created["id"]
    ctx.state["workspace_item_title"] = created["title"]
    return {"status": status, "item": created}


def _ws_step3_ground(ctx: ScenarioContext) -> dict[str, Any]:
    return {
        "url": f"{ctx.base_url}/workspace/items?status=open",
        "item_id": ctx.state["workspace_item_id"],
    }


def _ws_step3_act(ctx: ScenarioContext, grounded: dict[str, Any]) -> dict[str, Any]:
    status, _ct, body = _http_request(grounded["url"])
    if status != 200:
        raise AssertionError(f"Expected 200 from open items table, got {status}")
    marker = f'data-item-id="{grounded["item_id"]}"'
    if marker not in body or 'data-status="open"' not in body:
        raise AssertionError(f"Item {grounded['item_id']} not found in open HTML table")
    return {"status": status, "item_id": grounded["item_id"], "verified_status": "open"}


def _ws_step4_ground(ctx: ScenarioContext) -> dict[str, Any]:
    item_id = ctx.state["workspace_item_id"]
    return {
        "url": f"{ctx.base_url}/workspace/items/{item_id}/transition",
        "item_id": item_id,
    }


def _ws_step4_act(ctx: ScenarioContext, grounded: dict[str, Any]) -> dict[str, Any]:
    status, _ct, body = _http_request(
        grounded["url"],
        method="POST",
        json_body={"status": "done"},
    )
    if status != 200:
        raise AssertionError(f"Expected 200 from transition, got {status}")
    updated = json.loads(body)
    if updated.get("status") != "done":
        raise AssertionError(f"Expected status 'done', got {updated!r}")
    return {"status": status, "item": updated}


def _ws_step5_ground(ctx: ScenarioContext) -> dict[str, Any]:
    item_id = ctx.state["workspace_item_id"]
    return {
        "api_url": f"{ctx.base_url}/workspace/api/items/{item_id}",
        "html_url": f"{ctx.base_url}/workspace/items?status=done",
        "item_id": item_id,
    }


def _ws_step5_act(ctx: ScenarioContext, grounded: dict[str, Any]) -> dict[str, Any]:
    api_status, _ct, api_body = _http_request(grounded["api_url"])
    if api_status != 200:
        raise AssertionError(f"Expected 200 from item API, got {api_status}")
    item = json.loads(api_body)
    if item.get("status") != "done":
        raise AssertionError(f"Expected persisted status 'done', got {item!r}")

    html_status, _ct, html_body = _http_request(grounded["html_url"])
    if html_status != 200:
        raise AssertionError(f"Expected 200 from done items table, got {html_status}")
    marker = f'data-item-id="{grounded["item_id"]}"'
    if marker not in html_body or 'data-status="done"' not in html_body:
        raise AssertionError(f"Item {grounded['item_id']} not found in done HTML table")
    return {"api_status": api_status, "html_status": html_status, "item": item}


# ---------------------------------------------------------------------------
# Scenario 2: multi-app-sync (4 steps)
# ---------------------------------------------------------------------------


def _sync_step1_ground(ctx: ScenarioContext) -> dict[str, Any]:
    return {
        "url": f"{ctx.base_url}/workspace/items",
        "title": "Sync Source Record",
    }


def _sync_step1_act(ctx: ScenarioContext, grounded: dict[str, Any]) -> dict[str, Any]:
    status, _ct, body = _http_request(
        grounded["url"],
        method="POST",
        json_body={"title": grounded["title"]},
    )
    if status != 201:
        raise AssertionError(f"Expected 201 creating source item, got {status}")
    created = json.loads(body)
    ctx.state["sync_source_item_id"] = created["id"]
    ctx.state["sync_source_title"] = created["title"]
    return {"status": status, "source_item": created}


def _sync_step2_ground(ctx: ScenarioContext) -> dict[str, Any]:
    return {"url": f"{ctx.base_url}/notes"}


def _sync_step2_act(ctx: ScenarioContext, grounded: dict[str, Any]) -> dict[str, Any]:
    status, _ct, body = _http_request(grounded["url"])
    if status != 200:
        raise AssertionError(f"Expected 200 from /notes, got {status}")
    if 'data-app="notes"' not in body:
        raise AssertionError("Missing notes app marker")
    parser = _FormActionParser()
    parser.feed(body)
    if parser.form_action != "/notes/items":
        raise AssertionError(f"Unexpected notes form action: {parser.form_action!r}")
    ctx.state["notes_form_action"] = parser.form_action
    return {"status": status, "form_action": parser.form_action}


def _sync_step3_ground(ctx: ScenarioContext) -> dict[str, Any]:
    return {
        "url": f"{ctx.base_url}{ctx.state['notes_form_action']}",
        "source_item_id": ctx.state["sync_source_item_id"],
        "title": ctx.state["sync_source_title"],
        "body": f"Synced from {ctx.state['sync_source_item_id']}",
    }


def _sync_step3_act(ctx: ScenarioContext, grounded: dict[str, Any]) -> dict[str, Any]:
    status, _ct, body = _http_request(
        grounded["url"],
        method="POST",
        json_body={
            "source_item_id": grounded["source_item_id"],
            "title": grounded["title"],
            "body": grounded["body"],
        },
    )
    if status != 201:
        raise AssertionError(f"Expected 201 creating note, got {status}")
    note = json.loads(body)
    ctx.state["sync_note_id"] = note["id"]
    return {"status": status, "note": note}


def _sync_step4_ground(ctx: ScenarioContext) -> dict[str, Any]:
    note_id = ctx.state["sync_note_id"]
    return {
        "api_url": f"{ctx.base_url}/notes/api/items/{note_id}",
        "html_url": f"{ctx.base_url}/notes/items",
        "note_id": note_id,
        "source_item_id": ctx.state["sync_source_item_id"],
        "title": ctx.state["sync_source_title"],
    }


def _sync_step4_act(ctx: ScenarioContext, grounded: dict[str, Any]) -> dict[str, Any]:
    api_status, _ct, api_body = _http_request(grounded["api_url"])
    if api_status != 200:
        raise AssertionError(f"Expected 200 from note API, got {api_status}")
    note = json.loads(api_body)
    if note.get("source_item_id") != grounded["source_item_id"]:
        raise AssertionError(f"Mismatched source_item_id: {note!r}")
    if note.get("title") != grounded["title"]:
        raise AssertionError(f"Mismatched note title: {note!r}")

    html_status, _ct, html_body = _http_request(grounded["html_url"])
    if html_status != 200:
        raise AssertionError(f"Expected 200 from /notes/items, got {html_status}")
    if f'data-note-id="{grounded["note_id"]}"' not in html_body:
        raise AssertionError(f"Note {grounded['note_id']} missing in HTML table")
    if f'data-source-item-id="{grounded["source_item_id"]}"' not in html_body:
        raise AssertionError(f"source_item_id {grounded['source_item_id']} missing in HTML table")
    return {"api_status": api_status, "html_status": html_status, "note": note}


# ---------------------------------------------------------------------------
# Scenario 3: os-subprocess-and-focus-probe (2 steps)
# ---------------------------------------------------------------------------


def _os_step1_ground(ctx: ScenarioContext) -> dict[str, Any]:
    target_path = ctx.temp_dir / "crucible_probe.json"
    token = "CRUCIBLE_PROBE_OK"
    ctx.state["probe_file"] = str(target_path)
    ctx.state["probe_token"] = token
    return {"target_path": str(target_path), "token": token}


def _os_step1_act(ctx: ScenarioContext, grounded: dict[str, Any]) -> dict[str, Any]:
    target_path = Path(grounded["target_path"])
    token = str(grounded["token"])
    script = (
        "import json, pathlib, sys; "
        "p = pathlib.Path(sys.argv[1]); "
        "p.write_text(json.dumps({'ok': True, 'token': sys.argv[2]}), encoding='utf-8'); "
        "print(sys.argv[2])"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(target_path), token],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    ctx.register_pid(proc.pid)
    ctx.state["probe_pid"] = proc.pid
    stdout, stderr = proc.communicate(timeout=15)
    if proc.returncode != 0:
        raise AssertionError(f"Subprocess failed ({proc.returncode}): {stderr}")
    if token not in stdout:
        raise AssertionError(f"Confirmation token missing from stdout: {stdout!r}")
    payload = json.loads(target_path.read_text(encoding="utf-8"))
    if payload.get("ok") is not True or payload.get("token") != token:
        raise AssertionError(f"Unexpected probe JSON payload: {payload!r}")
    return {"pid": proc.pid, "returncode": proc.returncode, "payload": payload}


def _os_step2_ground(ctx: ScenarioContext) -> dict[str, Any]:
    target_path = Path(ctx.state["probe_file"])
    pid = int(ctx.state["probe_pid"])
    return {
        "target_path": str(target_path),
        "exists": target_path.exists(),
        "pid": pid,
        "alive_before_assert": is_pid_alive(pid),
    }


def _os_step2_act(ctx: ScenarioContext, grounded: dict[str, Any]) -> dict[str, Any]:
    pid = int(grounded["pid"])
    target_path = Path(grounded["target_path"])
    if is_pid_alive(pid):
        raise AssertionError(f"Tracked subprocess PID {pid} is still alive")
    if target_path.exists():
        target_path.unlink()
    snapshot = capture_focus_snapshot()
    if not isinstance(snapshot, FocusSnapshot):
        raise TypeError("capture_focus_snapshot did not return a FocusSnapshot")
    return {
        "pid": pid,
        "alive": False,
        "temp_file_removed": not target_path.exists(),
        "focus_snapshot": snapshot.to_dict(),
    }


_SCENARIOS: dict[str, ScenarioSpec] = {
    "web-workspace-crud": ScenarioSpec(
        scenario_id="web-workspace-crud",
        description="End-to-end CRUD lifecycle on the local /workspace web app.",
        app_surface="web-workspace",
        steps=(
            ScenarioStep("ws-1-landing", "Load /workspace and parse form action", _ws_step1_ground, _ws_step1_act),
            ScenarioStep("ws-2-create", "POST new item to /workspace/items", _ws_step2_ground, _ws_step2_act),
            ScenarioStep("ws-3-verify-open", "Verify item in /workspace/items?status=open HTML table", _ws_step3_ground, _ws_step3_act),
            ScenarioStep("ws-4-transition", "Transition item status from open to done", _ws_step4_ground, _ws_step4_act),
            ScenarioStep("ws-5-verify-done", "Verify persisted done state via JSON API and HTML table", _ws_step5_ground, _ws_step5_act),
        ),
    ),
    "multi-app-sync": ScenarioSpec(
        scenario_id="multi-app-sync",
        description="Create a record in /workspace and sync it into /notes.",
        app_surface="multi-app",
        steps=(
            ScenarioStep("sync-1-create-source", "Create source item in /workspace", _sync_step1_ground, _sync_step1_act),
            ScenarioStep("sync-2-notes-landing", "Load /notes and parse form action", _sync_step2_ground, _sync_step2_act),
            ScenarioStep("sync-3-create-note", "POST synced note to /notes/items", _sync_step3_ground, _sync_step3_act),
            ScenarioStep("sync-4-verify-sync", "Verify synced note via JSON API and HTML table", _sync_step4_ground, _sync_step4_act),
        ),
    ),
    "os-subprocess-and-focus-probe": ScenarioSpec(
        scenario_id="os-subprocess-and-focus-probe",
        description="Run a bounded subprocess, verify zero PID leak, and probe foreground focus.",
        app_surface="os-probe",
        steps=(
            ScenarioStep("os-1-run-subprocess", "Run bounded subprocess writing deterministic JSON", _os_step1_ground, _os_step1_act),
            ScenarioStep("os-2-verify-cleanup-focus", "Verify PID exited, clean temp file, capture focus snapshot", _os_step2_ground, _os_step2_act),
        ),
    ),
}


def list_scenarios() -> list[ScenarioSpec]:
    """Return all registered benchmark scenarios."""
    return list(_SCENARIOS.values())


def get_scenario(scenario_id: str) -> ScenarioSpec:
    """Return the scenario matching scenario_id, raising KeyError if unknown."""
    if scenario_id not in _SCENARIOS:
        raise KeyError(f"Unknown scenario_id: {scenario_id!r}")
    return _SCENARIOS[scenario_id]


__all__ = [
    "FocusSnapshot",
    "MultiAppFixtureServer",
    "ScenarioContext",
    "ScenarioSpec",
    "ScenarioStep",
    "StepExecutionResult",
    "capture_focus_snapshot",
    "get_scenario",
    "is_pid_alive",
    "list_scenarios",
    "terminate_pid",
]
