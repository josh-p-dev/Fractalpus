#!/usr/bin/env python3
"""Multi-tab concurrent CDP action benchmark for fractalpus.cul.cdp_channel.

Measures concurrent background browser tab dispatch via CDPChannelManager:
- ``mock`` mode: Pure-Python deterministic in-memory CDPTransport (no browser needed).
- ``live`` mode: Headless Chromium/Edge via ``--headless=new`` and
  ``--remote-debugging-port=0``, multiplexing flattened ``sessionId`` commands
  over a single browser-level WebSocket.
- ``auto`` mode: Uses ``live`` if a Chromium/Edge binary and ``websockets`` are
  available, otherwise falls back to ``mock``.

Usage:
    python scripts/cul_cdp_multitab_bench.py --mode mock --tabs 1,2,4,8 --commands-per-tab 20
    python scripts/cul_cdp_multitab_bench.py --mode live --tabs 1,2,4,8 --commands-per-tab 20 --output cdp_bench.json
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as _dt
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

# Ensure repo root is importable when invoked as `python scripts/cul_cdp_multitab_bench.py`.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fractalpus.cul.cdp_channel import (  # noqa: E402
    CDPChannelManager,
    CDPCommand,
    TargetAllowlist,
)

_WS_URL_RE = re.compile(r"DevTools listening on (ws://\S+)")

_CANDIDATE_BROWSERS = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)


def find_browser_binary(override: str = "") -> str | None:
    """Locate an installed Chromium or Edge binary, or return ``None``."""
    if override:
        p = Path(override)
        return str(p) if p.is_file() else None
    for name in ("chrome", "google-chrome", "chromium", "chromium-browser", "msedge"):
        found = shutil.which(name)
        if found:
            return found
    for candidate in _CANDIDATE_BROWSERS:
        if Path(candidate).is_file():
            return candidate
    return None


def _websockets_available() -> bool:
    try:
        import websockets  # noqa: F401

        return True
    except Exception:
        return False


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    low = int(rank)
    high = min(low + 1, len(sorted_values) - 1)
    frac = rank - low
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * frac


def summarize_latencies_ms(samples_ms: list[float]) -> dict[str, float]:
    """Compute min/p50/p95/p99/max latency summary in milliseconds."""
    if not samples_ms:
        return {"min": 0.0, "p50": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0}
    ordered = sorted(samples_ms)
    return {
        "min": round(ordered[0], 3),
        "p50": round(_percentile(ordered, 50.0), 3),
        "p95": round(_percentile(ordered, 95.0), 3),
        "p99": round(_percentile(ordered, 99.0), 3),
        "max": round(ordered[-1], 3),
    }


class MockCDPTransport:
    """Deterministic in-memory CDPTransport for browser-free benchmarks and tests."""

    def __init__(self, delay_s: float = 0.0) -> None:
        self.delay_s = delay_s
        self.in_flight = 0
        self.max_in_flight = 0
        self.total_sent = 0
        self._dom_markers: dict[str, str] = {}

    async def send(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.in_flight += 1
        self.total_sent += 1
        if self.in_flight > self.max_in_flight:
            self.max_in_flight = self.in_flight
        try:
            if self.delay_s > 0:
                await asyncio.sleep(self.delay_s)
            method = payload.get("method", "")
            params = payload.get("params") or {}
            session_id = str(payload.get("sessionId", ""))
            if method == "Runtime.evaluate":
                expr = str(params.get("expression", ""))
                # Simulate per-tab DOM marker write+readback expression.
                dom_match = re.search(r"dataset\.culToken\s*=\s*'([^']*)'", expr)
                if dom_match:
                    val = dom_match.group(1)
                    self._dom_markers[session_id] = val
                    value = self._dom_markers[session_id]
                else:
                    # Evaluate simple quoted string literal expressions deterministically.
                    value = (
                        expr[1:-1]
                        if len(expr) >= 2 and expr[0] == expr[-1] and expr[0] in ("'", '"')
                        else expr
                    )
                result: dict[str, Any] = {"result": {"type": "string", "value": value}}
            else:
                result = {"ok": True, "method": method}
            return {
                "id": payload["id"],
                "sessionId": session_id,
                "result": result,
            }
        finally:
            self.in_flight -= 1


class LiveWebSocketCDPTransport:
    """Async multiplexed CDP transport over a single browser-level WebSocket."""

    def __init__(self, ws: Any) -> None:
        self._ws = ws
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._reader_task: asyncio.Task[None] | None = None
        self._send_lock = asyncio.Lock()

    async def start(self) -> None:
        self._reader_task = asyncio.create_task(self._read_loop())

    async def close(self) -> None:
        if self._reader_task is not None:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except (asyncio.CancelledError, Exception):
                pass
            self._reader_task = None
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(RuntimeError("CDP WebSocket transport closed"))
        self._pending.clear()

    async def _read_loop(self) -> None:
        async for raw in self._ws:
            msg = json.loads(raw)
            msg_id = msg.get("id")
            if isinstance(msg_id, int):
                fut = self._pending.pop(msg_id, None)
                if fut is not None and not fut.done():
                    fut.set_result(msg)

    async def send(self, payload: dict[str, Any]) -> dict[str, Any]:
        cmd_id = int(payload["id"])
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[cmd_id] = fut
        try:
            async with self._send_lock:
                await self._ws.send(json.dumps(payload))
            return await fut
        except Exception:
            self._pending.pop(cmd_id, None)
            raise

    async def send_browser(self, cmd_id: int, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send a browser-level CDP command (no sessionId)."""
        return await self.send(
            {
                "id": cmd_id,
                "method": method,
                "params": dict(params) if params is not None else {},
            }
        )


