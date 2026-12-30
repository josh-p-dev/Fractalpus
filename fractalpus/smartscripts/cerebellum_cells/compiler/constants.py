"""Core constants, safety regexes, and facade lookup helpers for the Cerebellum compiler."""

from __future__ import annotations

import importlib
import re
import sys
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
)
from fractalpus.smartscripts._primitives import (
    CompilationGateError,
    SkillCondition,
)
from fractalpus.smartscripts.dag import (
    PLAN_SCHEMA_VERSION,
    canonical_json_dumps,
    resolve_adaptive_concurrency,
)
from fractalpus.smartscripts.dag_executor import (
    NodeExecutionReceipt,
    SmartScriptDagReceipt,
)
from fractalpus.smartscripts.jev_s1_adapter import (
    JevS1Decision,
    ask_s1_pack,
    decide_tri_state,
)
from fractalpus.smartscripts.subplaybook import (
    SubPlaybookReceipt,
    parse_immutable_ref,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    CompiledPlaybook,
    DriftResolution,
    HostedJevVisionDriftResolver,
    HybridNodeAnchor,
    compute_trajectory_fingerprint,
)

# Retain SSOT references cleanly for module-level contract traceability.
_SSOT_REFS = (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    CompilationGateError,
    SkillCondition,
    canonical_json_dumps,
    resolve_adaptive_concurrency,
    NodeExecutionReceipt,
    SmartScriptDagReceipt,
    ask_s1_pack,
    decide_tri_state,
    JevS1Decision,
    parse_immutable_ref,
    SubPlaybookReceipt,
    CompiledPlaybook,
    DriftResolution,
    HostedJevVisionDriftResolver,
    HybridNodeAnchor,
    compute_trajectory_fingerprint,
)

# ---------------------------------------------------------------------------
# Public Constants
# ---------------------------------------------------------------------------

CEREBELLUM_DAG_SCHEMA_VERSION: str = PLAN_SCHEMA_VERSION
CEREBELLUM_BUNDLE_FORMAT: str = "cerebellum.dag_bundle.v1"
DEFAULT_CEREBELLUM_STORE_DIR: str = ".ops/smartscripts/cerebellum"

# Keep the receipt wire value independent of Ghost Hands's optional browser stack.
EXECUTION_KIND_LOCAL: str = "local_zero_cost"
TIER_LOCAL_CODE: str = "local_code"
TIER_SYSTEM1_JEV: str = "system1_jev"
TIER_SYSTEM2_ESCALATE: str = "system2_escalate"

# ---------------------------------------------------------------------------
# Safety Gate Patterns (Fail-Closed Tier-B + Secrets + Host Paths)
# ---------------------------------------------------------------------------

_POSITIVE_OUTCOME_STATUSES: frozenset[str] = frozenset(
    {"ok", "passed", "succeeded", "verified"}
)
_NEGATIVE_STEP_STATUSES: frozenset[str] = frozenset({"error", "failed", "failure"})
_POSITIVE_STEP_STATUSES: frozenset[str] = frozenset({"ok", "succeeded", "passed"})

_LOGIN_CREDENTIAL_RE = re.compile(
    r"(?:\blogin\b|\bsign[\s_-]*in\b|\bsignin\b|\bpassword\b|\bpasswd\b|"
    r"\bcredential(?:s)?\b|\bapi[\s_-]*key\b|\bclient[\s_-]*secret\b|"
    r"\bprivate[\s_-]*key\b)",
    re.IGNORECASE,
)

_EXTERNAL_POST_RE = re.compile(
    r"(?:\bsend[\s_-]*email\b|\bsmtp\b|\bpost[\s_-]*tweet\b|\bpublish[\s_-]*post\b|"
    r"\bslack[\s_-]*post\b|\bdiscord[\s_-]*send\b|\bsend[\s_-]*external[\s_-]*message\b|"
    r"\bpost[\s_-]*comment\b|\bmailto:)",
    re.IGNORECASE,
)

_SECRET_PATTERN_SPECS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-[A-Za-z0-9_-]{6,}\b"), "secret_openai_style_key"),
    (re.compile(r"\bghp_[A-Za-z0-9]{6,}\b"), "secret_github_pat"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{6,}\b"), "secret_github_fine_grained_pat"),
    (re.compile(r"\bAIza[A-Za-z0-9_-]{6,}\b"), "secret_google_api_key"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{4,}"), "secret_bearer_token"),
    (re.compile(r"BEGIN\s+(?:[A-Z]+\s+)?PRIVATE\s+KEY"), "secret_private_key_block"),
    (re.compile(r"(?:^|[/\\\s'\"])\.env(?:\.[A-Za-z0-9_-]+)?(?:$|[/\\\s'\"])"), "secret_dotenv_path"),
    (re.compile(r"(?:^|[/\\\s'\"])id_rsa(?:\.pub)?(?:$|[/\\\s'\"])"), "secret_ssh_key_path"),
    (re.compile(r"(?:^|[/\\\s'\"])credentials\.json(?:$|[/\\\s'\"])", re.IGNORECASE), "secret_credentials_json"),
    (re.compile(r"(?:^|[/\\\s'\"])secrets[/\\]", re.IGNORECASE), "secret_directory_path"),
)

_HOST_HOME_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[/\\]Users[/\\][^/\\\s'\"]+|(?<![A-Za-z0-9_.-])/Users/[^/\s'\"]+|(?<![A-Za-z0-9_.-])/home/[^/\s'\"]+)"
)

_TEMPLATE_VAR_RE = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_.-]*)\}\}")
_VALID_HEAL_STRATEGIES: frozenset[str] = frozenset({"reanchor", "retry", "skip"})


def _facade_attr(name: str, default: Any) -> Any:
    mod = sys.modules.get("fractalpus.smartscripts.cerebellum_compiler")
    if mod is None:
        try:
            mod = importlib.import_module("fractalpus.smartscripts.cerebellum_compiler")
        except ImportError:
            mod = None
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    return default
