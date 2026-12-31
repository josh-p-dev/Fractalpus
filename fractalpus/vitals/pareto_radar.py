"""Pareto Vitals Radar: fast, read-only empirical telemetry across gears, Jev, budget, and shifts."""

from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from contextlib import nullcontext, suppress
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.economics.cage_cal import VoterRecord, debias_communication_graph
from fractalpus.economics.pareto_bandit import (
    ArmSpec,
    ParetoBandit,
    TradeoffVector,
    suppress_economics_telemetry,
)

SCHEMA_VERSION: str = "pareto_vitals_radar_v1"
CANONICAL_GEARS: tuple[str, ...] = ("eco", "cruise", "high", "overdrive")
_TAIL_READ_BYTES: int = 4 * 1024 * 1024
_SHIFT_INSPECT_WINDOW: int = 500
_SHIFT_SCAN_BUDGET_SEC: float = 0.08
_SQLITE_TIMEOUT_SEC: float = 0.2
_EPS: float = 1e-12
_OK_JEV_STATUSES: frozenset[str] = frozenset({"ok", "success", "hit", "cached", "200"})
_PARALLEL_LEVELS: frozenset[str] = frozenset({"l2", "l3", "worker", "leaf", "subagent"})


def _to_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
        return fval if math.isfinite(fval) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            fval = float(text)
        except ValueError:
            return None
        return fval if math.isfinite(fval) else None
    return None


def _to_decimal_safe(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    try:
        dec = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return dec if dec.is_finite() else None


def _to_nonneg_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and math.isfinite(value) and value >= 0 and value.is_integer():
        return int(value)
    return None


def _normalize_gear(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    gear = value.strip().lower()
    return gear if gear in CANONICAL_GEARS else None


def _normalize_level(value: Any) -> str:
    if value is None:
        return "unknown"
    text = str(value).strip().lower()
    if not text:
        return "unknown"
    return text


def _extract_gear(row: Mapping[str, Any]) -> str | None:
    for key in ("active_gear", "gear", "chosen_gear", "selected_gear"):
        gear = _normalize_gear(row.get(key))
        if gear is not None:
            return gear
    return None


def _percentile(sorted_values: Sequence[float], pct: float) -> float | None:
    n = len(sorted_values)
    if n == 0:
        return None
    if n == 1:
        return round(sorted_values[0], 4)
    rank = (pct / 100.0) * (n - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return round(sorted_values[lo], 4)
    frac = rank - lo
    interp = sorted_values[lo] + frac * (sorted_values[hi] - sorted_values[lo])
    return round(interp, 4)


def _iter_jsonl_tail(path: Path, max_bytes: int = _TAIL_READ_BYTES) -> tuple[list[dict[str, Any]], int, bool]:
    """Read JSONL objects from a file, seeking to the last ``max_bytes`` when oversized."""
    rows: list[dict[str, Any]] = []
    if not path.is_file():
        return rows, 0, False
    try:
        file_size = path.stat().st_size
    except OSError:
        return rows, 0, False
    if file_size == 0:
        return rows, 0, False

    truncated = file_size > max_bytes
    try:
        with path.open("rb") as fh:
            if truncated:
                fh.seek(file_size - max_bytes)
                fh.readline()
            data = fh.read()
    except OSError:
        return rows, 0, truncated

    for raw_line in data.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows, len(rows), truncated


def _infer_pass_at_1_tier(row: Mapping[str, Any]) -> bool | None:
    first_pass_ci = row.get("first_pass_ci")
    if isinstance(first_pass_ci, bool):
        return first_pass_ci
    merged = row.get("merged")
    rework = _to_finite_float(row.get("rework_rounds"))
    if rework is not None and rework == 0.0 and merged is True:
        return True
    if merged is False or (rework is not None and rework > 0.0):
        return False
    return None


def _infer_pass_at_1_role(row: Mapping[str, Any]) -> bool | None:
    for key in ("first_pass_merge", "verified_pass", "ci_passed"):
        val = row.get(key)
        if isinstance(val, bool):
            return val
    return None


def _mean(values: Sequence[float], digits: int = 6) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), digits)


def _dominates(cand: Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    """Return True if ``cand`` Pareto-dominates ``other`` on comparable axes.

    Axes: ``pass_at_1`` (higher better), ``avg_cost_usd`` (lower better),
    ``avg_wall_seconds`` (lower better). Axes where either side is ``None``
    are treated conservatively as non-comparable.
    """
    comparisons = (
        ("pass_at_1", True),
        ("avg_cost_usd", False),
        ("avg_wall_seconds", False),
    )
    comparable = 0
    strictly_better = False
    for key, higher_is_better in comparisons:
        a = cand.get(key)
        b = other.get(key)
        if a is None or b is None:
            continue
        comparable += 1
        diff = (a - b) if higher_is_better else (b - a)
        if diff < -_EPS:
            return False
        if diff > _EPS:
            strictly_better = True
    return comparable > 0 and strictly_better


def _read_budget_db(db_path: Path) -> tuple[dict[str, Any], int]:
    summary: dict[str, Any] = {
        "db_present": False,
        "total_spent_usd": 0.0,
        "committed_reservations": 0,
        "active_reserved_usd": 0.0,
        "scope_caps_count": 0,
        "cost_per_merged_pr_usd": None,
    }
    if not db_path.is_file():
        return summary, 0

    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn: sqlite3.Connection | None = None
    row_count = 0
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=_SQLITE_TIMEOUT_SEC)
        summary["db_present"] = True

        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }

        if "scope_caps" in tables:
            cap_row = conn.execute("SELECT COUNT(*) FROM scope_caps").fetchone()
            caps_count = int(cap_row[0]) if cap_row else 0
            summary["scope_caps_count"] = caps_count
            row_count += caps_count

        if "window_spend" in tables:
            total_spent = Decimal(0)
            for (raw_spent,) in conn.execute("SELECT spent_usd FROM window_spend"):
                dec = _to_decimal_safe(raw_spent)
                if dec is not None:
                    total_spent += dec
                row_count += 1
            summary["total_spent_usd"] = round(float(total_spent), 10)

        if "reservations" in tables:
            committed = 0
            active_reserved = Decimal(0)
            for state, raw_est in conn.execute("SELECT state, estimated_usd FROM reservations"):
                row_count += 1
                state_str = str(state or "").strip().upper()
                if state_str == "COMMITTED":
                    committed += 1
                elif state_str == "RESERVED":
                    dec = _to_decimal_safe(raw_est)
                    if dec is not None:
                        active_reserved += dec
            summary["committed_reservations"] = committed
            summary["active_reserved_usd"] = round(float(active_reserved), 10)
    except (sqlite3.Error, OSError, ValueError):
        return summary, row_count
    finally:
        if conn is not None:
            with suppress(sqlite3.Error):
                conn.close()
    return summary, row_count


