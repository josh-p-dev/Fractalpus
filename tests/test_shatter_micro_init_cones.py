"""Real-behavior tests for micro-granularity __init__.py cone folding,
autonomic shatter reflex, and collision-free worktree/train handoff.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.architect.wave_compiler import compile_parallel_wave
from fractalpus.bus.shatter import (
    evaluate_autonomic_shatter_reflex,
    plan_collision_free_worktree_handoff,
    shatter_wave,
)
from fractalpus.commands.shatter_cmd import (
    _parse_pr_numbers,
    run_dispatch,
    run_handoff,
)


def _write_file(path: Path, content: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path.as_posix()


def _make_multi_package_repo(tmp_path: Path) -> tuple[Path, list[str]]:
    """Create a repo with two independent packages using __init__.py re-exports."""
    repo = tmp_path / "repo"
    repo.mkdir()
    rel_files = [
        "pkg_alpha/__init__.py",
        "pkg_alpha/alpha_a.py",
        "pkg_alpha/alpha_b.py",
        "pkg_beta/__init__.py",
        "pkg_beta/beta_a.py",
        "pkg_beta/beta_b.py",
    ]
    _write_file(repo / "pkg_alpha/__init__.py", "from .alpha_a import ALPHA_A\nfrom .alpha_b import alpha_fn\n")
    _write_file(repo / "pkg_alpha/alpha_a.py", "ALPHA_A = 1\n")
    _write_file(repo / "pkg_alpha/alpha_b.py", "from .alpha_a import ALPHA_A\n\ndef alpha_fn():\n    return ALPHA_A\n")

    _write_file(repo / "pkg_beta/__init__.py", "from .beta_a import BETA_A\nfrom .beta_b import beta_fn\n")
    _write_file(repo / "pkg_beta/beta_a.py", "BETA_A = 2\n")
    _write_file(repo / "pkg_beta/beta_b.py", "from .beta_a import BETA_A\n\ndef beta_fn():\n    return BETA_A\n")
    return repo, rel_files


def _assert_acyclic(lanes: list[dict[str, Any]]) -> None:
    graph = {str(ln["slot"]): list(ln.get("depends_on") or ()) for ln in lanes}
    visiting: set[str] = set()
    visited: set[str] = set()

    def dfs(node: str) -> None:
        assert node not in visiting, f"Cycle detected involving {node}"
        if node in visited:
            return
        visiting.add(node)
        for dep in graph.get(node, ()):
            if dep in graph:
                dfs(dep)
        visiting.remove(node)
        visited.add(node)

    for slot in graph:
        dfs(slot)


def test_micro_multi_package_folds_init_into_package_cone(tmp_path: Path) -> None:
    repo, rel_files = _make_multi_package_repo(tmp_path)

    compiled = compile_parallel_wave(repo, target_files=rel_files, granularity="micro", dry_run=True, emit_ledger=False)
    lanes = compiled["micro_lanes"]
    assert compiled["ok"] is True
    assert len(lanes) == 2

    for lane in lanes:
        files = lane["files"]
        pkgs = {f.split("/")[0] for f in files}
        assert len(pkgs) == 1
        pkg = next(iter(pkgs))
        assert set(files) == {f for f in rel_files if f.startswith(f"{pkg}/")}
        assert any(f.endswith("/__init__.py") for f in files)

    report = shatter_wave(repo, scope=rel_files, granularity="micro", dry_run=True, emit_ledger=False)
    assert report["ok"] is True
    assert report["disjoint_verified"] is True
    assert report["overlap_count"] == 0
    assert report["stage2_cone_audit"]["safe_for_parallel_dispatch"] is True


def test_micro_orphan_barrel_folds_into_sibling_cone(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    rel_files = [
        "pkg_orphan/__init__.py",
        "pkg_orphan/mod_a.py",
        "pkg_orphan/mod_b.py",
    ]
    _write_file(repo / "pkg_orphan/__init__.py", '"""Orphan barrel with no imports."""\n')
    _write_file(repo / "pkg_orphan/mod_a.py", "def a():\n    return 1\n")
    _write_file(repo / "pkg_orphan/mod_b.py", "def b():\n    return 2\n")

    compiled = compile_parallel_wave(repo, target_files=rel_files, granularity="micro", dry_run=True, emit_ledger=False)
    assert compiled["ok"] is True
    lanes = compiled["micro_lanes"]

    barrel_lanes = [ln for ln in lanes if "pkg_orphan/__init__.py" in ln["files"]]
    assert len(barrel_lanes) == 1
    assert len(barrel_lanes[0]["files"]) >= 2, "Orphan __init__.py must fold into a sibling cone"

    report = shatter_wave(repo, scope=rel_files, granularity="micro", dry_run=True, emit_ledger=False)
    assert report["disjoint_verified"] is True
    assert report["overlap_count"] == 0


def test_micro_cross_lane_barrel_serialization_is_acyclic(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    rel_files = [
        "pkg_core/__init__.py",
        "pkg_core/core.py",
        "pkg_consumer/__init__.py",
        "pkg_consumer/consumer.py",
    ]
    _write_file(repo / "pkg_core/__init__.py", "from .core import CORE_VAL\n")
    _write_file(repo / "pkg_core/core.py", "CORE_VAL = 42\n")
    _write_file(repo / "pkg_consumer/__init__.py", "from .consumer import run\n")
    _write_file(
        repo / "pkg_consumer/consumer.py",
        "from pkg_core import CORE_VAL\n\ndef run():\n    return CORE_VAL\n",
    )

    compiled = compile_parallel_wave(repo, target_files=rel_files, granularity="micro", dry_run=True, emit_ledger=False)
    assert compiled["ok"] is True
    lanes = compiled["micro_lanes"]
    assert len(lanes) == 2
    _assert_acyclic(lanes)

    core_lane = next(ln for ln in lanes if "pkg_core/core.py" in ln["files"])
    consumer_lane = next(ln for ln in lanes if "pkg_consumer/consumer.py" in ln["files"])
    assert core_lane["slot"] in consumer_lane.get("depends_on", [])


def test_micro_24_file_four_subsystems_zero_caps_disjoint(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    subsystems = ["sub_alpha", "sub_beta", "sub_gamma", "sub_delta"]
    rel_files: list[str] = []

    for sub in subsystems:
        init_rel = f"{sub}/__init__.py"
        rel_files.append(init_rel)
        imports = []
        for i in range(1, 6):
            mod_name = f"mod_{i}"
            mod_rel = f"{sub}/{mod_name}.py"
            rel_files.append(mod_rel)
            if i == 1:
                _write_file(repo / mod_rel, f"VAL_{i} = {i}\n")
            else:
                _write_file(
                    repo / mod_rel,
                    f"from .mod_{i - 1} import VAL_{i - 1}\nVAL_{i} = VAL_{i - 1} + 1\n",
                )
            imports.append(f"from .{mod_name} import VAL_{i}")
        _write_file(repo / init_rel, "\n".join(imports) + "\n")

    assert len(rel_files) == 24
    report = shatter_wave(repo, scope=rel_files, granularity="micro", dry_run=True, emit_ledger=False)
    assert report["ok"] is True
    assert report["file_count"] == 24
    assert report["lane_count"] >= 4
    assert report["disjoint_verified"] is True
    assert report["overlap_count"] == 0

    seen_files: set[str] = set()
    for sl in report["bus_launch_manifest"]["conversations"]:
        for f in sl["files"]:
            assert f not in seen_files, f"Shared write path across slices: {f}"
            seen_files.add(f)
    assert seen_files == set(rel_files)


def test_micro_coupled_cross_package_files_merge_into_one_cone(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    rel_files = [
        "pkg_x/shared.py",
        "pkg_y/user.py",
    ]
    _write_file(repo / "pkg_x/shared.py", "def shared_helper():\n    return 'ok'\n")
    _write_file(
        repo / "pkg_y/user.py",
        "from pkg_x.shared import shared_helper\n\ndef use():\n    return shared_helper()\n",
    )

    compiled = compile_parallel_wave(repo, target_files=rel_files, granularity="micro", dry_run=True, emit_ledger=False)
    assert compiled["ok"] is True
    assert len(compiled["micro_lanes"]) == 1
    assert set(compiled["micro_lanes"][0]["files"]) == set(rel_files)


def test_reflex_act_hold_escalate_and_jev_invariants(tmp_path: Path) -> None:
    repo, rel_files = _make_multi_package_repo(tmp_path)

    # act on >= 2 disjoint safe cones via scope
    act_res = evaluate_autonomic_shatter_reflex(
        repo,
        scope=rel_files,
        goal="multi-package refactor",
        granularity="micro",
        dry_run=True,
        emit_ledger=False,
    )
    assert act_res["decision"] == "act"
    assert act_res["ok"] is True
    assert act_res["cone_count"] == 2
    assert act_res["disjoint_verified"] is True
    assert act_res["overlap_count"] == 0
    assert act_res["jev_status"] == "skipped_unconfigured"

    # hold fail-closed on overlapping explicit lanes
    overlapping_lanes = [
        {"slot": "lane-a", "files": ["pkg_alpha/a.py", "pkg_alpha/shared.py"], "owned_globs": ["pkg_alpha/a.py", "pkg_alpha/shared.py"]},
        {"slot": "lane-b", "files": ["pkg_beta/b.py", "pkg_alpha/shared.py"], "owned_globs": ["pkg_beta/b.py", "pkg_alpha/shared.py"]},
    ]
    hold_res = evaluate_autonomic_shatter_reflex(
        repo,
        lanes=overlapping_lanes,
        dry_run=True,
        emit_ledger=False,
        jev_scorer=lambda _summary: {"decision": "act", "reason": "attempt downgrade"},
    )
    assert hold_res["decision"] == "hold"
    assert hold_res["ok"] is False
    assert hold_res["overlap_count"] >= 1
    assert hold_res["jev_status"] == "invoked_callable"

    # hold fail-closed on invalid traversal scope
    traversal_res = evaluate_autonomic_shatter_reflex(
        repo,
        scope=["../outside.py"],
        dry_run=True,
        emit_ledger=False,
    )
    assert traversal_res["decision"] == "hold"
    assert traversal_res["ok"] is False

    # escalate on single-cone scope
    single_res = evaluate_autonomic_shatter_reflex(
        repo,
        scope=["pkg_alpha/alpha_a.py"],
        dry_run=True,
        emit_ledger=False,
    )
    assert single_res["decision"] == "escalate"
    assert single_res["ok"] is True
    assert single_res["cone_count"] == 1

    # escalate on high_risk=True
    risk_res = evaluate_autonomic_shatter_reflex(
        repo,
        scope=rel_files,
        high_risk=True,
        dry_run=True,
        emit_ledger=False,
    )
    assert risk_res["decision"] == "escalate"
    assert risk_res["ok"] is True

    # jev_scorer can escalate act -> hold
    jev_hold = evaluate_autonomic_shatter_reflex(
        repo,
        scope=rel_files,
        dry_run=True,
        emit_ledger=False,
        jev_scorer=lambda _summary: {"decision": "hold", "reason": "policy veto"},
    )
    assert jev_hold["decision"] == "hold"
    assert jev_hold["ok"] is False
    assert jev_hold["jev_status"] == "invoked_callable"


def test_worktree_handoff_collision_free_and_fail_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    wt_root = tmp_path / "worktrees"

    disjoint_slices = [
        {"slice_id": "s-alpha", "files": ["pkg_alpha/a.py"], "owned_globs": ["pkg_alpha/a.py"], "pr_number": 3471},
        {"slice_id": "s-beta", "files": ["pkg_beta/b.py"], "owned_globs": ["pkg_beta/b.py"], "pr_number": 3473},
    ]
    res = plan_collision_free_worktree_handoff(
        repo,
        slices=disjoint_slices,
        wave_id="w1h-test",
        worktree_root=wt_root,
        dry_run=True,
        emit_ledger=False,
    )
    assert res["schema_version"] == "CollisionFreeWorktreeHandoffV1"
    assert res["ok"] is True
    assert res["collision_free"] is True
    assert res["overlap_count"] == 0
    assert len(res["worktrees"]) == 2
    assert len(res["cleanup_commands"]) == 2
    for cmd in res["cleanup_commands"]:
        assert "worktree remove" in cmd
        assert "rm -rf" not in cmd

    th = res["train_handoff"]
    assert th["ready"] is True
    assert th["prs"] == ["3471", "3473"]
    assert th["command"] == "fractalpus train stream --prs 3471,3473"

    # Overlapping slices fail closed
    colliding_slices = [
        {"slice_id": "s-1", "files": ["pkg/shared.py"], "owned_globs": ["pkg/shared.py"]},
        {"slice_id": "s-2", "files": ["pkg/shared.py"], "owned_globs": ["pkg/shared.py"]},
    ]
    bad = plan_collision_free_worktree_handoff(
        repo,
        slices=colliding_slices,
        wave_id="w1h-bad",
        worktree_root=wt_root,
        dry_run=True,
        emit_ledger=False,
    )
    assert bad["ok"] is False
    assert bad["collision_free"] is False
    assert bad["overlap_count"] >= 1
    assert bad["worktrees"] == []
    assert bad["cleanup_commands"] == []


def test_run_handoff_and_run_dispatch_telemetry_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, rel_files = _make_multi_package_repo(tmp_path)
    ops_dir = tmp_path / "ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    assert _parse_pr_numbers(["3471, 3473", "3475"]) == ["3471", "3473", "3475"]
    assert _parse_pr_numbers([]) is None

    # run_dispatch dry-run (execute=False) skips telemetry
    disp = run_dispatch(
        repo,
        scope=rel_files,
        granularity="micro",
        goal="test dispatch",
        execute=False,
        emit_ledger=False,
        worktree_root=tmp_path / "wt",
        pr_numbers=["3471", "3473"],
    )
    assert disp["ok"] is True
    assert disp["dispatched"] is False
    assert disp["reflex"]["decision"] == "act"
    assert disp["worktree_handoff"]["collision_free"] is True
    assert disp["train_handoff"]["command"] == "fractalpus train stream --prs 3471,3473"

    # Persist a plan and run_handoff with dry_run=True (no telemetry written to repo/.ops)
    plan_path = repo / ".ops" / "shatter_plan.json"
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    plan_path.write_text(json.dumps(disp["plan"], indent=2), encoding="utf-8")

    dry_handoff = run_handoff(
        repo,
        plan_path=plan_path,
        worktree_root=tmp_path / "wt",
        pr_numbers=["3471", "3473"],
        dry_run=True,
        emit_ledger=True,
    )
    assert dry_handoff["ok"] is True
    assert dry_handoff["collision_free"] is True
    ledger_dir = repo / ".ops" / "decisions"
    dry_files = list(ledger_dir.glob("*")) if ledger_dir.exists() else []
    assert len(dry_files) == 0

    # Live run_handoff emits DecisionEffectV1 telemetry
    live_handoff = run_handoff(
        repo,
        plan_path=plan_path,
        worktree_root=tmp_path / "wt",
        pr_numbers=["3471", "3473"],
        dry_run=False,
        emit_ledger=True,
    )
    assert live_handoff["ok"] is True
    assert live_handoff["collision_free"] is True
    assert live_handoff["train_handoff"]["command"] == "fractalpus train stream --prs 3471,3473"
    live_files = list((repo / ".ops").rglob("*.jsonl")) + list(ops_dir.rglob("*.jsonl"))
    assert len(live_files) >= 1


def test_duplicate_slice_ids_and_path_aliases_fail_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    # Duplicate slice IDs must fail closed
    dup_slices = [
        {"slice_id": "dup", "files": ["pkg/a.py"], "owned_globs": ["pkg/a.py"]},
        {"slice_id": "dup", "files": ["pkg/b.py"], "owned_globs": ["pkg/b.py"]},
    ]
    dup_res = plan_collision_free_worktree_handoff(
        repo, slices=dup_slices, wave_id="w-dup", worktree_root=tmp_path / "wt", dry_run=True, emit_ledger=False
    )
    assert dup_res["ok"] is False
    assert dup_res["collision_free"] is False
    assert any(o.get("type") == "duplicate_slot" for o in dup_res["overlaps"])

    # Path aliases (pkg/./x.py, pkg/../x.py) must normalize and collide
    alias_slices = [
        {"slice_id": "s-1", "files": ["pkg/x.py"], "owned_globs": ["pkg/x.py"]},
        {"slice_id": "s-2", "files": ["pkg/./x.py"], "owned_globs": ["pkg/./x.py"]},
    ]
    alias_res = plan_collision_free_worktree_handoff(
        repo, slices=alias_slices, wave_id="w-alias", worktree_root=tmp_path / "wt", dry_run=True, emit_ledger=False
    )
    assert alias_res["ok"] is False
    assert alias_res["collision_free"] is False

    dotdot_slices = [
        {"slice_id": "s-1", "files": ["x.py"], "owned_globs": ["x.py"]},
        {"slice_id": "s-2", "files": ["pkg/../x.py"], "owned_globs": ["pkg/../x.py"]},
    ]
    dotdot_res = plan_collision_free_worktree_handoff(
        repo, slices=dotdot_slices, wave_id="w-dotdot", worktree_root=tmp_path / "wt", dry_run=True, emit_ledger=False
    )
    assert dotdot_res["ok"] is False
    assert dotdot_res["collision_free"] is False


def test_p1_1_nested_init_sys_path_cross_lane_import_rejected_for_concurrent_dispatch(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    rel_files = [
        "pkg/__init__.py",
        "pkg/mod.py",
        "libdir/lib.py",
    ]
    _write_file(
        repo / "pkg/__init__.py",
        "import sys\nsys.path.insert(0, 'libdir')\nimport lib\n",
    )
    _write_file(repo / "pkg/mod.py", "VALUE = 1\n")
    _write_file(repo / "libdir/lib.py", "LIB_VALUE = 2\n")

    report = shatter_wave(repo, scope=rel_files, granularity="micro", dry_run=True, emit_ledger=False)
    assert report["ok"] is False
    assert "concurrent" in str(report.get("error") or "").lower() or "cross-lane" in str(report.get("error") or "").lower()

    reflex = evaluate_autonomic_shatter_reflex(
        repo, scope=rel_files, granularity="micro", dry_run=True, emit_ledger=False
    )
    assert reflex["decision"] == "hold"
    assert reflex["ok"] is False


def test_p2_7_colliding_handoff_with_prs_is_not_train_ready(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    colliding_with_prs = [
        {"slice_id": "s-1", "files": ["pkg/x.py"], "owned_globs": ["pkg/x.py"], "pr_number": 3471},
        {"slice_id": "s-2", "files": ["pkg/x.py"], "owned_globs": ["pkg/x.py"], "pr_number": 3473},
    ]
    res = plan_collision_free_worktree_handoff(
        repo,
        slices=colliding_with_prs,
        wave_id="w-p27",
        worktree_root=tmp_path / "wt",
        pr_numbers=["3471", "3473"],
        dry_run=True,
        emit_ledger=False,
    )
    assert res["ok"] is False
    assert res["collision_free"] is False
    assert res["overlap_count"] >= 1
    assert res["train_handoff"]["ready"] is False


def test_p2_8_jev_scorer_exception_escalates_instead_of_act(tmp_path: Path) -> None:
    repo, rel_files = _make_multi_package_repo(tmp_path)

    def _boom(_summary: dict[str, Any]) -> dict[str, Any]:
        raise ZeroDivisionError("division by zero")

    res = evaluate_autonomic_shatter_reflex(
        repo,
        scope=rel_files,
        granularity="micro",
        dry_run=True,
        emit_ledger=False,
        jev_scorer=_boom,
    )
    assert res["jev_status"] == "error"
    assert res["decision"] == "escalate"
    assert res["decision"] != "act"
    assert "jev_scorer failed" in res["reason"]


def test_p1_3_worktree_handoff_preserves_compiler_slot_ids_for_dependencies(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    rel_files = [
        "pkg_core/__init__.py",
        "pkg_core/core.py",
        "pkg_consumer/__init__.py",
        "pkg_consumer/consumer.py",
    ]
    _write_file(repo / "pkg_core/__init__.py", "from .core import CORE_VAL\n")
    _write_file(repo / "pkg_core/core.py", "CORE_VAL = 42\n")
    _write_file(repo / "pkg_consumer/__init__.py", "from .consumer import run\n")
    _write_file(
        repo / "pkg_consumer/consumer.py",
        "from pkg_core import CORE_VAL\n\ndef run():\n    return CORE_VAL\n",
    )

    compiled = compile_parallel_wave(repo, target_files=rel_files, granularity="micro", dry_run=True, emit_ledger=False)
    assert compiled["ok"] is True
    handoff = plan_collision_free_worktree_handoff(
        repo,
        lanes=compiled["micro_lanes"],
        wave_id="w-p13",
        worktree_root=tmp_path / "wt",
        dry_run=True,
        emit_ledger=False,
    )
    assert handoff["ok"] is True
    emitted_slots = {wt["slot"] for wt in handoff["worktrees"]}
    compiler_slots = {ln["slot"] for ln in compiled["micro_lanes"]}
    assert emitted_slots == compiler_slots
    deps_seen = 0
    for wt in handoff["worktrees"]:
        for dep in wt["dependencies"]:
            deps_seen += 1
            assert dep in emitted_slots, f"Dependency {dep} missing from emitted worktrees {emitted_slots}"
    assert deps_seen >= 1


def test_p1_1_unmatched_scope_not_train_ready_and_handoff_rejects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(tmp_path / "ops"))

    disp = run_dispatch(
        repo,
        scope=["doesntexist.py"],
        granularity="micro",
        execute=False,
        emit_ledger=False,
        worktree_root=tmp_path / "wt",
        pr_numbers=["42"],
    )
    assert disp["plan"]["ok"] is False
    assert disp["reflex"]["decision"] == "hold"
    assert disp["train_handoff"]["ready"] is False

    plan_path = repo / ".ops" / "rejected_plan.json"
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    plan_path.write_text(json.dumps(disp["plan"], indent=2), encoding="utf-8")

    handoff = run_handoff(
        repo,
        plan_path=plan_path,
        worktree_root=tmp_path / "wt",
        pr_numbers=["42"],
        dry_run=True,
        emit_ledger=False,
    )
    assert handoff["ok"] is False
    assert handoff["train_handoff"]["ready"] is False


def test_p1_2_cyclic_barrel_blocks_manifest_publication_and_dag(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    rel_files = [
        "a/index.ts",
        "b/index.ts",
    ]
    _write_file(repo / "a/index.ts", "import { b } from '../b/index';\nexport const a = b;\n")
    _write_file(repo / "b/index.ts", "import { a } from '../a/index';\nexport const b = a;\n")

    out_dir = tmp_path / "out"
    board_out = out_dir / "board.json"
    manifest_out = out_dir / "manifest.json"
    briefs_dir = out_dir / "briefs"

    compiled = compile_parallel_wave(
        repo,
        target_files=rel_files,
        granularity="micro",
        dry_run=False,
        emit_ledger=False,
        output_dir=out_dir,
        briefs_dir=briefs_dir,
        board_plan_out=board_out,
        bus_manifest_out=manifest_out,
    )
    assert compiled["ok"] is False
    assert compiled["disjoint_verified"] is False
    assert not board_out.exists()
    assert not manifest_out.exists()
    assert not briefs_dir.exists() or not any(briefs_dir.iterdir())
    exec_dag = compiled["execution_dag"]
    assert exec_dag["disjoint_verified"] is False
    assert exec_dag["lanes"] == []
    assert exec_dag["dependencies"] == {}
    assert exec_dag["contention_risk"].get("unserialized_barrel_edges")


def test_p1_3_mixed_file_and_glob_ownership_fails_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    lanes = [
        {"slot": "lane-a", "files": [], "owned_globs": ["pkg/**"]},
        {"slot": "lane-b", "files": ["pkg/shared.py"], "owned_globs": ["tests/**"]},
    ]
    reflex = evaluate_autonomic_shatter_reflex(
        repo, lanes=lanes, dry_run=True, emit_ledger=False
    )
    assert reflex["decision"] == "hold"
    assert reflex["ok"] is False

    handoff = plan_collision_free_worktree_handoff(
        repo, lanes=lanes, wave_id="w-p13-mix", worktree_root=tmp_path / "wt", dry_run=True, emit_ledger=False
    )
    assert handoff["ok"] is False
    assert handoff["collision_free"] is False
    assert any(o.get("type") == "file_glob_overlap" for o in handoff["overlaps"])


def test_p1_4_windows_drive_qualified_absolute_path_rejected(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    abs_win = "C:\\repo\\fractalpus\\bus\\shatter.py"
    lanes = [
        {"slot": "lane-a", "files": ["fractalpus/bus/shatter.py"], "owned_globs": ["fractalpus/bus/shatter.py"]},
        {"slot": "lane-b", "files": [abs_win], "owned_globs": [abs_win]},
    ]
    handoff = plan_collision_free_worktree_handoff(
        repo, lanes=lanes, wave_id="w-p14", worktree_root=tmp_path / "wt", dry_run=True, emit_ledger=False
    )
    assert handoff["ok"] is False
    assert handoff["collision_free"] is False
    assert any(o.get("type") == "invalid_path" for o in handoff["overlaps"])


def test_p1_5_case_insensitive_slot_worktree_collision_rejected(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    lanes = [
        {"slot": "ABC", "files": ["pkg_a/a.py"], "owned_globs": ["pkg_a/a.py"]},
        {"slot": "abc", "files": ["pkg_b/b.py"], "owned_globs": ["pkg_b/b.py"]},
    ]
    handoff = plan_collision_free_worktree_handoff(
        repo, lanes=lanes, wave_id="w-p15", worktree_root=tmp_path / "wt", dry_run=True, emit_ledger=False
    )
    assert handoff["ok"] is False
    assert handoff["collision_free"] is False
    assert handoff["worktrees"] == []


def test_p1_6_explicit_lanes_cyclic_dependencies_rejected(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    lanes = [
        {"slot": "lane-a", "files": ["a.py"], "owned_globs": ["a.py"], "dependencies": ["lane-b"]},
        {"slot": "lane-b", "files": ["b.py"], "owned_globs": ["b.py"], "dependencies": ["lane-a"]},
    ]
    reflex = evaluate_autonomic_shatter_reflex(
        repo, lanes=lanes, dry_run=True, emit_ledger=False
    )
    assert reflex["decision"] == "hold"
    assert reflex["ok"] is False

    handoff = plan_collision_free_worktree_handoff(
        repo, lanes=lanes, wave_id="w-p16", worktree_root=tmp_path / "wt", dry_run=True, emit_ledger=False
    )
    assert handoff["ok"] is False
    assert handoff["collision_free"] is False
    assert any(o.get("type") == "cyclic_dependency" for o in handoff["overlaps"])


def test_p2_7_acyclic_orphan_barrel_chain_avoids_artificial_cycle(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    rel_files = [
        "a/index.ts",
        "b/index.ts",
        "a/leaf.ts",
    ]
    _write_file(repo / "a/index.ts", "import { b } from '../b/index';\nexport const a = b;\n")
    _write_file(repo / "b/index.ts", "import { leaf } from '../a/leaf';\nexport const b = leaf;\n")
    _write_file(repo / "a/leaf.ts", "export const leaf = 1;\n")

    compiled = compile_parallel_wave(repo, target_files=rel_files, granularity="micro", dry_run=True, emit_ledger=False)
    assert compiled["ok"] is True
    _assert_acyclic(compiled["micro_lanes"])


def test_p2_8_dispatch_escalate_does_not_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess as sp

    repo = tmp_path / "repo"
    _write_file(repo / "pkg_only/solo.py", "X = 1\n")
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(tmp_path / "ops"))

    called = False
    orig_run = sp.run

    def _fake_run(*args: Any, **kwargs: Any) -> Any:
        nonlocal called
        cmd = args[0] if args else kwargs.get("args", ())
        if isinstance(cmd, (list, tuple)) and "bus" in cmd and "launch" in cmd:
            called = True
            raise AssertionError("bus launch must not be invoked when reflex is escalate")
        return orig_run(*args, **kwargs)

    monkeypatch.setattr(sp, "run", _fake_run)
    disp = run_dispatch(
        repo,
        scope=["pkg_only/solo.py"],
        granularity="micro",
        execute=True,
        emit_ledger=False,
        worktree_root=tmp_path / "wt",
    )
    assert disp["reflex"]["decision"] == "escalate"
    assert disp["dispatched"] is False
    assert called is False


def test_p2_9_reflex_emits_hold_when_plan_ok_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    ops_dir = tmp_path / "ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    lanes = [
        {"slot": "lane-a", "files": ["pkg_a/a.py"], "owned_globs": ["pkg_a/a.py"]},
        {"slot": "lane-b", "files": ["pkg_b/b.py"], "owned_globs": ["pkg_b/b.py"]},
    ]
    res = evaluate_autonomic_shatter_reflex(
        repo,
        lanes=lanes,
        plan_ok=False,
        plan_error="cone audit rejected",
        dry_run=False,
        emit_ledger=True,
    )
    assert res["decision"] == "hold"
    assert res["ok"] is False
    assert "cone audit rejected" in res["reason"]


def test_p2_10_empty_ownership_lanes_fail_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    reflex = evaluate_autonomic_shatter_reflex(
        repo, lanes=[{}, {}], dry_run=True, emit_ledger=False
    )
    assert reflex["decision"] == "hold"
    assert reflex["ok"] is False
    assert any(o.get("type") == "empty_ownership" for o in reflex["overlaps"])


def test_p2_11_run_handoff_rejects_mismatched_repo_root(tmp_path: Path) -> None:
    actual_repo = tmp_path / "actual"
    other_repo = tmp_path / "other"
    actual_repo.mkdir()
    other_repo.mkdir()

    plan_path = other_repo / "plan.json"
    plan_data = {
        "schema_version": "ShatterSlicePlanV1",
        "ok": True,
        "disjoint_verified": True,
        "repo_root": str(actual_repo.resolve()),
        "wave_id": "w-p211",
        "slices": [
            {"slice_id": "s-1", "files": ["pkg/a.py"], "owned_globs": ["pkg/a.py"]},
        ],
    }
    plan_path.write_text(json.dumps(plan_data, indent=2), encoding="utf-8")

    handoff = run_handoff(
        other_repo,
        plan_path=plan_path,
        worktree_root=tmp_path / "wt",
        dry_run=True,
        emit_ledger=False,
    )
    assert handoff["ok"] is False
    assert handoff["collision_free"] is False
    assert "repo_root" in str(handoff.get("error") or "")


def test_r3_p1_1_mixed_starstar_glob_and_case_variant_collides(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    lanes = [
        {"slot": "lane-a", "files": [], "owned_globs": ["pkg/**/*.py"]},
        {"slot": "lane-b", "files": ["pkg/x.py"], "owned_globs": ["tests/**"]},
    ]
    reflex = evaluate_autonomic_shatter_reflex(
        repo, lanes=lanes, dry_run=True, emit_ledger=False
    )
    assert reflex["decision"] == "hold"
    assert reflex["ok"] is False

    handoff = plan_collision_free_worktree_handoff(
        repo, lanes=lanes, wave_id="w-r3-p11", worktree_root=tmp_path / "wt", pr_numbers=["41"], dry_run=True, emit_ledger=False
    )
    assert handoff["ok"] is False
    assert handoff["collision_free"] is False
    assert handoff["train_handoff"]["ready"] is False

    case_lanes = [
        {"slot": "lane-a", "files": [], "owned_globs": ["pkg/**/*.py"]},
        {"slot": "lane-b", "files": ["Pkg/X.py"], "owned_globs": ["tests/**"]},
    ]
    case_handoff = plan_collision_free_worktree_handoff(
        repo, lanes=case_lanes, wave_id="w-r3-p11c", worktree_root=tmp_path / "wt", pr_numbers=["41"], dry_run=True, emit_ledger=False
    )
    assert case_handoff["ok"] is False
    assert case_handoff["collision_free"] is False
    assert case_handoff["train_handoff"]["ready"] is False


def test_r3_p1_2_escalated_dispatch_preserves_sentinel_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _write_file(repo / "pkg_only/solo.py", "X = 1\n")
    sentinel = tmp_path / "sentinel_manifest.json"
    sentinel_text = '{"sentinel": "keep-me"}\n'
    sentinel.write_text(sentinel_text, encoding="utf-8")
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(tmp_path / "ops"))

    disp = run_dispatch(
        repo,
        scope=["pkg_only/solo.py"],
        granularity="micro",
        manifest_out=sentinel,
        execute=True,
        emit_ledger=False,
        worktree_root=tmp_path / "wt",
        pr_numbers=["41"],
    )
    assert disp["reflex"]["decision"] == "escalate"
    assert disp["dispatched"] is False
    assert disp["train_handoff"]["ready"] is False
    assert sentinel.read_text(encoding="utf-8") == sentinel_text


def test_r3_p1_3_unverified_or_overlapping_saved_plan_fails_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    unverified_plan = repo / "unverified.json"
    unverified_plan.write_text(json.dumps({"slices": [{"files": ["example.py"]}]}), encoding="utf-8")
    res1 = run_handoff(
        repo,
        plan_path=unverified_plan,
        worktree_root=tmp_path / "wt",
        pr_numbers=["41"],
        dry_run=True,
        emit_ledger=False,
    )
    assert res1["ok"] is False
    assert res1["disjoint_verified"] is False
    assert res1["train_handoff"]["ready"] is False

    overlap_plan = repo / "overlap.json"
    overlap_plan.write_text(
        json.dumps(
            {
                "ok": True,
                "disjoint_verified": True,
                "overlap_count": 1,
                "slices": [{"slice_id": "s1", "files": ["example.py"], "owned_globs": ["example.py"]}],
            }
        ),
        encoding="utf-8",
    )
    res2 = run_handoff(
        repo,
        plan_path=overlap_plan,
        worktree_root=tmp_path / "wt",
        pr_numbers=["41"],
        dry_run=True,
        emit_ledger=False,
    )
    assert res2["ok"] is False
    assert res2["train_handoff"]["ready"] is False


def test_r3_p1_4_root_ts_barrel_cycle_detected(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _write_file(repo / "index.ts", "import { b } from './b';\nexport const a = b;\n")
    _write_file(repo / "b.ts", "import { a } from './index';\nexport const b = a;\n")

    compiled = compile_parallel_wave(
        repo,
        target_files=["index.ts", "b.ts"],
        granularity="micro",
        dry_run=True,
        emit_ledger=False,
    )
    assert compiled["ok"] is False
    assert compiled["disjoint_verified"] is False
    assert compiled["stage2_cone_audit"]["safe_for_parallel_dispatch"] is False


def test_r3_p1_5_unsafe_sequential_dag_suppresses_manifest_write(tmp_path: Path) -> None:
    """Valid acyclic sequential DAG still writes manifests; hard cycles still suppress them."""
    repo = tmp_path / "repo"
    _write_file(repo / "a/index.ts", "import { b } from '../b/index';\nexport const a = b;\n")
    _write_file(repo / "b/index.ts", "export const b = 1;\n")

    out_dir = tmp_path / "out"
    manifest_out = out_dir / "manifest.json"
    compiled = compile_parallel_wave(
        repo,
        target_files=["a/index.ts", "b/index.ts"],
        granularity="micro",
        dry_run=False,
        emit_ledger=False,
        output_dir=out_dir,
        bus_manifest_out=manifest_out,
    )
    assert compiled["stage2_cone_audit"]["safe_for_parallel_dispatch"] is False
    assert compiled["execution_dag"]["dependencies"]
    assert compiled["ok"] is True
    assert manifest_out.exists()
    assert (out_dir / "bus_launch_manifest.json").exists()


def test_r3_p1_6_existing_worktree_dir_fails_collision_check(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    wt_root = tmp_path / "wt"
    existing_dir = wt_root / "w-r3-p16-lane-a"
    existing_dir.mkdir(parents=True)

    handoff = plan_collision_free_worktree_handoff(
        repo,
        lanes=[{"slot": "lane-a", "files": ["pkg/a.py"], "owned_globs": ["pkg/a.py"]}],
        wave_id="w-r3-p16",
        worktree_root=wt_root,
        pr_numbers=["41"],
        dry_run=True,
        emit_ledger=False,
    )
    assert handoff["ok"] is False
    assert handoff["collision_free"] is False
    assert handoff["train_handoff"]["ready"] is False
    assert any(o.get("type") == "existing_worktree" for o in handoff["overlaps"])


def test_r3_p2_7_single_cluster_barrel_fold_skips_artificial_cycle(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _write_file(repo / "a/index.ts", "import { b } from '../b/index';\nimport { leaf } from './leaf';\nexport const a = b + leaf;\n")
    _write_file(repo / "b/index.ts", "import { leaf } from '../a/leaf';\nexport const b = leaf;\n")
    _write_file(repo / "a/leaf.ts", "export const leaf = 1;\n")

    compiled = compile_parallel_wave(
        repo,
        target_files=["a/index.ts", "b/index.ts", "a/leaf.ts"],
        granularity="micro",
        dry_run=True,
        emit_ledger=False,
    )
    assert compiled["ok"] is True
    _assert_acyclic(compiled["micro_lanes"])


def test_r3_p2_9_malformed_ownership_and_non_dict_slice_fail_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    lanes = [
        {"slot": "bad-dot", "files": ["."], "owned_globs": []},
        "not-a-dict",
        {"slot": "good", "files": ["pkg/a.py"], "owned_globs": ["pkg/a.py"]},
    ]
    reflex = evaluate_autonomic_shatter_reflex(
        repo, lanes=lanes, dry_run=True, emit_ledger=False  # type: ignore[arg-type]
    )
    assert reflex["decision"] == "hold"
    assert reflex["ok"] is False
    assert any(o.get("type") == "invalid_path" for o in reflex["overlaps"])
    assert any(o.get("type") == "invalid_lane_spec" for o in reflex["overlaps"])


def test_r3_p2_10_worktree_commands_emit_argv_and_quote_spaces(tmp_path: Path) -> None:
    repo = tmp_path / "My Repo"
    repo.mkdir()
    wt_root = tmp_path / "My Trees"
    handoff = plan_collision_free_worktree_handoff(
        repo,
        lanes=[{"slot": "lane-a", "files": ["pkg/a.py"], "owned_globs": ["pkg/a.py"]}],
        wave_id="w-r3-p210",
        worktree_root=wt_root,
        dry_run=True,
        emit_ledger=False,
    )
    assert handoff["ok"] is True
    wt = handoff["worktrees"][0]
    assert isinstance(wt["create_argv"], list)
    assert isinstance(wt["cleanup_argv"], list)
    assert repo.as_posix() in wt["create_argv"]
    assert f'"{repo.as_posix()}"' in wt["create_command"] or f"'{repo.as_posix()}'" in wt["create_command"]
    assert f'"{wt["worktree_path"]}"' in wt["cleanup_command"] or f"'{wt['worktree_path']}'" in wt["cleanup_command"]
