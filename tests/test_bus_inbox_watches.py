from __future__ import annotations

import argparse
import json
import pathlib
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import org_bus_supervisor as obs


def _write_shift_card(shifts_dir: pathlib.Path, cid: str, *, status: str = "active") -> pathlib.Path:
    shifts_dir.mkdir(parents=True, exist_ok=True)
    card_path = shifts_dir / f"{cid}.json"
    card_path.write_text(
        json.dumps(
            {
                "conversation_id": cid,
                "slot": "l2-test",
                "status": status,
                "archived": False,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return card_path


def test_retire_conversation_tree_draining_when_busy_and_force_overrides(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    root_cid = "cid-root-busy"
    custodian_cid = "cid-custodian-1"
    card_path = _write_shift_card(shifts_dir, root_cid)

    cs_calls: list[tuple[str, dict]] = []

    def fake_cs(action: str, payload: dict) -> dict:
        cs_calls.append((action, payload))
        return {"ok": True, "title": f"title-{root_cid}"}

    def busy_liveness(cid: str, sdir: pathlib.Path | None = None) -> dict:
        return {
            "swarm_busy": False,
            "children_busy": True,
            "has_active_descendants": True,
            "active_descendants": ["cid-child-1"],
            "active_children": ["cid-child-1"],
            "busy": True,
            "reason": "children_active",
        }

    # force=False -> transitions to draining, does NOT kill/archive live work
    res_drain = obs.retire_conversation_tree(
        root_cid,
        shifts_dir=str(shifts_dir),
        force=False,
        drain_custodian_cid=custodian_cid,
        retired_by="parent_cid",
        retire_reason="handover_with_active_children",
        check_child_liveness_fn=busy_liveness,
        call_cs_fn=fake_cs,
    )

    assert res_drain["status"] == "draining"
    assert res_drain["draining"] == root_cid
    assert res_drain["retired"] == ""
    assert res_drain["archived"] is False
    assert res_drain["drain_custodian_cid"] == custodian_cid
    assert res_drain["retired_by"] == "parent_cid"
    assert res_drain["retire_reason"] == "handover_with_active_children"
    assert cs_calls == []

    card_data = json.loads(card_path.read_text(encoding="utf-8"))
    assert card_data["status"] == "draining"
    assert card_data["drain_custodian_cid"] == custodian_cid
    assert card_data["retired_by"] == "parent_cid"
    assert card_data["retire_reason"] == "handover_with_active_children"

    # force=True -> overrides liveness check and retires/archives
    res_force = obs.retire_conversation_tree(
        root_cid,
        shifts_dir=str(shifts_dir),
        recursive=False,
        force=True,
        retired_by="operator",
        retire_reason="manual_force_retire",
        check_child_liveness_fn=busy_liveness,
        call_cs_fn=fake_cs,
    )

    assert res_force["retired"] == root_cid
    assert res_force["archived"] is True
    assert res_force["retired_by"] == "operator"
    assert res_force["retire_reason"] == "manual_force_retire"
    assert len(cs_calls) > 0

    card_after = json.loads(card_path.read_text(encoding="utf-8"))
    assert card_after["status"] == "retired"
    assert card_after["retired_by"] == "operator"
    assert card_after["retire_reason"] == "manual_force_retire"


@pytest.mark.parametrize("actor", ["parent_cid", "self_rotate", "operator", "watchdog"])
def test_retire_attribution_recorded_on_cards_and_receipts(tmp_path: pathlib.Path, actor: str) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    root_cid = f"cid-root-{actor}"
    card_path = _write_shift_card(shifts_dir, root_cid)

    def fake_cs(action: str, payload: dict) -> dict:
        return {"ok": True, "title": f"title-{root_cid}"}

    def idle_liveness(cid: str, sdir: pathlib.Path | None = None) -> dict:
        return {"busy": False, "swarm_busy": False, "children_busy": False, "active_descendants": [], "reason": "idle"}

    reason = f"reason-{actor}"
    receipt = obs.retire_conversation_tree(
        root_cid,
        shifts_dir=str(shifts_dir),
        recursive=False,
        retired_by=actor,
        retire_reason=reason,
        check_child_liveness_fn=idle_liveness,
        call_cs_fn=fake_cs,
    )

    assert receipt["retired"] == root_cid
    assert receipt["retired_by"] == actor
    assert receipt["retire_reason"] == reason

    card_data = json.loads(card_path.read_text(encoding="utf-8"))
    assert card_data["status"] == "retired"
    assert card_data["retired_by"] == actor
    assert card_data["retire_reason"] == reason


def test_cmd_watch_persists_bus_watches_and_marks_completed(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "repo_root": str(tmp_path),
                "shifts_dir": str(shifts_dir),
                "parent_conversation_id": "cid-parent-watch",
                "entries": [
                    {
                        "slot": "l3-worker",
                        "conversation_id": "cid-worker-1",
                        "done_marker": "DONE",
                        "done_sentinel": str(tmp_path / "DONE.json"),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    args = argparse.Namespace(
        manifest=[str(manifest_path)],
        registry_json=[],
        all_active=False,
        slots="",
        include_retired=False,
        shifts_dir=str(shifts_dir),
        wake_mode="all",
        only_done=True,
        interval=0.01,
        max_wait=5.0,
        stall_seconds=60.0,
        heartbeat_sec=0.0,
        events_jsonl="",
    )

    rc = obs.cmd_watch(
        args,
        get_conv_state_fn=lambda cid: "IDLE",
        has_recent_activity_fn=lambda cid, **kw: False,
        active_children_fn=lambda cid, sdir: [],
        check_done_fn=lambda *a, **kw: (True, "DONE"),
        sleep_fn=lambda s: None,
    )
    assert rc == 0

    watches_path = ops_dir / "bus_watches.json"
    assert watches_path.is_file()
    watches_data = json.loads(watches_path.read_text(encoding="utf-8"))
    watches_map = watches_data.get("watches", {})
    assert len(watches_map) == 1
    watch_entry = next(iter(watches_map.values()))
    assert watch_entry["parent_cid"] == "cid-parent-watch"
    assert watch_entry["manifest_path"] == str(manifest_path)
    assert watch_entry["mode"] == "all"
    assert watch_entry["status"] == "completed"
    assert watch_entry["created_utc"]


def test_cmd_watch_stalled_coordinator_recovery_detection(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    trigger_mode = "unread_wakes"
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    coord_cid = "cid-coord-stalled"
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "repo_root": str(tmp_path),
                "shifts_dir": str(shifts_dir),
                "entries": [
                    {
                        "slot": "l1-coord",
                        "conversation_id": coord_cid,
                        "done_marker": "DONE",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    events_jsonl = ops_dir / "watch_events.jsonl"
    args = argparse.Namespace(
        manifest=[str(manifest_path)],
        registry_json=[],
        all_active=False,
        slots="",
        include_retired=False,
        shifts_dir=str(shifts_dir),
        wake_mode="all",
        only_done=True,
        interval=0.01,
        max_wait=15.0,
        stall_seconds=5.0,
        heartbeat_sec=0.0,
        events_jsonl=str(events_jsonl),
    )

    clock = {"t": 0.0}

    def fake_monotonic() -> float:
        return clock["t"]

    def fake_sleep(sec: float) -> None:
        clock["t"] += 6.0

    def fake_active_children(cid: str, sdir: pathlib.Path | None) -> list[str]:
        return ["cid-child-active"] if trigger_mode == "children_busy" else []

    def fake_scan_inbox() -> dict[str, list[dict]]:
        if trigger_mode == "unread_wakes":
            return {coord_cid: [{"msg_id": "wake-1", "from": "cid-child-1"}]}
        return {}

    rc = obs.cmd_watch(
        args,
        get_conv_state_fn=lambda cid: "IDLE",
        has_recent_activity_fn=lambda cid, **kw: False,
        active_children_fn=fake_active_children,
        check_done_fn=lambda e, **kw: (False, "not_done"),
        sleep_fn=fake_sleep,
        monotonic_fn=fake_monotonic,
        scan_inbox_fn=fake_scan_inbox,
    )
    assert rc == 2  # max_wait reached

    out = capsys.readouterr().out
    assert "[STALLED_COORDINATOR_RECOVERY]" in out

    rec_lines = [
        line.split("[STALLED_COORDINATOR_RECOVERY] ", 1)[1]
        for line in out.splitlines()
        if "[STALLED_COORDINATOR_RECOVERY] " in line
    ]
    assert len(rec_lines) == 1
    rec = json.loads(rec_lines[0])
    assert rec["event"] == "STALLED_COORDINATOR_RECOVERY"
    assert rec["conversation_id"] == coord_cid
    assert rec["data"]["action"] == "wake_or_recover_coordinator"
    if trigger_mode == "children_busy":
        assert rec["data"]["children_busy"] is True
    else:
        assert rec["data"]["unread_wakes"] == 1


def test_watch_default_heartbeat_and_line_buffering(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    watch_p = sub.add_parser("watch")
    obs.add_watch_cli_args(watch_p)
    parsed_default = parser.parse_args(["watch", "--all-active"])
    assert parsed_default.heartbeat_sec == 30.0
    parsed_disabled = parser.parse_args(["watch", "--all-active", "--heartbeat-sec", "0"])
    assert parsed_disabled.heartbeat_sec == 0.0

    reconfigure_calls: list[dict] = []

    class _FakeStream:
        def reconfigure(self, **kwargs: object) -> None:
            reconfigure_calls.append(kwargs)

    # Spy on reconfigure without breaking capsys capture by wrapping sys.stdout/stderr
    orig_stdout_reconf = getattr(sys.stdout, "reconfigure", None)
    orig_stderr_reconf = getattr(sys.stderr, "reconfigure", None)
    if callable(orig_stdout_reconf):
        monkeypatch.setattr(sys.stdout, "reconfigure", lambda **kw: reconfigure_calls.append({"stream": "stdout", **kw}))
    else:
        monkeypatch.setattr(sys, "stdout", _FakeStream())
    if callable(orig_stderr_reconf):
        monkeypatch.setattr(sys.stderr, "reconfigure", lambda **kw: reconfigure_calls.append({"stream": "stderr", **kw}))
    else:
        monkeypatch.setattr(sys, "stderr", _FakeStream())

    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps({"conversations": [{"slot": "s1", "conversation_id": "cid-hb-1"}]}),
        encoding="utf-8",
    )

    now = [0.0]

    def fake_monotonic() -> float:
        return now[0]

    def fake_sleep(sec: float) -> None:
        now[0] += sec

    args = argparse.Namespace(
        manifest=str(manifest),
        registry_json="",
        all_active=False,
        slots="",
        wake_mode="all",
        interval=15.0,
        max_wait=35.0,
        heartbeat_sec=parsed_default.heartbeat_sec,
        only_done=False,
        include_retired=False,
        max_restarts=0,
        shifts_dir="",
        swarm_idle_grace=0.0,
        stall_seconds=999.0,
        loop_threshold=3,
        ring_buffer_size=10,
        events_out="",
        calibration_out="",
        strict_contract=False,
        summary=False,
    )

    rc = obs.cmd_watch(
        args,
        get_conv_state_fn=lambda cid: "RUNNING",
        has_recent_activity_fn=lambda cid, **kw: True,
        active_children_fn=lambda cid, sdir=None: [],
        check_done_fn=lambda e, **kw: (False, "not_done"),
        sleep_fn=fake_sleep,
        monotonic_fn=fake_monotonic,
        scan_inbox_fn=lambda: {},
    )
    assert rc == 2
    assert any(c.get("line_buffering") is True for c in reconfigure_calls)
    out = capsys.readouterr().out
    assert "[HEARTBEAT]" in out
