"""End-to-end tests for the clean-room onboarding and upgrade crucible (#4883)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import fractalpus.commands as fractalpus_commands
from fractalpus.onboarding.clean_room_onboarding_crucible import (
    run_clean_room_onboarding_crucible,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
_REQUIRED_PATHS = ("path_a", "path_b", "path_c")


def _clean_env() -> dict[str, str]:
    """Return a clean subprocess environment rooted at this checkout."""
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(REPO_ROOT)
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _assert_crucible_contract(receipt: dict[str, Any], *, expected_cleaned_up: bool) -> None:
    """Assert the shared receipt contract for all three lifecycle paths."""
    assert receipt["schema_version"] == "1.0"
    assert receipt["ok"] is True

    duration_ms = receipt["duration_ms"]
    assert isinstance(duration_ms, (int, float))
    assert not isinstance(duration_ms, bool)
    assert duration_ms > 0

    paths = receipt["paths"]
    assert isinstance(paths, dict)
    for path_key in _REQUIRED_PATHS:
        assert path_key in paths, f"missing crucible path: {path_key}"
        path_receipt = paths[path_key]
        assert isinstance(path_receipt, dict)
        assert path_receipt["ok"] is True, f"crucible {path_key} failed: {path_receipt!r}"

    temp_roots = receipt["temp_roots"]
    assert isinstance(temp_roots, list)
    assert len(temp_roots) > 0
    for root in temp_roots:
        assert isinstance(root, str) and root
        assert not Path(root).resolve().is_relative_to(REPO_ROOT.resolve()), (
            f"temp root must live outside repository checkout: {root}"
        )

    assert receipt["cleaned_up"] is expected_cleaned_up


def test_run_clean_room_onboarding_crucible_cleans_up_by_default() -> None:
    """Python API runs Paths A, B, and C end-to-end and deletes all temp roots."""
    receipt = run_clean_room_onboarding_crucible(keep_temp=False)
    try:
        _assert_crucible_contract(receipt, expected_cleaned_up=True)
        for root in receipt["temp_roots"]:
            assert not Path(root).exists(), f"temp root was not cleaned up: {root}"
    finally:
        for root in receipt.get("temp_roots", ()):
            shutil.rmtree(root, ignore_errors=True)


def test_cli_onboarding_crucible_json_entrypoint() -> None:
    """Live CLI entrypoint runs the crucible and emits a valid passing JSON receipt."""
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus", "onboarding-crucible", "--json"],
        cwd=REPO_ROOT,
        env=_clean_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
        check=False,
    )
    assert proc.returncode == 0, f"CLI failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"

    receipt = json.loads(proc.stdout)
    try:
        _assert_crucible_contract(receipt, expected_cleaned_up=True)
        for root in receipt["temp_roots"]:
            assert not Path(root).exists(), f"CLI left temp root behind: {root}"
    finally:
        for root in receipt.get("temp_roots", ()):
            shutil.rmtree(root, ignore_errors=True)


def test_run_clean_room_onboarding_crucible_keep_temp_preserves_roots() -> None:
    """keep_temp=True preserves temp roots on disk until caller deletes them."""
    receipt = run_clean_room_onboarding_crucible(keep_temp=True)
    temp_roots = [Path(root) for root in receipt.get("temp_roots", ())]
    try:
        _assert_crucible_contract(receipt, expected_cleaned_up=False)
        for root in temp_roots:
            assert root.exists() and root.is_dir(), f"expected kept temp root to exist: {root}"
    finally:
        for root in temp_roots:
            shutil.rmtree(root, ignore_errors=True)


def test_commands_discovery_and_dispatch_onboarding_crucible(capsys: Any) -> None:
    """Live fractalpus.commands discovery and dispatch runs onboarding-crucible end-to-end."""
    specs = fractalpus_commands.discover_commands()
    assert "onboarding-crucible" in specs

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    fractalpus_commands.register_all_commands(subparsers)

    args = parser.parse_args(["onboarding-crucible", "--json"])
    rc = args.func(args)
    assert rc == 0

    captured = capsys.readouterr()
    receipt = json.loads(captured.out)
    try:
        _assert_crucible_contract(receipt, expected_cleaned_up=True)
        for root in receipt["temp_roots"]:
            assert not Path(root).exists(), f"dispatched command left temp root behind: {root}"
    finally:
        for root in receipt.get("temp_roots", ()):
            shutil.rmtree(root, ignore_errors=True)
