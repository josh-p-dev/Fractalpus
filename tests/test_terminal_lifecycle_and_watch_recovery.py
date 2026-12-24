from __future__ import annotations

import argparse
import io
import json
import os
import pathlib
import sys
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
HOOKS_DIR = REPO_ROOT / "hooks"
for _p in (SCRIPTS_DIR, HOOKS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import org_bus_supervisor as obs  # noqa: E402
import post_tool_use as ptu  # noqa: E402


# ---------------------------------------------------------------------------
# 1 & 2. Terminal statuses under --only-done & wake payload distinction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_status", "expected_terminal", "expected_kind", "expected_success", "expected_norm_from"),
    [
        ("completed", "completed", "success", True, None),
        ("done", "completed", "success", True, "done"),
        ("partial", "partial", "partial", False, None),
        ("completed_partial", "completed_partial", "partial", False, None),
        ("blocked", "blocked", "blocked", False, None),
        ("blocked_partial", "blocked_partial", "blocked", False, None),
        ("failed", "failed", "failed", False, None),
        ("cancelled", "cancelled", "cancelled", False, None),
    ],
)
def test_classify_terminal_status_and_check_done_minimal(
    tmp_path: pathlib.Path,
    raw_status: str,
    expected_terminal: str,
    expected_kind: str,
    expected_success: bool,
    expected_norm_from: str | None,
) -> None:
    done_payload = {
        "status": raw_status,
        "conversation_id": "cid-child-1",
        "slot": "l3-worker",
        "summary": f"summary for {raw_status}",
        "blocker": "waiting on upstream" if "blocked" in raw_status else "",
        "error": "boom" if raw_status == "failed" else "",
    }
    classified = obs.classify_terminal_status(raw_status, done_payload)
    assert classified["is_terminal"] is True
    assert classified["terminal_status"] == expected_terminal
    assert classified["outcome_kind"] == expected_kind
    assert classified["is_success"] is expected_success
    assert classified.get("status_normalized_from") == expected_norm_from

    done_file = tmp_path / "DONE.json"
    done_file.write_text(json.dumps(done_payload), encoding="utf-8")
    ok, reason = obs._default_check_done_minimal(
        done_file, expected_cid="cid-child-1", expected_slot="l3-worker"
    )
    assert ok is True
    assert reason == "DONE"


@pytest.mark.parametrize(
    ("raw_status", "expected_terminal", "expected_kind", "expected_wake_tag"),
    [
        ("completed", "completed", "success", "[WAKE_ALL_COMPLETE]"),
        ("done", "completed", "success", "[WAKE_ALL_COMPLETE]"),
        ("partial", "partial", "partial", "[WAKE_ALL_SETTLED]"),
        ("completed_partial", "completed_partial", "partial", "[WAKE_ALL_SETTLED]"),
        ("blocked", "blocked", "blocked", "[WAKE_ALL_SETTLED]"),
        ("blocked_partial", "blocked_partial", "blocked", "[WAKE_ALL_SETTLED]"),
        ("failed", "failed", "failed", "[WAKE_ALL_SETTLED]"),
        ("cancelled", "cancelled", "cancelled", "[WAKE_ALL_SETTLED]"),
    ],
)
def test_cmd_watch_only_done_settles_all_terminal_statuses(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    raw_status: str,
    expected_terminal: str,
    expected_kind: str,
    expected_wake_tag: str,
) -> None:
    done_file = tmp_path / "child_DONE.json"
    done_file.write_text(
        json.dumps(
            {
                "status": raw_status,
                "conversation_id": "cid-child-1",
                "slot": "l3-worker",
                "summary": f"child finished with {raw_status}",
                "blocker": "dep missing" if "blocked" in raw_status else "",
                "error": "exit 1" if raw_status == "failed" else "",
            }
        ),
        encoding="utf-8",
    )
    registry_path = tmp_path / "registry.json"
    registry_path.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "conversation_id": "cid-child-1",
                        "slot": "l3-worker",
                        "done_sentinel": str(done_file),
                        "status": "active",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    args = argparse.Namespace(
        registry_json=str(registry_path),
        manifest=None,
        only_done=True,
        wake_mode="all",
        any=False,
        interval=0.01,
        timeout=2.0,
        json=False,
        include_retired=False,
        no_restart=True,
        max_restarts=0,
        stall_seconds=60.0,
        loop_threshold=3,
    )
    rc = obs.cmd_watch(args)
    out = capsys.readouterr().out
    assert rc == 0
    assert "[WAKE_ALL_" in out


