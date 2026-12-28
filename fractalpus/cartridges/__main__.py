"""CLI entry point for ``python -m fractalpus.cartridges`` / ``fractalpus cartridge``."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from collections.abc import Mapping, Sequence
from typing import Any

from fractalpus.proof_carrying_capsules import CapsuleKeyring

from .composer import compose_cartridges, import_cartridge, list_cartridges
from .genius_capsule import export_genius_capsule, import_genius_capsule
from .packager import export_cartridge
from .verifier import verify_cartridge

_MERGE_STRATEGIES = ("union", "prefer_imported", "prefer_existing", "prefer_higher_score")


def _emit_cartridge_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.cartridges.cli"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"cartridges:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _load_keyring(keyring_json: str | None) -> CapsuleKeyring | None:
    if not keyring_json:
        return None
    raw = json.loads(Path(keyring_json).read_text(encoding="utf-8-sig"))
    if not isinstance(raw, Mapping):
        raise ValueError("keyring JSON must be a mapping")
    hmac_keys = raw.get("hmac_keys") if isinstance(raw.get("hmac_keys"), Mapping) else raw
    return CapsuleKeyring(hmac_keys={str(k): str(v) for k, v in hmac_keys.items()})


def _split_csv_items(values: Sequence[str] | None) -> tuple[str, ...]:
    items: list[str] = []
    for raw in values or ():
        for part in str(raw).split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in items:
                items.append(cleaned)
    return tuple(items)


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))


def _emit_error(exc: Exception, *, as_json: bool) -> int:
    if as_json:
        _print_json({"ok": False, "error": str(exc)})
    else:
        print(f"error: {exc}", file=sys.stderr)
    return 1


def _handle_export(args: argparse.Namespace) -> int:
    try:
        keyring = _load_keyring(getattr(args, "keyring_json", None))
        cartridge = export_cartridge(
            args.repo,
            args.out,
            name=args.name,
            version=args.version,
            domain_tags=_split_csv_items(args.domain),
            source_stack=_split_csv_items(args.stack),
            keyring=keyring,
            key_id=getattr(args, "key_id", None),
            attach_merkle=bool(getattr(args, "attach_merkle", False)),
        )
    except Exception as exc:
        return _emit_error(exc, as_json=args.json)

    if args.json:
        _print_json(cartridge.to_dict())
    else:
        print(
            f"exported cartridge '{cartridge.cartridge_id}' ({cartridge.version}) "
            f"to {args.out} [sha256={cartridge.bundle_sha256}]"
        )
    return 0


def _handle_verify(args: argparse.Namespace) -> int:
    try:
        keyring = _load_keyring(getattr(args, "keyring_json", None))
        result = verify_cartridge(
            args.bundle,
            keyring=keyring,
            require_signature=bool(getattr(args, "require_signature", False)),
            require_merkle_proof=bool(getattr(args, "require_merkle", False)),
            max_verification_ms=getattr(args, "max_ms", None),
        )
    except Exception as exc:
        return _emit_error(exc, as_json=args.json)

    if args.json:
        _print_json(result.to_dict())
    elif result.ok:
        print(f"OK: {args.bundle} [sha256={result.bundle_sha256}]")
    else:
        print(f"INVALID: {args.bundle} ({len(result.violations)} violation(s))")
        for violation in result.violations:
            if isinstance(violation, dict):
                code = violation.get("code", "")
                path = violation.get("path", "")
                detail = violation.get("detail", "")
            else:
                code = violation.code
                path = violation.path
                detail = violation.detail
            print(f"  - [{code}] {path}: {detail}")
    return 0 if result.ok else 1


def _handle_import(args: argparse.Namespace) -> int:
    try:
        keyring = _load_keyring(getattr(args, "keyring_json", None))
        report = import_cartridge(
            args.bundle,
            args.repo,
            strategy=args.strategy,
            verify_first=True,
            keyring=keyring,
            require_signature=bool(getattr(args, "require_signature", False)),
            require_merkle_proof=bool(getattr(args, "require_merkle", False)),
            max_verification_ms=getattr(args, "max_ms", None),
        )
    except Exception as exc:
        return _emit_error(exc, as_json=args.json)

    if args.json:
        _print_json(report.to_dict())
    elif report.ok:
        print(
            f"imported cartridge '{report.cartridge_id}' into {report.target_repo_root} "
            f"[strategy={report.strategy}, overlays=+{report.overlays_added}/~{report.overlays_updated}/={report.overlays_skipped}, "
            f"squads=+{report.squads_added}/~{report.squads_updated}/={report.squads_skipped}, "
            f"smartscripts=+{report.smartscripts_added}/~{report.smartscripts_updated}/={report.smartscripts_skipped}, "
            f"probes=+{report.probes_added}/~{report.probes_updated}/={report.probes_skipped}]"
        )
    else:
        print(f"import failed for {args.bundle} ({len(report.violations)} violation(s))", file=sys.stderr)
        for violation in report.violations:
            print(
                f"  - [{violation.get('code', '')}] {violation.get('path', '')}: {violation.get('detail', '')}",
                file=sys.stderr,
            )
    return 0 if report.ok else 1


def _handle_compose(args: argparse.Namespace) -> int:
    try:
        keyring = _load_keyring(getattr(args, "keyring_json", None))
        cartridge = compose_cartridges(
            args.bundles,
            args.out,
            name=args.name,
            version=args.version,
            strategy=args.strategy,
            keyring=keyring,
            key_id=getattr(args, "key_id", None),
            attach_merkle=bool(getattr(args, "attach_merkle", False)),
        )
    except Exception as exc:
        return _emit_error(exc, as_json=args.json)

    if args.json:
        _print_json(cartridge.to_dict())
    else:
        print(
            f"composed {len(args.bundles)} cartridge(s) into '{cartridge.cartridge_id}' "
            f"({cartridge.version}) at {args.out} [sha256={cartridge.bundle_sha256}]"
        )
    return 0


def _handle_list(args: argparse.Namespace) -> int:
    try:
        listing = list_cartridges(repo_root=args.repo, search_dir=args.dir)
    except Exception as exc:
        return _emit_error(exc, as_json=args.json)

    if args.json:
        _print_json(listing)
    else:
        imported = listing.get("imported", [])
        discovered = listing.get("discovered", [])
        print(f"Imported ({len(imported)}):")
        for item in imported:
            print(f"  - {item.get('cartridge_id', '')} [{item.get('bundle_sha256', '')}]")
        print(f"Discovered ({len(discovered)}):")
        for item in discovered:
            if isinstance(item, dict):
                print(f"  - {item.get('path', item.get('cartridge_id', ''))}")
            else:
                print(f"  - {item}")
    return 0


def _extract_signing_key(args: argparse.Namespace) -> bytes | str | None:
    explicit = getattr(args, "signing_key", None)
    if explicit:
        return str(explicit)
    keyring_json = getattr(args, "keyring_json", None)
    if not keyring_json:
        return None
    raw = json.loads(Path(keyring_json).read_text(encoding="utf-8-sig"))
    if not isinstance(raw, Mapping):
        raise ValueError("keyring JSON must be a mapping")
    hmac_keys = raw.get("hmac_keys") if isinstance(raw.get("hmac_keys"), Mapping) else raw
    kid = getattr(args, "key_id", None) or "default"
    if kid in hmac_keys:
        return str(hmac_keys[kid])
    if len(hmac_keys) == 1:
        return str(next(iter(hmac_keys.values())))
    return None


def _handle_export_genius(args: argparse.Namespace) -> int:
    try:
        signing_key = _extract_signing_key(args)
        report = export_genius_capsule(
            args.repo,
            args.out,
            name=args.name,
            include_shadow_squads=bool(getattr(args, "include_shadow_squads", False)),
            consent_override=getattr(args, "consent_override", None),
            signing_key=signing_key,
            key_id=str(getattr(args, "key_id", None) or "default"),
        )
        if args.json:
            _print_json(report.to_dict())
        elif report.ok:
            print(
                f"exported genius capsule '{report.capsule_id}' to {report.capsule_path} "
                f"[merkle={report.merkle_root}, squads={report.squads_count}, "
                f"tablets={report.arrival_tablets_count}, smartscripts={report.smartscripts_count}]"
            )
        else:
            print(
                f"export-genius blocked ({report.consent_state}): {report.blocked_reason}",
                file=sys.stderr,
            )
        return 0 if report.ok else 1
    except Exception as exc:
        return _emit_error(exc, as_json=args.json)


def _handle_import_genius(args: argparse.Namespace) -> int:
    try:
        signing_key = _extract_signing_key(args)
        report = import_genius_capsule(
            args.bundle,
            args.repo,
            strategy=args.strategy,
            consent_override=getattr(args, "consent_override", None),
            signing_key=signing_key,
            require_signature=bool(getattr(args, "require_signature", False)),
        )
        if args.json:
            _print_json(report.to_dict())
        elif report.ok:
            print(
                f"imported genius capsule '{report.capsule_id}' into {report.target_repo_root} "
                f"[squads=+{report.squads_added}/~{report.squads_updated}/={report.squads_skipped}, "
                f"tablets=+{report.tablets_added}/~{report.tablets_updated}/={report.tablets_skipped}, "
                f"smartscripts=+{report.smartscripts_added}/~{report.smartscripts_updated}/={report.smartscripts_skipped}]"
            )
        else:
            print(
                f"import-genius blocked ({report.consent_state}): {report.blocked_reason}",
                file=sys.stderr,
            )
        return 0 if report.ok else 1
    except Exception as exc:
        return _emit_error(exc, as_json=args.json)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.cartridges",
        description="Export, verify, import, compose, and list portable domain cartridges.",
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    p_export = subparsers.add_parser("export", help="Export a privacy-scrubbed domain cartridge.")
    p_export.add_argument("--repo", required=True, help="Source repository root path.")
    p_export.add_argument("--out", required=True, help="Output cartridge bundle path.")
    p_export.add_argument("--name", default="", help="Optional cartridge display name.")
    p_export.add_argument("--version", default="1.0.0", help="Cartridge semantic version.")
    p_export.add_argument(
        "--domain",
        action="append",
        default=[],
        help="Domain tag (repeatable or comma-separated).",
    )
    p_export.add_argument(
        "--stack",
        action="append",
        default=[],
        help="Source stack item (repeatable or comma-separated).",
    )
    p_export.add_argument("--keyring-json", default=None, help="Path to HMAC keyring JSON file.")
    p_export.add_argument("--key-id", default=None, help="Signing key_id in keyring.")
    p_export.add_argument("--attach-merkle", action="store_true", help="Attach RFC 6962 Merkle proofs.")
    p_export.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_export.set_defaults(func=_handle_export)

    p_verify = subparsers.add_parser("verify", help="Verify a domain cartridge bundle.")
    p_verify.add_argument("bundle", help="Path to the cartridge bundle JSON file.")
    p_verify.add_argument("--keyring-json", default=None, help="Path to HMAC keyring JSON file.")
    p_verify.add_argument("--require-signature", action="store_true", help="Require a valid detached signature.")
    p_verify.add_argument("--require-merkle", action="store_true", help="Require valid RFC 6962 Merkle proofs.")
    p_verify.add_argument("--max-ms", type=float, default=None, help="Fail if verification exceeds this latency (ms).")
    p_verify.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_verify.set_defaults(func=_handle_verify)

    p_import = subparsers.add_parser("import", help="Verify and import a domain cartridge into a repo.")
    p_import.add_argument("bundle", help="Path to the cartridge bundle JSON file.")
    p_import.add_argument("--repo", required=True, help="Target repository root path.")
    p_import.add_argument(
        "--strategy",
        choices=_MERGE_STRATEGIES,
        default="union",
        help="Merge strategy for conflicting records.",
    )
    p_import.add_argument("--keyring-json", default=None, help="Path to HMAC keyring JSON file.")
    p_import.add_argument("--require-signature", action="store_true", help="Require a valid detached signature.")
    p_import.add_argument("--require-merkle", action="store_true", help="Require valid RFC 6962 Merkle proofs.")
    p_import.add_argument("--max-ms", type=float, default=None, help="Fail if verification exceeds this latency (ms).")
    p_import.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_import.set_defaults(func=_handle_import)

    p_compose = subparsers.add_parser("compose", help="Compose multiple cartridges into a single bundle.")
    p_compose.add_argument("bundles", nargs="+", help="Input cartridge bundle paths.")
    p_compose.add_argument("--out", required=True, help="Output composed cartridge bundle path.")
    p_compose.add_argument("--name", default="", help="Optional composed cartridge display name.")
    p_compose.add_argument("--version", default="1.0.0", help="Composed cartridge semantic version.")
    p_compose.add_argument(
        "--strategy",
        choices=_MERGE_STRATEGIES,
        default="prefer_higher_score",
        help="Merge strategy for conflicting records.",
    )
    p_compose.add_argument("--keyring-json", default=None, help="Path to HMAC keyring JSON file.")
    p_compose.add_argument("--key-id", default=None, help="Signing key_id in keyring.")
    p_compose.add_argument("--attach-merkle", action="store_true", help="Attach RFC 6962 Merkle proofs.")
    p_compose.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_compose.set_defaults(func=_handle_compose)

    p_list = subparsers.add_parser("list", help="List imported and discovered domain cartridges.")
    p_list.add_argument("--repo", default=None, help="Optional repository root path.")
    p_list.add_argument("--dir", default=None, help="Optional directory to scan for bundles.")
    p_list.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_list.set_defaults(func=_handle_list)

    p_exp_g = subparsers.add_parser(
        "export-genius",
        help="Export a consent-gated, privacy-scrubbed Genius Capsule.",
    )
    p_exp_g.add_argument("--repo", required=True, help="Source repository root path.")
    p_exp_g.add_argument("--out", required=True, help="Output genius capsule JSON path.")
    p_exp_g.add_argument("--name", default="", help="Optional capsule display name.")
    p_exp_g.add_argument("--version", default="1.0.0", help="Capsule semantic version.")
    p_exp_g.add_argument(
        "--consent-override",
        default=None,
        help="Explicit federation consent override (e.g. 'granted').",
    )
    p_exp_g.add_argument("--keyring-json", default=None, help="Path to HMAC keyring JSON file.")
    p_exp_g.add_argument("--key-id", default=None, help="Signing key_id in keyring.")
    p_exp_g.add_argument("--signing-key", default=None, help="HMAC signing key material.")
    p_exp_g.add_argument(
        "--no-require-merkle",
        action="store_true",
        help="Do not attach RFC 6962 Merkle proofs on export.",
    )
    p_exp_g.add_argument(
        "--include-shadow-squads",
        action="store_true",
        help="Include shadow-only/inactive squads.",
    )
    p_exp_g.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_exp_g.set_defaults(func=_handle_export_genius)

    p_imp_g = subparsers.add_parser(
        "import-genius",
        help="Verify consent/integrity/privacy and import a Genius Capsule.",
    )
    p_imp_g.add_argument("bundle", help="Path to the genius capsule JSON file.")
    p_imp_g.add_argument("--repo", required=True, help="Target repository root path.")
    p_imp_g.add_argument(
        "--strategy",
        choices=_MERGE_STRATEGIES,
        default="union",
        help="Merge strategy for conflicting records.",
    )
    p_imp_g.add_argument(
        "--consent-override",
        default=None,
        help="Explicit federation consent override (e.g. 'granted').",
    )
    p_imp_g.add_argument("--keyring-json", default=None, help="Path to HMAC keyring JSON file.")
    p_imp_g.add_argument("--key-id", default=None, help="Signing key_id in keyring.")
    p_imp_g.add_argument("--signing-key", default=None, help="HMAC signing key material.")
    p_imp_g.add_argument(
        "--require-signature",
        action="store_true",
        help="Require a valid detached signature.",
    )
    p_imp_g.add_argument(
        "--no-require-merkle",
        action="store_true",
        help="Do not require Merkle proofs on import.",
    )
    p_imp_g.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_imp_g.set_defaults(func=_handle_import_genius)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    subcommand = str(getattr(args, "subcommand", "unknown"))
    rc = int(args.func(args))
    _emit_cartridge_decision_effect(
        action=f"cli:{subcommand}",
        consumer_id="fractalpus.cartridges.cli_user",
        activation_mechanism="fractalpus.cartridges.__main__:main",
        before=f"cli_request:{subcommand}",
        after=f"cli_exit:{subcommand}:rc={rc}",
        receipt_id=f"cli:{subcommand}:rc={rc}",
        effective=(rc == 0),
        crashed=False,
        detail={
            "subcommand": subcommand,
            "rc": rc,
            "as_json": bool(getattr(args, "json", False)),
        },
    )
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
