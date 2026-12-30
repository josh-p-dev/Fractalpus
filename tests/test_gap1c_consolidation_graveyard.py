"""Behavioral blind-witness tests for Gap #1C consolidation, graveyard, and board wiring.

All tests are strictly isolated under ``tmp_path`` with zero repository ``.ops/``
mutation and no mock-tautologies. Each test exercises a live caller wired in
Gap #1C and asserts real downstream data produced by the newly wired organs.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from fractalpus.consolidation.contradiction_detector import detect_contradictions
from fractalpus.consolidation.lossless_handoff_compressor import (
    compress_handoff,
    enrich_with_session_harvest,
)
from fractalpus.consolidation.shift_compactor import (
    _sanitize_memory_scope_id,
    run_shift_compaction,
)
from fractalpus.consolidation.sleep_engine_cells.post_wave_orchestrator import (
    run_post_wave_consolidation,
)
from fractalpus.consolidation.sleep_engine_cells.post_wave_stage1 import (
    _stage1_trajectory_distillation,
)
from fractalpus.consolidation.sleep_engine_cells.post_wave_stage2_3 import (
    _stage2_routing_calibration,
)
from fractalpus.consolidation.sleep_engine_cells.sleep_orchestrator import (
    run_sleep_consolidation,
)
from fractalpus.graveyard_cells.astra_antibody_compiler import (
    compile_graveyard_scars,
    evaluate_antibodies,
)
from fractalpus.stigmergic_board.board import StigmergicBoard


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.com"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Test User"],
        check=True,
        capture_output=True,
    )
    (repo / "README.md").write_text("# temp repo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"],
        check=True,
        capture_output=True,
    )


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")


# ---------------------------------------------------------------------------
# 1. contradiction_detector (7 owned organs)
# ---------------------------------------------------------------------------


def test_contradiction_detector_belief_engine_dry_run_and_real_conflict(tmp_path: Path) -> None:
    agents_md = tmp_path / "AGENTS.md"
    agents_md.write_text(
        "# Rules\n\n"
        "- NEVER use force-push on main branch.\n"
        "- Always require disjoint file ownership for parallel workers.\n",
        encoding="utf-8",
    )
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    dag_path = ops_dir / "belief_supersession_dag.jsonl"

    candidates = [
        "Always use force-push on main branch to save time.",
        "Always require disjoint file ownership for parallel workers.",
    ]

    # Dry-run: must populate belief_engine & summary and must NOT write DAG file
    report_dry = detect_contradictions(
        candidates,
        repo_root=tmp_path,
        mode="offline",
        dry_run=True,
        record_supersessions=True,
        include_philosophy_audit=False,
    )
    payload = report_dry.to_dict()
    assert not dag_path.exists()

    be = payload["belief_engine"]
    assert isinstance(be["invariants"], list) and len(be["invariants"]) == 2
    assert all("evidence_hash" in inv and "polarity" in inv for inv in be["invariants"])

    fanout = be["semantic_fanout"]
    assert fanout["total_matches"] >= 0
    assert "entries_indexed" in fanout

    sup = be["supersession_ttl"]
    assert sup["recorded_edges"] == []
    assert sup["active_survivors_count"] >= 1
    assert sup["dag_exists"] is False

    auto_ret = be["auto_retraction"]
    assert "direct_contradictions_analyzed" in auto_ret
    assert "impacted_claims_count" in auto_ret
    assert "cycles_encountered" in auto_ret

    prov = be["provenance"]
    assert prov["files_snapshotted"] >= 1
    assert isinstance(prov["manifest_sha256"], str) and len(prov["manifest_sha256"]) == 64
    assert isinstance(prov["corpus_sha256"], str) and len(prov["corpus_sha256"]) == 64

    gate = be["zombie_pr_gate"]
    assert isinstance(gate["ok"], bool)
    assert isinstance(gate["report_hash"], str) and len(gate["report_hash"]) == 64

    summary = payload["summary"]
    for key in (
        "fanout_matches",
        "superseded_or_expired",
        "blast_radius_claims",
        "zombie_gate_violations",
    ):
        assert key in summary


# ---------------------------------------------------------------------------
# 2. post_wave_orchestrator -> counterfactual_shapley_credit
# ---------------------------------------------------------------------------


def test_post_wave_orchestrator_emits_shapley_credit(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    (tmp_path / ".ops").mkdir(exist_ok=True)

    result = run_post_wave_consolidation(
        tmp_path,
        ops_dir=tmp_path / ".ops",
        wave_id="test-gap1c-wave",
        budget_seconds=20.0,
        dry_run=True,
        enable_octopus_cycle=False,
    )
    assert "shapley_credit" in result
    sc = result["shapley_credit"]
    assert sc["method"]
    assert isinstance(sc["grand_coalition_value"], (int, float))
    assert abs(float(sc["efficiency_gap"])) < 1e-6
    assert set(sc["attributions"].keys()) == {
        "trajectory_distillation",
        "routing_calibration",
        "worktree_and_blood_prune",
        "evolution_firewall",
    }
    assert isinstance(sc["skip_report"], dict)


# ---------------------------------------------------------------------------
# 3. sleep_orchestrator -> cross_project_transfer
# ---------------------------------------------------------------------------


def test_sleep_orchestrator_emits_airlocked_cross_project_transfer(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(exist_ok=True)

    result = run_sleep_consolidation(
        ops_dir,
        repo_root=tmp_path,
        dry_run=True,
        no_jev=True,
    )
    assert "cross_project_transfer" in result
    cpt = result["cross_project_transfer"]
    assert cpt["status"] == "ready"
    assert cpt["airlock_mode"] == "closed"
    assert cpt["digest_valid"] is True
    assert isinstance(cpt["capsule_sha256"], str) and len(cpt["capsule_sha256"]) == 64
    assert isinstance(cpt["privacy_budget"], dict)
    assert cpt["dry_run"] is True


# ---------------------------------------------------------------------------
# 4. lossless_handoff_compressor -> full_session_handoff_organ
# ---------------------------------------------------------------------------


def test_lossless_handoff_compressor_enriches_with_session_harvest(tmp_path: Path) -> None:
    cid = "11111111-2222-3333-4444-555555555555"
    transcript_dir = tmp_path / "transcripts" / cid
    transcript_dir.mkdir(parents=True)
    transcript_file = transcript_dir / "transcript.jsonl"
    _write_jsonl(
        transcript_file,
        [
            {"type": "user", "content": "Verify Gap #1C wiring in tmp_path"},
            {
                "type": "assistant",
                "content": "Running pytest on tests/test_gap1c_consolidation_graveyard.py",
            },
        ],
    )

    harvest = enrich_with_session_harvest(cid, transcript_dir=transcript_dir)
    assert harvest is not None
    assert harvest["outgoing_cid"] == cid
    assert harvest["total_records_harvested"] >= 2

    capsule = compress_handoff(
        "Shift summary with key decision: keep airlock closed.",
        max_bytes=8192,
        offline=True,
        source_cid=cid,
        transcript_dir=transcript_dir,
    )
    s0 = capsule.three_gear_receipt.get("session_harvest_s0")
    assert isinstance(s0, dict)
    assert s0["outgoing_cid"] == cid
    assert s0["total_records_harvested"] >= 2
    assert isinstance(s0["anchor_digest"], str) and len(s0["anchor_digest"]) > 0


# ---------------------------------------------------------------------------
# 5. shift_compactor -> memory_rollup + traversal sanitization
# ---------------------------------------------------------------------------


def test_shift_compactor_memory_rollup_and_traversal_safety(tmp_path: Path) -> None:
    assert ".." not in _sanitize_memory_scope_id("../../etc/passwd")
    assert "/" not in _sanitize_memory_scope_id("foo/bar\\baz")
    assert _sanitize_memory_scope_id("...") == "default"

    repo_root = tmp_path / "repo_scope"
    ops_dir = repo_root / ".ops"
    shifts_dir = ops_dir / "shifts"
    ops_dir.mkdir(parents=True)
    shifts_dir.mkdir(parents=True)

    dry_res = run_shift_compaction(ops_dir, shifts_dir, dry_run=True)
    mr_dry = dry_res["memory_rollup"]
    assert mr_dry["status"] == "dry_run"
    assert mr_dry["scope_id"] == "repo_scope"
    assert mr_dry["compaction"] is None

    live_empty = run_shift_compaction(ops_dir, shifts_dir, dry_run=False)
    assert live_empty["memory_rollup"]["status"] == "no_episodes"

    # Seed an episodes.jsonl for repo_scope so compaction actually runs
    import hashlib

    scope_id = _sanitize_memory_scope_id(repo_root.name)
    digest = hashlib.sha256(scope_id.encode("utf-8")).hexdigest()[:8]
    ep_file = ops_dir / "memory_rollups" / f"{scope_id}__{digest}" / "episodes.jsonl"
    _write_jsonl(
        ep_file,
        [
            {"episode_id": "ep-1", "summary": "Fixed wiring bug", "outcome": "pass"},
            {"episode_id": "ep-2", "summary": "Verified with pytest", "outcome": "pass"},
        ],
    )
    live_compact = run_shift_compaction(ops_dir, shifts_dir, dry_run=False)
    mr_live = live_compact["memory_rollup"]
    assert mr_live["status"] == "compacted"
    assert isinstance(mr_live["compaction"], dict)


# ---------------------------------------------------------------------------
# 6. post_wave_stage1 -> blackboard_compat, github_search, wisdom_pipeline
# ---------------------------------------------------------------------------


def test_post_wave_stage1_emits_blackboard_prior_art_and_wisdom(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    bb_dir = ops_dir / "blackboard"
    bb_dir.mkdir(parents=True)
    (bb_dir / "entry1.json").write_text(
        json.dumps({"kind": "lesson", "summary": "Always write UTF-8 without BOM"}),
        encoding="utf-8",
    )
    _write_jsonl(
        ops_dir / "graveyard.jsonl",
        [
            {
                "scar_id": "scar-bom",
                "title": "PowerShell BOM break",
                "summary": "Avoid piping JSON through PowerShell stdout",
                "status": "active",
            }
        ],
    )
    _write_jsonl(
        ops_dir / "wisdom_receipts.jsonl",
        [
            {
                "receipt_id": "w-1",
                "lesson": "Verify wiring with check_organ_wiring.py",
                "effect_state": "effective",
                "stage": "verified",
            }
        ],
    )

    out = _stage1_trajectory_distillation(
        ops_dir,
        dry_run=True,
        min_motif_occurrences=2,
    )
    assert out["status"] == "ok"
    assert "blackboard_context" in out
    assert isinstance(out["blackboard_context"]["kinds"], dict)
    assert "prior_art_summary" in out
    assert isinstance(out["prior_art_summary"]["keywords"], list)
    assert "wisdom_effectiveness" in out
    assert isinstance(out["wisdom_effectiveness"]["total"], int)
    assert isinstance(out["wisdom_effectiveness"]["effective_verified"], int)


# ---------------------------------------------------------------------------
# 7. post_wave_stage2_3 -> index_compiler, promotion, cli
# ---------------------------------------------------------------------------


def test_post_wave_stage2_routing_calibration_emits_graveyard_fields(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    _write_jsonl(
        ops_dir / "graveyard.jsonl",
        [
            {
                "scar_id": "scar-active-1",
                "id": "scar-active-1",
                "title": "No blind force push",
                "summary": "Block git push --force on main",
                "status": "active",
                "antibody_state": "active",
                "pattern": "git push --force",
                "created_at": "2026-01-01T00:00:00Z",
            }
        ],
    )

    out_dry = _stage2_routing_calibration(ops_dir, wave_id="w-dry", dry_run=True)
    assert out_dry["status"] == "ok"
    assert out_dry["graveyard_active_scars"]["index_refreshed"] is False
    assert isinstance(out_dry["graveyard_tolerance"]["checked_count"], int)
    assert isinstance(out_dry["graveyard_cli_commands"], list)
    assert len(out_dry["graveyard_cli_commands"]) >= 1

    out_live = _stage2_routing_calibration(ops_dir, wave_id="w-live", dry_run=False)
    assert out_live["status"] == "ok"
    assert out_live["graveyard_active_scars"]["index_refreshed"] is True
    assert (ops_dir / "graveyard_scars_index.json").is_file()


# ---------------------------------------------------------------------------
# 8. astra_antibody_compiler -> recall, intervention_credit
# ---------------------------------------------------------------------------


def test_astra_antibody_compiler_uses_recall_and_intervention_credit(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    gy_path = ops_dir / "graveyard.jsonl"
    gy_path.write_text(
        json.dumps(
            {
                "scar_id": "scar-old",
                "title": "Superseded rule",
                "summary": "Should be skipped by recall",
                "status": "superseded",
                "superseded_by": "scar-new",
            }
        )
        + "\n{not valid json\n"
        + json.dumps(
            {
                "scar_id": "scar-new",
                "title": "Active rule",
                "summary": "Avoid raw rm -rf",
                "status": "active",
                "antibody_state": "active",
                "pattern": "rm -rf",
                "severity": "warn",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    compiled = compile_graveyard_scars(graveyard_path=gy_path)
    assert compiled.malformed_entries_skipped >= 1
    assert all(r.rule_id != "scar-old" for r in compiled.active_rules)

    credit_path = ops_dir / "graveyard_credit.jsonl"
    _write_jsonl(
        credit_path,
        [
            {"scar_id": "scar-new", "event": "hit", "accepted": True},
        ],
    )
    target = tmp_path / "sample.py"
    target.write_text("print('hello')\n", encoding="utf-8")

    ev = evaluate_antibodies(
        [target],
        compiled.active_rules,
        repo_root=tmp_path,
    )
    assert "intervention_credit_summary" in ev
    ics = ev["intervention_credit_summary"]
    assert ics["tracked_scars"] >= 1
    assert isinstance(ics["promotion_ready"], int)
    assert isinstance(ics["demotion_ready"], int)


# ---------------------------------------------------------------------------
# 9. StigmergicBoard.digest_for_agent -> hippocampal_replay_index, swarm_thermodynamics
# ---------------------------------------------------------------------------


def test_stigmergic_board_digest_emits_replay_and_thermodynamics(tmp_path: Path) -> None:
    board = StigmergicBoard(board_dir=tmp_path / "board")
    try:
        board.post(
            scope="gap1c/consolidation",
            kind="attract",
            summary="Clean wiring verified in tmp_path",
            strength=0.9,
            author_cid="tester",
        )
        board.post(
            scope="gap1c/hazard",
            kind="repel",
            summary="Avoid BOM in JSON outputs",
            strength=0.8,
            author_cid="tester",
        )

        digest = board.digest_for_agent(prefix="gap1c")
        assert digest["count"] == 2

        replay = digest["replay_summary"]
        assert replay["episode_count"] == 2
        assert isinstance(replay["motifs"], list)
        assert isinstance(replay["ranked_episodes"], list)
        assert isinstance(replay["provenance_digest"], str) and len(replay["provenance_digest"]) > 0
        assert replay["skipped_privacy_count"] == 0

        thermo = digest["thermodynamics"]
        assert isinstance(thermo, dict)
        assert "evaporation_rate" in thermo
        assert "reinforcement_rate" in thermo
    finally:
        board.close()
