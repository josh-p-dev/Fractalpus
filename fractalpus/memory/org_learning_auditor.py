"""Cross-repo organizational learning uplift auditor and zombie-role detector.

Pure Python 3.10+ stdlib implementation with zero external dependencies.
Aggregates role outcomes across a primary repository and any enrolled downstream
repositories via ``fractalpus.roles.outcomes.iter_role_outcome_summaries``,
flags zero-effective zombie roles, measures positive uplift strictly from
verified effective outcomes, and persists ``org_learning_receipt.v1`` atomically
via ``fractalpus.fs_atomic.atomic_write_json``.
"""

from __future__ import annotations

import pathlib
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.roles.outcomes import iter_role_outcome_summaries

ORG_LEARNING_SCHEMA_VERSION = "org_learning_receipt.v1"
DEFAULT_ZOMBIE_MIN_INVOCATIONS = 5
DEFAULT_RECEIPT_REL_PATH = pathlib.Path(".ops") / "memory" / "org_learning_receipt.json"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _resolve_repo_root(repo_root: pathlib.Path | str) -> pathlib.Path:
    root = pathlib.Path(repo_root).resolve()
    if root.name == ".ops":
        return root.parent
    return root


def _repo_label(repo_root: pathlib.Path) -> str:
    return repo_root.name or str(repo_root)


def audit_org_learning(
    primary_repo: pathlib.Path | str,
    downstream_repos: Sequence[pathlib.Path | str] = (),
    *,
    zombie_min_invocations: int = DEFAULT_ZOMBIE_MIN_INVOCATIONS,
    receipt_path: pathlib.Path | str | None = None,
    write_receipt: bool = True,
) -> dict[str, Any]:
    """Audit role outcome uplift across primary and downstream repositories.

    Raw invocations never produce positive uplift when ``effective == 0``.
    Roles with ``invoked >= zombie_min_invocations`` and ``effective == 0``
    are flagged in ``zombie_roles``; roles with ``invoked > 0`` and
    ``effective > 0`` are listed in ``positive_uplift_roles``.
    """
    threshold = max(1, int(zombie_min_invocations))
    resolved_primary = _resolve_repo_root(primary_repo)

    seen: set[pathlib.Path] = {resolved_primary}
    resolved_downstream: list[pathlib.Path] = []
    for candidate in downstream_repos:
        resolved = _resolve_repo_root(candidate)
        if resolved in seen:
            continue
        seen.add(resolved)
        resolved_downstream.append(resolved)

    scanned_repos = [resolved_primary, *resolved_downstream]
    aggregated: dict[str, dict[str, Any]] = {}

    for repo_root in scanned_repos:
        label = _repo_label(repo_root)
        for summary in iter_role_outcome_summaries(repo_root):
            role_id = str(summary.get("role_id") or "").strip()
            if not role_id:
                continue
            invoked = max(0, int(summary.get("invoked", 0)))
            effective = max(0, int(summary.get("effective", 0)))
            verified_pass = max(0, int(summary.get("verified_pass", 0)))
            first_pass_ci = max(0, int(summary.get("first_pass_ci", 0)))
            scar_count = max(0, int(summary.get("scar_count", 0)))
            tokens_used = max(0, int(summary.get("tokens_used", 0)))
            tokens_saved = int(summary.get("tokens_saved", 0))
            last_utc = str(summary.get("last_recorded_utc") or "")

            bucket = aggregated.get(role_id)
            if bucket is None:
                bucket = {
                    "role_id": role_id,
                    "invoked": 0,
                    "effective": 0,
                    "verified_pass": 0,
                    "first_pass_ci": 0,
                    "scar_count": 0,
                    "tokens_used": 0,
                    "tokens_saved": 0,
                    "last_recorded_utc": "",
                    "per_repo": {},
                }
                aggregated[role_id] = bucket

            bucket["invoked"] += invoked
            bucket["effective"] += effective
            bucket["verified_pass"] += verified_pass
            bucket["first_pass_ci"] += first_pass_ci
            bucket["scar_count"] += scar_count
            bucket["tokens_used"] += tokens_used
            bucket["tokens_saved"] += tokens_saved
            if last_utc and last_utc >= bucket["last_recorded_utc"]:
                bucket["last_recorded_utc"] = last_utc

            per_repo_entry = bucket["per_repo"].get(label)
            if per_repo_entry is None:
                per_repo_entry = {
                    "repo_root": str(repo_root),
                    "invoked": 0,
                    "effective": 0,
                    "verified_pass": 0,
                    "first_pass_ci": 0,
                    "scar_count": 0,
                    "tokens_used": 0,
                    "tokens_saved": 0,
                }
                bucket["per_repo"][label] = per_repo_entry

            per_repo_entry["invoked"] += invoked
            per_repo_entry["effective"] += effective
            per_repo_entry["verified_pass"] += verified_pass
            per_repo_entry["first_pass_ci"] += first_pass_ci
            per_repo_entry["scar_count"] += scar_count
            per_repo_entry["tokens_used"] += tokens_used
            per_repo_entry["tokens_saved"] += tokens_saved

    zombie_roles: list[str] = []
    positive_uplift_roles: list[str] = []
    roles_out: dict[str, dict[str, Any]] = {}
    total_invoked = 0
    total_effective = 0

    for role_id in sorted(aggregated):
        entry = aggregated[role_id]
        invoked = entry["invoked"]
        effective = entry["effective"]
        total_invoked += invoked
        total_effective += effective

        effective_rate = round(effective / invoked, 6) if invoked > 0 else 0.0
        net_uplift = effective_rate if (invoked > 0 and effective > 0) else 0.0
        is_zombie = invoked >= threshold and effective == 0
        is_positive = invoked > 0 and effective > 0 and net_uplift > 0.0

        if is_zombie:
            zombie_roles.append(role_id)
        if is_positive:
            positive_uplift_roles.append(role_id)

        entry["effective_rate"] = effective_rate
        entry["net_uplift"] = net_uplift
        entry["is_zombie"] = is_zombie
        entry["positive_uplift"] = is_positive
        roles_out[role_id] = entry

    target_receipt = (
        pathlib.Path(receipt_path).resolve()
        if receipt_path is not None
        else resolved_primary / DEFAULT_RECEIPT_REL_PATH
    )
    receipt: dict[str, Any] = {
        "schema_version": ORG_LEARNING_SCHEMA_VERSION,
        "generated_utc": _utc_now_iso(),
        "primary_repo": str(resolved_primary),
        "downstream_repos": [str(p) for p in resolved_downstream],
        "repos_scanned": [str(p) for p in scanned_repos],
        "zombie_min_invocations": threshold,
        "total_roles": len(roles_out),
        "total_invoked": total_invoked,
        "total_effective": total_effective,
        "zombie_roles": zombie_roles,
        "positive_uplift_roles": positive_uplift_roles,
        "roles": roles_out,
        "receipt_path": str(target_receipt) if write_receipt else "",
    }

    if write_receipt:
        atomic_write_json(target_receipt, receipt)

    return receipt


__all__ = [
    "DEFAULT_RECEIPT_REL_PATH",
    "DEFAULT_ZOMBIE_MIN_INVOCATIONS",
    "ORG_LEARNING_SCHEMA_VERSION",
    "audit_org_learning",
]
