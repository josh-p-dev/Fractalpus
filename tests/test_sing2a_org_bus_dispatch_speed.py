"""SING-2A (#9718): Behavioral tests for mtime-cached org_bus command dispatch."""
from __future__ import annotations

import ast
import json
import os
import pathlib
import sys
import time
from unittest.mock import patch

import pytest

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_BUS_DIR = _REPO_ROOT / "fractalpus" / "bus"
_CELLS_DIR = _REPO_ROOT / "fractalpus" / "bus_cells"


def _load_org_bus_module():
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    from scripts import org_bus

    return org_bus


def _reference_find_bus_command(org_bus_mod, target_cmd: str, pkg_dir: pathlib.Path) -> str | None:
    """Reference AST-scan implementation matching the pre-SING-2A contract."""
    if not pkg_dir.is_dir():
        return None
    normalized = target_cmd.replace("-", "_")
    checked: set[pathlib.Path] = set()
    for cand in (pkg_dir / f"{normalized}.py", pkg_dir / f"{target_cmd}.py"):
        if cand.is_file() and not cand.name.startswith("_"):
            checked.add(cand)
            if org_bus_mod._ast_module_claims_bus_command(cand, target_cmd):
                return cand.stem
    for py_file in sorted(pkg_dir.glob("*.py"), key=lambda p: p.name):
        if py_file in checked or py_file.name.startswith("_"):
            continue
        if org_bus_mod._ast_module_claims_bus_command(py_file, target_cmd):
            return py_file.stem
    return None


def _reference_find_cell_command(org_bus_mod, target_cmd: str, cells_dir: pathlib.Path) -> str | None:
    if not cells_dir.is_dir():
        return None
    for py_file in sorted(cells_dir.glob("*.py"), key=lambda p: p.name):
        if py_file.name.startswith("_"):
            continue
        if org_bus_mod._ast_cell_claims_subcommand(py_file, target_cmd):
            return py_file.stem
    return None


