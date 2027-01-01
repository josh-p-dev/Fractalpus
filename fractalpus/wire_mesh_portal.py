"""Native Blood ``wire-mesh`` routing portal with Python parity fallback and ``#1396`` market router.

Pure stdlib + repo helpers:
- Native binary resolution & SHA-256 verification via ``fractalpus.cli_native_portal.resolve_native_binary``.
- Silent Windows subprocess invocation via ``fractalpus.subprocess_utils.windows_silent_subprocess_kwargs``.
- Fail-open ``DecisionContractV1`` / ``DecisionEffectV1`` telemetry via
  ``fractalpus.octopus_ledger.emitter.record_organ_activation``.

Matches ``fractalpus-native/wire_mesh/topology_modality_router.blood`` and ``main.blood``
with fail-closed enforcement on banned and out-of-tier-range models across both engines.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from fractalpus.cli_native_portal import resolve_native_binary
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

ORGAN_ID = "fractalpus.wire_mesh_portal"
SCHEMA_VERSION = "WireMeshRouteV1"
MARKET_SCHEMA_VERSION = "WireMeshMarketRouteV1"
U64_MAX = (1 << 64) - 1
DEFAULT_NATIVE_TIMEOUT_SECONDS = 15.0

VALID_TIERS: tuple[str, ...] = ("L0", "L1", "L2", "L3", "L4")
VALID_GEARS: tuple[str, ...] = ("eco", "cruise", "high", "overdrive")
VALID_TOPOLOGIES: tuple[str, ...] = (
    "SingleAgent",
    "FlatPeerGuild",
    "TwoTierLean",
    "Heterogeneous4Tier",
)
VALID_MODALITIES: tuple[str, ...] = (
    "CliApi",
    "BrowserDomUia",
    "GhostHandsDirtyTileVision",
    "System2Llm",
)
MARKET_MODALITY_LADDER: tuple[str, ...] = (
    "CliApi",
    "BrowserDomUia",
    "DesktopA11y",
    "VisualVla",
)

UNIVERSAL_BANNED_SUBSTRINGS: tuple[str, ...] = (
    "flash_lite",
    "flash-lite",
    "claude",
    "anthropic",
    "opus",
    "sonnet",
    "haiku",
    "hydrogen",
)
CHILD_ONLY_BANNED_SUBSTRINGS: tuple[str, ...] = ("carbon", "neon-xhigh")

TIER_ALLOWED_MODELS: dict[str, tuple[str, ...]] = {
    "L0": ("gemini-4-neon-xhigh",),
    "L1": (
        "gemini-helium-medium",
        "gemini-helium-high",
        "gemini-4-neon-low",
        "gemini-4-neon-medium",
        "gemini-4-neon-high",
    ),
    "L2": (
        "gemini-helium-low",
        "gemini-helium-medium",
        "gemini-helium-high",
        "gemini-4-neon-low",
        "gemini-4-neon-medium",
    ),
    "L3": (
        "gemini-helium-low",
        "gemini-helium-medium",
        "gemini-helium-high",
        "gemini-4-neon-low",
    ),
    "L4": (
        "gemini-helium-low",
        "gemini-helium-medium",
    ),
}

TIER_GEAR_MODEL: dict[str, dict[str, str]] = {
    "L0": {
        "eco": "gemini-4-neon-xhigh",
        "cruise": "gemini-4-neon-xhigh",
        "high": "gemini-4-neon-xhigh",
        "overdrive": "gemini-4-neon-xhigh",
    },
    "L1": {
        "eco": "gemini-helium-medium",
        "cruise": "gemini-4-neon-low",
        "high": "gemini-4-neon-medium",
        "overdrive": "gemini-4-neon-high",
    },
    "L2": {
        "eco": "gemini-helium-low",
        "cruise": "gemini-helium-medium",
        "high": "gemini-4-neon-low",
        "overdrive": "gemini-4-neon-medium",
    },
    "L3": {
        "eco": "gemini-helium-low",
        "cruise": "gemini-helium-medium",
        "high": "gemini-helium-high",
        "overdrive": "gemini-4-neon-low",
    },
    "L4": {
        "eco": "gemini-helium-low",
        "cruise": "gemini-helium-low",
        "high": "gemini-helium-medium",
        "overdrive": "gemini-helium-medium",
    },
}

MODALITY_BUDGET_MS: dict[str, float] = {
    "CliApi": 5.0,
    "BrowserDomUia": 50.0,
    "GhostHandsDirtyTileVision": 250.0,
    "System2Llm": 15000.0,
}

MODALITY_BUDGET_COST: dict[str, float] = {
    "CliApi": 1.0,
    "BrowserDomUia": 10.0,
    "GhostHandsDirtyTileVision": 50.0,
    "System2Llm": 500.0,
}

MARKET_MODALITY_COSTS: dict[str, dict[str, float]] = {
    "CliApi": {"latency_ms": 5.0, "cost_usd": 0.0001},
    "BrowserDomUia": {"latency_ms": 50.0, "cost_usd": 0.001},
    "DesktopA11y": {"latency_ms": 150.0, "cost_usd": 0.005},
    "VisualVla": {"latency_ms": 1200.0, "cost_usd": 0.05},
}

BUCKET_A_UNSAFE_ACTIONS: frozenset[str] = frozenset(
    {
        "payment",
        "checkout",
        "purchase",
        "billing",
        "credential",
        "password",
        "secret",
        "token",
        "auth",
        "login",
        "mfa",
        "captcha",
        "delete",
        "destroy",
        "drop_table",
        "rm_rf",
        "force_push",
        "external_post",
        "send_message",
        "send_email",
        "publish",
        "tweet",
        "destructive",
        "irreversible",
    }
)

_REQUIRED_ROUTE_KEYS: tuple[str, ...] = (
    "topology",
    "modality",
    "next_modality_tier",
    "selected_model",
    "use_sniper_fast_lane",
    "tier",
    "gear",
    "modality_budget_ms",
    "modality_budget_cost",
    "reason",
)

_MARKET_MODALITY_LOOKUP: dict[str, int] = {
    name.lower(): idx for idx, name in enumerate(MARKET_MODALITY_LADDER)
}

_CAPABILITY_MODALITY_INDEX: dict[str, int] = {
    "cli": 0,
    "api": 0,
    "browser": 1,
    "dom": 1,
    "web": 1,
    "aria": 1,
    "desktop": 2,
    "a11y": 2,
    "uia": 2,
    "os": 2,
    "visual": 3,
    "vision": 3,
    "canvas": 3,
    "vla": 3,
    "screenshot": 3,
    "image": 3,
    "ocr": 3,
    "game": 3,
    "directx": 3,
}

_WORD_TOKEN_RE = re.compile(r"[a-z0-9]+")
_SNAKE_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_TIER_SET: frozenset[str] = frozenset(VALID_TIERS)
_GEAR_SET: frozenset[str] = frozenset(VALID_GEARS)
_BUCKET_A_EXPLICIT_FLAGS: tuple[str, ...] = ("unsafe", "destructive", "requires_tier_b")
_BUCKET_A_TEXT_FIELDS: tuple[str, ...] = ("action", "action_type", "category", "description")


class WireMeshPortalError(ValueError):
    """Fail-closed domain or validation error raised by the wire-mesh portal."""

    def __init__(
        self,
        message: str,
        *,
        reason_code: str = "WIRE_MESH_ERROR",
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.detail: dict[str, Any] = dict(detail) if detail else {}

    def to_dict(self) -> dict[str, Any]:
        """Serialize this error into a structured dictionary."""
        return {
            "ok": False,
            "reason_code": self.reason_code,
            "error": str(self),
            "detail": self.detail,
        }


# ---------------------------------------------------------------------------
# Internal Validation Helpers
# ---------------------------------------------------------------------------


def _safe_value_repr(value: Any) -> str:
    if isinstance(value, int) and not isinstance(value, bool) and value.bit_length() > 1024:
        return f"<int:{value.bit_length()}b>"
    return repr(value)


def _require_optional_bool(value: Any, field_name: str) -> bool:
    if value is None:
        return False
    if not isinstance(value, bool):
        raise WireMeshPortalError(
            f"{field_name} must be a boolean, got {value!r}.",
            reason_code="INVALID_REQUEST",
            detail={"field": field_name, "value": repr(value)},
        )
    return value


def _require_non_neg_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > U64_MAX:
        safe_val = _safe_value_repr(value)
        raise WireMeshPortalError(
            f"{field_name} must be a non-negative integer <= {U64_MAX}, got {safe_val}.",
            reason_code="INVALID_REQUEST",
            detail={"field": field_name, "value": safe_val},
        )
    return value


def _require_finite_non_neg_float(value: Any, field_name: str) -> float:
    safe_val = _safe_value_repr(value)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise WireMeshPortalError(
            f"{field_name} must be a finite non-negative number, got {safe_val}.",
            reason_code="INVALID_REQUEST",
            detail={"field": field_name, "value": safe_val},
        )
    try:
        num = float(value)
    except OverflowError as exc:
        raise WireMeshPortalError(
            f"{field_name} must be a finite non-negative number, got {safe_val}.",
            reason_code="INVALID_REQUEST",
            detail={"field": field_name, "value": safe_val},
        ) from exc
    if not math.isfinite(num) or num < 0.0:
        raise WireMeshPortalError(
            f"{field_name} must be a finite non-negative number, got {safe_val}.",
            reason_code="INVALID_REQUEST",
            detail={"field": field_name, "value": safe_val},
        )
    return num


def _require_finite_pos_float(value: Any, field_name: str) -> float:
    num = _require_finite_non_neg_float(value, field_name)
    if num <= 0.0:
        safe_val = _safe_value_repr(value)
        raise WireMeshPortalError(
            f"{field_name} must be > 0, got {safe_val}.",
            reason_code="INVALID_REQUEST",
            detail={"field": field_name, "value": safe_val},
        )
    return num


def _validate_requested_model(model: str, tier: str) -> str:
    if not isinstance(model, str):
        raise WireMeshPortalError(
            f"model must be a string, got {type(model).__name__}.",
            reason_code="INVALID_REQUEST",
            detail={"field": "model", "value": repr(model)},
        )
    trimmed = model.strip()
    if is_model_banned(trimmed, tier):
        raise WireMeshPortalError(
            f"Model banned for tier {tier}: {trimmed}",
            reason_code="BANNED_MODEL",
            detail={"model": trimmed, "tier": tier},
        )
    if not is_model_allowed_for_tier(trimmed, tier):
        raise WireMeshPortalError(
            f"Model out of tier range for tier {tier}: {trimmed}",
            reason_code="OUT_OF_TIER_RANGE",
            detail={"model": trimmed, "tier": tier},
        )
    return trimmed


def _extract_bucket_a_tokens(text: str) -> set[str]:
    lowered = text.lower()
    words = _WORD_TOKEN_RE.findall(lowered)
    tokens: set[str] = set(words)
    tokens.update(_SNAKE_TOKEN_RE.findall(lowered))
    for i in range(len(words) - 1):
        tokens.add(f"{words[i]}_{words[i + 1]}")
    return tokens


# ---------------------------------------------------------------------------
# Core Blood Parity Functions
# ---------------------------------------------------------------------------


def normalize_tier(raw: str) -> str:
    """Validate and normalize a tier string into ``L0..L4``."""
    if not isinstance(raw, str):
        raise WireMeshPortalError(
            f"Invalid tier {raw!r}; expected one of {VALID_TIERS}.",
            reason_code="INVALID_REQUEST",
            detail={"field": "tier", "value": repr(raw)},
        )
    norm = raw.strip().upper()
    if norm not in _TIER_SET:
        raise WireMeshPortalError(
            f"Invalid tier {raw!r}; expected one of {VALID_TIERS}.",
            reason_code="INVALID_REQUEST",
            detail={"field": "tier", "value": raw},
        )
    return norm


def normalize_gear(raw: str) -> str:
    """Validate and normalize a gear string into ``eco|cruise|high|overdrive``."""
    if not isinstance(raw, str):
        raise WireMeshPortalError(
            f"Invalid gear {raw!r}; expected one of {VALID_GEARS}.",
            reason_code="INVALID_REQUEST",
            detail={"field": "gear", "value": repr(raw)},
        )
    norm = raw.strip().lower()
    if norm not in _GEAR_SET:
        raise WireMeshPortalError(
            f"Invalid gear {raw!r}; expected one of {VALID_GEARS}.",
            reason_code="INVALID_REQUEST",
            detail={"field": "gear", "value": raw},
        )
    return norm


def is_model_banned(model: str, tier: str) -> bool:
    """Return True if ``model`` is universally banned or child-tier banned on ``tier``."""
    norm_tier = normalize_tier(tier)
    if not isinstance(model, str):
        return False
    lower = model.strip().lower()
    if any(sub in lower for sub in UNIVERSAL_BANNED_SUBSTRINGS):
        return True
    if norm_tier != "L0" and any(sub in lower for sub in CHILD_ONLY_BANNED_SUBSTRINGS):
        return True
    return False


def is_model_allowed_for_tier(model: str, tier: str) -> bool:
    """Return True if ``model`` is non-empty, not banned, and allowlisted for ``tier``."""
    norm_tier = normalize_tier(tier)
    if not isinstance(model, str):
        return False
    lower = model.strip().lower()
    if not lower or is_model_banned(lower, norm_tier):
        return False
    return lower in TIER_ALLOWED_MODELS[norm_tier]


def select_model_for_tier(tier: str, gear: str) -> str:
    """Select the canonical default model slug for ``(tier, gear)``."""
    norm_tier = normalize_tier(tier)
    norm_gear = normalize_gear(gear)
    return TIER_GEAR_MODEL[norm_tier][norm_gear]


def modality_budget_ms(modality: str) -> float:
    """Return the latency budget in milliseconds for a Blood ``ModalityTier``."""
    if not isinstance(modality, str) or modality not in MODALITY_BUDGET_MS:
        raise WireMeshPortalError(
            f"Invalid modality {modality!r}; expected one of {VALID_MODALITIES}.",
            reason_code="INVALID_REQUEST",
            detail={"field": "modality", "value": repr(modality)},
        )
    return MODALITY_BUDGET_MS[modality]


def modality_budget_cost(modality: str) -> float:
    """Return the relative cost budget for a Blood ``ModalityTier``."""
    if not isinstance(modality, str) or modality not in MODALITY_BUDGET_COST:
        raise WireMeshPortalError(
            f"Invalid modality {modality!r}; expected one of {VALID_MODALITIES}.",
            reason_code="INVALID_REQUEST",
            detail={"field": "modality", "value": repr(modality)},
        )
    return MODALITY_BUDGET_COST[modality]


def next_modality_tier(
    modality: str,
    allow_system2_fallback: bool = False,
) -> str | None:
    """Return the next escalation tier on the Blood ``ModalityTier`` ladder."""
    if not isinstance(modality, str) or modality not in VALID_MODALITIES:
        raise WireMeshPortalError(
            f"Invalid modality {modality!r}; expected one of {VALID_MODALITIES}.",
            reason_code="INVALID_REQUEST",
            detail={"field": "modality", "value": repr(modality)},
        )
    if modality == "CliApi":
        return "BrowserDomUia"
    if modality == "BrowserDomUia":
        return "GhostHandsDirtyTileVision"
    if modality == "GhostHandsDirtyTileVision":
        return "System2Llm" if allow_system2_fallback else None
    return None


def route_task_python(
    *,
    tier: str,
    gear: str,
    files: int,
    subsystems: int,
    model: str | None = None,
    allow_system2_fallback: bool = False,
    shared_contracts: bool = False,
    risk_high: bool = False,
) -> dict[str, Any]:
    """Deterministic Python parity implementation of Blood ``wire_mesh.route_task``."""
    norm_tier = normalize_tier(tier)
    norm_gear = normalize_gear(gear)
    _require_non_neg_int(files, "files")
    subsystem_count = _require_non_neg_int(subsystems, "subsystems")

    if model is not None:
        selected_model = _validate_requested_model(model, norm_tier)
    else:
        selected_model = select_model_for_tier(norm_tier, norm_gear)

    is_isolated_single = (
        subsystem_count <= 1
        and not shared_contracts
        and not risk_high
    )

    if is_isolated_single:
        topology = "SingleAgent"
        use_sniper_fast_lane = True
        reason = "isolated_single_subsystem_sniper"
    else:
        topology = "Heterogeneous4Tier"
        use_sniper_fast_lane = False
        if subsystem_count > 1:
            reason = "multi_subsystem_requires_4tier"
        elif shared_contracts:
            reason = "shared_contracts_requires_4tier"
        else:
            reason = "high_risk_requires_4tier"

    modality = "CliApi"
    return {
        "topology": topology,
        "modality": modality,
        "next_modality_tier": next_modality_tier(modality, allow_system2_fallback),
        "selected_model": selected_model,
        "use_sniper_fast_lane": use_sniper_fast_lane,
        "tier": norm_tier,
        "gear": norm_gear,
        "modality_budget_ms": modality_budget_ms(modality),
        "modality_budget_cost": modality_budget_cost(modality),
        "reason": reason,
    }


# ---------------------------------------------------------------------------
# Native Portal Dispatch
# ---------------------------------------------------------------------------


def _dispatch_native_route(
    *,
    exe: Path,
    norm_tier: str,
    norm_gear: str,
    file_count: int,
    subsystem_count: int,
    trimmed_model: str | None = None,
    allow_system2_fallback: bool = False,
    shared_contracts: bool = False,
    risk_high: bool = False,
    timeout: float = DEFAULT_NATIVE_TIMEOUT_SECONDS,
) -> tuple[dict[str, Any] | None, str]:
    cmd = [
        str(exe),
        "wire-mesh",
        "route",
        "--tier",
        norm_tier,
        "--gear",
        norm_gear,
        "--files",
        str(file_count),
        "--subsystems",
        str(subsystem_count),
    ]
    if trimmed_model is not None:
        cmd.extend(["--model", trimmed_model])
    if allow_system2_fallback:
        cmd.append("--allow-system2-fallback")
    if shared_contracts:
        cmd.append("--shared-contracts")
    if risk_high:
        cmd.append("--risk-high")

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return None, "native_timeout"
    except OSError:
        return None, "native_os_error"

    if proc.returncode == 0:
        raw_out = (proc.stdout or "").strip()
        if not raw_out:
            return None, "native_empty_output"
        try:
            payload = json.loads(raw_out)
        except json.JSONDecodeError:
            return None, "invalid_native_json"
        if not isinstance(payload, dict):
            return None, "native_non_object_json"
        if any(key not in payload for key in _REQUIRED_ROUTE_KEYS):
            return None, "native_missing_keys"
        if (
            payload["topology"] not in VALID_TOPOLOGIES
            or payload["modality"] not in VALID_MODALITIES
            or not isinstance(payload["use_sniper_fast_lane"], bool)
        ):
            return None, "native_policy_mismatch"
        try:
            payload_tier = normalize_tier(payload["tier"])
            payload_gear = normalize_gear(payload["gear"])
        except WireMeshPortalError:
            return None, "native_policy_mismatch"
        if payload_tier != norm_tier or payload_gear != norm_gear:
            return None, "native_policy_mismatch"
        sel = payload["selected_model"]
        if not isinstance(sel, str) or not sel.strip():
            return None, "native_policy_mismatch"
        sel_trimmed = sel.strip()
        if is_model_banned(sel_trimmed, norm_tier):
            raise WireMeshPortalError(
                f"Native binary returned banned model for tier {norm_tier}: {sel_trimmed}",
                reason_code="BANNED_MODEL",
                detail={"model": sel_trimmed, "tier": norm_tier, "source": "native_payload"},
            )
        if not is_model_allowed_for_tier(sel_trimmed, norm_tier):
            raise WireMeshPortalError(
                f"Native binary returned out-of-tier-range model for tier {norm_tier}: {sel_trimmed}",
                reason_code="OUT_OF_TIER_RANGE",
                detail={"model": sel_trimmed, "tier": norm_tier, "source": "native_payload"},
            )
        if trimmed_model is not None and sel_trimmed.lower() != trimmed_model.lower():
            raise WireMeshPortalError(
                f"Native binary returned unexpected model for tier {norm_tier}: {sel_trimmed} (requested {trimmed_model})",
                reason_code="OUT_OF_TIER_RANGE",
                detail={
                    "model": sel_trimmed,
                    "requested_model": trimmed_model,
                    "tier": norm_tier,
                    "source": "native_payload",
                },
            )
        return payload, ""

    stderr_text = (proc.stderr or "").strip()
    for raw_line in stderr_text.splitlines():
        line = raw_line.strip().lower()
        if line.startswith("route: model banned"):
            raise WireMeshPortalError(
                stderr_text or f"Model banned for tier {norm_tier}: {trimmed_model}",
                reason_code="BANNED_MODEL",
                detail={
                    "model": trimmed_model,
                    "tier": norm_tier,
                    "returncode": proc.returncode,
                    "stderr": stderr_text,
                },
            )
        if line.startswith("route: model out of tier range") or line.startswith(
            "route: model out of range"
        ):
            raise WireMeshPortalError(
                stderr_text
                or f"Model out of tier range for tier {norm_tier}: {trimmed_model}",
                reason_code="OUT_OF_TIER_RANGE",
                detail={
                    "model": trimmed_model,
                    "tier": norm_tier,
                    "returncode": proc.returncode,
                    "stderr": stderr_text,
                },
            )
        if line.startswith("route: invalid request"):
            raise WireMeshPortalError(
                stderr_text or f"Invalid route request for tier {norm_tier}.",
                reason_code="INVALID_REQUEST",
                detail={
                    "model": trimmed_model,
                    "tier": norm_tier,
                    "returncode": proc.returncode,
                    "stderr": stderr_text,
                },
            )
    return None, f"native_exit_{proc.returncode}"


# ---------------------------------------------------------------------------
# Circuit-Breaker Auto-Recovery Probing
# ---------------------------------------------------------------------------

_STALE_SUMS_REASONS: frozenset[str] = frozenset(
    {
        "sha256_mismatch",
        "sha256sums_missing",
        "sha256sums_entry_missing",
        "sums_manifest_mismatch",
    }
)
_WIRE_MESH_BREAKER_TARGETS: tuple[str, ...] = ("wire-mesh", "wire_mesh")


def _breaker_path_for(root_path: Path | None) -> Path:
    return (root_path if root_path is not None else Path.cwd()) / ".ops" / "native_circuit_breaker.json"


def _resolve_candidate_binary(root_path: Path | None) -> Path | None:
    try:
        from fractalpus.cli_native_portal import _candidate_binary_paths

        for candidate in _candidate_binary_paths(root_path):
            if candidate.is_file():
                return candidate
    except (ImportError, OSError):
        return None
    return None


def _probe_native_self_test(
    exe: Path,
    *,
    timeout: float = DEFAULT_NATIVE_TIMEOUT_SECONDS,
) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            [str(exe), "self-test", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return False, "timeout"
    except OSError:
        return False, "os_error"

    if proc.returncode != 0:
        return False, f"exit_{proc.returncode}"

    raw = (proc.stdout or "").strip()
    if not raw:
        return False, "empty_output"
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return False, "invalid_json"
    if not isinstance(payload, dict):
        return False, "non_object_json"
    if payload.get("ok") is False:
        return False, "ok_false"
    status_str = str(payload.get("status", "")).strip().lower()
    if payload.get("ok") is True or status_str in ("ok", "pass", "passed", "healthy"):
        return True, "ok"
    return False, "missing_ok_status"


def _open_wire_mesh_targets(cb: Any) -> list[str]:
    from fractalpus.native_cutover.circuit_breaker import CircuitState

    return [t for t in _WIRE_MESH_BREAKER_TARGETS if cb.get_state(t).state == CircuitState.OPEN]


def probe_and_recover_wire_mesh_breaker(
    repo_root: str | Path | None = None,
    *,
    timeout_seconds: float = DEFAULT_NATIVE_TIMEOUT_SECONDS,
    trusted_receipt_paths: list[str | Path] | None = None,
    resolve_reason: str = "",
) -> dict[str, Any]:
    """Probe and fail-closed auto-recover ``wire-mesh`` / ``wire_mesh`` circuit breakers."""
    from fractalpus.native_cutover.circuit_breaker import (
        CircuitState,
        NativeCircuitBreaker,
    )
    from fractalpus.native_cutover.manifest import (
        MAIN_RELEASE_SHA256SUMS_FILENAME,
        SHA256SUMS_FILENAME,
        UNIFIED_BINARY_TARGET,
        UNIFIED_MANIFEST_FILENAME,
        auto_repair_stale_sha256sums,
        verify_binary_sha256,
    )

    root_path = Path(repo_root) if repo_root is not None else None
    breaker_path = _breaker_path_for(root_path)
    eff_timeout = _require_finite_pos_float(timeout_seconds, "timeout_seconds")

    exe, sha, curr_reason = resolve_native_binary(root_path)
    eff_reason = resolve_reason or curr_reason
    candidate = exe if exe is not None else _resolve_candidate_binary(root_path)
    if candidate is None:
        return {
            "recovered": False,
            "exe": None,
            "sha256": "",
            "reason": eff_reason or "binary_not_found",
            "repaired_sums": False,
            "self_test_ok": False,
            "closed_targets": [],
        }

    repair_repaired = False
    if eff_reason in _STALE_SUMS_REASONS or exe is None:
        manifest_candidate = candidate.parent / UNIFIED_MANIFEST_FILENAME
        repair_res = auto_repair_stale_sha256sums(
            candidate,
            sha256sums_path=candidate.parent / SHA256SUMS_FILENAME,
            fallback_sha256sums_path=candidate.parent / MAIN_RELEASE_SHA256SUMS_FILENAME,
            manifest_path=manifest_candidate if manifest_candidate.is_file() else None,
            trusted_receipt_paths=trusted_receipt_paths,
            repo_root=root_path,
            target=UNIFIED_BINARY_TARGET,
        )
        if isinstance(repair_res, dict):
            repair_repaired = bool(repair_res.get("repaired"))
        elif isinstance(repair_res, tuple) and len(repair_res) >= 1:
            repair_repaired = bool(repair_res[0])
        else:
            repair_repaired = bool(repair_res)

    verified_exe, sha, new_reason = resolve_native_binary(root_path)
    verify_failed_reason = ""
    if verified_exe is None:
        verify_failed_reason = new_reason or eff_reason or "sha256_mismatch"
    else:
        manifest_path = verified_exe.parent / UNIFIED_MANIFEST_FILENAME
        if manifest_path.is_file():
            strict_res = verify_binary_sha256(
                verified_exe,
                sha256sums_path=verified_exe.parent / SHA256SUMS_FILENAME,
                fallback_sha256sums_path=verified_exe.parent / MAIN_RELEASE_SHA256SUMS_FILENAME,
                manifest_path=manifest_path,
                target=UNIFIED_BINARY_TARGET,
                auto_repair_stale_sums=False,
            )
            if isinstance(strict_res, tuple):
                strict_ok = bool(strict_res[0])
                strict_reason = str(strict_res[2]) if len(strict_res) > 2 else "sums_manifest_mismatch"
            elif isinstance(strict_res, dict):
                strict_ok = bool(strict_res.get("verified")) and not bool(
                    strict_res.get("tampered")
                )
                strict_reason = str(strict_res.get("reason") or "sums_manifest_mismatch")
            elif hasattr(strict_res, "verified"):
                strict_ok = bool(getattr(strict_res, "verified", False)) and not bool(
                    getattr(strict_res, "tampered", False)
                )
                strict_reason = str(getattr(strict_res, "reason", None) or "sums_manifest_mismatch")
            else:
                strict_ok = False
                strict_reason = "verification_failed"
            if not strict_ok:
                verify_failed_reason = strict_reason

    cb: NativeCircuitBreaker | None = None
    open_targets: list[str] = []
    if breaker_path.is_file():
        cb = NativeCircuitBreaker(state_path=breaker_path)
        open_targets = _open_wire_mesh_targets(cb)

    if verify_failed_reason:
        trip_reason = (
            verify_failed_reason
            if verify_failed_reason.startswith("tampered:")
            else f"tampered:{verify_failed_reason}"
        )
        if cb is not None:
            for t in open_targets or list(_WIRE_MESH_BREAKER_TARGETS):
                cb.record_failure(t, reason=trip_reason, artifact_fingerprint=sha)
        emit_wire_mesh_telemetry(
            action="breaker_recovery",
            consumer_id="wire_mesh_portal.route_task",
            activation_mechanism="fractalpus/wire_mesh_portal.py:probe_and_recover_wire_mesh_breaker",
            effective=False,
            before="open" if open_targets else "unverified",
            after="open",
            receipt_id=trip_reason,
            ops_dir=breaker_path.parent,
            detail={
                "reason": trip_reason,
                "sha256": sha,
                "repaired_sums": repair_repaired,
                "self_test_ok": False,
            },
        )
        return {
            "recovered": False,
            "exe": None,
            "sha256": sha,
            "reason": trip_reason,
            "repaired_sums": bool(repair_repaired),
            "self_test_ok": False,
            "closed_targets": [],
        }

    assert verified_exe is not None
    self_test_ok, probe_reason = _probe_native_self_test(verified_exe, timeout=eff_timeout)
    if not self_test_ok:
        fail_reason = f"self_test_failed:{probe_reason}"
        if cb is not None:
            for t in open_targets or list(_WIRE_MESH_BREAKER_TARGETS):
                st = cb.get_state(t)
                if (
                    probe_reason == "timeout"
                    and st.state == CircuitState.OPEN
                    and st.last_failure_reason == fail_reason
                    and st.tripped_fingerprint == (sha or "").strip().lower()
                ):
                    continue
                cb.record_failure(t, reason=fail_reason, artifact_fingerprint=sha)
        emit_wire_mesh_telemetry(
            action="breaker_recovery",
            consumer_id="wire_mesh_portal.route_task",
            activation_mechanism="fractalpus/wire_mesh_portal.py:probe_and_recover_wire_mesh_breaker",
            effective=False,
            before="open" if open_targets else "closed",
            after="open",
            receipt_id=fail_reason,
            ops_dir=breaker_path.parent,
            detail={
                "reason": fail_reason,
                "sha256": sha,
                "repaired_sums": repair_repaired,
                "self_test_ok": False,
            },
        )
        return {
            "recovered": False,
            "exe": None,
            "sha256": sha,
            "reason": fail_reason,
            "repaired_sums": bool(repair_repaired),
            "self_test_ok": False,
            "closed_targets": [],
        }

    closed_targets: list[str] = []
    if cb is not None:
        for t in open_targets:
            cb.allow_native(t, artifact_fingerprint=sha)
            cb.record_success(t)
            if cb.get_state(t).state != CircuitState.CLOSED:
                cb.reset(t)
            closed_targets.append(t)

    emit_wire_mesh_telemetry(
        action="breaker_recovery",
        consumer_id="wire_mesh_portal.route_task",
        activation_mechanism="fractalpus/wire_mesh_portal.py:probe_and_recover_wire_mesh_breaker",
        effective=True,
        before="open" if closed_targets else "stale",
        after="closed",
        receipt_id=sha[:12] if sha else "recovered",
        ops_dir=breaker_path.parent,
        detail={
            "reason": "recovered",
            "sha256": sha,
            "repaired_sums": repair_repaired,
            "self_test_ok": True,
            "closed_targets": closed_targets,
        },
    )
    return {
        "recovered": True,
        "exe": verified_exe,
        "sha256": sha,
        "reason": "recovered",
        "repaired_sums": bool(repair_repaired),
        "self_test_ok": True,
        "closed_targets": closed_targets,
    }


def route_task(
    *,
    tier: str,
    gear: str,
    files: int,
    subsystems: int,
    model: str | None = None,
    allow_system2_fallback: bool = False,
    shared_contracts: bool = False,
    risk_high: bool = False,
    repo_root: str | Path | None = None,
    timeout_seconds: float = DEFAULT_NATIVE_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Dispatch ``wire-mesh route`` to verified native Blood binary with fail-closed fallback."""
    norm_tier = normalize_tier(tier)
    norm_gear = normalize_gear(gear)
    file_count = _require_non_neg_int(files, "files")
    subsystem_count = _require_non_neg_int(subsystems, "subsystems")
    timeout = _require_finite_pos_float(timeout_seconds, "timeout_seconds")

    trimmed_model: str | None = None
    if model is not None:
        if not isinstance(model, str):
            raise WireMeshPortalError(
                f"model must be a string, got {type(model).__name__}.",
                reason_code="INVALID_REQUEST",
                detail={"field": "model", "value": repr(model)},
            )
        trimmed_model = model.strip()

    root_path = Path(repo_root) if repo_root is not None else None
    exe, sha, resolve_reason = resolve_native_binary(root_path)

    fallback_reason = ""
    if resolve_reason != "native_disabled":
        open_targets: list[str] = []
        skip_probe_in_flight = False
        breaker_path = _breaker_path_for(root_path)
        if breaker_path.is_file():
            try:
                from fractalpus.native_cutover.circuit_breaker import (
                    NativeCircuitBreaker,
                )

                cb = NativeCircuitBreaker(state_path=breaker_path)
                open_targets = _open_wire_mesh_targets(cb)
                if open_targets and resolve_reason not in _STALE_SUMS_REASONS:
                    skip_probe_in_flight = all(
                        bool(cb.get_state(t).probe_in_flight) for t in open_targets
                    )
            except (ImportError, OSError, ValueError):
                open_targets = []
        if skip_probe_in_flight:
            exe = None
            fallback_reason = "circuit_breaker_open"
        elif open_targets or resolve_reason in _STALE_SUMS_REASONS:
            rec = probe_and_recover_wire_mesh_breaker(
                root_path,
                timeout_seconds=timeout,
                resolve_reason=resolve_reason,
            )
            if rec.get("recovered") and rec.get("exe") is not None:
                exe = rec["exe"]
                sha = rec["sha256"]
                resolve_reason = "recovered"
            else:
                exe = None
                if not open_targets and resolve_reason:
                    fallback_reason = resolve_reason
                else:
                    fallback_reason = str(rec.get("reason") or resolve_reason or "recovery_failed")

    if exe is not None:
        payload, fallback_reason = _dispatch_native_route(
            exe=exe,
            norm_tier=norm_tier,
            norm_gear=norm_gear,
            file_count=file_count,
            subsystem_count=subsystem_count,
            trimmed_model=trimmed_model,
            allow_system2_fallback=allow_system2_fallback,
            shared_contracts=shared_contracts,
            risk_high=risk_high,
            timeout=timeout,
        )
        if payload is not None:
            return {
                **payload,
                "engine": "native_blood",
                "execution_mode": "native_executed",
                "attribution_state": "native_executed",
                "binary_sha256": sha,
                "fallback_reason": "",
            }
    elif not fallback_reason:
        fallback_reason = resolve_reason or "binary_not_found"

    result = route_task_python(
        tier=norm_tier,
        gear=norm_gear,
        files=file_count,
        subsystems=subsystem_count,
        model=trimmed_model,
        allow_system2_fallback=allow_system2_fallback,
        shared_contracts=shared_contracts,
        risk_high=risk_high,
    )
    return {
        **result,
        "engine": "python_fallback",
        "execution_mode": "python_fallback",
        "attribution_state": "python_fallback",
        "binary_sha256": sha,
        "fallback_reason": fallback_reason,
    }


