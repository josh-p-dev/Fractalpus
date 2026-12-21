"""Unit tests for --baseline elegance delta scoring in fractalpus.ci_local."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus import ci_local


def _base_elegance(score: int = 90) -> dict[str, Any]:
    return {
        "elegance_score": score,
        "p1_count": 0,
        "p2_count": 2,
        "files_checked": 1,
        "strict": False,
        "ok": True,
    }


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(repo), check=True, capture_output=True, text=True)


def test_format_elegance_delta_signs() -> None:
    assert ci_local.format_elegance_delta(5) == "+5"
    assert ci_local.format_elegance_delta(-10) == "-10"
    assert ci_local.format_elegance_delta(0) == "0"


def test_github_summary_backward_compatible_without_baseline() -> None:
    data = {
        "base_ref": "origin/main",
        "changed_files": ["a.py"],
        "pytest_targets": ["tests/test_a.py"],
        "full_matrix_required": False,
        "elegance": _base_elegance(95),
    }
    md = ci_local.format_github_step_summary(data)
    assert "| Elegance (warn) |" in md
    assert "Delta" not in md


@pytest.mark.parametrize(
    ("baseline_score", "current_score", "expected_delta", "expected_str"),
    [
        (80, 95, 15, "+15"),
        (95, 80, -15, "-15"),
        (90, 90, 0, "0"),
    ],
)
def test_baseline_from_json_file_deltas(
    tmp_path: Path,
    baseline_score: int,
    current_score: int,
    expected_delta: int,
    expected_str: str,
) -> None:
    baseline_file = tmp_path / "baseline.json"
    baseline_file.write_text(
        json.dumps({"elegance": {"elegance_score": baseline_score}}),
        encoding="utf-8",
    )
    info = ci_local.load_elegance_baseline(tmp_path, str(baseline_file))
    assert info["kind"] == "json"
    assert info["elegance_score"] == baseline_score

    updated = ci_local.apply_elegance_baseline(_base_elegance(current_score), info)
    assert updated["baseline_score"] == baseline_score
    assert updated["delta"] == expected_delta
    assert updated["delta_str"] == expected_str


def test_baseline_missing_ref_or_file_fails_soft(tmp_path: Path) -> None:
    info = ci_local.load_elegance_baseline(tmp_path, "nonexistent-ref-xyz")
    assert info["elegance_score"] is None
    assert "error" in info

    updated = ci_local.apply_elegance_baseline(_base_elegance(90), info)
    assert updated["delta"] is None
    assert updated["delta_str"] == "n/a"


def test_baseline_from_git_ref(tmp_path: Path) -> None:
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test")
    mod = tmp_path / "sample.py"
    mod.write_text('def ok():\n    """Return one."""\n    return 1\n', encoding="utf-8")
    _git(tmp_path, "add", "sample.py")
    _git(tmp_path, "commit", "-m", "initial")

    info = ci_local.load_elegance_baseline(tmp_path, "HEAD", ["sample.py"])
    assert info["kind"] == "git_ref"
    assert info["elegance_score"] == 100
    assert info["files_checked"] == 1


def test_github_summary_includes_delta_table() -> None:
    el = ci_local.apply_elegance_baseline(
        _base_elegance(95),
        {"source": "origin/main", "kind": "git_ref", "elegance_score": 90},
    )
    data = {
        "base_ref": "origin/main",
        "changed_files": ["fractalpus/ci_local.py"],
        "selected_tests": ["tests/test_w33b_ci_local_delta.py"],
        "fallback_full_suite": False,
        "elegance": el,
    }
    md = ci_local.format_github_step_summary(data)
    assert "| Metric | Current | Baseline | Delta |" in md
    assert "| Elegance score | 95 | 90 | `+5` |" in md
    assert "origin/main" in md
