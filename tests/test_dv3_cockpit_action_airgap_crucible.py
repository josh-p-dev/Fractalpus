"""Tests for DV-3 authenticated cockpit action & air-gap telemetry E2E crucible."""

from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest

from fractalpus.crucibles import cockpit_action_airgap_crucible as crucible
from fractalpus.mission_control.action_dispatcher import CockpitActionDispatcher


def test_run_crucible_emits_verified_atomic_receipt(tmp_path: Path) -> None:
    receipt_path = tmp_path / "receipt.json"
    token = "unit-test-ephemeral-token-value"
    receipt = crucible.run_crucible(
        tmp_path,
        receipt_path=receipt_path,
        session_token=token,
    )

    assert receipt["ok"] is True
    assert receipt["unauth_rejected_401"] is True
    assert receipt["all_4_actions_audited"] is True
    assert receipt["actions_executed"] == ["pause", "resume", "approve", "rollback"]
    assert receipt["audit_chain_valid"] is True
    assert receipt["audit_record_count"] == 4
    assert receipt["airgap_outbound_blocked"] is True
    assert receipt["airgap_sockets_opened"] == 0
    assert receipt["airgap_transport_invoked"] is False
    assert receipt["socket_dial_blocked"] is True
    assert receipt["leaked_credentials"] == 0

    assert receipt_path.is_file()
    persisted = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert persisted["ok"] is True
    assert token not in receipt_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("bad_token", [None, "", "   \t  ", "invalid-token"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_dispatcher_rejects_unauthenticated_including_dry_run(
    tmp_path: Path,
    bad_token: str | None,
    dry_run: bool,
) -> None:
    dispatcher = CockpitActionDispatcher(tmp_path, expected_token="expected-secret-val")
    result = dispatcher.dispatch(
        "pause",
        session_token=bad_token,
        dry_run=dry_run,
    )
    assert result.ok is False
    assert result.status_code == 401
    assert not dispatcher.state_path.exists()
    assert not dispatcher.audit_path.exists()


def test_block_outbound_sockets_raises_fail_closed() -> None:
    with (
        crucible.block_outbound_sockets() as blocked,
        pytest.raises(crucible.AirgapNetworkBlockedError),
    ):
        socket.create_connection(("example.invalid", 443), timeout=0.1)
    assert blocked == ["socket.create_connection"]


def test_cli_main_returns_zero_and_writes_receipt(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    receipt_path = tmp_path / "cli_receipt.json"
    exit_code = crucible.main(
        ["--work-dir", str(tmp_path), "--receipt-path", str(receipt_path)]
    )
    assert exit_code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["leaked_credentials"] == 0
    assert receipt_path.is_file()
