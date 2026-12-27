"""Evidence shared by the activation gate and the shelfware detector."""

from __future__ import annotations

import math
from typing import Any, Mapping

from .smartscripts.recorder import PROVENANCE_LIVE


def is_live_event(event: Mapping[str, Any]) -> bool:
    """Both ledger writers must explicitly identify live execution."""
    provenance = event.get("provenance")
    source = provenance.get("source") if isinstance(provenance, Mapping) else provenance
    if source != PROVENANCE_LIVE:
        return False
    return not any(
        data.get(flag)
        for data in (event, provenance, event.get("detail"))
        if isinstance(data, Mapping)
        for flag in ("dry_run", "fixture", "synthetic_test")
    )


_SAVINGS = {
    "saved_ms": ("saved_ms", "ms_saved"),
    "tokens_saved": ("tokens_saved", "saved_tokens"),
    "usd_saved": ("usd_saved", "cost_saved_usd", "saved_usd"),
}


def observed_savings(event: Mapping[str, Any]) -> dict[str, float]:
    """Read measured savings, excluding execution costs and estimated benefits.

    Older live ledger writers put measurements directly on detail or provenance.
    Old dogfood rows used those fields for static estimates, so they require
    explicit measurements even when the enclosing event says live_execution.
    """
    sources = [
        data for data in (event.get("detail"), event.get("provenance"), event)
        if isinstance(data, Mapping)
    ]
    if any(
        data.get("estimated") or data.get("is_estimate")
        or data.get("effective") == 0 or data.get("effective_count") == 0
        for data in sources
    ):
        return {}
    measured = [data["measured_benefit"] for data in sources if "measured_benefit" in data]
    if measured:
        sources = [data for data in measured if isinstance(data, Mapping)]
    elif any(data.get("dogfood") for data in sources):
        return {}

    savings: dict[str, float] = {}
    for data in sources:
        if data.get("estimated") or data.get("is_estimate"):
            continue
        for key, aliases in _SAVINGS.items():
            value = next((data[name] for name in aliases if name in data), None)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            try:
                number = float(value)
            except OverflowError:
                continue
            if key == "tokens_saved" and not number.is_integer():
                continue
            if number > 0 and math.isfinite(number):
                savings.setdefault(key, number)
    return savings
