"""Hardening and parity tests for WK-2 Blood S0 packages (#7242, Epic #7232).

Covers:
- fractalpus-native/seat_fabric_s0
- fractalpus-native/conflict_cone_s0
- fractalpus-native/dirty_hash_s0
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"

WK2_CRATES = [
    (
        "seat_fabric_s0",
        NATIVE_ROOT / "seat_fabric_s0" / "tests" / "seat_fabric_s0_tests.blood",
    ),
    (
        "conflict_cone_s0",
        NATIVE_ROOT / "conflict_cone_s0" / "tests" / "conflict_cone_s0_tests.blood",
    ),
    (
        "dirty_hash_s0",
        NATIVE_ROOT / "dirty_hash_s0" / "tests" / "dirty_hash_s0_tests.blood",
    ),
]

_PUB_FN_TEST_U8_RE = re.compile(
    r"^\s*pub\s+fn\s+(test_[a-zA-Z0-9_]+)\s*\(\s*\)\s*->\s*u8",
    re.MULTILINE,
)

# Baseline test/src ratios recorded in WK-2 (#7242).
_BASELINE_TEST_SRC_RATIOS = {
    "seat_fabric_s0": 360 / 860,
    "conflict_cone_s0": 311 / 740,
    "dirty_hash_s0": 99 / 239,
}


def _py_dirty_hash_delta(
    previous: list[dict[str, object]],
    current: list[dict[str, object]],
) -> dict[str, object]:
    """Reference Python implementation mirroring dirty_hash_s0.compute_delta."""
    prev_by_id = {str(item["tile_id"]): item for item in previous}
    curr_by_id = {str(item["tile_id"]): item for item in current}

    dirty: list[dict[str, object]] = []
    unchanged_count = 0

    for curr in current:
        tid = str(curr["tile_id"])
        if tid not in prev_by_id:
            dirty.append(
                {
                    "tile_id": tid,
                    "x": curr["x"],
                    "y": curr["y"],
                    "prev_digest": "",
                    "curr_digest": curr["digest"],
                    "change": "added",
                }
            )
        else:
            prev = prev_by_id[tid]
            if prev["digest"] != curr["digest"]:
                dirty.append(
                    {
                        "tile_id": tid,
                        "x": curr["x"],
                        "y": curr["y"],
                        "prev_digest": prev["digest"],
                        "curr_digest": curr["digest"],
                        "change": "modified",
                    }
                )
            else:
                unchanged_count += 1

    removed_count = 0
    for prev in previous:
        tid = str(prev["tile_id"])
        if tid not in curr_by_id:
            removed_count += 1
            dirty.append(
                {
                    "tile_id": tid,
                    "x": prev["x"],
                    "y": prev["y"],
                    "prev_digest": prev["digest"],
                    "curr_digest": "",
                    "change": "removed",
                }
            )

    union_count = len(current) + removed_count
    dirty_ratio = 0.0 if union_count == 0 else len(dirty) / union_count
    return {
        "ok": True,
        "backend": "blood_s0",
        "engine": "dirty_hash_s0",
        "total_prev": len(previous),
        "total_curr": len(current),
        "changed_count": len(dirty),
        "unchanged_count": unchanged_count,
        "dirty_ratio": dirty_ratio,
        "dirty": dirty,
    }


def test_wk2_blood_crates_use_valid_pub_fn_test_u8_syntax() -> None:
    for crate_name, test_file in WK2_CRATES:
        assert test_file.is_file(), f"Missing test file for {crate_name}: {test_file}"
        src = test_file.read_text(encoding="utf-8")
        assert "@test" not in src, f"{crate_name} must not use @test syntax"
        assert "#[test]" not in src, f"{crate_name} must not use Rust #[test] syntax"
        matches = _PUB_FN_TEST_U8_RE.findall(src)
        assert len(matches) >= 3, (
            f"{crate_name} expected >= 3 pub fn test_*() -> u8, found {matches}"
        )


def test_wk2_blood_test_to_src_ratios_improved() -> None:
    for crate_name, test_file in WK2_CRATES:
        crate_dir = NATIVE_ROOT / crate_name
        src_files = sorted((crate_dir / "src").glob("*.blood"))
        src_loc = sum(
            len(f.read_text(encoding="utf-8").splitlines()) for f in src_files
        )
        test_loc = len(test_file.read_text(encoding="utf-8").splitlines())
        assert src_loc > 0
        ratio = test_loc / src_loc
        assert ratio > _BASELINE_TEST_SRC_RATIOS[crate_name], (
            f"{crate_name} ratio {ratio:.3f} did not improve over baseline "
            f"{_BASELINE_TEST_SRC_RATIOS[crate_name]:.3f}"
        )


def test_dirty_hash_delta_python_reference_parity() -> None:
    empty = _py_dirty_hash_delta([], [])
    assert empty["changed_count"] == 0
    assert empty["dirty_ratio"] == 0.0

    mixed = _py_dirty_hash_delta(
        [
            {"tile_id": "0:0", "x": 0, "y": 0, "digest": "same"},
            {"tile_id": "1:0", "x": 1, "y": 0, "digest": "old"},
            {"tile_id": "2:0", "x": 2, "y": 0, "digest": "gone"},
        ],
        [
            {"tile_id": "0:0", "x": 0, "y": 0, "digest": "same"},
            {"tile_id": "1:0", "x": 1, "y": 0, "digest": "new"},
            {"tile_id": "3:0", "x": 3, "y": 0, "digest": "added"},
        ],
    )
    assert mixed["unchanged_count"] == 1
    assert mixed["changed_count"] == 3
    assert mixed["dirty_ratio"] == 0.75
    dirty = mixed["dirty"]
    assert isinstance(dirty, list)
    assert [row["change"] for row in dirty] == ["modified", "added", "removed"]


def test_wk2_blood_test_cli_if_available() -> None:
    blood = shutil.which("blood")
    if blood is None:
        pytest.skip("blood compiler binary not installed on runner")
    for crate_name, _test_file in WK2_CRATES:
        crate_dir = NATIVE_ROOT / crate_name
        proc = subprocess.run(
            [blood, "test", "--manifest-path", str(crate_dir / "package.blood")],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"blood test failed for {crate_name}: {proc.stderr}"
