"""Fleet-Ops SmartScripts: deterministic, SHA-256-sealed, $0-token workflows.

Pure Python 3.10+ stdlib implementation providing:
- ``FLEET_SKILL_IDS``: canonical fleet catalog.
- ``FleetScriptSpec``: frozen specification for each fleet SmartScript.
- ``get_fleet_catalog``, ``get_fleet_spec``, ``build_fleet_manifest``,
  ``materialize_fleet_skill``, ``materialize_fleet_scripts``.
- ``get_fleet_callable_registry``: ``fleet.*`` python_callable implementations
  with strict ``dry_run=True`` safety, ``shell=False`` subprocesses, and
  fail-closed ``repo_root`` validation.
- ``build_fleet_repair_callback``: deterministic 0-token repair strategy.
- ``run_fleet_script``: end-to-end guarded execution via ``SmartScriptRuntime``.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import logging
import math
import os
import re
import shutil
import site
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

from fractalpus.quorum_policy import FreshnessGate, FreshnessStatus
from fractalpus.smartscripts._primitives import InputParamSpec, SkillCondition, _utc_now_iso
from fractalpus.smartscripts.compiler import (
    DEFAULT_FRACTALPUS_VERSION_COMPAT,
    SmartScriptManifest,
    SmartScriptStep,
    _sha256_hex,
    generate_script_source,
    refresh_capability_index,
)
from fractalpus.smartscripts.healer import (
    RepairProposal,
    RepairStrategy,
    SelfHealingEngine,
    StepFailureContext,
    _health_lock,
    _health_snapshot,
    _read_state_file,
    propose_deterministic_repair,
    sync_health_record_fields,
)
from fractalpus.smartscripts.pack_loader import load_declarative_packs_in_category
from fractalpus.smartscripts.runtime import (
    SmartScriptExecutionReceipt,
    SmartScriptRuntime,
    SmartScriptStore,
)
from fractalpus.smartscripts.unified_dispatcher import (
    UnifiedDispatchReceipt,
    UnifiedSmartScriptDispatcher,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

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

FLEET_OPS_SCHEMA_VERSION: str = "2.1"

logger = logging.getLogger(__name__)

FLEET_SKILL_IDS: tuple[str, ...] = (
    "merge-closeout",
    "ci-unblock",
    "seed-epic-tree",
    "retire-and-prune",
    "pre-pr-verify",
    "shift-rotate",
    "worktree-forge",
    "issue-and-link",
    "worktree-and-bus-hygiene",
    "roadmap-replenish",
    "live-dogfood-crucible",
    "release-verify-upgrade",
)


@dataclass(frozen=True)
class FleetScriptSpec:
    """Frozen specification for a compiled Fleet-Ops SmartScript."""

    skill_id: str
    workflow_name: str
    description: str
    category: str
    mutating: bool
    input_schema: tuple[InputParamSpec, ...]
    preconditions: tuple[SkillCondition, ...]
    steps: tuple[SmartScriptStep, ...]
    postconditions: tuple[SkillCondition, ...]
    default_flag_hints: dict[str, str] = field(default_factory=dict)

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "workflow_name": self.workflow_name,
            "description": self.description,
            "category": self.category,
            "mutating": self.mutating,
            "input_schema": [s.to_dict() for s in self.input_schema],
            "preconditions": [c.to_dict() for c in self.preconditions],
            "step_count": len(self.steps),
            "postconditions": [c.to_dict() for c in self.postconditions],
            "default_flag_hints": dict(self.default_flag_hints),
        }


# ---------------------------------------------------------------------------
# Atomic file helpers & fail-closed repo/subprocess utilities
# ---------------------------------------------------------------------------


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _validate_repo_root(repo_root: Any) -> tuple[Path | None, dict[str, Any] | None]:
    if not isinstance(repo_root, str) or not repo_root.strip():
        return None, {
            "exit_code": 1,
            "error": "repo_root must be a non-empty string",
        }
    root = Path(repo_root)
    if not root.exists() or not root.is_dir():
        return None, {
            "exit_code": 1,
            "error": f"repo_root does not exist or is not a directory: {repo_root}",
        }
    return root, None


def _run_cmd(
    argv: list[str],
    *,
    cwd: Path,
    timeout_s: float = 60.0,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    if not argv or not all(isinstance(arg, str) and arg for arg in argv):
        return 1, "", "command argv must be a non-empty list of non-empty strings"
    if not isinstance(timeout_s, (int, float)) or isinstance(timeout_s, bool) or not math.isfinite(timeout_s) or timeout_s <= 0:
        return 1, "", f"timeout_s must be a positive finite number, got {timeout_s!r}"
    try:
        run_kwargs: dict[str, Any] = {
            "cwd": str(cwd),
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "shell": False,
            "timeout": timeout_s,
        }
        if env is not None:
            run_kwargs["env"] = dict(env)
        elif any("anti_theater_guard.py" in str(a) for a in argv):
            run_kwargs["env"] = {**os.environ, "PYTHONPATH": ""}
        existing_flags = int(run_kwargs.pop("creationflags", 0) or 0)
        proc = subprocess.run(argv, **run_kwargs, **windows_silent_subprocess_kwargs(existing_flags))
        return int(proc.returncode), proc.stdout, proc.stderr
    except FileNotFoundError as exc:
        return 127, "", f"command not found: {exc}"
    except subprocess.TimeoutExpired as exc:
        return 124, "", f"command timed out after {timeout_s}s: {exc}"
    except OSError as exc:
        return 1, "", f"os error: {exc}"


# ---------------------------------------------------------------------------
# Fleet callable implementations (all shell=False, dry_run-safe, fail-closed)
# ---------------------------------------------------------------------------


_ALLOWED_CI_CONCLUSIONS = frozenset({"SUCCESS", "SKIPPED", "NEUTRAL"})
_ALREADY_MERGED_OR_WORKTREE_MARKERS: tuple[str, ...] = (
    "already merged",
    "was already merged",
    "cannot delete branch",
    "used by worktree",
    "checked out at",
)


def _inspect_pr_ci_and_head(
    root: Path,
    pr_number: int,
    expected_head_sha: str = "",
    *,
    allow_merged: bool = False,
) -> tuple[dict[str, Any] | None, str, dict[str, Any]]:
    """Query PR state, headRefName, headRefOid, and statusCheckRollup; fail closed on drift."""
    rc, out, err_txt = _run_cmd(
        [
            "gh",
            "pr",
            "view",
            str(pr_number),
            "--json",
            "state,headRefName,headRefOid,statusCheckRollup",
        ],
        cwd=root,
    )
    if rc != 0 or not out.strip():
        return (
            {
                "exit_code": rc or 1,
                "ci_green": False,
                "pr_number": pr_number,
                "error": err_txt or out or "unable to query PR headRefOid and statusCheckRollup",
                "dry_run": False,
            },
            "",
            {},
        )
    try:
        payload = json.loads(out)
    except json.JSONDecodeError as exc:
        return (
            {
                "exit_code": 1,
                "ci_green": False,
                "pr_number": pr_number,
                "error": f"invalid JSON from gh pr view: {exc}",
                "dry_run": False,
            },
            "",
            {},
        )
    if not isinstance(payload, dict):
        return (
            {
                "exit_code": 1,
                "ci_green": False,
                "pr_number": pr_number,
                "error": "unexpected non-object payload from gh pr view",
                "dry_run": False,
            },
            "",
            {},
        )

    pr_state = str(payload.get("state") or "").strip().upper()
    head_ref_name = str(payload.get("headRefName") or "").strip()
    head_ref_oid = str(payload.get("headRefOid") or "").strip()
    meta: dict[str, Any] = {
        "state": pr_state,
        "head_ref_name": head_ref_name,
        "already_merged": pr_state == "MERGED",
    }

    if not head_ref_oid:
        return (
            {
                "exit_code": 1,
                "ci_green": False,
                "pr_number": pr_number,
                "error": "missing headRefOid in gh pr view response",
                "dry_run": False,
            },
            "",
            meta,
        )

    expected = expected_head_sha.strip()
    if expected and head_ref_oid.lower() != expected.lower():
        return (
            {
                "exit_code": 1,
                "ci_green": False,
                "pr_number": pr_number,
                "error": f"headRefOid_mismatch: expected {expected}, got {head_ref_oid}",
                "dry_run": False,
            },
            "",
            meta,
        )

    if allow_merged and pr_state == "MERGED":
        return None, head_ref_oid, meta

    rollup = payload.get("statusCheckRollup")
    if not isinstance(rollup, list):
        return (
            {
                "exit_code": 1,
                "ci_green": False,
                "pr_number": pr_number,
                "error": "missing or invalid statusCheckRollup in gh pr view response",
                "dry_run": False,
            },
            "",
            meta,
        )

    for entry in rollup:
        if not isinstance(entry, dict):
            return (
                {
                    "exit_code": 1,
                    "ci_green": False,
                    "pr_number": pr_number,
                    "error": "invalid statusCheckRollup entry (expected dict)",
                    "dry_run": False,
                },
                "",
                meta,
            )
        status = str(entry.get("status") or "").strip().upper()
        conclusion = str(entry.get("conclusion") or "").strip().upper()
        name = str(entry.get("name") or entry.get("context") or "unknown")
        if status != "COMPLETED" or conclusion not in _ALLOWED_CI_CONCLUSIONS:
            return (
                {
                    "exit_code": 1,
                    "ci_green": False,
                    "pr_number": pr_number,
                    "error": (
                        f"stale_or_failing_ci_check: {name} "
                        f"status={status or 'MISSING'} conclusion={conclusion or 'MISSING'}"
                    ),
                    "dry_run": False,
                },
                "",
                meta,
            )

    return None, head_ref_oid, meta


def _check_pr_ci_and_head(
    root: Path,
    pr_number: int,
    expected_head_sha: str = "",
) -> tuple[dict[str, Any] | None, str]:
    """Query PR headRefOid and statusCheckRollup; fail closed on drift or non-green checks."""
    err_res, head_ref_oid, _ = _inspect_pr_ci_and_head(
        root, pr_number, expected_head_sha, allow_merged=False
    )
    return err_res, head_ref_oid


def _find_linked_worktrees_for_branch(root: Path, branch_name: str) -> list[Path]:
    """Return non-main linked worktree paths currently holding ``branch_name``."""
    branch = branch_name.strip()
    if not branch:
        return []
    rc, out, _ = _run_cmd(["git", "worktree", "list", "--porcelain"], cwd=root)
    if rc != 0 or not out.strip():
        return []
    from fractalpus.autopilot.merge_train_v2 import match_worktree_for_branch

    return match_worktree_for_branch(out, branch, repo_root=root)


def _remove_linked_worktrees_and_branch(
    root: Path,
    branch_name: str,
    linked_worktrees: Sequence[Path],
    *,
    expected_head_sha: str = "",
) -> tuple[list[str], list[str]]:
    """Safely remove clean, HEAD-verified linked worktrees holding ``branch_name``,
    then delete the local branch only when zero warnings occurred.

    Never invokes ``git worktree remove --force``.
    """
    cleaned: list[str] = []
    warnings: list[str] = []
    expected = expected_head_sha.strip().lower()
    for wt_path in linked_worktrees:
        if not expected:
            warnings.append(
                f"worktree_unverified_head({wt_path}): missing expected/PR head SHA; preserving worktree"
            )
            continue

        rc_head, out_head, err_head = _run_cmd(
            ["git", "-C", str(wt_path), "rev-parse", "HEAD"],
            cwd=root,
        )
        actual_head = out_head.strip().lower()
        if rc_head != 0 or not actual_head:
            warnings.append(
                f"worktree_head_check_failed({wt_path}): {err_head or out_head or 'unable to read HEAD'}"
            )
            continue
        if not (
            actual_head == expected
            or actual_head.startswith(expected)
            or expected.startswith(actual_head)
        ):
            warnings.append(
                f"worktree_head_mismatch({wt_path}): expected {expected_head_sha.strip()}, got {out_head.strip()}"
            )
            continue

        rc_st, out_st, err_st = _run_cmd(
            ["git", "-C", str(wt_path), "status", "--porcelain"],
            cwd=root,
        )
        if rc_st != 0:
            warnings.append(
                f"worktree_status_check_failed({wt_path}): {err_st or out_st or 'status failed'}"
            )
            continue
        if out_st.strip():
            warnings.append(
                f"worktree_dirty_preserved({wt_path}): uncommitted or untracked changes present"
            )
            continue

        rc_rm, out_rm, err_rm = _run_cmd(["git", "worktree", "remove", str(wt_path)], cwd=root)
        if rc_rm == 0:
            cleaned.append(str(wt_path))
        else:
            warnings.append(f"worktree_remove({wt_path}): {err_rm or out_rm}")

    branch = branch_name.strip()
    if branch and not warnings:
        rc_br, out_br, err_br = _run_cmd(["git", "branch", "-d", branch], cwd=root)
        if rc_br != 0 and "not found" not in (err_br or out_br).lower():
            warnings.append(f"branch_delete({branch}): {err_br or out_br}")
    return cleaned, warnings


def _fleet_merge_validate_ci(
    *,
    repo_root: str,
    pr_number: int = 0,
    ci_status_file: str = "",
    expected_ci_status_sha256: str = "",
    expected_head_sha: str = "",
    dry_run: bool = False,
    **_: Any,
) -> dict[str, Any]:
    root, err = _validate_repo_root(repo_root)
    if err:
        return err
    assert root is not None

    if ci_status_file:
        status_path = Path(ci_status_file)
        if not status_path.is_absolute():
            status_path = root / status_path
        if not status_path.is_file():
            return {"exit_code": 1, "error": f"ci_status_file not found: {status_path}"}
        if expected_ci_status_sha256.strip():
            freshness = FreshnessGate.check(status_path, expected_ci_status_sha256)
            if freshness.status != FreshnessStatus.FRESH:
                return {
                    "exit_code": 1,
                    "ci_green": False,
                    "pr_number": pr_number,
                    "error": (
                        f"ci_status_file freshness check failed: {freshness.status.value} "
                        f"(expected={freshness.expected_hash}, actual={freshness.actual_hash})"
                    ),
                    "dry_run": bool(dry_run),
                }
        try:
            data = json.loads(status_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            return {
                "exit_code": 1,
                "ci_green": False,
                "pr_number": pr_number,
                "error": f"invalid ci_status_file {status_path}: {exc}",
                "dry_run": bool(dry_run),
            }
        if not isinstance(data, dict):
            return {
                "exit_code": 1,
                "ci_green": False,
                "pr_number": pr_number,
                "error": f"invalid ci_status_file {status_path}: expected JSON object, got {type(data).__name__}",
                "dry_run": bool(dry_run),
            }
        raw_ci = data.get("ci_green")
        if not isinstance(raw_ci, bool):
            return {
                "exit_code": 1,
                "ci_green": False,
                "pr_number": pr_number,
                "error": f"invalid 'ci_green' in {status_path}: must be bool, got {type(raw_ci).__name__}",
                "dry_run": bool(dry_run),
            }
        ci_green = raw_ci
        return {
            "exit_code": 0 if ci_green else 1,
            "ci_green": ci_green,
            "pr_number": pr_number,
            "dry_run": bool(dry_run),
            "planned_actions": [
                f"gh pr view {pr_number} --json state,headRefName,headRefOid,statusCheckRollup"
            ]
            if dry_run
            else [],
        }

    if dry_run:
        return {
            "exit_code": 0,
            "ci_green": True,
            "pr_number": pr_number,
            "dry_run": True,
            "planned_actions": [
                f"gh pr view {pr_number} --json state,headRefName,headRefOid,statusCheckRollup"
            ],
        }

    err_res, head_ref_oid, pr_meta = _inspect_pr_ci_and_head(
        root, pr_number, expected_head_sha, allow_merged=True
    )
    if err_res is not None:
        return err_res
    return {
        "exit_code": 0,
        "ci_green": True,
        "pr_number": pr_number,
        "head_ref_oid": head_ref_oid,
        "head_ref_name": pr_meta.get("head_ref_name", ""),
        "already_merged": bool(pr_meta.get("already_merged", False)),
        "dry_run": False,
    }


def _fleet_merge_squash_and_pull(
    *,
    repo_root: str,
    pr_number: int = 0,
    base_branch: str = "main",
    head_sha: str = "",
    expected_head_sha: str = "",
    skip_local_pull: bool = False,
    dry_run: bool = False,
    **_: Any,
) -> dict[str, Any]:
    root, err = _validate_repo_root(repo_root)
    if err:
        return err
    assert root is not None

    planned = [f"gh pr merge {pr_number} --squash"]
    if not skip_local_pull:
        planned.extend(
            [
                f"git checkout {base_branch}",
                f"git pull --ff-only origin {base_branch}",
            ]
        )
    if dry_run:
        dry_res: dict[str, Any] = {
            "exit_code": 0,
            "merged_sha": "dry-run-sha",
            "merge_commit_sha": "dry-run-sha",
            "pr_number": pr_number,
            "dry_run": True,
            "planned_actions": planned,
        }
        if skip_local_pull:
            dry_res["local_pull_skipped"] = True
            dry_res["local_pull_skipped_reason"] = "skip_local_pull_requested"
        return dry_res

    # For real PR merges (pr_number > 0), expected_head_sha is the PR's headRefOid
    # (verified strictly by _inspect_pr_ci_and_head below and on linked worktrees),
    # not the local repo_root checkout HEAD (typically `main`).
    expected = expected_head_sha.strip()
    if expected and pr_number <= 0:
        rc_local, out_local, err_local = _run_cmd(["git", "rev-parse", "HEAD"], cwd=root)
        if rc_local != 0 or not out_local.strip():
            return {
                "exit_code": rc_local or 1,
                "error": err_local or out_local or "unable to determine local HEAD SHA",
                "dry_run": False,
            }
        actual_head = out_local.strip()
        expected_lower = expected.lower()
        actual_lower = actual_head.lower()
        if not (
            actual_lower == expected_lower
            or actual_lower.startswith(expected_lower)
            or expected_lower.startswith(actual_lower)
        ):
            return {
                "exit_code": 1,
                "error": f"head_sha_mismatch: expected {expected}, got {actual_head}",
                "dry_run": False,
            }

    err_res, pr_head_oid, pr_meta = _inspect_pr_ci_and_head(
        root, pr_number, expected_head_sha, allow_merged=True
    )
    if err_res is not None:
        return err_res

    head_ref_name = str(pr_meta.get("head_ref_name") or "").strip()
    already_merged = bool(pr_meta.get("already_merged", False))
    expected_wt_sha = expected_head_sha.strip() or head_sha.strip() or pr_head_oid
    resolved_head_sha = head_sha.strip() or pr_head_oid
    linked_worktrees = _find_linked_worktrees_for_branch(root, head_ref_name) if head_ref_name else []
    cleaned_worktrees: list[str] = []
    cleanup_warnings: list[str] = []

    if already_merged:
        if linked_worktrees or head_ref_name:
            cleaned_worktrees, cleanup_warnings = _remove_linked_worktrees_and_branch(
                root,
                head_ref_name,
                linked_worktrees,
                expected_head_sha=expected_wt_sha,
            )
    else:
        if linked_worktrees:
            # Remove linked worktrees BEFORE branch deletion and omit `--delete-branch`
            # on `gh pr merge` so gh never fails post-merge on a locked worktree branch.
            merge_cmd = [
                "gh",
                "pr",
                "merge",
                str(pr_number),
                "--squash",
                "--match-head-commit",
                resolved_head_sha,
            ]
        else:
            merge_cmd = [
                "gh",
                "pr",
                "merge",
                str(pr_number),
                "--squash",
                "--delete-branch",
                "--match-head-commit",
                resolved_head_sha,
            ]
        rc, out, err_txt = _run_cmd(merge_cmd, cwd=root)
        if rc != 0:
            combined = f"{err_txt}\n{out}".lower()
            if any(marker in combined for marker in _ALREADY_MERGED_OR_WORKTREE_MARKERS):
                # Confirm the PR is genuinely MERGED on GitHub before treating local cleanup as non-fatal.
                rc_v, out_v, _ = _run_cmd(
                    ["gh", "pr", "view", str(pr_number), "--json", "state,headRefName,headRefOid"],
                    cwd=root,
                )
                confirmed_merged = False
                if rc_v == 0 and out_v.strip():
                    try:
                        vdata = json.loads(out_v)
                        if isinstance(vdata, dict):
                            confirmed_merged = str(vdata.get("state") or "").strip().upper() == "MERGED"
                            v_head_oid = str(vdata.get("headRefOid") or "").strip()
                            if not head_ref_name:
                                head_ref_name = str(vdata.get("headRefName") or "").strip()
                            if not expected_wt_sha:
                                expected_wt_sha = v_head_oid
                            recovery_expected_sha = expected or resolved_head_sha
                            if confirmed_merged and recovery_expected_sha:
                                if not v_head_oid:
                                    return {
                                        "exit_code": 1,
                                        "error": "missing headRefOid in gh pr view response during merge recovery",
                                        "dry_run": False,
                                    }
                                if v_head_oid.lower() != recovery_expected_sha.lower():
                                    return {
                                        "exit_code": 1,
                                        "error": f"headRefOid_mismatch: expected {recovery_expected_sha}, got {v_head_oid}",
                                        "dry_run": False,
                                    }
                    except json.JSONDecodeError:
                        confirmed_merged = False
                if confirmed_merged:
                    already_merged = True
                    linked_worktrees = (
                        _find_linked_worktrees_for_branch(root, head_ref_name)
                        if head_ref_name
                        else []
                    )
                    cleaned_worktrees, post_warnings = _remove_linked_worktrees_and_branch(
                        root,
                        head_ref_name,
                        linked_worktrees,
                        expected_head_sha=expected_wt_sha,
                    )
                    cleanup_warnings.append(
                        f"post_merge_cleanup_warning: {(err_txt or out).strip()}"
                    )
                    cleanup_warnings.extend(post_warnings)
                else:
                    return {"exit_code": rc, "error": err_txt or out, "dry_run": False}
            else:
                return {"exit_code": rc, "error": err_txt or out, "dry_run": False}
        elif linked_worktrees:
            cleaned_worktrees, cleanup_warnings = _remove_linked_worktrees_and_branch(
                root,
                head_ref_name,
                linked_worktrees,
                expected_head_sha=resolved_head_sha or expected_wt_sha,
            )

    local_pull_skipped_reason: str | None = None
    if skip_local_pull:
        local_pull_skipped_reason = "skip_local_pull_requested"
    else:
        rc_st, st_out, _err_st = _run_cmd(["git", "status", "--porcelain"], cwd=root)
        if rc_st == 0 and st_out.strip():
            local_pull_skipped_reason = "dirty_worktree"
        else:
            rc_br, br_out, _err_br = _run_cmd(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=root
            )
            cur_branch = br_out.strip()
            if rc_br == 0 and cur_branch and cur_branch != base_branch:
                local_pull_skipped_reason = f"non_main_branch:{cur_branch}"

    if local_pull_skipped_reason is not None:
        merged_sha = resolved_head_sha or expected_head_sha.strip() or head_sha.strip()
        if not merged_sha:
            rc_sha, sha_out, _err_sha = _run_cmd(["git", "rev-parse", "HEAD"], cwd=root)
            if rc_sha == 0 and sha_out.strip():
                merged_sha = sha_out.strip()
        result_payload: dict[str, Any] = {
            "exit_code": 0,
            "merged_sha": merged_sha,
            "merge_commit_sha": merged_sha,
            "pr_number": pr_number,
            "already_merged": already_merged,
            "dry_run": False,
            "local_pull_skipped": True,
            "local_pull_skipped_reason": local_pull_skipped_reason,
        }
        if cleaned_worktrees:
            result_payload["cleaned_worktrees"] = cleaned_worktrees
        if cleanup_warnings:
            result_payload["partial_cleanup_warning"] = "; ".join(cleanup_warnings)
        return result_payload

    rc_co, out_co, err_co = _run_cmd(["git", "checkout", base_branch], cwd=root)
    if rc_co != 0:
        return {"exit_code": rc_co, "error": err_co or out_co, "dry_run": False}

    rc_pull, out_pull, err_pull = _run_cmd(
        ["git", "pull", "--ff-only", "origin", base_branch], cwd=root
    )
    if rc_pull != 0:
        return {"exit_code": rc_pull, "error": err_pull or out_pull, "dry_run": False}

    rc_sha, sha_out, err_sha = _run_cmd(["git", "rev-parse", "HEAD"], cwd=root)
    if rc_sha != 0 or not sha_out.strip():
        return {"exit_code": rc_sha or 1, "error": err_sha or "failed to resolve HEAD SHA", "dry_run": False}
    merged_sha = sha_out.strip()
    result_payload: dict[str, Any] = {
        "exit_code": 0,
        "merged_sha": merged_sha,
        "merge_commit_sha": merged_sha,
        "pr_number": pr_number,
        "already_merged": already_merged,
        "dry_run": False,
    }
    if cleaned_worktrees:
        result_payload["cleaned_worktrees"] = cleaned_worktrees
    if cleanup_warnings:
        result_payload["partial_cleanup_warning"] = "; ".join(cleanup_warnings)
    return result_payload


def _fleet_merge_cleanup_and_retire(
    *,
    repo_root: str,
    worktree_path: str = "",
    lane_id: str = "",
    sub_issues: list[Any] | None = None,
    merged_sha: str = "",
    dry_run: bool = False,
    **_: Any,
) -> dict[str, Any]:
    root, err = _validate_repo_root(repo_root)
    if err:
        return err
    assert root is not None

    issues = list(sub_issues or [])
    planned = [f"comment merged SHA {merged_sha} on issue #{i}" for i in issues]
    if worktree_path:
        planned.append(f"git worktree remove {worktree_path}")
    if lane_id:
        planned.append(
            f"fractalpus bus retire --conversation-id {lane_id} --archive --no-recursive --no-reap-orphans"
        )

    if dry_run:
        return {
            "exit_code": 0,
            "retired_lane": lane_id,
            "cleaned_worktree": worktree_path,
            "dry_run": True,
            "planned_actions": planned,
        }

    commented_issues: list[Any] = []
    for issue in issues:
        rc, out, err_txt = _run_cmd(
            ["gh", "issue", "comment", str(issue), "--body", f"Merged in {merged_sha}"],
            cwd=root,
        )
        if rc != 0:
            return {
                "exit_code": rc,
                "error": err_txt or out,
                "commented_issues": commented_issues,
                "failed_issue": issue,
                "dry_run": False,
            }
        commented_issues.append(issue)
    if worktree_path:
        wt_p = Path(worktree_path)
        if not wt_p.is_absolute():
            wt_p = root / wt_p
        if wt_p.exists():
            rc, out, err_txt = _run_cmd(["git", "worktree", "remove", worktree_path], cwd=root)
            if rc != 0:
                return {"exit_code": rc, "error": err_txt or out, "dry_run": False}
    if lane_id:
        clean_lane = str(lane_id).strip()
        if clean_lane.startswith("--conversation-id"):
            clean_lane = clean_lane[len("--conversation-id") :].strip()
        rc, out, err_txt = _run_cmd(
            [
                sys.executable,
                "-m",
                "fractalpus",
                "bus",
                "retire",
                "--conversation-id",
                clean_lane,
                "--archive",
                "--no-recursive",
                "--no-reap-orphans",
            ],
            cwd=root,
        )
        if rc != 0:
            return {"exit_code": rc, "error": err_txt or out, "dry_run": False}

    return {
        "exit_code": 0,
        "retired_lane": lane_id,
        "cleaned_worktree": worktree_path,
        "dry_run": False,
    }


def _fleet_ci_inspect_and_classify(
    *,
    repo_root: str,
    run_id: str = "",
    log_path: str = "",
    dry_run: bool = False,
    **_: Any,
) -> dict[str, Any]:
    root, err = _validate_repo_root(repo_root)
    if err:
        return err
    assert root is not None

    log_text = ""
    if log_path:
        lp = Path(log_path)
        if not lp.is_absolute():
            lp = root / lp
        if not lp.is_file():
            return {"exit_code": 1, "error": f"log_path not found: {lp}"}
        log_text = lp.read_text(encoding="utf-8", errors="replace")
    elif not dry_run and run_id:
        rc, out, err_txt = _run_cmd(["gh", "run", "view", str(run_id), "--log-failed"], cwd=root)
        if rc != 0:
            return {"exit_code": rc, "error": err_txt or out, "dry_run": False}
        log_text = out

    lower = log_text.lower()
    flaky_markers = ("timeout", "timed out", "rate limit", "econnreset", "connection reset", "temporarily unavailable")
    is_flaky = any(m in lower for m in flaky_markers)
    classification = "flaky" if is_flaky else "deterministic"

    return {
        "exit_code": 0,
        "run_id": run_id,
        "classification": classification,
        "recommended_action": "gh run rerun --failed" if is_flaky else "fix_code_and_push",
        "dry_run": bool(dry_run),
        "planned_actions": [f"gh run view {run_id} --log-failed"] if dry_run else [],
    }


def _fleet_ci_unblock_action(
    *,
    repo_root: str,
    run_id: str = "",
    classification: str = "deterministic",
    dry_run: bool = False,
    **_: Any,
) -> dict[str, Any]:
    root, err = _validate_repo_root(repo_root)
    if err:
        return err
    assert root is not None

    planned = [f"gh run rerun {run_id} --failed"] if classification == "flaky" else [f"emit unblock receipt for {run_id}"]
    if dry_run:
        return {
            "exit_code": 0,
            "run_id": run_id,
            "classification": classification,
            "action_taken": "planned_only",
            "dry_run": True,
            "planned_actions": planned,
        }

    if classification == "flaky" and run_id:
        rc, out, err_txt = _run_cmd(["gh", "run", "rerun", str(run_id), "--failed"], cwd=root)
        if rc != 0:
            return {"exit_code": rc, "error": err_txt or out, "dry_run": False}
        return {
            "exit_code": 0,
            "run_id": run_id,
            "classification": classification,
            "action_taken": "rerun_triggered",
            "dry_run": False,
        }

    return {
        "exit_code": 0,
        "run_id": run_id,
        "classification": classification,
        "action_taken": "deterministic_report_emitted",
        "dry_run": False,
    }


def _fleet_seed_create_epic_tree(
    *,
    repo_root: str,
    epic_title: str = "",
    sub_issue_titles: list[Any] | None = None,
    labels: list[Any] | None = None,
    dry_run: bool = False,
    **_: Any,
) -> dict[str, Any]:
    root, err = _validate_repo_root(repo_root)
    if err:
        return err
    assert root is not None

    subs = [str(s) for s in (sub_issue_titles or [])]
    lbls = [str(lbl) for lbl in (labels or [])]
    planned = [f"create epic: {epic_title} labels={lbls}"] + [f"create sub-issue: {s}" for s in subs]

    if dry_run:
        return {
            "exit_code": 0,
            "epic_title": epic_title,
            "sub_issue_count": len(subs),
            "dry_run": True,
            "planned_actions": planned,
        }

    # Live execution via gh issue create (fail-closed if gh fails)
    cmd = ["gh", "issue", "create", "--title", epic_title, "--body", f"Epic: {epic_title}"]
    for lbl in lbls:
        cmd.extend(["--label", lbl])
    rc, out, err_txt = _run_cmd(cmd, cwd=root)
    if rc != 0:
        return {"exit_code": rc, "error": err_txt or out, "dry_run": False}

    epic_url = out.strip()
    epic_ref = epic_url.rstrip("/").split("/")[-1] or epic_url
    created_subs: list[str] = []
    for sub_title in subs:
        rc_sub, out_sub, err_sub = _run_cmd(
            ["gh", "issue", "create", "--title", str(sub_title), "--body", f"Sub-issue of {epic_url}"],
            cwd=root,
        )
        if rc_sub != 0:
            return {
                "exit_code": rc_sub,
                "error": err_sub or out_sub,
                "epic_title": epic_title,
                "epic_url": epic_url,
                "sub_issue_count": len(created_subs),
                "created_sub_issues": created_subs,
                "dry_run": False,
            }
        sub_url = out_sub.strip()
        sub_ref = sub_url.rstrip("/").split("/")[-1] or sub_url
        rc_link, out_link, err_link = _run_cmd(
            [
                sys.executable,
                "-m",
                "fractalpus",
                "board",
                "link",
                "--epic",
                epic_ref,
                "--issue",
                sub_ref,
            ],
            cwd=root,
        )
        if rc_link != 0:
            return {
                "exit_code": rc_link,
                "error": err_link or out_link,
                "epic_title": epic_title,
                "epic_url": epic_url,
                "sub_issue_count": len(created_subs),
                "created_sub_issues": created_subs,
                "dry_run": False,
            }
        created_subs.append(sub_url)

    return {
        "exit_code": 0,
        "epic_title": epic_title,
        "epic_url": epic_url,
        "sub_issue_count": len(created_subs),
        "created_sub_issues": created_subs,
        "dry_run": False,
    }


def _extract_p0_count(data: Any) -> tuple[int | None, str | None]:
    if not isinstance(data, dict):
        return None, "audit JSON missing required 'p0_count' or 'summary.by_severity.P0' field"
    summary = data.get("summary")
    by_severity = summary.get("by_severity") if isinstance(summary, dict) else None
    count = None
    for source, key, field_name in (
        (data, "p0_count", "p0_count"),
        (by_severity, "P0", "summary.by_severity.P0"),
    ):
        if not isinstance(source, dict) or key not in source:
            continue
        raw = source[key]
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
            return None, f"invalid '{field_name}' (must be a non-negative integer)"
        if count is not None and raw != count:
            return None, "conflicting audit counts for 'p0_count' and 'summary.by_severity.P0'"
        count = raw
    if count is None:
        return None, "audit JSON missing required 'p0_count' or 'summary.by_severity.P0' field"
    return count, None


def _fleet_seed_audit_board(
    *,
    repo_root: str,
    audit_json_path: str = "",
    dry_run: bool = False,
    **_: Any,
) -> dict[str, Any]:
    root, err = _validate_repo_root(repo_root)
    if err:
        return err
    assert root is not None

    if audit_json_path:
        ap = Path(audit_json_path)
        if not ap.is_absolute():
            ap = root / ap
        if not ap.is_file():
            return {"exit_code": 1, "error": f"audit_json_path not found: {ap}"}
        try:
            data = json.loads(ap.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            return {"exit_code": 1, "error": f"invalid audit JSON: {exc}"}
        p0_count, p0_err = _extract_p0_count(data)
        if p0_err is not None or p0_count is None:
            return {"exit_code": 1, "error": p0_err or "invalid p0_count"}
        return {
            "exit_code": 0 if p0_count == 0 else 1,
            "p0_count": p0_count,
            "dry_run": bool(dry_run),
            "planned_actions": ["fractalpus board audit --json"] if dry_run else [],
        }

    if dry_run:
        return {
            "exit_code": 0,
            "p0_count": 0,
            "dry_run": True,
            "planned_actions": ["fractalpus board audit --json"],
        }

    rc, out, err_txt = _run_cmd(
        [sys.executable, "-m", "fractalpus", "board", "audit", "--json"],
        cwd=root,
    )
    if rc != 0:
        return {"exit_code": rc, "error": err_txt or out, "dry_run": False}
    try:
        parsed = json.loads(out)
    except json.JSONDecodeError as exc:
        return {"exit_code": 1, "error": f"invalid audit JSON from board audit: {exc}", "dry_run": False}
    p0_count, p0_err = _extract_p0_count(parsed)
    if p0_err is not None or p0_count is None:
        return {"exit_code": 1, "error": p0_err or "invalid p0_count", "dry_run": False}
    return {
        "exit_code": 0 if p0_count == 0 else 1,
        "p0_count": p0_count,
        "dry_run": False,
    }


def _fleet_retire_verify_done(
    *,
    repo_root: str,
    done_json_path: str = "",
    slot: str = "",
    conversation_id: str = "",
    dry_run: bool = False,
    **_: Any,
) -> dict[str, Any]:
    root, err = _validate_repo_root(repo_root)
    if err:
        return err
    assert root is not None

    if not done_json_path:
        if dry_run:
            return {
                "exit_code": 0,
                "done_valid": True,
                "dry_run": True,
                "planned_actions": ["verify DONE.json"],
            }
        return {"exit_code": 1, "error": "done_json_path is required"}

    dp = Path(done_json_path)
    if not dp.is_absolute():
        dp = root / dp
    if not dp.is_file():
        return {"exit_code": 1, "error": f"DONE.json not found: {dp}"}
    try:
        data = json.loads(dp.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return {"exit_code": 1, "error": f"invalid DONE.json: {exc}"}
    if not isinstance(data, dict) or not data.get("status"):
        return {"exit_code": 1, "error": "DONE.json missing required 'status' field"}

    raw_status = str(data.get("status", "")).strip().lower()
    if raw_status not in {"completed", "done", "success"}:
        return {
            "exit_code": 1,
            "done_valid": False,
            "status": str(data.get("status")),
            "error": f"DONE.json status {data.get('status')!r} is not an approved terminal status",
        }

    if slot:
        done_slot = str(data.get("slot", "")).strip()
        if done_slot != str(slot).strip():
            return {
                "exit_code": 1,
                "done_valid": False,
                "status": str(data.get("status")),
                "error": f"DONE.json slot {done_slot!r} does not match expected {slot!r}",
            }

    if conversation_id:
        done_cid = str(data.get("conversation_id", "")).strip()
        if done_cid != str(conversation_id).strip():
            return {
                "exit_code": 1,
                "done_valid": False,
                "status": str(data.get("status")),
                "error": f"DONE.json conversation_id {done_cid!r} does not match expected {conversation_id!r}",
            }

    return {
        "exit_code": 0,
        "done_valid": True,
        "status": str(data.get("status")),
        "dry_run": bool(dry_run),
        "planned_actions": [f"verify {dp}"] if dry_run else [],
    }


_SAFE_EPHEMERAL_ROOT_FILES: frozenset[str] = frozenset(
    {
        "DONE.json",
        "deliverable.md",
        "SHIFT_HANDOFF.md",
        "SHIFT_HANDOFF.json",
    }
)
_SAFE_EPHEMERAL_CACHE_DIRS: frozenset[str] = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
    }
)


def _is_safe_ephemeral_worktree_path(rel_path: str) -> bool:
    """Return True if an untracked worktree-relative path is a safe ephemeral artifact."""
    norm = str(rel_path).strip().replace("\\", "/")
    if norm.startswith('"') and norm.endswith('"') and len(norm) >= 2:
        norm = norm[1:-1]
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.rstrip("/")
    if not norm:
        return False
    if norm in _SAFE_EPHEMERAL_ROOT_FILES:
        return True
    if norm == ".ops" or norm.startswith(".ops/"):
        return True
    return any(part in _SAFE_EPHEMERAL_CACHE_DIRS for part in norm.split("/"))


def _classify_worktree_dirty_entries(status_output: str) -> tuple[list[str], list[str]]:
    """Classify ``git status --porcelain`` lines into ``(safe_ephemeral, unsafe_dirty)``."""
    safe_ephemeral: list[str] = []
    unsafe_dirty: list[str] = []
    for raw_line in status_output.splitlines():
        line = raw_line.rstrip("\r\n")
        if not line:
            continue
        if len(line) < 4:
            unsafe_dirty.append(line)
            continue
        status_code = line[:2]
        rel_path = line[3:]
        if status_code == "??" and _is_safe_ephemeral_worktree_path(rel_path):
            safe_ephemeral.append(rel_path)
        else:
            unsafe_dirty.append(line)
    return safe_ephemeral, unsafe_dirty


def _fleet_retire_lane_and_prune(
    *,
    repo_root: str,
    lane_id: str = "",
    worktree_path: str = "",
    force: bool = False,
    dry_run: bool = False,
    **_: Any,
) -> dict[str, Any]:
    root, err = _validate_repo_root(repo_root)
    if err:
        return err
    assert root is not None

    clean_lane_id = str(lane_id or "").strip()
    if clean_lane_id.startswith("--conversation-id"):
        clean_lane_id = clean_lane_id[len("--conversation-id") :].strip()

    planned = [
        f"fractalpus bus retire --conversation-id {clean_lane_id} --archive --no-recursive --no-reap-orphans"
    ]
    if worktree_path:
        planned.append(f"confirm worktree cleanup: {worktree_path}")

    if dry_run:
        return {
            "exit_code": 0,
            "retired_lane": clean_lane_id,
            "worktree_cleaned": True,
            "dry_run": True,
            "planned_actions": planned,
        }

    if not clean_lane_id:
        return {"exit_code": 2, "error": "lane_id is required for --conversation-id", "dry_run": False}

    rc, out, err_txt = _run_cmd(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "bus",
            "retire",
            "--conversation-id",
            clean_lane_id,
            "--archive",
            "--no-recursive",
            "--no-reap-orphans",
        ],
        cwd=root,
    )
    if rc != 0:
        return {"exit_code": rc, "error": err_txt or out, "dry_run": False}

    wt_cleaned = True
    forced_ephemeral_cleanup = False
    if worktree_path:
        wt_p = Path(worktree_path)
        if not wt_p.is_absolute():
            wt_p = (root / wt_p).resolve()
        else:
            wt_p = wt_p.resolve()
        if wt_p.exists() and wt_p.is_dir():
            safe_ephemeral: list[str] = []
            rc_st, out_st, err_st = _run_cmd(["git", "status", "--porcelain"], cwd=wt_p)
            if rc_st != 0:
                if not force:
                    return {
                        "exit_code": 1,
                        "error": err_st or out_st or "git status --porcelain failed",
                        "reason": "git_status_failed",
                        "retired_lane": clean_lane_id,
                        "worktree_cleaned": False,
                        "dry_run": False,
                    }
            else:
                safe_ephemeral, unsafe_dirty = _classify_worktree_dirty_entries(out_st)
                if unsafe_dirty and not force:
                    return {
                        "exit_code": 1,
                        "error": (
                            "refusing to remove worktree with unsafe dirty entries: "
                            + ", ".join(unsafe_dirty)
                        ),
                        "reason": "uncommitted_tracked_changes",
                        "retired_lane": clean_lane_id,
                        "worktree_cleaned": False,
                        "dry_run": False,
                    }

            if not force:
                has_unpushed = False
                unpushed_detail = ""
                rc_up, out_up, _ = _run_cmd(
                    ["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
                    cwd=wt_p,
                )
                if rc_up == 0 and out_up.strip():
                    upstream_ref = out_up.strip()
                    rc_cnt, out_cnt, _ = _run_cmd(
                        ["git", "rev-list", "--count", "@{u}..HEAD"],
                        cwd=wt_p,
                    )
                    if rc_cnt == 0:
                        try:
                            ahead = int(out_cnt.strip() or "0")
                        except ValueError:
                            ahead = 0
                        if ahead > 0:
                            has_unpushed = True
                            unpushed_detail = f"{ahead} unpushed commit(s) ahead of {upstream_ref}"
                else:
                    existing_bases: list[str] = []
                    for candidate in ("origin/main", "main", "master"):
                        rc_ref, _, _ = _run_cmd(
                            ["git", "rev-parse", "--verify", candidate],
                            cwd=wt_p,
                        )
                        if rc_ref == 0:
                            existing_bases.append(candidate)
                    if existing_bases:
                        is_ancestor = False
                        for base_ref in existing_bases:
                            rc_anc, _, _ = _run_cmd(
                                ["git", "merge-base", "--is-ancestor", "HEAD", base_ref],
                                cwd=wt_p,
                            )
                            if rc_anc == 0:
                                is_ancestor = True
                                break
                        if not is_ancestor:
                            has_unpushed = True
                            unpushed_detail = (
                                f"HEAD is not merged into any base ref ({', '.join(existing_bases)})"
                            )
                if has_unpushed:
                    return {
                        "exit_code": 1,
                        "error": f"refusing to remove worktree with unpushed commits: {unpushed_detail}",
                        "reason": "unpushed_commits",
                        "retired_lane": clean_lane_id,
                        "worktree_cleaned": False,
                        "dry_run": False,
                    }

            forced_ephemeral_cleanup = bool(safe_ephemeral or force)
            remove_cmd = (
                ["git", "worktree", "remove", "--force", str(wt_p)]
                if forced_ephemeral_cleanup
                else ["git", "worktree", "remove", str(wt_p)]
            )
            rc_wt, out_wt, err_wt = _run_cmd(remove_cmd, cwd=root)
            if rc_wt != 0:
                return {
                    "exit_code": rc_wt,
                    "error": err_wt or out_wt,
                    "retired_lane": clean_lane_id,
                    "worktree_cleaned": False,
                    "dry_run": False,
                }
            _run_cmd(["git", "worktree", "prune"], cwd=root)
        wt_cleaned = not wt_p.exists()
    return {
        "exit_code": 0 if wt_cleaned else 1,
        "retired_lane": clean_lane_id,
        "worktree_cleaned": wt_cleaned,
        "forced_ephemeral_cleanup": forced_ephemeral_cleanup,
        "dry_run": False,
    }


_SYS_PATH_MUTATION_TEST = "tests/test_no_sys_path_mutations.py"
_BARE_SCRIPTS_IMPORT_TEST = "tests/test_no_bare_scripts_import.py"
_PACKAGING_HYGIENE_TEST = "tests/test_packaging_and_hygiene.py"
_PRE_PR_INVARIANT_TESTS: tuple[str, ...] = (
    _SYS_PATH_MUTATION_TEST,
    _BARE_SCRIPTS_IMPORT_TEST,
)


def _norm_rel_test_path(path_str: str) -> str:
    norm = str(path_str).strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _is_changed_test_file(rel_path: str) -> bool:
    norm = _norm_rel_test_path(rel_path)
    if not norm.startswith("tests/") or norm.startswith("tests/fixtures/"):
        return False
    name = norm.rsplit("/", 1)[-1]
    return (name.startswith("test_") and name.endswith(".py")) or name.endswith("_test.py")


def _resolve_pre_pr_pytest_targets(
    root: Path,
    pytest_targets: list[Any] | None,
    base_ref: str = "origin/main",
) -> list[str]:
    """Build ordered, deduplicated pytest targets including always-on static invariants."""
    raw_targets = [str(t) for t in (pytest_targets or []) if str(t).strip()]
    resolved: list[str] = []
    seen: set[str] = set()

    def _add(target: str) -> None:
        key = _norm_rel_test_path(target)
        if key and key not in seen:
            seen.add(key)
            resolved.append(target)

    if raw_targets:
        for inv_test in (*_PRE_PR_INVARIANT_TESTS, _PACKAGING_HYGIENE_TEST):
            if (root / inv_test).is_file():
                _add(inv_test)
        for target in raw_targets:
            _add(target)
        return resolved

    for inv_test in _PRE_PR_INVARIANT_TESTS:
        if (root / inv_test).is_file():
            _add(inv_test)
    if (root / _PACKAGING_HYGIENE_TEST).is_file():
        _add(_PACKAGING_HYGIENE_TEST)

    if (root / ".git").exists():
        extra_targets: list[str] = []
        try:
            from fractalpus.ci_local import resolve_base_ref
            from fractalpus.incremental_ci import select_pre_pr_impacted_tests

            resolved_base = resolve_base_ref(root, base_ref)
            sel = select_pre_pr_impacted_tests(root, base_ref=resolved_base)
            if not sel.get("fallback_full_suite"):
                extra_targets = [
                    str(t) for t in (sel.get("selected_tests") or []) if str(t).strip()
                ]
            else:
                for changed in sel.get("changed_files") or []:
                    norm_changed = _norm_rel_test_path(str(changed))
                    if _is_changed_test_file(norm_changed) and (root / norm_changed).is_file():
                        extra_targets.append(norm_changed)
        except Exception:
            extra_targets = []

        current_test_env = os.environ.get("PYTEST_CURRENT_TEST", "")
        current_test_file = (
            _norm_rel_test_path(current_test_env.split("::", 1)[0])
            if current_test_env
            else ""
        )
        for target in extra_targets:
            if current_test_file and _norm_rel_test_path(target) == current_test_file:
                continue
            _add(target)

    return resolved


_PYTEST_SCAN_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".ops",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        "build",
        "dist",
        "target",
        "site-packages",
    }
)
_WINDOWS_VALID_EXEC_EXTS: frozenset[str] = frozenset({".exe", ".cmd", ".bat", ".com"})
_ISOLATED_PYTEST_RUNNER_CODE = (
    "import pytest, sys; "
    "repo_root = sys.argv.pop(1); "
    "sys.path.insert(0, repo_root); "
    "raise SystemExit(pytest.main(sys.argv[1:]))"
)
_PYTEST_PYTHONPATH_RE = re.compile(r"(?m)^\s*pythonpath\s*=")


def _is_within_path(candidate: Path, parent: Path) -> bool:
    try:
        candidate.resolve().relative_to(parent.resolve())
        return True
    except (OSError, ValueError):
        return False


def _is_in_consumer_venv(candidate: Path, abs_root: Path) -> bool:
    return any(_is_within_path(candidate, abs_root / v) for v in (".venv", "venv"))


def _is_valid_executable_file(path: Path) -> bool:
    if not path.is_file():
        return False
    if os.name == "nt":
        raw_pathext = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD")
        env_exts = {
            ext.strip().lower()
            for ext in raw_pathext.split(";")
            if ext.strip().startswith(".")
        }
        allowed = (env_exts & _WINDOWS_VALID_EXEC_EXTS) or _WINDOWS_VALID_EXEC_EXTS
        return path.suffix.lower() in allowed
    return os.access(path, os.X_OK)


def _has_python_tests(root: Path) -> bool:
    """Return True if a consumer repo has discoverable Python pytest files (including nested layouts)."""
    for _dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [
            d for d in dirnames
            if d not in _PYTEST_SCAN_SKIP_DIRS and not d.endswith(".egg-info")
        ]
        for fname in filenames:
            if (fname.startswith("test_") and fname.endswith(".py")) or fname.endswith("_test.py"):
                return True
    return False


def _has_installed_pytest(root: Path) -> bool:
    """Return True iff the active interpreter has an isolated-safe installed ``pytest``."""
    spec = importlib.util.find_spec("pytest")
    if spec is None:
        return False
    origin = getattr(spec, "origin", None)
    if not origin:
        return False
    resolved_origin = Path(origin).resolve()
    abs_root = root.resolve()
    if _is_within_path(resolved_origin, abs_root) and not _is_in_consumer_venv(resolved_origin, abs_root):
        return False
    # Under `python -I`, user site-packages and PYTHONPATH entries are excluded.
    user_site = getattr(site, "USER_SITE", None)
    if user_site and _is_within_path(resolved_origin, Path(user_site)):
        return False
    raw_pypath = os.environ.get("PYTHONPATH", "")
    if raw_pypath:
        site_roots: list[Path] = []
        try:
            site_roots.extend(Path(p) for p in site.getsitepackages() if p)
        except (AttributeError, OSError) as exc:
            logger.debug("site.getsitepackages() unavailable: %s", exc)
        if not any(_is_within_path(resolved_origin, sp) for sp in site_roots):
            pypath_dirs = [Path(p) for p in raw_pypath.split(os.pathsep) if p.strip()]
            if any(_is_within_path(resolved_origin, pp) for pp in pypath_dirs):
                return False
    return True


def _consumer_configures_pytest_pythonpath(root: Path) -> bool:
    """Return True if the consumer repo explicitly configures pytest ``pythonpath``."""
    for fname in ("pyproject.toml", "pytest.ini", "setup.cfg", "tox.ini"):
        cfg_path = root / fname
        if not cfg_path.is_file():
            continue
        try:
            text = cfg_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if _PYTEST_PYTHONPATH_RE.search(text):
            return True
    return False


def _resolve_external_pytest_bin(root: Path) -> str | None:
    """Locate a verified platform-native ``pytest`` executable in the repo venv or on ``PATH``."""
    abs_root = root.resolve()
    rel_candidates = (
        (
            Path("Scripts") / "pytest.exe",
            Path("Scripts") / "pytest.cmd",
            Path("Scripts") / "pytest.bat",
        )
        if os.name == "nt"
        else (Path("bin") / "pytest",)
    )
    for venv_name in (".venv", "venv"):
        for rel in rel_candidates:
            cand = (abs_root / venv_name / rel).resolve()
            if _is_valid_executable_file(cand):
                return str(cand)
    found = shutil.which("pytest")
    if not found:
        return None
    resolved = Path(found).resolve()
    if _is_within_path(resolved, abs_root) and not _is_in_consumer_venv(resolved, abs_root):
        return None
    if _is_valid_executable_file(resolved):
        return str(resolved)
    return None


def _build_pytest_command(
    root: Path,
    resolved_targets: list[str],
    *,
    has_xdist_fn: Callable[[], bool],
) -> list[str] | None:
    """Build a spoof-resistant pytest invocation, or ``None`` when no verified runner exists."""
    abs_root = str(root.resolve())
    if _has_installed_pytest(root):
        extra = (
            ["-n", "auto", "--dist", "worksteal"]
            if (resolved_targets and has_xdist_fn() and len(resolved_targets) > 1)
            else []
        )
        return [
            sys.executable,
            "-I",
            "-B",
            "-c",
            _ISOLATED_PYTEST_RUNNER_CODE,
            abs_root,
            *extra,
            "-p",
            "no:cacheprovider",
            "-q",
            *resolved_targets,
        ]

    pytest_bin = _resolve_external_pytest_bin(root)
    if pytest_bin:
        cmd = [pytest_bin, "-p", "no:cacheprovider"]
        if not _consumer_configures_pytest_pythonpath(root):
            cmd.extend(["-o", "pythonpath=."])
        cmd.extend(["-q", *resolved_targets])
        return cmd

    # Fail closed: NEVER fall back to bare `python -m pytest` in consumer cwd,
    # where a local `pytest.py` could spoof imports and exit 0 without running tests.
    return None


def _detect_consumer_test_checks(
    root: Path,
    resolved_targets: list[str],
    *,
    skip_pytest: bool,
    has_xdist_fn: Callable[[], bool],
) -> list[tuple[str, list[str]]]:
    """Build language/stack-appropriate test checks for Fractalpus or polyglot consumer repos."""
    test_checks: list[tuple[str, list[str]]] = []

    if not skip_pytest and (resolved_targets or _has_python_tests(root)):
        pytest_cmd = _build_pytest_command(
            root,
            resolved_targets,
            has_xdist_fn=has_xdist_fn,
        )
        # Empty cmd list signals explicitly unavailable pytest runner (fails closed).
        test_checks.append(("pytest", pytest_cmd if pytest_cmd is not None else []))

    pkg_json = root / "package.json"
    if pkg_json.is_file():
        try:
            pkg_data = json.loads(pkg_json.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            pkg_data = {}
        scripts = pkg_data.get("scripts") if isinstance(pkg_data, dict) else None
        test_script = scripts.get("test") if isinstance(scripts, dict) else None
        if isinstance(test_script, str) and test_script.strip() and not re.fullmatch(
            r"""echo\s+["']?(?:error:\s*)?no test specified["']?(?:\s*&&\s*exit\s+1)?""",
            test_script.strip(),
            re.IGNORECASE,
        ):
            # A declared test is required even without local dependencies or npm.
            test_checks.append(("npm_test", [shutil.which("npm") or "npm", "test"]))

    if (root / "Cargo.toml").is_file():
        cargo_bin = shutil.which("cargo")
        if cargo_bin:
            test_checks.append(("cargo_test", [cargo_bin, "test"]))

    if (root / "go.mod").is_file():
        go_bin = shutil.which("go")
        if go_bin:
            test_checks.append(("go_test", [go_bin, "test", "./..."]))

    return test_checks


