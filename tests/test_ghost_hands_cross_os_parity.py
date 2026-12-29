"""Cross-OS parity verification for fractalpus-ghost-hands platform backends."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CRATE_MANIFEST = REPO_ROOT / "crates" / "fractalpus-ghost-hands" / "Cargo.toml"
PLATFORM_DIR = REPO_ROOT / "crates" / "fractalpus-ghost-hands" / "src" / "platform"

_LEGACY_TOKEN = "C" + "U" + "L"
_LEGACY_PREFIX = "cu" + "l_"
_NOT_IMPL_MARKER = "NOT_IMPLEMENTED" + "_ON_OS"
_LEGACY_WORD_RE = re.compile(rf"\b{_LEGACY_TOKEN}\b")
_LEGACY_PREFIX_RE = re.compile(rf"\b{_LEGACY_PREFIX}")

_EXPECTED_OSES = {"Windows", "MacOs", "Linux"}
_STACK_FIELDS = (
    "actuation_stack",
    "accessibility_stack",
    "capture_stack",
    "isolation_stack",
    "required_permissions",
)
_CAPABILITY_KEYS = (
    "window_enumeration",
    "accessibility_tree",
    "frame_capture",
    "pointer_actuation",
    "keyboard_actuation",
)
_UNAVAILABLE_DISPLAY_VALUES = {"", "none", "unavailable", "unknown", "missing"}
_JSON_PREFIX = "CROSS_OS_DESCRIPTORS_JSON="
_PLATFORM_FILES = (
    "backend.rs",
    "windows_backend.rs",
    "macos.rs",
    "linux.rs",
    "mod.rs",
    "parity_tests.rs",
)
_SCANNED_PLATFORM_FILES = (
    "backend.rs",
    "windows_backend.rs",
    "macos.rs",
    "linux.rs",
    "parity_tests.rs",
)


def _assert_non_empty_str_list(value: Any, *, field: str, os_name: str) -> None:
    assert isinstance(value, list) and len(value) > 0, (
        f"{os_name}: expected non-empty list for {field}, got {value!r}"
    )
    for item in value:
        assert isinstance(item, str) and item.strip(), (
            f"{os_name}: expected non-empty string item in {field}, got {item!r}"
        )


def _assert_zero_forbidden_tokens(text: str, *, label: str) -> None:
    assert _NOT_IMPL_MARKER not in text, f"{label}: contains forbidden marker"
    assert _LEGACY_WORD_RE.search(text) is None, f"{label}: contains forbidden token"
    assert _LEGACY_PREFIX_RE.search(text) is None, f"{label}: contains forbidden prefix"


@pytest.fixture(scope="module")
def rust_descriptors_payload() -> tuple[str, list[dict[str, Any]]]:
    """Execute Rust parity_tests once per module and return raw + parsed JSON."""
    if shutil.which("cargo") is None:
        pytest.skip("cargo not available on PATH")

    proc = subprocess.run(
        [
            "cargo",
            "test",
            "--manifest-path",
            str(CRATE_MANIFEST),
            "--lib",
            "platform::parity_tests",
            "--",
            "--nocapture",
            "--test-threads=1",
        ],
        timeout=300,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"cargo test failed (exit {proc.returncode})\n"
        f"--- STDOUT ---\n{proc.stdout}\n"
        f"--- STDERR ---\n{proc.stderr}"
    )

    raw_json_str: str | None = None
    for line in proc.stdout.splitlines():
        if _JSON_PREFIX in line:
            raw_json_str = line.split(_JSON_PREFIX, 1)[1].strip()
            break

    assert raw_json_str is not None, (
        f"Missing {_JSON_PREFIX} line in cargo test stdout:\n{proc.stdout}"
    )
    parsed = json.loads(raw_json_str)
    return raw_json_str, parsed


def test_live_rust_cross_os_descriptors_schema_and_stacks(
    rust_descriptors_payload: tuple[str, list[dict[str, Any]]],
) -> None:
    """Verify descriptor schema, stack declarations, and unimplemented honesty."""
    _, descriptors = rust_descriptors_payload
    assert isinstance(descriptors, list) and len(descriptors) == 3, (
        f"Expected exactly 3 OS descriptors, got {descriptors!r}"
    )

    os_names = {entry["os"] for entry in descriptors}
    assert os_names == _EXPECTED_OSES, (
        f"Expected OS set {_EXPECTED_OSES}, got {os_names}"
    )

    for entry in descriptors:
        os_name = entry["os"]
        assert entry["schema_version"] == "1.0"
        assert entry["fail_closed"] is True
        assert isinstance(entry["implemented"], bool)

        for field in _STACK_FIELDS:
            _assert_non_empty_str_list(entry[field], field=field, os_name=os_name)

        probe = entry["probe"]
        if entry["implemented"] is False:
            assert probe["ok"] is False, (
                f"{os_name}: unimplemented backend must report probe.ok is False"
            )
            for cap_key in _CAPABILITY_KEYS:
                assert probe[cap_key]["available"] is False, (
                    f"{os_name}: unimplemented capability {cap_key} must be unavailable"
                )


def test_live_rust_cross_os_probe_honesty_invariants(
    rust_descriptors_payload: tuple[str, list[dict[str, Any]]],
) -> None:
    """Verify native-host, foreign-host, and fail-closed probe invariants."""
    _, descriptors = rust_descriptors_payload

    for entry in descriptors:
        os_name = entry["os"]
        probe = entry["probe"]
        permissions = probe["permissions"]

        is_native = probe["os"] == probe["host_os"]
        assert probe["is_native_host"] is is_native, (
            f"{os_name}: is_native_host mismatch with os={probe['os']} host_os={probe['host_os']}"
        )

        if not is_native:
            assert probe["is_native_host"] is False
            assert probe["ok"] is False, (
                f"{os_name}: foreign host probe must report ok is False"
            )
            for cap_key in _CAPABILITY_KEYS:
                cap = probe[cap_key]
                assert cap["available"] is False, (
                    f"{os_name}: foreign host capability {cap_key} must be unavailable"
                )
                reason = cap.get("reason")
                assert isinstance(reason, str) and reason.strip(), (
                    f"{os_name}: foreign host capability {cap_key} must include a non-empty reason"
                )
            for perm in permissions:
                assert perm["state"] != "Granted", (
                    f"{os_name}: foreign host permission must not be Granted: {perm!r}"
                )
                remediation = perm.get("remediation")
                assert isinstance(remediation, str) and remediation.strip(), (
                    f"{os_name}: foreign host permission must include non-empty remediation: {perm!r}"
                )

        if probe["ok"] is True:
            for perm in permissions:
                assert perm["state"] == "Granted", (
                    f"{os_name}: ok=True requires all permissions Granted, got {perm!r}"
                )
            for cap_key in _CAPABILITY_KEYS:
                assert probe[cap_key]["available"] is True, (
                    f"{os_name}: ok=True requires {cap_key} available"
                )
            display_server = probe.get("display_server")
            assert isinstance(display_server, str), (
                f"{os_name}: ok=True requires string display_server, got {display_server!r}"
            )
            assert display_server.strip().lower() not in _UNAVAILABLE_DISPLAY_VALUES, (
                f"{os_name}: ok=True requires active display_server, got {display_server!r}"
            )


def test_live_rust_descriptors_zero_forbidden_tokens(
    rust_descriptors_payload: tuple[str, list[dict[str, Any]]],
) -> None:
    """Verify the raw Rust JSON payload contains no forbidden legacy markers."""
    raw_json_str, _ = rust_descriptors_payload
    _assert_zero_forbidden_tokens(raw_json_str, label="rust_descriptors_json")


def test_platform_sources_exist_and_implement_trait() -> None:
    """Verify all platform source files exist and implement PlatformBackend."""
    for filename in _PLATFORM_FILES:
        path = PLATFORM_DIR / filename
        assert path.is_file(), f"Missing platform source file: {path}"

    trait_impls = (
        ("windows_backend.rs", "impl PlatformBackend for WindowsPlatformBackend"),
        ("macos.rs", "impl PlatformBackend for MacOsPlatformBackend"),
        ("linux.rs", "impl PlatformBackend for LinuxPlatformBackend"),
    )
    for filename, marker in trait_impls:
        text = (PLATFORM_DIR / filename).read_text(encoding="utf-8")
        assert marker in text, f"{filename}: missing '{marker}'"

    macos_text = (PLATFORM_DIR / "macos.rs").read_text(encoding="utf-8")
    assert '#[cfg(target_os = "macos")]' in macos_text, (
        'macos.rs: missing #[cfg(target_os = "macos")]'
    )
    assert "AXIsProcessTrusted" in macos_text, "macos.rs: missing AXIsProcessTrusted"
    assert "CGEvent" in macos_text, "macos.rs: missing CGEvent"

    linux_text = (PLATFORM_DIR / "linux.rs").read_text(encoding="utf-8")
    assert '#[cfg(target_os = "linux")]' in linux_text, (
        'linux.rs: missing #[cfg(target_os = "linux")]'
    )
    assert "WAYLAND_DISPLAY" in linux_text, "linux.rs: missing WAYLAND_DISPLAY"
    assert "AT-SPI2" in linux_text, "linux.rs: missing AT-SPI2"

    manifest_text = CRATE_MANIFEST.read_text(encoding="utf-8")
    assert "[features]" in manifest_text, "Cargo.toml: missing [features]"
    features_section = manifest_text.split("[features]", 1)[1].split("\n[", 1)[0]
    assert 'default = ["windows_live"]' in features_section, (
        'Cargo.toml: missing default = ["windows_live"] under [features]'
    )
    assert "[target.'cfg(windows)'.dependencies]" in manifest_text, (
        "Cargo.toml: missing [target.'cfg(windows)'.dependencies]"
    )


def test_platform_sources_zero_legacy_naming_and_not_implemented() -> None:
    """Verify non-test platform Rust production sources contain no forbidden legacy markers."""
    for filename in _SCANNED_PLATFORM_FILES:
        path = PLATFORM_DIR / filename
        text = path.read_text(encoding="utf-8")
        prod_text = text.split("#[cfg(test)]", 1)[0]
        _assert_zero_forbidden_tokens(prod_text, label=filename)
