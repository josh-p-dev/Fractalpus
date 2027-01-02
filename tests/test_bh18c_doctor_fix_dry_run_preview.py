"""Tests for BH-18C: ``fractalpus doctor --fix --dry-run`` Planned Repairs Preview."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from fractalpus.cli import main as cli_main
from fractalpus.commands.cli_cells.doctor_fix_cell import (
    build_planned_actions,
    cmd_doctor_fix,
    format_doctor_fix_human,
    format_planned_repairs_preview,
    run_doctor_fix,
)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}\n{proc.stdout}"
    return proc


def _init_temp_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial commit")
    return repo


def _make_healthy_ops(repo: Path) -> Path:
    ops = repo / ".ops"
    ops.mkdir(exist_ok=True)
    (ops / "CURRENT.md").write_text("# Current\n", encoding="utf-8")
    (ops / "fractalpus.lock.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "plugin_version": "6.4.0",
                "updated_at": "2026-01-01T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    return ops


def _get_dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=10)
    return int(proc.pid)


def _snapshot_tree(root: Path) -> dict[str, str]:
    """Capture a full relative-path -> sha256 snapshot (excluding .git internals)."""
    snap: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if ".git" in rel.parts:
            continue
        if path.is_dir():
            snap[f"{rel.as_posix()}/"] = "<DIR>"
        elif path.is_file():
            snap[rel.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return snap


def test_planned_repairs_preview_human_format_and_ascii_safety(tmp_path: Path) -> None:
    repo = _init_temp_repo(tmp_path)
    ops = _make_healthy_ops(repo)
    (ops / "shifts").mkdir(parents=True)
    dead_pid = _get_dead_pid()
    (ops / "autopilot.pid").write_text(f"{dead_pid}\n", encoding="utf-8")
    (ops / "shifts" / "broken_card.json").write_text('{"shift_id": "s1", ', encoding="utf-8")
    (ops / "hook_daemon.lock").write_text(
        json.dumps({"pid": os.getpid(), "service": "hook_daemon"}),
        encoding="utf-8",
    )

    receipt = run_doctor_fix(repo, dry_run=True)
    text = format_doctor_fix_human(receipt)

    # Pure ASCII so Windows cp1252 terminals never fail to encode.
    text.encode("ascii")

    assert "Planned Repairs Preview (dry-run -- no changes made)" in text
    assert "1. " in text
    assert "2. " in text
    assert "Target:" in text
    assert "autopilot.pid" in text
    assert "broken_card.json" in text
    assert "Risk: low" in text
    assert "Reversibility: reversible" in text
    assert "Reversibility: irreversible" in text
    assert "Protected (skipped for safety):" in text
    assert len(receipt["skipped_safety"]) >= 1
    assert "Next step: fractalpus doctor --fix" in text


def test_planned_repairs_preview_empty_healthy_state(tmp_path: Path) -> None:
    repo = _init_temp_repo(tmp_path)
    _make_healthy_ops(repo)

    receipt = run_doctor_fix(repo, dry_run=True)
    assert receipt["dry_run"] is True
    assert receipt["planned_actions"] == []

    text = format_planned_repairs_preview(receipt)
    assert "Planned Repairs Preview (dry-run -- no changes made)" in text
    assert "No repairs needed -- system looks healthy." in text
    assert "Next step:" not in text


def test_planned_actions_schema_and_ops_compaction_candidates() -> None:
    synthetic_receipt: dict[str, Any] = {
        "dry_run": True,
        "repaired": [
            {
                "category": "ops_state",
                "code": "torn_ops_json",
                "path": ".ops/state/broken.json",
                "action": "quarantine_and_remove",
                "detail": "Quarantine torn JSON file",
                "quarantined_to": ".ops/quarantine/broken.json",
            },
            {
                "category": "pid_locks",
                "code": "stale_pid_lock",
                "path": ".ops/autopilot.pid",
                "action": "remove_stale_lock",
                "detail": "Remove stale dead-PID lockfile",
            },
            {
                "category": "ops_state",
                "code": "missing_lockfile",
                "path": ".ops/fractalpus.lock.json",
                "action": "rebuild_lockfile",
                "detail": "Rebuild missing lockfile",
            },
            {
                "category": "git",
                "code": "force_reset",
                "path": ".git/HEAD",
                "action": "force_reset",
                "detail": "Force reset HEAD",
            },
        ],
        "ops_auto_compaction": {
            "dry_run": True,
            "candidates": [
                {
                    "path": ".ops/cache/old.stale",
                    "category": "stale_artifacts",
                    "reason": "expired_ttl",
                }
            ],
        },
        "skipped_safety": [],
    }

    actions = build_planned_actions(synthetic_receipt)
    expected_count = len(synthetic_receipt["repaired"]) + len(
        synthetic_receipt["ops_auto_compaction"]["candidates"]
    )
    assert len(actions) == expected_count
    assert [a["target_path"] for a in actions] == [
        *[entry["path"] for entry in synthetic_receipt["repaired"]],
        *[c["path"] for c in synthetic_receipt["ops_auto_compaction"]["candidates"]],
    ]

    # Entry 1: quarantine -> low / reversible, includes both original and destination target
    assert actions[0]["index"] == 1
    assert actions[0]["risk"] == "low"
    assert actions[0]["reversibility"] == "reversible"
    assert ".ops/state/broken.json" in actions[0]["targets"]
    assert ".ops/quarantine/broken.json" in actions[0]["targets"]

    # Entry 2: stale pid lock -> low / irreversible
    assert actions[1]["risk"] == "low"
    assert actions[1]["reversibility"] == "irreversible"

    # Entry 3: rebuild -> medium / partially reversible
    assert actions[2]["risk"] == "medium"
    assert actions[2]["reversibility"] == "partially reversible"

    # Entry 4: force_reset -> high / irreversible
    assert actions[3]["risk"] == "high"
    assert actions[3]["reversibility"] == "irreversible"

    # Entry 5: ops_auto_compaction candidate included
    assert actions[4]["source"] == "ops_auto_compaction"
    assert actions[4]["target_path"] == ".ops/cache/old.stale"
    assert actions[4]["risk"] == "low"
    assert actions[4]["reversibility"] == "irreversible"


def test_cli_doctor_fix_dry_run_json_and_zero_mutation(tmp_path: Path, capsys: object) -> None:
    repo = _init_temp_repo(tmp_path)
    ops = _make_healthy_ops(repo)
    dead_pid = _get_dead_pid()
    (ops / "autopilot.pid").write_text(f"{dead_pid}\n", encoding="utf-8")

    before = _snapshot_tree(repo)

    rc = cli_main(["doctor", "--fix", "--dry-run", "--json", "--repo", str(repo)])
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert rc in (0, 1, 2)
    assert captured.out.strip(), f"Expected JSON output; stderr={captured.err}"

    payload = json.loads(captured.out)
    assert payload["dry_run"] is True
    assert isinstance(payload["planned_actions"], list)
    assert len(payload["planned_actions"]) >= 1
    assert payload["self_repair"]["dry_run"] is True
    assert payload["self_repair"]["planned_actions"] == payload["planned_actions"]

    first = payload["planned_actions"][0]
    assert {"action", "description", "targets", "target_path", "risk", "reversibility"}.issubset(
        first.keys()
    )
    assert first["risk"] in ("low", "medium", "high")
    assert first["reversibility"] in ("reversible", "partially reversible", "irreversible")

    after = _snapshot_tree(repo)
    assert after == before, "doctor --fix --dry-run must perform ZERO filesystem mutations"


def test_cli_doctor_fix_dry_run_human_and_standalone_zero_mutation(
    tmp_path: Path,
    capsys: object,
) -> None:
    repo = _init_temp_repo(tmp_path)
    ops = _make_healthy_ops(repo)
    dead_pid = _get_dead_pid()
    (ops / "mcp_server.pid").write_text(f"{dead_pid}\n", encoding="utf-8")

    before = _snapshot_tree(repo)

    # Human CLI output via fractalpus doctor --fix --dry-run
    cli_main(["doctor", "--fix", "--dry-run", "--repo", str(repo)])
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert "Planned Repairs Preview (dry-run -- no changes made)" in captured.out
    assert "mcp_server.pid" in captured.out
    assert "Risk:" in captured.out
    assert "Reversibility:" in captured.out
    assert "Next step: fractalpus doctor --fix" in captured.out

    # Standalone doctor-fix --dry-run --json
    import argparse

    rc_stand = cmd_doctor_fix(
        argparse.Namespace(repo=str(repo), dry_run=True, yes=False, json=True)
    )
    captured_stand = capsys.readouterr()  # type: ignore[attr-defined]
    assert rc_stand == 0
    stand_payload = json.loads(captured_stand.out)
    assert stand_payload["dry_run"] is True
    assert len(stand_payload["planned_actions"]) >= 1

    after = _snapshot_tree(repo)
    assert after == before, "dry-run preview must not mutate any file or directory"
