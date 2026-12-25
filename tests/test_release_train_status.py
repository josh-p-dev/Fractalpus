"""Unit tests for fractalpus.release_train status and readiness reporting."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.release_train import (
    _format_summary,
    build_release_train_status,
    collect_release_train_status,
    compute_artifact_identity,
    compute_oldest_verified_fix_missing,
    compute_readiness_and_blockers,
    compute_unreleased_user_facing_age,
    compute_wheel_artifact_identity,
    parse_commits,
    status_main as main,
)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )


def _init_temp_repo(tmp_path: Path, version: str = "2.11.1", tag: str | None = "v2.11.1") -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "pyproject.toml").write_text(
        f'[project]\nname = "demo"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    _git(repo, "add", "pyproject.toml")
    _git(repo, "commit", "-m", "chore: initial release")
    if tag is not None:
        _git(repo, "tag", tag)
    return repo


def test_parse_commits_conventional_and_scoped() -> None:
    log_output = "\n".join(
        [
            "aaa111\x1f1700000000\x1f2023-11-14T22:13:20+00:00\x1ffeat: add status command",
            "bbb222\x1f1700003600\x1f2023-11-14T23:13:20+00:00\x1ffix(cli): handle empty tag",
            "ccc333\x1f1700007200\x1f2023-11-15T00:13:20+00:00\x1fperf: speed up log parsing",
            "ddd444\x1f1700010800\x1f2023-11-15T01:13:20+00:00\x1fdocs: update README",
            "eee555\x1f1700014400\x1f2023-11-15T02:13:20+00:00\x1fchore: bump lockfile",
            "fff666\x1f1700018000\x1f2023-11-15T03:13:20+00:00\x1fplain commit message",
            "",
            "malformed-line",
            "ggg777\x1fnot-an-int\x1f2023-11-15T04:13:20+00:00\x1ffix: bad epoch",
        ]
    )
    parsed = parse_commits(log_output)
    assert [c["sha"] for c in parsed] == [
        "aaa111",
        "bbb222",
        "ccc333",
        "ddd444",
        "eee555",
        "fff666",
    ]
    assert [c["commit_type"] for c in parsed] == [
        "feat",
        "fix",
        "perf",
        "docs",
        "chore",
        "other",
    ]
    assert parsed[1]["subject"] == "fix(cli): handle empty tag"
    assert parsed[1]["epoch"] == 1700003600


def test_compute_oldest_verified_fix_missing_returns_oldest_or_none() -> None:
    now_epoch = 1700086400.0
    commits = [
        {
            "sha": "feat1",
            "epoch": int(now_epoch - 3 * 86400),
            "date": "2023-11-12T22:13:20+00:00",
            "subject": "feat: older feature",
        },
        {
            "sha": "fix_new",
            "epoch": int(now_epoch - 12 * 3600),
            "date": "2023-11-15T10:13:20+00:00",
            "subject": "fix: newer fix",
        },
        {
            "sha": "fix_old",
            "epoch": int(now_epoch - 36 * 3600),
            "date": "2023-11-14T10:13:20+00:00",
            "subject": "fix(cli): oldest fix",
        },
    ]
    oldest = compute_oldest_verified_fix_missing(commits, now_epoch=now_epoch)
    assert oldest == {
        "sha": "fix_old",
        "date": "2023-11-14T10:13:20+00:00",
        "subject": "fix(cli): oldest fix",
        "age_hours": 36.0,
        "age_days": 1.5,
        "provenance": "conventional_commit_heuristic",
    }

    non_fix = [
        {
            "sha": "docs1",
            "epoch": int(now_epoch - 3600),
            "date": "2023-11-15T21:13:20+00:00",
            "subject": "docs: clarify usage",
        }
    ]
    assert compute_oldest_verified_fix_missing(non_fix, now_epoch=now_epoch) is None
    assert compute_oldest_verified_fix_missing([], now_epoch=now_epoch) is None


def test_compute_unreleased_user_facing_age() -> None:
    now_epoch = 1700086400.0
    empty = compute_unreleased_user_facing_age([], now_epoch=now_epoch)
    assert empty == {
        "count": 0,
        "oldest_sha": None,
        "oldest_date": None,
        "oldest_subject": None,
        "age_hours": 0.0,
        "age_days": 0.0,
    }

    commits = [
        {
            "sha": "docs1",
            "epoch": int(now_epoch - 10 * 86400),
            "date": "2023-11-05T22:13:20+00:00",
            "subject": "docs: very old doc",
        },
        {
            "sha": "chore1",
            "epoch": int(now_epoch - 9 * 86400),
            "date": "2023-11-06T22:13:20+00:00",
            "subject": "chore: very old chore",
        },
        {
            "sha": "perf1",
            "epoch": int(now_epoch - 2 * 86400),
            "date": "2023-11-13T22:13:20+00:00",
            "subject": "perf: faster parser",
        },
        {
            "sha": "feat1",
            "epoch": int(now_epoch - 1 * 86400),
            "date": "2023-11-14T22:13:20+00:00",
            "subject": "feat(core): new option",
        },
        {
            "sha": "fix1",
            "epoch": int(now_epoch - 6 * 3600),
            "date": "2023-11-15T16:13:20+00:00",
            "subject": "fix: edge case",
        },
    ]
    summary = compute_unreleased_user_facing_age(commits, now_epoch=now_epoch)
    assert summary == {
        "count": 3,
        "oldest_sha": "perf1",
        "oldest_date": "2023-11-13T22:13:20+00:00",
        "oldest_subject": "perf: faster parser",
        "age_hours": 48.0,
        "age_days": 2.0,
    }


def test_compute_readiness_and_blockers_states() -> None:
    ready = compute_readiness_and_blockers(
        is_dirty=False,
        pyproject_version="2.11.1",
        latest_tag="v2.11.1",
        ahead_by=0,
        oldest_fix_missing=None,
    )
    assert ready == {"ready": True, "verdict": "ready", "blockers": []}

    blocked = compute_readiness_and_blockers(
        is_dirty=True,
        pyproject_version="2.12.0",
        latest_tag="v2.11.1",
        ahead_by=3,
        oldest_fix_missing={
            "sha": "abc123",
            "subject": "fix: crash on empty input",
        },
    )
    assert blocked["ready"] is False
    assert any("uncommitted changes" in b for b in blocked["blockers"])
    assert any("Version mismatch" in b for b in blocked["blockers"])
    assert any("ahead of latest tag by 3" in b for b in blocked["blockers"])
    assert any("Unreleased fix commit present: abc123" in b for b in blocked["blockers"])

    missing_tag = compute_readiness_and_blockers(
        is_dirty=False,
        pyproject_version="2.11.1",
        latest_tag=None,
        ahead_by=None,
        oldest_fix_missing=None,
    )
    assert missing_tag["ready"] is False
    assert any("No release tag found" in b for b in missing_tag["blockers"])


def test_compute_artifact_identity_aligned_and_ahead() -> None:
    aligned = compute_artifact_identity(
        head_sha="abc123",
        pyproject_version="2.11.1",
        branch="main",
        latest_tag="v2.11.1",
        tag_commit_sha="abc123",
        ahead_by=0,
        behind_by=0,
    )
    assert aligned["aligned"] is True
    assert aligned["is_ahead"] is False
    assert aligned["internal"]["pyproject_version"] == "2.11.1"
    assert aligned["public"]["latest_tag"] == "v2.11.1"

    ahead = compute_artifact_identity(
        head_sha="def456",
        pyproject_version="2.11.1",
        branch="feature/status",
        latest_tag="v2.11.1",
        tag_commit_sha="abc123",
        ahead_by=2,
        behind_by=0,
    )
    assert ahead["aligned"] is False
    assert ahead["is_ahead"] is True
    assert ahead["ahead_by"] == 2
    assert ahead["internal"]["head_sha"] == "def456"
    assert ahead["public"]["tag_commit_sha"] == "abc123"


def test_collect_and_cli_json_and_output_file(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _init_temp_repo(tmp_path, version="2.11.1", tag="v2.11.1")
    (repo / "notes.txt").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "notes.txt")
    _git(repo, "commit", "-m", "fix(cli): emit release train status")

    output_file = tmp_path / "report.json"
    exit_code = main(
        [
            "--repo-root",
            str(repo),
            "--json",
            "--output",
            str(output_file),
        ]
    )
    assert exit_code == 1

    stdout = capsys.readouterr().out
    payload = json.loads(stdout)
    assert output_file.is_file()
    assert json.loads(output_file.read_text(encoding="utf-8")) == payload

    required_keys = {
        "oldest_verified_fix_missing",
        "unreleased_user_facing_age",
        "readiness_and_blockers",
        "artifact_identity",
    }
    assert required_keys.issubset(payload.keys())
    assert payload["latest_tag"] == "v2.11.1"
    assert payload["commits_since_tag_count"] == 1
    assert payload["oldest_verified_fix_missing"]["subject"] == "fix(cli): emit release train status"
    assert payload["unreleased_user_facing_age"]["count"] == 1
    assert payload["readiness_and_blockers"]["ready"] is False
    assert payload["artifact_identity"]["is_ahead"] is True

    allow_rc = main(["--repo-root", str(repo), "--json", "--allow-not-ready"])
    assert allow_rc == 0
    capsys.readouterr()

    always_zero_rc = main(["--repo-root", str(repo), "--json", "--always-exit-zero"])
    assert always_zero_rc == 0
    capsys.readouterr()

    direct = collect_release_train_status(repo)
    assert direct["latest_tag"] == "v2.11.1"
    assert direct["artifact_identity"]["aligned"] is False
    assert build_release_train_status is collect_release_train_status


def test_missing_base_ref_fails_closed(tmp_path: Path) -> None:
    repo = _init_temp_repo(tmp_path, version="2.11.0", tag="v2.11.0")
    status = collect_release_train_status(repo, base_ref="refs/heads/does-not-exist")
    assert status["readiness_and_blockers"]["ready"] is False
    assert any(
        "base_ref" in b for b in status["readiness_and_blockers"]["blockers"]
    )


def test_behind_by_blocks_readiness() -> None:
    res = compute_readiness_and_blockers(
        is_dirty=False,
        pyproject_version="2.11.0",
        latest_tag="v2.11.0",
        ahead_by=0,
        behind_by=1,
        oldest_fix_missing=None,
    )
    assert res["ready"] is False
    assert any("behind" in b.lower() for b in res["blockers"])


def test_failed_git_status_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fractalpus.release_train as rt

    repo = _init_temp_repo(tmp_path, version="2.11.0", tag="v2.11.0")
    orig_run_git = rt._run_git

    def fake_run_git(repo_root: Path, args: list[str], *, timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["status", "--porcelain"]:
            return subprocess.CompletedProcess(args, 128, "", "fatal: status failed")
        return orig_run_git(repo_root, args, timeout=timeout)

    monkeypatch.setattr(rt, "_run_git", fake_run_git)
    status = collect_release_train_status(repo)
    assert status["readiness_and_blockers"]["ready"] is False
    assert any(
        "working tree status" in b.lower()
        for b in status["readiness_and_blockers"]["blockers"]
    )


def test_failed_rev_list_and_log_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fractalpus.release_train as rt

    repo = _init_temp_repo(tmp_path, version="2.11.0", tag="v2.11.0")
    orig_run_git = rt._run_git

    def fake_run_git(repo_root: Path, args: list[str], *, timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
        if args[0] in ("rev-list", "log"):
            return subprocess.CompletedProcess(args, 128, "", f"fatal: {args[0]} failed")
        return orig_run_git(repo_root, args, timeout=timeout)

    monkeypatch.setattr(rt, "_run_git", fake_run_git)
    status = collect_release_train_status(repo)
    assert status["readiness_and_blockers"]["ready"] is False
    blockers_text = " ".join(status["readiness_and_blockers"]["blockers"]).lower()
    assert "ahead_by" in blockers_text
    assert "behind_by" in blockers_text
    assert "commit log" in blockers_text


def test_annotated_tag_matches_commit_sha(tmp_path: Path) -> None:
    repo = _init_temp_repo(tmp_path, version="2.11.0", tag="v2.11.0")
    status = collect_release_train_status(repo, base_ref="v2.11.0", latest_tag="v2.11.0")
    identity = status["artifact_identity"]
    assert identity["aligned"] is True
    assert identity["internal"]["head_sha"] == identity["public"]["tag_commit_sha"]
    assert status["readiness_and_blockers"]["ready"] is True


def test_non_semver_tag_ignored_in_baseline_discovery(tmp_path: Path) -> None:
    repo = _init_temp_repo(tmp_path, version="2.11.0", tag="v2.11.0")
    (repo / "notes.txt").write_text("hi\n", encoding="utf-8")
    _git(repo, "add", "notes.txt")
    _git(repo, "commit", "-m", "chore: internal checkpoint")
    _git(repo, "tag", "-a", "nightly-2026-12-21", "-m", "non-semver tag")

    status = collect_release_train_status(repo)
    assert status["latest_tag"] == "v2.11.0"


def test_standalone_cli_subprocess_json(tmp_path: Path) -> None:
    repo = _init_temp_repo(tmp_path, version="2.11.0", tag="v2.11.0")
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from fractalpus.release_train import status_main; raise SystemExit(status_main(sys.argv[1:]))",
            "--repo-root",
            str(repo),
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["latest_tag"] == "v2.11.0"
    assert payload["artifact_identity"]["aligned"] is True
    assert payload["readiness_and_blockers"]["ready"] is True


def test_readiness_verdict_ready_and_blocked() -> None:
    ready = compute_readiness_and_blockers(
        is_dirty=False,
        pyproject_version="2.11.1",
        latest_tag="v2.11.1",
        ahead_by=0,
        oldest_fix_missing=None,
    )
    assert ready["ready"] is True
    assert ready["verdict"] == "ready"
    assert ready["blockers"] == []

    blocked = compute_readiness_and_blockers(
        is_dirty=True,
        pyproject_version="2.11.1",
        latest_tag="v2.11.1",
        ahead_by=0,
        oldest_fix_missing=None,
    )
    assert blocked["ready"] is False
    assert blocked["verdict"] == "blocked"
    assert len(blocked["blockers"]) >= 1


def test_target_version_flows_through_report_readiness_and_summary(tmp_path: Path) -> None:
    repo = _init_temp_repo(tmp_path, version="2.11.0", tag="v2.11.0")
    status = collect_release_train_status(repo, target_version="2.12.0")
    assert status["target_version"] == "2.12.0"
    assert status["readiness_and_blockers"]["target_version"] == "2.12.0"
    summary = _format_summary(status)
    assert "2.12.0" in summary


def test_compute_wheel_artifact_identity_cases(tmp_path: Path) -> None:
    import hashlib

    omitted = compute_wheel_artifact_identity()
    assert omitted["internal_wheels"] == []
    assert omitted["matches_public"] is None

    missing = compute_wheel_artifact_identity(wheel_dir=tmp_path / "does-not-exist")
    assert missing["internal_wheels"] == []
    assert missing["matches_public"] is None

    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    wheel_bytes = b"fake-wheel-contents-for-sha256-test"
    wheel_path = dist_dir / "demo-2.11.0-py3-none-any.whl"
    wheel_path.write_bytes(wheel_bytes)
    expected_sha = hashlib.sha256(wheel_bytes).hexdigest()

    matched = compute_wheel_artifact_identity(
        wheel_dir=dist_dir,
        public_wheel_sha256=expected_sha,
    )
    assert len(matched["internal_wheels"]) == 1
    assert matched["matches_public"] is True

    mismatched = compute_wheel_artifact_identity(
        wheel_dir=dist_dir,
        public_wheel_sha256="0" * 64,
    )
    assert len(mismatched["internal_wheels"]) == 1
    assert mismatched["matches_public"] is False


def test_collect_status_wheel_sha_mismatch_blocks(tmp_path: Path) -> None:
    repo = _init_temp_repo(tmp_path, version="2.11.0", tag="v2.11.0")
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    (dist_dir / "demo-2.11.0-py3-none-any.whl").write_bytes(b"actual-wheel-bytes")

    status = collect_release_train_status(
        repo,
        wheel_dir=dist_dir,
        public_wheel_sha256="f" * 64,
    )
    wheel_identity = status["artifact_identity"]["wheel"]
    assert wheel_identity["matches_public"] is False
    assert status["readiness_and_blockers"]["verdict"] == "blocked"
    assert status["readiness_and_blockers"]["ready"] is False
    assert len(status["readiness_and_blockers"]["blockers"]) >= 1


def test_tampered_immutable_manifest_blocks_and_exits_nonzero(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fractalpus.rsi.immutable_rails import build_sha256_manifest

    repo = _init_temp_repo(tmp_path, version="2.11.0", tag="v2.11.0")
    guard_file = repo / "hooks" / "guard_universal_safety.py"
    guard_file.parent.mkdir(parents=True, exist_ok=True)
    guard_file.write_text("# original guard\n", encoding="utf-8")

    manifest = build_sha256_manifest(repo, paths=["hooks/guard_universal_safety.py"])
    manifest_path = repo / ".ops" / "rsi" / "immutable_manifest.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    guard_file.write_text("# tampered guard\n", encoding="utf-8")

    status = collect_release_train_status(repo)
    assert status["readiness_and_blockers"]["verdict"] == "blocked"
    assert status["readiness_and_blockers"]["ready"] is False
    assert any(
        "immutable rail" in b.lower()
        for b in status["readiness_and_blockers"]["blockers"]
    )

    rc = main(["--repo-root", str(repo), "--json"])
    assert rc == 1
    capsys.readouterr()


def test_corrupt_immutable_manifest_blocks(tmp_path: Path) -> None:
    repo = _init_temp_repo(tmp_path, version="2.11.0", tag="v2.11.0")
    manifest_path = repo / ".ops" / "rsi" / "immutable_manifest.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text("{not valid json", encoding="utf-8")

    status = collect_release_train_status(repo)
    assert status["readiness_and_blockers"]["verdict"] == "blocked"
    assert status["readiness_and_blockers"]["ready"] is False
    assert any(
        "manifest" in b.lower()
        for b in status["readiness_and_blockers"]["blockers"]
    )


def test_immutable_rails_import_error_blocks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import builtins

    repo = _init_temp_repo(tmp_path, version="2.11.0", tag="v2.11.0")
    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "fractalpus.rsi.immutable_rails":
            raise ImportError("simulated missing immutable_rails")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    status = collect_release_train_status(repo)
    assert status["readiness_and_blockers"]["verdict"] == "blocked"
    assert status["readiness_and_blockers"]["ready"] is False
    assert any(
        "immutable_rails" in b.lower()
        for b in status["readiness_and_blockers"]["blockers"]
    )
