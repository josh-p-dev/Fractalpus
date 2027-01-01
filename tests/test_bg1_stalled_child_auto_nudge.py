"""Behavioral tests for stalled-child auto-nudge & wake.py wiring (BG-1 #8165)."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.bus import wake
from fractalpus.bus.stalled_child_auto_nudge import (
    detect_stalled_children,
    nudge_stalled_children,
)

CID_FRESH = "11111111-1111-1111-1111-111111111111"
CID_STALLED_A = "22222222-2222-2222-2222-222222222222"
CID_STALLED_B = "33333333-3333-3333-3333-333333333333"
CID_RETIRED = "44444444-4444-4444-4444-444444444444"
CID_ENDED_TITLE = "55555555-5555-5555-5555-555555555555"


class _FakeOrgBus:
    def __init__(self, fail_cids: set[str] | None = None) -> None:
        self.fail_cids = fail_cids or set()
        self.sent: list[tuple[str, str]] = []

    def send_conversation_message(self, cid: str, text: str) -> dict[str, Any]:
        if cid in self.fail_cids:
            raise RuntimeError(f"boom:{cid}")
        self.sent.append((cid, text))
        return {"ok": True, "sent": True, "conversation_id": cid}


def _write_card(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_detect_stalled_filters_fresh_terminal_and_malformed(tmp_path: Path) -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    active_dir = tmp_path / "active"

    _write_card(
        active_dir / "fresh.json",
        {
            "conversation_id": CID_FRESH,
            "slot": "fresh",
            "status": "active",
            "last_heartbeat_utc": (now - timedelta(seconds=60)).isoformat(),
        },
    )
    _write_card(
        active_dir / "stalled.json",
        {
            "conversation_id": CID_STALLED_A,
            "slot": "stalled-a",
            "status": "active",
            "heartbeat_utc": (now - timedelta(seconds=1200)).isoformat(),
        },
    )
    _write_card(
        active_dir / "retired.json",
        {
            "conversation_id": CID_RETIRED,
            "slot": "retired",
            "status": "retired",
            "last_heartbeat_utc": (now - timedelta(seconds=5000)).isoformat(),
        },
    )
    _write_card(
        active_dir / "ended_title.json",
        {
            "conversation_id": CID_ENDED_TITLE,
            "slot": "ended",
            "title": "[SHIFT-ENDED] old lane",
            "last_heartbeat_utc": (now - timedelta(seconds=5000)).isoformat(),
        },
    )
    (active_dir / "malformed.json").write_text("{not-json", encoding="utf-8")
    (active_dir / "manifest.json").write_text(json.dumps({"skip": True}), encoding="utf-8")

    errors: list[dict[str, str]] = []
    stalled = detect_stalled_children(
        shifts_dir=str(tmp_path),
        stall_seconds=900.0,
        now_utc=now,
        errors=errors,
    )

    assert [c["conversation_id"] for c in stalled] == [CID_STALLED_A]
    assert stalled[0]["heartbeat_source"] == "heartbeat_utc"
    assert stalled[0]["age_seconds"] == 1200.0
    assert len(errors) == 1
    assert "malformed.json" in errors[0]["card_file"]


def test_nudge_cooldown_and_atomic_receipt(tmp_path: Path) -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    receipt = tmp_path / "receipt.json"
    _write_card(
        tmp_path / "active" / "stalled.json",
        {
            "conversation_id": CID_STALLED_A,
            "slot": "stalled-a",
            "status": "active",
            "updated_utc": (now - timedelta(seconds=1500)).isoformat(),
        },
    )
    bus = _FakeOrgBus()

    first = nudge_stalled_children(
        shifts_dir=str(tmp_path),
        stall_seconds=900.0,
        cooldown_seconds=600.0,
        receipt_path=str(receipt),
        now_utc=now,
        org_bus_mod=bus,
    )
    assert first["ok"] is True
    assert first["nudged_count"] == 1
    assert len(bus.sent) == 1
    assert receipt.is_file()
    persisted = json.loads(receipt.read_text(encoding="utf-8"))
    assert persisted["last_nudged_utc_by_cid"][CID_STALLED_A] == now.isoformat()

    second = nudge_stalled_children(
        shifts_dir=str(tmp_path),
        stall_seconds=900.0,
        cooldown_seconds=600.0,
        receipt_path=str(receipt),
        now_utc=now + timedelta(seconds=120),
        org_bus_mod=bus,
    )
    assert second["nudged_count"] == 0
    assert len(bus.sent) == 1
    assert second["skipped"][0]["reason"] == "cooldown_active"


def test_nudge_error_isolation_and_dry_run(tmp_path: Path) -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    receipt = tmp_path / "receipt.json"
    _write_card(
        tmp_path / "active" / "a.json",
        {
            "conversation_id": CID_STALLED_A,
            "slot": "a",
            "status": "active",
            "created_utc": (now - timedelta(seconds=2000)).isoformat(),
        },
    )
    _write_card(
        tmp_path / "active" / "b.json",
        {
            "conversation_id": CID_STALLED_B,
            "slot": "b",
            "status": "active",
            "created_utc": (now - timedelta(seconds=2000)).isoformat(),
        },
    )
    bus = _FakeOrgBus(fail_cids={CID_STALLED_A})

    dry = nudge_stalled_children(
        shifts_dir=str(tmp_path),
        stall_seconds=900.0,
        dry_run=True,
        receipt_path=str(receipt),
        now_utc=now,
        org_bus_mod=bus,
    )
    assert dry["dry_run"] is True
    assert dry["nudged_count"] == 2
    assert bus.sent == []

    live = nudge_stalled_children(
        shifts_dir=str(tmp_path),
        stall_seconds=900.0,
        dry_run=False,
        receipt_path=str(receipt),
        now_utc=now,
        org_bus_mod=bus,
    )
    assert live["ok"] is False
    assert live["nudged_count"] == 1
    assert live["nudged"][0]["conversation_id"] == CID_STALLED_B
    assert len(live["errors"]) == 1
    assert live["errors"][0]["conversation_id"] == CID_STALLED_A


def test_wake_entrypoint_wires_stalled_only_and_preserves_all_active(
    tmp_path: Path, capsys: Any
) -> None:
    _write_card(
        tmp_path / "active" / "stalled.json",
        {
            "conversation_id": CID_STALLED_A,
            "slot": "stalled-a",
            "status": "active",
            "last_heartbeat_utc": "2020-01-01T00:00:00+00:00",
        },
    )
    receipt = tmp_path / "custom_receipt.json"
    bus = _FakeOrgBus()

    res = wake.wake_active_conversations(
        shifts_dir=str(tmp_path),
        stalled_only=True,
        stall_seconds=60.0,
        receipt_path=str(receipt),
        org_bus_mod=bus,
    )
    assert res["action"] == "stalled_child_auto_nudge"
    assert res["nudged_count"] == 1
    assert receipt.is_file()

    args = argparse.Namespace(
        all_active=False,
        stalled_only=True,
        stall_seconds=60.0,
        cooldown_seconds=600.0,
        receipt_path=str(tmp_path / "cli_receipt.json"),
        dry_run=True,
        message="",
        exclude=[],
        repo_root="",
        shifts_dir=str(tmp_path),
    )
    rc = wake._cmd_wake(args)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["action"] == "stalled_child_auto_nudge"
    assert out["dry_run"] is True
    assert out["nudged_count"] == 1

    # Missing both flags returns 2
    rc_missing = wake._cmd_wake(
        argparse.Namespace(all_active=False, stalled_only=False)
    )
    assert rc_missing == 2
