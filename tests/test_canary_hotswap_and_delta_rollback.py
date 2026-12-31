"""Comprehensive live-contract tests for Swarm-ASI W2-2 (#5589):

1. (a) Atomic immutable generation swap, mid-swap recovery, and same-PID/stale plugin_lock recovery.
2. (b) Fault-injected canary failure & >25% behavioral regression -> automatic atomic byte-for-byte rollback.
3. (c) immortality.py zero-mutation dry-run & birth-time / lease-generation verified kills.
4. (d) Serving-process-only live epoch acknowledgement (upgrader vs serving_process).
5. (e) Fenced publication error fails upgrade receipt & unchanged artifact SHA skips redundant epoch bump.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.immortality import reclaim_expired_leases
from fractalpus.local_self_upgrade import (
    _reentrant_plugin_lock,
    _stage_immutable_generation,
    plugin_state_dir,
    recover_interrupted_staging_generations,
)
from fractalpus.mcp_server.live_state import (
    ack_serving_process_generation,
    read_mcp_server_live,
    read_upgrade_epoch,
    stamp_mcp_server_live_epoch,
    stamp_upgrade_epoch,
)
from fractalpus.release_train.behavioral_delta_gate import (
    evaluate_behavioral_regression,
)
from fractalpus.release_train.post_cut_hook import run_post_cut_verification
from fractalpus.upgrade_cells.canary_rollback import rollback_generation_byte_for_byte
from fractalpus.upgrade_cells.fleet_upgrade_convergence import (
    verify_serving_process_generation,
)


def _write_tree(root: Path, files: dict[str, bytes]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)


def _read_tree_bytes(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


class _StubVerifier:
    """Minimal real verifier stub returning a deterministic receipt dict."""

    def __init__(self, *, ok: bool = True, error: str = "") -> None:
        self._ok = ok
        self._error = error

    def verify_local_release(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"overall_ok": self._ok, "ok": self._ok, "error": self._error}

    def verify_github_release(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"overall_ok": self._ok, "ok": self._ok, "error": self._error}


# ---------------------------------------------------------------------------
# 1. (a) Atomic immutable generation swap, recovery, and reentrant plugin_lock
# ---------------------------------------------------------------------------


def test_recover_interrupted_staging_generations_preserves_committed(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    live_plugin = plugins_dir / "fractalpus"
    _write_tree(live_plugin, {"manifest.json": b'{"version":"1.0.0"}\n'})

    state_dir = plugin_state_dir(plugins_dir)
    committed_gen = state_dir / "generations" / "1.0.0-abc1234-1"
    _write_tree(committed_gen, {"plugin.py": b"VERSION = '1.0.0'\n"})

    # Create interrupted staging/backup-tmp/gen-tmp directories.
    partial_staging = state_dir / "fractalpus.staging.999"
    partial_backup = state_dir / "fractalpus.backup-tmp.888"
    partial_gen_tmp = state_dir / "1.0.1-def5678.gen-tmp"
    _write_tree(partial_staging, {"half.py": b"partial"})
    _write_tree(partial_backup, {"old.py": b"old"})
    _write_tree(partial_gen_tmp, {"tmp.py": b"tmp"})

    removed = recover_interrupted_staging_generations(live_plugin)
    assert len(removed) == 3
    assert not partial_staging.exists()
    assert not partial_backup.exists()
    assert not partial_gen_tmp.exists()
    # Committed generation and live plugin remain completely untouched.
    assert (committed_gen / "plugin.py").read_bytes() == b"VERSION = '1.0.0'\n"
    assert (live_plugin / "manifest.json").read_bytes() == b'{"version":"1.0.0"}\n'


def test_stage_immutable_generation_writes_atomic_pointer(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    live_plugin = plugins_dir / "fractalpus"
    _write_tree(live_plugin, {"plugin.py": b"VERSION = '1.0.0'\n", "keep.txt": b"v1"})

    staged = tmp_path / "staged_v2"
    _write_tree(staged, {"plugin.py": b"VERSION = '2.0.0'\n", "new.txt": b"v2"})

    info = _stage_immutable_generation(
        staged,
        live_plugin,
        version="2.0.0",
        short_sha="deadbeef",
    )

    gen_dir = Path(info["generation_path"])
    pointer_path = Path(info["pointer_path"])
    assert gen_dir.is_dir()
    assert pointer_path.is_file()
    assert _read_tree_bytes(gen_dir) == {
        "new.txt": b"v2",
        "plugin.py": b"VERSION = '2.0.0'\n",
    }
    # Live plugin was NOT torn/mixed with v2 files.
    assert _read_tree_bytes(live_plugin) == {
        "keep.txt": b"v1",
        "plugin.py": b"VERSION = '1.0.0'\n",
    }

    pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
    assert pointer["pending_generation"] == info["generation_id"]
    assert pointer["pending_generation_path"] == str(gen_dir)
    assert pointer["version"] == "2.0.0"
    assert pointer["short_sha"] == "deadbeef"
    assert pointer["reload_required"] is True


def test_reentrant_plugin_lock_same_pid_succeeds_without_deadlock(tmp_path: Path) -> None:
    live_plugin = tmp_path / "plugins" / "fractalpus"
    live_plugin.mkdir(parents=True)

    with _reentrant_plugin_lock(live_plugin, timeout_s=2.0) as outer_meta:
        assert outer_meta.is_file()
        outer_data = json.loads(outer_meta.read_text(encoding="utf-8"))
        assert outer_data["pid"] == os.getpid()
        assert outer_data["depth"] == 1

        with _reentrant_plugin_lock(live_plugin, timeout_s=2.0) as inner_meta:
            assert inner_meta == outer_meta
            inner_data = json.loads(inner_meta.read_text(encoding="utf-8"))
            assert inner_data["depth"] == 2

    assert not outer_meta.exists()


def test_reentrant_plugin_lock_recovers_stale_dead_pid_lock(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    live_plugin = plugins_dir / "fractalpus"
    live_plugin.mkdir(parents=True)

    state_dir = plugin_state_dir(plugins_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_meta = state_dir / f"{live_plugin.name}.lock.json"
    # Use a PID that does not exist (high synthetic PID).
    lock_meta.write_text(
        json.dumps({"pid": 99999991, "birth_time": 1.0, "depth": 1}),
        encoding="utf-8",
    )

    with _reentrant_plugin_lock(live_plugin, timeout_s=2.0) as acquired:
        holder = json.loads(acquired.read_text(encoding="utf-8"))
        assert holder["pid"] == os.getpid()


def test_reentrant_plugin_lock_does_not_steal_live_foreign_pid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugins_dir = tmp_path / "plugins"
    live_plugin = plugins_dir / "fractalpus"
    live_plugin.mkdir(parents=True)

    state_dir = plugin_state_dir(plugins_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_meta = state_dir / f"{live_plugin.name}.lock.json"
    foreign_pid = os.getpid() + 12345
    lock_meta.write_text(
        json.dumps({"pid": foreign_pid, "birth_time": 100.0, "depth": 1}),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "fractalpus.local_self_upgrade._is_lock_holder_stale",
        lambda _holder: False,
    )

    with (
        pytest.raises(TimeoutError, match=str(foreign_pid)),
        _reentrant_plugin_lock(live_plugin, timeout_s=0.15),
    ):
        pass

    # Foreign lock file must remain intact.
    assert json.loads(lock_meta.read_text(encoding="utf-8"))["pid"] == foreign_pid


# ---------------------------------------------------------------------------
# 2. (b) Behavioral regression gate, automatic rollback, & convergence check
# ---------------------------------------------------------------------------


def test_evaluate_behavioral_regression_threshold_boundaries() -> None:
    baseline = {"passed": 100, "failed": 4, "latency_ms": 100.0}

    # Exactly 25% regression passes (threshold is strictly >25%).
    at_limit = evaluate_behavioral_regression(
        {"passed": 75, "failed": 5, "latency_ms": 125.0},
        baseline,
    )
    assert at_limit["ok"] is True
    assert at_limit["regression_exceeded"] is False
    assert at_limit["flagged_metrics"] == []

    # Strictly >25% regression fails.
    over_limit = evaluate_behavioral_regression(
        {"passed": 74, "failed": 6, "latency_ms": 130.0},
        baseline,
    )
    assert over_limit["ok"] is False
    assert over_limit["regression_exceeded"] is True
    flagged_names = {item["metric"] for item in over_limit["flagged_metrics"]}
    assert flagged_names == {"passed", "failed", "latency_ms"}


def test_rollback_generation_byte_for_byte_restores_dir_and_manifests(
    tmp_path: Path,
) -> None:
    prior_files = {"mod.py": b"print('good-v1')\n", "data.bin": b"\x00\x01\x02\xff"}
    backup_dir = tmp_path / "plugins" / "backup_v1"
    live_dir = tmp_path / "plugins" / "live"
    _write_tree(backup_dir, prior_files)
    _write_tree(live_dir, {"mod.py": b"print('bad-v2')\n", "extra.tmp": b"corrupt"})

    manifest_backup = tmp_path / "manifests" / "plugin.json.bak"
    manifest_live = tmp_path / "manifests" / "plugin.json"
    manifest_backup.parent.mkdir(parents=True, exist_ok=True)
    expected_manifest = b'{"version":"1.0.0","sha":"aaa"}\n'
    manifest_backup.write_bytes(expected_manifest)
    manifest_live.write_bytes(b'{"version":"2.0.0","sha":"bbb"}\n')

    receipt_path = tmp_path / "receipts" / "rollback.jsonl"
    rb = rollback_generation_byte_for_byte(
        backup_dir,
        live_dir,
        manifest_backups={manifest_live: manifest_backup},
        reason="canary_failure",
        receipt_path=receipt_path,
    )

    assert rb["ok"] is True
    assert rb["rolled_back"] is True
    assert rb["reason"] == "canary_failure"
    assert _read_tree_bytes(live_dir) == prior_files
    assert manifest_live.read_bytes() == expected_manifest
    assert receipt_path.is_file()


def test_post_cut_verification_rolls_back_on_canary_failure_and_regression(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    wheel = tmp_path / "dummy.whl"
    wheel.write_bytes(b"wheel")

    prior_files = {"a.py": b"GOOD_V1\n"}
    backup_dir = tmp_path / "plugins" / "backup"
    live_dir = tmp_path / "plugins" / "live"
    _write_tree(backup_dir, prior_files)
    _write_tree(live_dir, {"a.py": b"BROKEN_V2\n"})

    # Case 1: Fault-injected verifier/canary failure triggers rollback.
    res_fail = run_post_cut_verification(
        repo_root=repo,
        release_tag="v2.0.0-test",
        local_wheel_path=wheel,
        verifier=_StubVerifier(ok=False, error="injected_canary_failure"),
        rollback_live_dir=live_dir,
        rollback_backup_dir=backup_dir,
    )
    assert res_fail["ok"] is False
    assert res_fail["rollback"] is not None
    assert res_fail["rollback"]["rolled_back"] is True
    assert _read_tree_bytes(live_dir) == prior_files

    # Case 2: Verifier passes, but >25% behavioral regression triggers rollback.
    _write_tree(live_dir, {"a.py": b"REGRESSED_V2\n"})
    res_reg = run_post_cut_verification(
        repo_root=repo,
        release_tag="v2.0.1-test",
        local_wheel_path=wheel,
        verifier=_StubVerifier(ok=True),
        behavioral_baseline={"passed": 100},
        behavioral_current={"passed": 70},
        rollback_live_dir=live_dir,
        rollback_backup_dir=backup_dir,
    )
    assert res_reg["ok"] is False
    assert res_reg["behavioral_regression"]["regression_exceeded"] is True
    assert res_reg["rollback"] is not None
    assert res_reg["rollback"]["rolled_back"] is True
    assert _read_tree_bytes(live_dir) == prior_files


def test_verify_serving_process_generation_detects_torn_and_aligned(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)

    # Torn: pending != loaded.
    (ops / "upgrade_epoch.json").write_text(
        json.dumps({"upgrade_epoch": 5, "pending_generation": 5, "loaded_generation": 4}),
        encoding="utf-8",
    )
    torn = verify_serving_process_generation(repo, expected_generation="5")
    assert torn["ok"] is False
    assert torn["torn_generation"] is True

    # Aligned: pending == loaded == expected.
    (ops / "upgrade_epoch.json").write_text(
        json.dumps({"upgrade_epoch": 5, "pending_generation": 5, "loaded_generation": 5}),
        encoding="utf-8",
    )
    aligned = verify_serving_process_generation(repo, expected_generation="5")
    assert aligned["ok"] is True
    assert aligned["torn_generation"] is False


# ---------------------------------------------------------------------------
# 3. (c) immortality.py zero-mutation dry-run & verified kills
# ---------------------------------------------------------------------------


def test_reclaim_expired_leases_dry_run_makes_zero_terminate_calls(
    tmp_path: Path,
) -> None:
    killed: list[int] = []
    registry = {
        "worker_a": {
            "pid": 4242,
            "lease_elapsed_s": 120.0,
            "lease_ttl_s": 30.0,
            "lease_generation": 7,
        }
    }
    receipts = reclaim_expired_leases(
        tmp_path,
        lease_registry=registry,
        persist=False,
        terminate_fn=lambda pid: killed.append(pid) or True,
    )
    assert killed == []
    assert len(receipts) == 1
    assert receipts[0].dry_run is True
    assert receipts[0].would_terminate_pids == [4242]
    assert receipts[0].terminated_pids == []


def test_reclaim_expired_leases_verifies_generation_and_process_identity(
    tmp_path: Path,
) -> None:
    # Lease generation mismatch rejects kill.
    killed_gen: list[int] = []
    receipts_gen = reclaim_expired_leases(
        tmp_path / "gen",
        lease_registry={
            "svc": {
                "pid": 1111,
                "lease_elapsed_s": 90.0,
                "lease_ttl_s": 10.0,
                "lease_generation": 3,
            }
        },
        expected_lease_generation=4,
        persist=True,
        terminate_fn=lambda pid: killed_gen.append(pid) or True,
    )
    assert killed_gen == []
    assert receipts_gen[0].failed_pids["1111"] == "lease_generation_mismatch"

    # Process identity / birth-time mismatch (PID reuse) rejects kill.
    killed_id: list[int] = []
    receipts_id = reclaim_expired_leases(
        tmp_path / "id",
        lease_registry={
            "svc": {
                "pid": 2222,
                "lease_elapsed_s": 90.0,
                "lease_ttl_s": 10.0,
                "lease_generation": 4,
                "birth_time": 1000.0,
            }
        },
        expected_lease_generation=4,
        verify_process_identity_fn=lambda _pid, _meta: False,
        persist=True,
        terminate_fn=lambda pid: killed_id.append(pid) or True,
    )
    assert killed_id == []
    assert "2222" in receipts_id[0].failed_pids

    # Both generation and identity match -> terminates PID.
    killed_ok: list[int] = []
    receipts_ok = reclaim_expired_leases(
        tmp_path / "ok",
        lease_registry={
            "svc": {
                "pid": 3333,
                "lease_elapsed_s": 90.0,
                "lease_ttl_s": 10.0,
                "lease_generation": 4,
                "birth_time": 2000.0,
            }
        },
        expected_lease_generation=4,
        verify_process_identity_fn=lambda _pid, meta: meta.get("birth_time") == 2000.0,
        persist=True,
        terminate_fn=lambda pid: killed_ok.append(pid) or True,
    )
    assert killed_ok == [3333]
    assert receipts_ok[0].terminated_pids == [3333]


# ---------------------------------------------------------------------------
# 4. (d) Serving-process-only live epoch acknowledgement
# ---------------------------------------------------------------------------


def test_upgrader_cannot_ack_serving_pid_and_serving_ack_transitions_active(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    # Upgrader may only stamp pending_generation / target_generation with reload_required=True.
    upgrader_state = stamp_mcp_server_live_epoch(
        repo,
        observed_upgrade_epoch=12,
        observed_upgrade_epoch_sha256="a" * 64,
        wheel_sha256="b" * 64,
        native_binary_sha256="c" * 64,
        version="2.0.0",
        caller_role="upgrader",
    )
    assert upgrader_state["reload_required"] is True
    assert upgrader_state["generation_state"] == "pending"
    assert upgrader_state["pending_generation"] == 12
    assert upgrader_state["target_generation"] == 12
    assert "loaded_generation" not in upgrader_state
    assert "serving_pid" not in upgrader_state

    # Actual serving process acknowledges loading generation 12.
    acked = ack_serving_process_generation(
        repo,
        loaded_generation=12,
        loaded_generation_sha256="a" * 64,
        wheel_sha256="b" * 64,
        native_binary_sha256="c" * 64,
        version="2.0.0",
        serving_pid=7777,
    )
    assert acked["reload_required"] is False
    assert acked["generation_state"] == "active"
    assert acked["pending_generation"] is None
    assert acked["serving_pid"] == 7777
    assert acked["loaded_generation"] == 12
    assert acked["observed_upgrade_epoch"] == 12
    assert acked["wheel_sha256"] == "b" * 64
    assert acked["native_binary_sha256"] == "c" * 64

    persisted = read_mcp_server_live(repo)
    assert persisted is not None
    assert persisted["serving_pid"] == 7777
    assert persisted["reload_required"] is False


# ---------------------------------------------------------------------------
# 5. (e) Monotonic CAS epoch, skip_if_unchanged, & fenced publication failure
# ---------------------------------------------------------------------------


def test_stamp_upgrade_epoch_cas_regression_and_skip_unchanged(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    first = stamp_upgrade_epoch(
        repo,
        version="1.0.0",
        commit_sha="1111111",
        wheel_sha256="d" * 64,
        native_binary_sha256="e" * 64,
    )
    assert first["upgrade_epoch"] == 1
    assert first["skipped_unchanged"] is False

    # Same artifact SHA with skip_if_unchanged=True skips redundant epoch bump.
    skipped = stamp_upgrade_epoch(
        repo,
        version="1.0.0",
        commit_sha="1111111",
        wheel_sha256="d" * 64,
        native_binary_sha256="e" * 64,
        skip_if_unchanged=True,
    )
    assert skipped["skipped_unchanged"] is True
    assert skipped["upgrade_epoch"] == 1

    # Stale expected_epoch raises RuntimeError (CAS mismatch).
    with pytest.raises(RuntimeError, match="CAS mismatch"):
        stamp_upgrade_epoch(
            repo,
            version="1.0.1",
            commit_sha="2222222",
            expected_epoch=99,
        )

    # Bump to epoch 5, then verify regression to epoch 3 raises ValueError.
    bumped = stamp_upgrade_epoch(
        repo,
        version="1.1.0",
        commit_sha="2222222",
        epoch=5,
        expected_epoch=1,
    )
    assert bumped["upgrade_epoch"] == 5

    with pytest.raises(ValueError, match="regression"):
        stamp_upgrade_epoch(
            repo,
            version="1.0.9",
            commit_sha="3333333",
            epoch=3,
        )

    persisted = read_upgrade_epoch(repo)
    assert persisted is not None
    assert persisted["upgrade_epoch"] == 5


def test_fenced_publication_error_fails_post_cut_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    wheel = tmp_path / "dummy.whl"
    wheel.write_bytes(b"wheel")

    def _boom_write_text(self: Path, *_args: Any, **_kwargs: Any) -> int:
        if "post_cut_verify_" in self.name:
            raise OSError("disk_full_during_publication")
        return 0

    monkeypatch.setattr(Path, "write_text", _boom_write_text)

    result = run_post_cut_verification(
        repo_root=repo,
        release_tag="v2.1.0-fence",
        local_wheel_path=wheel,
        verifier=_StubVerifier(ok=True),
    )
    assert result["ok"] is False
    assert result["receipt_path"] is None
    assert "disk_full_during_publication" in result["error"]
