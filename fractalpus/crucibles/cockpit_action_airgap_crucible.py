"""End-to-end crucible for authenticated cockpit actions and air-gap telemetry wall.

Pure Python 3.10+ stdlib crucible exercising:
1. ``CockpitActionDispatcher`` fail-closed 401 credential verification (including
   ``dry_run=True``) and ordered Pause -> Resume -> Approve -> Rollback transitions
   with tamper-evident hash-chained audit verification.
2. ``enforce_airgap_telemetry_wall`` in ``local_only`` mode with a fail-closed
   outbound socket dial guard verifying zero sockets opened and transport never called.
3. Zero credential leakage across returned payloads, state snapshot, audit log,
   and atomic receipt JSON emitted via ``fractalpus.fs_atomic.atomic_write_json``.
"""

from __future__ import annotations

import argparse
import json
import secrets
import socket
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.mission_control.action_dispatcher import (
    CockpitActionDispatcher,
    verify_audit_chain,
)
from fractalpus.security.airgap_telemetry_wall import (
    DEFAULT_TELEMETRY_MODE,
    enforce_airgap_telemetry_wall,
)

ACTION_SEQUENCE: tuple[str, ...] = ("pause", "resume", "approve", "rollback")
DEFAULT_RECEIPT_RELPATH = Path(".ops") / "receipts" / "dv3_cockpit_action_airgap.json"


class AirgapNetworkBlockedError(RuntimeError):
    """Raised when outbound network socket creation or connection is attempted."""


@contextmanager
def block_outbound_sockets() -> Iterator[list[str]]:
    """Fail-closed socket dial guard blocking outbound network calls."""
    blocked_attempts: list[str] = []
    orig_create_connection = socket.create_connection
    orig_connect = socket.socket.connect

    def _blocked_create_connection(*args: Any, **kwargs: Any) -> Any:
        blocked_attempts.append("socket.create_connection")
        raise AirgapNetworkBlockedError("outbound_socket_blocked_by_airgap_crucible")

    def _blocked_connect(self: socket.socket, address: Any) -> Any:
        blocked_attempts.append("socket.connect")
        raise AirgapNetworkBlockedError("outbound_socket_blocked_by_airgap_crucible")

    socket.create_connection = _blocked_create_connection  # type: ignore[assignment]
    socket.socket.connect = _blocked_connect  # type: ignore[method-assign]
    try:
        yield blocked_attempts
    finally:
        socket.create_connection = orig_create_connection  # type: ignore[assignment]
        socket.socket.connect = orig_connect  # type: ignore[method-assign]


def _count_credential_leaks(secret_value: str, surfaces: Sequence[str]) -> int:
    if not secret_value:
        return 0
    return sum(1 for surface in surfaces if secret_value in surface)


