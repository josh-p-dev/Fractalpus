"""Behavioral unit tests for fractalpus.crucibles.hardware_input_audit."""

from __future__ import annotations

import pytest

from fractalpus.crucibles.hardware_input_audit import (
    DEFAULT_DESKTOP_1_IDS,
    GENUINE_HARDWARE_SOURCES,
    GENUINE_INPUT_EVENT_TYPES,
    HardwareInputProvenanceAuditor,
    audit_hardware_input_stream,
)
from fractalpus.crucibles.studio_hardware_verifier import (
    DeliverableArtifact,
    HardwareInputReceipt,
    StudioRunEvidence,
    verify_studio_run,
)


def _valid_event_dict(
    source: str = "win32_sendinput",
    event_type: str = "mouse_click",
    target_desktop: str = "desktop-2",
    timestamp_utc: str | float = "2027-01-01T00:00:00Z",
    metadata: dict[str, object] | None = None,
) -> dict[str, object]:
    return {
        "source": source,
        "event_type": event_type,
        "target_desktop": target_desktop,
        "timestamp_utc": timestamp_utc,
        "metadata": {} if metadata is None else metadata,
    }


def test_genuine_hardware_input_streams_pass_and_hash_is_deterministic() -> None:
    receipt_events = (
        HardwareInputReceipt(
            source="win32_sendinput",
            event_type="mouse_move",
            target_desktop="desktop-2",
            timestamp_utc="2027-01-01T00:00:00Z",
        ),
        HardwareInputReceipt(
            source="sendinput",
            event_type="mouse_click",
            target_desktop="desktop-2",
            timestamp_utc="2027-01-01T00:00:01Z",
        ),
        HardwareInputReceipt(
            source="uinput",
            event_type="mouse_drag",
            target_desktop="desktop-2",
            timestamp_utc="2027-01-01T00:00:02Z",
        ),
        HardwareInputReceipt(
            source="cgevent",
            event_type="mouse_wheel",
            target_desktop="desktop-2",
            timestamp_utc="2027-01-01T00:00:03Z",
        ),
        HardwareInputReceipt(
            source="evdev",
            event_type="key_press",
            target_desktop="desktop-2",
            timestamp_utc="2027-01-01T00:00:04Z",
        ),
        HardwareInputReceipt(
            source="os_hardware_input",
            event_type="key_combo",
            target_desktop="desktop-2",
            timestamp_utc="2027-01-01T00:00:05Z",
        ),
    )
    dict_events = [
        _valid_event_dict(
            source=e.source,
            event_type=e.event_type,
            target_desktop=e.target_desktop,
            timestamp_utc=e.timestamp_utc,
        )
        for e in receipt_events
    ]

    r1 = audit_hardware_input_stream(receipt_events, action_traces=("move cursor",))
    r2 = audit_hardware_input_stream(dict_events, action_traces=("move cursor",))

    assert r1.passed is True
    assert r1.verdict == "passed"
    assert r1.total_events == 6
    assert r1.genuine_events == 6
    assert r1.rejected_events == 0
    assert r1.findings == ()
    assert len(r1.stream_sha256) == 64
    assert r1.stream_sha256 == r2.stream_sha256
    assert r1.to_dict()["stream_sha256"] == r2.stream_sha256


@pytest.mark.parametrize(
    ("payload", "expected_rule_id"),
    [
        ("blender --background scene.blend --python build.py", "HOLLOW_BLENDER_HEADLESS"),
        ("import bpy; bpy.ops.wm.save_mainfile()", "HOLLOW_BPY_BYPASS"),
        ("fluidsynth -ni sf2 midi -F out.wav", "HOLLOW_FLUIDSYNTH_CLI"),
        ("reaper -renderproject session.rpp", "HOLLOW_REAPER_RENDER"),
        ("cdp Runtime.evaluate window.location", "HOLLOW_CDP_JS_INJECT"),
        ("WM_SETTEXT hello", "HOLLOW_WIN32_SETTEXT"),
        ("PostMessage(hwnd, 0x0100, 65, 0)", "HOLLOW_WIN32_SYNTHETIC_MSG"),
        ("SendMessage(hwnd, 0x000C, 0, 'x')", "HOLLOW_WIN32_SYNTHETIC_MSG"),
        ("curl -s https://example.invalid/run", "HOLLOW_API_BYPASS"),
        ("wget https://example.invalid/file", "HOLLOW_API_BYPASS"),
        ("urllib.request.urlopen('https://example.invalid')", "HOLLOW_API_BYPASS"),
        ("requests.post('https://example.invalid/api')", "HOLLOW_API_BYPASS"),
        ("osc_send('/fader', 1.0)", "HOLLOW_OSC_RPC_BYPASS"),
        ("from pythonosc import udp_client", "HOLLOW_OSC_RPC_BYPASS"),
        ("jsonrpc call method", "HOLLOW_OSC_RPC_BYPASS"),
        ("xmlrpc.client.ServerProxy", "HOLLOW_OSC_RPC_BYPASS"),
        ("rpc_bypass invoke", "HOLLOW_OSC_RPC_BYPASS"),
    ],
)
def test_hollowing_shortcuts_fail_closed_in_metadata_and_traces(
    payload: str, expected_rule_id: str
) -> None:
    meta_receipt = audit_hardware_input_stream(
        [_valid_event_dict(metadata={"detail": payload})]
    )
    assert meta_receipt.passed is False
    assert meta_receipt.rejected_events == 1
    assert any(f.rule_id == expected_rule_id for f in meta_receipt.findings)

    trace_receipt = audit_hardware_input_stream(
        [_valid_event_dict()], action_traces=(payload,)
    )
    assert trace_receipt.passed is False
    assert any(f.rule_id == expected_rule_id for f in trace_receipt.findings)


