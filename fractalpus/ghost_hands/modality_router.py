"""Deterministic-first 4-tier Ghost Hands modality router and ModalityRouter adapters."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import hashlib
import inspect
import json
import logging
import math
import os
import threading
import time
from enum import IntEnum
from typing import Any
from urllib.parse import urlparse

try:
    from fractalpus.ghost_hands.blood_browser_adapter import (
        EscalationReason,
        TierAffinityCache,
    )
except ImportError:
    EscalationReason = None  # type: ignore[assignment,misc]
    TierAffinityCache = None  # type: ignore[assignment,misc]

from fractalpus.budget.ledger import (
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.ghost_hands.element_store import ElementSearchHit, ElementStore
from fractalpus.ghost_hands.errors import (
    AuthGateError,
    BudgetExhaustedError,
    GhostHandsError,
    PermissionDeniedError,
    RetryableUIError,
    TerminalUIError,
    is_budget_error,
    is_retryable_error,
    is_terminal_error,
)
from fractalpus.ghost_hands.grounding_cascade import (
    EXECUTION_KIND_HOSTED_JEV,
    EXECUTION_KIND_LOCAL,
)
from fractalpus.ghost_hands.native_bridge import NativeBridge
from fractalpus.ghost_hands.pool_scheduler import PoolScheduler
from fractalpus.ghost_hands.tier_policy import TierPolicy
from fractalpus.modality_router import (
    ModalityAdapter,
    ModalityAttemptResult,
    ModalityOutcome,
    ModalityRouteRequest,
    ModalityTier,
)

__all__ = [
    "JEV_MODEL_ID",
    "JEV_STD_2027_INPUT_USD_PER_1M_TOKENS",
    "JEV_STD_2027_OUTPUT_USD_PER_1M_TOKENS",
    "JEV_TEXT_CALL_COST_USD",
    "JEV_VISION_CALL_COST_USD",
    "JEV_PYRAMID_7TILE_COST_USD",
    "estimate_jev_cost_usd",
    "is_hosted_jev_configured",
    "GhostHandsTier",
    "GhostHandsRouteStats",
    "GhostHandsRouteResult",
    "GhostHandsModalityRouter",
    "make_modality_router_adapters",
    "build_ghost_hands_facade",
]

def _resolve_jev_model_id() -> str:
    """Resolve the hosted Jev model slug from scripts.config_loader SSOT."""
    try:
        from scripts import config_loader as cfg_mod

        slug = getattr(cfg_mod, "MODEL_SLUG_JEV_1_16_0", None)
        if isinstance(slug, str) and slug.strip():
            return slug.strip()
        for cfg_name in ("DEFAULT_CONFIG", "_FALLBACK_DEFAULTS"):
            default_cfg = getattr(cfg_mod, cfg_name, None)
            if isinstance(default_cfg, Mapping):
                jev_cfg = default_cfg.get("jev")
                if isinstance(jev_cfg, Mapping):
                    model = jev_cfg.get("model")
                    if isinstance(model, str) and model.strip():
                        return model.strip()
    except Exception:
        pass
    return "jev-1.16.0"


JEV_MODEL_ID = _resolve_jev_model_id()
JEV_STD_2027_INPUT_USD_PER_1M_TOKENS = TYPESAFE_STD_2027_INPUT_USD_PER_1M
JEV_STD_2027_OUTPUT_USD_PER_1M_TOKENS = TYPESAFE_STD_2027_OUTPUT_USD_PER_1M
JEV_TEXT_CALL_COST_USD = 0.000032
JEV_VISION_CALL_COST_USD = 0.000234
JEV_PYRAMID_7TILE_COST_USD = 0.000310


def is_hosted_jev_configured() -> bool:
    """Return True when a hosted Jev API key is configured in the environment."""
    return bool(
        (os.environ.get("JEV_API_KEY") or os.environ.get("SYSTEMONE_API_KEY") or "").strip()
    )


def estimate_jev_cost_usd(input_tokens: int, output_tokens: int = 0) -> float:
    """Estimate hosted jev-1.16.0 TypeSafe Std 2027 cost in USD."""
    if isinstance(input_tokens, bool) or not isinstance(input_tokens, int) or input_tokens < 0:
        raise ValueError(f"input_tokens must be a non-negative int, got {input_tokens!r}")
    if isinstance(output_tokens, bool) or not isinstance(output_tokens, int) or output_tokens < 0:
        raise ValueError(f"output_tokens must be a non-negative int, got {output_tokens!r}")
    cost = estimate_hosted_jev_cost_usd(input_tokens, output_tokens)
    assert cost is not None
    return float(cost)

logger = logging.getLogger(__name__)


def _emit_modality_router_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Any | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.ghost_hands.modality_router"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"ghost_hands_modality:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None

_STICKY_AUTH_FLAGS: tuple[str, ...] = (
    "challenge_detected",
    "captcha_detected",
    "auth_required",
    "mfa_required",
    "login_required",
)
_PRIVILEGED_POLICY_KEYS: frozenset[str] = frozenset(
    {"is_local_or_staging", "copilot_armed", "allow_all_origins"}
)


def _normalize_escalation_reason(reason: Any) -> Any:
    """Normalize reason values for ``TierAffinityCache.record()``."""
    if EscalationReason is None:
        if reason is None:
            return "NONE"
        val = getattr(reason, "value", None)
        if isinstance(val, str):
            return "NONE" if val.strip().upper() in {"", "NONE"} else val
        s = str(reason).strip()
        return "NONE" if s.upper() in {"", "NONE"} else s
    if isinstance(reason, EscalationReason):
        return reason
    if reason is None:
        return EscalationReason.NONE
    raw = str(getattr(reason, "value", reason) or "").strip()
    if not raw or raw.upper() == "NONE":
        return EscalationReason.NONE
    lower = raw.lower()
    for member in EscalationReason:
        if member.value == lower or member.name.lower() == lower:
            return member
    return raw


class _LocalTierAffinityCache:
    """Lightweight local fallback for TierAffinityCache when L2-B is not installed."""

    def __init__(self, default_ttl_sec: float = 300.0) -> None:
        self._default_ttl_sec = float(default_ttl_sec)
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str], dict[str, Any]] = {}

    @staticmethod
    def _normalize_key(origin: str, route_pattern: str = "/") -> tuple[str, str]:
        raw = str(origin or "").strip()
        parsed = urlparse(raw)
        if parsed.scheme and parsed.netloc:
            norm_origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
        else:
            norm_origin = raw.lower()
        norm_route = (route_pattern or "/").strip() or "/"
        if not norm_route.startswith("/"):
            norm_route = "/" + norm_route
        return norm_origin, norm_route

    def lookup(
        self,
        origin: str,
        route_pattern: str = "/",
        *,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        key = self._normalize_key(origin, route_pattern)
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if ts >= entry["expires_at"]:
                self._entries.pop(key, None)
                return None
            return dict(entry)

    def record(
        self,
        origin: str,
        route_pattern: str = "/",
        *,
        tier: str,
        reason: Any = "NONE",
        ttl_sec: float | None = None,
        now: float | None = None,
    ) -> None:
        key = self._normalize_key(origin, route_pattern)
        ts = time.monotonic() if now is None else float(now)
        ttl = self._default_ttl_sec if ttl_sec is None else float(ttl_sec)
        norm_reason = _normalize_escalation_reason(reason)
        with self._lock:
            self._entries[key] = {
                "origin": key[0],
                "route_pattern": key[1],
                "tier": str(tier),
                "engine_tier": str(tier),
                "reason": norm_reason,
                "expires_at": ts + ttl,
            }

    def should_route_tier2(
        self,
        origin: str,
        route_pattern: str = "/",
        *,
        now: float | None = None,
    ) -> tuple[bool, Any]:
        entry = self.lookup(origin, route_pattern, now=now)
        if entry is None:
            return False, "NONE"
        tier_norm = str(entry.get("tier", entry.get("engine_tier", ""))).strip().lower()
        reason = entry.get("reason", "NONE")
        reason_norm = str(getattr(reason, "value", reason) or "").strip().upper()
        if tier_norm in {"tier2", "tier_2", "chromium_tier2", "chrome_tier2"} or (
            reason_norm not in {"", "NONE"}
        ):
            return True, reason
        return False, "NONE"

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


def _unpack_should_route_tier2(raw: Any) -> tuple[bool, str]:
    """Normalize TierAffinityCache.should_route_tier2() return values (tuple or bool)."""
    if isinstance(raw, tuple) and len(raw) == 2:
        flag, reason = raw
        reason_str = (
            str(reason.value) if hasattr(reason, "value") else str(reason or "")
        )
        return bool(flag), reason_str
    return bool(raw), ""


def _engine_field(result: Any, name: str, default: Any = None) -> Any:
    if isinstance(result, Mapping):
        return result.get(name, default)
    return getattr(result, name, default)


def _completed_fetch(result: Any, target_url: str) -> bool:
    """Require a successful response for this request and nonempty browser output."""
    if _engine_field(result, "ok") is not True:
        return False
    flags = ("error", "dry_run", "skipped", "mocked", "abstained")
    if any(_engine_field(result, flag) for flag in flags):
        return False
    if _engine_field(result, "url") != target_url:
        return False
    status = _engine_field(result, "status_code", _engine_field(result, "http_status"))
    if not isinstance(status, int) or not 200 <= status < 300:
        return False
    for field in ("markdown", "html", "text", "body", "tree", "elements"):
        content = _engine_field(result, field)
        if isinstance(content, str) and content.strip():
            return True
    return False


def _extract_engine_escalation(res: Any) -> tuple[bool, str]:
    """Return (escalate, reason_str) from a Tier-0/1 engine router result."""
    req_t2 = bool(_engine_field(res, "requires_tier2"))
    req_tb = bool(_engine_field(res, "requires_tier_b_pause"))
    raw_reason = _engine_field(res, "escalation_reason", "")

    if raw_reason is None:
        reason_str = ""
    elif hasattr(raw_reason, "value"):
        reason_str = str(raw_reason.value)
    else:
        reason_str = str(raw_reason)

    has_reason = bool(reason_str) and reason_str.upper() != "NONE"
    reason = _normalize_escalation_reason(reason_str)
    if req_tb or getattr(reason, "requires_human", False):
        raise AuthGateError("Browser escalation requires human authorization")
    if req_t2 or has_reason:
        if not getattr(reason, "permits_tier2", False):
            raise PermissionDeniedError("Browser escalation lacks a permitted capability reason.")
        return True, reason_str
    return False, ""


class GhostHandsTier(IntEnum):
    """Ordered Computer Use Layer tiers from cached locator to vision fallback."""

    CACHED_LOCATOR = 0
    A11Y_TREE = 1
    STRUCTURED_DOM = 2
    VISION_FALLBACK = 3


@dataclass
class GhostHandsRouteStats:
    """Telemetry snapshot recorded for a single Ghost Hands routing invocation."""

    selected_tier: GhostHandsTier | None = None
    attempts: int = 0
    tier0_calls: int = 0
    tier1_calls: int = 0
    tier2_calls: int = 0
    tier3_calls: int = 0
    retries: int = 0
    escalations: int = 0
    element_hit: bool = False
    cache_skipped: bool = False
    terminal_error: str | None = None
    budget_exhausted: bool = False
    estimated_cost_usd: float = 0.0
    execution_kind: str = EXECUTION_KIND_LOCAL
    demoted_to_cli_fs: bool = False
    cerebellum_playbook_id: str | None = None
    engine_tier: str = ""
    escalation_reason: str = ""
    tier_affinity_hit: bool = False
    tier01_engine_calls: int = 0
    tier2_engine_calls: int = 0
    vision_s1_first_class: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable copy of the route telemetry."""
        return {
            "selected_tier": (
                int(self.selected_tier) if self.selected_tier is not None else None
            ),
            "selected_tier_name": (
                self.selected_tier.name if self.selected_tier is not None else None
            ),
            "attempts": self.attempts,
            "tier0_calls": self.tier0_calls,
            "tier1_calls": self.tier1_calls,
            "tier2_calls": self.tier2_calls,
            "tier3_calls": self.tier3_calls,
            "retries": self.retries,
            "escalations": self.escalations,
            "element_hit": self.element_hit,
            "cache_skipped": self.cache_skipped,
            "terminal_error": self.terminal_error,
            "budget_exhausted": self.budget_exhausted,
            "estimated_cost_usd": self.estimated_cost_usd,
            "execution_kind": self.execution_kind,
            "demoted_to_cli_fs": self.demoted_to_cli_fs,
            "cerebellum_playbook_id": self.cerebellum_playbook_id,
            "engine_tier": self.engine_tier,
            "escalation_reason": self.escalation_reason,
            "tier_affinity_hit": self.tier_affinity_hit,
            "tier01_engine_calls": self.tier01_engine_calls,
            "tier2_engine_calls": self.tier2_engine_calls,
            "vision_s1_first_class": self.vision_s1_first_class,
        }


