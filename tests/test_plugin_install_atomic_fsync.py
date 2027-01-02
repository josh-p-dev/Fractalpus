"""Behavioral tests for crash-resilient atomic plugin install/refresh (#2204)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands.cli_cells._install_helpers import (
    _atomic_copy_file_durable,
    _atomic_write_bytes_durable,
    _install_plugin_target,
)


def _create_plugin_tree(root: Path, *, version: str = "1.0.0", extra_body: str = "v1") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": version}),
        encoding="utf-8",
    )
    (root / "hooks").mkdir(exist_ok=True)
    (root / "hooks" / "hooks.json").write_text(
        json.dumps({"hooks": [extra_body]}),
        encoding="utf-8",
    )
    (root / "rules").mkdir(exist_ok=True)
    (root / "rules" / "AGENTS.md").write_text(f"# Rules {extra_body}\n", encoding="utf-8")
    (root / "skills" / "demo").mkdir(parents=True, exist_ok=True)
    (root / "skills" / "demo" / "SKILL.md").write_text(f"skill {extra_body}\n", encoding="utf-8")
    return root


def _find_tmp_residue(root: Path) -> list[Path]:
    return [
        p
        for p in root.rglob("*")
        if p.name.endswith(".tmp") or ".staging-" in p.name or ".backup-" in p.name
    ]


def test_install_plugin_target_uses_real_fsync_and_replace_with_zero_tmp_residue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Copy install stages without per-file os.fsync storms, swaps atomically, and leaves no .tmp residue."""
    src = _create_plugin_tree(tmp_path / "src_plugin", version="2.0.0", extra_body="v2")
    dst_parent = tmp_path / "plugins"
    dst = dst_parent / "fractalpus"

    real_fsync = os.fsync
    real_replace = os.replace
    fsync_calls: list[int] = []
    replace_calls: list[tuple[str, str]] = []

    def spy_fsync(fd: int) -> None:
        fsync_calls.append(fd)
        real_fsync(fd)

    def spy_replace(src_p: Any, dst_p: Any) -> None:
        replace_calls.append((os.fspath(src_p), os.fspath(dst_p)))
        real_replace(src_p, dst_p)

    monkeypatch.setattr(os, "fsync", spy_fsync)
    monkeypatch.setattr(os, "replace", spy_replace)

    ok, actual_mode, msg = _install_plugin_target(src, dst, mode="copy", force=True)

    assert ok is True, msg
    assert actual_mode == "copy"
    # Bulk staging uses fast copy2 (no per-file temp + fsync + replace storm on NTFS);
    # crash safety comes from validating the sibling staging dir and atomically swapping it into dst.
    assert len(fsync_calls) < 4
    tmp_to_file_replaces = [pair for pair in replace_calls if pair[0].endswith(".tmp")]
    assert len(tmp_to_file_replaces) == 0
    assert any(Path(pair[1]) == dst for pair in replace_calls)
    assert json.loads((dst / "plugin.json").read_text(encoding="utf-8"))["version"] == "2.0.0"
    assert (dst / "rules" / "AGENTS.md").read_text(encoding="utf-8") == "# Rules v2\n"
    assert (dst / "skills" / "demo" / "SKILL.md").read_text(encoding="utf-8") == "skill v2\n"
    assert _find_tmp_residue(dst_parent) == []


