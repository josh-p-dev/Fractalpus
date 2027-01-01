"""Unit verification tests for the macOS Ghost Hands live backend (#8417 CX-1).

Verification scope:
- ``VERIFICATION_LEVEL = "unit_verified"`` — static and structural checks run
  without macOS hardware.
- Hardware ``live_verified`` proof must run on macOS hardware / ``macos-latest``.
"""

from __future__ import annotations

import re
from pathlib import Path

VERIFICATION_LEVEL = "unit_verified"

REPO_ROOT = Path(__file__).resolve().parent.parent
CARGO_TOML_PATH = REPO_ROOT / "crates" / "fractalpus-ghost-hands" / "Cargo.toml"
MACOS_LIVE_RS_PATH = (
    REPO_ROOT / "crates" / "fractalpus-ghost-hands" / "src" / "platform" / "macos_live.rs"
)


def _extract_toml_section(text: str, header: str) -> str:
    """Return the body of a TOML table section up to the next table header."""
    pattern = re.compile(rf"^{re.escape(header)}\s*$", re.MULTILINE)
    match = pattern.search(text)
    if not match:
        return ""
    start = match.end()
    next_header = re.search(r"^\[", text[start:], re.MULTILINE)
    end = start + next_header.start() if next_header else len(text)
    return text[start:end]


def _code_lines_only(rust_source: str) -> str:
    """Return Rust source with line comments (``//`` and ``//!``/``///``) removed."""
    return "\n".join(
        line for line in rust_source.splitlines() if not line.lstrip().startswith("//")
    )


def test_cargo_toml_gates_macos_deps_and_keeps_windows_default() -> None:
    text = CARGO_TOML_PATH.read_text(encoding="utf-8")

    macos_section = _extract_toml_section(
        text, '[target.\'cfg(target_os = "macos")\'.dependencies]'
    )
    assert macos_section, "Missing [target.'cfg(target_os = \"macos\")'.dependencies] section"
    for crate in ("core-foundation", "core-graphics", "accessibility-sys", "screencapturekit"):
        crate_lines = [
            line.strip()
            for line in macos_section.splitlines()
            if line.strip().startswith(f"{crate} ")
        ]
        assert crate_lines, f"Missing macOS dependency: {crate}"
        assert "optional = true" in crate_lines[0], f"{crate} must be optional = true"

    features_section = _extract_toml_section(text, "[features]")
    assert features_section, "Missing [features] section"
    assert 'default = ["windows_live"]' in features_section
    assert "macos_live = [" in features_section
    for dep in (
        '"dep:core-foundation"',
        '"dep:core-graphics"',
        '"dep:accessibility-sys"',
        '"dep:screencapturekit"',
    ):
        assert dep in features_section, f"macos_live feature missing {dep}"


def test_macos_live_declares_required_native_stack() -> None:
    source = MACOS_LIVE_RS_PATH.read_text(encoding="utf-8")

    # ScreenCaptureKit perception symbols
    for symbol in (
        "SCShareableContent",
        "SCContentFilter",
        "SCStreamConfiguration",
        "SCScreenshotManager",
    ):
        assert symbol in source, f"Missing ScreenCaptureKit symbol: {symbol}"

    # Read-only AXUIElement symbols and attribute keys
    for symbol in (
        "AXUIElementCreateApplication",
        "AXUIElementCopyAttributeValue",
        '"AXChildren"',
        '"AXRole"',
        '"AXTitle"',
        '"AXPosition"',
        '"AXSize"',
    ):
        assert symbol in source, f"Missing read-only AX symbol/key: {symbol}"

    # Hardware-only CGEvent actuation
    for symbol in (
        "CGEventPost",
        "CGEventTapLocation::HID",
        "CGEventKeyboardSetUnicodeString",
    ):
        assert symbol in source, f"Missing CGEvent actuation symbol: {symbol}"

    # <50ms CGEventTapCreate human-yield latch
    for symbol in (
        "CGEventTapCreate",
        "HUMAN_YIELD_BUDGET_MS: u64 = 50",
        "HumanYieldLatch",
    ):
        assert symbol in source, f"Missing human-yield symbol: {symbol}"

    # TCC preflight diagnostics
    for symbol in (
        "CGPreflightScreenCaptureAccess",
        "AXIsProcessTrusted",
        "System Settings -> Privacy & Security",
    ):
        assert symbol in source, f"Missing TCC preflight symbol: {symbol}"

    # Non-blank entropy validation
    for symbol in ("shannon_entropy_bytes", "validate_captured_frame"):
        assert symbol in source, f"Missing frame entropy validation symbol: {symbol}"


def test_macos_live_canon_law_1_zero_bypass_hits() -> None:
    code = _code_lines_only(MACOS_LIVE_RS_PATH.read_text(encoding="utf-8"))
    forbidden_tokens = (
        "AXUIElementPerformAction",
        "AXUIElementSetAttributeValue",
        "osascript",
        "System Events",
        "WM_SETTEXT",
        "bpy",
        "fluidsynth",
    )
    hits = [token for token in forbidden_tokens if token in code]
    assert not hits, f"Canon Law 1 bypass tokens found in macos_live.rs code: {hits}"


def test_honesty_label_distinguishes_unit_vs_live() -> None:
    assert VERIFICATION_LEVEL == "unit_verified"
    docstring = __doc__ or ""
    assert "live_verified" in docstring
    assert "macos-latest" in docstring
