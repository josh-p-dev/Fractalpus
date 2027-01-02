"""Targeted tests for HYP-7C (#9611 / Epic #9607) ci_router strangler extraction."""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

from fractalpus.strangler_cells import ci_router_helpers

REPO_ROOT = Path(__file__).resolve().parent.parent
CI_ROUTER_PATH = REPO_ROOT / "scripts" / "ci_router.py"
HELPERS_PATH = REPO_ROOT / "fractalpus" / "strangler_cells" / "ci_router_helpers.py"


def _load_ci_router():
    spec = importlib.util.spec_from_file_location("ci_router_under_test", CI_ROUTER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_helpers_loc_ceiling_and_router_reduction():
    helpers_lines = HELPERS_PATH.read_text(encoding="utf-8").splitlines()
    router_lines = CI_ROUTER_PATH.read_text(encoding="utf-8").splitlines()
    assert len(helpers_lines) < 800, f"ci_router_helpers.py must be <800 LOC, got {len(helpers_lines)}"
    assert len(router_lines) < 3401, f"ci_router.py must shrink below 3401 LOC, got {len(router_lines)}"


def test_helpers_stdlib_and_hygiene():
    text = HELPERS_PATH.read_text(encoding="utf-8")
    assert "from datetime import UTC" not in text
    assert not re.search(r"\b(HARD_CAP_|MAX_WORKERS|MAX_TABS)\b", text)


def test_reexport_parity():
    router = _load_ci_router()
    for name in ci_router_helpers.__all__:
        assert hasattr(router, name), f"Missing re-export on scripts/ci_router.py: {name}"
        assert getattr(router, name) is getattr(ci_router_helpers, name)


def test_check_classification_and_pr_merged():
    assert ci_router_helpers.is_pr_merged({"state": "merged"}) is True
    assert ci_router_helpers.is_pr_merged({"state": "OPEN"}) is False

    buckets = ci_router_helpers.classify_checks(
        [
            {"name": "unit", "conclusion": "SUCCESS"},
            {"name": "lint", "conclusion": "FAILURE"},
            {"name": "build", "status": "IN_PROGRESS"},
        ]
    )
    assert len(buckets["passing"]) == 1
    assert len(buckets["failing"]) == 1
    assert len(buckets["pending"]) == 1


def test_extract_failure_excerpt_and_benchmark():
    assert ci_router_helpers.extract_failure_excerpt("") == "(no log output captured)"
    excerpt = ci_router_helpers.extract_failure_excerpt("ok\nAssertionError: boom\nexit code 1")
    assert "AssertionError: boom" in excerpt

    summary = ci_router_helpers.run_benchmark_triage()
    assert summary["passed"] is True
    assert summary["accuracy"] >= 0.90
    assert summary["total"] == len(ci_router_helpers._BENCHMARK_CASES)


def test_run_id_and_attempt_fingerprint():
    check = {
        "name": "ci/pytest",
        "detailsUrl": "https://github.com/org/repo/actions/runs/12345/job/67890",
    }
    assert ci_router_helpers._check_name(check) == "ci/pytest"
    assert ci_router_helpers._extract_run_id(check) == "12345"
    assert ci_router_helpers._attempt_fingerprint(check) == "run:12345:job:67890"


def test_formatting_and_filtering_helpers():
    report = {
        "wave": "w1",
        "all_merged": False,
        "pr_results": [
            {"pr": 1, "status": "passing", "owner_l1": "l1-a", "branch": "feat/a"},
            {"pr": 2, "status": "failing", "owner_l1": "l1-b", "branch": "feat/b", "failing_count": 1},
        ],
        "l1_routes": [{"pr": 2}],
        "l0_wakes": [],
    }
    filtered = ci_router_helpers.filter_failures_only(report)
    assert [item["pr"] for item in filtered["pr_results"]] == [2]

    text = ci_router_helpers.format_wave_summary(report)
    assert "wave=w1" in text
    assert "PR #2 [failing]" in text

    bench_line = ci_router_helpers.format_benchmark_triage_summary(
        {"passed": True, "correct": 18, "total": 18, "accuracy": 1.0, "elapsed_seconds": 0.01}
    )
    assert "passed=true" in bench_line

    triage_line = ci_router_helpers.format_triage_log_summary(
        {"category": "python_unit_regression", "confidence": 0.94, "pinpoint": "a.py:1"}
    )
    assert "category=python_unit_regression" in triage_line

    select_line = ci_router_helpers.format_select_tests_summary(
        {
            "full_matrix_required": False,
            "native_interop_required": False,
            "packaging_changed": False,
            "changed_files": ["a.py"],
            "pytest_targets": ["tests/test_a.py"],
            "high_risk_matches": [],
            "ci_path": "fast",
            "shard_count": 2,
        }
    )
    assert "ci_path=fast" in select_line
    md = ci_router_helpers.format_select_tests_github_summary(
        {
            "ci_path": "fast",
            "full_matrix_required": False,
            "native_interop_required": False,
            "packaging_changed": False,
            "shard_count": 2,
            "selected_test_count": 1,
            "changed_files": ["a.py"],
            "repo_graph_used": True,
            "reason": "ok",
        }
    )
    assert "### CI Routing Summary" in md


def test_standalone_cli_benchmark_triage():
    proc = subprocess.run(
        [sys.executable, str(CI_ROUTER_PATH), "--benchmark-triage"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert "passed=true" in proc.stdout or '"passed": true' in proc.stdout
