"""Hostile red-team behavioral tests for Wave-4A #5 (#4073).

Verifies:
  1. /unhollow detects dead zero-caller modules, hollow stubs, and near-duplicate
     implementations while skipping .worktrees in <100ms with zero false positives.
  2. /specialize chained portal (unhollow -> specialize -> shatter) emits strictly
     disjoint specialist specs and rejects overlapping write globs fail-closed.
  3. Wave-boundary self_perception + synergy_wave_injector discover concrete
     cross-organ synergies with deterministic ranking.
  4. astra_scar_ingestor deduplicates repeated findings and rejects scars missing
     reason or expiry fail-closed.
  5. Live CLI `frontier-specialize verify --json --fail-on-violation` exits 0
     and handles >300-char inline --input-json without Linux ENAMETOOLONG.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.eval.self_perception import (
    OrganPerceptionNode,
    snapshot_self_perception,
)
from fractalpus.eval.synergy_wave_injector import synthesize_synergies
from fractalpus.pilots.specialize.specialist_forge import (
    OverlapViolationError,
    SpecialistSpec,
    run_unhollow_specialize_shatter,
    validate_disjoint_globs,
)
from fractalpus.pilots.unhollow.unhollow_engine import scan_unhollow
from fractalpus.quality.astra_scar_ingestor import (
    ScarValidationError,
    ingest_astra_scars,
)


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_unhollow_detects_stubs_shelfware_duplicates_and_skips_worktrees(tmp_path: Path) -> None:
    # Wired substantive module (must produce ZERO false positives)
    _write(tmp_path / "app" / "__init__.py", "")
    _write(
        tmp_path / "app" / "core_math.py",
        "def weighted_sum(values: list[int], factor: int) -> int:\n"
        "    acc = 0\n"
        "    for item in values:\n"
        "        if item > 0:\n"
        "            acc += item * factor\n"
        "    return acc\n",
    )
    _write(
        tmp_path / "app" / "runner.py",
        "from app.core_math import weighted_sum\n"
        "def execute(nums: list[int]) -> int:\n"
        "    return weighted_sum(nums, 3)\n"
        "if __name__ == '__main__':\n"
        "    execute([1, 2, 3])\n",
    )

    # Dead zero-caller module with hollow stubs
    _write(
        tmp_path / "app" / "shelfware.py",
        "def hollow_pass() -> None:\n"
        "    pass\n\n"
        "def hollow_ellipsis() -> None:\n"
        "    ...\n\n"
        "def hollow_not_impl() -> int:\n"
        "    raise NotImplementedError('todo')\n\n"
        "def hollow_const() -> dict:\n"
        "    return {}\n",
    )

    # Near-duplicate implementation of weighted_sum with renamed identifiers
    _write(
        tmp_path / "app" / "dup_math.py",
        "def scaled_total(items: list[int], mult: int) -> int:\n"
        "    total = 0\n"
        "    for elem in items:\n"
        "        if elem > 0:\n"
        "            total += elem * mult\n"
        "    return total\n",
    )

    # Poisoned .worktrees directory that MUST be skipped cleanly
    for idx in range(15):
        _write(
            tmp_path / ".worktrees" / f"wt_{idx}" / "ghost.py",
            "def ignored_stub():\n    pass\n",
        )

    report = scan_unhollow(tmp_path)

    # Speed & pruning check
    assert report.elapsed_ms < 100.0
    assert all(".worktrees" not in f.file_path for f in report.hollow_stubs)
    assert all(".worktrees" not in m.file_path for m in report.zero_caller_modules)

    # Zero false positives on wired substantive module
    stub_symbols = {f.symbol for f in report.hollow_stubs}
    assert "weighted_sum" not in stub_symbols
    assert "execute" not in stub_symbols
    assert {"hollow_pass", "hollow_ellipsis", "hollow_not_impl", "hollow_const"}.issubset(
        stub_symbols
    )

    zero_mods = {m.module_name for m in report.zero_caller_modules}
    assert "app.shelfware" in zero_mods
    assert "app.core_math" not in zero_mods

    # Near-duplicate detection
    dup_pairs = {(d.left_symbol, d.right_symbol) for d in report.duplicate_implementations}
    assert ("weighted_sum", "scaled_total") in dup_pairs or (
        "scaled_total",
        "weighted_sum",
    ) in dup_pairs

    # Rip/unify plan populated
    action_kinds = {a.action_kind for a in report.rip_unify_plan}
    assert {"RIP_SHELFWARE", "UNHOLLOW_STUB", "UNIFY_DUPLICATE"}.issubset(action_kinds)


def test_specialize_chained_portal_disjoint_and_rejects_overlaps(tmp_path: Path) -> None:
    _write(tmp_path / "pkg" / "__init__.py", "")
    _write(tmp_path / "pkg" / "alpha.py", "def stub_a():\n    pass\n")
    _write(tmp_path / "pkg" / "beta.py", "def stub_b():\n    raise NotImplementedError()\n")

    plan = run_unhollow_specialize_shatter(tmp_path)
    assert plan.disjoint_verified is True
    assert len(plan.specialists) >= 2
    assert len(plan.shatter_slices) == len(plan.specialists)
    # Re-validating emitted specs must produce zero overlaps
    assert validate_disjoint_globs(plan.specialists, raise_on_violation=False) == []

    # Hostile overlapping write globs MUST be rejected fail-closed
    overlapping_specs = [
        SpecialistSpec("spec-a", "builder", "pkg", "edit pkg", ("pkg/**",)),
        SpecialistSpec("spec-b", "builder", "pkg", "edit alpha", ("pkg/alpha.py",)),
    ]
    with pytest.raises(OverlapViolationError) as exc_info:
        validate_disjoint_globs(overlapping_specs, raise_on_violation=True)
    assert len(exc_info.value.overlaps) == 1

    wildcard_specs = [
        SpecialistSpec("spec-w1", "builder", "pkg", "edit a_*", ("pkg/a_*.py",)),
        SpecialistSpec("spec-w2", "builder", "pkg", "edit *_b", ("pkg/*_b.py",)),
    ]
    with pytest.raises(OverlapViolationError):
        validate_disjoint_globs(wildcard_specs, raise_on_violation=True)


def test_self_perception_and_synergy_wave_injector_deterministic(tmp_path: Path) -> None:
    _write(tmp_path / "organs" / "__init__.py", "")
    _write(
        tmp_path / "organs" / "reopen_radar.py",
        "def detect_reopen(events: list[str]) -> bool:\n    return len(events) > 0\n",
    )
    _write(
        tmp_path / "organs" / "belief_dag.py",
        "def propagate_belief(score: float) -> float:\n    return score * 0.9\n",
    )
    _write(
        tmp_path / "organs" / "voi_planner.py",
        "def choose_probe(scores: list[float]) -> float:\n    return max(scores, default=0.0)\n",
    )

    snap = snapshot_self_perception(tmp_path)
    assert snap.total_organs == 3
    assert snap.unrealized_potential_organs == 3
    assert snap.prior_art_receipt.passed is True

    proposals_run_1 = synthesize_synergies(snap)
    proposals_run_2 = synthesize_synergies(snap)
    assert [p.proposal_id for p in proposals_run_1] == [p.proposal_id for p in proposals_run_2]
    assert proposals_run_1[0].archetype == "epistemic_reopen_triage_triad"
    assert set(proposals_run_1[0].organs) == {"reopen_radar", "belief_dag", "voi_planner"}

    # Also verify general discovered cluster synthesis
    custom_nodes = [
        OrganPerceptionNode("drift_monitor", "m.py", "obs", 0, 0, "UNREALIZED_POTENTIAL", ("perception",)),
        OrganPerceptionNode("risk_planner", "p.py", "plan", 1, 0, "UNDERUTILIZED", ("reasoning",)),
        OrganPerceptionNode("patch_forge", "f.py", "exec", 0, 0, "UNREALIZED_POTENTIAL", ("actuation",)),
    ]
    custom_proposals = synthesize_synergies(custom_nodes)
    assert any(p.archetype == "discovered_sense_plan_act_triad" for p in custom_proposals)


def test_astra_scar_ingestor_deduplicates_and_rejects_missing_reason_or_expiry() -> None:
    findings = [
        {
            "title": "Enforce disjoint write globs",
            "category": "concurrency",
            "reason": "Prevent parallel sniper merge conflicts",
            "expiry": "2027-06-01",
            "source": "astra-run-1",
            "target_pattern": "fractalpus/pilots/*.py",
        },
        {
            "title": "Enforce   disjoint write globs ",
            "category": "concurrency",
            "reason": "Prevent parallel sniper merge conflicts",
            "expiry": "2027-06-01",
            "source": "astra-run-2",
            "target_pattern": "fractalpus/pilots/*.py",
        },
    ]
    report = ingest_astra_scars(findings, strict=True)
    assert len(report.accepted) == 1
    assert report.deduplicated_count == 1
    assert report.accepted[0].occurrences == 2
    assert set(report.accepted[0].sources) == {"astra-run-1", "astra-run-2"}
    assert report.accepted[0].invariant_rule.target_pattern == "fractalpus/pilots/*.py"

    # Missing reason -> fail-closed
    with pytest.raises(ScarValidationError):
        ingest_astra_scars([{"title": "Missing reason", "expiry": "2027-01-01"}], strict=True)

    # Missing expiry -> fail-closed
    with pytest.raises(ScarValidationError):
        ingest_astra_scars([{"title": "Missing expiry", "reason": "Because"}], strict=True)


def test_cli_frontier_specialize_verify_and_long_inline_json() -> None:
    # >300-char inline JSON string to guard against Linux ENAMETOOLONG
    long_payload = json.dumps(
        {
            "findings": [
                {
                    "title": f"Inline scar invariant {i}",
                    "category": "hygiene",
                    "reason": "Prevent regression across wave boundaries with durable receipts",
                    "expiry": "2027-12-31",
                    "source": "cli-test",
                }
                for i in range(4)
            ]
        }
    )
    assert len(long_payload) > 300

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cli",
            "frontier-specialize",
            "verify",
            "--json",
            "--fail-on-violation",
            "--input-json",
            long_payload,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["checks"]["inline_input_json"] is True
    assert data["checks"]["unhollow_and_chained_portal"] is True
