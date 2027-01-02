"""Behavioral tests for ``fractalpus smartscripts-preflight`` (BH-20C / #9597)."""

from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
from pathlib import Path

from fractalpus.commands import discover_commands
from fractalpus.commands import smartscripts_preflight_cmd as mod


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="cmd")
    mod.register_parser(subparsers)
    return parser.parse_args(argv)


def test_autodiscovery_and_help() -> None:
    specs = discover_commands()
    assert "smartscripts-preflight" in specs
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus", "smartscripts-preflight", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "--manifests-dir" in proc.stdout
    assert "--strict" in proc.stdout
    assert "--skip-imports" in proc.stdout


def test_no_datetime_utc_import() -> None:
    source = Path(mod.__file__).read_text(encoding="utf-8")
    assert "from datetime import UTC" not in source


def test_valid_manifest_pass_and_json_timings(
    tmp_path: Path, capsys: object
) -> None:
    mdir = tmp_path / "manifests"
    mdir.mkdir()
    (mdir / "alpha.json").write_text(
        json.dumps({"name": "alpha", "version": "1.0"}),
        encoding="utf-8",
    )
    args = _parse_args(
        [
            "smartscripts-preflight",
            "--repo-root",
            str(tmp_path),
            "--manifests-dir",
            str(mdir),
            "--skip-imports",
            "--json",
        ]
    )
    rc = mod.cmd_smartscripts_preflight(args)
    assert rc == 0
    out = capsys.readouterr().out  # type: ignore[attr-defined]
    assert re.search(r"\bETA\b", out, re.IGNORECASE) is None
    payload = json.loads(out)
    assert payload["verdict"] == "pass"
    assert payload["skip_imports"] is True
    assert payload["import_count"] == 0
    assert payload["manifest_count"] == 1
    assert math.isfinite(payload["total_duration_ms"])
    assert payload["total_duration_ms"] >= 0.0
    check = payload["checks"][0]
    assert check["status"] == "pass"
    assert math.isfinite(check["duration_ms"])
    assert check["duration_ms"] >= 0.0


def test_malformed_json_manifest_fails(tmp_path: Path, capsys: object) -> None:
    mdir = tmp_path / "manifests"
    mdir.mkdir()
    (mdir / "broken.json").write_text("{not valid json", encoding="utf-8")
    args = _parse_args(
        [
            "smartscripts-preflight",
            "--repo-root",
            str(tmp_path),
            "--manifests-dir",
            str(mdir),
            "--skip-imports",
        ]
    )
    rc = mod.cmd_smartscripts_preflight(args)
    assert rc == 1
    out = capsys.readouterr().out  # type: ignore[attr-defined]
    assert "FAIL" in out
    assert re.search(r"\bETA\b", out, re.IGNORECASE) is None
    assert "Remediation:" in out


def test_missing_or_empty_manifest_dir_warns_and_strict_fails(
    tmp_path: Path, capsys: object
) -> None:
    empty_dir = tmp_path / "empty_manifests"
    empty_dir.mkdir()

    args_warn = _parse_args(
        [
            "smartscripts-preflight",
            "--repo-root",
            str(tmp_path),
            "--manifests-dir",
            str(empty_dir),
            "--skip-imports",
        ]
    )
    assert mod.cmd_smartscripts_preflight(args_warn) == 0
    warn_out = capsys.readouterr().out  # type: ignore[attr-defined]
    assert "WARN" in warn_out
    assert re.search(r"\bETA\b", warn_out, re.IGNORECASE) is None

    args_strict = _parse_args(
        [
            "smartscripts-preflight",
            "--repo-root",
            str(tmp_path),
            "--manifests-dir",
            str(empty_dir),
            "--skip-imports",
            "--strict",
        ]
    )
    assert mod.cmd_smartscripts_preflight(args_strict) == 1
    _ = capsys.readouterr().out  # type: ignore[attr-defined]


def test_import_check_handles_broken_module() -> None:
    results = mod.check_imports(
        targets=("fractalpus.smartscripts", "nonexistent_mod_bh20c_check")
    )
    assert len(results) == 2
    assert results[0]["status"] == "pass"
    assert math.isfinite(results[0]["duration_ms"])
    assert results[0]["duration_ms"] >= 0.0
    assert results[1]["status"] == "fail"
    assert math.isfinite(results[1]["duration_ms"])
    assert results[1]["duration_ms"] >= 0.0
