"""Stage-0 behavioral tests for L2-B web_swarm, hybrid_dispatch & CLI hardening.

Covers:
- RL-06: Bounded AXTree depth=8 & JPEG q75 defaults (omitting quality for PNG)
- RL-10: HUMAN_HANDOFF_REQUIRED tab preserved open while siblings finish & close
- HTTP 401/403/407 -> clean Tier-B handoff pause (preserved open)
- HTTP 429 -> Retry-After seconds & HTTP-date parsing, backoff+jitter, exhaustion
- arxiv.org / *.arxiv.org >= 3.0s DomainRateLimiter pacing
- B3: _unpack_bbox_xywh tuple/dict unpack & UniversalWebGrounder Tier-2 center
- B4: ElementStore.lookup_tier0 wired in HybridDispatcher & UniversalWebGrounder
- jev_live opt-in honesty (live=False default, live=True explicit)
- Rev-28 zero invented hard caps: MAX_SWARM_TABS absent, 64/128/256 verbatim,
  max_tabs=None dynamic RAM-adaptive sizing & live backpressure
- CLI defaults & attach-browser browser_ws_url token redaction
"""

from __future__ import annotations

import asyncio
import base64
import datetime as _dt
import email.utils
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from fractalpus.cul.cdp_channel import CDPChannelManager, TargetAllowlist
from fractalpus.cul.element_store import ElementStore
from fractalpus.cul.hybrid_dispatch import (
    DEFAULT_AX_TREE_DEPTH,
    DEFAULT_SCREENSHOT_FORMAT,
    DEFAULT_SCREENSHOT_QUALITY,
    HybridDispatcher,
    LiveCDPActuator,
    UniversalWebGrounder,
    _unpack_bbox_xywh,
)
from fractalpus.cul.web_swarm import (
    STATUS_ERROR,
    STATUS_HUMAN_HANDOFF_REQUIRED,
    STATUS_OK,
    DomainRateLimiter,
    TabActionStep,
    TabTaskSpec,
    WebSwarmOrchestrator,
    _parse_retry_after_seconds,
)
from fractalpus.cul import web_swarm as web_swarm_mod


