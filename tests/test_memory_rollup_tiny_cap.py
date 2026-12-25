"""Regression tests for memory_rollup tiny-cap enforcement, UTF-8 safety, perf, and proxy import."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

import fractalpus.memory_rollup as mr
from fractalpus._paths import load_plugin_script

TINY_CAPS = (2, 3, 8, 10, 14, 15, 16, 20, 32, 39, 40, 45, 64)
E2E_TINY_CAPS = (2, 10, 20, 32, 40, 64)
INVALID_CAPS = (1, 0, -5, True, False)


def _rich_rollup(scope_id: str, byte_offset: int = 2097636) -> dict[str, Any]:
    """Build a realistic rollup dict with entries, daily, weekly, and extra keys."""
    return {
        "scope_id": scope_id,
        "byte_offset": byte_offset,
        "extra_meta": "unknown-metadata-blob-" + ("x" * 64),
        "schema_hint": 42,
        "daily": {
            "2026-12-20": {
                "count": 3,
                "first_ts": "2026-12-20T01:00:00+00:00",
                "last_ts": "2026-12-20T12:00:00+00:00",
                "summary": "Daily rollup summary alpha beta gamma delta",
                "tags": ["daily", "bench"],
            }
        },
        "weekly": {
            "2026-W51": {
                "count": 5,
                "first_ts": "2026-12-18T00:00:00+00:00",
                "last_ts": "2026-12-20T12:00:00+00:00",
                "summary": "Weekly rollup summary epsilon zeta eta theta",
                "tags": ["weekly", "crucible"],
            }
        },
        "entries": [
            {
                "timestamp": "2026-12-20T09:00:00+00:00",
                "timestamp_epoch": 1797757200.0,
                "summary": "Episode one payload with searchable keywords",
                "tags": ["one", "alpha"],
            },
            {
                "timestamp": "2026-12-20T12:00:00+00:00",
                "timestamp_epoch": 1797768000.0,
                "summary": "Episode two payload with more searchable text",
                "tags": ["two", "beta"],
            },
        ],
    }


def _assert_valid_capped_rollup(
    rollup: dict[str, Any], out: bytes, cap: int
) -> dict[str, Any]:
    """Verify byte bound, UTF-8/JSON validity, and mutated-dict serialization parity."""
    assert isinstance(out, bytes)
    assert len(out) <= cap
    parsed = json.loads(out.decode("utf-8"))
    assert isinstance(parsed, dict)
    assert out == mr._serialize_compact(rollup)
    return parsed


def test_top_level_proxy_import_identity_and_exports() -> None:
    """Verify fractalpus.memory_rollup is a single-instance proxy with expected API."""
    loaded = load_plugin_script("memory_rollup")
    assert mr is loaded
    assert mr.MAX_ROLLUP_BYTES == 20480
    for attr in (
        "_enforce_max_bytes",
        "_serialize_compact",
        "append_episode",
        "compact_incremental",
        "recall_budgeted",
    ):
        assert callable(getattr(mr, attr))


@pytest.mark.parametrize("cap", TINY_CAPS)
@pytest.mark.parametrize(
    ("scope_id", "byte_offset"),
    [
        ("bench-e2", 2097636),
        ("e2", 2097636),
    ],
)
@pytest.mark.parametrize("variant", ["minimal", "extra_and_buckets"])
def test_enforce_max_bytes_strict_invariant_tiny_caps(
    cap: int, scope_id: str, byte_offset: int, variant: str
) -> None:
    """Exact #1677 repro and rich payloads never exceed max_rollup_bytes."""
    if variant == "minimal":
        rollup: dict[str, Any] = {
            "scope_id": scope_id,
            "byte_offset": byte_offset,
            "entries": [],
        }
    else:
        rollup = _rich_rollup(scope_id, byte_offset=byte_offset)

    out = mr._enforce_max_bytes(rollup, cap)
    _assert_valid_capped_rollup(rollup, out, cap)


