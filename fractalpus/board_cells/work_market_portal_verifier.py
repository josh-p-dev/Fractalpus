"""Pure-stdlib verifier for Native Work-Market Portal claims, state, and events.

Validates disjointness, expiry boundaries (``at_time >= expires_at``), record
schema integrity, state consistency, and hash-chain integrity without mutating
any ledger or invoking external services.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fractalpus.board_cells.glob_overlap import globs_may_overlap, normalize_owned_glob
from fractalpus.board_cells.work_market.ledger import verify_chain
from fractalpus.board_cells.work_market.portal import replay_events

CATEGORY_COLLISION = "collision"
CATEGORY_EXPIRED = "expired"
CATEGORY_MALFORMED = "malformed"
CATEGORY_INCONSISTENT = "inconsistent"

TERMINAL_TASK_STATUSES: frozenset[str] = frozenset({"MERGED", "CLOSED", "CANCELLED"})


@dataclass(frozen=True)
class PortalViolation:
    """Single deterministic verification failure emitted by the portal verifier."""

    code: str
    category: str
    message: str
    task_id: str | None = None
    worker_id: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "category": self.category,
            "message": self.message,
            "task_id": self.task_id,
            "worker_id": self.worker_id,
            "detail": dict(self.detail),
        }


@dataclass(frozen=True)
class PortalVerificationResult:
    """Aggregate result returned by claim, state, and event verifiers."""

    ok: bool
    violations: tuple[PortalViolation, ...] = ()
    checked_claims: int = 0
    checked_offers: int = 0
    collision_count: int = 0
    expired_count: int = 0
    malformed_count: int = 0
    inconsistent_count: int = 0

    @property
    def violation_codes(self) -> tuple[str, ...]:
        return tuple(v.code for v in self.violations)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "violation_codes": list(self.violation_codes),
            "violations": [v.to_dict() for v in self.violations],
            "checked_claims": self.checked_claims,
            "checked_offers": self.checked_offers,
            "collision_count": self.collision_count,
            "expired_count": self.expired_count,
            "malformed_count": self.malformed_count,
            "inconsistent_count": self.inconsistent_count,
        }


def _build_result(
    violations: Sequence[PortalViolation],
    *,
    checked_claims: int = 0,
    checked_offers: int = 0,
) -> PortalVerificationResult:
    v_tuple = tuple(violations)
    collision_count = sum(1 for v in v_tuple if v.category == CATEGORY_COLLISION)
    expired_count = sum(1 for v in v_tuple if v.category == CATEGORY_EXPIRED)
    malformed_count = sum(1 for v in v_tuple if v.category == CATEGORY_MALFORMED)
    inconsistent_count = sum(1 for v in v_tuple if v.category == CATEGORY_INCONSISTENT)
    return PortalVerificationResult(
        ok=len(v_tuple) == 0,
        violations=v_tuple,
        checked_claims=checked_claims,
        checked_offers=checked_offers,
        collision_count=collision_count,
        expired_count=expired_count,
        malformed_count=malformed_count,
        inconsistent_count=inconsistent_count,
    )


def parse_utc_timestamp(value: datetime | str) -> datetime:
    """Parse a ``datetime`` or ISO-8601 string and normalize it to UTC."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValueError("Timestamp string must not be empty.")
        if raw.endswith("Z"):
            raw = f"{raw[:-1]}+00:00"
        parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    raise ValueError(
        f"Expected datetime or ISO-8601 string, got {type(value).__name__}."
    )


def format_utc_timestamp(dt: datetime) -> str:
    """Format a datetime as canonical UTC ISO-8601 ending in ``Z``."""
    return parse_utc_timestamp(dt).isoformat().replace("+00:00", "Z")


def is_expired(expires_at: datetime | str, at_time: datetime | str) -> bool:
    """Return ``True`` when ``at_time >= expires_at`` (exact boundary is expired)."""
    return parse_utc_timestamp(at_time) >= parse_utc_timestamp(expires_at)


