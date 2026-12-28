"""Unified 8-boundary autonomic reflex dispatcher for the Skills Reflex Mesh.

Evaluates dynamically loaded skill reflex rules from ``.ops/skills_mesh_index.json``
(or a lazy ``fractalpus.skills_mesh.manifest_indexer`` fallback) through:

1. Blood S0 deterministic pre-filters (boundary, event type, conditions, regex).
2. Jev 1.16 3-outcome gates (``act`` / ``escalate`` / ``hold``) using the canonical
   ``HOSTED_JEV_MODEL_ID`` imported from ``fractalpus.budget.ledger``.
3. Strictly fail-open handler execution with structured ``DispatchReceipt`` telemetry.

This module contains zero hardcoded skill name lists and is safe to import inside
an implicit namespace package (without ``fractalpus/skills_mesh/__init__.py``).
"""

from __future__ import annotations

import contextvars
import importlib
import json
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID

JevOutcome = Literal["act", "escalate", "hold"]

LIFECYCLE_BOUNDARIES: tuple[str, ...] = (
    "SessionStart",
    "PreInvocation",
    "PreToolUse",
    "PostToolUse",
    "Stop",
    "bus",
    "wave",
    "autopilot",
)

_BOUNDARY_CANONICAL_MAP: dict[str, str] = {
    name.casefold(): name for name in LIFECYCLE_BOUNDARIES
}
_BOUNDARY_COMPACT_MAP: dict[str, str] = {
    name.replace("_", "").replace("-", "").casefold(): name
    for name in LIFECYCLE_BOUNDARIES
}
_BOUNDARY_ALIAS_MAP: dict[str, str] = {
    "brownfield_detect": "SessionStart",
    "pre_dispatch": "bus",
    "wave_plan": "wave",
    "post_wave": "wave",
    "pre_pr": "Stop",
    "on_retire": "Stop",
    "shift_rotation": "PreInvocation",
    "compaction_recovery": "PreInvocation",
}
_PHASE_BOUNDARY_MAP: dict[str, tuple[str, str]] = {
    "wave_plan": ("wave", "wave_plan"),
    "post_wave": ("wave", "post_wave"),
    "pre_pr": ("Stop", "pre_pr"),
    "on_retire": ("Stop", "on_retire"),
}
_LIVE_JEV_STATUSES: frozenset[str] = frozenset({"ok", "live", "evaluated", "jev_evaluated"})

JEV_OUTCOMES: tuple[JevOutcome, ...] = ("act", "escalate", "hold")

DEFAULT_INDEX_REL_PATH: str = ".ops/skills_mesh_index.json"
DISPATCH_RECEIPT_SCHEMA_VERSION: str = "SkillsMeshDispatchReceiptV1"

_ACT_TOKENS: frozenset[str] = frozenset({"act", "allow", "auto", "go", "pass", "proceed"})
_ESCALATE_TOKENS: frozenset[str] = frozenset(
    {"confirm", "escalate", "human", "review", "uncertain", "warn"}
)
_HOLD_TOKENS: frozenset[str] = frozenset(
    {"block", "deny", "hold", "pause", "reject", "stop", "suppress"}
)

_DEFAULT_SEARCH_TEXT_KEYS: tuple[str, ...] = (
    "text",
    "prompt",
    "message",
    "command",
    "tool_name",
    "summary",
    "path",
    "event_type",
    "action",
    "target",
)

_ACTIVE_VISITED_CHAIN: contextvars.ContextVar[tuple[tuple[str, str, str], ...]] = (
    contextvars.ContextVar("skills_mesh_active_visited_chain", default=())
)
_OUTCOME_SEVERITY: dict[JevOutcome, int] = {"act": 0, "escalate": 1, "hold": 2}


def _strictest_outcome(
    outcomes: Sequence[JevOutcome],
    *,
    default: JevOutcome = "escalate",
) -> JevOutcome:
    if not outcomes:
        return default
    return max(outcomes, key=lambda item: _OUTCOME_SEVERITY.get(item, 1))


def _extract_decision_answers(decision: Any) -> dict[str, Any]:
    """Read answers from either ``decision.answers`` or production ``decision.answer['answers']``."""
    raw = getattr(decision, "answers", None)
    if raw is None:
        answer_obj = getattr(decision, "answer", None)
        if isinstance(answer_obj, Mapping):
            raw = answer_obj.get("answers", answer_obj)
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, list):
        mapped: dict[str, Any] = {}
        for item in raw:
            if isinstance(item, Mapping) and item.get("id"):
                mapped[str(item["id"])] = item
        return mapped
    return {}


HandlerFn = Callable[[str, Mapping[str, Any], "ReflexRule"], Any]
JevEvaluatorFn = Callable[[str, Mapping[str, Any], Sequence["ReflexRule"]], Any]
ReceiptSinkFn = Callable[["DispatchReceipt"], Any]


@dataclass(frozen=True)
class ReflexRule:
    """Normalized reflex trigger rule loaded from the skills mesh index."""

    skill_name: str
    boundaries: tuple[str, ...]
    patterns: tuple[str, ...] = ()
    event_types: tuple[str, ...] = ()
    conditions: Mapping[str, Any] = field(default_factory=dict)
    priority: int = 100
    requires_jev: bool = False
    jev_instructions: str = ""
    offline_fallback: JevOutcome | None = None
    description: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class S0FilterResult:
    """Result of deterministic Blood S0 pre-filtering for a single rule."""

    skill_name: str
    matched: bool
    reason: str
    matched_patterns: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_name": self.skill_name,
            "matched": self.matched,
            "reason": self.reason,
            "matched_patterns": list(self.matched_patterns),
        }


@dataclass(frozen=True)
class JevGateVerdict:
    """Structured Jev 1.16 3-outcome decision (``act`` / ``escalate`` / ``hold``)."""

    outcome: JevOutcome
    model: str = HOSTED_JEV_MODEL_ID
    status: str = "skipped_deterministic"
    confidence: float | None = None
    reason: str = ""
    raw_answers: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "model": self.model,
            "status": self.status,
            "confidence": self.confidence,
            "reason": self.reason,
            "raw_answers": dict(self.raw_answers),
        }


@dataclass(frozen=True)
class HandlerOutcome:
    """Execution outcome for a single matched skill handler."""

    skill_name: str
    status: str
    result: Any = None
    error: str | None = None
    latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_name": self.skill_name,
            "status": self.status,
            "error": self.error,
            "latency_ms": round(self.latency_ms, 4),
        }


