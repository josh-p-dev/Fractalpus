"""Milestone, Project v2 sync, and roadmap export commands for gh_board."""

from __future__ import annotations

import argparse
import json
import sys

from ._common import (
    _facade_attr,
    resolve_repo,
    roadmap_sync,
)


def _require_repo(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(f"Repository must be a non-empty string, got {type(value).__name__}.")  # noqa: TRY004
    repo = value.strip()
    if not repo:
        raise ValueError("Repository cannot be empty.")
    return repo


def _require_positive_int(value: object, *, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{label} must be a positive integer, got {value!r}.")
    return value


def cmd_milestone(args: argparse.Namespace) -> int:
    _resolve_repo = _facade_attr("resolve_repo", resolve_repo)
    _roadmap_sync = _facade_attr("roadmap_sync", roadmap_sync)

    repo = _require_repo(_resolve_repo(args.repo))
    action = args.milestone_action
    if action == "list":
        result = _roadmap_sync.list_milestones(repo, state=args.state)
        if not isinstance(result, list) or not all(isinstance(ms, dict) for ms in result):
            raise ValueError("list_milestones must return a list of dicts.")
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            for ms in result:
                print(f"#{ms.get('number')} [{ms.get('state')}] {ms.get('title')}")
        return 0
    if action == "create":
        title = _roadmap_sync.read_text_arg(
            (args.title if args.title is not None else None),
            (args.title_file if args.title_file is not None else None),
            label="title",
        ).strip()
        if not title:
            raise ValueError("Milestone title cannot be empty.")
        description = ""
        if args.description is not None or args.body_file is not None:
            description = _roadmap_sync.read_text_arg(
                args.description,
                args.body_file,
                label="description",
            )
        result = _roadmap_sync.create_milestone(
            repo,
            title=title,
            description=description,
            due_on=args.due_on or None,
        )
        if not isinstance(result, dict):
            raise ValueError("create_milestone must return a dict.")
        _require_positive_int(result.get("number"), label="Milestone number")
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"Created milestone #{result.get('number')}: {result.get('title')}")
        return 0
    if action == "close":
        has_title = bool(str(args.title or "").strip())
        if args.number is None and not has_title:
            raise ValueError("Milestone close requires either --number or a non-empty --title.")
        number = (
            _require_positive_int(args.number, label="Milestone number")
            if args.number is not None
            else None
        )
        result = _roadmap_sync.close_milestone(
            repo,
            number=number,
            title=args.title,
        )
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"Closed milestone #{result.get('number')}: {result.get('title')}")
        return 0
    if action == "assign":
        issue_number = _require_positive_int(args.issue, label="Issue number")
        has_title = bool(str(args.title or "").strip())
        if args.number is None and not has_title:
            raise ValueError("Milestone assign requires either --number or a non-empty --title.")
        number = (
            _require_positive_int(args.number, label="Milestone number")
            if args.number is not None
            else None
        )
        result = _roadmap_sync.assign_milestone(
            repo,
            issue_number=issue_number,
            number=number,
            title=args.title,
        )
        if not isinstance(result, dict):
            raise ValueError("assign_milestone must return a dict.")
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            ms = result.get("milestone") or {}
            print(f"Assigned issue #{issue_number} to milestone #{ms.get('number')}: {ms.get('title')}")
        return 0
    raise ValueError(f"Unknown milestone action: {action!r}")


def cmd_project_sync(args: argparse.Namespace) -> int:
    _resolve_repo = _facade_attr("resolve_repo", resolve_repo)
    _roadmap_sync = _facade_attr("roadmap_sync", roadmap_sync)

    repo = _require_repo(_resolve_repo(args.repo))
    project_number = _require_positive_int(args.project_number, label="Project number")
    result = _roadmap_sync.sync_project_v2(
        repo,
        project_number=project_number,
        owner=args.owner or None,
        dry_run=bool(args.dry_run),
    )
    if not isinstance(result, dict):
        raise ValueError("sync_project_v2 must return a dict.")  # noqa: TRY004
    if result.get("ok") is False:
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            err = result.get("error") or "Project sync failed."
            rem = result.get("remediation")
            msg = f"ERROR: {err}"
            if rem:
                msg += f"\nRemediation: {rem}"
            print(msg, file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        mode = "DRY-RUN" if result.get("dry_run") else "SYNCED"
        print(
            f"{mode}: project #{result.get('project_number')} ({result.get('owner')}) — "
            f"planned_additions={len(result.get('planned_additions') or [])}, "
            f"planned_status_updates={len(result.get('planned_status_updates') or [])}"
        )
    return 0


def cmd_roadmap_export(args: argparse.Namespace) -> int:
    _resolve_repo = _facade_attr("resolve_repo", resolve_repo)
    _roadmap_sync = _facade_attr("roadmap_sync", roadmap_sync)

    repo = _require_repo(_resolve_repo(args.repo))
    result = _roadmap_sync.export_roadmap(
        repo,
        out_path=args.out,
        check=bool(args.check),
    )
    if not isinstance(result, dict):
        raise ValueError("export_roadmap must return a dict.")  # noqa: TRY004
    in_sync = result.get("in_sync") is True
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        if args.check:
            status = "IN SYNC" if in_sync else f"DRIFT ({result.get('reason')})"
            print(f"{status}: {result.get('out_path')}")
        else:
            print(
                f"Exported roadmap to {result.get('out_path')} "
                f"({result.get('milestones')} milestones, {result.get('issues')} issues, "
                f"{result.get('bytes')} bytes)"
            )
    if args.check:
        return 0 if in_sync else 1
    return 0


def verify_roadmap_sync_snapshot(
    source_snapshot: object,
    synced_snapshot: object,
    *,
    expected_digest: str | None = None,
) -> dict[str, object]:
    """Read-only delegation helper to verify roadmap sync snapshot parity."""
    from .project_roadmap_sync_verifier import verify_project_roadmap_sync

    return verify_project_roadmap_sync(
        source_snapshot,
        synced_snapshot,
        expected_digest=expected_digest,
    ).to_dict()
