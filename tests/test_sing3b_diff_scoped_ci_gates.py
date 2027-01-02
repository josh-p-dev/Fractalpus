"""Tests for SING-3B: diff-scoped CI anti-drift gates and consolidated AST/wiring step."""

from __future__ import annotations

import subprocess
from pathlib import Path

import yaml

from scripts import anti_app_overfit_gate, no_cul_gate

REPO_ROOT = Path(__file__).resolve().parent.parent
CI_YML_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _git(repo: Path, *args: str) -> None:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}"


def _init_temp_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "fractalpus" / "ghost_hands").mkdir(parents=True)
    (repo / "fractalpus" / "ghost_hands" / "clean.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo


def test_anti_app_overfit_changed_only_detects_seeded_violation(tmp_path: Path) -> None:
    repo = _init_temp_git_repo(tmp_path)
    # Seed a violation in a new changed file
    bad_file = repo / "fractalpus" / "ghost_hands" / "bad.py"
    bad_file.write_text('TARGET = "blender"\n', encoding="utf-8")
    _git(repo, "add", ".")

    # --changed-only --base-ref HEAD must fail with exit code 1
    rc = anti_app_overfit_gate.main(
        ["--repo-root", str(repo), "--changed-only", "--base-ref", "HEAD"]
    )
    assert rc == 1

    # Full-repo default mode must also fail with exit code 1
    rc_full = anti_app_overfit_gate.main(["--repo-root", str(repo)])
    assert rc_full == 1


def test_anti_app_overfit_changed_only_passes_when_clean(tmp_path: Path) -> None:
    repo = _init_temp_git_repo(tmp_path)
    clean_file = repo / "fractalpus" / "ghost_hands" / "extra.py"
    clean_file.write_text("ANSWER = 42\n", encoding="utf-8")

    rc = anti_app_overfit_gate.main(
        ["--repo-root", str(repo), "--changed-only", "--base-ref", "HEAD"]
    )
    assert rc == 0


def test_no_cul_gate_changed_only_detects_seeded_violation(tmp_path: Path) -> None:
    repo = _init_temp_git_repo(tmp_path)
    bad_file = repo / "fractalpus" / "legacy.py"
    bad_file.write_text("LEGACY_TOKEN = 'FRACTALPUS_CUL'\n", encoding="utf-8")
    _git(repo, "add", ".")

    # --changed-only --base-ref HEAD must fail with exit code 1
    rc = no_cul_gate.main(
        ["--repo-root", str(repo), "--changed-only", "--base-ref", "HEAD"]
    )
    assert rc == 1

    # Full-repo default mode must also fail with exit code 1
    rc_full = no_cul_gate.main(["--repo-root", str(repo)])
    assert rc_full == 1


def test_no_cul_gate_changed_only_passes_when_clean(tmp_path: Path) -> None:
    repo = _init_temp_git_repo(tmp_path)
    clean_file = repo / "fractalpus" / "fresh.py"
    clean_file.write_text("NAME = 'clean'\n", encoding="utf-8")

    rc = no_cul_gate.main(
        ["--repo-root", str(repo), "--changed-only", "--base-ref", "HEAD"]
    )
    assert rc == 0


def test_ci_yml_is_valid_and_retains_all_gates() -> None:
    raw = CI_YML_PATH.read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw)
    assert isinstance(parsed, dict)
    assert "jobs" in parsed and "fast-gate" in parsed["jobs"]

    steps = parsed["jobs"]["fast-gate"]["steps"]
    assert isinstance(steps, list) and len(steps) > 0

    all_runs = "\n".join(str(step.get("run", "")) for step in steps)

    # PR diff-scoped anti-drift flags present, full-repo default retained for non-PR
    assert "anti_app_overfit_gate.py --changed-only --base-ref" in all_runs
    assert "no_cul_gate.py --changed-only --base-ref" in all_runs
    assert "python -B scripts/anti_app_overfit_gate.py\n" in all_runs or (
        "python -B scripts/anti_app_overfit_gate.py" in all_runs
    )

    # Consolidated AST & Wiring step retains all 3 gates
    assert "anti_theater_guard.main(" in all_runs
    assert "check_organ_wiring.main(" in all_runs
    assert "organ_activation_audit.main(" in all_runs