_PRE_PR_MIN_TIMEOUT_S: float = 180.0
_PRE_PR_MAX_TIMEOUT_S: float = 600.0


def _compute_pre_pr_timeout_s(
    check_count: int,
    *,
    min_timeout_s: float = _PRE_PR_MIN_TIMEOUT_S,
) -> float:
    """Scale pre-PR subprocess timeout dynamically under parallel load (floor 180s)."""
    cpu_count = max(1, os.cpu_count() or 4)
    load_factor = max(1.0, float(max(1, check_count)) / max(1.0, cpu_count / 2.0))
    return min(_PRE_PR_MAX_TIMEOUT_S, max(float(min_timeout_s), round(float(min_timeout_s) * load_factor, 1)))


def _list_pre_pr_changed_files(root: Path, base_ref: str) -> list[str]:
    if not (root / ".git").exists():
        return []
    rc, out, _ = _run_cmd(
        ["git", "diff", "--name-only", f"{base_ref}...HEAD"],
        cwd=root,
        timeout_s=30.0,
    )
    if rc != 0 or not out.strip():
        return []
    return [_norm_rel_test_path(line) for line in out.splitlines() if line.strip()]


def _resolve_blood_bin(root: Path) -> str | None:
    found = shutil.which("blood")
    if found:
        return found
    try:
        from fractalpus.native_blood_runner import resolve_blood_binary

        resolved = resolve_blood_binary(root)
        if resolved is not None and resolved.is_file():
            return str(resolved)
    except (ImportError, OSError, RuntimeError) as exc:
        logger.debug("resolve_blood_binary failed for %s: %s", root, exc)
    for rel in (
        Path("target") / "release" / ("blood.exe" if os.name == "nt" else "blood"),
        Path("target") / "debug" / ("blood.exe" if os.name == "nt" else "blood"),
    ):
        cand = root / rel
        if cand.is_file():
            return str(cand)
    return None


