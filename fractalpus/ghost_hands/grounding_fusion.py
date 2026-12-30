"""Hybrid deterministic-first grounding fusion (A11y tree -> hosted Jev Vision).

Tries the active platform accessibility extractor cell (``a11y_tree``) first
at zero API cost. Escalates to hosted ``HOSTED_JEV_MODEL_ID`` Vision
(``jev_vision_fusion``) only when accessibility extraction is unavailable,
empty, low-confidence, ambiguous, canvas/custom-control, disabled, or forced.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.ghost_hands.a11y_cells import (
    A11yExtractorCell,
    A11yNode,
    A11yTreeSnapshot,
    get_active_a11y_cell,
    score_a11y_node,
)
from fractalpus.ghost_hands.grounding_cascade import (
    GroundingTarget,
    resolve_tier2_hosted_jev,
)

GROUNDING_SOURCE_A11Y: str = "a11y_tree"
GROUNDING_SOURCE_JEV_FUSION: str = "jev_vision_fusion"

__all__ = [
    "GROUNDING_SOURCE_A11Y",
    "GROUNDING_SOURCE_JEV_FUSION",
    "GroundingFusionConfig",
    "GroundingFusionEngine",
    "HybridGroundingReceipt",
    "ground_target_hybrid",
]


@dataclass(frozen=True)
class HybridGroundingReceipt:
    """Auditable receipt emitted by :class:`GroundingFusionEngine`."""

    grounding_source: str
    latency_ms: float
    confidence: float
    bbox: tuple[int, int, int, int] | None = None
    center: tuple[int, int] | None = None
    target_query: str = ""
    platform: str = ""
    matched_role: str = ""
    matched_name: str = ""
    escalated: bool = False
    escalation_reason: str | None = None
    hosted_jev_api: bool = False
    model_id: str | None = None
    jev_call_id: str | None = None
    cost_usd_est: float = 0.0
    candidate_count: int = 0
    hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "grounding_source": self.grounding_source,
            "latency_ms": float(self.latency_ms),
            "confidence": float(self.confidence),
            "bbox": list(self.bbox) if self.bbox is not None else None,
            "center": list(self.center) if self.center is not None else None,
            "target_query": self.target_query,
            "platform": self.platform,
            "matched_role": self.matched_role,
            "matched_name": self.matched_name,
            "escalated": bool(self.escalated),
            "escalation_reason": self.escalation_reason,
            "hosted_jev_api": bool(self.hosted_jev_api),
            "model_id": self.model_id,
            "jev_call_id": self.jev_call_id,
            "cost_usd_est": float(self.cost_usd_est),
            "candidate_count": int(self.candidate_count),
            "hit": bool(self.hit),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HybridGroundingReceipt:
        raw_bbox = data.get("bbox")
        bbox = (
            (int(raw_bbox[0]), int(raw_bbox[1]), int(raw_bbox[2]), int(raw_bbox[3]))
            if isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) == 4
            else None
        )
        raw_center = data.get("center")
        center = (
            (int(raw_center[0]), int(raw_center[1]))
            if isinstance(raw_center, (list, tuple)) and len(raw_center) == 2
            else None
        )
        return cls(
            grounding_source=str(data["grounding_source"]),
            latency_ms=float(data.get("latency_ms", 0.0)),
            confidence=float(data.get("confidence", 0.0)),
            bbox=bbox,
            center=center,
            target_query=str(data.get("target_query", "")),
            platform=str(data.get("platform", "")),
            matched_role=str(data.get("matched_role", "")),
            matched_name=str(data.get("matched_name", "")),
            escalated=bool(data.get("escalated", False)),
            escalation_reason=data.get("escalation_reason"),
            hosted_jev_api=bool(data.get("hosted_jev_api", False)),
            model_id=data.get("model_id"),
            jev_call_id=data.get("jev_call_id"),
            cost_usd_est=float(data.get("cost_usd_est", 0.0)),
            candidate_count=int(data.get("candidate_count", 0)),
            hit=bool(data.get("hit", False)),
        )


@dataclass(frozen=True)
class GroundingFusionConfig:
    """Tuning thresholds for deterministic-first A11y + Jev Vision fusion."""

    confidence_threshold: float = 0.72
    ambiguity_margin: float = 0.08
    a11y_timeout_ms: float = 120.0
    max_depth: int = 6
    max_nodes: int = 512
    prefer_a11y: bool = True


def _bbox_center(bbox: tuple[int, int, int, int]) -> tuple[int, int]:
    return (bbox[0] + bbox[2] // 2, bbox[1] + bbox[3] // 2)


def _normalize_a11y_node(item: A11yNode | Mapping[str, Any]) -> A11yNode:
    if isinstance(item, A11yNode):
        return item
    raw_bbox = item.get("bbox", (0, 0, 0, 0))
    if isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) == 4:
        bbox = (int(raw_bbox[0]), int(raw_bbox[1]), int(raw_bbox[2]), int(raw_bbox[3]))
    else:
        bbox = (0, 0, 0, 0)
    return A11yNode(
        node_id=str(item.get("node_id", "")),
        role=str(item.get("role", "")),
        name=str(item.get("name", "")),
        bbox=bbox,
        value=str(item.get("value", "")),
        automation_id=str(item.get("automation_id", "")),
        enabled=bool(item.get("enabled", True)),
        visible=bool(item.get("visible", True)),
        is_canvas_like=bool(item.get("is_canvas_like", False)),
    )


class GroundingFusionEngine:
    """Fuses deterministic accessibility extraction with hosted Jev Vision."""

    def __init__(
        self,
        *,
        cell: A11yExtractorCell | None = None,
        vision_handler: Callable[..., Any] | None = None,
        pyramid: Any | None = None,
        som_grounder: Any | None = None,
        config: GroundingFusionConfig | None = None,
    ) -> None:
        self.cell = cell
        self.vision_handler = vision_handler
        self.pyramid = pyramid
        self.som_grounder = som_grounder
        self.config = config or GroundingFusionConfig()
        self.receipts: list[HybridGroundingReceipt] = []
        self.last_receipt: HybridGroundingReceipt | None = None

    def _record(self, receipt: HybridGroundingReceipt) -> HybridGroundingReceipt:
        self.receipts.append(receipt)
        self.last_receipt = receipt
        return receipt

    def _escalate_to_jev(
        self,
        *,
        target_query: str,
        role: str,
        reason: str,
        platform: str,
        candidate_count: int,
        image_bytes: bytes | None,
        sensitive_regions: Sequence[tuple[int, int, int, int]],
        elapsed_a11y_ms: float,
    ) -> HybridGroundingReceipt:
        t_vis = time.perf_counter()
        if image_bytes is None and self.vision_handler is None:
            latency_ms = elapsed_a11y_ms + (time.perf_counter() - t_vis) * 1000.0
            return self._record(
                HybridGroundingReceipt(
                    grounding_source=GROUNDING_SOURCE_JEV_FUSION,
                    latency_ms=latency_ms,
                    confidence=0.0,
                    bbox=None,
                    center=None,
                    target_query=target_query,
                    platform=platform,
                    escalated=True,
                    escalation_reason=reason,
                    hosted_jev_api=True,
                    model_id=HOSTED_JEV_MODEL_ID,
                    jev_call_id=None,
                    cost_usd_est=0.0,
                    candidate_count=candidate_count,
                    hit=False,
                )
            )

        target = GroundingTarget(
            target_id=target_query or "hybrid_target",
            role=role,
            name=target_query,
            visual_hint=f"{role} {target_query}".strip(),
            sensitive_regions=tuple(sensitive_regions),
        )
        r2 = resolve_tier2_hosted_jev(
            target,
            image_bytes,
            vision_handler=self.vision_handler,
            pyramid=self.pyramid,
            som_grounder=self.som_grounder,
        )
        latency_ms = elapsed_a11y_ms + r2.latency_ms
        return self._record(
            HybridGroundingReceipt(
                grounding_source=GROUNDING_SOURCE_JEV_FUSION,
                latency_ms=latency_ms,
                confidence=float(r2.confidence),
                bbox=r2.bbox,
                center=r2.center,
                target_query=target_query,
                platform=platform,
                escalated=True,
                escalation_reason=reason,
                hosted_jev_api=True,
                model_id=r2.model_id or HOSTED_JEV_MODEL_ID,
                jev_call_id=r2.jev_call_id,
                cost_usd_est=float(r2.cost_usd_est),
                candidate_count=candidate_count,
                hit=bool(r2.hit),
            )
        )

    def ground(
        self,
        target_query: str,
        *,
        role: str = "",
        snapshot: A11yTreeSnapshot | None = None,
        ax_nodes: Sequence[A11yNode | Mapping[str, Any]] | None = None,
        window_handle: Any = None,
        image_bytes: bytes | None = None,
        force_vision: bool = False,
        sensitive_regions: Sequence[tuple[int, int, int, int]] = (),
    ) -> HybridGroundingReceipt:
        t0 = time.perf_counter()

        if force_vision:
            return self._escalate_to_jev(
                target_query=target_query,
                role=role,
                reason="force_vision",
                platform=snapshot.platform if snapshot is not None else "",
                candidate_count=0,
                image_bytes=image_bytes,
                sensitive_regions=sensitive_regions,
                elapsed_a11y_ms=(time.perf_counter() - t0) * 1000.0,
            )

        if not self.config.prefer_a11y:
            return self._escalate_to_jev(
                target_query=target_query,
                role=role,
                reason="a11y_disabled",
                platform=snapshot.platform if snapshot is not None else "",
                candidate_count=0,
                image_bytes=image_bytes,
                sensitive_regions=sensitive_regions,
                elapsed_a11y_ms=(time.perf_counter() - t0) * 1000.0,
            )

        nodes: list[A11yNode]
        platform = ""
        if snapshot is not None:
            nodes = list(snapshot.nodes)
            platform = snapshot.platform
        elif ax_nodes is not None:
            nodes = [_normalize_a11y_node(item) for item in ax_nodes]
        else:
            active_cell = self.cell if self.cell is not None else get_active_a11y_cell()
            if active_cell is None:
                return self._escalate_to_jev(
                    target_query=target_query,
                    role=role,
                    reason="a11y_unavailable",
                    platform="",
                    candidate_count=0,
                    image_bytes=image_bytes,
                    sensitive_regions=sensitive_regions,
                    elapsed_a11y_ms=(time.perf_counter() - t0) * 1000.0,
                )
            extracted = active_cell.extract_tree(
                window_handle=window_handle,
                max_depth=self.config.max_depth,
                max_nodes=self.config.max_nodes,
                timeout_ms=self.config.a11y_timeout_ms,
            )
            nodes = list(extracted.nodes)
            platform = extracted.platform

        candidate_count = len(nodes)
        if not nodes:
            return self._escalate_to_jev(
                target_query=target_query,
                role=role,
                reason="a11y_empty",
                platform=platform,
                candidate_count=0,
                image_bytes=image_bytes,
                sensitive_regions=sensitive_regions,
                elapsed_a11y_ms=(time.perf_counter() - t0) * 1000.0,
            )

        scored: list[tuple[float, A11yNode]] = []
        for node in nodes:
            score = float(score_a11y_node(node, target_query, role=role))
            if score > 0.0:
                scored.append((score, node))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        if not scored:
            return self._escalate_to_jev(
                target_query=target_query,
                role=role,
                reason="a11y_miss",
                platform=platform,
                candidate_count=candidate_count,
                image_bytes=image_bytes,
                sensitive_regions=sensitive_regions,
                elapsed_a11y_ms=elapsed_ms,
            )

        best_score, best_node = scored[0]

        if best_node.is_canvas_like:
            return self._escalate_to_jev(
                target_query=target_query,
                role=role,
                reason="canvas_or_custom_control",
                platform=platform,
                candidate_count=candidate_count,
                image_bytes=image_bytes,
                sensitive_regions=sensitive_regions,
                elapsed_a11y_ms=elapsed_ms,
            )

        if best_score < self.config.confidence_threshold:
            return self._escalate_to_jev(
                target_query=target_query,
                role=role,
                reason="a11y_low_confidence",
                platform=platform,
                candidate_count=candidate_count,
                image_bytes=image_bytes,
                sensitive_regions=sensitive_regions,
                elapsed_a11y_ms=elapsed_ms,
            )

        if (
            len(scored) >= 2
            and scored[1][0] >= self.config.confidence_threshold
            and (best_score - scored[1][0]) <= self.config.ambiguity_margin
        ):
            return self._escalate_to_jev(
                target_query=target_query,
                role=role,
                reason="ambiguous_multi_match",
                platform=platform,
                candidate_count=candidate_count,
                image_bytes=image_bytes,
                sensitive_regions=sensitive_regions,
                elapsed_a11y_ms=elapsed_ms,
            )

        bbox = best_node.bbox
        center = _bbox_center(bbox) if bbox is not None else None
        return self._record(
            HybridGroundingReceipt(
                grounding_source=GROUNDING_SOURCE_A11Y,
                latency_ms=elapsed_ms,
                confidence=best_score,
                bbox=bbox,
                center=center,
                target_query=target_query,
                platform=platform,
                matched_role=best_node.role,
                matched_name=best_node.name,
                escalated=False,
                escalation_reason=None,
                hosted_jev_api=False,
                model_id=None,
                jev_call_id=None,
                cost_usd_est=0.0,
                candidate_count=candidate_count,
                hit=True,
            )
        )

    def summary(self) -> dict[str, Any]:
        total = len(self.receipts)
        hits = sum(1 for r in self.receipts if r.hit)
        a11y_hits = sum(
            1 for r in self.receipts if r.grounding_source == GROUNDING_SOURCE_A11Y and r.hit
        )
        escalated_count = sum(1 for r in self.receipts if r.escalated)
        hosted_calls = sum(1 for r in self.receipts if r.hosted_jev_api)
        total_latency = sum(r.latency_ms for r in self.receipts)
        total_cost = sum(r.cost_usd_est for r in self.receipts)
        return {
            "total_calls": total,
            "hits": hits,
            "hit_rate": (hits / total) if total > 0 else 0.0,
            "a11y_hits": a11y_hits,
            "escalated_calls": escalated_count,
            "hosted_jev_calls": hosted_calls,
            "avg_latency_ms": (total_latency / total) if total > 0 else 0.0,
            "total_cost_usd_est": round(total_cost, 10),
        }


def ground_target_hybrid(
    target_query: str,
    *,
    role: str = "",
    cell: A11yExtractorCell | None = None,
    snapshot: A11yTreeSnapshot | None = None,
    ax_nodes: Sequence[A11yNode | Mapping[str, Any]] | None = None,
    window_handle: Any = None,
    image_bytes: bytes | None = None,
    vision_handler: Callable[..., Any] | None = None,
    pyramid: Any | None = None,
    som_grounder: Any | None = None,
    config: GroundingFusionConfig | None = None,
    force_vision: bool = False,
    sensitive_regions: Sequence[tuple[int, int, int, int]] = (),
) -> HybridGroundingReceipt:
    """Convenience helper invoking :class:`GroundingFusionEngine.ground`."""
    engine = GroundingFusionEngine(
        cell=cell,
        vision_handler=vision_handler,
        pyramid=pyramid,
        som_grounder=som_grounder,
        config=config,
    )
    return engine.ground(
        target_query,
        role=role,
        snapshot=snapshot,
        ax_nodes=ax_nodes,
        window_handle=window_handle,
        image_bytes=image_bytes,
        force_vision=force_vision,
        sensitive_regions=sensitive_regions,
    )
