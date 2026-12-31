"""Regression tests for TX-1 (#6713): send_message guard blocking archived/retired recipients."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hooks import pre_tool_use_dispatcher
from hooks.guards import GuardContext
from hooks.guards.send_message_guard import check_send_message_archived


def _make_ctx(tmp_path: Path, args: dict[str, Any], tool_name: str = "send_message") -> GuardContext:
    return GuardContext(
        payload={"cwd": str(tmp_path)},
        ws_root=tmp_path,
        topo={},
        tool_name=tool_name,
        args=args,
        harness="antigravity",
        level="L2",
        velocity_tier="normal",
        forbid_edit_levels=set(),
        law_val="",
        l2_mode="strict",
        sniper_max_files=10,
    )


def test_send_message_blocks_archived_shift_card(tmp_path: Path) -> None:
    shifts = tmp_path / ".ops" / "org_bus" / "shifts"
    shifts.mkdir(parents=True)
    cid = "11111111-2222-3333-4444-555555555555"
    (shifts / f"{cid}.json").write_text(
        json.dumps({"conversation_id": cid, "archived": True, "status": "completed"}),
        encoding="utf-8",
    )
    res = check_send_message_archived(_make_ctx(tmp_path, {"Recipient": cid, "Message": "hello"}))
    assert isinstance(res, dict) and res.get("decision") == "deny"
    assert "recipient is archived or retired" in res.get("reason", "")
    assert "spawn a fresh child" in res.get("reason", "")


def test_send_message_blocks_retired_registry_entry(tmp_path: Path) -> None:
    org_bus = tmp_path / ".ops" / "org_bus"
    org_bus.mkdir(parents=True)
    cid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    (org_bus / "registry.json").write_text(
        json.dumps({"conversations": [{"conversation_id": cid, "status": "retired"}]}),
        encoding="utf-8",
    )
    res = check_send_message_archived(_make_ctx(tmp_path, {"Recipient": cid, "Message": "ping"}))
    assert isinstance(res, dict) and res.get("decision") == "deny"
    assert "recipient is archived or retired" in res.get("reason", "")


def test_send_message_allows_active_recipient(tmp_path: Path) -> None:
    shifts = tmp_path / ".ops" / "org_bus" / "shifts"
    shifts.mkdir(parents=True)
    cid = "99999999-8888-7777-6666-555555555555"
    (shifts / "slot-alpha.json").write_text(
        json.dumps({"conversation_id": cid, "archived": False, "status": "active"}),
        encoding="utf-8",
    )
    res = check_send_message_archived(_make_ctx(tmp_path, {"Recipient": cid, "Message": "status update"}))
    assert res is None


def test_send_message_allows_unknown_recipient(tmp_path: Path) -> None:
    res = check_send_message_archived(_make_ctx(tmp_path, {"Recipient": "unknown-cid", "Message": "hi"}))
    assert res is None


def test_send_message_handles_corrupt_json_gracefully(tmp_path: Path) -> None:
    org_bus = tmp_path / ".ops" / "org_bus"
    org_bus.mkdir(parents=True)
    (org_bus / "registry.json").write_text("{corrupt", encoding="utf-8")
    res = check_send_message_archived(_make_ctx(tmp_path, {"Recipient": "any-cid", "Message": "hi"}))
    assert res is None


def test_send_message_ignores_other_tools(tmp_path: Path) -> None:
    res = check_send_message_archived(
        _make_ctx(tmp_path, {"Recipient": "any-cid"}, tool_name="run_command")
    )
    assert res is None


@pytest.mark.parametrize("tool_name", ["send_message"])
def test_dispatcher_denies_send_message_to_archived_child(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
) -> None:
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(tmp_path / ".ops"))
    shifts = tmp_path / ".ops" / "org_bus" / "shifts"
    shifts.mkdir(parents=True)
    cid = "deadbeef-0000-0000-0000-000000000000"
    (shifts / f"{cid}.json").write_text(
        json.dumps({"conversation_id": cid, "archived": True, "status": "retired"}),
        encoding="utf-8",
    )
    payload = {
        "cwd": str(tmp_path),
        "toolCall": {
            "name": tool_name,
            "args": {"Recipient": cid, "Message": "wake up"},
        },
    }
    res = pre_tool_use_dispatcher.dispatch_pre_tool_use(payload, allow_native=False)
    assert res.get("decision") == "deny"
    assert "recipient is archived or retired" in res.get("reason", "")
