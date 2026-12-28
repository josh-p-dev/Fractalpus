"""Behavioral tests for SW02 / Issue #3379: Kill SHADOW_EVAL default in arena.

Verifies Rev 77 Operation Into the Light guarantees for
``fractalpus.arena.specialization_engine``:
1. Omitted, ``None``, or blank ``state`` in ``run_overlay_shadow_ab_eval``
   defaults to ``"ACTIVE"`` (reverting active overlays that carry a
   ``parent_overlay_sha256`` on hard-gate failure instead of treating them as
   ``"SHADOW_EVAL"``).
2. Explicit legacy ``state="SHADOW_EVAL"`` remains respected for backward
   compatibility.
3. Promotion and demotion still require verified outcome evidence (hard-gate
   failure fails closed; below-threshold evidence returns ``HOLD``).
4. ``run_closed_loop_overlay_cycle`` passes ``auto_enter_shadow=False`` to
   ``propose_from_clusters`` so overlays are not silently pushed into
   ``SHADOW_EVAL`` purgatory.
5. Zero ``"SHADOW_EVAL"`` string literals remain in
   ``fractalpus/arena/specialization_engine.py``.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from typing import Any

from fractalpus.arena.specialization_engine import (
    VerifierVote,
    _build_synthetic_self_test_pack,
    build_self_test_trials,
    run_closed_loop_overlay_cycle,
    run_overlay_shadow_ab_eval,
)


def _passing_votes() -> list[VerifierVote]:
    return [
        VerifierVote(model="alpha-verifier-1", verdict="pass"),
        VerifierVote(model="beta-verifier-2", verdict="pass"),
    ]


def _base_proposal(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "overlay_id": "ov-sw02-test",
        "proposal_id": "prop-sw02-001",
        "instructions": "Prefer minimal, typed edits backed by unit verification.",
        "max_chars": 800,
    }
    payload.update(overrides)
    return payload


def test_omitted_none_and_blank_state_default_to_active_revert() -> None:
    """Hard-gate failure with parent_overlay_sha256 must REVERT under ACTIVE default."""
    pack = _build_synthetic_self_test_pack()
    trials = build_self_test_trials(pack)
    votes = _passing_votes()
    oversized = "x" * 900  # exceeds max_chars=800 -> hard fail

    cases = [
        _base_proposal(instructions=oversized, parent_overlay_sha256="abc123parent"),
        _base_proposal(
            state=None,
            instructions=oversized,
            parent_overlay_sha256="abc123parent",
        ),
        _base_proposal(
            state="   ",
            instructions=oversized,
            parent_overlay_sha256="abc123parent",
        ),
    ]
    for proposal in cases:
        result = run_overlay_shadow_ab_eval(
            proposal,
            pack=pack,
            trials=trials,
            verifier_votes=votes,
            min_eprocess=1.0,
        )
        assert result.decision == "REVERT", (
            f"Expected REVERT for ACTIVE default proposal {proposal!r}, "
            f"got {result.decision!r}"
        )
        assert result.auto_retired is True
        assert "char_budget_exceeded" in result.reasons


def test_omitted_state_without_parent_retires_on_hard_fail() -> None:
    """Without parent_overlay_sha256, hard-gate failure fails closed to RETIRE."""
    pack = _build_synthetic_self_test_pack()
    trials = build_self_test_trials(pack)
    votes = _passing_votes()

    result = run_overlay_shadow_ab_eval(
        _base_proposal(instructions="y" * 900),
        pack=pack,
        trials=trials,
        verifier_votes=votes,
        min_eprocess=1.0,
    )
    assert result.decision == "RETIRE"
    assert result.auto_retired is True
    assert "char_budget_exceeded" in result.reasons


def test_explicit_legacy_shadow_eval_state_still_respected() -> None:
    """Explicit state='SHADOW_EVAL' retains legacy RETIRE semantics on hard fail."""
    pack = _build_synthetic_self_test_pack()
    trials = build_self_test_trials(pack)
    votes = _passing_votes()

    result = run_overlay_shadow_ab_eval(
        _base_proposal(
            state="SHADOW_EVAL",
            instructions="z" * 900,
            parent_overlay_sha256="abc123parent",
        ),
        pack=pack,
        trials=trials,
        verifier_votes=votes,
        min_eprocess=1.0,
    )
    assert result.decision == "RETIRE"
    assert result.auto_retired is True
    assert "char_budget_exceeded" in result.reasons


def _build_powered_pack_and_trials() -> tuple[dict[str, Any], list[Any]]:
    """Build a 3-family x 10-task pack (n=30) so diff CI lower bound > 0 without ceiling."""
    from fractalpus.arena.specialization_engine import ALL_ARMS, TrialRecord, canonical_sha256

    families = ["graph_reasoning", "policy_compliance", "symbolic_refactor"]
    tasks: list[dict[str, Any]] = []
    for fam in families:
        for idx in range(10):
            prompt_or_ast = {
                "family": fam,
                "index": idx,
                "spec": f"Solve {fam} instance #{idx}",
            }
            prog_sha = canonical_sha256(prompt_or_ast)
            tasks.append(
                {
                    "task_id": f"{fam}-{idx:02d}",
                    "family": fam,
                    "prompt_or_ast": prompt_or_ast,
                    "difficulty": "medium",
                    "expected_role": f"{fam}_specialist",
                    "witness_solution": f"WITNESS-{fam}-{idx}",
                    "metadata": {
                        "program_sha256": prog_sha,
                        "contamination_canary": f"CANARY-{fam}-{idx}",
                    },
                }
            )
    pack_sha = canonical_sha256({"families": families, "tasks": tasks})
    pack = {
        "pack_id": "sw02-powered-test-pack-v1",
        "schema_version": "1.0.0",
        "families": families,
        "tasks": tasks,
        "pack_sha256": pack_sha,
    }
    win_counts = {
        "specialist": 26,
        "generalist_matched_budget": 10,
        "wrong_role_control": 6,
        "prompt_ablation_control": 8,
        "stale_specialization_control": 9,
    }
    trials: list[TrialRecord] = []
    for arm in ALL_ARMS:
        wins = win_counts[arm]
        for idx, task in enumerate(tasks):
            trials.append(
                TrialRecord(
                    task_id=task["task_id"],
                    arm=arm,
                    family=task["family"],
                    passed=idx < wins,
                    input_tokens=600,
                    output_tokens=400,
                    total_tokens=1000,
                    cost_usd=0.002,
                )
            )
    return pack, trials


def test_promotion_and_hold_require_verified_evidence() -> None:
    """Passing gates promote; insufficient e-process holds without silent promotion."""
    pack, trials = _build_powered_pack_and_trials()
    votes = _passing_votes()

    promoted = run_overlay_shadow_ab_eval(
        _base_proposal(),
        pack=pack,
        trials=trials,
        verifier_votes=votes,
        min_eprocess=1.0,
        eprocess_statistic=50.0,
        negative_controls_passed=4,
    )
    assert promoted.decision == "PROMOTE", (
        f"Expected PROMOTE, got {promoted.decision!r} reasons={promoted.reasons!r}"
    )
    assert promoted.auto_retired is False
    assert promoted.reasons == ("all_gates_passed",)
    assert promoted.holdout_receipt_sha256 == promoted.arena_receipt["provenance_sha256"]
    assert re.fullmatch(r"[0-9a-f]{64}", promoted.holdout_receipt_sha256)

    held = run_overlay_shadow_ab_eval(
        _base_proposal(),
        pack=pack,
        trials=trials,
        verifier_votes=votes,
        min_eprocess=100.0,
        eprocess_statistic=2.0,
        negative_controls_passed=4,
    )
    assert held.decision == "HOLD"
    assert held.auto_retired is False
    assert "eprocess_below_gate" in held.reasons


def test_closed_loop_cycle_disables_silent_auto_enter_shadow(
    tmp_path: Path,
) -> None:
    """Real closed-loop cycle must not silently transition proposed overlays to SHADOW_EVAL."""
    registry_path = tmp_path / "registry.json"
    outcomes = [
        {
            "task_family": "graph_reasoning",
            "role_id": "builder",
            "verified_pass": idx < 2,
            "rework_cycles": 1,
        }
        for idx in range(4)
    ]
    pack = _build_synthetic_self_test_pack()
    receipt = run_closed_loop_overlay_cycle(
        outcomes_or_path=outcomes,
        registry_path=registry_path,
        pack=pack,
        trials_by_overlay={},
        verifier_votes=_passing_votes(),
        min_cluster_size=3,
    )
    assert receipt["ok"] is True
    assert receipt["clusters_proposed"] >= 1
    assert receipt["evaluated_count"] == 0

    persisted = json.loads(registry_path.read_text(encoding="utf-8"))
    overlays = persisted.get("emergent_overlays", [])
    assert overlays, "Expected at least one registered overlay in registry.json"
    for entry in overlays:
        overlay_id = entry.get("overlay_id")
        assert entry.get("state") != "SHADOW_EVAL", (
            f"Overlay {overlay_id!r} silently entered SHADOW_EVAL purgatory"
        )
        assert entry.get("state") == "PROPOSED"


def test_specialization_engine_has_zero_shadow_eval_literals() -> None:
    """Static AST check: zero 'SHADOW_EVAL' string literals in specialization_engine.py."""
    target = (
        Path(__file__).resolve().parents[1]
        / "fractalpus"
        / "arena"
        / "specialization_engine.py"
    )
    tree = ast.parse(target.read_text(encoding="utf-8"), filename=str(target))
    shadow_literals = [
        (node.lineno, node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and "SHADOW_EVAL" in node.value
    ]
    assert shadow_literals == [], (
        f"Unexpected SHADOW_EVAL literal(s) in specialization_engine.py: {shadow_literals}"
    )
