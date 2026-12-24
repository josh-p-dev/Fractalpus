"""Comprehensive anti-theater & empirical evaluation tests for Living RSI (W1)."""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

import pytest

# Ensure worktree shadows any external editable install.
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path or sys.path[0] != str(REPO_ROOT):
    sys.path.insert(0, str(REPO_ROOT))


# ---------------------------------------------------------------------------
# 1. Anti-theater DR-OPE replay & batch evaluation (policy_mutator.py)
# ---------------------------------------------------------------------------


class TestPolicyMutatorEmpiricalDR:
    def test_replay_fails_closed_without_empirical_fields(self) -> None:
        from fractalpus.rsi.policy_mutator import (
            PolicyMutator,
            PolicySurface,
            ReplayOutcome,
            replay_policy_on_trace,
        )

        prog = PolicyMutator().default_baselines()[PolicySurface.WATCH_BACKOFF]
        synthetic_trace = {
            "trace_id": "synth-1",
            "stall_seconds": 30.0,
            "retry_count": 2,
            "compactions": 0,
        }
        outcome = replay_policy_on_trace(prog, synthetic_trace)
        assert isinstance(outcome, ReplayOutcome)
        assert isinstance(outcome, tuple)
        q, c, ok = outcome
        assert (q, c, ok) == (0.0, 1.0, False)
        assert outcome.empirical_available is False
        assert outcome.dr_value is None
        assert outcome.ess == 0.0
        assert outcome.reason == "missing_empirical_outcome_fields"
        d = outcome.to_dict()
        assert d["empirical_available"] is False
        assert d["dr_value"] is None

    def test_replay_empirical_trace_with_dr_ope(self) -> None:
        from fractalpus.rsi.policy_mutator import (
            PolicyMutator,
            PolicySurface,
            replay_policy_on_trace,
        )

        prog = PolicyMutator().default_baselines()[PolicySurface.WATCH_BACKOFF]
        # Pass a lightweight runner so test focuses on DR-OPE math deterministically.
        trace = {
            "trace_id": "emp-1",
            "stall_seconds": 30.0,
            "retry_count": 1,
            "compactions": 0,
            "action": "60.0",
            "reward": 0.85,
            "propensity": 0.5,
            "outcome_pred": 0.6,
        }
        outcome = replay_policy_on_trace(
            prog,
            trace,
            runner=lambda _src, _fn, _args, timeout_s=2.0: 60.0,
        )
        assert outcome.empirical_available is True
        assert outcome.dr_value is not None
        assert outcome.ess > 0.0
        assert 0.0 <= outcome.clipping_rate <= 1.0

    def test_evaluate_policy_dr_ope_empty_and_missing_fail_closed(self) -> None:
        from fractalpus.rsi.policy_mutator import (
            PolicyMutator,
            PolicySurface,
            evaluate_policy_dr_ope,
        )

        prog = PolicyMutator().default_baselines()[PolicySurface.WATCH_BACKOFF]

        empty_res = evaluate_policy_dr_ope(prog, [])
        assert empty_res["empirical_available"] is False
        assert empty_res["n_traces"] == 0
        assert empty_res["dr"] is None

        missing_res = evaluate_policy_dr_ope(
            prog,
            [{"trace_id": "no-fields", "stall_seconds": 10.0, "retry_count": 0}],
        )
        assert missing_res["empirical_available"] is False
        assert missing_res["dr"] is None

    def test_evaluate_policy_dr_ope_multi_trace_and_baseline_delta(self) -> None:
        from fractalpus.rsi.policy_mutator import (
            PolicyMutator,
            PolicySurface,
            evaluate_policy_dr_ope,
        )

        mutator = PolicyMutator()
        base = mutator.default_baselines()[PolicySurface.WATCH_BACKOFF]
        cand = mutator.mutate(base, seed=7, step=1)[0]
        traces = [
            {
                "trace_id": f"tr-{i}",
                "stall_seconds": 30.0 + i,
                "retry_count": i % 3,
                "compactions": 0,
                "action": "30.0" if i % 2 == 0 else "60.0",
                "reward": 0.9 if i % 2 == 0 else 0.2,
                "propensity": 0.5,
                "outcome_pred": 0.5,
            }
            for i in range(12)
        ]
        res = evaluate_policy_dr_ope(
            cand,
            traces,
            baseline_program=base,
            min_ess=1.0,
            runner=lambda _src, _fn, _args, timeout_s=2.0: 30.0,
        )
        assert res["empirical_available"] is True
        assert res["n_traces"] == 12
        assert isinstance(res["dr"], float)
        assert res["ess"] > 0.0
        assert 0.0 <= res["clipping_rate"] <= 1.0
        assert "baseline_dr" in res and isinstance(res["baseline_dr"], float)
        assert "delta" in res and res["delta"] == pytest.approx(res["dr"] - res["baseline_dr"])


