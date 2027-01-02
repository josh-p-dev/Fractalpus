from __future__ import annotations

import json
import os
import pathlib
from typing import Any

from ._shared import get_org_bus


def parse_git_worktree_porcelain(text: str) -> list[dict[str, Any]]:
    """Parse `git worktree list --porcelain` output into structured dicts."""
    worktrees: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None

    def _flush() -> None:
        nonlocal cur
        if cur is not None and cur.get("path"):
            worktrees.append(cur)
        cur = None

    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line:
            _flush()
            continue
        if line.startswith("worktree "):
            _flush()
            cur = {
                "path": line[len("worktree "):].strip(),
                "head": "",
                "branch": "",
                "detached": False,
                "bare": False,
                "prunable": False,
            }
        elif cur is None:
            continue
        elif line.startswith("HEAD "):
            cur["head"] = line[len("HEAD "):].strip()
        elif line.startswith("branch "):
            b = line[len("branch "):].strip()
            if b.startswith("refs/heads/"):
                b = b[len("refs/heads/"):]
            cur["branch"] = b
        elif line == "detached":
            cur["detached"] = True
        elif line == "bare":
            cur["bare"] = True
        elif line == "prunable" or line.startswith("prunable "):
            cur["prunable"] = True
    _flush()
    return worktrees


def _norm_resolved_path(path: str | pathlib.Path) -> str:
    ob = get_org_bus()
    return os.path.normcase(str(ob._canonical_path(path)))


def _run_cmd_capture(cmd: list[str], *, cwd: pathlib.Path | None = None) -> tuple[int, str, str]:
    import subprocess
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except OSError as exc:
        return 127, "", str(exc)


def _extract_active_from_manifest(
    manifest_path: str,
    *,
    strict: bool = False,
) -> tuple[set[str], set[str]]:
    ob = get_org_bus()
    active_branches: set[str] = set()
    active_paths: set[str] = set()
    raw = str(manifest_path or "").strip()
    if not raw:
        return active_branches, active_paths
    mp = pathlib.Path(raw)
    if not mp.is_file():
        raise ValueError(f"Explicit --manifest not found: {mp}")
    try:
        data = json.loads(mp.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        if strict:
            raise ValueError(f"Explicit --manifest contains invalid JSON ({mp}): {exc}") from exc
        raise ValueError(f"Manifest contains invalid JSON ({mp}): {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Manifest root must be a JSON object: {mp}")
    convs = data.get("conversations")
    if convs is not None and not isinstance(convs, list):
        raise ValueError(f"Manifest 'conversations' must be a list: {mp}")
    for entry in ob._safe_list(convs):
        if not isinstance(entry, dict):
            continue
        status = str(entry.get("status") or "").strip().lower()
        if status in ob.TERMINAL_SHIFT_STATUSES:
            continue
        for bk in ("branch", "git_branch"):
            bv = ob._norm_branch_ref(entry.get(bk))
            if bv:
                active_branches.add(bv)
        for pk in ("worktree_path", "worktree"):
            pv = str(entry.get(pk) or "").strip()
            if pv:
                active_paths.add(pv)
    return active_branches, active_paths


def collect_live_shift_snapshot(
    *,
    repo_root: pathlib.Path,
    ops_dir: pathlib.Path | None = None,
    gh_repo: str = "",
    manifest_path: pathlib.Path | None = None,
    run_cmd: Any = None,
) -> dict[str, Any]:
    ob = get_org_bus()
    return ob.org_bus_supervisor.collect_live_shift_snapshot(
        repo_root=repo_root,
        ops_dir=ops_dir,
        gh_repo=gh_repo,
        manifest_path=manifest_path,
        run_cmd=run_cmd or ob._run_cmd_capture,
        check_done_fn=ob._check_matching_done_sentinel,
        parse_worktree_fn=ob.parse_git_worktree_porcelain,
    )


def _retire_conversation_quiet(cid: str, *, archive: bool = True, prefix: str = "[SHIFT-ENDED]") -> dict[str, Any]:
    ob = get_org_bus()
    return ob.org_bus_supervisor._retire_conversation_quiet(
        cid,
        archive=archive,
        prefix=prefix,
        call_cs_fn=ob.call_cs,
    )


def _run_lifecycle_action(**kwargs: Any) -> int:
    ob = get_org_bus()
    return ob.org_bus_supervisor._run_lifecycle_action(
        snapshot_fn=ob.collect_live_shift_snapshot,
        validate_packet_fn=ob.validate_json_packet,
        call_cs_fn=ob.call_cs,
        load_config_fn=ob.config_loader.load_config,
        resolve_paths_fn=ob.config_loader.resolve_paths,
        resolve_shift_budgets_fn=ob.config_loader.resolve_shift_budgets,
        resolve_shifts_dir_fn=ob._resolve_shifts_dir_for_manifest,
        **kwargs,
    )


def ensure_root_main_commit_guard(
    repo_path: str | pathlib.Path,
    *,
    timestamp_utc: str | None = None,
) -> dict[str, Any]:
    """Install/ensure the root-checkout `main` direct-commit guard for `repo_path`."""
    from .root_main_commit_guard import install_root_main_commit_guard

    return install_root_main_commit_guard(repo_path, timestamp_utc=timestamp_utc)


def verify_root_main_commit_guard_for_repo(
    repo_path: str | pathlib.Path,
    *,
    timestamp_utc: str | None = None,
) -> dict[str, Any]:
    """Verify the root-checkout `main` direct-commit guard installed at `repo_path`."""
    from .root_main_commit_guard import verify_root_main_commit_guard

    return verify_root_main_commit_guard(repo_path, timestamp_utc=timestamp_utc)


def heal_stale_worktree_locks(
    repo_path: str | pathlib.Path,
    *,
    min_age_seconds: float = 60.0,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Detect and heal stale `.git/index.lock` files and orphaned worktree admin entries."""
    from .worktree_lock_healer import heal_stale_worktree_locks as _heal

    return _heal(repo_path, min_age_seconds=min_age_seconds, dry_run=dry_run)
