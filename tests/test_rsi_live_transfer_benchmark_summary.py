"""Tests for concise --summary output in scripts/rsi_live_transfer_benchmark.py."""

from __future__ import annotations

import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.rsi import rsi_live_transfer_benchmark as bench  # noqa: E402


def test_offline_summary_cli_single_line_json(capsys, tmp_path: Path) -> None:
    rc = bench.main(["--offline", "--summary", "--work-root", str(tmp_path)])
    assert rc == 0
    captured = capsys.readouterr()
    raw = captured.out.strip()
    assert "\n" not in raw
    assert len(raw.encode("utf-8")) < 2048
    data = json.loads(raw)
    assert data["mode"] == "offline_deterministic_contract"
    assert data["schema_version"] == bench.SCHEMA_VERSION
    assert data["live_agents_executed"] is False
    assert data["ok"] is True
    assert "schedule_count" in data
    assert "schedule_ok" in data
    assert "checks_passed" in data
    assert "checks_total" in data


def test_dry_run_live_summary_cli_single_line_json(capsys) -> None:
    rc = bench.main(
        ["--dry-run-live", "--summary", "--pairs", "1", "--seed", "7", "--model", "gemini-helium-low"]
    )
    assert rc == 0
    captured = capsys.readouterr()
    raw = captured.out.strip()
    assert "\n" not in raw
    assert len(raw.encode("utf-8")) < 2048
    data = json.loads(raw)
    assert data["mode"] == "dry_run_live"
    assert data["schema_version"] == bench.SCHEMA_VERSION
    assert data["live_agents_executed"] is False
    assert data["model"] == "gemini-helium-low"
    assert data["pairs"] == 1
    assert data["seed"] == 7
    assert isinstance(data["schedule_count"], int) and data["schedule_count"] > 0
    assert "schedule" not in data


def test_format_benchmark_summary_live_agents() -> None:
    payload = {
        "schema_version": bench.SCHEMA_VERSION,
        "mode": "live_agents",
        "live_agents_executed": True,
        "model": "gemini-helium-low",
        "pairs": 2,
        "seed": 42,
        "results": [{"id": f"r{i}", "blob": "x" * 500} for i in range(16)],
        "summary": {
            "verdict": "PASS",
            "pairing_valid": True,
            "keep_available": True,
            "paired": {
                "verified_rate_diff": 0.25,
                "mcnemar_exact_p": 0.03125,
            },
        },
    }
    summary = bench.format_benchmark_summary("live_agents", payload)
    raw = json.dumps(summary, sort_keys=True, separators=(",", ":"))
    assert "\n" not in raw
    assert len(raw.encode("utf-8")) < 2048
    parsed = json.loads(raw)
    assert parsed["mode"] == "live_agents"
    assert parsed["schema_version"] == bench.SCHEMA_VERSION
    assert parsed["live_agents_executed"] is True
    assert parsed["model"] == "gemini-helium-low"
    assert parsed["pairs"] == 2
    assert parsed["seed"] == 42
    assert parsed["trials_count"] == 16
    assert parsed["verdict"] == "PASS"
    assert parsed["pairing_valid"] is True
    assert parsed["keep_available"] is True
    assert parsed["verified_rate_diff"] == 0.25
    assert parsed["mcnemar_exact_p"] == 0.03125
    assert "results" not in parsed


def test_default_dry_run_live_without_summary_unchanged(capsys) -> None:
    rc = bench.main(["--dry-run-live", "--pairs", "1", "--seed", "7"])
    assert rc == 0
    captured = capsys.readouterr()
    raw = captured.out.strip()
    assert "\n" in raw
    data = json.loads(raw)
    assert data["mode"] == "dry_run_live"
    assert data["schema_version"] == bench.SCHEMA_VERSION
    assert data["live_agents_executed"] is False
    assert isinstance(data["schedule"], list) and len(data["schedule"]) > 0


def test_default_json_without_summary_unchanged(capsys, tmp_path: Path) -> None:
    rc = bench.main(["--json", "--work-root", str(tmp_path)])
    assert rc == 0
    captured = capsys.readouterr()
    raw = captured.out.strip()
    assert "\n" in raw
    data = json.loads(raw)
    assert data["schema_version"] == bench.SCHEMA_VERSION
    assert "ok" in data
    assert "checks_passed" in data
    assert "checks_total" in data
