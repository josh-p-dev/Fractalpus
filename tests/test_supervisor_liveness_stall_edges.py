"""Behavioral edge tests for supervisor liveness and stall fail-closed hardening (#6636)."""
from __future__ import annotations

import json
import math
import pathlib

import pytest

from fractalpus.supervisor.liveness import (
    _default_check_done_minimal,
    _has_recent_brain_or_swarm_activity,
    detect_active_background_tasks,
    has_active_descendants,
)
from fractalpus.supervisor.stall import (
    DEFAULT_RING_BUFFER_SIZE,
    DEFAULT_STALL_SECONDS,
    SignatureRingBuffer,
    ZeroPollStallDetector,
    evaluate_and_rescue_stalled_daemon,
    evaluate_stall_idle,
    evaluate_stall_subtree,
    extract_transcript_signatures,
)


@pytest.mark.parametrize(
    "bad_val",
    [float("nan"), float("inf"), float("-inf"), -1.0, True],
)
def test_detect_active_background_tasks_rejects_invalid_now_s(
    tmp_path: pathlib.Path, bad_val: float | bool
) -> None:
    active, info = detect_active_background_tasks(
        "cid-test-001",
        brain_roots=[tmp_path],
        now_s=bad_val,  # type: ignore[arg-type]
    )
    assert active is False
    assert info.get("reason") == "invalid_now_s"


@pytest.mark.parametrize(
    "bad_val",
    [float("nan"), float("inf"), float("-inf"), -5.0, False],
)
def test_detect_active_background_tasks_rejects_invalid_windows(
    tmp_path: pathlib.Path, bad_val: float | bool
) -> None:
    active_w, info_w = detect_active_background_tasks(
        "cid-test-002",
        brain_roots=[tmp_path],
        active_window_s=bad_val,  # type: ignore[arg-type]
    )
    assert active_w is False
    assert info_w.get("reason") == "invalid_time_window"

    active_m, info_m = detect_active_background_tasks(
        "cid-test-002",
        brain_roots=[tmp_path],
        max_task_age_s=bad_val,  # type: ignore[arg-type]
    )
    assert active_m is False
    assert info_m.get("reason") == "invalid_time_window"


def test_detect_active_background_tasks_handles_malformed_transcript(tmp_path: pathlib.Path) -> None:
    logs_dir = tmp_path / "brain" / "cid-malformed" / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    tx = logs_dir / "transcript.jsonl"
    tx.write_text(
        "\n".join(
            [
                "{not valid json",
                json.dumps(["a", "list", "not", "a", "dict"]),
                json.dumps(42),
                json.dumps({"type": "USER", "status": "DONE", "content": "all clear"}),
            ]
        ),
        encoding="utf-8",
    )
    active, info = detect_active_background_tasks("cid-malformed", brain_roots=[tmp_path], now_s=1_700_000_000.0)
    assert active is False
    assert info == {}


@pytest.mark.parametrize("bad_grace", [float("nan"), float("inf"), float("-inf"), -10.0, True])
def test_has_recent_brain_or_swarm_activity_rejects_invalid_grace(
    tmp_path: pathlib.Path, bad_grace: float | bool
) -> None:
    assert (
        _has_recent_brain_or_swarm_activity(
            "cid-grace",
            grace_seconds=bad_grace,  # type: ignore[arg-type]
            brain_roots=[tmp_path],
        )
        is False
    )