@dataclass
class GhostHandsRouteResult:
    """Result returned by :meth:`GhostHandsModalityRouter.route`."""

    selected_tier: GhostHandsTier | None
    value: Any
    stats: GhostHandsRouteStats
    element_hit: ElementSearchHit | None = None
    error: Exception | None = None

    @property
    def success(self) -> bool:
        if self.error is not None or self.selected_tier is None:
            return False
        if isinstance(self.value, dict) and (
            self.value.get("ok") is False or bool(self.value.get("abstained", False))
        ):
            return False
        return True

    @property
    def attempts(self) -> int:
        return self.stats.attempts

    @property
    def tier0_calls(self) -> int:
        return self.stats.tier0_calls

    @property
    def tier1_calls(self) -> int:
        return self.stats.tier1_calls

    @property
    def tier2_calls(self) -> int:
        return self.stats.tier2_calls

    @property
    def tier3_calls(self) -> int:
        return self.stats.tier3_calls

    @property
    def retries(self) -> int:
        return self.stats.retries

    @property
    def escalations(self) -> int:
        return self.stats.escalations


def _attach_route_stats(exc: BaseException, stats: GhostHandsRouteStats) -> None:
    """Attach route telemetry to GhostHandsError.details without overwriting existing data."""
    if isinstance(exc, GhostHandsError):
        exc.details.setdefault("route_stats", stats.to_dict())


