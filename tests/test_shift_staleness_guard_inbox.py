"""Comprehensive tests for shift-card subdir resolution, durable bus inbox,
active bus watches, and bootstrap-to-official-L0 injection/suppression.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SESSION_START_PATH = REPO_ROOT / "hooks" / "session_start.py"
PCP_RECOVERY_PATH = REPO_ROOT / "hooks" / "pcp_recovery_hook.py"
PCP_ENGINE_PATH = REPO_ROOT / "scripts" / "pcp_engine.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_ws(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    (ws / ".ops" / "shifts").mkdir(parents=True)
    (ws / ".ops" / "CURRENT.md").write_text("# Status\nAll good.\n", encoding="utf-8")
    (ws / ".ops" / "MISSION.json").write_text(
        json.dumps({"mission_id": "test-mission", "status": "active", "workspace_root": str(ws), "scope_repo": str(ws)}),
        encoding="utf-8",
    )
    return ws


# ---------------------------------------------------------------------------
# 1. resolve_shift_card() 1-level subdir fallback
# ---------------------------------------------------------------------------

def test_resolve_shift_card_subdir_cid_json(tmp_path: Path) -> None:
    pcp = _load_module("pcp_engine_subdir_1", PCP_ENGINE_PATH)
    ws = _make_ws(tmp_path)
    cid = "conv-subdir-cid-1"
    sub = ws / ".ops" / "shifts" / "wave-1"
    sub.mkdir()
    card_path = sub / f"{cid}.json"
    card_path.write_text(
        json.dumps({"conversation_id": cid, "level": "l2", "role": "coordinator"}),
        encoding="utf-8",
    )

    card, source, resolved_path = pcp.resolve_shift_card(conversation_id=cid, cwd=ws)
    assert source.endswith("_subdir")
    assert resolved_path == card_path
    assert card["conversation_id"] == cid
    assert card["level"] == "l2"


def test_resolve_shift_card_subdir_pcp_card_json(tmp_path: Path) -> None:
    pcp = _load_module("pcp_engine_subdir_2", PCP_ENGINE_PATH)
    ws = _make_ws(tmp_path)
    cid = "conv-subdir-pcp-2"
    # Decoy subdir with different conversation_id
    decoy = ws / ".ops" / "shifts" / "other-lane"
    decoy.mkdir()
    (decoy / "pcp_card.json").write_text(
        json.dumps({"conversation_id": "other-cid", "level": "l1"}),
        encoding="utf-8",
    )

    target = ws / ".ops" / "shifts" / "lane-a"
    target.mkdir()
    card_path = target / "pcp_card.json"
    card_path.write_text(
        json.dumps({"conversation_id": cid, "level": "l1", "role": "coordinator"}),
        encoding="utf-8",
    )

    card, source, resolved_path = pcp.resolve_shift_card(conversation_id=cid, cwd=ws)
    assert source.endswith("_subdir")
    assert resolved_path == card_path
    assert card["conversation_id"] == cid
    assert card["level"] == "l1"


# ---------------------------------------------------------------------------
# 2. .ops/bus_inbox/<cid>_*.json atomic consumption (SessionStart & PreInvocation)
# ---------------------------------------------------------------------------

def test_session_start_consumes_bus_inbox_once(tmp_path: Path) -> None:
    ss = _load_module("session_start_inbox_test", SESSION_START_PATH)
    ws = _make_ws(tmp_path)
    cid = "conv-inbox-ss"
    inbox_dir = ws / ".ops" / "bus_inbox"
    inbox_dir.mkdir(parents=True)
    msg_file = inbox_dir / f"{cid}_001.json"
    msg_file.write_text(
        json.dumps({
            "from": "l0-coord",
            "subject": "Wave 1",
            "body": "Please start slice A",
            "status": "unread",
        }),
        encoding="utf-8",
    )
    # Unrelated cid should not be consumed
    other_file = inbox_dir / "other-cid_001.json"
    other_file.write_text(
        json.dumps({"from": "l0", "subject": "Other", "status": "unread"}),
        encoding="utf-8",
    )

    payload = {"conversationId": cid, "cwd": str(ws), "workspacePaths": [str(ws)]}
    res1 = ss.build_session_injection(payload)
    text1 = res1["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "[DURABLE BUS INBOX]" in text1
    assert "[l0-coord] Wave 1: Please start slice A" in text1

    persisted = json.loads(msg_file.read_text(encoding="utf-8"))
    assert persisted["status"] == "delivered"
    assert persisted.get("delivered_utc")

    # Second call must not deliver again
    res2 = ss.build_session_injection(payload)
    text2 = res2["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "[DURABLE BUS INBOX]" not in text2

    # Unrelated file remains unread
    assert json.loads(other_file.read_text(encoding="utf-8"))["status"] == "unread"


def test_pre_invocation_consumes_bus_inbox_once(tmp_path: Path) -> None:
    pcp_hook = _load_module("pcp_hook_inbox_test", PCP_RECOVERY_PATH)
    ws = _make_ws(tmp_path)
    cid = "conv-inbox-pre"
    inbox_dir = ws / ".ops" / "bus_inbox"
    inbox_dir.mkdir(parents=True)
    msg_file = inbox_dir / f"{cid}_002.json"
    msg_file.write_text(
        json.dumps({
            "sender": "l1-lead",
            "kind": "handoff",
            "message": "Check tests",
            "status": "unread",
        }),
        encoding="utf-8",
    )

    payload = {"conversationId": cid, "cwd": str(ws), "workspacePaths": [str(ws)]}
    res1 = pcp_hook.handle_pre_invocation(payload)
    text1 = res1["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "[DURABLE BUS INBOX]" in text1
    assert "[l1-lead] handoff: Check tests" in text1

    persisted = json.loads(msg_file.read_text(encoding="utf-8"))
    assert persisted["status"] == "delivered"
    assert persisted.get("delivered_utc")

    # Second call must not deliver again
    res2 = pcp_hook.handle_pre_invocation(payload)
    assert res2 == {}


# ---------------------------------------------------------------------------
# 3. .ops/bus_watches.json [ACTIVE BUS WATCHES] injection
# ---------------------------------------------------------------------------

def test_session_start_injects_active_bus_watches(tmp_path: Path) -> None:
    ss = _load_module("session_start_watches_test", SESSION_START_PATH)
    ws = _make_ws(tmp_path)
    (ws / ".ops" / "bus_watches.json").write_text(
        json.dumps({
            "watches": [
                {"conversation_id": "cid-active-1", "status": "active"},
                {"id": "watch-pending-2", "status": "pending"},
                {"conversation_id": "cid-done-3", "status": "completed"},
            ]
        }),
        encoding="utf-8",
    )

    res = ss.build_session_injection({"conversationId": "cid-host", "cwd": str(ws), "workspacePaths": [str(ws)]})
    text = res["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "[ACTIVE BUS WATCHES]" in text
    assert "fractalpus bus watch --cid cid-active-1" in text
    assert "fractalpus bus watch --id watch-pending-2" in text
    assert "cid-done-3" not in text


# ---------------------------------------------------------------------------
# 4. [BOOTSTRAP-TO-OFFICIAL-L0] injection vs suppression
# ---------------------------------------------------------------------------

def test_bootstrap_to_official_l0_injected_for_interactive_default(tmp_path: Path) -> None:
    ss = _load_module("session_start_bootstrap_inj", SESSION_START_PATH)
    ws = _make_ws(tmp_path)

    res = ss.build_session_injection({"conversationId": "interactive-no-card", "cwd": str(ws), "workspacePaths": [str(ws)]})
    text = res["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "[BOOTSTRAP-TO-OFFICIAL-L0]" in text


@pytest.mark.parametrize("level", ["l0", "l1", "l2", "l3"])
def test_bootstrap_to_official_l0_suppressed_when_bus_card_exists(
    tmp_path: Path, level: str
) -> None:
    ss = _load_module(f"session_start_bootstrap_sup_{level}", SESSION_START_PATH)
    ws = _make_ws(tmp_path)
    cid = f"bus-launched-{level}"
    (ws / ".ops" / "shifts" / f"{cid}.json").write_text(
        json.dumps({"conversation_id": cid, "level": level, "role": "coordinator"}),
        encoding="utf-8",
    )

    res = ss.build_session_injection({"conversationId": cid, "cwd": str(ws), "workspacePaths": [str(ws)]})
    text = res["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "[BOOTSTRAP-TO-OFFICIAL-L0]" not in text