@dataclass(frozen=True)
class DispatchReceipt:
    """Structured receipt emitted for every autonomic dispatch attempt."""

    boundary: str
    event_type: str
    matched_skills: tuple[str, ...]
    s0_results: tuple[S0FilterResult, ...]
    jev_verdict: JevGateVerdict
    handler_outcomes: tuple[HandlerOutcome, ...]
    status: str
    errors: tuple[str, ...]
    latency_ms: float
    timestamp_utc: str
    schema_version: str = DISPATCH_RECEIPT_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "boundary": self.boundary,
            "event_type": self.event_type,
            "matched_skills": list(self.matched_skills),
            "s0_results": [item.to_dict() for item in self.s0_results],
            "jev_verdict": self.jev_verdict.to_dict(),
            "handler_outcomes": [item.to_dict() for item in self.handler_outcomes],
            "status": self.status,
            "errors": list(self.errors),
            "latency_ms": round(self.latency_ms, 4),
            "timestamp_utc": self.timestamp_utc,
        }


def normalize_boundary(boundary: str) -> str | None:
    """Return canonical lifecycle boundary casing or ``None`` if unrecognized.

    Accepts canonical names, snake_case/kebab-case variants (e.g.
    ``session_start`` -> ``SessionStart``), and documented hook synonyms.
    """
    if not isinstance(boundary, str):
        return None
    cleaned = boundary.strip().casefold()
    if not cleaned:
        return None
    direct = _BOUNDARY_CANONICAL_MAP.get(cleaned)
    if direct is not None:
        return direct
    alias = _BOUNDARY_ALIAS_MAP.get(cleaned.replace("-", "_"))
    if alias is not None:
        return alias
    return _BOUNDARY_COMPACT_MAP.get(cleaned.replace("_", "").replace("-", ""))


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _as_str_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        cleaned = value.strip()
        return (cleaned,) if cleaned else ()
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        out: list[str] = []
        for item in value:
            if isinstance(item, str):
                cleaned = item.strip()
                if cleaned:
                    out.append(cleaned)
        return tuple(out)
    return ()


def _normalize_boundaries(raw: Any) -> tuple[str, ...]:
    seen: list[str] = []
    for item in _as_str_tuple(raw):
        canonical = normalize_boundary(item)
        if canonical is not None and canonical not in seen:
            seen.append(canonical)
    return tuple(seen)


def _normalize_outcome_token(value: Any) -> JevOutcome | None:
    if not isinstance(value, str):
        return None
    token = value.strip().casefold()
    if token in _HOLD_TOKENS:
        return "hold"
    if token in _ESCALATE_TOKENS:
        return "escalate"
    if token in _ACT_TOKENS:
        return "act"
    return None