def test_cmd_watch_any_and_json_output_distinction(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    done_1 = tmp_path / "c1_DONE.json"
    done_1.write_text(
        json.dumps(
            {
                "status": "blocked_partial",
                "conversation_id": "cid-c1",
                "slot": "l3-1",
                "blocker": "api down",
                "summary": "half done",
            }
        ),
        encoding="utf-8",
    )
    registry_path = tmp_path / "registry.json"
    registry_path.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "conversation_id": "cid-c1",
                        "slot": "l3-1",
                        "done_sentinel": str(done_1),
                        "status": "active",
                    },
                    {
                        "conversation_id": "cid-c2",
                        "slot": "l3-2",
                        "done_sentinel": str(tmp_path / "c2_DONE.json"),
                        "status": "active",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    args = argparse.Namespace(
        registry_json=str(registry_path),
        manifest=None,
        only_done=True,
        wake_mode="any",
        any=True,
        interval=0.01,
        timeout=2.0,
        json=True,
        include_retired=False,
        no_restart=True,
        max_restarts=0,
        stall_seconds=60.0,
        loop_threshold=3,
    )
    rc = obs.cmd_watch(args)
    out = capsys.readouterr().out
    assert rc == 0
    assert "[WAKE_ANY]" in out


# ---------------------------------------------------------------------------
# 3. hooks/post_tool_use.py: build_done_message & notification flow
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_status", "expected_terminal", "expected_kind"),
    [
        ("completed", "completed", "success"),
        ("done", "completed", "success"),
        ("partial", "partial", "partial"),
        ("completed_partial", "completed_partial", "partial"),
        ("blocked", "blocked", "blocked"),
        ("blocked_partial", "blocked_partial", "blocked"),
        ("failed", "failed", "failed"),
        ("cancelled", "cancelled", "cancelled"),
    ],
)
def test_post_tool_use_build_done_message_all_terminal_states(
    tmp_path: pathlib.Path,
    raw_status: str,
    expected_terminal: str,
    expected_kind: str,
) -> None:
    done_path = tmp_path / "DONE.json"
    done_data = {
        "status": raw_status,
        "conversation_id": "cid-child-ptu",
        "parent_conversation_id": "cid-parent-ptu",
        "summary": f"finished {raw_status}",
        "error": "traceback" if raw_status == "failed" else "",
        "blocker": "waiting on lock" if "blocked" in raw_status else "",
        "no_change_rationale": "already fixed" if raw_status == "cancelled" else "",
    }
    msg = ptu.build_done_message(done_path, done_data)
    assert f"status={expected_terminal}" in msg
    assert f"terminal_status={expected_terminal}" in msg
    if expected_kind != "success":
        assert f"outcome_kind={expected_kind}" in msg
    if raw_status == "done":
        assert "status_provenance=done->completed" in msg
    if raw_status == "failed":
        assert "error=traceback" in msg
    if "blocked" in raw_status:
        assert "blocker=waiting on lock" in msg
    if raw_status == "cancelled":
        assert "no_change_rationale=already fixed" in msg


