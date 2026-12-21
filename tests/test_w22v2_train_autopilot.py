"""Offline tests for fractalpus.train_autopilot and scripts/merge_train.py."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus.train_autopilot import (
    AutopilotEngine,
    CommandResult,
    HeartbeatStallMonitor,
    build_speculative_stack,
    diagnose_failed_pr,
)


def _make_pr(
    number: int,
    *,
    head_sha: str | None = None,
    head_ref: str | None = None,
    mergeable: str = "MERGEABLE",
    checks: list[dict] | None = None,
    files: list[str] | None = None,
    body: str = "borax: PASS",
) -> dict:
    sha = head_sha if head_sha is not None else f"a1b2c3d4{number:04d}"
    ref = head_ref or f"feat/pr-{number}"
    rollup = (
        checks
        if checks is not None
        else [{"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}]
    )
    file_entries = [{"path": f} for f in (files if files is not None else [f"mod_{number}.py"])]
    return {
        "number": number,
        "headRefOid": sha,
        "headRefName": ref,
        "mergeable": mergeable,
        "statusCheckRollup": rollup,
        "files": file_entries,
        "body": body,
    }


class TestAutopilotEngine:
    def test_stale_ci_guard_blocks_merge(self) -> None:
        prs = [_make_pr(101, head_sha="actual_sha")]
        merged_cmds: list[list[str]] = []

        def mock_gh(cmd: list[str], _cwd: str | None) -> CommandResult:
            if cmd[:3] == ["gh", "pr", "list"]:
                return CommandResult(0, json.dumps(prs), "")
            if cmd[:3] == ["gh", "pr", "merge"]:
                merged_cmds.append(cmd)
                return CommandResult(0, "merged", "")
            return CommandResult(1, "", f"unexpected: {cmd}")

        engine = AutopilotEngine(
            expected_shas={101: "expected_sha"},
            dry_run=False,
            gh_runner=mock_gh,
        )
        events = engine.run(once=True)
        assert len(events) == 1
        assert events[0]["event"] == "PR_BLOCKED"
        assert events[0]["pr"] == 101
        assert any("stale_sha" in r for r in events[0]["reasons"])
        assert merged_cmds == []

    @pytest.mark.parametrize(
        ("checks", "expected_reason"),
        [
            ([{"name": "ci", "status": "IN_PROGRESS", "conclusion": ""}], "check_failed:ci:status=IN_PROGRESS"),
            ([{"name": "ci", "status": "COMPLETED", "conclusion": "FAILURE"}], "check_failed:ci:conclusion=FAILURE"),
            ([], "missing_checks"),
        ],
    )
    def test_pending_failing_missing_checks_block_merge(
        self, checks: list[dict], expected_reason: str
    ) -> None:
        prs = [_make_pr(102, checks=checks)]

        def mock_gh(cmd: list[str], _cwd: str | None) -> CommandResult:
            if cmd[:3] == ["gh", "pr", "list"]:
                return CommandResult(0, json.dumps(prs), "")
            return CommandResult(1, "", f"unexpected: {cmd}")

        engine = AutopilotEngine(require_checks=True, dry_run=False, gh_runner=mock_gh)
        events = engine.run(once=True)
        assert len(events) == 1
        assert events[0]["event"] == "PR_BLOCKED"
        assert expected_reason in events[0]["reasons"]

    def test_disjoint_file_overlap_blocks_both_prs(self) -> None:
        prs = [
            _make_pr(201, files=["shared.py", "a.py"]),
            _make_pr(202, files=["shared.py", "b.py"]),
            _make_pr(203, files=["c.py"]),
        ]

        def mock_gh(cmd: list[str], _cwd: str | None) -> CommandResult:
            if cmd[:3] == ["gh", "pr", "list"]:
                return CommandResult(0, json.dumps(prs), "")
            return CommandResult(1, "", f"unexpected: {cmd}")

        engine = AutopilotEngine(dry_run=True, gh_runner=mock_gh)
        events = engine.run(once=True)
        by_pr = {e["pr"]: e for e in events}
        assert by_pr[201]["event"] == "PR_BLOCKED"
        assert "file_overlap:202" in by_pr[201]["reasons"]
        assert by_pr[202]["event"] == "PR_BLOCKED"
        assert "file_overlap:201" in by_pr[202]["reasons"]
        assert by_pr[203]["event"] == "PR_READY_DRY_RUN"

    def test_dry_run_vs_execute_mode_and_events(self) -> None:
        prs = [_make_pr(301, head_sha="deadbeef")]
        merged_cmds: list[list[str]] = []
        sink_events: list[dict] = []

        def mock_gh(cmd: list[str], _cwd: str | None) -> CommandResult:
            if cmd[:3] == ["gh", "pr", "list"]:
                return CommandResult(0, json.dumps(prs), "")
            if cmd[:3] == ["gh", "pr", "merge"]:
                merged_cmds.append(cmd)
                return CommandResult(0, "merged", "")
            return CommandResult(1, "", f"unexpected: {cmd}")

        dry_engine = AutopilotEngine(
            dry_run=True,
            gh_runner=mock_gh,
            event_sink=sink_events.append,
        )
        dry_events = dry_engine.run(once=True)
        assert len(dry_events) == 1
        assert dry_events[0]["event"] == "PR_READY_DRY_RUN"
        assert merged_cmds == []
        assert len(sink_events) == 1

        exec_engine = AutopilotEngine(
            dry_run=False,
            gh_runner=mock_gh,
            event_sink=sink_events.append,
        )
        exec_events = exec_engine.run(once=True)
        assert len(exec_events) == 1
        assert exec_events[0]["event"] == "PR_MERGED"
        assert exec_events[0]["pr"] == 301
        assert exec_events[0]["head_sha"] == "deadbeef"
        assert merged_cmds == [
            [
                "gh",
                "pr",
                "merge",
                "301",
                "--squash",
                "--delete-branch",
                "--match-head-commit",
                "deadbeef",
            ]
        ]
        assert len(sink_events) == 2

    def test_overlap_guard_fails_closed_on_missing_or_empty_files(self) -> None:
        pr_missing = _make_pr(401)
        del pr_missing["files"]
        pr_none = _make_pr(402)
        pr_none["files"] = None
        pr_empty = _make_pr(403, files=[])

        def mock_gh(cmd: list[str], _cwd: str | None) -> CommandResult:
            if cmd[:3] == ["gh", "pr", "list"]:
                return CommandResult(0, json.dumps([pr_missing, pr_none, pr_empty]), "")
            return CommandResult(1, "", f"unexpected: {cmd}")

        engine = AutopilotEngine(dry_run=True, gh_runner=mock_gh)
        events = engine.run(once=True)
        by_pr = {e["pr"]: e for e in events}
        assert by_pr[401]["event"] == "PR_BLOCKED"
        assert "MISSING_FILE_EVIDENCE" in by_pr[401]["reasons"]
        assert by_pr[402]["event"] == "PR_BLOCKED"
        assert "MISSING_FILE_EVIDENCE" in by_pr[402]["reasons"]
        assert by_pr[403]["event"] == "PR_BLOCKED"
        assert "INCOMPLETE_FILE_EVIDENCE" in by_pr[403]["reasons"]

    @pytest.mark.parametrize("bad_sha", ["", "abc", "not_hex_sha_1234"])
    def test_invalid_head_sha_blocks_and_never_dispatches_empty_match(
        self, bad_sha: str
    ) -> None:
        prs = [_make_pr(404, head_sha=bad_sha)]
        merged_cmds: list[list[str]] = []

        def mock_gh(cmd: list[str], _cwd: str | None) -> CommandResult:
            if cmd[:3] == ["gh", "pr", "list"]:
                return CommandResult(0, json.dumps(prs), "")
            if cmd[:3] == ["gh", "pr", "merge"]:
                merged_cmds.append(cmd)
                return CommandResult(0, "merged", "")
            return CommandResult(1, "", f"unexpected: {cmd}")

        engine = AutopilotEngine(dry_run=False, gh_runner=mock_gh)
        events = engine.run(once=True)
        assert len(events) == 1
        assert events[0]["event"] == "PR_BLOCKED"
        assert any(
            r.startswith(("missing_head_sha", "invalid_head_sha"))
            for r in events[0]["reasons"]
        )
        assert merged_cmds == []

    def test_stops_after_one_merge_per_cycle_to_avoid_stale_snapshot(self) -> None:
        prs = [
            _make_pr(405, files=["a.py"]),
            _make_pr(406, files=["b.py"]),
        ]
        merged_prs: list[str] = []

        def mock_gh(cmd: list[str], _cwd: str | None) -> CommandResult:
            if cmd[:3] == ["gh", "pr", "list"]:
                return CommandResult(0, json.dumps(prs), "")
            if cmd[:3] == ["gh", "pr", "merge"]:
                merged_prs.append(cmd[3])
                return CommandResult(0, "merged", "")
            return CommandResult(1, "", f"unexpected: {cmd}")

        engine = AutopilotEngine(dry_run=False, gh_runner=mock_gh)
        events = engine.run(once=True)
        assert merged_prs == ["405"]
        assert [e["event"] for e in events] == ["PR_MERGED"]

    def test_receipt_provenance_requires_sha_bound_evidence(self) -> None:
        sha_ok = "deadbeef1234"
        pr_unpinned = _make_pr(501, head_sha=sha_ok, body="borax: PASS")
        pr_pinned_body = _make_pr(
            502, head_sha=sha_ok, body=f"borax: PASS sha={sha_ok}"
        )
        pr_check_run = _make_pr(
            503,
            head_sha=sha_ok,
            body="",
            checks=[
                {"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"name": "borax", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ],
        )

        def mock_gh(cmd: list[str], _cwd: str | None) -> CommandResult:
            if cmd[:3] == ["gh", "pr", "list"]:
                return CommandResult(
                    0, json.dumps([pr_unpinned, pr_pinned_body, pr_check_run]), ""
                )
            return CommandResult(1, "", f"unexpected: {cmd}")

        engine = AutopilotEngine(
            required_receipts=["borax"],
            dry_run=True,
            gh_runner=mock_gh,
        )
        events = engine.run(once=True)
        by_pr = {e["pr"]: e for e in events}
        assert by_pr[501]["event"] == "PR_BLOCKED"
        assert "missing_receipt:borax" in by_pr[501]["reasons"]
        assert by_pr[502]["event"] == "PR_READY_DRY_RUN"
        assert by_pr[503]["event"] == "PR_READY_DRY_RUN"


class TestDiagnoseFailedPR:
    def test_log_extraction_and_artifacts(self, tmp_path: Path) -> None:
        pr_view = {
            "number": 404,
            "headRefOid": "abc123",
            "headRefName": "feat/broken",
            "statusCheckRollup": [
                {
                    "name": "pytest",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://example.invalid/org/repo/actions/runs/555666/job/1",
                }
            ],
        }
        failed_log = "\n".join(
            [
                "FAILED tests/test_alpha.py::test_one - AssertionError: expected 1 == 2",
                "FAILED tests/test_beta.py::test_two - ValueError: bad input",
                '  File "fractalpus/core.py", line 42, in run',
                "AssertionError: expected 1 == 2",
            ]
        )

        def mock_gh(cmd: list[str], _cwd: str | None) -> CommandResult:
            if cmd[:3] == ["gh", "pr", "view"]:
                return CommandResult(0, json.dumps(pr_view), "")
            if cmd[:3] == ["gh", "run", "view"]:
                assert "555666" in cmd
                return CommandResult(0, failed_log, "")
            return CommandResult(1, "", f"unexpected: {cmd}")

        out_dir = tmp_path / "diag_out"
        diag = diagnose_failed_pr(404, output_dir=out_dir, gh_runner=mock_gh)

        assert diag["pr_number"] == 404
        assert diag["run_ids"] == ["555666"]
        assert diag["failed_nodeids"] == [
            "tests/test_alpha.py::test_one",
            "tests/test_beta.py::test_two",
        ]
        assert any("AssertionError" in line for line in diag["error_lines"])
        assert diag["affected_files"] == [
            "fractalpus/core.py",
            "tests/test_alpha.py",
            "tests/test_beta.py",
        ]

        diag_json = out_dir / "diagnosis.json"
        brief_md = out_dir / "sniper_brief.md"
        assert diag_json.exists()
        assert brief_md.exists()
        loaded = json.loads(diag_json.read_text(encoding="utf-8"))
        assert loaded["pr_number"] == 404
        brief_text = brief_md.read_text(encoding="utf-8")
        assert "Sniper Brief: PR #404" in brief_text
        assert "tests/test_alpha.py::test_one" in brief_text

    def test_diagnostic_containment_redacts_secrets_and_paths(self, tmp_path: Path) -> None:
        pr_view = {
            "number": 405,
            "headRefOid": "abc1234",
            "headRefName": "feat/leaky",
            "statusCheckRollup": [
                {
                    "name": "pytest",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://example.invalid/org/repo/actions/runs/777888/job/1",
                }
            ],
        }
        ghp_token = "ghp_" + "1234567890abcdef1234"
        win_user = "C:\\Us" + "ers\\alice"
        nix_home = "/ho" + "me/bob"
        leaky_log = "\n".join(
            [
                f"AssertionError: token {ghp_token} and sk-abcdef1234567890",
                "AssertionError: header Bearer supersecrettoken.123",
                f"AssertionError: {win_user}\\repo\\secret.txt D:\\Fractalpus\\key {nix_home}/.ssh/id_rsa",
            ]
        )

        def mock_gh(cmd: list[str], _cwd: str | None) -> CommandResult:
            if cmd[:3] == ["gh", "pr", "view"]:
                return CommandResult(0, json.dumps(pr_view), "")
            if cmd[:3] == ["gh", "run", "view"]:
                return CommandResult(0, leaky_log, "")
            return CommandResult(1, "", f"unexpected: {cmd}")

        out_dir = tmp_path / "diag_redact"
        diag = diagnose_failed_pr(405, output_dir=out_dir, gh_runner=mock_gh)

        joined_errors = "\n".join(diag["error_lines"])
        diag_json_text = (out_dir / "diagnosis.json").read_text(encoding="utf-8")
        brief_text = (out_dir / "sniper_brief.md").read_text(encoding="utf-8")

        for secret in (
            ghp_token,
            "sk-abcdef1234567890",
            "supersecrettoken.123",
            win_user,
            r"D:\Fractalpus",
            nix_home,
        ):
            assert secret not in joined_errors
            assert secret not in diag_json_text
            assert secret not in brief_text


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_temp_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test Bot")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "base.txt")
    _git(repo, "commit", "-m", "initial commit")
    return repo


class TestBuildSpeculativeStack:
    def test_success_creates_ref_and_cleans_worktree(self, tmp_path: Path) -> None:
        repo = _init_temp_repo(tmp_path)

        _git(repo, "checkout", "-b", "feat/a", "main")
        (repo / "a.txt").write_text("a\n", encoding="utf-8")
        _git(repo, "add", "a.txt")
        _git(repo, "commit", "-m", "add a")

        _git(repo, "checkout", "-b", "feat/b", "main")
        (repo / "b.txt").write_text("b\n", encoding="utf-8")
        _git(repo, "add", "b.txt")
        _git(repo, "commit", "-m", "add b")

        _git(repo, "checkout", "main")

        res = build_speculative_stack("main", ["feat/a", "feat/b"], repo_dir=repo)
        assert res["ok"] is True
        assert res["merged"] == ["feat/a", "feat/b"]
        assert res["target_ref"] == "refs/heads/speculative/next"

        ref_sha = _git(repo, "rev-parse", "refs/heads/speculative/next")
        assert ref_sha == res["head_sha"]

        worktree_list = _git(repo, "worktree", "list", "--porcelain")
        assert worktree_list.count("worktree ") == 1

    def test_cleanup_failure_returns_ok_false(self, tmp_path: Path) -> None:
        def mock_runner(cmd: list[str], _cwd: str | None) -> CommandResult:
            if cmd[:3] == ["git", "worktree", "add"]:
                return CommandResult(0, "", "")
            if cmd[:2] == ["git", "merge"]:
                return CommandResult(0, "", "")
            if cmd[:2] == ["git", "rev-parse"]:
                if "HEAD" in cmd:
                    return CommandResult(0, "a" * 40, "")
                return CommandResult(1, "", "not found")
            if cmd[:2] == ["git", "update-ref"]:
                return CommandResult(0, "", "")
            if cmd[:3] == ["git", "worktree", "remove"]:
                return CommandResult(1, "", "remove failed")
            if cmd[:3] == ["git", "worktree", "prune"]:
                return CommandResult(0, "", "")
            return CommandResult(0, "", "")

        res = build_speculative_stack(
            "main", ["feat/a"], repo_dir=tmp_path, runner=mock_runner
        )
        assert res["ok"] is False

    @pytest.mark.parametrize(
        "bad_ref",
        ["-leading-dash", "feat..bad", "feat space", "feat@{0}", "feat\x00null"],
    )
    def test_invalid_git_ref_rejected(self, tmp_path: Path, bad_ref: str) -> None:
        res = build_speculative_stack("main", [bad_ref], repo_dir=tmp_path)
        assert res["ok"] is False
        assert "error" in res

    def test_speculative_target_ref_restricted_and_cas_update_ref(
        self, tmp_path: Path
    ) -> None:
        bad = build_speculative_stack(
            "main", ["feat/a"], target_ref="refs/heads/main", repo_dir=tmp_path
        )
        assert bad["ok"] is False

        seen_cmds: list[list[str]] = []

        def mock_runner(cmd: list[str], _cwd: str | None) -> CommandResult:
            seen_cmds.append(cmd)
            if cmd[:2] == ["git", "rev-parse"] and "HEAD" in cmd:
                return CommandResult(0, "b" * 40, "")
            if cmd[:2] == ["git", "rev-parse"]:
                return CommandResult(1, "", "not found")
            return CommandResult(0, "", "")

        ok = build_speculative_stack(
            "main",
            ["feat/a"],
            target_ref="speculative/custom",
            repo_dir=tmp_path,
            runner=mock_runner,
        )
        assert ok["ok"] is True
        assert ok["target_ref"] == "refs/heads/speculative/custom"
        update_cmds = [c for c in seen_cmds if c[:2] == ["git", "update-ref"]]
        assert len(update_cmds) == 1
        assert update_cmds[0] == [
            "git",
            "update-ref",
            "refs/heads/speculative/custom",
            "b" * 40,
            "0" * 40,
        ]

    def test_default_runner_passes_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from fractalpus import train_autopilot

        captured: dict[str, object] = {}

        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            captured["timeout"] = kwargs.get("timeout")
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        monkeypatch.setattr(train_autopilot.subprocess, "run", fake_run)
        res = train_autopilot._default_runner(["git", "status"])
        assert res.returncode == 0
        assert captured["timeout"] == train_autopilot.DEFAULT_SUBPROCESS_TIMEOUT

    def test_conflict_fails_closed_and_cleans_up(self, tmp_path: Path) -> None:
        repo = _init_temp_repo(tmp_path)

        _git(repo, "checkout", "-b", "feat/one", "main")
        (repo / "base.txt").write_text("from one\n", encoding="utf-8")
        _git(repo, "add", "base.txt")
        _git(repo, "commit", "-m", "one")

        _git(repo, "checkout", "-b", "feat/two", "main")
        (repo / "base.txt").write_text("from two\n", encoding="utf-8")
        _git(repo, "add", "base.txt")
        _git(repo, "commit", "-m", "two")

        _git(repo, "checkout", "main")

        res = build_speculative_stack("main", ["feat/one", "feat/two"], repo_dir=repo)
        assert res["ok"] is False
        assert res["failed_branch"] == "feat/two"
        assert res["merged"] == ["feat/one"]

        verify_ref = subprocess.run(
            ["git", "show-ref", "--verify", "refs/heads/speculative/next"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
        )
        assert verify_ref.returncode != 0

        worktree_list = _git(repo, "worktree", "list", "--porcelain")
        assert worktree_list.count("worktree ") == 1

    def test_cleanup_failure_returns_ok_false(self, tmp_path: Path) -> None:
        def mock_runner(cmd: list[str], _cwd: str | None) -> CommandResult:
            if cmd[:3] == ["git", "worktree", "add"]:
                return CommandResult(0, "", "")
            if cmd[:2] == ["git", "merge"]:
                return CommandResult(0, "", "")
            if cmd[:2] == ["git", "rev-parse"]:
                if "HEAD" in cmd:
                    return CommandResult(0, "a" * 40, "")
                return CommandResult(1, "", "not found")
            if cmd[:2] == ["git", "update-ref"]:
                return CommandResult(0, "", "")
            if cmd[:3] == ["git", "worktree", "remove"]:
                return CommandResult(1, "", "remove failed")
            if cmd[:3] == ["git", "worktree", "prune"]:
                return CommandResult(0, "", "")
            return CommandResult(0, "", "")

        res = build_speculative_stack(
            "main", ["feat/a"], repo_dir=tmp_path, runner=mock_runner
        )
        assert res["ok"] is False

    @pytest.mark.parametrize(
        "bad_ref",
        ["-leading-dash", "feat..bad", "feat space", "feat@{0}", "feat\x00null"],
    )
    def test_invalid_git_ref_rejected(self, tmp_path: Path, bad_ref: str) -> None:
        res = build_speculative_stack("main", [bad_ref], repo_dir=tmp_path)
        assert res["ok"] is False
        assert "error" in res

    def test_speculative_target_ref_restricted_and_cas_update_ref(
        self, tmp_path: Path
    ) -> None:
        bad = build_speculative_stack(
            "main", ["feat/a"], target_ref="refs/heads/main", repo_dir=tmp_path
        )
        assert bad["ok"] is False

        seen_cmds: list[list[str]] = []

        def mock_runner(cmd: list[str], _cwd: str | None) -> CommandResult:
            seen_cmds.append(cmd)
            if cmd[:2] == ["git", "rev-parse"] and "HEAD" in cmd:
                return CommandResult(0, "b" * 40, "")
            if cmd[:2] == ["git", "rev-parse"]:
                return CommandResult(1, "", "not found")
            return CommandResult(0, "", "")

        ok = build_speculative_stack(
            "main",
            ["feat/a"],
            target_ref="speculative/custom",
            repo_dir=tmp_path,
            runner=mock_runner,
        )
        assert ok["ok"] is True
        assert ok["target_ref"] == "refs/heads/speculative/custom"
        update_cmds = [c for c in seen_cmds if c[:2] == ["git", "update-ref"]]
        assert len(update_cmds) == 1
        assert update_cmds[0] == [
            "git",
            "update-ref",
            "refs/heads/speculative/custom",
            "b" * 40,
            "0" * 40,
        ]

    def test_default_runner_passes_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from fractalpus import train_autopilot

        captured: dict[str, object] = {}

        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            captured["timeout"] = kwargs.get("timeout")
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        monkeypatch.setattr(train_autopilot.subprocess, "run", fake_run)
        res = train_autopilot._default_runner(["git", "status"])
        assert res.returncode == 0
        assert captured["timeout"] == train_autopilot.DEFAULT_SUBPROCESS_TIMEOUT


class TestHeartbeatStallMonitor:
    def test_emits_stall_heartbeat_only_when_stalled_and_no_active_descendants(
        self, tmp_path: Path
    ) -> None:
        stale_file = tmp_path / "stale_shift.md"
        stale_file.write_text("stale", encoding="utf-8")

        mon = HeartbeatStallMonitor(stall_seconds=90.0, now_fn=lambda: 1000.0)
        alerts = mon.check_stalls(
            [
                {"name": "child-stalled", "status": "ACTIVE", "last_activity_ts": 850.0},
                {"name": "child-recent", "status": "ACTIVE", "last_activity_ts": 950.0},
                {"name": "child-done", "status": "DONE", "last_activity_ts": 100.0},
                {
                    "name": "child-with-descendants",
                    "status": "ACTIVE",
                    "last_activity_ts": 100.0,
                    "active_descendants": 2,
                },
            ]
        )

        assert len(alerts) == 1
        assert alerts[0]["type"] == "STALL_HEARTBEAT"
        assert alerts[0]["child"] == "child-stalled"
        assert alerts[0]["idle_seconds"] == 150.0


class TestMergeTrainCLI:
    @pytest.mark.parametrize("subcmd", ["autopilot", "diagnose-pr", "speculative-stack"])
    def test_subcommand_help(self, subcmd: str) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        proc = subprocess.run(
            [sys.executable, str(repo_root / "scripts" / "merge_train.py"), subcmd, "--help"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0
        assert subcmd in proc.stdout

    def test_basic_invocation_help(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        proc = subprocess.run(
            [sys.executable, str(repo_root / "scripts" / "merge_train.py"), "--help"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0
        assert "autopilot" in proc.stdout
        assert "diagnose-pr" in proc.stdout
        assert "speculative-stack" in proc.stdout
