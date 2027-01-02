"""Fleet-Ops SmartScripts: deterministic, SHA-256-sealed, $0-token workflows.

Pure Python 3.10+ stdlib facade over:
- ``fractalpus.smartscripts.fleet_dispatch_cell``: catalog, materialization, repair, and dispatch.
- ``fractalpus.smartscripts.fleet_cells.manifest_ops``: pre-PR checks, board seed/audit, validation, and planning.
- ``fractalpus.smartscripts.fleet_cells.execution_ops``: merge, CI, retire, shift-rebind, worktree, hygiene, dogfood, and release ops.
"""

from __future__ import annotations

import logging
import subprocess  # noqa: F401  # Back-compat for tests monkeypatching fleet_ops.subprocess.run
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.fleet_cells.execution_ops import (
    _ALLOWED_CI_CONCLUSIONS,  # noqa: F401
    _ALREADY_MERGED_OR_WORKTREE_MARKERS,  # noqa: F401
    _run_cmd,
)
from fractalpus.smartscripts.fleet_cells.execution_ops import (
    _check_pr_ci_and_head as _cell_check_pr_ci_and_head,
)
from fractalpus.smartscripts.fleet_cells.execution_ops import (
    _find_linked_worktrees_for_branch as _cell_find_linked_worktrees_for_branch,
)
from fractalpus.smartscripts.fleet_cells.execution_ops import (
    _fleet_ci_inspect_and_classify as _cell_fleet_ci_inspect_and_classify,
)
from fractalpus.smartscripts.fleet_cells.execution_ops import (
    _fleet_ci_unblock_action as _cell_fleet_ci_unblock_action,
)
from fractalpus.smartscripts.fleet_cells.execution_ops import (
    _fleet_issue_and_link as _cell_fleet_issue_and_link,
)
from fractalpus.smartscripts.fleet_cells.execution_ops import (
    _fleet_live_dogfood_crucible as _cell_fleet_live_dogfood_crucible,
)
from fractalpus.smartscripts.fleet_cells.execution_ops import (
    _fleet_merge_cleanup_and_retire as _cell_fleet_merge_cleanup_and_retire,
)
from fractalpus.smartscripts.fleet_cells.execution_ops import (
    _fleet_merge_squash_and_pull as _cell_fleet_merge_squash_and_pull,
)
from fractalpus.smartscripts.fleet_cells.execution_ops import (
    _fleet_merge_validate_ci as _cell_fleet_merge_validate_ci,
)
from fractalpus.smartscripts.fleet_cells.execution_ops import (
    _fleet_release_verify_upgrade as _cell_fleet_release_verify_upgrade,
)
from fractalpus.smartscripts.fleet_cells.execution_ops import (
    _fleet_retire_lane_and_prune as _cell_fleet_retire_lane_and_prune,
)
from fractalpus.smartscripts.fleet_cells.execution_ops import (
    _fleet_shift_rebind_and_retire as _cell_fleet_shift_rebind_and_retire,
)
from fractalpus.smartscripts.fleet_cells.execution_ops import (
    _fleet_worktree_and_bus_hygiene as _cell_fleet_worktree_and_bus_hygiene,
)
from fractalpus.smartscripts.fleet_cells.execution_ops import (
    _fleet_worktree_forge as _cell_fleet_worktree_forge,
)
from fractalpus.smartscripts.fleet_cells.execution_ops import (
    _inspect_pr_ci_and_head as _cell_inspect_pr_ci_and_head,
)
from fractalpus.smartscripts.fleet_cells.execution_ops import (
    _remove_linked_worktrees_and_branch as _cell_remove_linked_worktrees_and_branch,
)
from fractalpus.smartscripts.fleet_cells.manifest_ops import (
    _BARE_SCRIPTS_IMPORT_TEST,  # noqa: F401
    _PACKAGING_HYGIENE_TEST,  # noqa: F401
    _PRE_PR_INVARIANT_TESTS,  # noqa: F401
    _SYS_PATH_MUTATION_TEST,  # noqa: F401
    _build_blood_checks,  # noqa: F401
    _build_pytest_command,  # noqa: F401
    _detect_consumer_test_checks,  # noqa: F401
    _has_active_shift_card,
    _resolve_blood_bin,  # noqa: F401
    _resolve_pre_pr_pytest_targets,  # noqa: F401
)
from fractalpus.smartscripts.fleet_cells.manifest_ops import (
    _fleet_pre_pr_checks as _cell_fleet_pre_pr_checks,
)
from fractalpus.smartscripts.fleet_cells.manifest_ops import (
    _fleet_retire_verify_done as _cell_fleet_retire_verify_done,
)
from fractalpus.smartscripts.fleet_cells.manifest_ops import (
    _fleet_roadmap_replenish as _cell_fleet_roadmap_replenish,
)
from fractalpus.smartscripts.fleet_cells.manifest_ops import (
    _fleet_seed_audit_board as _cell_fleet_seed_audit_board,
)
from fractalpus.smartscripts.fleet_cells.manifest_ops import (
    _fleet_seed_create_epic_tree as _cell_fleet_seed_create_epic_tree,
)
from fractalpus.smartscripts.fleet_cells.manifest_ops import (
    _fleet_shift_validate_handoff as _cell_fleet_shift_validate_handoff,
)
from fractalpus.smartscripts.fleet_cells.manifest_ops import (
    _list_pre_pr_changed_files as _cell_list_pre_pr_changed_files,
)
from fractalpus.smartscripts.fleet_dispatch_cell import (
    FLEET_OPS_SCHEMA_VERSION,
    FLEET_SKILL_IDS,
    FleetScriptSpec,
    _get_catalog,
    _seed_manifest_payload,  # noqa: F401
    build_fleet_manifest,
    get_fleet_catalog,
    get_fleet_spec,
    heal_fleet_scripts,
    materialize_fleet_scripts,
    materialize_fleet_skill,
)
from fractalpus.smartscripts.fleet_dispatch_cell import (
    audit_fleet_pack_reachability as _cell_audit_fleet_pack_reachability,
)
from fractalpus.smartscripts.fleet_dispatch_cell import (
    build_fleet_repair_callback as _cell_build_fleet_repair_callback,
)
from fractalpus.smartscripts.fleet_dispatch_cell import (
    dispatch_smartscript as _cell_dispatch_smartscript,
)
from fractalpus.smartscripts.fleet_dispatch_cell import (
    run_fleet_script as _cell_run_fleet_script,
)
from fractalpus.smartscripts.healer import (
    RepairStrategy,
    SelfHealingEngine,
)
from fractalpus.smartscripts.runtime import (
    SmartScriptExecutionReceipt,
    SmartScriptRuntime,
)
from fractalpus.smartscripts.unified_dispatcher import (
    UnifiedDispatchReceipt,
    UnifiedSmartScriptDispatcher,
)
from fractalpus.smartscripts_cells.dag_and_fleet_helpers import (
    _ISOLATED_PYTEST_RUNNER_CODE,  # noqa: F401
    _PRE_PR_MAX_TIMEOUT_S,  # noqa: F401
    _PRE_PR_MIN_TIMEOUT_S,  # noqa: F401
    _PYTEST_PYTHONPATH_RE,  # noqa: F401
    _PYTEST_SCAN_SKIP_DIRS,  # noqa: F401
    _SAFE_EPHEMERAL_CACHE_DIRS,  # noqa: F401
    _SAFE_EPHEMERAL_ROOT_FILES,  # noqa: F401
    _WINDOWS_VALID_EXEC_EXTS,  # noqa: F401
    _atomic_write_json,  # noqa: F401
    _atomic_write_text,  # noqa: F401
    _classify_worktree_dirty_entries,  # noqa: F401
    _compute_pre_pr_timeout_s,  # noqa: F401
    _consumer_configures_pytest_pythonpath,  # noqa: F401
    _extract_p0_count,  # noqa: F401
    _has_installed_pytest,  # noqa: F401
    _has_python_tests,  # noqa: F401
    _is_changed_test_file,  # noqa: F401
    _is_in_consumer_venv,  # noqa: F401
    _is_python_or_packaging_path,  # noqa: F401
    _is_safe_ephemeral_worktree_path,  # noqa: F401
    _is_valid_executable_file,  # noqa: F401
    _is_within_path,  # noqa: F401
    _norm_rel_test_path,  # noqa: F401
    _resolve_external_pytest_bin,  # noqa: F401
    _validate_repo_root,
)

