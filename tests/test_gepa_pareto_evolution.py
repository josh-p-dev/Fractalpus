"""End-to-end tests for the W11.3 GEPA Reflective Pareto Archive Evolution Loop.

Covers:
1. 4D Pareto mathematics & persistent integrity-hashed archive.
2. Trace harvesting, deterministic reflection fallback, and fail-closed mutation firewall.
3. Closed-loop GEPA evolution & falsification battery.
4. Frontier wiring (patch tournament archive recording & wave planner integration).
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.arena.gepa_evolve_loop import (
    GepaEvolveConfig,
    load_rejected_patch_hashes,
    run_gepa_evolve_loop,
    run_live_falsification_battery,
)
from fractalpus.arena.pareto_archive import (
    ParetoArchive,
    ParetoArchiveNode,
    ParetoMetrics,
    compute_pareto_ranks,
    dominates_4d,
)
from fractalpus.frontier import (
    CandidateEvaluation,
    GateOutcome,
    PerfMetrics,
    TournamentReceiptV1,
    plan_pareto_evolution_wave,
    record_tournament_to_pareto_archive,
)
from fractalpus.frontier.patch_tournament import SCHEMA_VERSION as TOURNAMENT_SCHEMA_VERSION
from fractalpus.frontier.patch_tournament import (
    record_tournament_to_pareto_archive as pt_record_tournament_to_pareto_archive,
)
from fractalpus.frontier.wave_planner import (
    plan_pareto_evolution_wave as wp_plan_pareto_evolution_wave,
)
from fractalpus.rsi._io import sha256_bytes
import fractalpus.rsi.pareto_evolver as pareto_evolver
from fractalpus.rsi.pareto_evolver import (
    enforce_mutation_firewall,
    harvest_execution_traces,
    propose_reflective_mutation,
    reflect_with_jev,
)


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(r, sort_keys=True) for r in rows) + "\n"
    path.write_text(text, encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. 4D Pareto Mathematics & Archive
# ---------------------------------------------------------------------------


class TestParetoMathAndArchive:
    def test_dominates_4d_all_objectives_equal_and_incomparable(self) -> None:
        base = ParetoMetrics(
            holdout_pass_rate=0.80,
            median_latency_ms=100.0,
            est_cost_usd=0.010,
            anti_fossilization_score=0.70,
        )
        # Equal points must never dominate each other.
        assert dominates_4d(base, base) is False

        # Strict improvement on each single objective independently dominates.
        better_pass = ParetoMetrics(0.85, 100.0, 0.010, 0.70)
        better_lat = ParetoMetrics(0.80, 90.0, 0.010, 0.70)
        better_cost = ParetoMetrics(0.80, 100.0, 0.005, 0.70)
        better_anti = ParetoMetrics(0.80, 100.0, 0.010, 0.75)

        for better in (better_pass, better_lat, better_cost, better_anti):
            assert dominates_4d(better, base) is True
            assert dominates_4d(base, better) is False

        # Trade-off / non-comparable pairs must return False in both directions.
        fast_but_costly = ParetoMetrics(0.80, 50.0, 0.050, 0.70)
        slow_but_cheap = ParetoMetrics(0.80, 200.0, 0.001, 0.70)
        assert dominates_4d(fast_but_costly, slow_but_cheap) is False
        assert dominates_4d(slow_but_cheap, fast_but_costly) is False

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"holdout_pass_rate": math.nan},
            {"holdout_pass_rate": math.inf},
            {"holdout_pass_rate": -0.01},
            {"holdout_pass_rate": 1.01},
            {"holdout_pass_rate": True},
            {"median_latency_ms": math.nan},
            {"median_latency_ms": math.inf},
            {"median_latency_ms": -1.0},
            {"median_latency_ms": False},
            {"est_cost_usd": math.nan},
            {"est_cost_usd": -0.001},
            {"est_cost_usd": True},
            {"anti_fossilization_score": math.inf},
            {"anti_fossilization_score": 1.5},
            {"anti_fossilization_score": -0.1},
            {"anti_fossilization_score": False},
            {"char_budget_delta": True},
        ],
    )
    def test_pareto_metrics_rejects_invalid_values(self, kwargs: dict[str, object]) -> None:
        base_args: dict[str, object] = {
            "holdout_pass_rate": 0.5,
            "median_latency_ms": 10.0,
            "est_cost_usd": 0.01,
            "anti_fossilization_score": 0.5,
            "char_budget_delta": 0,
        }
        base_args.update(kwargs)
        with pytest.raises(ValueError):
            ParetoMetrics(**base_args)  # type: ignore[arg-type]

    def test_compute_pareto_ranks_multi_front(self) -> None:
        ts = "2026-01-01T00:00:00Z"
        r0_pass = ParetoArchiveNode(
            candidate_id="r0_pass",
            parent_id=None,
            artifact_kind="prompt_cell",
            target_path="a.md",
            patch_sha256="h0a",
            metrics=ParetoMetrics(0.95, 100.0, 0.010, 0.90),
            pareto_rank=0,
            status="archived_frontier",
            jev_call_id=None,
            timestamp_utc=ts,
        )
        r0_fast = ParetoArchiveNode(
            candidate_id="r0_fast",
            parent_id=None,
            artifact_kind="prompt_cell",
            target_path="b.md",
            patch_sha256="h0b",
            metrics=ParetoMetrics(0.85, 50.0, 0.005, 0.85),
            pareto_rank=0,
            status="archived_frontier",
            jev_call_id=None,
            timestamp_utc=ts,
        )
        r1_mid = ParetoArchiveNode(
            candidate_id="r1_mid",
            parent_id="r0_pass",
            artifact_kind="prompt_cell",
            target_path="c.md",
            patch_sha256="h1",
            metrics=ParetoMetrics(0.80, 120.0, 0.020, 0.80),
            pareto_rank=0,
            status="archived_frontier",
            jev_call_id=None,
            timestamp_utc=ts,
        )
        r2_low = ParetoArchiveNode(
            candidate_id="r2_low",
            parent_id="r1_mid",
            artifact_kind="prompt_cell",
            target_path="d.md",
            patch_sha256="h2",
            metrics=ParetoMetrics(0.60, 200.0, 0.050, 0.50),
            pareto_rank=0,
            status="archived_frontier",
            jev_call_id=None,
            timestamp_utc=ts,
        )
        ranks = compute_pareto_ranks([r0_pass, r0_fast, r1_mid, r2_low])
        assert ranks["r0_pass"] == 0
        assert ranks["r0_fast"] == 0
        assert ranks["r1_mid"] == 1
        assert ranks["r2_low"] == 2

    def test_archive_unbounded_default_persistence_frontier_lineage_and_integrity(
        self, tmp_path: Path
    ) -> None:
        archive = ParetoArchive(tmp_path)
        assert archive.max_archive_size is None

        archive.add_node(
            candidate_id="root",
            parent_id=None,
            artifact_kind="prompt_cell",
            target_path="pcp/roles/builder.md",
            patch_sha256="sha-root",
            metrics=ParetoMetrics(0.80, 120.0, 0.010, 0.75),
            status="promoted",
            timestamp_utc="2026-01-01T00:00:00Z",
        )
        archive.add_node(
            candidate_id="child_prompt",
            parent_id="root",
            artifact_kind="prompt_cell",
            target_path="pcp/roles/builder.md",
            patch_sha256="sha-child",
            metrics=ParetoMetrics(0.92, 90.0, 0.008, 0.88),
            status="archived_frontier",
            timestamp_utc="2026-01-02T00:00:00Z",
        )
        archive.add_node(
            candidate_id="overlay_fast",
            parent_id="child_prompt",
            artifact_kind="pcp_overlay",
            target_path="pcp/overlay.md",
            patch_sha256="sha-overlay",
            metrics=ParetoMetrics(0.86, 40.0, 0.002, 0.82),
            status="archived_frontier",
            timestamp_utc="2026-01-03T00:00:00Z",
        )

        # Reopen fresh instance from disk to prove persistence.
        reopened = ParetoArchive(tmp_path)
        ok, errors = reopened.verify_archive_integrity()
        assert ok is True
        assert not errors

        all_frontier_ids = {n.candidate_id for n in reopened.frontier()}
        assert "child_prompt" in all_frontier_ids
        assert "overlay_fast" in all_frontier_ids
        assert "root" not in all_frontier_ids

        prompt_frontier_ids = {n.candidate_id for n in reopened.frontier(artifact_kind="prompt_cell")}
        assert "child_prompt" in prompt_frontier_ids
        assert "overlay_fast" not in prompt_frontier_ids

        overlay_frontier_ids = {n.candidate_id for n in reopened.frontier(artifact_kind="pcp_overlay")}
        assert "overlay_fast" in overlay_frontier_ids
        assert "child_prompt" not in overlay_frontier_ids

        chain_ids = [n.candidate_id for n in reopened.lineage_chain("overlay_fast")]
        assert chain_ids == ["root", "child_prompt", "overlay_fast"]

        # Tamper with stored JSONL and verify integrity check catches hash mismatch.
        raw_lines = reopened.archive_path.read_text(encoding="utf-8").splitlines()
        tampered = json.loads(raw_lines[0])
        tampered["rationale"] = "TAMPERED_VALUE"
        raw_lines[0] = json.dumps(tampered, sort_keys=True)
        reopened.archive_path.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")

        tampered_ok, tampered_errors = reopened.verify_archive_integrity()
        assert tampered_ok is False
        assert any("node_sha256 mismatch" in err for err in tampered_errors)

    def test_sample_stepping_stone_parent_diversity(self, tmp_path: Path) -> None:
        archive = ParetoArchive(tmp_path)
        specs = [
            ("n_acc", ParetoMetrics(0.96, 150.0, 0.020, 0.70)),
            ("n_lat", ParetoMetrics(0.82, 30.0, 0.015, 0.72)),
            ("n_cost", ParetoMetrics(0.80, 110.0, 0.001, 0.75)),
            ("n_anti", ParetoMetrics(0.84, 120.0, 0.012, 0.98)),
        ]
        for idx, (cid, metrics) in enumerate(specs):
            archive.add_node(
                candidate_id=cid,
                artifact_kind="prompt_cell",
                target_path=f"pcp/roles/{cid}.md",
                patch_sha256=f"sha-{idx}",
                metrics=metrics,
                status="archived_frontier",
                timestamp_utc=f"2026-01-0{idx + 1}T00:00:00Z",
            )

        sampled_ids = {
            parent.candidate_id
            for seed in range(60)
            if (parent := archive.sample_stepping_stone_parent(seed=seed)) is not None
        }
        assert len(sampled_ids) > 1

    def test_prune_stale_dominated_preserves_frontier_and_promoted(self, tmp_path: Path) -> None:
        archive = ParetoArchive(tmp_path)
        archive.add_node(
            candidate_id="frontier_old",
            artifact_kind="prompt_cell",
            target_path="a.md",
            patch_sha256="sha-f",
            metrics=ParetoMetrics(0.95, 50.0, 0.005, 0.95),
            status="archived_frontier",
            timestamp_utc="2025-01-01T00:00:00Z",
        )
        archive.add_node(
            candidate_id="promoted_stale_dominated",
            artifact_kind="prompt_cell",
            target_path="b.md",
            patch_sha256="sha-p",
            metrics=ParetoMetrics(0.50, 500.0, 0.100, 0.40),
            status="promoted",
            timestamp_utc="2025-01-01T00:00:00Z",
        )
        archive.add_node(
            candidate_id="stale_dominated",
            artifact_kind="prompt_cell",
            target_path="c.md",
            patch_sha256="sha-d",
            metrics=ParetoMetrics(0.40, 600.0, 0.200, 0.30),
            status="archived_frontier",
            timestamp_utc="2025-01-01T00:00:00Z",
        )
        archive.add_node(
            candidate_id="fresh_dominated",
            artifact_kind="prompt_cell",
            target_path="d.md",
            patch_sha256="sha-n",
            metrics=ParetoMetrics(0.45, 550.0, 0.150, 0.35),
            status="archived_frontier",
            timestamp_utc="2026-06-01T00:00:00Z",
        )

        pruned = archive.prune_stale_dominated(
            dominated_ttl_seconds=86400.0,
            now_utc="2026-06-01T00:10:00Z",
        )
        assert "stale_dominated" in pruned
        assert "frontier_old" not in pruned
        assert "promoted_stale_dominated" not in pruned
        assert "fresh_dominated" not in pruned

        remaining_ids = {n.candidate_id for n in archive.nodes()}
        assert "stale_dominated" not in remaining_ids
        assert {"frontier_old", "promoted_stale_dominated", "fresh_dominated"} <= remaining_ids


# ---------------------------------------------------------------------------
# 2. Trace-Reflective Mutation Engine
# ---------------------------------------------------------------------------


class TestParetoEvolver:
    def test_harvest_execution_traces_reads_real_jsonl_and_diagnostics(
        self, tmp_path: Path
    ) -> None:
        ops_dir = tmp_path / ".ops"
        _write_jsonl(ops_dir / "cognitive_traces.jsonl", [{"step": 1, "event": "plan"}])
        _write_jsonl(ops_dir / "role_outcomes.jsonl", [{"role": "builder", "ok": True}])
        _write_jsonl(ops_dir / "graveyard.jsonl", [{"patch": "dead-end", "reason": "regress"}])

        bundle = harvest_execution_traces(
            tmp_path,
            failed_holdout_diagnostics=[{"axis": 1, "note": "timeout"}],
        )
        assert bundle.cognitive_traces
        assert bundle.role_outcomes
        assert bundle.graveyard_entries
        assert bundle.failed_holdout_diagnostics
        assert bundle.trace_count == (
            len(bundle.cognitive_traces)
            + len(bundle.role_outcomes)
            + len(bundle.graveyard_entries)
            + len(bundle.failed_holdout_diagnostics)
        )
        assert "Harvested" in bundle.summary

    @pytest.mark.parametrize(
        "blocked_path",
        [
            "hooks/guard_universal_safety.py",
            "fractalpus/arena/frontier_tasks.py",
            "tests/foo.py",
            ".env",
            ".ops/captures/foo.png",
        ],
    )
    def test_enforce_mutation_firewall_blocks_protected_paths(
        self, tmp_path: Path, blocked_path: str
    ) -> None:
        res = enforce_mutation_firewall(
            blocked_path,
            before_text="",
            after_text="# attempted mutation\n",
            repo_root=tmp_path,
            ops_dir=tmp_path / ".ops",
        )
        assert res.allowed is False
        assert bool(res.violations) is True
        assert res.rail_blocked or res.privacy_blocked or res.eval_harness_blocked

    def test_enforce_mutation_firewall_blocks_budget_and_duplicate_hash(
        self, tmp_path: Path
    ) -> None:
        oversized = "x" * 200
        res_budget = enforce_mutation_firewall(
            "pcp/roles/builder.md",
            before_text="",
            after_text=oversized,
            repo_root=tmp_path,
            ops_dir=tmp_path / ".ops",
            max_char_budget=50,
        )
        assert res_budget.allowed is False
        assert res_budget.char_budget_exceeded is True

        dup_text = "# Already rejected mutation\n"
        dup_sha = sha256_bytes(dup_text.encode("utf-8"))
        res_dup = enforce_mutation_firewall(
            "pcp/roles/builder.md",
            before_text="",
            after_text=dup_text,
            repo_root=tmp_path,
            ops_dir=tmp_path / ".ops",
            rejected_patch_hashes=frozenset({dup_sha}),
        )
        assert res_dup.allowed is False
        assert res_dup.duplicate_rejected is True
        assert res_dup.patch_sha256 == dup_sha

    @pytest.mark.parametrize(
        ("artifact_kind", "target_path", "before_text"),
        [
            ("pcp_overlay", "pcp/overlays/focus.md", "# Base Overlay\n"),
            ("prompt_cell", "pcp/roles/builder.md", "# Builder Cell\n"),
            ("smartscript_param", "pcp/params/runner.json", '{"retries": 2}\n'),
        ],
    )
    def test_propose_reflective_mutation_all_kinds_offline_fallback(
        self, tmp_path: Path, artifact_kind: str, target_path: str, before_text: str
    ) -> None:
        bundle = harvest_execution_traces(tmp_path)
        proposal = propose_reflective_mutation(
            bundle,
            artifact_kind=artifact_kind,
            target_path=target_path,
            before_text=before_text,
            live_jev=False,
            no_jev=True,
            repo_root=tmp_path,
            ops_dir=tmp_path / ".ops",
        )
        assert proposal.artifact_kind == artifact_kind
        assert proposal.reflection.evidence_class == "deterministic_fallback"
        assert proposal.firewall.allowed is True
        assert proposal.after_text != before_text

    def test_reflect_with_jev_uses_criteria_schema_and_parses_nested_answer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from types import SimpleNamespace

        captured: dict[str, object] = {}

        def _fake_ask_pack(state, questions, **kwargs):
            captured["questions"] = questions
            return SimpleNamespace(
                call_id="jev-test-123",
                status="ok",
                answered_model="jev-1.16.0",
                requested_model="jev-1.16.0",
                input_tokens=42,
                output_tokens=11,
                latency_ms=12.5,
                fallback_reason=None,
                answer={
                    "answers": {
                        "recommended_axis": {"choice": "latency"},
                        "recommended_action": {"choice": "prune_redundancy"},
                    }
                },
            )

        monkeypatch.setattr(pareto_evolver, "ask_pack", _fake_ask_pack)
        bundle = harvest_execution_traces(tmp_path)
        res = reflect_with_jev(bundle, target_path="pcp/roles/builder.md", live_jev=True)

        questions = captured["questions"]
        assert isinstance(questions, list) and len(questions) == 2
        for q in questions:
            assert q["type"] == "choice"
            assert isinstance(q["criteria"], dict) and q["criteria"]
            assert "choices" not in q

        assert res.evidence_class == "live_external_receipt"
        assert res.call_id == "jev-test-123"
        assert res.model == "jev-1.16.0"
        assert res.status == "ok"
        assert res.input_tokens == 42
        assert res.output_tokens == 11
        assert res.fallback_reason is None
        assert res.est_cost_usd is not None and res.est_cost_usd > 0
        assert res.recommended_axis == "latency"
        assert res.recommended_action == "prune_redundancy"


# ---------------------------------------------------------------------------
# 3. GEPA Evolve Loop & Falsification Battery
# ---------------------------------------------------------------------------


class TestGepaEvolveLoop:
    def test_run_gepa_evolve_loop_end_to_end_persists_archive(self, tmp_path: Path) -> None:
        report = run_gepa_evolve_loop(
            GepaEvolveConfig(
                work_dir=tmp_path,
                repo_root=tmp_path,
                generations=2,
                live_jev=False,
                no_jev=True,
                artifact_kind="prompt_cell",
                target_path="pcp/roles/builder.md",
                candidate_after_texts=(
                    "# Guidance v1\nPrefer minimal disjoint diffs.\n",
                    "# Guidance v2\nVerify pareto latency and cost tradeoffs.\n",
                ),
            )
        )
        assert report.integrity_ok is True
        assert not report.integrity_errors
        assert report.generations_completed == report.generations_requested
        assert len(report.outcomes) == report.generations_completed
        assert Path(report.archive_path).is_file()
        assert all(o.jev_evidence_class == "deterministic_fallback" for o in report.outcomes)

        archive = ParetoArchive(tmp_path)
        nodes = archive.nodes()
        assert bool(nodes) is True
        ok, errs = archive.verify_archive_integrity()
        assert ok is True
        assert not errs

    def test_run_live_falsification_battery_offline(self, tmp_path: Path) -> None:
        result = run_live_falsification_battery(tmp_path, live_jev=False)
        assert result["all_passed"] is True

        checks = result["checks"]
        assert checks["promote_on_improvement"]["passed"] is True
        assert checks["promote_on_improvement"]["verdict"] == "PROMOTE"

        revert_check = checks["auto_revert_and_dead_end_skip"]
        assert revert_check["passed"] is True
        assert revert_check["gen0_in_negative_ledger"] is True
        assert revert_check["gen1_verdict"] == "DUPLICATE_SKIPPED"
        assert revert_check["gen1_evaluated"] is False

        ledger_path = tmp_path / "check_3_revert_and_skip" / "negative_ledger.jsonl"
        assert ledger_path.is_file()
        assert bool(load_rejected_patch_hashes(ledger_path)) is True

        rail_check = checks["immutable_rail_block"]
        assert rail_check["passed"] is True
        for info in rail_check["targets"].values():
            assert info["verdict"] == "IMMUTABLE_RAIL_BLOCK"
            assert info["evaluated"] is False

    @pytest.mark.parametrize(
        ("status", "fallback_reason"),
        [
            ("invalid", "schema_mismatch"),
            ("fallback", "http_422: unprocessable entity"),
            ("error", "http_400: bad request"),
        ],
    )
    def test_falsification_fails_closed_on_client_schema_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        status: str,
        fallback_reason: str,
    ) -> None:
        from types import SimpleNamespace

        def _failing_ask_pack(state, questions, **kwargs):
            return SimpleNamespace(
                call_id=None,
                status=status,
                answered_model=None,
                requested_model="jev-1.16.0",
                input_tokens=0,
                output_tokens=0,
                latency_ms=5.0,
                fallback_reason=fallback_reason,
                answer=None,
            )

        monkeypatch.setattr(pareto_evolver, "ask_pack", _failing_ask_pack)
        result = run_live_falsification_battery(tmp_path, live_jev=True)
        jev_check = result["checks"]["jev_receipt"]
        assert result["all_passed"] is False
        assert jev_check["passed"] is False
        assert jev_check["model"] == "jev-1.16.0"
        assert jev_check["status"] == status
        assert jev_check["input_tokens"] == 0
        assert jev_check["output_tokens"] == 0
        assert jev_check["fallback_reason"] == fallback_reason


# ---------------------------------------------------------------------------
# 4. Frontier Wiring
# ---------------------------------------------------------------------------


class TestFrontierWiring:
    def test_record_tournament_to_pareto_archive_real_receipt(self, tmp_path: Path) -> None:
        assert record_tournament_to_pareto_archive is pt_record_tournament_to_pareto_archive

        winner_gate = GateOutcome(
            rails_ok=True,
            rails_exit_code=0,
            rails_self_check_passed=5,
            rails_self_check_total=5,
            rails_violations=(),
            anti_theater_ok=True,
            anti_theater_findings=(),
            no_sys_path_ok=True,
            sys_path_violations=(),
            tests_passed=True,
            test_exit_code=0,
            test_elapsed_ms=42.5,
            test_stdout_tail="ok",
            test_stderr_tail="",
            disqualified=False,
            disqualification_reasons=(),
        )
        winner_perf = PerfMetrics(
            trials=3,
            samples_ms=(10.0, 11.0, 12.0),
            median_ms=11.0,
            p95_ms=11.9,
            mean_ms=11.0,
            stdev_ms=1.0,
            speedup_vs_baseline=2.5,
            loc_delta=-4,
            benchmark_ok=True,
            benchmark_error="",
        )
        loser_gate = GateOutcome(
            rails_ok=True,
            rails_exit_code=0,
            rails_self_check_passed=5,
            rails_self_check_total=5,
            rails_violations=(),
            anti_theater_ok=True,
            anti_theater_findings=(),
            no_sys_path_ok=True,
            sys_path_violations=(),
            tests_passed=False,
            test_exit_code=1,
            test_elapsed_ms=55.0,
            test_stdout_tail="",
            test_stderr_tail="failed",
            disqualified=True,
            disqualification_reasons=("test_failed_exit_1",),
        )
        loser_perf = PerfMetrics(
            trials=3,
            samples_ms=(25.0, 27.5, 30.0),
            median_ms=27.5,
            p95_ms=29.75,
            mean_ms=27.5,
            stdev_ms=2.5,
            speedup_vs_baseline=1.0,
            loc_delta=8,
            benchmark_ok=False,
            benchmark_error="skipped",
        )

        ev_winner = CandidateEvaluation(
            candidate_id="box_z",
            label="Box-Z Indexed",
            rank=1,
            eligible=True,
            gate_outcome=winner_gate,
            perf=winner_perf,
            bradley_terry_score=0.95,
            wins=1,
            losses=0,
            ties=0,
            patch_sha256="sha-winner",
        )
        ev_loser = CandidateEvaluation(
            candidate_id="box_a",
            label="Box-A Naive",
            rank=2,
            eligible=False,
            gate_outcome=loser_gate,
            perf=loser_perf,
            bradley_terry_score=0.05,
            wins=0,
            losses=1,
            ties=0,
            patch_sha256="sha-loser",
        )

        receipt = TournamentReceiptV1(
            schema_version=TOURNAMENT_SCHEMA_VERSION,
            tournament_id="tourney-w11",
            generated_utc="2026-01-01T00:00:00Z",
            winner_id="box_z",
            winner_label="Box-Z Indexed",
            all_failed=False,
            baseline_candidate_id="box_a",
            significance_margin_pct=5.0,
            evaluations=(ev_winner, ev_loser),
            pairwise_matrix={
                "box_z": {"box_a": "win"},
                "box_a": {"box_z": "loss"},
            },
            negative_ledger_entries=(),
            negative_ledger_path="",
            prev_receipt_sha256="GENESIS",
            receipt_sha256="sha-receipt-w11",
        )

        recorded = record_tournament_to_pareto_archive(
            receipt,
            tmp_path,
            artifact_kind="prompt_cell",
            generation=1,
        )
        assert len(recorded) == len(receipt.evaluations)

        archive = ParetoArchive(tmp_path)
        nodes = {n.candidate_id: n for n in archive.nodes()}
        assert nodes["tourney-w11:box_z"].status == "promoted"
        assert nodes["tourney-w11:box_z"].metrics.holdout_pass_rate == 1.0
        assert nodes["tourney-w11:box_a"].status == "auto_reverted"
        assert nodes["tourney-w11:box_a"].metrics.holdout_pass_rate == 0.0

        ok, errs = archive.verify_archive_integrity()
        assert ok is True
        assert not errs

    def test_plan_pareto_evolution_wave_real_execution(self, tmp_path: Path) -> None:
        assert plan_pareto_evolution_wave is wp_plan_pareto_evolution_wave

        repo_root = tmp_path / "repo"
        work_dir = tmp_path / "wave_work"
        _write_jsonl(repo_root / ".ops" / "cognitive_traces.jsonl", [{"step": 1}])

        result = plan_pareto_evolution_wave(
            repo_root,
            work_dir,
            generations=1,
            live_jev=False,
            dry_run=True,
            artifact_kind="prompt_cell",
            target_path="pcp/roles/builder.md",
        )
        assert result["trace_count"] >= 1
        assert isinstance(result["summary"], str) and result["summary"]
        evolve_report = result["evolve_report"]
        assert evolve_report["integrity_ok"] is True
        assert evolve_report["generations_completed"] >= 1
        assert Path(evolve_report["archive_path"]).is_file()