# ---------------------------------------------------------------------------
# #1396 Market-Router Task-to-Modality Assignment
# ---------------------------------------------------------------------------


def _resolve_min_market_modality_index(task: dict[str, Any]) -> int:
    min_index = 0
    for field_name in ("min_modality", "required_modality"):
        raw_min = task.get(field_name)
        if raw_min is None:
            continue
        if not isinstance(raw_min, str) or raw_min.strip().lower() not in _MARKET_MODALITY_LOOKUP:
            raise WireMeshPortalError(
                f"Unknown {field_name} {raw_min!r}; expected one of {MARKET_MODALITY_LADDER}.",
                reason_code="INVALID_REQUEST",
                detail={"field": field_name, "value": repr(raw_min)},
            )
        min_index = max(min_index, _MARKET_MODALITY_LOOKUP[raw_min.strip().lower()])

    for field_name in ("capabilities", "required_capabilities"):
        raw_caps = task.get(field_name)
        if raw_caps is None:
            continue
        if isinstance(raw_caps, str):
            cap_items = [raw_caps]
        elif isinstance(raw_caps, (list, tuple, set, frozenset)):
            cap_items = list(raw_caps)
        else:
            raise WireMeshPortalError(
                f"{field_name} must be a string or sequence, got {type(raw_caps).__name__}.",
                reason_code="INVALID_REQUEST",
                detail={"field": field_name, "value": repr(raw_caps)},
            )
        for item in cap_items:
            if not isinstance(item, str):
                continue
            low = item.strip().lower()
            if low in _CAPABILITY_MODALITY_INDEX:
                min_index = max(min_index, _CAPABILITY_MODALITY_INDEX[low])
            else:
                for tok in _WORD_TOKEN_RE.findall(low):
                    if tok in _CAPABILITY_MODALITY_INDEX:
                        min_index = max(min_index, _CAPABILITY_MODALITY_INDEX[tok])
    return min_index


