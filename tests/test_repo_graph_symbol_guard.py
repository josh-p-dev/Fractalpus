"""Comprehensive falsifiable tests for repo_graph, symbol_guard, and fact_card."""

from __future__ import annotations

import math
import os
from pathlib import Path
import stat
import statistics
import sys
import time
import types

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks import fact_card
from scripts import repo_graph, symbol_guard
from benchmarks.fact_card import (
    check_grounding,
    classify_semantic_role as fc_classify_role,
    extract_fact_card,
)
from scripts.repo_graph import (
    RepoGraph,
    classify_semantic_role as rg_classify_role,
)
from scripts.symbol_guard import (
    STATUS_HALLUCINATED_PATH,
    STATUS_HALLUCINATED_SYMBOL,
    STATUS_IMPORTED_NOT_DEFINED,
    STATUS_LINE_OUT_OF_RANGE,
    STATUS_VALID,
    levenshtein,
    top_suggestions,
    validate_target,
)


def _snapshot_tables(graph: RepoGraph) -> tuple[list[tuple], list[tuple]]:
    """Return sorted (symbols, edges) rows excluding rowid."""
    symbols = sorted(
        graph._conn.execute(
            "SELECT qual_id, rel_path, name, kind, line, end_line, ast_hash, signature, semantic_role "
            "FROM symbols"
        ).fetchall()
    )
    edges = sorted(
        graph._conn.execute(
            "SELECT from_qual, to_name, to_qual, kind, line, resolved FROM edges"
        ).fetchall()
    )
    return symbols, edges


def _snapshot_full_state(
    graph: RepoGraph,
) -> tuple[list[tuple], list[tuple], list[tuple], list[tuple]]:
    """Return sorted (files, symbols, edges, symbols_fts) rows excluding rowid."""
    files = sorted(
        graph._conn.execute(
            "SELECT rel_path, mtime_ns, content_sha256, ast_sha256 FROM files"
        ).fetchall()
    )
    symbols, edges = _snapshot_tables(graph)
    fts = sorted(
        graph._conn.execute(
            "SELECT name, rel_path, signature, kind FROM symbols_fts"
        ).fetchall()
    )
    return files, symbols, edges, fts


