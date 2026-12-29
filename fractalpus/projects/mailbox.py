"""Bidirectional signed Cross-Project Sovereign Mailbox on ``GeniusCapsuleV1``.

Platform law: Antigravity ``send_message`` is strictly intra-project.
This module provides a cryptographically signed, hygiene-gated, replay-defended
cross-project mailbox using atomic ``os.replace`` writes across ``.ops/``
directories:
- ``.ops/cross_project_inbox/<message_id>.json``
- ``.ops/cross_project_outbox/<message_id>.json``
- ``.ops/cross_project_acks/<message_id>.ack.json``
- ``.ops/cross_project_mailbox_seen.json``

Pure Python 3.10+ stdlib + internal Fractalpus imports. ``python -I`` safe.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import tempfile
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.capsules.genius_capsule_v1 import (
    SIGNATURE_ALGORITHM,
    CapsuleHygieneError,
    GeniusCapsuleV1,
    canonical_json_bytes,
    pack_genius_capsule,
    sign_capsule,
    verify_capsule,
)
from fractalpus.smartscripts.dag import PLAN_SCHEMA_VERSION
from fractalpus.tablets_federated.scrubber import (
    scan_tablet_hygiene,
    scrub_tablet_payload,
)

MAILBOX_ENVELOPE_SCHEMA_VERSION = "CrossProjectMailboxEnvelopeV1"
MAILBOX_ACK_SCHEMA_VERSION = "CrossProjectMailboxAckV1"
INBOX_DIRNAME = "cross_project_inbox"
OUTBOX_DIRNAME = "cross_project_outbox"
ACKS_DIRNAME = "cross_project_acks"
SEEN_LEDGER_FILENAME = "cross_project_mailbox_seen.json"

__all__ = [
    "ACKS_DIRNAME",
    "INBOX_DIRNAME",
    "MAILBOX_ACK_SCHEMA_VERSION",
    "MAILBOX_ENVELOPE_SCHEMA_VERSION",
    "OUTBOX_DIRNAME",
    "SEEN_LEDGER_FILENAME",
    "SIGNATURE_ALGORITHM",
    "GeniusCapsuleV1",
    "MailboxError",
    "MailboxHygieneError",
    "MailboxValidationError",
    "ack_mailbox_message",
    "pack_genius_capsule",
    "read_mailbox_inbox",
    "scan_tablet_hygiene",
    "scrub_tablet_payload",
    "send_mailbox_capsule",
    "sign_capsule",
    "verify_capsule",
    "verify_mailbox_ack",
    "verify_mailbox_envelope",
]


class MailboxError(ValueError):
    """Base exception for Cross-Project Sovereign Mailbox operations."""


class MailboxHygieneError(MailboxError):
    """Raised when mailbox content fails Bucket-A zero-leakage hygiene checks."""


class MailboxValidationError(MailboxError):
    """Raised when mailbox inputs or schema validation fail."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _to_key_bytes(signing_key: str | bytes) -> bytes:
    if isinstance(signing_key, bytes):
        key_bytes = signing_key
    elif isinstance(signing_key, str):
        key_bytes = signing_key.encode("utf-8")
    else:
        raise MailboxValidationError("signing_key must be bytes or str")
    if not key_bytes:
        raise MailboxValidationError("signing_key must be non-empty")
    return key_bytes


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write UTF-8 JSON via a sibling temp file and ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(path))
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _default_portal() -> dict[str, Any]:
    return {
        "schema_version": PLAN_SCHEMA_VERSION,
        "plan_id": "sovereign-mailbox-delivery",
        "nodes": [
            {
                "id": "verify_envelope",
                "kind": "det",
                "spec": {"command": ["python", "-B", "-c", "print('ok')"]},
            }
        ],
    }


def _default_squad_cartridge() -> dict[str, Any]:
    return {
        "squad_id": "sovereign-mailbox",
        "roles": [{"role": "receiver", "level": "L0"}],
    }


def _default_verifier_spec() -> dict[str, Any]:
    return {
        "verifier_id": "sovereign-mailbox-v1",
        "command": ["python", "-B", "-c", "print('ok')"],
        "expected_exit_code": 0,
    }


