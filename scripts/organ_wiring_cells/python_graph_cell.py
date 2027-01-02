"""Layer 2 cell: Python import/consumption graph builder and multiprocessing worker."""

from __future__ import annotations

import ast
import os
import pickle
import sys
from collections import defaultdict, deque
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

from .consumption_analysis_cell import (
    _consumed_symbols_for_target,
    _consumer_uses_target,
    _extract_consumed_symbols_map,
    _extract_import_alias_map,
)
from .exemptions_cell import parse_active_hooks_from_json
from .policy_constants_cell import (
    _EXCLUDED_PYTHON_DIRS,
    _KNOWN_LIVE_ENTRYPOINTS,
    _build_import_mention_index,
    _collect_binding_refs,
    _declares_cell_registration,
    _extract_dynamic_hook_edges,
    _extract_facade_getter_call_attrs,
    _extract_facade_getters,
    _extract_reexport_map,
    _extract_runtime_import_bindings,
    _is_autonomic_organ_path,
    _is_cli_barrier_rel_path,
    _is_cli_shelfware_candidate,
    _is_runtime_autonomic_entrypoint,
    _is_test_rel_path,
    _iter_files_pruned,
    _module_package,
    _path_to_module_id,
)
from .static_scanners_cell import (
    scan_ledger_provenance,
    scan_sys_modules_dead_wiring,
)

_WORKER_ALL_NODES: set[str] = set()
_WORKER_REL_PATHS: dict[str, str] = {}
_WORKER_COMPUTE_RULE24: bool = False
_WORKER_EDGES_ONLY: bool = False


def _init_worker_state(
    all_nodes: set[str],
    rel_paths: dict[str, str],
    compute_rule24: bool = True,
    edges_only: bool = False,
) -> None:
    global _WORKER_ALL_NODES, _WORKER_REL_PATHS, _WORKER_COMPUTE_RULE24, _WORKER_EDGES_ONLY
    _WORKER_ALL_NODES = all_nodes
    _WORKER_REL_PATHS = rel_paths
    _WORKER_COMPUTE_RULE24 = compute_rule24
    _WORKER_EDGES_ONLY = edges_only


def _analyze_python_module_summary(
    mod_id: str,
    rel: str,
    src: str,
    *,
    all_nodes: set[str],
    rel_paths: dict[str, str],
    compute_rule24: bool,
    edges_only: bool = False,
) -> tuple[
    str,
    str | None,
    bool,
    set[str],
    set[str],
    dict[str, set[str]],
    dict[str, set[str]],
    dict[str, str],
    dict[str, set[str]],
    list[dict[str, Any]],
    dict[str, str] | None,
]:
    """Single-pass AST parse + edge/consumption/reexport/rule2+4 summary (pickle-safe)."""
    try:
        tree = ast.parse(src, filename=rel)
    except SyntaxError as exc:
        return mod_id, None, False, set(), set(), {}, {}, {}, {}, [], {"file": rel, "error": str(exc)}

    pkg = _module_package(rel, mod_id)
    reg_parent: str | None = None
    if not Path(rel).name.startswith("_"):
        reg_parent = _declares_cell_registration(tree, pkg)
    has_discover_cells = (
        rel.endswith("/__init__.py")
        and "discover_cell_names" in src
        and '.glob("*.py")' in src
    )
    edges, bindings = _extract_runtime_import_bindings(
        tree, package=pkg, known_modules=all_nodes
    )
    edges.update(
        _extract_dynamic_hook_edges(
            tree,
            rel_path=rel,
            package=pkg,
            known_modules=all_nodes,
            rel_paths=rel_paths,
        )
    )
    edges.discard(mod_id)

    if edges_only:
        consumed_targets: set[str] = set()
        consumed_symbols: dict[str, set[str]] = {}
        reexports: dict[str, set[str]] = {}
        facade_getters: dict[str, str] = {}
        getter_call_attrs: dict[str, set[str]] = {}
    else:
        import_aliases = _extract_import_alias_map(tree, package=pkg, known_modules=all_nodes)
        consumed_targets, consumed_symbols = _extract_consumed_symbols_map(
            tree,
            bindings,
            mod_id,
            import_alias_map=import_aliases,
        )
        reexports = _extract_reexport_map(tree, package=pkg, known_modules=all_nodes)
        facade_getters = _extract_facade_getters(tree, mod_id=mod_id, package=pkg, known_modules=all_nodes)
        getter_call_attrs = _extract_facade_getter_call_attrs(tree, package=pkg, known_modules=all_nodes)

    rule24_findings: list[dict[str, Any]] = []
    if compute_rule24:
        rule24_findings.extend(scan_sys_modules_dead_wiring(src, rel, tree=tree))
        rule24_findings.extend(scan_ledger_provenance(src, rel, tree=tree))

    return (
        mod_id,
        reg_parent,
        has_discover_cells,
        edges,
        consumed_targets,
        consumed_symbols,
        reexports,
        facade_getters,
        getter_call_attrs,
        rule24_findings,
        None,
    )


