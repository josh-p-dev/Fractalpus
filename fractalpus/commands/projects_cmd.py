"""Cellular CLI command: ``fractalpus projects``."""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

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


def _resolve_signing_key(args: argparse.Namespace) -> tuple[str | None, str | None]:
    """Resolve signing key from env var name or UTF-8 key file without exposing the key."""
    env_name = getattr(args, "signing_key_env", None)
    key_file = getattr(args, "signing_key_file", None)
    if env_name and key_file:
        return None, "Specify only one of --signing-key-env or --signing-key-file."
    if not env_name and not key_file:
        return None, "Missing signing key: provide --signing-key-env or --signing-key-file."
    if env_name:
        norm_env = str(env_name).strip()
        if not norm_env:
            return None, "--signing-key-env must be a non-empty environment variable name."
        raw = os.environ.get(norm_env, "")
        key = raw.strip()
        if not key:
            return None, f"Signing key environment variable {norm_env!r} is unset or empty."
        return key, None
    key_path = Path(str(key_file))
    try:
        key = key_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None, f"Unable to read signing key file: {key_path}"
    if not key:
        return None, f"Signing key file is empty: {key_path}"
    return key, None


def _load_mailbox_payload(args: argparse.Namespace) -> tuple[dict[str, Any] | None, str | None]:
    raw_json = getattr(args, "payload_json", None)
    payload_file = getattr(args, "payload_file", None)
    if raw_json is not None and payload_file is not None:
        return None, "Specify only one of --payload-json or --payload-file."
    if raw_json is None and payload_file is None:
        return None, "Missing payload: provide --payload-json or --payload-file."
    try:
        if payload_file is not None:
            raw_text = Path(str(payload_file)).read_text(encoding="utf-8")
        else:
            raw_text = str(raw_json)
        parsed = json.loads(raw_text)
    except OSError as exc:
        return None, f"Unable to read payload file: {exc}"
    except json.JSONDecodeError as exc:
        return None, f"Invalid JSON payload: {exc}"
    if not isinstance(parsed, dict) or not parsed:
        return None, "Payload must be a non-empty JSON object."
    return parsed, None


def _format_mailbox_send_human(result: dict[str, Any]) -> str:
    if not result.get("ok"):
        return f"ERROR: mailbox send failed ({result.get('error', 'send_failed')})"
    return (
        f"Sent mailbox capsule {result.get('message_id')} (seq={result.get('seq')}): "
        f"{result.get('from_project_id')} -> {result.get('to_project_id')} [topic={result.get('topic')}]\n"
        f"  inbox:  {result.get('target_inbox_path')}\n"
        f"  outbox: {result.get('source_outbox_path')}"
    )


def _format_mailbox_read_human(result: dict[str, Any]) -> str:
    if not result.get("ok"):
        return f"ERROR: mailbox read failed ({result.get('error', 'read_failed')})"
    verified = result.get("verified") or []
    rejected = result.get("rejected") or []
    lines = [f"Mailbox inbox: {len(verified)} verified, {len(rejected)} rejected."]
    for item in verified:
        lines.append(
            f"  [OK] {item.get('message_id')} seq={item.get('seq')} "
            f"{item.get('from_project_id')} -> {item.get('to_project_id')} topic={item.get('topic')}"
        )
    for item in rejected:
        lines.append(
            f"  [REJECTED] {item.get('message_id') or item.get('envelope_path')}: {item.get('reason')}"
        )
    return "\n".join(lines)


def _format_mailbox_ack_human(result: dict[str, Any]) -> str:
    if not result.get("ok"):
        return f"ERROR: mailbox ack failed ({result.get('error', 'ack_failed')})"
    return (
        f"Acked mailbox message {result.get('message_id')} (status={result.get('status')}):\n"
        f"  target_ack: {result.get('target_ack_path')}\n"
        f"  source_ack: {result.get('source_ack_path')}"
    )


