"""Regression tests for #1663 (bus watch cleanup & stale-PID pruning),
#1679 (Mode A L3 shared-issue sync & reservation sharing), and #1680 item #2 (CLI --help).
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load_module_from_path(name: str, rel_path: str) -> Any:
    """Load a module from repo-relative path without mutating sys.path."""
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    target = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, target)
    assert spec is not None and spec.loader is not None, f"Cannot load {name} from {target}"
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return mod


obs = _load_module_from_path("org_bus_supervisor", "scripts/org_bus_supervisor.py")
org_bus = _load_module_from_path("org_bus", "scripts/org_bus.py")
pcp_hook = _load_module_from_path("pcp_recovery_hook", "hooks/pcp_recovery_hook.py")
session_start = _load_module_from_path("session_start", "hooks/session_start.py")


@pytest.fixture(scope="module")
def dead_pid() -> int:
    """Spawn and reap a trivial Python subprocess to obtain a guaranteed-exited PID."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    rc = proc.wait(timeout=10)
    assert rc == 0
    return proc.pid


def _make_watch_manifest(tmp_path: pathlib.Path, *, done_path: pathlib.Path | None = None) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = tmp_path / "manifest.json"
    entry: dict[str, Any] = {
        "slot": "l3-worker",
        "conversation_id": "cid-worker-1",
        "done_marker": "DONE",
    }
    if done_path is not None:
        entry["done_sentinel"] = str(done_path)
    manifest_path.write_text(
        json.dumps(
            {
                "repo_root": str(tmp_path),
                "shifts_dir": str(shifts_dir),
                "parent_conversation_id": "cid-parent-watch",
                "entries": [entry],
            }
        ),
        encoding="utf-8",
    )
    return ops_dir, shifts_dir, manifest_path


def _make_watch_args(
    manifest_path: pathlib.Path,
    shifts_dir: pathlib.Path,
    *,
    max_wait: float = 5.0,
) -> argparse.Namespace:
    return argparse.Namespace(
        manifest=[str(manifest_path)],
        registry_json=[],
        all_active=False,
        slots="",
        include_retired=False,
        shifts_dir=str(shifts_dir),
        wake_mode="all",
        only_done=True,
        interval=0.01,
        max_wait=max_wait,
        stall_seconds=60.0,
        heartbeat_sec=0.0,
        events_jsonl="",
    )


def _setup_valid_mission_repo(ws_root: pathlib.Path) -> pathlib.Path:
    ops_dir = ws_root / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "MISSION.json").write_text(
        json.dumps(
            {
                "status": "active",
                "scope_repo": str(ws_root.resolve()),
                "superseded_by": None,
                "revision": 1,
            }
        ),
        encoding="utf-8",
    )
    (ops_dir / "CURRENT.md").write_text("# Mission\nActive mission.\n", encoding="utf-8")
    return ops_dir


def _extract_injected_text(resp: dict[str, Any]) -> str:
    steps = resp.get("injectSteps") or []
    if not steps:
        return ""
    return str(((steps[0].get("systemMessage") or {}).get("systemMessage")) or "")


