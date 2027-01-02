"""SmartScript composition DAG acyclicity checks & idempotent reconciliation.

Pure Python 3.10+ stdlib-only module (zero external dependencies, zero
invented concurrency caps). Aligns with
``fractalpus.organ_probes.compounding_vitality_probe._inspect_composition_cycles``
while supporting all composition manifest formats:

- ``chain`` list (consecutive pairs ``chain[i] -> chain[i+1]``)
- ``steps[*].sub_smartscript`` / ``steps[*].smartscript`` (consecutive pairs)
- legacy ``source`` / ``from`` -> ``target`` / ``to`` top-level keys
- ``edges[*]`` mappings with ``source``/``from``/``from_node`` -> ``target``/``to``/``to_node``
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

SKIP_METADATA_FILENAMES: frozenset[str] = frozenset({"health.json"})
QUARANTINE_DIRNAME = "_quarantine"


class CompositionCycleError(ValueError):
    """Raised when persisting a composition manifest would violate DAG acyclicity."""

    def __init__(self, message: str, *, cycles: list[str], comp_dir: str) -> None:
        super().__init__(message)
        self.cycles = list(cycles)
        self.comp_dir = comp_dir


def _read_json_mapping(path: Path) -> dict[str, Any] | None:
    """Read a JSON object from *path*, returning ``None`` on error or non-object."""
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _is_skipped_filename(path: Path) -> bool:
    return path.name.lower() in SKIP_METADATA_FILENAMES


def extract_directed_edges(manifest: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Extract deduplicated directed ``(src, dst)`` edges from a composition manifest."""
    if not isinstance(manifest, Mapping):
        return []

    edges: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(src_raw: Any, dst_raw: Any) -> None:
        src = str(src_raw or "").strip()
        dst = str(dst_raw or "").strip()
        if not src or not dst or src == "__input__" or dst == "__input__":
            return
        pair = (src, dst)
        if pair not in seen:
            seen.add(pair)
            edges.append(pair)

    # 1. `chain` list: consecutive pairs chain[i] -> chain[i+1]
    chain: list[str] = []
    chain_raw = manifest.get("chain")
    if isinstance(chain_raw, list):
        chain = [str(item).strip() for item in chain_raw if str(item).strip()]
    for idx in range(len(chain) - 1):
        _add(chain[idx], chain[idx + 1])

    # 2. `steps[*]`: consecutive sub_smartscript / smartscript references
    step_chain: list[str] = []
    steps_raw = manifest.get("steps")
    if isinstance(steps_raw, list):
        for step in steps_raw:
            if not isinstance(step, Mapping):
                continue
            sub = str(step.get("sub_smartscript") or step.get("smartscript") or "").strip()
            if sub:
                step_chain.append(sub)
    for idx in range(len(step_chain) - 1):
        _add(step_chain[idx], step_chain[idx + 1])

    # 3. Legacy top-level `source`/`from` -> `target`/`to`
    src_top = manifest.get("source") or manifest.get("from")
    dst_top = manifest.get("target") or manifest.get("to")
    if src_top and dst_top:
        _add(src_top, dst_top)

    # 4. Explicit `edges[*]` list using source/from/from_node -> target/to/to_node
    edges_raw = manifest.get("edges")
    if isinstance(edges_raw, Sequence) and not isinstance(edges_raw, (str, bytes)):
        for edge in edges_raw:
            if not isinstance(edge, Mapping):
                continue
            e_src = edge.get("source") or edge.get("from")
            e_dst = edge.get("target") or edge.get("to")
            if e_src and e_dst:
                _add(e_src, e_dst)
            else:
                fn = edge.get("from_node")
                tn = edge.get("to_node")
                if fn and tn:
                    _add(fn, tn)

    return edges


def extract_sequence_edges(
    skill_id: str,
    sequence: Sequence[Sequence[str]],
) -> list[tuple[str, str]]:
    """Extract candidate ``(skill_id, token)`` edges from a shell sequence.

    Only records direct references to non-empty tokens that are distinct from
    ``skill_id`` (self-loops are handled explicitly).
    """
    edges: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for argv in sequence:
        for tok in argv:
            target = str(tok).strip()
            if not target or target == skill_id:
                continue
            pair = (skill_id, target)
            if pair not in seen:
                seen.add(pair)
                edges.append(pair)
    return edges


