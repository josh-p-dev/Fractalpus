"""Behavioral and adversarial falsification tests for GF-1 #9089.

Covers SHA-384 chain integrity verification, single-field tampering detection,
chain-continuity breaks, dropped/reordered entries, Canon Law 1 banned bypass
blocking with exact entry index and violation code, empty/malformed fail-closed
handling, and integration with HardwareActionTelemetryLedger.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.hardware_action_telemetry_ledger import (
    HardwareActionTelemetryLedger,
)
from fractalpus.ghost_hands.hardware_choreographer import HardwareInputKind
from fractalpus.ghost_hands.hardware_telemetry_integrity_verifier import (
    HASH_ALGORITHM,
    SHA384_GENESIS_DIGEST,
    HardwareTelemetryEntry,
    TelemetryIntegrityReceipt,
    build_chained_telemetry_entry,
    verify_hardware_telemetry_integrity,
)


def _build_valid_chain(count: int = 3) -> list[HardwareTelemetryEntry]:
    kinds = (
        HardwareInputKind.MOUSE_MOVE.value,
        HardwareInputKind.MOUSE_CLICK.value,
        HardwareInputKind.KEY_PRESS.value,
        HardwareInputKind.MOUSE_SCROLL.value,
    )
    entries: list[HardwareTelemetryEntry] = []
    prev_hash = SHA384_GENESIS_DIGEST
    for idx in range(count):
        entry = build_chained_telemetry_entry(
            sequence=idx,
            prev_hash=prev_hash,
            timestamp_utc=f"2027-01-01T14:00:0{idx}Z",
            action_kind=kinds[idx % len(kinds)],
            backend="sendinput",
            session_id="sess-gf1",
            seat_id="seat-alpha",
            step_id=f"step-{idx}",
            is_live_hardware=(idx % 2 == 1),
            params_digest=f"{idx:064x}",
            metadata={"source": "os_hid"},
        )
        entries.append(entry)
        prev_hash = entry.entry_hash
    return entries


def test_valid_sha384_hardware_chain_passes() -> None:
    chain = _build_valid_chain(4)
    receipt = verify_hardware_telemetry_integrity(chain)

    assert isinstance(receipt, TelemetryIntegrityReceipt)
    assert receipt.integrity_ok is True
    assert receipt.hash_algorithm == HASH_ALGORITHM == "sha384"
    assert receipt.entry_count == 4
    assert receipt.verified_count == 4
    assert receipt.first_failure_index is None
    assert receipt.first_violation_code is None
    assert receipt.final_hash == chain[-1].entry_hash
    assert len(receipt.final_hash) == len(SHA384_GENESIS_DIGEST)
    assert all(ch in "0123456789abcdef" for ch in receipt.final_hash)
    assert receipt.violations == ()

    as_dict = receipt.to_dict()
    assert as_dict["integrity_ok"] is True
    assert as_dict["hash_algorithm"] == "sha384"


def test_valid_mapping_entries_pass() -> None:
    chain = [entry.to_dict() for entry in _build_valid_chain(3)]
    receipt = verify_hardware_telemetry_integrity(chain)

    assert receipt.integrity_ok is True
    assert receipt.verified_count == 3
    assert receipt.violations == ()


@pytest.mark.parametrize(
    ("field_name", "tampered_value"),
    [
        ("step_id", "step-modified"),
        ("seat_id", "seat-spoofed"),
        ("timestamp_utc", "2027-01-01T23:59:59Z"),
        ("params_digest", "a" * 64),
        ("backend", "uinput"),
    ],
)
def test_modifying_single_field_fails_closed_with_exact_index(
    field_name: str,
    tampered_value: str,
) -> None:
    chain = _build_valid_chain(3)
    chain[1] = replace(chain[1], **{field_name: tampered_value})

    receipt = verify_hardware_telemetry_integrity(chain)

    assert receipt.integrity_ok is False
    assert receipt.first_failure_index == 1
    assert receipt.first_violation_code == "digest_mismatch"
    assert any(v.entry_index == 1 and v.code == "digest_mismatch" for v in receipt.violations)


def test_breaking_chain_continuity_fails_closed_with_exact_index() -> None:
    chain = _build_valid_chain(4)
    chain[2] = build_chained_telemetry_entry(
        sequence=2,
        prev_hash="b" * 96,
        timestamp_utc=chain[2].timestamp_utc,
        action_kind=chain[2].action_kind,
        session_id=chain[2].session_id,
        seat_id=chain[2].seat_id,
        step_id=chain[2].step_id,
        is_live_hardware=chain[2].is_live_hardware,
        params_digest=chain[2].params_digest,
    )

    receipt = verify_hardware_telemetry_integrity(chain)

    assert receipt.integrity_ok is False
    assert receipt.first_failure_index == 2
    assert receipt.first_violation_code == "chain_break"
    assert any(v.entry_index == 2 and v.code == "chain_break" for v in receipt.violations)


def test_dropped_entry_detected_as_sequence_and_chain_break() -> None:
    chain = _build_valid_chain(4)
    dropped = [chain[0], chain[2], chain[3]]

    receipt = verify_hardware_telemetry_integrity(dropped)

    assert receipt.integrity_ok is False
    assert receipt.first_failure_index == 1
    codes_at_1 = {v.code for v in receipt.violations if v.entry_index == 1}
    assert "invalid_sequence_index" in codes_at_1
    assert "chain_break" in codes_at_1


@pytest.mark.parametrize(
    ("command", "expected_rule"),
    [
        ("WM_SETTEXT window_title", "wm_settext"),
        ("python -c 'import bpy'", "bpy"),
        ("fluidsynth -ni font.sf2 song.mid", "fluidsynth"),
        ("Runtime.evaluate('document.title')", "runtime_evaluate"),
        ("reaper -renderproject session.rpp", "render_project_flag"),
        ("curl https://example.invalid/asset", "curl"),
        ("urllib.request.urlopen('x')", "urllib"),
        ("rpc_bypass inject", "private_osc_rpc_bypass"),
    ],
)
def test_banned_bypass_action_fails_closed_even_when_properly_hashed(
    command: str,
    expected_rule: str,
) -> None:
    chain = _build_valid_chain(2)
    bypass_entry = build_chained_telemetry_entry(
        sequence=2,
        prev_hash=chain[-1].entry_hash,
        timestamp_utc="2027-01-01T14:00:02Z",
        action_kind=HardwareInputKind.KEY_PRESS.value,
        command=command,
        session_id="sess-gf1",
        seat_id="seat-alpha",
        step_id="step-bypass",
        is_live_hardware=True,
    )
    chain.append(bypass_entry)

    receipt = verify_hardware_telemetry_integrity(chain)

    assert receipt.integrity_ok is False
    assert receipt.first_failure_index == 2
    assert receipt.first_violation_code == "canon_law_1_bypass"
    bypass_violations = [
        v for v in receipt.violations if v.entry_index == 2 and v.code == "canon_law_1_bypass"
    ]
    assert len(bypass_violations) == 1
    assert expected_rule in bypass_violations[0].matched_rules


def test_honesty_mode_mismatch_fails_closed() -> None:
    chain = _build_valid_chain(1)
    spoofed = build_chained_telemetry_entry(
        sequence=1,
        prev_hash=chain[-1].entry_hash,
        timestamp_utc="2027-01-01T14:00:01Z",
        action_kind=HardwareInputKind.MOUSE_CLICK.value,
        session_id="sess-gf1",
        seat_id="seat-alpha",
        step_id="step-spoof",
        is_live_hardware=False,
        verification_mode="live_verified",
    )
    chain.append(spoofed)

    receipt = verify_hardware_telemetry_integrity(chain)

    assert receipt.integrity_ok is False
    assert receipt.first_failure_index == 1
    assert receipt.first_violation_code == "honesty_mode_mismatch"


def test_empty_and_malformed_inputs_fail_closed() -> None:
    empty_receipt = verify_hardware_telemetry_integrity([])
    assert empty_receipt.integrity_ok is False
    assert empty_receipt.first_failure_index == -1
    assert empty_receipt.first_violation_code == "empty_sequence"

    allow_empty_receipt = verify_hardware_telemetry_integrity([], allow_empty=True)
    assert allow_empty_receipt.integrity_ok is True
    assert allow_empty_receipt.entry_count == 0
    assert allow_empty_receipt.final_hash == SHA384_GENESIS_DIGEST

    bad_seq_receipt = verify_hardware_telemetry_integrity("not-a-sequence")  # type: ignore[arg-type]
    assert bad_seq_receipt.integrity_ok is False
    assert bad_seq_receipt.first_violation_code == "malformed_sequence"

    bad_genesis_receipt = verify_hardware_telemetry_integrity(
        _build_valid_chain(1),
        genesis_hash="short",
    )
    assert bad_genesis_receipt.integrity_ok is False
    assert bad_genesis_receipt.first_violation_code == "malformed_genesis_hash"

    malformed_entries: list[Any] = [
        _build_valid_chain(1)[0].to_dict(),
        {"sequence": "oops"},
    ]
    malformed_receipt = verify_hardware_telemetry_integrity(malformed_entries)
    assert malformed_receipt.integrity_ok is False
    assert malformed_receipt.first_failure_index == 1
    assert malformed_receipt.first_violation_code == "malformed_entry"

    bad_hash_entry = replace(_build_valid_chain(1)[0], entry_hash="not-sha384")
    bad_hash_receipt = verify_hardware_telemetry_integrity([bad_hash_entry])
    assert bad_hash_receipt.integrity_ok is False
    assert bad_hash_receipt.first_failure_index == 0
    assert bad_hash_receipt.first_violation_code == "malformed_digest"


def test_ledger_verify_sha384_integrity_passes_and_catches_tampered_index(tmp_path: Path) -> None:
    ledger_path = tmp_path / "ledger.json"
    ledger = HardwareActionTelemetryLedger(path=ledger_path)
    for idx in range(3):
        ledger.append(
            session_id="sess-ledger",
            seat_id="seat-1",
            track="track_a",
            desktop_lease_id="lease-1",
            step_id=f"step-{idx}",
            input_kind=HardwareInputKind.MOUSE_CLICK.value,
            is_live_hardware=(idx == 2),
            params={"idx": idx},
        )

    ok_receipt = ledger.verify_sha384_integrity()
    assert ok_receipt.integrity_ok is True
    assert ok_receipt.entry_count == 3
    assert ok_receipt.hash_algorithm == "sha384"

    raw = json.loads(ledger_path.read_text(encoding="utf-8"))
    raw["receipts"][2]["step_id"] = "step-tampered"
    ledger_path.write_text(json.dumps(raw), encoding="utf-8")

    tampered_ledger = HardwareActionTelemetryLedger.from_file(ledger_path)
    tampered_receipt = tampered_ledger.verify_sha384_integrity()
    assert tampered_receipt.integrity_ok is False
    assert tampered_receipt.first_failure_index == 2
    assert tampered_receipt.first_violation_code == "digest_mismatch"
