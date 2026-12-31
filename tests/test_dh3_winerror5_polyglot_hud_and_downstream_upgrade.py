"""Regression tests for WinError 5 retries, lock normalization, debris cleanup, polyglot HUD, and downstream upgrades."""

from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bus.retire_cells import telemetry as retire_telemetry
from fractalpus.doctor_cells import locks as doctor_locks
from fractalpus.fs_atomic import (
    atomic_replace_with_retry,
    atomic_write_json,
    normalize_lock_path,
)
from fractalpus.local_self_upgrade import (
    is_fractalpus_source_checkout,
    run_local_self_upgrade,
)
from fractalpus.rsi.organism_hud import (
    _collect_release_version,
    collect_organism_hud,
)
from fractalpus.storage_io import ProcessFileLock, file_lock
from fractalpus.upgrade_cells.downstream_auto_upgrade import (
    sync_ops_lockfile_version,
)
from fractalpus.upgrade_cells.local_main_sync import sync_ops_lockfile
from fractalpus.vitals.live_hud_receipt_generator import (
    generate_depot_parity,
    refresh_live_hud_receipts,
)


def _make_winerror(winerror: int, message: str = "access denied") -> OSError:
    exc = PermissionError(message)
    exc.winerror = winerror  # type: ignore[attr-defined]
    return exc


def _run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
        timeout=15.0,
    )


def _init_git_repo(repo: Path) -> None:
    _run_git(repo, "init")
    _run_git(repo, "config", "user.email", "test@example.com")
    _run_git(repo, "config", "user.name", "Test User")


