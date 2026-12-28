"""Proof-of-contract tests for sub-3m self-assimilation reflex, daemon lease TTLs, and MCP epoch stamping."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

from fractalpus.autopilot.daemon_supervisor import (
    AutopilotDaemonSupervisor,
    DEFAULT_SUBSYSTEM_TIMEOUTS,
)
from fractalpus.local_self_upgrade import (
    DEFAULT_UPGRADE_BUDGET_SECONDS,
    _BUS_INBOX_REL_PATH,
    _RECEIPT_REL_PATH,
    _WHEEL_CACHE_REL_PATH,
    _read_cached_wheel_info,
    _sha256_file,
    emit_self_upgrade_activated_event,
    ensure_native_binary_on_path,
    install_wheel_across_interpreters,
    run_local_self_upgrade,
)
from fractalpus.mcp_server.live_state import (
    MCP_LIVE_MANIFEST_NAME,
    UPGRADE_EPOCH_NAME,
    read_upgrade_epoch,
    stamp_mcp_server_live_epoch,
    stamp_upgrade_epoch,
)


def _init_temp_main_repo(
    repo_dir: Path,
    *,
    version: str = "5.2.0",
    with_real_hooks: bool = False,
) -> str:
    """Create a minimal git repo on branch ``main`` with a committed HEAD SHA."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": version}) + "\n",
        encoding="utf-8",
    )
    (repo_dir / "pyproject.toml").write_text(
        f'[project]\nname = "fractalpus"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    if with_real_hooks:
        src_root = Path(__file__).resolve().parent.parent
        for dirname in ("hooks", "scripts"):
            src_dir = src_root / dirname
            if src_dir.is_dir():
                shutil.copytree(
                    src_dir,
                    repo_dir / dirname,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
                )
        for fname in ("fractalpus.config.json", "hooks.json"):
            src_file = src_root / fname
            if src_file.is_file():
                shutil.copy2(src_file, repo_dir / fname)
    (repo_dir / ".ops").mkdir(parents=True, exist_ok=True)
    for args in (
        ["git", "init", "-b", "main"],
        ["git", "config", "user.email", "test@example.com"],
        ["git", "config", "user.name", "Test User"],
        ["git", "add", "."],
        ["git", "commit", "-m", "initial commit"],
    ):
        subprocess.run(args, cwd=str(repo_dir), check=True, capture_output=True)
    sha_proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    )
    return sha_proc.stdout.strip()


def test_daemon_default_local_upgrade_timeout_is_sub3m() -> None:
    assert DEFAULT_SUBSYSTEM_TIMEOUTS["local_self_upgrade"] == 180.0


def test_daemon_stalled_subsystem_auto_recovers_via_bounded_lease_ttl(tmp_path: Path) -> None:
    release_hung = threading.Event()
    calls = {"count": 0}
    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        subsystems=("heartbeat",),
        cadences={"heartbeat": 0.0},
        subsystem_timeouts={"heartbeat": 0.08},
        subsystem_lease_ttls={"heartbeat": 10.0},
    )

    def _flaky_handler(*, dry_run: bool) -> dict[str, Any]:
        _ = dry_run
        calls["count"] += 1
        if calls["count"] == 1:
            # Simulate a stalled subsystem thread that blocks past timeout & lease TTL.
            release_hung.wait(timeout=3.0)
            return {"status": "late_stale_result"}
        return {"status": "recovered_ok", "attempt": calls["count"]}

    sup._run_heartbeat = _flaky_handler  # type: ignore[method-assign]

    try:
        # Tick 1: starts stalled worker and hits subsystem timeout.
        tick1 = sup.tick(dry_run=False, force_all=True)
        hb1 = tick1["subsystems"]["heartbeat"]
        assert hb1["ok"] is False
        assert hb1["status"] == "timeout"
        assert hb1["summary"]["lease_ttl_s"] == 10.0

        # Tick 2 (within lease TTL): reports active lease, not yet evicted.
        tick2 = sup.tick(dry_run=False, force_all=True)
        hb2 = tick2["subsystems"]["heartbeat"]
        assert hb2["ok"] is False
        assert hb2["error"] == "previous_execution_still_running"
        assert hb2["summary"]["evicted"] is False
        assert hb2["summary"]["lease_ttl_s"] == 10.0

        # Expire the monotonic lease TTL -> auto-evicts and recovers cleanly on next tick!
        with sup._in_flight_lock:
            sup._in_flight["heartbeat"]["lease_expires_mono"] = time.monotonic() - 0.01
        tick3 = sup.tick(dry_run=False, force_all=True)
        hb3 = tick3["subsystems"]["heartbeat"]
        assert hb3["ok"] is True
        assert hb3["status"] == "ok"
        assert hb3["summary"]["status"] == "recovered_ok"
        assert hb3["summary"]["recovered_after_lease_evictions"] >= 1
        assert calls["count"] == 2
        assert tick3["status"] == "running"
    finally:
        release_hung.set()
        time.sleep(0.05)

    # Late completion of the evicted stale worker must NOT clobber the healthy receipt.
    assert sup._last_receipts["heartbeat"]["ok"] is True
    assert sup._last_receipts["heartbeat"]["summary"]["status"] == "recovered_ok"