def _write_50_file_repo(root: Path) -> None:
    """Create mod_00.py .. mod_49.py with cross-file imports and calls."""
    for i in range(50):
        mod_file = root / f"mod_{i:02d}.py"
        if i == 0:
            code = (
                "BASE_VALUE = 10\n\n"
                "def fn_00(x: int) -> int:\n"
                "    return x + BASE_VALUE\n"
            )
        else:
            prev = i - 1
            code = (
                f"from mod_{prev:02d} import fn_{prev:02d}\n\n"
                f"def fn_{i:02d}(x: int) -> int:\n"
                f"    return fn_{prev:02d}(x) + {i}\n"
            )
        mod_file.write_text(code, encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. Incremental Parity (repo_graph.py)
# ---------------------------------------------------------------------------


def test_incremental_parity_modify_noop_delete_add(tmp_path: Path) -> None:
    repo = tmp_path / "repo50"
    repo.mkdir()
    _write_50_file_repo(repo)

    inc_db = tmp_path / "inc.db"
    with RepoGraph(inc_db, repo_root=repo) as g_inc:
        built = g_inc.build(repo)
        assert built == 50

        # No-op on unchanged file returns 0
        unchanged = repo / "mod_10.py"
        assert g_inc.update_incremental([unchanged]) == 0

        # Modify 1 file (bump mtime_ns as well as content)
        changed = repo / "mod_25.py"
        old_mtime_ns = changed.stat().st_mtime_ns
        changed.write_text(
            "from mod_24 import fn_24\n\n"
            "EXTRA_OFFSET = 99\n\n"
            "def fn_25(x: int) -> int:\n"
            "    return fn_24(x) + EXTRA_OFFSET\n\n"
            "def helper_25() -> int:\n"
            "    return EXTRA_OFFSET\n",
            encoding="utf-8",
        )
        os.utime(changed, ns=(old_mtime_ns + 1_000_000, old_mtime_ns + 1_000_000))

        assert g_inc.update_incremental([changed]) == 1
        inc_syms, inc_edges = _snapshot_tables(g_inc)

    clean_db_1 = tmp_path / "clean1.db"
    with RepoGraph(clean_db_1, repo_root=repo) as g_clean:
        assert g_clean.build(repo) == 50
        clean_syms, clean_edges = _snapshot_tables(g_clean)

    assert inc_syms == clean_syms
    assert inc_edges == clean_edges

    # Delete 1 file
    deleted = repo / "mod_40.py"
    deleted.unlink()
    with RepoGraph(inc_db, repo_root=repo) as g_inc:
        g_inc.update_incremental([deleted])
        inc_del_syms, inc_del_edges = _snapshot_tables(g_inc)

    clean_db_2 = tmp_path / "clean2.db"
    with RepoGraph(clean_db_2, repo_root=repo) as g_clean:
        assert g_clean.build(repo) == 49
        clean_del_syms, clean_del_edges = _snapshot_tables(g_clean)

    assert inc_del_syms == clean_del_syms
    assert inc_del_edges == clean_del_edges

    # Add 1 new file referencing an existing module
    added = repo / "mod_50.py"
    added.write_text(
        "from mod_00 import fn_00\n\n"
        "def fn_50(x: int) -> int:\n"
        "    return fn_00(x) + 50\n",
        encoding="utf-8",
    )
    with RepoGraph(inc_db, repo_root=repo) as g_inc:
        assert g_inc.update_incremental([added]) == 1
        inc_add_syms, inc_add_edges = _snapshot_tables(g_inc)

    clean_db_3 = tmp_path / "clean3.db"
    with RepoGraph(clean_db_3, repo_root=repo) as g_clean:
        assert g_clean.build(repo) == 50
        clean_add_syms, clean_add_edges = _snapshot_tables(g_clean)

    assert inc_add_syms == clean_add_syms
    assert inc_add_edges == clean_add_edges


# ---------------------------------------------------------------------------
# 2. True Transitive Impact (repo_graph.py)
# ---------------------------------------------------------------------------


def test_transitive_impact_and_call_edges(tmp_path: Path) -> None:
    repo = tmp_path / "chain"
    repo.mkdir()
    (repo / "c.py").write_text(
        "def leaf_compute(v: int) -> int:\n"
        "    return v * 2\n",
        encoding="utf-8",
    )
    (repo / "b.py").write_text(
        "from c import leaf_compute\n\n"
        "def mid_step(v: int) -> int:\n"
        "    return leaf_compute(v) + 1\n",
        encoding="utf-8",
    )
    (repo / "a.py").write_text(
        "from b import mid_step\n\n"
        "def top_entry(v: int) -> int:\n"
        "    return mid_step(v) - 1\n",
        encoding="utf-8",
    )

    with RepoGraph.for_repo(repo) as g:
        assert g.build(repo) == 3

        assert g.impact(["c.py"]) == {"a.py", "b.py", "c.py"}
        assert g.impact(["c.py"], max_depth=1) == {"b.py", "c.py"}
        assert g.impact(["c.py"], max_depth=0) == {"c.py"}

        # Qualified callers / callees
        assert "b.py::mid_step" in g.callers("c.py::leaf_compute")
        assert "a.py::top_entry" in g.callers("b.py::mid_step")
        assert g.callees("a.py::top_entry") == ["b.py::mid_step"]
        assert g.callees("b.py::mid_step") == ["c.py::leaf_compute"]

        # Bare uniquely-resolved symbol names
        assert g.callers("leaf_compute") == g.callers("c.py::leaf_compute")
        assert g.callees("mid_step") == g.callees("b.py::mid_step")


# ---------------------------------------------------------------------------
# 3. AST Accuracy vs Regex (symbol_guard.py)
# ---------------------------------------------------------------------------


def test_symbol_guard_ast_accuracy(tmp_path: Path) -> None:
    repo = tmp_path / "ast_repo"
    repo.mkdir()
    (repo / "other.py").write_text("SHARED_CONST = 42\n", encoding="utf-8")
    target = repo / "mod.py"
    target.write_text(
        '"""Module doc.\n'
        "def fake():\n"
        "    pass\n"
        '"""\n'
        "# def fake_comment(): pass\n"
        "from other import SHARED_CONST\n"
        "\n"
        "MAX_RETRIES = 3\n"
        "SHARED_CONSUME: int = 7\n"
        "LOCAL_ALPHA = 1\n"
        "LOCAL_BETA = 2\n"
        "LOCAL_GAMMA = 3\n"
        "LOCAL_DELTA = 4\n"
        "LOCAL_EPSILON = 5\n"
        "\n"
        "async def handle(x: int) -> int:\n"
        "    return x + MAX_RETRIES\n"
        "\n"
        "class Service:\n"
        "    def run(self) -> int:\n"
        "        return 1\n"
        "\n"
        "    async def async_run(self) -> int:\n"
        "        return 2\n",
        encoding="utf-8",
    )
    num_lines = len(target.read_text(encoding="utf-8").splitlines())

    # Valid async def, constant, annotated constant, methods
    r_async = validate_target(repo, "mod.py", "handle")
    assert r_async.status == STATUS_VALID and r_async.ok is True
    assert r_async.defined_line is not None and r_async.defined_end_line is not None
    assert r_async.defined_end_line >= r_async.defined_line

    r_const = validate_target(repo, "mod.py", "MAX_RETRIES")
    assert r_const.status == STATUS_VALID and r_const.ok is True
    assert r_const.defined_line is not None and r_const.defined_end_line is not None

    r_ann = validate_target(repo, "mod.py", "SHARED_CONSUME")
    assert r_ann.status == STATUS_VALID and r_ann.ok is True

    r_method = validate_target(repo, "mod.py", "Service.run")
    assert r_method.status == STATUS_VALID and r_method.ok is True

    r_amethod = validate_target(repo, "mod.py", "Service.async_run")
    assert r_amethod.status == STATUS_VALID and r_amethod.ok is True

    # Docstring and comment decoys -> HALLUCINATED_SYMBOL
    r_fake_doc = validate_target(repo, "mod.py", "fake")
    assert r_fake_doc.status == STATUS_HALLUCINATED_SYMBOL and r_fake_doc.ok is False

    r_fake_cmt = validate_target(repo, "mod.py", "fake_comment")
    assert r_fake_cmt.status == STATUS_HALLUCINATED_SYMBOL and r_fake_cmt.ok is False

    # Imported symbol -> IMPORTED_NOT_DEFINED with top-5 suggestions
    r_imp = validate_target(repo, "mod.py", "SHARED_CONST")
    assert r_imp.status == STATUS_IMPORTED_NOT_DEFINED and r_imp.ok is False
    assert 1 <= len(r_imp.suggestions) <= 5
    assert r_imp.suggestions[0] == "SHARED_CONSUME"

    # Out-of-range lines with symbol=None and valid symbol
    for bad_line in (0, num_lines + 1):
        res_no_sym = validate_target(repo, "mod.py", symbol=None, line=bad_line)
        assert res_no_sym.status == STATUS_LINE_OUT_OF_RANGE and res_no_sym.ok is False

        res_with_sym = validate_target(repo, "mod.py", symbol="handle", line=bad_line)
        assert res_with_sym.status == STATUS_LINE_OUT_OF_RANGE and res_with_sym.ok is False


def test_levenshtein_and_top_suggestions() -> None:
    assert levenshtein("", "") == 0
    assert levenshtein("abc", "") == 3
    assert levenshtein("", "xyz") == 3
    assert levenshtein("kitten", "sitting") == 3
    assert levenshtein("MAX_RETRY", "MAX_RETRIES") == 3

    cands = [
        "alpha_beta_gamma",
        "MAX_RETRIES",
        "MAX_RETRY",
        "MAX_RETRIES_LIMIT",
        "zzz_unrelated_1",
        "zzz_unrelated_2",
        "MAX_RETRY",  # duplicate
    ]
    ranked = top_suggestions("MAX_RETRIES", cands, limit=5)
    assert len(ranked) == 5
    assert ranked[0] == "MAX_RETRIES"
    assert ranked[1] == "MAX_RETRY"
    assert len(set(ranked)) == 5
    assert top_suggestions("x", cands, limit=0) == []


# ---------------------------------------------------------------------------
# 4. BM25F Clarity Gate (repo_graph.py)
# ---------------------------------------------------------------------------


def _expected_clarity(gap_top2: float) -> float:
    return max(0.0, min(30.0, math.sqrt(gap_top2) * 40.0 - 8.0))


def test_bm25f_clarity_gate_unique_and_tie(tmp_path: Path) -> None:
    repo = tmp_path / "bm25_repo"
    repo.mkdir()
    (repo / "unique_mod.py").write_text(
        "def xyzzy_unique_resolver() -> int:\n"
        "    return 1\n",
        encoding="utf-8",
    )
    for idx in (1, 2, 3):
        (repo / f"tie_{idx}.py").write_text(
            "def duplicate_handler(x: int) -> int:\n"
            "    return x\n",
            encoding="utf-8",
        )

    with RepoGraph.for_repo(repo) as g:
        assert g.build(repo) == 4

        unique_hits = g.search_bm25f("xyzzy_unique_resolver")
        assert len(unique_hits) == 1
        top = unique_hits[0]
        assert top.gap_top2 >= 0.5
        assert top.confidence >= 80.0
        assert 0.0 < top.normalized <= 1.0
        assert math.isclose(top.clarity, _expected_clarity(top.gap_top2), rel_tol=1e-9, abs_tol=1e-9)

        tie_hits = g.search_bm25f("duplicate_handler")
        assert len(tie_hits) == 3
        assert tie_hits[0].gap_top2 == 0.0
        assert tie_hits[0].confidence < 80.0
        assert all(0.0 < h.normalized <= 1.0 for h in tie_hits)
        assert math.isclose(
            tie_hits[0].clarity, _expected_clarity(tie_hits[0].gap_top2), rel_tol=1e-9, abs_tol=1e-9
        )


def test_bm25f_tie_break_boosts_exact_and_class(tmp_path: Path) -> None:
    # Exact name match (1.03x) beats non-exact match
    repo_exact = tmp_path / "exact_boost"
    repo_exact.mkdir()
    (repo_exact / "a.py").write_text("def Token() -> int:\n    return 1\n", encoding="utf-8")
    (repo_exact / "b.py").write_text("def other(token: int) -> int:\n    return token\n", encoding="utf-8")

    with RepoGraph.for_repo(repo_exact) as g:
        g.build(repo_exact)
        hits = g.search_bm25f("token")
        assert len(hits) == 2
        assert hits[0].name == "Token"
        assert hits[0].normalized == 1.0
        assert 0.0 < hits[1].normalized < 1.0
        exact_boosted = max(1e-9, -hits[0].bm25_raw) * 1.03
        non_exact_boosted = max(1e-9, -hits[1].bm25_raw)
        assert math.isclose(
            hits[1].normalized,
            non_exact_boosted / exact_boosted,
            rel_tol=1e-9,
            abs_tol=1e-9,
        )

    # class (1.01x) beats function on otherwise tied BM25F score
    repo_cls = tmp_path / "class_boost"
    repo_cls.mkdir()
    (repo_cls / "c_mod.py").write_text("class Worker:\n    pass\n", encoding="utf-8")
    (repo_cls / "f_mod.py").write_text("def Worker():\n    pass\n", encoding="utf-8")

    with RepoGraph.for_repo(repo_cls) as g:
        g.build(repo_cls)
        hits = g.search_bm25f("Worker")
        assert len(hits) == 2
        assert hits[0].kind == "class"
        assert hits[1].kind == "function"
        assert hits[0].normalized > hits[1].normalized
        assert math.isclose(hits[0].clarity, _expected_clarity(hits[0].gap_top2), rel_tol=1e-9, abs_tol=1e-9)


# ---------------------------------------------------------------------------
# 5. Symlink & Per-Repo Isolation Safety
# ---------------------------------------------------------------------------


def _make_fake_symlink_lstat(target_path: Path):
    target_norm = os.path.normcase(os.path.abspath(str(target_path)))
    real_lstat = os.lstat

    def fake_lstat(path: str | os.PathLike[str], *args, **kwargs):
        if os.path.normcase(os.path.abspath(os.fspath(path))) == target_norm:
            return types.SimpleNamespace(st_mode=stat.S_IFLNK | 0o777)
        return real_lstat(path, *args, **kwargs)

    return fake_lstat


def _make_fake_self_readlink(target_path: Path):
    target_norm = os.path.normcase(os.path.abspath(str(target_path)))
    real_readlink = os.readlink

    def fake_readlink(path: str | os.PathLike[str], *args, **kwargs):
        if os.path.normcase(os.path.abspath(os.fspath(path))) == target_norm:
            return os.fspath(target_path)
        return real_readlink(path, *args, **kwargs)

    return fake_readlink


def test_self_referential_symlink_real_or_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "sym_repo"
    repo.mkdir()
    loop_path = repo / "loop.py"

    used_real = False
    try:
        os.symlink(loop_path, loop_path)
        used_real = True
    except OSError:
        monkeypatch.setattr(os, "lstat", _make_fake_symlink_lstat(loop_path))
        monkeypatch.setattr(os, "readlink", _make_fake_self_readlink(loop_path))

    start = time.perf_counter()
    res = validate_target(repo, "loop.py")
    elapsed = time.perf_counter() - start

    assert res.status == STATUS_HALLUCINATED_PATH
    assert res.ok is False
    assert elapsed < 0.01, f"validate_target took {elapsed*1000:.2f}ms (used_real={used_real})"


def test_self_referential_symlink_monkeypatch_unconditional(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "sym_repo_mp"
    repo.mkdir()
    loop_path = repo / "loop.py"

    monkeypatch.setattr(os, "lstat", _make_fake_symlink_lstat(loop_path))
    monkeypatch.setattr(os, "readlink", _make_fake_self_readlink(loop_path))

    start = time.perf_counter()
    res = validate_target(repo, "loop.py")
    elapsed = time.perf_counter() - start

    assert res.status == STATUS_HALLUCINATED_PATH
    assert "loop" in res.reason.lower()
    assert elapsed < 0.01, f"validate_target took {elapsed*1000:.2f}ms"

    with pytest.raises(ValueError, match="loop"):
        extract_fact_card(repo, "loop.py")


def test_traversal_and_external_paths_rejected_fast(tmp_path: Path) -> None:
    repo = tmp_path / "trav_repo"
    repo.mkdir()
    outside = tmp_path / "secret.py"
    outside.write_text("SECRET = 1\n", encoding="utf-8")

    for bad_path in ("../secret.py", "sub/../../secret.py", str(outside)):
        start = time.perf_counter()
        res = validate_target(repo, bad_path)
        elapsed = time.perf_counter() - start
        assert res.status == STATUS_HALLUCINATED_PATH
        assert res.ok is False
        assert elapsed < 0.01, f"validate_target({bad_path!r}) took {elapsed*1000:.2f}ms"

    with pytest.raises(ValueError):
        extract_fact_card(repo, "../secret.py")
    with pytest.raises(ValueError):
        extract_fact_card(repo, "sub/../../secret.py")


def test_per_repo_isolation_no_home_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))

    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()
    (repo_a / "alpha.py").write_text("def only_in_alpha():\n    return 1\n", encoding="utf-8")
    (repo_b / "beta.py").write_text("def only_in_beta():\n    return 2\n", encoding="utf-8")

    with RepoGraph.for_repo(repo_a) as g_a, RepoGraph.for_repo(repo_b) as g_b:
        assert g_a.build(repo_a) == 1
        assert g_b.build(repo_b) == 1

        assert (repo_a / ".ops" / "cache" / "code_graph.db").is_file()
        assert (repo_b / ".ops" / "cache" / "code_graph.db").is_file()
        assert list(fake_home.rglob("*")) == []

        assert len(g_a.search_bm25f("only_in_alpha")) == 1
        assert g_a.search_bm25f("only_in_beta") == []
        assert len(g_b.search_bm25f("only_in_beta")) == 1
        assert g_b.search_bm25f("only_in_alpha") == []


