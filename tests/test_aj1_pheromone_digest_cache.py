"""Behavioral tests for PheromoneDigestCache and comms router wiring (AJ-1 #7993)."""

from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from fractalpus.comms.envelope import EnvelopeKind, EnvelopePriority, make_envelope
from fractalpus.comms.pheromone_digest_cache import (
    CacheEntry,
    CacheStats,
    PheromoneDigestCache,
    compute_digest_sha256,
    get_default_cache,
)
from fractalpus.comms.router import (
    _dead_endpoints_path,
    _load_dead_endpoints,
    clear_endpoint_circuit,
    is_endpoint_circuit_open,
    record_endpoint_refusal,
    route_envelope,
)


def test_load_json_cached_skips_reread_when_stat_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = PheromoneDigestCache()
    target = tmp_path / "board_digest.json"
    payload = {"schema_version": "1.0", "endpoints": {"a": {"count": 1}}}
    target.write_text(json.dumps(payload), encoding="utf-8")

    parse_calls = 0
    real_loads = json.loads

    def counting_loads(s: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal parse_calls
        parse_calls += 1
        return real_loads(s, *args, **kwargs)

    monkeypatch.setattr(json, "loads", counting_loads)

    first = cache.load_json_cached(target)
    second = cache.load_json_cached(target)
    third = cache.load_json_cached(target)

    assert first == payload
    assert second == payload
    assert third == payload
    assert parse_calls == 1

    st = cache.stats()
    assert isinstance(st, CacheStats)
    assert st.misses == 1
    assert st.hits == 2
    assert st.snapshot_generation == 1


def test_caller_mutation_does_not_corrupt_cached_snapshot(tmp_path: Path) -> None:
    cache = PheromoneDigestCache()
    target = tmp_path / "state.json"
    target.write_text(json.dumps({"endpoints": {"k": {"ttl": 10}}}), encoding="utf-8")

    first = cache.load_json_cached(target)
    first["endpoints"]["k"]["ttl"] = 999
    first["injected"] = True

    second = cache.load_json_cached(target)
    assert second == {"endpoints": {"k": {"ttl": 10}}}


def test_invalidation_on_mtime_size_and_content_change(tmp_path: Path) -> None:
    cache = PheromoneDigestCache()
    target = tmp_path / "digest.json"
    target.write_text(json.dumps({"v": 1}), encoding="utf-8")
    assert cache.load_json_cached(target) == {"v": 1}

    # Content change with same size but bumped mtime_ns.
    orig_st = os.stat(target)
    target.write_text(json.dumps({"v": 2}), encoding="utf-8")
    os.utime(target, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns + 5_000_000))
    assert cache.load_json_cached(target) == {"v": 2}

    # Size change even if mtime were unchanged.
    cur_st = os.stat(target)
    target.write_text(json.dumps({"v": 2, "extra": "payload"}), encoding="utf-8")
    os.utime(target, ns=(cur_st.st_atime_ns, cur_st.st_mtime_ns))
    assert cache.load_json_cached(target) == {"v": 2, "extra": "payload"}

    assert cache.stats().misses == 3


def test_digest_keying_and_pheromone_digest_api(tmp_path: Path) -> None:
    cache = PheromoneDigestCache()
    d1 = compute_digest_sha256({"b": 2, "a": 1})
    d2 = compute_digest_sha256({"a": 1, "b": 2})
    assert d1 == d2
    assert len(d1) == 64

    assert compute_digest_sha256("hello") == compute_digest_sha256(b"hello")
    assert compute_digest_sha256(bytearray(b"hello")) == compute_digest_sha256(b"hello")

    entry = cache.record_pheromone_digest("cone:alpha", {"score": 0.9})
    assert isinstance(entry, CacheEntry)
    assert entry.digest_sha256 == compute_digest_sha256({"score": 0.9})

    loaded = cache.get_pheromone_digest("cone:alpha")
    assert loaded is not None
    assert loaded.value == {"score": 0.9}
    assert loaded.digest_sha256 == entry.digest_sha256

    # expected_digest mismatch forces miss on get_json.
    target = tmp_path / "item.json"
    written = cache.persist_json(target, {"x": 42})
    assert cache.get_json(target, expected_digest=written.digest_sha256) == {"x": 42}
    assert cache.get_json(target, expected_digest="0" * 64) is None


def test_explicit_invalidate_and_clear(tmp_path: Path) -> None:
    cache = PheromoneDigestCache()
    target = tmp_path / "ep.json"
    cache.persist_json(target, {"ok": True})
    cache.record_pheromone_digest("digest:1", {"tick": 1})

    assert cache.invalidate(target) is True
    assert cache.get_json(target) is None
    assert cache.invalidate(target) is False

    assert cache.invalidate("digest:1") is True
    assert cache.get_pheromone_digest("digest:1") is None

    cache.put_json(target, {"ok": True})
    cache.record_pheromone_digest("digest:2", {"tick": 2})
    cache.clear()
    assert cache.get_json(target) is None
    assert cache.get_pheromone_digest("digest:2") is None
    assert cache.stats().invalidations == 3