def _format_mailbox_verify_human(result: dict[str, Any]) -> str:
    if not result.get("ok"):
        reason = result.get("reason") or result.get("error") or "verification_failed"
        return f"INVALID mailbox envelope: {reason}"
    return (
        f"VALID mailbox envelope {result.get('message_id')} (seq={result.get('seq')}): "
        f"{result.get('from_project_id')} -> {result.get('to_project_id')} topic={result.get('topic')}"
    )


def _cmd_mailbox_send(args: argparse.Namespace) -> int:
    from fractalpus.projects.mailbox import MailboxError, send_mailbox_capsule

    as_json = bool(getattr(args, "json", False))
    signing_key, key_err = _resolve_signing_key(args)
    if key_err or signing_key is None:
        return _emit_result({"ok": False, "error": key_err or "missing_signing_key"}, as_json=as_json, human_formatter=_format_mailbox_send_human)
    payload, payload_err = _load_mailbox_payload(args)
    if payload_err or payload is None:
        return _emit_result({"ok": False, "error": payload_err or "invalid_payload"}, as_json=as_json, human_formatter=_format_mailbox_send_human)
    try:
        result = send_mailbox_capsule(
            args.source_repo,
            args.target_repo,
            from_project_id=args.from_project_id,
            to_project_id=args.to_project_id,
            from_l0_cid=args.from_l0_cid,
            payload=payload,
            signing_key=signing_key,
            topic=str(getattr(args, "topic", "federation") or "federation"),
            seq=getattr(args, "seq", None),
            key_id=str(getattr(args, "key_id", "default") or "default"),
        )
    except MailboxError as exc:
        result = {"ok": False, "error": str(exc)}
    return _emit_result(result, as_json=as_json, human_formatter=_format_mailbox_send_human)


def _cmd_mailbox_read(args: argparse.Namespace) -> int:
    from fractalpus.projects.mailbox import MailboxError, read_mailbox_inbox

    as_json = bool(getattr(args, "json", False))
    signing_key, key_err = _resolve_signing_key(args)
    if key_err or signing_key is None:
        return _emit_result({"ok": False, "error": key_err or "missing_signing_key"}, as_json=as_json, human_formatter=_format_mailbox_read_human)
    try:
        raw = read_mailbox_inbox(
            args.repo,
            signing_key=signing_key,
            mark_seen=bool(getattr(args, "mark_seen", False)),
        )
        result: dict[str, Any] = {"ok": True, **raw}
    except MailboxError as exc:
        result = {"ok": False, "error": str(exc)}
    return _emit_result(result, as_json=as_json, human_formatter=_format_mailbox_read_human)


def _cmd_mailbox_ack(args: argparse.Namespace) -> int:
    from fractalpus.projects.mailbox import MailboxError, ack_mailbox_message

    as_json = bool(getattr(args, "json", False))
    signing_key, key_err = _resolve_signing_key(args)
    if key_err or signing_key is None:
        return _emit_result({"ok": False, "error": key_err or "missing_signing_key"}, as_json=as_json, human_formatter=_format_mailbox_ack_human)

    message_id = getattr(args, "message_id", None)
    envelope_path = getattr(args, "envelope", None)
    if not message_id and envelope_path:
        try:
            env_data = json.loads(Path(str(envelope_path)).read_text(encoding="utf-8"))
            if isinstance(env_data, dict):
                message_id = env_data.get("message_id")
        except (OSError, json.JSONDecodeError) as exc:
            return _emit_result(
                {"ok": False, "error": f"Unable to read envelope for message_id: {exc}"},
                as_json=as_json,
                human_formatter=_format_mailbox_ack_human,
            )
    if not message_id or not str(message_id).strip():
        return _emit_result(
            {"ok": False, "error": "Provide --message-id (or --envelope containing message_id)."},
            as_json=as_json,
            human_formatter=_format_mailbox_ack_human,
        )

    try:
        result = ack_mailbox_message(
            args.target_repo,
            args.source_repo,
            message_id=str(message_id),
            ack_l0_cid=args.ack_l0_cid,
            status=str(getattr(args, "status", "acked") or "acked"),
            detail=str(getattr(args, "detail", "") or ""),
            signing_key=signing_key,
            key_id=str(getattr(args, "key_id", "default") or "default"),
        )
    except MailboxError as exc:
        result = {"ok": False, "error": str(exc)}
    return _emit_result(result, as_json=as_json, human_formatter=_format_mailbox_ack_human)


