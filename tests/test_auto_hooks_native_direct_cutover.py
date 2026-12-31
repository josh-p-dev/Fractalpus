"""Tests for automatic native_direct hooks.json cutover on install & upgrade (#7228)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from fractalpus.commands.upgrade_cmd import _stamp_installed_plugin_hooks_json
from fractalpus.local_self_upgrade import _copy_plugin_tree
from fractalpus.native_cutover.hooks_rewriter import (
    detect_hooks_mode,
    maybe_auto_cutover_hooks_json,
)


def _sample_hooks_manifest() -> dict[str, object]:
    return {
        "fractalpus-session-mission": {
            "enabled": True,
            "SessionStart": [
                {
                    "type": "command",
                    "command": "python ./hooks/session_start.py || python3 ./hooks/session_start.py",
                    "timeout": 5,
                }
            ],
        },
        "fractalpus-pre-invocation": {
            "enabled": True,
            "PreInvocation": [
                {
                    "type": "command",
                    "command": "python -B ./hooks/pre_invocation_dispatcher.py",
                    "timeout": 5,
                }
            ],
        },
    }


def _write_hooks(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_sample_hooks_manifest(), indent=2), encoding="utf-8")
    return path


def _make_fake_native_exe(bin_dir: Path, name: str = "fractalpus-nativew.exe") -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / name
    exe.write_bytes(b"fake-binary")
    return exe


def test_auto_cutover_matches_versioned_bin_dir_when_probe_is_crate_abi(
    tmp_path: Path, monkeypatch
) -> None:
    hooks_json = _write_hooks(tmp_path / "plugin" / "hooks.json")
    exe = _make_fake_native_exe(tmp_path / "bin" / "5.21.36")

    monkeypatch.setattr(
        "fractalpus.native_cutover.hooks_rewriter._probe_native_version",
        lambda _exe: "0.1.0",
    )

    res = maybe_auto_cutover_hooks_json(
        hooks_json,
        expected_version="5.21.36",
        native_hooks_exe=exe,
        python_exe=sys.executable,
    )
    assert res.ok is True
    assert res.mode == "native_direct"

    detected = detect_hooks_mode(hooks_json)
    assert detected["mode"] == "native_direct"
    assert detected["python_command_count"] == 0
    assert detected["native_command_count"] > 0


def test_auto_cutover_matches_sibling_manifest_version(
    tmp_path: Path, monkeypatch
) -> None:
    hooks_json = _write_hooks(tmp_path / "plugin" / "hooks.json")
    bin_dir = tmp_path / "bin" / "current"
    exe = _make_fake_native_exe(bin_dir)
    (bin_dir / "manifest.json").write_text(
        json.dumps({"version": "v5.21.36"}), encoding="utf-8"
    )

    monkeypatch.setattr(
        "fractalpus.native_cutover.hooks_rewriter._probe_native_version",
        lambda _exe: "0.1.0",
    )

    res = maybe_auto_cutover_hooks_json(
        hooks_json,
        expected_version="5.21.36",
        native_hooks_exe=exe,
        python_exe=sys.executable,
    )
    assert res.ok is True
    assert res.mode == "native_direct"
    assert detect_hooks_mode(hooks_json)["python_command_count"] == 0


def test_auto_cutover_fails_closed_on_version_mismatch(
    tmp_path: Path, monkeypatch
) -> None:
    hooks_json = _write_hooks(tmp_path / "plugin" / "hooks.json")
    exe = _make_fake_native_exe(tmp_path / "bin" / "5.21.24")

    monkeypatch.setattr(
        "fractalpus.native_cutover.hooks_rewriter._probe_native_version",
        lambda _exe: "0.1.0",
    )

    res = maybe_auto_cutover_hooks_json(
        hooks_json,
        expected_version="5.21.36",
        native_hooks_exe=exe,
        python_exe=sys.executable,
    )
    assert res.mode != "native_direct"
    detected = detect_hooks_mode(hooks_json)
    assert detected["mode"] != "native_direct"
    assert detected["python_command_count"] > 0


def test_auto_cutover_fails_closed_on_broken_binary(
    tmp_path: Path, monkeypatch
) -> None:
    hooks_json = _write_hooks(tmp_path / "plugin" / "hooks.json")
    exe = _make_fake_native_exe(tmp_path / "bin" / "5.21.36")

    monkeypatch.setattr(
        "fractalpus.native_cutover.hooks_rewriter._probe_native_version",
        lambda _exe: "",
    )

    res = maybe_auto_cutover_hooks_json(
        hooks_json,
        expected_version="5.21.36",
        native_hooks_exe=exe,
        python_exe=sys.executable,
    )
    assert res.mode != "native_direct"
    detected = detect_hooks_mode(hooks_json)
    assert detected["mode"] != "native_direct"
    assert detected["python_command_count"] > 0


def test_upgrade_cmd_stamps_native_direct_when_matching_binary_exists(
    tmp_path: Path, monkeypatch
) -> None:
    plugins_dir = tmp_path / "plugins"
    plugin_dir = plugins_dir / "fractalpus"
    hooks_json = _write_hooks(plugin_dir / "hooks.json")
    (plugin_dir / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "5.21.36"}),
        encoding="utf-8",
    )
    exe = _make_fake_native_exe(tmp_path / "bin" / "5.21.36")

    monkeypatch.setattr(
        "fractalpus.native_cutover.hooks_rewriter._resolve_candidate_native_exe",
        lambda _exe, platform=None: exe,
    )
    monkeypatch.setattr(
        "fractalpus.native_cutover.hooks_rewriter._probe_native_version",
        lambda _exe: "0.1.0",
    )

    res = _stamp_installed_plugin_hooks_json(
        plugins_dir=plugins_dir,
        repo_root=tmp_path / "unrelated-repo",
        dry_run=False,
    )
    assert res["ok"] is True
    assert res["mode"] == "native_direct"
    detected = detect_hooks_mode(hooks_json)
    assert detected["mode"] == "native_direct"
    assert detected["python_command_count"] == 0


def test_copy_plugin_tree_auto_cutover_to_native_direct(
    tmp_path: Path, monkeypatch
) -> None:
    source_root = tmp_path / "src_repo"
    staged_dir = tmp_path / "staged" / "fractalpus"
    _write_hooks(source_root / "hooks.json")
    (source_root / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "5.21.36"}),
        encoding="utf-8",
    )
    exe = _make_fake_native_exe(tmp_path / "bin" / "5.21.36")

    monkeypatch.setattr(
        "fractalpus.native_cutover.hooks_rewriter._resolve_candidate_native_exe",
        lambda _exe, platform=None: exe,
    )
    monkeypatch.setattr(
        "fractalpus.native_cutover.hooks_rewriter._probe_native_version",
        lambda _exe: "0.1.0",
    )

    _copy_plugin_tree(
        source_root,
        staged_dir,
        commit_sha="deadbeef",
        version="5.21.36",
        python_exe=sys.executable,
    )

    detected = detect_hooks_mode(staged_dir / "hooks.json")
    assert detected["mode"] == "native_direct"
    assert detected["python_command_count"] == 0
