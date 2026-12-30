"""Hybrid Browser + Native Desktop Session Lease and Manager.

Composes:
- :class:`fractalpus.ghost_hands.hdesk_barrier.DeterministicTeardownRegistry`
- :class:`fractalpus.ghost_hands.hdesk_barrier.ForegroundFocusGuard`
- :class:`fractalpus.ghost_hands.hybrid_session.handoff.HybridHandoffChannel`
- :class:`fractalpus.ghost_hands.hybrid_session.receipts.HybridSessionReceiptV1`

Default adapters are honestly simulated (``is_simulated=True``) and never
fabricate live OS I/O. Real OS adapters can be injected via the typed Protocols.
"""

from __future__ import annotations

import json
import sys
import threading
import time
import types
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from fractalpus.ghost_hands.hybrid_session.handoff import HybridHandoffChannel
from fractalpus.ghost_hands.hybrid_session.receipts import (
    VALID_BACKENDS,
    VALID_PROVENANCES,
    FocusSwitchRecord,
    HybridActionStep,
    HybridSessionReceiptV1,
    TeardownAudit,
    build_receipt,
)
from fractalpus.ghost_hands.hdesk_barrier import (
    DeterministicTeardownRegistry,
    FocusViolationError,
    ForegroundFocusGuard,
    ForegroundFocusProbe,
)

__all__ = [
    "BrowserCdpAdapter",
    "DesktopBackendSpec",
    "HybridSessionError",
    "HybridSessionLease",
    "HybridSessionManager",
    "IsolatedCdpAdapter",
    "IsolatedNativeWindowAdapter",
    "IsolatedVirtualDesktopAdapter",
    "NativeWindowAdapter",
    "VirtualDesktopAdapter",
    "describe_desktop_backend",
    "detect_desktop_backend",
]

_BACKEND_SPECS: dict[str, tuple[str, str]] = {
    "hdesk": ("win32", "Win32 HDESK isolated desktop station"),
    "xvfb": ("linux", "Xvfb isolated X11 virtual framebuffer"),
    "macos_spaces": ("darwin", "macOS isolated Space / virtual display"),
    "isolated_virtual": ("cross-platform", "In-process isolated virtual desktop"),
}


class HybridSessionError(RuntimeError):
    """Raised when a hybrid browser+native session lease encounters an error."""


@dataclass(frozen=True)
class DesktopBackendSpec:
    """Metadata describing a desktop isolation backend."""

    backend: str
    platform: str
    isolation_mechanism: str
    is_simulated: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "platform": self.platform,
            "isolation_mechanism": self.isolation_mechanism,
            "is_simulated": self.is_simulated,
        }


def detect_desktop_backend(
    preferred: str | None = None,
    *,
    platform_name: str | None = None,
) -> str:
    """Detect or validate the desktop isolation backend for the host platform."""
    if preferred is not None:
        if preferred not in VALID_BACKENDS:
            raise ValueError(
                f"Invalid desktop backend {preferred!r}; expected one of {sorted(VALID_BACKENDS)}"
            )
        return preferred

    plat = (platform_name or sys.platform).lower()
    if plat == "win32":
        return "hdesk"
    if plat == "darwin":
        return "macos_spaces"
    return "xvfb"


def describe_desktop_backend(
    backend: str,
    *,
    is_simulated: bool = True,
) -> DesktopBackendSpec:
    """Return a structured :class:`DesktopBackendSpec` for *backend*."""
    if backend not in VALID_BACKENDS:
        raise ValueError(
            f"Invalid desktop backend {backend!r}; expected one of {sorted(VALID_BACKENDS)}"
        )
    plat, mechanism = _BACKEND_SPECS[backend]
    return DesktopBackendSpec(
        backend=backend,
        platform=plat,
        isolation_mechanism=mechanism,
        is_simulated=bool(is_simulated),
    )


class VirtualDesktopAdapter(Protocol):
    """Protocol for creating and destroying an isolated virtual desktop."""

    backend: str
    is_simulated: bool

    def create_desktop(self, session_id: str) -> str: ...

    def destroy_desktop(self, desktop_id: str) -> None: ...