def run_crucible(
    work_dir: Path | str,
    *,
    receipt_path: Path | str | None = None,
    session_token: str | None = None,
    actor: str = "dv3-crucible",
    target: str = "wave-dv3",
) -> dict[str, Any]:
    """Execute the DV-3 authenticated cockpit action & air-gap telemetry crucible."""
    root = Path(work_dir)
    root.mkdir(parents=True, exist_ok=True)
    resolved_receipt = (
        Path(receipt_path) if receipt_path is not None else root / DEFAULT_RECEIPT_RELPATH
    )
    expected_token = session_token or f"dv3-{secrets.token_hex(16)}"

    dispatcher = CockpitActionDispatcher(root, expected_token=expected_token)

    # 1. Fail-closed 401 checks (missing, empty, whitespace, invalid, and dry_run=True).
    unauth_cases: list[tuple[str | None, bool]] = [
        (None, False),
        ("", False),
        ("   \t\n  ", False),
        ("wrong-credential", False),
        (None, True),
        ("wrong-credential", True),
        ("   ", True),
    ]
    unauth_results = [
        dispatcher.dispatch(
            "pause",
            session_token=bad_token,
            actor=actor,
            target=target,
            reason="dv3-unauth-probe",
            dry_run=is_dry_run,
        )
        for bad_token, is_dry_run in unauth_cases
    ]
    unauth_rejected_401 = all(
        (not res.ok) and res.status_code == 401 for res in unauth_results
    )

    # 2. Authorized ordered transitions: Pause -> Resume -> Approve -> Rollback.
    action_results = [
        dispatcher.dispatch(
            action_name,
            session_token=expected_token,
            actor=actor,
            target=target,
            reason=f"dv3-{action_name}",
        )
        for action_name in ACTION_SEQUENCE
    ]
    audit_valid, audit_count, audit_reason = verify_audit_chain(dispatcher.audit_path)
    all_4_actions_audited = (
        len(action_results) == len(ACTION_SEQUENCE)
        and all(res.ok and res.status_code == 200 for res in action_results)
        and [res.action for res in action_results] == list(ACTION_SEQUENCE)
        and audit_valid
        and audit_count == len(ACTION_SEQUENCE)
    )

    # 3. Enterprise air-gap telemetry wall (local_only) + outbound socket dial guard.
    transport_invoked = False

    def _forbidden_transport(payload: dict[str, Any]) -> None:
        nonlocal transport_invoked
        transport_invoked = True
        raise AssertionError("air-gap transport must never be invoked in local_only mode")

    socket_dial_blocked = False
    with block_outbound_sockets() as blocked_attempts:
        decision = enforce_airgap_telemetry_wall(
            {"events": 4, "actions": list(ACTION_SEQUENCE)},
            mode=DEFAULT_TELEMETRY_MODE,
            transport=_forbidden_transport,
        )
        try:
            socket.create_connection(("example.invalid", 443), timeout=0.1)
        except AirgapNetworkBlockedError:
            socket_dial_blocked = True

    airgap_outbound_blocked = (
        (not decision.allowed)
        and decision.sockets_opened == 0
        and (not transport_invoked)
        and socket_dial_blocked
        and len(blocked_attempts) >= 1
    )

    # 4. Zero leaked credentials across payloads, state snapshot, audit log, and receipt.
    state_text = (
        dispatcher.state_path.read_text(encoding="utf-8")
        if dispatcher.state_path.is_file()
        else ""
    )
    audit_text = (
        dispatcher.audit_path.read_text(encoding="utf-8")
        if dispatcher.audit_path.is_file()
        else ""
    )
    payload_texts = [
        json.dumps(res.to_dict(), sort_keys=True)
        for res in (*unauth_results, *action_results)
    ]
    decision_text = json.dumps(decision.to_dict(), sort_keys=True)

    receipt: dict[str, Any] = {
        "schema_version": "1.0",
        "crucible": "dv3_cockpit_action_airgap",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "unauth_rejected_401": unauth_rejected_401,
        "unauth_cases_checked": len(unauth_cases),
        "all_4_actions_audited": all_4_actions_audited,
        "actions_executed": [res.action for res in action_results],
        "audit_chain_valid": audit_valid,
        "audit_record_count": audit_count,
        "audit_reason": audit_reason,
        "airgap_outbound_blocked": airgap_outbound_blocked,
        "airgap_mode": decision.mode,
        "airgap_sockets_opened": decision.sockets_opened,
        "airgap_transport_invoked": transport_invoked,
        "socket_dial_blocked": socket_dial_blocked,
        "leaked_credentials": 0,
        "ok": False,
        "state_path": str(dispatcher.state_path),
        "audit_path": str(dispatcher.audit_path),
        "receipt_path": str(resolved_receipt),
    }

    receipt_preview = json.dumps(receipt, sort_keys=True)
    leaked_credentials = _count_credential_leaks(
        expected_token,
        [*payload_texts, state_text, audit_text, decision_text, receipt_preview],
    )
    receipt["leaked_credentials"] = leaked_credentials
    receipt["ok"] = (
        unauth_rejected_401
        and all_4_actions_audited
        and airgap_outbound_blocked
        and leaked_credentials == 0
    )

    atomic_write_json(resolved_receipt, receipt)
    return receipt


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for the DV-3 cockpit action & air-gap telemetry crucible."""
    parser = argparse.ArgumentParser(
        description="Run the DV-3 authenticated cockpit action & air-gap telemetry crucible."
    )
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=Path("."),
        help="Working directory for state, audit log, and default receipt output.",
    )
    parser.add_argument(
        "--receipt-path",
        type=Path,
        default=None,
        help="Optional explicit path for the atomic receipt JSON.",
    )
    args = parser.parse_args(argv)
    receipt = run_crucible(args.work_dir, receipt_path=args.receipt_path)
    sys.stdout.write(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
    return 0 if receipt.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
