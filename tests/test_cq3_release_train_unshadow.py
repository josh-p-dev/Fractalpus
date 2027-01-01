"""Behavioral and adversarial tests for release_train unshadowing (CQ3-8372)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
RECONCILE_FACADE_PATH = (
    REPO_ROOT / "fractalpus" / "release_train" / "reconcile_facade.py"
)
PACKAGE_MAIN_PATH = REPO_ROOT / "fractalpus" / "release_train" / "__main__.py"

KEY_SUBMODULES = (
    "runner",
    "policy",
    "git_history",
    "changelog",
    "receipts",
    "ci_gate",
    "clean_room_gate",
    "parity",
    "behavioral_delta_gate",
)

LEGACY_SYMBOLS = (
    "ReleaseState",
    "ReleaseTrainConfig",
    "ReleaseTrainController",
    "build_dry_run_plan",
    "build_parser",
    "main",
    "validate_semver",
    "verify_native_blood_release_manifest",
)


def _run_python(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )


def test_import_order_package_then_facade_and_submodules() -> None:
    imports = "\n".join(
        [
            "import fractalpus.release_train",
            "import fractalpus.release_train.reconcile_facade",
            *[f"import fractalpus.release_train.{name}" for name in KEY_SUBMODULES],
            "print('OK')",
        ]
    )
    proc = _run_python(imports)
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert proc.stdout.strip() == "OK"


def test_import_order_facade_first_then_package_and_symbols() -> None:
    code = "\n".join(
        [
            "import fractalpus.release_train.reconcile_facade as rf",
            "import fractalpus.release_train as rt",
            "from fractalpus.release_train import build_dry_run_plan, main",
            "assert callable(build_dry_run_plan)",
            "assert callable(main)",
            "assert hasattr(rf, 'build_dry_run_reconcile_plan')",
            "assert hasattr(rf, 'reconcile_release_train')",
            "assert hasattr(rt, 'build_dry_run_reconcile_plan')",
            "assert hasattr(rt, 'reconcile_release_train')",
            "print('OK')",
        ]
    )
    proc = _run_python(code)
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert proc.stdout.strip() == "OK"


def test_module_cli_dry_run_json_deterministic() -> None:
    if not PACKAGE_MAIN_PATH.is_file():
        pytest.skip("fractalpus/release_train/__main__.py is not present")

    cmd = [
        sys.executable,
        "-m",
        "fractalpus.release_train",
        "--version",
        "1.2.3",
        "--dry-run",
        "--json",
    ]
    first = subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    second = subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert first.returncode == 0, f"stdout={first.stdout}\nstderr={first.stderr}"
    assert second.returncode == 0, f"stdout={second.stdout}\nstderr={second.stderr}"
    first_payload = json.loads(first.stdout)
    second_payload = json.loads(second.stdout)
    assert isinstance(first_payload, dict)
    assert first_payload == second_payload


def test_dry_run_reconcile_is_idempotent_and_non_mutating(tmp_path: Path) -> None:
    from fractalpus.release_train.reconcile_facade import (
        build_dry_run_reconcile_plan,
        reconcile_release_train,
    )

    repo_root = tmp_path / "repo"
    dist_dir = tmp_path / "dist"
    ops_dir = tmp_path / "ops"
    repo_root.mkdir()
    dist_dir.mkdir()
    ops_dir.mkdir()

    before = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))

    plan_1 = build_dry_run_reconcile_plan(
        version="1.2.3",
        repo_root=repo_root,
        dist_dir=dist_dir,
        ops_dir=ops_dir,
    )
    plan_2 = build_dry_run_reconcile_plan(
        version="1.2.3",
        repo_root=repo_root,
        dist_dir=dist_dir,
        ops_dir=ops_dir,
    )
    assert isinstance(plan_1, dict)
    assert plan_1 == plan_2
    assert plan_1.get("mutates_state") is False

    rec_1 = reconcile_release_train(
        dry_run=True,
        version="1.2.3",
        repo_root=repo_root,
        dist_dir=dist_dir,
        ops_dir=ops_dir,
    )
    rec_2 = reconcile_release_train(
        dry_run=True,
        version="1.2.3",
        repo_root=repo_root,
        dist_dir=dist_dir,
        ops_dir=ops_dir,
    )
    assert isinstance(rec_1, dict)
    assert rec_1 == rec_2
    assert rec_1.get("mutates_state") is False

    after = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    assert after == before


def test_legacy_symbol_parity() -> None:
    import fractalpus.release_train as rt

    missing = [name for name in LEGACY_SYMBOLS if not hasattr(rt, name)]
    assert missing == [], f"Missing legacy symbols on fractalpus.release_train: {missing}"


def test_reconcile_facade_loc_within_budget() -> None:
    assert RECONCILE_FACADE_PATH.is_file(), f"Missing {RECONCILE_FACADE_PATH}"
    line_count = len(RECONCILE_FACADE_PATH.read_text(encoding="utf-8").splitlines())
    assert line_count <= 500, f"reconcile_facade.py has {line_count} LOC (limit: 500)"
