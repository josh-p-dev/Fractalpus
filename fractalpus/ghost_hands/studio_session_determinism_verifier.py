"""Live Hardware-Studio Session Determinism & Zero-Hollowing Replay Verifier (GQ-2, Issue #9163).

Verifies:
1. Canonical SHA-384 replay digest stability across repeated/replayed studio transcripts
   and against an optional expected baseline SHA-384 digest.
2. Fail-closed blocking of Canon Law 1 banned hollowing shortcuts (reusing
   :data:`BANNED_SHORTCUT_PATTERNS` from :mod:`fractalpus.ghost_hands.hardware_choreographer`
   plus additional generic bypass patterns).
3. Fail-closed rejection of empty transcripts, non-monotonic sequence numbers,
   and non-hardware write actions.

Invariants:
- 100% pure-Python stdlib; zero external runtime dependencies.
- Python 3.10+ compatible: uses ``datetime.timezone.utc`` (never ``datetime.UTC``).
- Uses ``hashlib.sha384`` for all replay digests.
- Strictly app-agnostic: zero hardcoded vendor/application names.
- Stage B (#5610) remains paused and untouched.
- Zero ``INVENTED_CAP`` concurrency constants and zero machine-local paths/usernames.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fractalpus.ghost_hands.hardware_choreographer import (
    BANNED_SHORTCUT_PATTERNS,
    VALID_HARDWARE_INPUT_KINDS,
)

__all__ = [
    "EXTRA_HOLLOWING_PATTERNS",
    "StudioDeterminismReceipt",
    "StudioSessionEvent",
    "compute_studio_replay_sha384",
    "detect_hollowing_violations",
    "verify_studio_session_determinism",
]

# Additional generic Canon Law 1 hollowing patterns beyond hardware_choreographer.
EXTRA_HOLLOWING_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "headless_background_python",
        re.compile(r"--background\s+--python\b", re.IGNORECASE),
    ),
    (
        "render_project_flag",
        re.compile(r"(?:^|\s)-renderproject\b", re.IGNORECASE),
    ),
    (
        "cdp_js_injection",
        re.compile(r"\bcdp[\s_-]*(?:js|javascript)?[\s_-]*(?:inject(?:ion)?|eval(?:uate)?)\b", re.IGNORECASE),
    ),
    (
        "private_osc_rpc_bypass",
        re.compile(r"\bosc://|\bprivate[\s_-]+(?:osc|rpc)\b|\b(?:osc|rpc)[\s_-]*(?:bypass|inject|driver)\b", re.IGNORECASE),
    ),
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


@dataclass(frozen=True)
class StudioSessionEvent:
    """Single recorded hardware-studio action event for determinism & purity verification."""

    sequence_index: int
    action_kind: str
    target_surface: str
    input_channel: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    command: str = ""
    args: tuple[str, ...] = ()
    hardware_verified: bool = True
    timestamp: float = 0.0
    seat_id: str = ""
    step_id: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_canonical_dict(self) -> dict[str, Any]:
        """Return canonical representation excluding wall-clock timestamp for replay hashing."""
        return {
            "sequence_index": int(self.sequence_index),
            "action_kind": self.action_kind.strip().lower(),
            "target_surface": self.target_surface,
            "input_channel": self.input_channel.strip().lower(),
            "payload": dict(self.payload) if self.payload else {},
            "command": self.command,
            "args": list(self.args),
            "hardware_verified": bool(self.hardware_verified),
            "seat_id": self.seat_id,
            "step_id": self.step_id,
            "metadata": dict(self.metadata) if self.metadata else {},
        }

    def to_dict(self) -> dict[str, Any]:
        """Return full serializable event dictionary including timestamp."""
        data = self.to_canonical_dict()
        data["timestamp"] = float(self.timestamp)
        return data


@dataclass(frozen=True)
class StudioDeterminismReceipt:
    """Immutable SHA-384 determinism and Canon Law 1 zero-hollowing verification receipt."""

    deterministic: bool
    replay_sha384: str
    baseline_sha384: str | None
    hollowing_violations: tuple[str, ...]
    non_determinism_reasons: tuple[str, ...]
    verified_at: str = field(default_factory=_utc_now_iso)
    event_count: int = 0

    @property
    def ok(self) -> bool:
        return (
            self.deterministic
            and not self.hollowing_violations
            and not self.non_determinism_reasons
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "deterministic": self.deterministic,
            "ok": self.ok,
            "replay_sha384": self.replay_sha384,
            "baseline_sha384": self.baseline_sha384,
            "hollowing_violations": list(self.hollowing_violations),
            "non_determinism_reasons": list(self.non_determinism_reasons),
            "verified_at": self.verified_at,
            "event_count": self.event_count,
        }


def compute_studio_replay_sha384(events: Sequence[StudioSessionEvent]) -> str:
    """Compute canonical SHA-384 hex digest over a studio session event transcript."""
    canonical_payload = _canonical_json([event.to_canonical_dict() for event in events])
    return hashlib.sha384(canonical_payload.encode("utf-8")).hexdigest()


def detect_hollowing_violations(event: StudioSessionEvent) -> tuple[str, ...]:
    """Return Canon Law 1 violation codes for a single studio session event (empty means clean)."""
    violations: list[str] = []

    normalized_kind = event.action_kind.strip().lower()
    if normalized_kind not in VALID_HARDWARE_INPUT_KINDS:
        violations.append(f"invalid_hardware_kind:{normalized_kind or 'empty'}")

    if not event.hardware_verified:
        violations.append("unverified_non_hardware_write")

    fragments: list[str] = [
        normalized_kind,
        event.input_channel.strip().lower(),
        event.target_surface,
        event.command,
        " ".join(event.args),
    ]
    if event.payload:
        fragments.append(_canonical_json(dict(event.payload)))
    if event.metadata:
        fragments.append(_canonical_json(dict(event.metadata)))
    haystack = " ".join(part for part in fragments if part)

    for rule_name, pattern in BANNED_SHORTCUT_PATTERNS:
        if pattern.search(haystack):
            violations.append(rule_name)

    for rule_name, pattern in EXTRA_HOLLOWING_PATTERNS:
        if pattern.search(haystack):
            violations.append(rule_name)

    return tuple(dict.fromkeys(violations))


def _check_transcript_integrity(
    events: Sequence[StudioSessionEvent],
    *,
    label: str = "",
) -> tuple[list[str], list[str]]:
    """Validate monotonicity and Canon Law 1 purity for a single transcript."""
    non_determinism: list[str] = []
    violations: list[str] = []
    prefix = f"{label}:" if label else ""

    prev_seq: int | None = None
    for event in events:
        if event.sequence_index < 0:
            non_determinism.append(f"{prefix}negative_sequence:{event.sequence_index}")
        elif prev_seq is not None and event.sequence_index <= prev_seq:
            non_determinism.append(
                f"{prefix}non_monotonic_sequence:{prev_seq}->{event.sequence_index}"
            )
        prev_seq = event.sequence_index

        event_violations = detect_hollowing_violations(event)
        for code in event_violations:
            violations.append(f"{prefix}{code}" if label else code)

    return non_determinism, violations


def verify_studio_session_determinism(
    events: Sequence[StudioSessionEvent],
    *,
    replay_events: Sequence[StudioSessionEvent] | None = None,
    baseline_sha384: str | None = None,
    verified_at: str | None = None,
) -> StudioDeterminismReceipt:
    """Verify SHA-384 replay determinism and zero Canon Law 1 hollowing bypasses fail-closed.

    Args:
        events: Primary studio session event transcript.
        replay_events: Optional second/replayed transcript to compare digests against.
        baseline_sha384: Optional expected SHA-384 hex digest (96 hex chars).
        verified_at: Optional explicit UTC ISO-8601 timestamp string.

    Returns:
        Immutable :class:`StudioDeterminismReceipt`.
    """
    non_determinism_reasons: list[str] = []
    hollowing_violations: list[str] = []

    if not events:
        non_determinism_reasons.append("empty_transcript")
        replay_sha384 = hashlib.sha384(b"[]").hexdigest()
        return StudioDeterminismReceipt(
            deterministic=False,
            replay_sha384=replay_sha384,
            baseline_sha384=baseline_sha384,
            hollowing_violations=(),
            non_determinism_reasons=tuple(non_determinism_reasons),
            verified_at=verified_at if verified_at is not None else _utc_now_iso(),
            event_count=0,
        )

    primary_nd, primary_hv = _check_transcript_integrity(events)
    non_determinism_reasons.extend(primary_nd)
    hollowing_violations.extend(primary_hv)

    replay_sha384 = compute_studio_replay_sha384(events)

    if replay_events is not None:
        if not replay_events:
            non_determinism_reasons.append("empty_replay_transcript")
        else:
            replay_nd, replay_hv = _check_transcript_integrity(replay_events, label="replay")
            non_determinism_reasons.extend(replay_nd)
            hollowing_violations.extend(replay_hv)

            second_sha384 = compute_studio_replay_sha384(replay_events)
            if second_sha384 != replay_sha384:
                non_determinism_reasons.append(
                    f"replay_digest_mismatch:{replay_sha384[:16]}!={second_sha384[:16]}"
                )

    normalized_baseline: str | None = None
    if baseline_sha384 is not None:
        normalized_baseline = baseline_sha384.strip().lower()
        if len(normalized_baseline) != 96 or any(
            ch not in "0123456789abcdef" for ch in normalized_baseline
        ):
            non_determinism_reasons.append("invalid_baseline_sha384")
        elif replay_sha384 != normalized_baseline:
            non_determinism_reasons.append(
                f"baseline_digest_mismatch:{replay_sha384[:16]}!={normalized_baseline[:16]}"
            )

    dedup_nd = tuple(dict.fromkeys(non_determinism_reasons))
    dedup_hv = tuple(dict.fromkeys(hollowing_violations))
    deterministic = not dedup_nd and not dedup_hv

    return StudioDeterminismReceipt(
        deterministic=deterministic,
        replay_sha384=replay_sha384,
        baseline_sha384=normalized_baseline,
        hollowing_violations=dedup_hv,
        non_determinism_reasons=dedup_nd,
        verified_at=verified_at if verified_at is not None else _utc_now_iso(),
        event_count=len(events),
    )
