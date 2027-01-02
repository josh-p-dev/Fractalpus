"""Root-checkout `main`-branch direct-commit guard verifier & installer (HT-1 #9377).

Pure Python 3.10+ stdlib module that:
- Detects whether a checkout is the root checkout vs. an isolated feature worktree.
- Fail-closed rejects direct commits on root-checkout `main` unless an explicit,
  auditable release-operator override reason is provided and recorded in the receipt.
- Explicitly allows commits inside isolated feature worktrees and non-`main` branches.
- Generates, idempotently installs, and verifies a delimited pre-commit hook guard
  in `.git/hooks/pre-commit` without clobbering existing hook content.
- Emits and verifies deterministic CNSA 2.0 `SHA-384` guard receipts.
"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import os
import pathlib
import stat
import subprocess
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

GUARD_MARKER_BEGIN = "# >>> FRACTALPUS_ROOT_MAIN_COMMIT_GUARD:BEGIN >>>"
GUARD_MARKER_END = "# <<< FRACTALPUS_ROOT_MAIN_COMMIT_GUARD:END <<<"
RELEASE_OVERRIDE_ENV = "FRACTALPUS_ROOT_MAIN_RELEASE_OVERRIDE"
RECEIPT_SCHEMA_VERSION = "1.0"
PROTECTED_BRANCH = "main"
PROTECTED_REF = "refs/heads/main"


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _canonical_json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def compute_guard_receipt_sha384(payload: dict[str, Any]) -> str:
    """Compute CNSA 2.0 SHA-384 hex digest over canonical JSON payload."""
    body = {k: v for k, v in payload.items() if k != "receipt_sha384"}
    return hashlib.sha384(_canonical_json_bytes(body)).hexdigest()


def emit_guard_receipt(
    *,
    action: str,
    repo_path: str | pathlib.Path,
    allowed: bool,
    reason: str,
    is_root_checkout: bool,
    branch: str,
    head_ref: str,
    override_reason: str = "",
    timestamp_utc: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a deterministic SHA-384 signed guard receipt."""
    receipt: dict[str, Any] = {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "action": str(action),
        "repo_path": str(repo_path),
        "allowed": bool(allowed),
        "reason": str(reason),
        "is_root_checkout": bool(is_root_checkout),
        "branch": str(branch),
        "head_ref": str(head_ref),
        "override_applied": bool(override_reason.strip()),
        "override_reason": override_reason.strip(),
        "timestamp_utc": timestamp_utc or _utc_now_iso(),
    }
    if extra:
        receipt["extra"] = dict(extra)
    receipt["receipt_sha384"] = compute_guard_receipt_sha384(receipt)
    return receipt


def verify_guard_receipt(receipt: dict[str, Any]) -> bool:
    """Verify a guard receipt's CNSA 2.0 SHA-384 digest in constant time."""
    if not isinstance(receipt, dict):
        return False
    expected = receipt.get("receipt_sha384")
    if not isinstance(expected, str) or len(expected) != 96:
        return False
    actual = compute_guard_receipt_sha384(receipt)
    return hmac.compare_digest(actual, expected.lower())


def _run_git_rev_parse(repo_path: pathlib.Path, *args: str) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        return proc.returncode, (proc.stdout or "").strip()
    except OSError:
        return 127, ""