def _detect_cycles_from_graph(graph: Mapping[str, set[str]]) -> list[str]:
    """Detect self-cycles, 2-node mutual recursion, and 3+ node directed cycles."""
    cycles: list[str] = []
    seen_pairs: set[tuple[str, str]] = set()

    for src in sorted(graph.keys()):
        for dst in sorted(graph.get(src, ())):
            if src == dst:
                cycles.append(f"self_cycle:{src}->{dst}")
                continue
            if dst in graph and src in graph[dst]:
                canon = (min(src, dst), max(src, dst))
                if canon not in seen_pairs:
                    seen_pairs.add(canon)
                    cycles.append(f"mutual_recursion:{canon[0]}<->{canon[1]}")

    color: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    path_stack: list[str] = []
    seen_cycles: set[str] = set()

    def _dfs(node: str) -> None:
        color[node] = 1
        path_stack.append(node)
        for nxt in sorted(graph.get(node, ())):
            state = color.get(nxt, 0)
            if state == 1:
                cycle_slice = path_stack[path_stack.index(nxt) :]
                if len(cycle_slice) >= 3:
                    # Canonicalize cycle string by rotating to lexicographically smallest node.
                    min_idx = min(range(len(cycle_slice)), key=cycle_slice.__getitem__)
                    rotated = [*cycle_slice[min_idx:], *cycle_slice[:min_idx], cycle_slice[min_idx]]
                    cyc_label = f"cycle:{'->'.join(rotated)}"
                    if cyc_label not in seen_cycles:
                        seen_cycles.add(cyc_label)
                        cycles.append(cyc_label)
            elif state == 0:
                _dfs(nxt)
        path_stack.pop()
        color[node] = 2

    for node in sorted(graph.keys()):
        if color.get(node, 0) == 0:
            _dfs(node)

    return sorted(set(cycles))


def _load_composition_records(
    comp_dir: Path,
    *,
    exclude_filename: str | None = None,
) -> list[dict[str, Any]]:
    """Load non-metadata JSON composition manifests from *comp_dir*."""
    if not comp_dir.is_dir():
        return []
    records: list[dict[str, Any]] = []
    for path in sorted(comp_dir.glob("*.json")):
        if _is_skipped_filename(path):
            continue
        if exclude_filename and path.name == exclude_filename:
            continue
        data = _read_json_mapping(path)
        if data is None:
            continue
        if data.get("quarantined") is True:
            continue
        edges = extract_directed_edges(data)
        raw_occ = data.get("occurrences", 0)
        occurrences = int(raw_occ) if isinstance(raw_occ, (int, float)) and not isinstance(raw_occ, bool) else 0
        records.append(
            {
                "path": path,
                "name": path.name,
                "data": data,
                "edges": edges,
                "occurrences": occurrences,
            }
        )
    return records


def _build_graph(records: Sequence[Mapping[str, Any]]) -> dict[str, set[str]]:
    graph: dict[str, set[str]] = {}
    for rec in records:
        for src, dst in rec.get("edges", ()):
            graph.setdefault(src, set()).add(dst)
    return graph


def detect_composition_cycles(
    comp_dir: Path | str,
    *,
    exclude_filename: str | None = None,
) -> list[str]:
    """Return sorted cycle violations across all active manifests in *comp_dir*."""
    records = _load_composition_records(Path(comp_dir), exclude_filename=exclude_filename)
    graph = _build_graph(records)
    return _detect_cycles_from_graph(graph)


def detect_cycles_involving_node(comp_dir: Path | str, node: str) -> list[str]:
    """Return cycles in *comp_dir* that include *node*."""
    target = str(node or "").strip()
    if not target:
        return []
    records = _load_composition_records(Path(comp_dir))
    graph = _build_graph(records)
    if target not in graph:
        return []
    all_cycles = _detect_cycles_from_graph(graph)
    matched: list[str] = []
    for cyc in all_cycles:
        if cyc.startswith("self_cycle:"):
            parts = cyc.split(":", 1)[1].split("->")
            if target in parts:
                matched.append(cyc)
        elif cyc.startswith("mutual_recursion:"):
            parts = cyc.split(":", 1)[1].split("<->")
            if target in parts:
                matched.append(cyc)
        elif cyc.startswith("cycle:"):
            parts = cyc.split(":", 1)[1].split("->")
            if target in parts:
                matched.append(cyc)
    return matched


