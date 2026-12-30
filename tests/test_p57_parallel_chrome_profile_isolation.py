"""P57-2 (#5383) Parallel Private Chrome Profile Isolation & Canon Law 1 Browser Farm tests.

Exercises live ``fractalpus.ghost_hands.browser_farm_v2`` and
``fractalpus.ghost_hands.browser_executor`` entrypoints directly against real
temp profile directories and a real local ``ThreadingHTTPServer``.
"""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar

import pytest

from fractalpus.ghost_hands.browser_executor import (
    TAB_STATUS_COMPLETED,
    TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF,
    BrowserExecutor,
    BrowserExecutorConfig,
    BrowserTask,
    CDPLiveTransport,
    DynamicConcurrencyGovernor,
    LoopbackHttpTransport,
    assert_read_only_cdp_expression,
    enforce_canon_law_1_browser_action,
)
from fractalpus.ghost_hands.browser_farm_v2 import (
    DynamicFarmGovernor,
    HyperParallelBrowserFarmV2,
    LoopbackHTTPFarmBackend,
    PrivateProfilePartitionManager,
    RealBrowserBridgeBackend,
    TabJob,
)
from fractalpus.ghost_hands.errors import BridgeError
from fractalpus.ghost_hands.real_browser_bridge import CanonLawViolationError
from fractalpus.ghost_hands.tier_policy import SignedLoopbackGrant


class _FarmTestHandler(BaseHTTPRequestHandler):
    """Real loopback HTTP server with clean pages, 429 rate limits, and Tier-B walls."""

    rate_limit_hits: ClassVar[dict[str, int]] = {}

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        path = self.path
        if path.startswith("/clean/"):
            body = f"<html><head><title>Clean {path}</title></head><body>OK {path}</body></html>"
            self._send(200, body)
        elif path == "/wall/captcha":
            body = "<html><head><title>Challenge</title></head><body>Please complete cf-turnstile verify you are human</body></html>"
            self._send(403, body)
        elif path == "/wall/mfa":
            body = "<html><head><title>MFA</title></head><body>Two-factor authentication: enter your verification code</body></html>"
            self._send(200, body)
        elif path in ("/wall/payment", "/wall/billing-gate"):
            body = "<html><head><title>Checkout</title></head><body>Please confirm payment and enter credit card number</body></html>"
            self._send(200, body)
        elif path == "/wall/login":
            body = "<html><head><title>Sign In</title></head><body>Sign in to continue</body></html>"
            self._send(401, body)
        elif path.startswith("/rate-limited/"):
            count = self.rate_limit_hits.get(path, 0)
            self.rate_limit_hits[path] = count + 1
            if count == 0:
                self._send(429, "<html><body>Too Many Requests</body></html>", headers={"Retry-After": "0.02"})
            else:
                self._send(200, f"<html><head><title>Recovered {path}</title></head><body>Recovered</body></html>")
        else:
            self._send(200, "<html><head><title>Default</title></head><body>Default OK</body></html>")

    def _send(self, code: int, body: str, headers: dict[str, str] | None = None) -> None:
        encoded = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(encoded)


@pytest.fixture()
def loopback_server():
    _FarmTestHandler.rate_limit_hits.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FarmTestHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", port
    finally:
        server.shutdown()
        server.server_close()


