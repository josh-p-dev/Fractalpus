"""Behavioral tests for Issue #5550: retired bus orphan sweeper & recursive L2->L3 retire."""
from __future__ import annotations

import argparse
import json
import pathlib
from typing import Any

import pytest

from fractalpus import config_loader
from fractalpus.autopilot.daemon_supervisor import AutopilotDaemonSupervisor
from fractalpus.bus.retire_cells.cmd_retire_modes import run_cmd_retire
from fractalpus.bus.tidy import reap_retired_bus_orphans, tidy_bus_sidebar


def _init_repo(tmp_path: pathlib.Path) -> str:
    (tmp_path / ".git").mkdir(exist_ok=True)
    ops = tmp_path / ".ops"
    (ops / "shifts" / "active").mkdir(parents=True, exist_ok=True)
    (ops / "shifts" / "retired").mkdir(parents=True, exist_ok=True)
    (ops / "shifts" / "archive").mkdir(parents=True, exist_ok=True)
    (ops / "fractalpus.json").write_text(
        json.dumps({"project_id": tmp_path.name, "antigravity_project_id": tmp_path.name}),
        encoding="utf-8",
    )
    cfg = config_loader.load_config(tmp_path)
    return str(cfg.get("antigravity_project_id") or cfg.get("project_id") or "").strip() or tmp_path.name


def _make_conv(
    cid: str,
    *,
    title: str = "",
    summary: str = "",
    pinned: bool = False,
    starred: bool = False,
    archived: bool = False,
    run_state: str = "RUN_STATE_IDLE",
    project_id: str = "Fractalpus",
    tags: list[str] | None = None,
    parent_cid: str = "",
) -> dict[str, Any]:
    ann: dict[str, Any] = {
        "title": title,
        "pinned": pinned,
        "starred": starred,
        "archived": archived,
    }
    if tags is not None:
        ann["tags"] = tags
    state: dict[str, Any] = {
        "summary": summary,
        "runState": run_state,
    }
    meta: dict[str, Any] = {"projectId": project_id}
    if parent_cid:
        meta["parentConversationId"] = parent_cid
    return {
        "conversationId": cid,
        "annotations": ann,
        "state": state,
        "metadata": meta,
    }


