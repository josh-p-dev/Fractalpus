"""Behavioral tests for R47-11 effective work gate and post-wave sleep autophagy.

Covers:
1. Consecutive zero-effective waves flagging BORAX_SHELFWARE_CANDIDATE even when invoked > 0.
2. Single zero-effective wave NOT flagged.
3. Recovery on a subsequent wave with effective > 0 NOT flagged.
4. Idempotent v2.0 HarvestedScar P1 antibody emission in .ops/graveyard.jsonl.
5. Multi-source ingestion (capability_ledger.jsonl, organ_effectiveness_history.jsonl,
   organ_release_history.jsonl), zero/empty-benefit theater rejection, legacy Pareto-only
   backwards compatibility, and corrupt JSONL tolerance.
6. Dynamic organ discovery via get_organ_probe_registry(), stagnant overlay/organ merge,
   and fail-closed immutable rail enforcement in build_entropy_reaper_pr_plan().
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from typing import Any

import pytest

from fractalpus.consolidation.autophagy import (
    BORAX_SHELFWARE_TAG,
    build_entropy_reaper_pr_plan,
    detect_borax_shelfware_organs,
    detect_stagnant_overlays_and_organs,
    emit_graveyard_antibodies,
    run_autophagy_sweep,
)


def _write_jsonl(path: Path, rows: list[dict[str, Any] | str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for row in rows:
        if isinstance(row, str):
            lines.append(row)
        else:
            lines.append(json.dumps(row, sort_keys=True))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _init_minimal_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, capture_output=True, text=True, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Autophagy Test"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    (repo / "README.md").write_text("# Fixture Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, capture_output=True, text=True, check=True)
    subprocess.run(
        ["git", "commit", "-m", "chore: initial fixture"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return repo


def test_flags_organ_with_zero_effective_across_two_consecutive_waves_even_if_invoked(
    tmp_path: Path,
) -> None:
    """Test 1: effective == 0 across 2 consecutive waves flags BORAX_SHELFWARE_CANDIDATE even if invoked > 0."""
    ops_dir = tmp_path / ".ops"
    _write_jsonl(
        ops_dir / "consolidation" / "organ_effectiveness_history.jsonl",
        [
            {"wave_id": "wave-1", "organ_id": "synth_theater_organ", "invoked": 4, "effective": 0},
            {"wave_id": "wave-2", "organ_id": "synth_theater_organ", "invoked": 3, "effective": 0},
        ],
    )

    result = detect_borax_shelfware_organs(
        ops_dir,
        min_zero_effective_waves=2,
        organ_ids=["synth_theater_organ"],
    )

    assert result["classification"] == BORAX_SHELFWARE_TAG
    assert result["borax_shelfware_count"] == 1
    assert result["shelfware_count"] == 1
    assert result["compost_ids"] == ["synth_theater_organ"]

    flagged = result["borax_shelfware_organs"]
    assert len(flagged) == 1
    entry = flagged[0]
    assert entry["classification"] == BORAX_SHELFWARE_TAG
    assert entry["organ_id"] == "synth_theater_organ"
    assert entry["consecutive_zero_effective_waves"] == 2
    assert entry["total_invoked"] > 0
    assert entry["total_effective"] == 0
    assert entry["recommended_action"] == "borax_compost"
    assert entry["compost_candidate"] is True


def test_does_not_flag_organ_with_zero_effective_in_only_one_wave(tmp_path: Path) -> None:
    """Test 2: effective == 0 in only 1 wave is NOT flagged."""
    ops_dir = tmp_path / ".ops"
    _write_jsonl(
        ops_dir / "consolidation" / "organ_effectiveness_history.jsonl",
        [
            {"wave_id": "wave-1", "organ_id": "synth_single_wave_organ", "invoked": 2, "effective": 0},
        ],
    )

    result = detect_borax_shelfware_organs(
        ops_dir,
        min_zero_effective_waves=2,
        organ_ids=["synth_single_wave_organ"],
    )

    assert result["borax_shelfware_count"] == 0
    assert result["borax_shelfware_organs"] == []
    assert result["compost_ids"] == []


@pytest.mark.parametrize(
    "fields",
    [
        {"effective": 0, "elapsed_ms": 1},
        {"effective_count": 0, "measured_benefit": {"saved_ms": 20}},
        {"detail": {"effective": 0, "saved_ms": 20}},
        {"detail": {"elapsed_ms": 1}},
        {"measured_benefit": {"duration_ms": 1}},
        {"state": "verified", "detail": {"saved_ms": 20}},
    ],
)
def test_ledger_cannot_infer_effectiveness_from_zero_or_execution_cost(
    tmp_path: Path, fields: dict[str, Any],
) -> None:
    _write_jsonl(
        tmp_path / "capability_ledger.jsonl",
        [
            {
                "capability_id": "organ:router",
                "wave_id": wave,
                "provenance": "live_execution",
                "state": "effective",
                "invoked": 1,
                **fields,
            }
            for wave in ("wave-1", "wave-2")
        ],
    )
    report = detect_borax_shelfware_organs(tmp_path, organ_ids=["router"])
    assert report["compost_ids"] == ["router"]
    assert report["shelfware_organs"][0]["total_invoked"] == 2
    assert report["shelfware_organs"][0]["total_effective"] == 0


def test_observed_sleep_outcome_breaks_zero_wave_streak(tmp_path: Path) -> None:
    _write_jsonl(
        tmp_path / "consolidation" / "organ_effectiveness_history.jsonl",
        [
            {"organ_id": "routing_calibration", "wave_id": "wave-1", "effective": 0},
            {
                "organ_id": "routing_calibration", "wave_id": "wave-2", "effective": 1,
                "measured_benefit": {"samples_ingested": 5},
            },
        ],
    )
    report = detect_borax_shelfware_organs(tmp_path, organ_ids=["routing_calibration"])
    assert report["waves_observed"] == ["wave-1", "wave-2"]
    assert report["compost_ids"] == []


@pytest.mark.parametrize(
    "waves, timestamps",
    [
        (("wave-9", "wave-10", "wave-11"), (None, None, None)),
        (
            ("zeta", "beta", "alpha"),
            ("2026-04-01T06:00:00+06:00", "2026-04-01T01:00:00Z", "2026-04-01T02:00:00Z"),
        ),
    ],
)
def test_old_positive_ledger_entry_precedes_two_newer_zero_waves_across_sources(
    tmp_path: Path, waves: tuple[str, ...], timestamps: tuple[str | None, ...],
) -> None:
    _write_jsonl(
        tmp_path / "capability_ledger.jsonl",
        [{
            "capability_id": "organ:router", "wave_id": waves[0], "timestamp_utc": timestamps[0],
            "provenance": "live_execution", "state": "effective", "detail": {"saved_ms": 12},
        }],
    )
    _write_jsonl(
        tmp_path / "consolidation" / "organ_release_history.jsonl",
        [{
            "organ_id": "router", "release_tag": waves[1], "timestamp_utc": timestamps[1],
            "invoked": 1, "effective": 0,
        }],
    )
    _write_jsonl(
        tmp_path / "consolidation" / "organ_effectiveness_history.jsonl",
        [{
            "organ_id": "router", "wave_id": waves[2], "timestamp_utc": timestamps[2],
            "invoked": 1, "effective": 1, "measured_benefit": {"elapsed_ms": 1},
        }],
    )
    report = detect_borax_shelfware_organs(tmp_path, organ_ids=["router"])
    assert report["waves_observed"] == list(waves)
    assert report["compost_ids"] == ["router"]
    assert report["shelfware_organs"][0]["consecutive_zero_effective_waves"] == 2
    assert report["shelfware_organs"][0]["total_effective"] == 1


def test_recovered_organ_with_positive_effective_in_third_wave_is_not_flagged(
    tmp_path: Path,
) -> None:
    """Test 3: effective == 0 in wave-1 and wave-2, then effective == 2 in wave-3 -> recovered, NOT flagged."""
    ops_dir = tmp_path / ".ops"
    _write_jsonl(
        ops_dir / "consolidation" / "organ_effectiveness_history.jsonl",
        [
            {"wave_id": "wave-1", "organ_id": "synth_recovering_organ", "invoked": 2, "effective": 0},
            {"wave_id": "wave-2", "organ_id": "synth_recovering_organ", "invoked": 2, "effective": 0},
            {"wave_id": "wave-3", "organ_id": "synth_recovering_organ", "invoked": 3, "effective": 2},
        ],
    )

    result = detect_borax_shelfware_organs(
        ops_dir,
        min_zero_effective_waves=2,
        organ_ids=["synth_recovering_organ"],
    )

    assert result["borax_shelfware_count"] == 0
    assert result["borax_shelfware_organs"] == []
    assert result["compost_ids"] == []


def test_run_autophagy_sweep_emits_idempotent_v2_borax_shelfware_scar(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test 4: run_autophagy_sweep(dry_run=False) writes v2.0 P1 HarvestedScar idempotently."""
    import fractalpus.organ_probes as organ_probes

    monkeypatch.setattr(organ_probes, "get_organ_probe_registry", lambda: ())

    repo = _init_minimal_git_repo(tmp_path)
    ops_dir = tmp_path / ".ops"
    _write_jsonl(
        ops_dir / "consolidation" / "organ_effectiveness_history.jsonl",
        [
            {"wave_id": "wave-1", "organ_id": "synth_dormant_organ", "invoked": 5, "effective": 0},
            {"wave_id": "wave-2", "organ_id": "synth_dormant_organ", "invoked": 4, "effective": 0},
        ],
    )

    first = run_autophagy_sweep(repo, ops_dir=ops_dir, dry_run=False, min_zero_effective_waves=2)
    assert first["borax_shelfware"]["borax_shelfware_count"] == 1
    assert first["graveyard"]["appended_count"] >= 1
    assert isinstance(first.get("receipt_sha256"), str) and len(first["receipt_sha256"]) == 64

    graveyard_path = ops_dir / "graveyard.jsonl"
    assert graveyard_path.is_file()
    records = [
        json.loads(line)
        for line in graveyard_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    borax_scars = [
        rec
        for rec in records
        if BORAX_SHELFWARE_TAG in (rec.get("tags") or [])
    ]
    assert len(borax_scars) == 1
    scar = borax_scars[0]
    assert scar["schema_version"] == "2.0"
    assert scar["severity"] == "P1"
    for expected_tag in ("autophagy", "borax_shelfware", "BORAX_SHELFWARE_CANDIDATE"):
        assert expected_tag in scar["tags"]
    assert scar["symptom_pattern"] == "synth_dormant_organ"

    # Second run must dedupe cleanly without appending duplicate scars.
    second = run_autophagy_sweep(repo, ops_dir=ops_dir, dry_run=False, min_zero_effective_waves=2)
    assert second["graveyard"]["appended_count"] == 0
    assert second["graveyard"]["deduped_count"] >= 1

    records_after = [
        json.loads(line)
        for line in graveyard_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(records_after) == len(records)


def test_multi_source_ingestion_theater_rejection_legacy_pareto_and_corrupt_jsonl(
    tmp_path: Path,
) -> None:
    """Test 5: capability_ledger (state+detail & stage+provenance + theater rejection),
    organ_effectiveness_history, organ_release_history (ignoring legacy Pareto-only rows),
    and tolerance for malformed/corrupt JSONL lines.
    """
    ops_dir = tmp_path / ".ops"

    # 1. capability_ledger.jsonl: mix of state+detail, stage+provenance, zero/empty-benefit theater, and corrupt lines.
    _write_jsonl(
        ops_dir / "capability_ledger.jsonl",
        [
            "{not valid json",
            "[1, 2, 3]",
            # Real positive benefit via state + detail -> NOT shelfware.
            {
                "organ_id": "synth_ledger_effective",
                "state": "invoked",
                "detail": {"wave_id": "wave-1"},
            },
            {
                "organ_id": "synth_ledger_effective",
                "state": "effective",
                "provenance": "live_execution",
                "detail": {"wave_id": "wave-1", "saved_ms": 42.5},
            },
            {
                "organ_id": "synth_ledger_effective",
                "state": "verified",
                "detail": {"wave_id": "wave-2", "tokens_saved": 120},
            },
            # Theater via stage + provenance (zero benefit and empty provenance) -> FLAGGED.
            {
                "capability_id": "synth_ledger_theater",
                "stage": "invoked",
                "provenance": {"wave_id": "wave-1"},
            },
            {
                "capability_id": "synth_ledger_theater",
                "stage": "effective",
                "provenance": {"wave_id": "wave-1", "saved_ms": 0, "usd_saved": 0.0},
            },
            {
                "capability_id": "synth_ledger_theater",
                "stage": "verified",
                "provenance": {"wave_id": "wave-2"},
            },
        ],
    )

    # 2. organ_effectiveness_history.jsonl: zero-benefit theater rejected + corrupt line.
    _write_jsonl(
        ops_dir / "consolidation" / "organ_effectiveness_history.jsonl",
        [
            "corrupt-line-without-braces",
            {
                "wave_id": "wave-1",
                "organ_id": "synth_history_theater",
                "invoked": 3,
                "effective": 2,
                "measured_benefit": {"saved_ms": 0, "tokens_saved": 0},
            },
            {
                "wave_id": "wave-2",
                "organ_id": "synth_history_theater",
                "invoked": 2,
                "effective": 1,
                "measured_benefit": {"saved_ms": 0.0, "usd_saved": 0.0},
            },
        ],
    )

    # 3. organ_release_history.jsonl: legacy Pareto-only rows ignored + explicit zero-effective flagged + corrupt line.
    _write_jsonl(
        ops_dir / "consolidation" / "organ_release_history.jsonl",
        [
            '{"broken": ',
            # Legacy Pareto-only rows (NO effectiveness fields) -> must be ignored!
            {"organ_id": "synth_legacy_pareto", "release_tag": "wave-1", "pareto_dominates": True},
            {"organ_id": "synth_legacy_pareto", "release_tag": "wave-2", "pareto_dominates": True},
            # Explicit effectiveness fields with effective == 0 -> FLAGGED!
            {"organ_id": "synth_release_shelfware", "release_tag": "wave-1", "invoked": 2, "effective": 0},
            {"organ_id": "synth_release_shelfware", "release_tag": "wave-2", "invoked": 1, "effective": 0},
        ],
    )

    result = detect_borax_shelfware_organs(
        ops_dir,
        min_zero_effective_waves=2,
        organ_ids=[
            "synth_ledger_effective",
            "synth_ledger_theater",
            "synth_history_theater",
            "synth_release_shelfware",
        ],
    )

    compost_ids = set(result["compost_ids"])
    assert "synth_ledger_theater" in compost_ids
    assert "synth_history_theater" in compost_ids
    assert "synth_release_shelfware" in compost_ids
    assert "synth_ledger_effective" not in compost_ids
    assert "synth_legacy_pareto" not in compost_ids


def test_dynamic_probe_registry_discovery_stagnant_merge_and_immutable_rail_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test 6: Dynamic organ discovery from get_organ_probe_registry(), stagnant merge,
    and fail-closed immutable rail enforcement in build_entropy_reaper_pr_plan().
    """
    import fractalpus.organ_probes as organ_probes

    synthetic_registry = (
        {
            "id": "synth_silent_required_organ",
            "name": "Synthetic Silent Required Organ",
            "required": True,
            "optional_until_merged": False,
            "order": 10,
            "remediation": None,
            "module_name": "fractalpus.organ_probes.synth_silent_required_organ",
            "audit_fn": lambda _ctx: {"ok": True},
        },
        {
            "id": "synth_active_required_organ",
            "name": "Synthetic Active Required Organ",
            "required": True,
            "optional_until_merged": False,
            "order": 20,
            "remediation": None,
            "module_name": "fractalpus.organ_probes.synth_active_required_organ",
            "audit_fn": lambda _ctx: {"ok": True},
        },
        {
            "id": "synth_optional_unmerged_organ",
            "name": "Synthetic Optional Organ",
            "required": False,
            "optional_until_merged": True,
            "order": 30,
            "remediation": None,
            "module_name": "fractalpus.organ_probes.synth_optional_unmerged_organ",
            "audit_fn": lambda _ctx: {"ok": True},
        },
    )
    monkeypatch.setattr(organ_probes, "get_organ_probe_registry", lambda: synthetic_registry)

    ops_dir = tmp_path / ".ops"
    # Only synth_active_required_organ logs effective work across 2 waves;
    # synth_silent_required_organ is completely silent across both waves.
    _write_jsonl(
        ops_dir / "consolidation" / "organ_effectiveness_history.jsonl",
        [
            {"wave_id": "wave-1", "organ_id": "synth_active_required_organ", "invoked": 2, "effective": 2},
            {"wave_id": "wave-2", "organ_id": "synth_active_required_organ", "invoked": 3, "effective": 2},
        ],
    )

    # 1. Dynamic discovery without passing organ_ids.
    shelfware = detect_borax_shelfware_organs(ops_dir, min_zero_effective_waves=2)
    assert "synth_silent_required_organ" in shelfware["compost_ids"]
    assert "synth_active_required_organ" not in shelfware["compost_ids"]

    # 2. detect_stagnant_overlays_and_organs merges shelfware cleanly.
    stagnant = detect_stagnant_overlays_and_organs(ops_dir, min_zero_effective_waves=2)
    assert stagnant["borax_shelfware_count"] >= 1
    assert "synth_silent_required_organ" in stagnant["compost_ids"]
    merged_entry = next(
        item for item in stagnant["stagnant_candidates"] if item["id"] == "synth_silent_required_organ"
    )
    assert merged_entry["classification"] == BORAX_SHELFWARE_TAG
    assert merged_entry["recommended_action"] == "borax_compost"

    # 3. build_entropy_reaper_pr_plan scores shelfware and stays fail-closed on immutable rails & .ops/.
    repo = _init_minimal_git_repo(tmp_path)
    findings = {
        "cement_tests": {"cement_tests": []},
        "ssot_drift": {"literal_drifts": []},
        "borax_shelfware": {
            "borax_shelfware_organs": [
                {
                    "classification": BORAX_SHELFWARE_TAG,
                    "organ_id": "synth_immutable_rail_target",
                    "path": "fractalpus/rsi/immutable_rails.py",
                    "reason": "effective_zero_for_2_consecutive_waves",
                    "recommended_action": "borax_compost",
                },
                {
                    "classification": BORAX_SHELFWARE_TAG,
                    "organ_id": "synth_ops_target",
                    "path": ".ops/state.json",
                    "reason": "effective_zero_for_2_consecutive_waves",
                    "recommended_action": "borax_compost",
                },
                {
                    "classification": BORAX_SHELFWARE_TAG,
                    "organ_id": "synth_safe_organ",
                    "path": "fractalpus/organ_probes/synth_safe_organ.py",
                    "reason": "effective_zero_for_2_consecutive_waves",
                    "recommended_action": "borax_compost",
                },
            ]
        },
    }

    plan = build_entropy_reaper_pr_plan(
        repo,
        findings,
        ops_dir=ops_dir,
        propose_pr=True,
        auto_merge_safe=True,
        dry_run=True,
    )
    assert plan["entropy_score"] >= 3.0
    assert plan["immutable_rails_ok"] is False
    assert plan["auto_merge_safe_allowed"] is False

    rejected_paths = {item["path"] for item in plan["rejected_immutable_rail_candidates"]}
    assert "fractalpus/rsi/immutable_rails.py" in rejected_paths
    assert ".ops/state.json" in rejected_paths

    safe_paths = {item["path"] for item in plan["safe_candidates"]}
    assert "fractalpus/organ_probes/synth_safe_organ.py" in safe_paths
    assert "fractalpus/rsi/immutable_rails.py" not in safe_paths
    assert ".ops/state.json" not in safe_paths

    # Verify direct emit_graveyard_antibodies dry_run is non-mutating.
    dry_grav = emit_graveyard_antibodies(ops_dir, findings, repo_root=repo, dry_run=True)
    assert dry_grav["dry_run"] is True
    assert not (ops_dir / "graveyard.jsonl").exists()