def test_enforce_max_bytes_stage5_progression_bench_e2() -> None:
    """Verify exact Stage 5 shedding order for scope_id='bench-e2', byte_offset=2097636."""
    # Extra unknown keys are dropped before byte_offset when scope_id+byte_offset fits.
    with_extra = {
        "scope_id": "bench-e2",
        "byte_offset": 2097636,
        "extra_key": "value-to-drop",
        "entries": [],
    }
    out_45 = mr._enforce_max_bytes(with_extra, 45)
    parsed_45 = _assert_valid_capped_rollup(with_extra, out_45, 45)
    assert parsed_45 == {"scope_id": "bench-e2", "byte_offset": 2097636}

    # cap=32 drops byte_offset and keeps scope_id="bench-e2" (23 bytes <= 32).
    r32: dict[str, Any] = {"scope_id": "bench-e2", "byte_offset": 2097636, "entries": []}
    out_32 = mr._enforce_max_bytes(r32, 32)
    parsed_32 = _assert_valid_capped_rollup(r32, out_32, 32)
    assert parsed_32 == {"scope_id": "bench-e2"}
    assert len(out_32) == 23

    # cap=15 keeps {"scope_id":""} (15 bytes).
    r15: dict[str, Any] = {"scope_id": "bench-e2", "byte_offset": 2097636, "entries": []}
    out_15 = mr._enforce_max_bytes(r15, 15)
    parsed_15 = _assert_valid_capped_rollup(r15, out_15, 15)
    assert parsed_15 == {"scope_id": ""}
    assert len(out_15) == 15

    # cap=14 drops scope_id to {} (2 bytes).
    r14: dict[str, Any] = {"scope_id": "bench-e2", "byte_offset": 2097636, "entries": []}
    out_14 = mr._enforce_max_bytes(r14, 14)
    parsed_14 = _assert_valid_capped_rollup(r14, out_14, 14)
    assert parsed_14 == {}
    assert out_14 == b"{}"

    # cap=2 returns b"{}".
    r2: dict[str, Any] = {"scope_id": "bench-e2", "byte_offset": 2097636, "entries": []}
    out_2 = mr._enforce_max_bytes(r2, 2)
    parsed_2 = _assert_valid_capped_rollup(r2, out_2, 2)
    assert parsed_2 == {}
    assert out_2 == b"{}"


def test_enforce_max_bytes_non_str_scope_id_dropped_cleanly() -> None:
    """Non-string scope_id values are dropped instead of sliced under tiny caps."""
    rollup: dict[str, Any] = {
        "scope_id": 12345678901234567890,
        "byte_offset": 2097636,
        "entries": [],
    }
    out = mr._enforce_max_bytes(rollup, 15)
    parsed = _assert_valid_capped_rollup(rollup, out, 15)
    assert parsed == {}
    assert out == b"{}"


@pytest.mark.parametrize("cap", E2E_TINY_CAPS)
@pytest.mark.parametrize("scope_id", ["bench-e2", "e2"])
def test_compact_incremental_end_to_end_tiny_caps(
    tmp_path: Path, cap: int, scope_id: str
) -> None:
    """compact_incremental writes valid JSON rollup.json strictly <= cap."""
    for idx in range(5):
        mr.append_episode(
            scope_id,
            {
                "timestamp": f"2026-12-20T10:0{idx}:00Z",
                "summary": f"Episode {idx}: verifying tiny cap compaction invariant",
                "tags": ["tiny", f"t{idx}"],
            },
            base_dir=tmp_path,
        )

    res = mr.compact_incremental(scope_id, base_dir=tmp_path, max_rollup_bytes=cap)
    assert res["rollup_bytes"] <= cap

    _, _, _, rollup_path = mr._scope_paths(scope_id, tmp_path)
    raw = rollup_path.read_bytes()
    assert len(raw) == res["rollup_bytes"]
    assert len(raw) <= cap
    parsed = json.loads(raw.decode("utf-8"))
    assert isinstance(parsed, dict)


@pytest.mark.parametrize("bad_cap", INVALID_CAPS)
def test_enforce_max_bytes_rejects_invalid_caps(bad_cap: int) -> None:
    """_enforce_max_bytes fails closed on bool or int < 2."""
    rollup: dict[str, Any] = {"scope_id": "bench-e2", "byte_offset": 0, "entries": []}
    with pytest.raises(ValueError, match="max_rollup_bytes"):
        mr._enforce_max_bytes(rollup, bad_cap)


