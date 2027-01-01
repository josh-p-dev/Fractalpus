"""Real clean-room tests for consumer upgrade & shadow-free doctor parity (ZU-3 #7884)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import fractalpus
import fractalpus.commands as fractalpus_commands
from fractalpus.upgrade_cells.clean_room_upgrade_parity_crucible import (
    LOCKFILE_RELPATH,
    SHADOW_BIN_NAMES,
    check_lockfile_version_sync,
    check_shadow_free_cli,
    run_clean_room_upgrade_parity_crucible,
    sync_lockfile_version,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _clean_env() -> dict[str, str]:
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(REPO_ROOT)
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def test_lockfile_version_sync_and_drift_detection(tmp_path: Path) -> None:
    installed_version = str(fractalpus.__version__).strip()
    assert installed_version

    missing = check_lockfile_version_sync(tmp_path, installed_version)
    assert missing["ok"] is False
    assert missing["exists"] is False
    assert missing["drifted"] is True

    sync_lockfile_version(tmp_path, "0.0.0-drift")
    drifted = check_lockfile_version_sync(tmp_path, installed_version)
    assert drifted["ok"] is False
    assert drifted["exists"] is True
    assert drifted["drifted"] is True
    assert drifted["actual_version"] == "0.0.0-drift"

    lock_path = sync_lockfile_version(tmp_path, installed_version)
    assert lock_path == tmp_path / LOCKFILE_RELPATH
    assert lock_path.is_file()

    synced = check_lockfile_version_sync(tmp_path, installed_version)
    assert synced["ok"] is True
    assert synced["drifted"] is False
    assert synced["actual_version"] == installed_version


def test_shadow_free_cli_detection_and_pass(tmp_path: Path) -> None:
    clean_before = check_shadow_free_cli(tmp_path)
    assert clean_before["ok"] is True
    assert clean_before["shadows_found"] == []

    bin_dir = tmp_path / ".local" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in SHADOW_BIN_NAMES:
        (bin_dir / name).write_text("#!/bin/sh\necho shadow\n", encoding="utf-8")

    detected = check_shadow_free_cli(tmp_path)
    assert detected["ok"] is False
    assert len(detected["shadows_found"]) == len(SHADOW_BIN_NAMES)

    for name in SHADOW_BIN_NAMES:
        (bin_dir / name).unlink()

    clean_after = check_shadow_free_cli(tmp_path)
    assert clean_after["ok"] is True
    assert clean_after["shadows_found"] == []


def test_run_clean_room_upgrade_parity_crucible_passes_and_cleans_up() -> None:
    receipt = run_clean_room_upgrade_parity_crucible(keep_temp=False)
    try:
        assert receipt["schema_version"] == "1.0"
        assert receipt["ok"] is True
        assert receipt["cleaned_up"] is True
        assert receipt["duration_ms"] > 0

        checks = receipt["checks"]
        assert checks["lockfile_sync"]["ok"] is True
        assert checks["lockfile_sync"]["drift_detected"] is True
        assert checks["lockfile_sync"]["synced_after_convergence"] is True

        assert checks["shadow_free_cli"]["ok"] is True
        assert checks["shadow_free_cli"]["shadow_detected_ok"] is True
        assert checks["shadow_free_cli"]["shadow_free_pass"] is True

        assert checks["doctor_parity"]["ok"] is True
        assert checks["doctor_parity"]["returncode"] == 0
        assert checks["doctor_parity"]["checks"]["exit_zero"] is True
        assert checks["doctor_parity"]["duration_ms"] >= 0

        for root in receipt["temp_roots"]:
            assert not Path(root).exists()
    finally:
        for root in receipt.get("temp_roots", ()):
            shutil.rmtree(root, ignore_errors=True)


def test_cli_onboarding_crucible_upgrade_parity_json(capsys: Any) -> None:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    fractalpus_commands.register_all_commands(subparsers)

    args = parser.parse_args(["onboarding-crucible", "--upgrade-parity", "--json"])
    rc = args.func(args)
    assert rc == 0

    captured = capsys.readouterr()
    receipt = json.loads(captured.out)
    assert receipt["ok"] is True
    assert receipt["checks"]["lockfile_sync"]["ok"] is True
    assert receipt["checks"]["shadow_free_cli"]["ok"] is True
    assert receipt["checks"]["doctor_parity"]["ok"] is True


def test_cli_subprocess_upgrade_parity_flag() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus", "onboarding-crucible", "--upgrade-parity", "--json"],
        cwd=REPO_ROOT,
        env=_clean_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, f"CLI failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    receipt = json.loads(proc.stdout)
    assert receipt["ok"] is True
    assert receipt["cleaned_up"] is True
