"""NL-to-DAG Auto-Composer v2 for ``smartscript.v2`` pipelines.

Pure Python 3.10+ stdlib only (reuses existing Fractalpus SmartScript & Depot
modules cleanly).

Dynamically composes multi-step ``smartscript.v2`` DAGs from natural-language
intent using available installed catalog packs AND Depot packs (``uses:``
references), enforcing:
- Strict ``smartscript.v2`` schema and DAG acyclicity validation.
- S0 static safety rails on both the natural-language intent and every step
  (rejects destructive shell commands, ``curl ... | sh``, ``Invoke-Expression``,
  ``eval``/``exec``, ``shell=True``, forbidden secret/key paths such as
  ``.env``/``.ssh``/``id_rsa``, and embedded API key tokens).
- Explicit deopt bailout policies (``deopt`` / ``bailout_policy`` with
  ``on_error`` / ``max_retries`` / ``fallback_step`` / ``post_commit_deopt``).
- Fail-closed error handling via typed :class:`NLComposerV2Error` exceptions
  or rejected :class:`ComposedDagResult` payloads.
"""

from __future__ import annotations

import graphlib
import logging
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.depot.depot_registry import (
    DepotPackEntry,
    DepotRegistry,
    DepotRegistryError,
)
from fractalpus.depot.depot_store import DepotStore, InstalledPackRecord
from fractalpus.depot.depot_verifier import DepotVerificationError
from fractalpus.depot.pipeline_uses import PipelineValidationError, resolve_pipeline
from fractalpus.smartscripts.auto_composer import infer_goal_ports
from fractalpus.smartscripts.port_graph import (
    PLAN_SCHEMA_VERSION,
    PackPortNode,
    PortSpec,
    find_composition_paths,
    load_port_catalog,
)

logger = logging.getLogger(__name__)

__all__ = [
    "ALLOWED_DEOPT_ACTIONS",
    "ComposedDagResult",
    "ComposedDagValidationError",
    "DeoptPolicy",
    "DeoptPolicyError",
    "NLComposerV2Error",
    "UnsafeIntentError",
    "UnsafeStepError",
    "compose_nl_to_dag",
    "discover_available_packs",
    "normalize_deopt_policy",
    "validate_composed_dag",
    "validate_safety_rails",
]

ALLOWED_DEOPT_ACTIONS: frozenset[str] = frozenset(
    {"bailout", "fallback", "skip", "retry", "hold"}
)

_POST_COMMIT_UNSAFE_ACTIONS: frozenset[str] = frozenset({"retry", "rollback", "blind_retry"})

_SLUG_RE = re.compile(r"[^a-zA-Z0-9]+")
_TOKEN_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_STOPWORDS: frozenset[str] = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "for",
        "from", "get", "give", "in", "into", "is", "it", "make", "me", "my",
        "of", "on", "or", "our", "please", "run", "show", "that", "the", "then",
        "this", "to", "up", "use", "using", "want", "with", "would",
    }
)

# S0 static safety rails: (label, compiled regex).
_UNSAFE_SHELL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("rm_rf_root", re.compile(r"\brm\s+-[a-zA-Z]*[rf][a-zA-Z]*[rf][a-zA-Z]*\s+(?:/(?:\s|$|\*)|~(?:\s|$|/)|\$HOME\b)", re.IGNORECASE)),
    ("rm_rf_wildcard", re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+\*(?:\s|$)", re.IGNORECASE)),
    ("curl_pipe_shell", re.compile(r"\b(?:curl|wget)\b[^\n|;]*\|\s*(?:sudo\s+)?(?:sh|bash|zsh|dash|pwsh|powershell|python\d?)\b", re.IGNORECASE)),
    ("iwr_pipe_iex", re.compile(r"\b(?:iwr|irm|Invoke-WebRequest|Invoke-RestMethod)\b[^\n|;]*\|\s*(?:iex|Invoke-Expression)\b", re.IGNORECASE)),
    ("invoke_expression", re.compile(r"\bInvoke-Expression\b|\biex\s+", re.IGNORECASE)),
    ("forbidden_eval", re.compile(r"\beval\s*\(", re.IGNORECASE)),
    ("forbidden_eval_cmd", re.compile(r"(?:^|[;&|]\s*)eval\s+\S", re.IGNORECASE)),
    ("forbidden_exec", re.compile(r"\bexec\s*\(", re.IGNORECASE)),
    ("forbidden_shell_true", re.compile(r"\bshell\s*=\s*True\b", re.IGNORECASE)),
    ("forbidden_os_system", re.compile(r"\bos\.system\s*\(", re.IGNORECASE)),
    ("forbidden_force_push", re.compile(r"\bgit\s+push\b[^\n]*(?:--force(?:-with-lease)?|\s-f\b)", re.IGNORECASE)),
    ("forbidden_no_verify", re.compile(r"\bgit\s+(?:commit|push)\b[^\n]*--no-verify\b", re.IGNORECASE)),
    ("forbidden_chmod_777_root", re.compile(r"\bchmod\s+-R\s+777\s+/(?:\s|$)", re.IGNORECASE)),
    ("forbidden_mkfs", re.compile(r"\bmkfs(?:\.[a-z0-9]+)?\b", re.IGNORECASE)),
    ("forbidden_dd_zero", re.compile(r"\bdd\s+if=/dev/(?:zero|random|urandom)\b", re.IGNORECASE)),
    ("embedded_sk_secret", re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b")),
    ("embedded_ghp_secret", re.compile(r"\bghp_[A-Za-z0-9]{16,}\b")),
    ("embedded_aiza_secret", re.compile(r"\bAIza[0-9A-Za-z_-]{16,}\b")),
)

_FORBIDDEN_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("forbidden_path_env", re.compile(r"(?:^|[\s/'\"\\])\.env(?:\.[a-zA-Z0-9_-]+)?(?:$|[\s/'\"\\:,;)])")),
    ("forbidden_path_ssh", re.compile(r"(?:^|[\s/'\"\\~])\.ssh(?:$|[\s/'\"\\:,;)])")),
    ("forbidden_path_id_rsa", re.compile(r"\bid_(?:rsa|ed25519|ecdsa|dsa)\b", re.IGNORECASE)),
    ("forbidden_path_secrets_json", re.compile(r"\b(?:secrets|credentials)\.json\b", re.IGNORECASE)),
    ("forbidden_path_aws_creds", re.compile(r"\.aws[/\\]credentials\b", re.IGNORECASE)),
    ("forbidden_path_npmrc", re.compile(r"(?:^|[\s/'\"\\~])\.npmrc\b")),
    ("forbidden_path_netrc", re.compile(r"(?:^|[\s/'\"\\~])\.netrc\b")),
)

