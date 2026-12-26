"""Procedural Cerebellum (v3.5.0) — Unified Multi-Modal Trajectory Schema,
Compiler, SHA-256 Playbook Sealer, Drift Detector & Hosted Jev Vision Healer.

Honesty Ladder:
- Compiled steady-state playbooks execute locally at $0 token cost
  (`tokens_used == 0`, `estimated_cost_usd == 0.0`,
  `execution_tier == "local_deterministic_smartscript"`) targeting `<50ms` SLA.
- Drift escalation invokes a pluggable resolver supporting the hosted
  `jev-1.16.0` Vision API (`resolver_kind == "hosted_api"`,
  `model_id == "jev-1.16.0"`, TypeSafe Std 2027 hosted pricing:
  `$0.042/Mtok` input + `$0.0/Mtok` output).
  Jev is always a hosted API call, never local or zero-cost except cache hit.
"""

from __future__ import annotations

import copy
import hmac
import inspect
import json
import math
import os
import re
import tempfile
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    estimate_hosted_jev_cost_usd,
)

try:
    from fractalpus.cul.jev_vision_pyramid import load_png_rgb as _load_png_rgb
except Exception:  # pragma: no cover - optional fallback to grounding_cascade
    _load_png_rgb = None
from fractalpus.smartscripts._primitives import (
    CompilationGateError,
    InputParamSpec,
    SkillCondition,
    _canonical_json,
    _evaluate_condition,
    _infer_type_name,
    _matches_param_type,
    _sha256_hex,
    _slugify,
    _strict_equal,
    _utc_now_iso,
)

__all__ = [
    # Constants & Exceptions
    "CEREBELLUM_SCHEMA_VERSION",
    "VALID_ACTION_MODALITIES",
    "VALID_HYBRID_NODE_TIERS",
    "VALID_DESKTOP_ACTIONS",
    "VALID_BROWSER_ACTIONS",
    "VALID_CLI_ACTIONS",
    "VALID_FS_ACTIONS",
    "VALID_DRIFT_KINDS",
    "HOSTED_JEV_VISION_MODEL",
    "HOSTED_JEV_VISION_EXECUTION_KIND",
    "LOCAL_ANCHOR_RING_RESOLVER_KIND",
    "DEFAULT_ANCHOR_RING_MIN_CONFIDENCE",
    "DEFAULT_ANCHOR_RING_INNER_MAX_HAMMING",
    "DEFAULT_ANCHOR_RING_OUTER_MAX_HAMMING",
    "DEFAULT_ANCHOR_RING_SIBLING_TOLERANCE_MILLI",
    "JEV_INPUT_USD_PER_MTOK",
    "JEV_OUTPUT_USD_PER_MTOK",
    "DEFAULT_SLA_MS",
    "DEFAULT_LOCAL_REPLAY_SLA_MS",
    "CerebellumError",
    "TierBCompilationBlockedError",
    "PlaybookIntegrityError",
    "DriftDetectedError",
    # Anchors & Trajectory Schema
    "DesktopAnchor",
    "BrowserAnchor",
    "CliAnchor",
    "SubPlaybookAnchor",
    "HybridNodeAnchor",
    "TrajectoryStep",
    "ActionTrajectory",
    # Normalization, Fingerprinting, Tier-B Gate & Clustering
    "compute_dhash_hamming",
    "compute_anchor_ring_fingerprints",
    "populate_desktop_anchor_ring",
    "match_anchor_ring_candidates",
    "resolve_local_anchor_ring_drift",
    "normalize_trajectory",
    "compute_trajectory_fingerprint",
    "is_tier_b_blocked_step",
    "TrajectoryCluster",
    "cluster_trajectories",
    # Compiled Playbook & Compiler
    "PlaybookVerificationReceipt",
    "CompiledPlaybook",
    "PlaybookRegistry",
    "ProceduralCerebellumCompiler",
    # Drift Detection, Hosted Jev Vision Self-Healer & Replay Engine
    "DriftSignal",
    "DriftResolution",
    "HealProvenanceReceipt",
    "DriftResolver",
    "StepExecutor",
    "detect_step_drift",
    "HostedJevVisionDriftResolver",
    "GroundingCascadeDriftResolver",
    "ProceduralCerebellumEngine",
]

# ===========================================================================
# Constants & Exceptions
# ===========================================================================

CEREBELLUM_SCHEMA_VERSION: str = "3.5.0"
VALID_ACTION_MODALITIES: frozenset[str] = frozenset(
    {"desktop", "browser", "cli", "fs", "smartscript", "system1_judge", "system2_escalate"}
)
VALID_HYBRID_NODE_TIERS: frozenset[str] = frozenset(
    {"local_code", "system1_jev", "system2_escalate"}
)
VALID_DESKTOP_ACTIONS: frozenset[str] = frozenset(
    {
        "click",
        "double_click",
        "right_click",
        "type",
        "hotkey",
        "drag",
        "scroll",
        "invoke",
        "focus_window",
        "assert",
    }
)
VALID_BROWSER_ACTIONS: frozenset[str] = frozenset(
    {
        "navigate",
        "click",
        "type",
        "press",
        "scroll",
        "select",
        "assert_dom",
        "wait_selector",
    }
)
VALID_CLI_ACTIONS: frozenset[str] = frozenset({"exec", "assert_exit", "assert_stdout"})
VALID_FS_ACTIONS: frozenset[str] = frozenset(
    {"fs_read", "fs_write", "fs_list", "fs_stat", "data_transfer"}
)
VALID_DRIFT_KINDS: frozenset[str] = frozenset(
    {
        "missing_selector",
        "missing_uia_node",
        "pixel_hash_delta",
        "postcondition_mismatch",
        "window_mismatch",
        "url_mismatch",
        "timeout",
        "execution_error",
    }
)

HOSTED_JEV_VISION_MODEL: str = HOSTED_JEV_MODEL_ID
HOSTED_JEV_VISION_EXECUTION_KIND: str = "hosted_api"
LOCAL_ANCHOR_RING_RESOLVER_KIND: str = "local_anchor_ring"
DEFAULT_ANCHOR_RING_MIN_CONFIDENCE: float = 0.72
DEFAULT_ANCHOR_RING_INNER_MAX_HAMMING: int = 16
DEFAULT_ANCHOR_RING_OUTER_MAX_HAMMING: int = 20
DEFAULT_ANCHOR_RING_SIBLING_TOLERANCE_MILLI: int = 90
JEV_INPUT_USD_PER_MTOK: float = TYPESAFE_STD_2027_INPUT_USD_PER_1M
JEV_OUTPUT_USD_PER_MTOK: float = TYPESAFE_STD_2027_OUTPUT_USD_PER_1M
DEFAULT_SLA_MS: float = 50.0
DEFAULT_LOCAL_REPLAY_SLA_MS: float = 40.0

_VALID_ACTIONS_BY_MODALITY: dict[str, frozenset[str]] = {
    "desktop": VALID_DESKTOP_ACTIONS,
    "browser": VALID_BROWSER_ACTIONS,
    "cli": VALID_CLI_ACTIONS,
    "fs": VALID_FS_ACTIONS,
    "smartscript": frozenset({"invoke", "call", "replay", "run"}),
    "system1_judge": frozenset({"judge", "classify", "extract", "verify", "ground", "evaluate"}),
    "system2_escalate": frozenset({"escalate", "plan", "heal", "solve", "recover"}),
}

_TEMPLATE_TOKEN_RE = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_.-]*)\}\}")
_HEX_RE = re.compile(r"^[0-9a-f]+$")
_SHORT_FLAG_RE = re.compile(r"^-[A-Za-z][A-Za-z0-9]*$")
_DATA_IMAGE_RE = re.compile(r"data\s*:\s*image/", re.IGNORECASE)

_WIN_USER_PATH_RE = re.compile(r"[A-Za-z]:[/\\]Users[/\\][^/\\\s'\"]+")
_MAC_USER_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.-])/Users/[^/\s'\"]+")
_LINUX_HOME_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.-])/home/[^/\s'\"]+")

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-[A-Za-z0-9_-]{6,}\b"), "<REDACTED>"),
    (re.compile(r"\bAIza[A-Za-z0-9_-]{6,}\b"), "<REDACTED>"),
    (re.compile(r"\bghp_[A-Za-z0-9]{6,}\b"), "<REDACTED>"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{6,}\b"), "<REDACTED>"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{4,}"), r"\1<REDACTED>"),
)

_SENSITIVE_KEY_NAMES: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "token",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "auth_token",
        "authorization",
        "client_secret",
        "private_key",
        "bearer",
        "cvv",
        "cvc",
        "card_number",
    }
)

_TIER_B_PAYMENT_RE = re.compile(
    r"\b("
    r"payment|payments|billing|checkout|"
    r"credit[\s_-]*card|debit[\s_-]*card|card[\s_-]*number|"
    r"cvv|cvc|stripe|paypal|wire[\s_-]*transfer|"
    r"submit[\s_-]*payment|pay[\s_-]*now|place[\s_-]*order|bank[\s_-]*transfer"
    r")\b",
    re.IGNORECASE,
)

_TIER_B_DESTRUCTIVE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"\brm\s+-(?:[a-z]*r[a-z]*f|[a-z]*f[a-z]*r)[a-z]*\b", re.IGNORECASE),
        "destructive_delete_rm_rf",
    ),
    (
        re.compile(r"\bgit\s+push\b.*(?:\s|^)(?:--force(?:-with-lease)?|-f)(?:\s|$)", re.IGNORECASE),
        "destructive_git_force_push",
    ),
    (re.compile(r"\bforce[\s_-]*push\b", re.IGNORECASE), "destructive_force_push"),
    (re.compile(r"(?:^|\s)--no-verify(?:\s|$)", re.IGNORECASE), "hook_bypass_no_verify"),
    (re.compile(r"\bgit\s+reset\s+--hard\b", re.IGNORECASE), "destructive_git_reset_hard"),
    (
        re.compile(r"\b(?:drop\s+table|drop\s+database|truncate\s+table)\b", re.IGNORECASE),
        "destructive_sql_statement",
    ),
    (
        re.compile(r"\bdelete[\s_-]+(?:account|database|repo|repository|production|cluster|bucket)\b", re.IGNORECASE),
        "destructive_delete_target",
    ),
    (
        re.compile(r"\b(?:rmdir\s+/s|remove-item\b.*-recurse|shutil\.rmtree)\b", re.IGNORECASE),
        "destructive_recursive_delete",
    ),
    (re.compile(r"\bshell\s*=\s*true\b", re.IGNORECASE), "unsafe_shell_true"),
)

_TIER_B_AUTH_WALL_RE = re.compile(
    r"\b("
    r"mfa|2fa|totp|otp|"
    r"one[\s_-]*time[\s_-]*(?:code|password|pin)|"
    r"two[\s_-]*factor|multi[\s_-]*factor|authenticator[\s_-]*code|"
    r"captcha|recaptcha|hcaptcha|turnstile|"
    r"verify[\s_-]*(?:you[\s_-]*are[\s_-]*)?human|"
    r"anti[\s_-]*bot|proof[\s_-]*of[\s_-]*work"
    r")\b",
    re.IGNORECASE,
)

_DESKTOP_PATCHABLE_FIELDS: frozenset[str] = frozenset(
    {
        "uia_automation_id",
        "uia_name",
        "uia_control_type",
        "uia_path",
        "window_title_pattern",
        "pixel_hash_anchor",
        "roi_norm_milli",
        "max_pixel_hamming",
        "inner_ring_dhash",
        "outer_ring_dhash",
        "sibling_offsets",
    }
)
_BROWSER_PATCHABLE_FIELDS: frozenset[str] = frozenset(
    {
        "css_selector",
        "ax_role",
        "ax_name",
        "data_testid",
        "url_pattern",
        "dom_assertion",
        "pixel_hash_anchor",
        "max_pixel_hamming",
    }
)
_CLI_PATCHABLE_FIELDS: frozenset[str] = frozenset(
    {
        "cwd_pattern",
        "stdout_contains",
        "stdout_regex",
        "expected_exit_code",
    }
)


class CerebellumError(ValueError):
    """Base error for Procedural Cerebellum validation and runtime failures."""


class TierBCompilationBlockedError(CompilationGateError):
    """Raised when a step violates Tier-B autonomous compilation guardrails."""


class PlaybookIntegrityError(CerebellumError):
    """Raised when a compiled playbook fails SHA-256 seal integrity checks."""


class DriftDetectedError(CerebellumError):
    """Raised when a replay step drifts from its sealed anchor or postcondition."""

    def __init__(self, signal: DriftSignal, message: str | None = None) -> None:
        self.signal = signal
        super().__init__(message or f"Drift detected at step {signal.step_index}: {signal.drift_kind} ({signal.reason})")


# ===========================================================================
# Internal Validation & Redaction Helpers
# ===========================================================================


