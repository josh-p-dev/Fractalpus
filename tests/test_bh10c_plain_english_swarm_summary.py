"""Tests for BH-10C plain-English `fractalpus swarm-summary` health card."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from fractalpus.bus.status import build_swarm_summary
from fractalpus.commands import discover_commands
from fractalpus.commands.swarm_summary_cell import (
    COMMAND_SPEC,
    cmd_swarm_summary,
    register_parser,
)

_FORBIDDEN_TIMING_RE = re.compile(r"\beta\b|time remaining|countdown|#8277", re.IGNORECASE)


def _write_card(path: Path, payload: dict[str, object], *, bom: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    enc = "utf-8-sig" if bom else "utf-8"
    path.write_text(json.dumps(payload), encoding=enc)


def test_command_spec_auto_discovery_and_parser() -> None:
    registry = discover_commands()
    assert "swarm-summary" in registry
    assert registry["swarm-summary"].name == COMMAND_SPEC.name
    assert not _FORBIDDEN_TIMING_RE.search(registry["swarm-summary"].help)

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    register_parser(subparsers)

    args = parser.parse_args(
        ["swarm-summary", "--json", "--repo-root", "repo_x", "--shifts-dir", "shifts_x"]
    )
    assert args.command == "swarm-summary"
    assert args.json is True
    assert args.repo_root == Path("repo_x")
    assert args.shifts_dir == Path("shifts_x")


def test_build_swarm_summary_rollups_bom_and_parse_errors(tmp_path: Path) -> None:
    shifts = tmp_path / ".ops" / "shifts"
    done_ok = tmp_path / "done_ok.json"
    done_ok.write_text(json.dumps({"conversation_id": "cid-done-sentinel"}), encoding="utf-8")
    done_mismatch = tmp_path / "done_mismatch.json"
    done_mismatch.write_text(json.dumps({"conversation_id": "cid-other"}), encoding="utf-8")

    _write_card(
        shifts / "active" / "l1.json",
        {"conversation_id": "cid-l1", "slot": "l1-core", "level": "L1", "status": "RUNNING"},
        bom=True,
    )
    _write_card(
        shifts / "active" / "l3.json",
        {"conversation_id": "cid-l3", "slot": "l3-build", "level": "l3", "status": "ACTIVE"},
    )
    _write_card(
        shifts / "active" / "done_status.json",
        {"conversation_id": "cid-done", "slot": "s-done", "level": "L2", "status": "DONE"},
    )
    _write_card(
        shifts / "active" / "done_sentinel.json",
        {
            "conversation_id": "cid-done-sentinel",
            "slot": "s-sent",
            "level": "L3",
            "status": "RUNNING",
            "done_sentinel": str(done_ok),
        },
    )
    _write_card(
        shifts / "active" / "stale_sentinel.json",
        {
            "conversation_id": "cid-stale",
            "slot": "s-stale",
            "level": "L2",
            "status": "RUNNING",
            "done_sentinel": str(done_mismatch),
        },
    )
    _write_card(
        shifts / "active" / "blocked.json",
        {"conversation_id": "cid-blk", "slot": "s-blk", "level": "L3", "status": "BLOCKED"},
    )
    _write_card(
        shifts / "active" / "unresolved.json",
        {"conversation_id": "cid-unk", "slot": "s-unk", "level": "L2", "status": ""},
    )
    _write_card(
        shifts / "retired" / "old.json",
        {"conversation_id": "cid-ret", "slot": "s-ret", "level": "L1", "status": "RETIRED"},
    )
    (shifts / "active" / "corrupt.json").write_text("{not valid json", encoding="utf-8")

    summary = build_swarm_summary(shifts_dir=shifts)
    assert summary["total"] == 8
    assert summary["active"] == 3
    assert summary["completed"] == 2
    assert summary["blocked"] == 1
    assert summary["retired"] == 1
    assert summary["unresolved"] == 1
    assert summary["parse_errors"] == 1
    assert summary["by_level"] == {"L1": 1, "L2": 1, "L3": 1}
    assert "blocked/stalled" in summary["next_action"].lower()
    assert not _FORBIDDEN_TIMING_RE.search(json.dumps(summary))


def test_next_action_priority_states() -> None:
    blocked = build_swarm_summary(rows=[{"status": "STALLED", "level": "L2"}])
    assert "1 blocked/stalled lane" in blocked["next_action"]

    parse_err = build_swarm_summary(rows=[], parse_errors=2)
    assert "2 unreadable shift card files" in parse_err["next_action"]

    unresolved = build_swarm_summary(rows=[{"status": "UNKNOWN", "level": "L2"}])
    assert "1 unresolved lane" in unresolved["next_action"]

    active = build_swarm_summary(rows=[{"status": "RUNNING", "level": "L1"}])
    assert "1 active lane" in active["next_action"]

    completed = build_swarm_summary(rows=[{"status": "DONE", "level": "L3"}])
    assert "retire finished shifts" in completed["next_action"].lower()

    retired = build_swarm_summary(rows=[{"status": "RETIRED", "level": "L1"}])
    assert "retired" in retired["next_action"].lower()

    empty = build_swarm_summary(rows=[])
    assert "no shift lanes recorded" in empty["next_action"].lower()


def test_cli_plain_english_and_json_parity_no_timing_estimates(
    tmp_path: Path, capsys
) -> None:
    shifts = tmp_path / ".ops" / "shifts"
    _write_card(
        shifts / "active" / "a1.json",
        {"conversation_id": "c-a1", "slot": "a1", "level": "L1", "status": "RUNNING"},
    )
    _write_card(
        shifts / "active" / "a2.json",
        {"conversation_id": "c-a2", "slot": "a2", "level": "L3", "status": "COMPLETED"},
    )
    _write_card(
        shifts / "active" / "a3.json",
        {"conversation_id": "c-a3", "slot": "a3", "level": "L2", "status": "FAILED"},
    )

    rc_plain = cmd_swarm_summary(
        argparse.Namespace(json=False, repo_root=tmp_path, shifts_dir=None)
    )
    out_plain = capsys.readouterr().out
    assert rc_plain == 0
    assert "Swarm Health Summary" in out_plain
    assert "Active lanes:    1 (L1: 1)" in out_plain
    assert "Completed:       1" in out_plain
    assert "Blocked/stalled: 1" in out_plain
    assert "Next action:" in out_plain
    assert not _FORBIDDEN_TIMING_RE.search(out_plain)

    rc_json = cmd_swarm_summary(
        argparse.Namespace(json=True, repo_root=tmp_path, shifts_dir=None)
    )
    out_json = capsys.readouterr().out
    assert rc_json == 0
    payload = json.loads(out_json)
    assert payload["active"] == 1
    assert payload["completed"] == 1
    assert payload["blocked"] == 1
    assert payload["by_level"] == {"L1": 1}
    assert payload["next_action"] in out_plain
    assert not _FORBIDDEN_TIMING_RE.search(out_json)
    for key in payload:
        assert not _FORBIDDEN_TIMING_RE.search(str(key))


def test_source_modules_contain_no_forbidden_timing_terms() -> None:
    cell_src = Path("fractalpus/commands/swarm_summary_cell.py").read_text(encoding="utf-8")
    assert not _FORBIDDEN_TIMING_RE.search(cell_src)
