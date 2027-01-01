"""Parity tests for Blood S0 `change_mask` op in `world_state_delta_s0`."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CRATE_DIR = REPO_ROOT / "fractalpus-native" / "world_state_delta_s0"

FNV1A_64_OFFSET_BASIS = 0xCBF29CE484222325
FNV1A_64_PRIME = 0x100000001B3
MASK64 = 0xFFFFFFFFFFFFFFFF


def _fnv1a_64_hex(text: str) -> str:
    h = FNV1A_64_OFFSET_BASIS
    for b in text.encode("utf-8"):
        h = ((h ^ b) * FNV1A_64_PRIME) & MASK64
    return f"{h:016x}"


def _ref_change_mask(
    prev_tiles: list[dict[str, str]],
    curr_tiles: list[dict[str, str]],
) -> dict[str, object]:
    prev_map = {t["tile_id"]: t["hash"] for t in prev_tiles}
    curr_map = {t["tile_id"]: t["hash"] for t in curr_tiles}
    union_ids = sorted(set(prev_map) | set(curr_map))
    total = len(union_ids)
    mask_bytes = bytearray((total + 7) // 8)
    changed_ids: list[str] = []
    removed_ids: list[str] = []
    unchanged = 0
    for idx, tid in enumerate(union_ids):
        in_prev = tid in prev_map
        in_curr = tid in curr_map
        dirty = False
        if in_prev and in_curr:
            if prev_map[tid] == curr_map[tid]:
                unchanged += 1
            else:
                changed_ids.append(tid)
                dirty = True
        elif in_prev:
            removed_ids.append(tid)
            dirty = True
        else:
            changed_ids.append(tid)
            dirty = True
        if dirty:
            mask_bytes[idx // 8] |= 1 << (idx % 8)

    changed_count = len(changed_ids)
    removed_count = len(removed_ids)
    suppressed = changed_count == 0 and removed_count == 0
    reduction_bps = 10000 if (total == 0 or suppressed) else (unchanged * 10000) // total
    changed_part = ",".join(f"{tid}={curr_map[tid]}" for tid in changed_ids)
    removed_part = ",".join(removed_ids)
    digest = _fnv1a_64_hex(f"changed:{changed_part}|removed:{removed_part}")
    return {
        "ok": True,
        "op": "change_mask",
        "backend": "blood_s0",
        "total_regions": total,
        "changed_count": changed_count,
        "unchanged_count": unchanged,
        "removed_count": removed_count,
        "changed_ids": changed_ids,
        "removed_ids": removed_ids,
        "mask_hex": mask_bytes.hex(),
        "delta_digest": digest,
        "broadcast_suppressed": suppressed,
        "reduction_bps": reduction_bps,
    }


def _find_blood_exe() -> str:
    env_bin = os.environ.get("BLOOD_BIN")
    if env_bin and Path(env_bin).is_file():
        return env_bin
    found = shutil.which("blood")
    if found:
        return found
    win_candidates = [
        Path.home() / "AppData" / "Local" / "Programs" / "Blood" / "bin" / "blood.exe",
        Path.home() / "AppData" / "Local" / "Programs" / "Blood" / "blood.exe",
    ]
    for win_default in win_candidates:
        if win_default.is_file():
            return str(win_default)
    pytest.skip("blood compiler not found on host")


def _find_crate_binary() -> Path:
    blood = _find_blood_exe()
    exe_name = "world_state_delta_s0.exe" if os.name == "nt" else "world_state_delta_s0"
    candidates = [
        CRATE_DIR / exe_name,
        CRATE_DIR / "target" / "release" / exe_name,
        CRATE_DIR / "target" / "debug" / exe_name,
        REPO_ROOT / "fractalpus-native" / "target" / "release" / exe_name,
        REPO_ROOT / "fractalpus-native" / "target" / "debug" / exe_name,
    ]
    for c in candidates:
        if c.is_file():
            return c
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(
        [blood, "build"],
        cwd=str(CRATE_DIR),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        creationflags=creationflags,
    )
    assert proc.returncode == 0, f"blood build failed:\n{proc.stdout}\n{proc.stderr}"
    for c in candidates:
        if c.is_file():
            return c
    raise AssertionError("world_state_delta_s0 binary not found after blood build")


def _run_bin(binary: Path, payload: str) -> subprocess.CompletedProcess[str]:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(
        [str(binary)],
        input=payload,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        creationflags=creationflags,
    )


@pytest.fixture(scope="module")
def s0_bin() -> Path:
    return _find_crate_binary()


def test_change_mask_parity_cases(s0_bin: Path) -> None:
    cases = [
        ([], []),
        (
            [{"tile_id": "r0", "hash": "h0"}, {"tile_id": "r1", "hash": "h1"}],
            [{"tile_id": "r0", "hash": "h0"}, {"tile_id": "r1", "hash": "h1"}],
        ),
        (
            [
                {"tile_id": "r0", "hash": "h0"},
                {"tile_id": "r1", "hash": "h1"},
                {"tile_id": "r2", "hash": "h2"},
            ],
            [
                {"tile_id": "r0", "hash": "h0"},
                {"tile_id": "r1", "hash": "h1_mod"},
                {"tile_id": "r3", "hash": "h3"},
            ],
        ),
        (
            [
                {"tile_id": f"r{i:02d}", "hash": f"h{i}"}
                for i in range(10)
            ],
            [
                {"tile_id": f"r{i:02d}", "hash": (f"h{i}_dirty" if i in (0, 7, 9) else f"h{i}")}
                for i in range(10)
            ],
        ),
    ]
    for prev_tiles, curr_tiles in cases:
        req = json.dumps({"op": "change_mask", "prev_tiles": prev_tiles, "curr_tiles": curr_tiles})
        proc = _run_bin(s0_bin, req)
        assert proc.returncode == 0, f"stderr={proc.stderr} stdout={proc.stdout}"
        actual = json.loads(proc.stdout)
        expected = _ref_change_mask(prev_tiles, curr_tiles)
        assert actual == expected


def test_change_mask_reordered_determinism(s0_bin: Path) -> None:
    prev = [
        {"tile_id": "c", "hash": "hc"},
        {"tile_id": "a", "hash": "ha"},
        {"tile_id": "b", "hash": "hb"},
    ]
    curr = [
        {"tile_id": "d", "hash": "hd"},
        {"tile_id": "b", "hash": "hb_new"},
        {"tile_id": "a", "hash": "ha"},
    ]
    r1 = _run_bin(s0_bin, json.dumps({"op": "change_mask", "prev_tiles": prev, "curr_tiles": curr}))
    r2 = _run_bin(
        s0_bin,
        json.dumps(
            {
                "op": "change_mask",
                "prev_tiles": list(reversed(prev)),
                "curr_tiles": list(reversed(curr)),
            }
        ),
    )
    assert r1.returncode == 0 and r2.returncode == 0
    assert json.loads(r1.stdout) == json.loads(r2.stdout)


def test_change_mask_malformed_input_fails_closed(s0_bin: Path) -> None:
    bad_payloads = [
        "{not json",
        json.dumps({"op": "change_mask", "prev_tiles": "not_a_list"}),
        json.dumps({"op": "change_mask"}),
    ]
    for payload in bad_payloads:
        proc = _run_bin(s0_bin, payload)
        assert proc.returncode != 0
        resp = json.loads(proc.stdout)
        assert resp["ok"] is False
        assert resp["backend"] == "blood_s0"
        assert resp["error_code"] == "INVALID_JSON"
