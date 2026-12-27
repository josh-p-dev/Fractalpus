"""Blood 1D Autopilot native daemon contract, replay, and 10-worker bsqlite stress tests."""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
AUTOPILOT_DIR = REPO_ROOT / "fractalpus-native" / "autopilot"
DEFAULT_BLOOD_BIN = Path(r"D:\Fractalpus-ops\research\blood\l2_b\bin\bin\blood.exe")


def _discover_blood_bin() -> Path | None:
    env_bin = os.environ.get("BLOOD_BIN")
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p
    which_bin = shutil.which("blood")
    if which_bin:
        p = Path(which_bin)
        if p.is_file():
            return p
    if DEFAULT_BLOOD_BIN.is_file():
        return DEFAULT_BLOOD_BIN
    return None


def _rpc_call(port: int, payload: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
    raw = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(raw)
        chunks: list[bytes] = []
        while True:
            data = sock.recv(65536)
            if not data:
                break
            chunks.append(data)
            if b"\n" in data:
                break
    text = b"".join(chunks).decode("utf-8").strip()
    assert text, f"Empty RPC response for {payload}"
    first_line = text.splitlines()[0]
    return json.loads(first_line)


def _wait_for_ready(ready_file: Path, proc: subprocess.Popen[str], timeout: float = 15.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            stdout, stderr = proc.communicate(timeout=5)
            raise AssertionError(
                f"Daemon exited prematurely with code {proc.returncode}\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}"
            )
        if ready_file.is_file():
            try:
                content = ready_file.read_text(encoding="utf-8").strip()
                if content:
                    data = json.loads(content)
                    if data.get("ok") and int(data.get("port", 0)) > 0:
                        return data
            except (OSError, json.JSONDecodeError):
                pass
        time.sleep(0.05)
    proc.kill()
    stdout, stderr = proc.communicate(timeout=5)
    raise AssertionError(
        f"Timed out waiting for ready file {ready_file}\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}"
    )


def _stress_worker(port: int, worker_id: int, scope_key: str) -> dict[str, Any]:
    """Top-level picklable worker for ProcessPoolExecutor (25+ mixed RPC ops per worker)."""
    ops_run = 0
    unexpected_errors: list[str] = []
    lockfile_errors: list[str] = []
    expired_settled_count = 0
    already_settled_count = 0
    expired_commit_refusals = 0
    over_budget_refusals = 0

    def _check_err(resp: dict[str, Any], op_name: str) -> None:
        err = str(resp.get("error", ""))
        if "LockFileEx" in err or "lock" in err.lower() and "busy" in err.lower():
            lockfile_errors.append(f"w{worker_id}:{op_name}:{err}")

    # 1. 6 reserve -> commit pairs (12 ops)
    for i in range(6):
        rid = f"w{worker_id}-commit-{i}"
        r1 = _rpc_call(
            port,
            {
                "op": "reserve",
                "reservation_id": rid,
                "agent_id": f"worker-{worker_id}",
                "scope_key": scope_key,
                "amount": 100,
                "ttl_sec": 300,
                "now_sec": 1000,
            },
        )
        ops_run += 1
        _check_err(r1, "reserve")
        if not r1.get("ok"):
            unexpected_errors.append(f"reserve {rid}: {r1}")
            continue

        r2 = _rpc_call(
            port,
            {
                "op": "commit",
                "reservation_id": rid,
                "actual_amount": 80,
                "now_sec": 1010,
            },
        )
        ops_run += 1
        _check_err(r2, "commit")
        if not r2.get("ok") or r2.get("state") != "COMMITTED":
            unexpected_errors.append(f"commit {rid}: {r2}")

    # 2. 4 reserve -> rollback pairs (8 ops)
    for i in range(4):
        rid = f"w{worker_id}-rb-{i}"
        r1 = _rpc_call(
            port,
            {
                "op": "reserve",
                "reservation_id": rid,
                "agent_id": f"worker-{worker_id}",
                "scope_key": scope_key,
                "amount": 50,
                "ttl_sec": 300,
                "now_sec": 1000,
            },
        )
        ops_run += 1
        _check_err(r1, "reserve_rb")
        if not r1.get("ok"):
            unexpected_errors.append(f"reserve_rb {rid}: {r1}")
            continue

        r2 = _rpc_call(
            port,
            {
                "op": "rollback",
                "reservation_id": rid,
                "reason": "stress_rollback",
            },
        )
        ops_run += 1
        _check_err(r2, "rollback")
        if not r2.get("ok") or r2.get("state") != "ROLLED_BACK":
            unexpected_errors.append(f"rollback {rid}: {r2}")

    # 3. 1 active reservation left RESERVED (1 op)
    rid_live = f"w{worker_id}-live"
    r_live = _rpc_call(
        port,
        {
            "op": "reserve",
            "reservation_id": rid_live,
            "agent_id": f"worker-{worker_id}",
            "scope_key": scope_key,
            "amount": 40,
            "ttl_sec": 300,
            "now_sec": 1000,
        },
    )
    ops_run += 1
    _check_err(r_live, "reserve_live")
    if not r_live.get("ok"):
        unexpected_errors.append(f"reserve_live {rid_live}: {r_live}")

    # 4. Concurrent double-expire_settle on shared expiring reservations (3 ops)
    for shared_idx in (0, 1, 2):
        rid_exp = f"shared-exp-{shared_idx}"
        r_exp = _rpc_call(
            port,
            {
                "op": "expire_settle",
                "reservation_id": rid_exp,
                "now_sec": 1050,
            },
        )
        ops_run += 1
        _check_err(r_exp, "expire_settle")
        if not r_exp.get("ok") or r_exp.get("state") != "EXPIRED_SETTLED":
            unexpected_errors.append(f"expire_settle {rid_exp}: {r_exp}")
        else:
            if r_exp.get("settled"):
                expired_settled_count += 1
            if r_exp.get("already_settled"):
                already_settled_count += 1

    # 5. Post-expiry commit refusal (1 op)
    r_post_exp = _rpc_call(
        port,
        {
            "op": "commit",
            "reservation_id": "shared-exp-0",
            "actual_amount": 10,
            "now_sec": 1060,
        },
    )
    ops_run += 1
    _check_err(r_post_exp, "post_expiry_commit")
    if r_post_exp.get("ok") is False and r_post_exp.get("error") == "expired_cannot_commit":
        expired_commit_refusals += 1
    else:
        unexpected_errors.append(f"post_expiry_commit: {r_post_exp}")

    # 6. Over-budget refusal (1 op)
    r_over = _rpc_call(
        port,
        {
            "op": "reserve",
            "reservation_id": f"w{worker_id}-over",
            "agent_id": f"worker-{worker_id}",
            "scope_key": scope_key,
            "amount": 999_999_999,
            "ttl_sec": 60,
            "now_sec": 1000,
        },
    )
    ops_run += 1
    _check_err(r_over, "over_budget")
    if r_over.get("ok") is False and r_over.get("error") == "insufficient_budget":
        over_budget_refusals += 1
    else:
        unexpected_errors.append(f"over_budget: {r_over}")

    # 7. Summary check (1 op) -> total 27 ops per worker (270 across 10 workers)
    r_sum = _rpc_call(port, {"op": "summary", "scope_key": scope_key})
    ops_run += 1
    _check_err(r_sum, "summary")
    if not r_sum.get("ok") or not r_sum.get("conservation_ok"):
        unexpected_errors.append(f"summary: {r_sum}")
    elif int(r_sum["allocated"]) + int(r_sum["remaining"]) != int(r_sum["total_budget"]):
        unexpected_errors.append(f"conservation_mismatch: {r_sum}")

    return {
        "worker_id": worker_id,
        "ops_run": ops_run,
        "unexpected_errors": unexpected_errors,
        "lockfile_errors": lockfile_errors,
        "expired_settled_count": expired_settled_count,
        "already_settled_count": already_settled_count,
        "expired_commit_refusals": expired_commit_refusals,
        "over_budget_refusals": over_budget_refusals,
    }


# ---------------------------------------------------------------------------
# 1. Static hazard-guard contract tests (always run even without Blood binary)
# ---------------------------------------------------------------------------


def test_package_blood_declares_bsqlite_caps_and_verify() -> None:
    pkg_path = AUTOPILOT_DIR / "package.blood"
    assert pkg_path.is_file(), f"Missing {pkg_path}"
    text = pkg_path.read_text(encoding="utf-8")
    assert 'name: "verify"' in text
    assert 'name: "bsqlite"' in text
    assert "caps: [.Clock, .Fs, .Stdio]" in text


def test_zero_banned_hazards_in_autopilot_blood_sources() -> None:
    blood_files = sorted(AUTOPILOT_DIR.glob("*.blood"))
    assert blood_files, f"No .blood files found in {AUTOPILOT_DIR}"
    banned_tokens = ("std.Unsafe", "pkg/tls", "std.crypto")
    violations: list[str] = []
    for path in blood_files:
        content = path.read_text(encoding="utf-8")
        for token in banned_tokens:
            if token in content:
                violations.append(f"{path.name}: contains banned token {token!r}")
    assert not violations, "\n".join(violations)


def test_secure_map_used_in_scanner_and_rpc_server() -> None:
    unseeded_std_map_re = re.compile(r"\bstd\.Map\b")
    unseeded_map_new_re = re.compile(r"(?<![A-Za-z0-9_])Map\.new\b")
    for filename in ("scanner.blood", "rpc_server.blood"):
        path = AUTOPILOT_DIR / filename
        assert path.is_file(), f"Missing {path}"
        content = path.read_text(encoding="utf-8")
        assert "decode_secure_map" in content, f"{filename} must use decode_secure_map"
        assert (
            "SecureMap" in content or "decode_secure_map" in content
        ), f"{filename} must use std.SecureMap / decode_secure_map"
        assert not unseeded_std_map_re.search(
            content
        ), f"{filename} must not use unseeded std.Map"
        assert not unseeded_map_new_re.search(
            content
        ), f"{filename} must not use unseeded Map.new"


def test_no_l2a_formal_model_symbol_collisions() -> None:
    formal_model_files = {
        "heartbeat_model.blood",
        "budget_model.blood",
        "verify_tests.blood",
    }
    collision_re = re.compile(
        r"^\s*(?:pub\s+)?(?:linear\s+)?(?:struct|enum|fn|type)\s+(?:Hb|LedgerModel|BudgetModel)[A-Za-z0-9_]*",
        re.MULTILINE,
    )
    collisions: list[str] = []
    for path in sorted(AUTOPILOT_DIR.glob("*.blood")):
        if path.name in formal_model_files:
            continue
        content = path.read_text(encoding="utf-8")
        for m in collision_re.finditer(content):
            collisions.append(f"{path.name}: {m.group(0).strip()}")
    assert not collisions, "Formal model symbol collisions:\n" + "\n".join(collisions)


def test_pure_python_fallbacks_importable() -> None:
    import fractalpus.autopilot.heartbeat_supervisor as hb_mod
    import fractalpus.budget.ledger as ledger_mod

    assert hb_mod is not None
    assert ledger_mod is not None


# ---------------------------------------------------------------------------
# 2. Live native binary tests (skip cleanly if blood.exe is absent)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def autopilot_binary(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    prebuilt = os.environ.get("BLOOD_AUTOPILOT_BIN")
    if prebuilt:
        binary = Path(prebuilt).resolve()
        assert binary.is_file(), f"Missing standalone autopilot binary at {binary}"
        yield binary
        return

    blood_bin = _discover_blood_bin()
    if blood_bin is None:
        pytest.skip("Blood compiler binary not found (set BLOOD_BIN or install blood)")

    build_dir = tmp_path_factory.mktemp("blood_1d_autopilot_build")
    cache_db = build_dir / "blood_cache.db"
    out_bin = build_dir / ("autopilot.exe" if sys.platform == "win32" else "autopilot")

    build_cmd = [
        str(blood_bin),
        "build",
        "--db",
        str(cache_db),
        "-o",
        str(out_bin),
    ]
    res = subprocess.run(
        build_cmd,
        cwd=str(AUTOPILOT_DIR),
        capture_output=True,
        text=True,
        timeout=180,
    )
    if res.returncode != 0:
        pytest.fail(
            f"blood build failed (rc={res.returncode}):\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )
    assert out_bin.is_file(), f"Expected built binary at {out_bin}"

    try:
        yield out_bin
    finally:
        subprocess.run(
            [str(blood_bin), "cache", "prune", "--db", str(cache_db)],
            cwd=str(AUTOPILOT_DIR),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )


def test_version_cli_receipt(autopilot_binary: Path) -> None:
    res = subprocess.run(
        [str(autopilot_binary), "version"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res.returncode == 0, (
        f"CLI version failed (rc={res.returncode}):\nSTDOUT:{res.stdout}\nSTDERR:{res.stderr}"
    )
    receipt = json.loads(res.stdout.strip().splitlines()[0])
    assert receipt["ok"] is True
    assert receipt["name"] == "fractalpus-autopilot"


def test_unified_blood_check_lint_and_formal_proofs(tmp_path: Path) -> None:
    blood_bin = _discover_blood_bin()
    if blood_bin is None:
        pytest.skip("Blood compiler binary not found (set BLOOD_BIN or install blood)")

    tmp_db = tmp_path / "unified_blood_cache.db"
    try:
        check_res = subprocess.run(
            [str(blood_bin), "check", "--db", str(tmp_db)],
            cwd=str(AUTOPILOT_DIR),
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert check_res.returncode == 0, (
            f"blood check failed (rc={check_res.returncode}):\n"
            f"STDOUT:\n{check_res.stdout}\nSTDERR:\n{check_res.stderr}"
        )

        lint_res = subprocess.run(
            [str(blood_bin), "lint", "--db", str(tmp_db)],
            cwd=str(AUTOPILOT_DIR),
            capture_output=True,
            text=True,
            timeout=180,
        )
        lint_combined = lint_res.stdout + "\n" + lint_res.stderr
        assert lint_res.returncode == 0, (
            f"blood lint failed (rc={lint_res.returncode}):\n{lint_combined}"
        )
        assert "0 lint findings" in lint_combined, (
            f"Expected '0 lint findings' in blood lint output:\n{lint_combined}"
        )

        test_res = subprocess.run(
            [str(blood_bin), "test", "--show-output", "--db", str(tmp_db)],
            cwd=str(AUTOPILOT_DIR),
            capture_output=True,
            text=True,
            timeout=180,
        )
        test_combined = test_res.stdout + "\n" + test_res.stderr
        assert test_res.returncode == 0, (
            f"blood test failed (rc={test_res.returncode}):\n{test_combined}"
        )
        assert "failed=0" in test_combined, (
            f"Expected 'failed=0' in blood test output:\n{test_combined}"
        )
        passed_match = re.search(r"\bpassed=(\d+)\b", test_combined)
        assert passed_match is not None, (
            f"Expected 'passed=<N>' in blood test output:\n{test_combined}"
        )
        assert int(passed_match.group(1)) >= 10, (
            f"Expected passed >= 10, got {passed_match.group(1)}:\n{test_combined}"
        )
    finally:
        subprocess.run(
            [str(blood_bin), "cache", "prune", "--db", str(tmp_db)],
            cwd=str(AUTOPILOT_DIR),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )


def test_singleton_lockfile_guard_live(autopilot_binary: Path, tmp_path: Path) -> None:
    db_path = tmp_path / "singleton.db"
    lock_path = tmp_path / "autopilot.lock"
    ready_file = tmp_path / "ready.json"

    proc1 = subprocess.Popen(
        [
            str(autopilot_binary),
            "serve",
            "--db",
            str(db_path),
            "--lock",
            str(lock_path),
            "--port",
            "0",
            "--ready-file",
            str(ready_file),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        ready = _wait_for_ready(ready_file, proc1)
        port = int(ready["port"])
        assert port > 0

        # Start daemon #2 with the same lock file; must exit 3 with singleton_lock_held
        proc2 = subprocess.run(
            [
                str(autopilot_binary),
                "serve",
                "--db",
                str(db_path),
                "--lock",
                str(lock_path),
                "--port",
                "0",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc2.returncode == 3, (
            f"Expected exit code 3, got {proc2.returncode}\nSTDOUT:{proc2.stdout}\nSTDERR:{proc2.stderr}"
        )
        combined = proc2.stdout + "\n" + proc2.stderr
        assert "singleton_lock_held" in combined, f"Expected singleton_lock_held in output: {combined}"

        # Daemon #1 must still be alive and serving RPC
        status_resp = _rpc_call(port, {"op": "status"})
        assert status_resp.get("ok") is True
        assert status_resp.get("status") == "running"

        # Clean shutdown -> exit 0
        shut_resp = _rpc_call(port, {"op": "shutdown"})
        assert shut_resp.get("ok") is True
        assert shut_resp.get("shutting_down") is True
        rc = proc1.wait(timeout=15)
        assert rc == 0
    finally:
        if proc1.poll() is None:
            proc1.kill()
            proc1.wait(timeout=5)


def test_waiting_parent_shift_card_replay_cli_and_rpc(autopilot_binary: Path, tmp_path: Path) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    now_sec = 1_700_000_000

    cards = {
        "01_l1_parent.json": {
            "cid": "cid-l1-parent",
            "parent_cid": "",
            "level": "L1",
            "role": "domain_lead",
            "status": "running",
            "run_state": "waiting",
            "active": True,
            "standing_by": False,
            "canceled": False,
            "silence_age_sec": 300,
        },
        "02_l2_active_child.json": {
            "cid": "cid-l2-active",
            "parent_cid": "cid-l1-parent",
            "level": "L2",
            "role": "feature_coord",
            "status": "running",
            "run_state": "working",
            "active": True,
            "standing_by": False,
            "canceled": False,
            "silence_age_sec": 30,
        },
        "03_cos_standing_by.json": {
            "cid": "cid-cos",
            "parent_cid": "",
            "level": "L1",
            "role": "chief_of_staff",
            "status": "standing_by",
            "run_state": "idle",
            "active": True,
            "standing_by": True,
            "canceled": False,
            "silence_age_sec": 400,
        },
        "04_l3_nudge.json": {
            "cid": "cid-l3-nudge",
            "parent_cid": "cid-l2-active",
            "level": "L3",
            "role": "worker",
            "status": "running",
            "run_state": "idle",
            "active": True,
            "standing_by": False,
            "canceled": False,
            "silence_age_sec": 150,
        },
        "05_l3_canceled_alert.json": {
            "cid": "cid-l3-alert",
            "parent_cid": "cid-l2-active",
            "level": "L3",
            "role": "worker",
            "status": "running",
            "run_state": "idle",
            "active": True,
            "standing_by": False,
            "canceled": True,
            "silence_age_sec": 260,
        },
        "06_inactive_done.json": {
            "cid": "cid-done",
            "parent_cid": "cid-l2-active",
            "level": "L3",
            "role": "worker",
            "status": "done",
            "done": True,
            "active": False,
            "silence_age_sec": 500,
        },
    }
    for name, data in cards.items():
        (shifts_dir / name).write_text(json.dumps(data), encoding="utf-8")

    # A. Verify via CLI `scan`
    cli_inbox = tmp_path / "inbox_cli"
    cli_state = tmp_path / "state_cli.json"
    cli_res = subprocess.run(
        [
            str(autopilot_binary),
            "scan",
            "--shifts-dir",
            str(shifts_dir),
            "--inbox-dir",
            str(cli_inbox),
            "--now",
            str(now_sec),
            "--nudge-sec",
            "120",
            "--rescue-sec",
            "240",
            "--state-file",
            str(cli_state),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert cli_res.returncode == 0, f"CLI scan failed:\nSTDOUT:{cli_res.stdout}\nSTDERR:{cli_res.stderr}"
    cli_receipt = json.loads(cli_res.stdout.strip().splitlines()[0])
    assert cli_receipt["ok"] is True
    assert cli_receipt["false_reaps"] == 0
    assert cli_receipt["waiting_parents_protected"] == 1
    assert cli_receipt["standing_by_protected"] == 1
    assert cli_receipt["nudged_120s"] == 1
    assert cli_receipt["alerted_240s"] == 1

    def _assert_heartbeat_inbox(inbox: Path) -> None:
        alert_path = inbox / "cid-l2-active.jsonl"
        nudge_path = inbox / "cid-l3-nudge.jsonl"
        assert sorted(inbox.rglob("*.jsonl")) == [alert_path, nudge_path]
        [record] = [json.loads(line) for line in alert_path.read_text(encoding="utf-8").splitlines()]
        assert record["recipient_key"] == "cid-l2-active"
        alert = record["envelope"]
        assert record["idempotency_key"] == alert["idempotency_key"] != ""
        assert alert["recipient_cid"] == alert["to"] == "cid-l2-active"
        assert alert["kind"] == "HEARTBEAT_ALERT"
        assert alert["priority"] == "URGENT"
        assert alert["status"] == "pending"
        assert alert["child_cid"] == "cid-l3-alert"
        assert alert["parent_cid"] == "cid-l2-active"
        assert alert["canceled"] is True
        [nudge_record] = [json.loads(line) for line in nudge_path.read_text(encoding="utf-8").splitlines()]
        assert nudge_record["recipient_key"] == "cid-l3-nudge"
        assert nudge_record["reason"] == "silence_nudge_120s"
        nudge = nudge_record["envelope"]
        assert nudge_record["idempotency_key"] == nudge["idempotency_key"] == "hb_nudge_120s:cid-l3-nudge:cid-l3-nudge"
        assert nudge["recipient_cid"] == nudge["to"] == "cid-l3-nudge"
        assert nudge["kind"] == "HEARTBEAT_ALERT"
        assert nudge["priority"] == "URGENT"
        assert nudge["status"] == "pending"
        assert nudge["child_cid"] == "cid-l3-nudge"
        assert nudge["parent_cid"] == "cid-l2-active"
        assert nudge["canceled"] is False
        assert nudge["event_tag"] == "[HEARTBEAT_NUDGE_120S]"

    _assert_heartbeat_inbox(cli_inbox)

    # B. Verify via live RPC `heartbeat_scan`
    rpc_inbox = tmp_path / "inbox_rpc"
    rpc_state = tmp_path / "state_rpc.json"
    db_path = tmp_path / "replay.db"
    lock_path = tmp_path / "replay.lock"
    ready_file = tmp_path / "replay_ready.json"

    proc = subprocess.Popen(
        [
            str(autopilot_binary),
            "serve",
            "--db",
            str(db_path),
            "--lock",
            str(lock_path),
            "--port",
            "0",
            "--ready-file",
            str(ready_file),
            "--shifts-dir",
            str(shifts_dir),
            "--inbox-dir",
            str(rpc_inbox),
            "--state-file",
            str(rpc_state),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        ready = _wait_for_ready(ready_file, proc)
        port = int(ready["port"])

        rpc_receipt = _rpc_call(
            port,
            {
                "op": "heartbeat_scan",
                "shifts_dir": str(shifts_dir),
                "inbox_dir": str(rpc_inbox),
                "now_sec": now_sec,
                "nudge_sec": 120,
                "rescue_sec": 240,
                "state_file": str(rpc_state),
            },
        )
        assert rpc_receipt["ok"] is True
        assert rpc_receipt["false_reaps"] == 0
        assert rpc_receipt["waiting_parents_protected"] == 1
        assert rpc_receipt["standing_by_protected"] == 1
        assert rpc_receipt["nudged_120s"] == 1
        assert rpc_receipt["alerted_240s"] == 1

        _assert_heartbeat_inbox(rpc_inbox)

        _rpc_call(port, {"op": "shutdown"})
        assert proc.wait(timeout=15) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_10_concurrent_workers_bsqlite_rpc_stress(autopilot_binary: Path, tmp_path: Path) -> None:
    db_path = tmp_path / "budget_ledger.db"
    lock_path = tmp_path / "stress.lock"
    ready_file = tmp_path / "stress_ready.json"
    scope_key = "stress-scope"
    total_budget = 100_000

    proc = subprocess.Popen(
        [
            str(autopilot_binary),
            "serve",
            "--db",
            str(db_path),
            "--lock",
            str(lock_path),
            "--port",
            "0",
            "--ready-file",
            str(ready_file),
            "--default-budget",
            str(total_budget),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        ready = _wait_for_ready(ready_file, proc)
        port = int(ready["port"])

        init_resp = _rpc_call(
            port,
            {"op": "init_scope", "scope_key": scope_key, "total_budget": total_budget},
        )
        assert init_resp["ok"] is True

        # Pre-seed 3 expiring reservations so all 10 workers race to expire_settle them
        for idx in range(3):
            res = _rpc_call(
                port,
                {
                    "op": "reserve",
                    "reservation_id": f"shared-exp-{idx}",
                    "agent_id": "seeder",
                    "scope_key": scope_key,
                    "amount": 200,
                    "ttl_sec": 10,
                    "now_sec": 1000,
                },
            )
            assert res["ok"] is True

        with concurrent.futures.ProcessPoolExecutor(max_workers=10) as pool:
            futures = [
                pool.submit(_stress_worker, port, wid, scope_key) for wid in range(10)
            ]
            results = [f.result(timeout=60) for f in futures]

        total_ops = sum(r["ops_run"] for r in results)
        all_lock_errs = [e for r in results for e in r["lockfile_errors"]]
        all_unexp_errs = [e for r in results for e in r["unexpected_errors"]]
        total_settled = sum(r["expired_settled_count"] for r in results)
        total_already = sum(r["already_settled_count"] for r in results)
        total_exp_refusals = sum(r["expired_commit_refusals"] for r in results)
        total_over_refusals = sum(r["over_budget_refusals"] for r in results)

        assert total_ops >= 250, f"Expected 250+ ops, ran {total_ops}"
        assert not all_lock_errs, f"LockFileEx/lock errors: {all_lock_errs}"
        assert not all_unexp_errs, f"Unexpected RPC errors: {all_unexp_errs}"
        # Exactly 3 shared expiring reservations -> 3 first-time settlements, 27 idempotent already_settled
        assert total_settled == 3, f"Expected 3 first-time expire settlements, got {total_settled}"
        assert total_already == 27, f"Expected 27 idempotent already_settled, got {total_already}"
        assert total_exp_refusals == 10
        assert total_over_refusals == 10

        summary = _rpc_call(port, {"op": "summary", "scope_key": scope_key})
        assert summary["ok"] is True
        assert summary["conservation_ok"] is True
        assert summary["total_budget"] == total_budget
        assert summary["allocated"] + summary["remaining"] == total_budget
        # 10 workers * 6 commits * 80 = 4800 spent; 10 workers * 1 live * 40 = 400 reserved
        assert summary["spent"] == 4800
        assert summary["reserved"] == 400
        assert summary["remaining"] == total_budget - 5200

        shut = _rpc_call(port, {"op": "shutdown"})
        assert shut["ok"] is True
        assert proc.wait(timeout=15) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    # Open budget_ledger.db directly with Python sqlite3 and verify exact persisted conservation
    with sqlite3.connect(str(db_path)) as conn:
        cur = conn.cursor()
        row = cur.execute(
            "SELECT total_budget, spent, reserved FROM budget_scopes WHERE scope_key = ?",
            (scope_key,),
        ).fetchone()
        assert row is not None, "Missing persisted budget_scopes row"
        db_total, db_spent, db_reserved = int(row[0]), int(row[1]), int(row[2])
        db_remaining = db_total - (db_spent + db_reserved)
        assert db_total == total_budget
        assert db_spent + db_reserved + db_remaining == db_total
        assert db_spent == 4800
        assert db_reserved == 400

        sum_committed = cur.execute(
            "SELECT COALESCE(SUM(actual_amount), 0) FROM budget_reservations WHERE scope_key = ? AND state = 'COMMITTED'",
            (scope_key,),
        ).fetchone()[0]
        sum_reserved = cur.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM budget_reservations WHERE scope_key = ? AND state = 'RESERVED'",
            (scope_key,),
        ).fetchone()[0]
        assert int(sum_committed) == db_spent
        assert int(sum_reserved) == db_reserved


def test_post_child_done_grace_race_replay_cli_and_rpc(
    autopilot_binary: Path, tmp_path: Path
) -> None:
    """Replay 2026-12-26T01:19:56Z M3/L2-B post_child_done_grace_race via CLI and RPC."""
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)

    t0 = 1_798_247_996  # 2026-12-26T01:19:56Z
    child_done_ts = t0 - 10  # 1798247986 == 2026-12-26T01:19:46Z
    parent_cid = "cid-m3-parent"

    cards = {
        "01_m3_parent.json": {
            "cid": parent_cid,
            "parent_cid": "",
            "level": "L1",
            "role": "domain_lead",
            "status": "running",
            "run_state": "waiting",
            "active": True,
            "standing_by": False,
            "canceled": False,
            "last_activity_epoch": t0 - 712,
        },
        "02_l2b_child_done.json": {
            "cid": "cid-l2b-child",
            "parent_cid": parent_cid,
            "level": "L2",
            "role": "feature_coord",
            "status": "done",
            "done": True,
            "active": False,
            "completed_utc": "2026-12-26T01:19:46Z",
        },
    }
    for name, data in cards.items():
        (shifts_dir / name).write_text(json.dumps(data), encoding="utf-8")

    def _find_parent_action(receipt: dict[str, Any]) -> dict[str, Any]:
        actions = receipt.get("actions", [])
        for act in actions:
            if act.get("cid") == parent_cid:
                return act
        raise AssertionError(f"Missing action for {parent_cid} in receipt: {receipt}")

    def _assert_t0(receipt: dict[str, Any]) -> None:
        assert receipt["ok"] is True
        assert receipt["post_child_done_grace_protected"] == 1
        assert receipt["waiting_parents_protected"] == 1
        assert receipt["false_reaps"] == 0
        assert receipt["nudged_120s"] == 0
        assert receipt["alerted_240s"] == 0
        act = _find_parent_action(receipt)
        assert act["action"] == "skip_post_child_done_grace"
        assert act["effective_silence_sec"] == 10
        assert act["latest_child_done_ts"] == child_done_ts

    def _assert_t130(receipt: dict[str, Any]) -> None:
        assert receipt["ok"] is True
        assert receipt["post_child_done_grace_protected"] == 0
        assert receipt["nudged_120s"] == 1
        assert receipt["alerted_240s"] == 0
        act = _find_parent_action(receipt)
        assert act["action"] == "nudge"
        assert act["effective_silence_sec"] == 140

    def _assert_t240(receipt: dict[str, Any]) -> None:
        assert receipt["ok"] is True
        assert receipt["alerted_240s"] == 1
        act = _find_parent_action(receipt)
        assert act["action"] == "alert_parent_240s"

    # A. Verify via CLI `scan`
    cli_inbox = tmp_path / "grace_inbox_cli"
    cli_state = tmp_path / "grace_state_cli.json"

    def _run_cli_scan(now_epoch: int) -> dict[str, Any]:
        res = subprocess.run(
            [
                str(autopilot_binary),
                "scan",
                "--shifts-dir",
                str(shifts_dir),
                "--inbox-dir",
                str(cli_inbox),
                "--now",
                str(now_epoch),
                "--nudge-sec",
                "120",
                "--rescue-sec",
                "240",
                "--state-file",
                str(cli_state),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert res.returncode == 0, (
            f"CLI scan (now={now_epoch}) failed:\nSTDOUT:{res.stdout}\nSTDERR:{res.stderr}"
        )
        return json.loads(res.stdout.strip().splitlines()[0])

    _assert_t0(_run_cli_scan(t0))
    _assert_t130(_run_cli_scan(t0 + 130))
    _assert_t240(_run_cli_scan(t0 + 240))

    # B. Verify via live RPC `heartbeat_scan`
    rpc_inbox = tmp_path / "grace_inbox_rpc"
    rpc_state = tmp_path / "grace_state_rpc.json"
    db_path = tmp_path / "grace_replay.db"
    lock_path = tmp_path / "grace_replay.lock"
    ready_file = tmp_path / "grace_replay_ready.json"

    proc = subprocess.Popen(
        [
            str(autopilot_binary),
            "serve",
            "--db",
            str(db_path),
            "--lock",
            str(lock_path),
            "--port",
            "0",
            "--ready-file",
            str(ready_file),
            "--shifts-dir",
            str(shifts_dir),
            "--inbox-dir",
            str(rpc_inbox),
            "--state-file",
            str(rpc_state),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        ready = _wait_for_ready(ready_file, proc)
        port = int(ready["port"])

        def _run_rpc_scan(now_epoch: int) -> dict[str, Any]:
            return _rpc_call(
                port,
                {
                    "op": "heartbeat_scan",
                    "shifts_dir": str(shifts_dir),
                    "inbox_dir": str(rpc_inbox),
                    "now_sec": now_epoch,
                    "nudge_sec": 120,
                    "rescue_sec": 240,
                    "state_file": str(rpc_state),
                },
            )

        _assert_t0(_run_rpc_scan(t0))
        _assert_t130(_run_rpc_scan(t0 + 130))
        _assert_t240(_run_rpc_scan(t0 + 240))

        _rpc_call(port, {"op": "shutdown"})
        assert proc.wait(timeout=15) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