def _normalize_glob_sequence(raw_globs: Any) -> list[str]:
    if not isinstance(raw_globs, (list, tuple, set)):
        raise ValueError("owned_globs must be a sequence of repo-relative glob strings.")  # noqa: TRY004
    normalized: list[str] = []
    seen: set[str] = set()
    for item in raw_globs:
        norm = normalize_owned_glob(item)
        key = norm.lower()
        if key not in seen:
            seen.add(key)
            normalized.append(norm)
    if not normalized:
        raise ValueError("owned_globs must contain at least one valid glob.")
    return normalized


def _normalize_offers(
    offers: Mapping[str, Mapping[str, Any]] | Sequence[Mapping[str, Any]] | None,
    *,
    now_dt: datetime,
    violations: list[PortalViolation],
) -> tuple[dict[str, Mapping[str, Any]], int]:
    if offers is None:
        return {}, 0

    offer_map: dict[str, Mapping[str, Any]] = {}
    items: list[tuple[str | None, Any]] = []

    if isinstance(offers, Mapping):
        for key, value in offers.items():
            items.append((str(key).strip() if isinstance(key, str) else None, value))
    elif isinstance(offers, Sequence) and not isinstance(offers, (str, bytes, bytearray)):
        for value in offers:
            items.append((None, value))
    else:
        violations.append(
            PortalViolation(
                code="MALFORMED_OFFERS_COLLECTION",
                category=CATEGORY_MALFORMED,
                message=f"offers must be a mapping or sequence, got {type(offers).__name__}.",
            )
        )
        return {}, 0

    for key_task_id, offer in items:
        if not isinstance(offer, Mapping):
            violations.append(
                PortalViolation(
                    code="MALFORMED_OFFER",
                    category=CATEGORY_MALFORMED,
                    message=f"Offer must be a mapping, got {type(offer).__name__}.",
                    task_id=key_task_id,
                )
            )
            continue

        raw_tid = offer.get("task_id", key_task_id)
        task_id = raw_tid.strip() if isinstance(raw_tid, str) and raw_tid.strip() else None
        if task_id is None:
            violations.append(
                PortalViolation(
                    code="MALFORMED_OFFER",
                    category=CATEGORY_MALFORMED,
                    message="Offer is missing a valid non-empty task_id.",
                )
            )
            continue

        if task_id in offer_map:
            violations.append(
                PortalViolation(
                    code="DUPLICATE_OFFER",
                    category=CATEGORY_INCONSISTENT,
                    message=f"Duplicate offer entry for task {task_id!r}.",
                    task_id=task_id,
                )
            )
            continue

        offer_map[task_id] = offer

        if "owned_globs" in offer and offer.get("owned_globs") is not None:
            try:
                _normalize_glob_sequence(offer.get("owned_globs"))
            except ValueError as exc:
                violations.append(
                    PortalViolation(
                        code="INVALID_OFFER_GLOBS",
                        category=CATEGORY_MALFORMED,
                        message=f"Offer {task_id!r} has invalid owned_globs: {exc}",
                        task_id=task_id,
                    )
                )

        if "expires_at" in offer and offer.get("expires_at") is not None:
            try:
                exp_dt = parse_utc_timestamp(offer["expires_at"])
            except ValueError as exc:
                violations.append(
                    PortalViolation(
                        code="INVALID_OFFER_TIMESTAMP",
                        category=CATEGORY_MALFORMED,
                        message=f"Offer {task_id!r} has invalid expires_at: {exc}",
                        task_id=task_id,
                    )
                )
            else:
                if now_dt >= exp_dt:
                    violations.append(
                        PortalViolation(
                            code="EXPIRED_OFFER",
                            category=CATEGORY_EXPIRED,
                            message=(
                                f"Offer {task_id!r} expired at {format_utc_timestamp(exp_dt)} "
                                f"(checked at {format_utc_timestamp(now_dt)})."
                            ),
                            task_id=task_id,
                            detail={
                                "expires_at": format_utc_timestamp(exp_dt),
                                "at_time": format_utc_timestamp(now_dt),
                            },
                        )
                    )

    return offer_map, len(items)