def _resolve_git_dirs(repo_path: pathlib.Path) -> tuple[pathlib.Path | None, pathlib.Path | None, bool]:
    """Return (git_dir, common_dir, is_root_checkout) for `repo_path`."""
    dot_git = repo_path / ".git"
    if dot_git.is_file():
        # Linked worktree: `.git` is a file containing `gitdir: <path>`
        try:
            text = dot_git.read_text(encoding="utf-8").strip()
        except OSError:
            return None, None, False
        if not text.startswith("gitdir:"):
            return None, None, False
        raw_gitdir = text[len("gitdir:"):].strip()
        git_dir = pathlib.Path(raw_gitdir)
        if not git_dir.is_absolute():
            git_dir = (repo_path / git_dir).resolve()
        else:
            git_dir = git_dir.resolve()
        commondir_file = git_dir / "commondir"
        if commondir_file.is_file():
            raw_common = commondir_file.read_text(encoding="utf-8").strip()
            common_dir = pathlib.Path(raw_common)
            if not common_dir.is_absolute():
                common_dir = (git_dir / common_dir).resolve()
            else:
                common_dir = common_dir.resolve()
        else:
            common_dir = git_dir
        is_root = os.path.normcase(str(git_dir)) == os.path.normcase(str(common_dir))
        return git_dir, common_dir, is_root

    if dot_git.is_dir():
        git_dir = dot_git.resolve()
        return git_dir, git_dir, True

    # Fallback via git CLI for nested subdirectories
    rc_gd, out_gd = _run_git_rev_parse(repo_path, "rev-parse", "--git-dir")
    rc_cd, out_cd = _run_git_rev_parse(repo_path, "rev-parse", "--git-common-dir")
    if rc_gd != 0 or rc_cd != 0 or not out_gd or not out_cd:
        return None, None, False
    git_dir = pathlib.Path(out_gd)
    common_dir = pathlib.Path(out_cd)
    if not git_dir.is_absolute():
        git_dir = (repo_path / git_dir).resolve()
    else:
        git_dir = git_dir.resolve()
    if not common_dir.is_absolute():
        common_dir = (repo_path / common_dir).resolve()
    else:
        common_dir = common_dir.resolve()
    is_root = os.path.normcase(str(git_dir)) == os.path.normcase(str(common_dir))
    return git_dir, common_dir, is_root


def _read_head_ref(git_dir: pathlib.Path, repo_path: pathlib.Path) -> tuple[str, str]:
    """Return (head_ref, branch_name) for a checkout."""
    head_file = git_dir / "HEAD"
    if head_file.is_file():
        try:
            raw = head_file.read_text(encoding="utf-8").strip()
        except OSError:
            raw = ""
        if raw.startswith("ref:"):
            ref = raw[len("ref:"):].strip()
            branch = ref.removeprefix("refs/heads/")
            return ref, branch
        if raw:
            return raw, ""

    rc, out = _run_git_rev_parse(repo_path, "symbolic-ref", "-q", "HEAD")
    if rc == 0 and out:
        branch = out.removeprefix("refs/heads/")
        return out, branch
    return "", ""


def inspect_checkout_state(repo_path: str | pathlib.Path) -> dict[str, Any]:
    """Inspect whether `repo_path` is a root checkout or linked worktree and its HEAD ref."""
    target = pathlib.Path(repo_path).resolve()
    git_dir, common_dir, is_root = _resolve_git_dirs(target)
    if git_dir is None or common_dir is None:
        return {
            "repo_path": str(target),
            "valid_git": False,
            "git_dir": "",
            "common_dir": "",
            "is_root_checkout": False,
            "head_ref": "",
            "branch": "",
        }
    head_ref, branch = _read_head_ref(git_dir, target)
    return {
        "repo_path": str(target),
        "valid_git": True,
        "git_dir": str(git_dir),
        "common_dir": str(common_dir),
        "is_root_checkout": is_root,
        "head_ref": head_ref,
        "branch": branch,
    }