# ---------------------------------------------------------------------------
# 6. Fact Card & Grounding (fact_card.py)
# ---------------------------------------------------------------------------


def test_fact_card_definitions_roles_and_sparsity(tmp_path: Path) -> None:
    repo = tmp_path / "fc_repo"
    repo.mkdir()
    (repo / "full.py").write_text(
        '"""Full module docstring."""\n'
        "from foreign_mod import EXT_TOOL, EXT_CFG\n"
        "\n"
        "SCORE_THRESHOLD = 0.75\n"
        "MAX_RETRIES = 5\n"
        "DEFAULT_CFG = {}\n"
        "EMBED_MODEL = 'mini'\n"
        "helper_state = 1\n"
        "\n"
        "class Runner:\n"
        "    def execute(self) -> int:\n"
        "        return EXT_TOOL()\n",
        encoding="utf-8",
    )
    (repo / "sparse.py").write_text(
        '"""Sparse helper module."""\n'
        "def single_fn() -> int:\n"
        "    return 1\n",
        encoding="utf-8",
    )

    fc_full = extract_fact_card(repo, "full.py")
    def_names = {s.name for s in fc_full.defined_symbols}
    assert "EXT_TOOL" not in def_names
    assert "EXT_CFG" not in def_names
    assert "Runner.execute" in def_names
    assert "EXT_TOOL" in fc_full.imported_symbols
    assert "EXT_CFG" in fc_full.imported_symbols
    assert fc_full.sparse_mode is False
    assert fc_full.summary_mode == "full"

    fc_sparse = extract_fact_card(repo, "sparse.py")
    assert fc_sparse.symbol_count < 3
    assert fc_sparse.sparse_mode is True
    assert fc_sparse.summary_mode == "docstring_only"

    # Exact 5-value semantic_role taxonomy in both fact_card and repo_graph
    cases = [
        ("SCORE_THRESHOLD", "threshold"),
        ("MAX_RETRIES", "limit"),
        ("DEFAULT_CONFIG", "config"),
        ("EMBED_MODEL", "model"),
        ("helper_state", "internal"),
    ]
    valid_roles = {"threshold", "limit", "config", "model", "internal"}
    for name, expected in cases:
        r_fc = fc_classify_role(name)
        r_rg = rg_classify_role(name)
        assert r_fc == expected and r_fc in valid_roles
        assert r_rg == expected and r_rg in valid_roles


