"""Hardware Studio Session Runner for Ghost Hands (YQ-1, Issue #7646).

Orchestrates multi-seat Canon Law 1 hardware-driven studio sessions across:
  - 3D scene authoring desktop seat (``scene_3d``)
  - Digital audio workstation desktop seat (``daw_audio``)
  - Parallel private asset browser seat(s) (``asset_browser``)

Invariants:
- 100% pure-Python stdlib; zero external runtime dependencies.
- Strictly app-agnostic: zero hardcoded vendor/application names.
- Canon Law 1 enforced on every step via :class:`HardwareChoreographer`.
- Stage B (#5610) remains paused and cannot be activated or auto-launched.
- Honest verification labeling: ``verification_mode`` is ``"live_verified"`` ONLY
  when every executed seat adapter reports ``is_live_hardware=True``; otherwise
  ``"unit_verified"``.
- Preserves ``desktop_lease_id``, ``isolated_desktop``, and ``focus_steal_allowed``
  metadata on every :class:`StudioSeatReceipt`.
- Zero ``INVENTED_CAP`` concurrency constants and zero machine-local paths/usernames.
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.hardware_action_telemetry_ledger import (
    HardwareActionTelemetryLedger,
    NonHardwareActionRejectedError,
)
from fractalpus.ghost_hands.hardware_choreographer import (
    STAGE_B_PAUSED,
    BannedShortcutViolation,
    ChoreographyReport,
    ChoreographyStatus,
    ChoreographyStep,
    ChoreographyStepReceipt,
    DispatchFn,
    HardwareChoreographer,
    HardwareInputKind,
    ObserveFn,
    PerceptualFrame,
    StageBPausedError,
    assert_stage_b_not_activated,
    check_hardware_input_purity,
)
from fractalpus.ghost_hands.studio_session_determinism_verifier import (
    StudioDeterminismReceipt,
    StudioSessionEvent,
    verify_studio_session_determinism,
)

__all__ = [
    "STAGE_B_PAUSED",
    "BannedShortcutViolation",
    "ChoreographyReport",
    "ChoreographyStatus",
    "ChoreographyStep",
    "ChoreographyStepReceipt",
    "HardwareInputKind",
    "HardwareStudioSessionRunner",
    "PerceptualFrame",
    "StageBPausedError",
    "StudioDeterminismReceipt",
    "StudioSeatAdapter",
    "StudioSeatReceipt",
    "StudioSeatSpec",
    "StudioSessionEvent",
    "StudioSessionReport",
    "StudioSessionStatus",
    "StudioTrackKind",
    "build_default_studio_session_specs",
    "check_hardware_input_purity",
    "run_studio_session",
    "verify_studio_session_determinism",
]


class StudioTrackKind(str, Enum):
    """Supported generic studio session track roles."""

    SCENE_3D = "scene_3d"
    DAW_AUDIO = "daw_audio"
    ASSET_BROWSER = "asset_browser"


class StudioSessionStatus(str, Enum):
    """Terminal status for a studio seat or full studio session."""

    VERIFIED = "verified"
    PARTIAL_FAILURE = "partial_failure"
    NO_DELTA_ABORTED = "no_delta_aborted"
    REJECTED_BYPASS = "rejected_bypass"
    STAGE_B_PAUSED = "stage_b_paused"
    ERROR = "error"


@dataclass(frozen=True)
class StudioSeatSpec:
    """Declarative specification for one isolated hardware studio seat."""

    seat_id: str
    track: StudioTrackKind | str
    desktop_lease_id: str
    window_title: str
    steps: tuple[ChoreographyStep, ...]
    isolated_desktop: bool = True
    focus_steal_allowed: bool = False
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class StudioSeatAdapter:
    """Per-seat observation and OS hardware dispatch adapter."""

    observe: ObserveFn
    dispatch: DispatchFn
    is_live_hardware: bool = False


@dataclass(frozen=True)
class StudioSeatReceipt:
    """Immutable execution receipt for a single studio seat."""

    seat_id: str
    track: str
    desktop_lease_id: str
    isolated_desktop: bool
    focus_steal_allowed: bool
    status: StudioSessionStatus
    report: ChoreographyReport | None
    verification_mode: str
    matched_rules: tuple[str, ...] = ()
    error: str = ""
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "track": self.track,
            "desktop_lease_id": self.desktop_lease_id,
            "isolated_desktop": self.isolated_desktop,
            "focus_steal_allowed": self.focus_steal_allowed,
            "status": self.status.value,
            "report": self.report.to_dict() if self.report is not None else None,
            "verification_mode": self.verification_mode,
            "matched_rules": list(self.matched_rules),
            "error": self.error,
            "elapsed_ms": round(self.elapsed_ms, 3),
        }


@dataclass(frozen=True)
class StudioSessionReport:
    """Aggregate report across all seats in a hardware studio session."""

    session_id: str
    status: StudioSessionStatus
    verification_mode: str
    seat_receipts: tuple[StudioSeatReceipt, ...]
    stage_b_paused: bool = STAGE_B_PAUSED
    total_steps: int = 0
    verified_steps: int = 0
    elapsed_ms: float = 0.0
    determinism_receipt: StudioDeterminismReceipt | None = None

    @property
    def ok(self) -> bool:
        return self.status is StudioSessionStatus.VERIFIED

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "status": self.status.value,
            "ok": self.ok,
            "verification_mode": self.verification_mode,
            "stage_b_paused": self.stage_b_paused,
            "total_steps": self.total_steps,
            "verified_steps": self.verified_steps,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "determinism_receipt": (
                self.determinism_receipt.to_dict()
                if self.determinism_receipt is not None
                else None
            ),
            "seat_receipts": [receipt.to_dict() for receipt in self.seat_receipts],
        }


def build_default_studio_session_specs(
    *,
    session_prefix: str = "studio",
    scene_window_title: str = "3D Scene Studio",
    daw_window_title: str = "Audio Studio",
    browser_window_title: str = "Asset Browser",
) -> tuple[StudioSeatSpec, ...]:
    """Build a default 3-track studio session spec using pure OS hardware inputs."""
    scene_seat = StudioSeatSpec(
        seat_id=f"{session_prefix}-scene-3d-1",
        track=StudioTrackKind.SCENE_3D,
        desktop_lease_id=f"{session_prefix}-lease-scene-3d-1",
        window_title=scene_window_title,
        steps=(
            ChoreographyStep(
                step_id="scene_focus_viewport",
                kind=HardwareInputKind.MOUSE_CLICK,
                params={"x": 640, "y": 360, "button": "left"},
                metadata={"track": StudioTrackKind.SCENE_3D.value, "action": "focus_viewport"},
            ),
            ChoreographyStep(
                step_id="scene_orbit_drag",
                kind=HardwareInputKind.MOUSE_DRAG,
                params={"x1": 640, "y1": 360, "x2": 760, "y2": 320, "button": "middle"},
                metadata={"track": StudioTrackKind.SCENE_3D.value, "action": "orbit_camera"},
            ),
            ChoreographyStep(
                step_id="scene_save_shortcut",
                kind=HardwareInputKind.KEY_CHORD,
                params={"keys": ["ctrl", "s"]},
                metadata={"track": StudioTrackKind.SCENE_3D.value, "action": "save_scene"},
            ),
        ),
        isolated_desktop=True,
        focus_steal_allowed=False,
    )

    daw_seat = StudioSeatSpec(
        seat_id=f"{session_prefix}-daw-audio-1",
        track=StudioTrackKind.DAW_AUDIO,
        desktop_lease_id=f"{session_prefix}-lease-daw-audio-1",
        window_title=daw_window_title,
        steps=(
            ChoreographyStep(
                step_id="daw_focus_timeline",
                kind=HardwareInputKind.MOUSE_CLICK,
                params={"x": 500, "y": 280, "button": "left"},
                metadata={"track": StudioTrackKind.DAW_AUDIO.value, "action": "focus_timeline"},
            ),
            ChoreographyStep(
                step_id="daw_transport_play",
                kind=HardwareInputKind.KEY_PRESS,
                params={"key": "space"},
                metadata={"track": StudioTrackKind.DAW_AUDIO.value, "action": "transport_play"},
            ),
            ChoreographyStep(
                step_id="daw_transport_stop",
                kind=HardwareInputKind.KEY_PRESS,
                params={"key": "space"},
                metadata={"track": StudioTrackKind.DAW_AUDIO.value, "action": "transport_stop"},
            ),
        ),
        isolated_desktop=True,
        focus_steal_allowed=False,
    )

    browser_seat = StudioSeatSpec(
        seat_id=f"{session_prefix}-asset-browser-1",
        track=StudioTrackKind.ASSET_BROWSER,
        desktop_lease_id=f"{session_prefix}-lease-asset-browser-1",
        window_title=browser_window_title,
        steps=(
            ChoreographyStep(
                step_id="browser_focus_search_bar",
                kind=HardwareInputKind.KEY_CHORD,
                params={"keys": ["ctrl", "l"]},
                metadata={"track": StudioTrackKind.ASSET_BROWSER.value, "action": "focus_omnibox"},
            ),
            ChoreographyStep(
                step_id="browser_select_result",
                kind=HardwareInputKind.MOUSE_CLICK,
                params={"x": 420, "y": 310, "button": "left"},
                metadata={"track": StudioTrackKind.ASSET_BROWSER.value, "action": "open_asset"},
            ),
        ),
        isolated_desktop=True,
        focus_steal_allowed=False,
    )

    return (scene_seat, daw_seat, browser_seat)


def _map_choreography_status(status: ChoreographyStatus) -> StudioSessionStatus:
    mapping = {
        ChoreographyStatus.VERIFIED: StudioSessionStatus.VERIFIED,
        ChoreographyStatus.NO_DELTA_ABORTED: StudioSessionStatus.NO_DELTA_ABORTED,
        ChoreographyStatus.REJECTED_BYPASS: StudioSessionStatus.REJECTED_BYPASS,
        ChoreographyStatus.STAGE_B_PAUSED: StudioSessionStatus.STAGE_B_PAUSED,
        ChoreographyStatus.ERROR: StudioSessionStatus.ERROR,
    }
    return mapping.get(status, StudioSessionStatus.ERROR)


def _collect_receipt_rules_and_error(report: ChoreographyReport) -> tuple[tuple[str, ...], str]:
    rules: list[str] = []
    errors: list[str] = []
    for step_receipt in report.receipts:
        rules.extend(step_receipt.matched_rules)
        if step_receipt.error:
            errors.append(step_receipt.error)
    return tuple(dict.fromkeys(rules)), "; ".join(errors)


def run_studio_session(
    session_id: str,
    seats: Sequence[StudioSeatSpec],
    adapters: Mapping[str, StudioSeatAdapter],
    *,
    stage: str = "stage_a",
    auto_launch_stage_b: bool = False,
    stop_on_failure: bool = False,
    telemetry_ledger: HardwareActionTelemetryLedger | None = None,
    telemetry_ledger_path: Path | str | None = None,
    baseline_sha384: str | None = None,
) -> StudioSessionReport:
    """Execute a multi-seat Canon Law 1 hardware studio session.

    Raises :class:`StageBPausedError` if Stage B (#5610) activation is attempted.
    """
    assert_stage_b_not_activated(stage=stage, auto_launch_stage_b=auto_launch_stage_b)

    active_ledger = (
        telemetry_ledger
        if telemetry_ledger is not None
        else HardwareActionTelemetryLedger(path=telemetry_ledger_path)
    )
    persist_on_append = telemetry_ledger_path is not None or active_ledger.path is not None

    session_started = time.perf_counter()
    seat_receipts: list[StudioSeatReceipt] = []
    session_events: list[StudioSessionEvent] = []
    next_sequence_index = 0
    total_steps = 0
    verified_steps = 0
    all_live_hardware = bool(seats)

    for seat in seats:
        seat_started = time.perf_counter()
        track_str = seat.track.value if isinstance(seat.track, StudioTrackKind) else str(seat.track)
        total_steps += len(seat.steps)

        adapter = adapters.get(seat.seat_id)
        if adapter is None:
            all_live_hardware = False
            seat_receipts.append(
                StudioSeatReceipt(
                    seat_id=seat.seat_id,
                    track=track_str,
                    desktop_lease_id=seat.desktop_lease_id,
                    isolated_desktop=seat.isolated_desktop,
                    focus_steal_allowed=seat.focus_steal_allowed,
                    status=StudioSessionStatus.ERROR,
                    report=None,
                    verification_mode="unit_verified",
                    error=f"Missing StudioSeatAdapter for seat_id={seat.seat_id!r}",
                    elapsed_ms=(time.perf_counter() - seat_started) * 1000.0,
                )
            )
            if stop_on_failure:
                break
            continue

        if not adapter.is_live_hardware:
            all_live_hardware = False
        seat_verification_mode = "live_verified" if adapter.is_live_hardware else "unit_verified"

        choreographer = HardwareChoreographer(
            observe=adapter.observe,
            dispatch=adapter.dispatch,
            stage=stage,
            auto_launch_stage_b=auto_launch_stage_b,
        )
        report = choreographer.run(seat.steps, stop_on_failure=True)
        step_by_id = {step.step_id: step for step in seat.steps}
        for step_receipt in report.receipts:
            step_spec = step_by_id.get(step_receipt.step_id)
            input_kind_str = (
                step_spec.kind.value
                if (step_spec is not None and isinstance(step_spec.kind, HardwareInputKind))
                else (str(step_spec.kind) if step_spec is not None else "")
            )
            session_events.append(
                StudioSessionEvent(
                    sequence_index=next_sequence_index,
                    action_kind=input_kind_str,
                    target_surface=seat.window_title,
                    input_channel=step_spec.backend if step_spec is not None else "sendinput",
                    payload=step_spec.params if step_spec is not None else {},
                    command=step_spec.command if step_spec is not None else "",
                    hardware_verified=(
                        step_receipt.status is not ChoreographyStatus.REJECTED_BYPASS
                        and not step_receipt.matched_rules
                    ),
                    timestamp=time.time(),
                    seat_id=seat.seat_id,
                    step_id=step_receipt.step_id,
                    metadata=step_spec.metadata if step_spec is not None else {},
                )
            )
            next_sequence_index += 1
            if step_receipt.status is ChoreographyStatus.REJECTED_BYPASS:
                continue
            try:
                active_ledger.append(
                    session_id=session_id,
                    seat_id=seat.seat_id,
                    track=track_str,
                    desktop_lease_id=seat.desktop_lease_id,
                    step_id=step_receipt.step_id,
                    input_kind=input_kind_str,
                    is_live_hardware=adapter.is_live_hardware,
                    isolated_desktop=seat.isolated_desktop,
                    focus_steal_allowed=seat.focus_steal_allowed,
                    status=step_receipt.status.value,
                    elapsed_ms=step_receipt.elapsed_ms,
                    params=step_spec.params if step_spec is not None else None,
                    command=step_spec.command if step_spec is not None else "",
                    backend=step_spec.backend if step_spec is not None else "sendinput",
                    metadata=step_spec.metadata if step_spec is not None else None,
                    persist=False,
                )
            except NonHardwareActionRejectedError:
                continue
        if persist_on_append:
            active_ledger.persist(telemetry_ledger_path if telemetry_ledger_path is not None else active_ledger.path)
        seat_verified = sum(1 for r in report.receipts if r.status is ChoreographyStatus.VERIFIED)
        verified_steps += seat_verified
        matched_rules, error_text = _collect_receipt_rules_and_error(report)
        seat_status = _map_choreography_status(report.status)

        seat_receipts.append(
            StudioSeatReceipt(
                seat_id=seat.seat_id,
                track=track_str,
                desktop_lease_id=seat.desktop_lease_id,
                isolated_desktop=seat.isolated_desktop,
                focus_steal_allowed=seat.focus_steal_allowed,
                status=seat_status,
                report=report,
                verification_mode=seat_verification_mode,
                matched_rules=matched_rules,
                error=error_text,
                elapsed_ms=(time.perf_counter() - seat_started) * 1000.0,
            )
        )

        if stop_on_failure and seat_status is not StudioSessionStatus.VERIFIED:
            break

    if not seat_receipts:
        overall_status = StudioSessionStatus.VERIFIED
        overall_verification_mode = "unit_verified"
    else:
        overall_verification_mode = "live_verified" if all_live_hardware else "unit_verified"
        statuses = {r.status for r in seat_receipts}
        if statuses == {StudioSessionStatus.VERIFIED}:
            overall_status = StudioSessionStatus.VERIFIED
        elif len(statuses) == 1:
            overall_status = next(iter(statuses))
        elif StudioSessionStatus.STAGE_B_PAUSED in statuses:
            overall_status = StudioSessionStatus.STAGE_B_PAUSED
        elif StudioSessionStatus.REJECTED_BYPASS in statuses:
            overall_status = StudioSessionStatus.REJECTED_BYPASS
        else:
            overall_status = StudioSessionStatus.PARTIAL_FAILURE

    determinism_receipt: StudioDeterminismReceipt | None = None
    if session_events or baseline_sha384 is not None:
        determinism_receipt = verify_studio_session_determinism(
            session_events,
            baseline_sha384=baseline_sha384,
        )
        if not determinism_receipt.ok:
            if determinism_receipt.hollowing_violations and overall_status not in {
                StudioSessionStatus.STAGE_B_PAUSED,
                StudioSessionStatus.REJECTED_BYPASS,
            }:
                overall_status = StudioSessionStatus.REJECTED_BYPASS
            elif overall_status is StudioSessionStatus.VERIFIED:
                overall_status = StudioSessionStatus.ERROR

    return StudioSessionReport(
        session_id=session_id,
        status=overall_status,
        verification_mode=overall_verification_mode,
        seat_receipts=tuple(seat_receipts),
        stage_b_paused=STAGE_B_PAUSED,
        total_steps=total_steps,
        verified_steps=verified_steps,
        elapsed_ms=(time.perf_counter() - session_started) * 1000.0,
        determinism_receipt=determinism_receipt,
    )


class HardwareStudioSessionRunner:
    """Thin object wrapper around :func:`run_studio_session`."""

    def __init__(
        self,
        *,
        stage: str = "stage_a",
        auto_launch_stage_b: bool = False,
        stop_on_failure: bool = False,
        telemetry_ledger: HardwareActionTelemetryLedger | None = None,
        telemetry_ledger_path: Path | str | None = None,
        baseline_sha384: str | None = None,
    ) -> None:
        assert_stage_b_not_activated(stage=stage, auto_launch_stage_b=auto_launch_stage_b)
        self._stage = stage
        self._auto_launch_stage_b = auto_launch_stage_b
        self._stop_on_failure = stop_on_failure
        self._telemetry_ledger = telemetry_ledger
        self._telemetry_ledger_path = telemetry_ledger_path
        self._baseline_sha384 = baseline_sha384

    def run(
        self,
        session_id: str,
        seats: Sequence[StudioSeatSpec],
        adapters: Mapping[str, StudioSeatAdapter],
        *,
        baseline_sha384: str | None = None,
    ) -> StudioSessionReport:
        return run_studio_session(
            session_id,
            seats,
            adapters,
            stage=self._stage,
            auto_launch_stage_b=self._auto_launch_stage_b,
            stop_on_failure=self._stop_on_failure,
            telemetry_ledger=self._telemetry_ledger,
            telemetry_ledger_path=self._telemetry_ledger_path,
            baseline_sha384=baseline_sha384 if baseline_sha384 is not None else self._baseline_sha384,
        )
