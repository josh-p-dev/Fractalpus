"""Unit and integration tests for W20-B AST-Evolve RSI, Shadow RSI v2, and ExperimentScientist."""

from __future__ import annotations

import inspect
import json
from pathlib import Path

import pytest

from fractalpus.experiment_scientist import (
    ExperimentReceipt,
    ExperimentScientist,
    PreRegisteredHypothesis,
    main as scientist_main,
)
from fractalpus.rsi.policy_mutator import PolicyMutator, PolicyProgram, PolicySurface, validate_policy_ast
from fractalpus.rsi.telemetry_miner import SanitizedTraceRecord, TraceBundle
from fractalpus.shadow_rsi_daemon import ShadowCycleReport, ShadowRSIDaemon


def _make_record(i: int, *, good: bool) -> SanitizedTraceRecord:
    return SanitizedTraceRecord(
        trace_id=f"trace-{i:03d}",
        wave="w20b",
        level="L3",
        role="worker",
        model_tier="helium-low",
        status="completed" if good else "failed",
        steps=10 if good else 30,
        ops_steps=2 if good else 12,
        strategy_steps=8 if good else 18,
        duration_s=15.0 if good else 90.0,
        compactions=0 if good else i % 3,
        retry_count=0 if good else (i % 4) + 1,
        stall_seconds=0.0 if good else float(i * 5 + 5),
        ci_passed=3 if good else 0,
        ci_failed=0 if good else 1,
        pr_merged=good,
        mast_tags=(),
        gear="medium",
        budget_utilization=0.4 if good else 0.9,
    )


def _make_trace_bundle(bundle_id: str, count: int = 8) -> TraceBundle:
    records = tuple(_make_record(i, good=(i % 2 == 0)) for i in range(count))
    return TraceBundle(
        bundle_id=bundle_id,
        created_utc="2026-12-20T00:00:00Z",
        source_run_ids=tuple(r.trace_id for r in records),
        records=records,
        bottlenecks=(),
        sanitized=True,
    )


def test_ast_allowlist_rejections() -> None:
    bad_sources = [
        ("import os\ndef watch_backoff(n: int) -> float:\n    return 1.0\n", "watch_backoff"),
        ("def watch_backoff(n: int) -> float:\n    exec('x=1')\n    return 1.0\n", "watch_backoff"),
        ("def watch_backoff(n: int) -> float:\n    open('secret.txt')\n    return 1.0\n", "watch_backoff"),
        ("def watch_backoff(n: int) -> float:\n    return (1).__class__\n", "watch_backoff"),
    ]
    for src, fn_name in bad_sources:
        ok, reason, _ = validate_policy_ast(src, fn_name)
        assert not ok, f"Expected AST rejection for {src!r}, got ok=True ({reason})"


def test_structural_evolve_block_mutation_and_crossover() -> None:
    sig = inspect.signature(PolicyMutator.mutate)
    if "partner" not in sig.parameters:
        pytest.skip("W20-B1 PolicyMutator.mutate(partner=...) not yet in worktree")

    mutator = PolicyMutator()
    parent_a = PolicyProgram(
        program_id="prog-a",
        surface=PolicySurface.WATCH_BACKOFF,
        function_name="watch_backoff",
        params={"base_seconds": 2.0, "backoff_multiplier": 1.5, "max_seconds": 60.0, "stall_divisor": 60.0, "compaction_bonus": 2.0},
        source_code=(
            "# EVOLVE-BLOCK: start\n"
            "def watch_backoff(retry_count: int) -> float:\n"
            "    return min(60.0, 2.0 * (retry_count + 1))\n"
            "# EVOLVE-BLOCK: end\n"
        ),
        ast_node_count=10,
        parent_id=None,
        generation=0,
    )
    parent_b = PolicyProgram(
        program_id="prog-b",
        surface=PolicySurface.WATCH_BACKOFF,
        function_name="watch_backoff",
        params={"base_seconds": 1.5, "backoff_multiplier": 1.8, "max_seconds": 45.0, "stall_divisor": 45.0, "compaction_bonus": 1.5},
        source_code=(
            "# EVOLVE-BLOCK: start\n"
            "def watch_backoff(retry_count: int) -> float:\n"
            "    return min(45.0, 1.5 * (retry_count + 1))\n"
            "# EVOLVE-BLOCK: end\n"
        ),
        ast_node_count=10,
        parent_id=None,
        generation=0,
    )
    children = mutator.mutate(parent_a, partner=parent_b, bottlenecks=["high_retry_rate"], step=1, seed=7)
    assert len(children) > 0
    for child in children:
        ok, reason, _ = validate_policy_ast(child.source_code, child.function_name)
        assert ok, f"Mutated child failed AST validation: {reason}"


