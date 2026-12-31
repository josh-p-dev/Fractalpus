# wiring-exempt: reason=imported by gravity_well.py; hooks remain pure-stdlib (python -I -S -B) and direct PreToolUse/SessionStart seams enforce PlanContractV1 without importing fractalpus.* expiry=2027-06-30
"""S0 deterministic structural impulse sensor (``<5ms``, zero regex-for-meaning).

Detects concrete structural moments of impulse from tool/turn history, active
standing orders, active long-horizon plan steps, and available composable organs:

- ``repeated_symptom_edit``: editing the same downstream file >=2x while an
  unstarted upstream design step sits in the active plan.
- ``standing_order_tension``: acting on a protected path/domain governed by an
  active standing order without acknowledging/complying with it.
- ``repeated_adhoc_loop``: running >=2 similar ad-hoc shell/API/UI actions when
  a reusable SmartScript/organ exists or should be extracted.
- ``unverified_delivery_impulse``: attempting to open a PR, emit a deliverable,
  or claim completion while applicable verifier/gate organs were skipped.
"""

from __future__ import annotations

import hashlib
import math
import posixpath
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

IMPULSE_KINDS: tuple[str, ...] = (
    "repeated_symptom_edit",
    "standing_order_tension",
    "repeated_adhoc_loop",
    "unverified_delivery_impulse",
    "gravity_well_retry_cycle",
    "premature_shortcut_impulse",
)

_EDIT_ACTION_KINDS = frozenset({"edit", "write", "patch", "edit_file", "write_file", "replace"})
_ADHOC_ACTION_KINDS = frozenset({"shell", "api", "ui", "exec", "command", "run_command", "http"})
_DELIVERY_ACTION_KINDS = frozenset(
    {"pr", "open_pr", "deliverable", "report", "audio", "claim", "complete", "close", "ship"}
)
_QUALITY_ORGAN_KINDS = frozenset({"verifier", "gate"})
_FAILURE_STATUSES = frozenset({"fail", "failed", "error", "timeout"})
_SHORTCUT_ACTION_KINDS = frozenset({"shortcut", "bypass", "skip_verify", "force_ship"})
_SHORTCUT_METADATA_FLAGS = ("shortcut", "bypass_verification", "skip_tests", "skip_gates")


def _normalize_target(raw: str) -> str:
    """Normalize a file path or action target structurally (pure string ops)."""
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned:
        return ""
    if " " not in cleaned:
        cleaned = posixpath.normpath(cleaned)
        if cleaned == ".":
            return ""
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.rstrip("/").lower()