def _has_bridge_transport(bridge: NativeBridge) -> bool:
    """Return True if *bridge* has a handler or stdio stream transport configured."""
    return bridge._transport_handler is not None or (
        bridge._stdin_stream is not None and bridge._stdout_stream is not None
    )


class GhostHandsModalityRouter:
    """Routes UI queries across Tier 0-3 with origin pinning, leases, and budgets."""

    def __init__(
        self,
        element_store: ElementStore,
        native_bridge: NativeBridge,
        pool_scheduler: PoolScheduler,
        *,
        tier0_executor: Callable[[ElementSearchHit, dict[str, Any]], Any] | None = None,
        a11y_handler: Callable[[str, str, str, str, dict[str, Any]], Any] | None = None,
        dom_handler: Callable[[str, str, str, str, dict[str, Any]], Any] | None = None,
        vision_handler: Callable[[str, str, str, str, dict[str, Any]], Any] | None = None,
        vision_pyramid: Any | None = None,
        tier_policy: TierPolicy | None = None,
        cerebellum_runner: Any | None = None,
        demotion_handler: Callable[..., Any] | None = None,
        cerebellum_handler: Callable[..., Any] | None = None,
        engine_tier_router: Callable[..., Any] | None = None,
        affinity_cache: Any | None = None,
        enable_tier0_writeback: bool = True,
        default_min_confidence: float = 0.80,
        tier3_estimated_cost_usd: float = JEV_VISION_CALL_COST_USD,
        worker_id_default: str = "ghost_hands-worker",
        prefer_vision_s1: bool | None = None,
    ) -> None:
        self.element_store = element_store
        self.native_bridge = native_bridge
        self.pool_scheduler = pool_scheduler
        self.tier0_executor = tier0_executor
        self.a11y_handler = a11y_handler
        self.dom_handler = dom_handler
        self.vision_pyramid = vision_pyramid
        self.tier_policy = tier_policy
        self.cerebellum_runner = cerebellum_runner
        self.demotion_handler = (
            demotion_handler if demotion_handler is not None else cerebellum_handler
        )
        self.engine_tier_router = engine_tier_router
        if affinity_cache is not None:
            self.affinity_cache = affinity_cache
        elif TierAffinityCache is not None:
            self.affinity_cache = TierAffinityCache()
        else:
            self.affinity_cache = _LocalTierAffinityCache()
        self.enable_tier0_writeback = bool(enable_tier0_writeback)
        if vision_handler is None and vision_pyramid is not None:
            from fractalpus.ghost_hands.jev_vision_pyramid import make_jev_vision_handler

            self.vision_handler = make_jev_vision_handler(
                vision_pyramid,
                element_store=self.element_store,
                writeback_tier0=self.enable_tier0_writeback,
            )
        else:
            self.vision_handler = vision_handler
        self.default_min_confidence = float(default_min_confidence)
        self.tier3_estimated_cost_usd = float(tier3_estimated_cost_usd)
        self.worker_id_default = worker_id_default
        self.prefer_vision_s1 = prefer_vision_s1

        self._stats_lock = threading.Lock()
        self._last_stats: GhostHandsRouteStats | None = None

    @property
    def last_stats(self) -> GhostHandsRouteStats | None:
        """Return the telemetry object from the most recent route() call."""
        with self._stats_lock:
            return self._last_stats

    @property
    def last_route_summary(self) -> dict[str, Any] | None:
        """Return a dict snapshot of the most recent route() call telemetry."""
        with self._stats_lock:
            stats = self._last_stats
            return stats.to_dict() if stats is not None else None

    @property
    def last_route_metrics(self) -> dict[str, Any] | None:
        """Alias for :attr:`last_route_summary`."""
        return self.last_route_summary

    def _set_last_stats(self, stats: GhostHandsRouteStats) -> None:
        with self._stats_lock:
            self._last_stats = stats

    def route(
        self,
        query: str,
        *,
        app_origin: str,
        route_pattern: str = "/",
        viewport_hash: str = "",
        worker_id: str | None = None,
        params: dict[str, Any] | None = None,
        min_confidence: float | None = None,
        allow_free_tiers: bool = True,
        allow_vision: bool = True,
        estimated_cost_usd: float | None = None,
        lease_ttl_sec: float = 30.0,
        action: str | None = None,
        surface: str = "browser",
        prefer_vision_s1: bool | None = None,
        _prechecked_policy: bool = False,
    ) -> GhostHandsRouteResult:
        """Route *query* across deterministic Tiers 0-2 and optional paid Tier 3."""
        consumer_id = "fractalpus.ghost_hands.ghost_hands.modality_consumer"
        activation_mechanism = "fractalpus/ghost_hands/ghost_hands.py:act_universal"
        norm_surface = surface or "browser"
        raw_q = "" if query is None else str(query)
        q_hash = hashlib.sha256(raw_q.encode("utf-8", errors="replace")).hexdigest()[:12]
        before = f"unrouted:{norm_surface}:len={len(raw_q)}:sha={q_hash}"
        try:
            res = self._route_impl(
                query,
                app_origin=app_origin,
                route_pattern=route_pattern,
                viewport_hash=viewport_hash,
                worker_id=worker_id,
                params=params,
                min_confidence=min_confidence,
                allow_free_tiers=allow_free_tiers,
                allow_vision=allow_vision,
                estimated_cost_usd=estimated_cost_usd,
                lease_ttl_sec=lease_ttl_sec,
                action=action,
                surface=surface,
                prefer_vision_s1=prefer_vision_s1,
                _prechecked_policy=_prechecked_policy,
            )
        except Exception as exc:
            expected_gate = isinstance(
                exc,
                (
                    AuthGateError,
                    BudgetExhaustedError,
                    PermissionDeniedError,
                    TerminalUIError,
                ),
            )
            _emit_modality_router_decision_effect(
                action="route",
                consumer_id=consumer_id,
                activation_mechanism=activation_mechanism,
                before=before,
                after=f"raised:{type(exc).__name__}",
                receipt_id=f"route_err:{type(exc).__name__}:{time.time_ns()}",
                effective=False,
                crashed=not expected_gate,
                detail={
                    "error_type": type(exc).__name__,
                    "expected_gate": expected_gate,
                    "surface": norm_surface,
                    "query_len": len(raw_q),
                    "query_sha256_prefix": q_hash,
                },
            )
            raise

        eff = bool(res.success and res.selected_tier is not None)
        tier_name = (
            res.selected_tier.name if res.selected_tier is not None else "none"
        )
        after = (
            f"tier:{tier_name}"
            if eff
            else f"unmatched:{type(res.error).__name__ if res.error else 'none'}"
        )
        _emit_modality_router_decision_effect(
            action="route",
            consumer_id=consumer_id,
            activation_mechanism=activation_mechanism,
            before=before,
            after=after,
            receipt_id=f"route:{tier_name}:{res.stats.attempts}:{time.time_ns()}",
            effective=eff,
            crashed=False,
            detail={
                "selected_tier": tier_name,
                "attempts": res.stats.attempts,
                "engine_tier": res.stats.engine_tier,
                "demoted_to_cli_fs": bool(res.stats.demoted_to_cli_fs),
                "surface": norm_surface,
                "query_len": len(raw_q),
                "query_sha256_prefix": q_hash,
            },
        )
        return res

    def _route_impl(
        self,
        query: str,
        *,
        app_origin: str,
        route_pattern: str = "/",
        viewport_hash: str = "",
        worker_id: str | None = None,
        params: dict[str, Any] | None = None,
        min_confidence: float | None = None,
        allow_free_tiers: bool = True,
        allow_vision: bool = True,
        estimated_cost_usd: float | None = None,
        lease_ttl_sec: float = 30.0,
        action: str | None = None,
        surface: str = "browser",
        prefer_vision_s1: bool | None = None,
        _prechecked_policy: bool = False,
    ) -> GhostHandsRouteResult:
        """Internal routing implementation wrapped by :meth:`route`."""
        stats = GhostHandsRouteStats()
        self._set_last_stats(stats)

        wid = worker_id if worker_id is not None else self.worker_id_default
        effective_surface = "browser" if surface is None else str(surface).strip().lower()
        req_params: dict[str, Any] = dict(params) if params is not None else {}
        for priv_key in _PRIVILEGED_POLICY_KEYS:
            req_params.pop(priv_key, None)
        if (
            effective_surface not in {"desktop", "computer"}
            and str(req_params.get("desktop_tier") or "").strip().lower() != "foreground_copilot"
            and "arm_foreground_copilot" not in req_params
        ):
            req_params.pop("desktop_tier", None)

        raw_policy_ctx = req_params.get("policy_context")
        sanitized_policy_ctx: dict[str, Any] = {}
        if isinstance(raw_policy_ctx, Mapping):
            has_arm_copilot = (
                "arm_foreground_copilot" in req_params
                or "arm_foreground_copilot" in raw_policy_ctx
            )
            for key, val in raw_policy_ctx.items():
                if key in _PRIVILEGED_POLICY_KEYS or key == "policy_context":
                    continue
                if (
                    key == "desktop_tier"
                    and effective_surface not in {"desktop", "computer"}
                    and str(val).strip().lower() != "foreground_copilot"
                    and not has_arm_copilot
                ):
                    continue
                sanitized_policy_ctx[key] = val
            req_params["policy_context"] = sanitized_policy_ctx

        try:
            normalized_origin = self.native_bridge.validate_origin(app_origin)
            if self.tier_policy is not None and not _prechecked_policy:
                effective_action = (
                    action
                    if action is not None and action != ""
                    else str(req_params.get("action") or "browse")
                )
                policy_ctx = {
                    k: v for k, v in req_params.items() if k != "policy_context"
                }
                if sanitized_policy_ctx:
                    policy_ctx.update(sanitized_policy_ctx)
                for flag in _STICKY_AUTH_FLAGS:
                    if req_params.get(flag):
                        policy_ctx[flag] = True
                base_origin = normalized_origin.rstrip("/")
                clean_route = str(route_pattern or "").strip()
                if clean_route and clean_route != "/":
                    if clean_route.startswith("/"):
                        policy_target = f"{base_origin}{clean_route}"
                    elif clean_route.startswith(("?", "#")):
                        policy_target = f"{base_origin}/{clean_route}"
                    else:
                        policy_target = f"{base_origin}/{clean_route}"
                else:
                    policy_target = normalized_origin
                self.tier_policy.enforce(
                    effective_action,
                    policy_target,
                    surface=effective_surface,
                    context=policy_ctx,
                    raise_on_tier_b=True,
                )
        except Exception as exc:
            if isinstance(exc, TerminalUIError) or is_terminal_error(exc):
                stats.terminal_error = type(exc).__name__
                _attach_route_stats(exc, stats)
            raise

        # An engine selection is only a plan. Credit follows a completed fetch.
        pending_dom_url = None
        if effective_surface == "browser":
            target_url = str(req_params.get("url") or normalized_origin or "")
            if target_url and self.affinity_cache is not None:
                should_route_tier2, aff_reason = _unpack_should_route_tier2(
                    self.affinity_cache.should_route_tier2(target_url)
                )
                if should_route_tier2:
                    cached_reason = _normalize_escalation_reason(aff_reason)
                    if getattr(cached_reason, "requires_human", False):
                        raise AuthGateError("Browser affinity requires human authorization")
                    if not getattr(cached_reason, "permits_tier2", False):
                        raise PermissionDeniedError("Browser affinity lacks a permitted capability reason.")
                    stats.tier_affinity_hit = True
                    stats.escalation_reason = aff_reason
                    pending_dom_url = target_url
                elif self.engine_tier_router is not None:
                    engine = self.engine_tier_router
                    try:
                        if callable(getattr(engine, "fetch", None)):
                            engine_res = engine.fetch(target_url)
                        else:
                            # Bind before invoking. Retrying after an internal TypeError
                            # would perform a second, unaccounted browser operation.
                            try:
                                inspect.signature(engine).bind(
                                    target_url, query=query, params=req_params
                                )
                            except (TypeError, ValueError):
                                engine_res = engine(target_url)
                            else:
                                engine_res = engine(target_url, query=query, params=req_params)
                        escalate, reason_str = _extract_engine_escalation(engine_res)
                    except TerminalUIError as exc:
                        stats.terminal_error = type(exc).__name__
                        _attach_route_stats(exc, stats)
                        raise
                    except RetryableUIError as exc:
                        escalate, reason_str = True, type(exc).__name__

                    if escalate:
                        stats.escalations += 1
                        stats.escalation_reason = reason_str
                        pending_dom_url = target_url
                    elif not _completed_fetch(engine_res, target_url):
                        return GhostHandsRouteResult(
                            None, None, stats, error=GhostHandsError("Unverified Blood browser response")
                        )
                    else:
                        self.affinity_cache.record(target_url, "/", tier="blood_tier0")
                        stats.engine_tier = "blood_tier0"
                        stats.tier01_engine_calls += 1
                        stats.attempts += 1
                        stats.selected_tier = GhostHandsTier.CACHED_LOCATOR
                        return GhostHandsRouteResult(GhostHandsTier.CACHED_LOCATOR, engine_res, stats)

        min_conf = (
            self.default_min_confidence
            if min_confidence is None
            else float(min_confidence)
        )
        cost = (
            self.tier3_estimated_cost_usd
            if estimated_cost_usd is None
            else float(estimated_cost_usd)
        )
        last_error: Exception | None = None
        eff_prefer_vision = (
            self.prefer_vision_s1 if prefer_vision_s1 is None else prefer_vision_s1
        )
        vision_attempted = False

        def _try_vision_tier(*, first_class: bool = False) -> GhostHandsRouteResult | None:
            nonlocal last_error, vision_attempted
            if not (allow_vision and self.vision_handler is not None) or vision_attempted:
                return None
            vision_attempted = True
            if first_class:
                stats.vision_s1_first_class = True
            vision_handler = self.vision_handler

            def _run_t3() -> Any:
                stats.attempts += 1
                stats.tier3_calls += 1
                stats.execution_kind = EXECUTION_KIND_HOSTED_JEV
                return vision_handler(
                    query,
                    normalized_origin,
                    route_pattern,
                    viewport_hash,
                    req_params,
                )

            try:
                value = self.pool_scheduler.execute(
                    wid,
                    normalized_origin,
                    int(GhostHandsTier.VISION_FALLBACK),
                    _run_t3,
                    estimated_cost_usd=cost,
                    lease_ttl_sec=lease_ttl_sec,
                )
            except Exception as exc:
                if isinstance(exc, TerminalUIError) or is_terminal_error(exc):
                    stats.terminal_error = type(exc).__name__
                    _attach_route_stats(exc, stats)
                    raise
                if isinstance(exc, BudgetExhaustedError) or is_budget_error(exc):
                    stats.budget_exhausted = True
                    _attach_route_stats(exc, stats)
                    raise
                if isinstance(exc, RetryableUIError) or is_retryable_error(exc):
                    last_error = exc
                    return GhostHandsRouteResult(
                        selected_tier=None,
                        value=None,
                        stats=stats,
                        element_hit=None,
                        error=exc,
                    )
                raise

            abstained = isinstance(value, dict) and bool(value.get("abstained", False))
            explicit_ok_false = isinstance(value, dict) and value.get("ok") is False
            vision_unsuccessful = abstained or explicit_ok_false
            if not vision_unsuccessful:
                stats.selected_tier = GhostHandsTier.VISION_FALLBACK
            reported_cost = cost
            if isinstance(value, dict):
                raw_cost = value.get("estimated_cost_usd")
                if (
                    isinstance(raw_cost, (int, float))
                    and not isinstance(raw_cost, bool)
                    and math.isfinite(raw_cost)
                    and raw_cost >= 0.0
                ):
                    reported_cost = float(raw_cost)

                if (
                    self.enable_tier0_writeback
                    and not value.get("cache_written", False)
                    and not vision_unsuccessful
                    and (value.get("tier0_writeback", False) or self.vision_pyramid is not None)
                ):
                    bbox = value.get("bbox")
                    if (
                        isinstance(bbox, (tuple, list))
                        and len(bbox) == 4
                        and all(
                            isinstance(coord, int) and not isinstance(coord, bool)
                            for coord in bbox
                        )
                    ):
                        try:
                            raw_conf = value.get("confidence", min_conf)
                            conf = (
                                float(raw_conf)
                                if isinstance(raw_conf, (int, float))
                                and not isinstance(raw_conf, bool)
                                and math.isfinite(raw_conf)
                                else min_conf
                            )
                            self.element_store.upsert(
                                app_origin=normalized_origin,
                                route_pattern=route_pattern,
                                element_key=str(value.get("element_key") or query),
                                role_tag=str(value.get("role_tag") or "visual_target"),
                                attrs=json.dumps(
                                    {
                                        "source": str(value.get("source") or "tier3_vision"),
                                        "confidence": conf,
                                    },
                                    sort_keys=True,
                                ),
                                visible_text=str(
                                    value.get("visible_text") or value.get("label") or query
                                ),
                                bbox=(bbox[0], bbox[1], bbox[2], bbox[3]),
                                viewport_hash=viewport_hash,
                                locator=value.get("locator") or "",
                            )
                        except TypeError:
                            raise
                        except Exception as exc:
                            logger.warning(
                                "Tier-0 ElementStore write-back failed for origin=%s route=%s query=%r: %s",
                                normalized_origin,
                                route_pattern,
                                query,
                                exc,
                            )

            delta = reported_cost - cost
            if (
                delta != 0.0
                and hasattr(self.pool_scheduler, "_budget_lock")
                and hasattr(self.pool_scheduler, "_paid_spent_usd")
            ):
                with self.pool_scheduler._budget_lock:
                    self.pool_scheduler._paid_spent_usd = max(
                        0.0, self.pool_scheduler._paid_spent_usd + delta
                    )

            stats.estimated_cost_usd = reported_cost
            return GhostHandsRouteResult(
                selected_tier=None if vision_unsuccessful else GhostHandsTier.VISION_FALLBACK,
                value=value,
                stats=stats,
                element_hit=None,
                error=None,
            )

        # Explicit Vision-First S1 (ahead of free tiers).
        if (
            eff_prefer_vision is True
            and allow_vision
            and self.vision_handler is not None
            and not req_params.get("deterministic_first")
        ):
            vision_res = _try_vision_tier(first_class=True)
            if vision_res is not None and (vision_res.success or not allow_free_tiers):
                return vision_res
            if vision_res is not None and not vision_res.success and allow_free_tiers:
                stats.escalations += 1

        if allow_free_tiers:
            # Compiled Cerebellum / Demoted CLI-FS short-circuit ($0.00)
            short_circuit_fn: Callable[..., Any] | None = None
            if self.demotion_handler is not None:
                short_circuit_fn = self.demotion_handler
            elif self.cerebellum_runner is not None:
                if callable(self.cerebellum_runner):
                    short_circuit_fn = self.cerebellum_runner
                elif callable(getattr(self.cerebellum_runner, "try_route", None)):
                    short_circuit_fn = self.cerebellum_runner.try_route
                elif callable(getattr(self.cerebellum_runner, "match", None)):
                    short_circuit_fn = self.cerebellum_runner.match
                elif callable(getattr(self.cerebellum_runner, "replay", None)):
                    short_circuit_fn = self.cerebellum_runner.replay

            if short_circuit_fn is not None:
                def _run_demoted() -> Any:
                    res = short_circuit_fn(
                        query,
                        normalized_origin,
                        route_pattern,
                        viewport_hash,
                        req_params,
                    )
                    if res is not None:
                        stats.attempts += 1
                    return res

                try:
                    demoted_value = self.pool_scheduler.execute(
                        wid,
                        normalized_origin,
                        int(GhostHandsTier.CACHED_LOCATOR),
                        _run_demoted,
                        estimated_cost_usd=0.0,
                        lease_ttl_sec=lease_ttl_sec,
                    )
                except Exception as exc:
                    if isinstance(exc, TerminalUIError) or is_terminal_error(exc):
                        stats.terminal_error = type(exc).__name__
                        _attach_route_stats(exc, stats)
                        raise
                    if isinstance(exc, BudgetExhaustedError) or is_budget_error(exc):
                        stats.budget_exhausted = True
                        _attach_route_stats(exc, stats)
                        raise
                    if isinstance(exc, RetryableUIError) or is_retryable_error(exc):
                        stats.escalations += 1
                        last_error = exc
                    else:
                        raise
                else:
                    if demoted_value is not None:
                        playbook_id: str | None = None
                        if isinstance(demoted_value, Mapping):
                            raw_pid = (
                                demoted_value.get("playbook_id")
                                or demoted_value.get("cerebellum_playbook_id")
                            )
                            if raw_pid:
                                playbook_id = str(raw_pid)
                        elif hasattr(demoted_value, "playbook_id"):
                            raw_pid = getattr(demoted_value, "playbook_id", None)
                            if raw_pid:
                                playbook_id = str(raw_pid)

                        stats.execution_kind = EXECUTION_KIND_LOCAL
                        stats.estimated_cost_usd = 0.0
                        stats.demoted_to_cli_fs = True
                        stats.cerebellum_playbook_id = playbook_id
                        stats.selected_tier = GhostHandsTier.CACHED_LOCATOR
                        return GhostHandsRouteResult(
                            selected_tier=GhostHandsTier.CACHED_LOCATOR,
                            value=demoted_value,
                            stats=stats,
                            element_hit=None,
                            error=None,
                        )

            # Tier 0: CACHED_LOCATOR ($0.00)
            hit = self.element_store.lookup_tier0(
                query,
                app_origin=normalized_origin,
                route_pattern=route_pattern,
                viewport_hash=viewport_hash,
                min_confidence=min_conf,
            )
            if hit is None:
                stats.cache_skipped = True
                # Auto Vision-First S1 when hosted Jev is configured and no deterministic handlers exist.
                if (
                    eff_prefer_vision is None
                    and is_hosted_jev_configured()
                    and allow_vision
                    and self.vision_handler is not None
                    and not req_params.get("deterministic_first")
                    and self.a11y_handler is None
                    and self.dom_handler is None
                ):
                    vision_res = _try_vision_tier(first_class=True)
                    if vision_res is not None and vision_res.success:
                        return vision_res
            else:
                def _run_t0() -> Any:
                    stats.attempts += 1
                    stats.tier0_calls += 1
                    if self.tier0_executor is not None:
                        return self.tier0_executor(hit, req_params)
                    return {
                        "locator": hit.record.locator,
                        "bbox": hit.record.bbox,
                        "element_key": hit.record.element_key,
                    }

                try:
                    value = self.pool_scheduler.execute(
                        wid,
                        normalized_origin,
                        int(GhostHandsTier.CACHED_LOCATOR),
                        _run_t0,
                        estimated_cost_usd=0.0,
                        lease_ttl_sec=lease_ttl_sec,
                    )
                except Exception as exc:
                    if isinstance(exc, TerminalUIError) or is_terminal_error(exc):
                        stats.terminal_error = type(exc).__name__
                        _attach_route_stats(exc, stats)
                        raise
                    if isinstance(exc, BudgetExhaustedError) or is_budget_error(exc):
                        stats.budget_exhausted = True
                        _attach_route_stats(exc, stats)
                        raise
                    if isinstance(exc, RetryableUIError) or is_retryable_error(exc):
                        self.element_store.record_failure(
                            hit.record.app_origin,
                            hit.record.route_pattern,
                            hit.record.element_key,
                        )
                        stats.escalations += 1
                        last_error = exc
                    else:
                        raise
                else:
                    self.element_store.record_success(
                        hit.record.app_origin,
                        hit.record.route_pattern,
                        hit.record.element_key,
                    )
                    stats.selected_tier = GhostHandsTier.CACHED_LOCATOR
                    stats.element_hit = True
                    return GhostHandsRouteResult(
                        selected_tier=GhostHandsTier.CACHED_LOCATOR,
                        value=value,
                        stats=stats,
                        element_hit=hit,
                        error=None,
                    )

            # Tier 1: A11Y_TREE ($0.00)
            if self.a11y_handler is not None:
                a11y_handler = self.a11y_handler

                def _run_t1() -> Any:
                    stats.attempts += 1
                    stats.tier1_calls += 1
                    return a11y_handler(
                        query,
                        normalized_origin,
                        route_pattern,
                        viewport_hash,
                        req_params,
                    )

                try:
                    value = self.pool_scheduler.execute(
                        wid,
                        normalized_origin,
                        int(GhostHandsTier.A11Y_TREE),
                        _run_t1,
                        estimated_cost_usd=0.0,
                        lease_ttl_sec=lease_ttl_sec,
                    )
                except Exception as exc:
                    if isinstance(exc, TerminalUIError) or is_terminal_error(exc):
                        stats.terminal_error = type(exc).__name__
                        _attach_route_stats(exc, stats)
                        raise
                    if isinstance(exc, BudgetExhaustedError) or is_budget_error(exc):
                        stats.budget_exhausted = True
                        _attach_route_stats(exc, stats)
                        raise
                    if isinstance(exc, RetryableUIError) or is_retryable_error(exc):
                        stats.escalations += 1
                        last_error = exc
                    else:
                        raise
                else:
                    stats.selected_tier = GhostHandsTier.A11Y_TREE
                    return GhostHandsRouteResult(
                        selected_tier=GhostHandsTier.A11Y_TREE,
                        value=value,
                        stats=stats,
                        element_hit=None,
                        error=None,
                    )

            # Tier 2: STRUCTURED_DOM ($0.00)
            try:
                normalized_origin = self.native_bridge.validate_origin(normalized_origin)
            except Exception as exc:
                if isinstance(exc, TerminalUIError) or is_terminal_error(exc):
                    stats.terminal_error = type(exc).__name__
                    _attach_route_stats(exc, stats)
                raise

            if self.dom_handler is not None:
                dom_handler = self.dom_handler

                def _run_t2() -> Any:
                    stats.attempts += 1
                    stats.tier2_calls += 1
                    return dom_handler(
                        query,
                        normalized_origin,
                        route_pattern,
                        viewport_hash,
                        req_params,
                    )

                try:
                    value = self.pool_scheduler.execute(
                        wid,
                        normalized_origin,
                        int(GhostHandsTier.STRUCTURED_DOM),
                        _run_t2,
                        estimated_cost_usd=0.0,
                        lease_ttl_sec=lease_ttl_sec,
                    )
                except Exception as exc:
                    if isinstance(exc, TerminalUIError) or is_terminal_error(exc):
                        stats.terminal_error = type(exc).__name__
                        _attach_route_stats(exc, stats)
                        raise
                    if isinstance(exc, BudgetExhaustedError) or is_budget_error(exc):
                        stats.budget_exhausted = True
                        _attach_route_stats(exc, stats)
                        raise
                    if isinstance(exc, RetryableUIError) or is_retryable_error(exc):
                        last_error = exc
                        if allow_vision:
                            stats.escalations += 1
                        else:
                            return GhostHandsRouteResult(
                                selected_tier=None,
                                value=None,
                                stats=stats,
                                element_hit=None,
                                error=exc,
                            )
                    else:
                        raise
                else:
                    if pending_dom_url is not None:
                        escalate, _ = _extract_engine_escalation(value)
                        if escalate or not _completed_fetch(value, pending_dom_url):
                            return GhostHandsRouteResult(
                                None, None, stats, error=GhostHandsError("Unverified Tier-2 browser response")
                            )
                        if not stats.tier_affinity_hit and getattr(
                            _normalize_escalation_reason(stats.escalation_reason), "permits_tier2", False
                        ):
                            self.affinity_cache.record(
                                pending_dom_url, "/", tier="tier2",
                                reason=_normalize_escalation_reason(stats.escalation_reason),
                            )
                        stats.engine_tier = "chrome_tier2"
                        stats.tier2_engine_calls += 1
                    stats.selected_tier = GhostHandsTier.STRUCTURED_DOM
                    return GhostHandsRouteResult(
                        selected_tier=GhostHandsTier.STRUCTURED_DOM,
                        value=value,
                        stats=stats,
                        element_hit=None,
                        error=None,
                    )
            elif _has_bridge_transport(self.native_bridge):
                bridge_params = {
                    "query": query,
                    "route_pattern": route_pattern,
                    "viewport_hash": viewport_hash,
                    **req_params,
                }

                def _run_t2_bridge() -> Any:
                    stats.attempts += 1
                    stats.tier2_calls += 1
                    return self.native_bridge.call(
                        "dom.query",
                        bridge_params,
                        origin=normalized_origin,
                    )

                try:
                    value = self.pool_scheduler.execute(
                        wid,
                        normalized_origin,
                        int(GhostHandsTier.STRUCTURED_DOM),
                        _run_t2_bridge,
                        estimated_cost_usd=0.0,
                        lease_ttl_sec=lease_ttl_sec,
                    )
                except Exception as exc:
                    if isinstance(exc, TerminalUIError) or is_terminal_error(exc):
                        stats.terminal_error = type(exc).__name__
                        _attach_route_stats(exc, stats)
                        raise
                    if isinstance(exc, BudgetExhaustedError) or is_budget_error(exc):
                        stats.budget_exhausted = True
                        _attach_route_stats(exc, stats)
                        raise
                    if isinstance(exc, RetryableUIError) or is_retryable_error(exc):
                        last_error = exc
                        if allow_vision:
                            stats.escalations += 1
                        else:
                            return GhostHandsRouteResult(
                                selected_tier=None,
                                value=None,
                                stats=stats,
                                element_hit=None,
                                error=exc,
                            )
                    else:
                        raise
                else:
                    stats.selected_tier = GhostHandsTier.STRUCTURED_DOM
                    return GhostHandsRouteResult(
                        selected_tier=GhostHandsTier.STRUCTURED_DOM,
                        value=value,
                        stats=stats,
                        element_hit=None,
                        error=None,
                    )

        # Tier 3: VISION_FALLBACK (paid)
        vision_res = _try_vision_tier(first_class=False)
        if vision_res is not None:
            return vision_res

        return GhostHandsRouteResult(
            selected_tier=None,
            value=None,
            stats=stats,
            element_hit=None,
            error=last_error,
        )

    async def aroute(
        self,
        query: str,
        *,
        app_origin: str,
        route_pattern: str = "/",
        viewport_hash: str = "",
        worker_id: str | None = None,
        params: dict[str, Any] | None = None,
        min_confidence: float | None = None,
        allow_free_tiers: bool = True,
        allow_vision: bool = True,
        estimated_cost_usd: float | None = None,
        lease_ttl_sec: float = 30.0,
        action: str | None = None,
        surface: str = "browser",
        prefer_vision_s1: bool | None = None,
    ) -> GhostHandsRouteResult:
        """Async wrapper running :meth:`route` in a worker thread."""
        return await asyncio.to_thread(
            self.route,
            query,
            app_origin=app_origin,
            route_pattern=route_pattern,
            viewport_hash=viewport_hash,
            worker_id=worker_id,
            params=params,
            min_confidence=min_confidence,
            allow_free_tiers=allow_free_tiers,
            allow_vision=allow_vision,
            estimated_cost_usd=estimated_cost_usd,
            lease_ttl_sec=lease_ttl_sec,
            action=action,
            surface=surface,
            prefer_vision_s1=prefer_vision_s1,
        )


