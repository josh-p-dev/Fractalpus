"""Parity & structural hygiene tests for XG-2 (#7392) hdesk_fence.blood."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
FENCE_PATH = REPO_ROOT / "fractalpus-native" / "input_lease_arbiter" / "hdesk_fence.blood"

REQUIRED_FUNCTIONS = (
    "uninitialized_fence",
    "init_fence",
    "advance_epoch",
    "revoke_fence",
    "validate_write",
)

REQUIRED_TESTS = (
    "test_hdesk_fence_init_and_valid_write",
    "test_hdesk_fence_monotonic_epoch_advance",
    "test_hdesk_fence_rejects_mismatched_hdesk_id",
    "test_hdesk_fence_rejects_stale_epoch",
    "test_hdesk_fence_rejects_revoked_lease",
    "test_hdesk_fence_rejects_uninitialized",
)

FORBIDDEN_CAP_PATTERNS = (
    "HARD_CAP_",
    "MAX_DESKTOPS",
    "MAX_WORKERS",
    "MAX_TABS",
    "MAX_SEATS",
)


def _read_fence_source() -> str:
    assert FENCE_PATH.is_file(), f"Missing Blood module: {FENCE_PATH}"
    return FENCE_PATH.read_text(encoding="utf-8")


def test_hdesk_fence_module_exists_and_declares_api() -> None:
    src = _read_fence_source()
    assert "namespace input_lease_arbiter" in src
    for fn_name in REQUIRED_FUNCTIONS:
        assert re.search(rf"\bpub\s+fn\s+{re.escape(fn_name)}\b", src), (
            f"Missing public function: {fn_name}"
        )


def test_hdesk_fence_test_syntax_hygiene() -> None:
    src = _read_fence_source()
    assert "#[test]" not in src, "Rust #[test] attribute is forbidden in Blood"
    assert "@test" not in src, "@test attribute is forbidden in Blood"
    for test_name in REQUIRED_TESTS:
        assert re.search(rf"\bpub\s+fn\s+{re.escape(test_name)}\s*\(\s*\)\s*->\s*u8\b", src), (
            f"Missing Blood test function returning u8: {test_name}"
        )


def test_hdesk_fence_fail_closed_reasons_and_no_invented_caps() -> None:
    src = _read_fence_source()
    for reason in (
        '"uninitialized_fence"',
        '"revoked_lease"',
        '"mismatched_hdesk_id"',
        '"stale_epoch"',
    ):
        assert reason in src, f"Missing fail-closed reason literal: {reason}"
    for cap in FORBIDDEN_CAP_PATTERNS:
        assert cap not in src, f"Invented concurrency cap forbidden: {cap}"
    assert "std.Unsafe" not in src
    # No Windows drive-letter or POSIX home path literals (constructed via concat).
    win_drive = "C:" + "\\"
    unix_home = "/" + "Users" + "/"
    assert win_drive not in src
    assert unix_home not in src
