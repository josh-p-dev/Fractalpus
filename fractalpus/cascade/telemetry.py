"""Unified 4-system adaptive cascade telemetry reader.

Reads ground-truth telemetry under ``<repo_root>/.ops/`` across:
- ``s0_blood``: local native Blood invocations (deduped capability ledger + dedicated logs)
- ``s1_jev``: hosted ``jev-1.16.0`` API receipts + ``daily_jev`` SQLite scope
- ``s2a_openrouter``: OpenRouter JSONL receipts or ``daily_embedded_llm`` SQLite fallback
- ``s2b_swarm``: ``decision_ledger.jsonl`` + ``org_bus`` SQLite scope

Honesty & safety invariants:
- ``budget_ledger.db`` is opened strictly READ-ONLY via URI ``file:<posix>?mode=ro``.
- Missing directories, missing files, corrupt JSONL lines, or locked/corrupt DBs are handled
  gracefully without crashing or fabricating numbers.
- JSONL receipts and SQLite ledger scopes are never double-counted.
- ``dogfood_run`` mirroring ``daily_jev`` is flagged and never double-counted.
- ``s2b_swarm`` only reports ``cost_metered: True`` when explicit non-null cost fields exist.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fractalpus.budget.ledger import (
    DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
    DEFAULT_DAILY_JEV_SCOPE,
    DEFAULT_DOGFOOD_RUN_SCOPE,
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
)
from fractalpus.effective_work import PROVENANCE_LIVE

CASCADE_SCHEMA_VERSION: str = "cascade_telemetry.v1"
CASCADE_TIERS: tuple[str, ...] = ("s0_blood", "s1_jev", "s2a_openrouter", "s2b_swarm")
VALID_SINCE_WINDOWS: tuple[str, ...] = ("24h", "7d", "all")

_ORG_BUS_SCOPE: str = "org_bus"
_TRACKED_BUDGET_SCOPES: tuple[str, ...] = (
    DEFAULT_DAILY_JEV_SCOPE,
    DEFAULT_DOGFOOD_RUN_SCOPE,
    DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
    _ORG_BUS_SCOPE,
)

_WINDOW_DELTAS: dict[str, timedelta] = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
}

_INVOKED_STATES = frozenset({"invoked", "started", "start", "pending"})
_DEGRADED_STATES = frozenset({"degraded", "fallback", "error", "failed", "timeout"})

_TIMESTAMP_KEYS: tuple[str, ...] = (
    "ts_utc",
    "timestamp_utc",
    "timestamp",
    "ts",
    "completed_utc",
    "completed_at",
    "created_at",
    "generated_at",
    "time_utc",
)

_COST_KEYS: tuple[str, ...] = (
    "realized_spend_usd",
    "cost_usd_est",
    "cost_usd",
    "actual_usd",
    "spend_usd",
    "token_cost_usd",
)

_S2B_COST_KEYS: tuple[str, ...] = (
    "token_cost_usd",
    "actual_usd",
)

_SAVINGS_KEYS: tuple[str, ...] = (
    "cache_savings_usd",
    "cache_saved_usd",
    "savings_usd",
    "saved_usd",
)

_INPUT_TOKEN_KEYS: tuple[str, ...] = (
    "input_tokens",
    "tokens_prompt",
    "prompt_tokens",
    "tokens_in",
)

_OUTPUT_TOKEN_KEYS: tuple[str, ...] = (
    "output_tokens",
    "tokens_completion",
    "completion_tokens",
    "tokens_out",
)

_CACHED_TOKEN_KEYS: tuple[str, ...] = (
    "cached_tokens",
    "cache_read_input_tokens",
    "prompt_tokens_cached",
)

_LATENCY_KEYS: tuple[str, ...] = (
    "latency_ms",
    "duration_ms",
    "elapsed_ms",
    "wall_ms",
    "runtime_ms",
)

_S0_TOKENS_SAVED_KEYS: tuple[str, ...] = (
    "tokens_saved_est",
    "tokens_saved",
    "estimated_tokens_saved",
)

_S0_COST_SAVED_KEYS: tuple[str, ...] = (
    "cost_usd_saved_est",
    "cost_saved_usd",
    "usd_saved",
)

_NESTED_CONTAINERS: tuple[str, ...] = ("usage", "cost", "billing", "detail", "details", "metadata")
_TS_NESTED_CONTAINERS: tuple[str, ...] = ("meta", "metadata", "detail", "details")


def _resolve_ops_dir(root: Path) -> Path:
    """Prefer ``<root>/.ops`` if present so isolated fixtures stay local.

    Only fall back to ``config_loader.resolve_ops_root`` for linked git
    worktrees (where ``<root>/.git`` is a file pointing at the primary repo)
    so unrelated parent directories never leak into empty-repo callers or tests.
    """
    local_ops = root / ".ops"
    if local_ops.is_dir():
        return local_ops
    if (root / ".git").is_file():
        try:
            from fractalpus.config_loader import resolve_ops_root

            resolved = resolve_ops_root(root)
            if isinstance(resolved, Path) and resolved.is_dir():
                return resolved
        except (ImportError, OSError, RuntimeError, ValueError):
            return local_ops
    return local_ops


def _utc_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def validate_cascade_tier(tier: str) -> str:
    """Validate that ``tier`` is a supported cascade tier identifier (fail-closed)."""
    if not isinstance(tier, str) or tier not in CASCADE_TIERS:
        raise ValueError(
            f"Unsupported cascade tier: {tier!r}. Expected one of {CASCADE_TIERS}."
        )
    return tier


def _parse_cutoff(since: str, ref_now: datetime) -> datetime | None:
    if not isinstance(since, str) or since not in VALID_SINCE_WINDOWS:
        raise ValueError(
            f"Unsupported since window: {since!r}. Expected one of {VALID_SINCE_WINDOWS}."
        )
    if since == "all":
        return None
    return ref_now - _WINDOW_DELTAS[since]


def _parse_timestamp(value: Any) -> datetime | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        if not math.isfinite(num) or num <= 0:
            return None
        if num >= 1e12:
            num /= 1000.0
        try:
            return datetime.fromtimestamp(num, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    return None


def _extract_timestamp(record: Mapping[str, Any]) -> datetime | None:
    for key in _TIMESTAMP_KEYS:
        if key in record:
            ts = _parse_timestamp(record.get(key))
            if ts is not None:
                return ts
    for nested_key in _TS_NESTED_CONTAINERS:
        nested = record.get(nested_key)
        if isinstance(nested, Mapping):
            for key in _TIMESTAMP_KEYS:
                if key in nested:
                    ts = _parse_timestamp(nested.get(key))
                    if ts is not None:
                        return ts
    return None


def _in_window(record: Mapping[str, Any], cutoff: datetime | None) -> bool:
    if cutoff is None:
        return True
    ts = _extract_timestamp(record)
    if ts is None:
        return False
    return ts >= cutoff


def _safe_optional_nonneg_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) and num >= 0.0 else None
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            num = float(cleaned)
        except ValueError:
            return None
        return num if math.isfinite(num) and num >= 0.0 else None
    return None


def _safe_nonneg_float(value: Any) -> float:
    parsed = _safe_optional_nonneg_float(value)
    return 0.0 if parsed is None else parsed


def _safe_nonneg_int(value: Any) -> int:
    parsed = _safe_optional_nonneg_float(value)
    return 0 if parsed is None else int(parsed)


def _extract_first_optional_amount(
    record: Mapping[str, Any],
    keys: tuple[str, ...],
) -> float | None:
    for key in keys:
        if key in record and record.get(key) is not None:
            parsed = _safe_optional_nonneg_float(record.get(key))
            if parsed is not None:
                return parsed
    for nested_key in _NESTED_CONTAINERS:
        nested = record.get(nested_key)
        if isinstance(nested, Mapping):
            for key in keys:
                if key in nested and nested.get(key) is not None:
                    parsed = _safe_optional_nonneg_float(nested.get(key))
                    if parsed is not None:
                        return parsed
    return None


def _extract_first_amount(record: Mapping[str, Any], keys: tuple[str, ...]) -> float:
    parsed = _extract_first_optional_amount(record, keys)
    return 0.0 if parsed is None else parsed


def _extract_first_int(record: Mapping[str, Any], keys: tuple[str, ...]) -> int:
    parsed = _extract_first_optional_amount(record, keys)
    return 0 if parsed is None else int(parsed)


def _extract_latency_ms(record: Mapping[str, Any]) -> float | None:
    val = _extract_first_optional_amount(record, _LATENCY_KEYS)
    if val is not None:
        return val
    # Support seconds-based duration fields as fallback.
    sec = _extract_first_optional_amount(record, ("duration_s", "latency_s", "elapsed_s"))
    if sec is not None:
        return sec * 1000.0
    return None


def _summarize_latencies(values: list[float]) -> dict[str, Any]:
    filtered = [
        float(v)
        for v in values
        if isinstance(v, (int, float))
        and not isinstance(v, bool)
        and math.isfinite(float(v))
        and float(v) >= 0.0
    ]
    count = len(filtered)
    if count == 0:
        return {"count": 0, "total": 0.0, "avg": 0.0, "p50": 0.0, "p95": 0.0}
    ordered = sorted(filtered)
    total = sum(ordered)
    p50_idx = min(count - 1, max(0, math.ceil(0.50 * count) - 1))
    p95_idx = min(count - 1, max(0, math.ceil(0.95 * count) - 1))
    return {
        "count": count,
        "total": round(total, 3),
        "avg": round(total / count, 3),
        "p50": round(ordered[p50_idx], 3),
        "p95": round(ordered[p95_idx], 3),
    }


def _is_cache_hit(record: Mapping[str, Any]) -> bool:
    if record.get("cache_hit") is True:
        return True
    for key in _CACHED_TOKEN_KEYS:
        if _safe_nonneg_float(record.get(key)) > 0.0:
            return True
    for nested_key in _NESTED_CONTAINERS:
        nested = record.get(nested_key)
        if isinstance(nested, Mapping):
            if nested.get("cache_hit") is True:
                return True
            for key in _CACHED_TOKEN_KEYS:
                if _safe_nonneg_float(nested.get(key)) > 0.0:
                    return True
    return _extract_first_amount(record, _SAVINGS_KEYS) > 0.0


def _is_paired_invoked_event(record: Mapping[str, Any]) -> bool:
    state = str(record.get("state") or record.get("stage") or "").strip().lower()
    return state in _INVOKED_STATES


def _is_degraded_event(record: Mapping[str, Any]) -> bool:
    if record.get("degraded") is True:
        return True
    state = str(
        record.get("status") or record.get("state") or record.get("stage") or ""
    ).strip().lower()
    if state in _DEGRADED_STATES:
        return True
    detail = record.get("detail")
    if isinstance(detail, Mapping):
        if detail.get("degraded") is True or detail.get("fallback") is True:
            return True
        if str(detail.get("status") or "").strip().lower() in _DEGRADED_STATES:
            return True
    return False


def _classify_capability_ledger_row(record: Mapping[str, Any]) -> str | None:
    kind = str(record.get("kind") or "").strip().lower()
    cap_id = str(record.get("capability_id") or "").strip().lower()
    if kind == "native_blood" or cap_id.startswith(("native_blood.", "blood.")):
        return "s0_blood"
    if kind in {"smartscript", "smartscripts"} or cap_id.startswith("smartscript"):
        return "smartscript"
    return None


def _is_openrouter_row(record: Mapping[str, Any], *, from_openrouter_file: bool) -> bool:
    if from_openrouter_file:
        return True
    provider = str(record.get("provider") or "").strip().lower()
    model = str(
        record.get("model") or record.get("answered_model") or record.get("requested_model") or ""
    ).strip().lower()
    source = str(record.get("source") or record.get("caller_scope") or "").strip().lower()
    endpoint = str(record.get("endpoint_url") or record.get("endpoint") or "").strip().lower()
    event = str(record.get("event") or "").strip().lower()
    if (
        "openrouter" in provider
        or "openrouter" in endpoint
        or "openrouter" in source
        or "openrouter" in event
    ):
        return True
    return bool(
        model.startswith(("deepseek/", "openai/", "anthropic/", "google/", "meta-llama/", "qwen/"))
        and any(
            k in record
            for k in (*_COST_KEYS, *_SAVINGS_KEYS, "cache_hit", "tokens_prompt", "input_tokens")
        )
    )


def _rel_label(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _iter_jsonl_records(path: Path) -> Iterable[dict[str, Any]]:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    yield obj
    except OSError:
        return


def _iter_json_records(path: Path) -> Iterable[dict[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return
    if not raw:
        return
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return
    if isinstance(obj, dict):
        yield obj
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, dict):
                yield item


def _iter_records_from_file(path: Path) -> Iterable[dict[str, Any]]:
    suffix = path.suffix.lower()
    if suffix == ".jsonl":
        yield from _iter_jsonl_records(path)
    elif suffix == ".json":
        yield from _iter_json_records(path)


def _discover_files(
    ops_dir: Path,
    direct_rels: tuple[str, ...],
    globs: tuple[str, ...],
) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()
    for rel in direct_rels:
        candidate = ops_dir / rel
        if candidate.is_file():
            resolved = candidate.resolve()
            if resolved not in seen:
                seen.add(resolved)
                found.append(candidate)
    for pattern in globs:
        try:
            matches = sorted(ops_dir.glob(pattern))
        except OSError:
            continue
        for candidate in matches:
            if candidate.is_file():
                resolved = candidate.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    found.append(candidate)
    return found


def _empty_scope_summary(scope_key: str) -> dict[str, Any]:
    return {
        "observed": False,
        "scope_key": scope_key,
        "committed_count": 0,
        "expired_count": 0,
        "rolled_back_count": 0,
        "actual_usd": 0.0,
    }


def _read_budget_ledger_readonly(
    db_path: Path,
    cutoff: datetime | None,
) -> tuple[bool, dict[str, dict[str, Any]], str | None]:
    """Open ``budget_ledger.db`` strictly read-only and aggregate tracked scopes."""
    scopes: dict[str, dict[str, Any]] = {
        key: _empty_scope_summary(key) for key in _TRACKED_BUDGET_SCOPES
    }
    if not db_path.is_file():
        return False, scopes, None

    try:
        resolved = db_path.resolve()
    except OSError as exc:
        return False, scopes, f"{type(exc).__name__}: {exc}"

    encoded_path = quote(resolved.as_posix(), safe="/:")
    uri = f"file:{encoded_path}?mode=ro"
    cutoff_ts = cutoff.timestamp() if cutoff is not None else None

    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
            conn.row_factory = sqlite3.Row
            placeholders = ",".join("?" for _ in _TRACKED_BUDGET_SCOPES)
            rows = conn.execute(
                f"""
                SELECT scope_key, state, actual_usd, created_at, committed_at,
                       expired_at, rolled_back_at
                FROM reservations
                WHERE scope_key IN ({placeholders})
                """,
                _TRACKED_BUDGET_SCOPES,
            ).fetchall()
    except (sqlite3.Error, OSError, ValueError) as exc:
        return False, scopes, f"{type(exc).__name__}: {exc}"

    for row in rows:
        scope_key = str(row["scope_key"])
        bucket = scopes.get(scope_key)
        if bucket is None:
            continue
        state = str(row["state"] or "").upper()
        if cutoff_ts is not None:
            if state == "COMMITTED":
                raw_ts = row["committed_at"] if row["committed_at"] is not None else row["created_at"]
            elif state == "EXPIRED":
                raw_ts = row["expired_at"] if row["expired_at"] is not None else row["created_at"]
            elif state == "ROLLED_BACK":
                raw_ts = (
                    row["rolled_back_at"]
                    if row["rolled_back_at"] is not None
                    else row["created_at"]
                )
            else:
                raw_ts = row["created_at"]
            parsed_ts = _parse_timestamp(raw_ts)
            if parsed_ts is None or parsed_ts.timestamp() < cutoff_ts:
                continue

        if state == "COMMITTED":
            bucket["committed_count"] += 1
            bucket["actual_usd"] += _safe_nonneg_float(row["actual_usd"])
            bucket["observed"] = True
        elif state == "EXPIRED":
            bucket["expired_count"] += 1
            bucket["observed"] = True
        elif state == "ROLLED_BACK":
            bucket["rolled_back_count"] += 1
            bucket["observed"] = True

    for bucket in scopes.values():
        bucket["actual_usd"] = round(float(bucket["actual_usd"]), 8)

    return True, scopes, None


def compute_pareto_frontier(points: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compute the Pareto frontier over ``(cost_usd, latency_ms, quality_score)``.

    Objectives:
    - ``cost_usd``: minimize
    - ``latency_ms``: minimize
    - ``quality_score``: maximize

    Point A dominates point B iff ``A.cost_usd <= B.cost_usd``,
    ``A.latency_ms <= B.latency_ms``, and ``A.quality_score >= B.quality_score``
    with at least one strict inequality.
    """
    normalized: list[dict[str, Any]] = []
    for raw in points:
        if not isinstance(raw, Mapping):
            continue
        entry = dict(raw)
        entry["cost_usd"] = _safe_nonneg_float(raw.get("cost_usd"))
        entry["latency_ms"] = _safe_nonneg_float(raw.get("latency_ms"))
        entry["quality_score"] = _safe_nonneg_float(raw.get("quality_score"))
        normalized.append(entry)

    frontier: list[dict[str, Any]] = []
    dominated: list[dict[str, Any]] = []

    for i, candidate in enumerate(normalized):
        c_cost = candidate["cost_usd"]
        c_lat = candidate["latency_ms"]
        c_qual = candidate["quality_score"]
        is_dominated = False
        for j, other in enumerate(normalized):
            if i == j:
                continue
            o_cost = other["cost_usd"]
            o_lat = other["latency_ms"]
            o_qual = other["quality_score"]
            if (
                o_cost <= c_cost
                and o_lat <= c_lat
                and o_qual >= c_qual
                and (o_cost < c_cost or o_lat < c_lat or o_qual > c_qual)
            ):
                is_dominated = True
                break
        candidate["pareto_optimal"] = not is_dominated
        if is_dominated:
            dominated.append(candidate)
        else:
            frontier.append(candidate)

    return {
        "frontier": frontier,
        "dominated": dominated,
        "total_points": len(normalized),
        "frontier_count": len(frontier),
        "dominated_count": len(dominated),
    }


