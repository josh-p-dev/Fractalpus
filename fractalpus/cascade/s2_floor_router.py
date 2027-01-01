"""Live Embedded S2 ``:floor`` Autonomous Router & Cost-Arbitrage Engine.

Routes lightweight System-2 text tasks (SmartScript escalations, tool-log
compression, and general S2 prompts) to the configured OpenRouter ``:floor``
endpoint with ``provider_sort = "price"``, deterministic SHA-256 disk caching,
and append-only JSONL receipts in ``.ops/routing_ledger.jsonl``.

No artificial caps (no token caps, worker caps, daily budget caps, or forced
reasoning effort overrides) are applied here.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    OPENROUTER_DEEPSEEK_V41_1214_BATCH_MODEL,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
    OPENROUTER_DEEPSEEK_V41_1214_TEE_MODEL,
    OPENROUTER_ENDPOINT,
    estimate_openrouter_cost_usd,
)

S2_FLOOR_SYSTEM_ID: str = "s2_deepseek_floor"
S2_FLOOR_CACHE_DIRNAME: str = "s2_floor_cache"
ROUTING_LEDGER_FILENAME: str = "routing_ledger.jsonl"
DEFAULT_FRONTIER_INPUT_USD_PER_1M: float = 2.50
DEFAULT_FRONTIER_OUTPUT_USD_PER_1M: float = 10.00
DEFAULT_RETRY_AFTER_FALLBACK_SECONDS: float = 5.0


def parse_retry_after_seconds(value: Any, *, now: float | None = None) -> float | None:
    """Parse an HTTP ``Retry-After`` value (numeric delay or HTTP-date) into seconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        secs = float(value)
        if not math.isfinite(secs):
            return None
        return max(secs, 0.0)
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            secs = float(cleaned)
            if not math.isfinite(secs):
                return None
            return max(secs, 0.0)
        except ValueError:
            pass
        try:
            dt = parsedate_to_datetime(cleaned)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            current = time.time() if now is None else float(now)
            if not math.isfinite(current):
                current = time.time()
            delta = dt.timestamp() - current
            if not math.isfinite(delta):
                return None
            return max(delta, 0.0)
        except (TypeError, ValueError, OverflowError):
            return None
    return None