def _parse_single_rule_mapping(
    entry: Mapping[str, Any],
    *,
    default_skill_name: str = "",
) -> tuple[list[ReflexRule], list[str]]:
    rules: list[ReflexRule] = []
    errors: list[str] = []
    skill_name = str(
        entry.get("skill_name")
        or entry.get("name")
        or entry.get("id")
        or default_skill_name
    ).strip()
    if not skill_name:
        errors.append("skipping_rule_missing_skill_name")
        return rules, errors

    description = str(entry.get("description") or "").strip()
    base_priority = entry.get("priority", 100)
    try:
        priority_int = int(base_priority)
    except (TypeError, ValueError):
        priority_int = 100

    jev_gate_pack = str(entry.get("jev_gate_pack") or "").strip()
    if "requires_jev" in entry:
        base_requires_jev = bool(entry.get("requires_jev"))
    else:
        base_requires_jev = bool(jev_gate_pack)
    base_jev_instructions = str(entry.get("jev_instructions") or "").strip()
    base_fallback = _normalize_outcome_token(entry.get("offline_fallback"))
    metadata_raw = entry.get("metadata")
    metadata = dict(metadata_raw) if isinstance(metadata_raw, Mapping) else {}
    if jev_gate_pack:
        metadata.setdefault("jev_gate_pack", jev_gate_pack)

    autonomic_hooks = entry.get("autonomic_hooks")
    if isinstance(autonomic_hooks, list) and autonomic_hooks:
        all_dicts = all(isinstance(h, Mapping) for h in autonomic_hooks)
        if all_dicts:
            for hook in autonomic_hooks:
                raw_hook_ref = (
                    hook.get("boundaries")
                    or hook.get("boundary")
                    or hook.get("hook")
                    or hook.get("events")
                    or hook.get("event")
                )
                hook_boundaries = _normalize_boundaries(raw_hook_ref)
                if not hook_boundaries:
                    continue
                hook_event_types = _as_str_tuple(
                    hook.get("event_types") or hook.get("event_type")
                )
                if not hook_event_types:
                    inferred_phases: list[str] = []
                    for tok in _as_str_tuple(raw_hook_ref):
                        pinfo = _PHASE_BOUNDARY_MAP.get(tok.strip().casefold().replace("-", "_"))
                        if pinfo is not None and pinfo[1] not in inferred_phases:
                            inferred_phases.append(pinfo[1])
                    hook_event_types = tuple(inferred_phases)
                hook_priority_raw = hook.get("priority", priority_int)
                try:
                    hook_priority = int(hook_priority_raw)
                except (TypeError, ValueError):
                    hook_priority = priority_int
                hook_cond = hook.get("conditions")
                rules.append(
                    ReflexRule(
                        skill_name=skill_name,
                        boundaries=hook_boundaries,
                        patterns=_as_str_tuple(hook.get("patterns") or hook.get("pattern")),
                        event_types=hook_event_types,
                        conditions=dict(hook_cond) if isinstance(hook_cond, Mapping) else {},
                        priority=hook_priority,
                        requires_jev=bool(hook.get("requires_jev", base_requires_jev)),
                        jev_instructions=str(
                            hook.get("jev_instructions") or base_jev_instructions
                        ).strip(),
                        offline_fallback=(
                            _normalize_outcome_token(hook.get("offline_fallback"))
                            or base_fallback
                        ),
                        description=str(hook.get("description") or description).strip(),
                        metadata=metadata,
                    )
                )
            return rules, errors

    if isinstance(autonomic_hooks, Mapping):
        for hook_key, hook_val in autonomic_hooks.items():
            key_str = str(hook_key)
            canonical = normalize_boundary(key_str)
            if canonical is None:
                continue
            key_phase_info = _PHASE_BOUNDARY_MAP.get(key_str.strip().casefold().replace("-", "_"))
            default_key_events = (key_phase_info[1],) if key_phase_info is not None else ()
            if isinstance(hook_val, Mapping):
                hook_cond = hook_val.get("conditions")
                hook_priority_raw = hook_val.get("priority", priority_int)
                try:
                    hook_priority = int(hook_priority_raw)
                except (TypeError, ValueError):
                    hook_priority = priority_int
                explicit_val_events = _as_str_tuple(
                    hook_val.get("event_types") or hook_val.get("event_type")
                )
                rules.append(
                    ReflexRule(
                        skill_name=skill_name,
                        boundaries=(canonical,),
                        patterns=_as_str_tuple(
                            hook_val.get("patterns") or hook_val.get("pattern")
                        ),
                        event_types=explicit_val_events or default_key_events,
                        conditions=dict(hook_cond) if isinstance(hook_cond, Mapping) else {},
                        priority=hook_priority,
                        requires_jev=bool(hook_val.get("requires_jev", base_requires_jev)),
                        jev_instructions=str(
                            hook_val.get("jev_instructions") or base_jev_instructions
                        ).strip(),
                        offline_fallback=(
                            _normalize_outcome_token(hook_val.get("offline_fallback"))
                            or base_fallback
                        ),
                        description=str(hook_val.get("description") or description).strip(),
                        metadata=metadata,
                    )
                )
            elif bool(hook_val):
                rules.append(
                    ReflexRule(
                        skill_name=skill_name,
                        boundaries=(canonical,),
                        event_types=default_key_events,
                        priority=priority_int,
                        requires_jev=base_requires_jev,
                        jev_instructions=base_jev_instructions,
                        offline_fallback=base_fallback,
                        description=description,
                        metadata=metadata,
                    )
                )
        return rules, errors

    raw_hooks = (
        autonomic_hooks
        or entry.get("boundaries")
        or entry.get("boundary")
        or entry.get("hooks")
        or entry.get("triggers")
    )
    boundaries = _normalize_boundaries(raw_hooks)
    if not boundaries:
        return rules, errors

    explicit_event_types = _as_str_tuple(entry.get("event_types") or entry.get("event_type"))
    explicit_patterns = _as_str_tuple(entry.get("patterns") or entry.get("pattern"))
    conditions_raw = entry.get("conditions")
    conditions_dict = dict(conditions_raw) if isinstance(conditions_raw, Mapping) else {}

    # Preserve phase separation when hooks declare phase-scoped aliases (e.g.
    # wave_plan vs post_wave) and no explicit event_types override was provided.
    raw_hook_tokens = _as_str_tuple(raw_hooks)
    phase_by_boundary: dict[str, list[str]] = {}
    unphased_boundaries: list[str] = []
    for raw_tok in raw_hook_tokens:
        norm_tok = raw_tok.strip().casefold().replace("-", "_")
        phase_info = _PHASE_BOUNDARY_MAP.get(norm_tok)
        if phase_info is not None:
            canon_b, phase_name = phase_info
            plist = phase_by_boundary.setdefault(canon_b, [])
            if phase_name not in plist:
                plist.append(phase_name)
        else:
            canon_b = normalize_boundary(raw_tok)
            if canon_b is not None and canon_b not in unphased_boundaries:
                unphased_boundaries.append(canon_b)

    if not explicit_event_types and phase_by_boundary:
        if unphased_boundaries:
            rules.append(
                ReflexRule(
                    skill_name=skill_name,
                    boundaries=tuple(unphased_boundaries),
                    patterns=explicit_patterns,
                    event_types=(),
                    conditions=conditions_dict,
                    priority=priority_int,
                    requires_jev=base_requires_jev,
                    jev_instructions=base_jev_instructions,
                    offline_fallback=base_fallback,
                    description=description,
                    metadata=metadata,
                )
            )
        for canon_b, phase_names in phase_by_boundary.items():
            if canon_b in unphased_boundaries:
                continue
            rules.append(
                ReflexRule(
                    skill_name=skill_name,
                    boundaries=(canon_b,),
                    patterns=explicit_patterns,
                    event_types=tuple(phase_names),
                    conditions=conditions_dict,
                    priority=priority_int,
                    requires_jev=base_requires_jev,
                    jev_instructions=base_jev_instructions,
                    offline_fallback=base_fallback,
                    description=description,
                    metadata=metadata,
                )
            )
        return rules, errors

    rules.append(
        ReflexRule(
            skill_name=skill_name,
            boundaries=boundaries,
            patterns=explicit_patterns,
            event_types=explicit_event_types,
            conditions=conditions_dict,
            priority=priority_int,
            requires_jev=base_requires_jev,
            jev_instructions=base_jev_instructions,
            offline_fallback=base_fallback,
            description=description,
            metadata=metadata,
        )
    )
    return rules, errors


def parse_index_payload(payload: Any) -> tuple[list[ReflexRule], list[str]]:
    """Parse a skills mesh index JSON payload into normalized ``ReflexRule`` objects."""
    rules: list[ReflexRule] = []
    errors: list[str] = []

    container: Any = payload
    if isinstance(payload, Mapping):
        for key in ("rules", "skills", "nodes", "entries"):
            if key in payload:
                container = payload[key]
                break

    if isinstance(container, list):
        for idx, item in enumerate(container):
            if not isinstance(item, Mapping):
                errors.append(f"invalid_rule_entry:{idx}")
                continue
            parsed, item_errors = _parse_single_rule_mapping(item)
            rules.extend(parsed)
            errors.extend(item_errors)
    elif isinstance(container, Mapping):
        for key, item in container.items():
            if not isinstance(item, Mapping):
                errors.append(f"invalid_rule_entry:{key}")
                continue
            parsed, item_errors = _parse_single_rule_mapping(
                item, default_skill_name=str(key)
            )
            rules.extend(parsed)
            errors.extend(item_errors)
    else:
        errors.append("invalid_index_payload_type")

    rules.sort(key=lambda r: (r.priority, r.skill_name))
    return rules, errors


def _try_lazy_manifest_indexer(repo_root: Path) -> tuple[Any | None, str | None]:
    """Lazily import ``fractalpus.skills_mesh.manifest_indexer`` if available."""
    try:
        from fractalpus.skills_mesh import manifest_indexer
    except Exception:  # noqa: BLE001
        return None, None

    try:
        loaded = manifest_indexer.load_skills_mesh_index(repo_root)
        if loaded is not None:
            return loaded, None
        built = manifest_indexer.build_skills_mesh_index(repo_root)
        if isinstance(built, Mapping) and built.get("nodes"):
            return built, None
        return None, None
    except Exception as exc:  # noqa: BLE001
        return None, f"manifest_indexer_error:{type(exc).__name__}:{exc}"


