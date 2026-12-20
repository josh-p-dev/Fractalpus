"""Deterministic and contract tests for Epic L-3 calibrated topology arena."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import string
import sys
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from benchmarks.topology_arena_l1 import (  # noqa: E402
    CALIBRATION_BAND_HIGH,
    CALIBRATION_BAND_LOW,
    L3_LIVE_TOPOLOGIES,
    L3_SCHEMA_VERSION,
    MIN_CALIBRATION_TASKS_PER_REGIME,
    BudgetSpec,
    evaluate_code_submission_blind,
    evaluate_live_arena_trials,
    freeze_experiment_manifest,
    generate_l3_code_tasks,
    validate_calibration_band,
    verify_manifest_integrity,
)

_HEX_CHARS = frozenset(string.hexdigits)
_EXPECTED_TOPOLOGIES = (
    "strong_single_agent",
    "matched_budget_best_of_n",
    "fractalpus_4tier",
    "debate_crossover",
    "flat_peer_guild",
)
_REQUIRED_TASK_FIELDS = frozenset(
    {
        "task_id",
        "regime",
        "regime_label",
        "difficulty",
        "title",
        "prompt",
        "starter_files",
        "required_files",
        "required_symbols",
        "oracle_test_code",
        "hidden_edge_cases",
        "task_sha256",
    }
)


def _is_sha256_hex(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in _HEX_CHARS for ch in value)
    )


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_synthetic_task(
    task_id: str = "L3-SYN-000",
    regime: str = "R1",
) -> dict[str, Any]:
    starter_files = {
        "math_ops.py": "def add(a: int, b: int) -> int:\n    return 0\n",
        "agg_ops.py": (
            "from math_ops import add\n\n"
            "def sum_pair_plus_one(a: int, b: int) -> int:\n"
            "    return add(a, b)\n"
        ),
        "runner.py": (
            "from agg_ops import sum_pair_plus_one\n\n"
            "def run(a: int, b: int) -> int:\n"
            "    return sum_pair_plus_one(a, b)\n"
        ),
    }
    oracle_test_code = (
        "import unittest\n"
        "from runner import run\n\n"
        "class TestSynthetic(unittest.TestCase):\n"
        "    def test_basic(self):\n"
        "        self.assertEqual(run(2, 3), 6)\n"
        "    def test_zero(self):\n"
        "        self.assertEqual(run(0, 0), 1)\n"
        "    def test_negative(self):\n"
        "        self.assertEqual(run(-4, 1), -2)\n"
    )
    payload = {
        "task_id": task_id,
        "regime": regime,
        "regime_label": "synthetic_test_regime",
        "difficulty": 3,
        "title": f"Synthetic task {task_id}",
        "prompt": "Fix add and sum_pair_plus_one across modules.",
        "starter_files": starter_files,
        "required_files": ["math_ops.py", "agg_ops.py", "runner.py"],
        "required_symbols": {
            "math_ops.py": ["add"],
            "agg_ops.py": ["sum_pair_plus_one"],
            "runner.py": ["run"],
        },
        "oracle_test_code": oracle_test_code,
        "hidden_edge_cases": ["negative_inputs"] if regime == "R3" else [],
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    payload["task_sha256"] = digest
    return payload


def _valid_synthetic_files() -> dict[str, str]:
    return {
        "math_ops.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
        "agg_ops.py": (
            "from math_ops import add\n\n"
            "def sum_pair_plus_one(a: int, b: int) -> int:\n"
            "    return add(a, b) + 1\n"
        ),
        "runner.py": (
            "from agg_ops import sum_pair_plus_one\n\n"
            "def run(a: int, b: int) -> int:\n"
            "    return sum_pair_plus_one(a, b)\n"
        ),
    }


def _partial_synthetic_files() -> dict[str, str]:
    return {
        "math_ops.py": "def add(a: int, b: int) -> int:\n    return 0\n",
        "agg_ops.py": (
            "from math_ops import add\n\n"
            "def sum_pair_plus_one(a: int, b: int) -> int:\n"
            "    return add(a, b) + 1\n"
        ),
        "runner.py": (
            "from agg_ops import sum_pair_plus_one\n\n"
            "def run(a: int, b: int) -> int:\n"
            "    return sum_pair_plus_one(a, b)\n"
        ),
    }


def _make_pilot_results(counts: dict[str, tuple[int, int]]) -> dict[str, list[dict[str, Any]]]:
    return {
        regime: [{"passed": idx < passed} for idx in range(total)]
        for regime, (passed, total) in counts.items()
    }


def _make_calibrated_manifest(tmp_path: Path | None = None) -> dict[str, Any]:
    tasks_by_regime = {
        regime: [_make_synthetic_task(task_id=f"L3-{regime}-{i:03d}", regime=regime) for i in range(2)]
        for regime in ("R1", "R2", "R3")
    }
    pilot = _make_pilot_results({"R1": (4, 8), "R2": (3, 8), "R3": (5, 8)})
    calibration = validate_calibration_band(pilot)
    assert calibration["all_regimes_calibrated"] is True
    budget = BudgetSpec(max_tokens=2000, max_wall_clock_s=30.0, max_tool_calls=20)
    out_path = (tmp_path / "experiment_manifest.json") if tmp_path is not None else None
    return freeze_experiment_manifest(
        tasks_by_regime,
        calibration,
        budget,
        seed=42,
        metadata={"suite": "l3_unit_test"},
        out_path=out_path,
    )


def _make_paired_trials(
    manifest: dict[str, Any],
    *,
    single_coord_tokens: int = 0,
    tokens_override: int | None = None,
    wall_clock_override: float | None = None,
    tool_calls_override: int | None = None,
) -> list[dict[str, Any]]:
    valid_files = _valid_synthetic_files()
    partial_files = _partial_synthetic_files()
    trials: list[dict[str, Any]] = []

    for regime, tasks in manifest["tasks_by_regime"].items():
        for idx, task in enumerate(tasks):
            for arm_id in L3_LIVE_TOPOLOGIES:
                if arm_id == "strong_single_agent":
                    coord_tokens = single_coord_tokens
                    tokens = 400
                    wall_s = 2.0
                    tools = 3
                    files = valid_files if idx == 0 else partial_files
                elif arm_id == "matched_budget_best_of_n":
                    coord_tokens = 120
                    tokens = 800
                    wall_s = 4.0
                    tools = 5
                    files = valid_files if idx == 0 else partial_files
                elif arm_id == "fractalpus_4tier":
                    coord_tokens = 250
                    tokens = 1000
                    wall_s = 5.0
                    tools = 7
                    files = valid_files
                elif arm_id == "debate_crossover":
                    coord_tokens = 300
                    tokens = 1100
                    wall_s = 6.0
                    tools = 8
                    files = valid_files if regime in ("R2", "R3") else partial_files
                else:  # flat_peer_guild
                    coord_tokens = 220
                    tokens = 900
                    wall_s = 4.5
                    tools = 6
                    files = valid_files if idx == 0 else partial_files

                if tokens_override is not None:
                    tokens = tokens_override
                if wall_clock_override is not None:
                    wall_s = wall_clock_override
                if tool_calls_override is not None:
                    tools = tool_calls_override

                trials.append(
                    {
                        "task_id": task["task_id"],
                        "regime": regime,
                        "arm_id": arm_id,
                        "files": copy.deepcopy(files),
                        "budget_usage": {
                            "tokens_used": tokens,
                            "wall_clock_s": wall_s,
                            "tool_calls": tools,
                            "coordination_tokens": coord_tokens,
                            "verifier_tokens": 100,
                        },
                        "minority_preserved": arm_id in ("fractalpus_4tier", "debate_crossover"),
                    }
                )
    return trials


# ---------------------------------------------------------------------------
# 1. Constants & Multi-File Task Generation
# ---------------------------------------------------------------------------


def test_l3_constants_match_contract() -> None:
    assert L3_SCHEMA_VERSION == "3.0"
    assert CALIBRATION_BAND_LOW == 0.25
    assert CALIBRATION_BAND_HIGH == 0.65
    assert MIN_CALIBRATION_TASKS_PER_REGIME == 8
    assert tuple(L3_LIVE_TOPOLOGIES) == _EXPECTED_TOPOLOGIES


@pytest.mark.parametrize("regime", ["R1", "R2", "R3"])
def test_generate_l3_code_tasks_determinism_and_schema(regime: str) -> None:
    tasks_a = generate_l3_code_tasks(regime, n_tasks=8, seed=42, difficulty=3)
    tasks_b = generate_l3_code_tasks(regime, n_tasks=8, seed=42, difficulty=3)
    tasks_c = generate_l3_code_tasks(regime, n_tasks=8, seed=99, difficulty=3)

    assert len(tasks_a) == 8
    assert tasks_a == tasks_b
    assert tasks_a != tasks_c

    min_files = 4 if regime == "R2" else 3
    for task in tasks_a:
        assert _REQUIRED_TASK_FIELDS.issubset(task.keys())
        assert task["regime"] == regime
        assert task["difficulty"] == 3
        assert _is_sha256_hex(task["task_sha256"])
        assert isinstance(task["starter_files"], dict)
        assert len(task["starter_files"]) >= min_files
        assert isinstance(task["required_files"], list)
        assert len(task["required_files"]) >= 1
        assert isinstance(task["required_symbols"], dict)
        assert len(task["required_symbols"]) >= 1
        for filename, symbols in task["required_symbols"].items():
            assert isinstance(filename, str)
            assert isinstance(symbols, list) and len(symbols) >= 1
            assert all(isinstance(sym, str) and sym for sym in symbols)
        if regime == "R3":
            assert isinstance(task["hidden_edge_cases"], list)
            assert len(task["hidden_edge_cases"]) >= 1


@pytest.mark.parametrize("difficulty", [1, 2, 3, 4, 5])
def test_generate_l3_code_tasks_supports_difficulty_range(difficulty: int) -> None:
    tasks = generate_l3_code_tasks("R1", n_tasks=1, seed=7, difficulty=difficulty)
    assert len(tasks) == 1
    assert tasks[0]["difficulty"] == difficulty


@pytest.mark.parametrize("regime", ["R1", "R2", "R3"])
def test_starter_files_fail_oracle_zero_free_passes(regime: str) -> None:
    task = generate_l3_code_tasks(regime, n_tasks=1, seed=42, difficulty=3)[0]
    res = evaluate_code_submission_blind(task, {"files": task["starter_files"]})
    assert res["passed"] is False
    assert res["score"] < 1.0


@pytest.mark.parametrize(
    ("regime", "n_tasks", "difficulty"),
    [
        ("R4", 1, 3),
        ("invalid", 1, 3),
        ("R1", 0, 3),
        ("R1", -1, 3),
        ("R1", True, 3),
        ("R1", 1, 0),
        ("R1", 1, 6),
        ("R1", 1, True),
        ("R1", 1, "3"),
    ],
)
def test_generate_l3_code_tasks_rejects_invalid_args(
    regime: str,
    n_tasks: Any,
    difficulty: Any,
) -> None:
    with pytest.raises(ValueError):
        generate_l3_code_tasks(regime, n_tasks=n_tasks, seed=42, difficulty=difficulty)


# ---------------------------------------------------------------------------
# 2. Strictly Topology-Blind Evaluator
# ---------------------------------------------------------------------------


def test_blind_evaluator_passes_valid_solution_and_ignores_metadata() -> None:
    task = _make_synthetic_task()
    base_submission = {"files": _valid_synthetic_files()}
    noisy_submission = {
        "files": _valid_synthetic_files(),
        "arm_id": "fractalpus_4tier",
        "topology": "4-tier-hierarchy",
        "model": "example-model-v1",
        "model_family": "example-family",
        "coordination_tokens": 9999,
        "verifier_tokens": 5000,
        "wall_clock_s": 12.34,
    }

    base_res = evaluate_code_submission_blind(task, base_submission)
    noisy_res = evaluate_code_submission_blind(task, noisy_submission)

    assert base_res["passed"] is True
    assert base_res["score"] == 1.0
    assert base_res["ast_ok"] is True
    assert base_res["tests_total"] > 0
    assert base_res["tests_passed"] == base_res["tests_total"]
    assert base_res["failure_reason"] is None
    assert _is_sha256_hex(base_res["submission_sha256"])

    assert noisy_res == base_res


@pytest.mark.parametrize(
    "bad_path",
    [
        "../escape.py",
        "sub/../../escape.py",
        "/abs/path.py",
        r"C:\Temp\evil.py",
        "notes.txt",
        "extra_unknown.py",
    ],
)
def test_blind_evaluator_rejects_unsafe_and_disallowed_paths(bad_path: str) -> None:
    task = _make_synthetic_task()
    files = _valid_synthetic_files()
    files[bad_path] = "x = 1\n"

    res = evaluate_code_submission_blind(task, {"files": files})
    assert res["passed"] is False
    assert res["score"] == 0.0
    assert isinstance(res["failure_reason"], str) and res["failure_reason"]


@pytest.mark.parametrize(
    "bad_code",
    [
        "import subprocess\ndef add(a, b):\n    return a + b\n",
        "import os\ndef add(a, b):\n    os.system('echo hi')\n    return a + b\n",
        "def add(a, b):\n    return eval('a + b')\n",
        "def add(a, b):\n    exec('pass')\n    return a + b\n",
        "import importlib\ndef add(a, b):\n    return a + b\n",
        "def add(a, b)\n    return a + b\n",
        "def wrong_name(a, b):\n    return a + b\n",
    ],
)
def test_blind_evaluator_rejects_forbidden_ast_syntax_and_missing_symbols(
    bad_code: str,
) -> None:
    task = _make_synthetic_task()
    files = _valid_synthetic_files()
    files["math_ops.py"] = bad_code

    res = evaluate_code_submission_blind(task, {"files": files})
    assert res["passed"] is False
    assert (res["ast_ok"] is False) or (
        isinstance(res["failure_reason"], str) and bool(res["failure_reason"])
    )


def test_blind_evaluator_partial_failure_scores_between_zero_and_one() -> None:
    task = _make_synthetic_task()
    res = evaluate_code_submission_blind(task, {"files": _partial_synthetic_files()})

    assert res["passed"] is False
    assert res["ast_ok"] is True
    assert 0.0 <= res["score"] < 1.0
    assert res["tests_passed"] < res["tests_total"]


# ---------------------------------------------------------------------------
# 3. Pre-Freeze Calibration Pilot Gate & Immutable Manifest Freezer
# ---------------------------------------------------------------------------


def test_validate_calibration_band_in_band_and_boundaries() -> None:
    pilot = _make_pilot_results({"R1": (4, 8), "R2": (3, 8), "R3": (5, 8)})
    summary = validate_calibration_band(pilot)

    assert summary["all_regimes_calibrated"] is True
    assert summary["band"] == [CALIBRATION_BAND_LOW, CALIBRATION_BAND_HIGH]
    assert summary["min_n"] == MIN_CALIBRATION_TASKS_PER_REGIME
    for regime in ("R1", "R2", "R3"):
        info = summary["regimes"][regime]
        assert info["in_band"] is True
        assert info["n"] == 8

    # Exact lower (0.25 = 2/8) and upper (0.65 = 13/20) boundaries are in-band.
    boundary_pilot = _make_pilot_results({"R1": (2, 8), "R2": (13, 20), "R3": (4, 8)})
    boundary_summary = validate_calibration_band(boundary_pilot)
    assert boundary_summary["all_regimes_calibrated"] is True
    assert boundary_summary["regimes"]["R1"]["pass_rate"] == pytest.approx(0.25)
    assert boundary_summary["regimes"]["R2"]["pass_rate"] == pytest.approx(0.65)


def test_validate_calibration_band_detects_floor_ceiling_and_low_n() -> None:
    floor_summary = validate_calibration_band(
        _make_pilot_results({"R1": (1, 8), "R2": (4, 8), "R3": (4, 8)})
    )
    assert floor_summary["all_regimes_calibrated"] is False
    assert floor_summary["regimes"]["R1"]["in_band"] is False
    assert "floor_effect" in floor_summary["regimes"]["R1"]["diagnosis"]
    assert floor_summary["regimes"]["R1"]["recommended_difficulty_delta"] == -1

    ceiling_summary = validate_calibration_band(
        _make_pilot_results({"R1": (4, 8), "R2": (6, 8), "R3": (4, 8)})
    )
    assert ceiling_summary["all_regimes_calibrated"] is False
    assert ceiling_summary["regimes"]["R2"]["in_band"] is False
    assert "ceiling_effect" in ceiling_summary["regimes"]["R2"]["diagnosis"]
    assert ceiling_summary["regimes"]["R2"]["recommended_difficulty_delta"] == 1

    low_n_summary = validate_calibration_band(
        _make_pilot_results({"R1": (4, 8), "R2": (4, 8), "R3": (3, 7)})
    )
    assert low_n_summary["all_regimes_calibrated"] is False
    assert low_n_summary["regimes"]["R3"]["in_band"] is False


def test_freeze_manifest_rejects_uncalibrated_and_detects_tampering(tmp_path: Path) -> None:
    tasks_by_regime = {
        regime: [_make_synthetic_task(task_id=f"L3-{regime}-000", regime=regime)]
        for regime in ("R1", "R2", "R3")
    }
    uncalibrated = validate_calibration_band(
        _make_pilot_results({"R1": (1, 8), "R2": (4, 8), "R3": (4, 8)})
    )
    with pytest.raises(ValueError):
        freeze_experiment_manifest(
            tasks_by_regime,
            uncalibrated,
            BudgetSpec(max_tokens=2000, max_wall_clock_s=30.0, max_tool_calls=20),
        )

    manifest = _make_calibrated_manifest(tmp_path)
    assert _is_sha256_hex(manifest["manifest_sha256"])
    manifest_path = tmp_path / "experiment_manifest.json"
    assert manifest_path.is_file()
    loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert loaded["manifest_sha256"] == manifest["manifest_sha256"]

    intact = verify_manifest_integrity(manifest)
    assert intact["valid"] is True
    assert intact["tamper_detected"] is False

    # Mutating prompt, oracle_test_code, budget_spec, or manifest_sha256 triggers tamper detection.
    tampered_prompt = copy.deepcopy(manifest)
    tampered_prompt["tasks_by_regime"]["R1"][0]["prompt"] += " MUTATED"
    assert verify_manifest_integrity(tampered_prompt)["valid"] is False
    assert verify_manifest_integrity(tampered_prompt)["tamper_detected"] is True

    tampered_oracle = copy.deepcopy(manifest)
    tampered_oracle["tasks_by_regime"]["R2"][0]["oracle_test_code"] += "\n# tampered\n"
    assert verify_manifest_integrity(tampered_oracle)["valid"] is False
    assert verify_manifest_integrity(tampered_oracle)["tamper_detected"] is True

    tampered_budget = copy.deepcopy(manifest)
    tampered_budget["budget_spec"]["max_tokens"] += 1
    assert verify_manifest_integrity(tampered_budget)["valid"] is False
    assert verify_manifest_integrity(tampered_budget)["tamper_detected"] is True

    tampered_sha = copy.deepcopy(manifest)
    tampered_sha["manifest_sha256"] = "0" * 64
    assert verify_manifest_integrity(tampered_sha)["valid"] is False
    assert verify_manifest_integrity(tampered_sha)["tamper_detected"] is True


# ---------------------------------------------------------------------------
# 4. Live 5-Topology Evaluation & Zero-Leakage Receipts
# ---------------------------------------------------------------------------


def test_evaluate_live_arena_rejects_tampered_manifest_and_budget_leakage() -> None:
    manifest = _make_calibrated_manifest()
    valid_trials = _make_paired_trials(manifest)

    tampered = copy.deepcopy(manifest)
    tampered["tasks_by_regime"]["R1"][0]["prompt"] += " TAMPERED"
    with pytest.raises(ValueError):
        evaluate_live_arena_trials(tampered, valid_trials)

    # Single-agent baseline must have coordination_tokens == 0.
    with pytest.raises(ValueError):
        evaluate_live_arena_trials(
            manifest,
            _make_paired_trials(manifest, single_coord_tokens=1),
        )

    # Exceeding BudgetSpec caps must raise ValueError.
    with pytest.raises(ValueError):
        evaluate_live_arena_trials(
            manifest,
            _make_paired_trials(manifest, tokens_override=2001),
        )
    with pytest.raises(ValueError):
        evaluate_live_arena_trials(
            manifest,
            _make_paired_trials(manifest, wall_clock_override=30.5),
        )
    with pytest.raises(ValueError):
        evaluate_live_arena_trials(
            manifest,
            _make_paired_trials(manifest, tool_calls_override=21),
        )


def test_evaluate_live_arena_computes_metrics_and_writes_verified_receipts(
    tmp_path: Path,
) -> None:
    manifest = _make_calibrated_manifest()
    trials = _make_paired_trials(manifest)
    out_dir = tmp_path / "receipts"

    report = evaluate_live_arena_trials(manifest, trials, seed=42, out_dir=out_dir)

    assert "regimes" in report or "results" in report
    regimes_data = report.get("regimes") or report.get("results")
    assert isinstance(regimes_data, dict)
    for regime in ("R1", "R2", "R3"):
        assert regime in regimes_data
        regime_entry = regimes_data[regime]
        arms = regime_entry.get("arms", regime_entry)
        for arm_id in L3_LIVE_TOPOLOGIES:
            assert arm_id in arms
            metrics = arms[arm_id]
            assert 0.0 <= metrics["pass_at_1"] <= 1.0
            assert 0.0 <= metrics["mean_score"] <= 1.0
            assert metrics["mean_tokens_used"] > 0
            assert 0.0 <= metrics["coord_token_share"] <= 1.0
            assert metrics["token_multiplier_vs_single"] >= 0.0
            assert metrics["mean_wall_clock_s"] >= 0.0
            assert 0.0 <= metrics["minority_hypothesis_preservation_rate"] <= 1.0
            if arm_id == "strong_single_agent":
                assert metrics["mean_coordination_tokens"] == 0.0
                assert metrics["token_multiplier_vs_single"] == pytest.approx(1.0)
        assert "verdict" in regime_entry

    json_path = out_dir / "evaluation_report.json"
    md_path = out_dir / "evaluation_report.md"
    receipts_path = out_dir / "receipts_sha256.json"

    for artifact in (json_path, md_path, receipts_path):
        assert artifact.is_file()
        assert artifact.stat().st_size > 0

    receipts = json.loads(receipts_path.read_text(encoding="utf-8"))
    for name, expected_hash in receipts.items():
        if name in ("evaluation_report.json", "evaluation_report.md"):
            assert _sha256_file(out_dir / name) == expected_hash


# ---------------------------------------------------------------------------
# 6. Pass-1 Astra P1 Regression Tests
# ---------------------------------------------------------------------------


def test_r3_minority_preservation_independent_of_pass_at_1(tmp_path: Path) -> None:
    from benchmarks.topology_arena_l1 import _build_l3_reference_solution, _render_l3_report_md

    r3_tasks = generate_l3_code_tasks("R3", n_tasks=1, seed=42, difficulty=3)
    cal = {
        "all_regimes_calibrated": False,
        "regimes": {"R3": {"calibrated": True, "pass_rate": 0.5}},
    }
    manifest = freeze_experiment_manifest(
        {"R3": r3_tasks}, cal, BudgetSpec(), regimes=["R3"], seed=42
    )
    task = r3_tasks[0]
    ref_files = _build_l3_reference_solution(task)
    starter_files = task["starter_files"]

    trials = []
    for idx, topo in enumerate(L3_LIVE_TOPOLOGIES):
        coord = 0 if topo == "strong_single_agent" else 10
        if topo == "strong_single_agent":
            files, mp = starter_files, True
        elif topo == "matched_budget_best_of_n":
            files, mp = ref_files, False
        else:
            files, mp = ref_files, None
        entry: dict[str, Any] = {
            "topology": topo,
            "task_id": task["task_id"],
            "files": files,
            "budget_usage": {
                "tokens_used": 100 + idx,
                "coordination_tokens": coord,
                "wall_clock_s": 1.0,
                "tool_calls": 2,
            },
        }
        if mp is not None:
            entry["minority_preserved"] = mp
        trials.append(entry)

    report = evaluate_live_arena_trials(manifest, trials, seed=42, out_dir=tmp_path)
    arms = report["arena_results"]["R3"]
    assert arms["strong_single_agent"]["pass_at_1"] == 0.0
    assert arms["strong_single_agent"]["minority_hypothesis_preservation_rate"] == 1.0
    assert arms["strong_single_agent"]["minority_preservation_observed_n"] == 1
    assert arms["strong_single_agent"]["minority_preservation_missing_n"] == 0

    assert arms["matched_budget_best_of_n"]["pass_at_1"] == 1.0
    assert arms["matched_budget_best_of_n"]["minority_hypothesis_preservation_rate"] == 0.0
    assert arms["matched_budget_best_of_n"]["minority_preservation_observed_n"] == 1
    assert arms["matched_budget_best_of_n"]["minority_preservation_missing_n"] == 0

    assert arms["fractalpus_4tier"]["minority_hypothesis_preservation_rate"] is None
    assert arms["fractalpus_4tier"]["minority_preservation_observed_n"] == 0
    assert arms["fractalpus_4tier"]["minority_preservation_missing_n"] == 1

    md = _render_l3_report_md(report)
    assert "| N/A |" in md


def test_r3_reference_resolver_honors_runtime_inclusivity() -> None:
    import sys
    import types
    from benchmarks.topology_arena_l1 import _build_l3_reference_solution

    task = generate_l3_code_tasks("R3", n_tasks=1, seed=42, difficulty=3)[0]
    ref_files = _build_l3_reference_solution(task)
    assert evaluate_code_submission_blind(task, {"files": ref_files})["passed"] is True

    spec_mod = types.ModuleType("spec_types")
    sys.modules["spec_types"] = spec_mod
    try:
        exec(compile(ref_files["spec_types.py"], "spec_types.py", "exec"), spec_mod.__dict__)
        ns: dict[str, Any] = {}
        exec(compile(ref_files["resolver.py"], "resolver.py", "exec"), ns)
        Resolver = ns["Resolver"]
        THRESHOLD = ns["THRESHOLD"]
        INCLUSIVE = ns["INCLUSIVE"]
        Record = spec_mod.Record

        boundary_rec = Record(record_id="r-bound", score=THRESHOLD, version=1)
        default_res = Resolver(threshold=THRESHOLD, inclusive=INCLUSIVE)
        flipped_res = Resolver(threshold=THRESHOLD, inclusive=not INCLUSIVE)
        assert default_res.classify(boundary_rec) is INCLUSIVE
        assert flipped_res.classify(boundary_rec) is (not INCLUSIVE)
    finally:
        sys.modules.pop("spec_types", None)


def test_evaluate_live_arena_trials_withholds_verdict_on_incomplete_cohort() -> None:
    r3_tasks = generate_l3_code_tasks("R3", n_tasks=1, seed=42, difficulty=3)
    cal = {
        "all_regimes_calibrated": False,
        "regimes": {"R3": {"calibrated": True, "pass_rate": 0.5}},
    }
    manifest = freeze_experiment_manifest(
        {"R3": r3_tasks}, cal, BudgetSpec(), regimes=["R3"], seed=42
    )

    empty_report = evaluate_live_arena_trials(manifest, [], seed=42)
    assert empty_report["cohort_complete"] is False
    assert empty_report["verdict_withheld"] is True
    assert empty_report["all_budgets_compliant"] is False
    assert empty_report["kill_pivot_summary"] == {}
    assert "R3" in empty_report["missing_coverage"]

    from benchmarks.topology_arena_l1 import _build_l3_reference_solution

    partial_trial = {
        "topology": L3_LIVE_TOPOLOGIES[0],
        "task_id": r3_tasks[0]["task_id"],
        "files": _build_l3_reference_solution(r3_tasks[0]),
        "budget_usage": {
            "tokens_used": 100,
            "coordination_tokens": 0,
            "wall_clock_s": 1.0,
            "tool_calls": 2,
        },
    }
    partial_report = evaluate_live_arena_trials(manifest, [partial_trial], seed=42)
    assert partial_report["cohort_complete"] is False
    assert partial_report["verdict_withheld"] is True
    assert partial_report["all_budgets_compliant"] is False
    assert partial_report["kill_pivot_summary"] == {}
    assert partial_report["regimes"]["R3"]["verdict"] == {}
    assert L3_LIVE_TOPOLOGIES[1] in partial_report["missing_coverage"]["R3"]


def test_freeze_experiment_manifest_calibrated_regimes_only() -> None:
    tasks_by_regime = {
        r: generate_l3_code_tasks(r, n_tasks=1, seed=42, difficulty=3)
        for r in ("R1", "R2", "R3")
    }
    cal = {
        "all_regimes_calibrated": False,
        "regimes": {
            "R1": {"calibrated": True, "pass_rate": 0.5},
            "R2": {"calibrated": False, "pass_rate": 0.1, "reason": "too_hard"},
            "R3": {"calibrated": True, "pass_rate": 0.45},
        },
    }
    manifest = freeze_experiment_manifest(
        tasks_by_regime, cal, BudgetSpec(), regimes=["R1", "R3"], seed=42
    )
    assert manifest["included_regimes"] == ["R1", "R3"]
    assert set(manifest["tasks_by_regime"].keys()) == {"R1", "R3"}
    assert "R2" in manifest["excluded_regimes"]
    assert manifest["excluded_regimes"]["R2"]["reason"] == "too_hard"
    assert verify_manifest_integrity(manifest)["valid"] is True

    with pytest.raises(ValueError, match="not calibrated"):
        freeze_experiment_manifest(
            tasks_by_regime, cal, BudgetSpec(), regimes=["R1", "R2"], seed=42
        )
