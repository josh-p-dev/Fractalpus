"""Behavioral unit tests for fractalpus.crucibles.studio_hardware_verifier."""

from __future__ import annotations

import json

import pytest

from fractalpus.crucibles.studio_hardware_verifier import (
    DEFAULT_ALLOWED_CAPTURE_PREFIXES,
    DEFAULT_HOLLOWING_RULES,
    DeliverableArtifact,
    FocusTelemetryEvent,
    HardwareInputReceipt,
    HollowingRule,
    StudioHardwareVerifier,
    StudioRunEvidence,
    is_path_in_allowed_capture_dir,
    verify_studio_run,
)


def _valid_hardware_input(
    source: str = "win32_sendinput",
    event_type: str = "mouse_click",
    target_desktop: str = "desktop-2",
) -> HardwareInputReceipt:
    return HardwareInputReceipt(
        source=source,
        event_type=event_type,
        target_desktop=target_desktop,
        timestamp_utc="2027-01-01T00:00:00+00:00",
    )


def _valid_artifact(
    path: str = ".ops/captures/frame_001.png",
    kind: str = "pixel",
    size_bytes: int = 4096,
    exists: bool = True,
    is_tracked: bool = False,
) -> DeliverableArtifact:
    return DeliverableArtifact(
        path=path,
        kind=kind,
        exists=exists,
        size_bytes=size_bytes,
        is_tracked=is_tracked,
        sha256="deadbeef",
    )


def _clean_evidence(
    run_id: str = "run-clean-01",
    evidence_tier: str = "simulated",
    action_traces: tuple[str, ...] = ("move_cursor 420 300", "click left"),
    hardware_inputs: tuple[HardwareInputReceipt, ...] | None = None,
    artifacts: tuple[DeliverableArtifact, ...] | None = None,
    focus_events: tuple[FocusTelemetryEvent, ...] = (),
    focus_theft_count: int = 0,
    tracked_paths: tuple[str, ...] = (),
) -> StudioRunEvidence:
    return StudioRunEvidence(
        run_id=run_id,
        action_traces=action_traces,
        hardware_inputs=(
            (_valid_hardware_input(),) if hardware_inputs is None else hardware_inputs
        ),
        artifacts=(
            (
                _valid_artifact(".ops/captures/frame_001.png", kind="pixel"),
                _valid_artifact(".ops/captures/mix_001.wav", kind="audio", size_bytes=8192),
            )
            if artifacts is None
            else artifacts
        ),
        focus_events=focus_events,
        focus_theft_count=focus_theft_count,
        tracked_paths=tracked_paths,
        evidence_tier=evidence_tier,
        timestamp_utc="2027-01-01T00:00:00+00:00",
    )


@pytest.mark.parametrize("tier", ["simulated", "live_verified"])
def test_clean_passing_run_both_tiers(tier: str) -> None:
    evidence = _clean_evidence(run_id=f"run-{tier}", evidence_tier=tier)
    receipt = verify_studio_run(evidence, required_artifact_kinds=("pixel", "audio"))

    assert receipt.passed is True
    assert receipt.verdict == "passed"
    assert receipt.evidence_tier == tier
    assert receipt.violation_count == 0
    assert receipt.violations == ()
    assert receipt.focus_theft_count == 0
    assert receipt.genuine_hardware_input_count == 1
    assert receipt.artifact_count == 2


def test_rejects_missing_or_non_hardware_input_receipts() -> None:
    no_inputs = _clean_evidence(hardware_inputs=())
    receipt_empty = verify_studio_run(no_inputs)
    assert receipt_empty.passed is False
    assert receipt_empty.verdict == "failed"
    assert any(v.rule_id == "MISSING_GENUINE_HARDWARE_INPUT" for v in receipt_empty.violations)

    non_hw = _clean_evidence(
        hardware_inputs=(
            HardwareInputReceipt(source="synthetic_js", event_type="mouse_click"),
            HardwareInputReceipt(source="win32_sendinput", event_type="dom_dispatch"),
        )
    )
    receipt_non_hw = verify_studio_run(non_hw)
    assert receipt_non_hw.passed is False
    assert receipt_non_hw.genuine_hardware_input_count == 0
    assert any(v.rule_id == "MISSING_GENUINE_HARDWARE_INPUT" for v in receipt_non_hw.violations)


