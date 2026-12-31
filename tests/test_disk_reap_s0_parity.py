"""Behavioral parity tests for disk_reap_s0 native binary and Python fallback."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.heartbeat_cells import native_disk_reap_bridge as bridge


def _make_entry(
    path: str,
    name: str,
    *,
    is_dir: bool = True,
    is_reparse_or_symlink: bool = False,
    age_sec: float = 25_000.0,
    has_git_marker: bool = False,
    size_bytes: int = 1024,
) -> dict[str, Any]:
    return {
        "path": path,
        "name": name,
        "is_dir": is_dir,
        "is_reparse_or_symlink": is_reparse_or_symlink,
        "age_sec": age_sec,
        "has_git_marker": has_git_marker,
        "size_bytes": size_bytes,
    }


def _make_dir_with_file(parent: Path, name: str, payload: bytes, mtime: float) -> Path:
    directory = parent / name
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "artifact.bin"
    target.write_bytes(payload)
    os.utime(target, (mtime, mtime))
    os.utime(directory, (mtime, mtime))
    return directory


def test_python_fallback_classifies_all_categories(tmp_path: Path) -> None:
    root = tmp_path / "scan"
    prot_exact = root / "pytest-prot-exact"
    prot_parent = root / "pytest-prot-parent"
    prot_child_ancestor = root / "pytest-prot-child"
    prot_child = prot_child_ancestor / "nested"
    prot_case_slash = root / "pytest-prot-case"

    prot_case_variant = str(prot_case_slash).replace("\\", "/").upper()

    entries = [
        _make_entry(str(root / "pytest-stale-1"), "pytest-stale-1", size_bytes=111),
        _make_entry(str(root / "pytest-of-ci"), "pytest-of-ci", size_bytes=222),
        _make_entry(str(root / "blood-db-01"), "blood-db-01", size_bytes=333),
        _make_entry(str(root / "blood_db_02"), "blood_db_02", size_bytes=444),
        _make_entry(str(root / "board-tests-03"), "board-tests-03", size_bytes=555),
        _make_entry(str(root / "pytest-fresh"), "pytest-fresh", age_sec=120.0, size_bytes=99),
        _make_entry(str(root / "user-archive"), "user-archive", size_bytes=88),
        _make_entry(
            str(root / "pytest-symlink"),
            "pytest-symlink",
            is_reparse_or_symlink=True,
            size_bytes=77,
        ),
        _make_entry(str(root / "pytest-file"), "pytest-file", is_dir=False, size_bytes=66),
        _make_entry(
            str(root / "pytest-git"),
            "pytest-git",
            has_git_marker=True,
            size_bytes=55,
        ),
        _make_entry(str(prot_exact), prot_exact.name, size_bytes=44),
        _make_entry(str(prot_parent), prot_parent.name, size_bytes=33),
        _make_entry(str(prot_child_ancestor), prot_child_ancestor.name, size_bytes=22),
        _make_entry(str(prot_case_slash), prot_case_slash.name, size_bytes=11),
    ]

    result = bridge.classify_scratch_entries(
        entries,
        protected_paths=[prot_exact, root, prot_child, prot_case_variant],
        force_python=True,
    )

    assert result["ok"] is True
    assert result["backend"] == "python_fallback"
    assert result["used_native"] is False
    assert result["fallback_reason"] == "force_python"
    assert result["reclaimable_bytes"] == 0
    assert result["counts"]["stale_scratch"] == 0
    assert result["counts"]["fresh"] == 1
    assert result["counts"]["non_fractalpus"] == 1
    assert result["counts"]["symlink_or_junction"] == 1
    assert result["counts"]["not_dir"] == 1
    assert result["counts"]["protected_worktree"] == 10

    # Re-run without the broad parent protection to verify exact, child, and case/slash overlaps.
    narrow_result = bridge.classify_scratch_entries(
        entries,
        protected_paths=[prot_exact, prot_child, prot_case_variant],
        force_python=True,
    )
    by_name = {d["name"]: d for d in narrow_result["decisions"]}

    for stale_name in (
        "pytest-stale-1",
        "pytest-of-ci",
        "blood-db-01",
        "blood_db_02",
        "board-tests-03",
        "pytest-prot-parent",
    ):
        assert by_name[stale_name]["classification"] == "stale_scratch"
        assert by_name[stale_name]["reap"] is True

    case_variant_matches = os.path.normcase(str(prot_case_slash)) == os.path.normcase(prot_case_variant)
    expected_reclaimable = 111 + 222 + 333 + 444 + 555 + 33 + (0 if case_variant_matches else 11)
    assert narrow_result["reclaimable_bytes"] == expected_reclaimable
    assert narrow_result["counts"]["stale_scratch"] == (6 if case_variant_matches else 7)
    assert narrow_result["counts"]["protected_worktree"] == (4 if case_variant_matches else 3)
    assert by_name["pytest-git"]["classification"] == "protected_worktree"
    assert by_name["pytest-prot-exact"]["classification"] == "protected_worktree"
    assert by_name["pytest-prot-child"]["classification"] == "protected_worktree"
    if case_variant_matches:
        assert by_name["pytest-prot-case"]["classification"] == "protected_worktree"
    else:
        assert by_name["pytest-prot-case"]["classification"] == "stale_scratch"
    assert by_name["pytest-fresh"]["classification"] == "fresh"
    assert by_name["user-archive"]["classification"] == "non_fractalpus"
    assert by_name["pytest-symlink"]["classification"] == "symlink_or_junction"
    assert by_name["pytest-file"]["classification"] == "not_dir"

    # Also verify parent protection explicitly on a single child entry.
    parent_result = bridge.classify_scratch_entries(
        [_make_entry(str(prot_parent), prot_parent.name, size_bytes=33)],
        protected_paths=[root],
        force_python=True,
    )
    assert parent_result["reclaimable_bytes"] == 0
    assert parent_result["decisions"][0]["classification"] == "protected_worktree"
    assert parent_result["decisions"][0]["reap"] is False


def test_empty_path_and_name_entries_fail_closed() -> None:
    entries = [
        _make_entry("", "", size_bytes=2048),
        _make_entry("", " ", size_bytes=1024),
        _make_entry("   ", "", size_bytes=512),
    ]
    result = bridge.classify_scratch_entries(entries, force_python=True)

    assert result["ok"] is True
    assert result["reclaimable_bytes"] == 0
    assert result["counts"]["stale_scratch"] == 0
    assert all(d["reap"] is False for d in result["decisions"])


def test_negative_age_entries_fail_closed() -> None:
    entries = [
        _make_entry("scratch/pytest-neg-1", "pytest-neg-1", age_sec=-1.0, size_bytes=4096),
        _make_entry("scratch/pytest-neg-2", "pytest-neg-2", age_sec=-9999.5, size_bytes=8192),
    ]
    result = bridge.classify_scratch_entries(entries, force_python=True)

    assert result["ok"] is True
    assert result["reclaimable_bytes"] == 0
    assert result["counts"]["stale_scratch"] == 0
    assert result["counts"]["fresh"] == 2
    assert all(d["reap"] is False for d in result["decisions"])


def test_native_binary_parity_or_graceful_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_DISK_REAP_S0_DISABLE", raising=False)
    prot_dir = tmp_path / "protected" / "pytest-prot"
    entries = [
        _make_entry(str(tmp_path / "pytest-stale"), "pytest-stale", age_sec=25_000.0, size_bytes=4096),
        _make_entry(str(tmp_path / "pytest-fresh"), "pytest-fresh", age_sec=60.0, size_bytes=1024),
        _make_entry(str(tmp_path / "other-dir"), "other-dir", age_sec=50_000.0, size_bytes=2048),
        _make_entry(
            str(tmp_path / "pytest-link"),
            "pytest-link",
            is_reparse_or_symlink=True,
            age_sec=50_000.0,
            size_bytes=512,
        ),
        _make_entry(str(tmp_path / "pytest-file"), "pytest-file", is_dir=False, size_bytes=256),
        _make_entry(str(tmp_path / "pytest-git"), "pytest-git", has_git_marker=True, size_bytes=128),
        _make_entry(str(prot_dir), prot_dir.name, size_bytes=64),
        _make_entry("", "", size_bytes=32),
        _make_entry(str(tmp_path / "pytest-neg"), "pytest-neg", age_sec=-5.0, size_bytes=16),
    ]

    py_res = bridge.classify_scratch_entries(
        entries,
        protected_paths=[prot_dir],
        force_python=True,
    )

    native_bin = bridge.resolve_disk_reap_s0_binary()
    if native_bin is None:
        fallback_res = bridge.classify_scratch_entries(entries, protected_paths=[prot_dir])
        assert fallback_res["backend"] == "python_fallback"
        assert fallback_res["used_native"] is False
        assert fallback_res["fallback_reason"] == "native_binary_not_found"
        assert fallback_res["reclaimable_bytes"] == py_res["reclaimable_bytes"]
        assert fallback_res["counts"] == py_res["counts"]
        assert fallback_res["decisions"] == py_res["decisions"]
    else:
        native_res = bridge.classify_scratch_entries(
            entries,
            protected_paths=[prot_dir],
            binary_path=native_bin,
        )
        assert native_res["backend"] == "native_blood_s0"
        assert native_res["used_native"] is True
        assert native_res["fallback_reason"] is None
        assert native_res["reclaimable_bytes"] == py_res["reclaimable_bytes"]
        assert native_res["counts"] == py_res["counts"]
        assert native_res["decisions"] == py_res["decisions"]


def test_plan_scratch_reap_end_to_end(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    stale_mtime = now - (8.0 * 3600.0)
    fresh_mtime = now - (30.0 * 60.0)

    _make_dir_with_file(tmp_path, "pytest-stale-e2e", b"x" * 200, stale_mtime)
    _make_dir_with_file(tmp_path, "blood_db_e2e", b"y" * 300, stale_mtime)
    _make_dir_with_file(tmp_path, "pytest-fresh-e2e", b"f" * 50, fresh_mtime)
    _make_dir_with_file(tmp_path, "keep-me-dir", b"k" * 75, stale_mtime)

    git_dir = _make_dir_with_file(tmp_path, "pytest-git-e2e", b"g" * 100, stale_mtime)
    (git_dir / ".git").write_text("gitdir: ../repo/.git/worktrees/e2e\n", encoding="utf-8")

    reg_file = tmp_path / "pytest-regular.tmp"
    reg_file.write_bytes(b"r" * 40)
    os.utime(reg_file, (stale_mtime, stale_mtime))

    plan = bridge.plan_scratch_reap([tmp_path], now_ts=now, force_python=True)

    assert plan["ok"] is True
    assert plan["backend"] == "python_fallback"
    assert plan["used_native"] is False
    assert plan["fallback_reason"] == "force_python"
    assert plan["roots_scanned"] == [str(tmp_path)]
    assert plan["scan_errors"] == []
    assert plan["reclaimable_bytes"] == 500
    assert plan["counts"]["stale_scratch"] == 2
    assert plan["counts"]["fresh"] == 1
    assert plan["counts"]["non_fractalpus"] == 1
    assert plan["counts"]["protected_worktree"] == 1
    assert plan["counts"]["not_dir"] == 1
