"""Tests for Lane D2 (#6034) hook guard precision fixes."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from hooks.guards._paths import (
    _is_allowed_l0_plan_artifact,
    _is_l0_restricted_plan_non_md,
)
from hooks.guards.l2_delegation import (
    _is_allowed_coordinator_runtime_artifact,
    _is_in_antigravity_brain_scratch,
    _is_target_in_declared_sniper_files,
)
from hooks.guards.schedule_guard import _is_bus_child_wait_schedule


def _make_linked_worktree(tmp_path: Path) -> tuple[Path, Path]:
    """Create a minimal verified primary repo and linked git worktree."""
    primary = tmp_path / "primary"
    primary_git = primary / ".git"
    wt_admin = primary_git / "worktrees" / "lane-wt"
    wt_admin.mkdir(parents=True)

    linked = tmp_path / "linked-wt"
    linked.mkdir(parents=True)
    linked_git = linked / ".git"
    linked_git.write_text(f"gitdir: {wt_admin}\n", encoding="utf-8")
    (wt_admin / "commondir").write_text("../..\n", encoding="utf-8")
    (wt_admin / "gitdir").write_text(f"{linked_git}\n", encoding="utf-8")
    return primary, linked


class TestL0OpsPlanManifests:
    @pytest.mark.parametrize("ext", [".md", ".json", ".yaml", ".yml"])
    def test_l0_allows_manifest_extensions_in_ops_plans(self, tmp_path: Path, ext: str) -> None:
        ws = tmp_path / "repo"
        (ws / ".ops" / "plans").mkdir(parents=True)
        target = str(ws / ".ops" / "plans" / f"launch_manifest{ext}")
        assert _is_allowed_l0_plan_artifact(target, ws, level="L0") is True
        assert _is_l0_restricted_plan_non_md(target, ws) is False

    @pytest.mark.parametrize("ext", [".py", ".sh", ".ps1", ".txt"])
    def test_l0_blocks_disallowed_extensions_in_ops_plans(self, tmp_path: Path, ext: str) -> None:
        ws = tmp_path / "repo"
        (ws / ".ops" / "plans").mkdir(parents=True)
        target = str(ws / ".ops" / "plans" / f"script{ext}")
        assert _is_allowed_l0_plan_artifact(target, ws, level="L0") is False
        assert _is_l0_restricted_plan_non_md(target, ws) is True

    def test_non_l0_rejected_by_l0_plan_helper(self, tmp_path: Path) -> None:
        ws = tmp_path / "repo"
        (ws / ".ops" / "plans").mkdir(parents=True)
        target = str(ws / ".ops" / "plans" / "launch_manifest.json")
        assert _is_allowed_l0_plan_artifact(target, ws, level="L1") is False
        assert _is_allowed_l0_plan_artifact(target, ws, level="L2") is False

    def test_brain_non_md_remains_restricted(self, tmp_path: Path) -> None:
        ws = tmp_path / "repo"
        ws.mkdir(parents=True)
        brain_json = (
            tmp_path / ".gemini" / "antigravity" / "brain" / "cid-123" / "manifest.json"
        )
        assert _is_allowed_l0_plan_artifact(str(brain_json), ws, level="L0") is False
        assert _is_l0_restricted_plan_non_md(str(brain_json), ws) is True

        brain_md = tmp_path / ".gemini" / "antigravity" / "brain" / "cid-123" / "plan.md"
        assert _is_allowed_l0_plan_artifact(str(brain_md), ws, level="L0") is True
        assert _is_l0_restricted_plan_non_md(str(brain_md), ws) is False


class TestAntigravityBrainScratch:
    def test_allows_l1_l2_scratch_md_case_insensitive(self, tmp_path: Path) -> None:
        brain_root = tmp_path / ".gemini" / "antigravity" / "brain"
        ws = tmp_path / "repo"
        ws.mkdir(parents=True)
        scratch_report = brain_root / "abc-123" / "Scratch" / "findings.md"
        with patch(
            "hooks.guards.l2_delegation._resolve_antigravity_brain_root",
            return_value=brain_root.resolve(strict=False),
        ):
            assert _is_in_antigravity_brain_scratch(scratch_report, ws) is True
            assert (
                _is_allowed_coordinator_runtime_artifact(
                    str(scratch_report), ws, [], level="L1"
                )
                is True
            )
            assert (
                _is_allowed_coordinator_runtime_artifact(
                    str(scratch_report), ws, [], level="L2"
                )
                is True
            )
            assert (
                _is_allowed_coordinator_runtime_artifact(
                    str(scratch_report), ws, [], level="L0"
                )
                is False
            )

    def test_rejects_ws_inside_brain_root(self, tmp_path: Path) -> None:
        brain_root = tmp_path / ".gemini" / "antigravity" / "brain"
        ws = brain_root / "abc-123"
        scratch_report = ws / "scratch" / "findings.md"
        with patch(
            "hooks.guards.l2_delegation._resolve_antigravity_brain_root",
            return_value=brain_root.resolve(strict=False),
        ):
            assert _is_in_antigravity_brain_scratch(scratch_report, ws) is False


class TestScheduleOneshotWatchdog:
    def test_allows_oneshot_any_ge_180(self) -> None:
        args = {"DurationSeconds": 180, "TimerCondition": "any", "Prompt": "check in"}
        assert _is_bus_child_wait_schedule("schedule", args, {}) is False

    def test_allows_oneshot_any_case_insensitive_gt_180(self) -> None:
        args = {"duration_seconds": 300, "timer_condition": "ANY", "Prompt": "wakeup"}
        assert _is_bus_child_wait_schedule("schedule", args, {}) is False

    @pytest.mark.parametrize(
        "args",
        [
            {},
            {"DurationSeconds": 179, "TimerCondition": "any", "Prompt": "too short"},
            {"DurationSeconds": 60, "TimerCondition": "any", "Prompt": "polling"},
            {"DurationSeconds": 300, "Prompt": "missing condition"},
            {"DurationSeconds": 300, "TimerCondition": "never", "Prompt": "wrong condition"},
            {"DurationSeconds": 300, "TimerCondition": "sender-id", "Prompt": "wrong condition"},
            {
                "DurationSeconds": 300,
                "TimerCondition": "any",
                "IsDaemon": True,
                "Prompt": "daemon timer",
            },
            {
                "DurationSeconds": 300,
                "TimerCondition": "any",
                "CronExpression": "*/10 * * * *",
                "Prompt": "timer with cron",
            },
            {"CronExpression": "*/1 * * * *", "IsDaemon": True, "Prompt": "heartbeat"},
            {"CronExpression": "*/10 * * * *", "IsDaemon": True, "Prompt": "poll child status"},
        ],
    )
    def test_blocks_unsafe_schedules(self, args: dict[str, object]) -> None:
        assert _is_bus_child_wait_schedule("schedule", args, {}) is True


class TestLinkedWorktreeSniperFiles:
    def test_resolves_sniper_files_relative_to_primary_or_linked_root(
        self, tmp_path: Path
    ) -> None:
        primary, linked = _make_linked_worktree(tmp_path)
        target_in_linked = linked / "hooks" / "guards" / "_paths.py"
        target_in_linked.parent.mkdir(parents=True)
        target_in_linked.write_text("# test\n", encoding="utf-8")

        assert (
            _is_target_in_declared_sniper_files(
                str(target_in_linked),
                ["hooks/guards/_paths.py"],
                primary,
                payload={"cwd": str(linked)},
            )
            is True
        )
        assert (
            _is_target_in_declared_sniper_files(
                str(target_in_linked),
                [str(primary / "hooks" / "guards" / "_paths.py")],
                primary,
                payload={"cwd": str(linked)},
            )
            is True
        )
        assert (
            _is_target_in_declared_sniper_files(
                str(target_in_linked),
                [str(linked / "hooks" / "guards" / "_paths.py")],
                primary,
                payload={"cwd": str(linked)},
            )
            is True
        )
        assert (
            _is_target_in_declared_sniper_files(
                str(linked / "hooks" / "guards" / "other.py"),
                ["hooks/guards/_paths.py"],
                primary,
                payload={"cwd": str(linked)},
            )
            is False
        )
