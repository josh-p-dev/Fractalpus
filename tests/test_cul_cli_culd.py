"""Focused unit + loopback TCP socket tests for opt-in culd keep-alive in fractalpus cul (#1139)."""
from __future__ import annotations

import json
import os
import socket
import sys
import threading
from pathlib import Path
from typing import Any, Iterator

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import fractalpus_cli  # noqa: E402


class _MockCuldServer:
    """Minimal threaded loopback TCP mock matching culd wire protocol."""

    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self._sock.settimeout(0.2)
        self.host, self.port = self._sock.getsockname()
        self.connections = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    @property
    def addr(self) -> str:
        return f"{self.host}:{self.port}"

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._lock:
                self.connections += 1
            t = threading.Thread(target=self._handle, args=(conn,), daemon=True)
            t.start()

    def _handle(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(1.0)
            buf = b""
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(1024)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    cmd = line.decode("utf-8", errors="replace").strip().upper()
                    if cmd == "PING":
                        conn.sendall(b"PONG\n")
                    elif cmd == "STATUS":
                        conn.sendall(
                            b"OK rev=7 surfaces=2 disjoint_ops=3 object_ops=1 requests=4\n"
                        )
                    elif cmd == "SHUTDOWN":
                        conn.sendall(b"OK BYE\n")
                        return
                    else:
                        conn.sendall(b"ERR UNKNOWN_CMD\n")

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)


@pytest.fixture()
def mock_culd() -> Iterator[_MockCuldServer]:
    srv = _MockCuldServer()
    try:
        yield srv
    finally:
        srv.close()


def _closed_loopback_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


def _write_config(
    tmp_path: Path,
    *,
    enabled: bool = True,
    allowed_tiers: list[str] | None = None,
    hwnd_allowlist: list[str] | None = None,
) -> Path:
    cfg_path = tmp_path / "fractalpus.json"
    cfg = {
        "cul": {
            "enabled": enabled,
            "kill_switch_path": str(tmp_path / "cul_kill_switch"),
            "outcomes_log_path": str(tmp_path / "cul_outcomes.jsonl"),
            "allowed_tiers": allowed_tiers if allowed_tiers is not None else ["L0", "L1", "L2", "L3"],
            "hwnd_allowlist": hwnd_allowlist if hwnd_allowlist is not None else ["0x1234"],
        }
    }
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    return cfg_path


def _write_stub_cul_cli(tmp_path: Path) -> Path:
    stub = tmp_path / "stub_cul_cli.py"
    stub.write_text(
        "import json, sys\n"
        "cmd = sys.argv[1] if len(sys.argv) > 1 else 'status'\n"
        "if cmd == 'status':\n"
        "    print(json.dumps({'ok': True, 'available': True, 'ready': True, 'healthy': True, 'enabled': True, 'kill_switch_engaged': False}))\n"
        "else:\n"
        "    print(json.dumps({'ok': True, 'command': cmd, 'backend': 'stub', 'task_success': True, 'action_latency_ms': 1.5, 'dirty_rect_hit': False, 'preempted': False, 'abstained': False}))\n",
        encoding="utf-8",
    )
    return stub


def _run_cul(
    argv: list[str],
    capsys: pytest.CaptureFixture[str],
) -> tuple[int, dict[str, Any]]:
    parser = fractalpus_cli.build_parser()
    args = parser.parse_args(["cul", *argv])
    rc = int(args.func(args))
    out = capsys.readouterr().out.strip()
    return rc, json.loads(out) if out else {}


def test_parse_culd_addr_cases() -> None:
    assert fractalpus_cli._cul_parse_culd_addr("") is None
    assert fractalpus_cli._cul_parse_culd_addr("not-a-port") is None
    assert fractalpus_cli._cul_parse_culd_addr("127.0.0.1:abc") is None
    assert fractalpus_cli._cul_parse_culd_addr("127.0.0.1:0") is None
    assert fractalpus_cli._cul_parse_culd_addr("127.0.0.1:65536") is None
    assert fractalpus_cli._cul_parse_culd_addr(":9999") is None
    assert fractalpus_cli._cul_parse_culd_addr("127.0.0.1:9999") == ("127.0.0.1", 9999)
    assert fractalpus_cli._cul_parse_culd_addr("localhost:4242") == ("localhost", 4242)
    assert fractalpus_cli._cul_parse_culd_addr("[::1]:9999") == ("::1", 9999)


def test_opt_in_disabled_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mock_culd: _MockCuldServer,
) -> None:
    monkeypatch.delenv("FRACTALPUS_CULD_ADDR", raising=False)
    monkeypatch.delenv("FRACTALPUS_CUL_KILL_SWITCH", raising=False)
    cfg = _write_config(tmp_path, enabled=True)
    stub = _write_stub_cul_cli(tmp_path)
    monkeypatch.setenv("CUL_CLI_BIN", str(stub))

    parser = fractalpus_cli.build_parser()
    args = parser.parse_args(["cul", "status", "--config", str(cfg), "--repo-root", str(tmp_path), "--json"])
    ctx = fractalpus_cli._cul_load_context(args)
    assert ctx["culd_addr_raw"] is None

    rc, payload = _run_cul(["status", "--config", str(cfg), "--repo-root", str(tmp_path), "--json"], capsys)
    assert rc == 0
    assert "culd" not in payload
    assert mock_culd.connections == 0


