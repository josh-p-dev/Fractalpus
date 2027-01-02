"""Layer 6: BM25F search, callers/callees, reverse-impact BFS, and fast impact tests."""

from __future__ import annotations

import ast
import math
import os
import sqlite3
from collections import deque
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .ast_scanner_cell import _iter_target_names
from .constants_cell import (
    _TOKEN_RE,
    IGNORED_DIRS,
    SearchHit,
    _is_test_file,
    _strip_leading_dot_slash,
    db_total_size_bytes,
    get_code_graph_max_bytes,
)
from .gitignore_cell import _load_gitignore, _to_posix_rel
from .resolver_cell import _test_tree_references_targets


def fast_impact_tests_impl(
    cls: type[Any],
    repo_root: Path | str,
    changed_paths: Iterable[str | Path],
    *,
    max_depth: int = 1,
) -> dict[str, Any]:
    """Compute impacted test files without building a full cold SQLite graph."""
    root = Path(repo_root).resolve()
    gitignore = _load_gitignore(root)

    normalized_changed: list[str] = []
    seen_changed: set[str] = set()
    for raw_path in changed_paths:
        rel = _to_posix_rel(raw_path, root, gitignore=gitignore)
        if rel is None:
            fallback = _strip_leading_dot_slash(str(raw_path))
            if fallback and not gitignore.is_ignored_path(fallback):
                rel = fallback
        if rel and rel not in seen_changed:
            seen_changed.add(rel)
            normalized_changed.append(rel)

    # Warm DB fast path: reuse existing complete cache DB if within size cap.
    db_path = root / ".ops" / "cache" / "code_graph.db"
    if db_path.is_file() and db_total_size_bytes(db_path) <= get_code_graph_max_bytes():
        try:
            with cls.for_repo(root) as graph:
                if graph.is_build_complete():
                    return graph.impact_tests(normalized_changed, max_depth=max_depth)
        except (sqlite3.Error, OSError):
            pass

    # Multi-hop fallback without warm DB.
    if max_depth > 1:
        with cls.open_for_impact(root, persist=False) as graph:
            return graph.impact_tests(normalized_changed, max_depth=max_depth)

    # Step 1: Fail-closed parse check on ALL changed .py files.
    parse_errors: dict[str, str] = {}
    non_test_changed_py: set[str] = set()
    symbols_by_file: dict[str, dict[str, str]] = {}
    exported_symbol_files: dict[str, set[str]] = {}
    needles: set[str] = set()

    for rel in normalized_changed:
        if not rel.endswith(".py"):
            continue
        full_path = root / rel
        if not full_path.is_file():
            continue
        try:
            source = full_path.read_bytes().decode("utf-8")
            tree = ast.parse(source, filename=rel)
        except (SyntaxError, UnicodeDecodeError, OSError) as exc:
            parse_errors[rel] = f"{type(exc).__name__}: {exc}"
            continue

        if _is_test_file(rel):
            continue

        non_test_changed_py.add(rel)
        p = Path(rel)
        needles.add(rel)
        needles.add(p.name)
        if p.stem:
            needles.add(p.stem)
        if p.name == "__init__.py":
            if p.parent.name:
                needles.add(p.parent.name)
            pkg_parts = list(p.parent.parts)
            if pkg_parts:
                needles.add(".".join(pkg_parts))
        else:
            dotted_parts = list(p.with_suffix("").parts)
            if dotted_parts:
                needles.add(".".join(dotted_parts))

        file_syms: dict[str, str] = {}
        for node in tree.body:
            if isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                name = node.name
                file_syms[name] = f"{rel}::{name}"
                exported_symbol_files.setdefault(name, set()).add(rel)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    for name in _iter_target_names(target):
                        if name.startswith("__") and name.endswith("__"):
                            continue
                        file_syms[name] = f"{rel}::{name}"
                        exported_symbol_files.setdefault(name, set()).add(rel)
            elif isinstance(node, ast.AnnAssign):
                for name in _iter_target_names(node.target):
                    if name.startswith("__") and name.endswith("__"):
                        continue
                    file_syms[name] = f"{rel}::{name}"
                    exported_symbol_files.setdefault(name, set()).add(rel)
        if file_syms:
            symbols_by_file[rel] = file_syms

    # Step 2: Test-only / zero-depth immediate short-circuit.
    impacted_files: set[str] = set(normalized_changed)
    impacted_tests: set[str] = {
        p for p in normalized_changed if _is_test_file(p) and (root / p).is_file()
    }
    if max_depth <= 0 or not non_test_changed_py:
        return {
            "impacted_files": sorted(impacted_files),
            "impacted_tests": sorted(impacted_tests),
            "parse_errors": parse_errors,
            "max_depth": int(max_depth),
        }

    # Step 3: Direct 1-hop test scan across tests/ with substring pre-filter.
    file_set: set[str] = set(non_test_changed_py)
    for rel in non_test_changed_py:
        if rel.startswith("scripts/"):
            mirror = "hooks/" + rel[len("scripts/") :]
            if (root / mirror).is_file():
                file_set.add(mirror)
        elif rel.startswith("hooks/"):
            mirror = "scripts/" + rel[len("hooks/") :]
            if (root / mirror).is_file():
                file_set.add(mirror)

    unique_changed_symbols: dict[str, str] = {
        name: f"{next(iter(rels))}::{name}"
        for name, rels in exported_symbol_files.items()
        if len(rels) == 1
    }
    needles.discard("")
    needle_tuple = tuple(sorted(needles))

    tests_dir = root / "tests"
    if tests_dir.is_dir() and needle_tuple:
        for dirpath, dirnames, filenames in os.walk(tests_dir):
            cur_dir = Path(dirpath)
            try:
                rel_dir = cur_dir.relative_to(root)
                rel_dir_posix = "" if not rel_dir.parts else "/".join(rel_dir.parts)
            except ValueError:
                rel_dir_posix = ""
            dirnames[:] = sorted(
                d
                for d in dirnames
                if d not in IGNORED_DIRS
                and not (d == "fixtures" and cur_dir == tests_dir)
                and not gitignore.is_ignored(
                    f"{rel_dir_posix}/{d}" if rel_dir_posix else d, is_dir=True
                )
            )
            for fname in sorted(filenames):
                if not fname.endswith(".py"):
                    continue
                if not (fname.startswith("test_") or fname.endswith("_test.py")):
                    continue
                full_path = cur_dir / fname
                try:
                    rel = "/".join(full_path.relative_to(root).parts)
                except ValueError:
                    continue
                if gitignore.is_ignored(rel, is_dir=False):
                    continue
                if rel in impacted_tests or not _is_test_file(rel):
                    continue
                try:
                    source = full_path.read_bytes().decode("utf-8")
                except (UnicodeDecodeError, OSError) as exc:
                    parse_errors[rel] = f"{type(exc).__name__}: {exc}"
                    continue
                if not any(needle in source for needle in needle_tuple):
                    continue
                try:
                    tree = ast.parse(source, filename=rel)
                except SyntaxError as exc:
                    parse_errors[rel] = f"{type(exc).__name__}: {exc}"
                    continue
                if _test_tree_references_targets(
                    tree,
                    rel,
                    non_test_changed_py,
                    file_set,
                    symbols_by_file,
                    unique_changed_symbols,
                ):
                    impacted_tests.add(rel)
                    impacted_files.add(rel)

    return {
        "impacted_files": sorted(impacted_files),
        "impacted_tests": sorted(impacted_tests),
        "parse_errors": parse_errors,
        "max_depth": int(max_depth),
    }


