"""Behavioral discovery contracts for SmartScript v2 auto_composer & capability_index."""

from __future__ import annotations

import graphlib
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.auto_composer import (
    AUTO_COMPOSER_SCHEMA_VERSION,
    _topo_layers_from_nodes,
    _validate_manifest_dag,
    _validate_save_slug,
    build_plan_depot_expr,
    compose_goal,
    crystallize_composition,
    infer_goal_ports,
    load_crystallized_composition,
    seal_smartscript_manifest,
    verify_smartscript_manifest_seal,
)
from fractalpus.smartscripts.capability_index import (
    CAPABILITY_INDEX_SCHEMA,
    SMARTSCRIPT_V2_SCHEMA,
    CapabilityIndex,
    CapabilityIndexError,
    CapabilityIntegrityError,
    compute_artifact_sha256,
)
from fractalpus.smartscripts.port_graph import PackPortNode, PortSpec


def _make_pack(
    pack_id: str,
    *,
    name: str | None = None,
    description: str = "",
    tags: tuple[str, ...] = (),
    consumes: tuple[PortSpec, ...] = (),
    produces: tuple[PortSpec, ...] = (),
) -> PackPortNode:
    return PackPortNode(
        pack_id=pack_id,
        name=name or pack_id,
        description=description,
        category="test",
        tags=tags,
        consumes=consumes,
        produces=produces,
    )


def _make_v2_artifact(
    capability_id: str,
    *,
    intent: str = "verify contracts",
    tags: list[str] | None = None,
    name: str | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": SMARTSCRIPT_V2_SCHEMA,
        "capability_id": capability_id,
        "name": name or capability_id,
        "intent": intent,
        "tags": list(tags or []),
        "steps": [],
    }


