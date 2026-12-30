from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.smartscripts.dag import DagNode, DagPlan, DagValidationError


def test_living_docs_sync_smartscript_loads_cleanly() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    dag_path = repo_root / "smartscripts" / "living_docs_sync.smartscript.json"
    raw = json.loads(dag_path.read_text(encoding="utf-8"))
    dag = DagPlan.from_dict(raw)
    nodes_by_id = {n.id: n for n in dag.nodes}
    node = nodes_by_id["s1_jev_semantic_gate"]
    assert node.kind == "jev_s1"
    assert node.spec["wire_type"] == "noul"
    assert isinstance(node.spec["questions"], list)
    assert len(node.spec["questions"]) > 0


def test_jev_s1_string_questions_with_valid_node_wire_type_passes() -> None:
    node = DagNode(
        id="s1_gate",
        kind="jev_s1",
        spec={
            "wire_type": "noul",
            "questions": ["is_valid", "is_safe"],
        },
    )
    assert node.spec["wire_type"] == "noul"
    assert node.spec["questions"] == ["is_valid", "is_safe"]


@pytest.mark.parametrize("wire_type", [None, "json", "invalid_wire"])
def test_jev_s1_string_questions_without_valid_wire_type_raises(wire_type: str | None) -> None:
    spec: dict[str, object] = {"questions": ["is_valid"]}
    if wire_type is not None:
        spec["wire_type"] = wire_type
    with pytest.raises(DagValidationError):
        DagNode(id="s1_gate", kind="jev_s1", spec=spec)


@pytest.mark.parametrize("bad_entry", ["", "   ", 123, None, ["nested"]])
def test_jev_s1_rejects_empty_string_and_non_mapping_non_str_entries(bad_entry: object) -> None:
    with pytest.raises(DagValidationError):
        DagNode(
            id="s1_gate",
            kind="jev_s1",
            spec={
                "wire_type": "noul",
                "questions": [bad_entry],
            },
        )


def test_jev_s1_mapping_questions_preserve_validation() -> None:
    valid_node = DagNode(
        id="s1_pack",
        kind="jev_s1",
        spec={
            "questions": [
                {"name": "q1", "wire_type": "noul"},
                {"name": "q2", "type": "choice"},
            ]
        },
    )
    assert len(valid_node.spec["questions"]) == 2

    with pytest.raises(DagValidationError):
        DagNode(
            id="s1_pack_bad",
            kind="jev_s1",
            spec={
                "questions": [
                    {"name": "q1", "wire_type": "json"},
                ]
            },
        )
