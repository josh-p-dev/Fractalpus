"""Unit and subprocess tests for org_bus send/rebind durable inbox fallback, retries, and B-01/M261."""
from __future__ import annotations

import argparse
import ast
import contextlib
import http.server
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest
from typing import Any
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
ORG_BUS_PY = SCRIPTS_DIR / "org_bus.py"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import org_bus  # noqa: E402
import org_bus_supervisor  # noqa: E402


def _make_fake_cs_server(send_status: int = 200):
    state: dict[str, Any] = {"calls": []}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            payload = json.loads(raw) if raw else {}
            method = self.path.rsplit("/", 1)[-1]
            state["calls"].append({"method": method, "payload": payload})
            if method == "SendMessage":
                if send_status == 200:
                    self._send_json(200, {"ok": True})
                else:
                    self._send_json(send_status, {"error": f"SendMessage status {send_status}"})
                return
            self._send_json(404, {"error": f"unknown method {method}"})

        def _send_json(self, code: int, body: dict[str, Any]) -> None:
            data = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"127.0.0.1:{port}", state


def _send_args(**overrides: Any) -> argparse.Namespace:
    base: dict[str, Any] = {
        "cid_pos": "",
        "conversation_id": "",
        "msg": "",
        "message": "",
        "dry_run": False,
    }
    base.update(overrides)
    return argparse.Namespace(**base)


def _rebind_args(**overrides: Any) -> argparse.Namespace:
    base: dict[str, Any] = {
        "manifest": "",
        "parent_cid": "",
        "from_parent": "",
        "to_parent": "",
        "out_manifest": "",
        "dry_run": False,
        "no_notify": False,
        "only_live": False,
        "exclude": [],
        "shifts_dir": "",
        "repo_root": "",
        "slot": "",
    }
    base.update(overrides)
    return argparse.Namespace(**base)