def _validate_claim_record(
    claim: Any,
    *,
    index: int,
    now_dt: datetime,
    violations: list[PortalViolation],
) -> tuple[str, str, list[str], int | None] | None:
    if not isinstance(claim, Mapping):
        violations.append(
            PortalViolation(
                code="MALFORMED_CLAIM",
                category=CATEGORY_MALFORMED,
                message=f"Claim at index {index} must be a mapping, got {type(claim).__name__}.",
                detail={"index": index},
            )
        )
        return None

    missing: list[str] = []
    raw_task_id = claim.get("task_id")
    raw_worker_id = claim.get("worker_id")
    if not isinstance(raw_task_id, str) or not raw_task_id.strip():
        missing.append("task_id")
    if not isinstance(raw_worker_id, str) or not raw_worker_id.strip():
        missing.append("worker_id")
    if "owned_globs" not in claim or claim.get("owned_globs") is None:
        missing.append("owned_globs")

    task_id = raw_task_id.strip() if isinstance(raw_task_id, str) and raw_task_id.strip() else None
    worker_id = (
        raw_worker_id.strip() if isinstance(raw_worker_id, str) and raw_worker_id.strip() else None
    )

    if missing:
        violations.append(
            PortalViolation(
                code="MISSING_REQUIRED_FIELDS",
                category=CATEGORY_MALFORMED,
                message=f"Claim at index {index} missing required fields: {missing}.",
                task_id=task_id,
                worker_id=worker_id,
                detail={"index": index, "missing": missing},
            )
        )
        return None

    norm_globs: list[str] = []
    try:
        norm_globs = _normalize_glob_sequence(claim.get("owned_globs"))
    except ValueError as exc:
        violations.append(
            PortalViolation(
                code="INVALID_OWNED_GLOBS",
                category=CATEGORY_MALFORMED,
                message=f"Claim for task {task_id!r} has invalid owned_globs: {exc}",
                task_id=task_id,
                worker_id=worker_id,
            )
        )

    fencing_token: int | None = None
    if "fencing_token" in claim and claim.get("fencing_token") is not None:
        raw_token = claim["fencing_token"]
        if isinstance(raw_token, bool) or not isinstance(raw_token, int) or raw_token <= 0:
            violations.append(
                PortalViolation(
                    code="INVALID_FENCING_TOKEN",
                    category=CATEGORY_MALFORMED,
                    message=f"fencing_token must be a positive int, got {raw_token!r}.",
                    task_id=task_id,
                    worker_id=worker_id,
                )
            )
        else:
            fencing_token = raw_token

    if "ttl_seconds" in claim and claim.get("ttl_seconds") is not None:
        raw_ttl = claim["ttl_seconds"]
        if (
            isinstance(raw_ttl, bool)
            or not isinstance(raw_ttl, (int, float))
            or not math.isfinite(float(raw_ttl))
            or float(raw_ttl) <= 0.0
        ):
            violations.append(
                PortalViolation(
                    code="INVALID_TTL",
                    category=CATEGORY_MALFORMED,
                    message=f"ttl_seconds must be a finite number > 0, got {raw_ttl!r}.",
                    task_id=task_id,
                    worker_id=worker_id,
                )
            )

    if "bid_score" in claim and claim.get("bid_score") is not None:
        raw_score = claim["bid_score"]
        if (
            isinstance(raw_score, bool)
            or not isinstance(raw_score, (int, float))
            or not math.isfinite(float(raw_score))
        ):
            violations.append(
                PortalViolation(
                    code="INVALID_BID_SCORE",
                    category=CATEGORY_MALFORMED,
                    message=f"bid_score must be a finite number, got {raw_score!r}.",
                    task_id=task_id,
                    worker_id=worker_id,
                )
            )

    expires_dt: datetime | None = None
    if "expires_at" in claim and claim.get("expires_at") is not None:
        try:
            expires_dt = parse_utc_timestamp(claim["expires_at"])
        except ValueError as exc:
            violations.append(
                PortalViolation(
                    code="INVALID_TIMESTAMP",
                    category=CATEGORY_MALFORMED,
                    message=f"Claim {task_id!r} has invalid expires_at: {exc}",
                    task_id=task_id,
                    worker_id=worker_id,
                    detail={"field": "expires_at"},
                )
            )
        else:
            if now_dt >= expires_dt:
                violations.append(
                    PortalViolation(
                        code="EXPIRED_CLAIM",
                        category=CATEGORY_EXPIRED,
                        message=(
                            f"Claim {task_id!r} expired at {format_utc_timestamp(expires_dt)} "
                            f"(checked at {format_utc_timestamp(now_dt)})."
                        ),
                        task_id=task_id,
                        worker_id=worker_id,
                        detail={
                            "expires_at": format_utc_timestamp(expires_dt),
                            "at_time": format_utc_timestamp(now_dt),
                        },
                    )
                )

    for ts_field in ("granted_at", "claimed_at"):
        if ts_field in claim and claim.get(ts_field) is not None:
            try:
                start_dt = parse_utc_timestamp(claim[ts_field])
            except ValueError as exc:
                violations.append(
                    PortalViolation(
                        code="INVALID_TIMESTAMP",
                        category=CATEGORY_MALFORMED,
                        message=f"Claim {task_id!r} has invalid {ts_field}: {exc}",
                        task_id=task_id,
                        worker_id=worker_id,
                        detail={"field": ts_field},
                    )
                )
            else:
                if expires_dt is not None and start_dt > expires_dt:
                    violations.append(
                        PortalViolation(
                            code="INCONSISTENT_TIMESTAMPS",
                            category=CATEGORY_INCONSISTENT,
                            message=(
                                f"Claim {task_id!r} has {ts_field} "
                                f"({format_utc_timestamp(start_dt)}) after expires_at "
                                f"({format_utc_timestamp(expires_dt)})."
                            ),
                            task_id=task_id,
                            worker_id=worker_id,
                            detail={
                                ts_field: format_utc_timestamp(start_dt),
                                "expires_at": format_utc_timestamp(expires_dt),
                            },
                        )
                    )

    assert task_id is not None and worker_id is not None
    return task_id, worker_id, norm_globs, fencing_token


