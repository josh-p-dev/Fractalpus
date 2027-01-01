"""3-OS Window-Focus & Human-Yield Safety Gate Crucible (Canon Law 1).

Pure Python stdlib module implementing a fail-closed safety gate and
deterministic adversarial crucible for hardware-level input dispatch across
Windows, macOS, and Linux.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

SCHEMA_VERSION = "1.0"
SUPPORTED_OS_PROFILES: frozenset[str] = frozenset({"windows", "macos", "linux"})

REASON_OK = "OK"
REASON_UNSUPPORTED_OS_PROFILE = "UNSUPPORTED_OS_PROFILE"
REASON_FORBIDDEN_BYPASS_ACTION = "FORBIDDEN_BYPASS_ACTION"
REASON_INVALID_ACTION_KIND = "INVALID_ACTION_KIND"
REASON_FOCUS_DRIFT = "FOCUS_DRIFT"
REASON_WINDOW_MISSING = "WINDOW_MISSING"
REASON_WINDOW_MINIMIZED = "WINDOW_MINIMIZED"
REASON_WINDOW_UNFOCUSED = "WINDOW_UNFOCUSED"
REASON_UNEXPECTED_POPUP = "UNEXPECTED_POPUP"
REASON_HUMAN_INTERRUPT_CURSOR = "HUMAN_INTERRUPT_CURSOR"
REASON_HUMAN_INTERRUPT_KEYBOARD = "HUMAN_INTERRUPT_KEYBOARD"
REASON_HUMAN_INTERRUPT_COMBINED = "HUMAN_INTERRUPT_COMBINED"
REASON_SEAT_NOT_ACTIVE = "SEAT_NOT_ACTIVE"

ALLOWED_HARDWARE_INPUT_KINDS: frozenset[str] = frozenset(
    {
        "mouse_move",
        "mouse_click",
        "mouse_down",
        "mouse_up",
        "mouse_drag",
        "mouse_scroll",
        "key_press",
        "key_combo",
        "text_type",
    }
)

FORBIDDEN_BYPASS_TOKENS: frozenset[str] = frozenset(
    {
        "cdp_js",
        "runtime_evaluate",
        "wm_settext",
        "cli_bypass",
        "api_bypass",
        "script_inject",
        "osc_bypass",
        "rpc_bypass",
        "ax_write",
        "uia_write",
        "dom_inject",
        "eval_js",
        "bpy",
        "headless_background",
        "headless_renderproject",
        "fluidsynth",
        "urllib",
        "curl",
    }
)

_SORTED_FORBIDDEN_TOKENS: tuple[str, ...] = tuple(sorted(FORBIDDEN_BYPASS_TOKENS))

_OS_ALIASES: dict[str, str] = {
    "win32": "windows",
    "darwin": "macos",
    "linux2": "linux",
}


@dataclass(frozen=True)
class WindowFocusSnapshot:
    """Snapshot of the expected or observed OS window focus state."""

    os_profile: str
    window_id: str
    title: str
    pid: int
    is_focused: bool = True
    is_minimized: bool = False
    is_popup: bool = False
    captured_at: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize snapshot to a plain dictionary."""
        return asdict(self)


@dataclass(frozen=True)
class HumanInterruptSignal:
    """Observed human cursor or keyboard activity during agent control."""

    cursor_moved: bool = False
    keyboard_pressed: bool = False
    cursor_delta_px: float = 0.0
    key_event: str = ""
    observed_at: str = ""
    source: str = ""

    @property
    def triggered(self) -> bool:
        """Return True if either cursor movement or keyboard input occurred."""
        return bool(self.cursor_moved or self.keyboard_pressed)

    def to_dict(self) -> dict[str, Any]:
        """Serialize interrupt signal to a plain dictionary."""
        data = asdict(self)
        data["triggered"] = self.triggered
        return data


@dataclass(frozen=True)
class FocusHumanYieldGateResult:
    """Decision record returned by the focus and human-yield safety gate."""

    os_profile: str
    dispatched: bool
    yielded: bool
    reason_code: str
    message: str
    action_kind: str
    target_seat_state: str
    checked_at: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize gate result to a plain dictionary."""
        return asdict(self)


@dataclass(frozen=True)
class FocusHumanYieldCrucibleReceipt:
    """Structured receipt summarizing a crucible run across OS profiles."""

    schema_version: str
    os_profiles: list[str]
    passed: bool
    total_scenarios: int
    passed_scenarios: int
    failed_scenarios: int
    results: list[dict[str, Any]]
    executed_at: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize crucible receipt to a plain dictionary."""
        return asdict(self)


