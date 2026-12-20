"""Wave 12 tests for scripts/ci_router.py and .github/workflows/ci.yml."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import ci_router  # noqa: E402


def _make_proc(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["gh"], returncode=returncode, stdout=stdout, stderr=stderr)


def test_duplicate_poll_same_attempt_does_not_double_count_or_escalate() -> None:
    def fake_runner(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "view"]:
            payload = {
                "number": 501,
                "state": "OPEN",
                "headRefName": "feat/dup",
                "headRefOid": "deadbeef01",
                "statusCheckRollup": [
                    {
                        "name": "fast-gate",
                        "conclusion": "FAILURE",
                        "detailsUrl": "https://github.com/org/repo/actions/runs/777/job/10",
                    }
                ],
            }
            return _make_proc(stdout=json.dumps(payload))
        return _make_proc(stdout="ERROR: failed once\n")

    manifest = {"wave": "w12", "prs": [{"number": 501, "owner_l1": "l1_ci"}]}
    state = {"strikes": {}, "seen_attempts": {}, "wave_merged_notified": False}

    first = ci_router.route_wave_ci(manifest, state, runner=fake_runner)
    assert first["l1_routes"][0]["strike_count"] == 1
    assert first["l0_wakes"] == []

    second = ci_router.route_wave_ci(manifest, state, runner=fake_runner)
    assert second["l1_routes"][0]["strike_count"] == 1
    assert second["l0_wakes"] == []


def test_new_failed_rerun_increments_strike_and_escalates() -> None:
    details = iter(
        [
            "https://github.com/org/repo/actions/runs/888/job/1",
            "https://github.com/org/repo/actions/runs/889/job/2",
        ]
    )

    def fake_runner(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "view"]:
            payload = {
                "number": 502,
                "state": "OPEN",
                "headRefName": "feat/rerun",
                "headRefOid": "sha111",
                "statusCheckRollup": [
                    {
                        "name": "fast-gate",
                        "conclusion": "FAILURE",
                        "detailsUrl": next(details),
                    }
                ],
            }
            return _make_proc(stdout=json.dumps(payload))
        return _make_proc(stdout="ERROR: failed rerun\n")

    manifest = {"wave": "w12", "prs": [{"number": 502, "owner_l1": "l1_ci"}]}
    state = {"strikes": {}, "seen_attempts": {}, "wave_merged_notified": False}

    first = ci_router.route_wave_ci(manifest, state, runner=fake_runner)
    assert first["l1_routes"][0]["strike_count"] == 1
    assert first["l0_wakes"] == []

    second = ci_router.route_wave_ci(manifest, state, runner=fake_runner)
    assert second["l1_routes"][0]["strike_count"] == 2
    assert len(second["l0_wakes"]) == 1
    assert second["l0_wakes"][0]["reason"] == "two_strike_escalation"


def test_new_failed_push_different_head_sha_increments_strike_and_escalates() -> None:
    shas = iter(["sha_first", "sha_second"])

    def fake_runner(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "view"]:
            payload = {
                "number": 503,
                "state": "OPEN",
                "headRefName": "feat/push",
                "headRefOid": next(shas),
                "statusCheckRollup": [
                    {
                        "name": "fast-gate",
                        "conclusion": "FAILURE",
                        "detailsUrl": "https://github.com/org/repo/actions/runs/900/job/1",
                    }
                ],
            }
            return _make_proc(stdout=json.dumps(payload))
        return _make_proc(stdout="ERROR: failed push\n")

    manifest = {"wave": "w12", "prs": [{"number": 503, "owner_l1": "l1_ci"}]}
    state = {"strikes": {}, "seen_attempts": {}, "wave_merged_notified": False}

    first = ci_router.route_wave_ci(manifest, state, runner=fake_runner)
    assert first["l1_routes"][0]["strike_count"] == 1
    assert first["l0_wakes"] == []

    second = ci_router.route_wave_ci(manifest, state, runner=fake_runner)
    assert second["l1_routes"][0]["strike_count"] == 2
    assert len(second["l0_wakes"]) == 1
    assert second["l0_wakes"][0]["reason"] == "two_strike_escalation"


def test_new_failed_started_at_increments_strike_and_escalates() -> None:
    started = iter(["2026-12-20T01:00:00Z", "2026-12-20T01:05:00Z"])

    def fake_runner(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "view"]:
            payload = {
                "number": 504,
                "state": "OPEN",
                "headRefName": "feat/started",
                "headRefOid": "sha_same",
                "statusCheckRollup": [
                    {
                        "name": "fast-gate",
                        "conclusion": "FAILURE",
                        "startedAt": next(started),
                    }
                ],
            }
            return _make_proc(stdout=json.dumps(payload))
        return _make_proc(stdout="ERROR: failed\n")

    manifest = {"wave": "w12", "prs": [{"number": 504, "owner_l1": "l1_ci"}]}
    state = {"strikes": {}, "seen_attempts": {}, "wave_merged_notified": False}

    first = ci_router.route_wave_ci(manifest, state, runner=fake_runner)
    assert first["l1_routes"][0]["strike_count"] == 1
    assert first["l0_wakes"] == []

    second = ci_router.route_wave_ci(manifest, state, runner=fake_runner)
    assert second["l1_routes"][0]["strike_count"] == 2
    assert len(second["l0_wakes"]) == 1
    assert second["l0_wakes"][0]["reason"] == "two_strike_escalation"


@pytest.mark.parametrize("rollup", [[], None])
def test_empty_status_check_rollup_is_pending_never_passing(rollup: list[dict] | None) -> None:
    def fake_runner(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        payload = {
            "number": 601,
            "state": "OPEN",
            "headRefName": "feat/empty",
            "headRefOid": "sha_empty",
            "statusCheckRollup": rollup,
        }
        return _make_proc(stdout=json.dumps(payload))

    manifest = {"wave": "w12", "prs": [{"number": 601, "owner_l1": "l1_ci"}]}
    state = {"strikes": {}, "seen_attempts": {}, "wave_merged_notified": False}

    report = ci_router.route_wave_ci(manifest, state, runner=fake_runner)
    assert report["pr_results"][0]["status"] == "pending"
    assert report["pr_results"][0]["logs_fetched"] == 0
    assert report["l1_routes"] == []
    assert report["l0_wakes"] == []


@pytest.mark.parametrize(
    "changed_file",
    [
        "hooks/guard_universal_safety.py",
        "scripts/org_bus.py",
        "scripts/config_loader.py",
        ".github/workflows/ci.yml",
        "pyproject.toml",
        "fractalpus/cli.py",
    ],
)
def test_select_impacted_tests_high_risk_requires_full_matrix(changed_file: str) -> None:
    result = ci_router.select_impacted_tests(ROOT, [changed_file])
    assert result["full_matrix_required"] is True
    assert result["pytest_targets"] == ["tests"]


def test_select_impacted_tests_scoped_ci_router_selects_only_related_tests() -> None:
    t0 = time.perf_counter()
    result = ci_router.select_impacted_tests(ROOT, ["scripts/ci_router.py"])
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert result["full_matrix_required"] is False
    targets = set(result["pytest_targets"])
    assert "tests/test_ci_router.py" in targets
    assert "tests/test_ci_router_w12.py" in targets
    assert "tests/test_svg_readme_showcase.py" not in targets
    assert elapsed_ms < 500.0, f"select_impacted_tests took {elapsed_ms:.1f}ms (> 500ms)"


@pytest.mark.parametrize(
    "changed_file",
    [
        "docs/overview.md",
        "assets/banner.svg",
        "skills/demo/SKILL.md",
        "rules/core.md",
        "pcp/default.md",
    ],
)
def test_select_impacted_tests_docs_and_assets_include_showcase_test(changed_file: str) -> None:
    result = ci_router.select_impacted_tests(ROOT, [changed_file])
    assert result["full_matrix_required"] is False
    assert "tests/test_svg_readme_showcase.py" in result["pytest_targets"]


def test_select_impacted_tests_unmatched_scoped_file_falls_back_to_tests() -> None:
    result = ci_router.select_impacted_tests(ROOT, ["some_unmatched_dir/notes.txt"])
    assert result["full_matrix_required"] is False
    assert result["pytest_targets"] == ["tests"]


def test_cli_select_tests_end_to_end(tmp_path: Path) -> None:
    gh_out = tmp_path / "github_output.txt"
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(ROOT / "scripts" / "ci_router.py"),
            "--select-tests",
            "--changed-files",
            "scripts/ci_router.py",
            "--github-output",
            str(gh_out),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["full_matrix_required"] is False
    assert "tests/test_ci_router.py" in data["pytest_targets"]

    out_text = gh_out.read_text(encoding="utf-8")
    assert "full_matrix_required=false" in out_text
    assert "pytest_targets=" in out_text
    assert "tests/test_ci_router.py" in out_text


def test_ci_workflow_structure() -> None:
    wf_path = ROOT / ".github" / "workflows" / "ci.yml"
    content = wf_path.read_text(encoding="utf-8")
    assert "classify-risk:" in content
    assert "fast-gate:" in content
    assert "full-matrix:" in content
    assert "ubuntu-latest" in content
    assert "windows-latest" in content
    assert "macos-latest" in content
    assert '"3.10"' in content
    assert '"3.12"' in content
    assert '"3.13"' in content
    assert "full_matrix_required" in content
    assert "ci_router.py --select-tests" in content
