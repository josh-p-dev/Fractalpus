"""Universal Hardware-Input Choreographer for Ghost Hands (XH-3, Issue #7396).

Provides a 100% pure-Python stdlib, app-agnostic choreography engine executing:
  perceive (read-only frame/state) -> Canon Law 1 gate -> hardware input action
  -> perceptual delta verification -> retry / abort receipt.

Invariants:
- Strictly app-agnostic: identical flow for browsers, IDEs, DAWs, creative, or desktop apps.
- Canon Law 1 enforced: explicitly detects and rejects banned hollowing shortcuts
  (``bpy``, headless background CLI flags, synth CLI wrappers, render-project flags,
  ``curl``, ``urllib``, ``Runtime.evaluate``, ``WM_SETTEXT``, private OSC/RPC bypass drivers).
- Per-action perceptual delta verification: compares before/after frame/state hashes
  and byte-difference ratios; retries or aborts with a structured receipt when no
  measurable UI delta occurred.
- Stage B (#5610) remains paused: refuses to enable or auto-launch Stage B workflows.
- Zero ``INVENTED_CAP`` concurrency constants and zero machine-local paths/usernames.
"""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from fractalpus.ghost_hands.trajectory_smoothness_verifier import (
    TrajectorySample,
    TrajectoryVerificationReceipt,
    verify_trajectory_smoothness,
)

__all__ = [
    "BANNED_SHORTCUT_PATTERNS",
    "STAGE_B_ISSUE",
    "STAGE_B_PAUSED",
    "VALID_HARDWARE_INPUT_KINDS",
    "BannedShortcutViolation",
    "ChoreographyReport",
    "ChoreographyStatus",
    "ChoreographyStep",
    "ChoreographyStepReceipt",
    "HardwareChoreographer",
    "HardwareInputKind",
    "PerceptualDelta",
    "PerceptualFrame",
    "StageBPausedError",
    "assert_stage_b_not_activated",
    "check_hardware_input_purity",
    "compute_perceptual_delta",
    "run_hardware_studio_session",
]

STAGE_B_ISSUE: str = "#5610"
STAGE_B_PAUSED: bool = True


class HardwareInputKind(str, Enum):
    """Permitted OS hardware-level input event kinds."""

    MOUSE_MOVE = "mouse_move"
    MOUSE_CLICK = "mouse_click"
    MOUSE_DOUBLE_CLICK = "mouse_double_click"
    MOUSE_DOWN = "mouse_down"
    MOUSE_UP = "mouse_up"
    MOUSE_DRAG = "mouse_drag"
    MOUSE_SCROLL = "mouse_scroll"
    KEY_PRESS = "key_press"
    KEY_DOWN = "key_down"
    KEY_UP = "key_up"
    KEY_CHORD = "key_chord"
    SCANCODE = "scancode"
    SEND_INPUT = "send_input"


VALID_HARDWARE_INPUT_KINDS: frozenset[str] = frozenset(kind.value for kind in HardwareInputKind)


class ChoreographyStatus(str, Enum):
    """Terminal status for a choreography step or full run."""

    VERIFIED = "verified"
    NO_DELTA_ABORTED = "no_delta_aborted"
    REJECTED_BYPASS = "rejected_bypass"
    STAGE_B_PAUSED = "stage_b_paused"
    ERROR = "error"


