"""Behavioral and performance regression tests for <5s exorcist harvest (UK-1)."""

from __future__ import annotations

import time
from pathlib import Path

from fractalpus.exorcist_cells.harvester_docs import _iter_repo_files
from fractalpus.exorcist_cells.harvester_structural import (
    _harvest_structural_inventory,
    harvest_repo_evidence,
)


def _create_mixed_synthetic_repo(root: Path, *, num_py_files: int) -> None:
    """Create a realistic synthetic repo with prod, test, config, and JS/RS files."""
    pkg = root / "pkg"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    for idx in range(num_py_files):
        next_idx = (idx + 1) % num_py_files
        (pkg / f"mod_{idx}.py").write_text(
            f"from pkg import mod_{next_idx}\n"
            f"TIMEOUT_SEC = {idx + 1}\n"
            f"def fn_{idx}(x: int) -> int:\n"
            f"    try:\n"
            f"        return x + {idx}\n"
            f"    except ValueError:\n"
            f"        pass\n"
            f"    return 0\n",
            encoding="utf-8",
        )
    tests_dir = root / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)
    (tests_dir / "test_sample.py").write_text(
        "from pkg import mod_0\n"
        "def test_fn_0() -> None:\n"
        "    assert mod_0.fn_0(1) == 1\n",
        encoding="utf-8",
    )
    (root / "config.json").write_text('{"retries": 3}\n', encoding="utf-8")
    (root / "broken.py").write_text("def oops(:\n", encoding="utf-8")


def test_parallel_structural_inventory_parity_and_speed(tmp_path: Path) -> None:
    """Verify parallel structural inventory extracts exact facts quickly."""
    _create_mixed_synthetic_repo(tmp_path, num_py_files=160)
    files, truncated = _iter_repo_files(tmp_path)
    assert not truncated

    t0 = time.perf_counter()
    inventory, unparseable = _harvest_structural_inventory(
        files, max_doc_chars=200_000
    )
    elapsed = time.perf_counter() - t0

    assert len(unparseable) == 1
    assert unparseable[0]["path"] == "broken.py"
    assert len(inventory.unreferenced_modules) == 0
    assert len(inventory.silent_except_blocks) == 160
    assert len(inventory.test_file_ratios) == 1
    assert inventory.test_file_ratios[0]["test_count"] == 1
    assert inventory.test_file_ratios[0]["assert_count"] == 1
    assert any(h["path"] == "config.json" for h in inventory.hardcoded_numeric_constants)
    assert elapsed < 5.0


def test_harvest_repo_evidence_runs_under_5s(tmp_path: Path) -> None:
    """Verify end-to-end harvest_repo_evidence completes in <5s with full stats."""
    _create_mixed_synthetic_repo(tmp_path, num_py_files=100)
    t0 = time.perf_counter()
    packet = harvest_repo_evidence(tmp_path, max_doc_chars=200_000)
    elapsed = time.perf_counter() - t0

    assert packet.stats["test_file_count"] == 1
    assert packet.stats["silent_except_count"] == 100
    assert packet.stats["unparseable_py_file_count"] == 1
    assert packet.stats["unreferenced_module_count"] == 0
    assert elapsed < 5.0
