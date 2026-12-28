"""Behavioral proof-of-contract tests for unified wisdom/scar pipeline and epistemic relocation (#3097)."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
import runpy
import subprocess
import sys
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_wisdom_four_stage_separation_and_five_state_mapping() -> None:
    """Each of the 4 stages maps distinctly and fail-closed to the 5-state contract."""
    from fractalpus.effective_work import DECISION_EFFECT_STATES as CANONICAL_STATES
    from fractalpus.graveyard_cells import (
        DECISION_EFFECT_STATES,
        STAGE_TO_EFFECT_STATE,
        WISDOM_STAGES,
        WisdomScarReceipt,
        evaluate_effectiveness,
    )

    assert DECISION_EFFECT_STATES == CANONICAL_STATES
    assert WISDOM_STAGES == ("retrieved", "delivered", "used", "prevented")
    assert STAGE_TO_EFFECT_STATE == {
        "retrieved": "ENABLED",
        "delivered": "INVOKED",
        "used": "CONSUMED",
        "prevented": "EFFECTIVE",
    }

    r0 = WisdomScarReceipt(item_id="scar-001", source="graveyard", scope_id="s1")
    assert r0.completed_stages == ()
    assert r0.effect_state == "AVAILABLE"
    assert r0.effective is False

    # Dry-run never promotes beyond AVAILABLE even if flags are set.
    r_dry = r0.record_stage("retrieved", receipt="ret:1", dry_run=True)
    assert r_dry.effect_state == "AVAILABLE"
    assert r_dry.effective is False

    # Strict monotonic progression through all 4 stages.
    r1 = r0.record_stage("retrieved", receipt="ret:1")
    assert r1.completed_stages == ("retrieved",)
    assert r1.effect_state == "ENABLED"
    assert r1.effective is False

    r2 = r1.record_stage("delivered", consumer_id="lane-a", receipt="del:1")
    assert r2.completed_stages == ("retrieved", "delivered")
    assert r2.effect_state == "INVOKED"
    assert r2.effective is False

    r3 = r2.record_stage("used", receipt="use:1")
    assert r3.completed_stages == ("retrieved", "delivered", "used")
    assert r3.effect_state == "CONSUMED"
    assert r3.effective is False

    # prevented without independent verification stays CONSUMED.
    r4_unverified = r3.record_stage(
        "prevented",
        receipt="prev:1",
        independent_outcome_verified=False,
    )
    assert r4_unverified.effect_state == "CONSUMED"
    assert r4_unverified.effective is False

    # prevented verified without receipt stays CONSUMED.
    r4_no_receipt = r3.record_stage(
        "prevented",
        receipt="",
        independent_outcome_verified=True,
    )
    assert r4_no_receipt.effect_state == "CONSUMED"
    assert r4_no_receipt.effective is False

    # Full verified prevented stage with receipt reaches EFFECTIVE.
    r4_ok = r3.record_stage(
        "prevented",
        receipt="prev:verified:1",
        independent_outcome_verified=True,
    )
    assert r4_ok.completed_stages == ("retrieved", "delivered", "used", "prevented")
    assert r4_ok.effect_state == "EFFECTIVE"
    assert r4_ok.effective is True

    # Skipping prerequisite stages fails closed.
    skipped = evaluate_effectiveness(
        {
            "retrieved": False,
            "delivered": True,
            "used": True,
            "prevented": True,
            "prevented_receipt": "prev:1",
            "independent_outcome_verified": True,
        }
    )
    assert skipped["effect_state"] == "AVAILABLE"
    assert skipped["effective"] is False
    assert "retrieved" in skipped["missing_prerequisite_stages"]

    skipped_del = evaluate_effectiveness(
        {
            "retrieved": True,
            "delivered": False,
            "used": True,
            "prevented": True,
            "prevented_receipt": "prev:1",
            "independent_outcome_verified": True,
        }
    )
    assert skipped_del["effect_state"] == "ENABLED"
    assert "delivered" in skipped_del["missing_prerequisite_stages"]


def test_wisdom_pipeline_persists_and_summarizes_stage_receipts(tmp_path: Path) -> None:
    """WisdomPipeline appends events, materializes per-item state, and summarizes counts."""
    from fractalpus.graveyard_cells import WisdomPipeline

    ledger = tmp_path / "wisdom_receipts.jsonl"
    pipe = WisdomPipeline(ledger_path=ledger)

    pipe.record_stage("scar-a", "retrieved", scope_id="core", receipt="r:a")
    pipe.record_stage("scar-b", "retrieved", scope_id="core", receipt="r:b")
    pipe.record_stage("scar-b", "delivered", consumer_id="l3-1", receipt="d:b")
    pipe.record_stage("scar-c", "retrieved", scope_id="core", receipt="r:c")
    pipe.record_stage("scar-c", "delivered", consumer_id="l3-2", receipt="d:c")
    pipe.record_stage("scar-c", "used", receipt="u:c")
    pipe.record_stage(
        "scar-c",
        "prevented",
        receipt="p:c",
        independent_outcome_verified=True,
    )

    assert pipe.get_receipt("scar-a").effect_state == "ENABLED"  # type: ignore[union-attr]
    assert pipe.get_receipt("scar-b").effect_state == "INVOKED"  # type: ignore[union-attr]
    assert pipe.get_receipt("scar-c").effect_state == "EFFECTIVE"  # type: ignore[union-attr]

    summary = pipe.summary()
    assert summary["total"] == 3
    assert summary["stage_counts"] == {
        "retrieved": 3,
        "delivered": 2,
        "used": 1,
        "prevented": 1,
    }
    assert summary["effect_state_counts"]["ENABLED"] == 1
    assert summary["effect_state_counts"]["INVOKED"] == 1
    assert summary["effect_state_counts"]["EFFECTIVE"] == 1
    assert summary["effective_count"] == 1

    # Reload from disk proves append-only persistence.
    reloaded = WisdomPipeline(ledger_path=ledger)
    assert reloaded.get_receipt("scar-c").effective is True  # type: ignore[union-attr]
    assert len(reloaded.list_receipts(effect_state="EFFECTIVE")) == 1


def test_memory_rollup_stdlib_only_max_bytes_and_receipts(tmp_path: Path) -> None:
    """scripts/memory_rollup.py stays stdlib-only under python -I, preserves MAX_ROLLUP_BYTES, and emits 4-stage receipts."""
    script = REPO_ROOT / "scripts" / "memory_rollup.py"
    code = (
        "import importlib.util, json, pathlib, sys; "
        f"spec = importlib.util.spec_from_file_location('mr', {str(script)!r}); "
        "mod = importlib.util.module_from_spec(spec); "
        "spec.loader.exec_module(mod); "
        "assert mod.MAX_ROLLUP_BYTES == 20 * 1024; "
        "assert mod._enforce_max_bytes({'scope_id': 'x' * 50000, 'entries': []}, 2) == b'{}'; "
        "assert mod.build_wisdom_receipt('i1')['effect_state'] == 'AVAILABLE'; "
        "assert mod.build_wisdom_receipt('i1', retrieved=True)['effect_state'] == 'ENABLED'; "
        "assert mod.build_wisdom_receipt('i1', retrieved=True, delivered=True)['effect_state'] == 'INVOKED'; "
        "assert mod.build_wisdom_receipt('i1', retrieved=True, delivered=True, used=True)['effect_state'] == 'CONSUMED'; "
        "assert mod.build_wisdom_receipt('i1', retrieved=True, delivered=True, used=True, prevented=True, "
        "prevented_receipt='p1', independent_outcome_verified=True)['effect_state'] == 'EFFECTIVE'; "
        "assert mod.build_wisdom_receipt('i1', retrieved=True, delivered=True, used=True, prevented=True, "
        "prevented_receipt='', independent_outcome_verified=True)['effect_state'] == 'CONSUMED'; "
        "print('OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    assert proc.stdout.strip() == "OK"

    # End-to-end append -> compact -> recall_with_receipts in temp dir.
    import importlib.util

    spec = importlib.util.spec_from_file_location("memory_rollup_test_mod", script)
    assert spec is not None and spec.loader is not None
    mr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mr)

    base_dir = tmp_path / "rollups"
    mr.append_episode(
        "epistemic_w203",
        {
            "timestamp": "2026-12-27T12:00:00Z",
            "summary": "Keep memory_rollup stdlib-only and enforce MAX_ROLLUP_BYTES.",
            "tags": ["memory_rollup", "invariant"],
        },
        base_dir=base_dir,
    )
    compact_res = mr.compact_incremental("epistemic_w203", base_dir=base_dir)
    assert compact_res["rollup_bytes"] <= mr.MAX_ROLLUP_BYTES

    retrieved_only = mr.recall_with_receipts(
        "epistemic_w203",
        "MAX_ROLLUP_BYTES",
        base_dir=base_dir,
    )
    assert len(retrieved_only["entries"]) == 1
    assert retrieved_only["receipts"][0]["effect_state"] == "ENABLED"
    assert retrieved_only["effect_state_counts"]["ENABLED"] == 1

    delivered = mr.recall_with_receipts(
        "epistemic_w203",
        "MAX_ROLLUP_BYTES",
        consumer_id="l3-consumer",
        mark_delivered=True,
        base_dir=base_dir,
    )
    assert delivered["receipts"][0]["effect_state"] == "INVOKED"
    assert delivered["receipts"][0]["delivered"] is True
    assert delivered["effect_state_counts"]["INVOKED"] == 1

    # Verify serialized JSON round-trip preserves 4-stage separation.
    raw = json.loads(json.dumps(delivered["receipts"][0]))
    assert raw["retrieved"] is True
    assert raw["delivered"] is True
    assert raw["used"] is False
    assert raw["prevented"] is False


def test_epistemic_relocation_canonical_and_shims() -> None:
    """benchmarks.epistemic owns canonical implementations; fractalpus.epistemic shims preserve identity, patch, and runpy."""
    canonical_pkg = importlib.import_module("benchmarks.epistemic")
    assert Path(canonical_pkg.__file__).resolve().parent == REPO_ROOT / "benchmarks" / "epistemic"

    # Submodule shims alias sys.modules[__name__] to the canonical benchmarks.epistemic module.
    shim_pairs = [
        ("fractalpus.epistemic.gen_crucible.five_arm_runner", "benchmarks.epistemic.gen_crucible.five_arm_runner"),
        ("fractalpus.epistemic.gen_crucible.judge_qualifier", "benchmarks.epistemic.gen_crucible.judge_qualifier"),
        ("fractalpus.epistemic.gen_crucible.lost_civ_canary", "benchmarks.epistemic.gen_crucible.lost_civ_canary"),
        ("fractalpus.epistemic.gen_crucible.niche_archive", "benchmarks.epistemic.gen_crucible.niche_archive"),
        ("fractalpus.epistemic.gen_crucible.step8_ablation", "benchmarks.epistemic.gen_crucible.step8_ablation"),
        ("fractalpus.epistemic.policy_tournament.blind_decomp_protocol", "benchmarks.epistemic.policy_tournament.blind_decomp_protocol"),
        ("fractalpus.epistemic.policy_tournament.event_replay", "benchmarks.epistemic.policy_tournament.event_replay"),
        ("fractalpus.epistemic.policy_tournament.extinction_tracker", "benchmarks.epistemic.policy_tournament.extinction_tracker"),
        ("fractalpus.epistemic.policy_tournament.flat_lease_challenger", "benchmarks.epistemic.policy_tournament.flat_lease_challenger"),
    ]
    for shim_name, canonical_name in shim_pairs:
        shim_mod = importlib.import_module(shim_name)
        canon_mod = importlib.import_module(canonical_name)
        assert shim_mod is canon_mod, f"Expected {shim_name} to alias {canonical_name}"
        assert Path(canon_mod.__file__).resolve().is_relative_to(REPO_ROOT / "benchmarks" / "epistemic")

    # Package __init__ shims preserve their own __name__ while exporting canonical symbols.
    gc_shim = importlib.import_module("fractalpus.epistemic.gen_crucible")
    pt_shim = importlib.import_module("fractalpus.epistemic.policy_tournament")
    assert gc_shim.__name__ == "fractalpus.epistemic.gen_crucible"
    assert pt_shim.__name__ == "fractalpus.epistemic.policy_tournament"

    # unittest.mock.patch against shim path mutates the canonical module object.
    canon_step8 = importlib.import_module("benchmarks.epistemic.gen_crucible.step8_ablation")
    sentinel = object()
    with patch("fractalpus.epistemic.gen_crucible.step8_ablation.datetime", sentinel):
        assert canon_step8.datetime is sentinel

    # runpy.run_path against the shim path executes and returns the full namespace.
    shim_judge_path = REPO_ROOT / "fractalpus" / "epistemic" / "gen_crucible" / "judge_qualifier.py"
    ns = runpy.run_path(str(shim_judge_path))
    assert "GEN0_COMMIT" in ns and "BlindedSpecimen" in ns
    assert any(callable(v) for k, v in ns.items() if not k.startswith("_"))


@pytest.mark.parametrize(
    "rel_shim",
    [
        "fractalpus/epistemic/gen_crucible/five_arm_runner.py",
        "fractalpus/epistemic/gen_crucible/judge_qualifier.py",
        "fractalpus/epistemic/gen_crucible/lost_civ_canary.py",
        "fractalpus/epistemic/gen_crucible/niche_archive.py",
        "fractalpus/epistemic/gen_crucible/step8_ablation.py",
        "fractalpus/epistemic/policy_tournament/blind_decomp_protocol.py",
        "fractalpus/epistemic/policy_tournament/event_replay.py",
        "fractalpus/epistemic/policy_tournament/extinction_tracker.py",
        "fractalpus/epistemic/policy_tournament/flat_lease_challenger.py",
    ],
)
def test_shim_files_stay_thin(rel_shim: str) -> None:
    """Each relocated submodule shim stays compact rather than duplicating implementation LOC."""
    lines = (REPO_ROOT / rel_shim).read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 40, f"{rel_shim} has {len(lines)} lines; expected thin shim"
