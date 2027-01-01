"""Graph-traversal, glob-matching, and risk-scoring engine for AST conflict cones.

Extracted from ``ast_conflict_cones.py`` (Strangler-Fig decomposition, Issue #8341)
so the public facade stays well under 800 LOC with 100% backwards compatibility.
"""

from __future__ import annotations

import fnmatch
import re
from collections import defaultdict, deque
from typing import Any


def _match_glob(rel_path: str, pattern: str) -> bool:
    """Match a POSIX relative path against a glob, exact path, or dir prefix."""
    pat = pattern.replace("\\", "/").strip()
    pat = pat.removeprefix("./")
    if not pat:
        return False
    if rel_path == pat:
        return True
    if pat.endswith("/") and rel_path.startswith(pat):
        return True
    if (
        "*" not in pat
        and "?" not in pat
        and "[" not in pat
        and rel_path.startswith(pat + "/")
    ):
        return True
    if "**" in pat:
        regex_parts: list[str] = ["^"]
        i = 0
        n = len(pat)
        while i < n:
            if pat[i : i + 3] == "**/":
                regex_parts.append("(?:.*/)?")
                i += 3
            elif pat[i : i + 2] == "**":
                regex_parts.append(".*")
                i += 2
            elif pat[i] == "*":
                regex_parts.append("[^/]*")
                i += 1
            elif pat[i] == "?":
                regex_parts.append("[^/]")
                i += 1
            else:
                regex_parts.append(re.escape(pat[i]))
                i += 1
        regex_parts.append("$")
        return re.match("".join(regex_parts), rel_path) is not None
    return fnmatch.fnmatch(rel_path, pat)


def _risk_band(score: float) -> str:
    if score >= 80.0:
        return "critical"
    if score >= 55.0:
        return "high"
    if score >= 25.0:
        return "moderate"
    return "low"


def _normalize_lanes(lanes: list[dict[str, Any]]) -> list[tuple[str, list[str]]]:
    normalized: list[tuple[str, list[str]]] = []
    for idx, item in enumerate(lanes):
        if not isinstance(item, dict):
            continue
        name = str(
            item.get("lane")
            or item.get("slot")
            or item.get("name")
            or f"lane-{idx + 1}"
        )
        raw_globs = item.get("owned_globs")
        if raw_globs is None:
            raw_globs = item.get("globs") or []
        globs = [str(g) for g in raw_globs if str(g).strip()]
        normalized.append((name, globs))
    return normalized


def _collect_exported_symbols(
    owned: set[str],
    files_data: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    exported_symbols: list[dict[str, Any]] = []
    for f in sorted(owned):
        finfo = files_data[f]
        sym_kind_map = {s["name"]: s["kind"] for s in finfo["symbols"]}
        for sym_name in finfo["exports"]:
            exported_symbols.append(
                {
                    "file": f,
                    "symbol": sym_name,
                    "kind": sym_kind_map.get(sym_name, "export"),
                    "language": finfo["language"],
                }
            )
    return exported_symbols


def compute_cones_from_native(
    *,
    norm_lanes: list[tuple[str, list[str]]],
    lane_files: dict[str, set[str]],
    files_data: dict[str, dict[str, Any]],
    native_result: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], float, str, bool]:
    """Normalize a verified Blood S0 ``conflict_cones`` response into report fields."""
    direct_glob_overlaps = native_result["direct_glob_overlaps"]
    global_edges = native_result["cross_lane_symbol_edges"]
    conflict_pairs = native_result["conflict_pairs"]
    raw_cones_by_name = {
        c.get("lane"): c for c in native_result["cones"] if isinstance(c, dict)
    }
    cones: list[dict[str, Any]] = []
    for lane_name, globs in norm_lanes:
        owned = lane_files[lane_name]
        nc = raw_cones_by_name.get(lane_name, {})
        score = round(float(nc.get("risk_score", 0.0)), 2)
        cones.append(
            {
                "lane": lane_name,
                "owned_globs": globs,
                "matched_files": sorted(owned),
                "exported_symbols": _collect_exported_symbols(owned, files_data),
                "imported_by_files": list(nc.get("imported_by_files", [])),
                "transitive_cone_files": list(nc.get("transitive_cone_files", [])),
                "cross_lane_symbol_edges": list(nc.get("cross_lane_symbol_edges", [])),
                "risk_score": score,
                "risk_band": nc.get("risk_band", _risk_band(score)),
                "recommended_split_or_facade": nc.get(
                    "recommended_split_or_facade",
                    "Disjoint: safe for parallel dispatch",
                ),
            }
        )
    max_risk = round(
        float(
            native_result.get(
                "max_risk_score",
                max((c["risk_score"] for c in cones), default=0.0),
            )
        ),
        2,
    )
    overall_band = native_result.get("overall_risk_band", _risk_band(max_risk))
    safe = bool(
        native_result.get(
            "safe_for_parallel_dispatch",
            len(direct_glob_overlaps) == 0 and len(global_edges) == 0,
        )
    )
    return (
        direct_glob_overlaps,
        global_edges,
        conflict_pairs,
        cones,
        max_risk,
        overall_band,
        safe,
    )


