"""Unit tests for glob overlap detection (Issue #745, Epic #317).

Covers:
1. Allowed disjoint wildcard and literal patterns.
2. Blocked overlapping patterns (exact, case-insensitive, catch-all, recursive,
   substring/same anchor tokens, `**` vs single-dir wildcard).
3. Optional `repo_root` concrete-file intersection (using `tmp_path`).
4. `find_owned_glob_overlaps` and `assert_no_owned_glob_overlaps`.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import org_bus  # noqa: E402


@pytest.mark.parametrize(
    ("pat_a", "pat_b"),
    [
        ("tests/*topology_guard*.py", "tests/*upgrade*.py"),
        ("tests/*alpha*.py", "tests/*beta*.py"),
        ("tests/test_alpha*.py", "tests/test_beta*.py"),
        ("scripts/org_bus.py", "scripts/ci_local.py"),
        ("scripts/*.py", "tests/*.py"),
    ],
)
def test_globs_may_overlap_allows_disjoint_patterns(pat_a: str, pat_b: str) -> None:
    assert org_bus.globs_may_overlap(pat_a, pat_b) is False


@pytest.mark.parametrize(
    ("pat_a", "pat_b"),
    [
        ("tests/foo.py", "tests/foo.py"),
        ("Tests/Foo.py", "tests/foo.py"),
        ("tests/*.py", "tests/*upgrade*.py"),
        ("tests/*.py", "tests/foo.py"),
        ("scripts/**", "scripts/org_bus.py"),
        ("tests/*guard*.py", "tests/*guard_v2*.py"),
        ("tests/*upgrade*.py", "tests/*upgrade_cli*.py"),
        ("tests/**/*.py", "tests/*upgrade*.py"),
    ],
)
def test_globs_may_overlap_blocks_overlapping_patterns(pat_a: str, pat_b: str) -> None:
    assert org_bus.globs_may_overlap(pat_a, pat_b) is True


def test_globs_may_overlap_repo_root_disjoint_files(tmp_path: Path) -> None:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_guard.py").write_text("# guard\n", encoding="utf-8")
    (tests_dir / "test_guard_v2.py").write_text("# guard_v2\n", encoding="utf-8")

    # Heuristic alone would treat these as overlapping, or check concrete sets:
    # use distinct files matching distinct patterns.
    assert (
        org_bus.globs_may_overlap(
            "tests/*guard_v2*.py",
            "tests/test_guard.py",
            repo_root=tmp_path,
        )
        is False
    )


def test_globs_may_overlap_repo_root_shared_file(tmp_path: Path) -> None:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_guard_v2.py").write_text("# shared\n", encoding="utf-8")

    assert (
        org_bus.globs_may_overlap(
            "tests/*guard*.py",
            "tests/*v2*.py",
            repo_root=tmp_path,
        )
        is True
    )


def test_globs_may_overlap_repo_root_falls_back_when_no_matches(tmp_path: Path) -> None:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_other.py").write_text("# other\n", encoding="utf-8")

    # Neither pattern matches existing files -> falls back to anchor heuristic.
    assert (
        org_bus.globs_may_overlap(
            "tests/*alpha*.py",
            "tests/*beta*.py",
            repo_root=tmp_path,
        )
        is False
    )
    assert (
        org_bus.globs_may_overlap(
            "tests/*guard*.py",
            "tests/*guard_v2*.py",
            repo_root=tmp_path,
        )
        is True
    )


def test_find_and_assert_owned_glob_overlaps_disjoint() -> None:
    entries = [
        {"slot": "w31a", "status": "active", "owned_globs": ["tests/*topology_guard*.py"]},
        {"slot": "w31b", "status": "active", "owned_globs": ["tests/*upgrade*.py"]},
    ]
    assert org_bus.find_owned_glob_overlaps(entries) == []
    org_bus.assert_no_owned_glob_overlaps(entries)


def test_find_and_assert_owned_glob_overlaps_conflict() -> None:
    entries = [
        {"slot": "w31a", "status": "active", "owned_globs": ["tests/*.py"]},
        {"slot": "w31b", "status": "active", "owned_globs": ["tests/*upgrade*.py"]},
    ]
    overlaps = org_bus.find_owned_glob_overlaps(entries)
    assert len(overlaps) == 1
    assert overlaps[0]["slot_a"] == "w31a"
    assert overlaps[0]["slot_b"] == "w31b"
    with pytest.raises(ValueError, match="overlapping owned_globs"):
        org_bus.assert_no_owned_glob_overlaps(entries)
