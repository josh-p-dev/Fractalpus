"""Behavioral and live CLI tests for the shift-handoff continuity verifier."""

from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
from datetime import datetime, timezone

from fractalpus.bus.handoff_verifier import verify_shift_handoff
from fractalpus.commands import discover_commands


def _seed_clean_handoff_repo(tmp_path: pathlib.Path, *, init_git: bool = False) -> pathlib.Path:
    repo = tmp_path / "demo_repo"
    ops = repo / ".ops"
    shifts = ops / "shifts"
    shifts.mkdir(parents=True, exist_ok=True)

    (ops / "MISSION.json").write_text(
        json.dumps(
            {
                "status": "active",
                "superseded_by": None,
                "scope_repo": "demo_repo",
                "goal": "Verify lossless shift handoff",
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (ops / "CURRENT.md").write_text("# Current Shift\n- Active L1 workstream\n", encoding="utf-8")

    active_l1_cid = "11111111-1111-4111-8111-111111111111"
    retired_l3_cid = "33333333-3333-4333-8333-333333333333"

    (shifts / f"{active_l1_cid}.json").write_text(
        json.dumps(
            {
                "conversation_id": active_l1_cid,
                "level": "L1",
                "slot": "l1-core",
                "status": "active",
            }
        ),
        encoding="utf-8",
    )
    (shifts / f"{retired_l3_cid}.json").write_text(
        json.dumps(
            {
                "conversation_id": retired_l3_cid,
                "level": "L3",
                "slot": "l3-done",
                "status": "retired",
                "retired": True,
            }
        ),
        encoding="utf-8",
    )
    (shifts / "SHIFT_HANDOFF.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "active_children": [active_l1_cid],
                "context_budget": {"status": "healthy", "ok": True},
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (shifts / "SHIFT_HANDOFF.md").write_text(
        f"# Shift Handoff\n- Active child: {active_l1_cid}\n",
        encoding="utf-8",
    )

    if init_git:
        subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=str(repo),
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test User"],
            cwd=str(repo),
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "initial clean state"],
            cwd=str(repo),
            check=True,
            capture_output=True,
        )

    return repo


def _clean_git_status(_repo_root: pathlib.Path) -> tuple[int, str, str]:
    return 0, "", ""


def test_clean_shift_handoff_passes(tmp_path: pathlib.Path) -> None:
    repo = _seed_clean_handoff_repo(tmp_path)
    report = verify_shift_handoff(
        repo_root=repo,
        git_status_fn=_clean_git_status,
        now_utc=datetime.now(timezone.utc),
    )
    assert report.ready is True
    assert report.failing_checks == []
    assert len(report.checks) == 5
    assert all(c.passed for c in report.checks)
    checklist = report.format_checklist()
    assert "READY FOR SHIFT ROTATION" in checklist
    assert "[PASS] live_child_cid_accounting" in checklist


def test_unaccounted_live_child_cid_fails_closed(tmp_path: pathlib.Path) -> None:
    repo = _seed_clean_handoff_repo(tmp_path)
    dropped_cid = "22222222-2222-4222-8222-222222222222"
    (repo / ".ops" / "shifts" / f"{dropped_cid}.json").write_text(
        json.dumps(
            {
                "conversation_id": dropped_cid,
                "level": "L2",
                "slot": "l2-dropped",
                "status": "active",
            }
        ),
        encoding="utf-8",
    )

    report = verify_shift_handoff(repo_root=repo, git_status_fn=_clean_git_status)
    assert report.ready is False
    assert "live_child_cid_accounting" in report.failing_checks
    check = next(c for c in report.checks if c.check_id == "live_child_cid_accounting")
    assert dropped_cid in check.details["missing_child_cids"]


def test_inactive_or_missing_mission_json_fails_closed(tmp_path: pathlib.Path) -> None:
    repo = _seed_clean_handoff_repo(tmp_path)
    (repo / ".ops" / "MISSION.json").write_text(
        json.dumps(
            {
                "status": "completed",
                "superseded_by": "next-mission",
                "scope_repo": "wrong_repo",
            }
        ),
        encoding="utf-8",
    )

    report = verify_shift_handoff(repo_root=repo, git_status_fn=_clean_git_status)
    assert report.ready is False
    assert "current_mission_sync" in report.failing_checks
    check = next(c for c in report.checks if c.check_id == "current_mission_sync")
    assert len(check.details["issues"]) >= 3


def test_zombie_l3_worker_fails_closed(tmp_path: pathlib.Path) -> None:
    repo = _seed_clean_handoff_repo(tmp_path)
    zombie_cid = "44444444-4444-4444-8444-444444444444"
    (repo / ".ops" / "shifts" / f"{zombie_cid}.json").write_text(
        json.dumps(
            {
                "conversation_id": zombie_cid,
                "level": "L3",
                "slot": "l3-zombie",
                "status": "in_progress",
            }
        ),
        encoding="utf-8",
    )
    # Account for it in SHIFT_HANDOFF.json so only zombie L3 check fails.
    handoff_path = repo / ".ops" / "shifts" / "SHIFT_HANDOFF.json"
    handoff = json.loads(handoff_path.read_text(encoding="utf-8"))
    handoff["active_children"].append(zombie_cid)
    handoff_path.write_text(json.dumps(handoff), encoding="utf-8")

    report = verify_shift_handoff(repo_root=repo, git_status_fn=_clean_git_status)
    assert report.ready is False
    assert report.failing_checks == ["zero_zombie_l3_workers"]
    check = next(c for c in report.checks if c.check_id == "zero_zombie_l3_workers")
    assert any(w["conversation_id"] == zombie_cid for w in check.details["zombie_l3_workers"])


def test_dirty_primary_checkout_fails_closed(tmp_path: pathlib.Path) -> None:
    repo = _seed_clean_handoff_repo(tmp_path)

    def _dirty_git(_repo_root: pathlib.Path) -> tuple[int, str, str]:
        return 0, " M fractalpus/cli.py\n?? untracked.tmp\n", ""

    report = verify_shift_handoff(repo_root=repo, git_status_fn=_dirty_git)
    assert report.ready is False
    assert report.failing_checks == ["zero_dirty_primary_checkout"]
    check = next(c for c in report.checks if c.check_id == "zero_dirty_primary_checkout")
    assert len(check.details["dirty_entries"]) == 2


def test_active_polling_loop_fails_closed(tmp_path: pathlib.Path) -> None:
    repo = _seed_clean_handoff_repo(tmp_path)
    (repo / ".ops" / "shifts" / "bus_watch.json").write_text(
        json.dumps({"status": "running", "command": "fractalpus bus watch --manifest m.json"}),
        encoding="utf-8",
    )

    report = verify_shift_handoff(repo_root=repo, git_status_fn=_clean_git_status)
    assert report.ready is False
    assert report.failing_checks == ["polling_and_context_budget"]
    check = next(c for c in report.checks if c.check_id == "polling_and_context_budget")
    assert len(check.details["polling_findings"]) == 1


def test_cli_live_entrypoint_ready_and_blocked(tmp_path: pathlib.Path, capsys) -> None:
    repo = _seed_clean_handoff_repo(tmp_path, init_git=True)

    specs = discover_commands()
    assert "handoff-verify" in specs
    spec = specs["handoff-verify"]

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    spec.register_parser(subparsers)

    # 1. Clean repo -> JSON output, exit 0
    ns_ok = parser.parse_args(["handoff-verify", "--repo-root", str(repo), "--json"])
    rc_ok = ns_ok.func(ns_ok)
    assert rc_ok == 0
    payload_ok = json.loads(capsys.readouterr().out)
    assert payload_ok["ready"] is True
    assert payload_ok["failing_checks"] == []

    # 2. Introduce dirty file -> plain-English checklist, exit 1
    (repo / "dirty_file.txt").write_text("uncommitted drift\n", encoding="utf-8")
    ns_fail = parser.parse_args(["handoff-verify", "--repo-root", str(repo)])
    rc_fail = ns_fail.func(ns_fail)
    assert rc_fail == 1
    out_fail = capsys.readouterr().out
    assert "BLOCKED: SHIFT HANDOFF NOT READY" in out_fail
    assert "[FAIL] zero_dirty_primary_checkout" in out_fail
