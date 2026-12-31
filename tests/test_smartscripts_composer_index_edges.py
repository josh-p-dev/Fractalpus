"""Fail-closed edge tests for SmartScripts auto_composer & capability_index.

Pure unit and tempfile tests — zero mocks or external network calls.
"""

from __future__ import annotations

import graphlib
import json
import math
from pathlib import Path

import pytest

from fractalpus.smartscripts.auto_composer import (
    _validate_save_slug,
    build_plan_depot_expr,
    crystallize_composition,
    infer_goal_ports,
    load_crystallized_composition,
    seal_smartscript_manifest,
    synthesize_jev_question_pack,
    verify_smartscript_manifest_seal,
)
from fractalpus.smartscripts.capability_index import (
    CAPABILITY_INDEX_SCHEMA,
    SMARTSCRIPT_V2_SCHEMA,
    CapabilityEntry,
    CapabilityIndex,
    CapabilityIndexError,
    CapabilityIntegrityError,
    compute_artifact_sha256,
)


def _valid_pack(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "schema_version": SMARTSCRIPT_V2_SCHEMA,
        "capability_id": "cap-edge-test",
        "name": "Edge Test Capability",
        "intent": "Verify fail-closed edges",
        "tags": ["verify", "edge"],
        "steps": [{"id": "s1", "kind": "noop"}],
    }
    base.update(overrides)
    return base


def _valid_manifest(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "schema_version": SMARTSCRIPT_V2_SCHEMA,
        "id": "valid-manifest",
        "name": "valid-manifest",
        "steps": [
            {"id": "a", "pack_id": "pack_a", "depends_on": []},
            {"id": "b", "pack_id": "pack_b", "depends_on": ["a"]},
        ],
        "edges": [{"from_node": "a", "to_node": "b", "port": "out"}],
        "layers": [["a"], ["b"]],
    }
    base.update(overrides)
    return base


class TestAutoComposerFailClosedEdges:
    def test_validate_save_slug_rejects_invalid_and_traversal(self) -> None:
        for bad in ("", "   ", "../escape", "a/b", "a\\b", ".leadingdot", "bad slug!"):
            with pytest.raises(ValueError):
                _validate_save_slug(bad)
        assert _validate_save_slug("valid_slug-123") == "valid_slug-123"

    def test_infer_goal_ports_rejects_non_string_goal(self) -> None:
        with pytest.raises(TypeError):
            infer_goal_ports(123, [])  # type: ignore[arg-type]

    def test_build_plan_depot_expr_rejects_non_mapping_nodes(self) -> None:
        with pytest.raises(ValueError, match="must be a mapping"):
            build_plan_depot_expr({"nodes": ["not-a-mapping"]})

    def test_build_plan_depot_expr_rejects_non_list_nodes(self) -> None:
        with pytest.raises(ValueError, match="must be a list or tuple"):
            build_plan_depot_expr({"nodes": "not-a-list"})

    def test_build_plan_depot_expr_rejects_cycles(self) -> None:
        cyclic = {
            "nodes": [
                {"id": "a", "depends_on": ["b"]},
                {"id": "b", "depends_on": ["a"]},
            ]
        }
        with pytest.raises(graphlib.CycleError):
            build_plan_depot_expr(cyclic)

    def test_verify_seal_returns_false_for_nan_and_tampered_manifest(self) -> None:
        sealed = seal_smartscript_manifest(_valid_manifest())
        assert verify_smartscript_manifest_seal(sealed) is True

        tampered = dict(sealed)
        tampered["name"] = "tampered"
        assert verify_smartscript_manifest_seal(tampered) is False

        with_nan = dict(sealed)
        with_nan["extra"] = math.nan
        assert verify_smartscript_manifest_seal(with_nan) is False

    def test_crystallize_rejects_bool_and_negative_layer(self, tmp_path: Path) -> None:
        for bad_layer in (True, False, -1, 1.5, "0"):
            raw_plan = {
                "schema_version": SMARTSCRIPT_V2_SCHEMA,
                "nodes": [{"id": "n1", "pack_id": "p1", "layer": bad_layer}],
                "edges": [],
            }
            with pytest.raises(ValueError, match="layer"):
                crystallize_composition(raw_plan, "bad-layer", store_dir=tmp_path)

    def test_crystallize_rejects_non_finite_cost_and_latency(self, tmp_path: Path) -> None:
        for bad_val in (math.nan, math.inf, -math.inf, True):
            raw_plan = {
                "schema_version": SMARTSCRIPT_V2_SCHEMA,
                "nodes": [{"id": "n1", "pack_id": "p1", "estimated_cost_usd": bad_val}],
                "edges": [],
            }
            with pytest.raises(ValueError, match="estimated_cost_usd"):
                crystallize_composition(raw_plan, "bad-cost", store_dir=tmp_path)

    def test_crystallize_rejects_malformed_layers(self, tmp_path: Path) -> None:
        bad_manifest = _valid_manifest(layers=[["a", "nonexistent"]])
        with pytest.raises(ValueError, match="unknown step id"):
            crystallize_composition(bad_manifest, "bad-layers", store_dir=tmp_path)

        bad_type_manifest = _valid_manifest(layers="a,b")
        with pytest.raises(ValueError, match="'layers' must be a list or tuple"):
            crystallize_composition(bad_type_manifest, "bad-layers-type", store_dir=tmp_path)

    def test_crystallize_and_load_roundtrip_and_seal_mismatch(self, tmp_path: Path) -> None:
        saved = crystallize_composition(
            _valid_manifest(),
            "roundtrip-plan",
            store_dir=tmp_path,
        )
        loaded = load_crystallized_composition("roundtrip-plan", store_dir=tmp_path)
        assert loaded["id"] == "valid-manifest"

        with pytest.raises(FileExistsError):
            crystallize_composition(_valid_manifest(), "roundtrip-plan", store_dir=tmp_path)

        # Corrupt the manifest on disk and ensure load fails closed.
        corrupted = json.loads(saved.read_text(encoding="utf-8"))
        corrupted["name"] = "tampered-on-disk"
        saved.write_text(json.dumps(corrupted), encoding="utf-8")
        with pytest.raises(ValueError, match="seal mismatch"):
            load_crystallized_composition("roundtrip-plan", store_dir=tmp_path)

    def test_synthesize_jev_question_pack_rejects_invalid_bounds(self) -> None:
        for bad_conf in (0.1, math.nan, math.inf, True):
            with pytest.raises(ValueError, match="mad_confidence_min"):
                synthesize_jev_question_pack(
                    "check output",
                    mad_confidence_min=bad_conf,  # type: ignore[arg-type]
                    offline=True,
                )

        for bad_prev in (-0.01, 1.01, math.nan, math.inf, False):
            with pytest.raises(ValueError, match="pilot_prevalence"):
                synthesize_jev_question_pack(
                    "check output",
                    pilot_prevalence=bad_prev,  # type: ignore[arg-type]
                    offline=True,
                )


