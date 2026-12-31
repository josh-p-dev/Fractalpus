"""Behavioral overlap, glob-edge, latency, and native-vs-Python parity tests for disjoint_glob_s0."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_NATIVE_CANDIDATES = (
    _REPO_ROOT / "fractalpus-native" / "disjoint_glob_s0" / "build" / "debug" / "disjoint_glob_s0.exe",
    _REPO_ROOT / "fractalpus-native" / "disjoint_glob_s0" / "build" / "release" / "disjoint_glob_s0.exe",
    _REPO_ROOT / "fractalpus-native" / "disjoint_glob_s0" / "build" / "debug" / "disjoint_glob_s0",
    _REPO_ROOT / "fractalpus-native" / "disjoint_glob_s0" / "build" / "release" / "disjoint_glob_s0",
)


def _find_native_binary() -> Path | None:
    for candidate in _NATIVE_CANDIDATES:
        if candidate.is_file():
            return candidate
    return None


def _run_native(binary: Path, payload: dict[str, Any]) -> tuple[dict[str, Any], float]:
    raw = json.dumps(payload, separators=(",", ":"))
    t0 = time.perf_counter()
    proc = subprocess.run(
        [str(binary)],
        input=raw,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    return json.loads(proc.stdout), elapsed_ms


def _normalize_path(raw: str) -> tuple[str, bool, bool]:
    cleaned = raw.strip().replace("\\", "/")
    while "//" in cleaned:
        cleaned = cleaned.replace("//", "/")
    has_glob = "*" in cleaned or "?" in cleaned
    while cleaned.startswith(("./", "/")):
        cleaned = cleaned[2:] if cleaned.startswith("./") else cleaned[1:]
    ended_with_slash = cleaned.endswith("/")
    cleaned = cleaned.rstrip("/")
    return cleaned, has_glob, ended_with_slash


def _split_segments(path: str) -> list[str]:
    return [seg for seg in path.split("/") if seg]


def _ancestor_prefixes(path: str) -> list[str]:
    out: list[str] = []
    idx = path.find("/")
    while idx != -1:
        if idx > 0:
            out.append(path[:idx])
        idx = path.find("/", idx + 1)
    return out


def _segment_matches(pat: str, text: str) -> bool:
    m, n = len(pat), len(text)
    dp = [[False] * (n + 1) for _ in range(m + 1)]
    dp[0][0] = True
    for i in range(1, m + 1):
        if pat[i - 1] == "*":
            dp[i][0] = dp[i - 1][0]
    for i in range(1, m + 1):
        pc = pat[i - 1]
        for j in range(1, n + 1):
            if pc == "*":
                dp[i][j] = dp[i - 1][j] or dp[i][j - 1]
            elif pc == "?" or pc == text[j - 1]:
                dp[i][j] = dp[i - 1][j - 1]
    return dp[m][n]


def _segments_may_overlap(pat_a: str, pat_b: str) -> bool:
    m, n = len(pat_a), len(pat_b)
    dp = [[False] * (n + 1) for _ in range(m + 1)]
    dp[0][0] = True
    for i in range(1, m + 1):
        if pat_a[i - 1] == "*":
            dp[i][0] = dp[i - 1][0]
    for j in range(1, n + 1):
        if pat_b[j - 1] == "*":
            dp[0][j] = dp[0][j - 1]
    for i in range(1, m + 1):
        ca = pat_a[i - 1]
        for j in range(1, n + 1):
            cb = pat_b[j - 1]
            ok = False
            if ca == "*" and (dp[i - 1][j] or dp[i][j - 1]):
                ok = True
            if not ok and cb == "*" and (dp[i][j - 1] or dp[i - 1][j]):
                ok = True
            if not ok and (ca == "?" or cb == "?" or ca == cb) and dp[i - 1][j - 1]:
                ok = True
            dp[i][j] = ok
    return dp[m][n]


def _glob_matches_segments(pat_segs: list[str], path_segs: list[str]) -> bool:
    m, n = len(pat_segs), len(path_segs)
    dp = [[False] * (n + 1) for _ in range(m + 1)]
    dp[0][0] = True
    for i in range(1, m + 1):
        if pat_segs[i - 1] == "**":
            dp[i][0] = dp[i - 1][0]
    for i in range(1, m + 1):
        ps = pat_segs[i - 1]
        for j in range(1, n + 1):
            if ps == "**":
                dp[i][j] = dp[i - 1][j] or dp[i][j - 1]
            elif _segment_matches(ps, path_segs[j - 1]):
                dp[i][j] = dp[i - 1][j - 1]
    return dp[m][n]


def _globs_overlap_segments(segs_a: list[str], segs_b: list[str]) -> bool:
    m, n = len(segs_a), len(segs_b)
    dp = [[False] * (n + 1) for _ in range(m + 1)]
    dp[0][0] = True
    for i in range(1, m + 1):
        if segs_a[i - 1] == "**":
            dp[i][0] = dp[i - 1][0]
    for j in range(1, n + 1):
        if segs_b[j - 1] == "**":
            dp[0][j] = dp[0][j - 1]
    for i in range(1, m + 1):
        sa = segs_a[i - 1]
        for j in range(1, n + 1):
            sb = segs_b[j - 1]
            ok = False
            if sa == "**" and (dp[i - 1][j] or dp[i][j - 1]):
                ok = True
            if not ok and sb == "**" and (dp[i][j - 1] or dp[i - 1][j]):
                ok = True
            if not ok and _segments_may_overlap(sa, sb) and dp[i - 1][j - 1]:
                ok = True
            dp[i][j] = ok
    return dp[m][n]


def _py_arbitrate(req: dict[str, Any]) -> dict[str, Any]:
    """Pure-Python reference mirror of fractalpus-native/disjoint_glob_s0/src/arbiter.blood."""
    lanes = req.get("lanes") or []
    active_locks = req.get("active_locks") or []

    slot_map: dict[str, int] = {}
    exact_owner: dict[str, int] = {}
    lock_map: dict[str, str] = {}
    norm_locks: list[tuple[str, str]] = []
    exact_entries: list[tuple[int, str, str]] = []
    wildcards: list[tuple[int, str, str, list[str]]] = []

    seen_ov: set[tuple[str, str, str, str, str]] = set()
    overlaps: list[dict[str, Any]] = []
    seen_lc: set[tuple[str, str, str]] = set()
    lock_conflicts: list[dict[str, Any]] = []
    seen_mc: set[tuple[str, str, str, str]] = set()
    predicted_mc: list[dict[str, Any]] = []

    def add_ov(kind: str, path: str, other_path: str, pair: list[str]) -> None:
        key = (kind, path, other_path, pair[0] if pair else "", pair[1] if len(pair) > 1 else "")
        if key not in seen_ov:
            seen_ov.add(key)
            overlaps.append({"kind": kind, "path": path, "other_path": other_path, "lanes": pair})

    def add_lc(path: str, owner: str, lane_slot: str) -> None:
        key = (path, owner, lane_slot)
        if key not in seen_lc:
            seen_lc.add(key)
            lock_conflicts.append({"path": path, "lock_owner": owner, "lane": lane_slot})

    def add_mc(la: str, lb: str, path: str, reason: str) -> None:
        key = (la, lb, path, reason)
        if key not in seen_mc:
            seen_mc.add(key)
            predicted_mc.append({"lane_a": la, "lane_b": lb, "path": path, "reason": reason})

    for lk in active_locks:
        p, _, _ = _normalize_path(lk["path"])
        if p:
            lock_map[p] = lk["owner"]
            norm_locks.append((p, lk["owner"]))

    for i, lane in enumerate(lanes):
        slot = lane["slot"].strip()
        if slot in slot_map:
            add_ov("duplicate_slot", slot, slot, [slot, slot])
            add_mc(slot, slot, slot, "duplicate_slot")
        else:
            slot_map[slot] = i

        raw_paths = list(lane.get("files") or []) + list(lane.get("owned_globs") or [])
        seen_lane: set[str] = set()
        for raw_p in raw_paths:
            np, is_glob, is_dir_hint = _normalize_path(raw_p)
            if not np or np in seen_lane:
                continue
            seen_lane.add(np)
            if is_glob:
                segs = _split_segments(np)
                if is_dir_hint:
                    segs.append("**")
                wildcards.append((i, slot, np, segs))
            else:
                if np in exact_owner and exact_owner[np] != i:
                    prev_slot = lanes[exact_owner[np]]["slot"].strip()
                    add_ov("exact_path", np, np, [prev_slot, slot])
                    add_mc(prev_slot, slot, np, "exact_path_overlap")
                else:
                    exact_owner.setdefault(np, i)
                lock_owner = lock_map.get(np, "")
                if lock_owner and lock_owner != slot:
                    add_lc(np, lock_owner, slot)
                exact_entries.append((i, slot, np))

    for i, slot, path in exact_entries:
        for anc in _ancestor_prefixes(path):
            owner_idx = exact_owner.get(anc)
            if owner_idx is not None and owner_idx != i:
                anc_slot = lanes[owner_idx]["slot"].strip()
                add_ov("dir_prefix", anc, path, [anc_slot, slot])
                add_mc(anc_slot, slot, path, "dir_prefix_overlap")

    for lk_path, lk_owner in norm_locks:
        for anc in _ancestor_prefixes(lk_path):
            owner_idx = exact_owner.get(anc)
            if owner_idx is not None:
                anc_slot = lanes[owner_idx]["slot"].strip()
                if anc_slot != lk_owner:
                    add_lc(lk_path, lk_owner, anc_slot)

    for w_idx, w_slot, w_pat, w_segs in wildcards:
        for e_idx, e_slot, e_path in exact_entries:
            if e_idx == w_idx:
                continue
            if _glob_matches_segments(w_segs, _split_segments(e_path)):
                add_ov("glob_match", w_pat, e_path, [w_slot, e_slot])
                add_mc(w_slot, e_slot, e_path, "glob_overlap")
        for lk_path, lk_owner in norm_locks:
            if lk_owner == w_slot:
                continue
            if _glob_matches_segments(w_segs, _split_segments(lk_path)):
                add_lc(lk_path, lk_owner, w_slot)

    for i in range(len(wildcards)):
        wa_idx, wa_slot, wa_pat, wa_segs = wildcards[i]
        for j in range(i + 1, len(wildcards)):
            wb_idx, wb_slot, wb_pat, wb_segs = wildcards[j]
            if wa_idx == wb_idx:
                continue
            if _globs_overlap_segments(wa_segs, wb_segs):
                add_ov("glob_overlap", wa_pat, wb_pat, [wa_slot, wb_slot])
                add_mc(wa_slot, wb_slot, wa_pat, "glob_overlap")

    disjoint = not overlaps and not lock_conflicts and not predicted_mc
    return {
        "ok": True,
        "backend": "blood_s0",
        "lane_count": len(lanes),
        "disjoint_verified": disjoint,
        "overlap_count": len(overlaps),
        "lock_conflict_count": len(lock_conflicts),
        "merge_conflict_count": len(predicted_mc),
    }


_CASES: list[tuple[str, dict[str, Any]]] = [
    (
        "empty_lanes",
        {"op": "arbitrate", "lanes": [], "active_locks": None},
    ),
    (
        "empty_owned_and_degenerate_paths",
        {
            "op": "arbitrate",
            "lanes": [
                {"slot": "a", "files": None, "owned_globs": None, "dependencies": None},
                {"slot": "b", "files": ["", "   ", "/", "./"], "owned_globs": [], "dependencies": None},
            ],
            "active_locks": [],
        },
    ),
    (
        "recursive_glob_zero_segment_overlap",
        {
            "op": "arbitrate",
            "lanes": [
                {"slot": "a", "files": None, "owned_globs": ["src/**/*.py"], "dependencies": None},
                {"slot": "b", "files": ["src/main.py"], "owned_globs": None, "dependencies": None},
            ],
            "active_locks": None,
        },
    ),
    (
        "recursive_glob_disjoint_extensions",
        {
            "op": "arbitrate",
            "lanes": [
                {"slot": "a", "files": None, "owned_globs": ["src/**/*.py"], "dependencies": None},
                {"slot": "b", "files": None, "owned_globs": ["src/**/*.rs"], "dependencies": None},
            ],
            "active_locks": None,
        },
    ),
    (
        "prefix_collisions_disjoint",
        {
            "op": "arbitrate",
            "lanes": [
                {"slot": "app", "files": ["src/app", "src/foo"], "owned_globs": None, "dependencies": None},
                {
                    "slot": "app2",
                    "files": ["src/app2", "src/foo_bar", "src/app2/main.py", "src/foo_bar/x.py"],
                    "owned_globs": None,
                    "dependencies": None,
                },
            ],
            "active_locks": None,
        },
    ),
    (
        "dir_prefix_real_collision",
        {
            "op": "arbitrate",
            "lanes": [
                {"slot": "dir-owner", "files": ["src/app"], "owned_globs": None, "dependencies": None},
                {"slot": "file-owner", "files": ["src/app/main.py"], "owned_globs": None, "dependencies": None},
            ],
            "active_locks": None,
        },
    ),
    (
        "strict_disjoint_with_self_locks",
        {
            "op": "arbitrate",
            "lanes": [
                {"slot": "l1", "files": ["src/app/a.py"], "owned_globs": ["tests/app/**/*.py"], "dependencies": None},
                {"slot": "l2", "files": ["src/app2/b.py"], "owned_globs": ["tests/app2/**/*.py"], "dependencies": None},
            ],
            "active_locks": [
                {"path": "src/app/a.py", "owner": "l1"},
                {"path": "src/app2/b.py", "owner": "l2"},
            ],
        },
    ),
]


@pytest.mark.parametrize("case_name,payload", _CASES)
def test_disjoint_glob_s0_python_reference(case_name: str, payload: dict[str, Any]) -> None:
    res = _py_arbitrate(payload)
    assert res["ok"] is True, case_name
    if "disjoint" in case_name or "empty" in case_name:
        assert res["disjoint_verified"] is True, case_name
        assert res["overlap_count"] == 0, case_name
    else:
        assert res["disjoint_verified"] is False, case_name
        assert res["overlap_count"] >= 1, case_name


def test_disjoint_glob_s0_native_parity_and_latency() -> None:
    binary = _find_native_binary()
    if binary is None:
        pytest.skip("disjoint_glob_s0 native binary not built on this host")

    for case_name, payload in _CASES:
        py_res = _py_arbitrate(payload)
        native_res, elapsed_ms = _run_native(binary, payload)
        assert native_res["ok"] == py_res["ok"], case_name
        assert native_res["backend"] == "blood_s0", case_name
        assert native_res["lane_count"] == py_res["lane_count"], case_name
        assert native_res["disjoint_verified"] == py_res["disjoint_verified"], case_name
        assert native_res["overlap_count"] == py_res["overlap_count"], case_name
        assert len(native_res["lock_conflicts"]) == py_res["lock_conflict_count"], case_name
        assert native_res["merge_conflict_count"] == py_res["merge_conflict_count"], case_name
        assert elapsed_ms < 5000.0, f"{case_name} exceeded latency budget: {elapsed_ms:.1f}ms"
