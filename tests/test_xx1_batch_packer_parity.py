"""Parity and behavioral tests for XX-1 (#7508) train_queue_s0/src/batch_packer.blood."""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
TRAIN_QUEUE_ROOT = REPO_ROOT / "fractalpus-native" / "train_queue_s0"
BATCH_PACKER_BLOOD = TRAIN_QUEUE_ROOT / "src" / "batch_packer.blood"
MAIN_BLOOD = TRAIN_QUEUE_ROOT / "src" / "main.blood"
TESTS_BLOOD = TRAIN_QUEUE_ROOT / "tests" / "train_queue_s0_tests.blood"


def _norm_path(p: str) -> str:
    return p.replace("\\", "/")


def _patterns_overlap(a: str, b: str) -> bool:
    na = _norm_path(a)
    nb = _norm_path(b)
    if na == nb:
        return True
    return fnmatch.fnmatchcase(na, nb) or fnmatch.fnmatchcase(nb, na)


def _reference_pack_train_batches(
    lanes: list[dict[str, Any]],
    prs: list[dict[str, Any]],
) -> dict[str, Any]:
    """Reference Python model mirroring train_queue_s0/src/batch_packer.blood."""
    n = len(prs)
    if n == 0:
        return {
            "ok": True,
            "backend": "blood_s0",
            "batches": [],
            "unscheduled": [],
            "total_prs": 0,
            "scheduled_prs": 0,
            "error": "",
            "error_code": "",
        }
    if not lanes:
        return {
            "ok": False,
            "backend": "blood_s0",
            "batches": [],
            "unscheduled": [],
            "total_prs": n,
            "scheduled_prs": 0,
            "error": "no train lanes provided",
            "error_code": "NO_LANES",
        }

    ordered = sorted(
        range(n),
        key=lambda i: (-prs[i]["priority"], prs[i]["created_at"], prs[i]["pr_number"]),
    )
    pr_to_idx = {prs[i]["pr_number"]: i for i in range(n)}
    scheduled_in_batch = [-1] * n
    batches: list[dict[str, Any]] = []
    batch_index = 0

    while True:
        batch_files: list[str] = []
        lane_prs: list[list[int]] = [[] for _ in lanes]
        newly_scheduled: list[int] = []

        for idx in ordered:
            if scheduled_in_batch[idx] >= 0:
                continue
            pr = prs[idx]
            deps_ok = True
            for dep in pr.get("depends_on", []):
                dep_idx = pr_to_idx.get(dep)
                if dep_idx is not None:
                    b = scheduled_in_batch[dep_idx]
                    if b < 0 or b >= batch_index:
                        deps_ok = False
                        break
            if not deps_ok:
                continue
            if any(_patterns_overlap(f, bf) for f in pr["files"] for bf in batch_files):
                continue

            affinity = pr.get("lane_affinity", "")
            best_lane = -1
            best_count = 0
            for li, lane in enumerate(lanes):
                if affinity and lane["lane_id"] != affinity:
                    continue
                cap = lane.get("capacity", 0)
                if cap > 0 and len(lane_prs[li]) >= cap:
                    continue
                if best_lane < 0 or len(lane_prs[li]) < best_count:
                    best_lane = li
                    best_count = len(lane_prs[li])

            if best_lane < 0:
                continue
            lane_prs[best_lane].append(pr["pr_number"])
            batch_files.extend(pr["files"])
            newly_scheduled.append(idx)

        if not newly_scheduled:
            break

        for idx in newly_scheduled:
            scheduled_in_batch[idx] = batch_index

        assignments = [
            {"lane_id": lanes[li]["lane_id"], "pr_numbers": lane_prs[li]}
            for li in range(len(lanes))
            if lane_prs[li]
        ]
        batches.append({"batch_index": batch_index, "assignments": assignments})
        batch_index += 1

    unscheduled = [prs[idx]["pr_number"] for idx in ordered if scheduled_in_batch[idx] < 0]
    return {
        "ok": True,
        "backend": "blood_s0",
        "batches": batches,
        "unscheduled": unscheduled,
        "total_prs": n,
        "scheduled_prs": n - len(unscheduled),
        "error": "",
        "error_code": "",
    }


