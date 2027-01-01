"""Live S2 :floor cost/latency arbitrage decision verifier.

Verifies S2 :floor routing decisions against:
- Dynamic banned-model rules resolved via ``config_loader`` (zero hardcoded lists).
- Live fallback SLOs (latency, unit cost, fallback health).
- Crash-safe atomic verification receipts via ``fractalpus.fs_atomic.atomic_write_json``.

Contains zero static/invented concurrency caps.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus._paths import load_plugin_script
from fractalpus.fs_atomic import atomic_write_json

__all__ = [
    "ArbitrageSLOPolicy",
    "ArbitrageVerificationResult",
    "check_model_allowed",
    "verify_s2_arbitrage_decision",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class ArbitrageSLOPolicy:
    """Live SLO constraints for an S2 :floor arbitrage decision."""

    max_latency_ms: float | None = None
    max_cost_usd: float | None = None
    require_fallback_healthy: bool = True


@dataclass(frozen=True)
class ArbitrageVerificationResult:
    """Structured result emitted by :func:`verify_s2_arbitrage_decision`."""

    ok: bool
    model_slug: str
    workload: str
    banned_model: bool
    slo_violations: tuple[str, ...]
    fallback_healthy: bool
    latency_ms: float | None
    cost_usd: float | None
    verified_utc: str
    reason: str
    receipt_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "model_slug": self.model_slug,
            "workload": self.workload,
            "banned_model": self.banned_model,
            "slo_violations": list(self.slo_violations),
            "fallback_healthy": self.fallback_healthy,
            "latency_ms": self.latency_ms,
            "cost_usd": self.cost_usd,
            "verified_utc": self.verified_utc,
            "reason": self.reason,
            "receipt_path": self.receipt_path,
        }


def _load_config_for_repo(repo_root: Path | str | None = None) -> tuple[Any, dict[str, Any]]:
    config_loader = load_plugin_script("config_loader")
    cfg: dict[str, Any] = {}
    if hasattr(config_loader, "load_config"):
        root = Path(repo_root) if repo_root is not None else Path.cwd()
        try:
            loaded = config_loader.load_config(repo_root=root)
        except TypeError:
            loaded = config_loader.load_config()
        if isinstance(loaded, Mapping):
            cfg = dict(loaded)
    return config_loader, cfg


def check_model_allowed(
    model_slug: str,
    *,
    repo_root: Path | str | None = None,
) -> tuple[bool, str]:
    """Check ``model_slug`` against dynamic banned-model rules from ``config_loader``."""
    slug = str(model_slug or "").strip()
    if not slug:
        return False, "empty_model_slug"

    config_loader, cfg = _load_config_for_repo(repo_root)
    if hasattr(config_loader, "is_model_banned"):
        try:
            banned_result = config_loader.is_model_banned(slug, cfg=cfg)
        except TypeError:
            banned_result = config_loader.is_model_banned(slug)
        if isinstance(banned_result, tuple):
            banned = bool(banned_result[0])
            matched = banned_result[1] if len(banned_result) > 1 else None
        else:
            banned = bool(banned_result)
            matched = None
        if banned:
            detail = f"{slug}:{matched}" if matched else slug
            return False, f"model_banned_by_config:{detail}"

    if hasattr(config_loader, "resolve_banned_substrings"):
        try:
            substrings = config_loader.resolve_banned_substrings(cfg=cfg)
        except TypeError:
            substrings = config_loader.resolve_banned_substrings()
        lowered = slug.lower()
        for sub in substrings or ():
            token = str(sub or "").strip().lower()
            if token and token in lowered:
                return False, f"model_matches_banned_substring:{token}"

    return True, "model_allowed"


def verify_s2_arbitrage_decision(
    *,
    model_slug: str,
    workload: str,
    latency_ms: float | None = None,
    cost_usd: float | None = None,
    fallback_healthy: bool = True,
    policy: ArbitrageSLOPolicy | None = None,
    repo_root: Path | str | None = None,
    receipt_path: Path | str | None = None,
    extra: Mapping[str, Any] | None = None,
) -> ArbitrageVerificationResult:
    """Verify an S2 :floor arbitrage decision and optionally persist an atomic receipt."""
    active_policy = policy or ArbitrageSLOPolicy()
    allowed, model_reason = check_model_allowed(model_slug, repo_root=repo_root)
    banned = not allowed

    violations: list[str] = []
    if banned:
        violations.append(model_reason)

    if active_policy.require_fallback_healthy and not fallback_healthy:
        violations.append("fallback_unhealthy")

    if (
        latency_ms is not None
        and active_policy.max_latency_ms is not None
        and float(latency_ms) > float(active_policy.max_latency_ms)
    ):
        violations.append(
            f"latency_slo_exceeded:{float(latency_ms):.2f}>{float(active_policy.max_latency_ms):.2f}"
        )

    if (
        cost_usd is not None
        and active_policy.max_cost_usd is not None
        and float(cost_usd) > float(active_policy.max_cost_usd)
    ):
        violations.append(
            f"cost_slo_exceeded:{float(cost_usd):.6f}>{float(active_policy.max_cost_usd):.6f}"
        )

    ok = not violations
    reason = "verified_ok" if ok else ";".join(violations)
    saved_path: str | None = None
    verified_utc = _utc_now_iso()

    result = ArbitrageVerificationResult(
        ok=ok,
        model_slug=str(model_slug or "").strip(),
        workload=str(workload or "").strip(),
        banned_model=banned,
        slo_violations=tuple(violations),
        fallback_healthy=bool(fallback_healthy),
        latency_ms=float(latency_ms) if latency_ms is not None else None,
        cost_usd=float(cost_usd) if cost_usd is not None else None,
        verified_utc=verified_utc,
        reason=reason,
        receipt_path=str(receipt_path) if receipt_path is not None else None,
    )

    if receipt_path is not None:
        target = Path(receipt_path)
        payload = result.to_dict()
        if extra:
            payload["extra"] = dict(extra)
        atomic_write_json(target, payload)
        saved_path = str(target)
        result = ArbitrageVerificationResult(
            ok=result.ok,
            model_slug=result.model_slug,
            workload=result.workload,
            banned_model=result.banned_model,
            slo_violations=result.slo_violations,
            fallback_healthy=result.fallback_healthy,
            latency_ms=result.latency_ms,
            cost_usd=result.cost_usd,
            verified_utc=result.verified_utc,
            reason=result.reason,
            receipt_path=saved_path,
        )

    return result