def _extract_ws_url(proc: subprocess.Popen[str], timeout_s: float = 15.0) -> str:
    assert proc.stderr is not None
    deadline = time.monotonic() + timeout_s
    lines: list[str] = []
    while time.monotonic() < deadline:
        line = proc.stderr.readline()
        if not line:
            if proc.poll() is not None:
                break
            time.sleep(0.05)
            continue
        lines.append(line.strip())
        match = _WS_URL_RE.search(line)
        if match:
            return match.group(1)
    raise RuntimeError(
        f"Timed out waiting for DevTools WebSocket URL from PID {proc.pid}. "
        f"Last stderr: {' | '.join(lines[-5:])}"
    )


def _terminate_pid(proc: subprocess.Popen[str]) -> None:
    """Terminate spawned browser process by exact numeric PID."""
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=5.0)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=5.0)
        except Exception:
            pass


async def _measure_tier(
    mgr: CDPChannelManager,
    tab_sessions: list[tuple[int, str, str]],
    commands_per_tab: int,
) -> tuple[dict[str, Any], list[float], int]:
    """Dispatch concurrent Runtime.evaluate batches and measure latency + isolation."""
    latencies_ms: list[float] = []
    per_tab_ok = {idx: 0 for idx, _, _ in tab_sessions}
    per_tab_err = {idx: 0 for idx, _, _ in tab_sessions}
    isolation_ok = True
    total_succeeded = 0
    total_errors = 0

    t_start = time.perf_counter()
    for seq in range(commands_per_tab):
        commands: list[CDPCommand] = []
        expected_tokens: list[tuple[int, str]] = []
        for idx, _tid, sid in tab_sessions:
            token = f"tab-{idx}-seq-{seq}"
            expected_tokens.append((idx, token))
            commands.append(
                CDPCommand(
                    session_id=sid,
                    method="Runtime.evaluate",
                    params={
                        "expression": (
                            f"(() => {{ document.body.dataset.culToken = '{token}'; "
                            f"return document.body.dataset.culToken; }})()"
                        ),
                        "returnByValue": True,
                    },
                    timeout=15.0,
                )
            )

        batch_t0 = time.perf_counter()
        results = await mgr.dispatch_batch(commands, return_exceptions=True)
        batch_ms = (time.perf_counter() - batch_t0) * 1000.0
        latencies_ms.append(batch_ms)

        for (idx, expected), res in zip(expected_tokens, results):
            if isinstance(res, BaseException):
                per_tab_err[idx] += 1
                total_errors += 1
                isolation_ok = False
                continue
            value = (
                res.get("result", {}).get("result", {}).get("value")
                if isinstance(res, dict)
                else None
            )
            if value == expected:
                per_tab_ok[idx] += 1
                total_succeeded += 1
            else:
                per_tab_err[idx] += 1
                total_errors += 1
                isolation_ok = False

    elapsed_s = time.perf_counter() - t_start
    total_cmds = len(tab_sessions) * commands_per_tab
    throughput = total_succeeded / elapsed_s if elapsed_s > 0 else 0.0

    tier = {
        "tabs": len(tab_sessions),
        "commands_per_tab": commands_per_tab,
        "commands_total": total_cmds,
        "commands_succeeded": total_succeeded,
        "errors": total_errors,
        "elapsed_s": round(elapsed_s, 6),
        "throughput_cmds_per_sec": round(throughput, 2),
        "latency_ms": summarize_latencies_ms(latencies_ms),
        "per_tab_isolation_ok": isolation_ok,
        "max_in_flight": None,
        "per_tab": [
            {
                "idx": idx,
                "target_id": tid,
                "session_id": sid,
                "succeeded": per_tab_ok[idx],
                "errors": per_tab_err[idx],
            }
            for idx, tid, sid in tab_sessions
        ],
    }
    return tier, latencies_ms, total_errors


