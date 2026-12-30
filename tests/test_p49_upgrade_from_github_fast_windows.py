"""Behavioral regression tests for P49-1 (#5329): fast Windows upgrade from GitHub.

Covers all 7 requirements with real filesystem/AST checks and zero user-home literals:
1. Heavy/ephemeral directory exclusions during plugin tree sync & refresh.
2. Double-prefix staging path deduplication.
3. Per-stage wall-clock timing receipts in normalization, receipt building, and CLI JSON.
4. Fast-path ``--no-deps`` wheel install gated by dependency lock hash.
5. Incremental content-hash/mtime delta plugin tree sync with stale pruning.
6. Non-redundant single-subprocess fast post-upgrade canary.
7. Zero Windows console flashes (AST check for ``windows_silent_subprocess_kwargs`` / ``creationflags``).
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import upgrade_cmd
from fractalpus.upgrade_cells import activation_receipt, local_main_sync

REQUIRED_EXCLUDED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".ops",
        ".worktrees",
        "worktrees",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "__pycache__",
        "build",
        "dist",
        "target",
        "node_modules",
        ".venv",
        "venv",
    }
)

STAGE_KEYS: tuple[str, ...] = (
    "download_ms",
    "wheel_install_ms",
    "plugin_sync_ms",
    "canary_ms",
    "total_ms",
)


def _write_file(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 1. Heavy/ephemeral dir exclusions
# ---------------------------------------------------------------------------


def test_plugin_copy_excluded_dirs_contains_all_required_entries() -> None:
    assert REQUIRED_EXCLUDED_DIRS.issubset(local_main_sync.PLUGIN_COPY_EXCLUDED_DIRS)
    for name in REQUIRED_EXCLUDED_DIRS:
        assert local_main_sync.is_excluded_plugin_relpath(Path(name) / "payload.txt")
        assert local_main_sync.is_excluded_plugin_relpath(Path("nested") / name / "file.py")
    assert not local_main_sync.is_excluded_plugin_relpath(Path("fractalpus") / "cli.py")


def test_sync_plugin_tree_incremental_skips_excluded_dirs_including_worktrees(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    _write_file(src / "fractalpus" / "core.py", "VALUE = 1\n")
    _write_file(src / "plugin.json", json.dumps({"version": "1.2.3"}))

    for excluded in REQUIRED_EXCLUDED_DIRS:
        _write_file(src / excluded / "heavy.bin", "should-not-copy")
    # Explicit regression fixture from P49-1 issue report
    _write_file(
        src / "worktrees" / "l2-p41-3-smartscript-seal-s0" / "giant.log",
        "huge-worktree-payload",
    )

    result = local_main_sync.sync_plugin_tree_incremental(src, dst)
    assert result["ok"] is True
    assert (dst / "fractalpus" / "core.py").is_file()
    assert (dst / "plugin.json").is_file()
    for excluded in REQUIRED_EXCLUDED_DIRS:
        assert not (dst / excluded).exists(), f"Excluded dir leaked into dest: {excluded}"
    assert not (dst / "worktrees" / "l2-p41-3-smartscript-seal-s0").exists()


def test_fast_plugin_refresh_skips_excluded_dirs_and_worktrees(tmp_path: Path) -> None:
    src = tmp_path / "repo_src"
    plugins_dir = tmp_path / "plugins"
    _write_file(src / "plugin.json", json.dumps({"version": "2.0.0"}))
    _write_file(src / "fractalpus" / "__init__.py", "__version__ = '2.0.0'\n")
    _write_file(src / "worktrees" / "l2-p41-3-smartscript-seal-s0" / "blob.txt", "skip-me")
    _write_file(src / ".git" / "config", "[core]\n")
    _write_file(src / "node_modules" / "pkg" / "index.js", "module.exports = {};\n")

    res = upgrade_cmd._fast_plugin_refresh(src, plugins_dir, mode="copy")
    assert res["ok"] is True
    assert REQUIRED_EXCLUDED_DIRS.issubset(set(res["excluded_dirs"]))
    installed_root = plugins_dir / "fractalpus"
    assert (installed_root / "plugin.json").is_file()
    assert not (installed_root / "worktrees").exists()
    assert not (installed_root / ".git").exists()
    assert not (installed_root / "node_modules").exists()


# ---------------------------------------------------------------------------
# 2. Double-prefix staging path fix
# ---------------------------------------------------------------------------


def test_resolve_clean_staging_dir_deduplicates_state_and_staging_prefixes(
    tmp_path: Path,
) -> None:
    plugins_dir = tmp_path / "plugins"
    doubled = plugins_dir / ".fractalpus-plugin-state" / ".fractalpus-plugin-state"

    resolved = local_main_sync.resolve_clean_staging_dir(
        doubled,
        prefix="staging-staging-",
        pid=4242,
        nonce="abc12345",
    )

    expected = plugins_dir / ".fractalpus-plugin-state" / "staging-4242-abc12345"
    assert resolved == expected
    assert resolved.parts.count(".fractalpus-plugin-state") == 1
    assert "staging-staging-" not in resolved.name


def test_resolve_clean_staging_dir_handles_clean_plugins_dir(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    resolved = local_main_sync.resolve_clean_staging_dir(
        plugins_dir,
        prefix="staging",
        pid=100,
        nonce="deadbeef",
    )
    assert resolved == plugins_dir / ".fractalpus-plugin-state" / "staging-100-deadbeef"


# ---------------------------------------------------------------------------
# 3. Per-stage wall-clock timing receipts
# ---------------------------------------------------------------------------


def test_normalize_stage_timings_computes_total_and_clamps_negatives() -> None:
    normalized = activation_receipt.normalize_stage_timings(
        {
            "download_ms": 12.345,
            "wheel_install_ms": -5.0,
            "plugin_sync_ms": 20.1,
            "canary_ms": 7.556,
        }
    )
    assert set(normalized.keys()) == set(STAGE_KEYS)
    assert normalized["download_ms"] == 12.35
    assert normalized["wheel_install_ms"] == 0.0
    assert normalized["plugin_sync_ms"] == 20.1
    assert normalized["canary_ms"] == 7.56
    assert normalized["total_ms"] == round(12.35 + 0.0 + 20.1 + 7.56, 2)


def test_build_activation_receipt_includes_stage_timings_top_level_and_nested() -> None:
    raw = {
        "download_ms": 100.0,
        "wheel_install_ms": 250.5,
        "plugin_sync_ms": 40.25,
        "canary_ms": 15.25,
    }
    receipt = activation_receipt.build_activation_receipt(
        activated_version="5.9.0",
        activated_commit_sha="deadbeef",
        python_site_packages={
            "python3": {"ok": True, "version": "5.9.0", "is_site_packages": True}
        },
        plugin_json_version="5.9.0",
        native_binary_sha256="",
        recycled_mcp_pids=[],
        stage_timings=raw,
    )
    assert "stage_timings" in receipt
    for key in STAGE_KEYS:
        assert key in receipt
        assert key in receipt["stage_timings"]
        assert receipt[key] == receipt["stage_timings"][key]
    assert receipt["total_ms"] == 406.0


def test_finalize_github_activation_emits_stage_timings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    home_dir = tmp_path / "home"
    repo_root.mkdir()
    home_dir.mkdir()
    _write_file(plugins_dir / "fractalpus" / "plugin.json", json.dumps({"version": "5.9.0"}))

    monkeypatch.setattr(
        activation_receipt,
        "probe_all_local_pythons",
        lambda **_kw: {"py": {"ok": True, "version": "5.9.0", "is_site_packages": True}},
    )

    stage_timings = {
        "download_ms": 50.0,
        "wheel_install_ms": 120.0,
        "plugin_sync_ms": 30.0,
        "canary_ms": 10.0,
    }
    info = upgrade_cmd._finalize_github_activation(
        repo_root=repo_root,
        plugins_dir=plugins_dir,
        home_dir=home_dir,
        target_ref="main",
        payload={"version": "5.9.0"},
        cli=None,
        resolved_remote_sha="abc1234",
        stage_timings=stage_timings,
    )
    assert isinstance(info, dict)
    assert "stage_timings" in info
    for key in STAGE_KEYS:
        assert key in info
        assert info[key] >= 0.0
    assert info["total_ms"] == 210.0
    assert "activation_receipt" in info
    assert info["activation_receipt"]["total_ms"] == 210.0


# ---------------------------------------------------------------------------
# 4. Fast-path wheel install (dependency lock hash)
# ---------------------------------------------------------------------------


def test_no_deps_wheel_install_lifecycle(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    cache = tmp_path / "cache"
    _write_file(repo / "pyproject.toml", '[project]\nname = "demo"\ndependencies = ["click>=8"]\n')

    # First run: no cached hash -> must install deps
    use_no_deps, dep_hash = local_main_sync.should_use_no_deps_wheel_install(
        repo, cache_dir=cache
    )
    assert use_no_deps is False
    assert isinstance(dep_hash, str) and len(dep_hash) == 64

    # Record hash -> unchanged repo should use --no-deps
    local_main_sync.record_dependency_lock_hash(repo, dep_hash, cache_dir=cache)
    use_no_deps_2, dep_hash_2 = local_main_sync.should_use_no_deps_wheel_install(
        repo, cache_dir=cache
    )
    assert use_no_deps_2 is True
    assert dep_hash_2 == dep_hash

    # Explicit force_deps=True overrides cache
    use_no_deps_forced, _ = local_main_sync.should_use_no_deps_wheel_install(
        repo, cache_dir=cache, force_deps=True
    )
    assert use_no_deps_forced is False

    # Changing pyproject.toml invalidates fast path
    _write_file(
        repo / "pyproject.toml",
        '[project]\nname = "demo"\ndependencies = ["click>=8", "httpx>=0.27"]\n',
    )
    use_no_deps_changed, dep_hash_changed = local_main_sync.should_use_no_deps_wheel_install(
        repo, cache_dir=cache
    )
    assert use_no_deps_changed is False
    assert dep_hash_changed != dep_hash


# ---------------------------------------------------------------------------
# 5. Incremental content-hash/mtime delta plugin tree sync
# ---------------------------------------------------------------------------


def test_sync_plugin_tree_incremental_delta_and_pruning(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    _write_file(src / "a.py", "print('a')\n")
    _write_file(src / "sub" / "b.py", "print('b')\n")
    _write_file(src / "stale.py", "print('stale')\n")

    # First sync copies all 3 files (use_hardlinks=False so in-place edits test true delta)
    first = local_main_sync.sync_plugin_tree_incremental(src, dst, use_hardlinks=False)
    assert first["ok"] is True
    assert first["updated_count"] == 3
    assert first["unchanged_count"] == 0
    assert (dst / "stale.py").is_file()

    # Receipt written in dest must be preserved during pruning
    receipt_path = _write_file(dst / ".activation_receipt.json", '{"ok": true}\n')

    # Second sync with no changes skips everything
    second = local_main_sync.sync_plugin_tree_incremental(src, dst, use_hardlinks=False)
    assert second["ok"] is True
    assert second["updated_count"] == 0
    assert second["unchanged_count"] == 3
    assert second["pruned_count"] == 0
    assert receipt_path.is_file()

    # Modify a.py and delete stale.py
    time.sleep(0.02)
    _write_file(src / "a.py", "print('a-updated')\n")
    os.remove(src / "stale.py")

    third = local_main_sync.sync_plugin_tree_incremental(src, dst, use_hardlinks=False)
    assert third["ok"] is True
    assert third["updated_count"] == 1
    assert third["unchanged_count"] == 1
    assert third["pruned_count"] == 1
    assert (dst / "a.py").read_text(encoding="utf-8") == "print('a-updated')\n"
    assert not (dst / "stale.py").exists()
    assert receipt_path.is_file()

    # Hardlink fast path populates hardlinked_count
    dst_hl = tmp_path / "dst_hardlink"
    hl_res = local_main_sync.sync_plugin_tree_incremental(src, dst_hl, use_hardlinks=True)
    assert hl_res["ok"] is True
    assert hl_res["hardlinked_count"] >= 1


# ---------------------------------------------------------------------------
# 6. Non-redundant fast canary
# ---------------------------------------------------------------------------


def test_run_fast_post_upgrade_canary_uses_single_subprocess(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    plugins = tmp_path / "plugins"
    _write_file(plugins / "fractalpus" / "plugin.json", json.dumps({"version": "5.9.0"}))

    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout=json.dumps(
                {
                    "version": "5.9.0",
                    "package_location": "/site-packages/fractalpus",
                    "is_site_packages": True,
                    "error": "",
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(activation_receipt.subprocess, "run", fake_run)

    res = local_main_sync.run_fast_post_upgrade_canary(
        repo_root=repo,
        plugins_dir=plugins,
        python_exe=sys.executable,
    )
    assert res["ok"] is True
    assert res["subprocess_count"] == 1
    assert len(calls) == 1
    assert res["canary_ms"] >= 0.0
    assert res["version"] == "5.9.0"
    assert res["plugin_json_version"] == "5.9.0"


# ---------------------------------------------------------------------------
# 7. Zero Windows console flashes (AST check)
# ---------------------------------------------------------------------------


def _call_uses_silent_windows_kwargs(node: ast.Call) -> bool:
    for kw in node.keywords:
        if kw.arg == "creationflags":
            return True
        if kw.arg is None and isinstance(kw.value, ast.Call):
            func = kw.value.func
            if isinstance(func, ast.Name) and func.id == "windows_silent_subprocess_kwargs":
                return True
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "windows_silent_subprocess_kwargs"
            ):
                return True
    return False


@pytest.mark.parametrize(
    "rel_path",
    [
        "fractalpus/commands/upgrade_cmd.py",
        "fractalpus/upgrade_cells/local_main_sync.py",
        "fractalpus/upgrade_cells/activation_receipt.py",
    ],
)
def test_subprocess_calls_pass_windows_silent_kwargs_or_creationflags(rel_path: str) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    source_path = repo_root / rel_path
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))

    offenders: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr in {"run", "Popen"}
            and isinstance(func.value, ast.Name)
            and func.value.id == "subprocess"
            and not _call_uses_silent_windows_kwargs(node)
        ):
            offenders.append(node.lineno)

    assert offenders == [], (
        f"{rel_path} has subprocess.run/Popen calls missing windows_silent_subprocess_kwargs() "
        f"or creationflags at lines: {offenders}"
    )