def load_reflex_rules(
    repo_root: str | Path | None = None,
    *,
    index_path: str | Path | None = None,
) -> tuple[list[ReflexRule], list[str]]:
    """Load reflex rules from ``.ops/skills_mesh_index.json`` with lazy fallback.

    Always fail-open: returns ``([], [error, ...])`` rather than raising when
    the index file is absent or malformed.
    """
    errors: list[str] = []
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    target = (
        Path(index_path).resolve()
        if index_path is not None
        else (root / DEFAULT_INDEX_REL_PATH)
    )

    if target.is_file():
        try:
            raw_text = target.read_text(encoding="utf-8")
            payload = json.loads(raw_text)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"index_read_error:{type(exc).__name__}:{exc}")
            return [], errors
        return parse_index_payload(payload)

    if index_path is not None:
        errors.append(f"index_not_found:{target}")
        return [], errors

    payload, indexer_error = _try_lazy_manifest_indexer(root)
    if indexer_error:
        errors.append(indexer_error)
    if payload is not None:
        parsed, parse_errors = parse_index_payload(payload)
        errors.extend(parse_errors)
        return parsed, errors

    errors.append(f"index_not_found:{target}")
    return [], errors


def _extract_searchable_text(event: Mapping[str, Any]) -> str:
    parts: list[str] = []
    for key in _DEFAULT_SEARCH_TEXT_KEYS:
        val = event.get(key)
        if isinstance(val, str) and val:
            parts.append(val)
    if parts:
        return "\n".join(parts)
    try:
        return json.dumps(dict(event), ensure_ascii=False, default=str)[:4096]
    except Exception:  # noqa: BLE001
        return str(event)[:4096]


def _check_condition(key: str, expected: Any, event: Mapping[str, Any]) -> tuple[bool, str]:
    if key.startswith("min_"):
        field_name = key[4:]
        actual = event.get(field_name)
        try:
            if actual is None or float(actual) < float(expected):
                return False, f"condition_failed:{key}"
            return True, ""
        except (TypeError, ValueError):
            return False, f"condition_type_error:{key}"

    if key.startswith("max_"):
        field_name = key[4:]
        actual = event.get(field_name)
        try:
            if actual is None or float(actual) > float(expected):
                return False, f"condition_failed:{key}"
            return True, ""
        except (TypeError, ValueError):
            return False, f"condition_type_error:{key}"

    actual = event.get(key)
    if isinstance(expected, bool):
        if bool(actual) is not expected:
            return False, f"condition_failed:{key}"
        return True, ""
    if isinstance(expected, (list, tuple, set, frozenset)):
        if actual not in expected:
            return False, f"condition_failed:{key}"
        return True, ""
    if actual != expected:
        return False, f"condition_failed:{key}"
    return True, ""


def evaluate_s0_filter(
    rule: ReflexRule,
    boundary: str,
    event: Mapping[str, Any],
) -> S0FilterResult:
    """Evaluate deterministic Blood S0 pre-filters for ``rule`` on ``event``."""
    canonical = normalize_boundary(boundary)
    if canonical is None or canonical not in rule.boundaries:
        return S0FilterResult(
            skill_name=rule.skill_name,
            matched=False,
            reason="boundary_mismatch",
        )

    if rule.event_types:
        event_type = str(event.get("event_type") or "").strip().casefold()
        allowed = {et.casefold() for et in rule.event_types}
        if event_type not in allowed:
            return S0FilterResult(
                skill_name=rule.skill_name,
                matched=False,
                reason="event_type_mismatch",
            )

    for cond_key, expected in rule.conditions.items():
        ok, reason = _check_condition(cond_key, expected, event)
        if not ok:
            return S0FilterResult(
                skill_name=rule.skill_name,
                matched=False,
                reason=reason,
            )

    matched_patterns: list[str] = []
    if rule.patterns:
        haystack = _extract_searchable_text(event)
        for pattern in rule.patterns:
            try:
                if re.search(pattern, haystack, flags=re.IGNORECASE):
                    matched_patterns.append(pattern)
            except re.error as exc:
                return S0FilterResult(
                    skill_name=rule.skill_name,
                    matched=False,
                    reason=f"invalid_regex:{pattern}:{exc}",
                )
        if not matched_patterns:
            return S0FilterResult(
                skill_name=rule.skill_name,
                matched=False,
                reason="pattern_mismatch",
            )

    return S0FilterResult(
        skill_name=rule.skill_name,
        matched=True,
        reason="s0_matched",
        matched_patterns=tuple(matched_patterns),
    )


def classify_jev_outcome(
    raw: Any,
    *,
    model: str = HOSTED_JEV_MODEL_ID,
    default_status: str = "ok",
) -> JevGateVerdict:
    """Normalize a Jev evaluator response into ``act`` / ``escalate`` / ``hold``."""
    if isinstance(raw, JevGateVerdict):
        return raw

    if isinstance(raw, str):
        outcome = _normalize_outcome_token(raw)
        if outcome is None:
            return JevGateVerdict(
                outcome="escalate",
                model=model,
                status="invalid_response_fallback",
                reason=f"unrecognized_outcome_token:{raw}",
            )
        return JevGateVerdict(
            outcome=outcome,
            model=model,
            status=default_status,
            reason="explicit_token",
        )

    if isinstance(raw, Mapping):
        confidence_raw = raw.get("confidence")
        confidence: float | None = None
        if confidence_raw is not None:
            try:
                confidence = float(confidence_raw)
            except (TypeError, ValueError):
                confidence = None

        status = str(raw.get("status") or default_status)
        answered_model = str(raw.get("model") or model)
        reason = str(raw.get("reason") or "")
        answers = raw.get("answers")
        raw_answers = dict(answers) if isinstance(answers, Mapping) else {}

        for key in ("outcome", "verdict", "decision", "action"):
            token = _normalize_outcome_token(raw.get(key))
            if token is not None:
                return JevGateVerdict(
                    outcome=token,
                    model=answered_model,
                    status=status,
                    confidence=confidence,
                    reason=reason or f"mapping:{key}",
                    raw_answers=raw_answers,
                )

        for ans_key in ("dispatch_outcome", "verdict", "outcome"):
            token = _normalize_outcome_token(raw_answers.get(ans_key))
            if token is not None:
                return JevGateVerdict(
                    outcome=token,
                    model=answered_model,
                    status=status,
                    confidence=confidence,
                    reason=reason or f"answers:{ans_key}",
                    raw_answers=raw_answers,
                )

        return JevGateVerdict(
            outcome="escalate",
            model=answered_model,
            status="invalid_response_fallback",
            confidence=confidence,
            reason=reason or "missing_outcome_field",
            raw_answers=raw_answers,
        )

    return JevGateVerdict(
        outcome="escalate",
        model=model,
        status="invalid_response_fallback",
        reason=f"unsupported_response_type:{type(raw).__name__}",
    )


