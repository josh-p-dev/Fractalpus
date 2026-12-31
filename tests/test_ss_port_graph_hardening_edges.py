"""Behavioral edge-case hardening tests for SmartScripts port_graph validation."""

from __future__ import annotations

import pytest

from fractalpus.smartscripts.port_graph import PortEdge, PortSpec, validate_port_graph


def _node(
    node_id: str,
    *,
    consumes: list[dict[str, object]] | None = None,
    produces: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "node_id": node_id,
        "consumes": consumes if consumes is not None else [],
        "produces": produces if produces is not None else [],
    }


class TestPortGraphHardeningEdges:
    def test_rejects_reserved_input_node_id(self) -> None:
        res = validate_port_graph([_node("__input__")], [])
        assert res["ok"] is False
        assert res["error_code"] == "INVALID_SCHEMA"
        assert "__input__" in res["error"]

    def test_rejects_self_loop_edge(self) -> None:
        nodes = [
            _node(
                "a",
                consumes=[{"port": "in", "schema_type": "Text", "required": True}],
                produces=[{"port": "out", "schema_type": "Text"}],
            )
        ]
        edges = [
            {
                "from_node": "a",
                "from_port": "out",
                "to_node": "a",
                "to_port": "in",
                "schema_type": "Text",
            }
        ]
        res = validate_port_graph(nodes, edges)
        assert res["ok"] is False
        assert res["error_code"] == "CYCLE_DETECTED"
        assert "self-loop" in res["error"]

    def test_rejects_edge_schema_type_mismatch_with_producer_port(self) -> None:
        nodes = [
            _node(
                "producer",
                produces=[{"port": "audio", "schema_type": "AudioTrack"}],
            ),
            _node(
                "consumer",
                consumes=[{"port": "payload", "schema_type": "Any", "required": True}],
            ),
        ]
        edges = [
            {
                "from_node": "producer",
                "from_port": "audio",
                "to_node": "consumer",
                "to_port": "payload",
                "schema_type": "GitDiff",
            }
        ]
        res = validate_port_graph(nodes, edges)
        assert res["ok"] is False
        assert res["error_code"] == "INCOMPATIBLE_PORT_TYPE"
        assert "producer" in res["error"]

    def test_rejects_duplicate_node_ids_and_ports_and_edges(self) -> None:
        dup_nodes = validate_port_graph([_node("a"), _node("a")], [])
        assert dup_nodes["ok"] is False
        assert dup_nodes["error_code"] == "DUPLICATE_NODE_ID"

        dup_ports = validate_port_graph(
            [
                _node(
                    "a",
                    consumes=[
                        {"port": "in", "schema_type": "Text"},
                        {"port": "in", "schema_type": "JsonObject"},
                    ],
                )
            ],
            [],
        )
        assert dup_ports["ok"] is False
        assert dup_ports["error_code"] == "DUPLICATE_PORT"

        nodes = [
            _node("a", produces=[{"port": "out", "schema_type": "Text"}]),
            _node("b", consumes=[{"port": "in", "schema_type": "Text", "required": True}]),
        ]
        edge = {
            "from_node": "a",
            "from_port": "out",
            "to_node": "b",
            "to_port": "in",
            "schema_type": "Text",
        }
        dup_edges = validate_port_graph(nodes, [edge, dict(edge)])
        assert dup_edges["ok"] is False
        assert dup_edges["error_code"] == "DUPLICATE_EDGE"

    def test_rejects_malformed_containers_and_port_edge_payloads(self) -> None:
        assert validate_port_graph("not-a-list", [])["error_code"] == "INVALID_SCHEMA"  # type: ignore[arg-type]
        assert validate_port_graph([], "not-a-list")["error_code"] == "INVALID_SCHEMA"  # type: ignore[arg-type]

        with pytest.raises(ValueError, match="non-empty string"):
            PortSpec.from_dict({"port": "  ", "schema_type": "Text"})

        with pytest.raises(TypeError, match="boolean"):
            PortSpec.from_dict({"port": "p", "schema_type": "Text", "required": "yes"})

        with pytest.raises(ValueError, match="non-empty string"):
            PortEdge.from_dict(
                {
                    "from_node": "a",
                    "from_port": "out",
                    "to_node": "b",
                    "to_port": "in",
                    "schema_type": "  ",
                }
            )