def test_kill_switch_blocks_culd_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mock_culd: _MockCuldServer,
) -> None:
    cfg = _write_config(tmp_path, enabled=True)
    ks_path = tmp_path / "cul_kill_switch"
    ks_path.write_text("engaged\n", encoding="utf-8")
    monkeypatch.delenv("FRACTALPUS_CUL_KILL_SWITCH", raising=False)
    monkeypatch.delenv("CUL_CLI_BIN", raising=False)

    for subcmd in ("capture", "topology"):
        rc, payload = _run_cul(
            [
                subcmd,
                "--config", str(cfg),
                "--repo-root", str(tmp_path),
                "--culd-addr", mock_culd.addr,
                "--json",
            ],
            capsys,
        )
        assert rc == 2
        assert payload["reason"] == "kill_switch_engaged"
    assert mock_culd.connections == 0


@pytest.mark.parametrize(
    ("enabled", "level", "subcmd", "extra", "expected_reason"),
    [
        (False, "L3", "topology", [], "cul_disabled"),
        (True, "L99", "topology", [], "tier_not_allowed"),
        (True, "L3", "capture", ["--hwnd", "0x9999"], "target_not_allowlisted"),
    ],
)
def test_authorization_denied_blocks_culd_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mock_culd: _MockCuldServer,
    enabled: bool,
    level: str,
    subcmd: str,
    extra: list[str],
    expected_reason: str,
) -> None:
    cfg = _write_config(tmp_path, enabled=enabled, hwnd_allowlist=["0x1234"])
    monkeypatch.delenv("FRACTALPUS_CUL_KILL_SWITCH", raising=False)
    monkeypatch.setenv("FRACTALPUS_LEVEL", level)
    monkeypatch.delenv("PCP_LEVEL", raising=False)

    rc, payload = _run_cul(
        [
            subcmd,
            "--config", str(cfg),
            "--repo-root", str(tmp_path),
            "--culd-addr", mock_culd.addr,
            *extra,
            "--json",
        ],
        capsys,
    )
    assert rc == 2
    assert payload["reason"] == expected_reason
    assert mock_culd.connections == 0


def test_live_culd_status_with_and_without_cul_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mock_culd: _MockCuldServer,
) -> None:
    cfg = _write_config(tmp_path, enabled=True)
    monkeypatch.delenv("FRACTALPUS_CUL_KILL_SWITCH", raising=False)
    monkeypatch.delenv("CUL_CLI_BIN", raising=False)
    monkeypatch.setattr(fractalpus_cli, "_cul_resolve_binary", lambda _repo: None)

    rc, payload = _run_cul(
        ["status", "--config", str(cfg), "--repo-root", str(tmp_path), "--culd-addr", mock_culd.addr, "--json"],
        capsys,
    )
    assert rc == 0
    assert payload["ok"] is True
    assert payload["reason"] == "cul_cli_not_found"
    assert payload["culd"]["connected"] is True
    assert payload["culd"]["addr"] == mock_culd.addr
    assert payload["culd"]["status"]["rev"] == 7
    assert payload["culd"]["status"]["surfaces"] == 2
    assert mock_culd.connections == 1

    stub = _write_stub_cul_cli(tmp_path)
    monkeypatch.setattr(fractalpus_cli, "_cul_resolve_binary", lambda _repo: stub)

    rc2, payload2 = _run_cul(
        ["status", "--config", str(cfg), "--repo-root", str(tmp_path), "--culd-addr", mock_culd.addr, "--json"],
        capsys,
    )
    assert rc2 == 0
    assert payload2["culd"]["connected"] is True
    assert payload2["culd"]["status"]["rev"] == 7
    assert mock_culd.connections == 2


def test_live_culd_topology_keepalive_and_env_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mock_culd: _MockCuldServer,
) -> None:
    cfg = _write_config(tmp_path, enabled=True)
    stub = _write_stub_cul_cli(tmp_path)
    monkeypatch.delenv("FRACTALPUS_CUL_KILL_SWITCH", raising=False)
    monkeypatch.setenv("FRACTALPUS_LEVEL", "L3")
    monkeypatch.setenv("FRACTALPUS_CULD_ADDR", mock_culd.addr)
    monkeypatch.setattr(fractalpus_cli, "_cul_resolve_binary", lambda _repo: stub)

    rc, payload = _run_cul(
        ["topology", "--config", str(cfg), "--repo-root", str(tmp_path), "--json"],
        capsys,
    )
    assert rc == 0
    assert payload["culd_keepalive"] is True
    assert payload["culd_status"]["rev"] == 7
    assert mock_culd.connections == 1


def test_unreachable_culd_falls_back_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = _write_config(tmp_path, enabled=True)
    stub = _write_stub_cul_cli(tmp_path)
    dead_port = _closed_loopback_port()
    monkeypatch.delenv("FRACTALPUS_CUL_KILL_SWITCH", raising=False)
    monkeypatch.setenv("FRACTALPUS_LEVEL", "L3")
    monkeypatch.setattr(fractalpus_cli, "_cul_resolve_binary", lambda _repo: stub)

    rc, payload = _run_cul(
        ["topology", "--config", str(cfg), "--repo-root", str(tmp_path), "--culd-addr", f"127.0.0.1:{dead_port}", "--json"],
        capsys,
    )
    assert rc == 0
    assert payload["culd_fallback"] is True
    assert "culd_error" in payload


def test_malformed_culd_addr_falls_back_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = _write_config(tmp_path, enabled=True)
    stub = _write_stub_cul_cli(tmp_path)
    monkeypatch.delenv("FRACTALPUS_CUL_KILL_SWITCH", raising=False)
    monkeypatch.setattr(fractalpus_cli, "_cul_resolve_binary", lambda _repo: stub)

    rc, payload = _run_cul(
        ["status", "--config", str(cfg), "--repo-root", str(tmp_path), "--culd-addr", "not-a-port", "--json"],
        capsys,
    )
    assert rc == 0
    assert payload["culd_fallback"] is True
    assert "invalid_culd_addr" in payload["culd_error"]