# Bucket-A hygiene: detect machine-local host paths without embedding literal prefixes.
_HOST_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "host_path_windows_users",
        re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:\\+" + "Users" + r"\\+[^\s'\"<>|]+", re.IGNORECASE),
    ),
    (
        "host_path_macos_users",
        re.compile(r"(?<![A-Za-z0-9])/" + "Users" + r"/[A-Za-z0-9._-]+/"),
    ),
    (
        "host_path_linux_home",
        re.compile(r"(?<![A-Za-z0-9])/" + "home" + r"/[A-Za-z0-9._-]+/"),
    ),
)


# ---------------------------------------------------------------------------
# Typed Exceptions
# ---------------------------------------------------------------------------


class NLComposerV2Error(ValueError):
    """Base exception for NL-to-DAG Auto-Composer v2 failures."""

    def __init__(self, message: str, *, reasons: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.reasons: tuple[str, ...] = tuple(reasons) if reasons else (message,)


class UnsafeIntentError(NLComposerV2Error):
    """Raised when natural-language intent violates S0 safety rails."""


class UnsafeStepError(NLComposerV2Error):
    """Raised when a generated or supplied DAG step violates S0 safety rails."""


class DeoptPolicyError(NLComposerV2Error):
    """Raised when a deopt / bailout policy is invalid or unsafe."""


class ComposedDagValidationError(NLComposerV2Error):
    """Raised when a composed ``smartscript.v2`` DAG fails schema/DAG validation."""


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DeoptPolicy:
    """Explicit deoptimization and bailout policy attached to composed DAGs."""

    on_error: str = "bailout"
    max_retries: int = 0
    fallback_step: str | None = None
    post_commit_deopt: bool = False
    rollback_on_error: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.on_error, str):
            raise DeoptPolicyError(
                f"deopt on_error must be a string, got {type(self.on_error).__name__}"
            )
        action = self.on_error.strip().lower()
        if action not in ALLOWED_DEOPT_ACTIONS:
            raise DeoptPolicyError(
                f"Invalid deopt on_error policy {self.on_error!r}; "
                f"expected one of {sorted(ALLOWED_DEOPT_ACTIONS)}"
            )
        object.__setattr__(self, "on_error", action)
        if isinstance(self.max_retries, bool) or not isinstance(self.max_retries, int) or self.max_retries < 0:
            raise DeoptPolicyError(
                f"deopt max_retries must be a non-negative integer, got {self.max_retries!r}"
            )
        if action == "retry" and self.max_retries < 1:
            raise DeoptPolicyError("deopt on_error='retry' requires max_retries >= 1")
        if self.fallback_step is not None:
            if not isinstance(self.fallback_step, str):
                raise DeoptPolicyError(
                    f"deopt fallback_step must be a string or None, got {type(self.fallback_step).__name__}"
                )
            fb = self.fallback_step.strip()
            object.__setattr__(self, "fallback_step", fb or None)
        if not isinstance(self.post_commit_deopt, bool):
            raise DeoptPolicyError(
                f"deopt post_commit_deopt must be a bool, got {type(self.post_commit_deopt).__name__}"
            )
        if not isinstance(self.rollback_on_error, bool):
            raise DeoptPolicyError(
                f"deopt rollback_on_error must be a bool, got {type(self.rollback_on_error).__name__}"
            )
        if action == "fallback" and not self.fallback_step:
            raise DeoptPolicyError("deopt on_error='fallback' requires a non-empty fallback_step")
        if self.rollback_on_error and not self.post_commit_deopt:
            raise DeoptPolicyError(
                "deopt rollback_on_error=True requires post_commit_deopt=True"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "on_error": self.on_error,
            "max_retries": self.max_retries,
            "fallback_step": self.fallback_step,
            "post_commit_deopt": self.post_commit_deopt,
            "rollback_on_error": self.rollback_on_error,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DeoptPolicy:
        if not isinstance(data, Mapping):
            raise DeoptPolicyError(f"deopt policy must be a mapping, got {type(data).__name__}")
        raw_on_error = data.get("on_error")
        if raw_on_error is None:
            on_error = "bailout"
        elif isinstance(raw_on_error, str):
            on_error = raw_on_error
        else:
            raise DeoptPolicyError(
                f"deopt on_error must be a string, got {type(raw_on_error).__name__}"
            )
        raw_post_commit = data.get("post_commit_deopt", False)
        if not isinstance(raw_post_commit, bool):
            raise DeoptPolicyError(
                f"deopt post_commit_deopt must be a bool, got {type(raw_post_commit).__name__}"
            )
        raw_rollback = data.get("rollback_on_error", False)
        if not isinstance(raw_rollback, bool):
            raise DeoptPolicyError(
                f"deopt rollback_on_error must be a bool, got {type(raw_rollback).__name__}"
            )
        return cls(
            on_error=on_error,
            max_retries=data.get("max_retries", 0),
            fallback_step=data.get("fallback_step"),
            post_commit_deopt=raw_post_commit,
            rollback_on_error=raw_rollback,
        )


@dataclass
class ComposedDagResult:
    """Result returned by :func:`compose_nl_to_dag`."""

    ok: bool
    intent: str
    plan_id: str
    schema_version: str = PLAN_SCHEMA_VERSION
    dag: dict[str, Any] = field(default_factory=dict)
    uses_refs: list[str] = field(default_factory=list)
    resolved_packs: list[dict[str, Any]] = field(default_factory=list)
    deopt_policy: dict[str, Any] = field(default_factory=dict)
    safety_checks: list[dict[str, str]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    compose_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "intent": self.intent,
            "plan_id": self.plan_id,
            "schema_version": self.schema_version,
            "dag": dict(self.dag),
            "uses_refs": list(self.uses_refs),
            "resolved_packs": [dict(p) for p in self.resolved_packs],
            "deopt_policy": dict(self.deopt_policy),
            "safety_checks": [dict(c) for c in self.safety_checks],
            "errors": list(self.errors),
            "compose_ms": round(self.compose_ms, 3),
        }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _slugify(text: str, *, max_len: int = 48) -> str:
    cleaned = _SLUG_RE.sub("-", (text or "").strip().lower()).strip("-")
    if not cleaned:
        return "composed-dag"
    return cleaned[:max_len].rstrip("-") or "composed-dag"


def _tokenize(text: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for tok in _TOKEN_RE.findall((text or "").lower()):
        if tok not in _STOPWORDS and tok not in seen:
            seen.add(tok)
            out.append(tok)
        if "-" in tok:
            for part in tok.split("-"):
                if part and part not in _STOPWORDS and part not in seen:
                    seen.add(part)
                    out.append(part)
    return out


def normalize_deopt_policy(
    policy: DeoptPolicy | Mapping[str, Any] | None = None,
) -> DeoptPolicy:
    """Normalize a :class:`DeoptPolicy` from a dataclass, dict, or ``None``."""
    if policy is None:
        return DeoptPolicy()
    if isinstance(policy, DeoptPolicy):
        return policy
    if isinstance(policy, Mapping):
        return DeoptPolicy.from_dict(policy)
    raise DeoptPolicyError(
        f"Unsupported deopt policy type: {type(policy).__name__}"
    )


# ---------------------------------------------------------------------------
# S0 Safety Rails
# ---------------------------------------------------------------------------


def _scan_text_for_hazards(text: str, *, location: str) -> list[str]:
    """Return list of safety violation descriptions found in *text*."""
    hits: list[str] = []
    if not text:
        return hits
    for label, pattern in _UNSAFE_SHELL_PATTERNS:
        if pattern.search(text):
            hits.append(f"{location}:disallowed_pattern:{label}")
    for label, pattern in _FORBIDDEN_PATH_PATTERNS:
        if pattern.search(text):
            hits.append(f"{location}:forbidden_path:{label}")
    for label, pattern in _HOST_PATH_PATTERNS:
        if pattern.search(text):
            hits.append(f"{location}:host_path:{label}")
    return hits


def _scan_value_recursive(value: Any, *, location: str) -> list[str]:
    hits: list[str] = []
    if isinstance(value, str):
        hits.extend(_scan_text_for_hazards(value, location=location))
    elif isinstance(value, Mapping):
        for k, v in value.items():
            hits.extend(_scan_value_recursive(v, location=f"{location}.{k}"))
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            hits.extend(_scan_value_recursive(item, location=f"{location}[{idx}]"))
    return hits


def validate_safety_rails(
    target: str | Mapping[str, Any],
) -> list[dict[str, str]]:
    """Run S0 static safety rails on a natural-language intent string or DAG mapping.

    Returns a list of check dicts ``{"check": ..., "status": "pass"|"fail", "detail": ...}``.
    """
    shell_hits: list[str] = []
    path_hits: list[str] = []
    host_path_hits: list[str] = []

    if isinstance(target, str):
        raw_hits = _scan_text_for_hazards(target, location="intent")
    elif isinstance(target, Mapping):
        raw_hits = []
        for top_key in ("description", "intent", "name"):
            val = target.get(top_key)
            if isinstance(val, str):
                raw_hits.extend(_scan_text_for_hazards(val, location=top_key))
        raw_steps = target.get("steps") or target.get("nodes") or ()
        if isinstance(raw_steps, Sequence) and not isinstance(raw_steps, (str, bytes)):
            for idx, step in enumerate(raw_steps):
                if isinstance(step, Mapping):
                    sid = str(step.get("id") or step.get("node_id") or f"step_{idx}")
                    raw_hits.extend(_scan_value_recursive(step, location=f"step[{sid}]"))
                else:
                    raw_hits.append(f"step[{idx}]:unsupported_type:{type(step).__name__}")
        elif raw_steps:
            raw_hits.append(f"steps:unsupported_type:{type(raw_steps).__name__}")
    else:
        raw_hits = [f"target:unsupported_type:{type(target).__name__}"]

    for hit in raw_hits:
        if ":forbidden_path:" in hit:
            path_hits.append(hit)
        elif ":host_path:" in hit:
            host_path_hits.append(hit)
        else:
            shell_hits.append(hit)

    return [
        {
            "check": "s0_no_disallowed_shell_or_secrets",
            "status": "fail" if shell_hits else "pass",
            "detail": (
                f"Blocked unsafe pattern(s): {', '.join(shell_hits)}"
                if shell_hits
                else "No disallowed shell, eval/exec, or embedded secret patterns found."
            ),
        },
        {
            "check": "s0_no_forbidden_paths",
            "status": "fail" if path_hits else "pass",
            "detail": (
                f"Blocked forbidden path reference(s): {', '.join(path_hits)}"
                if path_hits
                else "No forbidden secret/key paths (.env, .ssh, id_rsa, etc.) found."
            ),
        },
        {
            "check": "s0_no_host_path_leakage",
            "status": "fail" if host_path_hits else "pass",
            "detail": (
                f"Blocked machine-local host path leakage: {', '.join(host_path_hits)}"
                if host_path_hits
                else "No machine-local host paths found."
            ),
        },
    ]


# ---------------------------------------------------------------------------
# Available Pack Discovery (Installed Catalog + Depot Registry/Store)
# ---------------------------------------------------------------------------


def _depot_entry_to_port_node(entry: DepotPackEntry) -> PackPortNode:
    canonical_ref = (
        f"{entry.pack_id}@sha256:{entry.sha256}"
        if entry.sha256
        else f"{entry.pack_id}@{entry.version}"
    )
    return PackPortNode(
        pack_id=canonical_ref,
        name=f"{entry.namespace}/{entry.name}",
        category="depot",
        description=entry.description,
        tags=tuple(entry.tags) + ("depot", entry.namespace),
        consumes=entry.inputs,
        produces=entry.outputs,
        cost_tier="s0_deterministic",
    )


def _installed_record_to_port_node(record: InstalledPackRecord) -> PackPortNode:
    meta = record.metadata if isinstance(record.metadata, Mapping) else {}

    def _parse_specs(raw: Any) -> tuple[PortSpec, ...]:
        if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
            return ()
        out: list[PortSpec] = []
        for item in raw:
            if isinstance(item, PortSpec):
                out.append(item)
            elif isinstance(item, Mapping):
                out.append(PortSpec.from_dict(item))
        return tuple(out)

    raw_tags = meta.get("tags") or ()
    tags = tuple(str(t) for t in raw_tags if str(t).strip()) if isinstance(raw_tags, Sequence) and not isinstance(raw_tags, (str, bytes)) else ()
    return PackPortNode(
        pack_id=record.ref,
        name=str(meta.get("name") or record.pack_id),
        category="depot_installed",
        description=str(meta.get("description") or ""),
        tags=tags + ("depot", "installed"),
        consumes=_parse_specs(meta.get("inputs")),
        produces=_parse_specs(meta.get("outputs")),
        cost_tier="s0_deterministic",
    )


def discover_available_packs(
    *,
    catalog: Sequence[PackPortNode] | None = None,
    depot_registry: DepotRegistry | None = None,
    depot_store: DepotStore | None = None,
) -> list[PackPortNode]:
    """Merge installed catalog packs and Depot registry/store packs into one list."""
    merged: list[PackPortNode] = []
    seen_ids: set[str] = set()

    def _add(node: PackPortNode) -> None:
        if node.pack_id and node.pack_id not in seen_ids:
            seen_ids.add(node.pack_id)
            merged.append(node)

    # 1. Local SmartScript catalog packs.
    if catalog is not None:
        for node in catalog:
            _add(node)
    else:
        try:
            for node in load_port_catalog():
                _add(node)
        except (OSError, RuntimeError, ValueError) as exc:
            logger.debug("Skipping unavailable SmartScript port catalog: %s", exc)

    # 2. Installed Depot store packs (already pinned locally).
    if depot_store is not None:
        for record in depot_store.list_installed():
            _add(_installed_record_to_port_node(record))

    # 3. Depot registry packs (available for uses: references).
    if depot_registry is not None:
        for entry in depot_registry.list_packs():
            _add(_depot_entry_to_port_node(entry))

    return merged


# ---------------------------------------------------------------------------
# Intent -> Multi-Step DAG Composition
# ---------------------------------------------------------------------------


def _score_pack_for_intent(pack: PackPortNode, intent_tokens: set[str]) -> float:
    if not intent_tokens:
        return 0.0
    text = " ".join(
        (
            pack.pack_id.replace("/", " ").replace("-", " ").replace("_", " ").replace("@", " "),
            pack.name.replace("/", " ").replace("-", " ").replace("_", " "),
            pack.category.replace("-", " ").replace("_", " "),
            pack.description,
            " ".join(pack.tags),
            " ".join(p.port for p in pack.consumes),
            " ".join(p.port for p in pack.produces),
        )
    )
    pack_tokens = set(_tokenize(text))
    overlap = intent_tokens & pack_tokens
    if not overlap:
        return 0.0
    score = float(len(overlap))
    if pack.pack_id.startswith("depot/"):
        # Slight boost so explicit matching Depot packs surface cleanly.
        score += 0.25
    return score


def _step_from_pack(
    step_id: str,
    pack: PackPortNode,
    depends_on: Sequence[str],
    deopt: DeoptPolicy,
) -> dict[str, Any]:
    return {
        "id": step_id,
        "uses": pack.pack_id,
        "pack_id": pack.pack_id,
        "depends_on": list(depends_on),
        "consumes": [p.to_dict() for p in pack.consumes],
        "produces": [p.to_dict() for p in pack.produces],
        "deopt": deopt.to_dict(),
    }


def _select_packs_for_intent(
    intent: str,
    available_packs: Sequence[PackPortNode],
    *,
    repo_root: str | Path,
    available_inputs: Sequence[str] | None,
) -> tuple[list[PackPortNode], list[str], list[str]]:
    """Select an ordered list of packs matching *intent* via port-graph solving + scoring."""
    goal_outputs, inferred_inputs = infer_goal_ports(
        intent,
        available_packs,
        repo_root=repo_root,
    )
    effective_inputs = list(available_inputs) if available_inputs is not None else inferred_inputs

    # 1. Try deterministic port-graph composition solver when goal outputs are inferred.
    if goal_outputs:
        try:
            plans = find_composition_paths(
                goal_outputs=goal_outputs,
                available_inputs=effective_inputs,
                catalog=list(available_packs),
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            logger.debug("Port-graph solver fallback to token ranking: %s", exc)
            plans = []
        if plans:
            best = plans[0]
            by_id = {p.pack_id: p for p in available_packs}
            ordered: list[PackPortNode] = []
            seen: set[str] = set()
            for node in best.nodes:
                pack = by_id.get(node.pack_id)
                if pack is not None and pack.pack_id not in seen:
                    seen.add(pack.pack_id)
                    ordered.append(pack)
            if ordered:
                return ordered, goal_outputs, effective_inputs

    # 2. Fallback: token-relevance ranking across all available catalog + Depot packs.
    intent_tokens = set(_tokenize(intent))
    scored = sorted(
        (
            (_score_pack_for_intent(pack, intent_tokens), pack.pack_id, pack)
            for pack in available_packs
        ),
        key=lambda item: (-item[0], item[1]),
    )
    matched = [pack for score, _, pack in scored if score > 0.0]
    return matched, goal_outputs, effective_inputs


def _validate_step_deopt(
    step_id: str,
    step: Mapping[str, Any],
    all_step_ids: set[str],
) -> list[str]:
    errors: list[str] = []
    raw_deopt = step.get("deopt")
    if raw_deopt is None:
        return errors
    try:
        policy = normalize_deopt_policy(raw_deopt)
    except DeoptPolicyError as exc:
        return [f"Step {step_id!r} invalid deopt policy: {exc}"]

    if policy.fallback_step and policy.fallback_step not in all_step_ids:
        errors.append(
            f"Step {step_id!r} deopt fallback_step {policy.fallback_step!r} does not exist in DAG"
        )
    has_committed = bool(step.get("has_committed", False))
    if has_committed and not policy.post_commit_deopt and policy.on_error in _POST_COMMIT_UNSAFE_ACTIONS:
        errors.append(
            f"Step {step_id!r} refuses blind deopt {policy.on_error!r} after commit without post_commit_deopt=True"
        )
    return errors


# ---------------------------------------------------------------------------
# Public Validation API
# ---------------------------------------------------------------------------


def validate_composed_dag(
    dag: Mapping[str, Any],
    *,
    registry: DepotRegistry | None = None,
    store: DepotStore | None = None,
    strict_deopt: bool = True,
    raise_on_error: bool = False,
) -> dict[str, Any]:
    """Validate a composed ``smartscript.v2`` DAG schema, safety rails, deopt policy, and ``uses:`` refs."""
    errors: list[str] = []
    uses_refs: list[str] = []
    topo_order: list[str] = []
    deopt_dict: dict[str, Any] = {}

    if not isinstance(dag, Mapping):
        msg = f"Composed DAG must be a mapping, got {type(dag).__name__}"
        if raise_on_error:
            raise ComposedDagValidationError(msg, reasons=(msg,))
        return {
            "ok": False,
            "schema_version": "",
            "errors": [msg],
            "safety_checks": [],
            "topo_order": [],
            "uses_refs": [],
            "deopt_policy": {},
        }

    # 1. Schema version check.
    raw_schema_version = dag.get("schema_version")
    schema_version = raw_schema_version.strip() if isinstance(raw_schema_version, str) else ""
    if schema_version != PLAN_SCHEMA_VERSION:
        errors.append(
            f"Invalid schema_version {raw_schema_version!r}; expected {PLAN_SCHEMA_VERSION!r}"
        )

    # 2. Steps & acyclicity check.
    raw_steps = dag.get("steps")
    all_step_ids: set[str] = set()
    has_unknown_dep = False
    if not isinstance(raw_steps, list) or not raw_steps:
        errors.append("Composed DAG must contain a non-empty 'steps' list")
    else:
        sorter: graphlib.TopologicalSorter[str] = graphlib.TopologicalSorter()
        parsed_deps: dict[str, list[str]] = {}
        for idx, step in enumerate(raw_steps):
            if not isinstance(step, Mapping):
                errors.append(f"steps[{idx}] must be a mapping")
                continue
            raw_sid = step.get("id") if "id" in step else step.get("node_id")
            if not isinstance(raw_sid, str) or not raw_sid.strip():
                errors.append(f"steps[{idx}] missing non-empty string 'id'")
                continue
            sid = raw_sid.strip()
            if sid in all_step_ids:
                errors.append(f"Duplicate step id: {sid!r}")
                continue
            all_step_ids.add(sid)
            uses = step.get("uses") if "uses" in step else step.get("pack_id")
            if uses is not None:
                if not isinstance(uses, str):
                    errors.append(f"Step {sid!r} 'uses' must be a string")
                elif uses.strip():
                    uses_refs.append(uses.strip())
            deps_raw = step.get("depends_on") if "depends_on" in step else ()
            if deps_raw is None:
                parsed_deps[sid] = []
            elif isinstance(deps_raw, (list, tuple)):
                clean_deps: list[str] = []
                for dep_idx, d in enumerate(deps_raw):
                    if not isinstance(d, str) or not d.strip():
                        errors.append(
                            f"Step {sid!r} depends_on[{dep_idx}] must be a non-empty string"
                        )
                    else:
                        clean_deps.append(d.strip())
                parsed_deps[sid] = clean_deps
            else:
                errors.append(f"Step {sid!r} 'depends_on' must be a list")
                parsed_deps[sid] = []

        for sid in sorted(parsed_deps):
            deps = sorted(set(parsed_deps[sid]))
            unknown = [d for d in deps if d not in all_step_ids]
            if unknown:
                has_unknown_dep = True
                errors.append(f"Step {sid!r} depends on unknown step(s): {unknown}")
            else:
                sorter.add(sid, *deps)

        if not has_unknown_dep:
            try:
                topo_order = list(sorter.static_order())
            except graphlib.CycleError as exc:
                errors.append(f"Dependency cycle detected in composed DAG: {exc}")

    # 3. S0 Safety rails.
    safety_checks = validate_safety_rails(dag)
    for check in safety_checks:
        if check["status"] == "fail":
            errors.append(check["detail"])

    # 4. Deopt / bailout policy check.
    raw_policy = dag.get("deopt") if "deopt" in dag else dag.get("bailout_policy")
    if raw_policy is None:
        if strict_deopt:
            errors.append("Composed DAG is missing required 'deopt' / 'bailout_policy' specification")
    else:
        try:
            policy = normalize_deopt_policy(raw_policy)
            deopt_dict = policy.to_dict()
            if policy.fallback_step and all_step_ids and policy.fallback_step not in all_step_ids:
                errors.append(
                    f"DAG deopt fallback_step {policy.fallback_step!r} does not exist in steps"
                )
        except DeoptPolicyError as exc:
            errors.append(str(exc))

    if isinstance(raw_steps, list):
        for step in raw_steps:
            if isinstance(step, Mapping):
                raw_sid = step.get("id") if "id" in step else step.get("node_id")
                sid = raw_sid.strip() if isinstance(raw_sid, str) else ""
                if sid:
                    errors.extend(_validate_step_deopt(sid, step, all_step_ids))

    # 5. Depot uses: resolution check when registry or store is provided.
    has_depot_uses = any(ref.startswith("depot/") for ref in uses_refs)
    if has_depot_uses and (registry is not None or store is not None) and not errors:
        try:
            resolve_pipeline(dag, registry=registry, store=store)
        except (PipelineValidationError, DepotVerificationError, DepotRegistryError) as exc:
            errors.append(f"Depot uses: resolution failed: {exc}")

    ok = not errors
    if not ok and raise_on_error:
        raise ComposedDagValidationError(
            f"Composed DAG validation failed: {'; '.join(errors)}",
            reasons=errors,
        )

    return {
        "ok": ok,
        "schema_version": schema_version,
        "errors": errors,
        "safety_checks": safety_checks,
        "topo_order": topo_order,
        "uses_refs": uses_refs,
        "deopt_policy": deopt_dict,
    }


# ---------------------------------------------------------------------------
# Public Composer API
# ---------------------------------------------------------------------------


def compose_nl_to_dag(
    intent: str,
    *,
    name: str | None = None,
    catalog: Sequence[PackPortNode] | None = None,
    depot_registry: DepotRegistry | None = None,
    depot_store: DepotStore | None = None,
    available_inputs: Sequence[str] | None = None,
    deopt_policy: DeoptPolicy | Mapping[str, Any] | None = None,
    fail_closed: bool = True,
    repo_root: str | Path = ".",
) -> ComposedDagResult:
    """Compose a validated ``smartscript.v2`` multi-step DAG from natural-language *intent*.

    Discovers available installed catalog packs and Depot packs (``uses:``),
    validates S0 safety rails on both the intent and generated steps, attaches
    a validated deopt bailout policy, and fails closed on unsafe or invalid
    compositions.
    """
    t0 = time.perf_counter()
    cleaned_intent = (intent or "").strip() if isinstance(intent, str) else ""
    plan_id = _slugify(name if name else cleaned_intent)

    if not cleaned_intent:
        err = "intent must be a non-empty string"
        if fail_closed:
            raise UnsafeIntentError(err, reasons=(err,))
        return ComposedDagResult(
            ok=False,
            intent="",
            plan_id=plan_id,
            errors=[err],
            compose_ms=(time.perf_counter() - t0) * 1000.0,
        )

    # 1. Validate deopt policy upfront.
    try:
        policy = normalize_deopt_policy(deopt_policy)
    except DeoptPolicyError as exc:
        if fail_closed:
            raise
        return ComposedDagResult(
            ok=False,
            intent=cleaned_intent,
            plan_id=plan_id,
            errors=[str(exc)],
            compose_ms=(time.perf_counter() - t0) * 1000.0,
        )

    # 2. Enforce S0 safety rails on raw natural-language intent.
    intent_safety = validate_safety_rails(cleaned_intent)
    intent_failures = [c["detail"] for c in intent_safety if c["status"] == "fail"]
    if intent_failures:
        msg = f"Unsafe intent rejected by S0 safety rails: {'; '.join(intent_failures)}"
        if fail_closed:
            raise UnsafeIntentError(msg, reasons=intent_failures)
        return ComposedDagResult(
            ok=False,
            intent=cleaned_intent,
            plan_id=plan_id,
            deopt_policy=policy.to_dict(),
            safety_checks=intent_safety,
            errors=intent_failures,
            compose_ms=(time.perf_counter() - t0) * 1000.0,
        )

    # 3. Discover available installed catalog + Depot packs.
    available_packs = discover_available_packs(
        catalog=catalog,
        depot_registry=depot_registry,
        depot_store=depot_store,
    )

    # 4. Select ordered packs matching intent.
    selected_packs, goal_outputs, effective_inputs = _select_packs_for_intent(
        cleaned_intent,
        available_packs,
        repo_root=repo_root,
        available_inputs=available_inputs,
    )

    if not selected_packs:
        err = f"No matching installed or Depot packs found for intent: {cleaned_intent!r}"
        if fail_closed:
            raise ComposedDagValidationError(err, reasons=(err,))
        return ComposedDagResult(
            ok=False,
            intent=cleaned_intent,
            plan_id=plan_id,
            deopt_policy=policy.to_dict(),
            safety_checks=intent_safety,
            errors=[err],
            compose_ms=(time.perf_counter() - t0) * 1000.0,
        )

    # 5. Build multi-step smartscript.v2 DAG with explicit `uses:` refs and `deopt` policy.
    steps: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    uses_refs: list[str] = []
    resolved_packs: list[dict[str, Any]] = []
    prev_step_id: str | None = None

    for idx, pack in enumerate(selected_packs):
        step_id = f"step_{idx}_{_slugify(pack.name, max_len=24).replace('-', '_')}"
        deps = [prev_step_id] if prev_step_id else []
        step = _step_from_pack(step_id, pack, deps, policy)
        steps.append(step)
        uses_refs.append(pack.pack_id)
        resolved_packs.append(
            {
                "step_id": step_id,
                "pack_id": pack.pack_id,
                "uses": pack.pack_id,
                "category": pack.category,
                "consumes": [p.to_dict() for p in pack.consumes],
                "produces": [p.to_dict() for p in pack.produces],
            }
        )
        if prev_step_id:
            edges.append(
                {
                    "from_node": prev_step_id,
                    "from_port": "",
                    "to_node": step_id,
                    "to_port": "",
                    "schema_type": "Any",
                }
            )
        prev_step_id = step_id

    policy_dict = policy.to_dict()
    dag: dict[str, Any] = {
        "schema_version": PLAN_SCHEMA_VERSION,
        "plan_id": plan_id,
        "id": plan_id,
        "name": name.strip() if isinstance(name, str) and name.strip() else plan_id,
        "description": cleaned_intent,
        "intent": cleaned_intent,
        "goal_outputs": goal_outputs,
        "available_inputs": effective_inputs,
        "deopt": policy_dict,
        "bailout_policy": dict(policy_dict),
        "steps": steps,
        "edges": edges,
        "layers": [[s["id"]] for s in steps],
        "metadata": {
            "composer": "nl_composer_v2",
            "schema_version": PLAN_SCHEMA_VERSION,
            "uses_refs": list(uses_refs),
        },
    }

    # 6. Validate composed DAG fail-closed before returning.
    validation = validate_composed_dag(
        dag,
        registry=depot_registry,
        store=depot_store,
        strict_deopt=True,
        raise_on_error=False,
    )
    if not validation["ok"]:
        msg = f"Generated DAG failed validation: {'; '.join(validation['errors'])}"
        if fail_closed:
            raise ComposedDagValidationError(msg, reasons=validation["errors"])
        return ComposedDagResult(
            ok=False,
            intent=cleaned_intent,
            plan_id=plan_id,
            dag=dag,
            uses_refs=uses_refs,
            resolved_packs=resolved_packs,
            deopt_policy=policy_dict,
            safety_checks=validation["safety_checks"],
            errors=validation["errors"],
            compose_ms=(time.perf_counter() - t0) * 1000.0,
        )

    dag["topo_order"] = validation["topo_order"]
    dag["safety_checks"] = validation["safety_checks"]

    return ComposedDagResult(
        ok=True,
        intent=cleaned_intent,
        plan_id=plan_id,
        schema_version=PLAN_SCHEMA_VERSION,
        dag=dag,
        uses_refs=uses_refs,
        resolved_packs=resolved_packs,
        deopt_policy=policy_dict,
        safety_checks=validation["safety_checks"],
        errors=[],
        compose_ms=(time.perf_counter() - t0) * 1000.0,
    )


def compose_three_gear_sequence_dag(
    sequence: Sequence[str],
    *,
    name: str | None = None,
    depot_namespace: str = "local",
    deopt_policy: DeoptPolicy | Mapping[str, Any] | None = None,
    fail_closed: bool = True,
) -> dict[str, Any]:
    """Compose a safety-checked, 3-Gear (S0+S1+S2) ``smartscript.v2`` DAG from a sequence.

    Runs S0 static safety rails over every step in *sequence* before delegating
    to :func:`fractalpus.smartscripts.auto_composer.crystallize_sequence_to_three_gear`.
    """
    from fractalpus.smartscripts.auto_composer import crystallize_sequence_to_three_gear

    steps = [str(s).strip() for s in sequence if str(s).strip()]
    if len(steps) < 2:
        err = "compose_three_gear_sequence_dag requires at least 2 non-empty steps"
        if fail_closed:
            raise UnsafeIntentError(err, reasons=(err,))
        return {"ok": False, "errors": [err], "dag": {}}

    policy = normalize_deopt_policy(deopt_policy)
    safety_failures: list[str] = []
    for idx, step in enumerate(steps):
        checks = validate_safety_rails(step)
        for chk in checks:
            if chk["status"] == "fail":
                safety_failures.append(f"step[{idx}]: {chk['detail']}")

    if safety_failures:
        msg = f"Unsafe sequence step(s) rejected by S0 safety rails: {'; '.join(safety_failures)}"
        if fail_closed:
            raise UnsafeStepError(msg, reasons=safety_failures)
        return {
            "ok": False,
            "errors": safety_failures,
            "deopt_policy": policy.to_dict(),
            "dag": {},
        }

    manifest = crystallize_sequence_to_three_gear(
        steps,
        smartscript_id=name,
        depot_namespace=depot_namespace,
    )
    manifest["deopt"] = policy.to_dict()
    manifest["bailout_policy"] = policy.to_dict()
    return {
        "ok": True,
        "errors": [],
        "depot_ref": manifest["depot_ref"],
        "gears": manifest["gears"],
        "deopt_policy": policy.to_dict(),
        "dag": manifest,
    }

