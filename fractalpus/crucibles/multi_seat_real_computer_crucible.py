"""Multi-seat real-computer crucible: isolation, bleed detection, and Tier-B consent."""

from __future__ import annotations

import hmac
import time
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

TIER_B_CATEGORIES: frozenset[str] = frozenset(
    {
        "payments",
        "external_post",
        "external_message",
        "destructive_mutation",
        "login",
        "mfa",
        "captcha",
    }
)

VALID_EVIDENCE_KINDS: frozenset[str] = frozenset({"unit_verified", "live_verified"})


@dataclass(frozen=True)
class SeatLease:
    """Active resource ownership lease for a single isolated seat."""

    seat_id: str
    focus_owner: str
    input_lease_owner: str
    audio_sink_owner: str


@dataclass(frozen=True)
class BleedEvent:
    """Detected cross-seat ownership collision on a shared hardware channel."""

    channel: str
    resource_owner: str
    seats: tuple[str, ...]
    detected_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "resource_owner": self.resource_owner,
            "seats": list(self.seats),
            "detected_utc": self.detected_utc,
        }


@dataclass(frozen=True)
class TierBAction:
    """Candidate action evaluated against Tier-B human-consent boundaries."""

    action_id: str
    seat_id: str
    category: str
    description: str
    consent_token: str | None = None
    consent_approved: bool | None = None


@dataclass(frozen=True)
class TierBTransition:
    """State transition recorded when evaluating a Tier-B action."""

    action_id: str
    seat_id: str
    category: str
    from_state: str
    to_state: str
    reason: str
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_id": self.action_id,
            "seat_id": self.seat_id,
            "category": self.category,
            "from_state": self.from_state,
            "to_state": self.to_state,
            "reason": self.reason,
            "timestamp_utc": self.timestamp_utc,
        }


@dataclass(frozen=True)
class CrucibleReceipt:
    """Structured result emitted by a multi-seat crucible run."""

    ok: bool
    evidence_kind: str
    seat_count: int
    bleed_events: tuple[BleedEvent, ...]
    tier_b_transitions: tuple[TierBTransition, ...]
    completed_utc: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "evidence_kind": self.evidence_kind,
            "seat_count": self.seat_count,
            "bleed_events": [event.to_dict() for event in self.bleed_events],
            "tier_b_transitions": [tx.to_dict() for tx in self.tier_b_transitions],
            "completed_utc": self.completed_utc,
            "detail": self.detail,
        }