def assign_task_modality(
    task: dict[str, Any],
    *,
    bucket_a_strict: bool = True,
    default_tier: str = "L3",
    default_gear: str = "cruise",
    caller_tier: str | None = None,
) -> dict[str, Any]:
    """Assign the lowest-cost safe modality on ``MARKET_MODALITY_LADDER`` for one task."""
    if not isinstance(task, dict):
        raise WireMeshPortalError(
            f"task must be a dict, got {type(task).__name__}.",
            reason_code="INVALID_REQUEST",
        )

    task_id = str(task.get("task_id") if task.get("task_id") is not None else task.get("id", ""))
    tier = normalize_tier(task["tier"] if task.get("tier") is not None else default_tier)
    gear = normalize_gear(task["gear"] if task.get("gear") is not None else default_gear)
    norm_caller_tier = normalize_tier(caller_tier) if caller_tier is not None else None

    raw_model = task.get("model")
    if norm_caller_tier is not None and norm_caller_tier != "L0":
        if raw_model is not None:
            if not isinstance(raw_model, str):
                raise WireMeshPortalError(
                    f"model must be a string, got {type(raw_model).__name__}.",
                    reason_code="INVALID_REQUEST",
                    detail={"field": "model", "value": repr(raw_model)},
                )
            trimmed_raw = raw_model.strip()
            if is_model_banned(trimmed_raw, norm_caller_tier):
                raise WireMeshPortalError(
                    f"Model banned for caller tier {norm_caller_tier} (requested tier {tier}): {trimmed_raw}",
                    reason_code="BANNED_MODEL",
                    detail={
                        "model": trimmed_raw,
                        "tier": tier,
                        "caller_tier": norm_caller_tier,
                    },
                )
        if VALID_TIERS.index(tier) < VALID_TIERS.index(norm_caller_tier):
            raise WireMeshPortalError(
                f"Tier {tier} exceeds caller tier ceiling {norm_caller_tier}.",
                reason_code="OUT_OF_TIER_RANGE",
                detail={"tier": tier, "caller_tier": norm_caller_tier},
            )

    if raw_model is not None:
        selected_model = _validate_requested_model(raw_model, tier)
    else:
        selected_model = select_model_for_tier(tier, gear)

    if norm_caller_tier is not None and norm_caller_tier != "L0":
        if is_model_banned(selected_model, norm_caller_tier):
            raise WireMeshPortalError(
                f"Model banned for caller tier {norm_caller_tier} (requested tier {tier}): {selected_model}",
                reason_code="BANNED_MODEL",
                detail={
                    "model": selected_model,
                    "tier": tier,
                    "caller_tier": norm_caller_tier,
                },
            )

    explicit_flags = [flag for flag in _BUCKET_A_EXPLICIT_FLAGS if bool(task.get(flag))]
    matched_actions: set[str] = set()
    for field in _BUCKET_A_TEXT_FIELDS:
        val = task.get(field)
        if isinstance(val, str) and val.strip():
            matched_actions.update(_extract_bucket_a_tokens(val) & BUCKET_A_UNSAFE_ACTIONS)

    tier_b_approved = _require_optional_bool(task.get("tier_b_approved"), "tier_b_approved")
    human_approved = _require_optional_bool(task.get("human_approved"), "human_approved")
    approved = tier_b_approved or human_approved
    bucket_a_triggered = bool(explicit_flags or matched_actions)

    if bucket_a_triggered and not approved:
        if bucket_a_strict:
            raise WireMeshPortalError(
                f"Bucket-A safety violation on task {task_id!r}: requires Tier-B human approval.",
                reason_code="BUCKET_A_SAFETY_VIOLATION",
                detail={
                    "task_id": task_id,
                    "explicit_flags": explicit_flags,
                    "matched_actions": sorted(matched_actions),
                },
            )
        tier_b_required = True
        safety_status = "tier_b_gate_required"
    else:
        tier_b_required = False
        safety_status = "approved_tier_b" if approved else "safe_bucket_b"

    modality_index = _resolve_min_market_modality_index(task)
    modality = MARKET_MODALITY_LADDER[modality_index]
    costs = MARKET_MODALITY_COSTS[modality]
    latency_ms = float(costs["latency_ms"])
    cost_usd = float(costs["cost_usd"])

    max_latency_raw = task.get("max_latency_ms")
    if max_latency_raw is not None:
        max_latency = _require_finite_non_neg_float(max_latency_raw, "max_latency_ms")
        if latency_ms > max_latency:
            raise WireMeshPortalError(
                f"Task {task_id!r} requires {modality} ({latency_ms}ms > max_latency_ms={max_latency}).",
                reason_code="MODALITY_BUDGET_EXCEEDED",
                detail={
                    "task_id": task_id,
                    "modality": modality,
                    "latency_ms": latency_ms,
                    "max_latency_ms": max_latency,
                },
            )

    max_usd_raw = task.get("max_usd")
    if max_usd_raw is not None:
        max_usd = _require_finite_non_neg_float(max_usd_raw, "max_usd")
        if cost_usd > max_usd:
            raise WireMeshPortalError(
                f"Task {task_id!r} requires {modality} (${cost_usd} > max_usd=${max_usd}).",
                reason_code="MODALITY_BUDGET_EXCEEDED",
                detail={
                    "task_id": task_id,
                    "modality": modality,
                    "cost_usd": cost_usd,
                    "max_usd": max_usd,
                },
            )

    reason = f"lowest_capable_modality_{modality.lower()}"
    if tier_b_required:
        reason = f"{reason}_tier_b_gated"

    return {
        "task_id": task_id,
        "modality": modality,
        "modality_index": modality_index,
        "latency_ms": latency_ms,
        "cost_usd": cost_usd,
        "tier": tier,
        "gear": gear,
        "selected_model": selected_model,
        "tier_b_required": tier_b_required,
        "safety_status": safety_status,
        "reason": reason,
    }