def test_transient_winerror5_retry_and_concurrent_writers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retry transient WinError 5/32 on os.replace and survive concurrent writers & locks."""
    stamp_path = tmp_path / ".ops" / "specialization" / ".speciation_amortize.json"
    real_replace = os.replace
    attempts = {"count": 0}

    def flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise _make_winerror(5, "WinError 5: Access is denied")
        if attempts["count"] == 2:
            raise _make_winerror(32, "WinError 32: Sharing violation")
        if attempts["count"] == 3:
            raise PermissionError("transient permission error")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)
    atomic_write_json(stamp_path, {"last_run_epoch": 123.0, "retires_since_run": 1})
    assert attempts["count"] == 4
    assert json.loads(stamp_path.read_text(encoding="utf-8")) == {
        "last_run_epoch": 123.0,
        "retires_since_run": 1,
    }

    # Verify direct atomic_replace_with_retry also recovers from WinError 5.
    src_file = tmp_path / "src.txt"
    dst_file = tmp_path / "dst.txt"
    src_file.write_text("ok", encoding="utf-8")
    attempts["count"] = 2  # trigger 1 more transient error then succeed
    atomic_replace_with_retry(src_file, dst_file, max_attempts=5, base_delay_s=0.001)
    assert dst_file.read_text(encoding="utf-8") == "ok"

    # Restore real os.replace for multi-thread stress.
    monkeypatch.setattr(os, "replace", real_replace)

    errors: list[BaseException] = []
    threads_count = 6
    iters_per_thread = 12

    def write_worker(tid: int) -> None:
        try:
            for i in range(iters_per_thread):
                atomic_write_json(
                    stamp_path,
                    {"worker": tid, "iter": i, "retires_since_run": i},
                )
        except Exception as exc:  # noqa: BLE001  # pragma: no cover - surfaced by assertion
            errors.append(exc)

    writers = [threading.Thread(target=write_worker, args=(t,)) for t in range(threads_count)]
    for t in writers:
        t.start()
    for t in writers:
        t.join(timeout=15.0)

    assert not errors, f"Concurrent atomic_write_json errors: {errors}"
    parsed = json.loads(stamp_path.read_text(encoding="utf-8"))
    assert "worker" in parsed and "iter" in parsed
    leftover_tmps = list(stamp_path.parent.glob("*.tmp"))
    assert leftover_tmps == [], f"Leftover temp files: {leftover_tmps}"

    # Verify retire_telemetry also updates .speciation_amortize.json cleanly without crashing.
    ops_dir = tmp_path / ".ops"
    retire_telemetry._run_amortized_speciation_and_evolve(
        repo_root=tmp_path,
        target_ops=ops_dir,
        retired_count=1,
        ctx={"force_speciation": False},
    )
    assert stamp_path.is_file()
    assert isinstance(json.loads(stamp_path.read_text(encoding="utf-8")), dict)

    # Verify ProcessFileLock / file_lock mutual exclusion under contention on squads.jsonl.lock.
    squads_lock_target = ops_dir / "squads.jsonl.lock"
    shared_state = {"value": 0}
    lock_errors: list[BaseException] = []

    def lock_worker() -> None:
        try:
            for _ in range(15):
                with file_lock(squads_lock_target, timeout_s=10.0) as held:
                    assert held.lock_path.name == "squads.jsonl.lock"
                    cur = shared_state["value"]
                    shared_state["value"] = cur + 1
        except Exception as exc:  # noqa: BLE001  # pragma: no cover - surfaced by assertion
            lock_errors.append(exc)

    lock_threads = [threading.Thread(target=lock_worker) for _ in range(5)]
    for t in lock_threads:
        t.start()
    for t in lock_threads:
        t.join(timeout=20.0)

    assert not lock_errors, f"Concurrent file_lock errors: {lock_errors}"
    assert shared_state["value"] == 75
    assert not squads_lock_target.exists()
    assert not (ops_dir / "squads.jsonl.lock.lock").exists()

    # Verify ProcessFileLock recovers when os.open raises transient WinError 5 once.
    real_open = os.open
    open_calls = {"count": 0}

    def flaky_open(path: str, flags: int, mode: int = 0o777) -> int:
        if path.endswith("squads.jsonl.lock") and open_calls["count"] == 0:
            open_calls["count"] += 1
            raise _make_winerror(5, "WinError 5 during lock acquire")
        return real_open(path, flags, mode)

    monkeypatch.setattr(os, "open", flaky_open)
    lock = ProcessFileLock(squads_lock_target, timeout_s=5.0)
    with lock:
        assert squads_lock_target.is_file()
    assert open_calls["count"] == 1
    assert not squads_lock_target.exists()


@pytest.mark.parametrize(
    ("raw_name", "expected_name"),
    [
        ("foo.lock", "foo.lock"),
        ("staleness.lock", "staleness.lock"),
        (".capability_ledger.jsonl.lock", ".capability_ledger.jsonl.lock"),
        (".trajectory_wal.jsonl.lock", ".trajectory_wal.jsonl.lock"),
        ("UPPER.LOCK", "UPPER.LOCK"),
        ("squads.jsonl", "squads.jsonl.lock"),
        ("foo", "foo.lock"),
    ],
)
def test_normalize_lock_path_and_file_lock_prevent_double_lock(
    tmp_path: Path,
    raw_name: str,
    expected_name: str,
) -> None:
    """Lock path normalization never creates ``*.lock.lock`` files."""
    normalized = normalize_lock_path(tmp_path / raw_name)
    assert normalized.name == expected_name
    assert not normalized.name.lower().endswith(".lock.lock")

    with file_lock(tmp_path / raw_name, timeout_s=5.0) as held:
        assert held.lock_path.name == expected_name
        assert held.lock_path.is_file()
        assert not (tmp_path / f"{expected_name}.lock").exists()
    assert not held.lock_path.exists()


def test_doctor_recursive_pip_debris_and_double_lock_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Detect and --fix recursive ~* pip debris inside fractalpus/ and *.lock.lock in .ops/."""
    site_pkgs = tmp_path / "site-packages"
    pkg_dir = site_pkgs / "fractalpus"
    repo_root = tmp_path / "repo"
    ops_dir = repo_root / ".ops"

    debris_dirs = [
        site_pkgs / "~-fractalpus-5.21.5.dist-info",
        site_pkgs / "~~ractalpus-5.21.5.dist-info",
        pkg_dir / "~%lugin_root",
        pkg_dir / "~~topilot",
        pkg_dir / "board_cells" / "~-rk_market",
    ]
    normal_dirs = [
        pkg_dir / "plugin_root",
        pkg_dir / "autopilot",
        pkg_dir / "board_cells",
        site_pkgs / "~user",
    ]
    for d in debris_dirs + normal_dirs:
        d.mkdir(parents=True, exist_ok=True)
        (d / "marker.txt").write_text("x", encoding="utf-8")

    double_locks = [
        ops_dir / "staleness.lock.lock",
        ops_dir / "routing" / ".capability_ledger.jsonl.lock.lock",
    ]
    normal_lock = ops_dir / "staleness.lock"
    for lf in [*double_locks, normal_lock]:
        lf.parent.mkdir(parents=True, exist_ok=True)
        lf.write_text("1234:0\n", encoding="utf-8")

    monkeypatch.setattr(doctor_locks, "_site_packages_dirs", lambda _plugins_dir=None: [site_pkgs])

    # Dry-run detection.
    report_warn = doctor_locks._check_lock_pip_debris(
        repo_root,
        {"plugins_dir": site_pkgs, "apply_fix": False},
    )
    assert report_warn["status"] == "warn"
    assert report_warn["fixable"] is True
    reported_debris = {Path(p).resolve() for p in report_warn["evidence"]["debris"]}
    for d in debris_dirs:
        assert d.resolve() in reported_debris
    for d in normal_dirs:
        assert d.resolve() not in reported_debris

    reported_locks = {Path(p).resolve() for p in report_warn["evidence"]["double_lock_debris"]}
    for lf in double_locks:
        assert lf.resolve() in reported_locks
    assert normal_lock.resolve() not in reported_locks

    # Fix mode removes all debris and leaves normal dirs & single .lock untouched.
    report_fixed = doctor_locks._check_lock_pip_debris(
        repo_root,
        {"plugins_dir": site_pkgs, "apply_fix": True},
    )
    assert report_fixed["status"] == "fixed"
    assert report_fixed["fixed"] is True
    for d in debris_dirs:
        assert not d.exists(), f"Expected debris dir removed: {d}"
    for d in normal_dirs:
        assert d.is_dir(), f"Normal dir should not be removed: {d}"
    for lf in double_locks:
        assert not lf.exists(), f"Expected double lock removed: {lf}"
    assert normal_lock.is_file(), "Normal single .lock file must be preserved"

    # Re-scan reports ok.
    report_ok = doctor_locks._check_lock_pip_debris(
        repo_root,
        {"plugins_dir": site_pkgs, "apply_fix": False},
    )
    assert report_ok["status"] == "ok"


