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


def cmd_milestone(args: argparse.Namespace) -> int:
    _resolve_repo = _facade_attr("resolve_repo", resolve_repo)
    _roadmap_sync = _facade_attr("roadmap_sync", roadmap_sync)

    repo = _resolve_repo(args.repo)
    action = args.milestone_action
    if action == "list":
        result = _roadmap_sync.list_milestones(repo, state=args.state)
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
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"Created milestone #{result.get('number')}: {result.get('title')}")
        return 0
    if action == "close":
        result = _roadmap_sync.close_milestone(
            repo,
            number=args.number,
            title=args.title,
        )
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"Closed milestone #{result.get('number')}: {result.get('title')}")
        return 0
    if action == "assign":
        result = _roadmap_sync.assign_milestone(
            repo,
            issue_number=args.issue,
            number=args.number,
            title=args.title,
        )
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            ms = result.get("milestone") or {}
            print(f"Assigned issue #{args.issue} to milestone #{ms.get('number')}: {ms.get('title')}")
        return 0
    raise ValueError(f"Unknown milestone action: {action!r}")


def cmd_project_sync(args: argparse.Namespace) -> int:
    _resolve_repo = _facade_attr("resolve_repo", resolve_repo)
    _roadmap_sync = _facade_attr("roadmap_sync", roadmap_sync)

    repo = _resolve_repo(args.repo)
    result = _roadmap_sync.sync_project_v2(
        repo,
        project_number=args.project_number,
        owner=args.owner or None,
        dry_run=bool(args.dry_run),
    )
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

    repo = _resolve_repo(args.repo)
    result = _roadmap_sync.export_roadmap(
        repo,
        out_path=args.out,
        check=bool(args.check),
    )
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        if args.check:
            status = "IN SYNC" if result.get("in_sync") else f"DRIFT ({result.get('reason')})"
            print(f"{status}: {result.get('out_path')}")
        else:
            print(
                f"Exported roadmap to {result.get('out_path')} "
                f"({result.get('milestones')} milestones, {result.get('issues')} issues, "
                f"{result.get('bytes')} bytes)"
            )
    if args.check:
        return 0 if result.get("in_sync") else 1
    return 0
