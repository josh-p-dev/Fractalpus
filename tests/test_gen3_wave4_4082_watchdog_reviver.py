"""Behavioral tests for Epic #4082-C / #4164: DiskWorktreeWatchdog & RestartReviver."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from fractalpus.autopilot.disk_worktree_watchdog import (
    DiskWorktreeWatchdog,
)
from fractalpus.autopilot.restart_reviver import (
    RestartReviver,
    RevivalCandidate,
    RoutingDecision,
    UrgentInboxStore,
    UrgentMessage,
    classify_recovery_action,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}"
    return proc


def _init_temp_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "watchdog-test@example.com")
    _git(repo, "config", "user.name", "Watchdog Test")
    (repo / "README.md").write_text("initial\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    return repo


def test_disk_worktree_watchdog_real_git_repo(tmp_path: Path) -> None:
    repo = _init_temp_git_repo(tmp_path)

    # 1. Clean merged stale worktree -> MUST be removed
    wt_clean_merged = tmp_path / "wt-clean-merged"
    _git(repo, "worktree", "add", "-b", "feat/clean-merged", str(wt_clean_merged), "main")

    # 2. Dirty merged worktree -> MUST be skipped/protected
    wt_dirty_merged = tmp_path / "wt-dirty-merged"
    _git(repo, "worktree", "add", "-b", "feat/dirty-merged", str(wt_dirty_merged), "main")
    (wt_dirty_merged / "uncommitted.txt").write_text("wip\n", encoding="utf-8")

    # 3. Unmerged worktree -> MUST be skipped/protected
    wt_unmerged = tmp_path / "wt-unmerged"
    _git(repo, "worktree", "add", "-b", "feat/unmerged", str(wt_unmerged), "main")
    (wt_unmerged / "feature.txt").write_text("new feature\n", encoding="utf-8")
    _git(wt_unmerged, "add", "feature.txt")
    _git(wt_unmerged, "commit", "-m", "unmerged commit")

    # 4. Active-protected merged worktree -> MUST be skipped/protected
    wt_active = tmp_path / "wt-active-merged"
    _git(repo, "worktree", "add", "-b", "feat/active-merged", str(wt_active), "main")

    watchdog = DiskWorktreeWatchdog(
        repo,
        active_worktree_paths=[wt_active],
    )

    headroom = watchdog.check_disk_headroom()
    assert headroom.total_gb > 0
    assert headroom.status in {"green", "warn", "critical"}

    # Dry run reports candidate without mutating git state
    dry_receipt = watchdog.sweep(dry_run=True, base_ref="main")
    assert dry_receipt.dry_run is True
    assert dry_receipt.total_worktrees == 5
    assert len(dry_receipt.stale_merged_candidates) == 1
    assert Path(dry_receipt.stale_merged_candidates[0]).resolve() == wt_clean_merged.resolve()
    assert dry_receipt.reclaimed_count == 0
    assert wt_clean_merged.exists()

    # Live sweep removes ONLY the clean merged stale worktree
    live_receipt = watchdog.sweep(dry_run=False, base_ref="main")
    assert live_receipt.dry_run is False
    assert live_receipt.reclaimed_count == 1
    assert live_receipt.errors == []
    assert not wt_clean_merged.exists()
    assert wt_dirty_merged.exists()
    assert wt_unmerged.exists()
    assert wt_active.exists()

    # Verify protected reasons in receipt
    reasons = set(live_receipt.skipped_protected.values())
    assert "main_worktree" in reasons
    assert "dirty_worktree" in reasons
    assert "unmerged_worktree" in reasons
    assert "active_worktree" in reasons


def test_urgent_inbox_zero_drop_and_idempotency(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    store = UrgentInboxStore(ops_dir)

    m1 = store.enqueue(
        "cid-parent-1",
        "PR #101 ready",
        sender_cid="cid-child-1",
        idempotency_key="pr-101-ready",
    )
    m1_dup = store.enqueue(
        "cid-parent-1",
        "PR #101 ready (duplicate retry)",
        sender_cid="cid-child-1",
        idempotency_key="pr-101-ready",
    )
    assert m1.message_id == m1_dup.message_id

    m2 = store.enqueue("cid-parent-2", "Blocker on #4164", sender_cid="cid-child-2")
    assert len(store.drain_pending()) == 2
    assert [m.message_id for m in store.drain_pending()] == [m1.message_id, m2.message_id]

    # Failing delivery keeps messages durable in pending with incremented attempts
    def failing_deliver(_msg: UrgentMessage) -> bool:
        raise RuntimeError("bus unavailable")

    fail_receipt = store.deliver_pending(failing_deliver)
    assert fail_receipt.attempted == 2
    assert fail_receipt.delivered == 0
    assert fail_receipt.failed == 2
    assert fail_receipt.pending_remaining == 2

    # Reload a fresh UrgentInboxStore instance from disk (simulating process restart)
    reloaded = UrgentInboxStore(ops_dir)
    pending_after_restart = reloaded.drain_pending()
    assert len(pending_after_restart) == 2
    assert all(m.attempts == 1 for m in pending_after_restart)
    assert all("bus unavailable" in (m.last_error or "") for m in pending_after_restart)

    # Succeeding delivery acks and empties pending
    delivered_msgs: list[str] = []

    def ok_deliver(msg: UrgentMessage) -> bool:
        delivered_msgs.append(msg.message_id)
        return True

    ok_receipt = reloaded.deliver_pending(ok_deliver)
    assert ok_receipt.delivered == 2
    assert ok_receipt.failed == 0
    assert ok_receipt.pending_remaining == 0
    assert delivered_msgs == [m1.message_id, m2.message_id]

    # Verify persistence after ack and idempotency against already-acked key
    reloaded_again = UrgentInboxStore(ops_dir)
    assert reloaded_again.drain_pending() == []
    m1_post_ack = reloaded_again.enqueue(
        "cid-parent-1",
        "PR #101 ready",
        idempotency_key="pr-101-ready",
    )
    assert m1_post_ack.message_id == m1.message_id
    assert reloaded_again.drain_pending() == []


def test_ss07_classify_recovery_action_all_five_states() -> None:
    # 1. Completed (DONE.json or MERGED PR) -> retire_completed
    d_done = classify_recovery_action({"has_done_json": True, "pr_number": 10, "pr_state": "OPEN"})
    assert d_done.action == "retire_completed"
    assert d_done.requires_founder_escalation is False

    d_merged = classify_recovery_action({"pr_number": 11, "pr_state": "MERGED"})
    assert d_merged.action == "retire_completed"
    assert d_merged.requires_founder_escalation is False

    # 2. Existing OPEN PR -> resume_existing_pr
    d_open_pr = classify_recovery_action({"pr_number": 12, "pr_state": "OPEN", "worktree_exists": True})
    assert d_open_pr.action == "resume_existing_pr"
    assert d_open_pr.requires_founder_escalation is False

    # 3. Existing worktree with dirty files / in-flight work -> recover_existing_worktree
    d_wt = classify_recovery_action({"worktree_exists": True, "dirty_files": 3})
    assert d_wt.action == "recover_existing_worktree"
    assert d_wt.requires_founder_escalation is False

    # 4. Alive/recent conversation -> nudge_existing_conversation
    d_nudge = classify_recovery_action({"cid": "cid-live-1", "last_heartbeat_age_s": 42.0})
    assert d_nudge.action == "nudge_existing_conversation"
    assert d_nudge.requires_founder_escalation is False

    # 5. No prior artifact/worktree/PR/live cid -> fresh_dispatch
    d_fresh = classify_recovery_action({"cid": "cid-dead", "last_heartbeat_age_s": 9999.0})
    assert d_fresh.action == "fresh_dispatch"
    assert d_fresh.requires_founder_escalation is False


def test_restart_reviver_end_to_end(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True)

    # Shift A: completed (has DONE.json) -> should retire_completed
    shift_a = shifts_dir / "slot_done"
    shift_a.mkdir()
    (shift_a / "card.json").write_text(
        json.dumps({"cid": "cid-a", "slot": "slot_done", "status": "active"}),
        encoding="utf-8",
    )
    (shift_a / "DONE.json").write_text(json.dumps({"status": "ok"}), encoding="utf-8")

    # Shift B: open PR -> should resume_existing_pr
    shift_b = shifts_dir / "slot_open_pr"
    shift_b.mkdir()
    (shift_b / "card.json").write_text(
        json.dumps(
            {
                "cid": "cid-b",
                "slot": "slot_open_pr",
                "status": "active",
                "pr_number": 4164,
                "pr_state": "OPEN",
            }
        ),
        encoding="utf-8",
    )

    # Shift C: archived -> should be ignored
    shift_c = shifts_dir / "slot_archived"
    shift_c.mkdir()
    (shift_c / "card.json").write_text(
        json.dumps({"cid": "cid-c", "slot": "slot_archived", "status": "archived"}),
        encoding="utf-8",
    )

    reviver = RestartReviver(ops_dir)
    reviver.inbox.enqueue("cid-parent", "Wake up after restart", idempotency_key="wake-1")

    # Dry run does not deliver or write ledger
    dry = reviver.revive(dry_run=True)
    assert dry.scanned_shifts == 2
    assert dry.inbox_delivery.pending_remaining == 1
    assert not reviver.ledger_path.exists()

    # Live run delivers inbox, retires completed, revives open PR, and writes atomic ledger
    revived_calls: list[tuple[str, str]] = []

    def on_revive(candidate: RevivalCandidate, decision: RoutingDecision) -> None:
        revived_calls.append((candidate.slot, decision.action))

    live = reviver.revive(
        deliver_fn=lambda _msg: True,
        revive_fn=on_revive,
        dry_run=False,
    )
    assert live.scanned_shifts == 2
    assert live.inbox_delivery.delivered == 1
    assert live.inbox_delivery.pending_remaining == 0
    assert live.retired_slots == ["slot_done"]
    assert live.revived_slots == ["slot_open_pr"]
    assert revived_calls == [("slot_open_pr", "resume_existing_pr")]
    assert live.errors == []
    assert reviver.ledger_path.exists()

    persisted = json.loads(reviver.ledger_path.read_text(encoding="utf-8"))
    assert persisted["revived_slots"] == ["slot_open_pr"]
    assert persisted["retired_slots"] == ["slot_done"]
