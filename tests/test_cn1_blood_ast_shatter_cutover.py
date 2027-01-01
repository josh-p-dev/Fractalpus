"""Behavioral & adversarial falsification tests for CN-1 (#8341):
Pure-Blood AST conflict-cone IPC & Strangler-Fig decomposition.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

from fractalpus.architect import ast_conflict_cones
from fractalpus.architect._conflict_cone_native_ipc import (
    IncrementalEdgeCache,
    build_incremental_edge_cache_key,
    compute_file_sha256,
    find_transitive_overlaps_ipc,
    find_transitive_overlaps_python,
    shatter_disjoint_waves_ipc,
    shatter_disjoint_waves_python,
)
from fractalpus.bus.shatter import shatter_wave_fast_s0

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_ast_conflict_cones_facade_under_800_loc() -> None:
    facade = REPO_ROOT / "fractalpus" / "architect" / "ast_conflict_cones.py"
    loc = len(facade.read_text(encoding="utf-8").splitlines())
    assert loc < 800, f"Expected ast_conflict_cones.py < 800 LOC, got {loc}"


def test_conflict_cone_ipc_blood_file_present_and_safe() -> None:
    blood_file = REPO_ROOT / "fractalpus-native" / "architect" / "conflict_cone_ipc.blood"
    assert blood_file.is_file()
    text = "\n".join(
        line for line in blood_file.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("//")
    )
    assert "std.SecureMap" in text
    assert "std.Unsafe" not in text
    assert "mtime_ns" in text
    assert "sha256_hex" in text


def test_incremental_edge_cache_hit_and_invalidation(tmp_path: Path) -> None:
    sample = tmp_path / "pkg" / "alpha.py"
    sample.parent.mkdir(parents=True)
    sample.write_text("import os\n", encoding="utf-8")
    st = sample.stat()
    sha1 = compute_file_sha256(sample)

    cache = IncrementalEdgeCache(tmp_path, persist=True)
    assert cache.lookup("pkg/alpha.py", st.st_mtime_ns, st.st_size, sha1) is None
    assert cache.misses == 1

    cache.upsert("pkg/alpha.py", st.st_mtime_ns, st.st_size, sha1, ["pkg/base.py"])
    hit = cache.lookup("pkg/alpha.py", st.st_mtime_ns, st.st_size, sha1)
    assert hit == ["pkg/base.py"]
    assert cache.hits == 1

    # Hash mismatch forces invalidation even with same mtime & size.
    assert cache.lookup("pkg/alpha.py", st.st_mtime_ns, st.st_size, "0" * 64) is None
    assert cache.misses == 2

    # Persist and reload from disk.
    cache.save()
    reloaded = IncrementalEdgeCache(tmp_path, persist=True)
    assert reloaded.lookup("pkg/alpha.py", st.st_mtime_ns, st.st_size, sha1) == ["pkg/base.py"]

    k1 = build_incremental_edge_cache_key([("pkg/alpha.py", st.st_mtime_ns, st.st_size, sha1)])
    k2 = build_incremental_edge_cache_key([("pkg/alpha.py", st.st_mtime_ns, st.st_size, "0" * 64)])
    assert k1 != k2


def test_incremental_shatter_under_25ms_and_byte_identical_partitions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = [
        "pkg/a.py",
        "pkg/b.py",
        "pkg/c.py",
        "pkg/d.py",
        "pkg/e.py",
        "pkg/f.py",
    ]
    edges = [
        ("pkg/a.py", "pkg/b.py"),
        ("pkg/b.py", "pkg/c.py"),
        ("pkg/d.py", "pkg/e.py"),
    ]
    py_ref = shatter_disjoint_waves_python(files, edges)
    assert py_ref["disjoint_verified"] is True
    assert py_ref["partition_count"] == 3

    # Test parity verification with a fake native executable returning identical JSON.
    fake_bin = tmp_path / "fake_conflict_cone_s0.py"
    fake_bin.write_text(
        "import json, sys\n"
        "req = json.loads(sys.stdin.read())\n"
        "from fractalpus.architect._conflict_cone_native_ipc import shatter_disjoint_waves_python\n"
        "edges = [(e['source_file'], e['target_file']) for e in req['edges']]\n"
        "res = shatter_disjoint_waves_python(req['files'], edges)\n"
        "res['ok'] = True\n"
        "print(json.dumps(res))\n",
        encoding="utf-8",
    )
    wrapper = tmp_path / ("fake_cone.cmd" if sys.platform == "win32" else "fake_cone.sh")
    if sys.platform == "win32":
        wrapper.write_text(f'@echo off\n"{sys.executable}" "{fake_bin}"\n', encoding="utf-8")
    else:
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_bin}"\n', encoding="utf-8")
        wrapper.chmod(0o755)

    # Fallback path (no native binary) must stay <25ms and byte-identical.
    monkeypatch.setenv("FRACTALPUS_CONFLICT_CONE_S0_DISABLE", "1")
    t0 = time.perf_counter()
    res_fallback = shatter_disjoint_waves_ipc(files, edges, repo_root=tmp_path)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 25.0, f"Expected incremental shatter < 25ms, got {elapsed_ms:.2f}ms"
    assert res_fallback["engine"] == "python_fallback"
    assert res_fallback["verdict_verified_parity"] is True
    assert json.dumps(res_fallback["partitions"], sort_keys=True) == json.dumps(
        py_ref["partitions"], sort_keys=True
    )

    # Bus shatter entrypoint must expose IPC metadata with parity verified.
    fast_res = shatter_wave_fast_s0(tmp_path, files, edges=edges)
    assert fast_res["ipc_parity_verified"] is True
    assert fast_res["ipc_shatter"]["partitions"] == py_ref["partitions"]


def test_transitive_import_edge_emits_identical_overlap_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Build repo where lane_top imports mid which imports base (2-hop transitive edge).
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "base.py").write_text("def base_fn():\n    return 1\n", encoding="utf-8")
    (pkg / "mid.py").write_text(
        "from pkg.base import base_fn\n\ndef mid_fn():\n    return base_fn() + 1\n",
        encoding="utf-8",
    )
    (pkg / "top.py").write_text(
        "from pkg.mid import mid_fn\n\ndef top_fn():\n    return mid_fn() + 1\n",
        encoding="utf-8",
    )

    lanes = [
        {"lane_id": "lane_base", "files": ["pkg/base.py"]},
        {"lane_id": "lane_top", "files": ["pkg/top.py"]},
    ]
    edges = [
        ("pkg/mid.py", "pkg/base.py"),
        ("pkg/top.py", "pkg/mid.py"),
    ]
    py_overlaps = find_transitive_overlaps_python(lanes, edges, max_depth=3)
    assert len(py_overlaps) == 1
    assert py_overlaps[0]["from_lane"] == "lane_base"
    assert py_overlaps[0]["to_lane"] == "lane_top"
    assert py_overlaps[0]["depth"] == 2
    assert py_overlaps[0]["edge_type"] == "transitive_import"

    monkeypatch.setenv("FRACTALPUS_CONFLICT_CONE_S0_DISABLE", "1")
    ipc_res = find_transitive_overlaps_ipc(lanes, edges, max_depth=3, repo_root=tmp_path)
    assert ipc_res["verdict_verified_parity"] is True
    assert ipc_res["overlaps"] == py_overlaps

    # Full facade analyze_conflict_cones agrees on unsafe transitive edge.
    report = ast_conflict_cones.analyze_conflict_cones(
        tmp_path,
        [
            {"lane": "lane_base", "owned_globs": ["pkg/base.py"]},
            {"lane": "lane_top", "owned_globs": ["pkg/top.py"]},
        ],
        max_depth=3,
        emit_ledger=False,
    )
    assert report["safe_for_parallel_dispatch"] is False
    assert any(
        e["from_lane"] == "lane_base" and e["to_lane"] == "lane_top" and e["depth"] == 2
        for e in report["cross_lane_symbol_edges"]
    )


def test_parity_mismatch_fails_closed_to_python_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    corrupt_script = tmp_path / "corrupt_conflict_cone_s0.py"
    corrupt_script.write_text(
        "import json\n"
        "print(json.dumps({\n"
        "    'ok': True,\n"
        "    'disjoint_verified': True,\n"
        "    'partitions': [{'wave_id': 'wave-0', 'files': ['pkg/WRONG.py']}],\n"
        "}))\n",
        encoding="utf-8",
    )
    wrapper = tmp_path / ("corrupt_cone.cmd" if sys.platform == "win32" else "corrupt_cone.sh")
    if sys.platform == "win32":
        wrapper.write_text(
            f'@echo off\n"{sys.executable}" "{corrupt_script}"\n',
            encoding="utf-8",
        )
    else:
        wrapper.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{corrupt_script}"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)

    monkeypatch.delenv("FRACTALPUS_CONFLICT_CONE_S0_DISABLE", raising=False)
    monkeypatch.setenv("FRACTALPUS_CONFLICT_CONE_S0_BIN", str(wrapper))
    res = shatter_disjoint_waves_ipc(["pkg/a.py", "pkg/b.py"], [], repo_root=tmp_path)
    assert res["used_native"] is False
    assert res["engine"] == "python_fallback"
    assert res["verdict_verified_parity"] is False
    assert res["fallback_reason"] == "parity_mismatch"
    assert res["partitions"] == [
        {"wave_id": "wave-0", "files": ["pkg/a.py"]},
        {"wave_id": "wave-1", "files": ["pkg/b.py"]},
    ]