class _FakeOrgBus:
    def __init__(self, convs: list[dict[str, Any]]) -> None:
        self._convs = convs
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def call_cs(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((method, dict(payload)))
        if method == "ListConversations":
            include_archived = bool(payload.get("includeArchived", True))
            if include_archived:
                return {"conversations": list(self._convs)}
            return {
                "conversations": [
                    c for c in self._convs
                    if not (c.get("annotations", {}).get("archived") or c.get("archived"))
                ]
            }
        if method == "UpdateConversation":
            cid = payload.get("conversationId")
            ann = payload.get("annotations") or {}
            for c in self._convs:
                if c.get("conversationId") == cid:
                    c.setdefault("annotations", {}).update(ann)
            return {"ok": True}
        return {}


def test_reap_retired_bus_orphans_archives_titled_retired_and_orphaned_bus_convs(
    tmp_path: pathlib.Path,
) -> None:
    proj = _init_repo(tmp_path)
    shifts_dir = tmp_path / ".ops" / "shifts"

    # 1. Retired card in .ops/shifts/retired/
    (shifts_dir / "retired" / "l3-retired-1.json").write_text(
        json.dumps({"conversation_id": "l3-retired-1", "level": "L3", "retired": True}),
        encoding="utf-8",
    )
    # 2. Archived card in .ops/shifts/archive/
    (shifts_dir / "archive" / "sniper-arch-2.json").write_text(
        json.dumps({"conversation_id": "sniper-arch-2", "level": "L2", "archived": True}),
        encoding="utf-8",
    )
    # 3. Active child whose parent is retired/archived
    (shifts_dir / "retired" / "parent-l2-retired.json").write_text(
        json.dumps({"conversation_id": "parent-l2-retired", "level": "L2", "retired": True}),
        encoding="utf-8",
    )
    (shifts_dir / "active" / "child-l3-orphan.json").write_text(
        json.dumps({
            "conversation_id": "child-l3-orphan",
            "level": "L3",
            "parent_cid": "parent-l2-retired",
            "active": True,
        }),
        encoding="utf-8",
    )

    convs = [
        _make_conv("l3-retired-1", title="[L3] Builder Task 1", summary="Done", project_id=proj),
        _make_conv("sniper-arch-2", title="[L2] Sniper Task 2", summary="Merged", project_id=proj),
        _make_conv(
            "tagged-orphan-3",
            title="Titled L3 without card",
            summary="Finished",
            project_id=proj,
            tags=["l3", "sniper"],
        ),
        _make_conv(
            "child-l3-orphan",
            title="[L3] Child of retired L2",
            summary="Idle child",
            project_id=proj,
        ),
        _make_conv(
            "parent-l2-retired",
            title="[SHIFT-ENDED] [L2] Parent",
            archived=True,
            project_id=proj,
        ),
    ]
    bus = _FakeOrgBus(convs)

    res = reap_retired_bus_orphans(
        repo_root=str(tmp_path),
        shifts_dir=str(shifts_dir),
        project_id=proj,
        dry_run=False,
        current_conversation_id="self-cid",
        org_bus_mod=bus,
    )

    assert res["ok"] is True
    archived_cids = {r["conversation_id"] for r in res["archived"]}
    assert archived_cids == {"l3-retired-1", "sniper-arch-2", "tagged-orphan-3", "child-l3-orphan"}

    # Verify UpdateConversation was called with archived=True, pinned=False
    updated_cids = {
        payload["conversationId"]: payload["annotations"]
        for method, payload in bus.calls
        if method == "UpdateConversation"
    }
    for cid in archived_cids:
        assert updated_cids[cid]["archived"] is True
        assert updated_cids[cid]["pinned"] is False


def test_reap_retired_bus_orphans_preserves_human_and_protected_conversations(
    tmp_path: pathlib.Path,
) -> None:
    proj = _init_repo(tmp_path)
    shifts_dir = tmp_path / ".ops" / "shifts"

    # Active live shift
    (shifts_dir / "active" / "active-l3.json").write_text(
        json.dumps({"conversation_id": "active-l3", "level": "L3", "active": True}),
        encoding="utf-8",
    )
    # Retired card for pinned / starred / running / self / foreign tests
    for cid in ("pinned-l3", "starred-l3", "running-l3", "self-cid"):
        (shifts_dir / "retired" / f"{cid}.json").write_text(
            json.dumps({"conversation_id": cid, "level": "L3", "retired": True}),
            encoding="utf-8",
        )

    convs = [
        # Human chat whose title mentions [L3] and sniper, but NO bus card/tags/ledger
        _make_conv(
            "human-chat-1",
            title="Discussing [L3] sniper architecture with team",
            summary="Human notes",
            project_id=proj,
        ),
        _make_conv("active-l3", title="[L3] Active work", project_id=proj, tags=["l3"]),
        _make_conv("pinned-l3", title="[L3] Pinned", pinned=True, project_id=proj, tags=["l3"]),
        _make_conv("starred-l3", title="[L3] Starred", starred=True, project_id=proj, tags=["l3"]),
        _make_conv(
            "running-l3",
            title="[L3] Running",
            run_state="RUN_STATE_RUNNING",
            project_id=proj,
            tags=["l3"],
        ),
        _make_conv("self-cid", title="[L3] Self", project_id=proj, tags=["l3"]),
        _make_conv("foreign-l3", title="[L3] Other repo", project_id="OtherProject", tags=["l3"]),
    ]
    bus = _FakeOrgBus(convs)

    res = reap_retired_bus_orphans(
        repo_root=str(tmp_path),
        shifts_dir=str(shifts_dir),
        project_id=proj,
        dry_run=False,
        current_conversation_id="self-cid",
        org_bus_mod=bus,
    )

    assert res["ok"] is True
    assert res["archived"] == []
    skip_reasons = {s["conversation_id"]: s["reason"] for s in res["skipped"]}
    assert skip_reasons["human-chat-1"] == "not_bus_provenance"
    assert skip_reasons["active-l3"] == "active_shift"
    assert skip_reasons["pinned-l3"] == "pinned"
    assert skip_reasons["starred-l3"] == "starred"
    assert skip_reasons["running-l3"] == "run_state:RUNNING"
    assert skip_reasons["self-cid"] == "self_conversation"
    assert skip_reasons["foreign-l3"] == "foreign_project"


def test_tidy_bus_sidebar_integrates_retired_orphan_sweeper(tmp_path: pathlib.Path) -> None:
    proj = _init_repo(tmp_path)
    shifts_dir = tmp_path / ".ops" / "shifts"
    (shifts_dir / "retired" / "l3-zombie.json").write_text(
        json.dumps({"conversation_id": "l3-zombie", "level": "L3", "retired": True}),
        encoding="utf-8",
    )
    convs = [
        _make_conv("l3-zombie", title="[L3] Zombie Builder", summary="Done", project_id=proj),
        _make_conv("human-chat", title="[L3] Human discussion", summary="Notes", project_id=proj),
    ]
    bus = _FakeOrgBus(convs)

    res = tidy_bus_sidebar(
        repo_root=str(tmp_path),
        shifts_dir=str(shifts_dir),
        dry_run=False,
        reap_untitled=False,
        reap_retired_orphans=True,
        org_bus_mod=bus,
    )

    assert res["ok"] is True
    assert res["reap_retired_orphans"] is True
    archived_cids = {r["conversation_id"] for r in res["archived"]}
    assert "l3-zombie" in archived_cids
    assert "human-chat" not in archived_cids


def test_daemon_supervisor_orphan_reaper_wires_retired_sweeper_throttled_and_fail_open(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _init_repo(tmp_path)
    now = [1000.0]
    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        shifts_dir=tmp_path / ".ops" / "shifts",
        clock=lambda: now[0],
    )

    monkeypatch.setattr(
        "fractalpus.bus.reap_orphans.sweep_orphans",
        lambda **kwargs: {"ok": True, "reaped": []},
    )
    monkeypatch.setattr(
        "fractalpus.bus.tidy.reap_empty_untitled_orphans",
        lambda **kwargs: {"ok": True, "reaped": []},
    )

    calls: list[dict[str, Any]] = []

    def _fake_retired_sweeper(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        if len(calls) == 2:
            raise RuntimeError("boom")
        return {"ok": True, "archived": [{"conversation_id": "l3-1"}]}

    monkeypatch.setattr("fractalpus.bus.tidy.reap_retired_bus_orphans", _fake_retired_sweeper)

    # First tick: runs
    res1 = sup._run_orphan_reaper(dry_run=False)
    assert len(calls) == 1
    assert res1["retired_orphan_sweep"]["ok"] is True

    # Second tick within 300s: throttled
    now[0] += 60.0
    res2 = sup._run_orphan_reaper(dry_run=False)
    assert len(calls) == 1
    assert "retired_orphan_sweep" not in res2

    # Third tick after 300s: runs and fails open on exception
    now[0] += 300.0
    res3 = sup._run_orphan_reaper(dry_run=False)
    assert len(calls) == 2
    assert res3["retired_orphan_sweep"]["ok"] is False
    assert "RuntimeError: boom" in res3["retired_orphan_sweep"]["error"]


def test_bus_retire_recursively_archives_l3_descendants_and_respects_no_recursive(
    tmp_path: pathlib.Path,
) -> None:
    proj = _init_repo(tmp_path)
    shifts_dir = tmp_path / ".ops" / "shifts"

    # Descendant 1: discovered via .ops/shifts/active/*.json (parent_cid)
    (shifts_dir / "active" / "l3-from-card.json").write_text(
        json.dumps({
            "conversation_id": "l3-from-card",
            "level": "L3",
            "parent_cid": "l2-root",
            "active": True,
        }),
        encoding="utf-8",
    )

    convs = [
        _make_conv("l2-root", title="[L2] Root Sniper", project_id=proj, tags=["l2"]),
        _make_conv("l3-from-card", title="[L3] Card Child", project_id=proj, tags=["l3"]),
        # Descendant 2: discovered via ConversationService parentConversationId
        _make_conv(
            "l3-from-cs",
            title="[L3] CS Child",
            project_id=proj,
            tags=["l3"],
            parent_cid="l2-root",
        ),
    ]

    class _FakeRetireOrgBus(_FakeOrgBus):
        class pcp_engine:
            @staticmethod
            def resolve_shifts_dir(*, ws_root: pathlib.Path, explicit_shifts_dir: str | None = None) -> pathlib.Path:
                return pathlib.Path(explicit_shifts_dir) if explicit_shifts_dir else (ws_root / ".ops" / "shifts")

        @staticmethod
        def _warn_non_uuid_cid(*args: Any, **kwargs: Any) -> None:
            pass

        @staticmethod
        def _load_shift_cards_map(*args: Any, **kwargs: Any) -> dict[str, Any]:
            return {}

        @staticmethod
        def _resolve_shifts_dir_for_manifest(*args: Any, **kwargs: Any) -> pathlib.Path:
            return shifts_dir

        @staticmethod
        def _safe_dict(val: Any) -> dict[str, Any]:
            return val if isinstance(val, dict) else {}

        @staticmethod
        def _make_stigmergic_bridge(*args: Any, **kwargs: Any) -> None:
            return None

        @staticmethod
        def _best_effort_reap_orphans(*args: Any, **kwargs: Any) -> dict[str, Any]:
            return {"ok": True}

        @staticmethod
        def retire_conversation_tree(target_cid: str, **kwargs: Any) -> dict[str, Any]:
            return {"ok": True, "retired": target_cid, "retired_descendants": []}

    # 1. With recursive=False (--no-recursive): descendants MUST NOT be archived
    bus_no_rec = _FakeRetireOrgBus([dict(c, annotations=dict(c["annotations"])) for c in convs])
    args_no_rec = argparse.Namespace(
        conversation_id="l2-root",
        cids=None,
        positional_cids=None,
        manifest="",
        slot="",
        all_completed=False,
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        archive=True,
        recursive=False,
        cascade_active=False,
        exclude_cid=[],
        prefix="[SHIFT-ENDED]",
        dry_run=False,
        verbose=True,
        no_reap_orphans=True,
    )
    rc_no_rec = run_cmd_retire(
        args_no_rec,
        resolve_org_bus_fn=lambda: bus_no_rec,
        run_post_retire_hooks_fn=lambda **kw: {"ok": True},
    )
    assert rc_no_rec == 0
    updated_no_rec = [
        p["conversationId"] for m, p in bus_no_rec.calls if m == "UpdateConversation"
    ]
    assert updated_no_rec == []

    # 2. With recursive=True (default): BOTH card child and CS child MUST be archived
    bus_rec = _FakeRetireOrgBus([dict(c, annotations=dict(c["annotations"])) for c in convs])
    args_rec = argparse.Namespace(
        conversation_id="l2-root",
        cids=None,
        positional_cids=None,
        manifest="",
        slot="",
        all_completed=False,
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        archive=True,
        recursive=True,
        cascade_active=False,
        exclude_cid=[],
        prefix="[SHIFT-ENDED]",
        dry_run=False,
        verbose=True,
        no_reap_orphans=True,
    )
    rc_rec = run_cmd_retire(
        args_rec,
        resolve_org_bus_fn=lambda: bus_rec,
        run_post_retire_hooks_fn=lambda **kw: {"ok": True},
    )
    assert rc_rec == 0
    updated_rec = {
        p["conversationId"]: p["annotations"]
        for m, p in bus_rec.calls
        if m == "UpdateConversation"
    }
    assert {"l3-from-card", "l3-from-cs"}.issubset(updated_rec)
    assert "l2-root" not in updated_rec
    assert updated_rec["l3-from-card"]["archived"] is True
    assert updated_rec["l3-from-card"]["pinned"] is False
    assert updated_rec["l3-from-cs"]["archived"] is True
    assert updated_rec["l3-from-cs"]["pinned"] is False
