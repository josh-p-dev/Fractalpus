"""Behavioral tests for DY-3 #8695: path_shadow_healer_cell extraction from dirty_install_healer."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

from fractalpus.upgrade_cells import dirty_install_healer, path_shadow_healer_cell


def _cli_name() -> str:
    return "fractalpus.exe" if os.name == "nt" else "fractalpus"


def test_path_shadow_scan_and_quarantine_dry_run_and_apply(tmp_path: Path) -> None:
    active_dir = tmp_path / "active_bin"
    stale_dir = tmp_path / "stale_bin"
    other_dir = tmp_path / "other_bin"
    quarantine_dir = tmp_path / "quarantine"
    active_dir.mkdir()
    stale_dir.mkdir()
    other_dir.mkdir()

    name = _cli_name()
    active_bytes = b"fractalpus-active-binary-v2.0.0"
    stale_bytes = b"fractalpus-stale-shim-v1.0.0"
    unrelated_bytes = b"unrelated-tool-payload"

    active_bin = active_dir / name
    stale_bin = stale_dir / name
    unrelated_bin = other_dir / ("mytool.exe" if os.name == "nt" else "mytool")

    active_bin.write_bytes(active_bytes)
    stale_bin.write_bytes(stale_bytes)
    unrelated_bin.write_bytes(unrelated_bytes)

    path_env = os.pathsep.join([str(stale_dir), str(active_dir), str(other_dir)])
    versions = {
        os.path.normcase(str(active_bin)): "2.0.0",
        os.path.normcase(str(stale_bin)): "1.0.0",
    }

    def _fake_version_probe(target: Path) -> str | None:
        return versions.get(os.path.normcase(str(target)))

    # 1. Dry-run detects stale shadow without mutating files or creating quarantine dir.
    dry_res = path_shadow_healer_cell.quarantine_shadow_binaries(
        path_env=path_env,
        active_binary=active_bin,
        quarantine_dir=quarantine_dir,
        dry_run=True,
        version_probe_fn=_fake_version_probe,
    )
    assert dry_res["ok"] is True
    assert dry_res["healed"] is False
    assert dry_res["dry_run"] is True
    assert len(dry_res["stale_shadows"]) == 1
    assert Path(dry_res["stale_shadows"][0]["path"]) == stale_bin
    assert "sha384_mismatch" in dry_res["stale_shadows"][0]["reasons"]
    assert "stale_version" in dry_res["stale_shadows"][0]["reasons"]
    assert len(dry_res["quarantined"]) == 1
    assert dry_res["quarantined"][0]["dry_run"] is True
    assert stale_bin.exists()
    assert stale_bin.read_bytes() == stale_bytes
    assert active_bin.exists()
    assert unrelated_bin.exists()
    assert not quarantine_dir.exists()

    # 2. Apply quarantines stale shim, preserving bytes for rollback.
    apply_res = dirty_install_healer.quarantine_shadow_binaries(
        path_env=path_env,
        active_binary=active_bin,
        quarantine_dir=quarantine_dir,
        dry_run=False,
        version_probe_fn=_fake_version_probe,
    )
    assert apply_res["ok"] is True
    assert apply_res["healed"] is True
    assert apply_res["dry_run"] is False
    assert len(apply_res["quarantined"]) == 1
    dest = Path(apply_res["quarantined"][0]["destination"])
    assert not stale_bin.exists()
    assert dest.is_file()
    assert dest.parent == quarantine_dir
    assert dest.read_bytes() == stale_bytes
    expected_sha = hashlib.sha384(stale_bytes).hexdigest()
    assert apply_res["quarantined"][0]["sha384"] == expected_sha
    assert path_shadow_healer_cell.compute_sha384(dest) == expected_sha

    # Active binary and unrelated tool remain untouched.
    assert active_bin.is_file()
    assert active_bin.read_bytes() == active_bytes
    assert unrelated_bin.is_file()
    assert unrelated_bin.read_bytes() == unrelated_bytes


def test_identical_duplicate_classified_separately_and_skipped_by_default(tmp_path: Path) -> None:
    dir_a = tmp_path / "bin_a"
    dir_b = tmp_path / "bin_b"
    dir_a.mkdir()
    dir_b.mkdir()
    name = _cli_name()
    payload = b"same-fractalpus-binary-v2.5.0"
    active_bin = dir_a / name
    dup_bin = dir_b / name
    active_bin.write_bytes(payload)
    dup_bin.write_bytes(payload)

    path_env = os.pathsep.join([str(dir_a), str(dir_b)])
    scan = path_shadow_healer_cell.scan_path_shadow_binaries(
        path_env=path_env,
        active_binary=active_bin,
        active_version="2.5.0",
        version_probe_fn=lambda _p: "2.5.0",
    )
    assert scan["ok"] is True
    assert scan["stale_shadows"] == []
    assert len(scan["identical_duplicates"]) == 1
    assert Path(scan["identical_duplicates"][0]["path"]) == dup_bin

    res = path_shadow_healer_cell.quarantine_shadow_binaries(
        path_env=path_env,
        active_binary=active_bin,
        active_version="2.5.0",
        quarantine_dir=tmp_path / "q",
        dry_run=False,
        include_identical=False,
        version_probe_fn=lambda _p: "2.5.0",
    )
    assert res["healed"] is False
    assert res["quarantined"] == []
    assert dup_bin.is_file()


def test_dirty_install_healer_reexports_and_zero_circular_imports() -> None:
    # Re-exports preserve identity with extracted cell.
    assert dirty_install_healer.scan_path_shadow_binaries is path_shadow_healer_cell.scan_path_shadow_binaries
    assert dirty_install_healer.quarantine_shadow_binaries is path_shadow_healer_cell.quarantine_shadow_binaries
    assert dirty_install_healer.compute_sha384 is path_shadow_healer_cell.compute_sha384
    assert dirty_install_healer.extract_version_from_binary is path_shadow_healer_cell.extract_version_from_binary
    assert dirty_install_healer._discover_path_executables is path_shadow_healer_cell._discover_path_executables
    assert dirty_install_healer._extract_wrapper_python is path_shadow_healer_cell._extract_wrapper_python
    assert dirty_install_healer._probe_python_executable is path_shadow_healer_cell._probe_python_executable
    assert dirty_install_healer._HOLLOW_PROBE_SCRIPT == path_shadow_healer_cell._HOLLOW_PROBE_SCRIPT

    # AST check: path_shadow_healer_cell must never import dirty_install_healer.
    import ast

    cell_path = Path(path_shadow_healer_cell.__file__)
    tree = ast.parse(cell_path.read_text(encoding="utf-8"), filename=str(cell_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert "dirty_install_healer" not in mod
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert "dirty_install_healer" not in alias.name

    # Fresh subprocess loading path_shadow_healer_cell.py directly (bypassing
    # upgrade_cells/__init__.py eager re-exports) must NOT import dirty_install_healer.
    probe_code = (
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('path_shadow_cell_isolated', {str(cell_path)!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "assert 'fractalpus.upgrade_cells.dirty_install_healer' not in sys.modules\n"
        "assert callable(mod.scan_path_shadow_binaries)\n"
        "assert callable(mod.quarantine_shadow_binaries)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", probe_code],
        capture_output=True,
        text=True,
        shell=False,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