def test_daemon_evict_expired_in_flight_helper(tmp_path: Path) -> None:
    release = threading.Event()
    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        subsystems=("ci_triage",),
        subsystem_timeouts={"ci_triage": 0.06},
        subsystem_lease_ttls={"ci_triage": 10.0},
    )

    def _stall(*, dry_run: bool) -> dict[str, Any]:
        _ = dry_run
        release.wait(timeout=3.0)
        return {"ok": True}

    sup._start_isolated_subsystem("ci_triage", _stall, dry_run=False, now_ts=time.time())
    try:
        assert sup.evict_expired_in_flight("ci_triage") == []
        with sup._in_flight_lock:
            sup._in_flight["ci_triage"]["lease_expires_mono"] = time.monotonic() - 0.01
        assert sup.evict_expired_in_flight("ci_triage") == ["ci_triage"]
        assert sup._evicted_lease_count["ci_triage"] == 1
    finally:
        release.set()


def test_mcp_live_state_monotonic_epoch_and_sha256_stamping(tmp_path: Path) -> None:
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    ep1 = stamp_upgrade_epoch(
        tmp_path,
        version="5.2.0",
        commit_sha="a" * 40,
        native_binary_sha256="1" * 64,
        wheel_sha256="2" * 64,
    )
    assert ep1["upgrade_epoch"] == 1
    assert re.fullmatch(r"[0-9a-f]{64}", ep1["upgrade_epoch_sha256"]) is not None

    ep2 = stamp_upgrade_epoch(
        tmp_path,
        version="5.2.1",
        commit_sha="b" * 40,
        native_binary_sha256="3" * 64,
    )
    assert ep2["upgrade_epoch"] == 2
    assert ep2["upgrade_epoch_sha256"] != ep1["upgrade_epoch_sha256"]

    on_disk = read_upgrade_epoch(tmp_path)
    assert on_disk is not None
    assert on_disk["upgrade_epoch"] == 2
    assert on_disk["commit_sha"] == "b" * 40

    manifest = stamp_mcp_server_live_epoch(
        tmp_path,
        observed_upgrade_epoch=ep2["upgrade_epoch"],
        observed_upgrade_epoch_sha256=ep2["upgrade_epoch_sha256"],
        commit_sha="b" * 40,
        native_binary_sha256="3" * 64,
        version="5.2.1",
        mark_reload_required=False,
    )
    assert manifest["observed_upgrade_epoch"] == 2
    assert manifest["observed_upgrade_epoch_sha256"] == ep2["upgrade_epoch_sha256"]
    assert manifest["upgrade_epoch"] == 2
    assert manifest["reload_required"] is False

    raw = json.loads((tmp_path / ".ops" / MCP_LIVE_MANIFEST_NAME).read_text(encoding="utf-8"))
    assert raw["observed_upgrade_epoch"] == 2
    assert raw["native_binary_sha256"] == "3" * 64


