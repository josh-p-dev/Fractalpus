"""Behavioral tests for P40-2 (#5232) plugin backup & staging relocation out of plugins/."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fractalpus.upgrade_cells.canary_rollback import (
    apply_upgrade_with_canary_rollback,
    create_install_backup,
    resolve_plugin_backup_root,
    restore_install_backup,
)


def _create_plugin_live_dir(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Create a realistic <config>/plugins/fractalpus layout with sample files."""
    config_dir = tmp_path / "config"
    plugins_dir = config_dir / "plugins"
    live_dir = plugins_dir / "fractalpus"
    live_dir.mkdir(parents=True, exist_ok=True)
    (live_dir / "marker.txt").write_text("v1", encoding="utf-8")
    (live_dir / "plugin.json").write_text('{"name": "fractalpus", "version": "1.0.0"}\n', encoding="utf-8")
    nested = live_dir / "skills" / "core"
    nested.mkdir(parents=True, exist_ok=True)
    (nested / "SKILL.md").write_text("# Core skill v1\n", encoding="utf-8")
    return config_dir, plugins_dir, live_dir


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.resolve(strict=False).relative_to(parent.resolve(strict=False))
        return True
    except ValueError:
        return False


def test_resolve_plugin_backup_root_relocates_out_of_plugins(tmp_path: Path) -> None:
    """resolve_plugin_backup_root must place backups outside plugins/ under .fractalpus-plugin-state/backups."""
    plugins_dir = tmp_path / "config" / "plugins"
    live_dir = plugins_dir / "fractalpus"
    expected_root = tmp_path / "config" / ".fractalpus-plugin-state" / "backups"

    resolved = resolve_plugin_backup_root(live_dir)

    assert resolved == expected_root
    assert not _is_relative_to(resolved, plugins_dir)


def test_apply_upgrade_creates_zero_backup_or_staging_inside_plugins(tmp_path: Path) -> None:
    """Mid-upgrade and post-upgrade, plugins/ must contain only the live plugin directory."""
    config_dir, plugins_dir, live_dir = _create_plugin_live_dir(tmp_path)
    expected_backup_root = config_dir / ".fractalpus-plugin-state" / "backups"
    observed_mid_upgrade: dict[str, Any] = {}

    def _apply_fn() -> dict[str, Any]:
        siblings = {entry.name for entry in plugins_dir.iterdir()}
        observed_mid_upgrade["plugins_entries"] = siblings
        assert siblings == {"fractalpus"}, f"Unexpected siblings in plugins/: {siblings}"

        assert expected_backup_root.is_dir(), "Relocated backup root must exist mid-upgrade"
        backup_entries = [p for p in expected_backup_root.iterdir() if p.is_dir()]
        observed_mid_upgrade["backup_entries"] = backup_entries
        assert len(backup_entries) >= 1, "Expected active backup directory inside relocated backup root"

        (live_dir / "marker.txt").write_text("v2", encoding="utf-8")
        return {"ok": True}

    def _canary_fn() -> dict[str, Any]:
        return {
            "ok": True,
            "canary_ok": True,
            "passed_count": 5,
            "total_count": 5,
            "score": "5/5",
            "failed_probes": [],
        }

    receipt = apply_upgrade_with_canary_rollback(
        live_dir=live_dir,
        apply_fn=_apply_fn,
        canary_fn=_canary_fn,
        prior_version="1.0.0",
        target_version="2.0.0",
    )

    assert receipt["ok"] is True
    assert observed_mid_upgrade["plugins_entries"] == {"fractalpus"}
    assert (live_dir / "marker.txt").read_text(encoding="utf-8") == "v2"

    backup_path = Path(receipt["backup_dir"])
    assert _is_relative_to(backup_path, expected_backup_root)
    assert not _is_relative_to(backup_path, plugins_dir)
    assert not backup_path.exists(), "Temporary backup must be cleaned up after successful upgrade"
    assert [p.name for p in plugins_dir.iterdir()] == ["fractalpus"]


