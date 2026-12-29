"""Cellular CLI command: ``fractalpus projects``."""

from __future__ import annotations

import argparse
import json
from typing import Any, Callable

from fractalpus.commands import CommandSpec


def _emit_result(
    result: dict[str, Any],
    *,
    as_json: bool,
    human_formatter: Callable[[dict[str, Any]], str],
) -> int:
    if as_json:
        print(json.dumps(result, indent=2))
    else:
        print(human_formatter(result))
    return 0 if result.get("ok") else 1


def _format_discover_human(result: dict[str, Any]) -> str:
    if not result.get("ok"):
        return f"ERROR: {result.get('error', 'discover_failed')} {result.get('message', '')}".strip()
    projects = result.get("projects") or []
    lines = [
        f"Discovered {len(projects)} project(s) across {result.get('total_conversations', 0)} conversation(s)."
    ]
    for proj in projects:
        pid = proj.get("project_id", "")
        count = proj.get("conversation_count", 0)
        l0s = proj.get("active_l0_sessions") or []
        workspaces = ", ".join(str(w) for w in (proj.get("workspaces") or []))
        lines.append(f"  - {pid}: {count} conv(s), {len(l0s)} active L0 | {workspaces}")
    matched = result.get("matched_project_id")
    if matched:
        lines.append(f"Matched project_id: {matched}")
    guidance = result.get("guidance") or []
    if guidance:
        lines.append("Guidance:")
        for item in guidance:
            lines.append(f"  * {item}")
    return "\n".join(lines)


def _format_bootstrap_human(result: dict[str, Any]) -> str:
    if not result.get("ok"):
        lines = [f"ERROR: {result.get('error', 'bootstrap_failed')}"]
        if result.get("message"):
            lines.append(f"  {result['message']}")
        for item in result.get("guidance") or []:
            lines.append(f"  * {item}")
        return "\n".join(lines)
    action = "Created" if result.get("created") else "Updated"
    return (
        f"{action} {result.get('config_path')} "
        f"(antigravity_project_id={result.get('antigravity_project_id')})"
    )


def _format_launch_human(result: dict[str, Any]) -> str:
    if not result.get("ok"):
        detail = result.get("error") or result.get("stderr") or f"rc={result.get('returncode')}"
        return f"ERROR: launch failed ({detail})"
    mode = " [dry-run]" if result.get("dry_run") else ""
    cid = result.get("conversation_id") or "(none)"
    return (
        f"Launched L0{mode}: project_id={result.get('project_id')} "
        f"repo={result.get('repo_path')} conversation_id={cid}"
    )


def _format_transfer_human(result: dict[str, Any]) -> str:
    if not result.get("ok"):
        detail = result.get("error") or "transfer_failed"
        return f"ERROR: transfer-swarm failed ({detail})"
    fences = ", ".join(str(f) for f in (result.get("disjoint_file_fences") or [])) or "(none)"
    return (
        f"Transfer {result.get('transfer_id')}: {result.get('from_l0_cid')} -> "
        f"{result.get('to_project_id')} ({result.get('target_repo_path')})\n"
        f"  handoff: {result.get('handoff_md_path')}\n"
        f"  inbox:   {result.get('inbox_message_path')}\n"
        f"  fences:  {fences}\n"
        f"  cross_project_send_message_used: {result.get('cross_project_send_message_used')}"
    )


def _cmd_discover(args: argparse.Namespace) -> int:
    from fractalpus.projects.discovery import discover_projects

    result = discover_projects(repo_path=getattr(args, "repo", None))
    return _emit_result(result, as_json=bool(getattr(args, "json", False)), human_formatter=_format_discover_human)


def _cmd_bootstrap(args: argparse.Namespace) -> int:
    from fractalpus.projects.bootstrap import bootstrap_project

    result = bootstrap_project(
        args.repo,
        project_id=getattr(args, "project_id", None),
        gear=getattr(args, "gear", None),
        github_repo=getattr(args, "github_repo", None),
    )
    return _emit_result(result, as_json=bool(getattr(args, "json", False)), human_formatter=_format_bootstrap_human)


def _cmd_launch(args: argparse.Namespace) -> int:
    from fractalpus.projects.launcher import launch_project_l0

    result = launch_project_l0(
        args.project_id,
        args.repo,
        args.brief_file,
        slot=getattr(args, "slot", None),
        title=getattr(args, "title", None),
        epic=getattr(args, "epic", None),
        issue=getattr(args, "issue", None),
        model=getattr(args, "model", None),
        dry_run=bool(getattr(args, "dry_run", False)),
    )
    return _emit_result(result, as_json=bool(getattr(args, "json", False)), human_formatter=_format_launch_human)


