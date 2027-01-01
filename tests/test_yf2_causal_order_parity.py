"""Parity and contract tests for epoch_stamp_s0 causal_order.blood."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
EPOCH_DIR = REPO_ROOT / "fractalpus-native" / "epoch_stamp_s0"
CAUSAL_BLOOD = EPOCH_DIR / "src" / "causal_order.blood"
MAIN_BLOOD = EPOCH_DIR / "src" / "main.blood"


def _find_blood_exe() -> str | None:
    on_path = shutil.which("blood")
    if on_path:
        return on_path
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        candidate = Path(local_app) / "Programs" / "Blood" / "bin" / "blood.exe"
        if candidate.is_file():
            return str(candidate)
    return None


def _run_blood_op(blood_exe: str, payload: dict) -> dict:
    proc = subprocess.run(
        [blood_exe, "run"],
        cwd=EPOCH_DIR,
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"blood run failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip().startswith("{")]
    assert lines, f"no JSON output from blood run: {proc.stdout!r}"
    return json.loads(lines[-1])


def test_causal_order_source_and_wiring_contract() -> None:
    assert CAUSAL_BLOOD.is_file()
    causal_src = CAUSAL_BLOOD.read_text(encoding="utf-8")
    main_src = MAIN_BLOOD.read_text(encoding="utf-8")

    assert "namespace epoch_stamp_s0" in causal_src
    assert "pub fn check_causal_order" in causal_src
    assert "pub fn stamp_causal_epoch" in causal_src
    assert 'backend: str = "native_blood_s0"' in causal_src
    assert "pub mod " not in causal_src
    assert "@test" not in causal_src
    assert "HARD_CAP_" not in causal_src
    assert "MAX_WORKERS" not in causal_src

    assert "check_causal_order" in main_src
    assert "stamp_causal_epoch" in main_src


def test_causal_order_live_blood_cli_parity() -> None:
    blood_exe = _find_blood_exe()
    if not blood_exe:
        return

    ok_resp = _run_blood_op(
        blood_exe,
        {
            "op": "check_causal_order",
            "targets": [],
            "events": [
                {"id": "e1", "seat": "s1", "epoch": 1, "parent_id": ""},
                {"id": "e2", "seat": "s2", "epoch": 2, "parent_id": "e1"},
                {"id": "e3", "seat": "s1", "epoch": 3, "parent_id": "e2"},
            ],
        },
    )
    assert ok_resp["ok"] is True
    assert ok_resp["valid"] is True
    assert ok_resp["backend"] == "native_blood_s0"
    assert ok_resp["errors"] == []
    assert ok_resp["next_epoch"] == 4

    bad_resp = _run_blood_op(
        blood_exe,
        {
            "op": "check_causal_order",
            "targets": [],
            "events": [
                {"id": "e1", "seat": "s1", "epoch": 5, "parent_id": ""},
                {"id": "e2", "seat": "s1", "epoch": 4, "parent_id": "e1"},
            ],
        },
    )
    assert bad_resp["ok"] is True
    assert bad_resp["valid"] is False
    assert bad_resp["backend"] == "native_blood_s0"
    assert bad_resp["errors"]

    stamp_resp = _run_blood_op(
        blood_exe,
        {
            "op": "stamp_causal_epoch",
            "targets": [],
            "events": [
                {"id": "e1", "seat": "s1", "epoch": 1, "parent_id": ""},
                {"id": "e2", "seat": "s2", "epoch": 5, "parent_id": "e1"},
            ],
            "new_id": "e3",
            "new_seat": "s1",
            "new_parent_id": "e2",
        },
    )
    assert stamp_resp["ok"] is True
    assert stamp_resp["valid"] is True
    assert stamp_resp["backend"] == "native_blood_s0"
    assert stamp_resp["epoch"] == 6
    assert stamp_resp["next_epoch"] == 7