# ---------------------------------------------------------------------------
# 2. Subprocess timeout sandbox & AST hygiene (policy_mutator.py)
# ---------------------------------------------------------------------------


class TestPolicyMutatorSubprocessSandbox:
    def test_zero_in_process_exec_calls_in_ast(self) -> None:
        src_path = REPO_ROOT / "fractalpus" / "rsi" / "policy_mutator.py"
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
        exec_calls = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "exec"
        ]
        assert exec_calls == [], f"Found forbidden in-process exec() calls at lines: {exec_calls}"

    def test_minimal_subprocess_env_drops_secrets(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from fractalpus.rsi.policy_mutator import _minimal_subprocess_env

        monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-value")
        monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret_value")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "ant-secret-value")
        env = _minimal_subprocess_env()
        for forbidden in ("OPENAI_API_KEY", "GITHUB_TOKEN", "ANTHROPIC_API_KEY"):
            assert forbidden not in env
        assert "PATH" in env

    def test_compile_sandboxed_executes_in_isolated_subprocess(self) -> None:
        from fractalpus.rsi.policy_mutator import PolicyMutator, PolicySurface

        mutator = PolicyMutator()
        prog = mutator.default_baselines()[PolicySurface.WATCH_BACKOFF]
        fn = mutator.compile_sandboxed(prog, timeout_s=5.0)
        result = fn(30.0, 1, 0)
        assert isinstance(result, (int, float))
        assert result >= 0.0

    def test_run_policy_in_subprocess_enforces_timeout(self) -> None:
        from fractalpus.rsi.policy_mutator import run_policy_in_subprocess

        slow_src = "def spin():\n    return 9 ** 9 ** 9\n"
        with pytest.raises(TimeoutError):
            run_policy_in_subprocess(slow_src, "spin", (), timeout_s=0.4)

    def test_run_policy_in_subprocess_blocks_dunder_escape(self) -> None:
        from fractalpus.rsi.policy_mutator import run_policy_in_subprocess

        evil_src = "def evil():\n    return ().__class__.__base__.__subclasses__()\n"
        with pytest.raises(ValueError):
            run_policy_in_subprocess(evil_src, "evil", ())

    @pytest.mark.parametrize(
        "bad_src",
        [
            "import os\ndef f(x):\n    return x\n",
            "def f(x):\n    return exec('1')\n",
            "def f(x):\n    while x > 0:\n        x -= 1\n    return x\n",
        ],
    )
    def test_ast_rejects_forbidden_constructs(self, bad_src: str) -> None:
        from fractalpus.rsi.policy_mutator import validate_policy_ast

        ok, _reason, _nodes = validate_policy_ast(bad_src, "f")
        assert ok is False


# ---------------------------------------------------------------------------
# 3. TelemetryMiner: parse error tracking, multi-conversation sum, no hardcoded repo
# ---------------------------------------------------------------------------


class TestTelemetryMinerEmpiricalFixes:
    def test_no_hardcoded_private_repo_literal_in_source(self) -> None:
        src = (REPO_ROOT / "fractalpus" / "rsi" / "telemetry_miner.py").read_text(encoding="utf-8")
        assert "josh-p-dev/Fractalpus" not in src

    def test_json_parse_errors_tracked(self, tmp_path: Path) -> None:
        from fractalpus.rsi.telemetry_miner import TelemetryMiner

        run_dir = tmp_path / "run_bad"
        run_dir.mkdir()
        (run_dir / "DONE.json").write_text("{corrupt json", encoding="utf-8")
        (run_dir / "TELEMETRY.json").write_text("[1, 2, 3]", encoding="utf-8")

        miner = TelemetryMiner(repo_root=tmp_path)
        bundle = miner.mine_run_dirs([run_dir])
        assert bundle.parse_errors > 0
        assert len(bundle.parse_error_samples) > 0
        assert bundle.parse_errors == miner.parse_errors

        roundtrip = type(bundle).from_dict(bundle.to_dict())
        assert roundtrip.parse_errors == bundle.parse_errors
        assert roundtrip.parse_error_samples == bundle.parse_error_samples

    def test_multi_conversation_aggregation_sums_all_entries(self, tmp_path: Path) -> None:
        from fractalpus.rsi.telemetry_miner import TelemetryMiner

        run_dir = tmp_path / "run_multi"
        run_dir.mkdir()
        (run_dir / "DONE.json").write_text(
            json.dumps({"run_id": "run-multi-1", "wave": "w99", "status": "completed"}),
            encoding="utf-8",
        )
        (run_dir / "manifest_telemetry_1.json").write_text(
            json.dumps(
                {
                    "conversations": [
                        {
                            "conversation_id": "conv-1",
                            "steps": 10,
                            "ops_steps": 3,
                            "strategy_steps": 7,
                            "compactions": 1,
                        },
                        {
                            "conversation_id": "conv-2",
                            "steps": 15,
                            "ops_steps": 5,
                            "strategy_steps": 10,
                            "compactions": 2,
                        },
                        {
                            "conversation_id": "conv-3",
                            "steps": 5,
                            "ops_steps": 2,
                            "strategy_steps": 3,
                            "compactions": 0,
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )

        miner = TelemetryMiner(repo_root=tmp_path)
        bundle = miner.mine_run_dirs([run_dir])
        assert len(bundle.records) == 1
        rec = bundle.records[0]
        assert rec.steps == 30
        assert rec.ops_steps == 10
        assert rec.strategy_steps == 20
        assert rec.compactions == 3


# ---------------------------------------------------------------------------
# 4. AdaptiveAnomalyDetector warmup fail-closed + ProposalSynthesizer dedup/TTL
# ---------------------------------------------------------------------------


class TestAnomalyAndSynthesisFixes:
    def test_zero_sample_warmup_fails_closed_even_after_time_elapses(self) -> None:
        from fractalpus.rsi.anomaly_and_synthesis import AdaptiveAnomalyDetector

        now_val = [1000.0]
        detector = AdaptiveAnomalyDetector(
            warmup_min_samples=5,
            warmup_min_seconds=10.0,
            min_count_floor=1,
            window_seconds=60.0,
            cooldown_seconds=0.0,
            clock=lambda: now_val[0],
        )
        # Advance well past warmup_min_seconds with 0 samples.
        now_val[0] = 5000.0
        assert detector.status()["warmup_complete"] is False
        assert detector.observe("err_spike", timestamp=now_val[0], value=100.0) is None

    def test_adaptive_z_score_triggers_after_warmup(self) -> None:
        from fractalpus.rsi.anomaly_and_synthesis import AdaptiveAnomalyDetector

        detector = AdaptiveAnomalyDetector(
            warmup_min_samples=5,
            warmup_min_seconds=0.0,
            min_count_floor=1,
            window_seconds=60.0,
            cooldown_seconds=0.0,
            adaptive_z_threshold=3.0,
        )
        for i in range(6):
            detector.record_baseline_sample("latency_spike", 1.0 + (i % 2), timestamp=100.0 + i)
        assert detector.status()["warmup_complete"] is True
        events = [detector.observe("latency_spike", timestamp=200.0 + i * 0.1) for i in range(10)]
        triggered = [ev for ev in events if ev is not None]
        assert triggered
        assert triggered[0].baseline_mode == "adaptive"

    def test_proposal_synthesizer_dedup_and_ttl_expiry(self, tmp_path: Path) -> None:
        from fractalpus.rsi.anomaly_and_synthesis import ProposalSynthesizer

        synth = ProposalSynthesizer(tmp_path, ttl_seconds=60.0)
        anomaly = {
            "event_type": "stall_burst",
            "baseline_mode": "adaptive",
            "observed_value": 15.0,
            "threshold": 5.0,
        }
        p1 = synth.synthesize("watch_backoff", anomaly, recommendation="raise backoff")
        p2 = synth.synthesize("watch_backoff", anomaly, recommendation="raise backoff")
        assert p1 == p2

        # Separate proposal with tiny TTL expires quickly.
        p_exp = synth.synthesize(
            "retry_escalation",
            {"event_type": "retry_burst", "baseline_mode": "adaptive", "observed_value": 9.0, "threshold": 3.0},
            recommendation="cap retries",
            ttl_seconds=0.05,
        )
        assert p_exp.exists()
        time.sleep(0.1)

        active = synth.list_proposals(include_expired=False)
        all_props = synth.list_proposals(include_expired=True)
        assert len(all_props) >= len(active) + 1
        assert all(item.get("symbol") != "retry_escalation" for item in active)

        removed = synth.prune_expired()
        assert removed >= 1
        assert not p_exp.exists()
        assert p1.exists()


# ---------------------------------------------------------------------------
# 5. fractalpus/rsi/loop.py immutable rails & SHA-256 baseline/candidate
# ---------------------------------------------------------------------------


class TestRSILoopFixes:
    def test_legacy_meta_rsi_loop_deleted(self) -> None:
        assert not (REPO_ROOT / "fractalpus" / "meta_rsi_loop.py").exists()

    def test_check_mutation_allowed_raises_on_immutable_path(self) -> None:
        from fractalpus.rsi.immutable_rails import ImmutableRailViolation
        from fractalpus.rsi.loop import MetaRSIConfig, MetaRSILoop

        loop = MetaRSILoop(baseline_policy={"k": 1}, config=MetaRSIConfig(cycle_id="imm-1"))
        with pytest.raises(ImmutableRailViolation):
            loop.check_mutation_allowed(["hooks/guard_universal_safety.py"])

    def test_run_cycle_fails_closed_on_immutable_target(self, tmp_path: Path) -> None:
        from fractalpus.rsi.loop import MetaRSIConfig, MetaRSILoop, compute_policy_sha256

        baseline = {"k": 1, "mode": "safe"}
        cfg = MetaRSIConfig(
            cycle_id="imm-cycle",
            auto_merge=False,
            target_paths=("hooks/guard_universal_safety.py",),
        )
        loop = MetaRSILoop(baseline_policy=baseline, config=cfg, ops_dir=tmp_path)
        report = loop.run_cycle(
            [{"id": "s1", "delta": 0.5, "passed": True}],
            baseline_score=0.5,
            observations=[0.5, 0.5, 0.5],
        )
        assert report.rollback_trigger is True
        assert "immutable_rail" in report.rollback_reason
        assert report.baseline_sha256 == compute_policy_sha256(baseline)
        if report.proposal_packet is not None:
            assert report.proposal_packet.status == "REJECTED_IMMUTABLE"
            assert report.proposal_packet.baseline_sha256 == compute_policy_sha256(baseline)

    def test_baseline_and_candidate_hashes_consistent(self) -> None:
        from fractalpus.rsi.loop import compute_policy_sha256

        b1 = {"alpha": 0.1, "beta": 2}
        b2 = {"beta": 2, "alpha": 0.1}
        cand = {"alpha": 0.2, "beta": 2}
        assert compute_policy_sha256(b1) == compute_policy_sha256(b2)
        assert compute_policy_sha256(b1) != compute_policy_sha256(cand)


# ---------------------------------------------------------------------------
# 6. fractalpus/rsi/daemon.py dynamic expiry, disjoint split, persistent archive
# ---------------------------------------------------------------------------


class TestRSIDaemonFixes:
    def test_no_hardcoded_expires_after_wave_w20_in_source(self) -> None:
        src = (REPO_ROOT / "fractalpus" / "rsi" / "daemon.py").read_text(encoding="utf-8")
        assert "expires_after_wave=w20" not in src

    def test_dynamic_wave_expiry_clause(self) -> None:
        from fractalpus.rsi.daemon import _expiry_clause

        clause = _expiry_clause(current_wave=30, ttl_waves=4)
        assert clause == "expires_after_wave=w34"

        utc_clause = _expiry_clause(current_wave=None, ttl_waves=4, ttl_days=14)
        assert "expires_at_utc=" in utc_clause
        assert "ttl_days=14" in utc_clause

    def test_disjoint_split_and_insufficient_records_inconclusive(self, tmp_path: Path) -> None:
        from fractalpus.rsi.daemon import ShadowRSIDaemon, _split_train_holdout
        from fractalpus.rsi.telemetry_miner import SanitizedTraceRecord, TraceBundle

        def _rec(idx: int) -> SanitizedTraceRecord:
            return SanitizedTraceRecord(
                trace_id=f"tr-{idx}",
                wave="w30",
                level="L3",
                role="worker",
                model_tier="helium-low",
                steps=10 + idx,
                ops_steps=2,
                strategy_steps=8 + idx,
                compactions=0,
                ci_passed=1,
                ci_failed=0,
                duration_s=10.0,
                status="completed",
                pr_merged=True,
                mast_tags=(),
                stall_seconds=5.0,
                retry_count=1,
                gear="normal",
                budget_utilization=0.5,
            )

        records = [_rec(i) for i in range(10)]
        train, holdout, info = _split_train_holdout(records, seed=42, holdout_fraction=0.35)
        assert info["disjoint"] is True
        assert set(info["train_ids"]).isdisjoint(set(info["holdout_ids"]))
        assert len(train) + len(holdout) == 10
        assert len(train) >= 1 and len(holdout) >= 1

        # len(records) < 2 must fail closed without promoting.
        one_bundle = TraceBundle(
            bundle_id="single-rec",
            source_run_ids=("r1",),
            records=(_rec(0),),
            bottlenecks=(),
            created_utc="2026-12-24T00:00:00Z",
            sanitized=True,
        )
        daemon = ShadowRSIDaemon()
        report = daemon.run_cycle(
            one_bundle,
            generations=1,
            seed=42,
            current_wave=30,
            ttl_waves=3,
            output_dir=tmp_path / "one_rec",
        )
        assert report.promoted_count == 0
        for prop in report.proposals:
            assert prop.verdict == "INCONCLUSIVE"
            assert "expires_after_wave=w33" in prop.reason_and_expiry

    def test_persistent_archive_round_trip(self, tmp_path: Path) -> None:
        from fractalpus.rsi.daemon import ShadowRSIDaemon
        from fractalpus.rsi.telemetry_miner import SanitizedTraceRecord, TraceBundle

        records = tuple(
            SanitizedTraceRecord(
                trace_id=f"tr-{i}",
                wave="w30",
                level="L3",
                role="worker",
                model_tier="helium-low",
                steps=10 + i,
                ops_steps=2,
                strategy_steps=8 + i,
                compactions=0,
                ci_passed=1,
                ci_failed=0,
                duration_s=10.0,
                status="completed",
                pr_merged=True,
                mast_tags=(),
                stall_seconds=5.0,
                retry_count=1,
                gear="normal",
                budget_utilization=0.5,
            )
            for i in range(6)
        )
        bundle = TraceBundle(
            bundle_id="archive-rt",
            source_run_ids=("r1",),
            records=records,
            bottlenecks=(),
            created_utc="2026-12-24T00:00:00Z",
            sanitized=True,
        )
        out_dir = tmp_path / "daemon_arch"
        archive_path = out_dir / "map_elites_archive.json"
        daemon = ShadowRSIDaemon()
        daemon.run_cycle(bundle, generations=1, seed=42, output_dir=out_dir, archive_path=archive_path)
        assert archive_path.is_file()
        data = json.loads(archive_path.read_text(encoding="utf-8"))
        assert isinstance(data, dict)
        # Re-run loading existing archive cleanly.
        report2 = daemon.run_cycle(bundle, generations=1, seed=42, output_dir=out_dir, archive_path=archive_path)
        assert report2.archive_occupancy is not None
        assert report2.promoted_count == 0  # non-empirical records must never promote!

    def test_plain_tuple_outcome_is_not_empirical(self) -> None:
        from fractalpus.rsi.daemon import _is_empirical_outcome

        assert _is_empirical_outcome((1.0, 0.0, True)) is False


# ---------------------------------------------------------------------------
# 7. fractalpus/rsi/experiment.py fail-closed CLI + anytime_scientist --self-test
# ---------------------------------------------------------------------------


class TestExperimentCLI:
    def test_experiment_scientist_without_args_exits_2(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "fractalpus.experiment_scientist"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 2

    def test_experiment_scientist_baseline_without_candidate_exits_2(self, tmp_path: Path) -> None:
        base_file = tmp_path / "base.json"
        base_file.write_text(json.dumps([0.5, 0.6]), encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, "-m", "fractalpus.experiment_scientist", "--baseline", str(base_file)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 2

    def test_anytime_scientist_self_test_exits_0(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "fractalpus.anytime_scientist", "--self-test"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0
        assert "anytime_scientist self-test PASSED" in proc.stdout


# ---------------------------------------------------------------------------
# 8. fractalpus/self_host_dogfood.py decoupled + real empirical stage
# ---------------------------------------------------------------------------


class TestDogfoodDecoupled:
    def test_zero_references_to_closed_loop_org_benchmark(self) -> None:
        src = (REPO_ROOT / "fractalpus" / "self_host_dogfood.py").read_text(encoding="utf-8")
        assert "closed_loop_org_benchmark" not in src

    def test_run_stage_rsi_empirical_checks_honest(self, tmp_path: Path) -> None:
        from fractalpus.self_host_dogfood import _run_stage_rsi_empirical_checks

        ops_dir = tmp_path / "ops"
        ops_dir.mkdir()
        receipt = _run_stage_rsi_empirical_checks(REPO_ROOT, ops_dir, live_mode=False)
        assert receipt.engine_id == "rsi_empirical_checks"
        assert receipt.status == "ok"
        assert receipt.evidence_class == "synthetic_smoke"
        assert receipt.live_verified is False
        assert receipt.metrics["miner_ok"] is True
        assert receipt.metrics["warmup_fail_closed_ok"] is True
        assert receipt.metrics["ast_validation_ok"] is True
        assert receipt.metrics["dr_ope_fail_closed_ok"] is True
        assert receipt.metrics["immutable_rails_checked"] is True
        assert receipt.metrics["immutable_rails_blocked_ok"] is True


# ---------------------------------------------------------------------------
# 9. Circular import fix & implicit namespace package
# ---------------------------------------------------------------------------


class TestBenchmarkCircularImportFix:
    def test_no_benchmarks_rsi_init_py(self) -> None:
        assert not (REPO_ROOT / "benchmarks" / "rsi" / "__init__.py").exists()

    @pytest.mark.parametrize(
        "stmt",
        [
            "import benchmarks.rsi.autocurriculum; import benchmarks.rsi.coevolution_forge",
            "import benchmarks.rsi.coevolution_forge; import benchmarks.rsi.autocurriculum",
        ],
    )
    def test_both_import_orders_succeed(self, stmt: str) -> None:
        proc = subprocess.run(
            [sys.executable, "-c", stmt],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"


# ---------------------------------------------------------------------------
# 10. Shim hygiene checks
# ---------------------------------------------------------------------------


class TestShimHygiene:
    @pytest.mark.parametrize(
        ("rel_path", "max_lines"),
        [
            ("fractalpus/shadow_rsi_daemon.py", 25),
            ("fractalpus/anytime_scientist.py", 25),
            ("fractalpus/experiment_scientist.py", 25),
            ("fractalpus/closed_loop_org_benchmark.py", 15),
            ("fractalpus/coevolution_forge.py", 15),
            ("fractalpus/autocurriculum.py", 15),
        ],
    )
    def test_shim_line_count_and_marker(self, rel_path: str, max_lines: int) -> None:
        path = REPO_ROOT / rel_path
        assert path.is_file(), f"Missing shim: {rel_path}"
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        assert len(lines) < max_lines, f"{rel_path} has {len(lines)} lines (must be < {max_lines})"
        assert "# WAVE2-DELETE-SHIM" in text, f"{rel_path} missing # WAVE2-DELETE-SHIM marker"
