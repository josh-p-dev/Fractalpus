"""Focused tests for `fractalpus bus status --summary` (Epic J #200)."""
from __future__ import annotations

import argparse
import json
import pathlib
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import org_bus  # noqa: E402


def _make_manifest(tmp_path: pathlib.Path, conversations: list[dict]) -> pathlib.Path:
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps({"conversations": conversations}), encoding="utf-8")
    return manifest_path


def _status_args(
    manifest_path: pathlib.Path,
    *,
    summary: bool = False,
    include_retired: bool = False,
    only_active: bool = False,
    fmt: str = "json",
) -> argparse.Namespace:
    return argparse.Namespace(
        manifest=str(manifest_path),
        tree=False,
        ascii=False,
        json=False,
        summary=summary,
        format=fmt,
        shifts_dir=str(manifest_path.parent / "shifts"),
        repo_root=str(manifest_path.parent),
        max_age_hours=24.0,
        include_retired=include_retired,
        only_active=only_active,
        all=False,
    )


def test_status_summary_counts_size_and_elapsed_ms(tmp_path: pathlib.Path, capsys):
    manifest_path = _make_manifest(
        tmp_path,
        [
            {"slot": "l0_root", "conversation_id": "cid-l0", "level": "L0", "status": "RUNNING"},
            {"slot": "l1_a", "conversation_id": "cid-l1a", "level": "L1", "status": "DONE"},
            {"slot": "l2_a", "conversation_id": "cid-l2a", "level": "L2", "status": "FAILED"},
            {"slot": "l2_b", "conversation_id": "cid-l2b", "level": "L2", "status": "UNKNOWN"},
            {"slot": "l3_a", "conversation_id": "cid-l3a", "level": "L3", "status": "DONE", "retired": True},
        ],
    )

    rc = org_bus.cmd_status(_status_args(manifest_path, summary=True, include_retired=True))
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert len(out.encode("utf-8")) < 2048

    data = json.loads(out)
    assert data["total"] == 5
    assert data["active"] == 1
    assert data["done"] == 1
    assert data["failed"] == 1
    assert data["retired"] == 1
    assert data["unresolved"] == 1
    assert data["by_level"] == {"L0": 1, "L1": 1, "L2": 2, "L3": 1}
    assert isinstance(data["elapsed_ms"], (int, float))
    assert 0 <= data["elapsed_ms"] < 60_000


def test_status_default_remains_backward_compatible_list(tmp_path: pathlib.Path, capsys):
    manifest_path = _make_manifest(
        tmp_path,
        [
            {"slot": "l1_a", "conversation_id": "cid-l1a", "level": "L1", "status": "DONE"},
            {"slot": "l2_a", "conversation_id": "cid-l2a", "level": "L2", "status": "RUNNING"},
        ],
    )

    rc = org_bus.cmd_status(_status_args(manifest_path, summary=False))
    assert rc == 0
    out = capsys.readouterr().out
    rows = json.loads(out)
    assert isinstance(rows, list)
    assert len(rows) == 2
    assert rows[0]["slot"] == "l1_a"
    assert rows[0]["status"] == "DONE"
    assert rows[1]["slot"] == "l2_a"
    assert rows[1]["status"] == "RUNNING"


def test_status_format_table_populated(tmp_path: pathlib.Path, capsys):
    manifest_path = _make_manifest(
        tmp_path,
        [
            {
                "slot": "l1_core",
                "conversation_id": "cid-l1",
                "level": "L1",
                "role": "builder",
                "model": "gemini-4-neon-medium",
                "steps": 42,
                "status": "RUNNING",
            },
            {
                "slot": "l2_api",
                "conversation_id": "cid-l2",
                "level": "L2",
                "role": "reviewer",
                "status": "DONE",
            },
        ],
    )

    rc = org_bus.cmd_status(_status_args(manifest_path, fmt="table"))
    assert rc == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 4
    header_cols = lines[0].split()
    assert header_cols == ["slot", "level", "role", "model", "steps", "zone", "state"]
    assert all(ch in "- " for ch in lines[1])
    assert "l1_core" in lines[2]
    assert "L1" in lines[2]
    assert "builder" in lines[2]
    assert "gemini-4-neon-medium" in lines[2]
    assert "42" in lines[2]
    assert "RUNNING" in lines[2]
    assert "l2_api" in lines[3]
    assert "L2" in lines[3]
    assert "reviewer" in lines[3]
    assert "DONE" in lines[3]