def summarize_verifiable_savings(
    repo_root: Path | str | None = None,
    *,
    since: str = "all",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Summarize verifiable savings receipts from ``.ops/routing_ledger.jsonl``."""
    ref_now = _utc_now(now)
    cutoff = _parse_cutoff(since, ref_now)
    root = Path(repo_root).expanduser().resolve() if repo_root is not None else Path.cwd().resolve()
    ops_dir = _resolve_ops_dir(root)
    routing_ledger = ops_dir / "routing_ledger.jsonl"

    total_requests = 0
    cache_hits = 0
    realized_spend_usd = 0.0
    frontier_baseline_usd = 0.0
    arbitrage_saved_usd = 0.0
    fallback_429_count = 0

    tier_acc: dict[str, dict[str, Any]] = {}

    if routing_ledger.is_file():
        for rec in _iter_jsonl_records(routing_ledger):
            if not _in_window(rec, cutoff):
                continue
            total_requests += 1
            if _is_cache_hit(rec):
                cache_hits += 1

            cost = _extract_first_amount(rec, _COST_KEYS)
            baseline = _extract_first_amount(
                rec,
                (
                    "frontier_baseline_usd",
                    "baseline_cost_usd",
                    "baseline_usd",
                    "frontier_cost_usd",
                ),
            )
            explicit_arb = _extract_first_optional_amount(
                rec,
                ("arbitrage_saved_usd", "arbitrage_savings_usd"),
            )
            if explicit_arb is not None:
                arb_saved = explicit_arb
            elif baseline > cost:
                arb_saved = baseline - cost
            else:
                arb_saved = 0.0

            is_fallback = (
                rec.get("rate_limited_429") is True or rec.get("fallback_used") is True
            )
            if is_fallback:
                fallback_429_count += 1

            realized_spend_usd += cost
            frontier_baseline_usd += baseline
            arbitrage_saved_usd += arb_saved

            tier_key = (
                str(
                    rec.get("model")
                    or rec.get("answered_model")
                    or rec.get("tier")
                    or rec.get("route")
                    or rec.get("source")
                    or "unknown"
                ).strip()
                or "unknown"
            )
            bucket = tier_acc.setdefault(
                tier_key,
                {
                    "calls": 0,
                    "cost_sum": 0.0,
                    "latency_sum": 0.0,
                    "latency_count": 0,
                    "quality_sum": 0.0,
                    "quality_count": 0,
                    "arbitrage_saved_usd": 0.0,
                    "fallback_count": 0,
                },
            )
            bucket["calls"] += 1
            bucket["cost_sum"] += cost
            bucket["arbitrage_saved_usd"] += arb_saved
            if is_fallback:
                bucket["fallback_count"] += 1

            lat = _extract_latency_ms(rec)
            if lat is not None:
                bucket["latency_sum"] += lat
                bucket["latency_count"] += 1

            qual = _extract_first_optional_amount(rec, ("quality_score", "quality", "score"))
            if qual is not None:
                bucket["quality_sum"] += qual
                bucket["quality_count"] += 1

    by_tier: dict[str, dict[str, Any]] = {}
    for key, bucket in tier_acc.items():
        calls = int(bucket["calls"])
        lat_count = int(bucket["latency_count"])
        qual_count = int(bucket["quality_count"])
        by_tier[key] = {
            "calls": calls,
            "avg_cost_usd": round(bucket["cost_sum"] / calls, 8) if calls > 0 else 0.0,
            "avg_latency_ms": (
                round(bucket["latency_sum"] / lat_count, 3) if lat_count > 0 else 0.0
            ),
            "avg_quality_score": (
                round(bucket["quality_sum"] / qual_count, 6) if qual_count > 0 else 0.0
            ),
            "realized_spend_usd": round(bucket["cost_sum"], 8),
            "arbitrage_saved_usd": round(bucket["arbitrage_saved_usd"], 8),
            "fallback_count": int(bucket["fallback_count"]),
        }

    cache_hit_rate = (
        round(min(1.0, cache_hits / total_requests), 6) if total_requests > 0 else 0.0
    )

    return {
        "observed": total_requests > 0,
        "total_requests": total_requests,
        "cache_hits": cache_hits,
        "cache_hit_rate": cache_hit_rate,
        "realized_spend_usd": round(realized_spend_usd, 8),
        "frontier_baseline_usd": round(frontier_baseline_usd, 8),
        "arbitrage_saved_usd": round(arbitrage_saved_usd, 8),
        "429_fallback_count": fallback_429_count,
        "by_tier": dict(sorted(by_tier.items())),
    }


def collect_cascade_telemetry(
    repo_root: Path | str | None = None,
    *,
    since: str = "all",
    now: datetime | None = None,
    jev_chain: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Collect unified 4-system cascade telemetry from ``<repo_root>/.ops/``."""
    ref_now = _utc_now(now)
    cutoff = _parse_cutoff(since, ref_now)
    root = Path(repo_root).expanduser().resolve() if repo_root is not None else Path.cwd().resolve()
    ops_dir = _resolve_ops_dir(root)

    # Trackers for each tier
    s0_calls = 0
    s0_degraded_calls = 0
    s0_smartscript_calls = 0
    s0_tokens_saved_est = 0
    s0_cost_usd_saved_est = 0.0
    s0_latencies: list[float] = []
    s0_files: list[str] = []
    s0_files_seen: set[str] = set()

    s1_calls = 0
    s1_input_tokens = 0
    s1_output_tokens = 0
    s1_cached_tokens = 0
    s1_cache_hits = 0
    s1_spend_usd = 0.0
    s1_cache_savings_usd = 0.0
    s1_latencies: list[float] = []
    s1_files: list[str] = []
    s1_files_seen: set[str] = set()
    s1_seen_call_ids: set[str] = set()

    s2a_jsonl_calls = 0
    s2a_input_tokens = 0
    s2a_output_tokens = 0
    s2a_cached_tokens = 0
    s2a_cache_hits = 0
    s2a_jsonl_spend_usd = 0.0
    s2a_cache_savings_usd = 0.0
    s2a_latencies: list[float] = []
    s2a_files: list[str] = []
    s2a_files_seen: set[str] = set()

    s2b_decision_events = 0
    s2b_input_tokens = 0
    s2b_output_tokens = 0
    s2b_realized_spend_usd = 0.0
    s2b_saw_explicit_cost = False
    s2b_latencies: list[float] = []
    s2b_files: list[str] = []
    s2b_files_seen: set[str] = set()

    routing_total = 0
    routing_offline = 0
    routing_jev = 0
    routing_llm = 0
    routing_bytes_saved_verified = 0

    double_counting_prevented: list[str] = []

    def _mark(target_list: list[str], target_seen: set[str], path: Path) -> None:
        label = _rel_label(path, root)
        if label not in target_seen:
            target_seen.add(label)
            target_list.append(label)

    # Read-only budget_ledger.db inspection
    budget_db_path = ops_dir / "budget_ledger.db"
    db_observed, db_scopes, db_error = _read_budget_ledger_readonly(budget_db_path, cutoff)
    budget_db_label = _rel_label(budget_db_path, root)

    if ops_dir.is_dir():
        # 1. S0 Blood & SmartScript sub-component from rotated + live capability ledgers
        cap_seen_event_ids: set[str] = set()
        for cap_name in ("capability_ledger.prev.jsonl", "capability_ledger.jsonl"):
            cap_path = ops_dir / cap_name
            if not cap_path.is_file():
                continue
            for rec in _iter_jsonl_records(cap_path):
                ev_id = rec.get("event_id")
                if isinstance(ev_id, str) and ev_id:
                    if ev_id in cap_seen_event_ids:
                        continue
                    cap_seen_event_ids.add(ev_id)
                target = _classify_capability_ledger_row(rec)
                if target is None:
                    continue
                _mark(s0_files, s0_files_seen, cap_path)
                if _is_paired_invoked_event(rec):
                    continue
                if not _in_window(rec, cutoff):
                    continue
                if target == "smartscript":
                    s0_smartscript_calls += 1
                    continue
                s0_calls += 1
                if _is_degraded_event(rec):
                    s0_degraded_calls += 1
                s0_tokens_saved_est += _extract_first_int(rec, _S0_TOKENS_SAVED_KEYS)
                s0_cost_usd_saved_est += _extract_first_amount(rec, _S0_COST_SAVED_KEYS)
                lat = _extract_latency_ms(rec)
                if lat is not None:
                    s0_latencies.append(lat)

        # Dedicated Blood S0 logs
        blood_files = _discover_files(
            ops_dir,
            direct_rels=(),
            globs=(
                "blood/*.jsonl",
                "blood/*.json",
                "telemetry/blood*.jsonl",
                "telemetry/blood*.json",
            ),
        )
        for path in blood_files:
            _mark(s0_files, s0_files_seen, path)
            for rec in _iter_records_from_file(path):
                if _is_paired_invoked_event(rec):
                    continue
                if not _in_window(rec, cutoff):
                    continue
                s0_calls += 1
                if _is_degraded_event(rec):
                    s0_degraded_calls += 1
                s0_tokens_saved_est += _extract_first_int(rec, _S0_TOKENS_SAVED_KEYS)
                s0_cost_usd_saved_est += _extract_first_amount(rec, _S0_COST_SAVED_KEYS)
                lat = _extract_latency_ms(rec)
                if lat is not None:
                    s0_latencies.append(lat)

        # 2. S1 Hosted Jev receipts (deduped by call_id when present)
        jev_files = _discover_files(
            ops_dir,
            direct_rels=("jev_receipts.jsonl",),
            globs=(
                "jev/*.jsonl",
                "jev/*.json",
                "telemetry/jev*.jsonl",
                "telemetry/jev*.json",
            ),
        )
        for path in jev_files:
            _mark(s1_files, s1_files_seen, path)
            for rec in _iter_records_from_file(path):
                call_id = rec.get("call_id")
                if isinstance(call_id, str) and call_id:
                    if call_id in s1_seen_call_ids:
                        continue
                    s1_seen_call_ids.add(call_id)
                if not _in_window(rec, cutoff):
                    continue
                s1_calls += 1
                s1_input_tokens += _extract_first_int(rec, _INPUT_TOKEN_KEYS)
                s1_output_tokens += _extract_first_int(rec, _OUTPUT_TOKEN_KEYS)
                s1_cached_tokens += _extract_first_int(rec, _CACHED_TOKEN_KEYS)
                if _is_cache_hit(rec):
                    s1_cache_hits += 1
                s1_spend_usd += _extract_first_amount(rec, _COST_KEYS)
                s1_cache_savings_usd += _extract_first_amount(rec, _SAVINGS_KEYS)
                lat = _extract_latency_ms(rec)
                if lat is not None:
                    s1_latencies.append(lat)

        # 3. S2a OpenRouter dedicated logs
        openrouter_files = _discover_files(
            ops_dir,
            direct_rels=(),
            globs=(
                "openrouter/*.jsonl",
                "openrouter/*.json",
                "telemetry/openrouter*.jsonl",
                "telemetry/openrouter*.json",
            ),
        )
        for path in openrouter_files:
            _mark(s2a_files, s2a_files_seen, path)
            for rec in _iter_records_from_file(path):
                if not _in_window(rec, cutoff):
                    continue
                if _is_openrouter_row(rec, from_openrouter_file=True):
                    s2a_jsonl_calls += 1
                    s2a_input_tokens += _extract_first_int(rec, _INPUT_TOKEN_KEYS)
                    s2a_output_tokens += _extract_first_int(rec, _OUTPUT_TOKEN_KEYS)
                    s2a_cached_tokens += _extract_first_int(rec, _CACHED_TOKEN_KEYS)
                    if _is_cache_hit(rec):
                        s2a_cache_hits += 1
                    s2a_jsonl_spend_usd += _extract_first_amount(rec, _COST_KEYS)
                    s2a_cache_savings_usd += _extract_first_amount(rec, _SAVINGS_KEYS)
                    lat = _extract_latency_ms(rec)
                    if lat is not None:
                        s2a_latencies.append(lat)

        # Shared routing_ledger.jsonl: routing summary + OpenRouter S2a rows
        routing_ledger = ops_dir / "routing_ledger.jsonl"
        if routing_ledger.is_file():
            for rec in _iter_jsonl_records(routing_ledger):
                if not _in_window(rec, cutoff):
                    continue
                routing_total += 1
                route_hint = " ".join(
                    str(rec.get(k) or "").strip().lower()
                    for k in (
                        "source",
                        "route",
                        "mode",
                        "tier",
                        "backend",
                        "engine",
                        "provider",
                        "decision",
                    )
                )
                is_offline = (
                    rec.get("offline_deterministic") is True
                    or "offline" in route_hint
                    or "deterministic" in route_hint
                    or "smartscript" in route_hint
                    or "blood" in route_hint
                )
                is_jev = (
                    rec.get("jev_used") is True
                    or _safe_nonneg_int(rec.get("jev_calls")) > 0
                    or "jev" in route_hint
                )
                is_llm = (
                    rec.get("llm_used") is True
                    or rec.get("used_llm") is True
                    or "openrouter" in route_hint
                    or "llm" in route_hint
                    or "s2" in route_hint
                )
                if is_offline:
                    routing_offline += 1
                if is_jev:
                    routing_jev += 1
                if is_llm:
                    routing_llm += 1
                routing_bytes_saved_verified += _extract_first_int(
                    rec, ("bytes_saved_verified", "verified_bytes_saved", "bytes_saved")
                )

                if _is_openrouter_row(rec, from_openrouter_file=False):
                    _mark(s2a_files, s2a_files_seen, routing_ledger)
                    s2a_jsonl_calls += 1
                    s2a_input_tokens += _extract_first_int(rec, _INPUT_TOKEN_KEYS)
                    s2a_output_tokens += _extract_first_int(rec, _OUTPUT_TOKEN_KEYS)
                    s2a_cached_tokens += _extract_first_int(rec, _CACHED_TOKEN_KEYS)
                    if _is_cache_hit(rec):
                        s2a_cache_hits += 1
                    s2a_jsonl_spend_usd += _extract_first_amount(rec, _COST_KEYS)
                    s2a_cache_savings_usd += _extract_first_amount(rec, _SAVINGS_KEYS)
                    lat = _extract_latency_ms(rec)
                    if lat is not None:
                        s2a_latencies.append(lat)

        # 4. S2b Swarm decision_ledger.jsonl
        decision_ledger = ops_dir / "decision_ledger.jsonl"
        if decision_ledger.is_file():
            _mark(s2b_files, s2b_files_seen, decision_ledger)
            for rec in _iter_jsonl_records(decision_ledger):
                if not _in_window(rec, cutoff):
                    continue
                s2b_decision_events += 1
                s2b_input_tokens += _extract_first_int(rec, _INPUT_TOKEN_KEYS)
                s2b_output_tokens += _extract_first_int(rec, _OUTPUT_TOKEN_KEYS)
                explicit_cost = _extract_first_optional_amount(rec, _S2B_COST_KEYS)
                if explicit_cost is not None:
                    s2b_saw_explicit_cost = True
                    s2b_realized_spend_usd += explicit_cost
                lat = _extract_latency_ms(rec)
                if lat is not None:
                    s2b_latencies.append(lat)

    # Extract SQLite scope aggregates
    daily_jev = db_scopes[DEFAULT_DAILY_JEV_SCOPE]
    dogfood_run = db_scopes[DEFAULT_DOGFOOD_RUN_SCOPE]
    daily_embedded = db_scopes[DEFAULT_DAILY_EMBEDDED_LLM_SCOPE]
    org_bus = db_scopes[_ORG_BUS_SCOPE]

    if db_observed and daily_jev["observed"]:
        _mark(s1_files, s1_files_seen, budget_db_path)

    # S2a anti-double-counting: prefer JSONL receipts; fall back to daily_embedded_llm DB scope
    s2a_ledger_calls = int(daily_embedded["committed_count"])
    s2a_ledger_spend_usd = round(float(daily_embedded["actual_usd"]), 8)
    s2a_jsonl_spend_rounded = round(s2a_jsonl_spend_usd, 8)
    if s2a_jsonl_calls > 0 or s2a_jsonl_spend_rounded > 0.0:
        s2a_spend_source = "jsonl_receipts"
        s2a_calls = s2a_jsonl_calls
        s2a_realized_spend_usd = s2a_jsonl_spend_rounded
        s2a_cost_metered = True
        s2a_cost_status = "metered_jsonl_receipts"
        if s2a_ledger_calls > 0 or s2a_ledger_spend_usd > 0.0:
            double_counting_prevented.append("s2a_openrouter:jsonl_vs_daily_embedded_llm")
    elif s2a_ledger_calls > 0 or s2a_ledger_spend_usd > 0.0:
        s2a_spend_source = "budget_ledger_db"
        s2a_calls = s2a_ledger_calls
        s2a_realized_spend_usd = s2a_ledger_spend_usd
        s2a_cost_metered = True
        s2a_cost_status = "metered_budget_ledger"
        _mark(s2a_files, s2a_files_seen, budget_db_path)
    else:
        s2a_spend_source = "none"
        s2a_calls = 0
        s2a_realized_spend_usd = 0.0
        s2a_cost_metered = False
        s2a_cost_status = "unobserved"

    # S2b org_bus scope + decision_ledger.jsonl
    bus_committed = int(org_bus["committed_count"])
    bus_expired = int(org_bus["expired_count"])
    bus_rolled_back = int(org_bus["rolled_back_count"])
    bus_actual_usd = float(org_bus["actual_usd"])
    if db_observed and org_bus["observed"]:
        _mark(s2b_files, s2b_files_seen, budget_db_path)
        if bus_actual_usd > 0.0:
            s2b_saw_explicit_cost = True
            s2b_realized_spend_usd += bus_actual_usd

    s2b_calls = s2b_decision_events + bus_committed
    s2b_observed = s2b_calls > 0 or bus_expired > 0 or bus_rolled_back > 0
    s2b_realized_spend_rounded = round(s2b_realized_spend_usd, 8)
    s2b_cost_metered = s2b_saw_explicit_cost or s2b_realized_spend_rounded > 0.0
    if s2b_cost_metered:
        s2b_cost_status = "metered"
    elif s2b_observed:
        s2b_cost_status = "unmetered_counts_only"
    else:
        s2b_cost_status = "unobserved"

    # Reconciliation
    s1_spend_rounded = round(s1_spend_usd, 8)
    daily_jev_usd = float(daily_jev["actual_usd"])
    daily_jev_calls = int(daily_jev["committed_count"])
    dogfood_calls = int(dogfood_run["committed_count"])
    dogfood_usd = float(dogfood_run["actual_usd"])

    if db_observed:
        jev_usd_delta: float | None = round(s1_spend_rounded - daily_jev_usd, 8)
        jev_call_delta: int | None = s1_calls - daily_jev_calls
    else:
        jev_usd_delta = None
        jev_call_delta = None

    dogfood_mirrors_daily_jev = bool(
        db_observed
        and dogfood_run["observed"]
        and (dogfood_calls > 0 or dogfood_usd > 0.0)
        and dogfood_calls == daily_jev_calls
        and abs(dogfood_usd - daily_jev_usd) <= 1e-9
    )
    if dogfood_mirrors_daily_jev:
        double_counting_prevented.append("s1_jev:dogfood_run_mirrors_daily_jev")

    # Assemble tiers
    s1_cache_hit_rate = round(min(1.0, s1_cache_hits / s1_calls), 6) if s1_calls > 0 else 0.0
    s2a_cache_hit_rate = (
        round(min(1.0, s2a_cache_hits / s2a_jsonl_calls), 6) if s2a_jsonl_calls > 0 else 0.0
    )

    tiers: dict[str, dict[str, Any]] = {
        "s0_blood": {
            "observed": s0_calls > 0,
            "calls": s0_calls,
            "degraded_calls": s0_degraded_calls,
            "smartscript_calls": s0_smartscript_calls,
            "realized_spend_usd": 0.0,
            "cost_metered": True,
            "cost_status": "local_zero_cost",
            "execution_mode": "local_native",
            "hosted": False,
            "latency_ms": _summarize_latencies(s0_latencies),
            "tokens_saved_est": s0_tokens_saved_est,
            "cost_usd_saved_est": round(s0_cost_usd_saved_est, 8),
            "provenance": PROVENANCE_LIVE,
            "files_scanned": s0_files,
        },
        "s1_jev": {
            "observed": s1_calls > 0,
            "model": HOSTED_JEV_MODEL_ID,
            "endpoint": HOSTED_JEV_ENDPOINT,
            "execution_mode": "hosted_api",
            "hosted": True,
            "calls": s1_calls,
            "input_tokens": s1_input_tokens,
            "output_tokens": s1_output_tokens,
            "cached_tokens": s1_cached_tokens,
            "cache_hits": s1_cache_hits,
            "cache_hit_rate": s1_cache_hit_rate,
            "realized_spend_usd": s1_spend_rounded,
            "cache_savings_usd": round(s1_cache_savings_usd, 8),
            "cost_metered": True,
            "cost_status": "metered_hosted_api",
            "latency_ms": _summarize_latencies(s1_latencies),
            "hash_chain": dict(jev_chain or {}),
            "budget_ledger": dict(daily_jev),
            "provenance": PROVENANCE_LIVE,
            "files_scanned": s1_files,
        },
        "s2a_openrouter": {
            "observed": s2a_calls > 0 or s2a_realized_spend_usd > 0.0,
            "model": OPENROUTER_DEEPSEEK_V41_1214_MODEL,
            "execution_mode": "hosted_api",
            "hosted": True,
            "calls": s2a_calls,
            "spend_source": s2a_spend_source,
            "cost_status": s2a_cost_status,
            "cost_metered": s2a_cost_metered,
            "realized_spend_usd": s2a_realized_spend_usd,
            "jsonl_calls": s2a_jsonl_calls,
            "ledger_committed_calls": s2a_ledger_calls,
            "jsonl_spend_usd": s2a_jsonl_spend_rounded,
            "ledger_spend_usd": s2a_ledger_spend_usd,
            "input_tokens": s2a_input_tokens,
            "output_tokens": s2a_output_tokens,
            "cached_tokens": s2a_cached_tokens,
            "cache_hits": s2a_cache_hits,
            "cache_hit_rate": s2a_cache_hit_rate,
            "cache_savings_usd": round(s2a_cache_savings_usd, 8),
            "latency_ms": _summarize_latencies(s2a_latencies),
            "provenance": PROVENANCE_LIVE,
            "files_scanned": s2a_files,
        },
        "s2b_swarm": {
            "observed": s2b_observed,
            "execution_mode": "agentic_swarm",
            "hosted": True,
            "calls": s2b_calls,
            "decision_ledger_events": s2b_decision_events,
            "bus_committed": bus_committed,
            "bus_expired": bus_expired,
            "bus_rolled_back": bus_rolled_back,
            "input_tokens": s2b_input_tokens,
            "output_tokens": s2b_output_tokens,
            "realized_spend_usd": s2b_realized_spend_rounded,
            "cost_metered": s2b_cost_metered,
            "cost_status": s2b_cost_status,
            "latency_ms": _summarize_latencies(s2b_latencies),
            "provenance": PROVENANCE_LIVE,
            "files_scanned": s2b_files,
        },
    }

    observed = any(bool(tier.get("observed")) for tier in tiers.values())
    verifiable_savings = summarize_verifiable_savings(root, since=since, now=ref_now)
    pareto_points: list[dict[str, Any]] = []
    if verifiable_savings["by_tier"]:
        for tier_name, stats in verifiable_savings["by_tier"].items():
            pareto_points.append(
                {
                    "tier": tier_name,
                    "source": "verifiable_savings",
                    "calls": stats["calls"],
                    "cost_usd": stats["avg_cost_usd"],
                    "latency_ms": stats["avg_latency_ms"],
                    "quality_score": stats["avg_quality_score"],
                }
            )
    else:
        for tier_name, tier_data in tiers.items():
            if not tier_data.get("observed"):
                continue
            calls = int(tier_data.get("calls") or 0)
            total_spend = float(tier_data.get("realized_spend_usd") or 0.0)
            lat_summary = tier_data.get("latency_ms")
            avg_lat = (
                float(lat_summary.get("avg") or 0.0)
                if isinstance(lat_summary, Mapping)
                else 0.0
            )
            pareto_points.append(
                {
                    "tier": tier_name,
                    "source": "cascade_tiers",
                    "calls": calls,
                    "cost_usd": round(total_spend / calls, 8) if calls > 0 else 0.0,
                    "latency_ms": avg_lat,
                    "quality_score": 0.0,
                }
            )
    pareto_frontier = compute_pareto_frontier(pareto_points)

    return {
        "schema_version": CASCADE_SCHEMA_VERSION,
        "since": since,
        "generated_at": _format_iso_utc(ref_now),
        "observed": observed,
        "tiers": tiers,
        "verifiable_savings": verifiable_savings,
        "pareto_frontier": pareto_frontier,
        "reconciliation": {
            "budget_ledger_observed": db_observed,
            "budget_ledger_path": budget_db_label if (db_observed or db_error) else "",
            "budget_ledger_error": db_error,
            "jev_receipts_vs_daily_jev_usd_delta": jev_usd_delta,
            "jev_receipts_vs_daily_jev_call_delta": jev_call_delta,
            "dogfood_run_mirrors_daily_jev": dogfood_mirrors_daily_jev,
            "dogfood_run_committed_count": dogfood_calls,
            "dogfood_run_actual_usd": dogfood_usd,
            "double_counting_prevented": double_counting_prevented,
        },
        "routing_summary": {
            "observed": routing_total > 0,
            "total_events": routing_total,
            "offline_deterministic_events": routing_offline,
            "jev_events": routing_jev,
            "llm_used_events": routing_llm,
            "bytes_saved_verified": routing_bytes_saved_verified,
        },
        "provenance": PROVENANCE_LIVE,
        "field_provenance": {
            "measured_fields": [
                "tiers.s0_blood.calls",
                "tiers.s0_blood.degraded_calls",
                "tiers.s0_blood.smartscript_calls",
                "tiers.s0_blood.latency_ms",
                "tiers.s1_jev.calls",
                "tiers.s1_jev.input_tokens",
                "tiers.s1_jev.output_tokens",
                "tiers.s1_jev.cached_tokens",
                "tiers.s1_jev.realized_spend_usd",
                "tiers.s1_jev.cache_savings_usd",
                "tiers.s1_jev.budget_ledger",
                "tiers.s2a_openrouter.calls",
                "tiers.s2a_openrouter.realized_spend_usd",
                "tiers.s2a_openrouter.input_tokens",
                "tiers.s2a_openrouter.output_tokens",
                "tiers.s2a_openrouter.cached_tokens",
                "tiers.s2b_swarm.decision_ledger_events",
                "tiers.s2b_swarm.bus_committed",
                "tiers.s2b_swarm.bus_expired",
                "tiers.s2b_swarm.bus_rolled_back",
                "tiers.s2b_swarm.realized_spend_usd",
                "routing_summary",
            ],
            "derived_fields": [
                "tiers.s0_blood.tokens_saved_est",
                "tiers.s0_blood.cost_usd_saved_est",
                "tiers.s1_jev.cache_hit_rate",
                "tiers.s2a_openrouter.cache_hit_rate",
                "reconciliation.jev_receipts_vs_daily_jev_usd_delta",
                "reconciliation.jev_receipts_vs_daily_jev_call_delta",
                "reconciliation.dogfood_run_mirrors_daily_jev",
            ],
        },
    }


def build_bounded_telemetry_snapshot(telemetry: Mapping[str, Any]) -> dict[str, Any]:
    """Return a fixed-shape, deterministic, zero-subprocess snapshot from telemetry."""
    if not isinstance(telemetry, Mapping):
        raise TypeError("telemetry must be a mapping")
    raw_tiers = telemetry.get("tiers")
    tiers_map = raw_tiers if isinstance(raw_tiers, Mapping) else {}
    tier_summaries: dict[str, dict[str, Any]] = {}
    for tier_name in CASCADE_TIERS:
        t = tiers_map.get(tier_name)
        t_map = t if isinstance(t, Mapping) else {}
        lat = t_map.get("latency_ms")
        lat_map = lat if isinstance(lat, Mapping) else {}
        tier_summaries[tier_name] = {
            "observed": bool(t_map.get("observed", False)),
            "calls": _safe_nonneg_int(t_map.get("calls")),
            "realized_spend_usd": round(_safe_nonneg_float(t_map.get("realized_spend_usd")), 8),
            "cost_metered": bool(t_map.get("cost_metered", False)),
            "p50_ms": round(_safe_nonneg_float(lat_map.get("p50")), 3),
            "p95_ms": round(_safe_nonneg_float(lat_map.get("p95")), 3),
        }

    reconciliation = telemetry.get("reconciliation")
    rec_map = reconciliation if isinstance(reconciliation, Mapping) else {}
    dcp = rec_map.get("double_counting_prevented")
    dcp_count = len(dcp) if isinstance(dcp, Sequence) and not isinstance(dcp, (str, bytes)) else 0

    savings = telemetry.get("verifiable_savings")
    sav_map = savings if isinstance(savings, Mapping) else {}
    pareto = telemetry.get("pareto_frontier")
    par_map = pareto if isinstance(pareto, Mapping) else {}

    return {
        "schema_version": str(telemetry.get("schema_version") or CASCADE_SCHEMA_VERSION),
        "since": str(telemetry.get("since") or "all"),
        "observed": bool(telemetry.get("observed", False)),
        "tiers": tier_summaries,
        "double_counting_prevented_count": dcp_count,
        "verifiable_savings_total_requests": _safe_nonneg_int(sav_map.get("total_requests")),
        "verifiable_savings_arbitrage_saved_usd": round(
            _safe_nonneg_float(sav_map.get("arbitrage_saved_usd")), 8
        ),
        "pareto_frontier_count": _safe_nonneg_int(par_map.get("frontier_count")),
        "subprocess_used": False,
    }


__all__ = [
    "CASCADE_SCHEMA_VERSION",
    "CASCADE_TIERS",
    "VALID_SINCE_WINDOWS",
    "build_bounded_telemetry_snapshot",
    "collect_cascade_telemetry",
    "compute_pareto_frontier",
    "summarize_verifiable_savings",
    "validate_cascade_tier",
]
