"""Behavioral tests for SmartScript v2 composer runtime and DAG structural integrity."""

from __future__ import annotations

import pytest

from fractalpus.smartscripts.composer_runtime import (
    ComposerError,
    CompositionCycleError,
    MissingRequiredPortError,
    PortTypeMismatchError,
    UnknownPackError,
    UnsafeConditionError,
    evaluate_when,
    execute_composition,
)
from fractalpus.smartscripts.dag import (
    PLAN_SCHEMA_VERSION,
    DagNode,
    DagPlan,
    DagValidationError,
    compile_dag,
)


def _echo_pack(inputs: dict[str, object]) -> dict[str, object]:
    return {"value": inputs.get("value", "")}


def _upper_pack(inputs: dict[str, object]) -> dict[str, object]:
    return {"value": str(inputs.get("value", "")).upper()}


def _join_pack(inputs: dict[str, object]) -> dict[str, object]:
    return {"combined": f"{inputs.get('a', '')}:{inputs.get('b', '')}"}


class TestComposerRuntimeValid:
    def test_pipe_execution_passes_typed_outputs(self) -> None:
        registry = {
            "echo": {
                "handler": _echo_pack,
                "consumes": ["value:str"],
                "produces": ["value:str"],
            },
            "upper": {
                "handler": _upper_pack,
                "consumes": ["value:str"],
                "produces": ["value:str"],
            },
        }
        receipt = execute_composition(
            {"pipe": [{"id": "s1", "uses": "echo"}, {"id": "s2", "uses": "upper"}]},
            initial_inputs={"value": "hello"},
            pack_registry=registry,
        )
        assert receipt.ok is True
        assert receipt.final_outputs == {"value": "HELLO"}
        assert [r.node_id for r in receipt.node_receipts] == ["s1", "s2"]

    def test_fanout_join_executes_parallel_branches(self) -> None:
        registry = {
            "branch_a": {
                "handler": lambda inputs: {"a": f"A({inputs['x']})"},
                "consumes": ["x:str"],
                "produces": ["a:str"],
            },
            "branch_b": {
                "handler": lambda inputs: {"b": f"B({inputs['x']})"},
                "consumes": ["x:str"],
                "produces": ["b:str"],
            },
            "joiner": {
                "handler": _join_pack,
                "consumes": ["a:str", "b:str"],
                "produces": ["combined:str"],
            },
        }
        receipt = execute_composition(
            {
                "fanout": {
                    "parallel": [
                        {"id": "b1", "uses": "branch_a"},
                        {"id": "b2", "uses": "branch_b"},
                    ],
                    "join": {"id": "j", "uses": "joiner"},
                }
            },
            initial_inputs={"x": "ok"},
            pack_registry=registry,
        )
        assert receipt.ok is True
        assert receipt.final_outputs == {"combined": "A(ok):B(ok)"}

    def test_dag_with_input_edge_executes(self) -> None:
        registry = {
            "echo": {
                "handler": _echo_pack,
                "consumes": ["value:str"],
                "produces": ["value:str"],
            },
            "upper": {
                "handler": _upper_pack,
                "consumes": ["value:str"],
                "produces": ["value:str"],
            },
        }
        spec = {
            "plan_id": "dag-ok",
            "nodes": [
                {"id": "n1", "uses": "echo"},
                {"id": "n2", "uses": "upper"},
            ],
            "edges": [
                {
                    "from_node": "__input__",
                    "from_port": "value",
                    "to_node": "n1",
                    "to_port": "value",
                    "schema_type": "str",
                },
                {
                    "from_node": "n1",
                    "from_port": "value",
                    "to_node": "n2",
                    "to_port": "value",
                    "schema_type": "str",
                },
            ],
        }
        receipt = execute_composition(
            spec,
            initial_inputs={"value": "fractal"},
            pack_registry=registry,
        )
        assert receipt.ok is True
        assert receipt.final_outputs == {"value": "FRACTAL"}


