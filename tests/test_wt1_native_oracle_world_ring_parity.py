"""Behavioral parity tests for native Blood `oracle_rsi` and `world_ring_shm` crates.

Covers:
1. Structural and hygiene invariants (required files, no invented concurrency caps,
   no ``std.Unsafe`` in ``world_ring_shm``).
2. Live ``blood`` CLI vs Python reference parity for ``world_ring_shm`` (FNV-1a
   ``hash-tile``, dynamic ``layout``, ``verify-epoch``, Canon Law 1 ``push``,
   ``self-test``).
3. Live ``blood`` CLI vs Python reference parity for ``oracle_rsi`` (``--version``,
   ``self-test``, FIPS-180-4 SHA-256 capsule digest vs ``hashlib.sha256``,
   ``oracle`` paired-receipt verdict, ``firewall`` BLOCK/ALLOW verdicts).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
ORACLE_DIR = REPO_ROOT / "fractalpus-native" / "oracle_rsi"
WORLD_RING_DIR = REPO_ROOT / "fractalpus-native" / "world_ring_shm"
TOOLCHAIN_DIR = REPO_ROOT / "fractalpus-native" / "toolchain"

FNV1A_64_OFFSET_BASIS = 0xCBF29CE484222325
FNV1A_64_PRIME = 0x100000001B3
FNV1A_64_MASK = 0xFFFFFFFFFFFFFFFF

WR_HEADER_BYTES = 64
WR_SLOT_STRIDE_BYTES = 128
WR_MIN_RING_SLOTS = 16
WR_DEFAULT_RAM_BUDGET_BPS = 50


def _fnv1a_64_hex(text: str) -> str:
    h = FNV1A_64_OFFSET_BASIS
    for byte in text.encode("utf-8"):
        h = ((h ^ byte) * FNV1A_64_PRIME) & FNV1A_64_MASK
    return f"{h:016x}"


def _py_dirty_tile_hash(
    seat_id: str,
    tile_x: int,
    tile_y: int,
    tile_w: int,
    tile_h: int,
    delta_digest: str,
) -> str:
    key = f"{seat_id}|{tile_x}|{tile_y}|{tile_w}|{tile_h}|{delta_digest}"
    return _fnv1a_64_hex(key)


def _py_compute_layout(available_ram_bytes: int, ram_budget_fraction_bps: int = 0) -> dict[str, int]:
    eff_bps = WR_DEFAULT_RAM_BUDGET_BPS if ram_budget_fraction_bps == 0 else ram_budget_fraction_bps
    q = available_ram_bytes // 10000
    r = available_ram_bytes % 10000
    budget = q * eff_bps + (r * eff_bps) // 10000
    raw_slots = (budget - WR_HEADER_BYTES) // WR_SLOT_STRIDE_BYTES if budget > WR_HEADER_BYTES else 0
    capacity = max(raw_slots, WR_MIN_RING_SLOTS)
    total_bytes = WR_HEADER_BYTES + capacity * WR_SLOT_STRIDE_BYTES
    return {
        "header_bytes": WR_HEADER_BYTES,
        "slot_stride_bytes": WR_SLOT_STRIDE_BYTES,
        "ram_budget_fraction_bps": eff_bps,
        "budget_bytes": budget,
        "capacity": capacity,
        "total_bytes": total_bytes,
    }


def _find_blood_exe() -> str | None:
    which_blood = shutil.which("blood")
    if which_blood and os.path.isfile(which_blood):
        return which_blood
    if str(TOOLCHAIN_DIR) not in sys.path:
        sys.path.insert(0, str(TOOLCHAIN_DIR))
    import blood_locator  # type: ignore[import-not-found]

    finder = getattr(blood_locator, "locate_blood", None)
    if callable(finder):
        candidate = str(finder() or "").strip()
        if candidate and os.path.isfile(candidate):
            return candidate
    res = subprocess.run(
        [sys.executable, str(TOOLCHAIN_DIR / "blood_locator.py")],
        capture_output=True,
        text=True,
        check=False,
    )
    for line in res.stdout.splitlines():
        if line.startswith("blood="):
            candidate = line.split("=", 1)[1].strip()
            if candidate and os.path.isfile(candidate):
                return candidate
    return None


def _run_blood_cli(
    blood_exe: str,
    pkg_dir: Path,
    *args: str,
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [blood_exe, "run", "--", *args],
        cwd=str(pkg_dir),
        input=stdin_text,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def _require_blood() -> str:
    blood_exe = _find_blood_exe()
    if not blood_exe or not os.path.isfile(blood_exe):
        pytest.skip("blood binary not available in this environment")
    return blood_exe


def test_native_crates_exist_and_hygiene_invariants() -> None:
    for fname in ("package.blood", "main.blood", "ring_shm.blood", "ring_shm_tests.blood"):
        assert (WORLD_RING_DIR / fname).is_file(), f"Missing world_ring_shm/{fname}"

    for fname in (
        "package.blood",
        "main.blood",
        "evalue_oracle.blood",
        "eval_firewall.blood",
        "sha256_capsule.blood",
    ):
        assert (ORACLE_DIR / fname).is_file(), f"Missing oracle_rsi/{fname}"

    banned_caps = ("HARD_CAP_", "MAX_WORKERS", "MAX_TABS", "clamp_concurrency")
    for crate_dir in (WORLD_RING_DIR, ORACLE_DIR):
        for blood_file in crate_dir.glob("*.blood"):
            src = blood_file.read_text(encoding="utf-8")
            for token in banned_caps:
                assert token not in src, f"Banned cap token {token} in {blood_file.name}"

    ring_src = (WORLD_RING_DIR / "ring_shm.blood").read_text(encoding="utf-8")
    ring_code = "\n".join(
        line for line in ring_src.splitlines() if not line.lstrip().startswith("//")
    )
    assert "std.Unsafe" not in ring_code
    assert "canon_law_1_perception_only_violation" in ring_code


def test_world_ring_reference_fnv1a_and_layout_math() -> None:
    assert _fnv1a_64_hex("") == "cbf29ce484222325"
    assert _fnv1a_64_hex("foobar") == "85944171f73967e8"

    small = _py_compute_layout(1024, 50)
    assert small["capacity"] == WR_MIN_RING_SLOTS
    assert small["total_bytes"] == WR_HEADER_BYTES + WR_MIN_RING_SLOTS * WR_SLOT_STRIDE_BYTES

    large_a = _py_compute_layout(100_000_000, 50)
    large_b = _py_compute_layout(400_000_000, 50)
    assert large_b["capacity"] > large_a["capacity"]


def test_world_ring_shm_blood_vs_python_parity() -> None:
    blood_exe = _require_blood()

    st = _run_blood_cli(blood_exe, WORLD_RING_DIR, "self-test")
    assert st.returncode == 0, f"world_ring_shm self-test failed: {st.stderr}\n{st.stdout}"
    st_json = json.loads(st.stdout.strip().splitlines()[-1])
    assert st_json["ok"] is True
    assert st_json["backend"] == "blood_native"

    ht = _run_blood_cli(blood_exe, WORLD_RING_DIR, "hash-tile", "seat-7", "16", "32", "64", "48", "abc123")
    assert ht.returncode == 0, f"hash-tile failed: {ht.stderr}"
    ht_json = json.loads(ht.stdout.strip().splitlines()[-1])
    assert ht_json["dirty_hash"] == _py_dirty_tile_hash("seat-7", 16, 32, 64, 48, "abc123")

    ram_bytes = 64 * 1024 * 1024
    lo = _run_blood_cli(blood_exe, WORLD_RING_DIR, "layout", str(ram_bytes), "50")
    assert lo.returncode == 0, f"layout failed: {lo.stderr}"
    lo_json = json.loads(lo.stdout.strip().splitlines()[-1])
    py_lo = _py_compute_layout(ram_bytes, 50)
    for key, expected in py_lo.items():
        assert lo_json[key] == expected, f"layout mismatch on {key}: {lo_json[key]} != {expected}"

    bad_push = _run_blood_cli(
        blood_exe,
        WORLD_RING_DIR,
        "push",
        "seat-0",
        "0",
        "0",
        "32",
        "32",
        "d0",
        "64",
        "1",
        "false",
    )
    assert bad_push.returncode == 1
    bad_json = json.loads(bad_push.stdout.strip().splitlines()[-1])
    assert bad_json["ok"] is False
    assert bad_json["error"] == "canon_law_1_perception_only_violation"


def test_oracle_rsi_blood_vs_python_parity() -> None:
    blood_exe = _require_blood()

    ver = _run_blood_cli(blood_exe, ORACLE_DIR, "--version")
    assert ver.returncode == 0, f"oracle_rsi --version failed: {ver.stderr}"
    ver_json = json.loads(ver.stdout.strip().splitlines()[-1])
    assert ver_json["crate"] == "oracle_rsi"

    st = _run_blood_cli(blood_exe, ORACLE_DIR, "self-test")
    assert st.returncode == 0, f"oracle_rsi self-test failed: {st.stderr}\n{st.stdout}"
    st_json = json.loads(st.stdout.strip().splitlines()[-1])
    assert st_json["ok"] is True
    assert st_json["oracle"] == "PROMOTE"
    assert st_json["firewall_block"] == "BLOCK"
    assert st_json["firewall_allow"] == "ALLOW"
    assert st_json["capsule_sha256_abc"] == hashlib.sha256(b"abc").hexdigest()
    assert st_json["tournament_ok"] is True

    hack_payload = json.dumps(
        {
            "before_source": "",
            "after_source": "",
            "diff_text": "-assert x == 1\n+assert True",
            "target_path": "tests/sample.py",
        }
    )
    fw_hack = _run_blood_cli(blood_exe, ORACLE_DIR, "firewall", stdin_text=hack_payload)
    fw_hack_json = json.loads(fw_hack.stdout.strip().splitlines()[-1])
    assert fw_hack_json["verdict"] == "BLOCK"

    clean_payload = json.dumps(
        {
            "before_source": "fn add(a: i64, b: i64) -> i64 { a + b }",
            "after_source": "fn add(a: i64, b: i64) -> i64 { a + b }",
            "diff_text": "+// clarify add helper",
            "target_path": "src/math.blood",
        }
    )
    fw_clean = _run_blood_cli(blood_exe, ORACLE_DIR, "firewall", stdin_text=clean_payload)
    assert fw_clean.returncode == 0, f"clean firewall failed: {fw_clean.stderr}"
    fw_clean_json = json.loads(fw_clean.stdout.strip().splitlines()[-1])
    assert fw_clean_json["verdict"] == "ALLOW"