def _call_hosted_jev_adapter(
    boundary: str,
    event: Mapping[str, Any],
    matched_rules: Sequence[ReflexRule],
) -> JevGateVerdict:
    """Invoke hosted Jev 1.16 via ``scripts.jev_adapter.ask_pack`` lazily."""
    adapter = importlib.import_module("scripts.jev_adapter")
    ask_pack = getattr(adapter, "ask_pack")
    instructions = [
        r.jev_instructions for r in matched_rules if r.jev_instructions
    ]
    combined_instruction = (
        " ".join(instructions)
        if instructions
        else (
            "Choose the safest dispatch outcome for this lifecycle event: "
            "'act' to run matched skill reflexes autonomously, "
            "'escalate' to defer for human/coordinator review, or "
            "'hold' to block execution."
        )
    )
    state = {
        "boundary": boundary,
        "event_type": str(event.get("event_type") or ""),
        "matched_skills": [r.skill_name for r in matched_rules],
        "event_summary": _extract_searchable_text(event)[:1500],
    }
    questions = [
        {
            "id": "dispatch_outcome",
            "type": "choice",
            "choices": list(JEV_OUTCOMES),
            "instructions": combined_instruction,
        }
    ]
    decision = ask_pack(
        state,
        questions,
        model=HOSTED_JEV_MODEL_ID,
        caller_scope="fractalpus.skills_mesh.autonomic_dispatcher",
    )
    answers = _extract_decision_answers(decision)
    answered_model = (
        getattr(decision, "answered_model", None)
        or getattr(decision, "requested_model", None)
        or HOSTED_JEV_MODEL_ID
    )
    status = str(getattr(decision, "status", "unavailable"))
    if status != "ok":
        return JevGateVerdict(
            outcome="escalate",
            model=answered_model,
            status=f"offline_fallback:{status}",
            reason="hosted_jev_unavailable",
            raw_answers=answers,
        )
    return classify_jev_outcome(
        {"model": answered_model, "status": status, "answers": answers},
        model=answered_model,
        default_status=status,
    )


def evaluate_jev_gate(
    boundary: str,
    event: Mapping[str, Any],
    matched_rules: Sequence[ReflexRule],
    *,
    jev_evaluator: JevEvaluatorFn | None = None,
    enable_jev: bool = False,
    force_jev: bool = False,
    offline_fallback_outcome: JevOutcome = "escalate",
) -> tuple[JevGateVerdict, list[str]]:
    """Evaluate the Jev 1.16 3-outcome gate with graceful offline fallback."""
    errors: list[str] = []
    if not matched_rules:
        return (
            JevGateVerdict(
                outcome="act",
                model=HOSTED_JEV_MODEL_ID,
                status="skipped_no_match",
                reason="no_matched_rules",
            ),
            errors,
        )

    if jev_evaluator is not None:
        try:
            raw = jev_evaluator(boundary, event, matched_rules)
            return (
                classify_jev_outcome(
                    raw,
                    model=HOSTED_JEV_MODEL_ID,
                    default_status="ok",
                ),
                errors,
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"jev_evaluator_error:{type(exc).__name__}:{exc}")
            return (
                JevGateVerdict(
                    outcome=offline_fallback_outcome,
                    model=HOSTED_JEV_MODEL_ID,
                    status="error_fallback",
                    reason=f"evaluator_exception:{type(exc).__name__}",
                ),
                errors,
            )

    needs_jev = force_jev or any(rule.requires_jev for rule in matched_rules)
    if not needs_jev:
        return (
            JevGateVerdict(
                outcome="act",
                model=HOSTED_JEV_MODEL_ID,
                status="skipped_deterministic",
                reason="s0_deterministic_only",
            ),
            errors,
        )

    rule_fallbacks = [r.offline_fallback for r in matched_rules if r.offline_fallback is not None]
    fallback_override = _strictest_outcome(rule_fallbacks, default=offline_fallback_outcome)
    api_key = (
        os.environ.get("TYPESAFE_API_KEY") or os.environ.get("JEV_API_KEY") or ""
    ).strip()
    if not enable_jev or not api_key:
        reason = "jev_disabled" if not enable_jev else "missing_api_key"
        return (
            JevGateVerdict(
                outcome=fallback_override,
                model=HOSTED_JEV_MODEL_ID,
                status="offline_fallback",
                reason=reason,
            ),
            errors,
        )

    try:
        return _call_hosted_jev_adapter(boundary, event, matched_rules), errors
    except Exception as exc:  # noqa: BLE001
        errors.append(f"jev_adapter_error:{type(exc).__name__}:{exc}")
        return (
            JevGateVerdict(
                outcome=fallback_override,
                model=HOSTED_JEV_MODEL_ID,
                status="error_fallback",
                reason=f"adapter_exception:{type(exc).__name__}",
            ),
            errors,
        )


