"""Tests for Track Q Blood S0 Python fast-path (`skip_dirs`, `hygiene_fast`, `.ops/.cache`)."""

from __future__ import annotations

import os
import time
from pathlib import Path

from fractalpus.architect.ast_conflict_cones import (
    _EFFECTIVE_SKIP_DIRS,
    _GRAPH_MEM_CACHE,
    build_symbol_graph,
)
from fractalpus.infra.subprocess_util import scan_source_for_unprotected_subprocesses
from fractalpus.native_cutover.blood_s0_fastpath import (
    CANONICAL_SKIP_DIRS,
    clear_fastpath_caches,
    fastpath_status,
    filter_paths_batch,
    is_canonical_skip_dir,
    load_ops_cache_json,
    prune_dirnames_in_place,
    save_ops_cache_json,
    scan_diff_batch_fast,
    should_skip_rel_path,
)
from fractalpus.organ_probes.subpackage_wiring_coverage import (
    _REPORT_MEM_CACHE,
    audit_subpackage_wiring,
    run_hygiene_fast_probe,
)


def test_skip_dirs_canonical_parity_and_egg_info() -> None:
    assert CANONICAL_SKIP_DIRS.issubset(_EFFECTIVE_SKIP_DIRS)
    assert is_canonical_skip_dir(".git")
    assert is_canonical_skip_dir(".worktrees")
    assert is_canonical_skip_dir("__pycache__")
    assert is_canonical_skip_dir("my_pkg.egg-info")
    assert not is_canonical_skip_dir(".egg-info")
    assert not is_canonical_skip_dir("fractalpus")
    assert not is_canonical_skip_dir("")

    assert should_skip_rel_path("fractalpus/__pycache__/foo.pyc")
    assert should_skip_rel_path(r"a\b\.venv\lib\x.py")
    assert should_skip_rel_path("./pkg/foo.egg-info/PKG-INFO")
    assert not should_skip_rel_path("fractalpus/architect/ast_conflict_cones.py")
    assert not should_skip_rel_path("")


def test_prune_dirnames_in_place() -> None:
    dirs = ["z_mod", "__pycache__", "alpha", "foo.egg-info", "tests", ".worktrees"]
    prune_dirnames_in_place(dirs, extra_skip={"tests"})
    assert dirs == ["alpha", "z_mod"]


def test_filter_paths_batch_python_fallback_and_unavailable_native() -> None:
    clear_fastpath_caches()
    paths = [
        "fractalpus/cli.py",
        ".git/config",
        "node_modules/pkg/index.js",
        "fractalpus/architect/ast_conflict_cones.py",
        "dist/foo.whl",
    ]
    res_py = filter_paths_batch(paths, prefer_native=False)
    assert res_py["backend"] == "python"
    assert res_py["skipped_count"] == 3
    assert res_py["kept"] == [
        "fractalpus/cli.py",
        "fractalpus/architect/ast_conflict_cones.py",
    ]

    # Empty PATH + nonexistent FRACTALPUS_NATIVE_BIN -> clean fallback, no crash
    res_fallback = filter_paths_batch(
        paths,
        env={"PATH": "", "FRACTALPUS_NATIVE_BIN": "/nonexistent/fractalpus-native"},
        force_native=True,
    )
    assert res_fallback["backend"] == "python"
    assert res_fallback["kept"] == res_py["kept"]


def test_hygiene_fast_batch_and_wiring_probe() -> None:
    clear_fastpath_caches()
    clean = scan_diff_batch_fast(
        [{"path": "fractalpus/demo.py", "content": "def ok() -> int:\n    return 1\n"}],
        prefer_native=False,
    )
    assert clean["ok"] is True
    assert clean["files_checked"] == 1
    assert clean["findings"] == []

    dirty = run_hygiene_fast_probe(
        [
            {"path": "config/.env", "content": "FOO=bar\n"},
            {"path": "src/a.py", "content": "p = 'C:\\\\Users\\\\alice_real\\\\secret'\n"},
            {"path": "src/b.py", "content": "tok = '" + "ghp_" + "1234567890abcdefghij123456'\n"},
        ],
        prefer_native=False,
    )
    assert dirty["ok"] is False
    codes = {f["code"] for f in dirty["findings"]}
    assert "FORBIDDEN_FILE_NAME" in codes
    assert "HARDCODED_LOCAL_USER_PATH" in codes
    assert "SECRET_TOKEN_PATTERN" in codes


