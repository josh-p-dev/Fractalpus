"""Multi-Seat Blind Witness Grader for concurrent real-computer runs (YH-3, #7585).

Pure Python 3.10+ standard library only.

Evaluates concurrent multi-seat real-computer outputs against:
1. **Information Isolation**: strips builder self-reports, candidate diffs, and
   seat/model identity leakage before grading (reusing the SSOT forbidden-key
   sets from ``fractalpus.eval.blind_witness_grader``).
2. **Honesty Ladder Provenance**: distinguishes ``intended``, ``implemented``,
   ``unit_verified``, and ``live_verified`` with concrete receipt hashes and
   fails closed when ``unit_verified`` or ``live_verified`` is claimed without
   observed evidence.
3. **Cross-Seat Non-Interference**: detects shared window/desktop/focus
   collisions, cross-seat output directory/artifact overwrites, and leaked
   session/state tokens across concurrent seats.
4. **Consequential 3-Outcome Verdict** (``act`` / ``escalate`` / ``hold``) with
   structured per-seat and cross-seat violation receipts.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

Decision = Literal["act", "escalate", "hold"]

HONESTY_LADDER_RANKS: dict[str, int] = {
    "intended": 0,
    "implemented": 1,
    "unit_verified": 2,
    "live_verified": 3,
}

# Canonical forbidden-key sets matching fractalpus.eval.blind_witness_grader.
# Imported lazily via _isolation_key_sets() to avoid circular imports.
_FALLBACK_SELF_REPORT_KEYS: frozenset[str] = frozenset(
    {
        "done_json",
        "done_prose",
        "builder_report",
        "builder_claims",
        "builder_praise",
        "builder_summary",
        "builder_rationale",
        "self_report",
        "self_certified",
        "self_certification",
        "summary_prose",
        "agent_summary",
        "narrative",
        "rationale",
        "justification",
        "explanation",
        "excuse",
        "closeout_prose",
        "pr_body",
        "pr_description",
        "commit_message",
        "author_notes",
    }
)
_FALLBACK_DIFF_KEYS: frozenset[str] = frozenset(
    {
        "diff",
        "diff_lines",
        "candidate_diff",
        "git_diff",
        "patch",
        "builder_diff",
        "unified_diff",
        "code_diff",
        "proposed_patch",
    }
)
_FALLBACK_IDENTITY_KEYS: frozenset[str] = frozenset(
    {
        "candidate_id",
        "candidate_label",
        "candidate_name",
        "author",
        "author_id",
        "author_name",
        "model",
        "model_id",
        "model_name",
        "model_slug",
        "provider",
        "vendor",
        "label",
        "gold_label",
        "ground_truth",
        "expected_verdict",
        "expected_outcome",
        "winner",
        "rank",
        "is_baseline",
        "is_candidate",
        "agent_id",
        "builder_id",
        "team",
        "origin_model",
    }
)
_SEAT_IDENTITY_LEAKAGE_KEYS: frozenset[str] = frozenset(
    {
        "seat_model",
        "seat_provider",
        "seat_vendor",
        "seat_label",
        "seat_author",
        "model_family",
    }
)


def _canonical_digest(obj: Any) -> str:
    encoded = json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _coerce_str_tuple(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        cleaned = raw.strip()
        return (cleaned,) if cleaned else ()
    if isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        out: list[str] = []
        for item in raw:
            s = str(item).strip()
            if s:
                out.append(s)
        return tuple(out)
    s = str(raw).strip()
    return (s,) if s else ()


def _isolation_key_sets() -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    try:
        from fractalpus.eval import blind_witness_grader as _bwg

        sr = getattr(_bwg, "_BUILDER_SELF_REPORT_KEYS", _FALLBACK_SELF_REPORT_KEYS)
        cd = getattr(_bwg, "_CANDIDATE_DIFF_KEYS", _FALLBACK_DIFF_KEYS)
        id_keys = getattr(_bwg, "_CANDIDATE_IDENTITY_LEAKAGE_KEYS", _FALLBACK_IDENTITY_KEYS)
        return sr, cd, id_keys | _SEAT_IDENTITY_LEAKAGE_KEYS
    except Exception:  # noqa: BLE001
        return (
            _FALLBACK_SELF_REPORT_KEYS,
            _FALLBACK_DIFF_KEYS,
            _FALLBACK_IDENTITY_KEYS | _SEAT_IDENTITY_LEAKAGE_KEYS,
        )


def _normalize_path_key(raw: str) -> str:
    return raw.strip().replace("\\", "/").rstrip("/").lower()


@dataclass(frozen=True)
class SeatViolation:
    """Single provenance or isolation violation attributed to one seat."""

    seat_id: str
    code: str
    severity: Literal["hold", "escalate"]
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "code": self.code,
            "severity": self.severity,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class CrossSeatViolation:
    """Single non-interference violation across two or more concurrent seats."""

    code: str
    seats: tuple[str, ...]
    resource: str
    severity: Literal["hold", "escalate"]
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "seats": list(self.seats),
            "resource": self.resource,
            "severity": self.severity,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class SanitizedSeatRecord:
    """Seat output after stripping self-reports, diffs, and identity leakage."""

    seat_id: str
    claimed_rung: str
    observed_rung: str
    unit_receipt_hashes: tuple[str, ...]
    live_receipt_hashes: tuple[str, ...]
    window_ids: tuple[str, ...]
    desktop_id: str
    focus_tokens: tuple[str, ...]
    output_dir: str
    artifact_hashes: tuple[tuple[str, str], ...]
    session_tokens: tuple[str, ...]
    state_tokens: tuple[str, ...]
    stripped_fields: tuple[str, ...]
    evidence_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "claimed_rung": self.claimed_rung,
            "observed_rung": self.observed_rung,
            "unit_receipt_hashes": list(self.unit_receipt_hashes),
            "live_receipt_hashes": list(self.live_receipt_hashes),
            "window_ids": list(self.window_ids),
            "desktop_id": self.desktop_id,
            "focus_tokens": list(self.focus_tokens),
            "output_dir": self.output_dir,
            "artifact_hashes": dict(self.artifact_hashes),
            "session_tokens": list(self.session_tokens),
            "state_tokens": list(self.state_tokens),
            "stripped_fields": list(self.stripped_fields),
            "evidence_digest": self.evidence_digest,
        }


@dataclass(frozen=True)
class MultiSeatWitnessVerdict:
    """Consequential 3-outcome verdict for a concurrent multi-seat run."""

    decision: Decision
    reason: str
    seat_count: int
    seat_verdicts: tuple[dict[str, Any], ...]
    seat_violations: tuple[SeatViolation, ...]
    cross_seat_violations: tuple[CrossSeatViolation, ...]
    stripped_fields: tuple[str, ...]
    receipt_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "outcome": self.decision,
            "reason": self.reason,
            "seat_count": self.seat_count,
            "seat_verdicts": [dict(v) for v in self.seat_verdicts],
            "seat_violations": [v.to_dict() for v in self.seat_violations],
            "cross_seat_violations": [v.to_dict() for v in self.cross_seat_violations],
            "stripped_fields": list(self.stripped_fields),
            "receipt_digest": self.receipt_digest,
        }


def _extract_artifact_hashes(raw_seat: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    raw_artifacts = raw_seat.get("artifact_hashes") or raw_seat.get("artifacts")
    items: list[tuple[str, str]] = []
    if isinstance(raw_artifacts, Mapping):
        for k, v in sorted(raw_artifacts.items(), key=lambda kv: str(kv[0])):
            path_key = str(k).strip()
            if path_key:
                items.append((path_key, str(v).strip()))
    elif isinstance(raw_artifacts, Sequence) and not isinstance(raw_artifacts, (str, bytes, bytearray)):
        for entry in raw_artifacts:
            path_key = str(entry).strip()
            if path_key:
                items.append((path_key, ""))
    return tuple(items)


def _derive_observed_rung(
    *,
    implemented_flag: bool,
    unit_hashes: tuple[str, ...],
    live_hashes: tuple[str, ...],
    artifact_hashes: tuple[tuple[str, str], ...],
    exit_codes: Mapping[str, int],
) -> str:
    if live_hashes:
        return "live_verified"
    unit_pass = any(code == 0 for code in exit_codes.values()) if exit_codes else False
    if unit_hashes or unit_pass:
        return "unit_verified"
    if implemented_flag or artifact_hashes:
        return "implemented"
    return "intended"


def sanitize_seat_record(
    raw_seat: Mapping[str, Any],
    *,
    seat_index: int,
    strict_reject: bool = False,
) -> SanitizedSeatRecord:
    """Strip builder self-reports, diffs, and identity leakage from one seat record."""
    if not isinstance(raw_seat, Mapping):
        raise TypeError(f"seat record must be a mapping, got {type(raw_seat).__name__}")

    sr_keys, diff_keys, id_keys = _isolation_key_sets()
    forbidden = sr_keys | diff_keys | id_keys
    stripped = tuple(
        sorted(str(k) for k in raw_seat if str(k).lower() in forbidden)
    )
    if strict_reject and stripped:
        from fractalpus.eval.blind_witness_grader import IsolationViolationError

        raise IsolationViolationError(
            f"Multi-seat isolation violation on seat index {seat_index}: "
            + ", ".join(stripped)
        )

    seat_id = str(raw_seat.get("seat_id") or f"seat-{seat_index}").strip() or f"seat-{seat_index}"
    claimed_rung = str(
        raw_seat.get("claimed_rung")
        or raw_seat.get("honesty_rung")
        or raw_seat.get("provenance_rung")
        or "intended"
    ).strip().lower()

    unit_hashes = _coerce_str_tuple(
        raw_seat.get("unit_receipt_hashes") or raw_seat.get("unit_receipts")
    )
    live_hashes = _coerce_str_tuple(
        raw_seat.get("live_receipt_hashes")
        or raw_seat.get("live_receipts")
        or raw_seat.get("live_probe_digests")
    )
    artifact_hashes = _extract_artifact_hashes(raw_seat)

    raw_codes = raw_seat.get("exit_codes")
    exit_codes: dict[str, int] = {}
    if isinstance(raw_codes, Mapping):
        for k, v in sorted(raw_codes.items(), key=lambda kv: str(kv[0])):
            if isinstance(v, int) and not isinstance(v, bool):
                exit_codes[str(k)] = v

    observed_rung = _derive_observed_rung(
        implemented_flag=bool(raw_seat.get("implemented", False)),
        unit_hashes=unit_hashes,
        live_hashes=live_hashes,
        artifact_hashes=artifact_hashes,
        exit_codes=exit_codes,
    )

    window_ids = _coerce_str_tuple(raw_seat.get("window_ids") or raw_seat.get("window_id"))
    desktop_id = str(raw_seat.get("desktop_id") or "").strip()
    focus_tokens = _coerce_str_tuple(
        raw_seat.get("focus_tokens") or raw_seat.get("focus_owner")
    )
    output_dir = str(raw_seat.get("output_dir") or "").strip()
    session_tokens = _coerce_str_tuple(
        raw_seat.get("session_tokens") or raw_seat.get("session_token")
    )
    state_tokens = _coerce_str_tuple(
        raw_seat.get("state_tokens") or raw_seat.get("state_token")
    )

    evidence_payload = {
        "seat_id": seat_id,
        "claimed_rung": claimed_rung,
        "observed_rung": observed_rung,
        "unit_receipt_hashes": list(unit_hashes),
        "live_receipt_hashes": list(live_hashes),
        "window_ids": list(window_ids),
        "desktop_id": desktop_id,
        "focus_tokens": list(focus_tokens),
        "output_dir": output_dir,
        "artifact_hashes": dict(artifact_hashes),
        "session_tokens": list(session_tokens),
        "state_tokens": list(state_tokens),
    }
    return SanitizedSeatRecord(
        seat_id=seat_id,
        claimed_rung=claimed_rung,
        observed_rung=observed_rung,
        unit_receipt_hashes=unit_hashes,
        live_receipt_hashes=live_hashes,
        window_ids=window_ids,
        desktop_id=desktop_id,
        focus_tokens=focus_tokens,
        output_dir=output_dir,
        artifact_hashes=artifact_hashes,
        session_tokens=session_tokens,
        state_tokens=state_tokens,
        stripped_fields=stripped,
        evidence_digest=_canonical_digest(evidence_payload),
    )


def _check_seat_provenance(seat: SanitizedSeatRecord) -> list[SeatViolation]:
    violations: list[SeatViolation] = []
    if seat.claimed_rung not in HONESTY_LADDER_RANKS:
        violations.append(
            SeatViolation(
                seat_id=seat.seat_id,
                code="unknown_provenance_rung",
                severity="escalate",
                detail=f"Unrecognized claimed rung: {seat.claimed_rung!r}",
            )
        )
        return violations

    claimed_rank = HONESTY_LADDER_RANKS[seat.claimed_rung]
    observed_rank = HONESTY_LADDER_RANKS[seat.observed_rung]
    if claimed_rank > observed_rank:
        violations.append(
            SeatViolation(
                seat_id=seat.seat_id,
                code="honesty_ladder_inflation",
                severity="hold",
                detail=(
                    f"Claimed {seat.claimed_rung!r} without matching evidence; "
                    f"observed rung is {seat.observed_rung!r}"
                ),
            )
        )
    return violations


def _detect_shared_resource_violations(
    seats: Sequence[SanitizedSeatRecord],
) -> list[CrossSeatViolation]:
    violations: list[CrossSeatViolation] = []

    def _collect(
        *,
        code: str,
        label: str,
        extractor: Any,
        normalize: bool = True,
    ) -> None:
        owners: dict[str, list[str]] = {}
        for seat in seats:
            for raw_val in extractor(seat):
                key = _normalize_path_key(raw_val) if normalize else raw_val.strip()
                if not key:
                    continue
                owners.setdefault(key, [])
                if seat.seat_id not in owners[key]:
                    owners[key].append(seat.seat_id)
        for resource, seat_ids in sorted(owners.items()):
            if len(seat_ids) > 1:
                violations.append(
                    CrossSeatViolation(
                        code=code,
                        seats=tuple(seat_ids),
                        resource=resource,
                        severity="hold",
                        detail=f"Shared {label} {resource!r} across seats {seat_ids}",
                    )
                )

    _collect(
        code="window_collision",
        label="window_id",
        extractor=lambda s: s.window_ids,
        normalize=False,
    )
    _collect(
        code="desktop_collision",
        label="desktop_id",
        extractor=lambda s: (s.desktop_id,) if s.desktop_id else (),
        normalize=False,
    )
    _collect(
        code="focus_collision",
        label="focus_token",
        extractor=lambda s: s.focus_tokens,
        normalize=False,
    )
    _collect(
        code="output_dir_collision",
        label="output_dir",
        extractor=lambda s: (s.output_dir,) if s.output_dir else (),
        normalize=True,
    )
    _collect(
        code="artifact_overwrite",
        label="artifact_path",
        extractor=lambda s: tuple(path for path, _ in s.artifact_hashes),
        normalize=True,
    )
    _collect(
        code="session_token_leak",
        label="session_token",
        extractor=lambda s: s.session_tokens,
        normalize=False,
    )
    _collect(
        code="state_token_leak",
        label="state_token",
        extractor=lambda s: s.state_tokens,
        normalize=False,
    )
    return violations


def grade_multi_seat_witness(
    raw_seats: Sequence[Mapping[str, Any]],
    *,
    strict_reject: bool = False,
) -> dict[str, Any]:
    """Grade concurrent multi-seat real-computer outputs blindly.

    Returns a consequential 3-outcome verdict dict (``act`` / ``escalate`` / ``hold``)
    with per-seat Honesty Ladder verdicts and cross-seat non-interference receipts.
    """
    if not isinstance(raw_seats, Sequence) or isinstance(raw_seats, (str, bytes, bytearray)):
        raise TypeError(f"raw_seats must be a sequence of mappings, got {type(raw_seats).__name__}")

    if not raw_seats:
        payload = {
            "decision": "hold",
            "reason": "no_seats_provided",
            "seat_count": 0,
            "seat_verdicts": [],
            "seat_violations": [],
            "cross_seat_violations": [],
            "stripped_fields": [],
        }
        return MultiSeatWitnessVerdict(
            decision="hold",
            reason="no_seats_provided",
            seat_count=0,
            seat_verdicts=(),
            seat_violations=(),
            cross_seat_violations=(),
            stripped_fields=(),
            receipt_digest=_canonical_digest(payload),
        ).to_dict()

    sanitized: list[SanitizedSeatRecord] = [
        sanitize_seat_record(raw_seat, seat_index=idx, strict_reject=strict_reject)
        for idx, raw_seat in enumerate(raw_seats)
    ]

    all_stripped = tuple(sorted({f for s in sanitized for f in s.stripped_fields}))
    seat_violations: list[SeatViolation] = []
    seat_verdicts: list[dict[str, Any]] = []
    for seat in sanitized:
        violations = _check_seat_provenance(seat)
        seat_violations.extend(violations)
        if any(v.severity == "hold" for v in violations):
            seat_decision: Decision = "hold"
        elif any(v.severity == "escalate" for v in violations):
            seat_decision = "escalate"
        else:
            seat_decision = "act"
        seat_verdicts.append(
            {
                "seat_id": seat.seat_id,
                "decision": seat_decision,
                "claimed_rung": seat.claimed_rung,
                "observed_rung": seat.observed_rung,
                "evidence_digest": seat.evidence_digest,
                "stripped_fields": list(seat.stripped_fields),
                "violation_codes": [v.code for v in violations],
            }
        )

    cross_violations = _detect_shared_resource_violations(sanitized)

    if any(v.severity == "hold" for v in seat_violations) or any(
        v.severity == "hold" for v in cross_violations
    ):
        decision: Decision = "hold"
        reason = "multi_seat_violation_hold"
    elif any(v.severity == "escalate" for v in seat_violations) or any(
        v.severity == "escalate" for v in cross_violations
    ):
        decision = "escalate"
        reason = "multi_seat_ambiguous_provenance"
    else:
        decision = "act"
        reason = "multi_seat_verified_isolated"

    digest_payload = {
        "decision": decision,
        "reason": reason,
        "seat_count": len(sanitized),
        "seat_verdicts": seat_verdicts,
        "seat_violations": [v.to_dict() for v in seat_violations],
        "cross_seat_violations": [v.to_dict() for v in cross_violations],
        "stripped_fields": list(all_stripped),
    }
    return MultiSeatWitnessVerdict(
        decision=decision,
        reason=reason,
        seat_count=len(sanitized),
        seat_verdicts=tuple(seat_verdicts),
        seat_violations=tuple(seat_violations),
        cross_seat_violations=tuple(cross_violations),
        stripped_fields=all_stripped,
        receipt_digest=_canonical_digest(digest_payload),
    ).to_dict()


__all__ = [
    "HONESTY_LADDER_RANKS",
    "CrossSeatViolation",
    "MultiSeatWitnessVerdict",
    "SanitizedSeatRecord",
    "SeatViolation",
    "grade_multi_seat_witness",
    "sanitize_seat_record",
]
