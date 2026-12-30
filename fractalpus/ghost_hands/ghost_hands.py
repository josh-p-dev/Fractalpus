"""Universal Ghost Hands facade unifying Tier A/B policy, web swarm, desktop, and vision.

Provides :class:`GhostHandsConfig` and :class:`GhostHands` over pure Python 3.10+
stdlib plus internal ``fractalpus.ghost_hands.*`` modules.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import importlib
import inspect
import json
import logging
import os
import socket
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlparse, urlsplit

from fractalpus.ghost_hands.browser_farm_v2 import (
    BrowserFarmBackend,
    BrowserFarmRunReport,
    CDPReconnectSupervisor,
    DynamicFarmGovernor,
    HyperParallelBrowserFarmV2,
    LoopbackHTTPFarmBackend,
    TabHandoffState,
    TabJob,
)
from fractalpus.ghost_hands.cdp_channel import CDPChannelManager
from fractalpus.ghost_hands.cerebellum_daemon import (
    LiveTrajectoryRecorder,
    build_ghost_hands_trajectory_record,
    redact_sensitive_payload,
    resolve_outcomes_log_path,
)
from fractalpus.ghost_hands.choreographer import (
    _normalize_trajectory_action,
    evaluate_visual_assertion_spec,
)
from fractalpus.ghost_hands.errors import (
    AuthGateError,
    KillSwitchError,
    PermissionDeniedError,
)
from fractalpus.ghost_hands.hdesk_barrier import (
    BarrierCoordinator,
    BarrierPhase,
    ChoreographyBarrier,
    DeterministicTeardownRegistry,
    FocusViolationError,
    ForegroundFocusGuard,
)
from fractalpus.ghost_hands.hybrid_dispatch import HybridDispatcher
from fractalpus.ghost_hands.jev_vision_pyramid import JevVisualPyramid
from fractalpus.ghost_hands.modality_router import GhostHandsModalityRouter, GhostHandsTier
from fractalpus.ghost_hands.native_bridge import NativeBridge
from fractalpus.ghost_hands.native_probe import resolve_ghost_hands_cli_binary
from fractalpus.ghost_hands.swarm_choreographer import (
    RollbackReceipt,
    VisualAssertionError,
    VisualAssertionReceipt,
    VisualAssertionSpec,
)
from fractalpus.ghost_hands.tier_policy import (
    _AUTH_CONTEXT_FLAGS,
    ActionTier,
    PolicyDecision,
    TierPolicy,
    fence_untrusted_web_content,
    normalize_desktop_tier,
)

logger = logging.getLogger(__name__)

VALID_BROWSER_MODES: frozenset[str] = frozenset(
    {"persistent_profile", "attach_user", "auto_dual"}
)
VALID_DESKTOP_TIERS: frozenset[str] = frozenset(
    {"isolated_hdesk", "watchable_os_desktop", "watchable_vd", "foreground_copilot"}
)


def _emit_ghost_hands_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.ghost_hands.ghost_hands"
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
            phase=f"ghost_hands:{action}",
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


def normalize_browser_mode(mode: str | None) -> str:
    """Normalize browser mode aliases to canonical GH-3 mode names."""
    if mode is None:
        return "persistent_profile"
    if not isinstance(mode, str):
        raise ValueError(f"Invalid browser mode {mode!r}; expected a string or None")
    cleaned = mode.strip().lower()
    if not cleaned:
        return "persistent_profile"
    if cleaned in {"persistent_profile", "persistent_swarm", "persistent", "swarm"}:
        return "persistent_profile"
    if cleaned in {"attach_user", "attach"}:
        return "attach_user"
    if cleaned in {"auto_dual", "auto"}:
        return "auto_dual"
    raise ValueError(
        f"Invalid browser mode {mode!r}; "
        f"expected one of {sorted(VALID_BROWSER_MODES)}"
    )


def to_gh2_browser_mode(mode: str | None) -> str:
    """Convert canonical/alias browser mode to GH-2 wire mode string."""
    canonical = normalize_browser_mode(mode)
    if canonical == "persistent_profile":
        return "persistent"
    if canonical == "attach_user":
        return "attach"
    return "auto"


def _safe_int_count(value: Any) -> int:
    """Safely parse a numeric counter value; return 0 on None/bool/malformed strings."""
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else 0
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return 0
        try:
            return int(text)
        except ValueError:
            return 0
    return 0


_FAILED_STATUS_VALUES = frozenset({"failed", "error", "blocked", "blocked_ssrf"})
_RESTRICTIVE_BUCKET_VALUES = frozenset({"A", "BUCKET_A", "QUARANTINED"})
_SENSITIVE_DESKTOP_FIELDS = frozenset({
    "name",
    "uia_name",
    "target",
    "text",
    "value",
    "automation_id",
    "uia_automation_id",
})


def _resolve_quarantine_meta(
    base_context: Mapping[str, Any],
    *,
    paused_tier_b_count: int,
    extra_contexts: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Propagate restrictive quarantine markers across all contexts into trajectory metadata."""
    contexts: list[Mapping[str, Any]] = [base_context]
    if extra_contexts:
        for ctx in extra_contexts:
            if isinstance(ctx, Mapping):
                contexts.append(ctx)

    meta: dict[str, Any] = {}
    first_bucket: str | None = None
    restrictive_bucket: str | None = None
    requires_handoff = False
    tier_b_quarantined = False
    first_tier: str | None = None
    restrictive_tier: str | None = None

    for ctx in contexts:
        raw_bucket = ctx.get("bucket")
        if raw_bucket is not None and str(raw_bucket).strip():
            b_str = str(raw_bucket).strip()
            if first_bucket is None:
                first_bucket = b_str
            if b_str.upper() in _RESTRICTIVE_BUCKET_VALUES and restrictive_bucket is None:
                restrictive_bucket = "A" if b_str.upper() == "A" else b_str
        if ctx.get("requires_human_handoff") is True:
            requires_handoff = True
        if ctx.get("tier_b_quarantined") is True:
            tier_b_quarantined = True
        raw_tier = ctx.get("tier")
        if raw_tier is not None and str(raw_tier).strip():
            t_str = str(raw_tier).strip()
            if first_tier is None:
                first_tier = t_str
            t_upper = t_str.upper()
            if t_upper.startswith("TIER_B"):
                if t_upper == "TIER_B_QUARANTINED" or restrictive_tier is None:
                    restrictive_tier = t_str

    chosen_bucket = restrictive_bucket or first_bucket
    if chosen_bucket is not None:
        meta["bucket"] = chosen_bucket
    if requires_handoff:
        meta["requires_human_handoff"] = True
    if tier_b_quarantined:
        meta["tier_b_quarantined"] = True

    if restrictive_tier is not None:
        tier = restrictive_tier
        meta["tier"] = tier
    elif paused_tier_b_count > 0 or tier_b_quarantined or requires_handoff:
        tier = "TIER_B_HUMAN_CONFIRM"
        if first_tier is not None:
            meta["tier"] = tier
    elif first_tier is not None:
        tier = first_tier
        meta["tier"] = tier
    else:
        tier = "TIER_A_AUTONOMOUS"
    return tier, meta


def _propagate_restrictive_quarantine_markers(
    target: dict[str, Any],
    *sources: Any,
) -> None:
    """Copy restrictive quarantine markers from source mappings onto target."""
    flat_sources: list[Mapping[str, Any]] = []
    for src in sources:
        if isinstance(src, Mapping):
            flat_sources.append(src)
            nested_ctx = src.get("context")
            if isinstance(nested_ctx, Mapping):
                flat_sources.append(nested_ctx)
    if not flat_sources:
        return
    _, resolved = _resolve_quarantine_meta(
        {},
        paused_tier_b_count=0,
        extra_contexts=flat_sources,
    )
    raw_bucket = str(resolved.get("bucket") or "").strip()
    if raw_bucket and raw_bucket.upper() in _RESTRICTIVE_BUCKET_VALUES:
        target["bucket"] = raw_bucket
    if resolved.get("tier_b_quarantined") is True:
        target["tier_b_quarantined"] = True
    if resolved.get("requires_human_handoff") is True:
        target["requires_human_handoff"] = True
    raw_tier = str(resolved.get("tier") or "").strip()
    if raw_tier and raw_tier.upper().startswith("TIER_B"):
        target["tier"] = raw_tier


def _payload_has_affirmative_browser_success(
    raw_payload: Any,
    *,
    action: str = "",
) -> tuple[bool, str | None]:
    """Require affirmative execution evidence for browser receipts."""
    if raw_payload is None:
        return False, "missing browser receipt"
    failed, fail_err = _payload_indicates_failure(raw_payload)
    if failed:
        return False, fail_err
    if isinstance(raw_payload, Mapping):
        status = str(raw_payload.get("status", "") or "").strip().lower()
        has_positive = (
            raw_payload.get("ok") is True
            or status in _POSITIVE_DESKTOP_STATUS_VALUES
            or _safe_int_count(raw_payload.get("executed_count")) > 0
            or _safe_int_count(raw_payload.get("succeeded")) > 0
            or _safe_int_count(raw_payload.get("tabs_succeeded")) > 0
        )
        if not has_positive:
            return False, "missing affirmative browser receipt"
        if action.strip().lower() == "click":
            candidate_dicts: list[Mapping[str, Any]] = [raw_payload]
            for nested_key in ("metadata", "result"):
                nested_val = raw_payload.get(nested_key)
                if isinstance(nested_val, Mapping):
                    candidate_dicts.append(nested_val)
            for cand in candidate_dicts:
                if cand.get("dry_run") is True:
                    return False, "click action was dry_run"
                if cand.get("dispatched") is False:
                    return False, "click action was not dispatched"
                if "steps" in cand and not cand.get("steps"):
                    return False, "click action had no executed steps"
                for step_key in (
                    "completed_steps",
                    "executed_steps",
                    "steps_executed",
                    "steps_completed",
                ):
                    if step_key in cand and _safe_int_count(cand.get(step_key)) <= 0:
                        return False, f"click action reported {step_key}=0"
        return True, None
    if isinstance(raw_payload, (str, bytes, bytearray)):
        return False, "missing affirmative browser receipt"
    status = str(getattr(raw_payload, "status", "") or "").strip().lower()
    has_positive = (
        getattr(raw_payload, "ok", None) is True
        or status in _POSITIVE_DESKTOP_STATUS_VALUES
        or _safe_int_count(getattr(raw_payload, "executed_count", 0)) > 0
        or _safe_int_count(getattr(raw_payload, "succeeded", 0)) > 0
        or _safe_int_count(getattr(raw_payload, "tabs_succeeded", 0)) > 0
    )
    if not has_positive:
        return False, "missing affirmative browser receipt"
    if action.strip().lower() == "click":
        for step_attr in (
            "completed_steps",
            "executed_steps",
            "steps_executed",
            "steps_completed",
        ):
            if hasattr(raw_payload, step_attr) and _safe_int_count(getattr(raw_payload, step_attr)) <= 0:
                return False, f"click action reported {step_attr}=0"
    return True, None


_POSITIVE_DESKTOP_STATUS_VALUES = frozenset({"ok", "completed", "success", "succeeded"})


def _payload_indicates_failure(raw_payload: Any) -> tuple[bool, str | None]:
    """Detect failure states across both mapping payloads and report dataclasses."""
    if raw_payload is None:
        return False, None

    if isinstance(raw_payload, Mapping):
        if raw_payload.get("ok") is False:
            err = raw_payload.get("error") or raw_payload.get("reason")
            return True, str(err) if err is not None else "ok=False"
        if raw_payload.get("error") and raw_payload.get("ok") is not True:
            return True, str(raw_payload.get("error"))
        if raw_payload.get("abstained") is True:
            err = raw_payload.get("error") or raw_payload.get("reason")
            return True, str(err) if err is not None else "abstained=True"
        if raw_payload.get("dry_run") is True:
            return True, "dry_run=True"
        if raw_payload.get("dispatched") is False:
            err = raw_payload.get("error") or raw_payload.get("reason")
            return True, str(err) if err is not None else "dispatched=False"
        failed_count = _safe_int_count(raw_payload.get("failed_count"))
        tabs_failed = _safe_int_count(raw_payload.get("tabs_failed"))
        error_count = _safe_int_count(raw_payload.get("error_count"))
        if failed_count > 0 or tabs_failed > 0 or error_count > 0:
            err = raw_payload.get("error") or raw_payload.get("reason")
            if err is not None:
                return True, str(err)
            for seq_key in ("results", "reports", "tabs"):
                seq = raw_payload.get(seq_key)
                if isinstance(seq, Sequence) and not isinstance(seq, (str, bytes, bytearray)):
                    for item in seq:
                        item_failed, item_err = _payload_indicates_failure(item)
                        if item_failed:
                            return True, item_err
            return True, (
                f"failed_count={failed_count or tabs_failed}, error_count={error_count}"
            )
        status = str(raw_payload.get("status", "") or "").strip().lower()
        if status in _FAILED_STATUS_VALUES:
            err = raw_payload.get("error") or raw_payload.get("reason")
            return True, str(err) if err is not None else f"status={status}"
        for seq_key in ("results", "reports", "tabs"):
            seq = raw_payload.get(seq_key)
            if isinstance(seq, Sequence) and not isinstance(seq, (str, bytes, bytearray)):
                for item in seq:
                    item_failed, item_err = _payload_indicates_failure(item)
                    if item_failed:
                        return True, item_err
        return False, None

    if isinstance(raw_payload, (str, bytes, bytearray)):
        return False, None

    if getattr(raw_payload, "ok", None) is False:
        err = getattr(raw_payload, "error", None) or getattr(raw_payload, "reason", None)
        return True, str(err) if err is not None else "ok=False"
    if getattr(raw_payload, "abstained", None) is True:
        err = getattr(raw_payload, "error", None) or getattr(raw_payload, "reason", None)
        return True, str(err) if err is not None else "abstained=True"
    failed_count = _safe_int_count(getattr(raw_payload, "failed_count", 0))
    tabs_failed = _safe_int_count(getattr(raw_payload, "tabs_failed", 0))
    error_count = _safe_int_count(getattr(raw_payload, "error_count", 0))
    if failed_count > 0 or tabs_failed > 0 or error_count > 0:
        err = getattr(raw_payload, "error", None) or getattr(raw_payload, "reason", None)
        if err is not None:
            return True, str(err)
        for seq_attr in ("results", "reports", "tabs"):
            seq = getattr(raw_payload, seq_attr, None)
            if isinstance(seq, Sequence) and not isinstance(seq, (str, bytes, bytearray)):
                for item in seq:
                    item_failed, item_err = _payload_indicates_failure(item)
                    if item_failed:
                        return True, item_err
        return True, (
            f"failed_count={failed_count or tabs_failed}, error_count={error_count}"
        )
    status = str(getattr(raw_payload, "status", "") or "").strip().lower()
    if status in _FAILED_STATUS_VALUES:
        err = getattr(raw_payload, "error", None) or getattr(raw_payload, "reason", None)
        return True, str(err) if err is not None else f"status={status}"
    for seq_attr in ("results", "reports", "tabs"):
        seq = getattr(raw_payload, seq_attr, None)
        if isinstance(seq, Sequence) and not isinstance(seq, (str, bytes, bytearray)):
            for item in seq:
                item_failed, item_err = _payload_indicates_failure(item)
                if item_failed:
                    return True, item_err
    return False, None


_HANDOFF_STATUS_VALUES = frozenset(
    {
        "human_handoff_required",
        "paused_for_human_handoff",
        "paused_tier_b",
        "paused_handoff",
        "handoff_required",
    }
)