def make_modality_router_adapters(
    ghost_hands_router: GhostHandsModalityRouter,
    *,
    default_origin: str | None = None,
    default_route_pattern: str = "/",
    default_viewport_hash: str = "",
    max_latched_tasks: int = 1024,
) -> dict[ModalityTier, ModalityAdapter]:
    """Build ModalityRouter adapters for BROWSER_DOM_UIA and GHOST_HANDS_DIRTY_TILE_VISION."""
    if max_latched_tasks < 1:
        raise ValueError(f"max_latched_tasks must be >= 1, got {max_latched_tasks}")

    latch_lock = threading.Lock()
    terminal_latches: OrderedDict[str, tuple[str, str]] = OrderedDict()

    def _latch_terminal(task_id: str, err_type: str, err_msg: str) -> None:
        with latch_lock:
            if task_id in terminal_latches:
                terminal_latches.move_to_end(task_id)
            terminal_latches[task_id] = (err_type, err_msg)
            while len(terminal_latches) > max_latched_tasks:
                terminal_latches.popitem(last=False)

    def _pop_terminal_latch(task_id: str) -> tuple[str, str] | None:
        with latch_lock:
            return terminal_latches.pop(task_id, None)

    def _extract_route_kwargs(request: ModalityRouteRequest) -> tuple[str, dict[str, Any]]:
        params = request.params if isinstance(request.params, dict) else {}
        metadata = request.metadata if isinstance(request.metadata, dict) else {}

        query = str(params.get("query") or request.action)
        app_origin = (
            params.get("app_origin")
            or metadata.get("app_origin")
            or default_origin
            or ""
        )
        route_pattern = str(
            params.get("route_pattern")
            or metadata.get("route_pattern")
            or default_route_pattern
        )
        viewport_hash = str(
            params.get("viewport_hash")
            or metadata.get("viewport_hash")
            or default_viewport_hash
        )
        worker_id = params.get("worker_id") or metadata.get("worker_id")
        min_confidence = params.get("min_confidence")
        estimated_cost_usd = params.get("estimated_cost_usd")
        lease_ttl_sec = params.get("lease_ttl_sec", 30.0)

        kwargs: dict[str, Any] = {
            "app_origin": str(app_origin),
            "route_pattern": route_pattern,
            "viewport_hash": viewport_hash,
            "worker_id": str(worker_id) if worker_id is not None else None,
            "params": dict(params),
            "min_confidence": min_confidence,
            "estimated_cost_usd": estimated_cost_usd,
            "lease_ttl_sec": float(lease_ttl_sec),
        }
        return query, kwargs

    def _wrap_payload(value: Any, selected_tier: GhostHandsTier) -> dict[str, Any]:
        if isinstance(value, dict):
            return dict(value)
        return {"value": value, "ghost_hands_tier": int(selected_tier)}

    def _free_tiers_adapter(request: ModalityRouteRequest) -> ModalityAttemptResult:
        t0 = time.perf_counter()
        query, kwargs = _extract_route_kwargs(request)
        try:
            res = ghost_hands_router.route(
                query,
                allow_free_tiers=True,
                allow_vision=False,
                **kwargs,
            )
        except Exception as exc:
            elapsed_ms = max(0.0, (time.perf_counter() - t0) * 1000.0)
            if isinstance(exc, BudgetExhaustedError) or is_budget_error(exc):
                return ModalityAttemptResult(
                    tier=ModalityTier.BROWSER_DOM_UIA,
                    outcome=ModalityOutcome.BUDGET_EXCEEDED,
                    reason="budget_exhausted",
                    error_type=type(exc).__name__,
                    error_message=str(exc),
                    latency_ms=elapsed_ms,
                    cost_units=0.0,
                )
            if isinstance(exc, TerminalUIError) or is_terminal_error(exc):
                _latch_terminal(request.task_id, type(exc).__name__, str(exc))
                return ModalityAttemptResult(
                    tier=ModalityTier.BROWSER_DOM_UIA,
                    outcome=ModalityOutcome.ERROR,
                    reason="terminal_ui_error",
                    error_type=type(exc).__name__,
                    error_message=str(exc),
                    latency_ms=elapsed_ms,
                    cost_units=0.0,
                )
            return ModalityAttemptResult(
                tier=ModalityTier.BROWSER_DOM_UIA,
                outcome=ModalityOutcome.ERROR,
                reason=f"ghost_hands_route_error:{type(exc).__name__}",
                error_type=type(exc).__name__,
                error_message=str(exc),
                latency_ms=elapsed_ms,
                cost_units=0.0,
            )

        elapsed_ms = max(0.0, (time.perf_counter() - t0) * 1000.0)
        if res.success and res.selected_tier is not None:
            return ModalityAttemptResult(
                tier=ModalityTier.BROWSER_DOM_UIA,
                outcome=ModalityOutcome.SUCCESS,
                payload=_wrap_payload(res.value, res.selected_tier),
                reason=f"ghost_hands_tier_{int(res.selected_tier)}_{res.selected_tier.name.lower()}",
                latency_ms=elapsed_ms,
                cost_units=0.0,
            )
        return ModalityAttemptResult(
            tier=ModalityTier.BROWSER_DOM_UIA,
            outcome=ModalityOutcome.DECLINED,
            reason="free_tiers_exhausted",
            error_type=type(res.error).__name__ if res.error is not None else None,
            error_message=str(res.error) if res.error is not None else None,
            latency_ms=elapsed_ms,
            cost_units=0.0,
        )

    def _vision_tier_adapter(request: ModalityRouteRequest) -> ModalityAttemptResult:
        latched = _pop_terminal_latch(request.task_id)
        if latched is not None:
            err_type, err_msg = latched
            return ModalityAttemptResult(
                tier=ModalityTier.GHOST_HANDS_DIRTY_TILE_VISION,
                outcome=ModalityOutcome.DECLINED,
                reason="halted_by_terminal_ui_error",
                error_type=err_type,
                error_message=err_msg,
                latency_ms=0.0,
                cost_units=0.0,
            )

        t0 = time.perf_counter()
        query, kwargs = _extract_route_kwargs(request)
        try:
            res = ghost_hands_router.route(
                query,
                allow_free_tiers=False,
                allow_vision=True,
                **kwargs,
            )
        except Exception as exc:
            elapsed_ms = max(0.0, (time.perf_counter() - t0) * 1000.0)
            if isinstance(exc, BudgetExhaustedError) or is_budget_error(exc):
                return ModalityAttemptResult(
                    tier=ModalityTier.GHOST_HANDS_DIRTY_TILE_VISION,
                    outcome=ModalityOutcome.BUDGET_EXCEEDED,
                    reason="budget_exhausted",
                    error_type=type(exc).__name__,
                    error_message=str(exc),
                    latency_ms=elapsed_ms,
                    cost_units=0.0,
                )
            if isinstance(exc, TerminalUIError) or is_terminal_error(exc):
                return ModalityAttemptResult(
                    tier=ModalityTier.GHOST_HANDS_DIRTY_TILE_VISION,
                    outcome=ModalityOutcome.ERROR,
                    reason="terminal_ui_error",
                    error_type=type(exc).__name__,
                    error_message=str(exc),
                    latency_ms=elapsed_ms,
                    cost_units=0.0,
                )
            return ModalityAttemptResult(
                tier=ModalityTier.GHOST_HANDS_DIRTY_TILE_VISION,
                outcome=ModalityOutcome.ERROR,
                reason=f"ghost_hands_route_error:{type(exc).__name__}",
                error_type=type(exc).__name__,
                error_message=str(exc),
                latency_ms=elapsed_ms,
                cost_units=0.0,
            )

        elapsed_ms = max(0.0, (time.perf_counter() - t0) * 1000.0)
        if res.success and res.selected_tier is not None:
            return ModalityAttemptResult(
                tier=ModalityTier.GHOST_HANDS_DIRTY_TILE_VISION,
                outcome=ModalityOutcome.SUCCESS,
                payload=_wrap_payload(res.value, res.selected_tier),
                reason=f"ghost_hands_tier_{int(res.selected_tier)}_{res.selected_tier.name.lower()}",
                latency_ms=elapsed_ms,
                cost_units=float(res.stats.estimated_cost_usd),
            )
        if isinstance(res.value, dict) and bool(res.value.get("abstained", False)):
            return ModalityAttemptResult(
                tier=ModalityTier.GHOST_HANDS_DIRTY_TILE_VISION,
                outcome=ModalityOutcome.DECLINED,
                reason=str(res.value.get("abstain_reason") or "vision_abstained"),
                error_type=type(res.error).__name__ if res.error is not None else None,
                error_message=str(res.error) if res.error is not None else None,
                latency_ms=elapsed_ms,
                cost_units=float(res.stats.estimated_cost_usd),
            )
        return ModalityAttemptResult(
            tier=ModalityTier.GHOST_HANDS_DIRTY_TILE_VISION,
            outcome=ModalityOutcome.DECLINED,
            reason="vision_tier_unavailable_or_failed",
            error_type=type(res.error).__name__ if res.error is not None else None,
            error_message=str(res.error) if res.error is not None else None,
            latency_ms=elapsed_ms,
            cost_units=float(res.stats.estimated_cost_usd),
        )

    return {
        ModalityTier.BROWSER_DOM_UIA: _free_tiers_adapter,
        ModalityTier.GHOST_HANDS_DIRTY_TILE_VISION: _vision_tier_adapter,
    }


def build_ghost_hands_facade(
    *,
    config: Any | None = None,
    tier_policy: TierPolicy | None = None,
    modality_router: GhostHandsModalityRouter | None = None,
    vision_pyramid: Any | None = None,
    native_bridge: NativeBridge | None = None,
    cdp_manager: Any | None = None,
    hybrid_dispatcher: Any | None = None,
) -> Any:
    """Construct a live :class:`GhostHands` facade wired to Ghost Hands router components."""
    from fractalpus.ghost_hands.ghost_hands import GhostHands, GhostHandsConfig

    effective_config = config if config is not None else GhostHandsConfig()
    effective_policy = tier_policy
    effective_vision = vision_pyramid
    effective_bridge = native_bridge
    if modality_router is not None:
        if effective_policy is None:
            effective_policy = modality_router.tier_policy
        if effective_vision is None:
            effective_vision = modality_router.vision_pyramid
        if effective_bridge is None:
            effective_bridge = modality_router.native_bridge
    return GhostHands(
        config=effective_config,
        policy=effective_policy,
        cdp_manager=cdp_manager,
        hybrid_dispatcher=hybrid_dispatcher,
        modality_router=modality_router,
        vision_pyramid=effective_vision,
        native_bridge=effective_bridge,
    )