def _scan_shifts(shifts_dir: Path) -> tuple[dict[str, Any], dict[str, Any], int]:
    shift_eff: dict[str, Any] = {
        "total_shift_files": 0,
        "inspected_shifts": 0,
        "rotated_shifts": 0,
        "rotation_rate": None,
        "by_level": {},
    }
    amdahl: dict[str, Any] = {
        "distinct_levels_observed": 0,
        "max_observed_parallel_lanes": 0,
        "parallel_work_ratio": None,
        "amdahl_efficiency_score": None,
        "fanout_cap": None,
    }
    if not shifts_dir.is_dir():
        return shift_eff, amdahl, 0

    candidates: list[tuple[float, str]] = []
    try:
        with os.scandir(shifts_dir) as it:
            for entry in it:
                if not entry.name.endswith(".json"):
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    mtime = entry.stat(follow_symlinks=False).st_mtime
                except OSError:
                    continue
                candidates.append((mtime, entry.path))
    except OSError:
        return shift_eff, amdahl, 0

    total_files = len(candidates)
    shift_eff["total_shift_files"] = total_files
    if total_files == 0:
        return shift_eff, amdahl, 0

    candidates.sort(key=lambda item: item[0], reverse=True)
    selected = candidates[:_SHIFT_INSPECT_WINDOW]
    deadline = time.perf_counter() + _SHIFT_SCAN_BUDGET_SEC

    by_level: Counter[str] = Counter()
    parent_children: Counter[str] = Counter()
    rotated = 0
    inspected = 0
    parallel_count = 0

    for _, file_path in selected:
        if inspected > 0 and time.perf_counter() >= deadline:
            break
        try:
            with open(file_path, "rb") as fh:
                obj = json.load(fh)
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        if not isinstance(obj, dict):
            continue
        inspected += 1
        level = _normalize_level(obj.get("level"))
        by_level[level] += 1

        pred = str(obj.get("predecessor_cid") or "").strip()
        succ = str(obj.get("successor_cid") or "").strip()
        if pred or succ:
            rotated += 1

        parent_cid = str(obj.get("parent_conversation_id") or "").strip()
        if parent_cid:
            parent_children[parent_cid] += 1
            parallel_count += 1
        elif level in _PARALLEL_LEVELS:
            parallel_count += 1

    shift_eff["inspected_shifts"] = inspected
    shift_eff["rotated_shifts"] = rotated
    shift_eff["rotation_rate"] = round(rotated / inspected, 4) if inspected > 0 else None
    shift_eff["by_level"] = dict(sorted(by_level.items()))

    max_lanes = max(parent_children.values()) if parent_children else (1 if inspected > 0 else 0)
    parallel_ratio = round(parallel_count / inspected, 4) if inspected > 0 else None
    amdahl_score: float | None = None
    if parallel_ratio is not None and max_lanes >= 1:
        denom = (1.0 - parallel_ratio) + (parallel_ratio / float(max_lanes))
        if denom > 0.0:
            amdahl_score = round(1.0 / denom, 4)

    amdahl["max_observed_parallel_lanes"] = max_lanes
    amdahl["parallel_work_ratio"] = parallel_ratio
    amdahl["amdahl_efficiency_score"] = amdahl_score
    return shift_eff, amdahl, inspected


