"""Behavioral tests for SmartScript Degradation Auto-Healer & CLI wiring."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

from fractalpus.commands import discover_commands
from fractalpus.commands.smartscript_heal_cmd import (
    COMMAND_SPEC,
    cmd_smartscript_heal,
    register_parser,
)
from fractalpus.smartscripts.deopt_auto_healer import (
    CAUSE_DIRTY_DONE_JSON,
    CAUSE_UNKNOWN_UNSAFE,
    auto_heal_smartscript,
)


def _init_git_repo(repo_dir: Path) -> None:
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
    (repo_dir / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )


def _seed_degraded_skill(store_dir: Path, skill_id: str = "merge-closeout") -> Path:
    skill_dir = store_dir / skill_id
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "health.json").write_text(
        json.dumps(
            {
                "skill_id": skill_id,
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
                "skill_id": skill_id,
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


def test_auto_heal_post_commit_deopt_dirty_done_json_via_cli(tmp_path: Path, capsys) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    done_file = repo / "DONE.json"
    done_file.write_text('{"ok": true}\n', encoding="utf-8")

    store_dir = tmp_path / "store"
    skill_dir = _seed_degraded_skill(store_dir, "merge-closeout")

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    register_parser(sub)
    args = parser.parse_args(
        [
            "smartscript-heal",
            "--store-dir",
            str(store_dir),
            "--worktree",
            str(repo),
            "--json",
        ]
    )
    rc = cmd_smartscript_heal(args)
    assert rc == 0
    assert not done_file.exists()

    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["count"] == 1
    outcome = out["outcomes"][0]
    assert outcome["status"] == "healed"
    assert outcome["healed"] is True
    assert outcome["promoted"] is True
    assert outcome["diagnosis"]["cause_class"] == CAUSE_DIRTY_DONE_JSON

    health = json.loads((skill_dir / "health.json").read_text(encoding="utf-8"))
    active = json.loads((skill_dir / "active.json").read_text(encoding="utf-8"))
    assert health["health_state"] == "healthy"
    assert health["degraded"] is False
    assert health["cost_tokens"] == 0
    assert active["skill_status"] == "active"
    assert (skill_dir / "exec_receipts.jsonl").is_file()


def test_failed_shadow_verify_rejected_fail_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "DONE.json").write_text('{"ok": true}\n', encoding="utf-8")

    store_dir = tmp_path / "store"
    skill_dir = _seed_degraded_skill(store_dir, "merge-closeout")

    def _failing_shadow(_skill_id: str, _wt: Path) -> tuple[bool, dict]:
        return False, {"error": "shadow assertion failed"}

    outcome = auto_heal_smartscript(
        "merge-closeout",
        store_dir=store_dir,
        worktree=repo,
        shadow_checker=_failing_shadow,
    )
    assert outcome.healed is False
    assert outcome.promoted is False
    assert outcome.status == "rejected_shadow_failed"

    health = json.loads((skill_dir / "health.json").read_text(encoding="utf-8"))
    assert health["health_state"] == "degraded"
    assert health["degraded"] is True


def test_unsafe_dirty_tracked_file_rejected_fail_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    readme = repo / "README.md"
    readme.write_text("modified tracked content\n", encoding="utf-8")

    store_dir = tmp_path / "store"
    skill_dir = _seed_degraded_skill(store_dir, "merge-closeout")

    outcome = auto_heal_smartscript(
        "merge-closeout",
        store_dir=store_dir,
        worktree=repo,
    )
    assert outcome.healed is False
    assert outcome.promoted is False
    assert outcome.status == "rejected_unsafe"
    assert outcome.diagnosis.cause_class == CAUSE_UNKNOWN_UNSAFE
    assert readme.read_text(encoding="utf-8") == "modified tracked content\n"

    health = json.loads((skill_dir / "health.json").read_text(encoding="utf-8"))
    assert health["health_state"] == "degraded"


def test_command_spec_discovered_by_registry() -> None:
    registry = discover_commands()
    assert "smartscript-heal" in registry
    assert registry["smartscript-heal"].name == COMMAND_SPEC.name
    assert registry["smartscript-heal"].group == "smartscripts"
