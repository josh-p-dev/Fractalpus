"""Append-only JSONL Pareto meter for the speculative execution cascade."""
# cli-only-intentional: reason=Library meter invoked by speculative cascade CLI/SDK callers; live runtime seam wiring tracked separately outside WE-2 file scope. expiry=2027-06-30

from __future__ import annotations

import json
import math
import threading
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .receipts import ParetoMeterEntry

DEFAULT_PARETO_METER_PATH: Path = Path(".ops") / "pareto_cascade_meter.jsonl"


def compute_pareto_frontier(
    entries: Sequence[ParetoMeterEntry],
) -> list[ParetoMeterEntry]:
    """Compute the non-dominated (cost_usd, quality_score) Pareto frontier.

    An entry ``p`` is Pareto-optimal when no other entry ``q`` satisfies
    ``q.cost_usd <= p.cost_usd and q.quality_score >= p.quality_score`` with
    at least one strict inequality. Exact ``(cost_usd, quality_score)`` ties
    retain a single deterministic representative ordered by ``entry_id``.
    Non-finite ``cost_usd`` or ``quality_score`` values are excluded.
    """
    valid = [
        e
        for e in entries
        if math.isfinite(e.cost_usd) and math.isfinite(e.quality_score)
    ]
    if not valid:
        return []

    ordered = sorted(
        valid,
        key=lambda e: (e.cost_usd, -e.quality_score, e.entry_id),
    )
    frontier: list[ParetoMeterEntry] = []
    best_quality = float("-inf")
    for entry in ordered:
        if entry.quality_score > best_quality:
            frontier.append(entry)
            best_quality = entry.quality_score
    return frontier


def compare_hosted_vs_subscription_frontier(
    entries: Sequence[ParetoMeterEntry],
) -> dict[str, Any]:
    """Compare hosted-API vs subscription/local entries on the Pareto frontier.

    Returns deterministic frontier counts, share, and dominated counts with
    no hidden caps or fabricated scores.
    """
    hosted = [e for e in entries if e.hosted_api]
    non_hosted = [e for e in entries if not e.hosted_api]
    combined_frontier = compute_pareto_frontier(entries)
    frontier_ids = {e.entry_id for e in combined_frontier}

    hosted_on_frontier = sum(1 for e in hosted if e.entry_id in frontier_ids)
    non_hosted_on_frontier = sum(1 for e in non_hosted if e.entry_id in frontier_ids)
    frontier_size = len(combined_frontier)

    return {
        "combined_frontier_size": frontier_size,
        "hosted_api_total": len(hosted),
        "hosted_api_on_frontier": hosted_on_frontier,
        "hosted_api_dominated_count": len(hosted) - hosted_on_frontier,
        "hosted_api_frontier_share": (
            round(hosted_on_frontier / frontier_size, 4) if frontier_size > 0 else None
        ),
        "subscription_or_local_total": len(non_hosted),
        "subscription_or_local_on_frontier": non_hosted_on_frontier,
        "subscription_or_local_dominated_count": len(non_hosted) - non_hosted_on_frontier,
        "subscription_or_local_frontier_share": (
            round(non_hosted_on_frontier / frontier_size, 4)
            if frontier_size > 0
            else None
        ),
    }