def compute_cones_python(
    *,
    norm_lanes: list[tuple[str, list[str]]],
    lane_files: dict[str, set[str]],
    file_to_lanes: dict[str, list[str]],
    files_data: dict[str, dict[str, Any]],
    reverse_edges: dict[str, list[dict[str, Any]]],
    max_depth: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], float, str, bool]:
    """Reference pure-Python BFS reverse-dependency conflict cone analyzer."""
    direct_glob_overlaps: list[dict[str, Any]] = [
        {"file": f, "lanes": sorted(set(owners))}
        for f, owners in sorted(file_to_lanes.items())
        if len(set(owners)) >= 2
    ]

    global_edges: list[dict[str, Any]] = []
    seen_global_edge_keys: set[tuple[str, str, str, str, int]] = set()
    lane_cones_raw: dict[str, dict[str, Any]] = {}

    for lane_name, globs in norm_lanes:
        owned = lane_files[lane_name]
        visited_depth: dict[str, int] = {}
        queue: deque[tuple[str, int, str, list[str], str]] = deque()

        for f in sorted(owned):
            for rev in reverse_edges.get(f, []):
                src = rev["source_file"]
                if src in owned:
                    continue
                if src not in visited_depth or visited_depth[src] > 1:
                    visited_depth[src] = 1
                    queue.append((src, 1, f, list(rev["symbols"]), rev["edge_type"]))

        imported_by: set[str] = set()
        transitive_cone: set[str] = set()
        lane_outgoing_edges: list[dict[str, Any]] = []

        while queue:
            curr, depth, origin_file, syms, etype = queue.popleft()
            imported_by.add(curr)
            transitive_cone.add(curr)

            for other_lane in file_to_lanes.get(curr, []):
                if other_lane == lane_name:
                    continue
                key = (lane_name, other_lane, curr, origin_file, depth)
                edge = {
                    "from_lane": lane_name,
                    "to_lane": other_lane,
                    "source_file": curr,
                    "target_file": origin_file,
                    "symbols": sorted(set(syms)),
                    "edge_type": etype if depth == 1 else f"transitive_{etype}",
                    "depth": depth,
                }
                lane_outgoing_edges.append(edge)
                if key not in seen_global_edge_keys:
                    seen_global_edge_keys.add(key)
                    global_edges.append(edge)

            if depth < max_depth:
                for rev in reverse_edges.get(curr, []):
                    nxt = rev["source_file"]
                    if nxt in owned:
                        continue
                    next_depth = depth + 1
                    if nxt not in visited_depth or visited_depth[nxt] > next_depth:
                        visited_depth[nxt] = next_depth
                        queue.append((nxt, next_depth, origin_file, syms, etype))

        lane_cones_raw[lane_name] = {
            "lane": lane_name,
            "owned_globs": globs,
            "matched_files": sorted(owned),
            "exported_symbols": _collect_exported_symbols(owned, files_data),
            "imported_by_files": sorted(imported_by),
            "transitive_cone_files": sorted(transitive_cone),
            "outgoing_edges": lane_outgoing_edges,
        }

    cones: list[dict[str, Any]] = []
    pair_map: dict[tuple[str, str], dict[str, Any]] = {}

    for ov in direct_glob_overlaps:
        owners = ov["lanes"]
        for i in range(len(owners)):
            for j in range(i + 1, len(owners)):
                pair_key = (owners[i], owners[j])
                p = pair_map.setdefault(
                    pair_key,
                    {
                        "lane_a": owners[i],
                        "lane_b": owners[j],
                        "direct_overlaps": [],
                        "symbol_edges": [],
                        "max_depth_seen": 0,
                        "risk_score": 0.0,
                    },
                )
                p["direct_overlaps"].append(ov["file"])

    for edge in global_edges:
        pair_key = tuple(sorted((edge["from_lane"], edge["to_lane"])))
        p = pair_map.setdefault(
            pair_key,  # type: ignore[arg-type]
            {
                "lane_a": pair_key[0],
                "lane_b": pair_key[1],
                "direct_overlaps": [],
                "symbol_edges": [],
                "max_depth_seen": 0,
                "risk_score": 0.0,
            },
        )
        p["symbol_edges"].append(edge)
        p["max_depth_seen"] = max(p["max_depth_seen"], edge["depth"])

    for p in pair_map.values():
        score = 50.0 * len(p["direct_overlaps"])
        for e in p["symbol_edges"]:
            if e["depth"] == 1:
                score += 25.0 + 3.0 * min(len(e["symbols"]), 5)
            else:
                score += 15.0 / max(e["depth"], 1)
        p["risk_score"] = round(min(100.0, score), 2)

    for lane_name, _globs in norm_lanes:
        raw = lane_cones_raw[lane_name]
        lane_overlaps = [
            ov["file"] for ov in direct_glob_overlaps if lane_name in ov["lanes"]
        ]
        lane_edges = [
            e
            for e in global_edges
            if e["from_lane"] == lane_name or e["to_lane"] == lane_name
        ]

        score = 50.0 * len(lane_overlaps)
        for e in lane_edges:
            if e["depth"] == 1:
                score += 25.0 + 3.0 * min(len(e["symbols"]), 5)
            else:
                score += 15.0 / max(e["depth"], 1)
        if score > 0.0 and raw["imported_by_files"]:
            score += min(10.0, 0.5 * len(raw["imported_by_files"]))
        score = round(min(100.0, score), 2)

        if lane_overlaps:
            rec = (
                f"Split overlapping files {lane_overlaps[:3]} into disjoint lane globs "
                f"or merge coupled lanes"
            )
        elif lane_edges:
            d1_edges = [e for e in lane_edges if e["depth"] == 1]
            if d1_edges:
                top = d1_edges[0]
                syms_preview = top["symbols"][:4] or ["<module>"]
                rec = (
                    f"Freeze compatibility facade on {top['target_file']} for symbols "
                    f"{syms_preview} or sequence {top['from_lane']} before {top['to_lane']}"
                )
            else:
                top = lane_edges[0]
                rec = (
                    f"Sequence {top['from_lane']} before {top['to_lane']} or stabilize "
                    f"transitive contract between {top['target_file']} and {top['source_file']}"
                )
        else:
            rec = "Disjoint: safe for parallel dispatch"

        cones.append(
            {
                "lane": lane_name,
                "owned_globs": raw["owned_globs"],
                "matched_files": raw["matched_files"],
                "exported_symbols": raw["exported_symbols"],
                "imported_by_files": raw["imported_by_files"],
                "transitive_cone_files": raw["transitive_cone_files"],
                "cross_lane_symbol_edges": lane_edges,
                "risk_score": score,
                "risk_band": _risk_band(score),
                "recommended_split_or_facade": rec,
            }
        )

    conflict_pairs = sorted(
        pair_map.values(),
        key=lambda p: (-p["risk_score"], p["lane_a"], p["lane_b"]),
    )
    max_risk = max((c["risk_score"] for c in cones), default=0.0)
    overall_band = _risk_band(max_risk)
    safe = len(direct_glob_overlaps) == 0 and len(global_edges) == 0
    return (
        direct_glob_overlaps,
        global_edges,
        conflict_pairs,
        cones,
        max_risk,
        overall_band,
        safe,
    )


