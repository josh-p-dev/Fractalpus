"""Heartbeat Quorum & Split-Brain Guard for Multi-Repo Autopilot Supervisors.

Pure Python 3.10+ stdlib fail-closed quorum evaluator and fencing-token guard
(FB-1 / #8901). Detects competing primaries, stale epochs, future clock skew,
malformed payloads, and quorum loss before any supervisor executes work.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .rss_leak_watchdog import RSSSample, evaluate_rss_leak_watchdog

_PRIMARY_ROLE = "primary"
_DEFAULT_ROLE = "witness"
_DEFAULT_TTL_SECONDS = 30.0
_DEFAULT_CLOCK_SKEW_SECONDS = 5.0
_SCHEMA_VERSION = "1.0"


def _parse_utc_datetime(value: datetime | str, *, name: str) -> datetime:
    """Parse a timezone-aware datetime or ISO-8601 UTC string (Python 3.10 safe)."""
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(f"{name} must be timezone-aware")
        return value.astimezone(timezone.utc)
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a timezone-aware datetime or ISO-8601 string")
    raw = value.strip()
    if not raw:
        raise ValueError(f"{name} must not be blank")
    normalized = f"{raw[:-1]}+00:00" if raw.endswith(("Z", "z")) else raw
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return parsed.astimezone(timezone.utc)


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _require_non_negative_int(value: Any, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be a non-negative integer (bool rejected)")
    if value < 0:
        raise ValueError(f"{name} must be >= 0")
    return value


def _require_positive_int(value: Any, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be a positive integer (bool rejected)")
    if value < 1:
        raise ValueError(f"{name} must be >= 1")
    return value


def _require_finite_float(value: Any, *, name: str, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite number (bool rejected)")
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"{name} must be finite")
    if positive and parsed <= 0.0:
        raise ValueError(f"{name} must be > 0")
    if not positive and parsed < 0.0:
        raise ValueError(f"{name} must be >= 0")
    return parsed


def _require_non_blank_str(value: Any, *, name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{name} must not be blank")
    return stripped


@dataclass(frozen=True)
class SupervisorHeartbeat:
    """Validated heartbeat record emitted by a supervisor or witness node."""

    supervisor_id: str
    epoch: int
    fencing_token: int
    observed_utc: str
    is_primary: bool = False
    role: str = _DEFAULT_ROLE
    ttl_seconds: float = _DEFAULT_TTL_SECONDS
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "supervisor_id": self.supervisor_id,
            "epoch": self.epoch,
            "fencing_token": self.fencing_token,
            "observed_utc": self.observed_utc,
            "is_primary": self.is_primary,
            "role": self.role,
            "ttl_seconds": self.ttl_seconds,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, Any],
        *,
        default_ttl_seconds: float = _DEFAULT_TTL_SECONDS,
    ) -> SupervisorHeartbeat:
        """Strictly parse and validate a heartbeat mapping."""
        if not isinstance(raw, Mapping):
            raise TypeError("heartbeat payload must be a mapping")
        fallback_ttl = _require_finite_float(
            default_ttl_seconds, name="default_ttl_seconds", positive=True
        )
        supervisor_id = _require_non_blank_str(raw.get("supervisor_id"), name="supervisor_id")
        epoch = _require_non_negative_int(raw.get("epoch"), name="epoch")
        fencing_token = _require_non_negative_int(raw.get("fencing_token"), name="fencing_token")
        raw_observed = raw.get("observed_utc")
        if raw_observed is None:
            raise ValueError("observed_utc is required")
        observed_dt = _parse_utc_datetime(raw_observed, name="observed_utc")
        observed_utc = _format_utc_iso(observed_dt)

        raw_is_primary = raw.get("is_primary", False)
        if not isinstance(raw_is_primary, bool):
            raise TypeError("is_primary must be a boolean")

        raw_role = raw.get("role", _DEFAULT_ROLE)
        if raw_role is None:
            role = _DEFAULT_ROLE
        else:
            role = _require_non_blank_str(raw_role, name="role")

        raw_ttl = raw.get("ttl_seconds", fallback_ttl)
        ttl_seconds = _require_finite_float(raw_ttl, name="ttl_seconds", positive=True)

        raw_metadata = raw.get("metadata")
        if raw_metadata is None:
            metadata: dict[str, Any] = {}
        elif isinstance(raw_metadata, Mapping):
            metadata = dict(raw_metadata)
        else:
            raise TypeError("metadata must be a mapping")

        return cls(
            supervisor_id=supervisor_id,
            epoch=epoch,
            fencing_token=fencing_token,
            observed_utc=observed_utc,
            is_primary=raw_is_primary,
            role=role,
            ttl_seconds=ttl_seconds,
            metadata=metadata,
        )


@dataclass(frozen=True)
class QuorumGuardDecision:
    """Fail-closed quorum evaluation decision and structured receipt."""

    granted: bool
    split_brain_detected: bool
    quorum_reached: bool
    active_epoch: int
    fencing_token: int
    winning_primary_id: str | None
    reason: str
    active_witness_count: int
    stale_witness_count: int
    required_quorum: int
    competing_primaries: tuple[str, ...]
    receipt: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "granted": self.granted,
            "split_brain_detected": self.split_brain_detected,
            "quorum_reached": self.quorum_reached,
            "active_epoch": self.active_epoch,
            "fencing_token": self.fencing_token,
            "winning_primary_id": self.winning_primary_id,
            "reason": self.reason,
            "active_witness_count": self.active_witness_count,
            "stale_witness_count": self.stale_witness_count,
            "required_quorum": self.required_quorum,
            "competing_primaries": list(self.competing_primaries),
            "receipt": dict(self.receipt),
        }


def _is_primary(hb: SupervisorHeartbeat) -> bool:
    return hb.is_primary or hb.role.strip().lower() == _PRIMARY_ROLE


def _build_decision(
    *,
    evaluated_utc: str,
    granted: bool,
    split_brain_detected: bool,
    quorum_reached: bool,
    active_epoch: int,
    fencing_token: int,
    winning_primary_id: str | None,
    reason: str,
    active_witness_count: int,
    stale_witness_count: int,
    required_quorum: int,
    competing_primaries: tuple[str, ...] = (),
    malformed_count: int = 0,
    clock_skewed_ids: Sequence[str] = (),
) -> QuorumGuardDecision:
    sorted_competing = tuple(sorted(set(competing_primaries)))
    sorted_skewed = sorted(set(clock_skewed_ids))
    receipt: dict[str, Any] = {
        "schema_version": _SCHEMA_VERSION,
        "evaluated_utc": evaluated_utc,
        "granted": granted,
        "split_brain_detected": split_brain_detected,
        "quorum_reached": quorum_reached,
        "active_epoch": active_epoch,
        "fencing_token": fencing_token,
        "winning_primary_id": winning_primary_id,
        "required_quorum": required_quorum,
        "active_witness_count": active_witness_count,
        "stale_witness_count": stale_witness_count,
        "competing_primaries": list(sorted_competing),
        "malformed_count": malformed_count,
        "clock_skewed_ids": sorted_skewed,
        "reason": reason,
    }
    return QuorumGuardDecision(
        granted=granted,
        split_brain_detected=split_brain_detected,
        quorum_reached=quorum_reached,
        active_epoch=active_epoch,
        fencing_token=fencing_token,
        winning_primary_id=winning_primary_id,
        reason=reason,
        active_witness_count=active_witness_count,
        stale_witness_count=stale_witness_count,
        required_quorum=required_quorum,
        competing_primaries=sorted_competing,
        receipt=receipt,
    )


def _normalize_heartbeat(
    item: SupervisorHeartbeat | Mapping[str, Any],
    *,
    default_ttl_seconds: float,
) -> tuple[SupervisorHeartbeat, datetime]:
    if isinstance(item, SupervisorHeartbeat):
        validated = SupervisorHeartbeat.from_mapping(
            {
                "supervisor_id": item.supervisor_id,
                "epoch": item.epoch,
                "fencing_token": item.fencing_token,
                "observed_utc": item.observed_utc,
                "is_primary": item.is_primary,
                "role": item.role,
                "ttl_seconds": item.ttl_seconds,
                "metadata": item.metadata,
            },
            default_ttl_seconds=default_ttl_seconds,
        )
    elif isinstance(item, Mapping):
        validated = SupervisorHeartbeat.from_mapping(
            item, default_ttl_seconds=default_ttl_seconds
        )
    else:
        raise TypeError("heartbeat item must be a SupervisorHeartbeat or mapping")
    observed_dt = _parse_utc_datetime(validated.observed_utc, name="observed_utc")
    return validated, observed_dt


def evaluate_heartbeat_quorum(
    heartbeats: Sequence[SupervisorHeartbeat | Mapping[str, Any]],
    *,
    now_utc: datetime | str | None = None,
    min_epoch: int = 0,
    min_fencing_token: int = 0,
    quorum_size: int | None = None,
    max_clock_skew_seconds: float = _DEFAULT_CLOCK_SKEW_SECONDS,
    candidate_primary_id: str | None = None,
    expected_epoch: int | None = None,
    default_ttl_seconds: float = _DEFAULT_TTL_SECONDS,
    rss_samples: Sequence[RSSSample | Mapping[str, Any]] | None = None,
    total_host_ram_bytes: int | None = None,
) -> QuorumGuardDecision:
    """Evaluate supervisor heartbeats and return a fail-closed quorum decision."""
    fallback_evaluated_utc = _format_utc_iso(datetime.now(timezone.utc))

    # Validate control parameters (fail closed on any invalid input).
    try:
        if now_utc is None:
            now_dt = datetime.now(timezone.utc)
        else:
            now_dt = _parse_utc_datetime(now_utc, name="now_utc")
        evaluated_utc = _format_utc_iso(now_dt)
    except (TypeError, ValueError):
        return _build_decision(
            evaluated_utc=fallback_evaluated_utc,
            granted=False,
            split_brain_detected=False,
            quorum_reached=False,
            active_epoch=0,
            fencing_token=0,
            winning_primary_id=None,
            reason="invalid_now_utc",
            active_witness_count=0,
            stale_witness_count=0,
            required_quorum=1,
        )

    try:
        skew_limit = _require_finite_float(
            max_clock_skew_seconds, name="max_clock_skew_seconds", positive=False
        )
        default_ttl = _require_finite_float(
            default_ttl_seconds, name="default_ttl_seconds", positive=True
        )
        min_epoch_val = _require_non_negative_int(min_epoch, name="min_epoch")
        min_token_val = _require_non_negative_int(
            min_fencing_token, name="min_fencing_token"
        )
        expected_epoch_val: int | None = (
            _require_non_negative_int(expected_epoch, name="expected_epoch")
            if expected_epoch is not None
            else None
        )
        explicit_quorum: int | None = (
            _require_positive_int(quorum_size, name="quorum_size")
            if quorum_size is not None
            else None
        )
    except (TypeError, ValueError):
        return _build_decision(
            evaluated_utc=evaluated_utc,
            granted=False,
            split_brain_detected=False,
            quorum_reached=False,
            active_epoch=0,
            fencing_token=0,
            winning_primary_id=None,
            reason="invalid_guard_parameters",
            active_witness_count=0,
            stale_witness_count=0,
            required_quorum=1,
        )

    req_quorum_fallback = explicit_quorum if explicit_quorum is not None else 1

    if isinstance(heartbeats, (str, bytes, bytearray, Mapping)) or not isinstance(
        heartbeats, Sequence
    ):
        return _build_decision(
            evaluated_utc=evaluated_utc,
            granted=False,
            split_brain_detected=False,
            quorum_reached=False,
            active_epoch=0,
            fencing_token=0,
            winning_primary_id=None,
            reason="malformed_heartbeat_input",
            active_witness_count=0,
            stale_witness_count=0,
            required_quorum=req_quorum_fallback,
            malformed_count=1,
        )

    if len(heartbeats) == 0:
        return _build_decision(
            evaluated_utc=evaluated_utc,
            granted=False,
            split_brain_detected=False,
            quorum_reached=False,
            active_epoch=0,
            fencing_token=0,
            winning_primary_id=None,
            reason="no_heartbeats",
            active_witness_count=0,
            stale_witness_count=0,
            required_quorum=req_quorum_fallback,
        )

    malformed_count = 0
    deduped: dict[str, tuple[SupervisorHeartbeat, datetime]] = {}
    for item in heartbeats:
        try:
            hb, observed_dt = _normalize_heartbeat(
                item, default_ttl_seconds=default_ttl
            )
        except (TypeError, ValueError):
            malformed_count += 1
            continue
        existing = deduped.get(hb.supervisor_id)
        rank = (hb.epoch, hb.fencing_token, observed_dt)
        if existing is None or rank > (
            existing[0].epoch,
            existing[0].fencing_token,
            existing[1],
        ):
            deduped[hb.supervisor_id] = (hb, observed_dt)

    if malformed_count > 0:
        return _build_decision(
            evaluated_utc=evaluated_utc,
            granted=False,
            split_brain_detected=False,
            quorum_reached=False,
            active_epoch=0,
            fencing_token=0,
            winning_primary_id=None,
            reason="malformed_heartbeat_input",
            active_witness_count=0,
            stale_witness_count=0,
            required_quorum=req_quorum_fallback,
            malformed_count=malformed_count,
        )

    fresh: list[SupervisorHeartbeat] = []
    stale: list[SupervisorHeartbeat] = []
    clock_skewed_ids: list[str] = []

    for hb, observed_dt in deduped.values():
        age_seconds = (now_dt - observed_dt).total_seconds()
        if age_seconds < -skew_limit:
            clock_skewed_ids.append(hb.supervisor_id)
        elif age_seconds <= hb.ttl_seconds:
            fresh.append(hb)
        else:
            stale.append(hb)

    required_quorum = (
        explicit_quorum if explicit_quorum is not None else (len(deduped) // 2) + 1
    )
    active_witness_count = len(fresh)
    stale_witness_count = len(stale)
    quorum_reached = active_witness_count >= required_quorum

    if clock_skewed_ids:
        return _build_decision(
            evaluated_utc=evaluated_utc,
            granted=False,
            split_brain_detected=False,
            quorum_reached=quorum_reached,
            active_epoch=0,
            fencing_token=0,
            winning_primary_id=None,
            reason="clock_skew_detected",
            active_witness_count=active_witness_count,
            stale_witness_count=stale_witness_count,
            required_quorum=required_quorum,
            clock_skewed_ids=clock_skewed_ids,
        )

    fresh_primaries = [hb for hb in fresh if _is_primary(hb)]
    stale_primaries = [hb for hb in stale if _is_primary(hb)]

    if len(fresh_primaries) >= 2:
        max_epoch = max(hb.epoch for hb in fresh_primaries)
        top_primaries = [hb for hb in fresh_primaries if hb.epoch == max_epoch]
        competing = tuple(sorted(hb.supervisor_id for hb in fresh_primaries))
        best_token = max(hb.fencing_token for hb in top_primaries)
        reason = (
            "split_brain_competing_primaries_equal_epoch"
            if len(top_primaries) >= 2
            else "split_brain_competing_primaries_stale_epoch"
        )
        return _build_decision(
            evaluated_utc=evaluated_utc,
            granted=False,
            split_brain_detected=True,
            quorum_reached=quorum_reached,
            active_epoch=max_epoch,
            fencing_token=best_token,
            winning_primary_id=None,
            reason=reason,
            active_witness_count=active_witness_count,
            stale_witness_count=stale_witness_count,
            required_quorum=required_quorum,
            competing_primaries=competing,
        )

    if len(fresh_primaries) == 0:
        reason = "no_fresh_primary" if stale_primaries else "no_primary"
        return _build_decision(
            evaluated_utc=evaluated_utc,
            granted=False,
            split_brain_detected=False,
            quorum_reached=quorum_reached,
            active_epoch=0,
            fencing_token=0,
            winning_primary_id=None,
            reason=reason,
            active_witness_count=active_witness_count,
            stale_witness_count=stale_witness_count,
            required_quorum=required_quorum,
        )

    winner = fresh_primaries[0]
    higher_stale_primaries = [hb for hb in stale_primaries if hb.epoch > winner.epoch]
    if higher_stale_primaries:
        competing = tuple(
            sorted(
                [winner.supervisor_id] + [hb.supervisor_id for hb in higher_stale_primaries]
            )
        )
        return _build_decision(
            evaluated_utc=evaluated_utc,
            granted=False,
            split_brain_detected=True,
            quorum_reached=quorum_reached,
            active_epoch=winner.epoch,
            fencing_token=winner.fencing_token,
            winning_primary_id=None,
            reason="split_brain_stale_primary_higher_epoch",
            active_witness_count=active_witness_count,
            stale_witness_count=stale_witness_count,
            required_quorum=required_quorum,
            competing_primaries=competing,
        )

    if winner.epoch < min_epoch_val:
        return _build_decision(
            evaluated_utc=evaluated_utc,
            granted=False,
            split_brain_detected=False,
            quorum_reached=quorum_reached,
            active_epoch=winner.epoch,
            fencing_token=winner.fencing_token,
            winning_primary_id=winner.supervisor_id,
            reason="stale_epoch_below_minimum",
            active_witness_count=active_witness_count,
            stale_witness_count=stale_witness_count,
            required_quorum=required_quorum,
        )

    if expected_epoch_val is not None and winner.epoch != expected_epoch_val:
        return _build_decision(
            evaluated_utc=evaluated_utc,
            granted=False,
            split_brain_detected=False,
            quorum_reached=quorum_reached,
            active_epoch=winner.epoch,
            fencing_token=winner.fencing_token,
            winning_primary_id=winner.supervisor_id,
            reason="epoch_mismatch",
            active_witness_count=active_witness_count,
            stale_witness_count=stale_witness_count,
            required_quorum=required_quorum,
        )

    if winner.fencing_token < min_token_val:
        return _build_decision(
            evaluated_utc=evaluated_utc,
            granted=False,
            split_brain_detected=False,
            quorum_reached=quorum_reached,
            active_epoch=winner.epoch,
            fencing_token=winner.fencing_token,
            winning_primary_id=winner.supervisor_id,
            reason="stale_fencing_token",
            active_witness_count=active_witness_count,
            stale_witness_count=stale_witness_count,
            required_quorum=required_quorum,
        )

    if candidate_primary_id is not None and winner.supervisor_id != candidate_primary_id:
        return _build_decision(
            evaluated_utc=evaluated_utc,
            granted=False,
            split_brain_detected=False,
            quorum_reached=quorum_reached,
            active_epoch=winner.epoch,
            fencing_token=winner.fencing_token,
            winning_primary_id=winner.supervisor_id,
            reason="candidate_not_elected_primary",
            active_witness_count=active_witness_count,
            stale_witness_count=stale_witness_count,
            required_quorum=required_quorum,
        )

    if not quorum_reached:
        return _build_decision(
            evaluated_utc=evaluated_utc,
            granted=False,
            split_brain_detected=False,
            quorum_reached=False,
            active_epoch=winner.epoch,
            fencing_token=winner.fencing_token,
            winning_primary_id=winner.supervisor_id,
            reason="quorum_not_reached",
            active_witness_count=active_witness_count,
            stale_witness_count=stale_witness_count,
            required_quorum=required_quorum,
        )

    decision = _build_decision(
        evaluated_utc=evaluated_utc,
        granted=True,
        split_brain_detected=False,
        quorum_reached=True,
        active_epoch=winner.epoch,
        fencing_token=winner.fencing_token,
        winning_primary_id=winner.supervisor_id,
        reason="quorum_granted",
        active_witness_count=active_witness_count,
        stale_witness_count=stale_witness_count,
        required_quorum=required_quorum,
    )
    if rss_samples is None:
        return decision

    try:
        verdict = evaluate_rss_leak_watchdog(
            rss_samples,
            total_host_ram_bytes=total_host_ram_bytes,
        )
    except (TypeError, ValueError):
        receipt = dict(decision.receipt)
        receipt["granted"] = False
        receipt["reason"] = "invalid_rss_samples"
        return QuorumGuardDecision(
            granted=False,
            split_brain_detected=decision.split_brain_detected,
            quorum_reached=decision.quorum_reached,
            active_epoch=decision.active_epoch,
            fencing_token=decision.fencing_token,
            winning_primary_id=decision.winning_primary_id,
            reason="invalid_rss_samples",
            active_witness_count=decision.active_witness_count,
            stale_witness_count=decision.stale_witness_count,
            required_quorum=decision.required_quorum,
            competing_primaries=decision.competing_primaries,
            receipt=receipt,
        )

    receipt = dict(decision.receipt)
    receipt["rss_watchdog"] = verdict.to_dict()
    if verdict.leak_detected and verdict.action == "rotate_daemon":
        receipt["granted"] = False
        receipt["reason"] = "rss_leak_rotation_required"
        return QuorumGuardDecision(
            granted=False,
            split_brain_detected=decision.split_brain_detected,
            quorum_reached=decision.quorum_reached,
            active_epoch=decision.active_epoch,
            fencing_token=decision.fencing_token,
            winning_primary_id=decision.winning_primary_id,
            reason="rss_leak_rotation_required",
            active_witness_count=decision.active_witness_count,
            stale_witness_count=decision.stale_witness_count,
            required_quorum=decision.required_quorum,
            competing_primaries=decision.competing_primaries,
            receipt=receipt,
        )

    return QuorumGuardDecision(
        granted=decision.granted,
        split_brain_detected=decision.split_brain_detected,
        quorum_reached=decision.quorum_reached,
        active_epoch=decision.active_epoch,
        fencing_token=decision.fencing_token,
        winning_primary_id=decision.winning_primary_id,
        reason=decision.reason,
        active_witness_count=decision.active_witness_count,
        stale_witness_count=decision.stale_witness_count,
        required_quorum=decision.required_quorum,
        competing_primaries=decision.competing_primaries,
        receipt=receipt,
    )


__all__ = [
    "QuorumGuardDecision",
    "SupervisorHeartbeat",
    "evaluate_heartbeat_quorum",
]
