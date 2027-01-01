"""Verification tests for the Rust pixel-level privacy capture shield (#8439)."""

from __future__ import annotations

import pathlib
import re
import subprocess

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
CRATE_DIR = REPO_ROOT / "crates" / "fractalpus-ghost-hands"
SHIELD_RS = CRATE_DIR / "src" / "privacy_shield.rs"
LIB_RS = CRATE_DIR / "src" / "lib.rs"


def test_lib_exports_privacy_shield_module() -> None:
    lib_text = LIB_RS.read_text(encoding="utf-8")
    assert "pub mod privacy_shield;" in lib_text


def test_privacy_shield_source_invariants() -> None:
    src = SHIELD_RS.read_text(encoding="utf-8")
    assert "[REDACTED_PASSWORD]" in src
    assert "[0x00, 0x00, 0x00, 0xFF]" in src
    assert "pub struct PrivacyMaskReceipt" in src
    assert "solid_blackout_only" in src
    assert "AXSecureTextField" in src
    # Ensure no blur/gaussian filter implementation exists (comment mention is ok).
    code_only = "\n".join(
        line for line in src.splitlines() if not line.lstrip().startswith("//")
    )
    assert "gaussian" not in code_only.lower()
    assert "blur(" not in code_only.lower()


def test_cargo_test_privacy_shield_passes() -> None:
    proc = subprocess.run(
        ["cargo", "test", "--lib", "privacy_shield"],
        cwd=CRATE_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"cargo test failed:\n{proc.stdout}\n{proc.stderr}"
    match = re.search(r"test result: ok\. (\d+) passed; 0 failed", proc.stdout)
    assert match is not None, f"missing cargo test summary:\n{proc.stdout}"
    passed = int(match.group(1))
    assert passed >= 6, f"expected >= 6 privacy_shield tests, got {passed}"
