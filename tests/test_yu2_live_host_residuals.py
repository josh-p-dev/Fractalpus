"""Tests for YU-2 (#7679) live-host residuals: autopilot status PID & smartscripts doctor index refresh."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from fractalpus.commands.autopilot_cmd import cmd_autopilot_status
from fractalpus.smartscripts.__main__ import _cmd_doctor


def test_autopilot_status_detects_live_native_hub_pid_lock(
    tmp_path: Path,
    monkeypatch: Any,
    capsys: Any,
) -> None:
    """autopilot status reports alive=True and hub PID when native hub lock is active."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    pid_path = tmp_path / "hub.pid"
    pid_path.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(
        "fractalpus.autopilot.multi_repo_hub.inspect_hub_status",
        lambda _repo: {
            "hub_mode": True,
            "hub_pid": None,
            "hub_alive": False,
            "hub_status": "stopped",
            "hub_rss_mb": None,
            "pid_path": str(pid_path),
            "enrolled_repos_count": 1,
            "repo_enrolled": True,
        },
    )
    monkeypatch.setattr(
        "fractalpus.autopilot.native_hub_bridge.inspect_hub_pid_lock",
        lambda _path: {
            "active": True,
            "pid": 4242,
            "engine": "native_blood",
            "status": "active",
            "reason": "native_blood_marker_match",
        },
    )
    monkeypatch.setattr(
        "fractalpus.autopilot.multi_repo_hub.get_process_rss_mb",
        lambda _pid: 12.5,
    )

    args = argparse.Namespace(
        repo=str(repo_dir),
        shifts_dir=None,
        all_repos=False,
        json=True,
    )
    rc = cmd_autopilot_status(args)
    assert rc == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["alive"] is True
    assert payload["pid"] == 4242
    assert payload["hub_mode"] is True
    assert payload["hub_alive"] is True
    assert payload["hub_pid"] == 4242
    assert payload["hub_engine"] == "native_blood"
    assert payload["hub_rss_mb"] == 12.5
    assert payload["status"] == "running"


def test_smartscripts_doctor_refreshes_stale_capability_index(
    tmp_path: Path,
    capsys: Any,
) -> None:
    """smartscripts doctor refreshes a stale on-disk capability_index.json so stale=False."""
    store_dir = tmp_path / "smartscripts"
    skill_dir = store_dir / "sample-skill"
    skill_dir.mkdir(parents=True)

    script_path = skill_dir / "run.py"
    script_bytes = b"print('ok')\n"
    script_path.write_bytes(script_bytes)
    script_sha = hashlib.sha256(script_bytes).hexdigest()

    manifest = {
        "schema_version": "smartscript.v2",
        "skill_id": "sample-skill",
        "name": "Sample Skill",
        "description": "Minimal test skill.",
        "entrypoint": "run.py",
        "runtime": "python",
        "script_sha256": script_sha,
        "health_state": "healthy",
        "state": "active",
        "parameters": [],
    }
    (skill_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    # Seed a stale capability_index.json with 0 skills while the store has 1 skill.
    index_path = store_dir / "capability_index.json"
    index_path.write_text(json.dumps({"skills": []}), encoding="utf-8")

    args = argparse.Namespace(
        store_dir=str(store_dir),
        fix=False,
        dry_run=False,
        json=True,
    )
    rc = _cmd_doctor(args)
    assert rc == 0

    payload = json.loads(capsys.readouterr().out)
    cap_idx = payload["capability_index"]
    assert cap_idx["refreshed"] is True
    assert cap_idx["stale"] is False
    assert cap_idx["skill_count"] >= 1

    on_disk = json.loads(index_path.read_text(encoding="utf-8"))
    assert len(on_disk["skills"]) == cap_idx["skill_count"]
    assert any(entry.get("skill_id") == "sample-skill" for entry in on_disk["skills"])
