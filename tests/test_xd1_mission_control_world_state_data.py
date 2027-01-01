"""Tests for mission control world-state data collectors and multi-repo aggregation."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.mission_control.data import (
    collect_hdesk_seat_health,
    collect_hub_runtime_status,
    collect_read_share_metrics,
    collect_world_state_summary,
)
from fractalpus.mission_control.multi_repo_cockpit import (
    collect_multi_repo_cockpit,
    render_multi_repo_cockpit_json,
)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_read_share_metrics_empty_state_no_fabrication(tmp_path: Path) -> None:
    (tmp_path / ".ops").mkdir(parents=True)
    result = collect_read_share_metrics(tmp_path)

    assert result["observed"] is False
    assert result["status"] == "unavailable"
    assert result["hits"] == 0
    assert result["misses"] == 0
    assert result["total_requests"] == 0
    assert result["hit_rate_ratio"] is None
    assert result["hit_rate_pct"] is None
    assert result["source"] == ""


def test_read_share_metrics_valid_hits_and_misses(tmp_path: Path) -> None:
    _write_json(
        tmp_path / ".ops" / "read_share_metrics.json",
        {"hits": 3, "misses": 1},
    )
    result = collect_read_share_metrics(tmp_path)

    assert result["observed"] is True
    assert result["status"] == "active"
    assert result["hits"] == 3
    assert result["misses"] == 1
    assert result["total_requests"] == 4
    assert result["hit_rate_ratio"] == 0.75
    assert result["hit_rate_pct"] == 75.0
    assert result["source"] != ""


def test_read_share_metrics_cache_aliases(tmp_path: Path) -> None:
    _write_json(
        tmp_path / ".ops" / "metrics" / "read_share.json",
        {"cache_hits": 7, "cache_misses": 3, "total": 10},
    )
    result = collect_read_share_metrics(tmp_path)

    assert result["observed"] is True
    assert result["status"] == "active"
    assert result["hits"] == 7
    assert result["misses"] == 3
    assert result["total_requests"] == 10
    assert result["hit_rate_ratio"] == 0.7
    assert result["hit_rate_pct"] == 70.0


def test_hdesk_seat_health_empty_state(tmp_path: Path) -> None:
    (tmp_path / ".ops").mkdir(parents=True)
    result = collect_hdesk_seat_health(tmp_path)

    assert result["observed"] is False
    assert result["status"] == "empty"
    assert result["counts"] == {
        "total": 0,
        "active": 0,
        "available": 0,
        "degraded": 0,
        "offline": 0,
        "unknown": 0,
    }
    assert result["seats"] == []
    assert result["sources"] == []


def test_hdesk_seat_health_from_seats_and_leases(tmp_path: Path) -> None:
    _write_json(
        tmp_path / ".ops" / "hdesk" / "seats.json",
        [
            {
                "seat_id": "seat-active",
                "seat_name": "Alpha",
                "health_status": "active",
                "owner": "worker-a",
                "last_heartbeat_utc": "2026-01-01T00:00:00Z",
            },
            {
                "seat_id": "seat-available",
                "seat_name": "Beta",
                "health_status": "available",
                "owner": "",
                "last_heartbeat_utc": "2026-01-01T00:00:00Z",
            },
            {
                "seat_id": "seat-degraded",
                "seat_name": "Gamma",
                "health_status": "degraded",
                "owner": "worker-g",
                "last_heartbeat_utc": "2026-01-01T00:00:00Z",
            },
            {
                "seat_id": "seat-offline",
                "seat_name": "Delta",
                "health_status": "offline",
                "owner": "",
                "last_heartbeat_utc": "2026-01-01T00:00:00Z",
            },
        ],
    )
    _write_json(
        tmp_path / ".ops" / "ghost_hands" / "leases" / "lease-1.json",
        {
            "seat_id": "lease-1",
            "seat_name": "Lease One",
            "health_status": "active",
            "owner": "worker-l",
            "last_heartbeat_utc": "2026-01-01T00:05:00Z",
        },
    )

    result = collect_hdesk_seat_health(tmp_path)

    assert result["observed"] is True
    assert result["status"] in {"active", "degraded"}
    assert result["counts"]["total"] >= 4
    assert result["counts"]["active"] >= 1
    assert result["counts"]["available"] == 1
    assert result["counts"]["degraded"] == 1
    assert result["counts"]["offline"] == 1
    assert len(result["seats"]) == result["counts"]["total"]
    for seat in result["seats"]:
        assert {
            "seat_id",
            "seat_name",
            "health_status",
            "owner",
            "last_heartbeat_utc",
            "source",
        }.issubset(seat.keys())


def test_hub_runtime_status_missing_state(tmp_path: Path) -> None:
    (tmp_path / ".ops").mkdir(parents=True)
    result = collect_hub_runtime_status(tmp_path)

    assert result["observed"] is False
    assert result["preferred_runtime"] == "none"
    assert result["native"]["runtime"] == "native"
    assert result["native"]["observed"] is False
    assert result["native"]["state"] == "not_running"
    assert result["python"]["runtime"] == "python"
    assert result["python"]["observed"] is False
    assert result["python"]["state"] == "not_running"


def test_hub_runtime_status_side_by_side_native_and_python(tmp_path: Path) -> None:
    _write_json(
        tmp_path / ".ops" / "native_hub.json",
        {
            "pid": 4242,
            "state": "running",
            "rss_bytes": 10485760,
        },
    )
    _write_json(
        tmp_path / ".ops" / "autopilot_hub.json",
        {
            "pid": 5353,
            "state": "running",
            "rss_bytes": 52428800,
        },
    )

    result = collect_hub_runtime_status(tmp_path)

    assert result["observed"] is True
    assert result["preferred_runtime"] == "native"
    assert result["native"]["observed"] is True
    assert result["native"]["pid"] == 4242
    assert result["native"]["state"] == "running"
    assert result["native"]["rss_bytes"] == 10485760
    assert result["native"]["rss_mb"] == 10.0
    assert result["python"]["observed"] is True
    assert result["python"]["pid"] == 5353
    assert result["python"]["state"] == "running"
    assert result["python"]["rss_bytes"] == 52428800
    assert result["python"]["rss_mb"] == 50.0


def test_world_state_summary_aggregates_and_is_json_serializable(tmp_path: Path) -> None:
    _write_json(
        tmp_path / ".ops" / "read_share_metrics.json",
        {"hits": 9, "misses": 1},
    )
    _write_json(
        tmp_path / ".ops" / "hdesk" / "seats.json",
        [{"seat_id": "s1", "seat_name": "One", "health_status": "active", "owner": "u1"}],
    )
    _write_json(
        tmp_path / ".ops" / "native_hub.json",
        {"pid": 1111, "state": "running", "rss_bytes": 2097152},
    )

    summary = collect_world_state_summary(tmp_path)
    encoded = json.dumps(summary)
    decoded = json.loads(encoded)

    assert decoded["observed"] is True
    assert decoded["read_share"]["hits"] == 9
    assert decoded["read_share"]["misses"] == 1
    assert decoded["hdesk_seats"]["counts"]["active"] == 1
    assert decoded["hub_runtime"]["native"]["pid"] == 1111


def test_multi_repo_cockpit_aggregates_world_state_deterministically(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo-a"
    repo_b = tmp_path / "repo-b"
    repo_empty = tmp_path / "repo-empty"

    _write_json(repo_a / ".ops" / "read_share_metrics.json", {"hits": 4, "misses": 2})
    _write_json(
        repo_a / ".ops" / "hdesk" / "seats.json",
        [{"seat_id": "a1", "seat_name": "A1", "health_status": "active", "owner": "w1"}],
    )
    _write_json(
        repo_a / ".ops" / "native_hub.json",
        {"pid": 2001, "state": "running", "rss_bytes": 1048576},
    )

    _write_json(repo_b / ".ops" / "read_share_metrics.json", {"hits": 6, "misses": 8})
    _write_json(
        repo_b / ".ops" / "hdesk" / "seats.json",
        [{"seat_id": "b1", "seat_name": "B1", "health_status": "degraded", "owner": "w2"}],
    )
    _write_json(
        repo_b / ".ops" / "autopilot_hub.json",
        {"pid": 3001, "state": "running", "rss_bytes": 4194304},
    )

    repo_empty.mkdir(parents=True)

    snapshot_1 = collect_multi_repo_cockpit([repo_a, repo_b, repo_empty])
    snapshot_2 = collect_multi_repo_cockpit([repo_a, repo_b, repo_empty])
    snapshot_1["generated_utc"] = "2027-01-01T00:00:00Z"
    snapshot_2["generated_utc"] = "2027-01-01T00:00:00Z"

    rendered_1 = render_multi_repo_cockpit_json(snapshot_1)
    rendered_2 = render_multi_repo_cockpit_json(snapshot_2)
    assert rendered_1 == rendered_2

    fleet = snapshot_1["world_state_summary"]
    assert fleet["observed"] is True
    assert fleet["read_share"]["hits"] == 10
    assert fleet["read_share"]["misses"] == 10
    assert fleet["read_share"]["total_requests"] == 20
    assert fleet["read_share"]["hit_rate_ratio"] == 0.5
    assert fleet["read_share"]["hit_rate_pct"] == 50.0
    assert fleet["hdesk_seats"]["total"] == 2
    assert fleet["hdesk_seats"]["active"] == 1
    assert fleet["hdesk_seats"]["degraded"] == 1
    assert fleet["hub_runtime"]["native_running"] == 1
    assert fleet["hub_runtime"]["python_running"] == 1

    # Uninitialized repo has zero fabricated metrics.
    workspaces = snapshot_1["repos"]
    empty_ws = next(ws for ws in workspaces if "repo-empty" in str(ws))
    assert empty_ws["world_state"]["observed"] is False
    assert empty_ws["world_state"]["read_share"]["hits"] == 0
    assert empty_ws["world_state"]["hdesk_seats"]["counts"]["total"] == 0
    assert empty_ws["world_state"]["hub_runtime"]["preferred_runtime"] == "none"
