"""W0-03 Live Parity Proof: Unified CID Resolver, UNKNOWN Fail-Safe, Native-Bypass Closure, Rotation Consolidation, and Atomic LS Refresh.

Covers:
1. Two concurrent active CIDs in the same repo (cid_a GREEN, cid_b 523K RED) -> zero cross-session contamination.
2. Missing CID / missing artifactDirectoryPath -> UNKNOWN, never creates shared default -> GREEN;
   managed session restricts product mutations while allowing diagnostics/recovery/handoff;
   conflicting explicit CID vs transcriptPath rejected.
3. Trusted SessionStart host-instance + workspace binding resolves missing CID cleanly per host instance.
4. 523K live current token usage -> identical RED decision across Python hook (`python -I -S -B`),
   certified-native dispatcher path, and `rotation.py` (including multi-file state consolidation).
5. Simulated host restart rotating loopback LS port/CSRF -> atomic `.ops/.cs_endpoint.json` refresh +
   verified single delivery on definite pre-delivery failure; uncertain TimeoutError is NOT auto-retried.
6. Cold and warm hook p95 latency recorded under `python -I -S -B`.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import urllib.error

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.autopilot.heartbeat_cells import rotation as rotation_mod  # noqa: E402
from fractalpus.bus_cells import cs_transport_cell  # noqa: E402
from hooks import _hook_envelope  # noqa: E402
from hooks import pre_tool_use_dispatcher as dispatcher  # noqa: E402
from hooks import session_start  # noqa: E402
from hooks import shift_staleness_guard as ssg  # noqa: E402
from scripts import org_bus  # noqa: E402, F401  (registers org_bus for cs_transport_cell)

DISPATCHER_PATH = REPO_ROOT / "hooks" / "pre_tool_use_dispatcher.py"
STALENESS_PATH = REPO_ROOT / "hooks" / "shift_staleness_guard.py"
WIN32_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0


def _write_transcript(
    path: Path,
    *,
    turns: int = 4,
    input_tokens: int = 10_000,
    cache_read_tokens: int = 0,
    output_tokens: int = 500,
    checkpoints: int = 0,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for i in range(turns):
        lines.append(json.dumps({"source": "USER", "type": "USER_INPUT", "content": f"user turn {i}"}))
        lines.append(
            json.dumps(
                {
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "content": f"assistant turn {i}",
                    "input_tokens": input_tokens,
                    "cache_read_tokens": cache_read_tokens,
                    "output_tokens": output_tokens,
                }
            )
        )
    for j in range(checkpoints):
        lines.append(
            json.dumps(
                {
                    "step_index": (j + 1) * 100,
                    "source": "SYSTEM",
                    "type": "CHECKPOINT",
                    "status": "DONE",
                    "content": "# Checkpoint",
                }
            )
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _clean_env(tmp_path: Path, brain_dir: Path, **extra: str) -> dict[str, str]:
    env = os.environ.copy()
    for k in (
        "ANTIGRAVITY_CONVERSATION_ID",
        "FRACTALPUS_CONVERSATION_ID",
        "CLAUDE_SESSION_ID",
        "CODEX_SESSION_ID",
        "FRACTALPUS_HOST_INSTANCE_ID",
        "ANTIGRAVITY_HOST_INSTANCE_ID",
        "ANTIGRAVITY_LS_ADDRESS",
        "FRACTALPUS_MANAGED_SHIFT",
        "FRACTALPUS_DISABLE_SHIFT_STALENESS_BLOCK",
    ):
        env.pop(k, None)
    env["FRACTALPUS_BRAIN_DIR"] = str(brain_dir)
    env["FRACTALPUS_USER_CONFIG"] = str(tmp_path / "missing_user_config.json")
    env.update(extra)
    return env


def _run_hook_isolated(
    script_path: Path,
    payload: dict[str, Any],
    *,
    cwd: Path,
    env: dict[str, str],
) -> tuple[dict[str, Any], float]:
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(script_path)],
        input=json.dumps(payload).encode("utf-8"),
        cwd=str(cwd),
        env=env,
        capture_output=True,
        timeout=15,
        check=True,
        creationflags=WIN32_NO_WINDOW,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    raw = proc.stdout.decode("utf-8", errors="replace").strip()
    return (json.loads(raw) if raw else {}), elapsed_ms


def _make_dummy_rotation_host(repo_root: Path, brain_dir: Path) -> Any:
    class _Host(rotation_mod._RotationMixin):
        def __init__(self) -> None:
            self.repo_root = repo_root
            self.brain_dir = brain_dir
            self.shifts_dir = repo_root / ".ops" / "shifts"

        def _resolve_transcript_path(self, cid: str, card: dict[str, Any]) -> Path | None:
            for k in ("transcript_path", "transcriptPath"):
                val = card.get(k)
                if isinstance(val, str) and val.strip():
                    p = Path(val.strip())
                    if p.is_file():
                        return p
            cand = self.brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
            return cand if cand.is_file() else None

    return _Host()


def test_concurrent_cids_zero_cross_session_contamination(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two concurrent active CIDs in the same repo (cid_a GREEN, cid_b 523K RED) never bleed into each other."""
    brain_dir = tmp_path / "brain"
    ws = tmp_path / "repo"
    shifts_dir = ws / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    cid_a = "11111111-1111-4111-8111-111111111111"
    cid_b = "22222222-2222-4222-8222-222222222222"

    tr_a = brain_dir / cid_a / ".system_generated" / "logs" / "transcript.jsonl"
    tr_b = brain_dir / cid_b / ".system_generated" / "logs" / "transcript.jsonl"
    _write_transcript(tr_a, turns=3, input_tokens=12_000, output_tokens=500)
    _write_transcript(tr_b, turns=5, input_tokens=520_000, output_tokens=3_000)

    (shifts_dir / f"{cid_a}.json").write_text(
        json.dumps({"cid": cid_a, "level": "L0", "status": "active", "workspace_root": str(ws)}),
        encoding="utf-8",
    )
    (shifts_dir / f"{cid_b}.json").write_text(
        json.dumps({"cid": cid_b, "level": "L0", "status": "active", "workspace_root": str(ws)}),
        encoding="utf-8",
    )

    env = _clean_env(tmp_path, brain_dir)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    for k in (
        "ANTIGRAVITY_CONVERSATION_ID",
        "FRACTALPUS_CONVERSATION_ID",
        "CLAUDE_SESSION_ID",
        "CODEX_SESSION_ID",
    ):
        monkeypatch.delenv(k, raising=False)

    # cid_a (healthy) stays GREEN and edit is allowed
    payload_a = {
        "conversationId": cid_a,
        "cwd": str(ws),
        "level": "L0",
        "initialNumSteps": 10,
        "artifactDirectoryPath": str(brain_dir / cid_a),
        "transcriptPath": str(tr_a),
        "toolCall": {"name": "edit_file", "args": {"Path": str(ws / "src" / "app.py")}},
    }
    zone_a, _ = ssg.get_live_staleness_status(payload_a)
    assert zone_a == "green"
    resp_a, _ = _run_hook_isolated(STALENESS_PATH, payload_a, cwd=ws, env=env)
    assert resp_a.get("decision") != "deny"

    # cid_b (523K tokens) is RED and edit is denied
    payload_b = {
        "conversationId": cid_b,
        "cwd": str(ws),
        "level": "L0",
        "initialNumSteps": 10,
        "artifactDirectoryPath": str(brain_dir / cid_b),
        "transcriptPath": str(tr_b),
        "toolCall": {"name": "edit_file", "args": {"Path": str(ws / "src" / "app.py")}},
    }
    zone_b, reasons_b = ssg.get_live_staleness_status(payload_b)
    assert zone_b == "red" and any("context=52%" in r for r in reasons_b), (zone_b, reasons_b)
    resp_b, _ = _run_hook_isolated(STALENESS_PATH, payload_b, cwd=ws, env=env)
    assert resp_b.get("decision") == "deny"

    # Verify per-CID state files contain strictly their own CID (no cross-contamination)
    sa = json.loads((brain_dir / cid_a / "scratch" / ".fractalpus_shift_state.json").read_text(encoding="utf-8"))
    sb = json.loads((brain_dir / cid_b / "scratch" / ".fractalpus_shift_state.json").read_text(encoding="utf-8"))
    assert list(sa.keys()) == [cid_a] and sa[cid_a]["last_zone"] == "green"
    assert list(sb.keys()) == [cid_b] and sb[cid_b]["last_zone"] == "red"