class TestAutoComposerContracts:
    def test_infer_goal_ports_tie_breaking_is_deterministic(self) -> None:
        catalog = [
            _make_pack(
                "pack-zeta",
                name="zeta tool",
                description="run special alpha beta widget",
                tags=("alpha", "beta", "widget"),
                produces=(PortSpec(port="out", schema_type="ZetaReport"),),
            ),
            _make_pack(
                "pack-alpha",
                name="alpha tool",
                description="run special alpha beta widget",
                tags=("alpha", "beta", "widget"),
                produces=(PortSpec(port="out", schema_type="AlphaReport"),),
            ),
        ]
        goals_a, _ = infer_goal_ports("alpha beta widget", catalog)
        goals_b, _ = infer_goal_ports("alpha beta widget", list(reversed(catalog)))
        assert goals_a == goals_b
        assert goals_a[0] == "AlphaReport"

    def test_topo_layers_deterministic_sorted_order(self) -> None:
        nodes = [
            {"id": "c", "depends_on": ["a", "b"]},
            {"id": "b", "depends_on": []},
            {"id": "a", "depends_on": []},
        ]
        layers = _topo_layers_from_nodes(nodes)
        assert [[n["id"] for n in layer] for layer in layers] == [["a", "b"], ["c"]]

        layers_rev = _topo_layers_from_nodes(list(reversed(nodes)))
        assert [[n["id"] for n in layer] for layer in layers_rev] == [["a", "b"], ["c"]]

    def test_topo_layers_rejects_cycles(self) -> None:
        nodes = [
            {"id": "a", "depends_on": ["b"]},
            {"id": "b", "depends_on": ["a"]},
        ]
        with pytest.raises(graphlib.CycleError):
            _topo_layers_from_nodes(nodes)

    def test_topo_layers_rejects_missing_dependency(self) -> None:
        nodes = [{"id": "a", "depends_on": ["missing"]}]
        with pytest.raises(ValueError, match="unknown node id"):
            _topo_layers_from_nodes(nodes)

    def test_topo_layers_rejects_duplicate_and_malformed_nodes(self) -> None:
        with pytest.raises(ValueError, match="Duplicate node id"):
            _topo_layers_from_nodes([{"id": "a"}, {"id": "a"}])
        with pytest.raises(ValueError, match="must be a mapping"):
            _topo_layers_from_nodes(["not-a-dict"])  # type: ignore[list-item]
        with pytest.raises(ValueError, match="missing a non-empty id"):
            _topo_layers_from_nodes([{}])

    def test_validate_manifest_dag_fail_closed_cases(self) -> None:
        with pytest.raises(ValueError, match="schema_version"):
            _validate_manifest_dag({"schema_version": "smartscript.v1", "steps": []})

        with pytest.raises(ValueError, match="steps"):
            _validate_manifest_dag({"schema_version": AUTO_COMPOSER_SCHEMA_VERSION, "steps": {}})

        with pytest.raises(graphlib.CycleError):
            _validate_manifest_dag(
                {
                    "schema_version": AUTO_COMPOSER_SCHEMA_VERSION,
                    "steps": [
                        {"id": "s1", "depends_on": ["s2"]},
                        {"id": "s2", "depends_on": ["s1"]},
                    ],
                }
            )

        with pytest.raises(ValueError, match="unknown step"):
            _validate_manifest_dag(
                {
                    "schema_version": AUTO_COMPOSER_SCHEMA_VERSION,
                    "steps": [{"id": "s1", "depends_on": ["ghost"]}],
                }
            )

        with pytest.raises(ValueError, match="from_node"):
            _validate_manifest_dag(
                {
                    "schema_version": AUTO_COMPOSER_SCHEMA_VERSION,
                    "steps": [{"id": "s1", "depends_on": []}],
                    "edges": [{"from_node": "missing", "to_node": "s1"}],
                }
            )

        with pytest.raises(ValueError, match="unknown step id"):
            _validate_manifest_dag(
                {
                    "schema_version": AUTO_COMPOSER_SCHEMA_VERSION,
                    "steps": [{"id": "s1", "depends_on": []}],
                    "layers": [["s1", "unknown"]],
                }
            )

    def test_manifest_seal_roundtrip_and_tamper_detection(self) -> None:
        manifest = {
            "schema_version": AUTO_COMPOSER_SCHEMA_VERSION,
            "id": "demo",
            "steps": [{"id": "s1", "depends_on": []}],
        }
        sealed = seal_smartscript_manifest(manifest)
        assert verify_smartscript_manifest_seal(sealed) is True
        assert verify_smartscript_manifest_seal(manifest) is False

        tampered = dict(sealed)
        tampered["id"] = "tampered"
        assert verify_smartscript_manifest_seal(tampered) is False

    def test_validate_save_slug_rejects_traversal_and_empty(self) -> None:
        assert _validate_save_slug("valid_slug-1") == "valid_slug-1"
        for bad in ("", "   ", "../escape", "a/b", "a\\b", "-bad"):
            with pytest.raises(ValueError):
                _validate_save_slug(bad)

    def test_build_plan_depot_expr_builds_pipe_and_fanout(self) -> None:
        expr = build_plan_depot_expr(
            {
                "nodes": [
                    {"id": "a", "pack_id": "pa", "depends_on": []},
                    {"id": "b", "pack_id": "pb", "depends_on": []},
                    {"id": "c", "pack_id": "pc", "depends_on": ["a", "b"]},
                ]
            }
        )
        assert expr["op"] == "pipe"
        assert len(expr["steps"]) == 2
        assert expr["steps"][0]["op"] == "fanout"
        assert expr["steps"][1] == {"op": "compose", "variant": "call", "ref": "pc"}

    def test_compose_goal_empty_fails_closed(self) -> None:
        res = compose_goal("   ", use_jev=False, use_s2=False)
        assert res["ok"] is False
        assert res["error"] == "goal must not be empty"

    def test_crystallize_and_load_roundtrip_with_tamper_rejection(self, tmp_path: Path) -> None:
        manifest = {
            "schema_version": AUTO_COMPOSER_SCHEMA_VERSION,
            "id": "roundtrip",
            "steps": [{"id": "s1", "depends_on": []}],
        }
        saved = crystallize_composition(manifest, "roundtrip", store_dir=tmp_path)
        assert saved.is_file()

        with pytest.raises(FileExistsError):
            crystallize_composition(manifest, "roundtrip", store_dir=tmp_path)

        loaded = load_crystallized_composition("roundtrip", store_dir=tmp_path)
        assert loaded["id"] == "roundtrip"
        assert verify_smartscript_manifest_seal(loaded) is True

        loaded["id"] = "corrupted"
        saved.write_text(json.dumps(loaded), encoding="utf-8")
        with pytest.raises(ValueError, match="SHA-256 seal mismatch"):
            load_crystallized_composition("roundtrip", store_dir=tmp_path)


