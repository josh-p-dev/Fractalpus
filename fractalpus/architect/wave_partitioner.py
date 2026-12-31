"""Amdahl-aware auto-disjoint wave partitioner for Fractalpus Architect.

Pure Python 3.10+ stdlib module that partitions a repository (or explicit
target file set) into provably disjoint parallel swarm lanes using:
- Polyglot AST/import coupling edges from ``ast_conflict_cones``
- Git co-modification & contention metrics from ``contention_radar``
- Monolith lock isolation with strangler-fig pre-split recommendations
- Directory-ownership trie glob compilation with fail-closed overlap checks
- Fail-open specialization bridge for per-lane archetype/domain hints
"""

from __future__ import annotations

from collections import defaultdict
import os
from pathlib import Path
import posixpath
import re
from typing import Any, Mapping, Sequence

from fractalpus.architect._source_paths import _path_within_root
from fractalpus.architect.contention_radar import (
    SKIP_DIRS,
    TEST_DIRS,
    _is_test_file,
    scan_contention,
)

SCHEMA_VERSION = "1.0"
AST_EDGE_WEIGHT = 3.0
STRONG_COUPLING_THRESHOLD = 2.5
COMOD_WEIGHT_PER_COMMIT = 1.5
COMOD_WEIGHT_CEILING = 5.0
BARREL_BASENAMES: frozenset[str] = frozenset(
    {
        "__init__.py",
        "mod.rs",
        "index.ts",
        "index.js",
        "index.tsx",
        "index.jsx",
        "package.json",
    }
)

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")


class _UnionFind:
    """Deterministic disjoint-set structure with path compression."""

    def __init__(self, items: Sequence[str]) -> None:
        self._parent: dict[str, str] = {item: item for item in items}

    def find(self, x: str) -> str:
        parent = self._parent
        root = x
        while parent[root] != root:
            root = parent[root]
        while parent[x] != root:
            nxt = parent[x]
            parent[x] = root
            x = nxt
        return root

    def union(self, a: str, b: str) -> None:
        ra = self.find(a)
        rb = self.find(b)
        if ra == rb:
            return
        if ra < rb:
            self._parent[rb] = ra
        else:
            self._parent[ra] = rb


def _normalize_rel_path(raw: str, *, root: Path | None = None) -> str:
    """Normalize relative paths and validate source targets when given a root."""
    cleaned = str(raw or "").strip().replace("\\", "/")
    # Reject Windows drives (including C:relative) and streams on every host.
    if not cleaned or ":" in cleaned or "\x00" in cleaned:
        return ""
    norm = posixpath.normpath(cleaned)
    if norm in ("", ".", "..") or norm.startswith("../") or norm.startswith("/"):
        return ""
    if root is not None:
        if "{" in norm or "}" in norm:
            raise ValueError(f"Brace expansion is unsupported in wave targets: {raw!r}")
        if ".." in cleaned.split("/") or not _path_within_root(root, root / norm):
            return ""
    return norm


def _discover_files(
    root: Path,
    target_files: Sequence[str] | None,
    *,
    include_tests: bool,
) -> list[str]:
    if target_files is not None:
        seen: set[str] = set()
        result: list[str] = []
        for raw in target_files:
            norm = _normalize_rel_path(raw, root=root)
            if norm and norm not in seen:
                seen.add(norm)
                result.append(norm)
        result.sort()
        return result

    found: list[str] = []
    root_str = str(root)
    for dirpath, dirnames, filenames in os.walk(root_str, topdown=True):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in SKIP_DIRS
            and (include_tests or d not in TEST_DIRS)
            and _path_within_root(root, Path(dirpath) / d)
        )
        for fname in sorted(filenames):
            if not include_tests and _is_test_file(fname):
                continue
            abs_p = Path(dirpath) / fname
            rel = os.path.relpath(str(abs_p), root_str).replace("\\", "/")
            norm = _normalize_rel_path(rel, root=root)
            if norm and abs_p.is_file():
                found.append(norm)
    found.sort()
    return found


def _make_slug(text: str, fallback: str = "lane") -> str:
    slug = _SLUG_CLEAN_RE.sub("_", str(text or "").lower()).strip("_")
    if not slug:
        return fallback
    return slug[:36].strip("_") or fallback