class BrowserCdpAdapter(Protocol):
    """Protocol for managing a browser CDP context inside an isolated desktop."""

    is_simulated: bool

    def open_context(self, session_id: str, desktop_id: str) -> str: ...

    def focus_target(self, target_id: str) -> None: ...

    def execute_action(
        self,
        target_id: str,
        action: str,
        params: Mapping[str, Any],
    ) -> dict[str, Any]: ...

    def close_context(self, context_id: str) -> None: ...


class NativeWindowAdapter(Protocol):
    """Protocol for attaching and driving native desktop windows."""

    is_simulated: bool

    def attach_window(
        self,
        session_id: str,
        desktop_id: str,
        handle: str | int,
    ) -> str: ...

    def focus_window(self, handle: str | int) -> None: ...

    def execute_action(
        self,
        handle: str | int,
        action: str,
        params: Mapping[str, Any],
    ) -> dict[str, Any]: ...

    def release_window(self, handle: str | int) -> None: ...


class IsolatedVirtualDesktopAdapter:
    """Honest in-memory simulated virtual desktop adapter (``is_simulated=True``)."""

    is_simulated: bool = True

    def __init__(self, backend: str = "hdesk") -> None:
        if backend not in VALID_BACKENDS:
            raise ValueError(
                f"Invalid desktop backend {backend!r}; expected one of {sorted(VALID_BACKENDS)}"
            )
        self.backend = backend
        self._open_desktops: set[str] = set()

    @property
    def open_desktops(self) -> frozenset[str]:
        return frozenset(self._open_desktops)

    def create_desktop(self, session_id: str) -> str:
        desktop_id = f"{self.backend}:{session_id}"
        self._open_desktops.add(desktop_id)
        return desktop_id

    def destroy_desktop(self, desktop_id: str) -> None:
        self._open_desktops.discard(desktop_id)


class IsolatedCdpAdapter:
    """Honest in-memory simulated browser CDP adapter (``is_simulated=True``)."""

    is_simulated: bool = True

    def __init__(self) -> None:
        self._open_contexts: set[str] = set()
        self.actions: list[dict[str, Any]] = []
        self.focused_targets: list[str] = []

    @property
    def open_contexts(self) -> frozenset[str]:
        return frozenset(self._open_contexts)

    def open_context(self, session_id: str, desktop_id: str) -> str:
        context_id = f"cdp:{session_id}"
        self._open_contexts.add(context_id)
        return context_id

    def focus_target(self, target_id: str) -> None:
        self.focused_targets.append(target_id)

    def execute_action(
        self,
        target_id: str,
        action: str,
        params: Mapping[str, Any],
    ) -> dict[str, Any]:
        record = {
            "target_id": target_id,
            "action": action,
            "params": dict(params),
            "simulated": True,
        }
        self.actions.append(record)
        return {"ok": True, "action": action, "target_id": target_id, "simulated": True}

    def close_context(self, context_id: str) -> None:
        self._open_contexts.discard(context_id)


class IsolatedNativeWindowAdapter:
    """Honest in-memory simulated native window adapter (``is_simulated=True``)."""

    is_simulated: bool = True

    def __init__(self) -> None:
        self._attached_windows: set[str] = set()
        self.actions: list[dict[str, Any]] = []
        self.focused_windows: list[str] = []

    @property
    def attached_windows(self) -> frozenset[str]:
        return frozenset(self._attached_windows)

    def attach_window(
        self,
        session_id: str,
        desktop_id: str,
        handle: str | int,
    ) -> str:
        key = str(handle)
        self._attached_windows.add(key)
        return key

    def focus_window(self, handle: str | int) -> None:
        self.focused_windows.append(str(handle))

    def execute_action(
        self,
        handle: str | int,
        action: str,
        params: Mapping[str, Any],
    ) -> dict[str, Any]:
        key = str(handle)
        record = {
            "handle": key,
            "action": action,
            "params": dict(params),
            "simulated": True,
        }
        self.actions.append(record)
        return {"ok": True, "action": action, "handle": key, "simulated": True}

    def release_window(self, handle: str | int) -> None:
        self._attached_windows.discard(str(handle))


