"""GO-1 (#9173): Pure-Blood S0 Monotonic Quorum & Lease-Epoch Fence Crate (quorum_fence_s0)."""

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
CRATE_DIR = NATIVE_ROOT / "quorum_fence_s0"

INVENTED_CAP_PATTERNS = (
    r"\bHARD_CAP_",
    r"\bMAX_WORKERS\b",
    r"\bMAX_TABS\b",
    r"\bclamp_.*_concurrency\b",
)


def _py_eval_quorum(acks: int, voters: int) -> dict[str, object]:
    """Reference Python stdlib implementation matching quorum_fence_s0."""
    if voters <= 0:
        return {"ok": True, "quorum_ok": False, "reason": "invalid_voters"}
    if acks < 0 or acks > voters:
        return {"ok": True, "quorum_ok": False, "reason": "invalid_acks"}
    if acks * 2 > voters:
        return {"ok": True, "quorum_ok": True, "reason": "quorum_reached"}
    if acks * 2 == voters:
        return {"ok": True, "quorum_ok": False, "reason": "split_quorum"}
    return {"ok": True, "quorum_ok": False, "reason": "insufficient_acks"}


def _py_eval_lease_fence(
    active_seq: int,
    active_epoch_ms: int,
    active_cid: str,
    candidate_seq: int,
    candidate_epoch_ms: int,
    candidate_cid: str,
) -> dict[str, object]:
    """Reference Python stdlib implementation matching quorum_fence_s0."""
    if candidate_seq < active_seq:
        return {"ok": True, "accepted": False, "reason": "stale_seq"}
    if candidate_seq == active_seq:
        if candidate_cid != active_cid:
            return {"ok": True, "accepted": False, "reason": "owner_conflict"}
        if candidate_epoch_ms < active_epoch_ms:
            return {"ok": True, "accepted": False, "reason": "stale_epoch"}
        return {"ok": True, "accepted": True, "reason": "idempotent_owner"}
    if candidate_epoch_ms < active_epoch_ms:
        return {"ok": True, "accepted": False, "reason": "stale_epoch"}
    return {"ok": True, "accepted": True, "reason": "monotonic_advance"}


def _locate_blood() -> str | None:
    locator = NATIVE_ROOT / "toolchain" / "blood_locator.py"
    if not locator.exists():
        return None
    proc = subprocess.run(
        ["python", "-B", str(locator), "--tool", "blood"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    candidate = proc.stdout.strip()
    if proc.returncode == 0 and candidate and Path(candidate).exists():
        return candidate
    return None


def test_crate_layout_and_registration() -> None:
    discovered = {
        p.relative_to(CRATE_DIR).as_posix()
        for p in CRATE_DIR.rglob("*")
        if p.is_file()
    }
    assert "package.blood" in discovered
    assert "src/main.blood" in discovered
    assert "src/quorum_fence.blood" in discovered
    assert any(rel.startswith("tests/") and rel.endswith(".blood") for rel in discovered)

    workspace = (NATIVE_ROOT / "workspace.blood").read_text(encoding="utf-8")
    assert '"quorum_fence_s0"' in workspace

    cli_pkg = (NATIVE_ROOT / "cli" / "package.blood").read_text(encoding="utf-8")
    assert 'name: "quorum_fence_s0"' in cli_pkg
    assert 'path: "../quorum_fence_s0"' in cli_pkg

    health = (NATIVE_ROOT / "cli" / "health.blood").read_text(encoding="utf-8")
    assert '"quorum_fence_s0"' in health
    assert "pub fn smoke_quorum_fence_s0()" in health
    assert "quorum_fence_s0.eval_quorum(" in health
    assert "quorum_fence_s0.eval_lease_fence(" in health
    assert health.count("smoke_quorum_fence_s0()") >= 2

    cli_main = (NATIVE_ROOT / "cli" / "main.blood").read_text(encoding="utf-8")
    assert 'if smoke_quorum_fence_s0() { passed_crates.push("quorum_fence_s0") }' in cli_main

    cli_tests = (NATIVE_ROOT / "cli" / "cli_tests.blood").read_text(encoding="utf-8")
    assert "quorum_fence_s0" in cli_tests
    assert "smoke_quorum_fence_s0()" in cli_tests


def test_zero_unsafe_and_zero_invented_caps() -> None:
    src = (CRATE_DIR / "src" / "quorum_fence.blood").read_text(encoding="utf-8")
    main_src = (CRATE_DIR / "src" / "main.blood").read_text(encoding="utf-8")
    combined_code = "\n".join(
        line
        for line in (src + "\n" + main_src).splitlines()
        if not line.lstrip().startswith("//")
    )

    assert "namespace quorum_fence_s0" in src
    assert "pub fn eval_quorum(" in src
    assert "pub fn eval_lease_fence(" in src
    assert "std.Unsafe" not in combined_code
    assert re.search(r"\bunsafe\b", combined_code) is None
    for pattern in INVENTED_CAP_PATTERNS:
        assert re.search(pattern, combined_code) is None, f"forbidden pattern {pattern}"


def test_quorum_and_lease_fence_reference_semantics() -> None:
    assert _py_eval_quorum(2, 3) == {"ok": True, "quorum_ok": True, "reason": "quorum_reached"}
    assert _py_eval_quorum(2, 4) == {"ok": True, "quorum_ok": False, "reason": "split_quorum"}
    assert _py_eval_quorum(1, 4) == {"ok": True, "quorum_ok": False, "reason": "insufficient_acks"}
    assert _py_eval_quorum(0, 0) == {"ok": True, "quorum_ok": False, "reason": "invalid_voters"}
    assert _py_eval_quorum(1, -3) == {"ok": True, "quorum_ok": False, "reason": "invalid_voters"}
    assert _py_eval_quorum(-1, 3) == {"ok": True, "quorum_ok": False, "reason": "invalid_acks"}
    assert _py_eval_quorum(4, 3) == {"ok": True, "quorum_ok": False, "reason": "invalid_acks"}

    assert _py_eval_lease_fence(1, 1000, "cid-a", 2, 1500, "cid-b") == {
        "ok": True,
        "accepted": True,
        "reason": "monotonic_advance",
    }
    assert _py_eval_lease_fence(2, 1500, "cid-b", 2, 1500, "cid-b") == {
        "ok": True,
        "accepted": True,
        "reason": "idempotent_owner",
    }
    assert _py_eval_lease_fence(2, 1500, "cid-b", 2, 1600, "cid-c") == {
        "ok": True,
        "accepted": False,
        "reason": "owner_conflict",
    }
    assert _py_eval_lease_fence(5, 2000, "cid-a", 4, 2500, "cid-b") == {
        "ok": True,
        "accepted": False,
        "reason": "stale_seq",
    }
    assert _py_eval_lease_fence(5, 2000, "cid-a", 6, 1999, "cid-b") == {
        "ok": True,
        "accepted": False,
        "reason": "stale_epoch",
    }


def test_blood_native_check_and_test() -> None:
    blood = _locate_blood()
    if blood is None:
        pytest.skip("blood toolchain not installed locally")

    with tempfile.TemporaryDirectory(prefix="blood_iso_go1_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        iso_db = str(tmp_path / "db")
        isolated_crate = tmp_path / "quorum_fence_s0"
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
