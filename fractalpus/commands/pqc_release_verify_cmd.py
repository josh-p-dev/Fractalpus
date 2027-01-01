"""Cellular CLI command cell for PQC-first release artifact bundle verification."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.security.pqc_crypto import KeyPair
from fractalpus.upgrade_cells.pqc_release_verifier import (
    sign_pqc_release_bundle,
    verify_pqc_release_bundle,
)


def register_parser(subparsers: Any) -> Any:
    """Register the ``pqc-release-verify`` CLI subcommand parser."""
    parser = subparsers.add_parser(
        "pqc-release-verify",
        help="Verify or sign SLH-DSA + SHA-384 release artifact bundles before slot activation.",
    )
    sub = parser.add_subparsers(dest="pqc_release_action", required=True)

    p_verify = sub.add_parser(
        "verify",
        help="Verify SHA384SUMS.txt + SignatureEnvelopeV2 for a release bundle directory.",
    )
    p_verify.add_argument("--bundle-dir", required=True, help="Release bundle directory.")
    p_verify.add_argument("--pubkey-file", required=True, help="Path to public key JSON.")
    p_verify.add_argument("--manifest-file", default=None, help="Optional SHA384SUMS.txt path.")
    p_verify.add_argument(
        "--envelope-file",
        default=None,
        help="Optional SHA384SUMS.txt.sig.json path.",
    )
    p_verify.add_argument(
        "--allow-deprecated",
        action="store_true",
        help="Disable pqc_strict guard for deprecated algorithms.",
    )
    p_verify.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON.")

    p_sign = sub.add_parser(
        "sign",
        help="Generate SHA384SUMS.txt + signed SHA384SUMS.txt.sig.json for a release bundle.",
    )
    p_sign.add_argument("--bundle-dir", required=True, help="Release bundle directory.")
    p_sign.add_argument("--key-file", required=True, help="Path to keypair JSON from pqc keygen.")
    p_sign.add_argument("--alg", default=None, help="Optional algorithm override.")
    p_sign.add_argument(
        "--allow-deprecated",
        action="store_true",
        help="Disable pqc_strict guard.",
    )
    p_sign.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON.")

    parser.set_defaults(func=cmd_pqc_release_verify)
    return parser


def _emit(data: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, sort_keys=True, indent=2))
    else:
        for k, v in data.items():
            print(f"{k}: {v}")


def cmd_pqc_release_verify(args: Any) -> int:
    """Execute the ``pqc-release-verify`` CLI command."""
    action = getattr(args, "pqc_release_action", "")
    as_json = bool(getattr(args, "json_output", False))

    if action == "verify":
        pub_doc = json.loads(Path(args.pubkey_file).read_text(encoding="utf-8"))
        pub_bytes = base64.b64decode(pub_doc["public_key_b64"])
        result = verify_pqc_release_bundle(
            args.bundle_dir,
            pub_bytes,
            manifest_path=getattr(args, "manifest_file", None),
            envelope_path=getattr(args, "envelope_file", None),
            pqc_strict=not bool(getattr(args, "allow_deprecated", False)),
        )
        _emit(result.to_dict(), as_json)
        return 0 if result.ok else 1

    if action == "sign":
        key_doc = json.loads(Path(args.key_file).read_text(encoding="utf-8"))
        kp = KeyPair(
            alg=key_doc["alg"],
            key_id=key_doc["key_id"],
            public_key=base64.b64decode(key_doc["public_key_b64"]),
            secret_key=base64.b64decode(key_doc["secret_key_b64"]),
        )
        manifest_path, sig_path, env = sign_pqc_release_bundle(
            args.bundle_dir,
            kp,
            alg=getattr(args, "alg", None),
            pqc_strict=not bool(getattr(args, "allow_deprecated", False)),
        )
        _emit(
            {
                "ok": True,
                "alg": env.alg,
                "manifest_path": str(manifest_path),
                "envelope_path": str(sig_path),
            },
            as_json,
        )
        return 0

    _emit({"ok": False, "error": f"Unknown pqc-release-verify action: {action!r}"}, as_json)
    return 2


COMMAND_SPEC = CommandSpec(
    name="pqc-release-verify",
    help="Verify or sign SLH-DSA + SHA-384 release artifact bundles before slot activation.",
    register_parser=register_parser,
    handler=cmd_pqc_release_verify,
    group="security",
)