def route_market_tasks(
    tasks: list[dict[str, Any]],
    *,
    max_total_usd: float | None = None,
    max_total_latency_ms: float | None = None,
    bucket_a_strict: bool = True,
    default_tier: str = "L3",
    default_gear: str = "cruise",
    caller_tier: str | None = None,
) -> dict[str, Any]:
    """Assign modalities to a batch of market tasks and enforce aggregate budgets."""
    if not isinstance(tasks, list):
        raise WireMeshPortalError(
            f"tasks must be a list of dicts, got {type(tasks).__name__}.",
            reason_code="INVALID_REQUEST",
        )
    norm_caller_tier = normalize_tier(caller_tier) if caller_tier is not None else None
    usd_budget = (
        _require_finite_non_neg_float(max_total_usd, "max_total_usd")
        if max_total_usd is not None
        else None
    )
    latency_budget = (
        _require_finite_non_neg_float(max_total_latency_ms, "max_total_latency_ms")
        if max_total_latency_ms is not None
        else None
    )

    assignments: list[dict[str, Any]] = []
    modality_counts: dict[str, int] = {m: 0 for m in MARKET_MODALITY_LADDER}
    tier_b_gated_tasks: list[str] = []
    total_latency_ms = 0.0
    total_cost_usd = 0.0

    for task in tasks:
        assigned = assign_task_modality(
            task,
            bucket_a_strict=bucket_a_strict,
            default_tier=default_tier,
            default_gear=default_gear,
            caller_tier=norm_caller_tier,
        )
        assignments.append(assigned)
        modality_counts[assigned["modality"]] += 1
        total_latency_ms += assigned["latency_ms"]
        total_cost_usd += assigned["cost_usd"]
        if assigned["tier_b_required"]:
            tier_b_gated_tasks.append(assigned["task_id"])

    total_latency_ms = round(total_latency_ms, 10)
    total_cost_usd = round(total_cost_usd, 12)

    if usd_budget is not None and total_cost_usd > usd_budget:
        raise WireMeshPortalError(
            f"Aggregate cost ${total_cost_usd} exceeds max_total_usd=${usd_budget}.",
            reason_code="MODALITY_BUDGET_EXCEEDED",
            detail={
                "total_cost_usd": total_cost_usd,
                "max_total_usd": usd_budget,
                "task_count": len(assignments),
            },
        )
    if latency_budget is not None and total_latency_ms > latency_budget:
        raise WireMeshPortalError(
            f"Aggregate latency {total_latency_ms}ms exceeds max_total_latency_ms={latency_budget}ms.",
            reason_code="MODALITY_BUDGET_EXCEEDED",
            detail={
                "total_latency_ms": total_latency_ms,
                "max_total_latency_ms": latency_budget,
                "task_count": len(assignments),
            },
        )

    return {
        "schema_version": MARKET_SCHEMA_VERSION,
        "assignments": assignments,
        "task_count": len(assignments),
        "total_latency_ms": total_latency_ms,
        "total_cost_usd": total_cost_usd,
        "modality_counts": modality_counts,
        "tier_b_gated_tasks": tier_b_gated_tasks,
    }


