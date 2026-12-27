"""Tests for P0 plugin alphabetical-shadowing cure, eviction, and hook-heartbeat liveness."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import time

from fractalpus.commands.cli_cells._install_helpers import _install_plugin_target
from fractalpus.commands.cli_cells._plugin_detect import _detect_legacy_plugins
from fractalpus.commands.cli_cells.doctor_checks_cell import (
    _check_hook_liveness,
    _run_doctor_checks,
    cmd_doctor,
)
from fractalpus.plugin_recovery import (
    PLUGIN_STATE_DIR_NAME,
    activate_staged_plugin,
    backup_path,
    evict_shadow_plugin_dirs,
    legacy_backup_path,
    plugin_lock,
    plugin_state_dir,
    quarantine_and_restore,
    staging_path,
)
from fractalpus.commands.cli_cells._shared import _load_script_module

_migrations_mod = _load_script_module("migrations")
detect_legacy_plugins = _migrations_mod.detect_legacy_plugins


def _make_plugin(path: Path, name: str = "fractalpus", version: str = "1.0.0") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "plugin.json").write_text(
        json.dumps({"name": name, "version": version}) + "\n",
        encoding="utf-8",
    )
    return path


def test_atomic_staging_backup_and_lock_stay_outside_plugins_dir(tmp_path: Path) -> None:
    config_dir = tmp_path / ".gemini" / "config"
    plugins_dir = config_dir / "plugins"
    plugins_dir.mkdir(parents=True)
    live = _make_plugin(plugins_dir / "fractalpus", version="1.0.0")

    state_dir = plugin_state_dir(plugins_dir)
    assert state_dir == config_dir / PLUGIN_STATE_DIR_NAME
    assert backup_path(live).parent == state_dir

    with plugin_lock(live):
        staged = staging_path(live, "tok123")
        assert staged.parent == state_dir
        _make_plugin(staged, version="2.0.0")
        activate_staged_plugin(staged, live, verify=lambda p: (p / "plugin.json").is_file())

    # Zero dot-prefixed entries inside plugins_dir!
    entries = {p.name for p in plugins_dir.iterdir()}
    assert entries == {"fractalpus"}
    assert json.loads((live / "plugin.json").read_text(encoding="utf-8"))["version"] == "2.0.0"
    assert (state_dir / "prev_known_good" / "plugin.json").is_file()
    assert (state_dir / "activation.lock").is_file()


def test_legacy_backup_migrates_out_of_plugins_dir_on_activation_and_rollback(tmp_path: Path) -> None:
    config_dir = tmp_path / ".gemini" / "config"
    plugins_dir = config_dir / "plugins"
    plugins_dir.mkdir(parents=True)
    live = _make_plugin(plugins_dir / "fractalpus", version="2.0.0")
    legacy_bak = _make_plugin(legacy_backup_path(live), version="1.0.0")
    assert legacy_bak.parent == plugins_dir

    # Rollback from legacy backup path still works and quarantines outside plugins_dir.
    with plugin_lock(live):
        quarantined = quarantine_and_restore(live, legacy_bak)
    assert quarantined.parent == plugin_state_dir(plugins_dir) / "quarantine"
    assert json.loads((live / "plugin.json").read_text(encoding="utf-8"))["version"] == "1.0.0"
    assert not legacy_bak.exists()


def test_install_plugin_target_copy_mode_never_creates_dot_dirs_in_plugins_dir(tmp_path: Path) -> None:
    src = _make_plugin(tmp_path / "src_repo", version="3.0.0")
    plugins_dir = tmp_path / "cfg" / "plugins"
    dst = plugins_dir / "fractalpus"

    ok, mode, _msg = _install_plugin_target(src, dst, "copy", force=True)
    assert ok is True
    assert mode == "copy"
    assert {p.name for p in plugins_dir.iterdir()} == {"fractalpus"}

    # Re-install over existing copy also leaves zero dot-prefixed entries inside plugins_dir.
    ok2, mode2, _msg2 = _install_plugin_target(src, dst, "copy", force=True)
    assert ok2 is True
    assert mode2 == "copy"
    assert {p.name for p in plugins_dir.iterdir()} == {"fractalpus"}


def test_evict_shadow_plugin_dirs_evicts_all_shadows_and_preserves_valid_plugins(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    plugins_dir = config_dir / "plugins"
    plugins_dir.mkdir(parents=True)

    live = _make_plugin(plugins_dir / "fractalpus", name="fractalpus", version="2.0.0")
    cloudflare = _make_plugin(plugins_dir / "cloudflare", name="cloudflare", version="1.0.0")
    gemini_api = _make_plugin(plugins_dir / "gemini-api", name="gemini-api", version="1.0.0")

    # Shadow entries to evict:
    _make_plugin(plugins_dir / "..fractalpus.staging-xyz", name="fractalpus", version="0.9.0")
    _make_plugin(plugins_dir / ".fractalpus.prev_known_good", name="fractalpus", version="1.0.0")
    _make_plugin(plugins_dir / ".fractalpus.staging-abc", name="fractalpus", version="1.1.0")
    (plugins_dir / ".fractalpus.activation.lock").write_bytes(b"")
    _make_plugin(plugins_dir / "aaa-old-fractalpus", name="fractalpus", version="0.8.0")

    # Both detectors must flag all shadow entries.
    cli_conflicts = _detect_legacy_plugins(plugins_dir)
    mig_conflicts = detect_legacy_plugins(plugins_dir)
    assert len(cli_conflicts) >= 5
    assert len(mig_conflicts) >= 5
    assert all(c.get("shadow_conflict") is True for c in cli_conflicts)
    assert all(c.get("shadow_conflict") is True for c in mig_conflicts)

    evicted = evict_shadow_plugin_dirs(plugins_dir)
    evicted_names = {item["name"] for item in evicted}
    assert evicted_names == {
        "..fractalpus.staging-xyz",
        ".fractalpus.prev_known_good",
        ".fractalpus.staging-abc",
        ".fractalpus.activation.lock",
        "aaa-old-fractalpus",
    }

    # Only live fractalpus and unrelated plugins remain.
    remaining = {p.name for p in plugins_dir.iterdir()}
    assert remaining == {"fractalpus", "cloudflare", "gemini-api"}
    assert live.is_dir() and cloudflare.is_dir() and gemini_api.is_dir()

    # All evicted entries moved out of plugins_dir into .fractalpus-plugin-state/ (quarantine or migrated prev_known_good).
    state_dir = config_dir / PLUGIN_STATE_DIR_NAME
    qdir = state_dir / "quarantine"
    assert qdir.is_dir()
    assert (state_dir / "prev_known_good" / "plugin.json").is_file()
    for name in evicted_names - {".fractalpus.prev_known_good"}:
        assert (qdir / name).exists()

    # Second eviction with colliding name uses UTC timestamp suffix.
    _make_plugin(plugins_dir / ".fractalpus.staging-abc", name="fractalpus", version="1.2.0")
    evicted2 = evict_shadow_plugin_dirs(plugins_dir)
    assert len(evicted2) == 1
    assert Path(evicted2[0]["destination"]).parent == qdir
    assert Path(evicted2[0]["destination"]).name.startswith(".fractalpus.staging-abc.")


def test_doctor_fails_on_shadow_and_stale_heartbeat_and_fix_heals(tmp_path: Path, capsys) -> None:
    repo_dir = tmp_path / "repo"
    ops_dir = repo_dir / ".ops"
    ops_dir.mkdir(parents=True)
    plugins_dir = tmp_path / "config" / "plugins"
    _make_plugin(plugins_dir / "fractalpus", name="fractalpus", version="2.0.0")

    # 1. Fresh repo with no cognitive_traces.jsonl and no shadows -> hook_liveness PASS.
    status, _detail = _check_hook_liveness(repo_dir, plugins_dir, [])
    assert status == "PASS"

    # 2. Stale cognitive_traces.jsonl (>15 min behind CURRENT.md) -> FAIL HOOKS_SHADOWED_OR_SILENT.
    now = time.time()
    stale_ts = now - 3600.0
    traces_path = ops_dir / "cognitive_traces.jsonl"
    traces_path.write_text(json.dumps({"ts": stale_ts, "event": "turn"}) + "\n", encoding="utf-8")
    current_md = ops_dir / "CURRENT.md"
    current_md.write_text("# Current\n", encoding="utf-8")
    os.utime(current_md, (now, now))

    stale_status, stale_detail = _check_hook_liveness(repo_dir, plugins_dir, [])
    assert stale_status == "FAIL"
    assert "HOOKS_SHADOWED_OR_SILENT" in stale_detail
    assert "fractalpus doctor --fix" in stale_detail

    # Fresh trace -> PASS.
    traces_path.write_text(json.dumps({"ts": now, "event": "turn"}) + "\n", encoding="utf-8")
    fresh_status, _fresh_detail = _check_hook_liveness(repo_dir, plugins_dir, [])
    assert fresh_status == "PASS"

    # 3. Shadow plugin present -> _run_doctor_checks fails closed with HOOKS_SHADOWED_OR_SILENT.
    _make_plugin(plugins_dir / ".fractalpus.prev_known_good", name="fractalpus", version="1.0.0")
    res_before = _run_doctor_checks(repo_dir, plugins_dir)
    checks_before = {c["name"]: c for c in res_before["checks"]}
    assert checks_before["plugin_conflicts"]["status"] == "FAIL"
    assert checks_before["hook_liveness"]["status"] == "FAIL"
    assert "HOOKS_SHADOWED_OR_SILENT" in checks_before["hook_liveness"]["detail"]

    # 4. doctor --fix evicts shadow plugin and heals both checks to PASS.
    args = argparse.Namespace(
        repo=str(repo_dir),
        plugins_dir=str(plugins_dir),
        fix=True,
        json=True,
        out="",
    )
    cmd_doctor(args)
    out = capsys.readouterr().out
    payload = json.loads(out)
    checks_after = {c["name"]: c for c in payload["checks"]}
    assert checks_after["plugin_conflicts"]["status"] == "PASS"
    assert checks_after["hook_liveness"]["status"] == "PASS"
    assert {p.name for p in plugins_dir.iterdir()} == {"fractalpus"}
