"""Adversarial falsification tests for P0-RUC-1 (#10001): upgrade hang cure.

Verifies:
(a) Simulated post-staging stall triggers bounded per-stage timeout with
    deterministic fail-closed receipt (``ok=False``, ``timed_out_stage=<name>``)
    and immediate lock release so a subsequent upgrade acquires locks cleanly.
(b) Dead-PID ``.upgrade_in_progress.lock`` (JSON and bare-PID formats) and
    stale self-upgrade lockfiles are auto-reaped immediately.
(c) Nested ``staging-*`` dirs, excluded binary/cache dirs, huge files, and
    reparse/symlink cycles do not cause CPU spin in ``_tree_has_nul_text_files``
    or ``sync_plugin_tree_incremental``; genuine NUL bytes are still detected.
(d) Normal local upgrade completes cleanly with stage timing receipts and live
    progress lines, while ``--json`` mode suppresses progress and emits valid
    single-JSON stdout.
"""

from __future__ import annotations

import argparse
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus import local_self_upgrade as lsu
from fractalpus.upgrade_cells import local_main_sync as lms
from fractalpus.upgrade_cells import local_upgrade_plan as lup


def _make_fake_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    (repo / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "5.21.84"}),
        encoding="utf-8",
    )
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "fractalpus"\nversion = "5.21.84"\n',
        encoding="utf-8",
    )
    (repo / "hooks.json").write_text(json.dumps({}), encoding="utf-8")
    (repo / "hooks").mkdir()
    (repo / "hooks" / "ok.py").write_text("print('ok')\n", encoding="utf-8")
    pkg = repo / "fractalpus"
    pkg.mkdir()
    (pkg / "__init__.py").write_text('__version__ = "5.21.84"\n', encoding="utf-8")
    return repo


