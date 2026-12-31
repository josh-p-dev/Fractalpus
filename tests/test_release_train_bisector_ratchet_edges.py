"""Behavioral edge-case tests for release-train regression bisector & monotonic ratchet gate."""

from __future__ import annotations

import math
import subprocess
from pathlib import Path

import pytest

from fractalpus.release_train.monotonic_ratchet_gate import run_monotonic_ratchet_gate
from fractalpus.release_train.regression_bisector import bisect_regression


def _init_linear_repo(tmp_path: Path) -> tuple[Path, str, str]:
    """Create a real 2-commit git repo and return `(repo_root, good_sha, bad_sha)`."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    target = repo / "app.txt"
    target.write_text("good\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.txt"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "good"], cwd=repo, check=True, capture_output=True)
    good_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()

    target.write_text("bad\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.txt"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "bad"], cwd=repo, check=True, capture_output=True)
    bad_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    return repo, good_sha, bad_sha


@pytest.mark.parametrize(
    "bad_timeout",
    [math.nan, math.inf, -math.inf, 0, -1.5, True, "5"],
)
def test_bisect_regression_rejects_invalid_timeout_seconds(
    tmp_path: Path, bad_timeout: object
) -> None:
    witness = bisect_regression(
        tmp_path,
        good_ref="HEAD~1",
        bad_ref="HEAD",
        predicate=lambda _wt: True,
        timeout_seconds=bad_timeout,  # type: ignore[arg-type]
    )
    assert witness.ok is False
    assert witness.found is False
    assert "timeout_seconds" in witness.error


@pytest.mark.parametrize(
    "bad_return",
    [
        (True,),
        (True, 0, "extra"),
        ("yes", 0),
        (True, True),
        (True, math.nan),
        (True, 1.5),
    ],
)
def test_bisect_regression_fails_closed_on_malformed_predicate_tuple(
    tmp_path: Path, bad_return: tuple[object, ...]
) -> None:
    repo, good_sha, bad_sha = _init_linear_repo(tmp_path)
    witness = bisect_regression(
        repo,
        good_ref=good_sha,
        bad_ref=bad_sha,
        predicate=lambda _wt: bad_return,  # type: ignore[return-value]
    )
    assert witness.ok is False
    assert witness.found is False
    assert witness.worktree_cleaned is True
    assert "ValueError" in witness.error


def test_ratchet_gate_fails_closed_on_bare_string_violations(tmp_path: Path) -> None:
    result = run_monotonic_ratchet_gate(
        tmp_path,
        unwired_modules="fractalpus/new_unwired.py",  # type: ignore[arg-type]
        ghost_hands_bypass_violations="subprocess_bypass",  # type: ignore[arg-type]
    )
    assert result.ok is False
    assert result.passed is False
    assert "unwired_new_module_regression" in result.failures
    assert "ghost_hands_shortcut_bypass" in result.failures
    assert result.checks["unwired_modules"]["items"] == ["fractalpus/new_unwired.py"]
    assert result.checks["ghost_hands_bypass"]["items"] == ["subprocess_bypass"]


def test_ratchet_gate_fails_closed_on_corrupt_discovered_crucible_receipt(
    tmp_path: Path,
) -> None:
    receipt_path = tmp_path / ".ops" / "release_train" / "crucible_receipt.json"
    receipt_path.parent.mkdir(parents=True)
    receipt_path.write_text("{not-valid-json", encoding="utf-8")

    result = run_monotonic_ratchet_gate(tmp_path)
    assert result.ok is False
    assert result.passed is False
    assert "crucible_receipt_invalid" in result.failures
    assert result.checks["crucible"]["ok"] is False


def test_ratchet_gate_fails_closed_on_corrupt_discovered_activation_files(
    tmp_path: Path,
) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True)
    (ops / "organ_activation_audit.json").write_text("{broken", encoding="utf-8")
    (ops / "organ_activation_baseline.json").write_text("{broken", encoding="utf-8")

    result = run_monotonic_ratchet_gate(tmp_path)
    assert result.ok is False
    assert result.passed is False
    assert "organ_activation_current_invalid" in result.failures
    assert "organ_activation_baseline_invalid" in result.failures
    assert result.checks["organ_activation"]["ok"] is False


@pytest.mark.parametrize("bad_window", [math.nan, math.inf, -math.inf, -1, True])
def test_ratchet_gate_rejects_non_finite_or_invalid_window(
    tmp_path: Path, bad_window: object
) -> None:
    result = run_monotonic_ratchet_gate(
        tmp_path,
        degraded_window_seconds=bad_window,  # type: ignore[arg-type]
    )
    assert result.ok is False
    assert "invalid_degraded_window_seconds" in result.failures
