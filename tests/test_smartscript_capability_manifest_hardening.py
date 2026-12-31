"""Behavioral tests for fail-closed hardening of capability_index and substrate_manifest."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.capability_index import (
    CAPABILITY_INDEX_SCHEMA,
    SMARTSCRIPT_V2_SCHEMA,
    CapabilityEntry,
    CapabilityIndex,
    CapabilityIndexError,
    compute_artifact_sha256,
)


def _sample_pack(**overrides: Any) -> dict[str, Any]:
    pack: dict[str, Any] = {
        "schema_version": SMARTSCRIPT_V2_SCHEMA,
        "capability_id": "cap-alpha",
        "name": "Alpha",
        "intent": "do alpha thing",
        "tags": ["fast", "local"],
    }
    pack.update(overrides)
    return pack


def _valid_entry_dict(**overrides: Any) -> dict[str, Any]:
    digest = compute_artifact_sha256(_sample_pack())
    entry: dict[str, Any] = {
        "capability_id": "cap-alpha",
        "name": "Alpha",
        "intent": "do alpha thing",
        "schema_version": SMARTSCRIPT_V2_SCHEMA,
        "version": 1,
        "sha256": digest,
        "artifact_path": None,
        "tags": ["fast"],
        "promoted_utc": "2026-01-01T00:00:00Z",
        "metadata": {"source": "test"},
    }
    entry.update(overrides)
    return entry


class TestCapabilityEntryValidation:
    def test_valid_entry_roundtrip(self) -> None:
        raw = _valid_entry_dict()
        entry = CapabilityEntry.from_dict(raw)
        assert entry.capability_id == "cap-alpha"
        assert entry.version == 1
        assert entry.schema_version == SMARTSCRIPT_V2_SCHEMA
        assert entry.to_dict()["capability_id"] == "cap-alpha"

    @pytest.mark.parametrize("bad_id", ["", "   ", 123, None])
    def test_post_init_rejects_invalid_capability_id(self, bad_id: Any) -> None:
        digest = compute_artifact_sha256(_sample_pack())
        with pytest.raises(CapabilityIndexError, match="capability_id"):
            CapabilityEntry(
                capability_id=bad_id,
                name="Alpha",
                intent="x",
                schema_version=SMARTSCRIPT_V2_SCHEMA,
                version=1,
                sha256=digest,
            )

    @pytest.mark.parametrize("bad_version", [True, False, 0, -2, 1.5, "1"])
    def test_post_init_rejects_invalid_version(self, bad_version: Any) -> None:
        digest = compute_artifact_sha256(_sample_pack())
        with pytest.raises(CapabilityIndexError, match="version"):
            CapabilityEntry(
                capability_id="cap-alpha",
                name="Alpha",
                intent="x",
                schema_version=SMARTSCRIPT_V2_SCHEMA,
                version=bad_version,
                sha256=digest,
            )

    @pytest.mark.parametrize("bad_sha", ["", "deadbeef", "g" * 64, 12345])
    def test_post_init_rejects_invalid_sha256(self, bad_sha: Any) -> None:
        with pytest.raises(CapabilityIndexError, match="sha256"):
            CapabilityEntry(
                capability_id="cap-alpha",
                name="Alpha",
                intent="x",
                schema_version=SMARTSCRIPT_V2_SCHEMA,
                version=1,
                sha256=bad_sha,
            )

    def test_post_init_rejects_wrong_schema_version(self) -> None:
        digest = compute_artifact_sha256(_sample_pack())
        with pytest.raises(CapabilityIndexError, match="schema_version"):
            CapabilityEntry(
                capability_id="cap-alpha",
                name="Alpha",
                intent="x",
                schema_version="smartscript.v1",
                version=1,
                sha256=digest,
            )

    def test_from_dict_missing_required_fields_raises_capability_index_error(self) -> None:
        with pytest.raises(CapabilityIndexError, match="capability_id"):
            CapabilityEntry.from_dict({"sha256": "a" * 64})
        with pytest.raises(CapabilityIndexError, match="sha256"):
            CapabilityEntry.from_dict({"capability_id": "cap-alpha"})

    @pytest.mark.parametrize(
        "override",
        [
            {"tags": "not-a-list"},
            {"tags": [123]},
            {"metadata": ["not", "a", "mapping"]},
            {"intent": 42},
            {"name": 99},
            {"artifact_path": 7},
            {"version": True},
            {"schema_version": "bad.v0"},
        ],
    )
    def test_from_dict_rejects_malformed_fields(self, override: dict[str, Any]) -> None:
        with pytest.raises(CapabilityIndexError):
            CapabilityEntry.from_dict(_valid_entry_dict(**override))


class TestCapabilityIndexHardening:
    def test_load_rejects_dict_key_mismatch(self, tmp_path: Path) -> None:
        idx_path = tmp_path / "index.json"
        payload = {
            "schema_version": CAPABILITY_INDEX_SCHEMA,
            "updated_utc": "2026-01-01T00:00:00Z",
            "entries": {"wrong-key": _valid_entry_dict(capability_id="cap-alpha")},
        }
        idx_path.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(CapabilityIndexError, match="key mismatch"):
            CapabilityIndex(idx_path).load()

    def test_load_rejects_duplicate_ids_in_list(self, tmp_path: Path) -> None:
        idx_path = tmp_path / "index.json"
        entry = _valid_entry_dict(capability_id="cap-alpha")
        payload = {
            "schema_version": CAPABILITY_INDEX_SCHEMA,
            "updated_utc": "2026-01-01T00:00:00Z",
            "entries": [entry, dict(entry)],
        }
        idx_path.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(CapabilityIndexError, match="Duplicate capability_id"):
            CapabilityIndex(idx_path).load()

    def test_promote_rejects_bool_version_and_malformed_tags(self, tmp_path: Path) -> None:
        idx = CapabilityIndex(tmp_path / "index.json")
        with pytest.raises(CapabilityIndexError, match="version"):
            idx.promote(_sample_pack(), version=True)
        with pytest.raises(CapabilityIndexError, match="tags"):
            idx.promote(_sample_pack(), tags="not-a-sequence")  # type: ignore[arg-type]
        with pytest.raises(CapabilityIndexError, match="tags"):
            idx.promote(_sample_pack(tags="bad-pack-tags"))

    def test_promote_and_reload_roundtrip(self, tmp_path: Path) -> None:
        idx_path = tmp_path / "index.json"
        idx = CapabilityIndex(idx_path)
        promoted = idx.promote(_sample_pack(), tags=("extra",))
        assert promoted.version == 1
        reloaded = CapabilityIndex(idx_path).load()
        assert reloaded.get("cap-alpha") is not None
        assert reloaded.verify_entry("cap-alpha", _sample_pack()) is True


class TestSubstrateManifestHardening:
    @pytest.fixture(autouse=True)
    def _require_depot(self) -> None:
        pytest.importorskip("smartscript_depot")

    def test_build_write_and_validate_manifest(self, tmp_path: Path) -> None:
        from fractalpus.smartscripts.substrate_manifest import (
            SCHEMA_VERSION,
            extract_flat_metrics,
            to_depot_substrate_manifest,
            validate_substrate_manifest,
            write_substrate_manifest,
        )

        manifest, path = write_substrate_manifest(tmp_path)
        assert path.is_file()
        assert manifest["schema_version"] == SCHEMA_VERSION
        validated = validate_substrate_manifest(manifest)
        assert validated["manifest_sha256"] == manifest["manifest_sha256"]
        flat = extract_flat_metrics(manifest)
        assert flat["manifest_sha256"] == manifest["manifest_sha256"]
        depot = to_depot_substrate_manifest(manifest)
        assert depot is not None

    def test_validate_rejects_bad_inputs(self, tmp_path: Path) -> None:
        from fractalpus.smartscripts.substrate_manifest import (
            SCHEMA_VERSION,
            build_substrate_manifest,
            validate_substrate_manifest,
        )

        with pytest.raises(TypeError, match="dict"):
            validate_substrate_manifest("not-a-dict")
        with pytest.raises(ValueError, match="schema_version"):
            validate_substrate_manifest({"schema_version": "WrongV0"})
        with pytest.raises(ValueError, match="dict"):
            validate_substrate_manifest({"schema_version": SCHEMA_VERSION, "models": []})
        with pytest.raises(ValueError, match="list"):
            validate_substrate_manifest({"schema_version": SCHEMA_VERSION, "sources": {}})

        manifest = build_substrate_manifest(tmp_path)
        manifest["manifest_sha256"] = "0" * 64
        with pytest.raises(ValueError, match="mismatch"):
            validate_substrate_manifest(manifest)

    def test_extract_and_convert_reject_non_dict_and_wrong_schema(self) -> None:
        from fractalpus.smartscripts.substrate_manifest import (
            extract_flat_metrics,
            to_depot_substrate_manifest,
        )

        with pytest.raises(TypeError, match="dict"):
            extract_flat_metrics(["bad"])  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="schema_version"):
            extract_flat_metrics({"schema_version": "WrongV0"})
        with pytest.raises(TypeError, match="dict"):
            to_depot_substrate_manifest("bad")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="schema_version"):
            to_depot_substrate_manifest({"schema_version": "WrongV0"})