def verify_portal_claims(
    claims: Sequence[Mapping[str, Any]],
    *,
    offers: Mapping[str, Mapping[str, Any]] | Sequence[Mapping[str, Any]] | None = None,
    now: datetime | str | None = None,
) -> PortalVerificationResult:
    """Verify a collection of portal claims for collisions, expiry, and integrity."""
    violations: list[PortalViolation] = []
    try:
        now_dt = (
            datetime.now(timezone.utc) if now is None else parse_utc_timestamp(now)
        )
    except ValueError as exc:
        violations.append(
            PortalViolation(
                code="INVALID_TIMESTAMP",
                category=CATEGORY_MALFORMED,
                message=f"Invalid verification reference time now: {exc}",
                detail={"field": "now"},
            )
        )
        return _build_result(violations, checked_claims=0, checked_offers=0)

    offer_map, checked_offers = _normalize_offers(
        offers, now_dt=now_dt, violations=violations
    )

    seen_tasks: set[str] = set()
    seen_tokens: dict[int, str] = {}
    valid_entries: list[tuple[str, str, list[str]]] = []

    for idx, claim in enumerate(claims):
        parsed = _validate_claim_record(
            claim, index=idx, now_dt=now_dt, violations=violations
        )
        if parsed is None:
            continue
        task_id, worker_id, norm_globs, fencing_token = parsed

        if task_id in seen_tasks:
            violations.append(
                PortalViolation(
                    code="DUPLICATE_TASK_CLAIM",
                    category=CATEGORY_COLLISION,
                    message=f"Duplicate active claim detected for task {task_id!r}.",
                    task_id=task_id,
                    worker_id=worker_id,
                )
            )
        else:
            seen_tasks.add(task_id)

        if fencing_token is not None:
            if fencing_token in seen_tokens:
                violations.append(
                    PortalViolation(
                        code="DUPLICATE_FENCING_TOKEN",
                        category=CATEGORY_INCONSISTENT,
                        message=(
                            f"Duplicate fencing_token {fencing_token} shared by tasks "
                            f"{seen_tokens[fencing_token]!r} and {task_id!r}."
                        ),
                        task_id=task_id,
                        worker_id=worker_id,
                        detail={
                            "fencing_token": fencing_token,
                            "other_task_id": seen_tokens[fencing_token],
                        },
                    )
                )
            else:
                seen_tokens[fencing_token] = task_id

        if offers is not None:
            offer = offer_map.get(task_id)
            if offer is None:
                violations.append(
                    PortalViolation(
                        code="UNKNOWN_OFFER",
                        category=CATEGORY_INCONSISTENT,
                        message=f"Claim references unknown task/offer {task_id!r}.",
                        task_id=task_id,
                        worker_id=worker_id,
                    )
                )
            else:
                status = str(offer.get("status") or "").strip().upper()
                if status in TERMINAL_TASK_STATUSES:
                    violations.append(
                        PortalViolation(
                            code="CLAIM_ON_TERMINAL_TASK",
                            category=CATEGORY_INCONSISTENT,
                            message=f"Claim targets terminal task {task_id!r} (status={status}).",
                            task_id=task_id,
                            worker_id=worker_id,
                            detail={"status": status},
                        )
                    )
                active_worker = offer.get("active_worker_id")
                if (
                    isinstance(active_worker, str)
                    and active_worker.strip()
                    and active_worker.strip() != worker_id
                ):
                    violations.append(
                        PortalViolation(
                            code="WORKER_STATE_MISMATCH",
                            category=CATEGORY_INCONSISTENT,
                            message=(
                                f"Claim worker {worker_id!r} mismatches task {task_id!r} "
                                f"active_worker_id {active_worker.strip()!r}."
                            ),
                            task_id=task_id,
                            worker_id=worker_id,
                            detail={"active_worker_id": active_worker.strip()},
                        )
                    )

        if norm_globs:
            valid_entries.append((task_id, worker_id, norm_globs))

    for i in range(len(valid_entries)):
        task_a, worker_a, globs_a = valid_entries[i]
        for j in range(i + 1, len(valid_entries)):
            task_b, worker_b, globs_b = valid_entries[j]
            if task_a == task_b:
                continue
            for ga in globs_a:
                for gb in globs_b:
                    if globs_may_overlap(ga, gb):
                        violations.append(
                            PortalViolation(
                                code="GLOB_COLLISION",
                                category=CATEGORY_COLLISION,
                                message=(
                                    f"Glob collision between task {task_a!r} ({ga}) "
                                    f"and task {task_b!r} ({gb})."
                                ),
                                task_id=task_a,
                                worker_id=worker_a,
                                detail={
                                    "other_task_id": task_b,
                                    "other_worker_id": worker_b,
                                    "glob_a": ga,
                                    "glob_b": gb,
                                },
                            )
                        )

    return _build_result(
        violations,
        checked_claims=len(claims),
        checked_offers=checked_offers,
    )


