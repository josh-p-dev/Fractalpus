"""Behavioral tests for WN6-04: 4-Rung Taste-the-Sauce Crystallizer & Jev 1.16 Portal Compiler."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from fractalpus.commands import discover_commands
from fractalpus.smartscripts.dag import PLAN_SCHEMA_VERSION, DagPlan
from fractalpus.smartscripts.jev_s1_adapter import HOSTED_JEV_MODEL_ID, ConformalGate
from fractalpus.smartscripts.taste_sauce_crystallizer import (
    RUNG_0_BLOOD_DETERMINISTIC,
    RUNG_1_JEV_CALIBRATED_GATE,
    RUNG_2_EMBEDDED_DEEPSEEK_S2,
    RUNG_3_FRONTIER_AGENTIC_S2,
    compile_portal_manifest,
    crystallize_traces,
    mine_expensive_success_trajectories,
    partition_step_to_rung,
    partition_trajectory_rungs,
    verify_portal_equivalence,
)


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> Path:
    path.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n",
        encoding="utf-8",
    )
    return path


def test_mine_structured_and_event_stream_with_secret_redaction(tmp_path: Path) -> None:
    """Mines repeated Expensive-Success S2 trajectories from both formats and redacts secrets."""
    structured_path = _write_jsonl(
        tmp_path / "structured.jsonl",
        [
            {
                "trajectory_id": "s1",
                "status": "succeeded",
                "retries": 2,
                "tokens": 6200,
                "steps": [
                    {
                        "tool_name": "shell",
                        "command_skeleton": "pytest -q --token sk-secret123456",
                        "api_key": "super-secret-value",
                    },
                    {"tool_name": "shell", "command_skeleton": "ruff check ."},
                ],
            },
            {
                "trajectory_id": "s2",
                "status": "succeeded",
                "retries": 1,
                "tokens": 5100,
                "steps": [
                    {
                        "tool_name": "shell",
                        "command_skeleton": "pytest -q --token ghp_abcdef1234567890",
                    },
                    {"tool_name": "shell", "command_skeleton": "ruff check ."},
                ],
            },
            {
                "trajectory_id": "failed_traj",
                "status": "failed",
                "exit_code": 1,
                "retries": 5,
                "steps": [
                    {"tool_name": "shell", "command_skeleton": "pytest -q"},
                ],
            },
        ],
    )

    clusters = mine_expensive_success_trajectories(structured_path, min_occurrences=2)
    assert len(clusters) == 1
    assert clusters[0].occurrences == 2
    rep_steps = clusters[0].representative.steps
    serialized = json.dumps(rep_steps)
    assert "sk-secret123456" not in serialized
    assert "super-secret-value" not in serialized
    assert "<REDACTED>" in serialized

    # Raw cognitive_traces.jsonl v2.0 event stream grouped by session_id
    events_path = _write_jsonl(
        tmp_path / "events.jsonl",
        [
            {"session_id": "sess-a", "tool_name": "shell", "command_skeleton": "git status", "exit_code": 1, "duration_ms": 6000},
            {"session_id": "sess-a", "tool_name": "shell", "command_skeleton": "git status", "exit_code": 0, "duration_ms": 6000},
            {"session_id": "sess-b", "tool_name": "shell", "command_skeleton": "git status", "exit_code": 1, "duration_ms": 6000},
            {"session_id": "sess-b", "tool_name": "shell", "command_skeleton": "git status", "exit_code": 0, "duration_ms": 6000},
        ],
    )
    event_clusters = mine_expensive_success_trajectories(events_path, min_occurrences=2)
    assert len(event_clusters) == 1
    assert event_clusters[0].occurrences == 2
    assert set(event_clusters[0].trajectory_ids) == {"sess-a", "sess-b"}


def test_four_rung_partitioning_and_three_outcome_conformal_gate() -> None:
    """Partitions all 4 rungs and enforces 3-outcome ConformalGate (act/escalate/hold, no 0.5 cutoff)."""
    gate = ConformalGate(act_threshold=0.80, hold_threshold=0.40)

    steps = [
        {"id": "s0", "tool_name": "python", "code": "def add(a, b): return a + b"},
        {"id": "s1", "tool_name": "shell", "command_skeleton": "review security policy"},
        {"id": "s2", "tool_name": "llm", "command_skeleton": "synthesize structured_extract json"},
        {"id": "s3", "tool_name": "agent", "command_skeleton": "multi_file architecture redesign"},
    ]
    assignments = partition_trajectory_rungs(steps, conformal_gate=gate, offline=True)
    rungs = [a.rung for a in assignments]
    assert rungs == [
        RUNG_0_BLOOD_DETERMINISTIC,
        RUNG_1_JEV_CALIBRATED_GATE,
        RUNG_2_EMBEDDED_DEEPSEEK_S2,
        RUNG_3_FRONTIER_AGENTIC_S2,
    ]
    assert assignments[0].gate_decision == "act"
    assert assignments[1].gate_decision == "escalate"

    # Destructive step must be held (never silently run as Rung 0)
    destructive = partition_step_to_rung(
        {"id": "danger", "command_skeleton": "rm -rf /important"},
        conformal_gate=gate,
        offline=True,
    )
    assert destructive.gate_decision == "hold"
    assert destructive.rung == RUNG_3_FRONTIER_AGENTIC_S2


def test_hosted_jev_vs_offline_ast_fallback_receipts() -> None:
    """Hosted Jev emits honest hosted_jev receipt; offline AST distinguishes pure vs impure code."""
    seen_wire_types: list[str] = []

    def fake_ask_pack(state: Any, questions: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        seen_wire_types.extend(q["type"] for q in questions)
        return {
            "status": "ok",
            "answered_model": HOSTED_JEV_MODEL_ID,
            "latency_ms": 18.5,
            "input_tokens": 100,
            "output_tokens": 24,
            "answer": {
                "rung_choice": RUNG_0_BLOOD_DETERMINISTIC,
                "determinism_score": 0.93,
                "safety_veto": False,
            },
        }

    hosted = partition_step_to_rung(
        {"id": "h0", "command_skeleton": "pytest -q"},
        offline=False,
        ask_pack_fn=fake_ask_pack,
    )
    assert hosted.receipt_source == "hosted_jev"
    assert hosted.receipt["model"] == HOSTED_JEV_MODEL_ID
    assert hosted.gate_decision == "act"
    assert hosted.rung == RUNG_0_BLOOD_DETERMINISTIC
    assert set(seen_wire_types) == {"choice", "score", "noul"}
    assert "json" not in seen_wire_types

    # Middle uncertainty band (0.60 between hold=0.40 and act=0.80) -> escalate, never Rung 0
    def uncertain_ask_pack(state: Any, questions: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        return {
            "status": "ok",
            "answer": {
                "rung_choice": RUNG_0_BLOOD_DETERMINISTIC,
                "determinism_score": 0.60,
                "safety_veto": False,
            },
        }

    uncertain = partition_step_to_rung(
        {"id": "h1", "command_skeleton": "pytest -q"},
        offline=False,
        ask_pack_fn=uncertain_ask_pack,
    )
    assert uncertain.gate_decision == "escalate"
    assert uncertain.rung != RUNG_0_BLOOD_DETERMINISTIC

    # Offline AST analysis differentiates pure vs side-effecting Python code
    pure_res = partition_step_to_rung(
        {"id": "p0", "code": "def square(x): return x * x"},
        offline=True,
    )
    impure_res = partition_step_to_rung(
        {"id": "p1", "code": "import subprocess, random\nsubprocess.run(['echo', str(random.random())])"},
        offline=True,
    )
    assert pure_res.receipt_source == "deterministic_fallback"
    assert pure_res.receipt["ast_determinism_signals"]["is_pure"] is True
    assert pure_res.rung == RUNG_0_BLOOD_DETERMINISTIC

    assert impure_res.receipt_source == "deterministic_fallback"
    assert impure_res.receipt["ast_determinism_signals"]["is_pure"] is False
    assert impure_res.confidence is not None and pure_res.confidence is not None
    assert impure_res.confidence < pure_res.confidence
    assert impure_res.rung != RUNG_0_BLOOD_DETERMINISTIC

    # Failing ask_pack_fn falls back cleanly with receipt_source == "deterministic_fallback"
    def failing_ask_pack(state: Any, questions: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("hosted jev unreachable")

    failed_jev = partition_step_to_rung(
        {"id": "h_fail", "code": "def f(x): return x + 1"},
        offline=False,
        ask_pack_fn=failing_ask_pack,
    )
    assert failed_jev.receipt_source == "deterministic_fallback"
    assert "hosted_jev_error" in failed_jev.receipt or "hosted_jev_status" in failed_jev.receipt


def test_compile_portal_manifest_valid_smartscript_v2_dag() -> None:
    """Compiled portal manifest validates cleanly via DagPlan.from_dict with deterministic sha256."""
    steps = [
        {"id": "prep", "code": "x = 1 + 2"},
        {"id": "gate", "command_skeleton": "review policy"},
        {"id": "synth", "command_skeleton": "synthesize report"},
        {"id": "esc", "command_skeleton": "multi_file redesign"},
    ]
    assignments = partition_trajectory_rungs(steps, offline=True)
    m1 = compile_portal_manifest("portal-test", assignments, motif_key="motif-abc")
    m2 = compile_portal_manifest("portal-test", assignments, motif_key="motif-abc")

    assert m1.schema_version == PLAN_SCHEMA_VERSION
    assert m1.dag_sha256 == m2.dag_sha256
    validated = DagPlan.from_dict(m1.dag)
    kinds = [n.kind for n in validated.nodes]
    assert kinds == ["det", "jev_s1", "embedded_s2", "escalate_s2"]


def test_differential_equivalence_and_sequential_e_value_promotion() -> None:
    """Enforces 100% canonical equivalence, e_value >= 20.0 floor, and rejects < 20.0 threshold."""
    with pytest.raises(ValueError, match="MIN_E_VALUE_FLOOR"):
        verify_portal_equivalence(recorded_io_vectors=[], e_value_threshold=19.9)

    # 12 matching vectors -> SymmetricEProcess(p1=0.75) gives (1.5)^12 = 129.74 >= 20.0
    matching_vecs = [{"input": {"x": i}, "output": {"y": i * 2}} for i in range(12)]
    passed = verify_portal_equivalence(
        recorded_io_vectors=matching_vecs,
        candidate_fn=lambda inp: {"y": inp["x"] * 2},
        e_value_threshold=20.0,
    )
    assert passed.canonical_equivalence is True
    assert passed.e_value >= 20.0
    assert passed.auto_promoted is True
    assert passed.promotion_status == "auto_promoted"

    # Mismatch fails closed
    mismatch = verify_portal_equivalence(
        recorded_io_vectors=matching_vecs,
        candidate_fn=lambda inp: {"y": inp["x"] * 2 + (1 if inp["x"] == 5 else 0)},
        e_value_threshold=20.0,
    )
    assert mismatch.canonical_equivalence is False
    assert mismatch.auto_promoted is False
    assert mismatch.promotion_status == "candidate_unverified"

    # Low vector count (< 20.0 e-value) fails closed
    low_vecs = [{"input": {"x": i}, "output": {"y": i * 2}} for i in range(3)]
    low = verify_portal_equivalence(
        recorded_io_vectors=low_vecs,
        candidate_fn=lambda inp: {"y": inp["x"] * 2},
        e_value_threshold=20.0,
    )
    assert low.canonical_equivalence is True
    assert low.e_value < 20.0
    assert low.auto_promoted is False

    # Missing candidate_output / candidate_fn / candidate_outputs MUST fail closed (no tautology!)
    missing_cand = verify_portal_equivalence(
        recorded_io_vectors=matching_vecs,
        e_value_threshold=20.0,
    )
    assert missing_cand.canonical_equivalence is False
    assert missing_cand.auto_promoted is False
    assert missing_cand.promotion_status == "candidate_unverified"
    assert missing_cand.reason == "missing_candidate_output_for_differential_verification"


def test_cli_discovery_and_end_to_end_execution(tmp_path: Path) -> None:
    """Drop-in CLI cell is auto-discovered and executes end-to-end with fail-closed validation."""
    commands = discover_commands()
    assert "crystallize" in commands

    repo_root = str(Path(__file__).resolve().parents[1])
    cli_env = {**os.environ, "PYTHONPATH": repo_root}

    # Verify --help exits 0 cleanly (catches argparse % formatting bugs)
    help_proc = subprocess.run(
        [sys.executable, "-m", "fractalpus", "crystallize", "--help"],
        capture_output=True,
        text=True,
        env=cli_env,
        check=False,
    )
    assert help_proc.returncode == 0, help_proc.stderr

    traces_file = _write_jsonl(
        tmp_path / "traces.jsonl",
        [
            {
                "trajectory_id": f"t-{i}",
                "status": "succeeded",
                "retries": 2,
                "steps": [{"id": "s0", "code": "def f(x): return x + 1"}],
                "io_vectors": [
                    {"input": {"x": j}, "output": {"y": j + 1}, "candidate_output": {"y": j + 1}}
                    for j in range(6)
                ],
            }
            for i in range(3)
        ],
    )
    out_dir = tmp_path / "portals"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "crystallize",
            "--traces",
            str(traces_file),
            "--json",
            "--offline",
            "--out-dir",
            str(out_dir),
            "--promote",
        ],
        capture_output=True,
        text=True,
        env=cli_env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["portals_compiled"] == 1
    assert payload["auto_promoted_count"] == 1
    assert len(payload["exported_files"]) == 1
    assert Path(payload["exported_files"][0]).exists()

    # Fail closed on missing file (exit code 2)
    missing = subprocess.run(
        [sys.executable, "-m", "fractalpus", "crystallize", "--traces", str(tmp_path / "missing.jsonl"), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing.returncode == 2

    # Fail closed on e_value_threshold < 20.0 (exit code 2)
    bad_eval = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "crystallize",
            "--traces",
            str(traces_file),
            "--e-value-threshold",
            "10.0",
            "--json",
            "--offline",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_eval.returncode == 2


def test_large_trace_batch_zero_silent_truncation(tmp_path: Path) -> None:
    """Processes >100 trajectories with zero silent truncation or invented caps."""
    total_trajs = 125
    rows = [
        {
            "trajectory_id": f"batch-{i}",
            "status": "succeeded",
            "expensive": True,
            "steps": [{"id": "s0", "code": "def identity(v): return v"}],
        }
        for i in range(total_trajs)
    ]
    traces_file = _write_jsonl(tmp_path / "large.jsonl", rows)
    report = crystallize_traces(traces_file, min_occurrences=2, offline=True)
    assert report.clusters_mined == 1
    assert report.portals[0]["occurrences"] == total_trajs