def test_persist_json_atomic_no_leftover_tmp_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = PheromoneDigestCache()
    target = tmp_path / "sub" / "atomic.json"
    payload = {"schema_version": "1.0", "items": [1, 2, 3]}

    entry = cache.persist_json(target, payload)
    assert target.exists()
    assert json.loads(target.read_text(encoding="utf-8")) == payload
    assert entry.value == payload
    leftovers = list(target.parent.glob("*.tmp"))
    assert leftovers == []

    # Simulate os.replace failure and ensure temp file is cleaned up.
    def failing_replace(src: Any, dst: Any) -> None:
        del src, dst
        raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "replace", failing_replace)
    with pytest.raises(OSError, match="simulated replace failure"):
        cache.persist_json(target, {"broken": True})

    assert list(target.parent.glob("*.tmp")) == []
    # Original on-disk file remains intact.
    assert json.loads(target.read_text(encoding="utf-8")) == payload


def test_missing_and_corrupt_json_fail_open(tmp_path: Path) -> None:
    cache = PheromoneDigestCache()
    missing = tmp_path / "does_not_exist.json"
    assert cache.load_json_cached(missing, default={"empty": True}) == {"empty": True}

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not valid json", encoding="utf-8")
    assert cache.load_json_cached(corrupt, default={}) == {}


def test_concurrent_readers_and_writer_zero_torn_snapshots(tmp_path: Path) -> None:
    cache = PheromoneDigestCache()
    target = tmp_path / "shared.json"
    cache.persist_json(target, {"seq": 0, "mirror": 0})
    cache.record_pheromone_digest("shared:digest", {"seq": 0, "mirror": 0})

    stop = threading.Event()
    errors: list[str] = []
    err_lock = threading.Lock()

    def reader_worker() -> int:
        reads = 0
        while not stop.is_set():
            try:
                data = cache.load_json_cached(target)
                if not isinstance(data, dict) or data.get("seq") != data.get("mirror"):
                    with err_lock:
                        errors.append(f"torn_json:{data!r}")
                dig = cache.get_pheromone_digest("shared:digest")
                if dig is None or dig.value.get("seq") != dig.value.get("mirror"):
                    with err_lock:
                        errors.append(f"torn_digest:{dig!r}")
                reads += 1
            except Exception as exc:  # noqa: BLE001 - captured for thread assertion
                with err_lock:
                    errors.append(f"exc:{type(exc).__name__}:{exc}")
        return reads

    def writer_worker() -> None:
        try:
            for seq in range(1, 25):
                payload = {"seq": seq, "mirror": seq}
                cache.persist_json(target, payload)
                cache.record_pheromone_digest("shared:digest", payload)
                time.sleep(0.001)
        finally:
            stop.set()

    with ThreadPoolExecutor(max_workers=25) as pool:
        writer_fut = pool.submit(writer_worker)
        reader_futs = [pool.submit(reader_worker) for _ in range(24)]
        writer_fut.result()
        total_reads = sum(fut.result() for fut in reader_futs)

    assert errors == []
    assert total_reads > 0
    final_data = cache.load_json_cached(target)
    assert final_data == {"seq": 24, "mirror": 24}


def test_router_dead_endpoints_and_digest_wiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = get_default_cache()
    cache.clear()

    endpoint = "cid-aj1-test-endpoint"
    assert is_endpoint_circuit_open(endpoint, ops_dir=tmp_path) is False

    rec = record_endpoint_refusal(
        endpoint,
        ops_dir=tmp_path,
        ttl_s=300.0,
        reason="connection_refused",
        now=1000.0,
    )
    assert rec["refusal_count"] == 1
    assert is_endpoint_circuit_open(endpoint, ops_dir=tmp_path, now=1010.0) is True

    # Repeated check must hit the cache without re-reading disk text.
    ep_path = _dead_endpoints_path(tmp_path)
    read_calls = 0
    orig_read_text = Path.read_text

    def counting_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal read_calls
        if self.resolve() == ep_path.resolve():
            read_calls += 1
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting_read_text)
    loaded_a = _load_dead_endpoints(ep_path)
    loaded_b = _load_dead_endpoints(ep_path)
    assert endpoint in loaded_a
    assert endpoint in loaded_b
    assert read_calls == 0

    # Caller mutation isolation on _load_dead_endpoints.
    loaded_a[endpoint]["refusal_count"] = 999
    assert _load_dead_endpoints(ep_path)[endpoint]["refusal_count"] == 1

    # Clearing updates disk and cache coherently.
    assert clear_endpoint_circuit(endpoint, ops_dir=tmp_path) is True
    assert is_endpoint_circuit_open(endpoint, ops_dir=tmp_path, now=1010.0) is False

    # DIGEST routing records digest entry in the default cache.
    env = make_envelope(
        to="@l0",
        kind=EnvelopeKind.PROGRESS,
        priority=EnvelopePriority.DIGEST,
        message="aj1 tick",
    )
    route_res = route_envelope(
        env,
        ops_dir=tmp_path,
        milestone_batch_size=5,
        wave_complete=False,
    )
    assert route_res["ok"] is True
    assert route_res["delivery_state"] == "coalesced_digest"

    digest_entry = cache.get_pheromone_digest(f"digest:{tmp_path.resolve()}:@l0")
    assert digest_entry is not None
    assert digest_entry.value["envelope_id"] == env.envelope_id
    assert digest_entry.value["kind"] == EnvelopeKind.PROGRESS.value
    assert len(digest_entry.digest_sha256) == 64
