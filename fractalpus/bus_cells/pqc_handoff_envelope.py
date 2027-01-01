"""PQC-signed (FIPS 204/205 + CNSA 2.0 SHA-384) cross-shift handoff envelope.

Pure Python 3.10+ stdlib ONLY (uses ``datetime.timezone.utc``, never ``UTC``).

Delegates cryptography to:
- ``fractalpus.security.pqc_crypto`` (``slh-dsa-shake-256f`` FIPS 205 default,
  ``slh-dsa-sha2-256f``, extensible ``ml-dsa-87`` FIPS 204 hook; blocks legacy
  ``ed25519`` under ``pqc_strict=True`` with ``DEPRECATED_ALG_BLOCKED``).
- ``fractalpus.security.cnsa2_digest`` (CNSA 2.0 ``sha384`` payload digest).
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

from fractalpus.security.cnsa2_digest import (
    DEFAULT_DIGEST_ALG,
    hash_bytes,
    normalize_digest_alg,
    verify_digest,
)
from fractalpus.security.pqc_crypto import (
    DEFAULT_PQC_ALG,
    DEPRECATED_ALGS,
    ERR_BACKEND_UNAVAILABLE,
    ERR_DEPRECATED_ALG_BLOCKED,
    ERR_MALFORMED_ENVELOPE,
    ERR_SIGNATURE_INVALID,
    KeyPair,
    SignatureEnvelopeV2,
    generate_keypair,
    sign_envelope,
    verify_envelope,
)

HANDOFF_ENVELOPE_VERSION: Final[str] = "1.0"
ERR_DIGEST_MISMATCH: Final[str] = "DIGEST_MISMATCH"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_alg(alg: str) -> str:
    return alg.strip().lower()


def canonicalize_payload(payload: Mapping[str, Any]) -> bytes:
    """Serialize *payload* deterministically to UTF-8 canonical JSON bytes."""
    if not isinstance(payload, Mapping):
        msg = "Handoff payload must be a mapping"
        raise TypeError(msg)
    return json.dumps(
        dict(payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


@dataclass(frozen=True, slots=True)
class HandoffEnvelope:
    """JSON-serializable PQC-signed cross-shift handoff envelope."""

    envelope_version: str
    alg: str
    digest_alg: str
    payload_digest: str
    payload: dict[str, Any]
    signature_envelope: SignatureEnvelopeV2
    created_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "envelope_version": self.envelope_version,
            "alg": self.alg,
            "digest_alg": self.digest_alg,
            "payload_digest": self.payload_digest,
            "payload": self.payload,
            "signature_envelope": self.signature_envelope.to_dict(),
            "created_utc": self.created_utc,
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, indent=indent, ensure_ascii=True)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HandoffEnvelope:
        if not isinstance(data, dict):
            msg = "Handoff envelope must be a mapping"
            raise TypeError(msg)
        for field_name in (
            "envelope_version",
            "alg",
            "digest_alg",
            "payload_digest",
            "created_utc",
        ):
            val = data.get(field_name)
            if not isinstance(val, str) or not val:
                msg = f"Missing or invalid handoff envelope field: {field_name}"
                raise ValueError(msg)
        if data["envelope_version"] != HANDOFF_ENVELOPE_VERSION:
            msg = f"Unsupported handoff envelope version: {data['envelope_version']!r}"
            raise ValueError(msg)
        payload = data.get("payload")
        if not isinstance(payload, dict):
            msg = "Missing or invalid handoff envelope field: payload"
            raise TypeError(msg)
        sig_raw = data.get("signature_envelope")
        if isinstance(sig_raw, SignatureEnvelopeV2):
            sig_env = sig_raw
        elif isinstance(sig_raw, dict):
            sig_env = SignatureEnvelopeV2.from_dict(sig_raw)
        else:
            msg = "Missing or invalid handoff envelope field: signature_envelope"
            raise TypeError(msg)
        return cls(
            envelope_version=data["envelope_version"],
            alg=_normalize_alg(data["alg"]),
            digest_alg=data["digest_alg"].strip().lower(),
            payload_digest=data["payload_digest"],
            payload=payload,
            signature_envelope=sig_env,
            created_utc=data["created_utc"],
        )

    @classmethod
    def from_json(cls, raw: str) -> HandoffEnvelope:
        parsed = json.loads(raw)
        return cls.from_dict(parsed)


@dataclass(frozen=True, slots=True)
class HandoffVerificationResult:
    """Structured fail-closed verification result for a handoff envelope."""

    ok: bool
    alg: str
    digest_alg: str
    error_code: str | None = None
    detail: str | None = None
    payload: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "alg": self.alg,
            "digest_alg": self.digest_alg,
            "error_code": self.error_code,
            "detail": self.detail,
        }


def _signing_binding_bytes(
    *,
    envelope_version: str,
    digest_alg: str,
    payload_digest: str,
    payload_bytes: bytes,
) -> bytes:
    """Bind envelope metadata, CNSA 2.0 digest, and canonical payload bytes."""
    header = f"fractalpus:handoff-env:v{envelope_version}:{digest_alg}:{payload_digest}:".encode(
        "ascii"
    )
    return header + payload_bytes


def seal_handoff_envelope(
    payload: Mapping[str, Any],
    keypair: KeyPair,
    *,
    alg: str | None = None,
    digest_alg: str = DEFAULT_DIGEST_ALG,
    pqc_strict: bool = True,
    created_utc: str | None = None,
    deterministic: bool = False,
) -> HandoffEnvelope:
    """Digest and PQC-sign a cross-shift handoff *payload*.

    Raises ``ValueError`` for weak/deprecated algorithms (e.g. ``ed25519`` under
    ``pqc_strict=True``) and ``RuntimeError`` if ``ml-dsa-87`` is requested
    without a registered backend.
    """
    norm_alg = _normalize_alg(alg or keypair.alg or DEFAULT_PQC_ALG)
    if norm_alg in DEPRECATED_ALGS and pqc_strict:
        msg = f"{ERR_DEPRECATED_ALG_BLOCKED}: {norm_alg} is blocked when pqc_strict=True"
        raise ValueError(msg)

    norm_digest_alg = normalize_digest_alg(digest_alg)
    payload_dict = dict(payload)
    payload_bytes = canonicalize_payload(payload_dict)
    payload_digest = hash_bytes(payload_bytes, alg=norm_digest_alg)
    ts = created_utc or _utc_now_iso()

    binding = _signing_binding_bytes(
        envelope_version=HANDOFF_ENVELOPE_VERSION,
        digest_alg=norm_digest_alg,
        payload_digest=payload_digest,
        payload_bytes=payload_bytes,
    )
    sig_env = sign_envelope(
        binding,
        keypair,
        alg=norm_alg,
        pqc_strict=pqc_strict,
        created_utc=ts,
        deterministic=deterministic,
    )
    return HandoffEnvelope(
        envelope_version=HANDOFF_ENVELOPE_VERSION,
        alg=sig_env.alg,
        digest_alg=norm_digest_alg,
        payload_digest=payload_digest,
        payload=payload_dict,
        signature_envelope=sig_env,
        created_utc=ts,
    )


def verify_handoff_envelope(
    envelope: HandoffEnvelope | dict[str, Any] | str,
    public_key: bytes,
    *,
    pqc_strict: bool = True,
) -> HandoffVerificationResult:
    """Verify a :class:`HandoffEnvelope` (fail-closed)."""
    if isinstance(envelope, str):
        try:
            env = HandoffEnvelope.from_json(envelope)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            return HandoffVerificationResult(
                ok=False,
                alg="unknown",
                digest_alg="unknown",
                error_code=ERR_MALFORMED_ENVELOPE,
                detail=str(exc),
            )
    elif isinstance(envelope, dict):
        try:
            env = HandoffEnvelope.from_dict(envelope)
        except (TypeError, ValueError) as exc:
            return HandoffVerificationResult(
                ok=False,
                alg=str(envelope.get("alg", "unknown")),
                digest_alg=str(envelope.get("digest_alg", "unknown")),
                error_code=ERR_MALFORMED_ENVELOPE,
                detail=str(exc),
            )
    elif isinstance(envelope, HandoffEnvelope):
        env = envelope
    else:
        return HandoffVerificationResult(
            ok=False,
            alg="unknown",
            digest_alg="unknown",
            error_code=ERR_MALFORMED_ENVELOPE,
            detail="Invalid handoff envelope type",
        )

    alg = _normalize_alg(env.alg)
    sig_alg = _normalize_alg(env.signature_envelope.alg)
    if (alg in DEPRECATED_ALGS or sig_alg in DEPRECATED_ALGS) and pqc_strict:
        blocked = alg if alg in DEPRECATED_ALGS else sig_alg
        return HandoffVerificationResult(
            ok=False,
            alg=blocked,
            digest_alg=env.digest_alg,
            error_code=ERR_DEPRECATED_ALG_BLOCKED,
            detail=f"Legacy algorithm {blocked!r} is blocked under pqc_strict=True",
        )

    if alg != sig_alg:
        return HandoffVerificationResult(
            ok=False,
            alg=alg,
            digest_alg=env.digest_alg,
            error_code=ERR_MALFORMED_ENVELOPE,
            detail=f"Envelope alg {alg!r} does not match signature alg {sig_alg!r}",
        )

    payload_bytes = canonicalize_payload(env.payload)
    digest_result = verify_digest(payload_bytes, env.payload_digest, alg=env.digest_alg)
    if not digest_result.ok:
        return HandoffVerificationResult(
            ok=False,
            alg=alg,
            digest_alg=env.digest_alg,
            error_code=ERR_DIGEST_MISMATCH,
            detail=digest_result.reason,
        )

    binding = _signing_binding_bytes(
        envelope_version=env.envelope_version,
        digest_alg=digest_result.alg,
        payload_digest=env.payload_digest,
        payload_bytes=payload_bytes,
    )
    sig_result = verify_envelope(
        env.signature_envelope,
        public_key,
        payload=binding,
        pqc_strict=pqc_strict,
    )
    if not sig_result.ok:
        return HandoffVerificationResult(
            ok=False,
            alg=sig_result.alg,
            digest_alg=digest_result.alg,
            error_code=sig_result.error_code or ERR_SIGNATURE_INVALID,
            detail=sig_result.detail,
        )

    return HandoffVerificationResult(
        ok=True,
        alg=sig_result.alg,
        digest_alg=digest_result.alg,
        payload=env.payload,
    )


def write_handoff_envelope(envelope: HandoffEnvelope, path: Path | str) -> Path:
    """Atomically write *envelope* as BOM-less UTF-8 JSON to *path*."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = (envelope.to_json(indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def read_handoff_envelope(path: Path | str) -> HandoffEnvelope:
    """Read and parse a BOM-less UTF-8 JSON :class:`HandoffEnvelope` from *path*."""
    raw_bytes = Path(path).read_bytes()
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        msg = "Handoff envelope must be BOM-less UTF-8"
        raise ValueError(msg)
    return HandoffEnvelope.from_json(raw_bytes.decode("utf-8"))


