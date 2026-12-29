"""Real behavioral & E2E tests for HyperParallelBrowserFarmV2 (#2089)."""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
from typing import Any

import pytest

from fractalpus.commands.gh_browser_farm_cmd import COMMAND_SPEC, cmd_gh_browser_farm
from fractalpus.ghost_hands.browser_farm_v2 import (
    CDPReconnectSupervisor,
    DynamicFarmGovernor,
    HyperParallelBrowserFarmV2,
    LoopbackHTTPFarmBackend,
    TAB_STATUS_COMPLETED,
    TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF,
    TabHandoffEvent,
    TabHandoffState,
    TabJob,
    parse_retry_after,
)
from fractalpus.ghost_hands.errors import BridgeError
from fractalpus.ghost_hands.tier_policy import is_fenced_web_content


class _StressLoopbackServer:
    """Real local ThreadingHTTPServer with injectable 429 and CAPTCHA endpoints."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.request_counts: dict[str, int] = {}
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url: str = ""

    def __enter__(self) -> _StressLoopbackServer:
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:
                with parent._lock:
                    count = parent.request_counts.get(self.path, 0) + 1
                    parent.request_counts[self.path] = count

                # Small realistic latency so 36 tabs overlap concurrently.
                time.sleep(0.03)

                if self.path.startswith("/rate-limited") and count == 1:
                    body = b"<html><head><title>Too Many Requests</title></head><body>Slow down</body></html>"
                    self.send_response(429)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Retry-After", "0.1")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if self.path.startswith("/captcha-gate"):
                    body = (
                        b"<html><head><title>Security Check</title></head>"
                        b"<body><h1>Verify you are human</h1><div class='g-recaptcha'></div></body></html>"
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("X-Tier-B-Gate", "captcha")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                body = (
                    f"<html><head><title>Page {self.path}</title></head>"
                    f"<body><main>Research payload for {self.path} (hit {count})</main></body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        host, port = self._server.server_address
        self.base_url = f"http://{host}:{port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5.0)


def test_parse_retry_after_seconds_and_http_date() -> None:
    assert parse_retry_after("1.5") == pytest.approx(1.5)
    assert parse_retry_after(3) == pytest.approx(3.0)
    assert parse_retry_after(None) is None
    assert parse_retry_after("not-a-date") is None

    now = 1_700_000_000.0
    future_dt = datetime.fromtimestamp(now + 42.0, tz=timezone.utc)
    http_date = format_datetime(future_dt, usegmt=True)
    parsed = parse_retry_after(http_date, now=now)
    assert parsed is not None
    assert 41.0 <= parsed <= 43.0


def test_dynamic_governor_scales_unbounded_with_ram_and_throttles_under_pressure() -> None:
    # 64 GB free RAM, 10 GB reserve -> 54 GB usable / 180 MB per tab -> 307 tabs (NO static cap!).
    plenty_gov = DynamicFarmGovernor(
        min_free_ram_gb=10.0,
        per_tab_ram_mb=180.0,
        headroom_probe=lambda: {
            "cpu_count": 16,
            "ram_total_bytes": 128 * (1024**3),
            "ram_available_bytes": 64 * (1024**3),
        },
        cpu_load_probe=lambda: 0.25,
    )
    admissible_plenty, info_plenty = plenty_gov.compute_admissible_concurrency()
    assert admissible_plenty > 250
    assert info_plenty["free_ram_gb"] == pytest.approx(64.0)

    # Tight RAM: 10.5 GB free, 10.0 GB reserve -> 0.5 GB usable (~512 MB) / 180 MB -> 2 tabs.
    tight_gov = DynamicFarmGovernor(
        min_free_ram_gb=10.0,
        per_tab_ram_mb=180.0,
        headroom_probe=lambda: {
            "cpu_count": 16,
            "ram_total_bytes": 32 * (1024**3),
            "ram_available_bytes": int(10.5 * (1024**3)),
        },
        cpu_load_probe=lambda: 0.20,
    )
    admissible_tight, _ = tight_gov.compute_admissible_concurrency()
    assert admissible_tight == 2

    # High CPU load (0.95 > 0.85 threshold) scales down admissible concurrency proportionally.
    hot_cpu_gov = DynamicFarmGovernor(
        min_free_ram_gb=10.0,
        per_tab_ram_mb=180.0,
        cpu_pressure_threshold=0.85,
        headroom_probe=lambda: {
            "cpu_count": 16,
            "ram_total_bytes": 64 * (1024**3),
            "ram_available_bytes": 30 * (1024**3),
        },
        cpu_load_probe=lambda: 0.95,
    )
    admissible_hot, _ = hot_cpu_gov.compute_admissible_concurrency()
    # 20 GB usable / 180 MB = 113 tabs before CPU pressure; 0.95 load reduces it significantly.
    assert 1 <= admissible_hot < 100


def test_36_tab_e2e_stress_with_429_cdp_reconnect_and_isolated_tier_b_pause() -> None:
    """Real 36-tab loopback E2E stress test proving:
    - 35 sibling tabs complete unblocked while 1 tab pauses for CAPTCHA/Tier-B handoff.
    - HTTP 429 with Retry-After triggers AIMD backoff and succeeds on retry.
    - Simulated CDP WebSocket disconnect reconnects and recreates ONLY swarm-owned tabs,
      never touching protected user tabs.
    - All extracted content is fenced with UNTRUSTED_WEB_CONTENT.
    """
    protected_user_tabs = frozenset({"user-tab-001", "user-tab-002"})
    handoff_events: list[TabHandoffEvent] = []

    def fault_injector(job: TabJob, attempt: int) -> BaseException | None:
        if job.job_id == "tab-13" and attempt == 0:
            return BridgeError("CDP disconnected: WebSocket connection closed")
        return None

    with _StressLoopbackServer() as server:
        jobs: list[TabJob] = []
        for i in range(36):
            if i == 7:
                url = f"{server.base_url}/rate-limited?tab={i}"
            elif i == 21:
                url = f"{server.base_url}/captcha-gate?tab={i}"
            else:
                url = f"{server.base_url}/research/{i}"
            jobs.append(TabJob(job_id=f"tab-{i}", url=url))

        governor = DynamicFarmGovernor(
            min_free_ram_gb=10.0,
            per_tab_ram_mb=180.0,
            headroom_probe=lambda: {
                "cpu_count": 16,
                "ram_total_bytes": 64 * (1024**3),
                "ram_available_bytes": 32 * (1024**3),
            },
        )
        supervisor = CDPReconnectSupervisor(
            max_reconnect_attempts=3,
            base_backoff_s=0.01,
            backoff_ceiling_s=0.1,
        )
        handoff_state = TabHandoffState(on_handoff=handoff_events.append)
        backend = LoopbackHTTPFarmBackend(
            protected_user_target_ids=protected_user_tabs,
            fault_injector=fault_injector,
        )
        farm = HyperParallelBrowserFarmV2(
            backend,
            governor=governor,
            supervisor=supervisor,
            handoff_state=handoff_state,
        )

        report = asyncio.run(farm.run_batch(jobs))

    assert report.total_jobs == 36
    assert report.completed_count == 35
    assert report.paused_handoff_count == 1
    assert report.failed_count == 0
    assert report.peak_concurrency >= 8
    assert report.total_429_backoffs >= 1
    assert report.total_reconnects >= 1
    assert backend.reconnect_calls >= 1

    # Protected user tabs must NEVER be touched or closed.
    for user_tid in protected_user_tabs:
        assert user_tid not in backend.closed_swarm_targets

    by_id = {r.job_id: r for r in report.results}
    assert by_id["tab-7"].status == TAB_STATUS_COMPLETED
    assert by_id["tab-7"].backoff_429_count >= 1

    assert by_id["tab-13"].status == TAB_STATUS_COMPLETED
    assert by_id["tab-13"].reconnect_count == 1

    assert by_id["tab-21"].status == TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF
    assert by_id["tab-21"].handoff_event is not None
    assert len(handoff_events) == 1
    assert handoff_events[0].job_id == "tab-21"

    # Every completed tab's content excerpt must be properly fenced.
    for r in report.results:
        if r.status == TAB_STATUS_COMPLETED:
            assert is_fenced_web_content(r.content_excerpt)


def test_tab_handoff_explicit_human_resume() -> None:
    async def _run() -> None:
        state = TabHandoffState()
        ev = state.pause_tab(
            tab_id="swarm-tab-99",
            job_id="job-99",
            url="https://example.com/login",
            reason="Login wall detected",
            rule_id="LOGIN_WALL",
        )
        assert ev.status == TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF

        async def _operator_resumes() -> None:
            await asyncio.sleep(0.02)
            state.resume_tab("job-99", operator_note="User completed MFA")

        resumer = asyncio.create_task(_operator_resumes())
        resumed = await state.wait_for_resume("job-99", timeout=1.0)
        await resumer
        assert resumed is True
        updated = state.get_event("job-99")
        assert updated is not None
        assert updated.resumed_at is not None
        assert updated.operator_note == "User completed MFA"

    asyncio.run(_run())


def test_cli_command_spec_and_loopback_smoke(capsys: pytest.CaptureFixture[str]) -> None:
    assert COMMAND_SPEC.name == "gh-browser-farm"
    args = argparse.Namespace(
        mode="loopback-smoke",
        tabs=36,
        urls=[],
        min_free_ram_gb=0.0,
        per_tab_ram_mb=128.0,
        cdp_url=None,
        profile_dir=None,
        json=True,
    )
    rc = cmd_gh_browser_farm(args)
    assert rc == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["total_jobs"] == 36
    assert payload["completed_count"] == 36
    assert payload["failed_count"] == 0