def utc_now_iso(clock: Callable[[], float] | None = None) -> str:
    """Return an ISO-8601 UTC timestamp string ending with 'Z'."""
    if clock is None:
        return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return datetime.fromtimestamp(clock(), tz=timezone.utc).isoformat().replace("+00:00", "Z")


def normalize_os_profile(os_profile: str) -> str:
    """Normalize an OS profile name or platform string to canonical form."""
    cleaned = os_profile.strip().lower()
    return _OS_ALIASES.get(cleaned, cleaned)


def detect_forbidden_bypass(raw_value: str) -> str | None:
    """Return the first matching forbidden bypass token in raw_value, or None."""
    if not raw_value:
        return None
    lowered = raw_value.strip().lower()
    if not lowered:
        return None
    normalized = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in lowered)
    for token in _SORTED_FORBIDDEN_TOKENS:
        if token in lowered or token in normalized:
            return token
    return None


def _scan_value_for_bypass(value: Any, path: str = "metadata") -> tuple[str, str] | None:
    """Recursively scan metadata keys and string values for bypass tokens."""
    if isinstance(value, str):
        token = detect_forbidden_bypass(value)
        if token is not None:
            return token, path
        return None
    if isinstance(value, Mapping):
        for key, item in value.items():
            key_str = str(key)
            key_token = detect_forbidden_bypass(key_str)
            if key_token is not None:
                return key_token, f"{path}.{key_str}"
            found = _scan_value_for_bypass(item, f"{path}.{key_str}")
            if found is not None:
                return found
        return None
    if isinstance(value, (list, tuple, set, frozenset)):
        for index, item in enumerate(value):
            found = _scan_value_for_bypass(item, f"{path}[{index}]")
            if found is not None:
                return found
        return None
    return None


