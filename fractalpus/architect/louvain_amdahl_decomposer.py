"""Louvain modularity community detection and Amdahl-optimal swarm decomposition.

Pure Python 3.10+ stdlib implementation with zero external runtime dependencies.
No static lane/worker caps: concurrency is governed strictly by the Amdahl curve
and the coupling structure of the symbol/dependency graph.
"""

from __future__ import annotations

import ast
from collections import defaultdict
import math
import os
from pathlib import Path
import posixpath
import random
import re
from typing import Any, Callable, Mapping, Sequence

SCHEMA_VERSION = "1.0.0"
ORGAN_ID = "fractalpus.architect.louvain_amdahl_decomposer"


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
    dry_run: bool = False,
    explicit_ops_dir: bool = False,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if dry_run or (detail and detail.get("dry_run")):
        return None
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR")
    if env_ops:
        eff_ops: Path | str = env_ops
    elif ops_dir is not None and (explicit_ops_dir or Path(ops_dir).is_dir()):
        eff_ops = ops_dir
    else:
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": ORGAN_ID,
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
            ORGAN_ID,
            phase=f"architect:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Graph normalization helpers
# ---------------------------------------------------------------------------


def _require_finite(value: Any, name: str) -> float:
    """Validate that value is a real, finite number (rejecting bool, NaN, Inf)."""
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number, got bool {value!r}")
    try:
        f = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number, got {value!r}") from exc
    if not math.isfinite(f):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return f


def _normalize_graph_adjacency(
    graph: Mapping[str, Any],
) -> tuple[list[str], dict[str, dict[str, float]]]:
    """Extract sorted node list and symmetric adjacency dict from graph input."""
    if not isinstance(graph, Mapping):
        raise ValueError("graph must be a mapping")
    if "adjacency" in graph:
        if not isinstance(graph["adjacency"], Mapping):
            raise ValueError("graph['adjacency'] must be a mapping")
        raw_adj = graph["adjacency"]
        raw_nodes = graph.get("nodes", ())
        if isinstance(raw_nodes, (str, bytes)) or not isinstance(raw_nodes, Sequence | set):
            raise ValueError("graph['nodes'] must be a sequence or set")
        node_set: set[str] = {str(n) for n in raw_nodes}
    else:
        raw_adj = graph
        node_set = set()

    for u_raw, nbrs in raw_adj.items():
        u = str(u_raw)
        node_set.add(u)
        if not isinstance(nbrs, Mapping):
            raise ValueError(
                f"neighbors for node {u!r} must be a mapping, got {type(nbrs).__name__}"
            )
        for v_raw in nbrs:
            node_set.add(str(v_raw))

    nodes = sorted(node_set)
    adj: dict[str, dict[str, float]] = {u: {} for u in nodes}
    for u_raw, nbrs in raw_adj.items():
        u = str(u_raw)
        for v_raw, w_raw in nbrs.items():
            v = str(v_raw)
            w = _require_finite(w_raw, f"edge weight ({u!r}, {v!r})")
            if w < 0.0:
                raise ValueError(f"edge weight ({u!r}, {v!r}) must be >= 0, got {w}")
            if w == 0.0:
                continue
            if u == v:
                adj[u][u] = max(adj[u].get(u, 0.0), w)
            else:
                adj[u][v] = adj[u].get(v, 0.0) + w
    # Symmetrize off-diagonal entries deterministically
    sym: dict[str, dict[str, float]] = {u: {} for u in nodes}
    for u in nodes:
        for v, w in adj[u].items():
            if u == v:
                sym[u][u] = w
            elif u < v:
                rev = adj.get(v, {}).get(u, 0.0)
                if rev > 0.0:
                    eff = 0.5 * (w + rev)
                else:
                    eff = w
                sym[u][v] = eff
                sym[v][u] = eff
            else:
                if u not in adj.get(v, {}):
                    sym[u][v] = w
                    sym[v][u] = w
    return nodes, sym


def _normalize_communities(
    nodes: Sequence[str],
    communities: Mapping[Any, Any] | Sequence[Any],
) -> dict[str, Any]:
    """Normalize community assignments to {node_str: comm_id}."""
    node_set = set(nodes)
    mapping: dict[str, Any] = {}
    if isinstance(communities, Mapping):
        for k, v in communities.items():
            ks = str(k)
            if ks in node_set:
                mapping[ks] = v
    else:
        for idx, group in enumerate(communities):
            for member in group:
                ms = str(member)
                if ms in node_set:
                    mapping[ms] = idx
    # Assign any unmapped node its own singleton sentinel
    next_id = 0
    used = set(mapping.values())
    for n in nodes:
        if n not in mapping:
            while next_id in used:
                next_id += 1
            mapping[n] = next_id
            used.add(next_id)
            next_id += 1
    return mapping


def _extract_root_name(node: ast.AST) -> str | None:
    """Walk Attribute chains to find the root Name identifier."""
    cur = node
    while isinstance(cur, ast.Attribute):
        cur = cur.value
    if isinstance(cur, ast.Name):
        return cur.id
    return None


def _is_dunder_name(name: str) -> bool:
    return len(name) >= 4 and name.startswith("__") and name.endswith("__")


def _literal_string_sequence(node: ast.AST | None) -> list[str] | None:
    """Extract literal string names from a list/tuple/set AST node."""
    if not isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return None
    items: list[str] = []
    for elt in node.elts:
        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
            items.append(elt.value)
        else:
            return None
    return items


# ---------------------------------------------------------------------------
# 1. Single-file Python AST symbol graph
# ---------------------------------------------------------------------------