class ProviderCooldownTracker:
    """Thread-safe in-memory cooldown tracker for rate-limited provider/model tiers."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cooldown_until: dict[str, float] = {}

    def record_rate_limit(
        self,
        model: str,
        retry_after_s: float | None,
        now: float | None = None,
    ) -> float:
        current = time.time() if now is None else float(now)
        if not math.isfinite(current) or current < 0.0:
            current = time.time()
        delay = DEFAULT_RETRY_AFTER_FALLBACK_SECONDS
        if retry_after_s is not None:
            parsed_delay = float(retry_after_s)
            if math.isfinite(parsed_delay) and parsed_delay >= 0.0:
                delay = parsed_delay
        until = current + delay
        with self._lock:
            existing = self._cooldown_until.get(model, 0.0)
            self._cooldown_until[model] = max(existing, until)
            return self._cooldown_until[model]

    def is_cooling_down(self, model: str, now: float | None = None) -> bool:
        return self.remaining_seconds(model, now=now) > 0.0

    def remaining_seconds(self, model: str, now: float | None = None) -> float:
        current = time.time() if now is None else float(now)
        if not math.isfinite(current) or current < 0.0:
            current = time.time()
        with self._lock:
            until = self._cooldown_until.get(model)
            if until is None:
                return 0.0
            rem = until - current
            if rem <= 0.0:
                self._cooldown_until.pop(model, None)
                return 0.0
            return round(rem, 6)

    def clear(self) -> None:
        with self._lock:
            self._cooldown_until.clear()


DEFAULT_HYSTERESIS_ESCALATE_THRESHOLD: int = 2
DEFAULT_HYSTERESIS_RECOVER_THRESHOLD: int = 3
DEFAULT_HYSTERESIS_DWELL_SECONDS: float = 30.0


class TierHysteresisController:
    """Thread-safe hysteresis controller preventing rapid tier-flapping.

    - Escalation requires ``escalate_threshold`` consecutive pressure signals.
    - Recovery (stepping down a tier) requires both ``dwell_seconds`` elapsed
      since the last transition AND ``recover_threshold`` consecutive healthy
      signals.
    - Tier bounds are always derived from the caller's ``num_tiers`` argument
      (zero invented concurrency/tier caps).
    """

    def __init__(
        self,
        *,
        escalate_threshold: int = DEFAULT_HYSTERESIS_ESCALATE_THRESHOLD,
        recover_threshold: int = DEFAULT_HYSTERESIS_RECOVER_THRESHOLD,
        dwell_seconds: float = DEFAULT_HYSTERESIS_DWELL_SECONDS,
    ) -> None:
        if escalate_threshold < 1:
            raise ValueError("escalate_threshold must be >= 1")
        if recover_threshold < 1:
            raise ValueError("recover_threshold must be >= 1")
        if not math.isfinite(dwell_seconds) or dwell_seconds < 0.0:
            raise ValueError("dwell_seconds must be finite and >= 0.0")
        self._escalate_threshold = int(escalate_threshold)
        self._recover_threshold = int(recover_threshold)
        self._dwell_seconds = float(dwell_seconds)
        self._lock = threading.Lock()
        self._current_tier_index: int = 0
        self._consecutive_pressure: int = 0
        self._consecutive_healthy: int = 0
        self._last_transition_ts: float = 0.0
        self._transition_count: int = 0

    def select_tier_index(self, num_tiers: int, now: float | None = None) -> int:
        if num_tiers < 1:
            raise ValueError("num_tiers must be >= 1")
        _ = now
        with self._lock:
            return min(self._current_tier_index, num_tiers - 1)

    def record_outcome(
        self,
        *,
        healthy: bool,
        num_tiers: int,
        now: float | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        if num_tiers < 1:
            raise ValueError("num_tiers must be >= 1")
        current_ts = time.monotonic() if now is None else float(now)
        if not math.isfinite(current_ts) or current_ts < 0.0:
            current_ts = time.monotonic()
        max_idx = num_tiers - 1
        with self._lock:
            current_ts = max(current_ts, self._last_transition_ts)
            prev_idx = min(self._current_tier_index, max_idx)
            transitioned = False
            direction = "none"

            if healthy:
                self._consecutive_pressure = 0
                self._consecutive_healthy += 1
                dwell_elapsed = current_ts - self._last_transition_ts
                can_recover = (
                    prev_idx > 0
                    and dwell_elapsed >= self._dwell_seconds
                    and self._consecutive_healthy >= self._recover_threshold
                )
                if can_recover:
                    self._current_tier_index = prev_idx - 1
                    self._last_transition_ts = current_ts
                    self._consecutive_healthy = 0
                    self._transition_count += 1
                    transitioned = True
                    direction = "recover"
                else:
                    self._current_tier_index = prev_idx
            else:
                self._consecutive_healthy = 0
                self._consecutive_pressure += 1
                can_escalate = (
                    prev_idx < max_idx
                    and self._consecutive_pressure >= self._escalate_threshold
                )
                if can_escalate:
                    self._current_tier_index = prev_idx + 1
                    self._last_transition_ts = current_ts
                    self._consecutive_pressure = 0
                    self._transition_count += 1
                    transitioned = True
                    direction = "escalate"
                else:
                    self._current_tier_index = prev_idx

            dwell_remaining = (
                max(0.0, self._dwell_seconds - (current_ts - self._last_transition_ts))
                if self._current_tier_index > 0
                else 0.0
            )
            return {
                "transitioned": transitioned,
                "direction": direction,
                "previous_tier_index": prev_idx,
                "current_tier_index": self._current_tier_index,
                "consecutive_pressure": self._consecutive_pressure,
                "consecutive_healthy": self._consecutive_healthy,
                "dwell_remaining_s": round(dwell_remaining, 6),
                "transition_count": self._transition_count,
                "reason": reason,
            }

    def snapshot(self, now: float | None = None) -> dict[str, Any]:
        current_ts = time.monotonic() if now is None else float(now)
        if not math.isfinite(current_ts) or current_ts < 0.0:
            current_ts = time.monotonic()
        with self._lock:
            current_ts = max(current_ts, self._last_transition_ts)
            dwell_remaining = (
                max(0.0, self._dwell_seconds - (current_ts - self._last_transition_ts))
                if self._current_tier_index > 0
                else 0.0
            )
            return {
                "current_tier_index": self._current_tier_index,
                "consecutive_pressure": self._consecutive_pressure,
                "consecutive_healthy": self._consecutive_healthy,
                "escalate_threshold": self._escalate_threshold,
                "recover_threshold": self._recover_threshold,
                "dwell_seconds": self._dwell_seconds,
                "dwell_remaining_s": round(dwell_remaining, 6),
                "transition_count": self._transition_count,
            }

    def reset(self) -> None:
        with self._lock:
            self._current_tier_index = 0
            self._consecutive_pressure = 0
            self._consecutive_healthy = 0
            self._last_transition_ts = 0.0
            self._transition_count = 0


_DEFAULT_COOLDOWN_TRACKER = ProviderCooldownTracker()


@dataclass(frozen=True)
class S2FloorRouteResult:
    """Structured result for a single S2 ``:floor`` routing request."""

    ok: bool
    text: str
    model: str
    provider_sort: str
    cache_hit: bool
    cache_key: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    frontier_baseline_usd: float
    arbitrage_saved_usd: float
    latency_ms: float
    provenance: str
    error: str | None = None
    fallback_used: bool = False
    fallback_tier_index: int = 0
    fallback_attempts: tuple[dict[str, Any], ...] = ()
    rate_limited_429: bool = False
    retry_after_s: float | None = None
    quality_score: float | None = None
    daily_budget_usd: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _resolve_repo_root(repo_root: Path | str | None) -> Path:
    if repo_root is None:
        return Path.cwd().resolve()
    return Path(repo_root).resolve()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _ensure_floor_suffix(model: str) -> str:
    cleaned = model.strip()
    if not cleaned:
        cleaned = OPENROUTER_DEEPSEEK_V41_1214_MODEL
    if cleaned.endswith(":floor"):
        return cleaned
    return f"{cleaned}:floor"


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def _estimate_frontier_cost_usd(input_tokens: int, output_tokens: int) -> float:
    cost = (
        input_tokens * DEFAULT_FRONTIER_INPUT_USD_PER_1M / 1_000_000.0
        + output_tokens * DEFAULT_FRONTIER_OUTPUT_USD_PER_1M / 1_000_000.0
    )
    return round(cost, 10)


def _compute_cache_key(
    *,
    model: str,
    provider_sort: str,
    prompt: str,
    system: str | None,
    task_kind: str,
) -> str:
    payload = json.dumps(
        {
            "model": model,
            "provider_sort": provider_sort,
            "task_kind": task_kind,
            "system": system or "",
            "prompt": prompt,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _is_openrouter_key_configured() -> bool:
    if os.environ.get("OPENROUTER_API_KEY", "").strip():
        return True
    try:
        from fractalpus.intel.openrouter_client import resolve_openrouter_key

        key = resolve_openrouter_key()
        return bool(key and str(key).strip())
    except (ImportError, OSError, RuntimeError, ValueError):
        return False


def _get_banned_substrings(repo_root: Path | str | None = None) -> tuple[str, ...]:
    """Read lowercased banned model substrings from Fractalpus config."""
    try:
        from fractalpus.config_loader import load_config

        root = _resolve_repo_root(repo_root)
        cfg = load_config(repo_root=root)
        if not isinstance(cfg, Mapping):
            return ()
        raw = cfg.get("banned_models")
        items: Any = ()
        if isinstance(raw, Mapping):
            items = raw.get("universal_substrings", ())
        elif isinstance(raw, (list, tuple, set)):
            items = raw
        if not isinstance(items, (list, tuple, set)):
            return ()
        return tuple(
            str(s).strip().lower()
            for s in items
            if str(s).strip()
        )
    except (ImportError, OSError, RuntimeError, ValueError, KeyError, TypeError):
        return ()


def _is_banned_model(model: str, banned_substrings: Sequence[str]) -> bool:
    """Return True if ``model`` contains any lowercased banned substring."""
    if not banned_substrings:
        return False
    low = model.lower()
    return any(sub in low for sub in banned_substrings if sub)


def _finite_nonneg_float(value: Any) -> float | None:
    """Return a finite non-negative float, or None if invalid/non-finite."""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num < 0.0:
        return None
    return num


def _build_fallback_tiers(
    primary_model: str,
    extra: Sequence[str] | None = None,
    *,
    banned_substrings: Sequence[str] = (),
) -> tuple[str, ...]:
    candidates: list[str] = [primary_model]
    if extra is not None:
        candidates.extend(str(m).strip() for m in extra if str(m).strip())
    else:
        candidates.extend(
            (
                OPENROUTER_DEEPSEEK_V41_1214_MODEL,
                OPENROUTER_DEEPSEEK_V41_1214_BATCH_MODEL,
                OPENROUTER_DEEPSEEK_V41_1214_TEE_MODEL,
            )
        )
    deduped: list[str] = []
    seen: set[str] = set()
    for item in candidates:
        cleaned = str(item).strip() if item is not None else ""
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            if _is_banned_model(cleaned, banned_substrings):
                continue
            deduped.append(cleaned)
    if not deduped:
        raise ValueError("All fallback tier candidates are banned or invalid")
    return tuple(deduped)


def _extract_header_retry_after(headers: Any) -> Any:
    if not isinstance(headers, Mapping):
        return None
    for k, v in headers.items():
        if str(k).lower() == "retry-after":
            return v
    return None


def _is_rate_limit_error(
    *,
    status_code: Any = None,
    http_status: Any = None,
    error: str | None = None,
) -> bool:
    for code in (status_code, http_status):
        if code is not None:
            try:
                if int(code) == 429:
                    return True
            except (TypeError, ValueError):
                pass
    if error:
        low = error.lower()
        if "429" in low or "rate limit" in low or "rate-limit" in low:
            return True
    return False


def _extract_retry_after_from_mapping(raw: Mapping[str, Any]) -> float | None:
    for key in ("retry_after", "retry_after_s"):
        if key in raw and raw.get(key) is not None:
            parsed = parse_retry_after_seconds(raw.get(key))
            if parsed is not None:
                return parsed
    hdr_val = _extract_header_retry_after(raw.get("headers"))
    if hdr_val is not None:
        return parse_retry_after_seconds(hdr_val)
    return None


def _extract_retry_after_from_exception(exc: BaseException) -> float | None:
    for attr in ("retry_after", "retry_after_s"):
        val = getattr(exc, attr, None)
        if val is not None:
            parsed = parse_retry_after_seconds(val)
            if parsed is not None:
                return parsed
    hdr_val = _extract_header_retry_after(getattr(exc, "headers", None))
    if hdr_val is not None:
        return parse_retry_after_seconds(hdr_val)
    return None


def resolve_s2_floor_config(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Resolve active S2 ``:floor`` model, provider sort, endpoint, and readiness."""
    root = _resolve_repo_root(repo_root)
    raw_model: str = OPENROUTER_DEEPSEEK_V41_1214_MODEL
    provider_sort: str = "price"

    try:
        from fractalpus.config_loader import load_config

        cfg = load_config(repo_root=root)
        if isinstance(cfg, Mapping):
            embedded = cfg.get("embedded_llm")
            if isinstance(embedded, Mapping):
                candidate = (
                    embedded.get("fast_model")
                    or embedded.get("default_model")
                    or OPENROUTER_DEEPSEEK_V41_1214_MODEL
                )
                if isinstance(candidate, str) and candidate.strip():
                    raw_model = candidate.strip()
                sort_val = embedded.get("fast_provider_sort")
                if isinstance(sort_val, str) and sort_val.strip():
                    provider_sort = sort_val.strip()
    except (ImportError, OSError, RuntimeError, ValueError, KeyError, TypeError):
        raw_model = OPENROUTER_DEEPSEEK_V41_1214_MODEL

    model = _ensure_floor_suffix(raw_model)
    # Enforce lowest-price provider sorting for :floor arbitrage.
    provider_sort = "price"
    transport_ready = _is_openrouter_key_configured()
    banned_substrings = _get_banned_substrings(root)
    try:
        fallback_tiers = _build_fallback_tiers(model, banned_substrings=banned_substrings)
    except ValueError:
        fallback_tiers = ()

    return {
        "model": model,
        "provider_sort": provider_sort,
        "endpoint": OPENROUTER_ENDPOINT,
        "transport_ready": transport_ready,
        "mode": "configured" if transport_ready else "offline_cache_only",
        "daily_budget_usd": None,
        "max_tokens": None,
        "fallback_tiers": fallback_tiers,
    }


