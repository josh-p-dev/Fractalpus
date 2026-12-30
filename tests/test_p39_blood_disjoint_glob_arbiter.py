"""Live-entrypoint tests for P39-2 Blood S0 Disjoint Glob Arbiter & Wave Merge-Conflict Predictor."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.architect.wave_compiler import (
    compile_parallel_wave,
    predict_wave_merge_conflicts_s0,
)
from fractalpus.bus.shatter import (
    arbitrate_lanes_disjoint_s0,
    evaluate_autonomic_shatter_reflex,
    plan_collision_free_worktree_handoff,
    resolve_disjoint_glob_s0_binary,
    shatter_wave,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_temp_repo(root: Path, clusters: int = 4, per_cluster: int = 2) -> list[str]:
    """Create a small multi-module Python repository with disjoint packages."""
    rel_files: list[str] = []
    for c in range(clusters):
        pkg = root / f"pkg_{c:02d}"
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        for i in range(per_cluster):
            fname = f"mod_{i}.py"
            fpath = pkg / fname
            if i == 0:
                fpath.write_text(f"VALUE = {c}\n", encoding="utf-8")
            else:
                fpath.write_text(
                    f"from .mod_{i - 1} import VALUE as PREV\n"
                    f"VALUE = PREV + {i}\n",
                    encoding="utf-8",
                )
            rel_files.append(f"pkg_{c:02d}/{fname}")
    return rel_files


def _assert_arbiter_shape(result: dict[str, Any]) -> None:
    """Assert the standard arbiter response contract."""
    expected_keys = {
        "ok",
        "backend",
        "used_native",
        "elapsed_ms",
        "lane_count",
        "disjoint_verified",
        "overlap_count",
        "overlaps",
        "lock_conflicts",
        "predicted_merge_conflicts",
        "merge_conflict_count",
        "fallback_reason",
    }
    assert expected_keys.issubset(result.keys())
    assert result["ok"] is True
    assert isinstance(result["elapsed_ms"], (int, float))
    assert result["elapsed_ms"] >= 0.0
    assert result["overlap_count"] == len(result["overlaps"])
    assert result["merge_conflict_count"] == len(result["predicted_merge_conflicts"])


# ---------------------------------------------------------------------------
# 1. Pure-Python fallback path (prefer_native=False)
# ---------------------------------------------------------------------------


def test_python_fallback_disjoint_lanes() -> None:
    lanes = [
        {"slot": "lane-a", "files": ["pkg_a/one.py", "pkg_a/two.py"], "owned_globs": ["pkg_a/*.py"]},
        {"slot": "lane-b", "files": ["pkg_b/one.py"], "owned_globs": ["pkg_b/**/*.py"]},
        {"slot": "lane-c", "files": ["pkg_c/mod_1.py"], "owned_globs": ["pkg_c/mod_?.py"]},
    ]
    res = arbitrate_lanes_disjoint_s0(lanes, prefer_native=False)
    _assert_arbiter_shape(res)
    assert res["backend"] == "python_fallback"
    assert res["used_native"] is False
    assert res["lane_count"] == 3
    assert res["disjoint_verified"] is True
    assert res["overlap_count"] == 0
    assert res["lock_conflicts"] == []
    assert res["predicted_merge_conflicts"] == []
    assert res["merge_conflict_count"] == 0


def test_python_fallback_exact_file_overlap() -> None:
    lanes = [
        {"slot": "lane-a", "files": ["src/shared.py", "src/a.py"]},
        {"slot": "lane-b", "files": ["src/shared.py", "src/b.py"]},
    ]
    res = arbitrate_lanes_disjoint_s0(lanes, prefer_native=False)
    _assert_arbiter_shape(res)
    assert res["disjoint_verified"] is False
    assert res["overlap_count"] >= 1
    assert res["merge_conflict_count"] >= 1
    overlap_paths = {item["path"] for item in res["overlaps"]}
    assert "src/shared.py" in overlap_paths


def test_python_fallback_glob_wildcards_star_doublestar_question() -> None:
    # Single-star wildcard overlap
    res_star = arbitrate_lanes_disjoint_s0(
        [
            {"slot": "lane-a", "files": [], "owned_globs": ["src/*.py"]},
            {"slot": "lane-b", "files": ["src/app.py"], "owned_globs": []},
        ],
        prefer_native=False,
    )
    _assert_arbiter_shape(res_star)
    assert res_star["disjoint_verified"] is False
    assert res_star["overlap_count"] >= 1

    # Double-star recursive wildcard overlap
    res_dstar = arbitrate_lanes_disjoint_s0(
        [
            {"slot": "lane-a", "files": [], "owned_globs": ["src/**/*.py"]},
            {"slot": "lane-b", "files": ["src/deep/nested/worker.py"], "owned_globs": []},
        ],
        prefer_native=False,
    )
    _assert_arbiter_shape(res_dstar)
    assert res_dstar["disjoint_verified"] is False
    assert res_dstar["overlap_count"] >= 1

    # Question-mark single-char wildcard overlap
    res_qmark = arbitrate_lanes_disjoint_s0(
        [
            {"slot": "lane-a", "files": [], "owned_globs": ["src/mod_?.py"]},
            {"slot": "lane-b", "files": ["src/mod_7.py"], "owned_globs": []},
        ],
        prefer_native=False,
    )
    _assert_arbiter_shape(res_qmark)
    assert res_qmark["disjoint_verified"] is False
    assert res_qmark["overlap_count"] >= 1


def test_python_fallback_directory_prefix_overlap() -> None:
    lanes = [
        {"slot": "lane-a", "files": [], "owned_globs": ["fractalpus/bus/"]},
        {"slot": "lane-b", "files": ["fractalpus/bus/shatter.py"], "owned_globs": []},
    ]
    res = arbitrate_lanes_disjoint_s0(lanes, prefer_native=False)
    _assert_arbiter_shape(res)
    assert res["disjoint_verified"] is False
    assert res["overlap_count"] >= 1


def test_python_fallback_active_file_lock_contention() -> None:
    lanes = [
        {"slot": "lane-a", "files": ["src/locked.py"]},
        {"slot": "lane-b", "files": ["src/own_lock.py"]},
    ]
    active_locks = [
        {"path": "src/locked.py", "owner": "external-worker"},
        {"path": "src/own_lock.py", "owner": "lane-b"},
    ]
    res = arbitrate_lanes_disjoint_s0(lanes, active_locks=active_locks, prefer_native=False)
    _assert_arbiter_shape(res)
    assert res["disjoint_verified"] is False
    assert len(res["lock_conflicts"]) == 1
    conflict = res["lock_conflicts"][0]
    assert conflict["path"] == "src/locked.py"
    assert conflict["lock_owner"] == "external-worker"
    assert conflict["lane"] == "lane-a"


def test_python_fallback_duplicate_slots() -> None:
    lanes = [
        {"slot": "dup-slot", "files": ["src/a.py"]},
        {"slot": "dup-slot", "files": ["src/b.py"]},
    ]
    res = arbitrate_lanes_disjoint_s0(lanes, prefer_native=False)
    _assert_arbiter_shape(res)
    assert res["disjoint_verified"] is False
    assert res["overlap_count"] >= 1


def test_predict_wave_merge_conflicts_s0_clean_and_conflicting() -> None:
    clean = predict_wave_merge_conflicts_s0(
        [
            {"slot": "w1", "files": ["a/x.py"]},
            {"slot": "w2", "files": ["b/y.py"]},
        ],
        prefer_native=False,
    )
    _assert_arbiter_shape(clean)
    assert clean["disjoint_verified"] is True
    assert clean["merge_conflict_count"] == 0

    conflicting = predict_wave_merge_conflicts_s0(
        [
            {"slot": "w1", "files": ["a/shared.py"]},
            {"slot": "w2", "files": ["a/shared.py"]},
        ],
        prefer_native=False,
    )
    _assert_arbiter_shape(conflicting)
    assert conflicting["disjoint_verified"] is False
    assert conflicting["merge_conflict_count"] >= 1


def test_env_disable_forces_python_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_DISJOINT_GLOB_S0_DISABLE", "1")
    res = arbitrate_lanes_disjoint_s0(
        [{"slot": "lane-1", "files": ["a.py"]}, {"slot": "lane-2", "files": ["b.py"]}],
        repo_root=REPO_ROOT,
        prefer_native=True,
    )
    _assert_arbiter_shape(res)
    assert res["backend"] == "python_fallback"
    assert res["used_native"] is False


# ---------------------------------------------------------------------------
# 2. Compiled Blood S0 binary path & parity with pure-Python fallback
# ---------------------------------------------------------------------------


def test_native_blood_s0_binary_parity_with_python_fallback() -> None:
    binary = resolve_disjoint_glob_s0_binary(repo_root=REPO_ROOT)
    if binary is None:
        pytest.skip("disjoint_glob_s0 native binary not built in this workspace")

    scenarios: list[tuple[str, list[dict[str, Any]], list[dict[str, str]]]] = [
        (
            "disjoint",
            [
                {"slot": "l1", "files": ["pkg_1/a.py"], "owned_globs": ["pkg_1/*.py"]},
                {"slot": "l2", "files": ["pkg_2/b.py"], "owned_globs": ["pkg_2/**/*.py"]},
                {"slot": "l3", "files": ["pkg_3/c_1.py"], "owned_globs": ["pkg_3/c_?.py"]},
            ],
            [],
        ),
        (
            "exact_overlap",
            [
                {"slot": "l1", "files": ["shared/core.py"]},
                {"slot": "l2", "files": ["shared/core.py"]},
            ],
            [],
        ),
        (
            "glob_and_prefix_overlap",
            [
                {"slot": "l1", "files": [], "owned_globs": ["src/**/*.py"]},
                {"slot": "l2", "files": ["src/sub/mod.py"], "owned_globs": []},
            ],
            [],
        ),
        (
            "lock_contention",
            [
                {"slot": "l1", "files": ["ops/state.json"]},
                {"slot": "l2", "files": ["ops/other.json"]},
            ],
            [{"path": "ops/state.json", "owner": "other-agent"}],
        ),
        (
            "duplicate_slot",
            [
                {"slot": "same", "files": ["x/1.py"]},
                {"slot": "same", "files": ["y/2.py"]},
            ],
            [],
        ),
    ]

    for label, lanes, locks in scenarios:
        native_res = arbitrate_lanes_disjoint_s0(
            lanes,
            active_locks=locks,
            repo_root=REPO_ROOT,
            prefer_native=True,
        )
        py_res = arbitrate_lanes_disjoint_s0(
            lanes,
            active_locks=locks,
            repo_root=REPO_ROOT,
            prefer_native=False,
        )
        _assert_arbiter_shape(native_res)
        _assert_arbiter_shape(py_res)
        assert native_res["used_native"] is True, f"scenario={label} did not use native binary"
        assert native_res["backend"] == "blood_s0"
        assert native_res["lane_count"] == py_res["lane_count"], f"scenario={label}"
        assert native_res["disjoint_verified"] == py_res["disjoint_verified"], f"scenario={label}"
        assert (native_res["overlap_count"] > 0) == (py_res["overlap_count"] > 0), f"scenario={label}"
        assert len(native_res["lock_conflicts"]) == len(py_res["lock_conflicts"]), f"scenario={label}"
        assert (native_res["merge_conflict_count"] > 0) == (
            py_res["merge_conflict_count"] > 0
        ), f"scenario={label}"


# ---------------------------------------------------------------------------
# 3. Scale & performance proof: 200+ concurrent lane manifests
# ---------------------------------------------------------------------------


def test_scale_220_concurrent_disjoint_lanes_zero_caps() -> None:
    lane_count = 220
    lanes = [
        {
            "slot": f"lane-{i:03d}",
            "files": [f"services/svc_{i:03d}/handler.py", f"services/svc_{i:03d}/schema.py"],
            "owned_globs": [f"services/svc_{i:03d}/*.py"],
            "dependencies": [],
        }
        for i in range(lane_count)
    ]

    t0 = time.perf_counter()
    py_res = arbitrate_lanes_disjoint_s0(lanes, prefer_native=False)
    py_ms = (time.perf_counter() - t0) * 1000.0
    _assert_arbiter_shape(py_res)
    assert py_res["lane_count"] == lane_count
    assert py_res["disjoint_verified"] is True
    assert py_res["overlap_count"] == 0
    assert py_res["lock_conflicts"] == []
    assert py_res["merge_conflict_count"] == 0
    assert py_ms < 5000.0

    binary = resolve_disjoint_glob_s0_binary(repo_root=REPO_ROOT)
    if binary is not None:
        t1 = time.perf_counter()
        native_res = arbitrate_lanes_disjoint_s0(
            lanes,
            repo_root=REPO_ROOT,
            prefer_native=True,
        )
        native_ms = (time.perf_counter() - t1) * 1000.0
        _assert_arbiter_shape(native_res)
        assert native_res["used_native"] is True
        assert native_res["backend"] == "blood_s0"
        assert native_res["lane_count"] == lane_count
        assert native_res["disjoint_verified"] is True
        assert native_res["overlap_count"] == 0
        assert native_res["merge_conflict_count"] == 0
        assert native_ms < 5000.0


def test_scale_220_concurrent_lanes_with_injected_overlaps_and_locks() -> None:
    lane_count = 220
    lanes = [
        {
            "slot": f"lane-{i:03d}",
            "files": [f"modules/mod_{i:03d}/core.py"],
            "owned_globs": [],
        }
        for i in range(lane_count)
    ]
    # Inject exact overlap between lane-010 and lane-199
    lanes[199]["files"].append("modules/mod_010/core.py")
    # Inject wildcard overlap between lane-050 and lane-150
    lanes[50]["owned_globs"].append("modules/mod_150/*.py")
    active_locks = [{"path": "modules/mod_075/core.py", "owner": "lock-holder-ext"}]

    res = arbitrate_lanes_disjoint_s0(
        lanes,
        active_locks=active_locks,
        repo_root=REPO_ROOT,
        prefer_native=True,
    )
    _assert_arbiter_shape(res)
    assert res["lane_count"] == lane_count
    assert res["disjoint_verified"] is False
    assert res["overlap_count"] >= 2
    assert len(res["lock_conflicts"]) == 1
    assert res["lock_conflicts"][0]["lane"] == "lane-075"
    assert res["merge_conflict_count"] >= 2


# ---------------------------------------------------------------------------
# 4. Real live entrypoint integration on temporary repo
# ---------------------------------------------------------------------------


def test_live_entrypoints_shatter_wave_and_compile_parallel_wave(tmp_path: Path) -> None:
    rel_files = _make_temp_repo(tmp_path, clusters=4, per_cluster=2)
    assert len(rel_files) == 8

    compiled = compile_parallel_wave(
        tmp_path,
        epic_description="P39-2 live compile test",
        target_files=rel_files,
        dry_run=True,
        emit_ledger=False,
    )
    assert isinstance(compiled, dict)
    assert "disjoint_arbiter_s0" in compiled
    _assert_arbiter_shape(compiled["disjoint_arbiter_s0"])
    assert compiled["disjoint_arbiter_s0"]["disjoint_verified"] is True

    shattered = shatter_wave(
        tmp_path,
        scope=["pkg_*/mod_*.py"],
        epic_description="P39-2 live shatter test",
        dry_run=True,
        emit_ledger=False,
    )
    assert isinstance(shattered, dict)
    assert "disjoint_arbiter_s0" in shattered
    _assert_arbiter_shape(shattered["disjoint_arbiter_s0"])
    assert shattered["disjoint_arbiter_s0"]["disjoint_verified"] is True
    manifest_meta = shattered.get("bus_launch_manifest", {}).get("metadata", {})
    assert manifest_meta.get("disjoint_arbiter_backend") in (
        "blood_s0",
        "python_fallback",
    )


def test_live_entrypoints_reflex_and_worktree_handoff(tmp_path: Path) -> None:
    _make_temp_repo(tmp_path, clusters=3, per_cluster=1)

    disjoint_lanes = [
        {"slot": "lane-0", "files": ["pkg_00/mod_0.py"]},
        {"slot": "lane-1", "files": ["pkg_01/mod_0.py"]},
        {"slot": "lane-2", "files": ["pkg_02/mod_0.py"]},
    ]
    reflex_ok = evaluate_autonomic_shatter_reflex(
        tmp_path,
        lanes=disjoint_lanes,
        goal="P39-2 disjoint reflex check",
        dry_run=True,
        emit_ledger=False,
    )
    assert reflex_ok["disjoint_verified"] is True
    assert reflex_ok["overlaps"] == []

    overlapping_lanes = [
        {"slot": "lane-0", "files": ["pkg_00/mod_0.py"]},
        {"slot": "lane-1", "files": ["pkg_00/mod_0.py"]},
    ]
    reflex_hold = evaluate_autonomic_shatter_reflex(
        tmp_path,
        lanes=overlapping_lanes,
        goal="P39-2 overlapping reflex check",
        dry_run=True,
        emit_ledger=False,
    )
    assert reflex_hold["disjoint_verified"] is False
    assert reflex_hold["decision"] == "hold"
    assert len(reflex_hold["overlaps"]) >= 1

    handoff_ok = plan_collision_free_worktree_handoff(
        tmp_path,
        lanes=disjoint_lanes,
        dry_run=True,
        emit_ledger=False,
    )
    assert handoff_ok["collision_free"] is True
    assert handoff_ok["overlaps"] == []

    handoff_bad = plan_collision_free_worktree_handoff(
        tmp_path,
        lanes=overlapping_lanes,
        dry_run=True,
        emit_ledger=False,
    )
    assert handoff_bad["collision_free"] is False
    assert len(handoff_bad["overlaps"]) >= 1
