"""Genuine behavioral, concurrency, latency, and cross-worktree tests for #2133."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import io
import json
import multiprocessing
from pathlib import Path
import statistics
import subprocess
import time
from contextlib import redirect_stdout

import pytest

from fractalpus.commands import discover_commands
from fractalpus.stigmergic_board import (
    PrivacyViolationError,
    StigmergicBoard,
    resolve_shared_board_dir,
)


def _git(cwd: Path, *args: str) -> None:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}"


def _mp_worker_post(board_dir_str: str, worker_idx: int) -> str:
    board = StigmergicBoard(board_dir=board_dir_str)
    ph = board.post(
        kind="attract",
        scope=f"mp/worker/{worker_idx}",
        summary=f"multiprocess discovery from worker {worker_idx}",
        worktree_id=f"wt-mp-{worker_idx}",
    )
    return ph.pheromone_id


def test_cross_worktree_auto_discovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two real isolated Git worktrees automatically share the exact same live board."""
    monkeypatch.delenv("FRACTALPUS_STIGMERGY_DIR", raising=False)
    repo = tmp_path / "main-repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")

    wt_a = tmp_path / "wt-a"
    wt_b = tmp_path / "wt-b"
    _git(repo, "worktree", "add", "-b", "branch-a", str(wt_a))
    _git(repo, "worktree", "add", "-b", "branch-b", str(wt_b))

    dir_a = resolve_shared_board_dir(repo_path=wt_a)
    dir_b = resolve_shared_board_dir(repo_path=wt_b)
    assert dir_a == dir_b

    board_a = StigmergicBoard(repo_path=wt_a)
    board_b = StigmergicBoard(repo_path=wt_b)

    posted = board_a.post(
        kind="repel",
        scope="fractalpus/commands/gear_cmd.py",
        summary="Flaky fixture when TZ is unset",
        evidence="pytest -q tests/test_gear.py",
        worktree_id="wt-a",
    )

    # Exact, parent, and child prefix recall from sibling worktree B
    recalled_exact = board_b.recall(prefix="fractalpus/commands/gear_cmd.py", kind="repel")
    recalled_parent = board_b.recall(prefix="fractalpus/commands", kind="repel")
    recalled_child = board_b.recall(prefix="fractalpus/commands/gear_cmd.py/sub", kind="repel")

    assert [p.pheromone_id for p in recalled_exact] == [posted.pheromone_id]
    assert [p.pheromone_id for p in recalled_parent] == [posted.pheromone_id]
    assert [p.pheromone_id for p in recalled_child] == [posted.pheromone_id]


