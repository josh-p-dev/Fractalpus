"""Behavioral tests for sweeping stale `~*` temp dirs on WinError32 copy-install fallback (#5975)."""

from __future__ import annotations

import argparse
import json
import shutil
import types
from pathlib import Path

import pytest

from fractalpus.commands.cli_cells import upgrade_cell
from fractalpus.upgrade_cells.dirty_install_healer import sweep_stale_tilde_temp_dirs


def _make_plugin_tree(root: Path) -> None:
    (root / "skills" / "plan").mkdir(parents=True)
    (root / "skills" / "plan" / "SKILL.md").write_text("# plan\n", encoding="utf-8")
    (root / "skills" / "ship").mkdir(parents=True)
    (root / "skills" / "ship" / "SKILL.md").write_text("# ship\n", encoding="utf-8")
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "README.md").write_text("# docs\n", encoding="utf-8")
    # Stale ~* temp dirs in both plugin root and skills/
    (root / "~stale_root_1").mkdir()
    (root / "~stale_root_1" / "junk.txt").write_text("x", encoding="utf-8")
    (root / "skills" / "~stale_skill_1").mkdir()
    (root / "skills" / "~stale_skill_1" / "old.md").write_text("old", encoding="utf-8")
    (root / "skills" / "~stale_skill_2").mkdir()


def _tilde_dirs(plugin_root: Path) -> list[Path]:
    found: list[Path] = []
    for base in (plugin_root, plugin_root / "skills"):
        if base.is_dir():
            found.extend(p for p in base.iterdir() if p.is_dir() and p.name.startswith("~"))
    return sorted(found)


def test_sweep_stale_tilde_temp_dirs_removes_tilde_preserves_live_skills(tmp_path: Path) -> None:
    plugin_root = tmp_path / "fractalpus"
    _make_plugin_tree(plugin_root)

    res = sweep_stale_tilde_temp_dirs(plugin_root)

    assert res["ok"] is True
    assert res["removed_count"] == 3
    assert res["failed_count"] == 0
    assert _tilde_dirs(plugin_root) == []
    assert (plugin_root / "skills" / "plan" / "SKILL.md").read_text(encoding="utf-8") == "# plan\n"
    assert (plugin_root / "skills" / "ship" / "SKILL.md").read_text(encoding="utf-8") == "# ship\n"
    assert (plugin_root / "docs" / "README.md").read_text(encoding="utf-8") == "# docs\n"


def test_sweep_stale_tilde_temp_dirs_dry_run_preserves_all(tmp_path: Path) -> None:
    plugin_root = tmp_path / "fractalpus"
    _make_plugin_tree(plugin_root)

    res = sweep_stale_tilde_temp_dirs(plugin_root, dry_run=True)

    assert res["ok"] is True
    assert res["dry_run"] is True
    assert len(res["found"]) == 3
    assert res["removed_count"] == 0
    assert len(_tilde_dirs(plugin_root)) == 3


def test_sweep_stale_tilde_temp_dirs_retries_transient_winerror32(tmp_path: Path) -> None:
    plugin_root = tmp_path / "fractalpus"
    _make_plugin_tree(plugin_root)
    attempts: dict[str, int] = {}

    def flaky_remove(path: Path) -> None:
        count = attempts.get(path.name, 0) + 1
        attempts[path.name] = count
        if path.name == "~stale_skill_1" and count == 1:
            err = PermissionError("sharing violation")
            err.winerror = 32  # type: ignore[attr-defined]
            raise err
        shutil.rmtree(path)

    res = sweep_stale_tilde_temp_dirs(
        plugin_root,
        max_retries=3,
        retry_delay_s=0.0,
        remove_fn=flaky_remove,
    )

    assert res["ok"] is True
    assert res["removed_count"] == 3
    assert attempts["~stale_skill_1"] == 2
    assert _tilde_dirs(plugin_root) == []