class ParetoMeter:
    """Thread-safe JSONL meter recording cascade receipts and Pareto stats."""

    def __init__(self, meter_path: str | Path | None = None) -> None:
        self.meter_path: Path = (
            DEFAULT_PARETO_METER_PATH if meter_path is None else Path(meter_path)
        )
        self._lock = threading.Lock()

    def record(self, entry: ParetoMeterEntry) -> ParetoMeterEntry:
        """Append a single compact JSON line for ``entry`` under a lock."""
        line = json.dumps(entry.to_dict(), sort_keys=True, ensure_ascii=False) + "\n"
        with self._lock:
            self.meter_path.parent.mkdir(parents=True, exist_ok=True)
            with self.meter_path.open("a", encoding="utf-8") as handle:
                handle.write(line)
                handle.flush()
        return entry

    def load_entries(self, *, limit: int | None = None) -> list[ParetoMeterEntry]:
        """Load valid meter entries from disk, skipping blank/malformed lines."""
        with self._lock:
            if not self.meter_path.is_file():
                return []
            try:
                text = self.meter_path.read_text(encoding="utf-8")
            except OSError:
                return []

        entries: list[ParetoMeterEntry] = []
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
                if not isinstance(payload, dict):
                    continue
                entries.append(ParetoMeterEntry.from_dict(payload))
            except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                continue

        if limit is not None and limit > 0:
            return entries[-limit:]
        return entries

    def summarize(
        self,
        entries: Sequence[ParetoMeterEntry] | None = None,
    ) -> dict[str, Any]:
        """Return a JSON-serializable summary of meter entries and frontier."""
        loaded: Sequence[ParetoMeterEntry] = (
            self.load_entries() if entries is None else entries
        )
        total_tasks = len(loaded)

        substrate_counts: dict[str, int] = defaultdict(int)
        substrate_latency: dict[str, float] = defaultdict(float)
        substrate_cost: dict[str, float] = defaultdict(float)
        substrate_quality: dict[str, float] = defaultdict(float)

        s0_deflected_count = 0
        total_cost_usd = 0.0
        total_latency_ms = 0.0
        total_quality_score = 0.0
        cache_hits = 0
        hosted_api_calls = 0
        downgrade_refusal_count = 0
        escalated_count = 0

        for entry in loaded:
            sub = entry.selected_substrate
            substrate_counts[sub] += 1
            substrate_latency[sub] += entry.latency_ms
            substrate_cost[sub] += entry.cost_usd
            substrate_quality[sub] += entry.quality_score

            if sub == "blood_s0" and entry.resolved is True:
                s0_deflected_count += 1

            total_cost_usd += entry.cost_usd
            total_latency_ms += entry.latency_ms
            total_quality_score += entry.quality_score

            if entry.cache_hit:
                cache_hits += 1

            if entry.hops:
                hosted_api_calls += sum(1 for hop in entry.hops if hop.hosted_api)
            elif entry.hosted_api:
                hosted_api_calls += 1

            if entry.refused_downgrade:
                downgrade_refusal_count += 1

            if len(entry.escalation_chain) > 1:
                escalated_count += 1

        substrate_breakdown: dict[str, dict[str, Any]] = {}
        for sub in sorted(substrate_counts):
            count = substrate_counts[sub]
            substrate_breakdown[sub] = {
                "count": count,
                "avg_latency_ms": substrate_latency[sub] / count,
                "total_cost_usd": substrate_cost[sub],
                "avg_quality_score": substrate_quality[sub] / count,
            }

        frontier_entries = compute_pareto_frontier(loaded)
        pareto_frontier = [
            {
                "entry_id": entry.entry_id,
                "task_id": entry.task_id,
                "selected_substrate": entry.selected_substrate,
                "cost_usd": entry.cost_usd,
                "quality_score": entry.quality_score,
                "latency_ms": entry.latency_ms,
            }
            for entry in frontier_entries
        ]

        denom = float(total_tasks) if total_tasks > 0 else 1.0
        return {
            "meter_path": str(self.meter_path),
            "total_tasks": total_tasks,
            "s0_deflected_count": s0_deflected_count,
            "s0_deflection_rate": s0_deflected_count / denom if total_tasks else 0.0,
            "substrate_counts": dict(sorted(substrate_counts.items())),
            "substrate_breakdown": substrate_breakdown,
            "total_cost_usd": total_cost_usd,
            "mean_cost_usd": total_cost_usd / denom if total_tasks else 0.0,
            "mean_latency_ms": total_latency_ms / denom if total_tasks else 0.0,
            "mean_quality_score": total_quality_score / denom if total_tasks else 0.0,
            "cache_hits": cache_hits,
            "cache_hit_rate": cache_hits / denom if total_tasks else 0.0,
            "hosted_api_calls": hosted_api_calls,
            "downgrade_refusal_count": downgrade_refusal_count,
            "escalation_rate": escalated_count / denom if total_tasks else 0.0,
            "pareto_frontier": pareto_frontier,
            "hosted_vs_subscription_pareto": compare_hosted_vs_subscription_frontier(loaded),
            "daily_budget_usd": None,
        }


__all__ = [
    "DEFAULT_PARETO_METER_PATH",
    "ParetoMeter",
    "compare_hosted_vs_subscription_frontier",
    "compute_pareto_frontier",
]
