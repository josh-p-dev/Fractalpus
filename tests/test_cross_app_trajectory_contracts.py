"""Behavioral contract tests for cross-app handoff verification and trajectory cerebellum."""

from __future__ import annotations

import math
from dataclasses import replace
from types import SimpleNamespace

import pytest

from fractalpus.smartscripts.cross_app_composer import (
    CrossAppSmartScriptComposer,
    compose_cross_app_smartscript,
    verify_cross_app_handoffs,
)
from fractalpus.smartscripts.dag import DagNode, compile_dag
from fractalpus.smartscripts.trajectory_cerebellum import (
    CerebellumError,
    score_trajectory_replay,
    validate_step_graph,
    validate_trajectory_metrics,
)


def _two_app_registry() -> SimpleNamespace:
    return SimpleNamespace(
        apps=[
            SimpleNamespace(
                app_id="app_a",
                display_name="App A",
                domain="audio",
                channels=("osc",),
            ),
            SimpleNamespace(
                app_id="app_b",
                display_name="App B",
                domain="browser",
                channels=("cdp",),
            ),
        ]
    )


class TestCrossAppHandoffContracts:
    def test_compose_two_app_registry_and_verify_handoffs(self) -> None:
        registry = _two_app_registry()
        receipt = compose_cross_app_smartscript(
            "Coordinate App A and App B to export audio and upload via browser",
            registry=registry,
        )

        assert len(receipt.handoffs) == 1
        result = verify_cross_app_handoffs(receipt)
        assert result["ok"] is True
        assert result["handoff_count"] == 1
        assert result["handoff_ids"] == [receipt.handoffs[0].handoff_id]

    def test_verify_handoffs_rejects_path_traversal(self) -> None:
        receipt = compose_cross_app_smartscript(
            "Coordinate App A and App B",
            registry=_two_app_registry(),
        )
        bad_handoff = replace(receipt.handoffs[0], artifact_name="../evil.json")
        bad_receipt = replace(receipt, handoffs=(bad_handoff,))

        with pytest.raises(ValueError):
            verify_cross_app_handoffs(bad_receipt)

    def test_verify_handoffs_rejects_duplicate_handoff_id(self) -> None:
        receipt = compose_cross_app_smartscript(
            "Coordinate App A and App B",
            registry=_two_app_registry(),
        )
        h = receipt.handoffs[0]
        bad_receipt = replace(receipt, handoffs=(h, h))

        with pytest.raises(ValueError):
            verify_cross_app_handoffs(bad_receipt)

    def test_verify_handoffs_rejects_self_handoff(self) -> None:
        receipt = compose_cross_app_smartscript(
            "Coordinate App A and App B",
            registry=_two_app_registry(),
        )
        h = receipt.handoffs[0]
        bad_handoff = replace(h, to_step_id=h.from_step_id)
        bad_receipt = replace(receipt, handoffs=(bad_handoff,))

        with pytest.raises(ValueError):
            verify_cross_app_handoffs(bad_receipt)

    def test_verify_handoffs_rejects_missing_step_node(self) -> None:
        receipt = compose_cross_app_smartscript(
            "Coordinate App A and App B",
            registry=_two_app_registry(),
        )
        bad_handoff = replace(receipt.handoffs[0], to_step_id="nonexistent_step")
        bad_receipt = replace(receipt, handoffs=(bad_handoff,))

        with pytest.raises(ValueError):
            verify_cross_app_handoffs(bad_receipt)

    def test_verify_handoffs_rejects_broken_handoff_in_wiring(self) -> None:
        receipt = compose_cross_app_smartscript(
            "Coordinate App A and App B",
            registry=_two_app_registry(),
        )
        h = receipt.handoffs[0]
        new_nodes = []
        for node in receipt.plan.nodes:
            if node.id == h.to_step_id:
                new_spec = dict(node.spec)
                new_spec["handoff_in"] = []
                new_nodes.append(
                    DagNode(
                        id=node.id,
                        kind=node.kind,
                        depends_on=node.depends_on,
                        spec=new_spec,
                    )
                )
            else:
                new_nodes.append(node)
        broken_plan = compile_dag(
            plan_id=receipt.plan.plan_id,
            nodes=new_nodes,
            metadata=dict(receipt.plan.metadata),
        )
        bad_receipt = replace(receipt, plan=broken_plan)

        with pytest.raises(ValueError):
            verify_cross_app_handoffs(bad_receipt)

    def test_s2_planner_non_mapping_raises_value_error(self) -> None:
        composer = CrossAppSmartScriptComposer(
            registry=_two_app_registry(),
            s2_planner_fn=lambda _goal, _apps: ["not", "a", "mapping"],  # type: ignore[arg-type, return-value]
        )
        with pytest.raises(ValueError):
            composer.compose("Coordinate App A and App B")

    def test_s2_planner_bad_actions_raises_value_error(self) -> None:
        composer = CrossAppSmartScriptComposer(
            registry=_two_app_registry(),
            s2_planner_fn=lambda _goal, _apps: {"actions": "bad"},
        )
        with pytest.raises(ValueError):
            composer.compose("Coordinate App A and App B")