def test_missing_cid_returns_unknown_never_default_green_and_restricts_managed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing CID/artifactDir emits UNKNOWN, never creates default->GREEN, and restricts managed mutations."""
    brain_dir = tmp_path / "brain"
    ws = tmp_path / "repo"
    shifts_dir = ws / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    live_cid = "33333333-3333-4333-8333-333333333333"
    _write_transcript(
        brain_dir / live_cid / ".system_generated" / "logs" / "transcript.jsonl",
        turns=5,
        input_tokens=523_000,
    )
    (shifts_dir / f"{live_cid}.json").write_text(
        json.dumps({"cid": live_cid, "level": "L0", "status": "active", "workspace_root": str(ws)}),
        encoding="utf-8",
    )

    temp_default = Path(tempfile.gettempdir()) / "fractalpus_shift_state_default.json"
    if temp_default.exists():
        temp_default.unlink()

    env = _clean_env(tmp_path, brain_dir)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    for k in (
        "ANTIGRAVITY_CONVERSATION_ID",
        "FRACTALPUS_CONVERSATION_ID",
        "CLAUDE_SESSION_ID",
        "CODEX_SESSION_ID",
        "FRACTALPUS_HOST_INSTANCE_ID",
        "ANTIGRAVITY_HOST_INSTANCE_ID",
        "ANTIGRAVITY_LS_ADDRESS",
        "FRACTALPUS_MANAGED_SHIFT",
    ):
        monkeypatch.delenv(k, raising=False)

    bare_edit_payload = {
        "cwd": str(ws),
        "level": "L0",
        "toolCall": {"name": "edit_file", "args": {"Path": str(ws / "src" / "product.py")}},
    }
    ident = _hook_envelope.resolve_canonical_identity(bare_edit_payload)
    assert ident.status == "unknown" and ident.cid == ""
    zone, reasons = ssg.get_live_staleness_status(bare_edit_payload)
    assert zone == "unknown" and reasons, (zone, reasons)
    assert not temp_default.exists(), "UNKNOWN identity must NEVER create fractalpus_shift_state_default.json"

    # Managed session (active .ops/shifts/) blocks product-code mutation on UNKNOWN
    deny_resp = ssg.handle_pre_tool_use(bare_edit_payload)
    assert deny_resp.get("decision") == "deny" and "UNKNOWN" in deny_resp.get("reason", "")

    # Diagnostics, recovery, and handoff remain allowed on UNKNOWN in managed session
    read_resp = ssg.handle_pre_tool_use(
        {"cwd": str(ws), "toolCall": {"name": "read_file", "args": {"Path": str(ws / "README.md")}}}
    )
    assert read_resp.get("decision") != "deny"
    handoff_resp = ssg.handle_pre_tool_use(
        {"cwd": str(ws), "toolCall": {"name": "write_file", "args": {"Path": str(ws / ".ops" / "CURRENT.md")}}}
    )
    assert handoff_resp.get("decision") != "deny"
    diag_cmd_resp = ssg.handle_pre_tool_use(
        {"cwd": str(ws), "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}}
    )
    assert diag_cmd_resp.get("decision") != "deny"

    # Conflicting explicit CID vs transcriptPath is rejected (never silently picks one)
    conflict_payload = {
        "conversationId": "44444444-4444-4444-8444-444444444444",
        "transcriptPath": str(brain_dir / live_cid / ".system_generated" / "logs" / "transcript.jsonl"),
        "cwd": str(ws),
        "toolCall": {"name": "edit_file", "args": {"Path": str(ws / "src" / "product.py")}},
    }
    conflict_ident = _hook_envelope.resolve_canonical_identity(conflict_payload)
    assert conflict_ident.status == "conflict" and conflict_ident.cid == ""
    c_zone, c_reasons = ssg.get_live_staleness_status(conflict_payload)
    assert c_zone == "unknown" and any("identity_conflict" in r for r in c_reasons)
    c_deny = ssg.handle_pre_tool_use(conflict_payload)
    assert c_deny.get("decision") == "deny"


def test_trusted_session_start_host_instance_binding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """SessionStart host-instance + workspace binding resolves missing CID per host instance only."""
    ws = tmp_path / "repo"
    (ws / ".ops").mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("ANTIGRAVITY_LS_ADDRESS", raising=False)
    monkeypatch.delenv("FRACTALPUS_HOST_INSTANCE_ID", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_HOST_INSTANCE_ID", raising=False)

    cid_1 = "55555555-5555-4555-8555-555555555555"
    cid_2 = "66666666-6666-4666-8666-666666666666"
    assert _hook_envelope.record_session_start_binding(ws, cid_1, {"hostInstanceId": "win-A"})
    assert _hook_envelope.record_session_start_binding(ws, cid_2, {"hostInstanceId": "win-B"})

    id_a = _hook_envelope.resolve_canonical_identity({"cwd": str(ws), "hostInstanceId": "win-A"})
    id_b = _hook_envelope.resolve_canonical_identity({"cwd": str(ws), "hostInstanceId": "win-B"})
    id_unknown = _hook_envelope.resolve_canonical_identity({"cwd": str(ws), "hostInstanceId": "win-C"})
    id_none = _hook_envelope.resolve_canonical_identity({"cwd": str(ws)})
    assert id_a.status == "ok" and id_a.cid == cid_1 and id_a.source == "session_binding"
    assert id_b.status == "ok" and id_b.cid == cid_2 and id_b.source == "session_binding"
    assert id_unknown.status == "unknown"
    assert id_none.status == "unknown"

    # SessionStart hook records binding automatically when explicit CID + hostInstanceId are present
    cid_3 = "77777777-7777-4777-8777-777777777777"
    session_start.build_session_injection(
        {"cwd": str(ws), "conversationId": cid_3, "hostInstanceId": "win-C"}
    )
    id_c = _hook_envelope.resolve_canonical_identity({"cwd": str(ws), "hostInstanceId": "win-C"})
    assert id_c.status == "ok" and id_c.cid == cid_3


def test_523k_live_tokens_identical_red_across_python_native_and_rotation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """523K tokens triggers identical RED decision across Python hook, certified-native dispatcher path, and rotation.py."""
    brain_dir = tmp_path / "brain"
    ws = tmp_path / "repo"
    (ws / ".ops" / "shifts").mkdir(parents=True, exist_ok=True)
    cid = "88888888-8888-4888-8888-888888888888"
    tr = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
    _write_transcript(tr, turns=6, input_tokens=500_000, cache_read_tokens=20_000, output_tokens=3_000)

    env = _clean_env(tmp_path, brain_dir)
    for k, v in env.items():
        monkeypatch.setenv(k, v)

    payload = {
        "conversationId": cid,
        "cwd": str(ws),
        "level": "L0",
        "initialNumSteps": 12,
        "artifactDirectoryPath": str(brain_dir / cid),
        "transcriptPath": str(tr),
        "toolCall": {"name": "edit_file", "args": {"Path": str(ws / "src" / "app.py")}},
    }

    # 1. Python isolated subprocess hook path
    py_resp, _ = _run_hook_isolated(DISPATCHER_PATH, payload, cwd=ws, env=env)
    assert py_resp.get("decision") == "deny", py_resp

    # 2. Certified-native allow path MUST STILL run staleness enforcement and deny!
    fake_allow: dict[str, Any] = {"decision": "allow"}

    def _fake_native_handoff(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        dispatcher._VERIFIED_NATIVE_RESP_IDS.add(id(fake_allow))
        return fake_allow

    class _FakeCutover:
        @staticmethod
        def is_double_check_s0_enabled() -> bool:
            return False

    monkeypatch.setattr(dispatcher, "try_native_pre_tool_use_handoff", _fake_native_handoff)
    monkeypatch.setattr(dispatcher, "_get_native_cutover", lambda: _FakeCutover())
    native_path_resp = dispatcher.dispatch_pre_tool_use(payload, allow_native=True)
    assert native_path_resp.get("decision") == "deny", native_path_resp
    # Verify certified-native path ALSO writes per-CID scratch/.fractalpus_shift_state.json
    state_file = brain_dir / cid / "scratch" / ".fractalpus_shift_state.json"
    assert state_file.is_file(), "Certified-native path must persist scratch/.fractalpus_shift_state.json"
    state_data = json.loads(state_file.read_text(encoding="utf-8"))
    assert list(state_data.keys()) == [cid] and state_data[cid]["last_zone"] == "red"

    # 3. rotation.py evaluates the exact same 523K transcript as RED
    host = _make_dummy_rotation_host(ws, brain_dir)
    card = {"cid": cid, "level": "L0", "artifact_dir": str(brain_dir / cid), "transcript_path": str(tr)}
    rot_zone, rot_reasons, _ = host._evaluate_card_zone(cid, card)
    assert rot_zone == "RED" and any("context=52%" in r for r in rot_reasons), (rot_zone, rot_reasons)

    # 4. rotation.py consolidates multiple state files so an earlier GREEN never masks a fresher RED
    stale_art = tmp_path / "stale_art"
    (stale_art / "scratch").mkdir(parents=True, exist_ok=True)
    (stale_art / "scratch" / ".fractalpus_shift_state.json").write_text(
        json.dumps({cid: {"last_zone": "green", "level": "green", "max_steps": 10, "compactions": 0}}),
        encoding="utf-8",
    )
    brain_state = brain_dir / cid / "scratch" / ".fractalpus_shift_state.json"
    brain_state.parent.mkdir(parents=True, exist_ok=True)
    brain_state.write_text(
        json.dumps({
            cid: {
                "last_zone": "red",
                "level": "red",
                "max_steps": 290,
                "compactions": 1,
                "last_reasons": ["context=52% >= 40%"],
            }
        }),
        encoding="utf-8",
    )
    merged_card = {"cid": cid, "level": "L0", "artifact_dir": str(stale_art)}
    merged_zone, merged_reasons, merged_comp = host._evaluate_card_zone(cid, merged_card)
    assert merged_zone == "RED" and merged_comp >= 1 and any("context=52%" in r for r in merged_reasons)


def test_host_restart_atomic_cs_endpoint_refresh_and_uncertain_no_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Host restart rotating port/CSRF refreshes atomically and delivers once; TimeoutError is not auto-retried."""
    hits: list[str] = []
    fresh_token = "fresh-token-w0-03"
    target_cid = "99999999-9999-4999-8999-999999999999"

    class _FreshHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            tok = self.headers.get("x-antigravity-csrf-token", "")
            hits.append(tok)
            length = int(self.headers.get("Content-Length", "0") or 0)
            _ = self.rfile.read(length)
            if tok != fresh_token:
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"error":"stale"}')
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"delivered":true}')

        def log_message(self, _format: str, *_args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _FreshHandler)
    fresh_port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    # Reserve and close a dead loopback port to simulate pre-restart LS address (ECONNREFUSED)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        dead_port = s.getsockname()[1]

    try:
        ops_dir = tmp_path / ".ops"
        ops_dir.mkdir(parents=True, exist_ok=True)
        ep_file = ops_dir / ".cs_endpoint.json"
        monkeypatch.setenv("FRACTALPUS_CS_ENDPOINT_FILE", str(ep_file))
        fresh_addr = f"127.0.0.1:{fresh_port}"
        dead_addr = f"127.0.0.1:{dead_port}"
        cs_transport_cell.publish_cs_endpoint(fresh_addr, fresh_token, ops_dir=ops_dir)
        monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", dead_addr)
        monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "old-token")

        cb_events: list[str] = []

        class _SpyRegistry:
            def acquire(self, _name: str, key: str = "") -> object:
                cb_events.append(f"acquire:{key}")
                return object()

            def release_without_outcome(self, _permit: object) -> None:
                cb_events.append("release")

            def record_success(self, _name: str, key: str = "", permit: object = None) -> None:
                cb_events.append(f"success:{key}")

            def record_failure(self, _name: str, _err_class: Any, key: str = "", retry_after_s: Any = None, permit: object = None) -> None:
                cb_events.append(f"failure:{key}")

        monkeypatch.setattr(org_bus, "get_cs_circuit_registry", lambda: _SpyRegistry())

        res = cs_transport_cell.call_cs(
            "SendMessage",
            {"conversationId": target_cid, "message": [{"text": "hello"}]},
            timeout=3.0,
            ops_dir=ops_dir,
        )
        assert res == {"delivered": True}
        assert hits == [fresh_token]
        assert cb_events == ["acquire:SendMessage", "release", "acquire:SendMessage", "success:SendMessage"]
        assert os.environ["ANTIGRAVITY_LS_ADDRESS"] == fresh_addr
        assert os.environ["ANTIGRAVITY_CSRF_TOKEN"] == fresh_token

        # Uncertain TimeoutError must NOT retry automatically
        assert not cs_transport_cell._is_definite_pre_delivery_error(TimeoutError("read timed out"))
        assert not cs_transport_cell._is_definite_pre_delivery_error(
            urllib.error.URLError(TimeoutError("read timed out"))
        )
        assert cs_transport_cell._is_definite_pre_delivery_error(
            urllib.error.URLError(ConnectionRefusedError("refused"))
        )

        attempts = {"count": 0}

        def _timeout_urlopen(*_args: Any, **_kwargs: Any) -> Any:
            attempts["count"] += 1
            raise TimeoutError("simulated read timeout after send")

        monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", dead_addr)
        monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "different-token")
        monkeypatch.setattr(cs_transport_cell.urllib.request, "urlopen", _timeout_urlopen)
        with pytest.raises(TimeoutError) as exc_info:
            cs_transport_cell.call_cs(
                "SendMessage",
                {"conversationId": target_cid, "message": [{"text": "uncertain"}]},
                timeout=1.0,
                ops_dir=ops_dir,
            )
        assert attempts["count"] == 1
        assert getattr(exc_info.value, "uncertain_delivery", False) is True
    finally:
        server.shutdown()
        server.server_close()