def test_shadow_rsi_v2_multigen_dgm_and_honest_diagnosis(tmp_path: Path) -> None:
    bundle = _make_trace_bundle("shadow-v2-bundle", count=8)
    out_dir = tmp_path / "out_v2"
    daemon = ShadowRSIDaemon()
    report = daemon.run_cycle(
        bundle=bundle,
        output_dir=out_dir,
        generations=5,
        seed=1,
        alpha=0.05,
    )
    assert isinstance(report, ShadowCycleReport)
    assert (out_dir / "shadow_cycle_report.json").exists()

    v2_path = out_dir / "shadow_v2_cycle_report.json"
    assert v2_path.exists()
    v2_data = json.loads(v2_path.read_text(encoding="utf-8"))
    assert v2_data["version"] == "2.0"
    assert v2_data["generations"] == 5
    assert v2_data["e_threshold"] == pytest.approx(20.0)
    assert isinstance(v2_data["genealogy"], list)
    assert len(v2_data["genealogy"]) > 0
    assert "promotion_diagnosis" in v2_data
    diag = v2_data["promotion_diagnosis"]
    assert diag["promoted_count"] == report.promoted_count
    if report.promoted_count == 0:
        assert "zero_candidates_exceeded_e_threshold" in diag["reason"] or "no_candidates" in diag["reason"]


def test_experiment_scientist_prereg_blind_eval_and_sanitization(tmp_path: Path) -> None:
    scientist = ExperimentScientist()
    hyp = scientist.pre_register(
        hypothesis_id="hyp-w20b-01",
        title="Policy lift for " + "C:" + "\\Users\\alice\\secret_repo",
        null_hypothesis="Candidate win rate <= 0.50",
        alternative_hypothesis="Candidate win rate >= 0.75",
        alpha=0.05,
        p1=0.75,
        seed=123,
    )
    assert isinstance(hyp, PreRegisteredHypothesis)
    assert len(hyp.hypothesis_hash) == 64
    assert hyp.pre_registered_utc.endswith("Z")
    assert "alice" not in hyp.title
    assert hyp.sanitized is True

    base_records = tuple(_make_record(i, good=False) for i in range(14))
    baseline = TraceBundle(
        bundle_id="base-bundle",
        created_utc="2026-12-20T00:00:00Z",
        source_run_ids=tuple(r.trace_id for r in base_records),
        records=base_records,
        bottlenecks=(),
        sanitized=True,
    )
    cand_records = tuple(_make_record(i, good=True) for i in range(14))
    candidate = TraceBundle(
        bundle_id="cand-bundle",
        created_utc="2026-12-20T00:00:00Z",
        source_run_ids=tuple(r.trace_id for r in cand_records),
        records=cand_records,
        bottlenecks=(),
        sanitized=True,
    )

    receipt = scientist.evaluate_paired_blind(
        hyp,
        baseline,
        candidate,
        notes="Tested on " + "C:" + "\\Users\\bob\\private_dir with sk-secret1234567890",
    )
    assert isinstance(receipt, ExperimentReceipt)
    assert receipt.verdict == "PROMOTE"
    assert receipt.final_e_value >= 20.0
    assert len(receipt.betting_martingale_trajectory) == 15
    assert receipt.betting_martingale_trajectory[0] == pytest.approx(1.0)
    assert receipt.sanitized is True
    assert "bob" not in receipt.notes
    assert "sk-secret" not in receipt.notes

    out_file = tmp_path / "experiment_receipt.json"
    scientist.emit_receipt(receipt, out_file)
    assert out_file.exists()
    loaded = json.loads(out_file.read_text(encoding="utf-8"))
    assert loaded["hypothesis_hash"] == hyp.hypothesis_hash
    assert loaded["verdict"] == "PROMOTE"
    assert loaded["sanitized"] is True

    cli_out = tmp_path / "cli_receipt.json"
    # Anti-theater guard: omitting --baseline/--candidate fails closed (synthetic fallback disabled)
    rc = scientist_main(["--output", str(cli_out), "--hypothesis-id", "hyp-cli-01"])
    assert rc == 2
    assert not cli_out.exists()