def _cmd_transfer_swarm(args: argparse.Namespace) -> int:
    from fractalpus.projects.transfer import transfer_swarm

    fences = list(getattr(args, "fence", None) or [])
    result = transfer_swarm(
        args.from_l0_cid,
        args.to_project_id,
        args.target_repo,
        brief_file=getattr(args, "brief_file", None),
        disjoint_file_fences=fences or None,
        summary=str(getattr(args, "summary", "") or ""),
        slot=getattr(args, "slot", None),
        title=getattr(args, "title", None),
        dry_run=bool(getattr(args, "dry_run", False)),
    )
    return _emit_result(result, as_json=bool(getattr(args, "json", False)), human_formatter=_format_transfer_human)


def cmd_projects(args: argparse.Namespace) -> int:
    sub_func = getattr(args, "projects_func", None)
    if callable(sub_func):
        return int(sub_func(args))
    print("Usage: fractalpus projects {discover,bootstrap,launch,transfer-swarm} ...")
    return 1


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_projects = subparsers.add_parser(
        "projects",
        help="Discover, bootstrap, launch, and transfer swarms across Antigravity projects.",
    )
    p_projects.set_defaults(func=cmd_projects)
    proj_sub = p_projects.add_subparsers(dest="projects_command")

    p_discover = proj_sub.add_parser(
        "discover",
        help="Discover Antigravity projects and active L0 sessions from ConversationService.",
    )
    p_discover.add_argument("--repo", default=None, help="Optional repository path to match against discovered projects.")
    p_discover.add_argument("--json", action="store_true", help="Output JSON.")
    p_discover.set_defaults(func=cmd_projects, projects_func=_cmd_discover)

    p_bootstrap = proj_sub.add_parser(
        "bootstrap",
        help="Idempotently stamp .ops/fractalpus.json with antigravity_project_id.",
    )
    p_bootstrap.add_argument("--repo", required=True, help="Target repository directory.")
    p_bootstrap.add_argument("--project-id", default=None, help="Explicit Antigravity project ID.")
    p_bootstrap.add_argument("--gear", default=None, help="Optional active gear to store under gear_state.active_gear.")
    p_bootstrap.add_argument("--github-repo", default=None, help="Optional GitHub repo (owner/repo) under github.repo.")
    p_bootstrap.add_argument("--json", action="store_true", help="Output JSON.")
    p_bootstrap.set_defaults(func=cmd_projects, projects_func=_cmd_bootstrap)

    p_launch = proj_sub.add_parser(
        "launch",
        help="Launch a pinned L0 session in a target Antigravity project.",
    )
    p_launch.add_argument("--project-id", required=True, help="Target Antigravity project ID.")
    p_launch.add_argument("--repo", required=True, help="Target repository directory.")
    p_launch.add_argument("--brief-file", required=True, help="Path to L0 brief markdown/text file.")
    p_launch.add_argument("--slot", default=None, help="Optional slot label for bus launch-one.")
    p_launch.add_argument("--title", default=None, help="Optional conversation title.")
    p_launch.add_argument("--epic", type=int, default=None, help="Optional epic issue number.")
    p_launch.add_argument("--issue", type=int, default=None, help="Optional issue number.")
    p_launch.add_argument("--model", default=None, help="Optional model override.")
    p_launch.add_argument("--dry-run", action="store_true", help="Build and return command without executing.")
    p_launch.add_argument("--json", action="store_true", help="Output JSON.")
    p_launch.set_defaults(func=cmd_projects, projects_func=_cmd_launch)

    p_transfer = proj_sub.add_parser(
        "transfer-swarm",
        help="Create a fenced cross-project handoff and launch a target-project L0 without cross-project send_message.",
    )
    p_transfer.add_argument("--from-l0-cid", required=True, help="Source L0 conversation ID.")
    p_transfer.add_argument("--to-project-id", required=True, help="Target Antigravity project ID.")
    p_transfer.add_argument("--target-repo", required=True, help="Target repository directory.")
    p_transfer.add_argument("--brief-file", default=None, help="Optional explicit brief file (defaults to written handoff).")
    p_transfer.add_argument("--fence", action="append", default=[], help="Disjoint file fence glob (repeatable).")
    p_transfer.add_argument("--summary", default="", help="Optional handoff summary text.")
    p_transfer.add_argument("--slot", default=None, help="Optional slot label for target L0 launch.")
    p_transfer.add_argument("--title", default=None, help="Optional title for target L0 launch.")
    p_transfer.add_argument("--dry-run", action="store_true", help="Write handoff artifacts and dry-run target L0 launch.")
    p_transfer.add_argument("--json", action="store_true", help="Output JSON.")
    p_transfer.set_defaults(func=cmd_projects, projects_func=_cmd_transfer_swarm)

    return p_projects


COMMAND_SPEC = CommandSpec(
    name="projects",
    help="Discover, bootstrap, launch, and transfer swarms across Antigravity projects.",
    register_parser=register_parser,
    handler=cmd_projects,
    group="org",
)
