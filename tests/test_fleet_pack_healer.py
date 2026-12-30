"""End-to-end behavioral tests for the fleet SmartScript pack healer & CLI."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

import pytest

from fractalpus.commands.fleet_pack_heal_cmd import (
    COMMAND_SPEC,
    cmd_fleet_pack_heal,
    register_parser,
)
from fractalpus.smartscripts.fleet_pack_healer import (
    FLEET_HEAL_RECEIPTS_FILENAME,
    PROVENANCE_SYNTHETIC,
    heal_fleet_smartscripts,
    run_autopilot_smartscript_heal_tick,
    sanitize_worktree_for_merge_closeout,
    verify_merge_closeout_post_commit,
)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo_with_worktree(tmp_path: Path) -> tuple[Path, Path]:
    """Create a real git repository and a linked git worktree."""
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _git(repo_root, "init")
    _git(repo_root, "config", "user.email", "test@example.com")
    _git(repo_root, "config", "user.name", "Test User")

    (repo_root / "README.md").write_text("# Fleet Healer Test\n", encoding="utf-8")
    (repo_root / "src.py").write_text(
        "def greet() -> str:\n    return 'hello'\n", encoding="utf-8"
    )
    _git(repo_root, "add", "README.md", "src.py")
    _git(repo_root, "commit", "-m", "initial commit")

    worktree = tmp_path / "wt-merge-closeout"
    _git(repo_root, "worktree", "add", "-b", "feat/test-wt", str(worktree))
    return repo_root, worktree


def _plant_degraded_merge_closeout(repo_root: Path) -> Path:
    """Plant a degraded .ops/smartscripts/merge-closeout/{health,active}.json pair."""
    skill_dir = repo_root / ".ops" / "smartscripts" / "merge-closeout"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "health.json").write_text(
        json.dumps(
            {
                "skill_id": "merge-closeout",
                "health_state": "degraded",
                "degraded": True,
                "consecutive_failures": 3,
                "deopt_code": "POST_COMMIT_DEOPT",
                "last_error": "clean worktree assertion failed: untracked DONE.json",
            }
        ),
        encoding="utf-8",
    )
    (skill_dir / "active.json").write_text(
        json.dumps(
            {
                "skill_id": "merge-closeout",
                "health_state": "degraded",
                "skill_status": "degraded",
                "status": "degraded",
                "degraded": True,
                "deopt_code": "POST_COMMIT_DEOPT",
            }
        ),
        encoding="utf-8",
    )
    return skill_dir


def test_merge_closeout_post_commit_deopt_healed_from_untracked_done_json(
    tmp_path: Path,
) -> None:
    repo_root, worktree = _init_repo_with_worktree(tmp_path)
    done_file = worktree / "DONE.json"
    done_file.write_text('{"status": "done", "lane": "test"}\n', encoding="utf-8")
    skill_dir = _plant_degraded_merge_closeout(repo_root)

    report = heal_fleet_smartscripts(
        repo_root,
        worktrees=[worktree],
        provenance=PROVENANCE_SYNTHETIC,
    )

    assert report.degraded_before == ["merge-closeout"]
    assert report.healed == ["merge-closeout"]
    assert report.degraded_after == []
    assert not done_file.exists()

    post_verify = verify_merge_closeout_post_commit(worktree)
    assert post_verify.ok is True
    assert post_verify.clean_worktree is True

    health = json.loads((skill_dir / "health.json").read_text(encoding="utf-8"))
    active = json.loads((skill_dir / "active.json").read_text(encoding="utf-8"))
    assert health["health_state"] == "healthy"
    assert health.get("degraded") is False
    assert active["skill_status"] == "active"

    receipt_file = repo_root / ".ops" / "smartscripts" / FLEET_HEAL_RECEIPTS_FILENAME
    assert receipt_file.exists()
    receipts = [
        json.loads(line)
        for line in receipt_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(receipts) >= 1
    assert receipts[-1]["provenance"] == "synthetic_test"


def test_fail_closed_refusal_on_dirty_tracked_file(tmp_path: Path) -> None:
    repo_root, worktree = _init_repo_with_worktree(tmp_path)
    modified_content = "def greet() -> str:\n    return 'uncommitted local edit'\n"
    tracked_file = worktree / "src.py"
    tracked_file.write_text(modified_content, encoding="utf-8")
    (worktree / "DONE.json").write_text('{"status": "done"}\n', encoding="utf-8")
    _plant_degraded_merge_closeout(repo_root)

    report = heal_fleet_smartscripts(repo_root, worktrees=[worktree])
    sanitize = sanitize_worktree_for_merge_closeout(worktree)

    assert report.refused == ["merge-closeout"]
    assert report.healed == []
    assert report.degraded_after == ["merge-closeout"]
    assert sanitize.refused is True
    assert sanitize.clean is False
    assert "src.py" in sanitize.tracked_dirty
    assert tracked_file.exists()
    assert tracked_file.read_text(encoding="utf-8") == modified_content


def test_autopilot_heal_tick_fast_noop_and_real_recovery(tmp_path: Path) -> None:
    repo_root, worktree = _init_repo_with_worktree(tmp_path)

    noop = run_autopilot_smartscript_heal_tick(repo_root)
    assert noop["ok"] is True
    assert noop["skipped_fast_path"] is True
    assert noop["degraded_before"] == []
    assert noop["degraded_after"] == []
    assert noop["duration_ms"] < 500

    (worktree / "DONE.json").write_text('{"status": "done"}\n', encoding="utf-8")
    _plant_degraded_merge_closeout(repo_root)

    recovered = run_autopilot_smartscript_heal_tick(
        repo_root,
        worktrees=[worktree],
        provenance=PROVENANCE_SYNTHETIC,
    )
    assert recovered["ok"] is True
    assert recovered["healed"] == ["merge-closeout"]
    assert recovered["degraded_after"] == []

    second_noop = run_autopilot_smartscript_heal_tick(repo_root)
    assert second_noop["ok"] is True
    assert second_noop["skipped_fast_path"] is True


def test_cli_fleet_heal_json_and_verify_zero_degraded(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert COMMAND_SPEC.name == "fleet-heal"
    assert "smartscripts-heal" in COMMAND_SPEC.aliases

    repo_root, worktree = _init_repo_with_worktree(tmp_path)
    (worktree / "src.py").write_text("# dirty tracked file\n", encoding="utf-8")
    _plant_degraded_merge_closeout(repo_root)

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="cmd")
    register_parser(subparsers)
    args = parser.parse_args(
        [
            "fleet-heal",
            "--repo",
            str(repo_root),
            "--worktree",
            str(worktree),
            "--json",
            "--verify-zero-degraded",
        ]
    )

    rc_dirty = cmd_fleet_pack_heal(args)
    assert rc_dirty == 1
    dirty_payload = json.loads(capsys.readouterr().out)
    assert dirty_payload["degraded_after"] == ["merge-closeout"]

    # Clean up the tracked edit and re-run to verify healing and exit code 0.
    _git(worktree, "checkout", "--", "src.py")
    (worktree / "DONE.json").write_text('{"status": "done"}\n', encoding="utf-8")

    rc_clean = cmd_fleet_pack_heal(args)
    assert rc_clean == 0
    clean_payload = json.loads(capsys.readouterr().out)
    assert clean_payload["degraded_after"] == []


def test_fleet_heal_discovered_and_dispatched_via_commands_registry(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify fleet-heal is auto-discovered and executable via fractalpus.commands."""
    from fractalpus.commands import discover_commands

    commands = discover_commands()
    assert "fleet-heal" in commands

    spec = commands["fleet-heal"]
    assert spec.name == "fleet-heal"
    assert "smartscripts-heal" in spec.aliases
    assert spec.register_parser is not None

    repo_root, worktree = _init_repo_with_worktree(tmp_path)
    done_file = worktree / "DONE.json"
    done_file.write_text('{"status": "done"}\n', encoding="utf-8")
    _plant_degraded_merge_closeout(repo_root)

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="cmd")
    spec.register_parser(subparsers)
    args = parser.parse_args(
        [
            "fleet-heal",
            "--repo",
            str(repo_root),
            "--worktree",
            str(worktree),
            "--json",
            "--verify-zero-degraded",
        ]
    )

    rc = args.func(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["healed"] == ["merge-closeout"]
    assert payload["degraded_after"] == []
    assert not done_file.exists()
