"""Fleet-Ops execution cell: merge, CI, retire, shift-rebind, worktree, hygiene, dogfood, and release ops."""

from __future__ import annotations

import json
import math
import os
import random
import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from fractalpus.quorum_policy import FreshnessGate, FreshnessStatus
from fractalpus.smartscripts_cells.dag_and_fleet_helpers import (
    _classify_worktree_dirty_entries,
    _validate_repo_root,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "_ALLOWED_CI_CONCLUSIONS",
    "_ALREADY_MERGED_OR_WORKTREE_MARKERS",
    "_check_pr_ci_and_head",
    "_find_linked_worktrees_for_branch",
    "_fleet_ci_inspect_and_classify",
    "_fleet_ci_unblock_action",
    "_fleet_issue_and_link",
    "_fleet_live_dogfood_crucible",
    "_fleet_merge_cleanup_and_retire",
    "_fleet_merge_squash_and_pull",
    "_fleet_merge_validate_ci",
    "_fleet_release_verify_upgrade",
    "_fleet_retire_lane_and_prune",
    "_fleet_shift_rebind_and_retire",
    "_fleet_worktree_and_bus_hygiene",
    "_fleet_worktree_forge",
    "_inspect_pr_ci_and_head",
    "_is_transient_git_lock_error",
    "_remove_linked_worktrees_and_branch",
    "_run_cmd",
    "_run_git_ref_cmd_with_lock_retry",
]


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
        proc = subprocess.run(argv, check=False, **run_kwargs, **windows_silent_subprocess_kwargs(existing_flags))
        return int(proc.returncode), proc.stdout, proc.stderr
    except FileNotFoundError as exc:
        return 127, "", f"command not found: {exc}"
    except subprocess.TimeoutExpired as exc:
        return 124, "", f"command timed out after {timeout_s}s: {exc}"
    except OSError as exc:
        return 1, "", f"os error: {exc}"


_ALLOWED_CI_CONCLUSIONS = frozenset({"SUCCESS", "SKIPPED", "NEUTRAL"})
_ALREADY_MERGED_OR_WORKTREE_MARKERS: tuple[str, ...] = (
    "already merged",
    "was already merged",
    "cannot delete branch",
    "used by worktree",
    "checked out at",
)

_GIT_REF_LOCK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"unable to create\s+['\"][^'\"]*\.lock['\"]", re.IGNORECASE),
    re.compile(r"\.lock['\"]?\s*:\s*file exists", re.IGNORECASE),
    re.compile(r"cannot lock ref", re.IGNORECASE),
    re.compile(r"another git process seems to be running", re.IGNORECASE),
    re.compile(r"index\.lock", re.IGNORECASE),
)
_GIT_LOCK_RETRY_DEFAULT_ATTEMPTS = 5
_GIT_LOCK_RETRY_BASE_DELAY_S = 0.25
_GIT_LOCK_RETRY_MAX_DELAY_S = 2.0


def _is_transient_git_lock_error(stderr: str, stdout: str = "") -> bool:
    """Return True when git output indicates transient ref-lock or index.lock contention."""
    combined = f"{stderr or ''}\n{stdout or ''}"
    return any(pattern.search(combined) for pattern in _GIT_REF_LOCK_PATTERNS)


def _run_git_ref_cmd_with_lock_retry(
    argv: list[str],
    *,
    cwd: Path,
    run_cmd_fn: Callable[..., tuple[int, str, str]] | None = None,
    max_retries: int = _GIT_LOCK_RETRY_DEFAULT_ATTEMPTS,
    base_delay_s: float = _GIT_LOCK_RETRY_BASE_DELAY_S,
    max_delay_s: float = _GIT_LOCK_RETRY_MAX_DELAY_S,
    sleep_fn: Callable[[float], None] | None = None,
    jitter_fn: Callable[[float, float], float] | None = None,
) -> tuple[int, str, str, int]:
    """Run a git ref-updating command with bounded exponential jittered retry on lock errors.

    Returns ``(returncode, stdout, stderr, retries_used)``.
    Genuine non-lock errors fail closed immediately on attempt 1 with ``retries_used == 0``.
    """
    _rcmd = run_cmd_fn or _run_cmd
    _sleep = sleep_fn if sleep_fn is not None else time.sleep
    _jitter = jitter_fn if jitter_fn is not None else random.uniform
    allowed_retries = max(0, int(max_retries))
    retries_used = 0

    while True:
        rc, out, err_txt = _rcmd(argv, cwd=cwd)
        if rc == 0:
            return rc, out, err_txt, retries_used
        if not _is_transient_git_lock_error(err_txt, out):
            return rc, out, err_txt, retries_used
        if retries_used >= allowed_retries:
            return rc, out, err_txt, retries_used

        exp_delay = min(max_delay_s, base_delay_s * (2**retries_used))
        delay = _jitter(0.5 * exp_delay, exp_delay)
        if delay > 0:
            _sleep(delay)
        retries_used += 1


