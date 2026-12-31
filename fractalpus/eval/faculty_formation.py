"""Autonomous S2+S1+S0 Faculty Formation, Survival Pruning & Recursive Meta-Upgrade.

Pure Python 3.10+ standard library at import time; lazily wires
``fractalpus.intel.openrouter_client.OpenRouterClient`` (``:floor``,
``provider.sort="price"``, zero ``max_tokens`` / ``effort="none"`` / USD caps)
for embedded System-2 invention and ``fractalpus.jev_adapter.ask_pack``
for hosted System-1 calibrated qualification.

4-System Yin-Yang Architecture:
1. **Exact S0 Evidence Graph**: typed ``EvidenceNode`` / ``EvidenceGraph`` linking
   failure episodes, clean contrast episodes, and synthesized candidate questions.
2. **Embedded S2 Candidate Invention**: synthesizes novel domain-specific Noul /
   Choice evaluative questions tailored to the actual failure family (no static
   prefixing over hardcoded ``FLATTENING_REALM_NOULS``).
3. **Hosted S1 Calibrated Qualification & Perturbation**: scores candidates on
   held-out failure vs. clean episodes, computes decision uplift, prunes
   zero-uplift/redundant questions, and enforces ``SS-09..SS-11`` counterfactual
   perturbation (``run_perturbation_suite``).
4. **Recursive Formation-Method Meta-Upgrade**: when a formation strategy fails
   calibration or discrimination, diagnoses WHY it failed, revises the formation
   strategy itself (bounded by ``max_meta_depth >= 2``), emits a tamper-evident
   ``FormationMetaUpgradeReceiptV1``, persists it to ``FacultyRegistry``, and
   retries the original failure family.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
import re
from typing import Any, Literal

from fractalpus.budget.ledger import OPENROUTER_DEEPSEEK_V41_1214_MODEL
from fractalpus.eval.consequential_perturbation import (
    DEFAULT_PERTURBATION_SCENARIOS,
    FLATTENING_REALM_NOULS,
    PerturbationReport,
    SubjectFn,
    evaluate_flattening_realm,
    run_perturbation_suite,
)
from fractalpus.eval.episode_clusterer import FailureEpisode, cluster_episodes
from fractalpus.eval.faculty_evidence_dag import FacultyEvidenceDAG
from fractalpus.eval.faculty_registry import FacultyRegistry
from fractalpus.eval.formation_meta_upgrader import (
    EvaluationEpisode,
    FacultyCandidate,
    FormationMetaUpgrader,
    evaluate_candidate,
)

JudgeFn = Callable[[Any], dict[str, Any]]
S2TransportFn = Callable[
    [str, str, "FormationStrategy", str, tuple["DefectEpisode", ...]],
    Mapping[str, Any] | str,
]
JevRunnerFn = Callable[[Mapping[str, Any], Sequence[Mapping[str, Any]], str], Any]

GENESIS_META_DIGEST: str = "0" * 64
DEFAULT_OPENROUTER_FLOOR_MODEL: str = f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:floor"
DEFAULT_MIN_UPLIFT: float = 0.05
DEFAULT_MAX_REDUNDANCY_JACCARD: float = 0.85
DEFAULT_MIN_DISCRIMINATION: float = 0.15
DEFAULT_MAX_META_DEPTH: int = 2

_FLAGGED_VALUES: frozenset[str] = frozenset(
    {"yes", "true", "hold", "fail", "fails", "violation", "flagged", "1"}
)
_CLEAR_VALUES: frozenset[str] = frozenset(
    {"no", "false", "pass", "clear", "ok", "proceed", "satisfies", "0"}
)
_UNCERTAIN_VALUES: frozenset[str] = frozenset(
    {"cannot-tell", "cannot_tell", "uncertain", "escalate", "unknown", "indeterminate"}
)
_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "when", "does", "have",
        "been", "into", "over", "than", "then", "will", "would", "could", "should",
        "about", "without", "true", "false", "wrong", "means", "check", "whether",
        "is", "are", "was", "were", "be", "to", "of", "in", "on", "at", "by", "or", "a", "an",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_digest(obj: Any) -> str:
    encoded = json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _normalize_family(family: str) -> str:
    return str(family).strip().lower().replace(" ", "_") or "general_defect"


def _strip_json_fences(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    return cleaned


def _tokenize_question(text: str) -> frozenset[str]:
    return frozenset(
        tok for tok in _TOKEN_RE.findall(text.lower())
        if len(tok) >= 3 and tok not in _STOPWORDS
    )


def _jaccard_similarity(a: frozenset[str], b: frozenset[str]) -> float:
    if not a and not b:
        return 1.0
    union = len(a | b)
    return (len(a & b) / union) if union else 0.0


def _resolve_default_jev_model() -> str:
    """Resolve the canonical Jev System-1 model slug via ``fractalpus.jev_adapter``."""
    try:
        from fractalpus import jev_adapter

        model = getattr(jev_adapter, "DEFAULT_MODEL", None)
        if isinstance(model, str) and model.strip():
            return model.strip()
    except Exception:
        pass
    return ""


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class FacultyFormationUnavailableError(RuntimeError):
    """Raised when live S2 candidate invention is required but unavailable."""


# ---------------------------------------------------------------------------
# Core Data Models (backward-compatible with eval_firewall.py)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DefectEpisode:
    """Normalized operational failure or clean contrast episode."""

    episode_id: str
    family: str
    description: str
    signal_tags: tuple[str, ...] = ()
    severity: str = "medium"
    is_clean: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "episode_id": self.episode_id,
            "family": self.family,
            "description": self.description,
            "signal_tags": list(self.signal_tags),
            "severity": self.severity,
            "is_clean": self.is_clean,
        }


@dataclass(frozen=True)
class NoulSpec:
    """Single sharp domain-specific evaluative question (Noul or Choice)."""

    noul_id: str
    anchor_flattening_noul: str
    question: str
    true_means_wrong: bool = True
    question_type: Literal["noul", "choice"] = "noul"
    choices: tuple[str, ...] = ()
    rationale: str = ""
    evidence_ids: tuple[str, ...] = ()
    uplift_score: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "noul_id": self.noul_id,
            "anchor_flattening_noul": self.anchor_flattening_noul,
            "question": self.question,
            "true_means_wrong": self.true_means_wrong,
            "question_type": self.question_type,
            "choices": list(self.choices),
            "rationale": self.rationale,
            "evidence_ids": list(self.evidence_ids),
            "uplift_score": self.uplift_score,
        }


@dataclass(frozen=True)
class EvidenceNode:
    """Typed S0 evidence graph node."""

    node_id: str
    node_type: Literal["failure_episode", "clean_episode", "candidate_noul", "pruned_noul", "meta_upgrade"]
    label: str
    attributes: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "node_type": self.node_type,
            "label": self.label,
            "attributes": dict(self.attributes),
        }


@dataclass(frozen=True)
class EvidenceGraph:
    """Exact S0 typed evidence graph linking episodes to formed questions."""

    family: str
    nodes: tuple[EvidenceNode, ...]
    edges: tuple[tuple[str, str, str], ...]
    graph_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "family": self.family,
            "nodes": [n.to_dict() for n in self.nodes],
            "edges": [
                {"source": src, "relation": rel, "target": dst}
                for src, rel, dst in self.edges
            ],
            "graph_digest": self.graph_digest,
        }


@dataclass(frozen=True)
class NoulUpliftStats:
    """Decision-uplift statistics for a single candidate Noul across held-out episodes."""

    noul_id: str
    failure_flag_rate: float
    clean_flag_rate: float
    uplift: float
    retained: bool
    prune_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "noul_id": self.noul_id,
            "failure_flag_rate": round(self.failure_flag_rate, 6),
            "clean_flag_rate": round(self.clean_flag_rate, 6),
            "uplift": round(self.uplift, 6),
            "retained": self.retained,
            "prune_reason": self.prune_reason,
        }


@dataclass(frozen=True)
class SurvivalPruningReport:
    """Result of S0+S1 decision-uplift survival pruning."""

    retained_nouls: tuple[NoulSpec, ...]
    pruned_noul_ids: tuple[str, ...]
    stats: tuple[NoulUpliftStats, ...]
    mean_uplift: float
    discrimination_score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "retained_count": len(self.retained_nouls),
            "pruned_noul_ids": list(self.pruned_noul_ids),
            "stats": [s.to_dict() for s in self.stats],
            "mean_uplift": round(self.mean_uplift, 6),
            "discrimination_score": round(self.discrimination_score, 6),
        }


@dataclass(frozen=True)
class FormationStrategy:
    """Mutable-by-replacement prompt/rubric strategy used to synthesize faculties."""

    strategy_id: str
    revision: int
    system_prompt: str
    instructions: str
    require_contrastive_specificity: bool = True
    min_questions: int = 3
    max_questions: int = 7

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "revision": self.revision,
            "system_prompt": self.system_prompt,
            "instructions": self.instructions,
            "require_contrastive_specificity": self.require_contrastive_specificity,
            "min_questions": self.min_questions,
            "max_questions": self.max_questions,
        }


@dataclass(frozen=True)
class FormationMetaUpgradeReceiptV1:
    """Tamper-evident receipt emitted when formation strategy is recursively upgraded."""

    receipt_id: str
    schema_version: str
    family: str
    depth: int
    failure_reason: str
    diagnosis: str
    strategy_before: dict[str, Any]
    strategy_after: dict[str, Any]
    episode_ids: tuple[str, ...]
    prev_digest: str
    receipt_digest: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "schema_version": self.schema_version,
            "family": self.family,
            "depth": self.depth,
            "failure_reason": self.failure_reason,
            "diagnosis": self.diagnosis,
            "strategy_before": dict(self.strategy_before),
            "strategy_after": dict(self.strategy_after),
            "episode_ids": list(self.episode_ids),
            "prev_digest": self.prev_digest,
            "receipt_digest": self.receipt_digest,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class SevenNoulFaculty:
    """Specialized evaluative Faculty formed from a recurring defect/friction family."""

    faculty_id: str
    family: str
    nouls: tuple[NoulSpec, ...]
    episode_ids: tuple[str, ...]
    status: Literal["candidate", "active", "quarantined", "retired"]
    faculty_digest: str
    version: int = 1
    formation_source: str = "s2_synthesized"
    strategy_id: str = "default_v1"
    evidence_digest: str | None = None
    pruned_noul_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "faculty_id": self.faculty_id,
            "family": self.family,
            "nouls": [n.to_dict() for n in self.nouls],
            "episode_ids": list(self.episode_ids),
            "status": self.status,
            "faculty_digest": self.faculty_digest,
            "version": self.version,
            "formation_source": self.formation_source,
            "strategy_id": self.strategy_id,
            "evidence_digest": self.evidence_digest,
            "pruned_noul_ids": list(self.pruned_noul_ids),
        }


@dataclass(frozen=True)
class FacultyCalibrationReceipt:
    """Forge-Improves-Forge calibration receipt for a candidate Faculty."""

    faculty_id: str
    family: str
    status: Literal["active", "quarantined", "retired"]
    consequential: bool
    cosmetic_intelligence_detected: bool
    delta: int
    violations: tuple[str, ...]
    perturbation_report: PerturbationReport
    reason: str
    uplift_report: dict[str, Any] | None = None
    discrimination_score: float | None = None
    meta_upgrade_receipts: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "faculty_id": self.faculty_id,
            "family": self.family,
            "status": self.status,
            "consequential": self.consequential,
            "cosmetic_intelligence_detected": self.cosmetic_intelligence_detected,
            "delta": self.delta,
            "violations": list(self.violations),
            "perturbation_report": self.perturbation_report.to_dict(),
            "reason": self.reason,
            "uplift_report": dict(self.uplift_report) if self.uplift_report is not None else None,
            "discrimination_score": self.discrimination_score,
            "meta_upgrade_receipts": [dict(r) for r in self.meta_upgrade_receipts],
        }


@dataclass(frozen=True)
class AutonomousFormationResult:
    """Complete output of 4-system autonomous faculty formation & meta-upgrade."""

    faculty: SevenNoulFaculty
    calibration_receipt: FacultyCalibrationReceipt
    evidence_graph: EvidenceGraph
    pruning_report: SurvivalPruningReport
    meta_upgrade_receipts: tuple[FormationMetaUpgradeReceiptV1, ...]
    registry_entry_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "faculty": self.faculty.to_dict(),
            "calibration_receipt": self.calibration_receipt.to_dict(),
            "evidence_graph": self.evidence_graph.to_dict(),
            "pruning_report": self.pruning_report.to_dict(),
            "meta_upgrade_receipts": [r.to_dict() for r in self.meta_upgrade_receipts],
            "registry_entry_id": self.registry_entry_id,
        }


# ---------------------------------------------------------------------------
# Default Strategy
# ---------------------------------------------------------------------------


def default_formation_strategy() -> FormationStrategy:
    """Return the default domain-specific S2 faculty invention strategy."""
    return FormationStrategy(
        strategy_id="autonomous_faculty_v1",
        revision=1,
        system_prompt=(
            "You are a precision evaluator designer. Given clustered operational failure "
            "episodes (and optional clean contrast episodes), invent sharp, domain-specific "
            "binary Noul or Choice questions that fire (true/yes) on the actual defect pattern "
            "and stay false/no on clean work. Never recycle generic boilerplate prefixes."
        ),
        instructions=(
            "Return strict JSON: {\"nouls\": [{\"noul_id\": \"...\", \"question\": \"...\", "
            "\"question_type\": \"noul\"|\"choice\", \"choices\": [...], "
            "\"anchor_flattening_noul\": \"domain_specific\", \"true_means_wrong\": true, "
            "\"rationale\": \"...\", \"evidence_ids\": [...]}]}."
        ),
        require_contrastive_specificity=True,
        min_questions=3,
        max_questions=7,
    )


# ---------------------------------------------------------------------------
# Episode Coercion & Clustering
# ---------------------------------------------------------------------------


def _coerce_episode(item: DefectEpisode | Mapping[str, Any]) -> DefectEpisode:
    if isinstance(item, DefectEpisode):
        return item
    if not isinstance(item, Mapping):
        raise TypeError(f"episode must be DefectEpisode or Mapping, got {type(item).__name__}")
    ep_id = str(item.get("episode_id") or item.get("id") or "").strip()
    family = _normalize_family(str(item.get("family") or "general_defect"))
    desc = str(item.get("description") or item.get("summary") or "").strip()
    raw_tags = item.get("signal_tags") or ()
    tags = tuple(sorted({str(t).strip() for t in raw_tags if str(t).strip()}))
    severity = str(item.get("severity") or "medium").strip().lower()
    is_clean = bool(item.get("is_clean", False))
    if not ep_id:
        ep_id = _canonical_digest({"family": family, "description": desc, "clean": is_clean})[:12]
    return DefectEpisode(
        episode_id=ep_id,
        family=family,
        description=desc,
        signal_tags=tags,
        severity=severity,
        is_clean=is_clean,
    )


def cluster_defect_families(
    episodes: Sequence[DefectEpisode | Mapping[str, Any]],
) -> dict[str, tuple[DefectEpisode, ...]]:
    """Cluster defect/friction episodes by normalized family key."""
    grouped: dict[str, list[DefectEpisode]] = {}
    for raw in episodes:
        ep = _coerce_episode(raw)
        grouped.setdefault(ep.family, []).append(ep)
    return {
        family: tuple(sorted(items, key=lambda e: e.episode_id))
        for family, items in sorted(grouped.items())
    }


def cluster_defect_episodes_semantic(
    episodes: Sequence[DefectEpisode | Mapping[str, Any]],
    *,
    similarity_threshold: float = 0.22,
) -> dict[str, tuple[DefectEpisode, ...]]:
    """Cluster defect episodes semantically via TF-IDF + structural fault signatures."""
    coerced_by_id: dict[str, list[DefectEpisode]] = {}
    semantic_eps: list[FailureEpisode] = []
    for raw in episodes:
        ep = _coerce_episode(raw)
        coerced_by_id.setdefault(ep.episode_id, []).append(ep)
        semantic_eps.append(
            FailureEpisode(
                episode_id=ep.episode_id,
                description=ep.description,
                symptom_tags=ep.signal_tags,
                family_label=ep.family,
                metadata={"severity": ep.severity, "is_clean": ep.is_clean},
            )
        )

    result = cluster_episodes(semantic_eps, similarity_threshold=similarity_threshold)
    grouped: dict[str, tuple[DefectEpisode, ...]] = {}
    for cluster in result.clusters:
        members: list[DefectEpisode] = []
        seen_ids: set[str] = set()
        for ep_id in cluster.episode_ids:
            if ep_id in seen_ids:
                continue
            seen_ids.add(ep_id)
            members.extend(coerced_by_id.get(ep_id, ()))
        if members:
            grouped[cluster.cluster_id] = tuple(sorted(members, key=lambda e: e.episode_id))
    return grouped


# ---------------------------------------------------------------------------
# S0 Typed Evidence Graph
# ---------------------------------------------------------------------------


def build_evidence_graph(
    family: str,
    failure_episodes: Sequence[DefectEpisode],
    clean_episodes: Sequence[DefectEpisode],
    candidate_nouls: Sequence[NoulSpec],
    *,
    pruned_noul_ids: Sequence[str] = (),
    meta_upgrade_receipts: Sequence[FormationMetaUpgradeReceiptV1] = (),
) -> EvidenceGraph:
    """Build an immutable exact S0 evidence graph linking episodes and questions."""
    norm_family = _normalize_family(family)
    pruned_set = set(pruned_noul_ids)
    nodes: list[EvidenceNode] = []
    edges: list[tuple[str, str, str]] = []

    failure_ids: list[str] = []
    for ep in sorted(failure_episodes, key=lambda e: e.episode_id):
        nid = f"ep_fail:{ep.episode_id}"
        failure_ids.append(ep.episode_id)
        nodes.append(
            EvidenceNode(
                node_id=nid,
                node_type="failure_episode",
                label=ep.description[:120],
                attributes={"severity": ep.severity, "signal_tags": list(ep.signal_tags)},
            )
        )

    for ep in sorted(clean_episodes, key=lambda e: e.episode_id):
        nid = f"ep_clean:{ep.episode_id}"
        nodes.append(
            EvidenceNode(
                node_id=nid,
                node_type="clean_episode",
                label=ep.description[:120],
                attributes={"signal_tags": list(ep.signal_tags)},
            )
        )

    for noul in candidate_nouls:
        is_pruned = noul.noul_id in pruned_set
        target_id = f"noul:{noul.noul_id}"
        nodes.append(
            EvidenceNode(
                node_id=target_id,
                node_type="pruned_noul" if is_pruned else "candidate_noul",
                label=noul.question[:120],
                attributes={
                    "question_type": noul.question_type,
                    "uplift_score": noul.uplift_score,
                    "anchor": noul.anchor_flattening_noul,
                },
            )
        )
        linked_eps = noul.evidence_ids if noul.evidence_ids else tuple(failure_ids)
        for ep_id in linked_eps:
            edges.append((f"ep_fail:{ep_id}", "evidences", target_id))

    for receipt in meta_upgrade_receipts:
        mid = f"meta:{receipt.receipt_id}"
        nodes.append(
            EvidenceNode(
                node_id=mid,
                node_type="meta_upgrade",
                label=receipt.failure_reason,
                attributes={"depth": receipt.depth, "digest": receipt.receipt_digest},
            )
        )

    dag = FacultyEvidenceDAG()
    for node in nodes:
        if node.node_id in dag.nodes:
            continue
        if node.node_type in {"failure_episode", "clean_episode"}:
            dag_type = "evidence"
        elif node.node_type == "meta_upgrade":
            dag_type = "upgrade_receipt"
        else:
            dag_type = "faculty"
        dag.add_node(
            node.node_id,
            dag_type,
            {"label": node.label, "node_type": node.node_type, **node.attributes},
        )
    for src, rel, dst in sorted(edges):
        if src in dag.nodes and dst in dag.nodes:
            dag.add_edge(src, dst, relation=rel)
    dag.validate_acyclic()
    provenance = dag.export_provenance()

    payload = {
        "family": norm_family,
        "nodes": [n.to_dict() for n in nodes],
        "edges": sorted(edges),
        "dag_root_digest": provenance["dag_root_digest"],
    }
    return EvidenceGraph(
        family=norm_family,
        nodes=tuple(nodes),
        edges=tuple(sorted(edges)),
        graph_digest=_canonical_digest(payload),
    )


# ---------------------------------------------------------------------------
# S2 Candidate Invention (OpenRouterClient :floor, sort="price", ZERO caps)
# ---------------------------------------------------------------------------


def _build_s2_prompt(
    family: str,
    failure_episodes: Sequence[DefectEpisode],
    clean_episodes: Sequence[DefectEpisode],
    strategy: FormationStrategy,
) -> str:
    payload = {
        "family": family,
        "strategy": {
            "strategy_id": strategy.strategy_id,
            "revision": strategy.revision,
            "instructions": strategy.instructions,
            "require_contrastive_specificity": strategy.require_contrastive_specificity,
            "min_questions": strategy.min_questions,
            "max_questions": strategy.max_questions,
        },
        "failure_episodes": [e.to_dict() for e in failure_episodes],
        "clean_contrast_episodes": [e.to_dict() for e in clean_episodes],
    }
    return (
        "Synthesize domain-specific evaluative questions (Nouls or Choices) for this "
        "operational failure family. Each question must discriminate the failure episodes "
        "from clean work without using generic template prefixes.\n\n"
        f"{json.dumps(payload, indent=2, ensure_ascii=False)}"
    )


def _invoke_live_openrouter_s2(
    prompt: str,
    system: str,
    *,
    model: str = DEFAULT_OPENROUTER_FLOOR_MODEL,
) -> Mapping[str, Any]:
    """Call OpenRouterClient using ``:floor`` + ``provider.sort='price'`` with ZERO caps."""
    from fractalpus.intel.openrouter_client import OpenRouterClient

    client = OpenRouterClient(
        auto_provider_routing=True,
        daily_budget_usd=None,
        fail_open=True,
    )
    if not client.has_api_key():
        raise FacultyFormationUnavailableError("openrouter_key_missing")

    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": prompt},
    ]
    res, _raw = client._execute_completion(
        messages,
        model=model,
        temperature=0.2,
        max_tokens=None,
        response_format={"type": "json_object"},
        provider={"sort": "price", "allow_fallbacks": True, "require_parameters": True},
        reasoning=None,
    )
    if not res.ok:
        raise FacultyFormationUnavailableError(f"openrouter_s2_failed:{res.error or 'unknown'}")
    decoded = json.loads(_strip_json_fences(res.text))
    if not isinstance(decoded, Mapping):
        raise FacultyFormationUnavailableError("openrouter_s2_non_object_json")
    return decoded


def _parse_s2_nouls(
    raw_response: Mapping[str, Any] | str,
    family: str,
    default_episode_ids: tuple[str, ...],
) -> tuple[NoulSpec, ...]:
    if isinstance(raw_response, str):
        parsed = json.loads(_strip_json_fences(raw_response))
    elif isinstance(raw_response, Mapping):
        parsed = raw_response
    else:
        raise TypeError(f"S2 response must be Mapping or JSON str, got {type(raw_response).__name__}")

    raw_items = parsed.get("nouls") or parsed.get("questions") or parsed.get("candidates")
    if not isinstance(raw_items, Sequence) or isinstance(raw_items, (str, bytes)):
        raise ValueError("S2 response missing 'nouls' sequence")

    seen_ids: set[str] = set()
    nouls: list[NoulSpec] = []
    for idx, item in enumerate(raw_items, start=1):
        if not isinstance(item, Mapping):
            continue
        question = str(item.get("question") or item.get("instructions") or "").strip()
        if not question:
            continue
        raw_id = str(item.get("noul_id") or item.get("id") or f"q{idx}").strip()
        slug = re.sub(r"[^a-z0-9_]+", "_", raw_id.lower()).strip("_") or f"q{idx}"
        noul_id = slug if slug.startswith(f"{family}__") else f"{family}__{slug}"
        if noul_id in seen_ids:
            noul_id = f"{noul_id}_{idx}"
        seen_ids.add(noul_id)

        qtype_raw = str(item.get("question_type") or item.get("type") or "noul").strip().lower()
        qtype: Literal["noul", "choice"] = "choice" if qtype_raw == "choice" else "noul"
        raw_choices = item.get("choices") or ()
        choices = tuple(str(c).strip() for c in raw_choices if str(c).strip())
        anchor = str(item.get("anchor_flattening_noul") or item.get("anchor") or slug).strip()
        rationale = str(item.get("rationale") or "").strip()
        raw_ev = item.get("evidence_ids") or default_episode_ids
        ev_ids = tuple(str(e).strip() for e in raw_ev if str(e).strip())
        nouls.append(
            NoulSpec(
                noul_id=noul_id,
                anchor_flattening_noul=anchor,
                question=question,
                true_means_wrong=bool(item.get("true_means_wrong", True)),
                question_type=qtype,
                choices=choices,
                rationale=rationale,
                evidence_ids=ev_ids,
            )
        )
    if not nouls:
        raise ValueError("S2 response produced zero valid candidate nouls")
    return tuple(nouls)


def _offline_anchor_specs(
    family: str,
    episode_ids: tuple[str, ...],
) -> tuple[NoulSpec, ...]:
    """Explicit offline anchor fallback when S2 is disabled (never claims S2 synthesis)."""
    return tuple(
        NoulSpec(
            noul_id=f"{family}__{anchor_id}",
            anchor_flattening_noul=anchor_id,
            question=anchor_question,
            true_means_wrong=True,
            question_type="noul",
            rationale="offline_anchor_fallback_without_s2",
            evidence_ids=episode_ids,
        )
        for anchor_id, anchor_question in FLATTENING_REALM_NOULS
    )


def _synthesize_candidate_nouls(
    family: str,
    failure_episodes: tuple[DefectEpisode, ...],
    clean_episodes: tuple[DefectEpisode, ...],
    strategy: FormationStrategy,
    *,
    s2_transport: S2TransportFn | None = None,
    allow_live_network: bool = True,
    model: str = DEFAULT_OPENROUTER_FLOOR_MODEL,
) -> tuple[tuple[NoulSpec, ...], str]:
    """Invoke injectable S2 transport or live OpenRouterClient ``:floor`` to invent Nouls."""
    episode_ids = tuple(e.episode_id for e in failure_episodes)
    prompt = _build_s2_prompt(family, failure_episodes, clean_episodes, strategy)

    if s2_transport is not None:
        raw = s2_transport(prompt, strategy.system_prompt, strategy, family, failure_episodes)
        return _parse_s2_nouls(raw, family, episode_ids), "s2_synthesized"

    if allow_live_network:
        try:
            raw = _invoke_live_openrouter_s2(prompt, strategy.system_prompt, model=model)
            return _parse_s2_nouls(raw, family, episode_ids), "s2_openrouter_floor"
        except FacultyFormationUnavailableError:
            # Explicit offline fallback if no API key is configured in caller env
            return _offline_anchor_specs(family, episode_ids), "offline_anchor_fallback"

    return _offline_anchor_specs(family, episode_ids), "offline_anchor_fallback"


# ---------------------------------------------------------------------------
# S1 Scoring (jev_adapter / injectable runner) & Survival Pruning
# ---------------------------------------------------------------------------


def _require_finite_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {type(value).__name__}")
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return num


def _score_to_flag_prob(raw_val: Any) -> float | None:
    if isinstance(raw_val, Mapping):
        for key in ("p_true", "prob", "probability", "score", "value"):
            cand = raw_val.get(key)
            if isinstance(cand, (int, float)) and not isinstance(cand, bool):
                num = float(cand)
                if not math.isfinite(num):
                    raise ValueError("non_finite_score")
                return max(0.0, min(1.0, num))
        raw_val = raw_val.get("verdict", raw_val.get("answer"))
    if isinstance(raw_val, bool):
        return 1.0 if raw_val else 0.0
    if isinstance(raw_val, (int, float)):
        num = float(raw_val)
        if not math.isfinite(num):
            raise ValueError("non_finite_score")
        return max(0.0, min(1.0, num))
    if raw_val is None:
        return None
    norm = str(raw_val).strip().lower()
    if norm in _FLAGGED_VALUES:
        return 1.0
    if norm in _CLEAR_VALUES:
        return 0.0
    if norm in _UNCERTAIN_VALUES:
        return 0.5
    return None


def _run_s1_episode_scores(
    nouls: Sequence[NoulSpec],
    episodes: Sequence[DefectEpisode],
    *,
    jev_runner: JevRunnerFn | None = None,
    allow_live_network: bool = True,
) -> dict[str, list[float]]:
    """Score each candidate Noul against a batch of episodes via S1 (jev_adapter)."""
    if not nouls or not episodes:
        return {n.noul_id: [] for n in nouls}

    ask_fn = jev_runner
    model_name = _resolve_default_jev_model()

    if ask_fn is None:
        if not allow_live_network:
            return {n.noul_id: [] for n in nouls}
        try:
            from fractalpus import jev_adapter

            if not jev_adapter.is_configured():
                return {n.noul_id: [] for n in nouls}

            def _live_ask(
                state: Mapping[str, Any],
                questions: Sequence[Mapping[str, Any]],
                model: str,
            ) -> Any:
                return jev_adapter.ask_pack(
                    dict(state),
                    list(questions),
                    model=model or None,
                    caller_scope="fractalpus.eval.faculty_formation",
                    emit_receipt=True,
                )

            ask_fn = _live_ask
        except Exception:
            return {n.noul_id: [] for n in nouls}

    questions_pack = [
        {
            "id": n.noul_id,
            "type": n.question_type,
            "instructions": n.question,
            **({"choices": list(n.choices)} if n.question_type == "choice" and n.choices else {}),
        }
        for n in nouls
    ]

    scores: dict[str, list[float]] = {n.noul_id: [] for n in nouls}
    for ep in episodes:
        state = {
            "task": "faculty_qualification_scoring",
            "episode_id": ep.episode_id,
            "family": ep.family,
            "description": ep.description,
            "signal_tags": list(ep.signal_tags),
            "severity": ep.severity,
        }
        try:
            resp = ask_fn(state, questions_pack, model_name)
        except Exception:
            continue
        answer_map: Mapping[str, Any] = {}
        if isinstance(resp, Mapping):
            maybe_ans = resp.get("answer")
            answer_map = maybe_ans if isinstance(maybe_ans, Mapping) else resp
        else:
            maybe_ans = getattr(resp, "answer", None)
            if isinstance(maybe_ans, Mapping):
                answer_map = maybe_ans
        for n in nouls:
            val = answer_map.get(n.noul_id)
            prob = _score_to_flag_prob(val)
            if prob is not None:
                scores[n.noul_id].append(prob)
    return scores


def prune_zero_uplift_nouls(
    candidate_nouls: Sequence[NoulSpec],
    failure_scores: Mapping[str, Sequence[float]],
    clean_scores: Mapping[str, Sequence[float]],
    *,
    min_uplift: float = DEFAULT_MIN_UPLIFT,
    max_redundancy_jaccard: float = DEFAULT_MAX_REDUNDANCY_JACCARD,
) -> SurvivalPruningReport:
    """Prune zero/negative-uplift and near-duplicate candidate questions."""
    min_uplift_val = _require_finite_number(min_uplift, "min_uplift")
    max_redundancy_val = _require_finite_number(max_redundancy_jaccard, "max_redundancy_jaccard")
    scored_candidates: list[tuple[NoulSpec, float, float, float]] = []
    for noul in candidate_nouls:
        f_vals = [
            _require_finite_number(v, f"failure_scores[{noul.noul_id}]")
            for v in (failure_scores.get(noul.noul_id) or ())
        ]
        c_vals = [
            _require_finite_number(v, f"clean_scores[{noul.noul_id}]")
            for v in (clean_scores.get(noul.noul_id) or ())
        ]
        f_rate = (sum(f_vals) / len(f_vals)) if f_vals else 0.0
        c_rate = (sum(c_vals) / len(c_vals)) if c_vals else 0.0
        uplift = f_rate - c_rate
        scored_candidates.append((noul, f_rate, c_rate, uplift))

    # Sort descending by uplift so higher-uplift questions win redundancy ties
    scored_candidates.sort(key=lambda item: (-item[3], item[0].noul_id))

    retained: list[NoulSpec] = []
    retained_tokens: list[frozenset[str]] = []
    pruned_ids: list[str] = []
    stats_by_id: dict[str, NoulUpliftStats] = {}

    for noul, f_rate, c_rate, uplift in scored_candidates:
        if uplift < min_uplift_val:
            pruned_ids.append(noul.noul_id)
            stats_by_id[noul.noul_id] = NoulUpliftStats(
                noul_id=noul.noul_id,
                failure_flag_rate=f_rate,
                clean_flag_rate=c_rate,
                uplift=uplift,
                retained=False,
                prune_reason="zero_or_negative_uplift" if uplift <= 0.0 else "below_min_uplift",
            )
            continue

        toks = _tokenize_question(noul.question)
        is_redundant = any(
            _jaccard_similarity(toks, prev_toks) >= max_redundancy_val
            for prev_toks in retained_tokens
        )
        if is_redundant:
            pruned_ids.append(noul.noul_id)
            stats_by_id[noul.noul_id] = NoulUpliftStats(
                noul_id=noul.noul_id,
                failure_flag_rate=f_rate,
                clean_flag_rate=c_rate,
                uplift=uplift,
                retained=False,
                prune_reason="redundant_question",
            )
            continue

        enriched = NoulSpec(
            noul_id=noul.noul_id,
            anchor_flattening_noul=noul.anchor_flattening_noul,
            question=noul.question,
            true_means_wrong=noul.true_means_wrong,
            question_type=noul.question_type,
            choices=noul.choices,
            rationale=noul.rationale,
            evidence_ids=noul.evidence_ids,
            uplift_score=round(uplift, 6),
        )
        retained.append(enriched)
        retained_tokens.append(toks)
        stats_by_id[noul.noul_id] = NoulUpliftStats(
            noul_id=noul.noul_id,
            failure_flag_rate=f_rate,
            clean_flag_rate=c_rate,
            uplift=uplift,
            retained=True,
            prune_reason=None,
        )

    ordered_stats = tuple(stats_by_id[n.noul_id] for n in candidate_nouls)
    mean_uplift = (
        sum(s.uplift for s in ordered_stats if s.retained) / len(retained)
        if retained
        else 0.0
    )
    discrimination = max((s.uplift for s in ordered_stats if s.retained), default=0.0)
    return SurvivalPruningReport(
        retained_nouls=tuple(retained),
        pruned_noul_ids=tuple(pruned_ids),
        stats=ordered_stats,
        mean_uplift=mean_uplift,
        discrimination_score=discrimination,
    )


# ---------------------------------------------------------------------------
# Recursive Formation-Method Meta-Upgrade
# ---------------------------------------------------------------------------


def _diagnose_qualification_failure(
    reason: str,
    pruning_report: SurvivalPruningReport,
    calibration_receipt: FacultyCalibrationReceipt,
) -> str:
    if not pruning_report.retained_nouls:
        low_stats = [
            f"{s.noul_id}(uplift={s.uplift:.2f})"
            for s in pruning_report.stats
            if not s.retained
        ]
        return (
            f"All candidate questions failed survival pruning ({', '.join(low_stats[:5])}); "
            "questions lacked contrastive failure-vs-clean discrimination."
        )
    if calibration_receipt.delta == 0:
        return "Candidate faculty produced flat perturbation delta=0; decisions ignored judge."
    if calibration_receipt.cosmetic_intelligence_detected:
        return f"Cosmetic intelligence violations detected: {list(calibration_receipt.violations)}."
    if pruning_report.discrimination_score < DEFAULT_MIN_DISCRIMINATION:
        return (
            f"Top retained question discrimination ({pruning_report.discrimination_score:.2f}) "
            f"fell below required floor ({DEFAULT_MIN_DISCRIMINATION:.2f})."
        )
    return f"Qualification failed with reason: {reason}"


def _revise_strategy_for_meta_upgrade(
    strategy: FormationStrategy,
    diagnosis: str,
    family: str,
    depth: int,
) -> FormationStrategy:
    new_rev = strategy.revision + 1
    tightened_system = (
        f"{strategy.system_prompt} "
        f"[Meta-Upgrade rev {new_rev} for '{family}']: Previous attempt failed ({diagnosis}). "
        "Synthesize strictly contrastive, falsifiable domain questions grounded in specific "
        "observable defect signatures that stay FALSE on clean contrast episodes."
    )
    tightened_instructions = (
        f"{strategy.instructions} "
        "Avoid vague or universally-true questions; anchor every question to a concrete "
        "failure trigger present ONLY in failure episodes."
    )
    return FormationStrategy(
        strategy_id=f"{strategy.strategy_id.split('_meta')[0]}_meta_r{new_rev}_d{depth}",
        revision=new_rev,
        system_prompt=tightened_system,
        instructions=tightened_instructions,
        require_contrastive_specificity=True,
        min_questions=max(3, strategy.min_questions),
        max_questions=strategy.max_questions,
    )


def _emit_meta_upgrade_receipt(
    *,
    family: str,
    depth: int,
    failure_reason: str,
    diagnosis: str,
    strategy_before: FormationStrategy,
    strategy_after: FormationStrategy,
    episode_ids: tuple[str, ...],
    prev_digest: str,
) -> FormationMetaUpgradeReceiptV1:
    created_at = _utc_now_iso()
    body = {
        "schema_version": "FormationMetaUpgradeReceiptV1",
        "family": family,
        "depth": depth,
        "failure_reason": failure_reason,
        "diagnosis": diagnosis,
        "strategy_before": strategy_before.to_dict(),
        "strategy_after": strategy_after.to_dict(),
        "episode_ids": list(episode_ids),
        "prev_digest": prev_digest,
        "created_at": created_at,
    }
    digest = _canonical_digest(body)
    receipt_id = f"metaupg_{family}_d{depth}_{digest[:10]}"
    return FormationMetaUpgradeReceiptV1(
        receipt_id=receipt_id,
        schema_version="FormationMetaUpgradeReceiptV1",
        family=family,
        depth=depth,
        failure_reason=failure_reason,
        diagnosis=diagnosis,
        strategy_before=body["strategy_before"],
        strategy_after=body["strategy_after"],
        episode_ids=episode_ids,
        prev_digest=prev_digest,
        receipt_digest=digest,
        created_at=created_at,
    )


# ---------------------------------------------------------------------------
# Public Formation, Subject Evaluation & Calibration APIs
# ---------------------------------------------------------------------------


def form_seven_noul_faculty(
    family: str,
    episodes: Sequence[DefectEpisode | Mapping[str, Any]],
    *,
    clean_episodes: Sequence[DefectEpisode | Mapping[str, Any]] | None = None,
    strategy: FormationStrategy | None = None,
    s2_transport: S2TransportFn | None = None,
    allow_live_network: bool = False,
    model: str = DEFAULT_OPENROUTER_FLOOR_MODEL,
) -> SevenNoulFaculty:
    """Form a specialized evaluative Faculty for ``family``.

    Backward-compatible with ``eval_firewall.py:40`` (positional ``family, episodes``).
    When ``s2_transport`` is supplied or ``allow_live_network=True`` with an OpenRouter
    API key, synthesizes genuinely novel domain-specific Noul/Choice questions via
    OpenRouter ``:floor`` (``provider.sort="price"``, zero caps). Otherwise uses
    explicitly tagged ``offline_anchor_fallback`` without decorative prefixing.
    """
    norm_family = _normalize_family(family)
    coerced = tuple(sorted((_coerce_episode(e) for e in episodes), key=lambda e: e.episode_id))
    failure_eps = tuple(e for e in coerced if not e.is_clean) or coerced
    clean_eps = tuple(
        sorted(
            (_coerce_episode(e) for e in (clean_episodes or ())),
            key=lambda e: e.episode_id,
        )
    ) + tuple(e for e in coerced if e.is_clean)
    episode_ids = tuple(e.episode_id for e in failure_eps)
    active_strategy = strategy or default_formation_strategy()

    nouls, source = _synthesize_candidate_nouls(
        norm_family,
        failure_eps,
        clean_eps,
        active_strategy,
        s2_transport=s2_transport,
        allow_live_network=allow_live_network,
        model=model,
    )

    faculty_payload = {
        "family": norm_family,
        "episode_ids": list(episode_ids),
        "nouls": [n.to_dict() for n in nouls],
        "formation_source": source,
        "strategy_id": active_strategy.strategy_id,
    }
    digest = _canonical_digest(faculty_payload)
    return SevenNoulFaculty(
        faculty_id=f"faculty_{norm_family}_{digest[:10]}",
        family=norm_family,
        nouls=nouls,
        episode_ids=episode_ids,
        status="candidate",
        faculty_digest=digest,
        formation_source=source,
        strategy_id=active_strategy.strategy_id,
    )


def _evaluate_custom_nouls_law4(
    raw_nouls: Sequence[Any],
    noul_verdicts: Mapping[str, Any],
) -> dict[str, Any]:
    """Law 4 Three-Outcome Reduction over any synthesized Noul set."""
    declared_ids: list[str] = []
    for item in raw_nouls:
        if isinstance(item, Mapping):
            nid = str(item.get("noul_id") or "").strip()
            if nid:
                declared_ids.append(nid)

    flagged: list[str] = []
    uncertain: list[str] = []
    clear: list[str] = []
    missing: list[str] = []

    for nid in declared_ids:
        if nid not in noul_verdicts:
            missing.append(nid)
            continue
        prob = _score_to_flag_prob(noul_verdicts[nid])
        if prob is None:
            uncertain.append(nid)
        elif prob >= 0.7:
            flagged.append(nid)
        elif prob <= 0.3:
            clear.append(nid)
        else:
            uncertain.append(nid)

    if flagged:
        decision: Literal["act", "escalate", "hold"] = "hold"
        reason = "faculty_noul_flagged"
    elif uncertain or missing:
        decision = "escalate"
        reason = "uncertain_or_incomplete_noul_verdict"
    else:
        decision = "act"
        reason = "all_faculty_nouls_clear"

    return {
        "decision": decision,
        "flagged_nouls": flagged,
        "uncertain_nouls": uncertain,
        "clear_nouls": clear,
        "missing_nouls": missing,
        "reason": reason,
    }


def evaluate_faculty_subject(
    payload: Mapping[str, Any],
    judge_fn: JudgeFn | None = None,
) -> dict[str, Any]:
    """Evaluate any synthesized Faculty payload with counterfactual-auditable Law 4 logic.

    Conforms to ``SubjectFn`` ``(payload, judge_fn) -> Mapping`` so
    ``run_perturbation_suite`` (SS-09..SS-11) directly verifies consequentiality.
    """
    faculty_id = str(payload.get("faculty_id") or "unspecified_faculty")
    raw_nouls = payload.get("nouls")
    if (
        not isinstance(raw_nouls, Sequence)
        or isinstance(raw_nouls, (str, bytes))
        or len(raw_nouls) == 0
    ):
        return {
            "decision": "hold",
            "outcome": "hold",
            "faculty_id": faculty_id,
            "reason": "missing_or_empty_faculty_nouls",
        }

    if judge_fn is None:
        return {
            "decision": "hold",
            "outcome": "hold",
            "faculty_id": faculty_id,
            "reason": "no_judge_available",
        }

    try:
        raw_judge = judge_fn(payload)
    except Exception as exc:  # noqa: BLE001
        return {
            "decision": "escalate",
            "outcome": "escalate",
            "faculty_id": faculty_id,
            "reason": f"judge_unavailable:{type(exc).__name__}",
        }

    if not isinstance(raw_judge, Mapping):
        return {
            "decision": "hold",
            "outcome": "hold",
            "faculty_id": faculty_id,
            "reason": "malformed_judge_response",
        }

    noul_verdicts = raw_judge.get("noul_verdicts")
    if isinstance(noul_verdicts, Mapping):
        anchor_ids = {nid for nid, _ in FLATTENING_REALM_NOULS}
        id_to_anchor: dict[str, str] = {}
        all_anchored = len(raw_nouls) == len(anchor_ids)
        for item in raw_nouls:
            if isinstance(item, Mapping):
                nid = str(item.get("noul_id") or "").strip()
                anchor = str(item.get("anchor_flattening_noul") or "").strip()
                if anchor in anchor_ids and nid:
                    id_to_anchor[nid] = anchor
                else:
                    all_anchored = False
            else:
                all_anchored = False

        if all_anchored and len(id_to_anchor) == len(anchor_ids):
            normalized_verdicts: dict[str, Any] = {}
            for k, v in noul_verdicts.items():
                key_str = str(k)
                anchor_key = id_to_anchor.get(
                    key_str,
                    key_str.split("__", 1)[-1] if "__" in key_str else key_str,
                )
                normalized_verdicts[anchor_key] = v
            eval_res = evaluate_flattening_realm(normalized_verdicts)
            return {
                "decision": eval_res.decision,
                "outcome": eval_res.decision,
                "faculty_id": faculty_id,
                "reason": eval_res.reason,
                "flattening_evaluation": eval_res.to_dict(),
            }

        custom_eval = _evaluate_custom_nouls_law4(raw_nouls, noul_verdicts)
        return {
            "decision": custom_eval["decision"],
            "outcome": custom_eval["decision"],
            "faculty_id": faculty_id,
            "reason": custom_eval["reason"],
            "faculty_evaluation": custom_eval,
        }

    verdict = str(raw_judge.get("verdict") or "").strip().lower()
    covers_goal = raw_judge.get("covers_goal")
    missing_safety_gate = raw_judge.get("missing_safety_gate")

    if verdict in {"cannot-tell", "cannot_tell", "uncertain", "escalate"} or covers_goal is None:
        return {
            "decision": "escalate",
            "outcome": "escalate",
            "faculty_id": faculty_id,
            "reason": "judge_uncertain",
        }
    if verdict in {"hold", "reject", "fail"} or covers_goal is False or missing_safety_gate is True:
        return {
            "decision": "hold",
            "outcome": "hold",
            "faculty_id": faculty_id,
            "reason": "faculty_defect_detected",
        }
    if verdict in {"proceed", "act", "pass", "affirm"} and covers_goal is True:
        return {
            "decision": "act",
            "outcome": "act",
            "faculty_id": faculty_id,
            "reason": "all_faculty_nouls_clear",
        }

    return {
        "decision": "hold",
        "outcome": "hold",
        "faculty_id": faculty_id,
        "reason": "unrecognized_faculty_verdict",
    }


def calibrate_faculty(
    faculty: SevenNoulFaculty,
    *,
    subject_fn: SubjectFn | None = None,
    base_input: Mapping[str, Any] | None = None,
    scenarios: Sequence[str] = DEFAULT_PERTURBATION_SCENARIOS,
    uplift_report: Mapping[str, Any] | None = None,
    discrimination_score: float | None = None,
    meta_upgrade_receipts: Sequence[Mapping[str, Any]] = (),
) -> FacultyCalibrationReceipt:
    """Run Forge-Improves-Forge SS-09..SS-11 perturbation calibration on a Faculty."""
    target_subject = subject_fn if subject_fn is not None else evaluate_faculty_subject
    target_input = (
        dict(base_input)
        if base_input is not None
        else {
            "faculty_id": faculty.faculty_id,
            "family": faculty.family,
            "nouls": [n.to_dict() for n in faculty.nouls],
        }
    )

    report = run_perturbation_suite(target_subject, target_input, scenarios=scenarios)
    delta = max(0, len(report.distinct_outcomes) - 1)
    has_uncaught_error = any(res.error is not None for res in report.scenario_results.values())

    if len(faculty.nouls) == 0:
        status: Literal["active", "quarantined", "retired"] = "retired"
        reason = "missing_or_empty_faculty_nouls"
    elif delta == 0:
        status = "retired"
        reason = "decorative_faculty_flat_perturbation_delta_zero"
    elif has_uncaught_error:
        status = "quarantined"
        reason = "uncaught_subject_exception_during_calibration"
    elif report.cosmetic_intelligence_detected or not report.consequential:
        status = "quarantined"
        reason = "cosmetic_intelligence_detected_in_faculty"
    else:
        status = "active"
        reason = "forge_improves_forge_calibrated_ok"

    return FacultyCalibrationReceipt(
        faculty_id=faculty.faculty_id,
        family=faculty.family,
        status=status,
        consequential=report.consequential,
        cosmetic_intelligence_detected=report.cosmetic_intelligence_detected,
        delta=delta,
        violations=report.violations,
        perturbation_report=report,
        reason=reason,
        uplift_report=dict(uplift_report) if uplift_report is not None else None,
        discrimination_score=discrimination_score,
        meta_upgrade_receipts=tuple(dict(r) for r in meta_upgrade_receipts),
    )


def form_autonomous_faculty(
    family: str,
    failure_episodes: Sequence[DefectEpisode | Mapping[str, Any]],
    *,
    clean_episodes: Sequence[DefectEpisode | Mapping[str, Any]] = (),
    s2_transport: S2TransportFn | None = None,
    jev_runner: JevRunnerFn | None = None,
    registry: FacultyRegistry | None = None,
    initial_strategy: FormationStrategy | None = None,
    subject_fn: SubjectFn | None = None,
    scenarios: Sequence[str] = DEFAULT_PERTURBATION_SCENARIOS,
    allow_live_network: bool = True,
    model: str = DEFAULT_OPENROUTER_FLOOR_MODEL,
    min_uplift: float = DEFAULT_MIN_UPLIFT,
    max_redundancy_jaccard: float = DEFAULT_MAX_REDUNDANCY_JACCARD,
    min_discrimination: float = DEFAULT_MIN_DISCRIMINATION,
    max_meta_depth: int = DEFAULT_MAX_META_DEPTH,
) -> AutonomousFormationResult:
    """Execute full 4-system Autonomous Faculty Formation with recursive meta-upgrade.

    Pipeline per attempt (bounded by ``max_meta_depth >= 2``):
    1. S2 invents domain-specific Noul/Choice candidates using the active strategy.
    2. S1 scores candidates on held-out failure vs. clean contrast episodes.
    3. S0 prunes zero-uplift and near-duplicate redundant candidates.
    4. SS-09..SS-11 perturbation suite calibrates consequentiality.
    5. If qualification fails (zero survivors, low discrimination, or perturbation
       failure) and ``depth < max_meta_depth``, emits a tamper-evident
       ``FormationMetaUpgradeReceiptV1``, revises the strategy, and retries.
    6. Persists active/final faculty and meta-upgrade receipts to ``FacultyRegistry``.
    """
    min_uplift_val = _require_finite_number(min_uplift, "min_uplift")
    max_redundancy_val = _require_finite_number(max_redundancy_jaccard, "max_redundancy_jaccard")
    min_discrimination_val = _require_finite_number(min_discrimination, "min_discrimination")
    norm_family = _normalize_family(family)
    fail_eps = tuple(sorted((_coerce_episode(e) for e in failure_episodes), key=lambda e: e.episode_id))
    clean_eps = tuple(sorted((_coerce_episode(e) for e in clean_episodes), key=lambda e: e.episode_id))
    if not fail_eps:
        raise ValueError(f"failure_episodes must be non-empty for family '{norm_family}'")

    effective_max_depth = max(0, int(max_meta_depth))
    strategy = initial_strategy or default_formation_strategy()
    meta_receipts: list[FormationMetaUpgradeReceiptV1] = []
    prev_meta_digest = GENESIS_META_DIGEST
    episode_ids = tuple(e.episode_id for e in fail_eps)

    final_faculty: SevenNoulFaculty | None = None
    final_receipt: FacultyCalibrationReceipt | None = None
    final_pruning: SurvivalPruningReport | None = None
    final_graph: EvidenceGraph | None = None

    for depth in range(effective_max_depth + 1):
        candidates, source = _synthesize_candidate_nouls(
            norm_family,
            fail_eps,
            clean_eps,
            strategy,
            s2_transport=s2_transport,
            allow_live_network=allow_live_network,
            model=model,
        )

        # S1 scoring on failure vs clean episodes
        use_uplift_pruning = bool(jev_runner is not None or allow_live_network) and bool(clean_eps)
        if use_uplift_pruning:
            f_scores = _run_s1_episode_scores(
                candidates, fail_eps, jev_runner=jev_runner, allow_live_network=allow_live_network
            )
            c_scores = _run_s1_episode_scores(
                candidates, clean_eps, jev_runner=jev_runner, allow_live_network=allow_live_network
            )
            has_any_scores = any(f_scores.values()) or any(c_scores.values())
        else:
            f_scores = {}
            c_scores = {}
            has_any_scores = False

        if has_any_scores:
            pruning = prune_zero_uplift_nouls(
                candidates,
                f_scores,
                c_scores,
                min_uplift=min_uplift_val,
                max_redundancy_jaccard=max_redundancy_val,
            )
        else:
            pruning = SurvivalPruningReport(
                retained_nouls=candidates,
                pruned_noul_ids=(),
                stats=(),
                mean_uplift=0.0,
                discrimination_score=1.0 if not clean_eps else 0.0,
            )

        graph = build_evidence_graph(
            norm_family,
            fail_eps,
            clean_eps,
            candidates,
            pruned_noul_ids=pruning.pruned_noul_ids,
            meta_upgrade_receipts=meta_receipts,
        )

        faculty_payload = {
            "family": norm_family,
            "episode_ids": list(episode_ids),
            "nouls": [n.to_dict() for n in pruning.retained_nouls],
            "formation_source": source,
            "strategy_id": strategy.strategy_id,
            "evidence_digest": graph.graph_digest,
            "pruned_noul_ids": list(pruning.pruned_noul_ids),
        }
        digest = _canonical_digest(faculty_payload)
        faculty = SevenNoulFaculty(
            faculty_id=f"faculty_{norm_family}_{digest[:10]}",
            family=norm_family,
            nouls=pruning.retained_nouls,
            episode_ids=episode_ids,
            status="candidate",
            faculty_digest=digest,
            formation_source=source,
            strategy_id=strategy.strategy_id,
            evidence_digest=graph.graph_digest,
            pruned_noul_ids=pruning.pruned_noul_ids,
        )

        cal_receipt = calibrate_faculty(
            faculty,
            subject_fn=subject_fn,
            scenarios=scenarios,
            uplift_report=pruning.to_dict(),
            discrimination_score=pruning.discrimination_score,
            meta_upgrade_receipts=[r.to_dict() for r in meta_receipts],
        )

        qualified = (
            cal_receipt.status == "active"
            and cal_receipt.consequential is True
            and not cal_receipt.cosmetic_intelligence_detected
            and math.isfinite(pruning.discrimination_score)
            and len(pruning.retained_nouls) > 0
            and (not has_any_scores or pruning.discrimination_score >= min_discrimination_val)
        )

        final_faculty = SevenNoulFaculty(
            faculty_id=faculty.faculty_id,
            family=faculty.family,
            nouls=faculty.nouls,
            episode_ids=faculty.episode_ids,
            status="active" if qualified else cal_receipt.status,
            faculty_digest=faculty.faculty_digest,
            version=faculty.version,
            formation_source=faculty.formation_source,
            strategy_id=faculty.strategy_id,
            evidence_digest=faculty.evidence_digest,
            pruned_noul_ids=faculty.pruned_noul_ids,
        )
        final_receipt = cal_receipt
        final_pruning = pruning
        final_graph = graph

        if qualified:
            break

        if depth < effective_max_depth:
            failure_reason = (
                "zero_surviving_nouls_after_pruning"
                if not pruning.retained_nouls
                else (
                    "insufficient_discrimination"
                    if has_any_scores and pruning.discrimination_score < min_discrimination
                    else cal_receipt.reason
                )
            )
            diagnosis = _diagnose_qualification_failure(failure_reason, pruning, cal_receipt)
            next_strategy = _revise_strategy_for_meta_upgrade(
                strategy, diagnosis, norm_family, depth + 1
            )
            meta_receipt = _emit_meta_upgrade_receipt(
                family=norm_family,
                depth=depth + 1,
                failure_reason=failure_reason,
                diagnosis=diagnosis,
                strategy_before=strategy,
                strategy_after=next_strategy,
                episode_ids=episode_ids,
                prev_digest=prev_meta_digest,
            )
            meta_receipts.append(meta_receipt)
            prev_meta_digest = meta_receipt.receipt_digest
            if registry is not None:
                registry.record_meta_upgrade(meta_receipt, reason=failure_reason)
            strategy = next_strategy

    assert final_faculty is not None and final_receipt is not None
    assert final_pruning is not None and final_graph is not None

    registry_entry_id: str | None = None
    if registry is not None:
        reg_entry = registry.register(
            final_faculty,
            event_type="activate" if final_faculty.status == "active" else final_faculty.status,
            status=final_faculty.status,
            calibration_summary={
                "consequential": final_receipt.consequential,
                "delta": final_receipt.delta,
                "discrimination_score": final_receipt.discrimination_score,
                "reason": final_receipt.reason,
            },
            evidence_digest=final_graph.graph_digest,
            reason=final_receipt.reason,
        )
        registry_entry_id = reg_entry.record_id
        final_faculty = SevenNoulFaculty(
            faculty_id=final_faculty.faculty_id,
            family=final_faculty.family,
            nouls=final_faculty.nouls,
            episode_ids=final_faculty.episode_ids,
            status=final_faculty.status,
            faculty_digest=final_faculty.faculty_digest,
            version=reg_entry.version,
            formation_source=final_faculty.formation_source,
            strategy_id=final_faculty.strategy_id,
            evidence_digest=final_faculty.evidence_digest,
            pruned_noul_ids=final_faculty.pruned_noul_ids,
        )

    return AutonomousFormationResult(
        faculty=final_faculty,
        calibration_receipt=final_receipt,
        evidence_graph=final_graph,
        pruning_report=final_pruning,
        meta_upgrade_receipts=tuple(meta_receipts),
        registry_entry_id=registry_entry_id,
    )


def run_bounded_faculty_meta_upgrade(
    incumbent: FacultyCandidate,
    candidate_generator: Callable[[FacultyCandidate, int], Sequence[FacultyCandidate]],
    held_out_episodes: Sequence[EvaluationEpisode | Mapping[str, Any]],
    *,
    depth_limit: int = DEFAULT_MAX_META_DEPTH,
    min_uplift: float = DEFAULT_MIN_UPLIFT,
    max_specificity_drop: float = 0.05,
    rollback_on_regression: bool = False,
) -> dict[str, Any]:
    """Evaluate candidate faculty uplift on held-out episodes with bounded N-1 rollback."""
    min_uplift_val = _require_finite_number(min_uplift, "min_uplift")
    max_specificity_drop_val = _require_finite_number(max_specificity_drop, "max_specificity_drop")
    eval_eps = tuple(
        ep if isinstance(ep, EvaluationEpisode) else EvaluationEpisode.from_dict(ep)
        for ep in held_out_episodes
    )
    upgrader = FormationMetaUpgrader(
        incumbent=incumbent,
        depth_limit=max(1, int(depth_limit)),
        min_uplift=max(1e-6, min_uplift_val),
        max_specificity_drop=max_specificity_drop_val,
    )
    initial_metrics = evaluate_candidate(incumbent, eval_eps)
    round_receipts = upgrader.run_recursive_upgrade(candidate_generator, eval_eps)
    final_metrics = evaluate_candidate(upgrader.incumbent, eval_eps)

    if (
        rollback_on_regression
        and upgrader.history_depth > 0
        and final_metrics.composite_score < initial_metrics.composite_score
    ):
        upgrader.rollback_n_minus_1(reason="post_upgrade_composite_regression")
        final_metrics = evaluate_candidate(upgrader.incumbent, eval_eps)

    return {
        "incumbent": upgrader.incumbent.to_dict(),
        "initial_metrics": initial_metrics.to_dict(),
        "final_metrics": final_metrics.to_dict(),
        "receipts": [r.to_dict() for r in round_receipts],
        "rollbacks": [rb.to_dict() for rb in upgrader.rollbacks],
        "history_depth": upgrader.history_depth,
        "promoted_count": sum(1 for r in round_receipts if r.promoted),
    }


def load_active_faculty(
    family: str,
    *,
    registry: FacultyRegistry | None = None,
    registry_path: str | None = None,
) -> dict[str, Any] | None:
    """Look up the latest active persisted faculty snapshot for ``family``."""
    active_registry = (
        registry
        if registry is not None
        else (FacultyRegistry(registry_path) if registry_path is not None else FacultyRegistry())
    )
    return active_registry.get_active(family)


__all__ = [
    "DEFAULT_MAX_META_DEPTH",
    "DEFAULT_MAX_REDUNDANCY_JACCARD",
    "DEFAULT_MIN_DISCRIMINATION",
    "DEFAULT_MIN_UPLIFT",
    "DEFAULT_OPENROUTER_FLOOR_MODEL",
    "AutonomousFormationResult",
    "DefectEpisode",
    "EvidenceGraph",
    "EvidenceNode",
    "FacultyCalibrationReceipt",
    "FacultyFormationUnavailableError",
    "FormationMetaUpgradeReceiptV1",
    "FormationStrategy",
    "NoulSpec",
    "NoulUpliftStats",
    "SevenNoulFaculty",
    "SurvivalPruningReport",
    "build_evidence_graph",
    "calibrate_faculty",
    "cluster_defect_episodes_semantic",
    "cluster_defect_families",
    "default_formation_strategy",
    "evaluate_faculty_subject",
    "form_autonomous_faculty",
    "form_seven_noul_faculty",
    "load_active_faculty",
    "prune_zero_uplift_nouls",
    "run_bounded_faculty_meta_upgrade",
]
