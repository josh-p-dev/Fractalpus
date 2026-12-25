"""Unit and real-browser smoke tests for OwnedBrowser and WebSocketCDPTransport."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from fractalpus.cul import cdp_channel
from fractalpus.cul.cdp_channel import (
    OwnedBrowser,
    WebSocketCDPTransport,
    find_chromium_executable,
    has_websockets,
)


def test_find_chromium_executable_locates_binary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Exercise real host discovery when a browser binary is installed on the runner.
    host_exe = find_chromium_executable()
    if host_exe is not None:
        assert Path(host_exe).is_file()

    # Deterministic PATH discovery (cross-OS, including headless macOS/Linux runners).
    fake_path_bin = tmp_path / "chromium"
    fake_path_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    monkeypatch.setattr(
        cdp_channel.shutil,
        "which",
        lambda name: str(fake_path_bin) if name == "chromium" else None,
    )
    monkeypatch.setattr(cdp_channel, "_WINDOWS_CHROMIUM_PATHS", ())
    found = find_chromium_executable()
    assert found == str(fake_path_bin)
    assert Path(found).is_file()

    # Deterministic fallback-path discovery when PATH lookup returns None.
    fake_fallback_bin = tmp_path / "chrome.exe"
    fake_fallback_bin.write_bytes(b"stub")
    monkeypatch.setattr(cdp_channel.shutil, "which", lambda _name: None)
    monkeypatch.setattr(cdp_channel, "_WINDOWS_CHROMIUM_PATHS", (str(fake_fallback_bin),))
    found_fallback = find_chromium_executable()
    assert found_fallback == str(fake_fallback_bin)
    assert Path(found_fallback).is_file()

    # Deterministic None return when neither PATH nor fallback paths exist.
    monkeypatch.setattr(cdp_channel, "_WINDOWS_CHROMIUM_PATHS", (str(tmp_path / "missing.exe"),))
    assert find_chromium_executable() is None


def test_has_websockets_returns_bool() -> None:
    assert isinstance(has_websockets(), bool)


@pytest.mark.skipif(
    find_chromium_executable() is None or not has_websockets(),
    reason="Requires local Chromium/Edge/Chrome binary and websockets package",
)
def test_owned_browser_real_cdp_roundtrip_and_cleanup() -> None:
    async def _run() -> None:
        with OwnedBrowser(headless=True) as browser:
            assert browser.pid is not None and browser.pid > 0
            assert browser.port is not None and browser.port > 0
            assert browser.browser_ws_url.startswith("ws://127.0.0.1:")
            profile_dir = browser.user_data_dir
            assert profile_dir.is_dir()

            async with WebSocketCDPTransport(browser.browser_ws_url) as transport:
                targets_resp = await transport.send({"id": 1, "method": "Target.getTargets"})
                targets = targets_resp["result"]["targetInfos"]
                assert any(t.get("type") == "page" for t in targets)

            page_target = browser.new_target("about:blank")
            page_ws_url = page_target["webSocketDebuggerUrl"]
            async with WebSocketCDPTransport(page_ws_url) as page_transport:
                eval_resp = await page_transport.send(
                    {
                        "id": 2,
                        "method": "Runtime.evaluate",
                        "params": {"expression": "1+1", "returnByValue": True},
                    }
                )
                assert eval_resp["result"]["result"]["value"] == 2

            proc = browser._proc
            assert proc is not None

        assert proc.poll() is not None, "Owned browser process must be terminated on exit"
        assert not profile_dir.exists(), "Isolated user_data_dir must be removed on exit"

    asyncio.run(_run())