def build_python_symbol_graph(
    source_or_path: str | Path,
    *,
    include_private: bool = True,
    is_source: bool = False,
) -> dict[str, Any]:
    """Parse a Python module via stdlib AST into a weighted symbol graph."""
    source_path_str = ""
    if is_source:
        source_text = str(source_or_path)
    elif isinstance(source_or_path, Path):
        source_path_str = str(source_or_path)
        source_text = source_or_path.read_text(encoding="utf-8")
    else:
        raw = str(source_or_path)
        if "\n" in raw:
            source_text = raw
        else:
            p = Path(raw)
            source_path_str = str(p)
            source_text = p.read_text(encoding="utf-8")

    tree = ast.parse(source_text, filename=source_path_str or "<source>")
    total_loc = len(source_text.splitlines())

    imports: list[dict[str, Any]] = []
    symbol_nodes: dict[str, ast.AST] = {}
    symbol_kinds: dict[str, str] = {}
    symbol_spans: dict[str, tuple[int, int]] = {}
    has_all = False
    all_exports: list[str] = []

    def _register_symbol(name: str, stmt: ast.stmt, kind: str) -> None:
        if name == "__all__" or _is_dunder_name(name):
            return
        if not include_private and name.startswith("_"):
            return
        start = int(getattr(stmt, "lineno", 1) or 1)
        end = int(getattr(stmt, "end_lineno", start) or start)
        if name not in symbol_nodes:
            symbol_nodes[name] = stmt
            symbol_kinds[name] = kind
            symbol_spans[name] = (start, end)
        else:
            prev_s, prev_e = symbol_spans[name]
            symbol_spans[name] = (min(prev_s, start), max(prev_e, end))

    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            imports.append(
                {
                    "type": "import",
                    "module": "",
                    "names": [alias.name for alias in stmt.names],
                    "level": 0,
                    "lineno": int(getattr(stmt, "lineno", 0) or 0),
                }
            )
        elif isinstance(stmt, ast.ImportFrom):
            imports.append(
                {
                    "type": "from_import",
                    "module": stmt.module or "",
                    "names": [alias.name for alias in stmt.names],
                    "level": int(getattr(stmt, "level", 0) or 0),
                    "lineno": int(getattr(stmt, "lineno", 0) or 0),
                }
            )
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _register_symbol(stmt.name, stmt, "function")
        elif isinstance(stmt, ast.ClassDef):
            _register_symbol(stmt.name, stmt, "class")
        elif isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name):
                    if tgt.id == "__all__":
                        extracted = _literal_string_sequence(stmt.value)
                        if extracted is not None:
                            has_all = True
                            all_exports = list(extracted)
                    else:
                        _register_symbol(tgt.id, stmt, "variable")
                elif isinstance(tgt, (ast.Tuple, ast.List)):
                    for elt in tgt.elts:
                        if isinstance(elt, ast.Name):
                            _register_symbol(elt.id, stmt, "variable")
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            if stmt.target.id == "__all__":
                extracted = _literal_string_sequence(stmt.value)
                if extracted is not None:
                    has_all = True
                    all_exports = list(extracted)
            else:
                _register_symbol(stmt.target.id, stmt, "variable")

    nodes = sorted(symbol_nodes.keys())
    node_set = set(nodes)
    all_export_set = set(all_exports) if has_all else set()
    public_exports = (
        sorted(set(all_exports))
        if has_all
        else sorted(n for n in nodes if not n.startswith("_"))
    )

    node_meta: dict[str, dict[str, Any]] = {}
    for name in nodes:
        start, end = symbol_spans[name]
        is_pub = (name in all_export_set) if has_all else (not name.startswith("_"))
        node_meta[name] = {
            "kind": symbol_kinds[name],
            "start_line": start,
            "end_line": end,
            "loc": max(1, end - start + 1),
            "is_public": is_pub,
        }

    # Build weighted directed edges per top-level symbol
    # Edge kinds: call (2.0 per site), structural (1.5 per ref), load (1.0 distinct)
    directed_edges_map: dict[tuple[str, str, str], float] = defaultdict(float)
    adjacency: dict[str, dict[str, float]] = {n: {} for n in nodes}

    def _add_edge(src: str, tgt: str, weight: float, kind: str) -> None:
        if src == tgt or tgt not in node_set:
            return
        directed_edges_map[(src, tgt, kind)] += weight
        adjacency[src][tgt] = adjacency[src].get(tgt, 0.0) + weight
        adjacency[tgt][src] = adjacency[tgt].get(src, 0.0) + weight

    for src in nodes:
        stmt = symbol_nodes[src]
        consumed_name_ids: set[int] = set()

        # Structural references: inheritance, decorators, annotations (weight 1.5)
        structural_roots: list[ast.AST] = []
        if isinstance(stmt, ast.ClassDef):
            structural_roots.extend(stmt.bases)
            structural_roots.extend(kw.value for kw in stmt.keywords)
            structural_roots.extend(stmt.decorator_list)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            structural_roots.extend(stmt.decorator_list)
            if stmt.returns is not None:
                structural_roots.append(stmt.returns)
            for arg in (
                *stmt.args.posonlyargs,
                *stmt.args.args,
                *stmt.args.kwonlyargs,
            ):
                if arg.annotation is not None:
                    structural_roots.append(arg.annotation)
            if stmt.args.vararg and stmt.args.vararg.annotation is not None:
                structural_roots.append(stmt.args.vararg.annotation)
            if stmt.args.kwarg and stmt.args.kwarg.annotation is not None:
                structural_roots.append(stmt.args.kwarg.annotation)
        elif isinstance(stmt, ast.AnnAssign) and stmt.annotation is not None:
            structural_roots.append(stmt.annotation)

        for root_expr in structural_roots:
            for sub in ast.walk(root_expr):
                if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                    if sub.id in node_set and sub.id != src:
                        _add_edge(src, sub.id, 1.5, "structural")
                        consumed_name_ids.add(id(sub))

        # Calls referencing another top-level symbol (weight 2.0 per call site)
        for sub in ast.walk(stmt):
            if isinstance(sub, ast.Call):
                func = sub.func
                if isinstance(func, ast.Name):
                    if func.id in node_set and func.id != src:
                        _add_edge(src, func.id, 2.0, "call")
                        consumed_name_ids.add(id(func))
                elif isinstance(func, ast.Attribute):
                    root_name = _extract_root_name(func)
                    if root_name and root_name in node_set and root_name != src:
                        _add_edge(src, root_name, 2.0, "call")
                        cur: ast.AST = func
                        while isinstance(cur, ast.Attribute):
                            cur = cur.value
                        if isinstance(cur, ast.Name):
                            consumed_name_ids.add(id(cur))

        # Data/constant/symbol loads (weight 1.0 per distinct edge)
        load_targets_seen: set[str] = set()
        for sub in ast.walk(stmt):
            if (
                isinstance(sub, ast.Name)
                and isinstance(sub.ctx, ast.Load)
                and id(sub) not in consumed_name_ids
            ):
                if sub.id in node_set and sub.id != src and sub.id not in load_targets_seen:
                    load_targets_seen.add(sub.id)
                    _add_edge(src, sub.id, 1.0, "load")

    directed_edges: list[dict[str, Any]] = [
        {"source": src, "target": tgt, "weight": round(w, 6), "kind": kind}
        for (src, tgt, kind), w in sorted(directed_edges_map.items())
    ]

    return {
        "schema_version": SCHEMA_VERSION,
        "organ_id": ORGAN_ID,
        "source_path": source_path_str,
        "total_loc": total_loc,
        "has_all": has_all,
        "all_exports": all_exports,
        "public_exports": public_exports,
        "nodes": nodes,
        "node_meta": node_meta,
        "directed_edges": directed_edges,
        "adjacency": adjacency,
        "imports": imports,
    }


# ---------------------------------------------------------------------------
# 2. Cross-file repository symbol graph (reuses ast_conflict_cones)
# ---------------------------------------------------------------------------


def _norm_posix_rel(raw: str) -> str:
    cleaned = str(raw or "").strip().replace("\\", "/")
    if cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return posixpath.normpath(cleaned)


def build_cross_file_symbol_graph(
    repo_path: str | Path,
    *,
    target_files: Sequence[str] | None = None,
    exclude_tests: bool = True,
    max_depth: int = 3,
) -> dict[str, Any]:
    """Build a weighted file-level symbol dependency graph across a repository."""
    from fractalpus.architect.ast_conflict_cones import build_symbol_graph

    root = Path(repo_path).resolve()
    raw_graph = build_symbol_graph(
        root,
        exclude_tests=exclude_tests,
        max_depth=max_depth,
        emit_ledger=False,
    )
    all_files: dict[str, dict[str, Any]] = raw_graph.get("files", {})
    if target_files is not None:
        allowed = {_norm_posix_rel(f) for f in target_files if str(f).strip()}
        nodes = sorted(f for f in all_files if _norm_posix_rel(f) in allowed)
    else:
        nodes = sorted(all_files.keys())
    node_set = set(nodes)

    adjacency: dict[str, dict[str, float]] = {n: {} for n in nodes}
    directed_edges: list[dict[str, Any]] = []
    forward_edges: dict[str, list[dict[str, Any]]] = raw_graph.get("forward_edges", {})
    for src in nodes:
        for edge in forward_edges.get(src, ()):
            tgt = str(edge.get("target_file", ""))
            if tgt not in node_set or tgt == src:
                continue
            syms = edge.get("symbols") or []
            weight = float(max(1, len(syms)))
            edge_kind = str(edge.get("edge_type", "import"))
            directed_edges.append(
                {
                    "source": src,
                    "target": tgt,
                    "weight": weight,
                    "kind": edge_kind,
                    "symbols": list(syms),
                }
            )
            adjacency[src][tgt] = adjacency[src].get(tgt, 0.0) + weight
            adjacency[tgt][src] = adjacency[tgt].get(src, 0.0) + weight

    directed_edges.sort(key=lambda e: (e["source"], e["target"], e["kind"]))

    node_meta: dict[str, dict[str, Any]] = {}
    for f in nodes:
        finfo = all_files.get(f, {})
        node_meta[f] = {
            "language": finfo.get("language", ""),
            "exports": list(finfo.get("exports", ())),
            "symbol_count": len(finfo.get("symbols", ())),
            "is_file": True,
        }

    return {
        "schema_version": SCHEMA_VERSION,
        "organ_id": ORGAN_ID,
        "repo_root": str(root),
        "nodes": nodes,
        "node_meta": node_meta,
        "directed_edges": directed_edges,
        "adjacency": adjacency,
        "raw_graph": raw_graph,
    }