def _is_python_or_packaging_path(rel_path: str) -> bool:
    """Return True when a changed path affects Python code, packaging, or CI workflows."""
    norm = str(rel_path).replace("\\", "/").lstrip("./")
    low = norm.lower()
    base = low.rsplit("/", 1)[-1]
    if low.endswith(".py") or low.endswith(".pyi"):
        return True
    if base == "pyproject.toml" or base.startswith("setup.") or base.startswith("requirements"):
        return True
    if low.startswith(".github/workflows/"):
        return True
    return False


def _build_blood_checks(root: Path, changed_files: Sequence[str]) -> list[tuple[str, list[str], Path | None]]:
    blood_files = [f for f in changed_files if f.endswith(".blood")]
    if not blood_files:
        return []

    targets: list[str] = []
    seen: set[str] = set()
    resolved_root = root.resolve()
    for rel in blood_files:
        file_path = root / rel
        cur = file_path.parent
        target: str | None = None
        while True:
            if (cur / "package.blood").is_file():
                try:
                    rel_pkg = cur.resolve().relative_to(resolved_root)
                    target = "." if str(rel_pkg) in ("", ".") else str(rel_pkg).replace("\\", "/")
                except ValueError:
                    target = str(cur.relative_to(root)).replace("\\", "/") if cur != root else "."
                break
            if cur == root or cur.parent == cur:
                break
            cur = cur.parent
        if target is None:
            if file_path.is_file():
                target = rel
            elif (root / "workspace.blood").is_file():
                target = "."
        if target is not None and target not in seen:
            seen.add(target)
            targets.append(target)

    if not targets:
        return []

    blood_bin = _resolve_blood_bin(root)
    if not blood_bin:
        return [("blood_check", [], None)]

    blood_checks: list[tuple[str, list[str], Path | None]] = []
    for target in targets:
        slug = re.sub(r"[^A-Za-z0-9]+", "_", target).strip("_") or "root"
        check_db_dir = (resolved_root / ".ops" / "blood_pre_pr_db" / f"{slug}_check").resolve()
        test_db_dir = (resolved_root / ".ops" / "blood_pre_pr_db" / f"{slug}_test").resolve()
        target_path = resolved_root if target == "." else (root / target).resolve()
        if target_path.is_dir():
            pkg_dir = target_path
            check_cmd = [blood_bin, "check", "--db", str(check_db_dir)]
            test_cmd = [blood_bin, "test", "--db", str(test_db_dir)]
        else:
            pkg_dir = target_path.parent
            check_cmd = [blood_bin, "check", "--db", str(check_db_dir), target_path.name]
            test_cmd = [blood_bin, "test", "--db", str(test_db_dir), target_path.name]
        blood_checks.append((f"blood_check_{slug}", check_cmd, pkg_dir))
        blood_checks.append((f"blood_test_{slug}", test_cmd, pkg_dir))
    return blood_checks


