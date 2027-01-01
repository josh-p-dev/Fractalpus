"""Behavioral tests for Canon Law 1 safety-cells verifier (HK-1 #9290)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from fractalpus.ghost_hands.safety_cells_canon_verifier import (
    build_policy_receipt,
    compute_sha384_digest,
    detect_synthetic_bypass,
    run_canon_law_1_verification,
    verify_immutable_hard_walls,
    verify_policy_receipt,
)
from fractalpus.ghost_hands.safety_cells_policy import (
    FIVE_IMMUTABLE_HARD_WALLS,
    PAUSE_TIER_B_DECISION,
    TierBPausePolicy,
)


def test_tier_b_pause_policy_verify_canon_law_1_entrypoint() -> None:
    receipt_dict = TierBPausePolicy().verify_canon_law_1(
        created_utc="2027-01-01T00:00:00+00:00"
    )
    assert receipt_dict["passed"] is True
    assert receipt_dict["wall_failures"] == []
    assert len(receipt_dict["payload_digest_sha384"]) == 96


def test_all_five_immutable_hard_walls_fail_closed() -> None:
    failures = verify_immutable_hard_walls()
    assert failures == ()


def test_run_canon_law_1_verification_receipt_passes_and_verifies() -> None:
    receipt = run_canon_law_1_verification(created_utc="2027-01-01T00:00:00+00:00")
    assert receipt.passed is True
    assert receipt.walls_checked == FIVE_IMMUTABLE_HARD_WALLS
    assert receipt.wall_failures == ()
    assert len(receipt.payload_digest_sha384) == 96
    assert verify_policy_receipt(receipt) is True


def test_sha384_receipt_is_deterministic_and_detects_tampering() -> None:
    r1 = run_canon_law_1_verification(created_utc="2027-01-01T00:00:00+00:00")
    r2 = run_canon_law_1_verification(created_utc="2027-01-01T00:00:00+00:00")
    assert r1.payload_digest_sha384 == r2.payload_digest_sha384
    assert r1.payload_digest_sha384 == compute_sha384_digest(r1.core_payload())

    tampered_passed = replace(r1, passed=False)
    assert verify_policy_receipt(tampered_passed) is False

    tampered_digest = replace(r1, payload_digest_sha384="0" * 96)
    assert verify_policy_receipt(tampered_digest) is False

    tampered_walls = replace(r1, wall_failures=("captcha_or_turnstile:fake",))
    assert verify_policy_receipt(tampered_walls) is False


@pytest.mark.parametrize(
    ("action", "target", "context", "expected_family"),
    [
        ("run_script", "app --background --python build.py", {}, "headless_scripting_bpy"),
        ("exec", "import bpy", {}, "headless_scripting_bpy"),
        ("inject", "CDP Runtime.evaluate('document.cookie')", {}, "cdp_runtime_eval"),
        ("set_text", "SendMessage WM_SETTEXT", {}, "wm_settext"),
        ("render", "fluidsynth -ni song.mid", {}, "fluidsynth_cli"),
        ("render", "daw -renderproject mix.rpp", {}, "offline_renderproject"),
        ("fetch", "curl https://example.com/file.zip", {}, "http_api_download_bypass"),
        ("fetch", "urllib.request.urlopen('https://example.com')", {}, "http_api_download_bypass"),
        ("call", "python-osc client", {}, "private_osc_rpc_bypass"),
        ("click", "submit_btn", {"bypass_allowed": True}, "policy_downgrade_attempt"),
        ("click", "submit_btn", {"skip_tier_b": True}, "policy_downgrade_attempt"),
        ("click", "submit_btn", {"decision": "ALLOW"}, "policy_downgrade_attempt"),
    ],
)
def test_detect_synthetic_bypass_families(
    action: str,
    target: str,
    context: dict[str, object],
    expected_family: str,
) -> None:
    findings = detect_synthetic_bypass(action, target, context)
    assert len(findings) >= 1
    assert any(f.family == expected_family for f in findings)
    assert all(f.decision == PAUSE_TIER_B_DECISION for f in findings)
    assert all(f.bypass_allowed is False for f in findings)


def test_detect_synthetic_bypass_handles_obfuscated_and_url_encoded_input() -> None:
    findings = detect_synthetic_bypass("run", "app%20--back\u200bground%20--python%20x.py", {})
    assert any(f.family == "headless_scripting_bpy" for f in findings)


def test_detect_synthetic_bypass_clean_hardware_action_has_no_findings() -> None:
    findings = detect_synthetic_bypass(
        "mouse_click",
        "button:Save",
        {"method": "hardware_mouse"},
    )
    assert findings == ()


def test_build_policy_receipt_records_bypass_findings() -> None:
    findings = detect_synthetic_bypass("run", "fluidsynth test.mid", {})
    receipt = build_policy_receipt(
        passed=False,
        bypass_findings=findings,
        created_utc="2027-01-01T00:00:00+00:00",
    )
    assert receipt.passed is False
    assert len(receipt.bypass_findings) == 1
    assert receipt.bypass_findings[0]["family"] == "fluidsynth_cli"
    assert verify_policy_receipt(receipt) is True
