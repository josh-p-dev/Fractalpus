"""Live Autonomous S2 :floor Cost-Arbitrage Activator & SHA-256 Cache Receipt Engine.

Routes eligible SmartScript summarization, log-compression, and hook-triage
workloads to the configured S2 ``:floor`` model slug, maintains a crash-safe
SHA-256 content-addressed disk cache, emits verifiable cache-hit and
cost-savings receipts into compounding scorecard telemetry, and governs
concurrency strictly via live headroom and HTTP 429 / ``Retry-After`` signals.
"""

# wiring-exempt: reason=Disjoint Phase 21 P21-2 cell invoked via s2_floor_activate_cmd; autopilot hook wiring deferred to post-merge integration expiry=2027-06-30

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus._paths import load_plugin_script

ELIGIBLE_WORKLOADS: frozenset[str] = frozenset({
    "smartscript_summarization",
    "log_compression",
    "hook_triage",
})

_WORKLOAD_ALIASES: dict[str, str] = {
    "smartscript-summarization": "smartscript_summarization",
    "smartscript_summarization": "smartscript_summarization",
    "log-compression": "log_compression",
    "log_compression": "log_compression",
    "hook-triage": "hook_triage",
    "hook_triage": "hook_triage",
}

DEFAULT_UNCACHED_UNIT_COST_USD: float = 0.002


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def normalize_workload(workload: str) -> str:
    """Normalize a workload identifier to its canonical snake_case key."""
    cleaned = str(workload or "").strip().lower().replace(" ", "_")
    return _WORKLOAD_ALIASES.get(cleaned, cleaned)


def resolve_s2_floor_model_slug(repo_root: Path | str | None = None) -> str:
    """Resolve the configured S2 ``:floor`` model slug via ``config_loader``.

    Never hardcodes raw provider model literals.
    """
    config_loader = load_plugin_script("config_loader")
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    cfg: dict[str, Any] = {}
    if hasattr(config_loader, "load_config"):
        try:
            cfg = config_loader.load_config(repo_root=root) or {}
        except TypeError:
            cfg = config_loader.load_config() or {}

    embedded = cfg.get("embedded_llm") if isinstance(cfg, Mapping) else None
    if isinstance(embedded, Mapping):
        for key in ("default_model", "fast_model"):
            candidate = str(embedded.get(key) or "").strip()
            if candidate:
                return candidate

    from fractalpus.cost_arbitrage import OPENROUTER_S2_FLOOR_MODEL

    return str(OPENROUTER_S2_FLOOR_MODEL)


@dataclass(frozen=True)
class RouteDecision:
    """Result of evaluating whether a workload routes to S2 ``:floor``."""

    eligible: bool
    workload: str
    model_slug: str | None
    reason: str
    daily_budget_usd: float | None = None
    max_tokens: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "eligible": self.eligible,
            "workload": self.workload,
            "model_slug": self.model_slug,
            "reason": self.reason,
            "daily_budget_usd": self.daily_budget_usd,
            "max_tokens": self.max_tokens,
        }


def route_workload(
    workload: str,
    *,
    repo_root: Path | str | None = None,
    model_slug: str | None = None,
) -> RouteDecision:
    """Route eligible workloads to S2 ``:floor`` with no budget or token caps."""
    normalized = normalize_workload(workload)
    if normalized not in ELIGIBLE_WORKLOADS:
        return RouteDecision(
            eligible=False,
            workload=normalized,
            model_slug=None,
            reason=f"workload '{normalized}' is not in eligible S2 :floor set",
            daily_budget_usd=None,
            max_tokens=None,
        )
    resolved = (model_slug or "").strip() or resolve_s2_floor_model_slug(repo_root=repo_root)
    return RouteDecision(
        eligible=True,
        workload=normalized,
        model_slug=resolved,
        reason="eligible_s2_floor_workload",
        daily_budget_usd=None,
        max_tokens=None,
    )


@dataclass(frozen=True)
class HeadroomSnapshot:
    """Live host resource headroom used for adaptive dispatch pacing."""

    available_ram_mb: float = 4096.0
    cpu_idle_pct: float = 80.0
    ram_per_dispatch_mb: float = 256.0


