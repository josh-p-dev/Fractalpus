"""Behavioral tests for hook_daemon, native_hook_shim IPC fast-path, and CLI speed/contracts."""
from __future__ import annotations

import json
import os
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SHIM_PATH = REPO_ROOT / "hooks" / "native_hook_shim.py"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.native_cutover import hook_daemon


def _run_shim(
    phase: str,
    payload: dict[str, Any],
    *,
    extra_args: list[str] | None = None,
    env_overrides: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    env = dict(os.environ)
    env["PYTHONPATH"] = ""
    env.pop("FRACTALPUS_DISABLE_NATIVE_BLOOD", None)
    env.pop("FRACTALPUS_DISABLE_HOOK_DAEMON", None)
    if env_overrides:
        env.update(env_overrides)
    cmd = [sys.executable, "-I", "-S", "-B", str(SHIM_PATH), phase]
    if extra_args:
        cmd.extend(extra_args)
    return subprocess.run(
        cmd,
        input=json.dumps(payload).encode("utf-8"),
        capture_output=True,
        cwd=str(REPO_ROOT),
        env=env,
        timeout=15,
        creationflags=NO_WINDOW,
        check=False,
    )


def _raw_ipc_call(host: str, port: int, req: dict[str, Any]) -> dict[str, Any]:
    body = json.dumps(req).encode("utf-8")
    with socket.create_connection((host, port), timeout=1.0) as sock:
        sock.settimeout(1.0)
        sock.sendall(struct.pack("!I", len(body)) + body)
        hdr = sock.recv(4)
        assert len(hdr) == 4
        (resp_len,) = struct.unpack("!I", hdr)
        chunks: list[bytes] = []
        remaining = resp_len
        while remaining > 0:
            chunk = sock.recv(remaining)
            assert chunk
            chunks.append(chunk)
            remaining -= len(chunk)
    return json.loads(b"".join(chunks).decode("utf-8"))


# ---------------------------------------------------------------------------
# 1. hook_daemon lifecycle, strict loopback, and fail-closed auth
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost", " LOCALHOST "])
def test_loopback_host_allowed(host: str) -> None:
    assert hook_daemon.is_loopback_host(host) is True


@pytest.mark.parametrize(
    "host",
    ["0.0.0.0", "::", "127.0.0.2", "192.168." + "1.10", "10.0." + "0.1", "example.com", ""],
)
def test_non_loopback_host_rejected(host: str) -> None:
    assert hook_daemon.is_loopback_host(host) is False


def test_hook_daemon_refuses_non_loopback_bind(tmp_path: Path) -> None:
    state_path = tmp_path / "daemon.json"
    with pytest.raises((ValueError, RuntimeError)):
        hook_daemon.start(state_path=state_path, repo_root=REPO_ROOT, host="0.0.0.0")
    assert not state_path.exists()


def test_hook_daemon_lifecycle_auth_and_fast_eval_safety(tmp_path: Path) -> None:
    state_path = tmp_path / "native_hook_daemon.json"
    started = hook_daemon.start(
        state_path=state_path,
        repo_root=REPO_ROOT,
        exec_mode="fast_eval",
    )
    try:
        assert started.get("ok") is True
        assert state_path.is_file()

        st = hook_daemon.status(state_path=state_path)
        assert st.get("ok") is True
        assert st.get("protocol_version") == hook_daemon.PROTOCOL_VERSION
        assert isinstance(st.get("pid"), int) and st["pid"] > 0
        assert isinstance(st.get("latency_ms"), (int, float))

        # Auth mismatch must fail closed.
        state_data = hook_daemon.load_daemon_state(state_path)
        assert state_data is not None
        unauth = _raw_ipc_call(
            state_data["host"],
            state_data["port"],
            {"token": "0" * 64, "op": "dispatch", "phase": "pre-tool-use", "stdin_utf8": "{}"},
        )
        assert unauth.get("ok") is False
        assert "unauthorized" in str(unauth.get("error", "")).lower()

        # Benign dispatch allows.
        benign = json.dumps(
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}}
        ).encode("utf-8")
        out_bytes, latency_ms = hook_daemon.dispatch("pre-tool-use", benign, state_path=state_path)
        out = json.loads(out_bytes.decode("utf-8"))
        assert out.get("decision") == "allow"
        assert latency_ms >= 0.0

        # Bucket-A denies must block.
        for payload in (
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "git push --force origin main"}}},
            {"toolCall": {"name": "write_file", "args": {"file_path": ".env", "content": "SECRET=1"}}},
        ):
            deny_bytes, _ = hook_daemon.dispatch(
                "pre-tool-use", json.dumps(payload).encode("utf-8"), state_path=state_path
            )
            deny_out = json.loads(deny_bytes.decode("utf-8"))
            assert deny_out.get("decision") == "deny", payload
    finally:
        stopped = hook_daemon.stop(state_path=state_path)
        assert stopped.get("ok") is True

    assert not state_path.exists()
    with pytest.raises((OSError, RuntimeError)):
        hook_daemon.dispatch("pre-tool-use", b"{}", state_path=state_path)


