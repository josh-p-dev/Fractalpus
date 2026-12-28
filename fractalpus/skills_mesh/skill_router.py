"""Hybrid S0 + Jev 1.16 autonomic next-capability router (#3496, D1-E6-S04).

Routes completed capability artifacts, graph edges, and live repository signals
to the highest-leverage next capability dynamically from the Skills Reflex Mesh
graph index (``.ops/skills_mesh_index.json``) or a caller-supplied graph.

Design invariants:
- Namespace-package safe (does not require or modify ``__init__.py``).
- Zero hardcoded skill registries: all nodes, edges, and artifact contracts are
  loaded dynamically from the graph index.
- S0 deterministic artifact/edge/signal matching runs first; hosted Jev 1.16
  ``choice`` arbitration breaks close ties (with graceful deterministic
  fallback when offline or when no API key is configured).
- Emits structured ``SkillRoutingReceiptV1`` receipts and optional JSONL
  feedback events for cross-organ learning.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    estimate_hosted_jev_cost_usd,
)

__all__ = [
    "RECEIPT_SCHEMA_VERSION",
    "DEFAULT_INDEX_RELPATH",
    "DEFAULT_FEEDBACK_RELPATH",
    "SkillNode",
    "SkillEdge",
    "SkillGraph",
    "CandidateScore",
    "RoutingReceipt",
    "normalize_skill_graph",
    "load_skill_graph",
    "score_s0_candidates",
    "build_followup_chain",
    "route_next_skill",
    "emit_feedback_event",
]

RECEIPT_SCHEMA_VERSION = "SkillRoutingReceiptV1"
DEFAULT_INDEX_RELPATH = Path(".ops") / "skills_mesh_index.json"
DEFAULT_FEEDBACK_RELPATH = Path(".ops") / "skills_mesh_feedback.jsonl"
DEFAULT_JEV_RECEIPTS_RELPATH = Path(".ops") / "jev_receipts.jsonl"
DEFAULT_TIE_MARGIN = 0.25


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_token(value: Any) -> str:
    return str(value).strip().lower()


def _as_str_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        stripped = value.strip()
        return (stripped,) if stripped else ()
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        out: list[str] = []
        seen: set[str] = set()
        for item in value:
            text = str(item).strip()
            if not text:
                continue
            key = text.lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(text)
        return tuple(out)
    return ()


def _safe_float(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class SkillNode:
    """Normalized capability node loaded dynamically from a mesh graph index."""

    name: str
    produces: tuple[str, ...] = ()
    consumes: tuple[str, ...] = ()
    autonomic_hooks: tuple[str, ...] = ()
    signals: tuple[str, ...] = ()
    description: str = ""
    priority: float = 1.0
    enabled: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "produces": list(self.produces),
            "consumes": list(self.consumes),
            "autonomic_hooks": list(self.autonomic_hooks),
            "signals": list(self.signals),
            "description": self.description,
            "priority": self.priority,
            "enabled": self.enabled,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class SkillEdge:
    """Directed capability transition edge."""

    source: str
    target: str
    artifact: str | None = None
    weight: float = 1.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "artifact": self.artifact,
            "weight": self.weight,
            "metadata": dict(self.metadata),
        }


@dataclass
class SkillGraph:
    """Dynamic capability graph index used by the router."""

    nodes: dict[str, SkillNode] = field(default_factory=dict)
    edges: tuple[SkillEdge, ...] = ()
    schema_version: str = "1.0"
    source_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "source_path": self.source_path,
            "skills": {k: v.to_dict() for k, v in self.nodes.items()},
            "edges": [e.to_dict() for e in self.edges],
        }


@dataclass(frozen=True)
class CandidateScore:
    """Deterministic S0 score breakdown for a single candidate capability."""

    skill: str
    s0_score: float
    matched_artifacts: tuple[str, ...] = ()
    matched_edges: tuple[dict[str, Any], ...] = ()
    matched_signals: tuple[str, ...] = ()
    matched_hooks: tuple[str, ...] = ()
    priority: float = 1.0
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill": self.skill,
            "s0_score": round(self.s0_score, 6),
            "matched_artifacts": list(self.matched_artifacts),
            "matched_edges": [dict(e) for e in self.matched_edges],
            "matched_signals": list(self.matched_signals),
            "matched_hooks": list(self.matched_hooks),
            "priority": self.priority,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class RoutingReceipt:
    """Structured routing receipt emitted for every routing decision."""

    selected_skill: str | None
    candidates: list[dict[str, Any]]
    s0_matches: list[str]
    tie_breaker_source: str
    confidence: float
    reason: str
    followup_chain: list[str] = field(default_factory=list)
    model: str | None = None
    jev_receipt: dict[str, Any] | None = None
    completed_skill: str | None = None
    emitted_artifacts: list[str] = field(default_factory=list)
    hook_event: str | None = None
    schema_version: str = RECEIPT_SCHEMA_VERSION
    timestamp_utc: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "timestamp_utc": self.timestamp_utc,
            "selected_skill": self.selected_skill,
            "candidates": list(self.candidates),
            "s0_matches": list(self.s0_matches),
            "followup_chain": list(self.followup_chain),
            "tie_breaker_source": self.tie_breaker_source,
            "confidence": round(self.confidence, 6),
            "reason": self.reason,
            "model": self.model,
            "jev_receipt": dict(self.jev_receipt) if self.jev_receipt is not None else None,
            "completed_skill": self.completed_skill,
            "emitted_artifacts": list(self.emitted_artifacts),
            "hook_event": self.hook_event,
        }


def _parse_node(name_hint: str | None, raw_node: Mapping[str, Any]) -> SkillNode | None:
    raw_name = (
        raw_node.get("name")
        or raw_node.get("id")
        or raw_node.get("skill")
        or name_hint
    )
    name = str(raw_name).strip() if raw_name is not None else ""
    if not name:
        return None
    produces = _as_str_tuple(raw_node.get("produces") or raw_node.get("emits"))
    consumes = _as_str_tuple(
        raw_node.get("consumes") or raw_node.get("requires_artifacts")
    )
    hooks = _as_str_tuple(raw_node.get("autonomic_hooks") or raw_node.get("hooks"))
    signals = _as_str_tuple(
        raw_node.get("signals")
        or raw_node.get("trigger_signals")
        or raw_node.get("when_signals")
        or raw_node.get("tags")
    )
    description = str(raw_node.get("description") or "").strip()
    priority = _safe_float(
        raw_node.get("priority", raw_node.get("weight", raw_node.get("base_score", 1.0))),
        1.0,
    )
    enabled = bool(raw_node.get("enabled", True))
    known_keys = {
        "name",
        "id",
        "skill",
        "produces",
        "emits",
        "consumes",
        "requires_artifacts",
        "autonomic_hooks",
        "hooks",
        "signals",
        "trigger_signals",
        "when_signals",
        "tags",
        "description",
        "priority",
        "weight",
        "base_score",
        "enabled",
    }
    metadata = {str(k): v for k, v in raw_node.items() if k not in known_keys}
    return SkillNode(
        name=name,
        produces=produces,
        consumes=consumes,
        autonomic_hooks=hooks,
        signals=signals,
        description=description,
        priority=priority,
        enabled=enabled,
        metadata=metadata,
    )


def normalize_skill_graph(
    raw: Mapping[str, Any],
    *,
    source_path: str | None = None,
) -> SkillGraph:
    """Normalize a raw mesh index mapping into a ``SkillGraph``.

    Accepts dict- or list-shaped ``skills`` sections, optional explicit
    ``edges``, and optional ``artifact_consumers``/``artifact_producers`` maps.
    Synthesizes missing producer->consumer edges dynamically from node contracts.
    """
    nodes: dict[str, SkillNode] = {}
    raw_skills = raw.get("skills")
    if raw_skills is None:
        raw_skills = raw.get("nodes")
    if raw_skills is None:
        raw_skills = raw.get("capabilities")
    if isinstance(raw_skills, Mapping):
        for key, val in raw_skills.items():
            if isinstance(val, Mapping):
                node = _parse_node(str(key), val)
                if node is not None:
                    nodes[node.name] = node
            elif isinstance(val, str):
                node = SkillNode(name=str(key).strip(), description=val.strip())
                if node.name:
                    nodes[node.name] = node
    elif isinstance(raw_skills, list):
        for item in raw_skills:
            if isinstance(item, Mapping):
                node = _parse_node(None, item)
                if node is not None:
                    nodes[node.name] = node

    # Incorporate optional artifact_consumers / artifact_producers maps.
    raw_consumers = raw.get("artifact_consumers")
    if isinstance(raw_consumers, Mapping):
        for art, consumer_list in raw_consumers.items():
            art_name = str(art).strip()
            if not art_name:
                continue
            for consumer in _as_str_tuple(consumer_list):
                existing = nodes.get(consumer)
                if existing is None:
                    nodes[consumer] = SkillNode(name=consumer, consumes=(art_name,))
                elif _norm_token(art_name) not in {_norm_token(a) for a in existing.consumes}:
                    nodes[consumer] = SkillNode(
                        name=existing.name,
                        produces=existing.produces,
                        consumes=existing.consumes + (art_name,),
                        autonomic_hooks=existing.autonomic_hooks,
                        signals=existing.signals,
                        description=existing.description,
                        priority=existing.priority,
                        enabled=existing.enabled,
                        metadata=dict(existing.metadata),
                    )

    raw_producers = raw.get("artifact_producers")
    if isinstance(raw_producers, Mapping):
        for art, producer_list in raw_producers.items():
            art_name = str(art).strip()
            if not art_name:
                continue
            for producer in _as_str_tuple(producer_list):
                existing = nodes.get(producer)
                if existing is None:
                    nodes[producer] = SkillNode(name=producer, produces=(art_name,))
                elif _norm_token(art_name) not in {_norm_token(a) for a in existing.produces}:
                    nodes[producer] = SkillNode(
                        name=existing.name,
                        produces=existing.produces + (art_name,),
                        consumes=existing.consumes,
                        autonomic_hooks=existing.autonomic_hooks,
                        signals=existing.signals,
                        description=existing.description,
                        priority=existing.priority,
                        enabled=existing.enabled,
                        metadata=dict(existing.metadata),
                    )

    edges: list[SkillEdge] = []
    seen_edge_keys: set[tuple[str, str, str]] = set()

    raw_edges = raw.get("edges")
    if isinstance(raw_edges, list):
        for item in raw_edges:
            if not isinstance(item, Mapping):
                continue
            src = str(
                item.get("source")
                or item.get("from")
                or item.get("producer")
                or ""
            ).strip()
            dst = str(
                item.get("target")
                or item.get("to")
                or item.get("consumer")
                or ""
            ).strip()
            if not src or not dst:
                continue
            raw_art = item.get("artifact") or item.get("artifact_type") or item.get("envelope") or item.get("label")
            art = str(raw_art).strip() if raw_art is not None and str(raw_art).strip() else None
            weight = _safe_float(
                item.get("weight", item.get("priority", item.get("score", 1.0))),
                1.0,
            )
            known = {
                "source", "from", "producer", "target", "to", "consumer",
                "artifact", "artifact_type", "envelope", "label",
                "weight", "priority", "score",
            }
            meta = {str(k): v for k, v in item.items() if k not in known}
            edge_key = (_norm_token(src), _norm_token(dst), _norm_token(art or ""))
            if edge_key in seen_edge_keys:
                continue
            seen_edge_keys.add(edge_key)
            edges.append(SkillEdge(source=src, target=dst, artifact=art, weight=weight, metadata=meta))
            if src not in nodes:
                nodes[src] = SkillNode(name=src)
            if dst not in nodes:
                nodes[dst] = SkillNode(name=dst)

    # Synthesize producer -> consumer edges from node produces/consumes contracts.
    consumers_by_art: dict[str, list[str]] = {}
    for node in nodes.values():
        for art in node.consumes:
            consumers_by_art.setdefault(_norm_token(art), []).append(node.name)

    for node in nodes.values():
        for art in node.produces:
            art_key = _norm_token(art)
            for consumer_name in consumers_by_art.get(art_key, ()):
                if consumer_name == node.name:
                    continue
                edge_key = (_norm_token(node.name), _norm_token(consumer_name), art_key)
                if edge_key in seen_edge_keys:
                    continue
                seen_edge_keys.add(edge_key)
                edges.append(
                    SkillEdge(
                        source=node.name,
                        target=consumer_name,
                        artifact=art,
                        weight=1.0,
                        metadata={"synthesized": True},
                    )
                )

    schema_version = str(raw.get("schema_version") or "1.0")
    return SkillGraph(
        nodes=nodes,
        edges=tuple(edges),
        schema_version=schema_version,
        source_path=source_path,
    )


def _try_lazy_build_index(repo_root: Path) -> Mapping[str, Any] | None:
    """Optionally lazy-import sibling ``manifest_indexer`` when index file is absent."""
    try:
        from fractalpus.skills_mesh import manifest_indexer  # type: ignore[attr-defined]
    except Exception:
        return None
    for fn_name in ("build_index", "index_skills", "build_skills_mesh_index"):
        builder = getattr(manifest_indexer, fn_name, None)
        if not callable(builder):
            continue
        try:
            result = builder(repo_root=repo_root)
        except TypeError:
            try:
                result = builder(repo_root)
            except Exception:
                continue
        except Exception:
            continue
        if isinstance(result, Mapping):
            return result
    return None


def load_skill_graph(
    index_path: Path | str | None = None,
    *,
    repo_root: Path | str | None = None,
    graph: Mapping[str, Any] | SkillGraph | None = None,
) -> SkillGraph:
    """Load and normalize the dynamic capability graph index."""
    if isinstance(graph, SkillGraph):
        return graph
    if isinstance(graph, Mapping):
        return normalize_skill_graph(graph, source_path=str(index_path) if index_path else None)

    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    target = Path(index_path) if index_path is not None else (root / DEFAULT_INDEX_RELPATH)
    if target.is_file():
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = None
        if isinstance(payload, Mapping):
            return normalize_skill_graph(payload, source_path=str(target))

    lazy_payload = _try_lazy_build_index(root)
    if lazy_payload is not None:
        return normalize_skill_graph(lazy_payload, source_path=str(target))

    return SkillGraph(nodes={}, edges=(), source_path=str(target))


def _normalize_repo_signals(
    repo_signals: Mapping[str, Any] | Sequence[str] | None,
) -> dict[str, float]:
    """Convert mapping or sequence repository signals into positive signal weights."""
    out: dict[str, float] = {}
    if repo_signals is None:
        return out
    if isinstance(repo_signals, Mapping):
        for key, val in repo_signals.items():
            norm = _norm_token(key)
            if not norm or val is None or val is False:
                continue
            if val is True:
                out[norm] = 1.0
            elif isinstance(val, (int, float)):
                weight = float(val)
                if weight > 0.0:
                    out[norm] = weight
            elif isinstance(val, str) and val.strip():
                out[norm] = 1.0
    elif isinstance(repo_signals, Sequence) and not isinstance(repo_signals, (str, bytes)):
        for item in repo_signals:
            norm = _norm_token(item)
            if norm:
                out[norm] = 1.0
    return out


def score_s0_candidates(
    graph: SkillGraph,
    *,
    emitted_artifacts: Sequence[str] = (),
    completed_skill: str | None = None,
    hook_event: str | None = None,
    repo_signals: Mapping[str, Any] | Sequence[str] | None = None,
    visited_skills: Sequence[str] = (),
    excluded_skills: Sequence[str] = (),
    artifact_weights: Mapping[str, float] | None = None,
    edge_weight_overrides: Mapping[str, float] | None = None,
) -> list[CandidateScore]:
    """Score candidate next capabilities deterministically using S0 graph rules."""
    norm_emitted = {_norm_token(a): str(a).strip() for a in emitted_artifacts if str(a).strip()}
    norm_completed = _norm_token(completed_skill) if completed_skill else ""
    norm_hook = _norm_token(hook_event) if hook_event else ""
    norm_signals = _normalize_repo_signals(repo_signals)
    blocked = {_norm_token(s) for s in visited_skills if str(s).strip()}
    blocked.update(_norm_token(s) for s in excluded_skills if str(s).strip())
    if norm_completed:
        blocked.add(norm_completed)

    norm_art_weights = {
        _norm_token(k): _safe_float(v, 1.0)
        for k, v in (artifact_weights or {}).items()
    }
    norm_edge_overrides = {
        _norm_token(k): _safe_float(v, 1.0)
        for k, v in (edge_weight_overrides or {}).items()
    }

    outgoing_by_target: dict[str, list[SkillEdge]] = {}
    if norm_completed:
        for edge in graph.edges:
            if _norm_token(edge.source) == norm_completed:
                outgoing_by_target.setdefault(_norm_token(edge.target), []).append(edge)

    results: list[CandidateScore] = []
    for node in graph.nodes.values():
        if not node.enabled:
            continue
        node_key = _norm_token(node.name)
        if node_key in blocked:
            continue

        raw_score = 0.0
        matched_artifacts: list[str] = []
        matched_edges: list[dict[str, Any]] = []
        matched_signals: list[str] = []
        matched_hooks: list[str] = []
        reasons: list[str] = []

        # 1. Artifact consumption matching (consumes ∩ emitted_artifacts).
        if norm_emitted and node.consumes:
            for art in node.consumes:
                art_key = _norm_token(art)
                if art_key in norm_emitted:
                    weight = max(norm_art_weights.get(art_key, 1.0), 0.0)
                    raw_score += 1.0 * weight
                    matched_artifacts.append(art)
            if matched_artifacts:
                reasons.append(f"consumes {matched_artifacts}")
                if len(matched_artifacts) == len(node.consumes) and len(node.consumes) > 1:
                    raw_score += 0.35
                    reasons.append("all consumed artifacts satisfied")

        # 2. Explicit/synthesized outgoing graph edge matching from completed_skill.
        for edge in outgoing_by_target.get(node_key, ()):
            override_key = _norm_token(f"{edge.source}->{edge.target}")
            eff_weight = max(norm_edge_overrides.get(override_key, edge.weight), 0.0)
            if eff_weight <= 0.0:
                continue
            edge_bonus = 0.5 * eff_weight
            if edge.artifact and _norm_token(edge.artifact) in norm_emitted:
                edge_bonus += 0.75 * eff_weight
            raw_score += edge_bonus
            matched_edges.append(
                {
                    "source": edge.source,
                    "target": edge.target,
                    "artifact": edge.artifact,
                    "weight": eff_weight,
                }
            )
        if matched_edges:
            reasons.append(f"edge from {completed_skill} (w={sum(e['weight'] for e in matched_edges):.2f})")

        # 3. Repository signal matching.
        if norm_signals and node.signals:
            for sig in node.signals:
                sig_key = _norm_token(sig)
                if sig_key in norm_signals:
                    raw_score += 0.4 * norm_signals[sig_key]
                    matched_signals.append(sig)
            if matched_signals:
                reasons.append(f"signals {matched_signals}")

        # 4. Lifecycle hook affinity (only adds tie-break signal when paired with match or alone).
        if norm_hook and node.autonomic_hooks:
            for hk in node.autonomic_hooks:
                if _norm_token(hk) == norm_hook:
                    raw_score += 0.25
                    matched_hooks.append(hk)
                    reasons.append(f"hook {hk}")
                    break

        if raw_score <= 0.0:
            continue

        effective_priority = max(node.priority, 0.01)
        final_s0 = raw_score * effective_priority
        results.append(
            CandidateScore(
                skill=node.name,
                s0_score=final_s0,
                matched_artifacts=tuple(matched_artifacts),
                matched_edges=tuple(matched_edges),
                matched_signals=tuple(matched_signals),
                matched_hooks=tuple(matched_hooks),
                priority=node.priority,
                reason="; ".join(reasons),
            )
        )

    results.sort(
        key=lambda c: (-c.s0_score, -len(c.matched_artifacts), -c.priority, c.skill)
    )
    return results


def build_followup_chain(
    graph: SkillGraph,
    start_skill: str,
    *,
    visited: Sequence[str] = (),
    max_depth: int = 8,
) -> list[str]:
    """Walk highest-weight outgoing graph edges deterministically to build a sibling chain."""
    chain: list[str] = []
    seen = {_norm_token(s) for s in visited if str(s).strip()}
    seen.add(_norm_token(start_skill))
    current = start_skill

    outgoing_map: dict[str, list[SkillEdge]] = {}
    for edge in graph.edges:
        outgoing_map.setdefault(_norm_token(edge.source), []).append(edge)

    while len(chain) < max(max_depth, 0):
        edges = outgoing_map.get(_norm_token(current), ())
        best_target: str | None = None
        best_key: tuple[float, float, str] | None = None
        for edge in edges:
            tgt_key = _norm_token(edge.target)
            if tgt_key in seen:
                continue
            node = graph.nodes.get(edge.target)
            if node is not None and not node.enabled:
                continue
            prio = node.priority if node is not None else 1.0
            rank_key = (edge.weight, prio, edge.target)
            if best_key is None or rank_key[0] > best_key[0] or (
                rank_key[0] == best_key[0]
                and (rank_key[1] > best_key[1] or (rank_key[1] == best_key[1] and rank_key[2] < best_key[2]))
            ):
                best_key = rank_key
                best_target = edge.target
        if best_target is None:
            break
        chain.append(best_target)
        seen.add(_norm_token(best_target))
        current = best_target
    return chain


def _extract_jev_choice(
    decision: Any,
    qid: str,
    allowed_choices: Sequence[str],
) -> tuple[str | None, dict[str, float]]:
    """Extract selected choice and normalized probabilities from a Jev decision."""
    answers = getattr(decision, "answers", None)
    if answers is None:
        answer_obj = getattr(decision, "answer", None)
        if isinstance(answer_obj, Mapping):
            answers = answer_obj.get("answers", answer_obj)
    if answers is None and isinstance(decision, Mapping):
        raw_answers = decision.get("answers")
        if raw_answers is not None:
            answers = raw_answers
        elif isinstance(decision.get("answer"), Mapping):
            answers = decision["answer"].get("answers", decision["answer"])
        else:
            answers = decision

    entry: Any = None
    if isinstance(answers, Mapping):
        entry = answers.get(qid)
    elif isinstance(answers, list):
        for item in answers:
            if isinstance(item, Mapping) and str(item.get("id", "")) == qid:
                entry = item
                break

    if not isinstance(entry, Mapping):
        return None, {}

    allowed_map = {_norm_token(c): c for c in allowed_choices}
    probs: dict[str, float] = {}
    raw_probs = entry.get("probabilities")
    if isinstance(raw_probs, Mapping):
        for k, v in raw_probs.items():
            key = allowed_map.get(_norm_token(k))
            if key is not None:
                probs[key] = max(_safe_float(v, 0.0), 0.0)
    elif isinstance(raw_probs, Sequence) and not isinstance(raw_probs, (str, bytes)):
        for idx, v in enumerate(raw_probs):
            if idx < len(allowed_choices):
                probs[allowed_choices[idx]] = max(_safe_float(v, 0.0), 0.0)

    raw_pick = entry.get("choice", entry.get("answer"))
    picked: str | None = None
    if isinstance(raw_pick, int) and not isinstance(raw_pick, bool):
        if 0 <= raw_pick < len(allowed_choices):
            picked = allowed_choices[raw_pick]
    elif raw_pick is not None:
        picked = allowed_map.get(_norm_token(raw_pick))

    if picked is None and probs:
        picked = max(probs.items(), key=lambda kv: (kv[1], kv[0]))[0]
    return picked, probs


def _normalize_probabilities(raw_scores: Mapping[str, float], allowed: Sequence[str]) -> dict[str, float]:
    filtered = {name: max(_safe_float(raw_scores.get(name, 0.0), 0.0), 0.0) for name in allowed}
    total = sum(filtered.values())
    if total <= 0.0:
        return {}
    return {k: v / total for k, v in filtered.items()}


def _confidence_from_scores(scores: Sequence[float]) -> float:
    if not scores:
        return 0.0
    if len(scores) == 1:
        return 0.92
    top = max(scores[0], 0.0)
    total = sum(max(s, 0.0) for s in scores)
    if total <= 0.0:
        return 0.5
    share = top / total
    return round(min(max(share, 0.5), 0.99), 6)


def _run_jev_tie_breaker(
    tied: Sequence[CandidateScore],
    *,
    completed_skill: str | None,
    emitted_artifacts: Sequence[str],
    hook_event: str | None,
    repo_signals: Mapping[str, Any] | Sequence[str] | None,
    repo_root: Path,
    jev_ask_pack: Callable[..., Any] | None,
    emit_receipt: bool,
) -> tuple[str | None, dict[str, float], dict[str, Any]]:
    """Invoke hosted Jev 1.16 ``choice`` arbitration for close S0 ties."""
    choices = [c.skill for c in tied]
    qid = "next_capability"
    default_receipt: dict[str, Any] = {
        "model": HOSTED_JEV_MODEL_ID,
        "pricing_basis": HOSTED_JEV_PRICING_BASIS,
        "call_id": None,
        "input_tokens": None,
        "output_tokens": None,
        "estimated_cost_usd": 0.0,
        "status": "skipped",
    }

    ask_fn = jev_ask_pack
    if ask_fn is None:
        api_key = os.environ.get("JEV_API_KEY", "").strip()
        if not api_key:
            default_receipt["status"] = "skipped_no_api_key"
            return None, {}, default_receipt
        try:
            from fractalpus.jev_adapter import ask_pack as adapter_ask_pack

            ask_fn = adapter_ask_pack
        except Exception as exc:  # noqa: BLE001
            default_receipt["status"] = f"fallback_import_error:{type(exc).__name__}"
            return None, {}, default_receipt

    state = {
        "task": "skills_mesh_next_capability_routing",
        "completed_skill": completed_skill,
        "emitted_artifacts": list(emitted_artifacts),
        "hook_event": hook_event,
        "repo_signals": dict(repo_signals) if isinstance(repo_signals, Mapping) else list(repo_signals or ()),
        "candidates": [c.to_dict() for c in tied],
    }
    questions = [
        {
            "id": qid,
            "type": "choice",
            "choices": choices,
            "instructions": (
                "Select the highest-leverage next capability to execute given the "
                "completed capability artifacts, graph edges, and repository signals."
            ),
        }
    ]
    ledger_path = repo_root / DEFAULT_JEV_RECEIPTS_RELPATH
    try:
        decision = ask_fn(
            state,
            questions,
            model=HOSTED_JEV_MODEL_ID,
            caller_scope="fractalpus.skills_mesh.skill_router",
            receipt_ledger_path=ledger_path,
            emit_receipt=emit_receipt,
        )
    except Exception as exc:  # noqa: BLE001
        default_receipt["status"] = f"fallback_error:{type(exc).__name__}"
        return None, {}, default_receipt

    status = getattr(decision, "status", "ok")
    if isinstance(decision, Mapping):
        status = decision.get("status", "ok")
    in_tok = getattr(decision, "input_tokens", None)
    out_tok = getattr(decision, "output_tokens", None)
    call_id = getattr(decision, "call_id", None)
    answered_model = (
        getattr(decision, "answered_model", None)
        or getattr(decision, "requested_model", None)
        or HOSTED_JEV_MODEL_ID
    )
    if isinstance(decision, Mapping):
        in_tok = decision.get("input_tokens", in_tok)
        out_tok = decision.get("output_tokens", out_tok)
        call_id = decision.get("call_id", call_id)
        answered_model = decision.get("answered_model", answered_model)

    receipt = {
        "model": answered_model,
        "pricing_basis": HOSTED_JEV_PRICING_BASIS,
        "call_id": call_id,
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "estimated_cost_usd": estimate_hosted_jev_cost_usd(in_tok, out_tok),
        "status": str(status),
    }
    if str(status) not in {"ok", "OK"}:
        receipt["status"] = f"fallback_status:{status}"
        return None, {}, receipt

    picked, probs = _extract_jev_choice(decision, qid, choices)
    if picked is None:
        receipt["status"] = "fallback_no_choice"
        return None, {}, receipt
    receipt["status"] = "ok"
    return picked, probs, receipt


def route_next_skill(
    *,
    graph: Mapping[str, Any] | SkillGraph | None = None,
    index_path: Path | str | None = None,
    repo_root: Path | str | None = None,
    emitted_artifacts: Sequence[str] = (),
    completed_skill: str | None = None,
    hook_event: str | None = None,
    repo_signals: Mapping[str, Any] | Sequence[str] | None = None,
    visited_skills: Sequence[str] = (),
    excluded_skills: Sequence[str] = (),
    artifact_weights: Mapping[str, float] | None = None,
    edge_weight_overrides: Mapping[str, float] | None = None,
    tie_margin: float = DEFAULT_TIE_MARGIN,
    enable_jev: bool = True,
    jev_ask_pack: Callable[..., Any] | None = None,
    jev_choice_scores: Mapping[str, float] | None = None,
    emit_receipt: bool = True,
    max_chain_depth: int = 8,
) -> RoutingReceipt:
    """Route completed artifacts and live repo signals to the next capability."""
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    skill_graph = load_skill_graph(index_path, repo_root=root, graph=graph)
    emitted_list = [str(a).strip() for a in emitted_artifacts if str(a).strip()]

    s0_candidates = score_s0_candidates(
        skill_graph,
        emitted_artifacts=emitted_list,
        completed_skill=completed_skill,
        hook_event=hook_event,
        repo_signals=repo_signals,
        visited_skills=visited_skills,
        excluded_skills=excluded_skills,
        artifact_weights=artifact_weights,
        edge_weight_overrides=edge_weight_overrides,
    )

    if not s0_candidates:
        return RoutingReceipt(
            selected_skill=None,
            candidates=[],
            s0_matches=[],
            tie_breaker_source="no_match",
            confidence=0.0,
            reason="No enabled capability matched the emitted artifacts, graph edges, or repository signals.",
            followup_chain=[],
            model=None,
            jev_receipt=None,
            completed_skill=completed_skill,
            emitted_artifacts=emitted_list,
            hook_event=hook_event,
        )

    s0_matches = [c.skill for c in s0_candidates]
    top = s0_candidates[0]
    tied = [c for c in s0_candidates if (top.s0_score - c.s0_score) <= max(tie_margin, 0.0)]

    selected_skill = top.skill
    tie_breaker_source = "s0_unanimous"
    confidence = _confidence_from_scores([c.s0_score for c in s0_candidates])
    model_used: str | None = None
    jev_receipt: dict[str, Any] | None = None
    jev_probs: dict[str, float] = {}
    reason = f"Selected '{selected_skill}' via S0 match ({top.reason})."

    needs_tie_break = len(tied) >= 2
    if needs_tie_break:
        if jev_choice_scores is not None:
            norm_probs = _normalize_probabilities(jev_choice_scores, [c.skill for c in tied])
            if norm_probs:
                selected_skill = max(norm_probs.items(), key=lambda kv: (kv[1], kv[0]))[0]
                jev_probs = norm_probs
                tie_breaker_source = "jev_choice"
                model_used = HOSTED_JEV_MODEL_ID
                confidence = round(norm_probs[selected_skill], 6)
                jev_receipt = {
                    "model": HOSTED_JEV_MODEL_ID,
                    "pricing_basis": HOSTED_JEV_PRICING_BASIS,
                    "status": "injected_scores",
                    "probabilities": {k: round(v, 6) for k, v in norm_probs.items()},
                }
                reason = (
                    f"Selected '{selected_skill}' via Jev choice tie-breaking "
                    f"among {[c.skill for c in tied]} (p={confidence:.3f})."
                )
            else:
                tie_breaker_source = "deterministic_fallback"
                reason = (
                    f"Selected '{selected_skill}' via deterministic S0 fallback "
                    f"(empty Jev choice scores among {[c.skill for c in tied]})."
                )
        elif enable_jev:
            picked, probs, receipt = _run_jev_tie_breaker(
                tied,
                completed_skill=completed_skill,
                emitted_artifacts=emitted_list,
                hook_event=hook_event,
                repo_signals=repo_signals,
                repo_root=root,
                jev_ask_pack=jev_ask_pack,
                emit_receipt=emit_receipt,
            )
            jev_receipt = receipt
            model_used = receipt.get("model")
            if picked is not None:
                selected_skill = picked
                jev_probs = probs
                tie_breaker_source = "jev_choice"
                if probs.get(picked) is not None:
                    confidence = round(min(max(probs[picked], 0.0), 1.0), 6)
                reason = (
                    f"Selected '{selected_skill}' via hosted Jev choice tie-breaking "
                    f"among {[c.skill for c in tied]}."
                )
            else:
                tie_breaker_source = "deterministic_fallback"
                reason = (
                    f"Selected '{selected_skill}' via deterministic S0 fallback "
                    f"(jev_status={receipt.get('status')})."
                )
        else:
            tie_breaker_source = "deterministic_fallback"
            reason = (
                f"Selected '{selected_skill}' via deterministic S0 fallback "
                f"(Jev tie-breaking disabled for {[c.skill for c in tied]})."
            )

    candidate_dicts: list[dict[str, Any]] = []
    for cand in s0_candidates:
        d = cand.to_dict()
        d["jev_probability"] = round(jev_probs[cand.skill], 6) if cand.skill in jev_probs else None
        d["final_score"] = (
            round(cand.s0_score + jev_probs[cand.skill], 6)
            if cand.skill in jev_probs
            else d["s0_score"]
        )
        candidate_dicts.append(d)

    # Ensure selected skill appears at index 0 of candidates when chosen by tie-breaker.
    candidate_dicts.sort(
        key=lambda d: (0 if d["skill"] == selected_skill else 1, -d["final_score"], d["skill"])
    )

    blocked_for_chain = list(visited_skills)
    if completed_skill:
        blocked_for_chain.append(completed_skill)
    followup_chain = build_followup_chain(
        skill_graph,
        selected_skill,
        visited=blocked_for_chain,
        max_depth=max_chain_depth,
    )

    return RoutingReceipt(
        selected_skill=selected_skill,
        candidates=candidate_dicts,
        s0_matches=s0_matches,
        tie_breaker_source=tie_breaker_source,
        confidence=confidence,
        reason=reason,
        followup_chain=followup_chain,
        model=model_used,
        jev_receipt=jev_receipt,
        completed_skill=completed_skill,
        emitted_artifacts=emitted_list,
        hook_event=hook_event,
    )


def emit_feedback_event(
    receipt: RoutingReceipt,
    *,
    repo_root: Path | str | None = None,
    feedback_path: Path | str | None = None,
    outcome: str = "routed",
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Append a structured cross-organ routing feedback event (fail-open)."""
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    target = Path(feedback_path) if feedback_path is not None else (root / DEFAULT_FEEDBACK_RELPATH)
    record: dict[str, Any] = {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "timestamp_utc": _utc_now_iso(),
        "outcome": outcome,
        "selected_skill": receipt.selected_skill,
        "completed_skill": receipt.completed_skill,
        "emitted_artifacts": list(receipt.emitted_artifacts),
        "tie_breaker_source": receipt.tie_breaker_source,
        "confidence": receipt.confidence,
        "followup_chain": list(receipt.followup_chain),
        "metadata": dict(metadata or {}),
    }
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")
        record["persisted"] = True
        record["feedback_path"] = str(target)
    except OSError as exc:
        record["persisted"] = False
        record["error"] = f"{type(exc).__name__}: {exc}"
    return record