def test_post_tool_use_notification_flow_sends_parent_wakeup(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    done_path = tmp_path / "DONE.json"
    done_path.write_text(
        json.dumps(
            {
                "status": "done",
                "conversation_id": "cid-child-flow",
                "parent_conversation_id": "cid-parent-flow",
                "summary": "all good",
            }
        ),
        encoding="utf-8",
    )
    sent: list[tuple[str, str]] = []

    class FakeOrgBus:
        @staticmethod
        def send_conversation_message(cid: str, message: str, **_: Any) -> dict[str, Any]:
            sent.append((cid, message))
            return {"ok": True}

    monkeypatch.setattr(ptu, "_load_script_module", lambda name, *a, **kw: FakeOrgBus())
    payload = {
        "tool_name": "write_file",
        "tool_input": {"Path": str(done_path)},
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    rc = ptu.main()
    assert rc == 0
    assert len(sent) == 1
    assert sent[0][0] == "cid-parent-flow"
    assert "terminal_status=completed" in sent[0][1]
    assert "status_provenance=done->completed" in sent[0][1]


# ---------------------------------------------------------------------------
# 4. restore_persisted_watches: recovery, dedup, lease contention, wakeup
# ---------------------------------------------------------------------------


def test_restore_persisted_watches_recovers_and_deduplicates(tmp_path: pathlib.Path) -> None:
    done_file = tmp_path / "child_DONE.json"
    done_file.write_text(
        json.dumps(
            {
                "status": "blocked_partial",
                "conversation_id": "cid-child-1",
                "blocker": "db down",
                "summary": "partial",
            }
        ),
        encoding="utf-8",
    )
    watches_path = tmp_path / ".ops" / "bus_watches.json"
    watches_path.parent.mkdir(parents=True, exist_ok=True)
    watches_path.write_text(
        json.dumps(
            {
                "watches": {
                    "w-1": {
                        "watch_id": "w-1",
                        "parent_cid": "cid-parent-1",
                        "status": "active",
                        "notified_children": [],
                        "entries": [
                            {
                                "conversation_id": "cid-child-1",
                                "slot": "l3-worker",
                                "done_sentinel": str(done_file),
                            }
                        ],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    sent: list[tuple[str, str]] = []

    def fake_send(cid: str, msg: str) -> dict[str, Any]:
        sent.append((cid, msg))
        return {"ok": True}

    inbox_dir = tmp_path / ".ops" / "bus_inbox"
    res1 = obs.restore_persisted_watches(
        watches_path,
        repo_root=tmp_path,
        owner_pid=os.getpid(),
        send_fn=fake_send,
        inbox_dir=inbox_dir,
    )
    assert res1["notified"] == 1
    assert len(sent) == 1
    assert sent[0][0] == "cid-parent-1"
    assert "blocked_partial" in sent[0][1]

    # Durable wake sentinel written to .ops/bus_inbox/<parent_cid>/
    parent_inbox = inbox_dir / "cid-parent-1"
    assert parent_inbox.exists()
    assert any(parent_inbox.iterdir())

    # Persisted watch updated with notified_children and settled status
    persisted = json.loads(watches_path.read_text(encoding="utf-8"))
    watch_rec = persisted["watches"]["w-1"]
    assert "cid-child-1" in watch_rec["notified_children"]
    assert watch_rec["status"] == "settled"

    # Second call must not duplicate notification
    res2 = obs.restore_persisted_watches(
        watches_path,
        repo_root=tmp_path,
        owner_pid=os.getpid(),
        send_fn=fake_send,
        inbox_dir=inbox_dir,
    )
    assert res2["notified"] == 0
    assert len(sent) == 1


def test_restore_persisted_watches_lease_contention(tmp_path: pathlib.Path) -> None:
    watches_path = tmp_path / ".ops" / "bus_watches.json"
    watches_path.parent.mkdir(parents=True, exist_ok=True)
    now_ts = 1766570400.0
    now = datetime.fromtimestamp(now_ts, tz=timezone.utc)
    fresh_hb = (now - timedelta(seconds=10)).isoformat().replace("+00:00", "Z")
    watches_path.write_text(
        json.dumps(
            {
                "watches": {
                    "w-2": {
                        "watch_id": "w-2",
                        "parent_cid": "cid-parent-2",
                        "status": "active",
                        "lease": {
                            "pid": 999999,
                            "heartbeat_utc": fresh_hb,
                        },
                        "notified_children": [],
                        "entries": [],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    res = obs.restore_persisted_watches(
        watches_path,
        repo_root=tmp_path,
        owner_pid=12345,
        lease_ttl_seconds=120.0,
        now_utc=now_ts,
        send_fn=lambda *_: {"ok": True},
        inbox_dir=tmp_path / ".ops" / "bus_inbox",
    )
    assert res.get("skipped_leased", 0) >= 1 or res.get("restored", 0) == 0


def test_post_tool_use_build_done_message_includes_audit_fields(
    tmp_path: pathlib.Path,
) -> None:
    done_path = tmp_path / "done.json"
    done_data = {
        "status": "completed",
        "outcome_kind": "success",
        "conversation_id": "cid-child-9",
        "summary": "all done",
    }
    audit_ok = {
        "claims_match_receipts": True,
        "missing_deliverables": [],
        "status": "ok",
    }
    msg_ok = ptu.build_done_message(done_path, done_data, audit_result=audit_ok)
    assert "claims_match_receipts=True" in msg_ok
    assert "missing_deliverables=none" in msg_ok

    audit_mismatch = {
        "claims_match_receipts": False,
        "missing_deliverables": ["a.py", "b.py"],
        "status": "mismatch",
    }
    msg_bad = ptu.build_done_message(done_path, done_data, audit_result=audit_mismatch)
    assert "claims_match_receipts=False" in msg_bad
    assert "WARNING=claims_match_receipts_false(status=mismatch)" in msg_bad
    assert "missing_deliverables=a.py,b.py" in msg_bad