def test_fact_card_canonical_ast_sha256(tmp_path: Path) -> None:
    repo = tmp_path / "hash_repo"
    repo.mkdir()
    p = repo / "mod.py"
    p.write_text("def compute(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    h1 = extract_fact_card(repo, "mod.py").ast_sha256

    # Whitespace and comment edits must keep ast_sha256 identical
    p.write_text(
        "# Leading comment\n\n"
        "def compute( x : int ) -> int:\n"
        "    # inline comment\n"
        "    return   x   +   1  \n",
        encoding="utf-8",
    )
    h2 = extract_fact_card(repo, "mod.py").ast_sha256
    assert h1 == h2

    # Semantic edit must change ast_sha256
    p.write_text("def compute(x: int) -> int:\n    return x + 2\n", encoding="utf-8")
    h3 = extract_fact_card(repo, "mod.py").ast_sha256
    assert h3 != h1


def test_check_grounding_rejects_and_accepts(tmp_path: Path) -> None:
    repo = tmp_path / "ground_repo"
    repo.mkdir()
    (repo / "mod.py").write_text(
        "from ext_lib import FOREIGN_SYM\n\n"
        "def local_fn() -> int:\n"
        "    return FOREIGN_SYM()\n",
        encoding="utf-8",
    )
    fc = extract_fact_card(repo, "mod.py")

    # Active ownership verbs must reject foreign import claims
    for verb in ("defines", "implements", "owns", "provides", "declares", "exports"):
        res = check_grounding(fc, f"This module {verb} FOREIGN_SYM.")
        assert res.grounded is False, f"Expected rejection for verb {verb!r}"
        assert "FOREIGN_SYM" in res.violations

    # Passive and "lives in this file" claims
    res_passive = check_grounding(fc, "FOREIGN_SYM is defined in this module.")
    assert res_passive.grounded is False and "FOREIGN_SYM" in res_passive.violations

    res_lives = check_grounding(fc, "FOREIGN_SYM lives in this file.")
    assert res_lives.grounded is False and "FOREIGN_SYM" in res_lives.violations

    # Acceptable prose: local symbol only, negation, explicit import/call
    for good in (
        "This module defines local_fn.",
        "This module does not define FOREIGN_SYM.",
        "This module imports FOREIGN_SYM and defines local_fn.",
        "This module calls FOREIGN_SYM inside local_fn.",
    ):
        res_ok = check_grounding(fc, good)
        assert res_ok.grounded is True, f"Unexpected rejection for {good!r}: {res_ok.violations}"
        assert res_ok.violations == []


# ---------------------------------------------------------------------------
# 7. Pass-1 Astra P1 Regression Tests (plus P2 #7 FTS/files parity)
# ---------------------------------------------------------------------------


def test_incremental_like_wildcard_collision_and_full_parity(tmp_path: Path) -> None:
    """P1 #1 + P2 #7: updating/deleting/re-adding a_b.py must not affect axb.py."""
    repo = tmp_path / "wildcard_repo"
    repo.mkdir()
    (repo / "helper.py").write_text("def shared_target() -> int:\n    return 1\n", encoding="utf-8")
    a_b = repo / "a_b.py"
    axb = repo / "axb.py"
    a_b_initial = (
        "from helper import shared_target\n\n"
        "def run_ab() -> int:\n"
        "    return shared_target()\n"
    )
    a_b.write_text(a_b_initial, encoding="utf-8")
    axb.write_text(
        "from helper import shared_target\n\n"
        "def run_axb() -> int:\n"
        "    return shared_target()\n",
        encoding="utf-8",
    )

    inc_db = tmp_path / "inc_wc.db"
    with RepoGraph(inc_db, repo_root=repo) as g_inc:
        assert g_inc.build(repo) == 3
        axb_edges_before = sorted(
            g_inc._conn.execute(
                "SELECT from_qual, to_name, to_qual, kind, line, resolved "
                "FROM edges WHERE instr(from_qual, 'axb.py::') = 1"
            ).fetchall()
        )
        assert axb_edges_before

        # 1. Modify a_b.py
        old_mtime_ns = a_b.stat().st_mtime_ns
        a_b.write_text(
            "from helper import shared_target\n\n"
            "def run_ab_v2() -> int:\n"
            "    return shared_target() + 2\n",
            encoding="utf-8",
        )
        os.utime(a_b, ns=(old_mtime_ns + 1_000_000, old_mtime_ns + 1_000_000))
        assert g_inc.update_incremental([a_b]) == 1

        axb_edges_after_mod = sorted(
            g_inc._conn.execute(
                "SELECT from_qual, to_name, to_qual, kind, line, resolved "
                "FROM edges WHERE instr(from_qual, 'axb.py::') = 1"
            ).fetchall()
        )
        assert axb_edges_after_mod == axb_edges_before
        assert g_inc.callees("axb.py::run_axb") == ["helper.py::shared_target"]
        inc_mod_state = _snapshot_full_state(g_inc)

    clean_mod_db = tmp_path / "clean_wc_mod.db"
    with RepoGraph(clean_mod_db, repo_root=repo) as g_clean:
        assert g_clean.build(repo) == 3
        assert inc_mod_state == _snapshot_full_state(g_clean)

    # 2. Delete a_b.py
    a_b.unlink()
    with RepoGraph(inc_db, repo_root=repo) as g_inc:
        g_inc.update_incremental([a_b])
        axb_edges_after_del = sorted(
            g_inc._conn.execute(
                "SELECT from_qual, to_name, to_qual, kind, line, resolved "
                "FROM edges WHERE instr(from_qual, 'axb.py::') = 1"
            ).fetchall()
        )
        assert axb_edges_after_del == axb_edges_before
        assert g_inc.callees("axb.py::run_axb") == ["helper.py::shared_target"]
        assert "axb.py::run_axb" in g_inc.callers("helper.py::shared_target")
        assert g_inc.search_bm25f("run_ab_v2") == []
        assert len(g_inc.search_bm25f("run_axb")) == 1
        inc_del_state = _snapshot_full_state(g_inc)

    clean_del_db = tmp_path / "clean_wc_del.db"
    with RepoGraph(clean_del_db, repo_root=repo) as g_clean:
        assert g_clean.build(repo) == 2
        assert inc_del_state == _snapshot_full_state(g_clean)

    # 3. Re-add a_b.py
    a_b.write_text(a_b_initial, encoding="utf-8")
    with RepoGraph(inc_db, repo_root=repo) as g_inc:
        assert g_inc.update_incremental([a_b]) == 1
        assert g_inc.callees("axb.py::run_axb") == ["helper.py::shared_target"]
        assert g_inc.callees("a_b.py::run_ab") == ["helper.py::shared_target"]
        assert len(g_inc.search_bm25f("run_ab")) == 1
        assert len(g_inc.search_bm25f("run_axb")) == 1
        inc_readd_state = _snapshot_full_state(g_inc)

    clean_readd_db = tmp_path / "clean_wc_readd.db"
    with RepoGraph(clean_readd_db, repo_root=repo) as g_clean:
        assert g_clean.build(repo) == 3
        assert inc_readd_state == _snapshot_full_state(g_clean)


def test_function_local_import_scoping(tmp_path: Path) -> None:
    """P1 #2: function-local imports of the same name resolve distinctly."""
    repo = tmp_path / "local_scope_repo"
    repo.mkdir()
    (repo / "a.py").write_text("def run() -> str:\n    return 'a'\n", encoding="utf-8")
    (repo / "b.py").write_text("def run() -> str:\n    return 'b'\n", encoding="utf-8")
    (repo / "caller.py").write_text(
        "def f1() -> str:\n"
        "    from a import run\n"
        "    return run()\n"
        "\n"
        "def f2() -> str:\n"
        "    from b import run\n"
        "    return run()\n",
        encoding="utf-8",
    )

    with RepoGraph.for_repo(repo) as g:
        assert g.build(repo) == 3

        assert g.callees("caller.py::f1") == ["a.py::run"]
        assert g.callees("caller.py::f2") == ["b.py::run"]

        assert g.callers("a.py::run") == ["caller.py::f1"]
        assert g.callers("b.py::run") == ["caller.py::f2"]

        call_rows = dict(
            g._conn.execute(
                "SELECT from_qual, to_qual FROM edges WHERE kind = 'call' AND resolved = 1"
            ).fetchall()
        )
        assert call_rows["caller.py::f1"] == "a.py::run"
        assert call_rows["caller.py::f2"] == "b.py::run"

        assert g.impact(["a.py"]) == {"a.py", "caller.py"}
        assert g.impact(["b.py"]) == {"b.py", "caller.py"}


@pytest.mark.parametrize("mode", ["reparse_attr", "isjunction"])
def test_windows_junction_and_reparse_point_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """P1 #3: mocked Windows junctions / reparse points outside repo_root are rejected."""
    repo = tmp_path / "junc_repo"
    repo.mkdir()
    junc_dir = repo / "junc"
    junc_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.py").write_text("SECRET = 1\n", encoding="utf-8")

    junc_norm = os.path.normcase(os.path.abspath(str(junc_dir)))
    real_lstat = os.lstat
    real_readlink = os.readlink
    real_isjunction = getattr(os.path, "isjunction", None)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)

    def fake_readlink(path: str | os.PathLike[str], *args, **kwargs):
        if os.path.normcase(os.path.abspath(os.fspath(path))) == junc_norm:
            return os.fspath(outside)
        return real_readlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "readlink", fake_readlink)

    if mode == "reparse_attr":
        def fake_lstat(path: str | os.PathLike[str], *args, **kwargs):
            if os.path.normcase(os.path.abspath(os.fspath(path))) == junc_norm:
                return types.SimpleNamespace(
                    st_mode=stat.S_IFDIR | 0o755,
                    st_file_attributes=reparse_flag,
                )
            return real_lstat(path, *args, **kwargs)

        def fake_isjunction(path: str | os.PathLike[str]) -> bool:
            return False

        monkeypatch.setattr(os, "lstat", fake_lstat)
        monkeypatch.setattr(os.path, "isjunction", fake_isjunction, raising=False)
    else:
        def fake_lstat_no_attr(path: str | os.PathLike[str], *args, **kwargs):
            if os.path.normcase(os.path.abspath(os.fspath(path))) == junc_norm:
                return types.SimpleNamespace(
                    st_mode=stat.S_IFDIR | 0o755,
                    st_file_attributes=0,
                )
            return real_lstat(path, *args, **kwargs)

        def fake_isjunction_true(path: str | os.PathLike[str]) -> bool:
            if os.path.normcase(os.path.abspath(os.fspath(path))) == junc_norm:
                return True
            if real_isjunction is not None:
                return real_isjunction(path)
            return False

        monkeypatch.setattr(os, "lstat", fake_lstat_no_attr)
        monkeypatch.setattr(os.path, "isjunction", fake_isjunction_true, raising=False)

    res = validate_target(repo, "junc/secret.py")
    assert res.status == STATUS_HALLUCINATED_PATH
    assert res.ok is False
    assert "junction" in res.reason.lower() or "reparse" in res.reason.lower()

    with pytest.raises(ValueError, match=r"(?i)junction|reparse"):
        extract_fact_card(repo, "junc/secret.py")