def _load_cul_multitab_cli() -> Any:
    mod_name = "cul_multitab_cli_test"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    cli_path = Path(__file__).resolve().parents[1] / "scripts" / "cul_multitab_cli.py"
    spec = importlib.util.spec_from_file_location(mod_name, cli_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


cul_multitab_cli = _load_cul_multitab_cli()

_FAKE_IMG_B64 = base64.b64encode(b"fake-image-bytes").decode("ascii")


class _ScriptedCDPTransport:
    """Minimal in-memory flattened CDP transport capturing commands and params."""

    def __init__(self, *, pages: dict[str, dict[str, Any]] | None = None) -> None:
        self.pages = dict(pages or {})
        self.commands: list[dict[str, Any]] = []
        self.closed_targets: list[str] = []
        self._next_tid = 0
        self._session_url: dict[str, str] = {}
        self._nav_counts: dict[str, int] = {}

    async def send(self, payload: dict[str, Any]) -> dict[str, Any]:
        cmd_id = payload["id"]
        method = payload["method"]
        params = dict(payload.get("params") or {})
        session_id = payload.get("sessionId")
        self.commands.append({"method": method, "params": params, "sessionId": session_id})

        if method == "Target.createTarget":
            self._next_tid += 1
            return {"id": cmd_id, "result": {"targetId": f"target-{self._next_tid}"}}
        if method == "Target.attachToTarget":
            tid = str(params["targetId"])
            return {"id": cmd_id, "result": {"sessionId": f"sess-{tid}"}}
        if method == "Target.closeTarget":
            self.closed_targets.append(str(params["targetId"]))
            return {"id": cmd_id, "result": {"success": True}}
        if method in ("Emulation.setFocusEmulationEnabled", "Network.enable", "Accessibility.enable"):
            return {"id": cmd_id, "result": {}}
        if method == "Page.navigate":
            url = str(params["url"])
            if session_id:
                self._session_url[session_id] = url
            self._nav_counts[url] = self._nav_counts.get(url, 0) + 1
            page = self.pages.get(url, {})
            seq = page.get("nav_sequence")
            if isinstance(seq, list) and seq:
                idx = min(self._nav_counts[url] - 1, len(seq) - 1)
                return {"id": cmd_id, "result": dict(seq[idx])}
            result: dict[str, Any] = {"frameId": "frame-1"}
            for key in ("httpStatus", "statusCode", "status", "headers", "retryAfter"):
                if key in page:
                    result[key] = page[key]
            return {"id": cmd_id, "result": result}
        if method == "Accessibility.getFullAXTree":
            return {"id": cmd_id, "result": {"nodes": [{"role": {"value": "button"}, "name": {"value": "Go"}}]}}
        if method == "Page.captureScreenshot":
            return {"id": cmd_id, "result": {"data": _FAKE_IMG_B64}}
        if method == "Runtime.evaluate":
            expr = str(params.get("expression") or "")
            url = self._session_url.get(session_id or "", "https://example.com")
            page = self.pages.get(url, {})
            if expr == "document.readyState":
                return {"id": cmd_id, "result": {"result": {"type": "string", "value": "complete"}}}
            if "performance.getEntriesByType('navigation')" in expr:
                return {"id": cmd_id, "result": {"result": {"value": page.get("perf_status")}}}
            if "outerHTML.slice(0, 60000)" in expr:
                return {
                    "id": cmd_id,
                    "result": {
                        "result": {
                            "type": "object",
                            "value": {
                                "url": page.get("final_url", url),
                                "title": page.get("title", "Normal Page"),
                                "text": page.get("text", "Hello world content"),
                                "html": page.get("html", "<html><body><p>Hello world</p></body></html>"),
                            },
                        }
                    },
                }
            return {"id": cmd_id, "result": {"result": {"value": page.get("text", "Hello world content")}}}
        return {"id": cmd_id, "result": {}}


def _allow_all() -> TargetAllowlist:
    return TargetAllowlist(
        allow_public_https=True,
        dns_resolver=lambda _host: ["93.184.216.34"],
    )


# ---------------------------------------------------------------------------
# RL-06: Bounded AXTree depth=8 & JPEG q75 defaults
# ---------------------------------------------------------------------------


def test_rl06_grounder_and_actuator_defaults() -> None:
    transport = _ScriptedCDPTransport()
    manager = CDPChannelManager(transport, allowlist=_allow_all())
    manager.register_tab("t1", "s1", "https://example.com")

    grounder = UniversalWebGrounder()
    nodes = asyncio.run(grounder._fetch_ax_tree_best_effort(manager, "s1"))
    assert len(nodes) == 1
    ax_cmds = [c for c in transport.commands if c["method"] == "Accessibility.getFullAXTree"]
    assert ax_cmds[-1]["params"] == {"depth": DEFAULT_AX_TREE_DEPTH}

    actuator = LiveCDPActuator(manager=manager, session_id="s1")
    asyncio.run(actuator.get_full_ax_tree())
    ax_cmds = [c for c in transport.commands if c["method"] == "Accessibility.getFullAXTree"]
    assert ax_cmds[-1]["params"] == {"depth": 8}

    asyncio.run(actuator.capture_screenshot())
    shot_cmds = [c for c in transport.commands if c["method"] == "Page.captureScreenshot"]
    assert shot_cmds[-1]["params"] == {"format": "jpeg", "quality": 75}

    asyncio.run(actuator.capture_screenshot(fmt="png"))
    shot_cmds = [c for c in transport.commands if c["method"] == "Page.captureScreenshot"]
    assert shot_cmds[-1]["params"] == {"format": "png"}
    assert "quality" not in shot_cmds[-1]["params"]


def test_rl06_webswarm_ax_depth_and_jpeg_q75() -> None:
    transport = _ScriptedCDPTransport(
        pages={"https://example.com/a": {"title": "A", "text": "body"}}
    )
    orch = WebSwarmOrchestrator(
        transport=transport,
        allowlist=_allow_all(),
        allow_public_https=True,
    )
    assert orch.ax_tree_depth == DEFAULT_AX_TREE_DEPTH
    assert orch.screenshot_format == DEFAULT_SCREENSHOT_FORMAT
    assert orch.screenshot_quality == DEFAULT_SCREENSHOT_QUALITY

    report = orch.run_tasks(
        [
            TabTaskSpec(
                tab_id="t1",
                url="https://example.com/a",
                capture_ax_tree=True,
                capture_screenshot=True,
            )
        ]
    )
    assert report.tabs_succeeded == 1
    ax_cmd = next(c for c in transport.commands if c["method"] == "Accessibility.getFullAXTree")
    assert ax_cmd["params"] == {"depth": 8}
    shot_cmd = next(c for c in transport.commands if c["method"] == "Page.captureScreenshot")
    assert shot_cmd["params"] == {"format": "jpeg", "quality": 75}


# ---------------------------------------------------------------------------
# RL-10: HUMAN_HANDOFF_REQUIRED tab preserved open while siblings finish & close
# ---------------------------------------------------------------------------


def test_rl10_handoff_tab_preserved_open_siblings_closed() -> None:
    transport = _ScriptedCDPTransport(
        pages={
            "https://example.com/ok": {"title": "Docs", "text": "Normal article"},
            "https://example.com/challenge": {
                "title": "Just a moment...",
                "text": "Verify you are human",
                "html": "<html><body><div class='cf-turnstile'></div>Verify you are human</body></html>",
            },
        }
    )
    orch = WebSwarmOrchestrator(
        transport=transport,
        allowlist=_allow_all(),
        allow_public_https=True,
        max_tabs=2,
    )
    report = orch.run_tasks(
        [
            TabTaskSpec(tab_id="ok-tab", url="https://example.com/ok"),
            TabTaskSpec(tab_id="handoff-tab", url="https://example.com/challenge"),
        ]
    )
    by_id = {r.tab_id: r for r in report.results}
    assert by_id["ok-tab"].status == STATUS_OK
    assert by_id["ok-tab"].tab_preserved_open is False
    assert by_id["handoff-tab"].status == STATUS_HUMAN_HANDOFF_REQUIRED
    assert by_id["handoff-tab"].tab_preserved_open is True
    assert by_id["handoff-tab"].target_id in report.preserved_handoff_target_ids
    assert by_id["ok-tab"].target_id in transport.closed_targets
    assert by_id["handoff-tab"].target_id not in transport.closed_targets


# ---------------------------------------------------------------------------
# HTTP 401/403/407 handoff + HTTP 429 Retry-After backoff/jitter
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status_code", [401, 403, 407])
def test_http_auth_statuses_trigger_tier_b_handoff_and_preserve_tab(status_code: int) -> None:
    url = f"https://example.com/status-{status_code}"
    transport = _ScriptedCDPTransport(
        pages={url: {"title": f"HTTP {status_code}", "text": "Gate", "httpStatus": status_code}}
    )
    orch = WebSwarmOrchestrator(
        transport=transport,
        allowlist=_allow_all(),
        allow_public_https=True,
    )
    report = orch.run_tasks([TabTaskSpec(tab_id="auth", url=url)])
    res = report.results[0]
    assert res.status == STATUS_HUMAN_HANDOFF_REQUIRED
    assert res.http_status_code == status_code
    assert res.tab_preserved_open is True
    assert res.target_id not in transport.closed_targets


def test_http_429_retry_after_seconds_and_http_date() -> None:
    assert _parse_retry_after_seconds("2.5") == pytest.approx(2.5)
    now_ts = _dt.datetime(2026, 12, 25, 12, 0, 0, tzinfo=_dt.timezone.utc).timestamp()
    future_hdr = email.utils.formatdate(now_ts + 7, usegmt=True)
    assert _parse_retry_after_seconds(future_hdr, now_ts=now_ts) == pytest.approx(7.0, abs=0.5)

    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    url = "https://example.com/rate-limited"
    transport = _ScriptedCDPTransport(
        pages={
            url: {
                "nav_sequence": [
                    {"httpStatus": 429, "headers": {"Retry-After": "1.5"}},
                    {"httpStatus": 200},
                ],
                "title": "Recovered",
                "text": "OK after retry",
            }
        }
    )
    orch = WebSwarmOrchestrator(
        transport=transport,
        allowlist=_allow_all(),
        allow_public_https=True,
        sleep_fn=fake_sleep,
        jitter_fn=lambda _span: 0.1,
    )
    report = orch.run_tasks([TabTaskSpec(tab_id="r1", url=url)])
    res = report.results[0]
    assert res.status == STATUS_OK
    assert res.retry_count == 1
    assert res.retry_after_s == pytest.approx(1.5)
    assert sleeps and sleeps[0] == pytest.approx(1.6)


def test_http_429_exhaustion_returns_clean_error() -> None:
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    url = "https://example.com/always-429"
    transport = _ScriptedCDPTransport(
        pages={url: {"httpStatus": 429, "headers": {"Retry-After": "0.5"}}}
    )
    orch = WebSwarmOrchestrator(
        transport=transport,
        allowlist=_allow_all(),
        allow_public_https=True,
        max_429_retries=2,
        sleep_fn=fake_sleep,
        jitter_fn=lambda _span: 0.0,
    )
    report = orch.run_tasks([TabTaskSpec(tab_id="r-fail", url=url)])
    res = report.results[0]
    assert res.status == STATUS_ERROR
    assert res.http_status_code == 429
    assert res.retry_count == 2
    assert len(sleeps) == 2


# ---------------------------------------------------------------------------
# arxiv.org >= 3.0s DomainRateLimiter pacing
# ---------------------------------------------------------------------------


def test_arxiv_domain_rate_limiter_enforces_3s_spacing() -> None:
    now = [100.0]
    sleeps: list[float] = []

    def clock() -> float:
        return now[0]

    async def fake_sleep(dt: float) -> None:
        sleeps.append(dt)
        now[0] += dt

    limiter = DomainRateLimiter(clock_fn=clock, sleep_fn=fake_sleep)

    async def _run() -> None:
        w1 = await limiter.wait_turn("arxiv.org")
        w2 = await limiter.wait_turn("export.arxiv.org")
        w3 = await limiter.wait_turn("sub.arxiv.org")
        assert w1 == 0.0
        assert w2 == pytest.approx(3.0)
        assert w3 == pytest.approx(3.0)

    asyncio.run(_run())
    assert sleeps == [pytest.approx(3.0), pytest.approx(3.0)]


# ---------------------------------------------------------------------------
# B3: _unpack_bbox_xywh & Tier-2 center calculation
# ---------------------------------------------------------------------------


def test_b3_unpack_bbox_xywh_and_tier2_center() -> None:
    assert _unpack_bbox_xywh((10, 20, 100, 40)) == (10.0, 20.0, 100.0, 40.0)
    assert _unpack_bbox_xywh({"x": 5, "y": 15, "width": 50, "height": 30}) == (5.0, 15.0, 50.0, 30.0)
    assert _unpack_bbox_xywh({"x1": 10, "y1": 20, "x2": 110, "y2": 60}) == (10.0, 20.0, 100.0, 40.0)
    assert _unpack_bbox_xywh({"left": 1, "top": 2, "right": 11, "bottom": 22}) == (1.0, 2.0, 10.0, 20.0)
    assert _unpack_bbox_xywh("bad") is None

    class _FakeMatch:
        bbox_px = (100, 200, 80, 40)
        confidence = 0.91
        tile_id = "tile-0"

    class _FakeVisResult:
        abstained = False
        matches = [_FakeMatch()]
        requests_made = 1
        estimated_cost_usd = 0.001
        answered_model = "jev-vision"

    class _FakePyramid:
        def find_target(self, *_args: Any, **_kwargs: Any) -> _FakeVisResult:
            return _FakeVisResult()

    transport = _ScriptedCDPTransport()
    manager = CDPChannelManager(transport, allowlist=_allow_all())
    manager.register_tab("t1", "s1", "https://example.com")
    grounder = UniversalWebGrounder(vision_pyramid=_FakePyramid())

    grounded = asyncio.run(
        grounder.ground(
            manager=manager,
            session_id="s1",
            target="Submit",
            origin="https://example.com",
            force_vision=True,
        )
    )
    assert grounded is not None
    assert grounded.tier == "tier2_jev_vision"
    assert grounded.bbox == (100.0, 200.0, 80.0, 40.0)
    assert grounded.x == pytest.approx(140.0)
    assert grounded.y == pytest.approx(220.0)
    shot_cmd = next(c for c in transport.commands if c["method"] == "Page.captureScreenshot")
    assert shot_cmd["params"] == {"format": "jpeg", "quality": 75}


# ---------------------------------------------------------------------------
# B4: ElementStore.lookup_tier0 wired in HybridDispatcher & UniversalWebGrounder
# ---------------------------------------------------------------------------


def test_b4_lookup_tier0_hit_and_demoted_viewport_rejection(tmp_path: Path) -> None:
    store = ElementStore(tmp_path / "elements.db")
    store.upsert(
        app_origin="https://example.com",
        route_pattern="/app",
        element_key="save_btn",
        role_tag="button",
        visible_text="Save",
        bbox=(20.0, 40.0, 80.0, 30.0),
        viewport_hash="vp-1",
        locator={"selector": "#save"},
    )
    store.record_success("https://example.com", "/app", "save_btn")

    transport = _ScriptedCDPTransport()
    manager = CDPChannelManager(transport, allowlist=_allow_all())
    manager.register_tab("t1", "s1", "https://example.com")
    grounder = UniversalWebGrounder(element_store=store)

    # Tier-0 hit returns immediately with zero CDP commands and 0 VLM tokens.
    hit = asyncio.run(
        grounder.ground(
            manager=manager,
            session_id="s1",
            target="button:Save",
            origin="https://example.com",
            route_pattern="/app",
            viewport_hash="vp-1",
        )
    )
    assert hit is not None
    assert hit.tier == "tier0_element_store"
    assert hit.vlm_tokens_used == 0
    assert hit.x == pytest.approx(60.0)
    assert hit.y == pytest.approx(55.0)
    assert transport.commands == []

    # HybridDispatcher honors viewport_hash mismatch (returns None, no bypass to .search())
    dispatcher = HybridDispatcher(element_store=store)
    miss = dispatcher._try_a11y_ref(
        "t1", "button:Save", "button", "Save", "https://example.com",
        route_pattern="/app", viewport_hash="vp-WRONG",
    )
    assert miss is None

    ok_hit = dispatcher._try_a11y_ref(
        "t1", "button:Save", "button", "Save", "https://example.com",
        route_pattern="/app", viewport_hash="vp-1",
    )
    assert isinstance(ok_hit, dict)
    assert ok_hit["tier"] == "tier0_element_store"
    assert ok_hit["hit"] == "save_btn"

    # Demoted record is rejected by lookup_tier0
    for _ in range(store.max_fail_count):
        store.record_failure("https://example.com", "/app", "save_btn")
    demoted_hit = dispatcher._try_a11y_ref(
        "t1", "button:Save", "button", "Save", "https://example.com",
        route_pattern="/app", viewport_hash="vp-1",
    )
    assert demoted_hit is None


# ---------------------------------------------------------------------------
# jev_live opt-in honesty
# ---------------------------------------------------------------------------


def test_jev_live_plumbing_default_false_and_opt_in_true() -> None:
    calls: list[bool] = []

    def fake_classify(capsule: dict[str, Any], query: str, live: bool = False) -> dict[str, Any]:
        calls.append(bool(live))
        return {
            "category": "relevant",
            "score": 0.9,
            "snippet": str(capsule.get("text", ""))[:20],
            "raw_chars": len(str(capsule.get("text", ""))),
            "capsule_chars": 20,
        }

    transport = _ScriptedCDPTransport(pages={"https://example.com/j": {"title": "J", "text": "x" * 100}})
    with patch.object(web_swarm_mod, "_load_jev_classify_capsule", return_value=fake_classify):
        orch = WebSwarmOrchestrator(
            transport=transport,
            allowlist=_allow_all(),
            allow_public_https=True,
        )
        assert orch.jev_live is False
        orch.run_tasks([TabTaskSpec(tab_id="j1", url="https://example.com/j")], jev_distill=True)
        orch.run_tasks(
            [TabTaskSpec(tab_id="j2", url="https://example.com/j")],
            jev_distill=True,
            jev_live=True,
        )
    assert calls == [False, True]


# ---------------------------------------------------------------------------
# Rev-28 Zero Invented Hard Caps + Live OS RAM backpressure
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("explicit_tabs", [64, 128, 256])
def test_rev28_zero_hard_caps_explicit_max_tabs_verbatim(explicit_tabs: int) -> None:
    assert not hasattr(web_swarm_mod, "MAX_SWARM_TABS")
    assert "MAX_SWARM_TABS" not in web_swarm_mod.__all__

    orch = WebSwarmOrchestrator(max_tabs=explicit_tabs, allowlist=_allow_all())
    assert orch.max_tabs == explicit_tabs
    report = orch.run_tasks([])
    assert report.max_tabs == explicit_tabs


def test_rev28_invalid_max_tabs_and_dynamic_ram_backpressure() -> None:
    with pytest.raises(ValueError):
        WebSwarmOrchestrator(max_tabs=0)
    with pytest.raises(ValueError):
        WebSwarmOrchestrator(max_tabs=-4)

    # max_tabs=None scales dynamically from live free RAM headroom
    orch_ram = WebSwarmOrchestrator(
        max_tabs=None,
        min_free_ram_mb=1024,
        est_ram_per_tab_mb=128,
        memory_probe=lambda: 1024 + (128 * 10),
    )
    assert orch_ram._resolve_effective_max_tabs(None, 50) == 10
    assert orch_ram._resolve_effective_max_tabs(None, 4) == 4

    # Live backpressure polls until RAM recovers
    readings = iter([2048, 512, 512, 2048])
    sleeps: list[float] = []

    async def fake_sleep(dt: float) -> None:
        sleeps.append(dt)

    transport = _ScriptedCDPTransport(pages={"https://example.com/bp": {"title": "BP", "text": "ok"}})
    orch_bp = WebSwarmOrchestrator(
        transport=transport,
        allowlist=_allow_all(),
        allow_public_https=True,
        min_free_ram_mb=1024,
        memory_probe=lambda: next(readings, 2048),
        memory_backpressure_poll_s=0.02,
        sleep_fn=fake_sleep,
    )
    report = orch_bp.run_tasks([TabTaskSpec(tab_id="bp", url="https://example.com/bp")])
    assert report.tabs_succeeded == 1
    assert len(sleeps) == 2


# ---------------------------------------------------------------------------
# CLI defaults & token redaction
# ---------------------------------------------------------------------------


def test_cli_web_swarm_privacy_defaults_and_attach_redaction(
    capsys: pytest.CaptureFixture[str],
) -> None:
    captured: dict[str, Any] = {}

    class _FakeReport:
        tabs_succeeded = 1
        results: tuple[Any, ...] = ()

        def to_dict(self) -> dict[str, Any]:
            return {"ok": True}

    class _FakeOrch:
        def __init__(self, **kwargs: Any) -> None:
            captured["init"] = kwargs

        def run_tasks(self, _tasks: Any, **kwargs: Any) -> _FakeReport:
            captured["run"] = kwargs
            return _FakeReport()

    with patch.object(cul_multitab_cli, "WebSwarmOrchestrator", _FakeOrch):
        rc = cul_multitab_cli.main(["web-swarm", "--urls", "https://example.com", "--json"])
    assert rc == 0
    assert captured["init"]["max_tabs"] is None
    assert captured["init"]["browser_mode"] == "persistent_profile"
    assert captured["init"]["allow_live_browser_attach"] is False
    assert captured["init"]["allow_public_https"] is False
    assert captured["init"]["ax_tree_depth"] == 8
    assert captured["init"]["screenshot_format"] == "jpeg"
    assert captured["init"]["screenshot_quality"] == 75
    assert captured["init"]["min_free_ram_mb"] == 1024
    assert captured["run"]["jev_live"] is False
    capsys.readouterr()

    class _FakeSession:
        browser_ws_url = "ws://127.0.0.1:9222/devtools/browser/SECRET-TOKEN-123"
        http_url = "http://127.0.0.1:9222"
        initial_user_target_ids = ("u1",)

        def info(self) -> None:
            return None

    with patch.object(
        cul_multitab_cli,
        "_resolve_real_browser_bridge",
        return_value=(
            lambda **_kw: _FakeSession(),
            lambda **_kw: [object()],
            lambda **_kw: "chrome --user-data-dir=/tmp/fp --remote-debugging-port=9222",
        ),
    ):
        rc2 = cul_multitab_cli.main(
            ["attach-browser", "--cdp-url", "http://127.0.0.1:9222", "--allow-live-browser-attach", "--json"]
        )
    assert rc2 == 0
    out = json.loads(capsys.readouterr().out)
    assert "SECRET-TOKEN-123" not in out["browser_ws_url"]
    assert "<redacted>" in out["browser_ws_url"]