def _next_outbox_seq(source_root: Path, from_project_id: str, to_project_id: str) -> int:
    outbox_dir = source_root / ".ops" / OUTBOX_DIRNAME
    if not outbox_dir.is_dir():
        return 1
    max_seq = 0
    for candidate in outbox_dir.glob("*.json"):
        if candidate.name.startswith("."):
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, Mapping):
            continue
        if (
            data.get("schema_version") == MAILBOX_ENVELOPE_SCHEMA_VERSION
            and data.get("from_project_id") == from_project_id
            and data.get("to_project_id") == to_project_id
        ):
            raw_seq = data.get("seq")
            if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) and raw_seq > max_seq:
                max_seq = raw_seq
    return max_seq + 1


def _load_seen_store(seen_store: Mapping[str, Any] | str | Path | None) -> dict[str, Any]:
    if seen_store is None:
        return {"seen_message_ids": [], "last_seq_by_project": {}}
    if isinstance(seen_store, Mapping):
        raw_ids = seen_store.get("seen_message_ids") or []
        raw_seqs = seen_store.get("last_seq_by_project") or {}
        return {
            "seen_message_ids": [str(x) for x in raw_ids if isinstance(x, str)],
            "last_seq_by_project": {
                str(k): int(v)
                for k, v in raw_seqs.items()
                if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool)
            },
        }
    path = Path(seen_store)
    if not path.exists():
        return {"seen_message_ids": [], "last_seq_by_project": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"seen_message_ids": [], "last_seq_by_project": {}}
    if not isinstance(data, Mapping):
        return {"seen_message_ids": [], "last_seq_by_project": {}}
    return _load_seen_store(data)


