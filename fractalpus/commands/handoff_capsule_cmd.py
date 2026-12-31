"""Cellular CLI command: ``fractalpus handoff-capsule`` (pack, verify, unpack)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

from fractalpus.commands import CommandSpec


def _resolve_signing_key(args: argparse.Namespace) -> str | None:
    raw_key = getattr(args, "signing_key", None)
    if raw_key is not None:
        key_str = str(raw_key)
        if not key_str.strip():
            raise ValueError("signing_key must be non-empty")
        return key_str
    env_name = getattr(args, "signing_key_env", None)
    if env_name is not None:
        env_str = str(env_name).strip()
        if not env_str:
            raise ValueError("signing_key_env must be non-empty")
        val = os.environ.get(env_str)
        if not val or not val.strip():
            raise ValueError(f"signing key environment variable {env_str!r} is unset or empty")
        return val
    return None


def _resolve_capsule_path(args: argparse.Namespace) -> str:
    path = getattr(args, "capsule_opt", None) or getattr(args, "capsule_path", None)
    if not path:
        raise ValueError("capsule path is required (positional or --capsule)")
    return str(path)


def _cmd_pack(args: argparse.Namespace) -> int:
    from fractalpus.pilots.handoff_capsule.packager import (
        HandoffCapsuleError,
        pack_handoff_capsule,
    )

    try:
        signing_key = _resolve_signing_key(args)
        result = pack_handoff_capsule(
            args.source,
            args.out,
            title=args.title,
            domain_pack=args.domain_pack,
            publisher_id=args.publisher_id,
            scope=args.scope,
            scrub=not args.fail_on_unsanitized,
            fail_on_unsanitized=bool(args.fail_on_unsanitized),
            signing_key=signing_key,
            key_id=args.key_id,
            global_consent_path=args.global_consent_path,
            peer_repo=args.peer_repo,
            consent_state=args.consent_state,
        )
        if args.json:
            print(json.dumps(result.to_dict(), indent=2))
        else:
            print(
                f"packed {result.capsule_id[:20]} -> {result.output_path} "
                f"({result.bytes_written} bytes, signed={result.signed}, "
                f"redactions={result.redactions_count}, counts={result.counts})"
            )
        return 0
    except (HandoffCapsuleError, ValueError, OSError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1


def _cmd_verify(args: argparse.Namespace) -> int:
    from fractalpus.pilots.handoff_capsule.packager import (
        HandoffCapsuleError,
        verify_handoff_capsule,
    )

    try:
        capsule_path = _resolve_capsule_path(args)
        signing_key = _resolve_signing_key(args)
        result = verify_handoff_capsule(
            capsule_path,
            signing_key=signing_key,
            require_signature=bool(args.require_signature),
        )
        if args.json:
            print(json.dumps(result.to_dict(), indent=2))
        else:
            status = "VALID" if result.valid else "INVALID"
            reason = "; ".join(result.reasons) if result.reasons else "ok"
            print(
                f"{status}: capsule_id={result.capsule_id[:20]} "
                f"artifact_hashes_valid={result.artifact_hashes_valid} "
                f"sig_valid={result.signature_valid} hygiene_clean={result.hygiene_clean} "
                f"reason={reason}"
            )
        return 0 if result.valid else 1
    except (HandoffCapsuleError, ValueError, OSError) as exc:
        if args.json:
            print(json.dumps({"valid": False, "status": "error", "reasons": [str(exc)]}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1


def _cmd_unpack(args: argparse.Namespace) -> int:
    from fractalpus.pilots.handoff_capsule.packager import (
        HandoffCapsuleError,
        unpack_handoff_capsule,
    )

    try:
        capsule_path = _resolve_capsule_path(args)
        signing_key = _resolve_signing_key(args)
        result = unpack_handoff_capsule(
            capsule_path,
            args.target,
            signing_key=signing_key,
            require_signature=bool(args.require_signature),
            dry_run=bool(args.dry_run),
        )
        if args.json:
            print(json.dumps(result.to_dict(), indent=2))
        else:
            mode = "dry-run" if result.dry_run else "unpacked"
            print(
                f"{mode} {result.capsule_id[:20]} -> {result.target_repo} "
                f"files={len(result.written_files)} counts={result.counts}"
            )
        return 0
    except (HandoffCapsuleError, ValueError, OSError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1


def cmd_handoff_capsule(args: argparse.Namespace) -> int:
    fn = getattr(args, "handoff_capsule_handler", None)
    if fn is None:
        print("usage: fractalpus handoff-capsule {pack,verify,unpack} ...", file=sys.stderr)
        return 2
    return int(fn(args))


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "handoff-capsule",
        help="Pack, verify, and unpack cross-repo airgap-scrubbed GeniusCapsuleV1 archives",
    )
    parser.set_defaults(func=cmd_handoff_capsule)
    sub = parser.add_subparsers(dest="handoff_capsule_subcommand", metavar="<subcommand>")

    p_pack = sub.add_parser("pack", help="Harvest and pack repo artifacts into a GeniusCapsuleV1")
    p_pack.add_argument("--source", default=".", help="Source repository root (default: .)")
    p_pack.add_argument("--out", required=True, help="Output capsule JSON path")
    p_pack.add_argument("--title", default="Cross-Repo Handoff Capsule", help="Capsule title")
    p_pack.add_argument("--domain-pack", default="general", help="Domain pack identifier")
    p_pack.add_argument("--publisher-id", default="local", help="Publisher identifier")
    p_pack.add_argument(
        "--scope",
        default="intra_repo",
        choices=("intra_repo", "cross_project"),
        help="Capsule export scope (default: intra_repo)",
    )
    p_pack.add_argument(
        "--consent-state",
        default=None,
        choices=("unasked", "declined", "granted"),
        help="Optional explicit federation consent_state override",
    )
    p_pack.add_argument("--peer-repo", default=None, help="Target peer repo for allowlisted consent")
    p_pack.add_argument("--global-consent-path", default=None, help="Optional global consent JSON path")
    p_pack.add_argument("--signing-key", default=None, help="HMAC-SHA256 signing key")
    p_pack.add_argument(
        "--signing-key-env",
        default=None,
        help="Environment variable containing the HMAC-SHA256 signing key",
    )
    p_pack.add_argument("--key-id", default="default", help="Signing key identifier")
    p_pack.add_argument(
        "--fail-on-unsanitized",
        action="store_true",
        help="Reject unsanitized content instead of airgap scrubbing",
    )
    p_pack.add_argument("--json", action="store_true", help="Emit JSON output")
    p_pack.set_defaults(handoff_capsule_handler=_cmd_pack)

    p_verify = sub.add_parser("verify", help="Verify a handoff capsule fail-closed")
    p_verify.add_argument("capsule_path", nargs="?", default=None, help="Path to capsule JSON")
    p_verify.add_argument("--capsule", dest="capsule_opt", default=None, help="Path to capsule JSON")
    p_verify.add_argument("--signing-key", default=None, help="HMAC-SHA256 verification key")
    p_verify.add_argument(
        "--signing-key-env",
        default=None,
        help="Environment variable containing the HMAC-SHA256 verification key",
    )
    p_verify.add_argument(
        "--require-signature",
        action="store_true",
        help="Fail verification if capsule is unsigned",
    )
    p_verify.add_argument("--json", action="store_true", help="Emit JSON output")
    p_verify.set_defaults(handoff_capsule_handler=_cmd_verify)

    p_unpack = sub.add_parser("unpack", help="Verify and cleanly unpack a handoff capsule into a repo")
    p_unpack.add_argument("capsule_path", nargs="?", default=None, help="Path to capsule JSON")
    p_unpack.add_argument("--capsule", dest="capsule_opt", default=None, help="Path to capsule JSON")
    p_unpack.add_argument("--target", required=True, help="Target repository root")
    p_unpack.add_argument("--signing-key", default=None, help="HMAC-SHA256 verification key")
    p_unpack.add_argument(
        "--signing-key-env",
        default=None,
        help="Environment variable containing the HMAC-SHA256 verification key",
    )
    p_unpack.add_argument(
        "--require-signature",
        action="store_true",
        help="Refuse to unpack unsigned capsules",
    )
    p_unpack.add_argument("--dry-run", action="store_true", help="Verify and preview without writing")
    p_unpack.add_argument("--json", action="store_true", help="Emit JSON output")
    p_unpack.set_defaults(handoff_capsule_handler=_cmd_unpack)

    return parser


COMMAND_SPEC = CommandSpec(
    name="handoff-capsule",
    help="Pack, verify, and unpack cross-repo airgap-scrubbed GeniusCapsuleV1 archives",
    register_parser=register_parser,
    handler=cmd_handoff_capsule,
    group="security",
)
