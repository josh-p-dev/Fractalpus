"""Parity and hardening checks for pure-Blood `fractalpus-native/wire_mesh`."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
WIRE_MESH_DIR = REPO_ROOT / "fractalpus-native" / "wire_mesh"

CORE_MODULES = (
    "main",
    "fwp3_codec",
    "quorum_policy",
    "capability_ledger",
    "topology_modality_router",
)

INVENTED_CAP_RE = re.compile(
    r"\b(?:HARD_CAP_\w*|MAX_WORKERS|MAX_TABS|clamp_\w*_concurrency)\b"
)


def _find_blood() -> str | None:
    found = shutil.which("blood")
    if found:
        return found
    local_app_data = Path.home() / "AppData" / "Local" / "Programs" / "Blood" / "bin" / "blood.exe"
    if local_app_data.is_file():
        return str(local_app_data)
    return None


def test_wire_mesh_package_and_modules_present() -> None:
    assert (WIRE_MESH_DIR / "package.blood").is_file()
    for mod in CORE_MODULES:
        src = WIRE_MESH_DIR / f"{mod}.blood"
        tst = WIRE_MESH_DIR / f"{mod}_tests.blood"
        assert src.is_file(), f"missing source module: {src}"
        assert tst.is_file(), f"missing test module: {tst}"


def test_wire_mesh_blood_test_syntax_clean() -> None:
    test_files = sorted(WIRE_MESH_DIR.glob("*_tests.blood"))
    assert len(test_files) >= len(CORE_MODULES)

    total_test_blocks = 0
    for path in test_files:
        text = path.read_text(encoding="utf-8")
        assert "#[test]" not in text, f"Rust #[test] attribute forbidden in {path.name}"
        assert "@test" not in text, f"@test decorator forbidden in {path.name}"
        blocks = re.findall(r'^\s*test\s+"[^"]+"\s*\{', text, flags=re.MULTILINE)
        assert blocks, f"expected at least one Blood test block in {path.name}"
        total_test_blocks += len(blocks)

    assert total_test_blocks >= 25


def test_wire_mesh_has_no_invented_caps() -> None:
    for path in sorted(WIRE_MESH_DIR.glob("*.blood")):
        text = path.read_text(encoding="utf-8")
        hits = INVENTED_CAP_RE.findall(text)
        assert not hits, f"INVENTED_CAP found in {path.name}: {hits}"


def test_wire_mesh_test_to_source_ratio_healthy() -> None:
    src_bytes = sum(
        p.stat().st_size
        for p in WIRE_MESH_DIR.glob("*.blood")
        if not p.name.endswith("_tests.blood") and p.name != "package.blood"
    )
    test_bytes = sum(p.stat().st_size for p in WIRE_MESH_DIR.glob("*_tests.blood"))
    assert src_bytes > 0
    assert test_bytes > 0
    assert (test_bytes / src_bytes) >= 0.40


def test_wire_mesh_fwp3_codec_edge_cases_covered() -> None:
    codec_tests = (WIRE_MESH_DIR / "fwp3_codec_tests.blood").read_text(encoding="utf-8")
    for expected in (
        "roundtrip without payload",
        "roundtrip with json payload",
        "rejects damaged frames",
        "duplicate json keys",
        "zero width steganography",
        "policy evasion phrases",
        "opaque base64 and hex blobs",
    ):
        assert expected in codec_tests, f"missing fwp3 edge case test: {expected}"


def test_wire_mesh_blood_test_suite_passes() -> None:
    blood = _find_blood()
    if blood is None:
        pytest.skip("blood compiler not available on PATH")
    proc = subprocess.run(
        [blood, "test"],
        cwd=str(WIRE_MESH_DIR),
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert proc.returncode == 0, (
        f"blood test failed (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
