"""Tests for 4-way native binary parity, manifest writer, Python skew, and bin pruning."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.upgrade_cells.bin_pruner import prune_old_bin_dirs
from fractalpus.upgrade_cells.native_bin_parity import (
    detect_python_wheel_skew,
    sha256_file,
    verify_native_binary_parity,
    write_unified_manifest,
)


def _create_bin_dir(root: Path, name: str, payload: bytes) -> Path:
    target = root / name
    target.mkdir(parents=True, exist_ok=True)
    bin_path = target / "fractalpus-native.exe"
    bin_path.write_bytes(payload)
    return bin_path


def test_write_unified_manifest_emits_real_metadata(tmp_path: Path) -> None:
    payload = b"native-binary-payload-v5.21.55"
    bin_path = _create_bin_dir(tmp_path, "bin_a", payload)
    manifest_path = tmp_path / "fractalpus-native-unified-manifest.json"

    result = write_unified_manifest(
        manifest_path,
        binary_path=bin_path,
        version="5.21.55",
    )

    on_disk = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert on_disk["version"] == "5.21.55"
    assert on_disk["version"] != "0.0.0"
    assert on_disk["size_bytes"] == len(payload)
    assert on_disk["size_bytes"] > 0
    assert on_disk["sha256"] == sha256_file(bin_path)
    assert result["sha256"] == on_disk["sha256"]


def test_write_unified_manifest_rejects_placeholder_version_and_empty_binary(
    tmp_path: Path,
) -> None:
    bin_path = _create_bin_dir(tmp_path, "bin_a", b"abc")
    manifest_path = tmp_path / "manifest.json"

    with pytest.raises(ValueError, match="placeholder"):
        write_unified_manifest(manifest_path, binary_path=bin_path, version="0.0.0")

    empty_bin = _create_bin_dir(tmp_path, "bin_empty", b"")
    with pytest.raises(ValueError, match="zero-byte"):
        write_unified_manifest(manifest_path, binary_path=empty_bin, version="5.21.55")


def test_verify_four_way_parity_passes_when_all_match(tmp_path: Path) -> None:
    payload = b"identical-native-binary"
    dirs = [_create_bin_dir(tmp_path, f"dir_{i}", payload) for i in range(4)]

    result = verify_native_binary_parity(dirs)

    assert result.in_parity is True
    assert result.mismatched_dirs == ()
    assert result.missing_dirs == ()
    assert result.expected_sha256 == sha256_file(dirs[0])


def test_verify_four_way_parity_detects_single_mismatched_dir(tmp_path: Path) -> None:
    payload = b"identical-native-binary"
    dirs = [_create_bin_dir(tmp_path, f"dir_{i}", payload) for i in range(3)]
    mutated = _create_bin_dir(tmp_path, "dir_mutated", b"corrupted-or-stale-binary")
    dirs.append(mutated)

    result = verify_native_binary_parity(dirs)

    assert result.in_parity is False
    assert str(mutated.parent) in result.mismatched_dirs
    assert result.missing_dirs == ()


def test_detect_python_wheel_skew_flags_lagging_interpreter() -> None:
    result = detect_python_wheel_skew(
        {
            "Python311": "5.21.55",
            "Python313": "5.21.48",
        }
    )

    assert result.skew_detected is True
    assert result.reference_interpreter == "Python311"
    assert result.reference_version == "5.21.55"
    assert result.lagging_interpreters == ("Python313",)


def test_detect_python_wheel_skew_passes_when_converged() -> None:
    result = detect_python_wheel_skew(
        {
            "Python311": "5.21.55",
            "Python313": "5.21.55",
        }
    )

    assert result.skew_detected is False
    assert result.lagging_interpreters == ()


def test_prune_old_bin_dirs_keeps_current_plus_one_rollback(tmp_path: Path) -> None:
    bin_root = tmp_path / "bin"
    _create_bin_dir(bin_root, "5.21.41", b"a" * 1024)
    _create_bin_dir(bin_root, "5.21.45", b"b" * 2048)
    _create_bin_dir(bin_root, "5.21.51", b"c" * 512)
    _create_bin_dir(bin_root, "5.21.55", b"d" * 512)

    result = prune_old_bin_dirs(bin_root, current_version="5.21.55", rollback_count=1)

    assert set(result.kept_versions) == {"5.21.55", "5.21.51"}
    assert set(result.pruned_versions) == {"5.21.45", "5.21.41"}
    assert result.reclaimed_bytes == 3072
    assert (bin_root / "5.21.55").is_dir()
    assert (bin_root / "5.21.51").is_dir()
    assert not (bin_root / "5.21.45").exists()
    assert not (bin_root / "5.21.41").exists()


def test_prune_old_bin_dirs_never_deletes_locked_executable(tmp_path: Path) -> None:
    bin_root = tmp_path / "bin"
    old_locked = _create_bin_dir(bin_root, "5.21.41", b"x" * 1000)
    _create_bin_dir(bin_root, "5.21.51", b"y" * 500)
    _create_bin_dir(bin_root, "5.21.55", b"z" * 500)

    result = prune_old_bin_dirs(
        bin_root,
        current_version="5.21.55",
        rollback_count=1,
        locked_paths=[old_locked],
    )

    assert "5.21.41" in result.skipped_locked
    assert "5.21.41" in result.kept_versions
    assert result.pruned_versions == ()
    assert result.reclaimed_bytes == 0
    assert old_locked.is_file()


def test_live_entrypoint_exports_parity_and_pruner(tmp_path: Path) -> None:
    import fractalpus.commands  # noqa: F401
    from fractalpus.upgrade_cells import (
        prune_old_bin_dirs as exported_pruner,
    )
    from fractalpus.upgrade_cells import (
        verify_native_binary_parity as exported_parity,
    )

    bin_root = tmp_path / "bin"
    b1 = _create_bin_dir(bin_root, "5.21.55", b"same")
    b2 = _create_bin_dir(bin_root, "5.21.54", b"same")
    assert exported_parity([b1, b2]).in_parity is True
    _create_bin_dir(bin_root, "5.21.40", b"old")
    pruned = exported_pruner(bin_root, current_version="5.21.55", rollback_count=1)
    assert pruned.pruned_versions == ("5.21.40",)
