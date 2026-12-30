"""Regression tests for doctor hooks.registration (hook_daemon.py) & local_self_upgrade post-receipt exit."""

from __future__ import annotations

import json
import subprocess
import time
import tracemalloc
from pathlib import Path
from unittest import mock

from fractalpus.doctor_cells.hooks_canary import _check_hooks_registration
from fractalpus.local_self_upgrade import (
    _RECEIPT_REL_PATH,
    _append_receipt,
    _collect_new_capabilities,
    _read_last_receipt_sha,
    _read_tail_lines,
    emit_self_upgrade_activated_event,
)
from fractalpus.mcp_server.live_state import (
    stamp_mcp_server_live_epoch,
    stamp_upgrade_epoch,
)
from fractalpus.upgrade_cells.local_main_sync import (
    _read_latest_recycled_mcp_pids,
    sync_ops_lockfile,
)


def _write_minimal_hooks_repo(root: Path, *, enabled: bool = True) -> None:
    hooks_dir = root / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    (hooks_dir / "session_start.py").write_text("print('ok')\n", encoding="utf-8")
    (hooks_dir / "hook_daemon.py").write_text(
        "import socketserver\nPROTOCOL_VERSION = 1\n",
        encoding="utf-8",
    )
    hooks_json = {
        "fractalpus-session-mission": {
            "enabled": enabled,
            "SessionStart": [
                {
                    "type": "command",
                    "command": "python ./hooks/session_start.py",
                    "timeout": 5,
                }
            ],
        }
    }
    (root / "hooks.json").write_text(json.dumps(hooks_json, indent=2), encoding="utf-8")


def test_hooks_registration_passes_with_hook_daemon_and_helpers(tmp_path: Path) -> None:
    _write_minimal_hooks_repo(tmp_path, enabled=True)
    # Also add a structural IPC daemon and a marked helper module
    (tmp_path / "hooks" / "ipc_worker_daemon.py").write_text(
        "import socket\n", encoding="utf-8"
    )
    (tmp_path / "hooks" / "shared_util.py").write_text(
        "# fractalpus: hook-helper\nVALUE = 1\n", encoding="utf-8"
    )

    res = _check_hooks_registration(tmp_path, {"fast_default_run": False})
    assert res["status"] == "ok", f"expected ok, got: {res}"


def test_hooks_registration_still_fails_on_orphan_or_disabled_hook(tmp_path: Path) -> None:
    _write_minimal_hooks_repo(tmp_path, enabled=True)
    (tmp_path / "hooks" / "unregistered_entrypoint.py").write_text(
        "print('orphan')\n", encoding="utf-8"
    )
    res_orphan = _check_hooks_registration(tmp_path, {"fast_default_run": False})
    assert res_orphan["status"] == "error"
    assert "unregistered_entrypoint.py" in res_orphan["evidence"]["missing"]

    # Remove orphan, disable registered hook -> must still fail
    (tmp_path / "hooks" / "unregistered_entrypoint.py").unlink()
    _write_minimal_hooks_repo(tmp_path, enabled=False)
    res_disabled = _check_hooks_registration(tmp_path, {"fast_default_run": False})
    assert res_disabled["status"] == "error"
    assert any("session_start.py" in item for item in res_disabled["evidence"]["disabled"])


def test_bounded_tail_receipt_reads_and_fast_post_receipt_completion(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.lock.json").write_text(
        json.dumps({"schema_version": "1.0", "installed_version": "5.8.1"}),
        encoding="utf-8",
    )

    # Create a large (>2MB) host_upgrade_receipts.jsonl to verify bounded memory tail reading
    receipt_path = tmp_path / _RECEIPT_REL_PATH
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    filler_row = json.dumps({"ok": True, "merge_commit_sha": "a" * 40, "pad": "x" * 2048}) + "\n"
    final_row = json.dumps({
        "ok": True,
        "merge_commit_sha": "b" * 40,
        "mcp_recycled_pids": [12345, 67890],
    }) + "\n"
    with receipt_path.open("w", encoding="utf-8") as fh:
        for _ in range(1100):
            fh.write(filler_row)
        fh.write(final_row)

    tracemalloc.start()
    try:
        t0 = time.perf_counter()
        tail = _read_tail_lines(receipt_path, max_bytes=64 * 1024)
        assert len(tail) < 100
        assert _read_last_receipt_sha(tmp_path) == "b" * 40
        assert _read_latest_recycled_mcp_pids(tmp_path) == [12345, 67890]

        lock_res = sync_ops_lockfile(tmp_path, installed_version="5.8.2", commit_sha="c" * 40)
        assert lock_res["ok"] is True and lock_res["updated"] is True

        epoch_info = stamp_upgrade_epoch(
            tmp_path,
            version="5.8.2",
            commit_sha="c" * 40,
            source="local_self_upgrade",
        )
        stamp_mcp_server_live_epoch(
            tmp_path,
            observed_upgrade_epoch=int(epoch_info["upgrade_epoch"]),
            observed_upgrade_epoch_sha256=epoch_info["upgrade_epoch_sha256"],
            commit_sha="c" * 40,
            version="5.8.2",
            mark_reload_required=False,
        )
        evt = emit_self_upgrade_activated_event(
            tmp_path,
            version="5.8.2",
            merge_commit_sha="c" * 40,
            previous_commit_sha=None,
            observed_upgrade_epoch=int(epoch_info["upgrade_epoch"]),
            elapsed_s=1.2,
            within_budget=True,
        )
        assert Path(evt["event_path"]).is_file()
        assert _append_receipt(receipt_path, {"ok": True, "merge_commit_sha": "c" * 40}) is True
        elapsed = time.perf_counter() - t0
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert elapsed < 5.0, f"post-receipt path took too long: {elapsed:.2f}s"
    assert peak_bytes < 25 * 1024 * 1024, f"post-receipt path spiked memory: {peak_bytes} bytes"


def test_collect_new_capabilities_uses_no_renames_and_bounded_timeout(tmp_path: Path) -> None:
    captured: list[tuple[tuple[str, ...], dict[str, object]]] = []

    def _fake_run_git(repo_root: Path, *git_args: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured.append((git_args, dict(kwargs)))
        return subprocess.CompletedProcess(
            args=["git", *git_args],
            returncode=0,
            stdout="fractalpus/doctor_cells/hooks_canary.py\nfractalpus/local_self_upgrade.py\n",
            stderr="",
        )

    with mock.patch("fractalpus.local_self_upgrade._run_git", side_effect=_fake_run_git):
        areas = _collect_new_capabilities(tmp_path, "1" * 40, "2" * 40)

    assert "fractalpus/doctor_cells" in areas
    assert "fractalpus/local_self_upgrade.py" in areas
    assert captured, "_run_git should have been called"
    git_args, kwargs = captured[0]
    assert "--no-renames" in git_args
    assert float(kwargs.get("timeout", 999.0)) <= 5.0
