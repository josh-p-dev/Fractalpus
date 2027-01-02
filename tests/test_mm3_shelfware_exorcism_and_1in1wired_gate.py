"""Tests for MM-3 (#9969): SmartScript & CLI shelfware classifier, 1-in-1-wired gate, and exorcism tool."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

from fractalpus.vitals.shelfware_and_wiring_gate import (
    CLASSIFICATION_BROKEN,
    CLASSIFICATION_DORMANT_SHELFWARE,
    CLASSIFICATION_LIVE_WIRED,
    INTERNAL_BUS_PLUMBING_IDS,
    check_one_in_one_wired,
    classify_inventory,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
EXORCISE_SCRIPT = REPO_ROOT / "scripts" / "exorcise_smartscript_shelfware.py"


def _load_exorcise_module():
    spec = importlib.util.spec_from_file_location("exorcise_smartscript_shelfware", EXORCISE_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_real_repo_inventory_and_plumbing_exclusion() -> None:
    report = classify_inventory(REPO_ROOT)
    assert report.schema_version == "mm3.shelfware_and_wiring_gate.v1"
    assert report.summary["total_assets"] > 0

    kinds = report.summary["counts_by_kind"]
    assert kinds["smartscript"]["total"] > 0
    assert kinds["cli_command"]["total"] > 0

    excluded = set(report.summary["adoption_metrics"]["excluded_plumbing_ids"])
    assert INTERNAL_BUS_PLUMBING_IDS.issubset(excluded)

    plumbing_items = [a for a in report.assets if a.asset_id in INTERNAL_BUS_PLUMBING_IDS]
    assert all(item.is_internal_plumbing for item in plumbing_items)

    total_non_plumbing = sum(1 for a in report.assets if not a.is_internal_plumbing)
    assert report.summary["adoption_metrics"]["total_excluding_plumbing"] == total_non_plumbing


def test_synthetic_repo_classifies_live_dormant_and_broken(tmp_path: Path) -> None:
    _write_json(
        tmp_path / "smartscripts" / "live_skill.smartscript.json",
        {"id": "live-skill", "name": "Live Skill", "steps": []},
    )
    _write_json(
        tmp_path / "smartscripts" / "dormant_skill.smartscript.json",
        {"id": "dormant-skill", "name": "Dormant Skill", "steps": []},
    )
    _write_text(
        tmp_path / "smartscripts" / "broken_skill.smartscript.json",
        "{not valid json",
    )
    _write_json(
        tmp_path / "smartscripts" / "missing_id.smartscript.json",
        {"name": "No Identifier"},
    )
    _write_json(
        tmp_path / ".ops" / "smartscripts" / "reflex_drafts" / "draft_dormant.json",
        {"skill_id": "draft-dormant", "steps": []},
    )
    _write_text(
        tmp_path / "fractalpus" / "commands" / "broken_cmd.py",
        "def broken(:\n    pass\n",
    )
    _write_text(
        tmp_path / "fractalpus" / "runner.py",
        'def dispatch():\n    return run_smartscript("live-skill")\n',
    )

    report = classify_inventory(tmp_path)
    by_id = {item.asset_id: item for item in report.assets}

    assert by_id["live-skill"].classification == CLASSIFICATION_LIVE_WIRED
    assert by_id["live-skill"].production_callers
    assert by_id["dormant-skill"].classification == CLASSIFICATION_DORMANT_SHELFWARE
    assert by_id["draft-dormant"].classification == CLASSIFICATION_DORMANT_SHELFWARE
    assert by_id["broken_skill"].classification == CLASSIFICATION_BROKEN
    assert by_id["missing_id"].classification == CLASSIFICATION_BROKEN
    assert by_id["broken-cmd"].classification == CLASSIFICATION_BROKEN


def test_live_unmocked_ops_receipt_wires_while_mocked_or_dry_run_does_not(tmp_path: Path) -> None:
    _write_json(
        tmp_path / "smartscripts" / "receipt_live.smartscript.json",
        {"id": "receipt-live", "steps": []},
    )
    _write_json(
        tmp_path / "smartscripts" / "receipt_mock.smartscript.json",
        {"id": "receipt-mock", "steps": []},
    )
    _write_json(
        tmp_path / "smartscripts" / "receipt_dry.smartscript.json",
        {"id": "receipt-dry", "steps": []},
    )

    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {"smartscript_id": "receipt-live", "provenance": "live_execution", "ok": True},
        {"smartscript_id": "receipt-mock", "provenance": "live_execution", "mock": True, "ok": True},
        {"smartscript_id": "receipt-dry", "provenance": "dry_run", "ok": True},
    ]
    ledger.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    report = classify_inventory(tmp_path)
    by_id = {item.asset_id: item for item in report.assets}

    assert by_id["receipt-live"].classification == CLASSIFICATION_LIVE_WIRED
    assert by_id["receipt-live"].live_receipts
    assert by_id["receipt-mock"].classification == CLASSIFICATION_DORMANT_SHELFWARE
    assert by_id["receipt-dry"].classification == CLASSIFICATION_DORMANT_SHELFWARE


def test_gate_fails_closed_for_unwired_smartscript_cli(tmp_path: Path) -> None:
    rel = "smartscripts/unwired_new.smartscript.json"
    _write_json(tmp_path / rel, {"id": "unwired-new", "steps": []})

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.vitals.shelfware_and_wiring_gate",
            "--repo-root",
            str(tmp_path),
            "--mode",
            "gate",
            "--paths",
            rel,
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    payload = json.loads(proc.stdout)
    assert payload["passed"] is False
    assert payload["violations"][0]["asset_id"] == "unwired-new"


def test_gate_rejects_dummy_import_and_static_registry_theater(tmp_path: Path) -> None:
    rel_import = "smartscripts/theater_import.smartscript.json"
    rel_registry = "smartscripts/theater_registry.smartscript.json"
    _write_json(
        tmp_path / rel_import,
        {
            "id": "theater-import",
            "metadata": {"facade_module": "fractalpus.smartscripts.fake_mod"},
            "steps": [],
        },
    )
    _write_json(
        tmp_path / rel_registry,
        {"id": "theater-registry", "steps": []},
    )
    _write_text(
        tmp_path / "fractalpus" / "smartscripts" / "fake_mod.py",
        "def helper():\n    return 1\n",
    )
    # Dummy unused import + static registry dict entry (ZERO actual calls)
    _write_text(
        tmp_path / "fractalpus" / "registry_theater.py",
        (
            "from fractalpus.smartscripts import fake_mod\n"
            "STATIC_REGISTRY = {\n"
            '    "theater-registry": "smartscripts/theater_registry.smartscript.json",\n'
            "}\n"
        ),
    )

    result = check_one_in_one_wired(tmp_path, target_paths=[rel_import, rel_registry])
    assert result.passed is False
    by_id = {v["asset_id"]: v for v in result.violations}
    assert "theater-import" in by_id
    assert "theater-registry" in by_id
    assert any(ref.startswith("dummy_import:") for ref in by_id["theater-import"]["theater_references"])
    assert any(ref.startswith("static_registry:") for ref in by_id["theater-registry"]["theater_references"])


def test_gate_excludes_internal_bus_plumbing_from_adoption_inflation(tmp_path: Path) -> None:
    wf_rel = "smartscripts/packs/fleet/worktree-forge.smartscript.json"
    rp_rel = "smartscripts/packs/fleet/retire-and-prune.smartscript.json"
    _write_json(tmp_path / wf_rel, {"skill_id": "worktree-forge", "steps": []})
    _write_json(tmp_path / rp_rel, {"skill_id": "retire-and-prune", "steps": []})

    result = check_one_in_one_wired(tmp_path, target_paths=[wf_rel, rp_rel])
    assert result.passed is True
    assert set(result.excluded_plumbing) == {"worktree-forge", "retire-and-prune"}

    report = classify_inventory(tmp_path)
    assert report.summary["adoption_metrics"]["total_excluding_plumbing"] == 0
    assert report.summary["adoption_metrics"]["live_wired_excluding_plumbing"] == 0


def test_exorcise_defaults_to_dry_run_then_apply_and_restore(tmp_path: Path) -> None:
    exorcise = _load_exorcise_module()

    live_path = tmp_path / "smartscripts" / "keep_live.smartscript.json"
    dormant_path = tmp_path / "smartscripts" / "archive_me.smartscript.json"
    plumbing_path = tmp_path / "smartscripts" / "packs" / "fleet" / "worktree-forge.smartscript.json"

    _write_json(live_path, {"id": "keep-live", "steps": []})
    _write_json(dormant_path, {"id": "archive-me", "steps": []})
    _write_json(plumbing_path, {"skill_id": "worktree-forge", "steps": []})
    _write_text(
        tmp_path / "fractalpus" / "live_caller.py",
        'def go():\n    return run_smartscript("keep-live")\n',
    )
    original_bytes = dormant_path.read_bytes()

    # 1) Default dry-run mutates nothing.
    dry = exorcise.run_exorcism(tmp_path)
    assert dry["mode"] == "dry_run"
    assert dry["applied"] is False
    assert dormant_path.is_file()
    assert live_path.is_file()
    assert plumbing_path.is_file()
    assert [c["asset_id"] for c in dry["candidates"]] == ["archive-me"]

    # 2) Explicit --apply archives ONLY dormant Bucket-B asset + writes SHA256SUMS.json.
    applied = exorcise.run_exorcism(tmp_path, apply=True, archive_dormant=True)
    assert applied["mode"] == "apply"
    assert applied["applied"] is True
    assert not dormant_path.exists()
    assert live_path.is_file()
    assert plumbing_path.is_file()

    archive_dir = tmp_path / ".ops" / "exorcism_archive" / "smartscripts"
    manifest_path = archive_dir / "SHA256SUMS.json"
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["entry_count"] == 1
    assert manifest["entries"][0]["asset_id"] == "archive-me"
    assert (archive_dir / "smartscripts" / "archive_me.smartscript.json").is_file()

    # 3) Restore verifies checksum and puts exact file back.
    restored = exorcise.restore_from_archive(tmp_path)
    assert restored["ok"] is True
    assert dormant_path.is_file()
    assert dormant_path.read_bytes() == original_bytes


def test_exorcise_restore_fails_closed_on_corrupt_checksum(tmp_path: Path) -> None:
    exorcise = _load_exorcise_module()

    dormant_path = tmp_path / "smartscripts" / "corrupt_me.smartscript.json"
    _write_json(dormant_path, {"id": "corrupt-me", "steps": []})

    exorcise.run_exorcism(tmp_path, apply=True, archive_dormant=True)
    archive_dir = tmp_path / ".ops" / "exorcism_archive" / "smartscripts"
    manifest_path = archive_dir / "SHA256SUMS.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["entries"][0]["sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    restored = exorcise.restore_from_archive(tmp_path)
    assert restored["ok"] is False
    assert not dormant_path.exists()
    assert any("sha256_mismatch" in err for err in restored["errors"])


def test_live_cli_command_entrypoint_discovers_and_runs_shelfware_gate(
    tmp_path: Path, capsys
) -> None:
    import argparse

    from fractalpus.commands import discover_commands

    specs = discover_commands(reload=True)
    assert "shelfware-gate" in specs
    spec = specs["shelfware-gate"]

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    spec.register_parser(sub)

    rel = "smartscripts/unwired_cli_entry.smartscript.json"
    _write_json(tmp_path / rel, {"id": "unwired-cli-entry", "steps": []})
    args = parser.parse_args(["shelfware-gate", "--repo-root", str(tmp_path), "--mode", "gate", "--paths", rel])
    exit_code = args.func(args)
    out = json.loads(capsys.readouterr().out)
    assert exit_code == 1
    assert out["passed"] is False
    assert out["violations"][0]["asset_id"] == "unwired-cli-entry"

    audit_args = parser.parse_args(["shelfware-gate", "--repo-root", str(tmp_path), "--mode", "audit"])
    audit_code = audit_args.func(audit_args)
    audit_out = json.loads(capsys.readouterr().out)
    assert audit_code == 0
    assert audit_out["summary"]["total_assets"] == 1

