"""Canonical Honesty Ladder verification tiers and receipt classification helpers.

Cures Discussion #9117 ``ImportError: cannot locate honesty_ladder`` by providing a
zero-circular-import, pure Python 3.10+ stdlib module defining the canonical
Honesty Ladder tiers (``unit_verified``, ``live_verified``, ``hypothesis``,
``deduction``) and deterministic receipt classification helpers.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

__all__ = [
    "CANONICAL_VERIFICATION_TIERS",
    "HONESTY_TIER_DEDUCTION",
    "HONESTY_TIER_HYPOTHESIS",
    "HONESTY_TIER_LIVE_VERIFIED",
    "HONESTY_TIER_UNIT_VERIFIED",
    "TIER_RANK",
    "HonestyClassification",
    "classify_receipt",
    "classify_verification_claim",
    "is_valid_verification_tier",
    "normalize_verification_tier",
    "tier_meets_minimum",
]

HONESTY_TIER_LIVE_VERIFIED = "live_verified"
HONESTY_TIER_UNIT_VERIFIED = "unit_verified"
HONESTY_TIER_DEDUCTION = "deduction"
HONESTY_TIER_HYPOTHESIS = "hypothesis"

CANONICAL_VERIFICATION_TIERS: frozenset[str] = frozenset(
    {
        HONESTY_TIER_LIVE_VERIFIED,
        HONESTY_TIER_UNIT_VERIFIED,
        HONESTY_TIER_DEDUCTION,
        HONESTY_TIER_HYPOTHESIS,
    }
)

TIER_RANK: dict[str, int] = {
    HONESTY_TIER_HYPOTHESIS: 0,
    HONESTY_TIER_DEDUCTION: 1,
    HONESTY_TIER_UNIT_VERIFIED: 2,
    HONESTY_TIER_LIVE_VERIFIED: 3,
}

_UNIT_PROVENANCES: frozenset[str] = frozenset(
    {"unit_test", "pytest", "static_check", "lint", "unit_verified"}
)
_LIVE_PROVENANCES: frozenset[str] = frozenset(
    {"live_execution", "live_verified", "e2e_live", "production_receipt"}
)


@dataclass(frozen=True)
class HonestyClassification:
    """Structured classification of a verification claim or execution receipt."""

    tier: str
    rank: int
    is_verified: bool
    is_live: bool
    reasons: tuple[str, ...]
    classified_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "rank": self.rank,
            "is_verified": self.is_verified,
            "is_live": self.is_live,
            "reasons": list(self.reasons),
            "classified_at_utc": self.classified_at_utc,
        }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def normalize_verification_tier(raw: Any) -> str | None:
    """Return the canonical lowercase tier name, or ``None`` if unrecognized."""
    if not isinstance(raw, str):
        return None
    norm = raw.strip().lower()
    if norm in CANONICAL_VERIFICATION_TIERS:
        return norm
    return None


def is_valid_verification_tier(raw: Any) -> bool:
    """Return True iff ``raw`` is a canonical Honesty Ladder tier."""
    return normalize_verification_tier(raw) is not None


def tier_meets_minimum(tier: str, minimum: str) -> bool:
    """Return True iff ``tier`` is at least as strong as ``minimum`` on the ladder."""
    norm_tier = normalize_verification_tier(tier)
    norm_min = normalize_verification_tier(minimum)
    if norm_tier is None or norm_min is None:
        return False
    return TIER_RANK[norm_tier] >= TIER_RANK[norm_min]


def classify_verification_claim(
    claimed_tier: Any,
    *,
    activated_live: bool | None = None,
    has_live_receipt: bool = False,
    has_unit_receipt: bool = False,
) -> HonestyClassification:
    """Classify a verification claim while enforcing ``unit_verified != live_verified``."""
    reasons: list[str] = []
    norm = normalize_verification_tier(claimed_tier)

    if norm == HONESTY_TIER_LIVE_VERIFIED:
        if activated_live is False:
            norm = HONESTY_TIER_UNIT_VERIFIED if has_unit_receipt else HONESTY_TIER_DEDUCTION
            reasons.append("activated_live_false_downgraded_from_live_verified")
        else:
            reasons.append("explicit_live_verified")
    elif norm == HONESTY_TIER_UNIT_VERIFIED:
        reasons.append("explicit_unit_verified")
    elif norm == HONESTY_TIER_DEDUCTION:
        reasons.append("explicit_deduction")
    elif norm == HONESTY_TIER_HYPOTHESIS:
        reasons.append("explicit_hypothesis")
    else:
        if activated_live is True or has_live_receipt:
            norm = HONESTY_TIER_LIVE_VERIFIED
            reasons.append("inferred_live_verified")
        elif has_unit_receipt:
            norm = HONESTY_TIER_UNIT_VERIFIED
            reasons.append("inferred_unit_verified")
        else:
            norm = HONESTY_TIER_HYPOTHESIS
            reasons.append("default_hypothesis")

    return HonestyClassification(
        tier=norm,
        rank=TIER_RANK[norm],
        is_verified=norm in {HONESTY_TIER_UNIT_VERIFIED, HONESTY_TIER_LIVE_VERIFIED},
        is_live=norm == HONESTY_TIER_LIVE_VERIFIED,
        reasons=tuple(reasons),
        classified_at_utc=_utc_now_iso(),
    )


def classify_receipt(receipt: Mapping[str, Any] | None) -> HonestyClassification:
    """Classify a DONE.json or execution receipt dict onto the Honesty Ladder."""
    if not isinstance(receipt, Mapping):
        return classify_verification_claim(None)

    claimed = receipt.get("verification_tier")
    activated_live_raw = receipt.get("activated_live")
    activated_live = activated_live_raw if isinstance(activated_live_raw, bool) else None

    provenance = str(receipt.get("provenance") or "").strip().lower()
    has_live_receipt = (
        receipt.get("live_verified") is True
        or provenance in _LIVE_PROVENANCES
    )
    has_unit_receipt = (
        receipt.get("unit_verified") is True
        or provenance in _UNIT_PROVENANCES
        or (
            not isinstance(receipt.get("exit_code"), bool)
            and receipt.get("exit_code") == 0
        )
    )

    if claimed is None and not has_live_receipt and not has_unit_receipt:
        has_evidence = bool(receipt.get("evidence") or receipt.get("receipts"))
        if has_evidence:
            return HonestyClassification(
                tier=HONESTY_TIER_DEDUCTION,
                rank=TIER_RANK[HONESTY_TIER_DEDUCTION],
                is_verified=False,
                is_live=False,
                reasons=("inferred_deduction_from_evidence",),
                classified_at_utc=_utc_now_iso(),
            )

    return classify_verification_claim(
        claimed,
        activated_live=activated_live,
        has_live_receipt=has_live_receipt,
        has_unit_receipt=has_unit_receipt,
    )
