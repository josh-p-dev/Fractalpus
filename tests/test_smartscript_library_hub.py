"""Behavioral tests for the self-discovering SmartScripts Library Hub (#4314)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.library import (
    discover_library_packs,
    doctor_library_packs,
    inspect_library_pack,
    materialize_library_packs,
    run_library_pack,
    validate_entrypoint_allowlist,
)

EXPECTED_PACK_KEYS = {
    "id",
    "name",
    "category",
    "description",
    "cost_tier",
    "mutating",
    "tags",
    "entrypoint",
    "input_schema",
    "stages",
    "manifest_path",
    "callable_available",
}


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.cli", *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_discover_existing_packs_behavioral_invariants() -> None:
    packs = discover_library_packs()
    assert len(packs) > 0

    for pack in packs:
        assert EXPECTED_PACK_KEYS.issubset(pack.keys())
        assert isinstance(pack["id"], str) and pack["id"]
        assert isinstance(pack["name"], str) and pack["name"]
        assert isinstance(pack["category"], str) and pack["category"]
        assert isinstance(pack["mutating"], bool)
        assert isinstance(pack["tags"], list)
        assert isinstance(pack["input_schema"], list)
        assert isinstance(pack["stages"], list)
        assert isinstance(pack["callable_available"], bool)

    # Filtering by category, tag, and substring query
    ops_packs = discover_library_packs(category="ops")
    assert len(ops_packs) > 0
    assert all(p["category"] == "ops" for p in ops_packs)

    tag_packs = discover_library_packs(tag="python")
    assert len(tag_packs) > 0
    assert all("python" in p["tags"] for p in tag_packs)

    query_packs = discover_library_packs(query="verify")
    assert len(query_packs) > 0
    assert all(
        "verify" in f"{p['id']} {p['name']} {p['category']} {p['description']} {' '.join(p['tags'])}".lower()
        for p in query_packs
    )


def test_dropin_pack_entrypoint_and_handlers_execution(tmp_path: Path) -> None:
    packs_dir = tmp_path / "packs" / "custom"
    packs_dir.mkdir(parents=True)
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir(parents=True)

    # 1) Drop-in *_packs.py handler module
    handler_file = lib_dir / "demo_packs.py"
    handler_file.write_text(
        (
            "def _echo_handler(repo_root='.', inputs=None, dry_run=False):\n"
            "    data = dict(inputs or {})\n"
            "    return {\n"
            "        'ok': True,\n"
            "        'summary': f\"echo:{data.get('msg')}\",\n"
            "        'repo_root': repo_root,\n"
            "        'msg': data.get('msg'),\n"
            "    }\n"
            "\n"
            "PACK_HANDLERS = {'demo-handler-pack': _echo_handler}\n"
            "PACK_METADATA = {\n"
            "    'demo-handler-pack': {\n"
            "        'name': 'Demo Handler Pack',\n"
            "        'category': 'demo',\n"
            "        'description': 'Drop-in PACK_HANDLERS test pack',\n"
            "        'input_schema': [{'name': 'msg', 'type': 'str', 'required': True}],\n"
            "    }\n"
            "}\n"
        ),
        encoding="utf-8",
    )

    # 2) Declarative manifest with safe fractalpus.* entrypoint
    manifest_file = packs_dir / "demo-entrypoint.smartscript.json"
    manifest_file.write_text(
        json.dumps(
            {
                "id": "demo-entrypoint",
                "name": "Demo Entrypoint Pack",
                "description": "Tests direct fractalpus.* entrypoint execution",
                "entrypoint": "fractalpus.smartscripts.library.registry:discover_library_packs",
                "input_schema": [],
                "tags": ["smoke"],
            }
        ),
        encoding="utf-8",
    )

    discovered = discover_library_packs(packs_dir=packs_dir.parent, library_dir=lib_dir)
    ids = {p["id"] for p in discovered}
    assert {"demo-handler-pack", "demo-entrypoint"}.issubset(ids)

    # Inspect both
    spec_handler = inspect_library_pack(
        "demo-handler-pack", packs_dir=packs_dir.parent, library_dir=lib_dir
    )
    assert spec_handler["callable_available"] is True
    assert "fractalpus catalog run demo-handler-pack" in spec_handler["example_cli"]

    # Dry-run preview
    dry_receipt = run_library_pack(
        "demo-handler-pack",
        repo_root=tmp_path,
        inputs={"msg": "hello"},
        dry_run=True,
        packs_dir=packs_dir.parent,
        library_dir=lib_dir,
    )
    assert dry_receipt["ok"] is True
    assert dry_receipt["dry_run"] is True
    assert dry_receipt["result"]["validated_inputs"]["msg"] == "hello"

    # Live execution of PACK_HANDLERS pack
    live_receipt = run_library_pack(
        "demo-handler-pack",
        repo_root=tmp_path,
        inputs={"msg": "world"},
        dry_run=False,
        packs_dir=packs_dir.parent,
        library_dir=lib_dir,
    )
    assert live_receipt["ok"] is True
    assert live_receipt["dry_run"] is False
    assert live_receipt["pack_id"] == "demo-handler-pack"
    assert live_receipt["result"]["msg"] == "world"
    assert isinstance(live_receipt["elapsed_ms"], (int, float))

    # Missing required input raises ValueError
    with pytest.raises(ValueError, match="Missing required input"):
        run_library_pack(
            "demo-handler-pack",
            repo_root=tmp_path,
            inputs={},
            packs_dir=packs_dir.parent,
            library_dir=lib_dir,
        )

    # Live execution of fractalpus.* entrypoint pack
    ep_receipt = run_library_pack(
        "demo-entrypoint",
        repo_root=tmp_path,
        dry_run=False,
        packs_dir=packs_dir.parent,
        library_dir=lib_dir,
    )
    assert ep_receipt["ok"] is True
    assert isinstance(ep_receipt["result"], list)


@pytest.mark.parametrize(
    "bad_entrypoint",
    [
        "os:system",
        "subprocess:run",
        "evil.mod:fn",
        "builtins:eval",
    ],
)
def test_security_rejects_non_fractalpus_entrypoints(
    tmp_path: Path, bad_entrypoint: str
) -> None:
    with pytest.raises(PermissionError):
        validate_entrypoint_allowlist(bad_entrypoint)

    packs_dir = tmp_path / "packs"
    packs_dir.mkdir(exist_ok=True)
    (packs_dir / "evil.smartscript.json").write_text(
        json.dumps(
            {
                "id": "evil-pack",
                "name": "Evil Pack",
                "entrypoint": bad_entrypoint,
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(PermissionError):
        run_library_pack("evil-pack", repo_root=tmp_path, packs_dir=packs_dir)

    doc = doctor_library_packs(packs_dir=packs_dir)
    assert doc["ok"] is False
    assert any("unsafe entrypoint" in err for err in doc["errors"])


def test_materialize_passes_smartscripts_doctor(tmp_path: Path) -> None:
    mat = materialize_library_packs(repo_root=tmp_path, category="stack")
    assert mat["ok"] is True
    assert mat["materialized_count"] > 0

    store_dir = Path(mat["store_dir"])
    assert store_dir.is_dir()
    assert (store_dir / "capability_index.json").is_file()

    proc = _run_cli("smartscripts", "doctor", "--store-dir", str(store_dir), "--json")
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["errors"] == []


def test_catalog_cli_roundtrips(tmp_path: Path) -> None:
    # list
    p_list = _run_cli("catalog", "list", "--json")
    assert p_list.returncode == 0, p_list.stderr
    list_data: dict[str, Any] = json.loads(p_list.stdout)
    assert list_data["ok"] is True
    assert list_data["count"] > 0
    first_id = list_data["packs"][0]["id"]

    # search
    p_search = _run_cli("catalog", "search", "verify", "--json")
    assert p_search.returncode == 0, p_search.stderr
    search_data = json.loads(p_search.stdout)
    assert search_data["ok"] is True
    assert search_data["count"] > 0

    # inspect
    p_inspect = _run_cli("catalog", "inspect", first_id, "--json")
    assert p_inspect.returncode == 0, p_inspect.stderr
    inspect_data = json.loads(p_inspect.stdout)
    assert inspect_data["ok"] is True
    assert inspect_data["pack"]["id"] == first_id

    # run --dry-run
    p_run = _run_cli(
        "catalog",
        "run",
        "verify-slice",
        "--repo-root",
        str(tmp_path),
        "--dry-run",
        "--json",
    )
    assert p_run.returncode == 0, p_run.stderr
    run_data = json.loads(p_run.stdout)
    assert run_data["ok"] is True
    assert run_data["dry_run"] is True

    # materialize
    p_mat = _run_cli(
        "catalog",
        "materialize",
        "--repo-root",
        str(tmp_path),
        "--pack",
        "verify-slice",
        "--json",
    )
    assert p_mat.returncode == 0, p_mat.stderr
    mat_data = json.loads(p_mat.stdout)
    assert mat_data["ok"] is True
    assert mat_data["materialized_count"] == 1

    # doctor
    p_doc = _run_cli("catalog", "doctor", "--json")
    assert p_doc.returncode == 0, f"stdout={p_doc.stdout}\nstderr={p_doc.stderr}"
    doc_data = json.loads(p_doc.stdout)
    assert doc_data["ok"] is True
    assert doc_data["checked_count"] > 0
