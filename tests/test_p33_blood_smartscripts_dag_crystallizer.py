"""Tests for Blood S0 SmartScripts DAG scheduler, dependency-hash cache, and motif crystallizer."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.smartscripts import blood_motif_bridge, dag


def _diamond_nodes() -> list[dag.DagNode]:
    return [
        dag.DagNode(id="root", kind="det", spec={"command": "echo root"}),
        dag.DagNode(id="left", kind="det", depends_on=("root",), spec={"command": "echo left"}),
        dag.DagNode(id="right", kind="det", depends_on=("root",), spec={"command": "echo right"}),
        dag.DagNode(
            id="join",
            kind="det",
            depends_on=("left", "right"),
            spec={"command": "echo join"},
        ),
    ]


class TestScheduleDagS0:
    def test_diamond_dag_wave_grouping_python(self) -> None:
        res = dag.schedule_dag_s0("diamond-py", _diamond_nodes(), force_python=True)
        assert res["ok"] is True
        assert res["backend"] == blood_motif_bridge.BACKEND_PYTHON
        assert res["plan_id"] == "diamond-py"
        assert res["topo_order"][0] == "root"
        assert res["topo_order"][-1] == "join"
        assert set(res["topo_order"]) == {"root", "left", "right", "join"}
        assert len(res["waves"]) == 3
        assert res["waves"][0] == ["root"]
        assert set(res["waves"][1]) == {"left", "right"}
        assert res["waves"][2] == ["join"]
        assert len(res["node_dep_hashes"]) == 4
        assert isinstance(res["plan_dep_hash"], str) and len(res["plan_dep_hash"]) == 16

    def test_diamond_dag_native_if_available(self) -> None:
        bin_path, _ = blood_motif_bridge.resolve_smartscript_dag_s0_binary()
        res = dag.schedule_dag_s0("diamond-auto", _diamond_nodes(), force_python=False)
        assert res["ok"] is True
        if bin_path is not None:
            assert res["backend"] == blood_motif_bridge.BACKEND_BLOOD
        else:
            assert res["backend"] == blood_motif_bridge.BACKEND_PYTHON
        assert res["waves"][0] == ["root"]
        assert set(res["waves"][1]) == {"left", "right"}
        assert res["waves"][2] == ["join"]

    def test_cycle_rejected_raises_dag_validation_error(self) -> None:
        cyclic_nodes = [
            dag.DagNode(id="a", kind="det", depends_on=("b",), spec={"ref": "step_a"}),
            dag.DagNode(id="b", kind="det", depends_on=("a",), spec={"ref": "step_b"}),
        ]
        with pytest.raises(dag.DagValidationError):
            dag.schedule_dag_s0("cyclic-plan", cyclic_nodes, force_python=True)

    def test_missing_dependency_raises_dag_validation_error(self) -> None:
        missing_dep_nodes = [
            dag.DagNode(id="a", kind="det", depends_on=("ghost",), spec={"ref": "step_a"}),
        ]
        with pytest.raises(dag.DagValidationError):
            dag.schedule_dag_s0("missing-dep-plan", missing_dep_nodes, force_python=True)

    def test_duplicate_node_id_raises_dag_validation_error(self) -> None:
        dup_nodes = [
            dag.DagNode(id="dup", kind="det", spec={"ref": "x"}),
            dag.DagNode(id="dup", kind="det", spec={"ref": "y"}),
        ]
        with pytest.raises(dag.DagValidationError):
            dag.schedule_dag_s0("dup-plan", dup_nodes, force_python=True)


class TestComputeDependencyHashes:
    def test_cache_hit_stability_and_invalidation(self) -> None:
        plan_a = dag.compile_dag("cache-test", _diamond_nodes())
        plan_b = dag.compile_dag("cache-test", _diamond_nodes())

        first = dag.compute_dependency_hashes(plan_a, force_python=True)
        second = dag.compute_dependency_hashes(plan_b, force_python=True)

        assert first["ok"] is True
        assert second["ok"] is True
        assert second["cache_hit"] is True
        assert first["plan_dep_hash"] == second["plan_dep_hash"]
        assert first["node_dep_hashes"] == second["node_dep_hashes"]

        # Mutate a node spec -> canonical_hash changes -> cache miss & new plan_dep_hash.
        modified_nodes = [
            dag.DagNode(id="root", kind="det", spec={"command": "echo root_v2"}),
            dag.DagNode(id="left", kind="det", depends_on=("root",), spec={"command": "echo left"}),
            dag.DagNode(id="right", kind="det", depends_on=("root",), spec={"command": "echo right"}),
            dag.DagNode(
                id="join",
                kind="det",
                depends_on=("left", "right"),
                spec={"command": "echo join"},
            ),
        ]
        plan_modified = dag.compile_dag("cache-test", modified_nodes)
        third = dag.compute_dependency_hashes(plan_modified, force_python=True)
        assert third["cache_hit"] is False
        assert third["plan_dep_hash"] != first["plan_dep_hash"]
        assert third["node_dep_hashes"]["join"] != first["node_dep_hashes"]["join"]


class TestCrystallizeMotifsAndTrajectoryToDag:
    def test_crystallize_motifs_s0_scoring_and_sorting_python(self) -> None:
        tokens = [
            "git_status",
            "pytest_run",
            "ruff_check",
            "git_status",
            "pytest_run",
            "ruff_check",
            "git_status",
            "pytest_run",
        ]
        res = blood_motif_bridge.crystallize_motifs_s0(
            tokens,
            min_ngram=2,
            max_ngram=3,
            min_support=2,
            force_python=True,
        )
        assert res["ok"] is True
        assert res["backend"] == blood_motif_bridge.BACKEND_PYTHON
        assert res["motif_count"] >= 2
        motifs = res["motifs"]
        # Top motif should be ["git_status", "pytest_run"] with count=3.
        assert motifs[0]["ngram"] == ["git_status", "pytest_run"]
        assert motifs[0]["count"] == 3
        assert motifs[0]["length"] == 2
        assert motifs[0]["score"] == 6.0
        assert motifs[0]["steps_saved_per_run"] == 1
        assert motifs[0]["total_steps_saved"] == 3
        # Verify deterministic (-count, -length, key) ordering.
        sort_keys = [(-m["count"], -m["length"], m["key"]) for m in motifs]
        assert sort_keys == sorted(sort_keys)
        assert len(res["graduation_candidates"]) == len(motifs)

    def test_graceful_python_fallback_on_nonexistent_env_binary(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        missing_bin = tmp_path / "does_not_exist_smartscript_dag_s0.exe"
        monkeypatch.setenv(blood_motif_bridge.ENV_DAG_S0_BIN_OVERRIDE, str(missing_bin))

        resolved_path, reason = blood_motif_bridge.resolve_smartscript_dag_s0_binary()
        assert resolved_path is None
        assert reason.startswith("env_override_missing:")

        res = blood_motif_bridge.crystallize_motifs_s0(
            ["a", "b", "a", "b"],
            min_ngram=2,
            max_ngram=2,
            min_support=2,
            force_python=False,
        )
        assert res["ok"] is True
        assert res["backend"] == blood_motif_bridge.BACKEND_PYTHON
        assert res["fallback_reason"] is not None
        assert res["motif_count"] == 1
        assert res["motifs"][0]["ngram"] == ["a", "b"]

    def test_crystallize_trajectory_to_dag_roundtrip(self) -> None:
        tokens = [
            "fetch_diff",
            "run_lint",
            "run_tests",
            "fetch_diff",
            "run_lint",
            "run_tests",
        ]
        res = dag.crystallize_trajectory_to_dag(
            tokens,
            plan_id="ci-fast-loop",
            min_ngram=2,
            max_ngram=3,
            min_support=2,
            top=1,
            force_python=True,
        )
        assert res["ok"] is True
        assert res["plan"] is not None
        plan = res["plan"]
        assert isinstance(plan, dag.DagPlan)
        assert plan.plan_id == "ci-fast-loop"
        assert len(plan.nodes) == 3
        assert [n.spec["action"] for n in plan.nodes] == ["fetch_diff", "run_lint", "run_tests"]
        assert plan.topo_order == ("step_0", "step_1", "step_2")
        assert res["dep_hashes"] is not None
        assert len(res["dep_hashes"]["node_dep_hashes"]) == 3

        # Verify DagPlan roundtrip from plan_dict.
        rebuilt = dag.DagPlan.from_dict(res["plan_dict"])
        assert rebuilt.canonical_hash() == plan.canonical_hash()
        assert rebuilt.to_dict() == plan.to_dict()

    def test_crystallize_trajectory_to_dag_empty_when_below_support(self) -> None:
        res = dag.crystallize_trajectory_to_dag(
            ["only_once_a", "only_once_b", "only_once_c"],
            min_ngram=2,
            max_ngram=3,
            min_support=2,
            force_python=True,
        )
        assert res["ok"] is True
        assert res["plan"] is None
        assert res["plan_dict"] is None
        assert res["dep_hashes"] is None
        assert res["motifs"] == []
