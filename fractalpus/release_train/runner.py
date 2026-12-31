# cli-only-intentional: reason=release_train runner is invoked by daemon_supervisor, dag_executor, and CLI entrypoints expiry=2027-06-30
"""Release train orchestration runner."""

from __future__ import annotations

import datetime
import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

from .behavioral_delta_gate import CommandRunner, run_behavioral_delta_gate
from .changelog import build_structured_changelog, render_markdown_changelog
from .ci_gate import CIStatus, StatusProvider, check_ci_status
from .clean_room_gate import run_clean_room_gate
from .git_history import (
    compute_next_version,
    find_latest_tag,
    get_head_sha,
    list_unreleased_commits,
    resolve_github_repo,
)
from .monotonic_ratchet_gate import run_monotonic_ratchet_gate
from .parity_hook import run_pre_tag_parity_gate
from .policy import ReleaseTrainPolicy, load_policy
from .post_cut_hook import run_post_cut_verification
from .precut_hard_gate import run_precut_hard_gate
from .receipts import (
    record_clean_micro_release,
    write_latest_notification,
    write_receipt,
)

REASON_READY = "ready"
REASON_BELOW_MIN_COMMITS = "below_min_commits"
REASON_COOLDOWN_ACTIVE = "cooldown_active"
REASON_CI_NOT_GREEN = "ci_not_green"
REASON_NO_UNRELEASED_COMMITS = "no_unreleased_commits"
REASON_PARITY_FAILED = "parity_failed"
REASON_BEHAVIORAL_DELTA_FAILED = "behavioral_delta_failed"
REASON_MONOTONIC_RATCHET_FAILED = "monotonic_ratchet_failed"
REASON_CLEAN_ROOM_FAILED = "clean_room_failed"
REASON_PRECUT_HARD_GATE_FAILED = "precut_hard_gate_failed"
REASON_DISABLED = "disabled"


def _parse_iso_ts(raw: str | None) -> datetime.datetime | None:
    if not raw:
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


