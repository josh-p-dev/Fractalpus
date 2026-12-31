"""Tests for 1-command atomic ``fractalpus bus finish`` closeout helper (#5753)."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

import pytest

import fractalpus.bus
from fractalpus.bus.finish import (
    atomic_write_done_json,
    build_board_sync_command,
    validate_done_payload,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_bus_finish(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "fractalpus", "bus", "finish", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        **windows_silent_subprocess_kwargs(),
    )


def test_bus_finish_cli_writes_bomless_lf_done_json(tmp_path: Path) -> None:
    done_path = tmp_path / "nested" / "DONE.json"
    proc = _run_bus_finish(
        [
            "--output",
            str(done_path),
            "--status",
            "pr_ready",
            "--issue",
            "5753",
            "--pr-number",
            "5800",
            "--pr-url",
            "https://github.com/josh-p-dev/Fractalpus/pull/5800",
            "--commit-sha",
            "abcdef1234567",
            "--gh-issue-updated",
            "--epic",
            "5749",
            "--branch",
            "feat/bf1-bus-finish-5753",
            "--summary",
            "Implemented atomic bus finish",
            "--l3-subagents-count",
            "2",
            "--json",
        ],
        cwd=REPO_ROOT,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    receipt = json.loads(proc.stdout)
    assert receipt["ok"] is True
    assert receipt["written"] is True
    assert receipt["dry_run"] is False

    raw_bytes = done_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf"), "DONE.json must not contain UTF-8 BOM"
    assert b"\r\n" not in raw_bytes, "DONE.json must use LF line endings"
    assert raw_bytes.endswith(b"\n")

    written = json.loads(raw_bytes.decode("utf-8"))
    assert written["status"] == "pr_ready"
    assert written["issue"] == 5753
    assert written["pr_number"] == 5800
    assert written["pr_url"] == "https://github.com/josh-p-dev/Fractalpus/pull/5800"
    assert written["commit_sha"] == "abcdef1234567"
    assert written["gh_issue_updated"] is True
    assert written["epic"] == 5749
    assert written["branch"] == "feat/bf1-bus-finish-5753"
    assert written["l3_subagents_count"] == 2
    assert written["completed_at_utc"].endswith("Z")


def test_bus_finish_rejects_malformed_fields_without_writing(tmp_path: Path) -> None:
    done_path = tmp_path / "DONE.json"
    proc = _run_bus_finish(
        [
            "--output",
            str(done_path),
            "--status",
            "done",
            "--issue",
            "0",
            "--pr-number",
            "-3",
            "--pr-url",
            "not-a-url",
            "--commit-sha",
            "xyz",
            "--completed-at-utc",
            "not-a-timestamp",
            "--json",
        ],
        cwd=REPO_ROOT,
    )
    assert proc.returncode == 2
    assert not done_path.exists(), "Malformed payload must never write DONE.json"
    assert "validation failed" in proc.stderr.lower()
    err_payload = json.loads(proc.stdout)
    assert err_payload["ok"] is False
    assert len(err_payload["validation_errors"]) >= 5


def test_bus_finish_dry_run_board_sync_does_not_mutate_disk(tmp_path: Path) -> None:
    done_path = tmp_path / "DONE.json"
    proc = _run_bus_finish(
        [
            "--output",
            str(done_path),
            "--status",
            "pr_ready",
            "--issue",
            "5753",
            "--pr-number",
            "5801",
            "--pr-url",
            "https://github.com/josh-p-dev/Fractalpus/pull/5801",
            "--commit-sha",
            "1234567890abcdef",
            "--sync-board",
            "--board-status",
            "in-review",
            "--dry-run",
            "--json",
        ],
        cwd=REPO_ROOT,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert not done_path.exists(), "--dry-run must not write DONE.json"

    receipt = json.loads(proc.stdout)
    assert receipt["ok"] is True
    assert receipt["dry_run"] is True
    assert receipt["written"] is False
    assert receipt["done_payload"]["gh_issue_updated"] is True
    board_sync = receipt["board_sync"]
    assert board_sync["planned"] is True
    assert board_sync["target_status"] == "in-review"
    assert "--issue" in board_sync["command"]
    assert "5753" in board_sync["command"]


def test_validate_done_payload_rejects_bool_for_int_fields() -> None:
    errors = validate_done_payload(
        {
            "status": "done",
            "issue": True,
            "pr_number": False,
            "pr_url": "https://github.com/josh-p-dev/Fractalpus/pull/1",
            "commit_sha": "deadbeef",
            "gh_issue_updated": "yes",
            "completed_at_utc": "2026-12-31T00:00:00Z",
        }
    )
    assert any("issue" in e for e in errors)
    assert any("pr_number" in e for e in errors)
    assert any("gh_issue_updated" in e for e in errors)


def test_build_board_sync_command_close_flag() -> None:
    cmd = build_board_sync_command(
        issue=5753,
        pr_url="https://github.com/josh-p-dev/Fractalpus/pull/5802",
        commit_sha="deadbeef123",
        close=True,
        repo="josh-p-dev/Fractalpus",
    )
    assert "board" in cmd
    assert "transition" in cmd
    assert "--close" in cmd
    assert "--status" in cmd
    assert cmd[cmd.index("--status") + 1] == "done"
    assert "--repo" in cmd
    assert cmd[cmd.index("--repo") + 1] == "josh-p-dev/Fractalpus"


def test_atomic_write_done_json_replaces_existing_file_cleanly(tmp_path: Path) -> None:
    target = tmp_path / "DONE.json"
    target.write_bytes(b"\xef\xbb\xbf{\"old\": true}\r\n")
    atomic_write_done_json(target, {"status": "done", "issue": 5753})
    raw = target.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in raw
    assert json.loads(raw.decode("utf-8")) == {"issue": 5753, "status": "done"}
    leftover_tmps = list(tmp_path.glob("*.tmp"))
    assert leftover_tmps == []


def test_bus_registry_discovers_and_dispatches_finish_end_to_end(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    specs = fractalpus.bus.discover_bus_commands()
    assert any("finish" in spec.names for spec in specs)

    parser = argparse.ArgumentParser(prog="fractalpus bus")
    subparsers = parser.add_subparsers(dest="bus_cmd", required=True)
    registered = fractalpus.bus.register_all_bus_commands(subparsers)
    assert "finish" in registered

    done_path = tmp_path / "registry_dispatch" / "DONE.json"
    parsed = parser.parse_args(
        [
            "finish",
            "--output",
            str(done_path),
            "--status",
            "pr_ready",
            "--issue",
            "5753",
            "--pr-number",
            "5780",
            "--pr-url",
            "https://github.com/josh-p-dev/Fractalpus/pull/5780",
            "--commit-sha",
            "abcdef1234567",
            "--gh-issue-updated",
            "--json",
        ]
    )
    rc = parsed.func(parsed)
    assert rc == 0

    captured = capsys.readouterr()
    receipt = json.loads(captured.out)
    assert receipt["ok"] is True
    assert receipt["written"] is True
    assert receipt["dry_run"] is False

    raw_bytes = done_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in raw_bytes
    assert raw_bytes.endswith(b"\n")
    written = json.loads(raw_bytes.decode("utf-8"))
    assert written["status"] == "pr_ready"
    assert written["issue"] == 5753
    assert written["pr_number"] == 5780
    assert written["gh_issue_updated"] is True
