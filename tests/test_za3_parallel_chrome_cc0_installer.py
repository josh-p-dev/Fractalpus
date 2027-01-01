"""Unit tests for parallel private Chrome CC0 asset staging readiness (#7719)."""

from __future__ import annotations

import json

from fractalpus.ghost_hands.parallel_chrome_cc0_installer import (
    CC0AssetSpec,
    HardwareActionStep,
    build_parallel_chrome_cc0_plan,
    detect_banned_bypass,
    detect_tier_b_triggers,
    evaluate_cc0_lane_readiness,
    validate_hardware_only_steps,
    validate_staging_path,
)
from fractalpus.ghost_hands.readiness_probe import evaluate_cc0_staging_readiness


def test_parallel_tab_group_planning_has_no_invented_cap() -> None:
    assets = [
        CC0AssetSpec(
            asset_id=f"asset-{i}",
            title=f"CC0 Texture {i}",
            source_url=f"https://example.org/cc0/{i}",
            expected_filename=f"tex_{i}.zip",
            tab_group_name=f"group-{i}",
        )
        for i in range(25)
    ]
    plan = build_parallel_chrome_cc0_plan(assets, staging_root=".ops/staging/cc0")
    assert len(plan.lanes) == 25
    assert plan.concurrency_policy == "backpressure_only"
    assert plan.hardware_only_verified is True
    assert plan.violations == ()
    encoded = json.dumps(plan.to_dict())
    assert '"lane_count": 25' in encoded


def test_hardware_only_validation_accepts_hardware_steps_and_rejects_bypass() -> None:
    valid_steps = [
        HardwareActionStep("s1", "hardware_click", "Click Download button", "g1"),
        HardwareActionStep("s2", "pixel_verify", "Confirm download toast", "g1"),
    ]
    ok, violations = validate_hardware_only_steps(valid_steps)
    assert ok is True
    assert violations == ()

    bad_steps = [
        HardwareActionStep("s1", "script_download", "Fetch archive", "g1"),
        HardwareActionStep(
            "s2",
            "hardware_click",
            "Click button",
            "g1",
            command_or_note="Runtime.evaluate('document.querySelector(a).click()')",
        ),
        HardwareActionStep(
            "s3",
            "hardware_keypress",
            "Fallback download",
            "g1",
            command_or_note="curl -L https://example.org/a.zip",
        ),
    ]
    ok_bad, bad_violations = validate_hardware_only_steps(bad_steps)
    assert ok_bad is False
    assert any("disallowed_action_kind:s1:script_download" in v for v in bad_violations)
    assert any("banned_bypass:s2:runtime.evaluate" in v for v in bad_violations)
    assert any("banned_bypass:s3:curl" in v for v in bad_violations)


def test_detect_banned_bypass_catches_all_bypass_families() -> None:
    assert "urllib" in detect_banned_bypass("use urllib.request to fetch")
    assert "wget" in detect_banned_bypass("WGET https://example.org/file")
    assert "requests." in detect_banned_bypass("requests.get(url)")
    assert "bpy." in detect_banned_bypass("bpy.ops.wm.open_mainfile()")
    assert "daw_audio -renderproject" in detect_banned_bypass("daw_audio -renderproject demo.proj")


def test_validate_staging_path_blocks_traversal_and_secrets() -> None:
    assert validate_staging_path(".ops/staging/cc0/lane-1") == (True, ())
    ok_empty, _ = validate_staging_path("")
    assert ok_empty is False
    ok_null, _ = validate_staging_path(".ops/staging\x00/bad")
    assert ok_null is False
    ok_trav, trav_reasons = validate_staging_path(".ops/../outside")
    assert ok_trav is False
    assert "path_traversal_detected" in trav_reasons
    ok_secret, secret_reasons = validate_staging_path(".ops/staging/.env")
    assert ok_secret is False
    assert "forbidden_path_segment:.env" in secret_reasons


def test_tier_b_pause_triggers_and_readiness_evaluation() -> None:
    triggers = detect_tier_b_triggers(
        ["Please verify you are human (CAPTCHA)", "MFA required", "checkout payment"]
    )
    assert "captcha_or_bot_challenge" in triggers
    assert "login_or_mfa" in triggers
    assert "payment_or_checkout_wall" in triggers

    assets = [
        CC0AssetSpec(
            asset_id="a1",
            title="Sound Pack",
            source_url="https://example.org/cc0/sound",
            tab_group_name="audio-group",
        )
    ]
    plan = build_parallel_chrome_cc0_plan(
        assets,
        tier_b_signals={"audio-group": ["captcha detected"]},
    )
    assert "captcha_or_bot_challenge" in plan.tier_b_pause_reasons

    readiness = evaluate_cc0_lane_readiness(plan)
    assert readiness["overall_state"] == "paused_tier_b"
    assert readiness["live_verified"] is False
    assert readiness["receipts"][0]["tier_b_pause"] == "captcha_or_bot_challenge"

    probed = evaluate_cc0_staging_readiness(plan)
    assert probed == readiness


def test_readiness_degraded_and_unavailable_states() -> None:
    assets = [
        CC0AssetSpec(
            asset_id="a1",
            title="Mesh",
            source_url="https://example.org/cc0/mesh",
            tab_group_name="mesh-group",
        )
    ]
    clean_plan = build_parallel_chrome_cc0_plan(assets)
    degraded = evaluate_cc0_staging_readiness(clean_plan, browser_available=False)
    assert degraded["overall_state"] == "degraded"
    assert degraded["live_verified"] is False

    bad_plan = build_parallel_chrome_cc0_plan(assets, staging_root=".ops/../escape")
    assert bad_plan.hardware_only_verified is False
    unavailable = evaluate_cc0_staging_readiness(bad_plan)
    assert unavailable["overall_state"] == "unavailable"
