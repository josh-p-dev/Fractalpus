"""Unit tests for EF-2 #8724 Cross-Repo Fleet SLA & Error-Budget Burn Dashboard."""

from __future__ import annotations

import json
import re
from pathlib import Path

from fractalpus.hud.executive_swarm_digest import (
    build_executive_swarm_digest,
    export_executive_swarm_digest,
)
from fractalpus.hud.fleet_sla_aggregator import (
    RepoSlaSnapshotV1,
    aggregate_fleet_sla,
    export_fleet_sla_report,
)

_ETA_PATTERN = re.compile(r"\beta\b", re.IGNORECASE)


def _assert_no_eta(text: str) -> None:
    assert _ETA_PATTERN.search(text) is None, f"Unexpected ETA string found in: {text!r}"


def test_three_repos_one_breaching_p99_is_degraded_no_eta() -> None:
    report = aggregate_fleet_sla(
        [
            RepoSlaSnapshotV1(
                repo="repo-alpha",
                p50_ms=40.0,
                p99_ms=120.0,
                sample_count=100,
                ci_first_pass_green=19,
                ci_total_runs=20,
            ),
            RepoSlaSnapshotV1(
                repo="repo-beta",
                p50_ms=55.0,
                p99_ms=180.0,
                sample_count=100,
                ci_first_pass_green=18,
                ci_total_runs=20,
            ),
            RepoSlaSnapshotV1(
                repo="repo-gamma",
                p50_ms=90.0,
                p99_ms=750.0,
                sample_count=100,
                ci_first_pass_green=19,
                ci_total_runs=20,
            ),
        ],
        p99_budget_ms=500.0,
        ci_target_rate=0.90,
    )
    assert report.fleet_status == "DEGRADED"
    assert report.fleet_p99_ms == 750.0
    assert report.breaching_repos == ["repo-gamma"]
    assert report.error_budget_remaining is not None
    assert 0.0 <= report.error_budget_remaining < 1.0
    _assert_no_eta(json.dumps(report.to_dict()))
    _assert_no_eta(report.render_markdown())


def test_p99_is_never_averaged_falsification() -> None:
    report = aggregate_fleet_sla(
        [
            {"repo": "fast-1", "p50_ms": 10.0, "p99_ms": 20.0, "sample_count": 50},
            {"repo": "fast-2", "p50_ms": 10.0, "p99_ms": 20.0, "sample_count": 50},
            {"repo": "slow-1", "p50_ms": 100.0, "p99_ms": 2000.0, "sample_count": 50},
        ],
        p99_budget_ms=500.0,
    )
    assert report.fleet_p99_ms == 2000.0
    assert report.fleet_p99_ms != 680.0
    assert report.fleet_status == "DEGRADED"


def test_raw_pooled_latency_samples_percentile() -> None:
    samples_a = tuple(float(x) for x in range(1, 51))
    samples_b = tuple(float(x) for x in range(51, 101))
    report = aggregate_fleet_sla(
        [
            {"repo": "a", "latency_samples_ms": samples_a},
            {"repo": "b", "latency_samples_ms": samples_b},
        ],
        p99_budget_ms=500.0,
    )
    assert report.pooled_p50_ms == 50.5
    assert report.fleet_p50_ms == 50.5
    assert report.pooled_p99_ms is not None
    assert 98.0 <= report.pooled_p99_ms <= 100.0
    assert report.fleet_p99_ms == 99.51


def test_all_healthy_repos() -> None:
    report = aggregate_fleet_sla(
        [
            {
                "repo": "r1",
                "p50_ms": 20.0,
                "p99_ms": 80.0,
                "ci_first_pass_green": 10,
                "ci_total_runs": 10,
            },
            {
                "repo": "r2",
                "p50_ms": 30.0,
                "p99_ms": 120.0,
                "ci_first_pass_green": 19,
                "ci_total_runs": 20,
            },
        ],
        p99_budget_ms=500.0,
        ci_target_rate=0.90,
    )
    assert report.fleet_status == "HEALTHY"
    assert report.error_budget_remaining == 1.0
    assert report.breaching_repos == []
    assert report.degraded_organ_count == 0
    assert report.zero_tick_stall_count == 0