async def run_mock_tiers(
    tab_counts: list[int],
    commands_per_tab: int,
    delay_ms: float = 0.0,
) -> list[dict[str, Any]]:
    tiers: list[dict[str, Any]] = []
    delay_s = max(0.0, delay_ms / 1000.0)
    for n in tab_counts:
        transport = MockCDPTransport(delay_s=delay_s)
        allowlist = TargetAllowlist(allowed_origins=("about:blank",))
        mgr = CDPChannelManager(transport, allowlist)
        tab_sessions: list[tuple[int, str, str]] = []
        for idx in range(n):
            tid = f"mock-target-{idx}"
            sid = f"mock-session-{idx}"
            mgr.register_tab(tid, sid, "about:blank", url="about:blank")
            tab_sessions.append((idx, tid, sid))
        tier, _lat, _err = await _measure_tier(mgr, tab_sessions, commands_per_tab)
        tier["max_in_flight"] = transport.max_in_flight
        tiers.append(tier)
    return tiers


async def run_live_tiers(
    browser_path: str,
    tab_counts: list[int],
    commands_per_tab: int,
) -> list[dict[str, Any]]:
    import websockets

    user_data_dir = tempfile.mkdtemp(prefix="cul_cdp_bench_")
    cmd = [
        browser_path,
        "--headless=new",
        "--remote-debugging-port=0",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-gpu",
        "--disable-extensions",
        f"--user-data-dir={user_data_dir}",
        "about:blank",
    ]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        ws_url = _extract_ws_url(proc)
        async with websockets.connect(ws_url, max_size=None) as ws:
            transport = LiveWebSocketCDPTransport(ws)
            await transport.start()
            browser_cmd_id = 1_000_000
            try:
                tiers: list[dict[str, Any]] = []
                for n in tab_counts:
                    allowlist = TargetAllowlist(allowed_origins=("about:blank",))
                    mgr = CDPChannelManager(transport, allowlist)
                    tab_sessions: list[tuple[int, str, str]] = []
                    for idx in range(n):
                        browser_cmd_id += 1
                        created = await transport.send_browser(
                            browser_cmd_id,
                            "Target.createTarget",
                            {"url": "about:blank"},
                        )
                        target_id = created["result"]["targetId"]
                        browser_cmd_id += 1
                        attached = await transport.send_browser(
                            browser_cmd_id,
                            "Target.attachToTarget",
                            {"targetId": target_id, "flatten": True},
                        )
                        session_id = attached["result"]["sessionId"]
                        mgr.register_tab(target_id, session_id, "about:blank", url="about:blank")
                        tab_sessions.append((idx, target_id, session_id))

                    try:
                        tier, _lat, _err = await _measure_tier(mgr, tab_sessions, commands_per_tab)
                        tiers.append(tier)
                    finally:
                        for _idx, target_id, _sid in tab_sessions:
                            browser_cmd_id += 1
                            try:
                                await transport.send_browser(
                                    browser_cmd_id,
                                    "Target.closeTarget",
                                    {"targetId": target_id},
                                )
                            except Exception:
                                pass
                return tiers
            finally:
                await transport.close()
    finally:
        _terminate_pid(proc)
        shutil.rmtree(user_data_dir, ignore_errors=True)


