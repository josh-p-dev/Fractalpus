"""Behavioral & API compatibility tests for IE-3 (#9450) strangler-fig extractions."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.crucible_gen4 import slim_tablet_bon_solver as bon_solver
from fractalpus.strangler_cells import slim_tablet_bon_solver_helpers as bon_helpers
from fractalpus.strangler_cells import voi_planner_allocator_helpers as voi_helpers
from fractalpus.voi_planner import allocator as voi_allocator


def test_strangler_cells_under_800_loc() -> None:
    root = Path(__file__).resolve().parents[1]
    bon_cell = root / "fractalpus" / "strangler_cells" / "slim_tablet_bon_solver_helpers.py"
    voi_cell = root / "fractalpus" / "strangler_cells" / "voi_planner_allocator_helpers.py"
    bon_lines = len(bon_cell.read_text(encoding="utf-8").splitlines())
    voi_lines = len(voi_cell.read_text(encoding="utf-8").splitlines())
    assert bon_lines < 800, f"slim_tablet_bon_solver_helpers.py is {bon_lines} LOC"
    assert voi_lines < 800, f"voi_planner_allocator_helpers.py is {voi_lines} LOC"


def test_bon_solver_helpers_behavior_and_reexports() -> None:
    assert bon_solver._truncate_utf8_safe is bon_helpers._truncate_utf8_safe
    assert bon_solver._check_safe_python_ast is bon_helpers._check_safe_python_ast
    assert bon_solver._eval_code_against_oracles is bon_helpers._eval_code_against_oracles
    assert bon_solver._canary_encodings is bon_helpers._canary_encodings

    out, truncated = bon_helpers._truncate_utf8_safe("a\u00e9b", 2)
    assert out == "a"
    assert truncated is True

    ok, reason = bon_helpers._check_safe_python_ast("def f(x):\n    return x + 1\n")
    assert ok is True
    assert reason is None

    bad_ok, bad_reason = bon_helpers._check_safe_python_ast("import os\n")
    assert bad_ok is False
    assert bad_reason == "forbidden_import:os"

    score = bon_helpers._eval_code_against_oracles(
        "def add(a, b):\n    return a + b\n",
        "add",
        [((1, 2), 3), ((4, 5), 9)],
    )
    assert score == 1.0

    assert bon_helpers._extract_entry_point("def custom_fn(x): return x") == "custom_fn"
    encs = dict(bon_helpers._canary_encodings("TOKEN"))
    assert encs["raw"] == "TOKEN"
    assert encs["hex_lower"] == b"TOKEN".hex()


def test_bon_solver_corpus_and_seal_compatibility() -> None:
    corpus = bon_solver.build_crucible_v2_corpus()
    seal_info = bon_solver.verify_holdout_v2_seal()
    assert seal_info["ok"] is True
    assert seal_info["train_count"] == len(seal_info["train_v2"])
    assert seal_info["holdout_count"] == len(seal_info["holdout_v2"])
    assert seal_info["train_count"] >= 1
    assert seal_info["holdout_count"] >= 1
    assert len(corpus) == seal_info["train_count"] + seal_info["holdout_count"]


def test_voi_allocator_helpers_behavior_and_reexports() -> None:
    assert voi_allocator.shannon_entropy is voi_helpers.shannon_entropy
    assert voi_allocator.expected_information_gain is voi_helpers.expected_information_gain
    assert (
        voi_allocator.expected_value_of_sample_information
        is voi_helpers.expected_value_of_sample_information
    )
    assert voi_allocator._analyze_python_source is voi_helpers._analyze_python_source
    assert voi_allocator._analyze_polyglot_source is voi_helpers._analyze_polyglot_source

    assert voi_helpers.shannon_entropy(0.0) == 0.0
    assert voi_helpers.shannon_entropy(1.0) == 0.0
    assert voi_helpers.shannon_entropy(0.5) == pytest.approx(1.0)

    eig = voi_helpers.expected_information_gain(0.5, sensitivity=0.85, specificity=0.85)
    assert eig > 0.0

    evsi = voi_helpers.expected_value_of_sample_information(0.5, impact_weight=2.0)
    assert evsi > 0.0

    comp, imports, undoc = voi_helpers._analyze_python_source(
        "import math\n\ndef f(x):\n    if x > 0:\n        return math.sqrt(x)\n    return 0\n"
    )
    assert comp >= 2
    assert "math" in imports
    assert undoc == pytest.approx(1.0)

    decision = SimpleNamespace(
        answer={"elevated_epistemic_risk": {"verdict": "pass", "confidence": 0.9}}
    )
    verdict, conf, admission = voi_helpers._extract_jev_calibration_signal(decision)
    assert (verdict, conf, admission) == ("PASS", 0.9, "act")

    tokens = voi_helpers._tokenize_epic_keywords("Update the allocator for VoI planning")
    assert "allocator" in tokens
    assert "voi" in tokens
    assert "the" not in tokens


def test_voi_allocator_live_entrypoint_behavior(tmp_path: Path) -> None:
    helper_py = tmp_path / "helper.py"
    helper_py.write_text(
        "def compute(x):\n"
        "    if x > 0:\n"
        "        return x * 2\n"
        "    return 0\n",
        encoding="utf-8",
    )
    consumer_py = tmp_path / "consumer.py"
    consumer_py.write_text(
        "from helper import compute\n\n"
        "def run(items):\n"
        "    total = 0\n"
        "    for item in items:\n"
        "        if item:\n"
        "            total += compute(item)\n"
        "    return total\n",
        encoding="utf-8",
    )
    web_ts = tmp_path / "widget.ts"
    web_ts.write_text(
        "import { compute } from './helper';\n"
        "export function render(n: number) {\n"
        "  if (n > 0) { return compute(n); }\n"
        "  return 0;\n"
        "}\n",
        encoding="utf-8",
    )

    targets = voi_allocator.scan_repo_targets(
        tmp_path,
        epic_description="Optimize compute allocator risk planning",
    )
    by_id = {t.target_id: t for t in targets}
    assert set(by_id.keys()) == {"consumer.py", "helper.py", "widget.ts"}
    assert by_id["helper.py"].fan_in >= 2
    assert "consumer.py" in by_id["helper.py"].neighbors
    assert "widget.ts" in by_id["helper.py"].neighbors
    assert by_id["consumer.py"].ast_complexity >= 3
    assert by_id["widget.ts"].ast_complexity >= 2

    allocator = voi_allocator.VoIScoutAllocator(targets, use_jev=False)
    valuation = allocator.evaluate_target(by_id["helper.py"])
    assert valuation.entropy_bits > 0.0
    assert valuation.eig_bits > 0.0
    assert valuation.evsi > 0.0

    loop_result = allocator.run_active_inference_loop(
        oracle_fn=lambda target: 1.0 if target.target_id == "helper.py" else 0.0,
        max_rounds=2,
    )
    assert loop_result.stopping_receipt.stopped is True
    assert len(loop_result.scouted_target_ids) >= 1