# ---------------------------------------------------------------------------
# Parity Check, Bench, & Telemetry
# ---------------------------------------------------------------------------


def _build_canonical_parity_vectors() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    positive_cases: list[dict[str, Any]] = []
    for tier in VALID_TIERS:
        for gear in VALID_GEARS:
            positive_cases.append(
                {
                    "tier": tier,
                    "gear": gear,
                    "files": 1,
                    "subsystems": 1,
                    "model": None,
                    "allow_system2_fallback": False,
                    "shared_contracts": False,
                    "risk_high": False,
                }
            )
    for files in (1, 2, 3, 20, 21):
        positive_cases.append(
            {
                "tier": "L3",
                "gear": "cruise",
                "files": files,
                "subsystems": 1,
                "model": None,
                "allow_system2_fallback": False,
                "shared_contracts": False,
                "risk_high": False,
            }
        )
    positive_cases.extend(
        [
            {
                "tier": "L2",
                "gear": "high",
                "files": 1,
                "subsystems": 2,
                "model": None,
                "allow_system2_fallback": False,
                "shared_contracts": False,
                "risk_high": False,
            },
            {
                "tier": "L2",
                "gear": "high",
                "files": 1,
                "subsystems": 1,
                "model": None,
                "allow_system2_fallback": False,
                "shared_contracts": True,
                "risk_high": False,
            },
            {
                "tier": "L1",
                "gear": "overdrive",
                "files": 1,
                "subsystems": 1,
                "model": None,
                "allow_system2_fallback": False,
                "shared_contracts": False,
                "risk_high": True,
            },
            {
                "tier": "L3",
                "gear": "eco",
                "files": 2,
                "subsystems": 1,
                "model": None,
                "allow_system2_fallback": True,
                "shared_contracts": False,
                "risk_high": False,
            },
            {
                "tier": "L0",
                "gear": "cruise",
                "files": 1,
                "subsystems": 1,
                "model": "gemini-4-neon-xhigh",
                "allow_system2_fallback": False,
                "shared_contracts": False,
                "risk_high": False,
            },
        ]
    )

    rejection_cases: list[dict[str, Any]] = [
        {"tier": "L0", "gear": "cruise", "files": 1, "subsystems": 1, "model": "claude-opus-4", "expected": "BANNED_MODEL"},
        {"tier": "L3", "gear": "cruise", "files": 1, "subsystems": 1, "model": "gemini-flash-lite", "expected": "BANNED_MODEL"},
        {"tier": "L3", "gear": "cruise", "files": 1, "subsystems": 1, "model": "hydrogen-fast", "expected": "BANNED_MODEL"},
        {"tier": "L1", "gear": "cruise", "files": 1, "subsystems": 1, "model": "gemini-4-neon-xhigh", "expected": "BANNED_MODEL"},
        {"tier": "L2", "gear": "cruise", "files": 1, "subsystems": 1, "model": "gemini-carbon-pro", "expected": "BANNED_MODEL"},
        {"tier": "L3", "gear": "cruise", "files": 1, "subsystems": 1, "model": "gemini-4-neon-xhigh", "expected": "BANNED_MODEL"},
        {"tier": "L4", "gear": "cruise", "files": 1, "subsystems": 1, "model": "gemini-4-neon-xhigh", "expected": "BANNED_MODEL"},
        {"tier": "L2", "gear": "cruise", "files": 1, "subsystems": 1, "model": "gemini-4-neon-high", "expected": "OUT_OF_TIER_RANGE"},
        {"tier": "L4", "gear": "cruise", "files": 1, "subsystems": 1, "model": "gemini-helium-high", "expected": "OUT_OF_TIER_RANGE"},
        {"tier": "L3", "gear": "cruise", "files": 1, "subsystems": 1, "model": "unknown-model-v1", "expected": "OUT_OF_TIER_RANGE"},
    ]
    return positive_cases, rejection_cases


