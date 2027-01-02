"""Distributed Bus 4-Tier Topology Policy & Hard L4+ Ceiling Enforcement Verifier.

Pure Python 3.10+ stdlib verifier enforcing strict downward single-tier transitions
(L0 -> L1 -> L2 -> L3), Hard L4+ Ceiling, native-swarm-at-L3-only invariant, and
disjoint manifest/slot ownership checks via ``topology_policy_cell``.

Produces deterministic SHA-384 enforcement receipts with fail-closed tamper detection.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import pathlib
import re
from datetime import datetime, timezone
from typing import Any

from ._shared import get_org_bus
from .topology_policy_cell import (
    assert_no_owned_glob_overlaps,
    evaluate_manifest_topology,
    find_owned_glob_overlaps,
)

SCHEMA_VERSION = "1.0"
VALID_MAX_TIER_DEPTH = 3
_TIER_PATTERN = re.compile(r"^L([0-9]+)$")

# Deterministic error codes
ERR_INVALID_TIER_LABEL = "INVALID_TIER_LABEL"
ERR_HARD_L4_CEILING = "HARD_L4_CEILING_VIOLATION"
ERR_SKIP_TIER = "SKIP_TIER_VIOLATION"
ERR_SAME_TIER = "SAME_TIER_VIOLATION"
ERR_UPWARD_TIER = "UPWARD_TIER_VIOLATION"
ERR_NATIVE_SWARM_TIER = "NATIVE_SWARM_TIER_VIOLATION"
ERR_OWNED_GLOB_OVERLAP = "OWNED_GLOB_OVERLAP"
ERR_MANIFEST_TOPOLOGY = "MANIFEST_TOPOLOGY_VIOLATION"


def _canonical_json(data: Any) -> bytes:
    """Serialize payload deterministically for SHA-384 hashing."""
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def compute_receipt_sha384(payload: dict[str, Any]) -> str:
    """Compute SHA-384 hex digest of a receipt payload excluding ``receipt_sha384``."""
    stripped = {k: v for k, v in payload.items() if k != "receipt_sha384"}
    return hashlib.sha384(_canonical_json(stripped)).hexdigest()


def _build_receipt(
    *,
    kind: str,
    ok: bool,
    violations: list[dict[str, Any]],
    context: dict[str, Any],
) -> dict[str, Any]:
    """Construct a signed enforcement receipt with UTC timestamp and SHA-384 digest."""
    receipt: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "kind": kind,
        "ok": bool(ok),
        "violations": list(violations),
        "context": dict(context),
        "verified_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    receipt["receipt_sha384"] = compute_receipt_sha384(receipt)
    return receipt


def verify_enforcement_receipt(receipt: dict[str, Any]) -> bool:
    """Fail-closed verification of a SHA-384 enforcement receipt.

    Returns ``False`` if the receipt is malformed, missing its digest, or tampered with.
    """
    if not isinstance(receipt, dict):
        return False
    recorded = receipt.get("receipt_sha384")
    if not isinstance(recorded, str) or len(recorded) != 96:
        return False
    try:
        expected = compute_receipt_sha384(receipt)
    except (TypeError, ValueError):
        return False
    return recorded == expected


def parse_tier(label: Any) -> int | None:
    """Parse a tier label like ``'L0'``..``'L99'`` into a non-negative integer, or ``None``."""
    if not isinstance(label, str):
        return None
    normalized = label.strip().upper()
    match = _TIER_PATTERN.match(normalized)
    if not match:
        return None
    return int(match.group(1))


def _violation(code: str, message: str, **details: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"code": code, "message": message}
    item.update(details)
    return item


def verify_native_swarm_spawn(parent_tier: Any) -> dict[str, Any]:
    """Enforce that native swarm workers may only be spawned by L3."""
    violations: list[dict[str, Any]] = []
    parsed = parse_tier(parent_tier)
    if parsed is None:
        violations.append(
            _violation(
                ERR_INVALID_TIER_LABEL,
                f"Malformed or unknown parent tier label: {parent_tier!r}.",
                parent_tier=parent_tier,
            )
        )
    elif parsed > VALID_MAX_TIER_DEPTH:
        violations.append(
            _violation(
                ERR_HARD_L4_CEILING,
                f"Hard L4+ ceiling violated: parent tier L{parsed} exceeds max L{VALID_MAX_TIER_DEPTH}.",
                parent_tier=f"L{parsed}",
            )
        )
    elif parsed != VALID_MAX_TIER_DEPTH:
        violations.append(
            _violation(
                ERR_NATIVE_SWARM_TIER,
                f"Native swarm workers are permitted only at L3; got L{parsed}.",
                parent_tier=f"L{parsed}",
            )
        )
    return _build_receipt(
        kind="native_swarm_spawn",
        ok=len(violations) == 0,
        violations=violations,
        context={"parent_tier": parent_tier},
    )


def verify_tier_transition(
    parent_tier: Any,
    target_tier: Any,
    *,
    is_native_swarm: bool = False,
) -> dict[str, Any]:
    """Verify a single parent->target tier spawn transition against 4-tier org physics.

    Approves only strict downward single-tier transitions: L0->L1, L1->L2, L2->L3.
    When ``is_native_swarm=True``, delegates to ``verify_native_swarm_spawn``.
    """
    if is_native_swarm:
        return verify_native_swarm_spawn(parent_tier)

    violations: list[dict[str, Any]] = []
    p_depth = parse_tier(parent_tier)
    t_depth = parse_tier(target_tier)

    if p_depth is None:
        violations.append(
            _violation(
                ERR_INVALID_TIER_LABEL,
                f"Malformed or unknown parent tier label: {parent_tier!r}.",
                role="parent",
                tier=parent_tier,
            )
        )
    if t_depth is None:
        violations.append(
            _violation(
                ERR_INVALID_TIER_LABEL,
                f"Malformed or unknown target tier label: {target_tier!r}.",
                role="target",
                tier=target_tier,
            )
        )

    if p_depth is not None and p_depth > VALID_MAX_TIER_DEPTH:
        violations.append(
            _violation(
                ERR_HARD_L4_CEILING,
                f"Hard L4+ ceiling violated: parent tier L{p_depth} exceeds max L{VALID_MAX_TIER_DEPTH}.",
                role="parent",
                tier=f"L{p_depth}",
            )
        )
    if t_depth is not None and t_depth > VALID_MAX_TIER_DEPTH:
        violations.append(
            _violation(
                ERR_HARD_L4_CEILING,
                f"Hard L4+ ceiling violated: target tier L{t_depth} exceeds max L{VALID_MAX_TIER_DEPTH}.",
                role="target",
                tier=f"L{t_depth}",
            )
        )

    if p_depth is not None and t_depth is not None and p_depth <= VALID_MAX_TIER_DEPTH and t_depth <= VALID_MAX_TIER_DEPTH:
        delta = t_depth - p_depth
        if delta == 0:
            violations.append(
                _violation(
                    ERR_SAME_TIER,
                    f"Same-tier spawn rejected: L{p_depth} -> L{t_depth}.",
                    parent_tier=f"L{p_depth}",
                    target_tier=f"L{t_depth}",
                )
            )
        elif delta < 0:
            violations.append(
                _violation(
                    ERR_UPWARD_TIER,
                    f"Upward-tier spawn rejected: L{p_depth} -> L{t_depth}.",
                    parent_tier=f"L{p_depth}",
                    target_tier=f"L{t_depth}",
                )
            )
        elif delta > 1:
            violations.append(
                _violation(
                    ERR_SKIP_TIER,
                    f"Skip-tier spawn rejected: L{p_depth} -> L{t_depth} (expected L{p_depth + 1}).",
                    parent_tier=f"L{p_depth}",
                    target_tier=f"L{t_depth}",
                )
            )

    return _build_receipt(
        kind="tier_transition",
        ok=len(violations) == 0,
        violations=violations,
        context={
            "parent_tier": parent_tier,
            "target_tier": target_tier,
            "is_native_swarm": bool(is_native_swarm),
        },
    )


def verify_manifest_topology_enforcement(
    manifest: dict[str, Any],
    *,
    allow_overlap: bool = False,
    repo_root: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Enforce 4-tier ceiling, disjoint ``owned_globs``, and Brooks's Law on a launch manifest."""
    violations: list[dict[str, Any]] = []
    entries = manifest.get("conversations") if isinstance(manifest, dict) else None
    if not isinstance(entries, list):
        violations.append(
            _violation(
                ERR_MANIFEST_TOPOLOGY,
                "Manifest must be a dict containing a 'conversations' list.",
            )
        )
        return _build_receipt(
            kind="manifest_topology",
            ok=False,
            violations=violations,
            context={"entry_count": 0},
        )

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        slot = str(entry.get("slot") or "<unnamed>").strip() or "<unnamed>"
        level = entry.get("level")
        if level is not None:
            parsed = parse_tier(level)
            if parsed is None:
                violations.append(
                    _violation(
                        ERR_INVALID_TIER_LABEL,
                        f"Slot {slot!r} declares invalid tier label {level!r}.",
                        slot=slot,
                        tier=level,
                    )
                )
            elif parsed > VALID_MAX_TIER_DEPTH:
                violations.append(
                    _violation(
                        ERR_HARD_L4_CEILING,
                        f"Slot {slot!r} violates Hard L4+ ceiling with tier L{parsed}.",
                        slot=slot,
                        tier=f"L{parsed}",
                    )
                )
        if entry.get("is_native_swarm") or entry.get("native_swarm"):
            swarm_res = verify_native_swarm_spawn(level)
            for v in swarm_res["violations"]:
                v_copy = dict(v)
                v_copy["slot"] = slot
                violations.append(v_copy)

    # Ensure org_bus is registered before invoking topology_policy_cell helpers
    if get_org_bus() is None:
        importlib.import_module("scripts.org_bus")

    # Brooks's Law checks via topology_policy_cell
    for warn in evaluate_manifest_topology(manifest):
        violations.append(
            _violation(
                ERR_MANIFEST_TOPOLOGY,
                warn.get("message", "Brooks's Law topology violation."),
                topology_code=warn.get("code", ""),
                slots=warn.get("slots", []),
            )
        )

    # Owned-glob overlap checks via topology_policy_cell
    if not allow_overlap:
        overlaps = find_owned_glob_overlaps(entries, repo_root=repo_root)
        if overlaps:
            for ov in overlaps:
                violations.append(
                    _violation(
                        ERR_OWNED_GLOB_OVERLAP,
                        f"Overlapping owned_globs: {ov['slot_a']}:{ov['glob_a']} <-> {ov['slot_b']}:{ov['glob_b']}",
                        **ov,
                    )
                )
        else:
            try:
                assert_no_owned_glob_overlaps(entries, allow_overlap=False, repo_root=repo_root)
            except ValueError as exc:
                violations.append(_violation(ERR_OWNED_GLOB_OVERLAP, str(exc)))

    return _build_receipt(
        kind="manifest_topology",
        ok=len(violations) == 0,
        violations=violations,
        context={
            "entry_count": len(entries),
            "allow_overlap": bool(allow_overlap),
        },
    )
