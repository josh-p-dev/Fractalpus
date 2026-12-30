"""Behavioral and teardown-leak tests for #4485: Ghost Hands Unified Hybrid Sessions."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.hybrid_session import (
    SCHEMA_VERSION,
    HandoffSizeLimitError,
    HybridHandoffChannel,
    HybridSessionLease,
    HybridSessionManager,
    IntegrityMismatchError,
    IsolatedCdpAdapter,
    IsolatedClipboardBackend,
    IsolatedNativeWindowAdapter,
    IsolatedVirtualDesktopAdapter,
    PathTraversalError,
    validate_receipt_dict,
)
from fractalpus.ghost_hands.hdesk_barrier import (
    FocusViolationError,
    ForegroundSnapshot,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError

WORKTREE_ROOT = Path(__file__).resolve().parents[1]


class _FakeFocusProbe:
    """Deterministic ForegroundFocusProbe for testing zero-theft and mid-session drift."""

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


def _run_cli(*cli_args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{WORKTREE_ROOT}{os.pathsep}{existing}" if existing else str(WORKTREE_ROOT)
    )
    return subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus", *cli_args],
        cwd=str(WORKTREE_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


# ---------------------------------------------------------------------------
# 1. Unified lease creation across desktop backends & monotonic fencing tokens
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", ["hdesk", "xvfb", "macos_spaces"])
def test_unified_lease_creation_across_backends_and_monotonic_fencing(
    backend: str,
) -> None:
    mgr = HybridSessionManager()
    probe = _FakeFocusProbe()

    with mgr.acquire(backend=backend, focus_probe=probe) as lease1:
        assert lease1.backend == backend
        assert lease1.simulated is True
        assert lease1.provenance == "dry_run"
        assert lease1.fencing_token == 1
        assert lease1.desktop_id is not None
        assert lease1.desktop_id.startswith(f"{backend}:")

    with mgr.acquire(backend=backend, focus_probe=probe) as lease2:
        assert lease2.fencing_token == 2
        assert lease2.fencing_token > lease1.fencing_token

    assert lease1.receipt is not None
    assert lease2.receipt is not None
    assert lease1.receipt.backend == backend
    assert lease1.receipt.simulated is True
    assert lease1.receipt.ok is True
    assert lease2.receipt.fencing_token == 2


# ---------------------------------------------------------------------------
# 2. Deterministic focus switching inside an isolated session
# ---------------------------------------------------------------------------


def test_deterministic_focus_switching_zero_theft() -> None:
    probe = _FakeFocusProbe(hwnd=2002, desktop_name="Default")
    mgr = HybridSessionManager()

    with mgr.acquire(backend="hdesk", focus_probe=probe) as lease:
        rec1 = lease.focus_browser()
        rec2 = lease.focus_native("hwnd-native-1")
        rec3 = lease.switch_focus("browser")
        rec4 = lease.switch_focus("native", "hwnd-native-2")

        assert rec1.to_surface == "browser"
        assert rec2.to_surface == "native"
        assert rec3.to_surface == "browser"
        assert rec4.to_surface == "native"
        assert all(r.focus_intact for r in (rec1, rec2, rec3, rec4))

    receipt = lease.receipt
    assert receipt is not None
    assert receipt.ok is True
    assert receipt.focus_stolen == 0
    assert receipt.focus_intact is True
    assert len(receipt.focus_switches) == 4
    assert receipt.teardown.leaked_resources == 0


# ---------------------------------------------------------------------------
# 3. Negative test for focus theft (HWND drift & desktop_name drift)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("drift_field", "drift_value"),
    [
        ("hwnd", 9999),
        ("desktop_name", "HijackedDesktop"),
    ],
)
def test_focus_theft_fails_closed_and_tears_down_cleanly(
    drift_field: str, drift_value: Any
) -> None:
    probe = _FakeFocusProbe(hwnd=3003, desktop_name="Default")
    mgr = HybridSessionManager()

    lease = mgr.acquire(backend="hdesk", focus_probe=probe)
    with pytest.raises(FocusViolationError), lease:
        lease.focus_browser()
        setattr(probe, drift_field, drift_value)
        lease.focus_native("hwnd-native-9")

    receipt = lease.receipt
    assert receipt is not None
    assert receipt.focus_stolen >= 1
    assert receipt.focus_intact is False
    assert receipt.ok is False
    assert receipt.teardown.leaked_resources == 0
    assert not lease.handoff.staging_root.exists()


# ---------------------------------------------------------------------------
# 4. Bidirectional file handoff + integrity, traversal, and size-limit checks
# ---------------------------------------------------------------------------


def test_bidirectional_file_handoff_and_negative_guards() -> None:
    channel = HybridHandoffChannel(session_id="sess-handoff", max_file_bytes=16)
    try:
        # Browser -> Native
        payload_in = b"hello-native"
        dl = channel.stage_browser_download("doc.txt", payload_in)
        assert dl.sha256 == hashlib.sha256(payload_in).hexdigest()
        native_path, xfer_in = channel.transfer_to_native(
            dl.transfer_id, expected_sha256=dl.sha256
        )
        assert native_path.read_bytes() == payload_in
        assert xfer_in.verified is True
        assert xfer_in.direction == "browser_to_native"

        # Native -> Browser
        payload_out = b"reply-browser"
        out = channel.stage_native_output("reply.txt", payload_out)
        upload_path, xfer_out = channel.transfer_to_browser_upload(
            out.transfer_id, expected_sha256=out.sha256
        )
        assert upload_path.read_bytes() == payload_out
        assert xfer_out.verified is True
        assert xfer_out.direction == "native_to_browser"

        # SHA-256 mismatch rejection
        bad_sha = "0" * 64
        with pytest.raises(IntegrityMismatchError):
            channel.transfer_to_native(dl.transfer_id, expected_sha256=bad_sha)
        with pytest.raises(IntegrityMismatchError):
            channel.transfer_to_browser_upload(out.transfer_id, expected_sha256=bad_sha)

        # Path-traversal, absolute path, drive letter, and NUL byte rejections
        for bad_name in ("../escape", "/etc/passwd", "C:foo", "a\x00b"):
            with pytest.raises(PathTraversalError):
                channel.stage_browser_download(bad_name, b"ok")
            with pytest.raises(PathTraversalError):
                channel.stage_native_output(bad_name, b"ok")

        # Size-limit rejection (> 16 bytes)
        with pytest.raises(HandoffSizeLimitError):
            channel.stage_browser_download("big.bin", b"x" * 17)
        with pytest.raises(HandoffSizeLimitError):
            channel.stage_native_output("big.bin", b"y" * 17)
    finally:
        channel.cleanup()
        assert not channel.staging_root.exists()


# ---------------------------------------------------------------------------
# 5. Clipboard handoff + SHA-256 verification + auto-clear on teardown
# ---------------------------------------------------------------------------


def test_clipboard_handoff_integrity_and_teardown_clear() -> None:
    clipboard = IsolatedClipboardBackend()
    channel = HybridHandoffChannel(session_id="sess-clip", clipboard=clipboard)
    probe = _FakeFocusProbe()

    with HybridSessionLease(
        backend="hdesk",
        focus_probe=probe,
        handoff_channel=channel,
    ) as lease:
        rec = lease.handoff.clipboard_handoff(
            "secret-token-123", from_surface="native", to_surface="browser"
        )
        text, read_rec = lease.handoff.clipboard_read(
            surface="browser", expected_sha256=rec.sha256
        )
        assert text == "secret-token-123"
        assert read_rec.verified is True

        with pytest.raises(IntegrityMismatchError):
            lease.handoff.clipboard_read(surface="browser", expected_sha256="f" * 64)

    assert clipboard.get_text() == ""
    assert lease.receipt is not None
    assert lease.receipt.ok is True
    assert lease.receipt.teardown.leaked_resources == 0


# ---------------------------------------------------------------------------
# 6. Hard Privacy Rail: staging_root inside git worktree is rejected fail-closed
# ---------------------------------------------------------------------------


def test_staging_root_inside_git_worktree_rejected_fail_closed() -> None:
    in_repo_staging = WORKTREE_ROOT / ".ops_test_hybrid_staging_forbidden"
    with pytest.raises(PrivatePathViolationError):
        HybridHandoffChannel(session_id="sess-priv", staging_root=in_repo_staging)
    assert not in_repo_staging.exists()


# ---------------------------------------------------------------------------
# 7. Coordinated teardown leak audit (normal, mid-session exception, closer error)
# ---------------------------------------------------------------------------


def test_teardown_normal_exit_lifo_and_zero_leaks() -> None:
    close_order: list[str] = []
    probe = _FakeFocusProbe()

    class _TrackingDesktop(IsolatedVirtualDesktopAdapter):
        def destroy_desktop(self, desktop_id: str) -> None:
            close_order.append("desktop")
            super().destroy_desktop(desktop_id)

    class _TrackingCdp(IsolatedCdpAdapter):
        def close_context(self, context_id: str) -> None:
            close_order.append("cdp")
            super().close_context(context_id)

    class _TrackingNative(IsolatedNativeWindowAdapter):
        def release_window(self, handle: str | int) -> None:
            close_order.append(f"native:{handle}")
            super().release_window(handle)

    desktop_adapter = _TrackingDesktop(backend="hdesk")
    cdp_adapter = _TrackingCdp()
    native_adapter = _TrackingNative()

    with HybridSessionLease(
        backend="hdesk",
        desktop_adapter=desktop_adapter,
        cdp_adapter=cdp_adapter,
        native_adapter=native_adapter,
        focus_probe=probe,
    ) as lease:
        staging_root = lease.handoff.staging_root
        assert staging_root.exists()
        lease.register_native_window("win-1")
        lease.register_process(999999, closer=lambda: close_order.append("process"))

    receipt = lease.receipt
    assert receipt is not None
    assert receipt.ok is True
    assert receipt.teardown.leaked_resources == 0
    assert not staging_root.exists()
    assert not desktop_adapter.open_desktops
    assert not cdp_adapter.open_contexts
    assert not native_adapter.attached_windows
    # LIFO order: process -> native -> cdp -> desktop
    assert close_order == ["process", "native:win-1", "cdp", "desktop"]


def test_teardown_runs_completely_on_mid_session_exception() -> None:
    probe = _FakeFocusProbe()
    lease = HybridSessionLease(backend="xvfb", focus_probe=probe)

    with pytest.raises(RuntimeError, match="boom-mid-session"), lease:
        staging_root = lease.handoff.staging_root
        lease.focus_browser()
        raise RuntimeError("boom-mid-session")

    receipt = lease.receipt
    assert receipt is not None
    assert receipt.ok is False
    assert receipt.teardown.leaked_resources == 0
    assert not staging_root.exists()


def test_teardown_closer_error_runs_remaining_and_reports_leak() -> None:
    probe = _FakeFocusProbe()
    ran_after_error: list[str] = []

    with HybridSessionLease(backend="hdesk", focus_probe=probe) as lease:
        staging_root = lease.handoff.staging_root
        lease.teardown_registry.register(
            resource_id="res:good-early",
            kind="native_window",
            closer=lambda: ran_after_error.append("good-early"),
        )

        def _failing_closer() -> None:
            raise RuntimeError("simulated-closer-failure")

        lease.teardown_registry.register(
            resource_id="res:broken-late",
            kind="native_window",
            closer=_failing_closer,
        )

    receipt = lease.receipt
    assert receipt is not None
    assert "good-early" in ran_after_error
    assert receipt.teardown.leaked_resources >= 1
    assert receipt.ok is False
    assert not staging_root.exists()


# ---------------------------------------------------------------------------
# 8. CLI live entrypoint tests (status, demo, verify)
# ---------------------------------------------------------------------------


def test_cli_cul_hybrid_status_demo_and_verify_json() -> None:
    status_proc = _run_cli("gh-hybrid", "status", "--json")
    assert status_proc.returncode == 0, status_proc.stderr
    status_data = json.loads(status_proc.stdout)
    assert status_data["ok"] is True
    assert "detected_backend" in status_data

    demo_proc = _run_cli("gh-hybrid", "demo", "--json")
    assert demo_proc.returncode == 0, demo_proc.stderr
    demo_data = json.loads(demo_proc.stdout)
    demo_receipt = validate_receipt_dict(demo_data)
    assert demo_receipt.schema_version == SCHEMA_VERSION
    assert demo_receipt.focus_stolen == 0
    assert demo_receipt.teardown.leaked_resources == 0
    assert demo_receipt.ok is True

    verify_proc = _run_cli("gh-hybrid", "verify", "--json")
    assert verify_proc.returncode == 0, verify_proc.stderr
    verify_data = json.loads(verify_proc.stdout)
    verify_receipt = validate_receipt_dict(verify_data)
    assert verify_receipt.schema_version == SCHEMA_VERSION
    assert verify_receipt.focus_stolen == 0
    assert verify_receipt.teardown.leaked_resources == 0
    assert verify_receipt.ok is True


# ---------------------------------------------------------------------------
# 9. validate_receipt_dict round-trip & malformed-receipt rejection
# ---------------------------------------------------------------------------


def test_validate_receipt_dict_round_trip_and_malformed_rejections() -> None:
    mgr = HybridSessionManager()
    receipt = mgr.run_demo_lifecycle(backend="hdesk")
    raw = receipt.to_dict()

    round_tripped = validate_receipt_dict(raw)
    assert round_tripped == receipt
    assert round_tripped.schema_version == SCHEMA_VERSION

    # Wrong schema_version
    bad_schema = dict(raw, schema_version="HybridSessionReceiptV999")
    with pytest.raises(ValueError, match="schema_version"):
        validate_receipt_dict(bad_schema)

    # bool fencing_token (Python bool is subclass of int; must be rejected)
    bad_token = dict(raw, fencing_token=True)
    with pytest.raises(ValueError, match="fencing_token"):
        validate_receipt_dict(bad_token)

    # Invalid backend
    bad_backend = dict(raw, backend="unsupported_wm")
    with pytest.raises(ValueError, match="backend"):
        validate_receipt_dict(bad_backend)

    # Missing required key
    missing_key = dict(raw)
    missing_key.pop("teardown")
    with pytest.raises(ValueError, match="teardown"):
        validate_receipt_dict(missing_key)


def test_cli_live_entrypoint_in_process_verify(capsys: pytest.CaptureFixture[str]) -> None:
    """Invoke fractalpus.cli.main directly to exercise the live CLI entrypoint."""
    from fractalpus import cli as fractalpus_cli

    rc = fractalpus_cli.main(["gh-hybrid", "verify", "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    validated = validate_receipt_dict(payload)
    assert validated.schema_version == SCHEMA_VERSION
    assert validated.ok is True
    assert validated.focus_stolen == 0
    assert validated.teardown.leaked_resources == 0

