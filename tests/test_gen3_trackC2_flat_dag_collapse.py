"""Behavioral regression tests for Gen-3 Track C-2 Lane 3: Post-/swarm Flat DAG Collapse (#4089)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.bus import close_wave, reap_orphans, watch
from fractalpus.bus.self_cleaning_lease import (
    LeaseManager,
    active_shift_card_path,
    archive_shift_card_path,
    write_active_shift_card,
)


def _fake_watch_ob(shifts_dir: Path, *, state_map: dict[str, str] | None = None, fail_map: dict[str, str] | None = None) -> SimpleNamespace:
    def _add_watch_args(p: argparse.ArgumentParser) -> None:
        for flag in ("--manifest", "--repo-root", "--ops-dir", "--shifts-dir", "--slots"):
            p.add_argument(flag, default="")
        p.add_argument("--poll-interval", type=float, default=15.0)
        p.add_argument("--max-wait", type=float, default=300.0)

    def _forbid_sleep(_sec: float) -> None:
        raise AssertionError("deprecated watch facade must not enter polling sleep loops")

    return SimpleNamespace(
        org_bus_supervisor=SimpleNamespace(
            add_watch_cli_args=_add_watch_args,
            restore_persisted_watches=lambda **_kw: {"restored": 2},
            cmd_watch=lambda *_a, **_kw: 0,
        ),
        pcp_engine=SimpleNamespace(resolve_shifts_dir=lambda **_kw: shifts_dir),
        _check_matching_done_sentinel=lambda p, **_kw: (Path(p).is_file(), "ok"),
        get_conv_state=lambda cid: (state_map or {}).get(cid, "IDLE"),
        _detect_delivery_failure=lambda cid, _p: (fail_map or {}).get(cid, ""),
        _has_recent_brain_or_swarm_activity=lambda *_a, **_kw: False,
        _active_child_conversations=lambda *_a, **_kw: [],
        scan_durable_inbox=lambda *_a, **_kw: [],
        normalize_owned_glob=lambda g: g,
        globs_may_overlap=lambda _a, _b: False,
        time=SimpleNamespace(monotonic=lambda: 0.0, sleep=_forbid_sleep),
    )


def test_watch_deprecated_event_facade_nonblocking_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """watch CLI registers cleanly, emits deprecation notice, and never polls/sleeps on --parent-cid."""
    shifts_dir = tmp_path / ".ops" / "shifts"
    (shifts_dir / "active").mkdir(parents=True)
    parent_cid = "parent-watch-01"
    done_path = tmp_path / "done_child_1.json"

    fake_ob = _fake_watch_ob(shifts_dir, state_map={"child-1": "RUNNING"})
    monkeypatch.setattr(watch, "resolve_org_bus", lambda _m=None: fake_ob)

    parser = argparse.ArgumentParser(prog="org_bus")
    sub = parser.add_subparsers(dest="cmd", required=True)
    watch.register_watch_commands(sub, org_bus_mod=fake_ob)

    # 1. No active children -> NO_ACTIVE_CHILDREN + deprecation on stderr
    args_empty = parser.parse_args(["watch", "--parent-cid", parent_cid, "--shifts-dir", str(shifts_dir)])
    assert args_empty.func(args_empty) == 0
    cap = capsys.readouterr()
    assert "send_message" in cap.err
    payload = json.loads(cap.out)
    assert payload["event"] == "NO_ACTIVE_CHILDREN"
    assert payload["deprecated"] is True

    # 2. Active child without DONE.json -> PENDING immediately (no sleep!)
    write_active_shift_card(
        shifts_dir,
        "child-1",
        {
            "conversation_id": "child-1",
            "parent_conversation_id": parent_cid,
            "slot": "s1",
            "done_sentinel": str(done_path),
        },
    )
    args_pending = parser.parse_args(["watch", "--parent-cid", parent_cid, "--shifts-dir", str(shifts_dir)])
    assert args_pending.func(args_pending) == 0
    payload_pending = json.loads(capsys.readouterr().out)
    assert payload_pending["event"] == "PENDING"
    assert payload_pending["pending"] == ["child-1"]

    # 3. Child completes -> ALL_DONE
    done_path.write_text(json.dumps({"status": "completed", "conversation_id": "child-1", "slot": "s1"}), encoding="utf-8")
    args_done = parser.parse_args(["watch", "--parent-cid", parent_cid, "--shifts-dir", str(shifts_dir)])
    assert args_done.func(args_done) == 0
    assert json.loads(capsys.readouterr().out)["event"] == "ALL_DONE"

    # 4. --restore delegates to supervisor
    args_restore = parser.parse_args(["watch", "--restore", "--ops-dir", str(tmp_path / ".ops")])
    assert args_restore.func(args_restore) == 0
    assert json.loads(capsys.readouterr().out)["restored"] == 2


def test_close_wave_teardown_delegates_to_self_cleaning_lease_and_fast_retire(tmp_path: Path) -> None:
    """close_wave.teardown_wave_leases cascades LeaseManager + fast_retire_conversation cleanly."""
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    mgr = LeaseManager(ops_dir, shifts_dir=shifts_dir)
    mgr.acquire_lease("wave-l1")
    mgr.acquire_lease("wave-l2", parent_cid="wave-l1")
    write_active_shift_card(shifts_dir, "wave-l1", {"conversation_id": "wave-l1", "level": "L1", "title": "Wave L1"})
    write_active_shift_card(shifts_dir, "wave-l2", {"conversation_id": "wave-l2", "level": "L2", "parent_conversation_id": "wave-l1", "title": "Wave L2"})

    rpc_calls: list[tuple[str, dict[str, Any]]] = []

    def _fake_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        rpc_calls.append((method, payload))
        if method == "GetConversation":
            return {"conversation": {"annotations": {"title": f"Chat {payload['conversationId']}", "tags": []}}}
        return {"ok": True}

    # Dry-run leaves active leases & cards intact
    dry = close_wave.teardown_wave_leases(ops_dir, shifts_dir=shifts_dir, dry_run=True, call_cs_fn=_fake_cs)
    assert dry["dry_run"] is True
    assert dry["targets"] == ["wave-l1"]
    assert dry["released"] == []
    assert active_shift_card_path(shifts_dir, "wave-l1").is_file()
    assert rpc_calls == []

    # Live teardown cascades child -> parent through fast_retire_conversation and archives cards/leases
    live = close_wave.teardown_wave_leases(ops_dir, shifts_dir=shifts_dir, dry_run=False, call_cs_fn=_fake_cs)
    assert live["ok"] is True
    assert len(live["released"]) == 1
    assert live["released"][0]["retired_order"] == ["wave-l2", "wave-l1"]
    update_cids = [p["conversationId"] for m, p in rpc_calls if m == "UpdateConversation"]
    assert update_cids == ["wave-l2", "wave-l1"]
    assert not active_shift_card_path(shifts_dir, "wave-l1").is_file()
    assert not active_shift_card_path(shifts_dir, "wave-l2").is_file()
    assert archive_shift_card_path(shifts_dir, "wave-l1").is_file()
    assert archive_shift_card_path(shifts_dir, "wave-l2").is_file()
    assert mgr.list_active_leases() == []


def test_close_wave_cli_registration_and_lease_integration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """close-wave CLI registers flags, runs teardown_wave_leases when leases exist, and emits receipt."""
    ops_dir = tmp_path / ".ops"
    (ops_dir / "leases").mkdir(parents=True)
    teardown_calls: list[dict[str, Any]] = []

    fake_ob = SimpleNamespace(
        _add_telemetry_cli_args=lambda _p: None,
        cmd_close_wave=lambda _a: (print(json.dumps({"ok": True, "wave": "w-4089"})), 0)[1],
    )
    monkeypatch.setattr(close_wave, "resolve_org_bus", lambda _m=None: fake_ob)
    monkeypatch.setattr(
        close_wave,
        "teardown_wave_leases",
        lambda ops, **kw: (teardown_calls.append({"ops": ops, **kw}), {"ok": True, "released": [{"root_cid": "c1"}], "targets": ["c1"]})[1],
    )
    monkeypatch.setattr(close_wave, "_record_wave_scorecard", lambda _a: {"ok": True})
    monkeypatch.setattr(close_wave, "_run_wave_frontier_inquisition", lambda _a: {"ok": True})

    parser = argparse.ArgumentParser(prog="org_bus")
    sub = parser.add_subparsers(dest="cmd", required=True)
    close_wave.register_close_wave_commands(sub, org_bus_mod=fake_ob)

    args = parser.parse_args(["close-wave", "--wave", "w-4089", "--repo-root", str(tmp_path), "--ops-dir", str(ops_dir), "--no-sleep"])
    assert args.func(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["post_wave_consolidation"]["skipped"] is True
    assert out["lease_teardown"]["targets"] == ["c1"]
    assert len(teardown_calls) == 1


def test_reap_orphans_cli_and_antireap_sweep_contract(tmp_path: Path) -> None:
    """reap_orphans registers CLI, protects RUNNING/UNKNOWN/CoS, reaps confirmed-IDLE orphans, and prunes old cards."""
    reap_orphans.clear_shift_card_cache()
    shifts_dir = tmp_path / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True)

    (shifts_dir / "l2-orphan.json").write_text(
        json.dumps({"conversation_id": "l2-orphan", "level": "L2", "retired": True, "status": "retired", "retired_utc": "2020-01-01T00:00:00Z"}),
        encoding="utf-8",
    )
    (shifts_dir / "l2-running.json").write_text(
        json.dumps({"conversation_id": "l2-running", "level": "L2", "retired": True, "status": "retired"}),
        encoding="utf-8",
    )
    (shifts_dir / "cos-live.json").write_text(
        json.dumps({"conversation_id": "cos-live", "level": "L1", "role": "chief_of_staff", "status": "active"}),
        encoding="utf-8",
    )
    (shifts_dir / "wave_manifest.json").write_text(json.dumps({"conversations": []}), encoding="utf-8")

    archived_cids: list[str] = []
    states = {"l2-orphan": "IDLE", "l2-running": "RUNNING", "cos-live": "IDLE"}
    fake_ob = SimpleNamespace(
        get_conv_state=lambda cid: states.get(cid, "UNKNOWN"),
        _apply_conversation_pin=lambda cid, pinned, archived: archived_cids.append(cid),
    )

    parser = argparse.ArgumentParser(prog="org_bus")
    sub = parser.add_subparsers(dest="cmd", required=True)
    reap_orphans.register_reap_orphans_commands(sub, org_bus_mod=fake_ob)
    parsed = parser.parse_args(["reap-orphans", "--dry-run", "--shifts-dir", str(shifts_dir), "--prune-retired-cards"])
    assert parsed.dry_run is True
    assert parsed.prune_retired_cards is True

    res = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        dry_run=False,
        max_age_hours=1.0,
        prune_retired_cards=True,
        include_workspace_sweep=False,
        org_bus_mod=fake_ob,
    )
    assert res["ok"] is True
    assert archived_cids == ["l2-orphan"]
    assert "l2-running" in res["skipped_running"]
    assert len(res["pruned_cards"]) == 1
    assert (shifts_dir / "archive" / "l2-orphan.json").is_file()
    assert (shifts_dir / "wave_manifest.json").is_file()
