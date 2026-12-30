"""Regression tests for Astra Round-2 Hybrid Session hardening (B3A-07..12)."""

from __future__ import annotations

import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.hybrid_session import (
    SCHEMA_VERSION,
    HybridHandoffChannel,
    HybridSessionError,
    HybridSessionLease,
    HybridSessionManager,
    IsolatedCdpAdapter,
    IsolatedNativeWindowAdapter,
    IsolatedVirtualDesktopAdapter,
    validate_receipt_dict,
)
from fractalpus.ghost_hands.hdesk_barrier import ForegroundSnapshot


class _FakeFocusProbe:
    def __init__(
        self,
        *,
        hwnd: int = 1001,
        desktop_name: str = "Default",
        window_title: str = "UserEditor",
    ) -> None:
        self.hwnd = hwnd
        self.desktop_name = desktop_name
        self.window_title = window_title
        self.restored_hwnds: list[int] = []

    def snapshot(self) -> ForegroundSnapshot:
        return ForegroundSnapshot(
            hwnd=self.hwnd,
            desktop_name=self.desktop_name,
            window_title=self.window_title,
            pid=4242,
            captured_at=time.time(),
            platform=sys.platform,
        )

    def restore_foreground(self, hwnd: int) -> bool:
        self.restored_hwnds.append(hwnd)
        self.hwnd = hwnd
        return True


# ---------------------------------------------------------------------------
# B3A-07 (P0): Teardown must NEVER delete caller-supplied staging_dir
# ---------------------------------------------------------------------------


def test_b3a_07_teardown_preserves_caller_staging_dir_and_sentinel_files(
    tmp_path: Path,
) -> None:
    caller_dir = tmp_path / "caller_private_staging"
    caller_dir.mkdir(parents=True, exist_ok=True)
    sentinel_top = caller_dir / "important_user_notes.txt"
    sentinel_top.write_text("do-not-delete-me", encoding="utf-8")
    nested_dir = caller_dir / "nested_data"
    nested_dir.mkdir()
    sentinel_nested = nested_dir / "ledger.bin"
    sentinel_nested.write_bytes(b"\x01\x02\x03caller-owned")

    mgr = HybridSessionManager()
    probe = _FakeFocusProbe()
    with mgr.acquire(
        session_id="sess-b3a07",
        backend="hdesk",
        focus_probe=probe,
        staging_root=caller_dir,
    ) as lease:
        child_root = lease.handoff.staging_root
        assert child_root.parent == caller_dir.resolve()
        assert child_root != caller_dir.resolve()
        lease.handoff.stage_browser_download("temp.txt", b"ephemeral")

    assert lease.receipt is not None
    assert lease.receipt.ok is True
    assert lease.receipt.teardown.leaked_resources == 0
    # Session-owned child dir is removed
    assert not child_root.exists()
    # Caller-supplied dir and every sentinel file survive intact
    assert caller_dir.exists()
    assert sentinel_top.read_text(encoding="utf-8") == "do-not-delete-me"
    assert sentinel_nested.read_bytes() == b"\x01\x02\x03caller-owned"


# ---------------------------------------------------------------------------
# B3A-08 (P1): Failed open_context() rolls back desktop, staging & manager slot
# ---------------------------------------------------------------------------


def test_b3a_08_open_context_failure_rolls_back_all_acquired_resources(
    tmp_path: Path,
) -> None:
    class _FailingCdpAdapter(IsolatedCdpAdapter):
        def open_context(self, session_id: str, desktop_id: str) -> str:
            raise RuntimeError("cdp handshake failed")

    desktop = IsolatedVirtualDesktopAdapter(backend="hdesk")
    cdp = _FailingCdpAdapter()
    mgr = HybridSessionManager()
    probe = _FakeFocusProbe()

    lease = mgr.acquire(
        session_id="sess-b3a08",
        backend="hdesk",
        desktop_adapter=desktop,
        cdp_adapter=cdp,
        focus_probe=probe,
        staging_root=tmp_path / "b3a08_parent",
    )
    child_root = lease.handoff.staging_root
    assert child_root.exists()
    assert mgr.status()["active_leases"] == 1

    with pytest.raises(RuntimeError, match="cdp handshake failed"), lease:
        pass  # pragma: no cover

    # Virtual desktop destroyed, staging child cleaned up, manager slot released
    assert desktop.open_desktops == frozenset()
    assert not child_root.exists()
    assert mgr.status()["active_leases"] == 0
    assert lease.receipt is not None
    assert lease.receipt.ok is False


# ---------------------------------------------------------------------------
# B3A-09 (P1): Duplicate session_id rejected; stale close cannot evict live lease
# ---------------------------------------------------------------------------


def test_b3a_09_duplicate_session_id_rejected_and_token_checked_on_close() -> None:
    mgr = HybridSessionManager()
    probe = _FakeFocusProbe()

    lease_a = mgr.acquire(session_id="dup-sess", backend="hdesk", focus_probe=probe)
    lease_a.open()

    with pytest.raises(HybridSessionError, match="Duplicate active session_id"):
        mgr.acquire(session_id="dup-sess", backend="hdesk", focus_probe=probe)

    assert mgr.status()["active_leases"] == 1

    # Close A, then acquire B with the same session_id
    lease_a.close()
    assert mgr.status()["active_leases"] == 0

    lease_b = mgr.acquire(session_id="dup-sess", backend="hdesk", focus_probe=probe)
    lease_b.open()
    assert lease_b.fencing_token > lease_a.fencing_token
    assert mgr.status()["active_leases"] == 1

    # Stale callback with A's token must NOT deregister live B
    mgr._on_lease_closed("dup-sess", lease_a.fencing_token)
    assert mgr.status()["active_leases"] == 1

    lease_b.close()
    assert mgr.status()["active_leases"] == 0


