"""Regression tests for channel_lint hook-helper marker and deferred local_main_sync honesty."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.doctor_cells.hooks_canary import _is_non_hook_helper_script
from fractalpus.upgrade_cells.local_main_sync import run_local_main_with_full_sync


def test_channel_lint_recognized_as_non_hook_helper() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    channel_lint = repo_root / "hooks" / "channel_lint.py"
    assert channel_lint.is_file()
    assert _is_non_hook_helper_script(channel_lint) is True


def test_local_main_sync_propagates_deferred_without_writing_false_activation_receipt(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    (repo_root / ".ops").mkdir(parents=True)
    (repo_root / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "5.13.0"}),
        encoding="utf-8",
    )
    lock_path = repo_root / ".ops" / "fractalpus.lock.json"
    lock_path.write_text(
        json.dumps({"installed_version": "5.12.0", "ref": "v5.12.0"}),
        encoding="utf-8",
    )

    plugins_dir = tmp_path / "plugins"
    (plugins_dir / "fractalpus").mkdir(parents=True)
    (plugins_dir / "fractalpus" / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "5.12.0"}),
        encoding="utf-8",
    )

    def _deferred_runner(_args: argparse.Namespace) -> int:
        print(
            json.dumps(
                {
                    "ok": True,
                    "deferred": True,
                    "status": "deferred_active_shifts",
                    "reason": "active_shifts_running",
                }
            )
        )
        return 0

    args = argparse.Namespace(
        repo_root=str(repo_root),
        plugins_dir=str(plugins_dir),
        dry_run=False,
        json=True,
        skip_native=False,
    )

    res = run_local_main_with_full_sync(
        args,
        upgrade_runner=_deferred_runner,
        repo_root=repo_root,
        plugins_dir=plugins_dir,
        home_dir=tmp_path,
        python_prober=lambda p: {"ok": True, "version": "5.13.0", "python": str(p)},
    )

    assert res["ok"] is True
    assert res["rc"] == 0
    assert res["deferred"] is True
    assert res["deferred_reason"] == "active_shifts_running"
    assert (
        res["hint"]
        == "plugin swap deferred due to active shifts; re-run with --force to swap live"
    )
    assert res["receipt_paths"] == {}
    assert not (repo_root / ".ops" / "last_activation_receipt.json").exists()
    assert not (plugins_dir / "fractalpus" / ".activation_receipt.json").exists()
    assert res["lockfile_sync"]["updated"] is False
    assert res["lockfile_sync"]["reason"] == "deferred_active_shifts"
    lock_data = json.loads(lock_path.read_text(encoding="utf-8"))
    assert lock_data["installed_version"] == "5.12.0"
