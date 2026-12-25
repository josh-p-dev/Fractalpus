"""Unit & integration tests for STALL_SUBTREE and active background-task detection.

Covers the Wave 5 supervisor contract in ``scripts/org_bus_supervisor.py``:
- Constants & exports (``EVENT_STALL_SUBTREE``, ``DEFAULT_SUBTREE_STALL_SECONDS``,
  ``DEFAULT_STALL_SECONDS == 180.0``, and exported helpers).
- ``detect_active_background_tasks`` across all 3 signals and both brain-root layouts.
- ``check_child_liveness`` always evaluating background tasks even when
  ``has_recent_activity_fn`` is provided.
- ``cmd_watch`` subtree stall detection, custom ``--stall-seconds``, progress-watermark
  suppression, background-task suppression (parent & descendant), finished-task
  ``IDLE_NO_DONE`` handling, and ``.ops/bus_watches.json`` status persistence.

Loads ``scripts/org_bus_supervisor.py`` via ``importlib.util.spec_from_file_location``
with zero ``sys.path`` mutations. 100% deterministic and offline.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import pathlib
import sys
import time
from datetime import datetime, timezone
from typing import Any

import pytest

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SUPERVISOR_PATH = _REPO_ROOT / "scripts" / "org_bus_supervisor.py"


def _load_supervisor_module() -> Any:
    spec = importlib.util.spec_from_file_location(
        "org_bus_supervisor_stall_bgtask_under_test",
        _SUPERVISOR_PATH,
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


sup = _load_supervisor_module()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _utc_iso(ts: float | None = None) -> str:
    ref = time.time() if ts is None else float(ts)
    return datetime.fromtimestamp(ref, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_json(path: pathlib.Path, obj: Any) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2), encoding="utf-8")
    return path


def _write_jsonl(path: pathlib.Path, rows: list[dict[str, Any]]) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


def _make_done(
    path: pathlib.Path,
    *,
    slot: str,
    cid: str,
    extra: dict[str, Any] | None = None,
) -> pathlib.Path:
    payload: dict[str, Any] = {
        "slot": slot,
        "conversation_id": cid,
        "status": "completed",
        "completed_utc": "2026-12-25T00:00:00Z",
    }
    if extra:
        payload.update(extra)
    return _write_json(path, payload)


def _cid_sys_dir(brain_root: pathlib.Path, cid: str, *, layout: str = "nested") -> pathlib.Path:
    if layout == "nested":
        return brain_root / "brain" / cid / ".system_generated"
    if layout == "direct":
        return brain_root / cid / ".system_generated"
    raise ValueError(f"Unknown layout: {layout!r}")


def _make_watch_args(
    *,
    manifest: str = "",
    registry_json: str = "",
    slots: str = "",
    wake_mode: str = "all",
    interval: float = 0.01,
    max_wait: float = 1800.0,
    swarm_idle_grace: float = 900.0,
    shifts_dir: str = "",
    only_done: bool = False,
    include_retired: bool = False,
    max_restarts: int = 0,
    stall_seconds: float | None = 180.0,
    loop_threshold: int = 3,
    ring_buffer_size: int = 12,
    events_out: str = "",
    heartbeat_sec: float = 0.0,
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
        heartbeat_sec=heartbeat_sec,
    )


def _parse_tagged_json_lines(output: str, tag: str) -> list[Any]:
    prefix = f"[{tag}] "
    parsed: list[Any] = []
    for line in output.splitlines():
        if line.startswith(prefix):
            parsed.append(json.loads(line[len(prefix) :]))
    return parsed


def _read_watch_statuses(repo_root: pathlib.Path) -> list[str]:
    watches_path = repo_root / ".ops" / "bus_watches.json"
    assert watches_path.is_file(), f"Expected persisted watch registry at {watches_path}"
    data = json.loads(watches_path.read_text(encoding="utf-8"))
    watches = data.get("watches")
    assert isinstance(watches, dict) and watches
    return [str(w.get("status") or "") for w in watches.values() if isinstance(w, dict)]


# ---------------------------------------------------------------------------
# 0. Constants & exports contract
# ---------------------------------------------------------------------------


def test_stall_subtree_and_bgtask_constants_and_exports() -> None:
    assert sup.EVENT_STALL_SUBTREE == "STALL_SUBTREE"
    assert sup.EVENT_STALL_SUBTREE in sup.VALID_SUPERVISOR_EVENTS
    assert sup.DEFAULT_SUBTREE_STALL_SECONDS == 180.0
    assert sup.DEFAULT_STALL_SECONDS == 180.0

    for name in (
        "EVENT_STALL_SUBTREE",
        "DEFAULT_SUBTREE_STALL_SECONDS",
        "detect_active_background_tasks",
        "snapshot_subtree_progress",
        "evaluate_stall_subtree",
    ):
        assert name in sup.__all__, f"{name!r} missing from __all__"
        assert hasattr(sup, name), f"{name!r} missing on module"

    parser = argparse.ArgumentParser()
    sup.add_watch_cli_args(parser)
    default_args = parser.parse_args(["--manifest", "m.json"])
    assert default_args.stall_seconds == 180.0
    custom_args = parser.parse_args(["--manifest", "m.json", "--stall-seconds", "45"])
    assert custom_args.stall_seconds == 45.0


# ---------------------------------------------------------------------------
# 1. IDLE/children_active zero-progress > 180s under --only-done
# ---------------------------------------------------------------------------


def test_stall_subtree_idle_children_active_only_done(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    shifts = tmp_path / ".ops" / "shifts"
    shifts.mkdir(parents=True)
    brain_root = tmp_path / "brain_root"
    now = time.time()

    _write_json(
        shifts / "l2.json",
        {
            "conversation_id": "cid-l2",
            "parent_conversation_id": "cid-l1",
            "slot": "l2_domain",
            "output_dir": str(tmp_path / "out_l2"),
        },
    )
    _write_json(
        shifts / "l3.json",
        {
            "conversation_id": "cid-l3",
            "parent_conversation_id": "cid-l2",
            "slot": "l3_worker",
            "output_dir": str(tmp_path / "out_l3"),
        },
    )

    # Static transcript/steps files: L3 deliberately older (stalest AND deepest).
    def _backdate_tree(root_dir: pathlib.Path, ts: float) -> None:
        for p in sorted(root_dir.rglob("*"), reverse=True):
            os.utime(p, (ts, ts))
        os.utime(root_dir, (ts, ts))

    l2_sys = _cid_sys_dir(brain_root, "cid-l2")
    _write_jsonl(l2_sys / "logs" / "transcript.jsonl", [{"step": 1, "status": "DONE"}])
    (l2_sys / "steps" / "001").mkdir(parents=True)
    _backdate_tree(l2_sys, now - 100.0)

    l3_sys = _cid_sys_dir(brain_root, "cid-l3")
    _write_jsonl(l3_sys / "logs" / "transcript.jsonl", [{"step": 1, "status": "DONE"}])
    (l3_sys / "steps" / "001").mkdir(parents=True)
    _backdate_tree(l3_sys, now - 400.0)

    manifest = _write_json(
        tmp_path / "manifest.json",
        {
            "repo_root": str(tmp_path),
            "conversations": [
                {
                    "slot": "l1_lead",
                    "conversation_id": "cid-l1",
                    "output_dir": str(tmp_path / "out_l1"),
                }
            ],
        },
    )
    events_path = tmp_path / "events.jsonl"
    clock = iter([0.0, 30.0, 90.0, 185.0, 600.0])

    rc = sup.cmd_watch(
        _make_watch_args(
            manifest=str(manifest),
            shifts_dir=str(shifts),
            max_wait=1800.0,
            only_done=True,
            events_out=str(events_path),
        ),
        get_conv_state_fn=lambda _c: "IDLE",
        has_recent_activity_fn=lambda _c, **_kw: False,
        sleep_fn=lambda _s: None,
        monotonic_fn=lambda: next(clock),
        brain_roots=[brain_root],
    )
    out = capsys.readouterr().out

    assert rc == 4
    stall_lines = _parse_tagged_json_lines(out, "STALL_SUBTREE")
    wake_lines = _parse_tagged_json_lines(out, "WAKE_STALL_SUBTREE")
    sup_events = _parse_tagged_json_lines(out, "SUPERVISOR_EVENT")
    assert len(stall_lines) == 1
    assert len(wake_lines) == 1
    assert any(e.get("event") == sup.EVENT_STALL_SUBTREE for e in sup_events)

    data = stall_lines[0]
    assert data["slot"] == "l1_lead"
    assert data["conversation_id"] == "cid-l1"
    assert data["offending_cid"] == "cid-l3"
    assert data["offending_slot"] == "l3_worker"
    assert data["last_activity_age_s"] >= 180.0
    assert data["stall_seconds"] == 180.0
    assert data["subtree_step_delta"] == 0
    assert data["only_done"] is True
    assert data["liveness_reason"] == "children_active"
    assert "cid-l2" in data["active_descendants"]
    assert "cid-l3" in data["active_descendants"]
    assert set(["cid-l1", "cid-l2", "cid-l3"]).issubset(set(data["subtree_cids"]))

    assert _read_watch_statuses(tmp_path) == ["stalled"]
    assert events_path.is_file()
    persisted_events = [
        json.loads(line)
        for line in events_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(e.get("event") == "STALL_SUBTREE" for e in persisted_events)


# ---------------------------------------------------------------------------
# 2. IDLE/swarm_active zero-progress > 180s
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("activity_subdir", ["subagents", "swarm"])
def test_stall_subtree_idle_swarm_active(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    activity_subdir: str,
) -> None:
    shifts = tmp_path / ".ops" / "shifts"
    shifts.mkdir(parents=True)
    brain_root = tmp_path / "brain_root"
    cid = f"cid-swarm-{activity_subdir}"
    slot = f"l2_{activity_subdir}"

    act_dir = _cid_sys_dir(brain_root, cid) / activity_subdir
    act_dir.mkdir(parents=True)
    worker_log = act_dir / "worker.log"
    worker_log.write_text("idle waiting\n", encoding="utf-8")
    now = time.time()
    os.utime(worker_log, (now, now))

    manifest = _write_json(
        tmp_path / "manifest.json",
        {
            "repo_root": str(tmp_path),
            "conversations": [
                {
                    "slot": slot,
                    "conversation_id": cid,
                    "output_dir": str(tmp_path / "out"),
                }
            ],
        },
    )
    clock = iter([0.0, 60.0, 120.0, 190.0, 500.0])

    rc = sup.cmd_watch(
        _make_watch_args(
            manifest=str(manifest),
            shifts_dir=str(shifts),
            max_wait=1800.0,
            swarm_idle_grace=900.0,
        ),
        get_conv_state_fn=lambda _c: "IDLE",
        sleep_fn=lambda _s: None,
        monotonic_fn=lambda: next(clock),
        brain_roots=[brain_root],
    )
    out = capsys.readouterr().out

    assert rc == 4
    stall_lines = _parse_tagged_json_lines(out, "STALL_SUBTREE")
    wake_lines = _parse_tagged_json_lines(out, "WAKE_STALL_SUBTREE")
    assert len(stall_lines) == 1
    assert len(wake_lines) == 1
    data = stall_lines[0]
    assert data["offending_cid"] == cid
    assert data["offending_slot"] == slot
    assert data["last_activity_age_s"] >= 180.0
    assert data["subtree_step_delta"] == 0
    assert data["liveness_reason"] == "swarm_active"
    assert _read_watch_statuses(tmp_path) == ["stalled"]


# ---------------------------------------------------------------------------
# 3. Custom --stall-seconds 45 overrides 180s default
# ---------------------------------------------------------------------------


def test_stall_subtree_custom_stall_seconds_45(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    shifts = tmp_path / ".ops" / "shifts"
    shifts.mkdir(parents=True)
    _write_json(
        shifts / "l2.json",
        {
            "conversation_id": "cid-l2-45",
            "parent_conversation_id": "cid-l1-45",
            "slot": "l2_45",
        },
    )
    manifest = _write_json(
        tmp_path / "manifest.json",
        {
            "repo_root": str(tmp_path),
            "conversations": [
                {
                    "slot": "l1_45",
                    "conversation_id": "cid-l1-45",
                    "output_dir": str(tmp_path / "out"),
                }
            ],
        },
    )
    clock = iter([0.0, 10.0, 25.0, 40.0, 56.0, 200.0])

    rc = sup.cmd_watch(
        _make_watch_args(
            manifest=str(manifest),
            shifts_dir=str(shifts),
            max_wait=600.0,
            stall_seconds=45.0,
            only_done=True,
        ),
        get_conv_state_fn=lambda _c: "IDLE",
        has_recent_activity_fn=lambda _c, **_kw: False,
        sleep_fn=lambda _s: None,
        monotonic_fn=lambda: next(clock),
        brain_roots=[tmp_path / "empty_brain"],
    )
    out = capsys.readouterr().out

    assert rc == 4
    stall_lines = _parse_tagged_json_lines(out, "STALL_SUBTREE")
    assert len(stall_lines) == 1
    data = stall_lines[0]
    assert data["stall_seconds"] == 45.0
    assert 45.0 <= data["last_activity_age_s"] < 180.0
    assert data["offending_cid"] == "cid-l2-45"
    assert data["offending_slot"] == "l2_45"
    assert data["subtree_step_delta"] == 0
    assert _read_watch_statuses(tmp_path) == ["stalled"]


# ---------------------------------------------------------------------------
# 4. Advancing descendant watermark suppresses false STALL_SUBTREE
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("progress_kind", ["transcript", "steps"])
def test_stall_subtree_suppressed_when_descendant_advances(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    progress_kind: str,
) -> None:
    shifts = tmp_path / ".ops" / "shifts"
    shifts.mkdir(parents=True)
    brain_root = tmp_path / "brain_root"
    parent_out = tmp_path / "out_parent"

    _write_json(
        shifts / "l2.json",
        {
            "conversation_id": "cid-l2-prog",
            "parent_conversation_id": "cid-l1-prog",
            "slot": "l2_prog",
        },
    )
    l2_sys = _cid_sys_dir(brain_root, "cid-l2-prog")
    l2_tx = _write_jsonl(l2_sys / "logs" / "transcript.jsonl", [{"step": 1, "status": "DONE"}])
    (l2_sys / "steps" / "001").mkdir(parents=True)

    manifest = _write_json(
        tmp_path / "manifest.json",
        {
            "repo_root": str(tmp_path),
            "conversations": [
                {
                    "slot": "l1_prog",
                    "conversation_id": "cid-l1-prog",
                    "output_dir": str(parent_out),
                }
            ],
        },
    )

    ticks = {"n": 0}

    def _sleep(_s: float) -> None:
        ticks["n"] += 1
        if ticks["n"] in (1, 2):
            if progress_kind == "transcript":
                with l2_tx.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"step": ticks["n"] + 1, "status": "DONE"}) + "\n")
            else:
                (l2_sys / "steps" / f"{ticks['n'] + 1:03d}").mkdir(parents=True, exist_ok=True)
        elif ticks["n"] == 3:
            _make_done(parent_out / "DONE.json", slot="l1_prog", cid="cid-l1-prog")

    # t0=0.0, then Polls 1..4: total elapsed reaches 260s (> 180s), yet each gap is <= 100s because watermark advances.
    clock = iter([0.0, 10.0, 100.0, 200.0, 260.0])

    rc = sup.cmd_watch(
        _make_watch_args(
            manifest=str(manifest),
            shifts_dir=str(shifts),
            max_wait=1800.0,
            stall_seconds=180.0,
            only_done=True,
        ),
        get_conv_state_fn=lambda _c: "IDLE",
        has_recent_activity_fn=lambda _c, **_kw: False,
        sleep_fn=_sleep,
        monotonic_fn=lambda: next(clock),
        brain_roots=[brain_root],
    )
    out = capsys.readouterr().out

    assert rc == 0
    assert "[STALL_SUBTREE]" not in out
    assert "[WAKE_STALL_SUBTREE]" not in out
    assert _parse_tagged_json_lines(out, "SUPERVISOR_EVENT") == []


# ---------------------------------------------------------------------------
# 5. Child IDLE with active background task (4 subcases)
# ---------------------------------------------------------------------------


def test_active_bgtask_5a_stale_log_plus_unresolved_transcript_waits_for_done(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    brain_root = tmp_path / "brain_root"
    cid = "cid-bg-5a"
    slot = "l2_bg_5a"
    now = time.time()
    sys_dir = _cid_sys_dir(brain_root, cid)
    tasks_dir = sys_dir / "tasks"
    tasks_dir.mkdir(parents=True)
    task_log = tasks_dir / "task-50.log"
    task_log.write_text("still running long pytest\n", encoding="utf-8")
    # Deliberately stale (> grace_seconds=60.0) so Signal A alone would NOT fire.
    os.utime(task_log, (now - 200.0, now - 200.0))

    _write_jsonl(
        sys_dir / "logs" / "transcript.jsonl",
        [
            {
                "type": "TOOL_RESPONSE",
                "status": "DONE",
                "created_at": _utc_iso(now - 200.0),
                "content": f"Tool is running as a background task with task id: {cid}/task-50",
            }
        ],
    )

    active, info = sup.detect_active_background_tasks(
        cid,
        brain_roots=[brain_root],
        active_window_s=60.0,
        max_task_age_s=3600.0,
        now_s=now,
    )
    assert active is True
    assert info["reason"] == "active_background_task"
    assert "transcript_unresolved_task" in info["signals"]
    assert f"{cid}/task-50" in info["unresolved_task_ids"]

    out_dir = tmp_path / "out_5a"
    manifest = _write_json(
        tmp_path / "manifest.json",
        {
            "repo_root": str(tmp_path),
            "conversations": [{"slot": slot, "conversation_id": cid, "output_dir": str(out_dir)}],
        },
    )
    polls = {"n": 0}

    def _sleep(_s: float) -> None:
        polls["n"] += 1
        if polls["n"] == 4:
            _make_done(out_dir / "DONE.json", slot=slot, cid=cid)

    clock = iter([0.0, 0.0, 25.0, 45.0, 65.0, 85.0, 105.0])
    rc = sup.cmd_watch(
        _make_watch_args(
            manifest=str(manifest),
            shifts_dir=str(tmp_path / "shifts"),
            swarm_idle_grace=60.0,
            max_wait=1800.0,
            only_done=False,
        ),
        get_conv_state_fn=lambda _c: "IDLE",
        sleep_fn=_sleep,
        monotonic_fn=lambda: next(clock),
        brain_roots=[brain_root],
    )
    out = capsys.readouterr().out

    assert rc == 0
    assert "bg_task_active" in out
    assert "IDLE_NO_DONE" not in out


def test_active_bgtask_5b_runs_even_with_has_recent_activity_fn_false(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    brain_root = tmp_path / "brain_root"
    cid = "cid-bg-5b"
    slot = "l2_bg_5b"
    now = time.time()
    sys_dir = _cid_sys_dir(brain_root, cid)
    tasks_dir = sys_dir / "tasks"
    tasks_dir.mkdir(parents=True)
    task_log = tasks_dir / "task-50.log"
    task_log.write_text("compiling\n", encoding="utf-8")
    os.utime(task_log, (now - 200.0, now - 200.0))

    _write_jsonl(
        sys_dir / "logs" / "transcript.jsonl",
        [
            {
                "type": "TOOL_RESPONSE",
                "status": "DONE",
                "created_at": _utc_iso(now - 200.0),
                "content": f"Tool is running as a background task with task id: {cid}/task-50",
            }
        ],
    )

    always_false = lambda _c, **_kw: False  # noqa: E731

    liveness = sup.check_child_liveness(
        cid,
        grace_seconds=60.0,
        has_recent_activity_fn=always_false,
        active_children_fn=lambda _c, _d: [],
        brain_roots=[brain_root],
    )
    assert liveness["busy"] is True
    assert liveness["swarm_busy"] is True
    assert liveness["background_task_busy"] is True
    assert liveness["reason"] == "active_background_task"
    assert isinstance(liveness.get("active_background_task"), dict)
    assert liveness["active_background_task"]["reason"] == "active_background_task"

    out_dir = tmp_path / "out_5b"
    manifest = _write_json(
        tmp_path / "manifest.json",
        {
            "repo_root": str(tmp_path),
            "conversations": [{"slot": slot, "conversation_id": cid, "output_dir": str(out_dir)}],
        },
    )
    polls = {"n": 0}

    def _sleep(_s: float) -> None:
        polls["n"] += 1
        if polls["n"] == 4:
            _make_done(out_dir / "DONE.json", slot=slot, cid=cid)

    clock = iter([0.0, 0.0, 25.0, 45.0, 65.0, 85.0, 105.0])
    rc = sup.cmd_watch(
        _make_watch_args(
            manifest=str(manifest),
            shifts_dir=str(tmp_path / "shifts"),
            swarm_idle_grace=60.0,
            max_wait=1800.0,
            only_done=False,
        ),
        get_conv_state_fn=lambda _c: "IDLE",
        has_recent_activity_fn=always_false,
        sleep_fn=_sleep,
        monotonic_fn=lambda: next(clock),
        brain_roots=[brain_root],
    )
    out = capsys.readouterr().out

    assert rc == 0
    assert "bg_task_active" in out
    assert "IDLE_NO_DONE" not in out


def test_active_bgtask_5c_running_tail_step_vs_superseded_append_only(
    tmp_path: pathlib.Path,
) -> None:
    brain_root = tmp_path / "brain_root"
    now = time.time()

    # Case 1: Active tail RUNNING step -> True
    cid_run = "cid-run-tail"
    _write_jsonl(
        _cid_sys_dir(brain_root, cid_run) / "logs" / "transcript.jsonl",
        [
            {"type": "PLANNER", "status": "DONE", "created_at": _utc_iso(now - 30.0)},
            {"type": "RUN_COMMAND", "status": "RUNNING", "created_at": _utc_iso(now - 10.0)},
        ],
    )
    active_run, info_run = sup.detect_active_background_tasks(
        cid_run,
        brain_roots=[brain_root],
        active_window_s=60.0,
        now_s=now,
    )
    assert active_run is True
    assert info_run["reason"] == "active_background_task"
    assert "transcript_running_step" in info_run["signals"]
    assert isinstance(info_run["running_step"], dict)

    # Case 2: Old RUNNING step superseded by later DONE step -> False
    cid_done = "cid-run-superseded"
    _write_jsonl(
        _cid_sys_dir(brain_root, cid_done) / "logs" / "transcript.jsonl",
        [
            {"type": "RUN_COMMAND", "status": "RUNNING", "created_at": _utc_iso(now - 60.0)},
            {"type": "PLANNER", "status": "DONE", "created_at": _utc_iso(now - 10.0)},
        ],
    )
    assert sup.detect_active_background_tasks(
        cid_done,
        brain_roots=[brain_root],
        active_window_s=60.0,
        now_s=now,
    ) == (False, {})

    # Case 3: Old RUNNING step + DONE step + trailing SYSTEM_SDK/SYSTEM_MESSAGE hook -> False
    cid_hook = "cid-run-hook"
    _write_jsonl(
        _cid_sys_dir(brain_root, cid_hook) / "logs" / "transcript.jsonl",
        [
            {"type": "RUN_COMMAND", "status": "RUNNING", "created_at": _utc_iso(now - 60.0)},
            {"type": "PLANNER", "status": "DONE", "created_at": _utc_iso(now - 15.0)},
            {
                "source": "SYSTEM_SDK",
                "type": "SYSTEM_MESSAGE",
                "status": "RUNNING",
                "created_at": _utc_iso(now - 5.0),
                "content": "PreInvocation hook",
            },
        ],
    )
    assert sup.detect_active_background_tasks(
        cid_hook,
        brain_roots=[brain_root],
        active_window_s=60.0,
        now_s=now,
    ) == (False, {})


def test_active_bgtask_5d_descendant_bgtask_suppresses_parent_stall_subtree(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    shifts = tmp_path / ".ops" / "shifts"
    shifts.mkdir(parents=True)
    brain_root = tmp_path / "brain_root"
    now = time.time()

    _write_json(
        shifts / "l2.json",
        {
            "conversation_id": "cid-l2-bg",
            "parent_conversation_id": "cid-l1-bg",
            "slot": "l2_bg",
        },
    )
    _write_json(
        shifts / "l3.json",
        {
            "conversation_id": "cid-l3-bg",
            "parent_conversation_id": "cid-l2-bg",
            "slot": "l3_bg",
        },
    )

    # Descendant L3 has static transcript containing an unresolved background task.
    l3_sys = _cid_sys_dir(brain_root, "cid-l3-bg")
    l3_tasks = l3_sys / "tasks"
    l3_tasks.mkdir(parents=True)
    l3_log = l3_tasks / "task-77.log"
    l3_log.write_text("running suite\n", encoding="utf-8")
    os.utime(l3_log, (now - 250.0, now - 250.0))
    _write_jsonl(
        l3_sys / "logs" / "transcript.jsonl",
        [
            {
                "type": "TOOL_RESPONSE",
                "status": "DONE",
                "created_at": _utc_iso(now - 250.0),
                "content": "Tool is running as a background task with task id: cid-l3-bg/task-77",
            }
        ],
    )

    parent_out = tmp_path / "out_parent_5d"
    manifest = _write_json(
        tmp_path / "manifest.json",
        {
            "repo_root": str(tmp_path),
            "conversations": [
                {
                    "slot": "l1_bg",
                    "conversation_id": "cid-l1-bg",
                    "output_dir": str(parent_out),
                }
            ],
        },
    )

    polls = {"n": 0}

    def _sleep(_s: float) -> None:
        polls["n"] += 1
        if polls["n"] == 4:
            _make_done(parent_out / "DONE.json", slot="l1_bg", cid="cid-l1-bg")

    clock = iter([0.0, 0.0, 60.0, 120.0, 220.0, 260.0])

    rc = sup.cmd_watch(
        _make_watch_args(
            manifest=str(manifest),
            shifts_dir=str(shifts),
            max_wait=1800.0,
            stall_seconds=180.0,
            swarm_idle_grace=60.0,
            only_done=True,
        ),
        get_conv_state_fn=lambda _c: "IDLE",
        has_recent_activity_fn=lambda _c, **_kw: False,
        sleep_fn=_sleep,
        monotonic_fn=lambda: next(clock),
        brain_roots=[brain_root],
    )
    out = capsys.readouterr().out

    assert rc == 0
    assert "[STALL_SUBTREE]" not in out
    assert "[WAKE_STALL_SUBTREE]" not in out


# ---------------------------------------------------------------------------
# 6. Child IDLE after background task finishes -> exits IDLE_NO_DONE (rc == 3)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("log_age_s", [200.0, 0.0], ids=["stale_log", "fresh_flushed_log"])
def test_finished_bgtask_exits_idle_no_done(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    log_age_s: float,
) -> None:
    brain_root = tmp_path / "brain_root"
    cid = f"cid-fin-{int(log_age_s)}"
    slot = "l2_fin"
    now = time.time()
    sys_dir = _cid_sys_dir(brain_root, cid)
    tasks_dir = sys_dir / "tasks"
    tasks_dir.mkdir(parents=True)
    task_log = tasks_dir / "task-50.log"
    task_log.write_text("pytest passed\n", encoding="utf-8")
    os.utime(task_log, (now - log_age_s, now - log_age_s))

    _write_jsonl(
        sys_dir / "logs" / "transcript.jsonl",
        [
            {
                "type": "TOOL_RESPONSE",
                "status": "DONE",
                "created_at": _utc_iso(now - 200.0),
                "content": f"Tool is running as a background task with task id: {cid}/task-50",
            },
            {
                "type": "SYSTEM_MESSAGE",
                "source": "SYSTEM_SDK",
                "created_at": _utc_iso(now - 5.0),
                "content": f'Task id "{cid}/task-50" finished with exit code 0',
            },
        ],
    )

    assert sup.detect_active_background_tasks(
        cid,
        brain_roots=[brain_root],
        active_window_s=60.0,
        now_s=now,
    ) == (False, {})

    liveness = sup.check_child_liveness(
        cid,
        grace_seconds=60.0,
        active_children_fn=lambda _c, _d: [],
        brain_roots=[brain_root],
    )
    assert liveness["background_task_busy"] is False
    assert liveness["busy"] is False

    manifest = _write_json(
        tmp_path / "manifest.json",
        {
            "repo_root": str(tmp_path),
            "conversations": [
                {
                    "slot": slot,
                    "conversation_id": cid,
                    "output_dir": str(tmp_path / "out_fin"),
                }
            ],
        },
    )
    clock = iter([0.0, 25.0, 30.0, 35.0, 40.0])

    rc = sup.cmd_watch(
        _make_watch_args(
            manifest=str(manifest),
            shifts_dir=str(tmp_path / "shifts"),
            swarm_idle_grace=60.0,
            max_wait=1800.0,
            only_done=False,
        ),
        get_conv_state_fn=lambda _c: "IDLE",
        sleep_fn=lambda _s: None,
        monotonic_fn=lambda: next(clock),
        brain_roots=[brain_root],
    )
    out = capsys.readouterr().out

    assert rc == 3
    assert "IDLE_NO_DONE" in out
    assert "bg_task_active" not in out


def test_manage_task_kill_marks_started_task_finished(tmp_path: pathlib.Path) -> None:
    brain_root = tmp_path / "brain_root"
    cid = "cid-killed-task"
    now = time.time()
    sys_dir = _cid_sys_dir(brain_root, cid)
    tasks_dir = sys_dir / "tasks"
    tasks_dir.mkdir(parents=True)
    task_log = tasks_dir / "task-50.log"
    task_log.write_text("terminated\n", encoding="utf-8")
    os.utime(task_log, (now, now))

    _write_jsonl(
        sys_dir / "logs" / "transcript.jsonl",
        [
            {
                "type": "TOOL_RESPONSE",
                "status": "DONE",
                "created_at": _utc_iso(now - 60.0),
                "content": f"Tool is running as a background task with task id: {cid}/task-50",
            },
            {
                "tool_calls": [
                    {
                        "name": "manage_task",
                        "args": {"Action": "kill", "TaskId": f"{cid}/task-50"},
                    }
                ]
            },
        ],
    )

    assert sup.detect_active_background_tasks(
        cid,
        brain_roots=[brain_root],
        active_window_s=60.0,
        now_s=now,
    ) == (False, {})


def test_manage_task_kill_quoted_args_marks_started_task_finished(tmp_path: pathlib.Path) -> None:
    brain_root = tmp_path / "brain_root"
    cid = "cid-killed-quoted-task"
    now = time.time()
    sys_dir = _cid_sys_dir(brain_root, cid)
    tasks_dir = sys_dir / "tasks"
    tasks_dir.mkdir(parents=True)
    task_log = tasks_dir / "task-50.log"
    task_log.write_text("terminated\n", encoding="utf-8")
    os.utime(task_log, (now, now))

    _write_jsonl(
        sys_dir / "logs" / "transcript.jsonl",
        [
            {
                "type": "TOOL_RESPONSE",
                "status": "DONE",
                "created_at": _utc_iso(now - 60.0),
                "content": f"Tool is running as a background task with task id: {cid}/task-50",
            },
            {
                "tool_calls": [
                    {
                        "name": "manage_task",
                        "args": {"Action": '"kill"', "TaskId": f'"{cid}/task-50"'},
                    }
                ]
            },
        ],
    )

    assert sup.detect_active_background_tasks(
        cid,
        brain_roots=[brain_root],
        active_window_s=60.0,
        now_s=now,
    ) == (False, {})

    assert sup._clean_task_id(f'"{cid}/task-50"') == f"{cid}/task-50"
    assert sup._clean_task_id(f"'{cid}/task-50.'") == f"{cid}/task-50"
    assert sup._clean_task_id(f'"{cid}/task-50",;') == f"{cid}/task-50"


# ---------------------------------------------------------------------------
# 7. Both brain root layouts in detect_active_background_tasks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("layout", ["nested", "direct"])
def test_detect_active_background_tasks_both_brain_root_layouts(
    tmp_path: pathlib.Path,
    layout: str,
) -> None:
    brain_root = tmp_path / f"root_{layout}"
    now = time.time()

    # Signal A: fresh tasks/*.log without transcript
    cid_a = f"cid-layout-a-{layout}"
    tasks_dir_a = _cid_sys_dir(brain_root, cid_a, layout=layout) / "tasks"
    tasks_dir_a.mkdir(parents=True)
    log_a = tasks_dir_a / "task-11.log"
    log_a.write_text("running\n", encoding="utf-8")
    os.utime(log_a, (now - 5.0, now - 5.0))

    active_a, info_a = sup.detect_active_background_tasks(
        cid_a,
        brain_roots=[brain_root],
        active_window_s=60.0,
        now_s=now,
    )
    assert active_a is True
    assert info_a["reason"] == "active_background_task"
    assert "tasks_dir_mtime" in info_a["signals"]
    assert "task-11.log" in info_a["active_task_files"]
    assert info_a["latest_mtime_age_s"] is not None

    # Signal B: unresolved task in transcript.jsonl (stale task log)
    cid_b = f"cid-layout-b-{layout}"
    sys_b = _cid_sys_dir(brain_root, cid_b, layout=layout)
    tasks_b = sys_b / "tasks"
    tasks_b.mkdir(parents=True)
    log_b = tasks_b / "task-22.log"
    log_b.write_text("waiting\n", encoding="utf-8")
    os.utime(log_b, (now - 240.0, now - 240.0))
    _write_jsonl(
        sys_b / "logs" / "transcript.jsonl",
        [
            {
                "type": "TOOL_RESPONSE",
                "status": "DONE",
                "created_at": _utc_iso(now - 240.0),
                "content": f"Tool is running as a background task with task id: {cid_b}/task-22",
            }
        ],
    )

    active_b, info_b = sup.detect_active_background_tasks(
        cid_b,
        brain_roots=[brain_root],
        active_window_s=60.0,
        now_s=now,
    )
    assert active_b is True
    assert info_b["reason"] == "active_background_task"
    assert "transcript_unresolved_task" in info_b["signals"]
    assert f"{cid_b}/task-22" in info_b["unresolved_task_ids"]

    # Signal C: active RUNNING tail step
    cid_c = f"cid-layout-c-{layout}"
    sys_c = _cid_sys_dir(brain_root, cid_c, layout=layout)
    _write_jsonl(
        sys_c / "logs" / "transcript.jsonl",
        [
            {"type": "RUN_COMMAND", "status": "RUNNING", "created_at": _utc_iso(now - 10.0)},
        ],
    )
    active_c, info_c = sup.detect_active_background_tasks(
        cid_c,
        brain_roots=[brain_root],
        active_window_s=60.0,
        now_s=now,
    )
    assert active_c is True
    assert "transcript_running_step" in info_c["signals"]

    # Empty cid short-circuits cleanly
    assert sup.detect_active_background_tasks("", brain_roots=[brain_root], now_s=now) == (False, {})


# ---------------------------------------------------------------------------
# 8. Verifier regression tests (Fixes #1–#6)
# ---------------------------------------------------------------------------


def test_stale_swarm_and_subagents_with_finished_bgtask_exits_idle_no_done(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    brain_root = tmp_path / "brain_root"
    cid = "cid-fix1-stale-dirs"
    slot = "l2_fix1"
    now = time.time()
    stale_ts = now - 3600.0
    sys_dir = _cid_sys_dir(brain_root, cid)

    for sub_name, fname in (("swarm", "worker.log"), ("subagents", "sub.log")):
        sub_dir = sys_dir / sub_name
        sub_dir.mkdir(parents=True)
        child_file = sub_dir / fname
        child_file.write_text("old activity\n", encoding="utf-8")
        os.utime(child_file, (stale_ts, stale_ts))
        os.utime(sub_dir, (stale_ts, stale_ts))

    tasks_dir = sys_dir / "tasks"
    tasks_dir.mkdir(parents=True)
    task_log = tasks_dir / "task-50.log"
    task_log.write_text("completed output\n", encoding="utf-8")
    os.utime(task_log, (now, now))

    tx_path = _write_jsonl(
        sys_dir / "logs" / "transcript.jsonl",
        [
            {
                "type": "TOOL_RESPONSE",
                "status": "DONE",
                "created_at": _utc_iso(now - 120.0),
                "content": f"Tool is running as a background task with task id: {cid}/task-50",
            },
            {
                "type": "SYSTEM_MESSAGE",
                "source": "SYSTEM_SDK",
                "created_at": _utc_iso(now),
                "content": f'Task id "{cid}/task-50" finished with exit code 0',
            },
        ],
    )
    os.utime(tx_path, (now, now))

    assert (
        sup._has_recent_brain_or_swarm_activity(
            cid,
            grace_seconds=60.0,
            brain_roots=[brain_root],
        )
        is False
    )
    assert (
        sup.check_child_liveness(
            cid,
            grace_seconds=60.0,
            active_children_fn=lambda _c, _d: [],
            brain_roots=[brain_root],
        )["busy"]
        is False
    )

    manifest = _write_json(
        tmp_path / "manifest.json",
        {
            "repo_root": str(tmp_path),
            "conversations": [
                {
                    "slot": slot,
                    "conversation_id": cid,
                    "output_dir": str(tmp_path / "out_fix1"),
                }
            ],
        },
    )
    clock = iter([0.0, 25.0, 30.0, 35.0, 40.0])

    rc = sup.cmd_watch(
        _make_watch_args(
            manifest=str(manifest),
            shifts_dir=str(tmp_path / "shifts"),
            swarm_idle_grace=60.0,
            max_wait=1800.0,
            only_done=False,
        ),
        get_conv_state_fn=lambda _c: "IDLE",
        has_recent_activity_fn=None,
        sleep_fn=lambda _s: None,
        monotonic_fn=lambda: next(clock),
        brain_roots=[brain_root],
    )
    out = capsys.readouterr().out

    assert rc == 3
    assert "IDLE_NO_DONE" in out


def test_utf8_bom_transcript_and_read_tail_text(tmp_path: pathlib.Path) -> None:
    brain_root = tmp_path / "brain_root"
    now = time.time()

    # Case A: BOM-prefixed single-line RUNNING step
    cid_a = "cid-fix2-bom-run"
    tx_a = _cid_sys_dir(brain_root, cid_a) / "logs" / "transcript.jsonl"
    tx_a.parent.mkdir(parents=True, exist_ok=True)
    tx_a.write_bytes(
        (
            "\ufeff"
            + json.dumps({"type": "RUN_COMMAND", "status": "RUNNING", "created_at": _utc_iso(now - 5.0)})
            + "\n"
        ).encode("utf-8")
    )

    assert not sup._read_tail_text(tx_a, start_offset=0).startswith("\ufeff")

    active_a, info_a = sup.detect_active_background_tasks(
        cid_a,
        brain_roots=[brain_root],
        active_window_s=60.0,
        now_s=now,
    )
    assert active_a is True
    assert "transcript_running_step" in info_a["signals"]

    # Case B: BOM-prefixed line-1 manage_task kill suppresses fresh task-50.log
    cid_b = "cid-fix2-bom-kill"
    sys_b = _cid_sys_dir(brain_root, cid_b)
    tasks_b = sys_b / "tasks"
    tasks_b.mkdir(parents=True)
    task_log = tasks_b / "task-50.log"
    task_log.write_text("killed\n", encoding="utf-8")
    os.utime(task_log, (now, now))

    tx_b = sys_b / "logs" / "transcript.jsonl"
    tx_b.parent.mkdir(parents=True, exist_ok=True)
    tx_b.write_bytes(
        (
            "\ufeff"
            + json.dumps(
                {
                    "tool_calls": [
                        {
                            "name": "manage_task",
                            "args": {"Action": "kill", "TaskId": f"{cid_b}/task-50"},
                        }
                    ]
                }
            )
            + "\n"
        ).encode("utf-8")
    )

    assert (
        sup.detect_active_background_tasks(
            cid_b,
            brain_roots=[brain_root],
            active_window_s=60.0,
            now_s=now,
        )
        == (False, {})
    )


def test_quoted_start_id_and_malformed_jsonl_escaped_quote_finish(tmp_path: pathlib.Path) -> None:
    brain_root = tmp_path / "brain_root"
    now = time.time()

    # Quoted start ID (no task log)
    cid_start = "cid-q-start"
    _write_jsonl(
        _cid_sys_dir(brain_root, cid_start) / "logs" / "transcript.jsonl",
        [
            {
                "type": "TOOL_RESPONSE",
                "status": "DONE",
                "created_at": _utc_iso(now - 30.0),
                "content": 'Tool is running as a background task with task id: "cid-q-start/task-2"',
            }
        ],
    )
    active_s, info_s = sup.detect_active_background_tasks(
        cid_start,
        brain_roots=[brain_root],
        active_window_s=60.0,
        now_s=now,
    )
    assert active_s is True
    assert "cid-q-start/task-2" in info_s["unresolved_task_ids"]

    # Malformed JSONL escaped-quote finish suppresses fresh task-9.log
    cid_fin = "cid-q-fin"
    sys_fin = _cid_sys_dir(brain_root, cid_fin)
    tasks_fin = sys_fin / "tasks"
    tasks_fin.mkdir(parents=True)
    log_fin = tasks_fin / "task-9.log"
    log_fin.write_text("done\n", encoding="utf-8")
    os.utime(log_fin, (now, now))

    tx_fin = sys_fin / "logs" / "transcript.jsonl"
    tx_fin.parent.mkdir(parents=True, exist_ok=True)
    tx_fin.write_text(
        json.dumps(
            {
                "type": "TOOL_RESPONSE",
                "status": "DONE",
                "created_at": _utc_iso(now - 30.0),
                "content": f"Tool is running as a background task with task id: {cid_fin}/task-9",
            }
        )
        + "\n"
        + f'{{"content": "Task id \\"{cid_fin}/task-9\\" finished with exit code 0\n',
        encoding="utf-8",
    )
    assert (
        sup.detect_active_background_tasks(
            cid_fin,
            brain_roots=[brain_root],
            active_window_s=60.0,
            now_s=now,
        )
        == (False, {})
    )


def test_cross_worker_short_tid_isolation_and_restart(tmp_path: pathlib.Path) -> None:
    brain_root = tmp_path / "brain_root"
    now = time.time()

    # Case A: cross-worker short_tid isolation
    cid_iso = "cid-fix4-iso"
    _write_jsonl(
        _cid_sys_dir(brain_root, cid_iso) / "logs" / "transcript.jsonl",
        [
            {
                "type": "TOOL_RESPONSE",
                "status": "DONE",
                "created_at": _utc_iso(now - 90.0),
                "content": "Tool is running as a background task with task id: worker-a/task-1",
            },
            {
                "type": "TOOL_RESPONSE",
                "status": "DONE",
                "created_at": _utc_iso(now - 60.0),
                "content": "Tool is running as a background task with task id: worker-b/task-1",
            },
            {
                "type": "SYSTEM_MESSAGE",
                "source": "SYSTEM_SDK",
                "created_at": _utc_iso(now - 30.0),
                "content": 'Task id "worker-a/task-1" finished with exit code 0',
            },
        ],
    )
    active_iso, info_iso = sup.detect_active_background_tasks(
        cid_iso,
        brain_roots=[brain_root],
        active_window_s=60.0,
        now_s=now,
    )
    assert active_iso is True
    assert "worker-b/task-1" in info_iso["unresolved_task_ids"]
    assert "worker-a/task-1" not in info_iso["unresolved_task_ids"]

    # Case B: start -> finish -> restart
    cid_restart = "cid-r"
    sys_r = _cid_sys_dir(brain_root, cid_restart)
    tasks_r = sys_r / "tasks"
    tasks_r.mkdir(parents=True)
    log_r = tasks_r / "task-3.log"
    log_r.write_text("restarted run\n", encoding="utf-8")
    os.utime(log_r, (now, now))

    _write_jsonl(
        sys_r / "logs" / "transcript.jsonl",
        [
            {
                "type": "TOOL_RESPONSE",
                "status": "DONE",
                "created_at": _utc_iso(now - 90.0),
                "content": "Tool is running as a background task with task id: cid-r/task-3",
            },
            {
                "type": "SYSTEM_MESSAGE",
                "source": "SYSTEM_SDK",
                "created_at": _utc_iso(now - 60.0),
                "content": 'Task id "cid-r/task-3" finished with exit code 0',
            },
            {
                "type": "TOOL_RESPONSE",
                "status": "DONE",
                "created_at": _utc_iso(now - 10.0),
                "content": "Tool is running as a background task with task id: cid-r/task-3",
            },
        ],
    )
    active_r, info_r = sup.detect_active_background_tasks(
        cid_restart,
        brain_roots=[brain_root],
        active_window_s=60.0,
        now_s=now,
    )
    assert active_r is True
    assert "cid-r/task-3" in info_r["unresolved_task_ids"]


def test_system_message_without_source_vs_in_progress_tail_step(tmp_path: pathlib.Path) -> None:
    brain_root = tmp_path / "brain_root"
    now = time.time()

    # Case A: SYSTEM_MESSAGE without `source` is ignored even with status=RUNNING
    cid_sys = "cid-fix5-sysmsg"
    _write_jsonl(
        _cid_sys_dir(brain_root, cid_sys) / "logs" / "transcript.jsonl",
        [
            {"type": "PLANNER", "status": "DONE", "created_at": _utc_iso(now - 20.0)},
            {"type": "SYSTEM_MESSAGE", "status": "RUNNING", "created_at": _utc_iso(now - 5.0)},
        ],
    )
    assert (
        sup.detect_active_background_tasks(
            cid_sys,
            brain_roots=[brain_root],
            active_window_s=60.0,
            now_s=now,
        )
        == (False, {})
    )

    # Case B: IN_PROGRESS tail step is detected
    cid_ip = "cid-fix5-inprogress"
    _write_jsonl(
        _cid_sys_dir(brain_root, cid_ip) / "logs" / "transcript.jsonl",
        [
            {"type": "RUN_COMMAND", "status": "IN_PROGRESS", "created_at": _utc_iso(now - 5.0)},
        ],
    )
    active_ip, info_ip = sup.detect_active_background_tasks(
        cid_ip,
        brain_roots=[brain_root],
        active_window_s=60.0,
        now_s=now,
    )
    assert active_ip is True
    assert "transcript_running_step" in info_ip["signals"]
    assert info_ip["running_step"]["status"] == "IN_PROGRESS"


def test_timeout_takes_precedence_over_stall_subtree(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    shifts = tmp_path / ".ops" / "shifts"
    shifts.mkdir(parents=True)
    _write_json(
        shifts / "l2.json",
        {
            "conversation_id": "cid-l2-to",
            "parent_conversation_id": "cid-l1-to",
            "slot": "l2_to",
        },
    )
    manifest = _write_json(
        tmp_path / "manifest.json",
        {
            "repo_root": str(tmp_path),
            "conversations": [
                {
                    "slot": "l1_to",
                    "conversation_id": "cid-l1-to",
                    "output_dir": str(tmp_path / "out_to"),
                }
            ],
        },
    )
    # t0=0.0; poll 1 at 50.0 sets last_subtree_progress=50.0; poll 2 at 110.0 hits both idle>=45 and elapsed>=100.
    clock = iter([0.0, 50.0, 110.0, 200.0])

    rc = sup.cmd_watch(
        _make_watch_args(
            manifest=str(manifest),
            shifts_dir=str(shifts),
            max_wait=100.0,
            stall_seconds=45.0,
            only_done=True,
        ),
        get_conv_state_fn=lambda _c: "IDLE",
        has_recent_activity_fn=lambda _c, **_kw: False,
        sleep_fn=lambda _s: None,
        monotonic_fn=lambda: next(clock),
        brain_roots=[tmp_path / "empty_brain"],
    )
    out = capsys.readouterr().out

    assert rc == 2
    assert "[TIMEOUT]" in out
    assert "[STALL_SUBTREE]" not in out


def test_stall_subtree_no_duplicate_stalled_coordinator_recovery(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    shifts = tmp_path / ".ops" / "shifts"
    shifts.mkdir(parents=True)
    _write_json(
        shifts / "l2.json",
        {
            "conversation_id": "cid-l2-nodup",
            "parent_conversation_id": "cid-l1-nodup",
            "slot": "l2_nodup",
        },
    )
    manifest = _write_json(
        tmp_path / "manifest.json",
        {
            "repo_root": str(tmp_path),
            "conversations": [
                {
                    "slot": "l1_nodup",
                    "conversation_id": "cid-l1-nodup",
                    "output_dir": str(tmp_path / "out_nodup"),
                }
            ],
        },
    )
    clock = iter([0.0, 10.0, 60.0, 200.0])

    rc = sup.cmd_watch(
        _make_watch_args(
            manifest=str(manifest),
            shifts_dir=str(shifts),
            max_wait=1800.0,
            stall_seconds=45.0,
            only_done=True,
        ),
        get_conv_state_fn=lambda _c: "IDLE",
        has_recent_activity_fn=lambda _c, **_kw: False,
        sleep_fn=lambda _s: None,
        monotonic_fn=lambda: next(clock),
        brain_roots=[tmp_path / "empty_brain"],
    )
    out = capsys.readouterr().out

    assert rc == 4
    assert len(_parse_tagged_json_lines(out, "STALL_SUBTREE")) == 1
    assert "[STALLED_COORDINATOR_RECOVERY]" not in out


def test_cmd_watch_stall_seconds_none_falls_back_to_default(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    shifts = tmp_path / ".ops" / "shifts"
    shifts.mkdir(parents=True)
    _write_json(
        shifts / "l2.json",
        {
            "conversation_id": "cid-l2-none",
            "parent_conversation_id": "cid-l1-none",
            "slot": "l2_none",
        },
    )
    manifest = _write_json(
        tmp_path / "manifest.json",
        {
            "repo_root": str(tmp_path),
            "conversations": [
                {
                    "slot": "l1_none",
                    "conversation_id": "cid-l1-none",
                    "output_dir": str(tmp_path / "out_none"),
                }
            ],
        },
    )
    clock = iter([0.0, 0.0, 190.0, 500.0])

    rc = sup.cmd_watch(
        _make_watch_args(
            manifest=str(manifest),
            shifts_dir=str(shifts),
            max_wait=1800.0,
            stall_seconds=None,
            only_done=True,
        ),
        get_conv_state_fn=lambda _c: "IDLE",
        has_recent_activity_fn=lambda _c, **_kw: False,
        sleep_fn=lambda _s: None,
        monotonic_fn=lambda: next(clock),
        brain_roots=[tmp_path / "empty_brain"],
    )
    out = capsys.readouterr().out

    assert rc == 4
    stall_lines = _parse_tagged_json_lines(out, "STALL_SUBTREE")
    assert len(stall_lines) == 1
    assert stall_lines[0]["stall_seconds"] == 180.0


def test_evaluate_stall_subtree_clamps_negative_stall_seconds() -> None:
    evt = sup.evaluate_stall_subtree(
        "l1_neg",
        "cid-l1-neg",
        conv_state="IDLE",
        last_subtree_progress_ts=100.0,
        now_ts=100.0,
        stall_seconds=-5.0,
        liveness={
            "children_busy": True,
            "active_descendants": ["cid-l2-neg"],
            "reason": "children_active",
        },
    )
    assert evt is not None
    assert evt["data"]["stall_seconds"] == 0.0


def test_check_child_liveness_accepts_max_task_age_s(tmp_path: pathlib.Path) -> None:
    brain_root = tmp_path / "brain_root"
    cid = "cid-fix6-maxage"
    now = time.time()
    old_ts = now - 5000.0
    sys_dir = _cid_sys_dir(brain_root, cid)
    tasks_dir = sys_dir / "tasks"
    tasks_dir.mkdir(parents=True)
    task_log = tasks_dir / "task-old.log"
    task_log.write_text("still running\n", encoding="utf-8")
    os.utime(task_log, (old_ts, old_ts))

    tx_path = _write_jsonl(
        sys_dir / "logs" / "transcript.jsonl",
        [
            {
                "type": "TOOL_RESPONSE",
                "status": "DONE",
                "created_at": _utc_iso(old_ts),
                "content": f"Tool is running as a background task with task id: {cid}/task-old",
            }
        ],
    )
    os.utime(tx_path, (old_ts, old_ts))

    default_liveness = sup.check_child_liveness(
        cid,
        grace_seconds=60.0,
        active_children_fn=lambda _c, _d: [],
        brain_roots=[brain_root],
    )
    assert default_liveness["busy"] is False

    extended_liveness = sup.check_child_liveness(
        cid,
        grace_seconds=60.0,
        active_children_fn=lambda _c, _d: [],
        brain_roots=[brain_root],
        max_task_age_s=7200.0,
    )
    assert extended_liveness["busy"] is True
    assert extended_liveness["background_task_busy"] is True
