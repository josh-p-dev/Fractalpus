"""Real-filesystem behavioral tests for fractalpus.fleet.self_healer."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fractalpus.fleet.fleet_manifest import FleetManifest, FleetRepo
from fractalpus.fleet.self_healer import (
    FleetSelfHealer,
    classify_ci_failure,
    is_pid_alive,
    main,
    parse_lock_pid,
)


def _get_dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=10)
    return proc.pid


def _make_repo(tmp_path: Path, name: str) -> Path:
    repo = tmp_path / name
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    (repo / ".ops" / "bus").mkdir(parents=True, exist_ok=True)
    (repo / ".ops" / "heartbeats").mkdir(parents=True, exist_ok=True)
    return repo


def test_parse_lock_pid_formats() -> None:
    assert parse_lock_pid('{"pid": 12345}') == 12345
    assert parse_lock_pid('{"pid": true}') is None
    assert parse_lock_pid('{"pid": -1}') is None
    assert parse_lock_pid("pid=4242\nowner=test") == 4242
    assert parse_lock_pid("pid: 9876") == 9876
    assert parse_lock_pid("5555") == 5555
    assert parse_lock_pid("") is None
    assert parse_lock_pid("not a pid at all") is None


def test_dead_pid_stale_locks_and_degraded_daemon_recovery(tmp_path: Path) -> None:
    repo_a = _make_repo(tmp_path, "repo-a")
    repo_b = _make_repo(tmp_path, "repo-b")
    dead_pid = _get_dead_pid()
    assert is_pid_alive(dead_pid) is False

    git_lock = repo_a / ".git" / "index.lock"
    bus_lock = repo_b / ".ops" / "bus" / "test.lock"
    git_lock.write_text(json.dumps({"pid": dead_pid}), encoding="utf-8")
    bus_lock.write_text(f"pid={dead_pid}\n", encoding="utf-8")

    hb_path = repo_a / ".ops" / "heartbeats" / "autopilot.json"
    stale_ts = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
    hb_path.write_text(
        json.dumps(
            {
                "daemon_name": "autopilot",
                "status": "degraded",
                "timestamp_utc": stale_ts,
            }
        ),
        encoding="utf-8",
    )

    recovered: list[tuple[str, str]] = []

    def recover(repo_name: str, daemon_name: str, path: Path, data: dict) -> bool:
        recovered.append((repo_name, daemon_name))
        updated = dict(data)
        updated["status"] = "healthy"
        updated["timestamp_utc"] = datetime.now(timezone.utc).isoformat()
        path.write_text(json.dumps(updated), encoding="utf-8")
        return True

    manifest = FleetManifest(
        name="test-fleet",
        repos=(
            FleetRepo(name="repo-a", visibility="private", path=str(repo_a)),
            FleetRepo(name="repo-b", visibility="private", path=str(repo_b)),
        ),
    )

    healer = FleetSelfHealer(daemon_recovery_handler=recover)
    receipt = healer.heal_fleet(manifest)

    assert not git_lock.exists()
    assert not bus_lock.exists()
    assert receipt.locks_reclaimed == 2
    assert receipt.locks_protected_fail_closed == 0
    assert receipt.daemons_recovered == 1
    assert recovered == [("repo-a", "autopilot")]

    hb_after = json.loads(hb_path.read_text(encoding="utf-8"))
    assert hb_after["status"] == "healthy"


def test_fail_closed_live_pid_and_unparseable_locks_protected(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, "repo-live")
    live_pid = os.getpid()
    assert is_pid_alive(live_pid) is True

    locks = {
        repo / ".git" / "index.lock": json.dumps({"pid": live_pid}),
        repo / ".ops" / "bus" / "kv.lock": f"pid={live_pid}\n",
        repo / ".ops" / "bus" / "plain.lock": str(live_pid),
        repo / ".ops" / "empty.lock": "",
        repo / ".ops" / "corrupt.lock": "not-json-not-pid!!!",
    }
    for path, content in locks.items():
        path.write_text(content, encoding="utf-8")

    healer = FleetSelfHealer()
    receipt = healer.heal_fleet([repo])

    for path in locks:
        assert path.exists(), f"Expected fail-closed lock to remain: {path}"
    assert receipt.locks_reclaimed == 0
    assert receipt.locks_protected_fail_closed == len(locks)
    for lr in receipt.repos[0].locks:
        assert lr.status == "protected"
        assert lr.fail_closed is True
        assert lr.action == "skip_live_or_unverified_lock"


def test_daemon_escalation_on_repeated_failure(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, "repo-esc")
    hb_path = repo / ".ops" / "heartbeats" / "supervisor.json"
    hb_path.write_text(
        json.dumps({"daemon_name": "supervisor", "status": "crashed"}),
        encoding="utf-8",
    )

    calls = 0

    def always_fail(repo_name: str, daemon_name: str, path: Path, data: dict) -> bool:
        nonlocal calls
        calls += 1
        return False

    healer = FleetSelfHealer(
        max_consecutive_recovery_attempts=2,
        daemon_recovery_handler=always_fail,
    )

    r1 = healer.heal_fleet([repo])
    r2 = healer.heal_fleet([repo])
    r3 = healer.heal_fleet([repo])

    assert r1.repos[0].daemons[0].status == "failed"
    assert r2.repos[0].daemons[0].status == "failed"
    assert r3.repos[0].daemons[0].status == "escalated"
    assert r3.daemons_escalated == 1
    assert calls == 2


def test_ci_flake_classification_and_retry_receipts(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, "repo-ci")

    for transient_msg in (
        "HTTP 503 Service Unavailable",
        "The hosted runner lost communication with the server.",
        "connection reset by peer",
        "429 Too Many Requests - rate limit exceeded",
    ):
        cls, _ = classify_ci_failure(transient_msg)
        assert cls == "transient"

    for det_msg in (
        "AssertionError: expected 1 == 2",
        "SyntaxError: invalid syntax",
        "TypeError: unsupported operand",
        "ruff check failed: found 3 errors",
    ):
        cls, _ = classify_ci_failure(det_msg)
        assert cls == "deterministic"

    retried_runs: list[str] = []

    def retry_cb(repo_name: str, entry: dict) -> bool:
        retried_runs.append(entry["run_id"])
        return True

    healer = FleetSelfHealer(ci_retry_handler=retry_cb, max_ci_retries=2)
    receipt = healer.heal_fleet(
        [repo],
        ci_failures={
            repo.name: [
                {"run_id": "run-1", "failure_text": "503 Service Unavailable"},
                {"run_id": "run-2", "failure_text": "AssertionError: boom"},
                {"run_id": "run-3", "failure_text": "something completely unrecognized"},
            ]
        },
    )

    assert retried_runs == ["run-1"]
    assert receipt.ci_retried == 1
    assert receipt.ci_skipped_deterministic == 1
    statuses = {c.run_id: c.status for c in receipt.repos[0].ci}
    assert statuses["run-1"] == "retried"
    assert statuses["run-2"] == "skipped_deterministic"
    assert statuses["run-3"] == "skipped_unknown"


def test_json_serialization_dry_run_and_cli_main(tmp_path: Path, capsys) -> None:
    repo = _make_repo(tmp_path, "repo-cli")
    dead_pid = _get_dead_pid()
    lock_path = repo / ".git" / "index.lock"
    lock_path.write_text(str(dead_pid), encoding="utf-8")

    healer = FleetSelfHealer()
    dry_receipt = healer.heal_fleet([repo], dry_run=True)
    assert dry_receipt.dry_run is True
    assert lock_path.exists()
    assert dry_receipt.repos[0].locks[0].status == "dry_run"

    parsed = json.loads(dry_receipt.to_json(indent=2))
    assert parsed["schema_version"] == "1.0"
    assert parsed["dry_run"] is True
    assert "repos" in parsed and len(parsed["repos"]) == 1
    assert "totals" in parsed

    exit_code = main(["--repo", str(repo), "--json"])
    assert exit_code == 0
    captured = capsys.readouterr()
    cli_json = json.loads(captured.out)
    assert cli_json["schema_version"] == "1.0"
    assert cli_json["locks_reclaimed"] == 1
    assert not lock_path.exists()