def test_cached_wheel_reuse_skips_rebuild_on_matching_sha(tmp_path: Path) -> None:
    cache_dir = tmp_path / _WHEEL_CACHE_REL_PATH
    cache_dir.mkdir(parents=True, exist_ok=True)
    wheel_file = cache_dir / "fractalpus-5.2.0-py3-none-any.whl"
    wheel_file.write_bytes(b"wheel-content-v5.2.0")
    digest = _sha256_file(wheel_file)

    receipt_file = tmp_path / _RECEIPT_REL_PATH
    receipt_file.parent.mkdir(parents=True, exist_ok=True)
    receipt_file.write_text(
        json.dumps(
            {
                "ok": True,
                "merge_commit_sha": "c" * 40,
                "version": "5.2.0",
                "wheel_name": wheel_file.name,
                "wheel_sha256": digest,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    reused = _read_cached_wheel_info(tmp_path, merge_commit_sha="c" * 40, version="5.2.0")
    assert reused is not None
    assert reused["reused"] is True
    assert reused["wheel_sha256"] == digest

    # Mismatched commit SHA must miss cache.
    assert _read_cached_wheel_info(tmp_path, merge_commit_sha="d" * 40, version="5.2.0") is None

    # Tampered wheel bytes must miss cache.
    wheel_file.write_bytes(b"tampered")
    assert _read_cached_wheel_info(tmp_path, merge_commit_sha="c" * 40, version="5.2.0") is None


def test_ensure_native_binary_on_path_links_and_checksums(tmp_path: Path, monkeypatch) -> None:
    src_dir = tmp_path / "src"
    bin_dir = tmp_path / "user_bin"
    src_dir.mkdir()
    bin_name = "fractalpus-native.exe" if os.name == "nt" else "fractalpus-native"
    src_bin = src_dir / bin_name
    src_bin.write_bytes(b"native-binary-payload")

    monkeypatch.setenv("PATH", str(bin_dir))
    res = ensure_native_binary_on_path(src_bin, target_dir=bin_dir)
    assert res["ok"] is True
    assert res["already_on_path"] is False
    dest_bin = bin_dir / bin_name
    assert dest_bin.is_file()
    assert (bin_dir / "SHA256SUMS.txt").is_file()

    # Second call sees matching binary on PATH cleanly (idempotent).
    res2 = ensure_native_binary_on_path(src_bin, target_dir=bin_dir)
    assert res2["ok"] is True
    assert res2["already_on_path"] is True


def test_emit_self_upgrade_activated_event_writes_bus_inbox(tmp_path: Path) -> None:
    out = emit_self_upgrade_activated_event(
        tmp_path,
        version="5.2.0",
        merge_commit_sha="e" * 40,
        native_binary_sha256="9" * 64,
        observed_upgrade_epoch=7,
        new_capabilities=["fractalpus/autopilot", "fractalpus/mcp_server"],
        elapsed_s=42.5,
        within_budget=True,
    )
    event_path = Path(out["event_path"])
    assert event_path.is_file()
    assert event_path.parent == (tmp_path / _BUS_INBOX_REL_PATH).resolve()
    payload = json.loads(event_path.read_text(encoding="utf-8"))
    assert payload["event_type"] == "[SELF_UPGRADE_ACTIVATED]"
    assert payload["observed_upgrade_epoch"] == 7
    assert payload["within_budget_180s"] is True
    assert "fractalpus/autopilot" in payload["new_capabilities"]


def test_install_wheel_across_interpreters_parallel_runs(tmp_path: Path, monkeypatch) -> None:
    whl = tmp_path / "dummy.whl"
    whl.write_bytes(b"dummy")
    seen_calls: list[list[str]] = []
    lock = threading.Lock()

    def _fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
        _ = kwargs
        with lock:
            seen_calls.append(list(cmd))
        if "-m" in cmd and "pip" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="5.2.0\n", stderr="")

    monkeypatch.setattr("fractalpus.local_self_upgrade.subprocess.run", _fake_run)
    results = install_wheel_across_interpreters(
        whl,
        [sys.executable, f"{sys.executable}-alt"],
        expected_version="5.2.0",
    )
    assert len(results) == 2
    assert all(r["ok"] is True and r["version"] == "5.2.0" for r in results)
    assert len(seen_calls) == 4


def test_run_local_self_upgrade_writes_receipt_epoch_and_replan_event(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    head_sha = _init_temp_main_repo(repo, version="5.2.0", with_real_hooks=True)

    receipt = run_local_self_upgrade(
        repo,
        plugins_dir=plugins_dir,
        skip_wheel=True,
        skip_native=True,
        probe_where=False,
        process_lister=lambda: [],
        process_killer=lambda pid: True,
    )
    assert receipt["ok"] is True, f"upgrade failed: {receipt}"
    assert receipt["budget_seconds"] == DEFAULT_UPGRADE_BUDGET_SECONDS
    assert receipt["within_budget_180s"] is True
    assert receipt["observed_upgrade_epoch"] == 1
    assert re.fullmatch(r"[0-9a-f]{64}", receipt["observed_upgrade_epoch_sha256"]) is not None

    act_path = repo / ".ops" / "live_release_activation_receipt.json"
    assert act_path.is_file()
    act_data = json.loads(act_path.read_text(encoding="utf-8"))
    assert act_data["activated_version"] == "5.2.0"
    assert act_data["activated_commit_sha"] == head_sha
    assert act_data["source"] == "local_main"

    epoch_path = repo / ".ops" / UPGRADE_EPOCH_NAME
    assert epoch_path.is_file()
    epoch_data = json.loads(epoch_path.read_text(encoding="utf-8"))
    assert epoch_data["upgrade_epoch"] == 1

    mcp_live_path = repo / ".ops" / MCP_LIVE_MANIFEST_NAME
    assert mcp_live_path.is_file()
    mcp_data = json.loads(mcp_live_path.read_text(encoding="utf-8"))
    assert mcp_data["observed_upgrade_epoch"] == 1
    assert mcp_data["observed_upgrade_epoch_sha256"] == receipt["observed_upgrade_epoch_sha256"]

    inbox_dir = repo / _BUS_INBOX_REL_PATH
    events = list(inbox_dir.glob("self_upgrade_activated_*.json"))
    assert len(events) == 1
    ev_data = json.loads(events[0].read_text(encoding="utf-8"))
    assert ev_data["event_type"] == "[SELF_UPGRADE_ACTIVATED]"
    assert ev_data["observed_upgrade_epoch"] == 1
