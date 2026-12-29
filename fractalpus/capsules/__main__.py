"""CLI entrypoint for ``python -m fractalpus.capsules``.

Subcommands:
- ``export``: Build, airlock-enforce, digest, HMAC-SHA256 sign, and save a capsule.
- ``verify``: Verify signature, digest, TTL/expiry, and System-0 airlock fail-closed.
- ``import``: Verify + airlock-check and atomically materialize capsule into a target project.
- ``inspect``: Print deterministic JSON summary + airlock audit of a capsule file.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
from pathlib import Path
import sys
from typing import Any

from fractalpus.capsules.airlock import CapsuleAirlockError
from fractalpus.capsules.genius_capsule_v1 import (
    CapsuleValidationError,
    GeniusCapsuleError,
    GeniusCapsuleV1,
    inspect_capsule,
)
from fractalpus.capsules.handoff import (
    DEFAULT_KEYRING_ENV_VAR,
    DEFAULT_SIGNING_KEY_ENV_VAR,
    CapsuleVerificationError,
    HandoffCapsuleV1,
    export_capsule,
    import_capsule,
    inspect_handoff_capsule,
    load_capsule,
    verify_capsule,
)

EXIT_OK = 0
EXIT_VERIFICATION_FAILED = 1
EXIT_AIRLOCK_REJECTED = 2
EXIT_INPUT_ERROR = 3


def _emit_json(payload: Any, *, stream: Any = None) -> None:
    target = stream if stream is not None else sys.stdout
    target.write(json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=False) + "\n")


def _load_json_arg(raw: str | None, *, default: Any) -> Any:
    if raw is None:
        return default
    candidate = Path(raw)
    if candidate.is_file():
        return json.loads(candidate.read_text(encoding="utf-8"))
    return json.loads(raw)


def _load_keyring_file(path: str | None) -> dict[str, str] | None:
    if not path:
        return None
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise CapsuleValidationError("Keyring file must contain a JSON object mapping key_id -> secret")
    return {str(k): str(v) for k, v in data.items()}


def _cmd_export(args: argparse.Namespace) -> int:
    payload_obj = _load_json_arg(args.payload, default={}) if args.payload else {}
    if not isinstance(payload_obj, dict):
        raise CapsuleValidationError("--payload must decode to a JSON object")

    scars = (
        _load_json_arg(args.scars, default=[])
        if args.scars is not None
        else payload_obj.get("scars", [])
    )
    calibration_priors = (
        _load_json_arg(args.calibration_priors, default={})
        if args.calibration_priors is not None
        else payload_obj.get("calibration_priors", {})
    )
    smartscripts = (
        _load_json_arg(args.smartscripts, default=[])
        if args.smartscripts is not None
        else payload_obj.get("smartscripts", [])
    )
    keyring = _load_keyring_file(args.keyring_file)

    capsule = export_capsule(
        source_project=args.source_project,
        target_project=args.target_project,
        scars=scars,
        calibration_priors=calibration_priors,
        smartscripts=smartscripts,
        key_id=args.key_id,
        signing_key=args.signing_key,
        keyring=keyring,
        signing_key_env=args.signing_key_env,
        keyring_env=args.keyring_env,
        created_at_utc=args.created_at_utc,
        expires_at_utc=args.expires_at_utc,
        ttl_seconds=args.ttl_seconds,
        redact=bool(args.redact),
        output_path=args.output,
    )
    _emit_json(
        {
            "status": "exported",
            "capsule_id": capsule.capsule_id,
            "schema_version": capsule.schema_version,
            "source_project": capsule.source_project,
            "target_project": capsule.target_project,
            "key_id": capsule.key_id,
            "payload_sha256": capsule.payload_sha256,
            "expires_at_utc": capsule.expires_at_utc,
            "airlock_attestation": capsule.airlock_attestation,
            "output_path": str(Path(args.output)),
        }
    )
    return EXIT_OK


def _cmd_verify(args: argparse.Namespace) -> int:
    keyring = _load_keyring_file(args.keyring_file)
    result = verify_capsule(
        args.capsule,
        signing_key=args.signing_key,
        keyring=keyring,
        signing_key_env=args.signing_key_env,
        keyring_env=args.keyring_env,
        require_signature=not bool(args.allow_unsigned),
        now_utc=args.now_utc,
    )
    _emit_json(result.to_dict())
    if result.valid:
        return EXIT_OK
    if not result.hygiene_clean:
        return EXIT_AIRLOCK_REJECTED
    return EXIT_VERIFICATION_FAILED


def _cmd_import(args: argparse.Namespace) -> int:
    keyring = _load_keyring_file(args.keyring_file)
    receipt = import_capsule(
        args.capsule,
        target_dir=args.target_dir,
        signing_key=args.signing_key,
        keyring=keyring,
        signing_key_env=args.signing_key_env,
        keyring_env=args.keyring_env,
        expected_target_project=args.expected_target_project,
        now_utc=args.now_utc,
    )
    _emit_json(receipt.to_dict())
    return EXIT_OK


def _cmd_inspect(args: argparse.Namespace) -> int:
    loaded = load_capsule(args.capsule)
    if isinstance(loaded, HandoffCapsuleV1):
        _emit_json(inspect_handoff_capsule(loaded))
    elif isinstance(loaded, GeniusCapsuleV1):
        _emit_json(inspect_capsule(loaded).to_dict())
    else:
        raise CapsuleValidationError("Unsupported capsule type")
    return EXIT_OK


def _add_key_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--signing-key", default=None, help="Explicit HMAC signing secret")
    parser.add_argument(
        "--signing-key-env",
        default=DEFAULT_SIGNING_KEY_ENV_VAR,
        help=f"Env var holding HMAC signing secret (default: {DEFAULT_SIGNING_KEY_ENV_VAR})",
    )
    parser.add_argument(
        "--keyring-env",
        default=DEFAULT_KEYRING_ENV_VAR,
        help=f"Env var holding JSON keyring map (default: {DEFAULT_KEYRING_ENV_VAR})",
    )
    parser.add_argument(
        "--keyring-file",
        default=None,
        help="Path to JSON file mapping key_id -> secret",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.capsules",
        description="Cryptographically signed GeniusCapsuleV1 cross-project handoff & airlock CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_export = sub.add_parser("export", help="Export and sign a GeniusCapsuleV1 handoff file")
    p_export.add_argument("--source-project", required=True, help="Origin project name")
    p_export.add_argument("--target-project", required=True, help="Destination project name")
    p_export.add_argument("--output", required=True, help="Destination capsule JSON path")
    p_export.add_argument("--payload", default=None, help="JSON file or inline JSON with scars/calibration_priors/smartscripts")
    p_export.add_argument("--scars", default=None, help="JSON file or inline JSON list of scars")
    p_export.add_argument("--calibration-priors", default=None, help="JSON file or inline JSON dict of calibration priors")
    p_export.add_argument("--smartscripts", default=None, help="JSON file or inline JSON list of smartscripts")
    p_export.add_argument("--key-id", default="default", help="Signing key_id (default: default)")
    p_export.add_argument("--created-at-utc", default=None, help="Optional ISO-8601 UTC timestamp")
    p_export.add_argument("--expires-at-utc", default=None, help="Optional ISO-8601 UTC expiry timestamp")
    p_export.add_argument("--ttl-seconds", type=float, default=None, help="Optional TTL in seconds")
    p_export.add_argument(
        "--redact",
        action="store_true",
        help="Explicitly redact detected secrets/local paths instead of failing closed",
    )
    _add_key_args(p_export)
    p_export.set_defaults(func=_cmd_export)

    p_verify = sub.add_parser("verify", help="Verify a GeniusCapsuleV1 file fail-closed")
    p_verify.add_argument("capsule", help="Path to capsule JSON file")
    p_verify.add_argument("--now-utc", default=None, help="Override current UTC timestamp for TTL checks")
    p_verify.add_argument("--allow-unsigned", action="store_true", help="Allow unsigned capsules")
    _add_key_args(p_verify)
    p_verify.set_defaults(func=_cmd_verify)

    p_import = sub.add_parser("import", help="Verify and import a GeniusCapsuleV1 into a project dir")
    p_import.add_argument("capsule", help="Path to capsule JSON file")
    p_import.add_argument("--target-dir", required=True, help="Destination project directory")
    p_import.add_argument("--expected-target-project", default=None, help="Expected target_project value")
    p_import.add_argument("--now-utc", default=None, help="Override current UTC timestamp for TTL checks")
    _add_key_args(p_import)
    p_import.set_defaults(func=_cmd_import)

    p_inspect = sub.add_parser("inspect", help="Inspect a GeniusCapsuleV1 file")
    p_inspect.add_argument("capsule", help="Path to capsule JSON file")
    p_inspect.set_defaults(func=_cmd_inspect)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return int(args.func(args))
    except CapsuleAirlockError as exc:
        _emit_json(
            {
                "status": "airlock_rejected",
                "error": str(exc),
                "report": exc.report.to_dict(),
            }
        )
        return EXIT_AIRLOCK_REJECTED
    except CapsuleVerificationError as exc:
        _emit_json(
            {
                "status": "verification_failed",
                "error": str(exc),
                "reasons": list(exc.reasons),
                "capsule_id": exc.capsule_id,
            }
        )
        return EXIT_VERIFICATION_FAILED
    except (CapsuleValidationError, GeniusCapsuleError, ValueError, OSError) as exc:
        _emit_json(
            {
                "status": "error",
                "error": str(exc),
            }
        )
        return EXIT_INPUT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