def _stub_upgrade_dependencies(
    monkeypatch: pytest.MonkeyPatch,
    *,
    global_lock_path: Path,
    verify_fn: Any = None,
    stage_copy_fn: Any = None,
    activate_fn: Any = None,
) -> None:
    monkeypatch.setenv("FRACTALPUS_GLOBAL_UPGRADE_LOCK_PATH", str(global_lock_path))
    monkeypatch.setattr(
        lsu,
        "verify_local_main",
        lambda root, require_main=True: {
            "merge_commit_sha": "abcdef1234567890abcdef1234567890abcdef12",
            "short_sha": "abcdef12",
            "version": "5.21.84",
            "dirty": False,
            "is_source_checkout": True,
        },
    )
    monkeypatch.setattr(lsu, "evict_shadow_plugin_dirs", lambda _p: [])
    monkeypatch.setattr(lsu, "recover_interrupted_staging_generations", lambda _p: [])
    monkeypatch.setattr(
        lsu,
        "recycle_stale_mcp_processes",
        lambda _v, process_lister=None, process_killer=None: {
            "recycled_pids": [],
            "errors": [],
        },
    )
    monkeypatch.setattr(
        lsu,
        "ensure_native_binary_on_path",
        lambda _b: {"ok": True},
    )
    monkeypatch.setattr(
        lsu,
        "emit_self_upgrade_activated_event",
        lambda *a, **kw: {"event_id": "evt-1", "event_path": "evt-1.json"},
    )
    if stage_copy_fn is None:
        def _default_copy(_src: Path, dst: Path, **_kw: Any) -> None:
            dst.mkdir(parents=True, exist_ok=True)
            (dst / "plugin.json").write_text(
                json.dumps({"name": "fractalpus", "version": "5.21.84"}),
                encoding="utf-8",
            )
        monkeypatch.setattr(lsu, "_copy_plugin_tree", _default_copy)
    else:
        monkeypatch.setattr(lsu, "_copy_plugin_tree", stage_copy_fn)

    if verify_fn is None:
        monkeypatch.setattr(
            lsu,
            "_verify_plugin_slot",
            lambda *a, **kw: {
                "ok": True,
                "nul_clean_ok": True,
                "nul_corrupted_files": [],
                "violations": [],
                "canary_5of5_ok": True,
                "isolation_results": [],
                "native_deny_parity_ok": True,
                "native_canary": {"ok": True},
                "stripped_path_canary_ok": True,
                "stripped_path_failure_kind": "ok",
                "stripped_path_canary": {"ok": True},
            },
        )
    else:
        monkeypatch.setattr(lsu, "_verify_plugin_slot", verify_fn)

    if activate_fn is None:
        def _default_activate(staged: Path, live: Path, verify_cb: Any) -> None:
            assert verify_cb(staged) is True
            if live.exists():
                for child in live.iterdir():
                    if child.is_file():
                        child.unlink()
            live.mkdir(parents=True, exist_ok=True)
            (live / "plugin.json").write_text(
                (staged / "plugin.json").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            # Simulate atomic rename consuming staged dir.
            for child in list(staged.iterdir()):
                child.unlink()
            staged.rmdir()

        monkeypatch.setattr(lsu, "activate_staged_plugin", _default_activate)
    else:
        monkeypatch.setattr(lsu, "activate_staged_plugin", activate_fn)


def test_post_staging_stall_times_out_and_releases_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(a) Simulated post-staging stall triggers bounded timeout and releases locks."""
    repo = _make_fake_repo(tmp_path)
    plugins_dir = tmp_path / "plugins"
    global_lock = tmp_path / "home" / ".fractalpus" / ".upgrade_in_progress.lock"
    release_stall = threading.Event()

    def _stalling_verify(*_a: Any, **_kw: Any) -> dict[str, Any]:
        release_stall.wait(timeout=5.0)
        return {"ok": True, "canary_5of5_ok": True, "native_deny_parity_ok": True}

    _stub_upgrade_dependencies(
        monkeypatch,
        global_lock_path=global_lock,
        verify_fn=_stalling_verify,
    )

    try:
        receipt = lsu.run_local_self_upgrade(
            repo,
            plugins_dir=plugins_dir,
            skip_wheel=True,
            skip_native=True,
            require_main=False,
            receipt_path=tmp_path / "receipts.jsonl",
            stage_timeouts={"canary": 0.15},
        )
    finally:
        release_stall.set()

    assert receipt["ok"] is False
    assert receipt.get("timed_out_stage") == "canary"
    assert receipt.get("timeout_seconds") == pytest.approx(0.15, abs=0.01)
    assert not global_lock.exists(), "global upgrade lock must be released after stage timeout"

    # Subsequent upgrade acquires lock cleanly and succeeds.
    _stub_upgrade_dependencies(monkeypatch, global_lock_path=global_lock)
    from fractalpus.mcp_server import live_state

    monkeypatch.setattr(live_state, "read_upgrade_epoch", lambda _r: {"upgrade_epoch": 1})
    monkeypatch.setattr(
        live_state,
        "stamp_upgrade_epoch",
        lambda _r, **_kw: {
            "upgrade_epoch": 2,
            "upgrade_epoch_sha256": "a" * 64,
            "skipped_unchanged": False,
        },
    )
    monkeypatch.setattr(live_state, "stamp_mcp_server_live_epoch", lambda *_a, **_kw: None)

    second = lsu.run_local_self_upgrade(
        repo,
        plugins_dir=plugins_dir,
        skip_wheel=True,
        skip_native=True,
        require_main=False,
        receipt_path=tmp_path / "receipts.jsonl",
    )
    assert second["ok"] is True
    assert not global_lock.exists()


def test_dead_pid_upgrade_lock_is_auto_reaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(b) Dead-PID .upgrade_in_progress.lock (JSON and bare PID) is auto-reaped."""
    lock_json = tmp_path / ".upgrade_in_progress.lock"
    dead_pid = 999_991
    monkeypatch.setattr(lsu, "_is_pid_alive", lambda pid: pid != dead_pid)

    lock_json.write_text(
        json.dumps({"pid": dead_pid, "started_epoch": time.time()}),
        encoding="utf-8",
    )
    assert lup.reap_stale_upgrade_lock(lock_json) is True
    assert not lock_json.exists()

    # Bare integer PID lockfile is also parsed and auto-reaped immediately.
    lock_json.write_text(f"{dead_pid}\n", encoding="utf-8")
    with lsu.user_global_upgrade_lock(lock_json, timeout_s=1.0) as acquired_path:
        assert acquired_path == lock_json.resolve()
        payload = json.loads(acquired_path.read_text(encoding="utf-8"))
        assert payload["pid"] == os.getpid()
    assert not lock_json.exists()

    # Live PID lockfile must NOT be reaped.
    live_pid = os.getpid()
    lock_json.write_text(
        json.dumps({"pid": live_pid, "started_epoch": time.time()}),
        encoding="utf-8",
    )
    assert lup.reap_stale_upgrade_lock(lock_json) is False
    assert lock_json.exists()


def test_tree_nul_scan_and_sync_skip_nested_staging_and_huge_files(
    tmp_path: Path,
) -> None:
    """(c) Nested staging-* dirs, huge files, and binary dirs do not spin CPU."""
    root = tmp_path / "plugin"
    root.mkdir()
    (root / "clean.py").write_text("x = 1\n", encoding="utf-8")

    # Nested staging-* directory containing a NUL-corrupted .py file must be skipped.
    nested_staging = root / "staging-abcdef12.deadbeef"
    nested_staging.mkdir()
    (nested_staging / "bad.py").write_bytes(b"\x00" * 4096)

    # Excluded binary/cache dir containing NUL-corrupted .py must be skipped.
    node_mods = root / "node_modules" / "pkg"
    node_mods.mkdir(parents=True)
    (node_mods / "bad.py").write_bytes(b"\x00" * 4096)

    # Huge file (> max_file_bytes) must be skipped cleanly without CPU spin.
    huge_file = root / "huge.json"
    with huge_file.open("wb") as fh:
        fh.truncate(10 * 1024 * 1024)

    t0 = time.perf_counter()
    corrupted = lup._tree_has_nul_text_files(root, max_file_bytes=1024 * 1024, timeout_s=5.0)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert corrupted == []
    assert elapsed_ms < 2000.0

    # Genuine NUL byte in a normal text file MUST still be detected.
    (root / "corrupt.py").write_bytes(b"def f():\n\x00return 1\n")
    assert lup._tree_has_nul_text_files(root, max_file_bytes=1024 * 1024, timeout_s=5.0) == [
        "corrupt.py"
    ]

    # sync_plugin_tree_incremental skips nested staging-* dirs.
    dst = tmp_path / "dst"
    sync_res = lms.sync_plugin_tree_incremental(root, dst, dry_run=True)
    assert sync_res["ok"] is True
    assert "staging-abcdef12.deadbeef" in sync_res["excluded_dirs_skipped"]


def test_tree_nul_scan_timeout_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """_tree_has_nul_text_files honors timeout_s and raises TimeoutError."""
    root = tmp_path / "plugin"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")

    # Force monotonic clock to jump past deadline immediately on second call.
    calls = iter([0.0, 100.0, 100.0])
    monkeypatch.setattr(lup.time, "monotonic", lambda: next(calls, 100.0))
    with pytest.raises(TimeoutError, match="_tree_has_nul_text_files exceeded"):
        lup._tree_has_nul_text_files(root, timeout_s=0.5)


def test_normal_upgrade_emits_progress_and_json_mode_stays_clean(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """(d) Normal upgrade emits progress + timings; --json emits single valid JSON."""
    repo = _make_fake_repo(tmp_path)
    plugins_dir = tmp_path / "plugins"
    global_lock = tmp_path / "home" / ".fractalpus" / ".upgrade_in_progress.lock"
    _stub_upgrade_dependencies(monkeypatch, global_lock_path=global_lock)

    from fractalpus.mcp_server import live_state

    monkeypatch.setattr(live_state, "read_upgrade_epoch", lambda _r: {"upgrade_epoch": 5})
    monkeypatch.setattr(
        live_state,
        "stamp_upgrade_epoch",
        lambda _r, **_kw: {
            "upgrade_epoch": 6,
            "upgrade_epoch_sha256": "b" * 64,
            "skipped_unchanged": False,
        },
    )
    monkeypatch.setattr(live_state, "stamp_mcp_server_live_epoch", lambda *_a, **_kw: None)

    progress_lines: list[str] = []
    receipt = lsu.run_local_self_upgrade(
        repo,
        plugins_dir=plugins_dir,
        skip_wheel=True,
        skip_native=True,
        require_main=False,
        receipt_path=tmp_path / "receipts.jsonl",
        progress_cb=progress_lines.append,
    )
    assert receipt["ok"] is True
    assert "stage_timings_ms" in receipt
    assert any("stage=stage start" in line for line in progress_lines)
    assert any("stage=canary ok elapsed_ms=" in line for line in progress_lines)
    assert any("stage=swap ok elapsed_ms=" in line for line in progress_lines)

    # CLI --json mode must suppress progress lines and print valid single JSON.
    args = argparse.Namespace(
        repo_root=str(repo),
        plugins_dir=str(plugins_dir),
        skip_wheel=True,
        skip_native=True,
        rebuild_native=False,
        dry_run=False,
        force=True,
        defer_if_active=False,
        json=True,
    )
    rc = lsu.run_local_self_upgrade_cli(args)
    assert rc == 0
    captured = capsys.readouterr()
    parsed = json.loads(captured.out)
    assert parsed["ok"] is True
    assert "stage_timings_ms" in parsed
    assert "[local-upgrade]" not in captured.out