def test_sweep_stale_tilde_temp_dirs_best_effort_on_persistent_lock(tmp_path: Path) -> None:
    plugin_root = tmp_path / "fractalpus"
    _make_plugin_tree(plugin_root)

    def locked_remove(path: Path) -> None:
        if path.name == "~stale_skill_2":
            err = PermissionError("still locked")
            err.winerror = 32  # type: ignore[attr-defined]
            raise err
        shutil.rmtree(path)

    res = sweep_stale_tilde_temp_dirs(
        plugin_root,
        max_retries=2,
        retry_delay_s=0.0,
        remove_fn=locked_remove,
    )

    assert res["ok"] is False
    assert res["removed_count"] == 2
    assert res["failed_count"] == 1
    assert [p.name for p in _tilde_dirs(plugin_root)] == ["~stale_skill_2"]
    assert (plugin_root / "skills" / "plan" / "SKILL.md").is_file()


def test_upgrade_winerror32_fallback_sweeps_tilde_dirs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plugins_dir = tmp_path / "plugins"
    installed_target = plugins_dir / "fractalpus"
    _make_plugin_tree(installed_target)
    source_root = tmp_path / "src_plugin"
    (source_root / "skills" / "plan").mkdir(parents=True)
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()

    fake_mig = types.SimpleNamespace(
        run_repo_upgrade=lambda **_kw: {
            "repo_dir": str(repo_dir),
            "changed": False,
            "config": {"status": "ok", "changes": []},
            "agents_md": {"status": "ok", "reason": "ok"},
            "actions": [],
            "warnings": [],
            "legacy_plugins": [],
        },
        register_fleet_repo=lambda *_a, **_kw: None,
    )

    def fake_install_target(_src: Path, dst: Path, mode: str, force: bool = False) -> tuple[bool, str, str]:
        assert mode == "copy"
        assert force is True
        # Simulate a transient ~* dir created during the fallback copy-install itself.
        (dst / "skills" / "~during_fallback").mkdir(parents=True, exist_ok=True)
        return True, "copy", "fallback copy ok"

    monkeypatch.setattr(upgrade_cell, "find_plugin_root", lambda: source_root)
    monkeypatch.setattr(upgrade_cell, "get_plugin_version", lambda _p: "5.21.14")
    monkeypatch.setattr(upgrade_cell, "_resolve_upgrade_mode", lambda *_a, **_kw: "copy")
    monkeypatch.setattr(
        upgrade_cell,
        "_refresh_plugin_install",
        lambda **_kw: {
            "status": "error",
            "changed": False,
            "reason": "[WinError 32] The process cannot access the file",
        },
    )
    monkeypatch.setattr(upgrade_cell, "_try_load_migrations_module", lambda: fake_mig)
    monkeypatch.setattr(upgrade_cell, "_sync_repo_lockfile", lambda *_a, **_kw: (repo_dir / ".ops" / "lock", False))
    monkeypatch.setattr(upgrade_cell, "_try_prune_cards", lambda: None)

    import fractalpus.commands.cli_cells._install_helpers as install_helpers

    monkeypatch.setattr(install_helpers, "_is_junction", lambda _p: False)
    monkeypatch.setattr(install_helpers, "_is_managed_install_target", lambda _p: True)
    monkeypatch.setattr(install_helpers, "_install_plugin_target", fake_install_target)
    monkeypatch.setattr(
        install_helpers,
        "stamp_hooks_manifests_in_root",
        lambda *_a, **_kw: {"ok": True, "stamped_count": 0},
    )

    args = argparse.Namespace(
        local_main=False,
        check=False,
        latest=False,
        from_github=False,
        auto_upgrade=False,
        dry_run=False,
        json=True,
        all_repos=False,
        migrate_legacy=False,
        plugins_dir=str(plugins_dir),
        repo=str(repo_dir),
        mode="copy",
        force_while_active=True,
        recycle_stale_mcp=False,
        yes=True,
        non_interactive=True,
        no_consent=True,
    )

    rc = upgrade_cell.cmd_upgrade(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    pr = payload["plugin_refresh"]
    assert pr["win_lock_fallback"] is True
    assert pr["tilde_cleanup"]["pre_removed_count"] == 3
    assert pr["tilde_cleanup"]["post_removed_count"] == 1
    assert pr["tilde_cleanup"]["failed_count"] == 0
    assert _tilde_dirs(installed_target) == []
    assert (installed_target / "skills" / "plan" / "SKILL.md").is_file()
    assert (installed_target / "skills" / "ship" / "SKILL.md").is_file()
