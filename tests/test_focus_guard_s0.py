"""Behavioral & parity tests for Pure-Blood S0 focus_guard_s0 bridge."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fractalpus.ghost_hands import (
    evaluate_focus_guard,
    evaluate_focus_guard_stdlib,
    find_focus_guard_binary,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _base_payload(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "foreground_hwnd": 1001,
        "human_desktop_id": "desk-human",
        "lease_owner": "seat-a",
        "lease_desktop_id": "desk-agent-1",
        "lease_expires_at_ms": 10000,
        "last_human_input_ms": 1000,
        "seat_id": "seat-a",
        "desktop_id": "desk-agent-1",
        "target_hwnd": 2002,
        "requires_focus": False,
        "requested_at_ms": 5000,
        "cooldown_ms": 2000,
    }
    data.update(overrides)
    return data


def test_allow_isolated_agent_action() -> None:
    res = evaluate_focus_guard_stdlib(_base_payload())
    assert res["ok"] is True
    assert res["decision"] == "allow"
    assert res["reason_code"] == "CLEAR"
    assert res["allow"] is True


def test_yield_on_recent_human_input() -> None:
    res = evaluate_focus_guard_stdlib(
        _base_payload(last_human_input_ms=4500, requested_at_ms=5000, cooldown_ms=2000)
    )
    assert res["ok"] is True
    assert res["decision"] == "yield_human"
    assert res["reason_code"] == "RECENT_HUMAN_INPUT"
    assert res["allow"] is False


def test_block_focus_steal_foreground_hwnd() -> None:
    res = evaluate_focus_guard_stdlib(
        _base_payload(foreground_hwnd=1001, target_hwnd=1001, requires_focus=True)
    )
    assert res["ok"] is True
    assert res["decision"] == "block_focus_steal"
    assert res["reason_code"] == "TARGET_IS_FOREGROUND_HWND"
    assert res["allow"] is False


def test_block_focus_steal_human_desktop() -> None:
    res = evaluate_focus_guard_stdlib(
        _base_payload(
            human_desktop_id="desk-human",
            desktop_id="desk-human",
            lease_desktop_id="desk-human",
            target_hwnd=9999,
            requires_focus=True,
        )
    )
    assert res["ok"] is True
    assert res["decision"] == "block_focus_steal"
    assert res["reason_code"] == "FOCUS_ON_HUMAN_DESKTOP"
    assert res["allow"] is False


def test_block_lease_conflict_other_owner() -> None:
    res = evaluate_focus_guard_stdlib(
        _base_payload(lease_owner="seat-b", lease_expires_at_ms=9000, requested_at_ms=5000)
    )
    assert res["ok"] is True
    assert res["decision"] == "block_lease_conflict"
    assert res["reason_code"] == "LEASE_CONFLICT"
    assert res["allow"] is False


def test_block_lease_expired() -> None:
    res = evaluate_focus_guard_stdlib(
        _base_payload(lease_owner="seat-b", lease_expires_at_ms=4000, requested_at_ms=5000)
    )
    assert res["ok"] is True
    assert res["decision"] == "block_expired_input"
    assert res["reason_code"] == "LEASE_EXPIRED"
    assert res["allow"] is False


def test_block_desktop_isolation_mismatch() -> None:
    res = evaluate_focus_guard_stdlib(
        _base_payload(lease_desktop_id="desk-agent-1", desktop_id="desk-agent-2")
    )
    assert res["ok"] is True
    assert res["decision"] == "block_lease_conflict"
    assert res["reason_code"] == "DESKTOP_ISOLATION_MISMATCH"
    assert res["allow"] is False


def test_block_invalid_or_malformed_input() -> None:
    assert evaluate_focus_guard_stdlib("")["reason_code"] == "EMPTY_INPUT"
    assert evaluate_focus_guard_stdlib("{bad-json")["reason_code"] == "MALFORMED_INPUT"
    assert evaluate_focus_guard_stdlib(_base_payload(requested_at_ms=-1))["decision"] == "block_expired_input"


def test_package_blood_has_no_utf8_bom() -> None:
    pkg = REPO_ROOT / "fractalpus-native" / "focus_guard_s0" / "package.blood"
    raw = pkg.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")


def test_evaluate_focus_guard_fallback_and_cli_health() -> None:
    res = evaluate_focus_guard(_base_payload(), binary_path=REPO_ROOT / "nonexistent-focus-guard-bin")
    assert res["ok"] is True
    assert res["decision"] == "allow"
    assert find_focus_guard_binary(REPO_ROOT / "nonexistent-focus-guard-bin") is None

    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus.ghost_hands.native_focus_guard_bridge", "--health"],
        capture_output=True,
        text=True,
        check=False,
        cwd=REPO_ROOT,
    )
    assert proc.returncode == 0
    payload = json.loads(proc.stdout.strip())
    assert payload["ok"] is True
