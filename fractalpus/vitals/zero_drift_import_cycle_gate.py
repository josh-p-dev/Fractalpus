"""Zero-Drift Vitals AST Import-Cycle Regression Gate (GT-3 #9201).

Pure Python 3.10+ stdlib AST auditor that builds the runtime module import
graph (ignoring ``if TYPE_CHECKING:`` branches), resolves relative imports
accurately within packages and subpackages, and detects strongly connected
import cycles fail-closed with exact cycle chains.
"""

from __future__ import annotations

import ast
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ZERO_DRIFT_IMPORT_CYCLE_SCHEMA_VERSION: str = "gt3.zero_drift_import_cycle_gate.v1"

_DEFAULT_EXCLUDE_DIRS: frozenset[str] = frozenset(
    {
        "__pycache__",
        ".git",
        ".venv",
        "venv",
        "node_modules",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
    }
)


@dataclass(frozen=True)
class ImportCycleFinding:
    """Single strongly connected runtime import cycle with exact chain."""

    cycle: tuple[str, ...]
    nodes: tuple[str, ...]
    length: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "cycle": list(self.cycle),
            "nodes": list(self.nodes),
            "length": self.length,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ImportCycleGateReport:
    """Fail-closed report emitted by :func:`audit_import_cycles`."""

    schema_version: str
    cycle_free: bool
    status: str
    target_path: str
    scanned_modules: tuple[str, ...]
    cycles: tuple[ImportCycleFinding, ...]
    errors: tuple[str, ...]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "cycle_free": self.cycle_free,
            "status": self.status,
            "target_path": self.target_path,
            "scanned_modules": list(self.scanned_modules),
            "cycles": [c.to_dict() for c in self.cycles],
            "errors": list(self.errors),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class _ModuleEntry:
    name: str
    path: Path
    is_package: bool


def _is_type_checking_if(node: ast.If) -> bool:
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _iter_runtime_nodes(tree: ast.AST) -> Iterable[ast.AST]:
    """Yield AST nodes while skipping ``if TYPE_CHECKING:`` branches."""
    stack: list[ast.AST] = [tree]
    while stack:
        current = stack.pop()
        if isinstance(current, ast.If) and _is_type_checking_if(current):
            stack.extend(current.orelse)
            continue
        yield current
        stack.extend(ast.iter_child_nodes(current))


def _module_name_for_path(
    file_path: Path,
    root_dir: Path,
    *,
    root_prefix: str,
) -> tuple[str, bool]:
    rel = file_path.relative_to(root_dir)
    parts = list(rel.parts)
    is_package = parts[-1] == "__init__.py"
    if is_package:
        parts = parts[:-1]
    else:
        parts[-1] = parts[-1][:-3]  # strip ".py"
    if root_prefix:
        parts = [root_prefix, *parts]
    return ".".join(parts), is_package


def _discover_modules(
    target: Path,
    *,
    package_name: str,
    exclude_dirs: frozenset[str],
) -> tuple[dict[str, _ModuleEntry], str | None]:
    if not target.exists():
        return {}, f"target path does not exist: {target}"

    if target.is_file():
        if target.suffix != ".py":
            return {}, f"target file is not a Python module: {target}"
        mod_name = package_name or target.stem
        return {
            mod_name: _ModuleEntry(
                name=mod_name,
                path=target,
                is_package=target.name == "__init__.py",
            )
        }, None

    if not target.is_dir():
        return {}, f"target path is neither file nor directory: {target}"

    if package_name:
        root_prefix = package_name.strip(".")
    elif (target / "__init__.py").is_file():
        root_prefix = target.name
    else:
        root_prefix = ""

    modules: dict[str, _ModuleEntry] = {}
    for py_path in sorted(target.rglob("*.py")):
        rel_parts = py_path.relative_to(target).parts
        if any(part in exclude_dirs for part in rel_parts[:-1]):
            continue
        mod_name, is_package = _module_name_for_path(
            py_path,
            target,
            root_prefix=root_prefix,
        )
        if not mod_name:
            continue
        modules[mod_name] = _ModuleEntry(
            name=mod_name,
            path=py_path,
            is_package=is_package,
        )

    return modules, None