def _dir_ancestors(rel_path: str) -> list[str]:
    """Return all directory prefixes of rel_path, including repo root ''."""
    ancestors = [""]
    parent = posixpath.dirname(rel_path)
    if not parent or parent == ".":
        return ancestors
    parts = parent.split("/")
    for idx in range(1, len(parts) + 1):
        ancestors.append("/".join(parts[:idx]))
    return ancestors


def _compile_disjoint_globs(
    lane_file_groups: Sequence[Sequence[str]],
) -> list[list[str]]:
    """Compile each lane's files into strictly disjoint globs via directory trie.

    A lane may claim ``dir/**`` ONLY IF no other lane owns any file anywhere
    under ``dir/``. Shared directories (and repo root ``""``) emit concrete
    file paths for direct files and recurse into child subdirectories.
    """
    dir_owners: dict[str, set[int]] = defaultdict(set)
    lane_direct_files: list[dict[str, list[str]]] = []
    lane_child_dirs: list[dict[str, set[str]]] = []

    for lane_idx, group in enumerate(lane_file_groups):
        direct_map: dict[str, list[str]] = defaultdict(list)
        child_map: dict[str, set[str]] = defaultdict(set)
        for rel in group:
            ancestors = _dir_ancestors(rel)
            for anc in ancestors:
                dir_owners[anc].add(lane_idx)
            for i in range(len(ancestors) - 1):
                child_map[ancestors[i]].add(ancestors[i + 1])
            parent = ancestors[-1]
            direct_map[parent].append(rel)
        lane_direct_files.append(direct_map)
        lane_child_dirs.append(child_map)

    compiled: list[list[str]] = []
    for lane_idx in range(len(lane_file_groups)):
        globs: list[str] = []
        direct_map = lane_direct_files[lane_idx]
        child_map = lane_child_dirs[lane_idx]

        def _emit(directory: str) -> None:
            if directory != "" and len(dir_owners.get(directory, ())) == 1:
                globs.append(f"{directory}/**")
                return
            for rel in sorted(direct_map.get(directory, ())):
                globs.append(rel)
            for child in sorted(child_map.get(directory, ())):
                _emit(child)

        _emit("")
        compiled.append(sorted(dict.fromkeys(globs)))
    return compiled


def _verify_all_lanes_disjoint(
    named_globs: Sequence[tuple[str, Sequence[str]]],
    named_files: Sequence[tuple[str, Sequence[str]]] | None = None,
) -> None:
    """Fail-closed overlap check using helper verifier, pairwise glob check, and file check."""
    if named_files is not None:
        owner_by_file: dict[str, str] = {}
        for owner, lane_files in named_files:
            for rel in lane_files:
                prev_owner = owner_by_file.get(rel)
                if prev_owner is not None and prev_owner != owner:
                    raise ValueError(
                        f"Pairwise file overlap detected between {prev_owner!r} and {owner!r} on {rel!r}"
                    )
                owner_by_file[rel] = owner

    from fractalpus.specialization._helpers import _globs_overlap, _verify_disjoint_globs

    ok, reason = _verify_disjoint_globs(named_globs)
    if not ok:
        raise ValueError(f"Disjoint glob verification failed: {reason}")

    flat: list[tuple[str, str]] = []
    for owner, globs in named_globs:
        for g in globs:
            flat.append((owner, g))
    n = len(flat)
    for i in range(n):
        owner_a, glob_a = flat[i]
        for j in range(i + 1, n):
            owner_b, glob_b = flat[j]
            if owner_a == owner_b:
                continue
            if _globs_overlap(glob_a, glob_b):
                raise ValueError(
                    f"Pairwise glob overlap detected between {owner_a!r} ({glob_a!r}) "
                    f"and {owner_b!r} ({glob_b!r})"
                )


