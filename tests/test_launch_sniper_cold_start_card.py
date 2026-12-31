"""Behavioral regression tests for _write_cold_start_shift_card and _dispatch_lane (Epic #6295 / #6296)."""
from __future__ import annotations

import json
import pathlib
import types
from typing import Any

from fractalpus.bus.launch_cells.dispatch import _dispatch_lane
from fractalpus.bus.launch_cells.worktree_and_gh import _write_cold_start_shift_card


def _read_card(shifts_dir: pathlib.Path, cid: str) -> dict[str, Any]:
    card_path = shifts_dir / "active" / f"{cid}.json"
    assert card_path.is_file(), f"Expected shift card at {card_path}"
    return json.loads(card_path.read_text(encoding="utf-8"))


def test_cold_start_card_sniper_true(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / "shifts"
    written = _write_cold_start_shift_card(
        types.SimpleNamespace(),
        conversation_id="cid-sniper-1",
        level="L2",
        role="builder",
        slot="sniper-slot",
        title="Sniper fix",
        shifts_dir=str(shifts_dir),
        no_central_index=True,
        sniper=True,
    )
    assert len(written) == 1
    card = _read_card(shifts_dir, "cid-sniper-1")
    assert card["sniper"] is True
    assert card["cold_start"] is True
    assert card["status"] == "active"
    assert card["schema_version"] == "1.0"
    assert card["conversation_id"] == "cid-sniper-1"


def test_cold_start_card_sniper_default_false(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / "shifts"
    _write_cold_start_shift_card(
        types.SimpleNamespace(),
        conversation_id="cid-default-1",
        level="L3",
        role="builder",
        shifts_dir=str(shifts_dir),
        no_central_index=True,
    )
    card = _read_card(shifts_dir, "cid-default-1")
    assert card["sniper"] is False
    assert "owned_globs" not in card


def test_cold_start_card_owned_globs_persisted(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / "shifts"
    _write_cold_start_shift_card(
        types.SimpleNamespace(),
        conversation_id="cid-globs-1",
        level="L3",
        role="builder",
        shifts_dir=str(shifts_dir),
        no_central_index=True,
        owned_globs=["fractalpus/bus/worktrees.py"],
    )
    card = _read_card(shifts_dir, "cid-globs-1")
    assert card["owned_globs"] == ["fractalpus/bus/worktrees.py"]
    assert card["sniper"] is False


def test_cold_start_card_extra_fields_and_non_serializable_skipped(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / "shifts"
    _write_cold_start_shift_card(
        types.SimpleNamespace(),
        conversation_id="cid-extra-1",
        level="L3",
        role="builder",
        shifts_dir=str(shifts_dir),
        no_central_index=True,
        epic=6295,
        custom_meta="ok",
        skipped_none=None,
        non_serializable=object(),
        status="should-not-overwrite",
        schema_version="9.9",
        cold_start=False,
    )
    card = _read_card(shifts_dir, "cid-extra-1")
    assert card["epic"] == 6295
    assert card["custom_meta"] == "ok"
    assert "skipped_none" not in card
    assert "non_serializable" not in card
    assert card["status"] == "active"
    assert card["schema_version"] == "1.0"
    assert card["cold_start"] is True


def test_dispatch_lane_non_pooled_cold_start_card_and_reserved_keys(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / "shifts"

    class _FakeOb:
        def create_full_conversation(self, **_kwargs: Any) -> tuple[dict[str, Any], str]:
            return {"id": "cid-dispatch-1"}, "gemini-helium-medium"

    raw_card = {
        "conversation_id": "should-be-filtered",
        "ob": "should-be-filtered",
        "level": "L3",
        "role": "builder",
        "slot": "ld-2",
        "title": "LD-2 cold start test",
        "shifts_dir": str(shifts_dir),
        "no_central_index": True,
        "sniper": True,
        "owned_globs": ["fractalpus/bus/worktrees.py"],
        "extra_field": "yes",
    }
    conv, model = _dispatch_lane(_FakeOb(), None, cold_start_card=raw_card, cwd=tmp_path)
    assert conv["id"] == "cid-dispatch-1"
    assert model == "gemini-helium-medium"
    assert raw_card["conversation_id"] == "should-be-filtered"
    card = _read_card(shifts_dir, "cid-dispatch-1")
    assert card["conversation_id"] == "cid-dispatch-1"
    assert card["sniper"] is True
    assert card["owned_globs"] == ["fractalpus/bus/worktrees.py"]
    assert card["extra_field"] == "yes"
    assert card["cold_start"] is True


def test_dispatch_lane_pooled_cold_start_card_binds_lease(
    tmp_path: pathlib.Path, monkeypatch: Any,
) -> None:
    shifts_dir = tmp_path / "shifts"
    bound: list[tuple[str, str, str]] = []

    def _fake_provision(_root: str, *, slot: str, branch: str, conversation_id: str, plan: dict[str, Any]) -> dict[str, Any]:
        wt = tmp_path / f"wt-{slot}"
        wt.mkdir(parents=True, exist_ok=True)
        return {"worktree_path": str(wt), "branch": branch, "conversation_id": conversation_id, "plan": plan}

    def _fake_bind(root: str, lease: str, cid: str) -> None:
        bound.append((root, lease, cid))

    import fractalpus.bus.worktree_pool as wp

    monkeypatch.setattr(wp, "provision_ephemeral_worktree", _fake_provision)
    monkeypatch.setattr(wp, "bind_pool_conversation", _fake_bind)

    class _FakeOb:
        def create_full_conversation(self, **_kwargs: Any) -> tuple[dict[str, Any], str]:
            return {"id": "cid-pooled-1"}, "gemini-helium-medium"

    plan = {
        "repo_root": str(tmp_path),
        "slot": "ld-2-pool",
        "worker_id": "lease-123",
    }
    raw_card = {
        "conversation_id": "should-be-filtered",
        "ob": "should-be-filtered",
        "level": "L3",
        "role": "builder",
        "slot": "ld-2-pool",
        "title": "LD-2 pooled cold start test",
        "shifts_dir": str(shifts_dir),
        "no_central_index": True,
        "sniper": True,
        "owned_globs": ["fractalpus/bus/worktrees.py"],
        "extra_field": "pooled-yes",
    }
    conv, model = _dispatch_lane(_FakeOb(), plan, cold_start_card=raw_card, cwd=tmp_path)
    assert conv["id"] == "cid-pooled-1"
    assert model == "gemini-helium-medium"
    assert bound == [(str(tmp_path), "lease-123", "cid-pooled-1")]
    card = _read_card(shifts_dir, "cid-pooled-1")
    assert card["conversation_id"] == "cid-pooled-1"
    assert card["sniper"] is True
    assert card["owned_globs"] == ["fractalpus/bus/worktrees.py"]
    assert card["extra_field"] == "pooled-yes"
