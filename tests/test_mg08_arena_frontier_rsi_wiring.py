"""End-to-end behavioral wiring tests for MG08 Arena, Frontier, and RSI subsystems.

Covers:
1. Native adapter registry recovery, override preservation, unknown lookup, and
   ``benchmark_builtin_adapter_pareto`` integration with ``NativeParetoOracle``.
2. ``fractalpus.rsi_propose_cells.borax_tournament`` frontier/arena/economics wiring
   (``plan_economic_tournament_race``, ``score_speciated_challengers``,
   ``adjudicate_borax_patch_tournament``, and ``dispatch_tournament_cli``).
3. ``fractalpus.rsi_propose_cells.guard_compiler`` scar-to-wave-brief synthesis,
   ``run_guarded_shadow_rsi_cycle``, and ``get_compiled_guards_vitals``.
"""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path
import sys
from typing import Any

import pytest

from fractalpus.arena import native_adapters
from fractalpus.arena.native_adapters import (
    GenericNativeAdapter,
    NativeSubsystemSpec,
    ParityVector,
    benchmark_builtin_adapter_pareto,
    discover_native_adapters,
    ensure_builtin_adapters_registered,
    get_native_adapter,
    list_builtin_native_adapters,
)
from fractalpus.arena.native_pareto_oracle import NativeParetoOracle, NativeParetoVerdict
from fractalpus.arena.specialization_engine import (
    _build_synthetic_self_test_pack,
    build_self_test_trials,
)
from fractalpus.economics.swe_search import SpeculativeBranch, SpeculativeRaceReport
from fractalpus.frontier.patch_tournament import PatchCandidate
from fractalpus.rsi.daemon import ShadowCycleReport, ShadowProposal, ShadowRSIDaemon
from fractalpus.rsi.telemetry_miner import TraceBundle
from fractalpus.rsi_propose_cells.borax_tournament import (
    adjudicate_borax_patch_tournament,
    dispatch_tournament_cli,
    plan_economic_tournament_race,
    score_speciated_challengers,
)
from fractalpus.rsi_propose_cells.guard_compiler import (
    get_compiled_guards_vitals,
    run_guarded_shadow_rsi_cycle,
    synthesize_scar_to_wave_brief,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
_REQUIRED_BUILTIN_ADAPTERS = frozenset({"autopilot", "hooks", "status_comms"})


# ---------------------------------------------------------------------------
# 1. Native Adapters & NativeParetoOracle
# ---------------------------------------------------------------------------


def test_builtin_native_adapters_discovery_and_protocol_compliance() -> None:
    registered = ensure_builtin_adapters_registered()
    listed = list_builtin_native_adapters()
    discovered = discover_native_adapters()

    assert _REQUIRED_BUILTIN_ADAPTERS <= set(registered)
    assert _REQUIRED_BUILTIN_ADAPTERS <= set(listed)
    assert _REQUIRED_BUILTIN_ADAPTERS <= set(discovered)

    for name in sorted(_REQUIRED_BUILTIN_ADAPTERS):
        adapter = get_native_adapter(name)
        assert isinstance(adapter, NativeSubsystemSpec)
        vectors = adapter.load_vectors(REPO_ROOT)
        assert len(vectors) > 0
        assert all(isinstance(v, ParityVector) for v in vectors)


def test_builtin_native_adapters_recover_after_registry_clear() -> None:
    original = dict(native_adapters._BUILTIN_REGISTRY)
    try:
        native_adapters._BUILTIN_REGISTRY.clear()
        recovered_single = get_native_adapter("autopilot")
        assert isinstance(recovered_single, NativeSubsystemSpec)

        native_adapters._BUILTIN_REGISTRY.clear()
        recovered_discovered = discover_native_adapters()
        assert _REQUIRED_BUILTIN_ADAPTERS <= set(recovered_discovered)

        native_adapters._BUILTIN_REGISTRY.clear()
        recovered_listed = list_builtin_native_adapters()
        assert _REQUIRED_BUILTIN_ADAPTERS <= set(recovered_listed)
    finally:
        native_adapters._BUILTIN_REGISTRY.clear()
        native_adapters._BUILTIN_REGISTRY.update(original)


def test_builtin_native_adapters_preserve_custom_override() -> None:
    original = dict(native_adapters._BUILTIN_REGISTRY)
    custom = GenericNativeAdapter(name="autopilot")
    try:
        native_adapters._BUILTIN_REGISTRY.clear()
        native_adapters._BUILTIN_REGISTRY["autopilot"] = custom
        result = ensure_builtin_adapters_registered()

        assert result["autopilot"] is custom
        assert native_adapters._BUILTIN_REGISTRY["autopilot"] is custom
        assert _REQUIRED_BUILTIN_ADAPTERS <= set(native_adapters._BUILTIN_REGISTRY)
    finally:
        native_adapters._BUILTIN_REGISTRY.clear()
        native_adapters._BUILTIN_REGISTRY.update(original)


def test_get_native_adapter_unknown_raises_key_error() -> None:
    with pytest.raises(KeyError):
        get_native_adapter("nonexistent_mg08_adapter_xyz")


def test_benchmark_builtin_adapter_pareto_runs_real_oracle(tmp_path: Path) -> None:
    candidate_script = tmp_path / "candidate_hook.py"
    candidate_script.write_text(
        "import json, sys\n"
        "_ = sys.stdin.read()\n"
        "print(json.dumps({'decision': 'allow'}))\n",
        encoding="utf-8",
    )

    verdict = benchmark_builtin_adapter_pareto(
        "hooks",
        candidate_script,
        REPO_ROOT,
        release_tag="mg08-test",
        commit_sha="deadbeef",
        limit=1,
        warmup_runs=0,
        measured_runs=1,
    )
    assert isinstance(verdict, NativeParetoVerdict)
    assert verdict.parity.total == 1
    assert verdict.python_profile.p50_ms >= 0.0
    assert verdict.native_profile.p50_ms >= 0.0
    assert verdict.verdict in {"PROMOTE", "REJECT"}

    class _RecordingParetoOracle(NativeParetoOracle):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[tuple[str, str]] = []

        def evaluate(self, adapter: NativeSubsystemSpec, config: Any) -> NativeParetoVerdict:
            self.calls.append((adapter.name, config.release_tag))
            return super().evaluate(adapter, config)

    explicit_oracle = _RecordingParetoOracle()
    verdict_explicit = benchmark_builtin_adapter_pareto(
        "hooks",
        candidate_script,
        REPO_ROOT,
        release_tag="mg08-test-explicit",
        commit_sha="cafebabe",
        limit=1,
        warmup_runs=0,
        measured_runs=1,
        oracle=explicit_oracle,
    )
    assert explicit_oracle.calls == [("hooks", "mg08-test-explicit")]
    assert isinstance(verdict_explicit, NativeParetoVerdict)
    assert verdict_explicit.parity.total == 1
    assert verdict_explicit.python_profile.p50_ms >= 0.0
    assert verdict_explicit.native_profile.p50_ms >= 0.0
    assert verdict_explicit.verdict in {"PROMOTE", "REJECT"}

    # Non-built-in / unknown adapter names must be rejected with KeyError.
    with pytest.raises(KeyError):
        benchmark_builtin_adapter_pareto(
            "nonexistent_custom_adapter",
            candidate_script,
            REPO_ROOT,
            limit=1,
            warmup_runs=0,
            measured_runs=1,
        )

    original = dict(native_adapters._BUILTIN_REGISTRY)
    try:
        native_adapters._BUILTIN_REGISTRY["temp_custom_non_builtin"] = GenericNativeAdapter(
            name="temp_custom_non_builtin"
        )
        with pytest.raises(KeyError):
            benchmark_builtin_adapter_pareto(
                "temp_custom_non_builtin",
                candidate_script,
                REPO_ROOT,
                limit=1,
                warmup_runs=0,
                measured_runs=1,
            )
    finally:
        native_adapters._BUILTIN_REGISTRY.clear()
        native_adapters._BUILTIN_REGISTRY.update(original)


# ---------------------------------------------------------------------------
# 2. Frontier / Arena / Economics (borax_tournament)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("use_tree_search_engine", [False, True])
def test_plan_economic_tournament_race_disjoint_and_coercion(
    use_tree_search_engine: bool,
) -> None:
    branches: list[SpeculativeBranch | dict[str, Any]] = [
        {
            "branch_id": "branch-a",
            "strategy_name": "minimal_patch",
            "owned_globs": ("src/alpha/*.py",),
            "worktree_branch": "wt/alpha",
            "prior_quality": 0.72,
        },
        SpeculativeBranch(
            branch_id="branch-b",
            strategy_name="structured_refactor",
            owned_globs=("src/beta/*.py",),
            worktree_branch="wt/beta",
            prior_quality=0.58,
        ),
    ]

    report = plan_economic_tournament_race(
        task_id="mg08-race-task",
        branches=branches,
        use_tree_search_engine=use_tree_search_engine,
    )
    assert isinstance(report, SpeculativeRaceReport)
    assert report.task_id == "mg08-race-task"
    assert report.total_branches_evaluated >= 1
    all_ids = set(report.surviving_branch_ids) | set(report.pruned_branch_ids)
    assert all_ids == {"branch-a", "branch-b"}
    if report.winner_branch_id is not None:
        assert report.winner_branch_id in report.surviving_branch_ids


def test_plan_economic_tournament_race_rejects_overlapping_globs() -> None:
    with pytest.raises(ValueError, match="Overlapping owned_globs"):
        plan_economic_tournament_race(
            task_id="mg08-overlap",
            branches=[
                SpeculativeBranch(
                    branch_id="b1",
                    strategy_name="s1",
                    owned_globs=("fractalpus/arena/*.py",),
                ),
                SpeculativeBranch(
                    branch_id="b2",
                    strategy_name="s2",
                    owned_globs=("fractalpus/arena/native_adapters/*.py",),
                ),
            ],
        )


def test_score_speciated_challengers_with_mapping_coercion() -> None:
    pack = _build_synthetic_self_test_pack()
    raw_trials = build_self_test_trials(pack)
    mixed_trials: list[Any] = [dataclasses.asdict(raw_trials[0]), *raw_trials[1:]]
    verifier_votes = [
        {"model": "alpha-verifier", "verdict": "approve"},
        {"model": "beta-verifier", "verdict": "approve"},
    ]

    result = score_speciated_challengers(
        "mg08-spec-suite",
        pack,
        mixed_trials,
        verifier_votes,
    )
    assert isinstance(result["receipt"], dict)
    assert result["receipt"]["suite_id"] == "mg08-spec-suite"
    assert 0.0 <= result["budget_parity_ratio"] <= 0.05
    assert isinstance(result["non_ceiling_ok"], bool)
    assert isinstance(result["suite_status"], str) and result["suite_status"]
    assert isinstance(result["leaderboard"], list) and len(result["leaderboard"]) >= 1
    assert "retirement_receipt" in result


def test_adjudicate_borax_patch_tournament_picks_passing_candidate(tmp_path: Path) -> None:
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    (source_dir / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n"
        "    return a - b\n",
        encoding="utf-8",
    )

    candidates = [
        PatchCandidate(
            candidate_id="cand-pass",
            label="Fix addition operator",
            file_updates={"calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n"},
        ),
        PatchCandidate(
            candidate_id="cand-fail",
            label="Broken multiplier",
            file_updates={"calc.py": "def add(a: int, b: int) -> int:\n    return a * b\n"},
        ),
    ]

    result = adjudicate_borax_patch_tournament(
        tournament_id="mg08-patch-t1",
        source_dir=source_dir,
        candidates=candidates,
        test_command=[
            sys.executable,
            "-B",
            "-c",
            "import calc; assert calc.add(2, 3) == 5",
        ],
    )
    assert result["verified"] is True
    assert result["verification_errors"] == []
    assert result["all_failed"] is False
    assert result["winner_id"] == "cand-pass"
    bt_scores = result["bradley_terry_scores"]
    assert set(bt_scores) == {"cand-pass", "cand-fail"}


def test_dispatch_tournament_cli_usage_and_plan(tmp_path: Path) -> None:
    assert dispatch_tournament_cli([]) == 2

    tasks_path = tmp_path / "tasks.json"
    out_path = tmp_path / "plan.json"
    tasks_payload = [
        {"id": "T1", "title": "Alpha lane", "files": ["pkg/alpha.py"]},
        {"id": "T2", "title": "Beta lane", "files": ["pkg/beta.py"]},
    ]
    tasks_path.write_text(json.dumps(tasks_payload), encoding="utf-8")

    rc = dispatch_tournament_cli([
        "plan",
        "--tasks-json",
        str(tasks_path),
        "--repo-root",
        str(REPO_ROOT),
        "--out",
        str(out_path),
        "--json",
    ])
    assert rc == 0
    assert out_path.is_file()
    plan_data = json.loads(out_path.read_text(encoding="utf-8"))
    assert isinstance(plan_data.get("lanes"), list)
    assert len(plan_data["lanes"]) >= 1


# ---------------------------------------------------------------------------
# 3. RSI Scar-to-Wave-Brief & Shadow RSI Daemon (guard_compiler)
# ---------------------------------------------------------------------------


def test_synthesize_scar_to_wave_brief_from_findings() -> None:
    findings = [
        {
            "mast_code": "FM-3.3",
            "category": "INVALID_DONE",
            "signature": "missed_pytest_target",
            "title": "Missed impacted pytest target",
            "frequency": 5,
            "wall_sec_wasted": 10.0,
            "severity": "P0",
        },
        {
            "mast_code": "FM-3.3",
            "category": "INVALID_DONE",
            "signature": "skipped_smoke_check",
            "title": "Skipped smoke check",
            "frequency": 3,
            "wall_sec_wasted": 20.0,
            "severity": "P1",
        },
        {
            "mast_code": "FM-2.1",
            "category": "CONTEXT_LOSS",
            "signature": "rare_low_freq_event",
            "title": "Rare low-frequency event",
            "frequency": 1,
            "severity": "P3",
        },
    ]

    result = synthesize_scar_to_wave_brief(
        findings,
        repo="org/demo",
        min_frequency=2,
        max_lanes=1,
    )
    assert result["disjointness_verified"] is True
    assert len(result["scars"]) == 2

    triaged = result["triaged_scars"]
    assert len(triaged) == 2
    roi_scores = [float(s["roi_score"]) for s in triaged]
    assert roi_scores == sorted(roi_scores, reverse=True)

    epics = list(result["plan"].get("epics") or [])
    total_slots = sum(len(ep.get("sub_issues") or []) or 1 for ep in epics)
    assert total_slots == 1
    assert epics[0]["title"].endswith("(5x)")
    assert epics[0]["wall_sec_wasted"] == 10.0

    brief = result["markdown_brief"]
    assert "MAST Failure Breakdown" in brief
    assert "Proposed Disjoint Next-Wave Plan" in brief

    # Explicit frequency=0 must be excluded at min_frequency=1 and not inflate total_raw_events.
    zero_res = synthesize_scar_to_wave_brief(
        [
            {
                "mast_code": "FM-3.3",
                "category": "INCOMPLETE_VERIFICATION",
                "signature": "real_event",
                "title": "Real event",
                "frequency": 2,
                "severity": "P1",
            },
            {
                "mast_code": "FM-1.1",
                "category": "STALL_OR_REPEATED_ERROR",
                "signature": "zero_freq_event",
                "title": "Zero frequency event",
                "frequency": 0,
                "severity": "P3",
            },
        ],
        repo="org/demo",
        min_frequency=1,
    )
    assert len(zero_res["scars"]) == 1
    assert zero_res["report"]["summary"]["total_raw_events"] == 2


def test_synthesize_scar_to_wave_brief_from_ops_dir(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    run_dir = ops_dir / "runs" / "lane-alpha"
    run_dir.mkdir(parents=True)
    (run_dir / "DONE.json").write_text(
        json.dumps({"status": "failed", "slot": "alpha", "error": "verification_failed"}),
        encoding="utf-8",
    )
    (run_dir / "transcript.jsonl").write_text(
        json.dumps({"event": "error", "message": "command failed with exit code 1"}) + "\n",
        encoding="utf-8",
    )

    result = synthesize_scar_to_wave_brief(ops_dir=ops_dir, repo="org/demo", min_frequency=1)
    assert result["disjointness_verified"] is True
    assert len(result["scars"]) >= 1
    assert len(result["triaged_scars"]) >= 1
    assert "MAST Failure Breakdown" in result["markdown_brief"]
    assert "Proposed Disjoint Next-Wave Plan" in result["markdown_brief"]


def test_run_guarded_shadow_rsi_cycle_fail_closed_and_completed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Missing both bundle and runs_dir
    res_missing = run_guarded_shadow_rsi_cycle(repo_root=tmp_path)
    assert res_missing["status"] == "skipped_no_bundle"
    assert res_missing["ok"] is False
    assert res_missing["error"] == "missing_bundle_or_runs_dir"
    assert res_missing["daemon_readiness"]["ready"] is True

    # Nonexistent runs_dir
    res_bad_dir = run_guarded_shadow_rsi_cycle(
        repo_root=tmp_path,
        runs_dir=tmp_path / "does_not_exist",
    )
    assert res_bad_dir["status"] == "error"
    assert res_bad_dir["ok"] is False

    # Malformed bundle dict and non-iterable records must fail closed.
    res_malformed = run_guarded_shadow_rsi_cycle(bundle={"records": [1]}, repo_root=tmp_path)
    assert res_malformed["status"] == "error"
    assert res_malformed["ok"] is False

    class _BadRecordsBundle:
        bundle_id = "bad-records"
        records = 42

    res_non_iter = run_guarded_shadow_rsi_cycle(bundle=_BadRecordsBundle(), repo_root=tmp_path)
    assert res_non_iter["status"] == "error"
    assert res_non_iter["ok"] is False

    # Empty TraceBundle
    empty_bundle = TraceBundle(
        bundle_id="empty-mg08",
        source_run_ids=(),
        records=(),
        bottlenecks=(),
        created_utc="2026-12-27T00:00:00Z",
    )
    res_empty = run_guarded_shadow_rsi_cycle(bundle=empty_bundle, repo_root=tmp_path)
    assert res_empty["status"] == "skipped_empty_traces"
    assert res_empty["ok"] is True

    # Real runs_dir with >= 3 synthetic run folders
    runs_dir = tmp_path / "runs"
    output_dir = tmp_path / "shadow_out"
    for idx in range(4):
        rdir = runs_dir / f"run_{idx:02d}"
        rdir.mkdir(parents=True)
        (rdir / "DONE.json").write_text(
            json.dumps({
                "slot": f"lane-{idx}",
                "status": "done" if idx % 2 == 0 else "failed",
                "steps": 10 + idx * 5,
                "duration_sec": 30 + idx * 10,
                "retries": idx % 2,
                "summary": f"Synthetic MG08 trace {idx}",
            }),
            encoding="utf-8",
        )

    res_ok = run_guarded_shadow_rsi_cycle(
        repo_root=tmp_path,
        runs_dir=runs_dir,
        output_dir=output_dir,
        generations=1,
        seed=7,
    )
    assert res_ok["status"] == "completed"
    assert res_ok["ok"] is True
    assert res_ok["record_count"] >= 3
    assert isinstance(res_ok["cycle_id"], str) and res_ok["cycle_id"]
    assert (output_dir / "shadow_cycle_report.json").is_file()
    assert (output_dir / "shadow_v2_cycle_report.json").is_file()
    for prop in res_ok["proposals"]:
        assert isinstance(prop["e_value_passed"], bool)
    assert res_ok["promoted_count"] == len(res_ok["promoted_proposals"])
    assert all(p["e_value_passed"] is True for p in res_ok["promoted_proposals"])

    # Invalid PROMOTE proposals (borax_ok=False or non-finite e_value) must be rejected.
    bad_proposals = (
        ShadowProposal(
            proposal_id="prop-borax-false",
            surface="routing",
            program_id="prog-1",
            parent_id=None,
            diff="diff-1",
            e_value=25.0,
            p_anytime=0.04,
            verdict="PROMOTE",
            effect_size=0.1,
            ci_95=(0.01, 0.2),
            reason_and_expiry="invalid borax",
            quality_lift=0.1,
            cost_efficiency=0.1,
            complexity_parsimony=0.1,
            borax_ok=False,
        ),
        ShadowProposal(
            proposal_id="prop-nan-eval",
            surface="routing",
            program_id="prog-2",
            parent_id=None,
            diff="diff-2",
            e_value=float("nan"),
            p_anytime=0.04,
            verdict="PROMOTE",
            effect_size=0.1,
            ci_95=(0.01, 0.2),
            reason_and_expiry="invalid e_value",
            quality_lift=0.1,
            cost_efficiency=0.1,
            complexity_parsimony=0.1,
            borax_ok=True,
        ),
    )
    fake_report = ShadowCycleReport(
        cycle_id="cycle-bad-promote",
        bundle_id="bundle-bad",
        record_count=4,
        bottlenecks=(),
        archive_occupancy={},
        proposals=bad_proposals,
        promoted_count=2,
        rejected_count=0,
        inconclusive_count=0,
        created_utc="2026-12-27T00:00:00Z",
    )
    monkeypatch.setattr(ShadowRSIDaemon, "run_cycle", lambda self, *a, **kw: fake_report)
    res_bad_promote = run_guarded_shadow_rsi_cycle(
        repo_root=tmp_path,
        runs_dir=runs_dir,
        output_dir=tmp_path / "bad_promote_out",
    )
    assert res_bad_promote["promoted_proposals"] == []
    assert res_bad_promote["promoted_count"] == 0
    for prop in res_bad_promote["proposals"]:
        assert prop["e_value_passed"] is False
        assert prop["verdict"] == "REJECT"


def test_get_compiled_guards_vitals_counts_scars_and_daemon(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    scars = [
        {
            "scar_id": "scar-active",
            "status": "active",
            "antibody_state": "active",
            "e_value": 1.0,
            "expires_utc": "2099-01-01T00:00:00Z",
        },
        {
            "scar_id": "scar-quarantined",
            "status": "quarantined",
            "antibody_state": "quarantined",
            "e_value": 25.0,
            "quarantined": True,
            "expires_utc": "2099-01-01T00:00:00Z",
        },
        {
            "scar_id": "scar-expired",
            "status": "active",
            "antibody_state": "active",
            "e_value": 1.0,
            "expires_utc": "2020-01-01T00:00:00Z",
        },
    ]
    (ops_dir / "graveyard.jsonl").write_text(
        "\n".join(json.dumps(s) for s in scars) + "\n",
        encoding="utf-8",
    )

    vitals = get_compiled_guards_vitals(repo_root=tmp_path, now_utc="2026-12-27T00:00:00Z")
    assert vitals["status"] == "healthy"
    assert vitals["active_count"] >= 2
    assert vitals["quarantined_count"] >= 1
    assert vitals["expired_count"] >= 1
    assert vitals["shadow_rsi_daemon_ready"] is True
    assert vitals["shadow_rsi_daemon"]["ready"] is True
    assert vitals["shadow_rsi_daemon"]["repo_root_exists"] is True
    assert vitals["shadow_rsi_daemon"]["daemon_class"] == "ShadowRSIDaemon"
