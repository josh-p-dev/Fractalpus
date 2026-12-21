"""Unit tests for rsi_metrics.py --summary compact JSON output flag."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

import rsi_metrics  # noqa: E402

EXPECTED_SUMMARY_KEYS: frozenset[str] = frozenset({
    "ops_dir_name",
    "generated_utc",
    "unique_conversations",
    "completed_done_count",
    "wave_count",
    "max_tree_depth",
    "l3_utilization_pct",
    "verifier_separation_rate",
    "cost_per_verified_slice",
    "backfill_coverage_pct",
    "telemetry_coverage_pct",
    "cycles_detected",
    "anomalies_count",
    "recommendations_count",
    "mast_failure_bucket_count",
    "role_overrides_count",
})


def _sample_report() -> dict:
    return {
        "ops_dir": "D:/fake/ops_runtime",
        "generated_utc": "2026-12-21T00:00:00Z",
        "summary": {
            "unique_conversations": 12,
            "completed_done_count": 9,
            "wave_count": 3,
            "max_tree_depth": 4,
            "l3_utilization_pct": 66.7,
            "verifier_separation_rate": 0.75,
            "cost_per_verified_slice": 1.25,
            "backfill_coverage_pct": 80.0,
            "telemetry_coverage_pct": 90.0,
            "cycles_detected": 0,
        },
        "anomalies": [{"kind": "latency"}, {"kind": "cost"}],
        "recommendations": [{"title": "tune tier"}],
        "mast_failure_buckets": {"timeout": 1, "scope_drift": 2},
        "role_overrides": [{"role": "verifier"}],
    }


def test_format_compact_summary_keys_and_size() -> None:
    report = _sample_report()
    summary = rsi_metrics._format_compact_summary(report)

    assert isinstance(summary, dict)
    assert EXPECTED_SUMMARY_KEYS.issubset(summary.keys())

    serialized = json.dumps(summary, separators=(",", ":"))
    assert len(serialized.encode("utf-8")) < 2048
    assert json.loads(serialized) == summary


def test_cli_summary_outputs_compact_single_line_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tmp_ops = tmp_path / "ops_sample"
    tmp_ops.mkdir()
    report = _sample_report()

    with mock.patch.object(rsi_metrics, "build_report", return_value=report):
        rc = rsi_metrics.main(["--ops-dir", str(tmp_ops), "--summary"])

    assert rc == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    assert len(lines[0].encode("utf-8")) < 2048

    data = json.loads(lines[0])
    assert EXPECTED_SUMMARY_KEYS.issubset(data.keys())


def test_cli_omitting_summary_preserves_markdown_and_json_output(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tmp_ops = tmp_path / "ops_default"
    tmp_ops.mkdir()

    rc_md = rsi_metrics.main(["--ops-dir", str(tmp_ops)])
    assert rc_md == 0
    md_out = capsys.readouterr().out
    assert md_out.strip()
    assert md_out.startswith("#") or "\n" in md_out

    rc_json = rsi_metrics.main(["--ops-dir", str(tmp_ops), "--json"])
    assert rc_json == 0
    json_out = capsys.readouterr().out
    parsed = json.loads(json_out)
    assert isinstance(parsed, dict)
    assert len(json_out.splitlines()) > 1


def test_cli_summary_handles_empty_ops_dir(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    empty_ops = tmp_path / "ops_empty"
    empty_ops.mkdir()

    rc = rsi_metrics.main(["--ops-dir", str(empty_ops), "--summary"])

    assert rc == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    assert len(lines[0].encode("utf-8")) < 2048

    data = json.loads(lines[0])
    assert EXPECTED_SUMMARY_KEYS.issubset(data.keys())
    assert data["ops_dir_name"] == "ops_empty"
    assert data["unique_conversations"] == 0
    assert data["completed_done_count"] == 0
    assert data["wave_count"] == 0