def test_hook_cold_and_warm_p95_latency_isolated_python(tmp_path: Path) -> None:
    """Measure cold and warm hook latency under `python -I -S -B` and verify bounded execution."""
    brain_dir = tmp_path / "brain"
    ws = tmp_path / "repo"
    (ws / ".ops").mkdir(parents=True, exist_ok=True)
    cid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    tr = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
    _write_transcript(tr, turns=2, input_tokens=5_000, output_tokens=200)

    env = _clean_env(tmp_path, brain_dir)
    payload = {
        "conversationId": cid,
        "cwd": str(ws),
        "level": "L2",
        "initialNumSteps": 5,
        "artifactDirectoryPath": str(brain_dir / cid),
        "transcriptPath": str(tr),
        "toolCall": {"name": "read_file", "args": {"Path": str(ws / "README.md")}},
    }

    resp_cold, cold_ms = _run_hook_isolated(STALENESS_PATH, payload, cwd=ws, env=env)
    assert resp_cold.get("decision") != "deny"

    warm_samples: list[float] = []
    for _ in range(5):
        resp_w, ms = _run_hook_isolated(STALENESS_PATH, payload, cwd=ws, env=env)
        assert resp_w.get("decision") != "deny"
        warm_samples.append(ms)
    warm_samples.sort()
    warm_p95_ms = warm_samples[-1]

    print(f"\n[W0-03 LATENCY] cold_ms={cold_ms:.1f} warm_p95_ms={warm_p95_ms:.1f} samples={[round(x, 1) for x in warm_samples]}")
    assert cold_ms < 10_000.0
    assert warm_p95_ms < 10_000.0


