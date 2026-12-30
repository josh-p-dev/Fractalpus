"""Loopback E2E tests for Hybrid Browser + Native OS SmartScript v2 workflows."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from fractalpus.smartscripts import pack_loader
from fractalpus.smartscripts.hybrid_workflows import (
    DEFAULT_HYBRID_PACK_ID,
    HYBRID_WORKFLOW_SCHEMA,
    MODEL_SLUG_JEV_1_16_0,
    execute_hybrid_workflow,
    run_hybrid_workflow_pack,
    validate_hybrid_workflow_pack,
)
from fractalpus.smartscripts.library import inspect_library_pack

_NORMAL_HTML = """<!doctype html>
<html>
  <head><title>Invoice Fixture</title></head>
  <body>
    <main>
      <h1>Invoice #4602</h1>
      <span id="invoice-total">$420.50</span>
    </main>
  </body>
</html>
"""

_MUTATED_HTML = """<!doctype html>
<html>
  <head><title>Invoice Fixture v2</title></head>
  <body>
    <main>
      <h1>Invoice #4602</h1>
      <div data-testid="invoice-total-v2">$420.50</div>
    </main>
  </body>
</html>
"""

_MISSING_HTML = """<!doctype html>
<html>
  <head><title>Invoice Fixture Empty</title></head>
  <body>
    <main>
      <p>No amount</p>
    </main>
  </body>
