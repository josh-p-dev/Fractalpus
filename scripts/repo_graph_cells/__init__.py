"""Cohesive cell modules decomposed from ``scripts/repo_graph.py``.

Architecture (strict acyclic layering, zero circular imports):
  - Layer 0: ``constants_cell`` (constants, dataclasses, durability/role/hash/size helpers)
  - Layer 1: ``gitignore_cell`` (root ``.gitignore`` matcher, POSIX path normalization, tree walk)
  - Layer 2: ``ast_scanner_cell`` (AST symbol/edge/alias extraction and dynamic loader analysis)
  - Layer 3: ``resolver_cell`` (module/symbol import resolution and fast test reference check)
  - Layer 4: ``schema_cell`` (SQLite WAL/FTS5 schema init, migrations, row CRUD, revision meta)
  - Layer 5: ``builder_cell`` (full build, incremental update, Salsa durability refresh, edge resolution)
  - Layer 6: ``query_impact_cell`` (BM25F search, callers/callees, reverse-impact BFS, fast impact tests)
  - Layer 7: ``cli_cell`` (argparse builder, compact summary formatter, CLI runner)
"""

from __future__ import annotations

CELL_MODULES: tuple[str, ...] = (
    "constants_cell",
    "gitignore_cell",
    "ast_scanner_cell",
    "resolver_cell",
    "schema_cell",
    "builder_cell",
    "query_impact_cell",
    "cli_cell",
)

__all__ = ["CELL_MODULES"]