def test_install_plugin_target_win_sharing_fallback_still_uses_atomic_fsync_copy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When rename hits a Windows sharing lock, the in-place fallback still uses atomic fsync+replace."""
    src_v1 = _create_plugin_tree(tmp_path / "src_v1", version="1.0.0", extra_body="v1")
    src_v2 = _create_plugin_tree(tmp_path / "src_v2", version="2.1.0", extra_body="v2-locked")
    dst_parent = tmp_path / "plugins"
    dst = dst_parent / "fractalpus"

    ok1, _, msg1 = _install_plugin_target(src_v1, dst, mode="copy", force=True)
    assert ok1 is True, msg1

    real_fsync = os.fsync
    real_replace = os.replace
    real_rename = os.rename
    fsync_count = 0
    tmp_replaces: list[str] = []

    def spy_fsync(fd: int) -> None:
        nonlocal fsync_count
        fsync_count += 1
        real_fsync(fd)

    def spy_replace(src_p: Any, dst_p: Any) -> None:
        if os.fspath(src_p).endswith(".tmp"):
            tmp_replaces.append(os.fspath(dst_p))
        real_replace(src_p, dst_p)

    def locked_rename(old: Any, new: Any) -> None:
        if Path(old) == dst:
            err = PermissionError(13, "The process cannot access the file because it is being used")
            err.winerror = 32  # type: ignore[attr-defined]
            raise err
        real_rename(old, new)

    monkeypatch.setattr(os, "fsync", spy_fsync)
    monkeypatch.setattr(os, "replace", spy_replace)
    monkeypatch.setattr(os, "rename", locked_rename)

    ok2, actual_mode, msg2 = _install_plugin_target(src_v2, dst, mode="copy", force=True)

    assert ok2 is True, msg2
    assert actual_mode == "copy"
    assert "in-place fallback" in msg2
    # Bulk staging uses fast copy2; the 4 live in-place fallback writes into dst still use atomic fsync+replace.
    assert fsync_count >= 4
    assert len(tmp_replaces) == 4
    assert json.loads((dst / "plugin.json").read_text(encoding="utf-8"))["version"] == "2.1.0"
    assert (dst / "rules" / "AGENTS.md").read_text(encoding="utf-8") == "# Rules v2-locked\n"
    assert _find_tmp_residue(dst_parent) == []


def test_atomic_copy_and_write_midflight_failure_preserves_existing_dst_and_cleans_tmp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If os.fsync fails mid-flight, existing destination stays intact and no .tmp file remains."""
    src_file = tmp_path / "new.json"
    src_file.write_text('{"version": "new"}', encoding="utf-8")
    dst_file = tmp_path / "plugin.json"
    dst_file.write_text('{"version": "known-good"}', encoding="utf-8")

    def failing_fsync(fd: int) -> None:
        raise OSError("simulated disk flush failure")

    monkeypatch.setattr(os, "fsync", failing_fsync)

    with pytest.raises(OSError, match="simulated disk flush failure"):
        _atomic_copy_file_durable(src_file, dst_file)

    assert dst_file.read_text(encoding="utf-8") == '{"version": "known-good"}'
    assert _find_tmp_residue(tmp_path) == []

    with pytest.raises(OSError, match="simulated disk flush failure"):
        _atomic_write_bytes_durable(dst_file, b'{"version": "partial"}')

    assert dst_file.read_text(encoding="utf-8") == '{"version": "known-good"}'
    assert _find_tmp_residue(tmp_path) == []


@pytest.mark.parametrize(
    "corrupt_payload",
    [
        b"\x00" * 64,
        b'{"name": "fractalpus"\x00}',
        b"",
        b"{not valid json",
    ],
    ids=["all-nul", "embedded-nul", "empty", "invalid-json"],
)
def test_install_plugin_target_rejects_corrupt_or_nul_manifest_without_clobbering_valid_install(
    tmp_path: Path,
    corrupt_payload: bytes,
) -> None:
    """Corrupt or NUL-filled plugin.json fails closed and leaves existing valid install intact."""
    good_src = _create_plugin_tree(tmp_path / "good_src", version="1.0.0", extra_body="good")
    dst_parent = tmp_path / "plugins"
    dst = dst_parent / "fractalpus"

    ok1, _, msg1 = _install_plugin_target(good_src, dst, mode="copy", force=True)
    assert ok1 is True, msg1

    bad_src = _create_plugin_tree(tmp_path / "bad_src", version="9.9.9", extra_body="bad")
    (bad_src / "plugin.json").write_bytes(corrupt_payload)

    ok2, actual_mode, msg2 = _install_plugin_target(bad_src, dst, mode="copy", force=True)

    assert ok2 is False
    assert actual_mode == "error"
    assert "plugin.json" in msg2
    # Existing valid install must remain completely untouched.
    assert json.loads((dst / "plugin.json").read_text(encoding="utf-8"))["version"] == "1.0.0"
    assert (dst / "rules" / "AGENTS.md").read_text(encoding="utf-8") == "# Rules good\n"
    assert _find_tmp_residue(dst_parent) == []