def _cache_dir(root: Path) -> Path:
    return root / ".ops" / S2_FLOOR_CACHE_DIRNAME


def _routing_ledger_path(root: Path) -> Path:
    return root / ".ops" / ROUTING_LEDGER_FILENAME


def _read_cache_entry(cache_path: Path) -> dict[str, Any] | None:
    if not cache_path.is_file():
        return None
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    return None


def _write_cache_entry(cache_path: Path, payload: Mapping[str, Any]) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps(dict(payload), sort_keys=True, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _append_routing_receipt(
    ledger_path: Path,
    *,
    result: S2FloorRouteResult,
    task_kind: str,
) -> None:
    ts_utc = _utc_now_iso()
    receipt = {
        "system": S2_FLOOR_SYSTEM_ID,
        "model": result.model,
        "provider_sort": result.provider_sort,
        "task_kind": task_kind,
        "cache_hit": result.cache_hit,
        "cache_key": result.cache_key,
        "input_tokens": result.input_tokens,
        "output_tokens": result.output_tokens,
        "cost_usd": result.cost_usd,
        "frontier_baseline_usd": result.frontier_baseline_usd,
        "arbitrage_saved_usd": result.arbitrage_saved_usd,
        "latency_ms": result.latency_ms,
        "provenance": result.provenance,
        "ts_utc": ts_utc,
        "utc": ts_utc,
        "ok": result.ok,
        "fallback_used": result.fallback_used,
        "fallback_tier_index": result.fallback_tier_index,
        "fallback_attempts": list(result.fallback_attempts),
        "rate_limited_429": result.rate_limited_429,
        "retry_after_s": result.retry_after_s,
        "quality_score": result.quality_score,
        "daily_budget_usd": result.daily_budget_usd,
    }
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n")


def route_s2_floor(
    prompt: str,
    *,
    system: str | None = None,
    repo_root: Path | str | None = None,
    task_kind: str = "general",
    transport: Callable[..., Mapping[str, Any]] | None = None,
    dry_run: bool = False,
    provenance: str | None = None,
    use_cache: bool = True,
    fallback_models: Sequence[str] | None = None,
    quality_score: float | None = None,
    cooldown_tracker: ProviderCooldownTracker | None = None,
) -> S2FloorRouteResult:
    """Route a text prompt through the S2 ``:floor`` router with SHA-256 caching."""
    t0 = time.perf_counter()
    root = _resolve_repo_root(repo_root)
    cfg = resolve_s2_floor_config(root)
    model = str(cfg["model"])
    provider_sort = str(cfg["provider_sort"])
    banned_substrings = _get_banned_substrings(root)
    cache_key = _compute_cache_key(
        model=model,
        provider_sort=provider_sort,
        prompt=prompt,
        system=system,
        task_kind=task_kind,
    )
    try:
        tiers = _build_fallback_tiers(
            model, fallback_models, banned_substrings=banned_substrings
        )
    except ValueError as exc:
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return S2FloorRouteResult(
            ok=False,
            text="",
            model=model,
            provider_sort=provider_sort,
            cache_hit=False,
            cache_key=cache_key,
            input_tokens=0,
            output_tokens=0,
            cost_usd=0.0,
            frontier_baseline_usd=0.0,
            arbitrage_saved_usd=0.0,
            latency_ms=latency_ms,
            provenance=provenance or "banned_model_guard",
            error=str(exc),
            quality_score=quality_score,
            daily_budget_usd=None,
        )
    tracker = cooldown_tracker if cooldown_tracker is not None else _DEFAULT_COOLDOWN_TRACKER
    cache_path = _cache_dir(root) / f"{cache_key}.json"
    ledger_path = _routing_ledger_path(root)

    # 1. Deterministic SHA-256 disk cache lookup.
    if use_cache:
        cached = _read_cache_entry(cache_path)
        if cached is not None:
            in_tok = max(0, int(cached.get("input_tokens") or 0))
            out_tok = max(0, int(cached.get("output_tokens") or 0))
            raw_frontier = _finite_nonneg_float(cached.get("frontier_baseline_usd"))
            frontier_usd = (
                raw_frontier
                if raw_frontier is not None
                else _estimate_frontier_cost_usd(in_tok, out_tok)
            )
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            result = S2FloorRouteResult(
                ok=True,
                text=str(cached.get("text") or ""),
                model=str(cached.get("model") or model),
                provider_sort=str(cached.get("provider_sort") or provider_sort),
                cache_hit=True,
                cache_key=cache_key,
                input_tokens=in_tok,
                output_tokens=out_tok,
                cost_usd=0.0,
                frontier_baseline_usd=frontier_usd,
                arbitrage_saved_usd=frontier_usd,
                latency_ms=latency_ms,
                provenance=provenance or str(cached.get("provenance") or "cache_hit"),
                error=None,
                quality_score=quality_score,
                daily_budget_usd=None,
            )
            _append_routing_receipt(ledger_path, result=result, task_kind=task_kind)
            return result

    # 2. Deterministic dry-run path (no network call, not persisted to cache).
    if dry_run:
        in_tok = _estimate_tokens((system or "") + "\n" + prompt)
        out_tok = 0
        frontier_usd = _estimate_frontier_cost_usd(in_tok, out_tok)
        est_cost = float(
            estimate_openrouter_cost_usd(in_tok, out_tok, model=model, cache_hit=False) or 0.0
        )
        saved_usd = round(max(0.0, frontier_usd - est_cost), 10)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        result = S2FloorRouteResult(
            ok=True,
            text=f"[dry_run:{task_kind}] cache_key={cache_key[:12]}",
            model=model,
            provider_sort=provider_sort,
            cache_hit=False,
            cache_key=cache_key,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=est_cost,
            frontier_baseline_usd=frontier_usd,
            arbitrage_saved_usd=saved_usd,
            latency_ms=latency_ms,
            provenance=provenance or "dry_run",
            error=None,
            quality_score=quality_score,
            daily_budget_usd=None,
        )
        _append_routing_receipt(ledger_path, result=result, task_kind=task_kind)
        return result

    # 3. Injected transport path (used in tests and custom adapters).
    if transport is not None:
        effective_provenance = provenance or "synthetic_test"
        attempts: list[dict[str, Any]] = []
        any_429 = False
        last_retry_after: float | None = None
        last_error: str | None = None
        last_model = model
        all_cooling = all(tracker.is_cooling_down(tier) for tier in tiers)
        candidate_indices = (
            [0] if all_cooling and len(tiers) == 1 else list(range(len(tiers)))
        )

        for idx in candidate_indices:
            tier_model = tiers[idx]
            if not all_cooling and tracker.is_cooling_down(tier_model):
                rem = tracker.remaining_seconds(tier_model)
                attempts.append(
                    {
                        "tier_index": idx,
                        "model": tier_model,
                        "status": "skipped_cooldown",
                        "remaining_cooldown_s": rem,
                    }
                )
                continue

            last_model = tier_model
            try:
                raw = transport(
                    model=tier_model,
                    prompt=prompt,
                    system=system,
                    provider={"sort": provider_sort},
                )
                if not isinstance(raw, Mapping):
                    raise TypeError("transport returned non-mapping response")
                ok = bool(raw.get("ok", True))
                error = str(raw["error"]) if raw.get("error") else None
                is_429 = _is_rate_limit_error(
                    status_code=raw.get("status_code"),
                    http_status=raw.get("http_status"),
                    error=error,
                )
                if not ok and is_429:
                    any_429 = True
                    retry_after = _extract_retry_after_from_mapping(raw)
                    last_retry_after = retry_after
                    tracker.record_rate_limit(tier_model, retry_after)
                    attempts.append(
                        {
                            "tier_index": idx,
                            "model": tier_model,
                            "status": "rate_limited_429",
                            "retry_after_s": retry_after,
                            "error": error,
                        }
                    )
                    last_error = error or "HTTP 429 rate limit"
                    continue

                text = str(raw.get("text") or "")
                in_tok = int(
                    raw.get("input_tokens")
                    if raw.get("input_tokens") is not None
                    else _estimate_tokens((system or "") + "\n" + prompt)
                )
                out_tok = int(
                    raw.get("output_tokens")
                    if raw.get("output_tokens") is not None
                    else _estimate_tokens(text)
                )
                res_model = str(raw.get("model") or tier_model).strip() or tier_model
                if raw.get("cost_usd") is not None:
                    parsed_cost = _finite_nonneg_float(raw.get("cost_usd"))
                    if parsed_cost is None:
                        raise ValueError("non-finite or negative cost_usd from transport")
                    cost_usd = parsed_cost
                else:
                    cost_usd = float(
                        estimate_openrouter_cost_usd(
                            in_tok, out_tok, model=res_model, cache_hit=False
                        )
                        or 0.0
                    )
                frontier_usd = _estimate_frontier_cost_usd(in_tok, out_tok)
                saved_usd = round(max(0.0, frontier_usd - cost_usd), 10)
                if raw.get("latency_ms") is not None:
                    parsed_lat = _finite_nonneg_float(raw.get("latency_ms"))
                    if parsed_lat is None:
                        raise ValueError("non-finite or negative latency_ms from transport")
                    latency_ms = round(parsed_lat, 3)
                else:
                    latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                attempts.append(
                    {
                        "tier_index": idx,
                        "model": res_model,
                        "status": "ok" if ok else "error",
                        "error": error,
                    }
                )
                result = S2FloorRouteResult(
                    ok=ok,
                    text=text,
                    model=res_model,
                    provider_sort=provider_sort,
                    cache_hit=False,
                    cache_key=cache_key,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    cost_usd=cost_usd,
                    frontier_baseline_usd=frontier_usd,
                    arbitrage_saved_usd=saved_usd,
                    latency_ms=latency_ms,
                    provenance=effective_provenance,
                    error=error,
                    fallback_used=idx > 0,
                    fallback_tier_index=idx,
                    fallback_attempts=tuple(attempts),
                    rate_limited_429=any_429,
                    retry_after_s=last_retry_after,
                    quality_score=quality_score,
                    daily_budget_usd=None,
                )
                if ok and use_cache:
                    _write_cache_entry(
                        cache_path,
                        {
                            "cache_key": cache_key,
                            "model": res_model,
                            "provider_sort": provider_sort,
                            "task_kind": task_kind,
                            "text": text,
                            "input_tokens": in_tok,
                            "output_tokens": out_tok,
                            "frontier_baseline_usd": frontier_usd,
                            "provenance": effective_provenance,
                            "ts_utc": _utc_now_iso(),
                        },
                    )
                _append_routing_receipt(ledger_path, result=result, task_kind=task_kind)
                return result
            except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError) as exc:
                is_429 = _is_rate_limit_error(
                    status_code=getattr(exc, "status_code", None),
                    http_status=getattr(exc, "http_status", None),
                    error=str(exc),
                )
                if is_429:
                    any_429 = True
                    retry_after = _extract_retry_after_from_exception(exc)
                    last_retry_after = retry_after
                    tracker.record_rate_limit(tier_model, retry_after)
                    attempts.append(
                        {
                            "tier_index": idx,
                            "model": tier_model,
                            "status": "rate_limited_429",
                            "retry_after_s": retry_after,
                            "error": str(exc),
                        }
                    )
                    last_error = str(exc)
                    continue

                latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                attempts.append(
                    {
                        "tier_index": idx,
                        "model": tier_model,
                        "status": "exception",
                        "error": str(exc),
                    }
                )
                result = S2FloorRouteResult(
                    ok=False,
                    text="",
                    model=tier_model,
                    provider_sort=provider_sort,
                    cache_hit=False,
                    cache_key=cache_key,
                    input_tokens=0,
                    output_tokens=0,
                    cost_usd=0.0,
                    frontier_baseline_usd=0.0,
                    arbitrage_saved_usd=0.0,
                    latency_ms=latency_ms,
                    provenance=effective_provenance,
                    error=str(exc),
                    fallback_used=idx > 0,
                    fallback_tier_index=idx,
                    fallback_attempts=tuple(attempts),
                    rate_limited_429=any_429,
                    retry_after_s=last_retry_after,
                    quality_score=quality_score,
                    daily_budget_usd=None,
                )
                _append_routing_receipt(ledger_path, result=result, task_kind=task_kind)
                return result

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        result = S2FloorRouteResult(
            ok=False,
            text="",
            model=last_model,
            provider_sort=provider_sort,
            cache_hit=False,
            cache_key=cache_key,
            input_tokens=0,
            output_tokens=0,
            cost_usd=0.0,
            frontier_baseline_usd=0.0,
            arbitrage_saved_usd=0.0,
            latency_ms=latency_ms,
            provenance=effective_provenance,
            error=last_error or "All fallback tiers exhausted",
            fallback_used=len(attempts) > 1,
            fallback_tier_index=max(0, len(tiers) - 1),
            fallback_attempts=tuple(attempts),
            rate_limited_429=any_429,
            retry_after_s=last_retry_after,
            quality_score=quality_score,
            daily_budget_usd=None,
        )
        _append_routing_receipt(ledger_path, result=result, task_kind=task_kind)
        return result

    # 3b. Marginal-subscription S2ProviderRegistry routing (zero marginal cost).
    try:
        from fractalpus.smartscripts.s2_providers.base import MultimodalS2Request
        from fractalpus.smartscripts.s2_providers.registry import get_default_registry

        registry = get_default_registry(cwd=root)
        sub_providers = [
            p
            for p in registry.list_providers(cwd=root)
            if p.marginal_subscription and p.provider_id != "openrouter_floor"
        ]
    except (ImportError, OSError, RuntimeError, ValueError, TypeError):
        sub_providers = []

    sub_attempts: list[dict[str, Any]] = []
    sub_prompt = f"{system}\n\n{prompt}" if system else prompt
    for sub_provider in sub_providers:
        provider_id = str(getattr(sub_provider, "provider_id", "unknown"))
        try:
            if not sub_provider.is_available(cwd=root):
                continue
            req = MultimodalS2Request(
                prompt=sub_prompt,
                model=model,
                repo_root=root,
            )
            resp = sub_provider.invoke(req)
            text = str(resp.raw_text or "").strip()
            if resp.status == "ok" and text:
                sub_attempts.append(
                    {
                        "provider_id": provider_id,
                        "model": str(resp.model or model).strip() or model,
                        "status": "ok",
                        "error": None,
                    }
                )
                in_tok = _estimate_tokens((system or "") + "\n" + prompt)
                out_tok = _estimate_tokens(text)
                res_model = str(resp.model or model).strip() or model
                frontier_usd = _estimate_frontier_cost_usd(in_tok, out_tok)
                parsed_lat = _finite_nonneg_float(resp.latency_ms)
                latency_ms = round(
                    parsed_lat
                    if parsed_lat is not None
                    else (time.perf_counter() - t0) * 1000.0,
                    3,
                )
                effective_provenance = provenance or f"subscription:{provider_id}"
                result = S2FloorRouteResult(
                    ok=True,
                    text=text,
                    model=res_model,
                    provider_sort=provider_sort,
                    cache_hit=False,
                    cache_key=cache_key,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    cost_usd=0.0,
                    frontier_baseline_usd=frontier_usd,
                    arbitrage_saved_usd=frontier_usd,
                    latency_ms=latency_ms,
                    provenance=effective_provenance,
                    error=None,
                    fallback_used=len(sub_attempts) > 1,
                    fallback_tier_index=0,
                    fallback_attempts=tuple(sub_attempts),
                    quality_score=quality_score,
                    daily_budget_usd=None,
                )
                if use_cache:
                    _write_cache_entry(
                        cache_path,
                        {
                            "cache_key": cache_key,
                            "model": res_model,
                            "provider_sort": provider_sort,
                            "task_kind": task_kind,
                            "text": text,
                            "input_tokens": in_tok,
                            "output_tokens": out_tok,
                            "frontier_baseline_usd": frontier_usd,
                            "provenance": effective_provenance,
                            "ts_utc": _utc_now_iso(),
                        },
                    )
                _append_routing_receipt(ledger_path, result=result, task_kind=task_kind)
                return result
            sub_attempts.append(
                {
                    "provider_id": provider_id,
                    "model": str(resp.model or model).strip() or model,
                    "status": str(resp.status or "error"),
                    "error": resp.error or ("empty response" if not text else None),
                }
            )
        except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError) as exc:
            sub_attempts.append(
                {
                    "provider_id": provider_id,
                    "model": model,
                    "status": "exception",
                    "error": str(exc),
                }
            )

    # 4. Real OpenRouterFloorProvider path when OPENROUTER_API_KEY is configured.
    if not bool(cfg["transport_ready"]):
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        result = S2FloorRouteResult(
            ok=False,
            text="",
            model=model,
            provider_sort=provider_sort,
            cache_hit=False,
            cache_key=cache_key,
            input_tokens=0,
            output_tokens=0,
            cost_usd=0.0,
            frontier_baseline_usd=0.0,
            arbitrage_saved_usd=0.0,
            latency_ms=latency_ms,
            provenance=provenance or "offline_cache_only",
            error="offline_cache_only: OPENROUTER_API_KEY not configured",
            quality_score=quality_score,
            daily_budget_usd=None,
        )
        _append_routing_receipt(ledger_path, result=result, task_kind=task_kind)
        return result

    effective_provenance = provenance or "live_execution"
    attempts = []
    any_429 = False
    last_retry_after = None
    last_error = None
    last_model = model
    all_cooling = all(tracker.is_cooling_down(tier) for tier in tiers)

    for idx, tier_model in enumerate(tiers):
        if not all_cooling and tracker.is_cooling_down(tier_model):
            rem = tracker.remaining_seconds(tier_model)
            attempts.append(
                {
                    "tier_index": idx,
                    "model": tier_model,
                    "status": "skipped_cooldown",
                    "remaining_cooldown_s": rem,
                }
            )
            continue

        last_model = tier_model
        try:
            from fractalpus.smartscripts.s2_providers.base import MultimodalS2Request
            from fractalpus.smartscripts.s2_providers.openrouter_floor import (
                OpenRouterFloorProvider,
            )

            provider = OpenRouterFloorProvider(model=tier_model)
            req = MultimodalS2Request(
                prompt=sub_prompt,
                model=tier_model,
                repo_root=root,
            )
            resp = provider.invoke(req)
            ok = resp.status == "ok"
            is_429 = _is_rate_limit_error(
                status_code=getattr(resp, "status_code", None),
                http_status=getattr(resp, "http_status", None),
                error=resp.error,
            )
            if not ok and is_429:
                any_429 = True
                retry_after = parse_retry_after_seconds(
                    getattr(resp, "retry_after", None)
                )
                last_retry_after = retry_after
                tracker.record_rate_limit(tier_model, retry_after)
                attempts.append(
                    {
                        "tier_index": idx,
                        "model": tier_model,
                        "status": "rate_limited_429",
                        "retry_after_s": retry_after,
                        "error": resp.error,
                    }
                )
                last_error = resp.error or "HTTP 429 rate limit"
                continue

            text = str(resp.raw_text or "")
            in_tok = _estimate_tokens((system or "") + "\n" + prompt)
            out_tok = _estimate_tokens(text)
            res_model = str(resp.model or tier_model).strip() or tier_model
            parsed_cost = _finite_nonneg_float(resp.cost_usd)
            cost_usd = parsed_cost if parsed_cost is not None else 0.0
            if cost_usd == 0.0 and ok:
                cost_usd = float(
                    estimate_openrouter_cost_usd(
                        in_tok, out_tok, model=res_model, cache_hit=False
                    )
                    or 0.0
                )
            frontier_usd = _estimate_frontier_cost_usd(in_tok, out_tok)
            saved_usd = round(max(0.0, frontier_usd - cost_usd), 10)
            parsed_lat = _finite_nonneg_float(resp.latency_ms)
            latency_ms = round(
                parsed_lat if parsed_lat is not None else (time.perf_counter() - t0) * 1000.0,
                3,
            )
            attempts.append(
                {
                    "tier_index": idx,
                    "model": res_model,
                    "status": "ok" if ok else "error",
                    "error": resp.error,
                }
            )
            result = S2FloorRouteResult(
                ok=ok,
                text=text,
                model=res_model,
                provider_sort=provider_sort,
                cache_hit=False,
                cache_key=cache_key,
                input_tokens=in_tok,
                output_tokens=out_tok,
                cost_usd=cost_usd,
                frontier_baseline_usd=frontier_usd,
                arbitrage_saved_usd=saved_usd,
                latency_ms=latency_ms,
                provenance=effective_provenance,
                error=resp.error,
                fallback_used=idx > 0,
                fallback_tier_index=idx,
                fallback_attempts=tuple(attempts),
                rate_limited_429=any_429,
                retry_after_s=last_retry_after,
                quality_score=quality_score,
                daily_budget_usd=None,
            )
            if ok and use_cache:
                _write_cache_entry(
                    cache_path,
                    {
                        "cache_key": cache_key,
                        "model": res_model,
                        "provider_sort": provider_sort,
                        "task_kind": task_kind,
                        "text": text,
                        "input_tokens": in_tok,
                        "output_tokens": out_tok,
                        "frontier_baseline_usd": frontier_usd,
                        "provenance": effective_provenance,
                        "ts_utc": _utc_now_iso(),
                    },
                )
            _append_routing_receipt(ledger_path, result=result, task_kind=task_kind)
            return result
        except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError) as exc:
            is_429 = _is_rate_limit_error(
                status_code=getattr(exc, "status_code", None),
                http_status=getattr(exc, "http_status", None),
                error=str(exc),
            )
            if is_429:
                any_429 = True
                retry_after = _extract_retry_after_from_exception(exc)
                last_retry_after = retry_after
                tracker.record_rate_limit(tier_model, retry_after)
                attempts.append(
                    {
                        "tier_index": idx,
                        "model": tier_model,
                        "status": "rate_limited_429",
                        "retry_after_s": retry_after,
                        "error": str(exc),
                    }
                )
                last_error = str(exc)
                continue

            latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            attempts.append(
                {
                    "tier_index": idx,
                    "model": tier_model,
                    "status": "exception",
                    "error": str(exc),
                }
            )
            result = S2FloorRouteResult(
                ok=False,
                text="",
                model=tier_model,
                provider_sort=provider_sort,
                cache_hit=False,
                cache_key=cache_key,
                input_tokens=0,
                output_tokens=0,
                cost_usd=0.0,
                frontier_baseline_usd=0.0,
                arbitrage_saved_usd=0.0,
                latency_ms=latency_ms,
                provenance=effective_provenance,
                error=str(exc),
                fallback_used=idx > 0,
                fallback_tier_index=idx,
                fallback_attempts=tuple(attempts),
                rate_limited_429=any_429,
                retry_after_s=last_retry_after,
                quality_score=quality_score,
                daily_budget_usd=None,
            )
            _append_routing_receipt(ledger_path, result=result, task_kind=task_kind)
            return result

    latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    result = S2FloorRouteResult(
        ok=False,
        text="",
        model=last_model,
        provider_sort=provider_sort,
        cache_hit=False,
        cache_key=cache_key,
        input_tokens=0,
        output_tokens=0,
        cost_usd=0.0,
        frontier_baseline_usd=0.0,
        arbitrage_saved_usd=0.0,
        latency_ms=latency_ms,
        provenance=effective_provenance,
        error=last_error or "All fallback tiers exhausted",
        fallback_used=len(attempts) > 1,
        fallback_tier_index=max(0, len(tiers) - 1),
        fallback_attempts=tuple(attempts),
        rate_limited_429=any_429,
        retry_after_s=last_retry_after,
        quality_score=quality_score,
        daily_budget_usd=None,
    )
    _append_routing_receipt(ledger_path, result=result, task_kind=task_kind)
    return result