def _fleet_pre_pr_checks(
    *,
    repo_root: str,
    skip_pytest: bool = False,
    pytest_targets: list[Any] | None = None,
    base_ref: str = "origin/main",
    dry_run: bool = False,
    **_: Any,
) -> dict[str, Any]:
    root, err = _validate_repo_root(repo_root)
    if err:
        return err
    assert root is not None

    from fractalpus.ci_local import (
        has_xdist,
        resolve_base_ref,
        resolve_head_sha,
        write_pre_pr_receipt,
    )

    total_t0 = time.monotonic()
    is_git_repo = (root / ".git").exists()
    effective_base = base_ref.strip() if isinstance(base_ref, str) and base_ref.strip() else "origin/main"
    resolved_base = resolve_base_ref(root, effective_base) if is_git_repo else effective_base
    changed_files = _list_pre_pr_changed_files(root, resolved_base) if is_git_repo else []
    has_blood_changes = any(f.endswith(".blood") for f in changed_files)
    has_py_changes = any(_is_python_or_packaging_path(f) for f in changed_files)
    explicit_pytest_targets = [str(t) for t in (pytest_targets or []) if str(t).strip()]
    skip_python_scans = bool(changed_files) and (not has_py_changes) and (not explicit_pytest_targets)

    resolved_targets = (
        []
        if (skip_pytest or skip_python_scans)
        else _resolve_pre_pr_pytest_targets(root, pytest_targets, base_ref=resolved_base)
    )

    checks: list[tuple[str, list[str]] | tuple[str, list[str], Path | None]] = []
    if (root / "scripts" / "oss_shield_check.py").is_file():
        checks.append(
            (
                "oss_shield",
                [
                    sys.executable,
                    "-B",
                    "scripts/oss_shield_check.py",
                    "--base",
                    resolved_base,
                    "--head",
                    "HEAD",
                    "--json",
                    "--repo",
                    str(root),
                ],
            )
        )

    if has_blood_changes:
        checks.extend(_build_blood_checks(root, changed_files))

    checks.extend(
        _detect_consumer_test_checks(
            root,
            resolved_targets,
            skip_pytest=skip_pytest or skip_python_scans,
            has_xdist_fn=has_xdist,
        )
    )

    if (root / "scripts" / "check_public_hygiene.py").is_file():
        checks.append(
            ("public_hygiene", [sys.executable, "-B", "scripts/check_public_hygiene.py", "--repo", str(root)])
        )
    if not skip_python_scans and (root / "scripts" / "borax_stub_audit.py").is_file():
        checks.append(
            (
                "borax_stub_audit",
                [sys.executable, "-B", "scripts/borax_stub_audit.py", "--repo-root", str(root), "--strict", "--json"],
            )
        )
    if not skip_python_scans and (root / "scripts" / "anti_theater_guard.py").is_file():
        checks.append(
            (
                "anti_theater_guard",
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "scripts/anti_theater_guard.py",
                    "--repo-root",
                    str(root),
                    "--strict",
                    "--format",
                    "json",
                ],
            )
        )

    checks.append(
        (
            "immutable_rails",
            [sys.executable, "-B", "-m", "fractalpus.rsi.immutable_rails", "--self-check", "--json"],
        )
    )
    if is_git_repo:
        checks.append(("git_diff_check", ["git", "diff", "--check"]))
        checks.append(("git_diff_stat", ["git", "diff", "--stat"]))

    dynamic_timeout_s = _compute_pre_pr_timeout_s(len(checks))

    if dry_run:
        resolved_root = root.resolve()
        planned_actions: list[str] = []
        for entry in checks:
            name = entry[0]
            cmd = entry[1]
            check_cwd = entry[2] if len(entry) == 3 else None
            if not cmd:
                planned_actions.append(f"{name}:<runner-unavailable>")
            elif name.startswith("blood_") and check_cwd is not None and check_cwd != resolved_root and len(cmd) >= 2:
                try:
                    rel_cwd = str(check_cwd.resolve().relative_to(resolved_root)).replace("\\", "/")
                except ValueError:
                    rel_cwd = str(check_cwd)
                planned_actions.append(f"{cmd[0]} {cmd[1]} {rel_cwd} {' '.join(cmd[2:])}".strip())
            else:
                planned_actions.append(" ".join(cmd))
        return {
            "exit_code": 0,
            "checks_passed": True,
            "all_passed": True,
            "dry_run": True,
            "timeout_s": dynamic_timeout_s,
            "changed_files": changed_files,
            "skipped_python_scans": skip_python_scans,
            "planned_actions": planned_actions,
        }

    def _execute_check(
        name: str,
        cmd: list[str],
        check_cwd: Path | None = None,
    ) -> tuple[str, list[str], int, str, str, float]:
        t0 = time.monotonic()
        if name == "pytest" and not cmd:
            return (
                name,
                [],
                127,
                "",
                "pytest_runner_unavailable: Python tests were detected in repository, "
                "but no verified pytest executable was found in the active interpreter, "
                ".venv/venv, or PATH.",
                0.0,
            )
        if name.startswith("blood_") and not cmd:
            return (
                name,
                [],
                127,
                "",
                "blood_runner_unavailable: .blood files changed, but no `blood` binary was found on PATH.",
                0.0,
            )
        if name.startswith("blood_") and "--db" in cmd:
            db_idx = cmd.index("--db")
            if db_idx + 1 < len(cmd):
                Path(cmd[db_idx + 1]).mkdir(parents=True, exist_ok=True)
        if name == "pytest" and cmd and cmd[0] != sys.executable:
            abs_root = root.resolve()
            check_env = {
                k: v
                for k, v in os.environ.items()
                if k.upper() != "PYTHONPATH"
            }
            check_env["PYTHONDONTWRITEBYTECODE"] = "1"
            rc, out, err_txt = _run_cmd(cmd, cwd=abs_root, timeout_s=dynamic_timeout_s, env=check_env)
        else:
            rc, out, err_txt = _run_cmd(cmd, cwd=check_cwd or root, timeout_s=dynamic_timeout_s)
        elapsed = round(time.monotonic() - t0, 3)
        return name, cmd, rc, out, err_txt, elapsed

    results: list[dict[str, Any]] = []
    first_failure: dict[str, Any] | None = None
    with ThreadPoolExecutor(max_workers=max(1, len(checks))) as pool:
        futures = [
            pool.submit(
                _execute_check,
                entry[0],
                entry[1],
                entry[2] if len(entry) == 3 else None,
            )
            for entry in checks
        ]
        for future in futures:
            name, cmd, rc, out, err_txt, elapsed = future.result()
            results.append(
                {
                    "name": name,
                    "cmd": cmd,
                    "exit_code": rc,
                    "passed": rc == 0,
                    "duration_seconds": elapsed,
                }
            )
            if rc != 0 and first_failure is None:
                first_failure = {
                    "exit_code": rc,
                    "checks_passed": False,
                    "all_passed": False,
                    "failed_cmd": cmd,
                    "stderr": err_txt,
                    "stdout": out,
                    "results": results,
                    "timeout_s": dynamic_timeout_s,
                    "changed_files": changed_files,
                    "skipped_python_scans": skip_python_scans,
                    "dry_run": False,
                }

    if first_failure is not None:
        return first_failure

    wall_ms = max(1.0, round((time.monotonic() - total_t0) * 1000.0, 3))
    sequential_ms = round(
        sum(float(r.get("duration_seconds", 0.0)) * 1000.0 for r in results),
        3,
    )
    parallel_saved_ms = round(max(0.0, sequential_ms - wall_ms), 3)
    passed_checks = sum(1 for r in results if r.get("passed"))

    response: dict[str, Any] = {
        "exit_code": 0,
        "checks_passed": True,
        "all_passed": True,
        "results": results,
        "timeout_s": dynamic_timeout_s,
        "changed_files": changed_files,
        "skipped_python_scans": skip_python_scans,
        "dry_run": False,
    }
    if passed_checks > 0:
        response["measured_benefit"] = {
            "saved_ms": parallel_saved_ms if parallel_saved_ms >= 1.0 else wall_ms,
            "tokens_saved_est": int(passed_checks * 180),
        }
    head_sha = resolve_head_sha(root)
    if head_sha and len(head_sha) == 40 and all(c in "0123456789abcdef" for c in head_sha):
        receipt_path = write_pre_pr_receipt(
            root,
            head_sha,
            all_passed=True,
            base_ref=resolved_base,
            source="pre-pr-verify",
            checks=[
                {
                    "name": r["name"],
                    "exit_code": r["exit_code"],
                    "passed": r["passed"],
                    "duration_seconds": r["duration_seconds"],
                }
                for r in results
            ],
            selected_tests=resolved_targets,
        )
        response["head_sha"] = head_sha
        response["receipt_path"] = str(receipt_path)
    return response


