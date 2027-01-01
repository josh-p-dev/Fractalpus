"""Behavioral tests for #8098: daemon-preserving retire, ledger normalization, and NTFS junction guard."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from unittest.mock import patch

from fractalpus.bus import retire as retire_mod
from fractalpus.feedback import collector
from fractalpus.worktree_ops import (
    guard_worktree_smartscripts_junction,
    is_smartscripts_junction,
    remove_worktree_safe,
)


def test_retire_preserves_daemons_by_default() -> None:
    args = argparse.Namespace(reap_orphans=True)
    policy = retire_mod.apply_daemon_preservation_policy(args)
    assert policy["preserve_daemons"] is True
    assert policy["kill_owned_pids"] is False
    assert policy["reap_orphans_effective"] is False
    assert policy["reason"] == "preserved_default"
    assert args.reap_orphans is False
    assert args.daemon_preservation == policy


def test_retire_kill_owned_pids_opt_in_enables_reap() -> None:
    args = argparse.Namespace(preserve_daemons=True, kill_owned_pids=True, reap_orphans=True)
    policy = retire_mod.apply_daemon_preservation_policy(args)
    assert policy["preserve_daemons"] is True
    assert policy["kill_owned_pids"] is True
    assert policy["reap_orphans_effective"] is True
    assert policy["reason"] == "kill_owned_pids_opt_in"
    assert args.reap_orphans is True


def test_retire_explicit_no_reap_wins_over_kill_owned_pids() -> None:
    args = argparse.Namespace(
        preserve_daemons=False,
        kill_owned_pids=True,
        no_reap_orphans=True,
        reap_orphans=False,
    )
    policy = retire_mod.apply_daemon_preservation_policy(args)
    assert policy["reap_orphans_effective"] is False
    assert policy["reason"] == "explicitly_disabled"


def test_register_retire_commands_exposes_daemon_flags() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    retire_mod.register_retire_commands(sub)
    parsed_default = parser.parse_args(["retire", "cid-1"])
    assert parsed_default.preserve_daemons is True
    assert parsed_default.kill_owned_pids is False

    parsed_opt_in = parser.parse_args(["retire", "cid-1", "--kill-owned-pids", "--no-preserve-daemons"])
    assert parsed_opt_in.preserve_daemons is False
    assert parsed_opt_in.kill_owned_pids is True


def test_capability_ledger_normalizes_aliases_and_utf8_bom(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    ledger = ops_dir / "capability_ledger.jsonl"
    rows = [
        {"capability_id": "cap_a", "outcome": "effective", "tokens_saved": 100},
        {"capability": "cap_b", "status": "success", "tokens_saved_est": 50},
        {"name": "cap_c", "status": "invoked", "est_tokens_saved": 25},
    ]
    raw = "\n".join(json.dumps(r) for r in rows) + "\n"
    ledger.write_text(raw, encoding="utf-8-sig")

    summary = collector._read_capability_ledger_summary(ops_dir)
    assert summary["present"] is True
    assert summary["entries_count"] == 3
    assert summary["effective"] == 2
    assert summary["invoked"] == 1
    assert summary["tokens_saved"] == 175


def test_normalize_capability_ledger_entry_fields() -> None:
    e1 = collector.normalize_capability_ledger_entry({"capability": "x", "status": "OK"})
    assert e1["capability_id"] == "x"
    assert e1["outcome"] == "ok"

    e2 = collector.normalize_capability_ledger_entry({"name": "y", "outcome": "Invoked"})
    assert e2["capability_id"] == "y"
    assert e2["outcome"] == "invoked"


def test_smartscripts_count_aligned_between_runtime_and_ops(tmp_path: Path) -> None:
    ss_dir = tmp_path / ".ops" / "smartscripts"
    ss_dir.mkdir(parents=True)
    (ss_dir / "alpha.py").write_text("print('ok')\n", encoding="utf-8")
    (ss_dir / "beta.json").write_text("{}\n", encoding="utf-8")

    runtime_meta = collector.collect_runtime_metadata(tmp_path)
    ops_signals = collector.collect_ops_signals(tmp_path)
    shared = collector.count_smartscripts(tmp_path)

    assert runtime_meta["smartscripts_count"] == shared
    assert ops_signals["smartscripts_count"] == shared
    assert shared >= 2


def test_worktree_smartscripts_junction_guard_refuses_without_unlink(tmp_path: Path) -> None:
    wt = tmp_path / "wt"
    (wt / ".ops").mkdir(parents=True)
    junction = wt / ".ops" / "smartscripts"
    junction.mkdir()

    def fake_reparse(path: str | Path) -> bool:
        return Path(path) == junction

    with patch("fractalpus.worktree_ops._is_reparse_or_symlink", side_effect=fake_reparse):
        assert is_smartscripts_junction(wt) is True
        res = guard_worktree_smartscripts_junction(wt, unlink=False)
        assert res["safe"] is False
        assert res["is_junction"] is True
        assert res["unlinked"] is False
        assert "junction" in res["reason"].lower()

        rm = remove_worktree_safe(wt, repo=tmp_path, dry_run=True)
        assert rm["ok"] is False
        assert rm["reason_code"] == "smartscripts_junction"


def test_worktree_smartscripts_junction_guard_unlinks_safely_with_rmdir(tmp_path: Path) -> None:
    target_store = tmp_path / "primary_smartscripts"
    target_store.mkdir()
    sentinel = target_store / "keep.txt"
    sentinel.write_text("do not delete", encoding="utf-8")

    wt = tmp_path / "wt"
    (wt / ".ops").mkdir(parents=True)
    junction = wt / ".ops" / "smartscripts"
    junction.mkdir()

    rmdir_calls: list[str] = []
    real_rmdir = os.rmdir

    def track_rmdir(path: str | os.PathLike[str]) -> None:
        rmdir_calls.append(os.fspath(path))
        real_rmdir(path)

    def fake_reparse(path: str | Path) -> bool:
        return Path(path) == junction and junction.exists()

    with (
        patch("fractalpus.worktree_ops._is_reparse_or_symlink", side_effect=fake_reparse),
        patch("fractalpus.worktree_ops.os.rmdir", side_effect=track_rmdir),
    ):
        res = guard_worktree_smartscripts_junction(wt, unlink=True)
        assert res["safe"] is True
        assert res["is_junction"] is True
        assert res["unlinked"] is True
        assert res["reason"] == "junction_unlinked_safely"
        assert rmdir_calls == [os.fspath(junction)]
        assert sentinel.is_file()