def test_30_agent_concurrent_hammer_and_latency(tmp_path: Path) -> None:
    """30 concurrent threads + multi-process writes achieve 100% durability and <5ms median recall."""
    board_dir = tmp_path / "shared-board"
    # Pre-initialize schema once
    StigmergicBoard(board_dir=board_dir)

    num_agents = 30
    writes_per_agent = 4
    kinds = ("repel", "attract", "claim")

    def _agent_task(agent_idx: int) -> tuple[list[str], list[float]]:
        board = StigmergicBoard(board_dir=board_dir)
        ids: list[str] = []
        latencies_ms: list[float] = []
        for j in range(writes_per_agent):
            ph = board.post(
                kind=kinds[(agent_idx + j) % 3],
                scope=f"swarm/lane-{agent_idx % 5}/item-{j}",
                summary=f"agent {agent_idx} discovery {j}",
                author_cid=f"cid-{agent_idx}",
                worktree_id=f"wt-{agent_idx}",
            )
            ids.append(ph.pheromone_id)
            t0 = time.perf_counter()
            hits = board.recall(prefix=f"swarm/lane-{agent_idx % 5}")
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            assert len(hits) >= 1
        return ids, latencies_ms

    all_ids: list[str] = []
    all_latencies: list[float] = []
    with ThreadPoolExecutor(max_workers=num_agents) as pool:
        for ids, lats in pool.map(_agent_task, range(num_agents)):
            all_ids.extend(ids)
            all_latencies.extend(lats)

    board = StigmergicBoard(board_dir=board_dir)
    stored = board.recall(prefix="swarm", min_strength=0.0)
    assert len(all_ids) == num_agents * writes_per_agent
    assert len(stored) == num_agents * writes_per_agent
    assert {p.pheromone_id for p in stored} == set(all_ids)

    # Measure steady-state read latency across 50 prefix recalls
    read_latencies_ms: list[float] = []
    for i in range(50):
        t0 = time.perf_counter()
        res = board.recall(prefix=f"swarm/lane-{i % 5}")
        read_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        assert len(res) == (num_agents // 5) * writes_per_agent

    median_ms = statistics.median(read_latencies_ms)
    assert median_ms < 5.0, f"Expected median recall < 5ms, got {median_ms:.2f}ms"

    # Multi-process write durability check
    ctx = multiprocessing.get_context("spawn")
    with ctx.Pool(processes=4) as mp_pool:
        mp_ids = mp_pool.starmap(_mp_worker_post, [(str(board_dir), i) for i in range(4)])
    mp_stored = board.recall(prefix="mp/worker", min_strength=0.0)
    assert {p.pheromone_id for p in mp_stored} == set(mp_ids)


def test_ttl_fademem_reinforcement_and_supersession(tmp_path: Path) -> None:
    """Verify TTL expiration, FadeMem slower decay on reinforced items, and instant supersession."""
    board = StigmergicBoard(board_dir=tmp_path / "board")
    t0 = 1_700_000_000.0

    unreinforced = board.post(
        kind="attract",
        scope="mem/decay",
        summary="Unreinforced pointer",
        created_at=t0,
        ttl_seconds=3600.0,
    )
    reinforced = board.post(
        kind="attract",
        scope="mem/decay",
        summary="Reinforced pointer",
        created_at=t0,
        ttl_seconds=3600.0,
    )
    short_lived = board.post(
        kind="repel",
        scope="mem/decay",
        summary="Short-lived hazard",
        created_at=t0,
        ttl_seconds=60.0,
    )
    hazard = board.post(
        kind="repel",
        scope="mem/decay",
        summary="Resolved hazard",
        created_at=t0,
        ttl_seconds=3600.0,
    )

    # Reinforce one item 3 times
    for step in range(3):
        updated = board.reinforce(reinforced.pheromone_id, now=t0 + 10.0 * (step + 1))
        assert updated is not None
        reinforced = updated

    t_mid = t0 + 1200.0
    s_un = unreinforced.effective_strength(t_mid)
    s_re = reinforced.effective_strength(t_mid)
    assert s_re > s_un > 0.0

    # Short-lived item is expired at t_mid
    assert short_lived.effective_strength(t_mid) == 0.0
    active_ids = {p.pheromone_id for p in board.recall(prefix="mem/decay", now=t_mid)}
    assert short_lived.pheromone_id not in active_ids
    assert reinforced.pheromone_id in active_ids

    # Supersede hazard -> vanishes immediately
    assert board.supersede(hazard.pheromone_id, new_id="ph-fix-1") is True
    active_after_sup = {p.pheromone_id for p in board.recall(prefix="mem/decay", now=t_mid)}
    assert hazard.pheromone_id not in active_after_sup

    # Sweep prunes both expired and superseded entries
    removed = board.sweep_expired(now=t_mid)
    assert removed == 2


def test_privacy_guard_rejects_secrets_and_raw_images(tmp_path: Path) -> None:
    """Privacy guard blocks bearer tokens, GitHub tokens, and base64 images."""
    board = StigmergicBoard(board_dir=tmp_path / "board")
    with pytest.raises(PrivacyViolationError):
        board.post(kind="repel", scope="sec/test", summary="Bearer abcdefghijklmnop123456")
    with pytest.raises(PrivacyViolationError):
        board.post(
            kind="attract",
            scope="sec/test",
            summary="token leak",
            evidence="ghp_" + "1234567890abcdefghij1234567890",
        )
    with pytest.raises(PrivacyViolationError):
        board.post(
            kind="claim",
            scope="sec/test",
            summary="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk",
        )


def test_digest_deterministic_fallback_without_jev_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """digest_for_agent falls back cleanly when JEV_API_KEY is empty."""
    monkeypatch.setenv("JEV_API_KEY", "")
    board = StigmergicBoard(board_dir=tmp_path / "board")
    board.post(kind="repel", scope="api/github", summary="Rate limit trap")
    board.post(kind="attract", scope="api/github", summary="Use conditional ETag")

    digest = board.digest_for_agent(prefix="api/github", use_jev=True)
    assert digest["digest_mode"] == "deterministic_fallback"
    assert digest["count"] == 2
    assert len(digest["grouped"]["repel"]) == 1
    assert len(digest["grouped"]["attract"]) == 1


def test_cli_stigmergy_autodiscovery_and_roundtrip(tmp_path: Path) -> None:
    """stigmergy_cmd auto-discovers via CommandSpec and runs post/recall/supersede/sweep."""
    commands = discover_commands()
    assert "stigmergic-board" in commands
    spec = commands["stigmergic-board"]
    assert spec.register_parser is not None
    assert spec.handler is not None

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    spec.register_parser(subparsers)

    board_dir = tmp_path / "cli-board"

    def _run_cli(*args: str) -> dict | list:
        parsed = parser.parse_args(["stigmergic-board", *args])
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = spec.handler(parsed)
        assert rc == 0, f"CLI handler returned {rc}: {buf.getvalue()}"
        return json.loads(buf.getvalue())

    posted = _run_cli(
        "post",
        "--kind",
        "claim",
        "--scope",
        "cli/test",
        "--summary",
        "Owned by CLI test",
        "--board-dir",
        str(board_dir),
        "--json",
    )
    assert isinstance(posted, dict)
    pid = posted["pheromone_id"]

    recalled = _run_cli(
        "recall",
        "--prefix",
        "cli",
        "--board-dir",
        str(board_dir),
        "--json",
    )
    assert isinstance(recalled, list)
    assert [item["pheromone_id"] for item in recalled] == [pid]

    sup = _run_cli(
        "supersede",
        "--id",
        pid,
        "--by",
        "ph-replacement",
        "--board-dir",
        str(board_dir),
        "--json",
    )
    assert isinstance(sup, dict) and sup["superseded"] is True

    swept = _run_cli("sweep", "--board-dir", str(board_dir), "--json")
    assert isinstance(swept, dict) and swept["removed"] == 1
