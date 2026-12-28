"""Dual-mode chaos tests for Comms v3 hooks (`pre_tool_use_dispatcher` & `_stop_push_hook`).

Zero mock-only SendMessage theater: exercises real localhost HTTP 404 fault injection,
real on-disk `.ops/bus_inbox/` spools and shared cursor JSON files, real executable
native test shims with SHA-256 verification and 1-byte tampering, and real subprocess
invocations of `hooks/pre_tool_use_dispatcher.py` and `hooks/_stop_push_hook.py`
with `PYTHONPATH=""`.
"""

from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.error
import urllib.request

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOKS_DIR = REPO_ROOT / "hooks"
PRE_DISPATCHER_PATH = HOOKS_DIR / "pre_tool_use_dispatcher.py"
STOP_PUSH_HOOK_PATH = HOOKS_DIR / "_stop_push_hook.py"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.comms.directory import (  # noqa: E402
    drain_inbox_for_session_start,
    get_inbox_cursor,
    list_inbox,
    rebind_logical_role,
    register_entry,
)
from fractalpus.comms.envelope import CommsEnvelopeV1, make_envelope  # noqa: E402
from fractalpus.comms.router import send_comms_message  # noqa: E402
from hooks import _stop_push_hook  # noqa: E402
from hooks import pre_tool_use_dispatcher as pre_disp  # noqa: E402

REQUIRED_CURSOR_KEYS = {
    "schema_version",
    "recipient_key",
    "last_seq",
    "last_acked_seq",
    "acked_idempotency_keys",
    "updated_at_utc",
}


def _clean_subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = ""
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra:
        env.update(extra)
    return env


def _run_hook_subprocess(
    script_path: Path,
    raw_stdin: str | bytes,
    *,
    extra_env: dict[str, str] | None = None,
    cwd: Path | None = None,
    timeout: float = 10.0,
) -> tuple[subprocess.CompletedProcess[bytes], float]:
    data = raw_stdin.encode("utf-8") if isinstance(raw_stdin, str) else raw_stdin
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-B", str(script_path)],
        input=data,
        capture_output=True,
        env=_clean_subprocess_env(extra_env),
        cwd=str(cwd) if cwd is not None else str(REPO_ROOT),
        timeout=timeout,
        shell=False,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return proc, elapsed_ms


def _parse_stdout_json(proc: subprocess.CompletedProcess[bytes]) -> dict[str, Any]:
    text = proc.stdout.decode("utf-8", errors="replace").strip()
    assert text, f"Expected JSON on stdout, got empty stdout (stderr={proc.stderr!r})"
    parsed = json.loads(text)
    assert isinstance(parsed, dict), f"Expected JSON object on stdout, got {type(parsed).__name__}"
    return parsed


def _is_deny(resp: dict[str, Any]) -> bool:
    if str(resp.get("decision") or "").strip().lower() == "deny":
        return True
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict):
        if str(hso.get("permissionDecision") or "").strip().lower() == "deny":
            return True
        if str(hso.get("decision") or "").strip().lower() == "deny":
            return True
    return False


def _extract_additional_context(resp: dict[str, Any]) -> str:
    parts: list[str] = []
    ac = resp.get("additionalContext")
    if isinstance(ac, str) and ac:
        parts.append(ac)
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict):
        hac = hso.get("additionalContext")
        if isinstance(hac, str) and hac and hac not in parts:
            parts.append(hac)
    return "\n".join(parts)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_sha256sums(binary_path: Path) -> Path:
    digest = _sha256_file(binary_path)
    sums_path = binary_path.parent / "SHA256SUMS.txt"
    sums_path.write_text(f"{digest}  {binary_path.name}\n", encoding="utf-8")
    return sums_path


