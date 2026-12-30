"""Tests ensuring canary-created ``staged/.ops`` is excluded from live plugin swaps.

Prevents Windows ``PermissionError: [WinError 5] Access is denied`` when live
hook processes hold ``live_plugin/.ops/intel_cache/intel_cache.sqlite`` open
during ``run_local_self_upgrade`` / ``activate_staged_plugin``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fractalpus import local_self_upgrade as lsu
from fractalpus.plugin_recovery import activate_staged_plugin


def _make_plugin_tree(root: Path, *, marker: str) -> None:
    (root / "fractalpus").mkdir(parents=True, exist_ok=True)
    (root / "fractalpus" / "__init__.py").write_text(f'__version__ = "{marker}"\n', encoding="utf-8")
    (root / "plugin.json").write_text(f'{{"name": "fractalpus", "version": "{marker}"}}\n', encoding="utf-8")


def test_sync_tree_in_place_skips_staged_ops_and_preserves_live_ops(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In-place Windows overlay never copies ``staged/.ops`` and never touches ``live/.ops``."""
    staged = tmp_path / "staged"
    live = tmp_path / "live"
    _make_plugin_tree(staged, marker="5.13.0")
    _make_plugin_tree(live, marker="5.12.0")
    (live / "stale_file.txt").write_text("remove me", encoding="utf-8")

    # Canary-created runtime state in staged/.ops
    staged_db = staged / ".ops" / "intel_cache" / "intel_cache.sqlite"
    staged_db.parent.mkdir(parents=True, exist_ok=True)
    staged_db.write_bytes(b"canary-sqlite-bytes")

    # Live runtime state in live/.ops (simulate locked file that raises WinError 5 on write/unlink)
    live_db = live / ".ops" / "intel_cache" / "intel_cache.sqlite"
    live_db.parent.mkdir(parents=True, exist_ok=True)
    live_db.write_bytes(b"live-sqlite-bytes")

    orig_atomic_copy = lsu._atomic_copy_file

    def _guard_atomic_copy(src: Path, dest: Path, *, make_executable: bool = False) -> None:
        if ".ops" in dest.parts:
            raise PermissionError(5, "Access is denied", str(dest))
        orig_atomic_copy(src, dest, make_executable=make_executable)

    monkeypatch.setattr(lsu, "_atomic_copy_file", _guard_atomic_copy)

    lsu._sync_tree_in_place(staged, live)

    # Normal plugin files updated and stale files pruned
    assert "5.13.0" in (live / "plugin.json").read_text(encoding="utf-8")
    assert not (live / "stale_file.txt").exists()
    # Live .ops SQLite file completely untouched
    assert live_db.is_file()
    assert live_db.read_bytes() == b"live-sqlite-bytes"


def test_activate_staged_in_place_fallback_preserves_live_ops(tmp_path: Path) -> None:
    """Windows WinError 32/5 fallback succeeds with staged/.ops and live/.ops both present."""
    plugins_dir = tmp_path / "plugins"
    live = plugins_dir / "fractalpus"
    staged = tmp_path / ".fractalpus-plugin-state" / "staging-test"
    _make_plugin_tree(live, marker="5.12.0")
    _make_plugin_tree(staged, marker="5.13.0")

    staged_db = staged / ".ops" / "intel_cache" / "intel_cache.sqlite"
    staged_db.parent.mkdir(parents=True, exist_ok=True)
    staged_db.write_bytes(b"canary-sqlite-bytes")

    live_db = live / ".ops" / "intel_cache" / "intel_cache.sqlite"
    live_db.parent.mkdir(parents=True, exist_ok=True)
    live_db.write_bytes(b"live-sqlite-bytes")

    lsu._activate_staged_in_place_fallback(staged, live, verify=lambda _p: True)

    assert "5.13.0" in (live / "plugin.json").read_text(encoding="utf-8")
    assert live_db.is_file()
    assert live_db.read_bytes() == b"live-sqlite-bytes"