class BannedShortcutViolation(PermissionError):
    """Raised when an action or command attempts a Canon Law 1 banned shortcut."""

    def __init__(self, message: str, *, matched_rules: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.matched_rules = matched_rules


class StageBPausedError(RuntimeError):
    """Raised when a caller attempts to enable or auto-launch Stage B (#5610)."""


# Canon Law 1: compiled regexes matching banned hollowing shortcuts.
BANNED_SHORTCUT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("bpy", re.compile(r"\bbpy\b", re.IGNORECASE)),
    ("headless_background", re.compile(r"\b[a-z0-9_-]+\s+[^\n]*--background\b", re.IGNORECASE)),
    ("fluidsynth", re.compile(r"\bfluidsynth\b", re.IGNORECASE)),
    ("render_project_flag", re.compile(r"\b[a-z0-9_-]+\s+[^\n]*-renderproject\b", re.IGNORECASE)),
    ("curl", re.compile(r"\bcurl\b", re.IGNORECASE)),
    ("urllib", re.compile(r"\burllib(?:\.\w+)?\b", re.IGNORECASE)),
    ("runtime_evaluate", re.compile(r"\bruntime\.evaluate\b", re.IGNORECASE)),
    ("wm_settext", re.compile(r"\bwm_settext\b", re.IGNORECASE)),
    ("private_osc_rpc_bypass", re.compile(r"\b(?:osc|rpc)[_-]?(?:bypass|inject|driver)\b", re.IGNORECASE)),
)


def assert_stage_b_not_activated(*, stage: str = "stage_a", auto_launch_stage_b: bool = False) -> None:
    """Enforce that Stage B (#5610) remains paused and cannot be auto-launched."""
    normalized = stage.strip().lower().replace("-", "_").replace(" ", "_")
    if auto_launch_stage_b or normalized in {"stage_b", "stageb", "b"}:
        raise StageBPausedError(
            f"Stage B ({STAGE_B_ISSUE}) is currently paused; enabling or auto-launching Stage B is blocked."
        )


def check_hardware_input_purity(
    *,
    kind: str,
    command: str = "",
    backend: str = "sendinput",
    metadata: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """Return matched Canon Law 1 violation rule names (empty tuple means pure hardware input)."""
    violations: list[str] = []

    normalized_kind = kind.strip().lower()
    if normalized_kind not in VALID_HARDWARE_INPUT_KINDS:
        violations.append(f"invalid_hardware_kind:{normalized_kind or 'empty'}")

    text_fragments: list[str] = [normalized_kind, backend.strip().lower(), command]
    if metadata:
        for key, value in metadata.items():
            text_fragments.append(str(key))
            text_fragments.append(str(value))
    haystack = " ".join(text_fragments)

    for rule_name, pattern in BANNED_SHORTCUT_PATTERNS:
        if pattern.search(haystack):
            violations.append(rule_name)

    return tuple(dict.fromkeys(violations))


@dataclass(frozen=True)
class PerceptualFrame:
    """Read-only observation snapshot used for before/after perceptual delta checks."""

    payload: bytes
    captured_at: float = field(default_factory=time.time)
    label: str = ""
    width: int = 0
    height: int = 0

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.payload).hexdigest()


@dataclass(frozen=True)
class PerceptualDelta:
    """Measurable difference between two consecutive perceptual frames."""

    before_digest: str
    after_digest: str
    changed_ratio: float
    hash_changed: bool
    passed: bool
    min_delta_ratio: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "before_digest": self.before_digest,
            "after_digest": self.after_digest,
            "changed_ratio": round(self.changed_ratio, 6),
            "hash_changed": self.hash_changed,
            "passed": self.passed,
            "min_delta_ratio": self.min_delta_ratio,
        }


def compute_perceptual_delta(
    before: PerceptualFrame,
    after: PerceptualFrame,
    *,
    min_delta_ratio: float = 0.001,
) -> PerceptualDelta:
    """Compute a deterministic SHA-256 + byte-difference ratio between two frames."""
    before_digest = before.digest
    after_digest = after.digest
    hash_changed = before_digest != after_digest

    b_bytes = before.payload
    a_bytes = after.payload
    max_len = max(len(b_bytes), len(a_bytes))
    if max_len == 0:
        changed_ratio = 0.0
    else:
        shared_len = min(len(b_bytes), len(a_bytes))
        diff_count = abs(len(b_bytes) - len(a_bytes))
        diff_count += sum(1 for i in range(shared_len) if b_bytes[i] != a_bytes[i])
        changed_ratio = diff_count / max_len

    passed = hash_changed and changed_ratio >= min_delta_ratio
    return PerceptualDelta(
        before_digest=before_digest,
        after_digest=after_digest,
        changed_ratio=changed_ratio,
        hash_changed=hash_changed,
        passed=passed,
        min_delta_ratio=min_delta_ratio,
    )