class HybridSessionLease:
    """Lifecycle-managed hybrid browser (CDP) + native desktop session lease."""

    def __init__(
        self,
        *,
        session_id: str | None = None,
        backend: str | None = None,
        fencing_token: int = 1,
        desktop_adapter: VirtualDesktopAdapter | None = None,
        cdp_adapter: BrowserCdpAdapter | None = None,
        native_adapter: NativeWindowAdapter | None = None,
        focus_probe: ForegroundFocusProbe | None = None,
        handoff_channel: HybridHandoffChannel | None = None,
        staging_root: str | Path | None = None,
        max_file_bytes: int | None = 64 * 1024 * 1024,
        provenance: str | None = None,
        auto_restore_focus: bool = True,
        on_close_callback: Callable[[str], None] | None = None,
    ) -> None:
        if type(fencing_token) is not int or fencing_token < 1:
            raise ValueError(
                f"fencing_token must be an int >= 1, got {fencing_token!r}"
            )

        self._session_id = session_id or f"hybrid-{uuid.uuid4().hex[:12]}"
        resolved_backend = detect_desktop_backend(backend)
        self._desktop_adapter: VirtualDesktopAdapter = (
            desktop_adapter or IsolatedVirtualDesktopAdapter(backend=resolved_backend)
        )
        self._backend = self._desktop_adapter.backend
        self._cdp_adapter: BrowserCdpAdapter = cdp_adapter or IsolatedCdpAdapter()
        self._native_adapter: NativeWindowAdapter = (
            native_adapter or IsolatedNativeWindowAdapter()
        )
        self._fencing_token = fencing_token
        self._simulated = bool(
            self._desktop_adapter.is_simulated
            or self._cdp_adapter.is_simulated
            or self._native_adapter.is_simulated
        )
        resolved_provenance = (
            provenance
            if provenance is not None
            else ("dry_run" if self._simulated else "live_execution")
        )
        if resolved_provenance not in VALID_PROVENANCES:
            raise ValueError(
                f"Invalid provenance {resolved_provenance!r}; expected one of {sorted(VALID_PROVENANCES)}"
            )
        if self._simulated and resolved_provenance == "live_execution":
            raise ValueError(
                "Simulated adapters cannot produce provenance='live_execution'; "
                "use 'dry_run' or 'synthetic_test'"
            )
        self._provenance = resolved_provenance

        self._teardown = DeterministicTeardownRegistry()
        self._focus_guard = ForegroundFocusGuard(
            probe=focus_probe,
            fail_closed=True,
            auto_restore=auto_restore_focus,
        )
        self._handoff = (
            handoff_channel
            if handoff_channel is not None
            else HybridHandoffChannel(
                session_id=self._session_id,
                staging_root=staging_root,
                max_file_bytes=max_file_bytes,
            )
        )
        self._on_close_callback = on_close_callback

        self._desktop_id: str | None = None
        self._cdp_context_id: str | None = None
        self._attached_windows: dict[str, str] = {}
        self._current_surface: str = "none"
        self._steps: list[HybridActionStep] = []
        self._focus_switches: list[FocusSwitchRecord] = []
        self._focus_stolen: int = 0
        self._last_error: str | None = None
        self._last_handoff_cleanup: dict[str, Any] | None = None
        self._started_at: float = time.time()
        self._is_open: bool = False
        self._is_closed: bool = False
        self._receipt: HybridSessionReceiptV1 | None = None

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def backend(self) -> str:
        return self._backend

    @property
    def desktop_id(self) -> str | None:
        return self._desktop_id

    @property
    def fencing_token(self) -> int:
        return self._fencing_token

    @property
    def simulated(self) -> bool:
        return self._simulated

    @property
    def provenance(self) -> str:
        return self._provenance

    @property
    def handoff(self) -> HybridHandoffChannel:
        return self._handoff

    @property
    def teardown_registry(self) -> DeterministicTeardownRegistry:
        return self._teardown

    @property
    def focus_guard(self) -> ForegroundFocusGuard:
        return self._focus_guard

    @property
    def is_open(self) -> bool:
        return self._is_open

    @property
    def receipt(self) -> HybridSessionReceiptV1 | None:
        return self._receipt

    def _require_open(self) -> None:
        if not self._is_open or self._is_closed:
            raise HybridSessionError(
                f"HybridSessionLease {self._session_id!r} is not open"
            )

    def _close_handoff(self) -> dict[str, Any]:
        result = self._handoff.cleanup()
        self._last_handoff_cleanup = result
        errors = result.get("errors") or []
        if errors:
            raise HybridSessionError("; ".join(str(e) for e in errors))
        return result

    def open(self) -> HybridSessionLease:
        """Open the isolated desktop, handoff channel, and browser CDP context."""
        if self._is_open:
            return self
        if self._is_closed:
            raise HybridSessionError(
                f"Cannot reopen closed HybridSessionLease {self._session_id!r}"
            )

        try:
            self._started_at = time.time()
            self._focus_guard.capture_baseline()

            desktop_id = self._desktop_adapter.create_desktop(self._session_id)
            self._desktop_id = desktop_id
            desktop_kind = "hdesk" if self._backend == "hdesk" else "desktop"
            self._teardown.register(
                resource_id=f"{desktop_kind}:{desktop_id}",
                kind=desktop_kind,
                closer=lambda d=desktop_id: self._desktop_adapter.destroy_desktop(d),
                metadata={"desktop_id": desktop_id, "backend": self._backend},
            )

            self._teardown.register(
                resource_id=f"handoff:{self._session_id}",
                kind="handoff_staging",
                closer=self._close_handoff,
                metadata={"staging_root": str(self._handoff.staging_root)},
            )

            context_id = self._cdp_adapter.open_context(self._session_id, desktop_id)
            self._cdp_context_id = context_id
            self._teardown.register_browser_tab(
                target_id=context_id,
                closer=lambda cid=context_id: self._cdp_adapter.close_context(cid),
                managed_by_swarm=True,
                tab_group_name=f"hybrid:{self._session_id}",
            )
        except BaseException as exc:
            if self._last_error is None:
                self._last_error = f"{type(exc).__name__}: {exc}"
            self.close(reason=f"open_failed:{type(exc).__name__}")
            raise

        self._is_open = True
        return self

    def __enter__(self) -> HybridSessionLease:  # noqa: PYI034
        return self.open()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        _tb: types.TracebackType | None,
    ) -> None:
        if exc is not None and exc_type is not None and self._last_error is None:
            self._last_error = f"{exc_type.__name__}: {exc}"
        reason = f"exception:{exc_type.__name__}" if exc_type is not None else "completed"
        self.close(reason=reason)

    def register_process(
        self,
        pid: int,
        *,
        closer: Callable[[], Any] | None = None,
    ) -> None:
        """Register a spawned process by exact numeric PID for LIFO teardown."""
        self._teardown.register_process(pid, lane_id=self._session_id, closer=closer)

    def register_native_window(self, handle: str | int) -> str:
        """Attach a native window handle to this session (idempotent per handle)."""
        self._require_open()
        assert self._desktop_id is not None
        key = str(handle)
        if key in self._attached_windows:
            return self._attached_windows[key]
        attached_id = self._native_adapter.attach_window(
            self._session_id, self._desktop_id, handle
        )
        self._attached_windows[key] = attached_id
        self._teardown.register(
            resource_id=f"native_window:{key}",
            kind="native_window",
            closer=lambda h=handle: self._native_adapter.release_window(h),
            metadata={"handle": key, "attached_id": attached_id},
        )
        return attached_id

    def _verify_focus(
        self,
        *,
        from_surface: str,
        to_surface: str,
        target_id: str,
    ) -> FocusSwitchRecord:
        try:
            self._focus_guard.verify(
                lane_id=self._session_id,
                surface_kind=to_surface,
            )
        except FocusViolationError as exc:
            self._focus_stolen += 1
            self._last_error = str(exc)
            record = FocusSwitchRecord(
                sequence=len(self._focus_switches),
                from_surface=from_surface,
                to_surface=to_surface,
                target_id=target_id,
                focus_intact=False,
                primary_desktop_changed=True,
                restored=exc.receipt.restored,
                violation_reason=exc.receipt.violation_reason,
                timestamp=time.time(),
            )
            self._focus_switches.append(record)
            raise

        record = FocusSwitchRecord(
            sequence=len(self._focus_switches),
            from_surface=from_surface,
            to_surface=to_surface,
            target_id=target_id,
            focus_intact=True,
            primary_desktop_changed=False,
            restored=False,
            timestamp=time.time(),
        )
        self._focus_switches.append(record)
        return record

    def focus_browser(self, target_id: str | None = None) -> FocusSwitchRecord:
        """Switch logical focus to the browser CDP surface and verify focus integrity."""
        self._require_open()
        tid = target_id or self._cdp_context_id or f"cdp:{self._session_id}"
        from_surface = self._current_surface
        adapter_exc: BaseException | None = None
        try:
            self._cdp_adapter.focus_target(tid)
        except BaseException as exc:
            adapter_exc = exc
            raise
        finally:
            if adapter_exc is not None:
                try:
                    self._verify_focus(
                        from_surface=from_surface,
                        to_surface="browser",
                        target_id=tid,
                    )
                except FocusViolationError:
                    pass
        record = self._verify_focus(
            from_surface=from_surface,
            to_surface="browser",
            target_id=tid,
        )
        self._current_surface = "browser"
        return record

    def focus_native(self, handle: str | int) -> FocusSwitchRecord:
        """Switch logical focus to a native window and verify focus integrity."""
        self._require_open()
        self.register_native_window(handle)
        from_surface = self._current_surface
        adapter_exc: BaseException | None = None
        try:
            self._native_adapter.focus_window(handle)
        except BaseException as exc:
            adapter_exc = exc
            raise
        finally:
            if adapter_exc is not None:
                try:
                    self._verify_focus(
                        from_surface=from_surface,
                        to_surface="native",
                        target_id=str(handle),
                    )
                except FocusViolationError:
                    pass
        record = self._verify_focus(
            from_surface=from_surface,
            to_surface="native",
            target_id=str(handle),
        )
        self._current_surface = "native"
        return record

    def switch_focus(
        self,
        surface: str,
        target_id: str | int | None = None,
    ) -> FocusSwitchRecord:
        """Switch focus to ``browser``/``cdp`` or ``native``."""
        norm = surface.strip().lower()
        if norm in {"browser", "cdp"}:
            return self.focus_browser(
                str(target_id) if target_id is not None else None
            )
        if norm == "native":
            if target_id is None:
                raise ValueError("target_id (window handle) is required for native focus")
            return self.focus_native(target_id)
        raise ValueError(
            f"Unsupported surface {surface!r}; expected 'browser', 'cdp', or 'native'"
        )

    def execute_cdp_step(
        self,
        action: str,
        params: Mapping[str, Any] | None = None,
    ) -> HybridActionStep:
        """Execute a browser CDP action step and verify foreground focus integrity."""
        self._require_open()
        target_id = self._cdp_context_id or f"cdp:{self._session_id}"
        t0 = time.monotonic()
        adapter_exc: BaseException | None = None
        try:
            result = self._cdp_adapter.execute_action(target_id, action, params or {})
        except BaseException as exc:
            adapter_exc = exc
            raise
        finally:
            if adapter_exc is not None:
                try:
                    self._verify_focus(
                        from_surface=self._current_surface,
                        to_surface="browser",
                        target_id=target_id,
                    )
                except FocusViolationError:
                    pass
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self._verify_focus(
            from_surface=self._current_surface,
            to_surface="browser",
            target_id=target_id,
        )
        self._current_surface = "browser"
        step_ok = result.get("ok", True) is True
        step_error = result.get("error")
        if not step_ok and self._last_error is None:
            self._last_error = (
                str(step_error) if step_error is not None else f"cdp step {action!r} failed"
            )
        step = HybridActionStep(
            step_index=len(self._steps),
            surface="cdp",
            action=action,
            target_id=target_id,
            status="ok" if step_ok else "error",
            simulated=self._simulated,
            provenance=self._provenance,
            elapsed_ms=elapsed_ms,
            detail=json.dumps(dict(result), sort_keys=True),
            error=str(step_error) if step_error is not None else None,
        )
        self._steps.append(step)
        return step

    def execute_native_step(
        self,
        handle: str | int,
        action: str,
        params: Mapping[str, Any] | None = None,
    ) -> HybridActionStep:
        """Execute a native window action step and verify foreground focus integrity."""
        self._require_open()
        self.register_native_window(handle)
        t0 = time.monotonic()
        adapter_exc: BaseException | None = None
        try:
            result = self._native_adapter.execute_action(handle, action, params or {})
        except BaseException as exc:
            adapter_exc = exc
            raise
        finally:
            if adapter_exc is not None:
                try:
                    self._verify_focus(
                        from_surface=self._current_surface,
                        to_surface="native",
                        target_id=str(handle),
                    )
                except FocusViolationError:
                    pass
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self._verify_focus(
            from_surface=self._current_surface,
            to_surface="native",
            target_id=str(handle),
        )
        self._current_surface = "native"
        step_ok = result.get("ok", True) is True
        step_error = result.get("error")
        if not step_ok and self._last_error is None:
            self._last_error = (
                str(step_error)
                if step_error is not None
                else f"native step {action!r} failed"
            )
        step = HybridActionStep(
            step_index=len(self._steps),
            surface="native",
            action=action,
            target_id=str(handle),
            status="ok" if step_ok else "error",
            simulated=self._simulated,
            provenance=self._provenance,
            elapsed_ms=elapsed_ms,
            detail=json.dumps(dict(result), sort_keys=True),
            error=str(step_error) if step_error is not None else None,
        )
        self._steps.append(step)
        return step

    def close(self, reason: str = "completed") -> HybridSessionReceiptV1:
        """Deterministically tear down all session resources and emit a receipt."""
        if self._is_closed and self._receipt is not None:
            return self._receipt

        try:
            report = self._teardown.teardown_all(reason=reason)
            if self._last_handoff_cleanup is None or self._handoff.staging_root.exists():
                self._last_handoff_cleanup = self._handoff.cleanup()

            handoff_cleanup = self._last_handoff_cleanup or {}
            handoff_errors = list(handoff_cleanup.get("errors") or [])
            clipboard_cleared = bool(handoff_cleanup.get("clipboard_cleared", True))

            temp_dirs_remaining = 1 if self._handoff.staging_root.exists() else 0
            processes_remaining = sum(
                1
                for e in report.entries
                if e.status == "ERROR" and e.kind == "process"
            )
            desktops_remaining = sum(
                1
                for e in report.entries
                if e.status == "ERROR" and e.kind in {"hdesk", "desktop"}
            )
            handles_remaining = sum(
                1
                for e in report.entries
                if e.status == "ERROR" and e.kind not in {"process", "hdesk", "desktop"}
            )
            extra_handoff_errors = (
                len(handoff_errors)
                if not any(
                    e.status == "ERROR" and e.kind == "handoff_staging"
                    for e in report.entries
                )
                else 0
            )
            total_errors = report.errors + extra_handoff_errors
            leaked_resources = total_errors + temp_dirs_remaining
            leaked_details = (
                tuple(
                    f"{e.resource_id}: {e.error}"
                    for e in report.entries
                    if e.status == "ERROR"
                )
                + (
                    tuple(f"handoff:{self._session_id}: {err}" for err in handoff_errors)
                    if extra_handoff_errors
                    else ()
                )
                + (("staging_dir_still_exists",) if temp_dirs_remaining else ())
            )
            clean_teardown = (
                total_errors == 0 and leaked_resources == 0 and clipboard_cleared
            )

            teardown_audit = TeardownAudit(
                reason=reason,
                resources_registered=len(report.entries),
                resources_closed=sum(1 for e in report.entries if e.status == "CLOSED"),
                user_tabs_preserved=report.user_tabs_preserved,
                errors=total_errors,
                leaked_resources=leaked_resources,
                leaked_details=leaked_details,
                temp_dirs_remaining=temp_dirs_remaining,
                processes_remaining=processes_remaining,
                desktops_remaining=desktops_remaining,
                handles_remaining=handles_remaining,
                entries=tuple(e.to_dict() for e in report.entries),
                clipboard_cleared=clipboard_cleared,
                teardown_errors=leaked_details,
                clean_teardown=clean_teardown,
            )

            has_failed_steps = any(s.status != "ok" for s in self._steps)
            ok = (
                self._focus_stolen == 0
                and leaked_resources == 0
                and clean_teardown
                and not has_failed_steps
                and self._last_error is None
            )
            self._receipt = build_receipt(
                session_id=self._session_id,
                backend=self._backend,
                desktop_id=self._desktop_id or f"{self._backend}:unopened",
                fencing_token=self._fencing_token,
                provenance=self._provenance,
                simulated=self._simulated,
                ok=ok,
                focus_stolen=self._focus_stolen,
                focus_intact=(self._focus_stolen == 0),
                steps=tuple(self._steps),
                focus_switches=tuple(self._focus_switches),
                handoffs=self._handoff.records,
                teardown=teardown_audit,
                started_at=self._started_at,
                completed_at=time.time(),
                error=self._last_error,
            )
            self._is_open = False
            self._is_closed = True
        finally:
            self._is_open = False
            self._is_closed = True
            if self._on_close_callback is not None:
                self._on_close_callback(self._session_id)

        return self._receipt


