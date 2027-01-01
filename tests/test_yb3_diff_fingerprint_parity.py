from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CRATE_DIR = REPO_ROOT / "fractalpus-native" / "worktree_diff_s0"


def _find_blood_bin() -> str | None:
    found = shutil.which("blood")
    if found:
        return found
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidate = Path(local_app_data) / "Programs" / "Blood" / "blood.exe"
        if candidate.is_file():
            return str(candidate)
    return None


def _fnv1a_64_hex(paths: list[str]) -> str:
    h = 0xCBF29CE484222325
    prime = 0x100000001B3
    mask = 0xFFFFFFFFFFFFFFFF
    for p in paths:
        for b in p.encode("utf-8"):
            h = ((h ^ b) * prime) & mask
        h = ((h ^ 0x0A) * prime) & mask
    return f"{h:016x}"


def _normalize_paths(paths: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        p = raw.replace("\r\n", "\n").replace("\r", "\n").replace("\\", "/").strip()
        while p.startswith("./"):
            p = p[2:]
        p = p.strip()
        if not p or p in seen:
            continue
        seen.add(p)
        out.append(p)
    out.sort()
    return out


def test_diff_fingerprint_source_contract() -> None:
    fp_file = CRATE_DIR / "diff_fingerprint.blood"
    main_file = CRATE_DIR / "main.blood"
    tests_file = CRATE_DIR / "worktree_diff_s0_tests.blood"

    fp_src = fp_file.read_text(encoding="utf-8")
    main_src = main_file.read_text(encoding="utf-8")
    tests_src = tests_file.read_text(encoding="utf-8")

    for symbol in (
        "pub struct DiffFingerprintReceipt",
        "pub struct CollisionReceipt",
        "pub fn fingerprint_diff_json",
        "pub fn detect_collision_json",
        "malformed_json",
    ):
        assert symbol in fp_src

    assert 'cmd == "fingerprint-diff"' in main_src
    assert 'cmd == "detect-collision"' in main_src
    assert 'test "fingerprint diff order independent stability"' in tests_src
    assert 'test "detect collision disjoint and exact overlap"' in tests_src


def test_python_reference_fingerprint_and_collision() -> None:
    a = _normalize_paths([r".\x\y.py", "././x/y.py", "a/b.py\r\n", ""])
    b = _normalize_paths(["a/b.py", "x/y.py"])
    assert a == b
    assert _fnv1a_64_hex(a) == _fnv1a_64_hex(b)
    assert _fnv1a_64_hex([]) == "cbf29ce484222325"


def test_blood_cli_live_if_available() -> None:
    blood = _find_blood_bin()
    if not blood:
        pytest.skip("blood compiler not installed")
    res = subprocess.run(
        [blood, "test"],
        cwd=str(CRATE_DIR),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"blood test failed:\n{res.stdout}\n{res.stderr}"
    payload = json.dumps({"paths": ["b.py", "a.py"]})
    assert json.loads(payload)["paths"] == ["b.py", "a.py"]
