"""Behavioral tests for SO-2 CI Failure & Flake Root-Cause Synthesizer (#5643)."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.ci import (
    ROOT_CAUSE_BUCKETS,
    SYNTHESIS_SCHEMA_VERSION,
    PRFailureInput,
    format_ci_failure_synthesis,
    normalize_ci_log_noise,
    run_ci_self_heal_tick,
    synthesize_ci_failures,
)

_FORBIDDEN_CMD_TOKENS = ("git push --force", "git push -f", "--no-verify")


def _assert_all_commands_safe(report: dict[str, object]) -> None:
    clusters = report.get("clusters") or []
    assert isinstance(clusters, list)
    for cluster in clusters:
        for cmd in cluster["local_verify_commands"]:
            lower = cmd.lower()
            for token in _FORBIDDEN_CMD_TOKENS:
                assert token not in lower, f"forbidden command token {token!r} in {cmd!r}"


def test_empty_input_returns_zeroed_synthesis_report() -> None:
    report = synthesize_ci_failures([])
    assert report["schema_version"] == SYNTHESIS_SCHEMA_VERSION
    assert report["total_failures"] == 0
    assert report["cluster_count"] == 0
    assert report["shared_upstream_count"] == 0
    assert report["pr_specific_count"] == 0
    assert report["bucket_counts"] == {b: 0 for b in ROOT_CAUSE_BUCKETS}
    assert report["clusters"] == []
    assert "0 failures" in report["summary_text"]


def test_normalize_ci_log_noise_strips_non_deterministic_artifacts() -> None:
    raw = (
        "\x1b[31m2026-12-31T03:58:19.123456Z\x1b[0m "
        "runner=fv-az123-456 192.0.2.15 pid=4821 "
        "D:/Fractalpus-worktrees/so2-5643/tests/test_alpha.py::test_one "
        "temp=/tmp/pytest-of-runner/run_99 "
        "win_tmp=C:\\Users\\runner\\AppData\\Local\\Temp\\abc123 "
        "object at 0x7f12ab34cd56 failed in 1.23s"
    )
    cleaned = normalize_ci_log_noise(raw)
    assert "\x1b[" not in cleaned
    assert "2026-12-31T03:58:19" not in cleaned
    assert "fv-az123-456" not in cleaned
    assert "192.0.2.15" not in cleaned
    assert "4821" not in cleaned
    assert "so2-5643" not in cleaned
    assert "/tmp/pytest-of-runner" not in cleaned
    assert "AppData\\Local\\Temp" not in cleaned
    assert "0x7f12ab34cd56" not in cleaned
    assert "1.23s" not in cleaned
    assert "tests/test_alpha.py::test_one" in cleaned


@pytest.mark.parametrize(
    ("log_text", "expected_bucket", "expected_cmd_fragment"),
    [
        (
            "FAILED tests/test_router.py::TestDispatch::test_fallback - AssertionError: assert 1 == 2",
            "real_regression",
            "pytest -q tests/test_router.py::TestDispatch::test_fallback",
        ),
        (
            "blood test runtime/scheduler.blood failed\nruntime/scheduler.blood:42:5: assertion failed",
            "real_regression",
            "blood test runtime/scheduler.blood",
        ),
        (
            "HTTP 503 Service Unavailable: upstream runner lost communication with the server",
            "transient_infra_flake",
            "gh run rerun 98765 --failed",
        ),
        (
            "fractalpus/ci/demo.py:12:1: F401 `os` imported but unused\nruff check failed",
            "gate_violation",
            "ruff check fractalpus/ci/demo.py",
        ),
        (
            "python scripts/windows_no_window_gate.py failed on fractalpus/subprocess_utils.py",
            "gate_violation",
            "python scripts/windows_no_window_gate.py --paths fractalpus/subprocess_utils.py",
        ),
        (
            "check_organ_wiring detected unwired module (shelfware)",
            "gate_violation",
            "python scripts/check_organ_wiring.py --audit-cli-shelfware",
        ),
        (
            "anti_theater_guard violation detected",
            "gate_violation",
            "python scripts/anti_theater_guard.py --strict",
        ),
        (
            "tdd_slop_guard failed on test suite",
            "gate_violation",
            "python scripts/tdd_slop_guard.py",
        ),
        (
            "check_public_hygiene: UTF-8 BOM detected in README.md",
            "gate_violation",
            "python scripts/check_public_hygiene.py",
        ),
        (
            "CONFLICT (content): Merge conflict in fractalpus/ci/__init__.py\nAutomatic merge failed",
            "merge_conflict",
            "git rebase origin/main",
        ),
    ],
)
def test_all_four_buckets_and_exact_commands(
    log_text: str,
    expected_bucket: str,
    expected_cmd_fragment: str,
) -> None:
    report = synthesize_ci_failures(
        [
            PRFailureInput(
                pr_number=210,
                job_name="ci-job",
                run_id=98765,
                log_text=log_text,
            )
        ]
    )
    assert report["total_failures"] == 1
    assert report["cluster_count"] == 1
    assert report["bucket_counts"][expected_bucket] == 1
    cluster = report["clusters"][0]
    assert cluster["bucket"] == expected_bucket
    assert cluster["is_shared_across_prs"] is False
    assert cluster["scope"] == "pr_specific"
    assert cluster["affected_prs"] == ["210"]
    assert any(expected_cmd_fragment in cmd for cmd in cluster["local_verify_commands"])
    _assert_all_commands_safe(report)


def test_transient_infra_flake_without_run_id_gives_backoff_advice() -> None:
    report = synthesize_ci_failures(
        [{"pr_number": 301, "log": "Error: 429 Too Many Requests (rate limit exceeded)"}]
    )
    cluster = report["clusters"][0]
    assert cluster["bucket"] == "transient_infra_flake"
    assert cluster["local_verify_commands"] == []
    assert "backoff" in cluster["recommended_action"].lower()
    _assert_all_commands_safe(report)


def test_cross_pr_deduplication_ignores_ci_noise_and_sorts_prs_naturally() -> None:
    log_pr_102 = (
        "\x1b[31m2026-12-31T01:02:03.456Z\x1b[0m fv-az10-100 198.51.100.5 pid=111 "
        "D:/Fractalpus-worktrees/wt-102/tests/test_shared.py::test_boom "
        "FAILED tests/test_shared.py::test_boom - AssertionError at 0x7f00aa11bb22 in 0.42s"
    )
    log_pr_9 = (
        "\x1b[31m2026-12-31T05:06:07.890Z\x1b[0m fv-az99-200 203.0.113.9 pid=999 "
        "/home/runner/work/Fractalpus/Fractalpus/tests/test_shared.py::test_boom "
        "FAILED tests/test_shared.py::test_boom - AssertionError at 0x7fffcc33dd44 in 3.81s"
    )
    log_pr_55 = (
        "CONFLICT (add/add): Merge conflict in docs/guide.md\n"
        "Automatic merge failed; fix conflicts and then commit the result."
    )

    report = synthesize_ci_failures(
        [
            {"pr_number": "#102", "job_name": "pytest-win", "run_id": 5002, "log_text": log_pr_102},
            {"pr_number": 9, "job_name": "pytest-linux", "run_id": 5001, "log": log_pr_9},
            {"pr_number": 55, "job_name": "merge-check", "run_id": 5003, "log_text": log_pr_55},
        ]
    )

    assert report["total_failures"] == 3
    assert report["cluster_count"] == 2
    assert report["shared_upstream_count"] == 1
    assert report["pr_specific_count"] == 1

    # Shared upstream cluster must be sorted first.
    shared = report["clusters"][0]
    assert shared["is_shared_across_prs"] is True
    assert shared["scope"] == "shared_upstream"
    assert shared["affected_prs"] == ["9", "102"]
    assert shared["occurrence_count"] == 2
    assert shared["run_ids"] == ["5001", "5002"]
    assert len(shared["signature"]) == 16
    assert shared["evidence"]["test_nodes"] == ["tests/test_shared.py::test_boom"]

    specific = report["clusters"][1]
    assert specific["is_shared_across_prs"] is False
    assert specific["scope"] == "pr_specific"
    assert specific["affected_prs"] == ["55"]
    assert specific["evidence"]["conflict_paths"] == ["docs/guide.md"]

    summary = format_ci_failure_synthesis(report)
    assert "Shared Upstream Clusters:" in summary
    assert "PR-Specific Clusters:" in summary
    assert "#9, #102" in summary
    assert "pytest -q tests/test_shared.py::test_boom" in summary
    assert "git rebase origin/main" in summary
    _assert_all_commands_safe(report)


def test_run_ci_self_heal_tick_attaches_live_failure_synthesis(tmp_path: Path) -> None:
    pending = [
        {
            "dedup_key": "pr-401-flake",
            "pr_number": 401,
            "run_id": 7701,
            "job_name": "unit-tests",
            "log_text": "HTTP 502 Bad Gateway: runner has received a shutdown signal",
            "target_paths": [],
        },
        {
            "dedup_key": "pr-402-flake",
            "pr_number": 402,
            "run_id": 7702,
            "job_name": "unit-tests",
            "log_text": "HTTP 502 Bad Gateway: runner has received a shutdown signal",
            "target_paths": [],
        },
    ]

    report = run_ci_self_heal_tick(
        tmp_path,
        pending_failures=pending,
        dry_run=True,
    )

    assert report.fast_path is False
    assert report.failure_synthesis is not None
    assert report.failure_synthesis["schema_version"] == SYNTHESIS_SCHEMA_VERSION
    assert report.failure_synthesis["total_failures"] == 2
    assert report.failure_synthesis["shared_upstream_count"] == 1
    assert report.failure_synthesis["clusters"][0]["bucket"] == "transient_infra_flake"
    assert report.failure_synthesis["clusters"][0]["affected_prs"] == ["401", "402"]
    assert report.to_dict()["failure_synthesis"] == report.failure_synthesis
    _assert_all_commands_safe(report.failure_synthesis)
