"""Tests for declarative ``smartscripts/packs/**/*.smartscript.json`` packs."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

from fractalpus.smartscripts import (
    fleet_ops,
    humanizer_portal_pack,
    model_autoroute_pack,
    ops_pack,
    pack_loader,
    stack_packs,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_discover_all_declarative_packs() -> None:
    discovered = pack_loader.discover_declarative_packs()
    expected = {
        # Root packs
        "investigative-humanizer-portal",
        "podcast-longform-portal",
        "model-whitelist-autoroute",
        # Fleet packs
        *fleet_ops.FLEET_SKILL_IDS,
        # Ops packs
        *ops_pack.OPS_SMARTSCRIPT_IDS,
        # Stack packs
        *stack_packs.STACK_PACK_SPECS.keys(),
    }
    assert expected.issubset(discovered.keys())
    for pack_id, path in discovered.items():
        assert path.is_file(), f"Missing manifest for {pack_id}: {path}"
        parsed = json.loads(path.read_text(encoding="utf-8"))
        assert isinstance(parsed, dict)


def test_fleet_catalog_loads_from_declarative_json() -> None:
    fleet_files = pack_loader.discover_declarative_packs(category="fleet")
    assert set(fleet_files.keys()) == set(fleet_ops.FLEET_SKILL_IDS)
    catalog = fleet_ops.get_fleet_catalog()
    assert set(catalog.keys()) == set(fleet_ops.FLEET_SKILL_IDS)
    for skill_id, spec in catalog.items():
        raw = pack_loader.load_declarative_pack(skill_id, category="fleet")
        assert spec.skill_id == raw["skill_id"]
        assert spec.workflow_name == raw["workflow_name"]
        assert spec.description == raw["description"]
        assert spec.category == raw["category"]
        assert spec.mutating is raw["mutating"]
        assert len(spec.steps) == len(raw["steps"])
        assert [p.name for p in spec.input_schema] == [p["name"] for p in raw["input_schema"]]


def test_ops_pack_specs_load_from_declarative_json() -> None:
    ops_files = pack_loader.discover_declarative_packs(category="ops")
    assert set(ops_files.keys()) == set(ops_pack.OPS_SMARTSCRIPT_IDS)
    specs = ops_pack.list_ops_pack_specs()
    assert [s["id"] for s in specs] == list(ops_pack.OPS_SMARTSCRIPT_IDS)
    # Verify returned dicts are isolated copies
    specs[0]["description"] = "mutated"
    fresh = ops_pack.list_ops_pack_specs()
    assert fresh[0]["description"] != "mutated"


def test_stack_pack_specs_load_from_declarative_json() -> None:
    stack_files = pack_loader.discover_declarative_packs(category="stack")
    assert set(stack_files.keys()) == set(stack_packs.STACK_PACK_SPECS.keys())
    for skill_id, spec in stack_packs.STACK_PACK_SPECS.items():
        raw = pack_loader.load_declarative_pack(skill_id, category="stack")
        assert spec.skill_id == raw["skill_id"]
        assert spec.stack == raw["stack"]
        assert spec.workflow_name == raw["workflow_name"]
        assert spec.description == raw["description"]
        assert spec.supports_prune is raw["supports_prune"]


def test_humanizer_and_autoroute_packs_load_from_declarative_json() -> None:
    inv_spec = humanizer_portal_pack.get_investigative_humanizer_portal_spec()
    pod_spec = humanizer_portal_pack.get_podcast_longform_portal_spec()
    auto_spec = model_autoroute_pack.build_model_autoroute_manifest()

    assert inv_spec["id"] == humanizer_portal_pack.INVESTIGATIVE_HUMANIZER_PORTAL_ID
    assert inv_spec["schema"] == "smartscript.v2"
    assert len(inv_spec["stages"]) == 5

    assert pod_spec["id"] == humanizer_portal_pack.PODCAST_LONGFORM_PORTAL_ID
    assert pod_spec["schema"] == "smartscript.v2"
    assert len(pod_spec["stages"]) == 6

    assert auto_spec["id"] == model_autoroute_pack.MODEL_AUTOROUTE_SMARTSCRIPT_ID
    assert len(auto_spec["steps"]) == 3

    # Ensure mutation isolation
    auto_spec["steps"].clear()
    assert len(model_autoroute_pack.build_model_autoroute_manifest()["steps"]) == 3


def test_pyproject_packages_declarative_pack_manifests() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    data_files = pyproject["tool"]["setuptools"]["data-files"]
    for rel in ("", "/fleet", "/ops", "/stack"):
        key = f"share/fractalpus/smartscripts/packs{rel}"
        assert key in data_files, f"Missing data-files entry: {key}"
