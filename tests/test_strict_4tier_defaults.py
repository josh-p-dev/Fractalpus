"""Regression tests for Wave 8 Epic D strict 4-tier defaults and canary comparison."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = REPO_ROOT / "fractalpus.config.json"
CANARY_HARNESS = REPO_ROOT / "benchmarks" / "canary_harness.py"


def _sample_v140_baseline() -> dict:
    return {
        "version_label": "v1.4.0",
        "scenarios": [
            {"id": "s1", "name": "scenario_1", "passed": True, "wall_clock_ms": 120.5},
            {"id": "s2", "name": "scenario_2", "passed": True, "wall_clock_ms": 85.0},
        ],
        "summary": {
            "total": 2,
            "passed": 2,
            "failed": 0,
            "pass_rate": 1.0,
            "total_wall_clock_ms": 205.5,
        },
    }


def test_strict_4tier_config_defaults() -> None:
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    topology = cfg["topology"]

    assert topology["l2_enforce_mode"] == "strict"
    assert topology["l2_direct_edit_soft_limit"] == 0
    assert topology["fanout_law"]["L2"] == "org_bus:L3"
    assert topology["fanout_law"]["L3"] == "swarm:subagent"


def test_canary_compare_against_v140_baseline(tmp_path: Path) -> None:
    baseline = _sample_v140_baseline()
    baseline_path = tmp_path / "scorecard_v1.4.0.json"
    baseline_path.write_text(json.dumps(baseline, indent=2), encoding="utf-8")

    # Synthetic v1.5.0 candidate scorecard matching baseline pass/fail with slightly lower latency.
    candidate = json.loads(json.dumps(baseline))
    candidate["version_label"] = "v1.5.0"
    for scenario in candidate["scenarios"]:
        scenario["wall_clock_ms"] = round(max(0.0, float(scenario["wall_clock_ms"]) - 10.0), 2)
    candidate["summary"]["total_wall_clock_ms"] = round(
        sum(float(s["wall_clock_ms"]) for s in candidate["scenarios"]),
        2,
    )

    candidate_path = tmp_path / "scorecard_v1.5.0.json"
    candidate_path.write_text(json.dumps(candidate, indent=2), encoding="utf-8")

    out_json = tmp_path / "compare.json"
    out_md = tmp_path / "compare.md"

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(CANARY_HARNESS),
            "compare",
            "--baseline",
            str(baseline_path),
            "--candidate",
            str(candidate_path),
            "--out-json",
            str(out_json),
            "--out-md",
            str(out_md),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    delta = json.loads(proc.stdout)
    assert delta["verdict"] == "PASS"
    assert delta["baseline_version"] == "v1.4.0"
    assert delta["candidate_version"] == "v1.5.0"
    assert delta["pass_rate_delta"] == 0.0
    assert delta["passed_delta"] == 0
    assert delta["wall_clock_ms_delta"] < 0
    assert delta["regressions"] == []
    assert out_json.is_file()
    assert out_md.is_file()
    md = out_md.read_text(encoding="utf-8")
    assert "Pass Rate Delta" in md
    assert "Wall Clock Delta (ms)" in md
