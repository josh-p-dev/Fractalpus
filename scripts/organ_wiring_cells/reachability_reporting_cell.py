"""Layer 4 cell: entrypoint BFS reachability check and human-readable text formatters."""

from __future__ import annotations

import ast
import time
from collections import defaultdict, deque
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from .exemptions_cell import parse_wiring_exemption
from .policy_constants_cell import (
    _EXCLUDED_PYTHON_DIRS,
    SCHEMA_VERSION,
    _extract_dynamic_import_literal,
    _is_static_exempt_python,
    _is_test_rel_path,
    _iter_files_pruned,
    _iter_runtime_nodes,
    _module_package,
    _norm_path,
    _path_to_module_id,
    _resolve_relative_import,
    _resolve_target_module,
)


def _is_entrypoint_reachability_root(rel_path: str) -> bool:
    """Return True for real CLI/MCP/autopilot/hook/script root entrypoints."""
    norm = _norm_path(rel_path)
    if norm.startswith("fractalpus/commands/"):
        return True
    if norm.startswith("fractalpus/cli") and norm.endswith(".py") and "/" not in norm[len("fractalpus/"):]:
        return True
    if norm.startswith("fractalpus/mcp_server/"):
        return True
    if norm.startswith("fractalpus/autopilot/subsystems/"):
        return True
    if norm.startswith("hooks/"):
        return True
    return bool(norm.startswith("scripts/"))


def _is_same_package_init_barrel_edge(
    src_mod: str,
    src_rel: str,
    dst_mod: str,
    dst_rel: str,
) -> bool:
    """Return True if ``src -> dst`` is a same-package ``__init__.py`` barrel re-export edge."""
    src_norm = _norm_path(src_rel)
    if not (src_norm == "__init__.py" or src_norm.endswith("/__init__.py")):
        return False
    dst_norm = _norm_path(dst_rel)
    src_dir = src_norm.rsplit("/", 1)[0] if "/" in src_norm else ""
    dst_dir = dst_norm.rsplit("/", 1)[0] if "/" in dst_norm else ""
    if not src_dir:
        return False
    return dst_dir == src_dir or dst_mod.startswith(src_mod + ".")


