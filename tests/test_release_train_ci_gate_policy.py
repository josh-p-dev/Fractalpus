"""Behavioral tests for fail-closed release_train ci_gate and policy validation."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.release_train import ci_gate
from fractalpus.release_train.ci_gate import CIStatus, check_ci_status
from fractalpus.release_train.policy import ReleaseTrainPolicy, load_policy


def _fake_gh_proc(stdout: str, *, returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["gh", "api"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def _patch_head(monkeypatch: pytest.MonkeyPatch, sha: str = "abc123def456") -> None:
    monkeypatch.setattr(ci_gate, "get_head_sha", lambda repo_root, branch="HEAD": sha)


def test_check_ci_status_green_runs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_head(monkeypatch)
    payload = {
        "check_runs": [
            {"status": "completed", "conclusion": "success"},
            {"status": "completed", "conclusion": "neutral"},
            {"status": "completed", "conclusion": "skipped"},
        ]
    }
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: _fake_gh_proc(json.dumps(payload)))

    res = check_ci_status(tmp_path, github_repo="org/repo")
    assert res.green is True
    assert res.state == "success"
    assert res.checks_total == 3
    assert res.checks_failed == 0


def test_check_ci_status_empty_and_missing_check_runs_fail_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_head(monkeypatch)

    monkeypatch.setattr(
        subprocess, "run", lambda *a, **kw: _fake_gh_proc(json.dumps({"check_runs": []}))
    )
    empty = check_ci_status(tmp_path, github_repo="org/repo")
    assert empty.green is False
    assert empty.state == "pending"

    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: _fake_gh_proc(json.dumps({})))
    missing = check_ci_status(tmp_path, github_repo="org/repo")
    assert missing.green is False
    assert missing.state == "error"


def test_check_ci_status_malformed_non_dict_entry_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_head(monkeypatch)
    payload = {
        "check_runs": [
            {"status": "completed", "conclusion": "success"},
            "not-a-dict",
        ]
    }
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: _fake_gh_proc(json.dumps(payload)))

    res = check_ci_status(tmp_path, github_repo="org/repo")
    assert res.green is False
    assert res.state == "error"


@pytest.mark.parametrize(
    ("run", "expected_state"),
    [
        ({"status": "in_progress", "conclusion": None}, "pending"),
        ({"status": "completed", "conclusion": "failure"}, "failure"),
        ({"status": "completed", "conclusion": "cancelled"}, "failure"),
        ({"status": "completed", "conclusion": "timed_out"}, "failure"),
        ({"status": "completed", "conclusion": ""}, "failure"),
    ],
)
def test_check_ci_status_non_green_runs_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    run: dict[str, Any],
    expected_state: str,
) -> None:
    _patch_head(monkeypatch)
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **kw: _fake_gh_proc(json.dumps({"check_runs": [run]}))
    )

    res = check_ci_status(tmp_path, github_repo="org/repo")
    assert res.green is False
    assert res.state == expected_state


@pytest.mark.parametrize("raw_stdout", ["not-json", "[1, 2, 3]"])
def test_check_ci_status_invalid_or_non_dict_json_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw_stdout: str
) -> None:
    _patch_head(monkeypatch)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: _fake_gh_proc(raw_stdout))

    res = check_ci_status(tmp_path, github_repo="org/repo")
    assert res.green is False
    assert res.state == "error"


def test_check_ci_status_provider_bad_return_and_exception_fail_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_head(monkeypatch)

    bad_return = check_ci_status(
        tmp_path, provider=lambda root, sha: {"green": True}  # type: ignore[return-value]
    )
    assert isinstance(bad_return, CIStatus)
    assert bad_return.green is False
    assert bad_return.state == "error"

    def _boom(root: Path, sha: str) -> CIStatus:
        raise RuntimeError("provider exploded")

    raised = check_ci_status(tmp_path, provider=_boom)
    assert isinstance(raised, CIStatus)
    assert raised.green is False
    assert raised.state == "error"
    assert "RuntimeError" in raised.detail


def test_load_policy_defaults_and_valid_overrides(tmp_path: Path) -> None:
    policy = load_policy(tmp_path)
    assert isinstance(policy, ReleaseTrainPolicy)
    assert isinstance(policy.enabled, bool)
    assert policy.min_commits >= 1
    assert policy.cooldown_seconds >= 0

    overridden = load_policy(
        tmp_path,
        overrides={
            "enabled": False,
            "min_commits": 3,
            "cooldown_seconds": 30,
            "branch": "release",
            "tag_prefix": "v",
            "github_repo": "org/repo",
        },
    )
    assert overridden.enabled is False
    assert overridden.min_commits == 3
    assert overridden.cooldown_seconds == 30
    assert overridden.branch == "release"
    assert overridden.github_repo == "org/repo"


@pytest.mark.parametrize(
    "overrides",
    [
        {"enabled": "true"},
        {"require_ci_green": 1},
        {"min_commits": True},
        {"min_commits": "2"},
        {"min_commits": 0},
        {"cooldown_seconds": -1},
        {"unknown_field": True},
    ],
)
def test_load_policy_rejects_malformed_overrides(
    tmp_path: Path, overrides: dict[str, Any]
) -> None:
    with pytest.raises(ValueError):
        load_policy(tmp_path, overrides=overrides)


def test_load_policy_rejects_non_dict_section_and_malformed_json(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    cfg_path = ops_dir / "fractalpus.json"

    cfg_path.write_text(json.dumps({"release_train": ["not", "a", "dict"]}), encoding="utf-8")
    with pytest.raises(ValueError, match="release_train"):
        load_policy(tmp_path)

    cfg_path.write_text("{broken json", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid JSON"):
        load_policy(tmp_path)
