"""Behavioral tests for architect wave_partitioner and strangler_planner."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.architect.strangler_planner import rank_strangler_hotspots
from fractalpus.architect.wave_partitioner import (
    _verify_all_lanes_disjoint,
    partition_epic_wave,
)


def _create_repo_files(root: Path, rel_paths: list[str]) -> None:
    for rel in rel_paths:
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("VALUE = 1\n", encoding="utf-8")


def test_partition_epic_wave_deterministic_and_disjoint(tmp_path: Path) -> None:
    files = [
        "pkg_a/alpha.py",
        "pkg_a/beta.py",
        "pkg_b/gamma.py",
        "pkg_c/delta.py",
        "pkg_d/epsilon.py",
    ]
    _create_repo_files(tmp_path, files)

    first = partition_epic_wave(tmp_path, target_files=files, emit_ledger=False)
    second = partition_epic_wave(tmp_path, target_files=files, emit_ledger=False)

    assert first["disjoint_verified"] is True
    assert first["overlap_count"] == 0
    assert first["conversations"] == second["conversations"]

    seen_files: set[str] = set()
    for conv in first["conversations"]:
        lane_files = set(conv["files"])
        assert lane_files.isdisjoint(seen_files)
        seen_files.update(lane_files)
    assert seen_files == set(files)


def test_verify_all_lanes_disjoint_rejects_file_overlap() -> None:
    with pytest.raises(ValueError, match="Pairwise file overlap"):
        _verify_all_lanes_disjoint(
            [("lane_a", ["a/one.py"]), ("lane_b", ["b/two.py"])],
            named_files=[("lane_a", ["shared.py"]), ("lane_b", ["shared.py"])],
        )


def test_partition_epic_wave_no_invented_cap_on_many_disjoint_units(
    tmp_path: Path,
) -> None:
    files = [f"mod_{i:02d}/unit.py" for i in range(40)]
    _create_repo_files(tmp_path, files)

    manifest = partition_epic_wave(
        tmp_path,
        target_files=files,
        granularity="micro",
        emit_ledger=False,
    )

    assert manifest["disjoint_verified"] is True
    assert manifest["overlap_count"] == 0
    assert manifest["lane_count"] == 40
    assert len(manifest["conversations"]) == 40


def test_rank_strangler_hotspots_ordering_and_tie_breaking() -> None:
    assert rank_strangler_hotspots([]) == []

    single = [{"path": "only.py", "contention_score": 10.0, "import_fan_in": 1, "lines": 50}]
    assert [r["path"] for r in rank_strangler_hotspots(single)] == ["only.py"]

    candidates = [
        {"path": "z_tie.py", "contention_score": 50.0, "import_fan_in": 4, "lines": 200},
        {"path": "a_tie.py", "contention_score": 50.0, "import_fan_in": 4, "lines": 200},
        {"path": "bigger_loc.py", "contention_score": 50.0, "import_fan_in": 4, "lines": 400},
        {"path": "higher_fanin.py", "contention_score": 50.0, "import_fan_in": 8, "lines": 100},
        {"path": "top_score.py", "contention_score": 90.0, "import_fan_in": 1, "lines": 50},
    ]
    ranked = rank_strangler_hotspots(candidates)
    assert [r["path"] for r in ranked] == [
        "top_score.py",
        "higher_fanin.py",
        "bigger_loc.py",
        "a_tie.py",
        "z_tie.py",
    ]