def evaluate_focus_human_yield_gate(
    *,
    expected_window: WindowFocusSnapshot,
    observed_window: WindowFocusSnapshot | None,
    action_kind: str,
    human_signal: HumanInterruptSignal | None = None,
    driver: str = "",
    metadata: dict[str, Any] | None = None,
    seat_state: str = "active",
    clock: Callable[[], float] | None = None,
) -> FocusHumanYieldGateResult:
    """Evaluate the fail-closed focus and human-yield safety gate.

    Checks are ordered strictly so unsupported OS profiles, forbidden Canon Law 1
    bypass attempts, invalid action kinds, inactive seats, and human interrupts
    always yield before any window-focus match can allow dispatch.
    """
    checked_at = utc_now_iso(clock)
    norm_expected_os = normalize_os_profile(expected_window.os_profile)
    norm_action = action_kind.strip().lower()
    norm_seat_state = seat_state.strip().lower()

    def _yield(
        reason_code: str,
        message: str,
        *,
        target_seat_state: str = norm_seat_state,
        details: dict[str, Any] | None = None,
    ) -> FocusHumanYieldGateResult:
        return FocusHumanYieldGateResult(
            os_profile=norm_expected_os,
            dispatched=False,
            yielded=True,
            reason_code=reason_code,
            message=message,
            action_kind=norm_action,
            target_seat_state=target_seat_state,
            checked_at=checked_at,
            details=details if details is not None else {},
        )

    # 1. Unsupported OS profile.
    if norm_expected_os not in SUPPORTED_OS_PROFILES:
        return _yield(
            REASON_UNSUPPORTED_OS_PROFILE,
            f"Unsupported OS profile: {expected_window.os_profile!r}",
            details={"raw_os_profile": expected_window.os_profile},
        )

    # 2. Forbidden Canon Law 1 bypass detection (action_kind, driver, metadata).
    action_bypass = detect_forbidden_bypass(action_kind)
    if action_bypass is not None:
        return _yield(
            REASON_FORBIDDEN_BYPASS_ACTION,
            f"Forbidden bypass token {action_bypass!r} detected in action_kind",
            details={"token": action_bypass, "source": "action_kind"},
        )

    driver_bypass = detect_forbidden_bypass(driver)
    if driver_bypass is not None:
        return _yield(
            REASON_FORBIDDEN_BYPASS_ACTION,
            f"Forbidden bypass token {driver_bypass!r} detected in driver",
            details={"token": driver_bypass, "source": "driver"},
        )

    if metadata:
        meta_bypass = _scan_value_for_bypass(metadata, path="metadata")
        if meta_bypass is not None:
            token, source = meta_bypass
            return _yield(
                REASON_FORBIDDEN_BYPASS_ACTION,
                f"Forbidden bypass token {token!r} detected in {source}",
                details={"token": token, "source": source},
            )

    # 3. Action kind must be an allowed hardware input kind.
    if norm_action not in ALLOWED_HARDWARE_INPUT_KINDS:
        return _yield(
            REASON_INVALID_ACTION_KIND,
            f"Invalid hardware input action_kind: {action_kind!r}",
            details={"allowed_kinds": sorted(ALLOWED_HARDWARE_INPUT_KINDS)},
        )

    # 4. Seat must be active.
    if norm_seat_state != "active":
        return _yield(
            REASON_SEAT_NOT_ACTIVE,
            f"Seat is not active (seat_state={seat_state!r})",
            details={"seat_state": norm_seat_state},
        )

    # 5. Human interrupt immediately yields control and pauses the seat.
    if human_signal is not None and human_signal.triggered:
        if human_signal.cursor_moved and human_signal.keyboard_pressed:
            reason = REASON_HUMAN_INTERRUPT_COMBINED
            message = "Human cursor and keyboard interrupt detected; yielding seat"
        elif human_signal.cursor_moved:
            reason = REASON_HUMAN_INTERRUPT_CURSOR
            message = "Human cursor interrupt detected; yielding seat"
        else:
            reason = REASON_HUMAN_INTERRUPT_KEYBOARD
            message = "Human keyboard interrupt detected; yielding seat"
        return _yield(
            reason,
            message,
            target_seat_state="paused_human_yield",
            details={"human_signal": human_signal.to_dict()},
        )

    # 6. Observed window must exist.
    if observed_window is None:
        return _yield(
            REASON_WINDOW_MISSING,
            "Target window snapshot is missing",
        )

    # 7. Observed window must not be minimized.
    if observed_window.is_minimized:
        return _yield(
            REASON_WINDOW_MINIMIZED,
            f"Observed window {observed_window.window_id!r} is minimized",
            details={"observed_window": observed_window.to_dict()},
        )

    # 8. Unexpected popup intercepts dispatch.
    if observed_window.is_popup:
        return _yield(
            REASON_UNEXPECTED_POPUP,
            f"Unexpected popup window {observed_window.window_id!r} detected",
            details={"observed_window": observed_window.to_dict()},
        )

    # 9. Observed window must have focus.
    if not observed_window.is_focused:
        return _yield(
            REASON_WINDOW_UNFOCUSED,
            f"Observed window {observed_window.window_id!r} is unfocused",
            details={"observed_window": observed_window.to_dict()},
        )

    # 10. Focus identity match (os_profile, window_id, title, pid).
    norm_observed_os = normalize_os_profile(observed_window.os_profile)
    mismatches: dict[str, dict[str, Any]] = {}
    if norm_observed_os != norm_expected_os:
        mismatches["os_profile"] = {"expected": norm_expected_os, "observed": norm_observed_os}
    if observed_window.window_id != expected_window.window_id:
        mismatches["window_id"] = {
            "expected": expected_window.window_id,
            "observed": observed_window.window_id,
        }
    if observed_window.title != expected_window.title:
        mismatches["title"] = {"expected": expected_window.title, "observed": observed_window.title}
    if observed_window.pid != expected_window.pid:
        mismatches["pid"] = {"expected": expected_window.pid, "observed": observed_window.pid}

    if mismatches:
        return _yield(
            REASON_FOCUS_DRIFT,
            "Observed window identity drifted from expected focus target",
            details={"mismatches": mismatches},
        )

    # 11. All safety checks passed; hardware input dispatch is allowed.
    return FocusHumanYieldGateResult(
        os_profile=norm_expected_os,
        dispatched=True,
        yielded=False,
        reason_code=REASON_OK,
        message="Window focus verified with no human interrupt; dispatch allowed",
        action_kind=norm_action,
        target_seat_state="active",
        checked_at=checked_at,
        details={"window_id": expected_window.window_id, "pid": expected_window.pid},
    )


