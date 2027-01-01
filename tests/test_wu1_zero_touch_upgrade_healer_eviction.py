"""Behavioral tests for WU-1 (#7305): zero-touch auto-upgrade healer, eviction & canary rollback."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

from fractalpus.upgrade_cells.canary_rollback import (
    RELEASE_ASSET_VERIFIER_DEPOT_URI,
    create_install_backup,
    restore_install_backup,
    run_five_point_canary,
    run_release_asset_verifier_three_gear,
)
from fractalpus.upgrade_cells.dirty_install_healer import (
    run_zero_touch_convergence_cycle,
    sweep_stale_tilde_temp_dirs,
)
from fractalpus.upgrade_cells.shadow_eviction import (
    evict_shadow_plugin_dirs_resilient,
    is_shadow_eviction_converged,
)
from fractalpus.upgrade_cells.stale_egg_info_eviction import (
    evict_stale_untracked_egg_info_dirs,
    is_stale_egg_info_converged,
)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_shadow_eviction_and_convergence_idempotent(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    live = plugins_dir / "fractalpus"
    shadow = plugins_dir / "fractalpus.staging"
    live.mkdir(parents=True)
    shadow.mkdir(parents=True)
    (live / "plugin.json").write_text('{"name":"fractalpus"}\n', encoding="utf-8")
    (shadow / "plugin.json").write_text('{"name":"fractalpus"}\n', encoding="utf-8")

    before = is_shadow_eviction_converged(plugins_dir)
    assert before["converged"] is False
    assert "fractalpus.staging" in before["remaining"]

    res1 = evict_shadow_plugin_dirs_resilient(plugins_dir)
    assert res1["ok"] is True
    assert res1["degraded"] is False
    assert live.is_dir()
    assert not shadow.exists()

    after = is_shadow_eviction_converged(plugins_dir)
    assert after["converged"] is True
    assert after["remaining"] == []

    # Idempotent second run
    res2 = evict_shadow_plugin_dirs_resilient(plugins_dir)
    assert res2["ok"] is True
    assert res2["evicted"] == []


def test_stale_egg_info_eviction_in_real_git_repo(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)

    untracked_egg = repo / "fractalpus.egg-info"
    untracked_egg.mkdir()
    (untracked_egg / "PKG-INFO").write_text("Name: fractalpus\n", encoding="utf-8")

    assert is_stale_egg_info_converged(repo)["converged"] is False

    res1 = evict_stale_untracked_egg_info_dirs(repo)
    assert res1["ok"] is True
    assert len(res1["evicted"]) == 1
    assert not untracked_egg.exists()

    assert is_stale_egg_info_converged(repo)["converged"] is True

    # Idempotent second run
    res2 = evict_stale_untracked_egg_info_dirs(repo)
    assert res2["ok"] is True
    assert res2["evicted"] == []


def test_zero_touch_convergence_cycle_sweeps_tilde_and_shadows(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    egg = repo / "old.egg-info"
    egg.mkdir()
    (egg / "PKG-INFO").write_text("Name: fractalpus\n", encoding="utf-8")

    plugins_dir = tmp_path / "plugins"
    live = plugins_dir / "fractalpus"
    live.mkdir(parents=True)
    (live / "plugin.json").write_text('{"name":"fractalpus"}\n', encoding="utf-8")
    stale_tilde = live / "~temp-upgrade"
    stale_tilde.mkdir()
    shadow = plugins_dir / "fractalpus.staging"
    shadow.mkdir()

    res = run_zero_touch_convergence_cycle(repo, plugins_dir)
    assert res["ok"] is True
    assert res["converged"] is True
    assert not egg.exists()
    assert not stale_tilde.exists()
    assert not shadow.exists()
    assert live.is_dir()

    # Tilde sweep helper is independently idempotent
    sweep2 = sweep_stale_tilde_temp_dirs(live)
    assert sweep2["ok"] is True
    assert sweep2["removed_count"] == 0


def test_backup_restore_and_five_point_canary(tmp_path: Path) -> None:
    state_root = tmp_path / ".fractalpus-plugin-state"
    plugins_dir = tmp_path / "plugins"
    live = plugins_dir / "fractalpus"
    backup = state_root / "backups" / "fractalpus.prev"
    live.mkdir(parents=True)
    (live / "marker.txt").write_text("good-v1\n", encoding="utf-8")

    bkp_res = create_install_backup(live, backup)
    assert bkp_res["ok"] is True
    assert bkp_res["file_count"] == 1

    # Simulate broken upgrade
    (live / "marker.txt").write_text("broken-v2\n", encoding="utf-8")
    canary_fail = run_five_point_canary(
        probes={
            "doctor": lambda: {"ok": True},
            "cli_version": lambda: {"ok": True},
            "mcp_handshake": lambda: {"ok": False, "error": "boom"},
            "hook_dry_run": lambda: {"ok": True},
            "bus_status": lambda: {"ok": True},
        }
    )
    assert canary_fail["ok"] is False
    assert canary_fail["failed_probes"] == ["mcp_handshake"]

    rb_res = restore_install_backup(backup, live)
    assert rb_res["ok"] is True
    assert (live / "marker.txt").read_text(encoding="utf-8") == "good-v1\n"


def test_release_asset_verifier_three_gear_hooks(tmp_path: Path) -> None:
    asset = tmp_path / "fractalpus-test.whl"
    asset.write_bytes(b"wheel-content-wu1")
    digest = _sha256_file(asset)
    sums_text = f"{digest}  {asset.name}\n"

    # Valid S0 with no S1/S2 configured: no fake local-Jev claim, S2 not needed
    ok_res = run_release_asset_verifier_three_gear([asset], sums_text)
    assert ok_res["ok"] is True
    assert ok_res["depot_uri"] == RELEASE_ASSET_VERIFIER_DEPOT_URI
    assert ok_res["s0"]["ok"] is True
    assert ok_res["s1"]["invoked"] is False
    assert ok_res["s1"]["status"] == "not_configured"
    assert ok_res["s2"]["invoked"] is False

    # Tampered/wrong checksum triggers S1 gate and S2 healing fallback hook
    s1_seen: list[bool] = []
    s2_seen: list[str] = []

    def _fake_s1(s0: dict) -> dict:
        s1_seen.append(bool(s0["ok"]))
        return {"proceed": False, "escalate_s2": True, "status": "escalate"}

    def _fake_s2(ctx: dict) -> dict:
        s2_seen.append(str(ctx["depot_uri"]))
        return {"ok": True, "action": "rollback_recommended"}

    bad_sums = f"{'0' * 64}  {asset.name}\n"
    fail_res = run_release_asset_verifier_three_gear(
        [asset],
        bad_sums,
        s1_gate_fn=_fake_s1,
        s2_heal_fn=_fake_s2,
    )
    assert fail_res["ok"] is False
    assert fail_res["s0"]["ok"] is False
    assert fail_res["s1"]["invoked"] is True
    assert fail_res["s2"]["invoked"] is True
    assert s1_seen == [False]
    assert s2_seen == [RELEASE_ASSET_VERIFIER_DEPOT_URI]