def _require_exact_int(value: Any, name: str, *, minimum: int | None = None, maximum: int | None = None) -> int:
    if type(value) is not int:
        raise CerebellumError(f"{name} must be an exact non-bool int, got {value!r}")
    if minimum is not None and value < minimum:
        raise CerebellumError(f"{name} must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise CerebellumError(f"{name} must be <= {maximum}, got {value}")
    return value


def _validate_roi_norm_milli(value: Any) -> tuple[int, int, int, int] | None:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        raise CerebellumError(
            f"roi_norm_milli must be a 4-element sequence of ints in 0..1000, got {value!r}"
        )
    coords = tuple(
        _require_exact_int(coord, f"roi_norm_milli[{idx}]", minimum=0, maximum=1000)
        for idx, coord in enumerate(value)
    )
    return (coords[0], coords[1], coords[2], coords[3])


def _contains_host_user_path(text: str) -> bool:
    return bool(
        _WIN_USER_PATH_RE.search(text)
        or _MAC_USER_PATH_RE.search(text)
        or _LINUX_HOME_PATH_RE.search(text)
    )


def _validate_pixel_hash_anchor(value: str) -> str:
    if not isinstance(value, str):
        raise CerebellumError(f"pixel_hash_anchor must be a string, got {type(value).__name__}")
    stripped = value.strip()
    if not stripped:
        return ""
    if _DATA_IMAGE_RE.search(stripped):
        raise CerebellumError("pixel_hash_anchor must not contain raw image data URIs")
    if _contains_host_user_path(stripped):
        raise CerebellumError("pixel_hash_anchor must not contain host user paths")
    return stripped


def _validate_sibling_offsets(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise CerebellumError(
            f"sibling_offsets must be a sequence of mappings, got {type(value).__name__}"
        )
    normalized: list[dict[str, Any]] = []
    for idx, entry in enumerate(value):
        if not isinstance(entry, Mapping):
            raise CerebellumError(
                f"sibling_offsets[{idx}] must be a mapping, got {type(entry).__name__}"
            )
        raw_dx = entry.get("dx_milli", 0)
        raw_dy = entry.get("dy_milli", 0)
        if isinstance(raw_dx, bool) or not isinstance(raw_dx, (int, float)):
            raise CerebellumError(f"sibling_offsets[{idx}].dx_milli must be numeric, got {raw_dx!r}")
        if isinstance(raw_dy, bool) or not isinstance(raw_dy, (int, float)):
            raise CerebellumError(f"sibling_offsets[{idx}].dy_milli must be numeric, got {raw_dy!r}")
        dx = max(-1000, min(1000, int(round(float(raw_dx)))))
        dy = max(-1000, min(1000, int(round(float(raw_dy)))))
        item: dict[str, Any] = {"dx_milli": dx, "dy_milli": dy}
        role = entry.get("role")
        if isinstance(role, str) and role.strip():
            item["role"] = _redact_string(role.strip())
        label = entry.get("label")
        if isinstance(label, str) and label.strip():
            item["label"] = _redact_string(label.strip())
        dhash = entry.get("dhash")
        if isinstance(dhash, str) and dhash.strip():
            item["dhash"] = _validate_pixel_hash_anchor(dhash)
        normalized.append(item)
    return normalized


def _redact_sibling_offsets(offsets: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    for entry in offsets:
        item = copy.deepcopy(dict(entry))
        item.pop("dhash", None)
        cleaned.append(item)
    return cleaned


def _redact_string(text: str) -> str:
    out = _WIN_USER_PATH_RE.sub("<USER_HOME>", text)
    out = _MAC_USER_PATH_RE.sub("<USER_HOME>", out)
    out = _LINUX_HOME_PATH_RE.sub("<USER_HOME>", out)
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def _is_sensitive_key(key: str) -> bool:
    norm = key.strip().lower().replace("-", "_")
    return norm in _SENSITIVE_KEY_NAMES


def _redact_value(value: Any, *, redact_all_strings: bool = False) -> Any:
    if isinstance(value, str):
        if redact_all_strings:
            return "<REDACTED>" if value else ""
        return _redact_string(value)
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if isinstance(v, str) and _is_sensitive_key(key_str) and v and not _TEMPLATE_TOKEN_RE.fullmatch(v):
                result[key_str] = "<REDACTED>"
            else:
                result[key_str] = _redact_value(
                    v,
                    redact_all_strings=redact_all_strings or _is_sensitive_key(key_str),
                )
        return result
    if isinstance(value, list):
        return [_redact_value(item, redact_all_strings=redact_all_strings) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(item, redact_all_strings=redact_all_strings) for item in value)
    return copy.deepcopy(value)


def _has_shell_true_flag(value: Any) -> bool:
    if isinstance(value, Mapping):
        for k, v in value.items():
            if isinstance(k, str) and k.strip().lower() == "shell" and v is True:
                return True
            if _has_shell_true_flag(v):
                return True
    elif isinstance(value, (list, tuple)):
        for item in value:
            if _has_shell_true_flag(item):
                return True
    return False


def _normalize_executable(raw: str) -> str:
    base = re.split(r"[/\\]", raw.strip())[-1].lower()
    if base.endswith(".exe"):
        base = base[:-4]
    return base


def _compute_argv_shape(args: Sequence[str]) -> list[str]:
    shape: list[str] = []
    for raw in args:
        token = str(raw)
        if token.startswith("--"):
            shape.append(token.split("=", 1)[0])
        elif _SHORT_FLAG_RE.fullmatch(token):
            shape.append(token)
        elif token.startswith("-") and "=" in token and not token.startswith("-="):
            shape.append(token.split("=", 1)[0])
        else:
            shape.append("<ARG>")
    return shape


def _collect_strings(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        if value:
            out.append(value)
    elif isinstance(value, Mapping):
        for k, v in value.items():
            out.append(str(k))
            _collect_strings(v, out)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_strings(item, out)


def _traverse_mapping(root: Any, parts: Sequence[str]) -> tuple[bool, Any]:
    current = root
    for part in parts:
        if isinstance(current, Mapping):
            if part not in current:
                return False, None
            current = current[part]
        elif isinstance(current, list) and part.isdigit():
            idx = int(part)
            if idx < 0 or idx >= len(current):
                return False, None
            current = current[idx]
        else:
            return False, None
    return True, current


def _resolve_template_key(
    key: str,
    context: Mapping[str, Any],
    *,
    inputs_map: Mapping[str, Any] | None = None,
    outputs_map: Mapping[str, Any] | None = None,
    step_outputs: Sequence[Mapping[str, Any]] = (),
) -> tuple[bool, Any]:
    if key in context:
        return True, context[key]
    parts = key.split(".")
    head = parts[0]
    if head == "inputs" and len(parts) >= 2 and inputs_map is not None:
        return _traverse_mapping(inputs_map, parts[1:])
    if head == "outputs" and len(parts) >= 2 and outputs_map is not None:
        return _traverse_mapping(outputs_map, parts[1:])
    if head == "steps" and len(parts) >= 3 and parts[1].isdigit():
        idx = int(parts[1])
        if 0 <= idx < len(step_outputs):
            entry = step_outputs[idx]
            if isinstance(entry, Mapping):
                if parts[2] == "outputs":
                    inner = entry.get("outputs")
                    if isinstance(inner, Mapping):
                        if len(parts) == 3:
                            return True, inner
                        return _traverse_mapping(inner, parts[3:])
                    if len(parts) == 3:
                        return True, entry
                    return _traverse_mapping(entry, parts[3:])
                return _traverse_mapping(entry, parts[2:])
        return False, None
    if len(parts) >= 2:
        return _traverse_mapping(context, parts)
    return False, None


def _build_template_context(
    inputs: Mapping[str, Any],
    step_outputs: Sequence[Mapping[str, Any]] = (),
    outputs: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    inputs_map = copy.deepcopy(dict(inputs))
    outputs_map: dict[str, Any] = {}
    flat_context: dict[str, Any] = {}
    for entry in step_outputs:
        if isinstance(entry, Mapping):
            inner = entry.get("outputs")
            if isinstance(inner, Mapping):
                inner_copy = copy.deepcopy(dict(inner))
                outputs_map.update(inner_copy)
                flat_context.update(inner_copy)
            else:
                entry_copy = copy.deepcopy(dict(entry))
                outputs_map.update(entry_copy)
                flat_context.update(entry_copy)
    if isinstance(outputs, Mapping):
        out_copy = copy.deepcopy(dict(outputs))
        outputs_map.update(out_copy)
        flat_context.update(out_copy)
    flat_context.update(inputs_map)
    return flat_context, inputs_map, outputs_map


def _substitute_template_str(
    template: str,
    context: Mapping[str, Any],
    *,
    inputs_map: Mapping[str, Any] | None = None,
    outputs_map: Mapping[str, Any] | None = None,
    step_outputs: Sequence[Mapping[str, Any]] = (),
    defer_missing_steps: bool = False,
) -> str:
    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        found, val = _resolve_template_key(
            key,
            context,
            inputs_map=inputs_map,
            outputs_map=outputs_map,
            step_outputs=step_outputs,
        )
        if not found:
            if defer_missing_steps and key.startswith("steps."):
                return match.group(0)
            raise KeyError(f"missing template input key {key!r}")
        return str(val)

    return _TEMPLATE_TOKEN_RE.sub(_replace, template)


def _substitute_template_value(
    value: Any,
    context: Mapping[str, Any],
    *,
    inputs_map: Mapping[str, Any] | None = None,
    outputs_map: Mapping[str, Any] | None = None,
    step_outputs: Sequence[Mapping[str, Any]] = (),
    defer_missing_steps: bool = False,
) -> Any:
    if isinstance(value, str):
        full_match = _TEMPLATE_TOKEN_RE.fullmatch(value)
        if full_match is not None:
            key = full_match.group(1)
            found, val = _resolve_template_key(
                key,
                context,
                inputs_map=inputs_map,
                outputs_map=outputs_map,
                step_outputs=step_outputs,
            )
            if not found:
                if defer_missing_steps and key.startswith("steps."):
                    return value
                raise KeyError(f"missing template input key {key!r}")
            return copy.deepcopy(val)
        return _substitute_template_str(
            value,
            context,
            inputs_map=inputs_map,
            outputs_map=outputs_map,
            step_outputs=step_outputs,
            defer_missing_steps=defer_missing_steps,
        )
    if isinstance(value, dict):
        return {
            k: _substitute_template_value(
                v,
                context,
                inputs_map=inputs_map,
                outputs_map=outputs_map,
                step_outputs=step_outputs,
                defer_missing_steps=defer_missing_steps,
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [
            _substitute_template_value(
                item,
                context,
                inputs_map=inputs_map,
                outputs_map=outputs_map,
                step_outputs=step_outputs,
                defer_missing_steps=defer_missing_steps,
            )
            for item in value
        ]
    return copy.deepcopy(value)


def _render_single_step(
    step: TrajectoryStep,
    inputs: Mapping[str, Any],
    step_outputs: Sequence[Mapping[str, Any]] = (),
    outputs: Mapping[str, Any] | None = None,
    *,
    defer_missing_steps: bool = False,
) -> TrajectoryStep:
    flat_ctx, inputs_map, outputs_map = _build_template_context(inputs, step_outputs, outputs)
    copy_step = copy.deepcopy(step)
    copy_step.params = _substitute_template_value(
        copy_step.params,
        flat_ctx,
        inputs_map=inputs_map,
        outputs_map=outputs_map,
        step_outputs=step_outputs,
        defer_missing_steps=defer_missing_steps,
    )
    if copy_step.browser_anchor is not None and copy_step.browser_anchor.url_pattern:
        copy_step.browser_anchor.url_pattern = _substitute_template_str(
            copy_step.browser_anchor.url_pattern,
            flat_ctx,
            inputs_map=inputs_map,
            outputs_map=outputs_map,
            step_outputs=step_outputs,
            defer_missing_steps=defer_missing_steps,
        )
    if copy_step.cli_anchor is not None:
        copy_step.cli_anchor.argv = [
            _substitute_template_str(
                arg,
                flat_ctx,
                inputs_map=inputs_map,
                outputs_map=outputs_map,
                step_outputs=step_outputs,
                defer_missing_steps=defer_missing_steps,
            )
            for arg in copy_step.cli_anchor.argv
        ]
        if copy_step.cli_anchor.cwd_pattern:
            copy_step.cli_anchor.cwd_pattern = _substitute_template_str(
                copy_step.cli_anchor.cwd_pattern,
                flat_ctx,
                inputs_map=inputs_map,
                outputs_map=outputs_map,
                step_outputs=step_outputs,
                defer_missing_steps=defer_missing_steps,
            )
    if copy_step.desktop_anchor is not None and copy_step.desktop_anchor.window_title_pattern:
        copy_step.desktop_anchor.window_title_pattern = _substitute_template_str(
            copy_step.desktop_anchor.window_title_pattern,
            flat_ctx,
            inputs_map=inputs_map,
            outputs_map=outputs_map,
            step_outputs=step_outputs,
            defer_missing_steps=defer_missing_steps,
        )
    if copy_step.sub_playbook_anchor is not None and copy_step.sub_playbook_anchor.input_bindings:
        copy_step.sub_playbook_anchor.input_bindings = _substitute_template_value(
            copy_step.sub_playbook_anchor.input_bindings,
            flat_ctx,
            inputs_map=inputs_map,
            outputs_map=outputs_map,
            step_outputs=step_outputs,
            defer_missing_steps=defer_missing_steps,
        )
    if copy_step.hybrid_anchor is not None and copy_step.hybrid_anchor.prompt_template:
        copy_step.hybrid_anchor.prompt_template = _substitute_template_str(
            copy_step.hybrid_anchor.prompt_template,
            flat_ctx,
            inputs_map=inputs_map,
            outputs_map=outputs_map,
            step_outputs=step_outputs,
            defer_missing_steps=defer_missing_steps,
        )
    return copy_step


def _matches_schema_type(value: Any, type_spec: str) -> bool:
    norm = type_spec.strip().lower()
    if norm == "any":
        return True
    if norm == "none":
        return value is None
    if norm in {"str", "string"}:
        return isinstance(value, str)
    if norm in {"int", "integer"}:
        return isinstance(value, int) and not isinstance(value, bool)
    if norm in {"float", "number"}:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if norm in {"bool", "boolean"}:
        return isinstance(value, bool)
    if norm in {"list", "array"}:
        return isinstance(value, list)
    if norm in {"dict", "object"}:
        return isinstance(value, dict)
    return _matches_param_type(value, norm)


def _validate_expected_schema(
    data: Mapping[str, Any],
    expected_schema: Mapping[str, Any],
) -> tuple[bool, list[str]]:
    if not expected_schema:
        return True, []
    if not isinstance(data, Mapping):
        return False, [f"expected mapping outputs, got {type(data).__name__}"]
    violations: list[str] = []
    for field_name, spec in expected_schema.items():
        key = str(field_name)
        if isinstance(spec, str):
            if key not in data:
                violations.append(f"schema field {key!r} missing")
                continue
            if not _matches_schema_type(data[key], spec):
                violations.append(
                    f"schema field {key!r} expected type {spec!r}, got {type(data[key]).__name__}"
                )
        elif isinstance(spec, Mapping):
            required = bool(spec.get("required", True))
            if key not in data:
                if required:
                    violations.append(f"schema field {key!r} missing")
                continue
            val = data[key]
            spec_type = spec.get("type")
            if isinstance(spec_type, str) and spec_type.strip():
                if not _matches_schema_type(val, spec_type):
                    violations.append(
                        f"schema field {key!r} expected type {spec_type!r}, got {type(val).__name__}"
                    )
                    continue
            allowed = spec.get("allowed_values")
            if isinstance(allowed, (list, tuple, set)):
                if not any(_strict_equal(val, item) for item in allowed):
                    violations.append(
                        f"schema field {key!r}={val!r} not in allowed_values {list(allowed)!r}"
                    )
        else:
            violations.append(f"schema field {key!r} has unsupported spec {spec!r}")
    return (len(violations) == 0), violations


def _evaluate_step_postconditions(
    step: TrajectoryStep,
    inputs: Mapping[str, Any],
    outputs: Mapping[str, Any],
) -> list[str]:
    violations: list[str] = []
    if not step.postconditions:
        return violations
    eval_ctx = {
        "inputs": copy.deepcopy(dict(inputs)),
        "outputs": copy.deepcopy(dict(outputs)),
    }
    for cond in step.postconditions:
        cond_ok, cond_err = _evaluate_condition(cond, eval_ctx)
        if not cond_ok:
            violations.append(f"{cond.name}: {cond_err}")
    return violations


def _extract_call_usage(raw: Mapping[str, Any], *, is_jev: bool = False) -> tuple[int, float]:
    raw_in = raw.get("input_tokens")
    raw_out = raw.get("output_tokens")
    in_tok = int(raw_in) if type(raw_in) is int and raw_in >= 0 else 0
    out_tok = int(raw_out) if type(raw_out) is int and raw_out >= 0 else 0
    raw_total = raw.get("tokens_used")
    if type(raw_total) is int and raw_total >= 0:
        total_tok = raw_total
    else:
        total_tok = in_tok + out_tok
    raw_cost = raw.get("estimated_cost_usd")
    if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool) and float(raw_cost) >= 0.0:
        cost_usd = float(raw_cost)
    elif is_jev:
        if in_tok > 0 or out_tok > 0:
            cost_usd = _estimate_jev_cost_usd(in_tok, out_tok)
        elif total_tok > 0:
            cost_usd = _estimate_jev_cost_usd(total_tok, 0)
        else:
            cost_usd = 0.0
    else:
        cost_usd = 0.0
    return total_tok, cost_usd


def _invoke_system2_escalator(
    escalator: Any,
    step: TrajectoryStep,
    inputs: dict[str, Any],
    outputs: dict[str, Any],
    escalation_ctx: dict[str, Any],
) -> Mapping[str, Any]:
    try:
        sig = inspect.signature(escalator)
    except (TypeError, ValueError):
        sig = None
    if sig is not None:
        params = list(sig.parameters.values())
        accepts_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        positional = [
            p
            for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        if accepts_varargs or len(positional) >= 4:
            raw = escalator(step, inputs, outputs, escalation_ctx)
        else:
            raw = escalator(step, inputs, outputs)
    else:
        try:
            raw = escalator(step, inputs, outputs, escalation_ctx)
        except TypeError:
            raw = escalator(step, inputs, outputs)
    return raw if isinstance(raw, Mapping) else {}


def _pattern_matches_observed(pattern: str, observed: str) -> bool:
    if not pattern:
        return True
    if pattern in observed:
        return True
    try:
        return re.search(pattern, observed) is not None
    except re.error:
        return False


def _atomic_write_json(target: Path, payload: Mapping[str, Any]) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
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


def _infer_common_param_type(values: Sequence[Any]) -> str:
    if not values:
        return "str"
    inferred = [_infer_type_name(v) for v in values]
    if any(t is None for t in inferred):
        raise CompilationGateError(f"Cannot infer parameter type for values: {values!r}")
    unique = set(inferred)
    if unique == {"bool"}:
        return "bool"
    if "bool" in unique:
        raise CompilationGateError(f"Incompatible bool/non-bool values: {values!r}")
    if unique == {"int"}:
        return "int"
    if unique <= {"int", "float"}:
        return "float"
    if unique == {"str"}:
        return "str"
    if unique == {"list"}:
        return "list"
    if unique == {"dict"}:
        return "dict"
    raise CompilationGateError(f"Incompatible varying parameter types {sorted(unique)} for values: {values!r}")


def _try_match_string_template(values: list[str], trajectories: Sequence[ActionTrajectory]) -> str | None:
    if not values or not trajectories:
        return None
    common_keys = set(trajectories[0].inputs.keys())
    for traj in trajectories[1:]:
        common_keys &= set(traj.inputs.keys())

    candidates: list[str] = []
    for key in sorted(common_keys):
        valid = True
        for traj in trajectories:
            raw = traj.inputs[key]
            if isinstance(raw, (bool, dict, list)) or raw is None or not str(raw):
                valid = False
                break
        if valid:
            candidates.append(key)

    for key in candidates:
        token = f"{{{{{key}}}}}"
        templated: list[str] = []
        matched_any = False
        for val, traj in zip(values, trajectories):
            needle = str(traj.inputs[key])
            if needle in val:
                matched_any = True
                templated.append(val.replace(needle, token))
            else:
                templated.append(val)
        if matched_any and all(t == templated[0] for t in templated[1:]):
            if templated[0] == token and any(not isinstance(traj.inputs[key], str) for traj in trajectories):
                continue
            return templated[0]

    if len(candidates) > 1:
        ordered = sorted(
            candidates,
            key=lambda k: len(str(trajectories[0].inputs[k])),
            reverse=True,
        )
        templated = list(values)
        substituted_any = False
        for key in ordered:
            token = f"{{{{{key}}}}}"
            if all(str(traj.inputs[key]) in cur for cur, traj in zip(templated, trajectories)):
                templated = [
                    cur.replace(str(traj.inputs[key]), token)
                    for cur, traj in zip(templated, trajectories)
                ]
                substituted_any = True
        if substituted_any and all(t == templated[0] for t in templated[1:]):
            bare_non_str = any(
                templated[0] == f"{{{{{key}}}}}"
                and any(not isinstance(traj.inputs[key], str) for traj in trajectories)
                for key in ordered
            )
            if not bare_non_str:
                return templated[0]

    return None


def _expected_anchor_dict(step: TrajectoryStep) -> dict[str, Any]:
    if step.modality == "desktop" and step.desktop_anchor is not None:
        data = step.desktop_anchor.to_dict()
        if step.sensitive_redacted:
            data["pixel_hash_anchor"] = ""
            data["inner_ring_dhash"] = ""
            data["outer_ring_dhash"] = ""
            data["sibling_offsets"] = _redact_sibling_offsets(data.get("sibling_offsets") or [])
        return data
    if step.modality == "browser" and step.browser_anchor is not None:
        data = step.browser_anchor.to_dict()
        if step.sensitive_redacted:
            data["pixel_hash_anchor"] = ""
        return data
    if step.modality == "cli" and step.cli_anchor is not None:
        return step.cli_anchor.to_dict()
    return {}


def _sanitize_observed_state(observed: Mapping[str, Any]) -> dict[str, Any]:
    sanitized: dict[str, Any] = {}
    for raw_k, raw_v in observed.items():
        key = str(raw_k)
        if key.lower() in {
            "image",
            "image_bytes",
            "screenshot",
            "screenshot_bytes",
            "raw_bytes",
            "frame_bytes",
            "frame_rgb",
            "data_uri",
        }:
            continue
        if isinstance(raw_v, (bytes, bytearray)):
            continue
        if isinstance(raw_v, str) and _DATA_IMAGE_RE.search(raw_v):
            continue
        sanitized[key] = _redact_value(raw_v)
    return sanitized


def _estimate_jev_cost_usd(input_tokens: int, output_tokens: int) -> float:
    cost = estimate_hosted_jev_cost_usd(max(0, input_tokens), max(0, output_tokens))
    return 0.0 if cost is None else float(cost)


def _apply_anchor_patch(
    step: TrajectoryStep,
    patch: Mapping[str, Any],
) -> tuple[TrajectoryStep, dict[str, Any]]:
    patched = copy.deepcopy(step)
    diff: dict[str, Any] = {}

    if patched.modality == "desktop":
        anchor = patched.desktop_anchor if patched.desktop_anchor is not None else DesktopAnchor()
        for field_name, new_val in patch.items():
            if field_name not in _DESKTOP_PATCHABLE_FIELDS:
                continue
            if field_name in {"pixel_hash_anchor", "inner_ring_dhash", "outer_ring_dhash"}:
                val: Any = _validate_pixel_hash_anchor(str(new_val))
            elif field_name == "roi_norm_milli":
                val = _validate_roi_norm_milli(new_val)
            elif field_name == "max_pixel_hamming":
                val = _require_exact_int(new_val, "max_pixel_hamming", minimum=0)
            elif field_name == "sibling_offsets":
                val = _validate_sibling_offsets(new_val)
            elif field_name == "uia_path":
                if not isinstance(new_val, (list, tuple)):
                    raise CerebellumError("uia_path patch must be a list of strings")
                val = [str(item) for item in new_val]
            else:
                val = str(new_val)
            old_val = getattr(anchor, field_name)
            if not _strict_equal(old_val, val):
                setattr(anchor, field_name, val)
                diff[field_name] = {
                    "old": list(old_val) if isinstance(old_val, tuple) else copy.deepcopy(old_val),
                    "new": list(val) if isinstance(val, tuple) else copy.deepcopy(val),
                }
        patched.desktop_anchor = anchor

    elif patched.modality == "browser":
        anchor = patched.browser_anchor if patched.browser_anchor is not None else BrowserAnchor()
        for field_name, new_val in patch.items():
            if field_name not in _BROWSER_PATCHABLE_FIELDS:
                continue
            if field_name == "pixel_hash_anchor":
                val = _validate_pixel_hash_anchor(str(new_val))
            elif field_name == "max_pixel_hamming":
                val = _require_exact_int(new_val, "max_pixel_hamming", minimum=0)
            elif field_name == "dom_assertion":
                if not isinstance(new_val, Mapping):
                    raise CerebellumError("dom_assertion patch must be a dict")
                val = copy.deepcopy(dict(new_val))
            else:
                val = str(new_val)
            old_val = getattr(anchor, field_name)
            if not _strict_equal(old_val, val):
                setattr(anchor, field_name, val)
                diff[field_name] = {
                    "old": copy.deepcopy(old_val),
                    "new": copy.deepcopy(val),
                }
        patched.browser_anchor = anchor

    elif patched.modality == "cli":
        anchor = patched.cli_anchor if patched.cli_anchor is not None else CliAnchor()
        for field_name, new_val in patch.items():
            if field_name not in _CLI_PATCHABLE_FIELDS:
                continue
            if field_name == "expected_exit_code":
                val = _require_exact_int(new_val, "expected_exit_code")
            else:
                val = str(new_val)
            old_val = getattr(anchor, field_name)
            if not _strict_equal(old_val, val):
                setattr(anchor, field_name, val)
                diff[field_name] = {
                    "old": copy.deepcopy(old_val),
                    "new": copy.deepcopy(val),
                }
        patched.cli_anchor = anchor

    return patched, diff


# ===========================================================================
# 2.2 Anchors & Unified Trajectory Schema
# ===========================================================================


@dataclass
class DesktopAnchor:
    window_title_pattern: str = ""
    process_name: str = ""
    app_id: str = ""
    uia_automation_id: str = ""
    uia_name: str = ""
    uia_control_type: str = ""
    uia_path: list[str] = field(default_factory=list)
    pixel_hash_anchor: str = ""
    roi_norm_milli: tuple[int, int, int, int] | None = None
    max_pixel_hamming: int = 8
    inner_ring_dhash: str = ""
    outer_ring_dhash: str = ""
    sibling_offsets: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.roi_norm_milli = _validate_roi_norm_milli(self.roi_norm_milli)
        self.max_pixel_hamming = _require_exact_int(self.max_pixel_hamming, "DesktopAnchor.max_pixel_hamming", minimum=0)
        self.uia_path = [str(p) for p in self.uia_path]
        self.inner_ring_dhash = _validate_pixel_hash_anchor(self.inner_ring_dhash)
        self.outer_ring_dhash = _validate_pixel_hash_anchor(self.outer_ring_dhash)
        self.sibling_offsets = _validate_sibling_offsets(self.sibling_offsets)

    def has_anchor_ring(self) -> bool:
        return bool(self.inner_ring_dhash or self.outer_ring_dhash or (self.pixel_hash_anchor and self.roi_norm_milli is not None))

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_title_pattern": str(self.window_title_pattern),
            "process_name": str(self.process_name),
            "app_id": str(self.app_id),
            "uia_automation_id": str(self.uia_automation_id),
            "uia_name": str(self.uia_name),
            "uia_control_type": str(self.uia_control_type),
            "uia_path": list(self.uia_path),
            "pixel_hash_anchor": str(self.pixel_hash_anchor),
            "roi_norm_milli": list(self.roi_norm_milli) if self.roi_norm_milli is not None else None,
            "max_pixel_hamming": int(self.max_pixel_hamming),
            "inner_ring_dhash": str(self.inner_ring_dhash),
            "outer_ring_dhash": str(self.outer_ring_dhash),
            "sibling_offsets": copy.deepcopy(self.sibling_offsets),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DesktopAnchor:
        if not isinstance(data, Mapping):
            raise CerebellumError("DesktopAnchor must be a mapping")
        return cls(
            window_title_pattern=str(data.get("window_title_pattern", "")),
            process_name=str(data.get("process_name", "")),
            app_id=str(data.get("app_id", "")),
            uia_automation_id=str(data.get("uia_automation_id", "")),
            uia_name=str(data.get("uia_name", "")),
            uia_control_type=str(data.get("uia_control_type", "")),
            uia_path=[str(p) for p in (data.get("uia_path") or [])],
            pixel_hash_anchor=str(data.get("pixel_hash_anchor", "")),
            roi_norm_milli=data.get("roi_norm_milli"),
            max_pixel_hamming=data.get("max_pixel_hamming", 8),
            inner_ring_dhash=str(data.get("inner_ring_dhash", "")),
            outer_ring_dhash=str(data.get("outer_ring_dhash", "")),
            sibling_offsets=data.get("sibling_offsets"),
        )


@dataclass
class BrowserAnchor:
    url_pattern: str = ""
    css_selector: str = ""
    ax_role: str = ""
    ax_name: str = ""
    data_testid: str = ""
    dom_assertion: dict[str, Any] = field(default_factory=dict)
    pixel_hash_anchor: str = ""
    max_pixel_hamming: int = 8

    def __post_init__(self) -> None:
        self.max_pixel_hamming = _require_exact_int(self.max_pixel_hamming, "BrowserAnchor.max_pixel_hamming", minimum=0)
        if not isinstance(self.dom_assertion, Mapping):
            raise CerebellumError("BrowserAnchor.dom_assertion must be a mapping")
        self.dom_assertion = copy.deepcopy(dict(self.dom_assertion))

    def to_dict(self) -> dict[str, Any]:
        return {
            "url_pattern": str(self.url_pattern),
            "css_selector": str(self.css_selector),
            "ax_role": str(self.ax_role),
            "ax_name": str(self.ax_name),
            "data_testid": str(self.data_testid),
            "dom_assertion": copy.deepcopy(self.dom_assertion),
            "pixel_hash_anchor": str(self.pixel_hash_anchor),
            "max_pixel_hamming": int(self.max_pixel_hamming),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BrowserAnchor:
        if not isinstance(data, Mapping):
            raise CerebellumError("BrowserAnchor must be a mapping")
        return cls(
            url_pattern=str(data.get("url_pattern", "")),
            css_selector=str(data.get("css_selector", "")),
            ax_role=str(data.get("ax_role", "")),
            ax_name=str(data.get("ax_name", "")),
            data_testid=str(data.get("data_testid", "")),
            dom_assertion=copy.deepcopy(dict(data.get("dom_assertion") or {})),
            pixel_hash_anchor=str(data.get("pixel_hash_anchor", "")),
            max_pixel_hamming=data.get("max_pixel_hamming", 8),
        )


@dataclass
class CliAnchor:
    argv: list[str] = field(default_factory=list)
    cwd_pattern: str = ""
    expected_exit_code: int = 0
    stdout_contains: str = ""
    stdout_regex: str = ""

    def __post_init__(self) -> None:
        self.argv = [str(arg) for arg in self.argv]
        self.expected_exit_code = _require_exact_int(self.expected_exit_code, "CliAnchor.expected_exit_code")

    def to_dict(self) -> dict[str, Any]:
        return {
            "argv": list(self.argv),
            "cwd_pattern": str(self.cwd_pattern),
            "expected_exit_code": int(self.expected_exit_code),
            "stdout_contains": str(self.stdout_contains),
            "stdout_regex": str(self.stdout_regex),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CliAnchor:
        if not isinstance(data, Mapping):
            raise CerebellumError("CliAnchor must be a mapping")
        return cls(
            argv=[str(arg) for arg in (data.get("argv") or [])],
            cwd_pattern=str(data.get("cwd_pattern", "")),
            expected_exit_code=data.get("expected_exit_code", 0),
            stdout_contains=str(data.get("stdout_contains", "")),
            stdout_regex=str(data.get("stdout_regex", "")),
        )


@dataclass
class SubPlaybookAnchor:
    """Declarative invocation anchor for composing a sealed child SmartScript."""

    target_playbook_id: str
    target_version: int | None = None
    target_sha256: str = ""
    input_bindings: dict[str, Any] = field(default_factory=dict)
    output_namespace: str = ""
    max_recursion_depth: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.target_playbook_id, str) or not self.target_playbook_id.strip():
            raise CerebellumError("SubPlaybookAnchor.target_playbook_id must be a non-empty string")
        self.target_playbook_id = self.target_playbook_id.strip()
        if self.target_version is not None:
            self.target_version = _require_exact_int(
                self.target_version,
                "SubPlaybookAnchor.target_version",
                minimum=1,
            )
        if not isinstance(self.target_sha256, str):
            raise CerebellumError(
                f"SubPlaybookAnchor.target_sha256 must be a string, got {type(self.target_sha256).__name__}"
            )
        self.target_sha256 = self.target_sha256.strip().lower()
        if not isinstance(self.input_bindings, Mapping):
            raise CerebellumError("SubPlaybookAnchor.input_bindings must be a mapping")
        self.input_bindings = copy.deepcopy(dict(self.input_bindings))
        if not isinstance(self.output_namespace, str):
            raise CerebellumError("SubPlaybookAnchor.output_namespace must be a string")
        self.output_namespace = self.output_namespace.strip()
        if self.max_recursion_depth is not None:
            self.max_recursion_depth = _require_exact_int(
                self.max_recursion_depth,
                "SubPlaybookAnchor.max_recursion_depth",
                minimum=1,
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_playbook_id": str(self.target_playbook_id),
            "target_version": int(self.target_version) if self.target_version is not None else None,
            "target_sha256": str(self.target_sha256),
            "input_bindings": copy.deepcopy(self.input_bindings),
            "output_namespace": str(self.output_namespace),
            "max_recursion_depth": int(self.max_recursion_depth) if self.max_recursion_depth is not None else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SubPlaybookAnchor:
        if not isinstance(data, Mapping):
            raise CerebellumError("SubPlaybookAnchor must be a mapping")
        raw_bindings = data.get("input_bindings")
        if raw_bindings is None:
            bindings: dict[str, Any] = {}
        elif isinstance(raw_bindings, Mapping):
            bindings = copy.deepcopy(dict(raw_bindings))
        else:
            raise CerebellumError("SubPlaybookAnchor.input_bindings must be a mapping")
        return cls(
            target_playbook_id=data.get("target_playbook_id", ""),
            target_version=data.get("target_version"),
            target_sha256=data.get("target_sha256", ""),
            input_bindings=bindings,
            output_namespace=data.get("output_namespace", ""),
            max_recursion_depth=data.get("max_recursion_depth", None),
        )


@dataclass
class HybridNodeAnchor:
    """Anchor describing a 3-tier hybrid execution node (local / hosted jev-1.16.0 / System-2)."""

    node_tier: str
    prompt_template: str = ""
    expected_schema: dict[str, Any] = field(default_factory=dict)
    confidence_threshold: float = 0.80
    model_id: str = HOSTED_JEV_VISION_MODEL
    fallback_to_system2: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.node_tier, str) or self.node_tier not in VALID_HYBRID_NODE_TIERS:
            raise CerebellumError(
                f"Invalid HybridNodeAnchor.node_tier {self.node_tier!r}; "
                f"expected one of {sorted(VALID_HYBRID_NODE_TIERS)}"
            )
        if not isinstance(self.prompt_template, str):
            raise CerebellumError(
                f"HybridNodeAnchor.prompt_template must be a string, got {type(self.prompt_template).__name__}"
            )
        if not isinstance(self.expected_schema, Mapping):
            raise CerebellumError("HybridNodeAnchor.expected_schema must be a mapping")
        self.expected_schema = copy.deepcopy(dict(self.expected_schema))
        if isinstance(self.confidence_threshold, bool) or not isinstance(
            self.confidence_threshold, (int, float)
        ):
            raise CerebellumError(
                f"HybridNodeAnchor.confidence_threshold must be a non-bool number in 0.0..1.0, "
                f"got {self.confidence_threshold!r}"
            )
        conf = float(self.confidence_threshold)
        if not (0.0 <= conf <= 1.0):
            raise CerebellumError(
                f"HybridNodeAnchor.confidence_threshold must be in 0.0..1.0, got {conf}"
            )
        self.confidence_threshold = conf
        if not isinstance(self.model_id, str):
            raise CerebellumError(
                f"HybridNodeAnchor.model_id must be a string, got {type(self.model_id).__name__}"
            )
        self.model_id = self.model_id.strip() or HOSTED_JEV_VISION_MODEL
        if type(self.fallback_to_system2) is not bool:
            raise CerebellumError(
                f"HybridNodeAnchor.fallback_to_system2 must be a bool, got {self.fallback_to_system2!r}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_tier": str(self.node_tier),
            "prompt_template": str(self.prompt_template),
            "expected_schema": copy.deepcopy(self.expected_schema),
            "confidence_threshold": float(self.confidence_threshold),
            "model_id": str(self.model_id),
            "fallback_to_system2": bool(self.fallback_to_system2),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HybridNodeAnchor:
        if not isinstance(data, Mapping):
            raise CerebellumError("HybridNodeAnchor must be a mapping")
        raw_schema = data.get("expected_schema")
        if raw_schema is None:
            schema: dict[str, Any] = {}
        elif isinstance(raw_schema, Mapping):
            schema = copy.deepcopy(dict(raw_schema))
        else:
            raise CerebellumError("HybridNodeAnchor.expected_schema must be a mapping")
        raw_fallback = data.get("fallback_to_system2", True)
        if type(raw_fallback) is not bool:
            raise CerebellumError(
                f"HybridNodeAnchor.fallback_to_system2 must be a bool, got {raw_fallback!r}"
            )
        return cls(
            node_tier=data.get("node_tier", ""),
            prompt_template=data.get("prompt_template", ""),
            expected_schema=schema,
            confidence_threshold=data.get("confidence_threshold", 0.80),
            model_id=data.get("model_id", HOSTED_JEV_VISION_MODEL),
            fallback_to_system2=raw_fallback,
        )


@dataclass
class TrajectoryStep:
    step_index: int
    modality: str
    action: str
    params: dict[str, Any] = field(default_factory=dict)
    desktop_anchor: DesktopAnchor | None = None
    browser_anchor: BrowserAnchor | None = None
    cli_anchor: CliAnchor | None = None
    sub_playbook_anchor: SubPlaybookAnchor | None = None
    hybrid_anchor: HybridNodeAnchor | None = None
    preconditions: list[SkillCondition] = field(default_factory=list)
    postconditions: list[SkillCondition] = field(default_factory=list)
    expected_outputs: dict[str, Any] = field(default_factory=dict)
    outputs: dict[str, Any] = field(default_factory=dict)
    latency_ms: float = 0.0
    tokens_used: int = 0
    succeeded: bool = True
    sensitive_redacted: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def structural_signature(self) -> dict[str, Any]:
        sig: dict[str, Any] = {
            "modality": str(self.modality),
            "action": str(self.action),
            "param_keys": sorted(str(k) for k in self.params.keys()),
            "postcondition_shapes": sorted(
                [
                    str(cond.field_path),
                    "equals" if cond.operator == "eq" else str(cond.operator),
                ]
                for cond in self.postconditions
            ),
        }
        if self.desktop_anchor is not None:
            sig["desktop_anchor"] = {
                "process_name": str(self.desktop_anchor.process_name),
                "app_id": str(self.desktop_anchor.app_id),
                "uia_automation_id": str(self.desktop_anchor.uia_automation_id),
                "uia_control_type": str(self.desktop_anchor.uia_control_type),
                "uia_name": str(self.desktop_anchor.uia_name),
                "uia_path": list(self.desktop_anchor.uia_path),
                "has_window_title_pattern": bool(self.desktop_anchor.window_title_pattern),
            }
        else:
            sig["desktop_anchor"] = None

        if self.browser_anchor is not None:
            sig["browser_anchor"] = {
                "css_selector": str(self.browser_anchor.css_selector),
                "ax_role": str(self.browser_anchor.ax_role),
                "ax_name": str(self.browser_anchor.ax_name),
                "data_testid": str(self.browser_anchor.data_testid),
                "dom_assertion_keys": sorted(str(k) for k in self.browser_anchor.dom_assertion.keys()),
                "has_url_pattern": bool(self.browser_anchor.url_pattern),
            }
        else:
            sig["browser_anchor"] = None

        if self.cli_anchor is not None:
            argv = self.cli_anchor.argv
            sig["cli_anchor"] = {
                "executable": _normalize_executable(argv[0]) if argv else "",
                "argv_shape": _compute_argv_shape(argv[1:]) if len(argv) > 1 else [],
                "expected_exit_code": int(self.cli_anchor.expected_exit_code),
                "has_cwd_pattern": bool(self.cli_anchor.cwd_pattern),
            }
        else:
            sig["cli_anchor"] = None

        if self.sub_playbook_anchor is not None:
            sig["sub_playbook_anchor"] = {
                "target_playbook_id": str(self.sub_playbook_anchor.target_playbook_id),
                "target_version": (
                    int(self.sub_playbook_anchor.target_version)
                    if self.sub_playbook_anchor.target_version is not None
                    else None
                ),
                "target_sha256": str(self.sub_playbook_anchor.target_sha256),
                "input_binding_keys": sorted(str(k) for k in self.sub_playbook_anchor.input_bindings.keys()),
                "output_namespace": str(self.sub_playbook_anchor.output_namespace),
            }

        if self.hybrid_anchor is not None:
            sig["hybrid_anchor"] = {
                "node_tier": str(self.hybrid_anchor.node_tier),
                "model_id": str(self.hybrid_anchor.model_id),
                "expected_schema_keys": sorted(str(k) for k in self.hybrid_anchor.expected_schema.keys()),
                "has_prompt_template": bool(self.hybrid_anchor.prompt_template),
                "fallback_to_system2": bool(self.hybrid_anchor.fallback_to_system2),
            }

        return sig

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": int(self.step_index),
            "modality": str(self.modality),
            "action": str(self.action),
            "params": copy.deepcopy(self.params),
            "desktop_anchor": self.desktop_anchor.to_dict() if self.desktop_anchor is not None else None,
            "browser_anchor": self.browser_anchor.to_dict() if self.browser_anchor is not None else None,
            "cli_anchor": self.cli_anchor.to_dict() if self.cli_anchor is not None else None,
            "sub_playbook_anchor": (
                self.sub_playbook_anchor.to_dict() if self.sub_playbook_anchor is not None else None
            ),
            "hybrid_anchor": self.hybrid_anchor.to_dict() if self.hybrid_anchor is not None else None,
            "preconditions": [cond.to_dict() for cond in self.preconditions],
            "postconditions": [cond.to_dict() for cond in self.postconditions],
            "expected_outputs": copy.deepcopy(self.expected_outputs),
            "outputs": copy.deepcopy(self.outputs),
            "latency_ms": float(self.latency_ms),
            "tokens_used": int(self.tokens_used),
            "succeeded": bool(self.succeeded),
            "sensitive_redacted": bool(self.sensitive_redacted),
            "metadata": copy.deepcopy(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TrajectoryStep:
        if not isinstance(data, Mapping):
            raise CerebellumError("TrajectoryStep must be a mapping")
        raw_desktop = data.get("desktop_anchor")
        raw_browser = data.get("browser_anchor")
        raw_cli = data.get("cli_anchor")
        raw_sub_playbook = data.get("sub_playbook_anchor")
        raw_hybrid = data.get("hybrid_anchor")
        return cls(
            step_index=_require_exact_int(data["step_index"], "TrajectoryStep.step_index", minimum=0),
            modality=str(data["modality"]),
            action=str(data["action"]),
            params=copy.deepcopy(dict(data.get("params") or {})),
            desktop_anchor=DesktopAnchor.from_dict(raw_desktop) if raw_desktop is not None else None,
            browser_anchor=BrowserAnchor.from_dict(raw_browser) if raw_browser is not None else None,
            cli_anchor=CliAnchor.from_dict(raw_cli) if raw_cli is not None else None,
            sub_playbook_anchor=(
                SubPlaybookAnchor.from_dict(raw_sub_playbook) if raw_sub_playbook is not None else None
            ),
            hybrid_anchor=HybridNodeAnchor.from_dict(raw_hybrid) if raw_hybrid is not None else None,
            preconditions=[SkillCondition.from_dict(dict(c)) for c in (data.get("preconditions") or [])],
            postconditions=[SkillCondition.from_dict(dict(c)) for c in (data.get("postconditions") or [])],
            expected_outputs=copy.deepcopy(dict(data.get("expected_outputs") or {})),
            outputs=copy.deepcopy(dict(data.get("outputs") or {})),
            latency_ms=float(data.get("latency_ms", 0.0)),
            tokens_used=_require_exact_int(data.get("tokens_used", 0), "TrajectoryStep.tokens_used", minimum=0),
            succeeded=bool(data.get("succeeded", True)),
            sensitive_redacted=bool(data.get("sensitive_redacted", False)),
            metadata=copy.deepcopy(dict(data.get("metadata") or {})),
        )


@dataclass
class ActionTrajectory:
    trajectory_id: str
    workflow_name: str
    steps: list[TrajectoryStep]
    inputs: dict[str, Any] = field(default_factory=dict)
    outputs: dict[str, Any] = field(default_factory=dict)
    verified: bool = True
    provenance: str = "live_execution"
    source_tier: str = "system2_llm"
    session_id: str = ""
    total_latency_ms: float = 0.0
    total_tokens: int = 0
    timestamp_utc: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def normalize(self) -> ActionTrajectory:
        return normalize_trajectory(self)

    def fingerprint(self) -> str:
        return compute_trajectory_fingerprint(self)

    def is_verified_deterministic(self) -> bool:
        return (
            type(self.verified) is bool
            and self.verified is True
            and len(self.steps) > 0
            and all(type(step.succeeded) is bool and step.succeeded is True for step in self.steps)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "trajectory_id": str(self.trajectory_id),
            "workflow_name": str(self.workflow_name),
            "steps": [step.to_dict() for step in self.steps],
            "inputs": copy.deepcopy(self.inputs),
            "outputs": copy.deepcopy(self.outputs),
            "verified": bool(self.verified),
            "provenance": str(self.provenance),
            "source_tier": str(self.source_tier),
            "session_id": str(self.session_id),
            "total_latency_ms": float(self.total_latency_ms),
            "total_tokens": int(self.total_tokens),
            "timestamp_utc": str(self.timestamp_utc),
            "metadata": copy.deepcopy(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ActionTrajectory:
        if not isinstance(data, Mapping):
            raise CerebellumError("ActionTrajectory must be a mapping")
        return cls(
            trajectory_id=str(data["trajectory_id"]),
            workflow_name=str(data["workflow_name"]),
            steps=[TrajectoryStep.from_dict(s) for s in (data.get("steps") or [])],
            inputs=copy.deepcopy(dict(data.get("inputs") or {})),
            outputs=copy.deepcopy(dict(data.get("outputs") or {})),
            verified=bool(data.get("verified", True)),
            provenance=str(data.get("provenance", "live_execution")),
            source_tier=str(data.get("source_tier", "system2_llm")),
            session_id=str(data.get("session_id", "")),
            total_latency_ms=float(data.get("total_latency_ms", 0.0)),
            total_tokens=_require_exact_int(data.get("total_tokens", 0), "ActionTrajectory.total_tokens", minimum=0),
            timestamp_utc=str(data.get("timestamp_utc", "")),
            metadata=copy.deepcopy(dict(data.get("metadata") or {})),
        )


# ===========================================================================
# 2.3 Normalization, Fingerprinting, Tier-B Gate & Clustering
# ===========================================================================


def compute_dhash_hamming(hash_a: str, hash_b: str) -> int:
    """Compute exact bitwise Hamming distance between two hex perceptual hashes.

    If both inputs are non-empty hex strings of equal length <= 32, returns the
    XOR popcount. Otherwise returns 0 when equal or 64 (fail-closed max drift).
    """
    a = str(hash_a).strip().lower()
    b = str(hash_b).strip().lower()
    if (
        a
        and b
        and len(a) == len(b)
        and len(a) <= 32
        and _HEX_RE.fullmatch(a) is not None
        and _HEX_RE.fullmatch(b) is not None
    ):
        return (int(a, 16) ^ int(b, 16)).bit_count()
    return 0 if a == b else 64


# ===========================================================================
# Multi-Scale Visual-Anchor Ring ($0, <40ms Local Drift Self-Healing)
# ===========================================================================


def _clamp_bbox_px(
    bbox: Sequence[int | float],
    width: int,
    height: int,
) -> tuple[int, int, int, int]:
    x0 = max(0, min(width - 1, int(round(float(bbox[0])))))
    y0 = max(0, min(height - 1, int(round(float(bbox[1])))))
    x1 = max(x0 + 1, min(width, int(round(float(bbox[0]) + float(bbox[2])))))
    y1 = max(y0 + 1, min(height, int(round(float(bbox[1]) + float(bbox[3])))))
    return (x0, y0, x1 - x0, y1 - y0)


def _expand_outer_ring_bbox(
    bbox: tuple[int, int, int, int],
    width: int,
    height: int,
    outer_scale: float = 2.0,
) -> tuple[int, int, int, int]:
    x, y, w, h = bbox
    cx = x + w * 0.5
    cy = y + h * 0.5
    ow = max(w + 2, int(round(w * max(1.2, float(outer_scale)))))
    oh = max(h + 2, int(round(h * max(1.2, float(outer_scale)))))
    ox = int(round(cx - ow * 0.5))
    oy = int(round(cy - oh * 0.5))
    return _clamp_bbox_px((ox, oy, ow, oh), width, height)


_MASK_64: int = (1 << 64) - 1


def _dhash_64_int_from_rgb_fast(
    stride: int,
    rgb: bytes,
    x0: int,
    y0: int,
    cw: int,
    ch: int,
) -> int:
    """Zero-allocation integer 64-bit dHash over a clamped RGB rectangle."""
    hash_val = 0
    bit = 0
    # Precompute 9 column offsets (integer math, zero floats).
    x_offs = [((x0 + (2 * c + 1) * cw // 18) * 3) for c in range(9)]
    for r in range(8):
        py = y0 + (2 * r + 1) * ch // 16
        row_off = py * stride
        off = row_off + x_offs[0]
        prev = rgb[off] * 77 + rgb[off + 1] * 150 + rgb[off + 2] * 29
        for c in range(1, 9):
            off = row_off + x_offs[c]
            lum = rgb[off] * 77 + rgb[off + 1] * 150 + rgb[off + 2] * 29
            if prev > lum + 256:
                hash_val |= 1 << bit
            bit += 1
            prev = lum
    return hash_val


def _dhash_64_coarse_match_fast(
    rgb: bytes,
    base_off: int,
    dx_offs: tuple[int, ...],
    dy_offs: tuple[int, ...],
    target_rows: tuple[int, ...],
    max_hamming: int,
) -> tuple[int, int]:
    """Row-wise early-exit 64-bit dHash matcher for <40ms sliding-window scans."""
    dx0, dx1, dx2, dx3, dx4, dx5, dx6, dx7, dx8 = dx_offs
    hash_val = 0
    err = 0
    for r in range(8):
        rb = base_off + dy_offs[r]
        o = rb + dx0
        l0 = rgb[o] * 77 + rgb[o + 1] * 150 + rgb[o + 2] * 29
        o = rb + dx1
        l1 = rgb[o] * 77 + rgb[o + 1] * 150 + rgb[o + 2] * 29
        o = rb + dx2
        l2 = rgb[o] * 77 + rgb[o + 1] * 150 + rgb[o + 2] * 29
        o = rb + dx3
        l3 = rgb[o] * 77 + rgb[o + 1] * 150 + rgb[o + 2] * 29
        o = rb + dx4
        l4 = rgb[o] * 77 + rgb[o + 1] * 150 + rgb[o + 2] * 29
        o = rb + dx5
        l5 = rgb[o] * 77 + rgb[o + 1] * 150 + rgb[o + 2] * 29
        o = rb + dx6
        l6 = rgb[o] * 77 + rgb[o + 1] * 150 + rgb[o + 2] * 29
        o = rb + dx7
        l7 = rgb[o] * 77 + rgb[o + 1] * 150 + rgb[o + 2] * 29
        o = rb + dx8
        l8 = rgb[o] * 77 + rgb[o + 1] * 150 + rgb[o + 2] * 29
        row_bits = (
            (1 if l0 > l1 + 256 else 0)
            | (2 if l1 > l2 + 256 else 0)
            | (4 if l2 > l3 + 256 else 0)
            | (8 if l3 > l4 + 256 else 0)
            | (16 if l4 > l5 + 256 else 0)
            | (32 if l5 > l6 + 256 else 0)
            | (64 if l6 > l7 + 256 else 0)
            | (128 if l7 > l8 + 256 else 0)
        )
        err += (row_bits ^ target_rows[r]).bit_count()
        if err > max_hamming:
            return (err, 0)
        hash_val |= row_bits << (r * 8)
    return (err, hash_val)


def _dhash_64_hex_from_rgb(
    width: int,
    height: int,
    rgb: bytes,
    bbox: Sequence[int | float],
    *,
    fast_point_sample: bool = False,
) -> str:
    """Compute a 64-bit horizontal-gradient dHash hex string over ``bbox``."""
    x0, y0, cw, ch = _clamp_bbox_px(bbox, width, height)
    stride = width * 3
    target_w, target_h = 9, 8
    hash_val = 0
    bit = 0

    if fast_point_sample:
        for r in range(target_h):
            py = y0 + min(ch - 1, int((r + 0.5) * ch / target_h))
            row_off = py * stride
            prev = 0.0
            for c in range(target_w):
                px = x0 + min(cw - 1, int((c + 0.5) * cw / target_w))
                off = row_off + px * 3
                lum = 0.299 * rgb[off] + 0.587 * rgb[off + 1] + 0.114 * rgb[off + 2]
                if c > 0:
                    if prev > lum + 1.0:
                        hash_val |= 1 << bit
                    bit += 1
                prev = lum
        return f"{hash_val:016x}"

    scale_x = cw / target_w
    scale_y = ch / target_h
    for r in range(target_h):
        iy0 = y0 + int(math.floor(r * scale_y))
        iy1 = min(y0 + ch, max(iy0 + 1, y0 + int(math.ceil((r + 1) * scale_y))))
        prev = 0.0
        for c in range(target_w):
            ix0 = x0 + int(math.floor(c * scale_x))
            ix1 = min(x0 + cw, max(ix0 + 1, x0 + int(math.ceil((c + 1) * scale_x))))
            acc = 0.0
            cnt = 0
            for py in range(iy0, iy1):
                row_off = py * stride
                for px in range(ix0, ix1):
                    off = row_off + px * 3
                    acc += 0.299 * rgb[off] + 0.587 * rgb[off + 1] + 0.114 * rgb[off + 2]
                    cnt += 1
            lum = acc / cnt if cnt else 0.0
            if c > 0:
                if prev > lum + 1.0:
                    hash_val |= 1 << bit
                bit += 1
            prev = lum
    return f"{hash_val:016x}"


def _bbox_to_roi_norm_milli(
    bbox: Sequence[int | float],
    width: int,
    height: int,
) -> tuple[int, int, int, int]:
    x, y, w, h = _clamp_bbox_px(bbox, width, height)
    nx = max(0, min(1000, int(round(x * 1000.0 / max(1, width)))))
    ny = max(0, min(1000, int(round(y * 1000.0 / max(1, height)))))
    nw = max(1, min(1000, int(round(w * 1000.0 / max(1, width)))))
    nh = max(1, min(1000, int(round(h * 1000.0 / max(1, height)))))
    return (nx, ny, nw, nh)


def _roi_norm_milli_to_bbox(
    roi: Sequence[int],
    width: int,
    height: int,
) -> tuple[int, int, int, int]:
    nx, ny, nw, nh = int(roi[0]), int(roi[1]), int(roi[2]), int(roi[3])
    x = int(round(nx * width / 1000.0))
    y = int(round(ny * height / 1000.0))
    w = max(4, int(round(nw * width / 1000.0)))
    h = max(4, int(round(nh * height / 1000.0)))
    return _clamp_bbox_px((x, y, w, h), width, height)


def _compute_sibling_offset_entry(
    target_roi: Sequence[int],
    sib_roi: Sequence[int],
    *,
    role: str = "",
    label: str = "",
    dhash: str = "",
) -> dict[str, Any]:
    tcx = target_roi[0] + target_roi[2] * 0.5
    tcy = target_roi[1] + target_roi[3] * 0.5
    scx = sib_roi[0] + sib_roi[2] * 0.5
    scy = sib_roi[1] + sib_roi[3] * 0.5
    entry: dict[str, Any] = {
        "dx_milli": max(-1000, min(1000, int(round(scx - tcx)))),
        "dy_milli": max(-1000, min(1000, int(round(scy - tcy)))),
    }
    if role:
        entry["role"] = str(role)
    if label:
        entry["label"] = str(label)
    if dhash:
        entry["dhash"] = str(dhash)
    return entry


def _decode_frame_to_rgb(
    *,
    frame_rgb: tuple[int, int, bytes] | None = None,
    image_bytes: bytes | None = None,
) -> tuple[int, int, bytes] | None:
    if (
        frame_rgb is not None
        and isinstance(frame_rgb, (tuple, list))
        and len(frame_rgb) == 3
        and type(frame_rgb[0]) is int
        and type(frame_rgb[1]) is int
        and isinstance(frame_rgb[2], (bytes, bytearray))
    ):
        w, h, raw = int(frame_rgb[0]), int(frame_rgb[1]), bytes(frame_rgb[2])
        if w > 0 and h > 0 and len(raw) == w * h * 3:
            return (w, h, raw)
    if isinstance(image_bytes, (bytes, bytearray)) and len(image_bytes) > 0:
        raw_bytes = bytes(image_bytes)
        if _load_png_rgb is not None and raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            try:
                try:
                    decoded = _load_png_rgb(raw_bytes, force_stdlib=True)
                except Exception:
                    decoded = _load_png_rgb(raw_bytes)
                if (
                    isinstance(decoded, (tuple, list))
                    and len(decoded) == 3
                    and int(decoded[0]) > 0
                    and int(decoded[1]) > 0
                ):
                    return (int(decoded[0]), int(decoded[1]), bytes(decoded[2]))
            except Exception:
                return None
        try:
            from fractalpus.cul import grounding_cascade as _gc

            decode_fn = getattr(_gc, "decode_image_rgb", None)
            if callable(decode_fn):
                decoded = decode_fn(raw_bytes)
                if (
                    isinstance(decoded, (tuple, list))
                    and len(decoded) == 3
                    and int(decoded[0]) > 0
                    and int(decoded[1]) > 0
                ):
                    return (int(decoded[0]), int(decoded[1]), bytes(decoded[2]))
        except Exception:
            return None
    return None


def compute_anchor_ring_fingerprints(
    bbox: Sequence[int | float],
    *,
    frame_rgb: tuple[int, int, bytes] | None = None,
    image_bytes: bytes | None = None,
    siblings: Sequence[Mapping[str, Any]] | None = None,
    outer_scale: float = 2.0,
) -> dict[str, Any]:
    """Compute multi-scale inner+outer 64-bit dHash ring & normalized sibling offsets."""
    decoded = _decode_frame_to_rgb(frame_rgb=frame_rgb, image_bytes=image_bytes)
    if decoded is None:
        return {}
    width, height, rgb = decoded
    inner_bbox = _clamp_bbox_px(bbox, width, height)
    outer_bbox = _expand_outer_ring_bbox(inner_bbox, width, height, outer_scale=outer_scale)
    inner_hash = _dhash_64_hex_from_rgb(width, height, rgb, inner_bbox)
    outer_hash = _dhash_64_hex_from_rgb(width, height, rgb, outer_bbox)
    roi_norm = _bbox_to_roi_norm_milli(inner_bbox, width, height)

    sib_offsets: list[dict[str, Any]] = []
    for sib in (siblings or ()):
        if not isinstance(sib, Mapping):
            continue
        sib_bbox = sib.get("bbox")
        sib_roi = sib.get("roi_norm_milli")
        if isinstance(sib_bbox, (list, tuple)) and len(sib_bbox) == 4:
            sib_roi_norm = _bbox_to_roi_norm_milli(sib_bbox, width, height)
            sib_hash = _dhash_64_hex_from_rgb(width, height, rgb, sib_bbox)
        elif isinstance(sib_roi, (list, tuple)) and len(sib_roi) == 4:
            sib_roi_norm = tuple(int(v) for v in sib_roi)  # type: ignore[assignment]
            sib_hash = str(sib.get("dhash") or "")
        else:
            continue
        sib_offsets.append(
            _compute_sibling_offset_entry(
                roi_norm,
                sib_roi_norm,
                role=str(sib.get("role") or ""),
                label=str(sib.get("label") or sib.get("name") or ""),
                dhash=sib_hash,
            )
        )

    return {
        "inner_ring_dhash": inner_hash,
        "outer_ring_dhash": outer_hash,
        "pixel_hash_anchor": inner_hash,
        "roi_norm_milli": roi_norm,
        "sibling_offsets": _validate_sibling_offsets(sib_offsets),
    }


def populate_desktop_anchor_ring(
    anchor: DesktopAnchor,
    *,
    bbox: Sequence[int | float] | None = None,
    frame_rgb: tuple[int, int, bytes] | None = None,
    image_bytes: bytes | None = None,
    siblings: Sequence[Mapping[str, Any]] | None = None,
    outer_scale: float = 2.0,
    overwrite: bool = False,
) -> bool:
    """Populate multi-scale visual-anchor ring fields on ``anchor`` in-place.

    Returns True if any ring field was populated or updated.
    """
    decoded = _decode_frame_to_rgb(frame_rgb=frame_rgb, image_bytes=image_bytes)
    if decoded is None:
        return False
    width, height, _rgb = decoded
    resolved_bbox: Sequence[int | float] | None = bbox
    if resolved_bbox is None and anchor.roi_norm_milli is not None:
        resolved_bbox = _roi_norm_milli_to_bbox(anchor.roi_norm_milli, width, height)
    if resolved_bbox is None or len(resolved_bbox) != 4:
        return False

    fp = compute_anchor_ring_fingerprints(
        resolved_bbox,
        frame_rgb=decoded,
        siblings=siblings,
        outer_scale=outer_scale,
    )
    if not fp:
        return False

    changed = False
    if overwrite or not anchor.inner_ring_dhash:
        anchor.inner_ring_dhash = fp["inner_ring_dhash"]
        changed = True
    if overwrite or not anchor.outer_ring_dhash:
        anchor.outer_ring_dhash = fp["outer_ring_dhash"]
        changed = True
    if overwrite or not anchor.pixel_hash_anchor:
        anchor.pixel_hash_anchor = fp["pixel_hash_anchor"]
        changed = True
    if overwrite or anchor.roi_norm_milli is None:
        anchor.roi_norm_milli = fp["roi_norm_milli"]
        changed = True
    if fp["sibling_offsets"] and (overwrite or not anchor.sibling_offsets):
        anchor.sibling_offsets = fp["sibling_offsets"]
        changed = True
    return changed


def _roi_iou(a: Sequence[int], b: Sequence[int]) -> float:
    ax, ay, aw, ah = float(a[0]), float(a[1]), float(a[2]), float(a[3])
    bx, by, bw, bh = float(b[0]), float(b[1]), float(b[2]), float(b[3])
    ix0 = max(ax, bx)
    iy0 = max(ay, by)
    ix1 = min(ax + aw, bx + bw)
    iy1 = min(ay + ah, by + bh)
    iw = ix1 - ix0
    ih = iy1 - iy0
    if iw <= 0.0 or ih <= 0.0:
        return 0.0
    inter = iw * ih
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0.0 else 0.0


def _score_sibling_consistency(
    expected_offsets: Sequence[Mapping[str, Any]],
    observed_offsets: Sequence[Mapping[str, Any]],
    tolerance_milli: int = DEFAULT_ANCHOR_RING_SIBLING_TOLERANCE_MILLI,
) -> float:
    if not expected_offsets:
        return 1.0
    if not observed_offsets:
        return 0.0
    matched = 0.0
    tol = max(1.0, float(tolerance_milli))
    for exp in expected_offsets:
        ex = float(exp.get("dx_milli", 0))
        ey = float(exp.get("dy_milli", 0))
        exp_role = str(exp.get("role") or "").strip().lower()
        exp_hash = str(exp.get("dhash") or "").strip().lower()
        best_match = 0.0
        for obs in observed_offsets:
            ox = float(obs.get("dx_milli", 0))
            oy = float(obs.get("dy_milli", 0))
            dist = math.hypot(ox - ex, oy - ey)
            if dist > tol:
                continue
            obs_role = str(obs.get("role") or "").strip().lower()
            if exp_role and obs_role and exp_role != obs_role:
                continue
            pos_score = max(0.0, 1.0 - (dist / tol) * 0.4)
            obs_hash = str(obs.get("dhash") or "").strip().lower()
            if exp_hash and obs_hash:
                h_dist = compute_dhash_hamming(exp_hash, obs_hash)
                if h_dist > 20:
                    continue
                hash_sim = 1.0 - (h_dist / 64.0)
                score = 0.55 * pos_score + 0.45 * hash_sim
            else:
                score = pos_score
            if score > best_match:
                best_match = score
        matched += best_match
    return matched / len(expected_offsets)


def match_anchor_ring_candidates(
    anchor: DesktopAnchor,
    *,
    candidates: Sequence[Mapping[str, Any]] | None = None,
    frame_rgb: tuple[int, int, bytes] | None = None,
    image_bytes: bytes | None = None,
    observed_siblings: Sequence[Mapping[str, Any]] | None = None,
    min_confidence: float = DEFAULT_ANCHOR_RING_MIN_CONFIDENCE,
    inner_max_hamming: int = DEFAULT_ANCHOR_RING_INNER_MAX_HAMMING,
    outer_max_hamming: int = DEFAULT_ANCHOR_RING_OUTER_MAX_HAMMING,
    sibling_tolerance_milli: int = DEFAULT_ANCHOR_RING_SIBLING_TOLERANCE_MILLI,
    ambiguity_margin: float = 0.04,
    outer_scale: float = 2.0,
) -> dict[str, Any]:
    """Match a ``DesktopAnchor`` multi-scale ring locally at $0 token cost.

    Supports both fast candidate-region lists and pure-stdlib multi-scale
    coarse-to-fine sliding-window search over RGB/PNG frames. Strictly rejects
    wrong/distractor targets and ambiguous duplicate hits.
    """
    t0 = time.perf_counter()
    target_inner = (anchor.inner_ring_dhash or anchor.pixel_hash_anchor or "").strip().lower()
    target_outer = (anchor.outer_ring_dhash or "").strip().lower()

    if not target_inner:
        return {
            "hit": False,
            "confidence": 0.0,
            "reason": "missing_inner_ring_dhash",
            "candidate_count": 0,
            "latency_ms": (time.perf_counter() - t0) * 1000.0,
        }

    decoded = _decode_frame_to_rgb(frame_rgb=frame_rgb, image_bytes=image_bytes)
    width, height = (decoded[0], decoded[1]) if decoded is not None else (0, 0)
    rgb = decoded[2] if decoded is not None else b""

    eval_candidates: list[dict[str, Any]] = []

    if candidates:
        for cand in candidates:
            if not isinstance(cand, Mapping):
                continue
            cand_roi_raw = cand.get("roi_norm_milli")
            cand_bbox_raw = cand.get("bbox")
            if isinstance(cand_bbox_raw, (list, tuple)) and len(cand_bbox_raw) == 4:
                c_bbox: tuple[int, int, int, int] | None = (
                    int(cand_bbox_raw[0]),
                    int(cand_bbox_raw[1]),
                    int(cand_bbox_raw[2]),
                    int(cand_bbox_raw[3]),
                )
                if width > 0 and height > 0:
                    c_roi = _bbox_to_roi_norm_milli(c_bbox, width, height)
                elif isinstance(cand_roi_raw, (list, tuple)) and len(cand_roi_raw) == 4:
                    c_roi = (int(cand_roi_raw[0]), int(cand_roi_raw[1]), int(cand_roi_raw[2]), int(cand_roi_raw[3]))
                else:
                    c_roi = (0, 0, 0, 0)
            elif isinstance(cand_roi_raw, (list, tuple)) and len(cand_roi_raw) == 4:
                c_roi = (int(cand_roi_raw[0]), int(cand_roi_raw[1]), int(cand_roi_raw[2]), int(cand_roi_raw[3]))
                c_bbox = _roi_norm_milli_to_bbox(c_roi, width, height) if (width > 0 and height > 0) else None
            else:
                continue

            c_inner = str(
                cand.get("inner_ring_dhash")
                or cand.get("dhash")
                or cand.get("pixel_hash")
                or ""
            ).strip().lower()
            c_outer = str(cand.get("outer_ring_dhash") or "").strip().lower()
            if not c_inner and decoded is not None and c_bbox is not None:
                c_inner = _dhash_64_hex_from_rgb(width, height, rgb, c_bbox, fast_point_sample=True)
            if not c_outer and target_outer and decoded is not None and c_bbox is not None:
                o_bbox = _expand_outer_ring_bbox(c_bbox, width, height, outer_scale=outer_scale)
                c_outer = _dhash_64_hex_from_rgb(width, height, rgb, o_bbox, fast_point_sample=True)

            cand_sib_offsets = cand.get("sibling_offsets")
            if not isinstance(cand_sib_offsets, (list, tuple)):
                sib_source = cand.get("siblings")
                if not isinstance(sib_source, (list, tuple)):
                    sib_source = observed_siblings
                if isinstance(sib_source, (list, tuple)):
                    computed_sibs: list[dict[str, Any]] = []
                    for sib in sib_source:
                        if not isinstance(sib, Mapping):
                            continue
                        if isinstance(sib.get("roi_norm_milli"), (list, tuple)) and len(sib["roi_norm_milli"]) == 4:
                            sr = sib["roi_norm_milli"]
                        elif isinstance(sib.get("bbox"), (list, tuple)) and len(sib["bbox"]) == 4 and width > 0 and height > 0:
                            sr = _bbox_to_roi_norm_milli(sib["bbox"], width, height)
                        else:
                            continue
                        if _roi_iou(c_roi, sr) > 0.5:
                            continue
                        computed_sibs.append(
                            _compute_sibling_offset_entry(
                                c_roi,
                                sr,
                                role=str(sib.get("role") or ""),
                                label=str(sib.get("label") or sib.get("name") or ""),
                                dhash=str(sib.get("dhash") or sib.get("inner_ring_dhash") or ""),
                            )
                        )
                    cand_sib_offsets = computed_sibs
                else:
                    cand_sib_offsets = []

            eval_candidates.append(
                {
                    "roi_norm_milli": c_roi,
                    "bbox": c_bbox,
                    "inner_ring_dhash": c_inner,
                    "outer_ring_dhash": c_outer,
                    "sibling_offsets": cand_sib_offsets,
                    "label": str(cand.get("label") or cand.get("name") or ""),
                }
            )
    elif decoded is not None and anchor.roi_norm_milli is not None:
        base_bbox = _roi_norm_milli_to_bbox(anchor.roi_norm_milli, width, height)
        bx, by, bw, bh = base_bbox
        cx0 = bx + bw * 0.5
        cy0 = by + bh * 0.5
        search_rx = max(int(round(width * 0.22)), bw * 2)
        search_ry = max(int(round(height * 0.22)), bh * 2)
        step_x = max(8, bw // 3)
        step_y = max(8, bh // 3)
        scales = (0.85, 1.0, 1.15)
        stride = width * 3
        try:
            target_inner_int = int(target_inner, 16)
        except ValueError:
            target_inner_int = -1
        try:
            target_outer_int = int(target_outer, 16) if target_outer else -1
        except ValueError:
            target_outer_int = -1

        coarse_hits: list[tuple[int, tuple[int, int, int, int], int]] = []
        coarse_limit = inner_max_hamming + 4
        if target_inner_int >= 0:
            target_rows = tuple((target_inner_int >> (r * 8)) & 0xFF for r in range(8))
            for sc in scales:
                sw = max(8, min(width, int(round(bw * sc))))
                sh = max(8, min(height, int(round(bh * sc))))
                x_min = max(0, int(round(cx0 - search_rx - sw * 0.5)))
                x_max = min(max(0, width - sw), int(round(cx0 + search_rx - sw * 0.5)))
                y_min = max(0, int(round(cy0 - search_ry - sh * 0.5)))
                y_max = min(max(0, height - sh), int(round(cy0 + search_ry - sh * 0.5)))
                dx_offs = tuple(((2 * c + 1) * sw // 18) * 3 for c in range(9))
                dy_offs = tuple(((2 * r + 1) * sh // 16) * stride for r in range(8))
                for y in range(y_min, y_max + 1, step_y):
                    row_base = y * stride
                    for x in range(x_min, x_max + 1, step_x):
                        d_in, h_int = _dhash_64_coarse_match_fast(
                            rgb,
                            row_base + x * 3,
                            dx_offs,
                            dy_offs,
                            target_rows,
                            coarse_limit,
                        )
                        if d_in <= coarse_limit:
                            coarse_hits.append((d_in, (x, y, sw, sh), h_int))

        coarse_hits.sort(key=lambda item: item[0])
        top_coarse = coarse_hits[:6]

        # Fine local refinement around the top coarse windows using fast point sampling.
        seen_wins: set[tuple[int, int, int, int]] = set()
        fine_step_x = max(3, step_x // 3)
        fine_step_y = max(3, step_y // 3)
        refined: list[tuple[int, int, tuple[int, int, int, int], int, int]] = []
        for _d, (cx, cy, cw, ch), _h in top_coarse[:4]:
            for dy in (-fine_step_y, 0, fine_step_y):
                for dx in (-fine_step_x, 0, fine_step_x):
                    fx = max(0, min(width - cw, cx + dx))
                    fy = max(0, min(height - ch, cy + dy))
                    win = (fx, fy, cw, ch)
                    if win in seen_wins:
                        continue
                    seen_wins.add(win)
                    h_int = _dhash_64_int_from_rgb_fast(stride, rgb, fx, fy, cw, ch)
                    d_in = ((target_inner_int ^ h_int) & _MASK_64).bit_count()
                    o_int = 0
                    d_out = 0
                    if target_outer_int >= 0:
                        o_win = _expand_outer_ring_bbox(
                            win, width, height, outer_scale=outer_scale
                        )
                        o_int = _dhash_64_int_from_rgb_fast(
                            stride, rgb, o_win[0], o_win[1], o_win[2], o_win[3]
                        )
                        d_out = ((target_outer_int ^ o_int) & _MASK_64).bit_count()
                    refined.append((d_in * 2 + d_out, d_in, win, h_int, o_int))
        refined.sort(key=lambda item: (item[0], item[1]))

        for _score, _d, win, h_int, o_int in refined[:6]:
            c_inner = f"{h_int:016x}"
            c_outer = f"{o_int:016x}" if target_outer_int >= 0 else ""
            c_roi = _bbox_to_roi_norm_milli(win, width, height)
            cand_sibs: list[dict[str, Any]] = []
            if observed_siblings:
                for sib in observed_siblings:
                    if not isinstance(sib, Mapping):
                        continue
                    if isinstance(sib.get("bbox"), (list, tuple)) and len(sib["bbox"]) == 4:
                        sr = _bbox_to_roi_norm_milli(sib["bbox"], width, height)
                    elif isinstance(sib.get("roi_norm_milli"), (list, tuple)) and len(sib["roi_norm_milli"]) == 4:
                        sr = sib["roi_norm_milli"]
                    else:
                        continue
                    if _roi_iou(c_roi, sr) > 0.5:
                        continue
                    cand_sibs.append(
                        _compute_sibling_offset_entry(
                            c_roi,
                            sr,
                            role=str(sib.get("role") or ""),
                            label=str(sib.get("label") or sib.get("name") or ""),
                            dhash=str(sib.get("dhash") or ""),
                        )
                    )
            eval_candidates.append(
                {
                    "roi_norm_milli": c_roi,
                    "bbox": win,
                    "inner_ring_dhash": c_inner,
                    "outer_ring_dhash": c_outer,
                    "sibling_offsets": cand_sibs,
                    "label": "",
                }
            )

    if not eval_candidates:
        return {
            "hit": False,
            "confidence": 0.0,
            "reason": "no_local_candidates_within_threshold",
            "candidate_count": 0,
            "latency_ms": (time.perf_counter() - t0) * 1000.0,
        }

    scored: list[dict[str, Any]] = []
    for cand in eval_candidates:
        c_inner = cand["inner_ring_dhash"]
        if not c_inner:
            continue
        inner_hamming = compute_dhash_hamming(target_inner, c_inner)
        if inner_hamming > inner_max_hamming:
            continue
        inner_sim = 1.0 - (inner_hamming / 64.0)

        outer_hamming: int | None = None
        outer_sim: float | None = None
        if target_outer and cand["outer_ring_dhash"]:
            outer_hamming = compute_dhash_hamming(target_outer, cand["outer_ring_dhash"])
            if outer_hamming > outer_max_hamming:
                continue
            outer_sim = 1.0 - (outer_hamming / 64.0)

        has_sib_evidence = bool(anchor.sibling_offsets and cand["sibling_offsets"])
        sib_score: float | None = None
        if has_sib_evidence:
            sib_score = _score_sibling_consistency(
                anchor.sibling_offsets,
                cand["sibling_offsets"],
                tolerance_milli=sibling_tolerance_milli,
            )
            if sib_score < 0.5:
                continue

        # Weighted multi-scale confidence score.
        if outer_sim is not None and sib_score is not None:
            conf = 0.50 * inner_sim + 0.25 * outer_sim + 0.25 * sib_score
        elif outer_sim is not None:
            conf = 0.65 * inner_sim + 0.35 * outer_sim
        elif sib_score is not None:
            conf = 0.65 * inner_sim + 0.35 * sib_score
        else:
            conf = inner_sim

        scored.append(
            {
                **cand,
                "inner_hamming": inner_hamming,
                "outer_hamming": outer_hamming,
                "inner_similarity": inner_sim,
                "outer_similarity": outer_sim,
                "sibling_consistency": sib_score,
                "confidence": conf,
            }
        )

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if not scored:
        return {
            "hit": False,
            "confidence": 0.0,
            "reason": "all_candidates_rejected_by_ring_gates",
            "candidate_count": len(eval_candidates),
            "latency_ms": elapsed_ms,
        }

    scored.sort(key=lambda item: item["confidence"], reverse=True)
    best = scored[0]
    if best["confidence"] < min_confidence:
        return {
            "hit": False,
            "confidence": float(best["confidence"]),
            "reason": f"confidence_below_threshold:{best['confidence']:.4f}<{min_confidence:.4f}",
            "candidate_count": len(eval_candidates),
            "latency_ms": elapsed_ms,
        }

    # Ambiguity guard: reject when a spatially distinct runner-up matches nearly identically.
    for other in scored[1:]:
        if _roi_iou(best["roi_norm_milli"], other["roi_norm_milli"]) < 0.3:
            if (best["confidence"] - other["confidence"]) < ambiguity_margin:
                return {
                    "hit": False,
                    "confidence": float(best["confidence"]),
                    "reason": "ambiguous_distractor_candidate",
                    "candidate_count": len(eval_candidates),
                    "latency_ms": elapsed_ms,
                }
            break

    roi = best["roi_norm_milli"]
    bbox = best["bbox"]
    center: tuple[int, int] | None = None
    if bbox is not None:
        center = (bbox[0] + bbox[2] // 2, bbox[1] + bbox[3] // 2)

    return {
        "hit": True,
        "confidence": float(best["confidence"]),
        "roi_norm_milli": roi,
        "bbox": bbox,
        "center": center,
        "inner_ring_dhash": best["inner_ring_dhash"],
        "outer_ring_dhash": best["outer_ring_dhash"],
        "inner_hamming": best["inner_hamming"],
        "outer_hamming": best["outer_hamming"],
        "inner_similarity": float(best["inner_similarity"]),
        "outer_similarity": float(best["outer_similarity"]) if best["outer_similarity"] is not None else None,
        "sibling_consistency": float(best["sibling_consistency"]) if best["sibling_consistency"] is not None else None,
        "candidate_count": len(eval_candidates),
        "tokens_used": 0,
        "estimated_cost_usd": 0.0,
        "resolver_kind": LOCAL_ANCHOR_RING_RESOLVER_KIND,
        "latency_ms": elapsed_ms,
        "reason": "local_anchor_ring_healed",
    }


def resolve_local_anchor_ring_drift(
    signal: DriftSignal,
    step: TrajectoryStep,
    playbook: CompiledPlaybook,
    *,
    frame_rgb: tuple[int, int, bytes] | None = None,
    image_bytes: bytes | None = None,
    min_confidence: float = DEFAULT_ANCHOR_RING_MIN_CONFIDENCE,
    inner_max_hamming: int = DEFAULT_ANCHOR_RING_INNER_MAX_HAMMING,
    outer_max_hamming: int = DEFAULT_ANCHOR_RING_OUTER_MAX_HAMMING,
    sibling_tolerance_milli: int = DEFAULT_ANCHOR_RING_SIBLING_TOLERANCE_MILLI,
    resolver_name: str = "local_anchor_ring_drift_resolver",
) -> DriftResolution | None:
    """Attempt a $0, <40ms local multi-scale anchor-ring drift self-heal.

    Returns a resolved ``DriftResolution`` with ``tokens_used == 0``,
    ``estimated_cost_usd == 0.0``, and ``resolver_kind == "local_anchor_ring"``
    when local confidence passes strict false-positive gates; otherwise returns
    ``None`` so the caller escalates to hosted Jev Vision.
    """
    if step.sensitive_redacted:
        return None
    anchor = step.desktop_anchor
    if anchor is None or not anchor.has_anchor_ring():
        return None

    observed = signal.observed_state if isinstance(signal.observed_state, Mapping) else {}
    obs_candidates = observed.get("candidate_regions")
    if obs_candidates is None:
        obs_candidates = observed.get("candidates")
    obs_siblings = observed.get("observed_siblings")
    if obs_siblings is None:
        obs_siblings = observed.get("siblings")
    obs_frame_rgb = frame_rgb if frame_rgb is not None else observed.get("frame_rgb")
    obs_image_bytes = (
        image_bytes
        if image_bytes is not None
        else (observed.get("image_bytes") or observed.get("screenshot_bytes"))
    )

    if not obs_candidates and obs_frame_rgb is None and not obs_image_bytes:
        return None

    match = match_anchor_ring_candidates(
        anchor,
        candidates=obs_candidates if isinstance(obs_candidates, (list, tuple)) else None,
        frame_rgb=obs_frame_rgb,  # type: ignore[arg-type]
        image_bytes=obs_image_bytes if isinstance(obs_image_bytes, (bytes, bytearray)) else None,
        observed_siblings=obs_siblings if isinstance(obs_siblings, (list, tuple)) else None,
        min_confidence=min_confidence,
        inner_max_hamming=inner_max_hamming,
        outer_max_hamming=outer_max_hamming,
        sibling_tolerance_milli=sibling_tolerance_milli,
    )
    if not match.get("hit"):
        return None

    patch: dict[str, Any] = {"roi_norm_milli": match["roi_norm_milli"]}
    if match.get("inner_ring_dhash"):
        patch["inner_ring_dhash"] = match["inner_ring_dhash"]
    if match.get("outer_ring_dhash"):
        patch["outer_ring_dhash"] = match["outer_ring_dhash"]

    patched_step, patch_diff = _apply_anchor_patch(step, patch)
    recovered_grounding: dict[str, Any] = {"roi_norm_milli": list(match["roi_norm_milli"])}
    if match.get("bbox") is not None:
        norm_bbox = list(match["bbox"])
        patch_diff["bbox"] = {"old": None, "new": norm_bbox}
        recovered_grounding["bbox"] = norm_bbox
    if match.get("center") is not None:
        norm_center = list(match["center"])
        patch_diff["center"] = {"old": None, "new": norm_center}
        recovered_grounding["center"] = norm_center
    patched_step.metadata["recovered_grounding"] = recovered_grounding

    latency_ms = float(match["latency_ms"])
    receipt_sha256 = _sha256_hex(
        _canonical_json(
            {
                "confidence": round(float(match["confidence"]), 6),
                "inner_hamming": match["inner_hamming"],
                "outer_hamming": match["outer_hamming"],
                "patch_diff": patch_diff,
                "playbook_id": playbook.playbook_id,
                "resolver_kind": LOCAL_ANCHOR_RING_RESOLVER_KIND,
                "step_index": step.step_index,
            }
        )
    )
    grounding_receipt = {
        "resolved": True,
        "tier_used": LOCAL_ANCHOR_RING_RESOLVER_KIND,
        "resolver_kind": LOCAL_ANCHOR_RING_RESOLVER_KIND,
        "execution_kind": LOCAL_ANCHOR_RING_RESOLVER_KIND,
        "model_id": "",
        "tokens_used": 0,
        "estimated_cost_usd": 0.0,
        "cost_usd_est": 0.0,
        "latency_ms": latency_ms,
        "confidence": float(match["confidence"]),
        "inner_hamming": match["inner_hamming"],
        "outer_hamming": match["outer_hamming"],
        "inner_similarity": match["inner_similarity"],
        "outer_similarity": match["outer_similarity"],
        "sibling_consistency": match["sibling_consistency"],
        "candidate_count": match["candidate_count"],
        "roi_norm_milli": list(match["roi_norm_milli"]),
        "bbox": list(match["bbox"]) if match.get("bbox") is not None else None,
        "center": list(match["center"]) if match.get("center") is not None else None,
        "receipt_sha256": receipt_sha256,
        "reason": "local_anchor_ring_healed",
    }
    heal_provenance = HealProvenanceReceipt(
        heal_id=f"heal-{uuid.uuid4().hex[:12]}",
        playbook_id=playbook.playbook_id,
        old_version=playbook.version,
        new_version=playbook.version + 1,
        old_playbook_sha256=playbook.playbook_sha256,
        new_playbook_sha256="",
        drifted_step_index=step.step_index,
        drift_kind=signal.drift_kind,
        drift_reason=signal.reason,
        patch_diff=copy.deepcopy(patch_diff),
        resolver_name=resolver_name,
        resolver_kind=LOCAL_ANCHOR_RING_RESOLVER_KIND,
        model_id="",
        jev_call_id="",
        jev_receipt_sha256=receipt_sha256,
        heal_latency_ms=latency_ms,
        heal_tokens_used=0,
        heal_cost_usd=0.0,
        postconditions_reverified=False,
        healed_at_utc=_utc_now_iso(),
    )
    return DriftResolution(
        resolved=True,
        patched_step=patched_step,
        patch_diff=patch_diff,
        resolver_name=resolver_name,
        resolver_kind=LOCAL_ANCHOR_RING_RESOLVER_KIND,
        model_id="",
        latency_ms=latency_ms,
        tokens_used=0,
        estimated_cost_usd=0.0,
        jev_call_id="",
        jev_receipt_sha256=receipt_sha256,
        reason="local_anchor_ring_healed",
        tier_used=LOCAL_ANCHOR_RING_RESOLVER_KIND,
        grounding_receipt=grounding_receipt,
        heal_provenance=heal_provenance,
    )


def normalize_trajectory(trajectory: ActionTrajectory) -> ActionTrajectory:
    """Return a normalized, validated, redacted copy of ``trajectory``."""
    norm = copy.deepcopy(trajectory)
    if _has_shell_true_flag(norm.metadata):
        raise CerebellumError("shell execution mode is forbidden in trajectory metadata")

    norm.inputs = _redact_value(norm.inputs)
    norm.outputs = _redact_value(norm.outputs)
    norm.metadata = _redact_value(norm.metadata)

    normalized_steps: list[TrajectoryStep] = []
    for idx, step in enumerate(norm.steps):
        if step.modality not in VALID_ACTION_MODALITIES:
            raise CerebellumError(
                f"Invalid modality {step.modality!r} at step {idx}; "
                f"expected one of {sorted(VALID_ACTION_MODALITIES)}"
            )
        valid_actions = _VALID_ACTIONS_BY_MODALITY[step.modality]
        if step.action not in valid_actions:
            raise CerebellumError(
                f"Invalid action {step.action!r} for modality {step.modality!r} at step {idx}; "
                f"expected one of {sorted(valid_actions)}"
            )
        if _has_shell_true_flag(step.params) or _has_shell_true_flag(step.metadata):
            raise CerebellumError(f"shell execution mode is forbidden at step {idx}")

        step.step_index = idx
        step.params = _redact_value(step.params, redact_all_strings=bool(step.sensitive_redacted))
        step.expected_outputs = _redact_value(step.expected_outputs)
        step.outputs = _redact_value(step.outputs)
        step.metadata = _redact_value(step.metadata)

        if step.desktop_anchor is not None:
            step.desktop_anchor.window_title_pattern = _redact_string(step.desktop_anchor.window_title_pattern)
            if step.sensitive_redacted:
                step.desktop_anchor.pixel_hash_anchor = ""
                step.desktop_anchor.inner_ring_dhash = ""
                step.desktop_anchor.outer_ring_dhash = ""
                step.desktop_anchor.sibling_offsets = _redact_sibling_offsets(
                    step.desktop_anchor.sibling_offsets
                )
            else:
                step.desktop_anchor.pixel_hash_anchor = _validate_pixel_hash_anchor(
                    step.desktop_anchor.pixel_hash_anchor
                )
                step.desktop_anchor.inner_ring_dhash = _validate_pixel_hash_anchor(
                    step.desktop_anchor.inner_ring_dhash
                )
                step.desktop_anchor.outer_ring_dhash = _validate_pixel_hash_anchor(
                    step.desktop_anchor.outer_ring_dhash
                )
                step.desktop_anchor.sibling_offsets = _validate_sibling_offsets(
                    step.desktop_anchor.sibling_offsets
                )

        if step.browser_anchor is not None:
            step.browser_anchor.url_pattern = _redact_string(step.browser_anchor.url_pattern)
            step.browser_anchor.dom_assertion = _redact_value(step.browser_anchor.dom_assertion)
            if step.sensitive_redacted:
                step.browser_anchor.pixel_hash_anchor = ""
            else:
                step.browser_anchor.pixel_hash_anchor = _validate_pixel_hash_anchor(
                    step.browser_anchor.pixel_hash_anchor
                )

        if step.cli_anchor is not None:
            step.cli_anchor.argv = [_redact_string(str(arg)) for arg in step.cli_anchor.argv]
            step.cli_anchor.cwd_pattern = _redact_string(step.cli_anchor.cwd_pattern)
            step.cli_anchor.stdout_contains = _redact_string(step.cli_anchor.stdout_contains)

        if step.sub_playbook_anchor is not None:
            step.sub_playbook_anchor.input_bindings = _redact_value(
                step.sub_playbook_anchor.input_bindings,
                redact_all_strings=bool(step.sensitive_redacted),
            )
            step.sub_playbook_anchor.output_namespace = _redact_string(
                step.sub_playbook_anchor.output_namespace
            )

        if step.hybrid_anchor is not None:
            if step.sensitive_redacted:
                step.hybrid_anchor.prompt_template = (
                    "<REDACTED>" if step.hybrid_anchor.prompt_template else ""
                )
            else:
                step.hybrid_anchor.prompt_template = _redact_string(step.hybrid_anchor.prompt_template)

        normalized_steps.append(step)

    norm.steps = normalized_steps
    if not norm.timestamp_utc:
        norm.timestamp_utc = _utc_now_iso()
    return norm


def compute_trajectory_fingerprint(trajectory: ActionTrajectory) -> str:
    """Compute a deterministic SHA-256 structural fingerprint invariant to variable values."""
    norm = normalize_trajectory(trajectory)
    signatures = [step.structural_signature() for step in norm.steps]
    return _sha256_hex(_canonical_json(signatures))


def is_tier_b_blocked_step(step: TrajectoryStep) -> tuple[bool, str]:
    """Return ``(blocked, reason)`` if ``step`` violates Tier-B autonomous compilation rules."""
    if _has_shell_true_flag(step.params) or _has_shell_true_flag(step.metadata):
        return True, "unsafe_shell_true"

    fragments: list[str] = [step.action]
    _collect_strings(step.params, fragments)
    _collect_strings(step.metadata, fragments)

    if step.desktop_anchor is not None:
        fragments.extend(
            [
                step.desktop_anchor.window_title_pattern,
                step.desktop_anchor.process_name,
                step.desktop_anchor.app_id,
                step.desktop_anchor.uia_automation_id,
                step.desktop_anchor.uia_name,
            ]
        )
        fragments.extend(step.desktop_anchor.uia_path)

    if step.browser_anchor is not None:
        fragments.extend(
            [
                step.browser_anchor.url_pattern,
                step.browser_anchor.css_selector,
                step.browser_anchor.ax_name,
                step.browser_anchor.data_testid,
            ]
        )
        _collect_strings(step.browser_anchor.dom_assertion, fragments)

    cli_command_text = ""
    if step.cli_anchor is not None:
        cli_command_text = " ".join(step.cli_anchor.argv)
        fragments.append(cli_command_text)
        fragments.append(step.cli_anchor.cwd_pattern)

    if step.sub_playbook_anchor is not None:
        fragments.append(step.sub_playbook_anchor.target_playbook_id)
        fragments.append(step.sub_playbook_anchor.output_namespace)
        _collect_strings(step.sub_playbook_anchor.input_bindings, fragments)

    if step.hybrid_anchor is not None:
        if step.hybrid_anchor.prompt_template:
            fragments.append(step.hybrid_anchor.prompt_template)
        _collect_strings(step.hybrid_anchor.expected_schema, fragments)

    combined = " | ".join(part for part in fragments if part)

    for pattern, reason in _TIER_B_DESTRUCTIVE_PATTERNS:
        if cli_command_text and pattern.search(cli_command_text):
            return True, reason
        if pattern.search(combined):
            return True, reason

    payment_match = _TIER_B_PAYMENT_RE.search(combined)
    if payment_match is not None:
        return True, f"tier_b_payment_or_billing:{payment_match.group(1).lower()}"

    auth_match = _TIER_B_AUTH_WALL_RE.search(combined)
    if auth_match is not None:
        return True, f"tier_b_auth_or_challenge_wall:{auth_match.group(1).lower()}"

    return False, ""


@dataclass
class TrajectoryCluster:
    cluster_id: str
    fingerprint: str
    workflow_name: str
    trajectory_ids: list[str]
    trajectories: list[ActionTrajectory]
    support_count: int
    verified_count: int
    inferred_params: list[InputParamSpec]
    variable_fields: dict[str, list[Any]]
    invariant_step_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "cluster_id": str(self.cluster_id),
            "fingerprint": str(self.fingerprint),
            "workflow_name": str(self.workflow_name),
            "trajectory_ids": list(self.trajectory_ids),
            "trajectories": [traj.to_dict() for traj in self.trajectories],
            "support_count": int(self.support_count),
            "verified_count": int(self.verified_count),
            "inferred_params": [spec.to_dict() for spec in self.inferred_params],
            "variable_fields": copy.deepcopy(self.variable_fields),
            "invariant_step_count": int(self.invariant_step_count),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TrajectoryCluster:
        if not isinstance(data, Mapping):
            raise CerebellumError("TrajectoryCluster must be a mapping")
        return cls(
            cluster_id=str(data["cluster_id"]),
            fingerprint=str(data["fingerprint"]),
            workflow_name=str(data["workflow_name"]),
            trajectory_ids=[str(t) for t in (data.get("trajectory_ids") or [])],
            trajectories=[ActionTrajectory.from_dict(t) for t in (data.get("trajectories") or [])],
            support_count=_require_exact_int(data.get("support_count", 0), "TrajectoryCluster.support_count", minimum=0),
            verified_count=_require_exact_int(data.get("verified_count", 0), "TrajectoryCluster.verified_count", minimum=0),
            inferred_params=[InputParamSpec.from_dict(dict(p)) for p in (data.get("inferred_params") or [])],
            variable_fields=copy.deepcopy(dict(data.get("variable_fields") or {})),
            invariant_step_count=_require_exact_int(
                data.get("invariant_step_count", 0),
                "TrajectoryCluster.invariant_step_count",
                minimum=0,
            ),
        )


def _analyze_cluster_parametrization(
    trajectories: Sequence[ActionTrajectory],
) -> tuple[list[InputParamSpec], dict[str, list[Any]], list[TrajectoryStep], int]:
    """Infer typed ``InputParamSpec``s, ``variable_fields``, template steps, and invariant count."""
    first = trajectories[0]
    param_map: dict[str, InputParamSpec] = {}
    variable_fields: dict[str, list[Any]] = {}
    synth_values_index: list[tuple[str, list[Any]]] = []

    all_input_keys = sorted({k for traj in trajectories for k in traj.inputs.keys()})
    common_input_keys = sorted(
        set.intersection(*(set(traj.inputs.keys()) for traj in trajectories)) if trajectories else set()
    )

    for key in all_input_keys:
        present_vals = [traj.inputs[key] for traj in trajectories if key in traj.inputs]
        ptype = _infer_common_param_type(present_vals)
        is_required = len(present_vals) == len(trajectories)
        param_map[key] = InputParamSpec(name=key, param_type=ptype, required=is_required)
        if len(present_vals) > 1 and any(not _strict_equal(v, present_vals[0]) for v in present_vals[1:]):
            variable_fields[f"inputs.{key}"] = copy.deepcopy(present_vals)
        elif not is_required:
            variable_fields[f"inputs.{key}"] = copy.deepcopy(present_vals)

    def _register_synth_param(base_name: str, values: list[Any]) -> str:
        for existing_name, existing_vals in synth_values_index:
            if len(existing_vals) == len(values) and all(
                _strict_equal(a, b) for a, b in zip(existing_vals, values)
            ):
                return existing_name
        candidate = base_name
        suffix = 2
        while candidate in param_map:
            candidate = f"{base_name}_{suffix}"
            suffix += 1
        ptype = _infer_common_param_type(values)
        param_map[candidate] = InputParamSpec(name=candidate, param_type=ptype, required=True)
        synth_values_index.append((candidate, copy.deepcopy(values)))
        return candidate

    def _bind_values(values: list[Any], field_label: str, base_name: str, *, allow_substring: bool = True) -> Any:
        if all(_strict_equal(v, values[0]) for v in values[1:]):
            return copy.deepcopy(values[0])
        variable_fields[field_label] = copy.deepcopy(values)
        for key in common_input_keys:
            if all(_strict_equal(val, traj.inputs[key]) for val, traj in zip(values, trajectories)):
                return f"{{{{{key}}}}}"
        if allow_substring and all(isinstance(v, str) for v in values):
            template = _try_match_string_template(values, trajectories)
            if template is not None:
                return template
        synth_name = _register_synth_param(base_name, values)
        return f"{{{{{synth_name}}}}}"

    template_steps: list[TrajectoryStep] = []
    invariant_step_count = 0

    for step_idx in range(len(first.steps)):
        step_group = [traj.steps[step_idx] for traj in trajectories]
        tmpl = copy.deepcopy(step_group[0])
        before_fields = len(variable_fields)

        param_keys = sorted(tmpl.params.keys())
        for pkey in param_keys:
            vals = [s.params[pkey] for s in step_group]
            safe_key = _slugify(pkey).replace("-", "_")
            tmpl.params[pkey] = _bind_values(
                vals,
                f"steps[{step_idx}].params.{pkey}",
                f"step{step_idx}_{safe_key}",
                allow_substring=True,
            )

        if tmpl.browser_anchor is not None:
            url_vals = [s.browser_anchor.url_pattern if s.browser_anchor is not None else "" for s in step_group]
            tmpl.browser_anchor.url_pattern = _bind_values(
                url_vals,
                f"steps[{step_idx}].browser_anchor.url_pattern",
                f"step{step_idx}_url",
                allow_substring=True,
            )

        if tmpl.cli_anchor is not None:
            cwd_vals = [s.cli_anchor.cwd_pattern if s.cli_anchor is not None else "" for s in step_group]
            tmpl.cli_anchor.cwd_pattern = _bind_values(
                cwd_vals,
                f"steps[{step_idx}].cli_anchor.cwd_pattern",
                f"step{step_idx}_cwd",
                allow_substring=True,
            )
            argv_len = len(tmpl.cli_anchor.argv)
            if all(s.cli_anchor is not None and len(s.cli_anchor.argv) == argv_len for s in step_group):
                new_argv: list[str] = []
                for arg_idx in range(argv_len):
                    arg_vals = [s.cli_anchor.argv[arg_idx] for s in step_group if s.cli_anchor is not None]
                    new_argv.append(
                        _bind_values(
                            arg_vals,
                            f"steps[{step_idx}].cli_anchor.argv[{arg_idx}]",
                            f"step{step_idx}_arg{arg_idx}",
                            allow_substring=True,
                        )
                    )
                tmpl.cli_anchor.argv = new_argv

        if tmpl.desktop_anchor is not None:
            title_vals = [
                s.desktop_anchor.window_title_pattern if s.desktop_anchor is not None else ""
                for s in step_group
            ]
            tmpl.desktop_anchor.window_title_pattern = _bind_values(
                title_vals,
                f"steps[{step_idx}].desktop_anchor.window_title_pattern",
                f"step{step_idx}_window_title",
                allow_substring=True,
            )

        if tmpl.sub_playbook_anchor is not None and all(
            s.sub_playbook_anchor is not None for s in step_group
        ):
            for bkey in sorted(tmpl.sub_playbook_anchor.input_bindings.keys()):
                if all(
                    s.sub_playbook_anchor is not None and bkey in s.sub_playbook_anchor.input_bindings
                    for s in step_group
                ):
                    bvals = [
                        s.sub_playbook_anchor.input_bindings[bkey]
                        for s in step_group
                        if s.sub_playbook_anchor is not None
                    ]
                    safe_bkey = _slugify(bkey).replace("-", "_")
                    tmpl.sub_playbook_anchor.input_bindings[bkey] = _bind_values(
                        bvals,
                        f"steps[{step_idx}].sub_playbook_anchor.input_bindings.{bkey}",
                        f"step{step_idx}_bind_{safe_bkey}",
                        allow_substring=True,
                    )

        if tmpl.hybrid_anchor is not None and all(s.hybrid_anchor is not None for s in step_group):
            prompt_vals = [
                s.hybrid_anchor.prompt_template
                for s in step_group
                if s.hybrid_anchor is not None
            ]
            tmpl.hybrid_anchor.prompt_template = _bind_values(
                prompt_vals,
                f"steps[{step_idx}].hybrid_anchor.prompt_template",
                f"step{step_idx}_prompt",
                allow_substring=True,
            )

        if len(variable_fields) == before_fields:
            invariant_step_count += 1
        template_steps.append(tmpl)

    inferred_params = [param_map[k] for k in sorted(param_map.keys())]
    return inferred_params, variable_fields, template_steps, invariant_step_count


def cluster_trajectories(
    trajectories: Sequence[ActionTrajectory],
    *,
    min_support: int = 2,
    require_verified: bool = True,
    require_live_provenance: bool = True,
) -> list[TrajectoryCluster]:
    """Normalize, fingerprint, group, and parametrize recurring trajectories."""
    _require_exact_int(min_support, "min_support", minimum=1)
    grouped: dict[str, list[ActionTrajectory]] = defaultdict(list)

    for raw_traj in trajectories:
        norm = normalize_trajectory(raw_traj)
        if require_verified and not norm.is_verified_deterministic():
            continue
        if require_live_provenance and norm.provenance != "live_execution":
            continue
        fp = _sha256_hex(_canonical_json([s.structural_signature() for s in norm.steps]))
        grouped[fp].append(norm)

    clusters: list[TrajectoryCluster] = []
    for fp in sorted(grouped.keys()):
        group = grouped[fp]
        if len(group) < min_support:
            continue
        inferred_params, variable_fields, _template_steps, invariant_count = _analyze_cluster_parametrization(group)
        workflow_name = group[0].workflow_name
        verified_count = sum(1 for t in group if t.is_verified_deterministic())
        clusters.append(
            TrajectoryCluster(
                cluster_id=f"cluster-{_slugify(workflow_name)}-{fp[:12]}",
                fingerprint=fp,
                workflow_name=workflow_name,
                trajectory_ids=[t.trajectory_id for t in group],
                trajectories=group,
                support_count=len(group),
                verified_count=verified_count,
                inferred_params=inferred_params,
                variable_fields=variable_fields,
                invariant_step_count=invariant_count,
            )
        )
    return clusters


# ===========================================================================
# 2.4 Compiled Playbook, SHA-256 Sealer & Compiler
# ===========================================================================


@dataclass
class PlaybookVerificationReceipt:
    playbook_id: str
    version: int
    playbook_sha256: str
    verified: bool
    dry_run: bool
    elapsed_ms: float
    under_50ms_sla: bool
    tokens_used: int
    estimated_cost_usd: float
    execution_tier: str
    steps_executed: int
    postconditions_passed: int
    postconditions_total: int
    drift_signals: list[dict[str, Any]] = field(default_factory=list)
    outputs: dict[str, Any] = field(default_factory=dict)
    error_message: str = ""
    timestamp_utc: str = ""
    under_40ms_sla: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "playbook_id": str(self.playbook_id),
            "version": int(self.version),
            "playbook_sha256": str(self.playbook_sha256),
            "verified": bool(self.verified),
            "dry_run": bool(self.dry_run),
            "elapsed_ms": float(self.elapsed_ms),
            "under_50ms_sla": bool(self.under_50ms_sla),
            "under_40ms_sla": bool(self.under_40ms_sla),
            "tokens_used": int(self.tokens_used),
            "estimated_cost_usd": float(self.estimated_cost_usd),
            "execution_tier": str(self.execution_tier),
            "steps_executed": int(self.steps_executed),
            "postconditions_passed": int(self.postconditions_passed),
            "postconditions_total": int(self.postconditions_total),
            "drift_signals": copy.deepcopy(self.drift_signals),
            "outputs": copy.deepcopy(self.outputs),
            "error_message": str(self.error_message),
            "timestamp_utc": str(self.timestamp_utc),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PlaybookVerificationReceipt:
        if not isinstance(data, Mapping):
            raise CerebellumError("PlaybookVerificationReceipt must be a mapping")
        elapsed_ms = float(data.get("elapsed_ms", 0.0))
        raw_u40 = data.get("under_40ms_sla")
        under_40ms_sla = (elapsed_ms < DEFAULT_LOCAL_REPLAY_SLA_MS) if raw_u40 is None else bool(raw_u40)
        return cls(
            playbook_id=str(data["playbook_id"]),
            version=_require_exact_int(data["version"], "PlaybookVerificationReceipt.version", minimum=1),
            playbook_sha256=str(data.get("playbook_sha256", "")),
            verified=bool(data.get("verified", False)),
            dry_run=bool(data.get("dry_run", False)),
            elapsed_ms=elapsed_ms,
            under_50ms_sla=bool(data.get("under_50ms_sla", False)),
            under_40ms_sla=under_40ms_sla,
            tokens_used=_require_exact_int(data.get("tokens_used", 0), "PlaybookVerificationReceipt.tokens_used", minimum=0),
            estimated_cost_usd=float(data.get("estimated_cost_usd", 0.0)),
            execution_tier=str(data.get("execution_tier", "failed")),
            steps_executed=_require_exact_int(
                data.get("steps_executed", 0),
                "PlaybookVerificationReceipt.steps_executed",
                minimum=0,
            ),
            postconditions_passed=_require_exact_int(
                data.get("postconditions_passed", 0),
                "PlaybookVerificationReceipt.postconditions_passed",
                minimum=0,
            ),
            postconditions_total=_require_exact_int(
                data.get("postconditions_total", 0),
                "PlaybookVerificationReceipt.postconditions_total",
                minimum=0,
            ),
            drift_signals=copy.deepcopy(list(data.get("drift_signals") or [])),
            outputs=copy.deepcopy(dict(data.get("outputs") or {})),
            error_message=str(data.get("error_message", "")),
            timestamp_utc=str(data.get("timestamp_utc", "")),
        )


@dataclass
class CompiledPlaybook:
    playbook_id: str
    workflow_name: str
    version: int = 1
    parent_version: int | None = None
    parent_sha256: str = ""
    fingerprint: str = ""
    schema_version: str = CEREBELLUM_SCHEMA_VERSION
    input_schema: list[InputParamSpec] = field(default_factory=list)
    preconditions: list[SkillCondition] = field(default_factory=list)
    steps: list[TrajectoryStep] = field(default_factory=list)
    postconditions: list[SkillCondition] = field(default_factory=list)
    source_trajectory_ids: list[str] = field(default_factory=list)
    support_count: int = 0
    provenance: str = "live_execution"
    compiled_at_utc: str = ""
    heal_history: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    playbook_sha256: str = ""

    def compute_sha256(self) -> str:
        sanitized_history: list[dict[str, Any]] = []
        for entry in self.heal_history:
            if isinstance(entry, Mapping):
                stripped = {k: copy.deepcopy(v) for k, v in entry.items() if k != "new_playbook_sha256"}
                sanitized_history.append(stripped)
            else:
                sanitized_history.append(copy.deepcopy(entry))

        content = {
            "playbook_id": str(self.playbook_id),
            "workflow_name": str(self.workflow_name),
            "version": int(self.version),
            "parent_version": int(self.parent_version) if self.parent_version is not None else None,
            "parent_sha256": str(self.parent_sha256),
            "fingerprint": str(self.fingerprint),
            "schema_version": str(self.schema_version),
            "input_schema": [spec.to_dict() for spec in self.input_schema],
            "preconditions": [cond.to_dict() for cond in self.preconditions],
            "steps": [step.to_dict() for step in self.steps],
            "postconditions": [cond.to_dict() for cond in self.postconditions],
            "source_trajectory_ids": list(self.source_trajectory_ids),
            "support_count": int(self.support_count),
            "provenance": str(self.provenance),
            "heal_history": sanitized_history,
        }
        if self.metadata:
            content["metadata"] = copy.deepcopy(self.metadata)
        return _sha256_hex(_canonical_json(content))

    def seal(self) -> CompiledPlaybook:
        self.playbook_sha256 = self.compute_sha256()
        return self

    def verify_seal(self) -> tuple[bool, str]:
        if not isinstance(self.playbook_sha256, str) or not self.playbook_sha256.strip():
            return False, "missing playbook_sha256 seal"
        expected = self.compute_sha256()
        if not hmac.compare_digest(self.playbook_sha256, expected):
            return False, f"playbook_sha256 mismatch: expected {expected}, got {self.playbook_sha256}"
        if self.heal_history:
            last_entry = self.heal_history[-1]
            if isinstance(last_entry, Mapping):
                stamped = last_entry.get("new_playbook_sha256")
                if isinstance(stamped, str) and stamped.strip():
                    if not hmac.compare_digest(stamped, self.playbook_sha256):
                        return (
                            False,
                            f"heal_history latest new_playbook_sha256 mismatch: "
                            f"expected {self.playbook_sha256}, got {stamped}",
                        )
        return True, "ok"

    def validate_inputs(self, inputs: Mapping[str, Any]) -> tuple[bool, dict[str, Any], str]:
        if not isinstance(inputs, Mapping):
            return False, {}, f"inputs must be a mapping, got {type(inputs).__name__}"
        validated: dict[str, Any] = {}
        declared_names = {spec.name for spec in self.input_schema}
        for spec in self.input_schema:
            if spec.name in inputs:
                val = inputs[spec.name]
                if not _matches_param_type(val, spec.param_type):
                    return (
                        False,
                        {},
                        f"input {spec.name!r} expected type {spec.param_type!r}, got {type(val).__name__}",
                    )
                if spec.allowed_values is not None and not any(
                    _strict_equal(val, allowed) for allowed in spec.allowed_values
                ):
                    return (
                        False,
                        {},
                        f"input {spec.name!r}={val!r} not in allowed_values {spec.allowed_values!r}",
                    )
                validated[spec.name] = copy.deepcopy(val)
            elif spec.required:
                return False, {}, f"missing required input {spec.name!r}"
            elif spec.default is not None:
                validated[spec.name] = copy.deepcopy(spec.default)
        for key, val in inputs.items():
            if key not in declared_names:
                validated[str(key)] = copy.deepcopy(val)
        return True, validated, ""

    def render_steps(
        self,
        inputs: Mapping[str, Any],
        step_outputs: Sequence[Mapping[str, Any]] = (),
    ) -> list[TrajectoryStep]:
        defer_missing_steps = len(step_outputs) == 0
        return [
            _render_single_step(
                step,
                inputs,
                step_outputs=step_outputs,
                defer_missing_steps=defer_missing_steps,
            )
            for step in self.steps
        ]

    def save(self, path: Path | str) -> Path:
        target = Path(path)
        return _atomic_write_json(target, self.to_dict())

    @classmethod
    def load(cls, path: Path | str) -> CompiledPlaybook:
        target = Path(path)
        raw = json.loads(target.read_text(encoding="utf-8"))
        return cls.from_dict(raw)

    def to_dict(self) -> dict[str, Any]:
        return {
            "playbook_id": str(self.playbook_id),
            "workflow_name": str(self.workflow_name),
            "version": int(self.version),
            "parent_version": int(self.parent_version) if self.parent_version is not None else None,
            "parent_sha256": str(self.parent_sha256),
            "fingerprint": str(self.fingerprint),
            "schema_version": str(self.schema_version),
            "input_schema": [spec.to_dict() for spec in self.input_schema],
            "preconditions": [cond.to_dict() for cond in self.preconditions],
            "steps": [step.to_dict() for step in self.steps],
            "postconditions": [cond.to_dict() for cond in self.postconditions],
            "source_trajectory_ids": list(self.source_trajectory_ids),
            "support_count": int(self.support_count),
            "provenance": str(self.provenance),
            "compiled_at_utc": str(self.compiled_at_utc),
            "heal_history": copy.deepcopy(self.heal_history),
            "metadata": copy.deepcopy(self.metadata),
            "playbook_sha256": str(self.playbook_sha256),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CompiledPlaybook:
        if not isinstance(data, Mapping):
            raise CerebellumError("CompiledPlaybook must be a mapping")
        raw_parent_version = data.get("parent_version")
        parent_version = (
            _require_exact_int(raw_parent_version, "CompiledPlaybook.parent_version", minimum=1)
            if raw_parent_version is not None
            else None
        )
        return cls(
            playbook_id=str(data["playbook_id"]),
            workflow_name=str(data["workflow_name"]),
            version=_require_exact_int(data.get("version", 1), "CompiledPlaybook.version", minimum=1),
            parent_version=parent_version,
            parent_sha256=str(data.get("parent_sha256", "")),
            fingerprint=str(data.get("fingerprint", "")),
            schema_version=str(data.get("schema_version", CEREBELLUM_SCHEMA_VERSION)),
            input_schema=[InputParamSpec.from_dict(dict(s)) for s in (data.get("input_schema") or [])],
            preconditions=[SkillCondition.from_dict(dict(c)) for c in (data.get("preconditions") or [])],
            steps=[TrajectoryStep.from_dict(s) for s in (data.get("steps") or [])],
            postconditions=[SkillCondition.from_dict(dict(c)) for c in (data.get("postconditions") or [])],
            source_trajectory_ids=[str(t) for t in (data.get("source_trajectory_ids") or [])],
            support_count=_require_exact_int(data.get("support_count", 0), "CompiledPlaybook.support_count", minimum=0),
            provenance=str(data.get("provenance", "live_execution")),
            compiled_at_utc=str(data.get("compiled_at_utc", "")),
            heal_history=copy.deepcopy(list(data.get("heal_history") or [])),
            metadata=copy.deepcopy(dict(data.get("metadata") or {})),
            playbook_sha256=str(data.get("playbook_sha256", "")),
        )


# ===========================================================================
# 2.5 Drift Detection, Hosted Jev Vision Self-Healer & Replay Engine
# ===========================================================================


@dataclass
class DriftSignal:
    playbook_id: str
    playbook_version: int
    step_index: int
    modality: str
    drift_kind: str
    reason: str
    expected_anchor: dict[str, Any]
    observed_state: dict[str, Any]
    pixel_hamming_distance: int | None = None
    postcondition_violations: list[str] = field(default_factory=list)
    detected_at_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "playbook_id": str(self.playbook_id),
            "playbook_version": int(self.playbook_version),
            "step_index": int(self.step_index),
            "modality": str(self.modality),
            "drift_kind": str(self.drift_kind),
            "reason": str(self.reason),
            "expected_anchor": copy.deepcopy(self.expected_anchor),
            "observed_state": copy.deepcopy(self.observed_state),
            "pixel_hamming_distance": (
                int(self.pixel_hamming_distance) if self.pixel_hamming_distance is not None else None
            ),
            "postcondition_violations": list(self.postcondition_violations),
            "detected_at_utc": str(self.detected_at_utc),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DriftSignal:
        if not isinstance(data, Mapping):
            raise CerebellumError("DriftSignal must be a mapping")
        raw_dist = data.get("pixel_hamming_distance")
        dist = _require_exact_int(raw_dist, "DriftSignal.pixel_hamming_distance", minimum=0) if raw_dist is not None else None
        return cls(
            playbook_id=str(data["playbook_id"]),
            playbook_version=_require_exact_int(data["playbook_version"], "DriftSignal.playbook_version", minimum=1),
            step_index=_require_exact_int(data["step_index"], "DriftSignal.step_index", minimum=0),
            modality=str(data["modality"]),
            drift_kind=str(data["drift_kind"]),
            reason=str(data.get("reason", "")),
            expected_anchor=copy.deepcopy(dict(data.get("expected_anchor") or {})),
            observed_state=copy.deepcopy(dict(data.get("observed_state") or {})),
            pixel_hamming_distance=dist,
            postcondition_violations=[str(v) for v in (data.get("postcondition_violations") or [])],
            detected_at_utc=str(data.get("detected_at_utc", "")),
        )


@dataclass
class DriftResolution:
    resolved: bool
    patched_step: TrajectoryStep | None = None
    patch_diff: dict[str, Any] = field(default_factory=dict)
    resolver_name: str = ""
    resolver_kind: str = HOSTED_JEV_VISION_EXECUTION_KIND
    model_id: str = HOSTED_JEV_VISION_MODEL
    latency_ms: float = 0.0
    tokens_used: int = 0
    estimated_cost_usd: float = 0.0
    jev_call_id: str = ""
    jev_receipt_sha256: str = ""
    reason: str = ""
    tier_used: str = ""
    grounding_receipt: dict[str, Any] = field(default_factory=dict)
    heal_provenance: HealProvenanceReceipt | dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        raw_prov = self.heal_provenance
        if isinstance(raw_prov, HealProvenanceReceipt):
            prov_dict: dict[str, Any] | None = raw_prov.to_dict()
        elif isinstance(raw_prov, Mapping):
            prov_dict = copy.deepcopy(dict(raw_prov))
        else:
            prov_dict = None
        return {
            "resolved": bool(self.resolved),
            "patched_step": self.patched_step.to_dict() if self.patched_step is not None else None,
            "patch_diff": copy.deepcopy(self.patch_diff),
            "resolver_name": str(self.resolver_name),
            "resolver_kind": str(self.resolver_kind),
            "model_id": str(self.model_id),
            "latency_ms": float(self.latency_ms),
            "tokens_used": int(self.tokens_used),
            "estimated_cost_usd": float(self.estimated_cost_usd),
            "jev_call_id": str(self.jev_call_id),
            "jev_receipt_sha256": str(self.jev_receipt_sha256),
            "reason": str(self.reason),
            "tier_used": str(self.tier_used),
            "grounding_receipt": copy.deepcopy(self.grounding_receipt),
            "heal_provenance": prov_dict,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DriftResolution:
        if not isinstance(data, Mapping):
            raise CerebellumError("DriftResolution must be a mapping")
        raw_step = data.get("patched_step")
        raw_grounding_receipt = data.get("grounding_receipt")
        grounding_receipt = (
            copy.deepcopy(dict(raw_grounding_receipt))
            if isinstance(raw_grounding_receipt, Mapping)
            else {}
        )
        raw_prov = data.get("heal_provenance")
        heal_provenance: HealProvenanceReceipt | dict[str, Any] | None = None
        if isinstance(raw_prov, HealProvenanceReceipt):
            heal_provenance = raw_prov
        elif isinstance(raw_prov, Mapping):
            try:
                heal_provenance = HealProvenanceReceipt.from_dict(raw_prov)
            except (KeyError, ValueError, TypeError):
                heal_provenance = copy.deepcopy(dict(raw_prov))
        return cls(
            resolved=bool(data.get("resolved", False)),
            patched_step=TrajectoryStep.from_dict(raw_step) if raw_step is not None else None,
            patch_diff=copy.deepcopy(dict(data.get("patch_diff") or {})),
            resolver_name=str(data.get("resolver_name", "")),
            resolver_kind=str(data.get("resolver_kind", HOSTED_JEV_VISION_EXECUTION_KIND)),
            model_id=str(data.get("model_id", HOSTED_JEV_VISION_MODEL)),
            latency_ms=float(data.get("latency_ms", 0.0)),
            tokens_used=_require_exact_int(data.get("tokens_used", 0), "DriftResolution.tokens_used", minimum=0),
            estimated_cost_usd=float(data.get("estimated_cost_usd", 0.0)),
            jev_call_id=str(data.get("jev_call_id", "")),
            jev_receipt_sha256=str(data.get("jev_receipt_sha256", "")),
            reason=str(data.get("reason", "")),
            tier_used=str(data.get("tier_used", "")),
            grounding_receipt=grounding_receipt,
            heal_provenance=heal_provenance,
        )


@dataclass
class HealProvenanceReceipt:
    heal_id: str
    playbook_id: str
    old_version: int
    new_version: int
    old_playbook_sha256: str
    new_playbook_sha256: str
    drifted_step_index: int
    drift_kind: str
    drift_reason: str
    patch_diff: dict[str, Any]
    resolver_name: str
    resolver_kind: str
    model_id: str
    jev_call_id: str
    jev_receipt_sha256: str
    heal_latency_ms: float
    heal_tokens_used: int
    heal_cost_usd: float
    postconditions_reverified: bool
    healed_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "heal_id": str(self.heal_id),
            "playbook_id": str(self.playbook_id),
            "old_version": int(self.old_version),
            "new_version": int(self.new_version),
            "old_playbook_sha256": str(self.old_playbook_sha256),
            "new_playbook_sha256": str(self.new_playbook_sha256),
            "drifted_step_index": int(self.drifted_step_index),
            "drift_kind": str(self.drift_kind),
            "drift_reason": str(self.drift_reason),
            "patch_diff": copy.deepcopy(self.patch_diff),
            "resolver_name": str(self.resolver_name),
            "resolver_kind": str(self.resolver_kind),
            "model_id": str(self.model_id),
            "jev_call_id": str(self.jev_call_id),
            "jev_receipt_sha256": str(self.jev_receipt_sha256),
            "heal_latency_ms": float(self.heal_latency_ms),
            "heal_tokens_used": int(self.heal_tokens_used),
            "heal_cost_usd": float(self.heal_cost_usd),
            "postconditions_reverified": bool(self.postconditions_reverified),
            "healed_at_utc": str(self.healed_at_utc),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HealProvenanceReceipt:
        if not isinstance(data, Mapping):
            raise CerebellumError("HealProvenanceReceipt must be a mapping")
        return cls(
            heal_id=str(data["heal_id"]),
            playbook_id=str(data["playbook_id"]),
            old_version=_require_exact_int(data["old_version"], "HealProvenanceReceipt.old_version", minimum=1),
            new_version=_require_exact_int(data["new_version"], "HealProvenanceReceipt.new_version", minimum=1),
            old_playbook_sha256=str(data.get("old_playbook_sha256", "")),
            new_playbook_sha256=str(data.get("new_playbook_sha256", "")),
            drifted_step_index=_require_exact_int(
                data["drifted_step_index"],
                "HealProvenanceReceipt.drifted_step_index",
                minimum=0,
            ),
            drift_kind=str(data.get("drift_kind", "")),
            drift_reason=str(data.get("drift_reason", "")),
            patch_diff=copy.deepcopy(dict(data.get("patch_diff") or {})),
            resolver_name=str(data.get("resolver_name", "")),
            resolver_kind=str(data.get("resolver_kind", HOSTED_JEV_VISION_EXECUTION_KIND)),
            model_id=str(data.get("model_id", HOSTED_JEV_VISION_MODEL)),
            jev_call_id=str(data.get("jev_call_id", "")),
            jev_receipt_sha256=str(data.get("jev_receipt_sha256", "")),
            heal_latency_ms=float(data.get("heal_latency_ms", 0.0)),
            heal_tokens_used=_require_exact_int(
                data.get("heal_tokens_used", 0),
                "HealProvenanceReceipt.heal_tokens_used",
                minimum=0,
            ),
            heal_cost_usd=float(data.get("heal_cost_usd", 0.0)),
            postconditions_reverified=bool(data.get("postconditions_reverified", False)),
            healed_at_utc=str(data.get("healed_at_utc", "")),
        )


PlaybookRegistry = Mapping[str, CompiledPlaybook] | Callable[[str, int | None], CompiledPlaybook | None]
DriftResolver = Callable[[DriftSignal, TrajectoryStep, CompiledPlaybook], DriftResolution | None]
StepExecutor = Callable[[TrajectoryStep, dict[str, Any], dict[str, Any]], dict[str, Any]]


def _build_default_conditions(
    input_schema: Sequence[InputParamSpec],
    trajectories: Sequence[ActionTrajectory],
    explicit_pre: list[SkillCondition] | None,
    explicit_post: list[SkillCondition] | None,
) -> tuple[list[SkillCondition], list[SkillCondition]]:
    if explicit_pre is not None:
        pre = [copy.deepcopy(c) for c in explicit_pre]
    else:
        pre = [
            SkillCondition(
                name=f"input_{spec.name}_exists",
                field_path=f"inputs.{spec.name}",
                operator="exists",
            )
            for spec in input_schema
            if spec.required
        ]

    if explicit_post is not None:
        post = [copy.deepcopy(c) for c in explicit_post]
    else:
        post = []
        common_output_keys: set[str] = set()
        if trajectories:
            common_output_keys = set(trajectories[0].outputs.keys())
            for traj in trajectories[1:]:
                common_output_keys &= set(traj.outputs.keys())
        for key in sorted(common_output_keys):
            post.append(
                SkillCondition(
                    name=f"output_{key}_exists",
                    field_path=f"outputs.{key}",
                    operator="exists",
                )
            )
        if not post and trajectories:
            first_step_out_keys = set(trajectories[0].steps[-1].expected_outputs.keys() or trajectories[0].steps[-1].outputs.keys())
            for key in sorted(first_step_out_keys):
                post.append(
                    SkillCondition(
                        name=f"step_output_{key}_exists",
                        field_path=f"outputs.{key}",
                        operator="exists",
                    )
                )
    return pre, post


class ProceduralCerebellumCompiler:
    """Compiles verified multi-modal action trajectories into SHA-256-sealed playbooks."""

    def __init__(
        self,
        *,
        min_support: int = 2,
        require_live_provenance: bool = True,
        max_dry_run_ms: float = DEFAULT_SLA_MS,
        enforce_tier_b_gate: bool = True,
    ) -> None:
        self.min_support = _require_exact_int(min_support, "min_support", minimum=1)
        self.require_live_provenance = bool(require_live_provenance)
        self.max_dry_run_ms = float(max_dry_run_ms)
        self.enforce_tier_b_gate = bool(enforce_tier_b_gate)

    def _validate_and_gate(self, trajectories: Sequence[ActionTrajectory]) -> list[ActionTrajectory]:
        if len(trajectories) < self.min_support:
            raise CompilationGateError(
                f"Insufficient trajectory support: got {len(trajectories)}, need >= {self.min_support}"
            )
        seen_ids: set[str] = set()
        normalized: list[ActionTrajectory] = []
        for raw_traj in trajectories:
            if raw_traj.trajectory_id in seen_ids:
                raise CompilationGateError(f"Duplicate trajectory_id detected: {raw_traj.trajectory_id!r}")
            seen_ids.add(raw_traj.trajectory_id)
            norm = normalize_trajectory(raw_traj)
            if not norm.is_verified_deterministic():
                raise CompilationGateError(
                    f"Trajectory {norm.trajectory_id!r} is not deterministically verified"
                )
            if self.require_live_provenance and norm.provenance != "live_execution":
                raise CompilationGateError(
                    f"Trajectory {norm.trajectory_id!r} has non-live provenance {norm.provenance!r}"
                )
            if self.enforce_tier_b_gate:
                for step in norm.steps:
                    blocked, reason = is_tier_b_blocked_step(step)
                    if blocked:
                        raise TierBCompilationBlockedError(
                            f"Trajectory {norm.trajectory_id!r} step {step.step_index} blocked by Tier-B gate: {reason}"
                        )
            normalized.append(norm)

        fingerprints = {
            _sha256_hex(_canonical_json([s.structural_signature() for s in t.steps]))
            for t in normalized
        }
        if len(fingerprints) != 1:
            raise CompilationGateError(
                f"Trajectories do not share a single structural fingerprint: {sorted(fingerprints)}"
            )
        return normalized

    def _run_dry_run_verification(
        self,
        playbook: CompiledPlaybook,
        sample_trajectory: ActionTrajectory,
        dry_run_executor: StepExecutor | None,
    ) -> PlaybookVerificationReceipt:
        t0 = time.perf_counter()
        seal_ok, seal_reason = playbook.verify_seal()
        if not seal_ok:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return PlaybookVerificationReceipt(
                playbook_id=playbook.playbook_id,
                version=playbook.version,
                playbook_sha256=playbook.playbook_sha256,
                verified=False,
                dry_run=True,
                elapsed_ms=elapsed_ms,
                under_50ms_sla=elapsed_ms < self.max_dry_run_ms,
                under_40ms_sla=elapsed_ms < DEFAULT_LOCAL_REPLAY_SLA_MS,
                tokens_used=0,
                estimated_cost_usd=0.0,
                execution_tier="failed",
                steps_executed=0,
                postconditions_passed=0,
                postconditions_total=len(playbook.postconditions),
                error_message=f"seal verification failed: {seal_reason}",
                timestamp_utc=_utc_now_iso(),
            )

        sample_inputs = copy.deepcopy(sample_trajectory.inputs)
        for spec in playbook.input_schema:
            if spec.name not in sample_inputs:
                if spec.param_type == "bool":
                    sample_inputs[spec.name] = False
                elif spec.param_type == "int":
                    sample_inputs[spec.name] = 0
                elif spec.param_type == "float":
                    sample_inputs[spec.name] = 0.0
                elif spec.param_type == "list":
                    sample_inputs[spec.name] = []
                elif spec.param_type == "dict":
                    sample_inputs[spec.name] = {}
                else:
                    sample_inputs[spec.name] = "sample"

        ok, valid_inputs, err = playbook.validate_inputs(sample_inputs)
        if not ok:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return PlaybookVerificationReceipt(
                playbook_id=playbook.playbook_id,
                version=playbook.version,
                playbook_sha256=playbook.playbook_sha256,
                verified=False,
                dry_run=True,
                elapsed_ms=elapsed_ms,
                under_50ms_sla=elapsed_ms < self.max_dry_run_ms,
                under_40ms_sla=elapsed_ms < DEFAULT_LOCAL_REPLAY_SLA_MS,
                tokens_used=0,
                estimated_cost_usd=0.0,
                execution_tier="failed",
                steps_executed=0,
                postconditions_passed=0,
                postconditions_total=len(playbook.postconditions),
                error_message=err,
                timestamp_utc=_utc_now_iso(),
            )

        outputs: dict[str, Any] = {}
        pre_ctx = {"inputs": valid_inputs, "outputs": outputs}
        for cond in playbook.preconditions:
            cond_ok, cond_err = _evaluate_condition(cond, pre_ctx)
            if not cond_ok:
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                return PlaybookVerificationReceipt(
                    playbook_id=playbook.playbook_id,
                    version=playbook.version,
                    playbook_sha256=playbook.playbook_sha256,
                    verified=False,
                    dry_run=True,
                    elapsed_ms=elapsed_ms,
                    under_50ms_sla=elapsed_ms < self.max_dry_run_ms,
                    under_40ms_sla=elapsed_ms < DEFAULT_LOCAL_REPLAY_SLA_MS,
                    tokens_used=0,
                    estimated_cost_usd=0.0,
                    execution_tier="failed",
                    steps_executed=0,
                    postconditions_passed=0,
                    postconditions_total=len(playbook.postconditions),
                    error_message=f"precondition {cond.name!r} failed: {cond_err}",
                    timestamp_utc=_utc_now_iso(),
                )

        drift_signals: list[dict[str, Any]] = []
        steps_executed = 0
        step_outputs_history: list[dict[str, Any]] = []

        if dry_run_executor is not None:
            for step_idx, template_step in enumerate(playbook.steps):
                step = _render_single_step(
                    template_step,
                    valid_inputs,
                    step_outputs=step_outputs_history,
                    outputs=outputs,
                    defer_missing_steps=False,
                )
                result = dry_run_executor(step, valid_inputs, outputs)
                steps_executed += 1
                step_out: dict[str, Any] = {}
                if isinstance(result, Mapping) and isinstance(result.get("outputs"), Mapping):
                    step_out = copy.deepcopy(dict(result["outputs"]))
                    outputs.update(step_out)
                step_outputs_history.append({"outputs": step_out})
                signal = detect_step_drift(step, result if isinstance(result, Mapping) else {}, playbook, {"inputs": valid_inputs, "outputs": outputs})
                if signal is not None:
                    drift_signals.append(signal.to_dict())
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    return PlaybookVerificationReceipt(
                        playbook_id=playbook.playbook_id,
                        version=playbook.version,
                        playbook_sha256=playbook.playbook_sha256,
                        verified=False,
                        dry_run=True,
                        elapsed_ms=elapsed_ms,
                        under_50ms_sla=elapsed_ms < self.max_dry_run_ms,
                        under_40ms_sla=elapsed_ms < DEFAULT_LOCAL_REPLAY_SLA_MS,
                        tokens_used=0,
                        estimated_cost_usd=0.0,
                        execution_tier="failed",
                        steps_executed=steps_executed,
                        postconditions_passed=0,
                        postconditions_total=len(playbook.postconditions),
                        drift_signals=drift_signals,
                        outputs=outputs,
                        error_message=signal.reason,
                        timestamp_utc=_utc_now_iso(),
                    )
        else:
            for step_idx, template_step in enumerate(playbook.steps):
                _render_single_step(
                    template_step,
                    valid_inputs,
                    step_outputs=step_outputs_history,
                    outputs=outputs,
                    defer_missing_steps=False,
                )
                steps_executed += 1
                step_out = {}
                if step_idx < len(sample_trajectory.steps):
                    orig_step = sample_trajectory.steps[step_idx]
                    if orig_step.expected_outputs:
                        step_out = copy.deepcopy(orig_step.expected_outputs)
                    elif orig_step.outputs:
                        step_out = copy.deepcopy(orig_step.outputs)
                outputs.update(copy.deepcopy(step_out))
                step_outputs_history.append({"outputs": step_out})
            outputs.update(copy.deepcopy(sample_trajectory.outputs))

        post_ctx = {"inputs": valid_inputs, "outputs": outputs}
        passed = 0
        errors: list[str] = []
        for cond in playbook.postconditions:
            cond_ok, cond_err = _evaluate_condition(cond, post_ctx)
            if cond_ok:
                passed += 1
            else:
                errors.append(f"{cond.name}: {cond_err}")

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        verified = passed == len(playbook.postconditions)
        return PlaybookVerificationReceipt(
            playbook_id=playbook.playbook_id,
            version=playbook.version,
            playbook_sha256=playbook.playbook_sha256,
            verified=verified,
            dry_run=True,
            elapsed_ms=elapsed_ms,
            under_50ms_sla=elapsed_ms < self.max_dry_run_ms,
            under_40ms_sla=elapsed_ms < DEFAULT_LOCAL_REPLAY_SLA_MS,
            tokens_used=0,
            estimated_cost_usd=0.0,
            execution_tier="local_deterministic_smartscript" if verified else "failed",
            steps_executed=steps_executed,
            postconditions_passed=passed,
            postconditions_total=len(playbook.postconditions),
            drift_signals=drift_signals,
            outputs=outputs,
            error_message="; ".join(errors),
            timestamp_utc=_utc_now_iso(),
        )

    def compile_cluster(
        self,
        cluster: TrajectoryCluster,
        *,
        playbook_id: str | None = None,
        preconditions: list[SkillCondition] | None = None,
        postconditions: list[SkillCondition] | None = None,
        dry_run_executor: StepExecutor | None = None,
    ) -> tuple[CompiledPlaybook, PlaybookVerificationReceipt]:
        normalized = self._validate_and_gate(cluster.trajectories)
        fp = _sha256_hex(_canonical_json([s.structural_signature() for s in normalized[0].steps]))
        inferred_params, _var_fields, template_steps, _invariant_count = _analyze_cluster_parametrization(normalized)
        pre, post = _build_default_conditions(inferred_params, normalized, preconditions, postconditions)
        workflow_name = cluster.workflow_name or normalized[0].workflow_name
        resolved_id = playbook_id or f"pb-{_slugify(workflow_name)}-{fp[:10]}"

        playbook = CompiledPlaybook(
            playbook_id=resolved_id,
            workflow_name=workflow_name,
            version=1,
            parent_version=None,
            parent_sha256="",
            fingerprint=fp,
            schema_version=CEREBELLUM_SCHEMA_VERSION,
            input_schema=inferred_params,
            preconditions=pre,
            steps=template_steps,
            postconditions=post,
            source_trajectory_ids=[t.trajectory_id for t in normalized],
            support_count=len(normalized),
            provenance=normalized[0].provenance,
            compiled_at_utc=_utc_now_iso(),
            heal_history=[],
        ).seal()

        receipt = self._run_dry_run_verification(playbook, normalized[0], dry_run_executor)
        return playbook, receipt

    def compile_trajectories(
        self,
        trajectories: Sequence[ActionTrajectory],
        *,
        workflow_name: str | None = None,
        playbook_id: str | None = None,
        preconditions: list[SkillCondition] | None = None,
        postconditions: list[SkillCondition] | None = None,
        dry_run_executor: StepExecutor | None = None,
    ) -> tuple[CompiledPlaybook, PlaybookVerificationReceipt]:
        normalized = self._validate_and_gate(trajectories)
        fp = _sha256_hex(_canonical_json([s.structural_signature() for s in normalized[0].steps]))
        inferred_params, variable_fields, _template_steps, invariant_count = _analyze_cluster_parametrization(normalized)
        resolved_name = workflow_name or normalized[0].workflow_name
        cluster = TrajectoryCluster(
            cluster_id=f"cluster-{_slugify(resolved_name)}-{fp[:12]}",
            fingerprint=fp,
            workflow_name=resolved_name,
            trajectory_ids=[t.trajectory_id for t in normalized],
            trajectories=normalized,
            support_count=len(normalized),
            verified_count=sum(1 for t in normalized if t.is_verified_deterministic()),
            inferred_params=inferred_params,
            variable_fields=variable_fields,
            invariant_step_count=invariant_count,
        )
        return self.compile_cluster(
            cluster,
            playbook_id=playbook_id,
            preconditions=preconditions,
            postconditions=postconditions,
            dry_run_executor=dry_run_executor,
        )


def detect_step_drift(
    step: TrajectoryStep,
    step_result: Mapping[str, Any],
    playbook: CompiledPlaybook,
    context: Mapping[str, Any],
) -> DriftSignal | None:
    """Inspect a step execution result for anchor drift, pixel delta, or postcondition violations."""
    expected_anchor = _expected_anchor_dict(step)
    observed_state = _sanitize_observed_state(step_result)
    now = _utc_now_iso()

    def _signal(
        drift_kind: str,
        reason: str,
        *,
        pixel_dist: int | None = None,
        violations: list[str] | None = None,
    ) -> DriftSignal:
        return DriftSignal(
            playbook_id=playbook.playbook_id,
            playbook_version=playbook.version,
            step_index=step.step_index,
            modality=step.modality,
            drift_kind=drift_kind,
            reason=reason,
            expected_anchor=expected_anchor,
            observed_state=observed_state,
            pixel_hamming_distance=pixel_dist,
            postcondition_violations=list(violations or []),
            detected_at_utc=now,
        )

    if (
        step_result.get("timed_out") is True
        or step_result.get("timeout") is True
        or step_result.get("error_kind") == "timeout"
        or step_result.get("drift_kind") == "timeout"
    ):
        return _signal("timeout", str(step_result.get("error") or "step execution timed out"))

    if (
        step_result.get("selector_found") is False
        or step_result.get("missing_selector") is True
        or step_result.get("drift_kind") == "missing_selector"
    ):
        return _signal("missing_selector", str(step_result.get("error") or "browser selector not found"))

    if (
        step_result.get("uia_node_found") is False
        or step_result.get("missing_uia_node") is True
        or step_result.get("drift_kind") == "missing_uia_node"
    ):
        return _signal("missing_uia_node", str(step_result.get("error") or "desktop UIA node not found"))

    if step_result.get("window_matched") is False or step_result.get("window_mismatch") is True:
        return _signal("window_mismatch", str(step_result.get("error") or "desktop window mismatch"))
    if step.desktop_anchor is not None and step.desktop_anchor.window_title_pattern:
        obs_title = step_result.get("observed_window_title")
        if isinstance(obs_title, str) and not _pattern_matches_observed(
            step.desktop_anchor.window_title_pattern,
            obs_title,
        ):
            return _signal(
                "window_mismatch",
                f"observed window title {obs_title!r} did not match {step.desktop_anchor.window_title_pattern!r}",
            )

    if step_result.get("url_matched") is False or step_result.get("url_mismatch") is True:
        return _signal("url_mismatch", str(step_result.get("error") or "browser URL mismatch"))
    if step.browser_anchor is not None and step.browser_anchor.url_pattern:
        obs_url = step_result.get("observed_url")
        if obs_url is None and isinstance(step_result.get("url"), str):
            obs_url = step_result.get("url")
        if isinstance(obs_url, str) and not _pattern_matches_observed(
            step.browser_anchor.url_pattern,
            obs_url,
        ):
            return _signal(
                "url_mismatch",
                f"observed URL {obs_url!r} did not match {step.browser_anchor.url_pattern!r}",
            )

    observed_hash = step_result.get("observed_pixel_hash")
    if observed_hash is None:
        observed_hash = step_result.get("pixel_hash")
    if isinstance(observed_hash, str) and observed_hash.strip():
        anchor_hash = ""
        max_hamming = 8
        if step.modality == "desktop" and step.desktop_anchor is not None:
            anchor_hash = step.desktop_anchor.pixel_hash_anchor
            max_hamming = step.desktop_anchor.max_pixel_hamming
        elif step.modality == "browser" and step.browser_anchor is not None:
            anchor_hash = step.browser_anchor.pixel_hash_anchor
            max_hamming = step.browser_anchor.max_pixel_hamming
        if anchor_hash:
            dist = compute_dhash_hamming(anchor_hash, observed_hash)
            if dist > max_hamming:
                return _signal(
                    "pixel_hash_delta",
                    f"pixel hash Hamming distance {dist} exceeded max {max_hamming}",
                    pixel_dist=dist,
                )

    if (
        step_result.get("ok") is False
        or step_result.get("succeeded") is False
        or (isinstance(step_result.get("error"), str) and bool(step_result.get("error").strip()))
    ):
        hint = step_result.get("drift_kind")
        kind = str(hint) if isinstance(hint, str) and hint in VALID_DRIFT_KINDS else "execution_error"
        return _signal(kind, str(step_result.get("error") or "step execution failed"))

    if step.modality == "cli" and step.cli_anchor is not None:
        obs_exit = step_result.get("exit_code")
        if type(obs_exit) is int and obs_exit != step.cli_anchor.expected_exit_code:
            return _signal(
                "execution_error",
                f"CLI exit code {obs_exit} != expected {step.cli_anchor.expected_exit_code}",
            )

    violations: list[str] = []

    if step.modality == "browser" and step.browser_anchor is not None and step.browser_anchor.dom_assertion:
        dom_state = step_result.get("dom_state")
        if not isinstance(dom_state, Mapping):
            dom_state = step_result.get("outputs") if isinstance(step_result.get("outputs"), Mapping) else {}
        for key, expected in step.browser_anchor.dom_assertion.items():
            if key == "text_contains":
                haystack = str(dom_state.get("text", step_result.get("dom_text", "")))
                if str(expected) not in haystack:
                    violations.append(f"dom_assertion.text_contains missing {expected!r}")
            elif key not in dom_state:
                violations.append(f"dom_assertion.{key} missing")
            elif not _strict_equal(dom_state[key], expected):
                violations.append(f"dom_assertion.{key}={dom_state[key]!r} != {expected!r}")

    if step.modality == "cli" and step.cli_anchor is not None:
        stdout_text = str(step_result.get("stdout", ""))
        if step.cli_anchor.stdout_contains and step.cli_anchor.stdout_contains not in stdout_text:
            violations.append(f"cli stdout missing substring {step.cli_anchor.stdout_contains!r}")
        if step.cli_anchor.stdout_regex:
            try:
                if re.search(step.cli_anchor.stdout_regex, stdout_text) is None:
                    violations.append(f"cli stdout failed regex {step.cli_anchor.stdout_regex!r}")
            except re.error as exc:
                violations.append(f"invalid cli stdout_regex: {exc}")

    merged_outputs: dict[str, Any] = {}
    if isinstance(context.get("outputs"), Mapping):
        merged_outputs.update(copy.deepcopy(dict(context["outputs"])))
    if isinstance(step_result.get("outputs"), Mapping):
        merged_outputs.update(copy.deepcopy(dict(step_result["outputs"])))
    eval_ctx = {
        "inputs": copy.deepcopy(dict(context["inputs"])) if isinstance(context.get("inputs"), Mapping) else {},
        "outputs": merged_outputs,
    }
    for cond in step.postconditions:
        cond_ok, cond_err = _evaluate_condition(cond, eval_ctx)
        if not cond_ok:
            violations.append(f"{cond.name}: {cond_err}")

    if violations:
        return _signal(
            "postcondition_mismatch",
            "; ".join(violations),
            violations=violations,
        )

    return None


class HostedJevVisionDriftResolver:
    """Escalates single-step anchor drift to hosted ``jev-1.16.0`` Vision API."""

    def __init__(
        self,
        *,
        vision_client: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        vision_pyramid: Any | None = None,
        model_id: str = HOSTED_JEV_VISION_MODEL,
        resolver_name: str = "hosted_jev_vision_drift_resolver",
    ) -> None:
        self._vision_client = vision_client
        self._vision_pyramid = vision_pyramid
        self.model_id = str(model_id)
        self.resolver_name = str(resolver_name)

    def __call__(
        self,
        signal: DriftSignal,
        step: TrajectoryStep,
        playbook: CompiledPlaybook,
    ) -> DriftResolution:
        if step.sensitive_redacted:
            return DriftResolution(
                resolved=False,
                resolver_name=self.resolver_name,
                resolver_kind=HOSTED_JEV_VISION_EXECUTION_KIND,
                model_id=self.model_id,
                reason="blocked_sensitive_redacted",
            )

        payload: dict[str, Any] = {
            "model_id": self.model_id,
            "resolver_kind": HOSTED_JEV_VISION_EXECUTION_KIND,
            "playbook_id": playbook.playbook_id,
            "playbook_version": playbook.version,
            "step_index": step.step_index,
            "modality": step.modality,
            "action": step.action,
            "drift_kind": signal.drift_kind,
            "drift_reason": signal.reason,
            "expected_anchor": _sanitize_observed_state(signal.expected_anchor),
            "observed_state": _sanitize_observed_state(signal.observed_state),
            "pixel_hamming_distance": signal.pixel_hamming_distance,
            "postcondition_violations": list(signal.postcondition_violations),
        }

        t0 = time.perf_counter()
        raw_resp: Mapping[str, Any] | None = None

        if self._vision_client is not None:
            raw_resp = self._vision_client(payload)
        else:
            try:
                from fractalpus.smartscripts import jev_s1_adapter

                raw_resp = jev_s1_adapter.propose_drift_heal(
                    payload,
                    modality=step.modality,
                    step_index=step.step_index,
                    drift_kind=signal.drift_kind,
                    drift_reason=signal.reason,
                    image_input=signal.observed_state.get("image")
                    or signal.observed_state.get("image_path")
                    or signal.observed_state.get("screenshot"),
                    target_query=signal.expected_anchor.get("target_query")
                    or signal.expected_anchor.get("label")
                    or signal.expected_anchor.get("name"),
                    pyramid=self._vision_pyramid,
                    model=self.model_id,
                    emit_receipt=True,
                )
                if isinstance(raw_resp, Mapping) and raw_resp.get("status") not in (None, "ok", "skipped"):
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    in_tok = int(raw_resp.get("input_tokens") or 0)
                    out_tok = int(raw_resp.get("output_tokens") or 0)
                    total_tokens = int(
                        raw_resp["tokens_used"]
                        if raw_resp.get("tokens_used") is not None
                        else (in_tok + out_tok)
                    )
                    cost_usd = (
                        float(raw_resp["estimated_cost_usd"])
                        if raw_resp.get("estimated_cost_usd") is not None
                        else _estimate_jev_cost_usd(in_tok, out_tok)
                    )
                    return DriftResolution(
                        resolved=False,
                        resolver_name=self.resolver_name,
                        resolver_kind=HOSTED_JEV_VISION_EXECUTION_KIND,
                        model_id=str(raw_resp.get("model_id") or self.model_id),
                        latency_ms=float(raw_resp.get("latency_ms") or elapsed_ms),
                        tokens_used=total_tokens,
                        estimated_cost_usd=cost_usd,
                        jev_call_id=str(raw_resp.get("call_id") or ""),
                        reason=str(raw_resp.get("reason") or f"jev_status_{raw_resp.get('status')}"),
                    )
            except Exception as exc:
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                return DriftResolution(
                    resolved=False,
                    resolver_name=self.resolver_name,
                    resolver_kind=HOSTED_JEV_VISION_EXECUTION_KIND,
                    model_id=self.model_id,
                    latency_ms=elapsed_ms,
                    reason=f"jev_s1_adapter_unavailable: {type(exc).__name__}: {exc}",
                )

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if not isinstance(raw_resp, Mapping):
            return DriftResolution(
                resolved=False,
                resolver_name=self.resolver_name,
                resolver_kind=HOSTED_JEV_VISION_EXECUTION_KIND,
                model_id=self.model_id,
                latency_ms=elapsed_ms,
                reason="invalid_vision_response",
            )

        in_tokens = int(raw_resp.get("input_tokens") or 0)
        out_tokens = int(raw_resp.get("output_tokens") or 0)
        total_tokens = int(
            raw_resp["tokens_used"]
            if raw_resp.get("tokens_used") is not None
            else (in_tokens + out_tokens)
        )
        if raw_resp.get("estimated_cost_usd") is not None:
            cost_usd = float(raw_resp["estimated_cost_usd"])
        elif in_tokens > 0 or out_tokens > 0:
            cost_usd = _estimate_jev_cost_usd(in_tokens, out_tokens)
        else:
            cost_usd = _estimate_jev_cost_usd(total_tokens, 0)

        latency_ms = float(raw_resp.get("latency_ms") if raw_resp.get("latency_ms") is not None else elapsed_ms)
        call_id = str(raw_resp.get("call_id") or raw_resp.get("jev_call_id") or f"jev-{uuid.uuid4().hex[:12]}")
        effective_model = str(raw_resp.get("model_id") or self.model_id)

        raw_patch = raw_resp.get("anchor_patch")
        if raw_patch is None:
            raw_patch = raw_resp.get("patch")
        if not isinstance(raw_patch, Mapping) or raw_resp.get("resolved") is False:
            receipt_hash = str(
                raw_resp.get("receipt_sha256")
                or raw_resp.get("jev_receipt_sha256")
                or _sha256_hex(
                    _canonical_json(
                        {
                            "call_id": call_id,
                            "model_id": effective_model,
                            "playbook_id": playbook.playbook_id,
                            "resolved": False,
                            "step_index": step.step_index,
                        }
                    )
                )
            )
            return DriftResolution(
                resolved=False,
                resolver_name=self.resolver_name,
                resolver_kind=HOSTED_JEV_VISION_EXECUTION_KIND,
                model_id=effective_model,
                latency_ms=latency_ms,
                tokens_used=total_tokens,
                estimated_cost_usd=cost_usd,
                jev_call_id=call_id,
                jev_receipt_sha256=receipt_hash,
                reason=str(raw_resp.get("reason") or "no_anchor_patch_returned"),
            )

        patched_step, patch_diff = _apply_anchor_patch(step, raw_patch)
        receipt_hash = str(
            raw_resp.get("receipt_sha256")
            or raw_resp.get("jev_receipt_sha256")
            or _sha256_hex(
                _canonical_json(
                    {
                        "call_id": call_id,
                        "model_id": effective_model,
                        "patch_diff": patch_diff,
                        "playbook_id": playbook.playbook_id,
                        "step_index": step.step_index,
                    }
                )
            )
        )
        if not patch_diff:
            return DriftResolution(
                resolved=False,
                resolver_name=self.resolver_name,
                resolver_kind=HOSTED_JEV_VISION_EXECUTION_KIND,
                model_id=effective_model,
                latency_ms=latency_ms,
                tokens_used=total_tokens,
                estimated_cost_usd=cost_usd,
                jev_call_id=call_id,
                jev_receipt_sha256=receipt_hash,
                reason=str(raw_resp.get("reason") or "empty_anchor_patch"),
            )

        return DriftResolution(
            resolved=True,
            patched_step=patched_step,
            patch_diff=patch_diff,
            resolver_name=self.resolver_name,
            resolver_kind=HOSTED_JEV_VISION_EXECUTION_KIND,
            model_id=effective_model,
            latency_ms=latency_ms,
            tokens_used=total_tokens,
            estimated_cost_usd=cost_usd,
            jev_call_id=call_id,
            jev_receipt_sha256=receipt_hash,
            reason=str(raw_resp.get("reason") or "anchor_patched"),
        )


def _lazy_import_grounding_cascade() -> tuple[dict[str, str], Any | None, Any | None, Exception | None]:
    """Lazily import grounding cascade contract symbols with exact fallback constants."""
    constants: dict[str, str] = {
        "TIER_0_AXTREE": "tier0_axtree",
        "TIER_1_VISUAL_LOCAL": "tier1_visual_local",
        "TIER_2_HOSTED_JEV": "tier2_hosted_jev_vision",
        "EXECUTION_KIND_LOCAL": "local_zero_cost",
        "EXECUTION_KIND_HOSTED_JEV": "hosted_api",
    }
    try:
        from fractalpus.cul import grounding_cascade as _gc

        for key in list(constants.keys()):
            val = getattr(_gc, key, None)
            if isinstance(val, str) and val:
                constants[key] = val
        target_cls = getattr(_gc, "GroundingTarget", None)
        cascade_cls = getattr(_gc, "TieredGroundingCascade", None)
        return constants, target_cls, cascade_cls, None
    except Exception as exc:
        return constants, None, None, exc


def _extract_result_field(obj: Any, *names: str, default: Any = None) -> Any:
    for name in names:
        if isinstance(obj, Mapping) and name in obj:
            return obj[name]
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _invoke_provider(
    provider: Callable[..., Any] | None,
    signal: DriftSignal,
    step: TrajectoryStep,
) -> Any:
    if provider is None:
        return None
    try:
        return provider(signal, step)
    except TypeError:
        return provider()


class GroundingCascadeDriftResolver:
    """Resolves single-step drift via the tiered grounding cascade (Tier 0/1 local -> Tier 2 hosted Jev)."""

    def __init__(
        self,
        *,
        cascade: Any | None = None,
        ax_nodes_provider: Callable[..., Any] | None = None,
        screenshot_provider: Callable[..., Any] | None = None,
        vision_handler: Callable[..., Any] | None = None,
        resolver_name: str = "grounding_cascade_drift_resolver",
        enable_local_anchor_ring: bool = True,
        anchor_ring_min_confidence: float = DEFAULT_ANCHOR_RING_MIN_CONFIDENCE,
        anchor_ring_inner_max_hamming: int = DEFAULT_ANCHOR_RING_INNER_MAX_HAMMING,
        anchor_ring_outer_max_hamming: int = DEFAULT_ANCHOR_RING_OUTER_MAX_HAMMING,
        anchor_ring_sibling_tolerance_milli: int = DEFAULT_ANCHOR_RING_SIBLING_TOLERANCE_MILLI,
    ) -> None:
        self._cascade = cascade
        self._ax_nodes_provider = ax_nodes_provider
        self._screenshot_provider = screenshot_provider
        self._vision_handler = vision_handler
        self.resolver_name = str(resolver_name)
        self.enable_local_anchor_ring = bool(enable_local_anchor_ring)
        self.anchor_ring_min_confidence = float(anchor_ring_min_confidence)
        self.anchor_ring_inner_max_hamming = int(anchor_ring_inner_max_hamming)
        self.anchor_ring_outer_max_hamming = int(anchor_ring_outer_max_hamming)
        self.anchor_ring_sibling_tolerance_milli = int(anchor_ring_sibling_tolerance_milli)

    def _build_target(
        self,
        target_cls: Any | None,
        signal: DriftSignal,
        step: TrajectoryStep,
        playbook: CompiledPlaybook,
    ) -> Any:
        expected = signal.expected_anchor if isinstance(signal.expected_anchor, Mapping) else {}
        desktop = step.desktop_anchor
        browser = step.browser_anchor
        params = step.params if isinstance(step.params, Mapping) else {}

        name = str(
            (desktop.uia_name if desktop and desktop.uia_name else "")
            or (browser.ax_name if browser and browser.ax_name else "")
            or expected.get("name")
            or expected.get("uia_name")
            or expected.get("ax_name")
            or params.get("name")
            or ""
        )
        label = str(
            expected.get("label")
            or (desktop.uia_name if desktop and desktop.uia_name else "")
            or (browser.ax_name if browser and browser.ax_name else "")
            or params.get("label")
            or name
        )
        automation_id = str(
            (desktop.uia_automation_id if desktop and desktop.uia_automation_id else "")
            or expected.get("automation_id")
            or expected.get("uia_automation_id")
            or ""
        )
        css_selector = str(
            (browser.css_selector if browser and browser.css_selector else "")
            or expected.get("css_selector")
            or ""
        )
        role = str(
            (browser.ax_role if browser and browser.ax_role else "")
            or (desktop.uia_control_type if desktop and desktop.uia_control_type else "")
            or expected.get("role")
            or expected.get("ax_role")
            or expected.get("uia_control_type")
            or ""
        )
        query = str(
            expected.get("target_query")
            or expected.get("query")
            or label
            or name
            or css_selector
            or automation_id
            or ""
        )
        expected_bbox = (
            expected.get("expected_bbox")
            if expected.get("expected_bbox") is not None
            else (
                expected.get("bbox")
                if expected.get("bbox") is not None
                else (
                    list(desktop.roi_norm_milli)
                    if desktop is not None and desktop.roi_norm_milli is not None
                    else params.get("expected_bbox")
                )
            )
        )
        expected_dhash_raw = (
            expected.get("expected_dhash")
            or expected.get("pixel_hash_anchor")
            or (desktop.pixel_hash_anchor if desktop and desktop.pixel_hash_anchor else "")
            or (browser.pixel_hash_anchor if browser and browser.pixel_hash_anchor else "")
            or None
        )
        expected_dhash: int | str | None = expected_dhash_raw
        if isinstance(expected_dhash_raw, str):
            stripped_hash = expected_dhash_raw.strip()
            if not stripped_hash:
                expected_dhash = None
            else:
                try:
                    expected_dhash = int(stripped_hash, 16)
                except ValueError:
                    expected_dhash = stripped_hash
        target_id = str(expected.get("target_id") or f"{playbook.playbook_id}:s{step.step_index}")

        candidates: dict[str, Any] = {
            "target_id": target_id,
            "name": name,
            "label": label,
            "query": query,
            "role": role,
            "automation_id": automation_id,
            "css_selector": css_selector,
            "expected_bbox": expected_bbox,
            "expected_dhash": expected_dhash,
        }

        if target_cls is None:
            return candidates

        try:
            sig = inspect.signature(target_cls)
            accepts_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            if accepts_var_kw:
                kwargs = candidates
            else:
                kwargs = {k: v for k, v in candidates.items() if k in sig.parameters}
        except (TypeError, ValueError):
            kwargs = candidates
        return target_cls(**kwargs)

    def _resolve_cascade(
        self,
        cascade_cls: Any | None,
        import_exc: Exception | None,
        local_kind: str,
    ) -> tuple[Any | None, DriftResolution | None]:
        if self._cascade is not None:
            return self._cascade, None
        if cascade_cls is None:
            return None, DriftResolution(
                resolved=False,
                resolver_name=self.resolver_name,
                resolver_kind=local_kind,
                model_id="",
                reason=f"grounding_cascade_unavailable: {import_exc}",
            )
        kwargs: dict[str, Any] = {}
        if self._vision_handler is not None:
            try:
                sig = inspect.signature(cascade_cls)
                accepts_var_kw = any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                )
                if accepts_var_kw or "vision_handler" in sig.parameters:
                    kwargs["vision_handler"] = self._vision_handler
            except (TypeError, ValueError):
                kwargs["vision_handler"] = self._vision_handler
        return cascade_cls(**kwargs), None

    def __call__(
        self,
        signal: DriftSignal,
        step: TrajectoryStep,
        playbook: CompiledPlaybook,
    ) -> DriftResolution:
        constants, target_cls, cascade_cls, import_exc = _lazy_import_grounding_cascade()
        tier_2_hosted_jev = constants["TIER_2_HOSTED_JEV"]
        exec_kind_local = constants["EXECUTION_KIND_LOCAL"]
        exec_kind_hosted_jev = constants["EXECUTION_KIND_HOSTED_JEV"]

        if step.sensitive_redacted:
            return DriftResolution(
                resolved=False,
                resolver_name=self.resolver_name,
                resolver_kind=exec_kind_local,
                model_id="",
                reason="blocked_sensitive_redacted",
            )

        observed = signal.observed_state if isinstance(signal.observed_state, Mapping) else {}
        image_bytes = observed.get("image_bytes")
        if image_bytes is None:
            image_bytes = observed.get("screenshot_bytes")
        if image_bytes is None:
            image_bytes = _invoke_provider(self._screenshot_provider, signal, step)

        # $0 <40ms local multi-scale visual-anchor ring self-healer BEFORE escalating to hosted Jev.
        if (
            self.enable_local_anchor_ring
            and step.desktop_anchor is not None
            and step.desktop_anchor.has_anchor_ring()
        ):
            ring_resolution = resolve_local_anchor_ring_drift(
                signal,
                step,
                playbook,
                image_bytes=image_bytes if isinstance(image_bytes, (bytes, bytearray)) else None,
                min_confidence=self.anchor_ring_min_confidence,
                inner_max_hamming=self.anchor_ring_inner_max_hamming,
                outer_max_hamming=self.anchor_ring_outer_max_hamming,
                sibling_tolerance_milli=self.anchor_ring_sibling_tolerance_milli,
                resolver_name=self.resolver_name,
            )
            if ring_resolution is not None and ring_resolution.resolved:
                return ring_resolution

        cascade, err_resolution = self._resolve_cascade(cascade_cls, import_exc, exec_kind_local)
        if err_resolution is not None or cascade is None:
            return err_resolution or DriftResolution(
                resolved=False,
                resolver_name=self.resolver_name,
                resolver_kind=exec_kind_local,
                model_id="",
                reason="grounding_cascade_unavailable",
            )

        target = self._build_target(target_cls, signal, step, playbook)

        ax_nodes = observed.get("ax_nodes")
        if ax_nodes is None:
            ax_nodes = _invoke_provider(self._ax_nodes_provider, signal, step)

        is_visual_drift = (
            signal.drift_kind in {"pixel_hash_delta", "visual_drift"}
            or (signal.pixel_hamming_distance is not None and signal.pixel_hamming_distance > 0)
        )
        t0 = time.perf_counter()
        raw_result = cascade.ground(
            target,
            ax_nodes=ax_nodes,
            image_bytes=image_bytes,
            visual_drift_detected=is_visual_drift,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        resolved = bool(
            _extract_result_field(raw_result, "hit", "resolved", "found", "success", default=False)
        )
        tier_used = str(_extract_result_field(raw_result, "tier_used", default="") or "")
        bbox = _extract_result_field(raw_result, "bbox", default=None)
        center = _extract_result_field(raw_result, "center", default=None)
        anchor = _extract_result_field(raw_result, "anchor", default=None)
        raw_exec_kind = str(
            _extract_result_field(raw_result, "execution_kind", "resolver_kind", default="") or ""
        )
        raw_model = str(_extract_result_field(raw_result, "model_id", default="") or "")
        raw_call_id = str(_extract_result_field(raw_result, "call_id", "jev_call_id", default="") or "")
        raw_cost = _extract_result_field(raw_result, "cost_usd_est", "estimated_cost_usd", default=None)
        raw_in_tok = _extract_result_field(raw_result, "input_tokens", default=0)
        raw_out_tok = _extract_result_field(raw_result, "output_tokens", default=0)
        raw_total_tok = _extract_result_field(raw_result, "tokens_used", default=None)
        raw_latency = _extract_result_field(raw_result, "latency_ms", default=None)
        reason = str(_extract_result_field(raw_result, "reason", "fallback_reason", default="") or "")
        receipt_sha256 = str(
            _extract_result_field(raw_result, "receipt_sha256", "jev_receipt_sha256", default="") or ""
        )

        latency_ms = float(raw_latency) if raw_latency is not None else elapsed_ms
        in_tok = int(raw_in_tok) if type(raw_in_tok) is int and raw_in_tok >= 0 else 0
        out_tok = int(raw_out_tok) if type(raw_out_tok) is int and raw_out_tok >= 0 else 0

        is_tier2 = (raw_exec_kind == exec_kind_hosted_jev) or (
            tier_used == tier_2_hosted_jev and raw_exec_kind != exec_kind_local
        )
        if is_tier2:
            resolver_kind = exec_kind_hosted_jev
            model_id = str(raw_model or HOSTED_JEV_MODEL_ID)
            jev_call_id = str(raw_call_id or f"jev-{uuid.uuid4().hex[:12]}")
            if type(raw_total_tok) is int and raw_total_tok >= 0:
                total_tokens = raw_total_tok
            else:
                total_tokens = in_tok + out_tok
            if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool) and float(raw_cost) >= 0.0:
                cost_usd = float(raw_cost)
            elif in_tok > 0 or out_tok > 0:
                cost_usd = float(estimate_hosted_jev_cost_usd(in_tok, out_tok) or 0.0)
            else:
                cost_usd = float(estimate_hosted_jev_cost_usd(total_tokens, 0) or 0.0)
        else:
            resolver_kind = exec_kind_local
            model_id = ""
            jev_call_id = ""
            total_tokens = 0
            cost_usd = 0.0

        patch_diff: dict[str, Any] = {}
        patched_step: TrajectoryStep | None = None
        if resolved:
            if isinstance(anchor, Mapping):
                patched_step, patch_diff = _apply_anchor_patch(step, anchor)
            else:
                patched_step = copy.deepcopy(step)
            recovered_grounding: dict[str, Any] = {}
            if bbox is not None:
                norm_bbox = list(bbox) if isinstance(bbox, tuple) else copy.deepcopy(bbox)
                patch_diff["bbox"] = {"old": None, "new": norm_bbox}
                recovered_grounding["bbox"] = norm_bbox
            if center is not None:
                norm_center = list(center) if isinstance(center, tuple) else copy.deepcopy(center)
                patch_diff["center"] = {"old": None, "new": norm_center}
                recovered_grounding["center"] = norm_center
            if recovered_grounding:
                patched_step.metadata["recovered_grounding"] = recovered_grounding

        if isinstance(raw_result, Mapping):
            grounding_receipt = copy.deepcopy(dict(raw_result))
        elif hasattr(raw_result, "to_dict") and callable(raw_result.to_dict):
            raw_dict = raw_result.to_dict()
            grounding_receipt = copy.deepcopy(dict(raw_dict)) if isinstance(raw_dict, Mapping) else {}
        else:
            grounding_receipt = {
                "resolved": resolved,
                "tier_used": tier_used,
                "execution_kind": resolver_kind,
                "model_id": model_id,
                "call_id": jev_call_id,
                "cost_usd_est": cost_usd,
                "tokens_used": total_tokens,
                "latency_ms": latency_ms,
                "reason": reason,
                "receipt_sha256": receipt_sha256,
            }
            if bbox is not None:
                grounding_receipt["bbox"] = list(bbox) if isinstance(bbox, tuple) else copy.deepcopy(bbox)
            if center is not None:
                grounding_receipt["center"] = list(center) if isinstance(center, tuple) else copy.deepcopy(center)

        if not receipt_sha256:
            receipt_sha256 = _sha256_hex(
                _canonical_json(
                    {
                        "call_id": jev_call_id,
                        "model_id": model_id,
                        "patch_diff": patch_diff,
                        "playbook_id": playbook.playbook_id,
                        "resolved": resolved,
                        "step_index": step.step_index,
                        "tier_used": tier_used,
                    }
                )
            )

        heal_provenance = HealProvenanceReceipt(
            heal_id=f"heal-{uuid.uuid4().hex[:12]}",
            playbook_id=playbook.playbook_id,
            old_version=playbook.version,
            new_version=playbook.version + 1,
            old_playbook_sha256=playbook.playbook_sha256,
            new_playbook_sha256="",
            drifted_step_index=step.step_index,
            drift_kind=signal.drift_kind,
            drift_reason=signal.reason,
            patch_diff=copy.deepcopy(patch_diff),
            resolver_name=self.resolver_name,
            resolver_kind=resolver_kind,
            model_id=model_id,
            jev_call_id=jev_call_id,
            jev_receipt_sha256=receipt_sha256,
            heal_latency_ms=latency_ms,
            heal_tokens_used=total_tokens,
            heal_cost_usd=cost_usd,
            postconditions_reverified=False,
            healed_at_utc=_utc_now_iso(),
        )

        return DriftResolution(
            resolved=resolved,
            patched_step=patched_step,
            patch_diff=patch_diff,
            resolver_name=self.resolver_name,
            resolver_kind=resolver_kind,
            model_id=model_id,
            latency_ms=latency_ms,
            tokens_used=total_tokens,
            estimated_cost_usd=cost_usd,
            jev_call_id=jev_call_id,
            jev_receipt_sha256=receipt_sha256,
            reason=reason or ("grounding_cascade_healed" if resolved else "grounding_cascade_unresolved"),
            tier_used=tier_used,
            grounding_receipt=grounding_receipt,
            heal_provenance=heal_provenance,
        )


def _lookup_playbook(
    registry: PlaybookRegistry | None,
    playbook_id: str,
    target_version: int | None,
) -> tuple[CompiledPlaybook | None, str]:
    if registry is None:
        return None, f"missing playbook_registry for sub-playbook {playbook_id!r}"
    if callable(registry):
        child = registry(playbook_id, target_version)
        if child is None:
            return None, f"sub-playbook {playbook_id!r} (version={target_version}) not found in registry"
    elif isinstance(registry, Mapping):
        child = registry.get(playbook_id)
        if child is None:
            return None, f"sub-playbook {playbook_id!r} not found in registry"
    else:
        return None, f"invalid playbook_registry type: {type(registry).__name__}"
    if target_version is not None and child.version != target_version:
        return (
            None,
            f"sub-playbook {playbook_id!r} version mismatch: expected {target_version}, got {child.version}",
        )
    return child, ""


class ProceduralCerebellumEngine:
    """Executes sealed playbooks locally at $0 tokens and self-heals single-step drift."""

    def __init__(
        self,
        *,
        default_drift_resolver: DriftResolver | None = None,
        sla_ms: float = DEFAULT_SLA_MS,
        playbook_registry: PlaybookRegistry | None = None,
        system1_judge: Any = None,
        system2_escalator: Any = None,
    ) -> None:
        self.default_drift_resolver = default_drift_resolver
        self.sla_ms = float(sla_ms)
        self.playbook_registry = playbook_registry
        self.system1_judge = system1_judge
        self.system2_escalator = system2_escalator

    def replay(
        self,
        playbook: CompiledPlaybook,
        inputs: Mapping[str, Any],
        *,
        step_executor: StepExecutor,
        drift_resolver: DriftResolver | None = None,
        auto_heal: bool = True,
        playbook_registry: PlaybookRegistry | None = None,
        system1_judge: Any = None,
        system2_escalator: Any = None,
        _depth: int = 0,
        _call_stack: tuple[str, ...] = (),
    ) -> tuple[PlaybookVerificationReceipt, CompiledPlaybook, HealProvenanceReceipt | None]:
        t0 = time.perf_counter()
        seal_ok, seal_reason = playbook.verify_seal()
        if not seal_ok:
            raise PlaybookIntegrityError(f"Playbook {playbook.playbook_id!r} failed seal verification: {seal_reason}")

        active_resolver = drift_resolver if drift_resolver is not None else self.default_drift_resolver
        active_registry = playbook_registry if playbook_registry is not None else self.playbook_registry
        active_judge = system1_judge if system1_judge is not None else self.system1_judge
        active_escalator = system2_escalator if system2_escalator is not None else self.system2_escalator
        active_stack = _call_stack if _call_stack else (playbook.playbook_id,)

        ok, valid_inputs, err = playbook.validate_inputs(inputs)
        if not ok:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            receipt = PlaybookVerificationReceipt(
                playbook_id=playbook.playbook_id,
                version=playbook.version,
                playbook_sha256=playbook.playbook_sha256,
                verified=False,
                dry_run=False,
                elapsed_ms=elapsed_ms,
                under_50ms_sla=elapsed_ms < self.sla_ms,
                under_40ms_sla=elapsed_ms < DEFAULT_LOCAL_REPLAY_SLA_MS,
                tokens_used=0,
                estimated_cost_usd=0.0,
                execution_tier="failed",
                steps_executed=0,
                postconditions_passed=0,
                postconditions_total=len(playbook.postconditions),
                error_message=err,
                timestamp_utc=_utc_now_iso(),
            )
            return receipt, playbook, None

        outputs: dict[str, Any] = {}
        pre_ctx = {"inputs": valid_inputs, "outputs": outputs}
        for cond in playbook.preconditions:
            cond_ok, cond_err = _evaluate_condition(cond, pre_ctx)
            if not cond_ok:
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                receipt = PlaybookVerificationReceipt(
                    playbook_id=playbook.playbook_id,
                    version=playbook.version,
                    playbook_sha256=playbook.playbook_sha256,
                    verified=False,
                    dry_run=False,
                    elapsed_ms=elapsed_ms,
                    under_50ms_sla=elapsed_ms < self.sla_ms,
                    under_40ms_sla=elapsed_ms < DEFAULT_LOCAL_REPLAY_SLA_MS,
                    tokens_used=0,
                    estimated_cost_usd=0.0,
                    execution_tier="failed",
                    steps_executed=0,
                    postconditions_passed=0,
                    postconditions_total=len(playbook.postconditions),
                    error_message=f"precondition {cond.name!r} failed: {cond_err}",
                    timestamp_utc=_utc_now_iso(),
                )
                return receipt, playbook, None

        drift_signals: list[dict[str, Any]] = []
        steps_executed = 0
        total_tokens = 0
        total_cost_usd = 0.0
        used_system1_jev = False
        used_system2 = False
        step_outputs_history: list[dict[str, Any]] = []

        def _fail_receipt(
            error_message: str,
            *,
            postconditions_passed: int = 0,
        ) -> PlaybookVerificationReceipt:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return PlaybookVerificationReceipt(
                playbook_id=playbook.playbook_id,
                version=playbook.version,
                playbook_sha256=playbook.playbook_sha256,
                verified=False,
                dry_run=False,
                elapsed_ms=elapsed_ms,
                under_50ms_sla=elapsed_ms < self.sla_ms,
                under_40ms_sla=elapsed_ms < DEFAULT_LOCAL_REPLAY_SLA_MS,
                tokens_used=total_tokens,
                estimated_cost_usd=total_cost_usd,
                execution_tier="failed",
                steps_executed=steps_executed,
                postconditions_passed=postconditions_passed,
                postconditions_total=len(playbook.postconditions),
                drift_signals=drift_signals,
                outputs=outputs,
                error_message=error_message,
                timestamp_utc=_utc_now_iso(),
            )

        def _finalize_system2_result(
            s2_raw: Mapping[str, Any],
            step: TrajectoryStep,
            anchor: HybridNodeAnchor | None,
        ) -> tuple[bool, dict[str, Any], str]:
            nonlocal total_tokens, total_cost_usd, used_system2
            s2_tokens, s2_cost = _extract_call_usage(s2_raw, is_jev=False)
            total_tokens += s2_tokens
            total_cost_usd += s2_cost
            used_system2 = True
            if s2_raw.get("ok") is False or s2_raw.get("succeeded") is False:
                return False, {}, str(s2_raw.get("error") or "system2_escalate_failed")
            s2_out = (
                copy.deepcopy(dict(s2_raw["outputs"]))
                if isinstance(s2_raw.get("outputs"), Mapping)
                else {}
            )
            if anchor is not None and anchor.expected_schema:
                schema_ok, schema_violations = _validate_expected_schema(s2_out, anchor.expected_schema)
                if not schema_ok:
                    return False, s2_out, f"system2 schema validation failed: {'; '.join(schema_violations)}"
            candidate_outputs = copy.deepcopy(outputs)
            candidate_outputs.update(s2_out)
            post_violations = _evaluate_step_postconditions(step, valid_inputs, candidate_outputs)
            if post_violations:
                return False, s2_out, f"system2 postcondition failed: {'; '.join(post_violations)}"
            return True, s2_out, ""

        for step_idx, template_step in enumerate(playbook.steps):
            step = _render_single_step(
                template_step,
                valid_inputs,
                step_outputs=step_outputs_history,
                outputs=outputs,
                defer_missing_steps=False,
            )

            # --------------------------------------------------------------
            # Modality: Recursive SmartScript Composition
            # --------------------------------------------------------------
            if step.modality == "smartscript":
                anchor = step.sub_playbook_anchor
                if anchor is None:
                    return _fail_receipt(f"smartscript step {step_idx} missing sub_playbook_anchor"), playbook, None
                if anchor.max_recursion_depth is not None and _depth >= anchor.max_recursion_depth:
                    return (
                        _fail_receipt(
                            f"max_recursion_depth exceeded ({_depth} >= {anchor.max_recursion_depth}) "
                            f"invoking sub-playbook {anchor.target_playbook_id!r}"
                        ),
                        playbook,
                        None,
                    )
                if anchor.target_playbook_id in active_stack:
                    return (
                        _fail_receipt(
                            f"cycle detected invoking sub-playbook {anchor.target_playbook_id!r} "
                            f"with call_stack={list(active_stack)}"
                        ),
                        playbook,
                        None,
                    )
                child, lookup_err = _lookup_playbook(
                    active_registry,
                    anchor.target_playbook_id,
                    anchor.target_version,
                )
                if child is None:
                    return _fail_receipt(lookup_err), playbook, None
                if child.playbook_id in active_stack:
                    return (
                        _fail_receipt(
                            f"cycle detected invoking sub-playbook {child.playbook_id!r} "
                            f"with call_stack={list(active_stack)}"
                        ),
                        playbook,
                        None,
                    )
                child_seal_ok, child_seal_reason = child.verify_seal()
                if not child_seal_ok:
                    raise PlaybookIntegrityError(
                        f"Sub-playbook {child.playbook_id!r} failed seal verification: {child_seal_reason}"
                    )
                if anchor.target_sha256 and not hmac.compare_digest(
                    child.playbook_sha256.lower(),
                    anchor.target_sha256.lower(),
                ):
                    raise PlaybookIntegrityError(
                        f"Sub-playbook {child.playbook_id!r} SHA-256 pin mismatch: "
                        f"expected {anchor.target_sha256}, got {child.playbook_sha256}"
                    )

                child_receipt, _child_playbook, _child_heal = self.replay(
                    child,
                    anchor.input_bindings,
                    step_executor=step_executor,
                    drift_resolver=active_resolver,
                    auto_heal=auto_heal,
                    playbook_registry=active_registry,
                    system1_judge=active_judge,
                    system2_escalator=active_escalator,
                    _depth=_depth + 1,
                    _call_stack=active_stack + (child.playbook_id,),
                )
                steps_executed += 1
                total_tokens += int(child_receipt.tokens_used)
                total_cost_usd += float(child_receipt.estimated_cost_usd)
                if child_receipt.drift_signals:
                    drift_signals.extend(copy.deepcopy(child_receipt.drift_signals))
                if child_receipt.execution_tier == "hybrid_system2_escalate":
                    used_system2 = True
                elif child_receipt.execution_tier == "hybrid_system1_jev":
                    used_system1_jev = True
                if not child_receipt.verified:
                    return (
                        _fail_receipt(
                            f"sub-playbook {child.playbook_id!r} failed: {child_receipt.error_message}"
                        ),
                        playbook,
                        None,
                    )
                child_out = copy.deepcopy(child_receipt.outputs)
                if anchor.output_namespace:
                    outputs[anchor.output_namespace] = child_out
                else:
                    outputs.update(child_out)
                step_outputs_history.append({"outputs": copy.deepcopy(child_out)})
                post_violations = _evaluate_step_postconditions(step, valid_inputs, outputs)
                if post_violations:
                    return (
                        _fail_receipt(
                            f"smartscript step {step_idx} postcondition failed: {'; '.join(post_violations)}"
                        ),
                        playbook,
                        None,
                    )
                continue

            # --------------------------------------------------------------
            # Modality: Hybrid System-1 Judge Node
            # --------------------------------------------------------------
            if step.modality == "system1_judge":
                anchor = step.hybrid_anchor
                if anchor is None:
                    return _fail_receipt(f"system1_judge step {step_idx} missing hybrid_anchor"), playbook, None

                if step.sensitive_redacted and anchor.node_tier == "system1_jev":
                    return _fail_receipt("blocked_sensitive_redacted"), playbook, None

                if anchor.node_tier == "local_code":
                    raw_local = step_executor(step, valid_inputs, outputs)
                    local_res = raw_local if isinstance(raw_local, Mapping) else {}
                    steps_executed += 1
                    signal = detect_step_drift(
                        step,
                        local_res,
                        playbook,
                        {"inputs": valid_inputs, "outputs": outputs},
                    )
                    if signal is not None:
                        drift_signals.append(signal.to_dict())
                        return _fail_receipt(signal.reason), playbook, None
                    local_out = (
                        copy.deepcopy(dict(local_res["outputs"]))
                        if isinstance(local_res.get("outputs"), Mapping)
                        else {}
                    )
                    if anchor.expected_schema:
                        schema_ok, schema_violations = _validate_expected_schema(
                            local_out, anchor.expected_schema
                        )
                        if not schema_ok:
                            return (
                                _fail_receipt(
                                    f"local_code schema validation failed: {'; '.join(schema_violations)}"
                                ),
                                playbook,
                                None,
                            )
                    outputs.update(local_out)
                    step_outputs_history.append({"outputs": copy.deepcopy(local_out)})
                    continue

                if anchor.node_tier == "system2_escalate":
                    steps_executed += 1
                    if active_escalator is None:
                        return _fail_receipt("missing system2_escalator"), playbook, None
                    escalation_ctx = {
                        "reason": "explicit_system2_escalate",
                        "step_index": step_idx,
                        "modality": step.modality,
                        "node_tier": anchor.node_tier,
                    }
                    s2_raw = _invoke_system2_escalator(
                        active_escalator,
                        step,
                        valid_inputs,
                        outputs,
                        escalation_ctx,
                    )
                    s2_ok, s2_out, s2_err = _finalize_system2_result(s2_raw, step, anchor)
                    if not s2_ok:
                        return _fail_receipt(s2_err), playbook, None
                    outputs.update(s2_out)
                    step_outputs_history.append({"outputs": copy.deepcopy(s2_out)})
                    continue

                # node_tier == "system1_jev" (hosted API, NEVER local or $0 when tokens > 0)
                steps_executed += 1
                failure_reason = ""
                schema_violations: list[str] = []
                post_violations: list[str] = []
                judge_raw: Mapping[str, Any] = {}

                if active_judge is None:
                    failure_reason = "missing system1_judge"
                else:
                    raw_j = active_judge(step, valid_inputs, outputs)
                    judge_raw = raw_j if isinstance(raw_j, Mapping) else {}
                    j_tokens, j_cost = _extract_call_usage(judge_raw, is_jev=True)
                    total_tokens += j_tokens
                    total_cost_usd += j_cost
                    used_system1_jev = True

                    j_ok = judge_raw.get("ok") is not False and judge_raw.get("succeeded") is not False
                    j_abstained = judge_raw.get("abstained") is True
                    raw_conf = judge_raw.get("confidence")
                    if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool):
                        j_conf = float(raw_conf)
                    else:
                        j_conf = 0.0
                    j_out = (
                        copy.deepcopy(dict(judge_raw["outputs"]))
                        if isinstance(judge_raw.get("outputs"), Mapping)
                        else {}
                    )

                    if not j_ok:
                        failure_reason = str(judge_raw.get("error") or "system1_judge_failed")
                    elif j_abstained:
                        failure_reason = "system1_judge_abstained"
                    elif j_conf < anchor.confidence_threshold:
                        failure_reason = (
                            f"system1_judge confidence {j_conf:.4f} < threshold {anchor.confidence_threshold:.4f}"
                        )
                    else:
                        if anchor.expected_schema:
                            schema_ok, schema_violations = _validate_expected_schema(
                                j_out, anchor.expected_schema
                            )
                            if not schema_ok:
                                failure_reason = (
                                    f"system1_judge schema validation failed: {'; '.join(schema_violations)}"
                                )
                        if not failure_reason:
                            candidate_outputs = copy.deepcopy(outputs)
                            candidate_outputs.update(j_out)
                            post_violations = _evaluate_step_postconditions(
                                step, valid_inputs, candidate_outputs
                            )
                            if post_violations:
                                failure_reason = (
                                    f"system1_judge postcondition failed: {'; '.join(post_violations)}"
                                )
                            else:
                                outputs = candidate_outputs
                                step_outputs_history.append({"outputs": copy.deepcopy(j_out)})
                                continue

                # Escalate on System-1 failure/low-confidence/abstention/schema/postcondition failure
                if anchor.fallback_to_system2:
                    if active_escalator is not None:
                        escalation_ctx = {
                            "reason": failure_reason,
                            "step_index": step_idx,
                            "modality": step.modality,
                            "node_tier": anchor.node_tier,
                            "system1_result": copy.deepcopy(dict(judge_raw)),
                            "schema_violations": list(schema_violations),
                            "postcondition_violations": list(post_violations),
                        }
                        s2_raw = _invoke_system2_escalator(
                            active_escalator,
                            step,
                            valid_inputs,
                            outputs,
                            escalation_ctx,
                        )
                        s2_ok, s2_out, s2_err = _finalize_system2_result(s2_raw, step, anchor)
                        if not s2_ok:
                            return _fail_receipt(s2_err), playbook, None
                        outputs.update(s2_out)
                        step_outputs_history.append({"outputs": copy.deepcopy(s2_out)})
                        continue
                    if auto_heal and active_resolver is not None:
                        esc_signal = DriftSignal(
                            playbook_id=playbook.playbook_id,
                            playbook_version=playbook.version,
                            step_index=step_idx,
                            modality=step.modality,
                            drift_kind="postcondition_mismatch" if post_violations else "execution_error",
                            reason=failure_reason,
                            expected_anchor=_expected_anchor_dict(step),
                            observed_state=_sanitize_observed_state(judge_raw),
                            postcondition_violations=list(post_violations),
                            detected_at_utc=_utc_now_iso(),
                        )
                        drift_signals.append(esc_signal.to_dict())
                        esc_res = active_resolver(esc_signal, template_step, playbook)
                        if esc_res is not None:
                            total_tokens += int(esc_res.tokens_used)
                            total_cost_usd += float(esc_res.estimated_cost_usd)
                        if esc_res is not None and esc_res.resolved and esc_res.patched_step is not None:
                            patched_out = (
                                copy.deepcopy(dict(esc_res.patched_step.outputs))
                                if isinstance(esc_res.patched_step.outputs, Mapping)
                                else {}
                            )
                            outputs.update(patched_out)
                            step_outputs_history.append({"outputs": copy.deepcopy(patched_out)})
                            used_system2 = True
                            continue
                return _fail_receipt(failure_reason), playbook, None

            # --------------------------------------------------------------
            # Modality: Explicit System-2 Escalation Node
            # --------------------------------------------------------------
            if step.modality == "system2_escalate":
                steps_executed += 1
                if active_escalator is None:
                    return _fail_receipt("missing system2_escalator"), playbook, None
                anchor = step.hybrid_anchor
                escalation_ctx = {
                    "reason": "explicit_system2_escalate",
                    "step_index": step_idx,
                    "modality": step.modality,
                    "node_tier": anchor.node_tier if anchor is not None else "system2_escalate",
                }
                s2_raw = _invoke_system2_escalator(
                    active_escalator,
                    step,
                    valid_inputs,
                    outputs,
                    escalation_ctx,
                )
                s2_ok, s2_out, s2_err = _finalize_system2_result(s2_raw, step, anchor)
                if not s2_ok:
                    return _fail_receipt(s2_err), playbook, None
                outputs.update(s2_out)
                step_outputs_history.append({"outputs": copy.deepcopy(s2_out)})
                continue

            # --------------------------------------------------------------
            # Standard Local Modalities: desktop / browser / cli
            # --------------------------------------------------------------
            raw_result = step_executor(step, valid_inputs, outputs)
            result = raw_result if isinstance(raw_result, Mapping) else {}
            steps_executed += 1

            signal = detect_step_drift(step, result, playbook, {"inputs": valid_inputs, "outputs": outputs})
            if signal is None:
                step_out: dict[str, Any] = {}
                if isinstance(result.get("outputs"), Mapping):
                    step_out = copy.deepcopy(dict(result["outputs"]))
                    outputs.update(step_out)
                step_outputs_history.append({"outputs": copy.deepcopy(step_out)})
                continue

            drift_signals.append(signal.to_dict())
            if not auto_heal:
                return _fail_receipt(signal.reason), playbook, None

            resolution: DriftResolution | None = None
            allow_local_ring = getattr(active_resolver, "enable_local_anchor_ring", True)
            if (
                allow_local_ring
                and template_step.desktop_anchor is not None
                and template_step.desktop_anchor.has_anchor_ring()
            ):
                raw_frame_rgb = result.get("frame_rgb")
                raw_img_bytes = result.get("image_bytes") or result.get("screenshot_bytes")
                resolution = resolve_local_anchor_ring_drift(
                    signal,
                    template_step,
                    playbook,
                    frame_rgb=raw_frame_rgb if isinstance(raw_frame_rgb, (tuple, list)) and len(raw_frame_rgb) == 3 else None,  # type: ignore[arg-type]
                    image_bytes=bytes(raw_img_bytes) if isinstance(raw_img_bytes, (bytes, bytearray)) else None,
                )

            if resolution is None:
                if active_resolver is None:
                    return _fail_receipt(signal.reason), playbook, None
                resolution = active_resolver(signal, template_step, playbook)
            if resolution is None or not resolution.resolved or resolution.patched_step is None:
                if resolution is not None:
                    total_tokens += int(resolution.tokens_used)
                    total_cost_usd += float(resolution.estimated_cost_usd)
                return (
                    _fail_receipt(
                        resolution.reason if resolution is not None and resolution.reason else "drift_unresolved"
                    ),
                    playbook,
                    None,
                )

            blocked, block_reason = is_tier_b_blocked_step(resolution.patched_step)
            if blocked:
                raise TierBCompilationBlockedError(
                    f"Healed step {step_idx} blocked by Tier-B gate: {block_reason}"
                )

            if resolution.patch_diff:
                patch_from_diff = {
                    field_name: entry["new"]
                    for field_name, entry in resolution.patch_diff.items()
                    if isinstance(entry, Mapping) and "new" in entry
                }
                patched_template_step, _ = _apply_anchor_patch(template_step, patch_from_diff)
            else:
                patched_template_step = copy.deepcopy(resolution.patched_step)

            healed_steps = copy.deepcopy(playbook.steps)
            healed_steps[step_idx] = patched_template_step

            healed_playbook = CompiledPlaybook(
                playbook_id=playbook.playbook_id,
                workflow_name=playbook.workflow_name,
                version=playbook.version + 1,
                parent_version=playbook.version,
                parent_sha256=playbook.playbook_sha256,
                fingerprint=playbook.fingerprint,
                schema_version=playbook.schema_version,
                input_schema=copy.deepcopy(playbook.input_schema),
                preconditions=copy.deepcopy(playbook.preconditions),
                steps=healed_steps,
                postconditions=copy.deepcopy(playbook.postconditions),
                source_trajectory_ids=list(playbook.source_trajectory_ids),
                support_count=playbook.support_count,
                provenance=playbook.provenance,
                compiled_at_utc=_utc_now_iso(),
                heal_history=copy.deepcopy(playbook.heal_history),
            )

            reverified_outputs = copy.deepcopy(outputs)
            reverified_history = copy.deepcopy(step_outputs_history)
            total_tokens += int(resolution.tokens_used)
            total_cost_usd += float(resolution.estimated_cost_usd)

            for tail_idx in range(step_idx, len(healed_playbook.steps)):
                tail_step = _render_single_step(
                    healed_playbook.steps[tail_idx],
                    valid_inputs,
                    step_outputs=reverified_history,
                    outputs=reverified_outputs,
                    defer_missing_steps=False,
                )
                tail_raw = step_executor(tail_step, valid_inputs, reverified_outputs)
                tail_result = tail_raw if isinstance(tail_raw, Mapping) else {}
                steps_executed += 1
                tail_signal = detect_step_drift(
                    tail_step,
                    tail_result,
                    healed_playbook,
                    {"inputs": valid_inputs, "outputs": reverified_outputs},
                )
                if tail_signal is not None:
                    drift_signals.append(tail_signal.to_dict())
                    outputs = reverified_outputs
                    return (
                        _fail_receipt(f"post-heal reverification failed at step {tail_idx}: {tail_signal.reason}"),
                        playbook,
                        None,
                    )
                tail_out: dict[str, Any] = {}
                if isinstance(tail_result.get("outputs"), Mapping):
                    tail_out = copy.deepcopy(dict(tail_result["outputs"]))
                    reverified_outputs.update(tail_out)
                reverified_history.append({"outputs": copy.deepcopy(tail_out)})

            post_ctx = {"inputs": valid_inputs, "outputs": reverified_outputs}
            passed = 0
            post_errors: list[str] = []
            for cond in healed_playbook.postconditions:
                cond_ok, cond_err = _evaluate_condition(cond, post_ctx)
                if cond_ok:
                    passed += 1
                else:
                    post_errors.append(f"{cond.name}: {cond_err}")

            if passed != len(healed_playbook.postconditions):
                outputs = reverified_outputs
                return _fail_receipt("; ".join(post_errors), postconditions_passed=passed), playbook, None

            heal_receipt = HealProvenanceReceipt(
                heal_id=f"heal-{uuid.uuid4().hex[:12]}",
                playbook_id=healed_playbook.playbook_id,
                old_version=playbook.version,
                new_version=healed_playbook.version,
                old_playbook_sha256=playbook.playbook_sha256,
                new_playbook_sha256="",
                drifted_step_index=step_idx,
                drift_kind=signal.drift_kind,
                drift_reason=signal.reason,
                patch_diff=copy.deepcopy(resolution.patch_diff),
                resolver_name=resolution.resolver_name,
                resolver_kind=resolution.resolver_kind,
                model_id=resolution.model_id,
                jev_call_id=resolution.jev_call_id,
                jev_receipt_sha256=resolution.jev_receipt_sha256,
                heal_latency_ms=resolution.latency_ms,
                heal_tokens_used=resolution.tokens_used,
                heal_cost_usd=resolution.estimated_cost_usd,
                postconditions_reverified=True,
                healed_at_utc=_utc_now_iso(),
            )
            healed_playbook.heal_history.append(heal_receipt.to_dict())
            healed_playbook.seal()
            healed_playbook.heal_history[-1]["new_playbook_sha256"] = healed_playbook.playbook_sha256
            heal_receipt.new_playbook_sha256 = healed_playbook.playbook_sha256

            heal_tier = (
                "local_anchor_ring_heal"
                if resolution.resolver_kind == LOCAL_ANCHOR_RING_RESOLVER_KIND
                else "hosted_jev_vision_heal"
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            receipt = PlaybookVerificationReceipt(
                playbook_id=healed_playbook.playbook_id,
                version=healed_playbook.version,
                playbook_sha256=healed_playbook.playbook_sha256,
                verified=True,
                dry_run=False,
                elapsed_ms=elapsed_ms,
                under_50ms_sla=elapsed_ms < self.sla_ms,
                under_40ms_sla=elapsed_ms < DEFAULT_LOCAL_REPLAY_SLA_MS,
                tokens_used=total_tokens,
                estimated_cost_usd=total_cost_usd,
                execution_tier=heal_tier,
                steps_executed=steps_executed,
                postconditions_passed=passed,
                postconditions_total=len(healed_playbook.postconditions),
                drift_signals=drift_signals,
                outputs=reverified_outputs,
                timestamp_utc=_utc_now_iso(),
            )
            return receipt, healed_playbook, heal_receipt

        post_ctx = {"inputs": valid_inputs, "outputs": outputs}
        passed = 0
        post_errors = []
        for cond in playbook.postconditions:
            cond_ok, cond_err = _evaluate_condition(cond, post_ctx)
            if cond_ok:
                passed += 1
            else:
                post_errors.append(f"{cond.name}: {cond_err}")

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        verified = passed == len(playbook.postconditions)
        if not verified:
            final_tier = "failed"
        elif used_system2:
            final_tier = "hybrid_system2_escalate"
        elif used_system1_jev:
            final_tier = "hybrid_system1_jev"
        else:
            final_tier = "local_deterministic_smartscript"
        receipt = PlaybookVerificationReceipt(
            playbook_id=playbook.playbook_id,
            version=playbook.version,
            playbook_sha256=playbook.playbook_sha256,
            verified=verified,
            dry_run=False,
            elapsed_ms=elapsed_ms,
            under_50ms_sla=elapsed_ms < self.sla_ms,
            under_40ms_sla=elapsed_ms < DEFAULT_LOCAL_REPLAY_SLA_MS,
            tokens_used=total_tokens,
            estimated_cost_usd=total_cost_usd,
            execution_tier=final_tier,
            steps_executed=steps_executed,
            postconditions_passed=passed,
            postconditions_total=len(playbook.postconditions),
            drift_signals=drift_signals,
            outputs=outputs,
            error_message="; ".join(post_errors),
            timestamp_utc=_utc_now_iso(),
        )
        return receipt, playbook, None