class AutonomicDispatcher:
    """Fail-open autonomic dispatcher across all 8 Fractalpus lifecycle boundaries."""

    def __init__(
        self,
        *,
        repo_root: str | Path | None = None,
        index_path: str | Path | None = None,
        rules: Sequence[ReflexRule] | None = None,
        handlers: Mapping[str, HandlerFn] | None = None,
        jev_evaluator: JevEvaluatorFn | None = None,
        enable_jev: bool = False,
        offline_fallback_outcome: JevOutcome = "escalate",
        receipt_sink: ReceiptSinkFn | None = None,
        arbitrator: Any | None = None,
    ) -> None:
        self._repo_root = Path(repo_root).resolve() if repo_root is not None else None
        self._index_path = Path(index_path).resolve() if index_path is not None else None
        self._static_rules: tuple[ReflexRule, ...] | None = (
            tuple(rules) if rules is not None else None
        )
        self._handlers: dict[str, HandlerFn] = dict(handlers or {})
        self._jev_evaluator = jev_evaluator
        self._enable_jev = enable_jev
        self._offline_fallback_outcome: JevOutcome = (
            _normalize_outcome_token(offline_fallback_outcome) or "escalate"
        )
        self._receipt_sink = receipt_sink
        self._arbitrator = arbitrator

    def _validate_event_envelope(
        self, payload: Mapping[str, Any]
    ) -> tuple[bool, list[str]]:
        """Validate optional ``payload['envelope']`` via ``artifact_handoff`` (fail-closed)."""
        envelope = payload.get("envelope")
        if envelope is None:
            return True, []
        try:
            from fractalpus.skills_mesh import artifact_handoff

            result = artifact_handoff.validate_envelope(envelope)
            if not result.ok:
                return False, [f"envelope_invalid:{d}" for d in result.diffs] or [
                    "envelope_invalid:schema_check_failed"
                ]
            return True, []
        except Exception as exc:  # noqa: BLE001
            return False, [f"artifact_handoff_error:{type(exc).__name__}:{exc}"]

    def _arbitrate_matched_rules(
        self,
        boundary: str,
        payload: Mapping[str, Any],
        matched_rules: Sequence[ReflexRule],
    ) -> tuple[list[ReflexRule], list[HandlerOutcome], list[str], tuple[tuple[str, str, str], ...]]:
        """Arbitrate matched rules via ``reflex_arbitrator`` (cycles, depth, dedup)."""
        if not matched_rules:
            return [], [], [], ()
        try:
            from fractalpus.skills_mesh.reflex_arbitrator import (
                ReflexArbitrator,
                ReflexCandidate,
            )

            if self._arbitrator is None:
                self._arbitrator = ReflexArbitrator()
            arbitrator = self._arbitrator
            root = str(payload.get("root") or payload.get("root_id") or (self._repo_root or "default"))
            envelope_id = str(payload.get("envelope_id") or "")
            raw_chain = payload.get("visited_chain")
            visited_chain: list[tuple[str, str, str]] = list(_ACTIVE_VISITED_CHAIN.get())
            if isinstance(raw_chain, Sequence) and not isinstance(raw_chain, (str, bytes)):
                for item in raw_chain:
                    if isinstance(item, Sequence) and not isinstance(item, (str, bytes)) and len(item) == 3:
                        node = (str(item[0]), str(item[1]), str(item[2]))
                        if node not in visited_chain:
                            visited_chain.append(node)
            chain_tuple = tuple(visited_chain)

            # Use unique envelope_id per rule index so multiple rules sharing skill_name never overwrite.
            rule_by_env_id: dict[str, ReflexRule] = {}
            candidates: list[ReflexCandidate] = []
            for idx, rule in enumerate(matched_rules):
                unique_env_id = (
                    f"{envelope_id}#{idx}"
                    if envelope_id and sum(1 for r in matched_rules if r.skill_name == rule.skill_name) > 1
                    else (envelope_id or f"{boundary}:{rule.skill_name}:{idx}")
                )
                rule_by_env_id[unique_env_id] = rule
                candidates.append(
                    ReflexCandidate(
                        root=root,
                        capability_name=rule.skill_name,
                        envelope_id=unique_env_id,
                        event_surface=boundary,
                        payload=payload,
                        # ReflexArbitrator orders higher numeric priority first; ReflexRule uses lower first.
                        priority=-rule.priority,
                        visited_chain=chain_tuple,
                    )
                )

            batch = arbitrator.arbitrate(candidates)
            accepted_rules: list[ReflexRule] = []
            suppressed_outcomes: list[HandlerOutcome] = []
            arb_errors: list[str] = []
            extended_chain = list(chain_tuple)
            for receipt in batch.receipts:
                if receipt.accepted:
                    accepted_rules.append(rule_by_env_id[receipt.envelope_id])
                    if receipt.identity not in extended_chain:
                        extended_chain.append(receipt.identity)
                else:
                    suppressed_outcomes.append(
                        HandlerOutcome(
                            skill_name=receipt.capability_name,
                            status=f"skipped_{receipt.status}",
                            error=receipt.reason,
                        )
                    )
                    arb_errors.append(f"arbitration_{receipt.status}:{receipt.capability_name}:{receipt.reason}")
            return accepted_rules, suppressed_outcomes, arb_errors, tuple(extended_chain)
        except Exception as exc:  # noqa: BLE001
            return list(matched_rules), [], [f"reflex_arbitrator_error:{type(exc).__name__}:{exc}"], ()

    def route_followup(
        self,
        receipt: DispatchReceipt,
        *,
        emitted_artifacts: Sequence[str] = (),
        repo_signals: Mapping[str, Any] | Sequence[str] | None = None,
        visited_skills: Sequence[str] = (),
        emit_receipt: bool = False,
    ) -> Any:
        """Route follow-up capabilities dynamically via ``skill_router`` only for executed work."""
        from fractalpus.skills_mesh import skill_router

        executed_skills = [
            item.skill_name
            for item in receipt.handler_outcomes
            if item.status == "executed"
        ]
        if receipt.status not in {"ok", "partial_error"} or not executed_skills:
            return skill_router.RoutingReceipt(
                selected_skill=None,
                candidates=[],
                s0_matches=[],
                tie_breaker_source="skipped_not_executed",
                confidence=0.0,
                reason=f"Skipped follow-up routing because dispatch status={receipt.status!r} had no executed handlers.",
                followup_chain=[],
                completed_skill=None,
                emitted_artifacts=list(emitted_artifacts),
                hook_event=receipt.boundary,
            )

        completed = executed_skills[-1]
        return skill_router.route_next_skill(
            repo_root=self._repo_root,
            index_path=self._index_path,
            emitted_artifacts=emitted_artifacts,
            completed_skill=completed,
            hook_event=receipt.boundary,
            repo_signals=repo_signals,
            visited_skills=visited_skills,
            enable_jev=self._enable_jev,
            emit_receipt=emit_receipt,
        )

    def run_recover_intent_bridge(
        self,
        *,
        gaps: Sequence[Mapping[str, Any]] | None = None,
        live_jev: bool | None = None,
        probe_git: bool = False,
    ) -> Any:
        """Invoke the brownfield SessionStart ``recover_intent_bridge``."""
        from fractalpus.skills_mesh import recover_intent_bridge

        root = self._repo_root or Path.cwd().resolve()
        use_jev = self._enable_jev if live_jev is None else live_jev
        return recover_intent_bridge.run_session_start_recover_intent_bridge(
            root,
            gaps=gaps,
            probe_git=probe_git,
            live_jev=use_jev,
        )

    def discover_mesh_portals(self) -> tuple[list[Any], list[dict[str, Any]]]:
        """Project mesh capabilities into Auto-Composer portals via ``skill_portals``."""
        from fractalpus.skills_mesh import skill_portals

        portals = skill_portals.project_capability_portals(
            repo_root=self._repo_root,
            index_path=self._index_path,
        )
        edges = skill_portals.discover_skill_portal_edges(portals)
        return portals, edges

    def register_handler(self, skill_name: str, handler: HandlerFn) -> None:
        """Register or replace a skill execution handler by skill name."""
        self._handlers[skill_name] = handler

    def _emit_receipt(self, receipt: DispatchReceipt) -> None:
        if self._receipt_sink is not None:
            try:
                self._receipt_sink(receipt)
            except Exception:  # noqa: BLE001
                # Fail-open: telemetry sinks must never break lifecycle hooks.
                return
            return
        if self._repo_root is None or not receipt.matched_skills:
            return
        try:
            from fractalpus.skills_mesh.mesh_telemetry import (
                SkillsMeshTelemetryLedger,
            )

            ledger = SkillsMeshTelemetryLedger(repo_root=self._repo_root)
            verdict = receipt.jev_verdict
            is_live_jev = verdict.status in _LIVE_JEV_STATUSES
            jev_outcome = verdict.outcome if is_live_jev else None
            jev_model = verdict.model if is_live_jev else None
            gate_meta = {
                "gate_status": verdict.status,
                "gate_outcome": verdict.outcome,
                "gate_live_jev": is_live_jev,
            }
            outcome_map = {item.skill_name: item.status for item in receipt.handler_outcomes}
            for skill_name in receipt.matched_skills:
                outcome_status = outcome_map.get(skill_name, "")
                # Record attempted dispatch (counts trigger once) so executed
                # skills with no outcome_improved remain visible to stuck detection.
                ledger.record_dispatch(
                    skill_name,
                    stage="attempted",
                    trigger_mode="autonomic",
                    jev_outcome=jev_outcome,
                    jev_model=jev_model,
                    boundary=receipt.boundary,
                    reason=receipt.status,
                    metadata=gate_meta,
                )
                if outcome_status == "executed":
                    ledger.record_stage_transition(
                        skill_name,
                        "executed",
                        trigger_mode="autonomic",
                        boundary=receipt.boundary,
                        reason=receipt.status,
                        metadata=gate_meta,
                    )
        except Exception:  # noqa: BLE001
            # Fail-open: telemetry ledger writes must never break lifecycle hooks.
            return

    def dispatch(
        self,
        boundary: str,
        event: Mapping[str, Any] | None = None,
        *,
        force_jev: bool = False,
    ) -> DispatchReceipt:
        """Dispatch a lifecycle event through S0 filters, Jev gates, and handlers."""
        started = time.perf_counter()
        payload_in: Mapping[str, Any] = event if isinstance(event, Mapping) else {}
        event_type = str(payload_in.get("event_type") or "")
        errors: list[str] = []

        # Preserve phase semantics when the caller invokes a phase alias
        # directly (e.g. dispatch("wave_plan", ...)).
        incoming_phase_info = _PHASE_BOUNDARY_MAP.get(
            str(boundary).strip().casefold().replace("-", "_")
        )
        if incoming_phase_info is not None:
            canon_b, required_phase = incoming_phase_info
            if event_type:
                norm_evt = event_type.strip().casefold().replace("-", "_")
                evt_phase_info = _PHASE_BOUNDARY_MAP.get(norm_evt)
                if (
                    evt_phase_info is not None
                    and evt_phase_info[0] == canon_b
                    and evt_phase_info[1] != required_phase
                ):
                    errors.append(
                        f"conflicting_phase_event_type:{boundary}:{event_type}"
                    )
                    receipt = DispatchReceipt(
                        boundary=canon_b,
                        event_type=event_type,
                        matched_skills=(),
                        s0_results=(),
                        jev_verdict=JevGateVerdict(
                            outcome="hold",
                            model=HOSTED_JEV_MODEL_ID,
                            status="skipped_phase_conflict",
                            reason=errors[0],
                        ),
                        handler_outcomes=(),
                        status="error",
                        errors=tuple(errors),
                        latency_ms=(time.perf_counter() - started) * 1000.0,
                        timestamp_utc=_utc_now_iso(),
                    )
                    self._emit_receipt(receipt)
                    return receipt
                payload: Mapping[str, Any] = payload_in
            else:
                event_type = required_phase
                payload = {**payload_in, "event_type": required_phase}
        else:
            payload = payload_in

        canonical_boundary = normalize_boundary(boundary)
        if canonical_boundary is None:
            errors.append(f"unknown_boundary:{boundary}")
            receipt = DispatchReceipt(
                boundary=str(boundary),
                event_type=event_type,
                matched_skills=(),
                s0_results=(),
                jev_verdict=JevGateVerdict(
                    outcome="hold",
                    model=HOSTED_JEV_MODEL_ID,
                    status="invalid_boundary",
                    reason="unknown_lifecycle_boundary",
                ),
                handler_outcomes=(),
                status="invalid_boundary",
                errors=tuple(errors),
                latency_ms=(time.perf_counter() - started) * 1000.0,
                timestamp_utc=_utc_now_iso(),
            )
            self._emit_receipt(receipt)
            return receipt

        if self._static_rules is not None:
            rules = sorted(
                self._static_rules, key=lambda r: (r.priority, r.skill_name)
            )
        else:
            rules, load_errors = load_reflex_rules(
                self._repo_root, index_path=self._index_path
            )
            errors.extend(load_errors)

        s0_results: list[S0FilterResult] = []
        matched_rules: list[ReflexRule] = []
        for rule in rules:
            try:
                res = evaluate_s0_filter(rule, canonical_boundary, payload)
            except Exception as exc:  # noqa: BLE001
                err = f"s0_error:{rule.skill_name}:{type(exc).__name__}:{exc}"
                errors.append(err)
                res = S0FilterResult(
                    skill_name=rule.skill_name,
                    matched=False,
                    reason=f"s0_exception:{type(exc).__name__}",
                )
            s0_results.append(res)
            if res.matched:
                matched_rules.append(rule)

        matched_skills = tuple(rule.skill_name for rule in matched_rules)

        env_ok, env_errors = self._validate_event_envelope(payload)
        errors.extend(env_errors)
        if not env_ok:
            receipt = DispatchReceipt(
                boundary=canonical_boundary,
                event_type=event_type,
                matched_skills=matched_skills,
                s0_results=tuple(s0_results),
                jev_verdict=JevGateVerdict(
                    outcome="hold",
                    model=HOSTED_JEV_MODEL_ID,
                    status="invalid_envelope",
                    reason="envelope_schema_validation_failed",
                ),
                handler_outcomes=tuple(
                    HandlerOutcome(skill_name=rule.skill_name, status="skipped_invalid_envelope")
                    for rule in matched_rules
                ),
                status="invalid_envelope",
                errors=tuple(errors),
                latency_ms=(time.perf_counter() - started) * 1000.0,
                timestamp_utc=_utc_now_iso(),
            )
            self._emit_receipt(receipt)
            return receipt

        if not matched_rules:
            receipt = DispatchReceipt(
                boundary=canonical_boundary,
                event_type=event_type,
                matched_skills=(),
                s0_results=tuple(s0_results),
                jev_verdict=JevGateVerdict(
                    outcome="act",
                    model=HOSTED_JEV_MODEL_ID,
                    status="skipped_no_match",
                    reason="no_matched_rules",
                ),
                handler_outcomes=(),
                status="no_match",
                errors=tuple(errors),
                latency_ms=(time.perf_counter() - started) * 1000.0,
                timestamp_utc=_utc_now_iso(),
            )
            self._emit_receipt(receipt)
            return receipt

        arbitrated_rules, suppressed_outcomes, arb_errors, extended_chain = self._arbitrate_matched_rules(
            canonical_boundary, payload, matched_rules
        )
        errors.extend(arb_errors)
        if not arbitrated_rules:
            receipt = DispatchReceipt(
                boundary=canonical_boundary,
                event_type=event_type,
                matched_skills=matched_skills,
                s0_results=tuple(s0_results),
                jev_verdict=JevGateVerdict(
                    outcome="hold",
                    model=HOSTED_JEV_MODEL_ID,
                    status="suppressed_by_arbitrator",
                    reason="all_candidates_suppressed",
                ),
                handler_outcomes=tuple(suppressed_outcomes),
                status="suppressed",
                errors=tuple(errors),
                latency_ms=(time.perf_counter() - started) * 1000.0,
                timestamp_utc=_utc_now_iso(),
            )
            self._emit_receipt(receipt)
            return receipt
        matched_rules = arbitrated_rules
        matched_skills = tuple(rule.skill_name for rule in matched_rules)

        # Evaluate Jev gate with strictest-wins per-rule offline fallback across matched rules.
        jev_verdict, jev_errors = evaluate_jev_gate(
            canonical_boundary,
            payload,
            matched_rules,
            jev_evaluator=self._jev_evaluator,
            enable_jev=self._enable_jev,
            force_jev=force_jev,
            offline_fallback_outcome=self._offline_fallback_outcome,
        )
        errors.extend(jev_errors)

        handler_outcomes: list[HandlerOutcome] = list(suppressed_outcomes)
        if jev_verdict.outcome == "hold":
            for rule in matched_rules:
                handler_outcomes.append(
                    HandlerOutcome(
                        skill_name=rule.skill_name,
                        status="skipped_held",
                    )
                )
            status = "held"
        elif jev_verdict.outcome == "escalate":
            for rule in matched_rules:
                handler_outcomes.append(
                    HandlerOutcome(
                        skill_name=rule.skill_name,
                        status="skipped_escalated",
                    )
                )
            status = "escalated"
        else:
            had_handler_error = False
            chain_token = _ACTIVE_VISITED_CHAIN.set(extended_chain)
            try:
                for rule in matched_rules:
                    handler = self._handlers.get(rule.skill_name)
                    if handler is None:
                        handler_outcomes.append(
                            HandlerOutcome(
                                skill_name=rule.skill_name,
                                status="no_handler",
                            )
                        )
                        continue
                    h_start = time.perf_counter()
                    try:
                        result = handler(canonical_boundary, payload, rule)
                        handler_outcomes.append(
                            HandlerOutcome(
                                skill_name=rule.skill_name,
                                status="executed",
                                result=result,
                                latency_ms=(time.perf_counter() - h_start) * 1000.0,
                            )
                        )
                    except Exception as exc:  # noqa: BLE001
                        had_handler_error = True
                        err_msg = f"handler_error:{rule.skill_name}:{type(exc).__name__}:{exc}"
                        errors.append(err_msg)
                        handler_outcomes.append(
                            HandlerOutcome(
                                skill_name=rule.skill_name,
                                status="error",
                                error=err_msg,
                                latency_ms=(time.perf_counter() - h_start) * 1000.0,
                            )
                        )
            finally:
                _ACTIVE_VISITED_CHAIN.reset(chain_token)
            status = "partial_error" if had_handler_error else "ok"

        receipt = DispatchReceipt(
            boundary=canonical_boundary,
            event_type=event_type,
            matched_skills=matched_skills,
            s0_results=tuple(s0_results),
            jev_verdict=jev_verdict,
            handler_outcomes=tuple(handler_outcomes),
            status=status,
            errors=tuple(errors),
            latency_ms=(time.perf_counter() - started) * 1000.0,
            timestamp_utc=_utc_now_iso(),
        )
        self._emit_receipt(receipt)
        return receipt


