"""Behavioral & falsification tests for SING-46B (#10092):
SmartScripts catalog input/usage/adoption UX and preflight ``--input K=V`` validation.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import smartscript_catalog_cmd as catalog_cmd
from fractalpus.commands import smartscripts_preflight_cmd as preflight_cmd


def _build_catalog_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="command")
    catalog_cmd.register_parser(sub)
    return parser


def _build_preflight_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="command")
    preflight_cmd.register_parser(sub)
    return parser


def _write_manifest(directory: Path, filename: str, payload: dict[str, Any]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_catalog_list_search_inspect_surface_inputs_usage_and_adoption(
    monkeypatch: Any, capsys: Any
) -> None:
    raw_packs = [
        {
            "id": "alpha-sync",
            "name": "Alpha Sync",
            "category": "ops",
            "cost_tier": "S0",
            "description": "Synchronize alpha state.",
            "entrypoint": "alpha:run",
            "callable_available": True,
            "input_schema": [
                {"name": "repo_root", "type": "str", "required": True},
                {"name": "dry_run", "type": "bool", "required": False, "default": False},
            ],
        },
        {
            "id": "beta-audit",
            "name": "Beta Audit",
            "category": "qa",
            "cost_tier": "S1",
            "description": "Audit beta telemetry.",
            "entrypoint": "beta:run",
            "callable_available": True,
            "input_schema": {
                "type": "object",
                "required": ["target"],
                "properties": {
                    "target": {"type": "str"},
                    "verbose": {"type": "bool", "default": False},
                },
            },
        },
    ]
    monkeypatch.setattr(
        "fractalpus.smartscripts.library.discover_library_packs",
        lambda **kwargs: raw_packs,
    )
    monkeypatch.setattr(
        "fractalpus.smartscripts.library.inspect_library_pack",
        lambda pack_id: next(p for p in raw_packs if p["id"] == pack_id),
    )
    monkeypatch.setattr(
        "fractalpus.smartscripts.ledger_bridge.summarize_capability_ledger",
        lambda **kwargs: {
            "per_skill": {
                "alpha-sync": {"invoked": 0, "effective": 0},
                "smartscript:beta-audit": {"invoked": 4, "effective": 3},
            }
        },
    )

    parser = _build_catalog_parser()

    # list text
    args = parser.parse_args(["catalog", "list"])
    assert args.func(args) == 0
    list_text = capsys.readouterr().out
    assert "UNREALIZED_POTENTIAL" in list_text
    assert "ADOPTED(4)" in list_text
    assert "required=[repo_root]" in list_text
    assert "optional=[dry_run]" in list_text
    assert "fractalpus smartscripts run alpha-sync --input repo_root=<repo_root>" in list_text
    assert "fractalpus smartscripts run beta-audit --input target=<target>" in list_text

    # list json
    args = parser.parse_args(["catalog", "list", "--json"])
    assert args.func(args) == 0
    list_payload = json.loads(capsys.readouterr().out)
    assert list_payload["ok"] is True
    assert list_payload["unrealized_count"] == 1
    assert list_payload["adoption_summary"] == {"adopted": 1, "unrealized": 1}
    alpha = list_payload["packs"][0]
    beta = list_payload["packs"][1]
    assert alpha["required_inputs"] == ["repo_root"]
    assert alpha["optional_inputs"] == ["dry_run"]
    assert alpha["usage_cli"] == "fractalpus smartscripts run alpha-sync --input repo_root=<repo_root>"
    assert alpha["adoption"]["badge"] == "UNREALIZED_POTENTIAL"
    assert alpha["adoption"]["invoked"] == 0
    assert beta["required_inputs"] == ["target"]
    assert beta["optional_inputs"] == ["verbose"]
    assert beta["adoption"]["badge"] == "ADOPTED(4)"
    assert beta["adoption"]["invoked"] == 4
    assert beta["adoption"]["effective"] == 3

    # Caller pack dicts were not mutated in place
    assert "adoption" not in raw_packs[0]
    assert "usage_cli" not in raw_packs[0]

    # search text & json
    args = parser.parse_args(["catalog", "search", "alpha"])
    assert args.func(args) == 0
    search_text = capsys.readouterr().out
    assert "UNREALIZED_POTENTIAL" in search_text
    assert "fractalpus smartscripts run alpha-sync --input repo_root=<repo_root>" in search_text

    args = parser.parse_args(["catalog", "search", "alpha", "--json"])
    assert args.func(args) == 0
    search_payload = json.loads(capsys.readouterr().out)
    assert search_payload["unrealized_count"] == 1
    assert search_payload["packs"][0]["adoption"]["badge"] == "UNREALIZED_POTENTIAL"

    # inspect text & json
    args = parser.parse_args(["catalog", "inspect", "alpha-sync"])
    assert args.func(args) == 0
    inspect_text = capsys.readouterr().out
    assert "Adoption: UNREALIZED_POTENTIAL (invoked=0, effective=0)" in inspect_text
    assert "Required inputs: repo_root" in inspect_text
    assert "Optional inputs: dry_run" in inspect_text
    assert "Usage: fractalpus smartscripts run alpha-sync --input repo_root=<repo_root>" in inspect_text

    args = parser.parse_args(["catalog", "inspect", "alpha-sync", "--json"])
    assert args.func(args) == 0
    inspect_payload = json.loads(capsys.readouterr().out)
    assert inspect_payload["pack"]["adoption"]["badge"] == "UNREALIZED_POTENTIAL"
    assert inspect_payload["pack"]["required_inputs"] == ["repo_root"]
    assert inspect_payload["pack"]["usage_cli"] == (
        "fractalpus smartscripts run alpha-sync --input repo_root=<repo_root>"
    )


def test_catalog_ledger_failure_fails_open_as_unrealized(
    monkeypatch: Any, capsys: Any
) -> None:
    monkeypatch.setattr(
        "fractalpus.smartscripts.library.discover_library_packs",
        lambda **kwargs: [
            {
                "id": "solo-pack",
                "name": "Solo",
                "category": "ops",
                "cost_tier": "S0",
                "description": "Solo pack",
                "input_schema": [{"name": "path", "type": "str", "required": True}],
            }
        ],
    )

    def _boom(**kwargs: Any) -> dict[str, Any]:
        raise OSError("ledger unavailable")

    monkeypatch.setattr(
        "fractalpus.smartscripts.ledger_bridge.summarize_capability_ledger",
        _boom,
    )

    parser = _build_catalog_parser()
    args = parser.parse_args(["catalog", "list", "--json"])
    assert args.func(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["packs"][0]["adoption"]["badge"] == "UNREALIZED_POTENTIAL"
    assert payload["packs"][0]["adoption"]["invoked"] == 0


def test_preflight_valid_and_invalid_inputs_against_manifest(
    tmp_path: Path, capsys: Any
) -> None:
    mdir = tmp_path / "manifests"
    _write_manifest(
        mdir,
        "deploy.json",
        {
            "id": "deploy-check",
            "name": "Deploy Check",
            "input_schema": [
                {"name": "repo_root", "type": "str", "required": True},
                {"name": "target_env", "type": "str", "required": True},
                {"name": "dry_run", "type": "bool", "required": False},
            ],
        },
    )
    parser = _build_preflight_parser()

    # Valid inputs pass cleanly
    args_ok = parser.parse_args(
        [
            "smartscripts-preflight",
            "--repo-root",
            str(tmp_path),
            "--manifests-dir",
            str(mdir),
            "--skip-imports",
            "--skill",
            "deploy-check",
            "--input",
            "repo_root=.",
            "--input",
            "target_env=staging",
            "--input",
            "dry_run=true",
            "--json",
        ]
    )
    assert args_ok.func(args_ok) == 0
    ok_payload = json.loads(capsys.readouterr().out)
    assert ok_payload["verdict"] == "pass"
    assert ok_payload["input_validation"]["status"] == "pass"

    # Missing required key fails closed with remediation
    args_missing = parser.parse_args(
        [
            "smartscripts-preflight",
            "--repo-root",
            str(tmp_path),
            "--manifests-dir",
            str(mdir),
            "--skip-imports",
            "--skill",
            "deploy-check",
            "--input",
            "repo_root=.",
            "--json",
        ]
    )
    assert args_missing.func(args_missing) == 1
    miss_payload = json.loads(capsys.readouterr().out)
    assert miss_payload["verdict"] == "fail"
    iv = miss_payload["input_validation"]
    assert iv["missing_required"] == ["target_env"]
    assert "--input target_env=<target_env>" in iv["remediation"]

    # Empty required value fails closed
    args_empty = parser.parse_args(
        [
            "smartscripts-preflight",
            "--repo-root",
            str(tmp_path),
            "--manifests-dir",
            str(mdir),
            "--skip-imports",
            "--skill",
            "deploy-check",
            "--input",
            "repo_root=",
            "--input",
            "target_env=staging",
            "--json",
        ]
    )
    assert args_empty.func(args_empty) == 1
    empty_payload = json.loads(capsys.readouterr().out)
    assert empty_payload["input_validation"]["missing_required"] == ["repo_root"]

    # Misspelled/typo key reports closest match suggestion & valid keys
    args_typo = parser.parse_args(
        [
            "smartscripts-preflight",
            "--repo-root",
            str(tmp_path),
            "--manifests-dir",
            str(mdir),
            "--skip-imports",
            "--skill",
            "deploy-check",
            "--input",
            "repo_rot=.",
            "--input",
            "target_env=staging",
        ]
    )
    assert args_typo.func(args_typo) == 1
    typo_out = capsys.readouterr().out
    assert "FAIL" in typo_out
    assert "repo_rot" in typo_out
    assert "repo_root" in typo_out
    assert "Remediation:" in typo_out

    # Malformed K=V fails closed
    args_malformed = parser.parse_args(
        [
            "smartscripts-preflight",
            "--repo-root",
            str(tmp_path),
            "--manifests-dir",
            str(mdir),
            "--skip-imports",
            "--skill",
            "deploy-check",
            "--input",
            "no_equals_sign",
            "--json",
        ]
    )
    assert args_malformed.func(args_malformed) == 1
    malformed_payload = json.loads(capsys.readouterr().out)
    assert malformed_payload["input_validation"]["status"] == "fail"
    assert "K=V" in malformed_payload["input_validation"]["detail"]


def test_preflight_validates_real_library_pack_and_rejects_orphan_inputs(
    tmp_path: Path, capsys: Any
) -> None:
    mdir = tmp_path / "manifests"
    _write_manifest(mdir, "placeholder.json", {"id": "placeholder"})
    parser = _build_preflight_parser()

    # Real bundled library pack: issue-and-link requires repo_root
    args_bad = parser.parse_args(
        [
            "smartscripts-preflight",
            "--repo-root",
            str(tmp_path),
            "--manifests-dir",
            str(mdir),
            "--skip-imports",
            "--skill",
            "issue-and-link",
            "--input",
            "repo_rot=.",
            "--json",
        ]
    )
    assert args_bad.func(args_bad) == 1
    bad_payload = json.loads(capsys.readouterr().out)
    iv = bad_payload["input_validation"]
    assert iv["missing_required"] == ["repo_root"]
    assert iv["unknown_keys"] == ["repo_rot"]
    assert iv["suggestions"]["repo_rot"] == "repo_root"

    args_good = parser.parse_args(
        [
            "smartscripts-preflight",
            "--repo-root",
            str(tmp_path),
            "--manifests-dir",
            str(mdir),
            "--skip-imports",
            "--skill",
            "issue-and-link",
            "--input",
            "repo_root=.",
            "--json",
        ]
    )
    assert args_good.func(args_good) == 0
    good_payload = json.loads(capsys.readouterr().out)
    assert good_payload["verdict"] == "pass"

    # Orphan --input without --skill fails closed
    args_orphan = parser.parse_args(
        [
            "smartscripts-preflight",
            "--repo-root",
            str(tmp_path),
            "--manifests-dir",
            str(mdir),
            "--skip-imports",
            "--input",
            "repo_root=.",
            "--json",
        ]
    )
    assert args_orphan.func(args_orphan) == 1
    orphan_payload = json.loads(capsys.readouterr().out)
    assert orphan_payload["verdict"] == "fail"
    assert "--skill" in orphan_payload["input_validation"]["detail"]

    # Unknown --skill fails closed
    args_unknown = parser.parse_args(
        [
            "smartscripts-preflight",
            "--repo-root",
            str(tmp_path),
            "--manifests-dir",
            str(mdir),
            "--skip-imports",
            "--skill",
            "nonexistent-pack-sing46b",
            "--json",
        ]
    )
    assert args_unknown.func(args_unknown) == 1
    unknown_payload = json.loads(capsys.readouterr().out)
    assert unknown_payload["input_validation"]["status"] == "fail"


def test_preflight_cli_help_exposes_input_and_skill_flags() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus", "smartscripts-preflight", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "--skill" in proc.stdout
    assert "--input" in proc.stdout
