"""Behavioral hardening tests for bus directory atomicity and SessionPool hygiene (#6373)."""

from __future__ import annotations

import json
import pathlib
import subprocess
import threading

import pytest

from fractalpus.bus.directory import (
    FORWARDING_ALIASES_FILENAME,
    list_bus_directory,
    load_forwarding_aliases,
    register_forwarding_alias,
    resolve_forwarding_alias,
)
from fractalpus.bus.session_pool import SessionPool


def _init_git_repo(repo_dir: pathlib.Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(repo_dir)], check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "config", "user.email", "test@example.com"],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "-C", str(repo_dir), "config", "user.name", "Test User"],
        check=True,
        capture_output=True,
        text=True,
    )
    (repo_dir / "README.md").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "README.md"], check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "commit", "-m", "init"],
        check=True,
        capture_output=True,
        text=True,
    )


def test_register_forwarding_alias_concurrent_writers_no_lost_updates(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    total = 24
    errors: list[Exception] = []
    barrier = threading.Barrier(total)

    def _worker(idx: int) -> None:
        try:
            barrier.wait(timeout=5.0)
            register_forwarding_alias(shifts_dir, f"old-{idx}", f"new-{idx}")
        except (OSError, ValueError, threading.BrokenBarrierError) as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(total)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert not errors
    aliases = load_forwarding_aliases(shifts_dir, strict=True)
    assert len(aliases) == total
    for i in range(total):
        assert aliases[f"old-{i}"] == f"new-{i}"


def test_register_forwarding_alias_fails_closed_on_corrupt_json(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    alias_path = shifts_dir / FORWARDING_ALIASES_FILENAME
    corrupt_payload = "{not valid json"
    alias_path.write_text(corrupt_payload, encoding="utf-8")

    # Backward-compatible default read returns {}
    assert load_forwarding_aliases(shifts_dir) == {}
    # Strict read fails closed
    with pytest.raises(ValueError, match="Corrupt forwarding aliases file"):
        load_forwarding_aliases(shifts_dir, strict=True)
    # Write path must fail closed and preserve the corrupt file for forensic inspection
    with pytest.raises(ValueError, match="Corrupt forwarding aliases file"):
        register_forwarding_alias(shifts_dir, "cid-a", "cid-b")
    assert alias_path.read_text(encoding="utf-8") == corrupt_payload


def test_register_forwarding_alias_fails_closed_on_non_object_json(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    alias_path = shifts_dir / FORWARDING_ALIASES_FILENAME
    alias_path.write_text(json.dumps(["unexpected", "list"]), encoding="utf-8")

    assert load_forwarding_aliases(shifts_dir) == {}
    with pytest.raises(ValueError, match="must contain a JSON object"):
        register_forwarding_alias(shifts_dir, "cid-a", "cid-b")


def test_register_forwarding_alias_rejects_invalid_inputs(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / "shifts"
    with pytest.raises(ValueError):
        register_forwarding_alias(shifts_dir, "", "cid-b")
    with pytest.raises(ValueError):
        register_forwarding_alias(shifts_dir, "   ", "cid-b")
    with pytest.raises(ValueError):
        register_forwarding_alias(shifts_dir, "cid-a", "cid-a")


def test_resolve_forwarding_alias_handles_chain_and_cycle(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / "shifts"
    register_forwarding_alias(shifts_dir, "c1", "c2")
    register_forwarding_alias(shifts_dir, "c2", "c3")
    assert resolve_forwarding_alias(shifts_dir, "c1") == "c3"

    # Introduce a cycle c3 -> c1 and ensure traversal terminates cleanly
    register_forwarding_alias(shifts_dir, "c3", "c1")
    resolved = resolve_forwarding_alias(shifts_dir, "c1")
    assert resolved in {"c1", "c2", "c3"}


def test_list_bus_directory_filters_non_cards(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    (shifts_dir / "slot-a.json").write_text("{}", encoding="utf-8")
    (shifts_dir / "DONE.json").write_text("{}", encoding="utf-8")
    (shifts_dir / ".hidden.json").write_text("{}", encoding="utf-8")
    (shifts_dir / "slot-a.staleness.json").write_text("{}", encoding="utf-8")

    result = list_bus_directory(shifts_dir, binary_path=tmp_path / "missing-binary")
    assert result["ok"] is True
    assert result["entries"] == ["slot-a.json"]
    assert result["count"] == 1


def test_session_pool_claim_after_shutdown_fails_closed(tmp_path: pathlib.Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    pool = SessionPool(repo_root=repo, pool_root=tmp_path / "pool", target_warm_size=0)
    pool.shutdown()
    # Idempotent shutdown
    pool.shutdown()

    with pytest.raises(RuntimeError, match="shut down"):
        pool.claim_warm_slot("late-claim")


def test_session_pool_evicts_stale_warm_worktree_before_claim(tmp_path: pathlib.Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    released: list[str] = []
    pool = SessionPool(
        repo_root=repo,
        pool_root=tmp_path / "pool",
        target_warm_size=0,
        shell_releaser=released.append,
    )
    try:
        stale_dir = tmp_path / "pool" / "wt-stale-missing"
        pool._warm_worktrees.append(str(stale_dir))
        slot = pool.claim_warm_slot("fresh-slot")
        try:
            assert slot.worktree_pool_hit is False
            assert pathlib.Path(slot.worktree_path).is_dir()
            assert (pathlib.Path(slot.worktree_path) / ".git").exists()
        finally:
            pool.release_slot(worktree_path=slot.worktree_path, conversation_id=slot.conversation_id)
        assert slot.conversation_id in released
    finally:
        pool.shutdown()


def test_session_pool_releases_popped_shell_if_worktree_create_fails(tmp_path: pathlib.Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    released: list[str] = []
    pool = SessionPool(
        repo_root=repo,
        pool_root=tmp_path / "pool",
        target_warm_size=0,
        shell_releaser=released.append,
    )
    pool._idle_shells.append("shell-prewarmed-1")

    def _boom() -> str:
        raise RuntimeError("disk full")

    pool._create_warm_worktree = _boom  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="disk full"):
        pool.claim_warm_slot("fail-wt")

    assert "shell-prewarmed-1" in released
    assert pool.status()["active_claims"] == 0
    pool.shutdown()


def test_session_pool_releases_worktree_if_shell_factory_fails(tmp_path: pathlib.Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    def _bad_shell() -> str:
        raise RuntimeError("shell unavailable")

    pool = SessionPool(
        repo_root=repo,
        pool_root=tmp_path / "pool",
        target_warm_size=0,
        shell_factory=_bad_shell,
    )
    with pytest.raises(RuntimeError, match="shell unavailable"):
        pool.claim_warm_slot("fail-shell")

    assert pool.status()["active_claims"] == 0
    pool.shutdown()
