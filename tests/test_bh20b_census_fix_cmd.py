"""Tests for BH-20B ``fractalpus census-fix`` CLI command."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.commands import get_command_spec
from fractalpus.commands.census_fix_cmd import (
    COMMAND_SPEC,
    cmd_census_fix,
    register_parser,
)
from fractalpus.vitals.bom_and_jsonl_compactor import UTF8_BOM


def _make_clean_pkg(root: Path) -> None:
    """Create a minimal passing ``fractalpus`` package layout under ``root``."""
    pkg = root / "fractalpus"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "mod.py").write_text("X = 1\n", encoding="utf-8")


def _run_cli(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "fractalpus", *argv],
        capture_output=True,
        text=True,
        check=False,
    )


def test_command_spec_and_cli_help() -> None:
    """COMMAND_SPEC is wired and ``fractalpus census-fix --help`` succeeds."""
    assert COMMAND_SPEC.name == "census-fix"
    assert COMMAND_SPEC.group == "vitals"
    assert COMMAND_SPEC.register_parser is register_parser
    assert COMMAND_SPEC.handler is cmd_census_fix

    res = _run_cli(["census-fix", "--help"])
    assert res.returncode == 0
    assert "--repo-root" in res.stdout
    assert "--dry-run" in res.stdout
    assert "--json" in res.stdout
    assert "--no-top-level" in res.stdout
    assert "--target" in res.stdout
    assert "--no-fail" in res.stdout


def test_dry_run_detects_bom_without_modifying_files(tmp_path: Path) -> None:
    """--dry-run reports BOM hits in .ops/**/*.json(l) without altering disk bytes."""
    _make_clean_pkg(tmp_path)
    ops_dir = tmp_path / ".ops" / "nested"
    ops_dir.mkdir(parents=True)

    json_file = ops_dir / "state.json"
    jsonl_file = ops_dir / "events.jsonl"
    raw_json = UTF8_BOM + b'{"ok": true}\n'
    raw_jsonl = UTF8_BOM + b'{"a": 1}\n{"b": 2}\n'
    json_file.write_bytes(raw_json)
    jsonl_file.write_bytes(raw_jsonl)

    res = _run_cli(["census-fix", "--repo-root", str(tmp_path), "--dry-run", "--json"])
    assert res.returncode == 0
    payload = json.loads(res.stdout)
    assert payload["ok"] is True
    assert payload["dry_run"] is True
    assert payload["bom"]["bom_found"] == 2
    assert payload["bom"]["stripped"] == 2
    assert json_file.read_bytes() == raw_json
    assert jsonl_file.read_bytes() == raw_jsonl


def test_live_strip_ops_and_target_deduplicated(tmp_path: Path) -> None:
    """Live run atomically strips BOMs from .ops/ and extra --target paths."""
    _make_clean_pkg(tmp_path)
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)

    ops_json = ops_dir / "cfg.json"
    ops_json.write_bytes(UTF8_BOM + b'{"k": "v"}\n')
    clean_json = ops_dir / "clean.json"
    clean_bytes = b'{"clean": true}\n'
    clean_json.write_bytes(clean_bytes)

    extra_dir = tmp_path / "extra"
    extra_dir.mkdir()
    extra_json = extra_dir / "ext.json"
    extra_json.write_bytes(UTF8_BOM + b'{"ext": 1}\n')

    # Pass both ops_json (duplicate of .ops scan) and extra_dir
    res = _run_cli(
        [
            "census-fix",
            "--repo-root",
            str(tmp_path),
            "--target",
            str(ops_json),
            "--target",
            str(extra_dir),
            "--json",
        ]
    )
    assert res.returncode == 0
    payload = json.loads(res.stdout)
    assert payload["ok"] is True
    assert payload["bom"]["files_scanned"] == 3
    assert payload["bom"]["bom_found"] == 2
    assert payload["bom"]["stripped"] == 2
    assert not ops_json.read_bytes().startswith(UTF8_BOM)
    assert json.loads(ops_json.read_text(encoding="utf-8")) == {"k": "v"}
    assert not extra_json.read_bytes().startswith(UTF8_BOM)
    assert json.loads(extra_json.read_text(encoding="utf-8")) == {"ext": 1}
    assert clean_json.read_bytes() == clean_bytes


def test_malformed_json_with_bom_is_skipped_and_fails(tmp_path: Path) -> None:
    """Malformed JSON with leading BOM is left untouched, reported, and exits 1."""
    _make_clean_pkg(tmp_path)
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)

    bad_file = ops_dir / "broken.json"
    bad_bytes = UTF8_BOM + b"{not valid json"
    bad_file.write_bytes(bad_bytes)

    res = _run_cli(["census-fix", "--repo-root", str(tmp_path), "--json"])
    assert res.returncode == 1
    payload = json.loads(res.stdout)
    assert payload["ok"] is False
    assert payload["bom"]["skipped"] == 1
    assert len(payload["bom"]["errors"]) == 1
    assert bad_file.read_bytes() == bad_bytes

    res_no_fail = _run_cli(
        ["census-fix", "--repo-root", str(tmp_path), "--no-fail", "--json"]
    )
    assert res_no_fail.returncode == 0


def test_read_only_subpackage_parity_reports_missing_init(tmp_path: Path) -> None:
    """Missing __init__.py is reported in plain-English & JSON without creating any file."""
    _make_clean_pkg(tmp_path)
    subpkg = tmp_path / "fractalpus" / "subpkg"
    subpkg.mkdir(parents=True)
    (subpkg / "mod.py").write_text("Y = 2\n", encoding="utf-8")
    init_path = subpkg / "__init__.py"
    assert not init_path.exists()

    res_json = _run_cli(["census-fix", "--repo-root", str(tmp_path), "--json"])
    assert res_json.returncode == 1
    payload = json.loads(res_json.stdout)
    assert payload["ok"] is False
    parity = payload["subpackage_parity"]
    assert parity["status"] == "fail"
    assert parity["read_only"] is True
    assert "fractalpus.subpkg" in parity["missing_init"]
    assert not init_path.exists()

    res_text = _run_cli(["census-fix", "--repo-root", str(tmp_path)])
    assert res_text.returncode == 1
    assert "fractalpus.subpkg" in res_text.stdout
    assert "missing __init__.py" in res_text.stdout
    assert not init_path.exists()

    res_no_fail = _run_cli(["census-fix", "--repo-root", str(tmp_path), "--no-fail"])
    assert res_no_fail.returncode == 0


def test_live_entrypoint_discovery_and_dispatch(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """fractalpus.commands discovers census-fix and dispatches dry-run BOM detection."""
    _make_clean_pkg(tmp_path)
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    bom_file = ops_dir / "sample.json"
    raw_bytes = UTF8_BOM + b'{"hello": "world"}\n'
    bom_file.write_bytes(raw_bytes)

    spec = get_command_spec("census-fix")
    assert spec is not None
    assert spec.name == "census-fix"
    assert spec.group == "vitals"
    assert spec.register_parser is register_parser
    assert spec.handler is cmd_census_fix

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    spec.register_parser(subparsers)
    args = parser.parse_args(
        ["census-fix", "--repo-root", str(tmp_path), "--dry-run", "--json"]
    )
    rc = args.func(args)
    captured = capsys.readouterr()

    assert rc == 0
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["dry_run"] is True
    assert payload["bom"]["bom_found"] == 1
    assert payload["bom"]["stripped"] == 1
    assert bom_file.read_bytes() == raw_bytes
