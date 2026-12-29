"""Multi-repo fleet coordinator: wave planning, rollout status, and invariant verification."""

from __future__ import annotations

from typing import Any

from fractalpus.fleet.fleet_manifest import (
    FleetAirgapViolationError,
    FleetManifest,
    FleetManifestError,
    FleetRepo,
    check_airgap,
    plan_waves,
    validate_dag,
)


def _compute_repo_state(repo: FleetRepo, by_name: dict[str, FleetRepo]) -> str:
    if repo.status == "merged":
        return "merged"
    if repo.status == "blocked":
        return "blocked"
    if repo.status in {"open", "ci_green"}:
        return "in_progress"
    # pending
    if all(by_name[dep].status == "merged" for dep in repo.depends_on):
        return "ready"
    return "waiting_on_upstream"


def plan(manifest: FleetManifest, *, strict: bool = True) -> dict[str, Any]:
    """Validate DAG, check airgap invariants, and produce a deterministic wave plan.

    When ``strict=True`` (the default), raises :class:`FleetAirgapViolationError`
    if any airgap violation is found. When ``strict=False``, returns violations
    in the result dictionary with ``ok=False``.
    """
    validate_dag(manifest)
    violations = check_airgap(manifest)
    if violations and strict:
        raise FleetAirgapViolationError(
            f"Fleet airgap check failed with {len(violations)} violation(s)",
            violations=violations,
        )

    waves = plan_waves(manifest)
    return {
        "ok": len(violations) == 0,
        "name": manifest.name,
        "repo_count": len(manifest.repos),
        "wave_count": len(waves),
        "waves": waves,
        "airgap_violations": [v.to_dict() for v in violations],
    }


def status(manifest: FleetManifest) -> dict[str, Any]:
    """Compute unified rollout status per wave and per repository."""
    validate_dag(manifest)
    by_name = manifest.by_name()
    waves = plan_waves(manifest)
    violations = check_airgap(manifest)

    repo_entries: dict[str, dict[str, Any]] = {}
    state_counts: dict[str, int] = {
        "merged": 0,
        "blocked": 0,
        "in_progress": 0,
        "ready": 0,
        "waiting_on_upstream": 0,
    }
    wave_entries: list[dict[str, Any]] = []

    for wave_idx, wave_repos in enumerate(waves):
        wave_items: list[dict[str, Any]] = []
        for repo_name in wave_repos:
            repo = by_name[repo_name]
            state = _compute_repo_state(repo, by_name)
            state_counts[state] += 1
            unmerged_deps = sorted(dep for dep in repo.depends_on if by_name[dep].status != "merged")
            item = {
                "name": repo.name,
                "visibility": repo.visibility,
                "status": repo.status,
                "state": state,
                "wave": wave_idx,
                "depends_on": list(repo.depends_on),
                "waiting_on": unmerged_deps if state == "waiting_on_upstream" else [],
                "branch": repo.branch,
                "pr_url": repo.pr_url,
                "pr_number": repo.pr_number,
            }
            repo_entries[repo.name] = item
            wave_items.append(item)
        wave_entries.append({"wave": wave_idx, "repos": wave_items})

    return {
        "ok": len(violations) == 0,
        "name": manifest.name,
        "repo_count": len(manifest.repos),
        "wave_count": len(waves),
        "summary": state_counts,
        "waves": wave_entries,
        "repos": repo_entries,
        "airgap_violations": [v.to_dict() for v in violations],
    }


def verify(manifest: FleetManifest) -> dict[str, Any]:
    """Verify DAG acyclicity, airgap invariants, and upstream-before-downstream ordering."""
    errors: list[str] = []
    ordering_violations: list[dict[str, Any]] = []
    waves: list[list[str]] = []

    by_name = manifest.by_name()
    dag_ok = True
    try:
        validate_dag(manifest)
        waves = plan_waves(manifest)
    except FleetManifestError as exc:
        dag_ok = False
        errors.append(str(exc))

    airgap_violations = check_airgap(manifest)
    for violation in airgap_violations:
        errors.append(violation.detail)

    if dag_ok:
        for repo_name in sorted(by_name):
            repo = by_name[repo_name]
            if repo.status != "merged":
                continue
            for dep in sorted(repo.depends_on):
                dep_repo = by_name[dep]
                if dep_repo.status != "merged":
                    detail = (
                        f"Downstream repo '{repo.name}' is merged while upstream "
                        f"dependency '{dep}' has status '{dep_repo.status}'"
                    )
                    ordering_violations.append(
                        {
                            "repo": repo.name,
                            "dependency": dep,
                            "repo_status": repo.status,
                            "dependency_status": dep_repo.status,
                            "detail": detail,
                        }
                    )
                    errors.append(detail)

    ok = len(errors) == 0 and len(airgap_violations) == 0 and len(ordering_violations) == 0
    return {
        "ok": ok,
        "errors": errors,
        "airgap_violations": [v.to_dict() for v in airgap_violations],
        "ordering_violations": ordering_violations,
        "waves": waves,
    }


__all__ = [
    "plan",
    "status",
    "verify",
]
