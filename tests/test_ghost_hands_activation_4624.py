"""Behavioral tests for Ghost Hands activation, live-feature honesty, and telemetry (#4624)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from fractalpus.ghost_hands import (
    autonomic_bootstrap,
    daemon_supervisor,
    live_telemetry,
    real_browser_bridge,
)
from fractalpus.mcp_server import ghost_hands_tools
from fractalpus.status_reader import format_dad, format_verbose, read_status
from fractalpus.upgrade_cells import ghost_hands_binary_sync


def _make_fake_subprocess_run(payload: dict[str, Any] | str, *, returncode: int = 0, stderr: str = ""):
    stdout = json.dumps(payload) if isinstance(payload, dict) else payload

    def _runner(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=args[0] if args else [],
            returncode=returncode,
            stdout=stdout,
            stderr=stderr,
        )

    return _runner


# ---------------------------------------------------------------------------
# 1. Default-arg MCP workspace resolution
# ---------------------------------------------------------------------------


def test_resolve_default_workspace_root_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    explicit_dir = tmp_path / "explicit"
    client_dir = tmp_path / "client_root"
    env_repo_dir = tmp_path / "env_repo"
    env_ws_dir = tmp_path / "env_ws"
    cwd_dir = tmp_path / "cwd_dir"
    for d in (explicit_dir, client_dir, env_repo_dir, env_ws_dir, cwd_dir):
        d.mkdir(parents=True)

    client_uri = client_dir.as_uri()
    env_map = {
        "FRACTALPUS_REPO_ROOT": str(env_repo_dir),
        "FRACTALPUS_WORKSPACE_ROOT": str(env_ws_dir),
    }

    # Explicit repo_root wins over client_roots, env, and cwd
    resolved = ghost_hands_tools.resolve_default_workspace_root(
        explicit_dir,
        client_roots=[client_uri],
        env=env_map,
        cwd=cwd_dir,
    )
    assert resolved == explicit_dir.resolve()

    # MCP roots/list file:// URI wins over env and cwd
    resolved = ghost_hands_tools.resolve_default_workspace_root(
        None,
        client_roots=[client_uri],
        env=env_map,
        cwd=cwd_dir,
    )
    assert resolved == client_dir.resolve()

    # FRACTALPUS_REPO_ROOT env var wins over FRACTALPUS_WORKSPACE_ROOT and cwd
    resolved = ghost_hands_tools.resolve_default_workspace_root(
        None,
        client_roots=None,
        env=env_map,
        cwd=cwd_dir,
    )
    assert resolved == env_repo_dir.resolve()

    # FRACTALPUS_WORKSPACE_ROOT used when FRACTALPUS_REPO_ROOT is absent
    resolved = ghost_hands_tools.resolve_default_workspace_root(
        None,
        client_roots=None,
        env={"FRACTALPUS_WORKSPACE_ROOT": str(env_ws_dir)},
        cwd=cwd_dir,
    )
    assert resolved == env_ws_dir.resolve()

    # cwd fallback succeeds without raising "No workspace available"
    monkeypatch.chdir(cwd_dir)
    monkeypatch.delenv("FRACTALPUS_REPO_ROOT", raising=False)
    monkeypatch.delenv("FRACTALPUS_WORKSPACE_ROOT", raising=False)
    resolved = ghost_hands_tools.resolve_default_workspace_root()
    assert resolved == cwd_dir.resolve()


def test_call_ghost_hands_status_default_args_no_workspace_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FRACTALPUS_REPO_ROOT", raising=False)
    monkeypatch.delenv("FRACTALPUS_WORKSPACE_ROOT", raising=False)

    fake_probe = {
        "schema_version": "ghost_hands_probe.v1",
        "ready": False,
        "hint": "[GHOST HANDS NOT READY]",
        "probe_ms": 0.5,
        "from_cache": False,
        "desktop": {
            "cul_cli_available": False,
            "culd_available": False,
            "native_backend_available": False,
            "live_feature_required": ghost_hands_binary_sync.platform_live_feature(),
            "live_feature_enabled": False,
            "needs_live_feature_rebuild": False,
            "remediation": "",
            "binary_features": [],
            "tiers": list(autonomic_bootstrap.VALID_DESKTOP_TIERS),
        },
        "browser": {
            "browser_available": False,
            "cdp_live": False,
            "cdp_host": "127.0.0.1",
            "cdp_port": 9222,
        },
        "authority": {
            "kill_switch_engaged": False,
            "kill_switch_path": str(tmp_path / ".ops" / "ghost_hands_kill_switch"),
        },
    }

    with patch.object(autonomic_bootstrap, "probe_ghost_hands_readiness", return_value=fake_probe):
        res = ghost_hands_tools.call_ghost_hands_tool("ghost_hands_status", {})

    assert isinstance(res, dict)
    assert "No workspace available" not in json.dumps(res)
    assert res["ready"] is False
    assert "live_telemetry" in res


# ---------------------------------------------------------------------------
# 2. Live-feature honesty in probe_ghost_hands_readiness & ghost_hands_status
# ---------------------------------------------------------------------------


def test_probe_and_status_report_non_live_binary_honestly(tmp_path: Path) -> None:
    req_feature = ghost_hands_binary_sync.platform_live_feature()
    fake_bin = tmp_path / ("ghost-hands-cli.exe" if sys.platform == "win32" else "ghost-hands-cli")
    fake_bin.write_bytes(b"fake-binary")

    non_live_output = {"features": ["core"], req_feature: False, "live_capture_enabled": False}
    with (
        patch.object(autonomic_bootstrap, "_discover_cul_binaries", return_value=(str(fake_bin), None)),
        patch.object(autonomic_bootstrap, "_discover_browser_binary", return_value=(None, None)),
        patch.object(autonomic_bootstrap, "_probe_loopback_tcp", return_value=False),
        patch.object(ghost_hands_binary_sync.subprocess, "run", _make_fake_subprocess_run(non_live_output)),
    ):
        probe = autonomic_bootstrap.probe_ghost_hands_readiness(
            tmp_path,
            use_cache=False,
            write_cache=False,
            probe_cdp_socket=False,
        )

    assert probe["ready"] is False
    desktop = probe["desktop"]
    assert desktop["live_feature_required"] == req_feature
    assert desktop["live_feature_enabled"] is False
    assert desktop["needs_live_feature_rebuild"] is True
    assert desktop["native_backend_available"] is False
    assert isinstance(desktop["remediation"], str) and desktop["remediation"].strip()

    # ghost_hands_status surfaces the same honesty top-level and under desktop
    with patch.object(autonomic_bootstrap, "probe_ghost_hands_readiness", return_value=probe):
        status = ghost_hands_tools.call_ghost_hands_tool("ghost_hands_status", {}, repo_root=tmp_path)

    assert status["ready"] is False
    assert status["needs_live_feature_rebuild"] is True
    assert isinstance(status["remediation"], str) and req_feature in status["remediation"]
    assert status["desktop"]["live_feature_enabled"] is False
    assert status["desktop"]["needs_live_feature_rebuild"] is True


def test_probe_and_status_accept_live_enabled_binary(tmp_path: Path) -> None:
    req_feature = ghost_hands_binary_sync.platform_live_feature()
    fake_bin = tmp_path / ("ghost-hands-cli.exe" if sys.platform == "win32" else "ghost-hands-cli")
    fake_bin.write_bytes(b"fake-live-binary")

    live_output = {"features": ["core", req_feature], req_feature: True}
    with (
        patch.object(autonomic_bootstrap, "_discover_cul_binaries", return_value=(str(fake_bin), None)),
        patch.object(autonomic_bootstrap, "_discover_browser_binary", return_value=(None, None)),
        patch.object(autonomic_bootstrap, "_probe_loopback_tcp", return_value=False),
        patch.object(ghost_hands_binary_sync.subprocess, "run", _make_fake_subprocess_run(live_output)),
    ):
        probe = autonomic_bootstrap.probe_ghost_hands_readiness(
            tmp_path,
            use_cache=False,
            write_cache=False,
            probe_cdp_socket=False,
        )

    assert probe["desktop"]["live_feature_enabled"] is True
    assert probe["desktop"]["needs_live_feature_rebuild"] is False
    assert probe["desktop"]["native_backend_available"] is True
    assert probe["ready"] is True


def test_installed_browser_alone_without_cdp_live_is_not_ready(tmp_path: Path) -> None:
    fake_browser = tmp_path / "chrome.exe"
    fake_browser.write_bytes(b"fake-chrome")

    with (
        patch.object(autonomic_bootstrap, "_discover_cul_binaries", return_value=(None, None)),
        patch.object(autonomic_bootstrap, "_discover_browser_binary", return_value=(str(fake_browser), "chrome")),
        patch.object(autonomic_bootstrap, "_probe_loopback_tcp", return_value=False),
    ):
        probe = autonomic_bootstrap.probe_ghost_hands_readiness(
            tmp_path,
            use_cache=False,
            write_cache=False,
            probe_cdp_socket=True,
        )

    assert probe["browser"]["browser_available"] is True
    assert probe["browser"]["cdp_live"] is False
    assert probe["ready"] is False

    with patch.object(autonomic_bootstrap, "probe_ghost_hands_readiness", return_value=probe):
        status = ghost_hands_tools.call_ghost_hands_tool("ghost_hands_status", {}, repo_root=tmp_path)

    assert status["ready"] is False


# ---------------------------------------------------------------------------
# 3. Auto-boot supervisor & CDP loopback enforcement (zero invented caps)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_bind", ["0.0.0.0:9000", "192.168.1.5:9000", "example.com:8080"])
def test_daemon_supervisor_refuses_non_loopback_bind_addr(bad_bind: str) -> None:
    res = daemon_supervisor.ensure_persistent_daemon(bind_addr=bad_bind)
    assert res["ok"] is False
    assert res["running"] is False
    assert "loopback" in str(res["error"]).lower()


def test_daemon_supervisor_handles_missing_binary_cleanly(tmp_path: Path) -> None:
    missing_bin = tmp_path / "does-not-exist-ghost-handsd"
    res = daemon_supervisor.ensure_persistent_daemon(
        binary_path=missing_bin,
        repo_root=tmp_path,
        bind_addr="127.0.0.1:0",
    )
    assert res["ok"] is False
    assert res["running"] is False
    assert isinstance(res["error"], str) and res["error"].strip()


@pytest.mark.parametrize("bad_host", ["192.168.1.5", "example.com", "0.0.0.0"])
def test_cdp_bridge_rejects_non_loopback_hosts(bad_host: str) -> None:
    res = real_browser_bridge.ensure_dual_mode_cdp_bridge(host=bad_host, port=9222, timeout=0.1)
    assert res["ok"] is False
    assert res["cdp_live"] is False
    assert "loopback" in str(res["error"]).lower()
    assert res["max_tabs"] is None


@pytest.mark.parametrize("loopback_host", ["127.0.0.1", "localhost", "::1"])
def test_cdp_bridge_accepts_loopback_hosts_without_tab_caps(loopback_host: str) -> None:
    with patch.object(real_browser_bridge, "_probe_cdp_http_endpoint", return_value=None):
        res = real_browser_bridge.ensure_dual_mode_cdp_bridge(host=loopback_host, port=9222, timeout=0.1)
    assert res["cdp_live"] is False
    assert res["host"] == loopback_host
    assert res["max_tabs"] is None
    assert "loopback hosts" not in str(res["error"]).lower()


# ---------------------------------------------------------------------------
# 4. ghost_hands_binary_sync probe & atomic sync
# ---------------------------------------------------------------------------


def test_probe_binary_live_features_live_vs_non_live_and_errors(tmp_path: Path) -> None:
    req_feature = ghost_hands_binary_sync.platform_live_feature()
    bin_path = tmp_path / "ghost-hands"
    bin_path.write_bytes(b"binary")

    with patch.object(
        ghost_hands_binary_sync.subprocess,
        "run",
        _make_fake_subprocess_run({"features": [req_feature], req_feature: True}),
    ):
        live = ghost_hands_binary_sync.probe_binary_live_features(bin_path)
    assert live["exists"] is True
    assert live["live_feature_enabled"] is True
    assert live["needs_live_feature_rebuild"] is False
    assert req_feature in live["features"]
    assert live["error"] is None

    with patch.object(
        ghost_hands_binary_sync.subprocess,
        "run",
        _make_fake_subprocess_run({"features": ["headless"]}),
    ):
        non_live = ghost_hands_binary_sync.probe_binary_live_features(bin_path)
    assert non_live["exists"] is True
    assert non_live["live_feature_enabled"] is False
    assert non_live["needs_live_feature_rebuild"] is True
    assert req_feature in non_live["remediation"]

    with patch.object(
        ghost_hands_binary_sync.subprocess,
        "run",
        _make_fake_subprocess_run("not-json{"),
    ):
        bad_json = ghost_hands_binary_sync.probe_binary_live_features(bin_path)
    assert bad_json["live_feature_enabled"] is False
    assert bad_json["needs_live_feature_rebuild"] is True
    assert bad_json["error"] is not None

    missing = ghost_hands_binary_sync.probe_binary_live_features(tmp_path / "missing-bin")
    assert missing["exists"] is False
    assert missing["live_feature_enabled"] is False


def test_sync_ghost_hands_binary_guards_destination_and_syncs_atomically(tmp_path: Path) -> None:
    req_feature = ghost_hands_binary_sync.platform_live_feature()
    src_dir = tmp_path / "src"
    dest_dir = tmp_path / "dest"
    src_dir.mkdir()
    dest_dir.mkdir()

    src_bin = src_dir / "ghost-hands-cli"
    dest_bin = dest_dir / "ghost-hands-cli"
    src_bin.write_bytes(b"new-binary-content")
    dest_bin.write_bytes(b"existing-good-binary")

    # Refuse overwrite when require_live_feature=True and source lacks live feature
    with patch.object(
        ghost_hands_binary_sync.subprocess,
        "run",
        _make_fake_subprocess_run({"features": ["headless"]}),
    ):
        refused = ghost_hands_binary_sync.sync_ghost_hands_binary(
            src_bin,
            dest_dir,
            require_live_feature=True,
        )
    assert refused["ok"] is False
    assert refused["synced"] is False
    assert refused["needs_live_feature_rebuild"] is True
    assert dest_bin.read_bytes() == b"existing-good-binary"

    # Succeed atomically when source reports the platform live feature
    with patch.object(
        ghost_hands_binary_sync.subprocess,
        "run",
        _make_fake_subprocess_run({"features": [req_feature], req_feature: True}),
    ):
        synced = ghost_hands_binary_sync.sync_ghost_hands_binary(
            src_bin,
            dest_dir,
            require_live_feature=True,
        )
    assert synced["ok"] is True
    assert synced["synced"] is True
    assert synced["live_feature_enabled"] is True
    assert dest_bin.read_bytes() == b"new-binary-content"


# ---------------------------------------------------------------------------
# 5. live_telemetry recording, rejection, masking & aggregation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_adapter",
    ["", "mock", "stub_backend", "fake-driver", "dry_run", "dry-run", "plan_only", "noop", "no-op", "synthetic", "simulated", "test_adapter"],
)
def test_live_telemetry_rejects_mock_stub_adapters_without_writing(tmp_path: Path, bad_adapter: str) -> None:
    res = live_telemetry.record_live_execution(
        tmp_path,
        app="Notepad",
        surface="desktop",
        adapter=bad_adapter,
        measured_hz=30.0,
        duration_ms=100.0,
        is_live=True,
    )
    assert res["recorded"] is False
    assert not (tmp_path / live_telemetry.TELEMETRY_REL_PATH).exists()


def test_live_telemetry_rejects_non_live_flag_without_writing(tmp_path: Path) -> None:
    res = live_telemetry.record_live_execution(
        tmp_path,
        app="Chrome",
        surface="browser",
        adapter="windows_uia",
        measured_hz=60.0,
        duration_ms=250.0,
        is_live=False,
    )
    assert res["recorded"] is False
    assert res["reason"] == "non_live_execution"
    assert not (tmp_path / live_telemetry.TELEMETRY_REL_PATH).exists()


def test_live_telemetry_records_and_aggregates_skipping_tampered_lines(tmp_path: Path) -> None:
    r1 = live_telemetry.record_live_execution(
        tmp_path,
        app="Notepad",
        surface="desktop",
        adapter="windows_uia",
        measured_hz=20.0,
        duration_ms=100.0,
        tier_b_handoffs=1,
        is_live=True,
        action="type_text",
        desktop_tier="isolated_hdesk",
    )
    r2 = live_telemetry.record_live_execution(
        tmp_path,
        app="Chrome",
        surface="browser",
        adapter="cdp_live",
        measured_hz=40.0,
        duration_ms=300.0,
        tier_b_handoffs=2,
        is_live=True,
        action="click",
        desktop_tier="isolated_hdesk",
    )
    assert r1["recorded"] is True
    assert r2["recorded"] is True

    # Append tampered non-live, mock-adapter, and corrupt JSON lines
    target = tmp_path / live_telemetry.TELEMETRY_REL_PATH
    with target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"app": "Fake", "surface": "desktop", "adapter": "windows_uia", "is_live": False}) + "\n")
        fh.write(json.dumps({"app": "Fake", "surface": "desktop", "adapter": "mock_driver", "is_live": True}) + "\n")
        fh.write("{corrupt-json\n")

    summary = live_telemetry.read_live_telemetry_summary(tmp_path)
    assert summary["exists"] is True
    assert summary["total_live_executions"] == 2
    assert set(summary["apps_exercised"]) == {"Notepad", "Chrome"}
    assert set(summary["surfaces"]) == {"desktop", "browser"}
    assert summary["avg_measured_hz"] == pytest.approx(30.0)
    assert summary["total_duration_ms"] == pytest.approx(400.0)
    assert summary["tier_b_handoffs_total"] == 3
    assert summary["last_app"] == "Chrome"
    assert summary["rejected_non_live_lines"] == 3


# ---------------------------------------------------------------------------
# 6. status_reader integration (absent vs populated telemetry)
# ---------------------------------------------------------------------------


def test_status_reader_absent_telemetry_does_not_degrade_exit_code(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    (ops / "MISSION.json").write_text(
        json.dumps({"schema_version": "mission.v1", "title": "Test Mission", "status": "active"}),
        encoding="utf-8",
    )
    view = read_status(tmp_path)
    assert "ghost_hands_live_telemetry" in view
    gh = view["ghost_hands_live_telemetry"]
    assert gh["exists"] is False
    assert gh["total_live_executions"] == 0
    assert view["exit_code"] == 0

    dad = format_dad(view)
    assert "Ghost Hands:" not in dad


def test_status_reader_formats_populated_live_telemetry(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    (ops / "MISSION.json").write_text(
        json.dumps({"schema_version": "mission.v1", "title": "Test Mission", "status": "active"}),
        encoding="utf-8",
    )
    live_telemetry.record_live_execution(
        tmp_path,
        app="Notepad",
        surface="desktop",
        adapter="windows_uia",
        measured_hz=25.0,
        duration_ms=150.0,
        tier_b_handoffs=1,
        is_live=True,
    )

    view = read_status(tmp_path)
    gh = view["ghost_hands_live_telemetry"]
    assert gh["exists"] is True
    assert gh["total_live_executions"] == 1
    assert gh["tier_b_handoffs_total"] == 1

    dad = format_dad(view)
    verbose = format_verbose(view)
    assert "Ghost Hands:" in dad
    assert "1 live run" in dad
    assert "Ghost Hands" in verbose
    assert "live" in verbose.lower()