def _emit_pareto_radar_telemetry(
    *,
    ops_dir: Path | str | None,
    resolved_ops: Path,
    cold_start: bool,
    within_slo: bool,
    elapsed_ms: float,
    rec_gear: str | None,
    jev_count: int,
    outcome_rows_total: int,
) -> dict[str, Any] | None:
    """Emit fail-open DecisionContractV1 + DecisionEffectV1 telemetry."""
    if ops_dir is not None:
        return None
    if os.environ.get("FRACTALPUS_OPS_DIR"):
        eff_ops: Path | None = None
    elif resolved_ops.is_dir():
        eff_ops = resolved_ops
    else:
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        organ_id = "fractalpus.vitals.pareto_radar"
        is_effective = not cold_start
        decision_contract: dict[str, Any] = {
            "schema_version": "DecisionContractV1",
            "producer_id": organ_id,
            "identified_consumer": "fractalpus.hooks.session_start",
            "activation_mechanism": "fractalpus.vitals.pareto_radar:compute_pareto_radar",
            "default_on": True,
            "activation_mode": "default_on",
        }
        decision_effect: dict[str, Any] = {
            "schema_version": "DecisionEffectV1",
            "producer_id": organ_id,
            "claimed_state": "EFFECTIVE" if is_effective else "INVOKED",
            "provenance": "live_execution",
            "crash_count": 0,
            "behavioral_delta": {
                "changed": bool(is_effective),
                "before": "uncomputed",
                "after": f"cold_start={cold_start}:recommended={rec_gear}",
                "receipt_id": f"pareto_radar:{outcome_rows_total}:{jev_count}:{rec_gear}",
            },
        }
        detail: dict[str, Any] = {
            "surface": "session_start",
            "event": "vitals.pareto_radar.computed",
            "cold_start": cold_start,
            "within_300ms_slo": within_slo,
            "recommended_gear": rec_gear,
            "jev_calls": jev_count,
            "outcome_rows": outcome_rows_total,
        }
        return record_organ_activation(
            organ_id,
            phase="session_start:vitals.pareto_radar.computed",
            invoked=True,
            effective=is_effective,
            latency_ms=elapsed_ms,
            detail=detail,
            ops_dir=eff_ops,
            provenance="live_execution",
            decision_contract=decision_contract,
            decision_effect=decision_effect,
        )
    except (ImportError, OSError, ValueError, TypeError, RuntimeError):
        return None


