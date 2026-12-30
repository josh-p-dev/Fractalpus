"""Behavioral tests for atomic Windows auto-upgrade, lockfile sync, and live capability probes."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fractalpus.capability_discovery import (
    probe_environment,
    resolve_repo_config_version,
)
from fractalpus.upgrade_cells.dirty_install_healer import reconcile_ops_lockfile
from fractalpus.upgrade_cells.downstream_auto_upgrade import (
    acquire_lock,
    get_installed_version,
    run_downstream_auto_upgrade,
    sync_ops_lockfile_version,
    verify_live_install_health,
)


def _write_ops_lockfile(repo_root: Path, installed_version: str) -> Path:
    ops_dir = repo_root / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    lock_path = ops_dir / "fractalpus.lock.json"
    lock_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "installed_version": installed_version,
                "repo": "example/downstream-app",
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return lock_path


def test_sync_ops_lockfile_version_updates_stale_version_atomically(tmp_path: Path) -> None:
    lock_path = _write_ops_lockfile(tmp_path, "5.9.1")

    res = sync_ops_lockfile_version(tmp_path, "5.11.0")

    assert res["ok"] is True
    assert res["present"] is True
    assert res["updated"] is True
    assert res["old_version"] == "5.9.1"
    assert res["installed_version"] == "5.11.0"
    assert res["updated_utc"]

    updated = json.loads(lock_path.read_text(encoding="utf-8"))
    assert updated["installed_version"] == "5.11.0"
    assert updated["updated_utc"] == res["updated_utc"]
    assert updated["updated_at"] == res["updated_utc"]
    # No leftover temp files in .ops
    leftovers = [p.name for p in (tmp_path / ".ops").iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_sync_ops_lockfile_version_noop_when_already_current(tmp_path: Path) -> None:
    lock_path = _write_ops_lockfile(tmp_path, "5.11.0")
    before = lock_path.read_text(encoding="utf-8")

    res = sync_ops_lockfile_version(tmp_path, "v5.11.0")

    assert res["ok"] is True
    assert res["present"] is True
    assert res["updated"] is False
    assert lock_path.read_text(encoding="utf-8") == before


def test_reconcile_ops_lockfile_updates_downstream_without_receipt(tmp_path: Path) -> None:
    lock_path = _write_ops_lockfile(tmp_path, "5.9.5")

    res = reconcile_ops_lockfile(
        tmp_path,
        plugins_dir=tmp_path / "nonexistent-plugins-dir",
        installed_version="5.11.0",
    )

    assert res["ok"] is True
    after = json.loads(lock_path.read_text(encoding="utf-8"))
    assert after["installed_version"] == "5.11.0"


def test_acquire_lock_blocks_concurrent_holder_and_releases_cleanly(tmp_path: Path) -> None:
    lock_path = tmp_path / "upgrade.lock"

    with acquire_lock(lock_path) as first:
        assert first is True
        assert lock_path.is_file()
        with acquire_lock(lock_path) as second:
            assert second is False

    assert not lock_path.exists()
    with acquire_lock(lock_path) as third:
        assert third is True
    assert not lock_path.exists()


def test_staged_upgrade_with_concurrent_live_health_probes(tmp_path: Path) -> None:
    repo_root = tmp_path / "downstream-repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    lock_path = _write_ops_lockfile(repo_root, "5.9.1")
    state_dir = tmp_path / "state"

    staged_wheel = tmp_path / "fractalpus-5.11.0-py3-none-any.whl"
    staged_wheel.write_bytes(b"simulated-wheel-payload-5.11.0")
    wheel_sha = hashlib.sha256(staged_wheel.read_bytes()).hexdigest()

    def fake_fetch(*, github_repo: str = "", etag: str = "") -> dict[str, object]:
        return {
            "ok": True,
            "not_modified": False,
            "etag": '"etag-5110"',
            "version": "5.11.0",
            "tag": "v5.11.0",
            "wheel_url": "https://example.invalid/fractalpus-5.11.0-py3-none-any.whl",
            "wheel_sha256": wheel_sha,
            "wheel_sha256_verified": True,
        }

    def fake_upgrade_runner(
        target_ref: str,
        *,
        repo_root: Path | None = None,
    ) -> dict[str, object]:
        # Simulate staged swap window while concurrent probes run.
        time.sleep(0.15)
        return {
            "ok": True,
            "installed_version": "5.11.0",
            "canary_ok": True,
            "wheel_sha256": wheel_sha,
            "wheel_sha256_verified": True,
            "error": "",
        }

    def run_upgrade() -> dict[str, object]:
        return run_downstream_auto_upgrade(
            repo_root,
            state_dir=state_dir,
            force=True,
            installed_version="5.9.1",
            fetch_fn=fake_fetch,
            upgrade_runner=fake_upgrade_runner,
            pre_swap_canary=lambda: {"ok": True, "canary_ok": True, "version": "5.11.0", "error": ""},
            staged_wheel_path=staged_wheel,
            expected_wheel_sha256=wheel_sha,
        )

    def run_probe() -> dict[str, object]:
        return verify_live_install_health(python_executable=sys.executable, timeout=15.0)

    with ThreadPoolExecutor(max_workers=4) as pool:
        upgrade_future = pool.submit(run_upgrade)
        probe_futures = [pool.submit(run_probe) for _ in range(3)]
        upgrade_res = upgrade_future.result(timeout=30)
        probe_results = [f.result(timeout=30) for f in probe_futures]

    for probe in probe_results:
        assert probe["ok"] is True, f"Probe failed mid-upgrade: {probe}"
        assert probe["import_ok"] is True
        assert probe["cli_ok"] is True
        assert "CommandNotFoundException" not in probe.get("error", "")
        assert "ModuleNotFoundError" not in probe.get("error", "")

    assert upgrade_res["status"] in ("upgraded", "metadata_sync_only"), (
        f"Unexpected upgrade result: {upgrade_res}"
    )
    assert upgrade_res["lockfile_sync"]["ok"] is True
    assert upgrade_res["lockfile_sync"]["updated"] is True
    updated_lock = json.loads(lock_path.read_text(encoding="utf-8"))
    assert updated_lock["installed_version"] == "5.11.0"


def test_capability_discovery_lockfile_version_and_probe_environment(tmp_path: Path) -> None:
    _write_ops_lockfile(tmp_path, "5.11.0")

    cfg_ver = resolve_repo_config_version(tmp_path)
    assert cfg_ver["lock_version"] == "5.11.0"

    env_probe = probe_environment(repo_root=tmp_path)
    assert isinstance(env_probe, dict)
    assert env_probe.get("repo_config_version", {}).get("lock_version") == "5.11.0"


def test_cli_capabilities_verify_live_json_succeeds(tmp_path: Path) -> None:
    wt_root = Path(__file__).resolve().parents[1]
    installed_ver = get_installed_version()
    _write_ops_lockfile(tmp_path, installed_ver)
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{wt_root}{os.pathsep}{existing}" if existing else str(wt_root)

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "capabilities",
            "--verify-live",
            "--json",
            "--repo",
            str(tmp_path),
        ],
        cwd=str(wt_root),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    payload = json.loads(proc.stdout)
    assert isinstance(payload, dict)
    if proc.returncode != 0:
        assert proc.returncode == 1, f"stderr={proc.stderr[:500]}"
        assert payload.get("stale_checkout_detected") is True, (
            f"Unexpected non-zero exit without stale_checkout_detected: {payload}"
        )