def _resolve_import_from(
    entry: _ModuleEntry,
    node: ast.ImportFrom,
    known_modules: frozenset[str],
) -> list[str]:
    raw_mod = node.module or ""
    if node.level == 0:
        if raw_mod == "__future__":
            return []
        target_base = raw_mod
    else:
        base_parts = entry.name.split(".")
        if not entry.is_package:
            base_parts = base_parts[:-1]
        up_levels = node.level - 1
        if up_levels > len(base_parts):
            return []
        anchor = base_parts[: len(base_parts) - up_levels]
        if raw_mod:
            target_base = ".".join([*anchor, *raw_mod.split(".")])
        else:
            target_base = ".".join(anchor)

    resolved: list[str] = []
    if target_base and target_base in known_modules:
        resolved.append(target_base)

    for alias in node.names:
        if alias.name == "*":
            continue
        candidate = f"{target_base}.{alias.name}" if target_base else alias.name
        if candidate in known_modules:
            resolved.append(candidate)

    return resolved


def _extract_runtime_edges(
    entry: _ModuleEntry,
    tree: ast.Module,
    known_modules: frozenset[str],
) -> list[str]:
    targets: set[str] = set()
    for node in _iter_runtime_nodes(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "__future__":
                    continue
                if alias.name in known_modules and alias.name != entry.name:
                    targets.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            for target in _resolve_import_from(entry, node, known_modules):
                if target != entry.name:
                    targets.add(target)
    return sorted(targets)


def _tarjan_sccs(graph: dict[str, list[str]]) -> list[list[str]]:
    """Iterative Tarjan SCC decomposition (safe for arbitrarily deep graphs)."""
    index_counter = 0
    indices: dict[str, int] = {}
    lowlinks: dict[str, int] = {}
    on_stack: set[str] = set()
    tarjan_stack: list[str] = []
    sccs: list[list[str]] = []

    for root in sorted(graph):
        if root in indices:
            continue
        call_stack: list[tuple[str, int]] = [(root, 0)]
        indices[root] = index_counter
        lowlinks[root] = index_counter
        index_counter += 1
        tarjan_stack.append(root)
        on_stack.add(root)

        while call_stack:
            node, next_idx = call_stack[-1]
            neighbors = graph.get(node, [])
            if next_idx < len(neighbors):
                call_stack[-1] = (node, next_idx + 1)
                neighbor = neighbors[next_idx]
                if neighbor not in indices:
                    indices[neighbor] = index_counter
                    lowlinks[neighbor] = index_counter
                    index_counter += 1
                    tarjan_stack.append(neighbor)
                    on_stack.add(neighbor)
                    call_stack.append((neighbor, 0))
                elif neighbor in on_stack:
                    lowlinks[node] = min(lowlinks[node], indices[neighbor])
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    lowlinks[parent] = min(lowlinks[parent], lowlinks[node])
                if lowlinks[node] == indices[node]:
                    component: list[str] = []
                    while True:
                        member = tarjan_stack.pop()
                        on_stack.remove(member)
                        component.append(member)
                        if member == node:
                            break
                    sccs.append(sorted(component))

    return sccs


def _canonicalize_cycle(path: list[str]) -> tuple[str, ...]:
    """Rotate a cycle path to begin at its lexicographically smallest node."""
    if not path:
        return ()
    min_node = min(path)
    min_idx = path.index(min_node)
    rotated = path[min_idx:] + path[:min_idx]
    return (*rotated, min_node)


def _shortest_cycle_from(
    start: str,
    scc_set: frozenset[str],
    graph: dict[str, list[str]],
) -> tuple[str, ...] | None:
    """Find the shortest deterministic directed cycle returning to ``start``."""
    queue: deque[list[str]] = deque()
    visited: set[str] = set()
    for neighbor in graph.get(start, []):
        if neighbor not in scc_set:
            continue
        if neighbor == start:
            return (start, start)
        if neighbor not in visited:
            visited.add(neighbor)
            queue.append([start, neighbor])

    while queue:
        path = queue.popleft()
        last = path[-1]
        for neighbor in graph.get(last, []):
            if neighbor not in scc_set:
                continue
            if neighbor == start:
                return _canonicalize_cycle(path)
            if neighbor not in visited:
                visited.add(neighbor)
                queue.append([*path, neighbor])
    return None


def _extract_cycles_for_scc(
    scc_nodes: list[str],
    graph: dict[str, list[str]],
) -> list[tuple[str, ...]]:
    """Extract deterministic cycle chains covering every node in a non-trivial SCC."""
    scc_set = frozenset(scc_nodes)
    seen_cycles: set[tuple[str, ...]] = set()
    covered: set[str] = set()

    for node in scc_nodes:
        if node in covered:
            continue
        cycle = _shortest_cycle_from(node, scc_set, graph)
        if cycle is not None:
            seen_cycles.add(cycle)
            covered.update(cycle[:-1])

    return sorted(seen_cycles, key=lambda c: (len(c), c))


def audit_import_cycles(
    target_path: str | Path,
    *,
    package_name: str = "",
    exclude_dirs: Iterable[str] | None = None,
    path_label: str = "",
) -> ImportCycleGateReport:
    """Audit Python modules under ``target_path`` for runtime AST import cycles.

    Fails closed (``cycle_free=False``) on missing/unreadable paths, syntax
    errors, or any strongly connected runtime import cycle. ``if TYPE_CHECKING:``
    branches are excluded from the runtime import graph.
    """
    created_at = datetime.now(timezone.utc).isoformat()
    target = Path(target_path)
    label = path_label or str(target_path)
    effective_excludes = (
        frozenset(exclude_dirs) if exclude_dirs is not None else _DEFAULT_EXCLUDE_DIRS
    )

    modules, discovery_err = _discover_modules(
        target,
        package_name=package_name,
        exclude_dirs=effective_excludes,
    )
    if discovery_err is not None:
        return ImportCycleGateReport(
            schema_version=ZERO_DRIFT_IMPORT_CYCLE_SCHEMA_VERSION,
            cycle_free=False,
            status="error",
            target_path=label,
            scanned_modules=(),
            cycles=(),
            errors=(discovery_err,),
            created_at=created_at,
        )

    known_modules = frozenset(modules)
    graph: dict[str, list[str]] = {name: [] for name in sorted(modules)}
    errors: list[str] = []

    for mod_name in sorted(modules):
        entry = modules[mod_name]
        try:
            source = entry.path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(
                f"failed to read {entry.path}: {type(exc).__name__}: {exc}"
            )
            continue
        try:
            tree = ast.parse(source, filename=str(entry.path))
        except (SyntaxError, ValueError) as exc:
            errors.append(
                f"syntax error in {entry.path}: {type(exc).__name__}: {exc}"
            )
            continue
        graph[mod_name] = _extract_runtime_edges(entry, tree, known_modules)

    if errors:
        return ImportCycleGateReport(
            schema_version=ZERO_DRIFT_IMPORT_CYCLE_SCHEMA_VERSION,
            cycle_free=False,
            status="error",
            target_path=label,
            scanned_modules=tuple(sorted(modules)),
            cycles=(),
            errors=tuple(errors),
            created_at=created_at,
        )

    sccs = _tarjan_sccs(graph)
    findings: list[ImportCycleFinding] = []
    for scc in sccs:
        if len(scc) < 2:
            continue
        for cycle in _extract_cycles_for_scc(scc, graph):
            unique_nodes = tuple(sorted(set(cycle[:-1])))
            chain = " -> ".join(cycle)
            findings.append(
                ImportCycleFinding(
                    cycle=cycle,
                    nodes=unique_nodes,
                    length=len(cycle) - 1,
                    reason=f"runtime import cycle detected: {chain}",
                )
            )

    findings.sort(key=lambda f: (f.length, f.cycle))
    cycle_free = len(findings) == 0
    return ImportCycleGateReport(
        schema_version=ZERO_DRIFT_IMPORT_CYCLE_SCHEMA_VERSION,
        cycle_free=cycle_free,
        status="ok" if cycle_free else "fail",
        target_path=label,
        scanned_modules=tuple(sorted(modules)),
        cycles=tuple(findings),
        errors=(),
        created_at=created_at,
    )


__all__ = [
    "ZERO_DRIFT_IMPORT_CYCLE_SCHEMA_VERSION",
    "ImportCycleFinding",
    "ImportCycleGateReport",
    "audit_import_cycles",
]
