"""Unit, integration, benchmark, and CLI smoke tests for hybrid CUL-UIA-CDP dispatch."""

from __future__ import annotations

import json
import os
import socket
import statistics
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from fractalpus.cul import hybrid_dispatch as hybrid_dispatch_mod
from fractalpus.cul.cdp_channel import CDPChannelManager, WebSocketCDPTransport
from fractalpus.cul.element_store import ElementStore
from fractalpus.cul.hybrid_dispatch import (
    DEFAULT_VISION_BASELINE_TOKENS,
    DispatchReceipt,
    HybridDispatcher,
    build_live_cdp_backend,
    discover_cdp_targets,
    load_fixture_dispatcher,
    parse_target,
)
from fractalpus.cul.jev_vision_pyramid import VisualMatch, VisualPyramidResult

REPO_ROOT = Path(__file__).resolve().parent.parent

REQUIRED_RECEIPT_KEYS = {
    "tab",
    "target",
    "route_taken",
    "focus_theft_events",
    "latency_ms",
    "vlm_tokens_used",
    "vlm_baseline_tokens",
    "vlm_token_reduction_pct",
    "fallback_used",
    "ok",
    "error",
    "details",
}


class TestParseTarget:
    def test_role_and_name(self) -> None:
        assert parse_target("button:Submit") == ("button", "Submit")

    def test_name_only(self) -> None:
        assert parse_target("Submit") == ("", "Submit")

    def test_strips_whitespace_and_splits_on_first_colon(self) -> None:
        assert parse_target("  textbox: User: Email  ") == ("textbox", "User: Email")

    def test_empty_string(self) -> None:
        assert parse_target("") == ("", "")