def _match_archetype_id(
    archetypes: Sequence[Any],
    *,
    task_family: str,
    owned_globs: Sequence[str],
    domains: Sequence[str],
    repo_stack: Sequence[str],
) -> str:
    if not archetypes:
        return ""
    fam_lower = task_family.strip().lower()
    glob_text = " ".join(owned_globs).lower()
    dom_set = {d.strip().lower() for d in domains if d.strip()}
    stack_set = {s.strip().lower() for s in repo_stack if s.strip()}
    best_id = ""
    best_score = 0
    for arch in archetypes:
        arch_id = str(getattr(arch, "archetype_id", "") or "")
        if not arch_id:
            continue
        score = 0
        arch_fams = tuple(str(x).lower() for x in (getattr(arch, "task_families", ()) or ()))
        if fam_lower and fam_lower in arch_fams:
            score += 4
        elif fam_lower and any(fam_lower in af or af in fam_lower for af in arch_fams):
            score += 2
        for pat in getattr(arch, "glob_patterns", ()) or ():
            pat_l = str(pat).lower()
            if pat_l and pat_l in glob_text:
                score += 2
        for kw in getattr(arch, "keywords", ()) or ():
            kw_l = str(kw).lower()
            if kw_l and (kw_l in dom_set or kw_l in glob_text):
                score += 1
        for sig in getattr(arch, "stack_signals", ()) or ():
            sig_l = str(sig).lower()
            if sig_l and (sig_l in stack_set or sig_l in dom_set):
                score += 1
        if score > best_score:
            best_score = score
            best_id = arch_id
    return best_id


def _load_specialization_context(root: Path) -> tuple[list[Any], list[str], tuple[Any, ...], Any, Any]:
    """Fail-open loader for optional specialization bridge functions."""
    try:
        from fractalpus.specialization import (
            discover_repo_domains,
            infer_task_family,
            list_builtin_archetypes,
            probe_repo_stack,
        )

        signals = list(probe_repo_stack(root))
        repo_stack = [str(getattr(s, "domain", "") or "") for s in signals if getattr(s, "domain", "")]
        archetypes = tuple(list_builtin_archetypes())
        return signals, repo_stack, archetypes, infer_task_family, discover_repo_domains
    except Exception:  # noqa: BLE001
        return [], [], (), None, None


def _recommend_specialist(
    *,
    root: Path,
    lane_title: str,
    lane_files: Sequence[str],
    owned_globs: Sequence[str],
    signals: Sequence[Any],
    repo_stack: Sequence[str],
    archetypes: Sequence[Any],
    infer_task_family_fn: Any,
    discover_repo_domains_fn: Any,
) -> dict[str, Any]:
    task_family = "general"
    domains: list[str] = []
    recommended_archetype = ""
    try:
        if infer_task_family_fn is not None:
            task_family = str(
                infer_task_family_fn(
                    None,
                    task_text=lane_title,
                    owned_globs=owned_globs,
                    repo_signals=signals,
                )
                or "general"
            )
        if discover_repo_domains_fn is not None:
            brief = " ".join(lane_files[:10])
            raw_domains = discover_repo_domains_fn(
                lane_title,
                brief,
                owned_globs=owned_globs,
                repo_stack=repo_stack,
                repo_root=root,
            )
            seen_d: set[str] = set()
            for item in raw_domains or ():
                if isinstance(item, Mapping):
                    name = str(item.get("domain") or item.get("id") or item.get("name") or "").strip()
                else:
                    name = str(item or "").strip()
                if name and name not in seen_d:
                    seen_d.add(name)
                    domains.append(name)
        recommended_archetype = _match_archetype_id(
            archetypes,
            task_family=task_family,
            owned_globs=owned_globs,
            domains=domains,
            repo_stack=repo_stack,
        )
    except Exception:  # noqa: BLE001
        return {
            "task_family": task_family or "general",
            "recommended_archetype": recommended_archetype,
            "domains": domains,
        }

    return {
        "task_family": task_family,
        "recommended_archetype": recommended_archetype,
        "domains": domains,
    }


def _monolith_reasons(lock: Mapping[str, Any]) -> list[str]:
    reasons: list[str] = []
    is_hub = bool(lock.get("is_dispatch_hub"))
    lines = int(lock.get("lines") or 0)
    score = float(lock.get("contention_score") or 0.0)
    fan_in = int(lock.get("import_fan_in") or 0)
    if is_hub and lines >= 40:
        reasons.append(f"dispatch_hub_with_{lines}_lines")
    if score >= 45.0:
        reasons.append(f"high_contention_score_{score:.1f}")
    if fan_in >= 4 and lines >= 80:
        reasons.append(f"high_fan_in_{fan_in}_with_{lines}_lines")
    if lines >= 400:
        reasons.append(f"large_file_{lines}_lines")
    return reasons


