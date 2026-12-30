"""Base contracts and deterministic scoring for OS Accessibility Extractor Cells."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

_CANVAS_LIKE_ROLES: frozenset[str] = frozenset(
    {
        "canvas",
        "custom",
        "image",
        "graphic",
        "webview",
        "opengl",
        "surface",
    }
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _tokenize(text: str) -> tuple[str, ...]:
    if not text:
        return ()
    return tuple(_TOKEN_RE.findall(text.lower()))


@dataclass(frozen=True)
class A11yNode:
    """Normalized cross-platform accessibility tree node."""

    node_id: str
    role: str
    name: str
    bbox: tuple[int, int, int, int]
    states: tuple[str, ...] = ()
    control_type: str = ""
    platform: str = ""
    automation_id: str = ""
    structural_path: str = ""
    enabled: bool = True
    visible: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def center(self) -> tuple[int, int]:
        x, y, w, h = self.bbox
        return (int(x + w // 2), int(y + h // 2))

    @property
    def is_canvas_like(self) -> bool:
        role_norm = self.role.strip().lower()
        ct_norm = self.control_type.strip().lower()
        if role_norm in _CANVAS_LIKE_ROLES or ct_norm in _CANVAS_LIKE_ROLES:
            return True
        return bool(self.metadata.get("canvas") or self.metadata.get("zero_axtree"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "role": self.role,
            "name": self.name,
            "bbox": list(self.bbox),
            "states": list(self.states),
            "control_type": self.control_type,
            "platform": self.platform,
            "automation_id": self.automation_id,
            "structural_path": self.structural_path,
            "enabled": self.enabled,
            "visible": self.visible,
            "center": list(self.center),
            "is_canvas_like": self.is_canvas_like,
            "metadata": dict(self.metadata),
        }

    def to_ax_dict(self) -> dict[str, Any]:
        """Return a dict compatible with ``grounding_cascade.AXNode``."""
        merged_meta = dict(self.metadata)
        if self.platform:
            merged_meta.setdefault("platform", self.platform)
        if self.automation_id:
            merged_meta.setdefault("automation_id", self.automation_id)
        if self.control_type:
            merged_meta.setdefault("control_type", self.control_type)
        if self.states:
            merged_meta.setdefault("states", list(self.states))
        merged_meta.setdefault("visible", self.visible)
        return {
            "node_id": self.node_id,
            "role": self.role,
            "name": self.name,
            "structural_path": self.structural_path,
            "bbox": self.bbox,
            "enabled": self.enabled,
            "metadata": merged_meta,
        }


@dataclass(frozen=True)
class A11yTreeSnapshot:
    """Point-in-time snapshot extracted from an OS accessibility backend."""

    platform: str
    nodes: tuple[A11yNode, ...]
    root_window: str = ""
    extracted_at_ms: float = 0.0
    backend: str = ""
    complete: bool = True
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "nodes": [n.to_dict() for n in self.nodes],
            "root_window": self.root_window,
            "extracted_at_ms": self.extracted_at_ms,
            "backend": self.backend,
            "complete": self.complete,
            "error": self.error,
        }


def score_a11y_node(node: A11yNode, query: str, role: str = "") -> float:
    """Deterministically score ``node`` against ``query`` and optional ``role``.

    Returns a float in ``[0.0, 1.0]``. Returns ``0.0`` for disabled, invisible,
    or non-positive bounding-box nodes.
    """
    if not node.enabled or not node.visible:
        return 0.0
    _, _, w, h = node.bbox
    if w <= 0 or h <= 0:
        return 0.0

    q_norm = query.strip().lower()
    r_norm = role.strip().lower()
    if not q_norm and not r_norm:
        return 0.0

    score = 0.0
    node_role = node.role.strip().lower()
    node_ct = node.control_type.strip().lower()
    node_name = node.name.strip().lower()
    node_aid = node.automation_id.strip().lower()
    node_path = node.structural_path.strip().lower()
    node_states = " ".join(s.strip().lower() for s in node.states)

    role_weight = 0.25 if q_norm else 1.0
    if r_norm:
        if node_role == r_norm or node_ct == r_norm:
            score += role_weight
        elif r_norm in node_role or r_norm in node_ct:
            score += role_weight * 0.65

    if not q_norm:
        return max(0.0, min(1.0, score))

    q_tokens = _tokenize(q_norm)
    remaining = 1.0 - (role_weight if r_norm else 0.0)

    if node_name == q_norm or node_aid == q_norm:
        return max(0.0, min(1.0, score + remaining))

    best_field = 0.0
    for field_text, field_factor in (
        (node_name, 1.0),
        (node_aid, 0.92),
        (node_path, 0.65),
        (node_role, 0.55),
        (node_states, 0.40),
    ):
        if not field_text:
            continue
        if q_norm in field_text:
            # Boost matches that cover more of the field.
            coverage = len(q_norm) / max(len(field_text), 1)
            candidate = field_factor * (0.72 + 0.28 * coverage)
            best_field = max(best_field, candidate)
        elif q_tokens:
            f_tokens = set(_tokenize(field_text))
            if f_tokens:
                hits = sum(1 for tok in q_tokens if tok in f_tokens)
                if hits > 0:
                    ratio = hits / len(q_tokens)
                    candidate = field_factor * 0.68 * ratio
                    best_field = max(best_field, candidate)

    score += remaining * best_field
    return max(0.0, min(1.0, score))


class A11yExtractorCell(ABC):
    """Abstract base class for self-registering OS accessibility extractor cells."""

    platform_key: str = ""
    priority: int = 10

    @abstractmethod
    def is_available(self) -> bool:
        """Return True if this extractor can run on the current platform."""

    @abstractmethod
    def extract_tree(
        self,
        *,
        window_handle: Any = None,
        max_depth: int = 6,
        max_nodes: int = 512,
        timeout_ms: float = 120.0,
    ) -> A11yTreeSnapshot:
        """Extract a bounded accessibility tree snapshot."""

    def find_matches(
        self,
        query: str,
        *,
        role: str = "",
        snapshot: A11yTreeSnapshot | None = None,
        window_handle: Any = None,
        min_score: float = 0.35,
        limit: int = 10,
    ) -> list[tuple[A11yNode, float]]:
        """Score nodes in ``snapshot`` (or freshly extracted tree) and return top matches."""
        if snapshot is None:
            snapshot = self.extract_tree(window_handle=window_handle)
        scored: list[tuple[A11yNode, float]] = []
        for node in snapshot.nodes:
            s = score_a11y_node(node, query, role=role)
            if s >= min_score:
                scored.append((node, s))
        scored.sort(key=lambda item: item[1], reverse=True)
        if limit > 0:
            return scored[:limit]
        return scored


__all__ = [
    "A11yExtractorCell",
    "A11yNode",
    "A11yTreeSnapshot",
    "score_a11y_node",
]
