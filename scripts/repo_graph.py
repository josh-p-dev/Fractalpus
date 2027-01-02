"""Pure-stdlib SQLite FTS5 repository code graph with incremental updates and BM25F search.

Stores index data under ``<repo_root>/.ops/cache/code_graph.db`` by default.
Thin compatibility facade over ``scripts/repo_graph_cells/``.
"""

from __future__ import annotations

import os  # noqa: F401
import sqlite3
import sys
from collections.abc import Iterable
from contextlib import suppress
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path = [_REPO_ROOT, *sys.path]

from scripts.repo_graph_cells.ast_scanner_cell import (  # noqa: F401
    _assign_full_signature,
    _assign_signature,
    _callee_dotted_name,
    _class_full_signature,
    _class_signature,
    _collect_calls_in_body,
    _collect_import_aliases_in_body,
    _collect_imports_in_body,
    _collect_scope_data_in_body,
    _collect_scoped_import_aliases,
    _extract_div_chain,
    _extract_py_path_from_expr,
    _extract_str_segment,
    _func_full_signature,
    _func_signature,
    _get_call_arg,
    _iter_target_names,
    _parse_file_parent_depth,
    _parse_python_file,
    _parse_python_file_with_error,
    _read_import_aliases_from_disk,
    _record_dynamic_loader_call,
    _resolve_relative_from_depth,
    _safe_unparse,
    _truncate,
)
from scripts.repo_graph_cells.builder_cell import (
    build_graph,
    refresh_by_durability_graph,
    resolve_edges,
    resolve_single_edge,
    update_incremental_graph,
)
from scripts.repo_graph_cells.cli_cell import (  # noqa: F401
    _build_arg_parser,
    _summarize_output,
    run_cli,
)
from scripts.repo_graph_cells.constants_cell import (  # noqa: F401
    _BYTES_PER_MB,
    _CONFIG_KEYWORDS,
    _CONST_RE,
    _DOTTED_NAME_RE,
    _HIGH_DURABILITY_FILES,
    _HIGH_DURABILITY_PREFIXES,
    _LIMIT_KEYWORDS,
    _MAX_SIGNATURE_LEN,
    _MEDIUM_DURABILITY_PREFIXES,
    _MODEL_KEYWORDS,
    _THRESHOLD_KEYWORDS,
    _TOKEN_RE,
    CODE_GRAPH_MAX_MB_ENV,
    DEFAULT_CODE_GRAPH_MAX_MB,
    DURABILITY_HIGH,
    DURABILITY_LOW,
    DURABILITY_MEDIUM,
    IGNORED_DIRS,
    SearchHit,
    _GitignoreRule,
    _is_test_file,
    _ParsedFile,
    _ParsedSymbol,
    _RawEdge,
    _remove_db_and_sidecars,
    _strip_leading_dot_slash,
    classify_durability,
    classify_semantic_role,
    compute_ast_sha256,
    db_total_size_bytes,
    emit_summary,
    get_code_graph_max_bytes,
)
from scripts.repo_graph_cells.gitignore_cell import (  # noqa: F401
    _gitignore_glob_to_regex,
    _GitignoreMatcher,
    _load_gitignore,
    _strip_unescaped_trailing_ws,
    _to_posix_rel,
    _walk_python_files,
)
from scripts.repo_graph_cells.query_impact_cell import (
    callees_impl,
    callers_impl,
    fast_impact_tests_impl,
    impact_impl,
    impact_tests_impl,
    resolve_symbol_arg_impl,
    search_bm25f_impl,
)
from scripts.repo_graph_cells.resolver_cell import (  # noqa: F401
    _resolve_import_target,
    _resolve_module_parts,
    _test_tree_references_targets,
)
from scripts.repo_graph_cells.schema_cell import (
    bump_revision,
    current_revision,
    delete_file_rows,
    get_file_meta,
    init_schema,
    insert_parsed_file,
    is_build_complete,
    load_resolution_index,
    migrate_schema,
)


