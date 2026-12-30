"""Behavioral E2E tests for the Autonomous Continuous Micro-Release Train.

Uses real temporary git repositories (``git init``, real commits, real annotated
``vX.Y.Z`` tags), real ``scripts/check_release_parity.py`` execution, and real
``python -m fractalpus release-train`` CLI subprocess invocations.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fractalpus.release_train import (
    REASON_BELOW_MIN_COMMITS,
    REASON_CI_NOT_GREEN,
    REASON_COOLDOWN_ACTIVE,
    REASON_NO_UNRELEASED_COMMITS,
    REASON_PARITY_FAILED,
    REASON_READY,
    CIStatus,
    ReleaseTrainPolicy,
    Semver,
    build_structured_changelog,
    compute_next_version,
    determine_bump_kind,
    find_latest_tag,
    list_unreleased_commits,
    parse_conventional_commit,
    render_markdown_changelog,
    run_release,
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path, *, initial_tag: str | None = "v1.0.0", version: str = "1.0.0") -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "commit.gpgsign", "false")
    _write_version_files(repo, pyproject_ver=version, plugin_ver=version)
    _commit_all(repo, "chore: initial release")
    if initial_tag:
        _git(repo, "tag", "-a", initial_tag, "-m", f"Release {initial_tag}")


def _write_version_files(repo: Path, *, pyproject_ver: str, plugin_ver: str) -> None:
    (repo / "pyproject.toml").write_text(
        f'[project]\nname = "demo-pkg"\nversion = "{pyproject_ver}"\n',
        encoding="utf-8",
    )
    (repo / "plugin.json").write_text(
        json.dumps({"name": "demo-pkg", "version": plugin_ver}, indent=2) + "\n",
        encoding="utf-8",
    )


def _commit_file(repo: Path, rel_path: str, content: str, message: str) -> str:
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", rel_path)
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _commit_all(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _green_ci(repo_root: Path, head_sha: str) -> CIStatus:
    return CIStatus(
        green=True,
        state="success",
        head_sha=head_sha,
        checks_total=3,
        checks_failed=0,
        detail="all checks passed",
        source="test",
    )


def _red_ci(repo_root: Path, head_sha: str) -> CIStatus:
    return CIStatus(
        green=False,
        state="failure",
        head_sha=head_sha,
        checks_total=3,
        checks_failed=1,
        detail="unit tests failed",
        source="test",
    )


def test_semver_parsing_and_conventional_bumping() -> None:
    breaking_bang = parse_conventional_commit("feat!: drop legacy api")
    breaking_footer = parse_conventional_commit(
        "chore: remove old flag",
        body="Some context\n\nBREAKING CHANGE: removed --legacy",
    )
    feat = parse_conventional_commit("feat(core): add release train (#1234)")
    fix = parse_conventional_commit("fix: handle empty tag list")
    perf = parse_conventional_commit("perf: avoid extra git calls")
    refactor = parse_conventional_commit("refactor: split policy loader")
    docs = parse_conventional_commit("docs: document micro-release train")

    assert breaking_bang.breaking is True
    assert breaking_footer.breaking is True
    assert feat.commit_type == "feat"
    assert feat.pr_number == 1234
    assert determine_bump_kind([breaking_bang]) == "major"
    assert determine_bump_kind([breaking_footer, feat]) == "major"
    assert determine_bump_kind([feat, fix]) == "minor"
    assert determine_bump_kind([fix]) == "patch"
    assert determine_bump_kind([perf]) == "patch"
    assert determine_bump_kind([refactor]) == "patch"
    assert determine_bump_kind([docs]) == "patch"

    base = Semver(1, 0, 0)
    assert compute_next_version(base, [breaking_bang]) == ("v2.0.0", "major")
    assert compute_next_version(base, [feat, fix]) == ("v1.1.0", "minor")
    assert compute_next_version(base, [fix]) == ("v1.0.1", "patch")
    assert compute_next_version(base, [docs]) == ("v1.0.1", "patch")


def test_changelog_grouping_shas_and_pr_links(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    sha_feat = _commit_file(repo, "a.txt", "1", "feat(train): add runner (#1234)")
    sha_fix = _commit_file(repo, "b.txt", "2", "fix: guard empty repo")
    sha_perf = _commit_file(repo, "c.txt", "3", "perf: cache tag lookup")
    sha_refactor = _commit_file(repo, "d.txt", "4", "refactor: simplify cli output")
    sha_docs = _commit_file(repo, "e.txt", "5", "docs: update readme")
    sha_other = _commit_file(repo, "f.txt", "6", "misc update without type")

    latest_tag, _, _ = find_latest_tag(repo)
    assert latest_tag == "v1.0.0"

    commits = list_unreleased_commits(repo, since_tag=latest_tag)
    structured = build_structured_changelog(
        commits,
        version="v1.1.0",
        previous_tag=latest_tag,
        github_repo="owner/repo",
    )
    markdown = render_markdown_changelog(structured)

    for heading in (
        "### Features",
        "### Bug Fixes",
        "### Performance",
        "### Refactors",
        "### Documentation",
        "### Other",
    ):
        assert heading in markdown

    for sha in (sha_feat, sha_fix, sha_perf, sha_refactor, sha_docs, sha_other):
        assert sha[:7] in markdown

    assert "([#1234](https://github.com/owner/repo/pull/1234))" in markdown


def test_policy_gating_min_commits_cooldown_and_no_unreleased(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    # No commits since latest tag
    result_empty = run_release(
        repo,
        execute=False,
        policy=ReleaseTrainPolicy(min_commits=1, cooldown_seconds=0),
        ci_provider=_green_ci,
        run_parity=False,
    )
    assert result_empty["decision"] == "blocked"
    assert result_empty["reason"] == REASON_NO_UNRELEASED_COMMITS

    # Add 1 commit -> blocked by min_commits=3
    _commit_file(repo, "f1.txt", "1", "feat: one")
    result_min = run_release(
        repo,
        execute=False,
        policy=ReleaseTrainPolicy(min_commits=3, cooldown_seconds=0),
        ci_provider=_green_ci,
        run_parity=False,
    )
    assert result_min["decision"] == "blocked"
    assert result_min["reason"] == REASON_BELOW_MIN_COMMITS

    # Cooldown active right after tag commit
    _, _, tag_iso_ts = find_latest_tag(repo)
    assert tag_iso_ts is not None
    tag_dt = datetime.fromisoformat(tag_iso_ts.replace("Z", "+00:00"))
    result_cooldown = run_release(
        repo,
        execute=False,
        policy=ReleaseTrainPolicy(min_commits=1, cooldown_seconds=3600),
        ci_provider=_green_ci,
        now=tag_dt + timedelta(seconds=60),
        run_parity=False,
    )
    assert result_cooldown["decision"] == "blocked"
    assert result_cooldown["reason"] == REASON_COOLDOWN_ACTIVE

    # After cooldown elapsed -> ready
    result_ready = run_release(
        repo,
        execute=False,
        policy=ReleaseTrainPolicy(min_commits=1, cooldown_seconds=3600),
        ci_provider=_green_ci,
        now=tag_dt + timedelta(seconds=3601),
        run_parity=False,
    )
    assert result_ready["decision"] == "ready"
    assert result_ready["reason"] == REASON_READY


def test_ci_gate_blocks_release_when_non_green(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write_version_files(repo, pyproject_ver="1.1.0", plugin_ver="1.1.0")
    _commit_all(repo, "feat: add ci-gated feature")

    res_red = run_release(
        repo,
        execute=True,
        policy=ReleaseTrainPolicy(min_commits=1, cooldown_seconds=0),
        ci_provider=_red_ci,
        run_parity=True,
    )
    assert res_red["decision"] == "blocked"
    assert res_red["reason"] == REASON_CI_NOT_GREEN
    assert _git(repo, "tag", "--list") == "v1.0.0"

    res_green = run_release(
        repo,
        execute=True,
        policy=ReleaseTrainPolicy(min_commits=1, cooldown_seconds=0),
        ci_provider=_green_ci,
        run_parity=True,
    )
    assert res_green["reason"] == REASON_READY
    assert res_green["tag_created"] is True
    assert "v1.1.0" in _git(repo, "tag", "--list").splitlines()


def test_parity_check_blocks_mismatch_and_passes_match(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write_version_files(repo, pyproject_ver="1.1.0", plugin_ver="1.0.9")
    _commit_all(repo, "feat: mismatched version metadata")

    res_mismatch = run_release(
        repo,
        execute=True,
        policy=ReleaseTrainPolicy(min_commits=1, cooldown_seconds=0),
        ci_provider=_green_ci,
        run_parity=True,
    )
    assert res_mismatch["decision"] == "blocked"
    assert res_mismatch["reason"] == REASON_PARITY_FAILED
    assert _git(repo, "tag", "--list") == "v1.0.0"

    _write_version_files(repo, pyproject_ver="1.1.0", plugin_ver="1.1.0")
    _commit_all(repo, "fix: align plugin version metadata")

    res_ok = run_release(
        repo,
        execute=True,
        policy=ReleaseTrainPolicy(min_commits=1, cooldown_seconds=0),
        ci_provider=_green_ci,
        run_parity=True,
    )
    assert res_ok["reason"] == REASON_READY
    assert res_ok["tag_created"] is True
    assert "v1.1.0" in _git(repo, "tag", "--list").splitlines()


def test_dry_run_vs_execute_receipts_and_annotated_tag(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write_version_files(repo, pyproject_ver="1.1.0", plugin_ver="1.1.0")
    _commit_all(repo, "feat: release train dry-run test")

    dry = run_release(
        repo,
        execute=False,
        policy=ReleaseTrainPolicy(min_commits=1, cooldown_seconds=0),
        ci_provider=_green_ci,
        now=datetime.now(timezone.utc),
        run_parity=True,
    )
    assert dry["tag_created"] is False
    assert _git(repo, "tag", "--list") == "v1.0.0"

    receipt_dir = repo / ".ops" / "release_train"
    assert (receipt_dir / "latest.json").is_file()
    latest_payload = json.loads((receipt_dir / "latest.json").read_text(encoding="utf-8"))
    assert latest_payload["next_tag"] == "v1.1.0"
    assert dry["receipt_path"]

    executed = run_release(
        repo,
        execute=True,
        policy=ReleaseTrainPolicy(min_commits=1, cooldown_seconds=0),
        ci_provider=_green_ci,
        now=datetime.now(timezone.utc),
        run_parity=True,
    )
    assert executed["tag_created"] is True
    assert "v1.1.0" in _git(repo, "tag", "--list").splitlines()
    assert _git(repo, "cat-file", "-t", "v1.1.0") == "tag"


def test_cli_release_train_subcommands_e2e(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write_version_files(repo, pyproject_ver="1.1.0", plugin_ver="1.1.0")
    _commit_all(repo, "feat(cli): add release-train command (#42)")

    repo_root_dir = Path(__file__).resolve().parents[1]

    def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "fractalpus", "release-train", *args],
            cwd=repo_root_dir,
            capture_output=True,
            text=True,
            check=False,
        )

    status_proc = _run_cli("status", "--repo-root", str(repo), "--branch", "HEAD", "--json")
    assert status_proc.returncode == 0, status_proc.stderr
    status_data = json.loads(status_proc.stdout)
    assert status_data["latest_tag"] == "v1.0.0"
    assert status_data["unreleased_commit_count"] == 1

    plan_proc = _run_cli("plan", "--repo-root", str(repo), "--branch", "HEAD", "--json")
    assert plan_proc.returncode == 0, plan_proc.stderr
    plan_data = json.loads(plan_proc.stdout)
    assert plan_data["next_tag"] == "v1.1.0"

    changelog_proc = _run_cli("changelog", "--repo-root", str(repo), "--branch", "HEAD", "--markdown")
    assert changelog_proc.returncode == 0, changelog_proc.stderr
    assert "### Features" in changelog_proc.stdout
    assert "add release-train command" in changelog_proc.stdout

    dry_proc = _run_cli("run", "--repo-root", str(repo), "--branch", "HEAD", "--dry-run", "--json")
    assert dry_proc.returncode == 0, dry_proc.stderr
    dry_data = json.loads(dry_proc.stdout)
    assert dry_data["execute"] is False
    assert dry_data["tag_created"] is False
    assert _git(repo, "tag", "--list") == "v1.0.0"


def test_release_train_cmd_inprocess_entrypoint(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from fractalpus.commands import release_train_cmd

    repo = tmp_path / "repo"
    _init_repo(repo)
    _write_version_files(repo, pyproject_ver="1.1.0", plugin_ver="1.1.0")
    _commit_all(repo, "feat(cli): verify in-process entrypoint (#99)")

    rc = release_train_cmd._dispatch_release_train(
        ["plan", "--repo-root", str(repo), "--branch", "HEAD", "--json"]
    )
    assert rc == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["next_tag"] == "v1.1.0"
    assert payload["unreleased_commit_count"] == 1

