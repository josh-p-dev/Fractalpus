"""Unit tests for scripts/cul_scout_cache.py (schema v2)."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts import cul_scout_cache as cache

_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")


def test_constants() -> None:
    assert cache.SCHEMA_VERSION == 2
    assert cache.DEFAULT_CACHE_TTL_S == 3600.0
    assert cache.DEFAULT_MAX_ENTRIES == 512
    assert cache.DEFAULT_MAX_DISK_BYTES == 128 * 1024 * 1024


def test_compute_cache_key_hermetic_and_canonical() -> None:
    k1 = cache.compute_cache_key(
        ["HTTPS://Example.COM/a?x=1#frag1", "  http://b.test/path#top  "],
        mode="mock",
        browser_path="/usr/bin/chrome",
        timeout_s=10.0,
        max_concurrency=2,
    )
    k2 = cache.compute_cache_key(
        ["http://b.test/path", "https://example.com/a?x=1#frag2"],
        mode="mock",
        browser_path="C:\\Program Files\\Edge\\msedge.exe",
        timeout_s=99.0,
        max_concurrency=64,
    )
    assert k1 == k2
    assert len(k1) == 64
    assert _KEY_RE.fullmatch(k1)

    assert k1 != cache.compute_cache_key(
        ["https://example.com/a?x=1", "http://b.test/path"],
        mode="live",
    )
    assert k1 != cache.compute_cache_key(
        ["https://example.com/a?x=2", "http://b.test/path"],
        mode="mock",
    )
    assert k1 != cache.compute_cache_key(
        ["https://example.com/other?x=1", "http://b.test/path"],
        mode="mock",
    )


def test_compute_url_cache_key_canonical_and_mode() -> None:
    k1 = cache.compute_url_cache_key("  HTTPS://Docs.Example.ORG/guide?v=2#sec1  ", mode="mock")
    k2 = cache.compute_url_cache_key("https://docs.example.org/guide?v=2#sec2", mode="mock")
    assert k1 == k2
    assert len(k1) == 64
    assert _KEY_RE.fullmatch(k1)
    assert k1 != cache.compute_url_cache_key("https://docs.example.org/guide?v=2", mode="live")
    assert k1 != cache.compute_url_cache_key("https://docs.example.org/guide?v=3", mode="mock")


@pytest.mark.parametrize(
    "bad_key",
    ["../evil", "a/b", "short", "key.json", r"foo\bar", "", "a" * 129, "bad key!"],
)
def test_cache_entry_path_rejects_invalid_keys(tmp_path: Path, bad_key: str) -> None:
    with pytest.raises(ValueError):
        cache.cache_entry_path(tmp_path, bad_key)


def test_cache_entry_path_accepts_valid_keys(tmp_path: Path) -> None:
    sha_key = cache.compute_url_cache_key("https://example.com")
    assert cache.cache_entry_path(tmp_path, sha_key) == tmp_path / f"{sha_key}.json"
    custom_key = "Abc_123-xyz"
    assert cache.cache_entry_path(tmp_path, custom_key) == tmp_path / f"{custom_key}.json"


def test_write_cache_schema_v2_and_fsync_and_atomic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fsync_calls: list[int] = []
    real_fsync = os.fsync

    def tracking_fsync(fd: int) -> None:
        fsync_calls.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", tracking_fsync)

    key = cache.compute_url_cache_key("https://example.com/item")
    path = cache.write_cache(tmp_path, key, {"ok": True}, now=1000.0)
    assert path == tmp_path / f"{key}.json"
    assert len(fsync_calls) == 1
    assert list(tmp_path.glob("*.tmp")) == []

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["schema_version"] == 2
    assert data["cache_key"] == key
    assert data["cached_at"] == 1000.0
    assert data["payload"] == {"ok": True}


def test_write_cache_cleans_tmp_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(src: Path, dst: Path) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", boom)
    key = cache.compute_url_cache_key("https://example.com/fail")
    with pytest.raises(OSError, match="replace failed"):
        cache.write_cache(tmp_path, key, {"ok": False}, now=1000.0)
    assert list(tmp_path.glob("*.tmp")) == []
    assert not (tmp_path / f"{key}.json").exists()


def test_read_cache_roundtrip_and_rejections(tmp_path: Path) -> None:
    key = cache.compute_url_cache_key("https://example.com/read")
    cache.write_cache(tmp_path, key, {"value": 42}, now=1000.0)

    # Roundtrip hit
    assert cache.read_cache(tmp_path, key, ttl_s=60.0, now=1030.0) == {"value": 42}
    # Slight clock skew (cached_at = 1000.0, now = 998.0 -> +2s future) allowed
    assert cache.read_cache(tmp_path, key, ttl_s=60.0, now=998.0) == {"value": 42}
    # Future timestamp (cached_at = 1000.0, now = 990.0 -> +10s future) rejected
    assert cache.read_cache(tmp_path, key, ttl_s=60.0, now=990.0) is None
    # Expired TTL rejected
    assert cache.read_cache(tmp_path, key, ttl_s=60.0, now=1061.0) is None
    # Non-positive TTL rejected
    assert cache.read_cache(tmp_path, key, ttl_s=0.0, now=1000.0) is None
    assert cache.read_cache(tmp_path, key, ttl_s=-5.0, now=1000.0) is None
    # Missing & invalid key return None
    assert cache.read_cache(tmp_path, "missing_key_123", ttl_s=60.0, now=1000.0) is None
    assert cache.read_cache(tmp_path, "../evil", ttl_s=60.0, now=1000.0) is None

    # Corrupt JSON returns None
    corrupt_key = "corrupt_entry_01"
    (tmp_path / f"{corrupt_key}.json").write_text("{not-json", encoding="utf-8")
    assert cache.read_cache(tmp_path, corrupt_key, ttl_s=60.0, now=1000.0) is None


def test_read_cache_schema_version_and_legacy(tmp_path: Path) -> None:
    legacy_missing = "legacy_missing_01"
    (tmp_path / f"{legacy_missing}.json").write_text(
        json.dumps({"cache_key": legacy_missing, "cached_at": 1000.0, "payload": {"v": 0}}),
        encoding="utf-8",
    )
    assert cache.read_cache(tmp_path, legacy_missing, now=1005.0, allow_legacy=False) is None
    assert cache.read_cache(tmp_path, legacy_missing, now=1005.0, allow_legacy=True) == {"v": 0}

    legacy_v1 = "legacy_version_1"
    (tmp_path / f"{legacy_v1}.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "cache_key": legacy_v1,
                "cached_at": 1000.0,
                "payload": {"v": 1},
            }
        ),
        encoding="utf-8",
    )
    assert cache.read_cache(tmp_path, legacy_v1, now=1005.0, allow_legacy=False) is None
    assert cache.read_cache(tmp_path, legacy_v1, now=1005.0, allow_legacy=True) == {"v": 1}

    future_v99 = "future_version_99"
    (tmp_path / f"{future_v99}.json").write_text(
        json.dumps(
            {
                "schema_version": 99,
                "cache_key": future_v99,
                "cached_at": 1000.0,
                "payload": {"v": 99},
            }
        ),
        encoding="utf-8",
    )
    assert cache.read_cache(tmp_path, future_v99, now=1005.0, allow_legacy=False) is None
    assert cache.read_cache(tmp_path, future_v99, now=1005.0, allow_legacy=True) is None


def test_lru_eviction_max_entries_and_never_deletes_just_written(tmp_path: Path) -> None:
    keys = [f"entry_key_{i:04d}" for i in range(4)]
    cache.write_cache(tmp_path, keys[0], {"i": 0}, now=100.0, max_entries=2)
    cache.write_cache(tmp_path, keys[1], {"i": 1}, now=200.0, max_entries=2)
    # Touch keys[0] via read_cache so keys[1] becomes oldest
    assert cache.read_cache(tmp_path, keys[0], now=250.0) == {"i": 0}
    cache.write_cache(tmp_path, keys[2], {"i": 2}, now=300.0, max_entries=2)

    remaining = sorted(p.stem for p in tmp_path.glob("*.json"))
    assert remaining == sorted([keys[0], keys[2]])

    # Even with max_entries=0, just-written entry is preserved
    cache.write_cache(tmp_path, keys[3], {"i": 3}, now=400.0, max_entries=0)
    assert [p.stem for p in tmp_path.glob("*.json")] == [keys[3]]


def test_lru_eviction_max_disk_bytes(tmp_path: Path) -> None:
    k_old = "disk_entry_old_1"
    k_mid = "disk_entry_mid_2"
    k_new = "disk_entry_new_3"

    p_old = cache.write_cache(tmp_path, k_old, {"data": "x" * 200}, now=100.0)
    p_mid = cache.write_cache(tmp_path, k_mid, {"data": "y" * 200}, now=200.0)
    single_size = p_old.stat().st_size

    cap = single_size * 2 + 10
    p_new = cache.write_cache(
        tmp_path,
        k_new,
        {"data": "z" * 200},
        now=300.0,
        max_disk_bytes=cap,
    )
    assert not p_old.exists()
    assert p_mid.exists()
    assert p_new.exists()
    total = sum(p.stat().st_size for p in tmp_path.glob("*.json"))
    assert total <= cap

    # Even when just-written entry exceeds cap, it is never deleted
    k_huge = "disk_entry_huge4"
    p_huge = cache.write_cache(
        tmp_path,
        k_huge,
        {"data": "h" * 500},
        now=400.0,
        max_disk_bytes=10,
    )
    assert p_huge.exists()
    assert [p.stem for p in tmp_path.glob("*.json")] == [k_huge]
