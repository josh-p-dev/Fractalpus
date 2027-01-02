"""Layer 4: SQLite WAL/FTS5 schema init, migrations, row CRUD, and revision metadata."""

from __future__ import annotations

import sqlite3

from .constants_cell import _ParsedFile, _strip_leading_dot_slash, classify_durability


def migrate_schema(conn: sqlite3.Connection) -> None:
    """Idempotently migrate legacy DBs to include Salsa columns and indexes."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(files)").fetchall()}
    changed = False
    if "durability" not in cols:
        conn.execute(
            "ALTER TABLE files ADD COLUMN durability TEXT NOT NULL DEFAULT 'MEDIUM'"
        )
        changed = True
    if "changed_at" not in cols:
        conn.execute(
            "ALTER TABLE files ADD COLUMN changed_at INTEGER NOT NULL DEFAULT 1"
        )
        changed = True
    if "verified_at" not in cols:
        conn.execute(
            "ALTER TABLE files ADD COLUMN verified_at INTEGER NOT NULL DEFAULT 1"
        )
        changed = True
    conn.execute("CREATE INDEX IF NOT EXISTS idx_edges_to_name ON edges(to_name)")
    if changed:
        conn.commit()


def init_schema(conn: sqlite3.Connection) -> None:
    """Ensure SQLite tables, FTS5 virtual table, and indexes exist."""
    existing_objs = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'index')"
        ).fetchall()
    }
    required_tables = {
        "files",
        "symbols",
        "symbol_signatures",
        "graph_meta",
        "edges",
        "symbols_fts",
    }
    required_indexes = {
        "idx_edges_resolved_to_qual",
        "idx_edges_from_qual",
        "idx_edges_to_name",
        "idx_symbols_rel_path",
        "idx_symbols_name",
    }
    if required_tables.issubset(existing_objs) and required_indexes.issubset(
        existing_objs
    ):
        migrate_schema(conn)
        return

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS files (
            rel_path TEXT PRIMARY KEY,
            mtime_ns INTEGER NOT NULL,
            content_sha256 TEXT NOT NULL,
            ast_sha256 TEXT NOT NULL,
            durability TEXT NOT NULL DEFAULT 'MEDIUM',
            changed_at INTEGER NOT NULL DEFAULT 1,
            verified_at INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS symbols (
            qual_id TEXT PRIMARY KEY,
            rel_path TEXT NOT NULL,
            name TEXT NOT NULL,
            kind TEXT NOT NULL,
            line INTEGER NOT NULL,
            end_line INTEGER NOT NULL,
            ast_hash TEXT NOT NULL,
            signature TEXT NOT NULL,
            semantic_role TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS symbol_signatures (
            qual_id TEXT PRIMARY KEY,
            full_sig TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS graph_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS edges (
            from_qual TEXT NOT NULL,
            to_name TEXT NOT NULL,
            to_qual TEXT,
            kind TEXT NOT NULL,
            line INTEGER NOT NULL,
            resolved INTEGER NOT NULL
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS symbols_fts USING fts5(
            name,
            rel_path,
            signature,
            kind,
            tokenize="unicode61 tokenchars '_'"
        );
        CREATE INDEX IF NOT EXISTS idx_edges_resolved_to_qual
            ON edges(resolved, to_qual, from_qual, kind);
        CREATE INDEX IF NOT EXISTS idx_edges_from_qual
            ON edges(from_qual, resolved, kind, to_qual);
        CREATE INDEX IF NOT EXISTS idx_edges_to_name
            ON edges(to_name);
        CREATE INDEX IF NOT EXISTS idx_symbols_rel_path
            ON symbols(rel_path);
        CREATE INDEX IF NOT EXISTS idx_symbols_name
            ON symbols(name);
        """
    )
    migrate_schema(conn)
    conn.commit()


def current_revision(conn: sqlite3.Connection) -> int:
    """Return the current Salsa revision integer from graph_meta (default 0)."""
    row = conn.execute(
        "SELECT value FROM graph_meta WHERE key = 'revision'"
    ).fetchone()
    if row is None:
        return 0
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return 0


def bump_revision(conn: sqlite3.Connection) -> int:
    """Increment and persist the Salsa revision integer in graph_meta."""
    next_rev = current_revision(conn) + 1
    conn.execute(
        "INSERT OR REPLACE INTO graph_meta (key, value) VALUES ('revision', ?)",
        (str(next_rev),),
    )
    return next_rev


def get_file_meta(conn: sqlite3.Connection, rel_path: str) -> dict[str, object] | None:
    """Return stored file metadata and Salsa revision/durability fields."""
    norm = _strip_leading_dot_slash(rel_path)
    row = conn.execute(
        "SELECT mtime_ns, content_sha256, ast_sha256, durability, changed_at, verified_at "
        "FROM files WHERE rel_path = ?",
        (norm,),
    ).fetchone()
    if row is None:
        return None
    return {
        "mtime_ns": row[0],
        "content_sha256": row[1],
        "ast_sha256": row[2],
        "durability": row[3],
        "changed_at": row[4],
        "verified_at": row[5],
    }


