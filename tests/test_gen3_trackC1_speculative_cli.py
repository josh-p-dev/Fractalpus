"""Behavioral tests for ``fractalpus speculative`` cellular CLI command."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.commands import CommandSpec, discover_commands, get_command_spec
from fractalpus.speculative.lesson_harvester import harvest_loser_lessons
from fractalpus.speculative.tournament_judge import (
    TournamentReceiptV1,
    sign_receipt_hmac,
    verify_receipt_hmac,
)
from fractalpus.speculative.worktree_race import verify_zero_leaked_worktrees

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    return subprocess.run(
        [sys.executable, "-m", "fractalpus", *args],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _init_temp_git_repo(repo_dir: Path) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )
    (repo_dir / "README.md").write_text("# temp repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "initial commit"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )
    return repo_dir


def test_speculative_command_auto_discovery_and_help() -> None:
    registry = discover_commands(reload=True)
    assert "speculative" in registry

    spec = get_command_spec("speculative")
    assert isinstance(spec, CommandSpec)
    assert spec.name == "speculative"
    assert spec.group == "speculative"
    assert spec.register_parser is not None
    assert spec.handler is not None

    help_root = _run_cli("speculative", "--help")
    assert help_root.returncode == 0, help_root.stderr
    assert "status" in help_root.stdout
    assert "race" in help_root.stdout

    help_race = _run_cli("speculative", "race", "--help")
    assert help_race.returncode == 0, help_race.stderr
    assert "--task" in help_race.stdout
    assert "--candidates" in help_race.stdout
    assert "--dry-run" in help_race.stdout


def test_status_empty_non_git_dir(tmp_path: Path) -> None:
    non_git = tmp_path / "plain_dir"
    non_git.mkdir()
    state_dir = tmp_path / "state"

    proc = _run_cli(
        "speculative",
        "status",
        "--json",
        "--repo-root",
        str(non_git),
        "--state-dir",
        str(state_dir),
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)

    assert isinstance(payload["jev_configured"], bool)
    assert "free_ram_mb" in payload["system_pressure"]
    assert payload["worktrees"]["clean"] is True
    assert payload["worktrees"]["skipped"] is True
    assert payload["worktrees"]["reason"] == "not_a_git_repo"
    assert payload["lessons"]["count"] == 0
    assert payload["lessons"]["recent"] == []
    assert payload["receipts"]["count"] == 0
    assert payload["receipts"]["recent"] == []


def test_status_seeded_git_repo_lessons_and_signed_receipt(tmp_path: Path) -> None:
    repo_dir = _init_temp_git_repo(tmp_path / "repo")
    state_dir = tmp_path / "state"
    lessons_path = state_dir / "lessons.jsonl"
    receipts_dir = state_dir / "receipts"
    receipts_dir.mkdir(parents=True, exist_ok=True)

    harvest_loser_lessons(
        {"arm_id": "arm-1", "insertions": 2, "deletions": 0, "net_loc_delta": 2},
        [
            {
                "arm_id": "arm-2",
                "model_family": "gemini",
                "status": "completed",
                "insertions": 10,
                "deletions": 2,
                "net_loc_delta": 8,
                "files_changed": ["module.py"],
            }
        ],
        output_path=lessons_path,
        tournament_id="tour-seeded-01",
    )

    receipt = TournamentReceiptV1(
        tournament_id="tour-seeded-01",
        timestamp_utc="2026-12-28T00:00:00+00:00",
        winner_arm_id="arm-1",
    )
    receipt.hmac_sha256 = sign_receipt_hmac(receipt.to_dict())
    (receipts_dir / "tour-seeded-01.json").write_text(
        json.dumps(receipt.to_dict(), indent=2),
        encoding="utf-8",
    )

    proc = _run_cli(
        "speculative",
        "status",
        "--json",
        "--repo-root",
        str(repo_dir),
        "--state-dir",
        str(state_dir),
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)

    assert payload["worktrees"]["clean"] is True
    assert not payload["worktrees"].get("skipped")
    assert payload["lessons"]["count"] == 1
    assert len(payload["lessons"]["recent"]) == 1
    assert payload["lessons"]["recent"][0]["tournament_id"] == "tour-seeded-01"
    assert payload["receipts"]["count"] == 1
    assert payload["receipts"]["recent"][0]["tournament_id"] == "tour-seeded-01"
    assert payload["receipts"]["recent"][0]["winner_arm_id"] == "arm-1"
    assert payload["receipts"]["recent"][0]["hmac_valid"] is True


def test_race_dry_run_honors_candidates_and_loads_lessons(tmp_path: Path) -> None:
    repo_dir = _init_temp_git_repo(tmp_path / "repo")
    state_dir = tmp_path / "state"
    lessons_path = state_dir / "lessons.jsonl"

    harvest_loser_lessons(
        {"arm_id": "arm-1", "insertions": 1, "deletions": 0, "net_loc_delta": 1},
        [
            {
                "arm_id": "arm-2",
                "model_family": "codex",
                "status": "error",
                "error": "sample error for dry-run",
                "files_changed": ["a.py"],
            }
        ],
        output_path=lessons_path,
        tournament_id="tour-prior-01",
    )

    proc = _run_cli(
        "speculative",
        "race",
        "--task",
        "Compare two minimal refactor strategies",
        "--candidates",
        "2",
        "--dry-run",
        "--json",
        "--repo-root",
        str(repo_dir),
        "--state-dir",
        str(state_dir),
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)

    assert payload["mode"] == "dry_run"
    assert payload["plan"]["schema_version"] == "speculation_plan.v1"
    assert payload["plan"]["k"] == 2
    assert len(payload["plan"]["diverse_arms"]) == 2
    assert "explicit override: --candidates 2" in payload["plan"]["rationale"]
    assert len(payload["recent_lessons"]) == 1
    assert payload["recent_lessons"][0]["tournament_id"] == "tour-prior-01"
    assert payload["worktree_config"]["candidates"] == 2
    assert verify_zero_leaked_worktrees(repo_dir)["clean"] is True
    assert not (state_dir / "receipts").exists()


def test_race_live_executes_arm_command_signs_receipt_and_harvests_lessons(tmp_path: Path) -> None:
    repo_dir = _init_temp_git_repo(tmp_path / "repo")
    state_dir = tmp_path / "state"
    wt_base = tmp_path / "wt-base"

    arm_script = tmp_path / "arm_worker.py"
    arm_script.write_text(
        (
            "import os\n"
            "from pathlib import Path\n"
            "arm_id = os.environ['FRACTALPUS_SPEC_ARM_ID']\n"
            "if arm_id == 'arm-1':\n"
            "    Path('solution.txt').write_text('minimal\\n', encoding='utf-8')\n"
            "else:\n"
            "    lines = '\\n'.join(f'line {i}' for i in range(40)) + '\\n'\n"
            "    Path('solution.txt').write_text(lines, encoding='utf-8')\n"
        ),
        encoding="utf-8",
    )
    arm_cmd = f'"{sys.executable}" "{arm_script}"'

    proc = _run_cli(
        "speculative",
        "race",
        "--task",
        "Write solution.txt cleanly",
        "--candidates",
        "2",
        "--no-pytest",
        "--no-ruff",
        "--no-adversarial-judge",
        "--arm-command",
        arm_cmd,
        "--worktree-base",
        str(wt_base),
        "--repo-root",
        str(repo_dir),
        "--state-dir",
        str(state_dir),
        "--json",
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    payload = json.loads(proc.stdout)

    assert payload["mode"] == "live"
    assert payload["hmac_valid"] is True
    assert payload["worktree_leak_check"]["clean"] is True
    assert payload["receipt"]["winner_arm_id"] == "arm-1"

    receipt_path = Path(payload["receipt_path"])
    assert receipt_path.is_file()
    persisted = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert verify_receipt_hmac(persisted) is True
    assert persisted["tournament_id"] == payload["receipt"]["tournament_id"]

    lessons_path = Path(payload["lessons_path"])
    assert lessons_path.is_file()
    lesson_lines = [
        json.loads(line)
        for line in lessons_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lesson_lines) == 1
    assert lesson_lines[0]["winner_arm_id"] == "arm-1"
    assert lesson_lines[0]["loser_arm_id"] == "arm-2"
    assert lesson_lines[0]["schema_version"] == "speculative_lesson.v1"

    assert verify_zero_leaked_worktrees(repo_dir)["clean"] is True


@pytest.mark.parametrize(
    ("extra_args", "expected_code"),
    [
        (["--task", "   "], 2),
        (["--task", "valid task", "--candidates", "99"], 2),
    ],
)
def test_race_rejects_invalid_args(tmp_path: Path, extra_args: list[str], expected_code: int) -> None:
    proc = _run_cli(
        "speculative",
        "race",
        *extra_args,
        "--dry-run",
        "--state-dir",
        str(tmp_path / "state"),
    )
    assert proc.returncode == expected_code
    assert proc.stderr.strip()


def test_race_live_non_git_repo_fails_with_exit_2(tmp_path: Path) -> None:
    non_git = tmp_path / "not_a_repo"
    non_git.mkdir()

    proc = _run_cli(
        "speculative",
        "race",
        "--task",
        "Run in non-git dir",
        "--candidates",
        "1",
        "--repo-root",
        str(non_git),
        "--state-dir",
        str(tmp_path / "state"),
        "--json",
    )
    assert proc.returncode == 2
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert "git" in payload["error"].lower()
