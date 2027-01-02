"""Layer 5: Edge resolution, full build, incremental update, and Salsa durability refresh."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .ast_scanner_cell import (
    _parse_python_file_with_error,
    _read_import_aliases_from_disk,
)
from .constants_cell import (
    DURABILITY_HIGH,
    DURABILITY_LOW,
    classify_durability,
    db_total_size_bytes,
)
from .gitignore_cell import _load_gitignore, _to_posix_rel, _walk_python_files
from .resolver_cell import _resolve_import_target
from .schema_cell import (
    bump_revision,
    current_revision,
    delete_file_rows,
    insert_parsed_file,
    load_resolution_index,
)


def resolve_single_edge(
    from_qual: str,
    to_name: str,
    kind: str,
    file_set: set[str],
    symbols_by_file: dict[str, dict[str, str]],
    unique_symbols: dict[str, str | None],
    import_aliases: dict[str, tuple[str, str]],
    local_aliases: dict[str, tuple[str, str]] | None = None,
) -> str | None:
    """Resolve a single raw import or call edge to a target file or qualified symbol."""
    from_rel = from_qual.split("::", 1)[0]
    from_sym = from_qual.split("::", 1)[1] if "::" in from_qual else ""

    if kind == "import":
        return _resolve_import_target(from_rel, to_name, file_set, symbols_by_file)

    # kind == "call"
    parts = to_name.split(".")
    first = parts[0]

    def _resolve_alias_entry(alias_entry: tuple[str, str]) -> str | None:
        raw_target, _alias_kind = alias_entry
        if len(parts) == 1:
            return _resolve_import_target(
                from_rel, raw_target, file_set, symbols_by_file
            )
        # e.g. import pkg.mod as m; m.foo() -> target pkg.mod.foo
        combined = f"{raw_target}.{'.'.join(parts[1:])}"
        resolved = _resolve_import_target(
            from_rel, combined, file_set, symbols_by_file
        )
        if resolved is not None:
            return resolved
        # Fallback: resolve module itself if attr not indexed
        mod_resolved = _resolve_import_target(
            from_rel, raw_target, file_set, symbols_by_file
        )
        if mod_resolved is not None and "::" not in mod_resolved:
            sym_qual = symbols_by_file.get(mod_resolved, {}).get(parts[1])
            if sym_qual is not None:
                return sym_qual
            return mod_resolved
        return None

    # 1. self.method / cls.method inside a class method
    if first in ("self", "cls") and len(parts) == 2 and "." in from_sym:
        cls_name = from_sym.split(".", 1)[0]
        candidate = symbols_by_file.get(from_rel, {}).get(f"{cls_name}.{parts[1]}")
        if candidate is not None:
            return candidate

    # 1b. Local import alias explicitly shadowing a same-file symbol
    if local_aliases and first in local_aliases:
        local_resolved = _resolve_alias_entry(local_aliases[first])
        if local_resolved is not None:
            return local_resolved

    # 2. Same-file symbol (exact dotted Class.method or top-level name)
    file_syms = symbols_by_file.get(from_rel, {})
    if to_name in file_syms:
        return file_syms[to_name]

    # 3. Imported alias or module
    alias_entry = import_aliases.get(first)
    if alias_entry is not None:
        resolved = _resolve_alias_entry(alias_entry)
        if resolved is not None:
            return resolved

    # 4. Unique repo-wide symbol name (bare call only)
    if len(parts) == 1:
        unique_qual = unique_symbols.get(first)
        if unique_qual is not None:
            return unique_qual

    return None


def resolve_edges(
    graph: Any,
    alias_cache: dict[str, dict[str, dict[str, tuple[str, str]]]],
    rowids_to_resolve: list[int] | None = None,
) -> None:
    """Resolve raw edges (all edges or a specified subset of rowids) in SQLite."""
    file_set, symbols_by_file, unique_symbols = load_resolution_index(graph._conn)
    cur = graph._conn.cursor()

    if rowids_to_resolve is None:
        rows = cur.execute(
            "SELECT rowid, from_qual, to_name, kind FROM edges"
        ).fetchall()
    elif not rowids_to_resolve:
        return
    else:
        unique_ids = sorted(set(rowids_to_resolve))
        rows = []
        # Chunk to stay well under SQLite SQLITE_MAX_VARIABLE_NUMBER (999)
        for idx in range(0, len(unique_ids), 500):
            chunk = unique_ids[idx : idx + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows.extend(
                cur.execute(
                    f"SELECT rowid, from_qual, to_name, kind FROM edges WHERE rowid IN ({placeholders})",
                    chunk,
                ).fetchall()
            )

    updates: list[tuple[str | None, int, int]] = []
    for rowid, from_qual, to_name, kind in rows:
        from_rel = from_qual.split("::", 1)[0]
        if kind == "call" and from_rel not in alias_cache:
            alias_cache[from_rel] = _read_import_aliases_from_disk(
                graph.repo_root / from_rel, from_rel
            )
        scoped = alias_cache.get(from_rel, {})
        module_qual = f"{from_rel}::<module>"
        module_aliases = scoped.get(module_qual, {})
        local_aliases = scoped.get(from_qual, {}) if from_qual != module_qual else {}
        aliases = {**module_aliases, **local_aliases} if local_aliases else module_aliases
        to_qual = resolve_single_edge(
            from_qual,
            to_name,
            kind,
            file_set,
            symbols_by_file,
            unique_symbols,
            aliases,
            local_aliases=local_aliases,
        )
        resolved = 1 if to_qual is not None else 0
        updates.append((to_qual, resolved, rowid))

    if updates:
        cur.executemany(
            "UPDATE edges SET to_qual = ?, resolved = ? WHERE rowid = ?",
            updates,
        )


def build_graph(graph: Any, repo_root: Path | str | None = None) -> int:
    """Clean rebuild of all Python files under ``repo_root``."""
    root = Path(repo_root).resolve() if repo_root is not None else graph.repo_root
    graph.repo_root = root

    if not graph._is_memory and db_total_size_bytes(graph.db_path) > graph.max_db_bytes:
        graph._reset_oversized_db()

    cur = graph._conn.cursor()
    rev = bump_revision(graph._conn)
    cur.execute("DELETE FROM graph_meta WHERE key = 'build_complete'")
    cur.execute("DELETE FROM symbols_fts")
    cur.execute("DELETE FROM edges")
    cur.execute("DELETE FROM symbol_signatures")
    cur.execute("DELETE FROM symbols")
    cur.execute("DELETE FROM files")

    alias_cache: dict[str, dict[str, dict[str, tuple[str, str]]]] = {}
    graph.last_parse_errors = {}
    parsed_count = 0
    seen_durabilities: set[str] = set()
    for rel_path in _walk_python_files(root):
        parsed, parse_err = _parse_python_file_with_error(root / rel_path, rel_path)
        if parse_err is not None:
            graph.last_parse_errors[rel_path] = parse_err
            continue
        if parsed is None:
            continue
        dur = classify_durability(rel_path)
        seen_durabilities.add(dur)
        insert_parsed_file(graph._conn, parsed, revision=rev, durability=dur)
        alias_cache[rel_path] = parsed.import_aliases
        parsed_count += 1
        if (
            not graph._is_memory
            and parsed_count % 25 == 0
            and graph._estimated_db_bytes() > graph.max_db_bytes
        ):
            graph._reset_oversized_db()
            graph.last_stats = {
                "backdated_count": 0,
                "semantic_changed_count": 0,
                "durability_skipped_high": 0,
                "skipped_unchanged": 0,
                "size_cap_exceeded": 1,
            }
            return 0

    if not graph._is_memory and graph._estimated_db_bytes() > graph.max_db_bytes:
        graph._reset_oversized_db()
        graph.last_stats = {
            "backdated_count": 0,
            "semantic_changed_count": 0,
            "durability_skipped_high": 0,
            "skipped_unchanged": 0,
            "size_cap_exceeded": 1,
        }
        return 0

    resolve_edges(graph, alias_cache, rowids_to_resolve=None)
    if not graph._is_memory and graph._estimated_db_bytes() > graph.max_db_bytes:
        graph._reset_oversized_db()
        graph.last_stats = {
            "backdated_count": 0,
            "semantic_changed_count": 0,
            "durability_skipped_high": 0,
            "skipped_unchanged": 0,
            "size_cap_exceeded": 1,
        }
        return 0
    for dur in seen_durabilities:
        cur.execute(
            "INSERT OR REPLACE INTO graph_meta (key, value) VALUES (?, ?)",
            (f"rev_{dur}", str(rev)),
        )
    cur.execute(
        "INSERT OR REPLACE INTO graph_meta (key, value) VALUES ('build_complete', '1')"
    )
    graph._conn.commit()
    graph.last_stats = {
        "backdated_count": 0,
        "semantic_changed_count": parsed_count,
        "durability_skipped_high": 0,
        "skipped_unchanged": 0,
    }
    return parsed_count


def update_incremental_graph(
    graph: Any,
    changed_paths: Iterable[str | Path],
    repo_root: Path | str | None = None,
) -> int:
    """Incrementally update modified, new, or deleted files and re-resolve touched edges."""
    root = Path(repo_root).resolve() if repo_root is not None else graph.repo_root
    graph.repo_root = root

    if not graph._is_memory and graph._estimated_db_bytes() > graph.max_db_bytes:
        graph._reset_oversized_db()
        graph.last_stats = {
            "backdated_count": 0,
            "semantic_changed_count": 0,
            "durability_skipped_high": 0,
            "skipped_unchanged": 0,
            "size_cap_exceeded": 1,
        }
        return 0

    gitignore = _load_gitignore(root)
    normalized: list[str] = []
    seen_norm: set[str] = set()
    for raw_path in changed_paths:
        rel = _to_posix_rel(raw_path, root, gitignore=gitignore)
        if rel is None or not rel.endswith(".py") or rel in seen_norm:
            continue
        seen_norm.add(rel)
        normalized.append(rel)

    graph.last_stats = {
        "backdated_count": 0,
        "semantic_changed_count": 0,
        "durability_skipped_high": 0,
        "skipped_unchanged": 0,
    }
    if not normalized:
        return 0

    all_low_durability = all(
        classify_durability(rel) == DURABILITY_LOW for rel in normalized
    )

    cur = graph._conn.cursor()
    existing_meta: dict[str, tuple[int, str, str, str, int, int]] = {}
    for idx in range(0, len(normalized), 500):
        chunk = normalized[idx : idx + 500]
        placeholders = ",".join("?" for _ in chunk)
        for row in cur.execute(
            f"SELECT rel_path, mtime_ns, content_sha256, ast_sha256, "
            f"durability, changed_at, verified_at FROM files WHERE rel_path IN ({placeholders})",
            chunk,
        ).fetchall():
            existing_meta[row[0]] = (row[1], row[2], row[3], row[4], row[5], row[6])

    alias_cache: dict[str, dict[str, dict[str, tuple[str, str]]]] = {}
    touched_files: set[str] = set()
    delta_sym_names: set[str] = set()
    added_or_deleted_stems: set[str] = set()
    parsed_count = 0
    backdated_count = 0
    semantic_changed_count = 0
    durability_skipped_high = 0
    skipped_unchanged = 0
    next_rev: int | None = None
    changed_durabilities: set[str] = set()

    def _ensure_rev() -> int:
        nonlocal next_rev
        if next_rev is None:
            next_rev = bump_revision(graph._conn)
        return next_rev

    for rel in normalized:
        dur = classify_durability(rel)
        if all_low_durability and dur == DURABILITY_HIGH:
            durability_skipped_high += 1
            continue

        full = root / rel
        if not full.is_file():
            graph.last_parse_errors.pop(rel, None)
            if rel in existing_meta:
                _ensure_rev()
                changed_durabilities.add(dur)
                for (name,) in cur.execute(
                    "SELECT name FROM symbols WHERE rel_path = ?", (rel,)
                ).fetchall():
                    delta_sym_names.add(name)
                delete_file_rows(graph._conn, rel)
                touched_files.add(rel)
                p = Path(rel)
                added_or_deleted_stems.add(p.stem)
                if p.name == "__init__.py" and p.parent.name:
                    added_or_deleted_stems.add(p.parent.name)
            continue

        try:
            stat = full.stat()
            raw_bytes = full.read_bytes()
        except OSError as exc:
            graph.last_parse_errors[rel] = f"{type(exc).__name__}: {exc}"
            continue

        content_sha = hashlib.sha256(raw_bytes).hexdigest()
        prev = existing_meta.get(rel)
        if prev is not None and (prev[0], prev[1]) == (stat.st_mtime_ns, content_sha):
            graph.last_parse_errors.pop(rel, None)
            skipped_unchanged += 1
            continue

        parsed, parse_err = _parse_python_file_with_error(
            full, rel, raw_bytes=raw_bytes, mtime_ns=stat.st_mtime_ns
        )
        if parse_err is not None:
            graph.last_parse_errors[rel] = parse_err
        else:
            graph.last_parse_errors.pop(rel, None)
        if parsed is not None and prev is not None and parsed.ast_sha256 == prev[2]:
            # Salsa early-cutoff backdating: whitespace/comment-only edit keeps changed_at unchanged.
            verified_rev = current_revision(graph._conn) + 1
            if next_rev is not None:
                verified_rev = next_rev
            cur.execute(
                "UPDATE files SET mtime_ns = ?, content_sha256 = ?, durability = ?, verified_at = ? "
                "WHERE rel_path = ?",
                (stat.st_mtime_ns, content_sha, dur, verified_rev, rel),
            )
            backdated_count += 1
            continue

        rev = _ensure_rev()
        changed_durabilities.add(dur)

        # Collect old (name, qual_id) pairs before deleting
        old_syms = set(
            cur.execute(
                "SELECT name, qual_id FROM symbols WHERE rel_path = ?", (rel,)
            ).fetchall()
        )
        if prev is None:
            p = Path(rel)
            added_or_deleted_stems.add(p.stem)
            if p.name == "__init__.py" and p.parent.name:
                added_or_deleted_stems.add(p.parent.name)

        delete_file_rows(graph._conn, rel)
        new_syms: set[tuple[str, str]] = set()
        if parsed is not None:
            insert_parsed_file(graph._conn, parsed, revision=rev, durability=dur)
            alias_cache[rel] = parsed.import_aliases
            new_syms = {(sym.name, sym.qual_id) for sym in parsed.symbols}
            parsed_count += 1
            semantic_changed_count += 1
        elif prev is not None:
            p = Path(rel)
            added_or_deleted_stems.add(p.stem)
            if p.name == "__init__.py" and p.parent.name:
                added_or_deleted_stems.add(p.parent.name)

        for name, _qid in old_syms ^ new_syms:
            delta_sym_names.add(name)
        touched_files.add(rel)

    graph.last_stats = {
        "backdated_count": backdated_count,
        "semantic_changed_count": semantic_changed_count,
        "durability_skipped_high": durability_skipped_high,
        "skipped_unchanged": skipped_unchanged,
    }

    if not touched_files:
        if backdated_count > 0:
            graph._conn.commit()
        return 0

    # Collect rowids of all edges that could be affected by touched_files
    rowids_to_resolve: set[int] = set()
    affected_importers: set[str] = set()

    for tf in touched_files:
        prefix_lo = f"{tf}::"
        prefix_hi = f"{tf}:;"
        # Outgoing edges from touched file (newly inserted, need resolution)
        for (rowid,) in cur.execute(
            "SELECT rowid FROM edges WHERE from_qual >= ? AND from_qual < ?",
            (prefix_lo, prefix_hi),
        ).fetchall():
            rowids_to_resolve.add(rowid)
        # Incoming resolved edges pointing to touched file (UNION ALL forces covering-index seeks)
        for rowid, from_qual, kind in cur.execute(
            "SELECT rowid, from_qual, kind FROM edges "
            "WHERE resolved = 1 AND to_qual = ? "
            "UNION ALL "
            "SELECT rowid, from_qual, kind FROM edges "
            "WHERE resolved = 1 AND to_qual >= ? AND to_qual < ?",
            (tf, prefix_lo, prefix_hi),
        ).fetchall():
            rowids_to_resolve.add(rowid)
            if kind == "import":
                affected_importers.add(from_qual.split("::", 1)[0])

    # Only scan other edges if symbols were added/removed/re-qualified or modules were added/deleted
    target_tokens = delta_sym_names | added_or_deleted_stems
    if target_tokens:
        for rowid, from_qual, to_name, kind in cur.execute(
            "SELECT rowid, from_qual, to_name, kind FROM edges"
        ).fetchall():
            if rowid in rowids_to_resolve:
                continue
            tokens = to_name.lstrip(".").split(".")
            if any(tok in target_tokens for tok in tokens):
                rowids_to_resolve.add(rowid)
                if kind == "import":
                    affected_importers.add(from_qual.split("::", 1)[0])

    # If a file's import edge changed target, re-resolve its outgoing call edges too
    for imp_rel in affected_importers:
        if imp_rel in touched_files:
            continue
        for (rowid,) in cur.execute(
            "SELECT rowid FROM edges "
            "WHERE from_qual >= ? AND from_qual < ? AND kind = 'call'",
            (f"{imp_rel}::", f"{imp_rel}:;"),
        ).fetchall():
            rowids_to_resolve.add(rowid)

    resolve_edges(graph, alias_cache, rowids_to_resolve=list(rowids_to_resolve))
    if next_rev is not None:
        for dur in changed_durabilities:
            cur.execute(
                "INSERT OR REPLACE INTO graph_meta (key, value) VALUES (?, ?)",
                (f"rev_{dur}", str(next_rev)),
            )
    graph._conn.commit()
    return parsed_count


def refresh_by_durability_graph(
    graph: Any,
    changed_paths: Iterable[str | Path],
    repo_root: Path | str | None = None,
) -> dict[str, int]:
    """Run incremental update and return Salsa durability/backdating metrics."""
    paths = list(changed_paths)
    root = Path(repo_root).resolve() if repo_root is not None else graph.repo_root
    all_low = True
    for raw_path in paths:
        rel = _to_posix_rel(raw_path, root)
        if rel is not None and classify_durability(rel) != DURABILITY_LOW:
            all_low = False
            break
    parsed_count = update_incremental_graph(graph, paths, repo_root=root)
    return {
        "parsed_count": parsed_count,
        "backdated_count": graph.last_stats.get("backdated_count", 0),
        "semantic_changed_count": graph.last_stats.get("semantic_changed_count", 0),
        "durability_skipped_high": graph.last_stats.get("durability_skipped_high", 0),
        "revision": current_revision(graph._conn),
        "high_durability_scanned": 0 if all_low else 1,
    }
