"""Cross-project epistemic memory federation CLI cell (federate: publish, pull, status)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

PRIORITY = 100


def _emit(args: argparse.Namespace, payload: dict[str, Any], text_line: str) -> None:
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(text_line)


def _read_input_item(input_arg: str) -> dict[str, Any]:
    if input_arg == "-":
        raw_text = sys.stdin.read()
    else:
        raw_text = Path(input_arg).read_text(encoding="utf-8")
    parsed = json.loads(raw_text)
    if not isinstance(parsed, dict):
        raise TypeError("Input item must be a JSON object.")
    return parsed


def _parse_kinds(raw_kinds: list[str] | None) -> list[str] | None:
    if not raw_kinds:
        return None
    out: list[str] = []
    for entry in raw_kinds:
        for part in str(entry).split(","):
            cleaned = part.strip()
            if cleaned:
                out.append(cleaned)
    return out or None


def cmd_federate(args: argparse.Namespace) -> int:
    from fractalpus.federation_v2 import (
        AirgapBlockedError,
        BucketAViolationError,
        ConsentRequiredError,
        IntegrityError,
        hub_status,
        opt_in_federation,
        publish_item,
        pull_items,
    )

    subcmd = str(getattr(args, "federate_command", "") or "").strip()
    repo_root = Path(getattr(args, "repo", None) or ".").resolve()
    hub_dir = getattr(args, "hub_dir", None)
    airgap = bool(getattr(args, "airgap", False))
    forbidden = list(getattr(args, "forbidden", None) or ())

    try:
        if subcmd == "publish":
            if getattr(args, "opt_in", False):
                opt_in_federation(repo_root, enabled=True, forbidden_identifiers=forbidden)
            item = _read_input_item(str(args.input))
            if getattr(args, "kind", None):
                item["kind"] = str(args.kind)
            if getattr(args, "title", None):
                item["title"] = str(args.title)
            receipt = publish_item(
                repo_root,
                item,
                hub_dir=hub_dir,
                airgap=airgap,
                ttl_days=int(getattr(args, "ttl_days", 30)),
                forbidden_identifiers=forbidden,
            )
            payload = {"ok": True, "command": "federate publish", **receipt.to_dict()}
            _emit(
                args,
                payload,
                f"federate publish item_id={receipt.item_id} kind={receipt.kind} hash={receipt.content_hash[:12]}",
            )
            return 0

        if subcmd == "pull":
            if getattr(args, "opt_in", False):
                opt_in_federation(repo_root, enabled=True, forbidden_identifiers=forbidden)
            kinds = _parse_kinds(getattr(args, "kind", None))
            report = pull_items(
                repo_root,
                hub_dir=hub_dir,
                kinds=kinds,
                airgap=airgap,
                forbidden_identifiers=forbidden,
            )
            payload = {"ok": True, "command": "federate pull", **report.to_dict()}
            _emit(
                args,
                payload,
                f"federate pull scanned={report.total_scanned} imported={len(report.imported)} "
                f"skipped={len(report.skipped_duplicate)} expired={len(report.excluded_expired)}",
            )
            return 0

        if subcmd == "status":
            status = hub_status(
                repo_path=repo_root,
                hub_dir=hub_dir,
                airgap=airgap,
                prune_expired=bool(getattr(args, "prune_expired", False)),
            )
            payload = {"ok": True, "command": "federate status", **status.to_dict()}
            _emit(
                args,
                payload,
                f"federate status hub={status.hub_dir} airgap={status.airgap_mode} "
                f"active={status.active_items} expired={status.expired_items} pruned={status.pruned_expired}",
            )
            return 0

        raise ValueError(f"Unknown federate subcommand: {subcmd!r}")
    except (AirgapBlockedError, BucketAViolationError, ConsentRequiredError, IntegrityError) as exc:
        err_dict = exc.to_dict() if hasattr(exc, "to_dict") else {"error_type": type(exc).__name__, "message": str(exc)}
        _emit(
            args,
            {
                "ok": False,
                "command": f"federate {subcmd}",
                "error": str(exc),
                **err_dict,
            },
            f"error: {exc}",
        )
        return 2
    except Exception as exc:  # noqa: BLE001 - CLI boundary emits structured error JSON
        _emit(
            args,
            {
                "ok": False,
                "command": f"federate {subcmd}",
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
            f"error: {exc}",
        )
        return 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus federate",
        description="Cross-project epistemic memory federation (Bucket-A airlock).",
    )
    _attach_subcommands(parser)
    return parser


def _attach_subcommands(p_fed: argparse.ArgumentParser) -> None:
    fed_sub = p_fed.add_subparsers(dest="federate_command", required=True)

    p_pub = fed_sub.add_parser("publish", help="Sanitize and publish a Bucket-A item to the local hub.")
    p_pub.add_argument("--hub-dir", dest="hub_dir", default=None, help="Override federation hub directory.")
    p_pub.add_argument("--repo", default=".", help="Source repository directory (default: .).")
    p_pub.add_argument("--kind", default=None, help="Override item kind (scar, tablet, lesson, smartscript).")
    p_pub.add_argument("--title", default=None, help="Override item title.")
    p_pub.add_argument("--input", required=True, help="JSON input file path, or '-' for stdin.")
    p_pub.add_argument("--ttl-days", dest="ttl_days", type=int, default=30, help="Item TTL in days (default: 30).")
    p_pub.add_argument("--airgap", action="store_true", help="Block operation in airgap mode.")
    p_pub.add_argument("--opt-in", dest="opt_in", action="store_true", help="Opt the repo into federation.")
    p_pub.add_argument("--forbidden", action="append", default=[], help="Extra forbidden identifier (repeatable).")
    p_pub.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_pub.set_defaults(func=cmd_federate)

    p_pull = fed_sub.add_parser("pull", help="Pull, verify, re-sanitize, and import items from the local hub.")
    p_pull.add_argument("--hub-dir", dest="hub_dir", default=None, help="Override federation hub directory.")
    p_pull.add_argument("--repo", default=".", help="Target repository directory (default: .).")
    p_pull.add_argument("--kind", action="append", default=[], help="Filter by kind (repeatable or comma-separated).")
    p_pull.add_argument("--airgap", action="store_true", help="Block operation in airgap mode.")
    p_pull.add_argument("--opt-in", dest="opt_in", action="store_true", help="Opt the repo into federation.")
    p_pull.add_argument("--forbidden", action="append", default=[], help="Extra forbidden identifier (repeatable).")
    p_pull.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_pull.set_defaults(func=cmd_federate)

    p_status = fed_sub.add_parser("status", help="Show local federation hub status.")
    p_status.add_argument("--hub-dir", dest="hub_dir", default=None, help="Override federation hub directory.")
    p_status.add_argument("--repo", default=".", help="Local repository directory (default: .).")
    p_status.add_argument("--airgap", action="store_true", help="Report airgap mode without hub I/O.")
    p_status.add_argument("--prune-expired", dest="prune_expired", action="store_true", help="Delete expired hub items.")
    p_status.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_status.set_defaults(func=cmd_federate)


def register_parser(subparsers: Any, skip_cmds: set[str] | frozenset[str] | None = None) -> set[str]:
    skip = set(skip_cmds or ())
    if "federate" in skip:
        return set()
    p_fed = subparsers.add_parser(
        "federate",
        help="Cross-project epistemic memory federation (Bucket-A airlock).",
    )
    _attach_subcommands(p_fed)
    return {"federate"}


def passthrough_dispatch(raw_argv: list[str]) -> int | None:
    if not raw_argv or raw_argv[0] != "federate":
        return None
    parser = _build_parser()
    try:
        args = parser.parse_args(raw_argv[1:])
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    return cmd_federate(args)


COMMAND_SPEC = CommandSpec(
    name="federate",
    help="Cross-project epistemic memory federation (Bucket-A airlock).",
    register_parser=register_parser,
    handler=cmd_federate,
    passthrough=True,
    dispatch=passthrough_dispatch,
    priority=PRIORITY,
)


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "COMMAND_SPEC",
    "cmd_federate",
    "passthrough_dispatch",
    "register_parser",
)