def test_polyglot_hud_release_version_and_receipt_generator(tmp_path: Path) -> None:
    """Resolve version across Cargo.toml, package.json, lockfile, git tags, and empty repos."""
    # 1. Rust Cargo.toml
    rust_repo = tmp_path / "rust_app"
    rust_repo.mkdir()
    (rust_repo / "Cargo.toml").write_text(
        '[package]\nname = "demo"\nversion = "0.7.3"\n',
        encoding="utf-8",
    )
    rust_ver = _collect_release_version(rust_repo)
    assert rust_ver == {"status": "ok", "version": "0.7.3", "source_path": "Cargo.toml"}
    assert generate_depot_parity(rust_repo)["in_parity"] is True

    # 2. TypeScript package.json
    ts_repo = tmp_path / "ts_app"
    ts_repo.mkdir()
    (ts_repo / "package.json").write_text(
        json.dumps({"name": "web-app", "version": "2.4.1"}),
        encoding="utf-8",
    )
    ts_ver = _collect_release_version(ts_repo)
    assert ts_ver == {"status": "ok", "version": "2.4.1", "source_path": "package.json"}
    assert generate_depot_parity(ts_repo)["in_parity"] is True

    # 3. .ops/fractalpus.lock.json fallback
    lock_repo = tmp_path / "lock_app"
    (lock_repo / ".ops").mkdir(parents=True)
    (lock_repo / ".ops" / "fractalpus.lock.json").write_text(
        json.dumps({"installed_version": "5.21.5"}),
        encoding="utf-8",
    )
    lock_ver = _collect_release_version(lock_repo)
    assert lock_ver == {
        "status": "ok",
        "version": "5.21.5",
        "source_path": ".ops/fractalpus.lock.json",
    }

    # 4. Git tag-only repo
    tag_repo = tmp_path / "tag_app"
    tag_repo.mkdir()
    _init_git_repo(tag_repo)
    (tag_repo / "README.md").write_text("hello\n", encoding="utf-8")
    _run_git(tag_repo, "add", "README.md")
    _run_git(tag_repo, "commit", "-m", "init")
    _run_git(tag_repo, "tag", "v1.9.0")
    tag_ver = _collect_release_version(tag_repo)
    assert tag_ver["status"] == "ok"
    assert tag_ver["version"] == "v1.9.0"
    assert tag_ver["source_path"] == "git:describe"

    # 5. Completely manifest-less empty repo -> graceful "ok" / "n/a" (not unavailable).
    empty_repo = tmp_path / "empty_app"
    empty_repo.mkdir()
    empty_ver = _collect_release_version(empty_repo)
    assert empty_ver == {"status": "ok", "version": "n/a", "source_path": "n/a"}

    snapshot = collect_organism_hud(empty_repo)
    assert snapshot.release_version["status"] == "ok"
    assert snapshot.release_version["version"] == "n/a"

    refreshed = refresh_live_hud_receipts(empty_repo)
    assert refreshed["ok"] is True
    assert refreshed["unavailable_count"] == 0
    assert "release_version" not in refreshed["unavailable_cells"]
    assert refreshed["snapshot"]["release_version"]["version"] == "n/a"

    # Mismatched pyproject.toml + plugin.json still flags parity drift.
    drift_repo = tmp_path / "drift_app"
    drift_repo.mkdir()
    (drift_repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "1.0.0"\n',
        encoding="utf-8",
    )
    (drift_repo / "plugin.json").write_text(
        json.dumps({"name": "demo", "version": "1.0.1"}),
        encoding="utf-8",
    )
    assert generate_depot_parity(drift_repo)["in_parity"] is False


