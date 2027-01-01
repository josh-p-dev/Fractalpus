"""Fleet ring convergence reporter (FR-3 #9016).

Aggregates per-node rollout statuses across rings (``canary -> early -> general``)
and repositories into a deterministic, strictly validated ``RingConvergenceReport``.

Pure Python 3.10+ stdlib. Zero invented host-count ceilings and zero time-prediction
or remaining-duration fields in code, keys, or serialized output.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

SCHEMA_VERSION: str = "1.0"
RING_ORDER: tuple[str, ...] = ("canary", "early", "general")
VALID_NODE_STATES: tuple[str, ...] = (
    "converged",
    "lagging",
    "pending",
    "failed",
    "rolled_back",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string, got {value!r}")
    return value


def _require_str(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string, got {value!r}")
    return value


def _require_non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be an int >= 0, got {value!r}")
    return value


def _require_ratio(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite number in [0, 1], got {value!r}")
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0.0 or parsed > 1.0:
        raise ValueError(f"{name} must be a finite number in [0, 1], got {value!r}")
    return parsed


def _require_str_tuple(value: Any, name: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise TypeError(f"{name} must be a list or tuple of strings, got {type(value).__name__}")
    items: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{name} entries must be non-empty strings, got {item!r}")
        items.append(item)
    return tuple(items)


def _validate_ring(ring: Any) -> str:
    if not isinstance(ring, str) or ring not in RING_ORDER:
        raise ValueError(f"unknown ring {ring!r}; expected one of {RING_ORDER}")
    return ring


def _validate_state(state: Any) -> str:
    if not isinstance(state, str) or state not in VALID_NODE_STATES:
        raise ValueError(f"unknown node state {state!r}; expected one of {VALID_NODE_STATES}")
    return state


@dataclass(frozen=True)
class RingNodeStatus:
    """Observed rollout convergence status for a single node."""

    node_id: str
    repo: str
    ring: str
    target_version: str
    current_version: str
    state: str
    updated_utc: str
    error: str = ""

    def __post_init__(self) -> None:
        _require_non_empty_str(self.node_id, "node_id")
        _require_non_empty_str(self.repo, "repo")
        _validate_ring(self.ring)
        _require_non_empty_str(self.target_version, "target_version")
        _require_str(self.current_version, "current_version")
        _validate_state(self.state)
        _require_non_empty_str(self.updated_utc, "updated_utc")
        _require_str(self.error, "error")

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "repo": self.repo,
            "ring": self.ring,
            "target_version": self.target_version,
            "current_version": self.current_version,
            "state": self.state,
            "updated_utc": self.updated_utc,
            "error": self.error,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> RingNodeStatus:
        if not isinstance(data, Mapping):
            raise TypeError("RingNodeStatus payload must be a mapping")
        required = (
            "node_id",
            "repo",
            "ring",
            "target_version",
            "current_version",
            "state",
            "updated_utc",
        )
        for key in required:
            if key not in data:
                raise ValueError(f"RingNodeStatus missing required field: {key}")
        return cls(
            node_id=data["node_id"],
            repo=data["repo"],
            ring=data["ring"],
            target_version=data["target_version"],
            current_version=data["current_version"],
            state=data["state"],
            updated_utc=data["updated_utc"],
            error=data.get("error", ""),
        )


@dataclass(frozen=True)
class RingBreakdown:
    """Per-ring convergence counts, failing node identifiers, and readiness."""

    ring: str
    total_count: int
    converged_count: int
    lagging_count: int
    pending_count: int
    failed_count: int
    rolled_back_count: int
    convergence_ratio: float
    failed_node_ids: tuple[str, ...]
    rolled_back_node_ids: tuple[str, ...]
    lagging_node_ids: tuple[str, ...]
    repos: tuple[str, ...]
    ready_for_next_ring: bool

    def __post_init__(self) -> None:
        _validate_ring(self.ring)
        _require_non_negative_int(self.total_count, "total_count")
        _require_non_negative_int(self.converged_count, "converged_count")
        _require_non_negative_int(self.lagging_count, "lagging_count")
        _require_non_negative_int(self.pending_count, "pending_count")
        _require_non_negative_int(self.failed_count, "failed_count")
        _require_non_negative_int(self.rolled_back_count, "rolled_back_count")
        _require_ratio(self.convergence_ratio, "convergence_ratio")
        _require_str_tuple(self.failed_node_ids, "failed_node_ids")
        _require_str_tuple(self.rolled_back_node_ids, "rolled_back_node_ids")
        _require_str_tuple(self.lagging_node_ids, "lagging_node_ids")
        _require_str_tuple(self.repos, "repos")
        if not isinstance(self.ready_for_next_ring, bool):
            raise TypeError(
                f"ready_for_next_ring must be a bool, got {self.ready_for_next_ring!r}"
            )
        state_sum = (
            self.converged_count
            + self.lagging_count
            + self.pending_count
            + self.failed_count
            + self.rolled_back_count
        )
        if state_sum != self.total_count:
            raise ValueError(
                f"ring {self.ring!r} state counts sum to {state_sum}, expected {self.total_count}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "ring": self.ring,
            "total_count": self.total_count,
            "converged_count": self.converged_count,
            "lagging_count": self.lagging_count,
            "pending_count": self.pending_count,
            "failed_count": self.failed_count,
            "rolled_back_count": self.rolled_back_count,
            "convergence_ratio": self.convergence_ratio,
            "failed_node_ids": list(self.failed_node_ids),
            "rolled_back_node_ids": list(self.rolled_back_node_ids),
            "lagging_node_ids": list(self.lagging_node_ids),
            "repos": list(self.repos),
            "ready_for_next_ring": self.ready_for_next_ring,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> RingBreakdown:
        if not isinstance(data, Mapping):
            raise TypeError("RingBreakdown payload must be a mapping")
        required = (
            "ring",
            "total_count",
            "converged_count",
            "lagging_count",
            "pending_count",
            "failed_count",
            "rolled_back_count",
            "convergence_ratio",
            "failed_node_ids",
            "rolled_back_node_ids",
            "lagging_node_ids",
            "repos",
            "ready_for_next_ring",
        )
        for key in required:
            if key not in data:
                raise ValueError(f"RingBreakdown missing required field: {key}")
        return cls(
            ring=data["ring"],
            total_count=data["total_count"],
            converged_count=data["converged_count"],
            lagging_count=data["lagging_count"],
            pending_count=data["pending_count"],
            failed_count=data["failed_count"],
            rolled_back_count=data["rolled_back_count"],
            convergence_ratio=_require_ratio(data["convergence_ratio"], "convergence_ratio"),
            failed_node_ids=_require_str_tuple(data["failed_node_ids"], "failed_node_ids"),
            rolled_back_node_ids=_require_str_tuple(
                data["rolled_back_node_ids"], "rolled_back_node_ids"
            ),
            lagging_node_ids=_require_str_tuple(data["lagging_node_ids"], "lagging_node_ids"),
            repos=_require_str_tuple(data["repos"], "repos"),
            ready_for_next_ring=data["ready_for_next_ring"],
        )


@dataclass(frozen=True)
class RingConvergenceReport:
    """Fleet-wide convergence report across all rollout rings and repositories."""

    schema_version: str
    target_version: str
    active_ring: str
    total_count: int
    converged_count: int
    lagging_count: int
    pending_count: int
    failed_count: int
    rolled_back_count: int
    convergence_ratio: float
    failed_node_ids: tuple[str, ...]
    rolled_back_node_ids: tuple[str, ...]
    lagging_node_ids: tuple[str, ...]
    ready_for_next_ring: bool
    blocking_reasons: tuple[str, ...]
    per_ring: dict[str, RingBreakdown]
    per_repo: dict[str, dict[str, Any]]
    generated_utc: str

    def __post_init__(self) -> None:
        _require_non_empty_str(self.schema_version, "schema_version")
        _require_non_empty_str(self.target_version, "target_version")
        _validate_ring(self.active_ring)
        _require_non_negative_int(self.total_count, "total_count")
        _require_non_negative_int(self.converged_count, "converged_count")
        _require_non_negative_int(self.lagging_count, "lagging_count")
        _require_non_negative_int(self.pending_count, "pending_count")
        _require_non_negative_int(self.failed_count, "failed_count")
        _require_non_negative_int(self.rolled_back_count, "rolled_back_count")
        _require_ratio(self.convergence_ratio, "convergence_ratio")
        _require_str_tuple(self.failed_node_ids, "failed_node_ids")
        _require_str_tuple(self.rolled_back_node_ids, "rolled_back_node_ids")
        _require_str_tuple(self.lagging_node_ids, "lagging_node_ids")
        if not isinstance(self.ready_for_next_ring, bool):
            raise TypeError(
                f"ready_for_next_ring must be a bool, got {self.ready_for_next_ring!r}"
            )
        _require_str_tuple(self.blocking_reasons, "blocking_reasons")
        if not isinstance(self.per_ring, Mapping):
            raise TypeError("per_ring must be a mapping")
        for ring_key, breakdown in self.per_ring.items():
            _validate_ring(ring_key)
            if not isinstance(breakdown, RingBreakdown):
                raise TypeError(
                    f"per_ring[{ring_key!r}] must be a RingBreakdown, got {type(breakdown).__name__}"
                )
        if not isinstance(self.per_repo, Mapping):
            raise TypeError("per_repo must be a mapping")
        for repo_key, entry in self.per_repo.items():
            _require_non_empty_str(repo_key, "per_repo key")
            if not isinstance(entry, Mapping):
                raise TypeError(f"per_repo[{repo_key!r}] must be a mapping")
        _require_non_empty_str(self.generated_utc, "generated_utc")
        state_sum = (
            self.converged_count
            + self.lagging_count
            + self.pending_count
            + self.failed_count
            + self.rolled_back_count
        )
        if state_sum != self.total_count:
            raise ValueError(
                f"report state counts sum to {state_sum}, expected {self.total_count}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "target_version": self.target_version,
            "active_ring": self.active_ring,
            "total_count": self.total_count,
            "converged_count": self.converged_count,
            "lagging_count": self.lagging_count,
            "pending_count": self.pending_count,
            "failed_count": self.failed_count,
            "rolled_back_count": self.rolled_back_count,
            "convergence_ratio": self.convergence_ratio,
            "failed_node_ids": list(self.failed_node_ids),
            "rolled_back_node_ids": list(self.rolled_back_node_ids),
            "lagging_node_ids": list(self.lagging_node_ids),
            "ready_for_next_ring": self.ready_for_next_ring,
            "blocking_reasons": list(self.blocking_reasons),
            "per_ring": {ring: breakdown.to_dict() for ring, breakdown in self.per_ring.items()},
            "per_repo": {repo: dict(entry) for repo, entry in self.per_repo.items()},
            "generated_utc": self.generated_utc,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> RingConvergenceReport:
        if not isinstance(data, Mapping):
            raise TypeError("RingConvergenceReport payload must be a mapping")
        required = (
            "schema_version",
            "target_version",
            "active_ring",
            "total_count",
            "converged_count",
            "lagging_count",
            "pending_count",
            "failed_count",
            "rolled_back_count",
            "convergence_ratio",
            "failed_node_ids",
            "rolled_back_node_ids",
            "lagging_node_ids",
            "ready_for_next_ring",
            "blocking_reasons",
            "per_ring",
            "per_repo",
            "generated_utc",
        )
        for key in required:
            if key not in data:
                raise ValueError(f"RingConvergenceReport missing required field: {key}")
        raw_per_ring = data["per_ring"]
        if not isinstance(raw_per_ring, Mapping):
            raise TypeError("per_ring must be a mapping")
        per_ring: dict[str, RingBreakdown] = {}
        for ring_key, raw_breakdown in raw_per_ring.items():
            _validate_ring(ring_key)
            per_ring[ring_key] = (
                raw_breakdown
                if isinstance(raw_breakdown, RingBreakdown)
                else RingBreakdown.from_mapping(raw_breakdown)
            )
        raw_per_repo = data["per_repo"]
        if not isinstance(raw_per_repo, Mapping):
            raise TypeError("per_repo must be a mapping")
        per_repo: dict[str, dict[str, Any]] = {}
        for repo_key, entry in raw_per_repo.items():
            _require_non_empty_str(repo_key, "per_repo key")
            if not isinstance(entry, Mapping):
                raise TypeError(f"per_repo[{repo_key!r}] must be a mapping")
            per_repo[repo_key] = dict(entry)
        return cls(
            schema_version=data["schema_version"],
            target_version=data["target_version"],
            active_ring=data["active_ring"],
            total_count=data["total_count"],
            converged_count=data["converged_count"],
            lagging_count=data["lagging_count"],
            pending_count=data["pending_count"],
            failed_count=data["failed_count"],
            rolled_back_count=data["rolled_back_count"],
            convergence_ratio=_require_ratio(data["convergence_ratio"], "convergence_ratio"),
            failed_node_ids=_require_str_tuple(data["failed_node_ids"], "failed_node_ids"),
            rolled_back_node_ids=_require_str_tuple(
                data["rolled_back_node_ids"], "rolled_back_node_ids"
            ),
            lagging_node_ids=_require_str_tuple(data["lagging_node_ids"], "lagging_node_ids"),
            ready_for_next_ring=data["ready_for_next_ring"],
            blocking_reasons=_require_str_tuple(data["blocking_reasons"], "blocking_reasons"),
            per_ring=per_ring,
            per_repo=per_repo,
            generated_utc=data["generated_utc"],
        )


def _normalize_node(item: RingNodeStatus | Mapping[str, Any]) -> RingNodeStatus:
    if isinstance(item, RingNodeStatus):
        return item
    if isinstance(item, Mapping):
        return RingNodeStatus.from_mapping(item)
    raise TypeError(
        f"nodes entries must be RingNodeStatus or mapping, got {type(item).__name__}"
    )


def _effective_state(node: RingNodeStatus, target_version: str) -> str:
    # A node claiming converged on a stale version must be classified as lagging.
    if node.state == "converged" and node.current_version != target_version:
        return "lagging"
    return node.state


def build_ring_convergence_report(
    nodes: Sequence[RingNodeStatus | Mapping[str, Any]],
    *,
    target_version: str,
    active_ring: str = "canary",
    generated_utc: str | None = None,
) -> RingConvergenceReport:
    """Build a deterministic ``RingConvergenceReport`` from observed node statuses.

    Fails closed on duplicate ``node_id`` values, invalid ring/state names, and
    empty ``target_version``. Nodes reporting ``state="converged"`` with a
    ``current_version`` other than ``target_version`` are reclassified as
    ``"lagging"``.
    """
    valid_target = _require_non_empty_str(target_version, "target_version")
    valid_active_ring = _validate_ring(active_ring)
    timestamp = (
        str(generated_utc).strip()
        if generated_utc is not None and str(generated_utc).strip()
        else _utc_now_iso()
    )

    seen_ids: set[str] = set()
    ring_buckets: dict[str, list[tuple[RingNodeStatus, str]]] = {
        ring: [] for ring in RING_ORDER
    }
    repo_buckets: dict[str, list[str]] = {}

    all_failed: list[str] = []
    all_rolled_back: list[str] = []
    all_lagging: list[str] = []
    totals = {
        "converged": 0,
        "lagging": 0,
        "pending": 0,
        "failed": 0,
        "rolled_back": 0,
    }

    for raw_node in nodes:
        node = _normalize_node(raw_node)
        if node.node_id in seen_ids:
            raise ValueError(f"duplicate node_id detected: {node.node_id!r}")
        seen_ids.add(node.node_id)

        eff_state = _effective_state(node, valid_target)
        totals[eff_state] += 1
        ring_buckets[node.ring].append((node, eff_state))
        repo_buckets.setdefault(node.repo, []).append(eff_state)

        if eff_state == "failed":
            all_failed.append(node.node_id)
        elif eff_state == "rolled_back":
            all_rolled_back.append(node.node_id)
        elif eff_state == "lagging":
            all_lagging.append(node.node_id)

    per_ring: dict[str, RingBreakdown] = {}
    for ring in RING_ORDER:
        entries = ring_buckets[ring]
        r_total = len(entries)
        r_counts = {
            "converged": 0,
            "lagging": 0,
            "pending": 0,
            "failed": 0,
            "rolled_back": 0,
        }
        r_failed: list[str] = []
        r_rolled_back: list[str] = []
        r_lagging: list[str] = []
        r_repos: set[str] = set()
        for node, eff_state in entries:
            r_counts[eff_state] += 1
            r_repos.add(node.repo)
            if eff_state == "failed":
                r_failed.append(node.node_id)
            elif eff_state == "rolled_back":
                r_rolled_back.append(node.node_id)
            elif eff_state == "lagging":
                r_lagging.append(node.node_id)

        r_ratio = (r_counts["converged"] / r_total) if r_total > 0 else 0.0
        r_ready = (
            r_total >= 1
            and r_counts["converged"] == r_total
            and r_counts["failed"] == 0
            and r_counts["rolled_back"] == 0
            and r_counts["lagging"] == 0
            and r_counts["pending"] == 0
            and r_ratio == 1.0
        )
        per_ring[ring] = RingBreakdown(
            ring=ring,
            total_count=r_total,
            converged_count=r_counts["converged"],
            lagging_count=r_counts["lagging"],
            pending_count=r_counts["pending"],
            failed_count=r_counts["failed"],
            rolled_back_count=r_counts["rolled_back"],
            convergence_ratio=r_ratio,
            failed_node_ids=tuple(sorted(r_failed)),
            rolled_back_node_ids=tuple(sorted(r_rolled_back)),
            lagging_node_ids=tuple(sorted(r_lagging)),
            repos=tuple(sorted(r_repos)),
            ready_for_next_ring=r_ready,
        )

    per_repo: dict[str, dict[str, Any]] = {}
    for repo in sorted(repo_buckets):
        states = repo_buckets[repo]
        rp_total = len(states)
        rp_converged = sum(1 for s in states if s == "converged")
        rp_lagging = sum(1 for s in states if s == "lagging")
        rp_pending = sum(1 for s in states if s == "pending")
        rp_failed = sum(1 for s in states if s == "failed")
        rp_rolled_back = sum(1 for s in states if s == "rolled_back")
        per_repo[repo] = {
            "total_count": rp_total,
            "converged_count": rp_converged,
            "lagging_count": rp_lagging,
            "pending_count": rp_pending,
            "failed_count": rp_failed,
            "rolled_back_count": rp_rolled_back,
            "convergence_ratio": (rp_converged / rp_total) if rp_total > 0 else 0.0,
        }

    total_count = len(seen_ids)
    convergence_ratio = (totals["converged"] / total_count) if total_count > 0 else 0.0

    active_idx = RING_ORDER.index(valid_active_ring)
    active_breakdown = per_ring[valid_active_ring]
    blocking_reasons: list[str] = []

    if active_breakdown.total_count == 0:
        blocking_reasons.append(f"active ring {valid_active_ring!r} has zero reported nodes")
    if active_breakdown.failed_count > 0:
        blocking_reasons.append(
            f"active ring {valid_active_ring!r} has {active_breakdown.failed_count} failed node(s): "
            f"{', '.join(active_breakdown.failed_node_ids)}"
        )
    if active_breakdown.rolled_back_count > 0:
        blocking_reasons.append(
            f"active ring {valid_active_ring!r} has {active_breakdown.rolled_back_count} rolled_back node(s): "
            f"{', '.join(active_breakdown.rolled_back_node_ids)}"
        )
    if active_breakdown.lagging_count > 0:
        blocking_reasons.append(
            f"active ring {valid_active_ring!r} has {active_breakdown.lagging_count} lagging node(s): "
            f"{', '.join(active_breakdown.lagging_node_ids)}"
        )
    if active_breakdown.pending_count > 0:
        blocking_reasons.append(
            f"active ring {valid_active_ring!r} has {active_breakdown.pending_count} pending node(s)"
        )

    earlier_blocked = False
    for idx in range(active_idx):
        earlier_ring = RING_ORDER[idx]
        eb = per_ring[earlier_ring]
        if eb.failed_count > 0:
            earlier_blocked = True
            blocking_reasons.append(
                f"earlier ring {earlier_ring!r} has {eb.failed_count} failed node(s): "
                f"{', '.join(eb.failed_node_ids)}"
            )
        if eb.rolled_back_count > 0:
            earlier_blocked = True
            blocking_reasons.append(
                f"earlier ring {earlier_ring!r} has {eb.rolled_back_count} rolled_back node(s): "
                f"{', '.join(eb.rolled_back_node_ids)}"
            )

    ready_for_next_ring = active_breakdown.ready_for_next_ring and not earlier_blocked

    return RingConvergenceReport(
        schema_version=SCHEMA_VERSION,
        target_version=valid_target,
        active_ring=valid_active_ring,
        total_count=total_count,
        converged_count=totals["converged"],
        lagging_count=totals["lagging"],
        pending_count=totals["pending"],
        failed_count=totals["failed"],
        rolled_back_count=totals["rolled_back"],
        convergence_ratio=convergence_ratio,
        failed_node_ids=tuple(sorted(all_failed)),
        rolled_back_node_ids=tuple(sorted(all_rolled_back)),
        lagging_node_ids=tuple(sorted(all_lagging)),
        ready_for_next_ring=ready_for_next_ring,
        blocking_reasons=tuple(blocking_reasons),
        per_ring=per_ring,
        per_repo=per_repo,
        generated_utc=timestamp,
    )


def nodes_from_rollout_receipts(
    receipts_by_ring: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    target_version: str,
    default_repo: str = "fractalpus",
) -> list[RingNodeStatus]:
    """Convert ``CanaryRingController.state.receipts`` entries into ``RingNodeStatus`` items."""
    valid_target = _require_non_empty_str(target_version, "target_version")
    valid_default_repo = _require_non_empty_str(default_repo, "default_repo")
    if not isinstance(receipts_by_ring, Mapping):
        raise TypeError("receipts_by_ring must be a mapping")

    nodes: list[RingNodeStatus] = []
    for ring in RING_ORDER:
        entries = receipts_by_ring.get(ring, ())
        if not isinstance(entries, Sequence) or isinstance(entries, (str, bytes)):
            raise TypeError(f"receipts_by_ring[{ring!r}] must be a sequence")
        for idx, entry in enumerate(entries):
            if not isinstance(entry, Mapping):
                raise TypeError(f"receipts_by_ring[{ring!r}][{idx}] must be a mapping")
            raw_host = str(entry.get("host_id") or "").strip()
            raw_receipt_id = str(entry.get("receipt_id") or "").strip()
            node_id = raw_host or raw_receipt_id or f"{ring}-{idx}"
            repo = str(entry.get("repo") or "").strip() or valid_default_repo
            version = str(entry.get("version") or "").strip()
            updated_utc = str(entry.get("timestamp_utc") or "").strip() or _utc_now_iso()
            error = str(entry.get("error") or "")
            rolled_back = bool(entry.get("rolled_back", False))
            ok = entry.get("ok")

            if rolled_back:
                state = "rolled_back"
            elif ok is False:
                state = "failed"
            elif ok is True:
                state = "converged" if version == valid_target else "lagging"
            else:
                state = "pending"

            nodes.append(
                RingNodeStatus(
                    node_id=node_id,
                    repo=repo,
                    ring=ring,
                    target_version=valid_target,
                    current_version=version,
                    state=state,
                    updated_utc=updated_utc,
                    error=error,
                )
            )
    return nodes


def report_from_multi_repo_crucible(
    result: Mapping[str, Any] | Any,
    *,
    active_ring: str = "canary",
    generated_utc: str | None = None,
) -> RingConvergenceReport:
    """Build a ``RingConvergenceReport`` from a multi-repo upgrade crucible result."""
    payload = result.to_dict() if hasattr(result, "to_dict") else result
    if not isinstance(payload, Mapping):
        raise TypeError("crucible result must be a mapping or expose to_dict()")
    target_version = _require_non_empty_str(payload.get("target_version"), "target_version")
    raw_outcomes = payload.get("outcomes", ())
    if not isinstance(raw_outcomes, Sequence) or isinstance(raw_outcomes, (str, bytes)):
        raise TypeError("crucible result outcomes must be a sequence")

    nodes: list[RingNodeStatus] = []
    for item in raw_outcomes:
        entry = item.to_dict() if hasattr(item, "to_dict") else item
        if not isinstance(entry, Mapping):
            raise TypeError("crucible outcome entry must be a mapping")
        nodes.append(
            RingNodeStatus(
                node_id=str(entry["node_id"]),
                repo=str(entry["repo"]),
                ring=str(entry["ring"]),
                target_version=target_version,
                current_version=str(entry["resulting_version"]),
                state=str(entry["state"]),
                updated_utc=str(entry["updated_utc"]),
                error=str(entry.get("error", "")),
            )
        )
    return build_ring_convergence_report(
        nodes,
        target_version=target_version,
        active_ring=active_ring,
        generated_utc=generated_utc or str(payload.get("generated_utc") or "") or None,
    )


def run_and_report_multi_repo_crucible(
    **kwargs: Any,
) -> tuple[Any, RingConvergenceReport]:
    """Execute the FY-2 multi-repo upgrade crucible and return ``(result, report)``."""
    from fractalpus.crucibles.multi_repo_upgrade_convergence_crucible import (
        run_multi_repo_upgrade_crucible,
    )

    active_ring = str(kwargs.pop("active_ring", "canary"))
    result = run_multi_repo_upgrade_crucible(**kwargs)
    report = report_from_multi_repo_crucible(
        result,
        active_ring=active_ring,
        generated_utc=result.generated_utc,
    )
    return result, report
