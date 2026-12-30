"""CLI command cell for Cross-Repo Federated Fleet Knowledge & smartscript-depot Hub.

Self-registering command cell discovered automatically by ``fractalpus.commands``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.federation_v2.cross_repo_compounding_hub import (
    VALID_PACK_KINDS,
    CrossRepoCompoundingHub,
)
from fractalpus.federation_v2.types import BucketAViolationError, IntegrityError


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))
        return
    print(json.dumps(payload, sort_keys=True, ensure_ascii=False))


def _load_pack_input(args: argparse.Namespace) -> dict[str, Any]:
    if getattr(args, "pack_file", None):
        raw = json.loads(Path(args.pack_file).read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise IntegrityError("Pack file must contain a JSON object.")
        return raw
    payload_raw = getattr(args, "payload_json", None) or "{}"
    payload_obj = json.loads(payload_raw)
    if not isinstance(payload_obj, dict):
        raise IntegrityError("--payload-json must decode to a JSON object.")
    tags = [t.strip() for t in (getattr(args, "tags", None) or "").split(",") if t.strip()]
    return {
        "kind": args.kind,
        "name": args.name,
        "summary": args.summary or "",
        "payload": payload_obj,
        "tags": tags,
    }


def cmd_federation_hub(args: argparse.Namespace) -> int:
    action = getattr(args, "hub_action", None)
    as_json = bool(getattr(args, "json", False))
    hub = CrossRepoCompoundingHub(hub_dir=getattr(args, "hub_dir", None))
    signing_key = getattr(args, "signing_key", None)

    try:
        if action == "publish":
            pack_input = _load_pack_input(args)
            receipt = hub.publish_pack(
                args.repo,
                pack_input,
                redact=not bool(getattr(args, "strict_no_redact", False)),
                signing_key=signing_key,
            )
            _emit(receipt.to_dict(), as_json=as_json)
            return 0

        if action == "pull":
            kinds_raw = getattr(args, "kinds", None)
            kinds = [k.strip() for k in kinds_raw.split(",") if k.strip()] if kinds_raw else None
            report = hub.pull_packs(
                args.repo,
                kinds=kinds,
                signing_key=signing_key,
                requested_concurrency=getattr(args, "concurrency", None),
            )
            _emit(report.to_dict(), as_json=as_json)
            return 0 if report.ok else 1

        if action == "verify":
            result = hub.verify_hub(signing_key=signing_key)
            _emit(result, as_json=as_json)
            return 0 if result.get("ok") else 1

        if action == "benchmark":
            result = hub.run_two_repo_compounding_benchmark(
                args.repo_a,
                args.repo_b,
                signing_key=signing_key,
            )
            _emit(result, as_json=as_json)
            return 0 if result.get("ok") else 1

        if action == "status":
            result = hub.status(repo_path=getattr(args, "repo", None))
            _emit(result, as_json=as_json)
            return 0

        _emit({"ok": False, "error": "Missing subcommand (publish|pull|verify|benchmark|status)."}, as_json=as_json)
        return 2

    except (BucketAViolationError, IntegrityError, OSError, json.JSONDecodeError) as exc:
        err_payload: dict[str, Any] = {
            "ok": False,
            "error_type": type(exc).__name__,
            "message": str(exc),
        }
        if isinstance(exc, BucketAViolationError):
            err_payload["violations"] = [v.to_dict() for v in exc.violations]
        print(json.dumps(err_payload, sort_keys=True, ensure_ascii=False), file=sys.stderr)
        return 1


def register_parser(subparsers: Any) -> Any:
    parser = subparsers.add_parser(
        "federation-hub",
        help="Cross-repo federated fleet knowledge, scar, and smartscript-depot v0.4.0 skill hub",
    )
    parser.add_argument("--hub-dir", default=None, help="Override federated hub directory")
    parser.add_argument("--signing-key", default=None, help="Optional HMAC signing key")
    parser.add_argument("--json", action="store_true", help="Emit formatted JSON output")

    sub = parser.add_subparsers(dest="hub_action")

    p_pub = sub.add_parser("publish", help="Sanitize, sign, and publish a pack from a repo")
    p_pub.add_argument("--repo", required=True, help="Source repository path")
    p_pub.add_argument("--pack-file", default=None, help="JSON file describing the pack")
    p_pub.add_argument("--kind", choices=VALID_PACK_KINDS, default="scar", help="Pack kind")
    p_pub.add_argument("--name", default="", help="Pack name")
    p_pub.add_argument("--summary", default="", help="Pack summary")
    p_pub.add_argument("--payload-json", default="{}", help="JSON object payload")
    p_pub.add_argument("--tags", default="", help="Comma-separated tags")
    p_pub.add_argument("--strict-no-redact", action="store_true", help="Reject instead of redacting secrets/paths")

    p_pull = sub.add_parser("pull", help="Pull and cryptographically verify packs into a repo")
    p_pull.add_argument("--repo", required=True, help="Target repository path")
    p_pull.add_argument("--kinds", default=None, help="Optional comma-separated kinds filter")
    p_pull.add_argument("--concurrency", type=int, default=None, help="Optional requested concurrency")

    sub.add_parser("verify", help="Verify cryptographic digests and Bucket-A cleanliness of hub packs")

    p_bench = sub.add_parser("benchmark", help="Run live two-repo compounding reuse benchmark")
    p_bench.add_argument("--repo-a", required=True, help="Source repo A path")
    p_bench.add_argument("--repo-b", required=True, help="Target repo B path")

    p_status = sub.add_parser("status", help="Show hub inventory and dynamic concurrency headroom")
    p_status.add_argument("--repo", default=None, help="Optional local repo path")

    parser.set_defaults(func=cmd_federation_hub)
    return parser


COMMAND_SPEC = CommandSpec(
    name="federation-hub",
    help="Cross-repo federated fleet knowledge, scar, and smartscript-depot v0.4.0 skill hub",
    register_parser=register_parser,
    handler=cmd_federation_hub,
    group="federation",
)