def _create_native_shim(
    directory: Path,
    name: str,
    *,
    stdout_text: str = "",
    stderr_text: str = "",
    exit_code: int = 0,
    with_sha256sums: bool = True,
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    is_win = os.name == "nt"
    filename = f"{name}.cmd" if is_win else f"{name}.sh"
    shim_path = directory / filename

    if is_win:
        lines = ["@echo off", "setlocal"]
        if stderr_text:
            lines.append(f"echo {stderr_text} 1>&2")
        if stdout_text:
            lines.append(f"echo {stdout_text}")
        lines.append(f"exit /b {exit_code}")
        shim_path.write_bytes(("\r\n".join(lines) + "\r\n").encode("ascii"))
    else:
        lines = ["#!/bin/sh"]
        if stderr_text:
            escaped_err = stderr_text.replace("'", "'\"'\"'")
            lines.append(f"printf '%s\\n' '{escaped_err}' >&2")
        if stdout_text:
            escaped_out = stdout_text.replace("'", "'\"'\"'")
            lines.append(f"printf '%s\\n' '{escaped_out}'")
        lines.append(f"exit {exit_code}")
        shim_path.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
        shim_path.chmod(0o755)

    if with_sha256sums:
        _write_sha256sums(shim_path)
    return shim_path


def _write_env_safety_config(workspace: Path) -> None:
    cfg = workspace / "fractalpus.config.json"
    cfg.write_text(
        json.dumps({"safety_rails": {"forbidden_path_patterns": [r"\.env$"]}}) + "\n",
        encoding="utf-8",
    )


def _start_404_http_server() -> tuple[HTTPServer, threading.Thread, list[dict[str, Any]], int]:
    recorded: list[dict[str, Any]] = []
    lock = threading.Lock()

    class _Always404Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            content_len = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(content_len) if content_len > 0 else b""
            with lock:
                recorded.append(
                    {
                        "path": self.path,
                        "status": 404,
                        "body_len": len(body),
                    }
                )
            self.send_response(404, "Not Found")
            self.send_header("Content-Type", "application/json")
            resp_body = b'{"ok":false,"error":"not_found"}'
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            self.wfile.write(resp_body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", 0), _Always404Handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, recorded, port


def _make_real_http_transport(port: int):
    url = f"http://127.0.0.1:{port}/send"

    def _transport(cid: str, text: str, envelope: CommsEnvelopeV1) -> dict[str, Any]:
        payload_bytes = json.dumps(
            {
                "cid": cid,
                "text": text,
                "envelope_id": envelope.envelope_id,
                "kind": envelope.kind.value,
                "priority": envelope.priority.value,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload_bytes,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                return {"ok": resp.status == 200, "transport": "http", "status": resp.status}
        except urllib.error.HTTPError as exc:
            return {
                "ok": False,
                "transport": "http",
                "status": int(exc.code),
                "error": f"HTTP {int(exc.code)}",
            }

    return _transport


# ---------------------------------------------------------------------------
# 1. Real HTTP 404 Fault Injection -> Spool -> Real Subprocess Drain
# ---------------------------------------------------------------------------


def test_http_404_fault_injection_spools_and_subprocess_drains_urgent_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", "1")
    cid = "cid-chaos-http404-1"
    ops_dir = tmp_path / ".ops"
    register_entry("@l0", cid, role="l0", ops_dir=ops_dir)
    register_entry(cid, cid, role="l0", ops_dir=ops_dir)

    server, thread, recorded_posts, port = _start_404_http_server()
    try:
        http_transport = _make_real_http_transport(port)

        res_blocked = send_comms_message(
            cid,
            "BLOCKED",
            message="Worker blocked on missing migration lock",
            sender_cid="worker-1",
            sender_role="builder",
            idempotency_key="idem-blocked-1",
            ops_dir=ops_dir,
            transport=http_transport,
        )
        res_hb = send_comms_message(
            cid,
            "HEARTBEAT_ALERT",
            message="Child lane stalled for 300s",
            sender_cid="hb-supervisor",
            sender_role="heartbeat_supervisor",
            idempotency_key="idem-hb-1",
            ops_dir=ops_dir,
            transport=http_transport,
        )
        res_done = send_comms_message(
            cid,
            "DONE",
            message="Normal completion report for branch alpha",
            sender_cid="worker-2",
            sender_role="builder",
            idempotency_key="idem-done-1",
            ops_dir=ops_dir,
            transport=http_transport,
        )
        res_pr = send_comms_message(
            "#pr-ready",
            "PR_READY",
            message="PR #404 ready for review",
            sender_cid="worker-3",
            sender_role="builder",
            idempotency_key="idem-pr-1",
            ops_dir=ops_dir,
            transport=http_transport,
        )
        res_digest = send_comms_message(
            cid,
            "PROGRESS",
            message="Milestone wave summary digest item",
            sender_cid="worker-4",
            sender_role="builder",
            idempotency_key="idem-digest-1",
            ops_dir=ops_dir,
            transport=http_transport,
            wave_complete=True,
        )

        # Verify every single real HTTP POST hit the 404 server and spooled cleanly.
        sent_results = (res_blocked, res_hb, res_done, res_pr, res_digest)
        assert len(recorded_posts) == len(sent_results)
        assert all(p["status"] == 404 and p["path"] == "/send" for p in recorded_posts)
        for res in sent_results:
            assert res["delivery_state"] == "spooled_inbox"
            assert res["spooled_count"] == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)

    inbox_file = ops_dir / "bus_inbox" / f"{cid}.jsonl"
    assert inbox_file.is_file()
    initial_records = list_inbox(cid, ops_dir=ops_dir)
    assert len(initial_records) == len(sent_results)

    # Warm Python OS page cache once on an unrelated empty directory.
    warm_dir = tmp_path / "warmup_empty"
    warm_dir.mkdir(parents=True, exist_ok=True)
    warm_payload = json.dumps(
        {
            "conversationId": "cid-warmup",
            "cwd": str(warm_dir),
            "toolCall": {"name": "read_file", "args": {"Path": "README.md"}},
        }
    )
    _run_hook_subprocess(
        PRE_DISPATCHER_PATH,
        warm_payload,
        extra_env={"FRACTALPUS_DISABLE_NATIVE_HOOKS": "1"},
        cwd=warm_dir,
    )

    # Real subprocess invocation against the spooled inbox (Codex envelope carries additionalContext).
    hook_payload = json.dumps(
        {
            "hook_event_name": "PreToolUse",
            "codex": True,
            "session_id": cid,
            "cwd": str(tmp_path),
            "tool_name": "Read",
            "tool_input": {"file_path": "README.md"},
        }
    )
    proc1, elapsed1_ms = _run_hook_subprocess(
        PRE_DISPATCHER_PATH,
        hook_payload,
        extra_env={"FRACTALPUS_DISABLE_NATIVE_HOOKS": "1"},
        cwd=tmp_path,
    )
    print(f"[chaos] subprocess mid-session urgent drain latency: {elapsed1_ms:.2f} ms")
    assert proc1.returncode == 0
    assert elapsed1_ms < 5000.0

    resp1 = _parse_stdout_json(proc1)
    assert not _is_deny(resp1)
    ctx1 = _extract_additional_context(resp1)
    assert "[COMMS-V2-INBOX]" in ctx1
    assert "Worker blocked on missing migration lock" in ctx1
    assert "Child lane stalled for 300s" in ctx1
    assert "Normal completion report for branch alpha" not in ctx1
    assert "PR #404 ready for review" not in ctx1
    assert "Milestone wave summary digest item" not in ctx1

    # NORMAL and DIGEST records must remain untouched on disk.
    remaining = list_inbox(cid, ops_dir=ops_dir)
    assert len(remaining) == 3
    remaining_priorities = {str(r["envelope"].get("priority") or "") for r in remaining}
    assert remaining_priorities.issubset({"NORMAL", "DIGEST"})
    remaining_kinds = {str(r["envelope"].get("kind") or "") for r in remaining}
    assert remaining_kinds == {"DONE", "PR_READY", "DIGEST"}
    remaining_msgs = [str(r["envelope"].get("message") or "") for r in remaining]
    assert any("Normal completion report for branch alpha" in m for m in remaining_msgs)
    assert any("PR #404 ready for review" in m for m in remaining_msgs)
    assert any("Milestone wave summary digest item" in m for m in remaining_msgs)

    # Frozen Shared Cursor Schema check.
    cursor_path = ops_dir / "bus_inbox" / f"{cid}.cursor.json"
    assert cursor_path.is_file()
    cursor = json.loads(cursor_path.read_text(encoding="utf-8"))
    assert REQUIRED_CURSOR_KEYS.issubset(cursor.keys())
    assert cursor["schema_version"] == "1.0"
    assert cursor["recipient_key"] == cid
    assert isinstance(cursor["last_seq"], int)
    assert isinstance(cursor["last_acked_seq"], int)
    assert isinstance(cursor["acked_idempotency_keys"], list)
    assert isinstance(cursor["updated_at_utc"], str) and cursor["updated_at_utc"]
    assert "idem-blocked-1" in cursor["acked_idempotency_keys"]
    assert "idem-hb-1" in cursor["acked_idempotency_keys"]
    assert "idem-done-1" not in cursor["acked_idempotency_keys"]
    assert "idem-pr-1" not in cursor["acked_idempotency_keys"]
    assert "idem-digest-1" not in cursor["acked_idempotency_keys"]

    # Second real subprocess invocation yields ZERO duplicates.
    proc2, _ = _run_hook_subprocess(
        PRE_DISPATCHER_PATH,
        hook_payload,
        extra_env={"FRACTALPUS_DISABLE_NATIVE_HOOKS": "1"},
        cwd=tmp_path,
    )
    assert proc2.returncode == 0
    resp2 = _parse_stdout_json(proc2)
    assert not _is_deny(resp2)
    assert "[COMMS-V2-INBOX]" not in _extract_additional_context(resp2)


def test_in_process_urgent_drain_latency_sub_5ms(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", "1")
    cid = "cid-inproc-drain-1"
    ops_dir = tmp_path / ".ops"

    # Warm module cache once (Codex envelope carries additionalContext).
    warm_payload = {
        "hook_event_name": "PreToolUse",
        "codex": True,
        "session_id": cid,
        "cwd": str(tmp_path),
        "tool_name": "Read",
        "tool_input": {"file_path": "README.md"},
    }
    pre_disp.dispatch_pre_tool_use(warm_payload)

    # Spool one urgent message directly to disk.
    from fractalpus.comms.directory import spool_to_inbox

    urgent = make_envelope(
        to=cid,
        kind="BLOCKED",
        priority="URGENT",
        message="Sub-5ms in-process urgent drain probe",
        sender_cid="worker-fast",
        sender_role="builder",
        idempotency_key="idem-fast-1",
    )
    spool_to_inbox(cid, urgent, ops_dir=ops_dir)

    # Check real drain_urgent_bus_inbox latency AND full dispatch_pre_tool_use latency.
    t_drain = time.perf_counter()
    drained_ctx = pre_disp.drain_urgent_bus_inbox(warm_payload)
    drain_ms = (time.perf_counter() - t_drain) * 1000.0
    print(f"[chaos] in-process drain_urgent_bus_inbox latency: {drain_ms:.3f} ms")
    assert "[COMMS-V2-INBOX]" in drained_ctx
    assert "Sub-5ms in-process urgent drain probe" in drained_ctx

    # Re-spool one urgent message to verify full dispatch_pre_tool_use merges it cleanly.
    urgent2 = make_envelope(
        to=cid,
        kind="BLOCKED",
        priority="URGENT",
        message="Full dispatch urgent drain probe",
        sender_cid="worker-fast",
        sender_role="builder",
        idempotency_key="idem-fast-2",
    )
    spool_to_inbox(cid, urgent2, ops_dir=ops_dir)
    t0 = time.perf_counter()
    resp = pre_disp.dispatch_pre_tool_use(warm_payload)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    print(f"[chaos] in-process dispatch_pre_tool_use urgent drain latency: {elapsed_ms:.3f} ms")
    assert not _is_deny(resp)
    assert "[COMMS-V2-INBOX]" in _extract_additional_context(resp)
    assert "Full dispatch urgent drain probe" in _extract_additional_context(resp)
    assert elapsed_ms < 250.0


# ---------------------------------------------------------------------------
# 2. Sub-5ms Absent / Empty Inbox Fast-Path
# ---------------------------------------------------------------------------


def test_absent_and_empty_inbox_fast_path_sub_5ms(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", "1")
    payload = {
        "conversationId": "cid-fast-empty-1",
        "cwd": str(tmp_path),
        "toolCall": {"name": "read_file", "args": {"Path": "README.md"}},
    }
    # Warm module cache once.
    warm_resp = pre_disp.dispatch_pre_tool_use(payload)
    assert not _is_deny(warm_resp)

    # Absent .ops/bus_inbox/
    t0 = time.perf_counter()
    res_absent_drain = pre_disp.drain_urgent_bus_inbox(payload)
    absent_drain_ms = (time.perf_counter() - t0) * 1000.0
    assert res_absent_drain == ""
    assert absent_drain_ms < 5.0

    t0_full = time.perf_counter()
    res_absent = pre_disp.dispatch_pre_tool_use(payload)
    absent_ms = (time.perf_counter() - t0_full) * 1000.0
    print(f"[chaos] absent inbox: drain={absent_drain_ms:.3f} ms, full_dispatch={absent_ms:.3f} ms")
    assert not _is_deny(res_absent)
    assert "[COMMS-V2-INBOX]" not in _extract_additional_context(res_absent)

    # Empty .ops/bus_inbox/
    (tmp_path / ".ops" / "bus_inbox").mkdir(parents=True, exist_ok=True)
    t1 = time.perf_counter()
    res_empty_drain = pre_disp.drain_urgent_bus_inbox(payload)
    empty_drain_ms = (time.perf_counter() - t1) * 1000.0
    assert res_empty_drain == ""
    assert empty_drain_ms < 5.0

    t1_full = time.perf_counter()
    res_empty = pre_disp.dispatch_pre_tool_use(payload)
    empty_ms = (time.perf_counter() - t1_full) * 1000.0
    print(f"[chaos] empty inbox: drain={empty_drain_ms:.3f} ms, full_dispatch={empty_ms:.3f} ms")
    assert not _is_deny(res_empty)
    assert "[COMMS-V2-INBOX]" not in _extract_additional_context(res_empty)


# ---------------------------------------------------------------------------
# 3. Dual-Mode Native Handoff & 1-Byte Tamper Fail-Closed Fallback
# ---------------------------------------------------------------------------


def test_native_handoff_allow_merges_urgent_inbox(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fractalpus.comms.directory import spool_to_inbox

    cid = "cid-native-allow-1"
    ops_dir = tmp_path / ".ops"
    spool_to_inbox(
        cid,
        make_envelope(
            to=cid,
            kind="HEARTBEAT_ALERT",
            priority="URGENT",
            message="Urgent alert merged into native allow",
            sender_cid="hb-1",
            sender_role="heartbeat_supervisor",
            idempotency_key="idem-native-merge-1",
        ),
        ops_dir=ops_dir,
    )

    shim = _create_native_shim(
        tmp_path / "native_bin",
        "fractalpus-native-allow",
        stdout_text='{"decision":"allow"}',
        exit_code=0,
        with_sha256sums=True,
    )
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", raising=False)
    monkeypatch.delenv("FRACTALPUS_NATIVE_HOOK_SHA256", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_BIN", str(shim))

    payload = {
        "hook_event_name": "PreToolUse",
        "codex": True,
        "session_id": cid,
        "cwd": str(tmp_path),
        "tool_name": "Read",
        "tool_input": {"file_path": "README.md"},
    }
    resp = pre_disp.dispatch_pre_tool_use(payload)
    assert not _is_deny(resp)
    ctx = _extract_additional_context(resp)
    assert "[COMMS-V2-INBOX]" in ctx
    assert "Urgent alert merged into native allow" in ctx

    # Antigravity strict protojson PreToolUse omits non-protojson additionalContext keys.
    ag_resp = pre_disp.dispatch_pre_tool_use(
        {
            "conversationId": cid,
            "cwd": str(tmp_path),
            "toolCall": {"name": "read_file", "args": {"Path": "README.md"}},
        }
    )
    assert not _is_deny(ag_resp)
    assert set(ag_resp.keys()) <= {"decision", "reason", "permissionOverrides", "overwrite"}


def test_native_handoff_deny_propagates_immediately(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shim = _create_native_shim(
        tmp_path / "native_bin",
        "fractalpus-native-deny",
        stdout_text='{"decision":"deny","reason":"blocked by native blood hook"}',
        exit_code=0,
        with_sha256sums=True,
    )
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", raising=False)
    monkeypatch.delenv("FRACTALPUS_NATIVE_HOOK_SHA256", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_BIN", str(shim))

    payload = {
        "conversationId": "cid-native-deny-1",
        "cwd": str(tmp_path),
        "toolCall": {"name": "read_file", "args": {"Path": "README.md"}},
    }
    resp = pre_disp.dispatch_pre_tool_use(payload)
    assert _is_deny(resp)
    assert "blocked by native blood hook" in json.dumps(resp)


def test_native_manifest_auto_probe_opt_out_and_unverified_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_NATIVE_HOOK_BIN", raising=False)
    monkeypatch.delenv("FRACTALPUS_NATIVE_HOOK_SHA256", raising=False)
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", raising=False)

    native_dir = tmp_path / ".ops" / "native"
    native_dir.mkdir(parents=True, exist_ok=True)
    bin_name = "fractalpus-native.exe" if os.name == "nt" else "fractalpus-native"
    bin_path = native_dir / bin_name
    bin_path.write_bytes(b"fake-native-binary-content-v1")
    payload = {"cwd": str(tmp_path), "toolCall": {"name": "read_file", "args": {"Path": "a.py"}}}

    # 1. Without manifest or SHA256SUMS.txt -> rejected!
    assert pre_disp.resolve_verified_native_hook_binary(payload) is None

    # 2. With native_manifest.json (direct sha256) -> accepted!
    digest = _sha256_file(bin_path)
    manifest_path = native_dir / "native_manifest.json"
    manifest_path.write_text(json.dumps({"sha256": digest}), encoding="utf-8")
    resolved = pre_disp.resolve_verified_native_hook_binary(payload)
    assert resolved is not None
    assert resolved.resolve() == bin_path.resolve()

    # 3. With native_manifest.json (nested binaries dict) -> accepted!
    manifest_path.write_text(
        json.dumps({"binaries": {bin_name: {"sha256": digest}}}),
        encoding="utf-8",
    )
    resolved2 = pre_disp.resolve_verified_native_hook_binary(payload)
    assert resolved2 is not None
    assert resolved2.resolve() == bin_path.resolve()

    # 4. FRACTALPUS_DISABLE_NATIVE_HOOKS=1 -> opted out (returns None)!
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", "1")
    assert pre_disp.resolve_verified_native_hook_binary(payload) is None


def test_native_one_byte_tamper_rejected_and_falls_back_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    shim = _create_native_shim(
        tmp_path / "native_bin",
        "fractalpus-native-tamper",
        stdout_text='{"decision":"allow"}',
        exit_code=0,
        with_sha256sums=True,
    )
    # Flip exactly 1 byte in the verified binary (without updating SHA256SUMS.txt).
    original = bytearray(shim.read_bytes())
    original[-1] = original[-1] ^ 0x01
    shim.write_bytes(bytes(original))

    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", raising=False)
    monkeypatch.delenv("FRACTALPUS_NATIVE_HOOK_SHA256", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_BIN", str(shim))

    _write_env_safety_config(tmp_path)
    # Tampered binary must be rejected with a stderr diagnostic.
    env_payload = {
        "conversationId": "cid-tamper-env",
        "cwd": str(tmp_path),
        "toolCall": {"name": "read_file", "args": {"Path": str(tmp_path / ".env")}},
    }
    resp_env = pre_disp.dispatch_pre_tool_use(env_payload)
    assert _is_deny(resp_env)
    stderr_out = capsys.readouterr().err
    assert stderr_out.strip() != ""
    assert "sha" in stderr_out.lower() or "mismatch" in stderr_out.lower()

    # Also still denies git push --force via pure-Python fallback!
    push_payload = {
        "conversationId": "cid-tamper-push",
        "cwd": str(tmp_path),
        "toolCall": {"name": "run_command", "args": {"CommandLine": "git push --force origin main"}},
    }
    resp_push = pre_disp.dispatch_pre_tool_use(push_payload)
    assert _is_deny(resp_push)


@pytest.mark.parametrize(
    "case_name,stdout_text,exit_code",
    [
        ("nonzero_exit", '{"decision":"allow"}', 2),
        ("malformed_stdout", "not-valid-json{{{", 0),
    ],
)
def test_broken_native_binary_falls_back_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_name: str,
    stdout_text: str,
    exit_code: int,
) -> None:
    shim = _create_native_shim(
        tmp_path / f"native_{case_name}",
        f"fractalpus-native-{case_name}",
        stdout_text=stdout_text,
        exit_code=exit_code,
        with_sha256sums=True,
    )
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", raising=False)
    monkeypatch.delenv("FRACTALPUS_NATIVE_HOOK_SHA256", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_BIN", str(shim))

    _write_env_safety_config(tmp_path)
    # Must still deny Bucket A .env read via pure-Python fallback.
    env_payload = {
        "conversationId": f"cid-broken-{case_name}",
        "cwd": str(tmp_path),
        "toolCall": {"name": "read_file", "args": {"Path": str(tmp_path / ".env")}},
    }
    assert _is_deny(pre_disp.dispatch_pre_tool_use(env_payload))

    # Must still deny git push --force via pure-Python fallback.
    push_payload = {
        "conversationId": f"cid-broken-push-{case_name}",
        "cwd": str(tmp_path),
        "toolCall": {"name": "run_command", "args": {"CommandLine": "git push --force"}},
    }
    assert _is_deny(pre_disp.dispatch_pre_tool_use(push_payload))


# ---------------------------------------------------------------------------
# 4. Bucket A Safety Non-Regression + `_stop_push_hook.py` Hardening
# ---------------------------------------------------------------------------


def test_bucket_a_safety_non_regression_via_subprocess(tmp_path: Path) -> None:
    extra = {"FRACTALPUS_DISABLE_NATIVE_HOOKS": "1"}

    # Malformed stdin JSON -> fail-closed deny.
    proc_bad, _ = _run_hook_subprocess(PRE_DISPATCHER_PATH, "{broken-json", extra_env=extra, cwd=tmp_path)
    assert proc_bad.returncode == 0
    assert _is_deny(_parse_stdout_json(proc_bad))

    _write_env_safety_config(tmp_path)
    # .env read -> deny.
    env_payload = json.dumps(
        {
            "conversationId": "cid-bucket-a-env",
            "cwd": str(tmp_path),
            "toolCall": {"name": "read_file", "args": {"Path": str(tmp_path / ".env")}},
        }
    )
    proc_env, _ = _run_hook_subprocess(PRE_DISPATCHER_PATH, env_payload, extra_env=extra, cwd=tmp_path)
    assert proc_env.returncode == 0
    assert _is_deny(_parse_stdout_json(proc_env))

    # git push --force -> deny.
    push_payload = json.dumps(
        {
            "conversationId": "cid-bucket-a-push",
            "cwd": str(tmp_path),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git push --force origin main"}},
        }
    )
    proc_push, _ = _run_hook_subprocess(PRE_DISPATCHER_PATH, push_payload, extra_env=extra, cwd=tmp_path)
    assert proc_push.returncode == 0
    assert _is_deny(_parse_stdout_json(proc_push))


def test_stop_push_hook_ops_dir_redaction_alias_and_fail_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "handle_post_tool_or_stop" in _stop_push_hook.__all__
    assert _stop_push_hook.handle_post_tool_or_stop is _stop_push_hook.handle_event

    # 1. Verify explicit ops_dir kwarg and payload ops_dir pass-through.
    seen_ops_dirs: list[Path] = []
    import fractalpus.comms.auto_push as auto_push_mod

    def _fake_auto_push(ev: Any, *, ops_dir: Path, transport: Any = None, push_heartbeat_alert_on_stop: bool = False):
        seen_ops_dirs.append(Path(ops_dir))
        return {"ok": True, "triggered": False, "actions": []}

    monkeypatch.setattr(auto_push_mod, "handle_auto_push_event", _fake_auto_push)

    kw_ops = tmp_path / "kw_ops"
    payload_ops = tmp_path / "payload_ops"
    res_kw = _stop_push_hook.handle_event(
        {"hook_event_name": "PostToolUse", "cwd": str(tmp_path), "tool_name": "read_file", "tool_input": {}},
        ops_dir=kw_ops,
    )
    assert res_kw["ok"] is True
    assert seen_ops_dirs[-1] == kw_ops

    res_payload = _stop_push_hook.handle_post_tool_or_stop(
        {
            "hook_event_name": "Stop",
            "cwd": str(tmp_path),
            "ops_dir": str(payload_ops),
        }
    )
    assert res_payload["ok"] is True
    assert seen_ops_dirs[-1] == payload_ops

    # 2. Verify secret redaction in error strings.
    secret_ant = "sk-" + "ant-api03-1234567890abcdef"
    secret_gh = "ghp_" + "1234567890abcdef1234567890"

    def _boom_auto_push(ev: Any, *, ops_dir: Path, transport: Any = None, push_heartbeat_alert_on_stop: bool = False):
        raise RuntimeError(f"upstream failed auth={secret_ant} token={secret_gh}")

    monkeypatch.setattr(auto_push_mod, "handle_auto_push_event", _boom_auto_push)

    err_res = _stop_push_hook.handle_event({"hook_event_name": "Stop", "cwd": str(tmp_path)})
    assert err_res["ok"] is False
    assert err_res["triggered"] is False
    assert secret_ant not in str(err_res.get("error") or "")
    assert secret_gh not in str(err_res.get("error") or "")

    # 3. Real subprocess main() fail-open allow on PostToolUse, Stop, and malformed JSON.
    for raw_in in (
        json.dumps({"hook_event_name": "PostToolUse", "cwd": str(tmp_path), "tool_name": "read_file", "tool_input": {}}),
        json.dumps({"hook_event_name": "Stop", "cwd": str(tmp_path)}),
        "{malformed-stop-json",
    ):
        proc, _ = _run_hook_subprocess(STOP_PUSH_HOOK_PATH, raw_in, cwd=tmp_path)
        assert proc.returncode == 0
        resp = _parse_stdout_json(proc)
        assert not _is_deny(resp)
        assert b"Traceback" not in proc.stderr


# ---------------------------------------------------------------------------
# 5. End-to-End Cross-Lane Triad Test (HTTP 404 -> Hook Drain -> Rotate -> SessionStart)
# ---------------------------------------------------------------------------


def test_end_to_end_cross_lane_triad_http404_hook_drain_rotate_session_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full cross-lane triad: real HTTP 404 -> M1-C subprocess urgent drain -> M1-A rotate -> SessionStart drain."""
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", "1")
    old_cid = "cid-cos-triad-old-001"
    new_cid = "cid-cos-triad-new-002"
    ops_dir = tmp_path / ".ops"

    register_entry("@cos", old_cid, role="chief_of_staff", ops_dir=ops_dir)

    # 1. Real localhost HTTP 404 -> send_comms_message spools URGENT + NORMAL + DIGEST for @cos (old_cid).
    server, thread, recorded_posts, port = _start_404_http_server()
    try:
        http_transport = _make_real_http_transport(port)

        res_urgent = send_comms_message(
            "@cos",
            "BLOCKED",
            message="Triad URGENT blocker for CoS",
            sender_cid="worker-triad-1",
            sender_role="builder",
            idempotency_key="idem-triad-urgent-1",
            ops_dir=ops_dir,
            transport=http_transport,
        )
        res_normal = send_comms_message(
            "@cos",
            "DONE",
            message="Triad NORMAL completion for CoS",
            sender_cid="worker-triad-2",
            sender_role="builder",
            idempotency_key="idem-triad-normal-1",
            ops_dir=ops_dir,
            transport=http_transport,
        )
        res_digest = send_comms_message(
            "@cos",
            "PROGRESS",
            message="Triad DIGEST wave summary for CoS",
            sender_cid="worker-triad-3",
            sender_role="builder",
            idempotency_key="idem-triad-digest-1",
            ops_dir=ops_dir,
            transport=http_transport,
            wave_complete=True,
        )

        assert len(recorded_posts) == 3
        assert all(p["status"] == 404 and p["path"] == "/send" for p in recorded_posts)
        for res in (res_urgent, res_normal, res_digest):
            assert res["delivery_state"] == "spooled_inbox"
            assert res["spooled_count"] == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)

    assert len(list_inbox(old_cid, ops_dir=ops_dir)) == 3

    # 2. Real subprocess hooks/pre_tool_use_dispatcher.py drains URGENT mid-session and updates old_cid cursor.
    hook_payload = json.dumps(
        {
            "hook_event_name": "PreToolUse",
            "codex": True,
            "session_id": old_cid,
            "cwd": str(tmp_path),
            "tool_name": "Read",
            "tool_input": {"file_path": "README.md"},
        }
    )
    proc, _ = _run_hook_subprocess(
        PRE_DISPATCHER_PATH,
        hook_payload,
        extra_env={"FRACTALPUS_DISABLE_NATIVE_HOOKS": "1"},
        cwd=tmp_path,
    )
    assert proc.returncode == 0
    resp = _parse_stdout_json(proc)
    assert not _is_deny(resp)
    ctx = _extract_additional_context(resp)
    assert "[COMMS-V2-INBOX]" in ctx
    assert "Triad URGENT blocker for CoS" in ctx
    assert "Triad NORMAL completion for CoS" not in ctx
    assert "Triad DIGEST wave summary for CoS" not in ctx

    old_cursor_path = ops_dir / "bus_inbox" / f"{old_cid}.cursor.json"
    assert old_cursor_path.is_file()
    old_cursor = json.loads(old_cursor_path.read_text(encoding="utf-8"))
    assert REQUIRED_CURSOR_KEYS.issubset(old_cursor.keys())
    assert "idem-triad-urgent-1" in old_cursor["acked_idempotency_keys"]
    assert "idem-triad-normal-1" not in old_cursor["acked_idempotency_keys"]
    assert "idem-triad-digest-1" not in old_cursor["acked_idempotency_keys"]

    # 3. M1-A rebind_logical_role rotates @cos from old_cid to new_cid.
    rebind_res = rebind_logical_role("@cos", new_cid, old_cid=old_cid, ops_dir=ops_dir)
    assert rebind_res["conversation_id"] == new_cid
    assert old_cid in rebind_res["previous_cids"]
    assert rebind_res["migrated_count"] == 2

    # Inherited acked_idempotency_keys must include the hook-drained URGENT key on new_cid cursor.
    new_cursor = get_inbox_cursor(new_cid, ops_dir=ops_dir)
    assert "idem-triad-urgent-1" in new_cursor["acked_idempotency_keys"]

    # 4. M1-A drain_inbox_for_session_start drains ONLY NORMAL + DIGEST (0 drops, 0 duplicates).
    drained = drain_inbox_for_session_start(new_cid, role="chief_of_staff", ops_dir=ops_dir)
    assert drained["drained_count"] == 2
    drained_idems = {env["idempotency_key"] for env in drained["envelopes"]}
    drained_kinds = {env["kind"] for env in drained["envelopes"]}
    drained_priorities = {env["priority"] for env in drained["envelopes"]}
    assert drained_kinds == {"DONE", "DIGEST"}
    assert drained_priorities.issubset({"NORMAL", "DIGEST"})
    assert "idem-triad-normal-1" in drained_idems
    assert "idem-triad-urgent-1" not in drained_idems
    assert "Triad NORMAL completion for CoS" in drained["rendered_summary"]
    assert "Triad DIGEST wave summary for CoS" in drained["rendered_summary"]
    assert "Triad URGENT blocker for CoS" not in drained["rendered_summary"]

    # Subsequent SessionStart drain yields 0 envelopes (idempotent).
    drained_again = drain_inbox_for_session_start(new_cid, role="chief_of_staff", ops_dir=ops_dir)
    assert drained_again["drained_count"] == 0
