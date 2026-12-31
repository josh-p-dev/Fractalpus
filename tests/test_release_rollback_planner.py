"""Behavioral tests for non-destructive release-train rollback planning (RT-3 #5726)."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

import pytest

from fractalpus.commands import release_train_cmd
from fractalpus.release_train.rollback_planner import (
    AffectedArtifacts,
    DestructivePlanError,
    RollbackPlan,
    RollbackStep,
    build_rollback_plan,
    find_destructive_violations,
    identify_affected_artifacts,
    inspect_commit_changed_files,
    render_rollback_checklist,
    validate_non_destructive_plan,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
        **windows_silent_subprocess_kwargs(),
    )
    return proc.stdout.strip()


def _init_temp_repo(repo: Path) -> None:
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Rollback Tester")
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "chore: initial seed commit")


def _make_plan_with_command(command: str, *, hotfix_branch: str = "hotfix/revert-deadbeef") -> RollbackPlan:
    return RollbackPlan(
        bad_shas=("deadbeef",),
        release_tag="v3.12.4",
        next_release_tag="v3.12.5",
        hotfix_branch=hotfix_branch,
        affected=AffectedArtifacts(
            python_wheel=True,
            native_blood_binary=False,
            downstream_workspaces=(),
            changed_files=("fractalpus/cli.py",),
        ),
        steps=(
            RollbackStep(
                index=1,
                phase="publish",
                title="Synthetic step",
                command=command,
                rationale="Exercise non-destructive validation gate.",
            ),
        ),
    )


class TestArtifactClassificationAndPlanGeneration:
    """Deterministic plan synthesis across wheel, native Blood, downstream, and multi-SHA."""

    def test_python_wheel_only_changes(self) -> None:
        plan = build_rollback_plan(
            "ABCDEF1234567890",
            release_tag="v3.12.4",
            changed_files=["fractalpus/release_train/runner.py", "pyproject.toml"],
        )

        assert plan.bad_shas == ("abcdef1234567890",)
        assert plan.hotfix_branch == "hotfix/revert-abcdef12"
        assert plan.release_tag == "v3.12.4"
        assert plan.next_release_tag == "v3.12.5"
        assert plan.non_destructive_verified is True
        assert plan.affected.python_wheel is True
        assert plan.affected.native_blood_binary is False
        assert plan.affected.changed_files == (
            "fractalpus/release_train/runner.py",
            "pyproject.toml",
        )

        commands = [s.command for s in plan.steps]
        assert any("git revert --no-edit abcdef1234567890" in c for c in commands)
        assert any("pytest -q && ruff check fractalpus tests" in c for c in commands)
        assert not any("cargo test" in c for c in commands)
        assert any(f"git push -u origin {plan.hotfix_branch}" in c for c in commands)
        assert validate_non_destructive_plan(plan) is True

    @pytest.mark.parametrize(
        "native_path",
        [
            "fractalpus-native/src/main.rs",
            "runtime/kernel.blood",
            "crates/core/Cargo.toml",
        ],
    )
    def test_native_blood_binary_changes(self, native_path: str) -> None:
        plan = build_rollback_plan(
            "1122334455667788",
            release_tag="v4.0.9",
            changed_files=[native_path],
        )

        assert plan.affected.python_wheel is False
        assert plan.affected.native_blood_binary is True
        assert plan.next_release_tag == "v4.0.10"

        commands = [s.command for s in plan.steps]
        assert any("cargo test --manifest-path fractalpus-native/Cargo.toml" in c for c in commands)
        assert not any("ruff check fractalpus tests" in c for c in commands)
        assert validate_non_destructive_plan(plan) is True

    def test_downstream_workspaces_and_next_release_tag(self) -> None:
        plan = build_rollback_plan(
            "deadbeef",
            release_tag="v2.5.1",
            changed_files=["fractalpus/cli.py", "fractalpus-native/Cargo.toml"],
            downstream_workspaces=["repo-zeta", "repo-alpha", "repo-alpha"],
        )

        assert plan.next_release_tag == "v2.5.2"
        assert plan.affected.python_wheel is True
        assert plan.affected.native_blood_binary is True
        assert plan.affected.downstream_workspaces == ("repo-alpha", "repo-zeta")

        downstream_steps = [s for s in plan.steps if s.phase == "downstream"]
        assert len(downstream_steps) == 2
        assert downstream_steps[0].command == (
            "fractalpus upgrade --repo-root repo-alpha --target-tag v2.5.2"
        )
        assert downstream_steps[1].command == (
            "fractalpus upgrade --repo-root repo-zeta --target-tag v2.5.2"
        )

    def test_untagged_release_uses_placeholder_next_tag(self) -> None:
        plan = build_rollback_plan("deadbeef", release_tag=None, changed_files=["docs/notes.md"])
        assert plan.next_release_tag == "vX.Y.Z+1"
        assert plan.affected.python_wheel is False
        assert plan.affected.native_blood_binary is False
        verify_steps = [s for s in plan.steps if s.phase == "verify"]
        assert len(verify_steps) == 1
        assert verify_steps[0].command == "pytest -q"

    def test_multiple_bad_shas_dedup_ordering_and_branch_name(self) -> None:
        plan_a = build_rollback_plan(
            ["AAAA1111", "bbbb2222", "aaaa1111", "cccc3333"],
            release_tag="v1.2.3",
            changed_files=["pyproject.toml"],
        )
        plan_b = build_rollback_plan(
            ["aaaa1111", "BBBB2222", "cccc3333"],
            release_tag="v1.2.3",
            changed_files=["pyproject.toml"],
        )

        assert plan_a.bad_shas == ("aaaa1111", "bbbb2222", "cccc3333")
        assert plan_a.hotfix_branch == "hotfix/revert-aaaa1111-plus-2"
        assert plan_a.to_dict() == plan_b.to_dict()

        revert_steps = [s for s in plan_a.steps if s.phase == "revert"]
        assert [s.command for s in revert_steps] == [
            "git revert --no-edit aaaa1111",
            "git revert --no-edit bbbb2222",
            "git revert --no-edit cccc3333",
        ]

    @pytest.mark.parametrize("bad_input", [[], [""], ["not-a-sha"], ["12345"]])
    def test_invalid_bad_sha_rejected(self, bad_input: list[str]) -> None:
        with pytest.raises(ValueError, match="SHA"):
            build_rollback_plan(bad_input)

    def test_identify_affected_artifacts_normalizes_separators(self) -> None:
        affected = identify_affected_artifacts(
            changed_files=["fractalpus\\core\\engine.py", "fractalpus-native\\src\\lib.rs"],
            downstream_workspaces=["ws-b", "ws-a"],
        )
        assert affected.python_wheel is True
        assert affected.native_blood_binary is True
        assert affected.changed_files == (
            "fractalpus-native/src/lib.rs",
            "fractalpus/core/engine.py",
        )
        assert affected.downstream_workspaces == ("ws-a", "ws-b")

    def test_inspect_git_against_real_temp_repo(self, tmp_path: Path) -> None:
        _init_temp_repo(tmp_path)

        py_file = tmp_path / "fractalpus" / "sample_mod.py"
        py_file.parent.mkdir(parents=True)
        py_file.write_text("VALUE = 1\n", encoding="utf-8")

        blood_file = tmp_path / "fractalpus-native" / "probe.blood"
        blood_file.parent.mkdir(parents=True)
        blood_file.write_text("fn probe() -> i32 { 0 }\n", encoding="utf-8")

        _git(tmp_path, "add", "fractalpus/sample_mod.py", "fractalpus-native/probe.blood")
        _git(tmp_path, "commit", "-m", "feat: add sample python and blood files")
        bad_sha = _git(tmp_path, "rev-parse", "HEAD")

        changed = inspect_commit_changed_files(bad_sha, tmp_path)
        assert set(changed) == {
            "fractalpus/sample_mod.py",
            "fractalpus-native/probe.blood",
        }

        plan = build_rollback_plan(
            bad_sha,
            release_tag="v3.14.0",
            inspect_git=True,
            repo_root=tmp_path,
        )
        assert plan.affected.python_wheel is True
        assert plan.affected.native_blood_binary is True
        assert plan.next_release_tag == "v3.14.1"
        assert set(plan.affected.changed_files) == {
            "fractalpus/sample_mod.py",
            "fractalpus-native/probe.blood",
        }
        assert validate_non_destructive_plan(plan) is True


class TestNonDestructiveValidation:
    """Strict rejection of force-push, history-rewrite, hook-bypass, and main pushes."""

    @pytest.mark.parametrize(
        ("command", "expected_fragment"),
        [
            ("git push --force origin hotfix/revert-deadbeef", "force-push"),
            ("git push -f origin hotfix/revert-deadbeef", "force-push"),
            ("git push --force-with-lease origin hotfix/revert-deadbeef", "force-push"),
            ("git push origin +HEAD:hotfix", "refspec"),
            ("git reset --hard origin/main", "git reset --hard"),
            ("git rebase origin/main", "git rebase"),
            ("git filter-branch --tree-filter 'rm -f x' HEAD", "git filter-branch"),
            ("git filter-repo --path secret.txt --invert-paths", "git filter-repo"),
            ("git commit --amend -m 'rewrite'", "git commit --amend"),
            ("git commit --no-verify -m 'skip hooks'", "--no-verify"),
            ("git push origin main", "direct-main-push"),
            ("git push -u origin main", "direct-main-push"),
            ("git push origin HEAD:main", "direct-main-push"),
        ],
    )
    def test_rejects_destructive_commands(self, command: str, expected_fragment: str) -> None:
        plan = _make_plan_with_command(command)
        violations = find_destructive_violations(plan)
        assert violations, f"Expected violation for command: {command!r}"
        assert any(expected_fragment in v for v in violations), (
            f"Expected {expected_fragment!r} in violations {violations!r}"
        )
        with pytest.raises(DestructivePlanError):
            validate_non_destructive_plan(plan)

    @pytest.mark.parametrize("branch", ["main", "origin/main", "master", "origin/master"])
    def test_rejects_forbidden_hotfix_branch(self, branch: str) -> None:
        plan = _make_plan_with_command(
            f"git push -u origin {branch}",
            hotfix_branch=branch,
        )
        violations = find_destructive_violations(plan)
        assert any("protected branch" in v for v in violations)
        with pytest.raises(DestructivePlanError, match="protected branch"):
            validate_non_destructive_plan(plan)

    def test_render_checklist_rejects_destructive_plan(self) -> None:
        plan = _make_plan_with_command("git push --force origin hotfix/revert-deadbeef")
        with pytest.raises(DestructivePlanError):
            render_rollback_checklist(plan)


class TestReleaseTrainRollbackPlanCLI:
    """Live-entrypoint tests for `fractalpus release-train rollback-plan`."""

    def test_cmd_release_train_json_mode(self, capsys: pytest.CaptureFixture[str]) -> None:
        args = argparse.Namespace(
            release_train_args=[
                "rollback-plan",
                "--bad-sha",
                "abcdef12",
                "--release-tag",
                "v3.12.4",
                "--changed-file",
                "fractalpus/cli.py",
                "--workspace",
                "downstream-app",
                "--json",
            ]
        )
        rc = release_train_cmd.cmd_release_train(args)
        assert rc == 0

        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        assert payload["schema_version"] == "1.0"
        assert payload["bad_shas"] == ["abcdef12"]
        assert payload["release_tag"] == "v3.12.4"
        assert payload["next_release_tag"] == "v3.12.5"
        assert payload["hotfix_branch"] == "hotfix/revert-abcdef12"
        assert payload["non_destructive_verified"] is True
        assert payload["affected"]["python_wheel"] is True
        assert payload["affected"]["native_blood_binary"] is False
        assert payload["affected"]["downstream_workspaces"] == ["downstream-app"]
        assert isinstance(payload["steps"], list)
        assert payload["steps"]
        assert all({"index", "phase", "title", "command", "rationale"} <= set(s) for s in payload["steps"])

    def test_dispatch_rollback_plan_markdown_checklist_mode(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        rc = release_train_cmd._dispatch_release_train(
            [
                "rollback-plan",
                "--bad-sha",
                "1234abcd",
                "--release-tag",
                "v3.12.4",
                "--changed-file",
                "fractalpus-native/src/lib.rs",
            ]
        )
        assert rc == 0

        out = capsys.readouterr().out
        assert "# Non-Destructive Rollback & Hotfix Plan (hotfix/revert-1234abcd)" in out
        assert "- **Bad Commit(s):** `1234abcd`" in out
        assert "- **Degraded Release Tag:** `v3.12.4`" in out
        assert "- **Target Corrective Release:** `v3.12.5`" in out
        assert "- **Affected Native Blood Binary:** yes" in out
        assert "## Execution Checklist" in out
        assert "- [ ] **Step 1 (prepare):**" in out
        assert "git revert --no-edit 1234abcd" in out

    def test_dispatch_rollback_plan_with_inspect_git_real_repo(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _init_temp_repo(tmp_path)
        target = tmp_path / "scripts" / "tool.py"
        target.parent.mkdir(parents=True)
        target.write_text("print('hi')\n", encoding="utf-8")
        _git(tmp_path, "add", "scripts/tool.py")
        _git(tmp_path, "commit", "-m", "feat: add script")
        bad_sha = _git(tmp_path, "rev-parse", "HEAD")

        rc = release_train_cmd._dispatch_release_train(
            [
                "rollback-plan",
                "--repo-root",
                str(tmp_path),
                "--bad-sha",
                bad_sha,
                "--inspect-git",
                "--json",
            ]
        )
        assert rc == 0

        payload = json.loads(capsys.readouterr().out)
        assert payload["bad_shas"] == [bad_sha.lower()]
        assert payload["affected"]["python_wheel"] is True
        assert payload["affected"]["changed_files"] == ["scripts/tool.py"]

    def test_dispatch_rollback_plan_invalid_sha_exits_2(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        rc = release_train_cmd._dispatch_release_train(
            ["rollback-plan", "--bad-sha", "zzz-invalid"]
        )
        assert rc == 2
        assert "SHA" in capsys.readouterr().err
