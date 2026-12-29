"""Real behavioral contract tests for ``fractalpus frontier-evolution`` CLI (Pillar F2)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

from fractalpus.arena_v2.coevolving_shadow_ring import HOLDOUT_SEAL_SHA256
from fractalpus.commands.frontier_evolution_cmd import ORGAN_ID
from fractalpus.octopus_ledger.emitter import read_ledger_events

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_cli(*args: str, state_dir: Path | None = None) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, "-m", "fractalpus.cli", "frontier-evolution", *args]
    env = os.environ.copy()
    existing_py = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{existing_py}" if existing_py else str(REPO_ROOT)
    if state_dir is not None:
        env["FRACTALPUS_OPS_DIR"] = str(state_dir)
    return subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )


def _parse_json(proc: subprocess.CompletedProcess[str]) -> dict:
    assert proc.stdout.strip(), f"Expected JSON stdout, got empty. stderr={proc.stderr!r}"
    data = json.loads(proc.stdout)
    assert isinstance(data, dict)
    return data


def test_end_to_end_composition_and_ledger_receipts(tmp_path: Path) -> None:
    state_dir = tmp_path / "ops_state"

    # 1. cvt-step
    proc_cvt = _run_cli(
        "cvt-step",
        "--state-dir", str(state_dir),
        "--dims", "4",
        "--niches", "12",
        "--seed", "42",
        "--steps", "3",
        "--json",
        state_dir=state_dir,
    )
    assert proc_cvt.returncode == 0, proc_cvt.stderr
    cvt = _parse_json(proc_cvt)
    assert cvt["ok"] is True
    assert cvt["command"] == "cvt-step"
    assert len(cvt["centroid_version"]) == 64
    assert cvt["accepted_count"] >= 1
    assert 0.0 < cvt["coverage"] <= 1.0
    assert len(cvt["emitter_stats"]) == 3
    assert cvt["sigma_bounds_ok"] is True
    assert cvt["behavioral_delta"]["changed"] is True

    # 2. dgm-lineage: add root, child, select parent
    proc_root = _run_cli(
        "dgm-lineage",
        "--state-dir", str(state_dir),
        "--add-node", "root-v1",
        "--score", "0.75",
        "--artifact-kind", "strategy",
        "--seed", "7",
        "--json",
        state_dir=state_dir,
    )
    assert proc_root.returncode == 0, proc_root.stderr
    root_data = _parse_json(proc_root)
    assert root_data["ok"] is True
    assert root_data["lineage_stats"]["node_count"] == 1

    proc_child = _run_cli(
        "dgm-lineage",
        "--state-dir", str(state_dir),
        "--add-node", "child-v1",
        "--parent-id", "root-v1",
        "--score", "0.85",
        "--select-parent",
        "--seed", "7",
        "--json",
        state_dir=state_dir,
    )
    assert proc_child.returncode == 0, proc_child.stderr
    child_data = _parse_json(proc_child)
    assert child_data["ok"] is True
    assert child_data["lineage_stats"]["node_count"] == 2
    assert child_data["lineage_stats"]["edge_count"] == 1
    probs = child_data["selection_probabilities"]
    assert {"root-v1", "child-v1"}.issubset(probs)
    assert len(probs) == 2
    assert abs(sum(probs.values()) - 1.0) < 1e-9
    # Child has higher score AND fewer children (0 vs 1), so higher selection probability.
    assert probs["child-v1"] > probs["root-v1"]
    assert child_data["parent_selection_receipt"]["selected_node_id"] in {"root-v1", "child-v1"}

    # 3. pareto-tournament
    proc_pareto = _run_cli(
        "pareto-tournament",
        "--state-dir", str(state_dir),
        "--seed", "42",
        "--budget-id", "cli-test-budget-v1",
        "--json",
        state_dir=state_dir,
    )
    assert proc_pareto.returncode == 0, proc_pareto.stderr
    pareto = _parse_json(proc_pareto)
    assert pareto["ok"] is True
    assert pareto["command"] == "pareto-tournament"
    assert pareto["budget_id"] == "cli-test-budget-v1"
    assert len(pareto["resolved_families"]) >= 1
    assert len(pareto["frontier"]) == 2
    assert len(pareto["promoted"]) == 2
    assert len(pareto["rejected"]) == 1
    assert pareto["holdout_seal_sha256"] == HOLDOUT_SEAL_SHA256
    assert pareto["freeze_state"]["frozen"] is False
    assert pareto["frontier_invariant_ok"] is True

    # 4. status --json reading shared state_dir
    proc_status = _run_cli(
        "status",
        "--state-dir", str(state_dir),
        "--json",
        state_dir=state_dir,
    )
    assert proc_status.returncode == 0, proc_status.stderr
    status = _parse_json(proc_status)
    assert status["ok"] is True
    assert status["cvt_archive"]["exists"] is True
    assert status["cvt_archive"]["elite_count"] >= 1
    assert status["cvt_archive"]["centroid_version"] == cvt["centroid_version"]
    assert status["dgm_lineage"]["exists"] is True
    assert status["dgm_lineage"]["node_count"] == 2
    assert status["dgm_lineage"]["edge_count"] == 1
    assert status["pareto_arena"]["exists"] is True
    assert status["pareto_arena"]["frontier_count"] == 2
    assert status["negative_ledger"]["exists"] is True
    assert status["negative_ledger"]["count"] >= 1
    assert len(status["resolved_families"]) >= 1

    # 5. Verify DecisionContractV1 + DecisionEffectV1 receipts in ledger
    events = read_ledger_events(ops_dir=state_dir)
    cli_events = [e for e in events if e.get("capability_id") == ORGAN_ID]
    assert len(cli_events) >= 4
    phases = {e.get("phase") for e in cli_events}
    assert {"cvt-step", "dgm-lineage", "pareto-tournament", "status"}.issubset(phases)
    for ev in cli_events:
        detail = ev.get("detail") or {}
        contract = detail.get("decision_contract") or {}
        effect = detail.get("decision_effect") or {}
        assert contract.get("schema_version") == "DecisionContractV1"
        assert contract.get("producer_id") == ORGAN_ID
        assert contract.get("identified_consumer") == "fractalpus.cli"
        assert effect.get("schema_version") == "DecisionEffectV1"
        assert effect.get("provenance") == "live_execution"
        assert isinstance(effect.get("behavioral_delta"), dict)


def test_verify_pass_and_injected_violation_exit_code_1(tmp_path: Path) -> None:
    state_dir = tmp_path / "verify_ops"

    proc_pass = _run_cli(
        "verify",
        "--state-dir", str(state_dir),
        "--seed", "42",
        "--fail-on-violation",
        "--json",
        state_dir=state_dir,
    )
    assert proc_pass.returncode == 0, proc_pass.stderr
    report = _parse_json(proc_pass)
    assert report["status"] == "passed"
    assert report["passed_count"] == 4
    assert report["failed_count"] == 0
    assert report["violations"] == []
    check_names = {c["name"] for c in report["checks"]}
    assert check_names == {
        "cvt_map_elites_invariants",
        "cross_family_pareto_soundness",
        "anti_goodhart_and_holdout_seal",
        "dgm_selection_and_runtime_wiring",
    }

    proc_fail = _run_cli(
        "verify",
        "--state-dir", str(state_dir),
        "--seed", "42",
        "--inject-violation",
        "--fail-on-violation",
        "--json",
        state_dir=state_dir,
    )
    assert proc_fail.returncode == 1, proc_fail.stderr
    fail_report = _parse_json(proc_fail)
    assert fail_report["status"] == "failed"
    assert fail_report["failed_count"] >= 1
    assert "injected_synthetic_invariant_violation" in fail_report["violations"]


def test_invalid_inputs_return_exit_code_2(tmp_path: Path) -> None:
    state_dir = tmp_path / "invalid_ops"

    # --dims 0
    p_dims = _run_cli("cvt-step", "--state-dir", str(state_dir), "--dims", "0", "--json", state_dir=state_dir)
    assert p_dims.returncode == 2
    assert _parse_json(p_dims)["ok"] is False

    # --niches 0
    p_niches = _run_cli("cvt-step", "--state-dir", str(state_dir), "--niches", "0", "--json", state_dir=state_dir)
    assert p_niches.returncode == 2
    assert _parse_json(p_niches)["ok"] is False

    # --steps -1
    p_steps = _run_cli("cvt-step", "--state-dir", str(state_dir), "--steps", "-1", "--json", state_dir=state_dir)
    assert p_steps.returncode == 2
    assert _parse_json(p_steps)["ok"] is False

    # Invalid parent ID
    p_parent = _run_cli(
        "dgm-lineage",
        "--state-dir", str(state_dir),
        "--add-node", "orphan",
        "--parent-id", "does-not-exist",
        "--score", "0.5",
        "--json",
        state_dir=state_dir,
    )
    assert p_parent.returncode == 2
    assert _parse_json(p_parent)["ok"] is False

    # Non-finite score
    p_nan = _run_cli(
        "dgm-lineage",
        "--state-dir", str(state_dir),
        "--add-node", "nan-node",
        "--score", "nan",
        "--json",
        state_dir=state_dir,
    )
    assert p_nan.returncode == 2
    assert _parse_json(p_nan)["ok"] is False

    # Malformed candidates JSON
    bad_json = tmp_path / "bad_candidates.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    p_cand = _run_cli(
        "pareto-tournament",
        "--state-dir", str(state_dir),
        "--candidates-json", str(bad_json),
        "--json",
        state_dir=state_dir,
    )
    assert p_cand.returncode == 2
    assert _parse_json(p_cand)["ok"] is False


def test_cvt_dimension_mismatch_on_reload_exits_2(tmp_path: Path) -> None:
    state_dir = tmp_path / "mismatch_ops"
    p_ok = _run_cli(
        "cvt-step",
        "--state-dir", str(state_dir),
        "--dims", "3",
        "--niches", "8",
        "--steps", "1",
        "--json",
        state_dir=state_dir,
    )
    assert p_ok.returncode == 0, p_ok.stderr

    p_mismatch = _run_cli(
        "cvt-step",
        "--state-dir", str(state_dir),
        "--dims", "5",
        "--niches", "8",
        "--steps", "1",
        "--json",
        state_dir=state_dir,
    )
    assert p_mismatch.returncode == 2
    assert _parse_json(p_mismatch)["ok"] is False


def test_pareto_tournament_custom_candidates_json(tmp_path: Path) -> None:
    state_dir = tmp_path / "custom_pareto_ops"
    candidates_file = tmp_path / "candidates.json"
    payload = {
        "candidates": [
            {
                "candidate_id": "custom-high-acc",
                "family": "family_alpha",
                "per_task_objectives": {
                    "t1": {"accuracy": 0.90, "speed": 0.60},
                    "t2": {"accuracy": 0.92, "speed": 0.62},
                    "t3": {"accuracy": 0.89, "speed": 0.59},
                },
                "train_score": 0.88,
                "holdout_score": 0.86,
            },
            {
                "candidate_id": "custom-high-speed",
                "family": "family_beta",
                "per_task_objectives": {
                    "t1": {"accuracy": 0.70, "speed": 0.95},
                    "t2": {"accuracy": 0.72, "speed": 0.93},
                    "t3": {"accuracy": 0.69, "speed": 0.94},
                },
                "train_score": 0.84,
                "holdout_score": 0.82,
            },
            {
                "candidate_id": "custom-dominated",
                "family": "family_alpha",
                "per_task_objectives": {
                    "t1": {"accuracy": 0.40, "speed": 0.40},
                    "t2": {"accuracy": 0.42, "speed": 0.41},
                    "t3": {"accuracy": 0.39, "speed": 0.38},
                },
                "train_score": 0.42,
                "holdout_score": 0.40,
            },
        ]
    }
    candidates_file.write_text(json.dumps(payload), encoding="utf-8")

    proc = _run_cli(
        "pareto-tournament",
        "--state-dir", str(state_dir),
        "--budget-id", "custom-budget-v1",
        "--candidates-json", str(candidates_file),
        "--json",
        state_dir=state_dir,
    )
    assert proc.returncode == 0, proc.stderr
    result = _parse_json(proc)
    assert result["ok"] is True
    frontier_ids = {item["candidate_id"] for item in result["frontier"]}
    assert frontier_ids == {"custom-high-acc", "custom-high-speed"}
    rejected_ids = {item["candidate_id"] for item in result["rejected"]}
    assert rejected_ids == {"custom-dominated"}
    assert result["frontier_invariant_ok"] is True