# ---------------------------------------------------------------------------
# 3. Modularity, cut ratio, and pure-stdlib Louvain community detection
# ---------------------------------------------------------------------------


def _compute_modularity_internal(
    nodes: Sequence[str],
    adj: Mapping[str, Mapping[str, float]],
    comm: Mapping[str, Any],
    resolution: float,
) -> float:
    degrees: dict[str, float] = {}
    two_m = 0.0
    for u in nodes:
        ku = 0.0
        for v, w in adj[u].items():
            if u == v:
                ku += 2.0 * w
            else:
                ku += w
        degrees[u] = ku
        two_m += ku
    if two_m <= 0.0:
        return 0.0

    sigma_in: dict[Any, float] = defaultdict(float)
    sigma_tot: dict[Any, float] = defaultdict(float)
    for u in nodes:
        cu = comm[u]
        sigma_tot[cu] += degrees[u]
        for v, w in adj[u].items():
            if comm[v] == cu:
                if u == v:
                    sigma_in[cu] += 2.0 * w
                else:
                    sigma_in[cu] += w

    inv_two_m = 1.0 / two_m
    q = 0.0
    for c, s_tot in sigma_tot.items():
        q += (sigma_in[c] * inv_two_m) - resolution * ((s_tot * inv_two_m) ** 2)
    return float(q)


def compute_modularity(
    graph: Mapping[str, Any],
    communities: Mapping[Any, Any] | Sequence[Any],
    *,
    resolution: float = 1.0,
) -> float:
    """Compute exact Newman-Girvan modularity Q with resolution parameter."""
    res = _require_finite(resolution, "resolution")
    if res < 0.0:
        raise ValueError(f"resolution must be >= 0, got {res}")
    nodes, adj = _normalize_graph_adjacency(graph)
    if not nodes:
        return 0.0
    comm = _normalize_communities(nodes, communities)
    return _compute_modularity_internal(nodes, adj, comm, res)


def compute_cut_ratio(
    graph: Mapping[str, Any],
    communities: Mapping[Any, Any] | Sequence[Any],
) -> float:
    """Compute fraction of total undirected edge weight crossing communities."""
    nodes, adj = _normalize_graph_adjacency(graph)
    if not nodes:
        return 0.0
    comm = _normalize_communities(nodes, communities)
    total_w = 0.0
    cut_w = 0.0
    for u in nodes:
        cu = comm[u]
        for v, w in adj[u].items():
            if u < v:
                total_w += w
                if comm[v] != cu:
                    cut_w += w
    if total_w <= 0.0:
        return 0.0
    return float(cut_w / total_w)


def _canonicalize_communities(
    nodes: Sequence[str],
    comm_map: Mapping[str, Any],
) -> tuple[dict[str, int], list[list[str]]]:
    """Remap community IDs to contiguous 0..K-1 sorted by first member node."""
    groups: dict[Any, list[str]] = defaultdict(list)
    for n in sorted(nodes):
        groups[comm_map[n]].append(n)
    ordered_groups = sorted(groups.values(), key=lambda g: g[0])
    new_map: dict[str, int] = {}
    for cid, group in enumerate(ordered_groups):
        for n in group:
            new_map[n] = cid
    return new_map, ordered_groups


def louvain_communities(
    graph: Mapping[str, Any],
    *,
    resolution: float = 1.0,
    epsilon: float = 1e-7,
    max_passes: int = 100,
    seed: int = 0,
) -> dict[str, Any]:
    """Pure-stdlib modularity-maximizing Louvain community detection."""
    res = _require_finite(resolution, "resolution")
    if res < 0.0:
        raise ValueError(f"resolution must be >= 0, got {res}")
    eps = _require_finite(epsilon, "epsilon")
    if eps < 0.0:
        raise ValueError(f"epsilon must be >= 0, got {eps}")
    orig_nodes, orig_adj = _normalize_graph_adjacency(graph)
    if not orig_nodes:
        return {
            "communities": {},
            "clusters": [],
            "modularity": 0.0,
            "resolution": res,
            "passes": 0,
            "community_count": 0,
            "history": [],
            "m_total_weight": 0.0,
        }

    # Compute total weight m = (1/2) * sum_u k_u
    two_m = 0.0
    for u in orig_nodes:
        for v, w in orig_adj[u].items():
            two_m += (2.0 * w) if u == v else w
    m_total = two_m / 2.0
    if m_total <= 0.0:
        comm_map, clusters = _canonicalize_communities(
            orig_nodes, {n: i for i, n in enumerate(orig_nodes)}
        )
        return {
            "communities": comm_map,
            "clusters": clusters,
            "modularity": 0.0,
            "resolution": res,
            "passes": 0,
            "community_count": len(clusters),
            "history": [],
            "m_total_weight": 0.0,
        }

    rng = random.Random(seed) if seed != 0 else None

    # Each super-node maps to a list of original node IDs
    cur_nodes: list[str] = list(orig_nodes)
    cur_adj: dict[str, dict[str, float]] = {
        u: dict(orig_adj[u]) for u in orig_nodes
    }
    super_to_orig: dict[str, list[str]] = {u: [u] for u in orig_nodes}
    history: list[dict[str, Any]] = []
    passes_run = 0

    for pass_idx in range(1, max(1, int(max_passes)) + 1):
        passes_run = pass_idx
        q_before = _compute_modularity_internal(
            cur_nodes, cur_adj, {u: i for i, u in enumerate(cur_nodes)}, res
        )
        # Degrees and initial singleton communities
        degrees: dict[str, float] = {}
        for u in cur_nodes:
            ku = 0.0
            for v, w in cur_adj[u].items():
                ku += (2.0 * w) if u == v else w
            degrees[u] = ku

        # Use deterministic integer IDs for Phase 1
        comm_of: dict[str, int] = {u: idx for idx, u in enumerate(cur_nodes)}
        sigma_tot: dict[int, float] = {
            idx: degrees[u] for idx, u in enumerate(cur_nodes)
        }
        node_order = list(cur_nodes)
        if rng is not None:
            rng.shuffle(node_order)

        any_node_moved = False
        improved_local = True
        inv_m = 1.0 / m_total
        inv_2m2 = 1.0 / (2.0 * m_total * m_total)

        while improved_local:
            improved_local = False
            for u in node_order:
                c_orig = comm_of[u]
                k_u = degrees[u]
                # Remove u from its current community
                sigma_tot[c_orig] -= k_u

                # Aggregate edge weight from u to each neighbor community (excluding self-loop)
                nbr_comm_w: dict[int, float] = defaultdict(float)
                for v, w in cur_adj[u].items():
                    if v == u:
                        continue
                    nbr_comm_w[comm_of[v]] += w

                # Candidate communities: neighbor communities + original community
                candidates = sorted(set(nbr_comm_w.keys()) | {c_orig})
                best_comm = c_orig
                best_gain = (
                    nbr_comm_w.get(c_orig, 0.0) * inv_m
                    - res * (sigma_tot[c_orig] * k_u) * inv_2m2
                )

                for c_cand in candidates:
                    if c_cand == c_orig:
                        continue
                    k_i_in = nbr_comm_w.get(c_cand, 0.0)
                    gain = (
                        k_i_in * inv_m
                        - res * (sigma_tot[c_cand] * k_u) * inv_2m2
                    )
                    if gain > best_gain + eps:
                        best_gain = gain
                        best_comm = c_cand
                    elif abs(gain - best_gain) <= 1e-15 and c_cand < best_comm:
                        best_comm = c_cand

                comm_of[u] = best_comm
                sigma_tot[best_comm] += k_u
                if best_comm != c_orig:
                    improved_local = True
                    any_node_moved = True

        if not any_node_moved:
            q_after = q_before
            history.append(
                {
                    "pass": pass_idx,
                    "nodes": len(cur_nodes),
                    "communities": len(cur_nodes),
                    "q_before": round(q_before, 9),
                    "q_after": round(q_after, 9),
                    "gain": 0.0,
                }
            )
            break

        # Phase 2: contract communities into super-nodes preserving exact 2m & Q
        groups: dict[int, list[str]] = defaultdict(list)
        for u in cur_nodes:
            groups[comm_of[u]].append(u)
        ordered_groups = sorted(groups.values(), key=lambda g: g[0])

        old_to_new: dict[str, str] = {}
        new_nodes: list[str] = []
        new_super_to_orig: dict[str, list[str]] = {}
        for new_idx, grp in enumerate(ordered_groups):
            new_id = f"c{new_idx}"
            new_nodes.append(new_id)
            members: list[str] = []
            for old_u in grp:
                old_to_new[old_u] = new_id
                members.extend(super_to_orig[old_u])
            new_super_to_orig[new_id] = sorted(members)

        new_adj: dict[str, dict[str, float]] = {nid: {} for nid in new_nodes}
        for u in cur_nodes:
            nu = old_to_new[u]
            for v, w in cur_adj[u].items():
                nv = old_to_new[v]
                if nu != nv:
                    new_adj[nu][nv] = new_adj[nu].get(nv, 0.0) + w
                elif u == v:
                    new_adj[nu][nu] = new_adj[nu].get(nu, 0.0) + w
                elif u < v:
                    new_adj[nu][nu] = new_adj[nu].get(nu, 0.0) + w

        q_after = _compute_modularity_internal(
            cur_nodes, cur_adj, comm_of, res
        )
        gain = q_after - q_before
        history.append(
            {
                "pass": pass_idx,
                "nodes": len(cur_nodes),
                "communities": len(new_nodes),
                "q_before": round(q_before, 9),
                "q_after": round(q_after, 9),
                "gain": round(gain, 9),
            }
        )

        # Keep contraction if it did not reduce modularity
        if len(new_nodes) < len(cur_nodes) and gain >= -1e-12:
            cur_nodes = new_nodes
            cur_adj = new_adj
            super_to_orig = new_super_to_orig
        else:
            break

        if gain <= eps or len(cur_nodes) <= 1:
            break

    # Map back to original uncontracted graph nodes
    raw_final: dict[str, str] = {}
    for super_id, members in super_to_orig.items():
        for m in members:
            raw_final[m] = super_id
    communities, clusters = _canonicalize_communities(orig_nodes, raw_final)
    final_q = _compute_modularity_internal(orig_nodes, orig_adj, communities, res)

    return {
        "communities": communities,
        "clusters": clusters,
        "modularity": float(final_q),
        "resolution": res,
        "passes": passes_run,
        "community_count": len(clusters),
        "history": history,
        "m_total_weight": float(m_total),
    }


