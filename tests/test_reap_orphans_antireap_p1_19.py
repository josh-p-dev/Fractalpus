"""Behavioral tests for reap_orphans anti-reap guards (Astra P1 #19 + P2 #1 parity)."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import pathlib
import subprocess
from typing import Any, Callable

import pytest

from fractalpus.bus import reap_orphans


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_json(path: pathlib.Path, data: dict[str, Any]) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


class _FakeOrgBus:
    def __init__(
        self,
        *,
        states: dict[str, str] | None = None,
        state_fn: Callable[[str], str] | None = None,
        on_query: Callable[[str], None] | None = None,
        list_conversations: list[dict[str, Any]] | None = None,
    ) -> None:
        self._states = dict(states or {})
        self._state_fn = state_fn
        self._on_query = on_query
        self._list_conversations = list(list_conversations or [])
        self.pin_calls: list[tuple[str, bool, bool]] = []
        self.query_counts: dict[str, int] = {}

    def get_conv_state(self, cid: str) -> str:
        self.query_counts[cid] = self.query_counts.get(cid, 0) + 1
        if self._on_query is not None:
            self._on_query(cid)
        if self._state_fn is not None:
            return self._state_fn(cid)
        return self._states.get(cid, "UNKNOWN")

    def call_cs(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if method == "ListConversations":
            return {"conversations": self._list_conversations}
        if method == "GetConversation":
            cid = str(payload.get("conversationId") or "")
            return {
                "conversation": {
                    "conversationId": cid,
                    "state": {"runState": self.get_conv_state(cid)},
                    "annotations": {},
                }
            }
        raise AssertionError(f"unexpected call_cs method: {method}")

    def _apply_conversation_pin(self, cid: str, *, pinned: bool, archived: bool) -> None:
        self.pin_calls.append((cid, pinned, archived))


def _make_ops(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    repo_root = tmp_path / "repo"
    shifts_dir = repo_root / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    return repo_root, shifts_dir


def test_running_and_unknown_survive_dry_run_false(tmp_path: pathlib.Path) -> None:
    repo_root, shifts_dir = _make_ops(tmp_path)
    now = 1_800_000_000.0
    old_iso = _iso(now - 10_000.0)

    _write_json(
        shifts_dir / "l0_retired.json",
        {
            "conversation_id": "cid-parent-retired",
            "level": "L0",
            "retired": True,
            "archived": True,
            "status": "retired",
            "updated_utc": old_iso,
        },
    )
    _write_json(
        shifts_dir / "w_running.json",
        {
            "conversation_id": "cid-running",
            "parent_conversation_id": "cid-parent-retired",
            "level": "L3",
            "role": "worker",
            "canceled": True,
            "updated_utc": old_iso,
        },
    )
    _write_json(
        shifts_dir / "w_unknown.json",
        {
            "conversation_id": "cid-unknown",
            "parent_conversation_id": "cid-parent-retired",
            "level": "L3",
            "role": "worker",
            "canceled": True,
            "updated_utc": old_iso,
        },
    )

    bus = _FakeOrgBus(
        states={
            "cid-running": "RUN_STATE_RUNNING",
            "cid-unknown": "RUN_STATE_UNKNOWN",
        }
    )

    res = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_dir),
        repo_root=str(repo_root),
        dry_run=False,
        stale_zombie_minutes=30.0,
        include_workspace_sweep=False,
        org_bus_mod=bus,
    )

    assert res["ok"] is True
    assert bus.pin_calls == []
    assert res["reaped"] == []
    assert "cid-running" in res["skipped_running"]
    assert "cid-unknown" in res["skipped_unknown"]


def test_rotation_grace_card_metadata_boundary(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root, shifts_dir = _make_ops(tmp_path)
    now = 1_800_000_000.0
    monkeypatch.setattr(reap_orphans.time, "time", lambda: now)
    old_iso = _iso(now - 10_000.0)

    _write_json(
        shifts_dir / "parent.json",
        {
            "conversation_id": "cid-parent",
            "level": "L1",
            "retired": True,
            "archived": True,
            "updated_utc": old_iso,
        },
    )
    _write_json(
        shifts_dir / "rot_899.json",
        {
            "conversation_id": "cid-rot-899",
            "parent_conversation_id": "cid-parent",
            "level": "L3",
            "role": "worker",
            "canceled": True,
            "rebound_at_utc": _iso(now - 899.0),
            "updated_utc": old_iso,
        },
    )
    _write_json(
        shifts_dir / "rot_900.json",
        {
            "conversation_id": "cid-rot-900",
            "parent_conversation_id": "cid-parent",
            "level": "L3",
            "role": "worker",
            "updated_utc": old_iso,
            "rebound_at_utc": _iso(now - 900.0),
        },
    )

    bus = _FakeOrgBus(
        states={
            "cid-rot-899": "IDLE",
            "cid-rot-900": "IDLE",
        }
    )

    res = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_dir),
        repo_root=str(repo_root),
        dry_run=False,
        stale_zombie_minutes=30.0,
        include_workspace_sweep=False,
        org_bus_mod=bus,
    )

    assert "cid-rot-899" in res["skipped_rotation_grace"]
    assert "cid-rot-900" not in res["skipped_rotation_grace"]
    assert bus.pin_calls == [("cid-rot-900", False, True)]


def test_rotation_grace_bus_directory_self_and_parent_boundary(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root, shifts_dir = _make_ops(tmp_path)
    now = 1_800_000_000.0
    monkeypatch.setattr(reap_orphans.time, "time", lambda: now)
    old_iso = _iso(now - 10_000.0)

    _write_json(
        shifts_dir / "parent_ret.json",
        {
            "conversation_id": "cid-parent-rot",
            "level": "L1",
            "retired": True,
            "archived": True,
            "updated_utc": old_iso,
        },
    )
    _write_json(
        shifts_dir / "child_of_rot_parent.json",
        {
            "conversation_id": "cid-child-protected",
            "parent_conversation_id": "cid-parent-rot",
            "level": "L3",
            "role": "worker",
            "canceled": True,
            "updated_utc": old_iso,
        },
    )
    _write_json(
        shifts_dir / "self_prev_cid.json",
        {
            "conversation_id": "cid-self-prev",
            "previous_cids": ["cid-old-incarnation"],
            "level": "L3",
            "role": "worker",
            "updated_utc": old_iso,
        },
    )
    _write_json(
        shifts_dir / "self_role_key.json",
        {
            "conversation_id": "cid-role-key",
            "role_key": "bb5b/worker-lane",
            "level": "L3",
            "role": "worker",
            "updated_utc": old_iso,
        },
    )
    _write_json(
        shifts_dir / "expired_dir.json",
        {
            "conversation_id": "cid-dir-expired",
            "level": "L3",
            "role": "worker",
            "updated_utc": old_iso,
        },
    )

    _write_json(
        repo_root / ".ops" / "bus_directory.json",
        {
            "schema_version": "1.0",
            "updated_at_utc": _iso(now - 100.0),
            "entries": {
                "l1/main": {
                    "role_key": "l1/main",
                    "conversation_id": "cid-parent-rot",
                    "previous_cids": [],
                    "rebound_at_utc": _iso(now - 899.0),
                },
                "worker/prev": {
                    "role_key": "worker/prev",
                    "conversation_id": "cid-other",
                    "previous_cids": ["cid-old-incarnation"],
                    "rebound_at_utc": _iso(now - 500.0),
                },
                "bb5b/worker-lane": {
                    "role_key": "bb5b/worker-lane",
                    "conversation_id": "cid-role-other",
                    "rebound_at_utc": _iso(now - 200.0),
                },
                "worker/expired": {
                    "role_key": "worker/expired",
                    "conversation_id": "cid-dir-expired",
                    "rebound_at_utc": _iso(now - 900.0),
                },
            },
            "topics": {},
        },
    )

    bus = _FakeOrgBus(
        states={
            "cid-child-protected": "IDLE",
            "cid-self-prev": "IDLE",
            "cid-role-key": "IDLE",
            "cid-dir-expired": "IDLE",
        }
    )

    res = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_dir),
        repo_root=str(repo_root),
        dry_run=False,
        stale_zombie_minutes=30.0,
        include_workspace_sweep=False,
        org_bus_mod=bus,
    )

    assert set(res["skipped_rotation_grace"]) == {
        "cid-child-protected",
        "cid-self-prev",
        "cid-role-key",
    }
    assert bus.pin_calls == [("cid-dir-expired", False, True)]


def test_bus_directory_roles_and_flat_dict_shapes(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root, shifts_dir = _make_ops(tmp_path)
    now = 1_800_000_000.0
    monkeypatch.setattr(reap_orphans.time, "time", lambda: now)

    _write_json(
        repo_root / ".ops" / "bus_directory.json",
        {
            "roles": {
                "role-a": {"conversation_id": "cid-roles-shape", "rebound_at_utc": _iso(now - 100.0)}
            },
            "flat-entry": {
                "conversation_id": "cid-flat-shape",
                "rebound_at_utc": _iso(now - 120.0),
            },
        },
    )
    epochs = reap_orphans._load_bus_directory_rebound_epochs([shifts_dir], repo_root=str(repo_root))
    assert epochs["cid-roles-shape"] == pytest.approx(now - 100.0)
    assert epochs["cid-flat-shape"] == pytest.approx(now - 120.0)


def test_symlinked_bus_directory_rejected_cleanly(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root, shifts_dir = _make_ops(tmp_path)
    now = 1_800_000_000.0
    monkeypatch.setattr(reap_orphans.time, "time", lambda: now)

    target = tmp_path / "external_dir.json"
    _write_json(
        target,
        {
            "entries": {
                "spoof": {
                    "conversation_id": "cid-symlink-spoof",
                    "rebound_at_utc": _iso(now - 10.0),
                }
            }
        },
    )
    link_path = repo_root / ".ops" / "bus_directory.json"
    try:
        os.symlink(target, link_path)
    except (OSError, NotImplementedError) as exc:
        if os.name != "nt":
            raise
        # Windows without SeCreateSymbolicLinkPrivilege still supports NTFS junctions.
        outside = tmp_path / "external"
        outside.mkdir()
        (outside / "bus_directory.json").write_bytes(target.read_bytes())
        link = tmp_path / "linked_ops"
        subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(link), str(outside)],
                       check=True, creationflags=subprocess.CREATE_NO_WINDOW)
        assert (link / "bus_directory.json").is_file(), str(exc)
        assert reap_orphans._load_bus_directory_rebound_epochs([link / "shifts"]) == {}
        return

    epochs = reap_orphans._load_bus_directory_rebound_epochs([shifts_dir], repo_root=str(repo_root))
    assert "cid-symlink-spoof" not in epochs


def test_idle_coordinator_and_sniper_grace_boundary_and_canceled_precedence(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root, shifts_dir = _make_ops(tmp_path)
    now = 1_800_000_000.0
    monkeypatch.setattr(reap_orphans.time, "time", lambda: now)
    old_iso = _iso(now - 10_000.0)

    _write_json(
        shifts_dir / "parent_ret.json",
        {
            "conversation_id": "cid-parent-ret",
            "level": "L0",
            "retired": True,
            "archived": True,
            "updated_utc": old_iso,
        },
    )
    protected_specs = [
        ("cid-l1-idle", {"level": "L1", "role": "domain_lead", "silence_age_sec": 7199.0}),
        ("cid-l2-idle", {"level": "L2", "role": "feature_coord", "silence_age_sec": 7199.0}),
        ("cid-lead-role", {"level": "L3", "role": "domain_lead", "silence_age_sec": 3600.0}),
        ("cid-sniper-idle", {"level": "L3", "role": "rescue_sniper", "updated_utc": _iso(now - 7199.0)}),
    ]
    for cid, extra in protected_specs:
        card = {
            "conversation_id": cid,
            "parent_conversation_id": "cid-parent-ret",
            "canceled": True,
            **extra,
        }
        _write_json(shifts_dir / f"{cid}.json", card)

    eligible_specs = [
        ("cid-l2-expired", {"level": "L2", "role": "feature_coord", "silence_age_sec": 7200.0}),
        ("cid-sniper-expired", {"level": "L3", "role": "rescue_sniper", "updated_utc": _iso(now - 7200.0)}),
    ]
    for cid, extra in eligible_specs:
        card = {
            "conversation_id": cid,
            "parent_conversation_id": "cid-parent-ret",
            **extra,
        }
        _write_json(shifts_dir / f"{cid}.json", card)

    states = {cid: "IDLE" for cid, _ in protected_specs + eligible_specs}
    bus = _FakeOrgBus(states=states)

    res = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_dir),
        repo_root=str(repo_root),
        dry_run=False,
        stale_zombie_minutes=30.0,
        include_workspace_sweep=False,
        org_bus_mod=bus,
    )

    assert set(res["skipped_idle_grace"]) == {cid for cid, _ in protected_specs}
    pinned_cids = {cid for cid, _, _ in bus.pin_calls}
    assert pinned_cids == {"cid-l2-expired", "cid-sniper-expired"}


def test_toctou_recheck_blocks_state_flips_and_rotation_grace(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root, shifts_dir = _make_ops(tmp_path)
    now = 1_800_000_000.0
    monkeypatch.setattr(reap_orphans.time, "time", lambda: now)
    old_iso = _iso(now - 10_000.0)

    c_run_path = _write_json(
        shifts_dir / "flip_running.json",
        {
            "conversation_id": "cid-flip-running",
            "level": "L3",
            "role": "worker",
            "updated_utc": old_iso,
        },
    )
    c_unk_path = _write_json(
        shifts_dir / "flip_unknown.json",
        {
            "conversation_id": "cid-flip-unknown",
            "level": "L3",
            "role": "worker",
            "updated_utc": old_iso,
        },
    )
    c_rot_path = _write_json(
        shifts_dir / "flip_rotation.json",
        {
            "conversation_id": "cid-flip-rot",
            "level": "L3",
            "role": "worker",
            "updated_utc": old_iso,
        },
    )

    call_counts: dict[str, int] = {}

    def _state_fn(cid: str) -> str:
        n = call_counts.get(cid, 0) + 1
        call_counts[cid] = n
        if cid == "cid-flip-running":
            return "IDLE" if n == 1 else "RUNNING"
        if cid == "cid-flip-unknown":
            return "IDLE" if n == 1 else "UNKNOWN"
        if cid == "cid-flip-rot":
            if n == 2:
                _write_json(
                    repo_root / ".ops" / "bus_directory.json",
                    {
                        "entries": {
                            "flip-rot": {
                                "role_key": "flip-rot",
                                "conversation_id": "cid-flip-rot",
                                "rebound_at_utc": _iso(now - 5.0),
                            }
                        }
                    },
                )
            return "IDLE"
        return "IDLE"

    bus = _FakeOrgBus(state_fn=_state_fn)

    res = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_dir),
        repo_root=str(repo_root),
        dry_run=False,
        stale_zombie_minutes=30.0,
        include_workspace_sweep=False,
        org_bus_mod=bus,
    )

    assert bus.pin_calls == []
    assert set(res["skipped_recheck"]) == {"cid-flip-running", "cid-flip-unknown", "cid-flip-rot"}
    assert "cid-flip-running" in res["skipped_running"]
    assert "cid-flip-unknown" in res["skipped_unknown"]
    assert "cid-flip-rot" in res["skipped_rotation_grace"]

    for p in (c_run_path, c_unk_path, c_rot_path):
        data = json.loads(p.read_text(encoding="utf-8"))
        assert not data.get("archived")
        assert not data.get("retired")


def test_workspace_orphan_toctou_recheck_blocks_running_and_unknown(
    tmp_path: pathlib.Path,
) -> None:
    repo_root, shifts_dir = _make_ops(tmp_path)
    ws_orphans = [
        {
            "conversationId": "cid-ws-run",
            "workspaceRoot": str(repo_root),
            "annotations": {"title": "[Sniper] old task", "archived": False},
            "state": {"runState": "RUN_STATE_IDLE"},
        },
        {
            "conversationId": "cid-ws-unk",
            "workspaceRoot": str(repo_root),
            "annotations": {"title": "## Level Contract", "archived": False},
            "state": {"runState": "RUN_STATE_IDLE"},
        },
    ]
    bus = _FakeOrgBus(
        states={
            "cid-ws-run": "RUNNING",
            "cid-ws-unk": "UNKNOWN",
        },
        list_conversations=ws_orphans,
    )

    res = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_dir),
        repo_root=str(repo_root),
        dry_run=False,
        include_workspace_sweep=True,
        org_bus_mod=bus,
    )

    assert bus.pin_calls == []
    assert set(res["skipped_recheck"]) == {"cid-ws-run", "cid-ws-unk"}
    assert "cid-ws-run" in res["skipped_running"]
    assert "cid-ws-unk" in res["skipped_unknown"]


def test_genuinely_stale_and_terminal_cards_are_archived(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root, shifts_dir = _make_ops(tmp_path)
    now = 1_800_000_000.0
    monkeypatch.setattr(reap_orphans.time, "time", lambda: now)

    done_file = tmp_path / "out" / "DONE.json"
    _write_json(done_file, {"conversation_id": "cid-done-worker", "status": "completed"})

    done_card_path = _write_json(
        shifts_dir / "done_worker.json",
        {
            "conversation_id": "cid-done-worker",
            "level": "L3",
            "role": "worker",
            "done_sentinel": str(done_file),
            "updated_utc": _iso(now - 60.0),
        },
    )
    _write_json(
        shifts_dir / "retired_worker.json",
        {
            "conversation_id": "cid-retired-worker",
            "level": "L3",
            "role": "worker",
            "retired": True,
            "updated_utc": _iso(now - 60.0),
        },
    )
    _write_json(
        shifts_dir / "stale_worker.json",
        {
            "conversation_id": "cid-stale-worker",
            "level": "L3",
            "role": "worker",
            "updated_utc": _iso(now - 1900.0),
        },
    )
    _write_json(
        shifts_dir / "stale_coord.json",
        {
            "conversation_id": "cid-stale-coord",
            "level": "L2",
            "role": "feature_coord",
            "updated_utc": _iso(now - 7200),
            "silence_age_sec": 7200.0,
        },
    )

    bus = _FakeOrgBus(
        states={
            "cid-done-worker": "IDLE",
            "cid-retired-worker": "IDLE",
            "cid-stale-worker": "IDLE",
            "cid-stale-coord": "IDLE",
        }
    )

    res = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_dir),
        repo_root=str(repo_root),
        dry_run=False,
        stale_zombie_minutes=30.0,
        include_workspace_sweep=False,
        org_bus_mod=bus,
    )

    expected_cids = {
        "cid-done-worker",
        "cid-retired-worker",
        "cid-stale-worker",
        "cid-stale-coord",
    }
    assert {cid for cid, pinned, archived in bus.pin_calls if not pinned and archived} == expected_cids
    assert {r["conversation_id"] for r in res["reaped"]} == expected_cids

    # Check legacy keys + new keys present.
    for key in (
        "ok",
        "dry_run",
        "scanned",
        "orphans_found",
        "reaped",
        "reaped_superseded_shifts",
        "reaped_zombies",
        "reaped_workspace_orphans",
        "would_reap",
        "skipped_protected",
        "skipped_running",
        "skipped_unknown",
        "skipped_rotation_grace",
        "skipped_idle_grace",
        "skipped_recheck",
        "cards_stamped",
        "skipped_manifests",
        "would_prune_cards",
        "pruned_cards",
        "errors",
    ):
        assert key in res

    stamped_done = json.loads(done_card_path.read_text(encoding="utf-8"))
    assert stamped_done["archived"] is True
    assert stamped_done["retired"] is True


def test_mixed_case_run_state_and_rpc_error_fail_closed(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root, shifts_dir = _make_ops(tmp_path)
    now = 1_800_000_000.0
    monkeypatch.setattr(reap_orphans.time, "time", lambda: now)
    old_iso = _iso(now - 10_000.0)

    _write_json(
        shifts_dir / "lower_running.json",
        {
            "conversation_id": "cid-lower-running",
            "level": "L3",
            "role": "worker",
            "canceled": True,
            "updated_utc": old_iso,
        },
    )
    _write_json(
        shifts_dir / "mixed_unknown.json",
        {
            "conversation_id": "cid-mixed-unknown",
            "level": "L3",
            "role": "worker",
            "canceled": True,
            "updated_utc": old_iso,
        },
    )
    err_card_path = _write_json(
        shifts_dir / "rpc_err_recheck.json",
        {
            "conversation_id": "cid-rpc-err",
            "level": "L3",
            "role": "worker",
            "updated_utc": old_iso,
        },
    )

    calls: dict[str, int] = {}

    def _state_fn(cid: str) -> str:
        n = calls.get(cid, 0) + 1
        calls[cid] = n
        if cid == "cid-lower-running":
            return "run_state_running"
        if cid == "cid-mixed-unknown":
            return "Run_State_Unknown"
        if cid == "cid-rpc-err":
            if n == 1:
                return "IDLE"
            raise RuntimeError("transient RPC timeout")
        return "IDLE"

    ws_orphans = [
        {
            "conversationId": "cid-ws-rpc-err",
            "workspaceRoot": str(repo_root),
            "annotations": {"title": "[Sniper] transient rpc", "archived": False},
            "state": {"runState": "RUN_STATE_IDLE"},
        },
    ]
    bus = _FakeOrgBus(state_fn=_state_fn, list_conversations=ws_orphans)

    def _ws_state_fn(cid: str) -> str:
        if cid == "cid-ws-rpc-err":
            raise RuntimeError("ws rpc down")
        return _state_fn(cid)

    bus._state_fn = _ws_state_fn

    res = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_dir),
        repo_root=str(repo_root),
        dry_run=False,
        stale_zombie_minutes=30.0,
        include_workspace_sweep=True,
        org_bus_mod=bus,
    )

    assert bus.pin_calls == []
    assert "cid-lower-running" in res["skipped_running"]
    assert "cid-mixed-unknown" in res["skipped_unknown"]
    assert "cid-rpc-err" in res["skipped_recheck"]
    assert "cid-rpc-err" in res["skipped_unknown"]
    assert "cid-ws-rpc-err" in res["skipped_recheck"]
    assert "cid-ws-rpc-err" in res["skipped_unknown"]

    err_card = json.loads(err_card_path.read_text(encoding="utf-8"))
    assert not err_card.get("archived")
    assert not err_card.get("retired")


@pytest.mark.parametrize("change", ["withdraw", "rebind", "broken", "removed", "heartbeat", "invalid_state"])
def test_archive_revalidates_after_last_rpc(tmp_path: pathlib.Path, change: str) -> None:
    root, shifts = _make_ops(tmp_path)
    done = _write_json(tmp_path / "DONE.json", {"conversation_id": "worker", "status": "done"})
    card = {"conversation_id": "worker", "level": "L3", "done_sentinel": str(done)}
    path = _write_json(shifts / "slot.json", card)

    def live_state(cid: str) -> str:
        if bus.query_counts[cid] == 2:
            if change == "withdraw":
                done.unlink()
            elif change == "rebind":
                _write_json(path, {**card, "conversation_id": "replacement"})
            elif change == "broken":
                path.write_text("{", encoding="utf-8")
            elif change == "removed":
                path.unlink()
            elif change == "heartbeat":
                _write_json(path, {**card, "parent_rotated_epoch": reap_orphans.time.time()})
            else:
                return "RUN_STATE_UNSPECIFIED"
        return "IDLE"

    bus = _FakeOrgBus(state_fn=live_state)
    res = reap_orphans.sweep_orphans(repo_root=str(root), org_bus_mod=bus)
    assert res["skipped_recheck"] == ["worker"]
    assert not bus.pin_calls and not res["cards_stamped"]


@pytest.mark.parametrize("change", ["card", "rebound"])
def test_workspace_orphan_reclaimed_during_last_rpc(tmp_path: pathlib.Path, change: str) -> None:
    root, shifts = _make_ops(tmp_path)

    def reclaim(cid: str) -> str:
        if change == "card":
            _write_json(shifts / "new.json", {"conversation_id": cid, "level": "L2"})
        else:
            _write_json(root / ".ops" / "bus_directory.json", {
                "entries": {"role": {"conversation_id": cid, "rebound_at_utc": reap_orphans.time.time()}}
            })
        return "IDLE"

    bus = _FakeOrgBus(state_fn=reclaim, list_conversations=[{
        "conversationId": "new", "workspaceRoot": str(root),
        "annotations": {"title": "[Sniper] new"}, "state": {"runState": "IDLE"},
    }])
    res = reap_orphans.sweep_orphans(repo_root=str(root), org_bus_mod=bus)
    assert res["skipped_recheck"] == ["new"]
    assert not bus.pin_calls


def test_missing_state_interface_and_wrong_done_never_authorize_archive(tmp_path: pathlib.Path) -> None:
    root, shifts = _make_ops(tmp_path)
    done = _write_json(tmp_path / "DONE.json", {"conversation_id": "former"})
    _write_json(shifts / "worker.json", {"conversation_id": "worker", "level": "L3", "done_sentinel": str(done)})
    bus = _FakeOrgBus(states={"worker": "IDLE"})
    assert not reap_orphans.sweep_orphans(repo_root=str(root), org_bus_mod=bus)["reaped"]
    _write_json(done, {"conversation_id": "worker", "status": "done"})
    bus.get_conv_state = bus.call_cs = None
    res = reap_orphans.sweep_orphans(repo_root=str(root), org_bus_mod=bus)
    assert res["skipped_unknown"] == ["worker"]
    assert not bus.pin_calls


@pytest.mark.parametrize("age", [None, 7199, 7200])
def test_workspace_sniper_needs_proven_silence(tmp_path, monkeypatch, age):
    root, _ = _make_ops(tmp_path)
    now = 1_800_000_000.0
    monkeypatch.setattr(reap_orphans.time, "time", lambda: now)
    conv = {
        "conversationId": "sniper", "workspaceRoot": str(root),
        "annotations": {"title": "[Sniper] task"}, "state": {"runState": "RUN_STATE_IDLE"},
    }
    if age is not None:
        conv["updateTime"] = _iso(now - age)
    bus = _FakeOrgBus(states={"sniper": "IDLE"}, list_conversations=[conv])
    result = reap_orphans.sweep_orphans(repo_root=str(root), org_bus_mod=bus)
    assert result["skipped_idle_grace"] == ([] if age == 7200 else ["sniper"])
    assert bus.pin_calls == ([("sniper", False, True)] if age == 7200 else [])


@pytest.mark.parametrize("receipt", [
    {"ok": True},
    {"status": "completed"},
    {"conversation_id": "worker", "status": "running", "slot": "slot1"},
    {"conversation_id": "worker", "status": "completed", "slot": "old"},
    {"conversation_id": "worker", "status": "completed"},
])
def test_unconfirmed_done_cannot_waive_fresh_activity(tmp_path, receipt):
    root, shifts = _make_ops(tmp_path)
    done = _write_json(tmp_path / "DONE.json", receipt)
    now = reap_orphans.time.time()
    path = _write_json(shifts / "worker.json", {
        "conversation_id": "worker", "slot": "slot1", "level": "L2",
        "done_sentinel": str(done), "launch_utc": _iso(now - 10000),
        "last_activity_epoch": now - 10, "canceled": True,
    })
    bus = _FakeOrgBus(states={"worker": "IDLE"})
    result = reap_orphans.sweep_orphans(repo_root=str(root), org_bus_mod=bus)
    assert result["skipped_idle_grace"] == ["worker"]
    assert not bus.pin_calls and "archived" not in json.loads(path.read_text())


@pytest.mark.parametrize("change", ["rebound", "reactivated"])
def test_parent_changed_during_child_recheck(tmp_path, change):
    root, shifts = _make_ops(tmp_path)
    parent = {"conversation_id": "parent", "retired": True, "archived": True}
    path = _write_json(shifts / "parent.json", parent)
    _write_json(shifts / "child.json", {"conversation_id": "child", "parent_cid": "parent"})

    def get_state(cid):
        if bus.query_counts[cid] == 2:
            if change == "rebound":
                _write_json(path, {**parent, "rotated_epoch": reap_orphans.time.time()})
            else:
                _write_json(path, {"conversation_id": "parent", "active": True})
        return "IDLE"

    bus = _FakeOrgBus(state_fn=get_state)
    result = reap_orphans.sweep_orphans(repo_root=str(root), org_bus_mod=bus)
    assert result["skipped_recheck"] == ["child"]
    assert not bus.pin_calls


@pytest.mark.parametrize("change", ["duplicate", "directory", "touched"])
def test_ambiguous_or_fresh_files_during_last_rpc(tmp_path, change):
    root, shifts = _make_ops(tmp_path)
    path = _write_json(shifts / "a.json", {"conversation_id": "worker", "level": "L3"})
    old = reap_orphans.time.time() - 10000
    os.utime(path, (old, old))

    def get_state(cid):
        if bus.query_counts[cid] == 2:
            if change == "duplicate":
                _write_json(shifts / "new" / "pcp_card.json", {
                    "conversation_id": cid, "level": "L2", "active": True,
                })
            elif change == "directory":
                (root / ".ops" / "bus_directory.json").write_text("{", encoding="utf-8")
            else:
                path.touch()
        return "IDLE"

    bus = _FakeOrgBus(state_fn=get_state)
    result = reap_orphans.sweep_orphans(repo_root=str(root), org_bus_mod=bus)
    assert result["skipped_recheck"] == ["worker"]
    assert not bus.pin_calls and not result["cards_stamped"]
    assert bool(result["errors"]) == (change == "directory")


def test_p1_14_launch_shaped_sniper_true_card_gets_idle_grace(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exact launch.py card shape with sniper=True (no is_sniper, plain title, role=builder) keeps 7200s grace."""
    repo_root, shifts_dir = _make_ops(tmp_path)
    now = 1_800_000_000.0
    monkeypatch.setattr(reap_orphans.time, "time", lambda: now)

    _write_json(
        shifts_dir / "sniper_builder_1801.json",
        {
            "conversation_id": "cid-launch-sniper-1801",
            "level": "L3",
            "role": "builder",
            "title": "Fix retry loop in queue",
            "sniper": True,
            "sniper_files": ["fractalpus/queue.py"],
            "updated_utc": _iso(now - 1801.0),
        },
    )
    _write_json(
        shifts_dir / "sniper_builder_7199.json",
        {
            "conversation_id": "cid-launch-sniper-7199",
            "level": "L3",
            "role": "builder",
            "title": "Fix cache invalidation",
            "sniper": True,
            "sniper_files": ["fractalpus/cache.py"],
            "updated_utc": _iso(now - 7199.0),
        },
    )
    _write_json(
        shifts_dir / "sniper_builder_7200.json",
        {
            "conversation_id": "cid-launch-sniper-7200",
            "level": "L3",
            "role": "builder",
            "title": "Old completed sniper",
            "sniper": True,
            "sniper_files": ["fractalpus/old.py"],
            "updated_utc": _iso(now - 7200.0),
        },
    )
    _write_json(
        shifts_dir / "direct_sniper_mode.json",
        {
            "conversation_id": "cid-direct-sniper-mode",
            "level": "L3",
            "role": "builder",
            "title": "Plain title direct mode",
            "delegation_mode": "direct_sniper",
            "updated_utc": _iso(now - 2000.0),
        },
    )

    bus = _FakeOrgBus(
        states={
            "cid-launch-sniper-1801": "IDLE",
            "cid-launch-sniper-7199": "IDLE",
            "cid-launch-sniper-7200": "IDLE",
            "cid-direct-sniper-mode": "IDLE",
        }
    )

    res = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_dir),
        repo_root=str(repo_root),
        dry_run=False,
        stale_zombie_minutes=30.0,
        include_workspace_sweep=False,
        org_bus_mod=bus,
    )

    assert set(res["skipped_idle_grace"]) == {
        "cid-launch-sniper-1801",
        "cid-launch-sniper-7199",
        "cid-direct-sniper-mode",
    }
    assert bus.pin_calls == [("cid-launch-sniper-7200", False, True)]


