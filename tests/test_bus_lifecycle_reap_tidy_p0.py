"""P0 tests for TX-2 (#6715): orphan reaper protection, dual wakeup, cascade retire, smart tidy."""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import time
from types import SimpleNamespace
from typing import Any

from fractalpus.bus import reap_orphans, tidy
from fractalpus.bus.retire_cells import cli_register, cmd_retire_modes


def _write_card(shifts_dir: pathlib.Path, filename: str, card: dict[str, Any]) -> pathlib.Path:
    shifts_dir.mkdir(parents=True, exist_ok=True)
    path = shifts_dir / filename
    path.write_text(json.dumps(card, indent=2), encoding="utf-8")
    return path


class _FakeOrgBus:
    def __init__(self, convs: dict[str, dict[str, Any]] | None = None) -> None:
        self.convs: dict[str, dict[str, Any]] = convs or {}
        self.pin_calls: list[tuple[str, bool, bool]] = []
        self.sent_messages: list[tuple[str, str]] = []
        self.cs_calls: list[tuple[str, dict[str, Any]]] = []
        self.retire_calls: list[dict[str, Any]] = []
        self.pcp_engine = SimpleNamespace(
            resolve_shifts_dir=lambda ws_root, explicit_shifts_dir=None: pathlib.Path(
                explicit_shifts_dir or (pathlib.Path(ws_root) / ".ops" / "shifts")
            )
        )

    def _resolve_shifts_dirs(self, *, shifts_dir: str = "", repo_root: str = "") -> list[pathlib.Path]:
        if shifts_dir:
            return [pathlib.Path(shifts_dir)]
        return [pathlib.Path(repo_root) / ".ops" / "shifts"]

    def _apply_conversation_pin(self, cid: str, *, pinned: bool = False, archived: bool = False) -> None:
        self.pin_calls.append((cid, pinned, archived))

    def send_message(self, recipient: str, message: str) -> None:
        self.sent_messages.append((recipient, message))

    def call_cs(self, method: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        del kwargs
        self.cs_calls.append((method, payload))
        if method == "ListConversations":
            return {"conversations": list(self.convs.values())}
        if method == "GetConversation":
            cid = str(payload.get("conversationId") or "")
            return {"conversation": self.convs.get(cid, {})}
        if method == "UpdateConversation":
            cid = str(payload.get("conversationId") or "")
            if cid in self.convs:
                ann = self.convs[cid].setdefault("annotations", {})
                ann.update(payload.get("annotations") or {})
            return {"ok": True}
        return {"ok": True}

    def get_conv_state(self, cid: str) -> str:
        c = self.convs.get(cid, {})
        st = c.get("state") or {}
        return str(st.get("runState") or "IDLE")

    def _stamp_retired_shift_cards(self, cid: str, **kwargs: Any) -> list[str]:
        del cid, kwargs
        return []

    def _load_shift_cards_map(self, shifts_dir: pathlib.Path, *, repo_root: pathlib.Path | None = None) -> dict[str, dict[str, Any]]:
        del repo_root
        out: dict[str, dict[str, Any]] = {}
        if shifts_dir.is_dir():
            for p in shifts_dir.glob("*.json"):
                data = json.loads(p.read_text(encoding="utf-8"))
                cid = str(data.get("conversation_id") or "")
                if cid:
                    out[cid] = data
        return out

    def _is_retired_card(self, card: dict[str, Any]) -> bool:
        return bool(card.get("retired") or card.get("archived"))

    def _warn_non_uuid_cid(self, cid: str, *, context: str = "") -> None:
        del cid, context

    def _make_stigmergic_bridge(self, ops_dir: pathlib.Path, *, use_jev: bool = True) -> None:
        del ops_dir, use_jev
        return None

    def _best_effort_reap_orphans(self, **kwargs: Any) -> None:
        del kwargs

    def retire_conversation_tree(self, target_cid: str, **kwargs: Any) -> dict[str, Any]:
        self.retire_calls.append({"target_cid": target_cid, **kwargs})
        return {"ok": True, "retired": target_cid, "retired_descendants": []}


def test_antireap_protects_idle_l3_with_live_background_task(tmp_path: pathlib.Path) -> None:
    now_ts = time.time()
    shifts_dir = tmp_path / ".ops" / "shifts"
    card = {
        "conversation_id": "l3-live-task",
        "level": "L3",
        "slot": "builder-1",
        "retired": True,
        "background_tasks": [{"id": "t1", "status": "RUNNING"}],
    }
    card_path = _write_card(shifts_dir, "l3-live-task.json", card)
    reason = reap_orphans._evaluate_antireap(
        card,
        live_state="IDLE",
        has_done=False,
        card_path=card_path,
        rebound_epochs={},
        now_ts=now_ts,
        dirs=[shifts_dir],
        repo_root=str(tmp_path),
    )
    assert reason == "live_background_task"


def test_antireap_protects_idle_l3_with_live_pid_log_and_lease(tmp_path: pathlib.Path) -> None:
    now_ts = time.time()
    shifts_dir = tmp_path / ".ops" / "shifts"
    log_file = tmp_path / "task.log"
    log_file.write_text("running...\n", encoding="utf-8")

    leases_dir = tmp_path / ".ops" / "leases"
    leases_dir.mkdir(parents=True)
    (leases_dir / "gpu.json").write_text(
        json.dumps({"owner_cid": "l3-lease", "expires_epoch": now_ts + 300}),
        encoding="utf-8",
    )

    assert reap_orphans._has_live_background_task(
        {"conversation_id": "l3-pid", "pid": os.getpid()},
        now_ts=now_ts,
    ) == "live_task_pid"
    assert reap_orphans._has_live_background_task(
        {"conversation_id": "l3-log", "active_log": str(log_file)},
        now_ts=now_ts,
    ) == "active_task_log"
    assert reap_orphans._has_live_background_task(
        {"conversation_id": "l3-lease"},
        dirs=[shifts_dir],
        repo_root=str(tmp_path),
        now_ts=now_ts,
    ) == "active_hardware_lease"


def test_unexpected_reap_notifies_both_l1_and_l0_and_releases_leases(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    leases_dir = tmp_path / ".ops" / "leases"
    leases_dir.mkdir(parents=True)
    lease_file = leases_dir / "browser.json"
    lease_file.write_text(
        json.dumps({"owner_cid": "l3-orphan", "resource": "browser"}),
        encoding="utf-8",
    )
    released = reap_orphans._release_stuck_leases(
        "l3-orphan",
        repo_root=str(tmp_path),
        dirs=[shifts_dir],
    )
    assert released == [str(lease_file)]
    assert not lease_file.exists()

    bus = _FakeOrgBus()
    cards = {
        "l0-shift": {"conversation_id": "l0-shift", "level": "L0", "status": "active"},
        "l1-domain": {"conversation_id": "l1-domain", "level": "L1", "parent_conversation_id": "l0-shift", "status": "active"},
        "l3-orphan": {
            "conversation_id": "l3-orphan",
            "level": "L3",
            "slot": "tx2-builder",
            "parent_conversation_id": "l1-domain",
            "retired": True,
        },
    }
    notified = reap_orphans._notify_child_reaped_unexpectedly(
        cards["l3-orphan"],
        reason="parent_retired",
        cards_by_cid=cards,
        released_leases=released,
        org_bus=bus,
    )
    assert set(notified) == {"l1-domain", "l0-shift"}
    assert len(bus.sent_messages) == 2
    for _, msg in bus.sent_messages:
        assert "[CHILD_REAPED_UNEXPECTEDLY]" in msg
        assert "l3-orphan" in msg
        assert "DONE.json" in msg


def test_bus_retire_cascades_by_default_and_respects_no_recursive(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    _write_card(shifts_dir, "l1.json", {"conversation_id": "l1-root", "level": "L1", "status": "active"})
    _write_card(
        shifts_dir,
        "l2.json",
        {"conversation_id": "l2-child", "level": "L2", "parent_conversation_id": "l1-root", "status": "active"},
    )
    _write_card(
        shifts_dir,
        "l3.json",
        {"conversation_id": "l3-grandchild", "level": "L3", "parent_conversation_id": "l2-child", "status": "active"},
    )
    convs = {
        "l1-root": {"conversationId": "l1-root", "state": {"runState": "IDLE"}, "annotations": {"title": "[L1] Root"}},
        "l2-child": {"conversationId": "l2-child", "state": {"runState": "IDLE"}, "annotations": {"title": "[L2] Child"}},
        "l3-grandchild": {"conversationId": "l3-grandchild", "state": {"runState": "IDLE"}, "annotations": {"title": "[L3] Grand"}},
    }

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers()
    cli_register.register_retire_commands(sub, cmd_retire_fn=lambda a: 0, cmd_prune_cards_fn=lambda a: 0)

    # Default (no flag) => recursive=True cascades to L2 & L3
    bus_default = _FakeOrgBus(convs={k: json.loads(json.dumps(v)) for k, v in convs.items()})
    args_default = parser.parse_args(["retire", "--cid", "l1-root", "--repo-root", str(tmp_path), "--shifts-dir", str(shifts_dir), "--no-reap-orphans", "--no-worktree-cleanup"])
    assert args_default.recursive is None
    rc = cmd_retire_modes.run_cmd_retire(args_default, resolve_org_bus_fn=lambda: bus_default, run_post_retire_hooks_fn=lambda **kw: {"ok": True})
    assert rc == 0
    assert bus_default.retire_calls[0]["recursive"] is True
    archived_cids = {p.get("conversationId") for m, p in bus_default.cs_calls if m == "UpdateConversation"}
    assert {"l2-child", "l3-grandchild"} <= archived_cids

    # --no-recursive => recursive=False does NOT cascade
    bus_norec = _FakeOrgBus(convs={k: json.loads(json.dumps(v)) for k, v in convs.items()})
    args_norec = parser.parse_args(["retire", "--cid", "l1-root", "--no-recursive", "--repo-root", str(tmp_path), "--shifts-dir", str(shifts_dir), "--no-reap-orphans", "--no-worktree-cleanup"])
    assert args_norec.recursive is False
    rc2 = cmd_retire_modes.run_cmd_retire(args_norec, resolve_org_bus_fn=lambda: bus_norec, run_post_retire_hooks_fn=lambda **kw: {"ok": True})
    assert rc2 == 0
    assert bus_norec.retire_calls[0]["recursive"] is False
    archived_norec = {p.get("conversationId") for m, p in bus_norec.cs_calls if m == "UpdateConversation"}
    assert archived_norec == set()


def test_smart_tidy_catches_parent_archived_pr_merged_and_vanished_card(tmp_path: pathlib.Path) -> None:
    repo_root = str(tmp_path)
    ws_norm = reap_orphans._normalize_ws_path(repo_root)
    log_dir = tmp_path / ".ops" / "autopilot"
    log_dir.mkdir(parents=True)
    (log_dir / "merge_train_v2.jsonl").write_text(
        json.dumps({"merged_prs": [6715]}) + "\n",
        encoding="utf-8",
    )
    merged_prs = tidy._load_merged_pr_numbers(repo_root)
    assert 6715 in merged_prs

    base_kw: dict[str, Any] = {
        "current_cid": "self-cid",
        "target_ws_norm": ws_norm,
        "project_id": tmp_path.name,
        "protected_levels": frozenset({"l0", "l1"}),
        "retired_cards_by_cid": {},
        "archived_conv_cids": {"parent-arch"},
        "ledger_cids": set(),
        "merged_prs": merged_prs,
    }

    # 1. Parent archived
    ok1, r1 = tidy._classify_retired_bus_orphan(
        {"workspaceRoot": repo_root, "parentConversationId": "parent-arch"},
        {"title": "[L3] Child", "tags": ["l3"], "archived": False, "pinned": False, "run_state": "IDLE"},
        cid="c-parent-arch",
        active_cards_by_cid={"c-parent-arch": {"conversation_id": "c-parent-arch", "level": "L3", "parent_conversation_id": "parent-arch"}},
        **base_kw,
    )
    assert ok1 is True and r1 == "orphaned_bus_child_parent_retired"

    # 2. Linked PR merged
    ok2, r2 = tidy._classify_retired_bus_orphan(
        {"workspaceRoot": repo_root},
        {"title": "[L3] PR #6715", "tags": ["l3"], "archived": False, "pinned": False, "run_state": "IDLE"},
        cid="c-pr-merged",
        active_cards_by_cid={"c-pr-merged": {"conversation_id": "c-pr-merged", "level": "L3", "pr_number": 6715}},
        **base_kw,
    )
    assert ok2 is True and r2 == "linked_pr_merged"

    # 3. Shift card vanished
    ok3, r3 = tidy._classify_retired_bus_orphan(
        {"workspaceRoot": repo_root},
        {"title": "[L3] Vanished", "tags": ["bus"], "archived": False, "pinned": False, "run_state": "IDLE"},
        cid="c-vanished",
        active_cards_by_cid={},
        **base_kw,
    )
    assert ok3 is True and r3 == "shift_card_vanished"