def evaluate_root_main_commit_guard(
    repo_path: str | pathlib.Path,
    *,
    release_override: str | None = None,
    timestamp_utc: str | None = None,
) -> dict[str, Any]:
    """Evaluate whether a direct commit is permitted at `repo_path`.

    Fail-closed rejects direct commits on root-checkout `main` unless an explicit,
    non-empty release-operator override reason is supplied (either via `release_override`
    or the `FRACTALPUS_ROOT_MAIN_RELEASE_OVERRIDE` environment variable).
    """
    state = inspect_checkout_state(repo_path)
    override_val = (
        release_override
        if release_override is not None
        else os.environ.get(RELEASE_OVERRIDE_ENV, "")
    )
    override_clean = str(override_val or "").strip()

    if not state["valid_git"]:
        return emit_guard_receipt(
            action="evaluate",
            repo_path=state["repo_path"],
            allowed=False,
            reason="invalid_or_missing_git_dir",
            is_root_checkout=False,
            branch="",
            head_ref="",
            override_reason=override_clean,
            timestamp_utc=timestamp_utc,
        )

    is_root = bool(state["is_root_checkout"])
    head_ref = str(state["head_ref"])
    branch = str(state["branch"])
    on_main = head_ref == PROTECTED_REF or branch == PROTECTED_BRANCH

    if not is_root:
        return emit_guard_receipt(
            action="evaluate",
            repo_path=state["repo_path"],
            allowed=True,
            reason="isolated_worktree_allowed",
            is_root_checkout=False,
            branch=branch,
            head_ref=head_ref,
            override_reason=override_clean,
            timestamp_utc=timestamp_utc,
        )

    if not on_main:
        return emit_guard_receipt(
            action="evaluate",
            repo_path=state["repo_path"],
            allowed=True,
            reason="non_main_branch_allowed",
            is_root_checkout=True,
            branch=branch,
            head_ref=head_ref,
            override_reason=override_clean,
            timestamp_utc=timestamp_utc,
        )

    if override_clean:
        return emit_guard_receipt(
            action="evaluate",
            repo_path=state["repo_path"],
            allowed=True,
            reason="root_main_release_override_recorded",
            is_root_checkout=True,
            branch=branch,
            head_ref=head_ref,
            override_reason=override_clean,
            timestamp_utc=timestamp_utc,
        )

    return emit_guard_receipt(
        action="evaluate",
        repo_path=state["repo_path"],
        allowed=False,
        reason="root_main_direct_commit_blocked",
        is_root_checkout=True,
        branch=branch,
        head_ref=head_ref,
        override_reason="",
        timestamp_utc=timestamp_utc,
    )


def render_pre_commit_guard_block() -> str:
    """Return the deterministic delimited shell guard block for `.git/hooks/pre-commit`."""
    lines = [
        GUARD_MARKER_BEGIN,
        'git_dir="$(git rev-parse --git-dir 2>/dev/null || true)"',
        'common_dir="$(git rev-parse --git-common-dir 2>/dev/null || true)"',
        'head_ref="$(git symbolic-ref -q HEAD 2>/dev/null || true)"',
        'if [ -n "$git_dir" ] && [ "$git_dir" = "$common_dir" ] && [ "$head_ref" = "refs/heads/main" ]; then',
        f'  if [ -z "${{{RELEASE_OVERRIDE_ENV}:-}}" ]; then',
        '    echo "[FRACTALPUS GUARD] Blocked direct commit on root-checkout main branch." >&2',
        '    exit 1',
        "  fi",
        "fi",
        GUARD_MARKER_END,
    ]
    return "\n".join(lines)


def _extract_guard_block(content: str) -> str | None:
    start = content.find(GUARD_MARKER_BEGIN)
    if start < 0:
        return None
    end = content.find(GUARD_MARKER_END, start)
    if end < 0:
        return None
    end += len(GUARD_MARKER_END)
    return content[start:end]


def _resolve_hooks_dir(repo_path: str | pathlib.Path) -> pathlib.Path | None:
    target = pathlib.Path(repo_path).resolve()
    _git_dir, common_dir, _is_root = _resolve_git_dirs(target)
    if common_dir is None:
        return None
    return common_dir / "hooks"


def install_root_main_commit_guard(
    repo_path: str | pathlib.Path,
    *,
    timestamp_utc: str | None = None,
) -> dict[str, Any]:
    """Idempotently install the root-main direct-commit guard into `.git/hooks/pre-commit`.

    Preserves any existing non-guard hook content cleanly via delimited markers.
    """
    state = inspect_checkout_state(repo_path)
    hooks_dir = _resolve_hooks_dir(repo_path)
    if hooks_dir is None:
        return emit_guard_receipt(
            action="install",
            repo_path=state["repo_path"],
            allowed=False,
            reason="invalid_or_missing_git_dir",
            is_root_checkout=False,
            branch="",
            head_ref="",
            timestamp_utc=timestamp_utc,
        )

    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook_path = hooks_dir / "pre-commit"
    guard_block = render_pre_commit_guard_block()

    if hook_path.is_file():
        existing = hook_path.read_text(encoding="utf-8")
        current_block = _extract_guard_block(existing)
        if current_block == guard_block:
            updated = existing
        elif current_block is not None:
            updated = existing.replace(current_block, guard_block, 1)
        else:
            sep = "" if existing.endswith("\n") or not existing else "\n"
            updated = f"{existing}{sep}\n{guard_block}\n"
    else:
        updated = f"#!/bin/sh\n\n{guard_block}\n"

    hook_path.write_text(updated, encoding="utf-8", newline="\n")
    try:
        mode = hook_path.stat().st_mode
        hook_path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        pass

    hook_sha384 = hashlib.sha384(updated.encode("utf-8")).hexdigest()
    return emit_guard_receipt(
        action="install",
        repo_path=state["repo_path"],
        allowed=True,
        reason="guard_installed",
        is_root_checkout=bool(state["is_root_checkout"]),
        branch=str(state["branch"]),
        head_ref=str(state["head_ref"]),
        timestamp_utc=timestamp_utc,
        extra={
            "hook_path": str(hook_path),
            "hook_sha384": hook_sha384,
        },
    )


