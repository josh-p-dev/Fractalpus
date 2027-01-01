"""Parity and contract tests for YK1 conflict_cone_s0 cone_overlap_matrix.

Matrix contract:
- Output is a full ``N x N`` symmetric row-major matrix ordered by
  deduplicated, lexicographically sorted ``lane_names`` (``i`` in ``0..N``,
  ``j`` in ``0..N``).
- Diagonal cells (``i == j``) always satisfy:
  ``lane_a == lane_b``, ``shared_files: []``, ``shared_count: 0``,
  ``cross_edge_count: 0``, ``max_depth_seen: 0``, ``overlaps: False``,
  ``relation: "disjoint"``.
- Off-diagonal cells (``i != j``) look up the canonical unordered pair
  ``(min(lane_a, lane_b), max(lane_a, lane_b))`` from ``analyze_conflict_cones``:
  - ``shared_files``: deduplicated, sorted direct file overlaps
  - ``shared_count``: ``len(shared_files)``
  - ``cross_edge_count``: number of deduplicated cross-lane reverse symbol edges
  - ``max_depth_seen``: maximum BFS depth observed across those symbol edges
  - ``overlaps``: ``shared_count > 0 or cross_edge_count > 0``
  - ``relation``: ``"direct_overlap"`` if ``shared_count > 0`` else
    ``"symbol_edge"`` if ``cross_edge_count > 0`` else ``"disjoint"``.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections import deque
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CRATE_DIR = REPO_ROOT / "fractalpus-native" / "conflict_cone_s0"
SRC_DIR = CRATE_DIR / "src"

OVERLAP_MATRIX_BLOOD = SRC_DIR / "cone_overlap_matrix.blood"
MAIN_BLOOD = SRC_DIR / "main.blood"
TESTS_BLOOD = CRATE_DIR / "tests" / "conflict_cone_s0_tests.blood"

REQUIRED_SYMBOLS = (
    "namespace conflict_cone_s0",
    "OverlapMatrixRequest",
    "OverlapMatrixCell",
    "OverlapMatrixResponse",
    "build_cone_overlap_matrix",
)


def _find_conflict_cone_s0_binary() -> Path | None:
    binary_names = ("conflict_cone_s0.exe", "conflict_cone_s0")
    for name in binary_names:
        direct = CRATE_DIR / name
        if direct.is_file():
            return direct
    search_roots = (
        REPO_ROOT / "fractalpus-native" / "target",
        CRATE_DIR / "target",
    )
    for root in search_roots:
        if not root.is_dir():
            continue
        for name in binary_names:
            for candidate in sorted(root.rglob(name)):
                if candidate.is_file():
                    return candidate
    return None


def _run_overlap_matrix(binary: Path, payload: str) -> tuple[int, dict[str, Any]]:
    proc = subprocess.run(
        [str(binary)],
        input=payload,
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    data = json.loads(proc.stdout.strip())
    assert isinstance(data, dict)
    return proc.returncode, data


def _oracle_overlap_matrix(req: dict[str, Any]) -> dict[str, Any]:
    """Pure-Python reference oracle matching conflict_cone_s0 semantics."""
    merged_lanes: dict[str, set[str]] = {}
    for lane_entry in req.get("lanes", []):
        lane_name = lane_entry["lane"]
        files = merged_lanes.setdefault(lane_name, set())
        files.update(lane_entry.get("matched_files", []))

    sorted_lane_names = sorted(merged_lanes.keys())
    normalized_lanes = [
        {"lane": name, "matched_files": sorted(merged_lanes[name])}
        for name in sorted_lane_names
    ]

    # Map file -> list of owning lanes (deduplicated, sorted order from normalized_lanes).
    file_lanes: dict[str, list[str]] = {}
    for lane_entry in normalized_lanes:
        lane_name = lane_entry["lane"]
        for path in lane_entry["matched_files"]:
            owners = file_lanes.setdefault(path, [])
            if lane_name not in owners:
                owners.append(lane_name)

    direct_glob_overlaps = [
        {"file": path, "lanes": sorted(owners)}
        for path, owners in sorted(file_lanes.items())
        if len(owners) >= 2
    ]

    # BFS over reverse_edges per lane matching engine.blood analyze_conflict_cones.
    reverse_edges = req.get("reverse_edges", [])
    max_depth = int(req.get("max_depth", 0))
    cross_lane_symbol_edges: list[dict[str, Any]] = []
    seen_edge_keys: set[tuple[str, str, str, str, int]] = set()

    for lane_entry in normalized_lanes:
        lane_name = lane_entry["lane"]
        owned = lane_entry["matched_files"]
        owned_set = set(owned)
        visited = set(owned)
        queue: deque[tuple[str, int]] = deque((path, 0) for path in owned)

        while queue:
            curr_file, curr_depth = queue.popleft()
            if curr_depth >= max_depth:
                continue
            next_depth = curr_depth + 1
            for edge in reverse_edges:
                if edge["target_file"] != curr_file:
                    continue
                src = edge["source_file"]
                if src in owned_set:
                    continue

                for owner_lane in file_lanes.get(src, []):
                    if owner_lane == lane_name:
                        continue
                    key = (owner_lane, lane_name, src, curr_file, next_depth)
                    if key not in seen_edge_keys:
                        seen_edge_keys.add(key)
                        cross_lane_symbol_edges.append(
                            {
                                "from_lane": owner_lane,
                                "to_lane": lane_name,
                                "source_file": src,
                                "target_file": curr_file,
                                "depth": next_depth,
                            }
                        )

                if src not in visited:
                    visited.add(src)
                    queue.append((src, next_depth))

    # Build canonical unordered pair aggregates.
    pair_overlaps: dict[tuple[str, str], set[str]] = {}
    pair_edge_counts: dict[tuple[str, str], int] = {}
    pair_max_depth: dict[tuple[str, str], int] = {}

    for ov in direct_glob_overlaps:
        ov_lanes = ov["lanes"]
        for i in range(len(ov_lanes)):
            for j in range(i + 1, len(ov_lanes)):
                pair = (ov_lanes[i], ov_lanes[j])
                pair_overlaps.setdefault(pair, set()).add(ov["file"])

    for edge in cross_lane_symbol_edges:
        a, b = sorted((edge["from_lane"], edge["to_lane"]))
        pair = (a, b)
        pair_edge_counts[pair] = pair_edge_counts.get(pair, 0) + 1
        pair_max_depth[pair] = max(pair_max_depth.get(pair, 0), edge["depth"])

    # Emit N x N symmetric row-major matrix.
    n = len(sorted_lane_names)
    matrix: list[dict[str, Any]] = []
    direct_overlap_pairs = 0
    symbol_edge_pairs = 0

    for i in range(n):
        lane_a = sorted_lane_names[i]
        for j in range(n):
            lane_b = sorted_lane_names[j]
            if i == j:
                matrix.append(
                    {
                        "lane_a": lane_a,
                        "lane_b": lane_b,
                        "shared_files": [],
                        "shared_count": 0,
                        "cross_edge_count": 0,
                        "max_depth_seen": 0,
                        "overlaps": False,
                        "relation": "disjoint",
                    }
                )
                continue

            pair = (lane_a, lane_b) if lane_a < lane_b else (lane_b, lane_a)
            shared_files = sorted(pair_overlaps.get(pair, set()))
            shared_count = len(shared_files)
            cross_edge_count = pair_edge_counts.get(pair, 0)
            max_depth_seen = pair_max_depth.get(pair, 0)
            overlaps = shared_count > 0 or cross_edge_count > 0
            if shared_count > 0:
                relation = "direct_overlap"
            elif cross_edge_count > 0:
                relation = "symbol_edge"
            else:
                relation = "disjoint"

            if i < j:
                if relation == "direct_overlap":
                    direct_overlap_pairs += 1
                elif relation == "symbol_edge":
                    symbol_edge_pairs += 1

            matrix.append(
                {
                    "lane_a": lane_a,
                    "lane_b": lane_b,
                    "shared_files": shared_files,
                    "shared_count": shared_count,
                    "cross_edge_count": cross_edge_count,
                    "max_depth_seen": max_depth_seen,
                    "overlaps": overlaps,
                    "relation": relation,
                }
            )

    return {
        "ok": True,
        "backend": "blood_s0",
        "lane_names": sorted_lane_names,
        "matrix": matrix,
        "symmetric": True,
        "disjoint_all": direct_overlap_pairs == 0 and symbol_edge_pairs == 0,
        "direct_overlap_pairs": direct_overlap_pairs,
        "symbol_edge_pairs": symbol_edge_pairs,
        "error_code": "",
        "error": "",
    }


def _assert_parity(actual: dict[str, Any], expected: dict[str, Any]) -> None:
    assert actual == expected
    n = len(actual["lane_names"])
    matrix = actual["matrix"]
    assert len(matrix) == n * n
    for i in range(n):
        diag = matrix[i * n + i]
        assert diag["lane_a"] == diag["lane_b"] == actual["lane_names"][i]
        assert diag["shared_files"] == []
        assert diag["shared_count"] == 0
        assert diag["cross_edge_count"] == 0
        assert diag["max_depth_seen"] == 0
        assert diag["overlaps"] is False
        assert diag["relation"] == "disjoint"
        for j in range(i + 1, n):
            ab = matrix[i * n + j]
            ba = matrix[j * n + i]
            assert ab["lane_a"] == ba["lane_b"]
            assert ab["lane_b"] == ba["lane_a"]
            assert ab["shared_files"] == ba["shared_files"]
            assert ab["shared_count"] == ba["shared_count"]
            assert ab["cross_edge_count"] == ba["cross_edge_count"]
            assert ab["max_depth_seen"] == ba["max_depth_seen"]
            assert ab["overlaps"] == ba["overlaps"]
            assert ab["relation"] == ba["relation"]


def test_cone_overlap_matrix_source_contract() -> None:
    assert OVERLAP_MATRIX_BLOOD.is_file(), f"Missing {OVERLAP_MATRIX_BLOOD}"
    src = OVERLAP_MATRIX_BLOOD.read_text(encoding="utf-8")

    for symbol in REQUIRED_SYMBOLS:
        assert symbol in src, f"Missing symbol declaration: {symbol}"

    assert "#[test]" not in src, "Rust #[test] attribute is forbidden in .blood source"
    assert "@test" not in src, "@test attribute is forbidden in .blood source"
    assert "pub mod" not in src, "Rust pub mod syntax is forbidden in .blood source"


def test_main_blood_overlap_matrix_wiring_contract() -> None:
    assert MAIN_BLOOD.is_file(), f"Missing {MAIN_BLOOD}"
    src = MAIN_BLOOD.read_text(encoding="utf-8")

    assert '"cone_overlap_matrix"' in src
    assert '"overlap_matrix"' in src
    assert '"INVALID_JSON"' in src


def test_conflict_cone_s0_tests_blood_overlap_matrix_contract() -> None:
    assert TESTS_BLOOD.is_file(), f"Missing {TESTS_BLOOD}"
    src = TESTS_BLOOD.read_text(encoding="utf-8")

    matches = re.findall(
        r"pub\s+fn\s+test_cone_overlap_matrix_[a-zA-Z0-9_]+\s*\(\s*\)\s*->\s*u8",
        src,
    )
    assert len(matches) >= 6, (
        f"Expected at least 6 pub fn test_cone_overlap_matrix_*() -> u8 functions, got {len(matches)}"
    )
    assert "#[test]" not in src, "Rust #[test] attribute is forbidden in .blood tests"
    assert "@test" not in src, "@test attribute is forbidden in .blood tests"


def test_cone_overlap_matrix_binary_parity() -> None:
    binary = _find_conflict_cone_s0_binary()
    if binary is None:
        pytest.skip("Compiled conflict_cone_s0 binary not found in target directories")

    # 1. Empty lanes.
    empty_req: dict[str, Any] = {
        "op": "cone_overlap_matrix",
        "lanes": [],
        "reverse_edges": [],
        "max_depth": 2,
    }
    rc, resp = _run_overlap_matrix(binary, json.dumps(empty_req))
    assert rc == 0
    _assert_parity(resp, _oracle_overlap_matrix(empty_req))
    assert resp["lane_names"] == []
    assert resp["matrix"] == []
    assert resp["symmetric"] is True
    assert resp["disjoint_all"] is True
    assert resp["direct_overlap_pairs"] == 0
    assert resp["symbol_edge_pairs"] == 0

    # 2. Single lane (1 x 1 diagonal cell).
    single_req: dict[str, Any] = {
        "op": "cone_overlap_matrix",
        "lanes": [{"lane": "alpha", "matched_files": ["src/a.py"]}],
        "reverse_edges": [],
        "max_depth": 2,
    }
    rc, resp = _run_overlap_matrix(binary, json.dumps(single_req))
    assert rc == 0
    _assert_parity(resp, _oracle_overlap_matrix(single_req))
    assert resp["disjoint_all"] is True

    # 3. Disjoint lanes.
    disjoint_req: dict[str, Any] = {
        "op": "cone_overlap_matrix",
        "lanes": [
            {"lane": "beta", "matched_files": ["src/b.py"]},
            {"lane": "alpha", "matched_files": ["src/a.py"]},
        ],
        "reverse_edges": [],
        "max_depth": 2,
    }
    rc, resp = _run_overlap_matrix(binary, json.dumps(disjoint_req))
    assert rc == 0
    _assert_parity(resp, _oracle_overlap_matrix(disjoint_req))
    assert resp["disjoint_all"] is True

    # 4. Direct overlap (symmetry + direct_overlap_pairs + shared_files + relation).
    direct_req: dict[str, Any] = {
        "op": "cone_overlap_matrix",
        "lanes": [
            {"lane": "gamma", "matched_files": ["src/shared.py", "src/g.py"]},
            {"lane": "alpha", "matched_files": ["src/shared.py", "src/a.py"]},
            {"lane": "beta", "matched_files": ["src/b.py"]},
        ],
        "reverse_edges": [],
        "max_depth": 1,
    }
    rc, resp = _run_overlap_matrix(binary, json.dumps(direct_req))
    assert rc == 0
    _assert_parity(resp, _oracle_overlap_matrix(direct_req))
    assert resp["direct_overlap_pairs"] == 1
    assert resp["symbol_edge_pairs"] == 0
    assert resp["disjoint_all"] is False
    # Sorted lanes: alpha(0), beta(1), gamma(2) -> alpha-gamma is index 2.
    assert resp["matrix"][2]["shared_files"] == ["src/shared.py"]
    assert resp["matrix"][2]["relation"] == "direct_overlap"

    # 5. Transitive reverse-edge: max_depth=0 vs max_depth=1 vs max_depth=2.
    base_edges = [
        {
            "target_file": "src/a.py",
            "source_file": "src/mid.py",
            "symbols": ["helper"],
            "edge_type": "import",
        },
        {
            "target_file": "src/mid.py",
            "source_file": "src/c.py",
            "symbols": ["consumer"],
            "edge_type": "import",
        },
    ]
    base_lanes = [
        {"lane": "lane_c", "matched_files": ["src/c.py"]},
        {"lane": "lane_a", "matched_files": ["src/a.py"]},
    ]
    for depth, expected_edges, expected_rel in (
        (0, 0, "disjoint"),
        (1, 0, "disjoint"),
        (2, 1, "symbol_edge"),
    ):
        edge_req: dict[str, Any] = {
            "op": "cone_overlap_matrix",
            "lanes": base_lanes,
            "reverse_edges": base_edges,
            "max_depth": depth,
        }
        rc, resp = _run_overlap_matrix(binary, json.dumps(edge_req))
        assert rc == 0
        _assert_parity(resp, _oracle_overlap_matrix(edge_req))
        assert resp["symbol_edge_pairs"] == expected_edges
        assert resp["matrix"][1]["relation"] == expected_rel
        assert resp["matrix"][1]["max_depth_seen"] == (2 if expected_edges else 0)

    # 6. Duplicate lane & duplicate file deduplication.
    dedup_req: dict[str, Any] = {
        "op": "cone_overlap_matrix",
        "lanes": [
            {"lane": "lane_b", "matched_files": ["src/x.py", "src/x.py", "src/b.py"]},
            {"lane": "lane_a", "matched_files": ["src/a.py", "src/x.py"]},
            {"lane": "lane_b", "matched_files": ["src/b.py", "src/x.py"]},
        ],
        "reverse_edges": [],
        "max_depth": 1,
    }
    rc, resp = _run_overlap_matrix(binary, json.dumps(dedup_req))
    assert rc == 0
    _assert_parity(resp, _oracle_overlap_matrix(dedup_req))
    assert resp["lane_names"] == ["lane_a", "lane_b"]
    assert resp["matrix"][1]["shared_files"] == ["src/x.py"]
    assert resp["matrix"][1]["shared_count"] == 1

    # 7. "overlap_matrix" op alias.
    alias_req: dict[str, Any] = {
        "op": "overlap_matrix",
        "lanes": [
            {"lane": "a", "matched_files": ["src/s.py"]},
            {"lane": "b", "matched_files": ["src/s.py"]},
        ],
        "reverse_edges": [],
        "max_depth": 1,
    }
    rc, resp = _run_overlap_matrix(binary, json.dumps(alias_req))
    assert rc == 0
    _assert_parity(resp, _oracle_overlap_matrix(alias_req))

    # 8. Invalid JSON.
    rc, resp = _run_overlap_matrix(binary, "{not valid json")
    assert rc == 1
    assert resp["ok"] is False
    assert resp["error_code"] == "INVALID_JSON"
