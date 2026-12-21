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


def _sample_report(*, ops_dir_name: str = "ops_runtime") -> dict:
    return {
        "ops_dir_name": ops_dir_name,
        "generated_utc": "2026-12-21T00:00:00Z",
        "discovery": {
            "unique_conversations": 12,
            "backfill_coverage_pct": 80.0,
            "telemetry_coverage_pct": 90.0,
        },
        "overall": {
            "completed_done_count": 9,
            "depth_telemetry": {
                "max_tree_depth": 4,
                "l3_utilization_pct": 66.7,
                "verifier_separation_rate": 0.75,
                "cost_per_verified_slice": 1.25,
                "cycles_detected": 0,
            },
        },
        "waves": {"wave-1": {}, "wave-2": {}, "wave-3": {}},
        "parent_cid_anomalies": [{"kind": "orphan"}, {"kind": "missing_parent"}],
        "recommendations": [{"title": "tune tier"}],
        "mast_failure_buckets": {"timeout": 1, "scope_drift": 2},
        "recommended_role_overrides": {"role_overrides": {"verifier": "worker"}},
    }


def test_default_markdown_output_preserved(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tmp_ops = tmp_path / "ops_md"
    tmp_ops.mkdir()

    for extra_args in ([], ["--markdown"], ["--format", "md"]):
        rc = rsi_metrics.main(["--ops-dir", str(tmp_ops), *extra_args])
        assert rc == 0
        md_out = capsys.readouterr().out
        assert md_out.startswith("#")
        assert "\n" in md_out
        assert "## " in md_out


def test_json_output_without_summary_preserved(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tmp_ops = tmp_path / "ops_json"
    tmp_ops.mkdir()

    rc = rsi_metrics.main(["--ops-dir", str(tmp_ops), "--json"])
    assert rc == 0
    json_out = capsys.readouterr().out
    assert len(json_out.splitlines()) > 1

    parsed = json.loads(json_out)
    assert isinstance(parsed, dict)
    for key in ("discovery", "overall", "waves"):
        assert key in parsed


def test_summary_emits_compact_sorted_single_line_json(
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
    assert list(data.keys()) == sorted(data.keys())
    assert data["ops_dir_name"] == "ops_runtime"
    assert data["unique_conversations"] == 12
    assert data["completed_done_count"] == 9
    assert data["wave_count"] == 3
    assert data["max_tree_depth"] == 4
    assert data["anomalies_count"] == 2
    assert data["recommendations_count"] == 1
    assert data["mast_failure_bucket_count"] == 2
    assert data["role_overrides_count"] == 1


def test_summary_truncates_oversized_payload(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tmp_ops = tmp_path / "ops_huge"
    tmp_ops.mkdir()
    report = _sample_report(ops_dir_name="x" * 4096)

    with mock.patch.object(rsi_metrics, "build_report", return_value=report):
        rc = rsi_metrics.main(["--ops-dir", str(tmp_ops), "--summary"])

    assert rc == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    assert len(lines[0].encode("utf-8")) < 2048

    data = json.loads(lines[0])
    assert data.get("truncated") is True
    assert list(data.keys()) == sorted(data.keys())


def test_summary_writes_atomically_with_out_flag(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tmp_ops = tmp_path / "ops_out"
    tmp_ops.mkdir()
    out_file = tmp_path / "nested" / "summary.json"
    report = _sample_report(ops_dir_name="ops_out")

    with mock.patch.object(rsi_metrics, "build_report", return_value=report):
        rc = rsi_metrics.main(["--ops-dir", str(tmp_ops), "--summary", "--out", str(out_file)])

    assert rc == 0
    assert capsys.readouterr().out == ""
    assert out_file.exists()

    text = out_file.read_text(encoding="utf-8")
    lines = text.splitlines()
    assert len(lines) == 1
    assert len(lines[0].encode("utf-8")) < 2048

    data = json.loads(lines[0])
    assert EXPECTED_SUMMARY_KEYS.issubset(data.keys())
    assert list(data.keys()) == sorted(data.keys())
    assert data["ops_dir_name"] == "ops_out"