def test_parallel_private_chrome_profile_leases_and_disjoint_tab_groups(tmp_path: Path) -> None:
    """Each parallel seat gets isolated --user-data-dir, cookie jar, download dir, and disjoint tab_group_id."""
    with PrivateProfilePartitionManager(base_root=tmp_path) as mgr:
        seats = [mgr.allocate_seat(f"agent-lane-{i}", focus_theft_guard=True) for i in range(6)]

        user_data_dirs = {s.user_data_dir for s in seats}
        cookie_jars = {s.cookie_jar_path for s in seats}
        download_dirs = {s.download_dir for s in seats}
        lease_ids = {s.lease_id for s in seats}
        tab_group_ids = {s.tab_group_id for s in seats}

        assert len(user_data_dirs) == 6
        assert len(cookie_jars) == 6
        assert len(download_dirs) == 6
        assert len(lease_ids) == 6
        assert len(tab_group_ids) == 6

        # Verify launch args enforce isolated --user-data-dir and focus-theft guard flags
        args0 = seats[0].build_chrome_launch_args(headless=False)
        assert f"--user-data-dir={seats[0].user_data_dir}" in args0
        assert f"--disk-cache-dir={seats[0].cache_dir}" in args0
        assert "--silent-launch" in args0
        assert "--disable-notifications" in args0

        # Verify Preferences file records isolated lease metadata with zero cross-seat bleed
        prefs0 = json.loads((seats[0].user_data_dir / "Default" / "Preferences").read_text(encoding="utf-8"))
        prefs1 = json.loads((seats[1].user_data_dir / "Default" / "Preferences").read_text(encoding="utf-8"))
        assert prefs0["download"]["default_directory"] != prefs1["download"]["default_directory"]
        assert prefs0["fractalpus"]["lease_id"] == seats[0].lease_id
        assert prefs0["fractalpus"]["tab_group_id"] == seats[0].tab_group_id
        assert prefs0["fractalpus"]["focus_theft_guard"] is True

        # Duplicate tab_group_id across different active seats MUST be rejected
        with pytest.raises(BridgeError, match="Disjoint tab_group_id collision"):
            mgr.allocate_seat("agent-lane-collision", tab_group_id=seats[0].tab_group_id)

        # Releasing seat 0 removes only seat 0's directory and frees its tab_group_id
        released_dir = seats[0].root_dir
        assert mgr.release_seat("agent-lane-0") is True
        assert not released_dir.exists()
        assert seats[1].root_dir.exists()

        # Re-using the freed tab_group_id on a new seat now succeeds
        reclaimed = mgr.allocate_seat("agent-lane-reclaimed", tab_group_id=seats[0].tab_group_id)
        assert reclaimed.tab_group_id == seats[0].tab_group_id


def test_tier_b_pause_isolates_wall_tabs_while_siblings_complete(loopback_server, tmp_path: Path) -> None:
    """Login, MFA, CAPTCHA, and payment walls pause only their own tab while sibling tabs complete."""
    base_url, _port = loopback_server
    jobs = [
        TabJob(job_id="clean-1", url=f"{base_url}/clean/1"),
        TabJob(job_id="clean-2", url=f"{base_url}/clean/2"),
        TabJob(job_id="wall-captcha", url=f"{base_url}/wall/captcha"),
        TabJob(job_id="wall-mfa", url=f"{base_url}/wall/mfa"),
        TabJob(job_id="wall-payment", url=f"{base_url}/wall/payment"),
        TabJob(job_id="wall-login", url=f"{base_url}/wall/login"),
        TabJob(job_id="clean-3", url=f"{base_url}/clean/3"),
    ]

    backend = LoopbackHTTPFarmBackend()
    profile_mgr = PrivateProfilePartitionManager(base_root=tmp_path)
    farm = HyperParallelBrowserFarmV2(backend, profile_manager=profile_mgr)

    report = asyncio.run(farm.run_batch(jobs))
    by_id = {r.job_id: r for r in report.results}

    assert report.completed_count == 3
    assert report.paused_handoff_count == 4
    assert report.failed_count == 0
    for cid in ("clean-1", "clean-2", "clean-3"):
        assert by_id[cid].status == TAB_STATUS_COMPLETED
    for wid in ("wall-captcha", "wall-mfa", "wall-payment", "wall-login"):
        assert by_id[wid].status == TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF
        assert by_id[wid].handoff_event is not None

    # All seat partitions were cleanly released after batch completion
    assert profile_mgr.active_seats() == {}