def test_rollback_restores_from_relocated_backup_with_zero_plugins_artifacts(tmp_path: Path) -> None:
    """Failed canary must roll back from relocated backup and leave zero artifacts in plugins/."""
    config_dir, plugins_dir, live_dir = _create_plugin_live_dir(tmp_path)
    expected_backup_root = config_dir / ".fractalpus-plugin-state" / "backups"

    def _apply_fn() -> dict[str, Any]:
        (live_dir / "marker.txt").write_text("v2", encoding="utf-8")
        return {"ok": True}

    def _failing_canary() -> dict[str, Any]:
        return {
            "ok": False,
            "passed_count": 0,
            "total_count": 5,
            "failed_probes": ["doctor"],
        }

    receipt = apply_upgrade_with_canary_rollback(
        live_dir=live_dir,
        apply_fn=_apply_fn,
        canary_fn=_failing_canary,
        prior_version="1.0.0",
        target_version="2.0.0",
        rollback_on_failure=True,
    )

    assert receipt["ok"] is False
    assert receipt["rolled_back"] is True
    assert receipt["rollback_ok"] is True
    assert (live_dir / "marker.txt").read_text(encoding="utf-8") == "v1"

    backup_path = Path(receipt["backup_dir"])
    assert _is_relative_to(backup_path, expected_backup_root)
    assert not _is_relative_to(backup_path, plugins_dir)
    assert not backup_path.exists(), "Temporary backup must be cleaned up after successful rollback"
    assert list(plugins_dir.iterdir()) == [live_dir]


def test_restore_install_backup_direct_leaves_zero_staging_in_plugins(tmp_path: Path) -> None:
    """Direct create_install_backup + restore_install_backup leaves only fractalpus in plugins/."""
    config_dir, plugins_dir, live_dir = _create_plugin_live_dir(tmp_path)
    backup_dir = config_dir / ".fractalpus-plugin-state" / "backups" / "manual_bkp"

    bkp_res = create_install_backup(live_dir, backup_dir)
    assert bkp_res["ok"] is True
    assert backup_dir.is_dir()
    assert [p.name for p in plugins_dir.iterdir()] == ["fractalpus"]

    (live_dir / "marker.txt").write_text("corrupted-v2", encoding="utf-8")

    restore_res = restore_install_backup(backup_dir, live_dir)
    assert restore_res["ok"] is True
    assert (live_dir / "marker.txt").read_text(encoding="utf-8") == "v1"
    assert list(plugins_dir.iterdir()) == [live_dir]


def test_from_github_upgrade_zero_backup_artifacts_in_plugins(tmp_path: Path) -> None:
    """Simulated --from-github upgrade with backup_dir=None and on_rollback never pollutes plugins/."""
    config_dir, plugins_dir, live_dir = _create_plugin_live_dir(tmp_path)
    expected_backup_root = config_dir / ".fractalpus-plugin-state" / "backups"
    rollback_hook_calls: list[str] = []
    mid_apply_entries: list[set[str]] = []

    def _apply_from_github() -> dict[str, Any]:
        entries = {entry.name for entry in plugins_dir.iterdir()}
        mid_apply_entries.append(entries)
        assert entries == {"fractalpus"}
        (live_dir / "marker.txt").write_text("v2-from-github", encoding="utf-8")
        return {"ok": True}

    def _canary_green() -> dict[str, Any]:
        return {
            "ok": True,
            "canary_ok": True,
            "passed_count": 5,
            "total_count": 5,
            "score": "5/5",
            "failed_probes": [],
        }

    receipt = apply_upgrade_with_canary_rollback(
        live_dir=live_dir,
        apply_fn=_apply_from_github,
        backup_dir=None,
        canary_fn=_canary_green,
        prior_version="1.0.0",
        target_version="2.0.0",
        rollback_on_failure=True,
        on_rollback=lambda: rollback_hook_calls.append("called"),
    )

    assert receipt["ok"] is True
    assert mid_apply_entries == [{"fractalpus"}]
    assert rollback_hook_calls == []
    assert (live_dir / "marker.txt").read_text(encoding="utf-8") == "v2-from-github"

    backup_path = Path(receipt["backup_dir"])
    assert _is_relative_to(backup_path, expected_backup_root)
    assert not _is_relative_to(backup_path, plugins_dir)
    assert not backup_path.exists()
    assert list(plugins_dir.iterdir()) == [live_dir]
