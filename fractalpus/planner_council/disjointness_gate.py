"""Fail-closed Council Pre-Launch Disjointness Verifier.

Pure Python 3.10+ stdlib + ``fractalpus.planner_council.contract``.
Detects file, glob, directory-containment, and runtime-caller collisions
across parallel wave lanes and sibling epics before launch.

# cli-only-intentional: reason=wired_into_planner_council_engine_bus_seam_follows_yj_epic expiry=2027-03-31
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from fractalpus.planner_council.contract import (
    DisjointOwnershipProof,
    OwnershipConflict,
    globs_can_overlap,
    matches_any_glob,
    normalize_repo_path,
    prove_disjoint_ownership,
)

CollisionKind = Literal[
    "file_overlap",
    "glob_overlap",
    "directory_containment",
    "runtime_caller_overlap",
    "malformed_spec",
]

VALID_COLLISION_KINDS: frozenset[str] = frozenset(
    {
        "file_overlap",
        "glob_overlap",
        "directory_containment",
        "runtime_caller_overlap",
        "malformed_spec",
    }
)


@dataclass(frozen=True)
class DisjointnessCollision:
    """Deterministic record of a single pre-launch disjointness collision."""

    kind: str
    lane_a: str
    lane_b: str
    resource_a: str
    resource_b: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        return {
            "kind": self.kind,
            "lane_a": self.lane_a,
            "lane_b": self.lane_b,
            "resource_a": self.resource_a,
            "resource_b": self.resource_b,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class DisjointnessGateReceipt:
    """Structured fail-closed receipt returned by ``verify_wave_disjointness``."""

    ok: bool
    lane_count: int
    collisions: tuple[DisjointnessCollision, ...]
    ownership_proof: DisjointOwnershipProof | None
    normalized_lanes: dict[str, tuple[str, ...]]
    normalized_runtime_callers: dict[str, tuple[str, ...]]
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "lane_count": self.lane_count,
            "collisions": [c.to_dict() for c in self.collisions],
            "ownership_proof": (
                self.ownership_proof.to_dict() if self.ownership_proof is not None else None
            ),
            "normalized_lanes": {k: list(v) for k, v in self.normalized_lanes.items()},
            "normalized_runtime_callers": {
                k: list(v) for k, v in self.normalized_runtime_callers.items()
            },
            "summary": self.summary,
        }


class DisjointnessViolationError(ValueError):
    """Raised by ``assert_wave_disjoint`` when pre-launch disjointness verification fails."""

    def __init__(self, receipt: DisjointnessGateReceipt) -> None:
        self.receipt = receipt
        super().__init__(receipt.summary)


def _has_wildcard(pattern: str) -> bool:
    return any(ch in pattern for ch in "*?[")


def _is_sequence_not_str(value: Any) -> bool:
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray))


def _is_path_like_caller(raw: str) -> bool:
    return "/" in raw or "\\" in raw or raw.endswith(".py") or raw.startswith(".")


def _normalize_runtime_caller(raw: Any) -> tuple[str | None, str | None]:
    """Normalize a runtime caller entry. Returns ``(normalized, error_reason)``."""
    if not isinstance(raw, str):
        return (None, f"runtime_caller_not_string:{type(raw).__name__}")
    stripped = raw.strip()
    if not stripped:
        return (None, "runtime_caller_empty")
    if _is_path_like_caller(stripped):
        try:
            return (normalize_repo_path(stripped), None)
        except ValueError as exc:
            return (None, f"invalid_runtime_caller_path:{exc}")
    return (stripped, None)


def _classify_conflict_kind(
    raw_a: str,
    raw_b: str,
    norm_a: str,
    norm_b: str,
    reason: str,
) -> str:
    if reason in {"directory_prefix_overlap", "directory_containment"}:
        return "directory_containment"
    dir_a = raw_a.strip().replace("\\", "/").endswith("/")
    dir_b = raw_b.strip().replace("\\", "/").endswith("/")
    if dir_a or dir_b:
        return "directory_containment"
    wild_a = _has_wildcard(norm_a)
    wild_b = _has_wildcard(norm_b)
    if not wild_a and not wild_b:
        if norm_a == norm_b:
            return "file_overlap"
        if norm_b.startswith(f"{norm_a}/") or norm_a.startswith(f"{norm_b}/"):
            return "directory_containment"
        return "file_overlap"
    if not wild_a and wild_b and matches_any_glob(norm_a, [norm_b]):
        return "glob_overlap"
    if wild_a and not wild_b and matches_any_glob(norm_b, [norm_a]):
        return "glob_overlap"
    return "glob_overlap"


def _check_implicit_directory_containment(norm_a: str, norm_b: str) -> bool:
    """Return True if one normalized path/prefix strictly contains the other."""
    if norm_a == norm_b:
        return False
    if not _has_wildcard(norm_a) and norm_b.startswith(f"{norm_a}/"):
        return True
    return bool(not _has_wildcard(norm_b) and norm_a.startswith(f"{norm_b}/"))


def _validate_lane_globs(
    lane_globs: Any,
    *,
    require_non_empty_globs: bool,
) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]], list[DisjointnessCollision]]:
    """Validate and normalize ``lane_globs`` without raising."""
    collisions: list[DisjointnessCollision] = []
    if not isinstance(lane_globs, Mapping):
        collisions.append(
            DisjointnessCollision(
                kind="malformed_spec",
                lane_a="<spec>",
                lane_b="<spec>",
                resource_a="lane_globs",
                resource_b=type(lane_globs).__name__,
                reason="lane_globs_not_mapping",
            )
        )
        return ({}, {}, collisions)

    if len(lane_globs) == 0:
        collisions.append(
            DisjointnessCollision(
                kind="malformed_spec",
                lane_a="<spec>",
                lane_b="<spec>",
                resource_a="lane_globs",
                resource_b="<empty>",
                reason="lane_globs_empty",
            )
        )
        return ({}, {}, collisions)

    normalized_lanes: dict[str, tuple[str, ...]] = {}
    check_lanes: dict[str, tuple[str, ...]] = {}
    seen_lane_keys: set[str] = set()

    for raw_lane in sorted(lane_globs, key=lambda item: str(item).strip()):
        if not isinstance(raw_lane, str) or not raw_lane.strip():
            collisions.append(
                DisjointnessCollision(
                    kind="malformed_spec",
                    lane_a=repr(raw_lane),
                    lane_b=repr(raw_lane),
                    resource_a="lane_name",
                    resource_b=repr(raw_lane),
                    reason="blank_lane_name",
                )
            )
            continue
        lane_key = raw_lane.strip()
        if lane_key in seen_lane_keys:
            collisions.append(
                DisjointnessCollision(
                    kind="malformed_spec",
                    lane_a=lane_key,
                    lane_b=lane_key,
                    resource_a="lane_name",
                    resource_b=lane_key,
                    reason="duplicate_lane_name",
                )
            )
            continue
        seen_lane_keys.add(lane_key)

        raw_globs = lane_globs[raw_lane]
        if not _is_sequence_not_str(raw_globs):
            collisions.append(
                DisjointnessCollision(
                    kind="malformed_spec",
                    lane_a=lane_key,
                    lane_b=lane_key,
                    resource_a="owned_globs",
                    resource_b=type(raw_globs).__name__,
                    reason="lane_globs_entry_not_sequence",
                )
            )
            normalized_lanes[lane_key] = ()
            check_lanes[lane_key] = ()
            continue

        if require_non_empty_globs and len(raw_globs) == 0:
            collisions.append(
                DisjointnessCollision(
                    kind="malformed_spec",
                    lane_a=lane_key,
                    lane_b=lane_key,
                    resource_a="owned_globs",
                    resource_b="<empty>",
                    reason="lane_globs_entry_empty",
                )
            )
            normalized_lanes[lane_key] = ()
            check_lanes[lane_key] = ()
            continue

        norm_set: set[str] = set()
        check_set: set[str] = set()
        for entry in raw_globs:
            if not isinstance(entry, str) or not entry.strip():
                collisions.append(
                    DisjointnessCollision(
                        kind="malformed_spec",
                        lane_a=lane_key,
                        lane_b=lane_key,
                        resource_a="owned_glob",
                        resource_b=repr(entry),
                        reason="invalid_glob_entry",
                    )
                )
                continue
            try:
                norm = normalize_repo_path(entry)
            except ValueError as exc:
                collisions.append(
                    DisjointnessCollision(
                        kind="malformed_spec",
                        lane_a=lane_key,
                        lane_b=lane_key,
                        resource_a=entry,
                        resource_b=entry,
                        reason=f"invalid_glob_path:{exc}",
                    )
                )
                continue
            norm_set.add(norm)
            is_dir = entry.strip().replace("\\", "/").endswith("/")
            check_set.add(f"{norm}/" if is_dir else norm)

        normalized_lanes[lane_key] = tuple(sorted(norm_set))
        check_lanes[lane_key] = tuple(sorted(check_set))

    return (normalized_lanes, check_lanes, collisions)


def _validate_runtime_callers(
    lane_runtime_callers: Any,
) -> tuple[dict[str, tuple[str, ...]], list[DisjointnessCollision]]:
    """Validate and normalize ``lane_runtime_callers`` and detect cross-lane overlaps."""
    collisions: list[DisjointnessCollision] = []
    if lane_runtime_callers is None:
        return ({}, collisions)

    if not isinstance(lane_runtime_callers, Mapping):
        collisions.append(
            DisjointnessCollision(
                kind="malformed_spec",
                lane_a="<spec>",
                lane_b="<spec>",
                resource_a="lane_runtime_callers",
                resource_b=type(lane_runtime_callers).__name__,
                reason="lane_runtime_callers_not_mapping",
            )
        )
        return ({}, collisions)

    normalized: dict[str, tuple[str, ...]] = {}
    for raw_lane in sorted(lane_runtime_callers, key=lambda item: str(item).strip()):
        if not isinstance(raw_lane, str) or not raw_lane.strip():
            collisions.append(
                DisjointnessCollision(
                    kind="malformed_spec",
                    lane_a=repr(raw_lane),
                    lane_b=repr(raw_lane),
                    resource_a="runtime_callers_lane",
                    resource_b=repr(raw_lane),
                    reason="blank_runtime_caller_lane_name",
                )
            )
            continue
        lane_key = raw_lane.strip()
        raw_callers = lane_runtime_callers[raw_lane]
        if not _is_sequence_not_str(raw_callers):
            collisions.append(
                DisjointnessCollision(
                    kind="malformed_spec",
                    lane_a=lane_key,
                    lane_b=lane_key,
                    resource_a="runtime_callers",
                    resource_b=type(raw_callers).__name__,
                    reason="runtime_callers_entry_not_sequence",
                )
            )
            normalized[lane_key] = ()
            continue

        caller_set: set[str] = set()
        for entry in raw_callers:
            norm_caller, err = _normalize_runtime_caller(entry)
            if err is not None or norm_caller is None:
                collisions.append(
                    DisjointnessCollision(
                        kind="malformed_spec",
                        lane_a=lane_key,
                        lane_b=lane_key,
                        resource_a=repr(entry),
                        resource_b=repr(entry),
                        reason=err or "invalid_runtime_caller",
                    )
                )
                continue
            caller_set.add(norm_caller)
        normalized[lane_key] = tuple(sorted(caller_set))

    lane_names = list(normalized.keys())
    for idx_a in range(len(lane_names)):
        lane_a = lane_names[idx_a]
        callers_a = normalized[lane_a]
        for idx_b in range(idx_a + 1, len(lane_names)):
            lane_b = lane_names[idx_b]
            callers_b = normalized[lane_b]
            shared = sorted(set(callers_a) & set(callers_b))
            for caller in shared:
                collisions.append(
                    DisjointnessCollision(
                        kind="runtime_caller_overlap",
                        lane_a=lane_a,
                        lane_b=lane_b,
                        resource_a=caller,
                        resource_b=caller,
                        reason="runtime_caller_overlap",
                    )
                )

    return (normalized, collisions)


def _build_summary(ok: bool, lane_count: int, collisions: Sequence[DisjointnessCollision]) -> str:
    if ok:
        return f"disjoint_ok: lanes={lane_count}, collisions=0"
    by_kind: dict[str, int] = {}
    for col in collisions:
        by_kind[col.kind] = by_kind.get(col.kind, 0) + 1
    breakdown = ", ".join(f"{k}={by_kind[k]}" for k in sorted(by_kind))
    return f"disjoint_failed: lanes={lane_count}, collisions={len(collisions)} ({breakdown})"


def verify_wave_disjointness(
    lane_globs: Mapping[str, Sequence[str]],
    *,
    lane_runtime_callers: Mapping[str, Sequence[str]] | None = None,
    require_non_empty_globs: bool = True,
) -> DisjointnessGateReceipt:
    """Fail-closed pre-launch disjointness check across wave lanes and sibling epics.

    Composes with ``fractalpus.planner_council.contract.prove_disjoint_ownership``,
    ``normalize_repo_path``, ``matches_any_glob``, and ``globs_can_overlap``.
    Never raises on malformed input; returns a structured ``DisjointnessGateReceipt``.
    """
    normalized_lanes, check_lanes, spec_collisions = _validate_lane_globs(
        lane_globs,
        require_non_empty_globs=require_non_empty_globs,
    )
    normalized_callers, caller_collisions = _validate_runtime_callers(lane_runtime_callers)

    collisions: list[DisjointnessCollision] = list(spec_collisions)
    ownership_proof: DisjointOwnershipProof | None = None
    seen_pairs: set[tuple[str, str, str, str]] = set()

    if check_lanes:
        try:
            ownership_proof = prove_disjoint_ownership(check_lanes)
        except ValueError as exc:
            collisions.append(
                DisjointnessCollision(
                    kind="malformed_spec",
                    lane_a="<spec>",
                    lane_b="<spec>",
                    resource_a="lane_globs",
                    resource_b="prove_disjoint_ownership",
                    reason=f"ownership_proof_error:{exc}",
                )
            )
        else:
            extra_conflicts: list[OwnershipConflict] = list(ownership_proof.conflicts)
            for conflict in ownership_proof.conflicts:
                norm_a = normalize_repo_path(conflict.pattern_a)
                norm_b = normalize_repo_path(conflict.pattern_b)
                kind = _classify_conflict_kind(
                    conflict.pattern_a,
                    conflict.pattern_b,
                    norm_a,
                    norm_b,
                    conflict.reason,
                )
                key = (conflict.lane_a, conflict.lane_b, conflict.pattern_a, conflict.pattern_b)
                if key not in seen_pairs:
                    seen_pairs.add(key)
                    collisions.append(
                        DisjointnessCollision(
                            kind=kind,
                            lane_a=conflict.lane_a,
                            lane_b=conflict.lane_b,
                            resource_a=conflict.pattern_a,
                            resource_b=conflict.pattern_b,
                            reason=conflict.reason,
                        )
                    )

            # Catch implicit directory containment (omitted trailing slash)
            lane_names = list(check_lanes.keys())
            for idx_a in range(len(lane_names)):
                lane_a = lane_names[idx_a]
                pats_a = check_lanes[lane_a]
                for idx_b in range(idx_a + 1, len(lane_names)):
                    lane_b = lane_names[idx_b]
                    pats_b = check_lanes[lane_b]
                    for pat_a in pats_a:
                        norm_a = normalize_repo_path(pat_a)
                        for pat_b in pats_b:
                            norm_b = normalize_repo_path(pat_b)
                            key = (lane_a, lane_b, pat_a, pat_b)
                            if key in seen_pairs:
                                continue
                            if _check_implicit_directory_containment(norm_a, norm_b):
                                seen_pairs.add(key)
                                collisions.append(
                                    DisjointnessCollision(
                                        kind="directory_containment",
                                        lane_a=lane_a,
                                        lane_b=lane_b,
                                        resource_a=pat_a,
                                        resource_b=pat_b,
                                        reason="directory_containment",
                                    )
                                )
                                extra_conflicts.append(
                                    OwnershipConflict(
                                        lane_a=lane_a,
                                        lane_b=lane_b,
                                        pattern_a=pat_a,
                                        pattern_b=pat_b,
                                        reason="directory_containment",
                                    )
                                )
                            else:
                                overlaps, reason = globs_can_overlap(pat_a, pat_b)
                                if overlaps:
                                    seen_pairs.add(key)
                                    kind = _classify_conflict_kind(
                                        pat_a,
                                        pat_b,
                                        norm_a,
                                        norm_b,
                                        reason,
                                    )
                                    collisions.append(
                                        DisjointnessCollision(
                                            kind=kind,
                                            lane_a=lane_a,
                                            lane_b=lane_b,
                                            resource_a=pat_a,
                                            resource_b=pat_b,
                                            reason=reason,
                                        )
                                    )
                                    extra_conflicts.append(
                                        OwnershipConflict(
                                            lane_a=lane_a,
                                            lane_b=lane_b,
                                            pattern_a=pat_a,
                                            pattern_b=pat_b,
                                            reason=reason,
                                        )
                                    )

            if len(extra_conflicts) != len(ownership_proof.conflicts):
                ownership_proof = DisjointOwnershipProof(
                    ok=False,
                    conflicts=tuple(extra_conflicts),
                    lane_count=ownership_proof.lane_count,
                    normalized_lanes=ownership_proof.normalized_lanes,
                )

    collisions.extend(caller_collisions)
    ok = len(collisions) == 0
    lane_count = len(normalized_lanes)
    summary = _build_summary(ok, lane_count, collisions)

    return DisjointnessGateReceipt(
        ok=ok,
        lane_count=lane_count,
        collisions=tuple(collisions),
        ownership_proof=ownership_proof,
        normalized_lanes=normalized_lanes,
        normalized_runtime_callers=normalized_callers,
        summary=summary,
    )


def assert_wave_disjoint(
    lane_globs: Mapping[str, Sequence[str]],
    *,
    lane_runtime_callers: Mapping[str, Sequence[str]] | None = None,
    require_non_empty_globs: bool = True,
) -> DisjointnessGateReceipt:
    """Assert pre-launch wave disjointness; raise ``DisjointnessViolationError`` on failure."""
    receipt = verify_wave_disjointness(
        lane_globs,
        lane_runtime_callers=lane_runtime_callers,
        require_non_empty_globs=require_non_empty_globs,
    )
    if not receipt.ok:
        raise DisjointnessViolationError(receipt)
    return receipt


__all__ = [
    "VALID_COLLISION_KINDS",
    "DisjointnessCollision",
    "DisjointnessGateReceipt",
    "DisjointnessViolationError",
    "assert_wave_disjoint",
    "verify_wave_disjointness",
]