class RepoGraph:
    """SQLite WAL + FTS5 BM25F code graph for Python repositories."""

    def __init__(
        self,
        db_path: Path | str,
        repo_root: Path | str | None = None,
        *,
        max_db_mb: float | None = None,
    ) -> None:
        self._is_memory = str(db_path) == ":memory:"
        self.max_db_bytes = get_code_graph_max_bytes(max_db_mb)
        self.was_reset_for_size_cap = False
        if self._is_memory:
            self.db_path = Path(":memory:")
            self.repo_root = (
                Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
            )
            self._conn = sqlite3.connect(":memory:")
        else:
            self.db_path = Path(db_path).resolve()
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            if repo_root is None:
                if (
                    self.db_path.parent.name == "cache"
                    and self.db_path.parent.parent.name == ".ops"
                ):
                    self.repo_root = self.db_path.parent.parent.parent.resolve()
                else:
                    self.repo_root = self.db_path.parent.resolve()
            else:
                self.repo_root = Path(repo_root).resolve()
            if (
                self.db_path.exists()
                or any(Path(f"{self.db_path}{s}").exists() for s in ("-wal", "-shm"))
            ) and db_total_size_bytes(self.db_path) > self.max_db_bytes:
                _remove_db_and_sidecars(self.db_path)
                remaining = db_total_size_bytes(self.db_path)
                if remaining > self.max_db_bytes:
                    raise OSError(
                        f"code_graph DB exceeds size cap ({remaining} > {self.max_db_bytes} bytes) "
                        "and could not be reset"
                    )
                self.was_reset_for_size_cap = True
            self._conn = sqlite3.connect(str(self.db_path))

        self.last_parse_errors: dict[str, str] = {}
        self.last_stats: dict[str, int] = {
            "backdated_count": 0,
            "semantic_changed_count": 0,
            "durability_skipped_high": 0,
            "skipped_unchanged": 0,
        }
        try:
            self._conn.execute("PRAGMA busy_timeout = 5000;")
            if not self._is_memory:
                row = self._conn.execute("PRAGMA journal_mode;").fetchone()
                if not row or str(row[0]).lower() != "wal":
                    self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._init_schema()
        except Exception:
            self.close()
            raise

    def _estimated_db_bytes(self) -> int:
        """Return max of on-disk DB+sidecar bytes and SQLite page_count*page_size."""
        on_disk = 0 if self._is_memory else db_total_size_bytes(self.db_path)
        if self._conn is None:
            return on_disk
        try:
            pc_row = self._conn.execute("PRAGMA page_count;").fetchone()
            ps_row = self._conn.execute("PRAGMA page_size;").fetchone()
            logical = int(pc_row[0]) * int(ps_row[0]) if pc_row and ps_row else 0
        except sqlite3.Error:
            logical = 0
        return max(on_disk, logical)

    def _reset_oversized_db(self) -> None:
        """Close, remove oversized DB + sidecars, and recreate an empty bounded DB."""
        if self._is_memory:
            return
        try:
            if self._conn is not None:
                self._conn.rollback()
        except sqlite3.Error:
            pass
        self.close()
        _remove_db_and_sidecars(self.db_path)
        remaining = db_total_size_bytes(self.db_path)
        if remaining > self.max_db_bytes:
            raise OSError(
                f"code_graph DB exceeds size cap ({remaining} > {self.max_db_bytes} bytes) "
                "and could not be reset"
            )
        self.was_reset_for_size_cap = True
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.execute("PRAGMA busy_timeout = 5000;")
        row = self._conn.execute("PRAGMA journal_mode;").fetchone()
        if not row or str(row[0]).lower() != "wal":
            self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._init_schema()
        try:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        except sqlite3.Error:
            pass

    @classmethod
    def for_repo(cls, repo_root: Path | str, *, max_db_mb: float | None = None) -> RepoGraph:
        """Open or create ``<repo_root>/.ops/cache/code_graph.db``."""
        root = Path(repo_root).resolve()
        db_path = root / ".ops" / "cache" / "code_graph.db"
        return cls(db_path=db_path, repo_root=root, max_db_mb=max_db_mb)

    @classmethod
    def open_for_impact(cls, repo_root: Path | str, *, persist: bool = True) -> RepoGraph:
        """Open a graph for impact analysis, avoiding cache pollution when uncached."""
        root = Path(repo_root).resolve()
        if persist and (root / ".ops" / "cache").is_dir():
            graph: RepoGraph | None = None
            try:
                graph = cls.for_repo(root)
                if not graph.is_build_complete():
                    graph.build(root)
                else:
                    disk_files = _walk_python_files(root)
                    disk_set = set(disk_files)
                    db_files = {
                        str(row[0]): int(row[1])
                        for row in graph._conn.execute(
                            "SELECT rel_path, mtime_ns FROM files"
                        ).fetchall()
                    }
                    stale_paths: list[str] = []
                    for rel in disk_files:
                        if rel not in db_files:
                            stale_paths.append(rel)
                        else:
                            try:
                                mtime_ns = (root / rel).stat().st_mtime_ns
                            except OSError:
                                stale_paths.append(rel)
                                continue
                            if mtime_ns != db_files[rel]:
                                stale_paths.append(rel)
                    stale_paths.extend(rel for rel in db_files if rel not in disk_set)
                    if stale_paths:
                        if len(stale_paths) > 200 or len(stale_paths) > max(
                            20, len(db_files) // 4
                        ):
                            graph.build(root)
                        else:
                            graph.update_incremental(stale_paths, repo_root=root)
                return graph
            except (sqlite3.Error, OSError):
                if graph is not None:
                    with suppress(sqlite3.Error, OSError):
                        graph.close()
                fallback = cls(":memory:", repo_root=root)
                fallback.build(root)
                return fallback

        graph = cls(":memory:", repo_root=root)
        graph.build(root)
        return graph

    @classmethod
    def fast_impact_tests(
        cls,
        repo_root: Path | str,
        changed_paths: Iterable[str | Path],
        *,
        max_depth: int = 1,
    ) -> dict[str, Any]:
        return fast_impact_tests_impl(cls, repo_root, changed_paths, max_depth=max_depth)

    def _init_schema(self) -> None:
        init_schema(self._conn)

    def _migrate_schema(self) -> None:
        migrate_schema(self._conn)

    def _current_revision(self) -> int:
        return current_revision(self._conn)

    def _bump_revision(self) -> int:
        return bump_revision(self._conn)

    def get_file_meta(self, rel_path: str) -> dict[str, object] | None:
        return get_file_meta(self._conn, rel_path)

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None  # type: ignore[assignment]

    def __enter__(self) -> RepoGraph:  # noqa: PYI034
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def _delete_file_rows(self, rel_path: str) -> None:
        delete_file_rows(self._conn, rel_path)

    def _insert_parsed_file(
        self, parsed: _ParsedFile, *, revision: int = 1, durability: str | None = None
    ) -> None:
        insert_parsed_file(self._conn, parsed, revision=revision, durability=durability)

    def _load_resolution_index(
        self,
    ) -> tuple[set[str], dict[str, dict[str, str]], dict[str, str | None]]:
        return load_resolution_index(self._conn)

    def _resolve_single_edge(
        self,
        from_qual: str,
        to_name: str,
        kind: str,
        file_set: set[str],
        symbols_by_file: dict[str, dict[str, str]],
        unique_symbols: dict[str, str | None],
        import_aliases: dict[str, tuple[str, str]],
        local_aliases: dict[str, tuple[str, str]] | None = None,
    ) -> str | None:
        return resolve_single_edge(
            from_qual, to_name, kind, file_set, symbols_by_file,
            unique_symbols, import_aliases, local_aliases=local_aliases,
        )

    def _resolve_edges(
        self,
        alias_cache: dict[str, dict[str, dict[str, tuple[str, str]]]],
        rowids_to_resolve: list[int] | None = None,
    ) -> None:
        resolve_edges(self, alias_cache, rowids_to_resolve=rowids_to_resolve)

    def build(self, repo_root: Path | str | None = None) -> int:
        return build_graph(self, repo_root=repo_root)

    def is_build_complete(self) -> bool:
        return is_build_complete(self._conn)

    def update_incremental(
        self, changed_paths: Iterable[str | Path], repo_root: Path | str | None = None
    ) -> int:
        return update_incremental_graph(self, changed_paths, repo_root=repo_root)

    def refresh_by_durability(
        self, changed_paths: Iterable[str | Path], repo_root: Path | str | None = None
    ) -> dict[str, int]:
        return refresh_by_durability_graph(self, changed_paths, repo_root=repo_root)

    def search_bm25f(self, query: str, limit: int = 10) -> list[SearchHit]:
        return search_bm25f_impl(self._conn, query, limit=limit)

    def _resolve_symbol_arg(self, sym: str) -> str:
        return resolve_symbol_arg_impl(self._conn, sym)

    def callers(self, sym: str) -> list[str]:
        return callers_impl(self._conn, sym)

    def callees(self, sym: str) -> list[str]:
        return callees_impl(self._conn, sym)

    def impact(self, rel_paths: Iterable[str | Path], max_depth: int = 3) -> set[str]:
        return impact_impl(self._conn, self.repo_root, rel_paths, max_depth=max_depth)

    def impact_tests(
        self, changed_paths: Iterable[str | Path], *, max_depth: int = 3
    ) -> dict[str, Any]:
        return impact_tests_impl(self, changed_paths, max_depth=max_depth)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for building and querying :class:`RepoGraph`."""
    return run_cli(RepoGraph, argv)


if __name__ == "__main__":
    sys.exit(main())