def build_symbol_graph_edges(
    files_data: dict[str, dict[str, Any]],
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
    """Refine Go imports and build merged forward/reverse adjacency maps."""
    for info in files_data.values():
        if info["language"] != "go":
            continue
        refined: list[dict[str, Any]] = []
        for imp in info["imports"]:
            tgt = imp["target_file"]
            tgt_exports = set(files_data.get(tgt, {}).get("exports", []))
            if imp["symbols"] and tgt_exports:
                matched = sorted(set(imp["symbols"]) & tgt_exports)
                if matched:
                    refined.append({**imp, "symbols": matched})
            else:
                refined.append(imp)
        info["imports"] = refined

    forward_edges: dict[str, list[dict[str, Any]]] = defaultdict(list)
    reverse_edges: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for src, info in files_data.items():
        merged_by_tgt: dict[str, dict[str, Any]] = {}
        for imp in info["imports"]:
            tgt = imp["target_file"]
            if tgt not in files_data or tgt == src:
                continue
            entry = merged_by_tgt.get(tgt)
            if entry is None:
                merged_by_tgt[tgt] = {
                    "target_file": tgt,
                    "symbols": set(imp["symbols"]),
                    "edge_type": imp["import_type"],
                }
            else:
                entry["symbols"].update(imp["symbols"])
        for tgt, entry in sorted(merged_by_tgt.items()):
            syms = sorted(entry["symbols"])
            forward_edges[src].append(
                {
                    "target_file": tgt,
                    "symbols": syms,
                    "edge_type": entry["edge_type"],
                }
            )
            reverse_edges[tgt].append(
                {
                    "source_file": src,
                    "symbols": syms,
                    "edge_type": entry["edge_type"],
                }
            )

    return dict(forward_edges), dict(reverse_edges)


__all__ = [
    "_match_glob",
    "_normalize_lanes",
    "_risk_band",
    "build_symbol_graph_edges",
    "compute_cones_from_native",
    "compute_cones_python",
]
