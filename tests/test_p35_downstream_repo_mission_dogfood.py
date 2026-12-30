"""E2E tests for P35 Autonomous Downstream Repo Mission Dogfood & Public/Private Airlock."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import fractalpus
from fractalpus.downstream_transfer_gate import (
    evaluate_public_private_airlock,
    run_downstream_repo_mission_dogfood,
    verify_downstream_pr_readiness,
    verify_downstream_smartscripts_and_hooks,
    verify_downstream_v5_upgrade_parity,
)
from fractalpus.self_host_dogfood import (
    EngineStageReceipt,
    run_self_host_dogfood_cycle,
    verify_downstream_repo_mission_dogfood,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def _write_s1_s2_receipts(ops_dir: Path) -> Path:
    ops_dir.mkdir(parents=True, exist_ok=True)
    receipts_path = ops_dir / "hook_receipts.jsonl"
    entries = [
        {
            "system": "S1",
            "tier": "S1",
            "hook": "session_start_guard",
            "status": "ok",
        },
        {
            "system": "S2",
            "tier": "S2",
            "hook": "pre_pr_verification",
            "status": "ok",
        },
    ]
    receipts_path.write_text(
        "\n".join(json.dumps(entry) for entry in entries) + "\n",
        encoding="utf-8",
    )
    return receipts_path


def _create_sterile_downstream_repo(base_dir: Path) -> Path:
    repo = base_dir / "downstream_sample"
    repo.mkdir(parents=True, exist_ok=True)

    _run_git(repo, "init")
    _run_git(repo, "checkout", "-B", "main")
    _run_git(repo, "config", "user.name", "Downstream Bot")
    _run_git(repo, "config", "user.email", "bot@example.invalid")

    (repo / ".gitignore").write_text(
        ".ops/\n__pycache__/\n.pytest_cache/\n*.pyc\n",
        encoding="utf-8",
    )
    (repo / "README.md").write_text("# Downstream Sample\n", encoding="utf-8")
    _run_git(repo, "add", ".gitignore", "README.md")
    _run_git(repo, "commit", "-m", "chore: initial commit")

    _run_git(repo, "checkout", "-b", "feat/downstream-mission")

    pkg_dir = repo / "sample_pkg"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "__init__.py").write_text(
        'from .calc import add\n\n__all__ = ["add"]\n',
        encoding="utf-8",
    )
    (pkg_dir / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )

    tests_dir = repo / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)
    (tests_dir / "test_calc.py").write_text(
        "from sample_pkg import add\n\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )

    _run_git(repo, "add", "sample_pkg", "tests")
    _run_git(repo, "commit", "-m", "feat: add sample calc package and tests")

    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "fractalpus_version": fractalpus.__version__,
                "version": fractalpus.__version__,
                "mode": "downstream",
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    _write_s1_s2_receipts(ops_dir)
    return repo


def _subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    root_str = str(REPO_ROOT)
    env["PYTHONPATH"] = f"{root_str}{os.pathsep}{existing}" if existing else root_str
    return env


def test_clean_downstream_repo_passes_all_four_pillars(tmp_path: Path) -> None:
    repo = _create_sterile_downstream_repo(tmp_path)

    report = run_downstream_repo_mission_dogfood(
        repo,
        ops_dir=repo / ".ops",
        run_tests=True,
        expected_major=5,
    )

    assert isinstance(report["schema_version"], str) and report["schema_version"]
    assert report["ok"] is True, report

    pillars = report["pillars"]
    for pillar_name in (
        "v5_upgrade_parity",
        "smartscripts_and_hooks",
        "pr_readiness",
        "public_private_airlock",
    ):
        assert pillar_name in pillars, f"missing pillar {pillar_name}"
        assert pillars[pillar_name]["ok"] is True, pillars[pillar_name]

    assert report["airlock"]["ok"] is True
    assert report["airlock"]["airlock_status"] == "clean"
    assert report["airlock"]["scanned_files"] >= 4
    assert report["airlock"]["violations"] == []

    pr_receipt = report["pr_readiness_receipt"]
    assert pr_receipt["ok"] is True
    assert pr_receipt["pr_ready"] is True
    assert pr_receipt["branch"] == "feat/downstream-mission"
    assert pr_receipt["head_sha"]
    assert pr_receipt["working_tree_clean"] is True
    assert pr_receipt["tests_ok"] is True
    assert pr_receipt["airlock_ok"] is True
    assert pr_receipt["errors"] == []


def test_v5_upgrade_parity_and_smartscripts_hooks_contracts(tmp_path: Path) -> None:
    repo = _create_sterile_downstream_repo(tmp_path)

    parity_ok = verify_downstream_v5_upgrade_parity(repo, expected_major=5)
    assert parity_ok["ok"] is True

    parity_bad = verify_downstream_v5_upgrade_parity(repo, expected_major=99)
    assert parity_bad["ok"] is False

    hooks_ok = verify_downstream_smartscripts_and_hooks(repo, ops_dir=repo / ".ops")
    assert hooks_ok["ok"] is True
    assert hooks_ok["smartscript_ok"] is True
    assert hooks_ok["hook_receipts_ok"] is True
    assert hooks_ok["s1_receipt_count"] >= 1
    assert hooks_ok["s2_receipt_count"] >= 1

    empty_ops = tmp_path / "empty_ops"
    empty_ops.mkdir(parents=True, exist_ok=True)
    hooks_missing = verify_downstream_smartscripts_and_hooks(repo, ops_dir=empty_ops)
    assert hooks_missing["ok"] is False
    assert hooks_missing["hook_receipts_ok"] is False


def test_airlock_blocks_staged_synthetic_secret(tmp_path: Path) -> None:
    repo = _create_sterile_downstream_repo(tmp_path)
    synthetic_secret = "sk" + "-proj-" + "a" * 32
    leak_file = repo / "config_leak.txt"
    leak_file.write_text(f"API_KEY={synthetic_secret}\n", encoding="utf-8")
    _run_git(repo, "add", "config_leak.txt")

    result = evaluate_public_private_airlock(repo)
    assert result["ok"] is False
    assert result["airlock_status"] == "blocked"
    assert len(result["violations"]) >= 1


def test_airlock_blocks_machine_local_path(tmp_path: Path) -> None:
    repo = _create_sterile_downstream_repo(tmp_path)
    local_path = "C:\\" + "Users\\alice\\private\\notes.txt"
    path_file = repo / "notes_ref.txt"
    path_file.write_text(f"source={local_path}\n", encoding="utf-8")
    _run_git(repo, "add", "notes_ref.txt")
    _run_git(repo, "commit", "-m", "chore: add local path leak")

    result = evaluate_public_private_airlock(repo)
    assert result["ok"] is False
    assert result["airlock_status"] == "blocked"
    assert len(result["violations"]) >= 1


@pytest.mark.parametrize("rel_capture", ["screen.cul-capture.png", ".ops/captures/snap.png"])
def test_airlock_blocks_private_capture_files(tmp_path: Path, rel_capture: str) -> None:
    repo = _create_sterile_downstream_repo(tmp_path)
    capture_file = repo / rel_capture
    capture_file.parent.mkdir(parents=True, exist_ok=True)
    capture_file.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    _run_git(repo, "add", "-f", rel_capture)

    result = evaluate_public_private_airlock(repo)
    assert result["ok"] is False
    assert result["airlock_status"] == "blocked"
    assert len(result["violations"]) >= 1


def test_pr_readiness_fails_on_main_branch(tmp_path: Path) -> None:
    repo = _create_sterile_downstream_repo(tmp_path)
    _run_git(repo, "checkout", "main")

    result = verify_downstream_pr_readiness(repo, run_tests=False)
    assert result["ok"] is False
    assert result["pr_ready"] is False
    assert result["branch"] == "main"
    assert len(result["errors"]) >= 1


def test_pr_readiness_fails_with_dirty_working_tree(tmp_path: Path) -> None:
    repo = _create_sterile_downstream_repo(tmp_path)
    (repo / "README.md").write_text("# Downstream Sample (dirty)\n", encoding="utf-8")

    result = verify_downstream_pr_readiness(repo, run_tests=False)
    assert result["ok"] is False
    assert result["pr_ready"] is False
    assert result["working_tree_clean"] is False
    assert len(result["errors"]) >= 1


def test_self_host_dogfood_verify_returns_live_receipt(tmp_path: Path) -> None:
    repo = _create_sterile_downstream_repo(tmp_path)

    receipt = verify_downstream_repo_mission_dogfood(
        repo / ".ops",
        downstream_repo=repo,
        live_mode=True,
        repo_root=REPO_ROOT,
    )

    assert isinstance(receipt, EngineStageReceipt)
    assert receipt.status == "ok", receipt
    assert receipt.live_verified is True
    assert receipt.evidence_class == "live_local_os_or_fs"
    assert receipt.engine_id == "downstream_repo_mission_dogfood"


def test_self_host_dogfood_cycle_records_honesty_ladder_entry(tmp_path: Path) -> None:
    repo = _create_sterile_downstream_repo(tmp_path)
    ops_dir = tmp_path / "dogfood_ops"
    _write_s1_s2_receipts(ops_dir)

    report = run_self_host_dogfood_cycle(
        repo_root=REPO_ROOT,
        ops_dir=ops_dir,
        live_mode=True,
        downstream_repo=repo,
    )

    assert "downstream_repo_mission_dogfood" in report.honesty_ladder
    ladder_entry = report.honesty_ladder["downstream_repo_mission_dogfood"]
    assert ladder_entry is not None


def test_cli_downstream_transfer_gate_json(tmp_path: Path) -> None:
    repo = _create_sterile_downstream_repo(tmp_path)

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.downstream_transfer_gate",
            "--downstream-repo",
            str(repo),
            "--json",
        ],
        cwd=str(REPO_ROOT),
        env=_subprocess_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )

    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True


def test_cli_self_host_dogfood_live_json(tmp_path: Path) -> None:
    repo = _create_sterile_downstream_repo(tmp_path)
    ops_dir = tmp_path / "cli_ops"
    _write_s1_s2_receipts(ops_dir)

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.self_host_dogfood",
            "--downstream-repo",
            str(repo),
            "--ops-dir",
            str(ops_dir),
            "--live",
        ],
        cwd=str(REPO_ROOT),
        env=_subprocess_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
    )

    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "downstream_repo_mission_dogfood" in proc.stdout
    payload = json.loads(proc.stdout)
    assert "downstream_repo_mission_dogfood" in payload.get("honesty_ladder", {})
