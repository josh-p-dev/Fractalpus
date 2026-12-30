"""Real-behavior tests for the atomic shared lease broker and cross-repo fleet wave coordinator."""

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

from fractalpus.fleet import (
    VALID_STATUSES,
    FleetAirgapViolationError,
    FleetCycleError,
    FleetManifestError,
    FleetRepo,
    parse_manifest,
)
from fractalpus.fleet import plan as fleet_plan
from fractalpus.fleet import rollback_wave as fleet_rollback_wave
from fractalpus.fleet import run_wave as fleet_run_wave
from fractalpus.fleet import status as fleet_status
from fractalpus.resource_lease import (
    LeaseContentionError,
    LeaseFencingError,
    LeaseOwnershipError,
    ResourceLeaseManager,
    is_pid_alive,
)


def _run_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "fractalpus", *args],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        check=False,
    )


def _spawn_dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=10)
    assert proc.returncode == 0
    deadline = time.monotonic() + 5.0
    while is_pid_alive(proc.pid) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not is_pid_alive(proc.pid)
    return proc.pid


def _py_cmd(code: str) -> list[str]:
    return [sys.executable, "-c", code]


# ---------------------------------------------------------------------------
# 1. Atomic Shared Lease Broker
# ---------------------------------------------------------------------------


def test_lease_monotonic_fencing_tokens_across_cycles_and_restart(tmp_path: Path) -> None:
    lease_dir = tmp_path / "leases"
    mgr = ResourceLeaseManager(lease_dir)

    # Acquire -> release -> reacquire
    first = mgr.acquire("shared-db", ttl_seconds=60.0, owner_cid="c1")
    assert first.fencing_token >= 1
    assert mgr.release("shared-db", owner_cid="c1", fencing_token=first.fencing_token) is True

    second = mgr.acquire("shared-db", ttl_seconds=60.0, owner_cid="c2")
    assert second.fencing_token > first.fencing_token

    # Wait for TTL expiry -> reclaim via acquire
    assert mgr.release("shared-db", owner_cid="c2", fencing_token=second.fencing_token) is True
    third = mgr.acquire("shared-db", ttl_seconds=0.08, owner_cid="c3")
    assert third.fencing_token > second.fencing_token
    time.sleep(0.18)

    # Simulate broker restart with a brand-new manager instance
    restarted = ResourceLeaseManager(lease_dir)
    fourth = restarted.acquire("shared-db", ttl_seconds=60.0, owner_cid="c4")
    assert fourth.fencing_token > third.fencing_token

    # Dead-PID reclaim -> reacquire on yet another instance
    assert restarted.release("shared-db", owner_cid="c4", fencing_token=fourth.fencing_token) is True
    dead_pid = _spawn_dead_pid()
    fifth = restarted.acquire("shared-db", ttl_seconds=300.0, owner_pid=dead_pid, owner_cid="dead-c5")
    assert fifth.fencing_token > fourth.fencing_token

    restarted_again = ResourceLeaseManager(lease_dir)
    sixth = restarted_again.acquire("shared-db", ttl_seconds=60.0, owner_cid="c6")
    assert sixth.fencing_token > fifth.fencing_token

    # Verify strict monotonicity across all allocated tokens
    tokens = [first.fencing_token, second.fencing_token, third.fencing_token, fourth.fencing_token, fifth.fencing_token, sixth.fencing_token]
    assert tokens == sorted(set(tokens))

    # Release and verify watermark survives broker restart when no lease file exists
    assert restarted_again.release("shared-db", owner_cid="c6", fencing_token=sixth.fencing_token) is True
    post_restart = ResourceLeaseManager(lease_dir)
    seventh = post_restart.acquire("shared-db", ttl_seconds=60.0, owner_cid="c7")
    assert seventh.fencing_token > sixth.fencing_token