class TestCapabilityIndexContracts:
    def test_promote_versioning_and_integrity_verification(self, tmp_path: Path) -> None:
        idx_path = tmp_path / "index.json"
        idx = CapabilityIndex(idx_path)

        pack_v1 = _make_v2_artifact("cap-alpha", intent="audit diffs", tags=["audit"])
        entry_v1 = idx.promote(pack_v1)
        assert entry_v1.version == 1
        assert entry_v1.sha256 == compute_artifact_sha256(pack_v1)
        assert idx.verify_entry("cap-alpha", pack_v1) is True

        pack_v2 = _make_v2_artifact("cap-alpha", intent="audit diffs deeply", tags=["audit", "ci"])
        entry_v2 = idx.promote(pack_v2)
        assert entry_v2.version == 2
        assert len(entry_v2.metadata["previous_versions"]) == 1
        assert entry_v2.metadata["previous_versions"][0]["sha256"] == entry_v1.sha256
        assert idx.verify_entry("cap-alpha", pack_v1) is False
        assert idx.verify_entry("cap-alpha", pack_v2) is True

        reloaded = CapabilityIndex(idx_path).load()
        assert [e.capability_id for e in reloaded.list_entries()] == ["cap-alpha"]

    def test_query_deterministic_tie_breaking_and_tag_filtering(self, tmp_path: Path) -> None:
        idx = CapabilityIndex(tmp_path / "index.json")
        idx.promote(_make_v2_artifact("zeta", intent="check repo", tags=["Verify", "Python"]))
        idx.promote(_make_v2_artifact("alpha", intent="check repo", tags=["verify", "python"]))
        idx.promote(_make_v2_artifact("middle", intent="check repo", tags=["verify"]))

        results = idx.query(intent="check repo", tags=["python"], use_blood_s0=False)
        assert [e.capability_id for e in results] == ["alpha", "zeta"]
        assert idx.last_query_receipt is not None
        assert idx.last_query_receipt["fallback_used"] is True
        assert idx.last_query_receipt["fallback_reason"] == "disabled"

        all_verified = idx.query(intent="", tags=[], use_blood_s0=False)
        assert [e.capability_id for e in all_verified] == ["alpha", "middle", "zeta"]

    def test_promote_rejects_mismatched_on_disk_artifact(self, tmp_path: Path) -> None:
        idx = CapabilityIndex(tmp_path / "index.json")
        artifact_file = tmp_path / "cap.json"
        on_disk = _make_v2_artifact("cap-1", intent="disk version")
        artifact_file.write_text(json.dumps(on_disk), encoding="utf-8")

        in_memory = _make_v2_artifact("cap-1", intent="memory version")
        with pytest.raises(CapabilityIntegrityError):
            idx.promote(in_memory, artifact_path=artifact_file)

    def test_fail_closed_schema_and_load_validation(self, tmp_path: Path) -> None:
        idx = CapabilityIndex(tmp_path / "index.json")
        with pytest.raises(CapabilityIndexError, match="schema_version"):
            idx.promote({"schema_version": "smartscript.v1", "capability_id": "bad"})

        with pytest.raises(CapabilityIndexError, match="positive integer"):
            idx.promote(_make_v2_artifact("bad-ver"), version=0)

        with pytest.raises(CapabilityIndexError, match="positive integer"):
            idx.promote(_make_v2_artifact("bool-ver"), version=True)  # type: ignore[arg-type]

        bad_index = tmp_path / "bad_index.json"
        bad_index.write_text(
            json.dumps(
                {
                    "schema_version": CAPABILITY_INDEX_SCHEMA,
                    "updated_utc": "",
                    "entries": {
                        "wrong-key": {
                            "capability_id": "actual-id",
                            "sha256": "0" * 64,
                            "schema_version": SMARTSCRIPT_V2_SCHEMA,
                            "version": 1,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(CapabilityIndexError, match="key mismatch"):
            CapabilityIndex(bad_index).load()
