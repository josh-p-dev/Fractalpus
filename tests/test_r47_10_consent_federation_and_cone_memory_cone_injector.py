"""Comprehensive behavioral & performance tests for ``fractalpus.memory_cone_injector``."""

from __future__ import annotations

import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time
from typing import Any

import pytest

from fractalpus.memory_cone_injector import (
    CAPABILITY_ID,
    CONE_HEADER,
    MAX_CONE_INJECTION_CHARS,
    TARGET_LATENCY_MS,
    ConeInjectionResult,
    extract_owned_globs,
    inject_cone_memory,
    main,
)
from fractalpus.pheromones import PheromoneBlackboard
from fractalpus.stigmergic_board import StigmergicBoard

REPO_ROOT = Path(__file__).resolve().parent.parent


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, sort_keys=True) + "\n")


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out


# ---------------------------------------------------------------------------
# Public contract constants & dataclass
# ---------------------------------------------------------------------------


def test_public_contract_constants() -> None:
    assert MAX_CONE_INJECTION_CHARS == 8192
    assert TARGET_LATENCY_MS == 10.0
    assert CONE_HEADER == "[Cone Memory & Pheromones]"
    assert CAPABILITY_ID == "memory_cone_injector"

    sample = ConeInjectionResult(
        block=CONE_HEADER,
        owned_globs=("alpha/**",),
        ppr_hits=({"record_id": "p1"},),
        pheromone_hits=(),
        scar_hits=(),
        elapsed_ms=1.23456,
        cache_hit=True,
        ledger_recorded=True,
        effective=True,
    )
    as_dict = sample.to_dict()
    assert as_dict["block"] == CONE_HEADER
    assert as_dict["owned_globs"] == ["alpha/**"]
    assert as_dict["ppr_hits"] == [{"record_id": "p1"}]
    assert as_dict["elapsed_ms"] == 1.235
    assert as_dict["cache_hit"] is True
    assert as_dict["ledger_recorded"] is True
    assert as_dict["effective"] is True


# ---------------------------------------------------------------------------
# 1. Cone Isolation & Priority
# ---------------------------------------------------------------------------


