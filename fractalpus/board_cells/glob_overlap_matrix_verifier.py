"""Glob-overlap conflict matrix and normalization verifier for gh_board."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from fractalpus.board_cells.glob_overlap import globs_may_overlap, normalize_owned_glob

_NEW_MODULE_PREFIX = "new-module:"

# Deterministic finding codes
NORM_NOT_IDEMPOTENT = "NORM_NOT_IDEMPOTENT"
NORM_PREFIX_REMAINING = "NORM_PREFIX_REMAINING"
NORM_BACKSLASH_REMAINING = "NORM_BACKSLASH_REMAINING"
NORM_DUPLICATE_SLASH = "NORM_DUPLICATE_SLASH"
NORM_DOT_SLASH_PREFIX = "NORM_DOT_SLASH_PREFIX"
NORM_WHITESPACE = "NORM_WHITESPACE"
NORM_INVALID = "NORM_INVALID"
MATRIX_SYMMETRY_VIOLATION = "MATRIX_SYMMETRY_VIOLATION"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def strip_owned_glob_prefix(pattern: str) -> str:
    """Strip whitespace and a leading case-insensitive ``new-module:`` prefix."""
    if not isinstance(pattern, str):
        raise ValueError(f"owned_glob must be a string, got {type(pattern).__name__}.")  # noqa: TRY004
    stripped = pattern.strip()
    if stripped.lower().startswith(_NEW_MODULE_PREFIX):
        return stripped[len(_NEW_MODULE_PREFIX):].strip()
    return stripped


def _has_glob_wildcard(pattern: str) -> bool:
    return any(ch in pattern for ch in "*?[]")


def classify_collision_kind(pat_a: str, pat_b: str) -> str:
    """Classify a colliding pair as ``'exact'`` or ``'wildcard'``."""
    norm_a = normalize_owned_glob(pat_a).lower()
    norm_b = normalize_owned_glob(pat_b).lower()
    if not _has_glob_wildcard(norm_a) and not _has_glob_wildcard(norm_b) and norm_a == norm_b:
        return "exact"
    return "wildcard"


def verify_glob_normalization(
    patterns: Sequence[str],
    *,
    normalizer: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Verify canonical and idempotent normalization for a sequence of glob patterns."""
    norm_fn = normalizer or normalize_owned_glob
    findings: list[dict[str, Any]] = []
    normalized_patterns: list[str] = []

    for idx, raw in enumerate(patterns):
        try:
            norm = norm_fn(raw)
        except ValueError as exc:
            findings.append({
                "code": NORM_INVALID,
                "index": idx,
                "pattern": raw if isinstance(raw, (str, int, float, bool, type(None))) else repr(raw),
                "message": str(exc),
            })
            continue

        normalized_patterns.append(norm)

        if norm != norm.strip():
            findings.append({
                "code": NORM_WHITESPACE,
                "index": idx,
                "pattern": raw,
                "normalized": norm,
                "message": f"Normalized pattern {norm!r} retains leading or trailing whitespace.",
            })
        if norm.lower().startswith(_NEW_MODULE_PREFIX):
            findings.append({
                "code": NORM_PREFIX_REMAINING,
                "index": idx,
                "pattern": raw,
                "normalized": norm,
                "message": f"Normalized pattern {norm!r} retains '{_NEW_MODULE_PREFIX}' prefix.",
            })
        if "\\" in norm:
            findings.append({
                "code": NORM_BACKSLASH_REMAINING,
                "index": idx,
                "pattern": raw,
                "normalized": norm,
                "message": f"Normalized pattern {norm!r} retains backslash separators.",
            })
        if "//" in norm:
            findings.append({
                "code": NORM_DUPLICATE_SLASH,
                "index": idx,
                "pattern": raw,
                "normalized": norm,
                "message": f"Normalized pattern {norm!r} contains duplicate slashes.",
            })
        if norm.startswith("./"):
            findings.append({
                "code": NORM_DOT_SLASH_PREFIX,
                "index": idx,
                "pattern": raw,
                "normalized": norm,
                "message": f"Normalized pattern {norm!r} retains leading './'.",
            })

        try:
            second = norm_fn(norm)
        except ValueError as exc:
            findings.append({
                "code": NORM_NOT_IDEMPOTENT,
                "index": idx,
                "pattern": raw,
                "normalized": norm,
                "message": f"Second normalization pass failed: {exc}",
            })
        else:
            if second != norm:
                findings.append({
                    "code": NORM_NOT_IDEMPOTENT,
                    "index": idx,
                    "pattern": raw,
                    "normalized": norm,
                    "second_pass": second,
                    "message": f"Normalization not idempotent: {norm!r} -> {second!r}.",
                })

    violation_count = len(findings)
    return {
        "ok": violation_count == 0,
        "violations": violation_count,
        "checked_count": len(patterns),
        "normalized_patterns": normalized_patterns,
        "findings": findings,
        "checked_at": _utc_now_iso(),
    }


def _normalize_lane_patterns(
    lanes: Mapping[str, Sequence[str]],
) -> tuple[dict[str, list[str]], list[dict[str, Any]]]:
    normalized_lanes: dict[str, list[str]] = {}
    findings: list[dict[str, Any]] = []
    for lane_id in sorted(lanes.keys()):
        raw_patterns = lanes[lane_id]
        norm_list: list[str] = []
        seen: set[str] = set()
        for idx, raw in enumerate(raw_patterns):
            try:
                norm = normalize_owned_glob(raw)
            except ValueError as exc:
                findings.append({
                    "code": NORM_INVALID,
                    "lane": lane_id,
                    "index": idx,
                    "pattern": raw if isinstance(raw, (str, int, float, bool, type(None))) else repr(raw),
                    "message": str(exc),
                })
                continue
            key = norm.lower()
            if key not in seen:
                seen.add(key)
                norm_list.append(norm)
        normalized_lanes[lane_id] = norm_list
    return normalized_lanes, findings


