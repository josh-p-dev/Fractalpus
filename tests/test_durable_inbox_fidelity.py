"""Comprehensive tests for durable inbox fidelity, canonical terminal states,
and watch restoration across org_bus.py, session_start.py, and pcp_recovery_hook.py.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import importlib.util
import json
import pathlib
import sys
import urllib.error
from typing import Any

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
HOOKS_DIR = REPO_ROOT / "hooks"
for _p in (str(SCRIPTS_DIR), str(HOOKS_DIR), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import org_bus  # noqa: E402


def _load_hook(name: str):
    path = HOOKS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"test_hook_{name}", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_inbox_msg(
    inbox_dir: pathlib.Path,
    cid: str,
    name: str,
    msg: str,
    *,
    status: str = "queued",
    message_id: str = "",
    idempotency_key: str = "",
    supersedes_id: str = "",
    sender: str = "parent-cid",
    kind: str = "handoff",
) -> pathlib.Path:
    inbox_dir.mkdir(parents=True, exist_ok=True)
    p = inbox_dir / f"{cid}_{name}.json"
    payload: dict[str, Any] = {
        "conversation_id": cid,
        "message": msg,
        "status": status,
        "sender": sender,
        "kind": kind,
        "timestamp_utc": "2026-12-24T00:00:00Z",
    }
    if message_id:
        payload["message_id"] = message_id
    if idempotency_key:
        payload["idempotency_key"] = idempotency_key
    if supersedes_id:
        payload["supersedes_id"] = supersedes_id
    p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return p


# ---------------------------------------------------------------------------
# 1. Canonical Terminal-State Model (§3)
# ---------------------------------------------------------------------------


def test_canonical_terminal_statuses_membership() -> None:
    expected = {
        "completed",
        "partial",
        "completed_partial",
        "blocked",
        "blocked_partial",
        "failed",
        "cancelled",
    }
    assert expected.issubset(org_bus.CANONICAL_TERMINAL_STATUSES)
    assert expected.issubset(org_bus.TERMINAL_SHIFT_STATUSES)
    assert "done" in org_bus.TERMINAL_SHIFT_STATUSES


@pytest.mark.parametrize(
    "raw_status,expected_status",
    [
        ("completed", "completed"),
        ("done", "completed"),
        ("partial", "partial"),
        ("completed_partial", "completed_partial"),
        ("blocked", "blocked"),
        ("blocked_partial", "blocked_partial"),
        ("failed", "failed"),
        ("cancelled", "cancelled"),
    ],
)
def test_cmd_done_and_validate_done_sentinel_canonical_states(
    tmp_path: pathlib.Path,
    raw_status: str,
    expected_status: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cid = "11111111-1111-4111-8111-111111111111"
    done_path = tmp_path / "DONE.json"
    shifts_dir = tmp_path / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    card_path = shifts_dir / f"{cid}.json"
    card_path.write_text(
        json.dumps({"conversation_id": cid, "slot": "l3-test", "status": "active"}),
        encoding="utf-8",
    )

    deliverable_file = tmp_path / "deliverable.txt"
    deliverable_file.write_text("ok", encoding="utf-8")

    args = argparse.Namespace(
        cid=cid,
        conversation_id="",
        slot="l3-test",
        status=raw_status,
        summary=f"Finished with {raw_status}",
        deliverable=str(deliverable_file),
        deliverable_path=str(deliverable_file),
        pr="",
        branch="feat/test",
        commit="abc1234",
        out=str(done_path),
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        ops_dir=str(tmp_path / ".ops"),
        no_notify=True,
        parent_cid="",
    )
    rc = org_bus.cmd_done(args)
    assert rc == 0
    out_data = json.loads(capsys.readouterr().out)
    assert out_data["valid"] is True

    sentinel = json.loads(done_path.read_text(encoding="utf-8"))
    assert sentinel["status"] == expected_status
    if raw_status == "done":
        assert sentinel.get("status_normalized_from") == "done"

    val_res = org_bus.validate_done_sentinel(
        done_path,
        expected_cid=cid,
        expected_slot="l3-test",
    )
    assert val_res["valid"] is True, val_res

    card = json.loads(card_path.read_text(encoding="utf-8"))
    assert card["status"] == expected_status


# ---------------------------------------------------------------------------
# 2. Long Consequential Messages in Hooks (§4)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("hook_name", ["pcp_recovery_hook"])
def test_hook_long_message_inline_vs_notified(tmp_path: pathlib.Path, hook_name: str) -> None:
    hook = _load_hook(hook_name)
    cid = "22222222-2222-4222-8222-222222222222"
    inbox_dir = tmp_path / ".ops" / "bus_inbox"

    # >2000 chars and <=4000 chars -> full body inline, marked delivered
    body_inline = "PART-1: " + ("A" * 2500) + "\nPART-2: END_INLINE"
    p_inline = _write_inbox_msg(inbox_dir, cid, "001_inline", body_inline, message_id="msg-inline")

    # >6000 chars (>4000) -> preview + file path + inbox --full --ack, marked notified
    body_long = "LONG-HEADER: " + ("B" * 6200) + "\nLONG-TAIL"
    p_long = _write_inbox_msg(inbox_dir, cid, "002_long", body_long, message_id="msg-long")

    payload = {
        "conversationId": cid,
        "cwd": str(tmp_path),
        "workspacePaths": [str(tmp_path)],
    }
    surfaced = hook._consume_bus_inbox(payload)

    # Inline message delivered completely
    assert "PART-1:" in surfaced
    assert "PART-2: END_INLINE" in surfaced
    assert json.loads(p_inline.read_text(encoding="utf-8"))["status"] == "delivered"

    # Long message notified with preview, path, and exact CLI command
    assert "LONG-HEADER:" in surfaced
    assert "LONG-TAIL" not in surfaced
    assert str(p_long) in surfaced
    assert f"fractalpus bus inbox --cid {cid} --full --ack" in surfaced
    assert json.loads(p_long.read_text(encoding="utf-8"))["status"] == "notified"


# ---------------------------------------------------------------------------
# 3. Supersession, Deduplication, Interrupted & Concurrent Consumption (§4)
# ---------------------------------------------------------------------------


def test_supersession_dedup_and_interrupted_delivery(tmp_path: pathlib.Path) -> None:
    cid = "33333333-3333-4333-8333-333333333333"
    inbox_dir = tmp_path / ".ops" / "bus_inbox"

    p_old = _write_inbox_msg(
        inbox_dir, cid, "001_old", "old instruction", message_id="m-1", idempotency_key="k-1"
    )
    p_dup = _write_inbox_msg(
        inbox_dir, cid, "002_dup", "duplicate instruction", message_id="m-1", idempotency_key="k-1"
    )
    p_new = _write_inbox_msg(
        inbox_dir,
        cid,
        "003_new",
        "Part 1: Do X\nPart 2: Do Y",
        message_id="m-2",
        supersedes_id="m-1",
    )

    # First read with mark_notified=True simulates interrupted delivery (notified, not delivered)
    items = org_bus.read_durable_inbox(cid, inbox_dir=inbox_dir, mark_notified=True)
    # m-2 is present with multi-part instructions and supersession metadata
    msgs = [it["message"] for it in items]
    assert "Part 1: Do X\nPart 2: Do Y" in msgs
    assert json.loads(p_new.read_text(encoding="utf-8"))["status"] == "notified"
    assert p_old.exists() and p_dup.exists()

    # Second read with full=True, ack=True completes interrupted delivery
    acked = org_bus.read_durable_inbox(cid, inbox_dir=inbox_dir, full=True, ack=True)
    assert len(acked) >= 1
    assert all(it["status"] == "acknowledged" for it in acked)
    assert json.loads(p_new.read_text(encoding="utf-8"))["status"] == "acknowledged"

    # Third read returns nothing
    assert org_bus.read_durable_inbox(cid, inbox_dir=inbox_dir) == []


def test_concurrent_inbox_consumption_lock_protected(tmp_path: pathlib.Path) -> None:
    cid = "44444444-4444-4444-8444-444444444444"
    inbox_dir = tmp_path / ".ops" / "bus_inbox"
    for i in range(5):
        _write_inbox_msg(
            inbox_dir,
            cid,
            f"{i:03d}",
            f"concurrent-msg-{i}",
            message_id=f"cm-{i}",
        )

    def _consume() -> list[dict[str, Any]]:
        return org_bus.read_durable_inbox(cid, inbox_dir=inbox_dir, full=True, ack=True)

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: _consume(), range(4)))

    all_delivered = [item for batch in results for item in batch]
    assert all_delivered
    assert len(all_delivered) == len({item["message"] for item in all_delivered})
    assert {item["message"] for item in all_delivered} == {f"concurrent-msg-{i}" for i in range(5)}


def test_parent_child_handoff_and_durable_inbox_delivery(tmp_path: pathlib.Path) -> None:
    child_cid = "55555555-5555-4555-8555-555555555555"
    ops_dir = tmp_path / ".ops"
    inbox_dir = ops_dir / "bus_inbox"
    _write_inbox_msg(
        inbox_dir,
        child_cid,
        "001_handoff",
        "Successor handoff: take over lane W5",
        sender="parent-l2",
        kind="successor_handoff",
        message_id="handoff-1",
    )

    items = org_bus.read_durable_inbox(child_cid, inbox_dir=inbox_dir, full=True, ack=True)
    assert len(items) == 1
    assert "Successor handoff: take over lane W5" in items[0]["message"]
    assert items[0]["sender"] == "parent-l2"
    assert items[0]["kind"] == "successor_handoff"
    assert items[0]["status"] == "acknowledged"


# ---------------------------------------------------------------------------
# 4. CLI `bus inbox --cid <cid> --full --ack` and `--conversation-id` (§4)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("use_conv_id_flag", [False, True])
def test_cmd_inbox_full_ack_cli(
    tmp_path: pathlib.Path,
    use_conv_id_flag: bool,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cid = "66666666-6666-4666-8666-666666666666"
    ops_dir = tmp_path / ".ops"
    p = _write_inbox_msg(
        ops_dir / "bus_inbox",
        cid,
        "001",
        "Full CLI message body " + ("Z" * 4500),
        status="notified",
        message_id="cli-1",
    )

    flag = "--conversation-id" if use_conv_id_flag else "--cid"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "inbox",
            flag,
            cid,
            "--inbox-dir",
            str(ops_dir / "bus_inbox"),
            "--full",
            "--ack",
            "--json",
        ],
    )
    rc = org_bus.main()
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["acked"] is True
    assert out["full"] is True
    assert out["count"] == 1
    assert len(out["messages"]) == 1
    assert out["messages"][0]["status"] == "acknowledged"
    assert "Full CLI message body" in out["messages"][0]["message"]
    assert json.loads(p.read_text(encoding="utf-8"))["status"] == "acknowledged"


# ---------------------------------------------------------------------------
# 5. Watch Restoration CLI & Hook Integration (§5)
# ---------------------------------------------------------------------------


def test_cmd_watch_restore_delegates_to_supervisor(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[dict[str, Any]] = []

    def _fake_restore(*, ops_dir: str | None = None, repo_root: str | None = None) -> dict[str, Any]:
        calls.append({"ops_dir": ops_dir, "repo_root": repo_root})
        return {"restored": 2, "watches": ["w1", "w2"]}

    monkeypatch.setattr(org_bus.org_bus_supervisor, "restore_persisted_watches", _fake_restore)

    args = argparse.Namespace(
        restore=True,
        ops_dir=str(tmp_path / ".ops"),
        repo_root=str(tmp_path),
    )
    rc = org_bus.cmd_watch(args)
    assert rc == 0
    assert len(calls) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["restored"] == 2


@pytest.mark.parametrize("hook_name", ["pcp_recovery_hook"])
def test_hook_watch_recovery_integration(
    tmp_path: pathlib.Path,
    hook_name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hook = _load_hook(hook_name)
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    watches_path = ops_dir / "bus_watches.json"
    watches_path.write_text(
        json.dumps({"watches": [{"conversation_id": "cid-watch-1", "status": "active"}]}),
        encoding="utf-8",
    )

    restore_calls: list[Any] = []

    class _FakeSupervisor:
        @staticmethod
        def restore_persisted_watches(ws: pathlib.Path) -> dict[str, Any]:
            restore_calls.append(ws)
            return {"restored": 1}

    monkeypatch.setattr(hook, "_load_script_module", lambda name: _FakeSupervisor())

    payload = {"cwd": str(tmp_path), "workspacePaths": [str(tmp_path)]}
    res = hook._check_bus_watches(payload)
    assert "[ACTIVE BUS WATCHES]" in res
    assert "fractalpus bus watch --cid cid-watch-1" in res
    assert len(restore_calls) == 1


def test_session_start_capability_index_wiring(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import types

    session_start = _load_hook("session_start")
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".ops" / "CURRENT.md").write_text("# Current\nwave 5\n", encoding="utf-8")
    (tmp_path / ".ops" / "MISSION.json").write_text(
        json.dumps(
            {
                "status": "active",
                "scope_repo": str(tmp_path.resolve()),
                "superseded_by": None,
                "revision": 1,
                "authorized_by": "test",
                "updated_utc": "2026-12-24T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    calls: list[tuple[Any, Any]] = []

    def _build_with_prompt_block(ws_root: Any, *, task_context: str = "") -> dict[str, Any]:
        calls.append((ws_root, task_context))
        return {"prompt_block": "[CAPABILITY] prompt_block_ok"}

    fake_mod = types.ModuleType("fractalpus.capability_discovery")
    fake_mod.build_action_time_capability_index = _build_with_prompt_block  # type: ignore[attr-defined]
    import fractalpus as _fp

    monkeypatch.setitem(sys.modules, "fractalpus.capability_discovery", fake_mod)
    monkeypatch.setattr(_fp, "capability_discovery", fake_mod, raising=False)
    monkeypatch.setattr(session_start.pcp_engine, "resolve_workspace_root", lambda cwd, ws_paths: tmp_path)

    payload = {"cwd": str(tmp_path), "workspacePaths": [str(tmp_path)], "prompt": "do wave 5"}
    res1 = session_start.build_session_injection(payload)
    assert len(calls) == 1
    assert "[CAPABILITY] prompt_block_ok" in json.dumps(res1)

    # TypeError fallback when task_context is not accepted, and compact hint fallback
    def _build_legacy(ws_root: Any) -> dict[str, Any]:
        calls.append((ws_root, "<legacy>"))
        return {"decision_hints": ["use smartscript X"]}

    fake_mod.build_action_time_capability_index = _build_legacy  # type: ignore[attr-defined]
    res2 = session_start.build_session_injection(payload)
    assert len(calls) >= 2
    assert "[CAPABILITY INDEX] use smartscript X" in json.dumps(res2)


def test_pcp_recovery_capability_hints_and_ledger_dedupe(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import types

    pcp_hook = _load_hook("pcp_recovery_hook")
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)

    ledger_calls: list[dict[str, Any]] = []

    def _build_legacy(ws_root: Any) -> dict[str, Any]:
        return {"decision_hints": ["prefer capability Y"]}

    def _record_event(ws_root: Any, **kwargs: Any) -> None:
        ledger_calls.append({"ws_root": ws_root, **kwargs})

    fake_mod = types.ModuleType("fractalpus.capability_discovery")
    fake_mod.build_action_time_capability_index = _build_legacy  # type: ignore[attr-defined]
    fake_mod.record_capability_event = _record_event  # type: ignore[attr-defined]
    import fractalpus as _fp

    monkeypatch.setitem(sys.modules, "fractalpus.capability_discovery", fake_mod)
    monkeypatch.setattr(_fp, "capability_discovery", fake_mod, raising=False)

    state: dict[str, Any] = {}
    out1 = pcp_hook._build_and_record_capability_hints(tmp_path, "conv-1", "msg-9", "task ctx", state)
    out2 = pcp_hook._build_and_record_capability_hints(tmp_path, "conv-1", "msg-9", "task ctx", state)

    assert "prefer capability Y" in out1
    assert out1 == out2
    assert len(ledger_calls) == 1
    assert ledger_calls[0]["stage"] == "discovered"
    assert ledger_calls[0]["execution_id"] == "pcp:conv-1:msg-9"
    assert ledger_calls[0]["ledger_path"] == tmp_path / ".ops" / "capability_ledger.jsonl"


def test_org_bus_format_capability_hints_header(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import types

    def _build_idx(ws_root: Any, *, task_context: str = "") -> dict[str, Any]:
        return {"decision_hints": ["hint A", "hint B"]}

    fake_mod = types.ModuleType("fractalpus.capability_discovery")
    fake_mod.build_action_time_capability_index = _build_idx  # type: ignore[attr-defined]
    import fractalpus as _fp

    monkeypatch.setitem(sys.modules, "fractalpus.capability_discovery", fake_mod)
    monkeypatch.setattr(_fp, "capability_discovery", fake_mod, raising=False)

    header = org_bus._format_capability_hints_header(tmp_path, task_context="launch brief")
    assert "## Situational Capability Hints" in header
    assert "- hint A" in header
    assert "- hint B" in header