# ---------------------------------------------------------------------------
# B3A-10 (P1): Focus theft during raising native action is detected
# ---------------------------------------------------------------------------


def test_b3a_10_focus_theft_during_raising_native_action_detected() -> None:
    probe = _FakeFocusProbe(hwnd=5005, desktop_name="Default")

    class _StealingAndRaisingNativeAdapter(IsolatedNativeWindowAdapter):
        def execute_action(
            self,
            handle: str | int,
            action: str,
            params: Mapping[str, Any],
        ) -> dict[str, Any]:
            probe.hwnd = 9999  # Steal foreground focus before raising
            raise RuntimeError("native action crashed after stealing focus")

    mgr = HybridSessionManager()
    lease = mgr.acquire(
        session_id="sess-b3a10",
        backend="hdesk",
        native_adapter=_StealingAndRaisingNativeAdapter(),
        focus_probe=probe,
    )

    with (
        pytest.raises(RuntimeError, match="native action crashed after stealing focus"),
        lease,
    ):
        lease.execute_native_step("hwnd-1", "click_button")

    receipt = lease.receipt
    assert receipt is not None
    assert receipt.focus_intact is False
    assert receipt.focus_stolen >= 1
    assert receipt.ok is False
    assert 5005 in probe.restored_hwnds


# ---------------------------------------------------------------------------
# B3A-11 (P1): Failed simulated steps & simulated+live_execution rejected
# ---------------------------------------------------------------------------


def test_b3a_11_simulated_live_provenance_rejected_and_failed_step_sets_ok_false() -> None:
    probe = _FakeFocusProbe()

    # 1. Simulated adapters cannot claim live_execution provenance
    with pytest.raises(ValueError, match="live_execution"):
        HybridSessionLease(
            session_id="sess-b3a11-prov",
            backend="hdesk",
            focus_probe=probe,
            provenance="live_execution",
        )

    # 2. Failed native step must set receipt.ok = False
    class _FailingStepNativeAdapter(IsolatedNativeWindowAdapter):
        def execute_action(
            self,
            handle: str | int,
            action: str,
            params: Mapping[str, Any],
        ) -> dict[str, Any]:
            return {"ok": False, "error": "button not found", "simulated": True}

    mgr = HybridSessionManager()
    with mgr.acquire(
        session_id="sess-b3a11-step",
        backend="hdesk",
        native_adapter=_FailingStepNativeAdapter(),
        focus_probe=probe,
    ) as lease:
        step = lease.execute_native_step("hwnd-2", "press_submit")
        assert step.status == "error"

    receipt = lease.receipt
    assert receipt is not None
    assert receipt.simulated is True
    assert receipt.provenance == "dry_run"
    assert receipt.ok is False
    assert receipt.error is not None

    # 3. Receipt validator rejects simulated+live_execution and ok=True with error step
    bad_dict = receipt.to_dict()
    bad_dict["ok"] = True
    bad_dict["error"] = None
    with pytest.raises(ValueError, match="ok=True is invalid"):
        validate_receipt_dict(bad_dict)

    bad_prov = receipt.to_dict()
    bad_prov["provenance"] = "live_execution"
    with pytest.raises(ValueError, match="live_execution"):
        validate_receipt_dict(bad_prov)


# ---------------------------------------------------------------------------
# B3A-12 (P1): Clipboard clear() failure recorded honestly in teardown receipt
# ---------------------------------------------------------------------------


def test_b3a_12_clipboard_clear_failure_recorded_in_teardown_receipt() -> None:
    class _BrokenClipboard:
        def __init__(self) -> None:
            self._text = "sensitive-secret"

        def get_text(self) -> str:
            return self._text

        def set_text(self, text: str) -> None:
            self._text = text

        def clear(self) -> None:
            raise RuntimeError("clipboard locked by OS")

    clipboard = _BrokenClipboard()
    channel = HybridHandoffChannel(session_id="sess-b3a12", clipboard=clipboard)
    probe = _FakeFocusProbe()

    with HybridSessionLease(
        session_id="sess-b3a12",
        backend="hdesk",
        focus_probe=probe,
        handoff_channel=channel,
    ) as lease:
        lease.handoff.clipboard_handoff("sensitive-secret")

    # Staging dir was still removed even though clipboard.clear() failed
    assert not channel.staging_root.exists()
    assert channel.cleaned_up is False

    receipt = lease.receipt
    assert receipt is not None
    assert receipt.ok is False
    assert receipt.teardown.clipboard_cleared is False
    assert receipt.teardown.clean_teardown is False
    assert receipt.teardown.errors >= 1
    assert any("clipboard_clear" in e for e in receipt.teardown.teardown_errors)
    assert receipt.schema_version == SCHEMA_VERSION
