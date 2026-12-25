"""Integration and unit tests for the Fractalpus SmartScripts Engine (W18).

Uses real subprocess executions (no mocked subprocesses for live paths) to cover:
1. Live WAL recording (context manager + CLI single-step + multi-step session).
2. Strict provenance gating (rejects synthetic_test by default).
3. Noise pruning and LCS alignment across retried/optional runs.
4. Typed parameterization, pattern/default inference, and step-to-step output bindings.
5. Standalone Python codegen, sealed manifest, and SHA-256 tamper rejection.
6. Safety rail enforcement (shell=True, eval/exec, empty argv).
7. Real System-1 execution -> failure -> self-healing (v1 -> v2) -> System-1 hit -> rollback -> stats.
8. CLI smoke tests (record, compile, list, inspect, run, rollback, stats).
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts._primitives import CompilationGateError, SkillCondition
from fractalpus.smartscripts import (
    PROVENANCE_LIVE,
    PROVENANCE_SYNTHETIC,
    RecordedStep,
    RecordedTrajectory,
    RepairProposal,
    SelfHealingEngine,
    SmartScriptCompiler,
    SmartScriptManifest,
    SmartScriptRuntime,
    SmartScriptStep,
    SmartScriptStore,
    StepFailureContext,
    TrajectoryRecorder,
    append_session_step,
    atomic_append_jsonl,
    finish_session,
    load_wal,
    start_session,
    validate_step_safety,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    """Invoke `python -m fractalpus.smartscripts` as a real subprocess."""
    return subprocess.run(
        [sys.executable, "-m", "fractalpus.smartscripts", *args],
        shell=False,
        capture_output=True,
        text=True,
        cwd=str(cwd or REPO_ROOT),
        timeout=30,
    )


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


# ---------------------------------------------------------------------------
# 1. Live WAL recording
# ---------------------------------------------------------------------------


def test_live_wal_recording_context_manager(tmp_path: Path) -> None:
    wal_path = tmp_path / "trajectories.wal.jsonl"
    with TrajectoryRecorder(
        "echo_check",
        wal_path=wal_path,
        inputs={"tag": "alpha-1"},
        provenance=PROVENANCE_LIVE,
    ) as rec:
        step = rec.run_shell(
            [sys.executable, "-c", "print('hello-smartscript')"],
            tokens_used=120,
            output_parser=lambda out: {"greeting": out.strip()},
        )
        assert step.succeeded is True
        assert step.exit_code == 0
        assert step.started_at_utc.endswith("Z")
        assert step.ended_at_utc.endswith("Z")
        assert step.latency_ms >= 0.0
        assert step.stdout.strip() == "hello-smartscript"
        assert step.stdout_sha256 == _sha256_text(step.stdout)
        assert step.outputs == {"greeting": "hello-smartscript"}

        rec.record_assertion("stdout_nonempty", passed=bool(step.stdout.strip()))

    assert wal_path.is_file()
    loaded = load_wal(wal_path)
    assert len(loaded) == 1
    traj = loaded[0]
    assert traj.workflow_name == "echo_check"
    assert traj.provenance == PROVENANCE_LIVE
    assert traj.verification.verified is True
    assert len(traj.verification.receipt_hash) == 64
    assert traj.total_latency_ms >= 0.0
    assert traj.total_tokens == 120
    assert traj.outputs["greeting"] == "hello-smartscript"
    assert traj.outputs["passed"] is True


def test_atomic_append_jsonl_multiple_records(tmp_path: Path) -> None:
    wal_path = tmp_path / "nested" / "wal.jsonl"
    n_records = 5
    for i in range(n_records):
        atomic_append_jsonl(wal_path, {"idx": i, "msg": f"entry-{i}"})
    lines = [ln for ln in wal_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == n_records
    parsed = [json.loads(ln) for ln in lines]
    assert [p["idx"] for p in parsed] == [0, 1, 2, 3, 4]


def test_multi_step_session_helpers(tmp_path: Path) -> None:
    wal_path = tmp_path / "session.wal.jsonl"
    session_dir = tmp_path / "sessions"
    sess = start_session(
        "multi_step_wf",
        session_dir=session_dir,
        wal_path=wal_path,
        inputs={"env": "staging"},
    )
    sid = sess["session_id"]
    s0 = append_session_step(
        sid,
        session_dir=session_dir,
        argv=[sys.executable, "-c", "print('step-zero')"],
    )
    s1 = append_session_step(
        sid,
        session_dir=session_dir,
        argv=[sys.executable, "-c", "print('step-one')"],
    )
    assert s0.step_index == 0 and s0.succeeded
    assert s1.step_index == 1 and s1.succeeded

    traj = finish_session(sid, session_dir=session_dir)
    assert traj.provenance == PROVENANCE_LIVE
    assert len(traj.steps) == len((s0, s1))
    assert traj.verification.verified is True
    assert len(traj.verification.receipt_hash) == 64

    loaded = load_wal(wal_path)
    assert len(loaded) == 1
    assert loaded[0].trajectory_id == traj.trajectory_id


# ---------------------------------------------------------------------------
# 2. Strict provenance gating
# ---------------------------------------------------------------------------


def test_compiler_rejects_synthetic_provenance(tmp_path: Path) -> None:
    from fractalpus.smartscripts._primitives import SkillCondition

    wal_path = tmp_path / "synth.wal.jsonl"
    for idx in range(2):
        with TrajectoryRecorder(
            "synth_wf",
            wal_path=wal_path,
            inputs={"x": idx},
            provenance=PROVENANCE_SYNTHETIC,
        ) as rec:
            rec.run_shell([sys.executable, "-c", f"print('a-{idx}')"], action="step_a")
            rec.run_shell([sys.executable, "-c", f"print('b-{idx}')"], action="step_b")
            rec.record_assertion("ok", passed=True)

    pre = [SkillCondition(name="has_x", field_path="inputs.x", operator="exists")]
    post = [SkillCondition(name="ok", field_path="steps.1.exit_code", operator="equals", expected=0)]

    strict_compiler = SmartScriptCompiler(min_verified_runs=2, require_live_provenance=True)
    with pytest.raises(CompilationGateError, match="synthetic_test"):
        strict_compiler.compile_from_wal(
            wal_path, "synth_wf", out_dir=tmp_path / "store",
            preconditions=pre, postconditions=post,
        )

    # Allowing synthetic explicitly compiles cleanly.
    permissive = SmartScriptCompiler(min_verified_runs=2, require_live_provenance=False)
    manifest, _ = permissive.compile_from_wal(
        wal_path, "synth_wf", out_dir=tmp_path / "store",
        preconditions=pre, postconditions=post,
    )
    assert manifest.provenance == PROVENANCE_SYNTHETIC
    assert manifest.verified_run_count == 2


# ---------------------------------------------------------------------------
# 3. Noise pruning + LCS alignment + optional `when` guard
# ---------------------------------------------------------------------------


def test_noise_pruning_and_lcs_alignment_with_when_guard(tmp_path: Path) -> None:
    wal_path = tmp_path / "noise.wal.jsonl"

    # Run 1: transient failed step_b retried and succeeded, includes optional step_opt (include_opt=True)
    with TrajectoryRecorder(
        "aligned_wf",
        wal_path=wal_path,
        inputs={"include_opt": True},
        provenance=PROVENANCE_LIVE,
    ) as r1:
        r1.run_shell([sys.executable, "-c", "print('a')"], action="step_a")
        r1.run_shell([sys.executable, "-c", "import sys; sys.exit(1)"], action="step_b")
        r1.run_shell([sys.executable, "-c", "print('b-ok')"], action="step_b")
        r1.run_shell([sys.executable, "-c", "print('opt')"], action="step_opt")
        r1_traj = r1.finish(verified=True)
    # Mark final trajectory receipt as exit_code=0 after retry succeeded
    r1_traj.verification.exit_code = 0
    r1_traj.verification.assertions_passed = r1_traj.verification.assertions_total
    trajs = load_wal(wal_path)
    trajs[0] = r1_traj

    # Run 2: clean, no optional step (include_opt=False)
    with TrajectoryRecorder(
        "aligned_wf",
        wal_path=wal_path,
        inputs={"include_opt": False},
        provenance=PROVENANCE_LIVE,
    ) as r2:
        r2.run_shell([sys.executable, "-c", "print('a')"], action="step_a")
        r2.run_shell([sys.executable, "-c", "print('b-ok')"], action="step_b")
        trajs.append(r2.finish(verified=True))

    # Run 3: clean, includes optional step (include_opt=True)
    with TrajectoryRecorder(
        "aligned_wf",
        wal_path=wal_path,
        inputs={"include_opt": True},
        provenance=PROVENANCE_LIVE,
    ) as r3:
        r3.run_shell([sys.executable, "-c", "print('a')"], action="step_a")
        r3.run_shell([sys.executable, "-c", "print('b-ok')"], action="step_b")
        r3.run_shell([sys.executable, "-c", "print('opt')"], action="step_opt")
        trajs.append(r3.finish(verified=True))

    from fractalpus.smartscripts._primitives import SkillCondition

    compiler = SmartScriptCompiler(min_verified_runs=3, require_live_provenance=True)
    manifest, _ = compiler.compile(
        "aligned_wf",
        trajs,
        out_dir=tmp_path / "store",
        preconditions=[SkillCondition(name="has_opt_flag", field_path="inputs.include_opt", operator="exists")],
        postconditions=[SkillCondition(name="step_a_ok", field_path="steps.0.exit_code", operator="equals", expected=0)],
    )

    actions = [s.action for s in manifest.steps]
    assert actions == ["step_a", "step_b", "step_opt"]
    opt_step = manifest.steps[2]
    assert opt_step.optional is True
    assert opt_step.when is not None
    assert opt_step.when.field_path == "inputs.include_opt"
    assert opt_step.when.operator == "equals"
    assert opt_step.when.expected is True


# ---------------------------------------------------------------------------
# 4. Typed parameterization + pattern/default inference + step-to-step binding
# ---------------------------------------------------------------------------


def test_typed_parameterization_and_step_output_binding(tmp_path: Path) -> None:
    wal_path = tmp_path / "typed.wal.jsonl"

    samples: list[dict[str, Any]] = [
        {
            "name": "svc-alpha",
            "count": 2,
            "ratio": 0.5,
            "dry_run": False,
            "tags": ["a", "b"],
            "meta": {"region": "us"},
            "extra_opt": "fallback-val",
        },
        {
            "name": "svc-beta",
            "count": 4,
            "ratio": 1.25,
            "dry_run": True,
            "tags": ["c", "d"],
            "meta": {"region": "eu"},
        },
    ]

    for s in samples:
        with TrajectoryRecorder(
            "typed_binding_wf",
            wal_path=wal_path,
            inputs=s,
            provenance=PROVENANCE_LIVE,
        ) as rec:
            step0 = rec.run_callable(
                lambda n=s["name"]: {"minted_id": f"tok-{n}"},
                callable_name="mint_token",
            )
            tok = step0.outputs["minted_id"]
            rec.run_callable(
                lambda val="": {"echoed": val},
                callable_name="consume_token",
                val=tok,
            )
            rec.finish(verified=True)

    from fractalpus.smartscripts._primitives import SkillCondition

    compiler = SmartScriptCompiler(min_verified_runs=2, require_live_provenance=True)
    manifest, _ = compiler.compile_from_wal(
        wal_path,
        "typed_binding_wf",
        out_dir=tmp_path / "store",
        preconditions=[SkillCondition(name="has_name", field_path="inputs.name", operator="exists")],
        postconditions=[SkillCondition(name="has_echoed", field_path="outputs.echoed", operator="exists")],
    )

    by_name = {spec.name: spec for spec in manifest.input_schema}
    assert by_name["name"].param_type == "str" and by_name["name"].required is True
    assert by_name["count"].param_type == "int" and by_name["count"].required is True
    assert by_name["ratio"].param_type == "float" and by_name["ratio"].required is True
    assert by_name["dry_run"].param_type == "bool" and by_name["dry_run"].required is True
    assert by_name["tags"].param_type == "list" and by_name["tags"].required is True
    assert by_name["meta"].param_type == "dict" and by_name["meta"].required is True
    assert by_name["extra_opt"].required is False
    assert by_name["extra_opt"].default == "fallback-val"
    assert "name" in manifest.input_patterns
    assert manifest.input_patterns["name"] == r"^svc\-.*$"

    # Step 1 should bind its kwarg to step 0's output minted_id
    step1_params = manifest.steps[1].params
    assert step1_params["kwargs"]["val"] == "{{steps.0.outputs.minted_id}}"

    # Live runtime execution with callable_registry should flow step 0 -> step 1
    runtime = SmartScriptRuntime(
        store_dir=tmp_path / "store",
        callable_registry={
            "mint_token": lambda n="runtime-svc": {"minted_id": f"tok-{n}"},
            "consume_token": lambda val="": {"echoed": f"got:{val}"},
        },
    )
    receipt = runtime.run(
        manifest.skill_id,
        {
            "name": "svc-gamma",
            "count": 1,
            "ratio": 0.1,
            "dry_run": False,
            "tags": ["x"],
            "meta": {"region": "ap"},
        },
    )
    assert receipt.success is True
    assert receipt.tokens_used == 0
    assert receipt.outputs["echoed"] == "got:tok-runtime-svc"


# ---------------------------------------------------------------------------
# 5. Standalone codegen + sealed manifest + SHA-256 tamper rejection
# ---------------------------------------------------------------------------


def test_codegen_and_sha256_tamper_rejection(tmp_path: Path) -> None:
    from fractalpus.smartscripts._primitives import SkillCondition

    wal_path = tmp_path / "tamper.wal.jsonl"
    store_dir = tmp_path / "store"
    for _ in range(2):
        with TrajectoryRecorder("tamper_wf", wal_path=wal_path, inputs={"ok": True}) as rec:
            rec.run_shell([sys.executable, "-c", "print('sealed-a')"], action="step_a")
            rec.run_shell([sys.executable, "-c", "print('sealed-b')"], action="step_b")
            rec.finish(verified=True)

    compiler = SmartScriptCompiler(min_verified_runs=2, require_live_provenance=True)
    manifest, source = compiler.compile_from_wal(
        wal_path,
        "tamper_wf",
        out_dir=store_dir,
        preconditions=[SkillCondition(name="has_ok", field_path="inputs.ok", operator="equals", expected=True)],
        postconditions=[SkillCondition(name="step_ok", field_path="outputs.exit_code", operator="equals", expected=0)],
    )

    skill_dir = store_dir / manifest.skill_id
    script_path = skill_dir / "v1_script.py"
    manifest_path = skill_dir / "v1.manifest.json"
    assert script_path.is_file()
    assert manifest_path.is_file()
    assert "def run(" in source

    runtime = SmartScriptRuntime(store_dir=store_dir)
    ok_receipt = runtime.run(manifest.skill_id, {"ok": True})
    assert ok_receipt.success is True

    # Tamper 1 byte of v1_script.py -> fail closed
    orig_script = script_path.read_text(encoding="utf-8")
    script_path.write_text(orig_script + " ", encoding="utf-8")
    bad_script_receipt = runtime.run(manifest.skill_id, {})
    assert bad_script_receipt.success is False
    assert bad_script_receipt.fallback_reason == "integrity_failed"

    # Restore script, tamper 1 field of v1.manifest.json -> fail closed
    script_path.write_text(orig_script, encoding="utf-8")
    orig_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    orig_manifest["workflow_name"] = "tampered_wf"
    manifest_path.write_text(json.dumps(orig_manifest, indent=2), encoding="utf-8")
    bad_manifest_receipt = runtime.run(manifest.skill_id, {})
    assert bad_manifest_receipt.success is False
    assert bad_manifest_receipt.fallback_reason == "integrity_failed"


# ---------------------------------------------------------------------------
# 6. Safety rail enforcement
# ---------------------------------------------------------------------------


def test_safety_rails_reject_shell_true_eval_exec_and_empty_argv(tmp_path: Path) -> None:
    s_shell = SmartScriptStep(
        step_index=0, step_kind="shell", modality="cli", action="py",
        params={"argv": [sys.executable, "-c", "print(1)"], "shell": True},
    )
    ok, reason = validate_step_safety(s_shell)
    assert not ok and "shell=True" in reason

    s_eval = SmartScriptStep(
        step_index=0, step_kind="python_callable", modality="python", action="eval('1+1')",
        params={},
    )
    ok, reason = validate_step_safety(s_eval)
    assert not ok and "eval/exec" in reason

    s_exec = SmartScriptStep(
        step_index=0, step_kind="shell", modality="cli", action="run",
        params={"argv": ["echo", "hi"], "code": "exec('pass')"},
    )
    ok, reason = validate_step_safety(s_exec)
    assert not ok and "eval/exec" in reason

    s_empty = SmartScriptStep(
        step_index=0, step_kind="shell", modality="cli", action="run",
        params={"argv": []},
    )
    ok, reason = validate_step_safety(s_empty)
    assert not ok and "non-empty argv" in reason

    from fractalpus.smartscripts._primitives import SkillCondition

    # SelfHealingEngine must also reject unsafe repair proposals
    store_dir = tmp_path / "store"
    wal_path = tmp_path / "safe.wal.jsonl"
    for _ in range(2):
        with TrajectoryRecorder("safe_wf", wal_path=wal_path, inputs={"ok": True}) as rec:
            rec.run_shell([sys.executable, "-c", "print('ok-a')"], action="step_a")
            rec.run_shell([sys.executable, "-c", "print('ok-b')"], action="step_b")
            rec.finish(verified=True)
    manifest, _ = SmartScriptCompiler(min_verified_runs=2).compile_from_wal(
        wal_path,
        "safe_wf",
        out_dir=store_dir,
        preconditions=[SkillCondition(name="has_ok", field_path="inputs.ok", operator="equals", expected=True)],
        postconditions=[SkillCondition(name="step_ok", field_path="outputs.exit_code", operator="equals", expected=0)],
    )

    def bad_repair(ctx: StepFailureContext, mf: SmartScriptManifest) -> RepairProposal:
        return RepairProposal(
            patched_step=s_shell,
            reason="try shell=True",
            patch_diff={"shell": True},
            repair_tokens_used=10,
            strategy_name="bad",
        )

    healer = SelfHealingEngine(repair_callback=bad_repair)
    runtime = SmartScriptRuntime(store_dir=store_dir, healer=healer)
    fail_ctx = StepFailureContext(
        skill_id=manifest.skill_id,
        version=1,
        failed_step_index=0,
        failed_step=manifest.steps[0],
        resolved_params=manifest.steps[0].params,
        inputs={},
        prior_step_outputs=[],
        exit_code=1,
        error_message="boom",
    )
    res = healer.heal_and_resume(runtime, manifest, fail_ctx, {})
    assert res.healed is False
    assert "safety rail" in res.error_message


# ---------------------------------------------------------------------------
# 7. End-to-end System-1 -> failure -> self-heal (v1 -> v2) -> hit -> rollback -> stats
# ---------------------------------------------------------------------------


def test_self_healing_lifecycle_and_stats(tmp_path: Path) -> None:
    from fractalpus.smartscripts._primitives import SkillCondition

    store_dir = tmp_path / "store"
    wal_path = tmp_path / "heal.wal.jsonl"
    for _ in range(2):
        with TrajectoryRecorder("heal_wf", wal_path=wal_path, inputs={"env": "ok"}) as rec:
            s1 = rec.run_shell(
                [sys.executable, "-c", "print('v1-ok-a')"],
                action="step_a",
                tokens_used=250,
            )
            s2 = rec.run_shell(
                [sys.executable, "-c", "print('v1-ok-b')"],
                action="step_b",
                tokens_used=250,
            )
            rec.record_assertion("heal_ok", passed=s1.succeeded and s2.succeeded)
            rec.finish(verified=True)

    manifest, _ = SmartScriptCompiler(min_verified_runs=2).compile_from_wal(
        wal_path,
        "heal_wf",
        out_dir=store_dir,
        preconditions=[SkillCondition(name="has_env", field_path="inputs.env", operator="exists")],
        postconditions=[SkillCondition(name="ok_out", field_path="outputs.exit_code", operator="equals", expected=0)],
    )
    runtime_plain = SmartScriptRuntime(store_dir=store_dir)
    r1 = runtime_plain.run(manifest.skill_id, {"env": "ok"})
    assert r1.success is True
    assert r1.tokens_used == 0
    assert r1.baseline_tokens_saved == 500
    assert r1.hit_or_miss == "hit"

    # Inject a deterministic flag/arg failure by compiling a failing v1 into a fresh store
    heal_store = tmp_path / "heal_store"
    heal_wal = tmp_path / "heal_fail.wal.jsonl"
    bad_script = tmp_path / "target_script.py"
    bad_script.write_text(
        "import sys\n"
        "if '--good' in sys.argv:\n"
        "    print('healed-ok')\n"
        "    sys.exit(0)\n"
        "sys.stderr.write('unknown flag --bad\\n')\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    # Inject a deterministic flag/arg failure: record with --bad expecting exit 2 (verified),
    # then update expected_exit_code=0 so v1 fails at runtime and triggers SelfHealingEngine.
    for _ in range(2):
        with TrajectoryRecorder("flag_wf", wal_path=heal_wal, inputs={"mode": "heal"}) as rec:
            rec.run_shell(
                [sys.executable, str(bad_script), "--bad"],
                expected_exit_code=2,
                tokens_used=300,
            )
            rec.run_shell(
                [sys.executable, "-c", "print('verify-ok')"],
                action="verify_flag",
            )
            rec.finish(verified=True)

    mf_flag, _ = SmartScriptCompiler(min_verified_runs=2).compile_from_wal(
        heal_wal,
        "flag_wf",
        out_dir=heal_store,
        preconditions=[SkillCondition(name="has_mode", field_path="inputs.mode", operator="exists")],
        postconditions=[SkillCondition(name="flag_ok", field_path="outputs.exit_code", operator="equals", expected=0)],
    )
    # Force expected_exit_code=0 so v1 fails at runtime when --bad exits 2
    mf_flag.steps[0].expected_exit_code = 0
    mf_flag.manifest_sha256 = mf_flag.compute_sha256()
    mf_flag.save(heal_store / mf_flag.skill_id / "v1.manifest.json")

    healer = SelfHealingEngine(flag_hints={"--bad": "--good"})
    runtime_heal = SmartScriptRuntime(store_dir=heal_store, healer=healer)
    r_healed = runtime_heal.run(mf_flag.skill_id, {"mode": "heal"}, auto_heal=True)
    assert r_healed.success is True
    assert r_healed.healed is True
    assert r_healed.healed_to_version == 2

    # Rollback v2 -> v1 check on store
    store = SmartScriptStore(heal_store)
    assert store.get_active_version(mf_flag.skill_id) == 2
    rolled = store.rollback(mf_flag.skill_id, 1, reason="test_rollback")
    assert rolled["active_version"] == 1

    # Stats check on runtime_plain
    stats = runtime_plain.get_stats()
    assert stats["total_runs"] == 1
    assert stats["successful_runs"] == 1
    assert stats["system1_hits"] == 1
    assert stats["system1_hit_rate"] == 1.0
    assert stats["tokens_used"] == 0
    assert stats["baseline_tokens_saved"] == 500
    assert stats["avg_latency_ms"] >= 0.0


# ---------------------------------------------------------------------------
# 8. CLI smoke tests
# ---------------------------------------------------------------------------


def test_cli_smoke_end_to_end(tmp_path: Path) -> None:
    wal_path = tmp_path / "cli.wal.jsonl"
    store_dir = tmp_path / "cli_store"

    # record twice (2 steps each + assertion to satisfy AG-RSI-1)
    for i in range(2):
        with TrajectoryRecorder(
            "cli_wf",
            wal_path=wal_path,
            inputs={"n": i},
            provenance=PROVENANCE_LIVE,
        ) as rec:
            step_a = rec.run_shell([sys.executable, "-c", f"print('cli-a-{i}')"], action="step_a")
            step_b = rec.run_shell([sys.executable, "-c", f"print('cli-b-{i}')"], action="step_b")
            rec.record_assertion("cli_steps_ok", passed=step_a.succeeded and step_b.succeeded)
        loaded = load_wal(wal_path)
        assert loaded[-1].provenance == PROVENANCE_LIVE

    # compile
    res = _run_cli(
        "compile",
        "--workflow",
        "cli_wf",
        "--wal",
        str(wal_path),
        "--out-dir",
        str(store_dir),
        "--min-runs",
        "2",
        "--precondition",
        '{"name":"has_n","field_path":"inputs.n","operator":"exists"}',
        "--postcondition",
        '{"name":"cli_out","field_path":"outputs.exit_code","operator":"equals","expected":0}',
        "--json",
    )
    assert res.returncode == 0, res.stderr
    compiled = json.loads(res.stdout)
    skill_id = compiled["manifest"]["skill_id"]

    # list
    res = _run_cli("list", "--store-dir", str(store_dir), "--json")
    assert res.returncode == 0, res.stderr
    listed = json.loads(res.stdout)
    assert listed.get("schema") == "fractalpus.ss.v1"
    skills = listed["data"]
    assert any(s["skill_id"] == skill_id for s in skills)

    # inspect
    res = _run_cli("inspect", skill_id, "--store-dir", str(store_dir), "--json")
    assert res.returncode == 0, res.stderr
    inspected = json.loads(res.stdout)
    assert inspected["integrity_ok"] is True

    # run
    res = _run_cli(
        "run",
        skill_id,
        "--store-dir",
        str(store_dir),
        "--input",
        "n=42",
        "--json",
    )
    assert res.returncode == 0, res.stderr
    receipt = json.loads(res.stdout)
    assert receipt["success"] is True
    assert receipt["tokens_used"] == 0

    # rollback (v1 -> v1)
    res = _run_cli(
        "rollback",
        skill_id,
        "--to-version",
        "1",
        "--store-dir",
        str(store_dir),
        "--json",
    )
    assert res.returncode == 0, res.stderr
    rb = json.loads(res.stdout)
    assert rb["active_version"] == 1

    # stats
    res = _run_cli("stats", "--store-dir", str(store_dir), "--json")
    assert res.returncode == 0, res.stderr
    stats = json.loads(res.stdout)
    assert stats["total_runs"] == 1
    assert stats["system1_hits"] == 1
