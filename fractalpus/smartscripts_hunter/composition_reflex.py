"""Autonomic in-the-moment 'Step Back From Your Fan' Composition Reflex.

Evaluates active tool/wave/turn event windows mid-flight:
1. Reuse Existing: matches active intent against registered composable tools.
2. Extract Composable Component Now: when >= ``min_pattern_count`` similar or
   parallelizable patterns appear, computes amortization VoI and runs a Jev
   1.16.0 3-outcome gate (``act`` / ``escalate`` / ``hold``).
   - ``act`` -> synthesizes a DRY, parameterized, nested ``smartscript.v2`` DAG
     blending deterministic code + uncapped OpenRouter DeepSeek V4.1-1214
     ``:floor`` (``provider.sort="price"``, zero caps) + calibrated Jev 1.16.0
     decision node, registers it in ``ComposableRegistry``, and returns
     ``action="compose_now"``.
   - ``escalate`` -> returns ``action="escalate_dag"`` with blueprint.
   - ``hold`` -> returns ``action="hold_ad_hoc"``.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_INPUT_USD_PER_1M,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
    OPENROUTER_ENDPOINT,
)
from fractalpus.smartscripts_hunter.airgap import (
    ensure_git_info_exclude,
    is_within_repo,
    scrub_structure,
)
from fractalpus.smartscripts_hunter.registry import (
    ComposableRegistry,
    ComposableTool,
    canonical_digest,
)

OPENROUTER_FLOOR_MODEL: str = f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:floor"
SS31_INTERVENTIONS_RELPATH = Path(".ops") / "smartscripts_hunter" / "ss31_interventions.jsonl"

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _slugify(value: str, *, max_len: int = 48) -> str:
    slug = _SLUG_RE.sub("-", value.lower()).strip("-")
    if not slug:
        return "pattern"
    return slug[:max_len].strip("-") or "pattern"


@dataclass(frozen=True)
class ToolEvent:
    """Normalized telemetry event observed mid-flight from a tool or swarm fan-out."""

    tool: str
    action: str = ""
    pattern_key: str = ""
    args_summary: str = ""
    inputs: dict[str, Any] = field(default_factory=dict)
    outputs: dict[str, Any] = field(default_factory=dict)
    duration_ms: float = 0.0
    llm_tokens_est: int = 0
    parallel_group: str = ""
    timestamp: str = ""
    repo_root: str = ""

    def normalized_pattern_key(self) -> str:
        if self.pattern_key.strip():
            return _slugify(self.pattern_key)
        basis = f"{self.tool}:{self.action or self.args_summary}"
        return _slugify(basis)

    def intent_text(self) -> str:
        parts = [self.tool, self.action, self.pattern_key, self.args_summary]
        return " ".join(p for p in parts if p).strip()

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ToolEvent:
        return cls(
            tool=str(raw.get("tool", "unknown")),
            action=str(raw.get("action", "")),
            pattern_key=str(raw.get("pattern_key", "")),
            args_summary=str(raw.get("args_summary", "")),
            inputs=dict(raw.get("inputs") or {}),
            outputs=dict(raw.get("outputs") or {}),
            duration_ms=float(raw.get("duration_ms", 0.0) or 0.0),
            llm_tokens_est=int(raw.get("llm_tokens_est", 0) or 0),
            parallel_group=str(raw.get("parallel_group", "")),
            timestamp=str(raw.get("timestamp", "")),
            repo_root=str(raw.get("repo_root", "")),
        )


@dataclass
class ReflexDecision:
    """Structured decision emitted by :func:`evaluate_window`."""

    action: str  # "reuse_existing" | "compose_now" | "escalate_dag" | "hold_ad_hoc"
    gate_outcome: str  # "act" | "escalate" | "hold"
    reason: str
    pattern_key: str = ""
    match_count: int = 0
    amortization_voi: dict[str, Any] = field(default_factory=dict)
    matched_tool_id: str | None = None
    invocation: str | None = None
    synthesized_tool: dict[str, Any] | None = None
    jev_gate_receipt: dict[str, Any] = field(default_factory=dict)
    nested_dag: dict[str, Any] | None = None
    gravity_well_challenge: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "gate_outcome": self.gate_outcome,
            "reason": self.reason,
            "pattern_key": self.pattern_key,
            "match_count": self.match_count,
            "amortization_voi": self.amortization_voi,
            "matched_tool_id": self.matched_tool_id,
            "invocation": self.invocation,
            "synthesized_tool": self.synthesized_tool,
            "jev_gate_receipt": self.jev_gate_receipt,
            "nested_dag": self.nested_dag,
            "gravity_well_challenge": self.gravity_well_challenge,
        }


def _build_gravity_well_challenge(
    *,
    action: str,
    target: str,
    invocation: str,
    match_count: int,
) -> dict[str, Any]:
    """Build a structured Forced Metacognition @ Moment of Impulse challenge."""
    return {
        "active": True,
        "kind": "forced_metacognition_gravity_well",
        "action": action,
        "target": target,
        "match_count": match_count,
        "suggested_invocation": invocation,
        "required_response": "pivot_or_justified_override",
        "allowed_options": ["pivot_to_tool", "justified_override"],
        "override_schema": {"required": ["reason", "expiry"]},
        "ss31_telemetry_path": str(SS31_INTERVENTIONS_RELPATH),
        "prompt": (
            f"GRAVITY WELL [{action}]: Detected '{target}' ({match_count}x). "
            f"Either pivot now to `{invocation}` OR record a falsifiable "
            "`justified_override` with explicit `reason` and `expiry`."
        ),
    }


def _append_ss31_intervention(repo_root: Path, record: Mapping[str, Any]) -> Path:
    root = repo_root.resolve()
    ensure_git_info_exclude(root)
    target = (root / SS31_INTERVENTIONS_RELPATH).resolve()
    if not is_within_repo(target, root):
        raise ValueError(f"Refusing to write SS-31 telemetry outside repo_root: {target}")
    clean, _ = scrub_structure(dict(record))
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(clean, sort_keys=True) + "\n")
    return target


def record_gravity_well_response(
    repo_root: Path,
    decision: ReflexDecision,
    *,
    response: str,
    reason: str = "",
    expiry: str = "",
) -> dict[str, Any]:
    """Record a forced-metacognition response into ``SS-31`` intervention telemetry.

    Fails closed when ``response == "justified_override"`` lacks ``reason`` or ``expiry``.
    """
    if response not in {"pivot_to_tool", "justified_override"}:
        raise ValueError(f"Invalid gravity-well response: {response!r}")
    if response == "justified_override" and (not reason.strip() or not expiry.strip()):
        raise ValueError("justified_override requires non-empty falsifiable 'reason' and 'expiry'.")
    entry = {
        "schema_version": "ss31_gravity_well_intervention.v1",
        "action": decision.action,
        "target": decision.matched_tool_id or decision.pattern_key,
        "pattern_key": decision.pattern_key,
        "match_count": decision.match_count,
        "response": response,
        "prevented_adhoc_repeat": response == "pivot_to_tool",
        "reason": reason.strip(),
        "expiry": expiry.strip(),
    }
    path = _append_ss31_intervention(repo_root, entry)
    return {**entry, "telemetry_path": str(path)}


def compute_amortization_voi(
    events: Sequence[ToolEvent],
    *,
    expected_future_runs: int = 4,
    synthesis_overhead_ms: float = 400.0,
) -> dict[str, Any]:
    """Compute deterministic amortization Value-of-Information for extracting a tool."""
    count = len(events)
    if count == 0:
        return {
            "event_count": 0,
            "avg_duration_ms": 0.0,
            "projected_adhoc_ms": 0.0,
            "projected_composed_ms": 0.0,
            "net_time_saved_ms": 0.0,
            "estimated_floor_cost_usd": 0.0,
            "positive_voi": False,
        }
    total_ms = sum(max(0.0, e.duration_ms) for e in events)
    avg_ms = total_ms / count if total_ms > 0 else 250.0
    total_tokens = sum(max(0, e.llm_tokens_est) for e in events)
    # Composed tool executes deterministically + optional :floor S2 + Jev S1
    projected_runs = count + max(1, expected_future_runs)
    adhoc_ms = avg_ms * projected_runs
    per_composed_run_ms = avg_ms * 0.35
    composed_ms = synthesis_overhead_ms + (per_composed_run_ms * projected_runs)
    net_saved_ms = adhoc_ms - composed_ms
    # Honest OpenRouter DeepSeek V4.1-1214 :floor cost estimate ($0.02 / 1M in)
    est_tokens = max(total_tokens, 500 * count)
    floor_cost_usd = (est_tokens / 1_000_000.0) * OPENROUTER_DEEPSEEK_V41_1214_INPUT_USD_PER_1M
    positive = (count >= 2) and (net_saved_ms > 0 or count >= 3)
    return {
        "event_count": count,
        "avg_duration_ms": round(avg_ms, 2),
        "projected_runs": projected_runs,
        "projected_adhoc_ms": round(adhoc_ms, 2),
        "projected_composed_ms": round(composed_ms, 2),
        "net_time_saved_ms": round(net_saved_ms, 2),
        "estimated_floor_cost_usd": round(floor_cost_usd, 8),
        "pricing_basis": f"{OPENROUTER_FLOOR_MODEL} (${OPENROUTER_DEEPSEEK_V41_1214_INPUT_USD_PER_1M}/1M in)",
        "positive_voi": positive,
    }


def _default_jev_gate_decider(
    pattern_key: str,
    cluster: Sequence[ToolEvent],
    voi: Mapping[str, Any],
) -> dict[str, Any]:
    """Deterministic offline 3-outcome fallback matching the hosted Jev 1.16.0 gate contract."""
    count = len(cluster)
    unique_tools = len({e.tool for e in cluster})
    has_parallel = any(bool(e.parallel_group) for e in cluster)
    if unique_tools >= 4 and count >= 4:
        outcome = "escalate"
        confidence = 0.78
        reason = "complex_multi_tool_fanout_requires_dag_proposal"
    elif voi.get("positive_voi") and (count >= 2 or has_parallel):
        outcome = "act"
        confidence = min(0.96, 0.72 + 0.06 * count)
        reason = "recurring_pattern_positive_amortization_voi"
    else:
        outcome = "hold"
        confidence = 0.65
        reason = "insufficient_repetition_or_voi"
    return {
        "model": HOSTED_JEV_MODEL_ID,
        "endpoint": HOSTED_JEV_ENDPOINT,
        "mode": "deterministic_offline_fallback",
        "gate_outcome": outcome,
        "confidence": round(confidence, 4),
        "reason": reason,
        "pattern_key": pattern_key,
        "wire_type": "choice",
        "options": ["act", "escalate", "hold"],
    }


def build_hybrid_smartscript_v2(
    tool_id: str,
    description: str,
    pattern_key: str,
    *,
    input_schema: dict[str, Any] | None = None,
    output_schema: dict[str, Any] | None = None,
    compose_refs: Sequence[str] = (),
    jev_questions: Sequence[dict[str, Any]] | None = None,
    s2_prompt: str | None = None,
) -> dict[str, Any]:
    """Build a valid, uncapped ``smartscript.v2`` Hybrid DAG blending det + :floor S2 + Jev 1.16.0."""
    in_schema = input_schema or {
        "type": "object",
        "properties": {"target": {"type": "string"}, "context": {"type": "object"}},
        "required": ["target"],
    }
    out_schema = output_schema or {
        "type": "object",
        "properties": {
            "result": {"type": "object"},
            "decision": {"type": "string"},
            "confidence": {"type": "number"},
        },
        "required": ["result", "decision"],
    }

    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, str]] = []
    prev_id: str | None = None

    # 1. Optional recursive composition call nodes (Tool A -> Tool B -> Tool C)
    for idx, ref in enumerate(compose_refs):
        call_id = f"call_dep_{idx + 1}"
        nodes.append(
            {
                "id": call_id,
                "kind": "call",
                "ref": ref,
                "inputs": {"target": "$input.target", "context": "$input.context"},
            }
        )
        if prev_id is not None:
            edges.append({"from": prev_id, "to": call_id})
        prev_id = call_id

    # 2. Deterministic programmatic node (Python/Blood/repo-native)
    det_id = "det_prepare"
    nodes.append(
        {
            "id": det_id,
            "kind": "det",
            "command": "python -B -m fractalpus.smartscripts_hunter.runtime_exec",
            "args": {"pattern_key": pattern_key, "target": "$input.target"},
            "outputs": ["prepared_state"],
        }
    )
    if prev_id is not None:
        edges.append({"from": prev_id, "to": det_id})
    prev_id = det_id

    # 3. Uncapped OpenRouter DeepSeek V4.1-1214 :floor S2 reasoning node (ZERO caps!)
    s2_id = "s2_floor_reason"
    nodes.append(
        {
            "id": s2_id,
            "kind": "embedded_s2",
            "endpoint": OPENROUTER_ENDPOINT,
            "model": OPENROUTER_FLOOR_MODEL,
            "provider": {"sort": "price"},
            "output_mode": "json_object",
            "fallback": "hold",
            "prompt": s2_prompt
            or f"Analyze prepared_state for reusable pattern '{pattern_key}' and return structured JSON.",
            "inputs": {"state": f"${det_id}.prepared_state"},
            "outputs": ["proposal_json"],
        }
    )
    edges.append({"from": prev_id, "to": s2_id})
    prev_id = s2_id

    # 4. Calibrated hosted Jev 1.16.0 decision node (G9 compliant: no clock/timer triggers!)
    questions = list(jev_questions) if jev_questions else [
        {
            "id": "should_apply",
            "type": "noul",
            "instructions": f"Is the proposed output for '{pattern_key}' safe, grounded, and ready to execute?",
            "criteria": {
                "true": "Output matches the input target, preserves invariants, and introduces no destructive side effects.",
                "false": "Output is ambiguous, unsafe, incomplete, or unsupported by evidence.",
            },
            "threshold": 0.72,
        }
    ]
    jev_id = "jev_s1_gate"
    nodes.append(
        {
            "id": jev_id,
            "kind": "jev_s1",
            "model": HOSTED_JEV_MODEL_ID,
            "endpoint": HOSTED_JEV_ENDPOINT,
            "trigger": "on_artifact",
            "questions": questions,
            "inputs": {"state": f"${s2_id}.proposal_json"},
            "outputs": ["decision", "confidence"],
        }
    )
    edges.append({"from": prev_id, "to": jev_id})

    dag = {
        "schema_version": "smartscript.v2",
        "dag_id": tool_id,
        "description": description,
        "pattern_key": pattern_key,
        "input_schema": in_schema,
        "output_schema": out_schema,
        "composes": list(compose_refs),
        "nodes": nodes,
        "edges": edges,
    }
    dag["content_hash"] = canonical_digest(dag)
    return dag


def _cluster_events(events: Sequence[ToolEvent]) -> list[tuple[str, list[ToolEvent]]]:
    groups: dict[str, list[ToolEvent]] = defaultdict(list)
    for ev in events:
        groups[ev.normalized_pattern_key()].append(ev)
    # Also detect parallel fan-outs sharing the same parallel_group even with minor action wording drift
    parallel_groups: dict[str, list[ToolEvent]] = defaultdict(list)
    for ev in events:
        if ev.parallel_group:
            parallel_groups[f"{_slugify(ev.tool)}-{_slugify(ev.parallel_group)}"].append(ev)
    for pg_key, pg_events in parallel_groups.items():
        if len(pg_events) > len(groups.get(pg_key, ())):
            groups[pg_key] = pg_events
    ranked = sorted(groups.items(), key=lambda item: (-len(item[1]), item[0]))
    return ranked


def _infer_input_schema(cluster: Sequence[ToolEvent]) -> dict[str, Any]:
    key_counts: Counter[str] = Counter()
    for ev in cluster:
        for k in ev.inputs:
            key_counts[str(k)] += 1
    props: dict[str, Any] = {"target": {"type": "string"}}
    for key, _ in key_counts.most_common(8):
        if key != "target":
            props[key] = {"type": "string"}
    return {"type": "object", "properties": props, "required": sorted(props.keys())[:1]}


def evaluate_window(
    events: Sequence[ToolEvent],
    *,
    repo_root: Path,
    registry: ComposableRegistry | None = None,
    jev_decider: Callable[[str, Sequence[ToolEvent], Mapping[str, Any]], Mapping[str, Any]] | None = None,
    min_pattern_count: int = 2,
    auto_register: bool = True,
) -> ReflexDecision:
    """Evaluate a mid-flight telemetry window and return an autonomic reflex decision."""
    reg = registry or ComposableRegistry(repo_root)
    if not events:
        return ReflexDecision(
            action="hold_ad_hoc",
            gate_outcome="hold",
            reason="empty_event_window",
            match_count=0,
        )

    # (a) Reuse Existing: check if any registered composable tool matches active intent
    combined_intent = " ".join(e.intent_text() for e in events[:5])
    matched = reg.find_matching(combined_intent)
    if matched is not None:
        tool, score = matched
        challenge = _build_gravity_well_challenge(
            action="reuse_existing",
            target=tool.tool_id,
            invocation=tool.invocation_template,
            match_count=len(events),
        )
        _append_ss31_intervention(
            repo_root,
            {
                "schema_version": "ss31_gravity_well_intervention.v1",
                "action": "reuse_existing",
                "target": tool.tool_id,
                "pattern_key": events[0].normalized_pattern_key(),
                "match_count": len(events),
                "response": "challenge_emitted",
                "prevented_adhoc_repeat": True,
            },
        )
        return ReflexDecision(
            action="reuse_existing",
            gate_outcome="act",
            reason=f"existing_composable_tool_matched (score={score})",
            pattern_key=events[0].normalized_pattern_key(),
            match_count=len(events),
            matched_tool_id=tool.tool_id,
            invocation=tool.invocation_template,
            jev_gate_receipt={
                "model": HOSTED_JEV_MODEL_ID,
                "mode": "registry_reuse_fast_path",
                "match_score": score,
            },
            gravity_well_challenge=challenge,
        )

    # (b) Detect repeating / parallelizable patterns
    ranked = _cluster_events(events)
    top_key, top_cluster = ranked[0]
    if len(top_cluster) < max(2, min_pattern_count):
        return ReflexDecision(
            action="hold_ad_hoc",
            gate_outcome="hold",
            reason="below_repetition_threshold",
            pattern_key=top_key,
            match_count=len(top_cluster),
            amortization_voi=compute_amortization_voi(top_cluster),
        )

    voi = compute_amortization_voi(top_cluster)
    decider = jev_decider or _default_jev_gate_decider
    gate_receipt = dict(decider(top_key, top_cluster, voi))
    gate_outcome = str(gate_receipt.get("gate_outcome", "hold")).lower()
    if gate_outcome not in {"act", "escalate", "hold"}:
        gate_outcome = "hold"

    if gate_outcome == "hold":
        return ReflexDecision(
            action="hold_ad_hoc",
            gate_outcome="hold",
            reason=str(gate_receipt.get("reason", "jev_gate_held")),
            pattern_key=top_key,
            match_count=len(top_cluster),
            amortization_voi=voi,
            jev_gate_receipt=gate_receipt,
        )

    # Check if an existing tool can be nested as a dependency inside this new tool
    compose_refs: list[str] = []
    for existing in reg.list_tools():
        if existing.status != "active":
            continue
        if existing.tool_id != f"reflex-{top_key}" and any(
            tok in top_key for tok in _TOKEN_RE.findall(existing.tool_id) if len(tok) >= 4
        ):
            compose_refs.append(existing.immutable_ref)
            break

    short_hash = hashlib.sha256(top_key.encode("utf-8")).hexdigest()[:6]
    tool_id = f"reflex-{top_key[:32]}-{short_hash}"
    input_schema = _infer_input_schema(top_cluster)
    output_schema = {
        "type": "object",
        "properties": {
            "result": {"type": "object"},
            "decision": {"type": "string"},
            "confidence": {"type": "number"},
        },
        "required": ["result", "decision"],
    }
    description = (
        f"Autonomically extracted composable workflow for '{top_key}' "
        f"(observed {len(top_cluster)}x across {sorted({e.tool for e in top_cluster})})."
    )
    dag = build_hybrid_smartscript_v2(
        tool_id,
        description,
        top_key,
        input_schema=input_schema,
        output_schema=output_schema,
        compose_refs=tuple(compose_refs),
    )

    if gate_outcome == "escalate":
        return ReflexDecision(
            action="escalate_dag",
            gate_outcome="escalate",
            reason=str(gate_receipt.get("reason", "jev_gate_escalated_to_dag")),
            pattern_key=top_key,
            match_count=len(top_cluster),
            amortization_voi=voi,
            jev_gate_receipt=gate_receipt,
            nested_dag=dag,
        )

    tool = ComposableTool(
        tool_id=tool_id,
        description=description,
        input_schema=input_schema,
        output_schema=output_schema,
        dag=dag,
        tags=tuple(sorted(set(_TOKEN_RE.findall(top_key.replace("-", " "))[:6]))),
        composes=tuple(compose_refs),
        source="composition_reflex",
        lineage=(f"pattern:{top_key}", f"count:{len(top_cluster)}"),
        metrics={"observed_count": len(top_cluster), "voi": voi},
    )
    if auto_register:
        reg.register(tool, allow_overwrite=True)

    challenge = _build_gravity_well_challenge(
        action="compose_now",
        target=tool.tool_id,
        invocation=tool.invocation_template,
        match_count=len(top_cluster),
    )
    _append_ss31_intervention(
        repo_root,
        {
            "schema_version": "ss31_gravity_well_intervention.v1",
            "action": "compose_now",
            "target": tool.tool_id,
            "pattern_key": top_key,
            "match_count": len(top_cluster),
            "response": "challenge_emitted",
            "prevented_adhoc_repeat": True,
        },
    )
    return ReflexDecision(
        action="compose_now",
        gate_outcome="act",
        reason=str(gate_receipt.get("reason", "composed_and_registered")),
        pattern_key=top_key,
        match_count=len(top_cluster),
        amortization_voi=voi,
        matched_tool_id=tool.tool_id,
        invocation=tool.invocation_template,
        synthesized_tool=tool.to_dict(),
        jev_gate_receipt=gate_receipt,
        nested_dag=dag,
        gravity_well_challenge=challenge,
    )
