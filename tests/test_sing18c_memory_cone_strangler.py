"""Behavioral & structural tests for SING-18C memory_cone_injector Strangler-Fig decomposition."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import fractalpus.memory_cone_injector as mci
from fractalpus.memory_cone_cells import (
    cache_and_queries,
    cone_matching,
    ledger_and_rerank,
    revocation_ops,
    s0_assembly,
)
from fractalpus.research.bitemporal_pyramid import BiTemporalRecord


def test_facade_loc_budget_and_cell_identity_reexports() -> None:
    facade_path = Path(mci.__file__)
    loc = len(facade_path.read_text(encoding="utf-8").splitlines())
    assert loc <= 1100, f"Facade LOC {loc} exceeds 1100"

    assert mci.resolve_cone_injection_max_chars is s0_assembly.resolve_cone_injection_max_chars
    assert mci.resolve_memory_cone_s0_binary is s0_assembly.resolve_memory_cone_s0_binary
    assert mci._assemble_cone_block_python is s0_assembly._assemble_cone_block_python
    assert mci.assemble_cone_block_s0 is s0_assembly.assemble_cone_block_s0
    assert mci._try_native_memory_ppr is s0_assembly._try_native_memory_ppr
    assert mci._try_native_cone_assembly is s0_assembly._try_native_cone_assembly
    assert mci._render_cone_block is s0_assembly._render_cone_block

    assert mci._ConeProfile is cone_matching._ConeProfile
    assert mci.extract_owned_globs is cone_matching.extract_owned_globs
    assert mci._build_cone_profile is cone_matching._build_cone_profile
    assert mci._record_matches_cone is cone_matching._record_matches_cone
    assert mci._pheromone_scope_matches_cone is cone_matching._pheromone_scope_matches_cone
    assert mci._json_pheromone_matches_cone is cone_matching._json_pheromone_matches_cone
    assert mci._is_structurally_eligible is cone_matching._is_structurally_eligible
    assert mci._is_valid_at_time is cone_matching._is_valid_at_time

    assert mci._extract_signer_key_id is revocation_ops._extract_signer_key_id
    assert mci._load_disk_revocations is revocation_ops._load_disk_revocations
    assert mci._merge_revocation_state is revocation_ops._merge_revocation_state
    assert mci._extract_capsule_and_key_ids is revocation_ops._extract_capsule_and_key_ids
    assert mci._is_record_revoked is revocation_ops._is_record_revoked

    assert mci.PheromoneEntry is cache_and_queries.PheromoneEntry
    assert mci._CachedOpsState is cache_and_queries._CachedOpsState
    assert mci._PprCandidate is cache_and_queries._PprCandidate
    assert mci._OPS_CACHE is cache_and_queries._OPS_CACHE
    assert mci._SQLITE_CACHE is cache_and_queries._SQLITE_CACHE
    assert mci._REVOCATION_CACHE is cache_and_queries._REVOCATION_CACHE
    assert mci._CACHE_LOCK is cache_and_queries._CACHE_LOCK

    assert mci.ConeInjectionResult is ledger_and_rerank.ConeInjectionResult
    assert mci.build_cone_ledger_records is ledger_and_rerank.build_cone_ledger_records
    assert mci._emit_ledger_receipt is ledger_and_rerank._emit_ledger_receipt
    assert mci.rerank_scars_with_jev is ledger_and_rerank.rerank_scars_with_jev


def test_isolated_import_has_no_circular_dependencies() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [sys.executable, "-B", "-c", "import fractalpus.memory_cone_injector"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_revocation_fail_closed_on_corrupt_store_and_revoked_key(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "revoked_capsules.json").write_text("{not valid json", encoding="utf-8")

    cids, kids, signers, corrupt, _sig = mci._load_disk_revocations(ops_dir)
    assert corrupt is True
    assert cids == frozenset()
    assert kids == frozenset()
    assert signers == {}

    rec_with_meta = BiTemporalRecord(
        record_id="cap-1",
        kind="claim",
        summary="signed claim",
        t_valid="2026-01-01T00:00:00Z",
        t_invalid=None,
        superseded_by=None,
        entities=(),
        tags=(),
        payload={"capsule_id": "cap-1", "key_id": "key-alpha"},
    )
    assert mci._is_record_revoked(
        rec_with_meta,
        frozenset(),
        frozenset(),
        revocation_store_corrupt=True,
    ) is True
    assert mci._is_record_revoked(
        rec_with_meta,
        frozenset(),
        frozenset({"key-alpha"}),
        revocation_store_corrupt=False,
    ) is True


def test_sqlite_and_json_pheromone_query_and_cache_coherence(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    board_dir = ops_dir / "fractalpus_stigmergy"
    board_dir.mkdir(parents=True)
    db_path = board_dir / "board.sqlite3"
    now_ts = time.time()

    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE pheromones (
            pheromone_id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            scope TEXT NOT NULL,
            summary TEXT NOT NULL,
            evidence TEXT,
            author_cid TEXT,
            worktree_id TEXT,
            created_at REAL NOT NULL,
            ttl_seconds REAL NOT NULL,
            strength REAL NOT NULL,
            access_count INTEGER NOT NULL,
            superseded_by TEXT,
            tags_json TEXT
        )
        """
    )
    conn.execute(
        "INSERT INTO pheromones VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "ph-1",
            "repel",
            "fractalpus/memory_cone_cells/",
            "Avoid circular imports",
            None,
            "cid-1",
            "wt-1",
            now_ts - 10.0,
            3600.0,
            1.0,
            0,
            None,
            "[]",
        ),
    )
    conn.commit()
    conn.close()

    ph_dir = ops_dir / "pheromones"
    ph_dir.mkdir(parents=True)
    (ph_dir / "agent.pheromones.json").write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "key": "fractalpus/memory_cone_cells/s0_assembly.py",
                        "kind": "attract",
                        "strength": 0.9,
                        "deposited_at": now_ts - 5.0,
                        "reason": "S0 fast path verified",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    mci._OPS_CACHE.clear()
    mci._SQLITE_CACHE.clear()
    res1 = mci.inject_cone_memory(
        tmp_path,
        owned_globs=["fractalpus/memory_cone_cells/**"],
        ops_dir=ops_dir,
        board_dir=board_dir,
        record_ledger=False,
        use_native=False,
    )
    assert res1.effective is True
    assert res1.cache_hit is False
    assert "Avoid circular imports" in res1.block
    assert "S0 fast path verified" in res1.block

    res2 = mci.inject_cone_memory(
        tmp_path,
        owned_globs=["fractalpus/memory_cone_cells/**"],
        ops_dir=ops_dir,
        board_dir=board_dir,
        record_ledger=False,
        use_native=False,
    )
    assert res2.cache_hit is True
    assert res2.block == res1.block


def test_facade_subprocess_and_monkeypatch_overrides(tmp_path: Path, monkeypatch) -> None:
    assert hasattr(mci, "subprocess")
    assert mci.subprocess is subprocess

    monkeypatch.setattr(mci, "resolve_memory_cone_s0_binary", lambda repo_root=None: None)
    res = mci.assemble_cone_block_s0("[Cone]", ["fractalpus/**"], ["item"], repo_root=tmp_path)
    assert res["native_used"] is False
    assert res["fallback_reason"] == "memory_cone_s0_not_found"

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "revoked_capsules.json").write_text(json.dumps(["cap-x"]), encoding="utf-8")

    custom_ops: dict = {}
    custom_rev: dict = {}
    orig_ops = mci._OPS_CACHE
    orig_rev = mci._REVOCATION_CACHE
    try:
        mci._OPS_CACHE = custom_ops
        mci._REVOCATION_CACHE = custom_rev
        mci._load_ops_state_cached(ops_dir)
        mci._load_disk_revocations(ops_dir)
    finally:
        mci._OPS_CACHE = orig_ops
        mci._REVOCATION_CACHE = orig_rev
    assert str(ops_dir.resolve()) in custom_ops
    assert str(ops_dir.resolve()) in custom_rev