def run_benchmark(
    tab_counts: list[int],
    commands_per_tab: int,
    mode: str = "auto",
    browser_path: str = "",
    mock_delay_ms: float = 0.0,
) -> dict[str, Any]:
    resolved_browser = find_browser_binary(browser_path)
    if mode == "auto":
        effective_mode = "live" if (resolved_browser and _websockets_available()) else "mock"
    else:
        effective_mode = mode

    if effective_mode == "live":
        if not resolved_browser:
            raise RuntimeError("No Chromium/Edge binary found for live CDP benchmark")
        if not _websockets_available():
            raise RuntimeError("Python package 'websockets' is required for live CDP benchmark")
        tiers = asyncio.run(run_live_tiers(resolved_browser, tab_counts, commands_per_tab))
    else:
        tiers = asyncio.run(run_mock_tiers(tab_counts, commands_per_tab, delay_ms=mock_delay_ms))

    return {
        "benchmark": "cul_cdp_multitab_bench",
        "mode": effective_mode,
        "browser_path": resolved_browser if effective_mode == "live" else None,
        "timestamp_utc": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "platform": platform.platform(),
        "python_version": platform.python_version(),
        "cpu_count": os.cpu_count(),
        "commands_per_tab": commands_per_tab,
        "tiers": tiers,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Multi-tab concurrent CDP action benchmark for fractalpus.cul.cdp_channel"
    )
    parser.add_argument(
        "--tabs",
        default="1,2,4,8,16,32",
        help="Comma-separated list of tab counts to test (default: 1,2,4,8,16,32)",
    )
    parser.add_argument(
        "--commands-per-tab",
        type=int,
        default=20,
        help="Number of Runtime.evaluate commands per tab (default: 20)",
    )
    parser.add_argument(
        "--mode",
        choices=("mock", "live", "auto"),
        default="auto",
        help="Benchmark mode: mock (in-memory), live (headless Chromium/Edge), or auto",
    )
    parser.add_argument(
        "--browser-path",
        default="",
        help="Optional explicit path to Chromium/Edge binary for live mode",
    )
    parser.add_argument(
        "--mock-delay-ms",
        type=float,
        default=0.0,
        help="Simulated per-command latency in ms for mock mode (default: 0.0)",
    )
    parser.add_argument(
        "--output",
        default="",
        help="Optional path to write JSON output",
    )
    args = parser.parse_args(argv)

    tab_counts = [int(x.strip()) for x in args.tabs.split(",") if x.strip()]
    if not tab_counts or any(n <= 0 for n in tab_counts):
        parser.error("--tabs must contain positive integers")
    if args.commands_per_tab <= 0:
        parser.error("--commands-per-tab must be a positive integer")

    payload = run_benchmark(
        tab_counts=tab_counts,
        commands_per_tab=args.commands_per_tab,
        mode=args.mode,
        browser_path=args.browser_path,
        mock_delay_ms=args.mock_delay_ms,
    )
    text = json.dumps(payload, indent=2)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