def check_entrypoint_reachability(
    repo_root: Path,
    *,
    today: date | None = None,
) -> dict[str, Any]:
    """Check BFS reachability from real entrypoints, excluding same-package ``__init__.py`` barrel edges."""
    t0 = time.perf_counter()
    root = Path(repo_root).resolve()
    today_date = today or datetime.now(timezone.utc).date()

    all_nodes: dict[str, str] = {}
    sources: dict[str, str] = {}
    parse_errors: list[dict[str, str]] = []

    for base_name in ("fractalpus", "hooks", "scripts"):
        base_dir = root / base_name
        if not base_dir.is_dir():
            continue
        for py_path in _iter_files_pruned(base_dir, suffix=".py", excluded_dirs=_EXCLUDED_PYTHON_DIRS):
            rel = _norm_path(str(py_path.relative_to(root)))
            if _is_test_rel_path(rel):
                continue
            mod_id = _path_to_module_id(rel)
            if not mod_id:
                continue
            all_nodes[mod_id] = rel
            try:
                sources[mod_id] = py_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                parse_errors.append({"file": rel, "error": str(exc)})

    known_modules = set(all_nodes.keys())
    adj: dict[str, set[str]] = defaultdict(set)

    for mod_id, rel in all_nodes.items():
        src = sources.get(mod_id)
        if src is None:
            continue
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError as exc:
            parse_errors.append({"file": rel, "error": str(exc)})
            continue

        pkg = _module_package(rel, mod_id)
        targets: set[str] = set()
        for node in _iter_runtime_nodes(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    resolved = _resolve_target_module(alias.name, known_modules)
                    if resolved:
                        targets.add(resolved)
            elif isinstance(node, ast.ImportFrom):
                base = (
                    _resolve_relative_import(pkg, node.level, node.module)
                    if node.level > 0
                    else (node.module or "")
                )
                if base:
                    resolved_base = _resolve_target_module(base, known_modules)
                    if resolved_base:
                        targets.add(resolved_base)
                    for alias in node.names:
                        if alias.name == "*":
                            continue
                        sub = f"{base}.{alias.name}"
                        if sub in known_modules:
                            targets.add(sub)
            elif isinstance(node, ast.Call):
                dyn = _extract_dynamic_import_literal(node)
                if dyn:
                    resolved_dyn = _resolve_target_module(dyn, known_modules)
                    if resolved_dyn:
                        targets.add(resolved_dyn)

        for target in targets:
            if target == mod_id or target not in all_nodes:
                continue
            target_rel = all_nodes[target]
            if _is_same_package_init_barrel_edge(mod_id, rel, target, target_rel):
                continue
            adj[mod_id].add(target)

    roots = sorted(
        mod_id for mod_id, rel in all_nodes.items() if _is_entrypoint_reachability_root(rel)
    )
    visited: dict[str, str] = {}
    queue: deque[tuple[str, str]] = deque()
    for r in roots:
        visited[r] = all_nodes[r]
        queue.append((r, all_nodes[r]))

    while queue:
        cur, origin = queue.popleft()
        for nxt in sorted(adj.get(cur, ())):
            if nxt in visited:
                continue
            visited[nxt] = origin
            queue.append((nxt, origin))

    reachable_modules: list[str] = []
    unreachable_modules: list[str] = []
    findings: list[dict[str, Any]] = []

    for mod_id, rel in sorted(all_nodes.items()):
        if not rel.startswith("fractalpus/"):
            continue
        if _is_static_exempt_python(rel) is not None:
            continue
        if _is_entrypoint_reachability_root(rel):
            reachable_modules.append(rel)
            continue
        src = sources.get(mod_id, "")
        w_ex = parse_wiring_exemption(src, today_date)
        if w_ex and w_ex["status"] == "valid":
            continue
        if mod_id in visited:
            reachable_modules.append(rel)
        else:
            unreachable_modules.append(rel)
            findings.append(
                {
                    "rule": "unreachable_from_entrypoint",
                    "file": rel,
                    "line": 1,
                    "organ_id": mod_id,
                    "message": (
                        f"Module '{rel}' is unreachable from real entrypoints "
                        "(excluding same-package __init__.py barrel-only edges)."
                    ),
                }
            )

    latency_ms = (time.perf_counter() - t0) * 1000.0
    counts = {
        "roots": len(roots),
        "reachable": len(reachable_modules),
        "unreachable": len(unreachable_modules),
        "findings": len(findings),
        "parse_errors": len(parse_errors),
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "mode": "entrypoint_reachability",
        "repo_root": str(root),
        "passed": len(findings) == 0 and len(parse_errors) == 0,
        "latency_ms": round(latency_ms, 2),
        "counts": counts,
        "findings": findings,
        "parse_errors": parse_errors,
        "reachable_modules": reachable_modules,
        "unreachable_modules": unreachable_modules,
    }


def _format_entrypoint_reachability_text(report: dict[str, Any]) -> str:
    c = report["counts"]
    status = "OK" if report["passed"] else "FAIL"
    lines = [
        (
            f"{status} [entrypoint_reachability]: roots={c['roots']} "
            f"reachable={c['reachable']} unreachable={c['unreachable']} "
            f"findings={c['findings']} ({report['latency_ms']:.1f}ms)"
        )
    ]
    for item in report["findings"]:
        lines.append(f"  [{item['rule']}] {item['file']}:{item['line']} - {item['message']}")
    return "\n".join(lines)


def _format_cli_shelfware_text(report: dict[str, Any]) -> str:
    lines = [
        f"CLI-ONLY AUTONOMIC SHELFWARE AUDIT: count={report['count']} ({report['latency_ms']:.1f}ms)"
    ]
    for item in report["shelfware_modules"]:
        lines.append(
            f"  [cli_only_autonomic_shelfware] {item['file']} ({item['organ_id']}) "
            f"reachable_from={item['reachable_from']}"
        )
    return "\n".join(lines)


def _format_text(report: dict[str, Any]) -> str:
    c = report["counts"]
    status = "OK" if report["passed"] else "FAIL"
    lines = [
        (
            f"{status} [{report['mode']}]: checked={c['organs_checked']} "
            f"wired={c['wired_and_consumed']} gaps={c['integration_gaps']} "
            f"unrealized={c['unrealized_potential']} findings={c['findings']} "
            f"({report['latency_ms']:.1f}ms)"
        )
    ]
    for item in report["findings"]:
        lines.append(f"  [{item['rule']}] {item['file']}:{item['line']} - {item['message']}")
    for err in report["parse_errors"]:
        lines.append(f"  [parse_error] {err['file']} - {err['error']}")
    return "\n".join(lines)