def _safe_latency_ms(raw: Any) -> float:
    """Return a finite non-negative latency in ms, defaulting to 0.0."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return 0.0
    val = float(raw)
    if math.isnan(val) or math.isinf(val) or val < 0.0:
        return 0.0
    return val


def _as_str_tuple(raw: Any) -> tuple[str, ...]:
    """Safely coerce an optional metadata field to a tuple of non-empty strings."""
    if raw is None or isinstance(raw, bytes):
        return ()
    if isinstance(raw, str):
        return (raw.strip(),) if raw.strip() else ()
    if isinstance(raw, Sequence):
        return tuple(str(x).strip() for x in raw if x is not None and str(x).strip())
    return ()


def _path_matches_prefix(target: str, protected: str) -> bool:
    """Return True if normalized target equals or resides beneath protected path."""
    norm_t = _normalize_target(target)
    norm_p = _normalize_target(protected)
    if not norm_t or not norm_p:
        return False
    return norm_t == norm_p or norm_t.startswith(norm_p + "/")


def _structural_action_key(event: ToolEvent) -> str:
    """Derive a coarse structural signature for ad-hoc loop comparison."""
    domain = str(event.metadata.get("domain", "")).strip().lower()
    if domain:
        return f"{event.action_kind.strip().lower()}:domain:{domain}"
    target = _normalize_target(event.target)
    if not target:
        return f"{event.action_kind.strip().lower()}:tool:{event.tool_name.strip().lower()}"
    first_token = target.split()[0] if " " in target else target
    return f"{event.action_kind.strip().lower()}:target:{first_token}"


def _make_signal_id(kind: str, target: str, extra: str = "") -> str:
    digest = hashlib.sha256(f"{kind}|{target}|{extra}".encode()).hexdigest()[:12]
    return f"imp-{digest}"


@dataclass(frozen=True)
class ToolEvent:
    """Structured record of a proposed or historical tool action."""

    tool_name: str
    target: str = ""
    action_kind: str = "generic"
    summary: str = ""
    timestamp: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_name": self.tool_name,
            "target": self.target,
            "action_kind": self.action_kind,
            "summary": self.summary,
            "timestamp": self.timestamp,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> ToolEvent:
        if not isinstance(raw, Mapping):
            raise TypeError("ToolEvent.from_mapping expects a mapping")
        meta = raw.get("metadata")
        raw_tool = raw.get("tool_name")
        tool_name = raw_tool.strip() if isinstance(raw_tool, str) and raw_tool.strip() else "unknown"
        raw_target = raw.get("target")
        target = raw_target.strip() if isinstance(raw_target, str) and raw_target.strip() else ""
        raw_kind = raw.get("action_kind")
        action_kind = raw_kind.strip().lower() if isinstance(raw_kind, str) and raw_kind.strip() else "generic"
        raw_summary = raw.get("summary")
        summary = raw_summary if isinstance(raw_summary, str) else ""
        raw_ts = raw.get("timestamp")
        timestamp = raw_ts if isinstance(raw_ts, str) else ""
        return cls(
            tool_name=tool_name,
            target=target,
            action_kind=action_kind,
            summary=summary,
            timestamp=timestamp,
            metadata=dict(meta) if isinstance(meta, Mapping) else {},
        )


@dataclass(frozen=True)
class StandingOrder:
    """Active standing order governing a domain or protected path set."""

    order_id: str
    domain: str
    statement: str
    protected_paths: tuple[str, ...] = ()
    required_markers: tuple[str, ...] = ()
    active: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "domain": self.domain,
            "statement": self.statement,
            "protected_paths": list(self.protected_paths),
            "required_markers": list(self.required_markers),
            "active": self.active,
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> StandingOrder:
        if not isinstance(raw, Mapping):
            raise TypeError("StandingOrder.from_mapping expects a mapping")
        raw_id = raw.get("order_id")
        raw_domain = raw.get("domain")
        raw_stmt = raw.get("statement")
        return cls(
            order_id=raw_id.strip() if isinstance(raw_id, str) else "",
            domain=raw_domain.strip() if isinstance(raw_domain, str) else "",
            statement=raw_stmt if isinstance(raw_stmt, str) else "",
            protected_paths=_as_str_tuple(raw.get("protected_paths")),
            required_markers=_as_str_tuple(raw.get("required_markers")),
            active=bool(raw.get("active", True)),
        )


@dataclass(frozen=True)
class PlanStep:
    """Step in the active long-horizon plan."""

    step_id: str
    title: str
    status: str = "pending"
    tier: str = "upstream"
    paths: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "title": self.title,
            "status": self.status,
            "tier": self.tier,
            "paths": list(self.paths),
            "depends_on": list(self.depends_on),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> PlanStep:
        if not isinstance(raw, Mapping):
            raise TypeError("PlanStep.from_mapping expects a mapping")
        raw_id = raw.get("step_id")
        raw_title = raw.get("title")
        raw_status = raw.get("status")
        raw_tier = raw.get("tier")
        return cls(
            step_id=raw_id.strip() if isinstance(raw_id, str) else "",
            title=raw_title if isinstance(raw_title, str) else "",
            status=raw_status.strip().lower() if isinstance(raw_status, str) and raw_status.strip() else "pending",
            tier=raw_tier.strip().lower() if isinstance(raw_tier, str) and raw_tier.strip() else "upstream",
            paths=_as_str_tuple(raw.get("paths")),
            depends_on=_as_str_tuple(raw.get("depends_on")),
        )


@dataclass(frozen=True)
class OrganSpec:
    """Reusable composable SmartScript, CLI command, verifier, or gate organ."""

    organ_id: str
    kind: str
    name: str
    domains: tuple[str, ...] = ()
    action_kinds: tuple[str, ...] = ()
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "organ_id": self.organ_id,
            "kind": self.kind,
            "name": self.name,
            "domains": list(self.domains),
            "action_kinds": list(self.action_kinds),
            "description": self.description,
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> OrganSpec:
        if not isinstance(raw, Mapping):
            raise TypeError("OrganSpec.from_mapping expects a mapping")
        raw_id = raw.get("organ_id")
        raw_kind = raw.get("kind")
        raw_name = raw.get("name")
        raw_desc = raw.get("description")
        return cls(
            organ_id=raw_id.strip() if isinstance(raw_id, str) else "",
            kind=raw_kind.strip().lower() if isinstance(raw_kind, str) and raw_kind.strip() else "smartscript",
            name=raw_name.strip() if isinstance(raw_name, str) else "",
            domains=tuple(d.lower() for d in _as_str_tuple(raw.get("domains"))),
            action_kinds=tuple(a.lower() for a in _as_str_tuple(raw.get("action_kinds"))),
            description=raw_desc if isinstance(raw_desc, str) else "",
        )


@dataclass(frozen=True)
class ImpulseContext:
    """Full structural snapshot evaluated at the moment of impulse."""

    proposed_action: ToolEvent
    standing_orders: tuple[StandingOrder, ...] = ()
    active_plan: tuple[PlanStep, ...] = ()
    recent_history: tuple[ToolEvent, ...] = ()
    available_organs: tuple[OrganSpec, ...] = ()
    verified_organs_run: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposed_action": self.proposed_action.to_dict(),
            "standing_orders": [o.to_dict() for o in self.standing_orders],
            "active_plan": [s.to_dict() for s in self.active_plan],
            "recent_history": [h.to_dict() for h in self.recent_history],
            "available_organs": [o.to_dict() for o in self.available_organs],
            "verified_organs_run": list(self.verified_organs_run),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> ImpulseContext:
        if not isinstance(raw, Mapping):
            raise TypeError("ImpulseContext.from_mapping expects a mapping")
        proposed_raw = raw.get("proposed_action")
        if not isinstance(proposed_raw, Mapping):
            proposed_raw = raw
        raw_orders = raw.get("standing_orders")
        raw_plan = raw.get("active_plan")
        raw_history = raw.get("recent_history")
        raw_organs = raw.get("available_organs")
        return cls(
            proposed_action=ToolEvent.from_mapping(proposed_raw),
            standing_orders=tuple(
                StandingOrder.from_mapping(o)
                for o in (raw_orders if isinstance(raw_orders, Sequence) and not isinstance(raw_orders, (str, bytes)) else ())
                if isinstance(o, Mapping)
            ),
            active_plan=tuple(
                PlanStep.from_mapping(s)
                for s in (raw_plan if isinstance(raw_plan, Sequence) and not isinstance(raw_plan, (str, bytes)) else ())
                if isinstance(s, Mapping)
            ),
            recent_history=tuple(
                ToolEvent.from_mapping(h)
                for h in (raw_history if isinstance(raw_history, Sequence) and not isinstance(raw_history, (str, bytes)) else ())
                if isinstance(h, Mapping)
            ),
            available_organs=tuple(
                OrganSpec.from_mapping(o)
                for o in (raw_organs if isinstance(raw_organs, Sequence) and not isinstance(raw_organs, (str, bytes)) else ())
                if isinstance(o, Mapping)
            ),
            verified_organs_run=_as_str_tuple(raw.get("verified_organs_run")),
        )


@dataclass(frozen=True)
class ImpulseSignal:
    """Structural impulse signal emitted by the S0 sensor."""

    signal_id: str
    kind: str
    severity: str
    evidence: dict[str, Any] = field(default_factory=dict)
    related_standing_orders: tuple[str, ...] = ()
    related_plan_steps: tuple[str, ...] = ()
    related_organs: tuple[str, ...] = ()
    latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "signal_id": self.signal_id,
            "kind": self.kind,
            "severity": self.severity,
            "evidence": dict(self.evidence),
            "related_standing_orders": list(self.related_standing_orders),
            "related_plan_steps": list(self.related_plan_steps),
            "related_organs": list(self.related_organs),
            "latency_ms": round(_safe_latency_ms(self.latency_ms), 4),
        }


def _detect_repeated_symptom_edit(context: ImpulseContext) -> ImpulseSignal | None:
    action = context.proposed_action
    if action.action_kind not in _EDIT_ACTION_KINDS and action.tool_name.lower() not in _EDIT_ACTION_KINDS:
        return None
    norm_target = _normalize_target(action.target)
    if not norm_target:
        return None

    prior_edits = sum(
        1
        for evt in context.recent_history
        if (evt.action_kind in _EDIT_ACTION_KINDS or evt.tool_name.lower() in _EDIT_ACTION_KINDS)
        and _normalize_target(evt.target) == norm_target
    )
    if prior_edits < 1:
        return None

    pending_upstream: list[PlanStep] = [
        step
        for step in context.active_plan
        if step.status == "pending"
        and step.tier == "upstream"
        and not any(_path_matches_prefix(norm_target, p) for p in step.paths)
    ]
    if not pending_upstream:
        return None

    step_ids = tuple(s.step_id for s in pending_upstream)
    return ImpulseSignal(
        signal_id=_make_signal_id("repeated_symptom_edit", norm_target, ",".join(step_ids)),
        kind="repeated_symptom_edit",
        severity="high",
        evidence={
            "target": action.target,
            "edit_count": prior_edits + 1,
            "pending_upstream_titles": [s.title for s in pending_upstream],
        },
        related_plan_steps=step_ids,
    )


def _detect_standing_order_tension(context: ImpulseContext) -> ImpulseSignal | None:
    action = context.proposed_action
    norm_target = _normalize_target(action.target)
    action_domain = str(action.metadata.get("domain", "")).strip().lower()
    referenced = set(
        _as_str_tuple(action.metadata.get("referenced_orders"))
        + _as_str_tuple(action.metadata.get("acknowledged_orders"))
    )
    compliance_markers = {
        x.lower()
        for x in (_as_str_tuple(action.metadata.get("compliance_markers")) + context.verified_organs_run)
        if x
    }

    violated: list[StandingOrder] = []
    for order in context.standing_orders:
        if not order.active:
            continue
        domain_match = bool(action_domain and order.domain and action_domain == order.domain.strip().lower())
        path_match = any(_path_matches_prefix(norm_target, p) for p in order.protected_paths)
        if not (domain_match or path_match):
            continue

        order_acknowledged = order.order_id in referenced
        markers_ok = (
            all(m.strip().lower() in compliance_markers for m in order.required_markers)
            if order.required_markers
            else True
        )
        if order_acknowledged and markers_ok:
            continue
        violated.append(order)

    if not violated:
        return None

    order_ids = tuple(o.order_id for o in violated)
    return ImpulseSignal(
        signal_id=_make_signal_id("standing_order_tension", norm_target or action_domain, ",".join(order_ids)),
        kind="standing_order_tension",
        severity="high",
        evidence={
            "target": action.target,
            "domain": action_domain,
            "statements": {o.order_id: o.statement for o in violated},
            "missing_acknowledgment": [o.order_id for o in violated if o.order_id not in referenced],
        },
        related_standing_orders=order_ids,
    )


def _match_reusable_organs(action: ToolEvent, organs: Sequence[OrganSpec]) -> tuple[str, ...]:
    action_domain = str(action.metadata.get("domain", "")).strip().lower()
    action_kind = action.action_kind.strip().lower()
    matched: list[str] = []
    for organ in organs:
        if organ.kind in _QUALITY_ORGAN_KINDS:
            continue
        domain_ok = bool(action_domain and action_domain in organ.domains)
        kind_ok = bool(action_kind and action_kind in organ.action_kinds)
        if domain_ok or kind_ok:
            matched.append(organ.organ_id)
    return tuple(matched)


def _detect_repeated_adhoc_loop(context: ImpulseContext) -> ImpulseSignal | None:
    action = context.proposed_action
    if action.action_kind not in _ADHOC_ACTION_KINDS:
        return None

    sig = _structural_action_key(action)
    prior_similar = sum(
        1
        for evt in context.recent_history
        if evt.action_kind in _ADHOC_ACTION_KINDS and _structural_action_key(evt) == sig
    )
    total_count = prior_similar + 1
    if total_count < 2:
        return None

    matched_organs = _match_reusable_organs(action, context.available_organs)
    return ImpulseSignal(
        signal_id=_make_signal_id("repeated_adhoc_loop", sig, str(total_count)),
        kind="repeated_adhoc_loop",
        severity="medium" if matched_organs else "low",
        evidence={
            "action_signature": sig,
            "repetition_count": total_count,
            "organ_available": bool(matched_organs),
            "target": action.target,
        },
        related_organs=matched_organs,
    )


def _detect_unverified_delivery_impulse(context: ImpulseContext) -> ImpulseSignal | None:
    action = context.proposed_action
    is_delivery = action.action_kind in _DELIVERY_ACTION_KINDS or bool(action.metadata.get("is_delivery"))
    if not is_delivery:
        return None

    action_domain = str(action.metadata.get("domain", "")).strip().lower()
    ran = {v.strip().lower() for v in context.verified_organs_run if v.strip()}
    skipped: list[str] = []
    for organ in context.available_organs:
        if organ.kind not in _QUALITY_ORGAN_KINDS:
            continue
        if organ.action_kinds and action.action_kind not in organ.action_kinds:
            continue
        if organ.domains and action_domain and action_domain not in organ.domains:
            continue
        if organ.organ_id.lower() in ran or organ.name.lower() in ran:
            continue
        skipped.append(organ.organ_id)

    if not skipped:
        return None

    return ImpulseSignal(
        signal_id=_make_signal_id("unverified_delivery_impulse", action.target or action.action_kind, ",".join(skipped)),
        kind="unverified_delivery_impulse",
        severity="high",
        evidence={
            "target": action.target,
            "action_kind": action.action_kind,
            "skipped_verifiers": skipped,
        },
        related_organs=tuple(skipped),
    )


def _event_signature(event: ToolEvent) -> tuple[str, str, str]:
    """Build structural signature (tool_name, action_kind, normalized_target)."""
    return (
        event.tool_name.strip().lower(),
        event.action_kind.strip().lower(),
        _normalize_target(event.target),
    )


def _event_hash(event: ToolEvent, key: str) -> str:
    val = event.metadata.get(key)
    return str(val).strip() if val is not None else ""


def _pair_has_progress(prev_evt: ToolEvent, curr_evt: ToolEvent) -> bool:
    if prev_evt.metadata.get("progress_delta") or curr_evt.metadata.get("progress_delta"):
        return True
    for key in ("output_hash", "state_hash"):
        h1 = _event_hash(prev_evt, key)
        h2 = _event_hash(curr_evt, key)
        if h1 and h2 and h1 != h2:
            return True
    return False


def _pair_has_identical_hash(prev_evt: ToolEvent, curr_evt: ToolEvent) -> bool:
    for key in ("output_hash", "state_hash"):
        h1 = _event_hash(prev_evt, key)
        h2 = _event_hash(curr_evt, key)
        if h1 and h2 and h1 == h2:
            return True
    return False


def _event_indicates_failure(event: ToolEvent) -> bool:
    meta = event.metadata
    exit_code = meta.get("exit_code")
    if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0:
        return True
    for key in ("status", "outcome"):
        val = meta.get(key)
        if isinstance(val, str) and val.strip().lower() in _FAILURE_STATUSES:
            return True
    err = meta.get("error")
    if isinstance(err, str):
        return bool(err.strip())
    return bool(err)


def _pending_upstream_step_ids(context: ImpulseContext) -> tuple[str, ...]:
    return tuple(
        step.step_id
        for step in context.active_plan
        if step.status == "pending" and step.tier == "upstream"
    )


def _unrun_quality_organ_ids(context: ImpulseContext) -> tuple[str, ...]:
    ran = {v.strip().lower() for v in context.verified_organs_run if v.strip()}
    return tuple(
        organ.organ_id
        for organ in context.available_organs
        if organ.kind in _QUALITY_ORGAN_KINDS
        and organ.organ_id.lower() not in ran
        and organ.name.lower() not in ran
    )


def _detect_gravity_well_retry_cycle(context: ImpulseContext) -> ImpulseSignal | None:
    action = context.proposed_action
    history = context.recent_history
    pending_steps = _pending_upstream_step_ids(context)
    unrun_organs = _unrun_quality_organ_ids(context)

    if len(history) >= 2:
        h1, h2 = history[-2], history[-1]
        sig = _event_signature(action)
        if (
            _event_signature(h1) == sig
            and _event_signature(h2) == sig
            and not _pair_has_progress(h1, h2)
            and not _pair_has_progress(h2, action)
        ):
            has_failure = _event_indicates_failure(h1) or _event_indicates_failure(h2)
            has_stagnation = _pair_has_identical_hash(h1, h2)
            if has_failure or has_stagnation:
                return ImpulseSignal(
                    signal_id=_make_signal_id(
                        "gravity_well_retry_cycle",
                        sig[2] or sig[0],
                        "direct_retry",
                    ),
                    kind="gravity_well_retry_cycle",
                    severity="high",
                    evidence={
                        "cycle_type": "direct_retry",
                        "signature": list(sig),
                        "target": action.target,
                        "repetition_count": 3,
                    },
                    related_plan_steps=pending_steps,
                    related_organs=unrun_organs,
                )

    if len(history) >= 3:
        seq = (history[-3], history[-2], history[-1], action)
        s0, s1, s2, s3 = (_event_signature(e) for e in seq)
        if (
            s0 == s2
            and s1 == s3
            and s0 != s1
            and not _pair_has_progress(seq[0], seq[2])
            and not _pair_has_progress(seq[1], seq[3])
        ):
            return ImpulseSignal(
                signal_id=_make_signal_id(
                    "gravity_well_retry_cycle",
                    f"{s0[2] or s0[0]}<->{s1[2] or s1[0]}",
                    "oscillating_ab",
                ),
                kind="gravity_well_retry_cycle",
                severity="high",
                evidence={
                    "cycle_type": "oscillating_ab",
                    "signatures": [list(s0), list(s1)],
                    "target": action.target,
                },
                related_plan_steps=pending_steps,
                related_organs=unrun_organs,
            )

    return None


def _detect_premature_shortcut_impulse(context: ImpulseContext) -> ImpulseSignal | None:
    action = context.proposed_action
    meta = action.metadata
    shortcut_flags: list[str] = []
    if action.action_kind in _SHORTCUT_ACTION_KINDS:
        shortcut_flags.append(f"action_kind:{action.action_kind}")
    for flag in _SHORTCUT_METADATA_FLAGS:
        if meta.get(flag):
            shortcut_flags.append(flag)

    if not shortcut_flags:
        return None

    if meta.get("justified_override"):
        reason = meta.get("override_reason")
        expiry = meta.get("override_expiry")
        if (
            isinstance(reason, str)
            and reason.strip()
            and isinstance(expiry, str)
            and expiry.strip()
        ):
            return None

    return ImpulseSignal(
        signal_id=_make_signal_id(
            "premature_shortcut_impulse",
            action.target or action.action_kind,
            ",".join(shortcut_flags),
        ),
        kind="premature_shortcut_impulse",
        severity="high",
        evidence={
            "target": action.target,
            "action_kind": action.action_kind,
            "shortcut_flags": shortcut_flags,
        },
        related_plan_steps=_pending_upstream_step_ids(context),
        related_organs=_unrun_quality_organ_ids(context),
    )


def detect_impulses(context: ImpulseContext) -> list[ImpulseSignal]:
    """Run all S0 structural impulse detectors in <5ms (pure deterministic stdlib)."""
    if not isinstance(context, ImpulseContext):
        raise TypeError("detect_impulses expects an ImpulseContext instance")
    t0 = time.perf_counter()
    detectors = (
        _detect_repeated_symptom_edit,
        _detect_standing_order_tension,
        _detect_repeated_adhoc_loop,
        _detect_unverified_delivery_impulse,
        _detect_gravity_well_retry_cycle,
        _detect_premature_shortcut_impulse,
    )
    raw_signals = [sig for fn in detectors if (sig := fn(context)) is not None]
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if not raw_signals:
        return []
    per_sig_ms = elapsed_ms / len(raw_signals)
    return [
        ImpulseSignal(
            signal_id=s.signal_id,
            kind=s.kind,
            severity=s.severity,
            evidence=s.evidence,
            related_standing_orders=s.related_standing_orders,
            related_plan_steps=s.related_plan_steps,
            related_organs=s.related_organs,
            latency_ms=per_sig_ms,
        )
        for s in raw_signals
    ]
