"""Behavioral tests for cycle-safe SmartScript auto-composer and fail-closed pack loader."""

from __future__ import annotations

import graphlib
import json
from pathlib import Path

import pytest

from fractalpus.smartscripts.auto_composer import (
    build_plan_depot_expr,
    crystallize_composition,
    load_crystallized_composition,
    seal_smartscript_manifest,
    verify_smartscript_manifest_seal,
)
from fractalpus.smartscripts.pack_loader import (
    dispatch_replay_envelope,
    seal_pack_manifest,
    validate_pack_manifest,
    verify_pack_manifest,
)


def test_build_plan_depot_expr_rejects_dependency_cycle() -> None:
    cyclic_manifest = {
        "schema_version": "smartscript.v2",
        "id": "cyclic-demo",
        "steps": [
            {"id": "a", "pack_id": "pack-a", "depends_on": ["b"]},
            {"id": "b", "pack_id": "pack-b", "depends_on": ["a"]},
        ],
    }
    with pytest.raises(graphlib.CycleError):
        build_plan_depot_expr(cyclic_manifest)


def test_build_plan_depot_expr_rejects_self_cycle() -> None:
    self_cyclic = {
        "schema_version": "smartscript.v2",
        "id": "self-cyclic-demo",
        "steps": [
            {"id": "only", "pack_id": "pack-only", "depends_on": ["only"]},
        ],
    }
    with pytest.raises(graphlib.CycleError):
        build_plan_depot_expr(self_cyclic)


def test_build_plan_depot_expr_orders_acyclic_dag() -> None:
    acyclic = {
        "schema_version": "smartscript.v2",
        "id": "acyclic-demo",
        "steps": [
            {"id": "a", "pack_id": "pack-a", "depends_on": []},
            {"id": "b", "pack_id": "pack-b", "depends_on": ["a"]},
            {"id": "c", "pack_id": "pack-c", "depends_on": ["a"]},
        ],
    }
    expr = build_plan_depot_expr(acyclic)
    assert expr["op"] == "pipe"
    assert len(expr["steps"]) == 2
    assert expr["steps"][0]["ref"] == "pack-a"
    assert expr["steps"][1]["op"] == "fanout"


def test_crystallize_and_load_reject_tampered_seal(tmp_path: Path) -> None:
    manifest = {
        "schema_version": "smartscript.v2",
        "id": "valid-comp",
        "steps": [
            {"id": "s1", "pack_id": "pack-1", "depends_on": []},
        ],
    }
    saved = crystallize_composition(manifest, "valid-comp", store_dir=tmp_path)
    loaded = load_crystallized_composition("valid-comp", store_dir=tmp_path)
    assert verify_smartscript_manifest_seal(loaded) is True

    raw = json.loads(saved.read_text(encoding="utf-8"))
    raw["name"] = "tampered-name"
    saved.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="SHA-256 seal mismatch"):
        load_crystallized_composition("valid-comp", store_dir=tmp_path)


def test_crystallize_rejects_cyclic_manifest(tmp_path: Path) -> None:
    cyclic = {
        "schema_version": "smartscript.v2",
        "id": "cyclic-comp",
        "steps": [
            {"id": "s1", "pack_id": "pack-1", "depends_on": ["s2"]},
            {"id": "s2", "pack_id": "pack-2", "depends_on": ["s1"]},
        ],
    }
    with pytest.raises(graphlib.CycleError):
        crystallize_composition(cyclic, "cyclic-comp", store_dir=tmp_path)


def test_seal_and_verify_smartscript_manifest_roundtrip() -> None:
    manifest = {"schema_version": "smartscript.v2", "id": "roundtrip", "steps": []}
    sealed = seal_smartscript_manifest(manifest)
    assert verify_smartscript_manifest_seal(sealed) is True
    assert verify_smartscript_manifest_seal({**sealed, "id": "other"}) is False


def test_pack_loader_rejects_dependency_cycle_and_bad_depends_on() -> None:
    cyclic_pack = {
        "schema_version": "smartscript.v2.1",
        "id": "cyclic-pack",
        "steps": [
            {"id": "a", "action": "step_a", "depends_on": ["b"]},
            {"id": "b", "action": "step_b", "depends_on": ["a"]},
        ],
    }
    res = validate_pack_manifest(cyclic_pack)
    assert res["ok"] is False
    assert res["error_code"] == "CYCLE_DETECTED"

    replay = dispatch_replay_envelope(
        cyclic_pack, expected_sha256="a" * 64, replay_nonce="n1", prefer_native=False
    )
    assert replay["ok"] is False
    assert replay["error_code"] == "CYCLE_DETECTED"

    bad_deps_pack = {
        "schema_version": "smartscript.v2.1",
        "id": "bad-deps-pack",
        "steps": [
            {"id": "a", "action": "step_a", "depends_on": "not-a-list"},
        ],
    }
    res_bad = validate_pack_manifest(bad_deps_pack)
    assert res_bad["ok"] is False
    assert res_bad["error_code"] == "INVALID_SCHEMA"


def test_pack_loader_v2_rejects_malformed_steps_type() -> None:
    bad_v2 = {
        "schema_version": "smartscript.v2",
        "id": "bad-v2",
        "steps": "not-a-list",
    }
    res = validate_pack_manifest(bad_v2)
    assert res["ok"] is False
    assert res["error_code"] == "INVALID_SCHEMA"

    bad_item = {
        "schema_version": "smartscript.v2",
        "id": "bad-v2-item",
        "steps": [123],
    }
    res_item = validate_pack_manifest(bad_item)
    assert res_item["ok"] is False
    assert res_item["error_code"] == "INVALID_SCHEMA"


def test_pack_loader_valid_acyclic_v21_passes_seal_verify_and_replay() -> None:
    pack = {
        "schema_version": "smartscript.v2.1",
        "id": "acyclic-v21",
        "steps": [
            {"id": "a", "action": "first", "depends_on": []},
            {"id": "b", "action": "second", "depends_on": ["a"]},
        ],
    }
    assert validate_pack_manifest(pack)["ok"] is True
    sha = seal_pack_manifest(pack, prefer_native=False)["sha256"]
    verified = verify_pack_manifest(pack, expected_sha256=sha, prefer_native=False)
    assert verified["ok"] is True
    assert verified["verified"] is True
    replay = dispatch_replay_envelope(
        pack, expected_sha256=sha, replay_nonce="r1", prefer_native=False
    )
    assert replay["ok"] is True
    assert len(replay["replay_digest"]) == 64