def _iso_utc_offset(seconds_delta: float) -> str:
    dt = datetime.now(timezone.utc) + timedelta(seconds=seconds_delta)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_done_and_card(
    out_dir: pathlib.Path,
    *,
    card: dict[str, Any] | None,
    done: dict[str, Any],
) -> tuple[pathlib.Path, pathlib.Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    deliv = out_dir / "deliverable.md"
    deliv.write_text("# Deliverable\nVerified.\n", encoding="utf-8")
    done_payload = dict(done)
    done_payload.setdefault("deliverable_path", str(deliv))
    done_path = out_dir / "DONE.json"
    done_path.write_text(json.dumps(done_payload), encoding="utf-8")
    if card is not None:
        (out_dir / "pcp_card.json").write_text(json.dumps(card), encoding="utf-8")
    return done_path, deliv


def _base_strict_l3_done(
    *,
    slot: str = "l3-slot",
    cid: str = "cid-l3-1",
    level: str = "L3",
    gh_issue_updated: Any = False,
    omit_gh_issue_updated: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": "2.0",
        "slot": slot,
        "role": "builder",
        "level": level,
        "model": "gemini-helium-high",
        "status": "completed",
        "conversation_id": cid,
        "completed_utc": "2026-12-25T05:00:00Z",
    }
    if not omit_gh_issue_updated:
        payload["gh_issue_updated"] = gh_issue_updated
    return payload


# ---------------------------------------------------------------------------
# #1663: Bus watch cleanup & stale-PID prompt noise
# ---------------------------------------------------------------------------


def test_cmd_watch_records_pid_and_marks_completed(tmp_path: pathlib.Path) -> None:
    ops_dir, shifts_dir, manifest_path = _make_watch_manifest(tmp_path, done_path=tmp_path / "DONE.json")
    args = _make_watch_args(manifest_path, shifts_dir)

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
    watches_map = json.loads(watches_path.read_text(encoding="utf-8"))["watches"]
    assert len(watches_map) == 1
    watch_id, entry = next(iter(watches_map.items()))
    assert watch_id.startswith("watch-")
    assert isinstance(entry["pid"], int) and not isinstance(entry["pid"], bool)
    assert entry["pid"] == os.getpid()
    assert entry["status"] == "completed"
    assert entry["status"] not in obs._ACTIVE_WATCH_STATUSES


def test_cmd_watch_deregisters_on_timeout_exit_2(tmp_path: pathlib.Path, dead_pid: int) -> None:
    ops_dir, shifts_dir, manifest_path = _make_watch_manifest(tmp_path)
    watches_path = ops_dir / "bus_watches.json"
    watches_path.write_text(
        json.dumps(
            {
                "watches": {
                    "watch-dead-existing": {
                        "watch_id": "watch-dead-existing",
                        "pid": dead_pid,
                        "status": "active",
                    },
                    "watch-done-keep": {
                        "watch_id": "watch-done-keep",
                        "pid": dead_pid,
                        "status": "completed",
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    clock = {"t": 0.0}

    def fake_sleep(sec: float) -> None:
        clock["t"] += 10.0

    rc = obs.cmd_watch(
        _make_watch_args(manifest_path, shifts_dir, max_wait=5.0),
        get_conv_state_fn=lambda cid: "RUNNING",
        has_recent_activity_fn=lambda cid, **kw: True,
        active_children_fn=lambda cid, sdir: [],
        check_done_fn=lambda *a, **kw: (False, "not_done"),
        sleep_fn=fake_sleep,
        monotonic_fn=lambda: clock["t"],
    )
    assert rc == 2

    watches_map = json.loads(watches_path.read_text(encoding="utf-8"))["watches"]
    assert "watch-dead-existing" not in watches_map
    assert list(watches_map.keys()) == ["watch-done-keep"]


@pytest.mark.parametrize("exc_cls", [KeyboardInterrupt, RuntimeError])
def test_cmd_watch_deregisters_on_interrupt_and_uncaught_exception(
    tmp_path: pathlib.Path,
    exc_cls: type[BaseException],
) -> None:
    ops_dir, shifts_dir, manifest_path = _make_watch_manifest(tmp_path)
    watches_path = ops_dir / "bus_watches.json"
    saw_active_with_pid: dict[str, Any] = {}

    def exploding_sleep(sec: float) -> None:
        data = json.loads(watches_path.read_text(encoding="utf-8"))["watches"]
        assert len(data) == 1
        wid, rec = next(iter(data.items()))
        saw_active_with_pid["id"] = wid
        saw_active_with_pid["pid"] = rec["pid"]
        saw_active_with_pid["status"] = rec["status"]
        raise exc_cls("boom")

    with pytest.raises(exc_cls):
        obs.cmd_watch(
            _make_watch_args(manifest_path, shifts_dir, max_wait=30.0),
            get_conv_state_fn=lambda cid: "RUNNING",
            has_recent_activity_fn=lambda cid, **kw: True,
            active_children_fn=lambda cid, sdir: [],
            check_done_fn=lambda *a, **kw: (False, "not_done"),
            sleep_fn=exploding_sleep,
        )

    assert saw_active_with_pid["status"] == "active"
    assert saw_active_with_pid["pid"] == os.getpid()
    watches_map = json.loads(watches_path.read_text(encoding="utf-8"))["watches"]
    assert saw_active_with_pid["id"] not in watches_map
    assert watches_map == {}


@pytest.mark.parametrize(
    ("mod_name", "mod"),
    [
        ("org_bus_supervisor", obs),
        ("pcp_recovery_hook", pcp_hook),
        ("session_start", session_start),
    ],
)
def test_is_pid_alive_across_modules(mod_name: str, mod: Any, dead_pid: int) -> None:
    fn = mod._is_pid_alive
    assert fn(os.getpid()) is True, mod_name
    for bad in (0, -1, None, "abc", True, False):
        assert fn(bad) is False, f"{mod_name} should treat {bad!r} as dead"
    assert fn(dead_pid) is False, f"{mod_name} should treat exited PID {dead_pid} as dead"


def test_prune_dead_watches_map_semantics(dead_pid: int) -> None:
    now_ts = time.time()
    old_utc = (datetime.fromtimestamp(now_ts, tz=timezone.utc) - timedelta(seconds=2400)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    fresh_utc = (datetime.fromtimestamp(now_ts, tz=timezone.utc) - timedelta(seconds=60)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    watches_map: dict[str, Any] = {
        "keep-self": {"pid": dead_pid, "status": "active"},
        "dead-active": {"pid": dead_pid, "status": "active"},
        "live-active": {"pid": os.getpid(), "status": "active"},
        "expired-legacy": {"status": "active", "updated_utc": old_utc},
        "fresh-legacy": {"status": "active", "updated_utc": fresh_utc},
        "synthetic-no-pid-no-ts": {"status": "active"},
        "completed-dead": {"pid": dead_pid, "status": "completed"},
    }
    changed = obs._prune_dead_watches_map(watches_map, keep_watch_id="keep-self", now_ts=now_ts)
    assert changed is True
    assert set(watches_map.keys()) == {
        "keep-self",
        "live-active",
        "fresh-legacy",
        "synthetic-no-pid-no-ts",
        "completed-dead",
    }


def test_hooks_prune_dead_and_stale_watches_without_noise(
    tmp_path: pathlib.Path,
    dead_pid: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_NO_AUTO_PLUGIN_SYNC", "1")
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "__no_user_cfg__.json"))
    # Ensure hook-level pruning itself is tested (not masked by supervisor restore).
    monkeypatch.setattr(obs, "restore_persisted_watches", lambda *a, **kw: {"restored": 0})

    ws_root = tmp_path / f"ws_only_dead_{os.getpid()}"
    ops_dir = _setup_valid_mission_repo(ws_root)
    watches_path = ops_dir / "bus_watches.json"
    stale_utc = _iso_utc_offset(-3600)

    # Case 1: Only dead-PID and expired-legacy entries -> ZERO [ACTIVE BUS WATCHES] and pruned from disk.
    watches_path.write_text(
        json.dumps(
            {
                "watches": {
                    "watch-dead": {"watch_id": "watch-dead", "pid": dead_pid, "status": "active"},
                    "watch-stale-legacy": {"watch_id": "watch-stale-legacy", "status": "active", "updated_utc": stale_utc},
                    "watch-completed": {"watch_id": "watch-completed", "pid": dead_pid, "status": "completed"},
                }
            }
        ),
        encoding="utf-8",
    )

    pcp_out_dead = pcp_hook._check_bus_watches({"cwd": str(ws_root)})
    assert "[ACTIVE BUS WATCHES]" not in pcp_out_dead
    assert pcp_out_dead == ""
    after_pcp_dead = json.loads(watches_path.read_text(encoding="utf-8"))["watches"]
    assert set(after_pcp_dead.keys()) == {"watch-completed"}

    # Re-seed dead entries for session_start.
    watches_path.write_text(
        json.dumps(
            {
                "watches": {
                    "watch-dead": {"watch_id": "watch-dead", "pid": dead_pid, "status": "active"},
                    "watch-stale-legacy": {"watch_id": "watch-stale-legacy", "status": "active", "updated_utc": stale_utc},
                    "watch-completed": {"watch_id": "watch-completed", "pid": dead_pid, "status": "completed"},
                }
            }
        ),
        encoding="utf-8",
    )
    ss_resp_dead = session_start.build_session_injection({"cwd": str(ws_root)})
    assert "[ACTIVE BUS WATCHES]" not in _extract_injected_text(ss_resp_dead)
    after_ss_dead = json.loads(watches_path.read_text(encoding="utf-8"))["watches"]
    assert set(after_ss_dead.keys()) == {"watch-completed"}

    # Case 2: Mixed live-PID, synthetic legacy (no pid, no ts), dead-PID, and expired-legacy.
    mixed_payload = {
        "watches": {
            "watch-dead": {"watch_id": "watch-dead", "pid": dead_pid, "status": "active"},
            "watch-stale-legacy": {"watch_id": "watch-stale-legacy", "status": "active", "updated_utc": stale_utc},
            "watch-live": {"watch_id": "watch-live", "pid": os.getpid(), "conversation_id": "cid-live", "status": "active"},
            "watch-synthetic": {"watch_id": "watch-synthetic", "conversation_id": "cid-synth", "status": "active"},
            "watch-completed": {"watch_id": "watch-completed", "pid": dead_pid, "status": "completed"},
        }
    }

    watches_path.write_text(json.dumps(mixed_payload), encoding="utf-8")
    pcp_out_mixed = pcp_hook._check_bus_watches({"cwd": str(ws_root)})
    assert "[ACTIVE BUS WATCHES]" in pcp_out_mixed
    assert "cid-live" in pcp_out_mixed
    assert "cid-synth" in pcp_out_mixed
    assert "watch-dead" not in pcp_out_mixed
    assert "watch-stale-legacy" not in pcp_out_mixed
    after_pcp_mixed = json.loads(watches_path.read_text(encoding="utf-8"))["watches"]
    assert set(after_pcp_mixed.keys()) == {"watch-live", "watch-synthetic", "watch-completed"}

    watches_path.write_text(json.dumps(mixed_payload), encoding="utf-8")
    ss_resp_mixed = session_start.build_session_injection({"cwd": str(ws_root)})
    ss_txt_mixed = _extract_injected_text(ss_resp_mixed)
    assert "[ACTIVE BUS WATCHES]" in ss_txt_mixed
    assert "cid-live" in ss_txt_mixed
    assert "cid-synth" in ss_txt_mixed
    assert "watch-dead" not in ss_txt_mixed
    assert "watch-stale-legacy" not in ss_txt_mixed
    after_ss_mixed = json.loads(watches_path.read_text(encoding="utf-8"))["watches"]
    assert set(after_ss_mixed.keys()) == {"watch-live", "watch-synthetic", "watch-completed"}


# ---------------------------------------------------------------------------
# #1679: Mode A L3 shared-issue sync & shared-registry reservations
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path_kind", ["sibling_parent_card", "shifts_dir_card", "parent_issue_and_flag"])
@pytest.mark.parametrize("gh_mode", ["false", "omitted"])
def test_l3_inherited_parent_ticket_passes_done_validation(
    tmp_path: pathlib.Path,
    path_kind: str,
    gh_mode: str,
) -> None:
    ticket = "1679"
    parent_cid = "cid-parent-l2"
    l3_cid = "cid-l3-child"
    card: dict[str, Any] = {
        "conversation_id": l3_cid,
        "slot": "l3-slot",
        "level": "L3",
        "ticket_issue": ticket,
        "workspace_root": str(tmp_path),
    }

    if path_kind == "sibling_parent_card":
        parent_dir = tmp_path / "run_parent"
        parent_dir.mkdir(parents=True, exist_ok=True)
        (parent_dir / "pcp_card.json").write_text(
            json.dumps({"conversation_id": parent_cid, "level": "L2", "ticket_issue": ticket}),
            encoding="utf-8",
        )
        card["parent_conversation_id"] = parent_cid
        out_dir = parent_dir / "l3-slot"
    elif path_kind == "shifts_dir_card":
        shifts_dir = tmp_path / ".ops" / "shifts"
        shifts_dir.mkdir(parents=True, exist_ok=True)
        (shifts_dir / f"{parent_cid}.json").write_text(
            json.dumps({"conversation_id": parent_cid, "level": "L2", "ticket_issue": ticket}),
            encoding="utf-8",
        )
        card["parent_conversation_id"] = parent_cid
        out_dir = tmp_path / "isolated_runs" / "l3-slot"
    else:
        card["parent_issue"] = ticket
        card["inherited_parent_issue"] = True
        out_dir = tmp_path / "flag_runs" / "l3-slot"

    done_payload = _base_strict_l3_done(
        cid=l3_cid,
        gh_issue_updated=False,
        omit_gh_issue_updated=(gh_mode == "omitted"),
    )
    done_path, _ = _write_done_and_card(out_dir, card=card, done=done_payload)
    errs = org_bus.validate_json_packet(done_path, "done", expected_cid=l3_cid, expected_slot="l3-slot")
    assert errs == [], f"Unexpected errors for {path_kind}/{gh_mode}: {errs}"


def test_l3_inherited_parent_ticket_still_rejects_non_bool_gh_issue_updated(tmp_path: pathlib.Path) -> None:
    out_dir = tmp_path / "l3-bad-bool"
    card = {
        "conversation_id": "cid-l3-1",
        "slot": "l3-slot",
        "level": "L3",
        "ticket_issue": "1679",
        "parent_issue": "1679",
        "inherited_parent_issue": True,
    }
    done_path, _ = _write_done_and_card(
        out_dir,
        card=card,
        done=_base_strict_l3_done(gh_issue_updated="yes"),
    )
    errs = org_bus.validate_json_packet(done_path, "done", expected_cid="cid-l3-1", expected_slot="l3-slot")
    assert any("invalid_or_non_bool:gh_issue_updated" in e for e in errs), errs


def test_l2_and_distinct_ticket_l3_still_require_gh_issue_updated_true(tmp_path: pathlib.Path) -> None:
    # L2 with gh_issue_updated=False must still fail.
    l2_out = tmp_path / "l2-unsynced"
    l2_done_path, _ = _write_done_and_card(
        l2_out,
        card={"conversation_id": "cid-l2", "slot": "l2-slot", "level": "L2", "ticket_issue": "1679"},
        done=_base_strict_l3_done(slot="l2-slot", cid="cid-l2", level="L2", gh_issue_updated=False),
    )
    l2_errs = org_bus.validate_json_packet(l2_done_path, "done", expected_cid="cid-l2", expected_slot="l2-slot")
    assert any(e.startswith("missing_gh_issue_sync:") for e in l2_errs), l2_errs

    # L3 bound to its OWN distinct ticket (different from parent L2's ticket) must still fail.
    parent_dir = tmp_path / "parent_l2"
    parent_dir.mkdir(parents=True, exist_ok=True)
    (parent_dir / "pcp_card.json").write_text(
        json.dumps({"conversation_id": "cid-parent-l2", "level": "L2", "ticket_issue": "1679"}),
        encoding="utf-8",
    )
    l3_out = parent_dir / "l3-own-ticket"
    l3_done_path, _ = _write_done_and_card(
        l3_out,
        card={
            "conversation_id": "cid-l3-own",
            "slot": "l3-own",
            "level": "L3",
            "ticket_issue": "1681",
            "parent_conversation_id": "cid-parent-l2",
            "parent_issue": "1679",
        },
        done=_base_strict_l3_done(slot="l3-own", cid="cid-l3-own", level="L3", gh_issue_updated=False),
    )
    l3_errs = org_bus.validate_json_packet(l3_done_path, "done", expected_cid="cid-l3-own", expected_slot="l3-own")
    assert any(e.startswith("missing_gh_issue_sync:") for e in l3_errs), l3_errs


def test_reservation_conflicts_l3_shared_parent_ticket_and_settled_done(tmp_path: pathlib.Path) -> None:
    now = datetime(2026, 12, 25, 5, 0, 0, tzinfo=timezone.utc)
    # _make_reservation_record preserves L3 metadata.
    rec = org_bus._make_reservation_record(
        slot="l3-a",
        owned_globs=["scripts/a.py"],
        ticket_issue="1679",
        level="L3",
        parent_conversation_id="cid-parent-l2",
        parent_issue="1679",
        output_dir=str(tmp_path / "l3-a"),
        done_sentinel=str(tmp_path / "l3-a" / "DONE.json"),
        now=now,
    )
    assert rec["level"] == "L3"
    assert rec["parent_conversation_id"] == "cid-parent-l2"
    assert rec["parent_issue"] == "1679"
    assert rec["output_dir"] == str(tmp_path / "l3-a")
    assert rec["done_sentinel"] == str(tmp_path / "l3-a" / "DONE.json")

    # Parallel Mode A L3 slots sharing parent L2 ticket with disjoint globs are ALLOWED.
    existing_l3 = {
        "slot": "l3-a",
        "status": "running",
        "conversation_id": "cid-l3-a",
        "level": "L3",
        "parent_conversation_id": "cid-parent-l2",
        "ticket_issue": "1679",
        "owned_globs": ["scripts/a.py"],
    }
    cand_l3_disjoint = {
        "slot": "l3-b",
        "level": "L3",
        "parent_conversation_id": "cid-parent-l2",
        "ticket_issue": "1679",
        "owned_globs": ["scripts/b.py"],
    }
    org_bus._validate_reservation_conflicts([existing_l3], [cand_l3_disjoint], now=now)

    # Overlapping owned_globs between parallel L3 slots STILL rejected.
    cand_l3_overlap = {
        "slot": "l3-b",
        "level": "L3",
        "parent_conversation_id": "cid-parent-l2",
        "ticket_issue": "1679",
        "owned_globs": ["scripts/a.py"],
    }
    with pytest.raises(ValueError, match="overlap"):
        org_bus._validate_reservation_conflicts([existing_l3], [cand_l3_overlap], now=now)

    # Duplicate L2 ticket reservation STILL rejected.
    existing_l2 = {
        "slot": "l2-a",
        "status": "running",
        "conversation_id": "cid-l2-a",
        "level": "L2",
        "ticket_issue": "1679",
        "owned_globs": ["scripts/a.py"],
    }
    cand_l2_dup = {
        "slot": "l2-b",
        "level": "L2",
        "ticket_issue": "1679",
        "owned_globs": ["scripts/b.py"],
    }
    with pytest.raises(ValueError, match="Ticket issue #1679"):
        org_bus._validate_reservation_conflicts([existing_l2], [cand_l2_dup], now=now)

    # L2 + L3 collision on same ticket STILL rejected.
    with pytest.raises(ValueError, match="Ticket issue #1679"):
        org_bus._validate_reservation_conflicts([existing_l2], [cand_l3_disjoint], now=now)

    # Prior slot with valid settled DONE.json on disk allows reuse of slot, ticket, and globs.
    settled_dir = tmp_path / "l3-settled"
    settled_done, _ = _write_done_and_card(
        settled_dir,
        card=None,
        done={"slot": "l3-a", "conversation_id": "cid-l3-a", "status": "completed", "completed_utc": "2026-12-25T04:55:00Z"},
    )
    existing_settled = {
        "slot": "l3-a",
        "status": "running",
        "conversation_id": "cid-l3-a",
        "level": "L3",
        "ticket_issue": "1679",
        "owned_globs": ["scripts/a.py"],
        "done_sentinel": str(settled_done),
    }
    assert org_bus._entry_has_settled_done(existing_settled) is True
    org_bus._validate_reservation_conflicts(
        [existing_settled],
        [{"slot": "l3-a", "level": "L3", "ticket_issue": "1679", "owned_globs": ["scripts/a.py"]}],
        now=now,
    )

    # Stale DONE.json MUST NOT bypass an active `reserving` lock.
    existing_reserving_with_stale_done = org_bus._make_reservation_record(
        slot="l3-a",
        owned_globs=["scripts/a.py"],
        ticket_issue="1679",
        level="L3",
        done_sentinel=str(settled_done),
        now=now,
    )
    with pytest.raises(ValueError, match="active pending reservation"):
        org_bus._validate_reservation_conflicts(
            [existing_reserving_with_stale_done],
            [{"slot": "l3-a", "level": "L3", "ticket_issue": "1679", "owned_globs": ["scripts/a.py"]}],
            now=now,
        )


# ---------------------------------------------------------------------------
# #1680 item #2: CLI --help reflects config-driven model routing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("subcmd", ["launch-sniper", "launch-one"])
def test_cli_help_reflects_config_driven_model_routing(
    subcmd: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "argv", ["org_bus.py", subcmd, "--help"])
    with pytest.raises(SystemExit) as exc_info:
        org_bus.main()
    assert exc_info.value.code == 0
    help_text = capsys.readouterr().out
    assert "L2=helium-high" not in help_text
    assert "fractalpus.config.json" in help_text
    assert ".ops/fractalpus.json" in help_text
