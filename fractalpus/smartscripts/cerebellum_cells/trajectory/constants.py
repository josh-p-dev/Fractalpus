"""Layer 0 constants, regexes, patchable field sets, and exceptions for trajectory cells."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.smartscripts._primitives import CompilationGateError

if TYPE_CHECKING:
    from .drift_models import DriftSignal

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
        super().__init__(
            message
            or f"Drift detected at step {signal.step_index}: {signal.drift_kind} ({signal.reason})"
        )


__all__ = [
    "CEREBELLUM_SCHEMA_VERSION",
    "VALID_ACTION_MODALITIES",
    "VALID_HYBRID_NODE_TIERS",
    "VALID_DESKTOP_ACTIONS",
    "VALID_BROWSER_ACTIONS",
    "VALID_CLI_ACTIONS",
    "VALID_FS_ACTIONS",
    "VALID_DRIFT_KINDS",
    "HOSTED_JEV_MODEL_ID",
    "HOSTED_JEV_VISION_MODEL",
    "HOSTED_JEV_VISION_EXECUTION_KIND",
    "LOCAL_ANCHOR_RING_RESOLVER_KIND",
    "DEFAULT_ANCHOR_RING_MIN_CONFIDENCE",
    "DEFAULT_ANCHOR_RING_INNER_MAX_HAMMING",
    "DEFAULT_ANCHOR_RING_OUTER_MAX_HAMMING",
    "DEFAULT_ANCHOR_RING_SIBLING_TOLERANCE_MILLI",
    "TYPESAFE_STD_2027_INPUT_USD_PER_1M",
    "TYPESAFE_STD_2027_OUTPUT_USD_PER_1M",
    "JEV_INPUT_USD_PER_MTOK",
    "JEV_OUTPUT_USD_PER_MTOK",
    "DEFAULT_SLA_MS",
    "DEFAULT_LOCAL_REPLAY_SLA_MS",
    "estimate_hosted_jev_cost_usd",
    "_VALID_ACTIONS_BY_MODALITY",
    "_TEMPLATE_TOKEN_RE",
    "_HEX_RE",
    "_SHORT_FLAG_RE",
    "_DATA_IMAGE_RE",
    "_WIN_USER_PATH_RE",
    "_MAC_USER_PATH_RE",
    "_LINUX_HOME_PATH_RE",
    "_SECRET_PATTERNS",
    "_SENSITIVE_KEY_NAMES",
    "_TIER_B_PAYMENT_RE",
    "_TIER_B_DESTRUCTIVE_PATTERNS",
    "_TIER_B_AUTH_WALL_RE",
    "_DESKTOP_PATCHABLE_FIELDS",
    "_BROWSER_PATCHABLE_FIELDS",
    "_CLI_PATCHABLE_FIELDS",
    "CerebellumError",
    "TierBCompilationBlockedError",
    "PlaybookIntegrityError",
    "DriftDetectedError",
]
