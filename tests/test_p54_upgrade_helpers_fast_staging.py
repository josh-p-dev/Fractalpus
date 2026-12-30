"""Behavioral tests for fast copy-staging, staging path normalization, and Windows silent subprocesses in _upgrade_helpers."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.commands.cli_cells import _upgrade_helpers

EXCLUDED_DIRS: tuple[str, ...] = (
    "worktrees",
    ".worktrees",
    ".git",
    ".ops",
    ".ruff_cache",
    ".pytest_cache",
    "build",
    "dist",
    "target",
    "node_modules",
    "__pycache__",
    ".fractalpus-plugin-state",
)


def _build_mock_plugin_repo(root: Path) -> Path:
    """Create a minimal plugin repository containing real plugin files plus all excluded directories."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "5.20.0"}, indent=2),
        encoding="utf-8",
    )
    scripts_dir = root / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    (scripts_dir / "fractalpus_cli.py").write_text(
        '"""Minimal CLI stub for staging tests."""\n',
        encoding="utf-8",
    )
    skill_dir = root / "skills" / "sample"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text("# Sample Skill\n", encoding="utf-8")

    for dirname in EXCLUDED_DIRS:
        excluded = root / dirname / "nested"
        excluded.mkdir(parents=True, exist_ok=True)
        (excluded / "payload.txt").write_text(f"excluded:{dirname}\n", encoding="utf-8")

    return root


def _assert_real_files_copied_and_excluded_omitted(target: Path) -> None:
    assert (target / "plugin.json").is_file()
    manifest = json.loads((target / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "fractalpus"
    assert manifest["version"] == "5.20.0"
    assert (target / "scripts" / "fractalpus_cli.py").is_file()
    assert (target / "skills" / "sample" / "SKILL.md").is_file()

    copied_excluded = [d for d in EXCLUDED_DIRS if (target / d).exists()]
    assert copied_excluded == [], f"excluded directories should not be copied: {copied_excluded}"


def test_fast_copy_stage_plugin_excludes_heavy_dirs_under_one_second(tmp_path: Path) -> None:
    repo = _build_mock_plugin_repo(tmp_path / "repo")
    staged = tmp_path / "state" / ".fractalpus-plugin-state" / "staging-fast"

    started = time.perf_counter()
    ok, actual_mode, _msg = _upgrade_helpers._fast_copy_stage_plugin(repo, staged)
    elapsed = time.perf_counter() - started

    assert ok is True
    assert actual_mode == "copy"
    assert elapsed < 1.0, f"fast copy-staging took {elapsed:.3f}s (expected <1.0s)"
    _assert_real_files_copied_and_excluded_omitted(staged)


def test_refresh_plugin_install_copy_mode_fast_staging_under_one_second(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fractalpus.hook_isolation_canary as hook_canary

    repo = _build_mock_plugin_repo(tmp_path / "repo")
    plugins_dir = tmp_path / "config" / "plugins"

    monkeypatch.setattr(
        hook_canary,
        "run_hook_isolation_canary",
        lambda path, isolated=True: {"ok": True, "path": str(path), "isolated": isolated},
    )

    started = time.perf_counter()
    report = _upgrade_helpers._refresh_plugin_install(
        plugin_root=repo,
        plugins_dir=plugins_dir,
        mode="copy",
        dry_run=False,
    )
    elapsed = time.perf_counter() - started

    assert report["status"] in ("installed", "refreshed")
    assert report["changed"] is True
    assert report["install_mode_after"] == "copy"
    assert elapsed < 1.0, f"live copy refresh took {elapsed:.3f}s (expected <1.0s)"
    _assert_real_files_copied_and_excluded_omitted(plugins_dir / "fractalpus")


def test_normalize_staging_path_idempotent_single_level(tmp_path: Path) -> None:
    normal_live = tmp_path / "config" / "plugins" / "fractalpus"
    already_nested = tmp_path / "config" / ".fractalpus-plugin-state" / "staging-abc123"
    doubly_nested = (
        tmp_path
        / "config"
        / ".fractalpus-plugin-state"
        / ".fractalpus-plugin-state"
        / "staging-staging-abc123"
    )

    cases: list[Path] = [
        _upgrade_helpers._normalize_staging_path(normal_live),
        _upgrade_helpers._normalize_staging_path(already_nested),
        _upgrade_helpers._normalize_staging_path(doubly_nested),
        _upgrade_helpers._normalize_staging_path(normal_live, prefix="staging-staging-foo"),
    ]
    # Re-normalizing an already normalized staging path must remain single-level.
    cases.append(_upgrade_helpers._normalize_staging_path(cases[0]))

    for staged in cases:
        assert staged.parts.count(".fractalpus-plugin-state") == 1, f"bad state nesting: {staged}"
        assert staged.parent.name == ".fractalpus-plugin-state", f"unexpected parent: {staged}"
        assert staged.name.startswith("staging-"), f"missing staging- prefix: {staged}"
        assert "staging-staging-" not in staged.name, f"double staging prefix: {staged}"


def test_run_doctor_subprocess_passes_windows_no_window_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded_kwargs: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        recorded_kwargs.update(kwargs)
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"ok": True, "checks": []}),
            stderr="",
        )

    orig_cli_attr = _upgrade_helpers._cli_attr

    def fake_cli_attr(name: str, default: Any = None) -> Any:
        if name == "subprocess":
            return SimpleNamespace(run=fake_run)
        return orig_cli_attr(name, default)

    monkeypatch.setattr(_upgrade_helpers, "_cli_attr", fake_cli_attr)

    payload = _upgrade_helpers._run_doctor_subprocess(
        tmp_path / "repo",
        tmp_path / "plugins",
        timeout=5.0,
    )

    assert payload["ok"] is True
    if sys.platform == "win32":
        create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        assert recorded_kwargs.get("creationflags", 0) & create_no_window == create_no_window


def test_upgrade_helpers_passes_windows_no_window_ast_gate() -> None:
    upgrade_helpers_path = Path(_upgrade_helpers.__file__).resolve()
    repo_root = upgrade_helpers_path.parents[3]
    gate_path = repo_root / "scripts" / "windows_no_window_gate.py"
    spec = importlib.util.spec_from_file_location("windows_no_window_gate", gate_path)
    assert spec is not None and spec.loader is not None
    gate_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate_mod)

    violations = gate_mod.scan_file(upgrade_helpers_path)
    assert violations == [], f"unprotected subprocess calls in _upgrade_helpers.py: {violations}"