def route_smartscript_escalation(
    script_name: str,
    failure_context: str,
    *,
    step_name: str = "",
    repo_root: Path | str | None = None,
    transport: Callable[..., Mapping[str, Any]] | None = None,
    dry_run: bool = False,
    provenance: str | None = None,
) -> S2FloorRouteResult:
    """Route a SmartScript failure escalation through the S2 ``:floor`` router."""
    step_part = f" (step: {step_name})" if step_name else ""
    system = (
        "You are an autonomous SmartScript escalation assistant. "
        "Diagnose the failure concisely and propose the minimal safe recovery action."
    )
    prompt = (
        f"SmartScript: {script_name}{step_part}\n"
        f"Failure context:\n{failure_context}"
    )
    return route_s2_floor(
        prompt,
        system=system,
        repo_root=repo_root,
        task_kind="smartscript_escalation",
        transport=transport,
        dry_run=dry_run,
        provenance=provenance,
    )


def compress_tool_log(
    log_text: str,
    *,
    source: str = "tool_log",
    repo_root: Path | str | None = None,
    transport: Callable[..., Mapping[str, Any]] | None = None,
    dry_run: bool = False,
    provenance: str | None = None,
) -> S2FloorRouteResult:
    """Compress verbose tool output into a concise summary via S2 ``:floor``."""
    system = (
        "Compress the tool log into key facts, errors, counts, and exit status. "
        "Preserve exact error lines and omit repetitive boilerplate."
    )
    prompt = f"Source: {source}\n\n{log_text}"
    return route_s2_floor(
        prompt,
        system=system,
        repo_root=repo_root,
        task_kind="tool_log_compression",
        transport=transport,
        dry_run=dry_run,
        provenance=provenance,
    )