def test_rejects_missing_empty_or_absent_artifacts() -> None:
    no_artifacts = _clean_evidence(artifacts=())
    r_none = verify_studio_run(no_artifacts)
    assert r_none.passed is False
    assert any(v.rule_id == "MISSING_VALID_ARTIFACT" for v in r_none.violations)

    missing_file = _clean_evidence(
        artifacts=(_valid_artifact(exists=False, size_bytes=1024),)
    )
    r_missing = verify_studio_run(missing_file)
    assert r_missing.passed is False
    assert any(v.rule_id == "MISSING_VALID_ARTIFACT" for v in r_missing.violations)

    empty_file = _clean_evidence(
        artifacts=(_valid_artifact(exists=True, size_bytes=0),)
    )
    r_empty = verify_studio_run(empty_file)
    assert r_empty.passed is False
    assert any(v.rule_id == "MISSING_VALID_ARTIFACT" for v in r_empty.violations)


@pytest.mark.parametrize(
    ("trace", "expected_rule_id"),
    [
        ("blender --background scene.blend --python export.py", "HOLLOW_BLENDER_HEADLESS"),
        ("import bpy; bpy.ops.render.render()", "HOLLOW_BPY_BYPASS"),
        ("fluidsynth -ni font.sf2 song.mid -F out.wav", "HOLLOW_FLUIDSYNTH_CLI"),
        ("reaper -renderproject track.rpp", "HOLLOW_REAPER_RENDER"),
        ("cdp Runtime.evaluate document.querySelector('#ok').click()", "HOLLOW_CDP_JS_INJECT"),
        ("SendMessage(hwnd, WM_SETTEXT, 0, 'hello')", "HOLLOW_WIN32_SETTEXT"),
        ("curl -X POST https://example.invalid/api/render", "HOLLOW_API_BYPASS"),
        ("urllib.request.urlopen('https://example.invalid/run')", "HOLLOW_API_BYPASS"),
        ("requests.post('https://example.invalid/job', json={})", "HOLLOW_API_BYPASS"),
        ("osc_send('/track/1/volume', 0.8)", "HOLLOW_OSC_RPC_BYPASS"),
        ("from pythonosc import udp_client", "HOLLOW_OSC_RPC_BYPASS"),
    ],
)
def test_rejects_default_hollowing_traces(trace: str, expected_rule_id: str) -> None:
    evidence = _clean_evidence(action_traces=(trace,))
    receipt = verify_studio_run(evidence)

    assert receipt.passed is False
    assert receipt.verdict == "failed"
    assert any(v.rule_id == expected_rule_id for v in receipt.violations)
    assert any(v.category == "canon_law_1_hollowing" for v in receipt.violations)


def test_extra_rules_catch_custom_app_bypass_without_hardcoding() -> None:
    custom_rule = HollowingRule(
        rule_id="HOLLOW_CUSTOM_STUDIO_CLI",
        pattern=r"\bmy_studio_cli\s+--headless-export\b",
        description="Custom studio headless export bypasses interactive UI.",
    )
    evidence = _clean_evidence(
        action_traces=("my_studio_cli --headless-export --out .ops/captures/a.wav",)
    )

    # Without extra_rules, verifier has no hardcoded knowledge of my_studio_cli
    default_receipt = verify_studio_run(evidence)
    assert default_receipt.passed is True

    # With extra_rules, verifier catches it cleanly
    verifier = StudioHardwareVerifier(extra_rules=(custom_rule,))
    custom_receipt = verifier.verify(evidence)
    assert custom_receipt.passed is False
    assert any(v.rule_id == "HOLLOW_CUSTOM_STUDIO_CLI" for v in custom_receipt.violations)
    assert "HOLLOW_CUSTOM_STUDIO_CLI" in custom_receipt.checked_rules


def test_rejects_desktop_1_focus_theft_count_and_events() -> None:
    by_count = _clean_evidence(focus_theft_count=2)
    r_count = verify_studio_run(by_count)
    assert r_count.passed is False
    assert r_count.focus_theft_count == 2
    assert any(v.rule_id == "DESKTOP_1_FOCUS_THEFT_COUNT" for v in r_count.violations)

    by_event = _clean_evidence(
        focus_events=(
            FocusTelemetryEvent(
                event_type="foreground_change",
                desktop_id="desktop-1",
                authorized=False,
                window_title="Unexpected Studio Window",
            ),
        )
    )
    r_event = verify_studio_run(by_event)
    assert r_event.passed is False
    assert r_event.focus_theft_count == 1
    assert any(v.rule_id == "DESKTOP_1_FOCUS_THEFT" for v in r_event.violations)


