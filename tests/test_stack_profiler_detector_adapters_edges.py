"""Edge-case and fail-closed behavioral tests for stack_profiler detector & adapters."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.stack_profiler.adapters import (
    RepoSnapshot,
    StackDetection,
    _extract_pkg_dependencies,
    _parse_package_json,
    detect_registered_stacks,
    register_stack_adapter,
    unregister_stack_adapter,
)
from fractalpus.stack_profiler.detector import (
    _compute_hotspots,
    build_repo_snapshot,
    profile_repo,
)


class TestDetectorFailClosed:
    """Fail-closed validation for build_repo_snapshot, profile_repo, and hotspots."""

    def test_build_repo_snapshot_missing_root_raises(self, tmp_path: Path) -> None:
        missing = tmp_path / "does_not_exist"
        with pytest.raises(FileNotFoundError, match="does not exist"):
            build_repo_snapshot(missing)

    def test_build_repo_snapshot_file_root_raises(self, tmp_path: Path) -> None:
        not_a_dir = tmp_path / "file.txt"
        not_a_dir.write_text("hello", encoding="utf-8")
        with pytest.raises(NotADirectoryError, match="not a directory"):
            build_repo_snapshot(not_a_dir)

    def test_profile_repo_missing_root_raises(self, tmp_path: Path) -> None:
        missing = tmp_path / "missing_repo"
        with pytest.raises(FileNotFoundError):
            profile_repo(missing, emit_ledger=False)

    def test_compute_hotspots_non_positive_top_n_returns_empty(self, tmp_path: Path) -> None:
        big = tmp_path / "big.py"
        big.write_text("x = 1\n" * 400, encoding="utf-8")
        assert _compute_hotspots(tmp_path, [("big.py", big.stat().st_size)], top_n=0) == []
        assert _compute_hotspots(tmp_path, [("big.py", big.stat().st_size)], top_n=-3) == []

    def test_profile_repo_valid_empty_dir(self, tmp_path: Path) -> None:
        report = profile_repo(tmp_path, emit_ledger=False)
        assert report.total_files_scanned == 0
        assert report.stacks == []
        assert report.hotspots == []


class TestAdaptersFailClosed:
    """Fail-closed validation for RepoSnapshot, registry, and manifest parsing."""

    def test_read_manifest_rejects_traversal_null_and_non_positive_max_bytes(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "package.json").write_text('{"name": "ok"}', encoding="utf-8")
        snapshot = RepoSnapshot(
            repo_root=tmp_path,
            rel_files=("package.json",),
            top_dirs=(),
        )
        assert snapshot.read_manifest("../secret.txt") == ""
        assert snapshot.read_manifest("pkg\x00.json") == ""
        assert snapshot.read_manifest("package.json", max_bytes=0) == ""
        assert snapshot.read_manifest("package.json", max_bytes=-10) == ""
        assert snapshot.read_manifest("package.json") == '{"name": "ok"}'

    def test_parse_package_json_handles_corrupt_empty_and_non_dict(self, tmp_path: Path) -> None:
        (tmp_path / "corrupt.json").write_text("{not valid json", encoding="utf-8")
        (tmp_path / "empty.json").write_text("   \n\t  ", encoding="utf-8")
        (tmp_path / "list.json").write_text('["a", "b"]', encoding="utf-8")
        snapshot = RepoSnapshot(
            repo_root=tmp_path,
            rel_files=("corrupt.json", "empty.json", "list.json"),
            top_dirs=(),
        )
        assert _parse_package_json(snapshot, "corrupt.json") == {}
        assert _parse_package_json(snapshot, "empty.json") == {}
        assert _parse_package_json(snapshot, "list.json") == {}

    def test_extract_pkg_dependencies_handles_non_dict_values(self) -> None:
        assert _extract_pkg_dependencies({"dependencies": None, "devDependencies": ["a"]}) == {}
        assert _extract_pkg_dependencies({"dependencies": {"a": "1"}, "devDependencies": None}) == {
            "a": "1"
        }

    def test_register_stack_adapter_rejects_empty_stack_id(self) -> None:
        with pytest.raises(ValueError, match="non-empty"):
            register_stack_adapter("")
        with pytest.raises(ValueError, match="non-empty"):
            register_stack_adapter("   ")

    def test_detect_registered_stacks_rejects_non_snapshot(self) -> None:
        with pytest.raises(TypeError, match="Expected RepoSnapshot"):
            detect_registered_stacks("not_a_snapshot")  # type: ignore[arg-type]

    def test_detect_registered_stacks_ignores_non_detection_adapter_return(
        self, tmp_path: Path
    ) -> None:
        stack_id = "_test_invalid_return_adapter"

        @register_stack_adapter(stack_id, display_name="Invalid", priority=999)
        def _bad_adapter(_snapshot: RepoSnapshot) -> StackDetection | None:
            return "not-a-detection"  # type: ignore[return-value]

        try:
            snapshot = RepoSnapshot(repo_root=tmp_path, rel_files=(), top_dirs=())
            detections = detect_registered_stacks(snapshot, allow_blood_s0=False)
            assert all(d.stack_id != stack_id for d in detections)
        finally:
            unregister_stack_adapter(stack_id)
