"""Behavioral tests for preflight living-cache freshness and disjoint-glob guard."""

from __future__ import annotations

import os
import time
from pathlib import Path

from fractalpus.bus.launch_cells.preflight_freshness_guard import (
    check_launch_preflight,
)


def _write_cache(path: Path, age_s: float = 0.0, now: float | None = None) -> float:
    ref_now = time.time() if now is None else now
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"issue": 8755, "status": "open"}\n', encoding="utf-8")
    target_mtime = ref_now - age_s
    os.utime(path, (target_mtime, target_mtime))
    return ref_now


def test_fresh_cache_and_disjoint_lanes_ok(tmp_path: Path) -> None:
    cache_file = tmp_path / "issue_8755.json"
    now = _write_cache(cache_file, age_s=10.0)
    active = [
        {"lane_id": "lane-a", "status": "in-progress", "owned_globs": ["fractalpus/cli/foo.py"]},
        {"slot": "lane-b", "status": "running", "globs": ["tests/test_other.py"]},
    ]
    res = check_launch_preflight(
        8755,
        ["fractalpus/bus/launch_cells/preflight_freshness_guard.py"],
        active,
        cache_file,
        max_age_s=300.0,
        now=now,
    )
    assert res["ok"] is True
    assert res["fresh"] is True
    assert res["cache_reason"] == "fresh"
    assert res["cache_file"] == str(cache_file)
    assert res["cache_age_s"] == 10.0
    assert res["overlapping_lanes"] == []
    assert res["reasons"] == []


def test_stale_cache_fails(tmp_path: Path) -> None:
    cache_file = tmp_path / "issue_8755.json"
    now = _write_cache(cache_file, age_s=450.0)
    res = check_launch_preflight(
        8755,
        ["fractalpus/bus/a.py"],
        [],
        cache_file,
        max_age_s=300.0,
        now=now,
    )
    assert res["ok"] is False
    assert res["fresh"] is False
    assert res["cache_reason"] == "cache_stale"
    assert res["cache_age_s"] > 300.0
    assert any("stale" in r.lower() for r in res["reasons"])


def test_missing_cache_file_and_dir_entry(tmp_path: Path) -> None:
    missing_file = tmp_path / "does_not_exist.json"
    res_file = check_launch_preflight(8755, ["a.py"], [], missing_file)
    assert res_file["ok"] is False
    assert res_file["fresh"] is False
    assert res_file["cache_reason"] == "cache_missing"
    assert res_file["cache_age_s"] is None
    assert res_file["cache_file"] is None

    cache_dir = tmp_path / "github_living_cache"
    cache_dir.mkdir()
    _write_cache(cache_dir / "issue_9999.json", age_s=1.0)
    res_dir = check_launch_preflight(8755, ["a.py"], [], cache_dir)
    assert res_dir["ok"] is False
    assert res_dir["fresh"] is False
    assert res_dir["cache_reason"] == "cache_missing"


def test_cache_directory_exact_resolution(tmp_path: Path) -> None:
    cache_dir = tmp_path / "github_living_cache"
    exact = cache_dir / "issue_8755.json"
    _write_cache(cache_dir / "prefix_8755_extra.json", age_s=600.0)
    now = _write_cache(exact, age_s=5.0)
    res = check_launch_preflight(8755, [], [], cache_dir, max_age_s=300.0, now=now)
    assert res["ok"] is True
    assert res["fresh"] is True
    assert res["cache_file"] == str(exact)


def test_exact_file_overlap_reported(tmp_path: Path) -> None:
    cache_file = tmp_path / "8755.json"
    now = _write_cache(cache_file, age_s=1.0)
    target = "fractalpus/bus/launch_cells/preflight_freshness_guard.py"
    active = [{"lane_id": "eg3-other", "owned_globs": [target]}]
    res = check_launch_preflight(8755, [target], active, cache_file, now=now)
    assert res["ok"] is False
    assert res["fresh"] is True
    assert len(res["overlapping_lanes"]) == 1
    entry = res["overlapping_lanes"][0]
    assert entry["lane_id"] == "eg3-other"
    assert target in entry["conflicting_globs"]


