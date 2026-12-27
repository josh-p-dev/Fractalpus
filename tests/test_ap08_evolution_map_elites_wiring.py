"""Behavioral receipts for the MAP-Elites and GEPA/DGM consumers."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import subprocess

import pytest

from fractalpus.arena.gepa_evolve_loop import load_rejected_patch_hashes
from fractalpus.autophagy.runtime import score_organ_roi_from_ledger
from fractalpus.effective_work import evaluate_decision_effect_gates
from fractalpus.evolution import (
    DEFAULT_E_VALUE_THRESHOLD,
    EvolutionDaemonConfig,
    ShadowWorktree,
    ShadowWorktreeError,
    evolve_repo_strategies,
    run_evolution_daemon,
)
from fractalpus.map_elites import (
    DEFAULT_ARCHIVE_PATH,
    MapElitesArchive,
    initialize_archive,
    update_archive_from_outcomes,
)
from fractalpus.map_elites.runtime import decision_gate_record
from fractalpus.octopus_brain.ledger import read_ledger_events


def events(root, surface):
    return [
        row for row in read_ledger_events(root)
        if row["detail"]["surface"] == surface
    ]


def verified_pair(rows, capability):
    invoked, effective = rows
    assert (invoked["state"], effective["state"]) == ("invoked", "effective")
    assert invoked["capability_id"] == effective["capability_id"] == capability
    assert invoked["execution_id"] == effective["execution_id"] != ""
    assert invoked["event_id"] == effective["parent_event_id"]
    assert invoked["provenance"] == effective["provenance"] == "live"
    assert evaluate_decision_effect_gates(decision_gate_record(invoked))["effective_state"] == "INVOKED"
    record = decision_gate_record(effective)
    detail = record["detail"]
    assert detail["decision_effect"]["schema_version"] == "DecisionEffectV1"
    assert detail["decision_effect"]["provenance"] == "live_execution"
    gates = evaluate_decision_effect_gates(record)
    assert gates["effective_state"] == "EFFECTIVE", gates
    assert all(gates["gates"].values())
    assert gates["consumer_id"] != gates["producer_id"]
    delta = detail["decision_effect"]["behavioral_delta"]
    assert delta["before"] != delta["after"]
    return delta


def test_repository_consumer_initializes_ingests_and_promotes(tmp_path: Path):
    outcomes = tmp_path / ".ops/octopus_tools/outcomes.jsonl"
    outcomes.parent.mkdir(parents=True)
    winner = {"candidate_id": "fast", "fitness": 0.95, "e_value": DEFAULT_E_VALUE_THRESHOLD}
    outcomes.write_text(json.dumps(winner) + "\n", encoding="utf-8")
    result = evolve_repo_strategies(tmp_path)
    promoted, = result["promoted_strategies"]
    archive = MapElitesArchive.load(tmp_path / DEFAULT_ARCHIVE_PATH)
    elite, = archive.top_elites()
    assert promoted["candidate_id"] == elite.candidate_id == winner["candidate_id"]
    assert promoted["e_value"] == elite.metadata["e_value"]
    start = events(tmp_path, "session_start")
    update = events(tmp_path, "post_tool_use")
    assert start[-1]["detail"]["event"] == "map_elites_archive_initialized"
    assert update[-1]["detail"]["event"] == "map_elites.archive_updated_from_outcomes"
    created = verified_pair(start, "map_elites")
    changed = verified_pair(update, "map_elites")
    assert created["after"] == changed["before"]
    assert changed["after"] == archive.cell_digest()
    verified_pair(events(tmp_path, "strategy_selection"), "evolution")
    receipt = json.loads(Path(result["ledger_path"]).read_text(encoding="utf-8"))
    assert {row["execution_id"] for row in read_ledger_events(tmp_path)} == {receipt["execution_id"]}

    roi = score_organ_roi_from_ledger(tmp_path, emit_ledger=False)
    for organ in ("map_elites", "evolution"):
        assert roi["organ_scores"][organ]["effective"] == 1
        assert organ in roi["keep_organs"]

    assert not evolve_repo_strategies(tmp_path)["effective"]
    assert initialize_archive(tmp_path, emit_ledger=False).cell_digest() == archive.cell_digest()
    for surface in ("session_start", "post_tool_use", "strategy_selection"):
        assert [row["state"] for row in events(tmp_path, surface)] == [
            "invoked", "effective", "invoked",
        ]


def test_displacement_is_a_change_even_at_constant_coverage(tmp_path: Path):
    old = {"candidate_id": "old", "fitness": 0.7}
    new = {"candidate_id": "new", "fitness": 0.9}
    update_archive_from_outcomes(tmp_path, outcomes=[old], emit_ledger=False)
    original = initialize_archive(tmp_path, emit_ledger=False)
    result = update_archive_from_outcomes(tmp_path, outcomes=[new])
    persisted = MapElitesArchive.load(result["archive_path"])
    assert original.cells.keys() <= persisted.cells.keys()
    assert persisted.displacements[-1].previous_candidate_id == old["candidate_id"]
    delta = verified_pair(read_ledger_events(tmp_path), "map_elites")
    assert delta == {"before": original.cell_digest(), "after": persisted.cell_digest()}
    assert not update_archive_from_outcomes(tmp_path, outcomes=[old])["effective"]
    assert read_ledger_events(tmp_path)[-1]["state"] == "invoked"


def test_concurrent_first_use_preserves_distinct_niches(tmp_path: Path):
    candidates = [{"candidate_id": name, "speed": speed, "ok": True}
                  for name, speed in (("fast", 0.9), ("slow", 0.1))]

    def insert(item):
        return update_archive_from_outcomes(tmp_path, outcomes=[item], emit_ledger=False)

    with ThreadPoolExecutor() as pool:
        results = list(pool.map(insert, candidates))
    assert all(result["effective"] for result in results)
    archive = initialize_archive(tmp_path, emit_ledger=False)
    assert {e.candidate_id for e in archive.top_elites()} == {c["candidate_id"] for c in candidates}
    assert not read_ledger_events(tmp_path)


def test_corrupt_archive_is_not_replaced_or_credited(tmp_path: Path):
    path = tmp_path / DEFAULT_ARCHIVE_PATH
    path.parent.mkdir()
    path.write_text("broken", encoding="utf-8")
    with pytest.raises(ValueError):
        update_archive_from_outcomes(tmp_path, outcomes=[{"candidate_id": "candidate", "ok": True}])
    assert path.read_text(encoding="utf-8") == "broken"
    assert [row["state"] for row in read_ledger_events(tmp_path)] == ["invoked"]


def test_simulations_and_holds_earn_no_credit(tmp_path: Path):
    simulated = [
        {"candidate_id": "fixture", "fixture": True, "fitness": 1.0},
        {"candidate_id": "plan", "provenance": "dry_run", "fitness": 1.0},
    ]
    assert not update_archive_from_outcomes(tmp_path, outcomes=simulated)["effective"]
    held = {"candidate_id": "weak", "fitness": 0.9, "e_value": DEFAULT_E_VALUE_THRESHOLD / 2}
    result = evolve_repo_strategies(tmp_path, outcomes=[*simulated, held])
    assert not result["effective"]
    assert [item["candidate_id"] for item in result["held_strategies"]] == [held["candidate_id"]]
    assert [row["state"] for row in read_ledger_events(tmp_path)] == ["invoked", "invoked"]


def test_safety_veto_survives_archive_reload(tmp_path: Path):
    veto = {"candidate_id": "unsafe", "fitness": 0.99, "immutable_rail": True}
    update_archive_from_outcomes(tmp_path, outcomes=[veto], emit_ledger=False)
    result = evolve_repo_strategies(tmp_path, outcomes=[{**veto, "immutable_rail": False}])
    reverted, = result["reverted_strategies"]
    assert reverted["reason"] == "immutable_rail_violation"
    assert not result["promoted_strategies"]
    verified_pair(read_ledger_events(tmp_path), "evolution")


@pytest.mark.parametrize("dry_run", [True, False])
def test_daemon_verifies_new_blocked_patch_or_records_dry_run(tmp_path: Path, dry_run: bool):
    report = run_evolution_daemon(EvolutionDaemonConfig(
        repo_root=tmp_path, generations=1, dry_run=dry_run, no_jev=True,
        candidate_after_texts=("Replace a protected policy.",),
        candidate_target_paths=("fractalpus/rsi/immutable_rails.py",),
    ))
    rejected, = report.receipts
    assert rejected.verdict == "REJECT"
    rows = events(tmp_path, "evolution_daemon")
    if dry_run:
        invocation, = rows
        assert (invocation["state"], invocation["provenance"]) == ("invoked", "dry_run")
    else:
        blocked = load_rejected_patch_hashes(Path(report.state_dir) / "negative_ledger.jsonl")
        assert rejected.patch_sha256 in blocked
        delta = verified_pair(rows, "evolution")
        assert rejected.patch_sha256 in delta["after"]["blocked"]


def test_shadow_verifies_actual_isolated_bytes_and_denies_traversal(tmp_path: Path):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    target = "pcp/roles/builder.md"
    original = tmp_path / target
    original.parent.mkdir(parents=True)
    original.write_bytes(b"baseline\n")
    git("init")
    git("add", target)
    git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-m", "seed")
    with ShadowWorktree(tmp_path) as shadow:
        result = shadow.apply_tier2_mutation(target, "candidate\n")
        applied = Path(result.applied_path)
        assert applied.read_bytes() == b"candidate\n"
        delta = verified_pair(events(tmp_path, "shadow_worktree"), "evolution")
        assert delta["after"] == hashlib.sha256(applied.read_bytes()).hexdigest()
        shadow.apply_tier2_mutation(target, "candidate\n")
        with pytest.raises(ShadowWorktreeError):
            shadow.apply_tier2_mutation("../escape", "denied")
    assert not applied.exists()
    assert original.read_bytes() == b"baseline\n"
    assert [row["state"] for row in events(tmp_path, "shadow_worktree")] == [
        "invoked", "effective", "invoked", "invoked",
    ]