def test_ops_cache_safe_when_missing_ops_dir(tmp_path: Path) -> None:
    assert load_ops_cache_json(tmp_path, "missing.json") is None
    # Without .ops dir, save returns False without raising
    assert save_ops_cache_json(tmp_path, "test.json", {"k": 1}) is False

    (tmp_path / ".ops").mkdir()
    assert save_ops_cache_json(tmp_path, "test.json", {"k": 1}) is True
    assert load_ops_cache_json(tmp_path, "test.json") == {"k": 1}


def test_build_symbol_graph_cache_hit_and_invalidation(tmp_path: Path) -> None:
    (tmp_path / ".ops").mkdir()
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    mod_a = pkg / "a.py"
    mod_b = pkg / "b.py"
    mod_a.write_text("def alpha() -> int:\n    return 1\n", encoding="utf-8")
    mod_b.write_text("from pkg.a import alpha\n", encoding="utf-8")

    _GRAPH_MEM_CACHE.clear()
    g1 = build_symbol_graph(tmp_path, exclude_tests=True, emit_ledger=False)
    assert g1["files_indexed"] == 2
    assert "alpha" in g1["files"]["pkg/a.py"]["exports"]
    assert (tmp_path / ".ops" / ".cache" / "ast_conflict_cones_graph_cache.json").is_file()

    # Clear memory cache to force disk cache hit
    _GRAPH_MEM_CACHE.clear()
    g2 = build_symbol_graph(tmp_path, exclude_tests=True, emit_ledger=False)
    assert g2["files_indexed"] == 2
    assert "alpha" in g2["files"]["pkg/a.py"]["exports"]

    # Modify file -> mtime/size changes -> cache MUST invalidate
    time.sleep(0.02)
    mod_a.write_text(
        "def alpha() -> int:\n    return 1\n\ndef beta() -> int:\n    return 2\n",
        encoding="utf-8",
    )
    os.utime(mod_a, None)
    g3 = build_symbol_graph(tmp_path, exclude_tests=True, emit_ledger=False)
    assert "beta" in g3["files"]["pkg/a.py"]["exports"]


def test_audit_subpackage_wiring_cache_hit_and_invalidation(tmp_path: Path) -> None:
    (tmp_path / ".ops").mkdir()
    (tmp_path / "fractalpus" / "alpha").mkdir(parents=True)
    (tmp_path / "fractalpus" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "fractalpus" / "alpha" / "__init__.py").write_text("X = 1\n", encoding="utf-8")

    _REPORT_MEM_CACHE.clear()
    r1 = audit_subpackage_wiring(tmp_path)
    assert r1["counts"]["total"] == 1
    assert "alpha" in r1["subpackages"]
    assert (tmp_path / ".ops" / ".cache" / "subpackage_wiring_report_cache.json").is_file()

    # Disk cache hit
    _REPORT_MEM_CACHE.clear()
    r2 = audit_subpackage_wiring(tmp_path)
    assert r2["counts"]["total"] == 1

    # Add new subpackage -> cache MUST invalidate
    (tmp_path / "fractalpus" / "beta").mkdir(parents=True)
    (tmp_path / "fractalpus" / "beta" / "__init__.py").write_text("Y = 2\n", encoding="utf-8")
    r3 = audit_subpackage_wiring(tmp_path)
    assert r3["counts"]["total"] == 2
    assert "beta" in r3["subpackages"]


def test_blood_s0_fastpath_zero_unprotected_subprocesses() -> None:
    src_path = (
        Path(__file__).resolve().parents[1]
        / "fractalpus"
        / "native_cutover"
        / "blood_s0_fastpath.py"
    )
    violations = scan_source_for_unprotected_subprocesses(
        src_path.read_text(encoding="utf-8"),
        path=str(src_path),
    )
    assert violations == []


def test_fastpath_status_shape() -> None:
    st = fastpath_status()
    assert isinstance(st["native_available"], bool)
    assert isinstance(st["blood_available"], bool)
    assert st["canonical_skip_dirs_count"] == len(CANONICAL_SKIP_DIRS)
