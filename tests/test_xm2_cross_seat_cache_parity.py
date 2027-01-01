from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
BLOOD_FILE = REPO_ROOT / "fractalpus-native" / "share_hit_s0" / "cross_seat_cache.blood"
BLOOD_LOCATOR = REPO_ROOT / "fractalpus-native" / "toolchain" / "blood_locator.py"


def _locate_blood() -> str | None:
    if not BLOOD_LOCATOR.is_file():
        return None
    proc = subprocess.run(
        ["python", "-B", str(BLOOD_LOCATOR), "--tool", "blood"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    candidate = proc.stdout.strip()
    if candidate and Path(candidate).is_file():
        return candidate
    return None


@dataclass(frozen=True)
class CacheEntry:
    key_hash: int
    epoch: int
    owner_seat: int
    last_touch_gen: int
    local_hits: int
    cross_seat_hits: int
    misses: int
    ttl_epochs: int


def _clamp_non_neg(v: int) -> int:
    return max(v, 0)


def _is_entry_stale(entry: CacheEntry, current_epoch: int) -> bool:
    if current_epoch < entry.epoch:
        return True
    ttl = _clamp_non_neg(entry.ttl_epochs)
    if ttl == 0:
        return True
    return (current_epoch - entry.epoch) >= ttl


def _eviction_score(entry: CacheEntry, current_epoch: int, current_gen: int) -> int:
    stale_bonus = 1_000_000 if _is_entry_stale(entry, current_epoch) else 0
    gen_age = _clamp_non_neg(current_gen - entry.last_touch_gen)
    hit_credit = (_clamp_non_neg(entry.local_hits) + _clamp_non_neg(entry.cross_seat_hits)) * 10
    return stale_bonus + gen_age - hit_credit


def _select_eviction_candidate(
    a: CacheEntry, b: CacheEntry, current_epoch: int, current_gen: int
) -> int:
    score_a = _eviction_score(a, current_epoch, current_gen)
    score_b = _eviction_score(b, current_epoch, current_gen)
    if score_a > score_b:
        return 0
    if score_b > score_a:
        return 1
    return 0 if a.key_hash <= b.key_hash else 1


def _compute_hit_rate_bps(local_hits: int, cross_seat_hits: int, misses: int) -> int:
    lh = _clamp_non_neg(local_hits)
    ch = _clamp_non_neg(cross_seat_hits)
    m = _clamp_non_neg(misses)
    total = lh + ch + m
    if total == 0:
        return 0
    return ((lh + ch) * 10_000) // total


def _compute_cross_seat_share_bps(local_hits: int, cross_seat_hits: int) -> int:
    lh = _clamp_non_neg(local_hits)
    ch = _clamp_non_neg(cross_seat_hits)
    hits = lh + ch
    if hits == 0:
        return 0
    return (ch * 10_000) // hits


def _record_lookup(
    entry: CacheEntry, seat_id: int, current_epoch: int, next_gen: int
) -> tuple[bool, bool, bool, CacheEntry]:
    if _is_entry_stale(entry, current_epoch):
        updated = CacheEntry(
            key_hash=entry.key_hash,
            epoch=entry.epoch,
            owner_seat=entry.owner_seat,
            last_touch_gen=entry.last_touch_gen,
            local_hits=entry.local_hits,
            cross_seat_hits=entry.cross_seat_hits,
            misses=_clamp_non_neg(entry.misses) + 1,
            ttl_epochs=entry.ttl_epochs,
        )
        return False, False, True, updated
    is_cross = seat_id != entry.owner_seat
    next_local = _clamp_non_neg(entry.local_hits) + (0 if is_cross else 1)
    next_cross = _clamp_non_neg(entry.cross_seat_hits) + (1 if is_cross else 0)
    updated = CacheEntry(
        key_hash=entry.key_hash,
        epoch=entry.epoch,
        owner_seat=entry.owner_seat,
        last_touch_gen=next_gen,
        local_hits=next_local,
        cross_seat_hits=next_cross,
        misses=entry.misses,
        ttl_epochs=entry.ttl_epochs,
    )
    return True, is_cross, False, updated


def test_blood_module_hygiene_and_syntax_contracts() -> None:
    assert BLOOD_FILE.is_file(), f"Missing Blood module: {BLOOD_FILE}"
    source = BLOOD_FILE.read_text(encoding="utf-8")

    # Forbidden test annotations
    assert "#[test]" not in source
    assert "@test" not in source

    # Public hygiene: no hardcoded Windows drive or POSIX home paths
    assert not re.search(r"[A-Za-z]:\\\\", source)
    assert "/Users/" not in source
    assert "/home/" not in source

    # No invented concurrency caps
    for token in ("HARD_CAP_", "MAX_WORKERS", "MAX_TABS", "clamp_"):
        assert token not in source or token == "clamp_"
    assert "clamp_non_neg" in source
    assert "clamp_" not in source.replace("clamp_non_neg", "")

    # Must define pub fn test_*() -> u8
    test_fns = re.findall(r"pub fn (test_[a-zA-Z0-9_]+)\(\) -> u8", source)
    assert len(test_fns) >= 5, f"Expected >=5 pub fn test_*() -> u8, found {test_fns}"


def test_python_reference_oracle_parity_cases() -> None:
    # Cold start / zero requests
    assert _compute_hit_rate_bps(0, 0, 0) == 0
    assert _compute_cross_seat_share_bps(0, 0) == 0

    # Local + cross-seat hits
    base = CacheEntry(
        key_hash=101,
        epoch=10,
        owner_seat=1,
        last_touch_gen=1,
        local_hits=0,
        cross_seat_hits=0,
        misses=0,
        ttl_epochs=5,
    )
    hit1, cross1, stale1, e1 = _record_lookup(base, 1, 10, 2)
    assert (hit1, cross1, stale1) == (True, False, False)
    hit2, cross2, stale2, e2 = _record_lookup(e1, 2, 11, 3)
    assert (hit2, cross2, stale2) == (True, True, False)
    assert _compute_hit_rate_bps(e2.local_hits, e2.cross_seat_hits, 2) == 5000
    assert _compute_cross_seat_share_bps(e2.local_hits, e2.cross_seat_hits) == 5000

    # Stale TTL expiry & epoch wrap
    entry = CacheEntry(
        key_hash=202,
        epoch=10,
        owner_seat=1,
        last_touch_gen=5,
        local_hits=3,
        cross_seat_hits=2,
        misses=0,
        ttl_epochs=4,
    )
    h_exp, _, s_exp, e_exp = _record_lookup(entry, 1, 14, 6)
    assert (h_exp, s_exp, e_exp.misses) == (False, True, 1)
    h_wrap, _, s_wrap, _ = _record_lookup(entry, 2, 1, 7)
    assert (h_wrap, s_wrap) == (False, True)

    # Eviction candidate selection prefers stale entry over fresh hot entry
    fresh_hot = CacheEntry(300, 10, 1, 20, 5, 5, 0, 10)
    stale_entry = CacheEntry(301, 1, 2, 19, 10, 10, 0, 2)
    assert _select_eviction_candidate(fresh_hot, stale_entry, 12, 21) == 1
    assert _select_eviction_candidate(stale_entry, fresh_hot, 12, 21) == 0


def test_blood_check_cross_seat_cache(tmp_path: Path) -> None:
    blood = _locate_blood()
    if blood is None:
        pytest.skip("Blood binary unavailable via blood_locator.py")

    db_dir = tmp_path / "blood_iso_db"
    db_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [blood, "check", "--db", str(db_dir)],
        cwd=str(BLOOD_FILE.parent),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"blood check failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"
