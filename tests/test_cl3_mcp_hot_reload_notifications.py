"""Real filesystem tests for zero-restart MCP hot-reload notifications."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from fractalpus.mcp_server.discovery import (
    get_active_catalog,
    register_hot_reload_listener,
    start_hot_reload_watcher,
    stop_hot_reload_watcher,
    unregister_hot_reload_listener,
)
from fractalpus.mcp_server.hot_reload_watcher import (
    RESOURCES_LIST_CHANGED_METHOD,
    TOOLS_LIST_CHANGED_METHOD,
    HotReloadWatcher,
    build_resources_list_changed_notification,
    build_tools_list_changed_notification,
)


def _wait_for(predicate: Any, timeout_s: float = 0.5, step_s: float = 0.01) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step_s)
    return bool(predicate())


def test_notification_builders() -> None:
    assert build_tools_list_changed_notification() == {
        "jsonrpc": "2.0",
        "method": TOOLS_LIST_CHANGED_METHOD,
    }
    assert build_resources_list_changed_notification() == {
        "jsonrpc": "2.0",
        "method": RESOURCES_LIST_CHANGED_METHOD,
    }


def test_epoch_bump_emits_tools_list_changed_under_500ms(tmp_path: Path) -> None:
    epoch_path = tmp_path / "upgrade_epoch.json"
    epoch_path.write_text(json.dumps({"epoch": 1}), encoding="utf-8")

    received: list[dict[str, Any]] = []
    watcher = HotReloadWatcher(
        epoch_path=epoch_path,
        poll_interval_s=0.02,
        debounce_s=0.02,
    )
    watcher.register_listener(received.append)
    watcher.start()
    try:
        t0 = time.monotonic()
        epoch_path.write_text(json.dumps({"epoch": 2}), encoding="utf-8")
        assert _wait_for(
            lambda: any(n.get("method") == TOOLS_LIST_CHANGED_METHOD for n in received),
            timeout_s=0.45,
        )
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5
        assert {
            "jsonrpc": "2.0",
            "method": TOOLS_LIST_CHANGED_METHOD,
        } in received
    finally:
        watcher.stop(timeout=1.0)


def test_smartscript_manifest_add_refreshes_catalog_and_emits_notifications(tmp_path: Path) -> None:
    epoch_path = tmp_path / "upgrade_epoch.json"
    epoch_path.write_text(json.dumps({"epoch": 1}), encoding="utf-8")
    manifests_dir = tmp_path / "smartscripts"
    manifests_dir.mkdir()
    pkg_dir = tmp_path / "tools_pkg"
    pkg_dir.mkdir()
    organs_dir = tmp_path / "organs_pkg"
    organs_dir.mkdir()

    received: list[dict[str, Any]] = []
    register_hot_reload_listener(received.append)
    watcher = start_hot_reload_watcher(
        epoch_path=epoch_path,
        manifest_dirs=(manifests_dir,),
        package_dir=pkg_dir,
        organs_dir=organs_dir,
        poll_interval_s=0.02,
        debounce_s=0.02,
    )
    try:
        initial_refresh = get_active_catalog()["refresh_count"]

        new_tool_file = pkg_dir / "dynamic_hot_tool.py"
        new_tool_file.write_text(
            "MCP_AUTO_REGISTER = True\n"
            "def register_dynamic_hot_tools():\n"
            "    return ['dynamic_hot_tool']\n",
            encoding="utf-8",
        )
        manifest_file = manifests_dir / "dynamic_hot_tool.json"
        t0 = time.monotonic()
        manifest_file.write_text(json.dumps({"name": "dynamic_hot_tool", "version": 1}), encoding="utf-8")

        assert _wait_for(
            lambda: (
                any(n.get("method") == TOOLS_LIST_CHANGED_METHOD for n in received)
                and any(n.get("method") == RESOURCES_LIST_CHANGED_METHOD for n in received)
                and "dynamic_hot_tool" in get_active_catalog()["tool_modules"]
            ),
            timeout_s=0.45,
        )
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5
        catalog = get_active_catalog()
        assert catalog["refresh_count"] > initial_refresh
        assert "dynamic_hot_tool" in catalog["tool_modules"]
    finally:
        unregister_hot_reload_listener(received.append)
        stop_hot_reload_watcher(timeout=1.0)
        assert not watcher.is_running


def test_identical_rewrite_emits_zero_duplicate_notifications(tmp_path: Path) -> None:
    epoch_path = tmp_path / "upgrade_epoch.json"
    payload = json.dumps({"epoch": 7})
    epoch_path.write_text(payload, encoding="utf-8")

    manifests_dir = tmp_path / "smartscripts"
    manifests_dir.mkdir()
    manifest_file = manifests_dir / "pack.json"
    manifest_payload = json.dumps({"name": "pack", "version": 1})
    manifest_file.write_text(manifest_payload, encoding="utf-8")

    received: list[dict[str, Any]] = []
    watcher = HotReloadWatcher(
        epoch_path=epoch_path,
        manifest_dirs=(manifests_dir,),
        poll_interval_s=0.02,
        debounce_s=0.02,
    )
    watcher.register_listener(received.append)
    watcher.start()
    try:
        # Rewrite identical bytes (mtime changes, content hash identical).
        time.sleep(0.05)
        epoch_path.write_text(payload, encoding="utf-8")
        manifest_file.write_text(manifest_payload, encoding="utf-8")
        time.sleep(0.15)
        assert received == []
    finally:
        watcher.stop(timeout=1.0)


def test_watcher_stop_cleans_up_thread(tmp_path: Path) -> None:
    epoch_path = tmp_path / "upgrade_epoch.json"
    epoch_path.write_text(json.dumps({"epoch": 1}), encoding="utf-8")

    before_threads = {t.ident for t in threading.enumerate()}
    watcher = HotReloadWatcher(
        epoch_path=epoch_path,
        poll_interval_s=0.02,
        debounce_s=0.02,
    )
    watcher.start()
    assert watcher.is_running

    watcher.stop(timeout=1.0)
    assert not watcher.is_running

    after_threads = {t.ident for t in threading.enumerate()}
    leaked = [
        t for t in threading.enumerate()
        if t.ident in (after_threads - before_threads) and t.name == "fractalpus-mcp-hot-reload"
    ]
    assert leaked == []