def send_mailbox_capsule(
    source_repo: str | Path,
    target_repo: str | Path,
    *,
    from_project_id: str,
    to_project_id: str,
    from_l0_cid: str,
    payload: Mapping[str, Any],
    signing_key: str | bytes,
    topic: str = "federation",
    portal: Mapping[str, Any] | None = None,
    squad_cartridge: Mapping[str, Any] | None = None,
    verifier_spec: Mapping[str, Any] | None = None,
    seq: int | None = None,
    key_id: str = "default",
) -> dict[str, Any]:
    """Pack, sign, hygiene-check, and atomically deliver a ``GeniusCapsuleV1`` mailbox envelope."""
    source_root = Path(source_repo)
    target_root = Path(target_repo)
    if not source_root.is_dir():
        raise MailboxValidationError(f"source_repo does not exist or is not a directory: {source_root}")
    if not target_root.is_dir():
        raise MailboxValidationError(f"target_repo does not exist or is not a directory: {target_root}")

    norm_from = from_project_id.strip() if isinstance(from_project_id, str) else ""
    norm_to = to_project_id.strip() if isinstance(to_project_id, str) else ""
    norm_cid = from_l0_cid.strip() if isinstance(from_l0_cid, str) else ""
    norm_topic = topic.strip() if isinstance(topic, str) else ""
    if not norm_from:
        raise MailboxValidationError("from_project_id must be a non-empty string")
    if not norm_to:
        raise MailboxValidationError("to_project_id must be a non-empty string")
    if not norm_cid:
        raise MailboxValidationError("from_l0_cid must be a non-empty string")
    if not norm_topic:
        raise MailboxValidationError("topic must be a non-empty string")
    if not isinstance(payload, Mapping) or not payload:
        raise MailboxValidationError("payload must be a non-empty mapping")

    _to_key_bytes(signing_key)

    if seq is None:
        effective_seq = _next_outbox_seq(source_root, norm_from, norm_to)
    else:
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
            raise MailboxValidationError("seq must be a positive integer")
        effective_seq = seq

    # Fail-closed Bucket-A hygiene scan BEFORE any file write.
    hygiene_subject = {
        "from_project_id": norm_from,
        "to_project_id": norm_to,
        "from_l0_cid": norm_cid,
        "topic": norm_topic,
        "payload": dict(payload),
    }
    hygiene_report = scan_tablet_hygiene(hygiene_subject)
    if not hygiene_report.clean:
        codes = sorted({v.code for v in hygiene_report.violations})
        raise MailboxHygieneError(
            f"Mailbox payload failed Bucket-A hygiene scan ({len(hygiene_report.violations)} violations: {codes})"
        )

    effective_portal = dict(portal) if portal is not None else _default_portal()
    effective_squad = dict(squad_cartridge) if squad_cartridge is not None else _default_squad_cartridge()
    effective_verifier = dict(verifier_spec) if verifier_spec is not None else _default_verifier_spec()

    try:
        capsule = pack_genius_capsule(
            arrival_tablet=dict(payload),
            portal=effective_portal,
            squad_cartridge=effective_squad,
            verifier_spec=effective_verifier,
            title=f"mailbox:{norm_topic}",
            domain_pack=norm_topic,
            publisher_id=norm_from,
            scope="cross_project",
            scrub=False,
            fail_on_unsanitized=True,
            signing_key=signing_key,
            key_id=key_id,
            repo_root=source_root,
            consent_state="granted",
        )
    except CapsuleHygieneError as exc:
        raise MailboxHygieneError(str(exc)) from exc

    capsule_dict = capsule.to_dict()
    sha256_digest = hashlib.sha256(canonical_json_bytes(capsule_dict)).hexdigest()
    now = datetime.now(timezone.utc)
    created_utc = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    message_id = f"mbx-{now.strftime('%Y%m%dT%H%M%SZ')}-{effective_seq:06d}-{uuid.uuid4().hex[:8]}"

    envelope: dict[str, Any] = {
        "schema_version": MAILBOX_ENVELOPE_SCHEMA_VERSION,
        "message_id": message_id,
        "seq": effective_seq,
        "sha256_digest": sha256_digest,
        "created_utc": created_utc,
        "from_project_id": norm_from,
        "to_project_id": norm_to,
        "from_l0_cid": norm_cid,
        "topic": norm_topic,
        "signature_algorithm": SIGNATURE_ALGORITHM,
        "capsule": capsule_dict,
    }

    target_inbox_path = target_root / ".ops" / INBOX_DIRNAME / f"{message_id}.json"
    source_outbox_path = source_root / ".ops" / OUTBOX_DIRNAME / f"{message_id}.json"
    _atomic_write_json(target_inbox_path, envelope)
    _atomic_write_json(source_outbox_path, envelope)

    return {
        "ok": True,
        "message_id": message_id,
        "seq": effective_seq,
        "sha256_digest": sha256_digest,
        "merkle_root": capsule.merkle_root,
        "capsule_id": capsule.capsule_id,
        "created_utc": created_utc,
        "from_project_id": norm_from,
        "to_project_id": norm_to,
        "from_l0_cid": norm_cid,
        "topic": norm_topic,
        "signature_algorithm": SIGNATURE_ALGORITHM,
        "target_inbox_path": str(target_inbox_path),
        "source_outbox_path": str(source_outbox_path),
    }