@pytest.mark.parametrize("bad_cap", INVALID_CAPS)
def test_compact_incremental_rejects_invalid_caps(tmp_path: Path, bad_cap: int) -> None:
    """compact_incremental fails closed on bool or int < 2."""
    with pytest.raises(ValueError, match="max_rollup_bytes"):
        mr.compact_incremental("bench-e2", base_dir=tmp_path, max_rollup_bytes=bad_cap)


@pytest.mark.parametrize("cap", range(2, 81))
def test_enforce_max_bytes_multibyte_utf8_every_boundary(cap: int) -> None:
    """CJK and 4-byte emoji in summaries, scope_id, and extras never split mid-codepoint."""
    utf8_scope = "日本語テスト🐙🚀🔥"
    rollup: dict[str, Any] = {
        "scope_id": utf8_scope,
        "byte_offset": 2097636,
        "extra_utf8": "追加フィールド🎯🔥日本語",
        "daily": {
            "2026-12-20": {
                "count": 2,
                "first_ts": "2026-12-20T01:00:00+00:00",
                "last_ts": "2026-12-20T02:00:00+00:00",
                "summary": "日本語テスト🐙🚀🔥 summary payload",
                "tags": ["日本語", "🐙"],
            }
        },
        "weekly": {
            "2026-W51": {
                "count": 2,
                "first_ts": "2026-12-20T01:00:00+00:00",
                "last_ts": "2026-12-20T02:00:00+00:00",
                "summary": "🚀🔥日本語テスト weekly",
                "tags": ["weekly", "🚀"],
            }
        },
        "entries": [
            {
                "timestamp": "2026-12-20T01:00:00+00:00",
                "timestamp_epoch": 1797728400.0,
                "summary": "日本語テスト🐙🚀🔥 entry summary",
                "tags": ["🔥", "テスト"],
            }
        ],
    }

    out = mr._enforce_max_bytes(rollup, cap)
    parsed = _assert_valid_capped_rollup(rollup, out, cap)
    if "scope_id" in parsed:
        assert isinstance(parsed["scope_id"], str)
        assert utf8_scope.startswith(parsed["scope_id"])


def test_compact_incremental_o_n_performance_smoke(tmp_path: Path) -> None:
    """Compacting 5,500 episodes (~2MB JSONL) finishes well under 2.0s within MAX_ROLLUP_BYTES."""
    scope_id = "perf-5500"
    num_episodes = 5500
    _, episodes_path, _, rollup_path = mr._scope_paths(scope_id, tmp_path)
    episodes_path.parent.mkdir(parents=True, exist_ok=True)

    payload_pad = "telemetry-event-" * 14  # ~224 bytes per record summary
    with open(episodes_path, "wb") as handle:
        for i in range(num_episodes):
            day = 1 + (i % 28)
            hour = i % 24
            minute = i % 60
            rec = {
                "scope_id": scope_id,
                "timestamp": f"2026-12-{day:02d}T{hour:02d}:{minute:02d}:00+00:00",
                "summary": f"ep-{i} {payload_pad}",
                "tags": [f"tag-{i % 10}", "perf"],
            }
            handle.write(
                json.dumps(rec, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                + b"\n"
            )

    assert episodes_path.stat().st_size >= 1_800_000

    t0 = time.perf_counter()
    res = mr.compact_incremental(
        scope_id, base_dir=tmp_path, max_rollup_bytes=mr.MAX_ROLLUP_BYTES
    )
    elapsed = time.perf_counter() - t0

    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert elapsed < 2.0, f"compact_incremental took {elapsed:.3f}s (>= 2.0s) for {num_episodes} episodes"
    assert res["new_records"] == num_episodes
    assert res["rollup_bytes"] <= mr.MAX_ROLLUP_BYTES

    raw = rollup_path.read_bytes()
    assert len(raw) == res["rollup_bytes"]
    assert len(raw) <= mr.MAX_ROLLUP_BYTES
    parsed = json.loads(raw.decode("utf-8"))
    assert isinstance(parsed, dict)
