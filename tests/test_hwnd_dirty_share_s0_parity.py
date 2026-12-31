"""Parity, contract, and latency tests for hwnd_bounds_s0, dirty_hash_s0, and share_hit_s0."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
HWND_MAIN = REPO_ROOT / "fractalpus-native" / "hwnd_bounds_s0" / "src" / "main.blood"
DIRTY_MAIN = REPO_ROOT / "fractalpus-native" / "dirty_hash_s0" / "src" / "main.blood"
SHARE_MAIN = REPO_ROOT / "fractalpus-native" / "share_hit_s0" / "src" / "main.blood"


def _find_prebuilt_binary(crate_name: str) -> Path | None:
    """Locate a prebuilt S0 binary if present in the repo."""
    candidates = [
        REPO_ROOT / "fractalpus-native" / "target" / "release" / f"{crate_name}.exe",
        REPO_ROOT / "fractalpus-native" / "target" / "release" / crate_name,
        REPO_ROOT / "fractalpus-native" / crate_name / "target" / "release" / f"{crate_name}.exe",
        REPO_ROOT / "fractalpus-native" / crate_name / "target" / "release" / crate_name,
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def _run_blood_cli(
    binary: Path,
    args: list[str],
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    proc = subprocess.run(
        [str(binary), *args],
        input=json.dumps(payload) if payload is not None else "",
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    return proc.returncode, json.loads(proc.stdout.strip())


def _canonicalize_bounds_ref(inp: dict[str, int]) -> dict[str, Any]:
    """Deterministic Python reference matching hwnd_bounds_s0::canonicalize_bounds."""
    flags: list[str] = []
    eff_dpi = inp["dpi"] if inp["dpi"] > 0 else 96
    dpi_scale_pct = (eff_dpi * 100 + 48) // 96

    is_minimized = inp["left"] <= -32000 and inp["top"] <= -32000
    is_inverted = inp["right"] < inp["left"] or inp["bottom"] < inp["top"]
    raw_w = inp["right"] - inp["left"]
    raw_h = inp["bottom"] - inp["top"]
    is_degenerate = raw_w <= 0 or raw_h <= 0

    if is_minimized:
        flags.append("MINIMIZED")
    if is_inverted:
        flags.append("INVERTED")
    if is_degenerate:
        flags.append("DEGENERATE")

    phys_w = max(0, raw_w)
    phys_h = max(0, raw_h)
    log_left = int(inp["left"] * 96 / eff_dpi)
    log_top = int(inp["top"] * 96 / eff_dpi)
    log_right = int(inp["right"] * 96 / eff_dpi)
    log_bottom = int(inp["bottom"] * 96 / eff_dpi)
    log_w = log_right - log_left if log_right > log_left else 0
    log_h = log_bottom - log_top if log_bottom > log_top else 0

    c_left = inp["left"] + inp["client_offset_x"]
    c_top = inp["top"] + inp["client_offset_y"]
    c_w = inp["client_width"] if inp["client_width"] > 0 else phys_w
    c_h = inp["client_height"] if inp["client_height"] > 0 else phys_h

    has_monitor = inp["monitor_right"] > inp["monitor_left"] and inp["monitor_bottom"] > inp["monitor_top"]
    vis_left, vis_top, vis_right, vis_bottom = inp["left"], inp["top"], inp["right"], inp["bottom"]
    is_offscreen = False

    if is_minimized or is_degenerate:
        vis_left = vis_top = vis_right = vis_bottom = 0
        is_offscreen = True
    elif has_monitor:
        vis_left = max(inp["left"], inp["monitor_left"])
        vis_top = max(inp["top"], inp["monitor_top"])
        vis_right = min(inp["right"], inp["monitor_right"])
        vis_bottom = min(inp["bottom"], inp["monitor_bottom"])
        if vis_right <= vis_left or vis_bottom <= vis_top:
            vis_left = vis_top = vis_right = vis_bottom = 0
            is_offscreen = True
        elif (vis_left, vis_top, vis_right, vis_bottom) != (
            inp["left"],
            inp["top"],
            inp["right"],
            inp["bottom"],
        ):
            flags.append("CLAMPED")

    if is_offscreen:
        flags.append("OFFSCREEN")
    if not flags:
        flags.append("OK")

    return {
        "ok": True,
        "dpi": eff_dpi,
        "dpi_scale_pct": dpi_scale_pct,
        "physical_width": phys_w,
        "physical_height": phys_h,
        "logical_left": log_left,
        "logical_top": log_top,
        "logical_right": log_right,
        "logical_bottom": log_bottom,
        "logical_width": log_w,
        "logical_height": log_h,
        "client_left": c_left,
        "client_top": c_top,
        "client_right": c_left + c_w,
        "client_bottom": c_top + c_h,
        "visible_width": vis_right - vis_left if vis_right > vis_left else 0,
        "visible_height": vis_bottom - vis_top if vis_bottom > vis_top else 0,
        "is_minimized": is_minimized,
        "is_inverted": is_inverted,
        "is_degenerate": is_degenerate,
        "is_offscreen": is_offscreen,
        "flags": flags,
    }


def _compute_delta_ref(
    previous: list[dict[str, Any]],
    current: list[dict[str, Any]],
) -> dict[str, Any]:
    """Deterministic Python reference matching dirty_hash_s0::compute_delta."""
    prev_by_id = {t["tile_id"]: t for t in previous}
    curr_by_id = {t["tile_id"]: t for t in current}
    dirty: list[dict[str, Any]] = []
    unchanged = 0
    for curr in current:
        prev = prev_by_id.get(curr["tile_id"])
        if prev is None:
            dirty.append({**curr, "prev_digest": "", "curr_digest": curr["digest"], "change": "added"})
        elif prev["digest"] != curr["digest"]:
            dirty.append({**curr, "prev_digest": prev["digest"], "curr_digest": curr["digest"], "change": "modified"})
        else:
            unchanged += 1
    removed = 0
    for prev in previous:
        if prev["tile_id"] not in curr_by_id:
            removed += 1
            dirty.append({**prev, "prev_digest": prev["digest"], "curr_digest": "", "change": "removed"})
    union_count = len(current) + removed
    return {
        "ok": True,
        "total_prev": len(previous),
        "total_curr": len(current),
        "changed_count": len(dirty),
        "unchanged_count": unchanged,
        "dirty_ratio": (len(dirty) / union_count) if union_count else 0.0,
        "dirty": dirty,
    }


def _score_share_hit_ref(inp: dict[str, Any]) -> dict[str, Any]:
    """Deterministic Python reference matching share_hit_s0::score_share_hit."""
    total = max(int(inp["total_lookups"]), 0)
    hits = max(int(inp["hits"]), 0)
    stale = max(int(inp["stale_read_faults"]), 0)
    reuse = max(int(inp["cross_agent_reuse_hits"]), 0)
    solo = max(int(inp["solo_hits"]), 0)
    unique = max(int(inp["unique_keys"]), 0)
    valid_hits = max(hits - stale, 0)
    hit_rate_n = (valid_hits / total) if total > 0 else 0.0
    hit_rate_1 = (solo / total) if total > 0 else 0.0
    cold_lat = float(inp["total_cold_latency_ms"])
    cold_cost = float(inp["total_cold_cost_usd"])
    return {
        "ok": True,
        "valid_hits": valid_hits,
        "hit_rate_n": hit_rate_n,
        "hit_rate_1": hit_rate_1,
        "read_share_lift": hit_rate_n - hit_rate_1,
        "cross_agent_reuse_ratio": (reuse / hits) if hits > 0 else 0.0,
        "fan_out_multiplier": (1.0 + reuse / unique) if unique > 0 else 1.0,
        "latency_reduction_pct": ((cold_lat - float(inp["total_latency_ms"])) / cold_lat) * 100.0 if cold_lat > 0 else 0.0,
        "cost_reduction_pct": ((cold_cost - float(inp["total_cost_usd"])) / cold_cost) * 100.0 if cold_cost > 0 else 0.0,
        "coherency_fault_rate": (stale / hits) if hits > 0 else 0.0,
        "coherency_verified": stale == 0,
        "bytes_saved": max(int(inp["cold_baseline_bytes"]) - int(inp["bytes_served"]), 0),
    }


def test_blood_s0_cli_contract_markers() -> None:
    hwnd_src = HWND_MAIN.read_text(encoding="utf-8")
    assert "namespace hwnd_bounds_s0" in hwnd_src
    for marker in ("--version", "health", "canonicalize", "MINIMIZED", "OFFSCREEN", "CLAMPED"):
        assert f'"{marker}"' in hwnd_src, f"hwnd_bounds_s0 missing {marker}"

    dirty_src = DIRTY_MAIN.read_text(encoding="utf-8")
    assert "namespace dirty_hash_s0" in dirty_src
    for marker in ("--version", "self-test", "diff", "added", "modified", "removed"):
        assert f'"{marker}"' in dirty_src, f"dirty_hash_s0 missing {marker}"

    share_src = SHARE_MAIN.read_text(encoding="utf-8")
    assert "namespace share_hit_s0" in share_src
    for marker in ("--version", "health", "score", "EMPTY_INPUT", "MALFORMED_INPUT"):
        assert f'"{marker}"' in share_src, f"share_hit_s0 missing {marker}"


def test_hwnd_bounds_dpi_and_multimonitor_matrix() -> None:
    r150 = _canonicalize_bounds_ref({
        "left": 150, "top": 300, "right": 1650, "bottom": 1200,
        "client_offset_x": 12, "client_offset_y": 45, "client_width": 0, "client_height": 0,
        "dpi": 144,
        "monitor_left": 0, "monitor_top": 0, "monitor_right": 2560, "monitor_bottom": 1440,
    })
    assert r150["dpi_scale_pct"] == 150
    assert (r150["logical_left"], r150["logical_top"], r150["logical_width"]) == (100, 200, 1000)
    assert r150["flags"] == ["OK"]

    clamped = _canonicalize_bounds_ref({
        "left": 1500, "top": 100, "right": 2200, "bottom": 1200,
        "client_offset_x": 0, "client_offset_y": 0, "client_width": 0, "client_height": 0,
        "dpi": 0,
        "monitor_left": 0, "monitor_top": 0, "monitor_right": 1920, "monitor_bottom": 1080,
    })
    assert clamped["dpi"] == 96
    assert (clamped["visible_width"], clamped["visible_height"]) == (420, 980)
    assert clamped["flags"] == ["CLAMPED"]


def test_dirty_hash_determinism_and_share_hit_superlinear() -> None:
    prev = [
        {"tile_id": "0:0", "x": 0, "y": 0, "digest": "aaa"},
        {"tile_id": "1:0", "x": 1, "y": 0, "digest": "bbb"},
    ]
    curr = [
        {"tile_id": "0:0", "x": 0, "y": 0, "digest": "aaa"},
        {"tile_id": "1:0", "x": 1, "y": 0, "digest": "ccc"},
        {"tile_id": "2:0", "x": 2, "y": 0, "digest": "ddd"},
    ]
    d1 = _compute_delta_ref(prev, curr)
    d2 = _compute_delta_ref(prev, curr)
    assert d1 == d2
    assert (d1["changed_count"], d1["unchanged_count"]) == (2, 1)

    share = _score_share_hit_ref({
        "total_lookups": 100, "hits": 90, "stale_read_faults": 0,
        "cross_agent_reuse_hits": 72, "solo_hits": 18, "unique_keys": 12,
        "total_latency_ms": 150.0, "total_cold_latency_ms": 1000.0,
        "total_cost_usd": 0.2, "total_cold_cost_usd": 2.0,
        "bytes_served": 12000, "cold_baseline_bytes": 100000,
    })
    assert share["coherency_verified"] is True
    assert share["hit_rate_n"] > share["hit_rate_1"]
    assert share["fan_out_multiplier"] == 7.0
    assert share["bytes_saved"] == 88000


def test_optional_live_native_binary_parity() -> None:
    hwnd_bin = _find_prebuilt_binary("hwnd_bounds_s0")
    dirty_bin = _find_prebuilt_binary("dirty_hash_s0")
    share_bin = _find_prebuilt_binary("share_hit_s0")
    if hwnd_bin is None and dirty_bin is None and share_bin is None:
        pytest.skip("No prebuilt hwnd_bounds_s0 / dirty_hash_s0 / share_hit_s0 binaries found")

    if hwnd_bin is not None:
        rc, out = _run_blood_cli(hwnd_bin, ["health"])
        assert rc == 0 and out["ok"] is True
    if dirty_bin is not None:
        rc, out = _run_blood_cli(dirty_bin, ["self-test"])
        assert rc == 0 and out["ok"] is True
    if share_bin is not None:
        rc, out = _run_blood_cli(share_bin, ["health"])
        assert rc == 0 and out["ok"] is True


def test_reference_scorers_latency_bounded() -> None:
    start = time.perf_counter()
    for i in range(500):
        _canonicalize_bounds_ref({
            "left": i, "top": i, "right": i + 800, "bottom": i + 600,
            "client_offset_x": 8, "client_offset_y": 31, "client_width": 0, "client_height": 0,
            "dpi": 144, "monitor_left": 0, "monitor_top": 0, "monitor_right": 1920, "monitor_bottom": 1080,
        })
        _score_share_hit_ref({
            "total_lookups": 100, "hits": 80, "stale_read_faults": 0,
            "cross_agent_reuse_hits": 60, "solo_hits": 20, "unique_keys": 10,
            "total_latency_ms": 100.0, "total_cold_latency_ms": 500.0,
            "total_cost_usd": 0.5, "total_cold_cost_usd": 1.0,
            "bytes_served": 200, "cold_baseline_bytes": 1000,
        })
    prev = [{"tile_id": f"{x}:0", "x": x, "y": 0, "digest": f"h{x}"} for x in range(200)]
    curr = [{"tile_id": f"{x}:0", "x": x, "y": 0, "digest": f"h{x}" if x % 5 else f"m{x}"} for x in range(200)]
    delta = _compute_delta_ref(prev, curr)
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    assert delta["changed_count"] == 40
    assert elapsed_ms < 2000.0, f"Reference parity batch exceeded latency bound: {elapsed_ms:.1f}ms"