def test_parity_against_ast_scan_for_all_discovered_commands(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_CACHE_DIR", str(tmp_path / "cache"))
    org_bus = _load_org_bus_module()
    org_bus._DISPATCH_INDEX_CACHE.clear()

    bus_cmds: set[str] = set()
    for py_file in sorted(_BUS_DIR.glob("*.py")):
        if not py_file.name.startswith("_"):
            bus_cmds.update(org_bus._ast_extract_bus_commands(py_file))
    assert bus_cmds, "Expected at least one discovered bus command"

    for cmd in sorted(bus_cmds):
        expected = _reference_find_bus_command(org_bus, cmd, _BUS_DIR)
        actual = org_bus._find_bus_command_module(cmd, _BUS_DIR)
        assert actual == expected, f"bus parity mismatch for {cmd!r}: {actual!r} != {expected!r}"

    cell_cmds: set[str] = set()
    for py_file in sorted(_CELLS_DIR.glob("*.py")):
        if not py_file.name.startswith("_"):
            cell_cmds.update(org_bus._ast_extract_cell_commands(py_file))
    assert cell_cmds, "Expected at least one discovered bus_cell command"

    for cmd in sorted(cell_cmds):
        expected = _reference_find_cell_command(org_bus, cmd, _CELLS_DIR)
        actual = org_bus._find_bus_cell_command_module(cmd, _CELLS_DIR)
        assert actual == expected, f"bus_cell parity mismatch for {cmd!r}: {actual!r}"


def test_warm_cache_hit_skips_ast_parse_and_is_under_50ms(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FRACTALPUS_CACHE_DIR", str(tmp_path / "cache"))
    org_bus = _load_org_bus_module()
    org_bus._DISPATCH_INDEX_CACHE.clear()

    # Cold call populates both memory and persistent JSON cache.
    assert org_bus._find_bus_command_module("launch-one", _BUS_DIR) == "launch"
    assert org_bus._find_bus_cell_command_module("board-post", _CELLS_DIR) == "blackboard_cell"

    # 1) Warm in-memory cache hit must never invoke ast.parse and must finish <50ms.
    with patch.object(ast, "parse", side_effect=AssertionError("ast.parse must not run on warm memory hit")):
        t0 = time.perf_counter()
        res_bus = org_bus._find_bus_command_module("launch-one", _BUS_DIR)
        res_cell = org_bus._find_bus_cell_command_module("board-post", _CELLS_DIR)
        elapsed_mem_ms = (time.perf_counter() - t0) * 1000.0
    assert res_bus == "launch"
    assert res_cell == "blackboard_cell"
    assert elapsed_mem_ms < 50.0, f"warm memory dispatch took {elapsed_mem_ms:.2f}ms (>=50ms)"

    # 2) Simulate fresh process (clear in-memory cache, keep persistent JSON cache on disk).
    org_bus._DISPATCH_INDEX_CACHE.clear()
    with patch.object(ast, "parse", side_effect=AssertionError("ast.parse must not run on warm disk hit")):
        t0 = time.perf_counter()
        res_bus_disk = org_bus._find_bus_command_module("launch-one", _BUS_DIR)
        res_cell_disk = org_bus._find_bus_cell_command_module("board-post", _CELLS_DIR)
        elapsed_disk_ms = (time.perf_counter() - t0) * 1000.0
    assert res_bus_disk == "launch"
    assert res_cell_disk == "blackboard_cell"
    assert elapsed_disk_ms < 50.0, f"warm disk dispatch took {elapsed_disk_ms:.2f}ms (>=50ms)"


def test_cache_invalidates_on_add_modify_and_delete(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FRACTALPUS_CACHE_DIR", str(tmp_path / "cache"))
    pkg_dir = tmp_path / "fake_bus"
    pkg_dir.mkdir()
    mod_a = pkg_dir / "alpha.py"
    mod_a.write_text('register_bus_command("alpha-cmd", register=lambda s: None)\n', encoding="utf-8")

    org_bus = _load_org_bus_module()
    org_bus._DISPATCH_INDEX_CACHE.clear()

    assert org_bus._find_bus_command_module("alpha-cmd", pkg_dir) == "alpha"
    assert org_bus._find_bus_command_module("beta-cmd", pkg_dir) is None

    # Add new module -> must self-register immediately.
    mod_b = pkg_dir / "beta.py"
    mod_b.write_text('BusCommandSpec(names=("beta-cmd", "beta-alias"), register=lambda s: None)\n', encoding="utf-8")
    assert org_bus._find_bus_command_module("beta-cmd", pkg_dir) == "beta"
    assert org_bus._find_bus_command_module("beta-alias", pkg_dir) == "beta"

    # Modify existing module content + bump mtime_ns -> must pick up new command and drop old one.
    old_mtime_ns = mod_a.stat().st_mtime_ns
    mod_a.write_text('register_bus_command("alpha-renamed", register=lambda s: None)\n', encoding="utf-8")
    os.utime(mod_a, ns=(old_mtime_ns + 1_000_000_000, old_mtime_ns + 1_000_000_000))
    assert org_bus._find_bus_command_module("alpha-cmd", pkg_dir) is None
    assert org_bus._find_bus_command_module("alpha-renamed", pkg_dir) == "alpha"

    # Delete module -> must stop resolving its commands.
    mod_b.unlink()
    assert org_bus._find_bus_command_module("beta-cmd", pkg_dir) is None
    assert org_bus._find_bus_command_module("beta-alias", pkg_dir) is None


def test_unknown_command_and_missing_dir_return_none(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FRACTALPUS_CACHE_DIR", str(tmp_path / "cache"))
    org_bus = _load_org_bus_module()
    org_bus._DISPATCH_INDEX_CACHE.clear()

    assert org_bus._find_bus_command_module("definitely-not-a-real-cmd-9718", _BUS_DIR) is None
    assert org_bus._find_bus_cell_command_module("definitely-not-a-real-cmd-9718", _CELLS_DIR) is None
    assert org_bus._find_bus_command_module("status", tmp_path / "does-not-exist") is None
    assert org_bus._find_bus_cell_command_module("status", tmp_path / "does-not-exist") is None


def test_corrupt_cache_and_unwritable_cache_fail_open(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_root = tmp_path / "cache"
    monkeypatch.setenv("FRACTALPUS_CACHE_DIR", str(cache_root))
    pkg_dir = tmp_path / "fake_bus"
    pkg_dir.mkdir()
    (pkg_dir / "gamma.py").write_text(
        'register_bus_command("gamma-cmd", register=lambda s: None)\n',
        encoding="utf-8",
    )

    org_bus = _load_org_bus_module()
    org_bus._DISPATCH_INDEX_CACHE.clear()

    cache_path = org_bus._dispatch_cache_path("bus", pkg_dir)
    cache_path.parent.mkdir(parents=True, exist_ok=True)

    # 1) Corrupt JSON text.
    cache_path.write_text("{not valid json", encoding="utf-8")
    assert org_bus._find_bus_command_module("gamma-cmd", pkg_dir) == "gamma"

    # 2) Valid JSON with wrong schema version.
    org_bus._DISPATCH_INDEX_CACHE.clear()
    cache_path.write_text(json.dumps({"version": 999, "files": {}}), encoding="utf-8")
    assert org_bus._find_bus_command_module("gamma-cmd", pkg_dir) == "gamma"

    # 3) Valid JSON with malformed entry types.
    org_bus._DISPATCH_INDEX_CACHE.clear()
    cache_path.write_text(json.dumps({"version": 1, "files": {"gamma.py": "bad"}}), encoding="utf-8")
    assert org_bus._find_bus_command_module("gamma-cmd", pkg_dir) == "gamma"

    # 4) Unwritable cache directory fails open to in-memory/AST lookup without crashing.
    org_bus._DISPATCH_INDEX_CACHE.clear()
    blocker_file = tmp_path / "not_a_dir"
    blocker_file.write_text("file blocking mkdir", encoding="utf-8")
    monkeypatch.setenv("FRACTALPUS_CACHE_DIR", str(blocker_file))
    assert org_bus._find_bus_command_module("gamma-cmd", pkg_dir) == "gamma"


def test_org_bus_module_alias_preserved() -> None:
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    scripts_dir = str(_REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import org_bus as top_alias

    import scripts.org_bus as pkg_alias

    assert top_alias is pkg_alias
    assert top_alias._find_bus_command_module is pkg_alias._find_bus_command_module
