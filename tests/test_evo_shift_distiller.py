"""Behavioral tests for #2100 <500ms Cross-Shift Lossless Context Distillation."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands
from fractalpus.commands.distill_cmd import cmd_distill, register_parser
from fractalpus.distiller import (
    DEFAULT_MAX_BYTES,
    distill_shift_context,
    harvest_invariants,
    harvest_subtree,
    verify_lossless,
)


def _make_sample_context():
    registry = {
        "active_shifts": [
            {
                "conversation_id": "cid-l0-root-0001",
                "slot": "l0-director",
                "level": "L0",
                "role": "director",
                "status": "active",
                "issue": 2093,
            },
            {
                "conversation_id": "cid-l1-epic-0002",
                "slot": "l1-epic-2",
                "level": "L1",
                "role": "epic_director",
                "status": "running",
                "parent_cid": "cid-l0-root-0001",
                "issue": 2100,
                "pr": 2170,
            },
            {
                "conversation_id": "cid-old-retired-9999",
                "slot": "l2-old",
                "level": "L2",
                "status": "retired",
                "retired": True,
            },
        ]
    }
    git_state = {
        "head_sha": "abcdef1234567890abcdef1234567890abcdef12",
        "branch": "feat/evo-2100-shift-distiller",
        "dirty": True,
        "dirty_files": 2,
        "recent_commits": ["abcdef1 feat: add shift distiller"],
    }
    prs = [
        {
            "number": 2164,
            "title": "feat: evo 2094 & 2095",
            "state": "MERGED",
            "headRefName": "feat/evo-2094",
            "headRefOid": "1122334455667788",
        },
        {
            "number": 2170,
            "title": "feat: shift distiller",
            "state": "OPEN",
            "headRefName": "feat/evo-2100-shift-distiller",
            "headRefOid": "abcdef1234567890",
            "isDraft": False,
        },
    ]
    invariants = {
        "goal": "Keep shift rotations under 5s with zero momentum loss (#2093)",
        "invariants": [
            {"id": "INV-1", "summary": "Hot path must stay deterministic <500ms"},
            {"id": "INV-2", "summary": "Never duplicate SSOT literals"},
        ],
        "blockers": [
            {"id": "BLK-42", "summary": "Waiting on CI gate for #2100", "severity": "P1"}
        ],
    }
    return registry, git_state, prs, invariants


def test_distill_end_to_end_lossless_and_artifacts(tmp_path: Path) -> None:
    registry, git_state, prs, invariants = _make_sample_context()
    out_md = tmp_path / "SHIFT_HANDOFF.md"
    out_json = tmp_path / "SHIFT_HANDOFF.json"

    result = distill_shift_context(
        repo_dir=tmp_path,
        registry_data=registry,
        git_state=git_state,
        prs_data=prs,
        invariants_data=invariants,
        max_bytes=DEFAULT_MAX_BYTES,
        out_md=out_md,
        out_json=out_json,
    )

    assert result.lossless_check.passed is True
    assert result.lossless_check.within_budget is True
    assert result.lossless_check.missing_ids == []
    assert result.byte_size <= DEFAULT_MAX_BYTES
    assert result.elapsed_ms < 500.0

    # Retired shift card must be excluded; active ones preserved.
    assert "cid-l0-root-0001" in result.markdown
    assert "cid-l1-epic-0002" in result.markdown
    assert "cid-old-retired-9999" not in result.markdown
    assert "abcdef123456" in result.markdown
    assert "#2164" in result.markdown
    assert "#2170" in result.markdown
    assert "#2100" in result.markdown
    assert "BLK-42" in result.markdown

    # Verify atomic artifact files on disk.
    assert out_md.read_text(encoding="utf-8") == result.markdown
    saved_json = json.loads(out_json.read_text(encoding="utf-8"))
    assert saved_json["lossless_check"]["passed"] is True
    assert saved_json["byte_size"] == result.byte_size
    assert saved_json["elapsed_ms"] == result.elapsed_ms


def test_large_org_tree_compresses_under_4kb_and_500ms(tmp_path: Path) -> None:
    nodes = [
        {
            "conversation_id": f"cid-{i:04d}",
            "slot": f"worker-slot-{i:03d}",
            "level": "L3" if i > 10 else "L2",
            "role": "builder",
            "status": "active",
            "parent_cid": "cid-0000" if i > 0 else "",
            "issue": 2100 + i,
        }
        for i in range(60)
    ]
    prs = [
        {
            "number": 3000 + i,
            "title": f"feat(module-{i}): long descriptive pull request title for stress test",
            "state": "OPEN",
            "headRefName": f"feat/stress-branch-{i}",
            "headRefOid": f"{i:012x}",
        }
        for i in range(30)
    ]
    invariants = {
        "invariants": [
            {
                "id": f"INV-{i}",
                "summary": f"Maintain strict behavioral invariant number {i} across all rotations",
            }
            for i in range(25)
        ],
        "blockers": [
            {
                "id": f"BLK-{i}",
                "summary": f"Open blocker {i} affecting rollout coordination",
                "severity": "P1",
            }
            for i in range(15)
        ],
    }
    git_state = {
        "head_sha": "deadbeefcafe1234567890abcdef1234567890ab",
        "branch": "main",
        "dirty": False,
        "dirty_files": 0,
        "recent_commits": [f"{i:07x} commit message {i}" for i in range(5)],
    }

    result = distill_shift_context(
        repo_dir=tmp_path,
        registry_data={"active_shifts": nodes},
        git_state=git_state,
        prs_data=prs,
        invariants_data=invariants,
        max_bytes=DEFAULT_MAX_BYTES,
    )

    assert result.elapsed_ms < 500.0
    assert result.byte_size <= DEFAULT_MAX_BYTES
    assert result.lossless_check.within_budget is True
    assert result.lossless_check.passed is True
    assert result.lossless_check.missing_ids == []
    assert result.lossless_check.compression_tier >= 1


def test_harvest_subtree_from_shift_card_directory(tmp_path: Path) -> None:
    bus_dir = tmp_path / ".ops" / "bus"
    bus_dir.mkdir(parents=True)

    (bus_dir / "active_l1.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-active-l1",
                "slot": "l1-a",
                "level": "L1",
                "status": "active",
            }
        ),
        encoding="utf-8",
    )
    (bus_dir / "retired_l2.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-retired-l2",
                "slot": "l2-old",
                "level": "L2",
                "status": "retired",
                "retired": True,
                "archived": True,
            }
        ),
        encoding="utf-8",
    )

    nodes = harvest_subtree(repo_dir=tmp_path)
    cids = [n["cid"] for n in nodes]
    assert cids == ["cid-active-l1"]


def test_harvest_invariants_ignores_superseded_mission(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    mission_path = ops_dir / "MISSION.json"
    mission_path.write_text(
        json.dumps(
            {
                "status": "active",
                "superseded_by": "mission-v2",
                "goal": "Stale goal that must be ignored",
            }
        ),
        encoding="utf-8",
    )
    invs, blks = harvest_invariants(repo_dir=tmp_path)
    assert invs == []
    assert blks == []

    mission_path.write_text(
        json.dumps(
            {
                "status": "active",
                "superseded_by": None,
                "goal": "Live mission goal (#2093)",
                "blockers": [{"id": "BLK-9", "summary": "Live blocker"}],
            }
        ),
        encoding="utf-8",
    )
    invs, blks = harvest_invariants(repo_dir=tmp_path)
    assert len(invs) == 1
    assert invs[0]["summary"] == "Live mission goal (#2093)"
    assert [b["id"] for b in blks] == ["BLK-9"]


def test_verify_lossless_detects_missing_ids_and_budget() -> None:
    report = verify_lossless(
        "# HANDOFF\ncid-1\n",
        ["cid-1", "cid-2"],
        max_bytes=10,
        elapsed_ms=1.25,
        compression_tier=3,
    )
    assert report.passed is False
    assert report.within_budget is False
    assert report.missing_ids == ["cid-2"]
    assert report.preserved_count == 1


def test_cli_distill_command_discovery_and_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("JEV_API_KEY", "")
    registry, _git_state, prs, invariants = _make_sample_context()

    reg_file = tmp_path / "registry.json"
    prs_file = tmp_path / "prs.json"
    inv_file = tmp_path / "invariants.json"
    out_md = tmp_path / "out" / "SHIFT_HANDOFF.md"
    out_json = tmp_path / "out" / "SHIFT_HANDOFF.json"

    reg_file.write_text(json.dumps(registry), encoding="utf-8")
    prs_file.write_text(json.dumps(prs), encoding="utf-8")
    inv_file.write_text(json.dumps(invariants), encoding="utf-8")

    commands = discover_commands()
    assert "distill" in commands

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    register_parser(sub)
    args = parser.parse_args(
        [
            "distill",
            "--repo",
            str(tmp_path),
            "--registry",
            str(reg_file),
            "--prs-json",
            str(prs_file),
            "--invariants-file",
            str(inv_file),
            "--max-bytes",
            "4096",
            "--out-md",
            str(out_md),
            "--out-json",
            str(out_json),
            "--json",
        ]
    )

    rc = cmd_distill(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["lossless_check"]["passed"] is True
    assert payload["byte_size"] <= 4096
    assert out_md.is_file()
    assert out_json.is_file()