class TestComposerRuntimeFailClosed:
    def test_rejects_self_loop_cycle(self) -> None:
        registry = {"p": _echo_pack}
        spec = {
            "nodes": [{"id": "a", "uses": "p"}],
            "edges": [{"from_node": "a", "from_port": "x", "to_node": "a", "to_port": "x"}],
        }
        with pytest.raises(CompositionCycleError, match="self-loop"):
            execute_composition(spec, pack_registry=registry)

    def test_rejects_multi_node_cycle(self) -> None:
        registry = {"p": _echo_pack}
        spec = {
            "nodes": [
                {"id": "a", "uses": "p", "depends_on": ["b"]},
                {"id": "b", "uses": "p", "depends_on": ["a"]},
            ],
        }
        with pytest.raises(CompositionCycleError, match="cycle"):
            execute_composition(spec, pack_registry=registry)

    def test_rejects_unknown_dependency_edge(self) -> None:
        registry = {"p": _echo_pack}
        spec = {
            "nodes": [{"id": "a", "uses": "p", "depends_on": ["ghost"]}],
        }
        with pytest.raises(ComposerError, match="unknown source/dependency node"):
            execute_composition(spec, pack_registry=registry)

    def test_rejects_unknown_target_edge(self) -> None:
        registry = {"p": _echo_pack}
        spec = {
            "nodes": [{"id": "a", "uses": "p"}],
            "edges": [{"from_node": "a", "from_port": "x", "to_node": "missing", "to_port": "x"}],
        }
        with pytest.raises(ComposerError, match="unknown target node"):
            execute_composition(spec, pack_registry=registry)

    def test_rejects_duplicate_node_ids_in_pipe_fanout_and_dag(self) -> None:
        registry = {"p": _echo_pack}
        with pytest.raises(ComposerError, match="Duplicate node id"):
            execute_composition(
                {"pipe": [{"id": "dup", "uses": "p"}, {"id": "dup", "uses": "p"}]},
                pack_registry=registry,
            )
        with pytest.raises(ComposerError, match="Duplicate node id"):
            execute_composition(
                {
                    "fanout": {
                        "parallel": [{"id": "dup", "uses": "p"}],
                        "join": {"id": "dup", "uses": "p"},
                    }
                },
                pack_registry=registry,
            )
        with pytest.raises(ComposerError, match="Duplicate node id"):
            execute_composition(
                {"nodes": [{"id": "dup", "uses": "p"}, {"id": "dup", "uses": "p"}]},
                pack_registry=registry,
            )

    def test_rejects_malformed_runtime_inputs(self) -> None:
        registry = {"p": _echo_pack}
        with pytest.raises(ComposerError, match="initial_inputs"):
            execute_composition({"uses": "p"}, initial_inputs="not-a-dict", pack_registry=registry)  # type: ignore[arg-type]
        with pytest.raises(ComposerError, match="edges"):
            execute_composition({"nodes": [{"id": "a", "uses": "p"}], "edges": "bad"}, pack_registry=registry)
        with pytest.raises(ComposerError, match="Unsupported edge specification"):
            execute_composition({"nodes": [{"id": "a", "uses": "p"}], "edges": [123]}, pack_registry=registry)
        with pytest.raises(ComposerError, match="invalid/empty node id"):
            execute_composition({"nodes": [{"id": "   ", "uses": "p"}]}, pack_registry=registry)
        with pytest.raises(ComposerError, match="depends_on"):
            execute_composition({"nodes": [{"id": "a", "uses": "p", "depends_on": "b"}]}, pack_registry=registry)

    def test_rejects_unknown_pack_missing_port_type_mismatch_and_unsafe_when(self) -> None:
        with pytest.raises(UnknownPackError):
            execute_composition({"uses": "nonexistent_pack_xyz"})

        registry = {
            "prod": {
                "handler": lambda inputs: {"out": 123},
                "consumes": [],
                "produces": ["out:int"],
            },
            "cons": {
                "handler": lambda inputs: {"done": True},
                "consumes": ["inp:str"],
                "produces": ["done:bool"],
            },
        }
        with pytest.raises(PortTypeMismatchError):
            execute_composition(
                {
                    "nodes": [
                        {"id": "n1", "uses": "prod"},
                        {"id": "n2", "uses": "cons"},
                    ],
                    "edges": [
                        {
                            "from_node": "n1",
                            "from_port": "out",
                            "to_node": "n2",
                            "to_port": "inp",
                        }
                    ],
                },
                pack_registry=registry,
            )

        with pytest.raises(MissingRequiredPortError):
            execute_composition({"uses": "cons"}, initial_inputs={}, pack_registry=registry)

        with pytest.raises(UnsafeConditionError):
            evaluate_when("__import__('os').system('echo hi')", {})


class TestDagStructuralIntegrity:
    def test_valid_dag_compiles_and_roundtrips(self) -> None:
        plan = compile_dag(
            "valid-plan",
            [
                DagNode(id="a", kind="det", spec={"command": "echo a"}),
                DagNode(id="b", kind="det", depends_on=("a",), spec={"command": "echo b"}),
            ],
        )
        assert plan.topo_order == ("a", "b")
        rebuilt = DagPlan.from_dict(plan.to_dict())
        assert rebuilt.canonical_hash() == plan.canonical_hash()

    def test_rejects_self_loop_and_multi_node_cycle(self) -> None:
        with pytest.raises(DagValidationError, match="self-loop"):
            DagNode(id="self", kind="det", depends_on=("self",), spec={"command": "echo x"})

        with pytest.raises(DagValidationError, match="cycle"):
            compile_dag(
                "cycle",
                [
                    DagNode(id="a", kind="det", depends_on=("b",), spec={"command": "echo a"}),
                    DagNode(id="b", kind="det", depends_on=("a",), spec={"command": "echo b"}),
                ],
            )

    def test_rejects_unknown_dependency_and_duplicate_id(self) -> None:
        with pytest.raises(DagValidationError, match="unknown node"):
            compile_dag(
                "missing-dep",
                [DagNode(id="a", kind="det", depends_on=("ghost",), spec={"command": "echo a"})],
            )
        with pytest.raises(DagValidationError, match="Duplicate node id"):
            compile_dag(
                "dup",
                [
                    DagNode(id="a", kind="det", spec={"command": "echo a"}),
                    DagNode(id="a", kind="det", spec={"command": "echo a2"}),
                ],
            )

    def test_rejects_malformed_dag_inputs(self) -> None:
        with pytest.raises(DagValidationError, match="depends_on"):
            DagNode(id="a", kind="det", depends_on="b", spec={"command": "echo a"})  # type: ignore[arg-type]
        with pytest.raises(DagValidationError, match="mapping"):
            DagNode.from_dict("not-a-mapping")  # type: ignore[arg-type]
        with pytest.raises(DagValidationError, match="requires both 'id' and 'kind'"):
            DagNode.from_dict({"id": "a"})
        with pytest.raises(DagValidationError, match="sequence"):
            compile_dag("bad-nodes", "not-a-sequence")  # type: ignore[arg-type]
        with pytest.raises(DagValidationError, match="requires 'plan_id'"):
            DagPlan.from_dict({"schema_version": PLAN_SCHEMA_VERSION, "nodes": []})
        with pytest.raises(DagValidationError, match="sequence"):
            DagPlan.from_dict({"schema_version": PLAN_SCHEMA_VERSION, "plan_id": "p", "nodes": "bad"})
