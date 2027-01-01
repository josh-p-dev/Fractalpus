"""Pure-stdlib wave-plan disjointness & dependency graph verifier."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .glob_overlap import globs_may_overlap, normalize_owned_glob

_DEP_FIELDS: tuple[str, ...] = (
    "depends_on",
    "dependencies",
    "blocked_by",
    "parents",
    "parent_key",
    "parent",
)


def _is_read_only(entry: dict[str, Any]) -> bool:
    return (
        entry.get("read_only") is True
        or str(entry.get("mode") or "").strip().lower() == "read_only"
    )


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _make_verdict(
    findings: list[dict[str, Any]],
    *,
    total_nodes: int = 0,
    total_edges: int = 0,
) -> dict[str, Any]:
    self_cycles = sum(1 for f in findings if f["code"] == "SELF_CYCLE")
    cycles = sum(1 for f in findings if f["code"] == "DEPENDENCY_CYCLE")
    missing_parent_refs = sum(1 for f in findings if f["code"] == "MISSING_PARENT_REF")
    glob_overlaps = sum(1 for f in findings if f["code"] == "GLOB_OVERLAP")
    invalid_refs = sum(1 for f in findings if f["code"] == "INVALID_REF")
    invalid_globs = sum(1 for f in findings if f["code"] == "INVALID_GLOB")
    return {
        "ok": not findings,
        "findings": findings,
        "summary": {
            "total_nodes": total_nodes,
            "total_edges": total_edges,
            "violation_count": len(findings),
            "self_cycles": self_cycles,
            "cycles": cycles,
            "missing_parent_refs": missing_parent_refs,
            "glob_overlaps": glob_overlaps,
            "invalid_refs": invalid_refs,
            "invalid_globs": invalid_globs,
        },
        "checked_at": _utc_now_iso(),
    }


def _extract_globs(
    entry: dict[str, Any],
    node_key: str,
    findings: list[dict[str, Any]],
) -> list[str]:
    raw_globs = entry.get("owned_globs")
    if raw_globs is None:
        return []
    if not isinstance(raw_globs, list):
        findings.append({
            "code": "INVALID_GLOB",
            "node": node_key,
            "glob": repr(raw_globs),
            "message": f"{node_key}: 'owned_globs' must be a list of non-empty strings",
        })
        return []
    out: list[str] = []
    seen: set[str] = set()
    for idx, gval in enumerate(raw_globs):
        if not isinstance(gval, str) or not gval.strip():
            findings.append({
                "code": "INVALID_GLOB",
                "node": node_key,
                "glob": repr(gval),
                "message": f"{node_key}: owned_globs[{idx}] must be a non-empty string",
            })
            continue
        try:
            norm = normalize_owned_glob(gval)
        except ValueError as exc:
            findings.append({
                "code": "INVALID_GLOB",
                "node": node_key,
                "glob": gval,
                "message": f"{node_key}: invalid owned_globs[{idx}] ({exc})",
            })
            continue
        low = norm.lower()
        if low not in seen:
            seen.add(low)
            out.append(norm)
    return out


def _extract_refs(
    entry: dict[str, Any],
    node_key: str,
    findings: list[dict[str, Any]],
) -> list[tuple[str, str]]:
    """Return list of (field, target_key) normalized dependency/parent references."""
    refs: list[tuple[str, str]] = []
    for field in _DEP_FIELDS:
        raw = entry.get(field)
        if raw is None:
            continue
        if isinstance(raw, str):
            val = raw.strip()
            if val:
                refs.append((field, val))
        elif isinstance(raw, list):
            for idx, item in enumerate(raw):
                if not isinstance(item, str) or not item.strip():
                    findings.append({
                        "code": "INVALID_REF",
                        "node": node_key,
                        "field": field,
                        "ref": repr(item),
                        "message": f"{node_key}: {field}[{idx}] must be a non-empty string",
                    })
                    continue
                refs.append((field, item.strip()))
        else:
            findings.append({
                "code": "INVALID_REF",
                "node": node_key,
                "field": field,
                "ref": repr(raw),
                "message": f"{node_key}: {field} must be a string or list of strings",
            })
    return refs


def _check_pairwise_overlaps(
    items: list[tuple[str, list[str]]],
    scope: str,
    findings: list[dict[str, Any]],
) -> None:
    for i in range(len(items)):
        key_a, globs_a = items[i]
        for j in range(i + 1, len(items)):
            key_b, globs_b = items[j]
            for ga in globs_a:
                for gb in globs_b:
                    if globs_may_overlap(ga, gb):
                        findings.append({
                            "code": "GLOB_OVERLAP",
                            "scope": scope,
                            "node_a": key_a,
                            "glob_a": ga,
                            "node_b": key_b,
                            "glob_b": gb,
                            "message": f"{scope} overlap: {key_a} ({ga}) <-> {key_b} ({gb})",
                        })


def _detect_cycles(
    adj: dict[str, list[str]],
    findings: list[dict[str, Any]],
) -> None:
    """Detect deterministic multi-hop cycles (self-cycles handled separately)."""
    seen_cycles: set[tuple[str, ...]] = set()
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    stack: list[str] = []
    pos: dict[str, int] = {}

    def _canonical_cycle(path: list[str]) -> tuple[str, ...]:
        ring = path[:-1]
        min_idx = min(range(len(ring)), key=lambda idx: ring[idx])
        rotated = ring[min_idx:] + ring[:min_idx]
        return (*rotated, rotated[0])

    def _dfs(node: str) -> None:
        state[node] = 1
        pos[node] = len(stack)
        stack.append(node)
        for nxt in sorted(adj.get(node, ())):
            st = state.get(nxt, 0)
            if st == 1:
                cycle = [*stack[pos[nxt]:], nxt]
                canon = _canonical_cycle(cycle)
                if canon not in seen_cycles:
                    seen_cycles.add(canon)
                    cycle_list = list(canon)
                    findings.append({
                        "code": "DEPENDENCY_CYCLE",
                        "node": cycle_list[0],
                        "cycle_path": cycle_list,
                        "message": f"Dependency cycle detected: {' -> '.join(cycle_list)}",
                    })
            elif st == 0 and nxt in adj:
                _dfs(nxt)
        stack.pop()
        pos.pop(node, None)
        state[node] = 2

    for node in sorted(adj):
        if state.get(node, 0) == 0:
            _dfs(node)


def verify_wave_plan_disjointness(plan: Any) -> dict[str, Any]:
    """Verify DAG acyclicity, valid parent/dependency refs, and owned-glob disjointness."""
    findings: list[dict[str, Any]] = []
    if not isinstance(plan, dict):
        findings.append({
            "code": "INVALID_PLAN",
            "message": f"Wave plan root must be a dict, got {type(plan).__name__}",
        })
        return _make_verdict(findings)

    nodes: dict[str, dict[str, Any]] = {}
    node_globs: dict[str, list[str]] = {}
    raw_edges: list[tuple[str, str, str]] = []

    epic_entries: list[tuple[str, list[str]]] = []
    standalone_entries: list[tuple[str, list[str]]] = []

    def _register(item: Any, fallback_key: str) -> tuple[str, dict[str, Any]] | None:
        if not isinstance(item, dict):
            return None
        key = str(item.get("key") or "").strip() or fallback_key
        nodes[key] = item
        globs = _extract_globs(item, key, findings)
        node_globs[key] = globs
        for field, target in _extract_refs(item, key, findings):
            raw_edges.append((key, field, target))
        return key, item

    for e_idx, ep in enumerate(plan.get("epics") or []):
        reg = _register(ep, f"<epic:{e_idx}>")
        if reg is None:
            continue
        ep_key, ep_item = reg
        ep_read_only = _is_read_only(ep_item)
        combined_globs: list[str] = list(node_globs[ep_key]) if not ep_read_only else []
        sub_entries: list[tuple[str, list[str]]] = []

        for s_idx, sub in enumerate(ep_item.get("sub_issues") or []):
            s_reg = _register(sub, f"{ep_key}.sub:{s_idx}")
            if s_reg is None:
                continue
            sub_key, sub_item = s_reg
            if not _is_read_only(sub_item):
                s_globs = node_globs[sub_key]
                if s_globs:
                    sub_entries.append((sub_key, s_globs))
                    if not ep_read_only:
                        combined_globs.extend(s_globs)

        if sub_entries:
            _check_pairwise_overlaps(sub_entries, f"epic:{ep_key}:sub_issues", findings)

        if not ep_read_only and combined_globs:
            # Deduplicate while preserving order
            dedup: list[str] = []
            seen: set[str] = set()
            for g in combined_globs:
                low = g.lower()
                if low not in seen:
                    seen.add(low)
                    dedup.append(g)
            epic_entries.append((ep_key, dedup))

    for i_idx, it in enumerate(plan.get("standalone_issues") or []):
        reg = _register(it, f"<standalone:{i_idx}>")
        if reg is None:
            continue
        it_key, it_item = reg
        if not _is_read_only(it_item) and node_globs[it_key]:
            standalone_entries.append((it_key, node_globs[it_key]))

    # Check overlaps across sibling epics, standalone issues, and standalone <-> epics.
    if epic_entries:
        _check_pairwise_overlaps(epic_entries, "sibling_epics", findings)
    if standalone_entries:
        _check_pairwise_overlaps(standalone_entries, "standalone_issues", findings)
    if epic_entries and standalone_entries:
        for st_key, st_globs in standalone_entries:
            for ep_key, ep_globs in epic_entries:
                for ga in st_globs:
                    for gb in ep_globs:
                        if globs_may_overlap(ga, gb):
                            findings.append({
                                "code": "GLOB_OVERLAP",
                                "scope": "standalone_vs_epic",
                                "node_a": st_key,
                                "glob_a": ga,
                                "node_b": ep_key,
                                "glob_b": gb,
                                "message": f"standalone_vs_epic overlap: {st_key} ({ga}) <-> {ep_key} ({gb})",
                            })

    # Build adjacency graph and validate references.
    adj: dict[str, list[str]] = {k: [] for k in nodes}
    total_edges = 0
    for src, field, target in raw_edges:
        total_edges += 1
        if target == src:
            findings.append({
                "code": "SELF_CYCLE",
                "node": src,
                "field": field,
                "cycle_path": [src, src],
                "message": f"Self-cycle detected: {src} references itself via '{field}'",
            })
        elif target not in nodes:
            findings.append({
                "code": "MISSING_PARENT_REF",
                "node": src,
                "field": field,
                "ref": target,
                "message": f"{src}: '{field}' references unknown node '{target}'",
            })
        else:
            adj[src].append(target)

    _detect_cycles(adj, findings)

    return _make_verdict(
        findings,
        total_nodes=len(nodes),
        total_edges=total_edges,
    )


def format_disjointness_verdict(verdict: dict[str, Any]) -> str:
    """Format a disjointness verdict dictionary into a concise human-readable string."""
    summary = verdict.get("summary") or {}
    if verdict.get("ok"):
        return (
            f"Wave plan graph OK "
            f"(nodes={summary.get('total_nodes', 0)}, edges={summary.get('total_edges', 0)}, violations=0)"
        )
    findings = verdict.get("findings") or []
    parts = [f"[{f.get('code', 'UNKNOWN')}] {f.get('message', '')}".strip() for f in findings]
    return f"Wave plan graph FAILED ({len(findings)} violation(s)): " + "; ".join(parts)
