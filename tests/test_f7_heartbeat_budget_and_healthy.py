"""Behavioral tests for F7-2: bounded O(active_cards) heartbeat sweep budget."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from fractalpus.autopilot.heartbeat_supervisor import HeartbeatSupervisorDaemon


def _write_card(path: Path, data: dict[str, Any], *, mtime: float | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def test_sweep_skips_retired_history_and_stays_within_budget(tmp_path: Path) -> None:
    """7+ active epics with 120+ retired/archived historical cards stay fast and skip history."""
    repo_root = tmp_path / "repo"
    shifts_dir = repo_root / ".ops" / "shifts"
    brain_dir = tmp_path / "brain"
    now = 1_700_000_000.0

    # Create 120 retired/archived historical cards referencing missing/deep manifests.
    for i in range(120):
        cid = f"retired-{i:04d}"
        _write_card(
            shifts_dir / f"{cid}.json",
            {
                "cid": cid,
                "level": "L2",
                "status": "retired" if i % 2 == 0 else "archived",
                "retired": True,
                "children": [
                    {
                        "cid": f"retired-child-{i:04d}",
                        "status": "completed",
                        "card_path": str(shifts_dir / f"nonexistent-child-{i:04d}.json"),
                    }
                ],
            },
            mtime=now - 7200.0,
        )

    # Create 8 active epic lanes (recent activity, healthy).
    for i in range(8):
        cid = f"active-epic-{i:02d}"
        _write_card(
            shifts_dir / f"{cid}.json",
            {
                "cid": cid,
                "level": "L1",
                "status": "running",
                "children": [],
            },
            mtime=now - 10.0,
        )

    daemon = HeartbeatSupervisorDaemon(
        repo_root=repo_root,
        shifts_dir=shifts_dir,
        brain_dir=brain_dir,
        state_path=tmp_path / "state.json",
        events_path=tmp_path / "events.jsonl",
        dry_run=True,
        use_jev=False,
        clock=lambda: now,
        subprocess_runner=lambda cmd: subprocess.CompletedProcess(cmd, 0, "", ""),
        active_process_checker=lambda _wt: False,
        live_state_checker=lambda _cid: "",
    )
    daemon._last_disk_hygiene_ts = now
    daemon._last_feedback_intake_ts = now

    extracted_cids: list[str] = []
    orig_extract = daemon._extract_manifest_children

    def _tracking_extract(card: dict[str, Any]) -> list[dict[str, Any]]:
        extracted_cids.append(str(card.get("cid") or ""))
        return orig_extract(card)

    daemon._extract_manifest_children = _tracking_extract  # type: ignore[method-assign]

    t0 = time.monotonic()
    result = daemon.run_once()
    elapsed = time.monotonic() - t0

    assert result["ok"] is True
    assert result["scanned_cards"] == 8
    assert result["budget_exceeded"] is False
    assert result["budget_skipped_cards"] == 0
    assert elapsed < 5.0
    # Retired historical cards must NOT be deep-scanned via manifest extraction.
    assert not any(c.startswith("retired-") for c in extracted_cids)


def test_stalled_active_card_is_still_detected_and_nudged(tmp_path: Path) -> None:
    """Bounding the sweep must preserve real stall detection and nudge emission."""
    repo_root = tmp_path / "repo"
    shifts_dir = repo_root / ".ops" / "shifts"
    brain_dir = tmp_path / "brain"
    now = 1_700_000_000.0

    # Add retired history alongside a genuinely stalled active card.
    for i in range(40):
        cid = f"old-{i:03d}"
        _write_card(
            shifts_dir / f"{cid}.json",
            {"cid": cid, "level": "L2", "status": "completed", "done": True},
            mtime=now - 5000.0,
        )

    stalled_cid = "stalled-l2-01"
    _write_card(
        shifts_dir / f"{stalled_cid}.json",
        {"cid": stalled_cid, "level": "L2", "status": "running"},
        mtime=now - 300.0,
    )

    daemon = HeartbeatSupervisorDaemon(
        repo_root=repo_root,
        shifts_dir=shifts_dir,
        brain_dir=brain_dir,
        state_path=tmp_path / "state.json",
        events_path=tmp_path / "events.jsonl",
        nudge_sec=120,
        rescue_sec=240,
        dry_run=True,
        use_jev=False,
        clock=lambda: now,
        subprocess_runner=lambda cmd: subprocess.CompletedProcess(cmd, 0, "", ""),
        active_process_checker=lambda _wt: False,
        live_state_checker=lambda _cid: "IDLE",
    )
    daemon._last_disk_hygiene_ts = now
    daemon._last_feedback_intake_ts = now

    result = daemon.run_once()
    assert result["ok"] is True
    assert result["scanned_cards"] == 1
    assert any(
        ev.get("action") == "nudge" and ev.get("cid") == stalled_cid
        for ev in result["actions"]
    )


def test_sweep_budget_stops_cleanly_when_exceeded(tmp_path: Path) -> None:
    """When sweep_budget_sec expires mid-tick, run_once exits cleanly and reports skipped cards."""
    repo_root = tmp_path / "repo"
    shifts_dir = repo_root / ".ops" / "shifts"
    brain_dir = tmp_path / "brain"
    now = 1_700_000_000.0

    for i in range(5):
        cid = f"active-{i:02d}"
        _write_card(
            shifts_dir / f"{cid}.json",
            {"cid": cid, "level": "L2", "status": "running"},
            mtime=now - 10.0,
        )

    daemon = HeartbeatSupervisorDaemon(
        repo_root=repo_root,
        shifts_dir=shifts_dir,
        brain_dir=brain_dir,
        state_path=tmp_path / "state.json",
        events_path=tmp_path / "events.jsonl",
        dry_run=True,
        use_jev=False,
        clock=lambda: now,
        subprocess_runner=lambda cmd: subprocess.CompletedProcess(cmd, 0, "", ""),
        active_process_checker=lambda _wt: False,
        live_state_checker=lambda _cid: "",
    )
    daemon._last_disk_hygiene_ts = now
    daemon._last_feedback_intake_ts = now
    # Force an immediate deadline expiry.
    daemon.sweep_budget_sec = 0.000001  # type: ignore[attr-defined]

    result = daemon.run_once()
    assert result["ok"] is True
    assert result["budget_exceeded"] is True
    assert result["budget_skipped_cards"] > 0