def search_bm25f_impl(
    conn: sqlite3.Connection, query: str, limit: int = 10
) -> list[SearchHit]:
    """Search indexed symbols using weighted FTS5 BM25F with confidence scoring."""
    tokens = _TOKEN_RE.findall(query)
    if not tokens or limit <= 0:
        return []

    quoted = [f'"{tok}"' for tok in tokens]
    sql = """
        SELECT s.qual_id, s.rel_path, s.name, s.kind, s.line,
               bm25(symbols_fts, 10.0, 2.0, 3.0, 1.0) AS bm25_raw
        FROM symbols_fts
        JOIN symbols s ON s.rowid = symbols_fts.rowid
        WHERE symbols_fts MATCH ?
    """
    cur = conn.cursor()
    and_expr = " ".join(quoted)
    rows = cur.execute(sql, (and_expr,)).fetchall()
    if not rows and len(quoted) > 1:
        or_expr = " OR ".join(quoted)
        rows = cur.execute(sql, (or_expr,)).fetchall()
    if not rows:
        return []

    query_lower = query.strip().lower()
    scored: list[tuple[float, str, str, str, str, int, float]] = []
    for qual_id, rel_path, name, kind, line, bm25_raw in rows:
        raw_val = float(bm25_raw)
        pos_score = max(1e-9, -raw_val)
        if name.lower() == query_lower:
            pos_score *= 1.03
        if kind == "class":
            pos_score *= 1.01
        scored.append((pos_score, qual_id, rel_path, name, kind, int(line), raw_val))

    scored.sort(key=lambda item: (-item[0], item[1]))
    top1_score = scored[0][0]
    if len(scored) == 1:
        gap_top2 = 1.0
    else:
        top2_score = scored[1][0]
        gap_top2 = max(0.0, (top1_score - top2_score) / top1_score)

    clarity = max(0.0, min(30.0, math.sqrt(gap_top2) * 40.0 - 8.0))
    hits: list[SearchHit] = []
    for boosted, qual_id, rel_path, name, kind, line, raw_val in scored[:limit]:
        normalized = boosted / top1_score
        confidence = round(min(100.0, normalized * 70.0 + clarity), 2)
        hits.append(
            SearchHit(
                qual_id=qual_id,
                bm25_raw=raw_val,
                normalized=normalized,
                gap_top2=gap_top2,
                confidence=confidence,
                rel_path=rel_path,
                name=name,
                kind=kind,
                line=line,
                clarity=clarity,
            )
        )
    return hits