def _payload_indicates_handoff(raw_payload: Any) -> tuple[bool, str | None]:
    """Detect human handoff states across both mapping payloads and report objects."""
    if raw_payload is None or isinstance(raw_payload, (str, bytes, bytearray)):
        return False, None

    if isinstance(raw_payload, Mapping):
        status = str(raw_payload.get("status", "") or "").strip().lower()
        if status in _HANDOFF_STATUS_VALUES:
            reason = raw_payload.get("reason") or raw_payload.get("error")
            return True, str(reason) if reason is not None else f"status={status}"
        if raw_payload.get("requires_human_handoff") is True:
            reason = raw_payload.get("reason") or raw_payload.get("error")
            return True, str(reason) if reason is not None else "requires_human_handoff=True"
        for count_key in ("paused_handoff_count", "handoff_count", "paused_tier_b_count"):
            if _safe_int_count(raw_payload.get(count_key)) > 0:
                reason = raw_payload.get("reason") or raw_payload.get("error")
                return True, str(reason) if reason is not None else f"{count_key}>0"
        handoffs = raw_payload.get("handoffs")
        if (
            isinstance(handoffs, Sequence)
            and not isinstance(handoffs, (str, bytes, bytearray))
            and len(handoffs) > 0
        ):
            reason = raw_payload.get("reason") or raw_payload.get("error")
            return True, str(reason) if reason is not None else "handoffs non-empty"
        for seq_key in ("results", "reports", "tabs"):
            seq = raw_payload.get(seq_key)
            if isinstance(seq, Sequence) and not isinstance(seq, (str, bytes, bytearray)):
                for item in seq:
                    item_handoff, item_reason = _payload_indicates_handoff(item)
                    if item_handoff:
                        return True, item_reason
        return False, None

    status = str(getattr(raw_payload, "status", "") or "").strip().lower()
    if status in _HANDOFF_STATUS_VALUES:
        reason = getattr(raw_payload, "reason", None) or getattr(raw_payload, "error", None)
        return True, str(reason) if reason is not None else f"status={status}"
    if getattr(raw_payload, "requires_human_handoff", None) is True:
        reason = getattr(raw_payload, "reason", None) or getattr(raw_payload, "error", None)
        return True, str(reason) if reason is not None else "requires_human_handoff=True"
    for count_attr in ("paused_handoff_count", "handoff_count", "paused_tier_b_count"):
        if _safe_int_count(getattr(raw_payload, count_attr, 0)) > 0:
            reason = getattr(raw_payload, "reason", None) or getattr(raw_payload, "error", None)
            return True, str(reason) if reason is not None else f"{count_attr}>0"
    handoffs = getattr(raw_payload, "handoffs", None)
    if (
        isinstance(handoffs, Sequence)
        and not isinstance(handoffs, (str, bytes, bytearray))
        and len(handoffs) > 0
    ):
        reason = getattr(raw_payload, "reason", None) or getattr(raw_payload, "error", None)
        return True, str(reason) if reason is not None else "handoffs non-empty"
    for seq_attr in ("results", "reports", "tabs"):
        seq = getattr(raw_payload, seq_attr, None)
        if isinstance(seq, Sequence) and not isinstance(seq, (str, bytes, bytearray)):
            for item in seq:
                item_handoff, item_reason = _payload_indicates_handoff(item)
                if item_handoff:
                    return True, item_reason
    return False, None


def _desktop_output_verifies_dispatch(output: Any) -> tuple[bool, str | None]:
    """Verify a desktop backend output represents a dispatched, non-failed step."""
    if output is None:
        return False, "missing_dispatch_output"

    handoff, handoff_reason = _payload_indicates_handoff(output)
    if handoff:
        return False, handoff_reason or "human_handoff_required"

    if isinstance(output, Mapping):
        if output.get("ok") is False:
            err = output.get("error") or output.get("reason")
            return False, str(err) if err is not None else "ok=False"
        if output.get("abstained") is True:
            err = output.get("error") or output.get("reason")
            return False, str(err) if err is not None else "abstained=True"
        if output.get("dry_run") is True:
            return False, "dry_run=True"
        if output.get("dispatched") is False:
            err = output.get("error") or output.get("reason")
            return False, str(err) if err is not None else "dispatched=False"
        status = str(output.get("status", "") or "").strip().lower()
        if status in _FAILED_STATUS_VALUES:
            err = output.get("error") or output.get("reason")
            return False, str(err) if err is not None else f"status={status}"
        failed, fail_err = _payload_indicates_failure(output)
        if failed:
            return False, fail_err
        has_positive = (
            output.get("dispatched") is True
            or output.get("ok") is True
            or status in _POSITIVE_DESKTOP_STATUS_VALUES
        )
        if not has_positive:
            return False, "missing positive dispatch evidence"
        return True, None

    if isinstance(output, bool):
        return (True, None) if output else (False, "dispatch returned False")

    if isinstance(output, (str, bytes, bytearray)):
        text = (
            output.decode("utf-8", errors="ignore")
            if isinstance(output, (bytes, bytearray))
            else output
        ).strip().lower()
        if text in _POSITIVE_DESKTOP_STATUS_VALUES:
            return True, None
        return False, f"non-positive dispatch result: {text!r}"

    if getattr(output, "ok", None) is False:
        err = getattr(output, "error", None) or getattr(output, "reason", None)
        return False, str(err) if err is not None else "ok=False"
    if getattr(output, "abstained", None) is True:
        err = getattr(output, "error", None) or getattr(output, "reason", None)
        return False, str(err) if err is not None else "abstained=True"
    if getattr(output, "dry_run", None) is True:
        return False, "dry_run=True"
    if getattr(output, "dispatched", None) is False:
        err = getattr(output, "error", None) or getattr(output, "reason", None)
        return False, str(err) if err is not None else "dispatched=False"
    status = str(getattr(output, "status", "") or "").strip().lower()
    if status in _FAILED_STATUS_VALUES:
        err = getattr(output, "error", None) or getattr(output, "reason", None)
        return False, str(err) if err is not None else f"status={status}"
    failed, fail_err = _payload_indicates_failure(output)
    if failed:
        return False, fail_err
    has_positive = (
        getattr(output, "dispatched", None) is True
        or getattr(output, "ok", None) is True
        or status in _POSITIVE_DESKTOP_STATUS_VALUES
    )
    if not has_positive:
        return False, "missing positive dispatch evidence"
    return True, None


def _validate_max_tabs(max_tabs: int | None) -> int | None:
    """Validate max_tabs without imposing any hard downward cap (Rev-28)."""
    if max_tabs is None:
        return None
    if isinstance(max_tabs, bool) or not isinstance(max_tabs, int):
        raise ValueError(
            f"max_tabs must be a positive integer or None, got {max_tabs!r}"
        )
    if max_tabs <= 0:
        raise ValueError(
            f"max_tabs must be a positive integer or None, got {max_tabs!r}"
        )
    return max_tabs
MODALITY_CASCADE: tuple[str, ...] = (
    "dom_axtree",
    "uia",
    "dxgi_printwindow",
    "jev_vision_pyramid",
)
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_SIBLING_BRIDGES: tuple[str, ...] = (
    "desktop_matrix",
    "real_browser_bridge",
    "web_swarm",
)
_CDP_PROBE_TIMEOUT_SEC = 0.12
_VISUAL_DESKTOP_KEYWORDS: frozenset[str] = frozenset(
    {"capture", "screenshot", "dxgi", "printwindow", "pixel", "visual", "frame"}
)
_COMPUTER_SURFACES: frozenset[str] = frozenset({"desktop", "computer"})
_ZERO_AXTREE_FLAGS: tuple[str, ...] = (
    "zero_axtree",
    "pixel_only",
    "directx",
    "opengl",
    "canvas",
    "game",
    "force_vision",
    "occluded",
    "unlabelled",
    "uia_tree_empty",
    "axtree_empty",
)
_DESKTOP_PIXEL_ONLY_CASCADE: tuple[str, ...] = (
    "uia",
    "dxgi_printwindow",
    "jev_vision_pyramid",
)
_CONTENT_KEYS: tuple[str, ...] = ("content", "payload", "text", "body", "html", "summary")
_TAB_STRUCTURAL_KEYS: frozenset[str] = frozenset(
    {"url", "target", "action", "context", "query"}
)
_ACTION_STRUCTURAL_KEYS: frozenset[str] = frozenset({"action", "name", "type", "context"})
_PRIVILEGED_CONTEXT_KEYS: frozenset[str] = frozenset(
    {"is_local_or_staging", "copilot_armed", "arm_foreground_copilot", "allow_all_origins"}
)

__all__ = [
    "GhostHandsConfig",
    "GhostHands",
    "VALID_BROWSER_MODES",
    "VALID_DESKTOP_TIERS",
    "MODALITY_CASCADE",
    "normalize_desktop_tier",
    "normalize_browser_mode",
    "to_gh2_browser_mode",
]


@dataclass
class GhostHandsConfig:
    """Configuration for the universal :class:`GhostHands` facade."""

    repo_root: Path | str = "."
    autonomic_default: bool = True
    default_max_tabs: int | None = None
    default_browser_mode: str = "persistent_profile"
    default_desktop_tier: str = "isolated_hdesk"
    kill_switch_path: str = ".ops/ghost_hands_kill_switch"
    outcomes_log_path: str = ".ops/ghost_hands_outcomes.jsonl"
    cdp_host: str = "127.0.0.1"
    cdp_port: int = 9222


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _resolve_repo_path(raw: str | Path, repo_root: Path) -> Path:
    candidate = Path(raw)
    return candidate if candidate.is_absolute() else repo_root / candidate


def _load_sibling_module(module_name: str) -> Any | None:
    """Lazily import an optional sibling module, returning ``None`` if absent."""
    try:
        return importlib.import_module(module_name)
    except (ImportError, ModuleNotFoundError):
        return None


def _is_loopback_host(host: str) -> bool:
    cleaned = str(host or "").strip().strip("[]").lower()
    return cleaned in _LOOPBACK_HOSTS


