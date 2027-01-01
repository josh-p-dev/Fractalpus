"""Behavioral tests for fail-closed IntentDriftReceiptV1 and session_trigger wiring."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from fractalpus.recover_intent.intent_drift_receipt import (
    emit_intent_drift_receipt,
    verify_intent_drift_receipt,
)
from fractalpus.recover_intent.session_trigger import score_intent_drift


def _init_git_repo(repo: Path, files: dict[str, str] | None = None) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.com"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Test User"],
        check=True,
        capture_output=True,
    )
    for rel, content in (files or {}).items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", rel], check=True, capture_output=True)
    if files:
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-m", "initial commit"],
            check=True,
            capture_output=True,
        )


def _write_mission(repo: Path, data: dict[str, Any]) -> Path:
    mission_path = repo / ".ops" / "MISSION.json"
    mission_path.parent.mkdir(parents=True, exist_ok=True)
    mission_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return mission_path


def test_aligned_active_mission_with_committed_files(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"src/feature.py": "def run():\n    return True\n"})
    _write_mission(
        repo,
        {
            "status": "active",
            "scope_repo": "org/demo-repo",
            "superseded_by": None,
            "goals": [
                {
                    "goal_id": "g1",
                    "statement": "Ship feature module",
                    "paths": ["src/feature.py"],
                }
            ],
        },
    )

    receipt = emit_intent_drift_receipt(
        repo,
        expected_repo="org/demo-repo",
        git_ref="HEAD",
        verify_git=True,
    )
    assert receipt.ok is True
    assert receipt.verdict == "ALIGNED"
    assert receipt.drift_score == 0.0
    assert receipt.git_verified is True
    assert receipt.git_commit_sha
    assert receipt.matched_goals == ("g1",)
    assert receipt.missing_goals == ()
    assert receipt.unverified_goals == ()
    assert verify_intent_drift_receipt(receipt) is True
    assert verify_intent_drift_receipt(receipt.to_dict()) is True


def test_tampering_invalidates_receipt(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"src/a.py": "x = 1\n"})
    _write_mission(
        repo,
        {
            "status": "active",
            "scope_repo": "org/demo",
            "goals": [{"goal_id": "g1", "statement": "Ship a", "paths": ["src/a.py"]}],
        },
    )
    receipt = emit_intent_drift_receipt(repo, expected_repo="org/demo", git_ref="HEAD")
    assert verify_intent_drift_receipt(receipt) is True

    tampered = receipt.to_dict()
    tampered["verdict"] = "DRIFT_DETECTED"
    assert verify_intent_drift_receipt(tampered) is False

    tampered_score = receipt.to_dict()
    tampered_score["drift_score"] = 0.5
    assert verify_intent_drift_receipt(tampered_score) is False


def test_missing_mission_fails_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"README.md": "hello\n"})
    receipt = emit_intent_drift_receipt(repo, git_ref="HEAD")
    assert receipt.ok is False
    assert receipt.verdict == "FAIL_CLOSED"
    assert "mission_missing" in receipt.reasons
    assert verify_intent_drift_receipt(receipt) is True


def test_inactive_mission_fails_closed(tmp_path: Path) -> None:
    for status in ("completed", "paused"):
        repo = tmp_path / f"repo-{status}"
        _init_git_repo(repo, {"src/a.py": "x = 1\n"})
        _write_mission(
            repo,
            {
                "status": status,
                "scope_repo": "org/demo",
                "goals": [{"goal_id": "g1", "statement": "Ship a", "paths": ["src/a.py"]}],
            },
        )
        receipt = emit_intent_drift_receipt(repo, expected_repo="org/demo", git_ref="HEAD")
        assert receipt.ok is False
        assert receipt.verdict == "FAIL_CLOSED"
        assert f"mission_inactive:{status}" in receipt.reasons


def test_superseded_mission_fails_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"src/a.py": "x = 1\n"})
    _write_mission(
        repo,
        {
            "status": "active",
            "scope_repo": "org/demo",
            "superseded_by": "mission-v2",
            "goals": [{"goal_id": "g1", "statement": "Ship a", "paths": ["src/a.py"]}],
        },
    )
    receipt = emit_intent_drift_receipt(repo, expected_repo="org/demo", git_ref="HEAD")
    assert receipt.ok is False
    assert receipt.verdict == "FAIL_CLOSED"
    assert "mission_superseded" in receipt.reasons


def test_wrong_scope_repo_fails_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"src/a.py": "x = 1\n"})
    _write_mission(
        repo,
        {
            "status": "active",
            "scope_repo": "org/other-repo",
            "goals": [{"goal_id": "g1", "statement": "Ship a", "paths": ["src/a.py"]}],
        },
    )
    receipt = emit_intent_drift_receipt(repo, expected_repo="org/expected-repo", git_ref="HEAD")
    assert receipt.ok is False
    assert receipt.verdict == "FAIL_CLOSED"
    assert "scope_repo_mismatch" in receipt.reasons


def test_unverified_git_ref_and_non_git_dir_fail_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"src/a.py": "x = 1\n"})
    _write_mission(
        repo,
        {
            "status": "active",
            "scope_repo": "org/demo",
            "goals": [{"goal_id": "g1", "statement": "Ship a", "paths": ["src/a.py"]}],
        },
    )
    bad_ref = emit_intent_drift_receipt(
        repo, expected_repo="org/demo", git_ref="refs/heads/does-not-exist"
    )
    assert bad_ref.ok is False
    assert bad_ref.verdict == "FAIL_CLOSED"
    assert bad_ref.git_verified is False
    assert "git_ref_unverified" in bad_ref.reasons

    plain_dir = tmp_path / "not-a-repo"
    plain_dir.mkdir()
    _write_mission(
        plain_dir,
        {
            "status": "active",
            "scope_repo": "org/demo",
            "goals": [{"goal_id": "g1", "statement": "Ship a", "paths": ["src/a.py"]}],
        },
    )
    non_git = emit_intent_drift_receipt(plain_dir, expected_repo="org/demo", git_ref="HEAD")
    assert non_git.ok is False
    assert non_git.verdict == "FAIL_CLOSED"
    assert non_git.git_verified is False
    assert "git_ref_unverified" in non_git.reasons


def test_verify_git_false_fails_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"src/a.py": "x = 1\n"})
    _write_mission(
        repo,
        {
            "status": "active",
            "scope_repo": "org/demo",
            "goals": [{"goal_id": "g1", "statement": "Ship a", "paths": ["src/a.py"]}],
        },
    )
    receipt = emit_intent_drift_receipt(
        repo, expected_repo="org/demo", git_ref="HEAD", verify_git=False
    )
    assert receipt.ok is False
    assert receipt.verdict == "FAIL_CLOSED"
    assert receipt.git_verified is False
    assert "git_verification_skipped" in receipt.reasons


def test_unshipped_goal_detected_as_drift(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"src/shipped.py": "ok = True\n"})
    (repo / "src" / "untracked.py").write_text("pending = True\n", encoding="utf-8")
    _write_mission(
        repo,
        {
            "status": "active",
            "scope_repo": "org/demo",
            "goals": [
                {"goal_id": "g1", "statement": "Shipped", "paths": ["src/shipped.py"]},
                {"goal_id": "g2", "statement": "Untracked", "paths": ["src/untracked.py"]},
                {"goal_id": "g3", "statement": "Missing", "paths": ["src/missing.py"]},
            ],
        },
    )
    receipt = emit_intent_drift_receipt(repo, expected_repo="org/demo", git_ref="HEAD")
    assert receipt.ok is False
    assert receipt.verdict == "DRIFT_DETECTED"
    assert receipt.matched_goals == ("g1",)
    assert receipt.missing_goals == ("g2", "g3")
    assert verify_intent_drift_receipt(receipt) is True


def test_goal_without_paths_is_unverified(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"src/a.py": "x = 1\n"})
    _write_mission(
        repo,
        {
            "status": "active",
            "scope_repo": "org/demo",
            "goals": [{"goal_id": "g1", "statement": "Vague goal with no paths"}],
        },
    )
    receipt = emit_intent_drift_receipt(repo, expected_repo="org/demo", git_ref="HEAD")
    assert receipt.ok is False
    assert receipt.verdict == "DRIFT_DETECTED"
    assert receipt.unverified_goals == ("g1",)
    assert verify_intent_drift_receipt(receipt) is True


def test_score_intent_drift_wires_receipt(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"src/feature.py": "def ship():\n    return True\n"})
    _write_mission(
        repo,
        {
            "status": "active",
            "scope_repo": "org/demo-repo",
            "goals": [
                {
                    "goal_id": "g1",
                    "statement": "Ship feature",
                    "paths": ["src/feature.py"],
                }
            ],
        },
    )
    report = score_intent_drift(
        repo,
        emit_receipt=True,
        expected_repo="org/demo-repo",
        git_ref="HEAD",
    )
    assert report.drift_receipt is not None
    assert report.drift_receipt["verdict"] == "ALIGNED"
    assert verify_intent_drift_receipt(report.drift_receipt) is True
    assert report.to_dict()["drift_receipt"] == report.drift_receipt
