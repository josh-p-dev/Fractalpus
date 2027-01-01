"""WH-2 (#7224) parity and hardening tests for Blood S0 crates.

Covers:
1. Crate presence and Blood test syntax law (no @test / #[test], pub fn test_*() -> u8).
2. Pure-Python FNV-1a 64-bit reference parity against crate constants and optional CLI parity.
3. Hard hygiene invariants (zero std.Unsafe, zero machine-local paths, zero invented caps).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"
CRATES = ("world_state_delta_s0", "dirty_tile_s0", "surface_id_s0")

FNV1A_64_OFFSET_BASIS = 0xCBF29CE484222325
FNV1A_64_PRIME = 0x100000001B3
FNV1A_64_MASK = (1 << 64) - 1

CANONICAL_FNV1A_VECTORS: dict[str, str] = {
    "": "cbf29ce484222325",
    "a": "af63dc4c8601ec8c",
    "foobar": "85944171f73967e8",
}

FORBIDDEN_TEST_ATTR_RE = re.compile(r"^\s*(?:@test|#\[test\])\b", re.MULTILINE)
PUB_TEST_FN_RE = re.compile(r"\bpub\s+fn\s+(test_[A-Za-z0-9_]+)\s*\(\s*\)\s*->\s*u8\b")
INVENTED_CAP_RE = re.compile(r"\b(?:HARD_CAP_[A-Z0-9_]*|MAX_WORKERS|MAX_TABS)\b")
MACHINE_LOCAL_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\\\Users\\\\|/Users/[A-Za-z0-9._-]+/|/home/[A-Za-z0-9._-]+/)"
)


def fnv1a_64_hex(data: str) -> str:
    """Pure-Python canonical 64-bit FNV-1a lowercase hex digest."""
    value = FNV1A_64_OFFSET_BASIS
    for byte in data.encode("utf-8"):
        value ^= byte
        value = (value * FNV1A_64_PRIME) & FNV1A_64_MASK
    return f"{value:016x}"


def _find_native_binary(crate: str) -> Path | None:
    crate_dir = NATIVE_ROOT / crate
    candidates = [
        crate_dir / "target" / "release" / crate,
        crate_dir / "target" / "release" / f"{crate}.exe",
        crate_dir / "target" / "debug" / crate,
        crate_dir / "target" / "debug" / f"{crate}.exe",
        crate_dir / "build" / crate,
        crate_dir / "build" / f"{crate}.exe",
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


@pytest.mark.parametrize("crate", CRATES)
def test_crate_presence_and_layout(crate: str) -> None:
    crate_dir = NATIVE_ROOT / crate
    src_dir = crate_dir / "src"
    tests_dir = crate_dir / "tests"

    assert crate_dir.is_dir(), f"Missing crate directory: {crate_dir}"
    assert src_dir.is_dir(), f"Missing src/ directory: {src_dir}"
    assert list(src_dir.glob("*.blood")), f"No *.blood files in {src_dir}"
    assert tests_dir.is_dir(), f"Missing tests/ directory: {tests_dir}"
    assert list(tests_dir.glob("*.blood")), f"No test *.blood files in {tests_dir}"


@pytest.mark.parametrize("crate", CRATES)
def test_blood_test_syntax_law(crate: str) -> None:
    tests_dir = NATIVE_ROOT / crate / "tests"
    test_files = sorted(tests_dir.glob("*.blood"))
    assert test_files

    found_pub_tests: list[str] = []
    for path in test_files:
        text = path.read_text(encoding="utf-8")
        assert not FORBIDDEN_TEST_ATTR_RE.search(text), (
            f"Forbidden @test or #[test] syntax found in {path.relative_to(REPO_ROOT)}"
        )
        found_pub_tests.extend(PUB_TEST_FN_RE.findall(text))

    assert found_pub_tests, (
        f"Expected at least one `pub fn test_*() -> u8` in {tests_dir.relative_to(REPO_ROOT)}"
    )


@pytest.mark.parametrize(("sample", "expected"), CANONICAL_FNV1A_VECTORS.items())
def test_python_fnv1a_64_canonical_vectors(sample: str, expected: str) -> None:
    assert fnv1a_64_hex(sample) == expected


def test_blood_fnv1a_64_constants_match_python_reference() -> None:
    delta_src = (NATIVE_ROOT / "world_state_delta_s0" / "src" / "delta_engine.blood").read_text(
        encoding="utf-8"
    )
    surface_src = (NATIVE_ROOT / "surface_id_s0" / "src" / "main.blood").read_text(
        encoding="utf-8"
    )

    assert f"0x{FNV1A_64_OFFSET_BASIS:x}u64" in delta_src.lower()
    assert f"0x{FNV1A_64_PRIME:x}u64" in delta_src.lower()
    assert f"{FNV1A_64_OFFSET_BASIS}u64" in surface_src
    assert f"{FNV1A_64_PRIME}u64" in surface_src


@pytest.mark.parametrize("crate", CRATES)
def test_cli_json_parity_when_binary_available(crate: str) -> None:
    binary = _find_native_binary(crate)
    blood_cli = shutil.which("blood")
    if binary is None:
        reason = (
            f"Native binary for {crate} not built"
            + (" and `blood` CLI not on PATH" if blood_cli is None else "")
        )
        pytest.skip(reason)

    version_proc = subprocess.run(
        [str(binary), "--version"],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert version_proc.returncode == 0
    assert version_proc.stdout.strip()

    for payload in (
        json.dumps({"op": "self_test"}),
        "{not-valid-json",
        json.dumps({"op": "__wh2_unknown_op__"}),
    ):
        proc = subprocess.run(
            [str(binary)],
            input=payload,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert proc.stdout.strip()
        receipt = json.loads(proc.stdout.strip().splitlines()[-1])
        if payload == json.dumps({"op": "self_test"}):
            assert proc.returncode == 0
            assert receipt.get("ok") is True
        else:
            assert receipt.get("ok") is False


@pytest.mark.parametrize("crate", CRATES)
def test_zero_std_unsafe_in_src(crate: str) -> None:
    src_dir = NATIVE_ROOT / crate / "src"
    for path in sorted(src_dir.glob("*.blood")):
        code_lines = [
            line.split("//", 1)[0] for line in path.read_text(encoding="utf-8").splitlines()
        ]
        assert "std.Unsafe" not in "\n".join(code_lines), (
            f"Forbidden std.Unsafe reference in {path.relative_to(REPO_ROOT)}"
        )


@pytest.mark.parametrize("crate", CRATES)
def test_zero_machine_local_paths_or_invented_caps(crate: str) -> None:
    crate_dir = NATIVE_ROOT / crate
    for path in sorted(crate_dir.rglob("*.blood")):
        text = path.read_text(encoding="utf-8")
        assert not MACHINE_LOCAL_PATH_RE.search(text), (
            f"Machine-local path found in {path.relative_to(REPO_ROOT)}"
        )
        assert not INVENTED_CAP_RE.search(text), (
            f"Invented concurrency cap found in {path.relative_to(REPO_ROOT)}"
        )