def _cmd_pqc_handoff(args: argparse.Namespace) -> int:
    action = args.handoff_action
    if action == "status":
        print(
            json.dumps(
                {
                    "envelope_version": HANDOFF_ENVELOPE_VERSION,
                    "default_alg": DEFAULT_PQC_ALG,
                    "default_digest_alg": DEFAULT_DIGEST_ALG,
                    "pqc_strict_default": True,
                },
                sort_keys=True,
            )
        )
        return 0
    if action == "verify":
        env = read_handoff_envelope(args.envelope)
        pk = base64.b64decode(Path(args.public_key).read_text(encoding="utf-8").strip())
        res = verify_handoff_envelope(env, pk, pqc_strict=not args.allow_legacy)
        print(json.dumps(res.to_dict(), sort_keys=True))
        return 0 if res.ok else 1
    if action == "seal":
        payload = json.loads(Path(args.payload).read_text(encoding="utf-8"))
        kp = generate_keypair(args.alg)
        env = seal_handoff_envelope(payload, kp, alg=args.alg, digest_alg=args.digest_alg)
        write_handoff_envelope(env, args.out)
        if args.public_key_out:
            pk_path = Path(args.public_key_out)
            pk_path.parent.mkdir(parents=True, exist_ok=True)
            pk_path.write_text(
                base64.b64encode(kp.public_key).decode("ascii") + "\n",
                encoding="utf-8",
            )
        print(
            json.dumps(
                {
                    "ok": True,
                    "alg": env.alg,
                    "digest_alg": env.digest_alg,
                    "payload_digest": env.payload_digest,
                    "out": str(args.out),
                },
                sort_keys=True,
            )
        )
        return 0
    if action == "crucible":
        from fractalpus.crucibles.shift_handoff_pheromone_crucible import (
            run_shift_handoff_pheromone_crucible,
        )

        receipt = run_shift_handoff_pheromone_crucible(
            hops=args.hops,
            alg=args.alg,
            digest_alg=args.digest_alg,
            pqc_strict=not args.allow_legacy,
            receipt_out=args.receipt_out or None,
            tamper_hop=args.tamper_hop,
            drop_pheromone_hop=args.drop_pheromone_hop,
            drift_epic_hop=args.drift_epic_hop,
        )
        print(json.dumps(receipt.to_dict(), sort_keys=True))
        return receipt.exit_code
    print(json.dumps({"ok": False, "error_code": ERR_BACKEND_UNAVAILABLE}))
    return 1