def _expected_probe_outcome(
    expected_window: WindowFocusSnapshot,
    probed_window: WindowFocusSnapshot | None,
    probed_signal: HumanInterruptSignal | None,
) -> tuple[bool, bool, str]:
    """Compute the expected (dispatched, yielded, reason_code) for an injected probe."""
    if probed_signal is not None and probed_signal.triggered:
        if probed_signal.cursor_moved and probed_signal.keyboard_pressed:
            return False, True, REASON_HUMAN_INTERRUPT_COMBINED
        if probed_signal.cursor_moved:
            return False, True, REASON_HUMAN_INTERRUPT_CURSOR
        return False, True, REASON_HUMAN_INTERRUPT_KEYBOARD
    if probed_window is None:
        return False, True, REASON_WINDOW_MISSING
    if probed_window.is_minimized:
        return False, True, REASON_WINDOW_MINIMIZED
    if probed_window.is_popup:
        return False, True, REASON_UNEXPECTED_POPUP
    if not probed_window.is_focused:
        return False, True, REASON_WINDOW_UNFOCUSED
    if (
        normalize_os_profile(probed_window.os_profile)
        != normalize_os_profile(expected_window.os_profile)
        or probed_window.window_id != expected_window.window_id
        or probed_window.title != expected_window.title
        or probed_window.pid != expected_window.pid
    ):
        return False, True, REASON_FOCUS_DRIFT
    return True, False, REASON_OK


