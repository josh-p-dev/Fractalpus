"""Append-only metabolic ledger for token spend, verified earned value, and estimated savings."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

CENT = Decimal("0.01")
ROI_QUANT = Decimal("0.0001")
_ZERO = Decimal(0)


def _validate_non_negative_decimal(
    value: object,
    field_name: str,
    *,
    quantize_to: Decimal | None = CENT,
) -> Decimal:
    """Validate and optionally quantize a non-negative finite Decimal."""
    if value is None or isinstance(value, bool):
        raise ValueError(f"{field_name} must be a non-negative finite number, got {value!r}")

    if isinstance(value, Decimal):
        if value.is_snan() or not value.is_finite():
            raise ValueError(f"{field_name} must be finite, got {value!r}")
        d = value
    elif isinstance(value, int):
        d = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{field_name} must be finite, got {value!r}")
        d = Decimal(str(value))
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            raise ValueError(f"{field_name} must not be empty")
        try:
            d = Decimal(s)
        except InvalidOperation as exc:
            raise ValueError(f"{field_name} is not a valid decimal: {value!r}") from exc
        if d.is_snan() or not d.is_finite():
            raise ValueError(f"{field_name} must be finite, got {value!r}")
    else:
        raise ValueError(f"{field_name} must be a non-negative finite number, got {value!r}")  # noqa: TRY004

    if d < _ZERO:
        raise ValueError(f"{field_name} must be non-negative, got {d!r}")

    if quantize_to is not None:
        return d.quantize(quantize_to, rounding=ROUND_HALF_UP)
    return d


def _validate_non_negative_int(value: object, field_name: str) -> int:
    """Validate a non-negative integer (rejecting booleans)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be a non-negative integer, got {value!r}")  # noqa: TRY004
    if value < 0:
        raise ValueError(f"{field_name} must be non-negative, got {value!r}")
    return value


def _require_str(record: dict[str, Any], field_name: str) -> str:
    if field_name not in record:
        raise ValueError(f"missing required field: {field_name}")
    value = record[field_name]
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string, got {value!r}")  # noqa: TRY004
    return value


def _optional_int(record: dict[str, Any], field_name: str) -> int | None:
    value = record.get(field_name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be an integer or null, got {value!r}")  # noqa: TRY004
    return value


def _optional_str(record: dict[str, Any], field_name: str) -> str:
    value = record.get(field_name, "")
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string, got {value!r}")  # noqa: TRY004
    return value


@dataclass(frozen=True)
class TokenSpendEntry:
    entry_id: str
    timestamp_utc: str
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    usd_spent: Decimal
    epic: int | None = None
    issue: int | None = None
    note: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "input_tokens",
            _validate_non_negative_int(self.input_tokens, "input_tokens"),
        )
        object.__setattr__(
            self,
            "output_tokens",
            _validate_non_negative_int(self.output_tokens, "output_tokens"),
        )
        object.__setattr__(
            self,
            "usd_spent",
            _validate_non_negative_decimal(self.usd_spent, "usd_spent"),
        )


@dataclass(frozen=True)
class EarnedValueEntry:
    entry_id: str
    timestamp_utc: str
    source: str
    reference: str
    verified_earned_usd: Decimal
    epic: int | None = None
    issue: int | None = None
    note: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "verified_earned_usd",
            _validate_non_negative_decimal(self.verified_earned_usd, "verified_earned_usd"),
        )


@dataclass(frozen=True)
class EstimatedSavingsEntry:
    entry_id: str
    timestamp_utc: str
    source: str
    estimated_savings_usd: Decimal
    note: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "estimated_savings_usd",
            _validate_non_negative_decimal(self.estimated_savings_usd, "estimated_savings_usd"),
        )


@dataclass(frozen=True)
class MetabolicSummary:
    token_usd_spent: Decimal
    verified_earned_usd: Decimal
    estimated_savings_usd: Decimal
    net_usd: Decimal
    roi_ratio: Decimal | None
    spend_count: int
    earned_count: int
    estimated_savings_count: int


LedgerEntry = TokenSpendEntry | EarnedValueEntry | EstimatedSavingsEntry