def would_introduce_cycle(
    comp_dir: Path | str,
    candidate_manifest: Mapping[str, Any],
    *,
    exclude_filename: str | None = None,
) -> tuple[bool, list[str]]:
    """Return ``(True, cycle_labels)`` if *candidate_manifest* creates a cycle.

    Checks self-loops, 2-node mutual recursion, and N-node directed cycles
    against existing active manifests in *comp_dir*.
    """
    cand_edges = extract_directed_edges(candidate_manifest)
    if not cand_edges:
        return False, []

    records = _load_composition_records(Path(comp_dir), exclude_filename=exclude_filename)
    base_graph = _build_graph(records)
    existing_cycles = set(_detect_cycles_from_graph(base_graph))

    cand_graph: dict[str, set[str]] = {}
    for src, dst in cand_edges:
        cand_graph.setdefault(src, set()).add(dst)
    internal_cycles = _detect_cycles_from_graph(cand_graph)

    combined_graph: dict[str, set[str]] = {k: set(v) for k, v in base_graph.items()}
    for src, dst in cand_edges:
        combined_graph.setdefault(src, set()).add(dst)

    all_cycles = _detect_cycles_from_graph(combined_graph)
    new_cycles = [c for c in all_cycles if c not in existing_cycles]
    combined_violations = sorted(set(new_cycles) | set(internal_cycles))
    if combined_violations:
        return True, combined_violations

    return False, []


def assert_composition_acyclic(
    comp_dir: Path | str,
    candidate_manifest: Mapping[str, Any],
    *,
    exclude_filename: str | None = None,
) -> None:
    """Fail closed with :class:`CompositionCycleError` if *candidate_manifest* creates a cycle."""
    cdir = Path(comp_dir)
    has_cycle, cycles = would_introduce_cycle(
        cdir,
        candidate_manifest,
        exclude_filename=exclude_filename,
    )
    if has_cycle:
        raise CompositionCycleError(
            f"Refusing to persist composition manifest that would introduce cycle(s) in {cdir}: "
            f"{', '.join(cycles)}",
            cycles=cycles,
            comp_dir=str(cdir),
        )


