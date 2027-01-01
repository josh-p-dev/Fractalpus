"""Polyglot symbol-level AST conflict cone predictor (Issue #2079, Strangler-Fig #8341).

Public facade (<800 LOC) backed by cohesive private submodules:
- ``_conflict_cone_extractors_core.py``: file walker + Python/TS/JS/Rust/Go extractors
- ``_conflict_cone_extractors_polyglot.py``: GDScript/TSCN/Blood extractors
- ``_conflict_cone_analyzer.py``: glob matching, BFS conflict cones, risk scoring
- ``_conflict_cone_native_ipc.py``: mtime+SHA-256 edge cache & Pure-Blood IPC bridge
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import threading
import time
from collections import Counter, defaultdict, deque
from pathlib import Path
from typing import Any

from fractalpus.architect._conflict_cone_analyzer import (
    _match_glob,
    _normalize_lanes,
    _risk_band,
    build_symbol_graph_edges,
    compute_cones_from_native,
    compute_cones_python,
)
from fractalpus.architect._conflict_cone_extractors_core import (
    _EFFECTIVE_EXT_TO_LANG,
    _EFFECTIVE_SKIP_DIRS,
    _build_go_dir_index,
    _build_python_module_index,
    _extract_go_file,
    _extract_python_fallback,
    _extract_python_file,
    _extract_python_imports_fast,
    _extract_rust_file,
    _extract_ts_js_file,
    _is_test_file,
    _read_bounded_text,
    _resolve_go_import_dir,
    _resolve_python_module,
    _resolve_rust_path,
    _resolve_ts_import,
    _walk_source_files,
    _walk_source_files_with_stats,
)
from fractalpus.architect._conflict_cone_extractors_polyglot import (
    _build_blood_symbol_index,
    _build_gd_class_index,
    _detect_godot_roots,
    _extract_blood_file,
    _extract_gdscript_file,
    _extract_tscn_file,
    _resolve_blood_module_path,
    _resolve_res_path,
)
from fractalpus.architect._conflict_cone_native_ipc import (
    IncrementalEdgeCache,
    _invoke_conflict_cone_s0,
    build_incremental_edge_cache_key,
    compute_file_sha256,
    find_transitive_overlaps_ipc,
    find_transitive_overlaps_python,
    resolve_conflict_cone_s0_binary,
    shatter_disjoint_waves_ipc,
    shatter_disjoint_waves_python,
)
from fractalpus.architect.contention_radar import (
    EXT_TO_LANG,
    MAX_FILE_BYTES,
    SCHEMA_VERSION,
    SKIP_DIRS,
    TEST_DIRS,
    TEST_FILE_PATTERNS,
)
from fractalpus.native_cutover.blood_s0_fastpath import (
    load_ops_cache_json,
    save_ops_cache_json,
)

_GRAPH_CACHE_LOCK = threading.Lock()
_GRAPH_MEM_CACHE: dict[str, tuple[str, dict[str, Any]]] = {}
_GRAPH_CACHE_FILENAME = "ast_conflict_cones_graph_cache.json"
_MISNAMED_GLOB_KEYS: tuple[str, ...] = ("files", "paths", "globs")


# ---------------------------------------------------------------------------
# DecisionEffectV1 telemetry helper (fail-open, respects FRACTALPUS_OPS_DIR)
# ---------------------------------------------------------------------------


def _emit_architect_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if detail and detail.get("dry_run"):
        return None
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR")
    if env_ops:
        eff_ops: Path | str = env_ops
    elif ops_dir is not None and Path(ops_dir).is_dir():
        eff_ops = ops_dir
    else:
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:  # noqa: BLE001
        return None
    organ_id = "fractalpus.architect.ast_conflict_cones"
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0 if effective else 1,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"architect:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# Public API 1: build_symbol_graph
# ---------------------------------------------------------------------------


def build_symbol_graph(
    repo_path: str | Path,
    *,
    exclude_tests: bool = True,
    focus_files: set[str] | None = None,
    max_depth: int = 3,
    _walked: list[tuple[str, Path, str]] | None = None,
    _file_stats: dict[str, tuple[int, int]] | None = None,
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Extract polyglot symbol definitions and import/usage edges for a repo.

    Uses incremental per-file mtime+size caching (plus SHA-256 tree signatures)
    and 2-stage demand-driven AST parsing when ``focus_files`` is provided.
    """
    t0 = time.perf_counter()
    root = Path(repo_path).resolve()
    if _walked is not None:
        walked = _walked
        file_stats = _file_stats
    else:
        walked, file_stats = _walk_source_files_with_stats(root, exclude_tests=exclude_tests)
    if file_stats is None:
        file_stats = {}
        for rel, abs_p, _lang in walked:
            try:
                st = os.stat(abs_p)
                file_stats[rel] = (st.st_mtime_ns, st.st_size)
            except OSError:
                file_stats[rel] = (-1, -1)

    focus_sig = ",".join(sorted(focus_files)) if focus_files is not None else "*"
    cache_key = f"{root}|{SCHEMA_VERSION}|{int(exclude_tests)}|{focus_sig}|{max_depth}"
    tree_hasher = hashlib.sha256()
    for rel, _abs_p, lang in walked:
        mtime_ns, size = file_stats.get(rel, (-1, -1))
        if mtime_ns < 0:
            tree_hasher.update(f"{rel}\0{lang}\0missing\n".encode("utf-8", errors="replace"))
        else:
            tree_hasher.update(f"{rel}\0{lang}\0{mtime_ns}\0{size}\n".encode("utf-8", errors="replace"))
    tree_sig = tree_hasher.hexdigest()[:24]

    with _GRAPH_CACHE_LOCK:
        mem_hit = _GRAPH_MEM_CACHE.get(cache_key)
    if mem_hit is not None and mem_hit[0] == tree_sig:
        cached = dict(mem_hit[1])
        cached["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
        return cached

    disk_cache = load_ops_cache_json(root, _GRAPH_CACHE_FILENAME)
    if (
        isinstance(disk_cache, dict)
        and disk_cache.get("cache_key") == cache_key
        and disk_cache.get("tree_sig") == tree_sig
        and isinstance(disk_cache.get("graph"), dict)
    ):
        graph_payload = dict(disk_cache["graph"])
        with _GRAPH_CACHE_LOCK:
            _GRAPH_MEM_CACHE[cache_key] = (tree_sig, graph_payload)
        out = dict(graph_payload)
        out["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
        return out

    cached_file_entries: dict[str, dict[str, Any]] = {}
    if isinstance(disk_cache, dict) and isinstance(disk_cache.get("file_entries"), dict):
        cached_file_entries = disk_cache["file_entries"]

    file_set = {rel for rel, _, _ in walked}
    py_index = _build_python_module_index(file_set)
    go_dirs = _build_go_dir_index(file_set)
    has_gd = any(lang == "gdscript" for _, _, lang in walked)
    has_blood = any(lang == "blood" for _, _, lang in walked)
    godot_roots = _detect_godot_roots(root) if has_gd else []

    pre_read_texts: dict[str, str] = {}
    if has_gd or has_blood:
        for rel, abs_p, lang in walked:
            if (has_gd and lang == "gdscript") or (has_blood and lang == "blood"):
                mtime_ns, size = file_stats[rel]
                ce = cached_file_entries.get(rel)
                if (
                    isinstance(ce, dict)
                    and ce.get("mtime_ns") == mtime_ns
                    and ce.get("size") == size
                    and ce.get("lang") == lang
                    and isinstance(ce.get("info"), dict)
                ):
                    continue
                pre_read_texts[rel] = _read_bounded_text(abs_p)

    gd_class_index = _build_gd_class_index(pre_read_texts) if (has_gd and pre_read_texts) else {}
    blood_symbol_index = _build_blood_symbol_index(pre_read_texts) if (has_blood and pre_read_texts) else {}

    files_data: dict[str, dict[str, Any]] = {}
    lang_counts: Counter[str] = Counter()
    py_texts: dict[str, str] = {}
    py_abs_paths: dict[str, Path] = {}
    new_file_entries: dict[str, dict[str, Any]] = {}

    for rel, abs_p, lang in walked:
        lang_counts[lang] += 1
        mtime_ns, size = file_stats[rel]
        ce = cached_file_entries.get(rel)
        need_full_py = lang == "python" and focus_files is None
        if (
            isinstance(ce, dict)
            and ce.get("mtime_ns") == mtime_ns
            and ce.get("size") == size
            and ce.get("lang") == lang
            and isinstance(ce.get("info"), dict)
            and (not need_full_py or bool(ce.get("full")))
        ):
            files_data[rel] = ce["info"]
            new_file_entries[rel] = ce
            if lang == "python":
                py_abs_paths[rel] = abs_p
            continue

        text = pre_read_texts.get(rel)
        if text is None:
            text = _read_bounded_text(abs_p)
        is_full = True
        if lang == "python":
            py_abs_paths[rel] = abs_p
            if focus_files is not None:
                py_texts[rel] = text
                info = _extract_python_imports_fast(rel, text, py_index)
                is_full = False
            else:
                info = _extract_python_file(rel, text, py_index)
        elif lang in ("typescript", "javascript"):
            info = _extract_ts_js_file(rel, text, lang, file_set)
        elif lang == "rust":
            info = _extract_rust_file(rel, text, file_set)
        elif lang == "go":
            info = _extract_go_file(rel, text, go_dirs)
        elif lang == "gdscript":
            if rel.endswith(".tscn"):
                info = _extract_tscn_file(rel, text, file_set, godot_roots)
            else:
                info = _extract_gdscript_file(rel, text, file_set, godot_roots, gd_class_index)
        elif lang == "blood":
            info = _extract_blood_file(rel, text, file_set, blood_symbol_index)
        else:
            continue
        files_data[rel] = info
        new_file_entries[rel] = {
            "mtime_ns": mtime_ns,
            "size": size,
            "lang": lang,
            "full": is_full,
            "info": info,
        }

    # Stage 2: demand-driven full ast.parse on focus_files (+ reverse-cone module imports)
    if focus_files is not None and py_abs_paths:
        rev_adj: dict[str, set[str]] = defaultdict(set)
        for src, info in files_data.items():
            for imp in info["imports"]:
                tgt = imp["target_file"]
                if tgt in files_data and tgt != src:
                    rev_adj[tgt].add(src)

        ast_targets: set[str] = {f for f in focus_files if f in files_data}
        rev_visited: dict[str, int] = {f: 0 for f in ast_targets}
        q: deque[tuple[str, int]] = deque((f, 0) for f in ast_targets)
        while q:
            curr, depth = q.popleft()
            if depth >= max_depth:
                continue
            for nxt in rev_adj.get(curr, ()):
                if nxt not in rev_visited:
                    rev_visited[nxt] = depth + 1
                    q.append((nxt, depth + 1))
                    nxt_info = files_data.get(nxt)
                    if nxt_info and any(
                        imp["import_type"] in ("module_import", "submodule_import")
                        and imp["target_file"] == curr
                        for imp in nxt_info["imports"]
                    ):
                        ast_targets.add(nxt)

        for rel in ast_targets:
            ce = new_file_entries.get(rel)
            if isinstance(ce, dict) and ce.get("full") is True:
                continue
            text = py_texts.get(rel)
            if text is None and rel in py_abs_paths:
                text = _read_bounded_text(py_abs_paths[rel])
            if text is not None:
                full_info = _extract_python_file(rel, text, py_index)
                files_data[rel] = full_info
                mtime_ns, size = file_stats[rel]
                new_file_entries[rel] = {
                    "mtime_ns": mtime_ns,
                    "size": size,
                    "lang": "python",
                    "full": True,
                    "info": full_info,
                }

    forward_edges, reverse_edges = build_symbol_graph_edges(files_data)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    if emit_ledger and _walked is None:
        focus_label = len(focus_files) if focus_files is not None else "all"
        _emit_architect_decision_effect(
            action="build_symbol_graph",
            consumer_id="fractalpus.architect.ast_conflict_cones.analyze_conflict_cones",
            activation_mechanism="fractalpus.architect.ast_conflict_cones:build_symbol_graph",
            before=f"unindexed_repo:focus={focus_label}",
            after=(
                f"symbol_graph_built:files={len(files_data)},"
                f"fwd_edges={len(forward_edges)},rev_edges={len(reverse_edges)}"
            ),
            receipt_id=f"symbol_graph:{root.name}:files={len(files_data)}",
            effective=True,
            ops_dir=root / ".ops",
            detail={
                "files_indexed": len(files_data),
                "forward_edge_sources": len(forward_edges),
                "reverse_edge_targets": len(reverse_edges),
                "languages": dict(sorted(lang_counts.items())),
            },
        )

    result_graph = {
        "schema_version": SCHEMA_VERSION,
        "repo_root": str(root),
        "elapsed_ms": elapsed_ms,
        "files_indexed": len(files_data),
        "languages": dict(sorted(lang_counts.items())),
        "files": files_data,
        "forward_edges": forward_edges,
        "reverse_edges": reverse_edges,
    }
    with _GRAPH_CACHE_LOCK:
        _GRAPH_MEM_CACHE[cache_key] = (tree_sig, result_graph)
    save_ops_cache_json(
        root,
        _GRAPH_CACHE_FILENAME,
        {
            "cache_key": cache_key,
            "tree_sig": tree_sig,
            "graph": result_graph,
            "file_entries": new_file_entries,
        },
    )
    return result_graph


# ---------------------------------------------------------------------------
# Public API 2: analyze_conflict_cones
# ---------------------------------------------------------------------------


def analyze_conflict_cones(
    repo_path: str | Path,
    lanes: list[dict[str, Any]],
    *,
    exclude_tests: bool = True,
    max_depth: int = 3,
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Compute per-lane transitive AST conflict cones and cross-lane edges."""
    t0 = time.perf_counter()
    root = Path(repo_path).resolve()
    walked, file_stats = _walk_source_files_with_stats(root, exclude_tests=exclude_tests)
    all_walked_files = [rel for rel, _, _ in walked]

    norm_lanes = _normalize_lanes(lanes)
    lane_files: dict[str, set[str]] = {}
    file_to_lanes: dict[str, list[str]] = defaultdict(list)
    focus_files: set[str] = set()

    for lane_name, globs in norm_lanes:
        matched = {f for f in all_walked_files if any(_match_glob(f, g) for g in globs)}
        lane_files[lane_name] = matched
        focus_files.update(matched)
        for f in matched:
            file_to_lanes[f].append(lane_name)

    graph = build_symbol_graph(
        root,
        exclude_tests=exclude_tests,
        focus_files=focus_files,
        max_depth=max_depth,
        _walked=walked,
        _file_stats=file_stats,
        emit_ledger=False,
    )
    files_data: dict[str, dict[str, Any]] = graph["files"]
    reverse_edges: dict[str, list[dict[str, Any]]] = graph["reverse_edges"]

    native_result: dict[str, Any] | None = None
    if os.environ.get("FRACTALPUS_CONFLICT_CONE_S0_DISABLE") != "1":
        native_lanes = [
            {"lane": lane_name, "files": sorted(lane_files[lane_name])}
            for lane_name, _globs in norm_lanes
        ]
        native_reverse_edges = [
            {
                "target_file": target_file,
                "source_file": rev["source_file"],
                "symbols": list(rev.get("symbols", [])),
                "edge_type": rev.get("edge_type", "import"),
            }
            for target_file, revs in sorted(reverse_edges.items())
            for rev in revs
        ]
        native_result = _invoke_conflict_cone_s0(
            {
                "op": "conflict_cones",
                "lanes": native_lanes,
                "reverse_edges": native_reverse_edges,
                "max_depth": max_depth,
            },
            repo_root=root,
        )

    if (
        native_result is not None
        and native_result.get("ok") is True
        and isinstance(native_result.get("direct_glob_overlaps"), list)
        and isinstance(native_result.get("cross_lane_symbol_edges"), list)
        and isinstance(native_result.get("conflict_pairs"), list)
        and isinstance(native_result.get("cones"), list)
    ):
        (
            direct_glob_overlaps,
            global_edges,
            conflict_pairs,
            cones,
            max_risk,
            overall_band,
            safe,
        ) = compute_cones_from_native(
            norm_lanes=norm_lanes,
            lane_files=lane_files,
            files_data=files_data,
            native_result=native_result,
        )
    else:
        (
            direct_glob_overlaps,
            global_edges,
            conflict_pairs,
            cones,
            max_risk,
            overall_band,
            safe,
        ) = compute_cones_python(
            norm_lanes=norm_lanes,
            lane_files=lane_files,
            file_to_lanes=file_to_lanes,
            files_data=files_data,
            reverse_edges=reverse_edges,
            max_depth=max_depth,
        )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    if safe:
        summary = (
            f"Safe for parallel dispatch: {len(cones)} lanes analyzed across "
            f"{graph['files_indexed']} files with 0 glob overlaps and 0 cross-lane symbol edges."
        )
    else:
        summary = (
            f"Conflict risk={overall_band.upper()} (max={max_risk}): "
            f"{len(direct_glob_overlaps)} direct glob overlap(s), "
            f"{len(global_edges)} cross-lane symbol edge(s) across {len(cones)} lanes."
        )

    if emit_ledger:
        _emit_architect_decision_effect(
            action="analyze_conflict_cones",
            consumer_id="org_bus.pre_dispatch_safety_gate",
            activation_mechanism="fractalpus.architect.ast_conflict_cones:analyze_conflict_cones",
            before=f"unchecked_lanes:count={len(cones)}",
            after=(
                f"cones_analyzed:safe={safe},risk={overall_band},"
                f"max_risk={max_risk},overlaps={len(direct_glob_overlaps)},edges={len(global_edges)}"
            ),
            receipt_id=f"conflict_cones:{root.name}:lanes={len(cones)}:risk={max_risk}",
            effective=True,
            ops_dir=root / ".ops",
            detail={
                "lanes_analyzed": len(cones),
                "files_indexed": graph["files_indexed"],
                "direct_glob_overlaps": len(direct_glob_overlaps),
                "cross_lane_symbol_edges": len(global_edges),
                "max_risk_score": max_risk,
                "overall_risk_band": overall_band,
                "safe_for_parallel_dispatch": safe,
            },
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "repo_root": graph["repo_root"],
        "elapsed_ms": elapsed_ms,
        "files_indexed": graph["files_indexed"],
        "languages": graph["languages"],
        "lanes_analyzed": len(cones),
        "direct_glob_overlaps": direct_glob_overlaps,
        "cross_lane_symbol_edges": global_edges,
        "conflict_pairs": conflict_pairs,
        "max_risk_score": max_risk,
        "overall_risk_band": overall_band,
        "safe_for_parallel_dispatch": safe,
        "cones": cones,
        "summary": summary,
    }


compute_conflict_cones = analyze_conflict_cones


# ---------------------------------------------------------------------------
# Public API 3: Formatter & CLI
# ---------------------------------------------------------------------------


def format_conflict_cones_summary(report: dict[str, Any]) -> str:
    """Format a human-readable summary of the AST conflict cone report."""
    lines = [
        f"AST Conflict Cones ({report['files_indexed']} files, {report['elapsed_ms']} ms)",
        (
            f"  Status: {'SAFE' if report['safe_for_parallel_dispatch'] else 'CONFLICT'} "
            f"| Risk: {report['overall_risk_band'].upper()} ({report['max_risk_score']})"
        ),
        (
            f"  Direct overlaps: {len(report['direct_glob_overlaps'])} "
            f"| Cross-lane symbol edges: {len(report['cross_lane_symbol_edges'])}"
        ),
    ]
    for cone in report.get("cones", []):
        lines.append(
            f"  - Lane [{cone['lane']}]: files={len(cone['matched_files'])}, "
            f"exports={len(cone['exported_symbols'])}, "
            f"cone={len(cone['transitive_cone_files'])}, "
            f"risk={cone['risk_score']} ({cone['risk_band']})"
        )
        lines.append(f"      -> {cone['recommended_split_or_facade']}")
    return "\n".join(lines)


def _load_lanes_arg(raw_arg: str) -> list[dict[str, Any]]:
    """Parse --lanes from inline JSON or a JSON file path."""
    text = raw_arg.strip()
    data = json.loads(text) if text.startswith(("[", "{")) else json.loads(Path(text).read_text(encoding="utf-8"))
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        if isinstance(data.get("lanes"), list):
            return data["lanes"]
        if isinstance(data.get("conversations"), list):
            return data["conversations"]
    raise ValueError(
        "Lanes JSON must be a list of lane objects, or a dict with 'lanes' or 'conversations'."
    )


def _validate_lanes_schema(lanes: list[dict[str, Any]]) -> str | None:
    """Validate lane dicts for misnamed glob keys (e.g. 'files', 'paths', 'globs')."""
    for idx, item in enumerate(lanes):
        if not isinstance(item, dict):
            continue
        slot = str(item.get("lane") or item.get("slot") or item.get("name") or f"lane-{idx + 1}")
        for bad_key in _MISNAMED_GLOB_KEYS:
            if bad_key in item:
                return f"Invalid lane '{slot}': unknown key '{bad_key}' — use 'owned_globs' instead."
    return None


def _auto_discover_lanes(repo_root: Path, *, exclude_tests: bool = True) -> list[dict[str, Any]]:
    """Auto-discover conflict-cone lanes from top-level source directories."""
    walked = _walk_source_files(repo_root, exclude_tests=exclude_tests)
    top_dirs: list[str] = []
    seen: set[str] = set()
    has_root_files = False
    for rel, _abs_p, _lang in walked:
        if "/" in rel:
            top = rel.split("/", 1)[0]
            if top and top not in seen and top not in _EFFECTIVE_SKIP_DIRS:
                seen.add(top)
                top_dirs.append(top)
        else:
            has_root_files = True

    top_dirs.sort()
    lanes: list[dict[str, Any]] = [
        {"lane": dirname, "owned_globs": [f"{dirname}/**"]}
        for dirname in top_dirs
    ]
    if not lanes and has_root_files:
        lanes.append({"lane": "root", "owned_globs": ["*"]})
    return lanes


def main(argv: list[str] | None = None, prog: str | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog=prog or "python -m fractalpus.architect.ast_conflict_cones",
        description="Polyglot symbol-level AST conflict cone predictor.",
    )
    parser.add_argument("target", nargs="?", default=None, help="Repository root path (default: .)")
    parser.add_argument("--repo", default=None, help="Repository root path (default: .)")
    parser.add_argument("--lanes", required=False, default=None, help="Inline JSON or path to JSON file defining lanes/conversations. If omitted, lanes are auto-discovered.")
    parser.add_argument("--max-depth", type=int, default=3, help="Maximum transitive reverse-dependency depth (default: 3).")
    parser.add_argument("--include-tests", action="store_true", help="Include test directories and test files in the symbol graph.")
    parser.add_argument("--allow-empty-lanes", action="store_true", help="Allow non-read-only lanes whose owned_globs match 0 files.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit full JSON report to stdout.")
    parser.add_argument("--fail-on-risk", type=float, default=None, help="Exit with code 2 if max_risk_score >= threshold or direct overlaps exist.")
    args = parser.parse_args(argv)

    repo_arg = args.target if args.target is not None else (args.repo if args.repo is not None else ".")
    repo_root = Path(repo_arg).expanduser().resolve()

    if args.lanes is not None:
        lane_source = "explicit"
        try:
            lanes = _load_lanes_arg(args.lanes)
        except Exception as exc:  # noqa: BLE001
            print(f"error: invalid --lanes input: {exc}", file=sys.stderr)
            return 1

        schema_err = _validate_lanes_schema(lanes)
        if schema_err is not None:
            print(f"error: {schema_err}", file=sys.stderr)
            return 2
    else:
        lane_source = "auto_discovered"
        lanes = _auto_discover_lanes(repo_root, exclude_tests=not args.include_tests)

    report = analyze_conflict_cones(
        repo_root,
        lanes,
        exclude_tests=not args.include_tests,
        max_depth=max(1, args.max_depth),
    )
    report["lane_source"] = lane_source

    if lane_source == "explicit" and not args.allow_empty_lanes:
        read_only_by_slot: dict[str, bool] = {}
        for idx, item in enumerate(lanes):
            if not isinstance(item, dict):
                continue
            slot = str(item.get("lane") or item.get("slot") or item.get("name") or f"lane-{idx + 1}")
            read_only_by_slot[slot] = bool(item.get("read_only"))
        for cone in report.get("cones", []):
            slot = str(cone.get("lane") or "")
            if read_only_by_slot.get(slot, False):
                continue
            if not cone.get("matched_files"):
                print(
                    f"error: Lane '{slot}' matched 0 files for owned_globs={cone.get('owned_globs', [])} "
                    "(pass --allow-empty-lanes if creating brand-new files).",
                    file=sys.stderr,
                )
                return 2

    print(json.dumps(report, indent=2) if args.as_json else format_conflict_cones_summary(report))
    if args.fail_on_risk is not None and (report["max_risk_score"] >= args.fail_on_risk or report["direct_glob_overlaps"]):
        return 2
    return 0


__all__ = [
    "EXT_TO_LANG",
    "MAX_FILE_BYTES",
    "SCHEMA_VERSION",
    "SKIP_DIRS",
    "TEST_DIRS",
    "TEST_FILE_PATTERNS",
    "_EFFECTIVE_EXT_TO_LANG",
    "_EFFECTIVE_SKIP_DIRS",
    "_GRAPH_CACHE_FILENAME",
    "_GRAPH_CACHE_LOCK",
    "_GRAPH_MEM_CACHE",
    "IncrementalEdgeCache",
    "_auto_discover_lanes",
    "_build_blood_symbol_index",
    "_build_gd_class_index",
    "_build_go_dir_index",
    "_build_python_module_index",
    "_detect_godot_roots",
    "_emit_architect_decision_effect",
    "_extract_blood_file",
    "_extract_gdscript_file",
    "_extract_go_file",
    "_extract_python_fallback",
    "_extract_python_file",
    "_extract_python_imports_fast",
    "_extract_rust_file",
    "_extract_ts_js_file",
    "_extract_tscn_file",
    "_invoke_conflict_cone_s0",
    "_is_test_file",
    "_load_lanes_arg",
    "_match_glob",
    "_normalize_lanes",
    "_read_bounded_text",
    "_resolve_blood_module_path",
    "_resolve_go_import_dir",
    "_resolve_python_module",
    "_resolve_res_path",
    "_resolve_rust_path",
    "_resolve_ts_import",
    "_risk_band",
    "_validate_lanes_schema",
    "_walk_source_files",
    "_walk_source_files_with_stats",
    "analyze_conflict_cones",
    "build_incremental_edge_cache_key",
    "build_symbol_graph",
    "compute_conflict_cones",
    "compute_file_sha256",
    "find_transitive_overlaps_ipc",
    "find_transitive_overlaps_python",
    "format_conflict_cones_summary",
    "main",
    "resolve_conflict_cone_s0_binary",
    "shatter_disjoint_waves_ipc",
    "shatter_disjoint_waves_python",
]

if __name__ == "__main__":
    raise SystemExit(main())
