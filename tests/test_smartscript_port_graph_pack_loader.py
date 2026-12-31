"""Behavioral tests for fail-closed SmartScript port-graph and pack-loader hardening."""

from __future__ import annotations

import pytest

from fractalpus.smartscripts.pack_loader import (
    discover_declarative_packs,
    validate_pack_manifest,
)
from fractalpus.smartscripts.port_graph import (
    PackPortNode,
    PortEdge,
    PortSpec,
    validate_port_graph,
)


def _make_node(
    pack_id: str,
    *,
    consumes: tuple[PortSpec, ...] = (),
    produces: tuple[PortSpec, ...] = (),
) -> PackPortNode:
    return PackPortNode(
        pack_id=pack_id,
        name=pack_id,
        category="test",
        description="test pack node",
        tags=(),
        consumes=consumes,
        produces=produces,
    )


class TestPortSpecAndEdgeValidation:
    def test_port_spec_from_dict_accepts_valid_payload(self) -> None:
        spec = PortSpec.from_dict(
            {
                "port": "git_diff",
                "schema_type": "GitDiff",
                "required": True,
                "description": "Structured diff",
            }
        )
        assert spec.port == "git_diff"
        assert spec.schema_type == "GitDiff"
        assert spec.required is True
        assert spec.description == "Structured diff"

    @pytest.mark.parametrize(
        "payload",
        [
            "not-a-dict",
            {"port": "", "schema_type": "Text"},
            {"port": 123, "schema_type": "Text"},
            {"port": "out", "schema_type": ""},
            {"port": "out", "schema_type": 42},
            {"port": "out", "schema_type": "Text", "required": "yes"},
            {"port": "out", "schema_type": "Text", "required": 1},
            {"port": "out", "schema_type": "Text", "description": 99},
        ],
    )
    def test_port_spec_from_dict_rejects_malformed_payload(self, payload: object) -> None:
        with pytest.raises((TypeError, ValueError)):
            PortSpec.from_dict(payload)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "payload",
        [
            "not-a-dict",
            {
                "from_node": "",
                "from_port": "out",
                "to_node": "b",
                "to_port": "in",
                "schema_type": "Text",
            },
            {
                "from_node": "a",
                "from_port": "out",
                "to_node": "b",
                "to_port": "in",
                "schema_type": 123,
            },
            {
                "from_node": "a",
                "from_port": "out",
                "to_node": "b",
            },
        ],
    )
    def test_port_edge_from_dict_rejects_malformed_payload(self, payload: object) -> None:
        with pytest.raises((TypeError, ValueError)):
            PortEdge.from_dict(payload)  # type: ignore[arg-type]


class TestValidatePortGraph:
    def test_valid_linear_and_input_edges_pass(self) -> None:
        n1 = _make_node(
            "producer",
            consumes=(PortSpec("seed", "Text", required=False),),
            produces=(PortSpec("diff", "GitDiff"),),
        )
        n2 = _make_node(
            "consumer",
            consumes=(PortSpec("diff_in", "Text"),),
            produces=(PortSpec("summary", "MarkdownBrief"),),
        )
        edges = [
            PortEdge("__input__", "user_seed", "producer", "seed", "Text"),
            PortEdge("producer", "diff", "consumer", "diff_in", "GitDiff"),
        ]
        res = validate_port_graph([n1, n2], edges)
        assert res["ok"] is True
        assert res["node_count"] == 2
        assert res["edge_count"] == 2
        assert res["layers"] == [["producer"], ["consumer"]]

    def test_rejects_duplicate_node_id(self) -> None:
        n1 = _make_node("dup", produces=(PortSpec("out", "Text"),))
        n2 = _make_node("dup", produces=(PortSpec("out", "Text"),))
        res = validate_port_graph([n1, n2], [])
        assert res["ok"] is False
        assert res["error_code"] == "DUPLICATE_NODE_ID"

    def test_rejects_duplicate_port_name(self) -> None:
        n1 = _make_node(
            "bad-ports",
            produces=(PortSpec("out", "Text"), PortSpec("out", "JsonObject")),
        )
        res = validate_port_graph([n1], [])
        assert res["ok"] is False
        assert res["error_code"] == "DUPLICATE_PORT"

    def test_rejects_duplicate_edge(self) -> None:
        n1 = _make_node("a", produces=(PortSpec("out", "Text"),))
        n2 = _make_node("b", consumes=(PortSpec("inp", "Text"),))
        edge = PortEdge("a", "out", "b", "inp", "Text")
        res = validate_port_graph([n1, n2], [edge, edge])
        assert res["ok"] is False
        assert res["error_code"] == "DUPLICATE_EDGE"

    def test_rejects_dangling_node_and_port(self) -> None:
        n1 = _make_node("a", produces=(PortSpec("out", "Text"),))
        n2 = _make_node("b", consumes=(PortSpec("inp", "Text"),))

        res_node = validate_port_graph([n1, n2], [PortEdge("missing", "out", "b", "inp", "Text")])
        assert res_node["ok"] is False
        assert res_node["error_code"] == "DANGLING_NODE"

        res_port = validate_port_graph([n1, n2], [PortEdge("a", "nope", "b", "inp", "Text")])
        assert res_port["ok"] is False
        assert res_port["error_code"] == "DANGLING_PORT"

    def test_rejects_incompatible_port_type(self) -> None:
        n1 = _make_node("a", produces=(PortSpec("audio", "AudioTrack"),))
        n2 = _make_node("b", consumes=(PortSpec("diff", "GitDiff"),))
        res = validate_port_graph([n1, n2], [PortEdge("a", "audio", "b", "diff", "AudioTrack")])
        assert res["ok"] is False
        assert res["error_code"] == "INCOMPATIBLE_PORT_TYPE"

    def test_rejects_cycle(self) -> None:
        n1 = _make_node(
            "a",
            consumes=(PortSpec("inp", "Text"),),
            produces=(PortSpec("out", "Text"),),
        )
        n2 = _make_node(
            "b",
            consumes=(PortSpec("inp", "Text"),),
            produces=(PortSpec("out", "Text"),),
        )
        edges = [
            PortEdge("a", "out", "b", "inp", "Text"),
            PortEdge("b", "out", "a", "inp", "Text"),
        ]
        res = validate_port_graph([n1, n2], edges)
        assert res["ok"] is False
        assert res["error_code"] == "CYCLE_DETECTED"


