"""Unit tests for scripts/closed_loop_org_benchmark.py."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "closed_loop_org_benchmark.py"


def _load_script_module() -> Any:
    spec = importlib.util.spec_from_file_location("scripts_closed_loop_org_benchmark", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_summarize_report_expected_keys() -> None:
    mod = _load_script_module()
    sample_report = {
        "overall_status": "PASSED",
        "unit_verified": True,
        "live_verified": False,
        "monotonic_compounding": True,
        "quality_per_dollar_trajectory": [1.0, 1.5, 2.25],
        "waves": [
            {
                "cost_usd": 0.125,
                "stages": [
                    {"stage": "GOAL", "status": "PASSED"},
                    {"stage": "RESEARCH", "status": "PASSED"},
                ],
            },
            {
                "cost_usd": 0.25,
                "stages": [
                    {"stage": "BUILD", "status": "PASSED"},
                    {"stage": "PROVE", "status": "FAILED"},
                ],
            },
        ],
        "fault_suite": {
            "passed_count": 5,
            "total_count": 5,
        },
    }

    summary = mod._summarize_report(
        sample_report,
        label="test-run",
        git_ref="HEAD",
        wall_clock_ms=123.4567,
        model_label="gemini-helium-low",
        budget_cap_usd=10.0,
    )

    assert summary["verified_objectives"] == 3
    assert summary["total_objectives"] == 4
    assert summary["wall_clock_ms"] == 123.457
    assert summary["cost_usd"] == 0.375
    assert summary["quality_per_dollar_final"] == 2.25
    assert summary["human_interventions"] == 0
    assert summary["fault_injection_recovery"] == "5/5"
    assert summary["honesty_label"] == "unit_verified"


def test_render_markdown_single_and_comparison() -> None:
    mod = _load_script_module()

    single_payload = {
        "overall_status": "PASSED",
        "verified_objectives": 18,
        "total_objectives": 18,
        "wall_clock_ms": 42.125,
        "cost_usd": 0.5,
        "quality_per_dollar_final": 2.0,
        "fault_injection_recovery": "5/5",
        "honesty_label": "unit_verified",
    }
    single_md = mod.render_markdown(single_payload)
    assert "# Closed-Loop Org Benchmark — Single Run" in single_md
    assert "`18/18`" in single_md
    assert "`5/5`" in single_md
    assert "`unit_verified`" in single_md

    base = {
        "label": "v2.11.0",
        "git_ref": "v2.11.0 (abc1234)",
        "overall_status": "PASSED",
        "verified_objectives": 18,
        "total_objectives": 18,
        "wall_clock_ms": 50.0,
        "cost_usd": 0.6,
        "quality_per_dollar_final": 1.8,
        "monotonic_compounding": True,
        "human_interventions": 0,
        "fault_injection_recovery": "5/5",
        "honesty_label": "unit_verified",
    }
    head = {
        **base,
        "label": "HEAD",
        "git_ref": "HEAD (def5678)",
        "wall_clock_ms": 40.0,
        "cost_usd": 0.5,
        "quality_per_dollar_final": 2.0,
    }
    comparison_payload = {
        "mode": "head_to_head_comparison",
        "timestamp_utc": "2026-12-22T00:00:00Z",
        "model_label": "gemini-helium-low",
        "waves": 3,
        "budget_cap_usd": 10.0,
        "honesty_note": "Deterministic unit_verified benchmark.",
        "base": base,
        "head": head,
        "deltas": {
            "verified_objectives": 0,
            "wall_clock_ms": -10.0,
            "cost_usd": -0.1,
            "quality_per_dollar_final": 0.2,
            "fault_injection_passed": 0,
        },
        "regressions": [],
    }
    comp_md = mod.render_markdown(comparison_payload)
    assert "# Closed-Loop Org Benchmark — Head-to-Head Comparison" in comp_md
    assert "v2.11.0 (abc1234)" in comp_md
    assert "HEAD (def5678)" in comp_md
    assert "## Regressions" in comp_md
    assert "None detected on deterministic benchmark metrics." in comp_md


def test_main_single_run_writes_json_and_md(tmp_path: Path) -> None:
    mod = _load_script_module()
    json_out = tmp_path / "out" / "bench.json"
    md_out = tmp_path / "out" / "bench.md"

    rc = mod.main(
        [
            "--repo-root",
            str(REPO_ROOT),
            "--waves",
            "1",
            "--budget-cap-usd",
            "10.0",
            "--json-out",
            str(json_out),
            "--md-out",
            str(md_out),
        ]
    )

    assert rc == 0
    assert json_out.is_file()
    assert md_out.is_file()

    payload = json.loads(json_out.read_text(encoding="utf-8"))
    assert payload["overall_status"] == "PASSED"
    assert payload["human_interventions"] == 0
    assert payload["honesty_label"] == "unit_verified"
    assert payload["fault_injection_recovery"] == "5/5"

    md_text = md_out.read_text(encoding="utf-8")
    assert "# Closed-Loop Org Benchmark — Single Run" in md_text


def test_run_comparison_v2_11_0_vs_head(tmp_path: Path) -> None:
    mod = _load_script_module()
    has_tag = (
        subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "--verify", "v2.11.0"],
            capture_output=True,
            text=True,
            check=False,
        ).returncode
        == 0
    )
    if has_tag:
        repo_dir = REPO_ROOT
    else:
        repo_dir = tmp_path / "shallow_repo"
        shutil.copytree(REPO_ROOT / "fractalpus", repo_dir / "fractalpus")
        if (REPO_ROOT / "benchmarks").is_dir():
            shutil.copytree(REPO_ROOT / "benchmarks", repo_dir / "benchmarks")
        subprocess.run(["git", "init", str(repo_dir)], capture_output=True, text=True, check=True)
        subprocess.run(
            ["git", "-C", str(repo_dir), "config", "user.email", "ci@example.com"],
            capture_output=True,
            text=True,
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(repo_dir), "config", "user.name", "CI Test"],
            capture_output=True,
            text=True,
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(repo_dir), "add", "-A"],
            capture_output=True,
            text=True,
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(repo_dir), "commit", "-m", "init"],
            capture_output=True,
            text=True,
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(repo_dir), "tag", "v2.11.0"],
            capture_output=True,
            text=True,
            check=True,
        )

    payload = mod.run_comparison(
        repo_dir,
        base_ref="v2.11.0",
        head_ref="HEAD",
        waves=1,
        budget_cap_usd=10.0,
    )

    assert payload["mode"] == "head_to_head_comparison"
    assert "schema_version" in payload
    assert "base" in payload
    assert "head" in payload
    assert "deltas" in payload
    assert "regressions" in payload
    assert isinstance(payload["deltas"], dict)
    assert isinstance(payload["regressions"], list)
    assert payload["base"]["fault_injection_recovery"] == "5/5"
    assert payload["head"]["fault_injection_recovery"] == "5/5"
