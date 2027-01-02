"""Federated knowledge tablets, graveyard scars, and eval receipts.

Thin backward-compatible facade backed by cohesive drop-in cells under
``fractalpus.federated_tablets_cells``:
- ``hygiene_and_integrity``: schema validation, public-hygiene scanning, and integrity checks
- ``bundle_and_registry``: ``FederatedBundle``, ``PublisherKeyring``, and ``FederatedRegistry``
- ``capsule_export_ops``: airgap-gated bundle/capsule export, verification, and Merkle inclusion
- ``downstream_activation_gate``: fail-closed <50ms zero-trust activation gate
"""
from __future__ import annotations

import argparse
import json
import os  # noqa: F401
import time  # noqa: F401
from collections.abc import Mapping, Sequence
from pathlib import Path

from fractalpus.federated_tablets_cells.bundle_and_registry import (
    BundleRecord,
    FederatedBundle,
    FederatedRegistry,
    PruneReport,
    PublisherKeyring,
    SyncReport,
    VerificationResult,
)
from fractalpus.federated_tablets_cells.bundle_and_registry import (
    _load_source_data as _load_source_data,
)
from fractalpus.federated_tablets_cells.bundle_and_registry import (
    _run_verifier as _run_verifier,
)
from fractalpus.federated_tablets_cells.capsule_export_ops import (
    AirgapExportBlockedError,
    assert_tablet_export_allowed,
    export_bundle,
    export_proof_capsule,
    export_web_asset_contract_capsule,
    import_proof_capsule,
    run_web_asset_contract_capsule,
    verify_bundle_merkle_inclusion,
    verify_proof_capsule,
    verify_web_asset_contract_capsule,
)
from fractalpus.federated_tablets_cells.capsule_export_ops import (
    _load_capsule_input as _load_capsule_input,
)
from fractalpus.federated_tablets_cells.capsule_export_ops import (
    _load_tablet_export_cfg as _load_tablet_export_cfg,
)
from fractalpus.federated_tablets_cells.downstream_activation import (
    DownstreamActivationReceipt,
    verify_downstream_activation_gate,
)
from fractalpus.federated_tablets_cells.downstream_activation import (
    _detect_artifact_kind as _detect_artifact_kind,
)
from fractalpus.federated_tablets_cells.downstream_activation import (
    _replay_ast_witnesses_bounded as _replay_ast_witnesses_bounded,
)
from fractalpus.federated_tablets_cells.downstream_activation import (
    _verify_detached_signature_any_keyring as _verify_detached_signature_any_keyring,
)
from fractalpus.federated_tablets_cells.hygiene_and_integrity import (
    _GH_CAPTURE_RE as _GH_CAPTURE_RE,
)
from fractalpus.federated_tablets_cells.hygiene_and_integrity import (
    _LINUX_HOME_PATH_RE as _LINUX_HOME_PATH_RE,
)
from fractalpus.federated_tablets_cells.hygiene_and_integrity import (
    _MACOS_USER_PATH_RE as _MACOS_USER_PATH_RE,
)
from fractalpus.federated_tablets_cells.hygiene_and_integrity import (
    _OPS_CAPTURES_PATH_RE as _OPS_CAPTURES_PATH_RE,
)
from fractalpus.federated_tablets_cells.hygiene_and_integrity import (
    _REQUIRED_BUNDLE_KEYS as _REQUIRED_BUNDLE_KEYS,
)
from fractalpus.federated_tablets_cells.hygiene_and_integrity import (
    _RFC1918_IP_RE as _RFC1918_IP_RE,
)
from fractalpus.federated_tablets_cells.hygiene_and_integrity import (
    _SECRET_VALUE_PATTERNS as _SECRET_VALUE_PATTERNS,
)
from fractalpus.federated_tablets_cells.hygiene_and_integrity import (
    _SENSITIVE_KEY_NAMES as _SENSITIVE_KEY_NAMES,
)
from fractalpus.federated_tablets_cells.hygiene_and_integrity import (
    _UNC_PATH_RE as _UNC_PATH_RE,
)
from fractalpus.federated_tablets_cells.hygiene_and_integrity import (
    _WINDOWS_DRIVE_PATH_RE as _WINDOWS_DRIVE_PATH_RE,
)
from fractalpus.federated_tablets_cells.hygiene_and_integrity import (
    ARTIFACT_TYPES,
    EVAL_OUTCOMES,
    SCHEMA_VERSION,
    TRUST_TIERS,
    HygieneViolation,
    HygieneViolationError,
    scan_bundle_hygiene,
    verify_bundle_integrity,
)
from fractalpus.federated_tablets_cells.hygiene_and_integrity import (
    _scan_recursive as _scan_recursive,
)
from fractalpus.federated_tablets_cells.hygiene_and_integrity import (
    _scan_text as _scan_text,
)
from fractalpus.federated_tablets_cells.hygiene_and_integrity import (
    _validate_bundle_fields as _validate_bundle_fields,
)
from fractalpus.federated_tablets_cells.hygiene_and_integrity import (
    _validate_payload as _validate_payload,
)
from fractalpus.memory_cells.cone_and_tablet_helpers import (
    _BUNDLE_ID_RE as _BUNDLE_ID_RE,
)
from fractalpus.memory_cells.cone_and_tablet_helpers import _HEX64_RE as _HEX64_RE
from fractalpus.memory_cells.cone_and_tablet_helpers import _ISO_UTC_RE as _ISO_UTC_RE
from fractalpus.memory_cells.cone_and_tablet_helpers import (
    _PLACEHOLDER_USERS as _PLACEHOLDER_USERS,
)
from fractalpus.memory_cells.cone_and_tablet_helpers import (
    IntegrityError,
    canonical_json_bytes,
    compute_bundle_id,
)
from fractalpus.memory_cells.cone_and_tablet_helpers import (
    _is_placeholder_user as _is_placeholder_user,
)
from fractalpus.memory_cells.cone_and_tablet_helpers import (
    _is_valid_ipv4_octets as _is_valid_ipv4_octets,
)
from fractalpus.memory_cells.cone_and_tablet_helpers import (
    _parse_iso_utc as _parse_iso_utc,
)
from fractalpus.memory_cells.cone_and_tablet_helpers import (
    _require_non_empty_str as _require_non_empty_str,
)
from fractalpus.memory_cells.cone_and_tablet_helpers import (
    _require_str_list as _require_str_list,
)
from fractalpus.memory_cells.cone_and_tablet_helpers import (
    _signature_message_bytes as _signature_message_bytes,
)
from fractalpus.memory_cells.cone_and_tablet_helpers import _utc_now_iso as _utc_now_iso
from fractalpus.memory_cells.cone_and_tablet_helpers import (
    _validate_signature_shape as _validate_signature_shape,
)

