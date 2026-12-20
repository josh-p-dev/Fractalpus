"""Unit tests for scripts/ci_router.py (no live network)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import ci_router  # noqa: E402


def _make_proc(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["gh"], returncode=returncode, stdout=stdout, stderr=stderr)


def test_passing_and_pending_prs_do_not_fetch_logs_or_wake_l0() -> None:
    calls: list[tuple[list[str], int]] = []

    def fake_runner(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        calls.append((cmd, timeout))
        assert cmd[:3] == ["gh", "pr", "view"]
        pr_num = int(cmd[3])
        if pr_num == 101:
            payload = {
                "number": 101,
                "state": "OPEN",
                "headRefName": "feat/a",
                "statusCheckRollup": [{"name": "pytest", "conclusion": "SUCCESS"}],
            }
        else:
            payload = {
                "number": 102,
                "state": "OPEN",
                "headRefName": "feat/b",
                "statusCheckRollup": [{"name": "pytest", "status": "IN_PROGRESS", "conclusion": ""}],
            }
        return _make_proc(stdout=json.dumps(payload))

    manifest = {
        "wave": "w85",
        "prs": [
            {"number": 101, "owner_l1": "l1_a"},
            {"number": 102, "owner_l1": "l1_b"},
        ],
    }
    state = {"strikes": {}, "wave_merged_notified": False}
    report = ci_router.route_wave_ci(manifest, state, timeout=15, runner=fake_runner)

    assert report["all_merged"] is False
    assert report["l1_routes"] == []
    assert report["l0_wakes"] == []
    assert all(r["logs_fetched"] == 0 for r in report["pr_results"])
    assert len(calls) == 2
    assert all(timeout == 15 for _, timeout in calls)
    assert not any("run" in cmd for cmd, _ in calls)


def test_failing_pr_fetches_compact_excerpt_and_routes_to_owning_l1() -> None:
    calls: list[list[str]] = []

    def fake_runner(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[:3] == ["gh", "pr", "view"]:
            payload = {
                "number": 201,
                "state": "OPEN",
                "headRefName": "feat/ci-fix",
                "statusCheckRollup": [
                    {
                        "name": "unit-tests",
                        "conclusion": "FAILURE",
                        "detailsUrl": "https://github.com/org/repo/actions/runs/998877/job/123",
                    }
                ],
            }
            return _make_proc(stdout=json.dumps(payload))
        if cmd[:3] == ["gh", "run", "view"]:
            assert cmd[3] == "998877"
            assert "--log-failed" in cmd
            log_lines = [f"step {i}: ok" for i in range(60)]
            log_lines.append("FAILED tests/test_demo.py::test_x - AssertionError: expected 1 == 2")
            log_lines.append("exit code 1")
            return _make_proc(stdout="\n".join(log_lines))
        raise AssertionError(f"Unexpected command: {cmd}")

    manifest = {"wave": "w85", "prs": [{"number": 201, "owner_l1": "l1_owner"}]}
    state = {"strikes": {}, "wave_merged_notified": False}
    report = ci_router.route_wave_ci(manifest, state, runner=fake_runner)

    assert len(report["l1_routes"]) == 1
    route = report["l1_routes"][0]
    assert route["target"] == "l1_owner"
    assert route["pr"] == 201
    assert route["check"] == "unit-tests"
    assert route["strike_count"] == 1
    assert "AssertionError" in route["excerpt"]
    assert len(route["excerpt"]) <= ci_router.DEFAULT_EXCERPT_MAX_CHARS
    assert report["l0_wakes"] == []
    assert len(calls) == 2


def test_second_failure_triggers_two_strike_escalation_to_l0() -> None:
    attempt_urls = iter(
        [
            "https://github.com/org/repo/actions/runs/555/job/1",
            "https://github.com/org/repo/actions/runs/556/job/2",
        ]
    )

    def fake_runner(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "view"]:
            payload = {
                "number": 301,
                "state": "OPEN",
                "headRefName": "feat/flaky",
                "headRefOid": "abc123",
                "statusCheckRollup": [
                    {
                        "name": "ci-check",
                        "conclusion": "FAILURE",
                        "detailsUrl": next(attempt_urls),
                    }
                ],
            }
            return _make_proc(stdout=json.dumps(payload))
        return _make_proc(stdout="ERROR: boom\n")

    manifest = {"wave": "w85", "prs": [{"number": 301, "owner_l1": "l1_flaky"}]}
    state = {"strikes": {}, "wave_merged_notified": False}

    first = ci_router.route_wave_ci(manifest, state, runner=fake_runner)
    assert first["l0_wakes"] == []
    assert first["l1_routes"][0]["strike_count"] == 1

    second = ci_router.route_wave_ci(manifest, state, runner=fake_runner)
    assert len(second["l0_wakes"]) == 1
    wake = second["l0_wakes"][0]
    assert wake["reason"] == "two_strike_escalation"
    assert wake["pr"] == 301
    assert wake["check"] == "ci-check"
    assert wake["strike_count"] == 2


def test_all_wave_prs_merged_triggers_wave_merged_wake_once() -> None:
    def fake_runner(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        assert cmd[:3] == ["gh", "pr", "view"]
        pr_num = int(cmd[3])
        return _make_proc(
            stdout=json.dumps({"number": pr_num, "state": "MERGED", "headRefName": f"feat/{pr_num}"})
        )

    manifest = {
        "wave": "w85",
        "prs": [
            {"number": 401, "owner_l1": "l1_a"},
            {"number": 402, "owner_l1": "l1_b"},
        ],
    }
    state = {"strikes": {}, "wave_merged_notified": False}

    first = ci_router.route_wave_ci(manifest, state, runner=fake_runner)
    assert first["all_merged"] is True
    assert first["l1_routes"] == []
    assert len(first["l0_wakes"]) == 1
    assert first["l0_wakes"][0]["reason"] == "wave_merged"
    assert first["l0_wakes"][0]["merged_count"] == 2

    second = ci_router.route_wave_ci(manifest, state, runner=fake_runner)
    assert second["all_merged"] is True
    assert second["l0_wakes"] == []


def test_select_impacted_tests_version_bump_selects_packaging_and_hygiene_tests() -> None:
    for changed in (
        ["pyproject.toml"],
        ["plugin.json"],
        ["CHANGELOG.md"],
        ["pyproject.toml", "plugin.json", "CHANGELOG.md"],
    ):
        result = ci_router.select_impacted_tests(ROOT, changed)
        assert result["full_matrix_required"] is False
        assert result["high_risk_matches"] == []
        assert result["pytest_targets"] == [
            "tests/test_packaging_and_hygiene.py",
            "tests/test_wave4_onboarding_hygiene.py",
        ]


def test_select_impacted_tests_version_bump_with_docs_includes_showcase() -> None:
    result = ci_router.select_impacted_tests(
        ROOT,
        ["pyproject.toml", "plugin.json", "CHANGELOG.md", "README.md", "docs/AGENT-SETUP.md"],
    )
    assert result["full_matrix_required"] is False
    assert result["pytest_targets"] == [
        "tests/test_packaging_and_hygiene.py",
        "tests/test_svg_readme_showcase.py",
        "tests/test_wave4_onboarding_hygiene.py",
    ]


def test_select_impacted_tests_version_bump_with_high_risk_still_runs_full_suite() -> None:
    result = ci_router.select_impacted_tests(ROOT, ["pyproject.toml", "scripts/org_bus.py"])
    assert result["full_matrix_required"] is True
    assert result["high_risk_matches"] == ["scripts/org_bus.py"]
    assert result["pytest_targets"] == ["tests"]


def test_select_impacted_tests_version_bump_with_scoped_script_unions_targets() -> None:
    result = ci_router.select_impacted_tests(ROOT, ["pyproject.toml", "scripts/ci_router.py"])
    assert result["full_matrix_required"] is False
    targets = set(result["pytest_targets"])
    assert "tests/test_packaging_and_hygiene.py" in targets
    assert "tests/test_wave4_onboarding_hygiene.py" in targets
    assert "tests/test_ci_router.py" in targets
    assert "tests/test_ci_router_w12.py" in targets