def test_lease_cross_process_atomic_contention(tmp_path: Path) -> None:
    lease_dir = tmp_path / "proc-leases"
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
        "    lease = mgr.acquire('race-res', ttl_seconds=60.0, owner_cid=cid)\n"
        "    result = {'won': True, 'cid': cid, 'token': lease.fencing_token}\n"
        "except LeaseContentionError as exc:\n"
        "    result = {'won': False, 'cid': cid, 'error': str(exc)}\n"
        "attempt_path.write_text(json.dumps(result), encoding='utf-8')\n"
        "# Keep the owning process alive until all contenders finish so dead_owner reclaim\n"
        "# does not hand the lease to a second contender after the winner exits.\n"
        "end_deadline = time.monotonic() + 15.0\n"
        "while not Path(done_path).exists() and time.monotonic() < end_deadline:\n"
        "    time.sleep(0.01)\n"
        "print(json.dumps(result))\n"
    )

    procs = [
        subprocess.Popen(
            [sys.executable, "-c", worker_script, str(lease_dir), str(go_file), str(done_file), f"proc-{i}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for i in range(num_procs)
    ]

    try:
        # Wait until every subprocess is spawned and ready at the barrier
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            ready = sum(1 for i in range(num_procs) if (tmp_path / f"ready_proc-{i}.flag").exists())
            if ready == num_procs:
                break
            time.sleep(0.02)
        else:
            pytest.fail("Subprocesses did not reach ready barrier in time")

        # Release all contenders simultaneously
        go_file.write_text("go", encoding="utf-8")

        # Wait until every contender has recorded its acquire attempt while all PIDs stay alive
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            finished = sum(1 for i in range(num_procs) if (tmp_path / f"done_proc-{i}.json").exists())
            if finished == num_procs:
                break
            time.sleep(0.02)
        else:
            pytest.fail("Subprocesses did not complete acquire attempts in time")

        # Verify lease is still held by the single winner before releasing processes
        mgr = ResourceLeaseManager(lease_dir)
        held = mgr.list_leases()
        assert len(held) == 1
    finally:
        done_file.write_text("done", encoding="utf-8")
        results: list[dict[str, Any]] = []
        for p in procs:
            try:
                out, err = p.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                p.kill()
                p.communicate(timeout=5)
                raise
            assert p.returncode == 0, f"worker failed: {err}"
            results.append(json.loads(out.strip()))

    winners = [r for r in results if r["won"]]
    losers = [r for r in results if not r["won"]]
    assert len(winners) == 1
    assert len(losers) == num_procs - 1
    assert winners[0]["token"] >= 1
    assert held[0].owner_cid == winners[0]["cid"]
    assert held[0].fencing_token == winners[0]["token"]


def test_lease_acquire_many_abba_no_deadlock_and_partial_rollback(tmp_path: Path) -> None:
    lease_dir = tmp_path / "multi-leases"
    mgr = ResourceLeaseManager(lease_dir)

    # AB-BA race across two threads with reversed orderings
    barrier = threading.Barrier(2)
    outcomes: list[tuple[str, bool, list[str]]] = []
    lock = threading.Lock()

    def _race(cid: str, order: list[str]) -> None:
        barrier.wait()
        try:
            leases = mgr.acquire_many(order, ttl_seconds=60.0, owner_cid=cid)
            with lock:
                outcomes.append((cid, True, [item.resource for item in leases]))
        except LeaseContentionError:
            with lock:
                outcomes.append((cid, False, []))

    t1 = threading.Thread(target=_race, args=("t-ba", ["res-b", "res-a"]))
    t2 = threading.Thread(target=_race, args=("t-ab", ["res-a", "res-b"]))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    assert not t1.is_alive() and not t2.is_alive(), "Deadlock detected in acquire_many"

    winners = [o for o in outcomes if o[1]]
    losers = [o for o in outcomes if not o[1]]
    assert len(winners) == 1
    assert len(losers) == 1
    assert sorted(winners[0][2]) == ["res-a", "res-b"]

    held = mgr.list_leases()
    assert {item.owner_cid for item in held} == {winners[0][0]}
    assert {item.resource for item in held} == {"res-a", "res-b"}

    # Clean up AB-BA leases with their fencing tokens
    mgr.release_many(
        ["res-a", "res-b"],
        fencing_tokens={item.resource: item.fencing_token for item in held},
        owner_cid=winners[0][0],
    )
    assert mgr.list_leases() == []

    # Partial rollback: pre-hold res-2, attempt [res-1, res-2, res-3]
    pre = mgr.acquire("res-2", ttl_seconds=60.0, owner_cid="blocker")
    prev_tokens = mgr.status()["fencing_tokens"]
    res1_before = int(prev_tokens.get("res-1", 0))

    with pytest.raises(LeaseContentionError):
        mgr.acquire_many(["res-1", "res-2", "res-3"], ttl_seconds=60.0, owner_cid="contender")

    # Only blocker holds res-2; res-1 and res-3 must NOT remain held
    held_after = mgr.list_leases()
    assert [(item.resource, item.owner_cid, item.fencing_token) for item in held_after] == [
        ("res-2", "blocker", pre.fencing_token)
    ]

    # Fencing token for res-1 advanced monotonically despite rollback
    res1_after = mgr.acquire("res-1", ttl_seconds=60.0, owner_cid="after-rollback")
    assert res1_after.fencing_token > res1_before + 1

    # Audit log must record acquire_multi_rollback for res-1
    rollback_events = [e for e in mgr.audit_entries("res-1") if e["event"] == "acquire_multi_rollback"]
    assert len(rollback_events) >= 1
    assert rollback_events[-1]["owner_cid"] == "contender"
    assert "res-2" in rollback_events[-1]["detail"]


def test_lease_renew_heartbeat_and_rejections(tmp_path: Path) -> None:
    mgr = ResourceLeaseManager(tmp_path / "renew-leases")
    held = mgr.acquire("hb-res", ttl_seconds=30.0, owner_cid="hb-owner")
    assert held.renew_count == 0

    renewed = mgr.renew("hb-res", fencing_token=held.fencing_token, ttl_seconds=90.0, owner_cid="hb-owner")
    assert renewed.fencing_token == held.fencing_token
    assert renewed.renew_count == 1
    assert renewed.ttl_seconds == 90.0
    assert renewed.expires_epoch_ns > held.expires_epoch_ns

    # Stale token rejected
    with pytest.raises(LeaseFencingError):
        mgr.renew("hb-res", fencing_token=held.fencing_token + 99, owner_cid="hb-owner")

    # Wrong owner rejected
    with pytest.raises(LeaseOwnershipError):
        mgr.renew("hb-res", fencing_token=held.fencing_token, owner_cid="wrong-owner")

    # Missing lease rejected
    with pytest.raises(LeaseOwnershipError):
        mgr.renew("no-such-res", fencing_token=1, owner_cid="hb-owner")

    # Expired lease rejected and reclaimed
    short = mgr.acquire("exp-hb", ttl_seconds=0.06, owner_cid="short-owner")
    time.sleep(0.15)
    with pytest.raises(LeaseFencingError):
        mgr.renew("exp-hb", fencing_token=short.fencing_token, owner_cid="short-owner")
    assert all(item.resource != "exp-hb" for item in mgr.list_leases())

    # Dead-owner lease rejected and reclaimed
    dead_pid = _spawn_dead_pid()
    dead_lease = mgr.acquire("dead-hb", ttl_seconds=300.0, owner_pid=dead_pid, owner_cid="dead-owner")
    with pytest.raises(LeaseFencingError):
        mgr.renew("dead-hb", fencing_token=dead_lease.fencing_token, owner_cid="dead-owner")
    assert all(item.resource != "dead-hb" for item in mgr.list_leases())


def test_lease_verify_all_statuses_and_release_fencing(tmp_path: Path) -> None:
    mgr = ResourceLeaseManager(tmp_path / "verify-leases")

    # not_held
    res_missing = mgr.verify("absent", 1)
    assert res_missing["ok"] is False
    assert res_missing["status"] == "not_held"

    # valid
    first = mgr.acquire("v-res", ttl_seconds=60.0, owner_cid="owner-a")
    ok_check = mgr.verify("v-res", first.fencing_token, owner_pid=os.getpid(), owner_cid="owner-a")
    assert ok_check["ok"] is True
    assert ok_check["status"] == "valid"

    # owner_mismatch (cid and pid)
    bad_cid = mgr.verify("v-res", first.fencing_token, owner_cid="other-cid")
    assert bad_cid["ok"] is False
    assert bad_cid["status"] == "owner_mismatch"

    bad_pid = mgr.verify("v-res", first.fencing_token, owner_pid=os.getpid() + 99999)
    assert bad_pid["ok"] is False
    assert bad_pid["status"] == "owner_mismatch"

    # release with stale token raises LeaseFencingError and keeps active lease intact
    with pytest.raises(LeaseFencingError):
        mgr.release("v-res", owner_cid="owner-a", fencing_token=first.fencing_token + 5)
    assert mgr.verify("v-res", first.fencing_token, owner_cid="owner-a")["ok"] is True

    # stale_token after release + reacquire
    assert mgr.release("v-res", owner_cid="owner-a", fencing_token=first.fencing_token) is True
    second = mgr.acquire("v-res", ttl_seconds=60.0, owner_cid="owner-b")
    stale_check = mgr.verify("v-res", first.fencing_token)
    assert stale_check["ok"] is False
    assert stale_check["status"] == "stale_token"
    assert stale_check["current_token"] == second.fencing_token

    # expired
    exp_lease = mgr.acquire("v-exp", ttl_seconds=0.06, owner_cid="owner-exp")
    time.sleep(0.15)
    exp_check = mgr.verify("v-exp", exp_lease.fencing_token)
    assert exp_check["ok"] is False
    assert exp_check["status"] == "expired"

    # dead_owner
    dead_pid = _spawn_dead_pid()
    dead_lease = mgr.acquire("v-dead", ttl_seconds=300.0, owner_pid=dead_pid, owner_cid="owner-dead")
    dead_check = mgr.verify("v-dead", dead_lease.fencing_token)
    assert dead_check["ok"] is False
    assert dead_check["status"] == "dead_owner"


def test_lease_audit_trail_and_status_summary(tmp_path: Path) -> None:
    mgr = ResourceLeaseManager(tmp_path / "audit-leases")
    dead_pid = _spawn_dead_pid()

    held = mgr.acquire("a-res", ttl_seconds=60.0, owner_cid="a1")
    mgr.renew("a-res", fencing_token=held.fencing_token, ttl_seconds=120.0, owner_cid="a1")
    # Trigger acquire_multi_rollback against a-res
    with pytest.raises(LeaseContentionError):
        mgr.acquire_many(["a-pre", "a-res"], ttl_seconds=60.0, owner_cid="a2")
    mgr.release("a-res", owner_cid="a1", fencing_token=held.fencing_token)

    # Acquire a dead-owner lease to verify reclaim audit + stale_count
    dead_lease = mgr.acquire("a-stale", ttl_seconds=300.0, owner_pid=dead_pid, owner_cid="dead")
    active_lease = mgr.acquire("a-live", ttl_seconds=60.0, owner_cid="live")

    st = mgr.status()
    assert st["ok"] is True
    assert st["active_count"] == 1
    assert st["stale_count"] == 1
    assert st["fencing_tokens"]["a-res"] == held.fencing_token
    assert st["fencing_tokens"]["a-stale"] == dead_lease.fencing_token
    assert st["fencing_tokens"]["a-live"] == active_lease.fencing_token

    reclaimed = mgr.reclaim()
    assert len(reclaimed) == 1
    assert reclaimed[0]["resource"] == "a-stale"

    events = [e["event"] for e in mgr.audit_entries()]
    for expected in ("acquire", "renew", "acquire_multi_rollback", "release", "reclaim"):
        assert expected in events

    # Check relative order for a-res lifecycle
    a_res_events = [e["event"] for e in mgr.audit_entries("a-res")]
    assert a_res_events == ["acquire", "renew", "release"]


def test_lease_no_invented_hard_caps_over_30_resources(tmp_path: Path) -> None:
    mgr = ResourceLeaseManager(tmp_path / "many-leases")
    names = [f"resource-{i:02d}" for i in range(36)]
    leases = mgr.acquire_many(names, ttl_seconds=60.0, owner_cid="bulk-owner")
    assert len(leases) == 36
    assert mgr.status()["active_count"] == 36

    released = mgr.release_many(
        names,
        fencing_tokens={item.resource: item.fencing_token for item in leases},
        owner_cid="bulk-owner",
    )
    assert all(released.values())
    assert mgr.status()["active_count"] == 0


def test_lease_cli_full_roundtrip(tmp_path: Path) -> None:
    lease_dir = str(tmp_path / "cli-full")
    alive_pid = str(os.getpid())

    # Single acquire with alive owner PID so verify sees active lease
    acq = _run_cli(
        "lease", "acquire", "cli-one",
        "--ttl", "60",
        "--owner-pid", alive_pid,
        "--owner-cid", "cid-one",
        "--lease-dir", lease_dir,
        "--json",
    )
    assert acq.returncode == 0, acq.stderr
    acq_data = json.loads(acq.stdout)
    assert acq_data["ok"] is True
    tok = acq_data["lease"]["fencing_token"]

    # Multi-resource acquire
    macq = _run_cli(
        "lease", "acquire", "cli-m1", "cli-m2",
        "--ttl", "60",
        "--owner-pid", alive_pid,
        "--owner-cid", "cid-m",
        "--lease-dir", lease_dir,
        "--json",
    )
    assert macq.returncode == 0, macq.stderr
    macq_data = json.loads(macq.stdout)
    assert macq_data["ok"] is True
    assert sorted(item["resource"] for item in macq_data["leases"]) == ["cli-m1", "cli-m2"]

    # Status
    st = _run_cli("lease", "status", "--lease-dir", lease_dir, "--json")
    assert st.returncode == 0, st.stderr
    st_data = json.loads(st.stdout)
    assert st_data["ok"] is True
    assert st_data["active_count"] == 3

    # Renew via heartbeat alias
    ren = _run_cli(
        "lease", "heartbeat", "cli-one",
        "--fencing-token", str(tok),
        "--ttl", "120",
        "--owner-pid", alive_pid,
        "--owner-cid", "cid-one",
        "--lease-dir", lease_dir,
        "--json",
    )
    assert ren.returncode == 0, ren.stderr
    ren_data = json.loads(ren.stdout)
    assert ren_data["ok"] is True
    assert ren_data["lease"]["renew_count"] == 1

    # Verify valid -> exit 0
    ver_ok = _run_cli(
        "lease", "verify", "cli-one",
        "--fencing-token", str(tok),
        "--owner-pid", alive_pid,
        "--owner-cid", "cid-one",
        "--lease-dir", lease_dir,
        "--json",
    )
    assert ver_ok.returncode == 0, ver_ok.stderr
    assert json.loads(ver_ok.stdout)["status"] == "valid"

    # Verify stale token -> exit 1
    ver_bad = _run_cli(
        "lease", "verify", "cli-one",
        "--fencing-token", str(tok + 42),
        "--lease-dir", lease_dir,
        "--json",
    )
    assert ver_bad.returncode == 1
    assert json.loads(ver_bad.stdout)["status"] == "stale_token"

    # Audit
    aud = _run_cli("lease", "audit", "cli-one", "--lease-dir", lease_dir, "--json")
    assert aud.returncode == 0, aud.stderr
    aud_events = [e["event"] for e in json.loads(aud.stdout)["entries"]]
    assert aud_events == ["acquire", "renew"]

    # Release with fencing token & owner-cid
    rel = _run_cli(
        "lease", "release", "cli-one",
        "--fencing-token", str(tok),
        "--owner-pid", alive_pid,
        "--owner-cid", "cid-one",
        "--lease-dir", lease_dir,
        "--json",
    )
    assert rel.returncode == 0, rel.stderr
    assert json.loads(rel.stdout)["released"] is True

    # Acquire a lease owned by a confirmed dead PID and reclaim it via CLI
    dead_pid = str(_spawn_dead_pid())
    dead_acq = _run_cli(
        "lease", "acquire", "cli-dead",
        "--ttl", "60",
        "--owner-pid", dead_pid,
        "--owner-cid", "dead-cid",
        "--lease-dir", lease_dir,
        "--json",
    )
    assert dead_acq.returncode == 0, dead_acq.stderr
    rec = _run_cli("lease", "reclaim", "cli-dead", "--lease-dir", lease_dir, "--json")
    assert rec.returncode == 0, rec.stderr
    rec_data = json.loads(rec.stdout)
    assert len(rec_data["reclaimed"]) == 1
    assert rec_data["reclaimed"][0]["resource"] == "cli-dead"

    # Clean up remaining leases using per-resource fencing tokens
    tok_pairs = ",".join(f"{item['resource']}={item['fencing_token']}" for item in macq_data["leases"])
    rel_multi = _run_cli(
        "lease", "release", "cli-m1", "cli-m2",
        "--fencing-tokens", tok_pairs,
        "--owner-pid", alive_pid,
        "--owner-cid", "cid-m",
        "--lease-dir", lease_dir,
        "--json",
    )
    assert rel_multi.returncode == 0, rel_multi.stderr


# ---------------------------------------------------------------------------
# 2. Cross-Repo Fleet Wave Coordinator
# ---------------------------------------------------------------------------


def test_fleet_manifest_parsing_leases_commands_and_statuses() -> None:
    manifest = parse_manifest(
        {
            "name": "parsed-fleet",
            "repos": [
                {
                    "name": "alpha",
                    "visibility": "public",
                    "status": "running",
                    "required_leases": ["db-mig", "gpu-0"],
                    "shared_resources": ["gpu-0", "cache-1"],
                    "lease_ttl_seconds": 45.5,
                    "ci_command": [sys.executable, "-c", "print('ok')"],
                    "rollback_command": "echo rollback-alpha",
                },
                {
                    "name": "beta",
                    "visibility": "public",
                    "status": "halted",
                    "depends_on": ["alpha"],
                },
                {
                    "name": "gamma",
                    "visibility": "public",
                    "status": "rolled_back",
                },
                {
                    "name": "delta",
                    "visibility": "public",
                    "status": "skipped",
                },
            ],
        }
    )
    by_name = manifest.by_name()
    assert by_name["alpha"].required_leases == ("db-mig", "gpu-0", "cache-1")
    assert by_name["alpha"].lease_ttl_seconds == 45.5
    assert by_name["alpha"].ci_command == (sys.executable, "-c", "print('ok')")
    assert by_name["alpha"].rollback_command == ("echo", "rollback-alpha")
    assert {"running", "failed", "halted", "rolled_back", "skipped"}.issubset(VALID_STATUSES)

    # Invalid resource name fails closed
    with pytest.raises(FleetManifestError, match="invalid lease resource"):
        parse_manifest(
            {
                "repos": [
                    {
                        "name": "bad-res",
                        "visibility": "public",
                        "required_leases": ["../escape"],
                    }
                ]
            }
        )

    # Invalid TTL values fail closed
    for bad_ttl in (0, -5, True, "30", float("inf")):
        with pytest.raises(FleetManifestError, match="lease_ttl_seconds"):
            parse_manifest(
                {
                    "repos": [
                        {
                            "name": "bad-ttl",
                            "visibility": "public",
                            "lease_ttl_seconds": bad_ttl,
                        }
                    ]
                }
            )


def test_fleet_plan_wave_details_shared_leases_and_fail_closed_guards(tmp_path: Path) -> None:
    manifest = parse_manifest(
        {
            "name": "diamond",
            "repos": [
                {"name": "core", "visibility": "public", "required_leases": ["schema"]},
                {"name": "sdk", "visibility": "public", "depends_on": ["core"], "required_leases": ["npm"]},
                {"name": "cli", "visibility": "public", "depends_on": ["core"], "required_leases": ["pypi"]},
                {"name": "app", "visibility": "public", "depends_on": ["sdk", "cli"], "required_leases": ["schema"]},
            ],
        }
    )
    plan_out = fleet_plan(manifest)
    assert plan_out["ok"] is True
    assert plan_out["waves"] == [["core"], ["cli", "sdk"], ["app"]]
    assert plan_out["shared_leases"] == ["npm", "pypi", "schema"]
    assert len(plan_out["wave_details"]) == 3
    assert plan_out["wave_details"][0]["repos"][0]["required_leases"] == ["schema"]

    # Cycle detection
    cyclic = parse_manifest(
        {
            "repos": [
                {"name": "x", "visibility": "public", "depends_on": ["y"]},
                {"name": "y", "visibility": "public", "depends_on": ["x"]},
            ]
        }
    )
    with pytest.raises(FleetCycleError):
        fleet_plan(cyclic)

    # Unknown dependency
    unknown_dep = parse_manifest(
        {"repos": [{"name": "solo", "visibility": "public", "depends_on": ["missing"]}]}
    )
    with pytest.raises(FleetManifestError, match="missing"):
        fleet_plan(unknown_dep)

    # Public -> private airgap rejection happens BEFORE any lease or command executes
    marker = tmp_path / "should_not_exist.txt"
    airgap_bad = parse_manifest(
        {
            "repos": [
                {"name": "priv-core", "visibility": "private", "required_leases": ["priv-lock"]},
                {
                    "name": "pub-leaf",
                    "visibility": "public",
                    "depends_on": ["priv-core"],
                    "required_leases": ["pub-lock"],
                    "ci_command": _py_cmd(f"from pathlib import Path; Path({str(marker)!r}).write_text('ran')"),
                },
            ]
        }
    )
    lease_dir = tmp_path / "airgap-leases"
    with pytest.raises(FleetAirgapViolationError):
        fleet_run_wave(airgap_bad, lease_dir=lease_dir)
    assert not marker.exists()
    assert ResourceLeaseManager(lease_dir).list_leases() == []


def test_fleet_parallel_wave_execution_and_ordering(tmp_path: Path) -> None:
    manifest = parse_manifest(
        {
            "name": "parallel-wave",
            "repos": [
                {"name": "w0-a", "visibility": "public"},
                {"name": "w0-b", "visibility": "public"},
                {"name": "w1-join", "visibility": "public", "depends_on": ["w0-a", "w0-b"]},
            ],
        }
    )
    barrier = threading.Barrier(2, timeout=5.0)
    events: list[str] = []
    lock = threading.Lock()

    def _runner(repo: FleetRepo, tokens: dict[str, int]) -> dict[str, Any]:
        if repo.name in {"w0-a", "w0-b"}:
            # Proves real concurrent execution in Wave 0; times out if run serially
            barrier.wait()
        with lock:
            events.append(repo.name)
        return {"ok": True}

    receipt = fleet_run_wave(manifest, lease_dir=tmp_path / "leases", runner=_runner)
    assert receipt["ok"] is True
    assert set(events[:2]) == {"w0-a", "w0-b"}
    assert events[2] == "w1-join"


def test_fleet_lease_lifecycle_heartbeat_and_cleanup(tmp_path: Path) -> None:
    lease_dir = tmp_path / "hb-leases"
    manifest = parse_manifest(
        {
            "name": "hb-fleet",
            "repos": [
                {
                    "name": "ok-lane",
                    "visibility": "public",
                    "required_leases": ["shared-hb"],
                    "lease_ttl_seconds": 0.6,
                },
                {
                    "name": "err-lane",
                    "visibility": "public",
                    "depends_on": ["ok-lane"],
                    "required_leases": ["err-lock"],
                },
            ],
        }
    )
    mgr = ResourceLeaseManager(lease_dir)
    observed: dict[str, Any] = {}

    def _runner(repo: FleetRepo, tokens: dict[str, int]) -> dict[str, Any]:
        if repo.name == "ok-lane":
            assert "shared-hb" in tokens
            observed["ok_token"] = tokens["shared-hb"]
            # Allow heartbeat thread to renew at least once
            time.sleep(0.25)
            held = [item for item in mgr.list_leases() if item.resource == "shared-hb"]
            assert len(held) == 1
            observed["renew_count"] = held[0].renew_count
            return {"ok": True}
        raise RuntimeError("boom inside runner")

    receipt = fleet_run_wave(
        manifest,
        lease_dir=lease_dir,
        heartbeat_interval_seconds=0.05,
        runner=_runner,
    )
    assert receipt["ok"] is False
    assert receipt["repos"]["ok-lane"]["status"] == "ci_green"
    assert receipt["repos"]["ok-lane"]["fencing_tokens"]["shared-hb"] == observed["ok_token"]
    assert observed["renew_count"] >= 1
    assert receipt["repos"]["ok-lane"]["released_leases"] == {"shared-hb": True}

    # Failing lane must also release its lease in finally
    assert receipt["repos"]["err-lane"]["status"] == "failed"
    assert receipt["repos"]["err-lane"]["outcome"] == "exception"
    assert receipt["repos"]["err-lane"]["released_leases"] == {"err-lock": True}
    assert mgr.list_leases() == []


def test_fleet_lease_contention_fails_closed_and_halts_downstream(tmp_path: Path) -> None:
    lease_dir = tmp_path / "contention-leases"
    mgr = ResourceLeaseManager(lease_dir)
    blocker = mgr.acquire("contended-lock", ttl_seconds=60.0, owner_cid="external-holder")

    manifest = parse_manifest(
        {
            "name": "contention",
            "repos": [
                {"name": "up", "visibility": "public", "required_leases": ["contended-lock"]},
                {"name": "down", "visibility": "public", "depends_on": ["up"], "required_leases": ["down-lock"]},
            ],
        }
    )
    executed: list[str] = []

    def _runner(repo: FleetRepo, tokens: dict[str, int]) -> bool:
        executed.append(repo.name)
        return True

    receipt = fleet_run_wave(manifest, lease_dir=lease_dir, runner=_runner)
    assert receipt["ok"] is False
    assert executed == []
    assert receipt["repos"]["up"]["outcome"] == "lease_contention"
    assert receipt["repos"]["down"]["status"] == "halted"
    assert receipt["repos"]["down"]["halted_by"] == ["up"]
    # External holder's lease remains undisturbed
    assert mgr.verify("contended-lock", blocker.fencing_token, owner_cid="external-holder")["ok"] is True


def test_fleet_fencing_loss_mid_run_fails_closed(tmp_path: Path) -> None:
    lease_dir = tmp_path / "fencing-loss-leases"
    mgr = ResourceLeaseManager(lease_dir)

    manifest = parse_manifest(
        {
            "name": "fencing-loss",
            "repos": [
                {"name": "up", "visibility": "public", "required_leases": ["fragile-lock"]},
                {"name": "down", "visibility": "public", "depends_on": ["up"]},
            ],
        }
    )
    executed: list[str] = []

    def _runner(repo: FleetRepo, tokens: dict[str, int]) -> bool:
        executed.append(repo.name)
        if repo.name == "up":
            # Simulate force-reclaim / steal mid-execution
            assert mgr.release("fragile-lock", force=True) is True
            stolen = mgr.acquire("fragile-lock", ttl_seconds=60.0, owner_cid="thief")
            assert stolen.fencing_token > tokens["fragile-lock"]
        return True

    receipt = fleet_run_wave(manifest, lease_dir=lease_dir, runner=_runner)
    assert receipt["ok"] is False
    assert executed == ["up"]
    assert receipt["repos"]["up"]["status"] == "failed"
    assert receipt["repos"]["up"]["outcome"] == "fencing_lost"
    assert receipt["repos"]["down"]["status"] == "halted"
    assert receipt["repos"]["down"]["halted_by"] == ["up"]
    # Thief's lease must NOT be released by the fenced-out lane
    assert any(item.owner_cid == "thief" for item in mgr.list_leases())


def test_fleet_upstream_failure_halts_downstream_and_supports_rollback(tmp_path: Path) -> None:
    lease_dir = tmp_path / "fail-leases"
    down_marker = tmp_path / "down_ran.txt"
    rb_marker = tmp_path / "rb_ran.txt"

    manifest = parse_manifest(
        {
            "name": "cascade",
            "repos": [
                {
                    "name": "w0",
                    "visibility": "public",
                    "ci_command": _py_cmd("import sys; sys.stderr.write('boom'); sys.exit(2)"),
                    "rollback_command": _py_cmd(f"from pathlib import Path; Path({str(rb_marker)!r}).write_text('rolled')"),
                },
                {
                    "name": "w1",
                    "visibility": "public",
                    "depends_on": ["w0"],
                    "required_leases": ["w1-lock"],
                    "ci_command": _py_cmd(f"from pathlib import Path; Path({str(down_marker)!r}).write_text('bad')"),
                },
                {
                    "name": "w2",
                    "visibility": "public",
                    "depends_on": ["w1"],
                    "ci_command": _py_cmd(f"from pathlib import Path; Path({str(down_marker)!r}).write_text('bad')"),
                },
            ],
        }
    )

    receipt = fleet_run_wave(manifest, lease_dir=lease_dir)
    assert receipt["ok"] is False
    assert not down_marker.exists()
    assert rb_marker.exists()
    assert receipt["repos"]["w0"]["status"] == "rolled_back"
    assert receipt["rolled_back_repos"] == ["w0"]
    assert receipt["repos"]["w1"]["status"] == "halted"
    assert receipt["repos"]["w1"]["halted_by"] == ["w0"]
    assert receipt["repos"]["w2"]["status"] == "halted"
    assert receipt["repos"]["w2"]["halted_by"] == ["w1"]
    assert ResourceLeaseManager(lease_dir).list_leases() == []


def test_fleet_fail_fast_true_vs_false(tmp_path: Path) -> None:
    manifest = parse_manifest(
        {
            "name": "branches",
            "repos": [
                {"name": "bad-root", "visibility": "public"},
                {"name": "bad-child", "visibility": "public", "depends_on": ["bad-root"]},
                {"name": "good-root", "visibility": "public"},
                {"name": "good-child", "visibility": "public", "depends_on": ["good-root"]},
            ],
        }
    )

    def _runner(repo: FleetRepo, tokens: dict[str, int]) -> bool:
        return repo.name != "bad-root"

    # fail_fast=False: good-child still runs even though bad-root failed
    ff_false = fleet_run_wave(manifest, lease_dir=tmp_path / "l1", fail_fast=False, runner=_runner)
    assert ff_false["ok"] is False
    assert ff_false["repos"]["bad-root"]["status"] == "failed"
    assert ff_false["repos"]["bad-child"]["status"] == "halted"
    assert ff_false["repos"]["good-root"]["status"] == "ci_green"
    assert ff_false["repos"]["good-child"]["status"] == "ci_green"

    # fail_fast=True: unrelated Wave 1 repo (good-child) is skipped
    ff_true = fleet_run_wave(manifest, lease_dir=tmp_path / "l2", fail_fast=True, runner=_runner)
    assert ff_true["ok"] is False
    assert ff_true["repos"]["bad-root"]["status"] == "failed"
    assert ff_true["repos"]["bad-child"]["status"] == "halted"
    assert ff_true["repos"]["good-child"]["status"] == "skipped"


def test_fleet_state_persistence_status_overlay_and_reverse_rollback_wave(tmp_path: Path) -> None:
    lease_dir = tmp_path / "rb-leases"
    state_path = tmp_path / "wave_state.json"

    # Leave a stale dead-PID lease to verify rollback_wave reclaims it
    dead_pid = _spawn_dead_pid()
    mgr = ResourceLeaseManager(lease_dir)
    mgr.acquire("stale-wave-lock", ttl_seconds=300.0, owner_pid=dead_pid, owner_cid="crashed-lane")

    manifest = parse_manifest(
        {
            "name": "rb-dag",
            "repos": [
                {"name": "root", "visibility": "public"},
                {"name": "mid", "visibility": "public", "depends_on": ["root"]},
                {"name": "leaf", "visibility": "public", "depends_on": ["mid"]},
            ],
        }
    )

    run_receipt = fleet_run_wave(
        manifest,
        lease_dir=lease_dir,
        state_path=state_path,
        runner=lambda repo, tokens: repo.name != "root",
    )
    assert run_receipt["ok"] is False
    assert state_path.is_file()

    # fleet_status overlays last_outcome & halted_by from persisted state
    st = fleet_status(manifest, state_path=state_path)
    assert st["repos"]["root"]["last_outcome"] == "runner_failed"
    assert st["repos"]["mid"]["halted_by"] == ["root"]
    assert "run_state" in st

    # rollback_wave compensates executed 'root' and skips never-executed 'mid'/'leaf'
    rb_order: list[str] = []

    def _rb(repo: FleetRepo, tokens: dict[str, int], reason: str) -> dict[str, Any]:
        rb_order.append(repo.name)
        return {"ok": True, "repo": repo.name}

    rb_receipt = fleet_rollback_wave(
        manifest,
        state_path=state_path,
        lease_dir=lease_dir,
        rollback_runner=_rb,
    )
    assert rb_receipt["ok"] is True
    assert rb_order == ["root"]
    assert rb_receipt["rolled_back_repos"] == ["root"]
    assert sorted(rb_receipt["skipped_never_executed_repos"]) == ["leaf", "mid"]
    assert len(rb_receipt["reclaimed_leases"]) == 1
    assert rb_receipt["reclaimed_leases"][0]["resource"] == "stale-wave-lock"

    # Without state file, explicit failed_repos rolls back in reverse topological order: leaf -> mid -> root
    rb_order_all: list[str] = []
    rb_all = fleet_rollback_wave(
        manifest,
        failed_repos=["root"],
        lease_dir=lease_dir,
        rollback_runner=lambda repo, tokens, reason: (rb_order_all.append(repo.name) or {"ok": True}),
    )
    assert rb_all["ok"] is True
    assert rb_order_all == ["leaf", "mid", "root"]
    assert rb_all["rolled_back_repos"] == ["leaf", "mid", "root"]


def test_fleet_cli_full_roundtrip(tmp_path: Path) -> None:
    lease_dir = str(tmp_path / "cli-fleet-leases")
    state_file = str(tmp_path / "cli-fleet-state.json")

    green_manifest = tmp_path / "green.json"
    green_manifest.write_text(
        json.dumps(
            {
                "name": "cli-green",
                "repos": [
                    {
                        "name": "base",
                        "visibility": "public",
                        "required_leases": ["base-lock"],
                        "ci_command": _py_cmd("print('base-ok')"),
                    },
                    {
                        "name": "app",
                        "visibility": "public",
                        "depends_on": ["base"],
                        "ci_command": _py_cmd("print('app-ok')"),
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    p = _run_cli("fleet", "plan", "--manifest", str(green_manifest), "--json")
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout)["waves"] == [["base"], ["app"]]

    # Dry run
    dr = _run_cli(
        "fleet", "wave",
        "--manifest", str(green_manifest),
        "--lease-dir", lease_dir,
        "--dry-run",
        "--json",
    )
    assert dr.returncode == 0, dr.stderr
    assert json.loads(dr.stdout)["dry_run"] is True

    # Real run
    run_ok = _run_cli(
        "fleet", "run",
        "--manifest", str(green_manifest),
        "--lease-dir", lease_dir,
        "--state", state_file,
        "--json",
    )
    assert run_ok.returncode == 0, run_ok.stderr
    assert json.loads(run_ok.stdout)["ok"] is True

    # Status --state
    st = _run_cli("fleet", "status", "--manifest", str(green_manifest), "--state", state_file, "--json")
    assert st.returncode == 0, st.stderr
    st_data = json.loads(st.stdout)
    assert st_data["repos"]["base"]["last_outcome"] == "passed"
    assert st_data["repos"]["app"]["last_outcome"] == "passed"

    # Verify
    ver = _run_cli("fleet", "verify", "--manifest", str(green_manifest), "--json")
    assert ver.returncode == 0, ver.stderr
    assert json.loads(ver.stdout)["ok"] is True

    # Failing upstream manifest + rollback via CLI alias 'halt'
    rb_marker = tmp_path / "cli_rb.txt"
    fail_state = str(tmp_path / "cli-fail-state.json")
    fail_manifest = tmp_path / "fail.json"
    fail_manifest.write_text(
        json.dumps(
            {
                "name": "cli-fail",
                "repos": [
                    {
                        "name": "up",
                        "visibility": "public",
                        "ci_command": _py_cmd("import sys; sys.exit(1)"),
                        "rollback_command": _py_cmd(f"from pathlib import Path; Path({str(rb_marker)!r}).write_text('rb')"),
                    },
                    {
                        "name": "down",
                        "visibility": "public",
                        "depends_on": ["up"],
                        "ci_command": _py_cmd("print('should-not-run')"),
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    run_fail = _run_cli(
        "fleet", "run",
        "--manifest", str(fail_manifest),
        "--lease-dir", lease_dir,
        "--state", fail_state,
        "--json",
    )
    assert run_fail.returncode == 1
    fail_data = json.loads(run_fail.stdout)
    assert fail_data["repos"]["down"]["status"] == "halted"
    assert rb_marker.exists()

    rb = _run_cli(
        "fleet", "halt",
        "--manifest", str(fail_manifest),
        "--lease-dir", lease_dir,
        "--state", fail_state,
        "--json",
    )
    assert rb.returncode == 0, rb.stderr
    rb_data = json.loads(rb.stdout)
    assert rb_data["ok"] is True
    # 'up' was already compensated during fleet run, so halt does not replay it.
    assert "up" in rb_data["already_rolled_back_repos"]
    assert rb_data["rolled_back_repos"] == []

    # Cycle & airgap return exit code 1
    cycle_manifest = tmp_path / "cycle.json"
    cycle_manifest.write_text(
        json.dumps(
            {
                "repos": [
                    {"name": "a", "visibility": "public", "depends_on": ["b"]},
                    {"name": "b", "visibility": "public", "depends_on": ["a"]},
                ]
            }
        ),
        encoding="utf-8",
    )
    assert _run_cli("fleet", "plan", "--manifest", str(cycle_manifest), "--json").returncode == 1

    airgap_manifest = tmp_path / "airgap.json"
    airgap_manifest.write_text(
        json.dumps(
            {
                "repos": [
                    {"name": "priv", "visibility": "private"},
                    {"name": "pub", "visibility": "public", "depends_on": ["priv"]},
                ]
            }
        ),
        encoding="utf-8",
    )
    assert _run_cli("fleet", "plan", "--manifest", str(airgap_manifest), "--json").returncode == 1