__all__ = [
    "FLEET_OPS_SCHEMA_VERSION",
    "FLEET_SKILL_IDS",
    "FleetScriptSpec",
    "UnifiedDispatchReceipt",
    "UnifiedSmartScriptDispatcher",
    "audit_fleet_pack_reachability",
    "build_fleet_manifest",
    "build_fleet_repair_callback",
    "dispatch_smartscript",
    "get_fleet_callable_registry",
    "get_fleet_catalog",
    "get_fleet_spec",
    "heal_fleet_scripts",
    "materialize_fleet_scripts",
    "materialize_fleet_skill",
    "run_fleet_script",
]

# Back-compat lazy-init sentinel (catalog itself lives in fleet_dispatch_cell).
_CATALOG: dict[str, FleetScriptSpec] | None = None
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Facade wrappers forwarding monkeypatchable _run_cmd / _validate_repo_root
# ---------------------------------------------------------------------------


def _inspect_pr_ci_and_head(
    root: Path,
    pr_number: int,
    expected_head_sha: str = "",
    *,
    allow_merged: bool = False,
) -> tuple[dict[str, Any] | None, str, dict[str, Any]]:
    """Query PR state, headRefName, headRefOid, and statusCheckRollup; fail closed on drift."""
    return _cell_inspect_pr_ci_and_head(
        root,
        pr_number,
        expected_head_sha,
        allow_merged=allow_merged,
        run_cmd_fn=_run_cmd,
    )


