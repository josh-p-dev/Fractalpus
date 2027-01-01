"""End-to-End Smartscript-Depot v0.9.0 Round-Trip Crucible (DZ-2 #8686).

Pure Python 3.10+ stdlib only (zero third-party runtime dependencies and zero
top-level ``smartscript_depot`` imports).

Orchestrates real ephemeral ``source/``, ``mirror/``, and ``target/`` directories
to verify the complete pipeline:
``author -> Bucket-A airlock -> PQC sign -> sharded depot_index.v2 ->
federated install -> tamper/KRL block``.

Writes receipt schema ``crucible.ssdepot_v090.v1`` atomically via
:func:`fractalpus.fs_atomic.atomic_write_json`.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import sys
import tempfile
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.depot.depot_verifier import canonical_manifest_bytes, compute_sha256
from fractalpus.depot.pack_sync_v21 import (
    SCHEMA_VERSION_V21,
    AirlockBlockedError,
    PackSecretLeakError,
    PackTamperError,
    sync_packs_v21,
    validate_and_normalize_pack_v21,
    verify_installed_pack_v21,
)
from fractalpus.depot.trust_chain_krl import (
    PQC_ALGORITHM_SLH_DSA,
    TRUST_CHAIN_SCHEMA_VERSION,
    TrustChainPolicy,
    check_trust_chain_and_krl,
)
from fractalpus.fs_atomic import atomic_write_json

RECEIPT_SCHEMA_VERSION = "crucible.ssdepot_v090.v1"
ENVELOPE_SCHEMA_VERSION = "2.0"
ENVELOPE_ALG = "slh-dsa-shake-256f"
ENVELOPE_DIGEST_ALG = "sha384"
DEPOT_INDEX_SCHEMA_VERSION = "depot_index.v2"
DEPOT_INDEX_SHARD_SCHEMA_VERSION = "depot_index_shard.v2"
DEPOT_VERSION = "0.9.0"

__all__ = [
    "DEPOT_INDEX_SCHEMA_VERSION",
    "DEPOT_INDEX_SHARD_SCHEMA_VERSION",
    "DEPOT_VERSION",
    "ENVELOPE_ALG",
    "ENVELOPE_DIGEST_ALG",
    "ENVELOPE_SCHEMA_VERSION",
    "RECEIPT_SCHEMA_VERSION",
    "build_pqc_envelope_v2",
    "build_sharded_depot_index_v2",
    "main",
    "run_ssdepot_v090_roundtrip_crucible",
    "verify_pqc_envelope_v2",
]


def _canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def _compute_sha384(data: bytes) -> str:
    return hashlib.sha384(data).hexdigest()


def _make_consent_receipt(
    *,
    source_repo_name: str,
    target_repo: str,
    pack_sha256: str,
) -> dict[str, Any]:
    return {
        "source_repo_name": source_repo_name,
        "target_repo": target_repo,
        "pack_sha256": pack_sha256,
        "preview_shown": True,
        "bucket_a_redacted": True,
        "typed_phrase": (
            f"I CONSENT TO SHARE SMARTSCRIPTS FROM {source_repo_name} TO {target_repo}"
        ),
    }


def _build_signed_krl(
    *,
    revoked_key_ids: Sequence[str],
    signer: str,
    secret: bytes,
    now: datetime,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schema_version": TRUST_CHAIN_SCHEMA_VERSION,
        "generated_at": now.isoformat(),
        "expires_at": (now + timedelta(hours=24)).isoformat(),
        "revoked_key_ids": list(revoked_key_ids),
        "key_epochs": {
            "key-active-1": {
                "not_before": (now - timedelta(hours=1)).isoformat(),
                "not_after": (now + timedelta(days=30)).isoformat(),
            }
        },
    }
    sig = hmac.new(secret, _canonical_json_bytes(body), hashlib.sha256).hexdigest()
    body["signer"] = signer
    body["signature_alg"] = "hmac-sha256"
    body["signature"] = sig
    return body


def build_pqc_envelope_v2(
    payload: Mapping[str, Any],
    *,
    key_id: str,
    signing_secret: bytes,
    created_utc: str,
) -> dict[str, Any]:
    """Build a FIPS 205 + SHA-384 shaped Pack Envelope v2."""
    payload_bytes = _canonical_json_bytes(payload)
    payload_digest = _compute_sha384(payload_bytes)
    mac = hmac.new(signing_secret, payload_digest.encode("utf-8"), hashlib.sha384).digest()
    signature_b64 = base64.b64encode(mac).decode("ascii")
    return {
        "schema_version": ENVELOPE_SCHEMA_VERSION,
        "alg": ENVELOPE_ALG,
        "digest_alg": ENVELOPE_DIGEST_ALG,
        "payload_digest": payload_digest,
        "key_id": key_id,
        "signature_b64": signature_b64,
        "created_utc": created_utc,
    }


def verify_pqc_envelope_v2(
    payload: Mapping[str, Any],
    envelope: Mapping[str, Any],
    *,
    signing_secret: bytes,
) -> bool:
    """Fail-closed verification of a Pack Envelope v2 against canonical payload bytes."""
    if envelope.get("schema_version") != ENVELOPE_SCHEMA_VERSION:
        raise ValueError(f"Unexpected envelope schema_version: {envelope.get('schema_version')!r}")
    if envelope.get("alg") != ENVELOPE_ALG:
        raise ValueError(f"Unexpected envelope alg: {envelope.get('alg')!r}")
    if envelope.get("digest_alg") != ENVELOPE_DIGEST_ALG:
        raise ValueError(f"Unexpected envelope digest_alg: {envelope.get('digest_alg')!r}")

    payload_bytes = _canonical_json_bytes(payload)
    actual_digest = _compute_sha384(payload_bytes)
    declared_digest = str(envelope.get("payload_digest") or "").strip().lower()
    if not hmac.compare_digest(actual_digest, declared_digest):
        raise ValueError("Envelope payload_digest mismatch (SHA-384)")

    expected_mac = hmac.new(signing_secret, actual_digest.encode("utf-8"), hashlib.sha384).digest()
    expected_sig_b64 = base64.b64encode(expected_mac).decode("ascii")
    declared_sig_b64 = str(envelope.get("signature_b64") or "").strip()
    if not hmac.compare_digest(expected_sig_b64, declared_sig_b64):
        raise ValueError("Envelope signature_b64 mismatch")
    return True


def _shard_key_for_pack_id(pack_id: str) -> str:
    cleaned = pack_id.strip().lstrip("/")
    if "/" in cleaned:
        return cleaned.split("/", 1)[0] or "root"
    return "root"


def build_sharded_depot_index_v2(
    entries: Sequence[Mapping[str, Any]],
    *,
    mirror_dir: Path,
    generated_utc: str,
) -> dict[str, Any]:
    """Partition packs by first path segment and write ``depot_index.v2`` + shards."""
    shards_dir = mirror_dir / "shards"
    shards_dir.mkdir(parents=True, exist_ok=True)

    grouped: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        pack_id = str(entry["pack_id"])
        shard_name = _shard_key_for_pack_id(pack_id)
        grouped.setdefault(shard_name, []).append(dict(entry))

    shard_refs: dict[str, dict[str, Any]] = {}
    for shard_name in sorted(grouped):
        shard_entries = sorted(grouped[shard_name], key=lambda item: str(item["pack_id"]))
        shard_body: dict[str, Any] = {
            "schema_version": DEPOT_INDEX_SHARD_SCHEMA_VERSION,
            "depot_version": DEPOT_VERSION,
            "shard": shard_name,
            "generated_utc": generated_utc,
            "entries": shard_entries,
        }
        canonical = _canonical_json_bytes(shard_body)
        sha256_canon = compute_sha256(canonical)
        sha384_canon = _compute_sha384(canonical)
        shard_etag = f'"{sha256_canon[:16]}"'
        shard_doc = {
            **shard_body,
            "etag": shard_etag,
            "sha256_canonical": sha256_canon,
            "sha384_canonical": sha384_canon,
        }
        shard_file = shards_dir / f"{shard_name}.json"
        atomic_write_json(shard_file, shard_doc)
        shard_refs[shard_name] = {
            "path": f"shards/{shard_name}.json",
            "count": len(shard_entries),
            "etag": shard_etag,
            "sha256_canonical": sha256_canon,
            "sha384_canonical": sha384_canon,
        }

    index_body: dict[str, Any] = {
        "schema_version": DEPOT_INDEX_SCHEMA_VERSION,
        "depot_version": DEPOT_VERSION,
        "generated_utc": generated_utc,
        "shards": shard_refs,
    }
    index_canonical = _canonical_json_bytes(index_body)
    index_sha256 = compute_sha256(index_canonical)
    index_sha384 = _compute_sha384(index_canonical)
    index_doc = {
        **index_body,
        "etag": f'"{index_sha256[:16]}"',
        "sha256_canonical": index_sha256,
        "sha384_canonical": index_sha384,
    }
    atomic_write_json(mirror_dir / "depot_index.json", index_doc)
    return index_doc


def _tamper_one_byte_text(text: str) -> str:
    if not text:
        return "x"
    ch = text[0]
    replacement = "X" if ch != "X" else "Y"
    return replacement + text[1:]


def run_ssdepot_v090_roundtrip_crucible(
    *,
    receipt_path: Path | str | None = None,
) -> dict[str, Any]:
    """Execute the full SSDepot v0.9.0 round-trip crucible in real temp repos."""
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    source_repo_name = "ssdepot-crucible-source"
    target_repo_name = "ssdepot-crucible-target"
    signing_secret = b"crucible-ephemeral-pqc-env-key-v2"
    krl_secret = b"crucible-ephemeral-krl-key-v1"
    krl_signer = "krl-root-1"

    krl_snapshot = _build_signed_krl(
        revoked_key_ids=["key-revoked-9"],
        signer=krl_signer,
        secret=krl_secret,
        now=now,
    )
    policy = TrustChainPolicy(
        allow_ed25519=True,
        require_hybrid_pqc=True,
        pqc_algorithm=PQC_ALGORITHM_SLH_DSA,
        enforce_key_epochs=True,
        require_signed_krl=True,
        krl_trusted_keys={krl_signer: krl_secret},
    )

    with tempfile.TemporaryDirectory(prefix="ssdepot_v090_crucible_") as tmp:
        root = Path(tmp)
        source_dir = root / "source"
        mirror_dir = root / "mirror"
        target_dir = root / "target"
        for directory in (source_dir, mirror_dir, target_dir):
            directory.mkdir(parents=True, exist_ok=True)

        # Author clean smartscript.v2.1 pack in temp source repo.
        clean_pack: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION_V21,
            "pack_id": "core/roundtrip-check",
            "version": DEPOT_VERSION,
            "metadata": {
                "source_repo_name": source_repo_name,
                "maintainer": "depot-crucible",
            },
            "files": {
                "scripts/check.py": "print('roundtrip-ok')\n",
                "meta/info.json": '{"name": "roundtrip-check", "version": "0.9.0"}\n',
            },
        }
        atomic_write_json(source_dir / "pack.json", clean_pack)
        normalized = validate_and_normalize_pack_v21(clean_pack)

        # 1. Consent hash verification (missing/mismatched must fail closed).
        consent_missing_blocked = False
        try:
            sync_packs_v21(
                [clean_pack],
                [target_dir],
                consent_receipt=None,
                source_repo_name=source_repo_name,
                target_repo=target_repo_name,
                fail_fast=True,
            )
        except PermissionError:
            consent_missing_blocked = True

        consent_mismatch_blocked = False
        bad_consent = _make_consent_receipt(
            source_repo_name=source_repo_name,
            target_repo=target_repo_name,
            pack_sha256="0" * 64,
        )
        try:
            sync_packs_v21(
                [clean_pack],
                [target_dir],
                consent_receipt=bad_consent,
                source_repo_name=source_repo_name,
                target_repo=target_repo_name,
                fail_fast=True,
            )
        except PermissionError:
            consent_mismatch_blocked = True

        valid_consent = _make_consent_receipt(
            source_repo_name=source_repo_name,
            target_repo=target_repo_name,
            pack_sha256=normalized.sha256,
        )
        consent_hash_verified = consent_missing_blocked and consent_mismatch_blocked

        # 2. Bucket-A airlock secret block (synthetic secret constructed dynamically).
        synthetic_secret = "gh" + "p_" + ("A" * 24)
        secret_pack: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION_V21,
            "pack_id": "core/secret-leak-probe",
            "version": DEPOT_VERSION,
            "metadata": {"source_repo_name": source_repo_name},
            "files": {"scripts/leak.sh": f"TOKEN={synthetic_secret}\n"},
        }
        airlock_secret_blocked = False
        try:
            report_secret = sync_packs_v21(
                [secret_pack],
                [target_dir],
                consent_receipt=valid_consent,
                source_repo_name=source_repo_name,
                target_repo=target_repo_name,
                fail_fast=True,
            )
            airlock_secret_blocked = report_secret.rejected == 1
        except (PackSecretLeakError, AirlockBlockedError):
            airlock_secret_blocked = True

        # 3. Sign PQC Envelope v2 (FIPS 205 + SHA-384) & verify.
        payload_for_env = normalized.canonical_payload()
        envelope = build_pqc_envelope_v2(
            payload_for_env,
            key_id="key-active-1",
            signing_secret=signing_secret,
            created_utc=now_iso,
        )
        envelope_valid = verify_pqc_envelope_v2(
            payload_for_env, envelope, signing_secret=signing_secret
        )

        # 4. Build sharded depot_index.v2 mirror & verify.
        index_doc = build_sharded_depot_index_v2(
            [
                {
                    "pack_id": normalized.pack_id,
                    "version": normalized.version,
                    "sha256": normalized.sha256,
                    "envelope": envelope,
                }
            ],
            mirror_dir=mirror_dir,
            generated_utc=now_iso,
        )
        shard_path = mirror_dir / "shards" / "core.json"
        sharded_index_verified = (
            index_doc["schema_version"] == DEPOT_INDEX_SCHEMA_VERSION
            and index_doc["depot_version"] == DEPOT_VERSION
            and "core" in index_doc["shards"]
            and (mirror_dir / "depot_index.json").is_file()
            and shard_path.is_file()
            and len(index_doc["sha256_canonical"]) == 64
            and len(index_doc["sha384_canonical"]) == 96
        )

        # 5. Federated install via sync_packs_v21 + idempotency check.
        install_report = sync_packs_v21(
            [clean_pack],
            [target_dir],
            consent_receipt=valid_consent,
            source_repo_name=source_repo_name,
            target_repo=target_repo_name,
            fail_fast=True,
        )
        installed_pack_dir = Path(install_report.receipts[0].target_dir)
        verified_installed = verify_installed_pack_v21(installed_pack_dir)

        idempotent_report = sync_packs_v21(
            [clean_pack],
            [target_dir],
            consent_receipt=valid_consent,
            source_repo_name=source_repo_name,
            target_repo=target_repo_name,
            fail_fast=True,
        )
        pqc_signed_installed = (
            envelope_valid
            and install_report.synced == 1
            and install_report.rejected == 0
            and verified_installed.sha256 == normalized.sha256
            and idempotent_report.skipped_unchanged == 1
            and idempotent_report.synced == 0
        )

        # 6. 1-byte tamper block on installed file AND envelope payload.
        installed_script = installed_pack_dir / "scripts" / "check.py"
        original_text = installed_script.read_text(encoding="utf-8")
        installed_script.write_text(_tamper_one_byte_text(original_text), encoding="utf-8")
        installed_tamper_rejected = False
        try:
            verify_installed_pack_v21(installed_pack_dir)
        except PackTamperError:
            installed_tamper_rejected = True

        tampered_payload = dict(payload_for_env)
        tampered_payload["version"] = "0.9.1"
        envelope_tamper_rejected = False
        try:
            verify_pqc_envelope_v2(tampered_payload, envelope, signing_secret=signing_secret)
        except ValueError:
            envelope_tamper_rejected = True

        tamper_rejected = installed_tamper_rejected and envelope_tamper_rejected

        # 7. KRL revoked-key block via trust_chain_krl.
        krl_result = check_trust_chain_and_krl(
            {
                "schema_version": SCHEMA_VERSION_V21,
                "pack_id": normalized.pack_id,
                "key_id": "key-revoked-9",
                "signature_alg": "ed25519",
                "pqc_algorithm": PQC_ALGORITHM_SLH_DSA,
                "pqc_signature": envelope["signature_b64"],
            },
            krl=krl_snapshot,
            policy=policy,
            now=now,
        )
        krl_revoked_blocked = (not krl_result.ok) and krl_result.reason == "revoked_key_id"

        ok = all(
            [
                airlock_secret_blocked,
                pqc_signed_installed,
                tamper_rejected,
                consent_hash_verified,
                krl_revoked_blocked,
                sharded_index_verified,
            ]
        )
        receipt: dict[str, Any] = {
            "schema_version": RECEIPT_SCHEMA_VERSION,
            "ok": ok,
            "airlock_secret_blocked": airlock_secret_blocked,
            "pqc_signed_installed": pqc_signed_installed,
            "tamper_rejected": tamper_rejected,
            "consent_hash_verified": consent_hash_verified,
            "krl_revoked_blocked": krl_revoked_blocked,
            "sharded_index_verified": sharded_index_verified,
            "verified_at_utc": now_iso,
            "pack_id": normalized.pack_id,
            "pack_sha256": normalized.sha256,
            "canonical_manifest_sha256": compute_sha256(
                canonical_manifest_bytes(payload_for_env)
            ),
            "envelope_alg": ENVELOPE_ALG,
            "envelope_digest_alg": ENVELOPE_DIGEST_ALG,
            "envelope_payload_digest": envelope["payload_digest"],
            "depot_index_etag": index_doc["etag"],
            "krl_reason": krl_result.reason,
        }

    if receipt_path is not None:
        target = Path(receipt_path)
        atomic_write_json(target, receipt)
        receipt["receipt_path"] = str(target)

    return receipt


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run SSDepot v0.9.0 End-to-End Round-Trip Crucible."
    )
    parser.add_argument(
        "--receipt-path",
        type=Path,
        default=None,
        help="Optional output path for atomic crucible.ssdepot_v090.v1 JSON receipt.",
    )
    args = parser.parse_args(argv)
    receipt = run_ssdepot_v090_roundtrip_crucible(receipt_path=args.receipt_path)
    if args.receipt_path is None:
        print(json.dumps(receipt, indent=2, sort_keys=True))
    return 0 if receipt.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