@dataclass(frozen=True)
class ChoreographyStep:
    """Single app-agnostic hardware-input step."""

    step_id: str
    kind: HardwareInputKind | str
    params: Mapping[str, Any] = field(default_factory=dict)
    command: str = ""
    backend: str = "sendinput"
    min_delta_ratio: float = 0.001
    max_attempts: int = 2
    stage: str = "stage_a"
    metadata: Mapping[str, Any] = field(default_factory=dict)
    trajectory_samples: tuple[TrajectorySample | Mapping[str, Any], ...] = ()


@dataclass(frozen=True)
class ChoreographyStepReceipt:
    """Immutable receipt produced after executing or rejecting a choreography step."""

    step_id: str
    status: ChoreographyStatus
    attempts: int
    delta: PerceptualDelta | None
    matched_rules: tuple[str, ...] = ()
    error: str = ""
    elapsed_ms: float = 0.0
    trajectory_receipt: TrajectoryVerificationReceipt | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "step_id": self.step_id,
            "status": self.status.value,
            "attempts": self.attempts,
            "delta": self.delta.to_dict() if self.delta is not None else None,
            "matched_rules": list(self.matched_rules),
            "error": self.error,
            "elapsed_ms": round(self.elapsed_ms, 3),
        }
        if self.trajectory_receipt is not None:
            payload["trajectory_receipt"] = self.trajectory_receipt.to_dict()
        return payload


@dataclass(frozen=True)
class ChoreographyReport:
    """Aggregate report for a sequence of choreographed hardware-input steps."""

    status: ChoreographyStatus
    receipts: tuple[ChoreographyStepReceipt, ...]
    stage_b_paused: bool = STAGE_B_PAUSED

    @property
    def ok(self) -> bool:
        return self.status is ChoreographyStatus.VERIFIED

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "ok": self.ok,
            "stage_b_paused": self.stage_b_paused,
            "receipts": [receipt.to_dict() for receipt in self.receipts],
        }


ObserveFn = Callable[[], PerceptualFrame]
DispatchFn = Callable[[ChoreographyStep], None]