def verify_root_main_commit_guard(
    repo_path: str | pathlib.Path,
    *,
    timestamp_utc: str | None = None,
) -> dict[str, Any]:
    """Verify `.git/hooks/pre-commit` contains the exact unmodified guard block."""
    state = inspect_checkout_state(repo_path)
    hooks_dir = _resolve_hooks_dir(repo_path)
    if hooks_dir is None:
        return emit_guard_receipt(
            action="verify",
            repo_path=state["repo_path"],
            allowed=False,
            reason="invalid_or_missing_git_dir",
            is_root_checkout=False,
            branch="",
            head_ref="",
            timestamp_utc=timestamp_utc,
        )

    hook_path = hooks_dir / "pre-commit"
    if not hook_path.is_file():
        return emit_guard_receipt(
            action="verify",
            repo_path=state["repo_path"],
            allowed=False,
            reason="pre_commit_hook_missing",
            is_root_checkout=bool(state["is_root_checkout"]),
            branch=str(state["branch"]),
            head_ref=str(state["head_ref"]),
            timestamp_utc=timestamp_utc,
            extra={"hook_path": str(hook_path)},
        )

    content = hook_path.read_text(encoding="utf-8")
    current_block = _extract_guard_block(content)
    expected_block = render_pre_commit_guard_block()
    if current_block is None:
        return emit_guard_receipt(
            action="verify",
            repo_path=state["repo_path"],
            allowed=False,
            reason="guard_block_missing",
            is_root_checkout=bool(state["is_root_checkout"]),
            branch=str(state["branch"]),
            head_ref=str(state["head_ref"]),
            timestamp_utc=timestamp_utc,
            extra={"hook_path": str(hook_path)},
        )

    if current_block != expected_block:
        return emit_guard_receipt(
            action="verify",
            repo_path=state["repo_path"],
            allowed=False,
            reason="guard_block_tampered",
            is_root_checkout=bool(state["is_root_checkout"]),
            branch=str(state["branch"]),
            head_ref=str(state["head_ref"]),
            timestamp_utc=timestamp_utc,
            extra={"hook_path": str(hook_path)},
        )

    hook_sha384 = hashlib.sha384(content.encode("utf-8")).hexdigest()
    return emit_guard_receipt(
        action="verify",
        repo_path=state["repo_path"],
        allowed=True,
        reason="guard_verified",
        is_root_checkout=bool(state["is_root_checkout"]),
        branch=str(state["branch"]),
        head_ref=str(state["head_ref"]),
        timestamp_utc=timestamp_utc,
        extra={
            "hook_path": str(hook_path),
            "hook_sha384": hook_sha384,
        },
    )


__all__ = [
    "GUARD_MARKER_BEGIN",
    "GUARD_MARKER_END",
    "PROTECTED_BRANCH",
    "PROTECTED_REF",
    "RECEIPT_SCHEMA_VERSION",
    "RELEASE_OVERRIDE_ENV",
    "compute_guard_receipt_sha384",
    "emit_guard_receipt",
    "evaluate_root_main_commit_guard",
    "inspect_checkout_state",
    "install_root_main_commit_guard",
    "render_pre_commit_guard_block",
    "verify_guard_receipt",
    "verify_root_main_commit_guard",
]
