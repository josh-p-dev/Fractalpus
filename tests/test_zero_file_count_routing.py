"""Behavioral tests for zero-file-count semantic coupling routing (Issue #4442)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bus.launch_cells.gates import _enforce_plan_contract_gate
from fractalpus.routing.canonical_router import evaluate_semantic_coupling_route
from scripts.config_loader import (
    MODEL_SLUG_JEV_1_16_0,
    load_config,
    resolve_topology,
)


def _create_disjoint_leaf_files(root: Path, count: int = 60) -> list[str]:
    """Create ``count`` independent leaf Python modules with zero cross-imports."""
    leaf_dir = root / "fractalpus" / "leaf_mod"
    leaf_dir.mkdir(parents=True, exist_ok=True)
    rel_paths: list[str] = []
    for i in range(count):
        rel = f"fractalpus/leaf_mod/file_{i:02d}.py"
        (root / rel).write_text(
            f'"""Leaf module {i}."""\n\n\ndef value_{i}() -> int:\n    return {i}\n',
            encoding="utf-8",
        )
        rel_paths.append(rel)
    return rel_paths


def test_disjoint_60_file_codemod_routes_to_sniper_fast_lane(tmp_path: Path) -> None:
    paths = _create_disjoint_leaf_files(tmp_path, count=60)

    result = evaluate_semantic_coupling_route(paths, repo_root=tmp_path)

    assert result.topology == "sniper_fast_lane"
    assert result.requires_planner_council is False
    assert result.touches_control_plane is False
    assert result.intelligence_source == "deterministic_ast_coupling"


def test_enforce_plan_contract_gate_allows_disjoint_60_file_codemod(
    tmp_path: Path,
) -> None:
    paths = _create_disjoint_leaf_files(tmp_path, count=60)

    res = _enforce_plan_contract_gate(
        repo_root=tmp_path,
        ops_dir=None,
        work_id="w-disjoint-60",
        target_paths=paths,
        planned_globs=(),
        lane_count=1,
    )

    assert res["ok"] is True
    assert res["skipped"] is True
    assert res["semantic_route"] == "sniper_fast_lane"


def test_coupled_cross_subsystem_control_plane_edit_escalates_to_four_tier(
    tmp_path: Path,
) -> None:
    hooks_dir = tmp_path / "hooks"
    routing_dir = tmp_path / "fractalpus" / "routing"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    routing_dir.mkdir(parents=True, exist_ok=True)

    guard_rel = "hooks/my_guard.py"
    helper_rel = "fractalpus/routing/helper.py"
    (tmp_path / helper_rel).write_text(
        "def allow() -> bool:\n    return True\n",
        encoding="utf-8",
    )
    (tmp_path / guard_rel).write_text(
        "from fractalpus.routing.helper import allow\n\n\ndef check() -> bool:\n    return allow()\n",
        encoding="utf-8",
    )
    paths = [guard_rel, helper_rel]

    result = evaluate_semantic_coupling_route(paths, repo_root=tmp_path)

    assert result.topology == "four_tier_with_council"
    assert result.requires_planner_council is True
    assert result.touches_control_plane is True
    assert result.blast_radius == "cross_subsystem_control_plane"
    assert result.coupling_score > 0.0

    with pytest.raises(RuntimeError, match="PLAN_CONTRACT_REQUIRED"):
        _enforce_plan_contract_gate(
            repo_root=tmp_path,
            ops_dir=None,
            work_id="w-coupled-cp",
            target_paths=paths,
            planned_globs=(),
            lane_count=1,
        )


def test_legacy_config_with_sniper_max_files_ignored_and_non_blocking(
    tmp_path: Path,
) -> None:
    cfg_path = tmp_path / "legacy_config.json"
    cfg_path.write_text(
        json.dumps({"topology": {"sniper_max_files": 3}}),
        encoding="utf-8",
    )

    cfg = load_config(cwd=tmp_path, explicit_config_path=cfg_path)
    topo = resolve_topology(cwd=tmp_path, cfg=cfg)

    assert "sniper_max_files" not in topo

    paths = _create_disjoint_leaf_files(tmp_path, count=60)
    result = evaluate_semantic_coupling_route(paths, repo_root=tmp_path)
    assert result.topology == "sniper_fast_lane"


def test_jev_advisor_hook_uses_ssot_model_slug(tmp_path: Path) -> None:
    paths = _create_disjoint_leaf_files(tmp_path, count=3)
    captured: dict[str, Any] = {}

    def jev_advisor(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {
            "topology": "sniper_fast_lane",
            "requires_planner_council": False,
            "reason": "verified_disjoint",
        }

    result = evaluate_semantic_coupling_route(
        paths,
        repo_root=tmp_path,
        jev_advisor=jev_advisor,
    )

    assert captured["model"] == MODEL_SLUG_JEV_1_16_0
    assert result.intelligence_source == "jev_s1"
    assert result.model_slug == MODEL_SLUG_JEV_1_16_0