class HybridSessionManager:
    """Thread-safe factory and lifecycle coordinator for :class:`HybridSessionLease`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next_fencing_token: int = 1
        self._active_leases: dict[str, HybridSessionLease] = {}
        self._reserved_ids: set[str] = set()

    def _on_lease_closed(self, session_id: str, fencing_token: int) -> None:
        with self._lock:
            current = self._active_leases.get(session_id)
            if current is not None and current.fencing_token == fencing_token:
                self._active_leases.pop(session_id, None)

    def acquire(
        self,
        *,
        session_id: str | None = None,
        backend: str | None = None,
        **kwargs: Any,
    ) -> HybridSessionLease:
        """Create a new :class:`HybridSessionLease` with a monotonic fencing token."""
        resolved_session_id = session_id or f"hybrid-{uuid.uuid4().hex[:12]}"
        with self._lock:
            if (
                resolved_session_id in self._active_leases
                or resolved_session_id in self._reserved_ids
            ):
                raise HybridSessionError(
                    f"Duplicate active session_id {resolved_session_id!r}"
                )
            token = self._next_fencing_token
            self._next_fencing_token += 1
            self._reserved_ids.add(resolved_session_id)

        user_cb = kwargs.pop("on_close_callback", None)

        def _combined_cb(sid: str) -> None:
            self._on_lease_closed(sid, token)
            if user_cb is not None:
                user_cb(sid)

        try:
            lease = HybridSessionLease(
                session_id=resolved_session_id,
                backend=backend,
                fencing_token=token,
                on_close_callback=_combined_cb,
                **kwargs,
            )
        except BaseException:
            with self._lock:
                self._reserved_ids.discard(resolved_session_id)
            raise

        with self._lock:
            self._reserved_ids.discard(resolved_session_id)
            self._active_leases[lease.session_id] = lease
        return lease

    def run_demo_lifecycle(
        self,
        *,
        backend: str | None = None,
        provenance: str = "dry_run",
    ) -> HybridSessionReceiptV1:
        """Execute a full end-to-end hybrid browser+native lifecycle and return its receipt."""
        with self.acquire(backend=backend, provenance=provenance) as lease:
            lease.focus_browser()
            lease.execute_cdp_step("download_file", {"filename": "report.txt"})
            dl = lease.handoff.stage_browser_download(
                "report.txt", b"hello hybrid world"
            )
            native_path, _ = lease.handoff.transfer_to_native(
                dl.transfer_id, expected_sha256=dl.sha256
            )
            lease.focus_native("win-editor-1")
            lease.execute_native_step(
                "win-editor-1", "edit_document", {"path": native_path.name}
            )
            clip = lease.handoff.clipboard_handoff(
                "edited-summary-token",
                from_surface="native",
                to_surface="browser",
            )
            out = lease.handoff.stage_native_output(
                "report_edited.txt", b"hello hybrid world [edited]"
            )
            up_path, _ = lease.handoff.transfer_to_browser_upload(
                out.transfer_id, expected_sha256=out.sha256
            )
            lease.focus_browser()
            clip_text, _ = lease.handoff.clipboard_read(
                surface="browser", expected_sha256=clip.sha256
            )
            lease.execute_cdp_step(
                "upload_file", {"filename": up_path.name, "summary": clip_text}
            )

        assert lease.receipt is not None
        return lease.receipt

    def status(self) -> dict[str, Any]:
        """Return honest host and manager status metadata."""
        detected = detect_desktop_backend()
        spec = describe_desktop_backend(detected, is_simulated=True)
        with self._lock:
            active_count = len(self._active_leases)
            issued_tokens = self._next_fencing_token - 1
        return {
            "platform": sys.platform,
            "detected_backend": detected,
            "backend_spec": spec.to_dict(),
            "active_leases": active_count,
            "issued_fencing_tokens": issued_tokens,
            "privacy_rail_active": True,
            "capabilities": {
                "isolated_simulated_default": True,
                "focus_guard_fail_closed": True,
                "deterministic_lifo_teardown": True,
                "sha256_verified_handoff": True,
            },
        }