def resolve_symbol_arg_impl(conn: sqlite3.Connection, sym: str) -> str:
    """Resolve a symbol argument to a unique ``qual_id`` if unambiguous."""
    cur = conn.cursor()
    row = cur.execute(
        "SELECT qual_id FROM symbols WHERE qual_id = ?", (sym,)
    ).fetchone()
    if row is not None:
        return str(row[0])
    matches = cur.execute(
        "SELECT qual_id FROM symbols WHERE name = ?", (sym,)
    ).fetchall()
    if len(matches) == 1:
        return str(matches[0][0])
    return sym


def callers_impl(conn: sqlite3.Connection, sym: str) -> list[str]:
    """Return sorted unique ``from_qual`` values of resolved edges targeting ``sym``."""
    target = resolve_symbol_arg_impl(conn, sym)
    rows = conn.execute(
        "SELECT DISTINCT from_qual FROM edges WHERE resolved = 1 AND to_qual = ? ORDER BY from_qual",
        (target,),
    ).fetchall()
    return [str(r[0]) for r in rows]


def callees_impl(conn: sqlite3.Connection, sym: str) -> list[str]:
    """Return sorted unique ``to_qual`` values of resolved edges originating from ``sym``."""
    source = resolve_symbol_arg_impl(conn, sym)
    rows = conn.execute(
        "SELECT DISTINCT to_qual FROM edges WHERE resolved = 1 AND from_qual = ? AND to_qual IS NOT NULL ORDER BY to_qual",
        (source,),
    ).fetchall()
    return [str(r[0]) for r in rows]


def impact_impl(
    conn: sqlite3.Connection,
    repo_root: Path,
    rel_paths: Iterable[str | Path],
    max_depth: int = 3,
) -> set[str]:
    """Compute transitive reverse-dependency file impact set up to ``max_depth`` hops."""
    seeds: list[str] = []
    visited: set[str] = set()
    for raw_path in rel_paths:
        rel = _to_posix_rel(raw_path, repo_root)
        if rel is None:
            fallback = _strip_leading_dot_slash(str(raw_path))
            if fallback:
                rel = fallback
        if rel and rel not in visited:
            visited.add(rel)
            seeds.append(rel)

    if not seeds or max_depth <= 0:
        return visited

    cur = conn.cursor()
    queue: deque[tuple[str, int]] = deque((s, 0) for s in seeds)
    while queue:
        current, depth = queue.popleft()
        if depth >= max_depth:
            continue
        rows = cur.execute(
            "SELECT from_qual FROM edges "
            "WHERE resolved = 1 AND to_qual = ? AND kind IN ('call', 'import') "
            "UNION ALL "
            "SELECT from_qual FROM edges "
            "WHERE resolved = 1 AND to_qual >= ? AND to_qual < ? AND kind IN ('call', 'import')",
            (current, f"{current}::", f"{current}:;"),
        ).fetchall()
        dependents = {str(r[0]).split("::", 1)[0] for r in rows}
        dependents.discard(current)
        for dependent in sorted(dependents):
            if dependent not in visited:
                visited.add(dependent)
                queue.append((dependent, depth + 1))

    return visited


def impact_tests_impl(
    graph: Any,
    changed_paths: Iterable[str | Path],
    *,
    max_depth: int = 3,
) -> dict[str, Any]:
    """Compute impacted files and filtered test files for ``changed_paths``."""
    changed_list = list(changed_paths)
    graph.update_incremental(changed_list, repo_root=graph.repo_root)
    impacted_files = sorted(graph.impact(changed_list, max_depth=max_depth))
    impacted_tests = [
        p
        for p in impacted_files
        if _is_test_file(p) and (graph.repo_root / p).is_file()
    ]
    return {
        "impacted_files": impacted_files,
        "impacted_tests": impacted_tests,
        "parse_errors": dict(graph.last_parse_errors),
        "max_depth": int(max_depth),
    }
