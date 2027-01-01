"""Cross-tier L0-L3 dependency and orphan-shift graph auditor (FF-1 #8924)."""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

_TIER_RE = re.compile(r"^\s*[Ll]?(\d+)\s*\+?\s*$")
_RETIRED_STATUSES = frozenset(
    {
        "retired",
        "archived",
        "ended",
        "closed",
        "done",
        "completed",
        "terminated",
        "dead",
    }
)


def parse_shift_tier(tier: str | int | None) -> int | None:
    """Normalize a shift tier ('L0'..'L3', 'L4+', or int) to a non-negative int."""
    if tier is None or isinstance(tier, bool):
        return None
    if isinstance(tier, int):
        return tier if tier >= 0 else None
    text = str(tier).strip()
    if not text:
        return None
    match = _TIER_RE.match(text)
    if not match:
        return None
    value = int(match.group(1))
    return value if value >= 0 else None


def is_retired_status(status: str | None) -> bool:
    """Return True when a shift node status indicates it is no longer active."""
    return str(status or "").strip().lower() in _RETIRED_STATUSES


@dataclass(frozen=True, slots=True)
class ShiftNode:
    """Node representing a shift/conversation in the L0-L3 hierarchy."""

    node_id: str
    tier: str | int
    parent_id: str | None = None
    status: str = "active"
    role: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ShiftNode:
        """Build a ShiftNode from a raw mapping."""
        node_id = str(data.get("node_id") or data.get("id") or data.get("cid") or "").strip()
        raw_tier = data.get("tier")
        if raw_tier is None:
            raw_tier = data.get("level", "")
        raw_parent = data.get("parent_id")
        if raw_parent is None:
            raw_parent = data.get("parent_cid")
        parent_id = str(raw_parent).strip() if raw_parent is not None and str(raw_parent).strip() else None

        status = str(data.get("status") or "active").strip()
        if data.get("retired") or data.get("archived") or data.get("ended"):
            status = "retired"

        role = str(data.get("role") or "").strip()
        raw_meta = data.get("metadata")
        metadata = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
        return cls(
            node_id=node_id,
            tier=raw_tier,
            parent_id=parent_id,
            status=status,
            role=role,
            metadata=metadata,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize this ShiftNode to a plain dictionary."""
        return {
            "node_id": self.node_id,
            "tier": self.tier,
            "parent_id": self.parent_id,
            "status": self.status,
            "role": self.role,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True, slots=True)
class ShiftViolation:
    """Single graph invariant violation emitted by audit_shift_graph."""

    code: str
    node_id: str
    parent_id: str | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize this violation to a plain dictionary."""
        return {
            "code": self.code,
            "node_id": self.node_id,
            "parent_id": self.parent_id,
            "detail": self.detail,
        }


@dataclass
class ShiftGraphAuditReport:
    """Aggregate result of auditing a cross-tier L0-L3 shift graph."""

    healthy: bool
    checked_count: int
    violations: list[ShiftViolation] = field(default_factory=list)
    orphan_node_ids: list[str] = field(default_factory=list)
    cycle_node_ids: list[str] = field(default_factory=list)
    tier_inversion_node_ids: list[str] = field(default_factory=list)
    depth_violation_node_ids: list[str] = field(default_factory=list)
    violation_codes: list[str] = field(default_factory=list)
    checked_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict[str, Any]:
        """Serialize this report to a plain JSON-safe dictionary."""
        return {
            "healthy": self.healthy,
            "checked_count": self.checked_count,
            "violations": [v.to_dict() for v in self.violations],
            "orphan_node_ids": list(self.orphan_node_ids),
            "cycle_node_ids": list(self.cycle_node_ids),
            "tier_inversion_node_ids": list(self.tier_inversion_node_ids),
            "depth_violation_node_ids": list(self.depth_violation_node_ids),
            "violation_codes": list(self.violation_codes),
            "checked_at": self.checked_at,
        }


def _find_cycle_nodes(node_map: Mapping[str, ShiftNode]) -> set[str]:
    """Return every node_id participating in a parent-link cycle (including self-loops)."""
    cycle_ids: set[str] = set()
    # 0 = unvisited, 1 = visiting, 2 = done
    state: dict[str, int] = {}
    for start_id in node_map:
        if state.get(start_id, 0) != 0:
            continue
        path: list[str] = []
        path_index: dict[str, int] = {}
        cur: str | None = start_id
        while cur is not None and cur in node_map:
            cur_state = state.get(cur, 0)
            if cur_state == 2:
                break
            if cur_state == 1:
                idx = path_index[cur]
                cycle_ids.update(path[idx:])
                break
            state[cur] = 1
            path_index[cur] = len(path)
            path.append(cur)
            cur = node_map[cur].parent_id
        for visited in path:
            state[visited] = 2
    return cycle_ids


def audit_shift_graph(nodes: Iterable[ShiftNode | Mapping[str, Any]]) -> ShiftGraphAuditReport:
    """Audit an L0-L3 shift graph fail-closed for structural and hierarchy violations."""
    normalized: list[ShiftNode] = []
    for raw in nodes:
        if isinstance(raw, ShiftNode):
            normalized.append(raw)
        elif isinstance(raw, Mapping):
            normalized.append(ShiftNode.from_dict(raw))
        else:
            raise TypeError(f"Expected ShiftNode or Mapping, got {type(raw).__name__}")

    violations: list[ShiftViolation] = []
    node_map: dict[str, ShiftNode] = {}
    parsed_tiers: dict[str, int | None] = {}

    for node in normalized:
        if not node.node_id:
            violations.append(
                ShiftViolation(
                    code="INVALID_NODE_ID",
                    node_id="",
                    parent_id=node.parent_id,
                    detail="Shift node is missing a non-empty node_id.",
                )
            )
            continue
        if node.node_id in node_map:
            violations.append(
                ShiftViolation(
                    code="DUPLICATE_NODE_ID",
                    node_id=node.node_id,
                    parent_id=node.parent_id,
                    detail=f"Duplicate shift node_id '{node.node_id}' encountered.",
                )
            )
            continue
        node_map[node.node_id] = node
        parsed_tiers[node.node_id] = parse_shift_tier(node.tier)

    orphan_ids: set[str] = set()
    cycle_ids = _find_cycle_nodes(node_map)
    tier_inversion_ids: set[str] = set()
    depth_violation_ids: set[str] = set()

    for node_id in sorted(cycle_ids):
        node = node_map[node_id]
        violations.append(
            ShiftViolation(
                code="PARENT_CHILD_CYCLE",
                node_id=node_id,
                parent_id=node.parent_id,
                detail=f"Node '{node_id}' participates in a parent-child cycle.",
            )
        )

    for node_id, node in node_map.items():
        tier_num = parsed_tiers[node_id]
        if tier_num is None:
            violations.append(
                ShiftViolation(
                    code="INVALID_TIER",
                    node_id=node_id,
                    parent_id=node.parent_id,
                    detail=f"Unparseable shift tier {node.tier!r} on node '{node_id}'.",
                )
            )
        elif tier_num >= 4:
            depth_violation_ids.add(node_id)
            violations.append(
                ShiftViolation(
                    code="ILLEGAL_DEPTH_L4_PLUS",
                    node_id=node_id,
                    parent_id=node.parent_id,
                    detail=f"Node '{node_id}' exceeds max allowed tier L3 (tier=L{tier_num}).",
                )
            )

        if node.parent_id is None:
            continue

        parent = node_map.get(node.parent_id)
        node_active = not is_retired_status(node.status)

        if parent is None:
            if node_active:
                orphan_ids.add(node_id)
                violations.append(
                    ShiftViolation(
                        code="ORPHAN_MISSING_PARENT",
                        node_id=node_id,
                        parent_id=node.parent_id,
                        detail=f"Active node '{node_id}' references missing parent '{node.parent_id}'.",
                    )
                )
            continue

        if node_active and is_retired_status(parent.status):
            orphan_ids.add(node_id)
            violations.append(
                ShiftViolation(
                    code="ORPHAN_RETIRED_PARENT",
                    node_id=node_id,
                    parent_id=node.parent_id,
                    detail=f"Active node '{node_id}' references retired parent '{node.parent_id}'.",
                )
            )

        parent_tier = parsed_tiers.get(parent.node_id)
        if tier_num is not None and parent_tier is not None and parent_tier >= tier_num:
            tier_inversion_ids.add(node_id)
            violations.append(
                ShiftViolation(
                    code="TIER_INVERSION",
                    node_id=node_id,
                    parent_id=node.parent_id,
                    detail=(
                        f"Tier inversion: parent '{parent.node_id}' (L{parent_tier}) "
                        f">= child '{node_id}' (L{tier_num})."
                    ),
                )
            )

    # Multi-hop orphan propagation: flag active descendants whose ancestor is missing or retired.
    for node_id, node in node_map.items():
        if node_id in orphan_ids or is_retired_status(node.status) or node.parent_id is None:
            continue
        if node_id in cycle_ids:
            continue
        seen: set[str] = {node_id}
        cur_parent_id: str | None = node.parent_id
        broken_ancestor: str | None = None
        while cur_parent_id is not None:
            if cur_parent_id in seen:
                break
            seen.add(cur_parent_id)
            ancestor = node_map.get(cur_parent_id)
            if ancestor is None:
                broken_ancestor = cur_parent_id
                break
            if is_retired_status(ancestor.status):
                broken_ancestor = ancestor.node_id
                break
            cur_parent_id = ancestor.parent_id
        if broken_ancestor is not None:
            orphan_ids.add(node_id)
            violations.append(
                ShiftViolation(
                    code="ORPHAN_ANCESTOR",
                    node_id=node_id,
                    parent_id=node.parent_id,
                    detail=(
                        f"Active node '{node_id}' descends from missing or retired "
                        f"ancestor '{broken_ancestor}'."
                    ),
                )
            )

    codes = sorted({v.code for v in violations})
    return ShiftGraphAuditReport(
        healthy=not violations,
        checked_count=len(normalized),
        violations=violations,
        orphan_node_ids=sorted(orphan_ids),
        cycle_node_ids=sorted(cycle_ids),
        tier_inversion_node_ids=sorted(tier_inversion_ids),
        depth_violation_node_ids=sorted(depth_violation_ids),
        violation_codes=codes,
    )


def verify_shift_zombie_reap_targets(
    candidates: Iterable[Mapping[str, Any] | Any],
    *,
    os_profile: str | None,
    nodes: Iterable[ShiftNode | Mapping[str, Any]] | None = None,
    audit_report: ShiftGraphAuditReport | None = None,
) -> Any:
    """Verify candidate exact-PID zombie reap targets against the shift graph (FP-3 #8998)."""
    from fractalpus.supervisor.zombie_reaper_verifier import verify_zombie_reap_targets

    resolved_nodes = list(nodes) if nodes is not None else None
    resolved_report = audit_report
    if resolved_nodes is not None and resolved_report is None:
        resolved_report = audit_shift_graph(resolved_nodes)
    return verify_zombie_reap_targets(
        candidates,
        os_profile=os_profile,
        nodes=resolved_nodes,
        audit_report=resolved_report,
    )