def run_parity_check(repo_root: str | Path | None = None) -> dict[str, Any]:
    """Run canonical routing and model-rejection parity checks against native Blood when available."""
    root_path = Path(repo_root) if repo_root is not None else None
    exe, sha, resolve_reason = resolve_native_binary(root_path)
    native_available = exe is not None
    positive_cases, rejection_cases = _build_canonical_parity_vectors()
    mismatches: list[dict[str, Any]] = []
    cases_checked = 0
    python_self_check_ok = True

    for case in positive_cases:
        cases_checked += 1
        try:
            py_res = route_task_python(**case)
        except Exception as exc:
            python_self_check_ok = False
            mismatches.append(
                {
                    "case": case,
                    "engine": "python",
                    "reason": "python_unexpected_error",
                    "error": str(exc),
                }
            )
            continue

        if native_available and exe is not None:
            norm_model = case["model"].strip() if isinstance(case.get("model"), str) else None
            try:
                nat_payload, fallback_reason = _dispatch_native_route(
                    exe=exe,
                    norm_tier=normalize_tier(case["tier"]),
                    norm_gear=normalize_gear(case["gear"]),
                    file_count=case["files"],
                    subsystem_count=case["subsystems"],
                    trimmed_model=norm_model,
                    allow_system2_fallback=bool(case.get("allow_system2_fallback", False)),
                    shared_contracts=bool(case.get("shared_contracts", False)),
                    risk_high=bool(case.get("risk_high", False)),
                )
            except WireMeshPortalError as exc:
                mismatches.append(
                    {
                        "case": case,
                        "engine": "native_blood",
                        "reason": "native_unexpected_error",
                        "reason_code": exc.reason_code,
                        "error": str(exc),
                    }
                )
                continue
            if nat_payload is None:
                mismatches.append(
                    {
                        "case": case,
                        "reason": "native_unavailable_or_invalid",
                        "fallback_reason": fallback_reason,
                    }
                )
                continue
            diffs = {
                key: {"python": py_res.get(key), "native": nat_payload.get(key)}
                for key in _REQUIRED_ROUTE_KEYS
                if py_res.get(key) != nat_payload.get(key)
            }
            if diffs:
                mismatches.append({"case": case, "diffs": diffs})

    for rej in rejection_cases:
        cases_checked += 1
        expected_code = str(rej["expected"])
        kwargs = {k: v for k, v in rej.items() if k != "expected"}
        py_code: str | None = None
        try:
            route_task_python(**kwargs)
        except WireMeshPortalError as exc:
            py_code = exc.reason_code
        if py_code != expected_code:
            python_self_check_ok = False
            mismatches.append(
                {
                    "case": rej,
                    "engine": "python",
                    "expected_reason_code": expected_code,
                    "actual_reason_code": py_code,
                }
            )

        if native_available and exe is not None:
            nat_code: str | None = None
            nat_fallback = ""
            nat_payload: dict[str, Any] | None = None
            norm_model = kwargs["model"].strip() if isinstance(kwargs.get("model"), str) else None
            try:
                nat_payload, nat_fallback = _dispatch_native_route(
                    exe=exe,
                    norm_tier=normalize_tier(kwargs["tier"]),
                    norm_gear=normalize_gear(kwargs["gear"]),
                    file_count=kwargs["files"],
                    subsystem_count=kwargs["subsystems"],
                    trimmed_model=norm_model,
                    allow_system2_fallback=bool(kwargs.get("allow_system2_fallback", False)),
                    shared_contracts=bool(kwargs.get("shared_contracts", False)),
                    risk_high=bool(kwargs.get("risk_high", False)),
                )
            except WireMeshPortalError as exc:
                nat_code = exc.reason_code
            if nat_code != expected_code:
                entry: dict[str, Any] = {
                    "case": rej,
                    "engine": "native_blood",
                    "expected_reason_code": expected_code,
                    "actual_reason_code": nat_code,
                }
                if nat_code is None and nat_fallback:
                    entry["fallback_reason"] = nat_fallback
                elif nat_code is None and nat_payload is not None:
                    entry["reason"] = "native_unexpected_accept"
                mismatches.append(entry)

    if not native_available:
        parity_ok = False
        status = "native_unavailable"
    else:
        parity_ok = len(mismatches) == 0
        status = "ok" if parity_ok else "parity_mismatch"

    return {
        "status": status,
        "native_available": native_available,
        "parity_ok": parity_ok,
        "python_self_check_ok": python_self_check_ok,
        "cases_checked": cases_checked,
        "mismatches": mismatches,
        "binary_sha256": sha,
        "resolve_reason": resolve_reason,
    }