def _analyze_chunk_worker(
    chunk: list[tuple[str, str, str]],
) -> list[
    tuple[
        str,
        str | None,
        bool,
        set[str],
        set[str],
        dict[str, set[str]],
        dict[str, set[str]],
        dict[str, str],
        dict[str, set[str]],
        list[dict[str, Any]],
        dict[str, str] | None,
    ]
]:
    out = []
    for mod_id, rel, src in chunk:
        out.append(
            _analyze_python_module_summary(
                mod_id,
                rel,
                src,
                all_nodes=_WORKER_ALL_NODES,
                rel_paths=_WORKER_REL_PATHS,
                compute_rule24=_WORKER_COMPUTE_RULE24,
                edges_only=_WORKER_EDGES_ONLY,
            )
        )
    return out


def _build_python_graph(
    repo_root: Path,
    *,
    target_organs_hint: set[str] | None = None,
    compute_rule24: bool = False,
    full_entrypoints_for: set[str] | None = None,
    edges_only: bool = False,
    _executor_cls: Any = None,
) -> dict[str, Any]:
    active_hooks = parse_active_hooks_from_json(repo_root)
    py_organs: dict[str, str] = {}  # module_id -> rel_path
    all_nodes: set[str] = set()
    rel_paths: dict[str, str] = {}
    sources: dict[str, str] = {}
    parse_errors: list[dict[str, str]] = []

    for sub in ("fractalpus", "hooks", "scripts"):
        base = repo_root / sub
        if not base.is_dir():
            continue
        for py_file in _iter_files_pruned(base, suffix=".py", excluded_dirs=_EXCLUDED_PYTHON_DIRS):
            rel = py_file.relative_to(repo_root).as_posix()
            if _is_test_rel_path(rel):
                continue
            mod_id = _path_to_module_id(rel)
            if not mod_id:
                continue
            all_nodes.add(mod_id)
            rel_paths[mod_id] = rel
            if sub == "fractalpus":
                py_organs[mod_id] = rel
            try:
                sources[mod_id] = py_file.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                parse_errors.append({"file": rel, "error": str(exc)})

    entrypoint_roots: set[str] = set()
    for mod_id, rel in rel_paths.items():
        if rel in active_hooks or rel in _KNOWN_LIVE_ENTRYPOINTS or rel.endswith("/__main__.py"):
            entrypoint_roots.add(mod_id)

    # Sound demand-driven AST parsing in diff_gate mode: only parse files whose
    # text can possibly import or register modules on a backward path from targets.
    trees: dict[str, ast.Module] = {}
    graph: dict[str, set[str]] = defaultdict(set)
    reverse_consumers: dict[str, set[str]] = defaultdict(set)
    bindings_by_consumer: dict[str, dict[str, list[tuple[str, str | None]]]] = {}
    consumed_by_consumer: dict[str, set[str]] = {}
    consumed_symbols_by_consumer: dict[str, dict[str, set[str]]] = {}
    reexports_by_consumer: dict[str, dict[str, set[str]]] = {}
    facade_getters: dict[str, str] = {}
    getter_call_attrs_by_consumer: dict[str, dict[str, set[str]]] = {}
    registered_cells: set[str] = set()
    rule24_findings: list[dict[str, Any]] = []

    def _apply_discover_cells(mod_id: str) -> None:
        prefix = mod_id + "."
        for sib_id, sib_rel in py_organs.items():
            if (
                sib_id.startswith(prefix)
                and "." not in sib_id[len(prefix) :]
                and not Path(sib_rel).name.startswith("_")
            ):
                graph[mod_id].add(sib_id)
                reverse_consumers[sib_id].add(mod_id)
                registered_cells.add(sib_id)

    def _parse_and_link(mod_id: str) -> None:
        if mod_id in trees:
            return
        src = sources.get(mod_id)
        if src is None:
            return
        rel = rel_paths[mod_id]
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError as exc:
            parse_errors.append({"file": rel, "error": str(exc)})
            return
        trees[mod_id] = tree
        pkg = _module_package(rel, mod_id)
        if not Path(rel).name.startswith("_"):
            reg_parent = _declares_cell_registration(tree, pkg)
            if reg_parent:
                graph[reg_parent].add(mod_id)
                reverse_consumers[mod_id].add(reg_parent)
                registered_cells.add(mod_id)
        if rel.endswith("/__init__.py") and "discover_cell_names" in src and '.glob("*.py")' in src:
            _apply_discover_cells(mod_id)
        edges, bindings = _extract_runtime_import_bindings(
            tree, package=pkg, known_modules=all_nodes
        )
        edges.update(
            _extract_dynamic_hook_edges(
                tree,
                rel_path=rel,
                package=pkg,
                known_modules=all_nodes,
                rel_paths=rel_paths,
            )
        )
        edges.discard(mod_id)
        if edges:
            graph[mod_id].update(edges)
            for tgt in edges:
                reverse_consumers[tgt].add(mod_id)
        bindings_by_consumer[mod_id] = bindings
        reexports_by_consumer[mod_id] = _extract_reexport_map(
            tree, package=pkg, known_modules=all_nodes
        )
        facade_getters.update(
            _extract_facade_getters(tree, mod_id=mod_id, package=pkg, known_modules=all_nodes)
        )
        g_attrs = _extract_facade_getter_call_attrs(
            tree, package=pkg, known_modules=all_nodes
        )
        if g_attrs:
            getter_call_attrs_by_consumer[mod_id] = g_attrs

    if target_organs_hint is not None:
        # Build sound regex reverse-import index in one pass (~0.5s), then run
        # shortest-path BFS outward from each target organ, AST-parsing ONLY
        # candidates on candidate paths until a real consumed live entrypoint
        # (and runtime autonomic entrypoint if applicable) is verified.
        import_index, ambiguous_importers = _build_import_mention_index(
            sources, rel_paths, all_nodes
        )
        need_full_eps = full_entrypoints_for or set()

        def _has_verified_consumed_root(org_id: str) -> bool:
            # 1) Backward BFS over already-parsed runtime edges to find live entrypoint roots.
            org_rel = rel_paths.get(org_id, "")
            need_runtime = _is_autonomic_organ_path(org_rel) or _is_cli_shelfware_candidate(org_rel)
            back_q: deque[str] = deque([org_id])
            back_seen: set[str] = {org_id}
            found_roots: set[str] = set()
            while back_q:
                cur_n = back_q.popleft()
                if cur_n in entrypoint_roots:
                    found_roots.add(cur_n)
                for cons in reverse_consumers.get(cur_n, ()):
                    if cons not in back_seen:
                        back_seen.add(cons)
                        back_q.append(cons)
            if not found_roots:
                return False
            if need_runtime:
                no_cli_q: deque[str] = deque([org_id])
                no_cli_seen: set[str] = {org_id}
                found_runtime_no_cli = False
                while no_cli_q:
                    cur_n = no_cli_q.popleft()
                    if (
                        cur_n in entrypoint_roots
                        and _is_runtime_autonomic_entrypoint(cur_n, rel_paths, active_hooks)
                        and not _is_cli_barrier_rel_path(rel_paths.get(cur_n, ""))
                    ):
                        found_runtime_no_cli = True
                        break
                    for cons in reverse_consumers.get(cur_n, ()):
                        if cons not in no_cli_seen and not _is_cli_barrier_rel_path(
                            rel_paths.get(cons, "")
                        ):
                            no_cli_seen.add(cons)
                            no_cli_q.append(cons)
                if not found_runtime_no_cli:
                    return False
            # Registered cells and entrypoints themselves do not need a separate consumer statement.
            if org_id in registered_cells or org_id in entrypoint_roots:
                return True
            # 2) Compute the exact forward-reachable consumer set from found_roots so
            # an unreachable consumer can NEVER falsely satisfy consumption.
            reachable_from_roots: set[str] = set()
            fwd_q: deque[str] = deque(found_roots)
            reachable_from_roots.update(found_roots)
            while fwd_q:
                cur_f = fwd_q.popleft()
                for nxt in graph.get(cur_f, ()):
                    if nxt in back_seen and nxt not in reachable_from_roots:
                        reachable_from_roots.add(nxt)
                        fwd_q.append(nxt)
            # 3) Verify real downstream consumption along reachable consumers & re-export facades.
            cq: deque[tuple[str, set[str] | None]] = deque([(org_id, None)])
            seen_any: set[str] = {org_id}
            seen_syms: dict[str, set[str]] = defaultdict(set)
            while cq:
                t_n, req_syms = cq.popleft()
                for cons in reverse_consumers.get(t_n, ()):
                    if cons not in reachable_from_roots:
                        continue
                    ct = trees.get(cons)
                    if ct is None:
                        continue
                    cons_bindings = bindings_by_consumer.get(cons, {})
                    if req_syms is None:
                        if _consumer_uses_target(ct, t_n, cons_bindings):
                            return True
                    else:
                        ln, ac = _collect_binding_refs(ct)
                        cons_aliases = _extract_import_alias_map(
                            ct,
                            package=_module_package(rel_paths.get(cons, ""), cons),
                            known_modules=all_nodes,
                        )
                        if _consumed_symbols_for_target(
                            ct,
                            t_n,
                            cons_bindings,
                            ln,
                            ac,
                            required_symbols=req_syms,
                            import_alias_map=cons_aliases,
                        ):
                            return True
                    reexp = reexports_by_consumer.get(cons, {}).get(t_n)
                    if rel_paths.get(cons, "").endswith("/__init__.py"):
                        if cons not in seen_any:
                            seen_any.add(cons)
                            cq.append((cons, None))
                    elif reexp:
                        fwd_syms = set(reexp) if req_syms is None else (set(reexp) & req_syms)
                        if fwd_syms:
                            new_syms = fwd_syms - seen_syms[cons]
                            if new_syms:
                                seen_syms[cons].update(new_syms)
                                cq.append((cons, new_syms))
            return False

        for org_id in sorted(target_organs_hint & all_nodes):
            _parse_and_link(org_id)
            allow_early_exit = org_id not in need_full_eps
            if allow_early_exit and _has_verified_consumed_root(org_id):
                continue

            # Shortest-path BFS over regex reverse-import index with lazy AST verification.
            need_runtime = _is_autonomic_organ_path(rel_paths.get(org_id, ""))
            expanded: set[str] = set()
            frontier: deque[str] = deque([org_id])
            for parent_reg in reverse_consumers.get(org_id, ()):
                if parent_reg not in expanded:
                    frontier.appendleft(parent_reg)

            while frontier:
                tgt = frontier.popleft()
                if tgt in expanded:
                    continue
                expanded.add(tgt)
                if tgt in entrypoint_roots:
                    if allow_early_exit and _has_verified_consumed_root(org_id):
                        break
                    continue

                # Check parent package (__init__.py) auto-discovery / re-export first.
                parent_pkg = tgt.rsplit(".", 1)[0] if "." in tgt else ""
                if parent_pkg in all_nodes:
                    _parse_and_link(parent_pkg)
                    if tgt in graph.get(parent_pkg, ()) and parent_pkg not in expanded:
                        if parent_pkg in entrypoint_roots:
                            frontier.appendleft(parent_pkg)
                        else:
                            frontier.append(parent_pkg)

                # Restore reverse-consumer expansion at every BFS hop (e.g. registered cells).
                for consumer in list(reverse_consumers.get(tgt, ())):
                    if consumer not in expanded:
                        if consumer in entrypoint_roots:
                            frontier.appendleft(consumer)
                        else:
                            frontier.append(consumer)

                # Prioritize direct live entrypoint candidates before deeper hops.
                cands = set(import_index.get(tgt, ()))
                # Sound fallback: include any ambiguous-syntax importer that mentions tgt's leaf name.
                tgt_leaf = tgt.rsplit(".", 1)[-1]
                for amb_id in ambiguous_importers:
                    if amb_id != tgt and amb_id not in cands and tgt_leaf in sources.get(amb_id, ""):
                        cands.add(amb_id)
                ep_cands = [c for c in cands if c in entrypoint_roots]
                other_cands = [c for c in cands if c not in entrypoint_roots]
                if need_runtime:
                    ep_cands.sort(
                        key=lambda c: (
                            0 if _is_runtime_autonomic_entrypoint(c, rel_paths, active_hooks) else 1,
                            c,
                        )
                    )
                else:
                    ep_cands.sort()

                verified_hit = False
                for cand_id in ep_cands:
                    if cand_id == tgt:
                        continue
                    _parse_and_link(cand_id)
                    if allow_early_exit and tgt in graph.get(cand_id, ()) and _has_verified_consumed_root(org_id):
                        verified_hit = True
                        break
                if verified_hit:
                    break

                for cand_id in sorted(other_cands):
                    if cand_id == tgt:
                        continue
                    _parse_and_link(cand_id)
                    if tgt in graph.get(cand_id, ()):
                        if allow_early_exit and _has_verified_consumed_root(org_id):
                            verified_hit = True
                            break
                        if cand_id not in expanded:
                            frontier.append(cand_id)
                if verified_hit:
                    break
    else:
        items = [(mod_id, rel_paths[mod_id], sources[mod_id]) for mod_id in sorted(sources)]
        results = None
        if len(items) >= 64:
            workers = max(1, os.cpu_count() or 1)
            if sys.platform == "win32":
                # Windows WaitForMultipleObjects OS limit (_MAX_WINDOWS_WORKERS = 61 in CPython).
                workers = min(workers, 61)  # anti-spoon-exempt: Windows WaitForMultipleObjects OS limit (_MAX_WINDOWS_WORKERS=61)
            # Send the exact parent-captured source snapshot so workers and parent never
            # evaluate mismatched file versions if a file changes mid-audit.
            items_by_size = sorted(items, key=lambda x: len(x[2]), reverse=True)
            chunks: list[list[tuple[str, str, str]]] = [
                [] for _ in range(min(workers, len(items_by_size)))
            ]
            for idx, item in enumerate(items_by_size):
                chunks[idx % len(chunks)].append(item)
            try:
                executor_factory = ProcessPoolExecutor if _executor_cls is None else _executor_cls
                with executor_factory(
                    max_workers=len(chunks),
                    initializer=_init_worker_state,
                    initargs=(all_nodes, rel_paths, compute_rule24, edges_only),
                ) as pool:
                    results = [
                        row
                        for chunk_res in pool.map(_analyze_chunk_worker, chunks)
                        for row in chunk_res
                    ]
            except (OSError, PermissionError, RuntimeError, ValueError, pickle.PicklingError):
                results = None

        if results is not None:
            for (
                mod_id,
                reg_parent,
                has_discover_cells,
                edges,
                consumed_targets,
                consumed_symbols,
                reexports,
                mod_getters,
                mod_getter_attrs,
                r24,
                perr,
            ) in results:
                if perr is not None:
                    parse_errors.append(perr)
                    continue
                if reg_parent:
                    graph[reg_parent].add(mod_id)
                    reverse_consumers[mod_id].add(reg_parent)
                    registered_cells.add(mod_id)
                if has_discover_cells:
                    _apply_discover_cells(mod_id)
                if edges:
                    graph[mod_id].update(edges)
                    for tgt in edges:
                        reverse_consumers[tgt].add(mod_id)
                consumed_by_consumer[mod_id] = consumed_targets
                consumed_symbols_by_consumer[mod_id] = consumed_symbols
                reexports_by_consumer[mod_id] = reexports
                if mod_getters:
                    facade_getters.update(mod_getters)
                if mod_getter_attrs:
                    getter_call_attrs_by_consumer[mod_id] = mod_getter_attrs
                if r24:
                    rule24_findings.extend(r24)
        else:
            for mod_id, rel, src in items:
                (
                    _mid,
                    reg_parent,
                    has_discover_cells,
                    edges,
                    consumed_targets,
                    consumed_symbols,
                    reexports,
                    mod_getters,
                    mod_getter_attrs,
                    r24,
                    perr,
                ) = _analyze_python_module_summary(
                    mod_id,
                    rel,
                    src,
                    all_nodes=all_nodes,
                    rel_paths=rel_paths,
                    compute_rule24=compute_rule24,
                    edges_only=edges_only,
                )
                if perr is not None:
                    parse_errors.append(perr)
                    continue
                if reg_parent:
                    graph[reg_parent].add(mod_id)
                    reverse_consumers[mod_id].add(reg_parent)
                    registered_cells.add(mod_id)
                if has_discover_cells:
                    _apply_discover_cells(mod_id)
                if edges:
                    graph[mod_id].update(edges)
                    for tgt in edges:
                        reverse_consumers[tgt].add(mod_id)
                consumed_by_consumer[mod_id] = consumed_targets
                consumed_symbols_by_consumer[mod_id] = consumed_symbols
                reexports_by_consumer[mod_id] = reexports
                if mod_getters:
                    facade_getters.update(mod_getters)
                if mod_getter_attrs:
                    getter_call_attrs_by_consumer[mod_id] = mod_getter_attrs
                if r24:
                    rule24_findings.extend(r24)

    # Link facade-getter attribute consumptions (e.g. `lf = launch_facade(); lf.sym(...)`)
    # back to the returned facade module so multi-hop symbol tracing sees them cleanly.
    if facade_getters and getter_call_attrs_by_consumer:
        for caller_mod, attrs_map in getter_call_attrs_by_consumer.items():
            for getter_fqn, attrs in attrs_map.items():
                target_facade = facade_getters.get(getter_fqn)
                if not target_facade or not attrs:
                    continue
                reverse_consumers[target_facade].add(caller_mod)
                consumed_by_consumer.setdefault(caller_mod, set()).add(target_facade)
                sym_map = consumed_symbols_by_consumer.setdefault(caller_mod, {})
                sym_map.setdefault(target_facade, set()).update(attrs)

    # BFS reachability from live entrypoint roots
    reachable_from: dict[str, set[str]] = defaultdict(set)
    for root in sorted(entrypoint_roots):
        if root not in graph and root not in trees and target_organs_hint is not None:
            continue
        visited = {root}
        q: deque[str] = deque([root])
        while q:
            cur = q.popleft()
            reachable_from[cur].add(root)
            for nxt in graph.get(cur, ()):
                if nxt not in visited:
                    visited.add(nxt)
                    q.append(nxt)

    # Dedicated BFS from runtime autonomic entrypoints blocking traversal through
    # CLI dispatcher modules (fractalpus/cli.py, fractalpus/commands/*, scripts/fractalpus_cli.py).
    runtime_reachable_no_cli: dict[str, set[str]] = defaultdict(set)
    for root in sorted(entrypoint_roots):
        if root not in graph and root not in trees and target_organs_hint is not None:
            continue
        if not _is_runtime_autonomic_entrypoint(root, rel_paths, active_hooks):
            continue
        if _is_cli_barrier_rel_path(rel_paths.get(root, "")):
            continue
        visited = {root}
        q = deque([root])
        while q:
            cur = q.popleft()
            runtime_reachable_no_cli[cur].add(root)
            for nxt in graph.get(cur, ()):
                if nxt not in visited and not _is_cli_barrier_rel_path(rel_paths.get(nxt, "")):
                    visited.add(nxt)
                    q.append(nxt)

    return {
        "py_organs": py_organs,
        "active_hooks": active_hooks,
        "entrypoint_roots": entrypoint_roots,
        "reachable_from": {k: sorted(v) for k, v in reachable_from.items()},
        "runtime_reachable_no_cli": {k: sorted(v) for k, v in runtime_reachable_no_cli.items()},
        "reverse_consumers": reverse_consumers,
        "bindings_by_consumer": bindings_by_consumer,
        "consumed_by_consumer": consumed_by_consumer,
        "consumed_symbols_by_consumer": consumed_symbols_by_consumer,
        "reexports_by_consumer": reexports_by_consumer,
        "registered_cells": registered_cells,
        "trees": trees,
        "rel_paths": rel_paths,
        "sources": sources,
        "parse_errors": parse_errors,
        "rule24_findings": rule24_findings,
        "rule24_computed": compute_rule24,
    }