def _inspect_pr_ci_and_head(
    root: Path,
    pr_number: int,
    expected_head_sha: str = "",
    *,
    allow_merged: bool = False,
    run_cmd_fn: Callable[..., tuple[int, str, str]] | None = None,
) -> tuple[dict[str, Any] | None, str, dict[str, Any]]:
    """Query PR state, headRefName, headRefOid, and statusCheckRollup; fail closed on drift."""
    _rcmd = run_cmd_fn or _run_cmd
    rc, out, err_txt = _rcmd(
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
    *,
    run_cmd_fn: Callable[..., tuple[int, str, str]] | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Query PR headRefOid and statusCheckRollup; fail closed on drift or non-green checks."""
    err_res, head_ref_oid, _ = _inspect_pr_ci_and_head(
        root, pr_number, expected_head_sha, allow_merged=False,
        run_cmd_fn=run_cmd_fn,
    )
    return err_res, head_ref_oid


def _find_linked_worktrees_for_branch(
    root: Path,
    branch_name: str,
    *,
    run_cmd_fn: Callable[..., tuple[int, str, str]] | None = None,
) -> list[Path]:
    """Return non-main linked worktree paths currently holding ``branch_name``."""
    _rcmd = run_cmd_fn or _run_cmd
    branch = branch_name.strip()
    if not branch:
        return []
    rc, out, _ = _rcmd(["git", "worktree", "list", "--porcelain"], cwd=root)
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
    run_cmd_fn: Callable[..., tuple[int, str, str]] | None = None,
) -> tuple[list[str], list[str]]:
    """Safely remove clean, HEAD-verified linked worktrees holding ``branch_name``,
    then delete the local branch only when zero warnings occurred.

    Never invokes ``git worktree remove --force``.
    """
    _rcmd = run_cmd_fn or _run_cmd
    cleaned: list[str] = []
    warnings: list[str] = []
    expected = expected_head_sha.strip().lower()
    for wt_path in linked_worktrees:
        if not expected:
            warnings.append(
                f"worktree_unverified_head({wt_path}): missing expected/PR head SHA; preserving worktree"
            )
            continue

        rc_head, out_head, err_head = _rcmd(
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

        rc_st, out_st, err_st = _rcmd(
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

        rc_rm, out_rm, err_rm = _rcmd(["git", "worktree", "remove", str(wt_path)], cwd=root)
        if rc_rm == 0:
            cleaned.append(str(wt_path))
        else:
            warnings.append(f"worktree_remove({wt_path}): {err_rm or out_rm}")

    branch = branch_name.strip()
    if branch and not warnings:
        rc_br, out_br, err_br = _rcmd(["git", "branch", "-d", branch], cwd=root)
        if rc_br != 0 and "not found" not in (err_br or out_br).lower():
            warnings.append(f"branch_delete({branch}): {err_br or out_br}")
    return cleaned, warnings


_GH_ACTIONS_RUN_ID_RE = re.compile(r"/actions/runs/(\d+)")
_GHA_LOG_PREFIX_RE = re.compile(
    r"^(?:[^\t\r\n]*\t)*\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?\s+"
)
_GIT_REF_LINE_RE = re.compile(
    r"^(?:"
    r"\*\s+\[(?:new branch|new tag|new ref|updated|deleted|pruned|rejected)\]\s+"
    r"|From\s+(?:https?://|ssh://|git@|file://)"
    r"|\+?\s*[0-9a-f]{7,40}\.{2,3}[0-9a-f]{7,40}\s+\S+\s*->\s*\S+"
    r"|HEAD is now at\s+[0-9a-f]{7,40}\b"
    r"|Switched to (?:a new )?branch\s+"
    r"|branch\s+'.+'\s+set up to track\s+"
    r"|(?:[^\s]+\s+){0,3}->\s*origin/\S+\s*$"
    r")"
)
_FAILING_LINE_RE = re.compile(
    r"(?i)(error|failed|failure|exception|traceback|assertionerror|fatal|timeout|exit code [1-9])"
)


def _strip_git_ref_lines(log_text: str) -> str:
    """Drop git fetch/checkout ref-listing lines (including GHA timestamped lines)."""
    if not log_text:
        return ""
    kept: list[str] = []
    for raw_line in log_text.splitlines():
        stripped = _GHA_LOG_PREFIX_RE.sub("", raw_line).strip()
        if _GIT_REF_LINE_RE.match(stripped):
            continue
        kept.append(raw_line)
    return "\n".join(kept)


def _extract_failing_lines(log_text: str, *, limit: int = 20) -> list[str]:
    """Extract representative failing lines from CI log output."""
    if not log_text:
        return []
    hits: list[str] = []
    for raw_line in log_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _FAILING_LINE_RE.search(line):
            hits.append(line[:240])
            if len(hits) >= limit:
                break
    if not hits:
        tail = [ln.strip()[:240] for ln in log_text.splitlines() if ln.strip()]
        hits = tail[-min(limit, len(tail)) :]
    return hits


def _emit_triage_ledger_event(
    *,
    tier: str,
    triage_source: str,
    task: str,
    capability_id: str,
    cwd: Path | None = None,
    ledger_path: Path | None = None,
    model: str = "",
    cost_usd: float = 0.0,
) -> bool:
    """Emit an honest non-plumbing capability ledger receipt for a completed triage call."""
    target_ledger: Path | None = ledger_path
    if target_ledger is None and cwd is not None:
        ops_dir = cwd / ".ops"
        if ops_dir.is_dir():
            target_ledger = ops_dir / "capability_ledger.jsonl"
    if target_ledger is None:
        return False
    norm_tier = str(tier or "S0").strip().upper()
    if norm_tier not in {"S0", "S1", "S2"}:
        return False
    cap_id = (capability_id or task or "smartscript-triage").strip()
    try:
        from fractalpus.smartscripts.recorder import (
            PROVENANCE_LIVE,
            emit_capability_ledger_event,
        )

        detail: dict[str, Any] = {
            "tier": norm_tier,
            "triage_source": str(triage_source or ""),
            "task": str(task or ""),
            "workflow_class": "end_user",
        }
        if model:
            detail["model"] = str(model)
        if cost_usd > 0.0:
            detail["cost_usd"] = round(float(cost_usd), 6)
        emit_capability_ledger_event(
            target_ledger,
            capability_id=cap_id,
            state="effective",
            kind="smartscript",
            gear=norm_tier,
            pareto_usd_uplift=round(float(cost_usd), 6) if cost_usd > 0.0 else None,
            provenance=PROVENANCE_LIVE,
            detail=detail,
        )
        return True
    except (OSError, ValueError, TypeError, RuntimeError):
        return False


def _run_3gear_triage(
    *,
    task: str,
    context_text: str,
    fallback_summary: str,
    cwd: Path | None = None,
    prefer_s2: bool = False,
    capability_id: str = "",
    ledger_path: Path | None = None,
) -> dict[str, Any]:
    """Invoke S1 (Jev) / S2 (DeepSeek) triage when API keys are set; honestly fall back to S0.

    Emits a non-plumbing capability ledger receipt with the actual tier that succeeded
    (never emits ``tier="S2"`` when S2 is skipped, unavailable, or errors).
    """
    has_jev = bool(str(os.environ.get("JEV_API_KEY") or "").strip())
    has_openrouter = bool(str(os.environ.get("OPENROUTER_API_KEY") or "").strip())
    excerpt = (context_text or "")[:3500]
    s1_err = ""
    s2_err = ""
    s1_result: dict[str, Any] | None = None

    if has_jev and not (prefer_s2 and has_openrouter):
        try:
            from fractalpus.smartscripts.jev_s1_adapter import ask_s1_pack

            decision = ask_s1_pack(
                questions={
                    "is_flaky": {
                        "type": "noul",
                        "instruction": (
                            f"Task: {task}. Is this failure transient/flaky (network, timeout, rate limit) "
                            "rather than a deterministic code/test error?"
                        ),
                    }
                },
                context={"excerpt": excerpt, "task": task},
            )
            answers = getattr(decision, "answers", None) or (
                decision.get("answers") if isinstance(decision, dict) else {}
            )
            s1_result = {
                "tier": "S1",
                "triage_source": "jev_s1",
                "summary": fallback_summary,
                "s1_answers": answers if isinstance(answers, dict) else {},
            }
            if not prefer_s2:
                s1_result["ledger_recorded"] = _emit_triage_ledger_event(
                    tier="S1",
                    triage_source="jev_s1",
                    task=task,
                    capability_id=capability_id,
                    cwd=cwd,
                    ledger_path=ledger_path,
                )
                return s1_result
        except Exception as exc:  # noqa: BLE001
            s1_err = f"s1_error: {type(exc).__name__}: {exc}"

    if has_openrouter:
        try:
            from fractalpus.smartscripts.s2_providers.base import MultimodalS2Request
            from fractalpus.smartscripts.s2_providers.openrouter_floor import (
                OpenRouterFloorProvider,
            )

            provider = OpenRouterFloorProvider()
            if provider.is_available(cwd=cwd):
                req = MultimodalS2Request(
                    prompt=(
                        f"Task: {task}\n"
                        f"Provide a concise 1-2 sentence root-cause triage summary and next action:\n"
                        f"{excerpt}"
                    ),
                    repo_root=cwd,
                )
                resp = provider.invoke(req)
                if getattr(resp, "status", "") == "ok" and getattr(resp, "raw_text", "").strip():
                    model_name = str(getattr(resp, "model", "") or "")
                    cost_usd = float(getattr(resp, "cost_usd", 0.0) or 0.0)
                    ledger_recorded = _emit_triage_ledger_event(
                        tier="S2",
                        triage_source="openrouter_deepseek_s2",
                        task=task,
                        capability_id=capability_id,
                        cwd=cwd,
                        ledger_path=ledger_path,
                        model=model_name,
                        cost_usd=cost_usd,
                    )
                    return {
                        "tier": "S2",
                        "triage_source": "openrouter_deepseek_s2",
                        "summary": resp.raw_text.strip()[:500],
                        "model": model_name,
                        "cost_usd": cost_usd,
                        "ledger_recorded": ledger_recorded,
                    }
        except Exception as exc:  # noqa: BLE001
            s2_err = f"s2_error: {type(exc).__name__}: {exc}"

    if s1_result is not None:
        if s2_err:
            s1_result["fallback_note"] = s2_err
        s1_result["ledger_recorded"] = _emit_triage_ledger_event(
            tier="S1",
            triage_source="jev_s1",
            task=task,
            capability_id=capability_id,
            cwd=cwd,
            ledger_path=ledger_path,
        )
        return s1_result

    result: dict[str, Any] = {
        "tier": "S0",
        "triage_source": "s0_offline_fallback",
        "summary": fallback_summary,
    }
    errors = [e for e in (s1_err, s2_err) if e]
    if errors:
        result["fallback_note"] = "; ".join(errors)
    result["ledger_recorded"] = _emit_triage_ledger_event(
        tier="S0",
        triage_source="s0_offline_fallback",
        task=task,
        capability_id=capability_id,
        cwd=cwd,
        ledger_path=ledger_path,
    )
    return result


def _fleet_merge_validate_ci(
    *,
    repo_root: str,
    pr_number: int = 0,
    ci_status_file: str = "",
    expected_ci_status_sha256: str = "",
    expected_head_sha: str = "",
    dry_run: bool = False,
    run_cmd_fn: Callable[..., tuple[int, str, str]] | None = None,
    validate_repo_root_fn: Callable[..., tuple[Path | None, dict[str, Any] | None]] | None = None,
    inspect_pr_ci_and_head_fn: Callable[..., tuple[dict[str, Any] | None, str, dict[str, Any]]] | None = None,
    **_: Any,
) -> dict[str, Any]:
    _vrr = validate_repo_root_fn or _validate_repo_root
    root, err = _vrr(repo_root)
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
            "state": "DRY_RUN",
            "already_merged": False,
            "dry_run": True,
            "planned_actions": [
                f"gh pr view {pr_number} --json state,headRefName,headRefOid,statusCheckRollup"
            ],
        }

    if not isinstance(pr_number, int) or isinstance(pr_number, bool) or pr_number <= 0:
        return {
            "exit_code": 2,
            "ci_green": False,
            "pr_number": pr_number,
            "state": "UNKNOWN",
            "already_merged": False,
            "error": "missing_pr_number: provide a positive pr_number or ci_status_file",
            "dry_run": False,
        }

    if inspect_pr_ci_and_head_fn is not None:
        err_res, head_ref_oid, pr_meta = inspect_pr_ci_and_head_fn(
            root, pr_number, expected_head_sha, allow_merged=True
        )
    else:
        err_res, head_ref_oid, pr_meta = _inspect_pr_ci_and_head(
            root, pr_number, expected_head_sha, allow_merged=True, run_cmd_fn=run_cmd_fn
        )
    if err_res is not None:
        return err_res
    pr_state = str(pr_meta.get("state") or "").strip().upper()
    return {
        "exit_code": 0,
        "ci_green": True,
        "pr_number": pr_number,
        "state": pr_state,
        "head_ref_oid": head_ref_oid,
        "head_ref_name": pr_meta.get("head_ref_name", ""),
        "already_merged": pr_state == "MERGED",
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
    run_cmd_fn: Callable[..., tuple[int, str, str]] | None = None,
    validate_repo_root_fn: Callable[..., tuple[Path | None, dict[str, Any] | None]] | None = None,
    inspect_pr_ci_and_head_fn: Callable[..., tuple[dict[str, Any] | None, str, dict[str, Any]]] | None = None,
    find_linked_worktrees_fn: Callable[..., list[Path]] | None = None,
    remove_linked_worktrees_fn: Callable[..., tuple[list[str], list[str]]] | None = None,
    **_: Any,
) -> dict[str, Any]:
    _vrr = validate_repo_root_fn or _validate_repo_root
    _rcmd = run_cmd_fn or _run_cmd
    root, err = _vrr(repo_root)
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
        rc_local, out_local, err_local = _rcmd(["git", "rev-parse", "HEAD"], cwd=root)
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

    if inspect_pr_ci_and_head_fn is not None:
        err_res, pr_head_oid, pr_meta = inspect_pr_ci_and_head_fn(
            root, pr_number, expected_head_sha, allow_merged=True
        )
    else:
        err_res, pr_head_oid, pr_meta = _inspect_pr_ci_and_head(
            root, pr_number, expected_head_sha, allow_merged=True, run_cmd_fn=run_cmd_fn
        )
    if err_res is not None:
        return err_res

    head_ref_name = str(pr_meta.get("head_ref_name") or "").strip()
    already_merged = bool(pr_meta.get("already_merged", False))
    expected_wt_sha = expected_head_sha.strip() or head_sha.strip() or pr_head_oid
    resolved_head_sha = head_sha.strip() or pr_head_oid
    if not head_ref_name:
        linked_worktrees = []
    elif find_linked_worktrees_fn is not None:
        linked_worktrees = find_linked_worktrees_fn(root, head_ref_name)
    else:
        linked_worktrees = _find_linked_worktrees_for_branch(root, head_ref_name, run_cmd_fn=run_cmd_fn)
    cleaned_worktrees: list[str] = []
    cleanup_warnings: list[str] = []

    if already_merged:
        if linked_worktrees or head_ref_name:
            if remove_linked_worktrees_fn is not None:
                cleaned_worktrees, cleanup_warnings = remove_linked_worktrees_fn(
                    root,
                    head_ref_name,
                    linked_worktrees,
                    expected_head_sha=expected_wt_sha,
                )
            else:
                cleaned_worktrees, cleanup_warnings = _remove_linked_worktrees_and_branch(
                    root,
                    head_ref_name,
                    linked_worktrees,
                    expected_head_sha=expected_wt_sha,
                    run_cmd_fn=run_cmd_fn,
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
        rc, out, err_txt = _rcmd(merge_cmd, cwd=root)
        if rc != 0:
            combined = f"{err_txt}\n{out}".lower()
            if any(marker in combined for marker in _ALREADY_MERGED_OR_WORKTREE_MARKERS):
                # Confirm the PR is genuinely MERGED on GitHub before treating local cleanup as non-fatal.
                rc_v, out_v, _ = _rcmd(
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
                        _find_linked_worktrees_for_branch(root, head_ref_name, run_cmd_fn=run_cmd_fn)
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
                run_cmd_fn=run_cmd_fn,
            )

    local_pull_skipped_reason: str | None = None
    if skip_local_pull:
        local_pull_skipped_reason = "skip_local_pull_requested"
    else:
        rc_st, st_out, _err_st = _rcmd(["git", "status", "--porcelain"], cwd=root)
        if rc_st == 0 and st_out.strip():
            local_pull_skipped_reason = "dirty_worktree"
        else:
            rc_br, br_out, _err_br = _rcmd(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=root
            )
            cur_branch = br_out.strip()
            if rc_br == 0 and cur_branch and cur_branch != base_branch:
                local_pull_skipped_reason = f"non_main_branch:{cur_branch}"

    if local_pull_skipped_reason is not None:
        merged_sha = resolved_head_sha or expected_head_sha.strip() or head_sha.strip()
        if not merged_sha:
            rc_sha, sha_out, _err_sha = _rcmd(["git", "rev-parse", "HEAD"], cwd=root)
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

    rc_co, out_co, err_co, co_retries = _run_git_ref_cmd_with_lock_retry(
        ["git", "checkout", base_branch], cwd=root, run_cmd_fn=_rcmd
    )
    if rc_co != 0:
        return {
            "exit_code": rc_co,
            "error": err_co or out_co,
            "dry_run": False,
            "git_lock_retries": co_retries,
        }

    rc_pull, out_pull, err_pull, pull_retries = _run_git_ref_cmd_with_lock_retry(
        ["git", "pull", "--ff-only", "origin", base_branch], cwd=root, run_cmd_fn=_rcmd
    )
    total_lock_retries = co_retries + pull_retries
    if rc_pull != 0:
        return {
            "exit_code": rc_pull,
            "error": err_pull or out_pull,
            "dry_run": False,
            "git_lock_retries": total_lock_retries,
        }

    rc_sha, sha_out, err_sha = _rcmd(["git", "rev-parse", "HEAD"], cwd=root)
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
        "git_lock_retries": total_lock_retries,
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
    run_cmd_fn: Callable[..., tuple[int, str, str]] | None = None,
    validate_repo_root_fn: Callable[..., tuple[Path | None, dict[str, Any] | None]] | None = None,
    **_: Any,
) -> dict[str, Any]:
    _vrr = validate_repo_root_fn or _validate_repo_root
    _rcmd = run_cmd_fn or _run_cmd
    root, err = _vrr(repo_root)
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
    labels_stripped: list[Any] = []
    warnings: list[str] = []
    step_diagnostics: list[dict[str, Any]] = []
    for issue in issues:
        rc, out, err_txt = _rcmd(
            ["gh", "issue", "comment", str(issue), "--body", f"Merged in {merged_sha}"],
            cwd=root,
        )
        if rc != 0:
            msg = (err_txt or out or f"gh issue comment failed (exit_code={rc})").strip()
            step_diagnostics.append({"step": f"comment_issue_{issue}", "exit_code": rc, "error": msg})
            return {
                "exit_code": rc,
                "ok": False,
                "error": f"comment_issue_failed(#{issue}): {msg}",
                "commented_issues": commented_issues,
                "labels_stripped": labels_stripped,
                "failed_issue": issue,
                "step_diagnostics": step_diagnostics,
                "warnings": warnings,
                "dry_run": False,
            }
        commented_issues.append(issue)
        step_diagnostics.append({"step": f"comment_issue_{issue}", "exit_code": 0})

        rc_lbl, out_lbl, err_lbl = _rcmd(
            ["gh", "issue", "edit", str(issue), "--remove-label", "status:in-review"],
            cwd=root,
        )
        if rc_lbl == 0:
            labels_stripped.append(issue)
            step_diagnostics.append({"step": f"strip_label_{issue}", "exit_code": 0})
        else:
            lbl_msg = (err_lbl or out_lbl or "").strip()
            low_lbl = lbl_msg.lower()
            if (
                "not found" in low_lbl
                or "does not have" in low_lbl
                or "unknown label" in low_lbl
                or "label" in low_lbl
            ):
                warnings.append(f"strip_label_skipped(#{issue}): {lbl_msg}")
                step_diagnostics.append({"step": f"strip_label_{issue}", "exit_code": 0, "skipped": True, "detail": lbl_msg})
            else:
                warnings.append(f"strip_label_warning(#{issue}): {lbl_msg}")
                step_diagnostics.append({"step": f"strip_label_{issue}", "exit_code": rc_lbl, "detail": lbl_msg})

    forced_ephemeral_cleanup = False
    if worktree_path:
        wt_p = Path(worktree_path)
        if not wt_p.is_absolute():
            wt_p = root / wt_p
        if not wt_p.exists():
            step_diagnostics.append({"step": "remove_worktree", "exit_code": 0, "skipped": True, "detail": "worktree_already_removed"})
        else:
            rc_st, out_st, err_st = _rcmd(["git", "-C", str(wt_p), "status", "--porcelain"], cwd=root)
            if rc_st != 0:
                msg = (err_st or out_st or f"git status failed (exit_code={rc_st})").strip()
                step_diagnostics.append({"step": "worktree_status", "exit_code": rc_st, "error": msg})
                return {
                    "exit_code": rc_st,
                    "ok": False,
                    "error": f"worktree_status_failed({worktree_path}): {msg}",
                    "commented_issues": commented_issues,
                    "labels_stripped": labels_stripped,
                    "step_diagnostics": step_diagnostics,
                    "warnings": warnings,
                    "dry_run": False,
                }
            safe_ephemeral, unsafe_dirty = _classify_worktree_dirty_entries(out_st)
            if unsafe_dirty:
                msg = "refusing to remove worktree with unsafe dirty entries: " + ", ".join(unsafe_dirty)
                step_diagnostics.append({"step": "remove_worktree", "exit_code": 1, "error": msg})
                return {
                    "exit_code": 1,
                    "ok": False,
                    "error": msg,
                    "commented_issues": commented_issues,
                    "labels_stripped": labels_stripped,
                    "step_diagnostics": step_diagnostics,
                    "warnings": warnings,
                    "dry_run": False,
                }
            forced_ephemeral_cleanup = bool(safe_ephemeral)
            rm_cmd = (
                ["git", "worktree", "remove", "--force", worktree_path]
                if forced_ephemeral_cleanup
                else ["git", "worktree", "remove", worktree_path]
            )
            rc, out, err_txt = _rcmd(rm_cmd, cwd=root)
            if rc != 0:
                msg = (err_txt or out or f"git worktree remove failed (exit_code={rc})").strip()
                step_diagnostics.append({"step": "remove_worktree", "exit_code": rc, "error": msg})
                return {
                    "exit_code": rc,
                    "ok": False,
                    "error": f"worktree_remove_failed({worktree_path}): {msg}",
                    "commented_issues": commented_issues,
                    "labels_stripped": labels_stripped,
                    "step_diagnostics": step_diagnostics,
                    "warnings": warnings,
                    "dry_run": False,
                }
            if forced_ephemeral_cleanup:
                _rcmd(["git", "worktree", "prune"], cwd=root)
            step_diagnostics.append(
                {
                    "step": "remove_worktree",
                    "exit_code": 0,
                    "forced_ephemeral": forced_ephemeral_cleanup,
                    "ephemeral_entries": safe_ephemeral,
                }
            )
    if lane_id:
        clean_lane = str(lane_id).strip()
        if clean_lane.startswith("--conversation-id"):
            clean_lane = clean_lane[len("--conversation-id") :].strip()
        rc, out, err_txt = _rcmd(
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
            msg = (err_txt or out or f"bus retire failed (exit_code={rc})").strip()
            step_diagnostics.append({"step": "retire_lane", "exit_code": rc, "error": msg})
            return {
                "exit_code": rc,
                "ok": False,
                "error": f"retire_lane_failed({clean_lane}): {msg}",
                "commented_issues": commented_issues,
                "labels_stripped": labels_stripped,
                "step_diagnostics": step_diagnostics,
                "warnings": warnings,
                "dry_run": False,
            }
        step_diagnostics.append({"step": "retire_lane", "exit_code": 0, "lane_id": clean_lane})

    return {
        "exit_code": 0,
        "ok": True,
        "retired_lane": lane_id,
        "cleaned_worktree": worktree_path,
        "forced_ephemeral_cleanup": forced_ephemeral_cleanup,
        "commented_issues": commented_issues,
        "labels_stripped": labels_stripped,
        "warnings": warnings,
        "step_diagnostics": step_diagnostics,
        "dry_run": False,
    }


def _fleet_ci_inspect_and_classify(
    *,
    repo_root: str,
    pr_number: int = 0,
    run_id: str = "",
    log_path: str = "",
    dry_run: bool = False,
    run_cmd_fn: Callable[..., tuple[int, str, str]] | None = None,
    validate_repo_root_fn: Callable[..., tuple[Path | None, dict[str, Any] | None]] | None = None,
    **_: Any,
) -> dict[str, Any]:
    _vrr = validate_repo_root_fn or _validate_repo_root
    _rcmd = run_cmd_fn or _run_cmd
    root, err = _vrr(repo_root)
    if err:
        return err
    assert root is not None

    resolved_run_id = str(run_id or "").strip()
    pr_num = int(pr_number) if isinstance(pr_number, int) and not isinstance(pr_number, bool) else 0
    if isinstance(pr_number, str) and pr_number.strip().isdigit():
        pr_num = int(pr_number.strip())

    if dry_run:
        planned = (
            [f"gh run view {resolved_run_id} --log-failed"]
            if resolved_run_id
            else ([f"gh pr view {pr_num} --json statusCheckRollup"] if pr_num > 0 else ["inspect failed CI logs"])
        )
        return {
            "exit_code": 0,
            "ok": True,
            "run_id": resolved_run_id,
            "pr_number": pr_num,
            "classification": "dry_run_preview",
            "root_cause_summary": "dry_run preview (no gh call executed)",
            "failing_lines": [],
            "recommended_action": "rerun_with_pr_number_or_run_id",
            "tier": "S0",
            "triage_source": "s0_dry_run",
            "log_bytes": 0,
            "dry_run": True,
            "planned_actions": planned,
        }

    if not log_path and not resolved_run_id and pr_num <= 0:
        return {
            "exit_code": 2,
            "ok": False,
            "run_id": "",
            "pr_number": 0,
            "error": "missing_target: provide pr_number, run_id, or log_path for ci-unblock",
            "tier": "S0",
            "dry_run": False,
        }

    log_text = ""
    failed_checks: list[dict[str, str]] = []
    if log_path:
        lp = Path(log_path)
        if not lp.is_absolute():
            lp = root / lp
        if not lp.is_file():
            return {"exit_code": 1, "ok": False, "error": f"log_path not found: {lp}", "tier": "S0", "dry_run": False}
        log_text = lp.read_text(encoding="utf-8", errors="replace")
    else:
        if not resolved_run_id and pr_num > 0:
            rc_pr, out_pr, err_pr = _rcmd(
                ["gh", "pr", "view", str(pr_num), "--json", "statusCheckRollup,headRefName"],
                cwd=root,
            )
            if rc_pr != 0:
                return {
                    "exit_code": rc_pr,
                    "ok": False,
                    "pr_number": pr_num,
                    "error": f"gh pr view failed for PR #{pr_num}: {(err_pr or out_pr).strip()}",
                    "tier": "S0",
                    "dry_run": False,
                }
            try:
                pr_payload = json.loads(out_pr) if out_pr.strip() else {}
            except json.JSONDecodeError as exc:
                return {
                    "exit_code": 1,
                    "ok": False,
                    "pr_number": pr_num,
                    "error": f"invalid JSON from gh pr view #{pr_num}: {exc}",
                    "tier": "S0",
                    "dry_run": False,
                }
            rollup = pr_payload.get("statusCheckRollup") if isinstance(pr_payload, dict) else []
            for entry in rollup or []:
                if not isinstance(entry, dict):
                    continue
                conclusion = str(entry.get("conclusion") or "").strip().upper()
                status = str(entry.get("status") or "").strip().upper()
                if conclusion and conclusion not in _ALLOWED_CI_CONCLUSIONS:
                    name = str(entry.get("name") or entry.get("context") or "unknown")
                    details_url = str(entry.get("detailsUrl") or entry.get("targetUrl") or "")
                    failed_checks.append(
                        {"name": name, "status": status, "conclusion": conclusion, "details_url": details_url}
                    )
                    if not resolved_run_id:
                        m = _GH_ACTIONS_RUN_ID_RE.search(details_url)
                        if m:
                            resolved_run_id = m.group(1)

        if resolved_run_id:
            rc, out, err_txt = _rcmd(["gh", "run", "view", resolved_run_id, "--log-failed"], cwd=root)
            if rc != 0:
                return {
                    "exit_code": rc,
                    "ok": False,
                    "run_id": resolved_run_id,
                    "pr_number": pr_num,
                    "failed_checks": failed_checks,
                    "error": f"gh run view --log-failed failed for run {resolved_run_id}: {(err_txt or out).strip()}",
                    "tier": "S0",
                    "dry_run": False,
                }
            log_text = out
        elif failed_checks:
            log_text = "\n".join(
                f"{c['name']}: status={c['status']} conclusion={c['conclusion']} url={c['details_url']}"
                for c in failed_checks
            )

    filtered_log_text = _strip_git_ref_lines(log_text)
    lower = filtered_log_text.lower()
    flaky_markers = (
        "timeout",
        "timed out",
        "etimedout",
        "rate limit",
        "econnreset",
        "connection reset",
        "temporarily unavailable",
        "502 bad gateway",
        "503 service unavailable",
        "504 gateway timeout",
    )
    is_flaky = any(m in lower for m in flaky_markers)
    classification = "flaky" if is_flaky else "deterministic"
    failing_lines = _extract_failing_lines(filtered_log_text)
    fallback_summary = (
        f"{classification} failure ({len(failing_lines)} key line(s)): {failing_lines[0]}"
        if failing_lines
        else f"{classification} failure (no failing log lines captured)"
    )
    triage = _run_3gear_triage(
        task="ci-unblock root-cause triage",
        context_text="\n".join(failing_lines) or filtered_log_text[:3500],
        fallback_summary=fallback_summary,
        cwd=root,
        prefer_s2=(classification == "deterministic"),
        capability_id="ci-unblock",
    )

    return {
        "exit_code": 0,
        "ok": True,
        "run_id": resolved_run_id,
        "pr_number": pr_num,
        "classification": classification,
        "recommended_action": "gh run rerun --failed" if is_flaky else "fix_code_and_push",
        "root_cause_summary": str(triage.get("summary") or fallback_summary),
        "failing_lines": failing_lines,
        "failed_checks": failed_checks,
        "tier": str(triage.get("tier") or "S0"),
        "triage_source": str(triage.get("triage_source") or "s0_offline_fallback"),
        "log_bytes": len(log_text.encode("utf-8", errors="replace")),
        "dry_run": False,
    }


def _fleet_ci_unblock_action(
    *,
    repo_root: str,
    pr_number: int = 0,
    run_id: str = "",
    classification: str = "deterministic",
    root_cause_summary: str = "",
    tier: str = "S0",
    dry_run: bool = False,
    run_cmd_fn: Callable[..., tuple[int, str, str]] | None = None,
    validate_repo_root_fn: Callable[..., tuple[Path | None, dict[str, Any] | None]] | None = None,
    **_: Any,
) -> dict[str, Any]:
    _vrr = validate_repo_root_fn or _validate_repo_root
    _rcmd = run_cmd_fn or _run_cmd
    root, err = _vrr(repo_root)
    if err:
        return err
    assert root is not None

    clean_run_id = str(run_id or "").strip()
    pr_num = int(pr_number) if isinstance(pr_number, int) and not isinstance(pr_number, bool) else 0
    if isinstance(pr_number, str) and pr_number.strip().isdigit():
        pr_num = int(pr_number.strip())
    clean_class = str(classification or "deterministic").strip()
    clean_tier = str(tier or "S0").strip() or "S0"

    target_desc = clean_run_id or (f"PR #{pr_num}" if pr_num > 0 else "target")
    planned = (
        [f"gh run rerun {clean_run_id} --failed"]
        if clean_class == "flaky" and clean_run_id
        else [f"emit unblock diagnosis for {target_desc}"]
    )
    if dry_run:
        return {
            "exit_code": 0,
            "ok": True,
            "run_id": clean_run_id,
            "pr_number": pr_num,
            "classification": clean_class,
            "action_taken": "planned_only",
            "root_cause_summary": root_cause_summary or "dry_run preview",
            "tier": clean_tier,
            "dry_run": True,
            "planned_actions": planned,
        }

    if not clean_run_id and pr_num <= 0 and not root_cause_summary:
        return {
            "exit_code": 2,
            "ok": False,
            "error": "missing_target: provide pr_number or run_id for ci-unblock action",
            "tier": clean_tier,
            "dry_run": False,
        }

    if clean_class == "flaky" and clean_run_id:
        rc, out, err_txt = _rcmd(["gh", "run", "rerun", clean_run_id, "--failed"], cwd=root)
        if rc != 0:
            return {
                "exit_code": rc,
                "ok": False,
                "run_id": clean_run_id,
                "pr_number": pr_num,
                "error": (err_txt or out or f"gh run rerun failed (exit_code={rc})").strip(),
                "tier": clean_tier,
                "dry_run": False,
            }
        return {
            "exit_code": 0,
            "ok": True,
            "run_id": clean_run_id,
            "pr_number": pr_num,
            "classification": clean_class,
            "action_taken": "rerun_triggered",
            "root_cause_summary": root_cause_summary or f"Triggered rerun for flaky run {clean_run_id}",
            "tier": clean_tier,
            "dry_run": False,
        }

    return {
        "exit_code": 0,
        "ok": True,
        "run_id": clean_run_id,
        "pr_number": pr_num,
        "classification": clean_class,
        "action_taken": "deterministic_report_emitted",
        "root_cause_summary": root_cause_summary or f"Deterministic failure diagnosed for {clean_run_id or f'PR #{pr_num}'}",
        "tier": clean_tier,
        "dry_run": False,
    }


def _fleet_retire_lane_and_prune(
    *,
    repo_root: str,
    lane_id: str = "",
    worktree_path: str = "",
    force: bool = False,
    dry_run: bool = False,
    run_cmd_fn: Callable[..., tuple[int, str, str]] | None = None,
    validate_repo_root_fn: Callable[..., tuple[Path | None, dict[str, Any] | None]] | None = None,
    **_: Any,
) -> dict[str, Any]:
    _vrr = validate_repo_root_fn or _validate_repo_root
    _rcmd = run_cmd_fn or _run_cmd
    root, err = _vrr(repo_root)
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

    rc, out, err_txt = _rcmd(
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
            rc_st, out_st, err_st = _rcmd(["git", "status", "--porcelain"], cwd=wt_p)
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
                rc_up, out_up, _ = _rcmd(
                    ["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
                    cwd=wt_p,
                )
                if rc_up == 0 and out_up.strip():
                    upstream_ref = out_up.strip()
                    rc_cnt, out_cnt, _ = _rcmd(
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
                        rc_ref, _, _ = _rcmd(
                            ["git", "rev-parse", "--verify", candidate],
                            cwd=wt_p,
                        )
                        if rc_ref == 0:
                            existing_bases.append(candidate)
                    if existing_bases:
                        is_ancestor = False
                        for base_ref in existing_bases:
                            rc_anc, _, _ = _rcmd(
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
            rc_wt, out_wt, err_wt = _rcmd(remove_cmd, cwd=root)
            if rc_wt != 0:
                return {
                    "exit_code": rc_wt,
                    "error": err_wt or out_wt,
                    "retired_lane": clean_lane_id,
                    "worktree_cleaned": False,
                    "dry_run": False,
                }
            _rcmd(["git", "worktree", "prune"], cwd=root)
        wt_cleaned = not wt_p.exists()
    return {
        "exit_code": 0 if wt_cleaned else 1,
        "retired_lane": clean_lane_id,
        "worktree_cleaned": wt_cleaned,
        "forced_ephemeral_cleanup": forced_ephemeral_cleanup,
        "dry_run": False,
    }


def _fleet_issue_and_link(
    *,
    repo_root: str,
    repo: str = "",
    title: str = "",
    body: str = "",
    labels: list[Any] | None = None,
    parent_epic: int | str | None = None,
    dry_run: bool = False,
    run_cmd_fn: Callable[..., tuple[int, str, str]] | None = None,
    validate_repo_root_fn: Callable[..., tuple[Path | None, dict[str, Any] | None]] | None = None,
    **_: Any,
) -> dict[str, Any]:
    _vrr = validate_repo_root_fn or _validate_repo_root
    _rcmd = run_cmd_fn or _run_cmd
    root, err = _vrr(repo_root)
    if err:
        return err
    assert root is not None

    clean_title = str(title or "").strip()
    clean_repo = str(repo or "").strip()
    clean_body = str(body or "")
    lbls = [str(lbl).strip() for lbl in (labels or []) if str(lbl).strip()]
    epic_str = str(parent_epic).strip() if parent_epic not in (None, "", 0) else ""

    if not clean_title:
        if dry_run:
            return {
                "exit_code": 0,
                "ok": True,
                "dry_run": True,
                "repo": clean_repo,
                "title": "",
                "labels": lbls,
                "parent_epic": epic_str or None,
                "linked": False,
                "tier": "S0",
                "triage_source": "s0_dry_run",
                "note": "dry_run preview without title; pass title=... to create an issue",
                "planned_commands": [],
                "planned_actions": ["gh issue create --title <title> --body <body>"],
            }
        return {
            "exit_code": 2,
            "ok": False,
            "error": "title must be a non-empty string",
            "tier": "S0",
            "dry_run": False,
        }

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

    rc, out, err_txt = _rcmd(create_cmd, cwd=root)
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
        rc_link, out_link, err_link = _rcmd(link_cmd, cwd=root)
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

    triage = _run_3gear_triage(
        task="issue-and-link spec quality check",
        context_text=f"Title: {clean_title}\nLabels: {', '.join(lbls)}\nBody: {clean_body[:2000]}",
        fallback_summary=f"Issue spec valid (title={len(clean_title)} chars, body={len(clean_body)} chars)",
        cwd=root,
        capability_id="issue-and-link",
    )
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
        "tier": str(triage.get("tier") or "S0"),
        "triage_source": str(triage.get("triage_source") or "s0_offline_fallback"),
        "spec_quality_summary": str(triage.get("summary") or ""),
    }


def _fleet_worktree_and_bus_hygiene(
    repo_root: str = "",
    dry_run: bool = False,
    unpin_non_l0: bool = False,
    archive_done: bool = False,
    prune_worktrees: bool = False,
    run_cmd_fn: Callable[..., tuple[int, str, str]] | None = None,
    validate_repo_root_fn: Callable[..., tuple[Path | None, dict[str, Any] | None]] | None = None,
    **_extra: Any,
) -> dict[str, Any]:
    """Run ``fractalpus bus tidy`` plus safe git worktree audit/prune (``shell=False``)."""
    _vrr = validate_repo_root_fn or _validate_repo_root
    _rcmd = run_cmd_fn or _run_cmd
    root, err = _vrr(repo_root)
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

    rc_tidy, out_tidy, err_tidy = _rcmd(tidy_cmd, cwd=root)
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

    rc_list, out_list, err_list = _rcmd(wt_list_cmd, cwd=root)
    worktrees = [
        line.split(" ", 1)[1].strip()
        for line in out_list.splitlines()
        if line.startswith("worktree ")
    ]

    rc_prune, out_prune, err_prune = _rcmd(wt_prune_cmd, cwd=root)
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


def _fleet_live_dogfood_crucible(
    repo_root: str = "",
    dry_run: bool = False,
    run_cmd_fn: Callable[..., tuple[int, str, str]] | None = None,
    validate_repo_root_fn: Callable[..., tuple[Path | None, dict[str, Any] | None]] | None = None,
    **_extra: Any,
) -> dict[str, Any]:
    """Run the fast core live-verification smoke suite and emit a structured receipt."""
    _vrr = validate_repo_root_fn or _validate_repo_root
    _rcmd = run_cmd_fn or _run_cmd
    root, err = _vrr(repo_root)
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
        rc, out, err_txt = _rcmd(cmd, cwd=root)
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
    run_cmd_fn: Callable[..., tuple[int, str, str]] | None = None,
    validate_repo_root_fn: Callable[..., tuple[Path | None, dict[str, Any] | None]] | None = None,
    **_extra: Any,
) -> dict[str, Any]:
    """Verify GitHub Release tag/assets, run local-main upgrade, and verify zero RuntimeWarnings."""
    _vrr = validate_repo_root_fn or _validate_repo_root
    _rcmd = run_cmd_fn or _run_cmd
    root, err = _vrr(repo_root)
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

    rc_rel, out_rel, err_rel = _rcmd(release_cmd, cwd=root)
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
        rc_upg, out_upg, err_upg = _rcmd(upgrade_cmd, cwd=root)
        upgrade_info = {
            "skipped": False,
            "exit_code": rc_upg,
            "stdout_preview": out_upg.strip()[:400],
            "stderr_preview": err_upg.strip()[:400],
        }

    rc_ver, out_ver, err_ver = _rcmd(verify_cmd, cwd=root)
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


def _fleet_shift_rebind_and_retire(
    *,
    repo_root: str,
    old_shift_id: str = "",
    new_shift_id: str = "",
    dry_run: bool = False,
    run_cmd_fn: Callable[..., tuple[int, str, str]] | None = None,
    validate_repo_root_fn: Callable[..., tuple[Path | None, dict[str, Any] | None]] | None = None,
    has_active_shift_card_fn: Callable[[Path, str], bool] | None = None,
    **_: Any,
) -> dict[str, Any]:
    _vrr = validate_repo_root_fn or _validate_repo_root
    _rcmd = run_cmd_fn or _run_cmd
    if has_active_shift_card_fn is None:
        from fractalpus.smartscripts.fleet_cells.manifest_ops import (
            _has_active_shift_card as _default_has_active_shift_card,
        )
        has_active_shift_card_fn = _default_has_active_shift_card
    root, err = _vrr(repo_root)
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

    if not has_active_shift_card_fn(root, new_shift_id):
        return {"exit_code": 1, "error": f"cannot confirm active successor card for {new_shift_id}"}

    rc1, out1, err1 = _rcmd(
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
    if not has_active_shift_card_fn(root, new_shift_id):
        return {"exit_code": 1, "error": f"lost active successor card for {new_shift_id} after rebind"}

    rc2, out2, err2 = _rcmd(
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
    validate_repo_root_fn: Callable[..., tuple[Path | None, dict[str, Any] | None]] | None = None,
    **_: Any,
) -> dict[str, Any]:
    _vrr = validate_repo_root_fn or _validate_repo_root
    root_path: Path | None = None
    if repo_root:
        root_path, err = _vrr(repo_root)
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
