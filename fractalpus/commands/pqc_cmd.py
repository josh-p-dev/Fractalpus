"""Cellular CLI command cell for PQC crypto-agile signing & verification (FIPS 205/204)."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.security.pqc_crypto import (
    DEFAULT_PQC_ALG,
    KeyPair,
    generate_keypair,
    get_pqc_status,
    sign_envelope,
    verify_envelope,
)
from fractalpus.security.pqc_e2e_proof_crucible import (
    run_pqc_e2e_proof_crucible,
    verify_crucible_receipt,
)


def register_parser(subparsers: Any) -> Any:
    """Register the ``pqc`` CLI subcommand parser."""
    parser = subparsers.add_parser(
        "pqc",
        help="Pure-stdlib NIST FIPS 205 (SLH-DSA) & FIPS 204 (ML-DSA-87 hook) signature operations.",
    )
    sub = parser.add_subparsers(dest="pqc_action", required=True)

    p_status = sub.add_parser("status", help="Show PQC algorithm and backend status.")
    p_status.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON output.")

    p_keygen = sub.add_parser("keygen", help="Generate a PQC keypair.")
    p_keygen.add_argument("--alg", default=DEFAULT_PQC_ALG, help="Algorithm name.")
    p_keygen.add_argument("--out-key", default=None, help="Optional path to write secret key JSON.")
    p_keygen.add_argument("--out-pub", default=None, help="Optional path to write public key JSON.")
    p_keygen.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON output.")

    p_sign = sub.add_parser("sign", help="Sign a payload into a SignatureEnvelopeV2.")
    p_sign.add_argument("--alg", default=None, help="Algorithm override.")
    p_sign.add_argument("--payload", required=True, help="Payload text or @path to read bytes.")
    p_sign.add_argument("--key-file", required=True, help="Path to key JSON written by pqc keygen.")
    p_sign.add_argument("--out", default=None, help="Optional path to write envelope JSON.")
    p_sign.add_argument("--allow-deprecated", action="store_true", help="Disable pqc_strict guard.")
    p_sign.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON output.")

    p_verify = sub.add_parser("verify", help="Verify a SignatureEnvelopeV2.")
    p_verify.add_argument("--envelope-file", required=True, help="Path to envelope JSON.")
    p_verify.add_argument("--pubkey-file", required=True, help="Path to public key JSON.")
    p_verify.add_argument("--payload", default=None, help="Optional payload text or @path.")
    p_verify.add_argument("--allow-deprecated", action="store_true", help="Disable pqc_strict guard.")
    p_verify.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON output.")

    p_crucible = sub.add_parser(
        "crucible",
        help="Run the CNSA 2.0 (SLH-DSA + SHA-384) E2E proof crucible or verify a receipt.",
    )
    p_crucible.add_argument("--alg", default=DEFAULT_PQC_ALG, help="PQC signature algorithm.")
    p_crucible.add_argument("--out", default=None, help="Optional path to write signed receipt JSON.")
    p_crucible.add_argument(
        "--verify-receipt",
        default=None,
        help="Verify an existing signed crucible receipt JSON instead of running a new crucible.",
    )
    p_crucible.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON output.")

    parser.set_defaults(func=cmd_pqc)
    return parser


def _read_payload_arg(raw: str) -> bytes:
    if raw.startswith("@"):
        return Path(raw[1:]).read_bytes()
    return raw.encode("utf-8")


def _emit(data: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, sort_keys=True, indent=2))
    else:
        for k, v in data.items():
            print(f"{k}: {v}")


def cmd_pqc(args: Any) -> int:
    """Execute the ``pqc`` CLI command."""
    action = getattr(args, "pqc_action", "")
    as_json = bool(getattr(args, "json_output", False))

    if action == "status":
        _emit(get_pqc_status(), as_json)
        return 0

    if action == "keygen":
        kp = generate_keypair(getattr(args, "alg", DEFAULT_PQC_ALG))
        pub_doc = {
            "alg": kp.alg,
            "key_id": kp.key_id,
            "public_key_b64": base64.b64encode(kp.public_key).decode("ascii"),
        }
        sec_doc = {
            **pub_doc,
            "secret_key_b64": base64.b64encode(kp.secret_key).decode("ascii"),
        }
        out_key = getattr(args, "out_key", None)
        out_pub = getattr(args, "out_pub", None)
        if out_key:
            Path(out_key).write_text(json.dumps(sec_doc, sort_keys=True, indent=2), encoding="utf-8")
        if out_pub:
            Path(out_pub).write_text(json.dumps(pub_doc, sort_keys=True, indent=2), encoding="utf-8")
        _emit(pub_doc if (out_key or out_pub) else sec_doc, as_json)
        return 0

    if action == "sign":
        key_doc = json.loads(Path(args.key_file).read_text(encoding="utf-8"))
        kp = KeyPair(
            alg=key_doc["alg"],
            key_id=key_doc["key_id"],
            public_key=base64.b64decode(key_doc["public_key_b64"]),
            secret_key=base64.b64decode(key_doc["secret_key_b64"]),
        )
        env = sign_envelope(
            _read_payload_arg(args.payload),
            kp,
            alg=getattr(args, "alg", None),
            pqc_strict=not bool(getattr(args, "allow_deprecated", False)),
        )
        if getattr(args, "out", None):
            Path(args.out).write_text(env.to_json(indent=2), encoding="utf-8")
        _emit(env.to_dict(), as_json)
        return 0

    if action == "verify":
        env_raw = Path(args.envelope_file).read_text(encoding="utf-8")
        pub_doc = json.loads(Path(args.pubkey_file).read_text(encoding="utf-8"))
        pub_bytes = base64.b64decode(pub_doc["public_key_b64"])
        payload_arg = getattr(args, "payload", None)
        payload_bytes = _read_payload_arg(payload_arg) if payload_arg is not None else None
        result = verify_envelope(
            env_raw,
            pub_bytes,
            payload=payload_bytes,
            pqc_strict=not bool(getattr(args, "allow_deprecated", False)),
        )
        _emit(
            {
                "ok": result.ok,
                "alg": result.alg,
                "error_code": result.error_code,
                "detail": result.detail,
            },
            as_json,
        )
        return 0 if result.ok else 1

    if action == "crucible":
        verify_path = getattr(args, "verify_receipt", None)
        if verify_path:
            raw_receipt = Path(verify_path).read_text(encoding="utf-8")
            ver = verify_crucible_receipt(raw_receipt)
            _emit(ver.to_dict(), as_json)
            return 0 if ver.ok else 1
        receipt = run_pqc_e2e_proof_crucible(
            alg=getattr(args, "alg", DEFAULT_PQC_ALG),
            output_path=getattr(args, "out", None),
        )
        _emit(receipt.to_dict(), as_json)
        return 0 if receipt.all_passed else 1

    _emit({"ok": False, "error": f"Unknown pqc action: {action!r}"}, as_json)
    return 2


COMMAND_SPEC = CommandSpec(
    name="pqc",
    help="Pure-stdlib NIST FIPS 205 (SLH-DSA) & FIPS 204 (ML-DSA-87 hook) signature operations.",
    register_parser=register_parser,
    handler=cmd_pqc,
    group="security",
)