def test_p1_15_fresh_transcript_beats_old_launch_utc_at_scan_and_recheck(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An IDLE coordinator or worker launched 3h ago with fresh transcript activity is never reaped."""
    repo_root, shifts_dir = _make_ops(tmp_path)
    brain_dir = tmp_path / "brain"
    now = 1_800_000_000.0
    monkeypatch.setattr(reap_orphans.time, "time", lambda: now)
    monkeypatch.setenv("FRACTALPUS_BRAIN_DIR", str(brain_dir))

    # Case 1: active at candidate scan via brain transcript.jsonl written 10s ago
    coord_cid = "cid-coord-active-transcript"
    _write_json(
        shifts_dir / "coord_old_launch.json",
        {
            "conversation_id": coord_cid,
            "level": "L2",
            "role": "feature_coord",
            "launch_utc": _iso(now - 10_800.0),
        },
    )
    tx_coord = brain_dir / coord_cid / ".system_generated" / "logs" / "transcript.jsonl"
    tx_coord.parent.mkdir(parents=True, exist_ok=True)
    tx_coord.write_text('{"step": 1}\n', encoding="utf-8")
    os.utime(tx_coord, (now - 10.0, now - 10.0))

    # Case 2: fresh transcript written BETWEEN candidate scan and pre-archive recheck
    worker_cid = "cid-worker-transcript-during-rpc"
    _write_json(
        shifts_dir / "worker_old_launch.json",
        {
            "conversation_id": worker_cid,
            "level": "L3",
            "role": "builder",
            "launch_utc": _iso(now - 10_800.0),
        },
    )
    tx_worker = shifts_dir / worker_cid / "transcript.jsonl"

    def _state_fn(cid: str) -> str:
        if cid == worker_cid and bus.query_counts[cid] == 2:
            tx_worker.parent.mkdir(parents=True, exist_ok=True)
            tx_worker.write_text('{"step": 2}\n', encoding="utf-8")
            os.utime(tx_worker, (now - 5.0, now - 5.0))
        return "IDLE"

    bus = _FakeOrgBus(state_fn=_state_fn)

    res = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_dir),
        repo_root=str(repo_root),
        dry_run=False,
        stale_zombie_minutes=30.0,
        include_workspace_sweep=False,
        org_bus_mod=bus,
    )

    assert coord_cid in res["skipped_idle_grace"]
    assert worker_cid in res["skipped_recheck"]
    assert bus.pin_calls == []
    assert res["reaped"] == []


def test_p1_16_l0_returning_to_running_protects_older_idle_l1_child(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When parent L0 flips back to RUNNING between scan and archive, its older IDLE L1 is NOT archived."""
    repo_root, shifts_dir = _make_ops(tmp_path)
    now = 1_800_000_000.0
    monkeypatch.setattr(reap_orphans.time, "time", lambda: now)

    _write_json(
        shifts_dir / "l0_old.json",
        {
            "conversation_id": "cid-l0-old",
            "level": "L0",
            "role": "orchestrator",
            "updated_utc": _iso(now - 10_000.0),
        },
    )
    _write_json(
        shifts_dir / "l0_new.json",
        {
            "conversation_id": "cid-l0-new",
            "level": "L0",
            "role": "orchestrator",
            "updated_utc": _iso(now - 5_000.0),
        },
    )
    _write_json(
        shifts_dir / "l1_child.json",
        {
            "conversation_id": "cid-l1-child",
            "parent_conversation_id": "cid-l0-old",
            "level": "L1",
            "role": "domain_lead",
            "updated_utc": _iso(now - 9_000.0),
        },
    )

    l0_old_calls = {"n": 0}

    def _state_fn(cid: str) -> str:
        if cid == "cid-l0-old":
            l0_old_calls["n"] += 1
            # IDLE during initial scan, returns to RUNNING before archive recheck.
            return "IDLE" if l0_old_calls["n"] == 1 else "RUNNING"
        if cid == "cid-l0-new":
            return "RUNNING"
        return "IDLE"

    bus = _FakeOrgBus(state_fn=_state_fn)

    res = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_dir),
        repo_root=str(repo_root),
        dry_run=False,
        stale_zombie_minutes=30.0,
        shift_rotation_grace_seconds=0.0,
        include_workspace_sweep=False,
        org_bus_mod=bus,
    )

    assert bus.pin_calls == []
    assert res["reaped"] == []
    assert "cid-l0-old" in res["skipped_recheck"]
    assert "cid-l1-child" in res["skipped_recheck"]
    assert "cid-l0-old" in res["skipped_running"]


