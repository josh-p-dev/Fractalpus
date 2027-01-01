"""Read-only bounty feed parser, scorer, and ranker for the metabolic ledger."""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

CENT = Decimal("0.01")
ROI_QUANT = Decimal("0.0001")
SCORE_QUANT = Decimal("0.01")
PERMISSIVE_LICENSES: frozenset[str] = frozenset(
    {
        "MIT",
        "Apache-2.0",
        "BSD-2-Clause",
        "BSD-3-Clause",
        "ISC",
        "MPL-2.0",
        "Unlicense",
        "CC0-1.0",
    }
)
_PERMISSIVE_LICENSES_LOWER: frozenset[str] = frozenset(
    license_id.lower() for license_id in PERMISSIVE_LICENSES
)

_AUTOMATED_TESTS_BONUS = Decimal("10.00")
_COVERAGE_MULTIPLIER = Decimal("10.00")
_ZERO = Decimal(0)
_ZERO_SCORE = Decimal("0.00")


def _validate_non_negative_decimal(
    value: object,
    field_name: str,
    *,
    quantize_to: Decimal | None = CENT,
) -> Decimal:
    """Validate and convert *value* to a finite, non-negative ``Decimal``."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field_name} must be a non-negative finite number, got {value!r}")

    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{field_name} must be finite, got {value!r}")
        dec = Decimal(str(value))
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError(f"{field_name} must not be empty")
        try:
            dec = Decimal(stripped)
        except InvalidOperation as exc:
            raise ValueError(f"{field_name} is not a valid decimal: {value!r}") from exc
    else:
        raise ValueError(f"{field_name} must be a non-negative finite number, got {type(value).__name__}")  # noqa: TRY004

    if dec.is_snan() or not dec.is_finite():
        raise ValueError(f"{field_name} must be finite, got {value!r}")
    if dec < _ZERO:
        raise ValueError(f"{field_name} must be non-negative, got {value!r}")

    if quantize_to is not None:
        return dec.quantize(quantize_to, rounding=ROUND_HALF_UP)
    return dec


def _validate_str(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string, got {value!r}")
    return value.strip()


def is_license_compatible(license_spdx: str) -> bool:
    """Return ``True`` if *license_spdx* is an exact case-insensitive permissive match."""
    if not isinstance(license_spdx, str):
        return False
    return license_spdx.strip().lower() in _PERMISSIVE_LICENSES_LOWER


@dataclass(frozen=True)
class BountyCandidate:
    """Normalized bounty opportunity parsed from a read-only feed."""

    bounty_id: str
    title: str
    repo: str
    url: str
    reward_usd: Decimal
    license_spdx: str
    has_automated_tests: bool
    test_coverage_score: Decimal
    estimated_token_cost_usd: Decimal
    tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class RankedBounty:
    """Scored and ranked bounty candidate with feasibility metadata."""

    candidate: BountyCandidate
    feasible: bool
    estimated_net_usd: Decimal
    estimated_roi_ratio: Decimal | None
    score: Decimal
    rejection_reasons: tuple[str, ...] = ()


def parse_bounty_feed(
    raw_data: dict[str, Any] | list[dict[str, Any]],
) -> list[BountyCandidate]:
    """Parse a JSON-decoded bounty feed into validated ``BountyCandidate`` records."""
    if isinstance(raw_data, dict):
        items = raw_data.get("bounties", [])
        if not isinstance(items, list):
            raise ValueError("bounties field must be a list")  # noqa: TRY004
    elif isinstance(raw_data, list):
        items = raw_data
    else:
        raise ValueError("bounty feed must be a dict or a list of dicts")  # noqa: TRY004

    candidates: list[BountyCandidate] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"bounties[{index}] must be a dict")  # noqa: TRY004

        has_tests = item.get("has_automated_tests", False)
        if not isinstance(has_tests, bool):
            raise ValueError(f"bounties[{index}].has_automated_tests must be a bool")  # noqa: TRY004

        raw_tags = item.get("tags", ())
        if isinstance(raw_tags, (list, tuple)):
            tags = tuple(str(tag).strip() for tag in raw_tags if str(tag).strip())
        else:
            raise ValueError(f"bounties[{index}].tags must be a list or tuple")  # noqa: TRY004

        license_raw = item.get("license_spdx", "")
        if not isinstance(license_raw, str):
            raise ValueError(f"bounties[{index}].license_spdx must be a string")  # noqa: TRY004

        candidates.append(
            BountyCandidate(
                bounty_id=_validate_str(item.get("bounty_id"), f"bounties[{index}].bounty_id"),
                title=_validate_str(item.get("title"), f"bounties[{index}].title"),
                repo=_validate_str(item.get("repo"), f"bounties[{index}].repo"),
                url=_validate_str(item.get("url"), f"bounties[{index}].url"),
                reward_usd=_validate_non_negative_decimal(
                    item.get("reward_usd"), f"bounties[{index}].reward_usd", quantize_to=CENT
                ),
                license_spdx=license_raw.strip(),
                has_automated_tests=has_tests,
                test_coverage_score=_validate_non_negative_decimal(
                    item.get("test_coverage_score", _ZERO),
                    f"bounties[{index}].test_coverage_score",
                    quantize_to=None,
                ),
                estimated_token_cost_usd=_validate_non_negative_decimal(
                    item.get("estimated_token_cost_usd", _ZERO),
                    f"bounties[{index}].estimated_token_cost_usd",
                    quantize_to=CENT,
                ),
                tags=tags,
            )
        )

    return candidates


def load_bounty_fixture(path: Path) -> list[BountyCandidate]:
    """Read a UTF-8 JSON fixture from disk and parse it with ``parse_bounty_feed``."""
    raw_text = path.read_text(encoding="utf-8")
    data = json.loads(raw_text)
    return parse_bounty_feed(data)


def score_bounty(candidate: BountyCandidate) -> RankedBounty:
    """Compute feasibility, economics, and deterministic ranking score for *candidate*."""
    reward_usd = _validate_non_negative_decimal(candidate.reward_usd, "reward_usd", quantize_to=CENT)
    cost_usd = _validate_non_negative_decimal(
        candidate.estimated_token_cost_usd, "estimated_token_cost_usd", quantize_to=CENT
    )
    coverage = _validate_non_negative_decimal(
        candidate.test_coverage_score, "test_coverage_score", quantize_to=None
    )

    estimated_net_usd = (reward_usd - cost_usd).quantize(CENT, rounding=ROUND_HALF_UP)
    estimated_roi_ratio: Decimal | None = (
        (reward_usd / cost_usd).quantize(ROI_QUANT, rounding=ROUND_HALF_UP)
        if cost_usd > _ZERO
        else None
    )

    reasons: list[str] = []
    if not is_license_compatible(candidate.license_spdx):
        reasons.append(f"incompatible_license:{candidate.license_spdx or 'UNKNOWN'}")
    if estimated_net_usd <= _ZERO:
        reasons.append("non_positive_net_usd")

    feasible = len(reasons) == 0
    if feasible:
        testability_bonus = (
            (_AUTOMATED_TESTS_BONUS if candidate.has_automated_tests else _ZERO_SCORE)
            + (coverage * _COVERAGE_MULTIPLIER)
        )
        roi_bonus = estimated_roi_ratio if estimated_roi_ratio is not None else _ZERO_SCORE
        score = (estimated_net_usd + testability_bonus + roi_bonus).quantize(
            SCORE_QUANT, rounding=ROUND_HALF_UP
        )
    else:
        score = _ZERO_SCORE

    return RankedBounty(
        candidate=candidate,
        feasible=feasible,
        estimated_net_usd=estimated_net_usd,
        estimated_roi_ratio=estimated_roi_ratio,
        score=score,
        rejection_reasons=tuple(reasons),
    )


def rank_bounties(candidates: Sequence[BountyCandidate]) -> list[RankedBounty]:
    """Score and deterministically rank *candidates*."""
    scored = [score_bounty(candidate) for candidate in candidates]
    return sorted(
        scored,
        key=lambda item: (
            0 if item.feasible else 1,
            -item.score,
            0 if item.estimated_roi_ratio is not None else 1,
            -(item.estimated_roi_ratio if item.estimated_roi_ratio is not None else _ZERO),
            -item.estimated_net_usd,
            item.candidate.bounty_id,
        ),
    )
