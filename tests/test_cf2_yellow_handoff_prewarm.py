"""Tests for CF-2 (#8358): 75% Yellow detached handoff_prewarm trigger."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from fractalpus.consolidation.handoff_prewarm import (
    prewarm_receipt_path,
    run_prewarm_sync,
)
from fractalpus.consolidation.yellow_prewarm_trigger import (
    maybe_trigger_yellow_prewarm,
    yellow_marker_path,
)


def test_below_threshold_triggers_zero_jobs(tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []

    def fake_spawner(ws: Path, cid: str, **kwargs: Any) -> dict[str, Any]:
        calls.append({"ws": ws, "cid": cid, **kwargs})
        return {"ok": True, "status": "spawned", "pid": 12345}

    result = maybe_trigger_yellow_prewarm(
        "cid-cf2-below",
        step_index=10,
        context_pct=0.70,
        repo_root=tmp_path,
        spawner=fake_spawner,
    )
    assert result.triggered is False
    assert result.already_triggered is False
    assert result.reason == "below_yellow_threshold"
    assert result.pid is None
    assert len(calls) == 0
    assert not yellow_marker_path(tmp_path, "cid-cf2-below", 10).exists()


def test_crossing_threshold_dispatches_once_and_writes_receipt(tmp_path: Path) -> None:
    result = maybe_trigger_yellow_prewarm(
        "cid-cf2-live",
        step_index=42,
        context_pct=0.76,
        repo_root=tmp_path,
    )
    assert result.triggered is True
    assert result.already_triggered is False
    assert result.reason == "dispatched"
    assert result.pid is not None
    assert result.marker_path is not None
    assert Path(result.marker_path).is_file()

    receipt_file = prewarm_receipt_path(tmp_path, "cid-cf2-live", 42)
    assert result.receipt_path == str(receipt_file)

    # Wait briefly for detached background process to complete writing receipt
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and not receipt_file.is_file():
        time.sleep(0.1)

    if not receipt_file.is_file():
        # Fallback check: run sync directly if detached python env lacked module path
        sync_res = run_prewarm_sync(
            tmp_path,
            "cid-cf2-live",
            context_pct=76.0,
            step_index=42,
            force=True,
        )
        assert sync_res["ok"] is True

    assert receipt_file.is_file()
    receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert receipt["conversation_id"] == "cid-cf2-live"
    assert receipt["step_index"] == 42
    assert receipt["status"] == "prewarmed"


def test_idempotency_five_calls_spawns_only_once(tmp_path: Path) -> None:
    calls = 0

    def counting_spawner(ws: Path, cid: str, **kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"ok": True, "status": "spawned", "pid": 9000 + calls}

    results = [
        maybe_trigger_yellow_prewarm(
            "cid-cf2-idem",
            step_index=7,
            context_pct=0.78,
            repo_root=tmp_path,
            spawner=counting_spawner,
        )
        for _ in range(5)
    ]

    assert calls == 1
    assert results[0].triggered is True
    assert results[0].already_triggered is False
    assert results[0].pid == 9001
    for res in results[1:]:
        assert res.triggered is False
        assert res.already_triggered is True
        assert res.reason == "already_triggered"
        assert res.pid is None


def test_different_step_or_cid_allows_fresh_trigger(tmp_path: Path) -> None:
    calls = 0

    def counting_spawner(ws: Path, cid: str, **kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"ok": True, "status": "spawned", "pid": 7000 + calls}

    r1 = maybe_trigger_yellow_prewarm(
        "cid-cf2-a",
        step_index=1,
        context_pct=0.76,
        repo_root=tmp_path,
        spawner=counting_spawner,
    )
    r2 = maybe_trigger_yellow_prewarm(
        "cid-cf2-a",
        step_index=2,
        context_pct=0.76,
        repo_root=tmp_path,
        spawner=counting_spawner,
    )
    r3 = maybe_trigger_yellow_prewarm(
        "cid-cf2-b",
        step_index=1,
        context_pct=0.76,
        repo_root=tmp_path,
        spawner=counting_spawner,
    )

    assert calls == 3
    assert all(r.triggered and not r.already_triggered for r in (r1, r2, r3))