def run_bench(
    iterations: int = 100,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Benchmark deterministic routing evaluations using native Blood when available."""
    if isinstance(iterations, bool) or not isinstance(iterations, int) or iterations < 1:
        raise WireMeshPortalError(
            f"iterations must be an integer >= 1, got {iterations!r}.",
            reason_code="INVALID_REQUEST",
            detail={"field": "iterations", "value": repr(iterations)},
        )

    root_path = Path(repo_root) if repo_root is not None else None
    exe, sha, _ = resolve_native_binary(root_path)
    use_native = exe is not None
    engine = "native_blood" if use_native else "python_fallback"

    t0 = time.perf_counter()
    for i in range(iterations):
        tier = VALID_TIERS[i % len(VALID_TIERS)]
        gear = VALID_GEARS[i % len(VALID_GEARS)]
        files = (i % 25) + 1
        subsystems = 1 if (i % 5) else 2
        if use_native:
            res = route_task(
                tier=tier,
                gear=gear,
                files=files,
                subsystems=subsystems,
                repo_root=root_path,
            )
            if res.get("engine") != "native_blood":
                engine = str(res.get("engine", "python_fallback"))
        else:
            route_task_python(
                tier=tier,
                gear=gear,
                files=files,
                subsystems=subsystems,
            )
    elapsed_s = time.perf_counter() - t0
    elapsed_ms = elapsed_s * 1000.0
    ops_per_sec = round(iterations / max(elapsed_s, 1e-9), 2)

    execution_mode = "native_executed" if engine == "native_blood" else "python_fallback"
    attribution_state = "python_fallback" if engine == "python_fallback" else "route_selected"
    return {
        "iterations": iterations,
        "elapsed_ms": round(elapsed_ms, 4),
        "ops_per_sec": ops_per_sec,
        "engine": engine,
        "execution_mode": execution_mode,
        "attribution_state": attribution_state,
        "binary_sha256": sha,
    }


_NON_EFFECTIVE_TELEMETRY_ACTIONS: frozenset[str] = frozenset({
    "route",
    "route_select",
    "route_selected",
    "select",
    "bench",
    "benchmark",
    "run_bench",
    "parity",
    "verify_parity",
    "dry_run",
})
_FALLBACK_MANIFEST_REASONS: frozenset[str] = frozenset({
    "sums_manifest_mismatch",
    "sha256_mismatch",
    "sha256sums_missing",
    "sha256sums_entry_missing",
    "binary_not_found",
    "native_disabled",
})


def emit_wire_mesh_telemetry(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
    organ_id: str = ORGAN_ID,
) -> dict[str, Any]:
    """Build DecisionContractV1/DecisionEffectV1 and emit fail-open via octopus_ledger.

    Enforces fail-closed attribution honesty: Python fallbacks, manifest-mismatch
    fallbacks, and pure route-selection/benchmark actions without verified consumer
    execution are never recorded as ``EFFECTIVE``.
    """
    detail_dict: dict[str, Any] = dict(detail or {})
    engine = str(detail_dict.get("engine") or "").strip().lower()
    raw_exec_mode = str(detail_dict.get("execution_mode") or "").strip().lower()
    fallback_reason = str(detail_dict.get("fallback_reason") or "").strip().lower()
    norm_action = str(action or "").strip().lower()
    consumer_verified = bool(detail_dict.get("consumer_verified", False))

    is_python_fallback = (
        engine == "python_fallback"
        or raw_exec_mode == "python_fallback"
        or fallback_reason in _FALLBACK_MANIFEST_REASONS
        or (bool(fallback_reason) and engine != "native_blood")
    )
    is_pure_selection_or_bench = (
        norm_action in _NON_EFFECTIVE_TELEMETRY_ACTIONS
        or raw_exec_mode == "route_selected"
    ) and not consumer_verified

    is_effective = bool(effective) and not is_python_fallback and not is_pure_selection_or_bench
    if raw_exec_mode in ("route_selected", "native_executed", "python_fallback"):
        execution_mode = "python_fallback" if is_python_fallback else raw_exec_mode
    elif is_python_fallback:
        execution_mode = "python_fallback"
    elif engine == "native_blood" and consumer_verified:
        execution_mode = "native_executed"
    else:
        execution_mode = "route_selected"

    attribution_state = str(detail_dict.get("attribution_state") or execution_mode)
    if is_python_fallback and attribution_state == "native_executed":
        attribution_state = "python_fallback"

    detail_dict["execution_mode"] = execution_mode
    detail_dict["attribution_state"] = attribution_state
    detail_dict["effective"] = is_effective

    contract: dict[str, Any] = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect: dict[str, Any] = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if is_effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0 if is_effective else (0 if (is_python_fallback or is_pure_selection_or_bench) else 1),
        "execution_mode": execution_mode,
        "attribution_state": attribution_state,
        "behavioral_delta": {
            "changed": is_effective,
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    receipt: dict[str, Any] | None = None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
        receipt = record_organ_activation(
            organ_id,
            phase=f"wire_mesh:{action}",
            invoked=True,
            effective=is_effective,
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **detail_dict},
            ops_dir=eff_ops,
        )
    except Exception:
        receipt = None
    return {
        "decision_contract": contract,
        "decision_effect": effect,
        "receipt": receipt,
    }


__all__ = [
    "BUCKET_A_UNSAFE_ACTIONS",
    "CHILD_ONLY_BANNED_SUBSTRINGS",
    "MARKET_MODALITY_COSTS",
    "MARKET_MODALITY_LADDER",
    "MARKET_SCHEMA_VERSION",
    "MODALITY_BUDGET_COST",
    "MODALITY_BUDGET_MS",
    "ORGAN_ID",
    "SCHEMA_VERSION",
    "TIER_ALLOWED_MODELS",
    "TIER_GEAR_MODEL",
    "U64_MAX",
    "UNIVERSAL_BANNED_SUBSTRINGS",
    "VALID_GEARS",
    "VALID_MODALITIES",
    "VALID_TIERS",
    "VALID_TOPOLOGIES",
    "WireMeshPortalError",
    "assign_task_modality",
    "emit_wire_mesh_telemetry",
    "is_model_allowed_for_tier",
    "is_model_banned",
    "modality_budget_cost",
    "modality_budget_ms",
    "next_modality_tier",
    "normalize_gear",
    "normalize_tier",
    "probe_and_recover_wire_mesh_breaker",
    "route_market_tasks",
    "route_task",
    "route_task_python",
    "run_bench",
    "run_parity_check",
    "select_model_for_tier",
]
