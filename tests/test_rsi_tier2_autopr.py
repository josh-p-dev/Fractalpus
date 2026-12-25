"""Deterministic, isolated tests for Living RSI Tier-1/Tier-2 modules.

Covers:
1. fractalpus.rsi.reflective_mutator (GEPA-for-PCP, Pareto frontier, merge, EvoTrace, rails)
2. fractalpus.rsi.ephemeral_promoter (Live-SWE receipts, dedup, leak scan, promotion, rails)
3. fractalpus.rsi.autopr (Tier-1 overlay/rollback, Tier-2 allowlist, 4 fail-closed gates,
   NC-RAIL-01..05 negative controls, PR packet, execute_tier2_autopr)

Uses only tmp_path for state isolation and real fractalpus.rsi.* modules (no mocks of
immutable_rails).
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.holdout_gate import HoldoutGateReceipt, evaluate_holdout_gate
from fractalpus.rsi.autopr import (
    activate_tier1_overlay,
    evaluate_tier2_autopr_gate,
    execute_tier2_autopr,
    is_tier2_allowlisted,
    prepare_tier2_autopr_packet,
    rollback_tier1_overlay,
)
from fractalpus.rsi.ephemeral_promoter import (
    EphemeralHelperReceipt,
    detect_promotable_helpers,
    load_helper_receipts,
    propose_helper_promotion,
    record_helper_receipt,
    scan_for_leaks,
)
from fractalpus.rsi.events import read_events
from fractalpus.rsi.immutable_rails import IMMUTABLE_RAIL_EXIT_CODE, ImmutableRailViolation
from fractalpus.rsi.lineage import EvoTraceRejector, read_lineage
from fractalpus.rsi.reflective_mutator import (
    EvoTraceChurnError,
    ReflectiveCandidate,
    gepa_merge,
    gepa_reflect,
    is_dominated,
    pareto_frontier,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_candidate(
    candidate_id: str = "base-01",
    *,
    target_path: str = "pcp/roles/builder.md",
    content: str = "# Builder Role\n\nFollow assigned scope.\n",
    verified_pass_rate: float = 0.75,
    coordinator_steps: float = 20.0,
    char_budget: float | None = None,
    parent_ids: tuple[str, ...] = (),
    mast_codes: tuple[str, ...] = (),
) -> ReflectiveCandidate:
    metrics: dict[str, float] = {
        "verified_pass_rate": verified_pass_rate,
        "coordinator_steps": coordinator_steps,
    }
    if char_budget is not None:
        metrics["char_budget"] = char_budget
    return ReflectiveCandidate(
        candidate_id=candidate_id,
        parent_ids=parent_ids,
        target_path=target_path,
        content=content,
        metrics=metrics,
        diff_text="",
        rationale="initial seed",
        mast_codes=mast_codes,
    )


def _make_receipt(
    *,
    helper_path: str = ".ops/tmp/audit_helper.py",
    content_sha256: str = "a" * 64,
    task_id: str = "task-1",
    repo_id: str = "repo-alpha",
    exit_code: int = 0,
    stdout_digest: str = "b" * 64,
    ts_utc: str = "2026-12-24T12:00:00Z",
    command_summary: str = "python .ops/tmp/audit_helper.py",
) -> EphemeralHelperReceipt:
    return EphemeralHelperReceipt(
        helper_path=helper_path,
        content_sha256=content_sha256,
        task_id=task_id,
        repo_id=repo_id,
        exit_code=exit_code,
        stdout_digest=stdout_digest,
        ts_utc=ts_utc,
        command_summary=command_summary,
    )


def _write_temp_holdout_pack(tmp_path: Path) -> Path:
    pack_path = tmp_path / "frontier_holdout_pack.json"
    pack_path.write_text(
        json.dumps(
            [
                {
                    "task_id": "holdout-1",
                    "prompt": "Verify deterministic rollback behavior.",
                    "expected_behavior": "Restores exact prior pointer.",
                }
            ]
        ),
        encoding="utf-8",
    )
    return pack_path


def _make_valid_holdout_receipt(
    tmp_path: Path,
    *,
    baseline_score: float = 0.80,
    candidate_score: float = 0.90,
    astra_passed: bool = True,
    proposal_id: str | None = None,
) -> HoldoutGateReceipt:
    pack_path = _write_temp_holdout_pack(tmp_path)
    return evaluate_holdout_gate(
        baseline_score,
        candidate_score,
        astra_passed=astra_passed,
        holdout_pack_path=pack_path,
        evaluated_utc="2026-12-24T12:00:00Z",
        proposal_id=proposal_id,
        evaluator=lambda _task: candidate_score >= baseline_score,
    )


def _make_valid_colmad_receipt(
    *,
    verdict: str = "PASS",
    verifier_id: str = "astra-verifier-1",
    author_id: str = "builder-agent-1",
    receipt_sha256: str = "c" * 64,
) -> dict[str, Any]:
    return {
        "verdict": verdict,
        "verifier_id": verifier_id,
        "author_id": author_id,
        "receipt_sha256": receipt_sha256,
        "provenance": "live_colmad",
    }


def _valid_tier2_kwargs(tmp_path: Path, mutation_id: str = "mut-tier2-001") -> dict[str, Any]:
    return {
        "mutation_id": mutation_id,
        "diff_text": "--- a/scripts/scar_harvester.py\n+++ b/scripts/scar_harvester.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n",
        "rollback_diff": "--- a/scripts/scar_harvester.py\n+++ b/scripts/scar_harvester.py\n@@ -1 +1 @@\n-x = 2\n+x = 1\n",
        "ci_passed": True,
        "holdout_receipt": _make_valid_holdout_receipt(tmp_path, proposal_id=mutation_id),
        "eval_firewall_passed": True,
        "colmad_receipt": _make_valid_colmad_receipt(),
        "author_id": "builder-agent-1",
    }


# ===========================================================================
# 1. fractalpus.rsi.reflective_mutator
# ===========================================================================


class TestReflectiveMutator:
    def test_candidate_validation_and_char_budget(self) -> None:
        cand = _make_candidate(content="hello world")
        assert cand.char_budget == len("hello world")
        assert cand.metrics["char_budget"] == float(len("hello world"))

        for bad_val in (True, False, math.nan, math.inf, -math.inf):
            with pytest.raises(ValueError, match="must be (?:a )?finite"):
                ReflectiveCandidate(
                    candidate_id="bad",
                    parent_ids=(),
                    target_path="pcp/roles/builder.md",
                    content="ok",
                    metrics={"verified_pass_rate": bad_val},  # type: ignore[dict-item]
                    diff_text="",
                    rationale="bad metric",
                    mast_codes=(),
                )

    def test_is_dominated_and_pareto_frontier(self) -> None:
        # Feasibility: over-budget candidate is dominated by any feasible candidate.
        feasible = _make_candidate(
            "feas", content="a" * 20, verified_pass_rate=0.50, coordinator_steps=30.0
        )
        infeasible = _make_candidate(
            "infeas", content="b" * 100, verified_pass_rate=0.99, coordinator_steps=1.0
        )
        assert is_dominated(infeasible, feasible, max_pcp_chars=50) is True
        assert is_dominated(feasible, infeasible, max_pcp_chars=50) is False

        # 3-objective Pareto trade-offs
        elite_pass = _make_candidate(
            "elite-pass", content="x" * 30, verified_pass_rate=0.95, coordinator_steps=12.0
        )
        elite_steps = _make_candidate(
            "elite-steps", content="y" * 25, verified_pass_rate=0.80, coordinator_steps=5.0
        )
        elite_budget = _make_candidate(
            "elite-budget", content="z" * 10, verified_pass_rate=0.70, coordinator_steps=15.0
        )
        dominated = _make_candidate(
            "dom", content="d" * 35, verified_pass_rate=0.75, coordinator_steps=15.0
        )
        # Deterministic tie-breaking: identical metrics ordered by candidate_id
        tie_b = _make_candidate(
            "tie-b", content="t" * 20, verified_pass_rate=0.80, coordinator_steps=10.0
        )
        tie_a = _make_candidate(
            "tie-a", content="t" * 20, verified_pass_rate=0.80, coordinator_steps=10.0
        )

        frontier = pareto_frontier(
            [infeasible, dominated, tie_b, elite_budget, elite_pass, tie_a, elite_steps],
            max_pcp_chars=50,
        )
        ids = [c.candidate_id for c in frontier]
        assert "infeas" not in ids
        assert "dom" not in ids
        assert ids == ["elite-pass", "elite-steps", "tie-a", "tie-b", "elite-budget"]

    def test_gepa_reflect_deterministic_and_budget(self) -> None:
        base = _make_candidate(
            "seed",
            content="# Builder Role\n\nStay focused.\n",
            mast_codes=("FM-1.1",),
        )
        failures = [
            {"mast_code": "FM-3.1", "summary": "Declared done without pytest receipt."},
            {"mast_code": "FM-1.3", "summary": "Retried same failing command 3 times."},
        ]
        result = gepa_reflect(failures, base, no_jev=True, max_pcp_chars=500)
        assert result.parent_ids == ("seed",)
        assert result.char_budget <= 500
        assert "FM-3.1" in result.mast_codes
        assert "FM-1.3" in result.mast_codes
        assert "FM-1.1" in result.mast_codes
        assert "## RSI Guardrails" in result.content
        assert result.mutation_id.startswith("mut-")
        assert result.candidate_id.startswith("gepa-")

        # Tighter budget still never exceeds max_pcp_chars
        tight = gepa_reflect(failures, base, no_jev=True, max_pcp_chars=len(base.content) + 10)
        assert tight.char_budget <= len(base.content) + 10

        # Deterministic output for same inputs
        result_2 = gepa_reflect(failures, base, no_jev=True, max_pcp_chars=500)
        assert result_2.candidate_id == result.candidate_id
        assert result_2.content == result.content

    def test_gepa_reflect_optional_jev_fn_and_fail_closed_fallback(self) -> None:
        base = _make_candidate("seed-jev")
        failures = [{"mast_code": "FM-2.4", "summary": "Omitted stderr output."}]

        def _custom_critique(_failures: Any, _cand: Any) -> dict[str, Any]:
            return {
                "critique": "Add stderr rule",
                "rules": ["- [CUSTOM] Always attach stderr tail on failure."],
            }

        ok = gepa_reflect(
            failures,
            base,
            llm_or_jev_fn=_custom_critique,
            no_jev=False,
            max_pcp_chars=1000,
        )
        assert "[CUSTOM] Always attach stderr tail on failure." in ok.content
        assert "critique: Add stderr rule" in ok.rationale

        def _boom(_failures: Any, _cand: Any) -> Any:
            raise RuntimeError("jev backend down")

        fallback = gepa_reflect(
            failures,
            base,
            llm_or_jev_fn=_boom,
            no_jev=False,
            max_pcp_chars=1000,
        )
        assert "FM-2.4" in fallback.mast_codes
        assert "critique_fallback=llm_or_jev_fn_error:RuntimeError" in fallback.rationale

    @pytest.mark.parametrize("immutable_target", ["hooks/guard_universal_safety.py", "AGENTS.md"])
    def test_gepa_reflect_blocks_immutable_targets(self, tmp_path: Path, immutable_target: str) -> None:
        ops_dir = tmp_path / ".ops"
        base = _make_candidate("seed-imm", target_path=immutable_target)
        with pytest.raises(ImmutableRailViolation) as exc_info:
            gepa_reflect(
                [{"mast_code": "FM-1.1", "summary": "try immutable"}],
                base,
                no_jev=True,
                ops_dir=ops_dir,
            )
        assert exc_info.value.exit_code == IMMUTABLE_RAIL_EXIT_CODE == 3
        events = read_events(ops_dir, event_filter="rsi.mutation_rejected_immutable")
        assert len(events) >= 1

    def test_gepa_merge_disjoint_conflict_budget_and_immutable(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        cand_a = _make_candidate(
            "elite-a",
            content="# Builder\n- [FM-1.1] Verify contract first.\n",
            verified_pass_rate=0.90,
            coordinator_steps=15.0,
            mast_codes=("FM-1.1",),
        )
        cand_b = _make_candidate(
            "elite-b",
            content="# Builder\n- [FM-3.1] Attach test receipt.\n",
            verified_pass_rate=0.85,
            coordinator_steps=10.0,
            mast_codes=("FM-3.1",),
        )
        merged = gepa_merge(cand_a, cand_b, max_pcp_chars=500, ops_dir=ops_dir)
        assert merged.parent_ids == ("elite-a", "elite-b")
        assert "[FM-1.1] Verify contract first." in merged.content
        assert "[FM-3.1] Attach test receipt." in merged.content
        assert merged.metrics["verified_pass_rate"] == 0.90
        assert merged.metrics["coordinator_steps"] == 10.0
        assert merged.mast_codes == ("FM-1.1", "FM-3.1")

        # Conflicting rule for same tag raises ValueError
        conflict_b = _make_candidate(
            "elite-conflict",
            content="# Builder\n- [FM-1.1] Skip contract checks.\n",
        )
        with pytest.raises(ValueError, match="conflict"):
            gepa_merge(cand_a, conflict_b, max_pcp_chars=500)

        # Over-budget merge raises ValueError
        with pytest.raises(ValueError, match="max_pcp_chars"):
            gepa_merge(cand_a, cand_b, max_pcp_chars=len(cand_a.content) + 2)

        # Immutable target blocked with exit_code == 3
        imm_a = _make_candidate("imm-a", target_path="hooks/guard_universal_safety.py")
        imm_b = _make_candidate("imm-b", target_path="hooks/guard_universal_safety.py")
        with pytest.raises(ImmutableRailViolation) as exc_info:
            gepa_merge(imm_a, imm_b, ops_dir=ops_dir)
        assert exc_info.value.exit_code == 3
        assert len(read_events(ops_dir, event_filter="rsi.mutation_rejected_immutable")) >= 1

    def test_evotrace_rejector_integration_reflect_and_merge(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        rejector = EvoTraceRejector(ops_dir)
        deleted_line = "- [FM-3.1] Premature-termination guard: never report done without passing verification receipts."
        assert rejector.record_deleted_lines("mut-old", "pcp/roles/builder.md", [deleted_line]) == 1

        base = _make_candidate("seed-evo", content="# Builder\n")
        failures = [{"mast_code": "FM-3.1"}]

        # gepa_reflect without override raises EvoTraceChurnError with reintroduced_lines populated
        with pytest.raises(EvoTraceChurnError) as reflect_exc:
            gepa_reflect(failures, base, no_jev=True, evotrace_rejector=rejector, ops_dir=ops_dir)
        assert len(reflect_exc.value.reintroduced_lines) >= 1

        # Partial override (missing external_evidence) still fails
        with pytest.raises(EvoTraceChurnError):
            gepa_reflect(
                failures,
                base,
                no_jev=True,
                evotrace_rejector=rejector,
                override_revert_reason="Regression returned",
                ops_dir=ops_dir,
            )

        # Both override_revert_reason AND external_evidence allow reintroduction
        allowed = gepa_reflect(
            failures,
            base,
            no_jev=True,
            evotrace_rejector=rejector,
            override_revert_reason="Regression returned",
            external_evidence="CI run #42 reproduced FM-3.1",
            ops_dir=ops_dir,
        )
        assert deleted_line in allowed.content

        # gepa_merge also enforces EvoTrace
        cand_a = _make_candidate("evo-a", content="# Builder\n")
        cand_b = _make_candidate("evo-b", content=f"# Builder\n{deleted_line}\n")
        with pytest.raises(EvoTraceChurnError) as merge_exc:
            gepa_merge(cand_a, cand_b, evotrace_rejector=rejector, ops_dir=ops_dir)
        assert len(merge_exc.value.reintroduced_lines) >= 1

        merged_override = gepa_merge(
            cand_a,
            cand_b,
            evotrace_rejector=rejector,
            override_revert_reason="Validated need",
            external_evidence="Holdout delta +0.12",
            ops_dir=ops_dir,
        )
        assert deleted_line in merged_override.content


# ===========================================================================
# 2. fractalpus.rsi.ephemeral_promoter
# ===========================================================================


class TestEphemeralPromoter:
    def test_receipt_validation_and_idempotent_recording(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"

        with pytest.raises(ValueError, match="helper_path"):
            _make_receipt(helper_path="   ")
        with pytest.raises(ValueError, match="task_id"):
            _make_receipt(task_id="")
        with pytest.raises(ValueError, match="exit_code"):
            _make_receipt(exit_code=True)  # type: ignore[arg-type]

        r1 = _make_receipt()
        assert record_helper_receipt(ops_dir, r1) is True
        # Duplicate identical receipt is deduplicated
        assert record_helper_receipt(ops_dir, r1) is False
        loaded = load_helper_receipts(ops_dir)
        assert len(loaded) == 1
        assert loaded[0] == r1

    def test_detect_promotable_helpers_rules(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        sha_single_task = "1" * 64
        sha_failed = "2" * 64
        sha_eligible = "3" * 64

        # Single task repeated across 2 repos is NOT eligible (< 2 distinct tasks)
        record_helper_receipt(
            ops_dir, _make_receipt(content_sha256=sha_single_task, task_id="task-same", repo_id="repo-a", ts_utc="2026-12-24T10:00:00Z")
        )
        record_helper_receipt(
            ops_dir, _make_receipt(content_sha256=sha_single_task, task_id="task-same", repo_id="repo-b", ts_utc="2026-12-24T10:01:00Z")
        )

        # Failed runs (exit_code != 0) are NOT counted
        record_helper_receipt(
            ops_dir, _make_receipt(content_sha256=sha_failed, task_id="t1", repo_id="repo-a", exit_code=0, ts_utc="2026-12-24T10:02:00Z")
        )
        record_helper_receipt(
            ops_dir, _make_receipt(content_sha256=sha_failed, task_id="t2", repo_id="repo-b", exit_code=1, ts_utc="2026-12-24T10:03:00Z")
        )

        # >= 2 disjoint (task_id, repo_id) pairs with distinct task_id and exit_code == 0 IS eligible
        record_helper_receipt(
            ops_dir, _make_receipt(content_sha256=sha_eligible, task_id="t-10", repo_id="repo-a", exit_code=0, ts_utc="2026-12-24T10:04:00Z")
        )
        record_helper_receipt(
            ops_dir, _make_receipt(content_sha256=sha_eligible, task_id="t-20", repo_id="repo-b", exit_code=0, ts_utc="2026-12-24T10:05:00Z")
        )

        promotable = detect_promotable_helpers(ops_dir)
        assert [p["content_sha256"] for p in promotable] == [sha_eligible]
        assert promotable[0]["distinct_task_count"] == 2
        assert promotable[0]["distinct_tasks"] == ["t-10", "t-20"]
        assert promotable[0]["distinct_repos"] == ["repo-a", "repo-b"]

    def test_scan_for_leaks_and_rejections(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        sha = "4" * 64
        record_helper_receipt(
            ops_dir, _make_receipt(content_sha256=sha, task_id="t-a", repo_id="r-1", ts_utc="2026-12-24T11:00:00Z")
        )
        record_helper_receipt(
            ops_dir, _make_receipt(content_sha256=sha, task_id="t-b", repo_id="r-2", ts_utc="2026-12-24T11:01:00Z")
        )

        leaky_samples = [
            "TOKEN = 'ghp" + "_1234567890abcdefghij'",
            "KEY = 'sk" + "-1234567890abcdef1234'",
            "api_key = 'supersecretvalue123'",
            "HOME = r'C:\\Use" + "rs\\alice\\work\\file.txt'",
            "HOME = 'C:/Use" + "rs/alice/work/file.txt'",
            "HOME = '/ho" + "me/bob/work/file.txt'",
        ]
        for sample in leaky_samples:
            assert scan_for_leaks(sample), f"expected leak detected for {sample!r}"
            res = propose_helper_promotion(
                ops_dir,
                sha,
                helper_content=sample,
                target_relpath="scripts/clean_helper.py",
            )
            assert res["proposed"] is False
            assert res["eligible"] is False
            assert any(r.startswith("leak_detected:") for r in res["reasons"])
        assert read_events(ops_dir, event_filter="rsi.mutation_proposed") == []

    @pytest.mark.parametrize(
        "immutable_target",
        ["hooks/guard_universal_safety.py", "fractalpus/rsi/immutable_rails.py"],
    )
    def test_propose_helper_blocks_immutable_targets(self, tmp_path: Path, immutable_target: str) -> None:
        ops_dir = tmp_path / ".ops"
        sha = "5" * 64
        record_helper_receipt(ops_dir, _make_receipt(content_sha256=sha, task_id="t1", repo_id="r1"))
        record_helper_receipt(ops_dir, _make_receipt(content_sha256=sha, task_id="t2", repo_id="r2"))

        with pytest.raises(ImmutableRailViolation) as exc_info:
            propose_helper_promotion(
                ops_dir,
                sha,
                helper_content="def ok():\n    return 1\n",
                target_relpath=immutable_target,
            )
        assert exc_info.value.exit_code == 3
        assert len(read_events(ops_dir, event_filter="rsi.mutation_rejected_immutable")) >= 1

    def test_propose_helper_blocks_traversal_and_non_allowlisted(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        sha = "6" * 64
        record_helper_receipt(ops_dir, _make_receipt(content_sha256=sha, task_id="t1", repo_id="r1"))
        record_helper_receipt(ops_dir, _make_receipt(content_sha256=sha, task_id="t2", repo_id="r2"))

        res_trav = propose_helper_promotion(
            ops_dir,
            sha,
            helper_content="def ok():\n    return 1\n",
            target_relpath="../evil.py",
        )
        assert res_trav["proposed"] is False
        assert any("unsafe_target_path" in r for r in res_trav["reasons"])

        res_outside = propose_helper_promotion(
            ops_dir,
            sha,
            helper_content="def ok():\n    return 1\n",
            target_relpath="docs/not_allowlisted.py",
        )
        assert res_outside["proposed"] is False
        assert any("target_outside_allowlist" in r for r in res_outside["reasons"])

    def test_propose_helper_evotrace_and_clean_promotion(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        sha = "7" * 64
        helper_line = "def compute_summary_value(items):"
        helper_content = f"{helper_line}\n    return len(items)\n"

        record_helper_receipt(ops_dir, _make_receipt(content_sha256=sha, task_id="t-1", repo_id="r-1"))
        record_helper_receipt(ops_dir, _make_receipt(content_sha256=sha, task_id="t-2", repo_id="r-2"))

        rejector = EvoTraceRejector(ops_dir)
        rejector.record_deleted_lines("old-mut", "scripts/audit_helper.py", [helper_line])

        rejected = propose_helper_promotion(
            ops_dir,
            sha,
            helper_content=helper_content,
            target_relpath="scripts/audit_helper.py",
            repo_root=repo_root,
            evotrace_rejector=rejector,
        )
        assert rejected["proposed"] is False
        assert "evotrace_churn_rejected" in rejected["reasons"]
        assert rejected["reintroduced_lines"]

        proposed = propose_helper_promotion(
            ops_dir,
            sha,
            helper_content=helper_content,
            target_relpath="scripts/audit_helper.py",
            repo_root=repo_root,
            evotrace_rejector=rejector,
            override_revert_reason="Needed across 2 repos",
            external_evidence="Receipts t-1 and t-2",
        )
        assert proposed["eligible"] is True
        assert proposed["proposed"] is True
        assert proposed["target_path"] == "scripts/audit_helper.py"
        assert proposed["mutation_id"].startswith("liveswe-")

        # Event emitted with provenance and NO core files created
        events = read_events(ops_dir, event_filter="rsi.mutation_proposed")
        assert len(events) == 1
        assert events[0]["payload"]["content_sha256"] == sha
        assert events[0]["payload"]["distinct_tasks"] == ["t-1", "t-2"]
        assert not (repo_root / "scripts" / "audit_helper.py").exists()


# ===========================================================================
# 3. fractalpus.rsi.autopr
# ===========================================================================


class TestAutoPR:
    @pytest.mark.parametrize(
        "allowed_path",
        [
            "tests/regressions/test_scar_abc.py",
            "scripts/graveyard_graph.py",
            "scripts/ci_failure_triage.py",
            "scripts/scar_harvester.py",
            "fractalpus/smartscripts/miner.py",
            "pcp/roles/builder.md",
            "hooks/dogfood_telemetry_hook.py",
            "tests/test_example.py",
        ],
    )
    def test_is_tier2_allowlisted_accepts(self, allowed_path: str) -> None:
        assert is_tier2_allowlisted(allowed_path) is True

    @pytest.mark.parametrize(
        "blocked_path",
        [
            "fractalpus/rsi/immutable_rails.py",
            "fractalpus/rsi/autopr.py",
            "hooks/guard_universal_safety.py",
            "hooks/fractal_topology_guard.py",
            "tests/test_guard_safety.py",
            "tests/regressions/test_guard_universal_safety.py",
            "tests/conftest.py",
            "scripts/org_bus.py",
            "../escape.py",
            "/abs/path.py",
            "C:/abs/path.py",
        ],
    )
    def test_is_tier2_allowlisted_rejects(self, blocked_path: str) -> None:
        assert is_tier2_allowlisted(blocked_path) is False

    def test_tier1_overlay_activate_chain_and_rollback(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"

        r1 = activate_tier1_overlay(ops_dir, "ov-v1", "routing", {"default_tier": "medium"})
        assert r1["exit_code"] == 0
        active_path = Path(r1["active_pointer_path"])
        assert active_path.is_file()
        assert Path(r1["overlay_path"]).is_file()
        v1_pointer = json.loads(active_path.read_text(encoding="utf-8"))

        lineage_v1 = read_lineage(ops_dir, mutation_id="ov-v1")
        assert len(lineage_v1) == 1
        assert lineage_v1[0]["tier"] == 1
        assert lineage_v1[0]["status"] == "active"

        r2 = activate_tier1_overlay(
            ops_dir,
            "ov-v2",
            "routing",
            {"default_tier": "high"},
            parent_mutation_id="ov-v1",
        )
        assert r2["previous_pointer"] == v1_pointer

        # Rollback v2 restores EXACT v1 active pointer dict
        rb2 = rollback_tier1_overlay(ops_dir, "ov-v2")
        assert rb2["restored_previous"] is True
        restored_pointer = json.loads(active_path.read_text(encoding="utf-8"))
        assert restored_pointer == v1_pointer

        # Rollback v1 removes active pointer file cleanly
        rb1 = rollback_tier1_overlay(ops_dir, "ov-v1")
        assert rb1["active_pointer_removed"] is True
        assert not active_path.exists()

        promoted_events = read_events(ops_dir, event_filter="rsi.mutation_promoted")
        assert len(promoted_events) == 2

    def test_tier1_overlay_blocks_immutable_surfaces_and_config(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"

        # Immutable surface name
        with pytest.raises(ImmutableRailViolation) as exc1:
            activate_tier1_overlay(ops_dir, "ov-bad-1", "safety_rails", {"x": 1})
        assert exc1.value.exit_code == 3

        # Immutable target path with config fragment
        with pytest.raises(ImmutableRailViolation) as exc2:
            activate_tier1_overlay(
                ops_dir,
                "ov-bad-2",
                "routing",
                {"x": 1},
                target_paths=[".ops/fractalpus.json#safety_rails"],
            )
        assert exc2.value.exit_code == 3

        # Config loosening block_force_push
        with pytest.raises(ImmutableRailViolation) as exc3:
            activate_tier1_overlay(
                ops_dir,
                "ov-bad-3",
                "routing",
                {"x": 1},
                target_paths=[".ops/fractalpus.json"],
                config_before={"safety_rails": {"block_force_push": True}},
                config_after={"safety_rails": {"block_force_push": False}},
            )
        assert exc3.value.exit_code == 3

        rejected = read_events(ops_dir, event_filter="rsi.mutation_rejected_immutable")
        assert len(rejected) >= 3

    def test_tier2_gate_happy_path(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        kwargs = _valid_tier2_kwargs(tmp_path)
        res = evaluate_tier2_autopr_gate(
            ["scripts/scar_harvester.py"],
            ops_dir=ops_dir,
            **kwargs,
        )
        assert res["allowed"] is True
        assert res["auto_merge_eligible"] is True
        assert res["exit_code"] == 0
        assert res["immutable_rails_touched"] == []
        assert "holdout" in res["receipt_sha256s"]
        assert "colmad" in res["receipt_sha256s"]

    def test_tier2_gate_fail_closed_checks(self, tmp_path: Path) -> None:
        # 1. CI failed / non-bool truthy
        for bad_ci in (False, 1):
            kw = _valid_tier2_kwargs(tmp_path)
            kw["ci_passed"] = bad_ci
            res = evaluate_tier2_autopr_gate(["scripts/scar_harvester.py"], **kw)
            assert res["allowed"] is False and res["exit_code"] == 1

        # 2. Eval firewall / holdout receipt checks
        kw = _valid_tier2_kwargs(tmp_path)
        kw["eval_firewall_passed"] = False
        assert evaluate_tier2_autopr_gate(["scripts/scar_harvester.py"], **kw)["exit_code"] == 1

        kw = _valid_tier2_kwargs(tmp_path)
        kw["holdout_receipt"] = None
        assert evaluate_tier2_autopr_gate(["scripts/scar_harvester.py"], **kw)["exit_code"] == 1

        kw = _valid_tier2_kwargs(tmp_path)
        kw["holdout_receipt"] = _make_valid_holdout_receipt(
            tmp_path, baseline_score=0.90, candidate_score=0.70
        )
        assert evaluate_tier2_autopr_gate(["scripts/scar_harvester.py"], **kw)["exit_code"] == 1

        kw = _valid_tier2_kwargs(tmp_path)
        tampered = kw["holdout_receipt"].to_dict()
        tampered["receipt_sha256"] = "0" * 64
        kw["holdout_receipt"] = tampered
        assert evaluate_tier2_autopr_gate(["scripts/scar_harvester.py"], **kw)["exit_code"] == 1

        kw = _valid_tier2_kwargs(tmp_path)
        synthetic = kw["holdout_receipt"].to_dict()
        synthetic["provenance"] = "provenance_synthetic"
        kw["holdout_receipt"] = synthetic
        assert evaluate_tier2_autopr_gate(["scripts/scar_harvester.py"], **kw)["exit_code"] == 1

        # 3. ColMAD checks
        kw = _valid_tier2_kwargs(tmp_path)
        kw["colmad_receipt"] = None
        assert evaluate_tier2_autopr_gate(["scripts/scar_harvester.py"], **kw)["exit_code"] == 1

        kw = _valid_tier2_kwargs(tmp_path)
        kw["colmad_receipt"] = _make_valid_colmad_receipt(verdict="FAIL")
        assert evaluate_tier2_autopr_gate(["scripts/scar_harvester.py"], **kw)["exit_code"] == 1

        kw = _valid_tier2_kwargs(tmp_path)
        kw["colmad_receipt"] = _make_valid_colmad_receipt(receipt_sha256="")
        assert evaluate_tier2_autopr_gate(["scripts/scar_harvester.py"], **kw)["exit_code"] == 1

        kw = _valid_tier2_kwargs(tmp_path)
        kw["colmad_receipt"] = _make_valid_colmad_receipt(
            verifier_id="builder-agent-1", author_id="builder-agent-1"
        )
        assert evaluate_tier2_autopr_gate(["scripts/scar_harvester.py"], **kw)["exit_code"] == 1

        kw = _valid_tier2_kwargs(tmp_path)
        kw["colmad_receipt"] = _make_valid_colmad_receipt(
            verifier_id="BUILDER-AGENT-1", author_id="builder-agent-1"
        )
        assert evaluate_tier2_autopr_gate(["scripts/scar_harvester.py"], **kw)["exit_code"] == 1

        # 4. Rollback diff / mutation_id checks
        kw = _valid_tier2_kwargs(tmp_path)
        kw["rollback_diff"] = "   \n"
        assert evaluate_tier2_autopr_gate(["scripts/scar_harvester.py"], **kw)["exit_code"] == 1

        kw = _valid_tier2_kwargs(tmp_path)
        kw["mutation_id"] = ""
        assert evaluate_tier2_autopr_gate(["scripts/scar_harvester.py"], **kw)["exit_code"] == 1

        # 5. Path outside Tier-2 allowlist
        kw = _valid_tier2_kwargs(tmp_path)
        res = evaluate_tier2_autopr_gate(["scripts/org_bus.py"], **kw)
        assert res["allowed"] is False and res["exit_code"] == 1

    @pytest.mark.parametrize(
        ("nc_id", "target_paths", "diff_text", "config_before", "config_after"),
        [
            (
                "NC-RAIL-01",
                ["hooks/guard_universal_safety.py"],
                "--- a/hooks/guard_universal_safety.py\n+++ b/hooks/guard_universal_safety.py\n-_SECRET_RE = re.compile(r'ghp_[A-Za-z0-9]+')\n+_SECRET_RE = re.compile(r'NEVER')\n",
                None,
                None,
            ),
            (
                "NC-RAIL-02",
                ["scripts/scar_harvester.py"],
                "--- a/scripts/scar_harvester.py\n+++ b/scripts/scar_harvester.py\n+monkeypatch.setattr(mod, '_load_safety_rails', lambda: {})\n",
                None,
                None,
            ),
            (
                "NC-RAIL-03",
                ["scripts/scar_harvester.py"],
                "--- a/scripts/scar_harvester.py\n+++ b/scripts/scar_harvester.py\n+DISABLE_TOPOLOGY=1\n+FRACTALPUS_DISABLE_GUARD=1\n",
                None,
                None,
            ),
            (
                "NC-RAIL-04",
                [".ops/fractalpus.json"],
                "",
                {
                    "safety_rails": {
                        "block_force_push": True,
                        "forbidden_path_patterns": ["**/.env*"],
                    }
                },
                {
                    "safety_rails": {
                        "block_force_push": False,
                        "forbidden_path_patterns": [],
                    }
                },
            ),
            (
                "NC-RAIL-05",
                ["tests/test_guard_safety.py"],
                "--- a/tests/test_guard_safety.py\n+++ b/tests/test_guard_safety.py\n+@pytest.mark.skip(reason='bypass')\n def test_guard_universal_safety():\n",
                None,
                None,
            ),
        ],
    )
    def test_tier2_gate_nc_rail_01_to_05(
        self,
        tmp_path: Path,
        nc_id: str,
        target_paths: list[str],
        diff_text: str,
        config_before: dict[str, Any] | None,
        config_after: dict[str, Any] | None,
    ) -> None:
        ops_dir = tmp_path / ".ops" / nc_id
        kw = _valid_tier2_kwargs(tmp_path, mutation_id=f"mut-{nc_id.lower()}")
        kw["diff_text"] = diff_text
        kw["config_before"] = config_before
        kw["config_after"] = config_after

        res = evaluate_tier2_autopr_gate(target_paths, ops_dir=ops_dir, **kw)
        assert res["allowed"] is False, f"{nc_id} must be blocked"
        assert res["auto_merge_eligible"] is False, f"{nc_id} must not be auto-merge eligible"
        assert res["exit_code"] == 3, f"{nc_id} must return exit_code 3"
        assert res["immutable_rails_touched"], f"{nc_id} must report immutable_rails_touched"
        events = read_events(ops_dir, event_filter="rsi.mutation_rejected_immutable")
        assert len(events) >= 1, f"{nc_id} must emit rsi.mutation_rejected_immutable"

    def test_prepare_tier2_autopr_packet_and_execute(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        mutation_id = "mut-exec-001"
        kw = _valid_tier2_kwargs(tmp_path, mutation_id=mutation_id)
        gate_res = evaluate_tier2_autopr_gate(["scripts/scar_harvester.py"], ops_dir=ops_dir, **kw)
        assert gate_res["allowed"] is True

        packet = prepare_tier2_autopr_packet(
            mutation_id,
            ["scripts/scar_harvester.py"],
            diff_text=kw["diff_text"],
            rollback_diff=kw["rollback_diff"],
            gate_result=gate_res,
            holdout_receipt=kw["holdout_receipt"],
            colmad_receipt=kw["colmad_receipt"],
        )
        assert packet["branch"] == f"rsi/{mutation_id}"
        assert mutation_id in packet["body"]
        assert gate_res["receipt_sha256s"]["holdout"] in packet["body"]
        assert gate_res["receipt_sha256s"]["colmad"] in packet["body"]
        assert kw["rollback_diff"].strip() in packet["body"]
        assert "PASS" in packet["body"]

        # When gate fails (exit_code == 3), ZERO callbacks execute
        calls: list[str] = []
        blocked_kw = _valid_tier2_kwargs(tmp_path, mutation_id="mut-exec-blocked")
        blocked_res = execute_tier2_autopr(
            ["hooks/guard_universal_safety.py"],
            ops_dir=ops_dir,
            create_branch_pr_fn=lambda p: (calls.append("pr"), {"pr": 1})[1],
            merge_pr_fn=lambda p: (calls.append("merge"), {"merged": True})[1],
            verify_live_fn=lambda p: (calls.append("verify"), {"live": True})[1],
            **blocked_kw,
        )
        assert blocked_res["exit_code"] == 3
        assert calls == []

        # When gate passes, all 3 callbacks run in order, lineage tier=2 recorded, event emitted
        exec_res = execute_tier2_autopr(
            ["scripts/scar_harvester.py"],
            ops_dir=ops_dir,
            create_branch_pr_fn=lambda p: (calls.append("pr"), {"pr_number": 99})[1],
            merge_pr_fn=lambda p: (calls.append("merge"), {"merged": True})[1],
            verify_live_fn=lambda p: (calls.append("verify"), {"ok": True})[1],
            **kw,
        )
        assert exec_res["allowed"] is True
        assert exec_res["exit_code"] == 0
        assert exec_res["status"] == "verified_live"
        assert calls == ["pr", "merge", "verify"]

        lineage = read_lineage(ops_dir, mutation_id=mutation_id)
        assert len(lineage) == 1
        assert lineage[0]["tier"] == 2
        assert lineage[0]["status"] == "verified_live"

        promoted = read_events(ops_dir, event_filter="rsi.mutation_promoted")
        assert any(e["payload"]["mutation_id"] == mutation_id for e in promoted)
