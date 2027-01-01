"""Behavioral tests for cross-seat clipboard and Desktop-1 focus isolation guard."""

from __future__ import annotations

import pytest

from fractalpus.desktop_pool.audio_isolation_policy import (
    AudioIsolationError,
    AudioIsolationPolicy,
    assert_audio_isolated,
    evaluate_audio_isolation,
)
from fractalpus.desktop_pool.clipboard_focus_isolation_guard import (
    ClipboardFocusIsolationError,
    assert_clipboard_focus_isolated,
    evaluate_clipboard_focus_isolation,
)


def _clean_snapshots() -> list[dict[str, object]]:
    return [
        {
            "seat_id": "seat-a",
            "desktop_id": "desktop-2",
            "clipboard_namespace": "cb-ns-seat-a",
            "clipboard_token": "tok-seat-a",
            "clipboard_content_hash": "hash-a-001",
            "focused_hwnd": 1001,
            "focus_desktop_id": "desktop-2",
            "primary_desktop_focused": False,
            "focus_stolen_from_primary": False,
        },
        {
            "seat_id": "seat-b",
            "desktop_id": "desktop-3",
            "clipboard_namespace": "cb-ns-seat-b",
            "clipboard_token": "tok-seat-b",
            "clipboard_content_hash": "hash-b-002",
            "focused_hwnd": 2002,
            "focus_desktop_id": "desktop-3",
            "primary_desktop_focused": False,
            "focus_stolen_from_primary": False,
        },
    ]


def _clean_routes() -> list[dict[str, object]]:
    return [
        {
            "pid": 101,
            "seat_id": "seat-a",
            "process_name": "browser-a",
            "endpoint_id": "vac-seat-a",
            "expected_endpoint_id": "vac-seat-a",
            "sample_rate_hz": 48000,
            "volume_pct": 80,
            "muted": False,
            "leak_to_primary": False,
        },
        {
            "pid": 202,
            "seat_id": "seat-b",
            "process_name": "browser-b",
            "endpoint_id": "vac-seat-b",
            "expected_endpoint_id": "vac-seat-b",
            "sample_rate_hz": 48000,
            "volume_pct": 80,
            "muted": False,
            "leak_to_primary": False,
        },
    ]


def test_clean_isolated_seats_pass() -> None:
    verdict = evaluate_clipboard_focus_isolation(_clean_snapshots())
    assert verdict["ok"] is True
    assert verdict["isolated"] is True
    assert verdict["violations"] == []
    assert verdict["reason_codes"] == []
    assert len(verdict["seat_reports"]) == 2
    assert assert_clipboard_focus_isolated(_clean_snapshots()) == verdict


def test_clipboard_hash_bleed_fails_closed() -> None:
    snaps = _clean_snapshots()
    snaps[1]["clipboard_content_hash"] = snaps[0]["clipboard_content_hash"]
    verdict = evaluate_clipboard_focus_isolation(snaps)
    assert verdict["ok"] is False
    assert verdict["isolated"] is False
    assert "clipboard_hash_bleed" in verdict["reason_codes"]
    with pytest.raises(ClipboardFocusIsolationError):
        assert_clipboard_focus_isolated(snaps)


def test_shared_clipboard_namespace_fails_closed() -> None:
    snaps = _clean_snapshots()
    snaps[1]["clipboard_namespace"] = snaps[0]["clipboard_namespace"]
    verdict = evaluate_clipboard_focus_isolation(snaps)
    assert verdict["ok"] is False
    assert verdict["isolated"] is False
    assert "shared_clipboard_namespace" in verdict["reason_codes"]


def test_shared_clipboard_token_fails_closed() -> None:
    snaps = _clean_snapshots()
    snaps[1]["clipboard_token"] = snaps[0]["clipboard_token"]
    verdict = evaluate_clipboard_focus_isolation(snaps)
    assert verdict["ok"] is False
    assert verdict["isolated"] is False
    assert "shared_clipboard_token" in verdict["reason_codes"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("desktop_id", "desktop-1"),
        ("focus_desktop_id", "winsta0\\default"),
        ("primary_desktop_focused", True),
        ("focus_stolen_from_primary", True),
    ],
)
def test_primary_desktop_focus_bleed_fails_closed(field: str, value: object) -> None:
    snaps = _clean_snapshots()
    snaps[0][field] = value
    verdict = evaluate_clipboard_focus_isolation(snaps)
    assert verdict["ok"] is False
    assert verdict["isolated"] is False
    assert "primary_desktop_focus_bleed" in verdict["reason_codes"]


def test_cross_seat_focus_collision_and_shared_desktop() -> None:
    snaps = _clean_snapshots()
    snaps[1]["focused_hwnd"] = snaps[0]["focused_hwnd"]
    snaps[1]["desktop_id"] = snaps[0]["desktop_id"]
    verdict = evaluate_clipboard_focus_isolation(snaps)
    assert verdict["ok"] is False
    assert verdict["isolated"] is False
    assert "cross_seat_focus_collision" in verdict["reason_codes"]
    assert "shared_virtual_desktop" in verdict["reason_codes"]


@pytest.mark.parametrize(
    "bad_input",
    [
        "not-a-list",
        ["not-a-dict"],
        [{"desktop_id": "desktop-2", "clipboard_namespace": "cb-1"}],
        [
            {
                "seat_id": "seat-a",
                "desktop_id": "desktop-2",
                "clipboard_namespace": "cb-1",
                "primary_desktop_focused": "yes",
            }
        ],
    ],
)
def test_malformed_telemetry_fails_closed(bad_input: object) -> None:
    verdict = evaluate_clipboard_focus_isolation(bad_input)
    assert verdict["ok"] is False
    assert verdict["isolated"] is False
    assert "malformed_clipboard_focus_telemetry" in verdict["reason_codes"]


def test_audio_isolation_wiring_backward_compat_and_end_to_end() -> None:
    policy = AudioIsolationPolicy(force_python=True)

    # Backward compatible audio-only call
    audio_only = evaluate_audio_isolation(_clean_routes(), policy=policy)
    assert audio_only["ok"] is True
    assert audio_only["isolated"] is True
    assert audio_only["clipboard_focus_verdict"] is None

    # Audio + clean clipboard/focus passes
    combined_ok = assert_audio_isolated(
        _clean_routes(),
        policy=policy,
        clipboard_focus_snapshots=_clean_snapshots(),
    )
    assert combined_ok["ok"] is True
    assert combined_ok["isolated"] is True
    assert combined_ok["clipboard_focus_verdict"]["ok"] is True

    # Audio + bad clipboard/focus fails closed
    bad_snaps = _clean_snapshots()
    bad_snaps[1]["clipboard_content_hash"] = bad_snaps[0]["clipboard_content_hash"]
    with pytest.raises(AudioIsolationError) as exc_info:
        assert_audio_isolated(
            _clean_routes(),
            policy=policy,
            clipboard_focus_snapshots=bad_snaps,
        )
    assert exc_info.value.verdict["ok"] is False
    assert exc_info.value.verdict["isolated"] is False
    assert "clipboard_hash_bleed" in exc_info.value.verdict["reason_codes"]