# ---------------------------------------------------------------------------
# 4. Cycle detection (iterative Tarjan SCC)
# ---------------------------------------------------------------------------


def detect_cell_import_cycles(
    cell_assignment: Mapping[str, int],
    directed_edges: Sequence[Mapping[str, Any]],
) -> list[list[int]]:
    """Return sorted list of non-trivial SCCs (size >= 2) in cell import graph."""
    adj: dict[int, set[int]] = defaultdict(set)
    nodes: set[int] = set()
    for cid in cell_assignment.values():
        nodes.add(int(cid))
    for edge in directed_edges:
        src = str(edge.get("source", ""))
        tgt = str(edge.get("target", ""))
        if src not in cell_assignment or tgt not in cell_assignment:
            continue
        cu = int(cell_assignment[src])
        cv = int(cell_assignment[tgt])
        nodes.add(cu)
        nodes.add(cv)
        if cu != cv:
            adj[cu].add(cv)

    sorted_adj: dict[int, list[int]] = {u: sorted(adj.get(u, ())) for u in sorted(nodes)}
    index_counter = 0
    indices: dict[int, int] = {}
    lowlink: dict[int, int] = {}
    on_stack: set[int] = set()
    stack: list[int] = []
    sccs: list[list[int]] = []

    for start in sorted(nodes):
        if start in indices:
            continue
        # Explicit call stack: (node, neighbor_index)
        call_stack: list[tuple[int, int]] = [(start, 0)]
        indices[start] = index_counter
        lowlink[start] = index_counter
        index_counter += 1
        stack.append(start)
        on_stack.add(start)

        while call_stack:
            u, ni = call_stack[-1]
            nbrs = sorted_adj[u]
            if ni < len(nbrs):
                call_stack[-1] = (u, ni + 1)
                v = nbrs[ni]
                if v not in indices:
                    indices[v] = index_counter
                    lowlink[v] = index_counter
                    index_counter += 1
                    stack.append(v)
                    on_stack.add(v)
                    call_stack.append((v, 0))
                elif v in on_stack:
                    if indices[v] < lowlink[u]:
                        lowlink[u] = indices[v]
            else:
                call_stack.pop()
                if lowlink[u] == indices[u]:
                    comp: list[int] = []
                    while True:
                        w = stack.pop()
                        on_stack.remove(w)
                        comp.append(w)
                        if w == u:
                            break
                    if len(comp) >= 2:
                        sccs.append(sorted(comp))
                if call_stack:
                    parent = call_stack[-1][0]
                    if lowlink[u] < lowlink[parent]:
                        lowlink[parent] = lowlink[u]

    sccs.sort()
    return sccs


# ---------------------------------------------------------------------------
# 5. Monolith Louvain strangler split planner
# ---------------------------------------------------------------------------