def test_downstream_dirty_tree_upgrade_and_lockfile_parity_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dirty downstream consumer repos never fail with dirty_checkout or 0.0.0 and sync lockfile."""
    consumer = tmp_path / "my-downstream-app"
    (consumer / ".ops").mkdir(parents=True)
    _init_git_repo(consumer)
    (consumer / "package.json").write_text(
        json.dumps({"name": "my-downstream-app", "version": "0.1.0"}),
        encoding="utf-8",
    )
    _run_git(consumer, "add", "package.json")
    _run_git(consumer, "commit", "-m", "initial commit")
    # Make working tree dirty with uncommitted application changes.
    (consumer / "app.ts").write_text("export const dirty = true;\n", encoding="utf-8")

    lock_path = consumer / ".ops" / "fractalpus.lock.json"
    lock_path.write_text(
        json.dumps({"schema_version": "1.0", "installed_version": "5.21.3", "custom": "keep"}),
        encoding="utf-8",
    )

    mock_plugins_dir = tmp_path / "plugins"
    (mock_plugins_dir / "fractalpus").mkdir(parents=True)
    (mock_plugins_dir / "fractalpus" / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "5.21.5"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "fractalpus.local_self_upgrade._default_plugins_dir",
        lambda: mock_plugins_dir,
    )

    assert is_fractalpus_source_checkout(consumer) is False

    result: dict[str, Any] = run_local_self_upgrade(
        repo_root=consumer,
        plugins_dir=mock_plugins_dir,
        require_main=True,
        dry_run=False,
    )
    assert result["ok"] is True
    assert result["is_source_checkout"] is False
    assert result["skipped"] is True
    assert result["dirty_checkout"] is False
    assert result["consumer_dirty"] is True
    assert result["version"] == "5.21.5"
    assert result["version"] != "0.0.0"
    assert result["lockfile_sync"]["ok"] is True
    assert result["lockfile_sync"]["updated"] is True

    synced_lock = json.loads(lock_path.read_text(encoding="utf-8"))
    assert synced_lock["installed_version"] == "5.21.5"
    assert synced_lock["previous_version"] == "5.21.3"
    assert synced_lock["custom"] == "keep"

    # Verify sync_ops_lockfile and sync_ops_lockfile_version stay in parity.
    parity_a = sync_ops_lockfile(consumer, installed_version="5.22.0")
    assert parity_a["ok"] is True
    assert json.loads(lock_path.read_text(encoding="utf-8"))["installed_version"] == "5.22.0"

    parity_b = sync_ops_lockfile_version(consumer, "5.22.1")
    assert parity_b["ok"] is True
    updated_b = json.loads(lock_path.read_text(encoding="utf-8"))
    assert updated_b["installed_version"] == "5.22.1"
    assert updated_b["version"] == "5.22.1"
    assert updated_b["plugin_version"] == "5.22.1"
    assert updated_b["custom"] == "keep"