class TestOrgBusSendRebind(unittest.TestCase):
    def _build_rebind_fixture(self, root: pathlib.Path) -> dict[str, pathlib.Path]:
        shifts_dir = root / "shifts"
        shifts_dir.mkdir(parents=True, exist_ok=True)
        card_path = shifts_dir / "cid-child-1.json"
        card_path.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "conversation_id": "cid-child-1",
                    "slot": "slot_a",
                    "level": "L2",
                    "role": "builder",
                    "parent_conversation_id": "cid-parent-old",
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        manifest_path = root / "manifest.json"
        manifest_path.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "project_id": "proj-1",
                    "parent_conversation_id": "cid-parent-old",
                    "shifts_dir": str(shifts_dir),
                    "conversations": [
                        {
                            "slot": "slot_a",
                            "conversation_id": "cid-child-1",
                            "level": "L2",
                            "role": "builder",
                            "status": "active",
                            "parent_conversation_id": "cid-parent-old",
                            "card_path": str(card_path),
                        }
                    ],
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        return {
            "shifts_dir": shifts_dir,
            "card": card_path,
            "manifest": manifest_path,
        }

    # --- M261-1: call_cs 404, send_conversation_message, durable inbox ---

    def test_call_cs_http_404_raises_runtime_error(self) -> None:
        server, addr, _state = _make_fake_cs_server(send_status=404)
        try:
            env = {
                "ANTIGRAVITY_LS_ADDRESS": addr,
                "ANTIGRAVITY_CSRF_TOKEN": "test-csrf",
            }
            with mock.patch.dict(os.environ, env, clear=False):
                with self.assertRaises(RuntimeError) as ctx:
                    org_bus.call_cs(
                        "SendMessage",
                        {"conversationId": "cid-404", "message": [{"text": "ping"}]},
                        timeout=5.0,
                    )
            self.assertIn("HTTP 404", str(ctx.exception))
        finally:
            server.shutdown()
            server.server_close()

    def test_send_conversation_message_404_fallback_and_read_durable_inbox(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            inbox_dir = pathlib.Path(td) / "inbox"
            captured_kwargs: dict[str, Any] = {}

            def fake_call_cs(method: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
                captured_kwargs["method"] = method
                captured_kwargs["payload"] = payload
                captured_kwargs["kwargs"] = kwargs
                raise RuntimeError("ConversationService/SendMessage HTTP 404: not found")

            with mock.patch.object(org_bus, "call_cs", side_effect=fake_call_cs):
                receipt = org_bus.send_conversation_message(
                    "cid-404",
                    "hello durable",
                    timeout=5.0,
                    inbox_dir=inbox_dir,
                )

            self.assertEqual(captured_kwargs["method"], "SendMessage")
            self.assertEqual(captured_kwargs["kwargs"].get("timeout"), 5.0)
            self.assertIs(receipt["sent"], False)
            self.assertEqual(receipt["transport"], "durable_inbox")
            self.assertEqual(receipt["http_status"], 404)
            self.assertIs(receipt["fallback_used"], True)
            self.assertIs(receipt["queued"], True)
            sentinel_path = pathlib.Path(receipt["inbox_path"])
            self.assertTrue(sentinel_path.is_file())

            # Peek without marking delivered
            queued = org_bus.read_durable_inbox("cid-404", inbox_dir=inbox_dir, mark_seen=False)
            self.assertEqual(len(queued), 1)
            self.assertEqual(queued[0]["conversation_id"], "cid-404")
            self.assertEqual(queued[0]["message"], "hello durable")
            self.assertEqual(queued[0]["status"], "queued")

            # Mark seen updates sentinel status to "delivered"
            delivered = org_bus.read_durable_inbox("cid-404", inbox_dir=inbox_dir, mark_seen=True)
            self.assertEqual(len(delivered), 1)
            persisted = json.loads(sentinel_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["status"], "delivered")

            # Subsequent read returns no queued items
            self.assertEqual(org_bus.read_durable_inbox("cid-404", inbox_dir=inbox_dir), [])

    # --- M261-1: cmd_send ---

    def test_cmd_send_dry_run_exits_zero(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = org_bus.cmd_send(_send_args(conversation_id="cid-1", msg="hello", dry_run=True))
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertIs(data["dry_run"], True)
        self.assertIs(data["sent"], False)
        self.assertEqual(data["transport"], "dry_run")
        self.assertIsNone(data["http_status"])
        self.assertIs(data["fallback_used"], False)

    def test_cmd_send_live_200_exits_zero(self) -> None:
        buf = io.StringIO()
        with mock.patch.object(org_bus, "call_cs", return_value={"ok": True}):
            with contextlib.redirect_stdout(buf):
                rc = org_bus.cmd_send(_send_args(conversation_id="cid-200", msg="hi"))
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertIs(data["sent"], True)
        self.assertEqual(data["transport"], "rpc:SendMessage")
        self.assertEqual(data["http_status"], 200)
        self.assertIs(data["fallback_used"], False)

    def test_cmd_send_http_404_exits_one_with_stderr_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            inbox_dir = pathlib.Path(td) / "inbox"
            err_buf = io.StringIO()
            with mock.patch.dict(os.environ, {"FRACTALPUS_BUS_INBOX_DIR": str(inbox_dir)}, clear=False):
                with mock.patch.object(
                    org_bus,
                    "call_cs",
                    side_effect=RuntimeError("ConversationService/SendMessage HTTP 404: missing"),
                ):
                    with contextlib.redirect_stderr(err_buf):
                        rc = org_bus.cmd_send(_send_args(conversation_id="cid-404", msg="wake up"))
            self.assertEqual(rc, 1)
            data = json.loads(err_buf.getvalue())
            self.assertIs(data["sent"], False)
            self.assertEqual(data["transport"], "durable_inbox")
            self.assertEqual(data["http_status"], 404)
            self.assertIs(data["fallback_used"], True)
            self.assertIs(data["queued"], True)

    def test_cmd_send_invalid_missing_conflicting_args_exit_two(self) -> None:
        cases = [
            _send_args(msg="hi"),  # missing cid
            _send_args(cid_pos="a", conversation_id="b", msg="hi"),  # conflicting cids
            _send_args(conversation_id="a", msg="one", message="two"),  # conflicting messages
            _send_args(conversation_id="a", msg="   "),  # empty message
        ]
        for ns in cases:
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc = org_bus.cmd_send(ns)
            self.assertEqual(rc, 2, f"expected exit 2 for {ns}")

    # --- M261-1: rebind_children & cmd_rebind ---

    def test_rebind_children_and_cmd_rebind_http_404_notify_errors_and_manifest_committed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fx = self._build_rebind_fixture(root)
            inbox_dir = root / "inbox"

            with mock.patch.dict(os.environ, {"FRACTALPUS_BUS_INBOX_DIR": str(inbox_dir)}, clear=False):
                with mock.patch.object(
                    org_bus,
                    "call_cs",
                    side_effect=RuntimeError("ConversationService/SendMessage HTTP 404: endpoint gone"),
                ):
                    res, rc = org_bus.rebind_children(
                        manifest_path=fx["manifest"],
                        new_parent_cid="cid-parent-new",
                    )

            self.assertEqual(rc, 1)
            self.assertEqual(len(res["notify_errors"]), 1)
            err = res["notify_errors"][0]
            self.assertEqual(err["transport"], "durable_inbox")
            self.assertEqual(err["http_status"], 404)
            self.assertIs(err["fallback_used"], True)
            self.assertIs(err["queued"], True)

            # Manifest write remains committed atomically despite notify failure
            manifest_after = json.loads(fx["manifest"].read_text(encoding="utf-8"))
            self.assertEqual(manifest_after["parent_conversation_id"], "cid-parent-new")
            self.assertEqual(manifest_after["conversations"][0]["parent_conversation_id"], "cid-parent-new")

            # cmd_rebind parity
            fx2 = self._build_rebind_fixture(root / "cli_case")
            out_buf = io.StringIO()
            with mock.patch.dict(os.environ, {"FRACTALPUS_BUS_INBOX_DIR": str(inbox_dir)}, clear=False):
                with mock.patch.object(
                    org_bus,
                    "call_cs",
                    side_effect=RuntimeError("ConversationService/SendMessage HTTP 404: endpoint gone"),
                ):
                    with contextlib.redirect_stdout(out_buf):
                        cli_rc = org_bus.cmd_rebind(
                            _rebind_args(manifest=str(fx2["manifest"]), parent_cid="cid-parent-cli")
                        )
            self.assertEqual(cli_rc, 1)
            cli_res = json.loads(out_buf.getvalue())
            self.assertEqual(cli_res["notify_errors"][0]["transport"], "durable_inbox")
            self.assertEqual(cli_res["notify_errors"][0]["http_status"], 404)
            self.assertIs(cli_res["notify_errors"][0]["fallback_used"], True)
            self.assertIs(cli_res["notify_errors"][0]["queued"], True)

    def test_rebind_children_http_200_enriches_rebound_receipts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fx = self._build_rebind_fixture(pathlib.Path(td))
            with mock.patch.object(org_bus, "call_cs", return_value={"ok": True}):
                res, rc = org_bus.rebind_children(
                    manifest_path=fx["manifest"],
                    new_parent_cid="cid-parent-new",
                )
            self.assertEqual(rc, 0)
            self.assertEqual(res["notify_errors"], [])
            self.assertEqual(len(res["rebound"]), 1)
            item = res["rebound"][0]
            self.assertEqual(item["transport"], "rpc:SendMessage")
            self.assertEqual(item["http_status"], 200)
            self.assertIs(item["fallback_used"], False)

    # --- M261-2: _atomic_write_json PermissionError retry ---

    def test_atomic_write_json_retries_permission_error_and_leaves_no_tmp(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = pathlib.Path(td) / "state.json"
            real_replace = os.replace
            attempts = {"n": 0}

            def flaky_replace(src: str, dst: str) -> None:
                attempts["n"] += 1
                if attempts["n"] <= 2:
                    raise PermissionError("simulated AV lock")
                real_replace(src, dst)

            with mock.patch.object(org_bus.os, "replace", side_effect=flaky_replace), mock.patch.object(
                org_bus.time, "sleep"
            ):
                org_bus._atomic_write_json(target, {"ok": True, "attempt": 3})

            self.assertEqual(attempts["n"], 3)
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"ok": True, "attempt": 3})
            leftovers = [p.name for p in pathlib.Path(td).iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftovers, [])

    # --- M261-3: strict bool activated_live validation ---

    def test_activated_live_rejects_int_values(self) -> None:
        for bad_val in (1, 0):
            errs = org_bus._validate_honesty_fields({"activated_live": bad_val})
            self.assertTrue(
                any("invalid_activated_live" in e for e in errs),
                f"expected invalid_activated_live for {bad_val!r}, got {errs}",
            )

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            deliv = root / "deliverable.md"
            deliv.write_text("# deliverable\n", encoding="utf-8")
            for bad_val in (1, 0):
                done_file = root / f"DONE_{bad_val}.json"
                done_file.write_text(
                    json.dumps(
                        {
                            "slot": "slot_x",
                            "status": "completed",
                            "conversation_id": "cid-x",
                            "deliverable_path": str(deliv),
                            "completed_utc": "2026-12-20T00:00:00Z",
                            "activated_live": bad_val,
                        }
                    ),
                    encoding="utf-8",
                )
                report = org_bus.validate_done_sentinel(done_file)
                self.assertIs(report["valid"], False)
                self.assertTrue(
                    any("invalid_activated_live" in e for e in report["errors"]),
                    f"expected invalid_activated_live for {bad_val!r}, got {report['errors']}",
                )

    # --- B-01: org_bus validate --kind done with jev.live_hooks.done_audit=true ---

    def test_validate_done_with_jev_done_audit_does_not_crash_on_datetime(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            deliv = root / "deliverable.md"
            deliv.write_text("# deliverable\n", encoding="utf-8")
            done_file = root / "DONE.json"
            done_file.write_text(
                json.dumps(
                    {
                        "slot": "slot_b01",
                        "status": "completed",
                        "conversation_id": "cid-b01",
                        "deliverable_path": str(deliv),
                        "completed_utc": "2026-12-20T00:00:00Z",
                        "activated_live": True,
                    }
                ),
                encoding="utf-8",
            )
            cfg_file = root / "fractalpus.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "jev": {
                            "live_hooks": {
                                "done_audit": True,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            # Stub jev_adapter / jev_gates and pre-load them into sys.modules before
            # running org_bus.py (since org_bus.py inserts scripts/ at sys.path[0],
            # which would otherwise shadow stub_dir on PYTHONPATH).
            stub_dir = root / "stubs"
            stub_dir.mkdir()
            stub_marker = root / "stub_called.txt"
            marker_repr = repr(str(stub_marker))
            (stub_dir / "jev_adapter.py").write_text(
                "import pathlib\n"
                "def compute_judgment_cache_key(*args, **kwargs):\n"
                f"    with open({marker_repr}, 'a', encoding='utf-8') as f:\n"
                "        f.write('jev_adapter:compute_judgment_cache_key\\n')\n"
                "    return 'stub-key'\n",
                encoding="utf-8",
            )
            (stub_dir / "jev_gates.py").write_text(
                "def audit_done_receipt(*args, **kwargs):\n"
                f"    with open({marker_repr}, 'a', encoding='utf-8') as f:\n"
                "        f.write('jev_gates:audit_done_receipt\\n')\n"
                "    return {'status': 'ok', 'verdict': 'pass'}\n",
                encoding="utf-8",
            )

            env = os.environ.copy()
            env["FRACTALPUS_CONFIG"] = str(cfg_file)
            wrapper_code = (
                "import runpy, sys\n"
                f"sys.path.insert(0, {str(stub_dir)!r})\n"
                "import jev_adapter, jev_gates\n"
                "sys.modules['jev_adapter'] = jev_adapter\n"
                "sys.modules['jev_gates'] = jev_gates\n"
                f"sys.argv = [{str(ORG_BUS_PY)!r}, 'validate', '--kind', 'done', '--file', {str(done_file)!r}]\n"
                f"runpy.run_path({str(ORG_BUS_PY)!r}, run_name='__main__')\n"
            )

            proc = subprocess.run(
                [sys.executable, "-B", "-c", wrapper_code],
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertNotIn("AttributeError", proc.stderr)
            self.assertTrue(stub_marker.exists(), f"stubs were not invoked; stdout={proc.stdout}\nstderr={proc.stderr}")
            marker_text = stub_marker.read_text(encoding="utf-8")
            self.assertIn("jev_gates:audit_done_receipt", marker_text)
            out = json.loads(proc.stdout)
            self.assertIs(out["valid"], True)


class TestOrgBusSupervisorWatchLocalFirst(unittest.TestCase):
    """P0 amendment tests for local-first cmd_watch, wake modes, idempotency, and inbox peek."""

    @staticmethod
    def _watch_args(**overrides: Any) -> argparse.Namespace:
        base: dict[str, Any] = {
            "manifest": "",
            "registry_json": "",
            "slots": "",
            "wake_mode": "any",
            "interval": 15.0,
            "max_wait": 120.0,
            "swarm_idle_grace": 900.0,
            "shifts_dir": "",
            "only_done": False,
            "include_retired": False,
            "max_restarts": 0,
            "stall_seconds": 300.0,
            "loop_threshold": 3,
            "ring_buffer_size": 12,
            "events_out": "",
        }
        base.update(overrides)
        return argparse.Namespace(**base)

    @staticmethod
    def _write_manifest(
        root: pathlib.Path,
        count: int,
        *,
        done_indices: set[int] | None = None,
        parent_cid: str = "cid-parent-1",
    ) -> tuple[pathlib.Path, list[dict[str, Any]]]:
        done_set = done_indices or set()
        entries: list[dict[str, Any]] = []
        for idx in range(count):
            slot = f"slot_{idx}"
            cid = f"cid-{idx}"
            out_dir = root / slot
            out_dir.mkdir(parents=True, exist_ok=True)
            dp = out_dir / "DONE.json"
            if idx in done_set:
                dp.write_text(
                    json.dumps(
                        {
                            "slot": slot,
                            "status": "completed",
                            "conversation_id": cid,
                            "deliverable_path": str(out_dir / "deliverable.md"),
                            "completed_utc": "2026-12-20T00:00:00Z",
                        }
                    ),
                    encoding="utf-8",
                )
            entries.append(
                {
                    "slot": slot,
                    "conversation_id": cid,
                    "parent_conversation_id": parent_cid,
                    "status": "active",
                    "done_sentinel": str(dp),
                    "output_dir": str(out_dir),
                }
            )
        manifest_path = root / "manifest.json"
        manifest_path.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "project_id": "proj-watch",
                    "parent_conversation_id": parent_cid,
                    "conversations": entries,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        return manifest_path, entries

    @staticmethod
    def _parse_settled_line(stdout_text: str, marker: str) -> list[tuple[str, str, str]]:
        for line in stdout_text.splitlines():
            if marker in line:
                _, _, tail = line.partition(marker)
                parsed = ast.literal_eval(tail.strip())
                if isinstance(parsed, list):
                    return parsed
        raise AssertionError(f"Marker {marker!r} not found in stdout:\n{stdout_text}")

    # 1. --wake-mode any across (1, 0), (8, 0), (8, 7), (40, 39)
    def test_wake_mode_any_local_first_zero_state_rpcs(self) -> None:
        cases = [(1, 0), (8, 0), (8, 7), (40, 39)]
        for total_slots, done_idx in cases:
            with self.subTest(total_slots=total_slots, done_idx=done_idx):
                with tempfile.TemporaryDirectory() as td:
                    root = pathlib.Path(td)
                    manifest, _entries = self._write_manifest(
                        root,
                        total_slots,
                        done_indices={done_idx},
                    )
                    clock = {"now": 0.0}
                    state_calls: list[str] = []
                    hits: list[tuple[str, float]] = []

                    def advance(dt: float) -> None:
                        clock["now"] += dt

                    def slow_state_fn(cid: str) -> str:
                        state_calls.append(cid)
                        advance(2.0)
                        return "RUNNING"

                    def probe_done_fn(
                        dp: pathlib.Path,
                        *,
                        expected_cid: str,
                        expected_slot: str,
                    ) -> tuple[bool, str]:
                        ok, st = org_bus_supervisor._default_check_done_minimal(
                            dp,
                            expected_cid=expected_cid,
                            expected_slot=expected_slot,
                        )
                        if ok:
                            hits.append((expected_slot, clock["now"]))
                        return ok, st

                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        rc = org_bus_supervisor.cmd_watch(
                            self._watch_args(manifest=str(manifest), wake_mode="any", interval=15.0, max_wait=60.0),
                            get_conv_state_fn=slow_state_fn,
                            check_done_fn=probe_done_fn,
                            sleep_fn=advance,
                            monotonic_fn=lambda: clock["now"],
                        )
                    return_seconds = clock["now"]
                    first_seen_seconds = hits[0][1] if hits else -1.0
                    self.assertEqual(rc, 0, f"stdout={buf.getvalue()}")
                    self.assertEqual(len(state_calls), 0, f"unexpected state RPCs: {state_calls}")
                    self.assertEqual(first_seen_seconds, 0.0)
                    self.assertEqual(return_seconds, 0.0)
                    settled = self._parse_settled_line(buf.getvalue(), "[WAKE_ANY] Settled:")
                    self.assertEqual(settled, [(f"slot_{done_idx}", f"cid-{done_idx}", "DONE")])

    # 2. Arriving mid-RPC (--wake-mode any)
    def test_wake_mode_any_arriving_mid_rpc_returns_early(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            manifest, entries = self._write_manifest(root, 8, done_indices=set())
            slot7 = entries[7]
            slot7_dp = pathlib.Path(slot7["done_sentinel"])
            clock = {"now": 0.0}
            state_calls: list[str] = []

            def advance(dt: float) -> None:
                clock["now"] += dt

            def state_fn(cid: str) -> str:
                state_calls.append(cid)
                advance(2.0)
                if cid == "cid-0" and not slot7_dp.is_file():
                    slot7_dp.write_text(
                        json.dumps(
                            {
                                "slot": slot7["slot"],
                                "status": "completed",
                                "conversation_id": slot7["conversation_id"],
                                "deliverable_path": str(pathlib.Path(slot7["output_dir"]) / "deliverable.md"),
                                "completed_utc": "2026-12-20T00:00:00Z",
                            }
                        ),
                        encoding="utf-8",
                    )
                return "RUNNING"

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = org_bus_supervisor.cmd_watch(
                    self._watch_args(manifest=str(manifest), wake_mode="any", interval=15.0, max_wait=60.0),
                    get_conv_state_fn=state_fn,
                    sleep_fn=advance,
                    monotonic_fn=lambda: clock["now"],
                )
            self.assertEqual(rc, 0, f"stdout={buf.getvalue()}")
            self.assertLessEqual(
                len(state_calls),
                2,
                f"expected early exit after slot 0 RPC, got {len(state_calls)} calls: {state_calls}",
            )
            settled = self._parse_settled_line(buf.getvalue(), "[WAKE_ANY] Settled:")
            self.assertEqual(settled, [("slot_7", "cid-7", "DONE")])

    # 3. Stale CID rejection
    def test_wake_mode_any_rejects_stale_cid_and_times_out(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            manifest, entries = self._write_manifest(root, 1, done_indices=set())
            dp = pathlib.Path(entries[0]["done_sentinel"])
            dp.write_text(
                json.dumps(
                    {
                        "slot": "slot_0",
                        "status": "completed",
                        "conversation_id": "cid-wrong-stale",
                        "deliverable_path": str(root / "slot_0" / "deliverable.md"),
                        "completed_utc": "2026-12-20T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            clock = {"now": 0.0}

            def advance(dt: float) -> None:
                clock["now"] += dt

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = org_bus_supervisor.cmd_watch(
                    self._watch_args(
                        manifest=str(manifest),
                        wake_mode="any",
                        interval=15.0,
                        max_wait=45.0,
                        only_done=True,
                    ),
                    get_conv_state_fn=lambda _cid: "RUNNING",
                    sleep_fn=advance,
                    monotonic_fn=lambda: clock["now"],
                )
            self.assertEqual(rc, 2, f"expected timeout exit 2, stdout={buf.getvalue()}")
            self.assertIn("STALE_DONE", buf.getvalue())

    # 4. Duplicate delivery & lost-ACK recovery
    def test_duplicate_delivery_and_lost_ack_recovery_single_settled_entry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            inbox_dir = root / "inbox"
            manifest, entries = self._write_manifest(root, 1, done_indices={0})
            slot = entries[0]["slot"]
            cid = entries[0]["conversation_id"]

            # Simulate lost-ACK send falling back to durable inbox twice
            with mock.patch.object(
                org_bus,
                "call_cs",
                side_effect=RuntimeError("ConversationService/SendMessage HTTP 404: missing"),
            ):
                r1 = org_bus.send_conversation_message(cid, "done ping 1", inbox_dir=inbox_dir)
                r2 = org_bus.send_conversation_message(cid, "done ping 2", inbox_dir=inbox_dir)
            self.assertEqual(r1["transport"], "durable_inbox")
            self.assertEqual(r2["transport"], "durable_inbox")

            # Watcher run 1 & restarted watcher run 2 seeing the exact same DONE.json
            settled_runs: list[list[tuple[str, str, str]]] = []
            for _run in range(2):
                clock = {"now": 0.0}
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = org_bus_supervisor.cmd_watch(
                        self._watch_args(manifest=str(manifest), wake_mode="any", interval=5.0, max_wait=30.0),
                        get_conv_state_fn=lambda _cid: "RUNNING",
                        sleep_fn=lambda dt: clock.__setitem__("now", clock["now"] + dt),
                        monotonic_fn=lambda: clock["now"],
                    )
                self.assertEqual(rc, 0, f"stdout={buf.getvalue()}")
                settled = self._parse_settled_line(buf.getvalue(), "[WAKE_ANY] Settled:")
                self.assertEqual(len(settled), 1)
                self.assertEqual(settled[0], (slot, cid, "DONE"))
                keys = [(s, c) for s, c, _ in settled]
                self.assertEqual(len(keys), len(set(keys)))
                settled_runs.append(settled)

            self.assertEqual(settled_runs[0], settled_runs[1])

    # 5. Parent rotation & restart (1 logical effect)
    def test_parent_rotation_and_restart_single_logical_completion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            shifts_dir = root / "shifts"
            shifts_dir.mkdir(parents=True, exist_ok=True)
            out_dir = root / "slot_a"
            out_dir.mkdir(parents=True, exist_ok=True)
            dp = out_dir / "DONE.json"
            card_path = shifts_dir / "cid-child-old.json"
            card_path.write_text(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "conversation_id": "cid-child-old",
                        "slot": "slot_a",
                        "level": "L2",
                        "role": "builder",
                        "parent_conversation_id": "cid-parent-old",
                        "done_sentinel": str(dp),
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            manifest_path = root / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "project_id": "proj-rot",
                        "parent_conversation_id": "cid-parent-old",
                        "shifts_dir": str(shifts_dir),
                        "conversations": [
                            {
                                "slot": "slot_a",
                                "conversation_id": "cid-child-old",
                                "level": "L2",
                                "role": "builder",
                                "status": "active",
                                "parent_conversation_id": "cid-parent-old",
                                "card_path": str(card_path),
                                "done_sentinel": str(dp),
                                "output_dir": str(out_dir),
                            }
                        ],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

            with mock.patch.object(org_bus, "call_cs", return_value={"ok": True}):
                rebind_res, rebind_rc = org_bus.rebind_children(
                    manifest_path=manifest_path,
                    new_parent_cid="cid-parent-new",
                )
            self.assertEqual(rebind_rc, 0, f"rebind_res={rebind_res}")
            self.assertEqual(
                json.loads(manifest_path.read_text(encoding="utf-8"))["parent_conversation_id"],
                "cid-parent-new",
            )

            clock = {"now": 0.0}
            restart_calls: list[tuple[str, str, str]] = []

            def advance(dt: float) -> None:
                clock["now"] += dt

            def fake_restart_fn(entry: dict[str, Any], reason: str) -> str:
                new_cid = "cid-child-new"
                restart_calls.append((entry["slot"], entry["conversation_id"], reason))
                dp.write_text(
                    json.dumps(
                        {
                            "slot": entry["slot"],
                            "status": "completed",
                            "conversation_id": new_cid,
                            "deliverable_path": str(out_dir / "deliverable.md"),
                            "completed_utc": "2026-12-20T00:00:00Z",
                        }
                    ),
                    encoding="utf-8",
                )
                return new_cid

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = org_bus_supervisor.cmd_watch(
                    self._watch_args(
                        manifest=str(manifest_path),
                        wake_mode="all",
                        interval=10.0,
                        max_wait=120.0,
                        only_done=False,
                        max_restarts=1,
                        shifts_dir=str(shifts_dir),
                    ),
                    get_conv_state_fn=lambda _cid: "IDLE",
                    has_recent_activity_fn=lambda *_args, **_kwargs: False,
                    active_children_fn=lambda *_args, **_kwargs: [],
                    restart_fn=fake_restart_fn,
                    sleep_fn=advance,
                    monotonic_fn=lambda: clock["now"],
                )
            self.assertEqual(rc, 0, f"stdout={buf.getvalue()}")
            self.assertEqual(len(restart_calls), 1)
            self.assertEqual(restart_calls[0], ("slot_a", "cid-child-old", "IDLE_NO_DONE"))
            settled = self._parse_settled_line(buf.getvalue(), "All 1 conversations verified DONE:")
            self.assertEqual(settled, [("slot_a", "cid-child-new", "DONE")])

    # 6. --wake-mode all (all done + mixed)
    def test_wake_mode_all_skips_state_rpc_for_done_slots(self) -> None:
        # Subcase A: all slots already have valid DONE.json -> 0 state RPCs
        with tempfile.TemporaryDirectory() as td:
            manifest, _entries = self._write_manifest(pathlib.Path(td), 3, done_indices={0, 1, 2})
            state_calls: list[str] = []
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = org_bus_supervisor.cmd_watch(
                    self._watch_args(manifest=str(manifest), wake_mode="all", interval=5.0, max_wait=30.0),
                    get_conv_state_fn=lambda cid: (state_calls.append(cid) or "RUNNING"),
                    sleep_fn=lambda _dt: None,
                    monotonic_fn=lambda: 0.0,
                )
            self.assertEqual(rc, 0, f"stdout={buf.getvalue()}")
            self.assertEqual(state_calls, [])

        # Subcase B: mixed (slot 0 done, slot 1 pending) -> skips state_fn for slot 0
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            manifest, entries = self._write_manifest(root, 2, done_indices={0})
            slot1_dp = pathlib.Path(entries[1]["done_sentinel"])
            clock = {"now": 0.0}
            state_calls = []

            def state_fn(cid: str) -> str:
                state_calls.append(cid)
                if cid == "cid-1":
                    slot1_dp.write_text(
                        json.dumps(
                            {
                                "slot": "slot_1",
                                "status": "completed",
                                "conversation_id": "cid-1",
                                "deliverable_path": str(root / "slot_1" / "deliverable.md"),
                                "completed_utc": "2026-12-20T00:00:00Z",
                            }
                        ),
                        encoding="utf-8",
                    )
                return "RUNNING"

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = org_bus_supervisor.cmd_watch(
                    self._watch_args(manifest=str(manifest), wake_mode="all", interval=5.0, max_wait=30.0),
                    get_conv_state_fn=state_fn,
                    sleep_fn=lambda dt: clock.__setitem__("now", clock["now"] + dt),
                    monotonic_fn=lambda: clock["now"],
                )
            self.assertEqual(rc, 0, f"stdout={buf.getvalue()}")
            self.assertNotIn("cid-0", state_calls)
            self.assertIn("cid-1", state_calls)

    # 7. Org bus inbox wake peek helper
    def test_inbox_wake_peek_helper_preserves_queued_status(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            inbox_dir = root / "inbox"
            dp = root / "DONE.json"
            sentinel_path = org_bus.write_durable_inbox_sentinel(
                "cid-inbox-1",
                "wake me up",
                error="ConversationService/SendMessage HTTP 404: missing",
                http_status=404,
                inbox_dir=inbox_dir,
            )

            with mock.patch.dict(os.environ, {"FRACTALPUS_BUS_INBOX_DIR": str(inbox_dir)}, clear=False):
                peeked = org_bus.check_durable_inbox_wake("cid-inbox-1")
                self.assertEqual(len(peeked), 1)
                self.assertEqual(peeked[0]["status"], "queued")
                self.assertEqual(peeked[0]["message"], "wake me up")

                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    done_ok, reason = org_bus._check_matching_done_sentinel_with_inbox(
                        dp,
                        expected_cid="cid-inbox-1",
                        expected_slot="slot_inbox",
                    )

            self.assertIs(done_ok, False)
            self.assertEqual(reason, "missing")
            self.assertIn("[watch] durable_inbox wake queued", buf.getvalue())
            persisted = json.loads(sentinel_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["status"], "queued")

    # 8. Finding #8: shared slot with distinct cids must not collide
    def test_shared_slot_distinct_cids_wake_all_and_no_state_collision(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            dir_a = root / "worker_a"
            dir_b = root / "worker_b"
            dir_a.mkdir(parents=True, exist_ok=True)
            dir_b.mkdir(parents=True, exist_ok=True)
            dp_a = dir_a / "DONE.json"
            dp_b = dir_b / "DONE.json"
            dp_a.write_text(
                json.dumps(
                    {
                        "slot": "worker",
                        "status": "completed",
                        "conversation_id": "cid-a",
                        "deliverable_path": str(dir_a / "deliverable.md"),
                        "completed_utc": "2026-12-20T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            manifest_path = root / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "project_id": "proj-shared-slot",
                        "parent_conversation_id": "cid-parent-1",
                        "conversations": [
                            {
                                "slot": "worker",
                                "conversation_id": "cid-a",
                                "parent_conversation_id": "cid-parent-1",
                                "status": "active",
                                "done_sentinel": str(dp_a),
                                "output_dir": str(dir_a),
                            },
                            {
                                "slot": "worker",
                                "conversation_id": "cid-b",
                                "parent_conversation_id": "cid-parent-1",
                                "status": "active",
                                "done_sentinel": str(dp_b),
                                "output_dir": str(dir_b),
                            },
                        ],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

            # Subcase A: only cid-a has DONE.json -> wake_mode="all" must time out (exit 2), NOT 0
            clock = {"now": 0.0}
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = org_bus_supervisor.cmd_watch(
                    self._watch_args(
                        manifest=str(manifest_path),
                        wake_mode="all",
                        interval=5.0,
                        max_wait=15.0,
                        only_done=True,
                    ),
                    get_conv_state_fn=lambda _cid: "RUNNING",
                    sleep_fn=lambda dt: clock.__setitem__("now", clock["now"] + dt),
                    monotonic_fn=lambda: clock["now"],
                )
            self.assertEqual(rc, 2, f"expected timeout exit 2, stdout={buf.getvalue()}")

            # Subcase B: both cid-a and cid-b have valid DONE.json -> wake_mode="all" returns 0
            dp_b.write_text(
                json.dumps(
                    {
                        "slot": "worker",
                        "status": "completed",
                        "conversation_id": "cid-b",
                        "deliverable_path": str(dir_b / "deliverable.md"),
                        "completed_utc": "2026-12-20T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            clock = {"now": 0.0}
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = org_bus_supervisor.cmd_watch(
                    self._watch_args(
                        manifest=str(manifest_path),
                        wake_mode="all",
                        interval=5.0,
                        max_wait=15.0,
                        only_done=True,
                    ),
                    get_conv_state_fn=lambda _cid: "RUNNING",
                    sleep_fn=lambda dt: clock.__setitem__("now", clock["now"] + dt),
                    monotonic_fn=lambda: clock["now"],
                )
            self.assertEqual(rc, 0, f"expected exit 0 once both DONE, stdout={buf.getvalue()}")

            # Subcase C: seen_running / idle_streaks must not bleed across shared slot
            dp_a.unlink()
            dp_b.unlink()
            polls = {"cid-a": 0, "cid-b": 0}
            restart_calls: list[tuple[str, str, str]] = []

            def state_fn(cid: str) -> str:
                polls[cid] += 1
                if cid == "cid-a":
                    # cid-a sees RUNNING first, then IDLE -> should trigger IDLE_NO_DONE at elapsed=15s
                    return "RUNNING" if polls[cid] == 1 else "IDLE"
                # cid-b stays IDLE the entire time without ever seeing RUNNING
                return "IDLE"

            clock = {"now": 0.0}
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = org_bus_supervisor.cmd_watch(
                    self._watch_args(
                        manifest=str(manifest_path),
                        wake_mode="all",
                        interval=5.0,
                        max_wait=55.0,
                        only_done=False,
                        max_restarts=0,
                    ),
                    get_conv_state_fn=state_fn,
                    has_recent_activity_fn=lambda *_args, **_kwargs: False,
                    active_children_fn=lambda *_args, **_kwargs: [],
                    sleep_fn=lambda dt: clock.__setitem__("now", clock["now"] + dt),
                    monotonic_fn=lambda: clock["now"],
                )
            # cid-a sets seen_running=True on poll 0 (elapsed=0s), so it hits 3 idle ticks
            # and settles IDLE_NO_DONE at elapsed=15s. cid-b never sees RUNNING, so it must
            # NOT inherit cid-a's seen_running / idle_streaks state and stays `working` at 15s.
            stdout_text = buf.getvalue()
            self.assertEqual(rc, 3, f"stdout={stdout_text}")
            self.assertIn(
                "worker:IDLE/IDLE_NO_DONE | worker:IDLE/working",
                stdout_text,
                f"expected cid-a IDLE_NO_DONE while cid-b still working, stdout={stdout_text}",
            )

    # 9. Finding #9: mid-RPC DONE.json written during decisive IDLE RPC under wake_mode="all"
    def test_wake_mode_all_mid_rpc_done_on_third_idle_returns_zero_without_restart(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            manifest_path, entries = self._write_manifest(root, 1, done_indices=set())
            entry = entries[0]
            dp = pathlib.Path(entry["done_sentinel"])
            idle_calls = {"n": 0}
            restart_calls: list[tuple[str, str, str]] = []

            def state_fn(cid: str) -> str:
                idle_calls["n"] += 1
                if idle_calls["n"] == 3:
                    dp.write_text(
                        json.dumps(
                            {
                                "slot": entry["slot"],
                                "status": "completed",
                                "conversation_id": cid,
                                "deliverable_path": str(pathlib.Path(entry["output_dir"]) / "deliverable.md"),
                                "completed_utc": "2026-12-20T00:00:00Z",
                            }
                        ),
                        encoding="utf-8",
                    )
                return "IDLE"

            def restart_fn(e: dict[str, Any], reason: str) -> str:
                restart_calls.append((e["slot"], e["conversation_id"], reason))
                return "cid-should-not-happen"

            clock = {"now": 0.0}
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = org_bus_supervisor.cmd_watch(
                    self._watch_args(
                        manifest=str(manifest_path),
                        wake_mode="all",
                        interval=5.0,
                        max_wait=60.0,
                        only_done=False,
                        max_restarts=1,
                    ),
                    get_conv_state_fn=state_fn,
                    has_recent_activity_fn=lambda *_args, **_kwargs: False,
                    active_children_fn=lambda *_args, **_kwargs: [],
                    restart_fn=restart_fn,
                    sleep_fn=lambda dt: clock.__setitem__("now", clock["now"] + dt),
                    monotonic_fn=lambda: clock["now"],
                )
            self.assertEqual(rc, 0, f"expected exit 0 not 3, stdout={buf.getvalue()}")
            self.assertEqual(restart_calls, [], f"restart_fn must never be called, got {restart_calls}")
            self.assertGreaterEqual(idle_calls["n"], 3)

    # 10. Findings #24 & #34: scan_durable_inbox, consume_durable_inbox, CLI inbox, single scan per pass
    def test_scan_and_consume_durable_inbox_and_cli_inbox(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            inbox_dir = root / "inbox"
            inbox_dir.mkdir(parents=True, exist_ok=True)

            # Write queued entries for two conversations, a delivered entry, and a corrupt file
            org_bus.write_durable_inbox_sentinel(
                "cid-1", "msg-1a", error="err", http_status=404, inbox_dir=inbox_dir
            )
            org_bus.write_durable_inbox_sentinel(
                "cid-1", "msg-1b", error="err", http_status=404, inbox_dir=inbox_dir
            )
            org_bus.write_durable_inbox_sentinel(
                "cid-2", "msg-2a", error="err", http_status=404, inbox_dir=inbox_dir
            )
            delivered_path = org_bus.write_durable_inbox_sentinel(
                "cid-1", "already-delivered", error="err", http_status=404, inbox_dir=inbox_dir
            )
            delivered_data = json.loads(delivered_path.read_text(encoding="utf-8"))
            delivered_data["status"] = "delivered"
            delivered_path.write_text(json.dumps(delivered_data), encoding="utf-8")
            (inbox_dir / "corrupt.json").write_text("{not valid json", encoding="utf-8")

            # scan_durable_inbox groups queued entries by conversation_id and ignores non-queued/corrupt
            grouped = org_bus.scan_durable_inbox(inbox_dir=inbox_dir)
            self.assertEqual(sorted(grouped.keys()), ["cid-1", "cid-2"])
            self.assertEqual(sorted(m["message"] for m in grouped["cid-1"]), ["msg-1a", "msg-1b"])
            self.assertEqual([m["message"] for m in grouped["cid-2"]], ["msg-2a"])

            # consume_durable_inbox returns queued entries and marks them delivered
            consumed = org_bus.consume_durable_inbox("cid-2", inbox_dir=inbox_dir)
            self.assertEqual([m["message"] for m in consumed], ["msg-2a"])
            self.assertEqual(org_bus.read_durable_inbox("cid-2", inbox_dir=inbox_dir), [])
            self.assertNotIn("cid-2", org_bus.scan_durable_inbox(inbox_dir=inbox_dir))

            # CLI inbox peek (acked=False) does not consume
            proc_peek = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(ORG_BUS_PY),
                    "inbox",
                    "--conversation-id",
                    "cid-1",
                    "--inbox-dir",
                    str(inbox_dir),
                ],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(proc_peek.returncode, 0, f"stdout={proc_peek.stdout}\nstderr={proc_peek.stderr}")
            peek_out = json.loads(proc_peek.stdout)
            self.assertIs(peek_out["acked"], False)
            self.assertEqual(peek_out["count"], 2)
            self.assertEqual(sorted(m["message"] for m in peek_out["messages"]), ["msg-1a", "msg-1b"])

            # CLI inbox --ack returns acked=True and consumes
            proc_ack = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(ORG_BUS_PY),
                    "inbox",
                    "--conversation-id",
                    "cid-1",
                    "--ack",
                    "--inbox-dir",
                    str(inbox_dir),
                ],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(proc_ack.returncode, 0, f"stdout={proc_ack.stdout}\nstderr={proc_ack.stderr}")
            ack_out = json.loads(proc_ack.stdout)
            self.assertIs(ack_out["acked"], True)
            self.assertEqual(ack_out["count"], 2)
            self.assertEqual(org_bus.scan_durable_inbox(inbox_dir=inbox_dir), {})

    def test_cmd_watch_calls_scan_inbox_fn_once_per_poll_pass(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            manifest_path, _entries = self._write_manifest(root, 5, done_indices=set())
            scan_calls = {"n": 0}
            state_calls = {"n": 0}

            def scan_fn() -> dict[str, list[dict[str, Any]]]:
                scan_calls["n"] += 1
                return {"cid-2": [{"conversation_id": "cid-2", "status": "queued", "message": "hi"}]}

            def state_fn(_cid: str) -> str:
                state_calls["n"] += 1
                return "RUNNING"

            clock = {"now": 0.0}
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = org_bus_supervisor.cmd_watch(
                    self._watch_args(
                        manifest=str(manifest_path),
                        wake_mode="all",
                        interval=10.0,
                        max_wait=25.0,
                        only_done=False,
                    ),
                    get_conv_state_fn=state_fn,
                    scan_inbox_fn=scan_fn,
                    sleep_fn=lambda dt: clock.__setitem__("now", clock["now"] + dt),
                    monotonic_fn=lambda: clock["now"],
                )
            self.assertEqual(rc, 2, f"stdout={buf.getvalue()}")
            # 5 pending children per poll pass -> scan_calls * 5 must equal state_calls
            self.assertGreaterEqual(scan_calls["n"], 1)
            self.assertEqual(
                state_calls["n"],
                scan_calls["n"] * 5,
                f"expected 1 scan per 5 child RPCs, got scan_calls={scan_calls['n']}, state_calls={state_calls['n']}",
            )
            self.assertIn("[watch] durable_inbox wake queued", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