class TestHybridDispatcherRoutes:
    def test_a11y_ref_via_element_store_enriches_cdp_invoke(self, tmp_path: Path) -> None:
        db_path = tmp_path / "elements.db"
        store = ElementStore(db_path)
        try:
            store.upsert(
                app_origin="http://127.0.0.1",
                route_pattern="/form",
                element_key="btn_submit",
                role_tag="button",
                attrs="type=submit",
                visible_text="Submit",
                bbox={"x": 10, "y": 20, "w": 80, "h": 30},
                viewport_hash="vp1",
                locator={"css": "button#submit"},
            )
            cdp_calls: list[dict[str, object]] = []

            def _cdp_invoker(**kwargs: object) -> dict[str, object]:
                cdp_calls.append(dict(kwargs))
                return {"invoked": True}

            dispatcher = HybridDispatcher(element_store=store, cdp_invoker=_cdp_invoker)
            receipt = dispatcher.dispatch(tab="tab-1", target="button:Submit")

            assert isinstance(receipt, DispatchReceipt)
            assert receipt.ok is True
            assert receipt.route_taken == "cdp_invoke"
            assert receipt.focus_theft_events == 0
            assert receipt.vlm_tokens_used == 0
            assert receipt.vlm_token_reduction_pct == 100.0
            assert receipt.fallback_used is False
            assert receipt.details["a11y_ref"]["hit"] == "btn_submit"
            assert len(cdp_calls) == 1
            assert cdp_calls[0]["a11y_hit"] is not None
        finally:
            store.close()

    def test_cdp_invoke_via_mock_manager(self) -> None:
        cdp_manager = MagicMock()
        cdp_manager.invoke.return_value = {"status": "clicked", "node_id": 42}

        dispatcher = HybridDispatcher(cdp_manager=cdp_manager)
        receipt = dispatcher.dispatch(tab="tab-cdp", target="button:Save")

        assert receipt.ok is True
        assert receipt.route_taken == "cdp_invoke"
        assert receipt.focus_theft_events == 0
        assert receipt.vlm_tokens_used == 0
        assert receipt.vlm_token_reduction_pct == 100.0
        assert receipt.fallback_used is False
        assert receipt.details["status"] == "clicked"
        cdp_manager.invoke.assert_called_once_with("tab-cdp", "button:Save", origin="http://127.0.0.1")

    def test_uia_invoke_via_mock_native_bridge(self) -> None:
        native_bridge = MagicMock()
        native_bridge.invoke.return_value = {"hwnd": 1001, "pattern": "InvokePattern"}

        dispatcher = HybridDispatcher(native_bridge=native_bridge)
        receipt = dispatcher.dispatch(tab="tab-uia", target="button:Confirm")

        assert receipt.ok is True
        assert receipt.route_taken == "uia_invoke"
        assert receipt.focus_theft_events == 0
        assert receipt.vlm_tokens_used == 0
        assert receipt.vlm_token_reduction_pct == 100.0
        assert receipt.fallback_used is False
        assert receipt.details["pattern"] == "InvokePattern"
        native_bridge.invoke.assert_called_once_with(
            tab="tab-uia", target="button:Confirm", origin="http://127.0.0.1"
        )

    @pytest.mark.parametrize("flag", ["occluded", "canvas", "unlabelled", "force_vision"])
    def test_vision_fallback_bypasses_semantic_routes(self, flag: str) -> None:
        cdp_invoker = MagicMock(return_value={"invoked": True})
        uia_invoker = MagicMock(return_value={"invoked": True})
        vision_fallback = MagicMock(return_value={"tile": "dirty-0", "vlm_tokens_used": 240})

        dispatcher = HybridDispatcher(
            cdp_invoker=cdp_invoker,
            uia_invoker=uia_invoker,
            vision_fallback=vision_fallback,
            vision_baseline_tokens=DEFAULT_VISION_BASELINE_TOKENS,
        )
        receipt = dispatcher.dispatch(tab="tab-vis", target="canvas:Chart", **{flag: True})

        assert receipt.ok is True
        assert receipt.route_taken == "jev_dirty_tile_fallback"
        assert receipt.fallback_used is True
        assert receipt.focus_theft_events == 0
        assert receipt.vlm_tokens_used == 240
        assert receipt.vlm_token_reduction_pct >= 70.0
        assert receipt.details["reason"] == flag
        cdp_invoker.assert_not_called()
        uia_invoker.assert_not_called()
        vision_fallback.assert_called_once()

    def test_semantic_miss_falls_back_to_vision(self) -> None:
        dispatcher = HybridDispatcher(
            cdp_invoker=lambda **_: None,
            uia_invoker=lambda **_: False,
            vision_fallback=lambda **_: {"tile": "dirty-1", "vlm_tokens_used": 180},
        )
        receipt = dispatcher.dispatch(tab="tab-1", target="button:Missing")

        assert receipt.ok is True
        assert receipt.route_taken == "jev_dirty_tile_fallback"
        assert receipt.fallback_used is True
        assert receipt.details["reason"] == "semantic_miss"
        assert receipt.vlm_token_reduction_pct >= 70.0

    def test_all_routes_fail_returns_ok_false_with_error(self) -> None:
        def _boom(**_: object) -> None:
            raise RuntimeError("boom")

        dispatcher = HybridDispatcher(
            cdp_invoker=_boom,
            uia_invoker=lambda **_: None,
            vision_fallback=lambda **_: None,
        )
        receipt = dispatcher.dispatch(tab="tab-1", target="button:Ghost")

        assert receipt.ok is False
        assert receipt.route_taken == "jev_dirty_tile_fallback"
        assert receipt.fallback_used is True
        assert receipt.vlm_token_reduction_pct == 0.0
        assert receipt.error is not None
        assert len(receipt.error) > 0
        assert "cdp_invoke" in receipt.error

    def test_no_backend_fails_with_zero_token_savings(self) -> None:
        dispatcher = HybridDispatcher()
        receipt = dispatcher.dispatch(tab="tab-1", target="button:Submit")

        assert receipt.ok is False
        assert receipt.vlm_token_reduction_pct == 0.0
        assert receipt.to_dict()["vlm_token_reduction_pct"] == 0.0
        assert receipt.error is not None

    def test_backend_returning_ok_false_is_not_reported_as_success(self) -> None:
        dispatcher = HybridDispatcher(
            cdp_invoker=lambda **_: {"ok": False, "error": "cdp rejected"},
            uia_invoker=lambda **_: {"ok": False, "error": "uia rejected"},
            vision_fallback=lambda **_: {"ok": False, "error": "vision rejected"},
        )
        receipt = dispatcher.dispatch(tab="tab-1", target="button:Submit")

        assert receipt.ok is False
        assert receipt.vlm_token_reduction_pct == 0.0
        assert receipt.error is not None
        assert "cdp rejected" in receipt.error
        assert "uia rejected" in receipt.error
        assert "vision rejected" in receipt.error

    def test_focus_theft_events_serialized_accurately(self) -> None:
        dispatcher = HybridDispatcher(
            cdp_invoker=lambda **_: {"ok": True, "focus_theft_events": 3},
        )
        receipt = dispatcher.dispatch(tab="tab-1", target="button:Submit")

        assert receipt.ok is True
        assert receipt.focus_theft_events == 3
        assert receipt.to_dict()["focus_theft_events"] == 3

    def test_vision_pyramid_without_image_fails_closed(self) -> None:
        vision_pyramid = MagicMock()
        vision_pyramid.find_target = MagicMock()

        dispatcher = HybridDispatcher(vision_pyramid=vision_pyramid)
        receipt = dispatcher.dispatch(tab="tab-1", target="button:Submit")

        assert receipt.ok is False
        assert receipt.route_taken == "jev_dirty_tile_fallback"
        assert receipt.fallback_used is True
        assert receipt.vlm_tokens_used == 0
        assert receipt.vlm_token_reduction_pct == 0.0
        assert receipt.error is not None
        assert "requires image" in receipt.error
        vision_pyramid.find_target.assert_not_called()

    def test_vision_pyramid_find_target_match_and_estimate(self) -> None:
        element_store = MagicMock()
        vision_pyramid = MagicMock()
        vision_pyramid.find_target.return_value = VisualPyramidResult(
            matches=[
                VisualMatch(
                    query="button:Submit",
                    bbox_px=(10, 20, 110, 60),
                    bbox_norm=(0.1, 0.2, 0.5, 0.6),
                    confidence=0.92,
                    noul=0.95,
                    tile_id="r0c0",
                )
            ],
            abstained=False,
            abstain_reason=None,
            tiles_total=4,
            tiles_pruned=2,
            prune_ratio=0.5,
            requests_made=2,
            latency_ms=42.5,
            estimated_cost_usd=0.0012,
            answered_model="jev-test-model",
            cache_written=True,
        )

        dispatcher = HybridDispatcher(
            element_store=element_store,
            vision_pyramid=vision_pyramid,
            vision_baseline_tokens=1200,
        )
        receipt = dispatcher.dispatch(
            tab="tab-vis",
            target="button:Submit",
            origin="http://127.0.0.1:8765",
            image=b"\x89PNG\r\n\x1a\nfake",
            force_vision=True,
        )

        assert receipt.ok is True
        assert receipt.route_taken == "jev_dirty_tile_fallback"
        assert receipt.fallback_used is True
        assert receipt.vlm_tokens_used == 400
        assert receipt.vlm_token_reduction_pct < 100.0
        assert receipt.details["bbox_px"] == [10, 20, 110, 60]
        assert receipt.details["confidence"] == 0.92
        assert receipt.details["requests_made"] == 2
        assert receipt.details["estimated_cost_usd"] == 0.0012
        assert receipt.details["answered_model"] == "jev-test-model"
        assert receipt.details["tokens_estimated"] is True
        vision_pyramid.find_target.assert_called_once_with(
            b"\x89PNG\r\n\x1a\nfake",
            "button:Submit",
            element_store=element_store,
            app_origin="http://127.0.0.1:8765",
        )

    def test_vision_pyramid_find_target_abstained_fails_closed(self) -> None:
        vision_pyramid = MagicMock()
        vision_pyramid.find_target.return_value = VisualPyramidResult(
            matches=[],
            abstained=True,
            abstain_reason="low_confidence",
            tiles_total=4,
            tiles_pruned=0,
            prune_ratio=0.0,
            requests_made=1,
            latency_ms=15.0,
            estimated_cost_usd=0.0004,
            answered_model="jev-test-model",
            cache_written=False,
        )

        dispatcher = HybridDispatcher(vision_pyramid=vision_pyramid)
        receipt = dispatcher.dispatch(
            tab="tab-vis",
            target="button:Ghost",
            image=b"\x89PNG\r\n\x1a\nfake",
        )

        assert receipt.ok is False
        assert receipt.route_taken == "jev_dirty_tile_fallback"
        assert receipt.fallback_used is True
        assert receipt.vlm_tokens_used == 200
        assert receipt.vlm_token_reduction_pct == 0.0
        assert receipt.error is not None
        assert "vision_pyramid abstained: low_confidence" in receipt.error

    def test_modality_router_fails_closed_without_fake_savings(self) -> None:
        modality_router = MagicMock()
        modality_router.route = MagicMock()

        dispatcher = HybridDispatcher(modality_router=modality_router)
        receipt = dispatcher.dispatch(tab="tab-1", target="button:Submit")

        assert receipt.ok is False
        assert receipt.vlm_token_reduction_pct == 0.0
        assert receipt.error is not None
        assert "modality_router" in receipt.error