def test_p1_17_rebind_then_same_cid_register_preserves_rotation_grace_at_899s(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """rebind -> register_entry (same CID) -> reap check at 899s preserves rotation grace."""
    from fractalpus.comms import directory as comms_dir

    repo_root, shifts_dir = _make_ops(tmp_path)
    ops_dir = repo_root / ".ops"
    now = 1_800_000_000.0

    # Rebind happens at now - 899s.
    rebind_ts = _iso(now - 899.0)
    comms_dir.rebind_logical_role(
        "l1/main",
        "cid-rebound-new",
        old_cid="cid-rebound-old",
        ops_dir=ops_dir,
    )
    dir_path = ops_dir / "bus_directory.json"
    dir_data = json.loads(dir_path.read_text(encoding="utf-8"))
    dir_data["entries"]["l1/main"]["rebound_at_utc"] = rebind_ts
    dir_data["entries"]["l1/main"]["updated_at_utc"] = rebind_ts
    dir_path.write_text(json.dumps(dir_data), encoding="utf-8")

    # Same-CID metadata refresh happens later (at wall-clock time).
    refreshed = comms_dir.register_entry(
        "l1/main",
        "cid-rebound-new",
        slot="l1_main",
        role="domain_lead",
        level="L1",
        ops_dir=ops_dir,
    )
    assert refreshed["rebound_at_utc"] == rebind_ts
    assert refreshed["updated_at_utc"] != rebind_ts

    monkeypatch.setattr(reap_orphans.time, "time", lambda: now)
    _write_json(
        shifts_dir / "rebound_worker.json",
        {
            "conversation_id": "cid-rebound-new",
            "level": "L3",
            "role": "worker",
            "updated_utc": _iso(now - 10_000.0),
        },
    )

    bus = _FakeOrgBus(states={"cid-rebound-new": "IDLE"})
    res = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_dir),
        repo_root=str(repo_root),
        dry_run=False,
        stale_zombie_minutes=30.0,
        include_workspace_sweep=False,
        org_bus_mod=bus,
    )
    assert "cid-rebound-new" in res["skipped_rotation_grace"]
    assert bus.pin_calls == []