def test_allows_secondary_desktop_or_authorized_focus_events() -> None:
    evidence = _clean_evidence(
        focus_events=(
            FocusTelemetryEvent(
                event_type="foreground_change",
                desktop_id="desktop-2",
                authorized=False,
                window_title="Isolated Studio Desktop",
            ),
            FocusTelemetryEvent(
                event_type="window_activated",
                desktop_id="desktop-1",
                authorized=True,
                window_title="User-Approved Dialog",
            ),
        )
    )
    receipt = verify_studio_run(evidence)
    assert receipt.passed is True
    assert receipt.focus_theft_count == 0


@pytest.mark.parametrize(
    "bad_path",
    [
        "src/output.png",
        "assets/cap.mp4",
        ".ops/captures/../../tracked.png",
        "/abs/path/.ops/captures/frame.png",
    ],
)
def test_rejects_out_of_sandbox_and_traversal_artifact_paths(bad_path: str) -> None:
    ok, reason = is_path_in_allowed_capture_dir(bad_path, DEFAULT_ALLOWED_CAPTURE_PREFIXES)
    assert ok is False
    assert reason

    evidence = _clean_evidence(artifacts=(_valid_artifact(path=bad_path),))
    receipt = verify_studio_run(evidence)
    assert receipt.passed is False
    assert any(v.rule_id == "PRIVACY_DISALLOWED_CAPTURE_PATH" for v in receipt.violations)


def test_rejects_tracked_media_paths() -> None:
    flagged = _clean_evidence(
        artifacts=(_valid_artifact(path=".ops/captures/shot.png", is_tracked=True),)
    )
    r_flagged = verify_studio_run(flagged)
    assert r_flagged.passed is False
    assert any(v.rule_id == "PRIVACY_TRACKED_MEDIA_ARTIFACT" for v in r_flagged.violations)

    listed = _clean_evidence(
        artifacts=(_valid_artifact(path=".ops/captures/shot.png", is_tracked=False),),
        tracked_paths=(".ops/captures/shot.png",),
    )
    r_listed = verify_studio_run(listed)
    assert r_listed.passed is False
    assert any(v.rule_id == "PRIVACY_TRACKED_MEDIA_ARTIFACT" for v in r_listed.violations)


def test_honesty_ladder_receipt_serialization() -> None:
    evidence = _clean_evidence(
        run_id="run-serialize-01",
        evidence_tier="live_verified",
        action_traces=("blender --background --python x.py",),
        focus_theft_count=1,
    )
    receipt = verify_studio_run(evidence)
    as_dict = receipt.to_dict()
    as_json = receipt.to_json(indent=2)
    parsed = json.loads(as_json)

    assert json.loads(json.dumps(as_dict)) == parsed
    assert parsed["schema_version"] == "1.0"
    assert parsed["run_id"] == "run-serialize-01"
    assert parsed["verdict"] == "failed"
    assert parsed["passed"] is False
    assert parsed["evidence_tier"] == "live_verified"
    assert parsed["hardware_input_count"] == 1
    assert parsed["genuine_hardware_input_count"] == 1
    assert parsed["artifact_count"] == 2
    assert parsed["focus_theft_count"] == 1
    assert parsed["violation_count"] == len(parsed["violations"]) == 2
    assert {v["category"] for v in parsed["violations"]} == {
        "canon_law_1_hollowing",
        "focus_isolation",
    }
    assert any(r.rule_id in parsed["checked_rules"] for r in DEFAULT_HOLLOWING_RULES)


def test_studio_e2e_summary_hook_wires_hardware_verifier() -> None:
    from fractalpus.crucibles.studio_e2e_orchestrator import (
        build_studio_e2e_summary_hook,
    )

    clean = _clean_evidence(evidence_tier="live_verified")
    payload = build_studio_e2e_summary_hook(hardware_evidence=clean)
    assert payload["enabled"] is True
    assert "hardware_verification" in payload
    hw = payload["hardware_verification"]
    assert hw["passed"] is True
    assert hw["verdict"] == "passed"
    assert hw["evidence_tier"] == "live_verified"