def test_source_event_type_empty_timestamp_and_desktop_1_fail_closed() -> None:
    auditor = HardwareInputProvenanceAuditor(
        allowed_sources=GENUINE_HARDWARE_SOURCES,
        allowed_event_types=GENUINE_INPUT_EVENT_TYPES,
        desktop_1_ids=DEFAULT_DESKTOP_1_IDS,
    )

    empty = auditor.audit([], require_non_empty=True)
    assert empty.passed is False
    assert any(f.rule_id == "INPUT_EMPTY_STREAM" for f in empty.findings)

    bad_source = auditor.audit([_valid_event_dict(source="forged_js")])
    assert bad_source.passed is False
    assert any(f.rule_id == "INPUT_NON_GENUINE_SOURCE" for f in bad_source.findings)

    empty_source = auditor.audit([_valid_event_dict(source="")])
    assert empty_source.passed is False
    assert any(f.rule_id == "INPUT_NON_GENUINE_SOURCE" for f in empty_source.findings)

    bad_type = auditor.audit([_valid_event_dict(event_type="dom_click")])
    assert bad_type.passed is False
    assert any(f.rule_id == "INPUT_NON_GENUINE_EVENT_TYPE" for f in bad_type.findings)

    non_mono_iso = auditor.audit(
        [
            _valid_event_dict(timestamp_utc="2027-01-01T00:00:05Z"),
            _valid_event_dict(timestamp_utc="2027-01-01T00:00:02Z"),
        ]
    )
    assert non_mono_iso.passed is False
    assert any(f.rule_id == "INPUT_NON_MONOTONIC_TIMESTAMP" for f in non_mono_iso.findings)

    non_mono_epoch = auditor.audit(
        [
            _valid_event_dict(timestamp_utc=100.5),
            _valid_event_dict(timestamp_utc=99.0),
        ]
    )
    assert non_mono_epoch.passed is False
    assert any(f.rule_id == "INPUT_NON_MONOTONIC_TIMESTAMP" for f in non_mono_epoch.findings)

    bad_ts = auditor.audit([_valid_event_dict(timestamp_utc="not-a-timestamp")])
    assert bad_ts.passed is False
    assert any(f.rule_id == "INPUT_INVALID_TIMESTAMP" for f in bad_ts.findings)

    for d1 in ("desktop-1", "desktop_1", "desktop1", "primary", "1", "0"):
        res = auditor.audit([_valid_event_dict(target_desktop=d1)])
        assert res.passed is False
        assert any(f.rule_id == "INPUT_DESKTOP_1_TARGET" for f in res.findings)


def test_studio_hardware_verifier_integration_catches_provenance_violations() -> None:
    artifact = DeliverableArtifact(
        path=".ops/captures/frame.png",
        kind="pixel",
        exists=True,
        size_bytes=1024,
        is_tracked=False,
        sha256="abc123",
    )
    evidence = StudioRunEvidence(
        run_id="run-ab3-int-01",
        action_traces=("PostMessage(hwnd, 0x0100, 65, 0)",),
        hardware_inputs=(
            HardwareInputReceipt(
                source="win32_sendinput",
                event_type="mouse_click",
                target_desktop="desktop-1",
                timestamp_utc="2027-01-01T00:00:10Z",
                metadata={"note": "import bpy; bpy.ops.render.render()"},
            ),
            HardwareInputReceipt(
                source="win32_sendinput",
                event_type="key_press",
                target_desktop="desktop-2",
                timestamp_utc="2027-01-01T00:00:05Z",
            ),
        ),
        artifacts=(artifact,),
        evidence_tier="simulated",
    )

    receipt = verify_studio_run(evidence)
    assert receipt.passed is False
    rule_ids = {v.rule_id for v in receipt.violations}
    assert "HOLLOW_WIN32_SYNTHETIC_MSG" in rule_ids
    assert "HOLLOW_BPY_BYPASS" in rule_ids
    assert "INPUT_DESKTOP_1_TARGET" in rule_ids
    assert "INPUT_NON_MONOTONIC_TIMESTAMP" in rule_ids
