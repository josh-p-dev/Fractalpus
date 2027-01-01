"""Behavioral, determinism, and native-vs-Python parity tests for disjoint_glob_s0 prove_disjoint."""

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


def _is_strict_prefix(prefix: list[str], full: list[str]) -> bool:
    return 0 < len(prefix) < len(full) and all(prefix[i] == full[i] for i in range(len(prefix)))


def _conflict_kind(pa: dict[str, Any], pb: dict[str, Any]) -> str:
    if not pa["is_glob"] and not pb["is_glob"]:
        if pa["pattern"] == pb["pattern"]:
            return "exact_path"
        if _is_strict_prefix(pa["segments"], pb["segments"]) or _is_strict_prefix(pb["segments"], pa["segments"]):
            return "dir_prefix"
        return ""
    if pa["is_glob"] and not pb["is_glob"]:
        if _glob_matches_segments(pa["segments"], pb["segments"]):
            return "glob_match"
        if _is_strict_prefix(pb["segments"], pa["segments"]):
            return "dir_prefix"
        return ""
    if not pa["is_glob"] and pb["is_glob"]:
        if _glob_matches_segments(pb["segments"], pa["segments"]):
            return "glob_match"
        if _is_strict_prefix(pa["segments"], pb["segments"]):
            return "dir_prefix"
        return ""
    return "glob_overlap" if _globs_overlap_segments(pa["segments"], pb["segments"]) else ""


def _compile_lane(lane: dict[str, Any]) -> dict[str, Any]:
    raw_list = list(lane.get("patterns") or []) + list(lane.get("files") or []) + list(lane.get("owned_globs") or [])
    by_pat: dict[str, dict[str, Any]] = {}
    for raw_p in raw_list:
        np, is_glob, is_dir_hint = _normalize_path(raw_p)
        if not np:
            continue
        if np in by_pat:
            if is_dir_hint and not by_pat[np]["is_dir_hint"]:
                by_pat[np]["is_dir_hint"] = True
                by_pat[np]["is_glob"] = True
                by_pat[np]["segments"].append("**")
            continue
        segs = _split_segments(np)
        treat_as_glob = is_glob
        if is_dir_hint:
            segs.append("**")
            treat_as_glob = True
        by_pat[np] = {
            "pattern": np,
            "is_glob": treat_as_glob,
            "is_dir_hint": is_dir_hint,
            "segments": segs,
        }
    patterns = sorted(by_pat.values(), key=lambda item: item["pattern"])
    return {"slot": lane["slot"].strip(), "patterns": patterns}


def _py_prove_disjoint(req: dict[str, Any]) -> dict[str, Any]:
    """Pure-Python reference mirror of fractalpus-native/disjoint_glob_s0/src/overlap_prover.blood."""
    compiled = [_compile_lane(lane) for lane in (req.get("lanes") or [])]
    n = len(compiled)
    checked_pairs = 0
    conflicting_pairs: list[dict[str, Any]] = []

    for i in range(n):
        for j in range(i + 1, n):
            checked_pairs += 1
            if compiled[i]["slot"] > compiled[j]["slot"]:
                la, lb = compiled[j], compiled[i]
            else:
                la, lb = compiled[i], compiled[j]
            conflicts: list[dict[str, str]] = []
            seen: set[tuple[str, str, str]] = set()
            if la["slot"] and la["slot"] == lb["slot"]:
                key = ("duplicate_slot", la["slot"], lb["slot"])
                seen.add(key)
                conflicts.append({"pattern_a": la["slot"], "pattern_b": lb["slot"], "kind": "duplicate_slot"})
            for pa in la["patterns"]:
                for pb in lb["patterns"]:
                    kind = _conflict_kind(pa, pb)
                    if kind:
                        key = (kind, pa["pattern"], pb["pattern"])
                        if key not in seen:
                            seen.add(key)
                            conflicts.append(
                                {"pattern_a": pa["pattern"], "pattern_b": pb["pattern"], "kind": kind}
                            )
            if conflicts:
                conflicts.sort(key=lambda c: (c["kind"], c["pattern_a"], c["pattern_b"]))
                conflicting_pairs.append({"lane_a": la["slot"], "lane_b": lb["slot"], "conflicts": conflicts})

    conflicting_pairs.sort(key=lambda p: (p["lane_a"], p["lane_b"]))
    return {
        "ok": True,
        "backend": "blood_s0",
        "op": "prove_disjoint",
        "lane_count": n,
        "checked_pair_count": checked_pairs,
        "disjoint": len(conflicting_pairs) == 0,
        "conflict_pair_count": len(conflicting_pairs),
        "conflicting_pairs": conflicting_pairs,
    }


