"""Cross-Wave Contradiction Resolution & Atomic Belief Supersession Ledger (#8213 / BR-2).

Deterministically reconciles contradictory belief pairs by ranking:
  1. Verification tier (``live_verified > unit_verified > unverified``)
  2. Explicit human authority
  3. Recency (timezone-aware UTC timestamp)

Preserves full provenance of superseded beliefs in an atomic JSON ledger
written via ``fractalpus.fs_atomic``. Detects direct and transitive
supersession cycles (e.g. ``A -> B -> A``) and rejects them before
mutating the ledger file.
"""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.consolidation.supersession_graph import (
    SupersessionCycleError,
    format_utc_iso,
    parse_iso8601_utc,
)
from fractalpus.fs_atomic import atomic_file_lock, atomic_write_json

SCHEMA_VERSION = "BeliefSupersessionLedgerV1"
DEFAULT_LEDGER_RELPATH = Path(".ops") / "belief_supersession_ledger.json"

VERIFICATION_TIER_RANK: dict[str, int] = {
    "live_verified": 2,
    "unit_verified": 1,
    "unverified": 0,
}


def _utc_now_iso() -> str:
    return format_utc_iso(datetime.now(timezone.utc))


def _normalize_tier(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if raw in VERIFICATION_TIER_RANK:
        return raw
    if "live" in raw:
        return "live_verified"
    if "unit" in raw:
        return "unit_verified"
    return "unverified"


def _extract_attr_or_key(obj: Any, *names: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        for name in names:
            if name in obj and obj[name] is not None:
                return obj[name]
        return default
    for name in names:
        val = getattr(obj, name, None)
        if val is not None:
            return val
    return default


def _parse_timestamp_safe(value: Any) -> datetime | None:
    if value is None or str(value).strip() == "":
        return None
    try:
        return parse_iso8601_utc(value, field_name="timestamp")
    except ValueError:
        return None


def _extract_belief_fields(belief: Any) -> dict[str, Any]:
    belief_id = str(
        _extract_attr_or_key(belief, "belief_id", "id", default="")
    ).strip()
    if not belief_id:
        raise ValueError("Belief entry must have a non-empty belief_id")
    tier = _normalize_tier(
        _extract_attr_or_key(
            belief,
            "verification_tier",
            "evidence_tier",
            "tier",
            default="unverified",
        )
    )
    ts_raw = _extract_attr_or_key(
        belief,
        "resolved_utc",
        "updated_at_utc",
        "recorded_at_utc",
        "created_at_utc",
        "timestamp",
        "timestamp_utc",
        default=None,
    )
    ts_dt = _parse_timestamp_safe(ts_raw)
    human_auth_raw = _extract_attr_or_key(
        belief,
        "human_authority",
        "explicit_human_authority",
        "authority",
        default=False,
    )
    if isinstance(human_auth_raw, str):
        human_authority = human_auth_raw.strip().lower() in {
            "true",
            "1",
            "yes",
            "human",
            "explicit_human",
        }
    else:
        human_authority = bool(human_auth_raw)
    text = str(_extract_attr_or_key(belief, "text", "statement", default=""))
    anchor = str(_extract_attr_or_key(belief, "anchor", default=""))
    return {
        "belief_id": belief_id,
        "verification_tier": tier,
        "tier_rank": VERIFICATION_TIER_RANK[tier],
        "timestamp_dt": ts_dt,
        "timestamp_iso": format_utc_iso(ts_dt) if ts_dt is not None else "",
        "human_authority": human_authority,
        "text": text,
        "anchor": anchor,
    }


def _has_cycle_path(adjacency: dict[str, set[str]], start: str, target: str) -> bool:
    """Return True if ``target`` is reachable from ``start`` in ``adjacency``."""
    if start == target:
        return True
    visited: set[str] = {start}
    queue: deque[str] = deque([start])
    while queue:
        node = queue.popleft()
        for nxt in adjacency.get(node, ()):
            if nxt == target:
                return True
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    return False


@dataclass(frozen=True)
class SupersessionResolution:
    """Deterministic resolution record for a contradictory belief pair."""

    winner_id: str
    superseded_id: str
    reason: str
    resolved_utc: str
    needs_human_review: bool = False
    winner_tier: str = "unverified"
    superseded_tier: str = "unverified"
    provenance: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "winner_id": self.winner_id,
            "superseded_id": self.superseded_id,
            "reason": self.reason,
            "resolved_utc": self.resolved_utc,
            "needs_human_review": self.needs_human_review,
            "superseded_by": None if self.needs_human_review else self.winner_id,
            "winner_tier": self.winner_tier,
            "superseded_tier": self.superseded_tier,
            "provenance": dict(self.provenance),
        }


def _load_ledger_payload(ledger_path: Path) -> dict[str, Any]:
    if not ledger_path.is_file():
        return {
            "schema_version": SCHEMA_VERSION,
            "beliefs": {},
            "resolutions": [],
            "updated_at_utc": _utc_now_iso(),
        }
    raw = ledger_path.read_text(encoding="utf-8-sig")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise TypeError(f"Expected JSON object in supersession ledger: {ledger_path}")
    data.setdefault("schema_version", SCHEMA_VERSION)
    data.setdefault("beliefs", {})
    data.setdefault("resolutions", [])
    return data


def _build_adjacency(resolutions: Sequence[Mapping[str, Any]]) -> dict[str, set[str]]:
    adjacency: dict[str, set[str]] = {}
    for entry in resolutions:
        if entry.get("needs_human_review"):
            continue
        superseded_id = str(entry.get("superseded_id") or "").strip()
        winner_id = str(entry.get("winner_id") or "").strip()
        if superseded_id and winner_id:
            adjacency.setdefault(superseded_id, set()).add(winner_id)
    return adjacency


def _extract_pair_sides(pair: Any) -> tuple[Any, Any]:
    if isinstance(pair, Mapping):
        if "candidate" in pair and "existing" in pair:
            return pair["candidate"], pair["existing"]
        if "belief_a" in pair and "belief_b" in pair:
            return pair["belief_a"], pair["belief_b"]
        if "left" in pair and "right" in pair:
            return pair["left"], pair["right"]
        raise ValueError(
            "Contradiction pair mapping must contain (candidate, existing) or (belief_a, belief_b)"
        )
    if hasattr(pair, "candidate") and hasattr(pair, "existing"):
        return pair.candidate, pair.existing
    if isinstance(pair, (tuple, list)) and len(pair) == 2:
        return pair[0], pair[1]
    raise TypeError(f"Unsupported contradiction pair type: {type(pair).__name__}")


def _rank_pair(
    left: dict[str, Any],
    right: dict[str, Any],
    resolved_utc: str,
) -> SupersessionResolution:
    """Rank two conflicting beliefs deterministically.

    Order: verification tier > explicit human authority > recency.
    When both share the same verification tier and have conflicting human
    timestamps (or are completely tied), sets ``needs_human_review=True``.
    """
    provenance = {
        left["belief_id"]: {
            "verification_tier": left["verification_tier"],
            "human_authority": left["human_authority"],
            "timestamp_utc": left["timestamp_iso"],
            "anchor": left["anchor"],
            "text": left["text"],
        },
        right["belief_id"]: {
            "verification_tier": right["verification_tier"],
            "human_authority": right["human_authority"],
            "timestamp_utc": right["timestamp_iso"],
            "anchor": right["anchor"],
            "text": right["text"],
        },
    }

    # 1. Verification tier
    if left["tier_rank"] != right["tier_rank"]:
        winner, loser = (left, right) if left["tier_rank"] > right["tier_rank"] else (right, left)
        return SupersessionResolution(
            winner_id=winner["belief_id"],
            superseded_id=loser["belief_id"],
            reason=(
                f"higher_verification_tier:"
                f"{winner['verification_tier']}>{loser['verification_tier']}"
            ),
            resolved_utc=resolved_utc,
            needs_human_review=False,
            winner_tier=winner["verification_tier"],
            superseded_tier=loser["verification_tier"],
            provenance=provenance,
        )

    # 2. Same tier: check conflicting human timestamps / authority
    both_human = left["human_authority"] and right["human_authority"]
    left_ts = left["timestamp_dt"]
    right_ts = right["timestamp_dt"]

    if both_human and left_ts != right_ts:
        return SupersessionResolution(
            winner_id=left["belief_id"],
            superseded_id=right["belief_id"],
            reason="tie_conflicting_human_timestamps",
            resolved_utc=resolved_utc,
            needs_human_review=True,
            winner_tier=left["verification_tier"],
            superseded_tier=right["verification_tier"],
            provenance=provenance,
        )

    # 3. Single explicit human authority beats non-human at the same tier
    if left["human_authority"] != right["human_authority"]:
        winner, loser = (left, right) if left["human_authority"] else (right, left)
        return SupersessionResolution(
            winner_id=winner["belief_id"],
            superseded_id=loser["belief_id"],
            reason="explicit_human_authority",
            resolved_utc=resolved_utc,
            needs_human_review=False,
            winner_tier=winner["verification_tier"],
            superseded_tier=loser["verification_tier"],
            provenance=provenance,
        )

    # 4. Recency when both have timestamps
    if left_ts is not None and right_ts is not None and left_ts != right_ts:
        winner, loser = (left, right) if left_ts > right_ts else (right, left)
        return SupersessionResolution(
            winner_id=winner["belief_id"],
            superseded_id=loser["belief_id"],
            reason=f"more_recent:{winner['timestamp_iso']}>{loser['timestamp_iso']}",
            resolved_utc=resolved_utc,
            needs_human_review=False,
            winner_tier=winner["verification_tier"],
            superseded_tier=loser["verification_tier"],
            provenance=provenance,
        )

    # 5. Complete tie / indistinguishable evidence -> escalate to human review
    return SupersessionResolution(
        winner_id=left["belief_id"],
        superseded_id=right["belief_id"],
        reason="ambiguous_tie_requires_human_review",
        resolved_utc=resolved_utc,
        needs_human_review=True,
        winner_tier=left["verification_tier"],
        superseded_tier=right["verification_tier"],
        provenance=provenance,
    )


def reconcile_contradiction_pairs(
    pairs: Sequence[Any],
    ledger_path: Path | str | None = None,
    *,
    resolved_utc: str | None = None,
) -> list[SupersessionResolution]:
    """Reconcile contradictory belief pairs and persist atomically to ``ledger_path``.

    Preserves all prior beliefs and marks superseded entries with
    ``superseded_by=winner_id``. Rejects cyclic supersessions (e.g.
    ``A -> B -> A`` or self-loops) with ``SupersessionCycleError`` without
    modifying the ledger file.
    """
    target = Path(ledger_path) if ledger_path is not None else DEFAULT_LEDGER_RELPATH
    stamp = format_utc_iso(parse_iso8601_utc(resolved_utc)) if resolved_utc else _utc_now_iso()

    with atomic_file_lock(target):
        payload = _load_ledger_payload(target)
        beliefs: dict[str, dict[str, Any]] = dict(payload.get("beliefs") or {})
        existing_resolutions: list[dict[str, Any]] = list(payload.get("resolutions") or [])
        adjacency = _build_adjacency(existing_resolutions)

        new_resolutions: list[SupersessionResolution] = []

        for pair in pairs:
            left_raw, right_raw = _extract_pair_sides(pair)
            left = _extract_belief_fields(left_raw)
            right = _extract_belief_fields(right_raw)

            if left["belief_id"] == right["belief_id"]:
                raise SupersessionCycleError(
                    f"Self-loop supersession rejected: {left['belief_id']!r} cannot supersede itself"
                )

            resolution = _rank_pair(left, right, stamp)

            if not resolution.needs_human_review:
                if _has_cycle_path(adjacency, resolution.winner_id, resolution.superseded_id):
                    raise SupersessionCycleError(
                        f"Cyclic supersession rejected: "
                        f"{resolution.superseded_id!r} -> {resolution.winner_id!r} creates a cycle"
                    )
                adjacency.setdefault(resolution.superseded_id, set()).add(resolution.winner_id)

            new_resolutions.append(resolution)

        # Apply updates to in-memory copy only after all pairs pass cycle checks
        for res in new_resolutions:
            for bid, meta in res.provenance.items():
                entry = dict(beliefs.get(bid) or {"belief_id": bid})
                entry.update(meta)
                beliefs[bid] = entry
            if not res.needs_human_review:
                superseded_entry = dict(beliefs.get(res.superseded_id) or {"belief_id": res.superseded_id})
                superseded_entry["superseded_by"] = res.winner_id
                superseded_entry["superseded_reason"] = res.reason
                superseded_entry["superseded_utc"] = res.resolved_utc
                beliefs[res.superseded_id] = superseded_entry
            existing_resolutions.append(res.to_dict())

        updated_payload = {
            "schema_version": SCHEMA_VERSION,
            "beliefs": beliefs,
            "resolutions": existing_resolutions,
            "updated_at_utc": stamp,
        }
        atomic_write_json(target, updated_payload)

    return new_resolutions


__all__ = [
    "DEFAULT_LEDGER_RELPATH",
    "SCHEMA_VERSION",
    "VERIFICATION_TIER_RANK",
    "SupersessionCycleError",
    "SupersessionResolution",
    "reconcile_contradiction_pairs",
]
