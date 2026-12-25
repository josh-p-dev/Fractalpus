"""Behavioral and safety-invariant tests for Ops SmartScripts Pack & Autopilot."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from typing import Any

import pytest

from fractalpus.smartscripts import ops_autopilot
from fractalpus.smartscripts.jev_s1_adapter import JevS1Decision
from fractalpus.smartscripts.ops_pack import (
    _assert_no_delete_branch,
    resolve_repo_slug,
    run_ci_triage_sniper,
    run_merge_train_autopilot,
    run_shift_hygiene_reaper,
)


# ---------------------------------------------------------------------------
# Helpers: real temp git repos & shift cards
# ---------------------------------------------------------------------------


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed (rc={proc.returncode}): {proc.stderr or proc.stdout}"
        )
    return proc


def _init_git_repo(repo: Path, *, remote_url: str | None = None) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "chore: initial commit")
    if remote_url is not None:
        _git(repo, "remote", "add", "origin", remote_url)
    return repo


def _write_shift_card(shifts_dir: Path, name: str, payload: dict[str, Any]) -> Path:
    shifts_dir.mkdir(parents=True, exist_ok=True)
    card_path = shifts_dir / name
    card_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return card_path


# ---------------------------------------------------------------------------
# 1. resolve_repo_slug
# ---------------------------------------------------------------------------


def test_resolve_repo_slug_https_remote(tmp_path: Path) -> None:
    repo = _init_git_repo(
        tmp_path / "https_repo",
        remote_url="https://github.com/org/repo.git",
    )
    assert resolve_repo_slug(repo) == "org/repo"


def test_resolve_repo_slug_ssh_remote(tmp_path: Path) -> None:
    repo = _init_git_repo(
        tmp_path / "ssh_repo",
        remote_url="git@github.com:org/repo.git",
    )
    assert resolve_repo_slug(repo) == "org/repo"


def test_resolve_repo_slug_from_ops_config(tmp_path: Path) -> None:
    repo = tmp_path / "cfg_repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"github": {"repo": "acme/widget"}}),
        encoding="utf-8",
    )
    assert resolve_repo_slug(repo) == "acme/widget"


def test_resolve_repo_slug_missing_returns_empty(tmp_path: Path) -> None:
    repo = tmp_path / "empty_repo"
    repo.mkdir()
    assert resolve_repo_slug(repo) == ""


# ---------------------------------------------------------------------------
# 2. merge-train-autopilot
# ---------------------------------------------------------------------------


def _make_merge_runner(
    prs: list[dict[str, Any]],
    recorded: list[list[str]],
    *,
    merge_sha: str = "abc1234",
) -> Any:
    def runner(cmd: list[str], **kwargs: Any) -> tuple[int, str, str]:
        recorded.append(list(cmd))
        if cmd[:2] == ["gh", "pr"] and "list" in cmd:
            return 0, json.dumps(prs), ""
        if cmd[:2] == ["gh", "pr"] and "merge" in cmd:
            return 0, f"merged {merge_sha}\n", ""
        if cmd[:2] == ["gh", "issue"] and "close" in cmd:
            return 0, "closed\n", ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 0, f"{merge_sha}\n", ""
        if cmd[:2] == ["git", "pull"]:
            return 0, "Already up to date.\n", ""
        if cmd[:2] == ["git", "status"]:
            return 0, "", ""
        return 0, "", ""

    return runner


def test_merge_train_dry_run_emits_would_merge_without_mutating(tmp_path: Path) -> None:
    repo = _init_git_repo(
        tmp_path / "mt_dry",
        remote_url="https://github.com/org/repo.git",
    )
    prs = [
        {
            "number": 10,
            "title": "feat: add alpha",
            "body": "Fixes #42",
            "headRefName": "feat/alpha",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "statusCheckRollup": [{"conclusion": "SUCCESS", "state": "SUCCESS"}],
            "files": [{"path": "src/alpha.py"}],
        }
    ]
    recorded: list[list[str]] = []
    result = run_merge_train_autopilot(
        repo_root=repo,
        apply=False,
        runner=_make_merge_runner(prs, recorded),
    )
    assert result.get("would_merge")
    assert not any(
        cmd[:3] in (["gh", "pr", "merge"], ["gh", "issue", "close"], ["git", "pull"])
        for cmd in recorded
    )


def test_merge_train_apply_never_deletes_branch_and_defers_overlap(tmp_path: Path) -> None:
    repo = _init_git_repo(
        tmp_path / "mt_apply",
        remote_url="https://github.com/org/repo.git",
    )
    prs = [
        {
            "number": 1,
            "title": "feat: alpha",
            "body": "Closes #101",
            "headRefName": "feat/alpha",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "statusCheckRollup": [{"conclusion": "SUCCESS", "state": "SUCCESS"}],
            "files": [{"path": "src/shared.py"}],
        },
        {
            "number": 2,
            "title": "feat: overlapping",
            "body": "",
            "headRefName": "feat/overlap",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "statusCheckRollup": [{"conclusion": "SUCCESS", "state": "SUCCESS"}],
            "files": [{"path": "src/shared.py"}],
        },
        {
            "number": 3,
            "title": "feat: disjoint",
            "body": "",
            "headRefName": "feat/disjoint",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "statusCheckRollup": [{"conclusion": "SUCCESS", "state": "SUCCESS"}],
            "files": [{"path": "src/other.py"}],
        },
    ]
    recorded: list[list[str]] = []
    result = run_merge_train_autopilot(
        repo_root=repo,
        apply=True,
        runner=_make_merge_runner(prs, recorded, merge_sha="deadbeef"),
    )
    for cmd in recorded:
        assert "--delete-branch" not in cmd
        assert "-d" not in cmd

    merge_cmds = [cmd for cmd in recorded if cmd[:3] == ["gh", "pr", "merge"]]
    merged_targets = [cmd[3] for cmd in merge_cmds]
    assert "1" in merged_targets
    assert "3" in merged_targets
    assert "2" not in merged_targets
    assert any(
        cmd[:3] == ["gh", "pr", "merge"] and "--squash" in cmd for cmd in merge_cmds
    )
    assert any(
        cmd[:3] == ["gh", "issue", "close"] and "101" in cmd for cmd in recorded
    )
    assert any(
        cmd[0] == "git" and "pull" in cmd and "--ff-only" in cmd for cmd in recorded
    )
    assert result.get("skipped")


@pytest.mark.parametrize(
    "bad_cmd",
    [
        ["gh", "pr", "merge", "12", "--squash", "--delete-branch"],
        ["gh", "pr", "merge", "12", "--squash", "-d"],
    ],
)
def test_assert_no_delete_branch_rejects_forbidden_flags(bad_cmd: list[str]) -> None:
    with pytest.raises((ValueError, RuntimeError)):
        _assert_no_delete_branch(bad_cmd)


@pytest.mark.parametrize(
    "protected_path",
    [
        "hooks/guard_universal_safety.py",
        ".github/workflows/ci.yml",
    ],
)
def test_merge_train_immutable_rails_fail_closed(
    tmp_path: Path, protected_path: str
) -> None:
    repo = _init_git_repo(
        tmp_path / "mt_immutable",
        remote_url="https://github.com/org/repo.git",
    )
    prs = [
        {
            "number": 99,
            "title": "chore: touch immutable rail",
            "body": "",
            "headRefName": "chore/immutable",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "statusCheckRollup": [{"conclusion": "SUCCESS", "state": "SUCCESS"}],
            "files": [{"path": protected_path}],
        }
    ]
    recorded: list[list[str]] = []
    result = run_merge_train_autopilot(
        repo_root=repo,
        apply=True,
        runner=_make_merge_runner(prs, recorded),
    )
    merge_cmds = [cmd for cmd in recorded if cmd[:3] == ["gh", "pr", "merge"]]
    assert not merge_cmds
    assert result.get("blocked") or result.get("skipped") or result.get("errors")


# ---------------------------------------------------------------------------
# 3. ci-triage-sniper
# ---------------------------------------------------------------------------


def _make_ci_runner(failing_log: str, *, files: list[str]) -> Any:
    prs = [
        {
            "number": 55,
            "title": "feat: demo",
            "headRefName": "feat/demo",
            "headRefOid": "deadbeef1234",
            "statusCheckRollup": [
                {
                    "name": "pytest",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/org/repo/actions/runs/5001/job/9001",
                }
            ],
            "files": [{"path": p} for p in files],
            "url": "https://github.com/org/repo/pull/55",
        }
    ]

    def runner(cmd: list[str], **kwargs: Any) -> tuple[int, str, str]:
        if cmd[:2] == ["gh", "pr"] and "list" in cmd:
            return 0, json.dumps(prs), ""
        if cmd[:2] == ["gh", "run"] and "view" in cmd:
            return 0, failing_log, ""
        return 0, "", ""

    return runner


def test_ci_triage_extracts_compact_snippet_and_sniper_payload(tmp_path: Path) -> None:
    repo = _init_git_repo(
        tmp_path / "ci_trivial",
        remote_url="https://github.com/org/repo.git",
    )
    noisy_lines = [f"INFO line {i}" for i in range(40)]
    noisy_lines.extend(
        [
            "ERROR src/utils.py:42: SyntaxError: invalid syntax",
            "FAILED tests/test_utils.py::test_parse - SyntaxError",
        ]
    )
    log_text = "\n".join(noisy_lines)

    result = run_ci_triage_sniper(
        repo_root=repo,
        apply=False,
        use_jev=False,
        runner=_make_ci_runner(log_text, files=["src/utils.py"]),
    )
    items = result["triaged"]
    assert items
    first = items[0]
    snippet = first["snippet"]
    assert len(snippet.splitlines()) <= 10
    assert first.get("launch_sniper_payload")


def test_ci_triage_jev_failure_falls_back_and_broad_failure_alerts_owner(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo(
        tmp_path / "ci_broad",
        remote_url="https://github.com/org/repo.git",
    )
    broad_log = "\n".join(
        [
            "FAILED tests/test_a.py::test_1 - AssertionError",
            "FAILED tests/test_b.py::test_2 - RuntimeError",
            "FAILED tests/test_c.py::test_3 - ValueError",
            "FAILED tests/test_d.py::test_4 - KeyError",
        ]
    )

    def failing_jev(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("jev unavailable")

    result = run_ci_triage_sniper(
        repo_root=repo,
        apply=False,
        use_jev=True,
        jev_fn=failing_jev,
        runner=_make_ci_runner(
            broad_log,
            files=["src/a.py", "src/b.py", "src/c.py", "src/d.py"],
        ),
    )
    items = result["triaged"]
    assert items
    first = items[0]
    assert first["jev_fallback_used"] is True
    assert first.get("owner_alert")


# ---------------------------------------------------------------------------
# 4. shift-hygiene-reaper
# ---------------------------------------------------------------------------


def test_shift_hygiene_reaper_worktrees_real_git(tmp_path: Path) -> None:
    primary = _init_git_repo(tmp_path / "primary")
    wt_root = tmp_path / "worktrees"
    wt_root.mkdir()

    # Clean merged worktree
    wt_merged = wt_root / "wt-merged"
    _git(primary, "worktree", "add", "-b", "feat/merged", str(wt_merged), "main")

    # Dirty worktree (even though at main commit)
    wt_dirty = wt_root / "wt-dirty"
    _git(primary, "worktree", "add", "-b", "feat/dirty", str(wt_dirty), "main")
    (wt_dirty / "untracked.txt").write_text("dirty\n", encoding="utf-8")

    # Unmerged worktree with a unique commit
    wt_unmerged = wt_root / "wt-unmerged"
    _git(primary, "worktree", "add", "-b", "feat/unmerged", str(wt_unmerged), "main")
    (wt_unmerged / "new.txt").write_text("unmerged work\n", encoding="utf-8")
    _git(wt_unmerged, "add", "new.txt")
    _git(wt_unmerged, "commit", "-m", "feat: unmerged commit")

    dry = run_shift_hygiene_reaper(repo_root=primary, apply=False)
    would_remove = [
        Path(entry["path"] if isinstance(entry, dict) else entry).resolve()
        for entry in dry.get("would_remove_worktrees", [])
    ]
    assert wt_merged.resolve() in would_remove
    assert primary.resolve() not in would_remove
    assert wt_dirty.resolve() not in would_remove
    assert wt_unmerged.resolve() not in would_remove
    assert wt_merged.exists()

    applied = run_shift_hygiene_reaper(repo_root=primary, apply=True)
    assert applied is not None
    assert not wt_merged.exists()
    assert primary.exists()
    assert wt_dirty.exists()
    assert wt_unmerged.exists()


def test_shift_hygiene_reaper_shift_card_protection_and_archive(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "cards_repo")
    shifts_dir = repo / ".ops" / "shifts"

    l0_card = _write_shift_card(
        shifts_dir,
        "l0-active.json",
        {"id": "l0-active", "tier": "L0", "status": "active"},
    )
    l1_card = _write_shift_card(
        shifts_dir,
        "l1-active.json",
        {"id": "l1-active", "tier": "L1", "status": "active"},
    )
    pinned_card = _write_shift_card(
        shifts_dir,
        "pinned-done.json",
        {"id": "pinned-done", "tier": "L3", "status": "completed", "pinned": True},
    )
    done_card = _write_shift_card(
        shifts_dir,
        "l3-done.json",
        {"id": "l3-done", "tier": "L3", "status": "completed"},
    )

    run_shift_hygiene_reaper(repo_root=repo, shifts_dir=shifts_dir, apply=False)
    assert done_card.exists()
    assert l0_card.exists()
    assert l1_card.exists()
    assert pinned_card.exists()

    run_shift_hygiene_reaper(repo_root=repo, shifts_dir=shifts_dir, apply=True)
    assert l0_card.exists()
    assert l1_card.exists()
    assert pinned_card.exists()
    assert not done_card.exists()
    assert (shifts_dir / "archive" / "l3-done.json").exists()


# ---------------------------------------------------------------------------
# 5. ops_autopilot
# ---------------------------------------------------------------------------


def test_ops_autopilot_cycle_and_cli_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_git_repo(
        tmp_path / "auto_repo",
        remote_url="https://github.com/org/repo.git",
    )
    report = ops_autopilot.run_autopilot_cycle(
        mode="all",
        repo_root=repo,
        apply=False,
        runner=lambda cmd, **kwargs: (0, "[]", ""),
    )
    assert isinstance(report, dict)
    assert "within_5s_budget" in report
    assert report["dry_run"] is True
    assert report["mode"] == "all"

    real_run = subprocess.run

    def _cli_subprocess_run(
        args: Any, *posargs: Any, **kwargs: Any
    ) -> subprocess.CompletedProcess[Any]:
        if isinstance(args, (list, tuple)) and args and args[0] == "gh":
            return subprocess.CompletedProcess(
                args=list(args), returncode=0, stdout="[]", stderr=""
            )
        return real_run(args, *posargs, **kwargs)

    monkeypatch.setattr(subprocess, "run", _cli_subprocess_run)
    exit_code = ops_autopilot.main(
        ["--mode", "all", "--repo-root", str(repo), "--json", "--no-jev"]
    )
    captured = capsys.readouterr()
    parsed = json.loads(captured.out)
    assert exit_code == 0
    assert "within_5s_budget" in parsed


def test_milestone_release_refuses_retag_and_never_forces(tmp_path: Path) -> None:
    repo = _init_git_repo(
        tmp_path / "rel_repo",
        remote_url="https://github.com/org/repo.git",
    )
    scripts_dir = repo / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "check_release_parity.py").write_text(
        "print('{\"ok\": true}')\n", encoding="utf-8"
    )
    recorded: list[list[str]] = []

    def runner(cmd: list[str], **kwargs: Any) -> tuple[int, str, str]:
        recorded.append(list(cmd))
        if cmd[:3] == ["git", "tag", "-l"]:
            return 0, "v1.2.3\n", ""
        if "check_release_parity.py" in " ".join(cmd):
            return 0, json.dumps({"ok": True, "version": "1.2.3"}), ""
        if "organ_activation_audit" in " ".join(cmd):
            return 0, json.dumps({"ok": True}), ""
        return 0, "", ""

    result = ops_autopilot.run_milestone_release_check(
        repo_root=repo,
        apply=True,
        expected_version="1.2.3",
        runner=runner,
    )
    assert result["tag_exists"] is True
    assert result["ready_to_release"] is False
    assert result["executed"] == []
    for cmd in recorded + result["planned_commands"]:
        if cmd[:2] == ["git", "tag"]:
            assert "--force" not in cmd
            assert "-f" not in cmd


# ---------------------------------------------------------------------------
# 6. w10-1b behavioral regressions
# ---------------------------------------------------------------------------


def test_ci_triage_jev_s1_decision_schema_and_receipt_propagation(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo(
        tmp_path / "ci_jev_ok",
        remote_url="https://github.com/org/repo.git",
    )
    captured: dict[str, Any] = {}

    def fake_jev(
        *,
        state: dict[str, Any],
        questions: list[dict[str, Any]],
        caller_scope: str,
    ) -> JevS1Decision:
        captured["state"] = state
        captured["questions"] = questions
        captured["caller_scope"] = caller_scope
        return JevS1Decision(
            status="ok",
            answer={"answers": {"ci_triage_class": {"choice": "flake_infra"}}},
            call_id="call-test-001",
            answered_model="jev-1.16.0",
            latency_ms=142.5,
            input_tokens=120,
            output_tokens=12,
            estimated_cost_usd=0.00042,
        )

    result = run_ci_triage_sniper(
        repo_root=repo,
        apply=False,
        use_jev=True,
        jev_fn=fake_jev,
        runner=_make_ci_runner("Connection reset by peer", files=["src/net.py"]),
    )

    assert captured["caller_scope"] == "fractalpus.smartscripts.ci_triage"
    assert isinstance(captured["state"], dict)
    assert "snippet" in captured["state"]
    assert captured["state"]["files"] == ["src/net.py"]

    q = captured["questions"][0]
    assert q["id"] == "ci_triage_class"
    assert q["type"] == "choice"
    assert isinstance(q["instructions"], str) and q["instructions"].strip()
    assert isinstance(q["criteria"], dict)
    assert "trivial_single_file_fix" in q["criteria"]
    assert "flake_infra" in q["criteria"]

    assert result["jev_used"] is True
    assert result["jev_fallback_used"] is False
    assert result["total_jev_cost_usd"] == pytest.approx(0.00042)
    assert result["jev_receipts"]

    item = result["triaged"][0]
    assert item["classification"] == "flake_infra"
    receipt = item["jev_receipt"]
    assert receipt["call_id"] == "call-test-001"
    assert receipt["answered_model"] == "jev-1.16.0"
    assert receipt["status"] == "ok"
    assert receipt["error_reason"] is None
    assert receipt["estimated_cost_usd"] == pytest.approx(0.00042)
    assert receipt["pricing_basis"]


def test_ci_triage_jev_fallback_records_explicit_error_reason(tmp_path: Path) -> None:
    repo = _init_git_repo(
        tmp_path / "ci_jev_err",
        remote_url="https://github.com/org/repo.git",
    )

    def raising_jev(*, state: Any, questions: Any, caller_scope: str) -> Any:
        raise TimeoutError("hosted jev timed out")

    r_exc = run_ci_triage_sniper(
        repo_root=repo,
        apply=False,
        use_jev=True,
        jev_fn=raising_jev,
        runner=_make_ci_runner("ERROR boom", files=["src/a.py"]),
    )
    exc_receipt = r_exc["triaged"][0]["jev_receipt"]
    assert r_exc["triaged"][0]["jev_fallback_used"] is True
    assert exc_receipt["status"] == "error"
    assert exc_receipt["error_reason"]
    assert "TimeoutError" in exc_receipt["error_reason"]

    def status_err_jev(*, state: Any, questions: Any, caller_scope: str) -> JevS1Decision:
        return JevS1Decision(
            status="error",
            answer=None,
            skipped_reason="http_503",
            answered_model="jev-1.16.0",
        )

    r_status = run_ci_triage_sniper(
        repo_root=repo,
        apply=False,
        use_jev=True,
        jev_fn=status_err_jev,
        runner=_make_ci_runner("ERROR boom", files=["src/a.py"]),
    )
    st_receipt = r_status["triaged"][0]["jev_receipt"]
    assert r_status["triaged"][0]["jev_fallback_used"] is True
    assert st_receipt["status"] == "error"
    assert st_receipt["error_reason"] == "http_503"


def test_shift_hygiene_resolves_shifts_dir_relative_and_absolute(tmp_path: Path) -> None:
    # Relative paths.shifts_dir
    rel_repo = _init_git_repo(tmp_path / "rel_cfg_repo")
    rel_shifts = rel_repo / "custom" / "my-shifts"
    (rel_repo / ".ops").mkdir(parents=True, exist_ok=True)
    (rel_repo / ".ops" / "fractalpus.json").write_text(
        json.dumps({"paths": {"shifts_dir": "custom/my-shifts"}}),
        encoding="utf-8",
    )
    rel_done = _write_shift_card(
        rel_shifts, "done.json", {"id": "d1", "tier": "L3", "status": "completed"}
    )
    rel_res = run_shift_hygiene_reaper(repo_root=rel_repo, apply=False)
    assert str(rel_done) in rel_res["would_archive_cards"]

    # Absolute paths.shifts_dir
    abs_repo = _init_git_repo(tmp_path / "abs_cfg_repo")
    abs_shifts = tmp_path / "external_shifts_dir"
    (abs_repo / ".ops").mkdir(parents=True, exist_ok=True)
    (abs_repo / ".ops" / "fractalpus.json").write_text(
        json.dumps({"paths": {"shifts_dir": str(abs_shifts)}}),
        encoding="utf-8",
    )
    abs_done = _write_shift_card(
        abs_shifts, "done_abs.json", {"id": "d2", "tier": "L3", "status": "completed"}
    )
    abs_res = run_shift_hygiene_reaper(repo_root=abs_repo, apply=False)
    assert str(abs_done) in abs_res["would_archive_cards"]


def test_shift_hygiene_protects_level_tier_and_annotations_pinned(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo(tmp_path / "protect_repo")
    shifts_dir = repo / ".ops" / "shifts"

    tier_active = _write_shift_card(
        shifts_dir, "tier_l1.json", {"id": "t1", "tier": "L1", "status": "running"}
    )
    level_active = _write_shift_card(
        shifts_dir, "level_l0.json", {"id": "l0", "level": "L0", "status": "active"}
    )
    ann_pinned = _write_shift_card(
        shifts_dir,
        "ann_pinned.json",
        {
            "id": "p1",
            "tier": "L3",
            "status": "completed",
            "annotations": {"pinned": True},
        },
    )
    normal_done = _write_shift_card(
        shifts_dir, "normal_done.json", {"id": "nd", "tier": "L3", "status": "completed"}
    )

    res = run_shift_hygiene_reaper(repo_root=repo, shifts_dir=shifts_dir, apply=False)
    protected = set(res["protected_active_cards"])
    would_archive = set(res["would_archive_cards"])
    assert str(tier_active) in protected
    assert str(level_active) in protected
    assert str(ann_pinned) in protected
    assert str(normal_done) in would_archive


def test_shift_hygiene_excludes_open_type_epic_from_stale_issues(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo(
        tmp_path / "stale_repo",
        remote_url="https://github.com/org/repo.git",
    )
    closed_epics = [{"number": 100, "title": "Old Epic"}]
    open_issues = [
        {
            "number": 201,
            "title": "New Epic (dict label)",
            "labels": [{"name": "type:epic"}],
            "body": "Follows #100",
        },
        {
            "number": 202,
            "title": "New Epic (str label)",
            "labels": ["TYPE:EPIC"],
            "body": "Follows #100",
        },
        {
            "number": 203,
            "title": "Orphan task",
            "labels": [{"name": "area:ops"}],
            "body": "Tracking work for #100",
        },
    ]

    def runner(cmd: list[str], **kwargs: Any) -> tuple[int, str, str]:
        if cmd[:3] == ["gh", "issue", "list"]:
            if "closed" in cmd:
                return 0, json.dumps(closed_epics), ""
            if "open" in cmd:
                return 0, json.dumps(open_issues), ""
        if cmd[:2] == ["git", "-C"] and "worktree" in cmd:
            return 0, "", ""
        return 0, "", ""

    res = run_shift_hygiene_reaper(repo_root=repo, apply=False, runner=runner)
    stale_nums = {entry["number"] for entry in res["stale_issues"]}
    assert 203 in stale_nums
    assert 201 not in stale_nums
    assert 202 not in stale_nums


def test_merge_train_head_ref_oid_guard(tmp_path: Path) -> None:
    repo = _init_git_repo(
        tmp_path / "mt_oid",
        remote_url="https://github.com/org/repo.git",
    )
    prs = [
        {
            "number": 11,
            "title": "feat: no oid",
            "body": "",
            "headRefName": "feat/no-oid",
            "headRefOid": "",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "statusCheckRollup": [{"conclusion": "SUCCESS", "state": "SUCCESS"}],
            "files": [{"path": "src/no_oid.py"}],
        },
        {
            "number": 12,
            "title": "feat: with oid",
            "body": "",
            "headRefName": "feat/with-oid",
            "headRefOid": "abc123def456",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "statusCheckRollup": [{"conclusion": "SUCCESS", "state": "SUCCESS"}],
            "files": [{"path": "src/with_oid.py"}],
        },
    ]
    recorded: list[list[str]] = []
    res = run_merge_train_autopilot(
        repo_root=repo,
        apply=False,
        runner=_make_merge_runner(prs, recorded),
    )
    by_num = {entry["number"]: entry["command"] for entry in res["would_merge"]}
    assert "--match-head-commit" not in by_num[11]
    assert "--match-head-commit" in by_num[12]
    idx = by_num[12].index("--match-head-commit")
    assert by_num[12][idx + 1] == "abc123def456"


def test_ops_autopilot_dry_run_all_runs_steps_concurrently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    from fractalpus.smartscripts import ops_pack

    repo = _init_git_repo(
        tmp_path / "concurrent_repo",
        remote_url="https://github.com/org/repo.git",
    )
    barrier = threading.Barrier(3, timeout=3.0)
    entered: list[str] = []
    lock = threading.Lock()

    def _make_step(name: str) -> Any:
        def _step(**kwargs: Any) -> dict[str, Any]:
            with lock:
                entered.append(name)
            barrier.wait()
            return {"mode": "dry_run", "errors": []}

        return _step

    monkeypatch.setattr(ops_pack, "run_merge_train_autopilot", _make_step("merge-train"))
    monkeypatch.setattr(ops_pack, "run_ci_triage_sniper", _make_step("ci-triage"))
    monkeypatch.setattr(ops_pack, "run_shift_hygiene_reaper", _make_step("hygiene-reap"))

    report = ops_autopilot.run_autopilot_cycle(
        mode="all",
        repo_root=repo,
        apply=False,
    )
    assert set(entered) == {"merge-train", "ci-triage", "hygiene-reap"}
    assert report["within_5s_budget"] is True
    assert report["errors"] == []


def test_shift_hygiene_protects_omitted_status_bus_cards_and_archives_retired_flag(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo(tmp_path / "bus_cards_repo")
    shifts_dir = repo / ".ops" / "shifts"

    l0_bus = _write_shift_card(
        shifts_dir, "l0_bus.json", {"id": "l0-bus", "level": "L0"}
    )
    l1_bus = _write_shift_card(
        shifts_dir, "l1_bus.json", {"id": "l1-bus", "level": "L1"}
    )
    l3_retired = _write_shift_card(
        shifts_dir, "l3_retired.json", {"id": "l3-ret", "level": "L3", "retired": True}
    )

    dry = run_shift_hygiene_reaper(repo_root=repo, shifts_dir=shifts_dir, apply=False)
    assert str(l0_bus) in dry["protected_active_cards"]
    assert str(l1_bus) in dry["protected_active_cards"]
    assert str(l0_bus) not in dry["would_archive_cards"]
    assert str(l1_bus) not in dry["would_archive_cards"]
    assert str(l3_retired) in dry["would_archive_cards"]

    applied = run_shift_hygiene_reaper(repo_root=repo, shifts_dir=shifts_dir, apply=True)
    assert str(l0_bus) in applied["protected_active_cards"]
    assert str(l1_bus) in applied["protected_active_cards"]
    assert l0_bus.exists()
    assert l1_bus.exists()
    assert not l3_retired.exists()
    assert (shifts_dir / "archive" / "l3_retired.json").exists()


def test_smartscripts_module_invocation_has_no_runpy_runtime_warning() -> None:
    import sys

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-W",
            "error::RuntimeWarning",
            "-m",
            "fractalpus.smartscripts.ops_autopilot",
            "--help",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert "RuntimeWarning" not in proc.stderr


def test_smartscripts_pep562_lazy_exports_resolve() -> None:
    import fractalpus.smartscripts as ss
    from fractalpus.smartscripts import (
        CerebellumAutoCompiler,
        HybridDagExecutor,
        SmartScriptCompiler,
        ops_autopilot as imported_ops_autopilot,
    )

    assert ss.ops_autopilot is imported_ops_autopilot
    assert ss.SmartScriptCompiler is SmartScriptCompiler
    assert ss.HybridDagExecutor is HybridDagExecutor
    assert ss.CerebellumAutoCompiler is CerebellumAutoCompiler
    assert "ops_autopilot" in dir(ss)
    with pytest.raises(AttributeError):
        _ = getattr(ss, "does_not_exist_symbol_xyz")