def _fleet_shift_validate_handoff(
    *,
    repo_root: str,
    handoff_md_path: str = "SHIFT_HANDOFF.md",
    handoff_json_path: str = "SHIFT_HANDOFF.json",
    dry_run: bool = False,
    **_: Any,
) -> dict[str, Any]:
    root, err = _validate_repo_root(repo_root)
    if err:
        return err
    assert root is not None

    md_path = Path(handoff_md_path)
    if not md_path.is_absolute():
        md_path = root / md_path
    js_path = Path(handoff_json_path)
    if not js_path.is_absolute():
        js_path = root / js_path

    if dry_run and not md_path.exists() and not js_path.exists():
        return {
            "exit_code": 0,
            "handoff_valid": True,
            "dry_run": True,
            "planned_actions": [f"validate {md_path}", f"validate {js_path}"],
        }

    if not md_path.is_file():
        return {"exit_code": 1, "error": f"SHIFT_HANDOFF.md not found: {md_path}"}
    if not js_path.is_file():
        return {"exit_code": 1, "error": f"SHIFT_HANDOFF.json not found: {js_path}"}
    try:
        json.loads(js_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return {"exit_code": 1, "error": f"invalid SHIFT_HANDOFF.json: {exc}"}

    return {
        "exit_code": 0,
        "handoff_valid": True,
        "dry_run": bool(dry_run),
        "planned_actions": [f"validate {md_path}", f"validate {js_path}"] if dry_run else [],
    }


def _has_active_shift_card(root: Path, cid: str) -> bool:
    from fractalpus.supervisor.cards import _resolve_all_shifts_dirs_for_manifest
    from fractalpus.supervisor.common import WAITING_PARENT_STATUSES, is_retired_entry

    # Check the same configured and workspace indexes as the supervisor.
    # A stale active copy must not override a retired or unreadable one.
    found = False
    for directory in _resolve_all_shifts_dirs_for_manifest({}, repo_root=str(root)):
        path = directory / f"{cid}.json"
        try:
            card = json.loads(path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return False
        if not isinstance(card, dict) or card.get("conversation_id") != cid:
            return False
        if is_retired_entry(card) or card.get("archived_utc") or card.get("successor_cid"):
            return False
        if card.get("active", True) is not True:
            return False
        states = {str(card[k]).strip().lower() for k in ("status", "state") if k in card}
        if states - {"active", "running", *WAITING_PARENT_STATUSES}:
            return False
        # Newly minted PCP cards have no lifecycle flags until retirement.
        if not states and "active" not in card and not (card.get("level") and card.get("created_utc")):
            return False
        found = True
    return found


def _fleet_shift_rebind_and_retire(
    *,
    repo_root: str,
    old_shift_id: str = "",
    new_shift_id: str = "",
    dry_run: bool = False,
    **_: Any,
) -> dict[str, Any]:
    root, err = _validate_repo_root(repo_root)
    if err:
        return err
    assert root is not None

    old_shift_id = old_shift_id.strip() if isinstance(old_shift_id, str) else ""
    new_shift_id = new_shift_id.strip() if isinstance(new_shift_id, str) else ""
    for cid in (old_shift_id, new_shift_id):
        if not cid or any(char in cid for char in "/\\:\x00") or cid in {".", ".."}:
            return {"exit_code": 1, "error": "shift IDs must be non-empty conversation IDs"}
    if old_shift_id.casefold() == new_shift_id.casefold():
        return {"exit_code": 1, "error": "old and new shift IDs must be distinct"}

    planned = [
        f"confirm active shift card {new_shift_id}",
        f"fractalpus bus rebind --from-parent {old_shift_id} --to-parent {new_shift_id}",
        f"reconfirm active shift card {new_shift_id}",
        f"fractalpus bus retire --conversation-id {old_shift_id} --archive --no-recursive --no-reap-orphans",
    ]
    if dry_run:
        return {
            "exit_code": 0,
            "old_shift_id": old_shift_id,
            "new_shift_id": new_shift_id,
            "dry_run": True,
            "planned_actions": planned,
        }

    if not _has_active_shift_card(root, new_shift_id):
        return {"exit_code": 1, "error": f"cannot confirm active successor card for {new_shift_id}"}

    rc1, out1, err1 = _run_cmd(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "bus",
            "rebind",
            "--from-parent",
            old_shift_id,
            "--to-parent",
            new_shift_id,
        ],
        cwd=root,
    )
    if rc1 != 0:
        return {"exit_code": rc1, "error": err1 or out1, "dry_run": False}
    if not _has_active_shift_card(root, new_shift_id):
        return {"exit_code": 1, "error": f"lost active successor card for {new_shift_id} after rebind"}

    rc2, out2, err2 = _run_cmd(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "bus",
            "retire",
            "--conversation-id",
            old_shift_id,
            "--archive",
            "--no-recursive",
            "--no-reap-orphans",
        ],
        cwd=root,
    )
    if rc2 != 0:
        return {"exit_code": rc2, "error": err2 or out2, "dry_run": False}

    return {
        "exit_code": 0,
        "old_shift_id": old_shift_id,
        "new_shift_id": new_shift_id,
        "dry_run": False,
    }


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
    **_: Any,
) -> dict[str, Any]:
    root_path: Path | None = None
    if repo_root:
        root_path, err = _validate_repo_root(repo_root)
        if err:
            return err
    clean_branch = str(branch or "").strip()
    clean_path = str(worktree_path or "").strip()
    if not clean_branch:
        return {"exit_code": 2, "error": "branch must be a non-empty string", "dry_run": bool(dry_run)}
    if not clean_path:
        return {"exit_code": 2, "error": "worktree_path must be a non-empty string", "dry_run": bool(dry_run)}
    jdirs = [str(d) for d in (junction_dirs or []) if str(d).strip()] or None
    try:
        from fractalpus.worktree_forge import create_worktree

        res = create_worktree(
            clean_branch,
            path=clean_path,
            base=str(base or "origin/main").strip() or "origin/main",
            reason=str(reason).strip() or None if reason is not None else None,
            repo_root=root_path,
            junction_dirs=jdirs,
            dry_run=bool(dry_run),
            existing_branch=bool(existing_branch),
        )
        return {"exit_code": 0, **res}
    except (ValueError, TypeError) as exc:
        return {"exit_code": 2, "ok": False, "error": str(exc), "dry_run": bool(dry_run)}
    except (RuntimeError, OSError) as exc:
        return {"exit_code": 1, "ok": False, "error": str(exc), "dry_run": bool(dry_run)}


