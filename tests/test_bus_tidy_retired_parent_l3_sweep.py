"""Behavioral tests for CI-4 (#5955): retired-parent L2->L3 and L1->L2 sweep."""
from __future__ import annotations

import argparse
import json
import pathlib
from typing import Any

import pytest

from fractalpus import config_loader
from fractalpus.bus import retire as retire_mod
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


class _FakeRetireOrgBus(_FakeOrgBus):
    def __init__(self, convs: list[dict[str, Any]], shifts_dir: pathlib.Path) -> None:
        super().__init__(convs)
        self._shifts_dir = shifts_dir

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

    def _resolve_shifts_dir_for_manifest(self, *args: Any, **kwargs: Any) -> pathlib.Path:
        return self._shifts_dir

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


def test_tidy_sweeps_idle_l3_under_retired_l2_even_with_active_l0_and_successor(
    tmp_path: pathlib.Path,
) -> None:
    proj = _init_repo(tmp_path)
    shifts_dir = tmp_path / ".ops" / "shifts"

    # Active L0 grandparent
    (shifts_dir / "active" / "l0-root.json").write_text(
        json.dumps({"conversation_id": "l0-root", "level": "L0", "active": True}),
        encoding="utf-8",
    )
    # Retired L2 parent (even with successor_cid set — only L0 rotation preserves descendants!)
    (shifts_dir / "retired" / "l2-parent-retired.json").write_text(
        json.dumps({
            "conversation_id": "l2-parent-retired",
            "level": "L2",
            "parent_cid": "l0-root",
            "retired": True,
            "successor_cid": "l2-successor",
        }),
        encoding="utf-8",
    )
    # IDLE L3 child whose card is still in active/
    (shifts_dir / "active" / "l3-child-idle.json").write_text(
        json.dumps({
            "conversation_id": "l3-child-idle",
            "level": "L3",
            "parent_cid": "l2-parent-retired",
            "active": True,
        }),
        encoding="utf-8",
    )

    convs = [
        _make_conv("l0-root", title="[L0] Active Lead", pinned=True, project_id=proj, tags=["l0"]),
        _make_conv(
            "l2-parent-retired",
            title="[SHIFT-ENDED] [L2] Retired Parent",
            archived=True,
            project_id=proj,
            tags=["l2"],
            parent_cid="l0-root",
        ),
        _make_conv(
            "l3-child-idle",
            title="[L3] IDLE Child of retired L2",
            summary="Done",
            project_id=proj,
            tags=["l3"],
            parent_cid="l2-parent-retired",
        ),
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
    archived_cids = {r["conversation_id"] for r in res["archived"]}
    assert "l3-child-idle" in archived_cids
    assert "l0-root" not in archived_cids


def test_tidy_sweeps_idle_l2_under_retired_l1_even_with_active_l0(
    tmp_path: pathlib.Path,
) -> None:
    proj = _init_repo(tmp_path)
    shifts_dir = tmp_path / ".ops" / "shifts"

    (shifts_dir / "active" / "l0-root.json").write_text(
        json.dumps({"conversation_id": "l0-root", "level": "L0", "active": True}),
        encoding="utf-8",
    )
    (shifts_dir / "retired" / "l1-parent-retired.json").write_text(
        json.dumps({
            "conversation_id": "l1-parent-retired",
            "level": "L1",
            "parent_cid": "l0-root",
            "retired": True,
        }),
        encoding="utf-8",
    )
    (shifts_dir / "active" / "l2-child-idle.json").write_text(
        json.dumps({
            "conversation_id": "l2-child-idle",
            "level": "L2",
            "parent_cid": "l1-parent-retired",
            "active": True,
        }),
        encoding="utf-8",
    )

    convs = [
        _make_conv("l0-root", title="[L0] Active Lead", pinned=True, project_id=proj, tags=["l0"]),
        _make_conv(
            "l1-parent-retired",
            title="[SHIFT-ENDED] [L1] Retired Epic",
            archived=True,
            project_id=proj,
            tags=["l1"],
            parent_cid="l0-root",
        ),
        _make_conv(
            "l2-child-idle",
            title="[L2] IDLE Child of retired L1",
            summary="Done",
            project_id=proj,
            tags=["l2"],
            parent_cid="l1-parent-retired",
        ),
    ]
    bus = _FakeOrgBus(convs)

    res = reap_retired_bus_orphans(
        repo_root=str(tmp_path),
        shifts_dir=str(shifts_dir),
        project_id=proj,
        dry_run=False,
        current_conversation_id="l0-root",
        org_bus_mod=bus,
    )

    assert res["ok"] is True
    archived_cids = {r["conversation_id"] for r in res["archived"]}
    assert "l2-child-idle" in archived_cids
    assert "l0-root" not in archived_cids


def test_tidy_protects_running_l3_even_under_retired_l2(
    tmp_path: pathlib.Path,
) -> None:
    proj = _init_repo(tmp_path)
    shifts_dir = tmp_path / ".ops" / "shifts"

    (shifts_dir / "retired" / "l2-retired.json").write_text(
        json.dumps({"conversation_id": "l2-retired", "level": "L2", "retired": True}),
        encoding="utf-8",
    )
    (shifts_dir / "active" / "l3-running.json").write_text(
        json.dumps({
            "conversation_id": "l3-running",
            "level": "L3",
            "parent_cid": "l2-retired",
            "active": True,
        }),
        encoding="utf-8",
    )

    convs = [
        _make_conv(
            "l2-retired",
            title="[SHIFT-ENDED] [L2] Retired",
            archived=True,
            project_id=proj,
            tags=["l2"],
        ),
        _make_conv(
            "l3-running",
            title="[L3] Still running",
            run_state="RUN_STATE_RUNNING",
            project_id=proj,
            tags=["l3"],
            parent_cid="l2-retired",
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
    assert res["archived"] == []
    skip_reasons = {s["conversation_id"]: s["reason"] for s in res["skipped"]}
    assert skip_reasons["l3-running"] == "run_state:RUNNING"


def test_cmd_retire_l2_sweeps_idle_l3_descendants(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proj = _init_repo(tmp_path)
    shifts_dir = tmp_path / ".ops" / "shifts"

    (shifts_dir / "active" / "l2-completed.json").write_text(
        json.dumps({"conversation_id": "l2-completed", "level": "L2", "active": True}),
        encoding="utf-8",
    )
    (shifts_dir / "active" / "l3-child-idle.json").write_text(
        json.dumps({
            "conversation_id": "l3-child-idle",
            "level": "L3",
            "parent_cid": "l2-completed",
            "active": True,
        }),
        encoding="utf-8",
    )

    convs = [
        _make_conv("l2-completed", title="[L2] Completed", project_id=proj, tags=["l2"]),
        _make_conv(
            "l3-child-idle",
            title="[L3] Idle Child",
            project_id=proj,
            tags=["l3"],
            parent_cid="l2-completed",
        ),
    ]
    bus = _FakeRetireOrgBus(convs, shifts_dir)
    monkeypatch.setattr(retire_mod, "resolve_org_bus", lambda: bus)
    monkeypatch.setattr(retire_mod, "_run_post_retire_hooks", lambda **kw: {"ok": True})

    args = argparse.Namespace(
        conversation_id="l2-completed",
        cids=None,
        positional_cids=None,
        manifest="",
        slot="",
        all_completed=False,
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        archive=True,
        recursive=False,  # Even when caller passes --no-recursive, L2 retire sweeps IDLE L3s
        cascade_active=False,
        exclude_cid=[],
        prefix="[SHIFT-ENDED]",
        dry_run=False,
        verbose=True,
        no_reap_orphans=True,
    )
    rc = retire_mod.cmd_retire(args)
    assert rc == 0
    updated = {p["conversationId"]: p["annotations"] for m, p in bus.calls if m == "UpdateConversation"}
    assert "l3-child-idle" in updated
    assert updated["l3-child-idle"]["archived"] is True
    assert updated["l3-child-idle"]["pinned"] is False


def test_cmd_retire_l0_stays_strictly_non_recursive(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proj = _init_repo(tmp_path)
    shifts_dir = tmp_path / ".ops" / "shifts"

    (shifts_dir / "active" / "l0-old.json").write_text(
        json.dumps({"conversation_id": "l0-old", "level": "L0", "active": True}),
        encoding="utf-8",
    )
    (shifts_dir / "active" / "l1-active.json").write_text(
        json.dumps({
            "conversation_id": "l1-active",
            "level": "L1",
            "parent_cid": "l0-old",
            "active": True,
        }),
        encoding="utf-8",
    )
    (shifts_dir / "active" / "l2-active.json").write_text(
        json.dumps({
            "conversation_id": "l2-active",
            "level": "L2",
            "parent_cid": "l1-active",
            "active": True,
        }),
        encoding="utf-8",
    )

    convs = [
        _make_conv("l0-old", title="[L0] Shift 1", project_id=proj, tags=["l0"]),
        _make_conv("l1-active", title="[L1] Active Domain", project_id=proj, tags=["l1"], parent_cid="l0-old"),
        _make_conv("l2-active", title="[L2] Active Lead", project_id=proj, tags=["l2"], parent_cid="l1-active"),
    ]
    bus = _FakeRetireOrgBus(convs, shifts_dir)
    monkeypatch.setattr(retire_mod, "resolve_org_bus", lambda: bus)
    monkeypatch.setattr(retire_mod, "_run_post_retire_hooks", lambda **kw: {"ok": True})

    args = argparse.Namespace(
        conversation_id="l0-old",
        cids=None,
        positional_cids=None,
        manifest="",
        slot="",
        all_completed=False,
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        archive=True,
        recursive=None,  # Default — must stay strictly non-recursive for L0 -> L0 shift rotation!
        cascade_active=False,
        exclude_cid=[],
        prefix="[SHIFT-ENDED]",
        dry_run=False,
        verbose=True,
        no_reap_orphans=True,
    )
    rc = retire_mod.cmd_retire(args)
    assert rc == 0
    assert args.recursive is False
    updated = [p["conversationId"] for m, p in bus.calls if m == "UpdateConversation"]
    assert updated == []