def dispatch_event(
    boundary: str,
    event: Mapping[str, Any] | None = None,
    *,
    repo_root: str | Path | None = None,
    index_path: str | Path | None = None,
    rules: Sequence[ReflexRule] | None = None,
    handlers: Mapping[str, HandlerFn] | None = None,
    jev_evaluator: JevEvaluatorFn | None = None,
    enable_jev: bool = False,
    force_jev: bool = False,
    offline_fallback_outcome: JevOutcome = "escalate",
    receipt_sink: ReceiptSinkFn | None = None,
) -> DispatchReceipt:
    """One-shot convenience wrapper around ``AutonomicDispatcher.dispatch``."""
    dispatcher = AutonomicDispatcher(
        repo_root=repo_root,
        index_path=index_path,
        rules=rules,
        handlers=handlers,
        jev_evaluator=jev_evaluator,
        enable_jev=enable_jev,
        offline_fallback_outcome=offline_fallback_outcome,
        receipt_sink=receipt_sink,
    )
    return dispatcher.dispatch(boundary, event, force_jev=force_jev)


__all__ = [
    "DEFAULT_INDEX_REL_PATH",
    "DISPATCH_RECEIPT_SCHEMA_VERSION",
    "HOSTED_JEV_MODEL_ID",
    "JEV_OUTCOMES",
    "LIFECYCLE_BOUNDARIES",
    "AutonomicDispatcher",
    "DispatchReceipt",
    "HandlerOutcome",
    "JevGateVerdict",
    "JevOutcome",
    "ReflexRule",
    "S0FilterResult",
    "classify_jev_outcome",
    "dispatch_event",
    "evaluate_jev_gate",
    "evaluate_s0_filter",
    "load_reflex_rules",
    "normalize_boundary",
    "parse_index_payload",
]