_CASES: list[tuple[str, dict[str, Any]]] = [
    ("empty_lanes", {"op": "prove_disjoint", "lanes": []}),
    (
        "single_lane_with_duplicates",
        {
            "op": "prove_disjoint",
            "lanes": [
                {
                    "slot": "solo",
                    "patterns": ["src/a.py", "./src/a.py", "src\\a.py"],
                    "files": None,
                    "owned_globs": ["src/*.py"],
                }
            ],
        },
    ),
    (
        "disjoint_mixed_cones",
        {
            "op": "prove_disjoint",
            "lanes": [
                {
                    "slot": "l1",
                    "patterns": ["src/alpha/**/*.py", "src\\alpha\\core.py"],
                    "files": None,
                    "owned_globs": None,
                },
                {
                    "slot": "l2",
                    "patterns": ["src/beta/*.py"],
                    "files": ["docs/beta.md"],
                    "owned_globs": None,
                },
                {
                    "slot": "l3",
                    "patterns": None,
                    "files": ["README.md", "src/alpha2/mod.py"],
                    "owned_globs": ["tests/l3/**/test_?.py"],
                },
            ],
        },
    ),
    (
        "conflict_normalized_exact_and_glob",
        {
            "op": "prove_disjoint",
            "lanes": [
                {
                    "slot": "lane-b",
                    "patterns": ["  .\\src\\\\core\\app.py  ", "tests/unit/test_1.py"],
                    "files": None,
                    "owned_globs": None,
                },
                {
                    "slot": "lane-a",
                    "patterns": ["/./src///core/app.py", "tests/**/test_?.py", "tests/unit/test_1.py"],
                    "files": None,
                    "owned_globs": None,
                },
            ],
        },
    ),
    (
        "conflict_dir_hint_vs_wildcard",
        {
            "op": "prove_disjoint",
            "lanes": [
                {"slot": "dir-owner", "patterns": ["src/pkg/"], "files": None, "owned_globs": None},
                {"slot": "glob-owner", "patterns": ["src/*/mod.py"], "files": None, "owned_globs": None},
                {"slot": "sibling-owner", "patterns": ["src/pkg2/mod.py"], "files": None, "owned_globs": None},
            ],
        },
    ),
    (
        "conflict_duplicate_slot",
        {
            "op": "prove_disjoint",
            "lanes": [
                {"slot": "same", "patterns": ["src/a.py"], "files": None, "owned_globs": None},
                {"slot": "same", "patterns": ["src/b.py"], "files": None, "owned_globs": None},
            ],
        },
    ),
    (
        "conflict_recursive_globs",
        {
            "op": "prove_disjoint",
            "lanes": [
                {"slot": "a", "patterns": ["src/**/*.py"], "files": None, "owned_globs": None},
                {"slot": "b", "patterns": ["src/**/test_*.py"], "files": None, "owned_globs": None},
            ],
        },
    ),
]


@pytest.mark.parametrize("case_name,payload", _CASES)
def test_prove_disjoint_reference_behavior(case_name: str, payload: dict[str, Any]) -> None:
    cert = _py_prove_disjoint(payload)
    assert cert["ok"] is True, case_name
    assert cert["op"] == "prove_disjoint", case_name
    n = len(payload["lanes"])
    assert cert["checked_pair_count"] == n * (n - 1) // 2, case_name
    if case_name.startswith("conflict_"):
        assert cert["disjoint"] is False, case_name
        assert cert["conflict_pair_count"] >= 1, case_name
        assert len(cert["conflicting_pairs"]) == cert["conflict_pair_count"], case_name
    else:
        assert cert["disjoint"] is True, case_name
        assert cert["conflict_pair_count"] == 0, case_name


def test_prove_disjoint_order_invariance() -> None:
    lanes = [
        {"slot": "c", "patterns": ["src/pkg/a.py"], "files": None, "owned_globs": None},
        {"slot": "a", "patterns": ["src/pkg/", "tests/**/*.py"], "files": None, "owned_globs": None},
        {"slot": "b", "patterns": ["tests/unit/test_1.py"], "files": None, "owned_globs": None},
    ]
    fwd = _py_prove_disjoint({"op": "prove_disjoint", "lanes": lanes})
    rev = _py_prove_disjoint({"op": "prove_disjoint", "lanes": list(reversed(lanes))})
    assert fwd == rev


def test_prove_disjoint_native_parity() -> None:
    binary = _find_native_binary()
    if binary is None:
        pytest.skip("disjoint_glob_s0 native binary not built on this host")

    for case_name, payload in _CASES:
        expected = _py_prove_disjoint(payload)
        actual, elapsed_ms = _run_native(binary, payload)
        assert actual == expected, f"parity mismatch on {case_name}"
        assert elapsed_ms < 5000.0, f"{case_name} exceeded latency budget: {elapsed_ms:.1f}ms"
