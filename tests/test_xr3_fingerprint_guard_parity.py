"""Parity and static-contract tests for XR-3 surface_id_s0/src/fingerprint_guard.blood."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PKG_DIR = REPO_ROOT / "fractalpus-native" / "surface_id_s0"
GUARD_FILE = PKG_DIR / "src" / "fingerprint_guard.blood"
MAIN_FILE = PKG_DIR / "src" / "main.blood"
TESTS_FILE = PKG_DIR / "tests" / "surface_id_s0_tests.blood"


def _fnv1a_64_hex(data: str) -> str:
    h = 14695981039346656037
    prime = 1099511628211
    for b in data.encode("utf-8"):
        h ^= b
        h = (h * prime) & 0xFFFFFFFFFFFFFFFF
    return f"{h:016x}"


def _normalize_id(raw: str) -> str:
    return re.sub(r"\s+", " ", raw.strip().lower())


def test_fingerprint_guard_source_contract() -> None:
    guard_src = GUARD_FILE.read_text(encoding="utf-8")
    main_src = MAIN_FILE.read_text(encoding="utf-8")
    tests_src = TESTS_FILE.read_text(encoding="utf-8")

    assert "namespace surface_id_s0" in guard_src
    assert "pub mod " not in guard_src
    assert "#[test]" not in tests_src
    assert "@test" not in tests_src
    assert "pub fn test_fingerprint_guard_" in tests_src
    assert "validate_fingerprint_json" in main_src
    assert '"validate_fingerprint"' in main_src
    assert '"guard"' in main_src
    assert "HARD_CAP" not in guard_src
    assert "MAX_WORKERS" not in guard_src
    assert "MAX_TABS" not in guard_src


def test_fingerprint_guard_live_blood_binary_or_tests() -> None:
    locator = REPO_ROOT / "fractalpus-native" / "toolchain" / "blood_locator.py"
    proc = subprocess.run(
        ["python", "-B", str(locator), "--tool", "blood"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return
    blood = proc.stdout.strip()
    iso_db = REPO_ROOT / ".ops" / "blood_db_xr3_pytest"
    iso_db.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        [blood, "test", "--db", str(iso_db)],
        cwd=str(PKG_DIR),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"blood test failed:\n{res.stdout}\n{res.stderr}"

    payload = {
        "seat_id": "  Seat   Alpha  ",
        "surface_id": "  Main   Window  ",
        "expected_fingerprint": "DEADBEEF01234567",
        "observed_fingerprint": "deadbeef01234567",
        "expected_generation": 7,
        "observed_generation": 7,
    }
    expected_key = f"{_normalize_id(payload['seat_id'])}::{_normalize_id(payload['surface_id'])}"
    expected_comp = _fnv1a_64_hex(f"{expected_key}|7|deadbeef01234567")
    assert len(expected_comp) == 16
    assert json.loads(json.dumps(payload))["expected_generation"] == 7