def _probe_loopback_cdp(
    host: str,
    port: int,
    *,
    timeout: float = _CDP_PROBE_TIMEOUT_SEC,
) -> bool:
    """Check if a loopback CDP TCP port is accepting connections."""
    if not _is_loopback_host(host):
        return False
    try:
        port_num = int(port)
    except (TypeError, ValueError):
        return False
    if not (1 <= port_num <= 65535):
        return False
    clean_host = str(host).strip().strip("[]").lower()
    try:
        with socket.create_connection((clean_host, port_num), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


def _looks_like_url(value: str) -> bool:
    lowered = value.strip().lower()
    return lowered.startswith(("http://", "https://", "file://"))


def _origin_from_target(target: str) -> str:
    parsed = urlparse(target.strip())
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    return "http://127.0.0.1"


def _extract_raw_text(payload: Any) -> str:
    if payload is None:
        return ""
    if isinstance(payload, str):
        return payload
    if isinstance(payload, Mapping):
        for key in _CONTENT_KEYS:
            if key in payload and payload[key] is not None:
                val = payload[key]
                if isinstance(val, str):
                    return val
                return json.dumps(val, ensure_ascii=False, default=str)
        return json.dumps(dict(payload), ensure_ascii=False, default=str)
    return str(payload)


def _ensure_fenced_content(raw_payload: Any, *, source_url: str) -> str:
    raw_text = _extract_raw_text(raw_payload)
    return fence_untrusted_web_content(raw_text, source_url=source_url)


def _invoke_with_signature(
    fn: Callable[..., Any],
    positional_candidates: Sequence[Any],
    keyword_map: Mapping[str, Any],
    single_dict_arg: Any,
) -> Any:
    """Invoke *fn* matching its declared signature without masking internal errors."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(single_dict_arg)

    params = list(sig.parameters.values())
    positional_params = [
        p
        for p in params
        if p.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        )
    ]
    has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
    kw_only_params = [p for p in params if p.kind == inspect.Parameter.KEYWORD_ONLY]
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)

    if not positional_params and not has_var_pos:
        if has_var_kw:
            return fn(**dict(keyword_map))
        kwargs = {p.name: keyword_map[p.name] for p in kw_only_params if p.name in keyword_map}
        return fn(**kwargs)

    required_pos = sum(
        1 for p in positional_params if p.default is inspect.Parameter.empty
    )
    n_pos = len(positional_params)
    if has_var_pos and required_pos <= 1:
        return fn(single_dict_arg)
    if n_pos == 1:
        return fn(single_dict_arg)
    if n_pos >= len(positional_candidates) or (
        required_pos >= len(positional_candidates)
    ):
        return fn(*positional_candidates)
    return fn(*positional_candidates[:n_pos])


def _kill_switch_handoff(
    decision: PolicyDecision,
    *,
    action: str,
    target: str,
) -> dict[str, Any]:
    return {
        "rule_id": decision.rule_id,
        "reason": decision.reason,
        "requires_human_handoff": True,
        "scope_isolated": True,
        "tier": decision.tier,
        "action": action,
        "target": target,
        "handoff_hint": decision.handoff_hint,
        "policy": decision.to_dict(),
    }


def _tier_b_handoff(decision: PolicyDecision) -> dict[str, Any]:
    return {
        "rule_id": decision.rule_id,
        "reason": decision.reason,
        "requires_human_handoff": True,
        "scope_isolated": True,
        "tier": decision.tier,
        "action": decision.action,
        "target": decision.target,
        "surface": decision.surface,
        "handoff_hint": decision.handoff_hint,
        "policy": decision.to_dict(),
    }


def _has_zero_axtree_flag(mapping: Mapping[str, Any] | None) -> bool:
    """Return True if *mapping* declares any zero-AXTree / pixel-only trigger flag."""
    if not isinstance(mapping, Mapping):
        return False
    return any(bool(mapping.get(flag)) for flag in _ZERO_AXTREE_FLAGS)


def _is_visual_desktop_action(action_name: str) -> bool:
    lowered = str(action_name or "").lower()
    return any(kw in lowered for kw in _VISUAL_DESKTOP_KEYWORDS)


def _extract_action_name(raw_action: str | Mapping[str, Any]) -> str:
    if isinstance(raw_action, str):
        return raw_action.strip()
    if isinstance(raw_action, Mapping):
        return str(
            raw_action.get("action")
            or raw_action.get("name")
            or raw_action.get("type")
            or ""
        ).strip()
    return ""


def _backend_reports_empty_axtree(output: Any) -> bool:
    """Detect whether a UIA/desktop backend response reports an empty AXTree."""
    if not isinstance(output, Mapping):
        return False
    if any(
        bool(output.get(flag))
        for flag in ("uia_empty", "uia_tree_empty", "axtree_empty", "empty_axtree")
    ):
        return True
    nodes = output.get("axtree_nodes")
    if isinstance(nodes, int) and not isinstance(nodes, bool) and nodes == 0:
        return True
    if "axtree" in output:
        tree = output.get("axtree")
        if tree is None:
            return True
        if (
            isinstance(tree, Sequence)
            and not isinstance(tree, (str, bytes))
            and len(tree) == 0
        ):
            return True
    return False


class GhostHands:
    """Universal autonomic facade over TierPolicy, browser swarm, desktop, and vision."""

    def __init__(
        self,
        config: GhostHandsConfig | None = None,
        *,
        policy: TierPolicy | None = None,
        cdp_manager: CDPChannelManager | None = None,
        hybrid_dispatcher: HybridDispatcher | None = None,
        modality_router: GhostHandsModalityRouter | None = None,
        vision_pyramid: JevVisualPyramid | None = None,
        native_bridge: NativeBridge | None = None,
        focus_guard: ForegroundFocusGuard | None = None,
        teardown_registry: DeterministicTeardownRegistry | None = None,
        barrier_coordinator: BarrierCoordinator | None = None,
        trajectory_recorder: LiveTrajectoryRecorder | None = None,
        browser_farm_governor: DynamicFarmGovernor | None = None,
    ) -> None:
        self.config = config if config is not None else GhostHandsConfig()
        self.repo_root = Path(self.config.repo_root)
        self._kill_switch_path = _resolve_repo_path(
            self.config.kill_switch_path, self.repo_root
        )
        if (
            str(self.config.outcomes_log_path)
            in {".ops/ghost_hands_outcomes.jsonl", ".ops/ghost_hands_outcomes.jsonl"}
            and os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
        ):
            self._outcomes_log_path = resolve_outcomes_log_path(
                repo_root=self.repo_root,
            )
        else:
            self._outcomes_log_path = _resolve_repo_path(
                self.config.outcomes_log_path, self.repo_root
            )
        self.policy = (
            policy
            if policy is not None
            else TierPolicy(
                repo_root=self.repo_root,
                kill_switch_path=self._kill_switch_path,
            )
        )
        self.cdp_manager = cdp_manager
        self.hybrid_dispatcher = hybrid_dispatcher
        self.modality_router = modality_router
        self.vision_pyramid = vision_pyramid
        self.native_bridge = native_bridge
        self.focus_guard: ForegroundFocusGuard = (
            focus_guard
            if focus_guard is not None
            else ForegroundFocusGuard(fail_closed=True, auto_restore=True)
        )
        self.teardown_registry: DeterministicTeardownRegistry = (
            teardown_registry
            if teardown_registry is not None
            else DeterministicTeardownRegistry()
        )
        self.barrier_coordinator: BarrierCoordinator = (
            barrier_coordinator
            if barrier_coordinator is not None
            else BarrierCoordinator()
        )
        self.trajectory_recorder: LiveTrajectoryRecorder = (
            trajectory_recorder
            if trajectory_recorder is not None
            else LiveTrajectoryRecorder(
                repo_root=self.repo_root,
                tier_policy=self.policy,
            )
        )
        self.browser_farm_governor: DynamicFarmGovernor = (
            browser_farm_governor
            if browser_farm_governor is not None
            else DynamicFarmGovernor()
        )
        self._tiered_browser_backend: BrowserFarmBackend | None = None
        self._desktop_matrix: Any = None
        self._log_lock = threading.Lock()

    def close(self) -> None:
        """Close any cached desktop matrix daemon client cleanly."""
        matrix = self._desktop_matrix
        self._desktop_matrix = None
        if matrix is not None and callable(getattr(matrix, "close", None)):
            matrix.close()

    def _build_default_tiered_farm_backend(
        self,
        tier2_backend: BrowserFarmBackend | None = None,
    ) -> BrowserFarmBackend:
        """Build the default-ON 2-tier browser farm backend (Tier-0/1 -> Tier-2).

        Lazily resolves ``TieredBrowserFarmBackend`` from
        ``fractalpus.ghost_hands.browser_farm_v2`` so ``GhostHands`` falls back
        gracefully to *tier2_backend* (or :class:`LoopbackHTTPFarmBackend`)
        if the tiered backend is not yet loaded.
        """
        fallback: BrowserFarmBackend = (
            tier2_backend if tier2_backend is not None else LoopbackHTTPFarmBackend()
        )
        mod = _load_sibling_module("fractalpus.ghost_hands.browser_farm_v2")
        tiered_cls = (
            getattr(mod, "TieredBrowserFarmBackend", None) if mod is not None else None
        )
        if inspect.isclass(tiered_cls):
            try:
                return tiered_cls(tier2_backend=fallback)
            except TypeError:
                try:
                    return tiered_cls(fallback)
                except TypeError:
                    pass
        return fallback

    @property
    def tiered_browser_backend(self) -> BrowserFarmBackend:
        """Lazily constructed default-ON 2-tier browser farm backend."""
        if self._tiered_browser_backend is None:
            self._tiered_browser_backend = self._build_default_tiered_farm_backend()
        return self._tiered_browser_backend

    def _tiered_backend_readiness(self) -> dict[str, Any]:
        """Return lightweight readiness metadata for the 2-tier browser farm backend."""
        backend_inst = self.tiered_browser_backend
        cls_name = type(backend_inst).__name__
        return {
            "tiered_backend_ready": cls_name == "TieredBrowserFarmBackend",
            "tiered_backend_class": cls_name,
        }

    def _record_live_trajectory(
        self,
        *,
        workflow_name: str,
        modality: str,
        steps: Sequence[Mapping[str, Any]],
        inputs: Mapping[str, Any] | None = None,
        outputs: Mapping[str, Any] | None = None,
        verified: bool = True,
        desktop_anchor: Mapping[str, Any] | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> str | None:
        """Record a successful execution trajectory for Cerebellum distillation."""
        if not steps:
            return None
        try:
            built_desktop_anchor = None
            if desktop_anchor is not None and modality == "desktop":
                from fractalpus.smartscripts.trajectory_cerebellum import DesktopAnchor

                built_desktop_anchor = DesktopAnchor(
                    window_title_pattern=str(
                        desktop_anchor.get("window_title_pattern") or ""
                    ),
                    process_name=str(desktop_anchor.get("process_name") or ""),
                    app_id=str(desktop_anchor.get("app_id") or ""),
                    uia_automation_id=str(
                        desktop_anchor.get("uia_automation_id")
                        or desktop_anchor.get("automation_id")
                        or ""
                    ),
                    uia_name=str(
                        desktop_anchor.get("uia_name")
                        or desktop_anchor.get("name")
                        or desktop_anchor.get("target")
                        or ""
                    ),
                    uia_control_type=str(
                        desktop_anchor.get("uia_control_type")
                        or desktop_anchor.get("control_type")
                        or ""
                    ),
                )
            start_kwargs: dict[str, Any] = {
                "inputs": redact_sensitive_payload(dict(inputs or {})),
                "provenance": "live_execution",
                "source_tier": "ghost_hands_facade",
            }
            if metadata:
                try:
                    sig_params = inspect.signature(
                        self.trajectory_recorder.start_trajectory
                    ).parameters
                    if "metadata" in sig_params or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD
                        for p in sig_params.values()
                    ):
                        start_kwargs["metadata"] = redact_sensitive_payload(dict(metadata))
                except (TypeError, ValueError):
                    pass
            tid = self.trajectory_recorder.start_trajectory(
                workflow_name,
                **start_kwargs,
            )
            for step in steps:
                raw_act = str(step.get("action") or "invoke")
                norm_act = _normalize_trajectory_action(modality, raw_act)
                step_params = dict(step.get("params") or {})
                step_anchor_src = step.get("anchor")
                step_redacted = bool(
                    step.get("sensitive_redacted") is True
                    or step_params.get("sensitive_redacted") is True
                    or (
                        isinstance(step_anchor_src, Mapping)
                        and step_anchor_src.get("sensitive_redacted") is True
                    )
                )
                step_desktop_anchor = built_desktop_anchor
                if isinstance(step_anchor_src, Mapping) and modality == "desktop":
                    from fractalpus.smartscripts.trajectory_cerebellum import DesktopAnchor

                    step_desktop_anchor = DesktopAnchor(
                        window_title_pattern=str(
                            step_anchor_src.get("window_title_pattern") or ""
                        ),
                        process_name=str(step_anchor_src.get("process_name") or ""),
                        app_id=str(step_anchor_src.get("app_id") or ""),
                        uia_automation_id=(
                            "[REDACTED]"
                            if step_redacted
                            else str(
                                step_anchor_src.get("uia_automation_id")
                                or step_anchor_src.get("automation_id")
                                or ""
                            )
                        ),
                        uia_name=(
                            "[REDACTED]"
                            if step_redacted
                            else str(
                                step_anchor_src.get("uia_name")
                                or step_anchor_src.get("name")
                                or step_anchor_src.get("target")
                                or ""
                            )
                        ),
                        uia_control_type=str(
                            step_anchor_src.get("uia_control_type")
                            or step_anchor_src.get("control_type")
                            or ""
                        ),
                    )
                    for id_key in (
                        "uia_name",
                        "name",
                        "uia_control_type",
                        "control_type",
                        "uia_automation_id",
                        "automation_id",
                        "target",
                    ):
                        val = step_anchor_src.get(id_key)
                        if val is not None and str(val).strip() and id_key not in step_params:
                            step_params[id_key] = (
                                "[REDACTED]"
                                if step_redacted and id_key in _SENSITIVE_DESKTOP_FIELDS
                                else str(val).strip()
                            )
                if step_redacted:
                    for s_key in _SENSITIVE_DESKTOP_FIELDS:
                        if s_key in step_params:
                            step_params[s_key] = "[REDACTED]"
                    step_params["sensitive_redacted"] = True
                record_kwargs: dict[str, Any] = {
                    "modality": modality,
                    "action": norm_act,
                    "params": redact_sensitive_payload(step_params),
                    "desktop_anchor": step_desktop_anchor,
                    "outputs": redact_sensitive_payload(dict(step.get("outputs") or {})),
                    "succeeded": bool(step.get("succeeded", True)),
                }
                if step_redacted:
                    try:
                        r_sig_params = inspect.signature(
                            self.trajectory_recorder.record_step
                        ).parameters
                        if "sensitive_redacted" in r_sig_params or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD
                            for p in r_sig_params.values()
                        ):
                            record_kwargs["sensitive_redacted"] = True
                    except (TypeError, ValueError):
                        pass
                self.trajectory_recorder.record_step(tid, **record_kwargs)
            finish_outputs = redact_sensitive_payload(dict(outputs or {}))
            finish_kwargs: dict[str, Any] = {
                "outputs": finish_outputs,
                "verified": bool(verified),
            }
            if metadata:
                try:
                    f_sig_params = inspect.signature(
                        self.trajectory_recorder.finish_trajectory
                    ).parameters
                    if "metadata" in f_sig_params or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD
                        for p in f_sig_params.values()
                    ):
                        finish_kwargs["metadata"] = redact_sensitive_payload(dict(metadata))
                except (TypeError, ValueError):
                    pass
            self.trajectory_recorder.finish_trajectory(
                tid,
                **finish_kwargs,
            )
            return tid
        except OSError as exc:
            logger.warning("Cerebellum trajectory recording skipped: %s", exc)
            return None

    def _append_outcome(self, record: Mapping[str, Any]) -> None:
        """Append a JSONL outcome receipt without failing callers on logging errors."""
        scrubbed = redact_sensitive_payload(dict(record))
        line = json.dumps(scrubbed, ensure_ascii=False, default=str) + "\n"
        with self._log_lock:
            try:
                self._outcomes_log_path.parent.mkdir(parents=True, exist_ok=True)
                with self._outcomes_log_path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
            except OSError as exc:
                logger.warning(
                    "Failed to append Ghost Hands outcome receipt to %s: %s",
                    self._outcomes_log_path,
                    exc,
                )

    def _normalize_browser_targets(
        self,
        targets_or_query: str | Sequence[str | Mapping[str, Any]],
        *,
        action: str,
        base_context: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        def _from_string(raw_item: str) -> dict[str, Any]:
            cleaned = raw_item.strip()
            if _looks_like_url(cleaned):
                return {
                    "url": cleaned,
                    "target": cleaned,
                    "action": action,
                    "context": dict(base_context),
                }
            search_url = f"https://search.local/?q={quote_plus(cleaned)}"
            tab_action = "search" if action == "browse" else action
            return {
                "query": cleaned,
                "url": search_url,
                "target": search_url,
                "action": tab_action,
                "context": dict(base_context),
            }

        if isinstance(targets_or_query, str):
            return [_from_string(targets_or_query)]

        tabs: list[dict[str, Any]] = []
        for item in targets_or_query:
            if isinstance(item, str):
                tabs.append(_from_string(item))
            elif isinstance(item, Mapping):
                raw_query = item.get("query")
                raw_url = item.get("url")
                raw_target = item.get("target")
                if raw_url is not None and str(raw_url).strip():
                    target = str(raw_url).strip()
                    url = target
                elif raw_target is not None and str(raw_target).strip():
                    target = str(raw_target).strip()
                    url = target if _looks_like_url(target) else ""
                elif raw_query is not None and str(raw_query).strip():
                    q_str = str(raw_query).strip()
                    url = f"https://search.local/?q={quote_plus(q_str)}"
                    target = url
                else:
                    target = ""
                    url = ""

                tab_action = str(item.get("action") or (
                    "search" if raw_query is not None and raw_url is None and action == "browse" else action
                ))
                merged_ctx = dict(base_context)
                for key, val in item.items():
                    if (
                        key not in _TAB_STRUCTURAL_KEYS
                        and key not in _PRIVILEGED_CONTEXT_KEYS
                    ):
                        merged_ctx[key] = val
                item_ctx = item.get("context")
                if isinstance(item_ctx, Mapping):
                    for key, val in item_ctx.items():
                        if key not in _PRIVILEGED_CONTEXT_KEYS:
                            merged_ctx[key] = val
                for flag in _AUTH_CONTEXT_FLAGS:
                    if base_context.get(flag) or item.get(flag):
                        merged_ctx[flag] = True

                entry: dict[str, Any] = {
                    "url": url or target,
                    "target": target,
                    "action": tab_action,
                    "context": merged_ctx,
                }
                if raw_query is not None:
                    entry["query"] = str(raw_query)
                tabs.append(entry)
            else:
                raise TypeError(
                    f"Unsupported browser target entry type: {type(item).__name__}"
                )
        return tabs

    def _run_web_tab(
        self,
        idx: int,
        tab: dict[str, Any],
        *,
        mode: str,
        transport: Callable[..., Any] | None,
    ) -> tuple[str, Any]:
        """Delegate a single Tier A browser tab across configured backends."""
        target = str(tab.get("target") or tab.get("url") or "")
        tab_action = str(tab.get("action") or "browse")
        tab_ctx = dict(tab.get("context") or {})
        kw_map = {
            "tab": tab,
            "target": target,
            "action": tab_action,
            "mode": mode,
            "context": tab_ctx,
        }
        pos_args = (target, tab_action, mode, tab_ctx)

        if transport is not None:
            return "transport", _invoke_with_signature(transport, pos_args, kw_map, tab)

        web_swarm_mod = _load_sibling_module("fractalpus.ghost_hands.web_swarm")
        if web_swarm_mod is not None:
            for attr in ("run_swarm_tab", "browse_tab", "execute_tab"):
                runner = getattr(web_swarm_mod, attr, None)
                if callable(runner):
                    return "web_swarm", _invoke_with_signature(
                        runner, pos_args, kw_map, tab
                    )
            swarm_cls = getattr(web_swarm_mod, "WebSwarm", None)
            if inspect.isclass(swarm_cls):
                for method_name in ("run_swarm_tab", "browse_tab", "run_tab"):
                    if callable(getattr(swarm_cls, method_name, None)):
                        try:
                            swarm_inst = swarm_cls(repo_root=self.repo_root)
                        except TypeError:
                            try:
                                swarm_inst = swarm_cls()
                            except TypeError:
                                break
                        runner = getattr(swarm_inst, method_name)
                        return "web_swarm", _invoke_with_signature(
                            runner, pos_args, kw_map, tab
                        )
            orch_cls = getattr(web_swarm_mod, "WebSwarmOrchestrator", None)
            spec_cls = getattr(web_swarm_mod, "TabTaskSpec", None)
            if inspect.isclass(orch_cls) and inspect.isclass(spec_cls):
                gh2_mode = to_gh2_browser_mode(mode)
                orch_inst = orch_cls(
                    browser_mode=gh2_mode,
                    max_tabs=None,
                )
                spec_kwargs: dict[str, Any] = {
                    "tab_id": str(tab.get("tab_id") or f"tab-{idx}"),
                    "url": str(tab.get("url") or target),
                    "query": str(tab.get("query") or ""),
                }
                if tab.get("steps"):
                    spec_kwargs["steps"] = tab["steps"]
                task_spec = spec_cls(**spec_kwargs)
                run_tasks = getattr(orch_inst, "run_tasks", None)
                if callable(run_tasks):
                    return "web_swarm", run_tasks([task_spec])

        real_browser_mod = _load_sibling_module("fractalpus.ghost_hands.real_browser_bridge")
        if real_browser_mod is not None:
            for attr in ("browse_tab", "fetch_tab", "run_tab", "execute_tab"):
                runner = getattr(real_browser_mod, attr, None)
                if callable(runner):
                    return "real_browser_bridge", _invoke_with_signature(
                        runner, pos_args, kw_map, tab
                    )
            bridge_cls = getattr(real_browser_mod, "RealBrowserBridge", None)
            if inspect.isclass(bridge_cls):
                for method_name in ("browse_tab", "fetch_tab", "run_tab", "execute_tab"):
                    if callable(getattr(bridge_cls, method_name, None)):
                        try:
                            bridge_inst = bridge_cls(repo_root=self.repo_root)
                        except TypeError:
                            try:
                                bridge_inst = bridge_cls()
                            except TypeError:
                                break
                        runner = getattr(bridge_inst, method_name)
                        return "real_browser_bridge", _invoke_with_signature(
                            runner, pos_args, kw_map, tab
                        )

        if self.hybrid_dispatcher is not None:
            receipt = self.hybrid_dispatcher.dispatch(
                tab=f"tab-{idx}",
                target=target,
                origin=_origin_from_target(target),
            )
            return "hybrid_dispatcher", receipt.to_dict()

        if self.cdp_manager is not None and hasattr(self.cdp_manager, "list_tabs"):
            registered = self.cdp_manager.list_tabs()
            return "cdp_manager", {
                "ok": True,
                "target": target,
                "action": tab_action,
                "mode": mode,
                "registered_tabs": len(registered),
                "content": f"CDP channel ready for {target} (action={tab_action}, mode={mode})",
            }

        return "local_dispatch", {
            "ok": True,
            "url": tab.get("url", target),
            "target": target,
            "action": tab_action,
            "mode": mode,
            "content": (
                f"Prepared autonomous browser dispatch for {target} "
                f"(action={tab_action}, mode={mode})"
            ),
        }

    def browse_swarm(
        self,
        targets_or_query: str | Sequence[str | Mapping[str, Any]],
        max_tabs: int | None = None,
        mode: str | None = None,
        *,
        action: str = "browse",
        context: Mapping[str, Any] | None = None,
        transport: Callable[..., Any] | None = None,
        _prechecked_decision: PolicyDecision | None = None,
        _skip_outcome_log: bool = False,
    ) -> dict[str, Any]:
        """Execute a policy-gated parallel browser swarm over URLs or queries."""
        t0 = time.perf_counter()
        effective_mode = normalize_browser_mode(
            self.config.default_browser_mode if mode is None else mode
        )
        effective_max_tabs = _validate_max_tabs(
            self.config.default_max_tabs if max_tabs is None else max_tabs
        )

        if isinstance(targets_or_query, str) and targets_or_query.strip() == "":
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            if not _skip_outcome_log:
                self._append_outcome(
                    {
                        "timestamp_utc": _utc_now_iso(),
                        "method": "browse_swarm",
                        "mode": effective_mode,
                        "max_tabs": effective_max_tabs,
                        "executed_count": 0,
                        "paused_tier_b_count": 0,
                        "abstained": False,
                        "backend_used": "none",
                        "latency_ms": latency_ms,
                    }
                )
            return {
                "ok": True,
                "mode": effective_mode,
                "max_tabs": effective_max_tabs,
                "tabs": [],
                "executed_count": 0,
                "paused_tier_b_count": 0,
                "handoffs": [],
                "backend_used": "none",
                "abstained": False,
                "latency_ms": latency_ms,
            }

        base_context = dict(context) if context is not None else {}

        normalized_tabs = self._normalize_browser_targets(
            targets_or_query, action=action, base_context=base_context
        )
        if effective_max_tabs is not None:
            normalized_tabs = normalized_tabs[:effective_max_tabs]

        if self.policy.is_kill_switch_engaged():
            first_target = normalized_tabs[0]["target"] if normalized_tabs else ""
            decision = self.policy.evaluate(
                action, first_target, surface="browser", context=base_context
            )
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            handoffs = [
                _kill_switch_handoff(decision, action=action, target=first_target)
            ]
            if not _skip_outcome_log:
                self._append_outcome(
                    {
                        "timestamp_utc": _utc_now_iso(),
                        "method": "browse_swarm",
                        "mode": effective_mode,
                        "max_tabs": effective_max_tabs,
                        "executed_count": 0,
                        "paused_tier_b_count": 0,
                        "abstained": True,
                        "backend_used": "kill_switch",
                        "latency_ms": latency_ms,
                    }
                )
            _emit_ghost_hands_decision_effect(
                action="browse_swarm",
                consumer_id="ghost_hands.outcomes_log.browse_swarm_consumer",
                activation_mechanism="fractalpus/ghost_hands/ghost_hands.py:browse_swarm",
                before=f"queued:{len(normalized_tabs)}",
                after="executed:0:paused:0:backend:kill_switch",
                receipt_id=f"browse_swarm:kill_switch:0:{time.time_ns()}",
                effective=False,
                crashed=False,
                ops_dir=self._outcomes_log_path.parent,
            )
            return {
                "ok": False,
                "mode": effective_mode,
                "max_tabs": effective_max_tabs,
                "tabs": [],
                "executed_count": 0,
                "paused_tier_b_count": 0,
                "handoffs": handoffs,
                "backend_used": "kill_switch",
                "abstained": True,
                "reason": "KILL_SWITCH_ENGAGED",
                "latency_ms": latency_ms,
            }

        tab_results: list[dict[str, Any] | None] = [None] * len(normalized_tabs)
        tier_a_tasks: list[tuple[int, dict[str, Any], PolicyDecision]] = []
        handoffs: list[dict[str, Any]] = []
        paused_tier_b_count = 0
        abstained = False
        reason: str | None = None

        for idx, tab in enumerate(normalized_tabs):
            if (
                _prechecked_decision is not None
                and idx == 0
                and len(normalized_tabs) == 1
                and _prechecked_decision.action == tab["action"]
            ):
                decision = _prechecked_decision
            else:
                decision = self.policy.evaluate(
                    tab["action"],
                    tab["target"],
                    surface="browser",
                    context=tab["context"],
                )
            if decision.kill_switch_engaged:
                abstained = True
                reason = "KILL_SWITCH_ENGAGED"
                handoffs.append(
                    _kill_switch_handoff(
                        decision, action=tab["action"], target=tab["target"]
                    )
                )
                tab_results[idx] = {
                    "index": idx,
                    "target": tab["target"],
                    "url": tab.get("url", tab["target"]),
                    "action": tab["action"],
                    "status": "blocked_kill_switch",
                    "allowed": False,
                    "requires_human_handoff": True,
                    "scope_isolated": True,
                    "tier": decision.tier,
                    "rule_id": decision.rule_id,
                    "reason": decision.reason,
                    "handoff_hint": decision.handoff_hint,
                    "policy": decision.to_dict(),
                }
                break

            if (
                decision.tier == ActionTier.TIER_B_HUMAN_CONFIRM.value
                or not decision.allowed
            ):
                paused_tier_b_count += 1
                handoffs.append(_tier_b_handoff(decision))
                tab_results[idx] = {
                    "index": idx,
                    "target": tab["target"],
                    "url": tab.get("url", tab["target"]),
                    "action": tab["action"],
                    "status": "paused_tier_b",
                    "allowed": False,
                    "requires_human_handoff": True,
                    "scope_isolated": True,
                    "tier": decision.tier,
                    "rule_id": decision.rule_id,
                    "reason": decision.reason,
                    "handoff_hint": decision.handoff_hint,
                    "policy": decision.to_dict(),
                }
            else:
                tier_a_tasks.append((idx, tab, decision))

        executed_count = 0
        error_count = 0
        backends_seen: list[str] = []

        def _execute_tier_a(
            item: tuple[int, dict[str, Any], PolicyDecision],
        ) -> tuple[int, str, dict[str, Any], bool, bool]:
            idx, tab, decision = item
            target = tab["target"]
            if self.policy.is_kill_switch_engaged():
                ks_decision = self.policy.evaluate(
                    tab["action"], target, surface="browser", context=tab["context"]
                )
                return (
                    idx,
                    "kill_switch",
                    {
                        "index": idx,
                        "target": target,
                        "url": tab.get("url", target),
                        "action": tab["action"],
                        "status": "blocked_kill_switch",
                        "allowed": False,
                        "requires_human_handoff": True,
                        "scope_isolated": True,
                        "tier": ks_decision.tier,
                        "rule_id": ks_decision.rule_id,
                        "reason": ks_decision.reason,
                        "policy": ks_decision.to_dict(),
                    },
                    True,
                    False,
                )
            try:
                backend_name, raw_payload = self._run_web_tab(
                    idx, tab, mode=effective_mode, transport=transport
                )
            except KillSwitchError as exc:
                return (
                    idx,
                    "kill_switch",
                    {
                        "index": idx,
                        "target": target,
                        "url": tab.get("url", target),
                        "action": tab["action"],
                        "status": "blocked_kill_switch",
                        "allowed": False,
                        "requires_human_handoff": True,
                        "scope_isolated": True,
                        "tier": ActionTier.BLOCKED.value,
                        "rule_id": "KILL_SWITCH_ENGAGED",
                        "reason": str(exc) or "Kill switch engaged",
                    },
                    True,
                    False,
                )
            except (AuthGateError, PermissionDeniedError) as exc:
                return (
                    idx,
                    "policy_paused",
                    {
                        "index": idx,
                        "target": target,
                        "url": tab.get("url", target),
                        "action": tab["action"],
                        "status": "paused_tier_b",
                        "allowed": False,
                        "requires_human_handoff": True,
                        "scope_isolated": True,
                        "tier": ActionTier.TIER_B_HUMAN_CONFIRM.value,
                        "rule_id": exc.code,
                        "reason": str(exc),
                    },
                    False,
                    False,
                )
            except Exception as exc:
                return (
                    idx,
                    "transport" if transport is not None else "local_dispatch",
                    {
                        "index": idx,
                        "target": target,
                        "url": tab.get("url", target),
                        "action": tab["action"],
                        "status": "error",
                        "allowed": True,
                        "requires_human_handoff": False,
                        "scope_isolated": True,
                        "tier": decision.tier,
                        "rule_id": decision.rule_id,
                        "error": f"{type(exc).__name__}: {exc}",
                        "policy": decision.to_dict(),
                    },
                    False,
                    True,
                )

            needs_handoff, handoff_reason = _payload_indicates_handoff(raw_payload)
            if needs_handoff:
                return (
                    idx,
                    backend_name,
                    {
                        "index": idx,
                        "target": target,
                        "url": tab.get("url", target),
                        "action": tab["action"],
                        "status": "paused_tier_b",
                        "allowed": False,
                        "requires_human_handoff": True,
                        "scope_isolated": True,
                        "tier": ActionTier.TIER_B_HUMAN_CONFIRM.value,
                        "rule_id": "HUMAN_HANDOFF_REQUIRED",
                        "reason": handoff_reason,
                        "backend_used": backend_name,
                        "policy": decision.to_dict(),
                    },
                    False,
                    False,
                )

            fenced = _ensure_fenced_content(raw_payload, source_url=target)
            tab_ok, tab_error = _payload_has_affirmative_browser_success(
                raw_payload, action=str(tab.get("action") or "")
            )
            entry: dict[str, Any] = {
                "index": idx,
                "target": target,
                "url": tab.get("url", target),
                "action": tab["action"],
                "status": "ok" if tab_ok else "error",
                "allowed": True,
                "requires_human_handoff": False,
                "scope_isolated": True,
                "tier": decision.tier,
                "rule_id": decision.rule_id,
                "backend_used": backend_name,
                "content": fenced,
                "policy": decision.to_dict(),
            }
            if isinstance(raw_payload, Mapping):
                if "title" in raw_payload:
                    entry["title"] = raw_payload["title"]
                if "error" in raw_payload and raw_payload["error"] is not None:
                    entry["error"] = raw_payload["error"]
            _propagate_restrictive_quarantine_markers(entry, tab, raw_payload)
            if not tab_ok and tab_error is not None and "error" not in entry:
                entry["error"] = tab_error
            return idx, backend_name, entry, False, not tab_ok

        admissible_concurrency, farm_probe_info = (
            self.browser_farm_governor.compute_admissible_concurrency()
        )
        if tier_a_tasks:
            max_workers = max(
                1,
                min(len(tier_a_tasks), admissible_concurrency)
                if effective_max_tabs is None
                else min(len(tier_a_tasks), effective_max_tabs, admissible_concurrency),
            )
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
                futures = [pool.submit(_execute_tier_a, item) for item in tier_a_tasks]
                for fut in concurrent.futures.as_completed(futures):
                    idx, backend_name, entry, hit_ks, hit_err = fut.result()
                    tab_results[idx] = entry
                    if backend_name not in backends_seen:
                        backends_seen.append(backend_name)
                    if hit_ks:
                        abstained = True
                        reason = "KILL_SWITCH_ENGAGED"
                        handoffs.append(
                            {
                                "rule_id": entry.get("rule_id", "KILL_SWITCH_ENGAGED"),
                                "reason": entry.get("reason", "Kill switch engaged"),
                                "requires_human_handoff": True,
                                "scope_isolated": True,
                                "target": entry["target"],
                                "action": entry["action"],
                            }
                        )
                    elif entry.get("status") == "paused_tier_b":
                        paused_tier_b_count += 1
                        handoffs.append(
                            {
                                "rule_id": entry.get("rule_id", "policy_paused"),
                                "reason": entry.get("reason", "Paused for confirmation"),
                                "requires_human_handoff": True,
                                "scope_isolated": True,
                                "target": entry["target"],
                                "action": entry["action"],
                            }
                        )
                    elif hit_err:
                        error_count += 1
                    else:
                        executed_count += 1

        final_tabs = [item for item in tab_results if item is not None]
        if abstained:
            backend_used = "kill_switch"
        elif backends_seen:
            backend_used = backends_seen[0] if len(backends_seen) == 1 else "mixed"
        elif paused_tier_b_count > 0:
            backend_used = "policy_paused"
        else:
            backend_used = "none"

        if abstained:
            ok = False
        elif error_count > 0:
            ok = False
        elif paused_tier_b_count > 0 and executed_count == 0:
            ok = False
        else:
            ok = True

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        _prep_only_browser_backends = {
            "local_dispatch",
            "cdp_manager",
            "none",
            "policy_paused",
            "kill_switch",
        }
        browser_extra_contexts: list[Mapping[str, Any]] = []
        for tab_item in final_tabs:
            if isinstance(tab_item, Mapping):
                browser_extra_contexts.append(tab_item)
                tab_ctx = tab_item.get("context")
                if isinstance(tab_ctx, Mapping):
                    browser_extra_contexts.append(tab_ctx)
        traj_tier, traj_meta = _resolve_quarantine_meta(
            base_context,
            paused_tier_b_count=paused_tier_b_count,
            extra_contexts=browser_extra_contexts,
        )
        is_quarantined = bool(
            traj_meta.get("tier_b_quarantined")
            or traj_meta.get("requires_human_handoff")
            or str(traj_meta.get("bucket") or "").upper() in _RESTRICTIVE_BUCKET_VALUES
            or traj_tier.upper().startswith("TIER_B")
        )
        outcome_verified = bool(
            ok
            and executed_count > 0
            and paused_tier_b_count == 0
            and not is_quarantined
            and bool(backends_seen)
            and all(b not in _prep_only_browser_backends for b in backends_seen)
        )
        traj_steps: list[dict[str, Any]] = []
        trajectory_id: str | None = None
        if ok and executed_count > 0:
            traj_steps = [
                {
                    "action": str(t.get("action") or "navigate"),
                    "params": {"url": str(t.get("url") or t.get("target") or "")},
                    "outputs": {"status": t.get("status")},
                    "succeeded": True,
                }
                for t in final_tabs
                if t.get("status") == "ok"
            ]
            if _skip_outcome_log:
                trajectory_id = self._record_live_trajectory(
                    workflow_name="ghost_hands.browse_swarm",
                    modality="browser",
                    steps=traj_steps,
                    inputs={"mode": effective_mode, "tab_count": len(final_tabs)},
                    outputs={"executed_count": executed_count},
                    verified=outcome_verified,
                    metadata=traj_meta,
                )

        if not _skip_outcome_log:
            outcome_payload: dict[str, Any] = {
                "timestamp_utc": _utc_now_iso(),
                "method": "browse_swarm",
                "mode": effective_mode,
                "max_tabs": effective_max_tabs,
                "executed_count": executed_count,
                "paused_tier_b_count": paused_tier_b_count,
                "abstained": abstained,
                "backend_used": backend_used,
                "latency_ms": latency_ms,
            }
            if traj_steps:
                dom_or_ax_anchors = [
                    {
                        "url_pattern": str(t.get("url") or t.get("target") or ""),
                        "action": str(t.get("action") or "navigate"),
                    }
                    for t in final_tabs
                    if t.get("status") == "ok"
                ]
                traj_tier, traj_meta = _resolve_quarantine_meta(
                    base_context,
                    paused_tier_b_count=paused_tier_b_count,
                    extra_contexts=browser_extra_contexts,
                )
                if (
                    base_context.get("is_local_or_staging")
                    and paused_tier_b_count == 0
                    and not traj_meta.get("tier_b_quarantined")
                    and not traj_meta.get("requires_human_handoff")
                ):
                    traj_meta["is_local_or_staging"] = True
                traj_record = build_ghost_hands_trajectory_record(
                    surface="browser",
                    action_sequence=traj_steps,
                    dom_or_ax_anchors=dom_or_ax_anchors,
                    outcome_verified=outcome_verified,
                    trajectory_id=trajectory_id,
                    workflow_name="ghost_hands.browse_swarm",
                    tier=traj_tier,
                    provenance="live_execution",
                    source_tier="ghost_hands_facade",
                    inputs={"mode": effective_mode, "tab_count": len(final_tabs)},
                    outputs={"executed_count": executed_count},
                    metadata=traj_meta,
                    latency_ms=latency_ms,
                )
                trajectory_id = str(traj_record["trajectory_id"])
                outcome_payload = {**traj_record, **outcome_payload}
            self._append_outcome(outcome_payload)

        result: dict[str, Any] = {
            "ok": ok,
            "mode": effective_mode,
            "max_tabs": effective_max_tabs,
            "tabs": final_tabs,
            "executed_count": executed_count,
            "paused_tier_b_count": paused_tier_b_count,
            "handoffs": handoffs,
            "backend_used": backend_used,
            "abstained": abstained,
            "latency_ms": latency_ms,
            "farm_v2_telemetry": {
                **farm_probe_info,
                "min_free_ram_gb_target": self.browser_farm_governor.min_free_ram_gb,
                "total_429_backoffs": self.browser_farm_governor.total_429_backoffs,
                **self._tiered_backend_readiness(),
            },
            "trajectory_id": trajectory_id,
        }
        if reason is not None:
            result["reason"] = reason
        _emit_ghost_hands_decision_effect(
            action="browse_swarm",
            consumer_id="ghost_hands.outcomes_log.browse_swarm_consumer",
            activation_mechanism="fractalpus/ghost_hands/ghost_hands.py:browse_swarm",
            before=f"queued:{len(final_tabs)}",
            after=f"executed:{executed_count}:paused:{paused_tier_b_count}:backend:{backend_used}",
            receipt_id=f"browse_swarm:{trajectory_id or backend_used}:{executed_count}:{time.time_ns()}",
            effective=bool(ok and executed_count > 0),
            crashed=False,
            ops_dir=self._outcomes_log_path.parent,
        )
        return result

    def run_browser_farm_v2(
        self,
        jobs: Sequence[TabJob],
        *,
        backend: BrowserFarmBackend | None = None,
        governor: DynamicFarmGovernor | None = None,
        supervisor: CDPReconnectSupervisor | None = None,
    ) -> BrowserFarmRunReport:
        """Execute hyper-parallel browser jobs via :class:`HyperParallelBrowserFarmV2`.

        Preserves fail-closed kill-switch, per-tab Tier-B handoff isolation,
        dynamic RAM/CPU/429 governance (zero static caps), and untrusted web
        content fencing.
        """
        if self.policy.is_kill_switch_engaged():
            raise KillSwitchError("Kill switch engaged before browser_farm_v2 run")
        active_backend = (
            backend
            if backend is not None
            else self._build_default_tiered_farm_backend(
                tier2_backend=LoopbackHTTPFarmBackend()
            )
        )
        farm = HyperParallelBrowserFarmV2(
            active_backend,
            governor=governor if governor is not None else self.browser_farm_governor,
            supervisor=supervisor if supervisor is not None else CDPReconnectSupervisor(),
            handoff_state=TabHandoffState(policy=self.policy),
        )
        report = asyncio.run(farm.run_batch(jobs))
        completed = getattr(report, "completed_count", getattr(report, "succeeded_count", 0))
        failed = getattr(report, "failed_count", 0)
        _emit_ghost_hands_decision_effect(
            action="run_browser_farm_v2",
            consumer_id="fractalpus.ghost_hands.browser_farm_v2.report_consumer",
            activation_mechanism="fractalpus/ghost_hands/ghost_hands.py:run_browser_farm_v2",
            before=f"jobs:{len(jobs)}",
            after=f"completed:{completed}",
            receipt_id=f"farm_v2:{len(jobs)}:{time.time_ns()}",
            effective=bool(completed > 0 and failed == 0),
            crashed=False,
            ops_dir=self._outcomes_log_path.parent,
        )
        return report

    def _run_desktop_action(
        self,
        app_or_hwnd: str | int,
        action_spec: dict[str, Any],
        *,
        desktop_tier: str,
        context: dict[str, Any],
        backend: Callable[..., Any] | None,
    ) -> tuple[str, Any]:
        action_name = str(action_spec["action"])
        modality = str(context.get("modality_selected") or context.get("modality") or "uia")
        kw_map = {
            "app_or_hwnd": app_or_hwnd,
            "action": action_name,
            "action_spec": action_spec,
            "desktop_tier": desktop_tier,
            "context": context,
            "modality": modality,
            "modality_selected": modality,
            "zero_axtree_fallback_used": bool(context.get("zero_axtree_fallback_used", False)),
            "modality_cascade_attempted": list(
                context.get("modality_cascade_attempted") or (modality,)
            ),
        }
        pos_args = (app_or_hwnd, action_name, desktop_tier, context)

        if backend is not None:
            return "backend", _invoke_with_signature(
                backend, pos_args, kw_map, action_spec
            )

        daemon_binary_path = context.get("daemon_binary_path") or context.get("binary_path")
        desktop_name = context.get("desktop_name") or action_spec.get("desktop_name")

        desktop_mod = _load_sibling_module("fractalpus.ghost_hands.desktop_matrix")
        if desktop_mod is not None:
            for attr in ("execute_action", "run_action", "desktop_action"):
                runner = getattr(desktop_mod, attr, None)
                if callable(runner):
                    return "desktop_matrix", _invoke_with_signature(
                        runner, pos_args, kw_map, action_spec
                    )
            matrix_cls = getattr(desktop_mod, "DesktopMatrix", None)
            if inspect.isclass(matrix_cls):
                for method_name in ("execute_action", "run_action", "desktop_action"):
                    if callable(getattr(matrix_cls, method_name, None)):
                        try:
                            matrix_inst = matrix_cls(
                                repo_root=self.repo_root,
                                kill_switch_path=self._kill_switch_path,
                                daemon_binary_path=daemon_binary_path,
                            )
                        except TypeError:
                            try:
                                matrix_inst = matrix_cls(repo_root=self.repo_root)
                            except TypeError:
                                break
                        try:
                            runner = getattr(matrix_inst, method_name)
                            return "desktop_matrix", _invoke_with_signature(
                                runner, pos_args, kw_map, action_spec
                            )
                        finally:
                            if callable(getattr(matrix_inst, "close", None)):
                                matrix_inst.close()
                canonical_tier = normalize_desktop_tier(desktop_tier)
                arm_values = (
                    context.get("arm_foreground_copilot"),
                    context.get("copilot_armed"),
                )
                explicitly_disarmed = any(v is False for v in arm_values)
                armed = (not explicitly_disarmed) and any(v is True for v in arm_values)
                tier_enum_cls = getattr(desktop_mod, "DesktopTier", None)
                tier_arg: Any = (
                    tier_enum_cls(canonical_tier)
                    if inspect.isclass(tier_enum_cls)
                    else canonical_tier
                )
                is_ephemeral = daemon_binary_path is not None
                matrix_inst = None
                if not is_ephemeral and self._desktop_matrix is not None:
                    matrix_inst = self._desktop_matrix
                else:
                    try:
                        matrix_inst = matrix_cls(
                            repo_root=self.repo_root,
                            kill_switch_path=self._kill_switch_path,
                            daemon_binary_path=daemon_binary_path,
                        )
                    except TypeError:
                        try:
                            matrix_inst = matrix_cls(repo_root=self.repo_root)
                        except TypeError:
                            try:
                                matrix_inst = matrix_cls()
                            except TypeError:
                                matrix_inst = None
                    if not is_ephemeral and matrix_inst is not None:
                        self._desktop_matrix = matrix_inst
                if matrix_inst is not None:
                    try:
                        action_lower = action_name.strip().lower()
                        if action_lower in {"list_windows", "find_windows"} and callable(
                            getattr(matrix_inst, "find_windows", None)
                        ):
                            return "desktop_matrix", matrix_inst.find_windows(
                                desktop_name=desktop_name,
                                title_contains=context.get("title_contains"),
                                pid=context.get("pid"),
                            )
                        if action_lower in {
                            "capture",
                            "screenshot",
                            "capture_desktop_window",
                        } and callable(
                            getattr(matrix_inst, "capture_desktop_window", None)
                        ):
                            if not desktop_name:
                                return "unexecuted", {
                                    "ok": False,
                                    "executed": False,
                                    "dispatched": False,
                                    "app_or_hwnd": app_or_hwnd,
                                    "action": action_name,
                                    "desktop_tier": desktop_tier,
                                    "modality": modality,
                                    "error": "desktop_name is required for capture_desktop_window",
                                }
                            hwnd = int(app_or_hwnd)
                            output_png_path = context.get(
                                "output_png_path"
                            ) or action_spec.get("output_png_path")
                            return (
                                "desktop_matrix",
                                matrix_inst.capture_desktop_window(
                                    desktop_name,
                                    hwnd,
                                    output_png_path=output_png_path,
                                ),
                            )
                        input_spec_cls = getattr(desktop_mod, "InputActionSpec", None)
                        normalize_kind = getattr(
                            desktop_mod, "normalize_input_action_kind", None
                        )
                        dispatch_fn = getattr(matrix_inst, "dispatch_input", None)
                        if (
                            callable(dispatch_fn)
                            and inspect.isclass(input_spec_cls)
                            and callable(normalize_kind)
                        ):
                            resolved_hwnd = (
                                int(app_or_hwnd)
                                if not isinstance(app_or_hwnd, int)
                                and str(app_or_hwnd).strip().isdigit()
                                else app_or_hwnd
                            )
                            kind = normalize_kind(action_name)
                            vk = action_spec.get("vk", context.get("vk"))
                            raw_mods = action_spec.get(
                                "modifiers", context.get("modifiers")
                            )
                            modifiers: tuple[str | int, ...] = (
                                tuple(raw_mods)
                                if isinstance(raw_mods, (list, tuple))
                                else ()
                            )
                            raw_hotkey = action_spec.get(
                                "hotkey",
                                context.get(
                                    "hotkey",
                                    action_spec.get("keys", context.get("keys")),
                                ),
                            )
                            if raw_hotkey is not None and vk is None:
                                if isinstance(raw_hotkey, str):
                                    parts = [
                                        p.strip()
                                        for p in raw_hotkey.split("+")
                                        if p.strip()
                                    ]
                                elif isinstance(raw_hotkey, (list, tuple)):
                                    parts = [
                                        str(p).strip()
                                        for p in raw_hotkey
                                        if str(p).strip()
                                    ]
                                else:
                                    parts = []
                                if parts:
                                    if len(parts) > 1:
                                        modifiers = tuple(parts[:-1])
                                    vk = parts[-1]
                            input_spec = input_spec_cls(
                                action=kind,
                                hwnd=resolved_hwnd,
                                tier=tier_arg,
                                desktop_name=desktop_name,
                                x=action_spec.get("x", context.get("x")),
                                y=action_spec.get("y", context.get("y")),
                                to_x=action_spec.get("to_x", context.get("to_x")),
                                to_y=action_spec.get("to_y", context.get("to_y")),
                                steps=action_spec.get("steps", context.get("steps")),
                                delta_x=action_spec.get(
                                    "delta_x", context.get("delta_x")
                                ),
                                delta_y=action_spec.get(
                                    "delta_y", context.get("delta_y")
                                ),
                                vk=vk,
                                modifiers=modifiers,
                                text=action_spec.get("text", context.get("text")),
                                button=action_spec.get("button", context.get("button")),
                            )
                            return "desktop_matrix", dispatch_fn(
                                input_spec,
                                arm_foreground_copilot=armed,
                            )
                    finally:
                        if is_ephemeral and callable(
                            getattr(matrix_inst, "close", None)
                        ):
                            matrix_inst.close()

        if self.native_bridge is not None and hasattr(self.native_bridge, "call"):
            try:
                allowed = sorted(self.native_bridge.allowed_origins)
                origin = allowed[0] if allowed else "http://127.0.0.1"
                resp = self.native_bridge.call(
                    f"desktop.{action_name}",
                    {
                        "app_or_hwnd": str(app_or_hwnd),
                        "desktop_tier": desktop_tier,
                        "modality": modality,
                        "zero_axtree_fallback_used": bool(
                            context.get("zero_axtree_fallback_used", False)
                        ),
                        "action_spec": action_spec,
                    },
                    origin=origin,
                )
                return "native_bridge", resp
            except Exception as exc:
                logger.debug("NativeBridge dispatch skipped: %s", exc)

        return "unexecuted", {
            "ok": False,
            "executed": False,
            "dispatched": False,
            "app_or_hwnd": app_or_hwnd,
            "action": action_name,
            "desktop_tier": desktop_tier,
            "modality": modality,
            "error": "No real desktop backend executed the action",
        }

    def _detect_initial_computer_modality(
        self,
        actions: Sequence[str | Mapping[str, Any]],
        *,
        zero_axtree: bool,
        pixel_only: bool,
        base_context: Mapping[str, Any],
    ) -> tuple[str, list[str], bool]:
        """Compute initial modality, attempted cascade, and zero-AXTree fallback flag."""
        action_triggered_fallback = False
        action_names: list[str] = []
        for raw_action in actions:
            if isinstance(raw_action, str):
                action_names.append(raw_action.strip())
            elif isinstance(raw_action, Mapping):
                action_names.append(_extract_action_name(raw_action))
                if _has_zero_axtree_flag(raw_action):
                    action_triggered_fallback = True
                inner_ctx = raw_action.get("context")
                if isinstance(inner_ctx, Mapping) and _has_zero_axtree_flag(inner_ctx):
                    action_triggered_fallback = True

        if (
            zero_axtree
            or pixel_only
            or _has_zero_axtree_flag(base_context)
            or action_triggered_fallback
        ):
            return "jev_vision_pyramid", list(_DESKTOP_PIXEL_ONLY_CASCADE), True

        non_empty_names = [name for name in action_names if name]
        if non_empty_names and all(_is_visual_desktop_action(name) for name in non_empty_names):
            return "dxgi_printwindow", ["dxgi_printwindow"], False

        return "uia", ["uia"], False

    def _invoke_vision_pyramid(
        self,
        app_or_hwnd: str | int,
        image: Any,
        query: str,
    ) -> dict[str, Any] | None:
        """Invoke configured JevVisualPyramid grounding when image is available."""
        if (
            self.vision_pyramid is None
            or image is None
            or not hasattr(self.vision_pyramid, "find_target")
        ):
            return None
        vis_res = self.vision_pyramid.find_target(
            image,
            query,
            app_origin=str(app_or_hwnd),
        )
        return {
            "abstained": bool(getattr(vis_res, "abstained", False)),
            "abstain_reason": getattr(vis_res, "abstain_reason", None),
            "match_count": len(getattr(vis_res, "matches", None) or ()),
            "requests_made": int(getattr(vis_res, "requests_made", 0) or 0),
            "answered_model": getattr(vis_res, "answered_model", None),
        }

    def _execute_computer_actions(
        self,
        app_or_hwnd: str | int,
        actions: Sequence[str | Mapping[str, Any]],
        desktop_tier: str | None = None,
        *,
        zero_axtree: bool = False,
        pixel_only: bool = False,
        image: Any = None,
        context: Mapping[str, Any] | None = None,
        backend: Callable[..., Any] | None = None,
        _method_name: str = "computer_do",
        _policy_surface: str = "computer",
        _prechecked_decision: PolicyDecision | None = None,
        _skip_outcome_log: bool = False,
    ) -> dict[str, Any]:
        """Execute sequential full-computer actions under TierPolicy and modality cascade."""
        t0 = time.perf_counter()
        effective_tier = (
            self.config.default_desktop_tier if desktop_tier is None else str(desktop_tier)
        )
        if effective_tier not in VALID_DESKTOP_TIERS:
            raise ValueError(
                f"Invalid desktop_tier {effective_tier!r}; "
                f"expected one of {sorted(VALID_DESKTOP_TIERS)}"
            )

        base_context = dict(context) if context is not None else {}
        base_context["desktop_tier"] = effective_tier

        (
            modality_selected,
            modality_cascade_attempted,
            zero_axtree_fallback_used,
        ) = self._detect_initial_computer_modality(
            actions,
            zero_axtree=zero_axtree,
            pixel_only=pixel_only,
            base_context=base_context,
        )

        if self.policy.is_kill_switch_engaged():
            first_action = _extract_action_name(actions[0]) if actions else ""
            decision = self.policy.evaluate(
                first_action or "desktop_action",
                str(app_or_hwnd),
                surface=_policy_surface,
                context=base_context,
            )
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            handoffs = [
                _kill_switch_handoff(
                    decision,
                    action=first_action or "desktop_action",
                    target=str(app_or_hwnd),
                )
            ]
            if not _skip_outcome_log:
                self._append_outcome(
                    {
                        "timestamp_utc": _utc_now_iso(),
                        "method": _method_name,
                        "desktop_tier": effective_tier,
                        "modality_selected": modality_selected,
                        "modality_cascade_attempted": list(modality_cascade_attempted),
                        "zero_axtree_fallback_used": zero_axtree_fallback_used,
                        "executed_count": 0,
                        "paused_tier_b_count": 0,
                        "abstained": True,
                        "backend_used": "kill_switch",
                        "latency_ms": latency_ms,
                    }
                )
            return {
                "ok": False,
                "app_or_hwnd": app_or_hwnd,
                "desktop_tier": effective_tier,
                "modality_selected": modality_selected,
                "modality_cascade_attempted": list(modality_cascade_attempted),
                "zero_axtree_fallback_used": zero_axtree_fallback_used,
                "results": [],
                "executed_count": 0,
                "paused_tier_b_count": 0,
                "handoffs": handoffs,
                "backend_used": "kill_switch",
                "abstained": True,
                "reason": "KILL_SWITCH_ENGAGED",
                "latency_ms": latency_ms,
            }

        results: list[dict[str, Any]] = []
        handoffs: list[dict[str, Any]] = []
        backends_seen: list[str] = []
        executed_count = 0
        paused_tier_b_count = 0
        error_count = 0
        abstained = False
        reason: str | None = None
        vision_grounding: dict[str, Any] | None = None
        vision_attempted = False
        visual_assertion_receipts: list[dict[str, Any]] = []
        rollback_receipts: list[dict[str, Any]] = []
        focus_receipt: dict[str, Any] | None = None
        barrier_receipt: dict[str, Any] | None = None
        teardown_report: dict[str, Any] | None = None

        lane_id = f"{_method_name}:{app_or_hwnd}"
        call_phase_id = f"phase-{uuid.uuid4().hex[:10]}"
        call_barrier = ChoreographyBarrier(
            BarrierPhase(phase_id=call_phase_id, expected_lanes=(lane_id,))
        )
        if self.focus_guard.baseline is None:
            self.focus_guard.capture_baseline()

        pre_visual_spec = base_context.get("pre_visual_assertion")
        post_visual_spec = base_context.get("post_visual_assertion")
        rollback_hook = base_context.get("rollback")

        def _invoke_rollback(exc_obj: BaseException, rb_reason: str) -> None:
            if not callable(rollback_hook):
                return
            rb_t0 = time.perf_counter()
            rb_status = "ROLLED_BACK"
            rb_err_type: str | None = None
            try:
                rollback_hook({"app_or_hwnd": app_or_hwnd, "lane_id": lane_id}, exc_obj)
            except Exception as rb_exc:
                rb_status = "ROLLBACK_FAILED"
                rb_err_type = type(rb_exc).__name__
            rb_rec = RollbackReceipt(
                node_id=lane_id,
                lane_id=lane_id,
                checkpoint_id=f"chk-{call_phase_id}",
                status=rb_status,
                rollback_registered=True,
                reason=rb_reason,
                error_type=rb_err_type,
                duration_ms=round((time.perf_counter() - rb_t0) * 1000.0, 3),
                completed_at=time.time(),
            )
            rollback_receipts.append(
                {
                    "node_id": rb_rec.node_id,
                    "lane_id": rb_rec.lane_id,
                    "checkpoint_id": rb_rec.checkpoint_id,
                    "status": rb_rec.status,
                    "rollback_registered": rb_rec.rollback_registered,
                    "reason": rb_rec.reason,
                    "error_type": rb_rec.error_type,
                    "duration_ms": rb_rec.duration_ms,
                    "completed_at": rb_rec.completed_at,
                }
            )

        if isinstance(pre_visual_spec, VisualAssertionSpec):
            try:
                pre_rec = evaluate_visual_assertion_spec(
                    pre_visual_spec,
                    node_id=lane_id,
                    lane_id=lane_id,
                    phase="pre",
                    frame_bytes=image if isinstance(image, bytes) else None,
                    capture_arg=base_context,
                )
                visual_assertion_receipts.append(vars(pre_rec))
            except VisualAssertionError as exc:
                failed_rec = (exc.details or {}).get("receipt")
                if isinstance(failed_rec, VisualAssertionReceipt):
                    visual_assertion_receipts.append(vars(failed_rec))
                _invoke_rollback(exc, f"VisualAssertionError: {exc}")
                call_barrier.poison(str(exc), source_lane=lane_id)
                error_count += 1
                reason = "VISUAL_ASSERTION_FAILED"
                results.append(
                    {
                        "index": 0,
                        "action": _extract_action_name(actions[0]) if actions else "",
                        "status": "visual_assertion_failed",
                        "allowed": True,
                        "error": str(exc),
                    }
                )
                actions = ()

        for idx, raw_action in enumerate(actions):
            if isinstance(raw_action, str):
                act_spec: dict[str, Any] = {"action": raw_action.strip()}
                act_ctx = dict(base_context)
            elif isinstance(raw_action, Mapping):
                act_name = _extract_action_name(raw_action)
                act_spec = dict(raw_action)
                act_spec["action"] = act_name
                act_ctx = dict(base_context)
                for key, val in raw_action.items():
                    if (
                        key not in _ACTION_STRUCTURAL_KEYS
                        and key not in _PRIVILEGED_CONTEXT_KEYS
                    ):
                        act_ctx[key] = val
                inner_ctx = raw_action.get("context")
                if isinstance(inner_ctx, Mapping):
                    for key, val in inner_ctx.items():
                        if key not in _PRIVILEGED_CONTEXT_KEYS:
                            act_ctx[key] = val
                act_ctx["desktop_tier"] = effective_tier
                for flag in _AUTH_CONTEXT_FLAGS:
                    if base_context.get(flag) or raw_action.get(flag):
                        act_ctx[flag] = True
            else:
                raise TypeError(
                    f"Unsupported desktop action entry type: {type(raw_action).__name__}"
                )

            act_name = act_spec["action"]
            step_modality = modality_selected
            act_ctx["modality"] = step_modality
            act_ctx["modality_selected"] = step_modality
            act_ctx["modality_cascade_attempted"] = list(modality_cascade_attempted)
            act_ctx["zero_axtree_fallback_used"] = zero_axtree_fallback_used

            has_action_overrides = isinstance(raw_action, Mapping) and (
                any(k not in _ACTION_STRUCTURAL_KEYS for k in raw_action)
                or (
                    isinstance(raw_action.get("context"), Mapping)
                    and any(
                        base_context.get(k) != v
                        for k, v in raw_action["context"].items()
                        if k not in _PRIVILEGED_CONTEXT_KEYS
                    )
                )
            )
            if (
                _prechecked_decision is not None
                and idx == 0
                and _prechecked_decision.action == act_name
                and not has_action_overrides
            ):
                decision = _prechecked_decision
            else:
                decision = self.policy.evaluate(
                    act_name,
                    str(app_or_hwnd),
                    surface=_policy_surface,
                    context=act_ctx,
                )
            if decision.kill_switch_engaged:
                abstained = True
                reason = "KILL_SWITCH_ENGAGED"
                handoffs.append(
                    _kill_switch_handoff(
                        decision, action=act_name, target=str(app_or_hwnd)
                    )
                )
                results.append(
                    {
                        "index": idx,
                        "action": act_name,
                        "status": "blocked_kill_switch",
                        "allowed": False,
                        "requires_human_handoff": True,
                        "scope_isolated": True,
                        "tier": decision.tier,
                        "rule_id": decision.rule_id,
                        "reason": decision.reason,
                        "handoff_hint": decision.handoff_hint,
                        "policy": decision.to_dict(),
                    }
                )
                break

            if (
                decision.tier == ActionTier.TIER_B_HUMAN_CONFIRM.value
                or not decision.allowed
            ):
                paused_tier_b_count += 1
                handoffs.append(_tier_b_handoff(decision))
                results.append(
                    {
                        "index": idx,
                        "action": act_name,
                        "status": "paused_tier_b",
                        "allowed": False,
                        "requires_human_handoff": True,
                        "scope_isolated": True,
                        "tier": decision.tier,
                        "rule_id": decision.rule_id,
                        "reason": decision.reason,
                        "handoff_hint": decision.handoff_hint,
                        "policy": decision.to_dict(),
                    }
                )
                break

            if (
                zero_axtree_fallback_used
                and backend is None
                and self.vision_pyramid is not None
                and image is None
            ):
                abstained = True
                reason = "VISION_IMAGE_REQUIRED"
                backend_name = "jev_vision_pyramid"
                if backend_name not in backends_seen:
                    backends_seen.append(backend_name)
                results.append(
                    {
                        "index": idx,
                        "action": act_name,
                        "status": "abstained",
                        "allowed": True,
                        "requires_human_handoff": False,
                        "scope_isolated": True,
                        "tier": decision.tier,
                        "rule_id": decision.rule_id,
                        "backend_used": backend_name,
                        "modality_selected": "jev_vision_pyramid",
                        "vision_calls": 0,
                        "reason": reason,
                        "output": {
                            "ok": False,
                            "abstained": True,
                            "reason": reason,
                            "vision_calls": 0,
                        },
                        "policy": decision.to_dict(),
                    }
                )
                break

            try:
                if zero_axtree_fallback_used and not vision_attempted:
                    vision_attempted = True
                    vis_query = str(
                        act_ctx.get("query") or base_context.get("query") or act_name or app_or_hwnd
                    )
                    vision_grounding = self._invoke_vision_pyramid(
                        app_or_hwnd, image, vis_query
                    )
                if vision_grounding is not None:
                    act_ctx["vision_grounding"] = vision_grounding

                if backend is None and vision_grounding is not None:
                    backend_name = "jev_vision_pyramid"
                    output: Any = {
                        "ok": False,
                        "dispatched": False,
                        "grounding_only": True,
                        "vision_only": True,
                        "app_or_hwnd": app_or_hwnd,
                        "action": act_name,
                        "desktop_tier": effective_tier,
                        "modality": step_modality,
                        "zero_axtree_fallback_used": zero_axtree_fallback_used,
                        "vision_grounding": vision_grounding,
                    }
                elif vision_grounding is not None and vision_grounding.get("abstained"):
                    backend_name = "jev_vision_pyramid"
                    output = {
                        "ok": False,
                        "abstained": True,
                        "reason": str(
                            vision_grounding.get("abstain_reason") or "VISION_ABSTAINED"
                        ),
                        "app_or_hwnd": app_or_hwnd,
                        "action": act_name,
                        "desktop_tier": effective_tier,
                        "modality": step_modality,
                        "zero_axtree_fallback_used": zero_axtree_fallback_used,
                        "vision_grounding": vision_grounding,
                    }
                else:
                    backend_name, output = self._run_desktop_action(
                        app_or_hwnd,
                        act_spec,
                        desktop_tier=effective_tier,
                        context=act_ctx,
                        backend=backend,
                    )
            except KillSwitchError as exc:
                abstained = True
                reason = "KILL_SWITCH_ENGAGED"
                handoffs.append(
                    {
                        "rule_id": "KILL_SWITCH_ENGAGED",
                        "reason": str(exc) or "Kill switch engaged",
                        "requires_human_handoff": True,
                        "scope_isolated": True,
                        "action": act_name,
                        "target": str(app_or_hwnd),
                    }
                )
                results.append(
                    {
                        "index": idx,
                        "action": act_name,
                        "status": "blocked_kill_switch",
                        "allowed": False,
                        "requires_human_handoff": True,
                        "scope_isolated": True,
                        "tier": ActionTier.BLOCKED.value,
                        "rule_id": "KILL_SWITCH_ENGAGED",
                        "reason": str(exc) or "Kill switch engaged",
                    }
                )
                break
            except (AuthGateError, PermissionDeniedError) as exc:
                paused_tier_b_count += 1
                handoffs.append(
                    {
                        "rule_id": exc.code,
                        "reason": str(exc),
                        "requires_human_handoff": True,
                        "scope_isolated": True,
                        "action": act_name,
                        "target": str(app_or_hwnd),
                    }
                )
                results.append(
                    {
                        "index": idx,
                        "action": act_name,
                        "status": "paused_tier_b",
                        "allowed": False,
                        "requires_human_handoff": True,
                        "scope_isolated": True,
                        "tier": ActionTier.TIER_B_HUMAN_CONFIRM.value,
                        "rule_id": exc.code,
                        "reason": str(exc),
                    }
                )
                break
            except Exception as exc:
                error_count += 1
                results.append(
                    {
                        "index": idx,
                        "action": act_name,
                        "status": "error",
                        "allowed": True,
                        "requires_human_handoff": False,
                        "scope_isolated": True,
                        "tier": decision.tier,
                        "rule_id": decision.rule_id,
                        "error": f"{type(exc).__name__}: {exc}",
                        "policy": decision.to_dict(),
                    }
                )
                break

            if not zero_axtree_fallback_used and _backend_reports_empty_axtree(output):
                zero_axtree_fallback_used = True
                step_modality = "jev_vision_pyramid"
                modality_selected = "jev_vision_pyramid"
                modality_cascade_attempted = list(_DESKTOP_PIXEL_ONLY_CASCADE)
                if (
                    not vision_attempted
                    and self.vision_pyramid is not None
                    and image is not None
                ):
                    vision_attempted = True
                    vis_query = str(
                        act_ctx.get("query") or base_context.get("query") or act_name or app_or_hwnd
                    )
                    try:
                        vision_grounding = self._invoke_vision_pyramid(
                            app_or_hwnd, image, vis_query
                        )
                    except KillSwitchError as exc:
                        abstained = True
                        reason = "KILL_SWITCH_ENGAGED"
                        handoffs.append(
                            {
                                "rule_id": "KILL_SWITCH_ENGAGED",
                                "reason": str(exc) or "Kill switch engaged",
                                "requires_human_handoff": True,
                                "scope_isolated": True,
                                "action": act_name,
                                "target": str(app_or_hwnd),
                            }
                        )
                        results.append(
                            {
                                "index": idx,
                                "action": act_name,
                                "status": "blocked_kill_switch",
                                "allowed": False,
                                "requires_human_handoff": True,
                                "scope_isolated": True,
                                "tier": ActionTier.BLOCKED.value,
                                "rule_id": "KILL_SWITCH_ENGAGED",
                                "reason": str(exc) or "Kill switch engaged",
                            }
                        )
                        break
                elif (
                    not vision_attempted
                    and self.vision_pyramid is not None
                    and image is None
                ):
                    abstained = True
                    reason = "VISION_IMAGE_REQUIRED"
                    if "jev_vision_pyramid" not in backends_seen:
                        backends_seen.append("jev_vision_pyramid")
                    results.append(
                        {
                            "index": idx,
                            "action": act_name,
                            "status": "abstained",
                            "allowed": True,
                            "requires_human_handoff": False,
                            "scope_isolated": True,
                            "tier": decision.tier,
                            "rule_id": decision.rule_id,
                            "backend_used": "jev_vision_pyramid",
                            "modality_selected": "jev_vision_pyramid",
                            "vision_calls": 0,
                            "reason": reason,
                            "output": {
                                "ok": False,
                                "abstained": True,
                                "reason": reason,
                                "vision_calls": 0,
                            },
                            "policy": decision.to_dict(),
                        }
                    )
                    break

            if vision_grounding is not None and isinstance(output, Mapping):
                output = dict(output)
                output["vision_grounding"] = vision_grounding

            if backend_name not in backends_seen:
                backends_seen.append(backend_name)
            vision_abstained = bool(
                vision_grounding is not None and vision_grounding.get("abstained")
            )
            if vision_abstained:
                abstained = True
                reason = str(
                    vision_grounding.get("abstain_reason") or "VISION_ABSTAINED"
                )
                step_ok = False
                step_status = "abstained"
            else:
                output_handoff, output_handoff_reason = _payload_indicates_handoff(output)
                if output_handoff:
                    handoff_msg = output_handoff_reason or "Human handoff required"
                    paused_tier_b_count += 1
                    handoffs.append(
                        {
                            "rule_id": "HUMAN_HANDOFF_REQUIRED",
                            "reason": handoff_msg,
                            "requires_human_handoff": True,
                            "scope_isolated": True,
                            "action": act_name,
                            "target": str(app_or_hwnd),
                        }
                    )
                    handoff_step_entry: dict[str, Any] = {
                        "index": idx,
                        "action": act_name,
                        "status": "paused_tier_b",
                        "allowed": False,
                        "requires_human_handoff": True,
                        "scope_isolated": True,
                        "tier": ActionTier.TIER_B_HUMAN_CONFIRM.value,
                        "rule_id": "HUMAN_HANDOFF_REQUIRED",
                        "reason": handoff_msg,
                        "backend_used": backend_name,
                        "modality_selected": step_modality,
                        "output": output,
                        "policy": decision.to_dict(),
                    }
                    if vision_grounding is not None:
                        handoff_step_entry["vision_grounding"] = vision_grounding
                    results.append(handoff_step_entry)
                    break
                step_ok, dispatch_err = _desktop_output_verifies_dispatch(output)
                if isinstance(output, Mapping) and (
                    output.get("ok") is False
                    or output.get("executed") is False
                    or output.get("dispatched") is False
                ):
                    step_ok = False
                    if dispatch_err is None:
                        raw_err = output.get("error") or output.get("reason")
                        dispatch_err = (
                            str(raw_err)
                            if raw_err is not None
                            else "DESKTOP_ACTION_UNEXECUTED"
                        )
                output_abstained = (
                    output.get("abstained") is True
                    if isinstance(output, Mapping)
                    else getattr(output, "abstained", None) is True
                )
                if output_abstained:
                    abstained = True
                    reason = str(dispatch_err or "DESKTOP_ABSTAINED")
                    step_ok = False
                    step_status = "abstained"
                elif step_ok:
                    executed_count += 1
                    step_status = "ok"
                else:
                    error_count += 1
                    step_status = "error"
                    if dispatch_err is not None and reason is None:
                        reason = dispatch_err
            step_entry: dict[str, Any] = {
                "index": idx,
                "action": act_name,
                "status": step_status,
                "allowed": True,
                "requires_human_handoff": False,
                "scope_isolated": True,
                "tier": decision.tier,
                "rule_id": decision.rule_id,
                "backend_used": backend_name,
                "modality_selected": step_modality,
                "output": output,
                "policy": decision.to_dict(),
            }
            _propagate_restrictive_quarantine_markers(step_entry, output)
            if vision_grounding is not None:
                step_entry["vision_grounding"] = vision_grounding
            if vision_abstained and reason is not None:
                step_entry["reason"] = reason
            results.append(step_entry)
            if not step_ok:
                break

        if (
            not abstained
            and paused_tier_b_count == 0
            and error_count == 0
            and isinstance(post_visual_spec, VisualAssertionSpec)
        ):
            try:
                post_rec = evaluate_visual_assertion_spec(
                    post_visual_spec,
                    node_id=lane_id,
                    lane_id=lane_id,
                    phase="post",
                    frame_bytes=image if isinstance(image, bytes) else None,
                    capture_arg=base_context,
                )
                visual_assertion_receipts.append(vars(post_rec))
            except VisualAssertionError as exc:
                failed_rec = (exc.details or {}).get("receipt")
                if isinstance(failed_rec, VisualAssertionReceipt):
                    visual_assertion_receipts.append(vars(failed_rec))
                _invoke_rollback(exc, f"VisualAssertionError: {exc}")
                call_barrier.poison(str(exc), source_lane=lane_id)
                error_count += 1
                reason = "VISUAL_ASSERTION_FAILED"

        if not abstained and paused_tier_b_count == 0 and error_count == 0:
            try:
                b_rec = call_barrier.arrive(lane_id, surface_kind=effective_tier)
                barrier_receipt = b_rec.to_dict()
            except Exception as exc:
                error_count += 1
                reason = reason or f"BARRIER_ERROR:{type(exc).__name__}"

        try:
            f_rec = self.focus_guard.verify(
                lane_id=lane_id,
                surface_kind=effective_tier,
            )
            focus_receipt = f_rec.to_dict()
        except FocusViolationError as exc:
            focus_receipt = exc.receipt.to_dict()
            _invoke_rollback(exc, f"FocusViolationError: {exc}")
            call_barrier.poison(str(exc), source_lane=lane_id)
            abstained = True
            error_count += 1
            reason = "FOCUS_VIOLATION"

        teardown_report = self.teardown_registry.teardown_all(
            reason=f"{_method_name}_complete"
        ).to_dict()

        if abstained and reason == "KILL_SWITCH_ENGAGED":
            backend_used = "kill_switch"
        elif backends_seen:
            backend_used = backends_seen[0] if len(backends_seen) == 1 else "mixed"
        elif paused_tier_b_count > 0:
            backend_used = "policy_paused"
        else:
            backend_used = "none"

        ok = (not abstained) and (paused_tier_b_count == 0) and (error_count == 0)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)

        traj_steps: list[dict[str, Any]] = []
        desktop_anchors: list[dict[str, Any]] = []
        trajectory_id: str | None = None
        if ok and executed_count > 0:
            for r in results:
                if r.get("status") != "ok":
                    continue
                step_params: dict[str, Any] = {
                    "app_or_hwnd": str(app_or_hwnd),
                    "desktop_tier": effective_tier,
                }
                step_anchor: dict[str, Any] = {
                    "window_title_pattern": str(app_or_hwnd),
                    "desktop_tier": effective_tier,
                }
                r_idx = r.get("index")
                is_sensitive_redacted = False
                if isinstance(r_idx, int) and 0 <= r_idx < len(actions):
                    orig_spec = actions[r_idx]
                    if isinstance(orig_spec, Mapping):
                        orig_meta = orig_spec.get("metadata")
                        is_sensitive_redacted = bool(
                            orig_spec.get("sensitive_redacted") is True
                            or (
                                isinstance(orig_meta, Mapping)
                                and orig_meta.get("sensitive_redacted") is True
                            )
                        )
                        for src_keys, dst_key in (
                            (("uia_name", "name"), "uia_name"),
                            (("uia_control_type", "control_type"), "uia_control_type"),
                            (("uia_automation_id", "automation_id"), "uia_automation_id"),
                            (("target",), "target"),
                        ):
                            for src_key in src_keys:
                                val = orig_spec.get(src_key)
                                if val is not None and str(val).strip():
                                    redacted_val = (
                                        "[REDACTED]"
                                        if is_sensitive_redacted
                                        and dst_key in _SENSITIVE_DESKTOP_FIELDS
                                        else str(val).strip()
                                    )
                                    step_params[dst_key] = redacted_val
                                    step_anchor[dst_key] = redacted_val
                                    break
                        if is_sensitive_redacted:
                            for s_key in ("text", "value"):
                                if s_key in orig_spec:
                                    step_params[s_key] = "[REDACTED]"
                                    step_anchor[s_key] = "[REDACTED]"
                            step_params["sensitive_redacted"] = True
                            step_anchor["sensitive_redacted"] = True
                step_entry: dict[str, Any] = {
                    "action": str(r.get("action") or "invoke"),
                    "params": step_params,
                    "anchor": step_anchor,
                    "outputs": {"status": r.get("status")},
                    "succeeded": True,
                }
                if is_sensitive_redacted:
                    step_entry["sensitive_redacted"] = True
                traj_steps.append(step_entry)
                desktop_anchors.append(step_anchor)
            _prep_only_desktop_backends = {
                "local_dispatch",
                "none",
                "policy_paused",
                "kill_switch",
                "jev_vision_pyramid",
            }
            desktop_extra_contexts: list[Mapping[str, Any]] = []
            for act_item in actions:
                if isinstance(act_item, Mapping):
                    desktop_extra_contexts.append(act_item)
                    act_ctx = act_item.get("context")
                    if isinstance(act_ctx, Mapping):
                        desktop_extra_contexts.append(act_ctx)
            for res_item in results:
                if isinstance(res_item, Mapping):
                    desktop_extra_contexts.append(res_item)
                    res_ctx = res_item.get("context")
                    if isinstance(res_ctx, Mapping):
                        desktop_extra_contexts.append(res_ctx)
                    res_out = res_item.get("output")
                    if isinstance(res_out, Mapping):
                        desktop_extra_contexts.append(res_out)
                        res_out_ctx = res_out.get("context")
                        if isinstance(res_out_ctx, Mapping):
                            desktop_extra_contexts.append(res_out_ctx)
            desktop_traj_tier, desktop_traj_meta = _resolve_quarantine_meta(
                base_context,
                paused_tier_b_count=paused_tier_b_count,
                extra_contexts=desktop_extra_contexts,
            )
            desktop_is_quarantined = bool(
                desktop_traj_meta.get("tier_b_quarantined")
                or desktop_traj_meta.get("requires_human_handoff")
                or str(desktop_traj_meta.get("bucket") or "").upper()
                in _RESTRICTIVE_BUCKET_VALUES
                or desktop_traj_tier.upper().startswith("TIER_B")
            )
            outcome_verified = bool(
                ok
                and executed_count > 0
                and paused_tier_b_count == 0
                and not desktop_is_quarantined
                and bool(backends_seen)
                and all(b not in _prep_only_desktop_backends for b in backends_seen)
            )
            trajectory_id = self._record_live_trajectory(
                workflow_name=f"ghost_hands.{_method_name}",
                modality="desktop",
                steps=traj_steps,
                inputs={"app_or_hwnd": str(app_or_hwnd), "desktop_tier": effective_tier},
                outputs={"executed_count": executed_count},
                verified=outcome_verified,
                desktop_anchor=(
                    desktop_anchors[0]
                    if desktop_anchors
                    else {"window_title_pattern": str(app_or_hwnd)}
                ),
                metadata=desktop_traj_meta,
            )

        if not _skip_outcome_log:
            outcome_payload: dict[str, Any] = {
                "timestamp_utc": _utc_now_iso(),
                "method": _method_name,
                "desktop_tier": effective_tier,
                "modality_selected": modality_selected,
                "modality_cascade_attempted": list(modality_cascade_attempted),
                "zero_axtree_fallback_used": zero_axtree_fallback_used,
                "executed_count": executed_count,
                "paused_tier_b_count": paused_tier_b_count,
                "abstained": abstained,
                "backend_used": backend_used,
                "latency_ms": latency_ms,
            }
            if traj_steps:
                _prep_only_desktop_backends = {
                    "local_dispatch",
                    "none",
                    "policy_paused",
                    "kill_switch",
                    "jev_vision_pyramid",
                }
                desktop_outcome_verified = bool(
                    ok
                    and executed_count > 0
                    and paused_tier_b_count == 0
                    and not desktop_is_quarantined
                    and bool(backends_seen)
                    and all(b not in _prep_only_desktop_backends for b in backends_seen)
                )
                desktop_traj_tier, desktop_traj_meta = _resolve_quarantine_meta(
                    base_context,
                    paused_tier_b_count=paused_tier_b_count,
                    extra_contexts=desktop_extra_contexts,
                )
                traj_record = build_ghost_hands_trajectory_record(
                    surface="desktop",
                    action_sequence=traj_steps,
                    dom_or_ax_anchors=desktop_anchors
                    or [
                        {
                            "window_title_pattern": str(app_or_hwnd),
                            "desktop_tier": effective_tier,
                        }
                    ],
                    outcome_verified=desktop_outcome_verified,
                    trajectory_id=trajectory_id,
                    workflow_name=f"ghost_hands.{_method_name}",
                    tier=desktop_traj_tier,
                    provenance="live_execution",
                    source_tier="ghost_hands_facade",
                    inputs={"app_or_hwnd": str(app_or_hwnd), "desktop_tier": effective_tier},
                    outputs={"executed_count": executed_count},
                    metadata=desktop_traj_meta,
                    latency_ms=latency_ms,
                )
                trajectory_id = str(traj_record["trajectory_id"])
                outcome_payload = {**traj_record, **outcome_payload}
            self._append_outcome(outcome_payload)
        out: dict[str, Any] = {
            "ok": ok,
            "executed": bool(ok and executed_count > 0),
            "app_or_hwnd": app_or_hwnd,
            "desktop_tier": effective_tier,
            "modality_selected": modality_selected,
            "modality_cascade_attempted": list(modality_cascade_attempted),
            "zero_axtree_fallback_used": zero_axtree_fallback_used,
            "results": results,
            "executed_count": executed_count,
            "paused_tier_b_count": paused_tier_b_count,
            "handoffs": handoffs,
            "backend_used": backend_used,
            "abstained": abstained,
            "latency_ms": latency_ms,
            "focus_receipt": focus_receipt,
            "barrier_receipt": barrier_receipt,
            "teardown_report": teardown_report,
            "visual_assertion_receipts": visual_assertion_receipts,
            "rollback_receipts": rollback_receipts,
            "trajectory_id": trajectory_id,
        }
        if reason is not None:
            out["reason"] = reason
        _emit_ghost_hands_decision_effect(
            action=_method_name,
            consumer_id="ghost_hands.outcomes_log.computer_consumer",
            activation_mechanism=f"fractalpus/ghost_hands/ghost_hands.py:{_method_name}",
            before=f"pending:{len(actions)}:{effective_tier}",
            after=f"executed:{executed_count}:modality:{modality_selected}:backend:{backend_used}",
            receipt_id=f"{_method_name}:{trajectory_id or backend_used}:{executed_count}:{time.time_ns()}",
            effective=bool(ok and executed_count > 0),
            crashed=False,
            ops_dir=self._outcomes_log_path.parent,
        )
        return out

    def computer_do(
        self,
        app_or_hwnd: str | int,
        actions: Sequence[str | Mapping[str, Any]],
        desktop_tier: str | None = None,
        *,
        zero_axtree: bool = False,
        pixel_only: bool = False,
        image: Any = None,
        context: Mapping[str, Any] | None = None,
        backend: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        """Operate any arbitrary desktop program via full keyboard/mouse and vision cascade."""
        return self._execute_computer_actions(
            app_or_hwnd,
            actions,
            desktop_tier=desktop_tier,
            zero_axtree=zero_axtree,
            pixel_only=pixel_only,
            image=image,
            context=context,
            backend=backend,
            _method_name="computer_do",
            _policy_surface="computer",
        )

    def desktop_do(
        self,
        app_or_hwnd: str | int,
        actions: Sequence[str | Mapping[str, Any]],
        desktop_tier: str | None = None,
        *,
        context: Mapping[str, Any] | None = None,
        backend: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        """Execute sequential desktop actions by delegating to the full-computer engine."""
        return self._execute_computer_actions(
            app_or_hwnd,
            actions,
            desktop_tier=desktop_tier,
            context=context,
            backend=backend,
            _method_name="desktop_do",
            _policy_surface="desktop",
        )

    def _select_modality(
        self,
        goal_spec: Mapping[str, Any],
        *,
        surface: str,
        action: str,
        context: Mapping[str, Any] | None = None,
    ) -> str:
        hint = str(goal_spec.get("modality_hint") or "").strip().lower()
        if hint in MODALITY_CASCADE:
            return hint
        if surface in _COMPUTER_SURFACES and (
            _has_zero_axtree_flag(goal_spec) or _has_zero_axtree_flag(context)
        ):
            return "jev_vision_pyramid"
        if any(bool(goal_spec.get(flag)) for flag in ("force_vision", "canvas", "occluded")):
            return "jev_vision_pyramid"
        if surface in _COMPUTER_SURFACES:
            if _is_visual_desktop_action(action) or _is_visual_desktop_action(hint):
                return "dxgi_printwindow"
            return "uia"
        return "dom_axtree"

    def act_universal(
        self,
        goal_spec: Mapping[str, Any],
        *,
        transport: Callable[..., Any] | None = None,
        backend: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        """Route a universal goal across TierPolicy and the 4-step modality cascade."""
        t0 = time.perf_counter()
        raw_app = goal_spec.get("app_or_hwnd")
        raw_url = goal_spec.get("url")
        raw_target = goal_spec.get("target")
        raw_surface = goal_spec.get("surface")

        if raw_surface is not None and str(raw_surface).strip():
            surface = str(raw_surface).strip().lower()
        elif raw_app is not None:
            surface = "desktop"
        elif raw_url is not None:
            surface = "browser"
        else:
            surface = "universal"

        is_computer_surface = surface in _COMPUTER_SURFACES
        action = str(
            goal_spec.get("action")
            or ("inspect" if is_computer_surface else "browse")
        ).strip()
        if raw_app is not None:
            target = str(raw_app)
        elif raw_url is not None:
            target = str(raw_url)
        elif raw_target is not None:
            target = str(raw_target)
        else:
            target = str(goal_spec.get("query") or "")

        ctx: dict[str, Any] = {}
        raw_ctx = goal_spec.get("context")
        if isinstance(raw_ctx, Mapping):
            ctx.update(raw_ctx)
        if is_computer_surface:
            if "desktop_tier" not in ctx:
                ctx["desktop_tier"] = str(
                    goal_spec.get("desktop_tier") or self.config.default_desktop_tier
                )
            policy_surface = surface
        else:
            ctx.pop("desktop_tier", None)
            policy_surface = (
                "browser" if surface == "universal" and raw_app is None else surface
            )

        zero_axtree_requested = is_computer_surface and (
            _has_zero_axtree_flag(goal_spec) or _has_zero_axtree_flag(ctx)
        )
        modality_cascade = list(MODALITY_CASCADE)
        modality_selected = self._select_modality(
            goal_spec, surface=surface, action=action, context=ctx
        )
        if zero_axtree_requested:
            modality_cascade_attempted = list(_DESKTOP_PIXEL_ONLY_CASCADE)
            zero_axtree_fallback_used = True
        elif is_computer_surface:
            modality_cascade_attempted = [modality_selected]
            zero_axtree_fallback_used = False
        elif modality_selected == "jev_vision_pyramid":
            modality_cascade_attempted = ["dom_axtree", "jev_vision_pyramid"]
            zero_axtree_fallback_used = False
        else:
            modality_cascade_attempted = [modality_selected]
            zero_axtree_fallback_used = False

        decision = self.policy.evaluate(
            action, target, surface=policy_surface, context=ctx
        )
        if decision.kill_switch_engaged:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            handoffs = [
                _kill_switch_handoff(decision, action=action, target=target)
            ]
            self._append_outcome(
                {
                    "timestamp_utc": _utc_now_iso(),
                    "method": "act_universal",
                    "surface": surface,
                    "modality_selected": modality_selected,
                    "modality_cascade_attempted": list(modality_cascade_attempted),
                    "zero_axtree_fallback_used": zero_axtree_fallback_used,
                    "tier": decision.tier,
                    "abstained": True,
                    "latency_ms": latency_ms,
                }
            )
            return {
                "ok": False,
                "status": "blocked_kill_switch",
                "modality_selected": modality_selected,
                "modality_cascade": modality_cascade,
                "modality_cascade_attempted": list(modality_cascade_attempted),
                "zero_axtree_fallback_used": zero_axtree_fallback_used,
                "surface": surface,
                "tier": decision.tier,
                "result": None,
                "abstained": True,
                "reason": "KILL_SWITCH_ENGAGED",
                "requires_human_handoff": True,
                "scope_isolated": True,
                "handoffs": handoffs,
                "latency_ms": latency_ms,
            }

        if (
            decision.tier == ActionTier.TIER_B_HUMAN_CONFIRM.value
            or not decision.allowed
        ):
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            handoffs = [_tier_b_handoff(decision)]
            self._append_outcome(
                {
                    "timestamp_utc": _utc_now_iso(),
                    "method": "act_universal",
                    "surface": surface,
                    "modality_selected": modality_selected,
                    "modality_cascade_attempted": list(modality_cascade_attempted),
                    "zero_axtree_fallback_used": zero_axtree_fallback_used,
                    "tier": decision.tier,
                    "abstained": False,
                    "latency_ms": latency_ms,
                }
            )
            return {
                "ok": False,
                "status": "paused_tier_b",
                "modality_selected": modality_selected,
                "modality_cascade": modality_cascade,
                "modality_cascade_attempted": list(modality_cascade_attempted),
                "zero_axtree_fallback_used": zero_axtree_fallback_used,
                "surface": surface,
                "tier": decision.tier,
                "result": None,
                "abstained": False,
                "requires_human_handoff": True,
                "scope_isolated": True,
                "handoffs": handoffs,
                "latency_ms": latency_ms,
            }

        dispatched_result: Any
        handoffs: list[dict[str, Any]] = []
        abstained = False
        ok = True
        reason: str | None = None
        backend_used: str | None = None

        if (
            modality_selected == "jev_vision_pyramid"
            and not is_computer_surface
            and self.vision_pyramid is not None
            and goal_spec.get("image") is None
        ):
            abstained = True
            ok = False
            reason = "VISION_IMAGE_REQUIRED"
            dispatched_result = {
                "ok": False,
                "abstained": True,
                "reason": reason,
                "vision_calls": 0,
            }
        elif (
            modality_selected == "jev_vision_pyramid"
            and not is_computer_surface
            and self.vision_pyramid is not None
            and goal_spec.get("image") is not None
            and hasattr(self.vision_pyramid, "find_target")
        ):
            query = str(goal_spec.get("query") or target or action)
            vis_res = self.vision_pyramid.find_target(
                goal_spec["image"],
                query,
                app_origin=_origin_from_target(target),
            )
            dispatched_result = {
                "abstained": bool(getattr(vis_res, "abstained", False)),
                "abstain_reason": getattr(vis_res, "abstain_reason", None),
                "match_count": len(getattr(vis_res, "matches", None) or ()),
                "requests_made": int(getattr(vis_res, "requests_made", 0) or 0),
                "answered_model": getattr(vis_res, "answered_model", None),
            }
            abstained = bool(dispatched_result["abstained"])
            ok = not abstained
            if abstained:
                reason = str(
                    dispatched_result.get("abstain_reason") or "VISION_ABSTAINED"
                )
        elif is_computer_surface:
            raw_actions = goal_spec.get("actions")
            if isinstance(raw_actions, Sequence) and not isinstance(raw_actions, (str, bytes)):
                act_list: list[str | Mapping[str, Any]] = list(raw_actions)
            else:
                act_list = [{"action": action, "context": ctx}]
            dt_res = self._execute_computer_actions(
                raw_app if raw_app is not None else target,
                act_list,
                desktop_tier=str(ctx.get("desktop_tier") or self.config.default_desktop_tier),
                zero_axtree=zero_axtree_requested,
                pixel_only=bool(goal_spec.get("pixel_only") or ctx.get("pixel_only")),
                image=goal_spec.get("image"),
                context=ctx,
                backend=backend,
                _method_name="computer_do",
                _policy_surface=policy_surface,
                _prechecked_decision=decision,
                _skip_outcome_log=True,
            )
            dispatched_result = dt_res
            ok = bool(dt_res.get("ok"))
            abstained = bool(dt_res.get("abstained"))
            handoffs = list(dt_res.get("handoffs") or [])
            modality_selected = str(dt_res.get("modality_selected") or modality_selected)
            modality_cascade_attempted = list(
                dt_res.get("modality_cascade_attempted") or modality_cascade_attempted
            )
            zero_axtree_fallback_used = bool(
                dt_res.get("zero_axtree_fallback_used", zero_axtree_fallback_used)
            )
            if dt_res.get("reason") is not None:
                reason = str(dt_res["reason"])
        else:
            routed_via_modality_router = False
            if (
                self.modality_router is not None
                and (
                    isinstance(self.modality_router, GhostHandsModalityRouter)
                    or hasattr(self.modality_router, "route")
                )
                and surface in {"browser", "universal"}
            ):
                query = str(goal_spec.get("query") or target or action)
                raw_route_pattern = goal_spec.get("route_pattern")
                if raw_route_pattern is not None and str(raw_route_pattern).strip():
                    route_pattern = str(raw_route_pattern).strip()
                elif _looks_like_url(target):
                    split_target = urlsplit(target.strip())
                    route_pattern = split_target.path or "/"
                    if split_target.query:
                        route_pattern = f"{route_pattern}?{split_target.query}"
                    if split_target.fragment:
                        route_pattern = f"{route_pattern}#{split_target.fragment}"
                else:
                    route_pattern = "/"
                route_kwargs: dict[str, Any] = {
                    "app_origin": _origin_from_target(target),
                    "action": action,
                    "surface": policy_surface,
                    "params": ctx,
                }
                if route_pattern and route_pattern != "/":
                    route_kwargs["route_pattern"] = route_pattern
                if getattr(self.modality_router, "tier_policy", None) is self.policy:
                    route_kwargs["_prechecked_policy"] = True
                try:
                    route_res = self.modality_router.route(query, **route_kwargs)
                except KillSwitchError as exc:
                    latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                    handoffs = [
                        {
                            "rule_id": "KILL_SWITCH_ENGAGED",
                            "reason": str(exc) or "Kill switch engaged",
                            "requires_human_handoff": True,
                            "scope_isolated": True,
                            "action": action,
                            "target": target,
                        }
                    ]
                    self._append_outcome(
                        {
                            "timestamp_utc": _utc_now_iso(),
                            "method": "act_universal",
                            "surface": surface,
                            "modality_selected": modality_selected,
                            "modality_cascade_attempted": list(modality_cascade_attempted),
                            "zero_axtree_fallback_used": zero_axtree_fallback_used,
                            "tier": ActionTier.BLOCKED.value,
                            "abstained": True,
                            "latency_ms": latency_ms,
                        }
                    )
                    return {
                        "ok": False,
                        "status": "blocked_kill_switch",
                        "modality_selected": modality_selected,
                        "modality_cascade": modality_cascade,
                        "modality_cascade_attempted": list(modality_cascade_attempted),
                        "zero_axtree_fallback_used": zero_axtree_fallback_used,
                        "surface": surface,
                        "tier": ActionTier.BLOCKED.value,
                        "result": None,
                        "abstained": True,
                        "reason": "KILL_SWITCH_ENGAGED",
                        "requires_human_handoff": True,
                        "scope_isolated": True,
                        "handoffs": handoffs,
                        "latency_ms": latency_ms,
                    }
                except (AuthGateError, PermissionDeniedError) as exc:
                    latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                    handoffs = [
                        {
                            "rule_id": exc.code,
                            "reason": str(exc),
                            "requires_human_handoff": True,
                            "scope_isolated": True,
                            "action": action,
                            "target": target,
                        }
                    ]
                    self._append_outcome(
                        {
                            "timestamp_utc": _utc_now_iso(),
                            "method": "act_universal",
                            "surface": surface,
                            "modality_selected": modality_selected,
                            "modality_cascade_attempted": list(modality_cascade_attempted),
                            "zero_axtree_fallback_used": zero_axtree_fallback_used,
                            "tier": ActionTier.TIER_B_HUMAN_CONFIRM.value,
                            "abstained": False,
                            "latency_ms": latency_ms,
                        }
                    )
                    return {
                        "ok": False,
                        "status": "paused_tier_b",
                        "modality_selected": modality_selected,
                        "modality_cascade": modality_cascade,
                        "modality_cascade_attempted": list(modality_cascade_attempted),
                        "zero_axtree_fallback_used": zero_axtree_fallback_used,
                        "surface": surface,
                        "tier": ActionTier.TIER_B_HUMAN_CONFIRM.value,
                        "result": None,
                        "abstained": False,
                        "requires_human_handoff": True,
                        "scope_isolated": True,
                        "handoffs": handoffs,
                        "latency_ms": latency_ms,
                    }

                if route_res.success and route_res.selected_tier is not None:
                    routed_via_modality_router = True
                    backend_used = "modality_router"
                    if int(route_res.selected_tier) == int(GhostHandsTier.VISION_FALLBACK):
                        modality_selected = "jev_vision_pyramid"
                        modality_cascade_attempted = ["dom_axtree", "jev_vision_pyramid"]
                    else:
                        modality_selected = "dom_axtree"
                        modality_cascade_attempted = ["dom_axtree"]
                    routed_value = route_res.value
                    if isinstance(routed_value, str):
                        routed_value = _ensure_fenced_content(
                            routed_value, source_url=target
                        )
                    elif isinstance(routed_value, Mapping):
                        fenced_map = dict(routed_value)
                        for ck in _CONTENT_KEYS:
                            if ck in fenced_map and isinstance(fenced_map[ck], str):
                                fenced_map[ck] = _ensure_fenced_content(
                                    fenced_map[ck], source_url=target
                                )
                        routed_value = fenced_map
                    dispatched_result = {
                        "ok": True,
                        "backend_used": "modality_router",
                        "selected_tier": route_res.selected_tier.name,
                        "value": routed_value,
                        "stats": route_res.stats.to_dict(),
                    }

            if not routed_via_modality_router:
                tab_spec: dict[str, Any] = {
                    "target": target,
                    "action": action,
                    "context": ctx,
                }
                if raw_url is not None:
                    tab_spec["url"] = str(raw_url)
                if goal_spec.get("query") is not None:
                    tab_spec["query"] = str(goal_spec["query"])
                bs_res = self.browse_swarm(
                    [tab_spec],
                    max_tabs=goal_spec.get("max_tabs"),
                    mode=str(goal_spec.get("mode") or self.config.default_browser_mode),
                    action=action,
                    context=ctx,
                    transport=transport,
                    _prechecked_decision=decision,
                    _skip_outcome_log=True,
                )
                dispatched_result = bs_res
                ok = bool(bs_res.get("ok"))
                abstained = bool(bs_res.get("abstained"))
                handoffs = list(bs_res.get("handoffs") or [])
                if bs_res.get("reason") is not None:
                    reason = str(bs_res["reason"])

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        self._append_outcome(
            {
                "timestamp_utc": _utc_now_iso(),
                "method": "act_universal",
                "surface": surface,
                "modality_selected": modality_selected,
                "modality_cascade_attempted": list(modality_cascade_attempted),
                "zero_axtree_fallback_used": zero_axtree_fallback_used,
                "tier": decision.tier,
                "abstained": abstained,
                "latency_ms": latency_ms,
            }
        )
        out: dict[str, Any] = {
            "ok": ok,
            "modality_selected": modality_selected,
            "modality_cascade": modality_cascade,
            "modality_cascade_attempted": list(modality_cascade_attempted),
            "zero_axtree_fallback_used": zero_axtree_fallback_used,
            "surface": surface,
            "tier": decision.tier,
            "result": dispatched_result,
            "abstained": abstained,
            "handoffs": handoffs,
            "latency_ms": latency_ms,
        }
        if reason is not None:
            out["reason"] = reason
        if backend_used is not None:
            out["backend_used"] = backend_used
        if not is_computer_surface:
            out["tiered_browser_backend"] = self._tiered_backend_readiness()
        _emit_ghost_hands_decision_effect(
            action="act_universal",
            consumer_id="ghost_hands.outcomes_log.universal_consumer",
            activation_mechanism="fractalpus/ghost_hands/ghost_hands.py:act_universal",
            before=f"goal:{surface}:{action}",
            after=f"ok:{ok}:modality:{modality_selected}:tier:{decision.tier}",
            receipt_id=f"act_universal:{surface}:{modality_selected}:{time.time_ns()}",
            effective=bool(ok and not abstained),
            crashed=False,
            ops_dir=self._outcomes_log_path.parent,
        )
        return out

    def status(self, *, probe_cdp: bool = True) -> dict[str, Any]:
        """Return runtime status without modifying external processes or state."""
        chrome_cdp_available = (
            _probe_loopback_cdp(
                self.config.cdp_host,
                self.config.cdp_port,
                timeout=_CDP_PROBE_TIMEOUT_SEC,
            )
            if probe_cdp
            else False
        )
        ghost_hands_cli_path = resolve_ghost_hands_cli_binary(repo_root=self.repo_root)
        daemon_available = False
        daemon_path: str | None = None
        try:
            from fractalpus.ghost_hands.daemon_supervisor import (
                GhostHandsDaemonError,
                discover_ghost_hands_daemon_binary,
            )

            try:
                resolved_daemon = discover_ghost_hands_daemon_binary(
                    repo_root=self.repo_root
                )
                if resolved_daemon is not None:
                    daemon_available = True
                    daemon_path = str(resolved_daemon)
            except GhostHandsDaemonError:
                daemon_available = False
                daemon_path = None
        except (ImportError, OSError):
            daemon_available = False
            daemon_path = None
        kill_switch_engaged = self.policy.is_kill_switch_engaged()
        ghost_hands_cli_available = ghost_hands_cli_path is not None
        ready = (not kill_switch_engaged) and (
            chrome_cdp_available or daemon_available or ghost_hands_cli_available
        )
        sibling_bridges = {
            name: _load_sibling_module(f"fractalpus.ghost_hands.{name}") is not None
            for name in _SIBLING_BRIDGES
        }
        return {
            "schema_version": "4.0.0",
            "autonomic_default": bool(self.config.autonomic_default),
            "kill_switch_engaged": kill_switch_engaged,
            "kill_switch_path": str(self._kill_switch_path),
            "chrome_cdp_available": chrome_cdp_available,
            "chrome_cdp_endpoint": f"http://{self.config.cdp_host}:{self.config.cdp_port}",
            "daemon_available": daemon_available,
            "daemon_path": daemon_path,
            "ghost_hands_cli_available": ghost_hands_cli_available,
            "ghost_hands_cli_path": str(ghost_hands_cli_path) if ghost_hands_cli_path is not None else None,
            "ready": ready,
            "sibling_bridges": sibling_bridges,
            "tier_policy_counts": self.policy.get_counts(),
            "outcomes_log_path": str(self._outcomes_log_path),
            "platform": sys.platform,
        }

    @property
    def primitives(self) -> Any:
        """Return a session-bound :class:`SemanticPrimitiveLibrary` wired to this instance."""
        cached = getattr(self, "_primitives_library", None)
        if cached is None:
            from fractalpus.ghost_hands.primitives import SemanticPrimitiveLibrary

            cached = SemanticPrimitiveLibrary(ghost_hands=self, policy=self.policy)
            self._primitives_library = cached
        return cached

    def ground_target_hybrid(self, target_query: str, **kwargs: Any) -> dict[str, Any]:
        """Ground a target via deterministic-first A11y + hosted Jev Vision fusion."""
        from fractalpus.ghost_hands.grounding_fusion import GroundingFusionEngine

        engine = GroundingFusionEngine(pyramid=getattr(self, "vision_pyramid", None))
        receipt = engine.ground(target_query, **kwargs)
        result = receipt.to_dict()
        self._last_grounding_receipt = result
        return result