def _build_prefix_baseline_assignment(
    nodes: Sequence[str],
    target_k: int,
) -> dict[str, int]:
    """Naive baseline grouping symbols by first name prefix (or alpha buckets)."""
    if not nodes:
        return {}
    prefix_groups: dict[str, list[str]] = defaultdict(list)
    for n in sorted(nodes):
        stripped = n.lstrip("_") or n
        token = stripped.split("_", 1)[0].lower()
        prefix_groups[token].append(n)
    if len(prefix_groups) >= 2:
        ordered = sorted(prefix_groups.values(), key=lambda g: g[0])
    else:
        k = max(1, min(target_k, len(nodes)))
        sorted_nodes = sorted(nodes)
        ordered = [[] for _ in range(k)]
        for i, n in enumerate(sorted_nodes):
            ordered[min(k - 1, (i * k) // len(sorted_nodes))].append(n)
    assignment: dict[str, int] = {}
    for cid, grp in enumerate(ordered):
        for n in grp:
            assignment[n] = cid
    return assignment


def _build_even_baseline_assignment(
    nodes: Sequence[str],
    node_meta: Mapping[str, Mapping[str, Any]],
    target_k: int,
) -> dict[str, int]:
    """Naive baseline splitting symbols into k contiguous source-order chunks."""
    if not nodes:
        return {}
    ordered_nodes = sorted(
        nodes,
        key=lambda n: (int(node_meta.get(n, {}).get("start_line", 0)), n),
    )
    k = max(1, min(target_k, len(ordered_nodes)))
    assignment: dict[str, int] = {}
    for i, n in enumerate(ordered_nodes):
        assignment[n] = min(k - 1, (i * k) // len(ordered_nodes))
    return assignment


def plan_louvain_strangler_split(
    target_file: str | Path,
    *,
    repo_path: str | Path = ".",
    resolution: float = 1.0,
    min_loc: int = 800,
    cells_dir: str | Path | None = None,
    ops_dir: Path | str | None = None,
    dry_run: bool = False,
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Plan a cycle-free, export-preserving Louvain strangler split for a Python file."""
    repo_root = Path(repo_path).resolve()
    tpath = Path(target_file)
    if not tpath.is_absolute():
        tpath = (repo_root / tpath).resolve()
    else:
        tpath = tpath.resolve()

    sym_graph = build_python_symbol_graph(tpath, include_private=True)
    nodes: list[str] = sym_graph["nodes"]
    adjacency: dict[str, dict[str, float]] = sym_graph["adjacency"]
    directed_edges: list[dict[str, Any]] = sym_graph["directed_edges"]
    node_meta: dict[str, dict[str, Any]] = sym_graph["node_meta"]
    total_loc: int = int(sym_graph["total_loc"])
    has_all: bool = bool(sym_graph["has_all"])
    original_all_exports: list[str] = list(sym_graph["all_exports"])
    public_exports: list[str] = list(sym_graph["public_exports"])

    # Partition connected vs isolated degree-0 symbols
    connected_nodes = [n for n in nodes if adjacency.get(n)]
    isolated_nodes = [n for n in nodes if not adjacency.get(n)]

    cell_assignment: dict[str, int] = {}
    cell_labels: dict[int, str] = {}
    louvain_result: dict[str, Any] = {}
    hoisted_shared_symbols: list[str] = []
    merged_cycle_groups: list[list[int]] = []

    if connected_nodes:
        sub_adj = {
            u: {v: w for v, w in adjacency[u].items() if v in connected_nodes}
            for u in connected_nodes
        }
        louvain_result = louvain_communities(
            {"nodes": connected_nodes, "adjacency": sub_adj},
            resolution=resolution,
        )
        for n, cid in louvain_result["communities"].items():
            cell_assignment[n] = int(cid)
            cell_labels[int(cid)] = f"cell_{int(cid):02d}"
        if isolated_nodes:
            iso_cid = (max(cell_assignment.values()) + 1) if cell_assignment else 0
            for n in isolated_nodes:
                cell_assignment[n] = iso_cid
            cell_labels[iso_cid] = "_constants_and_helpers"
    else:
        louvain_result = louvain_communities(
            {"nodes": nodes, "adjacency": adjacency},
            resolution=resolution,
        )
        for n, cid in louvain_result["communities"].items():
            cell_assignment[n] = int(cid)
            cell_labels[int(cid)] = f"cell_{int(cid):02d}"

    # Build directed adjacency between symbols for cycle resolution
    sym_out: dict[str, set[str]] = defaultdict(set)
    sym_in: dict[str, set[str]] = defaultdict(set)
    for edge in directed_edges:
        s = str(edge["source"])
        t = str(edge["target"])
        if s != t:
            sym_out[s].add(t)
            sym_in[t].add(s)

    # Resolve all cross-cell import cycles deterministically
    cycles = detect_cell_import_cycles(cell_assignment, directed_edges)
    if cycles:
        # Phase 1: hoist shared leaf helper symbols inside cycle SCCs
        shared_cid = (max(cell_assignment.values()) + 1) if cell_assignment else 0
        for scc in cycles:
            scc_set = set(scc)
            scc_syms = sorted(
                n for n, c in cell_assignment.items() if c in scc_set
            )
            for sym in scc_syms:
                referrers = {
                    cell_assignment[src]
                    for src in sym_in.get(sym, ())
                    if src in cell_assignment and cell_assignment[src] in scc_set
                }
                outgoing_to_scc = any(
                    cell_assignment.get(tgt) in scc_set
                    for tgt in sym_out.get(sym, ())
                )
                if len(referrers) >= 2 and not outgoing_to_scc:
                    cell_assignment[sym] = shared_cid
                    cell_labels[shared_cid] = "_shared"
                    hoisted_shared_symbols.append(sym)

        cycles = detect_cell_import_cycles(cell_assignment, directed_edges)

    # Phase 2: iteratively merge any remaining non-trivial SCCs
    while cycles:
        scc = cycles[0]
        target_cid = scc[0]
        merged_cycle_groups.append(list(scc))
        scc_set = set(scc)
        for n, c in list(cell_assignment.items()):
            if c in scc_set:
                cell_assignment[n] = target_cid
        cycles = detect_cell_import_cycles(cell_assignment, directed_edges)

    # Canonicalize cell IDs while keeping descriptive labels
    groups_by_cid: dict[int, list[str]] = defaultdict(list)
    for n in sorted(cell_assignment):
        groups_by_cid[cell_assignment[n]].append(n)
    ordered_cids = sorted(groups_by_cid.keys(), key=lambda c: groups_by_cid[c][0])
    final_assignment: dict[str, int] = {}
    final_labels: dict[int, str] = {}
    for new_cid, old_cid in enumerate(ordered_cids):
        for n in groups_by_cid[old_cid]:
            final_assignment[n] = new_cid
        old_lbl = cell_labels.get(old_cid, "")
        if old_lbl in ("_shared", "_constants_and_helpers"):
            final_labels[new_cid] = old_lbl
        else:
            final_labels[new_cid] = f"cell_{new_cid:02d}"

    remaining_cycles = detect_cell_import_cycles(final_assignment, directed_edges)

    # Compute facade and cell paths
    stem = tpath.stem
    eff_cells_dir = (
        (
            Path(cells_dir).resolve()
            if Path(cells_dir).is_absolute()
            else (repo_root / cells_dir).resolve()
        )
        if cells_dir is not None
        else (tpath.parent / f"_{stem}_cells")
    )
    try:
        target_rel = tpath.relative_to(repo_root).as_posix()
    except ValueError:
        target_rel = tpath.as_posix()
    try:
        cells_dir_rel = eff_cells_dir.relative_to(repo_root).as_posix()
    except ValueError:
        cells_dir_rel = eff_cells_dir.as_posix()

    cells: list[dict[str, Any]] = []
    facade_exports_set: set[str] = set()
    facade_import_lines: list[str] = [
        f'"""Backward-compatible facade re-exporting symbols from {cells_dir_rel}."""',
        "",
    ]

    for cid in sorted(final_labels):
        members = sorted(n for n, c in final_assignment.items() if c == cid)
        label = final_labels[cid]
        cell_module = f"{label}"
        cell_loc = sum(int(node_meta.get(m, {}).get("loc", 1)) for m in members)
        cell_exports = sorted(
            m for m in members if m in set(public_exports)
        )
        facade_exports_set.update(cell_exports)
        cells.append(
            {
                "cell_id": cid,
                "name": cell_module,
                "path": f"{cells_dir_rel}/{cell_module}.py",
                "symbols": members,
                "exports": cell_exports,
                "symbol_count": len(members),
                "loc": cell_loc,
            }
        )
        if cell_exports:
            joined = ", ".join(cell_exports)
            facade_import_lines.append(
                f"from .{eff_cells_dir.name}.{cell_module} import {joined}"
            )

    expected_exports = original_all_exports if has_all else public_exports
    expected_set = set(expected_exports)
    all_exports_preserved = expected_set.issubset(facade_exports_set)
    preservation_ratio = (
        1.0
        if not expected_set
        else round(len(expected_set & facade_exports_set) / len(expected_set), 6)
    )

    facade_all_list = sorted(expected_set)
    facade_import_lines.append("")
    facade_import_lines.append("__all__ = [")
    for name in facade_all_list:
        facade_import_lines.append(f'    "{name}",')
    facade_import_lines.append("]")
    facade_source_preview = "\n".join(facade_import_lines) + "\n"

    # Graph quality metrics & baselines
    full_graph = {"nodes": nodes, "adjacency": adjacency}
    modularity_q = compute_modularity(full_graph, final_assignment, resolution=resolution)
    cut_ratio = compute_cut_ratio(full_graph, final_assignment)

    edge_count = 0
    cross_cell_edge_count = 0
    for u in nodes:
        for v in adjacency.get(u, ()):
            if u < v:
                edge_count += 1
                if final_assignment[u] != final_assignment[v]:
                    cross_cell_edge_count += 1

    non_shared_k = max(
        1,
        sum(
            1
            for c in cells
            if c["name"] not in ("_shared", "_constants_and_helpers")
        ),
    )

    prefix_assign = _build_prefix_baseline_assignment(nodes, non_shared_k)
    prefix_q = compute_modularity(full_graph, prefix_assign, resolution=resolution)
    prefix_cut = compute_cut_ratio(full_graph, prefix_assign)
    prefix_red = (
        0.0
        if prefix_cut <= 0.0
        else round((prefix_cut - cut_ratio) / prefix_cut * 100.0, 2)
    )
    baseline_prefix_split = {
        "cell_count": len(set(prefix_assign.values())),
        "modularity_q": round(prefix_q, 6),
        "cut_ratio": round(prefix_cut, 6),
        "cut_ratio_reduction_pct": prefix_red,
    }

    even_assign = _build_even_baseline_assignment(nodes, node_meta, non_shared_k)
    even_q = compute_modularity(full_graph, even_assign, resolution=resolution)
    even_cut = compute_cut_ratio(full_graph, even_assign)
    even_red = (
        0.0
        if even_cut <= 0.0
        else round((even_cut - cut_ratio) / even_cut * 100.0, 2)
    )
    baseline_even_split = {
        "cell_count": len(set(even_assign.values())),
        "modularity_q": round(even_q, 6),
        "cut_ratio": round(even_cut, 6),
        "cut_ratio_reduction_pct": even_red,
    }

    receipt = None
    if emit_ledger:
        receipt = _emit_architect_decision_effect(
            action="plan_louvain_strangler_split",
            consumer_id="fractalpus.architect.strangler_applier",
            activation_mechanism=f"{ORGAN_ID}:plan_louvain_strangler_split",
            before=f"monolith:{target_rel}:loc={total_loc}",
            after=(
                f"cells={len(cells)},Q={modularity_q:.4f},"
                f"cut={cut_ratio:.4f},cycles={len(remaining_cycles)}"
            ),
            receipt_id=f"louvain_split:{tpath.name}:cells={len(cells)}",
            effective=all_exports_preserved and len(remaining_cycles) == 0,
            ops_dir=ops_dir,
            dry_run=dry_run,
            explicit_ops_dir=(ops_dir is not None),
            detail={
                "target_file": target_rel,
                "cell_count": len(cells),
                "modularity_q": round(modularity_q, 6),
                "cut_ratio": round(cut_ratio, 6),
                "cycle_count": len(remaining_cycles),
            },
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "organ_id": ORGAN_ID,
        "target_file": target_rel,
        "total_loc": total_loc,
        "exceeds_monolith_threshold": total_loc >= int(min_loc),
        "facade_path": target_rel,
        "cells_dir": cells_dir_rel,
        "cells": cells,
        "facade_exports": sorted(facade_exports_set),
        "original_all_exports": original_all_exports,
        "all_exports_preserved": all_exports_preserved,
        "all_export_preservation_ratio": preservation_ratio,
        "facade_source_preview": facade_source_preview,
        "modularity_q": round(modularity_q, 6),
        "cut_ratio": round(cut_ratio, 6),
        "edge_count": edge_count,
        "cross_cell_edge_count": cross_cell_edge_count,
        "baseline_prefix_split": baseline_prefix_split,
        "baseline_even_split": baseline_even_split,
        "cut_ratio_reduction_pct": even_red,
        "import_cycles": remaining_cycles,
        "cycle_count": len(remaining_cycles),
        "cycle_resolution": {
            "hoisted_shared_symbols": sorted(hoisted_shared_symbols),
            "merged_cycle_groups": merged_cycle_groups,
        },
        "louvain_passes": louvain_result.get("passes", 0),
        "decision_receipt": receipt,
    }


# ---------------------------------------------------------------------------
# 6. Amdahl speedup law with coordination cost (ZERO static caps)
# ---------------------------------------------------------------------------


def default_coordination_cost(
    n: int,
    *,
    alpha: float = 0.001,
    beta: float = 0.00005,
    cross_lane_edge_ratio: float = 0.0,
) -> float:
    """Default super-linear coordination overhead c(n) for n parallel lanes."""
    a = _require_finite(alpha, "alpha")
    b = _require_finite(beta, "beta")
    r = _require_finite(cross_lane_edge_ratio, "cross_lane_edge_ratio")
    if n <= 1:
        return 0.0
    return float(
        a * (n - 1)
        + b * (n * (n - 1) / 2.0)
        + 0.05 * max(0.0, r) * (n - 1)
    )


def amdahl_speedup(
    parallel_fraction: float,
    lanes: int,
    *,
    coord_cost: float | Callable[[int], float] | None = None,
) -> float:
    """Compute Amdahl speedup S(N) = 1 / ((1 - p) + p/N + c)."""
    p = _require_finite(parallel_fraction, "parallel_fraction")
    if p < 0.0 or p > 1.0:
        raise ValueError(f"parallel_fraction must be in [0, 1], got {p}")
    n = int(lanes)
    if n < 1:
        raise ValueError(f"lanes must be >= 1, got {n}")
    if n == 1:
        c = 0.0
    elif coord_cost is None:
        c = default_coordination_cost(n)
    elif callable(coord_cost):
        c = _require_finite(coord_cost(n), "coordination cost")
    else:
        c = _require_finite(coord_cost, "coordination cost")
    if c < 0.0:
        raise ValueError(f"coordination cost must be >= 0, got {c}")
    denom = (1.0 - p) + (p / float(n)) + c
    if not math.isfinite(denom) or denom <= 0.0:
        raise ValueError("Amdahl denominator must be finite and positive")
    return float(1.0 / denom)


def find_optimal_lane_count(
    parallel_fraction: float,
    max_feasible_lanes: int,
    *,
    coord_cost_fn: Callable[[int], float] | None = None,
) -> dict[str, Any]:
    """Evaluate every N in [1, max_feasible_lanes] to find Amdahl optimum N*."""
    p = _require_finite(parallel_fraction, "parallel_fraction")
    if p < 0.0 or p > 1.0:
        raise ValueError(f"parallel_fraction must be in [0, 1], got {p}")
    limit = int(max_feasible_lanes)
    if limit < 1:
        raise ValueError(f"max_feasible_lanes must be >= 1, got {limit}")

    eff_cost_fn = coord_cost_fn if coord_cost_fn is not None else default_coordination_cost
    curve: list[dict[str, Any]] = []
    best_n = 1
    best_s = -1.0

    for n in range(1, limit + 1):
        c = 0.0 if n == 1 else _require_finite(eff_cost_fn(n), f"coordination cost for n={n}")
        if c < 0.0:
            raise ValueError(f"coordination cost must be >= 0, got {c} for n={n}")
        s = amdahl_speedup(p, n, coord_cost=c)
        curve.append({"lanes": n, "speedup": round(s, 9), "coord_cost": round(c, 9)})
        if s > best_s:
            best_s = s
            best_n = n

    return {
        "optimal_lanes": best_n,
        "max_speedup": float(best_s),
        "parallel_fraction": p,
        "serial_fraction": float(1.0 - p),
        "max_feasible_lanes": limit,
        "speedup_curve": curve,
    }


# ---------------------------------------------------------------------------
# 7. Amdahl-optimal Louvain swarm task decomposer
# ---------------------------------------------------------------------------


def _connected_components(
    nodes: Sequence[str],
    adj: Mapping[str, Mapping[str, float]],
) -> list[list[str]]:
    visited: set[str] = set()
    components: list[list[str]] = []
    for start in sorted(nodes):
        if start in visited:
            continue
        comp: list[str] = []
        stack = [start]
        visited.add(start)
        while stack:
            u = stack.pop()
            comp.append(u)
            for v in sorted(adj.get(u, ())):
                if v not in visited and v != u:
                    visited.add(v)
                    stack.append(v)
        components.append(sorted(comp))
    return components


_GLOB_META_RE = re.compile(r"([\[\]*?])")


def _escape_glob_literal(path: str) -> str:
    """Escape glob metacharacters so a relative POSIX path matches itself literally."""
    return _GLOB_META_RE.sub(r"[\1]", path)


def _has_glob_meta(path: str) -> bool:
    """Return True if path contains fnmatch/glob metacharacters."""
    return bool(_GLOB_META_RE.search(path))


def _looks_like_file_path(node: str) -> bool:
    return ("/" in node) or ("\\" in node) or ("." in node and not node.startswith("."))


def _verify_disjoint_sets(lane_items: Sequence[tuple[str, Sequence[str]]]) -> tuple[int, float]:
    """Fail-closed exact overlap check across lanes. Returns (overlap_count, ratio)."""
    owner_of: dict[str, str] = {}
    overlaps = 0
    total_refs = 0
    for lane_id, items in lane_items:
        for item in items:
            total_refs += 1
            prev = owner_of.get(item)
            if prev is not None and prev != lane_id:
                overlaps += 1
            else:
                owner_of[item] = lane_id
    ratio = 0.0 if total_refs == 0 else float(overlaps / total_refs)
    return overlaps, ratio


def decompose_swarm_tasks(
    repo_path: str | Path | None = None,
    *,
    graph: Mapping[str, Any] | None = None,
    target_files: Sequence[str] | None = None,
    lanes: Sequence[Mapping[str, Any]] | None = None,
    exclude_tests: bool = True,
    max_depth: int = 3,
    resolution: float = 1.0,
    coord_cost_fn: Callable[[int], float] | None = None,
    alpha: float = 0.001,
    beta: float = 0.00005,
    epic_issue: int | str | None = None,
    parent_cid: str = "",
    ops_dir: Path | str | None = None,
    dry_run: bool = False,
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Decompose a repo or symbol graph into Amdahl-optimal disjoint swarm lanes."""
    if repo_path is None and graph is None:
        raise ValueError("Either repo_path or graph must be provided")
    res = _require_finite(resolution, "resolution")
    if res < 0.0:
        raise ValueError(f"resolution must be >= 0, got {res}")
    a = _require_finite(alpha, "alpha")
    b = _require_finite(beta, "beta")
    if a < 0.0:
        raise ValueError(f"alpha must be >= 0, got {a}")
    if b < 0.0:
        raise ValueError(f"beta must be >= 0, got {b}")

    repo_root_str = str(Path(repo_path).resolve()) if repo_path is not None else ""
    raw_repo_files: set[str] = set()
    if graph is None:
        built = build_cross_file_symbol_graph(
            repo_path,  # type: ignore[arg-type]
            target_files=target_files,
            exclude_tests=exclude_tests,
            max_depth=max_depth,
        )
        repo_root_str = built["repo_root"]
        raw_repo_files = set(built.get("raw_graph", {}).get("files", ()))
        nodes, adj = _normalize_graph_adjacency(built)
    else:
        nodes, adj = _normalize_graph_adjacency(graph)

    if not nodes:
        empty_res: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "organ_id": ORGAN_ID,
            "repo_root": repo_root_str,
            "optimal_lanes": 0,
            "max_feasible_lanes": 0,
            "max_speedup": 0.0,
            "parallel_fraction": 1.0,
            "serial_fraction": 0.0,
            "speedup_curve": [],
            "modularity_q": 0.0,
            "cross_lane_edge_ratio": 0.0,
            "symbol_overlap_ratio": 0.0,
            "glob_overlap_ratio": 0.0,
            "overlap_count": 0,
            "disjoint_verified": True,
            "lanes": [],
            "conversations": [],
            "conflict_cones_report": None,
            "decision_receipt": None,
        }
        return empty_res

    louvain = louvain_communities({"nodes": nodes, "adjacency": adj}, resolution=resolution)
    clusters: list[list[str]] = louvain["clusters"]
    comm_map: dict[str, int] = louvain["communities"]
    k_max = len(clusters)

    # Derive parallel_fraction and serial_fraction from graph structure
    total_w = 0.0
    external_w = 0.0
    for u in nodes:
        cu = comm_map[u]
        for v, w in adj.get(u, ()).items() if isinstance(adj.get(u), Mapping) else ():
            if u < v:
                total_w += w
                if comm_map[v] != cu:
                    external_w += w

    if total_w <= 0.0:
        serial_fraction = 0.0
        parallel_fraction = 1.0
        cut_r = 0.0
    else:
        cut_r = external_w / total_w
        max_cluster_size = max(len(c) for c in clusters)
        hub_share_excess = max(
            0.0, (max_cluster_size / len(nodes)) - (1.0 / max(1, len(nodes)))
        )
        if cut_r == 0.0:
            # Disconnected components: include per-node baseline workload (1.0)
            # plus internal edge weight so isolated tasks contribute to parallelism.
            comps = _connected_components(nodes, adj)
            max_comp_work = 0.0
            for comp in comps:
                cset = set(comp)
                cw = 0.0
                for u in comp:
                    for v, w in adj[u].items():
                        if u < v and v in cset:
                            cw += w
                comp_work = float(len(comp)) + cw
                if comp_work > max_comp_work:
                    max_comp_work = comp_work
            total_work = float(len(nodes)) + total_w
            serial_fraction = min(1.0, max(0.0, max_comp_work / total_work))
        else:
            serial_fraction = min(1.0, max(0.0, 0.5 * cut_r + 0.5 * hub_share_excess))
        parallel_fraction = max(0.0, min(1.0, 1.0 - serial_fraction))

    if coord_cost_fn is None:
        def eff_coord_fn(n: int) -> float:
            return default_coordination_cost(
                n,
                alpha=alpha,
                beta=beta,
                cross_lane_edge_ratio=cut_r,
            )
    else:
        eff_coord_fn = coord_cost_fn

    amdahl = find_optimal_lane_count(
        parallel_fraction,
        max_feasible_lanes=k_max,
        coord_cost_fn=eff_coord_fn,
    )
    optimal_lanes: int = int(amdahl["optimal_lanes"])

    # Group atomic Louvain clusters into optimal_lanes lanes via LPT load balancing
    # Never split a Louvain cluster across lanes.
    if optimal_lanes >= k_max:
        lane_clusters: list[list[str]] = [list(c) for c in clusters]
    else:
        sorted_clusters = sorted(clusters, key=lambda c: (-len(c), c[0]))
        lane_buckets: list[list[str]] = [[] for _ in range(optimal_lanes)]
        lane_loads: list[int] = [0] * optimal_lanes
        for cl in sorted_clusters:
            # Pick lightest bucket (tie-break by lowest index)
            target_idx = min(range(optimal_lanes), key=lambda i: (lane_loads[i], i))
            lane_buckets[target_idx].extend(cl)
            lane_loads[target_idx] += len(cl)
        lane_clusters = [sorted(b) for b in lane_buckets if b]

    # Build owned_globs: keep target_files literal and guard directory globs
    all_are_files = all(_looks_like_file_path(n) for n in nodes)
    node_set = set(nodes)
    all_repo_files = (raw_repo_files | node_set) if graph is None else node_set
    excluded_files = all_repo_files - node_set
    if all_are_files:
        if target_files is not None:
            compiled_globs = [
                [_escape_glob_literal(p) for p in grp] for grp in lane_clusters
            ]
        else:
            from fractalpus.architect.ast_conflict_cones import _match_glob
            from fractalpus.architect.wave_partitioner import _compile_disjoint_globs

            candidate_globs = _compile_disjoint_globs(lane_clusters)
            compiled_globs = []
            for grp, globs in zip(lane_clusters, candidate_globs):
                has_meta = any(_has_glob_meta(p) for p in grp)
                matches_excluded = bool(excluded_files) and any(
                    pat.endswith("/**") and any(_match_glob(ex, pat) for ex in excluded_files)
                    for pat in globs
                )
                if has_meta or matches_excluded:
                    compiled_globs.append([_escape_glob_literal(p) for p in grp])
                else:
                    compiled_globs.append(globs)
    else:
        compiled_globs = [list(grp) for grp in lane_clusters]

    # Verify strict 0.00% symbol overlap and 0.00% glob overlap (fail-closed)
    sym_overlaps, sym_overlap_ratio = _verify_disjoint_sets(
        [(f"lane-{i:02d}", grp) for i, grp in enumerate(lane_clusters)]
    )
    exact_glob_overlaps, exact_glob_ratio = _verify_disjoint_sets(
        [(f"lane-{i:02d}", globs) for i, globs in enumerate(compiled_globs)]
    )
    semantic_glob_overlaps = 0
    unselected_glob_matches = 0
    if all_are_files:
        from fractalpus.architect.ast_conflict_cones import _match_glob

        all_known_files = sorted(all_repo_files)
        for fpath in all_known_files:
            matched_lanes = [
                lid
                for lid, globs in enumerate(compiled_globs)
                if any(_match_glob(fpath, pat) for pat in globs)
            ]
            if len(matched_lanes) > 1:
                semantic_glob_overlaps += 1
            if target_files is not None and fpath in excluded_files and matched_lanes:
                unselected_glob_matches += 1
        sem_ratio = (
            0.0
            if not all_known_files
            else float(semantic_glob_overlaps / len(all_known_files))
        )
        glob_overlaps = exact_glob_overlaps + semantic_glob_overlaps
        glob_overlap_ratio = max(exact_glob_ratio, sem_ratio)
    else:
        glob_overlaps = exact_glob_overlaps
        glob_overlap_ratio = exact_glob_ratio
    total_overlaps = sym_overlaps + glob_overlaps + unselected_glob_matches
    if total_overlaps > 0:
        raise ValueError(
            f"Disjointness verification failed: symbol_overlaps={sym_overlaps}, "
            f"glob_overlaps={glob_overlaps}, "
            f"unselected_glob_matches={unselected_glob_matches}"
        )

    # Final lane assignment metrics
    final_assign: dict[str, int] = {}
    for lid, grp in enumerate(lane_clusters):
        for n in grp:
            final_assign[n] = lid
    cross_lane_edge_ratio = compute_cut_ratio({"nodes": nodes, "adjacency": adj}, final_assign)
    final_modularity_q = compute_modularity(
        {"nodes": nodes, "adjacency": adj}, final_assign, resolution=resolution
    )

    out_lanes: list[dict[str, Any]] = []
    conversations: list[dict[str, Any]] = []
    for lid, (grp, globs) in enumerate(zip(lane_clusters, compiled_globs)):
        slot_id = f"lane-{lid + 1:02d}"
        lane_entry: dict[str, Any] = {
            "lane_id": slot_id,
            "lane_index": lid,
            "nodes": grp,
            "owned_globs": globs,
            "node_count": len(grp),
            "parent_cid": parent_cid,
            "epic_issue": epic_issue,
        }
        out_lanes.append(lane_entry)
        conversations.append(
            {
                "slot": slot_id,
                "owned_globs": globs,
                "node_count": len(grp),
                "epic_issue": epic_issue,
                "parent_cid": parent_cid,
            }
        )

    # Optional conflict cones analysis when repo_path is provided
    conflict_cones_report: dict[str, Any] | None = None
    if repo_path is not None and (lanes is not None or all_are_files):
        try:
            from fractalpus.architect.ast_conflict_cones import analyze_conflict_cones

            target_lanes_for_cones = (
                list(lanes)
                if lanes is not None
                else [
                    {"lane": item["lane_id"], "owned_globs": item["owned_globs"]}
                    for item in out_lanes
                ]
            )
            conflict_cones_report = analyze_conflict_cones(
                repo_path,
                target_lanes_for_cones,
                exclude_tests=exclude_tests,
                max_depth=max_depth,
                emit_ledger=False,
            )
        except Exception:
            conflict_cones_report = None

    receipt = None
    if emit_ledger:
        receipt = _emit_architect_decision_effect(
            action="decompose_swarm_tasks",
            consumer_id="fractalpus.architect.wave_compiler",
            activation_mechanism=f"{ORGAN_ID}:decompose_swarm_tasks",
            before=f"nodes={len(nodes)},base_clusters={k_max}",
            after=(
                f"optimal_lanes={len(out_lanes)},speedup={amdahl['max_speedup']:.4f},"
                f"p={parallel_fraction:.4f},Q={final_modularity_q:.4f}"
            ),
            receipt_id=f"decompose:{Path(repo_root_str).name or 'graph'}:lanes={len(out_lanes)}",
            effective=True,
            ops_dir=ops_dir,
            dry_run=dry_run,
            explicit_ops_dir=(ops_dir is not None),
            detail={
                "node_count": len(nodes),
                "base_clusters": k_max,
                "optimal_lanes": len(out_lanes),
                "max_speedup": round(amdahl["max_speedup"], 6),
                "parallel_fraction": round(parallel_fraction, 6),
                "modularity_q": round(final_modularity_q, 6),
                "cross_lane_edge_ratio": round(cross_lane_edge_ratio, 6),
            },
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "organ_id": ORGAN_ID,
        "repo_root": repo_root_str,
        "optimal_lanes": len(out_lanes),
        "max_feasible_lanes": k_max,
        "max_speedup": float(amdahl["max_speedup"]),
        "parallel_fraction": float(parallel_fraction),
        "serial_fraction": float(serial_fraction),
        "speedup_curve": amdahl["speedup_curve"],
        "modularity_q": round(final_modularity_q, 6),
        "cross_lane_edge_ratio": round(cross_lane_edge_ratio, 6),
        "symbol_overlap_ratio": sym_overlap_ratio,
        "glob_overlap_ratio": glob_overlap_ratio,
        "overlap_count": total_overlaps,
        "disjoint_verified": True,
        "lanes": out_lanes,
        "conversations": conversations,
        "conflict_cones_report": conflict_cones_report,
        "decision_receipt": receipt,
    }


__all__ = [
    "SCHEMA_VERSION",
    "ORGAN_ID",
    "amdahl_speedup",
    "build_cross_file_symbol_graph",
    "build_python_symbol_graph",
    "compute_cut_ratio",
    "compute_modularity",
    "decompose_swarm_tasks",
    "default_coordination_cost",
    "detect_cell_import_cycles",
    "find_optimal_lane_count",
    "louvain_communities",
    "plan_louvain_strangler_split",
]
