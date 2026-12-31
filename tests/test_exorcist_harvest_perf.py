"""Performance and scaling regression tests for exorcist harvest."""

from __future__ import annotations

import time
from pathlib import Path

from fractalpus.exorcist_cells.harvester_docs import _iter_repo_files
from fractalpus.exorcist_cells.harvester_git import _harvest_todo_comments
from fractalpus.exorcist_cells.harvester_structural import (
    _harvest_structural_inventory,
)


def _create_synthetic_repo(root: Path, *, num_py_files: int) -> None:
    """Create a synthetic Python repository with interconnected local imports."""
    pkg = root / "pkg"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    for idx in range(num_py_files):
        next_idx = (idx + 1) % num_py_files
        (pkg / f"mod_{idx}.py").write_text(
            f"from pkg import mod_{next_idx}\n"
            f"TIMEOUT_SEC = {idx + 1}\n"
            f"def fn_{idx}(x: int) -> int:\n"
            f"    return x + {idx}\n",
            encoding="utf-8",
        )


def test_structural_inventory_scales_without_quadratic_blowup(tmp_path: Path) -> None:
    """Verify structural inventory + import graph runs quickly on 120 modules."""
    _create_synthetic_repo(tmp_path, num_py_files=120)
    files, truncated = _iter_repo_files(tmp_path)
    assert not truncated
    assert len(files) >= 120

    t0 = time.perf_counter()
    inventory, unparseable = _harvest_structural_inventory(
        files, max_doc_chars=200_000
    )
    elapsed = time.perf_counter() - t0

    assert not unparseable
    assert len(inventory.unreferenced_modules) == 0
    assert elapsed < 5.0


def test_todo_harvester_skips_tokenize_when_no_tag_present(tmp_path: Path) -> None:
    """Verify TODO comment harvesting finds real tags and skips clean files."""
    clean = tmp_path / "clean.py"
    clean.write_text("VALUE = 42\n# regular comment\n", encoding="utf-8")
    tagged = tmp_path / "tagged.py"
    tagged.write_text("VALUE = 1\n# TODO: clean up later\n", encoding="utf-8")

    files, _ = _iter_repo_files(tmp_path)
    hits = _harvest_todo_comments(files, max_doc_chars=200_000)
    assert len(hits) == 1
    assert hits[0]["path"] == "tagged.py"
    assert hits[0]["tag"] == "TODO"