def _shatter_micro_lanes(
    non_mono_files: Sequence[str],
    *,
    ast_edges: set[tuple[str, str]],
    comod_weights: Mapping[tuple[str, str], float],
    edge_weights: Mapping[tuple[str, str], float],
) -> dict[str, list[str]]:
    """Shatter non-monolith files into fine-grained micro-lanes.

    Unlike directory-based clustering, files in the same parent directory are
    NOT unioned. Barrel files (e.g. ``__init__.py``, ``index.ts``) are never
    transitively unioned with their dependents. Only non-monolith, non-barrel
    file pairs with direct AST/import coupling or strong git co-modification
    are merged into the same micro-lane.
    """
    non_mono_set = set(non_mono_files)
    uf = _UnionFind(non_mono_files)

    def _is_barrel(path: str) -> bool:
        return posixpath.basename(path).lower() in BARREL_BASENAMES

    candidate_edges = (
        set(ast_edges) | set(comod_weights.keys()) | set(edge_weights.keys())
    )
    for a, b in sorted(candidate_edges):
        if a not in non_mono_set or b not in non_mono_set:
            continue
        if _is_barrel(a) or _is_barrel(b):
            continue
        edge = (a, b) if a < b else (b, a)
        is_ast = edge in ast_edges or (a, b) in ast_edges
        is_strong_comod = (
            comod_weights.get(edge, 0.0) >= 2 * COMOD_WEIGHT_PER_COMMIT
            or comod_weights.get((a, b), 0.0) >= 2 * COMOD_WEIGHT_PER_COMMIT
        )
        is_strong_edge = (
            edge_weights.get(edge, 0.0) >= STRONG_COUPLING_THRESHOLD
            or edge_weights.get((a, b), 0.0) >= STRONG_COUPLING_THRESHOLD
        )
        if is_ast or is_strong_comod or is_strong_edge:
            uf.union(a, b)

    clusters_by_root: dict[str, list[str]] = defaultdict(list)
    for rel in non_mono_files:
        clusters_by_root[uf.find(rel)].append(rel)
    return clusters_by_root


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
    """Fail-open DecisionContractV1 + DecisionEffectV1 2-event telemetry emitter."""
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
    organ_id = "fractalpus.architect.wave_partitioner"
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


