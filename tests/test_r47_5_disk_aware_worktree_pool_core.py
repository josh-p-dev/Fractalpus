"""Comprehensive behavioral & real-git tests for R47.5 disk-aware worktree pool."""

from __future__ import annotations

import argparse
from collections import namedtuple
import ctypes
import json
from pathlib import Path
import subprocess
import types
from typing import Any

import pytest

import fractalpus.bus as bus_mod
import fractalpus.infra as infra_mod
from fractalpus.infra import card_hints, volume_pool
from fractalpus.infra.card_hints import (
    CARD_HINTS_PATH_ENV,
    lookup_card_hint,
    prune_card_hints,
    register_card_hint,
    resolve_card_hints_path,
)
from fractalpus.infra.volume_pool import (
    DEFAULT_SPILLOVER_HEADROOM_GB,
    POOL_ROOT_OVERRIDE_ENV,
    SCHEMA_VERSION,
    SPILLOVER_HEADROOM_ENV,
    VolumeInfo,
    build_pool_paths,
    discover_local_volumes,
    select_best_volume,
)

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])
_GB = 1024 ** 3


def _make_volume(
    root: str,
    *,
    free_gb: float,
    total_gb: float = 256.0,
    writable_base: str | None = None,
    device_id: str | None = None,
    filesystem: str = "ntfs",
    is_local_fixed: bool = True,
    is_writable: bool = True,
) -> VolumeInfo:
    total_bytes = int(total_gb * _GB)
    free_bytes = int(free_gb * _GB)
    used_bytes = max(0, total_bytes - free_bytes)
    return VolumeInfo(
        root=root,
        writable_base=writable_base if writable_base is not None else root,
        total_bytes=total_bytes,
        used_bytes=used_bytes,
        free_bytes=free_bytes,
        free_gb=round(free_bytes / float(_GB), 3),
        device_id=device_id if device_id is not None else f"dev-{root}",
        filesystem=filesystem,
        is_local_fixed=is_local_fixed,
        is_writable=is_writable,
    )


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )


def _init_temp_repo(repo_dir: Path) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init")
    _git(repo_dir, "config", "user.name", "Fractalpus Test")
    _git(repo_dir, "config", "user.email", "test@fractalpus.local")
    (repo_dir / "README.md").write_text("# test repo\n", encoding="utf-8")
    _git(repo_dir, "add", "README.md")
    _git(repo_dir, "commit", "-m", "initial commit")
    return repo_dir


def _read_ledger_entries(repo_dir: Path) -> list[dict[str, Any]]:
    ledger_path = repo_dir / ".ops" / "capability_ledger.jsonl"
    if not ledger_path.is_file():
        return []
    entries: list[dict[str, Any]] = []
    for line in ledger_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        entries.append(json.loads(line))
    return entries


# ---------------------------------------------------------------------------
# 1. Multi-drive spillover simulation & volume discovery
# ---------------------------------------------------------------------------


