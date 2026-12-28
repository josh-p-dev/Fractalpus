"""Rev47-3A behavioral & strangler-fig verification tests for _primitives.py shatter."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Sequence, get_type_hints

import pytest

from fractalpus.smartscripts import _primitives as prim
from fractalpus.smartscripts import primitive_cells as cells
from fractalpus.smartscripts.primitive_cells import (
    CELL_MODULES,
    ablation,
    common,
    fsm_compiler,
    fsm_models,
    memo_guards,
    skill_compiler,
    skill_models,
    trace_jit,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PRIMITIVES_PATH = REPO_ROOT / "fractalpus" / "smartscripts" / "_primitives.py"
CELLS_DIR = REPO_ROOT / "fractalpus" / "smartscripts" / "primitive_cells"


def test_facade_and_cells_exist_and_expose_public_api() -> None:
    assert PRIMITIVES_PATH.is_file(), "Expected fractalpus/smartscripts/_primitives.py facade"
    assert (CELLS_DIR / "__init__.py").is_file(), "Expected primitive_cells/__init__.py"
    assert CELL_MODULES, "Expected non-empty CELL_MODULES"
    for sym in (
        "SkillCompiler",
        "SkillExecutor",
        "GuardedTrace",
        "ReadSetMemoGraph",
        "run_stack_descent_ablation",
    ):
        assert hasattr(prim, sym), f"Facade _primitives.py missing public symbol {sym}"


def test_all_eight_cells_present_and_fresh_import_clean() -> None:
    expected = (
        "common",
        "skill_models",
        "skill_compiler",
        "fsm_models",
        "fsm_compiler",
        "memo_guards",
        "trace_jit",
        "ablation",
    )
    assert CELL_MODULES == expected
    for name in expected:
        assert (CELLS_DIR / f"{name}.py").is_file(), f"Missing cell module {name}.py"

    env = dict(os.environ)
    env["PYTHONPATH"] = ""
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import fractalpus.smartscripts._primitives as p; "
                "import fractalpus.smartscripts.primitive_cells as c; "
                "assert len(c.CELL_MODULES) == 8; "
                "assert p.SkillCondition is c.skill_models.SkillCondition; "
                "assert p.GuardedTrace is c.trace_jit.GuardedTrace; "
                "assert p.TrajectoryMiner is c.fsm_compiler.TrajectoryMiner; "
                "print('FRESH_IMPORT_OK')"
            ),
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert "FRESH_IMPORT_OK" in proc.stdout


def test_exact_object_identity_across_facade_and_cells() -> None:
    checks = [
        ("VALID_PARAM_TYPES", common),
        ("CompilationGateError", common),
        ("_evaluate_condition", common),
        ("_canonical_json", common),
        ("SkillCondition", skill_models),
        ("CompiledSkillManifest", skill_models),
        ("WorkflowTrajectory", skill_models),
        ("SkillCompiler", skill_compiler),
        ("SkillExecutor", skill_compiler),
        ("StepRunner", skill_compiler),
        ("System2Fallback", skill_compiler),
        ("LeakageError", fsm_models),
        ("sanitize_public_text", fsm_models),
        ("CompiledFSMWorkflow", fsm_models),
        ("_validate_public_value", fsm_models),
        ("TrajectoryMiner", fsm_compiler),
        ("compile_fsm_smartscript", fsm_compiler),
        ("execute_fsm", fsm_compiler),
        ("_render_params", fsm_compiler),
        ("ReadSetMemoGraph", memo_guards),
        ("IRTGuard", memo_guards),
        ("_MemoNode", memo_guards),
        ("GuardedTrace", trace_jit),
        ("PolymorphicInlineCache", trace_jit),
        ("TraceAbortTracker", trace_jit),
        ("_COMMIT_MUTATING_KEYWORDS", trace_jit),
        ("AblationReport", ablation),
        ("run_stack_descent_ablation", ablation),
        ("_oracle_t4_compute", ablation),
    ]
    for sym, mod in checks:
        assert getattr(prim, sym) is getattr(mod, sym), f"Identity mismatch for {sym}"


def test_facade_helpers_resolve_model_annotations_at_runtime() -> None:
    assert get_type_hints(prim.extract_parameter_names) == {
        "manifest": prim.CompiledSkillManifest,
        "return": list[str],
    }
    assert get_type_hints(prim._evaluate_condition)["cond"] is prim.SkillCondition
    assert get_type_hints(prim._rejection_reason)["receipt"] is prim.VerificationReceipt
    for helper in (prim._parameterize_string, prim._parameterize_value):
        assert get_type_hints(helper)["trajectories"] == Sequence[prim.WorkflowTrajectory]


def test_skill_compiler_and_executor_round_trip(tmp_path: Path) -> None:
    def _make_traj(tid: str, target: str) -> prim.WorkflowTrajectory:
        return prim.WorkflowTrajectory(
            trajectory_id=tid,
            workflow_name="greet_user",
            inputs={"target": target},
            steps=[
                prim.TrajectoryStep(
                    step_index=0,
                    modality="cli",
                    action="echo",
                    params={"msg": f"hello {target}"},
                )
            ],
            outputs={"greeting": f"hello {target}"},
            verification=prim.VerificationReceipt(
                verified=True,
                exit_code=0,
                assertions_passed=1,
                assertions_total=1,
            ),
            provenance="live_execution",
        )

    compiler = prim.SkillCompiler(min_verified_runs=2)
    manifest = compiler.compile_workflow(
        workflow_name="greet_user",
        trajectories=[_make_traj("t1", "alpha"), _make_traj("t2", "beta")],
        preconditions=[
            prim.SkillCondition(name="target_non_empty", field_path="inputs.target", operator="non_empty")
        ],
        postconditions=[
            prim.SkillCondition(name="greeting_exists", field_path="outputs.greeting", operator="exists")
        ],
    )
    assert "target" in prim.extract_parameter_names(manifest)

    executed_msgs: list[str] = []

    def _runner(step: prim.TrajectoryStep, rendered_params: dict[str, Any]) -> dict[str, Any]:
        executed_msgs.append(rendered_params["msg"])
        return {"exit_code": 0, "greeting": rendered_params["msg"]}

    executor = prim.SkillExecutor(
        step_runner=_runner,
        receipt_log_path=tmp_path / "receipts.jsonl",
    )
    receipt = executor.execute(manifest, {"target": "world"})
    assert receipt.success is True
    assert receipt.hit_or_miss == "hit"
    assert receipt.fallback_to_system2 is False
    assert executed_msgs == ["hello world"]

    bad_receipt = executor.execute(manifest, {"target": ""})
    assert bad_receipt.success is False
    assert bad_receipt.fallback_to_system2 is True


def test_fsm_miner_compile_execute_and_leakage_guard() -> None:
    def _traj(tid: str, name: str) -> prim.FSMWorkflowTrajectory:
        return prim.FSMWorkflowTrajectory(
            trajectory_id=tid,
            inputs={"item": name},
            steps=[
                prim.WorkflowStep(
                    modality="tool",
                    action="fetch",
                    params={"item": name},
                    step_kind="python_callable",
                ),
                prim.WorkflowStep(
                    modality="tool",
                    action="summarize",
                    params={"item": name},
                    step_kind="python_callable",
                ),
            ],
            outputs={"done": True},
            success=True,
        )

    compiled = prim.compile_fsm_smartscript(
        [_traj("f1", "one"), _traj("f2", "two")],
        workflow_name="wf_sample",
    )
    assert compiled.behavior_freedom <= compiled.max_freedom

    seen: list[tuple[str, dict[str, Any]]] = []

    def _fetch(params: dict[str, Any]) -> dict[str, Any]:
        seen.append(("fetch", dict(params)))
        return {"exit_code": 0, "last_action": "fetch"}

    def _summarize(params: dict[str, Any]) -> dict[str, Any]:
        seen.append(("summarize", dict(params)))
        return {"exit_code": 0, "last_action": "summarize", "done": True}

    res = prim.execute_fsm(
        compiled,
        {"item": "three"},
        tool_handlers={"fetch": _fetch, "summarize": _summarize},
    )
    assert res.success is True
    assert res.tokens_used == 0
    assert [a for a, _ in seen] == ["fetch", "summarize"]
    assert seen[0][1]["item"] == "three"

    with pytest.raises(prim.LeakageError):
        prim.sanitize_public_text("api_key=" + "sk-" + "1234567890abcdefghijklmnop", strict=True)


def test_memo_guards_trace_jit_pic_aborts_and_osr_deopt() -> None:
    # ReadSetMemoGraph early-cutoff & invalidation
    graph = prim.ReadSetMemoGraph()
    calls = {"upper": 0, "len": 0}
    graph.set_input("raw", "abc")
    graph.define_node(
        "upper",
        ["raw"],
        lambda vals: (calls.__setitem__("upper", calls["upper"] + 1) or vals["raw"].upper()),
    )
    graph.define_node(
        "length",
        ["upper"],
        lambda vals: (calls.__setitem__("len", calls["len"] + 1) or len(vals["upper"])),
    )
    assert graph.get("length") == 3
    assert calls == {"upper": 1, "len": 1}
    assert graph.set_input("raw", "abc") is False
    assert graph.get("length") == 3
    assert calls == {"upper": 1, "len": 1}

    # IRTGuard factories
    g_nn = prim.non_null_guard("x")
    g_schema = prim.schema_guard("x", int)
    g_range = prim.range_guard("x", min_value=0, max_value=10)
    from fractalpus.cognitive_profiler import canonical_digest

    g_digest = prim.digest_guard("tag", canonical_digest("ok"))
    assert g_nn.predicate({"x": 5}) and not g_nn.predicate({"x": None})
    assert g_schema.predicate({"x": 5}) and not g_schema.predicate({"x": "5"})
    assert g_range.predicate({"x": 5}) and not g_range.predicate({"x": 20})
    assert g_digest.predicate({"tag": "ok"}) and not g_digest.predicate({"tag": "bad"})

    # GuardedTrace happy path & SNAP bailout
    trace = prim.GuardedTrace(
        "double_x",
        [
            prim.TraceStep(
                "check_and_double",
                [g_nn, g_schema, g_range],
                lambda s: {**s, "x": s["x"] * 2},
            )
        ],
    )
    ok_res = trace.execute({"x": 4})
    assert ok_res.succeeded is True
    assert ok_res.final_state["x"] == 8
    assert ok_res.bailout is None

    bail_res = trace.execute({"x": 99}, fallback_t4=lambda b: {"x": -1, "bail": b.guard_name})
    assert bail_res.guard_result == "bailout"
    assert bail_res.bailout is not None
    assert bail_res.final_state["x"] == -1

    # TraceAbortTracker & PolymorphicInlineCache
    tracker = prim.TraceAbortTracker(max_aborts=3, base_cooldown_s=10.0)
    pic = prim.PolymorphicInlineCache(k_max=prim.PIC_K_MAX, abort_tracker=tracker)
    assert pic.observe("shape_a", "h1") == "PROFILING"
    assert pic.observe("shape_a", "h1") == "MONOMORPHIC"
    assert pic.lookup("shape_a") == "h1"
    for shape in ("shape_b", "shape_c", "shape_d"):
        pic.observe(shape, "h2")
    assert pic.state == "PIC"
    pic.observe("shape_e", "h3")
    assert pic.state == "MEGAMORPHIC"
    assert pic.lookup("shape_a") is None

    tracker.record_abort(now_s=100.0)
    tracker.record_abort(now_s=101.0)
    tracker.record_abort(now_s=102.0)
    assert tracker.is_blacklisted(now_s=105.0) is True
    assert tracker.is_blacklisted(now_s=120.0) is False

    # Commit-point OSR deopt helpers
    steps = [
        {"step_index": 0, "action": "read_file"},
        {"step_index": 1, "action": "write_file"},
        {"step_index": 2, "action": "assert_ok"},
    ]
    assert prim.classify_step_effect(steps[0]) == "PURE"
    assert prim.classify_step_effect(steps[1]) == "COMMIT_MUTATING"
    commit_idx = prim.compute_commit_point_index(steps)
    assert commit_idx == 1
    assert prim.evaluate_deopt_disposition(0, commit_idx) == "DEOPT_BAILOUT"
    assert prim.evaluate_deopt_disposition(2, commit_idx) == "POST_COMMIT_DEOPT"
    receipt = prim.build_non_replay_receipt(
        skill_id="s1",
        version="1.0.0",
        failed_step_index=2,
        commit_point_index=commit_idx,
        reason="post_commit_guard_failure",
        executed_steps=steps[:2],
    )
    assert receipt["non_replay"] is True
    assert receipt["replay_allowed"] is False


def test_run_stack_descent_ablation_and_private_helpers_and_pep562(tmp_path: Path) -> None:
    report = prim.run_stack_descent_ablation(
        ledger_path=tmp_path / "ablation.jsonl",
        seed=42,
        id_count=12,
        ood_count=6,
    )
    assert isinstance(report, prim.AblationReport)
    assert report.passed is True
    assert report.c2_id_token_reduction_pct > 0

    # Private helpers backward compatibility
    assert prim._utc_now_iso().endswith("Z") or "+" in prim._utc_now_iso()
    assert prim._canonical_json({"b": 1, "a": 2}) == '{"a":2,"b":1}'
    assert prim._sha256_hex("hello") == hashlib.sha256(b"hello").hexdigest()
    assert prim._slugify("Hello World!") == "hello-world"
    assert prim._infer_type_name(True) == "bool"
    assert prim._matches_param_type(3, "int") is True
    assert prim._matches_param_type(True, "int") is False
    assert prim._strict_equal(1, True) is False
    assert prim._evaluate_condition(
        prim.SkillCondition(name="n_gte_5", field_path="inputs.n", operator="gte", expected=5),
        {"inputs": {"n": 7}},
    )

    # PEP 562 __getattr__ fallback & unknown attr raises AttributeError
    assert cells.SkillCondition is prim.SkillCondition
    with pytest.raises(AttributeError):
        getattr(prim, "does_not_exist_r47_3a_xyz")