__all__ = [
    "ARTIFACT_TYPES",
    "EVAL_OUTCOMES",
    "SCHEMA_VERSION",
    "TRUST_TIERS",
    "AirgapExportBlockedError",
    "BundleRecord",
    "DownstreamActivationReceipt",
    "FederatedBundle",
    "FederatedRegistry",
    "HygieneViolation",
    "HygieneViolationError",
    "IntegrityError",
    "PruneReport",
    "PublisherKeyring",
    "SyncReport",
    "VerificationResult",
    "assert_tablet_export_allowed",
    "canonical_json_bytes",
    "compute_bundle_id",
    "export_bundle",
    "export_proof_capsule",
    "export_web_asset_contract_capsule",
    "import_proof_capsule",
    "main",
    "run_web_asset_contract_capsule",
    "scan_bundle_hygiene",
    "verify_bundle_integrity",
    "verify_bundle_merkle_inclusion",
    "verify_downstream_activation_gate",
    "verify_proof_capsule",
    "verify_web_asset_contract_capsule",
]


def _run_self_test() -> int:
    sample = {"b": 2, "a": 1}
    if canonical_json_bytes(sample) != b'{"a":1,"b":2}':
        return 1
    if not compute_bundle_id(sample).startswith("sha256:"):
        return 1
    print(json.dumps({"status": "ok", "module": "fractalpus.federated_tablets"}))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for federated_tablets and proof-carrying capsules."""
    parser = argparse.ArgumentParser(prog="fractalpus.federated_tablets")
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run built-in self-test and exit.",
    )
    subparsers = parser.add_subparsers(dest="command")

    p_export = subparsers.add_parser("export-capsule", help="Export a proof capsule.")
    p_export.add_argument("--input", required=True, help="Input capsule JSON path.")
    p_export.add_argument("--output", required=True, help="Output capsule JSON path.")
    p_export.add_argument(
        "--allow-export",
        action="store_true",
        help="Override federated_tablets.export_enabled for explicit CLI export.",
    )

    p_verify = subparsers.add_parser("verify-capsule", help="Verify a proof capsule.")
    p_verify.add_argument("--input", required=True, help="Input capsule JSON path.")
    p_verify.add_argument(
        "--allow-unsigned",
        action="store_true",
        help="Allow unsigned capsules during verification.",
    )

    p_import = subparsers.add_parser("import-capsule", help="Import a proof capsule.")
    p_import.add_argument("--input", required=True, help="Input capsule JSON path.")
    p_import.add_argument("--ledger", default=None, help="Optional CapsuleLedger path.")
    p_import.add_argument(
        "--allow-unsigned",
        action="store_true",
        help="Allow unsigned capsules during import.",
    )

    for sub in (p_export, p_verify, p_import):
        sub.add_argument(
            "--keyring-json",
            default=None,
            help="Path to JSON file mapping {key_id: secret_str}.",
        )
        sub.add_argument("--key-id", default=None, help="HMAC key ID.")
        sub.add_argument("--secret", default=None, help="HMAC secret string.")

    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.self_test:
        return _run_self_test()

    keyring_keys: dict[str, str] = {}
    if getattr(args, "keyring_json", None):
        loaded_keys = json.loads(Path(args.keyring_json).read_text(encoding="utf-8"))
        if isinstance(loaded_keys, Mapping):
            keyring_keys.update({str(k): str(v) for k, v in loaded_keys.items()})
    if getattr(args, "key_id", None) and getattr(args, "secret", None) is not None:
        keyring_keys[str(args.key_id)] = str(args.secret)

    keyring = None
    if keyring_keys:
        from fractalpus.proof_carrying_capsules import CapsuleKeyring

        keyring = CapsuleKeyring(hmac_keys=keyring_keys)

    if args.command == "export-capsule":
        raw = json.loads(Path(args.input).read_text(encoding="utf-8"))
        cfg = {"federated_tablets": {"export_enabled": True}} if args.allow_export else None
        dest = export_proof_capsule(
            raw,
            args.output,
            keyring=keyring,
            key_id=args.key_id,
            cfg=cfg,
        )
        print(json.dumps({"status": "exported", "path": str(dest)}))
        return 0

    if args.command in ("verify-capsule", "import-capsule"):
        from fractalpus.proof_carrying_capsules import (
            CapsuleLedger,
            CapsuleTrustPolicy,
        )

        policy = CapsuleTrustPolicy(
            trusted_key_ids=tuple(keyring_keys.keys()),
            require_signature=not args.allow_unsigned,
        )
        if args.command == "verify-capsule":
            receipt = verify_proof_capsule(args.input, policy, keyring=keyring)
        else:
            ledger = CapsuleLedger(args.ledger) if args.ledger else None
            receipt, _ = import_proof_capsule(
                args.input, policy, keyring=keyring, ledger=ledger
            )
        print(
            json.dumps(
                {
                    "status": receipt.status,
                    "capsule_id": receipt.capsule_id,
                    "reject_reason": receipt.reject_reason,
                }
            )
        )
        return 0 if receipt.status == "ACCEPTED" else 1

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