def test_symbol_validation_latency_budget_large_file() -> None:
    """P1 #4: missing-symbol lookup on scripts/repo_graph.py stays <15ms median with top-5 suggestions."""
    missing_sym = "RepoGraph.search_bm25_missing"

    # Warm AST/symbol cache once
    warm = validate_target(REPO_ROOT, "scripts/repo_graph.py", symbol=missing_sym)
    assert warm.status == STATUS_HALLUCINATED_SYMBOL
    assert warm.ok is False
    assert len(warm.suggestions) == 5
    assert len(set(warm.suggestions)) == 5

    timings_ms: list[float] = []
    for _ in range(5):
        start = time.perf_counter()
        res = validate_target(REPO_ROOT, "scripts/repo_graph.py", symbol=missing_sym)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        timings_ms.append(elapsed_ms)
        assert res.status == STATUS_HALLUCINATED_SYMBOL
        assert res.ok is False
        assert res.suggestions == warm.suggestions

    median_ms = statistics.median(timings_ms)
    assert median_ms < 15.0, f"median warm validation took {median_ms:.2f}ms (runs={timings_ms})"


def test_check_grounding_bullet_external_and_wrapper_cases(tmp_path: Path) -> None:
    """P1 #5: catch bulleted ownership claim; allow external-module and wrapper phrasing."""
    repo = tmp_path / "ground_p1_repo"
    repo.mkdir()
    (repo / "mod.py").write_text(
        "from pathlib import Path\n\n"
        "def make_path(raw: str) -> Path:\n"
        "    return Path(raw)\n",
        encoding="utf-8",
    )
    fc = extract_fact_card(repo, "mod.py")

    res_bullet = check_grounding(fc, "This module defines the following:\n- Path")
    assert res_bullet.grounded is False
    assert "Path" in res_bullet.violations

    res_external = check_grounding(fc, "Path is defined in pathlib.")
    assert res_external.grounded is True
    assert res_external.violations == []

    res_wrapper = check_grounding(fc, "This module defines a wrapper around Path.")
    assert res_wrapper.grounded is True
    assert res_wrapper.violations == []
