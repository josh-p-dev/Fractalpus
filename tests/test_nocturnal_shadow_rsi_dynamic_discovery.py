"""Dynamic discovery and anti-fossilization behavioral tests for nocturnal shadow RSI."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

from fractalpus.arena import gepa_evolve_loop
from fractalpus.arena.frontier_tasks import (
    FrontierAxisResult,
    _AXIS_NAMES,
    get_axis_names,
    get_registered_frontier_axes,
    register_frontier_axis,
    run_axis_3_anti_fossilization,
    run_frontier_suite,
    unregister_frontier_axis,
)
from fractalpus.arena.organ_discovery import (
    build_dynamic_organ_inventory,
    discover_arena_submodules,
    discover_registered_organs,
)
from fractalpus.rsi.pareto_evolver import (
    FirewallCheckResult,
    JevReflectionResult,
    MutationProposalRecord,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_sample_proposal() -> MutationProposalRecord:
    reflection = JevReflectionResult(
        evidence_class="synthetic_unit",
        call_id=None,
        model=None,
        status="ok",
        input_tokens=128,
        output_tokens=64,
        est_cost_usd=0.0,
        latency_ms=10.0,
        rationale="Improve guidance clarity.",
        recommended_axis="clarity",
        recommended_action="clarify_instructions",
    )
    firewall = FirewallCheckResult(
        allowed=True,
        target_path="prompts/example.md",
        violations=(),
        rail_blocked=False,
        privacy_blocked=False,
        eval_harness_blocked=False,
        anti_theater_blocked=False,
        char_budget_exceeded=False,
        duplicate_rejected=False,
        patch_sha256="a" * 64,
    )
    return MutationProposalRecord(
        proposal_id="prop-dynamic-discovery-001",
        artifact_kind="prompt_cell",
        target_path="prompts/example.md",
        parent_id=None,
        before_text="Original guidance.",
        after_text="Original guidance.\nAdd pareto anti-fossil latency guidance.",
        patch_sha256="a" * 64,
        char_budget_delta=48,
        rationale="Concise structured guidance update.",
        reflection=reflection,
        firewall=firewall,
        created_utc="2026-01-01T00:00:00Z",
    )


def _has_top_level_axis_names_dict_literal(tree: ast.Module) -> bool:
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if "_AXIS_NAMES" in targets and isinstance(node.value, ast.Dict):
                return True
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id == "_AXIS_NAMES" and isinstance(node.value, ast.Dict):
                return True
    return False


def _is_hardcoded_three_axis_iter(node: ast.AST) -> bool:
    if isinstance(node, ast.Tuple) and len(node.elts) == 3:
        vals = [e.value for e in node.elts if isinstance(e, ast.Constant)]
        return vals == [1, 2, 3]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        if node.func.id == "range" and len(node.args) == 1:
            arg = node.args[0]
            return isinstance(arg, ast.Constant) and arg.value == 3
    return False


def _extract_top_level_all_node(tree: ast.Module) -> ast.AST | None:
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if "__all__" in targets:
                return node.value
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id == "__all__":
                return node.value
    return None


def test_drop_in_frontier_axis_discovery_and_gepa_zero_truncation() -> None:
    """Gate 1: Dynamically registered frontier axes flow through suite and GEPA."""
    try:
        @register_frontier_axis(99, "synthetic_chaos_probe")
        def _synthetic_axis_99(
            target_root: Path | str,
            *,
            timeout_s: float = 60.0,
        ) -> FrontierAxisResult:
            _ = (target_root, timeout_s)
            return FrontierAxisResult(
                axis_id=99,
                axis_name="synthetic_chaos_probe",
                passed=True,
                score=0.95,
                latency_ms=1.5,
                cost_usd=0.0,
                critical_ok=True,
                metrics={"synthetic_probe": True},
            )

        axis_names = get_axis_names()
        assert 99 in axis_names
        assert axis_names[99] == "synthetic_chaos_probe"
        assert 4 in axis_names
        assert axis_names[4] == "red_team_chaos"
        assert _AXIS_NAMES[99] == "synthetic_chaos_probe"
        assert 99 in get_registered_frontier_axes()

        receipt = run_frontier_suite(REPO_ROOT, axes=None, timeout_s=30.0)
        receipt_ids = {axis.axis_id for axis in receipt.axes}
        assert 99 in receipt_ids
        assert 4 in receipt_ids
        axis_99 = next(axis for axis in receipt.axes if axis.axis_id == 99)
        assert axis_99.axis_name == "synthetic_chaos_probe"
        assert axis_99.passed is True

        baseline = gepa_evolve_loop._build_default_baseline_receipt(str(REPO_ROOT))
        baseline_ids = {axis.axis_id for axis in baseline.axes}
        assert 4 in baseline_ids
        assert 99 in baseline_ids

        evaluated = gepa_evolve_loop.evaluate_candidate_on_holdout(
            _make_sample_proposal(),
            generation=1,
            base_receipt=None,
            repo_root=REPO_ROOT,
        )
        eval_ids = {axis.axis_id for axis in evaluated.axes}
        assert 4 in eval_ids
        assert 99 in eval_ids
    finally:
        unregister_frontier_axis(99)

    assert 99 not in get_axis_names()


def test_drop_in_organ_probe_discovery_from_temp_directory(tmp_path: Path) -> None:
    """Gate 2: Drop-in organ probe modules are auto-discovered without edits."""
    probe_file = tmp_path / "synthetic_m3_probe.py"
    probe_file.write_text(
        "\n".join(
            [
                "from __future__ import annotations",
                "from typing import Any",
                "from fractalpus.organ_probes import register_organ_probe",
                "",
                '@register_organ_probe(',
                '    id="synthetic_m3_probe",',
                '    name="Synthetic M3 Probe",',
                "    required=False,",
                "    optional_until_merged=True,",
                "    order=999,",
                ")",
                "def audit_synthetic_m3(ctx: Any) -> dict[str, Any]:",
                "    _ = ctx",
                '    return {"active": True, "detail": "synthetic_ok"}',
                "",
            ]
        ),
        encoding="utf-8",
    )

    discovered = discover_registered_organs(package_dir=tmp_path)
    by_id = {str(item.get("id")): item for item in discovered}
    assert "synthetic_m3_probe" in by_id
    record = by_id["synthetic_m3_probe"]
    assert record["name"] == "Synthetic M3 Probe"
    assert record["required"] is False
    assert record["optional_until_merged"] is True
    assert record["order"] == 999

    inventory = build_dynamic_organ_inventory(package_dir=tmp_path)
    assert isinstance(inventory, dict)
    assert "synthetic_m3_probe" in inventory.get("organ_ids", ())


def test_dynamic_arena_submodule_discovery_temp_and_live(tmp_path: Path) -> None:
    """Gate 3: Arena submodule discovery includes public modules and skips private ones."""
    (tmp_path / "synthetic_arena_cell.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "_private_helper.py").write_text("SECRET = 2\n", encoding="utf-8")

    discovered_tmp = discover_arena_submodules(package_path=tmp_path)
    assert "synthetic_arena_cell" in discovered_tmp
    assert "_private_helper" not in discovered_tmp

    discovered_live = discover_arena_submodules()
    assert "organ_discovery" in discovered_live
    assert "frontier_tasks" in discovered_live
    assert "gepa_evolve_loop" in discovered_live


def test_axis_3_emits_dynamic_organ_inventory_telemetry() -> None:
    """Gate 4: Axis 3 reports live dynamic organ and arena submodule inventory."""
    result = run_axis_3_anti_fossilization(REPO_ROOT, timeout_s=30.0)
    assert result.metrics["dynamic_organ_count"] > 0
    assert result.metrics["dynamic_arena_submodule_count"] > 0

    inventory = result.details.get("dynamic_organ_inventory")
    assert isinstance(inventory, dict)
    assert len(inventory.get("organ_ids", ())) > 0
    assert len(inventory.get("arena_submodules", ())) > 0


def test_ast_anti_fossilization_invariants_across_arena_modules() -> None:
    """Gate 5: AST invariants prevent hardcoded axis dicts and truncated loops."""
    gepa_path = REPO_ROOT / "fractalpus" / "arena" / "gepa_evolve_loop.py"
    gepa_tree = ast.parse(gepa_path.read_text(encoding="utf-8"))
    assert not _has_top_level_axis_names_dict_literal(gepa_tree)

    imports_get_axis_names = False
    for node in ast.walk(gepa_tree):
        if isinstance(node, ast.ImportFrom) and node.module == "fractalpus.arena.frontier_tasks":
            if any(alias.name == "get_axis_names" for alias in node.names):
                imports_get_axis_names = True
        if isinstance(node, ast.For):
            assert not _is_hardcoded_three_axis_iter(node.iter)
    assert imports_get_axis_names

    frontier_path = REPO_ROOT / "fractalpus" / "arena" / "frontier_tasks.py"
    frontier_tree = ast.parse(frontier_path.read_text(encoding="utf-8"))
    assert not _has_top_level_axis_names_dict_literal(frontier_tree)
    defined_funcs = {
        node.name for node in frontier_tree.body if isinstance(node, ast.FunctionDef)
    }
    for required_fn in (
        "register_frontier_axis",
        "unregister_frontier_axis",
        "get_registered_frontier_axes",
        "get_axis_names",
    ):
        assert required_fn in defined_funcs

    discovery_path = REPO_ROOT / "fractalpus" / "arena" / "organ_discovery.py"
    discovery_tree = ast.parse(discovery_path.read_text(encoding="utf-8"))
    all_node = _extract_top_level_all_node(discovery_tree)
    assert isinstance(all_node, (ast.Tuple, ast.List))
    assert len(all_node.elts) > 0