class TestCapabilityIndexFailClosedEdges:
    def test_compute_artifact_sha256_rejects_non_finite_floats(self) -> None:
        for bad_num in (math.nan, math.inf, -math.inf):
            with pytest.raises(CapabilityIndexError, match="JSON-serializable"):
                compute_artifact_sha256(_valid_pack(score=bad_num))

    def test_promote_rejects_non_finite_and_bool_version(self, tmp_path: Path) -> None:
        idx = CapabilityIndex(tmp_path / "index.json")
        with pytest.raises(CapabilityIndexError, match="JSON-serializable"):
            idx.promote(_valid_pack(weight=math.nan))

        with pytest.raises(CapabilityIndexError, match="positive integer"):
            idx.promote(_valid_pack(), version=True)  # type: ignore[arg-type]

        with pytest.raises(CapabilityIndexError, match="positive integer"):
            idx.promote(_valid_pack(), version=0)

    def test_promote_detects_disk_hash_mismatch(self, tmp_path: Path) -> None:
        artifact_path = tmp_path / "cap.json"
        artifact_path.write_text(
            json.dumps(_valid_pack(intent="different on disk")),
            encoding="utf-8",
        )
        idx = CapabilityIndex(tmp_path / "index.json")
        with pytest.raises(CapabilityIntegrityError, match="SHA-256 mismatch"):
            idx.promote(_valid_pack(), artifact_path=artifact_path)

    def test_load_rejects_non_string_updated_utc_and_key_mismatch(self, tmp_path: Path) -> None:
        index_path = tmp_path / "index.json"
        index_path.write_text(
            json.dumps(
                {
                    "schema_version": CAPABILITY_INDEX_SCHEMA,
                    "updated_utc": 12345,
                    "entries": {},
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(CapabilityIndexError, match="updated_utc"):
            CapabilityIndex(index_path).load()

        valid_digest = compute_artifact_sha256(_valid_pack())
        index_path.write_text(
            json.dumps(
                {
                    "schema_version": CAPABILITY_INDEX_SCHEMA,
                    "updated_utc": "2026-01-01T00:00:00Z",
                    "entries": {
                        "wrong-key": {
                            "capability_id": "cap-edge-test",
                            "name": "Edge",
                            "intent": "Test",
                            "schema_version": SMARTSCRIPT_V2_SCHEMA,
                            "version": 1,
                            "sha256": valid_digest,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(CapabilityIndexError, match="key mismatch"):
            CapabilityIndex(index_path).load()

    def test_entry_from_dict_rejects_bool_version_and_bad_sha(self) -> None:
        valid_digest = compute_artifact_sha256(_valid_pack())
        with pytest.raises(CapabilityIndexError, match="positive integer"):
            CapabilityEntry.from_dict(
                {
                    "capability_id": "cap-1",
                    "sha256": valid_digest,
                    "schema_version": SMARTSCRIPT_V2_SCHEMA,
                    "version": True,
                }
            )
        with pytest.raises(CapabilityIndexError, match="64-character hex"):
            CapabilityEntry.from_dict(
                {
                    "capability_id": "cap-1",
                    "sha256": "not-a-sha",
                    "schema_version": SMARTSCRIPT_V2_SCHEMA,
                    "version": 1,
                }
            )

    def test_query_rejects_non_string_intent(self, tmp_path: Path) -> None:
        idx = CapabilityIndex(tmp_path / "index.json")
        idx.promote(_valid_pack())
        with pytest.raises(CapabilityIndexError, match="intent must be a string"):
            idx.query(intent=123, use_blood_s0=False)  # type: ignore[arg-type]

    def test_query_roundtrip_with_python_fallback(self, tmp_path: Path) -> None:
        idx = CapabilityIndex(tmp_path / "index.json")
        idx.promote(_valid_pack())
        results = idx.query(intent="fail-closed edges", tags=["verify"], use_blood_s0=False)
        assert len(results) == 1
        assert results[0].capability_id == "cap-edge-test"
        assert idx.last_query_receipt is not None
        assert idx.last_query_receipt["engine"] == "python_fallback"