def test_browser_executor_records_tab_group_and_pauses_immutable_walls(loopback_server) -> None:
    """BrowserExecutor propagates tab_group_id/focus_theft_guard and isolates Tier-B walls per tab."""
    base_url, port = loopback_server
    grant_clean = SignedLoopbackGrant.mint("127.0.0.1", port)
    exec_clean = BrowserExecutor(
        transport=LoopbackHttpTransport(loopback_grant=grant_clean),
        config=BrowserExecutorConfig(
            allow_loopback=True,
            loopback_grant=grant_clean,
            tab_group_id="gh-tab-p57-lane-a",
            focus_theft_guard=True,
        ),
    )
    clean_res = asyncio.run(exec_clean.execute_task(BrowserTask(url=f"{base_url}/clean/exec-1", task_id="exec-clean")))
    assert clean_res.status == TAB_STATUS_COMPLETED
    assert clean_res.metadata["tab_group_id"] == "gh-tab-p57-lane-a"
    assert clean_res.metadata["focus_theft_guard"] is True

    grant_wall = SignedLoopbackGrant.mint("127.0.0.1", port)
    exec_wall = BrowserExecutor(
        transport=LoopbackHttpTransport(loopback_grant=grant_wall),
        config=BrowserExecutorConfig(
            allow_loopback=True,
            loopback_grant=grant_wall,
            tab_group_id="gh-tab-p57-lane-b",
            focus_theft_guard=True,
        ),
    )
    wall_res = asyncio.run(exec_wall.execute_task(BrowserTask(url=f"{base_url}/wall/billing-gate", task_id="exec-payment")))
    assert wall_res.status == TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF
    assert wall_res.wall == "outbound_financial_spend"
    assert wall_res.metadata["tab_group_id"] == "gh-tab-p57-lane-b"
    assert wall_res.metadata["focus_theft_guard"] is True


def test_canon_law_1_blocks_cdp_js_mutation_and_non_loopback_urllib_bypass() -> None:
    """Canon Law 1 allows read-only perception and OS hardware input, blocking JS injection and urllib bypasses."""
    # Read-only perception expressions pass
    assert_read_only_cdp_expression("document.title")
    assert_read_only_cdp_expression("document.querySelector('#btn').getBoundingClientRect()")
    assert_read_only_cdp_expression("performance.getEntriesByType('navigation')[0]")

    # DOM mutation JS expressions are blocked
    for bad_expr in (
        "document.querySelector('#submit').click()",
        "document.querySelector('#email').value = 'test@example.com'",
        "el.dispatchEvent(new Event('input'))",
        "document.forms[0].submit()",
        "el.innerHTML = '<span>injected</span>'",
    ):
        with pytest.raises(CanonLawViolationError):
            assert_read_only_cdp_expression(bad_expr)

    # OS hardware mechanisms pass; banned bypass mechanisms raise CanonLawViolationError
    enforce_canon_law_1_browser_action("click", mechanism="os_hardware_mouse")
    enforce_canon_law_1_browser_action("type", mechanism="os_hardware_keyboard")
    for banned in ("cdp_runtime_evaluate", "js_injection", "urllib_bypass", "curl_bypass", "wm_settext"):
        with pytest.raises(CanonLawViolationError):
            enforce_canon_law_1_browser_action("click", mechanism=banned)

    # Non-loopback URLs are rejected by both LoopbackHttpTransport and LoopbackHTTPFarmBackend
    transport = LoopbackHttpTransport()
    with pytest.raises(CanonLawViolationError):
        transport._sync_fetch("https://example.com/download.zip", validate=False)

    farm_backend = LoopbackHTTPFarmBackend()
    with pytest.raises(CanonLawViolationError):
        farm_backend._sync_fetch("https://example.com/download.zip")