def _fleet_issue_and_link(
    *,
    repo_root: str,
    repo: str = "",
    title: str = "",
    body: str = "",
    labels: list[Any] | None = None,
    parent_epic: int | str | None = None,
    dry_run: bool = False,
    **_: Any,
) -> dict[str, Any]:
    root, err = _validate_repo_root(repo_root)
    if err:
        return err
    assert root is not None

    clean_title = str(title or "").strip()
    clean_repo = str(repo or "").strip()
    clean_body = str(body or "")
    lbls = [str(lbl).strip() for lbl in (labels or []) if str(lbl).strip()]
    epic_str = str(parent_epic).strip() if parent_epic not in (None, "", 0) else ""

    if not clean_title:
        return {"exit_code": 2, "ok": False, "error": "title must be a non-empty string", "dry_run": bool(dry_run)}

    create_cmd = ["gh", "issue", "create"]
    if clean_repo:
        create_cmd.extend(["--repo", clean_repo])
    create_cmd.extend(["--title", clean_title, "--body", clean_body])
    for lbl in lbls:
        create_cmd.extend(["--label", lbl])

    planned_commands: list[list[str]] = [create_cmd]
    if epic_str:
        link_cmd = [
            sys.executable,
            "-m",
            "fractalpus",
            "board",
            "link",
            "--epic",
            epic_str,
            "--issue",
            "<created_issue>",
        ]
        if clean_repo:
            link_cmd.extend(["--repo", clean_repo])
        planned_commands.append(link_cmd)

    if dry_run:
        return {
            "exit_code": 0,
            "ok": True,
            "dry_run": True,
            "repo": clean_repo,
            "title": clean_title,
            "labels": lbls,
            "parent_epic": epic_str or None,
            "linked": False,
            "planned_commands": planned_commands,
            "planned_actions": [" ".join(cmd) for cmd in planned_commands],
        }

    rc, out, err_txt = _run_cmd(create_cmd, cwd=root)
    if rc != 0:
        return {"exit_code": rc, "ok": False, "error": err_txt or out, "dry_run": False}

    issue_url = out.strip()
    issue_ref = issue_url.rstrip("/").split("/")[-1] or issue_url
    linked = False
    if epic_str:
        link_cmd = [
            sys.executable,
            "-m",
            "fractalpus",
            "board",
            "link",
            "--epic",
            epic_str,
            "--issue",
            issue_ref,
        ]
        if clean_repo:
            link_cmd.extend(["--repo", clean_repo])
        rc_link, out_link, err_link = _run_cmd(link_cmd, cwd=root)
        if rc_link != 0:
            return {
                "exit_code": rc_link,
                "ok": False,
                "error": err_link or out_link,
                "issue_url": issue_url,
                "issue_ref": issue_ref,
                "parent_epic": epic_str,
                "linked": False,
                "dry_run": False,
            }
        linked = True

    return {
        "exit_code": 0,
        "ok": True,
        "dry_run": False,
        "repo": clean_repo,
        "title": clean_title,
        "labels": lbls,
        "issue_url": issue_url,
        "issue_ref": issue_ref,
        "parent_epic": epic_str or None,
        "linked": linked,
    }


def _fleet_worktree_and_bus_hygiene(
    repo_root: str = "",
    dry_run: bool = False,
    unpin_non_l0: bool = False,
    archive_done: bool = False,
    prune_worktrees: bool = False,
    **_extra: Any,
) -> dict[str, Any]:
    """Run ``fractalpus bus tidy`` plus safe git worktree audit/prune (``shell=False``)."""
    root, err = _validate_repo_root(repo_root)
    if err is not None or root is None:
        return err or {"exit_code": 1, "ok": False, "error": "invalid repo_root"}

    tidy_cmd = [
        sys.executable,
        "-m",
        "fractalpus",
        "bus",
        "tidy",
        "--repo-root",
        str(root),
        "--json",
    ]
    if unpin_non_l0:
        tidy_cmd.append("--unpin-non-l0")
    if archive_done:
        tidy_cmd.append("--archive-done")
    if dry_run:
        tidy_cmd.append("--dry-run")

    wt_list_cmd = ["git", "worktree", "list", "--porcelain"]
    wt_prune_cmd = (
        ["git", "worktree", "prune"]
        if (prune_worktrees and not dry_run)
        else ["git", "worktree", "prune", "--dry-run"]
    )
    planned_commands: list[list[str]] = [tidy_cmd, wt_list_cmd, wt_prune_cmd]

    if dry_run:
        return {
            "exit_code": 0,
            "ok": True,
            "dry_run": True,
            "repo_root": str(root),
            "unpin_non_l0": bool(unpin_non_l0),
            "archive_done": bool(archive_done),
            "prune_worktrees": bool(prune_worktrees),
            "planned_commands": planned_commands,
            "planned_actions": [" ".join(cmd) for cmd in planned_commands],
        }

    rc_tidy, out_tidy, err_tidy = _run_cmd(tidy_cmd, cwd=root)
    tidy_result: dict[str, Any] = {"exit_code": rc_tidy}
    if out_tidy.strip():
        try:
            parsed = json.loads(out_tidy)
            if isinstance(parsed, dict):
                tidy_result.update(parsed)
        except json.JSONDecodeError:
            tidy_result["raw_stdout"] = out_tidy.strip()
    if err_tidy.strip():
        tidy_result["stderr"] = err_tidy.strip()

    rc_list, out_list, err_list = _run_cmd(wt_list_cmd, cwd=root)
    worktrees = [
        line.split(" ", 1)[1].strip()
        for line in out_list.splitlines()
        if line.startswith("worktree ")
    ]

    rc_prune, out_prune, err_prune = _run_cmd(wt_prune_cmd, cwd=root)
    ok = (rc_tidy == 0) and (rc_list == 0) and (rc_prune == 0)
    exit_code = 0 if ok else (rc_tidy or rc_list or rc_prune or 1)
    result: dict[str, Any] = {
        "exit_code": exit_code,
        "ok": ok,
        "dry_run": False,
        "repo_root": str(root),
        "bus_tidy": tidy_result,
        "worktree_count": len(worktrees),
        "worktrees": worktrees,
        "worktree_prune_applied": bool(prune_worktrees),
        "worktree_prune_output": out_prune.strip(),
        "commands_run": [" ".join(cmd) for cmd in planned_commands],
    }
    if not ok:
        errors = [
            msg
            for msg in (
                err_tidy.strip() if rc_tidy != 0 else "",
                err_list.strip() if rc_list != 0 else "",
                err_prune.strip() if rc_prune != 0 else "",
            )
            if msg
        ]
        result["error"] = "; ".join(errors) or f"hygiene command failed (exit_code={exit_code})"
    return result


def _fleet_roadmap_replenish(
    repo_root: str = "",
    repo: str = "",
    limit: int = 20,
    include_reopen_radar: bool = True,
    dry_run: bool = False,
    **_extra: Any,
) -> dict[str, Any]:
    """Check open issue runway via ``fractalpus board`` and ``reopen-radar`` (``shell=False``)."""
    root, err = _validate_repo_root(repo_root)
    if err is not None or root is None:
        return err or {"exit_code": 1, "ok": False, "error": "invalid repo_root"}

    safe_limit = max(1, int(limit)) if isinstance(limit, int) and not isinstance(limit, bool) else 20
    board_cmd = [
        sys.executable,
        "-m",
        "fractalpus",
        "board",
        "list",
        "--limit",
        str(safe_limit),
        "--json",
    ]
    if isinstance(repo, str) and repo.strip():
        board_cmd.extend(["--repo", repo.strip()])

    planned_commands: list[list[str]] = [board_cmd]
    radar_cmd: list[str] | None = None
    if include_reopen_radar:
        radar_cmd = [
            sys.executable,
            "-m",
            "fractalpus",
            "reopen-radar",
            "--repo-root",
            str(root),
            "--json",
        ]
        planned_commands.append(radar_cmd)

    if dry_run:
        return {
            "exit_code": 0,
            "ok": True,
            "dry_run": True,
            "repo_root": str(root),
            "repo": repo.strip() if isinstance(repo, str) else "",
            "limit": safe_limit,
            "include_reopen_radar": bool(include_reopen_radar),
            "planned_commands": planned_commands,
            "planned_actions": [" ".join(cmd) for cmd in planned_commands],
        }

    rc_board, out_board, err_board = _run_cmd(board_cmd, cwd=root)
    board_summary: dict[str, Any] = {"exit_code": rc_board}
    if out_board.strip():
        try:
            parsed = json.loads(out_board)
            board_summary["data"] = parsed
            if isinstance(parsed, list):
                board_summary["open_count"] = len(parsed)
            elif isinstance(parsed, dict):
                issues = parsed.get("issues") or parsed.get("items")
                if isinstance(issues, list):
                    board_summary["open_count"] = len(issues)
        except json.JSONDecodeError:
            board_summary["raw_stdout"] = out_board.strip()
    if err_board.strip():
        board_summary["stderr"] = err_board.strip()

    radar_summary: dict[str, Any] | None = None
    rc_radar = 0
    err_radar = ""
    if radar_cmd is not None:
        rc_radar, out_radar, err_radar = _run_cmd(radar_cmd, cwd=root)
        radar_summary = {"exit_code": rc_radar}
        if out_radar.strip():
            try:
                radar_summary["data"] = json.loads(out_radar)
            except json.JSONDecodeError:
                radar_summary["raw_stdout"] = out_radar.strip()
        if err_radar.strip():
            radar_summary["stderr"] = err_radar.strip()

    ok = (rc_board == 0) and (rc_radar == 0)
    exit_code = 0 if ok else (rc_board or rc_radar or 1)
    result: dict[str, Any] = {
        "exit_code": exit_code,
        "ok": ok,
        "dry_run": False,
        "repo_root": str(root),
        "board_summary": board_summary,
        "reopen_radar": radar_summary,
        "commands_run": [" ".join(cmd) for cmd in planned_commands],
    }
    if not ok:
        errors = [
            msg
            for msg in (
                err_board.strip() if rc_board != 0 else "",
                err_radar.strip() if rc_radar != 0 else "",
            )
            if msg
        ]
        result["error"] = "; ".join(errors) or f"roadmap replenish failed (exit_code={exit_code})"
    return result


def _fleet_live_dogfood_crucible(
    repo_root: str = "",
    dry_run: bool = False,
    **_extra: Any,
) -> dict[str, Any]:
    """Run the fast core live-verification smoke suite and emit a structured receipt."""
    root, err = _validate_repo_root(repo_root)
    if err is not None or root is None:
        return err or {"exit_code": 1, "ok": False, "error": "invalid repo_root"}

    checks: list[tuple[str, list[str]]] = [
        ("version", [sys.executable, "-m", "fractalpus", "--version"]),
        ("doctor", [sys.executable, "-m", "fractalpus", "doctor", "--json"]),
        ("autopilot_status", [sys.executable, "-m", "fractalpus", "autopilot", "status"]),
        ("cascade_report", [sys.executable, "-m", "fractalpus", "cascade", "report", "--json"]),
        ("smartscripts_list", [sys.executable, "-m", "fractalpus", "smartscripts", "list"]),
    ]
    planned_commands = [cmd for _, cmd in checks]

    if dry_run:
        return {
            "exit_code": 0,
            "ok": True,
            "dry_run": True,
            "repo_root": str(root),
            "checks": [name for name, _ in checks],
            "planned_commands": planned_commands,
            "planned_actions": [" ".join(cmd) for cmd in planned_commands],
        }

    results: list[dict[str, Any]] = []
    first_nonzero = 0
    for name, cmd in checks:
        rc, out, err_txt = _run_cmd(cmd, cwd=root)
        check_ok = rc == 0
        if not check_ok and first_nonzero == 0:
            first_nonzero = rc
        results.append(
            {
                "name": name,
                "command": " ".join(cmd),
                "exit_code": rc,
                "ok": check_ok,
                "stdout_preview": out.strip()[:400],
                "stderr_preview": err_txt.strip()[:400],
            }
        )

    passed = sum(1 for item in results if item["ok"])
    ok = passed == len(results)
    result: dict[str, Any] = {
        "exit_code": 0 if ok else (first_nonzero or 1),
        "ok": ok,
        "dry_run": False,
        "repo_root": str(root),
        "checks_passed": passed,
        "checks_total": len(results),
        "results": results,
        "commands_run": [" ".join(cmd) for cmd in planned_commands],
    }
    if not ok:
        failed_names = [item["name"] for item in results if not item["ok"]]
        result["error"] = f"dogfood crucible failed checks: {', '.join(failed_names)}"
    return result


def _fleet_release_verify_upgrade(
    repo_root: str = "",
    tag: str = "",
    repo: str = "",
    run_upgrade: bool = True,
    dry_run: bool = False,
    **_extra: Any,
) -> dict[str, Any]:
    """Verify GitHub Release tag/assets, run local-main upgrade, and verify zero RuntimeWarnings."""
    root, err = _validate_repo_root(repo_root)
    if err is not None or root is None:
        return err or {"exit_code": 1, "ok": False, "error": "invalid repo_root"}

    tag_str = tag.strip() if isinstance(tag, str) else ""
    repo_str = repo.strip() if isinstance(repo, str) else ""

    release_cmd = ["gh", "release", "view"]
    if tag_str:
        release_cmd.append(tag_str)
    release_cmd.extend(["--json", "tagName,assets,isDraft,isPrerelease"])
    if repo_str:
        release_cmd.extend(["--repo", repo_str])

    upgrade_cmd = [
        sys.executable,
        "-m",
        "fractalpus",
        "upgrade",
        "--local-main",
        "-y",
        "--non-interactive",
        "--skip-native",
    ]
    verify_cmd = [
        sys.executable,
        "-W",
        "error::RuntimeWarning",
        "-m",
        "fractalpus",
        "--version",
    ]

    planned_commands: list[list[str]] = [release_cmd]
    if run_upgrade:
        planned_commands.append(upgrade_cmd)
    planned_commands.append(verify_cmd)

    if dry_run:
        return {
            "exit_code": 0,
            "ok": True,
            "dry_run": True,
            "repo_root": str(root),
            "tag": tag_str,
            "repo": repo_str,
            "run_upgrade": bool(run_upgrade),
            "planned_commands": planned_commands,
            "planned_actions": [" ".join(cmd) for cmd in planned_commands],
        }

    rc_rel, out_rel, err_rel = _run_cmd(release_cmd, cwd=root)
    release_info: dict[str, Any] = {"exit_code": rc_rel}
    if out_rel.strip():
        try:
            parsed_rel = json.loads(out_rel)
            if isinstance(parsed_rel, dict):
                release_info.update(parsed_rel)
        except json.JSONDecodeError:
            release_info["raw_stdout"] = out_rel.strip()
    if err_rel.strip():
        release_info["stderr"] = err_rel.strip()

    rc_upg = 0
    err_upg = ""
    upgrade_info: dict[str, Any] = {"skipped": not bool(run_upgrade)}
    if run_upgrade:
        rc_upg, out_upg, err_upg = _run_cmd(upgrade_cmd, cwd=root)
        upgrade_info = {
            "skipped": False,
            "exit_code": rc_upg,
            "stdout_preview": out_upg.strip()[:400],
            "stderr_preview": err_upg.strip()[:400],
        }

    rc_ver, out_ver, err_ver = _run_cmd(verify_cmd, cwd=root)
    runtime_warnings_detected = "RuntimeWarning" in err_ver
    ok = (rc_rel == 0) and (rc_upg == 0) and (rc_ver == 0) and (not runtime_warnings_detected)
    exit_code = 0 if ok else (rc_rel or rc_upg or rc_ver or 1)
    result: dict[str, Any] = {
        "exit_code": exit_code,
        "ok": ok,
        "dry_run": False,
        "repo_root": str(root),
        "release": release_info,
        "upgrade": upgrade_info,
        "post_upgrade_version": out_ver.strip(),
        "runtime_warnings_detected": runtime_warnings_detected,
        "commands_run": [" ".join(cmd) for cmd in planned_commands],
    }
    if not ok:
        errors = [
            msg
            for msg in (
                err_rel.strip() if rc_rel != 0 else "",
                err_upg.strip() if rc_upg != 0 else "",
                err_ver.strip() if rc_ver != 0 or runtime_warnings_detected else "",
            )
            if msg
        ]
        result["error"] = "; ".join(errors) or f"release verify upgrade failed (exit_code={exit_code})"
    return result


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
# Catalog & Manifest Builder
# ---------------------------------------------------------------------------


