"""End-to-end behavioral tests for the multi-repo SmartScript Depot flywheel crucible."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from fractalpus import commands as fractalpus_commands
from fractalpus.autopilot.multi_repo_flywheel_crucible import (
    CRUCIBLE_SCHEMA_VERSION,
    run_multi_repo_flywheel_crucible,
)


def test_multi_repo_flywheel_crucible_python_api(tmp_path: Path) -> None:
    depot_dir = tmp_path / "depot"
    report = run_multi_repo_flywheel_crucible(depot_dir=depot_dir)

    assert report["ok"] is True
    assert report["schema_version"] == CRUCIBLE_SCHEMA_VERSION

    # Repo A: WAL -> mined leaf + smartscript.v2 S0 -> S1 -> S2 Meta-SmartScript
    repo_a = report["repo_a"]
    assert isinstance(repo_a, dict)
    assert repo_a["crystallizer"]["ok"] is True
    assert repo_a["crystallizer"]["bucket"] == "A_SAFE"
    assert repo_a["crystallizer"]["mined_count"] >= 1

    # Depot: Bucket-A promotion & SHA-256 seal
    depot = report["depot"]
    assert isinstance(depot, dict)
    packs_dir = depot_dir / "packs"
    assert packs_dir.is_dir()
    pack_dirs = [p for p in packs_dir.iterdir() if p.is_dir()]
    assert len(pack_dirs) >= 1
    manifest_path = pack_dirs[0] / "pack_manifest.json"
    assert manifest_path.is_file()
    manifest_text = manifest_path.read_text(encoding="utf-8")
    assert "sha256" in manifest_text.lower()
    pack_files_blob = "\n".join(
        p.read_text(encoding="utf-8") for p in pack_dirs[0].glob("*.json")
    )
    assert "smartscript.v2" in pack_files_blob
    assert "S0" in pack_files_blob and "S1" in pack_files_blob and "S2" in pack_files_blob

    # Repo B: Turn-1 session_start exit code 0 & auto-inheritance
    repo_b = report["repo_b"]
    assert isinstance(repo_b, dict)
    exit_code = repo_b.get("session_start_exit_code", repo_b.get("exit_code", 0))
    assert exit_code == 0

    # Metrics: RSS budget & zero timeouts
    metrics = report["metrics"]
    assert 0.0 < float(metrics["crystallizer_rss_mb"]) < 50.0
    assert metrics["rss_under_budget"] is True
    assert metrics["timeouts"] == 0


def test_multi_repo_flywheel_crucible_cli_entrypoint(tmp_path: Path) -> None:
    cli_depot = tmp_path / "cli_depot"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "flywheel-crucible",
            "--json",
            "--depot-dir",
            str(cli_depot),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert proc.returncode == 0, f"CLI failed (rc={proc.returncode}): {proc.stderr}\n{proc.stdout}"
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["metrics"]["rss_under_budget"] is True
    assert payload["metrics"]["timeouts"] == 0


def test_multi_repo_flywheel_crucible_commands_entrypoint(
    tmp_path: Path, capsys: object
) -> None:
    specs = fractalpus_commands.discover_commands()
    assert "flywheel-crucible" in specs
    spec = specs["flywheel-crucible"]

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    spec.register_parser(subparsers)

    depot_dir = tmp_path / "commands_depot"
    args = parser.parse_args(["flywheel-crucible", "--json", "--depot-dir", str(depot_dir)])
    rc = spec.handler(args)

    assert rc == 0
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["schema_version"] == CRUCIBLE_SCHEMA_VERSION
    assert payload["metrics"]["rss_under_budget"] is True
    assert payload["metrics"]["timeouts"] == 0
