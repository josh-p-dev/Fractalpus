"""End-to-end keep-alive TCP benchmark for Python ``CuldClient`` -> ``culd``.

Matches the line-delimited wire protocol in
``crates/fractalpus-cul/src/bin/culd.rs``:
- ``PING``     -> ``PONG``
- ``STATUS``   -> ``OK rev=<u64> surfaces=<usize> disjoint_ops=<u64> object_ops=<u64> requests=<u64>``
- ``SNAPSHOT`` -> ``OK rev=<u64> tile_size=<u32> dirty=<usize> surfaces=<usize>``
- ``SHUTDOWN`` -> ``OK BYE``
- unknown      -> ``ERR UNKNOWN_CMD``

If ``culd.exe`` (or ``culd``) is built, the live daemon benchmark spawns it on
``127.0.0.1:<ephemeral_port>`` and measures real keep-alive round-trip latency
and Hz throughput. If the binary is not present, the live test gracefully skips
while the mock loopback test still validates the benchmark harness and client.
"""

from __future__ import annotations

import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pytest

from fractalpus.cul.culd_client import CuldClient, CuldError

REPO_ROOT = Path(__file__).resolve().parent.parent
SUBPROCESS_BASELINE_HZ = 124.08
DEFAULT_BENCH_ITERS = 1000


def find_culd_binary() -> Optional[Path]:
    """Return the first available ``culd`` binary path, or ``None``."""
    candidates = [
        REPO_ROOT / "target" / "release" / "culd.exe",
        REPO_ROOT / "crates" / "fractalpus-cul" / "target" / "release" / "culd.exe",
        REPO_ROOT / "target" / "release" / "culd",
        REPO_ROOT / "crates" / "fractalpus-cul" / "target" / "release" / "culd",
        REPO_ROOT / "target" / "debug" / "culd.exe",
        REPO_ROOT / "crates" / "fractalpus-cul" / "target" / "debug" / "culd.exe",
    ]
    for path in candidates:
        if path.is_file():
            return path
    which = shutil.which("culd")
    return Path(which) if which else None


def pick_free_port() -> int:
    """Reserve and return an available local TCP port on 127.0.0.1."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def percentile_us(samples_ns: List[int], q: float) -> float:
    """Compute the nearest-rank percentile in microseconds from sorted ns samples."""
    if not samples_ns:
        return 0.0
    idx = min(len(samples_ns) - 1, max(0, int(round(q * (len(samples_ns) - 1)))))
    return samples_ns[idx] / 1000.0


def run_keepalive_bench(host: str, port: int, iters: int = DEFAULT_BENCH_ITERS) -> Dict[str, float]:
    """Run keep-alive ``PING`` round-trips via ``CuldClient`` and return latency/Hz stats."""
    samples_ns: List[int] = []
    with CuldClient(host=host, port=port, timeout=5.0) as client:
        assert client.ping() is True
        status = client.status()
        assert "rev" in status and "surfaces" in status
        snap = client.snapshot()
        assert "rev" in snap and "tile_size" in snap and "dirty" in snap

        t_total_start = time.perf_counter_ns()
        for _ in range(iters):
            t0 = time.perf_counter_ns()
            assert client.ping() is True
            samples_ns.append(time.perf_counter_ns() - t0)
        total_ns = time.perf_counter_ns() - t_total_start

    samples_ns.sort()
    total_secs = total_ns / 1e9
    hz = iters / total_secs if total_secs > 0.0 else 0.0
    return {
        "iters": float(iters),
        "total_ms": total_secs * 1000.0,
        "p50_us": percentile_us(samples_ns, 0.50),
        "p95_us": percentile_us(samples_ns, 0.95),
        "p99_us": percentile_us(samples_ns, 0.99),
        "hz": hz,
    }


def _wait_for_port(host: str, port: int, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    last_err: Optional[OSError] = None
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.25):
                return
        except OSError as exc:
            last_err = exc
            time.sleep(0.02)
    raise TimeoutError(f"culd did not bind {host}:{port} within {timeout_s}s: {last_err}")


def _spawn_mock_culd() -> Tuple[int, threading.Event, threading.Thread]:
    """Start an in-process TCP loopback server matching ``culd.rs`` wire format."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(4)
    server.settimeout(0.2)
    port = int(server.getsockname()[1])
    stop = threading.Event()
    requests_served = 0

    def serve() -> None:
        nonlocal requests_served
        try:
            while not stop.is_set():
                try:
                    conn, _addr = server.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with conn:
                    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    reader = conn.makefile("r", encoding="utf-8", newline="\n")
                    while not stop.is_set():
                        line = reader.readline()
                        if not line:
                            break
                        cmd = line.strip()
                        requests_served += 1
                        if cmd == "PING":
                            reply = "PONG"
                        elif cmd == "STATUS":
                            reply = f"OK rev=0 surfaces=0 disjoint_ops=0 object_ops=0 requests={requests_served}"
                        elif cmd == "SNAPSHOT":
                            reply = "OK rev=0 tile_size=64 dirty=0 surfaces=0"
                        elif cmd == "SHUTDOWN":
                            conn.sendall(b"OK BYE\n")
                            stop.set()
                            break
                        else:
                            reply = "ERR UNKNOWN_CMD"
                        conn.sendall(f"{reply}\n".encode("utf-8"))
        finally:
            server.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return port, stop, thread


def test_culd_client_mock_loopback_bench() -> None:
    """Validate ``CuldClient`` protocol handling and percentile/Hz math over loopback."""
    port, stop, thread = _spawn_mock_culd()
    try:
        stats = run_keepalive_bench("127.0.0.1", port, iters=200)
        assert stats["iters"] == 200.0
        assert stats["p50_us"] > 0.0
        assert stats["p50_us"] <= stats["p95_us"] <= stats["p99_us"]
        assert stats["hz"] > 0.0

        with CuldClient("127.0.0.1", port, timeout=5.0) as client:
            with pytest.raises(CuldError, match="ERR UNKNOWN_CMD"):
                client.send_command("NOPE")
            assert client.shutdown() == "OK BYE"
    finally:
        stop.set()
        thread.join(timeout=2.0)


def test_culd_live_e2e_keepalive_bench() -> None:
    """Measure real Python ``CuldClient`` -> live ``culd`` TCP loopback round-trip Hz."""
    binary = find_culd_binary()
    if binary is None:
        pytest.skip("culd binary not built (target/release/culd.exe absent)")

    port = pick_free_port()
    proc = subprocess.Popen(
        [str(binary), "--bind", f"127.0.0.1:{port}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        _wait_for_port("127.0.0.1", port, timeout_s=5.0)
        stats = run_keepalive_bench("127.0.0.1", port, iters=DEFAULT_BENCH_ITERS)
        print(
            f"py->culd live bench: iters={int(stats['iters'])} "
            f"total_ms={stats['total_ms']:.2f} "
            f"p50_us={stats['p50_us']:.2f} "
            f"p95_us={stats['p95_us']:.2f} "
            f"p99_us={stats['p99_us']:.2f} "
            f"hz={stats['hz']:.0f} "
            f"vs_baseline={stats['hz'] / SUBPROCESS_BASELINE_HZ:.1f}x"
        )
        assert stats["p50_us"] > 0.0
        assert stats["p50_us"] <= stats["p95_us"] <= stats["p99_us"]
        assert stats["hz"] > SUBPROCESS_BASELINE_HZ

        with CuldClient("127.0.0.1", port, timeout=5.0) as client:
            assert client.shutdown() == "OK BYE"
        proc.wait(timeout=5.0)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