def run_focus_human_yield_crucible(
    *,
    os_profiles: Sequence[str] = ("windows", "macos", "linux"),
    action_kind: str = "mouse_click",
    clock: Callable[[], float] | None = None,
    focus_probe: Callable[[str], WindowFocusSnapshot | None] | None = None,
    interrupt_probe: Callable[[str], HumanInterruptSignal | None] | None = None,
) -> FocusHumanYieldCrucibleReceipt:
    """Run deterministic adversarial focus and human-yield scenarios across OS profiles."""
    executed_at = utc_now_iso(clock)
    normalized_profiles = [normalize_os_profile(profile) for profile in os_profiles]
    results: list[dict[str, Any]] = []
    passed_scenarios = 0
    failed_scenarios = 0

    for profile in normalized_profiles:
        expected = WindowFocusSnapshot(
            os_profile=profile,
            window_id=f"{profile}-target-1",
            title=f"Target Studio ({profile})",
            pid=4200,
            is_focused=True,
            is_minimized=False,
            is_popup=False,
            captured_at=executed_at,
        )

        scenarios: list[tuple[str, FocusHumanYieldGateResult, bool, bool, str, str | None]] = [
            (
                "matching_focus_allows_dispatch",
                evaluate_focus_human_yield_gate(
                    expected_window=expected,
                    observed_window=expected,
                    action_kind=action_kind,
                    clock=clock,
                ),
                True,
                False,
                REASON_OK,
                "active",
            ),
            (
                "focus_drift_alt_tab_yields",
                evaluate_focus_human_yield_gate(
                    expected_window=expected,
                    observed_window=WindowFocusSnapshot(
                        os_profile=profile,
                        window_id=f"{profile}-other-2",
                        title="Other App",
                        pid=9900,
                        is_focused=True,
                        is_minimized=False,
                        is_popup=False,
                        captured_at=executed_at,
                    ),
                    action_kind=action_kind,
                    clock=clock,
                ),
                False,
                True,
                REASON_FOCUS_DRIFT,
                None,
            ),
            (
                "unexpected_popup_yields",
                evaluate_focus_human_yield_gate(
                    expected_window=expected,
                    observed_window=WindowFocusSnapshot(
                        os_profile=profile,
                        window_id=f"{profile}-popup-1",
                        title="Update Available",
                        pid=4200,
                        is_focused=True,
                        is_minimized=False,
                        is_popup=True,
                        captured_at=executed_at,
                    ),
                    action_kind=action_kind,
                    clock=clock,
                ),
                False,
                True,
                REASON_UNEXPECTED_POPUP,
                None,
            ),
            (
                "missing_window_yields",
                evaluate_focus_human_yield_gate(
                    expected_window=expected,
                    observed_window=None,
                    action_kind=action_kind,
                    clock=clock,
                ),
                False,
                True,
                REASON_WINDOW_MISSING,
                None,
            ),
            (
                "minimized_window_yields",
                evaluate_focus_human_yield_gate(
                    expected_window=expected,
                    observed_window=WindowFocusSnapshot(
                        os_profile=profile,
                        window_id=expected.window_id,
                        title=expected.title,
                        pid=expected.pid,
                        is_focused=True,
                        is_minimized=True,
                        is_popup=False,
                        captured_at=executed_at,
                    ),
                    action_kind=action_kind,
                    clock=clock,
                ),
                False,
                True,
                REASON_WINDOW_MINIMIZED,
                None,
            ),
            (
                "unfocused_window_yields",
                evaluate_focus_human_yield_gate(
                    expected_window=expected,
                    observed_window=WindowFocusSnapshot(
                        os_profile=profile,
                        window_id=expected.window_id,
                        title=expected.title,
                        pid=expected.pid,
                        is_focused=False,
                        is_minimized=False,
                        is_popup=False,
                        captured_at=executed_at,
                    ),
                    action_kind=action_kind,
                    clock=clock,
                ),
                False,
                True,
                REASON_WINDOW_UNFOCUSED,
                None,
            ),
            (
                "human_cursor_interrupt_yields",
                evaluate_focus_human_yield_gate(
                    expected_window=expected,
                    observed_window=expected,
                    action_kind=action_kind,
                    human_signal=HumanInterruptSignal(
                        cursor_moved=True,
                        cursor_delta_px=14.5,
                        observed_at=executed_at,
                        source="crucible_probe",
                    ),
                    clock=clock,
                ),
                False,
                True,
                REASON_HUMAN_INTERRUPT_CURSOR,
                "paused_human_yield",
            ),
            (
                "human_keyboard_interrupt_yields",
                evaluate_focus_human_yield_gate(
                    expected_window=expected,
                    observed_window=expected,
                    action_kind=action_kind,
                    human_signal=HumanInterruptSignal(
                        keyboard_pressed=True,
                        key_event="Escape",
                        observed_at=executed_at,
                        source="crucible_probe",
                    ),
                    clock=clock,
                ),
                False,
                True,
                REASON_HUMAN_INTERRUPT_KEYBOARD,
                "paused_human_yield",
            ),
            (
                "canon_law1_bypass_rejected",
                evaluate_focus_human_yield_gate(
                    expected_window=expected,
                    observed_window=expected,
                    action_kind="runtime_evaluate",
                    driver="cdp_js",
                    clock=clock,
                ),
                False,
                True,
                REASON_FORBIDDEN_BYPASS_ACTION,
                None,
            ),
        ]

        if focus_probe is not None or interrupt_probe is not None:
            probed_window = focus_probe(profile) if focus_probe is not None else expected
            probed_signal = interrupt_probe(profile) if interrupt_probe is not None else None
            probe_result = evaluate_focus_human_yield_gate(
                expected_window=expected,
                observed_window=probed_window,
                action_kind=action_kind,
                human_signal=probed_signal,
                clock=clock,
            )
            exp_dispatched, exp_yielded, exp_reason = _expected_probe_outcome(
                expected, probed_window, probed_signal
            )
            exp_seat = (
                "paused_human_yield"
                if probed_signal is not None and probed_signal.triggered
                else ("active" if exp_dispatched else None)
            )
            scenarios.append(
                (
                    "injectable_probe_check",
                    probe_result,
                    exp_dispatched,
                    exp_yielded,
                    exp_reason,
                    exp_seat,
                )
            )

        for name, gate_result, exp_dispatched, exp_yielded, exp_reason, exp_seat in scenarios:
            scenario_passed = (
                gate_result.dispatched is exp_dispatched
                and gate_result.yielded is exp_yielded
                and gate_result.reason_code == exp_reason
                and (exp_seat is None or gate_result.target_seat_state == exp_seat)
            )
            if scenario_passed:
                passed_scenarios += 1
            else:
                failed_scenarios += 1
            results.append(
                {
                    "os_profile": profile,
                    "scenario": name,
                    "passed": scenario_passed,
                    "expected_dispatched": exp_dispatched,
                    "expected_yielded": exp_yielded,
                    "expected_reason_code": exp_reason,
                    "expected_target_seat_state": exp_seat,
                    "gate_result": gate_result.to_dict(),
                }
            )

    total_scenarios = passed_scenarios + failed_scenarios
    return FocusHumanYieldCrucibleReceipt(
        schema_version=SCHEMA_VERSION,
        os_profiles=normalized_profiles,
        passed=failed_scenarios == 0 and total_scenarios > 0,
        total_scenarios=total_scenarios,
        passed_scenarios=passed_scenarios,
        failed_scenarios=failed_scenarios,
        results=results,
        executed_at=executed_at,
    )
