"""Multi-Wave Bandit Regret & Cost-Efficiency Leaderboard Synthesizer.

FQ-2 (#9003): Ingests multi-wave routing outcome records (from in-memory
mappings or JSONL ledgers) and synthesizes a deterministic, plain-English,
zero-UUID, zero-ETA, zero-host-path cost-efficiency leaderboard.

Fail-closed invariants:
- Malformed rows, non-string/empty ``arm_id``, ``bool`` values for numeric
  fields, non-finite (``NaN``/``inf``) numbers, and negative ``cost_usd`` or
  ``latency_ms`` values raise ``ValueError``.
- Empty input is reported honestly with zero fabricated metrics.
- Defense-in-depth scrubbing delegates to ``sanitize_zero_uuid_eta`` from
  ``goose_release_digest.py`` (imported lazily to avoid circular imports).
"""

from __future__ import annotations

import json
import math
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

__all__ = [
    "DEFAULT_COST_EPSILON",
    "SCHEMA_VERSION",
    "BanditArmStats",
    "BanditEfficiencyLeaderboardV1",
    "load_routing_outcomes_jsonl",
    "synthesize_bandit_efficiency_leaderboard",
    "synthesize_bandit_leaderboard_from_jsonl",
]

SCHEMA_VERSION = "bandit_efficiency_leaderboard.v1"
DEFAULT_COST_EPSILON: float = 1e-6


def _sanitize(text: str, *, known_usernames: Sequence[str] = ()) -> str:
    """Delegate scrubbing to goose_release_digest.sanitize_zero_uuid_eta."""
    from fractalpus.hud.goose_release_digest import sanitize_zero_uuid_eta

    return sanitize_zero_uuid_eta(text, known_usernames=known_usernames)


def _scrub_value(value: Any, *, known_usernames: Sequence[str] = ()) -> Any:
    """Defense-in-depth recursive scrub for serialized dict string fields."""
    if isinstance(value, str):
        return _sanitize(value, known_usernames=known_usernames)
    if isinstance(value, list):
        return [_scrub_value(item, known_usernames=known_usernames) for item in value]
    if isinstance(value, tuple):
        return [_scrub_value(item, known_usernames=known_usernames) for item in value]
    if isinstance(value, dict):
        return {
            _sanitize(str(k), known_usernames=known_usernames)
            if isinstance(k, str)
            else k: _scrub_value(v, known_usernames=known_usernames)
            for k, v in value.items()
        }
    return value


def _normalize_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if not isinstance(now, datetime):
        raise ValueError("now must be a datetime instance or None")  # noqa: TRY004
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be a timezone-aware datetime")
    return now.astimezone(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_finite_number(
    row: Mapping[str, Any],
    field: str,
    *,
    index: int,
    non_negative: bool = False,
) -> float:
    if field not in row:
        raise ValueError(f"row {index}: missing required field '{field}'")
    raw = row[field]
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"row {index}: field '{field}' must be a finite number")  # noqa: TRY004
    val = float(raw)
    if not math.isfinite(val):
        raise ValueError(f"row {index}: field '{field}' must be finite")
    if non_negative and val < 0.0:
        raise ValueError(f"row {index}: field '{field}' must be non-negative")
    return val


@dataclass(frozen=True)
class BanditArmStats:
    """Aggregated routing statistics for a single bandit arm."""

    rank: int
    arm_id: str
    invocation_count: int
    success_count: int
    empirical_win_rate: float
    mean_reward: float
    total_reward: float
    total_cost_usd: float
    cost_per_success_usd: float | None
    mean_latency_ms: float
    median_latency_ms: float
    cumulative_regret: float
    efficiency_score: float

    def to_dict(self, *, known_usernames: Sequence[str] = ()) -> dict[str, Any]:
        """Return a JSON-serializable, scrubbed dict representation."""
        raw: dict[str, Any] = {
            "rank": self.rank,
            "arm_id": self.arm_id,
            "invocation_count": self.invocation_count,
            "success_count": self.success_count,
            "empirical_win_rate": self.empirical_win_rate,
            "mean_reward": self.mean_reward,
            "total_reward": self.total_reward,
            "total_cost_usd": self.total_cost_usd,
            "cost_per_success_usd": self.cost_per_success_usd,
            "mean_latency_ms": self.mean_latency_ms,
            "median_latency_ms": self.median_latency_ms,
            "cumulative_regret": self.cumulative_regret,
            "efficiency_score": self.efficiency_score,
        }
        return _scrub_value(raw, known_usernames=known_usernames)


