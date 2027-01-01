"""Autonomic heartbeat cell for GitHub Discussions feedback intake."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from fractalpus.feedback.discussion_ingestor import ingest_discussions

try:
    from fractalpus.feedback import discussion_sync
except ImportError:
    discussion_sync = None  # type: ignore[assignment]

DEFAULT_FEEDBACK_INTAKE_INTERVAL_SEC: float = 900.0


def _has_github_remote(repo_root: Path) -> bool:
    """Return True if ``.git/config`` contains a GitHub remote URL."""
    git_config = repo_root / ".git" / "config"
    if not git_config.is_file():
        return False
    try:
        content = git_config.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return False
    return "github.com" in content.lower()


def run_feedback_intake_tick(
    *,
    repo_root: str | Path | None = None,
    dry_run: bool = False,
    fetcher: Any = None,
    now_ts: float | None = None,
    auto_comment_intake: bool = True,
) -> dict[str, Any]:
    """Run one cadence-gated GitHub Discussions feedback intake tick."""
    del now_ts
    if repo_root is None:
        return {"ok": True, "skipped": True, "reason": "no_repo_root"}

    root = Path(repo_root).expanduser()
    if fetcher is None:
        if shutil.which("gh") is None:
            return {"ok": True, "skipped": True, "reason": "gh_missing"}
        if not _has_github_remote(root):
            return {"ok": True, "skipped": True, "reason": "no_github_remote"}

    result = ingest_discussions(
        repo_root=root,
        dry_run=dry_run,
        fetcher=fetcher,
        sync_intake_receipts=auto_comment_intake,
    )
    if discussion_sync is not None:
        try:
            sync_res = discussion_sync.sync_discussions(
                repo_root=root,
                repo_slug=None,
                dry_run=dry_run,
                fetcher=fetcher,
                auto_comment_intake=auto_comment_intake,
            )
        except (OSError, ValueError, TypeError, RuntimeError, KeyError, AttributeError) as exc:
            sync_res = {"ok": False, "error": str(exc)}
        if isinstance(result, dict):
            result["discussion_sync"] = sync_res
    elif isinstance(result, dict):
        result["discussion_sync"] = {
            "ok": False,
            "skipped": True,
            "reason": "discussion_sync_unavailable",
        }
    return result


def get_discussion_intake_subsystem_spec() -> dict[str, Any]:
    """Return the drop-in autopilot SUBSYSTEM_SPEC for discussion intake."""
    from fractalpus.autopilot.subsystems.discussion_intake import SUBSYSTEM_SPEC

    return SUBSYSTEM_SPEC


__all__ = [
    "DEFAULT_FEEDBACK_INTAKE_INTERVAL_SEC",
    "get_discussion_intake_subsystem_spec",
    "run_feedback_intake_tick",
]
