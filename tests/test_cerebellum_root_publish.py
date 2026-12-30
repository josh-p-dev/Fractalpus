"""Tests for cerebellum auto-compilation and publishing to primary git root store."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.smartscripts.cerebellum_cells.compiler.auto_compiler import (
    CerebellumAutoCompiler,
    _resolve_primary_repo_root,
    auto_compile_and_publish_to_primary_root,
)
from fractalpus.smartscripts.runtime_cells.store import SmartScriptStore


def _git(cwd: Path, *args: str) -> None:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr or proc.stdout}"
        )


@pytest.fixture()
def git_repo_with_worktrees(tmp_path: Path) -> tuple[Path, Path, Path]:
    primary = tmp_path / "primary_repo"
    wt1 = tmp_path / "ext_wt1"
    wt2 = tmp_path / "ext_wt2"
    primary.mkdir()

    _git(primary, "init", "-b", "main")
    _git(primary, "config", "user.email", "test@example.com")
    _git(primary, "config", "user.name", "Test User")
    (primary / "README.md").write_text("seed\n", encoding="utf-8")
    _git(primary, "add", "README.md")
    _git(primary, "commit", "-m", "initial")

    _git(primary, "worktree", "add", "-b", "lane-a", str(wt1), "main")
    _git(primary, "worktree", "add", "-b", "lane-b", str(wt2), "main")
    return primary, wt1, wt2


def _ok_two_step_sequence() -> list[list[str]]:
    return [
        [sys.executable, "-c", "import sys; sys.stdout.write('step-one')"],
        [sys.executable, "-c", "import sys; sys.stdout.write('step-two')"],
    ]


def test_below_min_occurrences_does_not_publish(
    git_repo_with_worktrees: tuple[Path, Path, Path],
) -> None:
    primary, wt1, _wt2 = git_repo_with_worktrees
    skill_id = "cb-test-below-threshold"
    seq = _ok_two_step_sequence()

    result = auto_compile_and_publish_to_primary_root(
        sequences=[
            {"lane": "lane-a", "commands": seq},
            {"lane": "lane-b", "commands": seq},
        ],
        repo_root=wt1,
        min_occurrences=3,
        skill_id=skill_id,
    )

    assert result["published"] is False
    assert result["reason"] == "below_min_occurrences"
    assert result["occurrences"] == 2
    assert result["min_occurrences"] == 3
    assert result["broadcast_emitted"] is False
    assert not (primary / ".ops" / "smartscripts" / skill_id).exists()
    assert not (wt1 / ".ops" / "smartscripts" / skill_id).exists()
    assert not (primary / ".ops" / "bus" / "broadcasts.jsonl").exists()


def test_three_occurrences_publish_to_primary_root_and_broadcast(
    git_repo_with_worktrees: tuple[Path, Path, Path],
) -> None:
    primary, wt1, wt2 = git_repo_with_worktrees
    assert _resolve_primary_repo_root(wt1) == primary.resolve()
    assert _resolve_primary_repo_root(wt2) == primary.resolve()

    skill_id = "cb-test-root-publish"
    seq = _ok_two_step_sequence()

    compiler = CerebellumAutoCompiler()
    result = compiler.mine_and_publish_to_primary_root(
        sequences=[
            {"lane": "lane-a", "commands": seq},
            {"lane": "lane-b", "commands": seq},
            {"lane": "lane-a", "commands": seq},
        ],
        repo_root=wt1,
        min_occurrences=3,
        skill_id=skill_id,
        run_shadow_verify=True,
    )

    assert result["published"] is True, result
    assert result["occurrences"] == 3
    assert result["primary_repo_root"] == str(primary.resolve())
    assert result["broadcast_emitted"] is True
    assert result["shadow_verify"] is not None
    assert result["shadow_verify"]["verified"] is True, result["shadow_verify"]

    primary_skill_dir = primary / ".ops" / "smartscripts" / skill_id
    assert primary_skill_dir.is_dir()
    assert (primary_skill_dir / "v1.manifest.json").is_file()
    assert (primary_skill_dir / "v1_script.py").is_file()
    assert (primary_skill_dir / "active.json").is_file()
    assert (primary / ".ops" / "smartscripts" / "capability_index.json").is_file()

    # Must NOT be trapped inside worktree 1's local .ops/smartscripts.
    assert not (wt1 / ".ops" / "smartscripts" / skill_id).exists()

    # Verify broadcast JSONL event.
    broadcast_file = primary / ".ops" / "bus" / "broadcasts.jsonl"
    assert broadcast_file.is_file()
    events = [json.loads(line) for line in broadcast_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(events) == 1
    ev = events[0]
    assert ev["event"] == "cerebellum.smartscript_published"
    assert ev["skill_id"] == skill_id
    assert ev["occurrences"] == 3
    assert ev["version"] == 1
    assert ev["primary_repo_root"] == str(primary.resolve())

    # Verify capability_index.json includes the skill.
    index = json.loads((primary / ".ops" / "smartscripts" / "capability_index.json").read_text(encoding="utf-8"))
    assert any(s.get("skill_id") == skill_id for s in index.get("skills", []))

    # Verify discoverability from the second external worktree via resolved primary root store.
    wt2_primary_store = SmartScriptStore(_resolve_primary_repo_root(wt2) / ".ops" / "smartscripts", include_builtin=False)
    manifest, manifest_path, script_path = wt2_primary_store.load_manifest(skill_id)
    assert manifest.skill_id == skill_id
    assert manifest_path.is_file()
    assert script_path.is_file()
    ok, reason = manifest.verify_integrity(script_path)
    assert ok is True, reason


def test_failing_shadow_verify_does_not_activate_or_broadcast(
    git_repo_with_worktrees: tuple[Path, Path, Path],
) -> None:
    primary, wt1, _wt2 = git_repo_with_worktrees
    skill_id = "cb-test-shadow-fail"
    failing_seq = [
        [sys.executable, "-c", "import sys; sys.stdout.write('ok-step')"],
        [sys.executable, "-c", "import sys; sys.stderr.write('boom'); sys.exit(1)"],
    ]

    result = auto_compile_and_publish_to_primary_root(
        sequences=[
            {"lane": "lane-a", "commands": failing_seq},
            {"lane": "lane-b", "commands": failing_seq},
            {"lane": "lane-c", "commands": failing_seq},
        ],
        repo_root=wt1,
        min_occurrences=3,
        skill_id=skill_id,
        run_shadow_verify=True,
    )

    assert result["published"] is False
    assert result["reason"] == "shadow_verify_failed"
    assert result["active_path"] is None
    assert result["broadcast_emitted"] is False
    assert result["shadow_verify"] is not None
    assert result["shadow_verify"]["verified"] is False

    primary_skill_dir = primary / ".ops" / "smartscripts" / skill_id
    assert not (primary_skill_dir / "active.json").exists()
    assert not (primary / ".ops" / "bus" / "broadcasts.jsonl").exists()
