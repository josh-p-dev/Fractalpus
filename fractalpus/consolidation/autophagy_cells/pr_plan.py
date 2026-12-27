"""Fail-closed entropy-reaper PR planning gated by immutable safety rails."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
import subprocess
from typing import Any

from fractalpus.rsi.immutable_rails import (
    ImmutableRailViolation,
    assert_mutation_allowed,
    check_path_immutable,
)

from ._common import (
    BORAX_SHELFWARE_TAG,
    UNREALIZED_POTENTIAL_TAG,
    _COMMIT_TITLE,
    _GIT_TIMEOUT_SECONDS,
    _f,
    _is_ops_path,
    _normalize_relpath,
    _utc_now,
)
from .antibodies import (
    _compute_entropy_score,
    _extract_borax_shelfware_list,
    _extract_finding_lists,
    _is_blocked_from_compost_plan,
)
from .eligibility import _discover_core_organ_probes, _resolve_organ_probe_path


def build_entropy_reaper_pr_plan(
    repo_root: Path | str,
    findings: Mapping[str, Any],
    *,
    ops_dir: Path | str | None = None,
    branch_name: str | None = None,
    propose_pr: bool = False,
    auto_merge_safe: bool = False,
    dry_run: bool = True,
    verify_commands: Sequence[Sequence[str]] | None = None,
    entropy_threshold: float = 1.0,
) -> dict[str, Any]:
    """Build a fail-closed entropy-reaper PR plan gated by immutable rails."""
    root = Path(repo_root)
    audit_ops = None if dry_run else (Path(ops_dir) if ops_dir is not None else root / ".ops")
    cement_list, drift_list = _f("_extract_finding_lists", _extract_finding_lists)(findings)
    raw_shelfware_list = _f("_extract_borax_shelfware_list", _extract_borax_shelfware_list)(findings)
    shelfware_list: list[dict[str, Any]] = []
    skipped_unrealized_potential_candidates: list[dict[str, Any]] = []
    for item in raw_shelfware_list:
        if _f("_is_blocked_from_compost_plan", _is_blocked_from_compost_plan)(item):
            skipped_unrealized_potential_candidates.append(
                {
                    "organ_id": str(item.get("organ_id") or item.get("id") or "").strip(),
                    "classification": str(
                        item.get("classification") or UNREALIZED_POTENTIAL_TAG
                    ),
                    "recommended_action": "diagnose_and_integrate",
                    "reason": (
                        "Rev 62 Pillar 4: zero-invocation / unintegrated organs are "
                        "UNREALIZED_POTENTIAL and never enter deletion plans."
                    ),
                }
            )
            continue
        shelfware_list.append(item)
    discovered_probes = _f("_discover_core_organ_probes", _discover_core_organ_probes)() if shelfware_list else {}
    entropy_score = _f("_compute_entropy_score", _compute_entropy_score)(cement_list, drift_list, shelfware_list)
    threshold_crossed = entropy_score >= entropy_threshold

    today_tag = _f("_utc_now", _utc_now)().strftime("%Y%m%d")
    resolved_branch = branch_name or f"refactor/autophagy-{today_tag}"

    raw_candidates: list[dict[str, Any]] = []
    for item in cement_list:
        path = _f("_normalize_relpath", _normalize_relpath)(item.get("path", ""))
        if path:
            raw_candidates.append(
                {
                    "path": path,
                    "kind": "cement_test",
                    "reason": str(item.get("reason") or "cement test churn"),
                }
            )
    for item in drift_list:
        for rc in item.get("refactor_candidates") or []:
            path = _f("_normalize_relpath", _normalize_relpath)(rc.get("path", ""))
            if path:
                raw_candidates.append(
                    {
                        "path": path,
                        "kind": "ssot_drift",
                        "reason": str(rc.get("reason") or "duplicate literal drift"),
                    }
                )
    for item in shelfware_list:
        if _f("_is_blocked_from_compost_plan", _is_blocked_from_compost_plan)(item):
            continue
        organ_id = str(item.get("organ_id") or item.get("id") or "").strip()
        if not organ_id:
            continue
        path = _f("_normalize_relpath", _normalize_relpath)(
            item.get("path") or _f("_resolve_organ_probe_path", _resolve_organ_probe_path)(organ_id, discovered_probes)
        )
        raw_candidates.append(
            {
                "path": path,
                "kind": "borax_shelfware",
                "classification": BORAX_SHELFWARE_TAG,
                "organ_id": organ_id,
                "reason": str(
                    item.get("reason") or "zero effective outcomes across consecutive waves"
                ),
                "recommended_action": str(item.get("recommended_action") or "borax_compost"),
            }
        )

    safe_candidates: list[dict[str, Any]] = []
    rejected_candidates: list[dict[str, Any]] = []
    warnings: list[str] = []
    immutable_check_cache: dict[str, str | None] = {}

    for cand in raw_candidates:
        path = cand["path"]
        if _f("_is_ops_path", _is_ops_path)(path):
            rejected_candidates.append(
                {
                    "path": path,
                    "kind": cand["kind"],
                    "reason": "ops directory path is excluded from repo mutations",
                }
            )
            continue
        if path not in immutable_check_cache:
            try:
                _f("check_path_immutable", check_path_immutable)(path, repo_root=root, ops_dir=audit_ops)
                immutable_check_cache[path] = None
            except (ImmutableRailViolation, PermissionError) as exc:
                immutable_check_cache[path] = str(exc)
        violation = immutable_check_cache[path]
        if violation is not None:
            rejected_candidates.append(
                {
                    "path": path,
                    "kind": cand["kind"],
                    "reason": violation,
                }
            )
            continue
        safe_candidates.append(cand)

    immutable_rails_ok = len(rejected_candidates) == 0
    if safe_candidates:
        unique_paths = sorted({c["path"] for c in safe_candidates})
        try:
            _f("assert_mutation_allowed", assert_mutation_allowed)(
                unique_paths,
                repo_root=root,
                ops_dir=audit_ops,
            )
        except (ImmutableRailViolation, PermissionError) as exc:
            immutable_rails_ok = False
            warnings.append(f"assert_mutation_allowed rejected safe candidates: {exc}")
            for cand in safe_candidates:
                rejected_candidates.append(
                    {
                        "path": cand["path"],
                        "kind": cand["kind"],
                        "reason": str(exc),
                    }
                )
            safe_candidates = []

    if not raw_candidates:
        status = "clean"
    elif not safe_candidates and rejected_candidates:
        status = "rejected_by_rails"
    else:
        status = "plan_ready"

    pr_proposed = False
    pr_url: str | None = None
    if propose_pr and status == "plan_ready":
        warnings.append(
            "advisory refactor candidates only; skipping empty/speculative PR creation"
        )

    verify_ok = False
    if verify_commands and pr_proposed:
        verify_ok = True
        for cmd in verify_commands:
            try:
                proc = _f("subprocess", subprocess).run(
                    list(cmd),
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    shell=False,
                    timeout=_GIT_TIMEOUT_SECONDS,
                    check=False,
                )
                if proc.returncode != 0:
                    verify_ok = False
                    warnings.append(f"verify command exited {proc.returncode}: {cmd}")
                    break
            except OSError as exc:
                verify_ok = False
                warnings.append(f"verify command failed to execute: {exc}")
                break

    auto_merge_safe_allowed = (
        bool(auto_merge_safe)
        and immutable_rails_ok
        and not rejected_candidates
        and pr_proposed
        and verify_ok
    )

    return {
        "branch_name": resolved_branch,
        "commit_title": _COMMIT_TITLE,
        "entropy_score": entropy_score,
        "threshold_crossed": threshold_crossed,
        "safe_candidates": safe_candidates,
        "rejected_immutable_rail_candidates": rejected_candidates,
        "skipped_unrealized_potential_candidates": skipped_unrealized_potential_candidates,
        "immutable_rails_ok": immutable_rails_ok,
        "propose_pr_requested": bool(propose_pr),
        "pr_proposed": pr_proposed,
        "pr_url": pr_url,
        "auto_merge_safe_requested": bool(auto_merge_safe),
        "auto_merge_safe_allowed": auto_merge_safe_allowed,
        "auto_merged": False,
        "status": status,
        "warnings": warnings,
    }