def test_budget_exhausted_clamped_zero() -> None:
    report = aggregate_fleet_sla(
        [
            {
                "repo": "broken-repo",
                "p50_ms": 400.0,
                "p99_ms": 3000.0,
                "ci_first_pass_green": 2,
                "ci_total_runs": 10,
                "degraded_organ_count": 3,
                "zero_tick_stall_count": 2,
            }
        ],
        p99_budget_ms=500.0,
        ci_target_rate=0.90,
    )
    assert report.fleet_status == "BUDGET_EXHAUSTED"
    assert report.error_budget_remaining == 0.0


def test_empty_repos_honesty_ladder() -> None:
    report = aggregate_fleet_sla([])
    assert report.fleet_status == "NO_DATA"
    assert report.repo_count == 0
    assert report.error_budget_remaining is None
    assert report.fleet_p99_ms is None
    assert report.fleet_p50_ms is None
    assert report.ci_first_pass_rate is None
    _assert_no_eta(json.dumps(report.to_dict()))
    _assert_no_eta(report.render_markdown())


def test_executive_swarm_digest_integration_and_atomic_export(tmp_path: Path) -> None:
    # Backward compatibility when fleet SLA is omitted.
    plain_digest = build_executive_swarm_digest(
        trains=[{"name": "train-a", "status": "merged", "prs_merged": 2}],
    )
    assert plain_digest.fleet_sla is None
    assert "fleet_sla" not in plain_digest.to_dict()
    assert "## Fleet SLA & Error Budget" not in plain_digest.render_markdown()

    # Wired fleet SLA + atomic JSON export.
    digest = build_executive_swarm_digest(
        trains=[{"name": "train-b", "status": "merged", "prs_merged": 3}],
        repo_sla_snapshots=[
            {
                "repo": "repo-one",
                "p50_ms": 25.0,
                "p99_ms": 140.0,
                "ci_first_pass_rate": 0.95,
            }
        ],
    )
    assert digest.fleet_sla is not None
    digest_dict = digest.to_dict()
    assert "fleet_sla" in digest_dict
    digest_md = digest.render_markdown()
    assert "## Fleet SLA & Error Budget" in digest_md
    _assert_no_eta(json.dumps(digest_dict))
    _assert_no_eta(digest_md)

    json_path = tmp_path / "digest.json"
    md_path = tmp_path / "digest.md"
    sla_json_path = tmp_path / "fleet_sla.json"
    written = export_executive_swarm_digest(
        digest,
        json_path=json_path,
        markdown_path=md_path,
        fleet_sla_json_path=sla_json_path,
    )
    assert written["json"] == str(json_path)
    assert written["markdown"] == str(md_path)
    assert written["fleet_sla_json"] == str(sla_json_path)
    assert json_path.is_file()
    assert md_path.is_file()
    assert sla_json_path.is_file()
    assert list(tmp_path.glob("*.tmp")) == []

    # Direct exporter smoke test.
    direct_json = tmp_path / "direct_sla.json"
    direct_md = tmp_path / "direct_sla.md"
    direct_written = export_fleet_sla_report(
        digest.fleet_sla,
        json_path=direct_json,
        markdown_path=direct_md,
    )
    assert direct_written["json"] == str(direct_json)
    assert direct_written["markdown"] == str(direct_md)
    assert list(tmp_path.glob("*.tmp")) == []


def test_bucket_a_redaction_strips_secrets_paths_uuids_usernames() -> None:
    fake_secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0"
    fake_win_path = "C:" + "\\Users\\" + "someone" + "\\secret.txt"
    fake_uuid = "12345678-1234-5678-1234-567812345678"
    report = aggregate_fleet_sla(
        [
            {
                "repo": "repo-sec",
                "p50_ms": 15.0,
                "p99_ms": 90.0,
                "notes": f"token={fake_secret} path={fake_win_path} id={fake_uuid} alice",
            }
        ],
        known_usernames=("alice",),
    )
    rendered = json.dumps(report.to_dict()) + "\n" + report.render_markdown()
    assert fake_secret not in rendered
    assert fake_win_path not in rendered
    assert fake_uuid not in rendered
    assert "alice" not in rendered
    assert report.redaction_counts["secrets"] >= 1
    assert report.redaction_counts["paths"] >= 1
    assert report.redaction_counts["uuids"] >= 1
    assert report.redaction_counts["usernames"] >= 1
