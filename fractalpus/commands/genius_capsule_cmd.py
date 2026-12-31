"""Cellular CLI command: ``fractalpus genius-capsule`` (Signed Executable GeniusCapsuleV1)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec


def _load_json_object(path_str: str, label: str) -> dict[str, Any]:
    path = Path(path_str)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"failed to read {label} JSON from {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise TypeError(f"{label} JSON must be an object")
    return data


def _resolve_signing_key(args: argparse.Namespace) -> str | None:
    if getattr(args, "signing_key", None):
        return str(args.signing_key)
    env_name = getattr(args, "signing_key_env", None)
    if env_name:
        val = os.environ.get(str(env_name))
        if not val:
            raise ValueError(f"signing key environment variable {env_name!r} is unset or empty")
        return val
    return None


def _resolve_capsule_path(args: argparse.Namespace) -> str:
    path = getattr(args, "capsule_opt", None) or getattr(args, "capsule_path", None)
    if not path:
        raise ValueError("capsule path is required (positional or --capsule)")
    return str(path)


def _cmd_pack(args: argparse.Namespace) -> int:
    from fractalpus.capsules.genius_capsule_v1 import (
        GeniusCapsuleError,
        inspect_capsule,
        pack_genius_capsule,
        save_genius_capsule,
    )

    try:
        if args.spec:
            spec_data = _load_json_object(args.spec, "--spec")
            arrival_tablet = spec_data.get("arrival_tablet")
            portal = spec_data.get("portal")
            squad_cartridge = spec_data.get("squad_cartridge")
            verifier_spec = spec_data.get("verifier_spec")
            title = args.title or spec_data.get("title") or "Untitled Genius Capsule"
            domain_pack = args.domain_pack or spec_data.get("domain_pack") or "general"
            publisher_id = args.publisher_id or spec_data.get("publisher_id") or "local"
        else:
            if not (args.tablet and args.portal and args.squad and args.verifier):
                raise ValueError(
                    "provide either --spec <bundle.json> or all of --tablet, --portal, --squad, --verifier"
                )
            arrival_tablet = _load_json_object(args.tablet, "--tablet")
            portal = _load_json_object(args.portal, "--portal")
            squad_cartridge = _load_json_object(args.squad, "--squad")
            verifier_spec = _load_json_object(args.verifier, "--verifier")
            title = args.title or "Untitled Genius Capsule"
            domain_pack = args.domain_pack or "general"
            publisher_id = args.publisher_id or "local"

        signing_key = _resolve_signing_key(args)
        capsule = pack_genius_capsule(
            arrival_tablet=arrival_tablet,
            portal=portal,
            squad_cartridge=squad_cartridge,
            verifier_spec=verifier_spec,
            title=title,
            domain_pack=domain_pack,
            publisher_id=publisher_id,
            scope=args.scope,
            scrub=not args.fail_on_unsanitized,
            fail_on_unsanitized=bool(args.fail_on_unsanitized),
            signing_key=signing_key,
            key_id=args.key_id,
            repo_root=args.repo_root,
            global_consent_path=args.global_consent_path,
            peer_repo=args.peer_repo,
            consent_state=args.consent_state,
        )
    except (GeniusCapsuleError, ValueError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1

    bytes_written = 0
    if args.out:
        bytes_written = save_genius_capsule(capsule, args.out)

    summary = inspect_capsule(capsule).to_dict()
    if args.out:
        summary["output_path"] = str(Path(args.out))
        summary["bytes_written"] = bytes_written

    if args.json:
        print(json.dumps({"ok": True, "capsule": summary}, indent=2))
    else:
        out_note = f" -> {args.out} ({bytes_written} bytes)" if args.out else ""
        print(
            f"packed {capsule.capsule_id[:20]} scope={capsule.scope} "
            f"tablet_bytes={capsule.arrival_tablet_bytes}/4096 "
            f"signed={capsule.signature is not None}{out_note}"
        )
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    from fractalpus.capsules.genius_capsule_v1 import (
        GeniusCapsuleError,
        load_genius_capsule,
        verify_capsule,
    )

    try:
        capsule_path = _resolve_capsule_path(args)
        signing_key = _resolve_signing_key(args)
        capsule = load_genius_capsule(capsule_path)
    except (GeniusCapsuleError, ValueError) as exc:
        if args.json:
            print(json.dumps({"valid": False, "status": "error", "reasons": [str(exc)]}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1

    result = verify_capsule(
        capsule,
        signing_key=signing_key,
        require_signature=not args.allow_unsigned,
    )
    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        status = "VALID" if result.valid else "INVALID"
        reason_str = "; ".join(result.reasons) if result.reasons else "ok"
        print(
            f"{status}: capsule_id={result.capsule_id[:20]} "
            f"tablet_bytes={result.arrival_tablet_bytes}/4096 "
            f"sig_valid={result.signature_valid} hygiene_clean={result.hygiene_clean} "
            f"reason={reason_str}"
        )
    return 0 if result.valid else 1


def _cmd_inspect(args: argparse.Namespace) -> int:
    from fractalpus.capsules.genius_capsule_v1 import (
        GeniusCapsuleError,
        inspect_capsule,
        load_genius_capsule,
    )

    try:
        capsule_path = _resolve_capsule_path(args)
        capsule = load_genius_capsule(capsule_path)
        summary = inspect_capsule(capsule)
    except (GeniusCapsuleError, ValueError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(summary.to_dict(), indent=2))
    else:
        print(
            f"capsule_id={summary.capsule_id} schema={summary.schema_version} "
            f"title={summary.title!r} scope={summary.scope} "
            f"tablet_bytes={summary.arrival_tablet_bytes}/{summary.arrival_tablet_budget_bytes} "
            f"portal_nodes={summary.portal_summary['node_count']} "
            f"signed={summary.signature_summary['signed']}"
        )
    return 0


def cmd_genius_capsule(args: argparse.Namespace) -> int:
    fn = getattr(args, "genius_capsule_handler", None)
    if fn is None:
        print("usage: fractalpus genius-capsule {pack,verify,inspect} ...", file=sys.stderr)
        return 2
    return int(fn(args))


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "genius-capsule",
        help="Pack, verify, and inspect signed executable GeniusCapsuleV1 artifacts",
    )
    parser.set_defaults(func=cmd_genius_capsule)
    sub = parser.add_subparsers(dest="genius_capsule_subcommand", metavar="<subcommand>")

    p_pack = sub.add_parser("pack", help="Pack and optionally sign a GeniusCapsuleV1")
    p_pack.add_argument("--spec", default=None, help="JSON bundle containing all 4 sections")
    p_pack.add_argument("--tablet", default=None, help="Path to Arrival Tablet JSON")
    p_pack.add_argument("--portal", default=None, help="Path to smartscript.v2 Portal JSON")
    p_pack.add_argument("--squad", default=None, help="Path to SquadCartridge JSON")
    p_pack.add_argument("--verifier", default=None, help="Path to Verifier Spec JSON")
    p_pack.add_argument("--title", default=None, help="Capsule title")
    p_pack.add_argument("--domain-pack", default=None, help="Domain pack identifier")
    p_pack.add_argument("--publisher-id", default=None, help="Publisher identifier")
    p_pack.add_argument(
        "--scope",
        default="intra_repo",
        choices=("intra_repo", "cross_project"),
        help="Capsule scope (default: intra_repo)",
    )
    p_pack.add_argument("--repo-root", default=None, help="Repository root for consent lookup")
    p_pack.add_argument(
        "--consent-state",
        default=None,
        choices=("unasked", "declined", "granted"),
        help="Optional explicit federation consent_state override",
    )
    p_pack.add_argument(
        "--global-consent-path",
        default=None,
        help="Optional global consent JSON path",
    )
    p_pack.add_argument("--peer-repo", default=None, help="Target peer repo for selected_peer_repos")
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
        help="Reject unsanitized inputs instead of scrubbing",
    )
    p_pack.add_argument("--out", default=None, help="Output capsule JSON path")
    p_pack.add_argument("--json", action="store_true", help="Emit JSON output")
    p_pack.set_defaults(genius_capsule_handler=_cmd_pack)

    p_verify = sub.add_parser("verify", help="Verify a GeniusCapsuleV1 fail-closed")
    p_verify.add_argument("capsule_path", nargs="?", default=None, help="Path to capsule JSON")
    p_verify.add_argument("--capsule", dest="capsule_opt", default=None, help="Path to capsule JSON")
    p_verify.add_argument("--signing-key", default=None, help="HMAC-SHA256 verification key")
    p_verify.add_argument(
        "--signing-key-env",
        default=None,
        help="Environment variable containing the HMAC-SHA256 verification key",
    )
    p_verify.add_argument(
        "--allow-unsigned",
        action="store_true",
        help="Allow unsigned capsules during verification",
    )
    p_verify.add_argument("--json", action="store_true", help="Emit JSON output")
    p_verify.set_defaults(genius_capsule_handler=_cmd_verify)

    p_inspect = sub.add_parser("inspect", help="Inspect a GeniusCapsuleV1 summary")
    p_inspect.add_argument("capsule_path", nargs="?", default=None, help="Path to capsule JSON")
    p_inspect.add_argument("--capsule", dest="capsule_opt", default=None, help="Path to capsule JSON")
    p_inspect.add_argument("--json", action="store_true", help="Emit JSON output")
    p_inspect.set_defaults(genius_capsule_handler=_cmd_inspect)

    return parser


COMMAND_SPEC = CommandSpec(
    name="genius-capsule",
    help="Pack, verify, and inspect signed executable GeniusCapsuleV1 artifacts",
    register_parser=register_parser,
    handler=cmd_genius_capsule,
    group="security",
)