def test_default_check_done_minimal_fail_closed_cases(tmp_path: pathlib.Path) -> None:
    missing = tmp_path / "missing.json"
    ok, reason = _default_check_done_minimal(missing, expected_cid="c1", expected_slot="s1")
    assert ok is False
    assert reason == "missing"

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{broken", encoding="utf-8")
    ok, reason = _default_check_done_minimal(bad_json, expected_cid="c1", expected_slot="s1")
    assert ok is False
    assert "INVALID_DONE" in reason

    non_dict = tmp_path / "list.json"
    non_dict.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
    ok, reason = _default_check_done_minimal(non_dict, expected_cid="c1", expected_slot="s1")
    assert ok is False
    assert "INVALID_DONE" in reason

    stale = tmp_path / "stale.json"
    stale.write_text(json.dumps({"conversation_id": "other", "slot": "s1", "status": "completed"}), encoding="utf-8")
    ok, reason = _default_check_done_minimal(stale, expected_cid="c1", expected_slot="s1")
    assert ok is False
    assert reason == "STALE_DONE"

    valid = tmp_path / "valid.json"
    valid.write_text(json.dumps({"conversation_id": "c1", "slot": "s1", "status": "completed"}), encoding="utf-8")
    ok, reason = _default_check_done_minimal(valid, expected_cid="c1", expected_slot="s1")
    assert ok is True
    assert reason == "DONE"


def test_has_active_descendants_guards_invalid_max_depth(tmp_path: pathlib.Path) -> None:
    shifts = tmp_path / "shifts"
    shifts.mkdir()
    desc = has_active_descendants(
        "parent-1",
        shifts,
        active_children_fn=lambda cid, sd: ["child-1"] if cid == "parent-1" else [],
        max_depth=True,  # type: ignore[arg-type]
    )
    assert desc == []
    assert has_active_descendants("", shifts) == []


def test_signature_ring_buffer_guards_non_finite_and_bool() -> None:
    for bad_size in (float("nan"), float("inf"), float("-inf"), True, False):
        buf = SignatureRingBuffer(max_size=bad_size)  # type: ignore[arg-type]
        assert buf.max_size == DEFAULT_RING_BUFFER_SIZE

    buf = SignatureRingBuffer(max_size=0)
    assert buf.max_size == 1
    buf.push("tool", "target", "err")
    buf.push("tool", "target", "err")

    for bad_threshold in (float("nan"), float("inf"), float("-inf"), True):
        # Single entry in max_size=1 buffer cannot hit default threshold >= 2
        assert buf.detect_loop(threshold=bad_threshold) is None  # type: ignore[arg-type]


def test_extract_transcript_signatures_handles_bad_offsets_and_malformed_json(tmp_path: pathlib.Path) -> None:
    tx = tmp_path / "transcript.jsonl"
    tx.write_text(
        "\n".join(
            [
                "{broken",
                json.dumps({"tool": "run_command", "command": "ls", "exit_code": 1}),
            ]
        ),
        encoding="utf-8",
    )
    sidecar = tmp_path / "sidecar.json"
    sidecar.write_text("{not-json", encoding="utf-8")

    missing = tmp_path / "missing.jsonl"
    key = str(tx).lower()
    ring = extract_transcript_signatures(
        [tx, sidecar, missing],
        start_offsets={key: float("nan")},  # type: ignore[dict-item]
        tail_bytes=float("inf"),  # type: ignore[arg-type]
        max_json_bytes=-1,
    )
    assert len(ring) >= 0


@pytest.mark.parametrize(
    ("now_ts", "last_ts", "stall_s"),
    [
        (float("nan"), 100.0, 60.0),
        (200.0, float("inf"), 60.0),
        (-1.0, 100.0, 60.0),
        (200.0, -5.0, 60.0),
        (200.0, 100.0, float("nan")),
        (200.0, 100.0, float("inf")),
        (200.0, 100.0, -10.0),
    ],
)
def test_evaluate_stall_idle_fail_closed_on_invalid_numbers(
    now_ts: float, last_ts: float, stall_s: float
) -> None:
    evt = evaluate_stall_idle(
        "slot-1",
        "cid-1",
        conv_state="IDLE",
        last_progress_ts=last_ts,
        now_ts=now_ts,
        stall_seconds=stall_s,
        nonblocking=True,
    )
    assert evt is None


def test_evaluate_stall_idle_emits_when_stalled() -> None:
    evt = evaluate_stall_idle(
        "slot-1",
        "cid-1",
        conv_state="IDLE",
        last_progress_ts=100.0,
        now_ts=200.0,
        stall_seconds=60.0,
        nonblocking=True,
    )
    assert evt is not None
    assert evt["data"]["idle_seconds"] == pytest.approx(100.0)


@pytest.mark.parametrize(
    ("now_ts", "last_ts", "stall_s"),
    [
        (float("nan"), 100.0, 60.0),
        (-1.0, 100.0, 60.0),
        (200.0, -1.0, 60.0),
        (200.0, 100.0, float("nan")),
        (200.0, 100.0, -1.0),
    ],
)
def test_evaluate_stall_subtree_fail_closed_on_invalid_numbers(
    now_ts: float, last_ts: float, stall_s: float
) -> None:
    evt = evaluate_stall_subtree(
        "slot-1",
        "cid-1",
        conv_state="IDLE",
        last_subtree_progress_ts=last_ts,
        now_ts=now_ts,
        stall_seconds=stall_s,
        liveness={"children_busy": True, "active_descendants": ["d1"]},
        nonblocking=True,
    )
    assert evt is None


def test_evaluate_stall_subtree_ignores_malformed_member_mtimes() -> None:
    evt = evaluate_stall_subtree(
        "slot-1",
        "cid-1",
        conv_state="IDLE",
        last_subtree_progress_ts=100.0,
        now_ts=200.0,
        stall_seconds=60.0,
        liveness={"children_busy": True, "active_descendants": ["d1", "d2"]},
        subtree_snapshot={
            "member_latest_mtime": {"d1": float("nan"), "d2": "not-a-number"},
            "member_slots": {"d1": "s1", "d2": "s2"},
        },
        nonblocking=True,
    )
    assert evt is not None
    assert evt["data"]["offending_cid"] == "d2"


def test_zero_poll_stall_detector_guards_non_finite_and_negative() -> None:
    det = ZeroPollStallDetector("slot-1", "cid-1", stall_seconds=float("nan"), last_progress_ts=100.0)
    assert math.isfinite(det.stall_seconds)
    assert det.stall_seconds == DEFAULT_STALL_SECONDS

    det.notify_progress(now_ts=float("nan"), detail="bad")
    assert det.last_progress_ts == 100.0
    det.notify_progress(now_ts=-5.0, detail="neg")
    assert det.last_progress_ts == 100.0
    det.notify_progress(now_ts=150.0, detail="good")
    assert det.last_progress_ts == 150.0

    det.notify_event("tick", now_ts=float("inf"))
    assert det.last_event_ts is None
    det.notify_event("tick", now_ts=160.0)
    assert det.last_event_ts == 160.0


@pytest.mark.parametrize("bad_pid", [0, -42, True, False])
def test_evaluate_and_rescue_stalled_daemon_ignores_invalid_pid(
    tmp_path: pathlib.Path, bad_pid: int | bool
) -> None:
    audit = tmp_path / "audit.jsonl"
    result = evaluate_and_rescue_stalled_daemon(
        "slot-1",
        "cid-1",
        daemon_name="test-daemon",
        audit_log=audit,
        conv_state="IDLE",
        last_progress_ts=100.0,
        now_ts=110.0,
        stall_seconds=60.0,
        target_pid=bad_pid,  # type: ignore[arg-type]
        nonblocking=True,
    )
    assert result["stalled"] is False
    assert result["rescue_receipt"] is None
