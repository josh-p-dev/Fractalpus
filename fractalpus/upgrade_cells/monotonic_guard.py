"""Monotonic anti-downgrade guard for Fractalpus live-release upgrades.

Compares a candidate target commit against the currently activated commit recorded
in the live-release activation receipt (with fallback to ``.fractalpus-managed``)
so GitHub release fetches never silently overwrite a newer local ``main`` install.

Zero hardcoded usernames or machine-local paths. Passes ``CREATE_NO_WINDOW`` on
every Windows git subprocess invocation.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.upgrade_cells.activation_receipt import read_activation_receipt

_NO_WINDOW_FLAGS: int = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
_HEX_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_SEMVER_RE = re.compile(r"^[vV]?(\d+)\.(\d+)(?:\.(\d+))?")
_INSTALL_MARKER_FILE = ".fractalpus-managed"


def parse_semver_tuple(version: str) -> tuple[int, int, int] | None:
    """Parse a semantic version string (e.g. ``v1.2.3`` or ``1.2.3-rc1``) into ``(major, minor, patch)``."""
    raw = str(version or "").strip()
    if not raw:
        return None
    match = _SEMVER_RE.match(raw)
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3) or 0))


def evaluate_version_progression(
    current_version: str,
    target_version: str,
    *,
    exact_tag: bool = False,
) -> dict[str, Any]:
    """Enforce monotonic version progression and reject silent downgrades."""
    cur_tuple = parse_semver_tuple(current_version)
    tgt_tuple = parse_semver_tuple(target_version)

    if cur_tuple is None or tgt_tuple is None:
        return {
            "allow": bool(exact_tag),
            "decision": "exact_tag_override" if exact_tag else "block_unparseable_version",
            "is_downgrade": False,
            "current_version": str(current_version or "").strip(),
            "target_version": str(target_version or "").strip(),
            "reason": (
                "Unparseable semantic version; allowed via --exact-tag override."
                if exact_tag
                else "Unparseable semantic version; refusing unverified progression."
            ),
        }

    if tgt_tuple < cur_tuple:
        return {
            "allow": bool(exact_tag),
            "decision": "exact_tag_override" if exact_tag else "reject_downgrade",
            "is_downgrade": True,
            "current_version": str(current_version).strip(),
            "target_version": str(target_version).strip(),
            "reason": (
                f"Downgrade {current_version} -> {target_version} allowed via --exact-tag override."
                if exact_tag
                else f"Silent downgrade rejected: target {target_version} < current {current_version}."
            ),
        }

    if tgt_tuple == cur_tuple:
        return {
            "allow": True,
            "decision": "no_op_same_version",
            "is_downgrade": False,
            "current_version": str(current_version).strip(),
            "target_version": str(target_version).strip(),
            "reason": f"Target version {target_version} matches current version {current_version}.",
        }

    return {
        "allow": True,
        "decision": "allow_upgrade",
        "is_downgrade": False,
        "current_version": str(current_version).strip(),
        "target_version": str(target_version).strip(),
        "reason": f"Monotonic upgrade allowed: {current_version} -> {target_version}.",
    }


def _is_valid_commit_sha(value: str) -> bool:
    """Return True iff *value* is a 7-40 character hexadecimal commit SHA."""
    return bool(_HEX_COMMIT_RE.match(value))


def _shas_match(a: str, b: str) -> bool:
    """Return True iff *a* and *b* are valid hex SHAs matching exactly or by prefix."""
    if not _is_valid_commit_sha(a) or not _is_valid_commit_sha(b):
        return False
    a_low = a.lower()
    b_low = b.lower()
    return a_low == b_low or a_low.startswith(b_low) or b_low.startswith(a_low)


def _run_git(
    repo_root: Path,
    *git_args: str,
    git_runner: Callable[..., Any] | None = None,
    timeout: float = 15.0,
) -> tuple[int, str, str]:
    """Execute a git command via *git_runner* or ``subprocess.run``.

    Returns ``(returncode, stdout, stderr)``. When *git_runner* is supplied it may
    return either an ``int`` return code or an object exposing ``.returncode`` (such
    as ``subprocess.CompletedProcess``).
    """
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise TypeError(f"timeout must be a finite positive number, got {timeout!r}")
    if not math.isfinite(float(timeout)) or float(timeout) <= 0.0:
        raise ValueError(f"timeout must be a finite positive number, got {timeout!r}")
    if git_runner is not None:
        result = git_runner(repo_root, *git_args)
        if isinstance(result, int) and not isinstance(result, bool):
            return result, "", ""
        if hasattr(result, "returncode"):
            rc_val = result.returncode
            if isinstance(rc_val, bool) or not isinstance(rc_val, int):
                raise TypeError(
                    f"git_runner .returncode must be an int (not bool), got {type(rc_val).__name__}"
                )
            return (
                rc_val,
                str(getattr(result, "stdout", "") or ""),
                str(getattr(result, "stderr", "") or ""),
            )
        raise TypeError(
            "git_runner must return an int or an object with a .returncode attribute"
        )

    proc = subprocess.run(
        ["git", *git_args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=timeout,
        shell=False,
        **windows_silent_subprocess_kwargs(_NO_WINDOW_FLAGS),
        check=False,
    )
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _resolve_activated_commit_sha(*, repo_root: Path, plugins_dir: Path) -> str:
    """Resolve the currently activated commit SHA from receipts or install marker."""
    receipt = read_activation_receipt(repo_root=repo_root, plugins_dir=plugins_dir)
    if isinstance(receipt, dict):
        sha = str(receipt.get("activated_commit_sha") or "").strip()
        if sha:
            return sha

    marker_path = plugins_dir / "fractalpus" / _INSTALL_MARKER_FILE
    if marker_path.is_file():
        try:
            data = json.loads(marker_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return ""
        if isinstance(data, dict):
            return str(data.get("commit_sha") or "").strip()
    return ""


def _check_ancestor_status(
    repo_root: Path,
    candidate_sha: str,
    active_sha: str,
    *,
    git_runner: Callable[..., Any] | None = None,
) -> str:
    """Return tri-state ancestry status: ``"ancestor"``, ``"not_ancestor"``, or ``"error"``.

    - ``"ancestor"`` if ``git merge-base --is-ancestor`` exits 0
    - ``"not_ancestor"`` if it exits 1
    - ``"error"`` for any other exit code (e.g. 128), invalid SHAs, or
      ``OSError``/``subprocess.TimeoutExpired``
    """
    cand = str(candidate_sha or "").strip()
    act = str(active_sha or "").strip()
    if not _is_valid_commit_sha(cand) or not _is_valid_commit_sha(act):
        return "error"

    try:
        rc, _, _ = _run_git(
            Path(repo_root),
            "merge-base",
            "--is-ancestor",
            cand,
            act,
            git_runner=git_runner,
        )
    except (OSError, subprocess.TimeoutExpired, TypeError, ValueError):
        return "error"
    if isinstance(rc, bool) or not isinstance(rc, int):
        return "error"
    if rc == 0:
        return "ancestor"
    if rc == 1:
        return "not_ancestor"
    return "error"


def is_strict_ancestor(
    repo_root: Path,
    candidate_sha: str,
    active_sha: str,
    *,
    git_runner: Callable[..., Any] | None = None,
) -> bool:
    """Return True iff *candidate_sha* is a strict ancestor of *active_sha*.

    Both values must be valid 7-40 character hex commit SHAs that differ
    case-insensitively, and ``git merge-base --is-ancestor`` must return 0.
    ``OSError`` and ``subprocess.TimeoutExpired`` return ``False``.
    """
    cand = str(candidate_sha or "").strip()
    act = str(active_sha or "").strip()
    if not _is_valid_commit_sha(cand) or not _is_valid_commit_sha(act):
        return False
    if _shas_match(cand, act):
        return False

    return (
        _check_ancestor_status(
            repo_root,
            cand,
            act,
            git_runner=git_runner,
        )
        == "ancestor"
    )


def evaluate_monotonic_guard(
    *,
    repo_root: Path,
    plugins_dir: Path,
    target_commit_sha: str,
    target_ref: str,
    exact_tag: bool = False,
    git_runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Evaluate whether a GitHub release target may overwrite the active install.

    Decision matrix:
    - No active commit -> ``proceed_github`` (allow)
    - Invalid active SHA or unresolved/invalid target SHA:
      - ``exact_tag=True``  -> ``exact_tag_override`` (allow)
      - ``exact_tag=False`` -> ``block_unverified`` (block)
    - Equal valid hex SHAs (case-insensitive) -> ``metadata_sync_only`` (block)
    - Strict ancestor + ``exact_tag=True``  -> ``exact_tag_override`` (allow)
    - Strict ancestor + ``exact_tag=False``:
      - local ``HEAD`` >= active -> ``chain_local_main`` (block)
      - local ``HEAD`` older/missing/unverifiable -> ``metadata_sync_only`` (block)
    - Not an ancestor (``rc == 1``) -> ``proceed_github`` (allow)
    - Ancestry check error (e.g. ``rc == 128`` / missing history):
      - ``exact_tag=True``  -> ``exact_tag_override`` (allow)
      - ``exact_tag=False`` -> ``block_unverified`` (block)
    """
    root = Path(repo_root)
    p_dir = Path(plugins_dir)
    if not isinstance(exact_tag, bool):
        raise TypeError(f"exact_tag must be a bool, got {type(exact_tag).__name__}")
    exact_tag_flag = exact_tag
    raw_ref = str(target_ref or "")
    ref_stripped = raw_ref.strip()

    activated_sha = _resolve_activated_commit_sha(repo_root=root, plugins_dir=p_dir)
    target_sha = str(target_commit_sha or "").strip()

    if not target_sha and ref_stripped:
        try:
            rc, stdout, _ = _run_git(
                root,
                "rev-parse",
                f"{ref_stripped}^{{commit}}",
                git_runner=git_runner,
            )
        except (OSError, subprocess.TimeoutExpired):
            rc, stdout = 1, ""
        resolved = stdout.strip()
        if rc == 0 and _is_valid_commit_sha(resolved):
            target_sha = resolved

    is_strict_ancestor_downgrade = False
    local_head_sha = ""
    local_head_is_at_least_active: bool | None = None

    if not activated_sha:
        allow_github_overwrite = True
        recommended_action = "proceed_github"
        reason = "No activated commit recorded; proceeding with GitHub release."
    elif (
        not _is_valid_commit_sha(activated_sha)
        or not target_sha
        or not _is_valid_commit_sha(target_sha)
    ):
        if exact_tag_flag:
            allow_github_overwrite = True
            recommended_action = "exact_tag_override"
            reason = (
                f"Target/active commit SHA could not be validated "
                f"(target={target_sha or '<unresolved>'}, active={activated_sha or '<missing>'}); "
                "allowed via explicit --exact-tag override."
            )
        else:
            allow_github_overwrite = False
            recommended_action = "block_unverified"
            if not _is_valid_commit_sha(activated_sha):
                reason = (
                    f"Blocked unverified upgrade: activated commit SHA {activated_sha!r} "
                    "is invalid or could not be validated."
                )
            else:
                target_desc = target_sha or f"<unresolved for ref {ref_stripped or '<empty>'}>"
                reason = (
                    f"Blocked unverified upgrade: target commit SHA {target_desc} "
                    f"could not be resolved or validated against activated commit {activated_sha}."
                )
    elif _shas_match(target_sha, activated_sha):
        allow_github_overwrite = False
        recommended_action = "metadata_sync_only"
        reason = (
            f"Target commit {target_sha} matches activated commit {activated_sha}; "
            "metadata sync only."
        )
    else:
        status = _check_ancestor_status(
            root,
            target_sha,
            activated_sha,
            git_runner=git_runner,
        )
        if status == "ancestor":
            is_strict_ancestor_downgrade = True
            if exact_tag_flag:
                allow_github_overwrite = True
                recommended_action = "exact_tag_override"
                reason = (
                    f"Target commit {target_sha} is a strict ancestor of activated commit "
                    f"{activated_sha}; allowed via explicit --exact-tag override."
                )
            else:
                allow_github_overwrite = False
                try:
                    head_rc, head_stdout, _ = _run_git(
                        root,
                        "rev-parse",
                        "HEAD",
                        git_runner=git_runner,
                    )
                except (OSError, subprocess.TimeoutExpired):
                    head_rc, head_stdout = 1, ""
                head_sha = head_stdout.strip()
                if head_rc == 0 and _is_valid_commit_sha(head_sha):
                    local_head_sha = head_sha
                    if _shas_match(head_sha, activated_sha):
                        local_head_is_at_least_active = True
                        recommended_action = "chain_local_main"
                        reason = (
                            f"Blocked downgrade: target commit {target_sha} is a strict ancestor of "
                            f"activated commit {activated_sha}; local HEAD {head_sha} matches "
                            "activated commit so chain local main forward-sync instead."
                        )
                    else:
                        head_status = _check_ancestor_status(
                            root,
                            activated_sha,
                            head_sha,
                            git_runner=git_runner,
                        )
                        if head_status == "ancestor":
                            local_head_is_at_least_active = True
                            recommended_action = "chain_local_main"
                            reason = (
                                f"Blocked downgrade: target commit {target_sha} is a strict ancestor "
                                f"of activated commit {activated_sha}; local HEAD {head_sha} is "
                                "ahead of activated commit so chain local main forward-sync instead."
                            )
                        else:
                            local_head_is_at_least_active = False
                            recommended_action = "metadata_sync_only"
                            reason = (
                                f"Blocked downgrade: target commit {target_sha} is a strict ancestor "
                                f"of activated commit {activated_sha}, and local HEAD {head_sha} is "
                                "older than activated commit or unverifiable; metadata sync only."
                            )
                else:
                    local_head_is_at_least_active = False
                    recommended_action = "metadata_sync_only"
                    reason = (
                        f"Blocked downgrade: target commit {target_sha} is a strict ancestor of "
                        f"activated commit {activated_sha}, and local HEAD is missing or "
                        "unverifiable; metadata sync only."
                    )
        elif status == "not_ancestor":
            allow_github_overwrite = True
            recommended_action = "proceed_github"
            reason = (
                f"Target commit {target_sha} is not a strict ancestor of activated commit "
                f"{activated_sha}; proceeding with GitHub release."
            )
        else:
            if exact_tag_flag:
                allow_github_overwrite = True
                recommended_action = "exact_tag_override"
                reason = (
                    f"Git ancestry check failed between target {target_sha} and activated "
                    f"{activated_sha}; allowed via explicit --exact-tag override."
                )
            else:
                allow_github_overwrite = False
                recommended_action = "block_unverified"
                reason = (
                    f"Blocked unverified upgrade: git ancestry check failed or history is missing "
                    f"between target {target_sha} and activated {activated_sha}."
                )

    return {
        "allow_github_overwrite": allow_github_overwrite,
        "is_strict_ancestor_downgrade": is_strict_ancestor_downgrade,
        "exact_tag": exact_tag_flag,
        "activated_commit_sha": activated_sha,
        "target_commit_sha": target_sha,
        "target_ref": raw_ref,
        "local_head_sha": local_head_sha,
        "local_head_is_at_least_active": local_head_is_at_least_active,
        "recommended_action": recommended_action,
        "reason": reason,
    }


def verify_monotonic_version_and_epoch(
    current_version: str,
    target_version: str,
    *,
    current_epoch: Any,
    target_epoch: Any,
    exact_tag: bool = False,
) -> dict[str, Any]:
    """Lazily delegate version + epoch monotonicity verification to the HD-3 verifier."""
    from fractalpus.upgrade_cells.monotonic_version_downgrade_verifier import (
        verify_version_epoch_transition,
    )

    return verify_version_epoch_transition(
        current_version,
        target_version,
        current_epoch=current_epoch,
        target_epoch=target_epoch,
        exact_tag=exact_tag,
    ).to_dict()
