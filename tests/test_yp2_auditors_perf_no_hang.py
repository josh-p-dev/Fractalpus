"""Regression and performance tests for YP-2 (#7640) auditor hangs."""

from __future__ import annotations

import time
from pathlib import Path

from fractalpus.anti_sandbag_auditor import audit_repo
from fractalpus.anti_theater_guard import run_pre_pr_quality_gate


def _write_clean_modules(tmp_path: Path, count: int) -> list[Path]:
    src = tmp_path / "pkg"
    src.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for idx in range(count):
        p = src / f"mod_{idx:02d}.py"
        p.write_text(
            f'"""Module {idx}."""\n\n\ndef add_{idx}(a: int, b: int) -> int:\n    return a + b\n',
            encoding="utf-8",
        )
        paths.append(p)
    return paths


def test_anti_theater_guard_scoped_26_files_fast_no_hang(tmp_path: Path) -> None:
    targets = _write_clean_modules(tmp_path, 26)
    # Add unrelated noise files that must NOT be walked when target_paths is provided.
    noise_dir = tmp_path / "noise"
    noise_dir.mkdir()
    for idx in range(20):
        (noise_dir / f"noise_{idx:02d}.py").write_text(
            "DATA = {'focus_theft_events': 0}\n",
            encoding="utf-8",
        )

    t0 = time.perf_counter()
    report = run_pre_pr_quality_gate(
        tmp_path,
        target_paths=[str(p) for p in targets],
        strict=True,
    )
    elapsed = time.perf_counter() - t0

    assert elapsed < 2.0, f"Expected <2.0s, took {elapsed:.3f}s"
    assert report["counts"]["anti_theater"] == 0
    assert report["anti_theater_report"]["scoped"] is True
    assert report["anti_theater_report"]["scanned_files"] == 26


def test_anti_theater_guard_strict_still_catches_violation(tmp_path: Path) -> None:
    bad = tmp_path / "pkg" / "bad.py"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text(
        "def metrics() -> dict[str, int]:\n    return {'focus_theft_events': 0}\n",
        encoding="utf-8",
    )

    report = run_pre_pr_quality_gate(
        tmp_path,
        target_paths=[str(bad)],
        strict=True,
    )

    assert report["decision"] == "hold"
    assert report["counts"]["anti_theater"] >= 1


def test_anti_sandbag_auditor_dedupes_targets_and_fast(tmp_path: Path) -> None:
    targets = _write_clean_modules(tmp_path, 26)
    duplicated = [str(p) for p in targets] + [str(p) for p in targets]

    t0 = time.perf_counter()
    result = audit_repo(
        tmp_path,
        target_paths=duplicated,
        strict=True,
        offline=True,
        frontier=True,
    )
    elapsed = time.perf_counter() - t0

    assert elapsed < 2.0, f"Expected <2.0s, took {elapsed:.3f}s"
    assert isinstance(result["frontier_inquisition"], dict)
    assert isinstance(result["intelligence_tier"], str)
    assert result["intelligence_tier"]
    assert result["passed"] is True