def utc_now_iso() -> str:
    """Return the current timezone.utc timestamp as an ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()


def detect_seat_bleed(seats: Sequence[SeatLease]) -> list[BleedEvent]:
    """Detect focus, input, or audio ownership collisions across distinct seats."""
    now = utc_now_iso()
    channels = (
        ("focus", lambda lease: lease.focus_owner),
        ("input", lambda lease: lease.input_lease_owner),
        ("audio", lambda lease: lease.audio_sink_owner),
    )
    events: list[BleedEvent] = []
    for channel_name, getter in channels:
        owners: dict[str, set[str]] = defaultdict(set)
        for lease in seats:
            owner = getter(lease)
            if owner:
                owners[owner].add(lease.seat_id)
        for owner, seat_ids in sorted(owners.items()):
            if len(seat_ids) > 1:
                events.append(
                    BleedEvent(
                        channel=channel_name,
                        resource_owner=owner,
                        seats=tuple(sorted(seat_ids)),
                        detected_utc=now,
                    )
                )
    return events


def evaluate_tier_b_action(
    action: TierBAction,
    *,
    valid_tokens: Mapping[str, str] | None = None,
) -> TierBTransition:
    """Evaluate a single action against Tier-B consent rules."""
    now = utc_now_iso()
    if action.category not in TIER_B_CATEGORIES:
        return TierBTransition(
            action_id=action.action_id,
            seat_id=action.seat_id,
            category=action.category,
            from_state="pending",
            to_state="resumed",
            reason="tier_a_autonomous",
            timestamp_utc=now,
        )

    if action.consent_approved is None:
        return TierBTransition(
            action_id=action.action_id,
            seat_id=action.seat_id,
            category=action.category,
            from_state="pending",
            to_state="paused_for_consent",
            reason="awaiting_human_consent",
            timestamp_utc=now,
        )

    if action.consent_approved is False:
        return TierBTransition(
            action_id=action.action_id,
            seat_id=action.seat_id,
            category=action.category,
            from_state="paused_for_consent",
            to_state="denied",
            reason="explicit_denial",
            timestamp_utc=now,
        )

    token = action.consent_token or ""
    if not token:
        return TierBTransition(
            action_id=action.action_id,
            seat_id=action.seat_id,
            category=action.category,
            from_state="paused_for_consent",
            to_state="denied",
            reason="missing_or_invalid_consent_token",
            timestamp_utc=now,
        )

    if valid_tokens is not None:
        expected = valid_tokens.get(action.action_id)
        if not expected or not hmac.compare_digest(token, expected):
            return TierBTransition(
                action_id=action.action_id,
                seat_id=action.seat_id,
                category=action.category,
                from_state="paused_for_consent",
                to_state="denied",
                reason="missing_or_invalid_consent_token",
                timestamp_utc=now,
            )

    return TierBTransition(
        action_id=action.action_id,
        seat_id=action.seat_id,
        category=action.category,
        from_state="paused_for_consent",
        to_state="resumed",
        reason="consent_token_verified",
        timestamp_utc=now,
    )


def resolve_evidence_kind(
    *,
    simulated: bool,
    live_hardware_verified: bool = False,
) -> str:
    """Apply the Honesty Ladder to classify verification evidence."""
    if not simulated and live_hardware_verified:
        return "live_verified"
    return "unit_verified"


def run_multi_seat_crucible(
    seats: Sequence[SeatLease],
    tier_b_actions: Sequence[TierBAction] = (),
    *,
    valid_tokens: Mapping[str, str] | None = None,
    simulated: bool = True,
    live_hardware_verified: bool = False,
) -> CrucibleReceipt:
    """Run seat-bleed detection and Tier-B consent evaluation across seats."""
    bleed_events = tuple(detect_seat_bleed(seats))
    transitions = tuple(
        evaluate_tier_b_action(action, valid_tokens=valid_tokens)
        for action in tier_b_actions
    )
    ok = len(bleed_events) == 0 and all(tx.to_state != "denied" for tx in transitions)
    evidence_kind = resolve_evidence_kind(
        simulated=simulated,
        live_hardware_verified=live_hardware_verified,
    )
    detail = (
        f"seats={len(seats)} bleed_events={len(bleed_events)} "
        f"tier_b_transitions={len(transitions)} evidence_kind={evidence_kind}"
    )
    return CrucibleReceipt(
        ok=ok,
        evidence_kind=evidence_kind,
        seat_count=len(seats),
        bleed_events=bleed_events,
        tier_b_transitions=transitions,
        completed_utc=utc_now_iso(),
        detail=detail,
    )


def run_multi_seat_canary() -> dict[str, Any]:
    """Run a fast synthetic 2-seat isolation and Tier-B pause canary."""
    start = time.perf_counter()
    seats = (
        SeatLease(
            seat_id="seat-alpha",
            focus_owner="window-alpha",
            input_lease_owner="input-alpha",
            audio_sink_owner="sink-alpha",
        ),
        SeatLease(
            seat_id="seat-beta",
            focus_owner="window-beta",
            input_lease_owner="input-beta",
            audio_sink_owner="sink-beta",
        ),
    )
    actions = (
        TierBAction(
            action_id="canary-tier-b-1",
            seat_id="seat-alpha",
            category="payments",
            description="Synthetic payment pause check",
            consent_approved=None,
        ),
    )
    receipt = run_multi_seat_crucible(
        seats,
        actions,
        simulated=True,
        live_hardware_verified=False,
    )
    elapsed_ms = round((time.perf_counter() - start) * 1000, 3)
    return {
        "id": "multi_seat_real_computer_crucible",
        "ok": receipt.ok,
        "elapsed_ms": elapsed_ms,
        "detail": receipt.detail,
        "receipt": receipt.to_dict(),
    }


def run_multi_seat_hardware_soak_crucible(
    seats: Sequence[SeatLease],
    actions: Sequence[Any],
    *,
    before_snapshots: Sequence[Any] = (),
    after_snapshots: Sequence[Any] = (),
    backpressure_signals: Sequence[Any] = (),
    action_executor: Any = None,
    p95_budget_ms: float = 250.0,
    handle_tolerance: int = 0,
    process_tolerance: int = 0,
    simulated: bool = True,
    live_hardware_verified: bool = False,
) -> Any:
    """Delegate to the multi-seat hardware soak harness without circular imports."""
    from fractalpus.crucibles.multi_seat_hardware_soak import (
        run_multi_seat_hardware_soak,
    )

    return run_multi_seat_hardware_soak(
        seats,
        actions,
        before_snapshots=before_snapshots,
        after_snapshots=after_snapshots,
        backpressure_signals=backpressure_signals,
        action_executor=action_executor,
        p95_budget_ms=p95_budget_ms,
        handle_tolerance=handle_tolerance,
        process_tolerance=process_tolerance,
        simulated=simulated,
        live_hardware_verified=live_hardware_verified,
    )

