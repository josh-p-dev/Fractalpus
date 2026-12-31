"""Behavioral edge-case tests for SmartScript v2 compiler and port graph validation."""

from __future__ import annotations

import pytest

from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    validate_step_safety,
)
from fractalpus.smartscripts.port_graph import validate_port_graph


def _valid_step_dict(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "step_index": 0,
        "step_kind": "shell",
        "modality": "shell",
        "action": "python",
        "params": {"argv": ["python", "-c", "print(1)"]},
        "expected_exit_code": 0,
        "timeout_s": 10.0,
        "retry_max": 0,
        "retry_backoff_s": 0.1,
        "optional": False,
    }
    base.update(overrides)
    return base


class TestSmartScriptCompilerFailClosed:
    def test_step_from_dict_rejects_malformed_when(self) -> None:
        with pytest.raises(ValueError, match="when must be a dict or None"):
            SmartScriptStep.from_dict(_valid_step_dict(when="invalid"))

    def test_step_from_dict_rejects_malformed_params(self) -> None:
        with pytest.raises(ValueError, match="params must be a dict or None"):
            SmartScriptStep.from_dict(_valid_step_dict(params=["not", "a", "dict"]))

    def test_step_from_dict_rejects_non_bool_optional(self) -> None:
        with pytest.raises(ValueError, match="optional must be a bool"):
            SmartScriptStep.from_dict(_valid_step_dict(optional="false"))

    def test_step_from_dict_rejects_string_fallback_tiers(self) -> None:
        with pytest.raises(ValueError, match="gh_fallback_tiers must be a list"):
            SmartScriptStep.from_dict(_valid_step_dict(gh_fallback_tiers="tier1_direct_api"))

    def test_step_from_dict_rejects_blank_fallback_tier_entry(self) -> None:
        with pytest.raises(ValueError, match="gh_fallback_tiers\\[0\\]"):
            SmartScriptStep.from_dict(_valid_step_dict(gh_fallback_tiers=["  "]))

    def test_manifest_from_dict_rejects_non_list_steps(self) -> None:
        with pytest.raises(ValueError, match="steps must be a list"):
            SmartScriptManifest.from_dict(
                {"skill_id": "s1", "workflow_name": "wf", "version": 1, "steps": {"bad": 1}}
            )

    @pytest.mark.parametrize("field_name", ["input_schema", "preconditions", "postconditions"])
    def test_manifest_from_dict_rejects_non_list_collections(self, field_name: str) -> None:
        with pytest.raises(ValueError, match=f"{field_name} must be a list"):
            SmartScriptManifest.from_dict(
                {"skill_id": "s1", "workflow_name": "wf", "version": 1, field_name: "bad"}
            )

    def test_manifest_from_dict_rejects_bool_parent_version(self) -> None:
        with pytest.raises(ValueError, match="parent_version"):
            SmartScriptManifest.from_dict(
                {"skill_id": "s1", "workflow_name": "wf", "version": 2, "parent_version": True}
            )

    def test_manifest_from_dict_rejects_negative_commit_point_index(self) -> None:
        with pytest.raises(ValueError, match="commit_point_index"):
            SmartScriptManifest.from_dict(
                {"skill_id": "s1", "workflow_name": "wf", "version": 1, "commit_point_index": -1}
            )

    def test_validate_step_safety_rejects_invalid_numeric_fields_and_params(self) -> None:
        step = SmartScriptStep.from_dict(_valid_step_dict())
        step.retry_max = True  # type: ignore[assignment]
        ok, reason = validate_step_safety(step)
        assert not ok
        assert "retry_max" in reason

        step2 = SmartScriptStep.from_dict(_valid_step_dict())
        step2.avg_tokens_used = -5
        ok2, reason2 = validate_step_safety(step2)
        assert not ok2
        assert "avg_tokens_used" in reason2

        step3 = SmartScriptStep.from_dict(_valid_step_dict())
        step3.params = ["bad"]  # type: ignore[assignment]
        ok3, reason3 = validate_step_safety(step3)
        assert not ok3
        assert "params must be a dict" in reason3