# ---------------------------------------------------------------------------
# 2. native_hook_shim.py LF endings, daemon fast-path, and fallback
# ---------------------------------------------------------------------------


def test_shim_has_lf_line_endings_only() -> None:
    assert b"\r\n" not in SHIM_PATH.read_bytes()


def test_shim_uses_live_daemon_and_falls_back_when_dead(tmp_path: Path) -> None:
    state_path = tmp_path / "native_hook_daemon.json"
    ledger_path = tmp_path / "capability_ledger.jsonl"
    breaker_path = tmp_path / "native_circuit_breaker.json"

    hook_daemon.start(state_path=state_path, repo_root=REPO_ROOT, exec_mode="fast_eval")
    try:
        allow_proc = _run_shim(
            "pre-tool-use",
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}},
            extra_args=[
                "--daemon-state",
                str(state_path),
                "--ledger-path",
                str(ledger_path),
                "--breaker-path",
                str(breaker_path),
            ],
        )
        assert allow_proc.returncode == 0, allow_proc.stderr
        assert json.loads(allow_proc.stdout.decode("utf-8")).get("decision") == "allow"

        deny_proc = _run_shim(
            "pre-tool-use",
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "git push --force origin main"}}},
            extra_args=[
                "--daemon-state",
                str(state_path),
                "--ledger-path",
                str(ledger_path),
                "--breaker-path",
                str(breaker_path),
            ],
        )
        assert deny_proc.returncode == 0, deny_proc.stderr
        assert json.loads(deny_proc.stdout.decode("utf-8")).get("decision") == "deny"

        records = [
            json.loads(line)
            for line in ledger_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert any(rec.get("detail", {}).get("daemon_used") is True for rec in records)

        # Opt-out bypasses daemon cleanly.
        opt_out_proc = _run_shim(
            "pre-tool-use",
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}},
            extra_args=[
                "--daemon-state",
                str(state_path),
                "--ledger-path",
                str(ledger_path),
                "--breaker-path",
                str(breaker_path),
            ],
            env_overrides={"FRACTALPUS_DISABLE_HOOK_DAEMON": "1"},
        )
        assert opt_out_proc.returncode == 0, opt_out_proc.stderr
        assert json.loads(opt_out_proc.stdout.decode("utf-8")).get("decision") == "allow"
    finally:
        hook_daemon.stop(state_path=state_path)

    # Dead/stale state file must fall back seamlessly without crashing.
    stale_state = tmp_path / "stale_daemon.json"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        unused_port = s.getsockname()[1]
    stale_state.write_text(
        json.dumps({"host": "127.0.0.1", "port": unused_port, "token": "a" * 64}),
        encoding="utf-8",
    )
    fallback_proc = _run_shim(
        "pre-tool-use",
        {"toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}},
        extra_args=[
            "--daemon-state",
            str(stale_state),
            "--ledger-path",
            str(ledger_path),
            "--breaker-path",
            str(breaker_path),
        ],
    )
    assert fallback_proc.returncode == 0, fallback_proc.stderr
    assert json.loads(fallback_proc.stdout.decode("utf-8")).get("decision") == "allow"


# ---------------------------------------------------------------------------
# 3. CLI speed & contract tests (decoupled from exact verb counts / privates)
# ---------------------------------------------------------------------------


def test_cli_help_speed_and_core_verbs_routable() -> None:
    t0 = time.perf_counter()
    help_proc = subprocess.run(
        [sys.executable, "-m", "fractalpus.cli", "--help"],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        timeout=15,
        creationflags=NO_WINDOW,
        check=False,
    )
    help_ms = (time.perf_counter() - t0) * 1000.0
    assert help_proc.returncode == 0, help_proc.stderr
    assert help_ms < 5000.0, f"CLI --help took {help_ms:.1f}ms"
    out = help_proc.stdout
    for verb in ("bus", "board", "status", "doctor", "autopilot", "train"):
        assert verb in out, f"Expected core verb {verb!r} in --help output"

    t1 = time.perf_counter()
    all_proc = subprocess.run(
        [sys.executable, "-m", "fractalpus.cli", "--help", "--all"],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        timeout=15,
        creationflags=NO_WINDOW,
        check=False,
    )
    all_ms = (time.perf_counter() - t1) * 1000.0
    assert all_proc.returncode == 0, all_proc.stderr
    assert all_ms < 5000.0, f"CLI --help --all took {all_ms:.1f}ms"
    assert len(all_proc.stdout) >= len(out)

    bus_proc = subprocess.run(
        [sys.executable, "-m", "fractalpus.cli", "bus", "--help"],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        timeout=15,
        creationflags=NO_WINDOW,
        check=False,
    )
    assert bus_proc.returncode == 0, bus_proc.stderr


def test_cli_cells_import_is_lazy() -> None:
    probe = (
        "import json, sys\n"
        "import fractalpus.commands.cli_cells\n"
        "loaded = [m for m in ('fractalpus.native_cutover.oracle_gate', "
        "'fractalpus.autopilot.daemon_supervisor') if m in sys.modules]\n"
        "print(json.dumps(loaded))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        timeout=10,
        creationflags=NO_WINDOW,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == []
