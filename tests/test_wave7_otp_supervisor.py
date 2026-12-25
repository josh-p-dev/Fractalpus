"""Wave 7D-1 (Issue #115) pytest suite for `scripts/org_bus_supervisor.py`."""
from __future__ import annotations

import argparse
import ast
import json
import os
import pathlib
import sys
import time
import types
from typing import Any

import pytest

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import org_bus_supervisor as sup  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _write_json(path: pathlib.Path, obj: Any) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2), encoding="utf-8")
    return path


def _write_jsonl(path: pathlib.Path, rows: list[dict[str, Any]]) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


def _make_done(path: pathlib.Path, *, slot: str, cid: str, extra: dict[str, Any] | None = None) -> pathlib.Path:
    payload: dict[str, Any] = {
        "slot": slot,
        "conversation_id": cid,
        "status": "completed",
        "completed_utc": "2026-12-18T22:00:00Z",
    }
    if extra:
        payload.update(extra)
    return _write_json(path, payload)


def _make_watch_args(
    *,
    manifest: str = "",
    registry_json: str = "",
    slots: str = "",
    wake_mode: str = "all",
    interval: float = 0.01,
    max_wait: float = 60.0,
    swarm_idle_grace: float = 900.0,
    shifts_dir: str = "",
    only_done: bool = False,
    include_retired: bool = False,
    max_restarts: int = 0,
    stall_seconds: float = 30.0,
    loop_threshold: int = 3,
    ring_buffer_size: int = 12,
    events_out: str = "",
) -> argparse.Namespace:
    return argparse.Namespace(
        manifest=manifest,
        registry_json=registry_json,
        slots=slots,
        wake_mode=wake_mode,
        interval=interval,
        max_wait=max_wait,
        swarm_idle_grace=swarm_idle_grace,
        shifts_dir=shifts_dir,
        only_done=only_done,
        include_retired=include_retired,
        max_restarts=max_restarts,
        stall_seconds=stall_seconds,
        loop_threshold=loop_threshold,
        ring_buffer_size=ring_buffer_size,
        events_out=events_out,
    )


# ---------------------------------------------------------------------------
# 1. Zero circular imports / stdlib purity
# ---------------------------------------------------------------------------

def test_supervisor_module_has_zero_org_bus_imports() -> None:
    src = (_SCRIPTS_DIR / "org_bus_supervisor.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name != "org_bus" and not alias.name.startswith("org_bus.")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert mod != "org_bus" and not mod.startswith("org_bus.")


# ---------------------------------------------------------------------------
# 2. Ring buffer & LOOP_SIGNATURE (>= 3x)
# ---------------------------------------------------------------------------

def test_ring_buffer_hashing_eviction_and_loop_threshold() -> None:
    assert sup.stable_hash("scripts/a.py") == sup.stable_hash("scripts/a.py")
    assert sup.stable_hash("scripts/a.py") != sup.stable_hash("scripts/b.py")

    max_size = 4
    ring = sup.SignatureRingBuffer(max_size=max_size)
    ring.push("edit_file", "a.py", "TargetNotFound")
    ring.push("edit_file", "a.py", "TargetNotFound")
    assert ring.detect_loop(threshold=3) is None

    ring.push("edit_file", "a.py", "TargetNotFound")
    info = ring.detect_loop(threshold=3)
    assert info is not None
    assert info["tool"] == "edit_file"
    assert info["count"] == 3
    assert info["threshold"] == 3
    assert isinstance(info["signature"], (list, tuple)) and info["signature"]

    # Evict oldest repeat via fixed capacity.
    ring.push("run_command", "pytest", "exit_code=1")
    ring.push("run_command", "pytest", "exit_code=2")
    assert len(ring) == max_size
    assert ring.detect_loop(threshold=3) is None


def test_extract_transcript_signatures_jsonl_and_sidecar(tmp_path: pathlib.Path) -> None:
    entries = [
        {"tool": "read_file", "path": "a.py"},  # benign non-error -> ignored
        {"tool": "edit_file", "file_path": "x.py", "error": "Target not found"},
        {"tool_calls": [{"toolName": "edit_file", "file_path": "x.py", "errorMessage": "Target not found"}]},
        {"name": "edit_file", "path": "x.py", "error": "Target not found"},
    ]
    tx = _write_jsonl(tmp_path / "transcript.jsonl", entries)
    ring = sup.extract_transcript_signatures([tx], max_size=12)
    assert len(ring) == len(entries) - 1
    info = ring.detect_loop(threshold=3)
    assert info is not None and info["count"] == 3 and info["tool"] == "edit_file"

    # include_non_errors=True includes the benign read_file call too.
    ring_all = sup.extract_transcript_signatures([tx], max_size=12, include_non_errors=True)
    assert len(ring_all) == len(entries)

    # JSON sidecar with exit_code != 0 and status=error.
    sidecar = _write_json(
        tmp_path / "supervisor_sidecar.json",
        {
            "events": [
                {"tool": "run_command", "CommandLine": "pytest", "exit_code": 1},
                {"tool": "run_command", "CommandLine": "pytest", "exitCode": 1},
                {"tool": "run_command", "CommandLine": "pytest", "exit_code": 1},
                {"tool": "run_command", "CommandLine": "git status", "status": "error"},
            ]
        },
    )
    ring_sc = sup.extract_transcript_signatures([sidecar], max_size=12)
    info_sc = ring_sc.detect_loop(threshold=3)
    assert info_sc is not None
    assert info_sc["tool"] == "run_command"
    assert info_sc["count"] == 3

    # Annotations.title with [SHIFT-ENDED] must be detected even when top-level title is non-empty.
    assert sup.is_retired_entry({"title": "Active Looking", "annotations": {"title": "[SHIFT-ENDED] Active Looking"}}) is True
    assert sup.is_retired_entry({"title": "Live Task", "annotations": {"title": "Live Task"}}) is False

    # JSON sidecar > 128 KiB tail_bytes must still parse completely (not truncate mid-JSON).
    big_sidecar = _write_json(
        tmp_path / "big_sidecar.json",
        {
            "padding": "x" * 160000,
            "events": [
                {"tool": "run_command", "command": "pytest", "exit_code": 1},
                {"tool": "run_command", "command": "pytest", "exit_code": 1},
                {"tool": "run_command", "command": "pytest", "exit_code": 1},
            ],
        },
    )
    assert big_sidecar.stat().st_size > 131072
    big_ring = sup.extract_transcript_signatures([big_sidecar], max_size=12)
    big_info = big_ring.detect_loop(threshold=3)
    assert big_info is not None and big_info["count"] == 3 and big_info["tool"] == "run_command"


# ---------------------------------------------------------------------------
# 3. STALL_IDLE vs active child/descendant/swarm/subagent liveness
# ---------------------------------------------------------------------------

def test_evaluate_stall_idle_respects_state_and_liveness() -> None:
    assert sup.evaluate_stall_idle(
        "l2_a", "cid-a", conv_state="RUNNING", last_progress_ts=0.0, now_ts=500.0, stall_seconds=60.0
    ) is None
    assert sup.evaluate_stall_idle(
        "l2_a",
        "cid-a",
        conv_state="IDLE",
        last_progress_ts=0.0,
        now_ts=500.0,
        stall_seconds=60.0,
        liveness={"busy": True, "reason": "children_active"},
    ) is None
    assert sup.evaluate_stall_idle(
        "l2_a", "cid-a", conv_state="IDLE", last_progress_ts=100.0, now_ts=120.0, stall_seconds=60.0
    ) is None

    evt = sup.evaluate_stall_idle(
        "l2_a", "cid-a", conv_state="IDLE", last_progress_ts=100.0, now_ts=200.0, stall_seconds=60.0
    )
    assert evt is not None
    assert evt["event"] == sup.EVENT_STALL_IDLE
    assert evt["data"]["idle_seconds"] == 100.0


def test_has_active_descendants_transitive_cycle_safe_and_filters_retired(tmp_path: pathlib.Path) -> None:
    shifts = tmp_path / "shifts"
    shifts.mkdir()
    _write_json(shifts / "l2.json", {"conversation_id": "cid-l2", "parent_conversation_id": "cid-l1", "slot": "l2_a"})
    _write_json(shifts / "l3.json", {"conversation_id": "cid-l3", "parent_conversation_id": "cid-l2", "slot": "l3_a"})
    # Cycle back to root must not infinite-loop.
    _write_json(shifts / "cyc.json", {"conversation_id": "cid-l1", "parent_conversation_id": "cid-l3", "slot": "l1_cyc"})
    # Retired child must be ignored.
    _write_json(
        shifts / "ret.json",
        {"conversation_id": "cid-ret", "parent_conversation_id": "cid-l1", "slot": "l2_ret", "retired": True},
    )
    # DONE child must be ignored.
    done_path = _make_done(tmp_path / "done_kid" / "DONE.json", slot="l2_done", cid="cid-done")
    _write_json(
        shifts / "done.json",
        {
            "conversation_id": "cid-done",
            "parent_conversation_id": "cid-l1",
            "slot": "l2_done",
            "done_sentinel": str(done_path),
        },
    )

    desc = sup.has_active_descendants("cid-l1", shifts)
    assert "cid-l2" in desc
    assert "cid-l3" in desc
    assert "cid-ret" not in desc
    assert "cid-done" not in desc
    assert "cid-l1" not in desc


def test_watch_suppresses_idle_no_done_when_subagent_or_descendant_active(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    shifts = tmp_path / "shifts"
    shifts.mkdir()
    # Grandchild L3 active under L2 under L1.
    _write_json(shifts / "l2.json", {"conversation_id": "cid-l2", "parent_conversation_id": "cid-l1", "slot": "l2"})
    _write_json(shifts / "l3.json", {"conversation_id": "cid-l3", "parent_conversation_id": "cid-l2", "slot": "l3"})

    manifest = _write_json(
        tmp_path / "manifest.json",
        {"conversations": [{"slot": "l1_sup", "conversation_id": "cid-l1", "output_dir": str(tmp_path / "out")}]},
    )

    clock = iter([0.0, 25.0, 30.0, 35.0, 40.0, 100.0])
    rc = sup.cmd_watch(
        _make_watch_args(manifest=str(manifest), shifts_dir=str(shifts), max_wait=60.0),
        get_conv_state_fn=lambda _cid: "IDLE",
        has_recent_activity_fn=lambda _cid, **_kw: False,
        sleep_fn=lambda _s: None,
        monotonic_fn=lambda: next(clock),
    )
    out = capsys.readouterr().out
    assert rc == 2  # TIMEOUT, NOT 3 (IDLE_NO_DONE)
    assert "children_active" in out
    assert "IDLE_NO_DONE" not in out

    # Also verify active subagents directory under brain/<cid> suppresses IDLE_NO_DONE.
    brain_root = tmp_path / "brain_root"
    sub_dir = brain_root / "brain" / "cid-solo" / ".system_generated" / "subagents"
    sub_dir.mkdir(parents=True)
    (sub_dir / "worker.log").write_text("active\n", encoding="utf-8")
    os.utime(sub_dir / "worker.log", (time.time(), time.time()))
    manifest2 = _write_json(
        tmp_path / "manifest2.json",
        {"conversations": [{"slot": "l2_solo", "conversation_id": "cid-solo", "output_dir": str(tmp_path / "out2")}]},
    )
    clock2 = iter([0.0, 25.0, 30.0, 35.0, 40.0, 100.0])
    rc2 = sup.cmd_watch(
        _make_watch_args(manifest=str(manifest2), shifts_dir=str(shifts), max_wait=60.0),
        get_conv_state_fn=lambda _cid: "IDLE",
        sleep_fn=lambda _s: None,
        monotonic_fn=lambda: next(clock2),
        brain_roots=[brain_root],
    )
    out2 = capsys.readouterr().out
    assert rc2 == 2
    assert "swarm_active" in out2
    assert "IDLE_NO_DONE" not in out2


# ---------------------------------------------------------------------------
# 4. BLAST_QUARANTINE Airlock minimum-cut on owned_globs
# ---------------------------------------------------------------------------

def test_evaluate_blast_quarantine_scope_and_peer_overlap() -> None:
    peers = [
        {"slot": "l2_peer", "conversation_id": "cid-peer", "owned_globs": ["scripts/other_file.py"]},
        {"slot": "l2_ret", "conversation_id": "cid-ret", "owned_globs": ["scripts/sup_*.py"], "retired": True},
    ]
    clean = sup.evaluate_blast_quarantine(
        "l2_sup",
        "cid-sup",
        owned_globs=["scripts/sup_*.py", "tests/test_sup.py"],
        touched_files=["scripts/sup_core.py", "tests/test_sup.py"],
        peer_entries=peers,
    )
    assert clean is None

    # Out-of-scope edit + active peer glob conflict.
    peers_conflict = [
        {"slot": "l2_peer", "conversation_id": "cid-peer", "owned_globs": ["scripts/org_bus.py"]},
    ]
    evt = sup.evaluate_blast_quarantine(
        "l2_sup",
        "cid-sup",
        owned_globs=["scripts/org_bus*.py"],
        touched_files=["scripts/org_bus_supervisor.py", "README.md"],
        peer_entries=peers_conflict,
    )
    assert evt is not None
    assert evt["event"] == sup.EVENT_BLAST_QUARANTINE
    assert evt["data"]["quarantined"] is True
    assert evt["data"]["out_of_scope_files"] == ["README.md"]
    assert len(evt["data"]["conflicting_globs"]) == 1
    assert evt["data"]["conflicting_globs"][0]["peer_slot"] == "l2_peer"
    assert "README.md" in evt["data"]["cut_globs"]
    assert "scripts/org_bus.py" in evt["data"]["cut_globs"]


def test_cmd_watch_emits_blast_quarantine_to_events_jsonl(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    events_path = tmp_path / "events.jsonl"
    manifest = _write_json(
        tmp_path / "manifest.json",
        {
            "conversations": [
                {
                    "slot": "l2_blast",
                    "conversation_id": "cid-blast",
                    "output_dir": str(tmp_path / "out"),
                    "owned_globs": ["scripts/org_bus_supervisor.py"],
                    "touched_files": ["scripts/org_bus_supervisor.py", "scripts/forbidden.py"],
                }
            ]
        },
    )
    clock = iter([0.0, 5.0, 100.0])
    rc = sup.cmd_watch(
        _make_watch_args(
            manifest=str(manifest),
            shifts_dir=str(tmp_path / "shifts"),
            max_wait=50.0,
            events_out=str(events_path),
        ),
        get_conv_state_fn=lambda _cid: "RUNNING",
        sleep_fn=lambda _s: None,
        monotonic_fn=lambda: next(clock),
    )
    out = capsys.readouterr().out
    assert rc == 2
    assert "BLAST_QUARANTINE" in out
    assert events_path.is_file()
    rows = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    bq_rows = [r for r in rows if r["event"] == sup.EVENT_BLAST_QUARANTINE]
    assert len(bq_rows) == 1
    assert bq_rows[0]["data"]["out_of_scope_files"] == ["scripts/forbidden.py"]


# ---------------------------------------------------------------------------
# 5. Live Shift 5 dogfood fix: auto-skip retired entries
# ---------------------------------------------------------------------------

def test_retired_entries_auto_skipped_and_include_retired_overrides(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    shifts = tmp_path / "shifts"
    shifts.mkdir()
    _write_json(shifts / "cid-card-ret.json", {"conversation_id": "cid-card-ret", "slot": "card_ret", "retired": True})
    _write_json(shifts / "cid-status-ret.json", {"conversation_id": "cid-status-ret", "slot": "status_ret", "status": "retired"})
    _write_json(shifts / "cid-utc-ret.json", {"conversation_id": "cid-utc-ret", "slot": "utc_ret", "retired_utc": "2026-12-18T12:00:00Z"})
    _write_json(shifts / "cid-arch.json", {"conversation_id": "cid-arch", "slot": "arch_ret", "archived": True})
    _write_json(
        shifts / "cid-title-ret.json",
        {"conversation_id": "cid-title-ret", "slot": "title_ret", "title": "[SHIFT-ENDED] L2 Old Worker"},
    )

    conversations = [
        {"slot": "man_ret", "conversation_id": "cid-man-ret", "retired": True},
        {"slot": "card_ret", "conversation_id": "cid-card-ret"},
        {"slot": "status_ret", "conversation_id": "cid-status-ret"},
        {"slot": "utc_ret", "conversation_id": "cid-utc-ret"},
        {"slot": "arch_ret", "conversation_id": "cid-arch"},
        {"slot": "title_ret", "conversation_id": "cid-title-ret"},
        {"slot": "man_title_ret", "conversation_id": "cid-man-title-ret", "title": "[SHIFT-ENDED] Done"},
        {"slot": "live_one", "conversation_id": "cid-live", "output_dir": str(tmp_path / "live")},
    ]
    manifest = _write_json(tmp_path / "manifest.json", {"conversations": conversations})

    active, _, skipped = sup.load_watch_entries(manifest_path=str(manifest), shifts_dir=shifts, include_retired=False)
    assert [e["slot"] for e in active] == ["live_one"]
    assert len(skipped) == len(conversations) - len(active)

    all_entries, _, skipped_none = sup.load_watch_entries(manifest_path=str(manifest), shifts_dir=shifts, include_retired=True)
    assert len(all_entries) == len(conversations)
    assert skipped_none == []

    # When ALL matching entries are retired, cmd_watch returns 0 cleanly without polling.
    all_ret_manifest = _write_json(
        tmp_path / "all_ret.json",
        {"conversations": [{"slot": "old", "conversation_id": "cid-old", "retired": True}]},
    )
    called = []
    rc = sup.cmd_watch(
        _make_watch_args(manifest=str(all_ret_manifest), shifts_dir=str(shifts)),
        get_conv_state_fn=lambda cid: called.append(cid) or "IDLE",
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert called == []
    assert "retired" in out.lower()

    # With mixed active + retired, watch completes immediately when active writes DONE.
    _make_done(tmp_path / "live" / "DONE.json", slot="live_one", cid="cid-live")
    rc_mix = sup.cmd_watch(
        _make_watch_args(manifest=str(manifest), shifts_dir=str(shifts)),
        get_conv_state_fn=lambda _cid: "IDLE",
        has_recent_activity_fn=lambda _cid, **_kw: False,
    )
    assert rc_mix == 0


# ---------------------------------------------------------------------------
# 6. Budgeted one_for_one restart
# ---------------------------------------------------------------------------

def test_restart_budget_and_attempt_one_for_one_restart() -> None:
    budget = sup.RestartBudget(max_restarts=1)
    entry = {"slot": "l2_flaky", "conversation_id": "cid-1"}

    evt1 = sup.attempt_one_for_one_restart(
        entry, reason="LOOP_SIGNATURE", budget=budget, restart_fn=lambda _e, _r: "cid-2"
    )
    assert evt1["event"] == sup.EVENT_RESTART_TRIGGERED
    assert entry["conversation_id"] == "cid-2"
    assert entry["previous_conversation_ids"] == ["cid-1"]
    assert budget.remaining("l2_flaky") == 0

    evt2 = sup.attempt_one_for_one_restart(
        entry, reason="LOOP_SIGNATURE", budget=budget, restart_fn=lambda _e, _r: "cid-3"
    )
    assert evt2["event"] == sup.EVENT_RESTART_EXHAUSTED
    assert entry["conversation_id"] == "cid-2"

    # Missing callback or exception emits RESTART_EXHAUSTED cleanly without crashing.
    b2 = sup.RestartBudget(max_restarts=2)
    e_miss = {"slot": "s1", "conversation_id": "c1"}
    evt_miss = sup.attempt_one_for_one_restart(e_miss, reason="IDLE_NO_DONE", budget=b2, restart_fn=None)
    assert evt_miss["event"] == sup.EVENT_RESTART_EXHAUSTED
    assert evt_miss["data"]["missing_callback"] is True

    def _boom(_e: dict[str, Any], _r: str) -> str:
        raise RuntimeError("spawn failed")

    evt_err = sup.attempt_one_for_one_restart(e_miss, reason="IDLE_NO_DONE", budget=b2, restart_fn=_boom)
    assert evt_err["event"] == sup.EVENT_RESTART_EXHAUSTED
    assert "spawn failed" in evt_err["data"]["error"]

    evt_empty = sup.attempt_one_for_one_restart(e_miss, reason="IDLE_NO_DONE", budget=b2, restart_fn=lambda _e, _r: "")
    assert evt_empty["event"] == sup.EVENT_RESTART_EXHAUSTED


def test_cmd_watch_one_for_one_restart_loop_signature_watermark_no_storm(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tx_path = _write_jsonl(
        tmp_path / "loop.jsonl",
        [
            {"tool": "run_command", "command": "pytest", "exit_code": 1},
            {"tool": "run_command", "command": "pytest", "exit_code": 1},
            {"tool": "run_command", "command": "pytest", "exit_code": 1},
        ],
    )
    done_flaky = tmp_path / "flaky" / "DONE.json"
    done_healthy = tmp_path / "healthy" / "DONE.json"
    _make_done(done_healthy, slot="l2_ok", cid="cid-ok")

    manifest = _write_json(
        tmp_path / "manifest.json",
        {
            "conversations": [
                {
                    "slot": "l2_flaky",
                    "conversation_id": "cid-old",
                    "done_sentinel": str(done_flaky),
                    "transcript_path": str(tx_path),
                },
                {
                    "slot": "l2_ok",
                    "conversation_id": "cid-ok",
                    "done_sentinel": str(done_healthy),
                },
            ]
        },
    )

    restarted_slots: list[tuple[str, str]] = []

    def _restart(entry: dict[str, Any], reason: str) -> str:
        restarted_slots.append((entry["slot"], reason))
        return "cid-new"

    polls = {"n": 0}

    def _sleep(_s: float) -> None:
        polls["n"] += 1
        if polls["n"] == 1:
            # Append a benign non-error line post-restart: byte offset guard must NOT re-read old 3x errors!
            with tx_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"tool": "read_file", "path": "ok.py"}) + "\n")
        # After 2 polls, write DONE for cid-new.
        if polls["n"] == 2:
            _make_done(done_flaky, slot="l2_flaky", cid="cid-new")

    clock = iter([0.0, 1.0, 2.0, 3.0, 4.0])
    events_path = tmp_path / "events.jsonl"
    rc = sup.cmd_watch(
        _make_watch_args(
            manifest=str(manifest),
            shifts_dir=str(tmp_path / "shifts"),
            max_restarts=1,
            events_out=str(events_path),
        ),
        get_conv_state_fn=lambda _cid: "RUNNING",
        sleep_fn=_sleep,
        monotonic_fn=lambda: next(clock),
        restart_fn=_restart,
    )
    assert rc == 0
    assert restarted_slots == [("l2_flaky", sup.EVENT_LOOP_SIGNATURE)]
    rows = [json.loads(l) for l in events_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    event_types = [r["event"] for r in rows]
    assert sup.EVENT_LOOP_SIGNATURE in event_types
    assert sup.EVENT_RESTART_TRIGGERED in event_types
    # Stale unchanged transcript after restart MUST NOT burn RESTART_EXHAUSTED!
    assert sup.EVENT_RESTART_EXHAUSTED not in event_types


# ---------------------------------------------------------------------------
# 7. --manifest and --registry-json parity + CLI flags
# ---------------------------------------------------------------------------

def test_watch_cli_args_and_registry_shapes_parity(tmp_path: pathlib.Path) -> None:
    parser = argparse.ArgumentParser()
    sup.add_watch_cli_args(parser)

    args_m = parser.parse_args([
        "--manifest", "m.json",
        "--include-retired",
        "--max-restarts", "1",
        "--stall-seconds", "120",
        "--loop-threshold", "4",
        "--ring-buffer-size", "20",
        "--events-out", "ev.jsonl",
    ])
    assert args_m.manifest == "m.json"
    assert args_m.include_retired is True
    assert args_m.max_restarts == 1
    assert args_m.stall_seconds == 120.0
    assert args_m.loop_threshold == 4
    assert args_m.ring_buffer_size == 20
    assert args_m.events_out == "ev.jsonl"

    args_r = parser.parse_args(["--registry-json", "r.json"])
    assert args_r.registry_json == "r.json"

    with pytest.raises(SystemExit):
        parser.parse_args(["--manifest", "m.json", "--registry-json", "r.json"])

    # All 4 registry/manifest shapes produce identical active entries.
    shapes = [
        ("manifest", {"conversations": [{"slot": "s1", "conversation_id": "c1"}]}),
        ("entries", {"entries": [{"slot": "s1", "conversation_id": "c1"}]}),
        ("slots", {"slots": {"s1": {"conversation_id": "c1"}}}),
        ("list", [{"slot": "s1", "conversation_id": "c1"}]),
    ]
    for name, payload in shapes:
        p = _write_json(tmp_path / f"{name}.json", payload)
        if name == "manifest":
            active, _, _ = sup.load_watch_entries(manifest_path=str(p))
        else:
            active, _, _ = sup.load_watch_entries(registry_json_path=str(p))
        assert len(active) == 1
        assert active[0]["slot"] == "s1"
        assert active[0]["conversation_id"] == "c1"

    # cmd_watch works with --registry-json directly.
    done_p = _make_done(tmp_path / "reg_out" / "DONE.json", slot="s1", cid="c1")
    reg_p = _write_json(
        tmp_path / "registry.json",
        {"slots": {"s1": {"conversation_id": "c1", "done_sentinel": str(done_p)}}},
    )
    rc = sup.cmd_watch(
        _make_watch_args(registry_json=str(reg_p), shifts_dir=str(tmp_path / "shifts")),
        get_conv_state_fn=lambda _cid: "IDLE",
        has_recent_activity_fn=lambda _cid, **_kw: False,
    )
    assert rc == 0


# ---------------------------------------------------------------------------
# 8. Extracted telemetry & lifecycle helpers
# ---------------------------------------------------------------------------

def test_telemetry_load_and_aggregate_honesty(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app_data = tmp_path / "appdata"
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(app_data))

    art_dir = tmp_path / "art"
    _write_json(
        art_dir / "scratch" / ".pcp_state.json",
        {"conversation_id": "cid-1", "compactions": 2, "steps": 45, "ops_steps": 15, "strategy_steps": 30},
    )
    tel = sup.load_pcp_telemetry("cid-1", artifact_dir=str(art_dir))
    assert tel == {"compactions": 2, "steps": 45, "ops_steps": 15, "strategy_steps": 30}

    # Mismatched conversation_id is strictly ignored (anti-fabrication).
    assert sup.load_pcp_telemetry("cid-other", artifact_dir=str(art_dir)) == {}

    done1 = _make_done(tmp_path / "c1" / "DONE.json", slot="s1", cid="cid-1", extra={"ci_passed": True})
    done2 = _make_done(tmp_path / "c2" / "DONE.json", slot="s2", cid="cid-2", extra={"steps": 10, "ci_passed": False})
    agg, reported = sup._aggregate_child_telemetry(
        [
            {"conversation_id": "cid-1", "done_sentinel": str(done1)},
            {"conversation_id": "cid-2", "done_sentinel": str(done2)},
        ],
        artifact_dir=str(art_dir),
    )
    assert reported == 2
    assert agg["steps"] == 55
    assert agg["compactions"] == 2
    assert agg["ci_passed"] is False


def test_lifecycle_snapshot_handoff_current_md_and_commands(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    done_p = _make_done(tmp_path / "d1" / "DONE.json", slot="s_done", cid="cid-done")
    manifest = _write_json(
        tmp_path / "manifest.json",
        {
            "conversations": [
                {"slot": "s_done", "conversation_id": "cid-done", "done_sentinel": str(done_p)},
                {"slot": "s_pend", "conversation_id": "cid-pend", "output_dir": str(tmp_path / "missing")},
            ]
        },
    )

    def _fake_run(cmd: list[str], **_kw: Any) -> tuple[int, str, str]:
        if "rev-parse" in cmd:
            return 0, "abc1234\n", ""
        if "status" in cmd:
            return 0, "## feat/test\n", ""
        if "worktree" in cmd:
            return 0, f"worktree {repo}\nHEAD abc1234\nbranch refs/heads/main\n\n", ""
        if "pr" in cmd:
            return 0, json.dumps([{"number": 99, "title": "Test PR"}]), ""
        if "issue" in cmd:
            return 0, json.dumps([{"number": 115, "title": "OTP supervisor"}]), ""
        return 1, "", "unknown"

    snap = sup.collect_live_shift_snapshot(repo_root=repo, manifest_path=manifest, run_cmd=_fake_run)
    assert snap["git_head"] == "abc1234"
    assert len(snap["worktrees"]) == 1
    assert snap["open_prs"][0]["number"] == 99
    assert [c["done_ok"] for c in snap["children"]] == [True, False]

    md = sup.render_shift_handoff_md({
        "shift_id": "w7d",
        "schema_version": "1.0",
        "role_level": "L2",
        "conversation_id": "cid-x",
        "parent_conversation_id": "cid-p",
        "handoff_utc": "2026-12-18T22:00:00Z",
        "trigger_level": "yellow",
        "trigger_reasons": ["steps=25"],
        "original_intent_verbatim": "Build supervisor",
        "verified_receipts": ["pytest=0"],
        "active_state": {"git_head": "abc1234"},
        "rejected_paths": ["band-aid"],
        "unresolved_tensions": ["none yet"],
        "first_three_moves": ["m1", "m2", "m3"],
    })
    assert "# Shift Handoff — w7d" in md
    assert "Build supervisor" in md
    assert "1. m1" in md

    cur_md = tmp_path / "CURRENT.md"
    meta = sup.update_current_md(cur_md, summary_lines=["line " + "x" * 200] * 5, max_chars=120)
    assert meta["truncated"] is True
    assert meta["chars"] <= 120
    assert cur_md.is_file()

    # cmd_close_wave (dry_run=False) and cmd_rotate_shift (dry_run=True + L4 rejection).
    hf_out = tmp_path / "handoff"
    retired_cids: list[str] = []
    deps = {
        "snapshot_fn": lambda **_kw: snap,
        "load_config_fn": lambda _r: {"github": {"repo": "o/r"}},
        "resolve_paths_fn": lambda _r, cfg=None: {"ops_runtime_dir": str(tmp_path / "ops"), "current_state_path": str(cur_md)},
        "resolve_shift_budgets_fn": lambda _r, cfg=None: {"max_current_chars": 4096},
        "validate_packet_fn": lambda _p, _k: [],
        "retire_fn": lambda cid, archive=False: (retired_cids.append(cid), {"retired": cid, "archived": archive})[1],
    }

    cw_args = types.SimpleNamespace(
        wave="wave7d",
        intent="close w7d",
        next_move=["ship"],
        manifest=str(manifest),
        repo_root=str(repo),
        ops_dir="",
        current_md=str(cur_md),
        handoff_out=str(hf_out),
        no_retire=False,
        dry_run=False,
        archive=True,
        artifact_dir="",
    )
    assert sup.cmd_close_wave(cw_args, **deps) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["handoff_valid"] is True
    assert retired_cids == ["cid-done"]
    assert (hf_out / "SHIFT_HANDOFF.json").is_file()
    assert (hf_out / "SHIFT_HANDOFF.md").is_file()

    rs_args = types.SimpleNamespace(
        shift_id="shift-7",
        role_level="L3",
        conversation_id="cid-s7",
        parent_cid="cid-p",
        trigger_level="yellow",
        trigger_reason=["steps=30"],
        intent="rotate",
        next_move=[],
        manifest=str(manifest),
        repo_root=str(repo),
        ops_dir="",
        current_md=str(cur_md),
        handoff_out=str(tmp_path / "hf_dry"),
        no_retire=True,
        dry_run=True,
        archive=False,
        artifact_dir="",
    )
    assert sup.cmd_rotate_shift(rs_args, **deps) == 0
    rs_receipt = json.loads(capsys.readouterr().out)
    assert rs_receipt["handoff_valid"] is True
    assert rs_receipt["telemetry"]["steps"] == 30
    assert not (tmp_path / "hf_dry" / "SHIFT_HANDOFF.json").exists()

    rs_bad = types.SimpleNamespace(**{**rs_args.__dict__, "role_level": "L4"})
    with pytest.raises(ValueError, match="caps depth at L3"):
        sup.cmd_rotate_shift(rs_bad, **deps)


# ---------------------------------------------------------------------------
# 9. E2E integration tests through `org_bus.py` CLI & module facade
# ---------------------------------------------------------------------------

def _import_org_bus():
    import org_bus  # noqa: PLC0415
    return org_bus


def test_org_bus_watch_help_and_mutually_exclusive_flags(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import subprocess

    # Help output advertises all new Wave 7D watch flags.
    proc = subprocess.run(
        [sys.executable, "-B", str(_SCRIPTS_DIR / "org_bus.py"), "watch", "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    help_text = proc.stdout + proc.stderr
    for flag in ("--manifest", "--registry-json", "--include-retired", "--max-restarts"):
        assert flag in help_text, f"Missing {flag!r} in `org_bus.py watch --help`:\n{help_text}"

    # Verify top-level `--help` succeeds cleanly.
    proc_top = subprocess.run(
        [sys.executable, "-B", str(_SCRIPTS_DIR / "org_bus.py"), "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=False,
    )
    assert proc_top.returncode == 0, f"stderr={proc_top.stderr}"
    assert "watch" in proc_top.stdout

    # Verify org_bus.main() accepts --manifest, --registry-json, and --max-restarts independently,
    # and rejects passing BOTH --manifest and --registry-json with exit code 2.
    org_bus = _import_org_bus()

    # Mutually exclusive group rejects passing BOTH --manifest and --registry-json with exit code 2.
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py",
            "watch",
            "--manifest", str(tmp_path / "m.json"),
            "--registry-json", str(tmp_path / "r.json"),
        ],
    )
    with pytest.raises(SystemExit) as exc_info:
        org_bus.main()
    assert exc_info.value.code == 2

    # Also verify sup.add_watch_cli_args parses --manifest, --registry-json, --include-retired, --max-restarts.
    parser = argparse.ArgumentParser(allow_abbrev=False)
    sup.add_watch_cli_args(parser)

    args_m = parser.parse_args(["--manifest", str(tmp_path / "m.json"), "--max-restarts", "1"])
    assert args_m.manifest == str(tmp_path / "m.json")
    assert not getattr(args_m, "registry_json", "")
    assert args_m.max_restarts == 1

    args_r = parser.parse_args(["--registry-json", str(tmp_path / "r.json"), "--include-retired"])
    assert args_r.registry_json == str(tmp_path / "r.json")
    assert not getattr(args_r, "manifest", "")
    assert args_r.include_retired is True
    capsys.readouterr()


def test_org_bus_watch_skips_all_retired_signals_and_include_retired_overrides(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    org_bus = _import_org_bus()
    shifts = tmp_path / "shifts"
    shifts.mkdir()

    # Cover every retired signal across manifest entries and shift cards.
    _write_json(shifts / "cid-card-ret.json", {"conversation_id": "cid-card-ret", "slot": "s_card_ret", "retired": True})
    _write_json(shifts / "cid-status.json", {"conversation_id": "cid-status", "slot": "s_status", "status": "retired"})
    _write_json(shifts / "cid-utc.json", {"conversation_id": "cid-utc", "slot": "s_utc", "retired_utc": "2026-12-18T12:00:00Z"})
    _write_json(shifts / "cid-arch.json", {"conversation_id": "cid-arch", "slot": "s_arch", "archived": True})
    _write_json(
        shifts / "cid-title.json",
        {"conversation_id": "cid-title", "slot": "s_title", "title": "[SHIFT-ENDED] Old L2"},
    )
    _write_json(
        shifts / "cid-annot.json",
        {
            "conversation_id": "cid-annot",
            "slot": "s_annot",
            "title": "Active Looking",
            "annotations": {"title": "[SHIFT-ENDED] Active Looking"},
        },
    )

    all_retired_manifest = _write_json(
        tmp_path / "all_retired.json",
        {
            "conversations": [
                {"slot": "s_man_ret", "conversation_id": "cid-man-ret", "retired": True},
                {"slot": "s_card_ret", "conversation_id": "cid-card-ret"},
                {"slot": "s_status", "conversation_id": "cid-status"},
                {"slot": "s_utc", "conversation_id": "cid-utc"},
                {"slot": "s_arch", "conversation_id": "cid-arch"},
                {"slot": "s_title", "conversation_id": "cid-title"},
                {"slot": "s_annot", "conversation_id": "cid-annot"},
            ]
        },
    )

    polled: list[str] = []
    monkeypatch.setattr(org_bus, "get_conv_state", lambda cid: polled.append(cid) or "IDLE")
    monkeypatch.setattr(org_bus, "_has_recent_brain_or_swarm_activity", lambda _cid, **_kw: False)
    monkeypatch.setattr(org_bus.time, "sleep", lambda _s: None)
    clock = iter([0.0, 1.0, 2.0, 100.0])
    monkeypatch.setattr(org_bus.time, "monotonic", lambda: next(clock))

    monkeypatch.setattr(sys, "argv", [
        "org_bus.py",
        "watch",
        "--manifest", str(all_retired_manifest),
        "--shifts-dir", str(shifts),
        "--interval", "0.01",
        "--max-wait", "30",
    ])
    rc_man = org_bus.main()
    out_man = capsys.readouterr().out
    assert rc_man == 0
    assert polled == []
    assert "retired" in out_man.lower()

    # Same retired-skip behavior through --registry-json.
    all_retired_reg = _write_json(
        tmp_path / "all_retired_reg.json",
        {
            "slots": {
                "s_man_ret": {"conversation_id": "cid-man-ret", "retired": True},
                "s_annot": {"conversation_id": "cid-annot", "annotations": {"title": "[SHIFT-ENDED] Done"}},
            }
        },
    )
    monkeypatch.setattr(sys, "argv", [
        "org_bus.py",
        "watch",
        "--registry-json", str(all_retired_reg),
        "--shifts-dir", str(shifts),
        "--interval", "0.01",
        "--max-wait", "30",
    ])
    rc_reg = org_bus.main()
    out_reg = capsys.readouterr().out
    assert rc_reg == 0
    assert polled == []
    assert "retired" in out_reg.lower()

    # --include-retired overrides skipping and polls the retired entries.
    clock_inc = iter([0.0, 5.0, 100.0])
    monkeypatch.setattr(org_bus.time, "monotonic", lambda: next(clock_inc))
    monkeypatch.setattr(sys, "argv", [
        "org_bus.py",
        "watch",
        "--manifest", str(all_retired_manifest),
        "--shifts-dir", str(shifts),
        "--include-retired",
        "--interval", "0.01",
        "--max-wait", "30",
    ])
    rc_inc = org_bus.main()
    capsys.readouterr()
    assert rc_inc in (2, 3)  # TIMEOUT or IDLE_NO_DONE because retired entries were actually polled
    assert "cid-man-ret" in polled
    assert "cid-annot" in polled


def test_org_bus_cmd_watch_max_restarts_one_for_one(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org_bus = _import_org_bus()
    tx_path = _write_jsonl(
        tmp_path / "loop.jsonl",
        [
            {"tool": "run_command", "command": "pytest", "exit_code": 1},
            {"tool": "run_command", "command": "pytest", "exit_code": 1},
            {"tool": "run_command", "command": "pytest", "exit_code": 1},
        ],
    )
    done_flaky = tmp_path / "flaky" / "DONE.json"
    deliv_flaky = tmp_path / "flaky" / "deliverable.md"
    done_healthy = tmp_path / "healthy" / "DONE.json"
    deliv_healthy = tmp_path / "healthy" / "deliverable.md"
    deliv_healthy.parent.mkdir(parents=True, exist_ok=True)
    deliv_healthy.write_text("# Healthy\nok\n", encoding="utf-8")
    _make_done(done_healthy, slot="l2_ok", cid="cid-ok", extra={"deliverable_path": str(deliv_healthy)})
    manifest = _write_json(
        tmp_path / "manifest.json",
        {
            "conversations": [
                {
                    "slot": "l2_flaky",
                    "conversation_id": "cid-old",
                    "done_sentinel": str(done_flaky),
                    "transcript_path": str(tx_path),
                },
                {
                    "slot": "l2_ok",
                    "conversation_id": "cid-ok",
                    "done_sentinel": str(done_healthy),
                },
            ]
        },
    )
    events_path = tmp_path / "events.jsonl"
    restarted: list[tuple[str, str]] = []
    polls = {"n": 0}

    def _restart(entry: dict[str, Any], reason: str) -> str:
        restarted.append((entry["slot"], reason))
        return "cid-new"

    def _sleep(_s: float) -> None:
        polls["n"] += 1
        if polls["n"] == 1:
            with tx_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"tool": "read_file", "path": "ok.py"}) + "\n")
        if polls["n"] == 2:
            deliv_flaky.parent.mkdir(parents=True, exist_ok=True)
            deliv_flaky.write_text("# Flaky Recovered\nok\n", encoding="utf-8")
            _make_done(done_flaky, slot="l2_flaky", cid="cid-new", extra={"deliverable_path": str(deliv_flaky)})

    clock = iter([0.0, 1.0, 2.0, 3.0, 4.0])
    monkeypatch.setattr(org_bus, "get_conv_state", lambda _cid: "RUNNING")
    monkeypatch.setattr(org_bus, "_has_recent_brain_or_swarm_activity", lambda _cid, **_kw: False)
    monkeypatch.setattr(org_bus.time, "sleep", _sleep)
    monkeypatch.setattr(org_bus.time, "monotonic", lambda: next(clock))

    real_sup_cmd_watch = org_bus.org_bus_supervisor.cmd_watch

    def _inject_restart(watch_args: argparse.Namespace, **kwargs: Any) -> int:
        assert watch_args.max_restarts == 1
        kwargs.setdefault("restart_fn", _restart)
        return real_sup_cmd_watch(watch_args, **kwargs)

    monkeypatch.setattr(org_bus.org_bus_supervisor, "cmd_watch", _inject_restart)

    args = _make_watch_args(
        manifest=str(manifest),
        shifts_dir=str(tmp_path / "shifts"),
        max_restarts=1,
        interval=0.01,
        max_wait=60.0,
        events_out=str(events_path),
    )
    rc = org_bus.cmd_watch(args)
    assert rc == 0
    assert restarted == [("l2_flaky", sup.EVENT_LOOP_SIGNATURE)]
    rows = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    ev_names = [r["event"] for r in rows]
    assert sup.EVENT_LOOP_SIGNATURE in ev_names
    assert sup.EVENT_RESTART_TRIGGERED in ev_names
    assert sup.EVENT_RESTART_EXHAUSTED not in ev_names


def test_org_bus_monkeypatch_compat_snapshot_rebind_prune(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    org_bus = _import_org_bus()

    # All three attributes must exist as callable module-level names on org_bus.
    for attr in ("collect_live_shift_snapshot", "rebind_children", "prune_shift_cards"):
        assert hasattr(org_bus, attr), f"org_bus missing {attr}"
        assert callable(getattr(org_bus, attr)), f"org_bus.{attr} is not callable"

    sentinel_snap = {"git_head": "deadbeef", "worktrees": [], "open_prs": [], "children": []}
    monkeypatch.setattr(org_bus, "collect_live_shift_snapshot", lambda **_kw: sentinel_snap)
    assert org_bus.collect_live_shift_snapshot(repo_root=tmp_path) is sentinel_snap

    sentinel_rebind = ({"rebound": 0}, 0)
    monkeypatch.setattr(org_bus, "rebind_children", lambda **_kw: sentinel_rebind)
    assert org_bus.rebind_children() == sentinel_rebind

    sentinel_prune = {"updated": 0, "skipped": 0}
    monkeypatch.setattr(org_bus, "prune_shift_cards", lambda **_kw: sentinel_prune)
    assert org_bus.prune_shift_cards() == sentinel_prune