def test_cdp_live_transport_hardware_dispatcher_avoids_js_mutation() -> None:
    """CDPLiveTransport with hardware_dispatcher uses read-only bounding-box perception + OS hardware input."""
    dispatched: list[dict[str, Any]] = []
    evaluated_exprs: list[str] = []

    class _FakeTab:
        session_id = "sid-1"

    class _FakeChannel:
        async def create_tab(self, url: str = "about:blank", timeout: float = 30.0) -> _FakeTab:
            return _FakeTab()

        async def navigate(self, session_id: str, url: str, timeout: float = 30.0) -> dict[str, Any]:
            return {"status": 200}

        async def evaluate(
            self, session_id: str, expression: str, return_by_value: bool = True, timeout: float = 30.0
        ) -> Any:
            evaluated_exprs.append(expression)
            assert_read_only_cdp_expression(expression)
            if "getBoundingClientRect" in expression:
                return {"found": True, "x": 120.0, "y": 240.0}
            if "location.href" in expression:
                return "https://example.test/after"
            if "responseStatus" in expression:
                return 200
            return "<html><head><title>After</title></head><body>Clicked</body></html>"

        async def close_tab(self, session_id: str) -> None:
            return None

    def _hw_dispatch(**kwargs: Any) -> dict[str, Any]:
        dispatched.append(kwargs)
        return {"ok": True}

    transport = CDPLiveTransport(hardware_dispatcher=_hw_dispatch, enforce_hardware_input=True)
    transport._channel = _FakeChannel()

    res = asyncio.run(
        transport.action("https://example.test/page", action="click", selector="#buy-btn")
    )
    assert res["status_code"] == 200
    assert len(dispatched) == 1
    assert dispatched[0]["action"] == "click"
    assert dispatched[0]["x"] == 120.0
    assert dispatched[0]["y"] == 240.0
    assert len(evaluated_exprs) >= 1

    # Strict hardware enforcement without a dispatcher MUST raise CanonLawViolationError
    strict_no_hw = CDPLiveTransport(enforce_hardware_input=True)
    strict_no_hw._channel = _FakeChannel()
    with pytest.raises(CanonLawViolationError):
        asyncio.run(strict_no_hw.action("https://example.test/page", action="click", selector="#buy-btn"))


def test_real_browser_bridge_backend_respects_focus_theft_guard() -> None:
    """RealBrowserBridgeBackend stores tab_group_id and focus_theft_guard cleanly."""
    backend = RealBrowserBridgeBackend(
        tab_group_id="gh-tab-isolated-01",
        focus_theft_guard=True,
    )
    assert backend._tab_group_id == "gh-tab-isolated-01"
    assert backend._focus_theft_guard is True


def test_headroom_governor_scales_dynamically_with_zero_invented_caps(loopback_server, tmp_path: Path) -> None:
    """DynamicFarmGovernor and DynamicConcurrencyGovernor scale with live RAM headroom and AIMD 429 backoff."""
    low_ram_gov = DynamicFarmGovernor(
        min_free_ram_gb=2.0,
        per_tab_ram_mb=180.0,
        headroom_probe=lambda: {"ram_available_bytes": 4 * 1024**3, "cpu_count": 8},
    )
    high_ram_gov = DynamicFarmGovernor(
        min_free_ram_gb=2.0,
        per_tab_ram_mb=180.0,
        headroom_probe=lambda: {"ram_available_bytes": 64 * 1024**3, "cpu_count": 32},
    )
    low_conc, _ = low_ram_gov.compute_admissible_concurrency()
    high_conc, _ = high_ram_gov.compute_admissible_concurrency()
    assert high_conc > low_conc
    assert high_conc > 100  # Proves zero invented MAX_TABS / HARD_CAP_* ceiling

    conc_gov = DynamicConcurrencyGovernor()
    assert conc_gov.compute_concurrency(12) >= 1

    # Verify live 429 Retry-After AIMD recovery through HyperParallelBrowserFarmV2
    base_url, _port = loopback_server
    jobs = [TabJob(job_id=f"rl-{i}", url=f"{base_url}/rate-limited/{i}") for i in range(4)]
    farm = HyperParallelBrowserFarmV2(
        LoopbackHTTPFarmBackend(),
        profile_manager=PrivateProfilePartitionManager(base_root=tmp_path),
    )
    report = asyncio.run(farm.run_batch(jobs))
    assert report.completed_count == 4
    assert report.total_429_backoffs >= 4