def test_cone_isolation_priority_and_no_sqlite_creation(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    board_dir = ops_dir / "fractalpus_stigmergy"
    repo.mkdir()
    now = time.time()

    # Bi-temporal PPR pyramid: active + superseded + unverified_note for alpha and beta
    _write_jsonl(
        ops_dir / "research" / "prior_art_pyramid.jsonl",
        [
            {
                "record_id": "ppr-alpha-active",
                "kind": "claim",
                "summary": "ALPHA_PPR_ACTIVE lock-free reader pattern for alpha pipelines",
                "t_valid": "2026-01-01T00:00:00Z",
                "t_invalid": None,
                "superseded_by": None,
                "globs": ["alpha/**"],
                "entities": ["alpha/pipeline.py"],
                "tags": ["alpha"],
            },
            {
                "record_id": "ppr-alpha-superseded",
                "kind": "claim",
                "summary": "ALPHA_PPR_SUPERSEDED stale claim must not appear",
                "t_valid": "2025-01-01T00:00:00Z",
                "t_invalid": "2026-01-01T00:00:00Z",
                "superseded_by": "ppr-alpha-active",
                "globs": ["alpha/**"],
            },
            {
                "record_id": "ppr-alpha-unverified",
                "kind": "claim",
                "summary": "ALPHA_PPR_UNVERIFIED unverified note must not appear",
                "t_valid": "2026-01-01T00:00:00Z",
                "t_invalid": None,
                "trust_tier": "unverified_note",
                "globs": ["alpha/**"],
            },
            {
                "record_id": "ppr-beta-active",
                "kind": "claim",
                "summary": "BETA_PPR_NOISE unrelated beta claim",
                "t_valid": "2026-01-01T00:00:00Z",
                "t_invalid": None,
                "globs": ["beta/**"],
                "entities": ["beta/service.py"],
            },
        ],
    )

    # Graveyard scars (JSONL + causal_graveyard.json): active + retired/inactive
    _write_jsonl(
        ops_dir / "graveyard.jsonl",
        [
            {
                "record_id": "scar-alpha-active",
                "kind": "causal_scar",
                "summary": "ALPHA_SCAR_ACTIVE avoid blocking mutex inside alpha worker",
                "antibody_advice": "ALPHA_SCAR_ACTIVE use non-blocking queue in alpha worker",
                "t_valid": "2026-01-01T00:00:00Z",
                "status": "active",
                "owned_globs": ["alpha/**"],
            },
            {
                "record_id": "scar-alpha-retired",
                "kind": "causal_scar",
                "summary": "ALPHA_SCAR_RETIRED old retired scar must not appear",
                "t_valid": "2025-01-01T00:00:00Z",
                "status": "retired",
                "owned_globs": ["alpha/**"],
            },
            {
                "record_id": "scar-beta-active",
                "kind": "causal_scar",
                "summary": "BETA_SCAR_NOISE unrelated beta scar",
                "t_valid": "2026-01-01T00:00:00Z",
                "status": "active",
                "owned_globs": ["beta/**"],
            },
        ],
    )
    _write_json(
        ops_dir / "causal_graveyard.json",
        {
            "scars": [
                {
                    "scar_id": "cscar-alpha-inactive",
                    "summary": "ALPHA_CSCAR_INACTIVE inactive causal scar must not appear",
                    "active": False,
                    "owned_globs": ["alpha/**"],
                },
                {
                    "scar_id": "cscar-beta-active",
                    "summary": "BETA_CSCAR_NOISE unrelated beta causal scar",
                    "active": True,
                    "owned_globs": ["beta/**"],
                },
            ]
        },
    )

    # SQLite WAL StigmergicBoard pheromones
    board = StigmergicBoard(board_dir=board_dir)
    board.post(
        kind="repel",
        scope="alpha/pipeline.py",
        summary="ALPHA_REPEL_SQLITE race condition under concurrent flush",
        ttl_seconds=3600.0,
        strength=1.0,
        created_at=now,
    )
    board.post(
        kind="attract",
        scope="alpha/pipeline.py",
        summary="ALPHA_ATTRACT_SQLITE batched commit helper works cleanly",
        ttl_seconds=3600.0,
        strength=0.9,
        created_at=now,
    )
    board.post(
        kind="repel",
        scope="alpha/pipeline.py",
        summary="ALPHA_REPEL_EXPIRED expired warning must not appear",
        ttl_seconds=1.0,
        strength=1.0,
        created_at=now - 3600.0,
    )
    old_ph = board.post(
        kind="repel",
        scope="alpha/pipeline.py",
        summary="ALPHA_REPEL_SUPERSEDED superseded warning must not appear",
        ttl_seconds=3600.0,
        strength=1.0,
        created_at=now,
    )
    board.supersede(old_ph.pheromone_id, "replacement-id")
    board.post(
        kind="repel",
        scope="beta/service.py",
        summary="BETA_REPEL_NOISE unrelated beta warning",
        ttl_seconds=3600.0,
        strength=1.0,
        created_at=now,
    )

    # JSON PheromoneBlackboard entries
    bb = PheromoneBlackboard(ops_dir / "pheromones", "testrepo", decay_rate=0.0)
    bb.deposit(
        "alpha/json_entry",
        kind="attract",
        strength=0.8,
        reason="ALPHA_ATTRACT_JSON fast path verified",
    )
    bb.deposit(
        "beta/json_entry",
        kind="repel",
        strength=0.9,
        reason="BETA_JSON_NOISE unrelated beta json entry",
    )

    res = inject_cone_memory(
        repo,
        owned_globs=["alpha/**"],
        ops_dir=ops_dir,
        board_dir=board_dir,
        record_ledger=False,
        max_chars=600,
    )

    assert res.effective is True
    assert res.block.startswith(CONE_HEADER)
    assert "ALPHA_REPEL_SQLITE" in res.block
    assert "ALPHA_SCAR_ACTIVE" in res.block
    assert "ALPHA_PPR_ACTIVE" in res.block
    assert ("ALPHA_ATTRACT_SQLITE" in res.block) or ("ALPHA_ATTRACT_JSON" in res.block)

    # Priority ordering: [repel:...] -> [scar:...] -> [ppr:...] -> [attract:...]
    pos_repel = res.block.index("[repel:")
    pos_scar = res.block.index("[scar:")
    pos_ppr = res.block.index("[ppr:")
    pos_attract = res.block.index("[attract:")
    assert pos_repel < pos_scar < pos_ppr < pos_attract

    # Exclude ALL beta noise and inactive/superseded/expired/unverified entries
    combined_summaries = " ".join(
        [res.block]
        + [h.get("summary", "") for h in res.ppr_hits]
        + [h.get("summary", "") for h in res.scar_hits]
        + [h.get("summary", "") for h in res.pheromone_hits]
    )
    for forbidden in (
        "BETA_PPR_NOISE",
        "BETA_SCAR_NOISE",
        "BETA_CSCAR_NOISE",
        "BETA_REPEL_NOISE",
        "BETA_JSON_NOISE",
        "ALPHA_PPR_SUPERSEDED",
        "ALPHA_PPR_UNVERIFIED",
        "ALPHA_SCAR_RETIRED",
        "ALPHA_CSCAR_INACTIVE",
        "ALPHA_REPEL_EXPIRED",
        "ALPHA_REPEL_SUPERSEDED",
    ):
        assert forbidden not in combined_summaries, f"Unexpected leak: {forbidden}"

    # Verify board.sqlite3 is NOT created when absent
    empty_repo = tmp_path / "empty_repo"
    empty_ops = empty_repo / ".ops"
    empty_board_dir = empty_ops / "fractalpus_stigmergy"
    empty_repo.mkdir()
    _ = inject_cone_memory(
        empty_repo,
        owned_globs=["alpha/**"],
        ops_dir=empty_ops,
        board_dir=empty_board_dir,
        record_ledger=False,
    )
    assert not (empty_board_dir / "board.sqlite3").exists()
    assert not empty_board_dir.exists()


# ---------------------------------------------------------------------------
# 2. Bi-Temporal as_of Point-in-Time Recall
# ---------------------------------------------------------------------------


def test_bitemporal_as_of_point_in_time_recall(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    repo.mkdir()

    t0 = "2026-01-01T00:00:00Z"
    t1 = "2026-02-01T00:00:00Z"
    t2 = "2026-03-01T00:00:00Z"
    t3 = "2026-04-01T00:00:00Z"

    _write_jsonl(
        ops_dir / "research" / "prior_art_pyramid.jsonl",
        [
            {
                "record_id": "claim-v1",
                "kind": "claim",
                "summary": "CLAIM_VERSION_ONE alpha retry budget is 3",
                "t_valid": t0,
                "t_invalid": t2,
                "superseded_by": "claim-v2",
                "globs": ["alpha/**"],
                "entities": ["alpha/retry.py"],
            },
            {
                "record_id": "claim-v2",
                "kind": "claim",
                "summary": "CLAIM_VERSION_TWO alpha retry budget is 7",
                "t_valid": t2,
                "t_invalid": None,
                "superseded_by": None,
                "globs": ["alpha/**"],
                "entities": ["alpha/retry.py"],
            },
        ],
    )

    at_t1 = inject_cone_memory(
        repo,
        owned_globs=["alpha/**"],
        as_of=t1,
        ops_dir=ops_dir,
        record_ledger=False,
    )
    assert "CLAIM_VERSION_ONE" in at_t1.block
    assert "CLAIM_VERSION_TWO" not in at_t1.block

    at_t3 = inject_cone_memory(
        repo,
        owned_globs=["alpha/**"],
        as_of=t3,
        ops_dir=ops_dir,
        record_ledger=False,
    )
    assert "CLAIM_VERSION_TWO" in at_t3.block
    assert "CLAIM_VERSION_ONE" not in at_t3.block

    at_now = inject_cone_memory(
        repo,
        owned_globs=["alpha/**"],
        as_of=None,
        ops_dir=ops_dir,
        record_ledger=False,
    )
    assert "CLAIM_VERSION_TWO" in at_now.block
    assert "CLAIM_VERSION_ONE" not in at_now.block


# ---------------------------------------------------------------------------
# 3. Strict <= 600 Char Cap & Word-Boundary Truncation
# ---------------------------------------------------------------------------


def test_strict_char_cap_and_word_boundary_truncation(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    board_dir = ops_dir / "fractalpus_stigmergy"
    repo.mkdir()
    now = time.time()

    long_words = " ".join(f"architectureToken{i}" for i in range(40))
    _write_jsonl(
        ops_dir / "research" / "prior_art_pyramid.jsonl",
        [
            {
                "record_id": f"ppr-{i}",
                "kind": "claim",
                "summary": f"PPR claim number {i} {long_words}",
                "t_valid": "2026-01-01T00:00:00Z",
                "globs": ["alpha/**"],
                "entities": ["alpha/core.py"],
            }
            for i in range(10)
        ],
    )
    _write_jsonl(
        ops_dir / "graveyard.jsonl",
        [
            {
                "record_id": f"scar-{i}",
                "kind": "causal_scar",
                "summary": f"Scar entry number {i} {long_words}",
                "t_valid": "2026-01-01T00:00:00Z",
                "status": "active",
                "owned_globs": ["alpha/**"],
            }
            for i in range(10)
        ],
    )
    board = StigmergicBoard(board_dir=board_dir)
    for i in range(6):
        board.post(
            kind="repel" if i < 3 else "attract",
            scope="alpha/core.py",
            summary=f"Pheromone warning number {i} {long_words}",
            ttl_seconds=3600.0,
            created_at=now,
        )

    res_default = inject_cone_memory(
        repo,
        owned_globs=["alpha/**"],
        ops_dir=ops_dir,
        board_dir=board_dir,
        record_ledger=False,
    )
    assert res_default.block.startswith(CONE_HEADER)
    assert len(res_default.block) <= MAX_CONE_INJECTION_CHARS

    # Verify word-boundary truncation: no partial "architectureToken" slice right before "..."
    for line in res_default.block.splitlines():
        if "..." in line:
            prefix_before_dots = line.split("...")[0]
            if prefix_before_dots:
                last_word = prefix_before_dots.split()[-1]
                if last_word.startswith("arch"):
                    assert last_word.startswith("architectureToken") and last_word[17:].isdigit(), (
                        f"Mid-word truncation detected: {last_word!r} in {line!r}"
                    )

    res_custom = inject_cone_memory(
        repo,
        owned_globs=["alpha/**"],
        ops_dir=ops_dir,
        board_dir=board_dir,
        max_chars=240,
        record_ledger=False,
    )
    assert res_custom.block.startswith(CONE_HEADER)
    assert len(res_custom.block) <= 240


# ---------------------------------------------------------------------------
# 4. Shift Card JSON + Markdown Brief + PCP Extraction & Traversal Rejection
# ---------------------------------------------------------------------------


def test_extract_owned_globs_sources_normalization_and_traversal_rejection(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    shifts_dir = repo / ".ops" / "shifts"
    repo.mkdir()

    brief = shifts_dir / "shift-01.md"
    brief.parent.mkdir(parents=True, exist_ok=True)
    win_foo = "C:" + "/Users/" + "foo/bar.py"
    brief.write_text(
        "# Shift Brief\n"
        "Owned Globs: `gamma/sub/*.py`, `alpha\\core.py`, `../outside.py`\n"
        "## Owned Globs\n"
        "- `delta/mod.py`\n"
        "- `foo/../../bar.py`\n"
        "- `/etc/passwd`\n"
        f"- `{win_foo}`\n"
        "- `\\\\server\\share\\x.py`\n",
        encoding="utf-8",
    )

    shift_card = shifts_dir / "shift-01.json"
    _write_json(
        shift_card,
        {
            "owned_globs": [
                "alpha\\core.py",
                "beta/**",
                "../outside.py",
                "foo/../../bar.py",
                "/etc/passwd",
                win_foo,
                "\\\\server\\share\\x.py",
            ],
            "brief_file": str(brief),
        },
    )

    pcp_context = (
        "Working on files:\n"
        "owned_globs: epsilon/*.py, beta/**, ../escape.py\n"
    )

    extracted = extract_owned_globs(
        repo,
        shift_card_path=shift_card,
        shifts_dir=shifts_dir,
        pcp_context=pcp_context,
    )

    # Normalized, deduplicated, safe repo-relative globs only
    assert extracted == (
        "alpha/core.py",
        "beta/**",
        "gamma/sub/*.py",
        "delta/mod.py",
        "epsilon/*.py",
    )
    for item in extracted:
        assert ".." not in item
        assert "\\" not in item
        assert not item.startswith("/")
        assert ":" not in item


# ---------------------------------------------------------------------------
# 5. Falsifiable <10ms Latency Benchmark & Cache Invalidation
# ---------------------------------------------------------------------------


def test_latency_under_10ms_and_cache_invalidation(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    board_dir = ops_dir / "fractalpus_stigmergy"
    repo.mkdir()
    now = time.time()

    _write_jsonl(
        ops_dir / "graveyard.jsonl",
        [
            {
                "record_id": f"scar-{i}",
                "kind": "causal_scar",
                "summary": f"Scar {i} guard against deadlock in cone_{i % 5}",
                "t_valid": "2026-01-01T00:00:00Z",
                "status": "active",
                "owned_globs": [f"cone_{i % 5}/**"],
            }
            for i in range(60)
        ],
    )
    pyramid_path = ops_dir / "research" / "prior_art_pyramid.jsonl"
    _write_jsonl(
        pyramid_path,
        [
            {
                "record_id": f"claim-{i}",
                "kind": "claim",
                "summary": f"Claim {i} design invariant for cone_{i % 5}",
                "t_valid": "2026-01-01T00:00:00Z",
                "globs": [f"cone_{i % 5}/**"],
                "entities": [f"cone_{i % 5}/mod_{i}.py"],
            }
            for i in range(30)
        ],
    )
    board = StigmergicBoard(board_dir=board_dir)
    for i in range(25):
        board.post(
            kind="repel" if i % 2 == 0 else "attract",
            scope=f"cone_{i % 5}/mod_{i}.py",
            summary=f"Pheromone {i} signal for cone_{i % 5}",
            ttl_seconds=3600.0,
            created_at=now,
        )

    # First call warms cache -> cache_hit must be False
    first = inject_cone_memory(
        repo,
        owned_globs=["cone_0/**"],
        ops_dir=ops_dir,
        board_dir=board_dir,
        record_ledger=True,
    )
    assert first.cache_hit is False
    assert first.effective is True

    # Run 25 warm calls WITH record_ledger=True
    wall_samples: list[float] = []
    reported_samples: list[float] = []
    for _ in range(25):
        t0 = time.perf_counter()
        res = inject_cone_memory(
            repo,
            owned_globs=["cone_0/**"],
            ops_dir=ops_dir,
            board_dir=board_dir,
            record_ledger=True,
        )
        wall_samples.append((time.perf_counter() - t0) * 1000.0)
        reported_samples.append(res.elapsed_ms)
        assert res.cache_hit is True

    assert statistics.median(wall_samples) < TARGET_LATENCY_MS
    assert statistics.median(reported_samples) < TARGET_LATENCY_MS

    # Modify source file (size + mtime change) -> cache_hit must flip back to False
    existing_text = pyramid_path.read_text(encoding="utf-8")
    new_row = json.dumps(
        {
            "record_id": "claim-fresh-after-invalidation",
            "kind": "claim",
            "summary": "FRESH_INVALIDATED_CLAIM for cone_0",
            "t_valid": "2026-01-01T00:00:00Z",
            "globs": ["cone_0/**"],
            "entities": ["cone_0/fresh.py"],
        },
        sort_keys=True,
    )
    pyramid_path.write_text(existing_text + new_row + "\n", encoding="utf-8")
    after_update = inject_cone_memory(
        repo,
        owned_globs=["cone_0/**"],
        ops_dir=ops_dir,
        board_dir=board_dir,
        record_ledger=False,
    )
    assert after_update.cache_hit is False
    assert any(h["record_id"] == "claim-fresh-after-invalidation" for h in after_update.ppr_hits)


# ---------------------------------------------------------------------------
# 6. Falsifiable Capability Ledger Test
# ---------------------------------------------------------------------------


def test_capability_ledger_records_invoked_and_effective_linkage(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    ledger_path = ops_dir / "capability_ledger.jsonl"
    repo.mkdir()

    _write_jsonl(
        ops_dir / "research" / "prior_art_pyramid.jsonl",
        [
            {
                "record_id": "ppr-hit",
                "kind": "claim",
                "summary": "LEDGER_HIT_CLAIM alpha invariant",
                "t_valid": "2026-01-01T00:00:00Z",
                "globs": ["alpha/**"],
            }
        ],
    )

    hit_res = inject_cone_memory(
        repo,
        owned_globs=["alpha/**"],
        ops_dir=ops_dir,
        record_ledger=True,
        ledger_path=ledger_path,
    )
    assert hit_res.effective is True
    assert hit_res.ledger_recorded is True

    rows_hit = _read_jsonl(ledger_path)
    invoked_hit = [r for r in rows_hit if r.get("state") == "invoked" and r.get("capability_id") == CAPABILITY_ID]
    effective_hit = [r for r in rows_hit if r.get("state") == "effective" and r.get("capability_id") == CAPABILITY_ID]
    assert len(invoked_hit) > 0
    assert len(effective_hit) > 0
    invoked_ids = {r["event_id"] for r in invoked_hit}
    assert any(r.get("parent_event_id") in invoked_ids for r in effective_hit)

    # Zero-hit cone -> separate ledger must have invoked > 0 and effective == 0
    miss_ledger = ops_dir / "capability_ledger_miss.jsonl"
    miss_res = inject_cone_memory(
        repo,
        owned_globs=["nonexistent_cone/**"],
        ops_dir=ops_dir,
        record_ledger=True,
        ledger_path=miss_ledger,
    )
    assert miss_res.effective is False
    assert miss_res.ledger_recorded is True

    rows_miss = _read_jsonl(miss_ledger)
    invoked_miss = [r for r in rows_miss if r.get("state") == "invoked" and r.get("capability_id") == CAPABILITY_ID]
    effective_miss = [r for r in rows_miss if r.get("state") == "effective" and r.get("capability_id") == CAPABILITY_ID]
    assert len(invoked_miss) > 0
    assert len(effective_miss) == 0


# ---------------------------------------------------------------------------
# 7. Privacy Redaction & Zero Cross-Project Leakage
# ---------------------------------------------------------------------------


def test_privacy_redaction_and_zero_cross_project_leakage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "project_a"
    ops_dir = repo / ".ops"
    board_dir = ops_dir / "fractalpus_stigmergy"
    repo.mkdir()
    now = time.time()

    fake_gh = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
    fake_sk = "sk-" + "test1234567890abcdefghij"
    fake_win_path = "C:\\" + "Users\\" + "alice\\secret\\file.py"
    fake_posix_path = "/ho" + "me/" + "bob/.ssh/id_rsa"

    _write_jsonl(
        ops_dir / "research" / "prior_art_pyramid.jsonl",
        [
            {
                "record_id": "ppr-secret",
                "kind": "claim",
                "summary": f"token {fake_gh} key {fake_sk} win {fake_win_path} posix {fake_posix_path}",
                "t_valid": "2026-01-01T00:00:00Z",
                "globs": ["alpha/**"],
            }
        ],
    )
    board = StigmergicBoard(board_dir=board_dir)
    board.post(
        kind="repel",
        scope="alpha/auth.py",
        summary=f"Avoid leaking {fake_win_path} or {fake_posix_path}",
        ttl_seconds=3600.0,
        created_at=now,
    )

    # Decoy sibling repo, federation dir, and FRACTALPUS_STIGMERGY_DIR
    sibling_ops = tmp_path / "project_b" / ".ops"
    _write_jsonl(
        sibling_ops / "research" / "prior_art_pyramid.jsonl",
        [
            {
                "record_id": "sib-1",
                "kind": "claim",
                "summary": "SIBLING_REPO_SENTINEL must never leak",
                "t_valid": "2026-01-01T00:00:00Z",
                "globs": ["alpha/**"],
            }
        ],
    )
    fake_home = tmp_path / "fake_home"
    fed_dir = fake_home / ".config" / "fractalpus" / "federation"
    _write_jsonl(
        fed_dir / "shared.jsonl",
        [
            {
                "record_id": "fed-1",
                "kind": "claim",
                "summary": "FEDERATION_SENTINEL must never leak",
                "t_valid": "2026-01-01T00:00:00Z",
                "globs": ["alpha/**"],
            }
        ],
    )
    env_board_dir = tmp_path / "env_stigmergy"
    env_board = StigmergicBoard(board_dir=env_board_dir)
    env_board.post(
        kind="repel",
        scope="alpha/auth.py",
        summary="ENV_STIGMERGY_SENTINEL must never leak",
        ttl_seconds=3600.0,
        created_at=now,
    )

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("FRACTALPUS_STIGMERGY_DIR", str(env_board_dir))

    res = inject_cone_memory(
        repo,
        owned_globs=["alpha/**"],
        ops_dir=ops_dir,
        record_ledger=False,
    )

    all_text = " ".join(
        [res.block]
        + [h.get("summary", "") for h in res.ppr_hits]
        + [h.get("summary", "") for h in res.pheromone_hits]
        + [h.get("summary", "") for h in res.scar_hits]
    )
    for forbidden in (
        fake_gh,
        fake_sk,
        fake_win_path,
        fake_posix_path,
        "SIBLING_REPO_SENTINEL",
        "FEDERATION_SENTINEL",
        "ENV_STIGMERGY_SENTINEL",
    ):
        assert forbidden not in all_text, f"Leak detected: {forbidden}"


# ---------------------------------------------------------------------------
# 8. CLI & python -I Isolation
# ---------------------------------------------------------------------------


def test_cli_json_benchmark_and_isolated_import(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    repo.mkdir()

    _write_jsonl(
        ops_dir / "research" / "prior_art_pyramid.jsonl",
        [
            {
                "record_id": "cli-claim",
                "kind": "claim",
                "summary": "CLI_TEST_CLAIM alpha module note",
                "t_valid": "2026-01-01T00:00:00Z",
                "globs": ["alpha/**"],
            }
        ],
    )

    rc = main(["--repo", str(repo), "--glob", "alpha/**", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["effective"] is True
    assert "CLI_TEST_CLAIM" in payload["block"]

    rc_bench = main(["--repo", str(repo), "--glob", "alpha/**", "--benchmark", "5", "--json"])
    assert rc_bench in (0, 1)
    bench = json.loads(capsys.readouterr().out)
    assert bench["iterations"] == 5
    assert "median_ms" in bench
    assert "p95_ms" in bench
    assert bench["target_latency_ms"] == TARGET_LATENCY_MS

    # python -I isolated import check (zero external deps)
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            f"import sys; sys.path.insert(0, {str(REPO_ROOT)!r}); "
            "import fractalpus.memory_cone_injector as m; "
            "print(m.CAPABILITY_ID)",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == CAPABILITY_ID