def test_activate_staged_plugin_strips_staged_ops(tmp_path: Path) -> None:
    """``activate_staged_plugin`` strips canary-created ``staged/.ops`` before promoting."""
    plugins_dir = tmp_path / "plugins"
    live = plugins_dir / "fractalpus"
    staged = tmp_path / ".fractalpus-plugin-state" / "staging-atomic"
    _make_plugin_tree(live, marker="5.12.0")
    _make_plugin_tree(staged, marker="5.13.0")

    staged_db = staged / ".ops" / "intel_cache" / "intel_cache.sqlite"
    staged_db.parent.mkdir(parents=True, exist_ok=True)
    staged_db.write_bytes(b"canary-sqlite-bytes")

    activate_staged_plugin(staged, live, verify=lambda _p: True)

    assert "5.13.0" in (live / "plugin.json").read_text(encoding="utf-8")
    assert not (live / ".ops").exists()


def test_run_local_self_upgrade_removes_staged_ops_before_activate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``run_local_self_upgrade`` removes ``staged/.ops`` after preflight canary and before swap."""
    repo_root = tmp_path / "repo"
    _make_plugin_tree(repo_root, marker="5.13.0")
    plugins_dir = tmp_path / "plugins"
    live = plugins_dir / "fractalpus"
    _make_plugin_tree(live, marker="5.12.0")
    live_db = live / ".ops" / "intel_cache" / "intel_cache.sqlite"
    live_db.parent.mkdir(parents=True, exist_ok=True)
    live_db.write_bytes(b"live-sqlite-bytes")

    monkeypatch.setattr(
        lsu,
        "verify_local_main",
        lambda _root, require_main=True: {
            "repo_root": str(repo_root),
            "branch": "main",
            "merge_commit_sha": "a" * 40,
            "short_sha": "aaaaaaaa",
            "version": "5.13.0",
            "dirty": False,
        },
    )
    monkeypatch.setattr(lsu, "discover_local_python_interpreters", lambda **_kw: ["python"])
    monkeypatch.setattr(lsu, "evict_shadow_plugin_dirs", lambda _p: [])
    monkeypatch.setattr(
        lsu,
        "recycle_stale_mcp_processes",
        lambda *_a, **_kw: {"inspected_count": 0, "recycled_pids": [], "kept_pids": [], "errors": []},
    )

    def _fake_copy_plugin_tree(
        _repo: Path,
        staged_dir: Path,
        **_kw: Any,
    ) -> None:
        _make_plugin_tree(staged_dir, marker="5.13.0")

    monkeypatch.setattr(lsu, "_copy_plugin_tree", _fake_copy_plugin_tree)

    def _fake_verify_slot(slot: Path, *_a: Any, **_kw: Any) -> dict[str, Any]:
        # Simulate canary hook creating staged/.ops/intel_cache/intel_cache.sqlite
        if "staging" in slot.name:
            canary_db = slot / ".ops" / "intel_cache" / "intel_cache.sqlite"
            canary_db.parent.mkdir(parents=True, exist_ok=True)
            canary_db.write_bytes(b"canary-sqlite-bytes")
        return {
            "ok": True,
            "violations": [],
            "canary_5of5_ok": True,
            "native_deny_parity_ok": True,
        }

    monkeypatch.setattr(lsu, "_verify_plugin_slot", _fake_verify_slot)

    seen_staged_ops_at_activate: list[bool] = []

    def _fake_activate(staged: Path, live_path: Path, verify: Any) -> None:
        seen_staged_ops_at_activate.append((staged / ".ops").exists())
        # Simulate Windows dir-lock error so in-place fallback also runs end-to-end
        raise PermissionError(5, "Access is denied", str(live_path))

    monkeypatch.setattr(lsu, "activate_staged_plugin", _fake_activate)

    receipt = lsu.run_local_self_upgrade(
        repo_root=repo_root,
        plugins_dir=plugins_dir,
        skip_native=True,
        skip_wheel=True,
        require_main=False,
    )

    assert receipt["ok"] is True, f"upgrade failed: {receipt}"
    assert receipt["swap_strategy"] == "in_place_winerror32_fallback"
    assert seen_staged_ops_at_activate == [False]
    assert live_db.is_file()
    assert live_db.read_bytes() == b"live-sqlite-bytes"
