"""Cellular CLI command cell for zero-network signed offline bundle installation."""

from __future__ import annotations

import json
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.onboarding.offline_bundle_installer import install_offline_bundle


def register_parser(subparsers: Any) -> Any:
    """Register the ``offline-bundle`` CLI subcommand parser."""
    parser = subparsers.add_parser(
        "offline-bundle",
        help="Verify and install a PQC-signed SHA-384 offline bundle with zero network calls.",
    )
    parser.add_argument(
        "--bundle",
        required=True,
        help="Path to the signed offline bundle (.tar.gz, .tgz, or .zip).",
    )
    parser.add_argument(
        "--target-dir",
        required=True,
        help="Target directory where releases/<slot> will be atomically staged.",
    )
    parser.add_argument(
        "--pubkey-file",
        required=True,
        help="Path to the PQC public key JSON file written by `fractalpus pqc keygen`.",
    )
    parser.add_argument(
        "--slot",
        default=None,
        help="Optional release slot name override.",
    )
    parser.add_argument(
        "--allow-deprecated",
        action="store_true",
        help="Disable pqc_strict guard when verifying signature envelopes.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit structured JSON receipt output.",
    )
    parser.set_defaults(func=cmd_offline_bundle)
    return parser


def _emit(data: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, sort_keys=True, indent=2))
    else:
        for key, value in data.items():
            print(f"{key}: {value}")


def cmd_offline_bundle(args: Any) -> int:
    """Execute the ``offline-bundle`` CLI command."""
    receipt = install_offline_bundle(
        bundle_path=args.bundle,
        target_dir=args.target_dir,
        pubkey_file=args.pubkey_file,
        slot_name=getattr(args, "slot", None),
        pqc_strict=not bool(getattr(args, "allow_deprecated", False)),
    )
    _emit(receipt, bool(getattr(args, "json_output", False)))
    return 0 if receipt.get("ok") else 1


COMMAND_SPEC = CommandSpec(
    name="offline-bundle",
    help="Verify and install a PQC-signed SHA-384 offline bundle with zero network calls.",
    register_parser=register_parser,
    handler=cmd_offline_bundle,
    group="onboarding",
)