def test_astra_p1_regressions_all_6(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Targeted regression coverage for all 6 Astra 1-pass P1 findings on PR #3512."""
    import errno

    brain_dir = tmp_path / "brain"
    ws = tmp_path / "repo"
    sub = ws / "src" / "nested"
    shifts_dir = ws / ".ops" / "shifts"
    sub.mkdir(parents=True, exist_ok=True)
    shifts_dir.mkdir(parents=True, exist_ok=True)

    env = _clean_env(tmp_path, brain_dir)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    for k in (
        "ANTIGRAVITY_CONVERSATION_ID",
        "FRACTALPUS_CONVERSATION_ID",
        "CLAUDE_SESSION_ID",
        "CODEX_SESSION_ID",
        "FRACTALPUS_HOST_INSTANCE_ID",
        "ANTIGRAVITY_HOST_INSTANCE_ID",
        "ANTIGRAVITY_LS_ADDRESS",
    ):
        monkeypatch.delenv(k, raising=False)

    # P1 #1: Second conversation sharing artifact dir MUST NOT erase sibling RED state; UUID case canonicalized
    shared_art = tmp_path / "shared_art"
    cid_red = "bbbbbbbb-1111-4111-8111-111111111111"
    cid_green = "cccccccc-2222-4222-8222-222222222222"
    ssg._evaluate_shift({
        "conversationId": cid_red.upper(),
        "cwd": str(ws),
        "level": "L0",
        "initialNumSteps": 300,
        "artifactDirectoryPath": str(shared_art),
    })
    ssg._evaluate_shift({
        "conversationId": cid_green,
        "cwd": str(ws),
        "level": "L0",
        "initialNumSteps": 5,
        "artifactDirectoryPath": str(shared_art),
    })
    shared_state = json.loads((shared_art / "scratch" / ".fractalpus_shift_state.json").read_text(encoding="utf-8"))
    assert cid_red in shared_state and shared_state[cid_red]["last_zone"] == "red"
    assert cid_green in shared_state and shared_state[cid_green]["last_zone"] == "green"

    # P1 #2: Manufactured persisted "green" with 0 steps & no transcript MUST NOT defeat UNKNOWN
    cid_mfg = "dddddddd-3333-4333-8333-333333333333"
    mfg_art = tmp_path / "mfg_art"
    (mfg_art / "scratch").mkdir(parents=True, exist_ok=True)
    (mfg_art / "scratch" / ".fractalpus_shift_state.json").write_text(
        json.dumps({cid_mfg: {"level": "green", "last_zone": "green", "max_steps": 0, "compactions": 0}}),
        encoding="utf-8",
    )
    z_mfg, _ = ssg.get_live_staleness_status({
        "conversationId": cid_mfg,
        "cwd": str(ws),
        "level": "L0",
        "artifactDirectoryPath": str(mfg_art),
    })
    assert z_mfg == "unknown"

    # P1 #3: rotation.py validates card["transcript"] and resolved transcript path against card CID
    host = _make_dummy_rotation_host(ws, brain_dir)
    other_cid = "eeeeeeee-4444-4444-8444-444444444444"
    other_tr = brain_dir / other_cid / ".system_generated" / "logs" / "transcript.jsonl"
    _write_transcript(other_tr, turns=6, input_tokens=523_000)
    z_rot, r_rot, _ = host._evaluate_card_zone(
        cid_green,
        {"cid": cid_green, "level": "L0", "transcript": str(other_tr)},
    )
    assert z_rot == "UNKNOWN" and any("identity_conflict" in r for r in r_rot)

    # P1 #4: Managed enforcement persists inside nested repo subdirectories
    (shifts_dir / f"{cid_red}.json").write_text(
        json.dumps({"cid": cid_red, "level": "L0", "status": "active", "workspace_root": str(ws)}),
        encoding="utf-8",
    )
    assert ssg._is_managed_session({"cwd": str(sub)}) is True
    sub_deny = ssg.handle_pre_tool_use({
        "cwd": str(sub),
        "toolCall": {"name": "edit_file", "args": {"Path": str(sub / "app.py")}},
    })
    assert sub_deny.get("decision") == "deny"

    # P1 #5: Host-instance binding reuse by a second CID marks it ambiguous instead of reassigning
    assert _hook_envelope.record_session_start_binding(ws, cid_red, {"hostInstanceId": "shared-win"}) is True
    assert _hook_envelope.record_session_start_binding(ws, cid_green, {"hostInstanceId": "shared-win"}) is False
    assert _hook_envelope.resolve_session_start_binding({"cwd": str(ws), "hostInstanceId": "shared-win"}) == ""

    # P1 #6: IncompleteRead and EHOSTUNREACH after connect are NOT retried and marked uncertain_delivery=True
    assert not cs_transport_cell._is_definite_pre_delivery_error(http.client.IncompleteRead(b"part", 10))
    assert not cs_transport_cell._is_definite_pre_delivery_error(
        OSError(errno.EHOSTUNREACH, "host unreachable")
    )
    ops_dir = ws / ".ops"
    ep_file = ops_dir / ".cs_endpoint.json"
    monkeypatch.setenv("FRACTALPUS_CS_ENDPOINT_FILE", str(ep_file))
    cs_transport_cell.publish_cs_endpoint("127.0.0.1:59999", "fresh-tok", ops_dir=ops_dir)
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "127.0.0.1:59998")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "old-tok")

    attempts = {"n": 0}

    class _PartialResp:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def read(self) -> bytes:
            raise http.client.IncompleteRead(b'{"partial":', 20)

    def _partial_urlopen(*_a: Any, **_kw: Any) -> Any:
        attempts["n"] += 1
        return _PartialResp()

    monkeypatch.setattr(cs_transport_cell.urllib.request, "urlopen", _partial_urlopen)
    with pytest.raises(http.client.IncompleteRead) as inc_exc:
        cs_transport_cell.call_cs(
            "SendMessage",
            {"conversationId": cid_red, "message": [{"text": "once"}]},
            timeout=1.0,
            ops_dir=ops_dir,
        )
    assert attempts["n"] == 1
    assert getattr(inc_exc.value, "uncertain_delivery", False) is True
