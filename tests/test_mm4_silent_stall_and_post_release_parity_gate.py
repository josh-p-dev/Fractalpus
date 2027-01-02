"""Behavioral & negative tests for MM-4 (#9971): Silent-Stall Watchdog + Local-Parity Gate.

Covers:
1. Dropped-wakeup stall detection in ``fractalpus/supervisor/stall.py``:
   - dirty worktree + missing DONE.json + idle -> emits ``STALL_RESCUE``
   - commits ahead of base + missing DONE.json + idle -> emits ``STALL_RESCUE``
   - idle transcript mtime past stall threshold + missing DONE.json -> emits ``STALL_RESCUE``
   - DONE.json present -> never fires
   - retired/completed card -> never fires
2. ``fractalpus/bus/stalled_child_auto_nudge.py``:
   - emits structured ``[STALL_RESCUE]`` nudge to child CID
   - escalates to ``parent_cid`` after policy-driven bounded retries with exponential backoff
   - skips card when ``DONE.json`` exists
   - derives thresholds from repo config (no invented caps)
3. Fail-closed Post-Release Local-Parity Gate in ``fractalpus/release_parity_mirror.py``
   and CLI wiring in ``fractalpus/commands/cli_cells/release_parity_cell.py``:
   - passes when all 3 surfaces (Python interpreter ``-I``, ``plugin.json``, ``fractalpus-native`` SHA-256) match tag
   - fails closed (exit != 0 + structured skew receipt) when ``plugin.json`` lags by ``vX.Y.(Z-1)``
   - fails closed when a Python interpreter reports a lagging version
   - fails closed when ``fractalpus-native`` SHA-256 mismatches ``SHA256SUMS.txt``
   - fails closed when repo ``pyproject.toml`` disagrees with released tag
   - CI runner safety: gracefully skips (ok=True, skipped=True, exit_code=0) when local plugin dir
     is absent in non-forced CI mode, and fails closed when ``force=True`` / ``--force-local-parity``
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bus.stalled_child_auto_nudge import (
    detect_stalled_children,
    nudge_stalled_children,
)
from fractalpus.commands.cli_cells.release_parity_cell import passthrough_dispatch
from fractalpus.release_parity_mirror import run_post_release_local_parity_gate
from fractalpus.supervisor.stall import (
    EVENT_STALL_RESCUE,
    evaluate_dropped_wakeup_stall,
)

CHILD_CID = "aaaa1111-1111-1111-1111-111111111111"
PARENT_CID = "bbbb2222-2222-2222-2222-222222222222"


class _FakeOrgBus:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def send_conversation_message(self, cid: str, text: str) -> dict[str, Any]:
        self.sent.append((cid, text))
        return {"ok": True, "sent": True, "conversation_id": cid}


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_worktree(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test Bot")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "chore: base commit")
    return repo


def _write_card(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _make_fake_python_script(tmp_path: Path, name: str, reported_version: str) -> Path:
    """Create a real executable wrapper that responds to ``-I -c ...`` with a fixed version."""
    if sys.platform == "win32":
        script = tmp_path / f"{name}.cmd"
        script.write_text(f"@echo off\r\necho {reported_version}\r\n", encoding="utf-8")
    else:
        script = tmp_path / name
        script.write_text(f"#!/bin/sh\necho {reported_version}\n", encoding="utf-8")
        script.chmod(0o755)
    return script


def _make_release_repo(root: Path, *, version: str = "2.4.1") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "fractalpus"\nversion = "{version}"\ndependencies = []\n',
        encoding="utf-8",
    )
    (root / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": version}, indent=2) + "\n",
        encoding="utf-8",
    )
    return root


# ---------------------------------------------------------------------------
# 1. Dropped-Wakeup Stall Detection (supervisor/stall.py)
# ---------------------------------------------------------------------------


def test_dropped_wakeup_detects_dirty_worktree_missing_done(tmp_path: Path) -> None:
    wt = _init_git_worktree(tmp_path / "wt_dirty")
    (wt / "README.md").write_text("uncommitted edit\n", encoding="utf-8")
    entry = {
        "slot": "sniper-dirty",
        "conversation_id": CHILD_CID,
        "parent_cid": PARENT_CID,
        "status": "active",
        "worktree_path": str(wt),
    }

    evt = evaluate_dropped_wakeup_stall(
        "sniper-dirty",
        CHILD_CID,
        entry=entry,
        base_ref="main",
        stall_seconds=600.0,
        now_ts=2000.0,
        last_heartbeat_ts=1000.0,
        nonblocking=True,
    )
    assert evt is not None
    assert evt["event"] == EVENT_STALL_RESCUE
    assert "dirty_worktree" in evt["data"]["signals"]
    assert evt["data"]["is_dirty"] is True
    assert evt["data"]["dirty_files_count"] >= 1
    assert evt["data"]["parent_cid"] == PARENT_CID
    assert evt["data"]["done_present"] is False


def test_dropped_wakeup_detects_commits_ahead_missing_done(tmp_path: Path) -> None:
    wt = _init_git_worktree(tmp_path / "wt_ahead")
    _git(wt, "checkout", "-b", "sniper/ahead")
    (wt / "work.txt").write_text("committed work\n", encoding="utf-8")
    _git(wt, "add", "work.txt")
    _git(wt, "commit", "-m", "feat: unpushed sniper commit")
    entry = {
        "slot": "sniper-ahead",
        "conversation_id": CHILD_CID,
        "parent_cid": PARENT_CID,
        "status": "active",
        "worktree_path": str(wt),
    }

    evt = evaluate_dropped_wakeup_stall(
        "sniper-ahead",
        CHILD_CID,
        entry=entry,
        base_ref="main",
        stall_seconds=600.0,
        now_ts=2000.0,
        last_heartbeat_ts=1000.0,
        nonblocking=True,
    )
    assert evt is not None
    assert evt["event"] == EVENT_STALL_RESCUE
    assert "commits_ahead" in evt["data"]["signals"]
    assert evt["data"]["commits_ahead"] == 1


def test_dropped_wakeup_detects_idle_transcript_mtime(tmp_path: Path) -> None:
    brain_root = tmp_path / "brain_root"
    tx_path = brain_root / CHILD_CID / ".system_generated" / "logs" / "transcript.jsonl"
    tx_path.parent.mkdir(parents=True, exist_ok=True)
    tx_path.write_text('{"event":"step"}\n', encoding="utf-8")
    os.utime(tx_path, (1000.0, 1000.0))

    entry = {
        "slot": "sniper-tx-idle",
        "conversation_id": CHILD_CID,
        "parent_cid": PARENT_CID,
        "status": "active",
    }
    evt = evaluate_dropped_wakeup_stall(
        "sniper-tx-idle",
        CHILD_CID,
        entry=entry,
        brain_roots=[brain_root],
        stall_seconds=600.0,
        now_ts=2000.0,
        nonblocking=True,
    )
    assert evt is not None
    assert evt["event"] == EVENT_STALL_RESCUE
    assert "idle_transcript" in evt["data"]["signals"]
    assert evt["data"]["transcript_age_s"] == pytest.approx(1000.0, abs=1.0)


def test_dropped_wakeup_skips_when_done_json_or_retired(tmp_path: Path) -> None:
    wt = _init_git_worktree(tmp_path / "wt_done")
    (wt / "README.md").write_text("dirty but done\n", encoding="utf-8")
    (wt / "DONE.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
    entry = {
        "slot": "sniper-done",
        "conversation_id": CHILD_CID,
        "status": "active",
        "worktree_path": str(wt),
    }
    assert (
        evaluate_dropped_wakeup_stall(
            "sniper-done",
            CHILD_CID,
            entry=entry,
            base_ref="main",
            stall_seconds=10.0,
            now_ts=5000.0,
            last_heartbeat_ts=100.0,
            nonblocking=True,
        )
        is None
    )

    retired_entry = {**entry, "status": "retired"}
    assert (
        evaluate_dropped_wakeup_stall(
            "sniper-done",
            CHILD_CID,
            entry=retired_entry,
            base_ref="main",
            done_present=False,
            stall_seconds=10.0,
            now_ts=5000.0,
            last_heartbeat_ts=100.0,
            nonblocking=True,
        )
        is None
    )


# ---------------------------------------------------------------------------
# 2. STALL_RESCUE Nudge + Parent Escalation (stalled_child_auto_nudge.py)
# ---------------------------------------------------------------------------


def test_auto_nudge_emits_stall_rescue_and_escalates_to_parent(tmp_path: Path) -> None:
    wt = _init_git_worktree(tmp_path / "wt_nudge")
    (wt / "dirty.py").write_text("x = 1\n", encoding="utf-8")
    shifts_dir = tmp_path / "shifts"
    receipt = tmp_path / "nudge_receipt.json"
    now = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)

    # Fresh heartbeat so only dropped-wakeup dirty worktree + idle transcript triggers it.
    brain_root = tmp_path / "brain_root"
    tx_path = brain_root / CHILD_CID / ".system_generated" / "logs" / "transcript.jsonl"
    tx_path.parent.mkdir(parents=True, exist_ok=True)
    tx_path.write_text('{"step": 1}\n', encoding="utf-8")
    old_ts = (now - timedelta(seconds=3600)).timestamp()
    os.utime(tx_path, (old_ts, old_ts))

    _write_card(
        shifts_dir / "active" / "mm4.json",
        {
            "conversation_id": CHILD_CID,
            "parent_cid": PARENT_CID,
            "slot": "sniper-mm4",
            "status": "active",
            "worktree_path": str(wt),
            "last_heartbeat_utc": (now - timedelta(seconds=30)).isoformat(),
        },
    )

    bus = _FakeOrgBus()

    # Attempt 1: nudges child with STALL_RESCUE, no escalation yet (escalate_after_retries=2).
    r1 = nudge_stalled_children(
        shifts_dir=str(shifts_dir),
        stall_seconds=600.0,
        cooldown_seconds=300.0,
        escalate_after_retries=2,
        backoff_multiplier=2.0,
        receipt_path=str(receipt),
        now_utc=now,
        brain_roots=[brain_root],
        base_ref="main",
        org_bus_mod=bus,
    )
    assert r1["nudged_count"] == 1
    assert r1["escalated_count"] == 0
    assert "[STALL_RESCUE]" in bus.sent[0][1]
    assert bus.sent[0][0] == CHILD_CID
    assert r1["nudged"][0]["event"] == EVENT_STALL_RESCUE
    assert "dirty_worktree" in r1["nudged"][0]["stall_signals"]
    assert "idle_transcript" in r1["nudged"][0]["stall_signals"]

    # Within cooldown -> skipped.
    r_cd = nudge_stalled_children(
        shifts_dir=str(shifts_dir),
        stall_seconds=600.0,
        cooldown_seconds=300.0,
        escalate_after_retries=2,
        backoff_multiplier=2.0,
        receipt_path=str(receipt),
        now_utc=now + timedelta(seconds=120),
        brain_roots=[brain_root],
        base_ref="main",
        org_bus_mod=bus,
    )
    assert r_cd["nudged_count"] == 0
    assert r_cd["skipped"][0]["reason"] == "cooldown_active"

    # Attempt 2 (after cooldown=300s): still no escalation yet.
    r2 = nudge_stalled_children(
        shifts_dir=str(shifts_dir),
        stall_seconds=600.0,
        cooldown_seconds=300.0,
        escalate_after_retries=2,
        backoff_multiplier=2.0,
        receipt_path=str(receipt),
        now_utc=now + timedelta(seconds=360),
        brain_roots=[brain_root],
        base_ref="main",
        org_bus_mod=bus,
    )
    assert r2["nudged_count"] == 1
    assert r2["escalated_count"] == 0

    # Backoff check: after attempt 2, cooldown is 300 * 2^1 = 600s; at +400s still skipped.
    r_bo = nudge_stalled_children(
        shifts_dir=str(shifts_dir),
        stall_seconds=600.0,
        cooldown_seconds=300.0,
        escalate_after_retries=2,
        backoff_multiplier=2.0,
        receipt_path=str(receipt),
        now_utc=now + timedelta(seconds=360 + 400),
        brain_roots=[brain_root],
        base_ref="main",
        org_bus_mod=bus,
    )
    assert r_bo["nudged_count"] == 0
    assert r_bo["skipped"][0]["reason"] == "cooldown_active"
    assert r_bo["skipped"][0]["effective_cooldown_seconds"] == 600.0

    # Attempt 3 (after backoff=600s): escalates to PARENT_CID!
    r3 = nudge_stalled_children(
        shifts_dir=str(shifts_dir),
        stall_seconds=600.0,
        cooldown_seconds=300.0,
        escalate_after_retries=2,
        backoff_multiplier=2.0,
        receipt_path=str(receipt),
        now_utc=now + timedelta(seconds=360 + 650),
        brain_roots=[brain_root],
        base_ref="main",
        org_bus_mod=bus,
    )
    assert r3["escalated_count"] == 1
    assert r3["escalated"][0]["escalated_to"] == PARENT_CID
    parent_msgs = [msg for cid, msg in bus.sent if cid == PARENT_CID]
    assert len(parent_msgs) == 1
    assert "[STALL_RESCUE][ESCALATION]" in parent_msgs[0]


def test_auto_nudge_skips_card_with_done_json(tmp_path: Path) -> None:
    wt = tmp_path / "wt_done"
    wt.mkdir()
    (wt / "DONE.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
    shifts_dir = tmp_path / "shifts"
    _write_card(
        shifts_dir / "active" / "done_card.json",
        {
            "conversation_id": CHILD_CID,
            "slot": "done-slot",
            "status": "active",
            "worktree_path": str(wt),
            "last_heartbeat_utc": "2020-01-01T00:00:00+00:00",
        },
    )
    stalled = detect_stalled_children(
        shifts_dir=str(shifts_dir),
        stall_seconds=60.0,
        now_utc=datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc),
    )
    assert stalled == []


def test_auto_nudge_reads_policy_from_repo_config(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    cfg_dir = repo / ".ops"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "fractalpus.json").write_text(
        json.dumps(
            {
                "supervisor": {
                    "stall_rescue": {
                        "stall_seconds": 120.0,
                        "cooldown_seconds": 45.0,
                        "escalate_after_retries": 3,
                        "backoff_multiplier": 2.5,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    res = nudge_stalled_children(
        repo_root=str(repo),
        shifts_dir=str(shifts_dir),
        receipt_path=str(tmp_path / "receipt.json"),
        org_bus_mod=_FakeOrgBus(),
    )
    assert res["stall_seconds"] == 120.0
    assert res["cooldown_seconds"] == 45.0
    assert res["escalate_after_retries"] == 3
    assert res["backoff_multiplier"] == 2.5


# ---------------------------------------------------------------------------
# 3. Post-Release Local-Parity Fail-Closed Gate (3-Surface Check)
# ---------------------------------------------------------------------------


def test_local_parity_gate_passes_when_all_three_surfaces_match(tmp_path: Path) -> None:
    repo = _make_release_repo(tmp_path / "repo", version="2.4.1")
    plugin_json = tmp_path / "plugin" / "plugin.json"
    plugin_json.parent.mkdir(parents=True)
    plugin_json.write_text(json.dumps({"name": "fractalpus", "version": "2.4.1"}), encoding="utf-8")

    bin_name = "fractalpus-native.exe" if sys.platform == "win32" else "fractalpus-native"
    native_bin = tmp_path / bin_name
    payload = b"fractalpus-native-binary-v2.4.1"
    native_bin.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    sums_file = tmp_path / "SHA256SUMS.txt"
    sums_file.write_text(f"{digest}  {bin_name}\n", encoding="utf-8")

    fake_py = _make_fake_python_script(tmp_path, "py_ok", "2.4.1")

    report = run_post_release_local_parity_gate(
        tag="v2.4.1",
        repo_root=repo,
        python_interpreters=[fake_py],
        plugin_json_path=plugin_json,
        native_binary_path=native_bin,
        sha256sums_path=sums_file,
    )
    assert report.ok is True, f"skews={report.skews}, failures={report.failures}"
    assert report.exit_code == 0
    assert report.skipped is False
    assert report.skews == []


def test_local_parity_gate_fails_closed_when_plugin_json_lags(tmp_path: Path) -> None:
    repo = _make_release_repo(tmp_path / "repo", version="2.4.1")
    plugin_json = tmp_path / "plugin" / "plugin.json"
    plugin_json.parent.mkdir(parents=True)
    plugin_json.write_text(json.dumps({"name": "fractalpus", "version": "2.4.0"}), encoding="utf-8")
    fake_py = _make_fake_python_script(tmp_path, "py_ok", "2.4.1")

    report = run_post_release_local_parity_gate(
        tag="v2.4.1",
        repo_root=repo,
        python_interpreters=[fake_py],
        plugin_json_path=plugin_json,
    )
    assert report.ok is False
    assert report.exit_code != 0
    assert any(
        s["surface"] == "plugin_json" and s["actual"] == "2.4.0" and s["expected"] == "2.4.1"
        for s in report.skews
    )


def test_local_parity_gate_fails_closed_when_python_interpreter_lags(tmp_path: Path) -> None:
    repo = _make_release_repo(tmp_path / "repo", version="2.4.1")
    plugin_json = tmp_path / "plugin" / "plugin.json"
    plugin_json.parent.mkdir(parents=True)
    plugin_json.write_text(json.dumps({"name": "fractalpus", "version": "2.4.1"}), encoding="utf-8")
    py_good = _make_fake_python_script(tmp_path, "py_good", "2.4.1")
    py_lag = _make_fake_python_script(tmp_path, "py_lag", "2.4.0")

    report = run_post_release_local_parity_gate(
        tag="v2.4.1",
        repo_root=repo,
        python_interpreters=[py_good, py_lag],
        plugin_json_path=plugin_json,
    )
    assert report.ok is False
    assert report.exit_code != 0
    assert any(
        s["surface"] == "python_interpreter" and s["actual"] == "2.4.0" and s["expected"] == "2.4.1"
        for s in report.skews
    )


def test_local_parity_gate_fails_closed_on_native_sha256_mismatch(tmp_path: Path) -> None:
    repo = _make_release_repo(tmp_path / "repo", version="2.4.1")
    plugin_json = tmp_path / "plugin" / "plugin.json"
    plugin_json.parent.mkdir(parents=True)
    plugin_json.write_text(json.dumps({"name": "fractalpus", "version": "2.4.1"}), encoding="utf-8")
    fake_py = _make_fake_python_script(tmp_path, "py_ok", "2.4.1")

    bin_name = "fractalpus-native.exe" if sys.platform == "win32" else "fractalpus-native"
    native_bin = tmp_path / bin_name
    native_bin.write_bytes(b"stale-native-binary")
    expected_sha = hashlib.sha256(b"released-native-binary").hexdigest()
    sums_file = tmp_path / "SHA256SUMS.txt"
    sums_file.write_text(f"{expected_sha}  {bin_name}\n", encoding="utf-8")

    report = run_post_release_local_parity_gate(
        tag="v2.4.1",
        repo_root=repo,
        python_interpreters=[fake_py],
        plugin_json_path=plugin_json,
        native_binary_path=native_bin,
        sha256sums_path=sums_file,
    )
    assert report.ok is False
    assert report.exit_code != 0
    assert any(
        s["surface"] == "native_binary_sha256"
        and s["reason"] == "sha256_mismatch"
        and s["expected"] == expected_sha
        for s in report.skews
    )


def test_local_parity_gate_ci_runner_safety_skips_unless_forced(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _make_release_repo(tmp_path / "repo", version="2.4.1")
    fake_home = tmp_path / "empty_ci_home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    monkeypatch.setenv("CI", "true")

    skipped_report = run_post_release_local_parity_gate(
        tag="v2.4.1",
        repo_root=repo,
        force=False,
    )
    assert skipped_report.ok is True
    assert skipped_report.skipped is True
    assert skipped_report.status == "skipped"
    assert skipped_report.exit_code == 0

    forced_report = run_post_release_local_parity_gate(
        tag="v2.4.1",
        repo_root=repo,
        force=True,
    )
    assert forced_report.ok is False
    assert forced_report.skipped is False
    assert forced_report.exit_code != 0
    assert any(
        s["surface"] == "plugin_json" and s["reason"] == "missing_file"
        for s in forced_report.skews
    )


def test_release_parity_cli_cell_wires_local_parity_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
) -> None:
    repo = _make_release_repo(tmp_path / "repo", version="2.4.1")
    fake_home = tmp_path / "ci_home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    monkeypatch.setenv("CI", "true")

    rc_skip = passthrough_dispatch(
        [
            "release-parity",
            "--local-parity",
            "--tag",
            "v2.4.1",
            "--repo-root",
            str(repo),
            "--json",
        ]
    )
    assert rc_skip == 0
    payload_skip = json.loads(capsys.readouterr().out)
    assert payload_skip["skipped"] is True
    assert payload_skip["ok"] is True

    rc_fail = passthrough_dispatch(
        [
            "release-parity",
            "--local-parity",
            "--force-local-parity",
            "--tag",
            "v2.4.1",
            "--repo-root",
            str(repo),
            "--json",
        ]
    )
    assert rc_fail != 0
    payload_fail = json.loads(capsys.readouterr().out)
    assert payload_fail["ok"] is False
    assert any(s["surface"] == "plugin_json" for s in payload_fail["skews"])
