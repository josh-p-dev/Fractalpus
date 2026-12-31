"""Pure-Python settlement rollup Strangler-Fig cell for budget ledgers.

Aggregates per-epic, per-shift, and cost-per-merged-PR settlement metrics from
event mappings or read-only SQLite ledger databases without subprocesses or
hardcoded model/URL literals.
"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import quote

_ZERO = Decimal(0)
_USD_QUANTUM = Decimal("0.000001")
_UNASSIGNED = "unassigned"
_ALLOWED_TABLES = frozenset({"reservations", "settlements", "window_spend"})
_SUBSCRIPTION_MODES = frozenset({
    "subscription",
    "sub",
    "included",
    "plan",
    "quota",
    "flat_rate",
    "flat-rate",
})
_API_MODES = frozenset({
    "api",
    "hosted_api",
    "hosted-api",
    "payg",
    "pay_as_you_go",
    "marginal",
    "metered",
    "openrouter",
    "typesafe",
})


def _round_usd(value: Decimal) -> float:
    return float(value.quantize(_USD_QUANTUM, rounding=ROUND_HALF_UP))


def _extract_billing_mode(record: Mapping[str, Any]) -> str:
    """Classify a settlement record as ``subscription``, ``api``, or ``unknown``."""
    sub_flag = record.get("subscription_covered")
    if isinstance(sub_flag, bool):
        return "subscription" if sub_flag else "api"
    for key in ("billing_mode", "billing_type", "payment_mode", "cost_basis", "pricing_mode"):
        raw = record.get(key)
        if raw is None or isinstance(raw, bool):
            continue
        cleaned = str(raw).strip().lower()
        if not cleaned:
            continue
        if cleaned in _SUBSCRIPTION_MODES:
            return "subscription"
        if cleaned in _API_MODES:
            return "api"
    return "unknown"


def _safe_label(value: Any, *, default: str = _UNASSIGNED) -> str:
    if value is None or isinstance(value, bool):
        return default
    text = str(value).strip()
    return text if text else default


def _parse_decimal_opt(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() and value >= _ZERO else None
    if isinstance(value, (int, float)):
        num = float(value)
        if not math.isfinite(num) or num < 0.0:
            return None
        return Decimal(str(num))
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            dec = Decimal(cleaned)
        except InvalidOperation:
            return None
        return dec if dec.is_finite() and dec >= _ZERO else None
    return None


def _parse_non_neg_int_opt(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0.0:
            return None
        return int(value)
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            parsed = int(cleaned)
        except ValueError:
            return None
        return parsed if parsed >= 0 else None
    return None


def _extract_cost(record: Mapping[str, Any]) -> Decimal | None:
    for key in ("cost_usd", "actual_usd", "realized_spend_usd", "spent_usd"):
        if key in record and record[key] is not None:
            return _parse_decimal_opt(record[key])
    return None


def _extract_epic(record: Mapping[str, Any]) -> str:
    for key in ("epic", "epic_id", "scope_key"):
        val = record.get(key)
        if val is not None and str(val).strip():
            return _safe_label(val)
    return _UNASSIGNED


def _extract_shift(record: Mapping[str, Any]) -> str:
    for key in ("shift", "shift_id", "window_id"):
        val = record.get(key)
        if val is not None and str(val).strip():
            return _safe_label(val)
    return _UNASSIGNED


def _extract_merged_pr_count(record: Mapping[str, Any]) -> int:
    if "merged_pr_count" in record:
        count = _parse_non_neg_int_opt(record.get("merged_pr_count"))
        return 0 if count is None else count
    if "merged_prs" in record:
        raw = record.get("merged_prs")
        if isinstance(raw, (list, tuple, set, frozenset)):
            return len(raw)
        count = _parse_non_neg_int_opt(raw)
        return 0 if count is None else count
    if record.get("pr_merged") is True:
        return 1
    return 0


def _cost_per_pr(total_cost: Decimal, merged_pr_count: int) -> float | None:
    if merged_pr_count <= 0:
        return None
    return _round_usd(total_cost / Decimal(merged_pr_count))


@dataclass(frozen=True, slots=True)
class SettlementBucketRollup:
    """Deterministic settlement rollup for a single epic or shift bucket."""

    key: str
    event_count: int
    merged_pr_count: int
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    total_cost_usd: float
    cost_per_merged_pr_usd: float | None
    missing_cost_count: int
    missing_token_count: int
    subscription_events: int = 0
    api_events: int = 0
    unknown_billing_events: int = 0
    subscription_cost_usd: float = 0.0
    api_cost_usd: float = 0.0
    unknown_billing_cost_usd: float = 0.0
    unpriced_events: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "event_count": self.event_count,
            "merged_pr_count": self.merged_pr_count,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_tokens": self.cached_tokens,
            "total_cost_usd": self.total_cost_usd,
            "cost_per_merged_pr_usd": self.cost_per_merged_pr_usd,
            "missing_cost_count": self.missing_cost_count,
            "missing_token_count": self.missing_token_count,
            "subscription_events": self.subscription_events,
            "api_events": self.api_events,
            "unknown_billing_events": self.unknown_billing_events,
            "subscription_cost_usd": self.subscription_cost_usd,
            "api_cost_usd": self.api_cost_usd,
            "unknown_billing_cost_usd": self.unknown_billing_cost_usd,
            "unpriced_events": self.unpriced_events,
        }


@dataclass(frozen=True, slots=True)
class SettlementRollupReport:
    """Full settlement rollup across epics, shifts, and merged PRs."""

    total_events: int
    total_merged_prs: int
    total_cost_usd: float
    cost_per_merged_pr_usd: float | None
    missing_cost_count: int
    missing_token_count: int
    by_epic: dict[str, SettlementBucketRollup]
    by_shift: dict[str, SettlementBucketRollup]
    source: str = "events"
    subscription_events: int = 0
    api_events: int = 0
    unknown_billing_events: int = 0
    subscription_cost_usd: float = 0.0
    api_cost_usd: float = 0.0
    unknown_billing_cost_usd: float = 0.0
    unpriced_events: int = 0
    pricing_complete: bool = True

    def to_dict(self) -> dict[str, Any]:
        return settlement_rollup_to_dict(self)

    def to_markdown(self) -> str:
        return format_settlement_rollup_markdown(self)


class _MutableBucket:
    __slots__ = (
        "api_cost",
        "api_events",
        "cached_tokens",
        "event_count",
        "input_tokens",
        "merged_pr_count",
        "missing_cost_count",
        "missing_token_count",
        "output_tokens",
        "subscription_cost",
        "subscription_events",
        "total_cost",
        "unknown_billing_cost",
        "unknown_billing_events",
        "unpriced_events",
    )

    def __init__(self) -> None:
        self.event_count = 0
        self.merged_pr_count = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.cached_tokens = 0
        self.total_cost = _ZERO
        self.missing_cost_count = 0
        self.missing_token_count = 0
        self.subscription_events = 0
        self.api_events = 0
        self.unknown_billing_events = 0
        self.subscription_cost = _ZERO
        self.api_cost = _ZERO
        self.unknown_billing_cost = _ZERO
        self.unpriced_events = 0

    def add(
        self,
        *,
        cost: Decimal | None,
        billing_mode: str,
        in_tok: int | None,
        out_tok: int | None,
        cached_tok: int | None,
        merged_prs: int,
    ) -> None:
        self.event_count += 1
        self.merged_pr_count += merged_prs
        if billing_mode == "subscription":
            self.subscription_events += 1
        elif billing_mode == "api":
            self.api_events += 1
        else:
            self.unknown_billing_events += 1

        if cost is None:
            self.missing_cost_count += 1
            if billing_mode != "subscription":
                self.unpriced_events += 1
        else:
            self.total_cost += cost
            if billing_mode == "subscription":
                self.subscription_cost += cost
            elif billing_mode == "api":
                self.api_cost += cost
            else:
                self.unknown_billing_cost += cost

        if in_tok is None and out_tok is None:
            self.missing_token_count += 1
        else:
            self.input_tokens += 0 if in_tok is None else in_tok
            self.output_tokens += 0 if out_tok is None else out_tok
            self.cached_tokens += 0 if cached_tok is None else cached_tok

    def freeze(self, key: str) -> SettlementBucketRollup:
        return SettlementBucketRollup(
            key=key,
            event_count=self.event_count,
            merged_pr_count=self.merged_pr_count,
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            cached_tokens=self.cached_tokens,
            total_cost_usd=_round_usd(self.total_cost),
            cost_per_merged_pr_usd=_cost_per_pr(self.total_cost, self.merged_pr_count),
            missing_cost_count=self.missing_cost_count,
            missing_token_count=self.missing_token_count,
            subscription_events=self.subscription_events,
            api_events=self.api_events,
            unknown_billing_events=self.unknown_billing_events,
            subscription_cost_usd=_round_usd(self.subscription_cost),
            api_cost_usd=_round_usd(self.api_cost),
            unknown_billing_cost_usd=_round_usd(self.unknown_billing_cost),
            unpriced_events=self.unpriced_events,
        )


def rollup_settlement_events(
    events: Sequence[Mapping[str, Any]],
    *,
    source: str = "events",
    fail_closed: bool = False,
) -> SettlementRollupReport:
    """Aggregate settlement records into deterministic per-epic and per-shift rollups."""
    epic_buckets: dict[str, _MutableBucket] = {}
    shift_buckets: dict[str, _MutableBucket] = {}
    total_events = 0
    total_merged_prs = 0
    total_cost = _ZERO
    missing_cost_count = 0
    missing_token_count = 0
    subscription_events = 0
    api_events = 0
    unknown_billing_events = 0
    subscription_cost = _ZERO
    api_cost = _ZERO
    unknown_billing_cost = _ZERO
    unpriced_events = 0

    for record in events:
        if not isinstance(record, Mapping):
            continue
        epic_key = _extract_epic(record)
        shift_key = _extract_shift(record)
        billing_mode = _extract_billing_mode(record)
        cost = _extract_cost(record)
        in_tok = _parse_non_neg_int_opt(record.get("input_tokens"))
        out_tok = _parse_non_neg_int_opt(record.get("output_tokens"))
        cached_tok = _parse_non_neg_int_opt(record.get("cached_tokens"))
        merged_prs = _extract_merged_pr_count(record)

        total_events += 1
        total_merged_prs += merged_prs
        if billing_mode == "subscription":
            subscription_events += 1
        elif billing_mode == "api":
            api_events += 1
        else:
            unknown_billing_events += 1

        if cost is None:
            missing_cost_count += 1
            if billing_mode != "subscription":
                unpriced_events += 1
        else:
            total_cost += cost
            if billing_mode == "subscription":
                subscription_cost += cost
            elif billing_mode == "api":
                api_cost += cost
            else:
                unknown_billing_cost += cost

        if in_tok is None and out_tok is None:
            missing_token_count += 1

        epic_buckets.setdefault(epic_key, _MutableBucket()).add(
            cost=cost,
            billing_mode=billing_mode,
            in_tok=in_tok,
            out_tok=out_tok,
            cached_tok=cached_tok,
            merged_prs=merged_prs,
        )
        shift_buckets.setdefault(shift_key, _MutableBucket()).add(
            cost=cost,
            billing_mode=billing_mode,
            in_tok=in_tok,
            out_tok=out_tok,
            cached_tok=cached_tok,
            merged_prs=merged_prs,
        )

    if fail_closed and unpriced_events > 0:
        raise ValueError(
            f"Unpriced settlement event(s) detected: {unpriced_events} event(s) missing valid cost"
        )

    by_epic = {k: epic_buckets[k].freeze(k) for k in sorted(epic_buckets)}
    by_shift = {k: shift_buckets[k].freeze(k) for k in sorted(shift_buckets)}

    return SettlementRollupReport(
        total_events=total_events,
        total_merged_prs=total_merged_prs,
        total_cost_usd=_round_usd(total_cost),
        cost_per_merged_pr_usd=_cost_per_pr(total_cost, total_merged_prs),
        missing_cost_count=missing_cost_count,
        missing_token_count=missing_token_count,
        by_epic=by_epic,
        by_shift=by_shift,
        source=source,
        subscription_events=subscription_events,
        api_events=api_events,
        unknown_billing_events=unknown_billing_events,
        subscription_cost_usd=_round_usd(subscription_cost),
        api_cost_usd=_round_usd(api_cost),
        unknown_billing_cost_usd=_round_usd(unknown_billing_cost),
        unpriced_events=unpriced_events,
        pricing_complete=unpriced_events == 0,
    )


def rollup_settlement_sqlite(
    db_path: str | Path,
    *,
    table: str = "reservations",
    fail_closed: bool = False,
) -> SettlementRollupReport:
    """Read a SQLite budget ledger database in strict read-only mode and roll it up."""
    if table not in _ALLOWED_TABLES:
        raise ValueError(f"Unsupported settlement table: {table!r}")
    resolved = Path(db_path).expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Ledger SQLite database not found: {resolved}")
    uri = f"file:{quote(str(resolved))}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.execute(f"SELECT * FROM {table}")
        rows = [dict(row) for row in cur.fetchall()]
    return rollup_settlement_events(rows, source=f"sqlite:{table}", fail_closed=fail_closed)


def settlement_rollup_to_dict(report: SettlementRollupReport) -> dict[str, Any]:
    """Serialize a ``SettlementRollupReport`` into a deterministic JSON-ready dict."""
    return {
        "source": report.source,
        "total_events": report.total_events,
        "total_merged_prs": report.total_merged_prs,
        "total_cost_usd": report.total_cost_usd,
        "cost_per_merged_pr_usd": report.cost_per_merged_pr_usd,
        "missing_cost_count": report.missing_cost_count,
        "missing_token_count": report.missing_token_count,
        "subscription_events": report.subscription_events,
        "api_events": report.api_events,
        "unknown_billing_events": report.unknown_billing_events,
        "subscription_cost_usd": report.subscription_cost_usd,
        "api_cost_usd": report.api_cost_usd,
        "unknown_billing_cost_usd": report.unknown_billing_cost_usd,
        "unpriced_events": report.unpriced_events,
        "pricing_complete": report.pricing_complete,
        "by_epic": {k: report.by_epic[k].to_dict() for k in sorted(report.by_epic)},
        "by_shift": {k: report.by_shift[k].to_dict() for k in sorted(report.by_shift)},
    }


def format_settlement_rollup_markdown(report: SettlementRollupReport) -> str:
    """Render a concise Markdown summary table for a ``SettlementRollupReport``."""
    cost_per_pr_str = (
        "n/a"
        if report.cost_per_merged_pr_usd is None
        else f"${report.cost_per_merged_pr_usd:.6f}"
    )
    lines = [
        "### Settlement Rollup",
        f"- **Source:** `{report.source}`",
        f"- **Events:** {report.total_events} | **Merged PRs:** {report.total_merged_prs}",
        f"- **Total Cost:** ${report.total_cost_usd:.6f} | **Cost/Merged PR:** {cost_per_pr_str}",
        (
            f"- **Billing Split:** subscription=${report.subscription_cost_usd:.6f} "
            f"({report.subscription_events}) | api=${report.api_cost_usd:.6f} "
            f"({report.api_events}) | unknown=${report.unknown_billing_cost_usd:.6f} "
            f"({report.unknown_billing_events})"
        ),
        (
            f"- **Missing Fields:** cost={report.missing_cost_count}, "
            f"tokens={report.missing_token_count}, unpriced={report.unpriced_events}, "
            f"pricing_complete={report.pricing_complete}"
        ),
    ]
    if report.by_epic:
        lines.extend(
            [
                "",
                "| Epic | Events | Merged PRs | Total Cost (USD) | Cost/PR (USD) |",
                "| --- | ---: | ---: | ---: | ---: |",
            ]
        )
        for key in sorted(report.by_epic):
            b = report.by_epic[key]
            cpr = "n/a" if b.cost_per_merged_pr_usd is None else f"{b.cost_per_merged_pr_usd:.6f}"
            lines.append(
                f"| {b.key} | {b.event_count} | {b.merged_pr_count} | {b.total_cost_usd:.6f} | {cpr} |"
            )
    if report.by_shift:
        lines.extend(
            [
                "",
                "| Shift | Events | Merged PRs | Total Cost (USD) | Cost/PR (USD) |",
                "| --- | ---: | ---: | ---: | ---: |",
            ]
        )
        for key in sorted(report.by_shift):
            b = report.by_shift[key]
            cpr = "n/a" if b.cost_per_merged_pr_usd is None else f"{b.cost_per_merged_pr_usd:.6f}"
            lines.append(
                f"| {b.key} | {b.event_count} | {b.merged_pr_count} | {b.total_cost_usd:.6f} | {cpr} |"
            )
    return "\n".join(lines)