def persist_composition_manifest(
    comp_dir: Path | str,
    filename: str,
    manifest: Mapping[str, Any],
    *,
    overwrite: bool = False,
) -> Path:
    """Validate strict DAG acyclicity and atomically persist *manifest* under *comp_dir*.

    Raises :class:`CompositionCycleError` before touching disk if *manifest*
    introduces any self-loop, 2-node mutual recursion, or N-node directed cycle.
    """
    cdir = Path(comp_dir)
    clean_name = Path(filename).name
    if not clean_name or clean_name != filename:
        raise ValueError(f"filename must be a single path segment, got {filename!r}")
    target = cdir / clean_name
    if target.exists() and not overwrite:
        raise FileExistsError(
            f"Composition manifest {clean_name!r} already exists at {target}; "
            "pass overwrite=True to replace it."
        )
    assert_composition_acyclic(
        cdir,
        manifest,
        exclude_filename=clean_name if overwrite else None,
    )
    cdir.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(dict(manifest), indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{clean_name}.", suffix=".tmp", dir=str(cdir))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return target


def _record_priority_key(
    rec: Mapping[str, Any],
    *,
    preferred_edge_set: frozenset[tuple[str, str]] = frozenset(),
) -> tuple[int, int, tuple[tuple[str, str], ...], str]:
    """Deterministic retention order: preferred edges first, then higher occurrences, canonical edges/name."""
    edges_list = rec.get("edges", ())
    edges_canon = tuple(sorted(edges_list))
    is_preferred = 0 if (preferred_edge_set and any(e in preferred_edge_set for e in edges_list)) else 1
    return (is_preferred, -int(rec.get("occurrences", 0)), edges_canon, str(rec.get("name", "")))


def reconcile_compositions_dir(
    comp_dir: Path | str,
    *,
    dry_run: bool = False,
    preferred_edges: Sequence[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Idempotently quarantine cyclic manifests in *comp_dir* until DAG is cycle-free.

    Retains manifests greedily in deterministic priority order (explicit
    *preferred_edges* first when provided, then higher ``occurrences``, then
    lexicographically canonical edge list and filename). Any manifest whose edges
    would create a self-loop, 2-node mutual recursion, or N-node directed cycle
    against the already-retained set is atomically moved into
    ``<comp_dir>/_quarantine/<filename>`` so metadata files like ``health.json``
    and valid acyclic manifests are never touched.
    """
    cdir = Path(comp_dir)
    quarantine_dir = cdir / QUARANTINE_DIRNAME
    if not cdir.is_dir():
        return {
            "ok": True,
            "comp_dir": str(cdir),
            "quarantine_dir": str(quarantine_dir),
            "dry_run": bool(dry_run),
            "cycles_before": 0,
            "cycles_after": 0,
            "cycle_details_before": [],
            "cycle_details_after": [],
            "quarantined": [],
            "preserved": [],
            "pruned_edges": [],
            "idempotent_noop": True,
        }

    records = _load_composition_records(cdir)
    before_cycles = _detect_cycles_from_graph(_build_graph(records))
    if not before_cycles:
        return {
            "ok": True,
            "comp_dir": str(cdir),
            "quarantine_dir": str(quarantine_dir),
            "dry_run": bool(dry_run),
            "cycles_before": 0,
            "cycles_after": 0,
            "cycle_details_before": [],
            "cycle_details_after": [],
            "quarantined": [],
            "preserved": [str(r["name"]) for r in records],
            "pruned_edges": [],
            "idempotent_noop": True,
        }

    preferred_edge_set = frozenset((str(s).strip(), str(d).strip()) for s, d in (preferred_edges or ()))
    ordered = sorted(
        records,
        key=lambda rec: _record_priority_key(rec, preferred_edge_set=preferred_edge_set),
    )
    retained_graph: dict[str, set[str]] = {}
    preserved_names: list[str] = []
    to_quarantine: list[dict[str, Any]] = []
    pruned_edges: set[tuple[str, str]] = set()

    for rec in ordered:
        edges: list[tuple[str, str]] = rec["edges"]
        if not edges:
            preserved_names.append(str(rec["name"]))
            continue

        trial_graph: dict[str, set[str]] = {k: set(v) for k, v in retained_graph.items()}
        for src, dst in edges:
            trial_graph.setdefault(src, set()).add(dst)

        if _detect_cycles_from_graph(trial_graph):
            to_quarantine.append(rec)
            pruned_edges.update(edges)
        else:
            retained_graph = trial_graph
            preserved_names.append(str(rec["name"]))

    quarantined_names: list[str] = []
    if not dry_run and to_quarantine:
        quarantine_dir.mkdir(parents=True, exist_ok=True)
        for rec in to_quarantine:
            src_path: Path = rec["path"]
            dst_path = quarantine_dir / src_path.name
            if dst_path.exists():
                dst_path.unlink()
            os.replace(src_path, dst_path)
            quarantined_names.append(src_path.name)
    else:
        quarantined_names = [str(rec["name"]) for rec in to_quarantine]

    after_cycles = _detect_cycles_from_graph(retained_graph)
    return {
        "ok": len(after_cycles) == 0,
        "comp_dir": str(cdir),
        "quarantine_dir": str(quarantine_dir),
        "dry_run": bool(dry_run),
        "cycles_before": len(before_cycles),
        "cycles_after": len(after_cycles),
        "cycle_details_before": before_cycles,
        "cycle_details_after": after_cycles,
        "quarantined": sorted(quarantined_names),
        "preserved": sorted(preserved_names),
        "pruned_edges": [f"{src}->{dst}" for src, dst in sorted(pruned_edges)],
        "idempotent_noop": len(quarantined_names) == 0,
    }


__all__ = [
    "QUARANTINE_DIRNAME",
    "SKIP_METADATA_FILENAMES",
    "CompositionCycleError",
    "assert_composition_acyclic",
    "detect_composition_cycles",
    "detect_cycles_involving_node",
    "extract_directed_edges",
    "extract_sequence_edges",
    "persist_composition_manifest",
    "reconcile_compositions_dir",
    "would_introduce_cycle",
]