def register_subparser(subparsers: Any, org_bus_mod: Any = None) -> None:
    """Register the ``pqc-handoff`` CLI subparser for ``bus_cells`` auto-discovery."""
    del org_bus_mod
    parser = subparsers.add_parser(
        "pqc-handoff",
        help="Seal or verify PQC-signed (FIPS 204/205 + SHA-384) cross-shift handoff envelopes.",
    )
    actions = parser.add_subparsers(dest="handoff_action", required=True)

    status_p = actions.add_parser("status", help="Show PQC handoff envelope defaults.")
    status_p.set_defaults(func=_cmd_pqc_handoff)

    seal_p = actions.add_parser("seal", help="Seal a JSON handoff payload with a PQC keypair.")
    seal_p.add_argument("--payload", required=True, help="Path to JSON payload file.")
    seal_p.add_argument("--out", required=True, help="Output path for signed envelope JSON.")
    seal_p.add_argument("--alg", default=DEFAULT_PQC_ALG, help="PQC signature algorithm.")
    seal_p.add_argument("--digest-alg", default=DEFAULT_DIGEST_ALG, help="CNSA 2.0 digest alg.")
    seal_p.add_argument(
        "--public-key-out",
        default="",
        help="Optional output path for base64 public key.",
    )
    seal_p.set_defaults(func=_cmd_pqc_handoff)

    verify_p = actions.add_parser("verify", help="Verify a PQC-signed handoff envelope JSON.")
    verify_p.add_argument("--envelope", required=True, help="Path to signed envelope JSON.")
    verify_p.add_argument("--public-key", required=True, help="Path to base64 public key file.")
    verify_p.add_argument(
        "--allow-legacy",
        action="store_true",
        help="Disable pqc_strict mode (still blocks unsupported/invalid signatures).",
    )
    verify_p.set_defaults(func=_cmd_pqc_handoff)

    crucible_p = actions.add_parser(
        "crucible",
        help="Run the multi-hop PQC shift-handoff context integrity & pheromone replay crucible.",
    )
    crucible_p.add_argument("--hops", type=int, default=5, help="Number of handoff hops.")
    crucible_p.add_argument("--alg", default=DEFAULT_PQC_ALG, help="PQC signature algorithm.")
    crucible_p.add_argument(
        "--digest-alg",
        default=DEFAULT_DIGEST_ALG,
        help="CNSA 2.0 digest algorithm.",
    )
    crucible_p.add_argument(
        "--receipt-out",
        default="",
        help="Optional output path for BOM-less UTF-8 JSON receipt.",
    )
    crucible_p.add_argument(
        "--allow-legacy",
        action="store_true",
        help="Disable pqc_strict mode.",
    )
    crucible_p.add_argument(
        "--tamper-hop",
        type=int,
        default=None,
        help="Inject a 1-byte tamper at the given 1-indexed hop.",
    )
    crucible_p.add_argument(
        "--drop-pheromone-hop",
        type=int,
        default=None,
        help="Inject a dropped pheromone at the given 1-indexed hop.",
    )
    crucible_p.add_argument(
        "--drift-epic-hop",
        type=int,
        default=None,
        help="Inject active epic state drift at the given 1-indexed hop.",
    )
    crucible_p.set_defaults(func=_cmd_pqc_handoff)


__all__ = [
    "ERR_DIGEST_MISMATCH",
    "HANDOFF_ENVELOPE_VERSION",
    "HandoffEnvelope",
    "HandoffVerificationResult",
    "canonicalize_payload",
    "read_handoff_envelope",
    "register_subparser",
    "seal_handoff_envelope",
    "verify_handoff_envelope",
    "write_handoff_envelope",
]
