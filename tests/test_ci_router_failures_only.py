"""Unit tests for ``--failures-only`` filtering in ``scripts/ci_router.py``."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import ci_router  # noqa: E402


def _sample_report(
    pr_results: list[dict[str, Any]],
    *,
    wave: str = "wave-67c",
    all_merged: bool = False,
    l1_routes: list[dict[str, Any]] | None = None,
    l0_wakes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "wave": wave,
        "all_merged": all_merged,
        "pr_results": pr_results,
        "l1_routes": l1_routes if l1_routes is not None else [],
        "l0_wakes": l0_wakes if l0_wakes is not None else [],
    }


def test_filter_failures_only_all_green_returns_empty_pr_results() -> None:
    report = _sample_report(
        [
            {"pr": 101, "branch": "feat/a", "owner_l1": "l1_a", "status": "passing"},
            {"pr": 102, "branch": "feat/b", "owner_l1": "l1_b", "status": "merged"},
        ],
        all_merged=False,
        l1_routes=[{"target": "l1_a", "pr": 101}],
        l0_wakes=[{"reason": "wave_merged", "wave": "wave-67c"}],
    )

    filtered = ci_router.filter_failures_only(report)

    assert filtered["pr_results"] == []
    assert filtered["wave"] == "wave-67c"
    assert filtered["all_merged"] is False
    assert filtered["l1_routes"] == [{"target": "l1_a", "pr": 101}]
    assert filtered["l0_wakes"] == [{"reason": "wave_merged", "wave": "wave-67c"}]


def test_filter_failures_only_pending_only_kept() -> None:
    report = _sample_report(
        [
            {"pr": 201, "branch": "feat/p1", "owner_l1": "l1_p", "status": "pending"},
            {"pr": 202, "branch": "feat/p2", "owner_l1": "l1_p", "status": "PENDING"},
        ]
    )

    filtered = ci_router.filter_failures_only(report)

    assert [item["pr"] for item in filtered["pr_results"]] == [201, 202]


def test_filter_failures_only_failing_only_kept() -> None:
    report = _sample_report(
        [
            {"pr": 301, "branch": "feat/f1", "owner_l1": "l1_f", "status": "failing", "failing_count": 2},
            {"pr": 302, "branch": "feat/f2", "owner_l1": "l1_f", "status": "FAILING", "failing_count": 1},
        ]
    )

    filtered = ci_router.filter_failures_only(report)

    assert [item["pr"] for item in filtered["pr_results"]] == [301, 302]


def test_filter_failures_only_mixed_rollup_case_insensitive() -> None:
    report = _sample_report(
        [
            {"pr": 1, "branch": "b1", "owner_l1": "l1_a", "status": "passing"},
            {"pr": 2, "branch": "b2", "owner_l1": "l1_b", "status": "merged"},
            {"pr": 3, "branch": "b3", "owner_l1": "l1_c", "status": "Pending"},
            {"pr": 4, "branch": "b4", "owner_l1": "l1_d", "status": "FAILING", "failing_count": 1},
            {"pr": 5, "branch": "b5", "owner_l1": "l1_e", "status": "PASSING"},
        ]
    )

    filtered = ci_router.filter_failures_only(report)

    assert [item["pr"] for item in filtered["pr_results"]] == [3, 4]
    # Original report is not mutated.
    assert len(report["pr_results"]) == 5


def test_cli_failures_only_json(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    sample = _sample_report(
        [
            {"pr": 10, "branch": "feat/ok", "owner_l1": "l1_a", "status": "passing"},
            {"pr": 11, "branch": "feat/merged", "owner_l1": "l1_b", "status": "merged"},
            {"pr": 12, "branch": "feat/wait", "owner_l1": "l1_c", "status": "pending"},
            {"pr": 13, "branch": "feat/bad", "owner_l1": "l1_d", "status": "failing", "failing_count": 1},
        ],
        all_merged=False,
        l1_routes=[{"target": "l1_d", "pr": 13}],
        l0_wakes=[
            {"reason": "two_strike_escalation", "pr": 13, "check": "pytest", "strike_count": 2},
        ],
    )
    monkeypatch.setattr(ci_router, "route_wave_ci", lambda *args, **kwargs: sample)

    exit_code = ci_router.main(["--pr", "10:l1_a", "--failures-only"])
    out = capsys.readouterr().out
    parsed = json.loads(out)

    assert exit_code == 0
    assert parsed["wave"] == "wave-67c"
    assert parsed["all_merged"] is False
    assert parsed["l1_routes"] == [{"target": "l1_d", "pr": 13}]
    assert parsed["l0_wakes"] == sample["l0_wakes"]
    assert [item["pr"] for item in parsed["pr_results"]] == [12, 13]


def test_cli_failures_only_summary(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    sample = _sample_report(
        [
            {"pr": 20, "branch": "feat/ok", "owner_l1": "l1_a", "status": "passing"},
            {"pr": 21, "branch": "feat/merged", "owner_l1": "l1_b", "status": "merged"},
            {"pr": 22, "branch": "feat/wait", "owner_l1": "l1_c", "status": "pending"},
            {"pr": 23, "branch": "feat/bad", "owner_l1": "l1_d", "status": "failing", "failing_count": 2},
        ],
        all_merged=False,
        l1_routes=[{"target": "l1_d", "pr": 23}],
        l0_wakes=[
            {"reason": "two_strike_escalation", "pr": 23, "check": "pytest", "strike_count": 2},
        ],
    )
    monkeypatch.setattr(ci_router, "route_wave_ci", lambda *args, **kwargs: sample)

    exit_code = ci_router.main(["--pr", "20:l1_a", "--failures-only", "--summary"])
    out = capsys.readouterr().out

    assert exit_code == 0
    assert "wave=wave-67c total=2 merged=0 passing=0 pending=1 failing=1" in out
    assert "PR #20" not in out
    assert "PR #21" not in out
    assert "PR #22 [pending]" in out
    assert "PR #23 [failing]" in out
    assert "WAKE [two_strike_escalation] PR #23 check=pytest strikes=2" in out


def test_cli_default_without_failures_only_unchanged(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sample = _sample_report(
        [
            {"pr": 30, "branch": "feat/ok", "owner_l1": "l1_a", "status": "passing"},
            {"pr": 31, "branch": "feat/merged", "owner_l1": "l1_b", "status": "merged"},
            {"pr": 32, "branch": "feat/wait", "owner_l1": "l1_c", "status": "pending"},
            {"pr": 33, "branch": "feat/bad", "owner_l1": "l1_d", "status": "failing", "failing_count": 1},
        ],
    )
    monkeypatch.setattr(ci_router, "route_wave_ci", lambda *args, **kwargs: sample)

    exit_code_json = ci_router.main(["--pr", "30:l1_a"])
    parsed = json.loads(capsys.readouterr().out)
    assert exit_code_json == 0
    assert [item["pr"] for item in parsed["pr_results"]] == [30, 31, 32, 33]

    exit_code_summary = ci_router.main(["--pr", "30:l1_a", "--summary"])
    summary_out = capsys.readouterr().out
    assert exit_code_summary == 0
    assert "total=4 merged=1 passing=1 pending=1 failing=1" in summary_out
    assert "PR #30 [passing]" in summary_out
    assert "PR #31 [merged]" in summary_out
    assert "PR #32 [pending]" in summary_out
    assert "PR #33 [failing]" in summary_out