def _spec_from_manifest(data: dict[str, Any]) -> FleetScriptSpec:
    return FleetScriptSpec(
        skill_id=str(data["skill_id"]),
        workflow_name=str(data["workflow_name"]),
        description=str(data["description"]),
        category=str(data["category"]),
        mutating=bool(data.get("mutating", False)),
        input_schema=tuple(
            InputParamSpec(
                name=str(p["name"]),
                param_type=str(p.get("param_type", "str")),
                required=bool(p.get("required", False)),
                default=p.get("default"),
            )
            for p in data.get("input_schema", ())
        ),
        preconditions=tuple(
            SkillCondition(
                name=str(c["name"]),
                field_path=str(c["field_path"]),
                operator=str(c["operator"]),
                expected=c.get("expected"),
            )
            for c in data.get("preconditions", ())
        ),
        steps=tuple(
            SmartScriptStep(
                step_index=int(s["step_index"]),
                step_kind=str(s["step_kind"]),
                modality=str(s.get("modality", "cli")),
                action=str(s["action"]),
                params=dict(s.get("params") or {}),
            )
            for s in data.get("steps", ())
        ),
        postconditions=tuple(
            SkillCondition(
                name=str(c["name"]),
                field_path=str(c["field_path"]),
                operator=str(c["operator"]),
                expected=c.get("expected"),
            )
            for c in data.get("postconditions", ())
        ),
        default_flag_hints=dict(data.get("default_flag_hints") or {}),
    )


def _build_fleet_specs() -> dict[str, FleetScriptSpec]:
    """Return built-in ``FleetScriptSpec`` definitions not backed by JSON pack files."""
    return {
        "worktree-forge": FleetScriptSpec(
            skill_id="worktree-forge",
            workflow_name="Fleet Worktree Forge",
            description=(
                "Create, auto-lock, integrity-verify, and junction-wire a linked git worktree "
                "using pure-stdlib primary repo resolution and declarative worktree.junction_dirs."
            ),
            category="worktree",
            mutating=True,
            input_schema=(
                InputParamSpec(name="repo_root", param_type="str", required=False, default=""),
                InputParamSpec(name="branch", param_type="str", required=True),
                InputParamSpec(name="worktree_path", param_type="str", required=True),
                InputParamSpec(name="base", param_type="str", required=False, default="origin/main"),
                InputParamSpec(name="reason", param_type="str", required=False, default=""),
                InputParamSpec(name="junction_dirs", param_type="list", required=False, default=[]),
                InputParamSpec(name="existing_branch", param_type="bool", required=False, default=False),
                InputParamSpec(name="dry_run", param_type="bool", required=False, default=False),
            ),
            preconditions=(
                SkillCondition(name="branch_non_empty", field_path="inputs.branch", operator="non_empty"),
                SkillCondition(
                    name="worktree_path_non_empty",
                    field_path="inputs.worktree_path",
                    operator="non_empty",
                ),
            ),
            steps=(
                SmartScriptStep(
                    step_index=0,
                    step_kind="python_callable",
                    modality="cli",
                    action="fleet.worktree_forge",
                    params={
                        "repo_root": "{{repo_root}}",
                        "branch": "{{branch}}",
                        "worktree_path": "{{worktree_path}}",
                        "base": "{{base}}",
                        "reason": "{{reason}}",
                        "junction_dirs": "{{junction_dirs}}",
                        "existing_branch": "{{existing_branch}}",
                        "dry_run": "{{dry_run}}",
                    },
                ),
            ),
            postconditions=(
                SkillCondition(name="worktree_ok", field_path="outputs.ok", operator="equals", expected=True),
            ),
            default_flag_hints={"--worktree-path": "--path"},
        ),
        "issue-and-link": FleetScriptSpec(
            skill_id="issue-and-link",
            workflow_name="Fleet Issue And Link",
            description=(
                "Create a GitHub issue via gh (shell=False) and optionally link it as a native "
                "sub-issue to a parent epic via fractalpus board link."
            ),
            category="board",
            mutating=True,
            input_schema=(
                InputParamSpec(name="repo_root", param_type="str", required=True),
                InputParamSpec(name="repo", param_type="str", required=False, default=""),
                InputParamSpec(name="title", param_type="str", required=True),
                InputParamSpec(name="body", param_type="str", required=False, default=""),
                InputParamSpec(name="labels", param_type="list", required=False, default=[]),
                InputParamSpec(name="parent_epic", param_type="str", required=False, default=""),
                InputParamSpec(name="dry_run", param_type="bool", required=False, default=False),
            ),
            preconditions=(
                SkillCondition(name="repo_root_non_empty", field_path="inputs.repo_root", operator="non_empty"),
                SkillCondition(name="title_non_empty", field_path="inputs.title", operator="non_empty"),
            ),
            steps=(
                SmartScriptStep(
                    step_index=0,
                    step_kind="python_callable",
                    modality="cli",
                    action="fleet.issue_and_link",
                    params={
                        "repo_root": "{{repo_root}}",
                        "repo": "{{repo}}",
                        "title": "{{title}}",
                        "body": "{{body}}",
                        "labels": "{{labels}}",
                        "parent_epic": "{{parent_epic}}",
                        "dry_run": "{{dry_run}}",
                    },
                ),
            ),
            postconditions=(
                SkillCondition(name="issue_ok", field_path="outputs.ok", operator="equals", expected=True),
            ),
            default_flag_hints={"--labels": "--label"},
        ),
        "worktree-and-bus-hygiene": FleetScriptSpec(
            skill_id="worktree-and-bus-hygiene",
            workflow_name="Fleet Worktree And Bus Hygiene",
            description=(
                "Run fractalpus bus tidy alongside safe git worktree list audit and "
                "stale worktree prune (dry-run by default)."
            ),
            category="hygiene",
            mutating=False,
            input_schema=(
                InputParamSpec(name="repo_root", param_type="str", required=True),
                InputParamSpec(name="unpin_non_l0", param_type="bool", required=False, default=False),
                InputParamSpec(name="archive_done", param_type="bool", required=False, default=False),
                InputParamSpec(name="prune_worktrees", param_type="bool", required=False, default=False),
                InputParamSpec(name="dry_run", param_type="bool", required=False, default=False),
            ),
            preconditions=(
                SkillCondition(name="repo_root_non_empty", field_path="inputs.repo_root", operator="non_empty"),
            ),
            steps=(
                SmartScriptStep(
                    step_index=0,
                    step_kind="python_callable",
                    modality="cli",
                    action="fleet.worktree_and_bus_hygiene",
                    params={
                        "repo_root": "{{repo_root}}",
                        "unpin_non_l0": "{{unpin_non_l0}}",
                        "archive_done": "{{archive_done}}",
                        "prune_worktrees": "{{prune_worktrees}}",
                        "dry_run": "{{dry_run}}",
                    },
                ),
            ),
            postconditions=(
                SkillCondition(name="hygiene_ok", field_path="outputs.ok", operator="equals", expected=True),
            ),
            default_flag_hints={"--prune": "--prune-worktrees"},
        ),
        "roadmap-replenish": FleetScriptSpec(
            skill_id="roadmap-replenish",
            workflow_name="Fleet Roadmap Replenish",
            description=(
                "Check open issue runway and emit deterministic fractalpus board and "
                "reopen-radar summaries ($0 local steps)."
            ),
            category="roadmap",
            mutating=False,
            input_schema=(
                InputParamSpec(name="repo_root", param_type="str", required=True),
                InputParamSpec(name="repo", param_type="str", required=False, default=""),
                InputParamSpec(name="limit", param_type="int", required=False, default=20),
                InputParamSpec(name="include_reopen_radar", param_type="bool", required=False, default=True),
                InputParamSpec(name="dry_run", param_type="bool", required=False, default=False),
            ),
            preconditions=(
                SkillCondition(name="repo_root_non_empty", field_path="inputs.repo_root", operator="non_empty"),
            ),
            steps=(
                SmartScriptStep(
                    step_index=0,
                    step_kind="python_callable",
                    modality="cli",
                    action="fleet.roadmap_replenish",
                    params={
                        "repo_root": "{{repo_root}}",
                        "repo": "{{repo}}",
                        "limit": "{{limit}}",
                        "include_reopen_radar": "{{include_reopen_radar}}",
                        "dry_run": "{{dry_run}}",
                    },
                ),
            ),
            postconditions=(
                SkillCondition(name="roadmap_ok", field_path="outputs.ok", operator="equals", expected=True),
            ),
            default_flag_hints={"--radar": "--include-reopen-radar"},
        ),
        "live-dogfood-crucible": FleetScriptSpec(
            skill_id="live-dogfood-crucible",
            workflow_name="Fleet Live Dogfood Crucible",
            description=(
                "Run the fast core live-verification smoke suite (--version, doctor --json, "
                "autopilot status, cascade report --json, smartscripts list) and emit a structured receipt."
            ),
            category="verification",
            mutating=False,
            input_schema=(
                InputParamSpec(name="repo_root", param_type="str", required=True),
                InputParamSpec(name="dry_run", param_type="bool", required=False, default=False),
            ),
            preconditions=(
                SkillCondition(name="repo_root_non_empty", field_path="inputs.repo_root", operator="non_empty"),
            ),
            steps=(
                SmartScriptStep(
                    step_index=0,
                    step_kind="python_callable",
                    modality="cli",
                    action="fleet.live_dogfood_crucible",
                    params={
                        "repo_root": "{{repo_root}}",
                        "dry_run": "{{dry_run}}",
                    },
                ),
            ),
            postconditions=(
                SkillCondition(name="crucible_ok", field_path="outputs.ok", operator="equals", expected=True),
            ),
            default_flag_hints={},
        ),
        "release-verify-upgrade": FleetScriptSpec(
            skill_id="release-verify-upgrade",
            workflow_name="Fleet Release Verify Upgrade",
            description=(
                "Verify published GitHub Release tag/assets, run upgrade --local-main -y "
                "--non-interactive --skip-native, and verify post-upgrade CLI version with zero RuntimeWarnings."
            ),
            category="release",
            mutating=True,
            input_schema=(
                InputParamSpec(name="repo_root", param_type="str", required=True),
                InputParamSpec(name="tag", param_type="str", required=False, default=""),
                InputParamSpec(name="repo", param_type="str", required=False, default=""),
                InputParamSpec(name="run_upgrade", param_type="bool", required=False, default=True),
                InputParamSpec(name="dry_run", param_type="bool", required=False, default=False),
            ),
            preconditions=(
                SkillCondition(name="repo_root_non_empty", field_path="inputs.repo_root", operator="non_empty"),
            ),
            steps=(
                SmartScriptStep(
                    step_index=0,
                    step_kind="python_callable",
                    modality="cli",
                    action="fleet.release_verify_upgrade",
                    params={
                        "repo_root": "{{repo_root}}",
                        "tag": "{{tag}}",
                        "repo": "{{repo}}",
                        "run_upgrade": "{{run_upgrade}}",
                        "dry_run": "{{dry_run}}",
                    },
                ),
            ),
            postconditions=(
                SkillCondition(name="release_verify_ok", field_path="outputs.ok", operator="equals", expected=True),
            ),
            default_flag_hints={"--no-upgrade": "--run-upgrade=false"},
        ),
    }


def _build_catalog() -> dict[str, FleetScriptSpec]:
    raw_packs = load_declarative_packs_in_category("fleet")
    builtin_specs = _build_fleet_specs()
    catalog: dict[str, FleetScriptSpec] = {}
    for skill_id in FLEET_SKILL_IDS:
        if skill_id in raw_packs:
            catalog[skill_id] = _spec_from_manifest(raw_packs[skill_id])
        elif skill_id in builtin_specs:
            catalog[skill_id] = builtin_specs[skill_id]
    for skill_id, data in raw_packs.items():
        if skill_id not in catalog:
            catalog[skill_id] = _spec_from_manifest(data)
    return catalog


_CATALOG: dict[str, FleetScriptSpec] | None = None


def _get_catalog() -> dict[str, FleetScriptSpec]:
    global _CATALOG
    if _CATALOG is None:
        _CATALOG = _build_catalog()
    return _CATALOG


def get_fleet_catalog() -> dict[str, FleetScriptSpec]:
    """Return a copy of the Fleet-Ops catalog."""
    return dict(_get_catalog())


def get_fleet_spec(skill_id: str) -> FleetScriptSpec:
    """Return the ``FleetScriptSpec`` for ``skill_id`` or raise ``KeyError``."""
    catalog = _get_catalog()
    if skill_id not in catalog:
        raise KeyError(f"Unknown fleet skill_id: {skill_id!r}")
    return catalog[skill_id]


def _build_fleet_manifest_with_timestamp(
    skill_id: str,
    *,
    version: int = 1,
    compiled_at_utc: str | None = None,
) -> tuple[SmartScriptManifest, str]:
    spec = get_fleet_spec(skill_id)
    script_filename = f"v{int(version)}_script.py"
    manifest = SmartScriptManifest(
        skill_id=spec.skill_id,
        workflow_name=spec.workflow_name,
        version=int(version),
        schema_version=FLEET_OPS_SCHEMA_VERSION,
        manifest_schema_version=FLEET_OPS_SCHEMA_VERSION,
        fractalpus_version_compat=DEFAULT_FRACTALPUS_VERSION_COMPAT,
        input_schema=list(spec.input_schema),
        preconditions=list(spec.preconditions),
        steps=copy.deepcopy(list(spec.steps)),
        postconditions=list(spec.postconditions),
        source_trajectory_ids=[f"fleet:{spec.skill_id}:v{int(version)}"],
        provenance="seeded",
        verified_run_count=0,
        enabled=True,
        compiled_at_utc=compiled_at_utc if compiled_at_utc is not None else _utc_now_iso(),
        script_filename=script_filename,
    )
    script_source = generate_script_source(manifest)
    manifest.script_sha256 = _sha256_hex(script_source)
    manifest.manifest_sha256 = manifest.compute_sha256()
    return manifest, script_source


