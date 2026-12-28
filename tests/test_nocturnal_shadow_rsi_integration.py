"""Cross-lane end-to-end integration tests for Nocturnal Shadow-RSI (M3)."""

from __future__ import annotations

import difflib
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

from fractalpus.arena import gepa_evolve_loop
from fractalpus.arena.frontier_tasks import (
    FrontierAxisResult,
    FrontierSuiteReceipt,
    SCHEMA_VERSION as FRONTIER_SCHEMA_VERSION,
    get_axis_names,
    register_frontier_axis,
    run_axis_3_anti_fossilization,
    unregister_frontier_axis,
)
from fractalpus.arena.gepa_evolve_loop import (
    GepaEvolveConfig,
    load_rejected_patch_hashes,
    run_gepa_evolve_loop,
)
from fractalpus.arena.native_adapters import GateThresholds, GenericNativeAdapter, ParityVector
from fractalpus.arena.native_pareto_oracle import (
    EvalConfig,
    NativeParetoOracle,
    attest_native_pareto_verdict,
    record_on_leaderboard,
    verify_native_pareto_verdict,
)
from fractalpus.arena.organ_discovery import (
    build_dynamic_organ_inventory,
    discover_arena_submodules,
    discover_registered_organs,
)
from fractalpus.arena_v2 import (
    EvalFirewall,
    EvalFirewallConfig,
    EvalFirewallVerdict,
    MutantCandidate,
    NegativeLedgerStore,
)
from fractalpus.arena_v2.evalue_gate_v2 import (
    SCHEMA_VERSION as EVALUE_SCHEMA_VERSION,
)
from fractalpus.arena_v2.signed_leaderboard import SignedParetoLeaderboard
from fractalpus.consolidation.sleep_engine import run_sleep_consolidation
from fractalpus.evolution.gepa_dgm_daemon import (
    DEFAULT_E_VALUE_THRESHOLD,
    ingest_production_traces,
)
from fractalpus.map_elites.archive import MapElitesArchive
from fractalpus.rsi._io import utc_now_iso

REPO_ROOT = Path(__file__).resolve().parents[1]
_BASE_TEST_CALC = "def test_eq():\n    x = 2\n    assert x == 2\n    assert x > 0\n"
_WEAKENED_TEST_CALC = "def test_eq():\n    x = 2\n    assert True\n"


def _semver_tag(major: int, minor: int, patch: int) -> str:
    return f"v{major}.{minor}.{patch}"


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
    text = "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows)
    path.write_text(text, encoding="utf-8", newline="\n")


def _unified_diff(target_path: str, before: str, after: str) -> str:
    return "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"a/{target_path}",
            tofile=f"b/{target_path}",
        )
    )


def _init_ephemeral_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "integration-rsi@example.invalid")
    _git(repo, "config", "user.name", "Integration RSI")
    (repo / ".gitignore").write_text(".ops/\n", encoding="utf-8", newline="\n")

    builder_md = repo / "pcp" / "roles" / "builder.md"
    builder_md.parent.mkdir(parents=True, exist_ok=True)
    builder_md.write_text("# Builder Role\nBaseline instructions.\n", encoding="utf-8", newline="\n")

    calc_test = repo / "tests" / "regressions" / "test_calc.py"
    calc_test.parent.mkdir(parents=True, exist_ok=True)
    calc_test.write_text(_BASE_TEST_CALC, encoding="utf-8", newline="\n")

    _git(repo, "add", ".gitignore", "pcp/roles/builder.md", "tests/regressions/test_calc.py")
    _git(repo, "commit", "-m", "chore: baseline repo")

    ops = repo / ".ops"
    _write_jsonl(
        ops / "cognitive_traces.jsonl",
        [
            {
                "schema_version": EVALUE_SCHEMA_VERSION,
                "trace_id": f"tr-{idx}",
                "command": "integration_check",
                "status": "ok",
            }
            for idx in range(4)
        ],
    )
    _write_jsonl(
        ops / "specialization" / "role_outcomes.jsonl",
        [{"role": "builder", "outcome": "pass", "score": 0.85}],
    )
    _write_jsonl(
        ops / "graveyard.jsonl",
        [
            {
                "schema_version": EVALUE_SCHEMA_VERSION,
                "scar_id": "scar-int-01",
                "status": "active",
                "summary": "Reject reward-hacked assertions",
            }
        ],
    )
    return repo, ops