def _cmd_mailbox_verify(args: argparse.Namespace) -> int:
    from fractalpus.projects.mailbox import verify_mailbox_envelope

    as_json = bool(getattr(args, "json", False))
    signing_key, key_err = _resolve_signing_key(args)
    if key_err or signing_key is None:
        return _emit_result(
            {"ok": False, "valid": False, "error": key_err or "missing_signing_key"},
            as_json=as_json,
            human_formatter=_format_mailbox_verify_human,
        )
    raw = verify_mailbox_envelope(
        args.envelope,
        signing_key=signing_key,
        seen_store=getattr(args, "seen_store", None),
    )
    result: dict[str, Any] = {"ok": bool(raw.get("valid")), **raw}
    return _emit_result(result, as_json=as_json, human_formatter=_format_mailbox_verify_human)


def _cmd_mailbox(args: argparse.Namespace) -> int:
    mb_func = getattr(args, "mailbox_func", None)
    if callable(mb_func):
        return int(mb_func(args))
    print("Usage: fractalpus projects mailbox {send,read,ack,verify} ...")
    return 1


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


def _cmd_health(args: argparse.Namespace) -> int:
    from fractalpus.projects.multi_repo_health_snapshot import (
        collect_multi_repo_health_snapshot,
        format_multi_repo_health_snapshot,
    )

    result = collect_multi_repo_health_snapshot(
        workspace_paths=args.repos or None,
        expected_version=args.expected_version,
        stale_lock_age_seconds=args.stale_lock_age,
        include_discovered=bool(args.discover),
    )
    return _emit_result(
        result,
        as_json=bool(getattr(args, "json", False)),
        human_formatter=format_multi_repo_health_snapshot,
    )


