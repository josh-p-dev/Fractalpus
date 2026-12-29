"""E2E and unit tests for Ghost Hands trajectory recording, distillation, and CLI."""

from __future__ import annotations

import http.server
import json
import threading
from pathlib import Path
from typing import Any
from urllib import parse as urllib_parse
from urllib import request as urllib_request

import pytest

from fractalpus.commands import hands_record_cmd
from fractalpus.ghost_hands.trajectory_distiller import (
    COST_TIER_LOCAL,
    DRIFT_HEAL_FALLBACK,
    SMARTSCRIPT_SCHEMA_VERSION,
    TrajectoryDistiller,
    validate_smartscript_v2_pack,
)
from fractalpus.ghost_hands.trajectory_recorder import (
    SCHEMA_VERSION,
    TrajectoryRecord,
    TrajectoryRecorder,
    TrajectoryStep,
    detect_hard_wall,
    load_trajectory,
    redact_trajectory_record,
)
from fractalpus.smartscripts.dag import DagPlan

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SECRET_PASSWORD = "Sup3rS3cretP@ssw0rd!"
_SECRET_COOKIE = "tok_live_secret_98765"
_DISALLOWED_TOKEN = bytes([99, 117, 108]).decode("ascii")


class _LoopbackAppState:
    """Thread-safe mutable state for the local loopback HTTP test server."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.records: dict[str, dict[str, Any]] = {}
        self.created_titles: list[str] = []
        self.deleted_titles: list[str] = []
        self.request_log: list[tuple[str, str]] = []
        self._next_id = 1

    def log_request(self, method: str, path: str) -> None:
        with self._lock:
            self.request_log.append((method, path))

    def create_record(self, title: str, password_len: int) -> str:
        with self._lock:
            rec_id = str(self._next_id)
            self._next_id += 1
            self.records[rec_id] = {"id": rec_id, "title": title, "has_password": password_len > 0}
            self.created_titles.append(title)
            return rec_id

    def delete_latest(self) -> str | None:
        with self._lock:
            if not self.records:
                return None
            last_key = list(self.records.keys())[-1]
            removed = self.records.pop(last_key)
            title = str(removed["title"])
            self.deleted_titles.append(title)
            return title


def _make_handler(state: _LoopbackAppState) -> type[http.server.BaseHTTPRequestHandler]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_html(
            self,
            status_code: int,
            body: str,
            *,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            encoded = body.encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            if extra_headers:
                for key, val in extra_headers.items():
                    self.send_header(key, val)
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:
            state.log_request("GET", self.path)
            if self.path == "/form":
                html = (
                    "<html><body>"
                    '<form action="/submit" method="post">'
                    '<input name="title" type="text" />'
                    '<input name="password" type="password" />'
                    '<button type="submit">Submit</button>'
                    "</form>"
                    "</body></html>"
                )
                self._send_html(200, html)
                return
            self._send_html(404, "<html><body>Not Found</body></html>")

        def do_POST(self) -> None:
            state.log_request("POST", self.path)
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length).decode("utf-8", errors="replace")
            fields = urllib_parse.parse_qs(raw_body)

            if self.path == "/submit":
                title = fields.get("title", [""])[0]
                password = fields.get("password", [""])[0]
                state.create_record(title, len(password))
                html = (
                    "<html><body>"
                    f"<h1>Saved: {title}</h1>"
                    '<form action="/delete" method="post">'
                    '<button type="submit">Delete Record</button>'
                    "</form>"
                    "</body></html>"
                )
                self._send_html(
                    200,
                    html,
                    extra_headers={"Set-Cookie": f"session_id={_SECRET_COOKIE}"},
                )
                return

            if self.path == "/delete":
                deleted = state.delete_latest()
                if deleted is None:
                    self._send_html(404, "<html><body>No Record</body></html>")
                    return
                html = f"<html><body><p>Deleted: {deleted}</p></body></html>"
                self._send_html(200, html)
                return

            self._send_html(404, "<html><body>Not Found</body></html>")

    return _Handler


@pytest.fixture()
def live_server() -> tuple[str, _LoopbackAppState]:
    state = _LoopbackAppState()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    try:
        yield base_url, state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def _http_get(url: str) -> tuple[int, str]:
    with urllib_request.urlopen(url, timeout=5.0) as resp:
        return resp.status, resp.read().decode("utf-8")


def _http_post_form(url: str, data: dict[str, str]) -> tuple[int, str, str]:
    payload = urllib_parse.urlencode(data).encode("utf-8")
    req = urllib_request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib_request.urlopen(req, timeout=5.0) as resp:
        cookie = resp.headers.get("Set-Cookie", "")
        return resp.status, resp.read().decode("utf-8"), cookie


def _record_live_five_steps(base_url: str, state: _LoopbackAppState) -> TrajectoryRecord:
    recorder = TrajectoryRecorder(
        name="live-loopback-workflow",
        source="agent_verified",
        trajectory_id="traj-live-e2e-001",
    )

    # Step 1 (observe): GET /form
    status, form_html = _http_get(f"{base_url}/form")
    assert status == 200
    assert 'name="title"' in form_html
    assert 'name="password"' in form_html
    recorder.record_step(
        phase="observe",
        action="navigate",
        url=f"{base_url}/form",
        expected_post_state={"form_loaded": True},
        verified_delta={"form_loaded": True},
        metadata={"http_status": status},
    )

    # Step 2 (act): enter title "Quarterly Report"
    recorder.record_step(
        phase="act",
        action="fill",
        selector='input[name="title"]',
        input_name="title",
        value="Quarterly Report",
        is_secret=False,
        expected_post_state={"title_entered": True},
        verified_delta={"title_entered": True},
    )

    # Step 3 (act): enter password secret
    recorder.record_step(
        phase="act",
        action="fill",
        selector='input[name="password"]',
        input_name="password",
        value=_SECRET_PASSWORD,
        is_secret=True,
        expected_post_state={"password_entered": True},
        verified_delta={"password_entered": True},
        metadata={"headers": f"Cookie: session_id={_SECRET_COOKIE}"},
    )

    # Step 4 (verify_delta): POST /submit & verify title stored
    submit_status, confirm_html, set_cookie = _http_post_form(
        f"{base_url}/submit",
        {"title": "Quarterly Report", "password": _SECRET_PASSWORD},
    )
    assert submit_status == 200
    assert "Quarterly Report" in confirm_html
    assert "Delete Record" in confirm_html
    assert _SECRET_COOKIE in set_cookie
    assert "Quarterly Report" in state.created_titles
    recorder.record_step(
        phase="verify_delta",
        action="submit_form",
        url=f"{base_url}/submit",
        expected_post_state={"record_saved": True},
        verified_delta={"record_saved": True, "title_present": True},
        metadata={
            "http_status": submit_status,
            "request_cookie": f"Cookie: session_id={_SECRET_COOKIE}",
            "set_cookie": set_cookie,
        },
    )

    # Step 5 (act): click destructive "Delete Record" button (POST /delete)
    del_status, del_html, _ = _http_post_form(f"{base_url}/delete", {})
    assert del_status == 200
    assert "Deleted: Quarterly Report" in del_html
    assert "Quarterly Report" in state.deleted_titles
    assert not state.records
    recorder.record_step(
        phase="act",
        action="delete_record",
        selector='button:has-text("Delete Record")',
        url=f"{base_url}/delete",
        expected_post_state={"record_deleted": True},
        verified_delta={"record_deleted": True},
        metadata={
            "http_status": del_status,
            "label": "Delete Record",
            "headers": f"Cookie: session_id={_SECRET_COOKIE}",
        },
    )

    return recorder.build_record()


def test_live_e2e_record_redact_distill_and_replay(
    live_server: tuple[str, _LoopbackAppState],
    tmp_path: Path,
) -> None:
    base_url, state = live_server
    recorder = TrajectoryRecorder(
        name="live-loopback-workflow",
        source="agent_verified",
        trajectory_id="traj-live-e2e-001",
    )

    # Run 1 against real multi-page loopback HTTP server
    status, form_html = _http_get(f"{base_url}/form")
    assert status == 200 and 'name="password"' in form_html
    recorder.record_step(
        phase="observe",
        action="navigate",
        url=f"{base_url}/form",
        expected_post_state={"form_loaded": True},
        verified_delta={"form_loaded": True},
        metadata={"http_status": status},
    )
    recorder.record_step(
        phase="act",
        action="fill",
        selector='input[name="title"]',
        input_name="title",
        value="Quarterly Report",
        is_secret=False,
        expected_post_state={"title_entered": True},
        verified_delta={"title_entered": True},
    )
    recorder.record_step(
        phase="act",
        action="fill",
        selector='input[name="password"]',
        input_name="password",
        value=_SECRET_PASSWORD,
        is_secret=True,
        expected_post_state={"password_entered": True},
        verified_delta={"password_entered": True},
        metadata={"headers": f"Cookie: session_id={_SECRET_COOKIE}"},
    )
    submit_status, confirm_html, set_cookie = _http_post_form(
        f"{base_url}/submit",
        {"title": "Quarterly Report", "password": _SECRET_PASSWORD},
    )
    assert submit_status == 200
    assert "Quarterly Report" in confirm_html
    assert _SECRET_COOKIE in set_cookie
    recorder.record_step(
        phase="verify_delta",
        action="submit_form",
        url=f"{base_url}/submit",
        expected_post_state={"record_saved": True},
        verified_delta={"record_saved": True},
        metadata={
            "http_status": submit_status,
            "Cookie": f"session_id={_SECRET_COOKIE}",
            "set_cookie": set_cookie,
        },
    )
    del_status, del_html, _ = _http_post_form(f"{base_url}/delete", {})
    assert del_status == 200 and "Deleted: Quarterly Report" in del_html
    recorder.record_step(
        phase="act",
        action="delete_record",
        selector='button:has-text("Delete Record")',
        url=f"{base_url}/delete",
        expected_post_state={"record_deleted": True},
        verified_delta={"record_deleted": True},
        metadata={"headers": f"Cookie: session_id={_SECRET_COOKIE}"},
    )

    traj_path = tmp_path / "live.trajectory.json"
    saved_traj_path = recorder.save(traj_path)
    assert saved_traj_path.exists()

    loaded = load_trajectory(saved_traj_path)
    assert isinstance(loaded, TrajectoryRecord)
    assert loaded.schema_version == SCHEMA_VERSION
    assert len(loaded.steps) == 5

    # Assert hard-wall Tier B pause on password step and delete step
    password_step = loaded.steps[2]
    delete_step = loaded.steps[4]
    assert password_step.requires_tier_b_pause is True
    assert bool(password_step.hard_wall_id)
    assert delete_step.requires_tier_b_pause is True
    assert bool(delete_step.hard_wall_id)

    # Distill to smartscript.v2 JSON pack
    distiller = TrajectoryDistiller()
    pack_path = tmp_path / "live.smartscript.json"
    saved_pack_path = distiller.distill_to_file(loaded, pack_path, pack_name="live-loopback-pack")
    assert saved_pack_path.exists()

    # Zero secret bytes on disk in BOTH saved files
    traj_raw = saved_traj_path.read_text(encoding="utf-8")
    pack_raw = saved_pack_path.read_text(encoding="utf-8")
    for label, content in (("trajectory", traj_raw), ("pack", pack_raw)):
        assert _SECRET_PASSWORD not in content, f"plaintext password leaked in {label}"
        assert _SECRET_COOKIE not in content, f"plaintext cookie leaked in {label}"

    pack = json.loads(pack_raw)
    assert pack["schema_version"] == SMARTSCRIPT_SCHEMA_VERSION == "smartscript.v2"
    assert pack["metadata"]["cost_tier"] == COST_TIER_LOCAL
    assert pack["metadata"]["replay_cost_usd"] == 0.0

    # Schema-validate with both validate_smartscript_v2_pack and DagPlan.from_dict
    is_valid, reason = validate_smartscript_v2_pack(pack)
    assert is_valid is True, f"smartscript.v2 validation failed: {reason}"
    dag = DagPlan.from_dict(pack)
    assert dag.schema_version == "smartscript.v2"
    assert len(dag.topo_order) == 5

    # Verify distilled pack preserves Tier B pause markers on password and delete nodes
    nodes_by_id = {node["id"]: node for node in pack["nodes"]}
    tier_b_nodes = [
        node_id
        for node_id in pack["topo_order"]
        if nodes_by_id[node_id]["spec"].get("requires_tier_b_pause") is True
    ]
    assert len(tier_b_nodes) >= 2
    for node_id in tier_b_nodes:
        assert nodes_by_id[node_id]["spec"].get("hard_wall_id")

    # Replay Run 2 WITHOUT approved_steps -> must pause at Tier B at $0.00
    replay_inputs = {
        "title": "Annual Summary",
        "secret_password": "RuntimeOnlyPassword!99",
    }
    paused = distiller.dry_run_replay(pack, inputs=replay_inputs)
    assert paused["status"] == "paused_tier_b"
    assert paused["replay_cost_usd"] == 0.0
    assert paused["verified"] is False
    assert paused.get("requires_human_confirmation") is True
    assert paused.get("hard_wall_id")

    # Replay Run 2 WITH approved_steps against the REAL loopback HTTP server
    replay_ctx: dict[str, str] = {}

    def live_executor(step_spec: dict[str, Any], resolved_inputs: dict[str, Any]) -> dict[str, Any]:
        action = str(step_spec.get("action", ""))
        input_name = str(step_spec.get("input_name", ""))
        url = str(step_spec.get("rendered_url") or step_spec.get("url_template") or "")
        value = step_spec.get("rendered_value")
        if not value and input_name and input_name in resolved_inputs:
            value = resolved_inputs[input_name]

        if action == "navigate":
            st, html = _http_get(url)
            ok = st == 200 and 'name="password"' in html
            return {"ok": ok, "post_state": {"form_loaded": ok}}

        if action == "fill" and input_name == "title":
            replay_ctx["title"] = str(value or "")
            return {"ok": bool(replay_ctx["title"]), "post_state": {"title_entered": bool(replay_ctx["title"])}}

        if action == "fill" and "password" in input_name:
            replay_ctx["password"] = str(value or "")
            return {"ok": bool(replay_ctx["password"]), "post_state": {"password_entered": bool(replay_ctx["password"])}}

        if action == "submit_form":
            st, html, _ = _http_post_form(
                url,
                {
                    "title": replay_ctx.get("title", ""),
                    "password": replay_ctx.get("password", ""),
                },
            )
            ok = st == 200 and replay_ctx.get("title", "") in html
            return {"ok": ok, "post_state": {"record_saved": ok}}

        if action == "delete_record":
            st, html, _ = _http_post_form(url, {})
            ok = st == 200 and "Deleted:" in html
            return {"ok": ok, "post_state": {"record_deleted": ok}}

        return {"ok": False, "post_state": {}}

    completed = distiller.dry_run_replay(
        pack,
        inputs=replay_inputs,
        executor=live_executor,
        approved_steps=set(tier_b_nodes),
    )
    assert completed["status"] == "completed"
    assert completed["verified"] is True
    assert completed["drift_detected"] is False
    assert completed["replay_cost_usd"] == 0.0
    assert completed["cost_tier"] == COST_TIER_LOCAL
    assert "Annual Summary" in state.created_titles
    assert "Annual Summary" in state.deleted_titles
    assert not state.records


def test_delta_mismatch_drift_detection_uses_hosted_jev_fallback(
    live_server: tuple[str, _LoopbackAppState],
) -> None:
    base_url, state = live_server
    record = _record_live_five_steps(base_url, state)
    distiller = TrajectoryDistiller()
    pack = distiller.distill(record, pack_name="drift-check-pack")
    nodes_by_id = {node["id"]: node for node in pack["nodes"]}
    tier_b_nodes = [
        node_id
        for node_id in pack["topo_order"]
        if nodes_by_id[node_id]["spec"].get("requires_tier_b_pause") is True
    ]

    def drifting_executor(step_spec: dict[str, Any], resolved_inputs: dict[str, Any]) -> dict[str, Any]:
        if step_spec.get("phase") == "verify_delta":
            return {"ok": True, "post_state": {"record_saved": False}}
        return {"ok": True, "post_state": dict(step_spec.get("expected_post_state") or {})}

    result = distiller.dry_run_replay(
        pack,
        inputs={"title": "Drift Test", "password": "RuntimePassword!1"},
        executor=drifting_executor,
        approved_steps=set(tier_b_nodes),
    )
    assert result["status"] == "delta_mismatch"
    assert result["verified"] is False
    assert result["drift_detected"] is True
    assert result["replay_cost_usd"] == 0.0
    assert result["fallback_hint"] == DRIFT_HEAL_FALLBACK
    assert result["fallback_hint"]["provider"] == "hosted_jev_1.16.0"


def test_cli_hands_record_end_to_end_redacts_and_distills(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    raw_trace = {
        "name": "raw-unredacted-trace",
        "source": "human_demo",
        "steps": [
            {
                "index": 0,
                "phase": "observe",
                "action": "navigate",
                "url": "http://127.0.0.1:8080/form",
                "expected_post_state": {"form_loaded": True},
            },
            {
                "index": 1,
                "phase": "act",
                "action": "fill",
                "input_name": "title",
                "value": "Board Deck",
                "is_secret": False,
                "expected_post_state": {"title_entered": True},
            },
            {
                "index": 2,
                "phase": "act",
                "action": "fill",
                "input_name": "password",
                "value": _SECRET_PASSWORD,
                "is_secret": True,
                "metadata": {"Cookie": f"session_id={_SECRET_COOKIE}"},
                "expected_post_state": {"password_entered": True},
            },
            {
                "index": 3,
                "phase": "act",
                "action": "delete_record",
                "selector": 'button:has-text("Delete Record")',
                "url": "http://127.0.0.1:8080/delete",
                "metadata": {"headers": f"Cookie: session_id={_SECRET_COOKIE}"},
                "expected_post_state": {"record_deleted": True},
            },
        ],
    }
    raw_path = tmp_path / "raw_trace.json"
    raw_path.write_text(json.dumps(raw_trace), encoding="utf-8")
    out_dir = tmp_path / "out"

    exit_code = hands_record_cmd.main(
        [
            "--name",
            "live-e2e-cli",
            "--from-trace",
            str(raw_path),
            "--distill",
            "--output-dir",
            str(out_dir),
            "--json",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 0, f"CLI failed: stdout={captured.out} stderr={captured.err}"

    receipt = json.loads(captured.out)
    assert receipt["ok"] is True
    assert receipt["schema_valid"] is True
    assert receipt["schema_version"] == "smartscript.v2"
    assert receipt["replay_cost_usd"] == 0.0
    assert receipt["tier_b_pause_count"] >= 2

    emitted_traj = Path(receipt["trajectory_path"])
    emitted_pack = Path(receipt["pack_path"])
    assert emitted_traj.exists()
    assert emitted_pack.exists()

    for emitted_file in (emitted_traj, emitted_pack):
        raw_text = emitted_file.read_text(encoding="utf-8")
        assert _SECRET_PASSWORD not in raw_text, f"password leaked in {emitted_file}"
        assert _SECRET_COOKIE not in raw_text, f"cookie leaked in {emitted_file}"


def test_hard_wall_detection_and_redaction_helper() -> None:
    hit_pw, wall_pw = detect_hard_wall({"action": "fill", "input_name": "password", "is_secret": True})
    assert hit_pw is True and bool(wall_pw)

    hit_del, wall_del = detect_hard_wall({"action": "delete_record", "selector": "#delete-btn"})
    assert hit_del is True and bool(wall_del)

    hit_safe, wall_safe = detect_hard_wall({"phase": "observe", "action": "navigate", "url": "http://127.0.0.1/home"})
    assert hit_safe is False and wall_safe == ""

    raw_record = TrajectoryRecord(
        trajectory_id="traj-redact-001",
        name="redact-check",
        steps=[
            TrajectoryStep(
                index=0,
                phase="act",
                action="fill",
                input_name="password",
                value=_SECRET_PASSWORD,
                is_secret=True,
                metadata={"headers": f"Cookie: session_id={_SECRET_COOKIE}"},
            )
        ],
    )
    redacted = redact_trajectory_record(raw_record)
    dumped = json.dumps(redacted.to_dict())
    assert _SECRET_PASSWORD not in dumped
    assert _SECRET_COOKIE not in dumped
    assert redacted.steps[0].requires_tier_b_pause is True
    assert redacted.steps[0].hard_wall_id


def test_zero_disallowed_substring_across_new_files() -> None:
    targets = [
        _REPO_ROOT / "fractalpus" / "ghost_hands" / "trajectory_recorder.py",
        _REPO_ROOT / "fractalpus" / "ghost_hands" / "trajectory_distiller.py",
        _REPO_ROOT / "fractalpus" / "commands" / "hands_record_cmd.py",
        _REPO_ROOT / "tests" / "test_ghost_hands_distill.py",
    ]
    for path in targets:
        assert path.exists(), f"missing expected file: {path}"
        content = path.read_text(encoding="utf-8").lower()
        assert _DISALLOWED_TOKEN not in content, f"disallowed token found in {path}"
