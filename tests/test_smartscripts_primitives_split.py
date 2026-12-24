"""Tests for smartscripts._primitives split, shims, pheromones, and v3.0 JIT upgrades."""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_shims_are_thin_and_marked_for_wave2_delete() -> None:
    shims = [
        REPO_ROOT / "fractalpus" / "skill_compiler.py",
        REPO_ROOT / "fractalpus" / "stigmergy_compiler.py",
        REPO_ROOT / "fractalpus" / "trace_jit.py",
    ]
    for shim in shims:
        assert shim.is_file(), f"Missing shim: {shim}"
        text = shim.read_text(encoding="utf-8")
        lines = text.splitlines()
        assert len(lines) < 25, f"{shim.name} has {len(lines)} lines (expected < 25)"
        assert "# WAVE2-DELETE-SHIM" in text, f"{shim.name} missing # WAVE2-DELETE-SHIM marker"


def test_compile_ops_skills_script_removed() -> None:
    legacy = REPO_ROOT / "scripts" / "compile_ops_skills.py"
    assert not legacy.exists(), f"Legacy script still exists: {legacy}"


def test_pheromone_blackboard_round_trip_and_schema(tmp_path: Path) -> None:
    from fractalpus.pheromones import (
        PheromoneBlackboard,
        PheromoneEntry,
        PheromoneSignal,
    )

    bb = PheromoneBlackboard(tmp_path, repo_id="test_repo")
    assert PheromoneEntry is not None
    assert PheromoneSignal is not None
    assert bb.store_path == tmp_path / "test_repo.pheromones.json"

    entry = bb.deposit(
        key="demo_signal",
        strength=1.0,
        kind="attract",
        agent_id="l3-test",
        now=100.0,
    )
    assert isinstance(entry, PheromoneEntry)
    assert bb.store_path.exists()

    data = json.loads(bb.store_path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    assert "entries" in data
    assert len(data["entries"]) == 1

    reloaded = PheromoneBlackboard(tmp_path, repo_id="test_repo")
    signal = reloaded.sense("demo_signal", now=100.0)
    assert isinstance(signal, PheromoneSignal)
    assert signal.attract > 0.0


def test_shim_reexports_preserve_identity() -> None:
    import fractalpus.pheromones as pheromones
    import fractalpus.skill_compiler as skill_compiler
    import fractalpus.smartscripts._primitives as prim
    import fractalpus.stigmergy_compiler as stigmergy_compiler
    import fractalpus.trace_jit as trace_jit

    # skill_compiler -> _primitives
    for name in (
        "CompilationGateError",
        "TrajectoryStep",
        "VerificationReceipt",
        "WorkflowTrajectory",
        "InputParamSpec",
        "SkillCondition",
        "CompiledSkillManifest",
        "SkillCompiler",
        "SkillExecutionReceipt",
        "SkillExecutor",
        "extract_parameter_names",
    ):
        assert hasattr(skill_compiler, name), f"skill_compiler missing {name}"
        assert hasattr(prim, name), f"_primitives missing {name}"
        assert getattr(skill_compiler, name) is getattr(prim, name), (
            f"skill_compiler.{name} is not _primitives.{name}"
        )

    # stigmergy_compiler -> pheromones & _primitives
    for name in ("PheromoneEntry", "PheromoneSignal", "PheromoneBlackboard"):
        assert hasattr(stigmergy_compiler, name), f"stigmergy_compiler missing {name}"
        assert getattr(stigmergy_compiler, name) is getattr(pheromones, name), (
            f"stigmergy_compiler.{name} is not pheromones.{name}"
        )

    for name in (
        "sanitize_public_text",
        "compute_behavior_freedom",
        "TrajectoryMiner",
        "compile_fsm_smartscript",
        "execute_fsm",
    ):
        assert hasattr(stigmergy_compiler, name), f"stigmergy_compiler missing {name}"
        assert hasattr(prim, name), f"_primitives missing {name}"
        assert getattr(stigmergy_compiler, name) is getattr(prim, name), (
            f"stigmergy_compiler.{name} is not _primitives.{name}"
        )

    # trace_jit -> _primitives
    for name in (
        "IRTGuard",
        "non_null_guard",
        "schema_guard",
        "range_guard",
        "digest_guard",
        "SnapBailout",
        "GuardedTrace",
        "ReadSetMemoGraph",
        "TraceStep",
    ):
        assert hasattr(trace_jit, name), f"trace_jit missing {name}"
        assert hasattr(prim, name), f"_primitives missing {name}"
        assert getattr(trace_jit, name) is getattr(prim, name), (
            f"trace_jit.{name} is not _primitives.{name}"
        )


def test_commit_point_osr_deopt_100_fault_property() -> None:
    from fractalpus.smartscripts._primitives import (
        VALID_SIDE_EFFECTS,
        build_non_replay_receipt,
        classify_step_effect,
        compute_commit_point_index,
        evaluate_deopt_disposition,
    )

    assert set(VALID_SIDE_EFFECTS) == {"PURE", "IDEMPOTENT", "COMMIT_MUTATING"}

    rng = random.Random(20261224)
    pure_actions = ["read_file", "check_status", "inspect_diff"]
    idempotent_actions = ["query_board", "list_issues"]
    mutating_actions = ["git push", "gh pr merge", "deploy", "submit", "delete"]

    for trial in range(100):
        n_steps = rng.randint(2, 10)
        steps: list[dict[str, object]] = []
        for idx in range(n_steps):
            roll = rng.random()
            if roll < 0.45:
                steps.append({"step_id": f"s{idx}", "action": rng.choice(pure_actions), "side_effect": "PURE"})
            elif roll < 0.70:
                steps.append(
                    {"step_id": f"s{idx}", "action": rng.choice(idempotent_actions), "side_effect": "IDEMPOTENT"}
                )
            else:
                steps.append(
                    {"step_id": f"s{idx}", "action": rng.choice(mutating_actions), "side_effect": "COMMIT_MUTATING"}
                )

        # Ensure commit_point_index matches min{j | eff(s_j) == "COMMIT_MUTATING"}
        effects = [classify_step_effect(s) for s in steps]
        for eff in effects:
            assert eff in VALID_SIDE_EFFECTS

        expected_c_star = next((j for j, e in enumerate(effects) if e == "COMMIT_MUTATING"), None)
        c_star = compute_commit_point_index(steps)
        assert c_star == expected_c_star, f"trial {trial}: expected c*={expected_c_star}, got {c_star}"

        fault_j = rng.randint(0, n_steps - 1)
        disposition = evaluate_deopt_disposition(fault_j, c_star)

        side_effect_count = 0
        executed_steps: list[dict[str, object]] = []
        for j in range(fault_j + 1):
            executed_steps.append(steps[j])
            if j == fault_j:
                break
            if j == c_star:
                side_effect_count += 1

        if c_star is None or fault_j <= c_star:
            assert disposition == "DEOPT_BAILOUT", (
                f"trial {trial}: fault_j={fault_j} <= c*={c_star} yielded {disposition}"
            )
        else:
            assert disposition == "POST_COMMIT_DEOPT", (
                f"trial {trial}: fault_j={fault_j} > c*={c_star} yielded {disposition}"
            )
            receipt = build_non_replay_receipt(
                skill_id=f"skill_{trial}",
                version="1.0.0",
                failed_step_index=fault_j,
                commit_point_index=c_star,
                reason="injected_fault",
                executed_steps=executed_steps,
            )
            assert receipt["event"] == "POST_COMMIT_DEOPT"
            assert receipt["non_replay"] is True
            assert receipt["replay_allowed"] is False
            assert receipt["fallback_triggered"] is True
            assert isinstance(receipt["executed_mutating_steps"], list)
            # Zero double side effects: commit point fired strictly once, never replayed
            assert side_effect_count == 1, f"trial {trial}: expected side_effect_count==1, got {side_effect_count}"


def test_v8_pic_kmax4_transitions_and_serde() -> None:
    from fractalpus.smartscripts._primitives import PIC_K_MAX, PolymorphicInlineCache

    assert PIC_K_MAX == 4
    pic = PolymorphicInlineCache()
    assert pic.state == "UNINIT"

    pic.observe("shape_0", "h0")
    assert pic.state in ("PROFILING", "MONOMORPHIC")

    # Ensure we reach MONOMORPHIC on repeated single shape
    pic.observe("shape_0", "h0")
    assert pic.state == "MONOMORPHIC"
    assert pic.lookup("shape_0") == "h0"

    # Observe additional shapes up to K_MAX=4
    for i in range(1, PIC_K_MAX):
        pic.observe(f"shape_{i}", f"h{i}")
        assert pic.state == "PIC"
        assert len(pic.shapes) <= PIC_K_MAX
        assert pic.lookup(f"shape_{i}") == f"h{i}"

    # Round-trip serialization in PIC state
    raw = pic.to_dict()
    restored = PolymorphicInlineCache.from_dict(raw)
    assert restored.state == pic.state
    assert restored.lookup("shape_0") == "h0"
    assert restored.lookup("shape_3") == "h3"

    # K_MAX + 1 transitions to MEGAMORPHIC
    pic.observe("shape_4", "h4")
    assert pic.state == "MEGAMORPHIC"


def test_tracemonkey_max_aborts3_cooldown_and_forgiveness() -> None:
    from fractalpus.smartscripts._primitives import TRACE_MAX_ABORTS, TraceAbortTracker

    assert TRACE_MAX_ABORTS == 3
    tracker = TraceAbortTracker()
    assert not tracker.is_blacklisted(now_s=0.0)

    # First two aborts do not blacklist
    tracker.record_abort(now_s=10.0)
    assert not tracker.is_blacklisted(now_s=10.0)
    tracker.record_abort(now_s=11.0)
    assert not tracker.is_blacklisted(now_s=11.0)

    # 3rd abort triggers blacklist with cooldown > 0
    tracker.record_abort(now_s=12.0)
    assert tracker.is_blacklisted(now_s=12.0)
    cd1 = tracker.cooldown_remaining_s(now_s=12.0)
    assert cd1 > 0.0

    # 4th abort doubles the cooldown
    tracker.record_abort(now_s=12.0)
    cd2 = tracker.cooldown_remaining_s(now_s=12.0)
    assert cd2 == pytest.approx(cd1 * 2.0, rel=1e-3)

    # Round-trip serialization
    raw = tracker.to_dict()
    restored = TraceAbortTracker.from_dict(raw)
    assert restored.is_blacklisted(now_s=12.0)
    assert restored.cooldown_remaining_s(now_s=12.0) == pytest.approx(cd2, rel=1e-3)

    # Nested forgiveness decays/resets abort count
    for _ in range(10):
        restored.record_success(nested_depth=1)
    assert not restored.is_blacklisted(now_s=12.0 + cd2 + 1.0)
