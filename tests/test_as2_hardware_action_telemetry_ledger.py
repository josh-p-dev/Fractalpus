"""Behavioral tests for Canon Law 1 generic hardware action telemetry ledger (AS-2, #8070)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.ghost_hands.hardware_action_telemetry_ledger import (
    GENESIS_DIGEST,
    HardwareActionTelemetryLedger,
    NonHardwareActionRejectedError,
)
from fractalpus.ghost_hands.hardware_choreographer import (
    ChoreographyStep,
    HardwareInputKind,
    PerceptualFrame,
)
from fractalpus.ghost_hands.hardware_studio_session import (
    StudioSeatAdapter,
    StudioSeatSpec,
    StudioSessionStatus,
    StudioTrackKind,
    run_studio_session,
)


def _make_changing_adapter(*, is_live_hardware: bool = False) -> StudioSeatAdapter:
    state = {"counter": 0}

    def _observe() -> PerceptualFrame:
        payload = f"frame-{state['counter']}".encode()
        return PerceptualFrame(payload=payload, label="synthetic", width=64, height=64)

    def _dispatch(_step: ChoreographyStep) -> None:
        state["counter"] += 1

    return StudioSeatAdapter(
        observe=_observe,
        dispatch=_dispatch,
        is_live_hardware=is_live_hardware,
    )


def test_ledger_appends_chained_receipts_and_reloads(tmp_path: Path) -> None:
    ledger_path = tmp_path / "telemetry_ledger.json"
    ledger = HardwareActionTelemetryLedger(path=ledger_path)

    r0 = ledger.append(
        session_id="sess-01",
        seat_id="seat-a",
        track="track_alpha",
        desktop_lease_id="lease-a",
        step_id="step-click",
        input_kind=HardwareInputKind.MOUSE_CLICK.value,
        is_live_hardware=False,
        params={"button": "left", "x": 100, "y": 200},
    )
    r1 = ledger.append(
        session_id="sess-01",
        seat_id="seat-a",
        track="track_alpha",
        desktop_lease_id="lease-a",
        step_id="step-drag",
        input_kind=HardwareInputKind.MOUSE_DRAG.value,
        is_live_hardware=True,
        params={"button": "middle"},
    )
    r2 = ledger.append(
        session_id="sess-01",
        seat_id="seat-a",
        track="track_alpha",
        desktop_lease_id="lease-a",
        step_id="step-scroll",
        input_kind=HardwareInputKind.MOUSE_SCROLL.value,
        is_live_hardware=False,
        params={"delta": 3},
    )
    r3 = ledger.append(
        session_id="sess-01",
        seat_id="seat-a",
        track="track_alpha",
        desktop_lease_id="lease-a",
        step_id="step-chord",
        input_kind=HardwareInputKind.KEY_CHORD.value,
        is_live_hardware=True,
        params={"keys": ["ctrl", "s"]},
    )

    assert r0.prev_digest == GENESIS_DIGEST
    assert r1.prev_digest == r0.receipt_digest
    assert r2.prev_digest == r1.receipt_digest
    assert r3.prev_digest == r2.receipt_digest
    assert r0.verification_mode == "unit_verified"
    assert r1.verification_mode == "live_verified"
    assert r2.verification_mode == "unit_verified"
    assert r3.verification_mode == "live_verified"
    assert ledger.verify_chain() is True

    reloaded = HardwareActionTelemetryLedger.from_file(ledger_path)
    assert len(reloaded) == 4
    assert reloaded.verify_chain() is True
    assert reloaded.receipts[0].params_digest == r0.params_digest
    assert reloaded.receipts[3].receipt_digest == r3.receipt_digest

    loaded_alias = HardwareActionTelemetryLedger.load(ledger_path)
    assert len(loaded_alias) == 4
    assert loaded_alias.verify_chain() is True


def test_tampered_persisted_ledger_fails_verify_chain(tmp_path: Path) -> None:
    ledger_path = tmp_path / "tamper_ledger.json"
    ledger = HardwareActionTelemetryLedger(path=ledger_path)
    ledger.append(
        session_id="sess-02",
        seat_id="seat-b",
        track="track_beta",
        desktop_lease_id="lease-b",
        step_id="step-key",
        input_kind=HardwareInputKind.KEY_PRESS.value,
        is_live_hardware=False,
    )

    payload = json.loads(ledger_path.read_text(encoding="utf-8"))
    payload["receipts"][0]["step_id"] = "step-tampered"
    ledger_path.write_text(json.dumps(payload), encoding="utf-8")

    tampered = HardwareActionTelemetryLedger.from_file(ledger_path)
    assert tampered.verify_chain() is False


@pytest.mark.parametrize(
    ("input_kind", "command", "metadata"),
    [
        ("synthetic_api_call", "", None),
        (HardwareInputKind.KEY_PRESS.value, "WM_SETTEXT title", None),
        (HardwareInputKind.MOUSE_CLICK.value, "Runtime.evaluate('1+1')", None),
        (HardwareInputKind.MOUSE_CLICK.value, "", {"driver": "rpc_bypass"}),
        (HardwareInputKind.KEY_PRESS.value, "tool --background", None),
    ],
)
def test_non_hardware_and_bypass_events_fail_closed(
    input_kind: str,
    command: str,
    metadata: dict[str, str] | None,
) -> None:
    ledger = HardwareActionTelemetryLedger()
    with pytest.raises(NonHardwareActionRejectedError):
        ledger.append(
            session_id="sess-03",
            seat_id="seat-c",
            track="track_gamma",
            desktop_lease_id="lease-c",
            step_id="step-bad",
            input_kind=input_kind,
            is_live_hardware=True,
            command=command,
            metadata=metadata,
        )
    assert len(ledger) == 0


def test_run_studio_session_persists_verified_receipts_and_omits_bypasses(tmp_path: Path) -> None:
    ledger_path = tmp_path / "session_ledger.json"

    pure_seat = StudioSeatSpec(
        seat_id="seat-pure",
        track=StudioTrackKind.SCENE_3D,
        desktop_lease_id="lease-pure",
        window_title="Generic Viewport",
        steps=(
            ChoreographyStep(
                step_id="pure-click",
                kind=HardwareInputKind.MOUSE_CLICK,
                params={"button": "left"},
            ),
            ChoreographyStep(
                step_id="pure-key",
                kind=HardwareInputKind.KEY_PRESS,
                params={"key": "space"},
            ),
        ),
    )
    bypass_seat = StudioSeatSpec(
        seat_id="seat-bypass",
        track=StudioTrackKind.ASSET_BROWSER,
        desktop_lease_id="lease-bypass",
        window_title="Generic Browser",
        steps=(
            ChoreographyStep(
                step_id="bypass-eval",
                kind=HardwareInputKind.MOUSE_CLICK,
                command="Runtime.evaluate('noop')",
            ),
        ),
    )

    report = run_studio_session(
        "sess-integration",
        (pure_seat, bypass_seat),
        {
            "seat-pure": _make_changing_adapter(is_live_hardware=False),
            "seat-bypass": _make_changing_adapter(is_live_hardware=True),
        },
        telemetry_ledger_path=ledger_path,
    )

    assert report.status is StudioSessionStatus.REJECTED_BYPASS
    assert ledger_path.exists()

    persisted = HardwareActionTelemetryLedger.from_file(ledger_path)
    assert persisted.verify_chain() is True
    assert [r.step_id for r in persisted.receipts] == ["pure-click", "pure-key"]
    assert all(r.verification_mode == "unit_verified" for r in persisted.receipts)