def compute_pareto_radar(
    *,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    shifts_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Compute Pareto Vitals Radar metrics strictly read-only within a <300ms SLO."""
    t0 = time.perf_counter()

    resolved_root = Path(repo_root).expanduser().resolve() if repo_root is not None else Path.cwd().resolve()
    resolved_ops = (
        Path(ops_dir).expanduser().resolve()
        if ops_dir is not None
        else (resolved_root / ".ops")
    )
    resolved_shifts = (
        Path(shifts_dir).expanduser().resolve()
        if shifts_dir is not None
        else (resolved_ops / "shifts")
    )

    sources_read: dict[str, int] = {}
    observed_levels: set[str] = set()

    # Gear accumulators
    gear_task_count: dict[str, int] = {g: 0 for g in CANONICAL_GEARS}
    gear_pass_hits: dict[str, int] = {g: 0 for g in CANONICAL_GEARS}
    gear_pass_total: dict[str, int] = {g: 0 for g in CANONICAL_GEARS}
    gear_costs: dict[str, list[float]] = {g: [] for g in CANONICAL_GEARS}
    gear_walls: dict[str, list[float]] = {g: [] for g in CANONICAL_GEARS}
    gear_tokens: dict[str, list[float]] = {g: [] for g in CANONICAL_GEARS}

    # (level, role, gear) empirical accumulators for recommendations
    lr_stats: dict[tuple[str, str], dict[str, dict[str, list[float]]]] = defaultdict(
        lambda: defaultdict(lambda: {"pass": [], "cost": [], "wall": []})
    )

    merged_prs: set[Any] = set()
    tier_cost_per_pr_samples: list[float] = []
    outcome_rows_total = 0

    def _record_outcome(
        gear: str | None,
        *,
        passed: bool | None,
        cost_usd: float | None,
        wall_sec: float | None,
        tokens: float | None,
        level: str,
        role: str,
    ) -> None:
        if gear is None:
            return
        gear_task_count[gear] += 1
        if passed is not None:
            gear_pass_total[gear] += 1
            if passed:
                gear_pass_hits[gear] += 1
        if cost_usd is not None and cost_usd >= 0.0:
            gear_costs[gear].append(cost_usd)
        if wall_sec is not None and wall_sec >= 0.0:
            gear_walls[gear].append(wall_sec)
        if tokens is not None and tokens >= 0.0:
            gear_tokens[gear].append(tokens)

        if level != "unknown" or role:
            bucket = lr_stats[(level, role or "unknown")][gear]
            if passed is not None:
                bucket["pass"].append(1.0 if passed else 0.0)
            if cost_usd is not None and cost_usd >= 0.0:
                bucket["cost"].append(cost_usd)
            if wall_sec is not None and wall_sec >= 0.0:
                bucket["wall"].append(wall_sec)

    # 1. role_outcomes.jsonl and specialization/role_outcomes.jsonl
    for role_path in (
        resolved_ops / "role_outcomes.jsonl",
        resolved_ops / "specialization" / "role_outcomes.jsonl",
    ):
        rows, count, _ = _iter_jsonl_tail(role_path)
        if role_path.is_file():
            sources_read[str(role_path)] = count
        outcome_rows_total += count
        for row in rows:
            gear = _extract_gear(row)
            level = _normalize_level(row.get("level"))
            if level != "unknown":
                observed_levels.add(level)
            role = str(row.get("role_id") or row.get("role") or "").strip().lower()
            _record_outcome(
                gear,
                passed=_infer_pass_at_1_role(row),
                cost_usd=_to_finite_float(row.get("token_cost_usd")),
                wall_sec=_to_finite_float(row.get("latency_sec")),
                tokens=_to_finite_float(row.get("token_estimate")),
                level=level,
                role=role,
            )

    # 2. tier_outcomes.jsonl
    tier_path = resolved_ops / "tier_outcomes.jsonl"
    tier_rows, tier_count, _ = _iter_jsonl_tail(tier_path)
    if tier_path.is_file():
        sources_read[str(tier_path)] = tier_count
    outcome_rows_total += tier_count
    for row in tier_rows:
        gear = _extract_gear(row)
        level = _normalize_level(row.get("level"))
        if level != "unknown":
            observed_levels.add(level)
        role = str(row.get("role") or row.get("role_id") or "").strip().lower()
        if row.get("merged") is True and row.get("pr_number") is not None:
            merged_prs.add(row.get("pr_number"))
        cp_pr = _to_finite_float(row.get("cost_per_merged_pr_usd"))
        if cp_pr is not None and cp_pr >= 0.0:
            tier_cost_per_pr_samples.append(cp_pr)
        _record_outcome(
            gear,
            passed=_infer_pass_at_1_tier(row),
            cost_usd=_to_finite_float(row.get("actual_usd")),
            wall_sec=_to_finite_float(row.get("wall_seconds")),
            tokens=_to_finite_float(row.get("token_estimate")),
            level=level,
            role=role,
        )

    # 3. routing_ledger.jsonl
    routing_path = resolved_ops / "routing_ledger.jsonl"
    routing_rows, routing_count, _ = _iter_jsonl_tail(routing_path)
    if routing_path.is_file():
        sources_read[str(routing_path)] = routing_count
    by_source: Counter[str] = Counter()
    by_gear: Counter[str] = Counter()
    for row in routing_rows:
        src = str(row.get("source") or "unknown").strip().lower() or "unknown"
        by_source[src] += 1
        gear = _extract_gear(row)
        if gear is not None:
            by_gear[gear] += 1
        level = _normalize_level(row.get("level"))
        if level != "unknown":
            observed_levels.add(level)

    routing_summary: dict[str, Any] = {
        "total_decisions": routing_count,
        "by_source": dict(sorted(by_source.items())),
        "by_gear": dict(sorted(by_gear.items())),
    }

    # 4. jev_receipts.jsonl
    jev_path = resolved_ops / "jev_receipts.jsonl"
    jev_rows, jev_count, _ = _iter_jsonl_tail(jev_path)
    if jev_path.is_file():
        sources_read[str(jev_path)] = jev_count
    ok_count = 0
    error_count = 0
    cache_hit_count = 0
    latencies: list[float] = []
    jev_costs: list[float] = []
    for row in jev_rows:
        cache_hit = row.get("cache_hit") is True
        if cache_hit:
            cache_hit_count += 1
        status = str(row.get("status") or "").strip().lower()
        if status in _OK_JEV_STATUSES or (not status and cache_hit):
            ok_count += 1
        elif status:
            error_count += 1

        lat = _to_finite_float(row.get("latency_ms"))
        if lat is not None and lat >= 0.0:
            latencies.append(lat)

        explicit_cost = _to_finite_float(row.get("cost_usd_est"))
        if explicit_cost is not None and explicit_cost >= 0.0:
            jev_costs.append(explicit_cost)
        else:
            in_tok = _to_nonneg_int(row.get("input_tokens"))
            out_tok = _to_nonneg_int(row.get("output_tokens"))
            est = estimate_hosted_jev_cost_usd(in_tok, out_tok, cache_hit=cache_hit)
            if est is not None:
                jev_costs.append(est)

    latencies.sort()
    total_jev_cost = round(sum(jev_costs), 10) if jev_costs else 0.0
    jev_telemetry: dict[str, Any] = {
        "model_id": HOSTED_JEV_MODEL_ID,
        "pricing_basis": HOSTED_JEV_PRICING_BASIS,
        "call_count": jev_count,
        "ok_count": ok_count,
        "error_count": error_count,
        "cache_hit_count": cache_hit_count,
        "cache_hit_rate": round(cache_hit_count / jev_count, 4) if jev_count > 0 else None,
        "p50_latency_ms": _percentile(latencies, 50.0),
        "p95_latency_ms": _percentile(latencies, 95.0),
        "total_cost_usd": total_jev_cost,
        "avg_cost_usd": round(total_jev_cost / len(jev_costs), 10) if jev_costs else None,
    }

    # 5. budget_ledger.db
    db_path = resolved_ops / "budget_ledger.db"
    budget_summary, db_rows = _read_budget_db(db_path)
    if db_path.is_file():
        sources_read[str(db_path)] = db_rows
    if merged_prs and budget_summary["total_spent_usd"] > 0.0:
        budget_summary["cost_per_merged_pr_usd"] = round(
            budget_summary["total_spent_usd"] / len(merged_prs), 6
        )
    elif tier_cost_per_pr_samples:
        budget_summary["cost_per_merged_pr_usd"] = _mean(tier_cost_per_pr_samples, digits=6)

    # 6. shifts/*.json
    shift_efficiency, amdahl_concurrency, inspected_shifts = _scan_shifts(resolved_shifts)
    if resolved_shifts.is_dir():
        sources_read[str(resolved_shifts)] = inspected_shifts
    for lvl in shift_efficiency["by_level"]:
        if lvl != "unknown":
            observed_levels.add(lvl)
    amdahl_concurrency["distinct_levels_observed"] = len(observed_levels)

    # Per-gear summary + Pareto frontier computation
    per_gear: dict[str, dict[str, Any]] = {}
    for gear in CANONICAL_GEARS:
        tc = gear_task_count[gear]
        pt = gear_pass_total[gear]
        pass_at_1 = round(gear_pass_hits[gear] / pt, 4) if pt > 0 else None
        per_gear[gear] = {
            "task_count": tc,
            "pass_at_1": pass_at_1,
            "avg_cost_usd": _mean(gear_costs[gear], digits=6),
            "avg_wall_seconds": _mean(gear_walls[gear], digits=4),
            "avg_tokens_per_task": _mean(gear_tokens[gear], digits=2),
            "pareto_frontier": False,
            "dominated_by": [],
        }

    active_gears = [g for g in CANONICAL_GEARS if per_gear[g]["task_count"] > 0]
    for g_b in active_gears:
        dominators = [g_a for g_a in active_gears if g_a != g_b and _dominates(per_gear[g_a], per_gear[g_b])]
        per_gear[g_b]["dominated_by"] = dominators
        per_gear[g_b]["pareto_frontier"] = len(dominators) == 0

    # Recommendations
    recommendations: list[dict[str, Any]] = []
    for g in active_gears:
        stats = per_gear[g]
        if stats["pareto_frontier"]:
            recommendations.append(
                {
                    "kind": "frontier_gear",
                    "gear": g,
                    "pass_at_1": stats["pass_at_1"],
                    "avg_cost_usd": stats["avg_cost_usd"],
                    "avg_wall_seconds": stats["avg_wall_seconds"],
                    "reason": "non-dominated on comparable (pass@1, cost, wall_seconds) axes",
                }
            )
        else:
            recommendations.append(
                {
                    "kind": "avoid_dominated_gear",
                    "gear": g,
                    "dominated_by": list(stats["dominated_by"]),
                    "reason": f"dominated by {', '.join(stats['dominated_by'])}",
                }
            )

    for (level, role), gear_map in sorted(lr_stats.items()):
        best_gear: str | None = None
        best_key: tuple[float, float, float] | None = None
        for g in CANONICAL_GEARS:
            if g not in gear_map:
                continue
            b = gear_map[g]
            p_val = (sum(b["pass"]) / len(b["pass"])) if b["pass"] else -1.0
            c_val = (sum(b["cost"]) / len(b["cost"])) if b["cost"] else float("inf")
            w_val = (sum(b["wall"]) / len(b["wall"])) if b["wall"] else float("inf")
            key = (-p_val, c_val, w_val)
            if best_key is None or key < best_key:
                best_key = key
                best_gear = g
        if best_gear is not None:
            b = gear_map[best_gear]
            recommendations.append(
                {
                    "kind": "best_gear_for_role",
                    "level": level,
                    "role": role,
                    "gear": best_gear,
                    "pass_at_1": _mean(b["pass"], digits=4),
                    "avg_cost_usd": _mean(b["cost"], digits=6),
                    "avg_wall_seconds": _mean(b["wall"], digits=4),
                }
            )

    pareto_bandit_summary: dict[str, Any] = {
        "recommended_gear": None,
        "score": 0.0,
        "mixed_reward": 0.0,
        "lambda_t": 0.0,
        "frontier": [],
        "active_arms": [],
        "quorum_debiased_gear": None,
        "sycophancy_alert": False,
    }
    if active_gears:
        suppress_econ = (ops_dir is not None) or (not os.environ.get("FRACTALPUS_OPS_DIR"))
        with suppress_economics_telemetry() if suppress_econ else nullcontext():
            bandit = ParetoBandit(tradeoff_vector=TradeoffVector.balanced())
            for g in active_gears:
                stats = per_gear[g]
                avg_cost = stats["avg_cost_usd"]
                avg_wall = stats["avg_wall_seconds"]
                pass_at_1 = stats["pass_at_1"]
                bandit.register_arm(
                    ArmSpec(
                        arm_id=g,
                        initial_cost_usd=max(0.0, avg_cost or 0.001),
                        initial_latency_ms=max(1.0, (avg_wall or 1.0) * 1000.0),
                    )
                )
                bandit.update(
                    g,
                    direct_reward=pass_at_1 if pass_at_1 is not None else 0.5,
                    cost_usd=avg_cost or 0.0,
                    latency_ms=(avg_wall or 1.0) * 1000.0,
                )
            decision = bandit.select_arm()
            frontier = [p.to_dict() for p in bandit.pareto_frontier()]
            voters = [
                VoterRecord(
                    voter_id=f"gear:{g}",
                    pre_vote=decision.arm_id,
                    pre_confidence=max(
                        0.0,
                        min(
                            1.0,
                            float(per_gear[g]["pass_at_1"])
                            if per_gear[g]["pass_at_1"] is not None
                            else 0.5,
                        ),
                    ),
                    post_vote=decision.arm_id,
                    post_confidence=max(
                        0.0,
                        min(
                            1.0,
                            float(per_gear[g]["pass_at_1"])
                            if per_gear[g]["pass_at_1"] is not None
                            else 0.5,
                        ),
                    ),
                    model_family=g,
                )
                for g in active_gears
            ]
            consensus = debias_communication_graph(voters, use_jev=False)
        pareto_bandit_summary = {
            "recommended_gear": decision.arm_id,
            "score": round(decision.score, 6),
            "mixed_reward": round(decision.mixed_reward, 6),
            "lambda_t": round(decision.lambda_t, 6),
            "frontier": frontier,
            "active_arms": list(active_gears),
            "quorum_debiased_gear": consensus.debiased_winner,
            "sycophancy_alert": consensus.sycophancy_alert,
        }

    has_budget_receipts = (
        budget_summary["committed_reservations"] > 0
        or budget_summary["total_spent_usd"] > 0.0
        or budget_summary["active_reserved_usd"] > 0.0
    )
    cold_start = (
        outcome_rows_total == 0
        and jev_count == 0
        and routing_count == 0
        and not has_budget_receipts
    )
    pre_emit_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    rec_gear = pareto_bandit_summary.get("recommended_gear")

    _emit_pareto_radar_telemetry(
        ops_dir=ops_dir,
        resolved_ops=resolved_ops,
        cold_start=cold_start,
        within_slo=pre_emit_ms < 300.0,
        elapsed_ms=pre_emit_ms,
        rec_gear=rec_gear,
        jev_count=jev_count,
        outcome_rows_total=outcome_rows_total,
    )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    within_slo = elapsed_ms < 300.0
    frontier_gears = [g for g in active_gears if per_gear[g]["pareto_frontier"]]
    dominated_gears = [g for g in active_gears if not per_gear[g]["pareto_frontier"]]

    return {
        "schema": SCHEMA_VERSION,
        "repo_root": str(resolved_root),
        "cold_start": cold_start,
        "elapsed_ms": elapsed_ms,
        "within_300ms_slo": within_slo,
        "frontier_gears": frontier_gears,
        "dominated_gears": dominated_gears,
        "per_gear": per_gear,
        "jev_telemetry": jev_telemetry,
        "budget_summary": budget_summary,
        "shift_efficiency": shift_efficiency,
        "amdahl_concurrency": amdahl_concurrency,
        "routing_summary": routing_summary,
        "pareto_recommendations": recommendations,
        "pareto_bandit": pareto_bandit_summary,
        "sources_read": sources_read,
    }


def _fmt_opt(value: Any, fmt: str = "") -> str:
    if value is None:
        return "-"
    if fmt:
        return format(value, fmt)
    return str(value)


def format_session_banner(report: Mapping[str, Any]) -> str:
    """Render a compact 1-2 line read-only banner suitable for SessionStart."""
    per_gear = report.get("per_gear") or {}
    frontier_gears = [
        g for g in CANONICAL_GEARS if (per_gear.get(g) or {}).get("pareto_frontier")
    ]
    frontier_str = ",".join(frontier_gears) if frontier_gears else "none"

    bandit = report.get("pareto_bandit") or {}
    rec_gear = bandit.get("recommended_gear") or "cold-start"

    jev = report.get("jev_telemetry") or {}
    jev_calls = jev.get("call_count", 0)
    jev_cost = _fmt_opt(jev.get("total_cost_usd"), ".6f")

    amdahl = report.get("amdahl_concurrency") or {}
    amdahl_score = _fmt_opt(amdahl.get("amdahl_efficiency_score"), ".3f")

    return (
        f"Pareto Vitals | rec={rec_gear} | frontier=[{frontier_str}] | "
        f"jev={jev_calls} calls (${jev_cost}) | amdahl={amdahl_score}"
    )


def format_pareto_radar_table(report: Mapping[str, Any]) -> str:
    """Render a compact human-readable table for a Pareto Vitals Radar report."""
    lines: list[str] = []
    lines.append(
        f"Pareto Vitals Radar ({report.get('schema', SCHEMA_VERSION)}) | "
        f"cold_start={report.get('cold_start')} | "
        f"elapsed_ms={report.get('elapsed_ms')} | "
        f"slo_300ms={report.get('within_300ms_slo')}"
    )
    lines.append("-" * 78)
    lines.append(
        f"{'Gear':<11}{'Tasks':>7}{'Pass@1':>9}{'AvgUSD':>12}{'AvgSec':>10}{'AvgTok':>10}  Frontier"
    )
    per_gear = report.get("per_gear") or {}
    for gear in CANONICAL_GEARS:
        row = per_gear.get(gear) or {}
        if row.get("task_count", 0) == 0:
            frontier_str = "-"
        elif row.get("pareto_frontier"):
            frontier_str = "YES"
        else:
            dom = ",".join(row.get("dominated_by") or [])
            frontier_str = f"NO ({dom})"
        lines.append(
            f"{gear:<11}"
            f"{_fmt_opt(row.get('task_count', 0)):>7}"
            f"{_fmt_opt(row.get('pass_at_1'), '.3f'):>9}"
            f"{_fmt_opt(row.get('avg_cost_usd'), '.4f'):>12}"
            f"{_fmt_opt(row.get('avg_wall_seconds'), '.2f'):>10}"
            f"{_fmt_opt(row.get('avg_tokens_per_task'), '.0f'):>10}  "
            f"{frontier_str}"
        )

    jev = report.get("jev_telemetry") or {}
    lines.append("-" * 78)
    lines.append(
        f"Jev ({jev.get('model_id')}): calls={jev.get('call_count', 0)} "
        f"ok={jev.get('ok_count', 0)} err={jev.get('error_count', 0)} "
        f"cache_hit_rate={_fmt_opt(jev.get('cache_hit_rate'), '.3f')} "
        f"p50={_fmt_opt(jev.get('p50_latency_ms'), '.1f')}ms "
        f"p95={_fmt_opt(jev.get('p95_latency_ms'), '.1f')}ms "
        f"cost=${_fmt_opt(jev.get('total_cost_usd'), '.6f')}"
    )

    budget = report.get("budget_summary") or {}
    lines.append(
        f"Budget: db={budget.get('db_present')} "
        f"spent=${_fmt_opt(budget.get('total_spent_usd'), '.4f')} "
        f"committed={budget.get('committed_reservations', 0)} "
        f"reserved=${_fmt_opt(budget.get('active_reserved_usd'), '.4f')} "
        f"caps={budget.get('scope_caps_count', 0)} "
        f"$/merged_pr={_fmt_opt(budget.get('cost_per_merged_pr_usd'), '.4f')}"
    )

    shifts = report.get("shift_efficiency") or {}
    amdahl = report.get("amdahl_concurrency") or {}
    lines.append(
        f"Shifts: total={shifts.get('total_shift_files', 0)} "
        f"inspected={shifts.get('inspected_shifts', 0)} "
        f"rotated={shifts.get('rotated_shifts', 0)} "
        f"rot_rate={_fmt_opt(shifts.get('rotation_rate'), '.3f')} | "
        f"Amdahl: levels={amdahl.get('distinct_levels_observed', 0)} "
        f"max_lanes={amdahl.get('max_observed_parallel_lanes', 0)} "
        f"score={_fmt_opt(amdahl.get('amdahl_efficiency_score'), '.3f')} "
        f"fanout_cap={amdahl.get('fanout_cap')}"
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.vitals.pareto_radar",
        description="Compute empirical Pareto Vitals Radar telemetry (read-only).",
    )
    parser.add_argument("--repo-root", type=str, default=None, help="Repository root directory.")
    parser.add_argument("--ops-dir", type=str, default=None, help="Override .ops directory path.")
    parser.add_argument("--shifts-dir", type=str, default=None, help="Override shifts directory path.")
    parser.add_argument("--json", action="store_true", help="Emit JSON report.")
    args = parser.parse_args(argv)

    report = compute_pareto_radar(
        repo_root=args.repo_root,
        ops_dir=args.ops_dir,
        shifts_dir=args.shifts_dir,
    )
    if args.json:
        sys.stdout.write(json.dumps(report, indent=2, sort_keys=False) + "\n")
    else:
        sys.stdout.write(format_pareto_radar_table(report) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