def _evaluate_policy_state(
    repo_root: Path,
    *,
    policy: ReleaseTrainPolicy,
    branch: str,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    latest_tag, latest_sv, latest_tag_ts = find_latest_tag(
        repo_root,
        prefix=policy.tag_prefix,
    )
    commits = list_unreleased_commits(
        repo_root,
        since_tag=latest_tag,
        branch=branch,
    )
    head_sha = get_head_sha(repo_root, branch=branch)
    next_tag: str | None = None
    bump_kind: str | None = None
    if commits:
        next_tag, bump_kind = compute_next_version(
            latest_sv,
            commits,
            prefix=policy.tag_prefix,
        )

    current_time = now if now is not None else datetime.datetime.now(datetime.timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=datetime.timezone.utc)

    cooldown_remaining = 0
    if policy.cooldown_seconds > 0 and latest_tag_ts:
        tag_dt = _parse_iso_ts(latest_tag_ts)
        if tag_dt is not None:
            elapsed = (current_time - tag_dt).total_seconds()
            if elapsed < policy.cooldown_seconds:
                cooldown_remaining = int(policy.cooldown_seconds - elapsed)

    return {
        "repo_root": str(repo_root),
        "branch": branch,
        "head_sha": head_sha,
        "latest_tag": latest_tag,
        "latest_version": str(latest_sv) if latest_sv is not None else None,
        "latest_tag_timestamp": latest_tag_ts,
        "unreleased_commit_count": len(commits),
        "commits": commits,
        "next_tag": next_tag,
        "bump_kind": bump_kind,
        "cooldown_remaining_seconds": cooldown_remaining,
    }


def _resolve_default_branch(
    repo_root: Path,
    policy: ReleaseTrainPolicy,
    branch: str | None,
) -> str:
    """Resolve target ref, preferring ``<remote>/<branch>`` (e.g. ``origin/main``) when present."""
    if branch:
        return branch
    candidate = policy.branch
    if policy.remote and "/" not in candidate:
        remote_ref = f"{policy.remote}/{candidate}"
        if get_head_sha(repo_root, branch=remote_ref):
            return remote_ref
    return candidate


def get_status(
    repo_root: Path,
    *,
    branch: str | None = None,
    policy: ReleaseTrainPolicy | None = None,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Return current release train status without creating tags or receipts."""
    root = Path(repo_root).resolve()
    active_policy = policy if policy is not None else load_policy(root)
    target_branch = _resolve_default_branch(root, active_policy, branch)
    state = _evaluate_policy_state(
        root,
        policy=active_policy,
        branch=target_branch,
        now=now,
    )
    return {
        "repo_root": state["repo_root"],
        "branch": state["branch"],
        "head_sha": state["head_sha"],
        "latest_tag": state["latest_tag"],
        "latest_version": state["latest_version"],
        "latest_tag_timestamp": state["latest_tag_timestamp"],
        "unreleased_commit_count": state["unreleased_commit_count"],
        "next_tag": state["next_tag"],
        "bump_kind": state["bump_kind"],
        "cooldown_remaining_seconds": state["cooldown_remaining_seconds"],
        "policy": active_policy.to_dict(),
    }


def generate_changelog(
    repo_root: Path,
    *,
    branch: str | None = None,
    policy: ReleaseTrainPolicy | None = None,
    github_repo: str = "",
) -> dict[str, Any]:
    """Build structured and Markdown changelog for unreleased commits."""
    root = Path(repo_root).resolve()
    active_policy = policy if policy is not None else load_policy(root)
    target_branch = _resolve_default_branch(root, active_policy, branch)
    state = _evaluate_policy_state(root, policy=active_policy, branch=target_branch)
    resolved_repo = (
        github_repo.strip()
        or active_policy.github_repo
        or resolve_github_repo(root, remote=active_policy.remote)
    )
    structured = build_structured_changelog(
        state["commits"],
        version=state["next_tag"],
        previous_tag=state["latest_tag"],
        github_repo=resolved_repo,
    )
    return {
        "structured": structured,
        "markdown": render_markdown_changelog(structured),
    }


def plan_release(
    repo_root: Path,
    *,
    branch: str | None = None,
    policy: ReleaseTrainPolicy | None = None,
    ci_provider: StatusProvider | None = None,
    now: datetime.datetime | None = None,
    run_parity: bool = True,
    run_behavioral_delta: bool = False,
    behavioral_delta_runner: CommandRunner | None = None,
    run_monotonic_ratchet: bool = True,
    monotonic_ratchet_kwargs: dict[str, Any] | None = None,
    run_clean_room: bool = False,
    clean_room_runner: Any | None = None,
    clean_room_kwargs: dict[str, Any] | None = None,
    run_precut_hard_gate_check: bool = False,
    precut_hard_gate_kwargs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate release readiness without mutating git tags."""
    root = Path(repo_root).resolve()
    active_policy = policy if policy is not None else load_policy(root)
    target_branch = _resolve_default_branch(root, active_policy, branch)
    state = _evaluate_policy_state(
        root,
        policy=active_policy,
        branch=target_branch,
        now=now,
    )

    if not active_policy.enabled:
        return {
            "ready": False,
            "ok": False,
            "decision": "blocked",
            "reason": REASON_DISABLED,
            "no_op": False,
            "repo_root": state["repo_root"],
            "branch": state["branch"],
            "head_sha": state["head_sha"],
            "latest_tag": state["latest_tag"],
            "latest_version": state["latest_version"],
            "next_tag": state["next_tag"],
            "bump_kind": state["bump_kind"],
            "unreleased_commits": state["unreleased_commit_count"],
            "unreleased_commit_count": state["unreleased_commit_count"],
            "cooldown_remaining_seconds": state["cooldown_remaining_seconds"],
            "ci_status": None,
            "parity": None,
            "clean_room": None,
            "precut_hard_gate": None,
            "changelog": None,
            "changelog_markdown": "",
            "policy": active_policy.to_dict(),
        }

    # Fast <1s idempotent no-op path: HEAD already matches latest release tag.
    # Skip slow network CI checks and parity sweeps completely.
    if state["unreleased_commit_count"] == 0:
        return {
            "ready": False,
            "ok": True,
            "decision": "no_op",
            "reason": REASON_NO_UNRELEASED_COMMITS,
            "no_op": True,
            "repo_root": state["repo_root"],
            "branch": state["branch"],
            "head_sha": state["head_sha"],
            "latest_tag": state["latest_tag"],
            "latest_version": state["latest_version"],
            "next_tag": state["next_tag"],
            "bump_kind": state["bump_kind"],
            "unreleased_commits": 0,
            "unreleased_commit_count": 0,
            "cooldown_remaining_seconds": state["cooldown_remaining_seconds"],
            "ci_status": None,
            "parity": None,
            "clean_room": None,
            "precut_hard_gate": None,
            "changelog": None,
            "changelog_markdown": "",
            "policy": active_policy.to_dict(),
        }

    reason = REASON_READY
    ready = True

    if state["unreleased_commit_count"] < active_policy.min_commits:
        ready = False
        reason = REASON_BELOW_MIN_COMMITS
    elif state["cooldown_remaining_seconds"] > 0:
        ready = False
        reason = REASON_COOLDOWN_ACTIVE

    ci_status: CIStatus | None = None
    if active_policy.require_ci_green:
        ci_status = check_ci_status(
            root,
            branch=target_branch,
            provider=ci_provider,
            github_repo=active_policy.github_repo,
        )
        if ready and not ci_status.green:
            ready = False
            reason = REASON_CI_NOT_GREEN

    parity_result_dict: dict[str, Any] | None = None
    if run_parity and active_policy.require_parity:
        expected_ver = (
            state["next_tag"].lstrip(active_policy.tag_prefix)
            if state["next_tag"] and active_policy.tag_prefix
            else state["next_tag"]
        )
        parity_res = run_pre_tag_parity_gate(root, expected_version=expected_ver)
        parity_result_dict = parity_res.to_dict()
        if ready and not parity_res.ok:
            ready = False
            reason = REASON_PARITY_FAILED

    behavioral_delta_dict: dict[str, Any] | None = None
    verified_live_delta_md = ""
    if run_behavioral_delta and active_policy.require_behavioral_delta_gate:
        delta_res = run_behavioral_delta_gate(
            root,
            version=state["next_tag"],
            previous_tag=state["latest_tag"],
            runner=behavioral_delta_runner,
            receipt_dir=active_policy.receipt_dir,
        )
        behavioral_delta_dict = delta_res.to_dict()
        verified_live_delta_md = delta_res.verified_live_delta_markdown
        if ready and not delta_res.ok:
            ready = False
            reason = REASON_BEHAVIORAL_DELTA_FAILED

    monotonic_ratchet_dict: dict[str, Any] | None = None
    if run_monotonic_ratchet and active_policy.require_monotonic_ratchet_gate:
        ratchet_res = run_monotonic_ratchet_gate(
            root,
            **(monotonic_ratchet_kwargs or {}),
        )
        monotonic_ratchet_dict = ratchet_res.to_dict()
        if ready and not ratchet_res.ok:
            ready = False
            reason = REASON_MONOTONIC_RATCHET_FAILED

    clean_room_dict: dict[str, Any] | None = None
    if run_clean_room:
        clean_room_res = run_clean_room_gate(
            root,
            runner=clean_room_runner,
            **(clean_room_kwargs or {}),
        )
        clean_room_dict = clean_room_res.to_dict()
        if ready and not clean_room_res.ok:
            ready = False
            reason = REASON_CLEAN_ROOM_FAILED

    precut_hard_gate_dict: dict[str, Any] | None = None
    if run_precut_hard_gate_check:
        try:
            precut_res = run_precut_hard_gate(
                root,
                **(precut_hard_gate_kwargs or {}),
            )
            precut_hard_gate_dict = precut_res.to_dict()
            if ready and not precut_res.passed:
                ready = False
                reason = REASON_PRECUT_HARD_GATE_FAILED
        except Exception as exc:  # noqa: BLE001 - fail closed on any hard-gate error
            precut_hard_gate_dict = {
                "passed": False,
                "verdict": "block",
                "error": f"{type(exc).__name__}: {exc}",
            }
            if ready:
                ready = False
                reason = REASON_PRECUT_HARD_GATE_FAILED

    resolved_repo = active_policy.github_repo or resolve_github_repo(
        root,
        remote=active_policy.remote,
    )
    structured_changelog = build_structured_changelog(
        state["commits"],
        version=state["next_tag"],
        previous_tag=state["latest_tag"],
        github_repo=resolved_repo,
    )

    return {
        "ready": ready,
        "ok": ready,
        "decision": "ready" if ready else "blocked",
        "reason": reason,
        "no_op": False,
        "repo_root": state["repo_root"],
        "branch": state["branch"],
        "head_sha": state["head_sha"],
        "latest_tag": state["latest_tag"],
        "latest_version": state["latest_version"],
        "next_tag": state["next_tag"],
        "bump_kind": state["bump_kind"],
        "unreleased_commits": state["unreleased_commit_count"],
        "unreleased_commit_count": state["unreleased_commit_count"],
        "cooldown_remaining_seconds": state["cooldown_remaining_seconds"],
        "ci_status": ci_status.to_dict() if ci_status is not None else None,
        "parity": parity_result_dict,
        "behavioral_delta": behavioral_delta_dict,
        "monotonic_ratchet": monotonic_ratchet_dict,
        "clean_room": clean_room_dict,
        "precut_hard_gate": precut_hard_gate_dict,
        "changelog": structured_changelog,
        "changelog_markdown": render_markdown_changelog(
            structured_changelog,
            verified_live_delta_markdown=verified_live_delta_md,
        ),
        "policy": active_policy.to_dict(),
    }


def verify_published_release_assets(
    tag: str,
    *,
    repo_root: Path | None = None,
    github_repo: str = "",
    assets: Sequence[dict[str, Any] | str] | None = None,
    required_extensions: Sequence[str] = (".whl",),
    sha256_manifest_name: str = "SHA256SUMS",
    write_notification: bool = True,
    timeout_seconds: float = 15.0,
) -> dict[str, Any]:
    """Verify published GitHub Release assets and `SHA256SUMS` manifest (fail-closed)."""
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    resolved_assets: list[dict[str, Any]] = []
    error_msg = ""

    if assets is not None:
        for entry in assets:
            if isinstance(entry, str):
                resolved_assets.append({"name": entry, "size": 1})
            elif isinstance(entry, dict):
                resolved_assets.append(entry)
    else:
        cmd = ["gh", "release", "view", tag, "--json", "assets"]
        target_repo = github_repo.strip()
        if not target_repo and repo_root is not None:
            target_repo = resolve_github_repo(Path(repo_root).resolve())
        if target_repo:
            cmd.extend(["--repo", target_repo])
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode != 0:
                error_msg = (proc.stderr or proc.stdout or f"gh exited {proc.returncode}").strip()
            else:
                parsed = json.loads(proc.stdout or "{}")
                raw_assets = parsed.get("assets", []) if isinstance(parsed, dict) else []
                if isinstance(raw_assets, list):
                    resolved_assets = [a for a in raw_assets if isinstance(a, dict)]
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError, ValueError) as exc:
            error_msg = str(exc)

    asset_names: list[str] = []
    valid_assets: list[dict[str, Any]] = []
    sha256_manifest_present = False
    sha256_manifest_size = 0

    for item in resolved_assets:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        raw_size = item.get("size")
        size_ok = True
        size_val = 1
        if raw_size is not None:
            if isinstance(raw_size, bool):
                size_ok = False
                size_val = 0
            else:
                try:
                    size_val = int(raw_size)
                    size_ok = size_val > 0
                except (TypeError, ValueError):
                    size_ok = False
                    size_val = 0
        asset_names.append(name)
        if size_ok:
            valid_assets.append(item)
            if name == sha256_manifest_name:
                sha256_manifest_present = True
                sha256_manifest_size = size_val

    missing_requirements: list[str] = []
    if not sha256_manifest_present:
        missing_requirements.append(sha256_manifest_name)

    valid_names = [str(a.get("name") or "") for a in valid_assets]
    for ext in required_extensions:
        if not any(n.endswith(ext) for n in valid_names):
            missing_requirements.append(f"*{ext}")

    verified_assets_count = len(valid_assets)
    ok = (
        not error_msg
        and sha256_manifest_present
        and not missing_requirements
        and verified_assets_count > 0
    )

    receipt: dict[str, Any] = {
        "ok": ok,
        "tag": tag,
        "verified_assets_count": verified_assets_count,
        "sha256_manifest_present": sha256_manifest_present,
        "sha256_manifest_size": sha256_manifest_size,
        "assets": asset_names,
        "missing_requirements": missing_requirements,
        "error": error_msg,
        "auto_upgrade_ready": ok,
        "timestamp": now_iso,
    }

    if write_notification and repo_root is not None:
        notif_path = write_latest_notification(Path(repo_root).resolve(), receipt)
        receipt["notification_path"] = str(notif_path)

    return receipt


def run_release(
    repo_root: Path,
    *,
    branch: str | None = None,
    execute: bool = False,
    policy: ReleaseTrainPolicy | None = None,
    ci_provider: StatusProvider | None = None,
    now: datetime.datetime | None = None,
    run_parity: bool = True,
    run_behavioral_delta: bool | None = None,
    behavioral_delta_runner: CommandRunner | None = None,
    run_clean_room: bool | None = None,
    clean_room_runner: Any | None = None,
    clean_room_kwargs: dict[str, Any] | None = None,
    run_precut_hard_gate_check: bool | None = None,
    precut_hard_gate_kwargs: dict[str, Any] | None = None,
    push_tag: bool = False,
    verify_assets: bool | None = None,
    published_assets: Sequence[dict[str, Any] | str] | None = None,
    run_post_cut_verify: bool | None = None,
    post_cut_wheel_path: Path | str | None = None,
    post_cut_checksum_file: Path | str | None = None,
    post_cut_expected_sha256: str | None = None,
    post_cut_verifier: Any | None = None,
    post_cut_canary_cmd: Sequence[str] | None = None,
    post_cut_no_deps: bool = False,
) -> dict[str, Any]:
    """Plan and optionally execute a micro-release train tag, writing a receipt."""
    root = Path(repo_root).resolve()
    active_policy = policy if policy is not None else load_policy(root)
    should_run_delta = bool(execute if run_behavioral_delta is None else run_behavioral_delta)
    should_run_clean_room = bool(
        (clean_room_runner is not None or clean_room_kwargs is not None)
        if run_clean_room is None
        else run_clean_room
    )
    should_run_precut = bool(
        execute if run_precut_hard_gate_check is None else run_precut_hard_gate_check
    )
    plan = plan_release(
        root,
        branch=branch,
        policy=active_policy,
        ci_provider=ci_provider,
        now=now,
        run_parity=run_parity,
        run_behavioral_delta=should_run_delta,
        behavioral_delta_runner=behavioral_delta_runner,
        run_clean_room=should_run_clean_room,
        clean_room_runner=clean_room_runner,
        clean_room_kwargs=clean_room_kwargs,
        run_precut_hard_gate_check=should_run_precut,
        precut_hard_gate_kwargs=precut_hard_gate_kwargs,
    )

    tag_created = False
    tag_pushed = False
    tag_error = ""
    asset_verification: dict[str, Any] | None = None
    release_state: dict[str, Any] | None = None

    if execute and plan["ready"] and plan["next_tag"]:
        tag_name = str(plan["next_tag"])
        message = f"Release {tag_name}\n\n{plan['changelog_markdown']}"
        try:
            proc = subprocess.run(
                ["git", "-C", str(root), "tag", "-a", tag_name, "-m", message],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            proc = None
            tag_error = f"{type(exc).__name__}: {exc}"
        if proc is not None and proc.returncode == 0:
            tag_created = True
            if push_tag:
                try:
                    push_proc = subprocess.run(
                        ["git", "-C", str(root), "push", active_policy.remote, tag_name],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        check=False,
                        **windows_silent_subprocess_kwargs(),
                    )
                    if push_proc.returncode == 0:
                        tag_pushed = True
                    else:
                        tag_error = (push_proc.stderr or push_proc.stdout).strip()
                except (OSError, subprocess.SubprocessError) as exc:
                    tag_error = f"{type(exc).__name__}: {exc}"

            should_verify = (
                verify_assets
                if verify_assets is not None
                else bool(tag_pushed or published_assets is not None)
            )
            verified_ok = True
            if should_verify:
                asset_verification = verify_published_release_assets(
                    tag_name,
                    repo_root=root,
                    github_repo=active_policy.github_repo,
                    assets=published_assets,
                )
                verified_ok = bool(asset_verification.get("ok"))

            if not tag_error and verified_ok:
                release_state = record_clean_micro_release(
                    root,
                    tag=tag_name,
                    rolled_back=False,
                    verified=verified_ok,
                )
        elif proc is not None:
            tag_error = (proc.stderr or proc.stdout).strip()

    post_cut_verification: dict[str, Any] | None = None
    should_run_post_cut = (
        execute
        and tag_created
        and (run_post_cut_verify is None or run_post_cut_verify)
    ) or (
        post_cut_wheel_path is not None
        and run_post_cut_verify is not False
    )
    if should_run_post_cut:
        post_cut_tag = str(plan["next_tag"] or plan["latest_tag"] or "local")
        post_cut_github_repo = active_policy.github_repo or resolve_github_repo(
            root,
            remote=active_policy.remote,
        )
        post_cut_verification = run_post_cut_verification(
            repo_root=root,
            release_tag=post_cut_tag,
            github_repo=post_cut_github_repo,
            local_wheel_path=post_cut_wheel_path,
            checksum_file=post_cut_checksum_file,
            expected_sha256=post_cut_expected_sha256,
            verifier=post_cut_verifier,
            canary_cmd=post_cut_canary_cmd,
            no_deps=post_cut_no_deps,
            receipt_dir=active_policy.receipt_dir,
        )

    result: dict[str, Any] = {
        **plan,
        "execute": execute,
        "dry_run": not execute,
        "executed": bool(execute and tag_created),
        "tag_created": tag_created,
        "tag_pushed": tag_pushed,
        "tag_error": tag_error,
        "asset_verification": asset_verification,
        "post_cut_verification": post_cut_verification,
        "release_train_state": release_state,
        "timestamp": (
            now if now is not None else datetime.datetime.now(datetime.timezone.utc)
        ).isoformat(),
    }
    receipt_path = write_receipt(
        root,
        result,
        receipt_dir=active_policy.receipt_dir,
    )
    result["receipt_path"] = str(receipt_path)
    return result
