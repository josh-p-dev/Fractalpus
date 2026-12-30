"""Behavioral regression tests for #3821 autopilot timeout & shifts-scan fixes."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from fractalpus.autopilot.daemon_supervisor import (
    ASYNC_BACKGROUND_SUBSYSTEMS,
    AutopilotDaemonSupervisor,
)
from fractalpus.autopilot.heartbeat_supervisor import (
    DynamicResourceGovernor,
    HeartbeatSupervisorDaemon,
)


def _healthy_governor(repo_dir: Path) -> DynamicResourceGovernor:
    return DynamicResourceGovernor(
        repo_root=repo_dir,
        ram_probe=lambda: 32.0,
        cpu_probe=lambda: 10.0,
        worktree_probe=lambda: 1,
        clock=lambda: 1000.0,
    )


def test_heartbeat_skips_archive_and_caches_unchanged_shift_json(
    tmp_path: Path, monkeypatch: Any
) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    archive_dir = shifts_dir / "archive"
    archive_dir.mkdir()

    # Non-JSON noise files must be ignored without reading them.
    (shifts_dir / "noise.lock").write_text("", encoding="utf-8")
    (shifts_dir / "noise.tmp").write_text("", encoding="utf-8")

    # Archived card must never be scanned.
    (archive_dir / "archived_card.json").write_text(
        json.dumps({"cid": "archived-1", "status": "active", "level": "L2"}),
        encoding="utf-8",
    )

    active_card = shifts_dir / "active_1.json"
    active_card.write_text(
        json.dumps({"cid": "active-1", "status": "active", "level": "L2", "silence_age_sec": 10}),
        encoding="utf-8",
    )
    retired_card = shifts_dir / "retired_1.json"
    retired_card.write_text(
        json.dumps({"cid": "retired-1", "status": "retired", "level": "L2"}),
        encoding="utf-8",
    )

    reads: list[str] = []
    real_read_text = Path.read_text

    def _counting_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self.suffix == ".json" and shifts_dir in self.parents:
            reads.append(self.name)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _counting_read_text)

    daemon = HeartbeatSupervisorDaemon(
        repo_root=tmp_path,
        shifts_dir=shifts_dir,
        dry_run=True,
        use_jev=False,
        governor=_healthy_governor(tmp_path),
        clock=lambda: time.time(),
    )

    res1 = daemon.run_once()
    assert res1["ok"] is True
    assert "archived_card.json" not in reads
    assert sorted(reads) == ["active_1.json", "retired_1.json"]

    # Second sweep with unchanged mtime/size must perform ZERO JSON re-reads.
    reads.clear()
    res2 = daemon.run_once()
    assert res2["ok"] is True
    assert reads == []

    # Removing a file prunes it cleanly from cache.
    retired_card.unlink()
    all_cards, _active = daemon._load_cards_snapshot()
    assert "retired-1" not in all_cards
    assert "active-1" in all_cards

    # Modifying an active file (changing size/mtime) invalidates only that entry.
    reads.clear()
    active_card.write_text(
        json.dumps(
            {
                "cid": "active-1",
                "status": "active",
                "level": "L2",
                "silence_age_sec": 12,
                "note": "updated payload",
            }
        ),
        encoding="utf-8",
    )
    os.utime(active_card, (time.time() + 2, time.time() + 2))
    daemon.run_once()
    assert reads == ["active_1.json"]


def test_orphan_reaper_is_async_background_subsystem() -> None:
    assert "orphan_reaper" in ASYNC_BACKGROUND_SUBSYSTEMS
    assert "doctrine_capture" in ASYNC_BACKGROUND_SUBSYSTEMS


def test_live_in_process_thread_not_evicted_into_duplicate_pileup(tmp_path: Path) -> None:
    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        subsystems=("stigmergic_reaper",),
        governor=_healthy_governor(tmp_path),
        clock=lambda: 1000.0,
    )
    release_evt = threading.Event()
    started_evt = threading.Event()

    def _blocking_worker() -> None:
        started_evt.set()
        release_evt.wait(timeout=5.0)

    t = threading.Thread(target=_blocking_worker, daemon=True)
    t.start()
    assert started_evt.wait(timeout=2.0)

    cancel_evt = threading.Event()
    sup._in_flight["stigmergic_reaper"] = {
        "name": "stigmergic_reaper",
        "thread": t,
        "t0_mono": time.monotonic() - 120.0,
        "lease_ttl_s": 60.0,
        "lease_expires_mono": time.monotonic() - 60.0,
        "cancel_event": cancel_evt,
        "evicted": False,
    }

    try:
        evicted = sup.evict_expired_in_flight("stigmergic_reaper")
        # Expired in-process leases are evicted after signaling cancellation so
        # subsequent ticks recover instead of staying degraded permanently.
        assert evicted == ["stigmergic_reaper"]
        assert cancel_evt.is_set() is True
        assert "stigmergic_reaper" not in sup._in_flight
    finally:
        release_evt.set()
        t.join(timeout=2.0)