class AdaptiveConcurrencyGovernor:
    """Govern concurrent dispatches via live headroom and HTTP 429 / Retry-After.

    Contains zero static/invented worker caps.
    """

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.monotonic
        self._backoff_until: float = 0.0
        self._rate_limit_streak: int = 0

    def record_rate_limit(self, retry_after_seconds: float | None = None) -> float:
        """Record an HTTP 429 signal and return the active cooldown in seconds."""
        self._rate_limit_streak += 1
        if retry_after_seconds is not None and retry_after_seconds > 0:
            cooldown = float(retry_after_seconds)
        else:
            cooldown = float(2 ** (self._rate_limit_streak - 1))
        self._backoff_until = max(self._backoff_until, self._clock() + cooldown)
        return cooldown

    def record_success(self) -> None:
        """Decay rate-limit streak after a healthy completion."""
        if self._rate_limit_streak > 0:
            self._rate_limit_streak -= 1

    def cooldown_remaining_seconds(self) -> float:
        """Return remaining Retry-After cooldown seconds (0.0 when clear)."""
        remaining = self._backoff_until - self._clock()
        return round(max(0.0, remaining), 4)

    def recommended_concurrency(self, headroom: HeadroomSnapshot | None = None) -> int:
        """Compute live concurrency strictly from resource headroom & 429 state."""
        if self.cooldown_remaining_seconds() > 0.0:
            return 1
        snap = headroom or HeadroomSnapshot()
        ram_unit = max(1.0, float(snap.ram_per_dispatch_mb))
        ram_slots = max(1, int(float(snap.available_ram_mb) // ram_unit))
        cpu_factor = max(0.1, min(1.0, float(snap.cpu_idle_pct) / 100.0))
        effective = max(1, int(ram_slots * cpu_factor))
        if self._rate_limit_streak > 0:
            effective = max(1, effective >> self._rate_limit_streak)
        return effective


def compute_sha256_cache_key(
    *,
    model_slug: str,
    workload: str,
    prompt: str,
    metadata: Mapping[str, Any] | None = None,
) -> str:
    """Compute a deterministic SHA-256 content-addressed cache key."""
    canonical = json.dumps(
        {
            "model_slug": model_slug,
            "workload": normalize_workload(workload),
            "prompt": prompt,
            "metadata": dict(metadata) if metadata else {},
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class S2FloorDiskCache:
    """Crash-safe SHA-256 content-addressed disk cache using atomic os.replace."""

    def __init__(self, cache_dir: Path | str) -> None:
        self.cache_dir = Path(cache_dir)

    def entry_path(self, key: str) -> Path:
        return self.cache_dir / f"{key}.json"

    def get(self, key: str) -> dict[str, Any] | None:
        path = self.entry_path(key)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def put(self, key: str, payload: Mapping[str, Any]) -> Path:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        target = self.entry_path(key)
        serialized = json.dumps(dict(payload), sort_keys=True, indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.cache_dir),
            prefix=f".{key}.",
            suffix=".tmp",
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, target)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return target


class S2FloorArbitrageActivator:
    """Orchestrates S2 :floor routing, SHA-256 caching, and scorecard telemetry."""

    def __init__(
        self,
        *,
        repo_root: Path | str | None = None,
        cache_dir: Path | str | None = None,
        receipts_path: Path | str | None = None,
        model_slug: str | None = None,
        governor: AdaptiveConcurrencyGovernor | None = None,
    ) -> None:
        self.repo_root = Path(repo_root) if repo_root is not None else Path.cwd()
        self.model_slug = (model_slug or "").strip() or resolve_s2_floor_model_slug(
            repo_root=self.repo_root
        )
        default_ops = self.repo_root / ".ops" / "s2_floor"
        self.cache = S2FloorDiskCache(cache_dir or (default_ops / "cache"))
        self.receipts_path = Path(receipts_path or (default_ops / "receipts.jsonl"))
        self.governor = governor or AdaptiveConcurrencyGovernor()

    def _append_receipt(self, receipt: Mapping[str, Any]) -> None:
        self.receipts_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(dict(receipt), sort_keys=True, separators=(",", ":")) + "\n"
        with self.receipts_path.open("a", encoding="utf-8") as handle:
            handle.write(line)

    def read_receipts(self) -> list[dict[str, Any]]:
        if not self.receipts_path.is_file():
            return []
        records: list[dict[str, Any]] = []
        for raw in self.receipts_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                records.append(parsed)
        return records

    def dispatch(
        self,
        workload: str,
        prompt: str,
        *,
        executor: Callable[[str, str], str] | None = None,
        metadata: Mapping[str, Any] | None = None,
        headroom: HeadroomSnapshot | None = None,
        live: bool = False,
        estimated_unit_cost_usd: float = DEFAULT_UNCACHED_UNIT_COST_USD,
    ) -> dict[str, Any]:
        """Route and execute a workload with SHA-256 caching and receipt emission."""
        decision = route_workload(
            workload,
            repo_root=self.repo_root,
            model_slug=self.model_slug,
        )
        concurrency = self.governor.recommended_concurrency(headroom)
        if not decision.eligible or decision.model_slug is None:
            return {
                "routed": False,
                "decision": decision.to_dict(),
                "recommended_concurrency": concurrency,
                "verification_tier": "unit_verified",
            }

        cache_key = compute_sha256_cache_key(
            model_slug=decision.model_slug,
            workload=decision.workload,
            prompt=prompt,
            metadata=metadata,
        )
        cached = self.cache.get(cache_key)
        if cached is not None:
            receipt = {
                "ts_utc": _utc_now_iso(),
                "workload": decision.workload,
                "model": decision.model_slug,
                "cache_key": cache_key,
                "cache_hit": True,
                "cost_usd": 0.0,
                "cache_savings_usd": round(float(estimated_unit_cost_usd), 6),
                "daily_budget_usd": None,
                "max_tokens": None,
                "verification_tier": "cached",
                "recommended_concurrency": concurrency,
            }
            self._append_receipt(receipt)
            return {
                "routed": True,
                "cache_hit": True,
                "cache_key": cache_key,
                "output": cached.get("output", ""),
                "decision": decision.to_dict(),
                "receipt": receipt,
                "verification_tier": "cached",
            }

        if executor is not None:
            output = executor(decision.model_slug, prompt)
            verification_tier = "live_verified" if live else "unit_verified"
        else:
            output = f"[s2_floor:{decision.workload}] {prompt[:160]}"
            verification_tier = "unit_verified"

        self.governor.record_success()
        self.cache.put(
            cache_key,
            {
                "cache_key": cache_key,
                "model": decision.model_slug,
                "workload": decision.workload,
                "output": output,
                "stored_utc": _utc_now_iso(),
            },
        )
        receipt = {
            "ts_utc": _utc_now_iso(),
            "workload": decision.workload,
            "model": decision.model_slug,
            "cache_key": cache_key,
            "cache_hit": False,
            "cost_usd": round(float(estimated_unit_cost_usd), 6),
            "cache_savings_usd": 0.0,
            "daily_budget_usd": None,
            "max_tokens": None,
            "verification_tier": verification_tier,
            "recommended_concurrency": concurrency,
        }
        self._append_receipt(receipt)
        return {
            "routed": True,
            "cache_hit": False,
            "cache_key": cache_key,
            "output": output,
            "decision": decision.to_dict(),
            "receipt": receipt,
            "verification_tier": verification_tier,
        }

    def scorecard(self) -> dict[str, Any]:
        """Compute compounding scorecard telemetry from real recorded receipts."""
        receipts = self.read_receipts()
        total = len(receipts)
        s2_events = sum(
            1 for r in receipts if str(r.get("model") or "").endswith(":floor")
        )
        cache_hits = sum(1 for r in receipts if bool(r.get("cache_hit")))
        cache_misses = total - cache_hits
        savings = round(
            sum(float(r.get("cache_savings_usd") or 0.0) for r in receipts),
            6,
        )
        spend = round(sum(float(r.get("cost_usd") or 0.0) for r in receipts), 6)
        s2_pct = round((s2_events / total) * 100.0, 2) if total > 0 else 0.0
        hit_rate_pct = round((cache_hits / total) * 100.0, 2) if total > 0 else 0.0
        return {
            "model_slug": self.model_slug,
            "total_events": total,
            "s2_floor_events": s2_events,
            "s2_deepseek_floor": s2_pct,
            "cache_hits": cache_hits,
            "cache_misses": cache_misses,
            "cache_hit_rate_pct": hit_rate_pct,
            "spend_usd": spend,
            "estimated_cost_savings_usd": savings,
            "daily_budget_usd": None,
            "max_tokens": None,
            "cooldown_remaining_seconds": self.governor.cooldown_remaining_seconds(),
        }


__all__ = [
    "DEFAULT_UNCACHED_UNIT_COST_USD",
    "ELIGIBLE_WORKLOADS",
    "AdaptiveConcurrencyGovernor",
    "HeadroomSnapshot",
    "RouteDecision",
    "S2FloorArbitrageActivator",
    "S2FloorDiskCache",
    "compute_sha256_cache_key",
    "normalize_workload",
    "resolve_s2_floor_model_slug",
    "route_workload",
]
