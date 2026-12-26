"""Ownership boundaries as observed in the public partition manifest."""

import os
from pathlib import Path

import pytest

from fractalpus.architect import compile_parallel_wave
from fractalpus.architect.ast_conflict_cones import build_symbol_graph
from fractalpus.architect.contention_radar import scan_contention
from fractalpus.architect.wave_partitioner import partition_epic_wave


def test_partition_keeps_only_repo_relative_targets(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "main.py").write_text("x = 1\n", encoding="utf-8")
    sibling = tmp_path / "outside.py"
    sibling.write_text("x = 2\n", encoding="utf-8")
    report = partition_epic_wave(
        repo,
        target_files=[
            r".\src\main.py",
            str(sibling),
            "../outside.py",
            r"C:\outside.py",
            "C:outside.py",
            "./d:/outside.py",
            r"\\server\share\outside.py",
        ],
    )
    (lane,) = report["conversations"]
    assert lane["files"] == ["src/main.py"]
    assert lane["owned_globs"] == ["src/**"]
    assert "C:/**" not in str(report)


@pytest.mark.parametrize("targets", [None, ["link/outside.py"]])
def test_partition_excludes_link_outside_root(
    tmp_path: Path, targets: list[str] | None
) -> None:
    repo, sibling = tmp_path / "repo", tmp_path / "sibling"
    repo.mkdir()
    sibling.mkdir()
    (sibling / "outside.py").write_text("x = 2\n", encoding="utf-8")
    link = repo / "link"
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(sibling), str(link))
    else:
        link.symlink_to(sibling, target_is_directory=True)
    assert (link / "outside.py").samefile(sibling / "outside.py")
    report = partition_epic_wave(repo, target_files=targets)
    assert report["file_count"] == 0
    assert report["conversations"] == []
    wave = compile_parallel_wave(repo, target_files=targets, emit_ledger=False)
    assert wave["file_count"] == 0
    assert wave["bus_launch_manifest"]["conversations"] == []
    assert wave["board_apply_plan"]["epics"] == []
    (repo / "safe.py").write_text("x = 1\n", encoding="utf-8")
    assert set(build_symbol_graph(repo)["files"]) == {"safe.py"}
    assert scan_contention(repo)["files_scanned"] == 1


def test_partition_rejects_brace_targets_before_ownership(tmp_path: Path) -> None:
    targets = ["docs/{archive,live}/a.py", "docs/archive/b.py"]
    for path in targets:
        (tmp_path / path).parent.mkdir(parents=True)
        (tmp_path / path).write_text("x = 1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Brace"):
        partition_epic_wave(tmp_path, target_files=targets, granularity="micro")
    with pytest.raises(ValueError, match="Brace"):
        compile_parallel_wave(tmp_path, target_files=targets, emit_ledger=False)