def _check_pr_ci_and_head(
    root: Path,
    pr_number: int,
    expected_head_sha: str = "",
) -> tuple[dict[str, Any] | None, str]:
    """Query PR headRefOid and statusCheckRollup; fail closed on drift or non-green checks."""
    return _cell_check_pr_ci_and_head(
        root,
        pr_number,
        expected_head_sha,
        run_cmd_fn=_run_cmd,
    )


def _find_linked_worktrees_for_branch(root: Path, branch_name: str) -> list[Path]:
    """Return non-main linked worktree paths currently holding ``branch_name``."""
    return _cell_find_linked_worktrees_for_branch(root, branch_name, run_cmd_fn=_run_cmd)


def _remove_linked_worktrees_and_branch(
    root: Path,
    branch_name: str,
    linked_worktrees: Sequence[Path],
    *,
    expected_head_sha: str = "",
) -> tuple[list[str], list[str]]:
    """Safely remove clean, HEAD-verified linked worktrees holding ``branch_name``."""
    return _cell_remove_linked_worktrees_and_branch(
        root,
        branch_name,
        linked_worktrees,
        expected_head_sha=expected_head_sha,
        run_cmd_fn=_run_cmd,
    )


def _fleet_merge_validate_ci(
    *,
    repo_root: str,
    pr_number: int = 0,
    ci_status_file: str = "",
    expected_ci_status_sha256: str = "",
    expected_head_sha: str = "",
    dry_run: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    return _cell_fleet_merge_validate_ci(
        repo_root=repo_root,
        pr_number=pr_number,
        ci_status_file=ci_status_file,
        expected_ci_status_sha256=expected_ci_status_sha256,
        expected_head_sha=expected_head_sha,
        dry_run=dry_run,
        run_cmd_fn=_run_cmd,
        validate_repo_root_fn=_validate_repo_root,
        inspect_pr_ci_and_head_fn=_inspect_pr_ci_and_head,
        **extra,
    )


def _fleet_merge_squash_and_pull(
    *,
    repo_root: str,
    pr_number: int = 0,
    base_branch: str = "main",
    head_sha: str = "",
    expected_head_sha: str = "",
    skip_local_pull: bool = False,
    dry_run: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    return _cell_fleet_merge_squash_and_pull(
        repo_root=repo_root,
        pr_number=pr_number,
        base_branch=base_branch,
        head_sha=head_sha,
        expected_head_sha=expected_head_sha,
        skip_local_pull=skip_local_pull,
        dry_run=dry_run,
        run_cmd_fn=_run_cmd,
        validate_repo_root_fn=_validate_repo_root,
        inspect_pr_ci_and_head_fn=_inspect_pr_ci_and_head,
        find_linked_worktrees_fn=_find_linked_worktrees_for_branch,
        remove_linked_worktrees_fn=_remove_linked_worktrees_and_branch,
        **extra,
    )


def _fleet_merge_cleanup_and_retire(
    *,
    repo_root: str,
    worktree_path: str = "",
    lane_id: str = "",
    sub_issues: list[Any] | None = None,
    merged_sha: str = "",
    dry_run: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    return _cell_fleet_merge_cleanup_and_retire(
        repo_root=repo_root,
        worktree_path=worktree_path,
        lane_id=lane_id,
        sub_issues=sub_issues,
        merged_sha=merged_sha,
        dry_run=dry_run,
        run_cmd_fn=_run_cmd,
        validate_repo_root_fn=_validate_repo_root,
        **extra,
    )


def _fleet_ci_inspect_and_classify(
    *,
    repo_root: str,
    pr_number: int = 0,
    run_id: str = "",
    log_path: str = "",
    dry_run: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    return _cell_fleet_ci_inspect_and_classify(
        repo_root=repo_root,
        pr_number=pr_number,
        run_id=run_id,
        log_path=log_path,
        dry_run=dry_run,
        run_cmd_fn=_run_cmd,
        validate_repo_root_fn=_validate_repo_root,
        **extra,
    )


def _fleet_ci_unblock_action(
    *,
    repo_root: str,
    pr_number: int = 0,
    run_id: str = "",
    classification: str = "deterministic",
    root_cause_summary: str = "",
    tier: str = "S0",
    dry_run: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    return _cell_fleet_ci_unblock_action(
        repo_root=repo_root,
        pr_number=pr_number,
        run_id=run_id,
        classification=classification,
        root_cause_summary=root_cause_summary,
        tier=tier,
        dry_run=dry_run,
        run_cmd_fn=_run_cmd,
        validate_repo_root_fn=_validate_repo_root,
        **extra,
    )


def _fleet_seed_create_epic_tree(
    *,
    repo_root: str,
    epic_title: str = "",
    sub_issue_titles: list[Any] | None = None,
    labels: list[Any] | None = None,
    dry_run: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    return _cell_fleet_seed_create_epic_tree(
        repo_root=repo_root,
        epic_title=epic_title,
        sub_issue_titles=sub_issue_titles,
        labels=labels,
        dry_run=dry_run,
        run_cmd_fn=_run_cmd,
        validate_repo_root_fn=_validate_repo_root,
        **extra,
    )


def _fleet_seed_audit_board(
    *,
    repo_root: str,
    audit_json_path: str = "",
    dry_run: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    return _cell_fleet_seed_audit_board(
        repo_root=repo_root,
        audit_json_path=audit_json_path,
        dry_run=dry_run,
        run_cmd_fn=_run_cmd,
        validate_repo_root_fn=_validate_repo_root,
        **extra,
    )


def _fleet_retire_verify_done(
    *,
    repo_root: str,
    done_json_path: str = "",
    slot: str = "",
    conversation_id: str = "",
    dry_run: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    return _cell_fleet_retire_verify_done(
        repo_root=repo_root,
        done_json_path=done_json_path,
        slot=slot,
        conversation_id=conversation_id,
        dry_run=dry_run,
        validate_repo_root_fn=_validate_repo_root,
        **extra,
    )


def _fleet_retire_lane_and_prune(
    *,
    repo_root: str,
    lane_id: str = "",
    worktree_path: str = "",
    force: bool = False,
    dry_run: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    return _cell_fleet_retire_lane_and_prune(
        repo_root=repo_root,
        lane_id=lane_id,
        worktree_path=worktree_path,
        force=force,
        dry_run=dry_run,
        run_cmd_fn=_run_cmd,
        validate_repo_root_fn=_validate_repo_root,
        **extra,
    )


def _list_pre_pr_changed_files(root: Path, base_ref: str) -> list[str]:
    return _cell_list_pre_pr_changed_files(root, base_ref, run_cmd_fn=_run_cmd)


def _fleet_pre_pr_checks(
    *,
    repo_root: str,
    skip_pytest: bool = False,
    pytest_targets: list[Any] | None = None,
    base_ref: str = "origin/main",
    changed_only: bool = True,
    dry_run: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    return _cell_fleet_pre_pr_checks(
        repo_root=repo_root,
        skip_pytest=skip_pytest,
        pytest_targets=pytest_targets,
        base_ref=base_ref,
        changed_only=changed_only,
        dry_run=dry_run,
        run_cmd_fn=_run_cmd,
        validate_repo_root_fn=_validate_repo_root,
        **extra,
    )


def _fleet_shift_validate_handoff(
    *,
    repo_root: str,
    handoff_md_path: str = "SHIFT_HANDOFF.md",
    handoff_json_path: str = "SHIFT_HANDOFF.json",
    dry_run: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    return _cell_fleet_shift_validate_handoff(
        repo_root=repo_root,
        handoff_md_path=handoff_md_path,
        handoff_json_path=handoff_json_path,
        dry_run=dry_run,
        validate_repo_root_fn=_validate_repo_root,
        **extra,
    )


def _fleet_shift_rebind_and_retire(
    *,
    repo_root: str,
    old_shift_id: str = "",
    new_shift_id: str = "",
    dry_run: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    return _cell_fleet_shift_rebind_and_retire(
        repo_root=repo_root,
        old_shift_id=old_shift_id,
        new_shift_id=new_shift_id,
        dry_run=dry_run,
        run_cmd_fn=_run_cmd,
        validate_repo_root_fn=_validate_repo_root,
        has_active_shift_card_fn=_has_active_shift_card,
        **extra,
    )


def _fleet_worktree_forge(
    *,
    repo_root: str = "",
    branch: str = "",
    worktree_path: str = "",
    base: str = "origin/main",
    reason: str = "",
    junction_dirs: list[Any] | None = None,
    existing_branch: bool = False,
    dry_run: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    return _cell_fleet_worktree_forge(
        repo_root=repo_root,
        branch=branch,
        worktree_path=worktree_path,
        base=base,
        reason=reason,
        junction_dirs=junction_dirs,
        existing_branch=existing_branch,
        dry_run=dry_run,
        validate_repo_root_fn=_validate_repo_root,
        **extra,
    )


def _fleet_issue_and_link(
    *,
    repo_root: str,
    repo: str = "",
    title: str = "",
    body: str = "",
    labels: list[Any] | None = None,
    parent_epic: int | str | None = None,
    dry_run: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    return _cell_fleet_issue_and_link(
        repo_root=repo_root,
        repo=repo,
        title=title,
        body=body,
        labels=labels,
        parent_epic=parent_epic,
        dry_run=dry_run,
        run_cmd_fn=_run_cmd,
        validate_repo_root_fn=_validate_repo_root,
        **extra,
    )


def _fleet_worktree_and_bus_hygiene(
    repo_root: str = "",
    dry_run: bool = False,
    unpin_non_l0: bool = False,
    archive_done: bool = False,
    prune_worktrees: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    """Run ``fractalpus bus tidy`` plus safe git worktree audit/prune (``shell=False``)."""
    return _cell_fleet_worktree_and_bus_hygiene(
        repo_root=repo_root,
        dry_run=dry_run,
        unpin_non_l0=unpin_non_l0,
        archive_done=archive_done,
        prune_worktrees=prune_worktrees,
        run_cmd_fn=_run_cmd,
        validate_repo_root_fn=_validate_repo_root,
        **extra,
    )


def _fleet_roadmap_replenish(
    repo_root: str = "",
    repo: str = "",
    limit: int = 20,
    include_reopen_radar: bool = True,
    dry_run: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    """Check open issue runway via ``fractalpus board`` and ``reopen-radar`` (``shell=False``)."""
    return _cell_fleet_roadmap_replenish(
        repo_root=repo_root,
        repo=repo,
        limit=limit,
        include_reopen_radar=include_reopen_radar,
        dry_run=dry_run,
        run_cmd_fn=_run_cmd,
        validate_repo_root_fn=_validate_repo_root,
        **extra,
    )


def _fleet_live_dogfood_crucible(
    repo_root: str = "",
    dry_run: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    """Run the fast core live-verification smoke suite and emit a structured receipt."""
    return _cell_fleet_live_dogfood_crucible(
        repo_root=repo_root,
        dry_run=dry_run,
        run_cmd_fn=_run_cmd,
        validate_repo_root_fn=_validate_repo_root,
        **extra,
    )


def _fleet_release_verify_upgrade(
    repo_root: str = "",
    tag: str = "",
    repo: str = "",
    run_upgrade: bool = True,
    dry_run: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    """Verify GitHub Release tag/assets, run local-main upgrade, and verify zero RuntimeWarnings."""
    return _cell_fleet_release_verify_upgrade(
        repo_root=repo_root,
        tag=tag,
        repo=repo,
        run_upgrade=run_upgrade,
        dry_run=dry_run,
        run_cmd_fn=_run_cmd,
        validate_repo_root_fn=_validate_repo_root,
        **extra,
    )


def get_fleet_callable_registry() -> dict[str, Callable[..., Any]]:
    """Return the mapping of ``fleet.*`` callable names to implementations."""
    return {
        "fleet.merge.validate_ci": _fleet_merge_validate_ci,
        "fleet.merge.squash_and_pull": _fleet_merge_squash_and_pull,
        "fleet.merge.cleanup_and_retire": _fleet_merge_cleanup_and_retire,
        "fleet.ci.inspect_and_classify": _fleet_ci_inspect_and_classify,
        "fleet.ci.unblock_action": _fleet_ci_unblock_action,
        "fleet.seed.create_epic_tree": _fleet_seed_create_epic_tree,
        "fleet.seed.audit_board": _fleet_seed_audit_board,
        "fleet.retire.verify_done": _fleet_retire_verify_done,
        "fleet.retire.lane_and_prune": _fleet_retire_lane_and_prune,
        "fleet.pre_pr.run_checks": _fleet_pre_pr_checks,
        "fleet.shift.validate_handoff": _fleet_shift_validate_handoff,
        "fleet.shift.rebind_and_retire": _fleet_shift_rebind_and_retire,
        "fleet.worktree_forge": _fleet_worktree_forge,
        "fleet.issue_and_link": _fleet_issue_and_link,
        "fleet.worktree_and_bus_hygiene": _fleet_worktree_and_bus_hygiene,
        "fleet.roadmap_replenish": _fleet_roadmap_replenish,
        "fleet.live_dogfood_crucible": _fleet_live_dogfood_crucible,
        "fleet.release_verify_upgrade": _fleet_release_verify_upgrade,
    }


# ---------------------------------------------------------------------------
# Catalog, Materialization & Dispatch (delegated to fleet_dispatch_cell.py)
# ---------------------------------------------------------------------------


def build_fleet_repair_callback(
    flag_hints: dict[str, str] | None = None,
) -> RepairStrategy:
    """Return a deterministic 0-token ``RepairStrategy`` for drifted flags, timeouts, and retries."""
    return _cell_build_fleet_repair_callback(
        flag_hints,
        catalog_fn=_get_catalog,
    )


def run_fleet_script(
    skill_id: str,
    inputs: dict[str, Any] | None = None,
    *,
    store_dir: Path | str = ".ops/smartscripts",
    sandbox: Path | str | None = None,
    dry_run: bool = False,
    auto_heal: bool = False,
    flag_hints: dict[str, str] | None = None,
    version: int | None = None,
) -> SmartScriptExecutionReceipt:
    """Materialize (if needed) and execute a Fleet-Ops SmartScript via ``SmartScriptRuntime``."""
    return _cell_run_fleet_script(
        skill_id,
        inputs,
        store_dir=store_dir,
        sandbox=sandbox,
        dry_run=dry_run,
        auto_heal=auto_heal,
        flag_hints=flag_hints,
        version=version,
        callable_registry=get_fleet_callable_registry(),
        materialize_skill_fn=materialize_fleet_skill,
        repair_callback_fn=build_fleet_repair_callback,
        runtime_cls=SmartScriptRuntime,
        healer_cls=SelfHealingEngine,
    )


def dispatch_smartscript(
    pack_id: str,
    inputs: dict[str, Any] | None = None,
    *,
    store_dir: Path | str = ".ops/smartscripts",
    dry_run: bool = False,
    persist_receipt: bool = False,
) -> UnifiedDispatchReceipt:
    """Dispatch any compiled, declarative ``smartscript.v2``, or ``ops_pack`` skill via one contract."""
    return _cell_dispatch_smartscript(
        pack_id,
        inputs,
        store_dir=store_dir,
        dry_run=dry_run,
        persist_receipt=persist_receipt,
        dispatcher_cls=UnifiedSmartScriptDispatcher,
    )


def audit_fleet_pack_reachability(
    *,
    store_dir: Path | str = ".ops/smartscripts",
    receipt_log_path: Path | str | None = None,
) -> dict[str, Any]:
    """Audit active, runnable_dormant, broken, and quarantined SmartScript packs."""
    return _cell_audit_fleet_pack_reachability(
        store_dir=store_dir,
        receipt_log_path=receipt_log_path,
        dispatcher_cls=UnifiedSmartScriptDispatcher,
    )
