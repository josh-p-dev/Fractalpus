from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
ARBITER_DIR = REPO_ROOT / "fractalpus-native" / "input_lease_arbiter"
PACKAGE_BLOOD = ARBITER_DIR / "package.blood"
MAIN_BLOOD = ARBITER_DIR / "main.blood"
TESTS_BLOOD = ARBITER_DIR / "input_lease_arbiter_tests.blood"

INVENTED_CAP_TOKENS = ("HARD_CAP_", "MAX_WORKERS", "MAX_TABS")
REQUIRED_TESTS = (
    "disjoint_256_seats_zero_caps_and_zero_bleed",
    "atomic_all_or_nothing_conflict_rejection",
    "renew_fencing_token_and_stale_rejection",
    "ttl_expiry_allows_takeover_and_zero_bleed",
    "release_respects_fencing_token",
    "cli_health_and_ping_exit_zero",
    "disjoint_per_hdesk_concurrent_writes",
    "human_input_yield_preemption",
    "starvation_free_fair_queue_across_competing_seats",
    "fail_closed_double_acquire_rejection",
)
REQUIRED_OPS = (
    '"ping"',
    '"health"',
    '"acquire"',
    '"renew"',
    '"release"',
    '"human_yield"',
    '"status"',
    '"list"',
)


def test_package_manifest_declares_name_and_entry() -> None:
    text = PACKAGE_BLOOD.read_text(encoding="utf-8")
    assert 'name: "input_lease_arbiter"' in text
    assert 'entry: "input_lease_arbiter.main"' in text


def _strip_line_comments(text: str) -> str:
    return "\n".join(line.split("//", 1)[0] for line in text.splitlines())


def test_main_source_security_and_hygiene_invariants() -> None:
    code = _strip_line_comments(MAIN_BLOOD.read_text(encoding="utf-8"))
    assert "std.SecureMap" in code
    assert "std.Unsafe" not in code
    for token in INVENTED_CAP_TOKENS:
        assert token not in code, f"Found forbidden invented cap token: {token}"


def test_main_protocol_surface_is_complete() -> None:
    text = MAIN_BLOOD.read_text(encoding="utf-8")
    for op in REQUIRED_OPS:
        assert op in text, f"Missing protocol op in main.blood: {op}"
    assert "double_acquire" in text
    assert "resource_conflict" in text
    assert "stale_generation" in text
    assert "yield_on_human_input" in text
    assert "enqueue_waiter" in text
    assert "pop_next_waiter" in text


def test_blood_test_syntax_and_coverage() -> None:
    text = TESTS_BLOOD.read_text(encoding="utf-8")
    assert "@test" not in text
    assert "#[test]" not in text

    test_names = re.findall(r'^test\s+"([^"]+)"\s*\{', text, flags=re.MULTILINE)
    assert test_names, "No Blood test blocks found in input_lease_arbiter_tests.blood"
    for required in REQUIRED_TESTS:
        assert required in test_names, f"Missing Blood test case: {required}"
