"""Behavioral tests for SING-44C Strangler-Fig decomposition of scripts/ci_failure_triage.py."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from scripts import ci_failure_triage as triage
from scripts.ci_triage_cells import cli as cell_cli
from scripts.ci_triage_cells import constants as cell_constants
from scripts.ci_triage_cells import graveyard_store as cell_graveyard
from scripts.ci_triage_cells import pipeline as cell_pipeline
from scripts.ci_triage_cells import s0_parser as cell_s0
from scripts.ci_triage_cells import s1_jev as cell_s1
from scripts.ci_triage_cells import s2_explorer as cell_s2

REPO_ROOT = Path(__file__).resolve().parent.parent
TRIAGE_SCRIPT = REPO_ROOT / "scripts" / "ci_failure_triage.py"


def _synthetic_s1_for(family_id: str, failure_class: str, confidence: float = 0.94) -> Any:
    def _classify(s0_facts: dict[str, Any]) -> dict[str, Any]:
        return {
            "family_id": family_id,
            "failure_class": failure_class,
            "confidence": confidence,
            "reason": f"Synthetic S1 verdict: {family_id}",
            "jev_call_id": f"jev-synth-{family_id}",
            "jev_model": "synthetic-jev",
        }

    return _classify


def test_deterministic_failure_vs_transient_flake_classification() -> None:
    deterministic_log = (
        '  File "scripts/sample_mod.py", line 42, in compute\n'
        "    assert result == expected\n"
        "E       AssertionError: assert 1 == 2\n"
        "FAILED tests/test_sample_mod.py::test_compute - AssertionError: assert 1 == 2\n"
    )
    flake_log = (
        '  File "tests/test_net.py", line 18, in test_fetch\n'
        "E       TimeoutError: upstream runner lost connection (HTTP 503)\n"
        "FAILED tests/test_net.py::test_fetch - TimeoutError: connection reset\n"
    )

    det_res = triage.classify_failure(
        deterministic_log,
        check_name="pytest-unit",
        s1_classifier=_synthetic_s1_for("test_regression", "test_regression", confidence=0.96),
        s2_synthesizer=lambda s0, s1, **kw: {
            "root_cause_summary": "Deterministic assertion mismatch in compute().",
            "fix_prescription": "Fix compute() return value to match expected contract.",
            "verification_command": "pytest tests/test_sample_mod.py -q",
            "target_files": ["scripts/sample_mod.py"],
            "confidence": 0.95,
        },
    )
    flake_res = triage.classify_failure(
        flake_log,
        check_name="pytest-integration",
        s1_classifier=_synthetic_s1_for("timeout_flake", "timeout_flake", confidence=0.89),
        s2_synthesizer=lambda s0, s1, **kw: {
            "root_cause_summary": "Transient HTTP 503 runner timeout.",
            "fix_prescription": "Rerun failed job with backoff and remove external wait.",
            "verification_command": "pytest tests/test_net.py -q",
            "target_files": ["tests/test_net.py"],
            "confidence": 0.87,
        },
    )

    assert det_res["engine"] == "3gear_s0_s1_s2"
    assert det_res["failure_class"] == "test_regression"
    assert det_res["family_id"] == "test_regression"
    assert det_res["nodeids"] == ["tests/test_sample_mod.py::test_compute"]
    assert "scripts/sample_mod.py:42" in det_res["anchors"]
    assert det_res["verification_command"] == "pytest tests/test_sample_mod.py -q"
    assert "compute()" in det_res["fix_prescription"]

    assert flake_res["engine"] == "3gear_s0_s1_s2"
    assert flake_res["failure_class"] == "timeout_flake"
    assert flake_res["family_id"] == "timeout_flake"
    assert flake_res["nodeids"] == ["tests/test_net.py::test_fetch"]
    assert "tests/test_net.py:18" in flake_res["anchors"]
    assert flake_res["fingerprint"] != det_res["fingerprint"]


def test_offline_mode_preserves_s0_facts_without_semantic_guessing() -> None:
    raw = (
        '  File "fractalpus/core.py", line 77, in run\n'
        "E       TimeoutError: timed out waiting for socket\n"
        "FAILED tests/test_core.py::test_run - TimeoutError: timed out\n"
    )
    res = triage.classify_failure(raw, offline=True)
    assert res["engine"] == "s0_offline"
    assert res["failure_class"] == "unknown"
    assert res["family_id"] == "unknown"
    assert res["nodeids"] == ["tests/test_core.py::test_run"]
    assert "fractalpus/core.py:77" in res["anchors"]
    assert res["fingerprint"].startswith("sha256:")


def test_cell_modules_import_cleanly_and_match_facade_behavior(tmp_path: Path) -> None:
    assert cell_constants.SCHEMA_VERSION == triage.SCHEMA_VERSION
    assert cell_s0.extract_anchors is triage.extract_anchors
    assert cell_s1._default_s1_jev_client is triage._default_s1_jev_client
    assert cell_s2._run_readonly_s2_tool is triage._run_readonly_s2_tool
    assert cell_graveyard.record_friction_family_occurrence is triage.record_friction_family_occurrence
    assert cell_pipeline._build_sniper_brief is triage._build_sniper_brief
    assert cell_cli.format_markdown is triage.format_markdown

    sample = tmp_path / "sample.py"
    sample.write_text("alpha = 1\nbeta = 2\n", encoding="utf-8")
    assert cell_s2._run_readonly_s2_tool(tmp_path, "read_file", {"path": "sample.py"}) == "alpha = 1\nbeta = 2"
    assert cell_s2._run_readonly_s2_tool(tmp_path, "read_file", {"path": "../escape.py"}).startswith("error:")


def test_graveyard_repeat_ingestion_increments_hits_and_promotes_candidate(
    tmp_path: Path,
) -> None:
    raw = "FAILED tests/test_flake.py::test_retry - TimeoutError: timed out\n"
    result = {
        "failure_class": "timeout_flake",
        "anchors": ["tests/test_flake.py:12"],
        "evidence_snippet": "TimeoutError: timed out",
        "reason": "Transient runner timeout",
        "verification_command": "pytest tests/test_flake.py",
    }

    first = cell_graveyard.ingest_failure_to_graveyard(
        result, raw, tmp_path, graveyard_graph_loader=lambda: None
    )
    second = cell_graveyard.ingest_failure_to_graveyard(
        result, raw, tmp_path, graveyard_graph_loader=lambda: None
    )

    assert first["hit_count"] == 1
    assert first["antibody_state"] == "candidate"
    assert second["scar_id"] == first["scar_id"]
    assert second["hit_count"] == 2
    assert second["antibody_state"] == "active"

    index_data = json.loads((tmp_path / ".ops" / "graveyard_scars_index.json").read_text(encoding="utf-8"))
    assert any(s["scar_id"] == second["scar_id"] for s in index_data["scars"])


def test_standalone_cli_help_and_offline_stdin() -> None:
    help_proc = subprocess.run(
        [sys.executable, "-B", str(TRIAGE_SCRIPT), "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_proc.returncode == 0
    assert "--offline" in help_proc.stdout
    assert "--ingest-graveyard" in help_proc.stdout
    assert "--format" in help_proc.stdout

    stdin_proc = subprocess.run(
        [sys.executable, "-B", str(TRIAGE_SCRIPT), "--stdin", "--offline", "--format", "json"],
        cwd=str(REPO_ROOT),
        input="FAILED tests/test_cli_demo.py::test_case - AssertionError: boom\n",
        capture_output=True,
        text=True,
        check=False,
    )
    assert stdin_proc.returncode == 0
    payload = json.loads(stdin_proc.stdout)
    assert payload["engine"] == "s0_offline"
    assert payload["nodeids"] == ["tests/test_cli_demo.py::test_case"]
    assert payload["failure_class"] == "unknown"


def test_triage_pr_failure_classifies_flake_and_deterministic_checks() -> None:
    pr_payload = {
        "number": 9001,
        "headRefOid": "abc123def456",
        "headRefName": "feat/demo",
        "statusCheckRollup": [
            {
                "name": "pytest-win",
                "conclusion": "FAILURE",
                "title": "Runner timeout",
                "summary": "Connection reset by peer",
            }
        ],
    }
    report = triage.triage_pr_failure(
        pr_payload,
        failed_log_text="FAILED tests/test_win.py::test_sock - TimeoutError: reset\n",
        s1_classifier=_synthetic_s1_for("timeout_flake", "timeout_flake"),
        s2_synthesizer=lambda s0, s1, **kw: {
            "root_cause_summary": "Transient network reset on Windows runner.",
            "fix_prescription": "Retry connection with bounded backoff.",
            "verification_command": "pytest tests/test_win.py -q",
        },
    )
    assert report["pr_number"] == 9001
    assert report["family_id"] == "timeout_flake"
    assert report["failure_class"] == "timeout_flake"
    assert report["failed_nodeids"] == ["tests/test_win.py::test_sock"]
    assert "backoff" in report["remediation"].lower()