def verify_mailbox_envelope(
    envelope_path: str | Path,
    *,
    signing_key: str | bytes,
    seen_store: Mapping[str, Any] | str | Path | None = None,
) -> dict[str, Any]:
    """Verify a mailbox envelope fail-closed without raising on tampered files."""
    path = Path(envelope_path)

    def _reject(
        reason: str,
        *,
        envelope: dict[str, Any] | None = None,
        capsule: dict[str, Any] | None = None,
        capsule_verification: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        env = envelope if isinstance(envelope, Mapping) else {}
        return {
            "valid": False,
            "reason": reason,
            "envelope_path": str(path),
            "message_id": str(env.get("message_id", "")),
            "seq": env.get("seq") if isinstance(env.get("seq"), int) and not isinstance(env.get("seq"), bool) else None,
            "from_project_id": str(env.get("from_project_id", "")),
            "to_project_id": str(env.get("to_project_id", "")),
            "topic": str(env.get("topic", "")),
            "envelope": dict(env) if envelope is not None else None,
            "capsule": dict(capsule) if isinstance(capsule, Mapping) else None,
            "capsule_verification": capsule_verification,
        }

    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return _reject(f"io_error: {exc}")

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        return _reject(f"invalid_json: {exc}")

    if not isinstance(data, Mapping):
        return _reject("invalid_envelope_type")

    if data.get("schema_version") != MAILBOX_ENVELOPE_SCHEMA_VERSION:
        return _reject(
            f"unsupported_schema_version: {data.get('schema_version')!r}",
            envelope=dict(data),
        )

    required_fields = (
        "message_id",
        "seq",
        "sha256_digest",
        "created_utc",
        "from_project_id",
        "to_project_id",
        "from_l0_cid",
        "topic",
        "signature_algorithm",
        "capsule",
    )
    missing = [k for k in required_fields if k not in data]
    if missing:
        return _reject(f"missing_required_fields: {missing}", envelope=dict(data))

    message_id = data["message_id"]
    seq = data["seq"]
    sha256_digest = data["sha256_digest"]
    from_project_id = data["from_project_id"]
    to_project_id = data["to_project_id"]
    from_l0_cid = data["from_l0_cid"]
    topic = data["topic"]
    sig_alg = data["signature_algorithm"]
    capsule_data = data["capsule"]

    if not isinstance(message_id, str) or not message_id.strip():
        return _reject("invalid_message_id", envelope=dict(data))
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
        return _reject("invalid_seq", envelope=dict(data))
    if not isinstance(sha256_digest, str) or len(sha256_digest) != 64:
        return _reject("invalid_sha256_digest", envelope=dict(data))
    if not isinstance(from_project_id, str) or not from_project_id.strip():
        return _reject("invalid_from_project_id", envelope=dict(data))
    if not isinstance(to_project_id, str) or not to_project_id.strip():
        return _reject("invalid_to_project_id", envelope=dict(data))
    if not isinstance(from_l0_cid, str) or not from_l0_cid.strip():
        return _reject("invalid_from_l0_cid", envelope=dict(data))
    if not isinstance(topic, str) or not topic.strip():
        return _reject("invalid_topic", envelope=dict(data))
    if sig_alg != SIGNATURE_ALGORITHM:
        return _reject(f"unsupported_signature_algorithm: {sig_alg!r}", envelope=dict(data))
    if not isinstance(capsule_data, Mapping):
        return _reject("invalid_capsule_type", envelope=dict(data))

    # 1. Verify canonical SHA-256 digest of capsule
    try:
        actual_digest = hashlib.sha256(canonical_json_bytes(dict(capsule_data))).hexdigest()
    except (TypeError, ValueError) as exc:
        return _reject(f"canonical_hash_error: {exc}", envelope=dict(data), capsule=dict(capsule_data))
    if not hmac.compare_digest(actual_digest, sha256_digest.lower()):
        return _reject("sha256_digest_mismatch", envelope=dict(data), capsule=dict(capsule_data))

    # 2. Verify GeniusCapsuleV1 (HMAC-SHA256 signature, Merkle root, hygiene, schema)
    cap_res = verify_capsule(capsule_data, signing_key=signing_key, require_signature=True)
    cap_res_dict = cap_res.to_dict()
    if not cap_res.valid:
        reason_detail = "; ".join(cap_res.reasons) if cap_res.reasons else cap_res.status
        return _reject(
            f"capsule_verification_failed: {reason_detail}",
            envelope=dict(data),
            capsule=dict(capsule_data),
            capsule_verification=cap_res_dict,
        )

    # 3. Bucket-A hygiene check on envelope metadata + capsule
    hygiene_report = scan_tablet_hygiene(
        {
            "from_project_id": from_project_id,
            "to_project_id": to_project_id,
            "from_l0_cid": from_l0_cid,
            "topic": topic,
            "capsule": dict(capsule_data),
        }
    )
    if not hygiene_report.clean:
        codes = sorted({v.code for v in hygiene_report.violations})
        return _reject(
            f"hygiene_violation: {codes}",
            envelope=dict(data),
            capsule=dict(capsule_data),
            capsule_verification=cap_res_dict,
        )

    # 4. Replay defense (duplicate message_id OR regressed seq per from_project_id)
    if seen_store is not None:
        ledger = _load_seen_store(seen_store)
        if message_id in set(ledger["seen_message_ids"]):
            return _reject(
                f"replay_duplicate_message_id: {message_id}",
                envelope=dict(data),
                capsule=dict(capsule_data),
                capsule_verification=cap_res_dict,
            )
        last_seq = ledger["last_seq_by_project"].get(from_project_id)
        if last_seq is not None and seq <= last_seq:
            return _reject(
                f"replay_regressed_seq: seq={seq} <= last_seq={last_seq} for {from_project_id}",
                envelope=dict(data),
                capsule=dict(capsule_data),
                capsule_verification=cap_res_dict,
            )

    return {
        "valid": True,
        "reason": "ok",
        "envelope_path": str(path),
        "message_id": message_id,
        "seq": seq,
        "from_project_id": from_project_id,
        "to_project_id": to_project_id,
        "topic": topic,
        "envelope": dict(data),
        "capsule": dict(capsule_data),
        "capsule_verification": cap_res_dict,
    }


def read_mailbox_inbox(
    repo_path: str | Path,
    *,
    signing_key: str | bytes,
    mark_seen: bool = False,
) -> dict[str, Any]:
    """Scan and verify all signed mailbox envelopes in ``<repo_path>/.ops/cross_project_inbox/``."""
    root = Path(repo_path)
    inbox_dir = root / ".ops" / INBOX_DIRNAME
    seen_path = root / ".ops" / SEEN_LEDGER_FILENAME
    ledger = _load_seen_store(seen_path)

    verified: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    ledger_dirty = False

    if inbox_dir.is_dir():
        candidates = sorted(
            p for p in inbox_dir.glob("*.json") if p.is_file() and not p.name.startswith(".")
        )
        for candidate in candidates:
            # Ignore legacy unsigned CrossProjectTransferV1 envelopes cleanly.
            try:
                peek = json.loads(candidate.read_text(encoding="utf-8"))
                if isinstance(peek, Mapping) and peek.get("schema_version") == "CrossProjectTransferV1":
                    continue
            except (OSError, json.JSONDecodeError):
                pass

            result = verify_mailbox_envelope(
                candidate,
                signing_key=signing_key,
                seen_store=ledger,
            )
            if result["valid"]:
                verified.append(result)
                if mark_seen:
                    msg_id = result["message_id"]
                    from_proj = result["from_project_id"]
                    seq = result["seq"]
                    if msg_id not in ledger["seen_message_ids"]:
                        ledger["seen_message_ids"].append(msg_id)
                    if isinstance(seq, int):
                        prev = ledger["last_seq_by_project"].get(from_proj, 0)
                        if seq > prev:
                            ledger["last_seq_by_project"][from_proj] = seq
                    ledger_dirty = True
            else:
                rejected.append(result)

    if mark_seen and ledger_dirty:
        _atomic_write_json(seen_path, ledger)

    return {
        "verified": verified,
        "rejected": rejected,
        "seen_ledger_path": str(seen_path),
    }


def ack_mailbox_message(
    target_repo: str | Path,
    source_repo: str | Path,
    *,
    message_id: str,
    ack_l0_cid: str,
    status: str = "acked",
    detail: str = "",
    signing_key: str | bytes,
    key_id: str = "default",
) -> dict[str, Any]:
    """Write a signed acknowledgment atomically to both target and source ``.ops/cross_project_acks/``."""
    target_root = Path(target_repo)
    source_root = Path(source_repo)
    if not target_root.is_dir():
        raise MailboxValidationError(f"target_repo does not exist or is not a directory: {target_root}")
    if not source_root.is_dir():
        raise MailboxValidationError(f"source_repo does not exist or is not a directory: {source_root}")

    norm_msg_id = message_id.strip() if isinstance(message_id, str) else ""
    norm_cid = ack_l0_cid.strip() if isinstance(ack_l0_cid, str) else ""
    norm_status = status.strip() if isinstance(status, str) else ""
    norm_detail = detail if isinstance(detail, str) else str(detail)
    norm_kid = str(key_id).strip()
    if not norm_msg_id:
        raise MailboxValidationError("message_id must be a non-empty string")
    if not norm_cid:
        raise MailboxValidationError("ack_l0_cid must be a non-empty string")
    if not norm_status:
        raise MailboxValidationError("status must be a non-empty string")
    if not norm_kid:
        raise MailboxValidationError("key_id must be a non-empty string")

    key_bytes = _to_key_bytes(signing_key)
    created_utc = _utc_now_iso()

    ack_body: dict[str, Any] = {
        "schema_version": MAILBOX_ACK_SCHEMA_VERSION,
        "message_id": norm_msg_id,
        "ack_l0_cid": norm_cid,
        "status": norm_status,
        "detail": norm_detail,
        "created_utc": created_utc,
    }

    hygiene_report = scan_tablet_hygiene(ack_body)
    if not hygiene_report.clean:
        codes = sorted({v.code for v in hygiene_report.violations})
        raise MailboxHygieneError(
            f"Mailbox ack failed Bucket-A hygiene scan ({len(hygiene_report.violations)} violations: {codes})"
        )

    sig_hex = hmac.new(key_bytes, canonical_json_bytes(ack_body), hashlib.sha256).hexdigest().lower()
    ack_envelope: dict[str, Any] = {
        **ack_body,
        "signature": {
            "algorithm": SIGNATURE_ALGORITHM,
            "key_id": norm_kid,
            "sig_hex": sig_hex,
        },
    }

    target_ack_path = target_root / ".ops" / ACKS_DIRNAME / f"{norm_msg_id}.ack.json"
    source_ack_path = source_root / ".ops" / ACKS_DIRNAME / f"{norm_msg_id}.ack.json"
    _atomic_write_json(target_ack_path, ack_envelope)
    _atomic_write_json(source_ack_path, ack_envelope)

    return {
        "ok": True,
        "message_id": norm_msg_id,
        "ack_l0_cid": norm_cid,
        "status": norm_status,
        "detail": norm_detail,
        "created_utc": created_utc,
        "sig_hex": sig_hex,
        "target_ack_path": str(target_ack_path),
        "source_ack_path": str(source_ack_path),
    }


def verify_mailbox_ack(
    ack_path: str | Path,
    *,
    signing_key: str | bytes,
) -> dict[str, Any]:
    """Verify a signed mailbox ack file fail-closed."""
    path = Path(ack_path)
    try:
        key_bytes = _to_key_bytes(signing_key)
    except MailboxValidationError as exc:
        return {"valid": False, "reason": str(exc), "ack_path": str(path), "ack": None}

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"valid": False, "reason": f"load_error: {exc}", "ack_path": str(path), "ack": None}

    if not isinstance(data, Mapping):
        return {"valid": False, "reason": "invalid_ack_type", "ack_path": str(path), "ack": None}
    if data.get("schema_version") != MAILBOX_ACK_SCHEMA_VERSION:
        return {
            "valid": False,
            "reason": f"unsupported_schema_version: {data.get('schema_version')!r}",
            "ack_path": str(path),
            "ack": dict(data),
        }

    sig = data.get("signature")
    if not isinstance(sig, Mapping) or sig.get("algorithm") != SIGNATURE_ALGORITHM:
        return {"valid": False, "reason": "invalid_signature_block", "ack_path": str(path), "ack": dict(data)}
    sig_hex = sig.get("sig_hex")
    if not isinstance(sig_hex, str) or len(sig_hex) != 64:
        return {"valid": False, "reason": "invalid_sig_hex", "ack_path": str(path), "ack": dict(data)}

    ack_body = {k: v for k, v in data.items() if k != "signature"}
    hygiene_report = scan_tablet_hygiene(ack_body)
    if not hygiene_report.clean:
        codes = sorted({v.code for v in hygiene_report.violations})
        return {"valid": False, "reason": f"hygiene_violation: {codes}", "ack_path": str(path), "ack": dict(data)}

    expected_sig = hmac.new(key_bytes, canonical_json_bytes(ack_body), hashlib.sha256).hexdigest().lower()
    if not hmac.compare_digest(expected_sig, sig_hex.lower()):
        return {"valid": False, "reason": "signature_mismatch", "ack_path": str(path), "ack": dict(data)}

    return {
        "valid": True,
        "reason": "ok",
        "ack_path": str(path),
        "message_id": str(data.get("message_id", "")),
        "status": str(data.get("status", "")),
        "ack": dict(data),
    }