def get_s2_floor_status(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Summarize S2 ``:floor`` configuration, cache stats, and ledger receipts."""
    root = _resolve_repo_root(repo_root)
    cfg = resolve_s2_floor_config(root)
    cache_dir = _cache_dir(root)
    ledger_path = _routing_ledger_path(root)

    cache_entries = 0
    if cache_dir.is_dir():
        cache_entries = sum(1 for p in cache_dir.glob("*.json") if p.is_file())

    total_requests = 0
    cache_hits = 0
    cumulative_cost_usd = 0.0
    cumulative_arbitrage_saved_usd = 0.0
    s2_floor_requests = 0
    fallback_count = 0
    rate_limited_429_count = 0

    if ledger_path.is_file():
        try:
            with ledger_path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    raw = line.strip()
                    if not raw:
                        continue
                    try:
                        rec = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, Mapping):
                        continue
                    total_requests += 1
                    if rec.get("system") == S2_FLOOR_SYSTEM_ID:
                        s2_floor_requests += 1
                        if rec.get("cache_hit"):
                            cache_hits += 1
                        if rec.get("fallback_used"):
                            fallback_count += 1
                        if rec.get("rate_limited_429"):
                            rate_limited_429_count += 1
                        parsed_cost = _finite_nonneg_float(rec.get("cost_usd"))
                        if parsed_cost is not None:
                            cumulative_cost_usd += parsed_cost
                        parsed_saved = _finite_nonneg_float(rec.get("arbitrage_saved_usd"))
                        if parsed_saved is not None:
                            cumulative_arbitrage_saved_usd += parsed_saved
        except OSError:
            pass

    cache_hit_rate = (
        round(cache_hits / s2_floor_requests, 4) if s2_floor_requests > 0 else 0.0
    )

    s2_deepseek_floor_share_pct = 0.0
    try:
        from fractalpus.rsi.compounding_scorecard import compute_compounding_scorecard

        scorecard = compute_compounding_scorecard(root)
        if isinstance(scorecard, Mapping):
            share = scorecard.get("s2_deepseek_floor_share_pct")
            if share is not None:
                s2_deepseek_floor_share_pct = float(share)
    except (ImportError, OSError, RuntimeError, ValueError, TypeError, KeyError):
        if total_requests > 0:
            s2_deepseek_floor_share_pct = round(
                (s2_floor_requests / total_requests) * 100.0, 2
            )

    return {
        "model": cfg["model"],
        "provider_sort": cfg["provider_sort"],
        "endpoint": cfg["endpoint"],
        "transport_ready": cfg["transport_ready"],
        "mode": cfg["mode"],
        "daily_budget_usd": None,
        "cache_dir": str(cache_dir),
        "cache_entries": cache_entries,
        "total_requests": s2_floor_requests,
        "cache_hits": cache_hits,
        "cache_hit_rate": cache_hit_rate,
        "fallback_count": fallback_count,
        "rate_limited_429_count": rate_limited_429_count,
        "cumulative_cost_usd": round(cumulative_cost_usd, 10),
        "cumulative_arbitrage_saved_usd": round(cumulative_arbitrage_saved_usd, 10),
        "s2_deepseek_floor_share_pct": s2_deepseek_floor_share_pct,
        "routing_ledger_path": str(ledger_path),
    }


__all__ = [
    "DEFAULT_FRONTIER_INPUT_USD_PER_1M",
    "DEFAULT_FRONTIER_OUTPUT_USD_PER_1M",
    "DEFAULT_HYSTERESIS_DWELL_SECONDS",
    "DEFAULT_HYSTERESIS_ESCALATE_THRESHOLD",
    "DEFAULT_HYSTERESIS_RECOVER_THRESHOLD",
    "ROUTING_LEDGER_FILENAME",
    "S2_FLOOR_CACHE_DIRNAME",
    "S2_FLOOR_SYSTEM_ID",
    "ProviderCooldownTracker",
    "S2FloorRouteResult",
    "TierHysteresisController",
    "compress_tool_log",
    "get_s2_floor_status",
    "parse_retry_after_seconds",
    "resolve_s2_floor_config",
    "route_s2_floor",
    "route_smartscript_escalation",
]