def build_fleet_manifest(skill_id: str, *, version: int = 1) -> tuple[SmartScriptManifest, str]:
    """Build and SHA-256-seal a ``SmartScriptManifest`` and its standalone script source."""
    return _build_fleet_manifest_with_timestamp(skill_id, version=version)


def _seed_manifest_payload(manifest: SmartScriptManifest) -> dict[str, Any]:
    # Runtime uses the optional provenance field for execution events, where
    # only live_execution and synthetic_test are valid. Keep seed status
    # separate and seal against the exact representation the loader reads.
    payload = manifest.to_dict()
    payload.pop("provenance")
    payload["seed_status"] = "seeded_unverified"
    payload["manifest_sha256"] = SmartScriptManifest.from_dict(payload).compute_sha256()
    return payload


def _is_v1_manifest_up_to_date(
    existing: SmartScriptManifest,
    script_path: Path,
    skill_id: str,
) -> bool:
    if int(existing.version) != 1:
        return False
    if existing.schema_version != FLEET_OPS_SCHEMA_VERSION:
        return False
    if existing.manifest_schema_version != FLEET_OPS_SCHEMA_VERSION:
        return False
    ok, _reason = existing.verify_integrity(script_path)
    if not ok:
        return False
    expected_manifest, _expected_source = _build_fleet_manifest_with_timestamp(
        skill_id,
        version=1,
        compiled_at_utc=existing.compiled_at_utc,
    )
    return (
        existing.manifest_sha256 == _seed_manifest_payload(expected_manifest)["manifest_sha256"]
        and existing.script_sha256 == expected_manifest.script_sha256
    )


_SKILL_LOCKS_GUARD = threading.Lock()
_SKILL_LOCKS: dict[tuple[str, str], threading.Lock] = {}


def _get_skill_lock(store_dir: Path, skill_id: str) -> threading.Lock:
    key = (str(store_dir.resolve()), skill_id)
    with _SKILL_LOCKS_GUARD:
        lock = _SKILL_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _SKILL_LOCKS[key] = lock
        return lock


def materialize_fleet_skill(
    skill_id: str,
    store_dir: Path | str,
    *,
    overwrite: bool = False,
    refresh_if_stale: bool = False,
    auto_enable_verified: bool | None = None,
) -> tuple[SmartScriptManifest, Path, Path]:
    """Atomically materialize ``v1_script.py``, ``v1.manifest.json``, and ``active.json``.

    When ``overwrite=False`` and ``refresh_if_stale=True``:
    - Custom ``v2+`` active versions are preserved. Unresolved versions raise.
    - Up-to-date ``v1`` manifests are left untouched (no rewrite, ``mtime_ns`` preserved).
    - Refresh retains operator controls, health counters and rollback history.
    """
    manifest, manifest_path, script_path, _ = _materialize_fleet_skill(
        skill_id,
        Path(store_dir),
        overwrite=overwrite,
        refresh_if_stale=refresh_if_stale,
        auto_enable_verified=(
            (not refresh_if_stale) if auto_enable_verified is None else bool(auto_enable_verified)
        ),
    )
    return manifest, manifest_path, script_path


def _materialize_fleet_skill(
    skill_id: str,
    store_dir: Path,
    *,
    overwrite: bool,
    refresh_if_stale: bool,
    auto_enable_verified: bool = True,
) -> tuple[SmartScriptManifest, Path, Path, bool]:
    """Return the artifacts and whether this call installed or refreshed them."""
    get_fleet_spec(skill_id)
    skill_dir = store_dir / skill_id
    manifest_path = skill_dir / "v1.manifest.json"
    script_path = skill_dir / "v1_script.py"
    active_path = skill_dir / "active.json"

    with _get_skill_lock(store_dir, skill_id):
        existing = None
        if not overwrite and (active_path.exists() or any(skill_dir.glob("v*.manifest.json"))):
            # Resolve the same version as runtime, including stores without a pointer.
            store = SmartScriptStore(store_dir, include_builtin=False)
            try:
                if active_path.exists():
                    active = json.loads(active_path.read_text(encoding="utf-8"))
                    if not isinstance(active, dict) or active.get("skill_id", skill_id) != skill_id:
                        raise ValueError("invalid active pointer")
                    raw_version = active.get("active_version")
                    if not str(raw_version).isdigit():
                        raise ValueError("invalid active version")
                    version = int(raw_version)
                else:
                    version = store.get_active_version(skill_id)
                existing, current_path, current_script = store.load_manifest(skill_id, version)
                if version < 1 or existing.skill_id != skill_id or existing.version != version:
                    raise ValueError("active manifest identity mismatch")
                if version > 1:
                    valid, reason = existing.verify_integrity(current_script)
                    if not valid:
                        raise ValueError(reason)
                    return existing, current_path, current_script, False
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                raise ValueError(f"Cannot resolve active fleet skill {skill_id}: {exc}") from exc

            has_operator_hold = bool(existing.rollback_disabled) or bool(
                (existing.rollback_reason or "").strip()
            )
            if not refresh_if_stale or _is_v1_manifest_up_to_date(existing, script_path, skill_id):
                if (
                    auto_enable_verified
                    and not existing.enabled
                    and not has_operator_hold
                    and not existing.degraded
                ):
                    with _health_lock(skill_dir):
                        locked_state, _, _ = _health_snapshot(skill_dir, version)
                        if locked_state not in (
                            "retired",
                            "quarantined",
                            "invalid",
                            "degraded",
                            "stale_version",
                        ):
                            try:
                                locked_manifest, _, locked_script = store.load_manifest(
                                    skill_id, version
                                )
                                locked_ok, _ = locked_manifest.verify_integrity(locked_script)
                                raw_manifest = json.loads(
                                    current_path.read_text(encoding="utf-8")
                                )
                            except (OSError, ValueError, UnicodeDecodeError):
                                locked_ok = False
                                raw_manifest = None
                            if (
                                locked_ok
                                and not locked_manifest.degraded
                                and not locked_manifest.enabled
                                and isinstance(raw_manifest, dict)
                                and not raw_manifest.get("rollback_disabled")
                                and not str(raw_manifest.get("rollback_reason") or "").strip()
                            ):
                                raw_manifest["enabled"] = True
                                _atomic_write_json(current_path, raw_manifest)
                                try:
                                    refresh_capability_index(store_dir)
                                except (OSError, ValueError, RuntimeError) as exc:
                                    logger.warning(
                                        "refresh_capability_index failed for %s: %s",
                                        store_dir,
                                        exc,
                                    )
                                existing.enabled = True
                                return existing, current_path, current_script, True
                return existing, current_path, current_script, False

        manifest, script_source = build_fleet_manifest(skill_id, version=1)
        if existing is not None:
            # These mutable fields are deliberately outside the compiler's seal.
            with _health_lock(skill_dir):
                cur_state, _, _ = _health_snapshot(skill_dir, int(existing.version))
                try:
                    locked_existing, _, locked_script = store.load_manifest(
                        skill_id, int(existing.version)
                    )
                    existing_integrity_ok, _existing_reason = locked_existing.verify_integrity(
                        locked_script
                    )
                except (OSError, ValueError, UnicodeDecodeError):
                    locked_existing = existing
                    existing_integrity_ok = False
                has_operator_hold = bool(locked_existing.rollback_disabled) or bool(
                    (locked_existing.rollback_reason or "").strip()
                )
                if (
                    auto_enable_verified
                    and not locked_existing.enabled
                    and existing_integrity_ok
                    and not has_operator_hold
                    and cur_state
                    not in ("retired", "quarantined", "invalid", "degraded", "stale_version")
                    and not locked_existing.degraded
                ):
                    manifest.enabled = True
                else:
                    manifest.enabled = locked_existing.enabled
                manifest.rollback_disabled = locked_existing.rollback_disabled
                manifest.rollback_reason = locked_existing.rollback_reason
                if overwrite:
                    manifest.degraded = False
                    manifest.consecutive_failures = 0
                else:
                    manifest.degraded = locked_existing.degraded
                    manifest.consecutive_failures = locked_existing.consecutive_failures
                _atomic_write_text(script_path, script_source)
                payload = _seed_manifest_payload(manifest)
                _atomic_write_json(manifest_path, payload)
        else:
            _atomic_write_text(script_path, script_source)
            payload = _seed_manifest_payload(manifest)
            _atomic_write_json(manifest_path, payload)
        if overwrite or not active_path.exists():
            with _health_lock(skill_dir):
                active_payload: dict[str, Any] = {
                    "skill_id": skill_id,
                    "active_version": 1,
                    "consecutive_failures": 0,
                }
                sync_health_record_fields(active_payload, "healthy", skill_id=skill_id)
                _atomic_write_json(active_path, active_payload)
                health_path = skill_dir / "health.json"
                if overwrite and health_path.is_file():
                    try:
                        health_data = _read_state_file(health_path)
                    except (OSError, ValueError):
                        health_data = {}
                    sync_health_record_fields(health_data, "healthy", skill_id=skill_id)
                    health_data.update(
                        {
                            "version": 1,
                            "consecutive_failures": 0,
                            "transient_failures": 0,
                            "structural_failures": 0,
                            "cooling_until_utc": "",
                            "half_open_probe": False,
                            "last_recovery_utc": _utc_now_iso(),
                        }
                    )
                    versions_map = health_data.get("versions")
                    if isinstance(versions_map, dict):
                        v1_entry = versions_map.get("1")
                        if not isinstance(v1_entry, dict):
                            v1_entry = {}
                        v1_entry["consecutive_failures"] = 0
                        v1_entry["degraded"] = False
                        versions_map["1"] = v1_entry
                    _atomic_write_json(health_path, health_data)
                if overwrite:
                    try:
                        refresh_capability_index(store_dir)
                    except (OSError, ValueError, RuntimeError) as exc:
                        logger.warning(
                            "refresh_capability_index failed for %s: %s",
                            store_dir,
                            exc,
                        )
        return SmartScriptManifest.from_dict(payload), manifest_path, script_path, True


def materialize_fleet_scripts(
    store_dir: Path | str,
    *,
    skill_id: str | None = None,
    skill_ids: Sequence[str] | None = None,
    overwrite: bool = False,
    refresh_if_stale: bool = False,
    auto_enable_verified: bool | None = None,
) -> dict[str, dict[str, Any]]:
    """Materialize all (or selected) fleet SmartScripts into ``store_dir``."""
    if skill_id is not None and skill_ids is not None:
        raise ValueError("Pass either skill_id or skill_ids, not both")
    if skill_id is not None:
        targets = [skill_id]
    elif skill_ids is not None:
        targets = list(skill_ids)
    else:
        targets = list(FLEET_SKILL_IDS)
    effective_auto_enable = (
        (not refresh_if_stale) if auto_enable_verified is None else bool(auto_enable_verified)
    )
    summary: dict[str, dict[str, Any]] = {}
    for sid in targets:
        manifest, manifest_path, script_path, changed = _materialize_fleet_skill(
            sid,
            Path(store_dir),
            overwrite=overwrite,
            refresh_if_stale=refresh_if_stale,
            auto_enable_verified=effective_auto_enable,
        )
        summary[sid] = {
            "changed": changed,
            "enabled": manifest.enabled and not manifest.rollback_disabled and not manifest.degraded,
            "version": manifest.version,
            "manifest_path": str(manifest_path),
            "script_path": str(script_path),
            "manifest_sha256": manifest.manifest_sha256,
            "script_sha256": manifest.script_sha256,
        }
    return summary


# ---------------------------------------------------------------------------
# Deterministic 0-token repair strategy
# ---------------------------------------------------------------------------


def build_fleet_repair_callback(
    flag_hints: dict[str, str] | None = None,
) -> RepairStrategy:
    """Return a deterministic 0-token ``RepairStrategy`` for drifted flags, timeouts, and retries."""
    merged_hints: dict[str, str] = {}
    for spec in _get_catalog().values():
        merged_hints.update(spec.default_flag_hints)
    if flag_hints:
        merged_hints.update(flag_hints)

    def _repair(ctx: StepFailureContext, manifest: SmartScriptManifest) -> RepairProposal | None:
        return propose_deterministic_repair(
            ctx,
            flag_hints=merged_hints,
            strategy_name="fleet_deterministic_repair",
        )

    return _repair


# ---------------------------------------------------------------------------
# Guarded execution entrypoint
# ---------------------------------------------------------------------------


def heal_fleet_scripts(
    repo_root: Path | str,
    *,
    store_dir: Path | str | None = None,
    heal: bool = True,
) -> dict[str, Any]:
    """Run deterministic SmartScriptCanary recovery across the built-in fleet skills."""
    from fractalpus.smartscripts.canary import run_smartscript_canary

    return run_smartscript_canary(
        repo_root,
        store_dir=store_dir,
        heal=heal,
        skill_ids=FLEET_SKILL_IDS,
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
    materialize_fleet_skill(skill_id, store_dir, overwrite=False)

    effective_inputs: dict[str, Any] = dict(inputs or {})
    if sandbox is not None:
        resolved_sandbox = Path(sandbox).resolve()
        if "repo_root" in effective_inputs and effective_inputs["repo_root"]:
            if Path(effective_inputs["repo_root"]).resolve() != resolved_sandbox:
                raise ValueError(
                    f"repo_root {effective_inputs['repo_root']!r} conflicts with sandbox {str(resolved_sandbox)!r}"
                )
        effective_inputs["repo_root"] = str(resolved_sandbox)
    effective_dry_run = bool(dry_run) or (effective_inputs.get("dry_run") is True)
    if effective_dry_run or "dry_run" not in effective_inputs:
        effective_inputs["dry_run"] = effective_dry_run

    healer = (
        SelfHealingEngine(
            repair_callback=build_fleet_repair_callback(flag_hints),
            flag_hints=flag_hints,
        )
        if auto_heal
        else None
    )
    runtime = SmartScriptRuntime(
        store_dir=store_dir,
        callable_registry=get_fleet_callable_registry(),
        healer=healer,
    )
    return runtime.run(
        skill_id,
        effective_inputs,
        version=version,
        auto_heal=auto_heal,
        dry_run=effective_dry_run,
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
    dispatcher = UnifiedSmartScriptDispatcher(store_dir=store_dir)
    return dispatcher.run(
        pack_id,
        inputs,
        dry_run=dry_run,
        persist_receipt=persist_receipt,
    )


def audit_fleet_pack_reachability(
    *,
    store_dir: Path | str = ".ops/smartscripts",
    receipt_log_path: Path | str | None = None,
) -> dict[str, Any]:
    """Audit active, runnable_dormant, broken, and quarantined SmartScript packs."""
    dispatcher = UnifiedSmartScriptDispatcher(
        store_dir=store_dir,
        receipt_log_path=receipt_log_path,
    )
    return dispatcher.audit_pack_reachability(receipt_log_path=receipt_log_path)
