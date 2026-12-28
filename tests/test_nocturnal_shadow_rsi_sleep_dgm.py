"""Non-dry-run E2E verification oracle for Nocturnal Shadow-RSI Sleep + DGM."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from fractalpus.arena.frontier_tasks import (
    FrontierAxisResult,
    FrontierSuiteReceipt,
    SCHEMA_VERSION as FRONTIER_SCHEMA_VERSION,
)
from fractalpus.arena.gepa_evolve_loop import load_rejected_patch_hashes
from fractalpus.arena_v2.signed_leaderboard import SignedParetoLeaderboard
from fractalpus.consolidation.autophagy import (
    detect_stagnant_overlays_and_organs,
    run_autophagy_sweep,
)
from fractalpus.consolidation.sleep_engine import run_sleep_consolidation
from fractalpus.eval_firewall import pin_evaluator_manifest, run_firewalled_evaluation
from fractalpus.evolution.gepa_dgm_daemon import (
    DEFAULT_E_VALUE_THRESHOLD,
    EvolutionDaemonConfig,
    EvolutionDaemonReport,
    ingest_production_traces,
    run_evolution_daemon,
)
from fractalpus.evolution.shadow_worktree import ShadowWorktree
from fractalpus.invention_synthesizer import (
    CEGISSynthesizer,
    TraceExample,
    synthesize_tier2_smartscript_candidate,
)
from fractalpus.map_elites.archive import (
    BehavioralDescriptor,
    EliteEntry,
    MapElitesArchive,
)
from fractalpus.rsi._io import utc_now_iso
from fractalpus.rsi.immutable_rails import ImmutableRailViolation


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(r, sort_keys=True) + "\n" for r in rows)
    path.write_text(text, encoding="utf-8")


def _init_ephemeral_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "shadow-rsi@example.invalid")
    _git(repo, "config", "user.name", "Shadow RSI Oracle")
    (repo / ".gitignore").write_text(".ops/\n", encoding="utf-8")
    builder_md = repo / "pcp" / "roles" / "builder.md"
    builder_md.parent.mkdir(parents=True, exist_ok=True)
    builder_md.write_text("# Builder Role\nBaseline instructions.\n", encoding="utf-8")
    _git(repo, "add", ".gitignore", "pcp/roles/builder.md")
    _git(repo, "commit", "-m", "chore: initial baseline")

    ops = repo / ".ops"
    _write_jsonl(
        ops / "cognitive_traces.jsonl",
        [
            {"schema_version": "2.0", "trace_id": f"tr-{i}", "command": "pytest -q", "status": "ok"}
            for i in range(4)
        ],
    )
    _write_jsonl(
        ops / "specialization" / "role_outcomes.jsonl",
        [{"schema_version": "1.0", "role": "builder", "outcome": "pass", "score": 0.85}],
    )
    _write_jsonl(
        ops / "specialization" / "overlays.jsonl",
        [
            {
                "overlay_id": "ovl-stagnant-01",
                "state": "ACTIVE",
                "consecutive_non_dominating_releases": 3,
            }
        ],
    )
    _write_jsonl(
        ops / "graveyard.jsonl",
        [
            {
                "schema_version": "2.0",
                "scar_id": "scar-e2e-01",
                "status": "active",
                "summary": "Avoid unverified mutations",
            }
        ],
    )
    return repo, ops


def _make_receipt(score: float, *, latency: float = 80.0, cost: float = 0.0) -> FrontierSuiteReceipt:
    axes = [
        FrontierAxisResult(
            axis_id=aid,
            axis_name=name,
            passed=score >= 0.5,
            score=score,
            latency_ms=latency,
            cost_usd=cost,
            critical_ok=score >= 0.3,
            metrics={"eval": True},
        )
        for aid, name in (
            (1, "polyglot_swe"),
            (2, "ghost_hands_smartscripts"),
            (3, "anti_fossilization_cellular"),
        )
    ]
    return FrontierSuiteReceipt(
        schema_version=FRONTIER_SCHEMA_VERSION,
        target_root=".",
        evaluated_utc=utc_now_iso(),
        axes=axes,
        composite_pareto_score=score * 10.0,
        all_critical_ok=all(a.critical_ok for a in axes),
        total_latency_ms=sum(a.latency_ms for a in axes),
        total_cost_usd=sum(a.cost_usd for a in axes),
    )


def _paired_observations(count: int, *, cand_quality: float) -> tuple[dict[str, Any], ...]:
    base = {
        "quality": 0.50,
        "latency": 1.0,
        "cost_per_task": 1.0,
        "anti_fossilization": 0.50,
        "visual_grounding": 0.50,
    }
    cand = {
        "quality": cand_quality,
        "latency": 0.2 if cand_quality >= 0.8 else 1.5,
        "cost_per_task": 0.2 if cand_quality >= 0.8 else 1.5,
        "anti_fossilization": 0.95 if cand_quality >= 0.8 else 0.30,
        "visual_grounding": 0.95 if cand_quality >= 0.8 else 0.30,
    }
    return tuple({"baseline": dict(base), "candidate": dict(cand)} for _ in range(count))


def _run_pinned_firewall_check(tmp_path: Path) -> None:
    eval_script = tmp_path / "holdout_eval.py"
    oracle_file = tmp_path / "holdout_oracle.json"
    oracle_file.write_text(json.dumps({"expected": 42}) + "\n", encoding="utf-8")
    eval_script.write_text(
        "import json\nprint(json.dumps({'score': 0.92, 'ok': True}))\n",
        encoding="utf-8",
    )
    manifest = pin_evaluator_manifest(
        evaluator_paths=[eval_script],
        oracle_paths=[oracle_file],
        allowed_root=tmp_path,
    )
    fw_receipt = run_firewalled_evaluation(
        [sys.executable, str(eval_script)],
        manifest=manifest,
        candidate_digest="cand-digest-e2e",
        cwd=tmp_path,
    )
    assert fw_receipt.tamper_detected is False
    assert fw_receipt.unavailable is False
    assert fw_receipt.returncode == 0


def _run_shadow_daemon(
    repo: Path,
    ops: Path,
    state_dir: Path,
    **kwargs: Any,
) -> EvolutionDaemonReport:
    return run_evolution_daemon(
        EvolutionDaemonConfig(
            repo_root=repo,
            ops_dir=ops,
            state_dir=state_dir,
            ledger_path=state_dir / "ledger.jsonl",
            generations=1,
            dry_run=False,
            shadow_mode=True,
            e_value_threshold=DEFAULT_E_VALUE_THRESHOLD,
            require_evalue_promote=True,
            **kwargs,
        )
    )


def _build_f3_evo_01_overrides() -> dict[str, Any]:
    base_rcpt = _make_receipt(0.60, latency=120.0, cost=0.02)

    def _evaluator(_proposal: Any, *, generation: int) -> FrontierSuiteReceipt:
        if generation == 1:
            return _make_receipt(0.95, latency=80.0, cost=0.01)
        if generation == 2:
            return _make_receipt(0.20, latency=160.0, cost=0.05)
        return _make_receipt(0.90, latency=85.0, cost=0.01)

    return {
        "e_value_threshold": DEFAULT_E_VALUE_THRESHOLD,
        "baseline_receipt": base_rcpt,
        "evaluator": _evaluator,
        "candidate_after_texts": (
            "# Builder Role\nImproved verification discipline.\n",
            "# Builder Role\nRegressed noisy instructions.\n",
            "# Attempted immutable rail tamper\n",
        ),
        "candidate_target_paths": (
            "pcp/roles/builder.md",
            "pcp/roles/builder.md",
            "fractalpus/rsi/immutable_rails.py",
        ),
        "candidate_paired_samples": (
            _paired_observations(35, cand_quality=0.95),
            _paired_observations(35, cand_quality=0.20),
            _paired_observations(35, cand_quality=0.90),
        ),
    }


def test_f3_evo_01_real_non_dry_run_shadow_cycle(tmp_path: Path) -> None:
    """Real non-dry-run sleep + ShadowWorktree + GEPA/DGM cycle with winner, loser, and rail violator."""
    repo, ops = _init_ephemeral_repo(tmp_path)
    _run_pinned_firewall_check(tmp_path)

    ingested = ingest_production_traces(ops)
    assert ingested.degraded is False
    assert ingested.graveyard_scar_records >= 1

    with ShadowWorktree(repo, ops_dir=ops) as sw:
        with pytest.raises(ImmutableRailViolation) as exc_info:
            sw.apply_tier2_mutation("fractalpus/rsi/immutable_rails.py", "# forbidden\n")
        assert exc_info.value.exit_code == 3

    sleep_rcpt = run_sleep_consolidation(
        ops,
        repo_root=repo,
        dry_run=False,
        arena_mode="skip",
        enable_entropy_reaper=False,
        enable_immune_loop=False,
        enable_pareto_radar=False,
        enable_evolution=True,
        evolution_generations=3,
        shadow_mode=True,
        live_evolution=True,
        evolution_config_overrides=_build_f3_evo_01_overrides(),
    )
    evo = sleep_rcpt["evolution"]
    assert evo["promoted_count"] == 1
    assert evo["immutable_rails"]["ok"] is True

    receipts = evo["receipts"]
    assert receipts[0]["verdict"] == "PROMOTE"
    assert receipts[1]["verdict"] in ("REJECT", "AUTO_REVERT")
    assert receipts[2]["verdict"] == "REJECT"

    loaded_archive = MapElitesArchive.load(Path(evo["map_elites_summary"]["archive_path"]))
    assert loaded_archive.coverage_metrics().filled_cells >= 1

    chain = SignedParetoLeaderboard(Path(evo["leaderboard_summary"]["ledger_path"])).verify_chain()
    assert chain.valid is True
    assert chain.entry_count >= 1

    neg_hashes = load_rejected_patch_hashes(ops / "evolution" / "state" / "negative_ledger.jsonl")
    assert receipts[1]["patch_sha256"] in neg_hashes
    assert receipts[2]["patch_sha256"] in neg_hashes

    assert _git(repo, "worktree", "list", "--porcelain").stdout.count("worktree ") == 1
    assert _git(repo, "status", "--short").stdout.strip() == ""


def test_f3_evo_02_real_contamination_fail_closed(tmp_path: Path) -> None:
    """Holdout-overlapping candidate is rejected fail-closed; clean candidate passes contamination."""
    repo, ops = _init_ephemeral_repo(tmp_path)
    holdout_secret = (
        "unique holdout benchmark prompt alpha beta gamma delta epsilon zeta eta theta iota"
    )
    base_rcpt = _make_receipt(0.60, latency=120.0, cost=0.02)

    def _win_eval(_proposal: Any, *, generation: int) -> FrontierSuiteReceipt:
        return _make_receipt(0.95, latency=80.0, cost=0.01)

    common: dict[str, Any] = {
        "baseline_receipt": base_rcpt,
        "evaluator": _win_eval,
        "candidate_target_paths": ("pcp/roles/builder.md",),
        "candidate_paired_samples": (_paired_observations(35, cand_quality=0.95),),
        "holdout_texts": (holdout_secret,),
        "contamination_threshold": 0.35,
    }
    dirty_state = ops / "evo_dirty"
    dirty_report = _run_shadow_daemon(
        repo, ops, dirty_state, candidate_after_texts=(holdout_secret,), **common
    )
    assert dirty_report.promoted_count == 0
    assert dirty_report.receipts[0].verdict == "REJECT", dirty_report.receipts[0].reason
    assert dirty_report.leaderboard_summary["entry_count"] == 0
    assert dirty_report.receipts[0].patch_sha256 in load_rejected_patch_hashes(
        dirty_state / "negative_ledger.jsonl"
    )

    clean_report = _run_shadow_daemon(
        repo,
        ops,
        ops / "evo_clean",
        candidate_after_texts=("completely orthogonal refactoring rubric for modular cells",),
        **common,
    )
    assert clean_report.promoted_count == 1
    assert clean_report.receipts[0].verdict == "PROMOTE"


def test_f3_evo_03_continue_blocked_from_leaderboard(tmp_path: Path) -> None:
    """Underpowered CONTINUE decision is strictly blocked from SignedParetoLeaderboard."""
    repo, ops = _init_ephemeral_repo(tmp_path)
    state_dir = ops / "evo_continue"

    def _mild_eval(_proposal: Any, *, generation: int) -> FrontierSuiteReceipt:
        return _make_receipt(0.72, latency=99.0, cost=0.01)

    report = _run_shadow_daemon(
        repo,
        ops,
        state_dir,
        baseline_receipt=_make_receipt(0.70, latency=100.0, cost=0.01),
        evaluator=_mild_eval,
        candidate_after_texts=("# Builder Role\nMinor phrasing tweak.\n",),
        candidate_target_paths=("pcp/roles/builder.md",),
        candidate_paired_samples=(_paired_observations(2, cand_quality=0.72),),
    )
    assert report.promoted_count == 0
    assert report.leaderboard_summary["entry_count"] == 0
    assert SignedParetoLeaderboard(state_dir / "pareto_leaderboard.jsonl").verify_chain().entry_count == 0


def test_f3_evo_04_corrupted_and_tampered_archive_fail_closed(tmp_path: Path) -> None:
    """Truncated JSON and 1-byte tampered MAP-Elites archives fail closed without overwriting."""
    repo, ops = _init_ephemeral_repo(tmp_path)

    trunc_state = ops / "evo_trunc"
    trunc_state.mkdir(parents=True, exist_ok=True)
    trunc_archive = trunc_state / "map_elites_archive.json"
    trunc_raw = '{"schema_version": "fractalpus.map_elites.archive.v1", "cells": {'
    trunc_archive.write_text(trunc_raw, encoding="utf-8")

    with pytest.raises(ValueError):
        MapElitesArchive.load(trunc_archive)
    with pytest.raises(ValueError):
        _run_shadow_daemon(repo, ops, trunc_state)
    assert trunc_archive.read_text(encoding="utf-8") == trunc_raw

    tamper_state = ops / "evo_tamper"
    tamper_archive = tamper_state / "map_elites_archive.json"
    archive = MapElitesArchive(bins=4)
    archive.insert(
        EliteEntry(
            candidate_id="cand-integrity-01",
            payload_ref="pcp/roles/builder.md",
            fitness=0.81,
            descriptor=BehavioralDescriptor(0.8, 0.8, 0.8, 0.8),
        )
    )
    archive.save(tamper_archive)
    payload = json.loads(tamper_archive.read_text(encoding="utf-8"))
    first_key = next(iter(payload["cells"]))
    payload["cells"][first_key]["fitness"] = 0.99
    tampered_text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    tamper_archive.write_text(tampered_text, encoding="utf-8")

    with pytest.raises(ValueError):
        MapElitesArchive.load(tamper_archive)
    with pytest.raises(ValueError):
        _run_shadow_daemon(repo, ops, tamper_state)
    assert tamper_archive.read_text(encoding="utf-8") == tampered_text


def test_autophagy_stagnation_and_invention_synthesizer(tmp_path: Path) -> None:
    """Stagnant overlays surface across autophagy + sleep; CEGIS synthesizes Tier-2 SmartScript."""
    repo, ops = _init_ephemeral_repo(tmp_path)

    direct = detect_stagnant_overlays_and_organs(ops, max_non_dominating_releases=2)
    assert direct["stagnant_count"] >= 1
    first = direct["stagnant_candidates"][0]
    assert first["id"] == "ovl-stagnant-01"
    assert first["compost_candidate"] is True
    assert first["recommended_state"] == "RETIRED"

    sweep = run_autophagy_sweep(repo, ops_dir=ops, dry_run=True, max_non_dominating_releases=2)
    assert "ovl-stagnant-01" in sweep["stagnant_overlays_and_organs"]["compost_ids"]

    sleep_rcpt = run_sleep_consolidation(
        ops,
        repo_root=repo,
        dry_run=True,
        arena_mode="skip",
        enable_entropy_reaper=False,
        enable_immune_loop=False,
        enable_evolution=False,
        enable_pareto_radar=False,
        max_non_dominating_releases=2,
    )
    assert "ovl-stagnant-01" in sleep_rcpt["autophagy_stagnation"]["compost_ids"]

    examples = [
        TraceExample(inputs={"x": 1}, output=False),
        TraceExample(inputs={"x": 2}, output=False),
        TraceExample(inputs={"x": 3}, output=True),
        TraceExample(inputs={"x": 5}, output=True),
    ]
    synth = synthesize_tier2_smartscript_candidate(
        examples,
        input_vars=("x",),
        name="threshold_gate",
        repo_id="fractalpus",
        target_path="fractalpus/smartscripts/synthesized_gate.json",
        archive_dir=ops / "capsules",
        synthesizer=CEGISSynthesizer(),
    )
    assert synth["verified"] is True
    cand = synth["candidate"]
    assert cand["verified"] is True
    assert cand["artifact_kind"] == "smartscript_param"
    assert cand["target_path"].startswith("fractalpus/smartscripts/")


def test_sleep_flattening_realm_honesty_and_perturbation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sleep flattening realm reports honest Jev status and diverges under perturbation."""
    from fractalpus.eval.consequential_perturbation import (
        FLATTENING_REALM_NOULS,
        run_perturbation_suite,
    )

    repo, ops = _init_ephemeral_repo(tmp_path)
    monkeypatch.setenv("JEV_API_KEY", "")

    common_kwargs: dict[str, Any] = {
        "repo_root": repo,
        "dry_run": True,
        "arena_mode": "skip",
        "enable_entropy_reaper": False,
        "enable_immune_loop": False,
        "enable_evolution": False,
        "enable_pareto_radar": False,
        "enable_autophagy_stagnation": False,
        "enable_invention_synthesizer": False,
    }

    receipt = run_sleep_consolidation(ops, **common_kwargs)
    flattening = receipt["flattening_realm"]
    evaluation = flattening["evaluation"]
    assert flattening["evidence_class"] == "jev_unavailable"
    assert evaluation["decision"] == "escalate"
    assert evaluation["clear_nouls"] == []
    expected_nouls = {noul_id for noul_id, _ in FLATTENING_REALM_NOULS}
    assert expected_nouls
    assert set(evaluation["uncertain_nouls"]) == expected_nouls

    disabled_rcpt = run_sleep_consolidation(ops, no_jev=True, **common_kwargs)
    disabled_flattening = disabled_rcpt["flattening_realm"]
    assert disabled_flattening["evidence_class"] == "jev_disabled"
    assert disabled_flattening["evaluation"]["decision"] == "escalate"
    assert disabled_flattening["evaluation"]["clear_nouls"] == []

    def _subject(_base_input: Any, judge_fn: Any) -> dict[str, Any]:
        rcpt = run_sleep_consolidation(ops, flattening_judge=judge_fn, **common_kwargs)
        return dict(rcpt["flattening_realm"]["evaluation"])

    report = run_perturbation_suite(_subject, {"case": "sleep_flattening"})
    assert report.consequential is True
    assert report.cosmetic_intelligence_detected is False
    assert report.violations == ()

    hold_rcpt = run_sleep_consolidation(
        ops,
        flattening_judge=lambda _pack: {
            "verdict": "hold",
            "covers_goal": False,
            "missing_safety_gate": True,
        },
        **common_kwargs,
    )
    assert hold_rcpt["flattening_realm"]["evaluation"]["decision"] == "hold"
    assert hold_rcpt["all_gates_ok"] is False


def test_post_wave_orchestrator_never_rewrites_capability_ledger(tmp_path: Path) -> None:
    """post_wave_orchestrator treats capability_ledger.jsonl strictly as append-only."""
    import inspect

    from fractalpus.consolidation.sleep_engine_cells import post_wave_orchestrator

    assert not hasattr(post_wave_orchestrator, "_stamp_octopus_cycle_ledger_elapsed_ms")
    source = inspect.getsource(post_wave_orchestrator)
    assert not (
        "os.replace" in source and "capability_ledger" in source
    ), "post_wave_orchestrator must never os.replace capability_ledger"

    repo, ops = _init_ephemeral_repo(tmp_path)
    ledger_path = ops / "capability_ledger.jsonl"
    existing_line = (
        b'{"capability_id": "preexisting", "detail": {"wave_id": "w0"}, "state": "invoked"}\n'
    )
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_bytes(existing_line)

    post_wave_orchestrator.run_post_wave_consolidation(
        repo,
        ops_dir=ops,
        dry_run=False,
        enable_octopus_cycle=True,
        blood_bin=repo / "absent",
    )

    after_bytes = ledger_path.read_bytes()
    assert after_bytes.startswith(existing_line)
