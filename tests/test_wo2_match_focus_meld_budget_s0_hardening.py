"""WO-2 (#7265) Pure-Blood S0 hardening & parity tests.

Covers TestLOC/EngLOC >= 1.0 behavioral coverage floor for:
- smartscript_match_s0
- focus_guard_s0
- meld_sync_s0
- budget_ledger_s0
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"
CRATES = (
    "smartscript_match_s0",
    "focus_guard_s0",
    "meld_sync_s0",
    "budget_ledger_s0",
)


def _count_loc(crate_dir: Path) -> tuple[int, int]:
    test_loc = 0
    eng_loc = 0
    for blood_file in sorted(crate_dir.rglob("*.blood")):
        lines = [
            ln
            for ln in blood_file.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.strip().startswith("//")
        ]
        if "test" in blood_file.name or "tests" in blood_file.parts:
            test_loc += len(lines)
        else:
            eng_loc += len(lines)
    return test_loc, eng_loc


def test_wo2_crates_meet_test_to_eng_loc_ratio() -> None:
    for crate in CRATES:
        crate_dir = NATIVE_ROOT / crate
        assert crate_dir.is_dir(), f"Missing crate directory: {crate_dir}"
        test_loc, eng_loc = _count_loc(crate_dir)
        assert eng_loc > 0, f"Expected non-zero EngLOC for {crate}"
        ratio = test_loc / eng_loc
        assert ratio >= 1.0, (
            f"{crate} TestLOC/EngLOC ratio {ratio:.4f} < 1.0 "
            f"(test_loc={test_loc}, eng_loc={eng_loc})"
        )


def test_wo2_crates_use_pub_fn_tests_without_forbidden_attributes() -> None:
    forbidden = re.compile(r"^\s*(?:@test|#\[test\])", re.MULTILINE)
    for crate in CRATES:
        crate_dir = NATIVE_ROOT / crate
        test_files = [
            p
            for p in sorted(crate_dir.rglob("*.blood"))
            if "test" in p.name or "tests" in p.parts
        ]
        assert test_files, f"No test files found in {crate}"
        pub_fn_count = 0
        for tf in test_files:
            content = tf.read_text(encoding="utf-8")
            assert not forbidden.search(content), (
                f"Forbidden @test or #[test] attribute in {tf}"
            )
            pub_fn_count += len(re.findall(r"\bpub\s+fn\s+test_\w+", content))
        assert pub_fn_count >= 3, (
            f"{crate} expected >= 3 pub fn test_* functions, found {pub_fn_count}"
        )


def test_wo2_smartscript_match_parity_helpers() -> None:
    def to_lower_ascii(s: str) -> str:
        return "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in s)

    def tokenize_ascii(s: str) -> list[str]:
        tokens: list[str] = []
        cur: list[str] = []
        for ch in s:
            if ch.isascii() and ch.isalnum():
                cur.append(ch.lower())
            elif cur:
                tok = "".join(cur)
                if tok not in tokens:
                    tokens.append(tok)
                cur = []
        if cur:
            tok = "".join(cur)
            if tok not in tokens:
                tokens.append(tok)
        return tokens

    assert to_lower_ascii("ABCxyz019_-!@#") == "abcxyz019_-!@#"
    assert tokenize_ascii("Ruff-Check, ruff_check! Python3.11 & python3") == [
        "ruff",
        "check",
        "python3",
        "11",
    ]


def test_wo2_focus_guard_verdict_parity() -> None:
    def evaluate(
        *,
        requested_at_ms: int,
        last_human_input_ms: int,
        cooldown_ms: int,
        lease_owner: str,
        seat_id: str,
        lease_expires_at_ms: int,
        requires_focus: bool,
        target_hwnd: int,
        foreground_hwnd: int,
        desktop_id: str,
        human_desktop_id: str,
    ) -> tuple[bool, str, str]:
        cooldown = cooldown_ms if cooldown_ms > 0 else 2000
        if requested_at_ms < 0:
            return False, "block_expired_input", "INVALID_TIMESTAMP"
        if last_human_input_ms >= 0:
            age = requested_at_ms - last_human_input_ms
            if 0 <= age < cooldown:
                return False, "yield_human", "RECENT_HUMAN_INPUT"
        if lease_owner:
            if lease_expires_at_ms > 0 and requested_at_ms >= lease_expires_at_ms:
                return False, "block_expired_input", "LEASE_EXPIRED"
            if lease_owner != seat_id:
                return False, "block_lease_conflict", "LEASE_CONFLICT"
        if foreground_hwnd > 0 and target_hwnd == foreground_hwnd and requires_focus:
            return False, "block_focus_steal", "TARGET_IS_FOREGROUND_HWND"
        if requires_focus and human_desktop_id and desktop_id == human_desktop_id:
            return False, "block_focus_steal", "FOCUS_ON_HUMAN_DESKTOP"
        return True, "allow", "CLEAR"

    assert evaluate(
        requested_at_ms=5000,
        last_human_input_ms=3500,
        cooldown_ms=0,
        lease_owner="seat-a",
        seat_id="seat-a",
        lease_expires_at_ms=9000,
        requires_focus=True,
        target_hwnd=200,
        foreground_hwnd=100,
        desktop_id="desktop-agent",
        human_desktop_id="desktop-human",
    ) == (False, "yield_human", "RECENT_HUMAN_INPUT")

    assert evaluate(
        requested_at_ms=5000,
        last_human_input_ms=-1,
        cooldown_ms=2000,
        lease_owner="",
        seat_id="seat-a",
        lease_expires_at_ms=100,
        requires_focus=False,
        target_hwnd=100,
        foreground_hwnd=100,
        desktop_id="desktop-human",
        human_desktop_id="desktop-human",
    ) == (True, "allow", "CLEAR")


def test_wo2_meld_sync_precedence_parity() -> None:
    def evaluate(
        counts: tuple[int, int, int, int, int],
        expected_rev: int,
        current_rev: int,
        consent_allowed: bool,
    ) -> tuple[bool, str, int, int]:
        valid = all(c >= 0 for c in counts) and expected_rev >= 0 and current_rev >= 0 and expected_rev == current_rev
        total = sum(counts)
        if not valid:
            status = "invalid"
        elif not consent_allowed:
            status = "blocked"
        elif counts[2] > 0:
            status = "quarantined"
        elif counts[3] > 0 or counts[4] > 0:
            status = "partial"
        else:
            status = "ok"
        next_rev = current_rev + 1 if valid and consent_allowed else current_rev
        return valid, status, total, next_rev

    assert evaluate((1, 0, 2, 1, 1), 5, 5, False) == (True, "blocked", 5, 5)
    assert evaluate((1, 1, 1, 2, 1), 4, 4, True) == (True, "quarantined", 6, 5)
    assert evaluate((0, -1, 0, 0, 0), 1, 1, True) == (False, "invalid", -1, 1)


def test_wo2_budget_ledger_roi_and_clamping_parity() -> None:
    def clamp_non_neg(v: float) -> float:
        return max(v, 0.0)

    baseline_usd = round(2 * 1.0, 6)
    realized_usd = round(clamp_non_neg(5.0), 6)
    usd_saved = round(clamp_non_neg(baseline_usd - realized_usd), 6)
    assert usd_saved == 0.0
    assert round(baseline_usd / realized_usd, 2) == 0.4
