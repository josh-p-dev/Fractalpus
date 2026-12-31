"""Behavioral regression tests for Issue #4505:
1. Clean ``hands prove-live --json`` stdout (swallowing benign client disconnects in DogfoodLoopbackServer).
2. Clean empty-dir ``fractalpus status`` (no ghost shift cards leaking from parent/temp dirs).
3. Ghost Hands binary preference (preferring ``ghost-hands``/``ghost-handsd`` over legacy ``cul_cli``/``culd``).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from fractalpus.ghost_hands.autonomic_bootstrap import _discover_cul_binaries
from fractalpus.ghost_hands.native_probe import resolve_cul_cli_binary
from fractalpus.status_reader import read_status


# ---------------------------------------------------------------------------
# 2. Empty non-git temp dir status never leaks parent/temp ghost shift cards
# ---------------------------------------------------------------------------

def test_status_empty_non_git_dir_ignores_parent_temp_shift_cards(tmp_path: Path) -> None:
    """Running status in an empty non-git dir must report 0 lanes even if a parent dir has .ops/shifts."""
    # Simulate stray unit-test fixtures in a parent temp directory (e.g. %TEMP%\.ops\shifts)
    stray_shifts = tmp_path / ".ops" / "shifts"
    stray_shifts.mkdir(parents=True)
    for cid in ("cid-done-1", "cid-wave6-l3-card", "conv-l1-guard-test"):
        (stray_shifts / f"{cid}.json").write_text(
            json.dumps(
                {
                    "conversation_id": cid,
                    "role": "l3_worker",
                    "level": "L3",
                    "status": "working",
                }
            ),
            encoding="utf-8",
        )

    stranger_dir = tmp_path / "brand_new_empty_dir"
    stranger_dir.mkdir()

    view = read_status(stranger_dir)
    assert view["lanes"] == []
    progress = view.get("progress") or {}
    assert progress.get("total", 0) == 0
    assert progress.get("working", 0) == 0
    assert progress.get("stale", 0) == 0


def test_status_standalone_git_repo_without_ops_ignores_parent_ops(tmp_path: Path) -> None:
    """A standalone git repo root with no .ops/ must not inherit a parent directory's .ops/."""
    stray_shifts = tmp_path / ".ops" / "shifts"
    stray_shifts.mkdir(parents=True)
    (stray_shifts / "cid-stray.json").write_text(
        json.dumps({"conversation_id": "cid-stray", "status": "working"}),
        encoding="utf-8",
    )

    repo_dir = tmp_path / "fresh_git_repo"
    (repo_dir / ".git").mkdir(parents=True)

    view = read_status(repo_dir)
    assert view["lanes"] == []


# ---------------------------------------------------------------------------
# 3. Ghost Hands binary resolution prefers ghost-hands / ghost-handsd over cul_cli / culd
# ---------------------------------------------------------------------------

def _is_windows() -> bool:
    return sys.platform == "win32" or os.name == "nt"


def _bin_name(base: str) -> str:
    return f"{base}.exe" if _is_windows() else base


def _user_bin_dir(fake_home: Path, fake_local_app: Path) -> Path:
    if _is_windows():
        return fake_local_app / "fractalpus" / "bin"
    return fake_home / ".local" / "share" / "fractalpus" / "bin"


def _write_fake_bin(directory: Path, base: str, payload: bytes) -> Path:
    path = directory / _bin_name(base)
    path.write_bytes(payload)
    if not _is_windows():
        path.chmod(0o755)
    return path


def test_discover_cul_binaries_prefers_modern_over_legacy_across_dirs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Modern ghost-hands/ghost-handsd in repo target/release must beat legacy cul_cli/culd in user bin dir."""
    monkeypatch.delenv("FRACTALPUS_GHOST_HANDS_BIN", raising=False)
    monkeypatch.delenv("FRACTALPUS_CUL_BIN", raising=False)

    # Put legacy cul_cli + culd in the higher-priority platform user bin dir
    fake_local_app = tmp_path / "localappdata"
    local_bin = _user_bin_dir(tmp_path, fake_local_app)
    local_bin.mkdir(parents=True)
    _write_fake_bin(local_bin, "cul_cli", b"legacy")
    _write_fake_bin(local_bin, "culd", b"legacy")
    monkeypatch.setenv("LOCALAPPDATA", str(fake_local_app))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "")

    # Put modern ghost-hands + ghost-handsd in repo target/release
    repo_root = tmp_path / "repo"
    rel_dir = repo_root / "target" / "release"
    rel_dir.mkdir(parents=True)
    modern_cli = _write_fake_bin(rel_dir, "ghost-hands", b"modern")
    modern_daemon = _write_fake_bin(rel_dir, "ghost-handsd", b"modern")

    cli_path, daemon_path = _discover_cul_binaries(repo_root)
    assert cli_path is not None and Path(cli_path) == modern_cli
    assert daemon_path is not None and Path(daemon_path) == modern_daemon

    resolved_native = resolve_cul_cli_binary(repo_root=repo_root)
    assert resolved_native is not None and resolved_native == modern_cli


def test_discover_cul_binaries_falls_back_to_legacy_when_modern_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When no ghost-hands/ghost-handsd exists, deprecated legacy cul_cli/culd still resolves as fallback."""
    monkeypatch.delenv("FRACTALPUS_GHOST_HANDS_BIN", raising=False)
    monkeypatch.delenv("FRACTALPUS_CUL_BIN", raising=False)

    fake_local_app = tmp_path / "localappdata"
    local_bin = _user_bin_dir(tmp_path, fake_local_app)
    local_bin.mkdir(parents=True)
    legacy_cli = _write_fake_bin(local_bin, "cul_cli", b"legacy")
    legacy_daemon = _write_fake_bin(local_bin, "culd", b"legacy")
    monkeypatch.setenv("LOCALAPPDATA", str(fake_local_app))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "")

    repo_root = tmp_path / "empty_repo"
    repo_root.mkdir()

    cli_path, daemon_path = _discover_cul_binaries(repo_root)
    assert cli_path is not None and Path(cli_path) == legacy_cli
    assert daemon_path is not None and Path(daemon_path) == legacy_daemon
