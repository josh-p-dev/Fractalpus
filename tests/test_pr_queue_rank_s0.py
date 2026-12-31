"""Behavioral and parity tests for Pure-Blood S0 `pr_queue_rank_s0` bridge."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from fractalpus.merge_train_cells.native_queue_rank_bridge import (
    globs_overlap,
    rank_pr_queue,
)
from fractalpus.merge_train_cells.train_runner import rank_merge_train_queue


def test_priority_ranking_orders_by_ci_priority_risk_age_and_pr_number() -> None:
    prs = [
        {"pr_number": 10, "priority": 5, "age_seconds": 100, "ci_green": False, "risk_score": 1, "files": ["a.py"]},
        {"pr_number": 20, "priority": 1, "age_seconds": 100, "ci_green": True, "risk_score": 5, "files": ["b.py"]},
        {"pr_number": 30, "priority": 5, "age_seconds": 100, "ci_green": True, "risk_score": 2, "files": ["c.py"]},
        {"pr_number": 40, "priority": 5, "age_seconds": 200, "ci_green": True, "risk_score": 1, "files": ["d.py"]},
        {"pr_number": 5, "priority": 5, "age_seconds": 200, "ci_green": True, "risk_score": 1, "files": ["e.py"]},
    ]
    resp = rank_pr_queue(prs, prefer_native=False)
    assert resp["ok"] is True
    assert resp["backend"] == "python_fallback"
    assert resp["ranked_order"] == [5, 40, 30, 20, 10]
    assert resp["selected"] == [5, 40, 30, 20, 10]
    assert resp["deferred"] == []
    assert resp["waves"] == [[5, 40, 30, 20, 10]]


def test_disjoint_wave_packing_defers_overlapping_prs_with_sorted_unique_overlaps() -> None:
    prs = [
        {"pr_number": 1, "priority": 10, "age_seconds": 10, "ci_green": True, "risk_score": 0, "files": ["src/core.py", "src/util.py"]},
        {"pr_number": 2, "priority": 5, "age_seconds": 10, "ci_green": True, "risk_score": 0, "files": ["src/util.py", "src/core.py", "src/core.py"]},
        {"pr_number": 3, "priority": 5, "age_seconds": 10, "ci_green": True, "risk_score": 0, "files": ["docs/readme.md"]},
        {"pr_number": 4, "priority": 1, "age_seconds": 10, "ci_green": True, "risk_score": 0, "files": ["src/*.py"]},
    ]
    resp = rank_pr_queue(prs, prefer_native=False)
    assert resp["ok"] is True
    assert resp["selected"] == [1, 3]
    assert resp["waves"] == [[1, 3], [2], [4]]
    assert resp["deferred"] == [
        {"pr_number": 2, "overlap": ["src/core.py", "src/util.py"]},
        {"pr_number": 4, "overlap": ["src/*.py"]},
    ]


def test_glob_overlap_handles_wildcards_and_backslash_normalization() -> None:
    assert globs_overlap("src/a.py", "src/a.py") is True
    assert globs_overlap("src/a.py", "src/b.py") is False
    assert globs_overlap("src/*.py", "src/foo.py") is True
    assert globs_overlap("src\\foo.py", "src/foo.py") is True
    assert globs_overlap("src/?.py", "src/x.py") is True
    assert globs_overlap("src/?.py", "src/xy.py") is False
    assert globs_overlap("src/**", "src/deep/nested/file.blood") is True
    assert globs_overlap("src/*.py", "tests/*.py") is False


def test_train_runner_live_caller_wiring_matches_bridge() -> None:
    prs = [
        {"pr_number": 7, "priority": 2, "age_seconds": 50, "ci_green": True, "risk_score": 0, "files": ["a.py"]},
        {"pr_number": 8, "priority": 1, "age_seconds": 50, "ci_green": True, "risk_score": 0, "files": ["b.py"]},
    ]
    res = rank_merge_train_queue(prs, prefer_native=False)
    assert res["ok"] is True
    assert res["selected"] == [7, 8]


def test_empty_input_returns_empty_valid_response() -> None:
    res = rank_pr_queue([], prefer_native=False)
    assert res["ok"] is True
    assert res["ranked_order"] == []
    assert res["selected"] == []
    assert res["deferred"] == []
    assert res["waves"] == []


def test_native_binary_env_override_falls_back_gracefully_on_bad_output(tmp_path: Path, monkeypatch) -> None:
    fake_script = tmp_path / ("fake_rank.py" if sys.platform != "win32" else "fake_rank.cmd")
    if sys.platform == "win32":
        fake_script.write_text("@echo off\r\necho not-json\r\n", encoding="utf-8")
    else:
        fake_script.write_text("#!/bin/sh\necho not-json\n", encoding="utf-8")
        fake_script.chmod(0o755)
    monkeypatch.setenv("PR_QUEUE_RANK_S0_BIN", str(fake_script))
    res = rank_pr_queue(
        [{"pr_number": 42, "priority": 1, "age_seconds": 0, "ci_green": True, "risk_score": 0, "files": ["x.py"]}],
        prefer_native=True,
    )
    assert res["ok"] is True
    assert res["backend"] == "python_fallback"
    assert res["selected"] == [42]


def test_native_binary_env_override_uses_valid_json_response(tmp_path: Path, monkeypatch) -> None:
    expected = {
        "ok": True,
        "backend": "blood_s0",
        "ranked_order": [99],
        "selected": [99],
        "deferred": [],
        "waves": [[99]],
        "error": "",
        "error_code": "",
    }
    if sys.platform == "win32":
        fake_script = tmp_path / "good_rank.cmd"
        fake_script.write_text(f"@echo off\r\necho {json.dumps(expected)}\r\n", encoding="utf-8")
    else:
        fake_script = tmp_path / "good_rank.sh"
        fake_script.write_text(f"#!/bin/sh\nprintf '%s\\n' '{json.dumps(expected)}'\n", encoding="utf-8")
        fake_script.chmod(0o755)
    monkeypatch.setenv("PR_QUEUE_RANK_S0_BIN", str(fake_script))
    res = rank_pr_queue(
        [{"pr_number": 99, "priority": 1, "age_seconds": 0, "ci_green": True, "risk_score": 0, "files": ["x.py"]}],
        prefer_native=True,
    )
    assert res == expected