class TestPortGraphFailClosed:
    def test_valid_dag_with_input_and_optional_port(self) -> None:
        nodes = [
            {
                "node_id": "a",
                "consumes": [
                    {"port": "raw", "schema_type": "Text", "required": True},
                    {"port": "opt", "schema_type": "JsonObject", "required": False},
                ],
                "produces": [{"port": "brief", "schema_type": "MarkdownBrief"}],
            },
            {
                "node_id": "b",
                "consumes": [{"port": "brief", "schema_type": "MarkdownBrief", "required": True}],
                "produces": [{"port": "out", "schema_type": "HtmlArtifact"}],
            },
        ]
        edges = [
            {
                "from_node": "__input__",
                "from_port": "raw",
                "to_node": "a",
                "to_port": "raw",
                "schema_type": "Text",
            },
            {
                "from_node": "a",
                "from_port": "brief",
                "to_node": "b",
                "to_port": "brief",
                "schema_type": "MarkdownBrief",
            },
        ]
        res = validate_port_graph(nodes, edges)
        assert res["ok"] is True
        assert res["layers"] == [["a"], ["b"]]

    def test_rejects_unsatisfied_required_port(self) -> None:
        nodes = [
            {
                "node_id": "a",
                "consumes": [{"port": "brief", "schema_type": "MarkdownBrief", "required": True}],
                "produces": [{"port": "out", "schema_type": "HtmlArtifact"}],
            }
        ]
        res = validate_port_graph(nodes, [])
        assert res["ok"] is False
        assert res["error_code"] == "UNSATISFIED_REQUIRED_PORT"

    def test_rejects_cycle(self) -> None:
        nodes = [
            {
                "node_id": "a",
                "consumes": [{"port": "in", "schema_type": "Text", "required": True}],
                "produces": [{"port": "out", "schema_type": "Text"}],
            },
            {
                "node_id": "b",
                "consumes": [{"port": "in", "schema_type": "Text", "required": True}],
                "produces": [{"port": "out", "schema_type": "Text"}],
            },
        ]
        edges = [
            {"from_node": "a", "from_port": "out", "to_node": "b", "to_port": "in", "schema_type": "Text"},
            {"from_node": "b", "from_port": "out", "to_node": "a", "to_port": "in", "schema_type": "Text"},
        ]
        res = validate_port_graph(nodes, edges)
        assert res["ok"] is False
        assert res["error_code"] == "CYCLE_DETECTED"

    def test_rejects_dangling_node_and_port(self) -> None:
        nodes = [
            {
                "node_id": "a",
                "consumes": [{"port": "in", "schema_type": "Text", "required": True}],
                "produces": [{"port": "out", "schema_type": "Text"}],
            }
        ]
        res_node = validate_port_graph(
            nodes,
            [{"from_node": "ghost", "from_port": "out", "to_node": "a", "to_port": "in", "schema_type": "Text"}],
        )
        assert res_node["ok"] is False
        assert res_node["error_code"] == "DANGLING_NODE"

        res_port = validate_port_graph(
            nodes,
            [{"from_node": "__input__", "from_port": "x", "to_node": "a", "to_port": "missing", "schema_type": "Text"}],
        )
        assert res_port["ok"] is False
        assert res_port["error_code"] == "DANGLING_PORT"

    def test_rejects_incompatible_port_type(self) -> None:
        nodes = [
            {
                "node_id": "a",
                "consumes": [],
                "produces": [{"port": "audio", "schema_type": "AudioTrack"}],
            },
            {
                "node_id": "b",
                "consumes": [{"port": "diff", "schema_type": "GitDiff", "required": True}],
                "produces": [{"port": "out", "schema_type": "Text"}],
            },
        ]
        edges = [
            {
                "from_node": "a",
                "from_port": "audio",
                "to_node": "b",
                "to_port": "diff",
                "schema_type": "AudioTrack",
            }
        ]
        res = validate_port_graph(nodes, edges)
        assert res["ok"] is False
        assert res["error_code"] == "INCOMPATIBLE_PORT_TYPE"