class TestPackLoaderHardening:
    @pytest.mark.parametrize("bad_category", ["../ops", "../../etc", "ops\x00evil", "/abs/path"])
    def test_discover_declarative_packs_rejects_path_traversal(self, bad_category: str) -> None:
        with pytest.raises(ValueError):
            discover_declarative_packs(category=bad_category)

    def test_validate_pack_manifest_accepts_valid_v21_dag(self) -> None:
        manifest = {
            "schema_version": "smartscript.v2.1",
            "id": "safe-pack",
            "steps": [
                {"id": "step_a", "action": "noop", "script": "scripts/run.py"},
                {"id": "step_b", "action": "noop", "depends_on": ["step_a"]},
            ],
        }
        res = validate_pack_manifest(manifest)
        assert res["ok"] is True

    def test_validate_pack_manifest_rejects_duplicate_node_ids(self) -> None:
        manifest = {
            "schema_version": "smartscript.v2.1",
            "id": "dup-pack",
            "steps": [
                {"id": "step_a", "action": "noop"},
                {"id": "step_a", "action": "noop"},
            ],
        }
        res = validate_pack_manifest(manifest)
        assert res["ok"] is False
        assert res["error_code"] == "DUPLICATE_NODE_ID"

    def test_validate_pack_manifest_rejects_dangling_dependency(self) -> None:
        manifest = {
            "schema_version": "smartscript.v2.1",
            "id": "dangling-dep",
            "steps": [
                {"id": "step_a", "action": "noop", "depends_on": ["missing_step"]},
            ],
        }
        res = validate_pack_manifest(manifest)
        assert res["ok"] is False
        assert res["error_code"] == "DANGLING_DEPENDENCY"

    def test_validate_pack_manifest_rejects_cycle(self) -> None:
        manifest = {
            "schema_version": "smartscript.v2.1",
            "id": "cycle-pack",
            "steps": [
                {"id": "a", "action": "noop", "depends_on": ["b"]},
                {"id": "b", "action": "noop", "depends_on": ["a"]},
            ],
        }
        res = validate_pack_manifest(manifest)
        assert res["ok"] is False
        assert res["error_code"] == "CYCLE_DETECTED"

    @pytest.mark.parametrize(
        "bad_path",
        ["../escape.py", "a/../../b.py", "/etc/passwd", "script\x00.py"],
    )
    def test_validate_pack_manifest_rejects_path_traversal_refs(self, bad_path: str) -> None:
        manifest = {
            "schema_version": "smartscript.v2.1",
            "id": "path-pack",
            "steps": [
                {"id": "step_a", "action": "noop", "script": bad_path},
            ],
        }
        res = validate_pack_manifest(manifest)
        assert res["ok"] is False
        assert "PATH" in res["error_code"] or "INVALID" in res["error_code"]