class TestTrajectoryCerebellumContracts:
    def test_validate_step_graph_accepts_linear_and_diamond_dags(self) -> None:
        linear = [
            {"step_id": "s1", "action": "open"},
            {"step_id": "s2", "action": "edit", "depends_on": ["s1"]},
            {"step_id": "s3", "action": "save", "depends_on": ["s2"]},
        ]
        normalized_linear = validate_step_graph(linear)
        assert [s["step_id"] for s in normalized_linear] == ["s1", "s2", "s3"]
        assert normalized_linear[1]["depends_on"] == ("s1",)

        diamond = [
            {"step_id": "root", "action": "start"},
            {"step_id": "left", "action": "branch_a", "depends_on": ["root"]},
            {"step_id": "right", "action": "branch_b", "depends_on": ["root"]},
            {"step_id": "join", "action": "merge", "depends_on": ["left", "right"]},
        ]
        normalized_diamond = validate_step_graph(diamond)
        assert len(normalized_diamond) == 4
        assert normalized_diamond[3]["depends_on"] == ("left", "right")

    @pytest.mark.parametrize(
        "bad_graph",
        [
            [],
            ["not-a-mapping"],
            [{"action": "missing_id"}],
            [
                {"step_id": "dup", "action": "a"},
                {"step_id": "dup", "action": "b"},
            ],
            [{"step_id": "self", "action": "a", "depends_on": ["self"]}],
            [{"step_id": "s1", "action": "a", "depends_on": ["unknown"]}],
            [
                {"step_id": "a", "action": "x", "depends_on": ["b"]},
                {"step_id": "b", "action": "y", "depends_on": ["a"]},
            ],
        ],
    )
    def test_validate_step_graph_rejects_malformed_graphs(self, bad_graph: list) -> None:
        with pytest.raises(CerebellumError):
            validate_step_graph(bad_graph)

    def test_score_trajectory_replay_identical_graphs(self) -> None:
        steps = [
            {"step_id": "s1", "action": "open"},
            {"step_id": "s2", "action": "run", "depends_on": ["s1"]},
        ]
        result = score_trajectory_replay(steps, steps)
        assert result["replay_score"] == 1.0
        assert result["exact_match"] is True
        assert result["order_match"] is True
        assert result["missing_step_ids"] == []
        assert result["extra_step_ids"] == []
        assert result["mismatched_step_ids"] == []

    def test_score_trajectory_replay_reordered_and_altered(self) -> None:
        expected = [
            {"step_id": "s1", "action": "open"},
            {"step_id": "s2", "action": "edit"},
            {"step_id": "s3", "action": "save"},
        ]
        actual = [
            {"step_id": "s2", "action": "modified_edit"},
            {"step_id": "s1", "action": "open"},
            {"step_id": "s4", "action": "extra"},
        ]
        result = score_trajectory_replay(expected, actual)
        assert result["exact_match"] is False
        assert result["order_match"] is False
        assert result["missing_step_ids"] == ["s3"]
        assert result["extra_step_ids"] == ["s4"]
        assert result["mismatched_step_ids"] == ["s2"]
        assert 0.0 <= result["replay_score"] < 1.0

    def test_score_trajectory_replay_fails_closed_on_cyclic_input(self) -> None:
        valid = [{"step_id": "s1", "action": "ok"}]
        cyclic = [
            {"step_id": "a", "action": "x", "depends_on": ["b"]},
            {"step_id": "b", "action": "y", "depends_on": ["a"]},
        ]
        with pytest.raises(CerebellumError):
            score_trajectory_replay(valid, cyclic)
        with pytest.raises(CerebellumError):
            score_trajectory_replay(cyclic, valid)

    @pytest.mark.parametrize(
        "bad_metrics",
        [
            {"latency_ms": True},
            {"replay_score": False},
            {"latency_ms": -1.5},
            {"replay_score": math.nan},
            {"latency_ms": math.inf},
        ],
    )
    def test_validate_trajectory_metrics_rejects_invalid_numbers(
        self, bad_metrics: dict
    ) -> None:
        with pytest.raises(CerebellumError):
            validate_trajectory_metrics(bad_metrics)