def verify_portal_state(
    state: Mapping[str, Any],
    *,
    now: datetime | str | None = None,
) -> PortalVerificationResult:
    """Verify a ``WorkMarketEngine.snapshot()`` or ``replay_events()`` state dict."""
    if not isinstance(state, Mapping):
        return _build_result(
            [
                PortalViolation(
                    code="MALFORMED_CLAIM",
                    category=CATEGORY_MALFORMED,
                    message=f"Portal state must be a mapping, got {type(state).__name__}.",
                )
            ]
        )

    raw_tasks = state.get("tasks")
    raw_leases = state.get("active_leases")
    offers = raw_tasks if isinstance(raw_tasks, Mapping) else {}
    if isinstance(raw_leases, Mapping):
        claims: list[Mapping[str, Any]] = list(raw_leases.values())
    elif isinstance(raw_leases, Sequence) and not isinstance(
        raw_leases, (str, bytes, bytearray)
    ):
        claims = list(raw_leases)
    else:
        claims = []

    return verify_portal_claims(claims, offers=offers, now=now)


def verify_portal_events(
    events: Sequence[Any],
    *,
    now: datetime | str | None = None,
) -> PortalVerificationResult:
    """Verify hash-chain integrity of ``events``, replay them, and verify resulting state."""
    chain = verify_chain(list(events), fail_closed=False)
    if not chain["ok"]:
        violations = [
            PortalViolation(
                code="CHAIN_INTEGRITY_ERROR",
                category=CATEGORY_INCONSISTENT,
                message=(
                    f"Event hash-chain integrity failed with "
                    f"{len(chain['errors'])} error(s)."
                ),
                detail={"errors": list(chain["errors"])},
            )
        ]
        return _build_result(violations)

    state = replay_events(list(events))
    return verify_portal_state(state, now=now)