def cmd_projects(args: argparse.Namespace) -> int:
    sub_func = getattr(args, "projects_func", None)
    if callable(sub_func):
        return int(sub_func(args))
    print("Usage: fractalpus projects {discover,bootstrap,launch,transfer-swarm,mailbox,health} ...")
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

    p_mailbox = proj_sub.add_parser(
        "mailbox",
        help="Send, read, acknowledge, and verify signed cross-project mailbox envelopes.",
    )
    p_mailbox.set_defaults(func=cmd_projects, projects_func=_cmd_mailbox)
    mb_sub = p_mailbox.add_subparsers(dest="mailbox_command")

    def _add_key_args(parser: argparse.ArgumentParser) -> None:
        key_group = parser.add_mutually_exclusive_group()
        key_group.add_argument(
            "--signing-key-env",
            default=None,
            help="Environment variable name holding the HMAC signing key.",
        )
        key_group.add_argument(
            "--signing-key-file",
            default=None,
            help="Path to a UTF-8 file containing the HMAC signing key.",
        )

    p_mb_send = mb_sub.add_parser("send", help="Pack, sign, and deliver a cross-project mailbox capsule.")
    p_mb_send.add_argument("--source-repo", required=True, help="Source repository directory.")
    p_mb_send.add_argument("--target-repo", required=True, help="Target repository directory.")
    p_mb_send.add_argument("--from-project-id", required=True, help="Sender Antigravity project ID.")
    p_mb_send.add_argument("--to-project-id", required=True, help="Recipient Antigravity project ID.")
    p_mb_send.add_argument("--from-l0-cid", required=True, help="Sender L0 conversation ID.")
    p_mb_send.add_argument("--topic", default="federation", help="Mailbox topic label (default: federation).")
    payload_group = p_mb_send.add_mutually_exclusive_group()
    payload_group.add_argument("--payload-json", default=None, help="Inline JSON object string for capsule payload.")
    payload_group.add_argument("--payload-file", default=None, help="Path to UTF-8 JSON object file for capsule payload.")
    p_mb_send.add_argument("--seq", type=int, default=None, help="Optional explicit positive sequence number.")
    p_mb_send.add_argument("--key-id", default="default", help="Optional signing key ID (default: default).")
    _add_key_args(p_mb_send)
    p_mb_send.add_argument("--json", action="store_true", help="Output JSON.")
    p_mb_send.set_defaults(func=cmd_projects, projects_func=_cmd_mailbox, mailbox_func=_cmd_mailbox_send)

    p_mb_read = mb_sub.add_parser("read", help="Scan and verify signed envelopes in a repo's mailbox inbox.")
    p_mb_read.add_argument("--repo", "--target-repo", dest="repo", required=True, help="Target repository directory.")
    p_mb_read.add_argument("--mark-seen", action="store_true", help="Record verified messages in the seen replay ledger.")
    _add_key_args(p_mb_read)
    p_mb_read.add_argument("--json", action="store_true", help="Output JSON.")
    p_mb_read.set_defaults(func=cmd_projects, projects_func=_cmd_mailbox, mailbox_func=_cmd_mailbox_read)

    p_mb_ack = mb_sub.add_parser("ack", help="Write a signed acknowledgment to both target and source repos.")
    p_mb_ack.add_argument("--target-repo", required=True, help="Target (receiving) repository directory.")
    p_mb_ack.add_argument("--source-repo", required=True, help="Source (sending) repository directory.")
    p_mb_ack.add_argument("--message-id", default=None, help="Message ID to acknowledge (or infer from --envelope).")
    p_mb_ack.add_argument("--envelope", default=None, help="Optional envelope JSON path to infer --message-id.")
    p_mb_ack.add_argument("--ack-l0-cid", required=True, help="Acknowledging L0 conversation ID.")
    p_mb_ack.add_argument("--status", default="acked", help="Ack status string (default: acked).")
    p_mb_ack.add_argument("--detail", default="", help="Optional ack detail message.")
    p_mb_ack.add_argument("--key-id", default="default", help="Optional signing key ID (default: default).")
    _add_key_args(p_mb_ack)
    p_mb_ack.add_argument("--json", action="store_true", help="Output JSON.")
    p_mb_ack.set_defaults(func=cmd_projects, projects_func=_cmd_mailbox, mailbox_func=_cmd_mailbox_ack)

    p_mb_verify = mb_sub.add_parser("verify", help="Verify a mailbox envelope fail-closed.")
    p_mb_verify.add_argument("--envelope", required=True, help="Path to mailbox envelope JSON file.")
    p_mb_verify.add_argument("--seen-store", default=None, help="Optional path to seen-ledger JSON for replay checks.")
    _add_key_args(p_mb_verify)
    p_mb_verify.add_argument("--json", action="store_true", help="Output JSON.")
    p_mb_verify.set_defaults(func=cmd_projects, projects_func=_cmd_mailbox, mailbox_func=_cmd_mailbox_verify)

    p_health = proj_sub.add_parser(
        "health",
        help="Collect a read-only multi-repo workspace health snapshot.",
    )
    p_health.add_argument(
        "--repo",
        "--repos",
        action="append",
        default=[],
        dest="repos",
        help="Workspace repository path to inspect (repeatable).",
    )
    p_health.add_argument(
        "--expected-version",
        default=None,
        help="Expected fractalpus plugin/wheel version for skew detection.",
    )
    p_health.add_argument(
        "--stale-lock-age",
        type=float,
        default=900.0,
        help="Age threshold in seconds for flagging stale lockfiles (default: 900.0).",
    )
    p_health.add_argument(
        "--discover",
        action="store_true",
        help="Include workspaces discovered via ConversationService.",
    )
    p_health.add_argument("--json", action="store_true", help="Output JSON.")
    p_health.set_defaults(func=cmd_projects, projects_func=_cmd_health)

    return p_projects


COMMAND_SPEC = CommandSpec(
    name="projects",
    help="Discover, bootstrap, launch, and transfer swarms across Antigravity projects.",
    register_parser=register_parser,
    handler=cmd_projects,
    group="org",
)