def test_wildcard_and_recursive_glob_overlap(tmp_path: Path) -> None:
    cache_file = tmp_path / "8755.json"
    now = _write_cache(cache_file, age_s=1.0)
    active = [
        {"lane_id": "bus-tree", "owned_globs": ["fractalpus/bus/**"]},
        {"lane_id": "tests-wild", "owned_globs": ["tests/test_*.py"]},
    ]
    res = check_launch_preflight(
        8755,
        [
            "fractalpus/bus/launch_cells/foo.py",
            "tests/test_eg3_bus_launch_preflight_freshness.py",
        ],
        active,
        cache_file,
        now=now,
    )
    assert res["ok"] is False
    lane_ids = {item["lane_id"] for item in res["overlapping_lanes"]}
    assert lane_ids == {"bus-tree", "tests-wild"}


def test_windows_backslash_normalization(tmp_path: Path) -> None:
    cache_file = tmp_path / "8755.json"
    now = _write_cache(cache_file, age_s=1.0)
    active = [{"lane_id": "win-lane", "owned_globs": ["fractalpus/bus/a.py"]}]
    res = check_launch_preflight(
        8755,
        ["./fractalpus\\bus\\a.py"],
        active,
        cache_file,
        now=now,
    )
    assert res["ok"] is False
    assert res["overlapping_lanes"][0]["lane_id"] == "win-lane"
    assert "fractalpus/bus/a.py" in res["overlapping_lanes"][0]["conflicting_globs"]


def test_inactive_statuses_skipped(tmp_path: Path) -> None:
    cache_file = tmp_path / "8755.json"
    now = _write_cache(cache_file, age_s=1.0)
    shared = "fractalpus/bus/a.py"
    active = [
        {"lane_id": f"lane-{s}", "status": s, "owned_globs": [shared]}
        for s in ("archived", "done", "completed", "closed", "retired")
    ]
    res = check_launch_preflight(8755, [shared], active, cache_file, now=now)
    assert res["ok"] is True
    assert res["overlapping_lanes"] == []


def test_multiple_overlapping_lanes_all_reported(tmp_path: Path) -> None:
    cache_file = tmp_path / "8755.json"
    now = _write_cache(cache_file, age_s=1.0)
    shared = "fractalpus/bus/a.py"
    active = [
        {"lane_id": "lane-1", "owned_globs": [shared]},
        {"lane_id": "lane-2", "owned_globs": ["fractalpus/bus/**"]},
        {"lane_id": "lane-3", "owned_globs": ["fractalpus/other.py"]},
    ]
    res = check_launch_preflight(8755, [shared], active, cache_file, now=now)
    assert res["ok"] is False
    assert [item["lane_id"] for item in res["overlapping_lanes"]] == ["lane-1", "lane-2"]


def test_stale_cache_and_overlap_report_both_reasons(tmp_path: Path) -> None:
    cache_file = tmp_path / "8755.json"
    now = _write_cache(cache_file, age_s=900.0)
    active = [{"lane_id": "lane-x", "owned_globs": ["fractalpus/bus/a.py"]}]
    res = check_launch_preflight(
        8755,
        ["fractalpus/bus/a.py"],
        active,
        cache_file,
        max_age_s=300.0,
        now=now,
    )
    assert res["ok"] is False
    assert res["fresh"] is False
    assert len(res["overlapping_lanes"]) == 1
    assert any("stale" in r.lower() for r in res["reasons"])
    assert any("lane-x" in r for r in res["reasons"])


def test_batch_preflight_invokes_check_launch_preflight() -> None:
    """Invoke live batch_preflight entrypoint and assert preflight_freshness is recorded."""
    from datetime import UTC, datetime

    import fractalpus.bus.launch as bus_launch  # noqa: F401
    import scripts.org_bus as ob
    from fractalpus.bus.launch_cells.batch_preflight import (
        validate_manifest_snapshot_candidates,
    )

    manifest: dict[str, object] = {}
    pruned = [
        {
            "slot": "eg3-8755-live",
            "issue": "8755",
            "level": "L3",
            "role": "builder",
            "owned_globs": ["fractalpus/bus/launch_cells/preflight_freshness_guard.py"],
        }
    ]
    active: list[dict[str, object]] = []
    ok = validate_manifest_snapshot_candidates(
        ob=ob,
        snap_manifest=manifest,
        snap_pruned=pruned,
        snap_active_existing=active,
        snap_target_indices=[0],
        snap_now=datetime.now(UTC),
        cli_parent_cid="parent-test",
        allow_overlap=False,
        strict_topology=False,
    )
    assert ok is True
    freshness = manifest.get("preflight_freshness")
    assert isinstance(freshness, dict)
    assert "eg3-8755-live" in freshness
    entry = freshness["eg3-8755-live"]
    assert entry["issue_num"] == "8755"
    assert isinstance(entry["overlapping_lanes"], list)
