"""Regression tests for TR-3 (#6681, P0): CoS liveness check before yielded_to_cos & PCP alignment."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.autopilot.merge_train_v2 import (
    COS_IDLE_TAKEOVER_SECONDS,
    GREEN_PR_STALE_TAKEOVER_SECONDS,
    MergeTrainDaemonV2,
    evaluate_cos_liveness,
)


def _write_bus_directory(ops_dir: Path, entry: dict[str, Any]) -> None:
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "bus_directory.json").write_text(
        json.dumps({"entries": {"@cos": entry}}),
        encoding="utf-8",
    )


def _iso_offset(seconds_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat().replace("+00:00", "Z")


def test_live_recent_cos_allows_yield_with_zero_gh_calls(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    _write_bus_directory(
        ops_dir,
        {
            "role_key": "@cos",
            "role": "chief_of_staff",
            "conversation_id": "cid-live-cos",
            "slot": "l1_cos",
            "status": "active",
            "last_heartbeat_utc": _iso_offset(10),
        },
    )

    gh_calls: list[Any] = []

    def _forbidden(*args: Any, **kwargs: Any) -> Any:
        gh_calls.append((args, kwargs))
        raise AssertionError("gh/network must not run when yielding to live recent CoS")

    daemon = MergeTrainDaemonV2(repo_dir=tmp_path, dry_run=False, runner=_forbidden)
    daemon._poll_open_prs = _forbidden  # type: ignore[method-assign]

    cycle = daemon.run_once()
    assert cycle.status == "yielded_to_cos"
    assert cycle.yielded_to_cos is not None
    assert cycle.yielded_to_cos["conversation_id"] == "cid-live-cos"
    assert cycle.yielded_to_cos["liveness"]["reason"] == "cos_live_and_recent"
    assert gh_calls == []


def test_idle_cos_state_does_not_blindly_yield(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    _write_bus_directory(
        ops_dir,
        {
            "role_key": "@cos",
            "role": "chief_of_staff",
            "conversation_id": "cid-idle-cos",
            "slot": "l1_cos",
            "status": "idle",
            "last_heartbeat_utc": _iso_offset(5),
        },
    )

    polled = False

    def _poll() -> list[dict[str, Any]]:
        nonlocal polled
        polled = True
        return []

    daemon = MergeTrainDaemonV2(repo_dir=tmp_path, dry_run=True)
    daemon._poll_open_prs = _poll  # type: ignore[method-assign]

    cycle = daemon.run_once()
    assert polled is True
    assert cycle.status != "yielded_to_cos"
    assert any(e.get("type") == "cos_stale_takeover" and e.get("reason") == "cos_state_idle" for e in cycle.escalations)


def test_stale_cos_heartbeat_takes_over_instead_of_deadlocking(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    _write_bus_directory(
        ops_dir,
        {
            "role_key": "@cos",
            "role": "chief_of_staff",
            "conversation_id": "cid-stale-cos",
            "slot": "l1_cos",
            "status": "active",
            "last_heartbeat_utc": _iso_offset(COS_IDLE_TAKEOVER_SECONDS + 30),
        },
    )

    polled = False

    def _poll() -> list[dict[str, Any]]:
        nonlocal polled
        polled = True
        return []

    daemon = MergeTrainDaemonV2(repo_dir=tmp_path, dry_run=True)
    daemon._poll_open_prs = _poll  # type: ignore[method-assign]

    cycle = daemon.run_once()
    assert polled is True
    assert cycle.status != "yielded_to_cos"
    assert any(
        e.get("type") == "cos_stale_takeover" and e.get("reason") == "cos_heartbeat_stale"
        for e in cycle.escalations
    )


def test_green_pr_unmerged_over_180s_forces_takeover_even_with_fresh_cos(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "merge_train_green_pr_cache.json").write_text(
        json.dumps({"oldest_unmerged_green_pr_since": _iso_offset(GREEN_PR_STALE_TAKEOVER_SECONDS + 15)}),
        encoding="utf-8",
    )

    live, reason, details = evaluate_cos_liveness(
        tmp_path,
        {
            "conversation_id": "cid-fresh-cos",
            "role_key": "@cos",
            "status": "active",
            "last_heartbeat_utc": _iso_offset(5),
        },
    )
    assert live is False
    assert reason == "green_pr_unmerged_stale"
    assert details["oldest_green_pr_age_s"] > GREEN_PR_STALE_TAKEOVER_SECONDS


def test_pcp_safety_net_guidance_aligned_with_push_first_v2() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    l0_text = (repo_root / "pcp" / "levels" / "l0.md").read_text(encoding="utf-8")
    cos_text = (repo_root / "pcp" / "roles" / "chief_of_staff.md").read_text(encoding="utf-8")

    for doc in (l0_text, cos_text):
        assert "send_message(Recipient=parent_cid)" in doc
        assert "zero polling" in doc
        assert "heartbeat_supervisor" in doc
        assert "autopilot" in doc
        assert "liveness takeover" in doc