class TestVolumeDiscoveryAndSpillover:
    @pytest.mark.parametrize("bad_root", ["C:pool", "c:", r"D:..\pool"])
    def test_drive_relative_pool_rejected_even_without_volume_discovery(self, bad_root: str) -> None:
        with pytest.raises(ValueError, match="drive-relative"):
            select_best_volume("D:/repo", volumes=[], env={POOL_ROOT_OVERRIDE_ENV: bad_root})
        with pytest.raises(ValueError, match="drive-relative"):
            select_best_volume("D:/repo", volumes=[], env={}, default_pool_root=bad_root)
        with pytest.raises(ValueError, match="drive-relative"):
            build_pool_paths("D:/repo", selected_base=bad_root, env={})

    @pytest.mark.parametrize("key", ["CARGO_TARGET_DIR", "BLOOD_CACHE_DIR"])
    def test_drive_relative_cache_override_rejected(self, key: str) -> None:
        with pytest.raises(ValueError, match="drive-relative"):
            build_pool_paths("D:/repo", selected_base="C:/pool", env={key: "C:cache"})

    def test_drive_relative_discovery_root_rejected_before_probe(self) -> None:
        with pytest.raises(ValueError, match="drive-relative"):
            discover_local_volumes(platform_name="unknown", extra_roots=["C:pool"])

    def test_drive_relative_writable_base_rejected_on_healthy_volume(self) -> None:
        volume = _make_volume("C:/", free_gb=100, writable_base="C:pool")
        with pytest.raises(ValueError, match="drive-relative"):
            select_best_volume("C:/repo", volumes=[volume], env={}, platform_name="win32")

    def test_windows_low_primary_spills_to_secondary(self) -> None:
        vols = [
            _make_volume("D:\\", free_gb=12.8, total_gb=256.0, device_id="win-d"),
            _make_volume("C:\\", free_gb=120.4, total_gb=512.0, device_id="win-c"),
        ]
        result = select_best_volume(
            "D:\\Fractalpus",
            volumes=vols,
            env={},
            platform_name="win32",
        )
        assert result["selected_volume"] == "C:\\"
        assert result["repo_volume"] == "D:\\"
        assert result["spilled_over"] is True
        assert result["reason"] == "headroom_spillover"
        assert result["source"] == "auto_spillover"
        assert result["schema_version"] == SCHEMA_VERSION
        assert result["headroom_gb"] == DEFAULT_SPILLOVER_HEADROOM_GB

    def test_linux_low_primary_spills_to_nvme_mount(self) -> None:
        vols = [
            _make_volume("/", free_gb=12.0, total_gb=100.0, filesystem="ext4", device_id="lin-root"),
            _make_volume(
                "/mnt/nvme",
                free_gb=120.0,
                total_gb=1000.0,
                filesystem="ext4",
                device_id="lin-nvme",
            ),
        ]
        result = select_best_volume(
            "/home" + "/dev/Fractalpus",
            volumes=vols,
            env={},
            platform_name="linux",
        )
        assert result["selected_volume"] == "/mnt/nvme"
        assert result["repo_volume"] == "/"
        assert result["spilled_over"] is True
        assert result["reason"] == "headroom_spillover"
        assert result["source"] == "auto_spillover"

    def test_healthy_primary_stays_on_primary(self) -> None:
        vols = [
            _make_volume("D:\\", free_gb=48.0, total_gb=256.0, device_id="win-d"),
            _make_volume("C:\\", free_gb=120.4, total_gb=512.0, device_id="win-c"),
        ]
        result = select_best_volume(
            "D:\\Fractalpus",
            volumes=vols,
            env={},
            platform_name="win32",
        )
        assert result["selected_volume"] == "D:\\"
        assert result["spilled_over"] is False
        assert result["reason"] == "primary_healthy"
        assert result["source"] == "primary"

    def test_pool_root_env_override_honored(self) -> None:
        vols = [
            _make_volume("D:\\", free_gb=12.8, total_gb=256.0, device_id="win-d"),
            _make_volume("C:\\", free_gb=120.4, total_gb=512.0, device_id="win-c"),
            _make_volume("E:\\", free_gb=40.0, total_gb=512.0, device_id="win-e"),
        ]
        custom_root = "E:\\custom-pool"
        result = select_best_volume(
            "D:\\Fractalpus",
            volumes=vols,
            env={POOL_ROOT_OVERRIDE_ENV: custom_root},
            platform_name="win32",
        )
        assert result["source"] == "env_override"
        assert result["reason"] == "env_override"
        assert result["selected_writable_base"] == custom_root
        assert result["selected_volume"] == "E:\\"
        assert result["spilled_over"] is True

    def test_spillover_headroom_env_override_honored(self) -> None:
        vols = [
            _make_volume("D:\\", free_gb=30.0, total_gb=256.0, device_id="win-d"),
            _make_volume("C:\\", free_gb=120.0, total_gb=512.0, device_id="win-c"),
        ]
        stay = select_best_volume(
            "D:\\Fractalpus",
            volumes=vols,
            env={},
            platform_name="win32",
        )
        assert stay["selected_volume"] == "D:\\"
        assert stay["spilled_over"] is False

        spill = select_best_volume(
            "D:\\Fractalpus",
            volumes=vols,
            env={SPILLOVER_HEADROOM_ENV: "40"},
            platform_name="win32",
        )
        assert spill["headroom_gb"] == 40.0
        assert spill["selected_volume"] == "C:\\"
        assert spill["spilled_over"] is True
        assert spill["reason"] == "headroom_spillover"

    def test_discover_local_volumes_linux_filters_pseudo_and_ro_and_sorts_desc(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_mounts = "\n".join(
            [
                "proc /proc proc rw,nosuid,nodev,noexec 0 0",
                "sysfs /sys sysfs rw,nosuid,nodev,noexec 0 0",
                "tmpfs /dev/shm tmpfs rw,nosuid,nodev 0 0",
                "overlay /var/lib/docker overlay rw 0 0",
                "/dev/loop0 /snap/core squashfs ro,nodev,relatime 0 0",
                "/dev/sdb1 /mnt/readonly ext4 ro,relatime 0 0",
                "server:/share /mnt/nfs nfs4 rw 0 0",
                "/dev/sda1 / ext4 rw,relatime 0 0",
                "/dev/nvme0n1p1 /mnt/nvme ext4 rw,relatime 0 0",
                "/dev/nvme1n1p1 /mnt/data xfs rw,relatime 0 0",
            ]
        )
        orig_read_text = Path.read_text

        def _fake_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
            if str(self).replace("\\", "/") == "/proc/mounts":
                return fake_mounts
            return orig_read_text(self, *args, **kwargs)

        free_map = {
            "/": 12 * _GB,
            "/mnt/nvme": 180 * _GB,
            "/mnt/data": 90 * _GB,
        }

        dev_ids = {"/": 1, "/mnt/nvme": 2, "/mnt/data": 3}
        monkeypatch.setattr(Path, "read_text", _fake_read_text)
        monkeypatch.setattr(
            volume_pool.os,
            "stat",
            lambda path, *args, **kwargs: types.SimpleNamespace(
                st_dev=dev_ids.get(str(path).replace("\\", "/"), hash(str(path)) & 0xFFFF)
            ),
        )

        def _fake_usage(path: str | Path) -> _DiskUsage:
            p = str(path)
            free = free_map.get(p, 1 * _GB)
            total = 250 * _GB
            return _DiskUsage(total=total, used=total - free, free=free)

        vols = discover_local_volumes(
            platform_name="linux",
            env={},
            disk_usage_fn=_fake_usage,
            probe_writable=False,
        )
        roots = [v.root for v in vols]
        assert roots == ["/mnt/nvme", "/mnt/data", "/"]
        assert vols[0].free_bytes > vols[1].free_bytes > vols[2].free_bytes
        for excluded in ("/proc", "/sys", "/var/lib/docker", "/snap/core", "/mnt/readonly", "/mnt/nfs"):
            assert excluded not in roots

    def test_discover_local_volumes_windows_excludes_non_fixed_and_sorts_desc(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # C(2), D(3), E(4 removable), F(5 network), G(6 cdrom)
        bitmask = (1 << 2) | (1 << 3) | (1 << 4) | (1 << 5) | (1 << 6)
        drive_types = {
            "C:\\": 3,  # DRIVE_FIXED
            "D:\\": 3,  # DRIVE_FIXED
            "E:\\": 2,  # DRIVE_REMOVABLE
            "F:\\": 4,  # DRIVE_REMOTE
            "G:\\": 5,  # DRIVE_CDROM
        }
        free_map = {
            "C:\\": 120 * _GB,
            "D:\\": 15 * _GB,
        }

        class _FakeKernel32:
            def GetLogicalDrives(self) -> int:
                return bitmask

            def GetDriveTypeW(self, root: str) -> int:
                return drive_types.get(root, 1)

        fake_windll = types.SimpleNamespace(kernel32=_FakeKernel32())
        dev_ids = {"C:\\": 10, "D:\\": 20}
        monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)
        monkeypatch.setattr(
            volume_pool.os,
            "stat",
            lambda path, *args, **kwargs: types.SimpleNamespace(
                st_dev=dev_ids.get(str(path), hash(str(path)) & 0xFFFF)
            ),
        )

        def _fake_usage(path: str | Path) -> _DiskUsage:
            free = free_map[str(path)]
            total = 256 * _GB
            return _DiskUsage(total=total, used=total - free, free=free)

        vols = discover_local_volumes(
            platform_name="win32",
            env={},
            disk_usage_fn=_fake_usage,
            probe_writable=False,
        )
        assert [v.root for v in vols] == ["C:\\", "D:\\"]
        assert vols[0].free_bytes > vols[1].free_bytes


# ---------------------------------------------------------------------------
# 2. Shared CARGO_TARGET_DIR, isolated per-worker blood.db, overrides, exports
# ---------------------------------------------------------------------------


class TestBuildPoolPaths:
    def test_shared_cargo_target_and_distinct_per_worker_blood_db(self) -> None:
        p1 = build_pool_paths(
            "D:\\Fractalpus",
            selected_base="C:\\",
            worker_id="worker-alpha",
            env={},
        )
        p2 = build_pool_paths(
            "D:\\Fractalpus",
            selected_base="C:\\",
            worker_id="worker-beta",
            env={},
        )
        assert p1["shared_cargo_target_dir"] == p2["shared_cargo_target_dir"]
        assert p1["blood_cache_dir"] == p2["blood_cache_dir"]
        assert p1["blood_db_path"] != p2["blood_db_path"]
        assert p1["worktree_path"] != p2["worktree_path"]
        assert p1["worktree_root"] == p2["worktree_root"]
        assert p1["blood_db_path"].endswith("workers\\worker-alpha\\blood.db")
        assert p2["blood_db_path"].endswith("workers\\worker-beta\\blood.db")

    def test_cargo_and_blood_env_overrides_and_shell_exports(self) -> None:
        custom_cargo = "/mnt/fast/cargo-target"
        custom_blood = "/mnt/fast/blood-cache"
        paths = build_pool_paths(
            "/home" + "/dev/Fractalpus",
            selected_base="/mnt/nvme",
            worker_id="lane-7",
            env={
                "CARGO_TARGET_DIR": custom_cargo,
                "BLOOD_CACHE_DIR": custom_blood,
            },
        )
        assert paths["shared_cargo_target_dir"] == custom_cargo
        assert paths["blood_cache_dir"] == custom_blood
        assert paths["blood_db_path"] == "/mnt/fast/blood-cache/workers/lane-7/blood.db"
        assert paths["env_vars"]["CARGO_TARGET_DIR"] == custom_cargo
        assert paths["env_vars"]["BLOOD_CACHE_DIR"] == custom_blood
        assert paths["env_vars"]["FRACTALPUS_BLOOD_DB"] == paths["blood_db_path"]

        ps_export = paths["shell_exports"]["powershell"]
        bash_export = paths["shell_exports"]["bash"]
        assert "$env:CARGO_TARGET_DIR" in ps_export
        assert "$env:BLOOD_CACHE_DIR" in ps_export
        assert "$env:FRACTALPUS_BLOOD_DB" in ps_export
        assert custom_cargo in ps_export
        assert "export CARGO_TARGET_DIR=" in bash_export
        assert "export BLOOD_CACHE_DIR=" in bash_export
        assert "export FRACTALPUS_BLOOD_DB=" in bash_export
        assert custom_blood in bash_export


# ---------------------------------------------------------------------------
# 3. Real temporary git repo integration + fail-closed safety rails
# ---------------------------------------------------------------------------


class TestRealGitWorktreePoolLifecycle:
    def test_provision_and_cleanup_clean_retired_worktree(self, tmp_path: Path) -> None:
        from fractalpus.bus import worktree_pool

        repo = _init_temp_repo(tmp_path / "demo-repo")
        pool_base = tmp_path / "pool-vol"
        pool_base.mkdir()
        ops_dir = repo / ".ops"
        env = {POOL_ROOT_OVERRIDE_ENV: str(pool_base)}

        prov = worktree_pool.provision_ephemeral_worktree(
            repo,
            slot="lane-clean",
            branch="feat/lane-clean",
            conversation_id="cid-clean-1",
            env=env,
            ops_dir=ops_dir,
        )
        wt_path = Path(prov["worktree_path"])
        assert wt_path.is_dir()
        assert (wt_path / "README.md").is_file()

        wt_list = _git(repo, "worktree", "list", "--porcelain").stdout
        assert wt_path.name in wt_list

        res = worktree_pool.cleanup_retired_lanes(
            repo,
            retired_cids=["cid-clean-1"],
            ops_dir=ops_dir,
        )
        assert res["ok"] is True
        assert res["dry_run"] is False
        assert res["pruned"] is True
        assert not wt_path.exists()
        assert len(res["removed_worktrees"]) == 1
        assert res["skipped_worktrees"] == []

        wt_list_after = _git(repo, "worktree", "list", "--porcelain").stdout
        assert wt_path.name not in wt_list_after

    def test_dirty_worktree_is_refused_fail_closed(self, tmp_path: Path) -> None:
        from fractalpus.bus import worktree_pool

        repo = _init_temp_repo(tmp_path / "demo-repo")
        pool_base = tmp_path / "pool-vol"
        pool_base.mkdir()
        ops_dir = repo / ".ops"
        env = {POOL_ROOT_OVERRIDE_ENV: str(pool_base)}

        prov = worktree_pool.provision_ephemeral_worktree(
            repo,
            slot="lane-dirty",
            branch="feat/lane-dirty",
            conversation_id="cid-dirty-1",
            env=env,
            ops_dir=ops_dir,
        )
        wt_path = Path(prov["worktree_path"])
        dirty_file = wt_path / "uncommitted.txt"
        dirty_file.write_text("keep me safe\n", encoding="utf-8")

        res = worktree_pool.cleanup_retired_lanes(
            repo,
            retired_cids=["cid-dirty-1"],
            ops_dir=ops_dir,
        )
        assert wt_path.is_dir()
        assert dirty_file.is_file()
        assert len(res["skipped_worktrees"]) == 1
        assert res["removed_worktrees"] == []

    def test_main_repo_root_is_refused_even_if_referenced(self, tmp_path: Path) -> None:
        from fractalpus.bus import worktree_pool

        repo = _init_temp_repo(tmp_path / "main-repo")
        ops_dir = repo / ".ops"

        worktree_pool.register_pool_worktree(
            repo,
            slot="accidental-main",
            conversation_id="cid-main",
            worktree_path=repo,
            branch="main",
            ops_dir=ops_dir,
        )

        res = worktree_pool.cleanup_retired_lanes(
            repo,
            retired_cids=["cid-main"],
            cards=[{"conversation_id": "cid-main", "worktree_path": str(repo)}],
            ops_dir=ops_dir,
        )
        assert repo.is_dir()
        assert (repo / "README.md").is_file()
        assert res["removed_worktrees"] == []
        assert len(res["skipped_worktrees"]) >= 1

    def test_worker_db_cleanup_requires_successful_removal_and_preserves_peers(
        self, tmp_path: Path
    ) -> None:
        from fractalpus.bus import worktree_pool

        repo = _init_temp_repo(tmp_path / "blood-repo")
        pool_base = tmp_path / "pool"
        pool_base.mkdir()
        prov = worktree_pool.provision_ephemeral_worktree(
            repo,
            slot="slot-used",
            branch="feat/used",
            conversation_id="cid-used",
            env={POOL_ROOT_OVERRIDE_ENV: str(pool_base)},
        )
        wt = Path(prov["worktree_path"])
        db = Path(prov["plan"]["blood_db_path"])
        peer_db = db.parent.parent / "cid-peer" / "blood.db"
        for path in (db, peer_db):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"preserve")
        _git(repo, "worktree", "lock", str(wt))

        def run_git_only(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            assert cmd[0] == "git" and "prune" not in cmd
            return subprocess.run(cmd, capture_output=True, text=True, check=False)

        refused = worktree_pool.cleanup_retired_lanes(
            repo, retired_cids=["cid-used"], run_cmd=run_git_only,
        )
        assert not refused["removed_worktrees"]
        assert not refused["blood_cache_pruned"]
        assert wt.is_dir()
        assert db.read_bytes() == b"preserve"

        _git(repo, "worktree", "unlock", str(wt))
        retired = worktree_pool.cleanup_retired_lanes(
            repo, retired_cids=["cid-used"], run_cmd=run_git_only,
        )
        assert retired["blood_cache_pruned"]
        assert not wt.exists()
        assert not db.exists()
        assert peer_db.read_bytes() == b"preserve"


# ---------------------------------------------------------------------------
# 4. card_hints atomic CRUD, 2,000-entry FIFO bound, env & OS defaults
# ---------------------------------------------------------------------------


class TestCardHints:
    def test_register_lookup_prune_and_no_repo_shifts_writes(self, tmp_path: Path) -> None:
        fake_repo = tmp_path / "repo"
        shifts_dir = fake_repo / ".ops" / "shifts"
        hints_file = tmp_path / "external-cache" / "card_hints.json"

        path = register_card_hint(
            conversation_id="cid-42",
            card_path=shifts_dir / "cid-42.json",
            level="L3",
            role="worker",
            shifts_dir=shifts_dir,
            workspace_root=fake_repo,
            hints_path=hints_file,
        )
        assert path == hints_file
        assert hints_file.is_file()
        assert not shifts_dir.exists()

        hit = lookup_card_hint("cid-42", hints_path=hints_file)
        assert hit is not None
        assert hit["conversation_id"] == "cid-42"
        assert hit["level"] == "L3"
        assert hit["role"] == "worker"
        assert lookup_card_hint("cid-missing", hints_path=hints_file) is None

        removed = prune_card_hints(["cid-42", "cid-nope"], hints_path=hints_file)
        assert removed == 1
        assert lookup_card_hint("cid-42", hints_path=hints_file) is None
        assert not shifts_dir.exists()

    def test_2000_entry_fifo_eviction_bound(self, tmp_path: Path) -> None:
        hints_file = tmp_path / "hints.json"
        # Seed 2,000 chronologically ordered entries so eviction order is deterministic
        seed: dict[str, dict[str, Any]] = {}
        for i in range(2000):
            seed[f"cid-{i:04d}"] = {
                "conversation_id": f"cid-{i:04d}",
                "card_path": f"/cards/{i}.json",
                "updated_utc": f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}+00:00",
            }
        hints_file.write_text(json.dumps(seed), encoding="utf-8")

        register_card_hint(
            conversation_id="cid-newest",
            card_path="/cards/newest.json",
            hints_path=hints_file,
        )
        data = json.loads(hints_file.read_text(encoding="utf-8"))
        assert len(data) == len(seed)
        assert "cid-newest" in data
        assert "cid-0000" not in data
        assert "cid-0001" in data

    def test_resolve_card_hints_path_env_override_and_os_defaults(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from pathlib import PurePosixPath, PureWindowsPath

        override = "/custom/hints/card_hints.json"
        assert resolve_card_hints_path(env={CARD_HINTS_PATH_ENV: override}) == Path(override)

        class _FakeWindowsPath(PureWindowsPath):
            def expanduser(self) -> "_FakeWindowsPath":
                return self

        class _FakePosixPath(PurePosixPath):
            def expanduser(self) -> "_FakePosixPath":
                return self

        # Windows LOCALAPPDATA default (use PureWindowsPath so Linux CI never instantiates WindowsPath)
        with monkeypatch.context() as mp:
            mp.setattr(card_hints.os, "name", "nt")
            mp.setattr(card_hints.sys, "platform", "win32")
            mp.setattr(card_hints, "Path", _FakeWindowsPath)
            win_path = resolve_card_hints_path(
                env={"LOCALAPPDATA": "C:\\" + "Users\\demo\\AppData\\Local"}
            )
        assert win_path == _FakeWindowsPath(
            "C:\\" + "Users\\demo\\AppData\\Local\\fractalpus\\card_hints.json"
        )
        assert win_path.name == "card_hints.json"
        assert "fractalpus" in str(win_path).lower()
        assert "appdata" in str(win_path).lower()

        # POSIX XDG_CACHE_HOME default (avoid leaking mutated global os.name across pytest internals)
        with monkeypatch.context() as mp:
            mp.setattr(card_hints.os, "name", "posix")
            mp.setattr(card_hints.sys, "platform", "linux")
            mp.setattr(card_hints, "Path", _FakePosixPath)
            posix_path = resolve_card_hints_path(env={"XDG_CACHE_HOME": "/tmp/xdg-cache"})
        assert posix_path == _FakePosixPath("/tmp/xdg-cache/fractalpus/card_hints.json")


# ---------------------------------------------------------------------------
# 5. Capability ledger telemetry for plan & cleanup
# ---------------------------------------------------------------------------


class TestCapabilityLedgerTelemetry:
    def test_plan_and_cleanup_emit_invoked_and_effective_events(self, tmp_path: Path) -> None:
        from fractalpus.bus import worktree_pool

        repo = _init_temp_repo(tmp_path / "telemetry-repo")
        pool_base = tmp_path / "pool-vol"
        pool_base.mkdir()
        ops_dir = repo / ".ops"
        env = {POOL_ROOT_OVERRIDE_ENV: str(pool_base)}

        plan = worktree_pool.resolve_worktree_pool_plan(
            repo,
            slot="lane-tel",
            env=env,
            record_telemetry=True,
            execution_id="exec-plan-1",
        )
        assert plan["execution_id"] == "exec-plan-1"

        events_after_plan = _read_ledger_entries(repo)
        plan_events = [e for e in events_after_plan if e.get("capability_id") == "worktree_pool"]
        plan_stages = [e.get("stage") for e in plan_events]
        assert "invoked" in plan_stages
        assert "effective" in plan_stages

        invoked_plan = next(e for e in plan_events if e["stage"] == "invoked")
        effective_plan = next(e for e in plan_events if e["stage"] == "effective")
        if invoked_plan.get("event_id"):
            assert effective_plan.get("parent_event_id") == invoked_plan["event_id"]

        prov = worktree_pool.provision_ephemeral_worktree(
            repo,
            slot="lane-tel",
            branch="feat/lane-tel",
            conversation_id="cid-tel-1",
            env=env,
            ops_dir=ops_dir,
        )
        assert Path(prov["worktree_path"]).is_dir()

        before_cleanup = len(_read_ledger_entries(repo))
        cleanup_res = worktree_pool.cleanup_retired_lanes(
            repo,
            retired_cids=["cid-tel-1"],
            ops_dir=ops_dir,
            record_telemetry=True,
        )
        assert cleanup_res["ok"] is True
        after_cleanup = _read_ledger_entries(repo)[before_cleanup:]
        cleanup_pool_events = [e for e in after_cleanup if e.get("capability_id") == "worktree_pool"]
        cleanup_stages = [e.get("stage") for e in cleanup_pool_events]
        assert "invoked" in cleanup_stages
        assert "effective" in cleanup_stages


# ---------------------------------------------------------------------------
# 6. Bus auto-discovery & subaction registration
# ---------------------------------------------------------------------------


class TestBusAutoDiscovery:
    def test_worktree_pool_command_discovered_and_registers_subactions(self) -> None:
        specs = bus_mod.discover_bus_commands()
        cmd_names = {name for spec in specs for name in spec.names}
        assert "worktree-pool" in cmd_names

        parser = argparse.ArgumentParser(prog="org_bus")
        subparsers = parser.add_subparsers(dest="command")
        registered = bus_mod.register_all_bus_commands(subparsers)
        assert "worktree-pool" in registered

        for action in ("plan", "status", "cleanup"):
            parsed = parser.parse_args(["worktree-pool", action])
            assert parsed.command == "worktree-pool"
            # Support whichever dest name the cell uses for the nested subaction
            sub_values = {str(v) for v in vars(parsed).values()}
            assert action in sub_values


# ---------------------------------------------------------------------------
# 7. fractalpus.infra public re-exports
# ---------------------------------------------------------------------------


class TestInfraReexports:
    @pytest.mark.parametrize(
        "symbol",
        [
            "SCHEMA_VERSION",
            "DEFAULT_SPILLOVER_HEADROOM_GB",
            "SPILLOVER_HEADROOM_ENV",
            "POOL_ROOT_OVERRIDE_ENV",
            "VolumeInfo",
            "discover_local_volumes",
            "select_best_volume",
            "build_pool_paths",
        ],
    )
    def test_volume_pool_reexported_from_infra(self, symbol: str) -> None:
        assert symbol in infra_mod.__all__
        assert getattr(infra_mod, symbol) is getattr(volume_pool, symbol)

    @pytest.mark.parametrize(
        "symbol",
        [
            "CARD_HINTS_PATH_ENV",
            "resolve_card_hints_path",
            "register_card_hint",
            "lookup_card_hint",
            "prune_card_hints",
        ],
    )
    def test_card_hints_reexported_from_infra(self, symbol: str) -> None:
        assert symbol in infra_mod.__all__
        assert getattr(infra_mod, symbol) is getattr(card_hints, symbol)
