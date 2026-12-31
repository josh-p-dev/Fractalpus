"""Behavioral tests for #6032: done write CLI, fast receipt handoff, hub tick bounds & JSONL rotation."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from fractalpus.autopilot.heartbeat_cells._common import _append_jsonl
from fractalpus.autopilot.multi_repo_hub import MultiRepoAutopilotHub, enroll_repo
from fractalpus.bus.launch_cells.handoff import synthesize_and_attach_handoff_from_cid
from fractalpus.commands.cli_cells.done_write_cell import (
    cmd_done_write,
    register_parser,
    write_done_atomic,
)


def test_done_write_atomic_autofill_and_enum_validation(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FRACTALPUS_CID", "cid-test-6032")
    slot_dir = tmp_path / "lane-c3"
    slot_dir.mkdir()
    deliverable = slot_dir / "deliverable.md"
    deliverable.write_text("# Done\n", encoding="utf-8")

    out = slot_dir / "DONE.json"
    res = write_done_atomic(out, status="completed", gh_issue_updated=True)
    assert res["ok"] is True
    assert out.is_file()
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["conversation_id"] == "cid-test-6032"
    assert data["slot"] == "lane-c3"
    assert data["status"] == "completed"
    assert data["deliverable_path"] == str(deliverable)
    assert data["completed_utc"].endswith("Z")
    assert data["gh_issue_updated"] is True
    assert list(slot_dir.glob("*.tmp")) == []

    # Invalid status must raise ValueError
    try:
        write_done_atomic(out, status="bogus_status")
    except ValueError as exc:
        assert "Invalid status" in str(exc)
    else:
        raise AssertionError("Expected ValueError for invalid status")


def test_done_write_cli_parser_and_exit_codes(tmp_path: Path, capsys) -> None:
    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="command", required=True)
    registered = register_parser(sub)
    assert "done" in registered

    out = tmp_path / "DONE.json"
    args = parser.parse_args(
        ["done", "write", "--out", str(out), "--status", "completed", "--slot", "s-cli", "--json"]
    )
    rc = cmd_done_write(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["payload"]["slot"] == "s-cli"

    bad_args = parser.parse_args(["done", "write", "--out", str(out), "--status", "not-real", "--json"])
    assert cmd_done_write(bad_args) == 2


def test_fast_deterministic_receipt_handoff_under_2s(tmp_path: Path) -> None:
    out_dir = tmp_path / "handoff"
    out_dir.mkdir()
    done_path = out_dir / "DONE.json"
    done_path.write_text(
        json.dumps(
            {
                "status": "completed",
                "role": "builder",
                "slot": "lane-c3",
                "deliverable_path": str(out_dir / "deliverable.md"),
                "completed_utc": "2026-12-31T10:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    t0 = time.perf_counter()
    res = synthesize_and_attach_handoff_from_cid("cid-fast-6032", out_dir=out_dir)
    elapsed = time.perf_counter() - t0

    assert elapsed < 2.0
    assert res["ok"] is True
    assert res["source"] == "deterministic_receipt"
    assert (out_dir / "SHIFT_HANDOFF.md").is_file()
    assert (out_dir / "SHIFT_HANDOFF.json").is_file()


def test_multi_repo_hub_tick_timeout_isolation(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    state_path = hub_dir / "autopilot_hub.json"
    repo_slow = tmp_path / "repo_slow"
    repo_fast = tmp_path / "repo_fast"
    repo_slow.mkdir()
    repo_fast.mkdir()

    enroll_repo(repo_slow, state_path=state_path, hub_dir=hub_dir, interval=0.05)
    enroll_repo(repo_fast, state_path=state_path, hub_dir=hub_dir, interval=0.05)

    seen_fast: list[str] = []

    def _tick(repo_dir: Path, _entry: dict) -> dict:
        if repo_dir.name == "repo_slow":
            time.sleep(0.5)
            return {"status": "running"}
        seen_fast.append(repo_dir.name)
        return {"status": "running"}

    hub = MultiRepoAutopilotHub(
        state_path=state_path,
        hub_dir=hub_dir,
        tick_fn=_tick,
        repo_tick_timeout=0.08,
    )
    receipts = hub.run_once()
    assert len(receipts) == 2
    assert seen_fast == ["repo_fast"]
    by_name = {Path(r["repo_dir"]).name: r for r in receipts}
    assert by_name["repo_slow"]["timed_out"] is True
    assert by_name["repo_fast"]["timed_out"] is False


def test_append_jsonl_size_rotation(tmp_path: Path) -> None:
    log_path = tmp_path / "heartbeat_events.jsonl"
    for idx in range(10):
        _append_jsonl(
            log_path,
            {"idx": idx, "msg": "x" * 64},
            max_bytes=200,
            backup_count=2,
        )

    assert log_path.is_file()
    assert log_path.stat().st_size < 400
    assert (tmp_path / "heartbeat_events.jsonl.1").is_file()
    assert (tmp_path / "heartbeat_events.jsonl.2").is_file()
    assert not (tmp_path / "heartbeat_events.jsonl.3").exists()
