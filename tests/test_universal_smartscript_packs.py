"""End-to-end behavioral tests for universal SmartScript packs and harness CLI."""

from __future__ import annotations

import copy
import json
import string
from pathlib import Path
from typing import Any

import pytest

from fractalpus.creative_packs import __main__ as creative_packs_cli
from fractalpus.creative_packs.universal_pack_harness import (
    UNIVERSAL_PACK_ENTRYPOINT,
    compute_pack_canonical_sha256,
    discover_universal_packs,
    dry_run_universal_pack,
    run_universal_pack,
    validate_universal_pack,
)
from fractalpus.smartscripts.creative_packs import (
    resolve_entrypoint,
    run_creative_pack,
)
from fractalpus.smartscripts.pack_loader import discover_declarative_packs

SHIPPED_PACK_IDS = (
    "multi-browser-research-pack",
    "workspace-triage-pack",
)

EXPECTED_PACK_FILES = {
    "multi-browser-research-pack": "multi_browser_research_pack.smartscript.json",
    "workspace-triage-pack": "workspace_triage_pack.smartscript.json",
}

_HEX_LOWER = frozenset(string.digits + "abcdef")


def _is_valid_sha256_hex(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(ch in _HEX_LOWER for ch in value)


def _load_shipped_pack_dict(pack_id: str) -> dict[str, Any]:
    discovered = discover_declarative_packs()
    path = discovered[pack_id]
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _find_dicts_matching(obj: Any, predicate: Any) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    if isinstance(obj, dict):
        if predicate(obj):
            hits.append(obj)
        for value in obj.values():
            hits.extend(_find_dicts_matching(value, predicate))
    elif isinstance(obj, list):
        for item in obj:
            hits.extend(_find_dicts_matching(item, predicate))
    return hits


def _reseal_pack(payload: dict[str, Any]) -> dict[str, Any]:
    sealed = copy.deepcopy(payload)
    sealed["canonical_sha256"] = compute_pack_canonical_sha256(sealed)
    return sealed


def test_discover_declarative_packs_includes_shipped_universal_packs() -> None:
    discovered = discover_declarative_packs()
    for pack_id in SHIPPED_PACK_IDS:
        assert pack_id in discovered
        manifest_path = discovered[pack_id]
        assert isinstance(manifest_path, Path)
        assert manifest_path.is_file()
        assert manifest_path.name == EXPECTED_PACK_FILES[pack_id]


def test_universal_pack_harness_entrypoint_and_discovery() -> None:
    assert (
        UNIVERSAL_PACK_ENTRYPOINT
        == "fractalpus.creative_packs.universal_pack_harness:run_universal_pack"
    )
    discovered = discover_universal_packs()
    pack_ids = {
        entry["pack_id"]
        for entry in discovered
        if isinstance(entry, dict) and isinstance(entry.get("pack_id"), str)
    }
    for pack_id in SHIPPED_PACK_IDS:
        assert pack_id in pack_ids


def test_cli_list_json_includes_shipped_universal_packs(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = creative_packs_cli.main(["list", "--json"])
    assert exit_code == 0

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert isinstance(payload, (list, dict))

    packs_field = payload.get("packs", payload) if isinstance(payload, dict) else payload
    if isinstance(packs_field, list):
        pack_ids = {
            entry["pack_id"] if isinstance(entry, dict) and "pack_id" in entry else entry.get("id")
            for entry in packs_field
            if isinstance(entry, dict)
        }
    else:
        pack_ids = set(packs_field)

    for pack_id in SHIPPED_PACK_IDS:
        assert pack_id in pack_ids


@pytest.mark.parametrize("pack_id", SHIPPED_PACK_IDS)
def test_cli_validate_json_for_shipped_pack(
    pack_id: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = creative_packs_cli.main(["validate", pack_id, "--json"])
    assert exit_code == 0

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["pack_id"] == pack_id
    assert _is_valid_sha256_hex(payload["canonical_sha256"])
    assert isinstance(payload["stage_order"], list)
    assert len(payload["stage_order"]) > 0
    assert payload["violations"] == []


@pytest.mark.parametrize("pack_id", SHIPPED_PACK_IDS)
def test_cli_dry_run_json_for_shipped_pack(
    pack_id: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = creative_packs_cli.main(["dry-run", pack_id, "--json"])
    assert exit_code == 0

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["provenance"] == "dry_run"
    assert payload["pack_id"] == pack_id
    assert _is_valid_sha256_hex(payload["canonical_sha256"])
    assert isinstance(payload["stage_trace"], list)
    assert len(payload["stage_trace"]) > 0
    assert isinstance(payload["resolved_stage_order"], list)
    assert len(payload["resolved_stage_order"]) > 0
    assert payload["violations"] == []


def test_multi_browser_research_pack_marks_hosted_visual_grounding_honestly() -> None:
    manifest = _load_shipped_pack_dict("multi-browser-research-pack")
    grounding_entries = _find_dicts_matching(
        manifest,
        lambda node: "execution_kind" in node and "local_zero_cost" in node,
    )
    assert grounding_entries, "Expected visual grounding metadata with execution_kind/local_zero_cost"
    assert any(
        entry.get("execution_kind") == "hosted_api" and entry.get("local_zero_cost") is False
        for entry in grounding_entries
    )
    for entry in grounding_entries:
        if entry.get("execution_kind") == "hosted_api":
            assert entry.get("local_zero_cost") is False


@pytest.mark.parametrize("pack_id", SHIPPED_PACK_IDS)
def test_harness_validate_dry_run_and_run_end_to_end(pack_id: str) -> None:
    discovered = discover_declarative_packs()
    pack_path = discovered[pack_id]
    sample_inputs: dict[str, object] = (
        {
            "research_query": "smoke test",
            "target_urls": ["https://example.com"],
        }
        if pack_id == "multi-browser-research-pack"
        else {"workspace_root": "."}
    )

    validation = validate_universal_pack(pack_path)
    assert validation["ok"] is True
    assert validation["pack_id"] == pack_id
    assert _is_valid_sha256_hex(validation["canonical_sha256"])
    assert validation["violations"] == []

    dry_run_res = dry_run_universal_pack(pack_path, inputs=sample_inputs)
    assert dry_run_res["ok"] is True
    assert dry_run_res["provenance"] == "dry_run"
    assert dry_run_res["pack_id"] == pack_id
    assert dry_run_res["canonical_sha256"] == validation["canonical_sha256"]
    assert len(dry_run_res["stage_trace"]) == len(dry_run_res["resolved_stage_order"])
    assert dry_run_res["inputs"] == sample_inputs
    assert dry_run_res["violations"] == []

    run_res = run_universal_pack(pack_id, inputs=sample_inputs, dry_run=True)
    assert run_res["ok"] is True
    assert run_res["provenance"] == "dry_run"
    assert run_res["pack_id"] == pack_id
    assert run_res["canonical_sha256"] == validation["canonical_sha256"]


def test_fail_closed_on_tampered_canonical_sha256() -> None:
    payload = _load_shipped_pack_dict("workspace-triage-pack")
    original = compute_pack_canonical_sha256(payload)
    tampered_hex = ("0" if original[0] != "0" else "1") + original[1:]
    payload["canonical_sha256"] = tampered_hex

    result = validate_universal_pack(payload)
    assert result["ok"] is False
    assert result["violations"]


def test_fail_closed_on_dag_cycle() -> None:
    payload = _load_shipped_pack_dict("workspace-triage-pack")
    payload["stages"] = [
        {
            "id": "stage_alpha",
            "tier": "S0",
            "kind": "triage",
            "depends_on": ["stage_beta"],
            "description": "Synthetic cycle node alpha.",
        },
        {
            "id": "stage_beta",
            "tier": "S0",
            "kind": "triage",
            "depends_on": ["stage_alpha"],
            "description": "Synthetic cycle node beta.",
        },
    ]
    sealed = _reseal_pack(payload)

    result = validate_universal_pack(sealed)
    assert result["ok"] is False
    assert result["violations"]


def test_fail_closed_on_missing_dag_dependency() -> None:
    payload = _load_shipped_pack_dict("workspace-triage-pack")
    stages = list(payload["stages"])
    first = copy.deepcopy(stages[0])
    first["depends_on"] = ["nonexistent_stage_id"]
    stages[0] = first
    payload["stages"] = stages
    sealed = _reseal_pack(payload)

    result = validate_universal_pack(sealed)
    assert result["ok"] is False
    assert result["violations"]


def test_fail_closed_on_canon_law_1_violations() -> None:
    payload = _load_shipped_pack_dict("multi-browser-research-pack")
    if isinstance(payload.get("runtime"), dict):
        payload["runtime"]["hardware_input_only_writes"] = False
    if isinstance(payload.get("policy"), dict):
        payload["policy"]["hardware_input_only_writes"] = False
    if isinstance(payload.get("canon_law_1"), dict):
        payload["canon_law_1"]["hardware_input_only_writes"] = False
    else:
        payload["canon_law_1"] = {"hardware_input_only_writes": False}

    stages = list(payload["stages"])
    stage0 = copy.deepcopy(stages[0])
    stage0["execution_mode"] = "cdp_js_injection"
    stages[0] = stage0
    payload["stages"] = stages
    sealed = _reseal_pack(payload)

    result = validate_universal_pack(sealed)
    assert result["ok"] is False
    assert result["violations"]


def test_fail_closed_on_app_overfit_token() -> None:
    forbidden_app = "blen" + "der"
    payload = _load_shipped_pack_dict("workspace-triage-pack")
    stages = list(payload["stages"])
    stage0 = copy.deepcopy(stages[0])
    stage0["description"] = f"Hardcoded workflow targeting {forbidden_app} automation."
    stages[0] = stage0
    payload["stages"] = stages
    sealed = _reseal_pack(payload)

    result = validate_universal_pack(sealed)
    assert result["ok"] is False
    assert result["violations"]


@pytest.mark.parametrize(
    "leaked_path",
    [
        "C" + ":\\" + "Users" + "\\dev\\work",
        "/" + "Users" + "/dev/work",
    ],
)
def test_fail_closed_on_machine_local_path_leak(leaked_path: str) -> None:
    payload = _load_shipped_pack_dict("workspace-triage-pack")
    stages = list(payload["stages"])
    stage0 = copy.deepcopy(stages[0])
    stage0["description"] = f"Reads local folder {leaked_path}"
    stages[0] = stage0
    payload["stages"] = stages
    sealed = _reseal_pack(payload)

    result = validate_universal_pack(sealed)
    assert result["ok"] is False
    assert result["violations"]


def test_creative_packs_resolve_entrypoint_and_run_universal_pack() -> None:
    runner = resolve_entrypoint(
        "fractalpus.creative_packs.universal_pack_harness:run_universal_pack"
    )
    assert runner is run_universal_pack

    resolved_res = runner(
        "workspace-triage-pack",
        inputs={"workspace_root": "."},
        dry_run=True,
    )
    assert resolved_res["ok"] is True
    assert resolved_res["provenance"] == "dry_run"
    assert resolved_res["pack_id"] == "workspace-triage-pack"
    assert resolved_res["violations"] == []
    assert isinstance(resolved_res["stage_trace"], list)
    assert len(resolved_res["stage_trace"]) > 0

    direct_res = run_creative_pack(
        "workspace-triage-pack",
        inputs={"workspace_root": "."},
        dry_run=True,
    )
    assert direct_res["ok"] is True
    assert direct_res["provenance"] == "dry_run"
    assert direct_res["pack_id"] == "workspace-triage-pack"
    assert direct_res["violations"] == []
    assert isinstance(direct_res["stage_trace"], list)
    assert len(direct_res["stage_trace"]) > 0

    with pytest.raises(KeyError):
        run_creative_pack("does-not-exist-universal-pack")
