"""Behavioral tests for release_train autonomous_release_sim and git_history."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.release_train.autonomous_release_sim import (
    ReleaseSimError,
    _atomic_swap_directory,
    compute_manifest,
    parse_semver,
    run_autonomous_release_sim,
    verify_manifest_fail_closed,
)
from fractalpus.release_train.git_history import (
    Semver,
    _run_git,
    compute_next_version,
    determine_bump_kind,
    find_latest_tag,
    get_head_sha,
    list_unreleased_commits,
    parse_conventional_commit,
    resolve_github_repo,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    kw = windows_silent_subprocess_kwargs()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), check=True, capture_output=True, **kw)
    subprocess.run(["git", "config", "user.email", "test@fractalpus.local"], cwd=str(repo_dir), check=True, capture_output=True, **kw)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo_dir), check=True, capture_output=True, **kw)


def _git_commit(repo_dir: Path, filename: str, content: str, message: str) -> None:
    (repo_dir / filename).write_text(content, encoding="utf-8")
    kw = windows_silent_subprocess_kwargs()
    subprocess.run(["git", "add", filename], cwd=str(repo_dir), check=True, capture_output=True, **kw)
    subprocess.run(["git", "commit", "-m", message], cwd=str(repo_dir), check=True, capture_output=True, **kw)


class TestAutonomousReleaseSim:
    def test_parse_semver_valid_and_invalid(self) -> None:
        assert parse_semver("1.2.3") == (1, 2, 3)
        assert parse_semver("v7.25.0") == (7, 25, 0)
        assert parse_semver("  v0.1.2  ") == (0, 1, 2)
        for bad in ("1.2", "1.2.3-alpha", "abc", "", 123, None):
            with pytest.raises(ReleaseSimError):
                parse_semver(bad)  # type: ignore[arg-type]

    def test_verify_manifest_happy_path(self, tmp_path: Path) -> None:
        art = tmp_path / "artifact"
        art.mkdir()
        (art / "VERSION").write_text("1.0.0\n", encoding="utf-8")
        manifest = compute_manifest(art, "1.0.0")
        verify_manifest_fail_closed(art, manifest)

    def test_verify_manifest_rejects_non_dir_and_bad_digests(self, tmp_path: Path) -> None:
        missing = tmp_path / "nope"
        with pytest.raises(ReleaseSimError):
            verify_manifest_fail_closed(missing, {"schema_version": 1, "version": "1.0.0", "files": {"a": "0" * 64}, "manifest_sha256": "0" * 64})

        art = tmp_path / "artifact"
        art.mkdir()
        (art / "a.txt").write_text("ok", encoding="utf-8")
        with pytest.raises(ReleaseSimError, match="manifest_sha256"):
            verify_manifest_fail_closed(
                art,
                {"schema_version": 1, "version": "1.0.0", "files": {"a.txt": "0" * 64}, "manifest_sha256": "Z" * 64},
            )

    def test_verify_manifest_rejects_path_traversal_and_extra_files(self, tmp_path: Path) -> None:
        art = tmp_path / "artifact"
        art.mkdir()
        (art / "a.txt").write_text("hello", encoding="utf-8")

        for bad_rel in ("../escape.txt", "/abs/path.txt", "sub\\file.txt", "a\x00b.txt", ""):
            import hashlib
            import json

            core = {"schema_version": 1, "version": "1.0.0", "files": {bad_rel: "0" * 64}}
            top = hashlib.sha256(json.dumps(core, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
            with pytest.raises(ReleaseSimError):
                verify_manifest_fail_closed(art, {**core, "manifest_sha256": top})

        manifest = compute_manifest(art, "1.0.0")
        (art / "extra.txt").write_text("surprise", encoding="utf-8")
        with pytest.raises(ReleaseSimError, match="Unexpected unmanifested files"):
            verify_manifest_fail_closed(art, manifest)

    def test_verify_manifest_rejects_symlink(self, tmp_path: Path) -> None:
        art = tmp_path / "artifact"
        art.mkdir()
        (art / "real.txt").write_text("ok", encoding="utf-8")
        manifest = compute_manifest(art, "1.0.0")
        link_path = art / "link.txt"
        try:
            os.symlink(art / "real.txt", link_path)
        except OSError:
            pytest.skip("OS does not permit unprivileged symlink creation")
        with pytest.raises(ReleaseSimError, match="[Ss]ymlink"):
            verify_manifest_fail_closed(art, manifest)

    def test_atomic_swap_requires_existing_staged_dir(self, tmp_path: Path) -> None:
        active = tmp_path / "active"
        backup = tmp_path / "backup"
        staged = tmp_path / "missing_staged"
        active.mkdir()
        (active / "marker.txt").write_text("keep-me", encoding="utf-8")
        with pytest.raises(ReleaseSimError):
            _atomic_swap_directory(active, staged, backup)
        assert (active / "marker.txt").read_text(encoding="utf-8") == "keep-me"
        assert not backup.exists()

    def test_run_autonomous_release_sim_pass_and_rollback(self, tmp_path: Path) -> None:
        ws_ok = tmp_path / "sim_ok"
        res_ok = run_autonomous_release_sim(from_version="7.24.0", to_version="7.25.0", workspace=ws_ok)
        assert res_ok["ok"] is True
        assert res_ok["status"] == "passed"
        assert res_ok["rolled_back"] is False
        assert res_ok["receipt_chain_valid"] is True

        ws_rb = tmp_path / "sim_rb"
        res_rb = run_autonomous_release_sim(
            from_version="7.24.0",
            to_version="7.25.0",
            workspace=ws_rb,
            inject_canary_failure=True,
        )
        assert res_rb["ok"] is True
        assert res_rb["status"] == "rolled_back_verified"
        assert res_rb["rolled_back"] is True
        assert res_rb["receipt_chain_valid"] is True


class TestGitHistory:
    def test_semver_bump_valid_and_invalid(self) -> None:
        sv = Semver(1, 2, 3)
        assert str(sv.bump("patch")) == "1.2.4"
        assert str(sv.bump("minor")) == "1.3.0"
        assert str(sv.bump("major")) == "2.0.0"
        for bad in ("", "MAJOR", "banana"):
            with pytest.raises(ValueError, match="Invalid semver bump kind"):
                sv.bump(bad)

    def test_parse_conventional_commit_and_bump_kind(self) -> None:
        c_fix = parse_conventional_commit("fix(core): handle edge case (#42)", sha="abcdef123456")
        assert c_fix.commit_type == "fix"
        assert c_fix.scope == "core"
        assert c_fix.pr_number == 42
        assert c_fix.short_sha == "abcdef1"
        assert not c_fix.breaking

        c_feat = parse_conventional_commit("feat: add telemetry")
        c_break = parse_conventional_commit("refactor!: drop legacy api", body="BREAKING CHANGE: removed old flag")
        c_other = parse_conventional_commit("misc note")
        assert c_other.commit_type == "other"

        assert determine_bump_kind([c_fix, c_other]) == "patch"
        assert determine_bump_kind([c_fix, c_feat]) == "minor"
        assert determine_bump_kind([c_feat, c_break]) == "major"
        assert compute_next_version(Semver(1, 0, 0), [c_feat]) == ("v1.1.0", "minor")

    def test_run_git_handles_timeout_and_oserror(self, tmp_path: Path) -> None:
        with patch("fractalpus.release_train.git_history.subprocess.run", side_effect=subprocess.TimeoutExpired("git", 5)):
            proc = _run_git(tmp_path, ["status"], timeout=5)
            assert proc.returncode == 124
            assert "timed out" in proc.stderr

        with patch("fractalpus.release_train.git_history.subprocess.run", side_effect=OSError("git not found")):
            proc = _run_git(tmp_path, ["status"])
            assert proc.returncode == 1
            assert "git not found" in proc.stderr

    def test_real_git_repo_tags_commits_head_and_remote(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        _init_git_repo(repo)
        _git_commit(repo, "a.txt", "1", "chore: initial commit")
        kw = windows_silent_subprocess_kwargs()
        subprocess.run(["git", "tag", "v1.0.0"], cwd=str(repo), check=True, capture_output=True, **kw)
        _git_commit(repo, "b.txt", "2", "feat(ui): add panel (#99)")
        subprocess.run(
            ["git", "remote", "add", "origin", "https://github.com/example-org/example-repo.git"],
            cwd=str(repo),
            check=True,
            capture_output=True,
            **kw,
        )

        tag_name, sv, _iso = find_latest_tag(repo)
        assert tag_name == "v1.0.0"
        assert sv == Semver(1, 0, 0)

        unreleased = list_unreleased_commits(repo, since_tag="v1.0.0")
        assert len(unreleased) == 1
        assert unreleased[0].commit_type == "feat"
        assert unreleased[0].pr_number == 99

        head_sha = get_head_sha(repo)
        assert len(head_sha) == 40
        assert resolve_github_repo(repo) == "example-org/example-repo"