class TestHybridDispatchBenchmarkAndFixture:
    def test_ten_step_mixed_flow_meets_slo(self) -> None:
        dispatcher = HybridDispatcher(
            cdp_invoker=lambda *, target, **_: {"ok": True} if target.startswith("cdp:") else None,
            uia_invoker=lambda *, target, **_: {"ok": True} if target.startswith("uia:") else None,
            vision_fallback=lambda **_: {"vlm_tokens_used": 240},
            vision_baseline_tokens=1200,
        )
        steps = [
            ("cdp:Save", {}),
            ("cdp:Next", {}),
            ("cdp:Apply", {}),
            ("cdp:Close", {}),
            ("uia:OK", {}),
            ("uia:Cancel", {}),
            ("uia:Menu", {}),
            ("uia:Tab", {}),
            ("canvas:Plot", {"canvas": True}),
            ("icon:Unnamed", {"unlabelled": True}),
        ]
        receipts = [dispatcher.dispatch(tab="tab-bench", target=t, **kw) for t, kw in steps]

        assert len(receipts) == len(steps)
        assert all(r.ok for r in receipts)
        assert sum(r.focus_theft_events for r in receipts) == 0

        semantic = [r for r in receipts if not r.fallback_used]
        assert len(semantic) >= 1
        p50_semantic_ms = statistics.median(r.latency_ms for r in semantic)
        assert p50_semantic_ms <= 150.0

        total_used = sum(r.vlm_tokens_used for r in receipts)
        total_baseline = sum(r.vlm_baseline_tokens for r in receipts)
        reduction_pct = (1.0 - total_used / total_baseline) * 100.0
        assert reduction_pct >= 70.0

    def test_load_fixture_dispatcher(self, tmp_path: Path) -> None:
        fixture = tmp_path / "fixture.json"
        fixture.write_text(
            json.dumps(
                {
                    "a11y_refs": {"tab-1:button:Save": {"ref": "e1"}},
                    "cdp_targets": {"tab-1:button:Save": {"clicked": True}},
                    "uia_targets": {"button:Native": {"invoked": True}},
                    "vision_targets": {"*": {"vlm_tokens_used": 200}},
                    "vlm_baseline_tokens": 1000,
                }
            ),
            encoding="utf-8",
        )
        dispatcher, data = load_fixture_dispatcher(fixture)
        assert data["vlm_baseline_tokens"] == 1000

        r_cdp = dispatcher.dispatch(tab="tab-1", target="button:Save")
        assert r_cdp.ok is True
        assert r_cdp.route_taken == "cdp_invoke"
        assert r_cdp.details["a11y_ref"] == {"ref": "e1"}

        r_uia = dispatcher.dispatch(tab="tab-1", target="button:Native")
        assert r_uia.ok is True
        assert r_uia.route_taken == "uia_invoke"

        r_vis = dispatcher.dispatch(tab="tab-1", target="canvas:X", canvas=True)
        assert r_vis.ok is True
        assert r_vis.route_taken == "jev_dirty_tile_fallback"
        assert r_vis.vlm_token_reduction_pct == 80.0


