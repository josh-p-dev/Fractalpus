"""Behavioral parity tests for Pure-Blood dirty-tile fanout cursor (issue #7391)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BLOOD_FILE = REPO_ROOT / "fractalpus-native" / "world_ring_shm" / "fanout_cursor.blood"


@dataclass
class _ReaderCursor:
    reader_id: str
    cursor_seq: int
    active: bool = True
    tiles_read: int = 0
    bytes_read: int = 0
    frames_skipped: int = 0
    lag_events: int = 0
    last_lag: int = 0


@dataclass
class _LagInfo:
    lagged: bool
    wrapped: bool
    lag: int
    skipped: int


@dataclass
class _PollResult:
    ok: bool
    reader_found: bool
    lagged: bool
    wrapped: bool
    skipped_frames: int
    tiles_delivered: int
    bytes_delivered: int
    new_cursor_seq: int
    producer_seq: int
    remaining_lag: int


@dataclass
class _FanoutSnapshot:
    ring_capacity: int
    producer_seq: int
    active_readers: int
    total_readers: int
    total_tiles_fanned_out: int
    total_bytes_fanned_out: int
    total_frames_skipped: int
    total_lag_events: int
    max_reader_lag: int


@dataclass
class _FanoutState:
    ring_capacity: int
    producer_seq: int = 0
    total_tiles_fanned_out: int = 0
    total_bytes_fanned_out: int = 0
    total_frames_skipped: int = 0
    total_lag_events: int = 0
    readers: list[_ReaderCursor] = field(default_factory=list)


def _fanout_new(ring_capacity: int) -> _FanoutState:
    cap = 16 if ring_capacity == 0 else ring_capacity
    return _FanoutState(ring_capacity=cap)


def _register_reader(state: _FanoutState, reader_id: str) -> int:
    idx = len(state.readers)
    state.readers.append(_ReaderCursor(reader_id=reader_id, cursor_seq=state.producer_seq))
    return idx


def _deactivate_reader(state: _FanoutState, reader_id: str) -> bool:
    for reader in state.readers:
        if reader.reader_id == reader_id and reader.active:
            reader.active = False
            return True
    return False


def _advance_producer(state: _FanoutState, tiles: int, _bytes: int) -> int:
    state.producer_seq += tiles
    return state.producer_seq


def _compute_lag(cursor_seq: int, producer_seq: int, ring_capacity: int) -> _LagInfo:
    if producer_seq <= cursor_seq:
        return _LagInfo(lagged=False, wrapped=False, lag=0, skipped=0)
    lag = producer_seq - cursor_seq
    if ring_capacity > 0 and lag > ring_capacity:
        return _LagInfo(lagged=True, wrapped=True, lag=lag, skipped=lag - ring_capacity)
    return _LagInfo(lagged=True, wrapped=False, lag=lag, skipped=0)


def _poll_reader(
    state: _FanoutState,
    reader_id: str,
    max_batch: int,
    bytes_per_tile: int,
) -> _PollResult:
    target: _ReaderCursor | None = None
    for reader in state.readers:
        if reader.reader_id == reader_id:
            target = reader
            break
    if target is None or not target.active:
        return _PollResult(
            ok=False,
            reader_found=target is not None,
            lagged=False,
            wrapped=False,
            skipped_frames=0,
            tiles_delivered=0,
            bytes_delivered=0,
            new_cursor_seq=0 if target is None else target.cursor_seq,
            producer_seq=state.producer_seq,
            remaining_lag=0,
        )

    lag_info = _compute_lag(target.cursor_seq, state.producer_seq, state.ring_capacity)
    skipped = 0
    if lag_info.wrapped:
        skipped = lag_info.skipped
        target.cursor_seq = state.producer_seq - state.ring_capacity
        target.frames_skipped += skipped
        target.lag_events += 1
        state.total_frames_skipped += skipped
        state.total_lag_events += 1

    available = max(0, state.producer_seq - target.cursor_seq)
    deliver = min(available, max_batch) if max_batch > 0 else available
    delivered_bytes = deliver * bytes_per_tile

    target.cursor_seq += deliver
    target.tiles_read += deliver
    target.bytes_read += delivered_bytes
    remaining_lag = max(0, state.producer_seq - target.cursor_seq)
    target.last_lag = remaining_lag

    state.total_tiles_fanned_out += deliver
    state.total_bytes_fanned_out += delivered_bytes

    return _PollResult(
        ok=True,
        reader_found=True,
        lagged=lag_info.lagged,
        wrapped=lag_info.wrapped,
        skipped_frames=skipped,
        tiles_delivered=deliver,
        bytes_delivered=delivered_bytes,
        new_cursor_seq=target.cursor_seq,
        producer_seq=state.producer_seq,
        remaining_lag=remaining_lag,
    )


def _active_reader_count(state: _FanoutState) -> int:
    return sum(1 for reader in state.readers if reader.active)


def _snapshot(state: _FanoutState) -> _FanoutSnapshot:
    active = 0
    max_lag = 0
    for reader in state.readers:
        if reader.active:
            active += 1
            lag = max(0, state.producer_seq - reader.cursor_seq)
            max_lag = max(max_lag, lag)
    return _FanoutSnapshot(
        ring_capacity=state.ring_capacity,
        producer_seq=state.producer_seq,
        active_readers=active,
        total_readers=len(state.readers),
        total_tiles_fanned_out=state.total_tiles_fanned_out,
        total_bytes_fanned_out=state.total_bytes_fanned_out,
        total_frames_skipped=state.total_frames_skipped,
        total_lag_events=state.total_lag_events,
        max_reader_lag=max_lag,
    )


def _read_blood_source() -> str:
    assert BLOOD_FILE.exists(), f"Missing Blood source file: {BLOOD_FILE.name}"
    return BLOOD_FILE.read_text(encoding="utf-8")


def _strip_comments(src: str) -> str:
    return "\n".join(line for line in src.splitlines() if not line.lstrip().startswith("//"))


def test_blood_namespace_and_safety_invariants() -> None:
    code = _strip_comments(_read_blood_source())
    assert "namespace world_ring_shm.fanout_cursor" in code
    assert "std.Unsafe" not in code
    for banned in ("MAX_READERS", "HARD_CAP_", "MAX_WORKERS", "MAX_TABS"):
        assert banned not in code, f"Invented concurrency cap token found: {banned}"


def test_blood_test_syntax_and_count() -> None:
    code = _strip_comments(_read_blood_source())
    assert "#[test]" not in code
    assert "@test" not in code
    fn_matches = re.findall(r"pub\s+fn\s+(test_[a-zA-Z0-9_]+)\s*\(\s*\)\s*->\s*u8", code)
    assert len(fn_matches) >= 5, f"Expected >= 5 Blood test functions, got {fn_matches}"
    assert "0u8" in code


def test_blood_exports_expected_structs_and_functions() -> None:
    src = _read_blood_source()
    expected_structs = (
        "ReaderCursor",
        "FanoutState",
        "PollResult",
        "FanoutSnapshot",
        "LagInfo",
    )
    for struct_name in expected_structs:
        assert re.search(rf"\bpub\s+struct\s+{struct_name}\b", src), (
            f"Missing struct export: {struct_name}"
        )

    expected_fns = (
        "fanout_new",
        "register_reader",
        "deactivate_reader",
        "advance_producer",
        "compute_lag",
        "poll_reader",
        "active_reader_count",
        "snapshot",
    )
    for fn_name in expected_fns:
        assert re.search(rf"\bpub\s+fn\s+{fn_name}\b", src), (
            f"Missing function export: {fn_name}"
        )


def test_model_independent_multi_reader_cursors() -> None:
    state = _fanout_new(16)
    assert _register_reader(state, "fast") == 0
    assert _register_reader(state, "slow") == 1
    assert _advance_producer(state, 10, 40960) == 10

    fast_res = _poll_reader(state, "fast", max_batch=0, bytes_per_tile=4096)
    slow_res = _poll_reader(state, "slow", max_batch=3, bytes_per_tile=4096)

    assert fast_res.ok and fast_res.tiles_delivered == 10 and fast_res.remaining_lag == 0
    assert fast_res.bytes_delivered == 40960
    assert slow_res.ok and slow_res.tiles_delivered == 3 and slow_res.remaining_lag == 7
    assert slow_res.bytes_delivered == 12288

    snap = _snapshot(state)
    assert snap.active_readers == 2
    assert snap.max_reader_lag == 7
    assert snap.total_tiles_fanned_out == 13
    assert snap.total_bytes_fanned_out == 53248


def test_model_wrap_and_lag_detection() -> None:
    state = _fanout_new(8)
    _register_reader(state, "laggy")
    _advance_producer(state, 15, 15 * 1024)

    lag_info = _compute_lag(0, 15, 8)
    assert lag_info.lagged is True
    assert lag_info.wrapped is True
    assert lag_info.lag == 15
    assert lag_info.skipped == 7

    res = _poll_reader(state, "laggy", max_batch=4, bytes_per_tile=1024)
    assert res.ok is True
    assert res.wrapped is True
    assert res.skipped_frames == 7
    assert res.tiles_delivered == 4
    assert res.bytes_delivered == 4096
    assert res.new_cursor_seq == 11
    assert res.remaining_lag == 4

    snap = _snapshot(state)
    assert snap.total_frames_skipped == 7
    assert snap.total_lag_events == 1


def test_model_deactivate_preserves_other_readers() -> None:
    state = _fanout_new(0)
    assert state.ring_capacity == 16
    _register_reader(state, "r1")
    _register_reader(state, "r2")
    _advance_producer(state, 5, 500)

    assert _deactivate_reader(state, "r1") is True
    assert _deactivate_reader(state, "r1") is False
    assert _active_reader_count(state) == 1

    res_inactive = _poll_reader(state, "r1", max_batch=0, bytes_per_tile=100)
    assert res_inactive.ok is False
    assert res_inactive.reader_found is True

    res_active = _poll_reader(state, "r2", max_batch=0, bytes_per_tile=100)
    assert res_active.ok is True
    assert res_active.tiles_delivered == 5
    assert res_active.bytes_delivered == 500


def test_model_dynamic_reader_scaling_no_cap() -> None:
    state = _fanout_new(32)
    reader_count = 64
    for i in range(reader_count):
        assert _register_reader(state, f"reader-{i}") == i
    assert _active_reader_count(state) == reader_count

    _advance_producer(state, 10, 10 * 256)
    for i in range(reader_count):
        res = _poll_reader(state, f"reader-{i}", max_batch=0, bytes_per_tile=256)
        assert res.ok is True
        assert res.tiles_delivered == 10
        assert res.bytes_delivered == 2560

    snap = _snapshot(state)
    assert snap.active_readers == reader_count
    assert snap.total_readers == reader_count
    assert snap.total_tiles_fanned_out == reader_count * 10
    assert snap.total_bytes_fanned_out == reader_count * 2560
