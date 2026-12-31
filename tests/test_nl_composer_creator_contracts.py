"""Behavioral contract tests for nl_composer_v2 and nl_creator (DAG & Bucket-A hygiene)."""

from __future__ import annotations

import pytest

from fractalpus.smartscripts.dag import PLAN_SCHEMA_VERSION, DagValidationError
from fractalpus.smartscripts.nl_composer_v2 import (
    ComposedDagValidationError,
    DeoptPolicy,
    UnsafeIntentError,
    compose_nl_to_dag,
    validate_composed_dag,
    validate_safety_rails,
)
from fractalpus.smartscripts.nl_creator import (
    compile_nl_to_smartscript,
    dry_run_plan,
    run_safety_checks,
    save_custom_smartscript,
)
from fractalpus.smartscripts.port_graph import PackPortNode, PortSpec


def _synthetic_win_host_path() -> str:
    return "C:" + "\\" + "Users" + "\\" + "alice" + "\\" + "project"


def _synthetic_mac_host_path() -> str:
    return "/" + "Users" + "/" + "alice" + "/" + "project"


def _synthetic_linux_host_path() -> str:
    return "/" + "home" + "/" + "alice" + "/" + "project"


def _sample_catalog() -> list[PackPortNode]:
    return [
        PackPortNode(
            pack_id="depot/lint@1.0.0",
            name="lint-check",
            category="quality",
            description="Run lint check on changed python files",
            tags=("lint", "python", "quality"),
            consumes=(PortSpec(port="changed_files", schema_type="FileList"),),
            produces=(PortSpec(port="lint_report", schema_type="Report"),),
        ),
        PackPortNode(
            pack_id="depot/test@1.0.0",
            name="unit-test",
            category="quality",
            description="Run pytest unit tests on changed python files",
            tags=("pytest", "test", "python"),
            consumes=(PortSpec(port="lint_report", schema_type="Report"),),
            produces=(PortSpec(port="test_report", schema_type="Report"),),
        ),
    ]


class TestComposerV2DagContracts:
    def test_cycle_detection_fails_closed(self) -> None:
        dag = {
            "schema_version": PLAN_SCHEMA_VERSION,
            "deopt": {"on_error": "bailout"},
            "steps": [
                {"id": "step_a", "uses": "depot/lint@1.0.0", "depends_on": ["step_b"]},
                {"id": "step_b", "uses": "depot/test@1.0.0", "depends_on": ["step_a"]},
            ],
        }
        result = validate_composed_dag(dag)
        assert not result["ok"]
        assert any("cycle" in err.lower() for err in result["errors"])

        with pytest.raises(ComposedDagValidationError):
            validate_composed_dag(dag, raise_on_error=True)

    def test_missing_dependency_rejected(self) -> None:
        dag = {
            "schema_version": PLAN_SCHEMA_VERSION,
            "deopt": {"on_error": "bailout"},
            "steps": [
                {"id": "step_a", "uses": "depot/lint@1.0.0", "depends_on": ["nonexistent"]},
            ],
        }
        result = validate_composed_dag(dag)
        assert not result["ok"]
        assert any("unknown step" in err.lower() for err in result["errors"])

    def test_deterministic_topo_order_independent_of_input_order(self) -> None:
        steps_ab = [
            {"id": "step_a", "uses": "depot/lint@1.0.0", "depends_on": []},
            {"id": "step_b", "uses": "depot/test@1.0.0", "depends_on": []},
            {"id": "step_c", "uses": "depot/test@1.0.0", "depends_on": ["step_b", "step_a"]},
        ]
        steps_ba = [
            {"id": "step_c", "uses": "depot/test@1.0.0", "depends_on": ["step_a", "step_b"]},
            {"id": "step_b", "uses": "depot/test@1.0.0", "depends_on": []},
            {"id": "step_a", "uses": "depot/lint@1.0.0", "depends_on": []},
        ]
        res_1 = validate_composed_dag(
            {"schema_version": PLAN_SCHEMA_VERSION, "deopt": {"on_error": "bailout"}, "steps": steps_ab}
        )
        res_2 = validate_composed_dag(
            {"schema_version": PLAN_SCHEMA_VERSION, "deopt": {"on_error": "bailout"}, "steps": steps_ba}
        )
        assert res_1["ok"] and res_2["ok"]
        assert res_1["topo_order"] == res_2["topo_order"]

    def test_compose_idempotent_with_fixed_catalog(self) -> None:
        catalog = _sample_catalog()
        policy = DeoptPolicy(on_error="bailout")
        first = compose_nl_to_dag(
            "lint and pytest changed python files",
            name="lint-and-test",
            catalog=catalog,
            deopt_policy=policy,
        )
        second = compose_nl_to_dag(
            "lint and pytest changed python files",
            name="lint-and-test",
            catalog=catalog,
            deopt_policy=policy,
        )
        assert first.ok and second.ok
        assert first.dag["steps"] == second.dag["steps"]
        assert first.dag["edges"] == second.dag["edges"]
        assert first.dag["topo_order"] == second.dag["topo_order"]

    def test_bucket_a_host_path_leakage_blocked(self) -> None:
        for leaked in (_synthetic_win_host_path(), _synthetic_mac_host_path(), _synthetic_linux_host_path()):
            checks = validate_safety_rails(f"lint files in {leaked}")
            host_check = next(c for c in checks if c["check"] == "s0_no_host_path_leakage")
            assert host_check["status"] == "fail"

            with pytest.raises(UnsafeIntentError):
                compose_nl_to_dag(
                    f"lint files in {leaked}",
                    catalog=_sample_catalog(),
                    fail_closed=True,
                )


class TestNLCreatorContracts:
    def test_compile_offline_is_idempotent_and_edges_sorted(self) -> None:
        desc = "Find changed python files, run ruff lint, run pytest, and summarize diff"
        m1 = compile_nl_to_smartscript(desc, name="check-flow", offline=True)
        m2 = compile_nl_to_smartscript(desc, name="check-flow", offline=True)

        assert m1["schema_version"] == PLAN_SCHEMA_VERSION
        assert m1["nodes"] == m2["nodes"]
        assert m1["edges"] == m2["edges"]
        assert m1["topo_order"] == m2["topo_order"]
        edge_keys = [(e["from"], e["to"]) for e in m1["edges"]]
        assert edge_keys == sorted(edge_keys)

        plan_1 = dry_run_plan(m1)
        plan_2 = dry_run_plan(m2)
        assert plan_1["canonical_hash"] == plan_2["canonical_hash"]

    def test_invalid_empty_description_fails_closed(self) -> None:
        with pytest.raises(ValueError):
            compile_nl_to_smartscript("   ", offline=True)

    def test_bucket_a_host_path_blocked_in_manifest_and_save(self, tmp_path) -> None:
        for leaked in (_synthetic_win_host_path(), _synthetic_mac_host_path(), _synthetic_linux_host_path()):
            manifest = compile_nl_to_smartscript(
                f"run pytest in {leaked}",
                name="leaked-path",
                offline=True,
            )
            checks = run_safety_checks(manifest)
            host_check = next(c for c in checks if c["check"] == "no_host_path_leakage")
            assert host_check["status"] == "fail"

            with pytest.raises(DagValidationError):
                save_custom_smartscript(manifest, repo_root=tmp_path)