class HardwareChoreographer:
    """Universal hardware-input perception -> action -> delta choreographer.

    Accepts any read-only ``observe`` callback and any OS hardware-level ``dispatch``
    callback so it stays 100% app-agnostic across browsers, IDEs, DAWs, creative,
    and general desktop software.
    """

    def __init__(
        self,
        observe: ObserveFn,
        dispatch: DispatchFn,
        *,
        stage: str = "stage_a",
        auto_launch_stage_b: bool = False,
        default_min_delta_ratio: float = 0.001,
    ) -> None:
        assert_stage_b_not_activated(stage=stage, auto_launch_stage_b=auto_launch_stage_b)
        self._observe = observe
        self._dispatch = dispatch
        self._default_min_delta_ratio = default_min_delta_ratio

    def execute_step(self, step: ChoreographyStep) -> ChoreographyStepReceipt:
        """Run one step through Stage B, Canon Law 1, hardware dispatch, and delta check."""
        started = time.perf_counter()
        kind_str = step.kind.value if isinstance(step.kind, HardwareInputKind) else str(step.kind)

        try:
            assert_stage_b_not_activated(stage=step.stage)
        except StageBPausedError as exc:
            return ChoreographyStepReceipt(
                step_id=step.step_id,
                status=ChoreographyStatus.STAGE_B_PAUSED,
                attempts=0,
                delta=None,
                error=str(exc),
                elapsed_ms=(time.perf_counter() - started) * 1000.0,
            )

        violations = check_hardware_input_purity(
            kind=kind_str,
            command=step.command,
            backend=step.backend,
            metadata=step.metadata,
        )
        if violations:
            return ChoreographyStepReceipt(
                step_id=step.step_id,
                status=ChoreographyStatus.REJECTED_BYPASS,
                attempts=0,
                delta=None,
                matched_rules=violations,
                error=f"Canon Law 1 rejected banned shortcut(s): {', '.join(violations)}",
                elapsed_ms=(time.perf_counter() - started) * 1000.0,
            )

        trajectory_receipt: TrajectoryVerificationReceipt | None = None
        if step.trajectory_samples:
            trajectory_receipt = verify_trajectory_smoothness(step.trajectory_samples)
            if not trajectory_receipt.ok:
                codes = tuple(v.code for v in trajectory_receipt.violations)
                return ChoreographyStepReceipt(
                    step_id=step.step_id,
                    status=ChoreographyStatus.REJECTED_BYPASS,
                    attempts=0,
                    delta=None,
                    matched_rules=codes,
                    error=f"Trajectory smoothness/provenance rejected: {', '.join(codes)}",
                    elapsed_ms=(time.perf_counter() - started) * 1000.0,
                    trajectory_receipt=trajectory_receipt,
                )

        attempts_allowed = max(1, int(step.max_attempts))
        threshold = step.min_delta_ratio if step.min_delta_ratio > 0 else self._default_min_delta_ratio
        last_delta: PerceptualDelta | None = None

        for attempt in range(1, attempts_allowed + 1):
            before = self._observe()
            try:
                self._dispatch(step)
            except Exception as exc:  # noqa: BLE001 — surface structured receipt on hardware failure
                return ChoreographyStepReceipt(
                    step_id=step.step_id,
                    status=ChoreographyStatus.ERROR,
                    attempts=attempt,
                    delta=last_delta,
                    error=str(exc),
                    elapsed_ms=(time.perf_counter() - started) * 1000.0,
                    trajectory_receipt=trajectory_receipt,
                )
            after = self._observe()
            last_delta = compute_perceptual_delta(before, after, min_delta_ratio=threshold)
            if last_delta.passed:
                return ChoreographyStepReceipt(
                    step_id=step.step_id,
                    status=ChoreographyStatus.VERIFIED,
                    attempts=attempt,
                    delta=last_delta,
                    elapsed_ms=(time.perf_counter() - started) * 1000.0,
                    trajectory_receipt=trajectory_receipt,
                )

        return ChoreographyStepReceipt(
            step_id=step.step_id,
            status=ChoreographyStatus.NO_DELTA_ABORTED,
            attempts=attempts_allowed,
            delta=last_delta,
            error=(
                f"No measurable perceptual delta after {attempts_allowed} attempt(s) "
                f"(threshold={threshold})."
            ),
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            trajectory_receipt=trajectory_receipt,
        )

    def run(self, steps: Sequence[ChoreographyStep], *, stop_on_failure: bool = True) -> ChoreographyReport:
        """Execute a sequence of choreography steps and return an aggregate report."""
        receipts: list[ChoreographyStepReceipt] = []
        final_status = ChoreographyStatus.VERIFIED

        for step in steps:
            receipt = self.execute_step(step)
            receipts.append(receipt)
            if receipt.status is not ChoreographyStatus.VERIFIED:
                final_status = receipt.status
                if stop_on_failure:
                    break

        return ChoreographyReport(
            status=final_status,
            receipts=tuple(receipts),
            stage_b_paused=STAGE_B_PAUSED,
        )


def run_hardware_studio_session(
    session_id: str,
    seats: Sequence[Any],
    adapters: Mapping[str, Any],
    *,
    stage: str = "stage_a",
    auto_launch_stage_b: bool = False,
    stop_on_failure: bool = False,
) -> Any:
    """Delegate execution to :func:`fractalpus.ghost_hands.hardware_studio_session.run_studio_session`."""
    from fractalpus.ghost_hands.hardware_studio_session import run_studio_session

    return run_studio_session(
        session_id,
        seats,
        adapters,
        stage=stage,
        auto_launch_stage_b=auto_launch_stage_b,
        stop_on_failure=stop_on_failure,
    )