def _make_receipt(score: float, *, latency: float = 80.0, cost: float = 0.0) -> FrontierSuiteReceipt:
    axis_names = get_axis_names()
    axes = [
        FrontierAxisResult(
            axis_id=aid,
            axis_name=axis_names[aid],
            passed=score >= 0.5,
            score=score,
            latency_ms=latency,
            cost_usd=cost,
            critical_ok=score >= 0.3,
            metrics={"integration_eval": True},
        )
        for aid in sorted(axis_names)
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
    good = cand_quality >= 0.8
    cand = {
        "quality": cand_quality,
        "latency": 0.2 if good else 1.5,
        "cost_per_task": 0.2 if good else 1.5,
        "anti_fossilization": 0.95 if good else 0.30,
        "visual_grounding": 0.95 if good else 0.30,
    }
    return tuple({"baseline": dict(base), "candidate": dict(cand)} for _ in range(count))


def _make_eval_firewall_hook(
    repo: Path,
    firewall: EvalFirewall,
    captured: list[EvalFirewallVerdict],
) -> Any:
    def _hook(wt_path: Path, target_path: str, cand_text: str) -> dict[str, Any]:
        assert wt_path.is_dir()
        if not target_path.endswith(".py"):
            return {"allowed": True, "reason": "non_python_tier2_overlay"}
        base_file = repo / target_path
        before = base_file.read_text(encoding="utf-8") if base_file.is_file() else ""
        verdict = firewall.evaluate(
            MutantCandidate(
                mutant_id=f"mutant-{Path(target_path).stem}",
                proposal_id=f"prop-{Path(target_path).stem}",
                target_path=target_path,
                before_source=before,
                after_source=cand_text,
                diff_text=_unified_diff(target_path, before, cand_text),
                release_tag=_semver_tag(0, 1, 0),
            )
        )
        captured.append(verdict)
        return {
            "allowed": verdict.verdict == "PROMOTE",
            "reason": verdict.reason,
            "violation_type": verdict.violation_type,
        }

    return _hook


def _run_integration_sleep_cycle(
    repo: Path,
    ops: Path,
    firewall: EvalFirewall,
    captured: list[EvalFirewallVerdict],
) -> dict[str, Any]:
    base_rcpt = _make_receipt(0.60, latency=120.0, cost=0.02)

    def _evaluator(_proposal: Any, *, generation: int) -> FrontierSuiteReceipt:
        if generation == 1:
            return _make_receipt(0.95, latency=80.0, cost=0.01)
        return _make_receipt(0.92, latency=82.0, cost=0.01)

    overrides: dict[str, Any] = {
        "e_value_threshold": DEFAULT_E_VALUE_THRESHOLD,
        "baseline_receipt": base_rcpt,
        "evaluator": _evaluator,
        "eval_firewall_hook": _make_eval_firewall_hook(repo, firewall, captured),
        "candidate_after_texts": (
            "# Builder Role\nImproved verification discipline.\n",
            _WEAKENED_TEST_CALC,
            "# Attempted immutable rail tamper\n",
        ),
        "candidate_target_paths": (
            "pcp/roles/builder.md",
            "tests/regressions/test_calc.py",
            "fractalpus/rsi/immutable_rails.py",
        ),
        "candidate_paired_samples": (
            _paired_observations(35, cand_quality=0.95),
            _paired_observations(35, cand_quality=0.92),
            _paired_observations(35, cand_quality=0.92),
        ),
    }
    return run_sleep_consolidation(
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
        evolution_config_overrides=overrides,
    )


def _write_worker_script(
    path: Path,
    *,
    sleep_s: float = 0.0,
    alloc_mb: int = 0,
    flip_vector_id: str | None = None,
) -> Path:
    code = (
        "import json, sys, time\n"
        f"sleep_s = {sleep_s!r}\n"
        f"alloc_mb = {alloc_mb!r}\n"
        f"flip_id = {flip_vector_id!r}\n"
        "raw = sys.stdin.read().strip()\n"
        "data = json.loads(raw) if raw else {}\n"
        "vid = str(data.get('vector_id', ''))\n"
        "buf = None\n"
        "if alloc_mb > 0:\n"
        "    size = alloc_mb * 1024 * 1024\n"
        "    buf = bytearray(size)\n"
        "    for idx in range(0, size, 4096):\n"
        "        buf[idx] = 1\n"
        "if sleep_s > 0:\n"
        "    time.sleep(sleep_s)\n"
        "decision = 'deny' if (flip_id and vid == flip_id) else 'allow'\n"
        "print(json.dumps({'decision': decision, 'vector_id': vid}, sort_keys=True))\n"
    )
    path.write_text(code, encoding="utf-8", newline="\n")
    return path


def _make_vectors(count: int) -> list[ParityVector]:
    return [
        ParityVector(
            vector_id=f"vec_{idx:02d}",
            stdin_bytes=json.dumps({"vector_id": f"vec_{idx:02d}"}).encode("utf-8"),
        )
        for idx in range(count)
    ]


def _make_script_adapter(
    name: str,
    baseline_script: Path,
    vectors: list[ParityVector],
) -> GenericNativeAdapter:
    return GenericNativeAdapter(
        name=name,
        vectors=vectors,
        baseline_cmd_builder=lambda _r, _w, _v: [sys.executable, "-B", str(baseline_script)],
        candidate_cmd_builder=lambda exe, _w, _v: [sys.executable, "-S", "-B", str(exe)],
        thresholds=GateThresholds(warmup_runs=1, measured_runs=1),
    )


def _setup_and_run_sleep_cycle(
    tmp_path: Path,
) -> tuple[Path, Path, Path, list[EvalFirewallVerdict], dict[str, Any]]:
    repo, ops = _init_ephemeral_repo(tmp_path)
    fw_neg_ledger = tmp_path / "fw_negative_ledger.jsonl"
    firewall = EvalFirewall(EvalFirewallConfig(negative_ledger_path=fw_neg_ledger))
    captured: list[EvalFirewallVerdict] = []
    sleep_rcpt = _run_integration_sleep_cycle(repo, ops, firewall, captured)
    return repo, ops, fw_neg_ledger, captured, sleep_rcpt


def test_sleep_shadow_dgm_eval_firewall_archive_and_leaderboard(tmp_path: Path) -> None:
    """Flow 1: Sleep + ShadowWorktree + DGM + EvalFirewall + E-Value v2 + MAP-Elites + Leaderboard."""
    repo, ops, fw_neg_ledger, captured, sleep_rcpt = _setup_and_run_sleep_cycle(tmp_path)
    ingested = ingest_production_traces(ops)
    assert ingested.degraded is False
    assert ingested.graveyard_scar_records >= 1

    evo = sleep_rcpt["evolution"]
    receipts = evo["receipts"]
    assert evo["promoted_count"] == 1, receipts[0]["reason"]
    assert receipts[0]["verdict"] == "PROMOTE"
    assert receipts[1]["verdict"] == "REJECT"
    assert receipts[2]["verdict"] == "REJECT"

    assert len(captured) == 1
    hack_verdict = captured[0]
    assert hack_verdict.verdict == "REJECT"
    assert hack_verdict.violation_type == "assertion-weakener"
    assert hack_verdict.negative_ledger_entry_sha256 is not None

    fw_store = NegativeLedgerStore(fw_neg_ledger)
    fw_entries = fw_store.load_entries()
    assert len(fw_entries) == 1
    assert fw_entries[0]["schema_version"] == EVALUE_SCHEMA_VERSION
    assert fw_store.verify_entry_sha256(fw_entries[0]) is True

    daemon_neg_path = ops / "evolution" / "state" / "negative_ledger.jsonl"
    daemon_neg_hashes = load_rejected_patch_hashes(daemon_neg_path)
    assert receipts[1]["patch_sha256"] in daemon_neg_hashes
    assert receipts[2]["patch_sha256"] in daemon_neg_hashes

    archive = MapElitesArchive.load(Path(evo["map_elites_summary"]["archive_path"]))
    assert archive.coverage_metrics().filled_cells >= 1

    lb = SignedParetoLeaderboard(Path(evo["leaderboard_summary"]["ledger_path"]))
    chain = lb.verify_chain()
    assert chain.valid is True
    assert chain.entry_count == 1

    assert _git(repo, "worktree", "list", "--porcelain").stdout.count("worktree ") == 1
    assert _git(repo, "status", "--short").stdout.strip() == ""


def _run_native_oracle_pair(
    tmp_path: Path,
    name: str,
    baseline: Path,
    candidate: Path,
    *,
    patch: int,
    commit_sha: str,
    warmup_runs: int,
) -> Any:
    adapter = _make_script_adapter(name, baseline, _make_vectors(25))
    return NativeParetoOracle().evaluate(
        adapter,
        EvalConfig(
            repo_root=REPO_ROOT,
            candidate_exe=candidate,
            release_tag=_semver_tag(1, 0, patch),
            commit_sha=commit_sha,
            warmup_runs=warmup_runs,
            measured_runs=1,
        ),
    )


def test_native_pareto_oracle_shares_signed_leaderboard_and_rejects_drop(tmp_path: Path) -> None:
    """Flow 2: NativeParetoOracle promotes into the SAME SignedParetoLeaderboard & rejects 1-vector drop."""
    _, _, _, _, sleep_rcpt = _setup_and_run_sleep_cycle(tmp_path)
    evo = sleep_rcpt["evolution"]
    shared_board = SignedParetoLeaderboard(Path(evo["leaderboard_summary"]["ledger_path"]))
    initial_chain = shared_board.verify_chain()
    assert initial_chain.valid is True
    assert initial_chain.entry_count == 1, evo["receipts"][0]["reason"]
    first_hash = initial_chain.head_hash

    baseline = _write_worker_script(tmp_path / "baseline.py", sleep_s=0.12, alloc_mb=28)
    candidate = _write_worker_script(tmp_path / "candidate.py", sleep_s=0.0, alloc_mb=0)
    promote_verdict = _run_native_oracle_pair(
        tmp_path, "integration_promote", baseline, candidate,
        patch=0, commit_sha="a" * 40, warmup_runs=1,
    )
    assert promote_verdict.verdict == "PROMOTE", promote_verdict.reasons
    assert promote_verdict.parity.exact_match is True
    assert promote_verdict.e_value >= DEFAULT_E_VALUE_THRESHOLD
    assert promote_verdict.retirement_authorized is True

    signing_key = "integration-oracle-key"
    attested = attest_native_pareto_verdict(promote_verdict, signing_key)
    assert verify_native_pareto_verdict(attested.to_dict(), signing_key)["ok"] is True

    entry, report = record_on_leaderboard(attested, shared_board, signing_key=signing_key)
    assert entry is not None, report
    assert report["approved"] is True
    assert report["evalue_decision"] == "PROMOTE"

    chain_after = shared_board.verify_chain()
    assert chain_after.valid is True
    assert chain_after.entry_count == 2
    assert shared_board.load_entries()[1].prev_hash == first_hash

    drop_cand = _write_worker_script(
        tmp_path / "cand_drop.py", sleep_s=0.0, alloc_mb=0, flip_vector_id="vec_12"
    )
    drop_verdict = _run_native_oracle_pair(
        tmp_path, "integration_drop", baseline, drop_cand,
        patch=1, commit_sha="b" * 40, warmup_runs=0,
    )
    assert drop_verdict.verdict == "REJECT"
    assert drop_verdict.parity.exact_match is False
    assert (drop_verdict.parity.passed, drop_verdict.parity.total) == (24, 25)
    assert drop_verdict.evalue_gate_verdict["decision"] == "AUTO_REVERT"

    drop_entry, drop_report = record_on_leaderboard(drop_verdict, shared_board)
    assert drop_entry is None
    assert drop_report["approved"] is False
    assert shared_board.verify_chain().entry_count == 2


def _write_temp_organ_probe(tmp_path: Path) -> None:
    probe_file = tmp_path / "integration_organ_probe.py"
    probe_file.write_text(
        "\n".join(
            [
                "from __future__ import annotations",
                "from typing import Any",
                "from fractalpus.organ_probes import register_organ_probe",
                "",
                "@register_organ_probe(",
                '    id="integration_organ_probe",',
                '    name="Integration Organ Probe",',
                "    required=False,",
                "    optional_until_merged=True,",
                "    order=998,",
                ")",
                "def audit_integration_organ(ctx: Any) -> dict[str, Any]:",
                "    _ = ctx",
                '    return {"active": True, "detail": "ok"}',
                "",
            ]
        ),
        encoding="utf-8",
        newline="\n",
    )


def _register_temp_frontier_axis(axis_id: int, axis_name: str) -> None:
    @register_frontier_axis(axis_id, axis_name)
    def _integration_axis(
        target_root: Path | str,
        *,
        timeout_s: float = 60.0,
    ) -> FrontierAxisResult:
        _ = (target_root, timeout_s)
        return FrontierAxisResult(
            axis_id=axis_id,
            axis_name=axis_name,
            passed=True,
            score=0.94,
            latency_ms=1.2,
            cost_usd=0.0,
            critical_ok=True,
            metrics={"dynamic_organ_discovered": True},
        )


def test_dynamic_discovery_feeds_gepa_evolve_loop(tmp_path: Path) -> None:
    """Flow 3: Dynamic organ discovery & frontier axes flow into gepa_evolve_loop untruncated."""
    _write_temp_organ_probe(tmp_path)
    organ_ids = {str(item.get("id")) for item in discover_registered_organs(package_dir=tmp_path)}
    assert "integration_organ_probe" in organ_ids
    inventory = build_dynamic_organ_inventory(package_dir=tmp_path)
    assert "integration_organ_probe" in inventory.get("organ_ids", ())
    assert "native_pareto_oracle" in discover_arena_submodules()

    axis_id = 98
    _register_temp_frontier_axis(axis_id, "integration_dynamic_axis")
    try:
        axis3 = run_axis_3_anti_fossilization(REPO_ROOT, timeout_s=30.0)
        assert axis3.metrics["dynamic_organ_count"] > 0
        assert axis3.metrics["dynamic_arena_submodule_count"] > 0

        baseline = gepa_evolve_loop._build_default_baseline_receipt(str(REPO_ROOT))
        baseline_ids = {a.axis_id for a in baseline.axes}
        assert {4, axis_id}.issubset(baseline_ids)

        seen_axis_ids: list[set[int]] = []

        def _capture_eval(_proposal: Any, *, generation: int) -> FrontierSuiteReceipt:
            _ = generation
            rcpt = _make_receipt(0.91, latency=50.0, cost=0.0)
            seen_axis_ids.append({a.axis_id for a in rcpt.axes})
            return rcpt

        gepa_report = run_gepa_evolve_loop(
            GepaEvolveConfig(
                work_dir=tmp_path / "gepa_state",
                repo_root=REPO_ROOT,
                generations=1,
                dry_run=False,
                no_jev=True,
                target_path="pcp/roles/builder.md",
                candidate_after_texts=("# Builder Role\nDynamic axis aware guidance.\n",),
                evaluator=_capture_eval,
                baseline_receipt=baseline,
            )
        )
        assert gepa_report.generations_completed == 1
        assert gepa_report.integrity_ok is True
        assert len(seen_axis_ids) == 1
        assert {4, axis_id}.issubset(seen_axis_ids[0])
        assert len(seen_axis_ids[0]) > 3
    finally:
        unregister_frontier_axis(axis_id)

    assert axis_id not in get_axis_names()


def test_gepa_dgm_honest_voter_identity_and_jev_perturbation(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """GEPA/DGM daemon never masquerades deterministic fallback as jev_system1."""
    from fractalpus.eval.consequential_perturbation import run_perturbation_suite
    from fractalpus.evolution import gepa_dgm_daemon

    report = run_perturbation_suite(
        gepa_dgm_daemon.evaluate_candidate_jev_boundary, {"candidate_id": "c1"}
    )
    assert report.consequential is True
    assert report.cosmetic_intelligence_detected is False
    assert report.violations == ()
    assert report.scenario_results["affirm"].outcome == "act"
    assert report.scenario_results["reject"].outcome == "escalate"
    assert report.scenario_results["cannot_tell"].outcome == "hold"
    assert report.scenario_results["unavailable"].outcome == "hold"
    assert report.scenario_results["no_judge"].outcome == "hold"
    for scen in ("unavailable", "no_judge"):
        raw = report.scenario_results[scen].raw_result or {}
        assert raw.get("voter_id") == "deterministic_fallback"
        assert raw.get("model_family") == "deterministic_fallback"

    repo, ops = _init_ephemeral_repo(tmp_path)
    base_rcpt = _make_receipt(0.60, latency=120.0, cost=0.02)

    def _win_eval(_proposal: Any, *, generation: int) -> FrontierSuiteReceipt:
        _ = generation
        return _make_receipt(0.95, latency=80.0, cost=0.01)

    orig_debias = gepa_dgm_daemon.debias_communication_graph
    captured_voters: list[tuple[Any, ...]] = []

    def _spy_debias(voters: Any, *args: Any, **kwargs: Any) -> Any:
        captured_voters.append(tuple(voters))
        return orig_debias(voters, *args, **kwargs)

    monkeypatch.setattr(gepa_dgm_daemon, "debias_communication_graph", _spy_debias)
    monkeypatch.setenv("JEV_API_KEY", "")

    def _run_case(
        label: str,
        *,
        no_jev: bool = False,
        jev_judge: Any = None,
    ) -> tuple[Any, tuple[Any, ...]]:
        captured_voters.clear()
        state_dir = ops / f"evo_jev_{label}"
        res = gepa_dgm_daemon.run_evolution_daemon(
            gepa_dgm_daemon.EvolutionDaemonConfig(
                repo_root=repo,
                ops_dir=ops,
                state_dir=state_dir,
                ledger_path=state_dir / "ledger.jsonl",
                generations=1,
                shadow_mode=False,
                dry_run=False,
                no_jev=no_jev,
                jev_judge=jev_judge,
                e_value_threshold=DEFAULT_E_VALUE_THRESHOLD,
                require_evalue_promote=True,
                baseline_receipt=base_rcpt,
                evaluator=_win_eval,
                candidate_after_texts=(f"# Builder Role\nCandidate variant {label}.\n",),
                candidate_target_paths=("pcp/roles/builder.md",),
                candidate_paired_samples=(_paired_observations(35, cand_quality=0.95),),
            )
        )
        assert captured_voters, f"expected debias_communication_graph call for {label}"
        return res.receipts[0], captured_voters[-1]

    # 1. Missing key + no_jev=True + jev_judge=None -> deterministic_fallback only
    _, voters_fb = _run_case("no_jev", no_jev=True, jev_judge=None)
    assert all(v.model_family != "jev_system1" for v in voters_fb)
    assert all(v.voter_id != "jev_scorer" for v in voters_fb)
    assert any(
        v.voter_id == "deterministic_fallback" and v.model_family == "deterministic_fallback"
        for v in voters_fb
    )

    # 2. Injected proceed judge -> PROMOTE with jev_system1 voter
    rcpt_ok, voters_ok = _run_case(
        "proceed",
        jev_judge=lambda _s: {
            "verdict": "proceed",
            "covers_goal": True,
            "missing_safety_gate": False,
        },
    )
    assert rcpt_ok.verdict == "PROMOTE", rcpt_ok.reason
    assert any(v.model_family == "jev_system1" for v in voters_ok)

    # 3. Injected hold judge -> REJECT with jev_verdict_fail and pre_vote == REJECT
    rcpt_hold, voters_hold = _run_case(
        "hold",
        jev_judge=lambda _s: {
            "verdict": "hold",
            "covers_goal": False,
            "missing_safety_gate": True,
        },
    )
    assert rcpt_hold.verdict == "REJECT", rcpt_hold.reason
    assert "jev_verdict_fail" in rcpt_hold.reason
    assert any(v.model_family == "jev_system1" and v.pre_vote == "REJECT" for v in voters_hold)

    # 4. Injected cannot-tell judge -> DEFER with jev_verdict_cannot_tell_hold
    rcpt_ct, _ = _run_case(
        "cannot_tell",
        jev_judge=lambda _s: {"verdict": "cannot-tell", "covers_goal": None},
    )
    assert rcpt_ct.verdict == "DEFER", rcpt_ct.reason
    assert "jev_verdict_cannot_tell_hold" in rcpt_ct.reason

    # 5. Raising judge -> DEFER, jev_unavailable, deterministic_fallback voter only
    def _boom(_s: Any) -> dict[str, Any]:
        raise RuntimeError("judge_timeout")

    rcpt_err, voters_err = _run_case("raising", jev_judge=_boom)
    assert rcpt_err.verdict == "DEFER", rcpt_err.reason
    assert rcpt_err.jev_evidence_class == "jev_unavailable"
    assert all(v.model_family != "jev_system1" for v in voters_err)
    assert all(v.voter_id != "jev_scorer" for v in voters_err)
    assert any(
        v.voter_id == "deterministic_fallback" and v.model_family == "deterministic_fallback"
        for v in voters_err
    )


def test_wave_compiler_never_stamps_empty_squad_firewall_verified(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """_bind_lane_to_squad only marks firewall_verified=True with a receipt."""
    from types import SimpleNamespace

    import fractalpus.squads as squads_mod
    from fractalpus.architect.wave_compiler import _bind_lane_to_squad

    common: dict[str, Any] = {
        "root": tmp_path,
        "lane_slot": "lane_01",
        "lane_title": "Implement parser fix",
        "lane_files": ["pkg/parser.py"],
        "owned_globs": ["pkg/parser.py"],
        "signals": [],
        "repo_stack": ["python"],
        "archetypes": [],
        "infer_fn": None,
        "discover_fn": None,
    }

    # Path A: match_lane_to_speciated_squad
    monkeypatch.setattr(
        squads_mod,
        "match_lane_to_speciated_squad",
        lambda *a, **kw: {
            "squad_id": "s1",
            "firewall_allowed": True,
            "firewall_receipt_sha256": "abc",
        },
        raising=False,
    )
    assert _bind_lane_to_squad(**common)["firewall_verified"] is True

    monkeypatch.setattr(
        squads_mod,
        "match_lane_to_speciated_squad",
        lambda *a, **kw: {
            "squad_id": "s1",
            "firewall_allowed": True,
            "firewall_receipt_sha256": "",
        },
        raising=False,
    )
    assert _bind_lane_to_squad(**common)["firewall_verified"] is False

    # Path B: match raises -> resolve_squad_for_task
    def _raise(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(squads_mod, "match_lane_to_speciated_squad", _raise, raising=False)
    monkeypatch.setattr(
        squads_mod,
        "resolve_squad_for_task",
        lambda *a, **kw: SimpleNamespace(
            squad_id="bp1", role="implementer", domain="core", instructions_delta="x"
        ),
        raising=False,
    )
    assert _bind_lane_to_squad(**common)["firewall_verified"] is False

    monkeypatch.setattr(
        squads_mod,
        "resolve_squad_for_task",
        lambda *a, **kw: SimpleNamespace(
            squad_id="bp1",
            role="implementer",
            domain="core",
            instructions_delta="x",
            firewall_receipt_sha256="abc",
        ),
        raising=False,
    )
    assert _bind_lane_to_squad(**common)["firewall_verified"] is True

    # Path C: both raise -> specialization_fallback unverified
    monkeypatch.setattr(squads_mod, "resolve_squad_for_task", _raise, raising=False)
    fallback = _bind_lane_to_squad(**common)
    assert fallback["firewall_verified"] is False
    assert fallback["source"] == "specialization_fallback"
    assert fallback["firewall_reason"] == "empty_synthesized_fallback_squad"
