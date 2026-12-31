"""Behavioral tests for unified auto-upgrade config lookup and repos.json pruning (F7-1)."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.upgrade_cells.downstream_auto_upgrade import (
    prune_stale_repos_registry,
    resolve_auto_upgrade_config,
)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def test_config_lookup_legacy_only(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    _write_json(
        tmp_path / ".fractalpus" / "config.json",
        {"auto_upgrade": {"enabled": True, "check_interval_minutes": 42}},
    )
    cfg = resolve_auto_upgrade_config()
    assert cfg["enabled"] is True
    assert cfg["check_interval_minutes"] == 42


def test_config_lookup_canonical_overrides_legacy(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    _write_json(
        tmp_path / ".fractalpus" / "config.json",
        {"auto_upgrade": {"enabled": True, "check_interval_minutes": 42, "channel": "stable"}},
    )
    _write_json(
        tmp_path / ".config" / "fractalpus" / "config.json",
        {"auto_upgrade": {"enabled": False, "check_interval_minutes": 7}},
    )
    cfg = resolve_auto_upgrade_config()
    assert cfg["enabled"] is False
    assert cfg["check_interval_minutes"] == 7
    assert cfg["channel"] == "stable"


def test_config_lookup_repo_overrides_canonical(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    _write_json(
        tmp_path / ".fractalpus" / "config.json",
        {"auto_upgrade": {"enabled": False, "check_interval_minutes": 60}},
    )
    _write_json(
        tmp_path / ".config" / "fractalpus" / "config.json",
        {"auto_upgrade": {"enabled": False, "check_interval_minutes": 20}},
    )
    repo = tmp_path / "repo"
    _write_json(
        repo / ".ops" / "fractalpus.json",
        {"auto_upgrade": {"enabled": True, "check_interval_minutes": 5}},
    )
    cfg = resolve_auto_upgrade_config(repo)
    assert cfg["enabled"] is True
    assert cfg["check_interval_minutes"] == 5


def test_config_lookup_explicit_user_override(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    _write_json(
        tmp_path / ".config" / "fractalpus" / "config.json",
        {"auto_upgrade": {"enabled": True, "check_interval_minutes": 10}},
    )
    explicit = tmp_path / "custom_user_config.json"
    _write_json(
        explicit,
        {"auto_upgrade": {"enabled": False, "check_interval_minutes": 99}},
    )
    cfg = resolve_auto_upgrade_config(user_config_path=explicit)
    assert cfg["enabled"] is False
    assert cfg["check_interval_minutes"] == 99


def test_prune_repos_missing_file(tmp_path: Path) -> None:
    missing = tmp_path / "repos.json"
    res = prune_stale_repos_registry(missing)
    assert res["ok"] is True
    assert res["pruned"] == 0
    assert res["kept"] == 0
    assert res["reason"] == "missing_file"
    assert not missing.exists()


def test_prune_repos_malformed_json(tmp_path: Path) -> None:
    reg = tmp_path / "repos.json"
    reg.write_text("{not valid json", encoding="utf-8")
    res = prune_stale_repos_registry(reg)
    assert res["ok"] is False
    assert res["reason"] == "malformed_json"
    assert reg.read_text(encoding="utf-8") == "{not valid json"


def test_prune_repos_mixed_dry_run_execute_and_idempotent(tmp_path: Path) -> None:
    live_repo = tmp_path / "live_repo"
    live_repo.mkdir()
    dead_repo = tmp_path / "dead_repo"
    reg = tmp_path / "repos.json"
    _write_json(
        reg,
        {
            "version": 1,
            "repos": [
                {"path": str(live_repo), "name": "live_repo"},
                {"path": str(dead_repo), "name": "dead_repo"},
            ],
        },
    )

    dry = prune_stale_repos_registry(reg, dry_run=True)
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    assert dry["pruned"] == 1
    assert dry["kept"] == 1
    assert dry["removed_paths"] == [str(dead_repo)]
    assert len(json.loads(reg.read_text(encoding="utf-8"))["repos"]) == 2

    exe = prune_stale_repos_registry(reg, dry_run=False)
    assert exe["ok"] is True
    assert exe["dry_run"] is False
    assert exe["pruned"] == 1
    assert exe["kept"] == 1
    data = json.loads(reg.read_text(encoding="utf-8"))
    assert data["version"] == 1
    assert data["repos"] == [{"path": str(live_repo), "name": "live_repo"}]

    again = prune_stale_repos_registry(reg, dry_run=False)
    assert again["ok"] is True
    assert again["pruned"] == 0
    assert again["kept"] == 1
    assert again["reason"] == "clean"