@dataclass(frozen=True)
class BanditEfficiencyLeaderboardV1:
    """Deterministic multi-wave bandit regret and cost-efficiency leaderboard."""

    schema_version: str
    total_invocations: int
    best_arm_id: str | None
    best_mean_reward: float
    total_cumulative_regret: float
    total_cost_usd: float
    arms: tuple[BanditArmStats, ...]
    summary: str
    evaluated_at: str

    def render_markdown(self, *, known_usernames: Sequence[str] = ()) -> str:
        """Render a scrubbed plain-English markdown leaderboard."""
        lines: list[str] = [
            "## Bandit Efficiency Leaderboard",
            "",
            self.summary,
        ]
        if not self.arms:
            lines.extend(["", "_No arms ranked yet._"])
        else:
            lines.extend(
                [
                    "",
                    "| Rank | Arm | Calls | Win Rate | Mean Reward | Total Cost ($) | $/Success | Median ms | Regret | Efficiency |",
                    "| ---: | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
                ]
            )
            for arm in self.arms:
                cps = (
                    f"{arm.cost_per_success_usd:.4f}"
                    if arm.cost_per_success_usd is not None
                    else "n/a"
                )
                lines.append(
                    f"| {arm.rank} | `{arm.arm_id}` | {arm.invocation_count} "
                    f"| {arm.empirical_win_rate * 100:.1f}% | {arm.mean_reward:.4f} "
                    f"| {arm.total_cost_usd:.4f} | {cps} "
                    f"| {arm.median_latency_ms:.1f} | {arm.cumulative_regret:.4f} "
                    f"| {arm.efficiency_score:.2f} |"
                )
        return "\n".join(
            _sanitize(line, known_usernames=known_usernames) if line.strip() else ""
            for line in lines
        ).strip()

    def to_dict(self, *, known_usernames: Sequence[str] = ()) -> dict[str, Any]:
        """Return a JSON-serializable, scrubbed dict representation."""
        raw: dict[str, Any] = {
            "schema_version": self.schema_version,
            "total_invocations": self.total_invocations,
            "best_arm_id": self.best_arm_id,
            "best_mean_reward": self.best_mean_reward,
            "total_cumulative_regret": self.total_cumulative_regret,
            "total_cost_usd": self.total_cost_usd,
            "arms": [arm.to_dict(known_usernames=known_usernames) for arm in self.arms],
            "summary": self.summary,
            "evaluated_at": self.evaluated_at,
            "leaderboard_markdown": self.render_markdown(known_usernames=known_usernames),
        }
        return _scrub_value(raw, known_usernames=known_usernames)


