from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import ci_router  # noqa: E402


def test_wave_routing_summary_vs_json(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    sample_report = {
        "wave": "w59b",
        "pr_results": [
            {"pr": 912, "status": "passing", "owner_l1": "l1-a", "branch": "feat/w59b"},
        ],
        "l1_routes": [],
        "l0_wakes": [],
        "all_merged": False,
    }
    monkeypatch.setattr(ci_router, "route_wave_ci", lambda manifest, state, repo=None, timeout=30: sample_report)

    rc_json = ci_router.main(["--pr", "912:feat/w59b:l1-a"])
    out_json = capsys.readouterr().out
    assert rc_json == 0
    assert json.loads(out_json) == sample_report

    rc_sum = ci_router.main(["--pr", "912:feat/w59b:l1-a", "--summary"])
    out_sum = capsys.readouterr().out.strip()
    assert rc_sum == 0
    assert len(out_sum.splitlines()) == 1
    assert len(out_sum.encode("utf-8")) < 2048
    sum_payload = json.loads(out_sum)
    assert sum_payload["wave"] in {"default-wave", "w59b"}
    assert sum_payload["total"] == 1
    assert sum_payload["passing"] == 1
    assert sum_payload["pr_results"][0]["pr"] == 912
    assert sum_payload["pr_results"][0]["status"] == "passing"


def test_benchmark_triage_summary_vs_json(capsys: pytest.CaptureFixture[str]) -> None:
    rc_json = ci_router.main(["--benchmark-triage"])
    out_json = capsys.readouterr().out
    assert rc_json == 0
    payload = json.loads(out_json)
    assert payload["passed"] is True
    assert payload["total"] > 0

    rc_sum = ci_router.main(["--benchmark-triage", "--summary"])
    out_sum = capsys.readouterr().out.strip()
    assert rc_sum == 0
    assert len(out_sum.splitlines()) == 1
    assert len(out_sum.encode("utf-8")) < 2048
    sum_payload = json.loads(out_sum)
    assert sum_payload["mode"] == "benchmark-triage"
    assert sum_payload["passed"] is True
    assert sum_payload["total"] == payload["total"]
    assert sum_payload["correct"] == payload["correct"]
    assert "accuracy" in sum_payload
    assert "elapsed_seconds" in sum_payload


def test_triage_log_summary_vs_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log_file = tmp_path / "fail.log"
    log_file.write_text(
        "FAILED tests/test_ci_router.py::test_route_basic - AssertionError: assert 1 == 2\n",
        encoding="utf-8",
    )

    rc_json = ci_router.main(["--triage-log", str(log_file)])
    out_json = capsys.readouterr().out
    assert rc_json == 0
    payload = json.loads(out_json)
    assert payload["category"] == "python_unit_regression"

    rc_sum = ci_router.main(["--triage-log", str(log_file), "--summary"])
    out_sum = capsys.readouterr().out.strip()
    assert rc_sum == 0
    assert len(out_sum.splitlines()) == 1
    assert len(out_sum.encode("utf-8")) < 2048
    sum_payload = json.loads(out_sum)
    assert sum_payload["mode"] == "triage-log"
    assert sum_payload["category"] == payload["category"]
    assert sum_payload["confidence"] == payload["confidence"]


def test_select_tests_summary_vs_json_and_github_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    gh_out = tmp_path / "github_output.txt"

    rc_json = ci_router.main(
        [
            "--select-tests",
            "--repo-root",
            str(repo_root),
            "--changed-files",
            "tests/test_ci_router_summary.py",
        ]
    )
    out_json = capsys.readouterr().out
    assert rc_json == 0
    payload = json.loads(out_json)
    assert "full_matrix_required" in payload
    assert "pytest_targets" in payload

    rc_sum = ci_router.main(
        [
            "--select-tests",
            "--repo-root",
            str(repo_root),
            "--changed-files",
            "tests/test_ci_router_summary.py",
            "--summary",
            "--github-output",
            str(gh_out),
        ]
    )
    out_sum = capsys.readouterr().out.strip()
    assert rc_sum == 0
    assert len(out_sum.splitlines()) == 1
    assert len(out_sum.encode("utf-8")) < 2048
    sum_payload = json.loads(out_sum)
    expected_full = "true" if payload["full_matrix_required"] else "false"
    assert sum_payload["mode"] == "select-tests"
    assert sum_payload["full_matrix_required"] is payload["full_matrix_required"]
    assert sum_payload["targets"] == len(payload["pytest_targets"])
    assert sum_payload["changed"] == 1

    gh_text = gh_out.read_text(encoding="utf-8")
    assert f"full_matrix_required={expected_full}" in gh_text
    assert f"pytest_targets={' '.join(payload['pytest_targets'])}" in gh_text
