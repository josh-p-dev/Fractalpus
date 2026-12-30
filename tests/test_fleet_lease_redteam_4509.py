"""Red-team behavioral regression suite for Issue #4509 (all 12 confirmed P1 defects).

Covers:
- P1-01: OS-held exclusive broker lock prevents stale-lock unlink split-brain
- P1-02: Corrupt/unreadable .fencing_tokens.json fails closed (no silent reset)
- P1-03: Case-alias resources (GPU vs gpu) share one canonical monotonic fencing sequence
- P1-04: Transient OSError reading lease file fails closed and never evicts live owner
- P1-05: Tokenless & stale-token release rejected; force/--force-admin admin override works
- P1-06: Default CLI acquire persists after CLI subprocess exits (no immediate dead-PID reclaim)
- P1-07: Bounded contention timeout on persistent lock hold / open permission failure
- P1-08: Audit append failure rolls back all newly published leases atomically
- P1-09: Fencing loss terminates running subprocess tree and suppresses stale rollback
- P1-10: rollback_wave acquires fresh fenced leases before mutating & fails closed on contention
- P1-11: Blocked repos never execute, never become ci_green, and halt downstream dependents
- P1-12: Persisted rollback skips already-compensated and never-executed lanes
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.fleet import FleetRepo, parse_manifest
from fractalpus.fleet import rollback_wave as fleet_rollback_wave
from fractalpus.fleet import run_wave as fleet_run_wave
from fractalpus.resource_lease import (
    FencingTokenStoreError,
    LeaseContentionError,
    LeaseFencingError,
    ResourceLeaseManager,
    _broker_lock,
    validate_resource_name,
)


def _run_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "fractalpus", *args],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        check=False,
    )


def _py_cmd(code: str) -> list[str]:
    return [sys.executable, "-c", code]


# ---------------------------------------------------------------------------
# P1-01: Stale-lock pathname unlink race -> OS-held exclusive lock
# ---------------------------------------------------------------------------


def test_p1_01_os_lock_prevents_stale_lock_split_brain_across_processes(tmp_path: Path) -> None:
    lease_dir = tmp_path / "p1_01_leases"
    lease_dir.mkdir(parents=True, exist_ok=True)

    # Plant an old pre-existing .broker.lock file (would trigger stale-lock unlink race in old code).
    lock_file = lease_dir / ".broker.lock"
    lock_file.write_text(json.dumps({"pid": 999999, "timestamp": 1.0}), encoding="utf-8")
    old_mtime = time.time() - 3600.0
    os.utime(lock_file, (old_mtime, old_mtime))

    go_file = tmp_path / "go.flag"
    done_file = tmp_path / "done.flag"
    num_procs = 6

    worker_script = (
        "import json, sys, time\n"
        "from pathlib import Path\n"
        "from fractalpus.resource_lease import LeaseContentionError, ResourceLeaseManager\n"
        "lease_dir, go_path, done_path, cid = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]\n"
        "mgr = ResourceLeaseManager(lease_dir)\n"
        "ready_path = Path(go_path).parent / f'ready_{cid}.flag'\n"
        "attempt_path = Path(go_path).parent / f'done_{cid}.json'\n"
        "ready_path.write_text('1', encoding='utf-8')\n"
        "deadline = time.monotonic() + 10.0\n"
        "while not Path(go_path).exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.005)\n"
        "try:\n"
        "    lease = mgr.acquire('stale-race-res', ttl_seconds=60.0, owner_cid=cid)\n"
        "    result = {'won': True, 'cid': cid, 'token': lease.fencing_token}\n"
        "except LeaseContentionError as exc:\n"
        "    result = {'won': False, 'cid': cid, 'error': str(exc)}\n"
        "attempt_path.write_text(json.dumps(result), encoding='utf-8')\n"
        "end_deadline = time.monotonic() + 15.0\n"
        "while not Path(done_path).exists() and time.monotonic() < end_deadline:\n"
        "    time.sleep(0.01)\n"
        "print(json.dumps(result))\n"
    )

    procs = [
        subprocess.Popen(
            [sys.executable, "-c", worker_script, str(lease_dir), str(go_file), str(done_file), f"p-{i}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for i in range(num_procs)
    ]

    try:
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if sum(1 for i in range(num_procs) if (tmp_path / f"ready_p-{i}.flag").exists()) == num_procs:
                break
            time.sleep(0.02)
        else:
            pytest.fail("Workers did not reach ready barrier")

        go_file.write_text("go", encoding="utf-8")

        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if sum(1 for i in range(num_procs) if (tmp_path / f"done_p-{i}.json").exists()) == num_procs:
                break
            time.sleep(0.02)
        else:
            pytest.fail("Workers did not finish acquire attempts")
    finally:
        done_file.write_text("done", encoding="utf-8")
        results: list[dict[str, Any]] = []
        for proc in procs:
            out, err = proc.communicate(timeout=15)
            assert proc.returncode == 0, err
            results.append(json.loads(out.strip()))

    winners = [r for r in results if r["won"]]
    assert len(winners) == 1
    assert winners[0]["token"] == 1
    # Persistent lock file remains in place (never unlinked while contended).
    assert lock_file.exists()


def test_p1_01_broker_lock_excludes_concurrent_threads(tmp_path: Path) -> None:
    lock_path = tmp_path / ".broker.lock"
    active = 0
    max_active = 0
    guard = threading.Lock()
    barrier = threading.Barrier(4)
    errors: list[BaseException] = []

    def _enter() -> None:
        nonlocal active, max_active
        try:
            barrier.wait(timeout=5.0)
            for _ in range(5):
                with _broker_lock(lock_path, timeout_seconds=5.0):
                    with guard:
                        active += 1
                        max_active = max(max_active, active)
                    time.sleep(0.01)
                    with guard:
                        active -= 1
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_enter) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)
    assert not errors
    assert max_active == 1


# ---------------------------------------------------------------------------
# P1-02: Fencing-token persistence fails closed on corrupt / unreadable state
# ---------------------------------------------------------------------------


def test_p1_02_fencing_store_fails_closed_on_corrupt_or_unreadable_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lease_dir = tmp_path / "p1_02_leases"
    mgr = ResourceLeaseManager(lease_dir)

    first = mgr.acquire("db-primary", ttl_seconds=60.0, owner_cid="c1")
    assert first.fencing_token == 1
    assert mgr.release("db-primary", owner_cid="c1", fencing_token=first.fencing_token) is True

    fencing_path = lease_dir / ".fencing_tokens.json"
    assert fencing_path.is_file()

    # 1. Malformed JSON must raise FencingTokenStoreError and NOT reset counter to 1.
    fencing_path.write_text("{corrupt json", encoding="utf-8")
    with pytest.raises(FencingTokenStoreError):
        mgr.acquire("db-primary", ttl_seconds=60.0, owner_cid="c2")
    assert fencing_path.read_text(encoding="utf-8") == "{corrupt json"

    # 2. Wrong JSON type (list instead of dict) fails closed.
    fencing_path.write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(FencingTokenStoreError):
        mgr.acquire("db-primary", ttl_seconds=60.0, owner_cid="c2")

    # 3. Invalid value type (negative or bool or string) fails closed.
    fencing_path.write_text(json.dumps({"db-primary": "not-an-int"}), encoding="utf-8")
    with pytest.raises(FencingTokenStoreError):
        mgr.acquire("db-primary", ttl_seconds=60.0, owner_cid="c2")

    # 4. Unreadable file (OSError) fails closed.
    fencing_path.write_text(json.dumps({"db-primary": 5}), encoding="utf-8")
    real_read_text = Path.read_text

    def _fail_read(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == fencing_path:
            raise PermissionError("simulated unreadable fencing store")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _fail_read)
    with pytest.raises(FencingTokenStoreError):
        mgr.acquire("db-primary", ttl_seconds=60.0, owner_cid="c2")
    monkeypatch.undo()

    # Once readable again, counter continues strictly from 5 -> 6 (never reset to 1).
    second = mgr.acquire("db-primary", ttl_seconds=60.0, owner_cid="c2")
    assert second.fencing_token == 6


# ---------------------------------------------------------------------------
# P1-03: Case aliases (GPU vs gpu) share one canonical monotonic fencing sequence
# ---------------------------------------------------------------------------


def test_p1_03_case_alias_resources_share_monotonic_fencing(tmp_path: Path) -> None:
    mgr = ResourceLeaseManager(tmp_path / "p1_03_leases")
    assert validate_resource_name("GPU") == "gpu"

    first = mgr.acquire("GPU", ttl_seconds=60.0, owner_cid="c1")
    assert first.resource == "gpu"
    assert first.fencing_token == 1

    # Case-variant acquisition is blocked while GPU is held.
    with pytest.raises(LeaseContentionError):
        mgr.acquire("gpu", ttl_seconds=60.0, owner_cid="c2")

    # Release via mixed case with matching token works.
    assert mgr.release("Gpu", owner_cid="c1", fencing_token=first.fencing_token) is True

    # Reacquire via lowercase receives strictly higher token 2.
    second = mgr.acquire("gpu", ttl_seconds=60.0, owner_cid="c2")
    assert second.resource == "gpu"
    assert second.fencing_token == 2

    # Obsolete token 1 from GPU fails verification under both GPU and gpu.
    assert mgr.verify("GPU", first.fencing_token)["ok"] is False
    assert mgr.verify("gpu", first.fencing_token)["ok"] is False
    assert mgr.verify("GPU", second.fencing_token, owner_cid="c2")["ok"] is True

    # Batch acquire deduplicates case variants.
    mgr.release("GPU", owner_cid="c2", fencing_token=second.fencing_token)
    batch = mgr.acquire_many(["GPU", "gpu", "Cache-A"], ttl_seconds=60.0, owner_cid="c3")
    assert [item.resource for item in batch] == ["cache-a", "gpu"]
    gpu_lease = next(item for item in batch if item.resource == "gpu")
    assert gpu_lease.fencing_token == 3

    # Batch release accepts case-variant keys in fencing_tokens.
    released = mgr.release_many(
        ["GPU", "CACHE-A"],
        fencing_tokens={"Gpu": gpu_lease.fencing_token, "Cache-A": batch[0].fencing_token},
        owner_cid="c3",
    )
    assert released == {"gpu": True, "cache-a": True}


# ---------------------------------------------------------------------------
# P1-04: Transient OSError reading lease file must NOT evict live owner
# ---------------------------------------------------------------------------


def test_p1_04_transient_read_error_does_not_evict_live_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lease_dir = tmp_path / "p1_04_leases"
    mgr = ResourceLeaseManager(lease_dir)
    live = mgr.acquire("precious-res", ttl_seconds=120.0, owner_cid="live-owner")
    lease_path = lease_dir / "precious-res.lease.json"

    # Age the file past _CORRUPT_GRACE_SECONDS (1.0s) so the old bug would unlink it!
    old_ts = time.time() - 10.0
    os.utime(lease_path, (old_ts, old_ts))

    real_read_text = Path.read_text

    def _transient_io_error(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == lease_path:
            raise PermissionError("simulated transient AV / sharing lock")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _transient_io_error)
    with pytest.raises(PermissionError):
        mgr.acquire("precious-res", ttl_seconds=60.0, owner_cid="intruder")
    monkeypatch.undo()

    # Live owner's lease MUST still exist and remain valid with the original fencing token.
    assert lease_path.is_file()
    check = mgr.verify("precious-res", live.fencing_token, owner_cid="live-owner")
    assert check["ok"] is True
    assert check["status"] == "valid"


# ---------------------------------------------------------------------------
# P1-05: Tokenless & stale-token release rejected; force/--force-admin works
# ---------------------------------------------------------------------------


def test_p1_05_tokenless_release_rejected_and_stale_cannot_delete_successor(tmp_path: Path) -> None:
    lease_dir = tmp_path / "p1_05_leases"
    mgr = ResourceLeaseManager(lease_dir)

    # Task A acquires short-lived lease and expires.
    gen1 = mgr.acquire("shared-slot", ttl_seconds=0.06, owner_cid="same-cid")
    time.sleep(0.15)

    # Task B in the SAME process (identical PID & CID!) reacquires generation 2.
    gen2 = mgr.acquire("shared-slot", ttl_seconds=60.0, owner_cid="same-cid")
    assert gen2.fencing_token > gen1.fencing_token

    # Tokenless release MUST fail even with matching PID & CID.
    with pytest.raises(LeaseFencingError):
        mgr.release("shared-slot", owner_pid=os.getpid(), owner_cid="same-cid")

    # Stale token from gen1 MUST fail and leave gen2 intact.
    with pytest.raises(LeaseFencingError):
        mgr.release("shared-slot", owner_pid=os.getpid(), owner_cid="same-cid", fencing_token=gen1.fencing_token)

    # Batch tokenless release MUST fail.
    with pytest.raises(LeaseFencingError):
        mgr.release_many(["shared-slot"], owner_pid=os.getpid(), owner_cid="same-cid")

    assert mgr.verify("shared-slot", gen2.fencing_token, owner_cid="same-cid")["ok"] is True

    # Explicit force=True admin override succeeds.
    assert mgr.release("shared-slot", force=True) is True
    assert mgr.list_leases() == []

    # CLI --force-admin override works even without --fencing-token.
    gen3 = mgr.acquire("shared-slot", ttl_seconds=60.0, owner_cid="cli-holder")
    no_tok = _run_cli("lease", "release", "shared-slot", "--lease-dir", str(lease_dir), "--json")
    assert no_tok.returncode == 1
    assert mgr.verify("shared-slot", gen3.fencing_token)["ok"] is True

    admin = _run_cli(
        "lease", "release", "shared-slot", "--force-admin", "--lease-dir", str(lease_dir), "--json"
    )
    assert admin.returncode == 0, admin.stderr
    assert json.loads(admin.stdout)["released"] is True
    assert mgr.list_leases() == []


# ---------------------------------------------------------------------------
# P1-06: Default CLI acquire persists after CLI subprocess exits
# ---------------------------------------------------------------------------


def test_p1_06_cli_acquire_persists_after_cli_exits(tmp_path: Path) -> None:
    lease_dir = tmp_path / "p1_06_leases"

    # Acquire via CLI without --owner-pid; CLI subprocess exits immediately upon return.
    acq = _run_cli("lease", "acquire", "cli-persist", "--ttl", "60", "--lease-dir", str(lease_dir), "--json")
    assert acq.returncode == 0, acq.stderr
    data = json.loads(acq.stdout)
    assert data["ok"] is True
    token = data["lease"]["fencing_token"]
    owner_pid = data["lease"]["owner_pid"]
    # Owner PID is bound to the invoking parent (this test process), NOT the exited CLI child.
    assert owner_pid == os.getpid()

    # Lease remains valid (NOT dead_owner) and blocks another contender.
    mgr = ResourceLeaseManager(lease_dir)
    check = mgr.verify("cli-persist", token)
    assert check["ok"] is True
    assert check["status"] == "valid"

    with pytest.raises(LeaseContentionError):
        mgr.acquire("cli-persist", ttl_seconds=60.0, owner_cid="intruder")

    # CLI release with --fencing-token from the same parent process succeeds cleanly.
    rel = _run_cli(
        "lease", "release", "cli-persist",
        "--fencing-token", str(token),
        "--lease-dir", str(lease_dir),
        "--json",
    )
    assert rel.returncode == 0, rel.stderr
    assert json.loads(rel.stdout)["released"] is True

    # Explicit --ttl-only mode also persists without dead-PID reclamation.
    ttl_acq = _run_cli(
        "lease", "acquire", "cli-ttl-only", "--ttl", "60", "--ttl-only", "--lease-dir", str(lease_dir), "--json"
    )
    assert ttl_acq.returncode == 0, ttl_acq.stderr
    ttl_data = json.loads(ttl_acq.stdout)
    assert ttl_data["lease"]["owner_pid"] == 0
    assert mgr.verify("cli-ttl-only", ttl_data["lease"]["fencing_token"])["status"] == "valid"


# ---------------------------------------------------------------------------
# P1-07: Bounded contention timeout on persistent lock hold / permission failure
# ---------------------------------------------------------------------------


def test_p1_07_bounded_timeout_under_persistent_lock_and_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_path = tmp_path / ".broker.lock"

    # 1. Another process holds the OS lock -> must time out within bounded duration.
    ready_file = tmp_path / "held.flag"
    release_file = tmp_path / "release.flag"
    holder_code = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from fractalpus.resource_lease import _broker_lock\n"
        "lock_path, ready, rel = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])\n"
        "with _broker_lock(lock_path, timeout_seconds=5.0):\n"
        "    ready.write_text('1', encoding='utf-8')\n"
        "    deadline = time.monotonic() + 10.0\n"
        "    while not rel.exists() and time.monotonic() < deadline:\n"
        "        time.sleep(0.01)\n"
    )
    holder = subprocess.Popen([sys.executable, "-c", holder_code, str(lock_path), str(ready_file), str(release_file)])
    try:
        deadline = time.monotonic() + 10.0
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready_file.exists()

        start = time.monotonic()
        with pytest.raises(LeaseContentionError), _broker_lock(lock_path, timeout_seconds=0.15):
            pass
        elapsed = time.monotonic() - start
        assert elapsed < 1.5, f"_broker_lock exceeded bounded timeout: {elapsed:.2f}s"
    finally:
        release_file.write_text("1", encoding="utf-8")
        holder.wait(timeout=10)

    # 2. Persistent os.open PermissionError -> must time out within bounded duration (no livelock).
    def _deny_open(*args: Any, **kwargs: Any) -> int:
        raise PermissionError("persistent sharing violation")

    monkeypatch.setattr(os, "open", _deny_open)
    start = time.monotonic()
    with pytest.raises(LeaseContentionError), _broker_lock(lock_path, timeout_seconds=0.12):
        pass
    elapsed = time.monotonic() - start
    monkeypatch.undo()
    assert elapsed < 1.5, f"_broker_lock livelocked on persistent PermissionError: {elapsed:.2f}s"


# ---------------------------------------------------------------------------
# P1-08: Audit failure rolls back all newly published leases atomically
# ---------------------------------------------------------------------------


def test_p1_08_audit_failure_unwinds_single_and_batch_leases_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr = ResourceLeaseManager(tmp_path / "p1_08_leases")

    # 1. Single acquire: audit append fails -> lease file must NOT remain on disk.
    def _always_fail_audit(*args: Any, **kwargs: Any) -> None:
        raise OSError("disk full on audit log")

    monkeypatch.setattr(mgr, "_append_audit", _always_fail_audit)
    with pytest.raises(OSError, match="disk full"):
        mgr.acquire("solo-res", ttl_seconds=60.0, owner_cid="c1")
    assert mgr.list_leases() == []
    monkeypatch.undo()

    # 2. Batch acquire_many: fail on the 3rd resource's audit AND keep failing during rollback audit.
    calls = 0
    real_append = mgr._append_audit

    def _fail_on_third_and_after(*args: Any, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        if calls >= 3:
            raise OSError("audit write failed on 3rd lease and rollback")
        real_append(*args, **kwargs)

    monkeypatch.setattr(mgr, "_append_audit", _fail_on_third_and_after)
    with pytest.raises(OSError, match="audit write failed"):
        mgr.acquire_many(["r1", "r2", "r3"], ttl_seconds=60.0, owner_cid="batch-c")
    monkeypatch.undo()

    # ALL three leases (r1, r2, AND r3) must be unwound; zero leaked leases remain.
    assert mgr.list_leases() == []


# ---------------------------------------------------------------------------
# P1-09: Fencing loss terminates running subprocess tree & suppresses stale rollback
# ---------------------------------------------------------------------------


def test_p1_09_fencing_loss_kills_subprocess_and_suppresses_stale_rollback(tmp_path: Path) -> None:
    lease_dir = tmp_path / "p1_09_leases"
    started_marker = tmp_path / "started.flag"
    post_loss_marker = tmp_path / "post_loss_mutation.txt"
    rb_marker = tmp_path / "stale_rollback_ran.txt"

    # Subprocess writes started.flag, sleeps 30 seconds, then writes post_loss_mutation.txt.
    # If fencing loss kills it promptly, post_loss_mutation.txt MUST NOT be created!
    ci_code = (
        "import time\n"
        "from pathlib import Path\n"
        f"Path({str(started_marker)!r}).write_text('started', encoding='utf-8')\n"
        "time.sleep(30.0)\n"
        f"Path({str(post_loss_marker)!r}).write_text('MUTATED_AFTER_FENCING_LOSS', encoding='utf-8')\n"
    )
    rb_code = f"from pathlib import Path; Path({str(rb_marker)!r}).write_text('STALE_ROLLBACK', encoding='utf-8')"

    manifest = parse_manifest(
        {
            "name": "p1-09-fencing",
            "repos": [
                {
                    "name": "worker-a",
                    "visibility": "public",
                    "required_leases": ["mut-lock"],
                    "lease_ttl_seconds": 30.0,
                    "ci_command": _py_cmd(ci_code),
                    "rollback_command": _py_cmd(rb_code),
                },
                {
                    "name": "downstream-b",
                    "visibility": "public",
                    "depends_on": ["worker-a"],
                },
            ],
        }
    )

    mgr = ResourceLeaseManager(lease_dir)
    stolen_at: list[float] = []

    def _steal_lease_once_started() -> None:
        deadline = time.monotonic() + 15.0
        while not started_marker.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert started_marker.exists()
        # Steal the lease while worker-a's subprocess is actively running.
        assert mgr.release("mut-lock", force=True) is True
        mgr.acquire("mut-lock", ttl_seconds=60.0, owner_cid="successor")
        stolen_at.append(time.monotonic())

    thief = threading.Thread(target=_steal_lease_once_started, daemon=True)
    thief.start()

    receipt = fleet_run_wave(
        manifest,
        lease_dir=lease_dir,
        heartbeat_interval_seconds=0.05,
    )
    finished_at = time.monotonic()
    thief.join(timeout=5.0)

    assert stolen_at, "Thief thread never stole lease"
    post_steal_elapsed = finished_at - stolen_at[0]

    assert receipt["ok"] is False
    assert receipt["repos"]["worker-a"]["status"] == "failed"
    assert receipt["repos"]["worker-a"]["outcome"] == "fencing_lost"
    assert receipt["repos"]["worker-a"]["rollback_skipped_reason"] == "fencing_lost"
    assert receipt["repos"]["downstream-b"]["status"] == "halted"
    # Subprocess was terminated promptly well before the 30s sleep finished.
    assert post_steal_elapsed < 10.0, f"Subprocess was not terminated on fencing loss (elapsed={post_steal_elapsed:.2f}s)"
    assert not post_loss_marker.exists(), "Subprocess continued mutating after fencing loss!"
    assert not rb_marker.exists(), "Stale rollback ran after fencing loss!"
    # Successor's lease remains undisturbed.
    assert any(item.owner_cid == "successor" for item in mgr.list_leases())


# ---------------------------------------------------------------------------
# P1-10: rollback_wave acquires fresh fenced leases & fails closed on contention
# ---------------------------------------------------------------------------


def test_p1_10_rollback_wave_acquires_fresh_fenced_leases_and_respects_contention(tmp_path: Path) -> None:
    lease_dir = tmp_path / "p1_10_leases"
    state_path = tmp_path / "state.json"
    mgr = ResourceLeaseManager(lease_dir)

    manifest = parse_manifest(
        {
            "name": "p1-10-rb",
            "repos": [
                {
                    "name": "svc",
                    "visibility": "public",
                    "required_leases": ["deploy-lock"],
                }
            ],
        }
    )

    # First run fails (no automatic rollback runner).
    run_receipt = fleet_run_wave(
        manifest,
        lease_dir=lease_dir,
        state_path=state_path,
        runner=lambda repo, tokens: False,
    )
    assert run_receipt["ok"] is False
    historical_token = run_receipt["repos"]["svc"]["fencing_tokens"]["deploy-lock"]
    assert historical_token == 1

    # 1. External active holder holds deploy-lock -> rollback_wave MUST NOT execute rollback.
    external = mgr.acquire("deploy-lock", ttl_seconds=60.0, owner_cid="active-owner")
    rb_called = False

    def _should_not_run(repo: FleetRepo, tokens: dict[str, int], reason: str) -> bool:
        nonlocal rb_called
        rb_called = True
        return True

    blocked_rb = fleet_rollback_wave(
        manifest,
        state_path=state_path,
        lease_dir=lease_dir,
        rollback_runner=_should_not_run,
    )
    assert blocked_rb["ok"] is False
    assert rb_called is False
    assert blocked_rb["rollback_results"]["svc"]["outcome"] == "lease_contention"
    # External holder's lease is untouched.
    assert mgr.verify("deploy-lock", external.fencing_token, owner_cid="active-owner")["ok"] is True

    # 2. Release external lease -> rollback_wave acquires a FRESH token (> external.fencing_token),
    # holds it during rollback execution, and releases it in finally.
    mgr.release("deploy-lock", owner_cid="active-owner", fencing_token=external.fencing_token)
    observed_tokens: dict[str, int] = {}
    lease_held_during_rb = False

    def _verified_rb(repo: FleetRepo, tokens: dict[str, int], reason: str) -> dict[str, Any]:
        nonlocal lease_held_during_rb
        observed_tokens.update(tokens)
        tok = tokens["deploy-lock"]
        check = mgr.verify("deploy-lock", tok)
        lease_held_during_rb = bool(check["ok"])
        return {"ok": True}

    ok_rb = fleet_rollback_wave(
        manifest,
        state_path=state_path,
        lease_dir=lease_dir,
        rollback_runner=_verified_rb,
    )
    assert ok_rb["ok"] is True
    assert lease_held_during_rb is True
    assert observed_tokens["deploy-lock"] > external.fencing_token > historical_token
    # Released cleanly in finally.
    assert mgr.list_leases() == []


# ---------------------------------------------------------------------------
# P1-11: Blocked repos never execute, never become ci_green, and halt dependents
# ---------------------------------------------------------------------------


def test_p1_11_blocked_repo_never_executes_and_halts_dependents(tmp_path: Path) -> None:
    down_marker = tmp_path / "down_ran.txt"
    manifest = parse_manifest(
        {
            "name": "p1-11-blocked",
            "repos": [
                {
                    "name": "blocked-up",
                    "visibility": "public",
                    "status": "blocked",
                    # Empty ci_command previously produced exec_ok=True / ci_green!
                },
                {
                    "name": "child-down",
                    "visibility": "public",
                    "depends_on": ["blocked-up"],
                    "ci_command": _py_cmd(f"from pathlib import Path; Path({str(down_marker)!r}).write_text('ran')"),
                },
                {
                    "name": "grandchild",
                    "visibility": "public",
                    "depends_on": ["child-down"],
                },
            ],
        }
    )

    receipt = fleet_run_wave(manifest, lease_dir=tmp_path / "leases", fail_fast=False)
    assert receipt["ok"] is False
    assert receipt["blocked_repos"] == ["blocked-up"]
    assert receipt["repos"]["blocked-up"]["status"] == "blocked"
    assert receipt["repos"]["blocked-up"]["ok"] is False
    assert receipt["repos"]["blocked-up"]["executed"] is False
    assert receipt["repos"]["child-down"]["status"] == "halted"
    assert receipt["repos"]["grandchild"]["status"] == "halted"
    assert not down_marker.exists()


# ---------------------------------------------------------------------------
# P1-12: Persisted rollback skips already-compensated and never-executed lanes
# ---------------------------------------------------------------------------


def test_p1_12_persisted_rollback_runs_once_and_skips_never_executed_lanes(tmp_path: Path) -> None:
    lease_dir = tmp_path / "p1_12_leases"
    state_path = tmp_path / "p1_12_state.json"

    manifest = parse_manifest(
        {
            "name": "p1-12-idempotent-rb",
            "repos": [
                {"name": "root", "visibility": "public"},
                {"name": "mid", "visibility": "public", "depends_on": ["root"]},
                {"name": "leaf", "visibility": "public", "depends_on": ["mid"]},
            ],
        }
    )

    # root executes and fails; automatic rollback does NOT run (no rollback_runner yet).
    # mid and leaf are halted and NEVER executed.
    run_receipt = fleet_run_wave(
        manifest,
        lease_dir=lease_dir,
        state_path=state_path,
        runner=lambda repo, tokens: repo.name != "root",
    )
    assert run_receipt["repos"]["root"]["executed"] is True
    assert run_receipt["repos"]["root"]["rollback_completed"] is False
    assert run_receipt["repos"]["mid"]["executed"] is False
    assert run_receipt["repos"]["leaf"]["executed"] is False

    # First rollback_wave: should compensate ONLY executed 'root', NOT never-executed 'mid'/'leaf'.
    calls_1: list[str] = []
    rb1 = fleet_rollback_wave(
        manifest,
        state_path=state_path,
        lease_dir=lease_dir,
        rollback_runner=lambda repo, tokens, reason: (calls_1.append(repo.name) or {"ok": True}),
    )
    assert rb1["ok"] is True
    assert calls_1 == ["root"]
    assert rb1["rolled_back_repos"] == ["root"]
    assert sorted(rb1["skipped_never_executed_repos"]) == ["leaf", "mid"]

    # Second rollback_wave against the same state: 'root' is ALREADY compensated -> 0 invocations!
    calls_2: list[str] = []
    rb2 = fleet_rollback_wave(
        manifest,
        state_path=state_path,
        lease_dir=lease_dir,
        rollback_runner=lambda repo, tokens, reason: (calls_2.append(repo.name) or {"ok": True}),
    )
    assert rb2["ok"] is True
    assert calls_2 == []
    assert rb2["rolled_back_repos"] == []
    assert rb2["already_rolled_back_repos"] == ["root"]