def test_blood_module_wired_and_clean() -> None:
    assert BATCH_PACKER_BLOOD.is_file()
    packer_src = BATCH_PACKER_BLOOD.read_text(encoding="utf-8")
    main_src = MAIN_BLOOD.read_text(encoding="utf-8")
    tests_src = TESTS_BLOOD.read_text(encoding="utf-8")

    assert "namespace train_queue_s0" in packer_src
    assert "pub fn pack_train_batches(" in packer_src
    assert "pub mod " not in packer_src
    assert "#[test]" not in tests_src
    assert "@test" not in tests_src

    # Verify CLI wiring for both batch_pack and pack subcommands
    assert 'cmd == "batch_pack" || cmd == "pack"' in main_src
    assert "pack_train_batches(" in main_src

    # Zero invented caps
    forbidden = re.compile(r"\b(HARD_CAP_|MAX_BATCH|MAX_WORKERS|MAX_TABS)\b")
    assert not forbidden.search(packer_src)

    # Blood unit test functions follow pub fn test_*() -> u8 convention
    assert "pub fn test_batch_packer_empty_and_no_lanes() -> u8" in tests_src
    assert "pub fn test_batch_packer_disjoint_balanced_across_four_lanes() -> u8" in tests_src
    assert "pub fn test_batch_packer_deps_affinity_and_conflicts() -> u8" in tests_src
    assert "pub fn test_batch_packer_cycle_reported_unscheduled() -> u8" in tests_src


def test_reference_packer_four_trains_disjoint_single_batch() -> None:
    lanes = [
        {"lane_id": "blood-1", "kind": "blood_native", "capacity": 0},
        {"lane_id": "blood-2", "kind": "blood_native", "capacity": 0},
        {"lane_id": "py-1", "kind": "python", "capacity": 0},
        {"lane_id": "py-2", "kind": "python", "capacity": 0},
    ]
    prs = [
        {"pr_number": 10, "priority": 5, "created_at": "2026-01-01T00:00:00Z", "files": ["a.blood"]},
        {"pr_number": 11, "priority": 5, "created_at": "2026-01-01T00:00:00Z", "files": ["b.blood"]},
        {"pr_number": 12, "priority": 5, "created_at": "2026-01-01T00:00:00Z", "files": ["c.py"]},
        {"pr_number": 13, "priority": 5, "created_at": "2026-01-01T00:00:00Z", "files": ["d.py"]},
    ]
    res = _reference_pack_train_batches(lanes, prs)
    assert res["ok"] is True
    assert len(res["batches"]) == 1
    assert res["scheduled_prs"] == 4
    assert res["unscheduled"] == []
    assert [a["lane_id"] for a in res["batches"][0]["assignments"]] == [
        "blood-1",
        "blood-2",
        "py-1",
        "py-2",
    ]


def test_reference_packer_respects_deps_affinity_and_conflicts() -> None:
    lanes = [
        {"lane_id": "blood-1", "kind": "blood_native", "capacity": 1},
        {"lane_id": "py-1", "kind": "python", "capacity": 1},
    ]
    prs = [
        {
            "pr_number": 1,
            "priority": 10,
            "created_at": "2026-01-01T00:00:00Z",
            "files": ["src/core.blood"],
            "lane_affinity": "blood-1",
        },
        {
            "pr_number": 2,
            "priority": 9,
            "created_at": "2026-01-01T00:00:00Z",
            "files": ["src/core.blood"],
            "lane_affinity": "py-1",
        },
        {
            "pr_number": 3,
            "priority": 8,
            "created_at": "2026-01-01T00:00:00Z",
            "files": ["src/other.blood"],
            "depends_on": [1],
            "lane_affinity": "blood-1",
        },
    ]
    res = _reference_pack_train_batches(lanes, prs)
    assert res["ok"] is True
    assert res["scheduled_prs"] == 3
    assert res["unscheduled"] == []
    assert len(res["batches"]) >= 2
    assert res["batches"][0]["assignments"] == [{"lane_id": "blood-1", "pr_numbers": [1]}]


def test_reference_packer_reports_cycles_and_no_lanes() -> None:
    no_lanes = _reference_pack_train_batches(
        [],
        [{"pr_number": 1, "priority": 1, "created_at": "2026-01-01T00:00:00Z", "files": ["a.py"]}],
    )
    assert no_lanes["ok"] is False
    assert no_lanes["error_code"] == "NO_LANES"

    cycled = _reference_pack_train_batches(
        [{"lane_id": "l1", "kind": "python", "capacity": 0}],
        [
            {"pr_number": 100, "priority": 1, "created_at": "2026-01-01T00:00:00Z", "files": ["x.py"], "depends_on": [101]},
            {"pr_number": 101, "priority": 1, "created_at": "2026-01-01T00:00:00Z", "files": ["y.py"], "depends_on": [100]},
        ],
    )
    assert cycled["ok"] is True
    assert cycled["scheduled_prs"] == 0
    assert cycled["unscheduled"] == [100, 101]
