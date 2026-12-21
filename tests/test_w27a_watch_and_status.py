"""Unit tests for Wave 27-A (`scripts/org_bus.py`): watch and status fixes."""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import org_bus  # noqa: E402


def _write_json(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _write_done(path: Path, *, cid: str, slot: str) -> Path:
    deliverable = path.parent / "deliverable.md"
    deliverable.parent.mkdir(parents=True, exist_ok=True)
    deliverable.write_text("ok\n", encoding="utf-8")
    return _write_json(
        path,
        {
            "status": "completed",
            "conversation_id": cid,
            "slot": slot,
            "deliverable_path": str(deliverable),
            "completed_utc": "2026-12-21T00:00:00Z",
            "summary": "done",
        },
    )


def _make_watch_args(
    *,
    parent_cid: str,
    shifts_dir: Path,
    only_done: bool = False,
    poll_interval: float = 0.02,
    max_wait: float = 0.5,
    stall_seconds: float = 0.05,
    swarm_idle_grace: float = 0.05,
) -> argparse.Namespace:
    return argparse.Namespace(
        parent_cid=parent_cid,
        manifest="",
        repo_root="",
        shifts_dir=str(shifts_dir),
        only_done=only_done,
        poll_interval=poll_interval,
        max_wait=max_wait,
        stall_seconds=stall_seconds,
        swarm_idle_grace=swarm_idle_grace,
    )


def _last_json(output: str) -> dict[str, Any]:
    lines = [ln.strip() for ln in output.splitlines() if ln.strip()]
    assert lines, "Expected JSON output line"
    return json.loads(lines[-1])


# ---------------------------------------------------------------------------
# 1. _watch_parent_cid scans *.json and */pcp_card.json and dedups by cid
# ---------------------------------------------------------------------------


def test_watch_parent_cid_scans_top_and_subdir_cards_dedups_by_cid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    parent_cid = "00000000-0000-4000-8000-000000000001"
    cid_a = "00000000-0000-4000-8000-000000000011"
    cid_b = "00000000-0000-4000-8000-000000000012"
    shifts_dir = tmp_path / "shifts"

    done_a = _write_done(shifts_dir / "slot-a" / "DONE.json", cid=cid_a, slot="slot-a")
    done_b = _write_done(shifts_dir / "slot-b" / "DONE.json", cid=cid_b, slot="slot-b")

    # Top-level card for cid_a
    _write_json(
        shifts_dir / f"{cid_a}.json",
        {
            "conversation_id": cid_a,
            "parent_conversation_id": parent_cid,
            "slot": "slot-a",
            "done_sentinel": str(done_a),
        },
    )
    # Duplicate subdir card for cid_a
    _write_json(
        shifts_dir / "slot-a" / "pcp_card.json",
        {
            "conversation_id": cid_a,
            "parent_conversation_id": parent_cid,
            "slot": "slot-a",
            "done_sentinel": str(done_a),
        },
    )
    # Subdir-only card for cid_b
    _write_json(
        shifts_dir / "slot-b" / "pcp_card.json",
        {
            "conversation_id": cid_b,
            "parent_conversation_id": parent_cid,
            "slot": "slot-b",
            "done_sentinel": str(done_b),
        },
    )

    monkeypatch.setattr(org_bus, "get_conv_state", lambda _cid: "IDLE")

    args = _make_watch_args(parent_cid=parent_cid, shifts_dir=shifts_dir)
    rc = org_bus._watch_parent_cid(args)
    payload = _last_json(capsys.readouterr().out)

    assert rc == 0
    assert payload["event"] == "ALL_DONE"
    assert payload["count"] == 2


# ---------------------------------------------------------------------------
# 2. only_done=True ignores missing_done_json stall and emits ALL_DONE / TIMEOUT
# ---------------------------------------------------------------------------


def test_watch_parent_cid_only_done_ignores_missing_done_and_times_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    parent_cid = "00000000-0000-4000-8000-000000000002"
    cid = "00000000-0000-4000-8000-000000000021"
    shifts_dir = tmp_path / "shifts"
    done_path = shifts_dir / "slot-wait" / "DONE.json"

    _write_json(
        shifts_dir / f"{cid}.json",
        {
            "conversation_id": cid,
            "parent_conversation_id": parent_cid,
            "slot": "slot-wait",
            "done_sentinel": str(done_path),
        },
    )

    monkeypatch.setattr(org_bus, "get_conv_state", lambda _cid: "IDLE")
    monkeypatch.setattr(org_bus, "_detect_delivery_failure", lambda _cid, _dp: "missing_done_json")

    # Sub-case A: DONE.json appears on the second poll -> ALL_DONE (rc == 0)
    real_sleep = time.sleep
    polls = {"n": 0}

    def _sleep_and_write_done(secs: float) -> None:
        polls["n"] += 1
        if polls["n"] == 1:
            _write_done(done_path, cid=cid, slot="slot-wait")
        real_sleep(min(secs, 0.01))

    monkeypatch.setattr(org_bus.time, "sleep", _sleep_and_write_done)
    args = _make_watch_args(
        parent_cid=parent_cid,
        shifts_dir=shifts_dir,
        only_done=True,
        poll_interval=0.01,
        max_wait=0.5,
    )
    rc_done = org_bus._watch_parent_cid(args)
    out_done = _last_json(capsys.readouterr().out)
    assert rc_done == 0
    assert out_done["event"] == "ALL_DONE"

    # Sub-case B: DONE.json never appears -> TIMEOUT (rc == 0), never STALL_DELIVERY_FAILURE
    done_path.unlink()
    monkeypatch.setattr(org_bus.time, "sleep", lambda secs: real_sleep(min(secs, 0.01)))
    args_timeout = _make_watch_args(
        parent_cid=parent_cid,
        shifts_dir=shifts_dir,
        only_done=True,
        poll_interval=0.01,
        max_wait=0.05,
    )
    rc_timeout = org_bus._watch_parent_cid(args_timeout)
    out_timeout = _last_json(capsys.readouterr().out)
    assert rc_timeout == 0
    assert out_timeout["event"] == "TIMEOUT"


# ---------------------------------------------------------------------------
# 3. only_done=True still fails fast on real recipient_not_found error
# ---------------------------------------------------------------------------


def test_watch_parent_cid_only_done_fails_fast_on_recipient_not_found(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    parent_cid = "00000000-0000-4000-8000-000000000003"
    cid = "00000000-0000-4000-8000-000000000031"
    shifts_dir = tmp_path / "shifts"
    done_path = shifts_dir / "slot-bad" / "DONE.json"

    _write_json(
        shifts_dir / f"{cid}.json",
        {
            "conversation_id": cid,
            "parent_conversation_id": parent_cid,
            "slot": "slot-bad",
            "done_sentinel": str(done_path),
        },
    )

    monkeypatch.setattr(org_bus, "get_conv_state", lambda _cid: "IDLE")
    monkeypatch.setattr(org_bus, "_detect_delivery_failure", lambda _cid, _dp: "recipient_not_found")

    args = _make_watch_args(
        parent_cid=parent_cid,
        shifts_dir=shifts_dir,
        only_done=True,
        poll_interval=0.01,
        max_wait=0.5,
    )
    rc = org_bus._watch_parent_cid(args)
    payload = _last_json(capsys.readouterr().out)

    assert rc == 1
    assert payload["event"] == "STALL_DELIVERY_FAILURE"
    assert payload["reason"] == "recipient_not_found"


# ---------------------------------------------------------------------------
# 4. only_done=False treats recent transcript.jsonl / tasks/*.log as active
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("activity_rel", ["transcript.jsonl", "tasks/worker.log"])
def test_watch_parent_cid_recent_brain_activity_prevents_false_stall(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    activity_rel: str,
) -> None:
    parent_cid = "00000000-0000-4000-8000-000000000004"
    cid = "00000000-0000-4000-8000-000000000041"
    shifts_dir = tmp_path / "shifts"
    done_path = shifts_dir / "slot-active" / "DONE.json"

    _write_json(
        shifts_dir / f"{cid}.json",
        {
            "conversation_id": cid,
            "parent_conversation_id": parent_cid,
            "slot": "slot-active",
            "done_sentinel": str(done_path),
        },
    )

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    activity_file = tmp_path / ".gemini" / "antigravity" / "brain" / cid / activity_rel
    activity_file.parent.mkdir(parents=True, exist_ok=True)
    activity_file.write_text("active\n", encoding="utf-8")

    monkeypatch.setattr(org_bus, "get_conv_state", lambda _cid: "IDLE")
    monkeypatch.setattr(org_bus, "_detect_delivery_failure", lambda _cid, _dp: "missing_done_json")

    args = _make_watch_args(
        parent_cid=parent_cid,
        shifts_dir=shifts_dir,
        only_done=False,
        poll_interval=0.02,
        max_wait=0.08,
        stall_seconds=5.0,
        swarm_idle_grace=5.0,
    )
    rc = org_bus._watch_parent_cid(args)
    payload = _last_json(capsys.readouterr().out)

    assert rc == 0
    assert payload["event"] == "TIMEOUT"


# ---------------------------------------------------------------------------
# 5. only_done=False emits STALL_DELIVERY_FAILURE after idle grace window
# ---------------------------------------------------------------------------


def test_watch_parent_cid_emits_stall_after_idle_grace_without_activity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    parent_cid = "00000000-0000-4000-8000-000000000005"
    cid = "00000000-0000-4000-8000-000000000051"
    shifts_dir = tmp_path / "shifts"
    done_path = shifts_dir / "slot-stalled" / "DONE.json"

    _write_json(
        shifts_dir / f"{cid}.json",
        {
            "conversation_id": cid,
            "parent_conversation_id": parent_cid,
            "slot": "slot-stalled",
            "done_sentinel": str(done_path),
        },
    )

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(org_bus, "get_conv_state", lambda _cid: "IDLE")
    monkeypatch.setattr(org_bus, "_detect_delivery_failure", lambda _cid, _dp: "missing_done_json")

    args = _make_watch_args(
        parent_cid=parent_cid,
        shifts_dir=shifts_dir,
        only_done=False,
        poll_interval=0.02,
        max_wait=1.0,
        stall_seconds=0.05,
        swarm_idle_grace=0.05,
    )
    rc = org_bus._watch_parent_cid(args)
    payload = _last_json(capsys.readouterr().out)

    assert rc == 1
    assert payload["event"] == "STALL_DELIVERY_FAILURE"
    assert payload["reason"] == "missing_done_json"


# ---------------------------------------------------------------------------
# 6. _load_shift_cards_map and cmd_status skip blank/corrupt entries
# ---------------------------------------------------------------------------


def test_load_shift_cards_map_and_cmd_status_skip_blank_ghost_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    valid_cid = "00000000-0000-4000-8000-000000000061"

    # Valid card
    _write_json(
        shifts_dir / f"{valid_cid}.json",
        {"conversation_id": valid_cid, "slot": "slot-valid", "title": "Valid"},
    )
    # Blank / ghost cards missing both slot and conversation_id
    _write_json(shifts_dir / "blank.json", {})
    _write_json(shifts_dir / "slot-empty" / "pcp_card.json", {"slot": "", "conversation_id": ""})
    # Corrupt JSON
    (shifts_dir / "corrupt.json").write_text("{not valid json", encoding="utf-8")

    cards = org_bus._load_shift_cards_map(shifts_dir)
    assert valid_cid in cards
    assert "blank" not in cards
    assert "" not in cards

    # Manifest containing blank/corrupt entries alongside one valid entry
    manifest = _write_json(
        tmp_path / "manifest.json",
        {
            "conversations": [
                {},
                {"slot": "", "conversation_id": ""},
                {"conversation_id": valid_cid, "slot": "slot-valid", "title": "Valid"},
                {"slot": "slot-only"},
            ]
        },
    )

    monkeypatch.setattr(org_bus, "get_conv_state", lambda _cid: "IDLE")
    monkeypatch.setattr(org_bus, "get_budget_ledger_summary", lambda: {})
    monkeypatch.setattr(org_bus, "get_cs_circuit_summary", lambda: {})

    status_args = argparse.Namespace(
        manifest=str(manifest),
        shifts_dir=str(shifts_dir),
        repo_root="",
        include_retired=True,
        all=True,
        max_age_hours=24.0,
        tree=False,
        json=True,
        ascii=False,
    )
    rc = org_bus.cmd_status(status_args)
    payload = json.loads(capsys.readouterr().out)

    assert rc == 0
    rows = payload if isinstance(payload, list) else payload.get("rows", [])
    assert len(rows) == 2
    for row in rows:
        assert row.get("slot") or row.get("conversation_id")