class TestCulDispatchCliSmoke:
    def test_cli_dispatch_fixture_json(self, tmp_path: Path) -> None:
        fixture = tmp_path / "cli_fixture.json"
        fixture.write_text(
            json.dumps(
                {
                    "a11y_refs": {"tab-1:button:Save": {"ref": "e10"}},
                    "cdp_targets": {"tab-1:button:Save": {"clicked": True}},
                    "vlm_baseline_tokens": 1200,
                }
            ),
            encoding="utf-8",
        )
        proc = subprocess.run(
            [
                sys.executable,
                "scripts/fractalpus_cli.py",
                "cul",
                "dispatch",
                "--tab",
                "tab-1",
                "--target",
                "button:Save",
                "--fixture",
                str(fixture),
                "--json",
            ],
            cwd=str(REPO_ROOT),
            env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
        payload = json.loads(proc.stdout)
        assert REQUIRED_RECEIPT_KEYS.issubset(payload.keys())
        assert payload["ok"] is True
        assert payload["tab"] == "tab-1"
        assert payload["target"] == "button:Save"
        assert payload["route_taken"] == "cdp_invoke"
        assert payload["focus_theft_events"] == 0
        assert payload["vlm_tokens_used"] == 0
        assert payload["vlm_token_reduction_pct"] == 100.0


def _unused_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _MockCDPServer:
    def __init__(self, targets: list[dict[str, object]]) -> None:
        self._targets = targets
        self.server: HTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.port: int = 0

    def __enter__(self) -> _MockCDPServer:
        targets = self._targets

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/json/list":
                    body = json.dumps(targets).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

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


_MOCK_CDP_TARGETS: list[dict[str, object]] = [
    {
        "id": "target-merge-radar",
        "type": "page",
        "title": "Merge Radar",
        "url": "http://127.0.0.1:8765/merge-radar",
        "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/target-merge-radar",
    },
    {
        "id": "target-other",
        "type": "page",
        "title": "Other App",
        "url": "http://127.0.0.1:9999/other",
        "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/target-other",
    },
]


class TestLiveCDPBackend:
    def test_discover_cdp_targets_returns_live_list(self) -> None:
        with _MockCDPServer(_MOCK_CDP_TARGETS) as srv:
            targets = discover_cdp_targets(f"http://127.0.0.1:{srv.port}")
        assert len(targets) == len(_MOCK_CDP_TARGETS)
        assert targets[0]["id"] == "target-merge-radar"
        assert targets[0]["url"] == "http://127.0.0.1:8765/merge-radar"
        assert targets[1]["id"] == "target-other"

    def test_discover_cdp_targets_unreachable_fails_loudly(self) -> None:
        closed_port = _unused_local_port()
        with pytest.raises(RuntimeError, match="unreachable"):
            discover_cdp_targets(f"http://127.0.0.1:{closed_port}")

    def test_build_live_cdp_backend_matches_tab_without_focus_theft(self) -> None:
        with _MockCDPServer(_MOCK_CDP_TARGETS) as srv:
            cdp_manager, cdp_invoker = build_live_cdp_backend(
                f"http://127.0.0.1:{srv.port}",
                origin="http://127.0.0.1:8765",
            )
            dispatcher = HybridDispatcher(cdp_manager=cdp_manager, cdp_invoker=cdp_invoker)
            receipt = dispatcher.dispatch(
                tab="merge-radar",
                target="button:Open",
                origin="http://127.0.0.1:8765",
            )
        assert receipt.ok is False
        assert receipt.route_taken == "unavailable"
        assert receipt.fallback_used is False
        assert receipt.focus_theft_events == 0
        assert receipt.vlm_token_reduction_pct == 0.0
        assert receipt.error is not None
        assert "action transport unavailable" in receipt.error
        assert receipt.details.get("background") is not True

    def test_build_live_cdp_backend_unmatched_tab_fails_loudly(self) -> None:
        with _MockCDPServer(_MOCK_CDP_TARGETS) as srv:
            cdp_manager, cdp_invoker = build_live_cdp_backend(
                f"http://127.0.0.1:{srv.port}",
                origin="http://127.0.0.1:8765",
            )
            dispatcher = HybridDispatcher(cdp_manager=cdp_manager, cdp_invoker=cdp_invoker)
            receipt = dispatcher.dispatch(
                tab="nonexistent-tab",
                target="button:Open",
                origin="http://127.0.0.1:8765",
            )
        assert receipt.ok is False
        assert receipt.route_taken == "unavailable"
        assert receipt.fallback_used is False
        assert receipt.vlm_token_reduction_pct == 0.0
        assert receipt.error is not None
        assert "no live CDP target matched" in receipt.error

    def test_cli_dispatch_live_cdp_unreachable_exits_nonzero(self) -> None:
        closed_port = _unused_local_port()
        proc = subprocess.run(
            [
                sys.executable,
                "scripts/fractalpus_cli.py",
                "cul",
                "dispatch",
                "--tab",
                "merge-radar",
                "--target",
                "button:Open",
                "--cdp-url",
                f"http://127.0.0.1:{closed_port}",
                "--json",
            ],
            cwd=str(REPO_ROOT),
            env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 1
        assert "unreachable" in (proc.stdout + proc.stderr)

    def test_cli_dispatch_live_cdp_mock_server_fails_closed(self) -> None:
        with _MockCDPServer(_MOCK_CDP_TARGETS) as srv:
            proc = subprocess.run(
                [
                    sys.executable,
                    "scripts/fractalpus_cli.py",
                    "cul",
                    "dispatch",
                    "--tab",
                    "merge-radar",
                    "--target",
                    "button:Open",
                    "--origin",
                    "http://127.0.0.1:8765",
                    "--cdp-url",
                    f"http://127.0.0.1:{srv.port}",
                    "--json",
                ],
                cwd=str(REPO_ROOT),
                env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
                capture_output=True,
                text=True,
                check=False,
            )
        assert proc.returncode == 1, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
        payload = json.loads(proc.stdout)
        assert payload["ok"] is False
        assert payload["vlm_token_reduction_pct"] == 0.0
        assert "action transport unavailable" in str(payload.get("error") or "")

    def test_worker_target_not_matched(self) -> None:
        worker_targets: list[dict[str, object]] = [
            {
                "id": "target-worker",
                "type": "worker",
                "title": "Merge Radar Worker",
                "url": "http://127.0.0.1:8765/merge-radar-worker.js",
            }
        ]
        with _MockCDPServer(worker_targets) as srv:
            cdp_manager, cdp_invoker = build_live_cdp_backend(
                f"http://127.0.0.1:{srv.port}",
                origin="http://127.0.0.1:8765",
            )
            dispatcher = HybridDispatcher(cdp_manager=cdp_manager, cdp_invoker=cdp_invoker)
            receipt = dispatcher.dispatch(
                tab="merge-radar",
                target="button:Open",
                origin="http://127.0.0.1:8765",
            )
        assert receipt.ok is False
        assert receipt.error is not None
        assert "no live CDP target matched" in receipt.error
        assert receipt.vlm_token_reduction_pct == 0.0

    def test_nonexistent_button_not_reported_ok(self) -> None:
        with _MockCDPServer(_MOCK_CDP_TARGETS) as srv:
            cdp_manager, cdp_invoker = build_live_cdp_backend(
                f"http://127.0.0.1:{srv.port}",
                origin="http://127.0.0.1:8765",
            )
            dispatcher = HybridDispatcher(cdp_manager=cdp_manager, cdp_invoker=cdp_invoker)
            receipt = dispatcher.dispatch(
                tab="merge-radar",
                target="button:DoesNotExist",
                origin="http://127.0.0.1:8765",
            )
        assert receipt.ok is False
        assert receipt.vlm_token_reduction_pct == 0.0

    def test_registration_failure_not_swallowed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _boom(self: object, *args: object, **kwargs: object) -> None:
            raise RuntimeError("reg boom")

        monkeypatch.setattr(CDPChannelManager, "register_tab", _boom)
        with _MockCDPServer(_MOCK_CDP_TARGETS) as srv:
            with pytest.raises(RuntimeError, match="reg boom"):
                build_live_cdp_backend(
                    f"http://127.0.0.1:{srv.port}",
                    origin="http://127.0.0.1:8765",
                )

    def test_discover_cdp_targets_malformed_json_raises_invalid_response(self) -> None:
        class _BadJSONHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = b"{not-json"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        server = HTTPServer(("127.0.0.1", 0), _BadJSONHandler)
        port = int(server.server_address[1])
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with pytest.raises(RuntimeError, match="invalid response"):
                discover_cdp_targets(f"http://127.0.0.1:{port}")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_cli_native_hwnd_removed(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                "scripts/fractalpus_cli.py",
                "cul",
                "dispatch",
                "--tab",
                "t",
                "--target",
                "button:X",
                "--native-hwnd",
                "123",
            ],
            cwd=str(REPO_ROOT),
            env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0
        assert "unrecognized arguments: --native-hwnd" in (proc.stdout + proc.stderr)

    def test_http_discovery_stub_removed_and_uses_websocket_transport(self) -> None:
        assert not hasattr(hybrid_dispatch_mod, "_HttpDiscoveryCDPTransport")
        with _MockCDPServer(_MOCK_CDP_TARGETS) as srv:
            cdp_manager, _cdp_invoker = build_live_cdp_backend(
                f"http://127.0.0.1:{srv.port}",
                origin="http://127.0.0.1:8765",
            )
        assert isinstance(cdp_manager._transport, WebSocketCDPTransport)
        assert cdp_manager._transport.ws_url == "ws://127.0.0.1:9222/devtools/page/target-merge-radar"