def build_conflict_matrix(
    lanes: Mapping[str, Sequence[str]],
    *,
    overlap_fn: Callable[[str, str], bool] | None = None,
) -> dict[str, Any]:
    """Build a deterministic pairwise conflict matrix across lanes."""
    check_overlap = overlap_fn or globs_may_overlap
    normalized_lanes, norm_findings = _normalize_lane_patterns(lanes)
    lane_ids = list(normalized_lanes.keys())

    collisions: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = list(norm_findings)
    matrix: dict[str, dict[str, list[dict[str, Any]]]] = {lid: {} for lid in lane_ids}

    pair_count = 0
    exact_count = 0
    wildcard_count = 0
    symmetric = True

    for i in range(len(lane_ids)):
        lane_a = lane_ids[i]
        globs_a = normalized_lanes[lane_a]
        for j in range(i + 1, len(lane_ids)):
            lane_b = lane_ids[j]
            globs_b = normalized_lanes[lane_b]
            pair_count += 1
            for ga in globs_a:
                for gb in globs_b:
                    ab = bool(check_overlap(ga, gb))
                    ba = bool(check_overlap(gb, ga))
                    if ab != ba:
                        symmetric = False
                        findings.append({
                            "code": MATRIX_SYMMETRY_VIOLATION,
                            "lane_a": lane_a,
                            "glob_a": ga,
                            "lane_b": lane_b,
                            "glob_b": gb,
                            "ab": ab,
                            "ba": ba,
                            "message": (
                                f"Overlap symmetry violated between {ga!r} and {gb!r}: "
                                f"overlap(a, b)={ab}, overlap(b, a)={ba}."
                            ),
                        })
                    if ab or ba:
                        kind = classify_collision_kind(ga, gb)
                        if kind == "exact":
                            exact_count += 1
                        else:
                            wildcard_count += 1
                        entry = {
                            "lane_a": lane_a,
                            "glob_a": ga,
                            "lane_b": lane_b,
                            "glob_b": gb,
                            "kind": kind,
                        }
                        collisions.append(entry)
                        matrix[lane_a].setdefault(lane_b, []).append({
                            "glob_a": ga,
                            "glob_b": gb,
                            "kind": kind,
                        })
                        matrix[lane_b].setdefault(lane_a, []).append({
                            "glob_a": gb,
                            "glob_b": ga,
                            "kind": kind,
                        })

    collision_count = len(collisions)
    violation_count = collision_count + len(findings)
    return {
        "ok": violation_count == 0,
        "violations": violation_count,
        "collision_count": collision_count,
        "lane_count": len(lane_ids),
        "pair_count": pair_count,
        "exact_collision_count": exact_count,
        "wildcard_collision_count": wildcard_count,
        "symmetric": symmetric,
        "normalized_patterns": normalized_lanes,
        "collisions": collisions,
        "matrix": matrix,
        "findings": findings,
        "checked_at": _utc_now_iso(),
    }


def verify_glob_conflict_matrix(
    lanes: Mapping[str, Sequence[str]],
    *,
    overlap_fn: Callable[[str, str], bool] | None = None,
) -> dict[str, Any]:
    """Verify pairwise glob disjointness and symmetry across lanes."""
    return build_conflict_matrix(lanes, overlap_fn=overlap_fn)


def verify_owned_glob_matrix(
    lanes: Mapping[str, Sequence[str]],
    *,
    check_normalization: bool = True,
    overlap_fn: Callable[[str, str], bool] | None = None,
) -> dict[str, Any]:
    """Combined verification: normalization idempotency + pairwise conflict matrix + symmetry."""
    all_patterns: list[str] = []
    for lane_id in sorted(lanes.keys()):
        all_patterns.extend(lanes[lane_id])

    norm_report = (
        verify_glob_normalization(all_patterns)
        if check_normalization
        else {
            "ok": True,
            "violations": 0,
            "checked_count": 0,
            "normalized_patterns": [],
            "findings": [],
            "checked_at": _utc_now_iso(),
        }
    )
    matrix_report = verify_glob_conflict_matrix(lanes, overlap_fn=overlap_fn)

    combined_findings: list[dict[str, Any]] = []
    seen_invalid: set[str] = set()
    for finding in norm_report["findings"]:
        if finding.get("code") == NORM_INVALID:
            seen_invalid.add(str(finding.get("pattern")))
        combined_findings.append(finding)
    for finding in matrix_report["findings"]:
        if finding.get("code") == NORM_INVALID and str(finding.get("pattern")) in seen_invalid:
            continue
        combined_findings.append(finding)

    collision_count = matrix_report["collision_count"]
    violation_count = collision_count + len(combined_findings)
    return {
        "ok": violation_count == 0,
        "violations": violation_count,
        "collision_count": collision_count,
        "lane_count": matrix_report["lane_count"],
        "pair_count": matrix_report["pair_count"],
        "exact_collision_count": matrix_report["exact_collision_count"],
        "wildcard_collision_count": matrix_report["wildcard_collision_count"],
        "symmetric": matrix_report["symmetric"],
        "normalized_patterns": matrix_report["normalized_patterns"],
        "collisions": matrix_report["collisions"],
        "matrix": matrix_report["matrix"],
        "findings": combined_findings,
        "normalization_ok": norm_report["ok"],
        "checked_at": _utc_now_iso(),
    }
