"""GS-1 (#9197): Pure-Blood S0 Atomic Slot-Cutover & Monotonic Epoch Guard Crate (slot_cutover_s0)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"
CRATE_DIR = NATIVE_ROOT / "slot_cutover_s0"

INVENTED_CAP_PATTERNS = (
    r"\bHARD_CAP_",
    r"\bMAX_WORKERS\b",
    r"\bMAX_TABS\b",
    r"\bclamp_.*_concurrency\b",
)


def _py_eval_cutover(
    active_slot: str,
    active_epoch: int,
    target_slot: str,
    target_epoch: int,
    staging_verified: bool,
) -> dict[str, object]:
    """Reference Python stdlib implementation matching slot_cutover_s0."""
    if not active_slot.strip() or not target_slot.strip():
        return {"ok": True, "accepted": False, "reason": "invalid_slot"}
    if target_slot == active_slot:
        return {"ok": True, "accepted": False, "reason": "same_slot"}
    if not staging_verified:
        return {"ok": True, "accepted": False, "reason": "staging_unverified"}
    if target_epoch < active_epoch:
        return {"ok": True, "accepted": False, "reason": "epoch_downgrade"}
    if target_epoch == active_epoch:
        return {"ok": True, "accepted": False, "reason": "non_monotonic_epoch"}
    return {"ok": True, "accepted": True, "reason": "cutover_allowed"}


def _py_eval_rollback(
    active_slot: str,
    active_epoch: int,
    previous_slot: str,
    previous_epoch: int,
    previous_verified: bool,
    health_ok: bool,
) -> dict[str, object]:
    """Reference Python stdlib implementation matching slot_cutover_s0."""
    if health_ok:
        return {
            "ok": True,
            "rollback_needed": False,
            "selected_slot": active_slot,
            "selected_epoch": active_epoch,
            "reason": "healthy_no_rollback",
        }
    if not previous_slot.strip() or previous_slot == active_slot:
        return {
            "ok": True,
            "rollback_needed": False,
            "selected_slot": "",
            "selected_epoch": 0,
            "reason": "no_rollback_target",
        }
    if not previous_verified:
        return {
            "ok": True,
            "rollback_needed": False,
            "selected_slot": "",
            "selected_epoch": 0,
            "reason": "rollback_target_unverified",
        }
    if previous_epoch > active_epoch:
        return {
            "ok": True,
            "rollback_needed": False,
            "selected_slot": "",
            "selected_epoch": 0,
            "reason": "rollback_epoch_invalid",
        }
    return {
        "ok": True,
        "rollback_needed": True,
        "selected_slot": previous_slot,
        "selected_epoch": previous_epoch,
        "reason": "rollback_selected",
    }


def _locate_blood() -> str | None:
    locator = NATIVE_ROOT / "toolchain" / "blood_locator.py"
    if locator.exists():
        try:
            res = subprocess.run(
                ["python", "-B", str(locator), "--tool", "blood"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            candidate = res.stdout.strip()
            if res.returncode == 0 and candidate and Path(candidate).exists():
                return candidate
        except subprocess.TimeoutExpired:
            pass
    return shutil.which("blood")


def test_crate_layout_and_workspace_registration() -> None:
    assert CRATE_DIR.is_dir()
    assert (CRATE_DIR / "package.blood").is_file()
    assert (CRATE_DIR / ".gitignore").is_file()
    assert (CRATE_DIR / "src" / "slot_cutover.blood").is_file()
    assert (CRATE_DIR / "src" / "main.blood").is_file()
    assert (CRATE_DIR / "tests" / "slot_cutover_s0_tests.blood").is_file()

    discovered = [p.relative_to(CRATE_DIR).as_posix() for p in sorted(CRATE_DIR.rglob("*.blood"))]
    assert any(rel.startswith("src/") and rel.endswith(".blood") for rel in discovered)
    assert any(rel.startswith("tests/") and rel.endswith(".blood") for rel in discovered)

    workspace = (NATIVE_ROOT / "workspace.blood").read_text(encoding="utf-8")
    assert '"slot_cutover_s0"' in workspace

    cli_pkg = (NATIVE_ROOT / "cli" / "package.blood").read_text(encoding="utf-8")
    assert 'name: "slot_cutover_s0"' in cli_pkg
    assert 'path: "../slot_cutover_s0"' in cli_pkg

    health = (NATIVE_ROOT / "cli" / "health.blood").read_text(encoding="utf-8")
    assert '"slot_cutover_s0"' in health
    assert "pub fn smoke_slot_cutover_s0()" in health
    assert "slot_cutover_s0.eval_cutover(" in health
    assert "slot_cutover_s0.eval_rollback(" in health
    assert health.count("smoke_slot_cutover_s0()") >= 2

    cli_main = (NATIVE_ROOT / "cli" / "main.blood").read_text(encoding="utf-8")
    assert 'if smoke_slot_cutover_s0() { passed_crates.push("slot_cutover_s0") }' in cli_main

    cli_tests = (NATIVE_ROOT / "cli" / "cli_tests.blood").read_text(encoding="utf-8")
    assert "slot_cutover_s0" in cli_tests
    assert "smoke_slot_cutover_s0()" in cli_tests


def test_zero_unsafe_and_zero_invented_caps() -> None:
    src = (CRATE_DIR / "src" / "slot_cutover.blood").read_text(encoding="utf-8")
    main_src = (CRATE_DIR / "src" / "main.blood").read_text(encoding="utf-8")
    combined_code = "\n".join(
        line
        for line in (src + "\n" + main_src).splitlines()
        if not line.lstrip().startswith("//")
    )

    assert "namespace slot_cutover_s0" in src
    assert "pub fn eval_cutover(" in src
    assert "pub fn eval_rollback(" in src
    assert "std.Unsafe" not in combined_code
    assert re.search(r"\bunsafe\b", combined_code) is None
    for pattern in INVENTED_CAP_PATTERNS:
        assert re.search(pattern, combined_code) is None, f"forbidden pattern {pattern}"


def test_cutover_and_rollback_reference_semantics() -> None:
    assert _py_eval_cutover("blue", 1, "green", 2, True) == {
        "ok": True,
        "accepted": True,
        "reason": "cutover_allowed",
    }
    assert _py_eval_cutover("  ", 1, "green", 2, True) == {
        "ok": True,
        "accepted": False,
        "reason": "invalid_slot",
    }
    assert _py_eval_cutover("blue", 1, "", 2, True) == {
        "ok": True,
        "accepted": False,
        "reason": "invalid_slot",
    }
    assert _py_eval_cutover("blue", 1, "blue", 2, True) == {
        "ok": True,
        "accepted": False,
        "reason": "same_slot",
    }
    assert _py_eval_cutover("blue", 1, "green", 2, False) == {
        "ok": True,
        "accepted": False,
        "reason": "staging_unverified",
    }
    assert _py_eval_cutover("blue", 3, "green", 2, True) == {
        "ok": True,
        "accepted": False,
        "reason": "epoch_downgrade",
    }
    assert _py_eval_cutover("blue", 2, "green", 2, True) == {
        "ok": True,
        "accepted": False,
        "reason": "non_monotonic_epoch",
    }

    assert _py_eval_rollback("green", 2, "blue", 1, True, True) == {
        "ok": True,
        "rollback_needed": False,
        "selected_slot": "green",
        "selected_epoch": 2,
        "reason": "healthy_no_rollback",
    }
    assert _py_eval_rollback("green", 2, " ", 1, True, False) == {
        "ok": True,
        "rollback_needed": False,
        "selected_slot": "",
        "selected_epoch": 0,
        "reason": "no_rollback_target",
    }
    assert _py_eval_rollback("green", 2, "green", 1, True, False) == {
        "ok": True,
        "rollback_needed": False,
        "selected_slot": "",
        "selected_epoch": 0,
        "reason": "no_rollback_target",
    }
    assert _py_eval_rollback("green", 2, "blue", 1, False, False) == {
        "ok": True,
        "rollback_needed": False,
        "selected_slot": "",
        "selected_epoch": 0,
        "reason": "rollback_target_unverified",
    }
    assert _py_eval_rollback("green", 2, "blue", 5, True, False) == {
        "ok": True,
        "rollback_needed": False,
        "selected_slot": "",
        "selected_epoch": 0,
        "reason": "rollback_epoch_invalid",
    }
    assert _py_eval_rollback("green", 2, "blue", 1, True, False) == {
        "ok": True,
        "rollback_needed": True,
        "selected_slot": "blue",
        "selected_epoch": 1,
        "reason": "rollback_selected",
    }


def test_blood_native_check_and_test() -> None:
    blood = _locate_blood()
    if blood is None:
        pytest.skip("blood toolchain not installed locally")

    with tempfile.TemporaryDirectory(prefix="blood_iso_gs1_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        iso_db = str(tmp_path / "db")
        isolated_crate = tmp_path / "slot_cutover_s0"
        shutil.copytree(
            CRATE_DIR,
            isolated_crate,
            ignore=shutil.ignore_patterns(".blood", "target", "*.exe", "*.pdb"),
        )
        env = dict(os.environ)
        check = subprocess.run(
            [blood, "--db", iso_db, "check"],
            cwd=str(isolated_crate),
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
            check=False,
        )
        assert check.returncode == 0, f"blood check failed:\n{check.stdout}\n{check.stderr}"

        lint = subprocess.run(
            [blood, "--db", iso_db, "lint"],
            cwd=str(isolated_crate),
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
            check=False,
        )
        assert lint.returncode == 0, f"blood lint failed:\n{lint.stdout}\n{lint.stderr}"

        tests = subprocess.run(
            [blood, "--db", iso_db, "test"],
            cwd=str(isolated_crate),
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
            check=False,
        )
        assert tests.returncode == 0, f"blood test failed:\n{tests.stdout}\n{tests.stderr}"
