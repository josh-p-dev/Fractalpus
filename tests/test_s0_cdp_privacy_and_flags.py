"""Behavioral tests for S0 CDP privacy rails, profile locking, redaction, and Chromium flags."""

from __future__ import annotations

import asyncio
import inspect
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from fractalpus.cul import cdp_channel, real_browser_bridge
from fractalpus.cul.cdp_channel import (
    CDPChannelManager,
    CHROMIUM_ANTI_THROTTLING_FLAGS,
    DEFAULT_CDP_DENIED_METHOD_PATTERNS,
    DEFAULT_DISK_CACHE_SIZE_BYTES,
    OwnedBrowser,
    PROFILE_LOCK_FILENAME,
    ProfileDirectoryLock,
    TargetAllowlist,
    WindowsJobObject,
    is_cdp_method_denied,
    redact_cdp_tokens,
    redact_cdp_value,
)
from fractalpus.cul.errors import BlockedOriginError, BridgeError, PermissionDeniedError
from fractalpus.cul.real_browser_bridge import (
    BridgeAttachResult,
    DiscoveredCDPEndpoint,
    PersistentSwarmBrowser,
    UserBrowserSession,
    acquire_real_browser,
    attach_user_browser,
    generate_user_cdp_launch_hint,
)


class _FakeTransport:
    def __init__(self, handler: Any = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self._handler = handler

    async def send(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.sent.append(payload)
        if self._handler is not None:
            return self._handler(payload)
        return {"id": payload["id"], "result": {}}


class _FakeProc:
    def __init__(self, pid: int = 42424) -> None:
        self.pid = pid
        self.returncode: int | None = None
        self.stderr = None
        self._terminated = False

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self._terminated = True
        self.returncode = 0

    def wait(self, timeout: float | None = None) -> int:
        self.returncode = 0
        return 0

    def kill(self) -> None:
        self.returncode = -9


def _make_endpoint(port: int = 9222, token: str = "secret-tok-123") -> DiscoveredCDPEndpoint:
    return DiscoveredCDPEndpoint(
        browser_name="chrome",
        port=port,
        http_url=f"http://127.0.0.1:{port}",
        browser_ws_url=f"ws://127.0.0.1:{port}/devtools/browser/{token}",
        user_data_dir="/tmp/synthetic-profile",
        source="explicit_url",
        browser_version="Chrome/159.0",
        protocol_version="1.3",
    )


# ---------------------------------------------------------------------------
# 1. acquire_real_browser defaults & mode routing
# ---------------------------------------------------------------------------


def test_acquire_real_browser_defaults() -> None:
    sig = inspect.signature(acquire_real_browser)
    assert sig.parameters["mode"].default == "persistent_profile"
    assert sig.parameters["allow_live_browser_attach"].default is False
    assert sig.parameters["allow_public_https"].default is False


@pytest.mark.parametrize("mode", ["attach", "attach_user"])
def test_acquire_real_browser_attach_fail_closed_without_opt_in(mode: str) -> None:
    with pytest.raises(PermissionDeniedError) as exc_info:
        acquire_real_browser(mode=mode)
    assert exc_info.value.code == "LIVE_BROWSER_ATTACH_OPT_IN_REQUIRED"


def test_acquire_real_browser_auto_skips_probe_without_opt_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    probe_called = False

    def _fail_probe(**kwargs: Any) -> Any:
        nonlocal probe_called
        probe_called = True
        raise AssertionError("attach_user_browser must not be called without opt-in")

    sentinel = object()
    monkeypatch.setattr(real_browser_bridge, "attach_user_browser", _fail_probe)
    monkeypatch.setattr(real_browser_bridge, "PersistentSwarmBrowser", lambda **kw: sentinel)

    result = acquire_real_browser(mode="auto", profile_dir=tmp_path / "prof")
    assert result is sentinel
    assert probe_called is False


def test_acquire_real_browser_auto_probes_and_falls_back_on_bridge_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[str] = []

    def _probe(**kwargs: Any) -> Any:
        calls.append("attach")
        assert kwargs["allow_live_browser_attach"] is True
        raise BridgeError("no live browser")

    sentinel = object()

    def _persistent(**kwargs: Any) -> Any:
        calls.append("persistent")
        return sentinel

    monkeypatch.setattr(real_browser_bridge, "attach_user_browser", _probe)
    monkeypatch.setattr(real_browser_bridge, "PersistentSwarmBrowser", _persistent)

    result = acquire_real_browser(
        mode="auto",
        allow_live_browser_attach=True,
        profile_dir=tmp_path / "prof",
    )
    assert result is sentinel
    assert calls == ["attach", "persistent"]


# ---------------------------------------------------------------------------
# 2. attach_user_browser opt-in gate
# ---------------------------------------------------------------------------


def test_attach_user_browser_fail_closed_without_opt_in() -> None:
    with pytest.raises(PermissionDeniedError) as exc_info:
        attach_user_browser(cdp_url="http://127.0.0.1:9222")
    assert exc_info.value.code == "LIVE_BROWSER_ATTACH_OPT_IN_REQUIRED"


def test_attach_user_browser_works_with_opt_in_mocked_loopback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    endpoint = _make_endpoint(port=9333, token="abc-999")
    monkeypatch.setattr(real_browser_bridge, "_probe_cdp_http_endpoint", lambda *a, **kw: endpoint)
    monkeypatch.setattr(
        real_browser_bridge,
        "_http_get_json",
        lambda url, **kw: [{"id": "user-tab-1", "url": "https://example.com"}],
    )

    session = attach_user_browser(
        cdp_url="http://127.0.0.1:9333",
        allow_live_browser_attach=True,
    )
    assert isinstance(session, UserBrowserSession)
    assert session.initial_user_target_ids == frozenset({"user-tab-1"})
    assert session.browser_ws_url == endpoint.browser_ws_url


# ---------------------------------------------------------------------------
# 3. generate_user_cdp_launch_hint isolated --user-data-dir
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("plat", ["win32", "darwin", "linux"])
def test_generate_user_cdp_launch_hint_isolated_profile(plat: str) -> None:
    hint = generate_user_cdp_launch_hint(port=9222, platform=plat)
    assert "--remote-debugging-port=9222" in hint
    assert "--user-data-dir=" in hint
    assert "Chrome\\User Data" not in hint
    assert "Google/Chrome" not in hint


def test_generate_user_cdp_launch_hint_custom_exec_and_dir(tmp_path: Path) -> None:
    custom_dir = tmp_path / "isolated profile dir"
    hint = generate_user_cdp_launch_hint(
        port=9444,
        executable="/opt/custom/chrome",
        user_data_dir=custom_dir,
    )
    assert hint.startswith("/opt/custom/chrome ")
    assert "--remote-debugging-port=9444" in hint
    assert f'--user-data-dir="{custom_dir}"' in hint


# ---------------------------------------------------------------------------
# 4. UserBrowserSession safety, preserve_target_ids, event_handler
# ---------------------------------------------------------------------------


def test_user_browser_session_default_blocks_public_https() -> None:
    sig = inspect.signature(UserBrowserSession.__init__)
    assert sig.parameters["allow_public_https"].default is False

    endpoint = _make_endpoint()
    session = UserBrowserSession(endpoint=endpoint, transport=_FakeTransport())
    with pytest.raises(BlockedOriginError):
        asyncio.run(session.open_swarm_tab("https://example.com"))

    allow_transport = _FakeTransport(
        lambda p: {
            "id": p["id"],
            "result": (
                {"targetId": "swarm-1"}
                if p["method"] == "Target.createTarget"
                else {"sessionId": "sid-1"}
                if p["method"] == "Target.attachToTarget"
                else {}
            ),
        }
    )
    allowed_session = UserBrowserSession(
        endpoint=endpoint,
        allow_public_https=True,
        transport=allow_transport,
    )
    handle = asyncio.run(allowed_session.open_swarm_tab("https://example.com"))
    assert handle.target_id == "swarm-1"


def test_user_browser_session_protects_user_tabs_and_preserves_handoff_tabs() -> None:
    sent_methods: list[tuple[str, dict[str, Any]]] = []

    def _handler(payload: dict[str, Any]) -> dict[str, Any]:
        sent_methods.append((payload["method"], payload.get("params", {})))
        if payload["method"] == "Target.createTarget":
            idx = sum(1 for m, _ in sent_methods if m == "Target.createTarget")
            return {"id": payload["id"], "result": {"targetId": f"swarm-{idx}"}}
        if payload["method"] == "Target.attachToTarget":
            tid = payload["params"]["targetId"]
            return {"id": payload["id"], "result": {"sessionId": f"sid-{tid}"}}
        return {"id": payload["id"], "result": {}}

    session = UserBrowserSession(
        endpoint=_make_endpoint(),
        initial_user_target_ids=("user-tab-1",),
        allow_public_https=True,
        transport=_FakeTransport(_handler),
    )

    async def _run() -> None:
        h1 = await session.open_swarm_tab("https://example.com")
        h2 = await session.open_swarm_tab("https://example.com")
        assert session.channel is not None

        with pytest.raises(PermissionDeniedError) as exc_info:
            await session.channel.attach_target("user-tab-1", "https://example.com")
        assert exc_info.value.code == "PROTECTED_USER_TAB"

        closed = await session.close_swarm_tabs(preserve_target_ids=[h1.target_id])
        assert closed == [h2.target_id]
        assert h1.target_id in session.swarm_target_ids
        assert h1.target_id in session.swarm_tabs
        assert h2.target_id not in session.swarm_target_ids
        assert h2.target_id not in session.swarm_tabs

    asyncio.run(_run())


def test_user_browser_session_forwards_event_handler_to_ws_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    class _FakeWSTransport:
        def __init__(self, ws_url: str, **kwargs: Any) -> None:
            captured["ws_url"] = ws_url
            captured.update(kwargs)

        async def connect(self) -> None:
            captured["connected"] = True

        async def send(self, payload: dict[str, Any]) -> dict[str, Any]:
            return {"id": payload["id"], "result": {}}

        async def close(self) -> None:
            pass

    monkeypatch.setattr(real_browser_bridge, "WebSocketCDPTransport", _FakeWSTransport)
    on_event = lambda evt: None
    session = UserBrowserSession(endpoint=_make_endpoint(), event_handler=on_event)
    asyncio.run(session._ensure_channel(timeout=2.0))
    assert captured["event_handler"] is on_event
    assert captured["connected"] is True


# ---------------------------------------------------------------------------
# 5. ProfileDirectoryLock contention, release, stale DevToolsActivePort
# ---------------------------------------------------------------------------


def test_profile_directory_lock_contention_release_and_stale_port(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    profile.mkdir()
    stale = profile / "DevToolsActivePort"
    stale.write_text("9222\n/devtools/browser/stale\n", encoding="utf-8")

    lock1 = ProfileDirectoryLock(profile)
    lock2 = ProfileDirectoryLock(profile)

    # Fail-closed when unlocked
    with pytest.raises(BridgeError) as exc_unlocked:
        lock1.unlink_stale_devtools_active_port()
    assert exc_unlocked.value.code == "PROFILE_LOCK_NOT_HELD"
    assert stale.is_file()

    # Acquire and verify contention
    lock1.acquire()
    assert lock1.is_locked
    with pytest.raises(BridgeError) as exc_contended:
        lock2.acquire()
    assert exc_contended.value.code == "PROFILE_LOCKED"

    # Unlink stale port while holding lock
    assert lock1.unlink_stale_devtools_active_port() is True
    assert not stale.exists()

    # Release and re-acquire
    lock1.release()
    assert not lock1.is_locked
    lock2.acquire()
    assert lock2.is_locked
    lock2.release()


def test_profile_lock_integrated_with_persistent_and_owned_browser(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    profile = tmp_path / "shared-prof"
    profile.mkdir()
    lock = ProfileDirectoryLock(profile)
    lock.acquire()
    try:
        with pytest.raises(BridgeError) as exc_p:
            PersistentSwarmBrowser(profile_dir=profile, executable="fake-chrome.exe", startup_timeout=1.0)
        assert exc_p.value.code == "PROFILE_LOCKED"

        with pytest.raises(BridgeError) as exc_o:
            OwnedBrowser(executable="fake-chrome.exe", user_data_dir=profile, startup_timeout=1.0)
        assert exc_o.value.code == "PROFILE_LOCKED"
    finally:
        lock.release()


# ---------------------------------------------------------------------------
# 6. Denied CDP methods enforcement
# ---------------------------------------------------------------------------


def test_is_cdp_method_denied_patterns() -> None:
    assert "Network.get*Cookies" in DEFAULT_CDP_DENIED_METHOD_PATTERNS
    assert is_cdp_method_denied("Network.getCookies") is True
    assert is_cdp_method_denied("Network.getAllCookies") is True
    assert is_cdp_method_denied("Storage.getCookies") is True
    assert is_cdp_method_denied("IndexedDB.requestData") is True
    assert is_cdp_method_denied("Browser.getHistories") is True
    assert is_cdp_method_denied("Page.navigate") is False


def test_cdp_channel_manager_enforces_denied_methods_and_overrides() -> None:
    transport = _FakeTransport()
    allowlist = TargetAllowlist(allowed_origins=("https://example.com",))

    mgr = CDPChannelManager(transport, allowlist=allowlist)
    mgr.register_tab("t1", "s1", "https://example.com")

    async def _run() -> None:
        with pytest.raises(PermissionDeniedError) as exc_tab:
            await mgr.send_command("s1", "Network.getCookies")
        assert exc_tab.value.code == "CDP_METHOD_DENIED"

        with pytest.raises(PermissionDeniedError) as exc_browser:
            await mgr._send_browser_command("Browser.getHistories")
        assert exc_browser.value.code == "CDP_METHOD_DENIED"

        # Override via allow_sensitive_cdp=True
        mgr_sens = CDPChannelManager(transport, allowlist=allowlist, allow_sensitive_cdp=True)
        mgr_sens.register_tab("t1", "s1", "https://example.com")
        await mgr_sens.send_command("s1", "Network.getCookies")
        await mgr_sens._send_browser_command("Browser.getHistories")

        # Override via allowed_denied_methods
        mgr_allow = CDPChannelManager(
            transport,
            allowlist=allowlist,
            allowed_denied_methods=("Network.getCookies",),
        )
        mgr_allow.register_tab("t1", "s1", "https://example.com")
        await mgr_allow.send_command("s1", "Network.getCookies")
        with pytest.raises(PermissionDeniedError) as exc_still:
            await mgr_allow.send_command("s1", "Storage.getCookies")
        assert exc_still.value.code == "CDP_METHOD_DENIED"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 7. Token redaction
# ---------------------------------------------------------------------------


def test_redact_cdp_tokens_and_value() -> None:
    samples = [
        ("ws://127.0.0.1:9222/devtools/browser/abc-123-def", "/devtools/browser/<redacted>", "abc-123-def"),
        ("ws://127.0.0.1:9222/devtools/page/PAGE_TOK_9", "/devtools/page/<redacted>", "PAGE_TOK_9"),
        ("ws://127.0.0.1:9222/devtools/target/TGT_TOK_7", "/devtools/target/<redacted>", "TGT_TOK_7"),
    ]
    for raw, expected_fragment, secret in samples:
        red = redact_cdp_tokens(raw)
        assert expected_fragment in red
        assert secret not in red

    nested = {"ws": samples[0][0], "items": [samples[1][0], (samples[2][0],)]}
    red_nested = redact_cdp_value(nested)
    assert "abc-123-def" not in str(red_nested)
    assert "PAGE_TOK_9" not in str(red_nested)
    assert "TGT_TOK_7" not in str(red_nested)


def test_endpoint_and_attach_result_to_dict_redaction() -> None:
    secret = "live-cap-token-xyz"
    ep = _make_endpoint(token=secret)
    assert secret in ep.browser_ws_url
    assert secret not in ep.to_dict(redact=True)["browser_ws_url"]
    assert secret in ep.to_dict(redact=False)["browser_ws_url"]

    res = BridgeAttachResult(
        mode="attach_user",
        http_url=ep.http_url,
        browser_ws_url=ep.browser_ws_url,
        browser_name="chrome",
        profile_dir="",
        tab_group_name="Fractalpus Swarm",
        tab_group_color="purple",
        pid=None,
        user_tabs_preserved=1,
    )
    assert secret in res.browser_ws_url
    assert secret not in res.to_dict(redact=True)["browser_ws_url"]
    assert secret in res.to_dict(redact=False)["browser_ws_url"]


# ---------------------------------------------------------------------------
# 8. Anti-throttling, cache, offscreen position, and SW_SHOWNOACTIVATE flags
# ---------------------------------------------------------------------------


def test_chromium_anti_throttling_and_launch_flags_in_both_browsers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    expected_flags = (
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--disable-backgrounding-occluded-windows",
        "--disable-features=CalculateNativeWinOcclusion",
    )
    assert CHROMIUM_ANTI_THROTTLING_FLAGS == expected_flags
    assert DEFAULT_DISK_CACHE_SIZE_BYTES == 268_435_456

    recorded: list[tuple[list[str], dict[str, Any]]] = []

    def _fake_popen(args: list[str], **kwargs: Any) -> _FakeProc:
        recorded.append((list(args), dict(kwargs)))
        return _FakeProc()

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(cdp_channel, "_http_get_json", None, raising=False)
    monkeypatch.setattr(
        real_browser_bridge,
        "_http_get_json",
        lambda url, **kw: {"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/tok"},
    )
    monkeypatch.setattr(
        OwnedBrowser,
        "_http_get_json",
        lambda self, path, **kw: {"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/tok"},
    )
    monkeypatch.setattr(PersistentSwarmBrowser, "_discover_port", lambda self: 9222)
    monkeypatch.setattr(OwnedBrowser, "_discover_port", lambda self: 9222)

    p_dir = tmp_path / "p_prof"
    with PersistentSwarmBrowser(profile_dir=p_dir, executable="fake-chrome.exe", visible=False, offscreen=True):
        pass

    o_dir = tmp_path / "o_prof"
    with OwnedBrowser(executable="fake-chrome.exe", headless=False, visible=False, user_data_dir=o_dir):
        pass

    assert len(recorded) == 2
    for args, kwargs in recorded:
        for flag in expected_flags:
            assert flag in args
        assert "--disk-cache-size=268435456" in args
        assert "--window-position=-32000,-32000" in args
        if sys.platform == "win32":
            si = kwargs.get("startupinfo")
            assert si is not None
            assert si.wShowWindow == 4


# ---------------------------------------------------------------------------
# 9. WindowsJobObject real child kill (win32) + non-Windows no-op
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object test requires win32")
def test_windows_job_object_terminates_assigned_child() -> None:
    job = WindowsJobObject()
    assert job.active is True
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert job.assign_process(proc) is True
        assert proc.poll() is None
        job.terminate(exit_code=1)
        job.close()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and proc.poll() is None:
            time.sleep(0.05)
        assert proc.poll() is not None, "Assigned child process was not terminated by WindowsJobObject"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3.0)
        job.close()


def test_windows_job_object_noop_on_non_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    job = WindowsJobObject()
    assert job.active is False
    assert job.assign_process(MagicMock(pid=1234)) is False
    assert job.terminate() is False
    job.close()


# ---------------------------------------------------------------------------
# 10. No invented hard caps & __all__ exports
# ---------------------------------------------------------------------------


def test_no_invented_tab_caps_and_all_exports() -> None:
    for mod in (cdp_channel, real_browser_bridge):
        assert not hasattr(mod, "MAX_TABS")
        assert not hasattr(mod, "MAX_SWARM_TABS")

    for sym in (
        "CHROMIUM_ANTI_THROTTLING_FLAGS",
        "DEFAULT_CDP_DENIED_METHOD_PATTERNS",
        "DEFAULT_DISK_CACHE_SIZE_BYTES",
        "PROFILE_LOCK_FILENAME",
        "ProfileDirectoryLock",
        "WindowsJobObject",
        "is_cdp_method_denied",
        "redact_cdp_tokens",
        "redact_cdp_value",
    ):
        assert sym in cdp_channel.__all__

    for sym in (
        "CHROMIUM_ANTI_THROTTLING_FLAGS",
        "DEFAULT_DISK_CACHE_SIZE_BYTES",
        "PROFILE_LOCK_FILENAME",
        "ProfileDirectoryLock",
        "WindowsJobObject",
        "redact_cdp_tokens",
        "redact_cdp_value",
    ):
        assert sym in real_browser_bridge.__all__