def test_status_format_table_empty(tmp_path: pathlib.Path, capsys):
    manifest_path = _make_manifest(tmp_path, [])

    rc = org_bus.cmd_status(_status_args(manifest_path, fmt="table"))
    assert rc == 0
    assert capsys.readouterr().out.strip() == "(no active shifts)"


def test_status_parser_format_flag(tmp_path: pathlib.Path, capsys, monkeypatch):
    manifest_path = _make_manifest(
        tmp_path,
        [{"slot": "l1_a", "conversation_id": "cid-l1a", "level": "L1", "status": "DONE"}],
    )

    monkeypatch.setattr(sys, "argv", ["org_bus.py", "status", "--manifest", str(manifest_path)])
    rc_default = org_bus.main()
    assert rc_default == 0
    default_rows = json.loads(capsys.readouterr().out)
    assert isinstance(default_rows, list)
    assert default_rows[0]["slot"] == "l1_a"

    monkeypatch.setattr(sys, "argv", ["org_bus.py", "status", "--manifest", str(manifest_path), "--format", "table"])
    rc_table = org_bus.main()
    assert rc_table == 0
    table_lines = capsys.readouterr().out.strip().splitlines()
    assert table_lines[0].split() == ["slot", "level", "role", "model", "steps", "zone", "state"]
    assert "l1_a" in table_lines[2]

    monkeypatch.setattr(sys, "argv", ["org_bus.py", "status", "--manifest", str(manifest_path), "--format", "json"])
    rc_json = org_bus.main()
    assert rc_json == 0
    json_rows = json.loads(capsys.readouterr().out)
    assert isinstance(json_rows, list)
    assert json_rows[0]["slot"] == "l1_a"


def test_status_only_active_json_and_table(tmp_path: pathlib.Path, capsys, monkeypatch):
    manifest_path = _make_manifest(
        tmp_path,
        [
            {"slot": "l1_active", "conversation_id": "cid-active", "level": "L1", "status": "RUNNING"},
            {"slot": "l2_retired", "conversation_id": "cid-retired", "level": "L2", "status": "DONE", "retired": True},
            {"slot": "l2_archived", "conversation_id": "cid-archived", "level": "L2", "status": "DONE", "archived": True},
        ],
    )

    # Default omitted --only-active preserves --include-retired behavior
    rc_default = org_bus.cmd_status(_status_args(manifest_path, include_retired=True))
    assert rc_default == 0
    default_rows = json.loads(capsys.readouterr().out)
    assert [r["slot"] for r in default_rows] == ["l1_active", "l2_retired", "l2_archived"]

    # JSON mode with --only-active hides retired/archived entries (even with --include-retired)
    rc_json = org_bus.cmd_status(_status_args(manifest_path, include_retired=True, only_active=True))
    assert rc_json == 0
    json_rows = json.loads(capsys.readouterr().out)
    assert [r["slot"] for r in json_rows] == ["l1_active"]

    # Table mode via CLI parser with --only-active hides retired/archived rows
    monkeypatch.setattr(
        sys,
        "argv",
        ["org_bus.py", "status", "--manifest", str(manifest_path), "--format", "table", "--include-retired", "--only-active"],
    )
    rc_table = org_bus.main()
    assert rc_table == 0
    table_out = capsys.readouterr().out
    assert "l1_active" in table_out
    assert "l2_retired" not in table_out
    assert "l2_archived" not in table_out
