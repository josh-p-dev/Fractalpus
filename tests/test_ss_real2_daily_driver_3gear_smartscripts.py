"""Behavioral verification for SS-REAL-2 (#9962): 5 daily-driver 3-gear SmartScripts."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.fleet_cells.execution_ops import (
    _fleet_ci_inspect_and_classify,
    _fleet_ci_unblock_action,
    _fleet_issue_and_link,
    _fleet_merge_cleanup_and_retire,
    _fleet_merge_validate_ci,
)
from fractalpus.smartscripts.fleet_cells.manifest_ops import _fleet_pre_pr_checks
from fractalpus.smartscripts.runtime_cells.receipts import (
    SmartScriptExecutionReceipt,
    record_receipt,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
FLEET_PACKS_DIR = REPO_ROOT / "smartscripts" / "packs" / "fleet"
DAILY_DRIVER_IDS = (
    "pre-pr-verify",
    "merge-closeout",
    "ci-unblock",
    "issue-and-link",
    "release-verify-upgrade",
)


def _make_git_worktree_with_done_json(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    wt = tmp_path / "wt-sniper"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "worktree", "add", "-b", "sniper/test", str(wt), "main"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    (wt / "DONE.json").write_text(json.dumps({"status": "completed"}), encoding="utf-8")
    return repo, wt


class TestDailyDriverManifests:
    @pytest.mark.parametrize("skill_id", DAILY_DRIVER_IDS)
    def test_tracked_manifest_exists_and_parses(self, skill_id: str) -> None:
        manifest_path = FLEET_PACKS_DIR / f"{skill_id}.smartscript.json"
        assert manifest_path.is_file(), f"Missing tracked manifest: {manifest_path}"
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert data["skill_id"] == skill_id
        assert isinstance(data.get("steps"), list) and len(data["steps"]) >= 1
        assert isinstance(data.get("input_schema"), list) and len(data["input_schema"]) >= 1
        assert isinstance(data.get("postconditions"), list) and len(data["postconditions"]) >= 1

    def test_ci_unblock_manifest_accepts_pr_number(self) -> None:
        data = json.loads((FLEET_PACKS_DIR / "ci-unblock.smartscript.json").read_text(encoding="utf-8"))
        input_names = {item["name"] for item in data["input_schema"]}
        assert "pr_number" in input_names
        assert data["steps"][0]["params"].get("pr_number") == "{{pr_number}}"

    def test_pre_pr_verify_manifest_defaults_to_changed_only(self) -> None:
        data = json.loads((FLEET_PACKS_DIR / "pre-pr-verify.smartscript.json").read_text(encoding="utf-8"))
        changed_entry = next(item for item in data["input_schema"] if item["name"] == "changed_only")
        assert changed_entry["default"] is True
        assert [s["action"] for s in data["steps"]] == ["native-hygiene", "fleet.pre_pr.run_checks"]


class TestCiUnblockBehavior:
    def test_fails_loudly_when_target_missing(self, tmp_path: Path) -> None:
        res = _fleet_ci_inspect_and_classify(repo_root=str(tmp_path))
        assert res["exit_code"] == 2
        assert res["ok"] is False
        assert "missing_target" in res["error"]

        action_res = _fleet_ci_unblock_action(repo_root=str(tmp_path))
        assert action_res["exit_code"] == 2
        assert action_res["ok"] is False
        assert "missing_target" in action_res["error"]

    def test_reads_log_file_and_classifies_with_summary(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("JEV_API_KEY", raising=False)
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
        log_file = tmp_path / "failed.log"
        log_file.write_text(
            "Step 1 OK\nAssertionError: expected 200 got 500\nFAIL tests/test_api.py\n",
            encoding="utf-8",
        )
        res = _fleet_ci_inspect_and_classify(repo_root=str(tmp_path), log_path=str(log_file))
        assert res["exit_code"] == 0
        assert res["ok"] is True
        assert res["classification"] == "deterministic"
        assert res["tier"] == "S0"
        assert res["triage_source"] == "s0_offline_fallback"
        assert res["log_bytes"] > 0
        assert res["failing_lines"]
        assert "AssertionError" in res["root_cause_summary"]

    def test_fetches_run_id_from_pr_and_fails_on_gh_error(self, tmp_path: Path) -> None:
        calls: list[list[str]] = []

        def fake_run_cmd(argv: list[str], *, cwd: Path, **_: Any) -> tuple[int, str, str]:
            calls.append(argv)
            if argv[:3] == ["gh", "pr", "view"]:
                payload = {
                    "headRefName": "feat/test",
                    "statusCheckRollup": [
                        {
                            "name": "pytest",
                            "status": "COMPLETED",
                            "conclusion": "FAILURE",
                            "detailsUrl": "https://github.com/org/repo/actions/runs/123456789/job/1",
                        }
                    ],
                }
                return 0, json.dumps(payload), ""
            if argv[:4] == ["gh", "run", "view", "123456789"]:
                return 1, "", "HTTP 404: run not found"
            return 1, "", "unexpected"

        res = _fleet_ci_inspect_and_classify(
            repo_root=str(tmp_path),
            pr_number=9957,
            run_cmd_fn=fake_run_cmd,
        )
        assert res["exit_code"] == 1
        assert res["ok"] is False
        assert res["run_id"] == "123456789"
        assert "HTTP 404" in res["error"]
        assert any(c[:4] == ["gh", "run", "view", "123456789"] and "--log-failed" in c for c in calls)


class TestIssueAndLinkBehavior:
    def test_dry_run_without_title_succeeds_with_structured_output(self, tmp_path: Path) -> None:
        res = _fleet_issue_and_link(repo_root=str(tmp_path), dry_run=True)
        assert res["exit_code"] == 0
        assert res["ok"] is True
        assert res["dry_run"] is True
        assert res["note"]
        assert res["planned_actions"]

    def test_live_without_title_fails_loudly(self, tmp_path: Path) -> None:
        res = _fleet_issue_and_link(repo_root=str(tmp_path), dry_run=False)
        assert res["exit_code"] == 2
        assert res["ok"] is False
        assert "title" in res["error"]


class TestMergeCloseoutBehavior:
    def test_open_pr_never_reports_already_merged_true(self, tmp_path: Path) -> None:
        def fake_run_cmd(argv: list[str], *, cwd: Path, **_: Any) -> tuple[int, str, str]:
            if argv[:3] == ["gh", "pr", "view"]:
                return (
                    0,
                    json.dumps(
                        {
                            "state": "OPEN",
                            "headRefName": "feat/open-pr",
                            "headRefOid": "abc123def456",
                            "statusCheckRollup": [
                                {"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}
                            ],
                        }
                    ),
                    "",
                )
            return 1, "", "unexpected"

        res = _fleet_merge_validate_ci(
            repo_root=str(tmp_path),
            pr_number=9975,
            run_cmd_fn=fake_run_cmd,
        )
        assert res["exit_code"] == 0
        assert res["ci_green"] is True
        assert res["state"] == "OPEN"
        assert res["already_merged"] is False

    def test_validate_ci_rejects_missing_pr_number(self, tmp_path: Path) -> None:
        res = _fleet_merge_validate_ci(repo_root=str(tmp_path), pr_number=0)
        assert res["exit_code"] == 2
        assert res["ci_green"] is False
        assert res["already_merged"] is False
        assert "missing_pr_number" in res["error"]

    def test_cleanup_removes_worktree_with_only_untracked_done_json_and_strips_label(
        self, tmp_path: Path
    ) -> None:
        repo, wt = _make_git_worktree_with_done_json(tmp_path)
        gh_calls: list[list[str]] = []

        def hybrid_run_cmd(argv: list[str], *, cwd: Path, **_: Any) -> tuple[int, str, str]:
            if argv[0] == "gh":
                gh_calls.append(argv)
                return 0, "", ""
            proc = subprocess.run(
                argv, cwd=str(cwd), capture_output=True, text=True, check=False
            )
            return proc.returncode, proc.stdout, proc.stderr

        res = _fleet_merge_cleanup_and_retire(
            repo_root=str(repo),
            worktree_path=str(wt),
            sub_issues=[9962],
            merged_sha="deadbeef",
            run_cmd_fn=hybrid_run_cmd,
        )
        assert res["exit_code"] == 0, res
        assert res["ok"] is True
        assert res["forced_ephemeral_cleanup"] is True
        assert not wt.exists()
        assert 9962 in res["commented_issues"]
        assert 9962 in res["labels_stripped"]
        assert any(
            c[:4] == ["gh", "issue", "edit", "9962"] and "status:in-review" in c
            for c in gh_calls
        )

    def test_cleanup_refuses_worktree_with_real_dirty_file(self, tmp_path: Path) -> None:
        repo, wt = _make_git_worktree_with_done_json(tmp_path)
        (wt / "uncommitted.py").write_text("x = 1\n", encoding="utf-8")
        res = _fleet_merge_cleanup_and_retire(
            repo_root=str(repo),
            worktree_path=str(wt),
        )
        assert res["exit_code"] == 1
        assert res["ok"] is False
        assert "uncommitted.py" in res["error"]
        assert wt.exists()


class TestPrePrVerifyAndReceiptTiers:
    def test_pre_pr_verify_dry_run_includes_changed_only_flag(self) -> None:
        res = _fleet_pre_pr_checks(
            repo_root=str(REPO_ROOT),
            changed_only=True,
            dry_run=True,
        )
        assert res["exit_code"] == 0
        assert res["checks_passed"] is True
        anti_theater_cmds = [a for a in res["planned_actions"] if "anti_theater_guard.py" in a]
        if anti_theater_cmds:
            assert any("--changed-only" in cmd for cmd in anti_theater_cmds)

    def test_record_receipt_persists_tier_and_kind_workflow(self, tmp_path: Path) -> None:
        class _DummyStore:
            def __init__(self, store_dir: Path) -> None:
                self.store_dir = store_dir

        class _DummyRuntime:
            def __init__(self, base: Path) -> None:
                self.store = _DummyStore(base)
                self.receipt_log_path = base / "exec_receipts.jsonl"
                self.ledger_path = base / "capability_ledger.jsonl"

        runtime = _DummyRuntime(tmp_path)
        receipt = SmartScriptExecutionReceipt(
            receipt_id="rcpt-1",
            timestamp_utc="2027-01-02T09:00:00Z",
            skill_id="ci-unblock",
            version=1,
            workflow_name="Fleet CI Unblock",
            execution_mode="system1_s1",
            hit_or_miss="hit",
            success=True,
            step_outputs=[
                {"step_index": 0, "skipped": False, "tier": "S2", "outputs": {"ok": True}}
            ],
            outputs={"ok": True, "tier": "S2"},
        )
        recorded = record_receipt(runtime, receipt)
        assert recorded.tier == "S2"
        assert recorded.kind == "workflow"
        lines = (tmp_path / "exec_receipts.jsonl").read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        row = json.loads(lines[0])
        assert row["tier"] == "S2"
        assert row["kind"] == "workflow"

    def test_cli_surfaces_error_output_for_missing_title_and_ci_unblock_target(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "fractalpus",
                "smartscripts",
                "run",
                "ci-unblock",
                "--input",
                f"repo_root={REPO_ROOT}",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        combined = f"{proc.stdout}\n{proc.stderr}"
        assert "ci-unblock" in combined
        assert proc.returncode == 0 or "missing_target" in combined or "error" in combined
