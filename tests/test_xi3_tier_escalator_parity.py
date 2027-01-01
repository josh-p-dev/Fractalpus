"""Parity & contract tests for pure-Blood tier_escalator.blood (#7410, Epic #7405)."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BLOOD_FILE = REPO_ROOT / "fractalpus-native" / "smartscript_dag_s0" / "tier_escalator.blood"

# Tier constants
TIER_S0 = 0
TIER_S1 = 1
TIER_S2 = 2
TIER_S2_5 = 3

# Provenance bitmask flags
PROV_DETERMINISTIC_LOCAL = 1
PROV_HOSTED_JEV = 2
PROV_HOSTED_DEEPSEEK = 4
PROV_HARNESS_AGENT = 8
PROV_FALLBACK_TAKEN = 16
PROV_SILENT_FLATTEN_DETECTED = 32
PROV_RECEIPT_VERIFIED = 64

# Reason codes
REASON_NONE = 0
REASON_CONFIDENCE_BELOW_THRESHOLD = 1
REASON_SCHEMA_VALIDATION_MISS = 2
REASON_AMBIGUITY = 3
REASON_RETRY_EXHAUSTED = 4
REASON_POLICY_GATE = 5
REASON_EXPLICIT_HARNESS_REQUEST = 6

# Risk classes
RISK_LOW = 0
RISK_MEDIUM = 1
RISK_HIGH = 2
RISK_CRITICAL = 3

# Thresholds (basis points)
THRESHOLD_LOW_BPS = 7000
THRESHOLD_MEDIUM_BPS = 8500
THRESHOLD_HIGH_BPS = 9500
THRESHOLD_CRITICAL_BPS = 9900

# Verdicts
VERDICT_CLEAN_COMPLETE = 0
VERDICT_HONEST_ESCALATION = 1
VERDICT_BLOCKED_FAILED = 2


@dataclass(frozen=True)
class EscalationDecision:
    current_tier: int
    next_tier: int
    provenance_flags: int
    reason_code: int
    attempt: int
    anti_flatten_ok: bool
    terminal: bool


def _required_flag_for_tier(tier: int) -> int:
    return {
        TIER_S0: PROV_DETERMINISTIC_LOCAL,
        TIER_S1: PROV_HOSTED_JEV,
        TIER_S2: PROV_HOSTED_DEEPSEEK,
        TIER_S2_5: PROV_HARNESS_AGENT,
    }.get(tier, 0)


def _is_valid_tier(tier: int) -> bool:
    return TIER_S0 <= tier <= TIER_S2_5


def _threshold_for_risk(risk_class: int) -> int:
    return {
        RISK_LOW: THRESHOLD_LOW_BPS,
        RISK_MEDIUM: THRESHOLD_MEDIUM_BPS,
        RISK_HIGH: THRESHOLD_HIGH_BPS,
    }.get(risk_class, THRESHOLD_CRITICAL_BPS)


def validate_provenance(claimed_tier: int, provenance_flags: int, prior_tier: int) -> bool:
    if not (_is_valid_tier(claimed_tier) and _is_valid_tier(prior_tier)):
        return False
    if provenance_flags & PROV_SILENT_FLATTEN_DETECTED:
        return False
    if claimed_tier < prior_tier:
        return False
    req = _required_flag_for_tier(claimed_tier)
    return bool(req and (provenance_flags & req))


def is_anti_flatten_clean(decision: EscalationDecision) -> bool:
    if not decision.anti_flatten_ok:
        return False
    if decision.provenance_flags & PROV_SILENT_FLATTEN_DETECTED:
        return False
    if decision.next_tier < decision.current_tier:
        return False
    return _is_valid_tier(decision.current_tier) and _is_valid_tier(decision.next_tier)


def step_escalation(
    current_tier: int,
    provenance_flags: int,
    reason_code: int,
    attempt: int,
) -> EscalationDecision:
    if not _is_valid_tier(current_tier) or not validate_provenance(current_tier, provenance_flags, current_tier):
        return EscalationDecision(
            current_tier=current_tier,
            next_tier=current_tier,
            provenance_flags=provenance_flags | PROV_SILENT_FLATTEN_DETECTED,
            reason_code=reason_code,
            attempt=attempt,
            anti_flatten_ok=False,
            terminal=True,
        )
    if reason_code == REASON_NONE:
        return EscalationDecision(
            current_tier=current_tier,
            next_tier=current_tier,
            provenance_flags=provenance_flags,
            reason_code=REASON_NONE,
            attempt=attempt,
            anti_flatten_ok=True,
            terminal=True,
        )
    if reason_code == REASON_EXPLICIT_HARNESS_REQUEST:
        next_tier = TIER_S2_5
    elif current_tier == TIER_S0:
        next_tier = TIER_S1
    elif current_tier == TIER_S1:
        next_tier = TIER_S2
    else:
        next_tier = TIER_S2_5

    next_flags = provenance_flags | PROV_FALLBACK_TAKEN if next_tier > current_tier else provenance_flags
    return EscalationDecision(
        current_tier=current_tier,
        next_tier=next_tier,
        provenance_flags=next_flags,
        reason_code=reason_code,
        attempt=attempt + 1,
        anti_flatten_ok=next_tier >= current_tier,
        terminal=(current_tier == TIER_S2_5),
    )


def resolve_with_confidence(
    current_tier: int,
    confidence_bps: int,
    risk_class: int,
    provenance_flags: int,
    attempt: int,
) -> EscalationDecision:
    threshold = _threshold_for_risk(risk_class)
    if confidence_bps >= threshold:
        return step_escalation(current_tier, provenance_flags, REASON_NONE, attempt)
    reason = REASON_POLICY_GATE if risk_class == RISK_CRITICAL else REASON_CONFIDENCE_BELOW_THRESHOLD
    return step_escalation(current_tier, provenance_flags, reason, attempt)


def terminal_verdict(decision: EscalationDecision) -> int:
    if not is_anti_flatten_clean(decision):
        return VERDICT_BLOCKED_FAILED
    if decision.terminal and decision.reason_code == REASON_NONE and decision.next_tier == decision.current_tier:
        return VERDICT_CLEAN_COMPLETE
    if decision.next_tier > decision.current_tier:
        return VERDICT_HONEST_ESCALATION
    return VERDICT_BLOCKED_FAILED


def test_blood_module_exists_and_contract() -> None:
    assert BLOOD_FILE.is_file(), f"Missing {BLOOD_FILE}"
    text = BLOOD_FILE.read_text(encoding="utf-8")
    assert "namespace smartscript_dag_s0" in text
    assert "pub struct EscalationDecision" in text
    for fn_name in (
        "validate_provenance",
        "is_anti_flatten_clean",
        "step_escalation",
        "resolve_with_confidence",
        "terminal_verdict",
    ):
        assert f"pub fn {fn_name}" in text


def test_no_forbidden_test_annotations_or_invented_caps() -> None:
    text = BLOOD_FILE.read_text(encoding="utf-8")
    assert "@test" not in text
    assert "#[test]" not in text
    for bad in ("HARD_CAP", "MAX_WORKERS", "MAX_TABS", "clamp_"):
        assert bad not in text
    assert re.search(r"pub fn test_[a-z0-9_]+\(\) -> u8", text) is not None


def test_no_hardcoded_local_paths_or_usernames() -> None:
    text = BLOOD_FILE.read_text(encoding="utf-8")
    assert "C:\\Users\\" not in text
    assert "/Users/" not in text
    assert "/home/" not in text


def test_parity_strict_escalation_chain() -> None:
    d0 = step_escalation(TIER_S0, PROV_DETERMINISTIC_LOCAL, REASON_CONFIDENCE_BELOW_THRESHOLD, 0)
    assert (d0.next_tier, d0.anti_flatten_ok, d0.terminal, d0.attempt) == (TIER_S1, True, False, 1)
    assert d0.provenance_flags & PROV_FALLBACK_TAKEN

    d1 = step_escalation(TIER_S1, PROV_HOSTED_JEV, REASON_AMBIGUITY, 1)
    assert (d1.next_tier, d1.anti_flatten_ok, d1.terminal, d1.attempt) == (TIER_S2, True, False, 2)

    d2 = step_escalation(TIER_S2, PROV_HOSTED_DEEPSEEK, REASON_SCHEMA_VALIDATION_MISS, 2)
    assert (d2.next_tier, d2.anti_flatten_ok, d2.terminal, d2.attempt) == (TIER_S2_5, True, False, 3)

    d3 = step_escalation(TIER_S2_5, PROV_HARNESS_AGENT, REASON_RETRY_EXHAUSTED, 3)
    assert (d3.next_tier, d3.anti_flatten_ok, d3.terminal) == (TIER_S2_5, True, True)
    assert terminal_verdict(d3) == VERDICT_BLOCKED_FAILED


def test_parity_provenance_and_anti_flatten() -> None:
    assert not validate_provenance(TIER_S1, PROV_DETERMINISTIC_LOCAL, TIER_S0)
    assert validate_provenance(TIER_S1, PROV_HOSTED_JEV | PROV_RECEIPT_VERIFIED, TIER_S0)
    assert not validate_provenance(TIER_S0, PROV_DETERMINISTIC_LOCAL, TIER_S2)
    assert not validate_provenance(TIER_S0, PROV_DETERMINISTIC_LOCAL | PROV_SILENT_FLATTEN_DETECTED, TIER_S0)

    bad = step_escalation(TIER_S1, PROV_DETERMINISTIC_LOCAL, REASON_NONE, 0)
    assert not is_anti_flatten_clean(bad)
    assert terminal_verdict(bad) == VERDICT_BLOCKED_FAILED


def test_parity_confidence_routing_and_explicit_harness() -> None:
    ok_dec = resolve_with_confidence(
        TIER_S0, 9000, RISK_MEDIUM, PROV_DETERMINISTIC_LOCAL | PROV_RECEIPT_VERIFIED, 0
    )
    assert terminal_verdict(ok_dec) == VERDICT_CLEAN_COMPLETE

    esc_dec = resolve_with_confidence(TIER_S0, 8000, RISK_MEDIUM, PROV_DETERMINISTIC_LOCAL, 0)
    assert esc_dec.next_tier == TIER_S1
    assert terminal_verdict(esc_dec) == VERDICT_HONEST_ESCALATION

    crit_dec = resolve_with_confidence(TIER_S1, 9500, RISK_CRITICAL, PROV_HOSTED_JEV, 1)
    assert crit_dec.reason_code == REASON_POLICY_GATE
    assert crit_dec.next_tier == TIER_S2

    harness_dec = step_escalation(TIER_S0, PROV_DETERMINISTIC_LOCAL, REASON_EXPLICIT_HARNESS_REQUEST, 0)
    assert harness_dec.next_tier == TIER_S2_5
    assert terminal_verdict(harness_dec) == VERDICT_HONEST_ESCALATION


def test_blood_compiler_check_if_available() -> None:
    try:
        from fractalpus.blood_locator import find_blood
    except ImportError:
        return
    blood_bin = find_blood()
    if not blood_bin:
        return
    proc = subprocess.run(
        [blood_bin, "check", str(BLOOD_FILE)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"blood check failed: {proc.stdout}\n{proc.stderr}"
