"""Unit tests for the --summary compact output flag in scripts/rsi_transfer_eval.py."""

from __future__ import annotations

import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.rsi import rsi_transfer_eval


def test_format_eval_summary_full_report() -> None:
    report = rsi_transfer_eval.run_full_evaluation(seed=12345)
    summary = rsi_transfer_eval.format_eval_summary(report)

    assert "\n" not in summary
    assert "\r" not in summary
    expected_sha = report["heldout_manifest_sha256"][:12]
    assert f"schema_version={report['schema_version']}" in summary
    assert "seed=12345" in summary
    assert f"verdict={report['decision_gate']['verdict']}" in summary
    assert f"delta_verified_rate={report['transfer_benchmark']['delta_verified_rate']}" in summary
    assert f"speedup_valid={report['metric_ledger']['speedup_valid']}" in summary
    assert f"wrong_effects={report['metric_ledger']['wrong_effects']}" in summary
    assert f"duplicate_effects={report['metric_ledger']['duplicate_effects']}" in summary
    assert f"abstentions={report['metric_ledger']['abstentions']}" in summary
    assert f"stale_rejections={report['metric_ledger']['stale_rejections']}" in summary
    assert (
        f"unchanged_control_passed={report['transfer_benchmark']['unchanged_control_passed']}"
        in summary
    )
    assert f"manifest_sha256={expected_sha}" in summary


def test_format_eval_summary_partial_and_invalid_nested() -> None:
    summary = rsi_transfer_eval.format_eval_summary(
        {
            "decision_gate": "not-a-mapping",
            "transfer_benchmark": None,
            "metric_ledger": [],
            "heldout_manifest_sha256": None,
        }
    )
    assert "\n" not in summary
    assert "schema_version=" in summary
    assert "seed=" in summary
    assert "verdict=" in summary
    assert "speedup_valid=False" in summary
    assert "wrong_effects=0" in summary
    assert "duplicate_effects=0" in summary
    assert "manifest_sha256=" in summary


def test_format_eval_summary_flattens_newlines() -> None:
    summary = rsi_transfer_eval.format_eval_summary(
        {
            "schema_version": "1.0",
            "seed": 7,
            "decision_gate": {"verdict": "replicate\nextra"},
            "transfer_benchmark": {"delta_verified_rate": 0.5, "unchanged_control_passed": True},
            "metric_ledger": {"speedup_valid": True},
            "heldout_manifest_sha256": "abcdef0123456789",
        }
    )
    assert "\n" not in summary
    assert "verdict=replicate extra" in summary
    assert "manifest_sha256=abcdef012345" in summary


def test_cli_summary_flag_output(capsys) -> None:
    exit_code = rsi_transfer_eval.main(["--summary", "--seed", "99"])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert captured.err == ""
    lines = captured.out.strip().splitlines()
    assert len(lines) == 1
    assert "seed=99" in lines[0]
    assert "speedup_valid=" in lines[0]
    assert "manifest_sha256=" in lines[0]


def test_cli_summary_precedence_over_json(capsys) -> None:
    exit_code = rsi_transfer_eval.main(["--summary", "--json", "--seed", "42"])
    captured = capsys.readouterr()

    assert exit_code == 0
    lines = captured.out.strip().splitlines()
    assert len(lines) == 1
    assert not lines[0].startswith("{")
    assert "seed=42" in lines[0]


def test_cli_summary_with_out_writes_full_json(tmp_path: Path, capsys) -> None:
    out_file = tmp_path / "report.json"
    exit_code = rsi_transfer_eval.main(["--summary", "--seed", "42", "--out", str(out_file)])
    captured = capsys.readouterr()

    assert exit_code == 0
    lines = captured.out.strip().splitlines()
    assert len(lines) == 1
    assert "seed=42" in lines[0]

    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert payload["seed"] == 42
    assert "decision_gate" in payload
    assert "metric_ledger" in payload


def test_cli_default_and_json_unchanged(capsys) -> None:
    exit_default = rsi_transfer_eval.main(["--seed", "42"])
    default_out = capsys.readouterr().out.strip()
    assert exit_default == 0
    assert default_out.startswith("schema_version=")
    assert "speedup_valid=" not in default_out
    assert "manifest_sha256=" not in default_out

    exit_json = rsi_transfer_eval.main(["--json", "--seed", "42"])
    json_out = capsys.readouterr().out
    assert exit_json == 0
    parsed = json.loads(json_out)
    assert parsed["seed"] == 42
    assert "transfer_benchmark" in parsed