def partition_epic_wave(
    repo_root: str | Path,
    target_files: Sequence[str] | None = None,
    *,
    epic_issue: int | str | None = None,
    parent_cid: str = "",
    include_tests: bool = False,
    max_commits: int = 200,
    granularity: str = "cluster",
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Partition a repository or target file set into provably disjoint lanes."""
    if granularity not in ("cluster", "micro"):
        raise ValueError(
            f"Unsupported granularity {granularity!r}; expected 'cluster' or 'micro'"
        )
    root = Path(repo_root).resolve()
    files = _discover_files(root, target_files, include_tests=include_tests)
    file_set = set(files)
    parent_cid_str = str(parent_cid or "")

    if not files:
        if emit_ledger:
            _emit_architect_decision_effect(
                action="partition_epic_wave",
                consumer_id="fractalpus.architect.cli:partition",
                activation_mechanism="fractalpus.architect.wave_partitioner:partition_epic_wave",
                before="files=0",
                after="lanes=0",
                receipt_id=f"partition:{granularity}:0:0",
                effective=False,
                ops_dir=root / ".ops",
                detail={"granularity": granularity, "file_count": 0, "lane_count": 0},
            )
        return {
            "schema_version": SCHEMA_VERSION,
            "repo_root": str(root.as_posix()),
            "epic_issue": epic_issue,
            "parent_conversation_id": parent_cid_str,
            "granularity": granularity,
            "file_count": 0,
            "lane_count": 0,
            "is_epic_wave": False,
            "disjoint_verified": True,
            "overlap_count": 0,
            "amdahl_metrics": {
                "amdahl_serial_fraction_est": 0.0,
                "swarm_parallelism_score": 100,
                "contention_lock_count": 0,
                "coupling_edge_count": 0,
                "comod_edge_count": 0,
                "ast_edge_count": 0,
                "monolith_lock_paths": [],
            },
            "strangler_recommendations": [],
            "conversations": [],
        }

    from fractalpus.architect.ast_conflict_cones import build_symbol_graph
    from fractalpus.architect.strangler_planner import plan_strangler_split

    scan_report = scan_contention(
        root,
        top_n=max(20, len(files)),
        max_commits=max_commits,
        exclude_tests=not include_tests,
        emit_ledger=emit_ledger,
    )
    symbol_graph = build_symbol_graph(
        root,
        exclude_tests=not include_tests,
        emit_ledger=emit_ledger,
    )

    # Build undirected weighted coupling graph restricted to target files.
    ast_edges: set[tuple[str, str]] = set()
    graph_files = symbol_graph.get("files") if isinstance(symbol_graph, Mapping) else {}
    if isinstance(graph_files, Mapping):
        for src, info in graph_files.items():
            if src not in file_set or not isinstance(info, Mapping):
                continue
            for imp in info.get("imports") or ():
                if not isinstance(imp, Mapping):
                    continue
                tgt = str(imp.get("target_file") or "")
                if tgt in file_set and tgt != src:
                    edge = (src, tgt) if src < tgt else (tgt, src)
                    ast_edges.add(edge)

    comod_weights: dict[tuple[str, str], float] = {}
    top_locks = scan_report.get("top_locks") or [] if isinstance(scan_report, Mapping) else []
    lock_by_path: dict[str, Mapping[str, Any]] = {}
    for lock in top_locks:
        if not isinstance(lock, Mapping):
            continue
        src = str(lock.get("path") or "")
        if src not in file_set:
            continue
        lock_by_path[src] = lock
        for partner in lock.get("co_mod_partners") or ():
            if not isinstance(partner, Mapping):
                continue
            tgt = str(partner.get("path") or "")
            if tgt not in file_set or tgt == src:
                continue
            shared = int(partner.get("shared_commits") or 0)
            if shared <= 0:
                continue
            w = min(COMOD_WEIGHT_CEILING, COMOD_WEIGHT_PER_COMMIT * shared)
            edge = (src, tgt) if src < tgt else (tgt, src)
            if w > comod_weights.get(edge, 0.0):
                comod_weights[edge] = w

    edge_weights: dict[tuple[str, str], float] = {}
    for edge in ast_edges:
        edge_weights[edge] = edge_weights.get(edge, 0.0) + AST_EDGE_WEIGHT
    for edge, w in comod_weights.items():
        edge_weights[edge] = edge_weights.get(edge, 0.0) + w

    # Identify monolith lock files and generate strangler-fig recommendations.
    monolith_paths: set[str] = set()
    strangler_recommendations: list[dict[str, Any]] = []
    for path in sorted(lock_by_path):
        lock = lock_by_path[path]
        reasons = _monolith_reasons(lock)
        if not reasons:
            continue
        monolith_paths.add(path)
        plan_obj: dict[str, Any] | None = None
        proposed_cells: list[dict[str, Any]] = []
        try:
            plan_obj = plan_strangler_split(path, repo_path=root, emit_ledger=False)
            raw_cells = plan_obj.get("cells") if isinstance(plan_obj, Mapping) else None
            if isinstance(raw_cells, list):
                proposed_cells = raw_cells
        except Exception:  # noqa: BLE001
            plan_obj = None
            proposed_cells = []
        strangler_recommendations.append(
            {
                "path": path,
                "contention_score": float(lock.get("contention_score") or 0.0),
                "import_fan_in": int(lock.get("import_fan_in") or 0),
                "lines": int(lock.get("lines") or 0),
                "is_dispatch_hub": bool(lock.get("is_dispatch_hub")),
                "reason": ", ".join(reasons),
                "proposed_cells": proposed_cells,
                "plan": plan_obj,
            }
        )

    strangler_recommendations.sort(
        key=lambda item: (-item["contention_score"], item["path"])
    )

    # Partition non-monolith files based on requested granularity.
    non_mono_files = [f for f in files if f not in monolith_paths]
    if granularity == "micro":
        clusters_by_root = _shatter_micro_lanes(
            non_mono_files,
            ast_edges=ast_edges,
            comod_weights=comod_weights,
            edge_weights=edge_weights,
        )
    else:
        uf = _UnionFind(non_mono_files)

        dir_first_file: dict[str, str] = {}
        for rel in non_mono_files:
            parent = posixpath.dirname(rel)
            if parent and parent != ".":
                if parent in dir_first_file:
                    uf.union(dir_first_file[parent], rel)
                else:
                    dir_first_file[parent] = rel

        for (a, b), weight in sorted(edge_weights.items()):
            if weight >= STRONG_COUPLING_THRESHOLD and a not in monolith_paths and b not in monolith_paths:
                uf.union(a, b)

        clusters_by_root = defaultdict(list)
        for rel in non_mono_files:
            clusters_by_root[uf.find(rel)].append(rel)

    # Build ordered lane specs: isolated monolith lanes first, then cohesive lanes.
    lane_specs: list[tuple[bool, list[str]]] = []
    for rec in strangler_recommendations:
        lane_specs.append((True, [rec["path"]]))
    for group in sorted(clusters_by_root.values(), key=lambda g: g[0]):
        lane_specs.append((False, sorted(group)))

    # Compile strictly disjoint globs for every lane using directory-ownership trie.
    compiled_globs = _compile_disjoint_globs([spec[1] for spec in lane_specs])

    # Precompute adjacency per file for internal/external coupling edge counts.
    neighbors: dict[str, set[str]] = defaultdict(set)
    for (a, b) in edge_weights:
        neighbors[a].add(b)
        neighbors[b].add(a)

    signals, repo_stack, archetypes, infer_fn, discover_fn = _load_specialization_context(root)

    subsystems = {posixpath.dirname(f) or "." for f in files}
    is_epic_wave = bool(monolith_paths or len(lane_specs) > 1 or len(subsystems) > 1)
    pad_width = max(2, len(str(len(lane_specs))))
    level = "L2" if is_epic_wave else "L3"
    conversations: list[dict[str, Any]] = []
    named_globs: list[tuple[str, Sequence[str]]] = []

    for idx, ((is_mono, lane_files), owned_globs) in enumerate(
        zip(lane_specs, compiled_globs), start=1
    ):
        lane_set = set(lane_files)
        internal_edges = 0
        external_edges = 0
        for rel in lane_files:
            for nb in neighbors.get(rel, ()):
                if nb in lane_set:
                    if rel < nb:
                        internal_edges += 1
                else:
                    external_edges += 1

        if is_mono:
            stem = posixpath.splitext(posixpath.basename(lane_files[0]))[0]
            slug = _make_slug(f"strangler_{stem}", fallback="strangler")
            title = f"Strangler Split: {lane_files[0]}"
        elif len(lane_files) == 1:
            stem = posixpath.splitext(lane_files[0])[0]
            slug = _make_slug(stem, fallback="module")
            title = lane_files[0]
        else:
            parents = sorted({posixpath.dirname(f) for f in lane_files if posixpath.dirname(f)})
            label = parents[0] if len(parents) == 1 else (parents[0] if parents else "root")
            slug = _make_slug(label, fallback="cluster")
            title = f"{label} ({len(lane_files)} files)"

        slot = f"lane_{idx:0{pad_width}d}_{slug}"
        named_globs.append((slot, owned_globs))

        specialist = _recommend_specialist(
            root=root,
            lane_title=title,
            lane_files=lane_files,
            owned_globs=owned_globs,
            signals=signals,
            repo_stack=repo_stack,
            archetypes=archetypes,
            infer_task_family_fn=infer_fn,
            discover_repo_domains_fn=discover_fn,
        )

        conv: dict[str, Any] = {
            "slot": slot,
            "title": title,
            "level": level,
            "role": "builder",
            "owned_globs": owned_globs,
            "files": lane_files,
            "coupling_edges_internal": internal_edges,
            "coupling_edges_external": external_edges,
            "is_monolith_lock_lane": is_mono,
            "specialist_recommendation": specialist,
        }
        if epic_issue is not None:
            conv["epic_issue"] = epic_issue
        if parent_cid_str:
            conv["parent_conversation_id"] = parent_cid_str
        conversations.append(conv)

    # Fail-closed verification that all cross-lane files and globs are strictly disjoint.
    _verify_all_lanes_disjoint(
        named_globs,
        named_files=[(conv["slot"], conv["files"]) for conv in conversations],
    )

    serial_est = float(scan_report.get("amdahl_serial_fraction_est") or 0.0)
    parallel_score = scan_report.get("swarm_parallelism_score", 100)

    if emit_ledger:
        _emit_architect_decision_effect(
            action="partition_epic_wave",
            consumer_id="fractalpus.architect.cli:partition",
            activation_mechanism="fractalpus.architect.wave_partitioner:partition_epic_wave",
            before=f"files={len(files)}",
            after=f"lanes={len(conversations)}:monoliths={len(monolith_paths)}",
            receipt_id=f"partition:{granularity}:{len(files)}:{len(conversations)}",
            effective=True,
            ops_dir=root / ".ops",
            detail={
                "granularity": granularity,
                "file_count": int(len(files)),
                "lane_count": int(len(conversations)),
                "disjoint_verified": True,
                "monolith_count": len(monolith_paths),
            },
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "repo_root": str(root.as_posix()),
        "epic_issue": epic_issue,
        "parent_conversation_id": parent_cid_str,
        "granularity": granularity,
        "file_count": int(len(files)),
        "lane_count": int(len(conversations)),
        "is_epic_wave": bool(is_epic_wave),
        "disjoint_verified": True,
        "overlap_count": 0,
        "amdahl_metrics": {
            "amdahl_serial_fraction_est": serial_est,
            "swarm_parallelism_score": parallel_score,
            "contention_lock_count": len(monolith_paths),
            "coupling_edge_count": len(edge_weights),
            "comod_edge_count": len(comod_weights),
            "ast_edge_count": len(ast_edges),
            "monolith_lock_paths": sorted(monolith_paths),
        },
        "strangler_recommendations": strangler_recommendations,
        "conversations": conversations,
    }


def format_partition_summary(manifest: dict[str, Any]) -> str:
    """Format a partition_epic_wave manifest as concise human-readable text."""
    metrics = manifest.get("amdahl_metrics") or {}
    wave_tag = "EPIC" if manifest.get("is_epic_wave") else "STANDARD"
    verified = "PASS" if manifest.get("disjoint_verified") else "FAIL"
    lines = [
        f"Wave Partitioner — {manifest.get('repo_root', '.')}",
        f"Mode: {wave_tag} | Granularity: {manifest.get('granularity', 'cluster')} | "
        f"Files: {manifest.get('file_count', 0)} | "
        f"Lanes: {manifest.get('lane_count', 0)} | Disjoint: {verified} "
        f"(overlaps={manifest.get('overlap_count', 0)})",
        f"Parallelism: {metrics.get('swarm_parallelism_score', 100)}/100 | "
        f"Serial est: {metrics.get('amdahl_serial_fraction_est', 0.0)} | "
        f"Edges: {metrics.get('coupling_edge_count', 0)} "
        f"(ast={metrics.get('ast_edge_count', 0)}, comod={metrics.get('comod_edge_count', 0)})",
    ]
    if manifest.get("epic_issue") is not None:
        lines.append(f"Epic Issue: {manifest['epic_issue']}")

    recs = manifest.get("strangler_recommendations") or []
    if recs:
        lines.append(f"Strangler-Fig Pre-Splits ({len(recs)}):")
        for rec in recs:
            lines.append(
                f"  - {rec['path']} (score={rec.get('contention_score', 0)}, "
                f"lines={rec.get('lines', 0)}, cells={len(rec.get('proposed_cells') or [])}) "
                f"[{rec.get('reason', '')}]"
            )

    convs = manifest.get("conversations") or []
    if convs:
        lines.append(f"Disjoint Lanes ({len(convs)}):")
        for conv in convs:
            mono_tag = " [MONOLITH]" if conv.get("is_monolith_lock_lane") else ""
            spec = conv.get("specialist_recommendation") or {}
            arch = spec.get("recommended_archetype") or spec.get("task_family") or ""
            arch_tag = f" ({arch})" if arch else ""
            globs = ", ".join(conv.get("owned_globs") or [])
            lines.append(
                f"  - {conv['slot']} [{conv['level']}/{conv['role']}]{mono_tag}{arch_tag}: "
                f"{globs} (int={conv.get('coupling_edges_internal', 0)}, "
                f"ext={conv.get('coupling_edges_external', 0)})"
            )
    return "\n".join(lines)


__all__ = ["BARREL_BASENAMES", "partition_epic_wave", "format_partition_summary"]
