"""Unit tests for scripts.repo_graph Salsa durability, backdating, and schema migrations."""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.repo_graph import (  # noqa: E402
    DURABILITY_HIGH,
    DURABILITY_LOW,
    DURABILITY_MEDIUM,
    RepoGraph,
    classify_durability,
)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_busy_timeout_and_edges_to_name_index(tmp_path: Path) -> None:
    db_path = tmp_path / "code_graph.db"
    with RepoGraph(db_path, repo_root=tmp_path) as graph:
        timeout = graph._conn.execute("PRAGMA busy_timeout;").fetchone()
        assert timeout is not None and int(timeout[0]) == 5000

        indexes = {
            row[0]
            for row in graph._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert "idx_edges_to_name" in indexes


def test_idempotent_legacy_schema_migration(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE files (
            rel_path TEXT PRIMARY KEY,
            mtime_ns INTEGER NOT NULL,
            content_sha256 TEXT NOT NULL,
            ast_sha256 TEXT NOT NULL
        );
        CREATE TABLE symbols (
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
        CREATE TABLE symbol_signatures (
            qual_id TEXT PRIMARY KEY,
            full_sig TEXT NOT NULL
        );
        CREATE TABLE graph_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE edges (
            from_qual TEXT NOT NULL,
            to_name TEXT NOT NULL,
            to_qual TEXT,
            kind TEXT NOT NULL,
            line INTEGER NOT NULL,
            resolved INTEGER NOT NULL
        );
        CREATE VIRTUAL TABLE symbols_fts USING fts5(
            name,
            rel_path,
            signature,
            kind,
            tokenize="unicode61 tokenchars '_'"
        );
        CREATE INDEX idx_edges_resolved_to_qual ON edges(resolved, to_qual, from_qual, kind);
        CREATE INDEX idx_edges_from_qual ON edges(from_qual, resolved, kind, to_qual);
        CREATE INDEX idx_symbols_rel_path ON symbols(rel_path);
        CREATE INDEX idx_symbols_name ON symbols(name);
        """
    )
    conn.commit()
    conn.close()

    with RepoGraph(db_path, repo_root=tmp_path) as graph:
        cols = {
            row[1]
            for row in graph._conn.execute("PRAGMA table_info(files)").fetchall()
        }
        assert {"durability", "changed_at", "verified_at"}.issubset(cols)
        indexes = {
            row[0]
            for row in graph._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert "idx_edges_to_name" in indexes


@pytest.mark.parametrize(
    ("rel_path", "expected"),
    [
        ("pyproject.toml", DURABILITY_HIGH),
        ("./pyproject.toml", DURABILITY_HIGH),
        (".github/workflows/ci.yml", DURABILITY_HIGH),
        ("./.github/workflows/ci.yml", DURABILITY_HIGH),
        ("hooks/guard.py", DURABILITY_HIGH),
        ("schemas/x.json", DURABILITY_HIGH),
        ("fractalpus/foo.py", DURABILITY_MEDIUM),
        ("scripts/bar.py", DURABILITY_MEDIUM),
        ("tests/test_foo.py", DURABILITY_LOW),
        ("docs/guide.md", DURABILITY_LOW),
    ],
)
def test_classify_durability(rel_path: str, expected: str) -> None:
    assert classify_durability(rel_path) == expected


def test_early_cutoff_backdating_and_semantic_edit(tmp_path: Path) -> None:
    target = _write(tmp_path / "pkg" / "mod.py", "def helper(x):\n    return x + 1\n")
    with RepoGraph.for_repo(tmp_path) as graph:
        built = graph.build(tmp_path)
        assert built == 1
        meta0 = graph.get_file_meta("pkg/mod.py")
        assert meta0 is not None
        assert meta0["changed_at"] == 1
        assert meta0["verified_at"] == 1

        # Whitespace + comment-only edit (AST unchanged) -> backdated!
        _write(target, "# harmless comment\ndef helper(x):\n    return x + 1\n\n")
        graph.update_incremental([target], repo_root=tmp_path)
        meta1 = graph.get_file_meta("pkg/mod.py")
        assert meta1 is not None
        assert meta1["changed_at"] == meta0["changed_at"]
        assert meta1["verified_at"] > meta0["verified_at"]
        assert meta1["content_sha256"] != meta0["content_sha256"]
        assert graph.last_stats["backdated_count"] == 1

        # Semantic AST edit -> both changed_at and verified_at advance!
        _write(target, "def helper(x):\n    return x + 2\n")
        graph.update_incremental([target], repo_root=tmp_path)
        meta2 = graph.get_file_meta("pkg/mod.py")
        assert meta2 is not None
        assert meta2["changed_at"] > meta0["changed_at"]
        assert meta2["verified_at"] >= meta2["changed_at"]
        assert graph.last_stats["semantic_changed_count"] == 1


def test_low_durability_refresh_skips_high_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    high_file = _write(tmp_path / "hooks" / "guard.py", "def check():\n    return True\n")
    low_file = _write(tmp_path / "tests" / "test_sample.py", "def test_ok():\n    assert True\n")

    with RepoGraph.for_repo(tmp_path) as graph:
        graph.build(tmp_path)
        _write(low_file, "def test_ok():\n    assert 1 == 1\n")

        high_reads: list[Path] = []
        orig_stat = Path.stat
        orig_read_bytes = Path.read_bytes

        def _norm(p: Path | str) -> str:
            return os.path.normcase(os.path.normpath(os.path.abspath(os.fspath(p))))

        high_targets = {
            _norm(high_file),
            _norm(high_file.resolve()),
        }
        in_spy = False

        def spy_stat(self: Path, *args: object, **kwargs: object):
            nonlocal in_spy
            if not in_spy:
                in_spy = True
                try:
                    if _norm(self) in high_targets:
                        high_reads.append(self)
                finally:
                    in_spy = False
            return orig_stat(self, *args, **kwargs)  # type: ignore[arg-type]

        def spy_read_bytes(self: Path) -> bytes:
            if _norm(self) in high_targets:
                high_reads.append(self)
            return orig_read_bytes(self)

        with monkeypatch.context() as mp:
            mp.setattr(Path, "stat", spy_stat)
            mp.setattr(Path, "read_bytes", spy_read_bytes)
            stats = graph.refresh_by_durability([low_file], repo_root=tmp_path)

        assert stats["high_durability_scanned"] == 0
        assert high_reads == []


def test_basic_graph_queries_work(tmp_path: Path) -> None:
    _write(
        tmp_path / "app" / "core.py",
        "def leaf_func():\n    return 42\n\ndef caller_func():\n    return leaf_func()\n",
    )
    _write(
        tmp_path / "app" / "entry.py",
        "from app.core import caller_func\n\ndef run():\n    return caller_func()\n",
    )
    with RepoGraph.for_repo(tmp_path) as graph:
        assert graph.build(tmp_path) == 2
        assert "app/core.py::caller_func" in graph.callers("app/core.py::leaf_func")
        assert "app/core.py::leaf_func" in graph.callees("app/core.py::caller_func")
        impacted = graph.impact(["app/core.py"])
        assert "app/core.py" in impacted
        assert "app/entry.py" in impacted
        hits = graph.search_bm25f("leaf_func")
        assert hits and hits[0].qual_id == "app/core.py::leaf_func"