def synthesize_bandit_efficiency_leaderboard(
    outcomes: Sequence[Mapping[str, Any]],
    *,
    cost_epsilon: float = DEFAULT_COST_EPSILON,
    now: datetime | None = None,
    known_usernames: Sequence[str] = (),
) -> BanditEfficiencyLeaderboardV1:
    """Validate routing outcomes and synthesize a ranked efficiency leaderboard."""
    if isinstance(outcomes, (str, bytes, Mapping)) or not isinstance(outcomes, Sequence):
        raise ValueError("outcomes must be a sequence of mappings")  # noqa: TRY004
    if isinstance(cost_epsilon, bool) or not isinstance(cost_epsilon, (int, float)):
        raise ValueError("cost_epsilon must be a finite positive number")  # noqa: TRY004
    eps = float(cost_epsilon)
    if not math.isfinite(eps) or eps <= 0.0:
        raise ValueError("cost_epsilon must be a finite positive number")

    evaluated_at = _format_utc(_normalize_now(now))

    if len(outcomes) == 0:
        summary = _sanitize(
            "No routing outcomes were recorded yet; no bandit arms ranked.",
            known_usernames=known_usernames,
        )
        return BanditEfficiencyLeaderboardV1(
            schema_version=SCHEMA_VERSION,
            total_invocations=0,
            best_arm_id=None,
            best_mean_reward=0.0,
            total_cumulative_regret=0.0,
            total_cost_usd=0.0,
            arms=(),
            summary=summary,
            evaluated_at=evaluated_at,
        )

    buckets: dict[str, dict[str, Any]] = {}
    for index, row in enumerate(outcomes):
        if not isinstance(row, Mapping):
            raise ValueError(f"row {index}: expected a mapping")  # noqa: TRY004

        raw_arm_id = row.get("arm_id")
        if not isinstance(raw_arm_id, str) or not raw_arm_id.strip():
            raise ValueError(f"row {index}: 'arm_id' must be a non-empty string")
        arm_id = raw_arm_id.strip()

        reward = _parse_finite_number(row, "reward", index=index, non_negative=False)
        cost_usd = _parse_finite_number(row, "cost_usd", index=index, non_negative=True)
        latency_ms = _parse_finite_number(row, "latency_ms", index=index, non_negative=True)

        if "success" in row and row["success"] is not None:
            raw_success = row["success"]
            if not isinstance(raw_success, bool):
                raise ValueError(f"row {index}: field 'success' must be a bool")
            success = raw_success
        else:
            success = reward > 0.0

        bucket = buckets.get(arm_id)
        if bucket is None:
            bucket = {
                "count": 0,
                "success_count": 0,
                "total_reward": 0.0,
                "total_cost_usd": 0.0,
                "latencies": [],
            }
            buckets[arm_id] = bucket

        bucket["count"] += 1
        if success:
            bucket["success_count"] += 1
        bucket["total_reward"] += reward
        bucket["total_cost_usd"] += cost_usd
        bucket["latencies"].append(latency_ms)

    best_mean_reward = max(
        bucket["total_reward"] / bucket["count"] for bucket in buckets.values()
    )

    preliminary: list[dict[str, Any]] = []
    for arm_id, bucket in buckets.items():
        count = int(bucket["count"])
        success_count = int(bucket["success_count"])
        total_reward = float(bucket["total_reward"])
        total_cost_usd = float(bucket["total_cost_usd"])
        latencies: list[float] = bucket["latencies"]

        mean_reward = total_reward / count
        mean_cost_usd = total_cost_usd / count
        cost_per_success_usd = (
            total_cost_usd / success_count if success_count > 0 else None
        )
        mean_latency_ms = sum(latencies) / count
        median_latency_ms = float(statistics.median(latencies))
        cumulative_regret = max(0.0, best_mean_reward * count - total_reward)
        efficiency_score = mean_reward / (mean_cost_usd + eps)

        preliminary.append(
            {
                "arm_id": arm_id,
                "invocation_count": count,
                "success_count": success_count,
                "empirical_win_rate": success_count / count,
                "mean_reward": mean_reward,
                "total_reward": total_reward,
                "total_cost_usd": total_cost_usd,
                "cost_per_success_usd": cost_per_success_usd,
                "mean_latency_ms": mean_latency_ms,
                "median_latency_ms": median_latency_ms,
                "cumulative_regret": cumulative_regret,
                "efficiency_score": efficiency_score,
            }
        )

    preliminary.sort(
        key=lambda item: (
            -item["efficiency_score"],
            -item["mean_reward"],
            item["cost_per_success_usd"]
            if item["cost_per_success_usd"] is not None
            else math.inf,
            item["total_cost_usd"],
            item["median_latency_ms"],
            item["arm_id"],
        )
    )

    arms: list[BanditArmStats] = []
    total_invocations = 0
    total_cumulative_regret = 0.0
    total_cost_usd = 0.0

    for rank, item in enumerate(preliminary, start=1):
        scrubbed_arm_id = _sanitize(item["arm_id"], known_usernames=known_usernames)
        arm = BanditArmStats(
            rank=rank,
            arm_id=scrubbed_arm_id,
            invocation_count=item["invocation_count"],
            success_count=item["success_count"],
            empirical_win_rate=item["empirical_win_rate"],
            mean_reward=item["mean_reward"],
            total_reward=item["total_reward"],
            total_cost_usd=item["total_cost_usd"],
            cost_per_success_usd=item["cost_per_success_usd"],
            mean_latency_ms=item["mean_latency_ms"],
            median_latency_ms=item["median_latency_ms"],
            cumulative_regret=item["cumulative_regret"],
            efficiency_score=item["efficiency_score"],
        )
        arms.append(arm)
        total_invocations += arm.invocation_count
        total_cumulative_regret += arm.cumulative_regret
        total_cost_usd += arm.total_cost_usd

    top_arm = arms[0]
    summary = _sanitize(
        f"Ranked {len(arms)} arm(s) across {total_invocations} routing outcome(s). "
        f"Top efficiency arm: {top_arm.arm_id} "
        f"(mean reward {top_arm.mean_reward:.4f}, efficiency {top_arm.efficiency_score:.2f}, "
        f"total regret {total_cumulative_regret:.4f}).",
        known_usernames=known_usernames,
    )

    return BanditEfficiencyLeaderboardV1(
        schema_version=SCHEMA_VERSION,
        total_invocations=total_invocations,
        best_arm_id=top_arm.arm_id,
        best_mean_reward=best_mean_reward,
        total_cumulative_regret=total_cumulative_regret,
        total_cost_usd=total_cost_usd,
        arms=tuple(arms),
        summary=summary,
        evaluated_at=evaluated_at,
    )


def load_routing_outcomes_jsonl(path: str | Path) -> list[dict[str, Any]]:
    """Load routing outcome records from a UTF-8 JSONL file (fail closed)."""
    ledger_path = Path(path)
    records: list[dict[str, Any]] = []
    with ledger_path.open("r", encoding="utf-8") as handle:
        for line_no, raw_line in enumerate(handle, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"line {line_no}: invalid JSON in routing ledger"
                ) from exc
            if not isinstance(parsed, dict):
                raise ValueError(f"line {line_no}: expected a JSON object")  # noqa: TRY004
            records.append(parsed)
    return records


def synthesize_bandit_leaderboard_from_jsonl(
    path: str | Path,
    *,
    cost_epsilon: float = DEFAULT_COST_EPSILON,
    now: datetime | None = None,
    known_usernames: Sequence[str] = (),
) -> BanditEfficiencyLeaderboardV1:
    """Load routing outcomes from JSONL and synthesize a bandit leaderboard."""
    records = load_routing_outcomes_jsonl(path)
    return synthesize_bandit_efficiency_leaderboard(
        records,
        cost_epsilon=cost_epsilon,
        now=now,
        known_usernames=known_usernames,
    )
