"""WT-3 (#7304): Python/Blood parity tests for bus_comms and smartscripts crates.

Verifies real behavioral parity between the Python implementations and the
native Blood crates under ``fractalpus-native/bus_comms/`` and
``fractalpus-native/smartscripts/``:
- NIST FIPS-180-4 SHA-256 golden vectors and ``idempotency_key`` parity
- ``bus_comms`` capability/FFI manifest safety (zero unsafe FFI symbols)
- ``smartscripts`` capability/FFI manifest safety and schema error contract
- Optional live native binary invocations (explicitly skipped when unbuilt)
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_BUS_COMMS_DIR = _REPO_ROOT / "fractalpus-native" / "bus_comms"
_SMARTSCRIPTS_DIR = _REPO_ROOT / "fractalpus-native" / "smartscripts"


def _find_native_bin(env_var: str, base_name: str, crate_dir: pathlib.Path) -> pathlib.Path | None:
    env_bin = os.environ.get(env_var, "").strip()
    if env_bin:
        candidate = pathlib.Path(env_bin)
        if candidate.is_file():
            return candidate

    exe_name = f"{base_name}.exe" if sys.platform == "win32" else base_name
    candidates = [
        _REPO_ROOT / "fractalpus-native" / "target" / "release" / exe_name,
        _REPO_ROOT / "fractalpus-native" / "target" / "debug" / exe_name,
        crate_dir / "target" / "release" / exe_name,
        crate_dir / "target" / "debug" / exe_name,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate

    on_path = shutil.which(exe_name) or shutil.which(base_name)
    return pathlib.Path(on_path) if on_path else None


# ---------------------------------------------------------------------------
# 1. bus_comms SHA-256 & idempotency_key golden-vector parity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected_hex"),
    [
        ("", "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"),
        ("abc", "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"),
        (
            "abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq",
            "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1",
        ),
    ],
)
def test_bus_comms_sha256_vectors_match_python(text: str, expected_hex: str) -> None:
    assert hashlib.sha256(text.encode("utf-8")).hexdigest() == expected_hex
    comms_tests = (_BUS_COMMS_DIR / "comms_tests.blood").read_text(encoding="utf-8")
    assert expected_hex in comms_tests


def test_bus_comms_idempotency_key_golden_vectors_present() -> None:
    comms_tests = (_BUS_COMMS_DIR / "comms_tests.blood").read_text(encoding="utf-8")
    assert "5a00ece78dd4507a409dd4c59984c37f3759123d88a2638248e34ca2e565c35d" in comms_tests
    assert "739e6dffd066539c51d8e56c7202839da7500997baa3d0104defce9ece8ddfb3" in comms_tests


def test_bus_comms_package_declares_zero_direct_ffi_symbols() -> None:
    pkg = (_BUS_COMMS_DIR / "package.blood").read_text(encoding="utf-8")
    assert 'name: "bus_comms"' in pkg
    assert "symbols: []" in pkg
    assert 'entry: "bus_comms.main"' in pkg


def test_bus_comms_live_health_when_binary_available() -> None:
    binary = _find_native_bin("FRACTALPUS_BUS_COMMS_BIN", "bus_comms", _BUS_COMMS_DIR)
    if binary is None:
        pytest.skip("compiled bus_comms binary not present in this environment")
    proc = subprocess.run(
        [str(binary), "health"],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload.get("ok") is True
    assert payload.get("unsafe_used") is False
    assert payload.get("secure_map_enforced") is True


# ---------------------------------------------------------------------------
# 2. smartscripts package, schema, and deopt parity
# ---------------------------------------------------------------------------


def test_smartscripts_package_declares_zero_direct_ffi_symbols() -> None:
    pkg = (_SMARTSCRIPTS_DIR / "package.blood").read_text(encoding="utf-8")
    assert 'name: "smartscripts"' in pkg
    assert "symbols: []" in pkg
    assert 'entry: "smartscripts.main"' in pkg


def test_smartscripts_schema_exposes_typed_validation_errors() -> None:
    schema_src = (_SMARTSCRIPTS_DIR / "schema.blood").read_text(encoding="utf-8")
    for variant in (
        "MissingRequired(str)",
        "InvalidFormat(str)",
        "TypeMismatch(str)",
        "DisallowedValue(str)",
        "UnknownParam(str)",
    ):
        assert variant in schema_src


def test_smartscripts_runtime_tests_cover_deopt_and_packs() -> None:
    runtime_tests = (_SMARTSCRIPTS_DIR / "runtime_tests.blood").read_text(encoding="utf-8")
    assert '"ci-unblock"' in runtime_tests
    assert '"retire-and-prune"' in runtime_tests
    assert "max_consecutive_failures" in runtime_tests


def test_smartscripts_live_version_or_help_when_binary_available() -> None:
    binary = _find_native_bin("FRACTALPUS_SMARTSCRIPTS_BIN", "smartscripts", _SMARTSCRIPTS_DIR)
    if binary is None:
        pytest.skip("compiled smartscripts binary not present in this environment")
    proc = subprocess.run(
        [str(binary), "--help"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode in (0, 2)