</html>
"""

_FORBIDDEN_CAP_KEYS = ("HARD_CAP", "MAX_TABS", "MAX_WORKERS")


def _collect_keys_recursive(obj: Any) -> list[str]:
    keys: list[str] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            keys.append(str(key))
            keys.extend(_collect_keys_recursive(value))
    elif isinstance(obj, list):
        for item in obj:
            keys.extend(_collect_keys_recursive(item))
    return keys


class _LoopbackFixtureState:
    def __init__(self, initial_html: str = _NORMAL_HTML) -> None:
        self._lock = threading.Lock()
        self.html = initial_html
        self.received_submissions: list[dict[str, Any]] = []

    def set_html(self, html: str) -> None:
        with self._lock:
            self.html = html

    def get_html(self) -> str:
        with self._lock:
            return self.html

    def record_submission(self, payload: dict[str, Any]) -> None:
        with self._lock:
            self.received_submissions.append(payload)

    def submissions(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self.received_submissions)


@contextmanager
def _loopback_server(
    initial_html: str = _NORMAL_HTML,
) -> Iterator[tuple[str, _LoopbackFixtureState]]:
    state = _LoopbackFixtureState(initial_html=initial_html)

    class _FixtureHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/invoice":
                body = state.get_html().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            if self.path == "/submit":
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                payload = json.loads(raw.decode("utf-8"))
                state.record_submission(payload)
                response_bytes = json.dumps({"ok": True, "received": payload}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response_bytes)))
                self.end_headers()
                self.wfile.write(response_bytes)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
    host, port = server.server_address
    base_url = f"http://{host}:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield base_url, state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def test_pack_manifest_loads_and_validates() -> None:
    pack = pack_loader.load_declarative_pack(DEFAULT_HYBRID_PACK_ID)
    inspected = inspect_library_pack(DEFAULT_HYBRID_PACK_ID)

    assert pack["id"] == DEFAULT_HYBRID_PACK_ID
    assert inspected is not None
    assert validate_hybrid_workflow_pack(pack) == []

    deopt_policy = pack["deopt_policy"]
    assert "on_selector_drift" in deopt_policy
    assert "on_visual_mismatch" in deopt_policy
    assert "on_native_os_error" in deopt_policy
    assert "emit_receipt" in deopt_policy

    gate = pack["visual_verification_gate"]
    assert gate["model"] == MODEL_SLUG_JEV_1_16_0
    assert gate["execution_kind"] == "hosted_api"
    assert gate["local_zero_cost"] is False

    all_keys = _collect_keys_recursive(pack)
    for key in all_keys:
        upper_key = key.upper()
        for forbidden in _FORBIDDEN_CAP_KEYS:
            assert forbidden not in upper_key, f"Invented cap key found in pack manifest: {key}"


def test_hybrid_workflow_end_to_end_loopback(tmp_path: Path) -> None:
    handoff_dir = tmp_path / "handoff"
    receipt_path = tmp_path / "receipt.json"

    with _loopback_server(_NORMAL_HTML) as (base_url, state):
        receipt = execute_hybrid_workflow(
            target_url=f"{base_url}/invoice",
            submit_url=f"{base_url}/submit",
            primary_selector="#invoice-total",
            handoff_dir=handoff_dir,
            receipt_path=receipt_path,
        )

        assert receipt.status == "completed"
        assert receipt.extracted_text == "$420.50"
        assert receipt.clipboard_roundtrip_ok is True

        handoff_file = Path(receipt.os_handoff_file)
        assert handoff_file.is_file()
        handoff_data = json.loads(handoff_file.read_text(encoding="utf-8"))
        assert handoff_data["extracted_text"] == "$420.50"
        assert handoff_data["clipboard_roundtrip_ok"] is True

        submissions = state.submissions()
        assert len(submissions) == 1
        assert submissions[0]["extracted_text"] == "$420.50"

        assert receipt.visual_verification.model_id == MODEL_SLUG_JEV_1_16_0
        assert receipt.visual_verification.execution_kind == "hosted_api"
        assert receipt.visual_verification.local_zero_cost is False
        assert receipt.visual_verification.verification_scope == "unit_verified"

        assert receipt_path.is_file()
        persisted = json.loads(receipt_path.read_text(encoding="utf-8"))
        assert persisted["receipt_sha256"] == receipt.receipt_sha256
        assert receipt.receipt_sha256 == receipt.compute_sha256()


def test_selector_drift_triggers_automatic_migration_and_receipt(tmp_path: Path) -> None:
    handoff_dir = tmp_path / "handoff"
    receipt_path = tmp_path / "receipt.json"

    with _loopback_server(_NORMAL_HTML) as (base_url, state):
        state.set_html(_MUTATED_HTML)
        receipt = execute_hybrid_workflow(
            target_url=f"{base_url}/invoice",
            submit_url=f"{base_url}/submit",
            primary_selector="#invoice-total",
            handoff_dir=handoff_dir,
            receipt_path=receipt_path,
        )

        assert receipt.status == "completed_with_healing"
        assert len(receipt.selector_migrations) >= 1
        migration = receipt.selector_migrations[0]
        assert migration.original_selector == "#invoice-total"
        assert "invoice-total-v2" in migration.healed_selector
        assert receipt.extracted_text == "$420.50"

        submissions = state.submissions()
        assert len(submissions) == 1
        assert submissions[0]["extracted_text"] == "$420.50"

        persisted = json.loads(receipt_path.read_text(encoding="utf-8"))
        assert len(persisted["selector_migrations"]) >= 1
        assert persisted["deopt_policy"]


def test_visual_mismatch_enforces_deopt_bailout(tmp_path: Path) -> None:
    handoff_dir = tmp_path / "handoff"
    receipt_path = tmp_path / "receipt.json"

    def _reject_visual(_ctx: dict[str, Any]) -> dict[str, Any]:
        return {
            "verified": False,
            "confidence": 0.21,
            "verification_scope": "live_verified",
            "tokens_used": 1200,
            "reason": "layout_mismatch",
        }

    with _loopback_server(_NORMAL_HTML) as (base_url, state):
        receipt = execute_hybrid_workflow(
            target_url=f"{base_url}/invoice",
            submit_url=f"{base_url}/submit",
            primary_selector="#invoice-total",
            handoff_dir=handoff_dir,
            receipt_path=receipt_path,
            visual_verifier=_reject_visual,
        )

        assert receipt.status == "deopt_bailed"
        assert receipt.deopt_triggered is True
        assert receipt.visual_verification.execution_kind == "hosted_api"
        assert receipt.visual_verification.local_zero_cost is False
        assert receipt.visual_verification.verified is False
        assert receipt.visual_verification.estimated_cost_usd > 0.0
        assert state.submissions() == []


def test_missing_selector_without_fallback_bails_cleanly(tmp_path: Path) -> None:
    handoff_dir = tmp_path / "handoff"
    receipt_path = tmp_path / "receipt.json"

    with _loopback_server(_MISSING_HTML) as (base_url, state):
        receipt = execute_hybrid_workflow(
            target_url=f"{base_url}/invoice",
            submit_url=f"{base_url}/submit",
            primary_selector="#invoice-total",
            fallback_selectors=(),
            handoff_dir=handoff_dir,
            receipt_path=receipt_path,
        )

        assert receipt.status == "deopt_bailed"
        assert receipt.deopt_triggered is True
        assert state.submissions() == []
        assert receipt_path.is_file()


def test_pack_entrypoint_run_hybrid_workflow_pack(tmp_path: Path) -> None:
    handoff_dir = tmp_path / "handoff"
    receipt_path = tmp_path / "receipt.json"

    with _loopback_server(_NORMAL_HTML) as (base_url, state):
        result = run_hybrid_workflow_pack(
            {
                "target_url": f"{base_url}/invoice",
                "submit_url": f"{base_url}/submit",
                "primary_selector": "#invoice-total",
                "handoff_dir": str(handoff_dir),
                "receipt_path": str(receipt_path),
            }
        )

        assert result["schema_version"] == HYBRID_WORKFLOW_SCHEMA
        assert result["status"] == "completed"
        assert len(state.submissions()) == 1
