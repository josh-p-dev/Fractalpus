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


def _status_args(manifest_path: pathlib.Path, *, summary: bool, include_retired: bool = False) -> argparse.Namespace:
    return argparse.Namespace(
        manifest=str(manifest_path),
        tree=False,
        ascii=False,
        json=False,
        summary=summary,
        shifts_dir=str(manifest_path.parent / "shifts"),
        repo_root=str(manifest_path.parent),
        max_age_hours=24.0,
        include_retired=include_retired,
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
