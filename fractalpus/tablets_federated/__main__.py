"""Live CLI entrypoint for ``python -m fractalpus.tablets_federated``.

Subcommands:
  - ``packs``   List/inspect curated C5 Arrival Tablets with hygiene & byte-budget checks.
  - ``build``   Validate (and optionally HMAC-sign) a curated or custom tablet JSON.
  - ``verify``  Verify a signed tablet capsule against trust policy and optional keyring.
  - ``export``  Consent-gated export of a tablet capsule to the federation directory.
  - ``import``  Consent-gated import & verification of federated tablet capsules.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any, Sequence

from .curated_packs import (
    CURATED_DEFAULT_EXPIRY_UTC,
    CURATED_DEFAULT_PUBLISHER,
    build_all_curated_tablets,
    get_curated_tablet,
    list_curated_packs,
)
from .federation_bridge import export_signed_tablet, import_signed_tablets
from .schema import (
    CANONICAL_PROVENANCES,
    MAX_TABLET_BYTES,
    DomainPackTablet,
    SignedTabletCapsule,
    TabletSchemaError,
    canonical_json_str,
)
from .scrubber import TabletHygieneError, assert_tablet_clean, scan_tablet_hygiene
from .signing import (
    TabletKeyring,
    TabletSigningError,
    TabletTrustPolicy,
    sign_tablet_capsule,
    verify_tablet_capsule,
)


def _emit_json(payload: Any, *, stream: Any = None) -> None:
    target = sys.stdout if stream is None else stream
    target.write(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n")


def _emit_error(message: str, *, as_json: bool, code: str = "error", details: Any = None) -> int:
    if as_json:
        body: dict[str, Any] = {"ok": False, "error": code, "message": message}
        if details is not None:
            body["details"] = details
        _emit_json(body, stream=sys.stdout)
    else:
        sys.stderr.write(f"error ({code}): {message}\n")
    return 1


def _load_json_object(path_str: str) -> dict[str, Any]:
    path = Path(path_str)
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"Unable to read input file {path_str!r}: {exc}") from exc
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {path_str!r}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object in {path_str!r}, got {type(parsed).__name__}")
    return parsed


def _write_text_atomic(path_str: str, content: str) -> Path:
    dest = Path(path_str)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, dest)
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise
    return dest


def _load_hmac_secret(hmac_secret_env: str | None, key_file: str | None) -> bytes | None:
    if hmac_secret_env and key_file:
        raise ValueError("Provide only one of --hmac-secret-env or --key-file, not both")
    if hmac_secret_env:
        raw = os.environ.get(hmac_secret_env)
        if not raw:
            raise ValueError(
                f"Environment variable {hmac_secret_env!r} is not set or empty"
            )
        return raw.encode("utf-8")
    if key_file:
        path = Path(key_file)
        try:
            data = path.read_bytes().rstrip(b"\r\n")
        except OSError as exc:
            raise ValueError(f"Unable to read key file {key_file!r}: {exc}") from exc
        if not data:
            raise ValueError(f"Key file {key_file!r} is empty")
        return data
    return None


def _build_keyring(
    key_id: str | None,
    hmac_secret_env: str | None,
    key_file: str | None,
) -> TabletKeyring | None:
    has_secret_src = bool(hmac_secret_env or key_file)
    if not key_id and not has_secret_src:
        return None
    if key_id and not has_secret_src:
        raise ValueError("--key-id requires either --hmac-secret-env or --key-file")
    if has_secret_src and not key_id:
        raise ValueError("--hmac-secret-env / --key-file requires --key-id")
    secret = _load_hmac_secret(hmac_secret_env, key_file)
    assert key_id is not None and secret is not None
    return TabletKeyring(hmac_keys={key_id: secret})


def _build_trust_policy(args: argparse.Namespace) -> TabletTrustPolicy:
    return TabletTrustPolicy(
        trusted_key_ids=tuple(args.trusted_key_id or ()),
        revoked_key_ids=tuple(args.revoked_key_id or ()),
        require_signature=not bool(args.no_require_signature),
        allow_expired=bool(args.allow_expired),
    )


def _cmd_packs(args: argparse.Namespace) -> int:
    available = list_curated_packs()
    if args.domain:
        tablets = {args.domain: get_curated_tablet(args.domain)}
        ordered_packs = (args.domain,)
    else:
        tablets = build_all_curated_tablets()
        ordered_packs = available

    entries: list[dict[str, Any]] = []
    all_ok = True
    for pack in ordered_packs:
        tablet = tablets[pack]
        tablet_dict = tablet.to_dict()
        report = scan_tablet_hygiene(tablet_dict)
        byte_size = tablet.byte_size()
        within_budget = byte_size < MAX_TABLET_BYTES
        if not report.clean or not within_budget:
            all_ok = False
        entries.append(
            {
                "domain_pack": pack,
                "tablet_id": tablet.tablet_id,
                "version": tablet.version,
                "byte_size": byte_size,
                "max_bytes": MAX_TABLET_BYTES,
                "within_budget": within_budget,
                "hygiene_clean": report.clean,
                "hygiene_digest": report.digest_sha256,
                "violation_count": len(report.violations),
                "violations": [v.to_dict() for v in report.violations],
                "tablet": tablet_dict,
            }
        )

    if args.json:
        _emit_json(
            {
                "ok": all_ok,
                "count": len(entries),
                "available_packs": list(available),
                "packs": entries,
            }
        )
    else:
        for entry in entries:
            status = "CLEAN" if (entry["hygiene_clean"] and entry["within_budget"]) else "ISSUE"
            sys.stdout.write(
                f"{entry['domain_pack']}: {status} "
                f"({entry['byte_size']}/{entry['max_bytes']} bytes) "
                f"id={entry['tablet_id']}\n"
            )
    return 0 if all_ok else 1


def _cmd_build(args: argparse.Namespace) -> int:
    if args.domain:
        tablet = get_curated_tablet(
            args.domain,
            publisher_id=args.publisher or CURATED_DEFAULT_PUBLISHER,
            expiry_utc=args.expiry_utc or CURATED_DEFAULT_EXPIRY_UTC,
        )
    else:
        raw = _load_json_object(args.input)
        tablet = DomainPackTablet.from_dict(raw)

    report = assert_tablet_clean(tablet.to_dict())
    keyring = _build_keyring(args.key_id, args.hmac_secret_env, args.key_file)

    if keyring is not None:
        assert args.key_id is not None
        capsule = sign_tablet_capsule(
            tablet,
            keyring,
            args.key_id,
            publisher_id=args.publisher or tablet.publisher_id,
            expiry_utc=args.expiry_utc or tablet.expiry_utc,
        )
        artifact = capsule.to_dict()
        kind = "signed_capsule"
        capsule_id: str | None = capsule.capsule_id
        byte_size = capsule.byte_size()
    else:
        artifact = tablet.to_dict()
        kind = "tablet"
        capsule_id = None
        byte_size = tablet.byte_size()

    serialized = canonical_json_str(artifact)
    out_path_str: str | None = None
    if args.out:
        written = _write_text_atomic(args.out, serialized + "\n")
        out_path_str = str(written)

    if args.json:
        _emit_json(
            {
                "ok": True,
                "kind": kind,
                "domain_pack": tablet.domain_pack,
                "tablet_id": tablet.tablet_id,
                "capsule_id": capsule_id,
                "byte_size": byte_size,
                "max_bytes": MAX_TABLET_BYTES,
                "hygiene_clean": report.clean,
                "hygiene_digest": report.digest_sha256,
                "out": out_path_str,
                "artifact": artifact,
            }
        )
    else:
        dest_note = f" -> {out_path_str}" if out_path_str else ""
        cap_note = f" capsule_id={capsule_id}" if capsule_id else ""
        sys.stdout.write(
            f"Built {kind} for {tablet.domain_pack}: "
            f"tablet_id={tablet.tablet_id}{cap_note} "
            f"({tablet.byte_size()}/{MAX_TABLET_BYTES} tablet bytes){dest_note}\n"
        )
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    raw = _load_json_object(args.input)
    capsule = SignedTabletCapsule.from_dict(raw)
    trust_policy = _build_trust_policy(args)
    keyring = _build_keyring(args.key_id, args.hmac_secret_env, args.key_file)
    result = verify_tablet_capsule(capsule, trust_policy, keyring=keyring)
    result_dict = result.to_dict()

    if args.json:
        _emit_json(result_dict)
    else:
        sys.stdout.write(
            f"{result.status}: reason={result.reason} "
            f"capsule_id={result.capsule_id} tablet_id={result.tablet_id} "
            f"signature_valid={result.signature_valid} hygiene_clean={result.hygiene_clean} "
            f"budget_bytes={result.budget_bytes}\n"
        )
    return 0 if result.valid else 1


def _cmd_export(args: argparse.Namespace) -> int:
    raw = _load_json_object(args.input)
    keyring = _build_keyring(args.key_id, args.hmac_secret_env, args.key_file)
    wants_policy = bool(
        args.trusted_key_id
        or args.revoked_key_id
        or args.key_id
        or args.allow_expired
        or args.no_require_signature
    )
    trust_policy = _build_trust_policy(args) if wants_policy else None

    receipt = export_signed_tablet(
        args.repo,
        raw,
        trust_policy=trust_policy,
        keyring=keyring,
        federation_dir=args.federation_dir,
        global_consent_path=args.global_consent,
        target_peer_repo=args.peer,
        provenance=args.provenance,
        record_ledger=not bool(args.no_ledger),
    )
    receipt_dict = receipt.to_dict()

    if args.json:
        _emit_json(receipt_dict)
    else:
        sys.stdout.write(
            f"{receipt.status}: reason={receipt.reason} "
            f"consent_state={receipt.consent_state} "
            f"capsule_id={receipt.capsule_id} export_path={receipt.export_path}\n"
        )
    return 0 if receipt.status == "EXPORTED" else 2


def _cmd_import(args: argparse.Namespace) -> int:
    trust_policy = _build_trust_policy(args)
    keyring = _build_keyring(args.key_id, args.hmac_secret_env, args.key_file)

    receipt = import_signed_tablets(
        args.repo,
        trust_policy=trust_policy,
        keyring=keyring,
        federation_dir=args.federation_dir,
        global_consent_path=args.global_consent,
        source_peer_repo=args.peer,
        domain_pack=args.domain,
        provenance=args.provenance,
        record_ledger=not bool(args.no_ledger),
    )
    receipt_dict = receipt.to_dict()

    if args.json:
        _emit_json(receipt_dict)
    else:
        sys.stdout.write(
            f"{receipt.status}: reason={receipt.reason} "
            f"consent_state={receipt.consent_state} "
            f"imported={len(receipt.tablets)} rejected={len(receipt.rejected)}\n"
        )
    return 0 if receipt.status == "IMPORTED" else 2


def _add_key_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--key-id", default=None, help="Key ID for HMAC signing/verification.")
    parser.add_argument(
        "--hmac-secret-env",
        default=None,
        help="Name of environment variable holding the HMAC secret.",
    )
    parser.add_argument(
        "--key-file",
        default=None,
        help="Path to file containing the HMAC secret bytes.",
    )


def _add_policy_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--trusted-key-id",
        action="append",
        default=[],
        help="Trusted key ID (repeatable).",
    )
    parser.add_argument(
        "--revoked-key-id",
        action="append",
        default=[],
        help="Revoked key ID (repeatable).",
    )
    parser.add_argument(
        "--allow-expired",
        action="store_true",
        help="Allow expired capsules during verification.",
    )
    parser.add_argument(
        "--no-require-signature",
        action="store_true",
        help="Do not require a capsule signature during verification.",
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for ``python -m fractalpus.tablets_federated``."""
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.tablets_federated",
        description="Manage curated, scrubbed, signed, and consent-gated C5 Arrival Tablets.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_packs = sub.add_parser("packs", help="List and inspect curated domain pack tablets.")
    p_packs.add_argument("--domain", default=None, help="Inspect a single curated domain pack.")
    p_packs.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_packs.set_defaults(func=_cmd_packs)

    p_build = sub.add_parser("build", help="Validate and optionally sign a domain pack tablet.")
    src_group = p_build.add_mutually_exclusive_group(required=True)
    src_group.add_argument("--domain", default=None, help="Curated domain pack name.")
    src_group.add_argument("--input", default=None, help="Path to an unsigned tablet JSON file.")
    p_build.add_argument("--publisher", default=None, help="Override publisher_id.")
    p_build.add_argument("--expiry-utc", default=None, help="Override expiry_utc (ISO-8601 Z).")
    _add_key_args(p_build)
    p_build.add_argument("--out", default=None, help="Write canonical JSON output to this path.")
    p_build.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_build.set_defaults(func=_cmd_build)

    p_verify = sub.add_parser("verify", help="Verify a signed tablet capsule.")
    p_verify.add_argument("--input", required=True, help="Path to capsule JSON file.")
    _add_policy_args(p_verify)
    _add_key_args(p_verify)
    p_verify.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_verify.set_defaults(func=_cmd_verify)

    provenance_choices = sorted(CANONICAL_PROVENANCES)

    p_export = sub.add_parser(
        "export", help="Export a signed tablet capsule to federation storage."
    )
    p_export.add_argument("--repo", required=True, help="Repository root directory.")
    p_export.add_argument("--input", required=True, help="Path to capsule JSON file.")
    p_export.add_argument("--federation-dir", default=None, help="Override federation directory.")
    p_export.add_argument("--global-consent", default=None, help="Override global consent path.")
    p_export.add_argument("--peer", default=None, help="Target peer repository reference.")
    _add_policy_args(p_export)
    _add_key_args(p_export)
    p_export.add_argument(
        "--provenance",
        choices=provenance_choices,
        default="live_execution",
        help="Canonical provenance tag for ledger recording.",
    )
    p_export.add_argument("--no-ledger", action="store_true", help="Skip capability ledger events.")
    p_export.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_export.set_defaults(func=_cmd_export)

    p_import = sub.add_parser(
        "import", help="Import and verify signed tablet capsules from federation storage."
    )
    p_import.add_argument("--repo", required=True, help="Repository root directory.")
    p_import.add_argument("--federation-dir", default=None, help="Override federation directory.")
    p_import.add_argument("--global-consent", default=None, help="Override global consent path.")
    p_import.add_argument("--peer", default=None, help="Source peer repository reference.")
    p_import.add_argument("--domain", default=None, help="Filter imported capsules by domain pack.")
    _add_policy_args(p_import)
    _add_key_args(p_import)
    p_import.add_argument(
        "--provenance",
        choices=provenance_choices,
        default="live_execution",
        help="Canonical provenance tag for ledger recording.",
    )
    p_import.add_argument("--no-ledger", action="store_true", help="Skip capability ledger events.")
    p_import.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_import.set_defaults(func=_cmd_import)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning process exit code."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    as_json = bool(getattr(args, "json", False))
    try:
        return int(args.func(args))
    except TabletHygieneError as exc:
        return _emit_error(
            str(exc),
            as_json=as_json,
            code="hygiene_violation",
            details=exc.report.to_dict(),
        )
    except (TabletSchemaError, TabletSigningError) as exc:
        return _emit_error(str(exc), as_json=as_json, code=type(exc).__name__)
    except KeyError as exc:
        return _emit_error(str(exc), as_json=as_json, code="unknown_pack")
    except ValueError as exc:
        return _emit_error(str(exc), as_json=as_json, code="invalid_input")


if __name__ == "__main__":
    raise SystemExit(main())