def delete_file_rows(conn: sqlite3.Connection, rel_path: str) -> None:
    """Delete all rows associated with ``rel_path`` from SQLite and FTS5."""
    cur = conn.cursor()
    rowids = [
        row[0]
        for row in cur.execute(
            "SELECT rowid FROM symbols WHERE rel_path = ?", (rel_path,)
        ).fetchall()
    ]
    if rowids:
        placeholders = ",".join("?" for _ in rowids)
        cur.execute(
            f"DELETE FROM symbols_fts WHERE rowid IN ({placeholders})", rowids
        )
    cur.execute(
        "DELETE FROM symbol_signatures WHERE qual_id IN (SELECT qual_id FROM symbols WHERE rel_path = ?)",
        (rel_path,),
    )
    cur.execute("DELETE FROM symbols WHERE rel_path = ?", (rel_path,))
    cur.execute("DELETE FROM files WHERE rel_path = ?", (rel_path,))
    cur.execute(
        "DELETE FROM edges WHERE from_qual >= ? AND from_qual < ?",
        (f"{rel_path}::", f"{rel_path}:;"),
    )


def insert_parsed_file(
    conn: sqlite3.Connection,
    parsed: _ParsedFile,
    *,
    revision: int = 1,
    durability: str | None = None,
) -> None:
    """Insert a parsed file, its symbols, signatures, FTS entries, and raw edges."""
    cur = conn.cursor()
    dur = durability if durability is not None else classify_durability(parsed.rel_path)
    cur.execute(
        "INSERT INTO files "
        "(rel_path, mtime_ns, content_sha256, ast_sha256, durability, changed_at, verified_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            parsed.rel_path,
            parsed.mtime_ns,
            parsed.content_sha256,
            parsed.ast_sha256,
            dur,
            revision,
            revision,
        ),
    )
    for sym in parsed.symbols:
        cur.execute(
            """
            INSERT INTO symbols
                (qual_id, rel_path, name, kind, line, end_line, ast_hash, signature, semantic_role)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sym.qual_id,
                sym.rel_path,
                sym.name,
                sym.kind,
                sym.line,
                sym.end_line,
                sym.ast_hash,
                sym.signature,
                sym.semantic_role,
            ),
        )
        rowid = cur.lastrowid
        cur.execute(
            "INSERT OR REPLACE INTO symbol_signatures (qual_id, full_sig) VALUES (?, ?)",
            (sym.qual_id, sym.full_signature or sym.signature),
        )
        cur.execute(
            "INSERT INTO symbols_fts (rowid, name, rel_path, signature, kind) VALUES (?, ?, ?, ?, ?)",
            (rowid, sym.name, sym.rel_path, sym.signature, sym.kind),
        )
    for edge in parsed.edges:
        cur.execute(
            "INSERT INTO edges (from_qual, to_name, to_qual, kind, line, resolved) VALUES (?, ?, NULL, ?, ?, 0)",
            (edge.from_qual, edge.to_name, edge.kind, edge.line),
        )


def load_resolution_index(
    conn: sqlite3.Connection,
) -> tuple[set[str], dict[str, dict[str, str]], dict[str, str | None]]:
    """Build file_set, symbols_by_file, and unique_symbol lookup from SQLite."""
    cur = conn.cursor()
    file_set = {row[0] for row in cur.execute("SELECT rel_path FROM files").fetchall()}
    symbols_by_file: dict[str, dict[str, str]] = {}
    name_counts: dict[str, list[str]] = {}
    for qual_id, rel_path, name in cur.execute(
        "SELECT qual_id, rel_path, name FROM symbols"
    ).fetchall():
        file_syms = symbols_by_file.setdefault(rel_path, {})
        # Prefer top-level symbols over class methods for bare name lookup
        sym_part = qual_id.split("::", 1)[1]
        if "." not in sym_part or name not in file_syms:
            file_syms[name] = qual_id
        if "." in sym_part:
            file_syms[sym_part] = qual_id
        name_counts.setdefault(name, []).append(qual_id)
    unique_symbols: dict[str, str | None] = {
        name: (quals[0] if len(quals) == 1 else None)
        for name, quals in name_counts.items()
    }
    return file_set, symbols_by_file, unique_symbols


def is_build_complete(conn: sqlite3.Connection) -> bool:
    """Return True iff the last full build committed cleanly."""
    try:
        row = conn.execute(
            "SELECT value FROM graph_meta WHERE key = 'build_complete'"
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    return row is not None and str(row[0]) == "1"