class MetabolicLedger:
    """Append-only JSONL ledger tracking metabolic spend, earned value, and estimated savings."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _append_record(self, record: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, separators=(",", ":")) + "\n")

    def append_spend(self, entry: TokenSpendEntry) -> None:
        if not isinstance(entry, TokenSpendEntry):
            raise ValueError(f"expected TokenSpendEntry, got {type(entry).__name__}")  # noqa: TRY004
        self._append_record(
            {
                "entry_type": "spend",
                "entry_id": entry.entry_id,
                "timestamp_utc": entry.timestamp_utc,
                "provider": entry.provider,
                "model": entry.model,
                "input_tokens": entry.input_tokens,
                "output_tokens": entry.output_tokens,
                "usd_spent": str(entry.usd_spent),
                "epic": entry.epic,
                "issue": entry.issue,
                "note": entry.note,
            }
        )

    def append_earned(self, entry: EarnedValueEntry) -> None:
        if not isinstance(entry, EarnedValueEntry):
            raise ValueError(f"expected EarnedValueEntry, got {type(entry).__name__}")  # noqa: TRY004
        self._append_record(
            {
                "entry_type": "earned",
                "entry_id": entry.entry_id,
                "timestamp_utc": entry.timestamp_utc,
                "source": entry.source,
                "reference": entry.reference,
                "verified_earned_usd": str(entry.verified_earned_usd),
                "epic": entry.epic,
                "issue": entry.issue,
                "note": entry.note,
            }
        )

    def append_estimated_savings(self, entry: EstimatedSavingsEntry) -> None:
        if not isinstance(entry, EstimatedSavingsEntry):
            raise ValueError(f"expected EstimatedSavingsEntry, got {type(entry).__name__}")  # noqa: TRY004
        self._append_record(
            {
                "entry_type": "estimated_savings",
                "entry_id": entry.entry_id,
                "timestamp_utc": entry.timestamp_utc,
                "source": entry.source,
                "estimated_savings_usd": str(entry.estimated_savings_usd),
                "note": entry.note,
            }
        )

    def read_entries(self) -> list[LedgerEntry]:
        if not self.path.exists():
            return []

        entries: list[LedgerEntry] = []
        with self.path.open("r", encoding="utf-8") as fh:
            for line_no, raw_line in enumerate(fh, start=1):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"corrupted JSON at line {line_no}: {exc}") from exc

                if not isinstance(record, dict):
                    raise ValueError(f"expected JSON object at line {line_no}")  # noqa: TRY004

                entry_type = record.get("entry_type")
                if entry_type == "spend":
                    if "input_tokens" not in record:
                        raise ValueError("missing required field: input_tokens")
                    if "output_tokens" not in record:
                        raise ValueError("missing required field: output_tokens")
                    if "usd_spent" not in record:
                        raise ValueError("missing required field: usd_spent")
                    entries.append(
                        TokenSpendEntry(
                            entry_id=_require_str(record, "entry_id"),
                            timestamp_utc=_require_str(record, "timestamp_utc"),
                            provider=_require_str(record, "provider"),
                            model=_require_str(record, "model"),
                            input_tokens=record["input_tokens"],
                            output_tokens=record["output_tokens"],
                            usd_spent=record["usd_spent"],
                            epic=_optional_int(record, "epic"),
                            issue=_optional_int(record, "issue"),
                            note=_optional_str(record, "note"),
                        )
                    )
                elif entry_type == "earned":
                    if "verified_earned_usd" not in record:
                        raise ValueError("missing required field: verified_earned_usd")
                    entries.append(
                        EarnedValueEntry(
                            entry_id=_require_str(record, "entry_id"),
                            timestamp_utc=_require_str(record, "timestamp_utc"),
                            source=_require_str(record, "source"),
                            reference=_require_str(record, "reference"),
                            verified_earned_usd=record["verified_earned_usd"],
                            epic=_optional_int(record, "epic"),
                            issue=_optional_int(record, "issue"),
                            note=_optional_str(record, "note"),
                        )
                    )
                elif entry_type == "estimated_savings":
                    if "estimated_savings_usd" not in record:
                        raise ValueError("missing required field: estimated_savings_usd")
                    entries.append(
                        EstimatedSavingsEntry(
                            entry_id=_require_str(record, "entry_id"),
                            timestamp_utc=_require_str(record, "timestamp_utc"),
                            source=_require_str(record, "source"),
                            estimated_savings_usd=record["estimated_savings_usd"],
                            note=_optional_str(record, "note"),
                        )
                    )
                else:
                    raise ValueError(f"unknown entry_type at line {line_no}: {entry_type!r}")

        return entries

    def summarize(self) -> MetabolicSummary:
        token_usd_spent = Decimal("0.00")
        verified_earned_usd = Decimal("0.00")
        estimated_savings_usd = Decimal("0.00")
        spend_count = 0
        earned_count = 0
        estimated_savings_count = 0

        for entry in self.read_entries():
            if isinstance(entry, TokenSpendEntry):
                token_usd_spent += entry.usd_spent
                spend_count += 1
            elif isinstance(entry, EarnedValueEntry):
                verified_earned_usd += entry.verified_earned_usd
                earned_count += 1
            elif isinstance(entry, EstimatedSavingsEntry):
                estimated_savings_usd += entry.estimated_savings_usd
                estimated_savings_count += 1

        token_usd_spent = token_usd_spent.quantize(CENT, rounding=ROUND_HALF_UP)
        verified_earned_usd = verified_earned_usd.quantize(CENT, rounding=ROUND_HALF_UP)
        estimated_savings_usd = estimated_savings_usd.quantize(CENT, rounding=ROUND_HALF_UP)
        net_usd = (verified_earned_usd - token_usd_spent).quantize(CENT, rounding=ROUND_HALF_UP)
        roi_ratio = (
            (verified_earned_usd / token_usd_spent).quantize(ROI_QUANT, rounding=ROUND_HALF_UP)
            if token_usd_spent > _ZERO
            else None
        )

        return MetabolicSummary(
            token_usd_spent=token_usd_spent,
            verified_earned_usd=verified_earned_usd,
            estimated_savings_usd=estimated_savings_usd,
            net_usd=net_usd,
            roi_ratio=roi_ratio,
            spend_count=spend_count,
            earned_count=earned_count,
            estimated_savings_count=estimated_savings_count,
        )
