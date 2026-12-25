"""Pure-stdlib Trace-Mined & Declarative Workflow-to-Hybrid-SmartScript Compiler.

Compiles recurring operational workflows from BOTH:
1. ``.ops/`` cognitive & command JSONL traces (recurring-sequence mining,
   parameter extraction, deduplication, and automatic ``SubPlaybookAnchor``
   factoring), AND
2. Declarative workflow specs (JSON and a lightweight pure-stdlib YAML subset)

into executable, validated ``smartscript.v2`` Hybrid DAG SmartScripts
integrating directly with :mod:`fractalpus.smartscripts.dag`,
:mod:`fractalpus.smartscripts.subplaybook`, and
:mod:`fractalpus.smartscripts.trajectory_cerebellum`.

Zero external pip dependencies. Zero hardcoded Jev model slugs or pricing
literals (imported from :mod:`fractalpus.budget.ledger` SSOT). Zero invented
concurrency caps.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.smartscripts.dag import (
    PLAN_SCHEMA_VERSION,
    DagNode,
    DagPlan,
    canonical_json_dumps,
    compile_dag,
    resolve_escalate_s2_route,
)
from fractalpus.smartscripts.trajectory_cerebellum import SubPlaybookAnchor

__all__ = [
    "CompiledWorkflowResult",
    "SpecParseError",
    "TierBBlockedStepError",
    "WorkflowCompilerError",
    "compile_workflow_from_traces",
    "compile_workflow_spec",
    "evaluate_semantic_drift",
    "is_tier_b_blocked_step",
    "load_workflow_spec",
    "parse_simple_yaml",
    "redact_sensitive_data",
    "redact_sensitive_text",
]


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class WorkflowCompilerError(ValueError):
    """Base error for workflow-to-SmartScript compilation failures."""


class TierBBlockedStepError(WorkflowCompilerError):
    """Raised when a Tier-B destructive/auth/payment/credential step is blocked."""

    def __init__(self, step_label: str, reason: str) -> None:
        self.step_label = step_label
        self.reason = reason
        super().__init__(
            f"Tier-B fail-closed block on step '{step_label}': {reason}"
        )


class SpecParseError(WorkflowCompilerError):
    """Raised when a declarative JSON or YAML workflow spec cannot be parsed."""


# ---------------------------------------------------------------------------
# Safety Gate: Tier-B Fail-Closed Policy & Secret/PII Redaction
# ---------------------------------------------------------------------------

_TIER_B_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "destructive_filesystem_or_git",
        re.compile(
            r"(?i)(?:^|\s|;|&|\|)(?:"
            r"rm\s+-[a-z]*r[a-z]*f|rm\s+-[a-z]*f[a-z]*r|"
            r"del\s+/[sq]|rmdir\s+/s|remove-item\b[^\n]*-recurse[^\n]*-force|"
            r"mkfs\b|format\s+[a-z]:|dd\s+if=|shred\b|"
            r"git\s+push\b[^\n]*(?:--force|-f\b)|git\s+reset\s+--hard|"
            r"drop\s+(?:table|database|schema)\b|truncate\s+table\b|"
            r"shutdown\b|reboot\b)"
        ),
    ),
    (
        "auth_or_credential_mutation",
        re.compile(
            r"(?i)(?:\b(?:gh|aws|gcloud|az|npm|docker|kubectl)\s+(?:auth|login|configure)\b|"
            r"\b(?:passwd|chpasswd|ssh-keygen|ssh-copy-id|kinit|vault\s+login)\b|"
            r"\b(?:credential|oauth|mfa|2fa|totp|seed[_-]?phrase|private[_-]?key)\b)"
        ),
    ),
    (
        "payment_or_billing_action",
        re.compile(
            r"(?i)\b(?:stripe|paypal|braintree|checkout|payment|billing|"
            r"charge[_-]?card|credit[_-]?card|wire[_-]?transfer|purchase|refund[_-]?payment)\b"
        ),
    ),
)

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Key=Value style env/CLI secrets
    (
        re.compile(
            r"(?i)\b([A-Z0-9_]*(?:API_KEY|SECRET|TOKEN|PASSWORD|PASSWD|AUTH_KEY|PRIVATE_KEY)[A-Z0-9_]*)\s*([=:])\s*(['\"]?)([^\s'\"`;&|]+)\3"
        ),
        r"\1\2[REDACTED]",
    ),
    # Bearer tokens
    (
        re.compile(r"(?i)\b(Bearer)\s+[A-Za-z0-9._~+/=-]{8,}"),
        r"\1 [REDACTED]",
    ),
    # Known provider token prefixes
    (
        re.compile(r"\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{20,})\b"),
        "[REDACTED_TOKEN]",
    ),
    # Machine-local home paths (Windows & POSIX)
    (
        re.compile(r"(?i)[A-Za-z]:[/\\]Users[/\\][^/\\\s'\"`]+"),
        "<USER_HOME>",
    ),
    (
        re.compile(r"/(?:Users|home)/[^/\s'\"`]+"),
        "<USER_HOME>",
    ),
)

_MUTATING_CMD_RE = re.compile(
    r"(?i)(?:^|\s)(?:git\s+(?:commit|merge|checkout|switch|apply|cherry-pick|tag|add)|"
    r"mv|cp|mkdir|touch|tee|sed\s+-i|chmod|chown|pip\s+install|npm\s+install|"
    r"python\b[^\n]*(?:write|migrate|apply|deploy|build))"
)

_SHA_LITERAL_RE = re.compile(r"\b[0-9a-f]{40}\b")
_PR_OR_ISSUE_NUM_RE = re.compile(r"(?<=#)\d+\b")


def is_tier_b_blocked_step(step: str | Mapping[str, Any]) -> tuple[bool, str]:
    """Return ``(True, reason)`` if ``step`` triggers Tier-B fail-closed policy."""
    if isinstance(step, Mapping):
        if str(step.get("tier", "")).strip().upper() == "B" or bool(step.get("tier_b")):
            return True, "explicit_tier_b_annotation"
        parts: list[str] = []
        for key in ("command", "cmd", "ref", "callable", "description", "name", "id"):
            val = step.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val)
            elif isinstance(val, Sequence) and not isinstance(val, (str, bytes)):
                parts.append(" ".join(str(x) for x in val))
        argv = step.get("argv")
        if isinstance(argv, Sequence) and not isinstance(argv, (str, bytes)):
            parts.append(" ".join(str(x) for x in argv))
        text = " ".join(parts)
    else:
        text = str(step)

    for reason, pattern in _TIER_B_RULES:
        if pattern.search(text):
            return True, reason
    return False, ""


def redact_sensitive_text(text: str) -> str:
    """Strip secrets, tokens, and machine-local user home paths from ``text``."""
    out = str(text)
    for pattern, replacement in _SECRET_PATTERNS:
        out = pattern.sub(replacement, out)
    return out


def redact_sensitive_data(obj: Any) -> Any:
    """Recursively redact secrets/tokens/PII from nested JSON-compatible data."""
    if isinstance(obj, str):
        return redact_sensitive_text(obj)
    if isinstance(obj, Mapping):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            key_str = str(k)
            if re.search(r"(?i)(?:api_key|secret|token|password|passwd|private_key)", key_str):
                cleaned[key_str] = "[REDACTED]"
            else:
                cleaned[key_str] = redact_sensitive_data(v)
        return cleaned
    if isinstance(obj, list):
        return [redact_sensitive_data(item) for item in obj]
    if isinstance(obj, tuple):
        return [redact_sensitive_data(item) for item in obj]
    return obj


# ---------------------------------------------------------------------------
# Pure-Stdlib Lightweight YAML Subset Parser
# ---------------------------------------------------------------------------


def _strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx].rstrip()
    return line.rstrip()


def _parse_yaml_scalar(raw: str) -> Any:
    val = raw.strip()
    if not val or val in {"null", "Null", "NULL", "~"}:
        return None
    if val in {"true", "True", "TRUE"}:
        return True
    if val in {"false", "False", "FALSE"}:
        return False
    if (val.startswith('"') and val.endswith('"')) or (
        val.startswith("'") and val.endswith("'")
    ):
        if val.startswith('"'):
            try:
                return json.loads(val)
            except json.JSONDecodeError:
                return val[1:-1]
        return val[1:-1].replace("''", "'")
    if (val.startswith("[") and val.endswith("]")) or (
        val.startswith("{") and val.endswith("}")
    ):
        try:
            return json.loads(val)
        except json.JSONDecodeError:
            # Simple unquoted inline list: [a, b, c]
            if val.startswith("[") and val.endswith("]"):
                inner = val[1:-1].strip()
                if not inner:
                    return []
                return [_parse_yaml_scalar(part) for part in inner.split(",")]
            raise SpecParseError(f"Unsupported inline YAML expression: {val!r}")
    if re.fullmatch(r"[+-]?\d+", val):
        return int(val)
    if re.fullmatch(r"[+-]?(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?", val):
        return float(val)
    return val


def _split_yaml_key_value(content: str) -> tuple[str, str] | None:
    in_single = False
    in_double = False
    for idx, ch in enumerate(content):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == ":" and not in_single and not in_double:
            if idx + 1 == len(content) or content[idx + 1].isspace():
                key = content[:idx].strip().strip('"').strip("'")
                rest = content[idx + 1 :].strip()
                return key, rest
    return None


def parse_simple_yaml(text: str) -> Any:
    """Parse a clean pure-stdlib subset of YAML (mappings, lists, scalars, comments)."""
    tokens: list[tuple[int, str]] = []
    for raw_line in text.splitlines():
        if "\t" in raw_line[: len(raw_line) - len(raw_line.lstrip(" \t"))]:
            raise SpecParseError("Tabs are not allowed for YAML indentation")
        cleaned = _strip_yaml_comment(raw_line)
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        tokens.append((indent, cleaned.lstrip(" ")))

    if not tokens:
        return {}

    def _parse_block(index: int, min_indent: int) -> tuple[Any, int]:
        indent, content = tokens[index]
        if indent < min_indent:
            return None, index
        if content == "-" or content.startswith("- "):
            return _parse_list(index, indent)
        return _parse_mapping(index, indent)

    def _parse_list(index: int, base_indent: int) -> tuple[list[Any], int]:
        items: list[Any] = []
        n = len(tokens)
        while index < n:
            indent, content = tokens[index]
            if indent < base_indent:
                break
            if indent > base_indent or not (content == "-" or content.startswith("- ")):
                break
            after_dash = content[1:].strip() if content.startswith("-") else ""
            index += 1
            if not after_dash:
                if index < n and tokens[index][0] > base_indent:
                    child, index = _parse_block(index, base_indent + 1)
                    items.append(child)
                else:
                    items.append(None)
                continue

            kv = _split_yaml_key_value(after_dash)
            if kv is not None:
                k, v_str = kv
                entry: dict[str, Any] = {}
                item_indent = base_indent + 2
                if v_str:
                    entry[k] = _parse_yaml_scalar(v_str)
                elif index < n and tokens[index][0] > item_indent:
                    child, index = _parse_block(index, item_indent + 1)
                    entry[k] = child
                else:
                    entry[k] = None
                while index < n and tokens[index][0] >= item_indent:
                    sub_indent, sub_content = tokens[index]
                    if sub_indent != item_indent:
                        break
                    sub_kv = _split_yaml_key_value(sub_content)
                    if sub_kv is None:
                        break
                    sk, sv_str = sub_kv
                    index += 1
                    if sv_str:
                        entry[sk] = _parse_yaml_scalar(sv_str)
                    elif index < n and tokens[index][0] > sub_indent:
                        child, index = _parse_block(index, sub_indent + 1)
                        entry[sk] = child
                    else:
                        entry[sk] = None
                items.append(entry)
            else:
                items.append(_parse_yaml_scalar(after_dash))
        return items, index

    def _parse_mapping(index: int, base_indent: int) -> tuple[dict[str, Any], int]:
        mapping: dict[str, Any] = {}
        n = len(tokens)
        while index < n:
            indent, content = tokens[index]
            if indent < base_indent:
                break
            if indent > base_indent:
                raise SpecParseError(f"Unexpected YAML indentation near: {content!r}")
            kv = _split_yaml_key_value(content)
            if kv is None:
                raise SpecParseError(f"Expected 'key: value' mapping entry, got: {content!r}")
            key, val_str = kv
            index += 1
            if val_str:
                mapping[key] = _parse_yaml_scalar(val_str)
            elif index < n and tokens[index][0] > base_indent:
                child, index = _parse_block(index, base_indent + 1)
                mapping[key] = child
            else:
                mapping[key] = None
        return mapping, index

    parsed, next_idx = _parse_block(0, tokens[0][0])
    if next_idx < len(tokens):
        raise SpecParseError(f"Trailing unparsed YAML near: {tokens[next_idx][1]!r}")
    return parsed


def load_workflow_spec(
    source: str | Path,
    *,
    fmt: str | None = None,
) -> dict[str, Any]:
    """Load a declarative workflow spec from a JSON or YAML file path or raw text."""
    path: Path | None = None
    if isinstance(source, Path) or (
        isinstance(source, str) and "\n" not in source and Path(source).is_file()
    ):
        path = Path(source)
        raw_text = path.read_text(encoding="utf-8")
        inferred = path.suffix.lower().lstrip(".")
    else:
        raw_text = str(source)
        inferred = ""

    resolved_fmt = (fmt or inferred or "").strip().lower()
    if resolved_fmt == "json" or (not resolved_fmt and raw_text.lstrip().startswith("{")):
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise SpecParseError(f"Invalid JSON workflow spec: {exc}") from exc
    else:
        data = parse_simple_yaml(raw_text)

    if not isinstance(data, Mapping):
        raise SpecParseError(
            f"Workflow spec root must be a mapping, got {type(data).__name__}"
        )
    return dict(data)


# ---------------------------------------------------------------------------
# Compiled Workflow Result
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CompiledWorkflowResult:
    """Result of compiling traces or a declarative spec into ``smartscript.v2``."""

    plan: DagPlan
    sub_playbooks: dict[str, DagPlan] = field(default_factory=dict)
    sub_playbook_anchors: tuple[SubPlaybookAnchor, ...] = ()
    tier_b_blocked: tuple[dict[str, Any], ...] = ()
    stats: dict[str, Any] = field(default_factory=dict)

    @property
    def canonical_hash(self) -> str:
        return self.plan.canonical_hash()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": PLAN_SCHEMA_VERSION,
            "plan": self.plan.to_dict(),
            "canonical_hash": self.canonical_hash,
            "sub_playbooks": {
                k: v.to_dict() for k, v in sorted(self.sub_playbooks.items())
            },
            "sub_playbook_anchors": [
                {
                    "target_playbook_id": a.target_playbook_id,
                    "target_version": a.target_version,
                    "target_sha256": a.target_sha256,
                    "input_bindings": dict(a.input_bindings),
                    "output_namespace": a.output_namespace,
                }
                for a in self.sub_playbook_anchors
            ],
            "tier_b_blocked": [dict(item) for item in self.tier_b_blocked],
            "stats": dict(self.stats),
        }

    def to_json(self, *, indent: int | None = None) -> str:
        if indent is None:
            return canonical_json_dumps(self.to_dict())
        return json.dumps(self.to_dict(), sort_keys=True, indent=indent, ensure_ascii=True)


# ---------------------------------------------------------------------------
# Node Builders (Det + Rollback Guards, Jev S1 Drift, Escalate S2)
# ---------------------------------------------------------------------------


def _slugify(raw: str, fallback: str = "workflow") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "_", raw.strip()).strip("_")
    return cleaned or fallback


def _is_mutating_command(command: str, explicit_mutating: bool | None = None) -> bool:
    if explicit_mutating is not None:
        return bool(explicit_mutating)
    return bool(_MUTATING_CMD_RE.search(command))


def _build_det_spec(
    *,
    command: str,
    argv: Sequence[str] | None = None,
    idempotent: bool | None = None,
    mutating: bool | None = None,
    rollback_cmd: str | None = None,
    rollback_strategy: str | None = None,
    pre_flight_checkpoint: str | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    safe_cmd = redact_sensitive_text(command)
    is_mut = _is_mutating_command(safe_cmd, mutating)
    spec: dict[str, Any] = {
        "command": safe_cmd,
        "effect_class": "mutating" if is_mut else "pure",
        "idempotent": (not is_mut) if idempotent is None else bool(idempotent),
        "cost_usd": 0.0,
    }
    if argv:
        spec["argv"] = [redact_sensitive_text(str(tok)) for tok in argv]
    if is_mut or rollback_cmd or rollback_strategy or pre_flight_checkpoint:
        spec["rollback_guard"] = {
            "rollback_cmd": redact_sensitive_text(rollback_cmd) if rollback_cmd else None,
            "rollback_strategy": rollback_strategy or ("command" if rollback_cmd else "checkpoint_restore"),
            "pre_flight_checkpoint": pre_flight_checkpoint or "git_status_and_stash_snapshot",
        }
    if extra:
        for k, v in extra.items():
            if k not in spec:
                spec[k] = redact_sensitive_data(v)
    return spec


def _build_jev_drift_nodes(
    *,
    prefix: str,
    depends_on: tuple[str, ...],
    drift_prompt: str,
    escalate_tier: str = "peer_sniper",
) -> tuple[DagNode, DagNode]:
    """Emit G9-compliant ``jev_s1`` drift-check + ``escalate_s2`` nodes."""
    jev_id = f"{prefix}_drift_check"
    esc_id = f"{prefix}_escalate_s2"
    route = resolve_escalate_s2_route(tier=escalate_tier)

    jev_node = DagNode(
        id=jev_id,
        kind="jev_s1",
        depends_on=depends_on,
        spec={
            "wire_type": "choice",
            "trigger": "on_drift_or_failure",
            "model": HOSTED_JEV_MODEL_ID,
            "endpoint": HOSTED_JEV_ENDPOINT,
            "pricing_basis": HOSTED_JEV_PRICING_BASIS,
            "choices": ["proceed", "escalate", "hold", "revise"],
            "prompt": redact_sensitive_text(drift_prompt),
            "unkeyed_fallback": "deterministic_escalate_on_error",
        },
    )
    esc_node = DagNode(
        id=esc_id,
        kind="escalate_s2",
        depends_on=(jev_id,),
        spec={
            "tier": escalate_tier,
            "ordering": "size_before_cost",
            "trigger": "on_unrecoverable_semantic_drift",
            "resolved_route": {
                "status": route.get("status"),
                "selected_gear": route.get("selected_gear"),
                "selected_candidate": route.get("selected_candidate"),
            },
        },
    )
    return jev_node, esc_node


# ---------------------------------------------------------------------------
# Declarative Spec Compiler
# ---------------------------------------------------------------------------


def compile_workflow_spec(
    spec: Mapping[str, Any],
    *,
    name: str | None = None,
    strict_tier_b: bool = True,
) -> CompiledWorkflowResult:
    """Compile a declarative workflow mapping (from JSON/YAML) into ``smartscript.v2``."""
    plan_id = _slugify(str(name or spec.get("name") or spec.get("plan_id") or "compiled_workflow"))
    raw_steps = spec.get("steps")
    if not isinstance(raw_steps, Sequence) or isinstance(raw_steps, (str, bytes)) or not raw_steps:
        raise WorkflowCompilerError("Workflow spec must define a non-empty 'steps' list")

    # Optional reusable sub-workflows declared in the spec.
    sub_playbooks: dict[str, DagPlan] = {}
    anchors: list[SubPlaybookAnchor] = []
    anchor_refs: dict[str, str] = {}

    raw_subs = spec.get("sub_workflows") or spec.get("subplaybooks") or {}
    if isinstance(raw_subs, Mapping):
        for sub_name, sub_body in sorted(raw_subs.items()):
            if not isinstance(sub_body, Mapping):
                continue
            sub_result = compile_workflow_spec(
                sub_body,
                name=f"{plan_id}_sub_{_slugify(str(sub_name))}",
                strict_tier_b=strict_tier_b,
            )
            sub_sha = sub_result.canonical_hash
            sub_playbooks[str(sub_name)] = sub_result.plan
            anchors.append(
                SubPlaybookAnchor(
                    target_playbook_id=sub_result.plan.plan_id,
                    target_version=1,
                    target_sha256=sub_sha,
                    output_namespace=_slugify(str(sub_name)),
                )
            )
            anchor_refs[str(sub_name)] = f"{sub_result.plan.plan_id}@{sub_sha}"

    nodes: list[DagNode] = []
    tier_b_blocked: list[dict[str, Any]] = []
    prev_id: str | None = None

    for idx, raw_step in enumerate(raw_steps):
        if not isinstance(raw_step, Mapping):
            raise WorkflowCompilerError(f"Step at index {idx} must be a mapping")
        step_id = _slugify(str(raw_step.get("id") or f"step_{idx + 1}"))
        kind = str(raw_step.get("kind") or raw_step.get("type") or "det").strip().lower()

        blocked, reason = is_tier_b_blocked_step(raw_step)
        if blocked:
            record = {"step_id": step_id, "reason": reason}
            tier_b_blocked.append(record)
            if strict_tier_b:
                raise TierBBlockedStepError(step_id, reason)
            continue

        raw_deps = raw_step.get("depends_on")
        if isinstance(raw_deps, Sequence) and not isinstance(raw_deps, (str, bytes)):
            deps = tuple(_slugify(str(d)) for d in raw_deps)
        else:
            deps = (prev_id,) if prev_id is not None else ()

        if kind in {"det", "command", "shell", "cli", "check"}:
            cmd = str(raw_step.get("command") or raw_step.get("cmd") or raw_step.get("ref") or "")
            if not cmd.strip():
                raise WorkflowCompilerError(f"det step '{step_id}' requires 'command'")
            argv = raw_step.get("argv")
            det_spec = _build_det_spec(
                command=cmd,
                argv=argv if isinstance(argv, Sequence) and not isinstance(argv, (str, bytes)) else None,
                idempotent=raw_step.get("idempotent"),
                mutating=raw_step.get("mutating"),
                rollback_cmd=raw_step.get("rollback_cmd"),
                rollback_strategy=raw_step.get("rollback_strategy"),
                pre_flight_checkpoint=raw_step.get("pre_flight_checkpoint"),
            )
            nodes.append(DagNode(id=step_id, kind="det", depends_on=deps, spec=det_spec))
            prev_id = step_id

            if raw_step.get("drift_check") or raw_step.get("semantic_drift"):
                prompt = str(
                    raw_step.get("drift_prompt")
                    or f"Verify whether step '{step_id}' output drifted from expected contract."
                )
                jev_node, esc_node = _build_jev_drift_nodes(
                    prefix=step_id,
                    depends_on=(step_id,),
                    drift_prompt=prompt,
                )
                nodes.extend([jev_node, esc_node])
                prev_id = esc_node.id

        elif kind in {"call", "subplaybook", "sub_workflow"}:
            ref = str(raw_step.get("ref") or "")
            sub_key = str(raw_step.get("sub_workflow") or raw_step.get("target") or "")
            if not ref and sub_key in anchor_refs:
                ref = anchor_refs[sub_key]
            nodes.append(
                DagNode(
                    id=step_id,
                    kind="call",
                    depends_on=deps,
                    spec={
                        "ref": ref,
                        "input_bindings": redact_sensitive_data(raw_step.get("input_bindings", {})),
                    },
                )
            )
            prev_id = step_id

        elif kind in {"jev_s1", "drift_check", "semantic_drift"}:
            jev_spec = {
                "wire_type": str(raw_step.get("wire_type") or "choice"),
                "trigger": raw_step.get("trigger", "on_drift_or_failure"),
                "model": HOSTED_JEV_MODEL_ID,
                "endpoint": HOSTED_JEV_ENDPOINT,
                "pricing_basis": HOSTED_JEV_PRICING_BASIS,
                "prompt": redact_sensitive_text(
                    str(raw_step.get("prompt") or f"Evaluate semantic drift at '{step_id}'.")
                ),
            }
            # Preserve any forbidden timer keys so DagNode's G9 validator fails closed.
            for k in ("cron", "interval", "interval_s", "schedule", "timer", "sleep_s"):
                if k in raw_step:
                    jev_spec[k] = raw_step[k]
            nodes.append(DagNode(id=step_id, kind="jev_s1", depends_on=deps, spec=jev_spec))
            prev_id = step_id

        elif kind in {"escalate_s2", "escalate"}:
            tier = str(raw_step.get("tier") or "peer_sniper")
            route = resolve_escalate_s2_route(tier=tier)
            nodes.append(
                DagNode(
                    id=step_id,
                    kind="escalate_s2",
                    depends_on=deps,
                    spec={
                        "tier": tier,
                        "ordering": "size_before_cost",
                        "selected_gear": route.get("selected_gear"),
                        "selected_candidate": route.get("selected_candidate"),
                    },
                )
            )
            prev_id = step_id
        else:
            raise WorkflowCompilerError(f"Unsupported workflow step kind '{kind}' on '{step_id}'")

    # Workflow-level drift guard if requested
    if spec.get("drift_escalation") or spec.get("semantic_drift_guard"):
        if prev_id is not None and not any(n.kind == "jev_s1" for n in nodes):
            jev_node, esc_node = _build_jev_drift_nodes(
                prefix=plan_id,
                depends_on=(prev_id,),
                drift_prompt=str(
                    spec.get("drift_prompt")
                    or f"Evaluate semantic drift for compiled workflow '{plan_id}'."
                ),
            )
            nodes.extend([jev_node, esc_node])

    metadata = {
        "compiler": "fractalpus.smartscripts.workflow_compiler",
        "source_mode": "declarative_spec",
        "hosted_jev_model": HOSTED_JEV_MODEL_ID,
        "hosted_jev_endpoint": HOSTED_JEV_ENDPOINT,
        "hosted_jev_pricing_basis": HOSTED_JEV_PRICING_BASIS,
        "tier_b_blocked_count": len(tier_b_blocked),
        "sub_playbook_count": len(sub_playbooks),
    }
    plan = compile_dag(plan_id=plan_id, nodes=nodes, metadata=metadata)
    return CompiledWorkflowResult(
        plan=plan,
        sub_playbooks=sub_playbooks,
        sub_playbook_anchors=tuple(anchors),
        tier_b_blocked=tuple(tier_b_blocked),
        stats={
            "node_count": len(plan.nodes),
            "det_nodes": sum(1 for n in plan.nodes if n.kind == "det"),
            "jev_s1_nodes": sum(1 for n in plan.nodes if n.kind == "jev_s1"),
            "escalate_s2_nodes": sum(1 for n in plan.nodes if n.kind == "escalate_s2"),
            "call_nodes": sum(1 for n in plan.nodes if n.kind == "call"),
            "sub_playbooks_extracted": len(sub_playbooks),
            "tier_b_blocked": len(tier_b_blocked),
        },
    )


# ---------------------------------------------------------------------------
# Trace Mining Compiler (.ops/ JSONL Traces -> Hybrid DAG + SubPlaybookAnchors)
# ---------------------------------------------------------------------------


def _parameterize_command(command: str) -> tuple[str, dict[str, str]]:
    """Redact secrets/paths and extract volatile literals into ``{{param}}`` slots."""
    safe = redact_sensitive_text(command).strip()
    params: dict[str, str] = {}

    def _replace_sha(match: re.Match[str]) -> str:
        params.setdefault("commit_sha", match.group(0))
        return "{{commit_sha}}"

    safe = _SHA_LITERAL_RE.sub(_replace_sha, safe)
    return safe, params


def _load_trace_records(trace_path: str | Path) -> list[dict[str, Any]]:
    path = Path(trace_path)
    files: list[Path] = []
    if path.is_dir():
        files = sorted(p for p in path.rglob("*.jsonl") if p.is_file())
    elif path.is_file():
        files = [path]
    else:
        raise WorkflowCompilerError(f"Trace path does not exist: {trace_path}")

    records: list[dict[str, Any]] = []
    for fpath in files:
        for line_no, raw_line in enumerate(fpath.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                item = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise WorkflowCompilerError(
                    f"Malformed JSONL at {fpath.name}:{line_no}: {exc}"
                ) from exc
            if isinstance(item, Mapping):
                records.append(dict(item))
    return records


def _extract_command_from_record(rec: Mapping[str, Any]) -> str:
    for key in ("command", "cmd"):
        val = rec.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    argv = rec.get("argv")
    if isinstance(argv, Sequence) and not isinstance(argv, (str, bytes)) and argv:
        return " ".join(str(x) for x in argv)
    tool = rec.get("tool")
    if isinstance(tool, str) and tool.strip():
        return tool.strip()
    return ""


def _mine_frequent_subsequence(
    sessions: list[list[str]],
    *,
    min_occurrences: int,
    min_len: int = 2,
) -> tuple[str, ...] | None:
    """Find the highest-value recurring contiguous command sub-sequence."""
    counts: Counter[tuple[str, ...]] = Counter()
    for seq in sessions:
        if len(seq) < min_len:
            continue
        max_n = min(len(seq), 4)
        for n in range(min_len, max_n + 1):
            seen_in_session: set[tuple[str, ...]] = set()
            for start in range(0, len(seq) - n + 1):
                gram = tuple(seq[start : start + n])
                if len(set(gram)) == 1 and n > 1:
                    continue
                if gram not in seen_in_session:
                    counts[gram] += 1
                    seen_in_session.add(gram)

    candidates = [
        (gram, cnt) for gram, cnt in counts.items() if cnt >= min_occurrences
    ]
    if not candidates:
        return None
    # Prefer longer reusable sub-sequences, then higher frequency, then lexical order.
    candidates.sort(key=lambda item: (-len(item[0]), -item[1], item[0]))
    return candidates[0][0]


def compile_workflow_from_traces(
    trace_path: str | Path,
    *,
    name: str = "mined_workflow",
    min_occurrences: int = 2,
    strict_tier_b: bool = False,
    include_drift_guard: bool = True,
) -> CompiledWorkflowResult:
    """Mine ``.ops/`` JSONL traces into a validated ``smartscript.v2`` Hybrid DAG."""
    if min_occurrences < 1:
        raise WorkflowCompilerError(f"min_occurrences must be >= 1, got {min_occurrences!r}")

    plan_id = _slugify(name, fallback="mined_workflow")
    records = _load_trace_records(trace_path)
    if not records:
        raise WorkflowCompilerError(f"No trace records found in {trace_path}")

    # Group normalized, redacted, Tier-B-filtered commands by session.
    sessions_map: dict[str, list[dict[str, Any]]] = {}
    tier_b_blocked: list[dict[str, Any]] = []
    cmd_counts: Counter[str] = Counter()
    cmd_meta: dict[str, dict[str, Any]] = {}

    for idx, rec in enumerate(records):
        raw_cmd = _extract_command_from_record(rec)
        if not raw_cmd:
            continue
        exit_code = rec.get("exit_code", rec.get("returncode", 0))
        if isinstance(exit_code, int) and exit_code != 0:
            # Skip failed trace attempts when mining the happy-path deterministic DAG.
            continue

        blocked, reason = is_tier_b_blocked_step(raw_cmd)
        if blocked:
            tier_b_blocked.append(
                {"trace_index": idx, "reason": reason, "redacted_preview": redact_sensitive_text(raw_cmd)[:80]}
            )
            if strict_tier_b:
                raise TierBBlockedStepError(f"trace_{idx}", reason)
            continue

        template_cmd, params = _parameterize_command(raw_cmd)
        session_id = str(rec.get("session_id") or rec.get("trace_id") or rec.get("run_id") or "default")
        sessions_map.setdefault(session_id, []).append(
            {
                "command": template_cmd,
                "params": params,
                "rollback_cmd": rec.get("rollback_cmd"),
                "mutating": rec.get("mutating"),
            }
        )
        cmd_counts[template_cmd] += 1
        if template_cmd not in cmd_meta:
            cmd_meta[template_cmd] = {
                "rollback_cmd": rec.get("rollback_cmd"),
                "mutating": rec.get("mutating"),
                "params": params,
            }

    if not cmd_counts:
        raise WorkflowCompilerError("No eligible deterministic commands found after safety filtering")

    # Select commands meeting min_occurrences (or all unique commands if none repeat enough).
    session_cmd_lists = [
        [entry["command"] for entry in entries] for entries in sessions_map.values()
    ]
    representative_seq: list[str] = []
    seen_rep: set[str] = set()
    for seq in session_cmd_lists:
        for cmd in seq:
            if cmd_counts[cmd] >= min_occurrences and cmd not in seen_rep:
                representative_seq.append(cmd)
                seen_rep.add(cmd)
    if not representative_seq:
        for seq in session_cmd_lists:
            for cmd in seq:
                if cmd not in seen_rep:
                    representative_seq.append(cmd)
                    seen_rep.add(cmd)

    # Factor recurring multi-step sub-sequence into a reusable SubPlaybookAnchor.
    sub_playbooks: dict[str, DagPlan] = {}
    anchors: list[SubPlaybookAnchor] = []
    mined_sub = _mine_frequent_subsequence(session_cmd_lists, min_occurrences=min_occurrences)

    nodes: list[DagNode] = []
    prev_id: str | None = None

    if mined_sub is not None:
        sub_id = f"{plan_id}_sub_shared_seq"
        sub_nodes: list[DagNode] = []
        sub_prev: str | None = None
        for s_idx, sub_cmd in enumerate(mined_sub, start=1):
            meta = cmd_meta.get(sub_cmd, {})
            nid = f"sub_step_{s_idx}"
            sub_nodes.append(
                DagNode(
                    id=nid,
                    kind="det",
                    depends_on=(sub_prev,) if sub_prev else (),
                    spec=_build_det_spec(
                        command=sub_cmd,
                        mutating=meta.get("mutating"),
                        rollback_cmd=meta.get("rollback_cmd"),
                    ),
                )
            )
            sub_prev = nid
        sub_plan = compile_dag(
            plan_id=sub_id,
            nodes=sub_nodes,
            metadata={"extracted_from": plan_id, "occurrences": min_occurrences},
        )
        sub_sha = sub_plan.canonical_hash()
        sub_playbooks[sub_id] = sub_plan
        anchor = SubPlaybookAnchor(
            target_playbook_id=sub_id,
            target_version=1,
            target_sha256=sub_sha,
            output_namespace="shared_seq",
        )
        anchors.append(anchor)

        # Replace the first contiguous occurrence of mined_sub in representative_seq with a call node.
        sub_list = list(mined_sub)
        replaced = False
        i = 0
        step_counter = 0
        while i < len(representative_seq):
            if not replaced and representative_seq[i : i + len(sub_list)] == sub_list:
                step_counter += 1
                call_id = f"call_shared_seq_{step_counter}"
                nodes.append(
                    DagNode(
                        id=call_id,
                        kind="call",
                        depends_on=(prev_id,) if prev_id else (),
                        spec={
                            "ref": f"{sub_id}@{sub_sha}",
                            "anchor_playbook_id": sub_id,
                            "output_namespace": "shared_seq",
                        },
                    )
                )
                prev_id = call_id
                replaced = True
                i += len(sub_list)
                continue

            cmd = representative_seq[i]
            step_counter += 1
            nid = f"step_{step_counter}"
            meta = cmd_meta.get(cmd, {})
            nodes.append(
                DagNode(
                    id=nid,
                    kind="det",
                    depends_on=(prev_id,) if prev_id else (),
                    spec=_build_det_spec(
                        command=cmd,
                        mutating=meta.get("mutating"),
                        rollback_cmd=meta.get("rollback_cmd"),
                    ),
                )
            )
            prev_id = nid
            i += 1
    else:
        for idx, cmd in enumerate(representative_seq, start=1):
            nid = f"step_{idx}"
            meta = cmd_meta.get(cmd, {})
            nodes.append(
                DagNode(
                    id=nid,
                    kind="det",
                    depends_on=(prev_id,) if prev_id else (),
                    spec=_build_det_spec(
                        command=cmd,
                        mutating=meta.get("mutating"),
                        rollback_cmd=meta.get("rollback_cmd"),
                    ),
                )
            )
            prev_id = nid

    if include_drift_guard and prev_id is not None:
        jev_node, esc_node = _build_jev_drift_nodes(
            prefix=plan_id,
            depends_on=(prev_id,),
            drift_prompt=f"Check semantic drift after executing mined workflow '{plan_id}'.",
        )
        nodes.extend([jev_node, esc_node])

    metadata = {
        "compiler": "fractalpus.smartscripts.workflow_compiler",
        "source_mode": "trace_mined",
        "trace_records_scanned": len(records),
        "sessions_scanned": len(sessions_map),
        "min_occurrences": min_occurrences,
        "hosted_jev_model": HOSTED_JEV_MODEL_ID,
        "hosted_jev_endpoint": HOSTED_JEV_ENDPOINT,
        "hosted_jev_pricing_basis": HOSTED_JEV_PRICING_BASIS,
        "tier_b_blocked_count": len(tier_b_blocked),
        "sub_playbook_count": len(sub_playbooks),
    }
    plan = compile_dag(plan_id=plan_id, nodes=nodes, metadata=metadata)
    return CompiledWorkflowResult(
        plan=plan,
        sub_playbooks=sub_playbooks,
        sub_playbook_anchors=tuple(anchors),
        tier_b_blocked=tuple(tier_b_blocked),
        stats={
            "trace_records_scanned": len(records),
            "sessions_scanned": len(sessions_map),
            "node_count": len(plan.nodes),
            "det_nodes": sum(1 for n in plan.nodes if n.kind == "det"),
            "jev_s1_nodes": sum(1 for n in plan.nodes if n.kind == "jev_s1"),
            "escalate_s2_nodes": sum(1 for n in plan.nodes if n.kind == "escalate_s2"),
            "call_nodes": sum(1 for n in plan.nodes if n.kind == "call"),
            "sub_playbooks_extracted": len(sub_playbooks),
            "tier_b_blocked": len(tier_b_blocked),
        },
    )


# ---------------------------------------------------------------------------
# Semantic Drift Evaluation (Keyed Hosted Jev vs. Unkeyed Deterministic Fallback)
# ---------------------------------------------------------------------------


def evaluate_semantic_drift(
    *,
    expected_summary: str,
    observed_summary: str,
    live: bool = False,
) -> dict[str, Any]:
    """Evaluate semantic drift with clean deterministic fallback when ``JEV_API_KEY=''``."""
    safe_expected = redact_sensitive_text(expected_summary)
    safe_observed = redact_sensitive_text(observed_summary)
    api_key = os.environ.get("JEV_API_KEY", "").strip()

    if not api_key or not live:
        drifted = safe_expected.strip() != safe_observed.strip()
        estimated_in = max(1, (len(safe_expected) + len(safe_observed)) // 4)
        return {
            "status": "deterministic_fallback" if not api_key else "dry_run",
            "hosted_jev_called": False,
            "model": HOSTED_JEV_MODEL_ID,
            "endpoint": HOSTED_JEV_ENDPOINT,
            "pricing_basis": HOSTED_JEV_PRICING_BASIS,
            "estimated_cost_usd": 0.0 if not api_key else estimate_hosted_jev_cost_usd(estimated_in, 0),
            "verdict": "escalate" if drifted else "proceed",
            "drifted": drifted,
        }

    # Live hosted jev-1.16.0 call via canonical fractalpus.jev_adapter
    from fractalpus import jev_adapter

    decision = jev_adapter.ask_pack(
        {"expected": safe_expected, "observed": safe_observed},
        [
            {
                "id": "drift_verdict",
                "type": "choice",
                "choices": ["proceed", "escalate", "hold", "revise"],
                "instructions": "Did the observed workflow output semantically drift from expected?",
            }
        ],
        model=HOSTED_JEV_MODEL_ID,
        caller_scope="fractalpus.smartscripts.workflow_compiler.drift",
    )
    verdict = str(getattr(decision, "status", "escalate"))
    in_tok = getattr(decision, "input_tokens", None)
    out_tok = getattr(decision, "output_tokens", 0)
    return {
        "status": "ok" if getattr(decision, "status", "") == "ok" else "fallback",
        "hosted_jev_called": True,
        "model": HOSTED_JEV_MODEL_ID,
        "endpoint": HOSTED_JEV_ENDPOINT,
        "pricing_basis": HOSTED_JEV_PRICING_BASIS,
        "estimated_cost_usd": estimate_hosted_jev_cost_usd(in_tok, out_tok),
        "verdict": verdict,
        "drifted": verdict != "proceed",
    }
