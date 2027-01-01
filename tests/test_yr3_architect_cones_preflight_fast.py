"""Behavioral tests for YR-3 (#7651): fast architect-cones preflight (<500ms)."""

from __future__ import annotations

import pathlib
import time
from unittest import mock

import pytest

from fractalpus.architect import ast_conflict_cones as acc
from fractalpus.bus.launch_cells import gates


def _create_realistic_repo(root: pathlib.Path, *, extra_files: int = 80) -> None:
    """Create a realistic multi-lane Python repo with excluded directories."""
    pkg = root / "pkg"
    (pkg / "alpha").mkdir(parents=True)
    (pkg / "beta").mkdir(parents=True)
    (pkg / "gamma").mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "alpha" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "beta" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "gamma" / "__init__.py").write_text("", encoding="utf-8")

    # alpha exports helper_fn; beta imports it (cross-lane symbol edge); gamma is disjoint.
    (pkg / "alpha" / "core.py").write_text(
        "def helper_fn(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )
    (pkg / "beta" / "consumer.py").write_text(
        "from pkg.alpha.core import helper_fn\n\n"
        "def run_beta() -> int:\n    return helper_fn(1)\n",
        encoding="utf-8",
    )
    (pkg / "gamma" / "isolated.py").write_text(
        "def standalone() -> str:\n    return 'ok'\n",
        encoding="utf-8",
    )

    # Extra unrelated modules to simulate a real repo.
    extra = root / "extra"
    extra.mkdir(parents=True)
    (extra / "__init__.py").write_text("", encoding="utf-8")
    for idx in range(extra_files):
        (extra / f"mod_{idx}.py").write_text(
            f"VALUE_{idx} = {idx}\n",
            encoding="utf-8",
        )

    # Excluded directories containing many decoy files that must be skipped.
    for excluded in (".git", "worktrees", "node_modules", "__pycache__"):
        d = root / excluded / "nested"
        d.mkdir(parents=True)
        for idx in range(25):
            (d / f"decoy_{idx}.py").write_text(
                "from pkg.alpha.core import helper_fn\n",
                encoding="utf-8",
            )


def test_direct_glob_overlap_detected(tmp_path: pathlib.Path) -> None:
    _create_realistic_repo(tmp_path, extra_files=10)
    lanes = [
        {"lane": "lane-a", "owned_globs": ["pkg/alpha/core.py"]},
        {"lane": "lane-b", "owned_globs": ["pkg/alpha/*.py"]},
    ]
    report = acc.analyze_conflict_cones(
        tmp_path,
        lanes,
        exclude_tests=True,
        max_depth=3,
        emit_ledger=False,
    )
    assert report["safe_for_parallel_dispatch"] is False
    overlaps = report["direct_glob_overlaps"]
    assert any(ov["file"] == "pkg/alpha/core.py" for ov in overlaps)


def test_cross_lane_symbol_edge_detected(tmp_path: pathlib.Path) -> None:
    _create_realistic_repo(tmp_path, extra_files=10)
    lanes = [
        {"lane": "lane-alpha", "owned_globs": ["pkg/alpha/core.py"]},
        {"lane": "lane-beta", "owned_globs": ["pkg/beta/consumer.py"]},
    ]
    report = acc.analyze_conflict_cones(
        tmp_path,
        lanes,
        exclude_tests=True,
        max_depth=3,
        emit_ledger=False,
    )
    assert report["safe_for_parallel_dispatch"] is False
    assert report["direct_glob_overlaps"] == []
    edges = report["cross_lane_symbol_edges"]
    assert any(
        e["source_file"] == "pkg/beta/consumer.py"
        and e["target_file"] == "pkg/alpha/core.py"
        and "helper_fn" in e.get("symbols", [])
        for e in edges
    )


def test_preflight_fast_under_500ms_and_skips_excluded_dirs(tmp_path: pathlib.Path) -> None:
    _create_realistic_repo(tmp_path, extra_files=80)
    lanes = [
        {"lane": "lane-alpha", "owned_globs": ["pkg/alpha/core.py"]},
        {"lane": "lane-gamma", "owned_globs": ["pkg/gamma/isolated.py"]},
    ]
    # Warm-up pass populates cache; subsequent preflight must be well under 500ms.
    acc.analyze_conflict_cones(
        tmp_path,
        lanes,
        exclude_tests=True,
        max_depth=3,
        emit_ledger=False,
    )
    t0 = time.perf_counter()
    report = acc.analyze_conflict_cones(
        tmp_path,
        lanes,
        exclude_tests=True,
        max_depth=3,
        emit_ledger=False,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 500.0, f"analyze_conflict_cones took {elapsed_ms:.1f}ms (expected <500ms)"
    assert report["safe_for_parallel_dispatch"] is True
    # Excluded directories must never be indexed.
    walked_paths = {rel for rel, _, _ in acc._walk_source_files(tmp_path.resolve(), exclude_tests=True)}
    for excluded in (".git", "worktrees", "node_modules", "__pycache__"):
        assert not any(p.startswith(f"{excluded}/") for p in walked_paths)


def test_gates_preflight_fail_open_on_error_and_timeout(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _create_realistic_repo(tmp_path, extra_files=5)
    prepared = [
        {"slot": "lane-a", "owned_globs": ["pkg/alpha/core.py"]},
        {"slot": "lane-b", "owned_globs": ["pkg/gamma/isolated.py"]},
    ]

    # Error path: fail open and return None.
    with mock.patch(
        "fractalpus.architect.ast_conflict_cones.analyze_conflict_cones",
        side_effect=RuntimeError("boom"),
    ):
        assert gates._run_preflight_architect_cones(tmp_path, prepared, timeout_s=1.0) is None

    # Timeout path: fail open, warn to stderr, and return None.
    def _slow(*_args: object, **_kwargs: object) -> dict[str, object]:
        time.sleep(0.5)
        return {"lanes_analyzed": 2}

    with mock.patch(
        "fractalpus.architect.ast_conflict_cones.analyze_conflict_cones",
        side_effect=_slow,
    ):
        res = gates._run_preflight_architect_cones(tmp_path, prepared, timeout_s=0.05)
        assert res is None
    err = capsys.readouterr().err
    assert "preflight timed out" in err
    assert "failing open" in err


def test_gates_preflight_runs_cleanly_on_disjoint_lanes(tmp_path: pathlib.Path) -> None:
    _create_realistic_repo(tmp_path, extra_files=10)
    prepared = [
        {"slot": "lane-alpha", "owned_globs": ["pkg/alpha/core.py"]},
        {"slot": "lane-gamma", "owned_globs": ["pkg/gamma/isolated.py"]},
    ]
    # Warm-up pass avoids cold-cache / shared-runner xdist jitter.
    gates._run_preflight_architect_cones(tmp_path, prepared, timeout_s=5.0)
    t0 = time.perf_counter()
    res = gates._run_preflight_architect_cones(tmp_path, prepared, timeout_s=5.0)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert res is not None
    assert res["lanes_analyzed"] == 2
    assert res["safe_for_parallel_dispatch"] is True
    assert res["direct_glob_overlaps"] == []
    assert res["cross_lane_symbol_edges_count"] == 0
    assert elapsed_ms < 2000.0, f"_run_preflight_architect_cones took {elapsed_ms:.1f}ms"
