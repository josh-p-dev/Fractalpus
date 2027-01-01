"""Signed-index delta synchronization and fail-closed cache integrity.

Pure Python 3.10+ stdlib only (no external packages).

Provides deterministic delta computation between Depot signed indexes,
strict path/ID validation, fail-closed sequence/hash/signature verification,
and single-commit atomic writes via :func:`fractalpus.fs_atomic.atomic_write_json`.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.depot.depot_verifier import (
    canonical_manifest_bytes,
    compute_sha256,
    verify_manifest_signature,
)
from fractalpus.fs_atomic import atomic_write_json

INDEX_SCHEMA_VERSION = "depot.signed_index.v1"
SIGNED_INDEX_FILENAME = "signed_index.json"

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")

__all__ = [
    "INDEX_SCHEMA_VERSION",
    "SIGNED_INDEX_FILENAME",
    "IndexDeltaSyncReport",
    "apply_verified_index_delta",
    "compute_index_delta",
    "validate_pack_id",
]


@dataclass(frozen=True)
class IndexDeltaSyncReport:
    """Structured outcome of applying a Depot signed-index delta."""

    ok: bool
    reason: str
    base_sequence: int
    target_sequence: int
    applied_count: int
    rejected_count: int
    deleted_count: int = 0
    skipped_count: int = 0
    applied_pack_ids: tuple[str, ...] = ()
    rejected_pack_ids: tuple[str, ...] = ()
    reason_codes: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    index_path: str = ""
    index_sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "base_sequence": self.base_sequence,
            "target_sequence": self.target_sequence,
            "applied_count": self.applied_count,
            "rejected_count": self.rejected_count,
            "deleted_count": self.deleted_count,
            "skipped_count": self.skipped_count,
            "applied_pack_ids": list(self.applied_pack_ids),
            "rejected_pack_ids": list(self.rejected_pack_ids),
            "reason_codes": list(self.reason_codes),
            "errors": list(self.errors),
            "index_path": self.index_path,
            "index_sha256": self.index_sha256,
        }


def _is_non_negative_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _normalize_sha256(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if cleaned.lower().startswith("sha256:"):
        cleaned = cleaned[7:].strip()
    lower = cleaned.lower()
    if not _HEX64_RE.fullmatch(lower):
        return None
    return lower


def _compute_delta_sha256(
    base_sequence: int,
    target_sequence: int,
    upserts: Mapping[str, Any],
    deletes: Sequence[str],
) -> str:
    body = {
        "base_sequence": base_sequence,
        "target_sequence": target_sequence,
        "upserts": dict(sorted(upserts.items())),
        "deletes": sorted(deletes),
    }
    return hashlib.sha256(_canonical_json(body).encode("utf-8")).hexdigest()


def _to_raw_bytes(value: Any) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode("utf-8")
    if isinstance(value, Mapping):
        return _canonical_json(value).encode("utf-8")
    raise TypeError(f"Unsupported payload type: {type(value).__name__}")


def _record_failure(
    reason_codes: list[str],
    errors: list[str],
    rejected_ids: list[str],
    code: str,
    message: str,
    pack_id: str | None = None,
) -> None:
    if code not in reason_codes:
        reason_codes.append(code)
    errors.append(message)
    if pack_id is not None:
        rejected_ids.append(pack_id)


def _make_failure_report(
    *,
    reason_codes: Sequence[str],
    errors: Sequence[str],
    rejected_ids: Sequence[str],
    base_sequence: int,
    target_sequence: int,
    index_path: Path,
) -> IndexDeltaSyncReport:
    unique_codes = tuple(dict.fromkeys(reason_codes))
    unique_rejected = tuple(sorted(set(rejected_ids)))
    primary = unique_codes[0] if unique_codes else "invalid_delta"
    return IndexDeltaSyncReport(
        ok=False,
        reason=primary,
        base_sequence=base_sequence,
        target_sequence=target_sequence,
        applied_count=0,
        rejected_count=len(unique_rejected) or 1,
        rejected_pack_ids=unique_rejected,
        reason_codes=unique_codes,
        errors=tuple(errors),
        index_path=str(index_path),
    )


def validate_pack_id(pack_id: str) -> str:
    """Validate a Depot pack ID against path traversal and unsafe forms.

    Rejects non-strings, empty/whitespace values, NUL bytes, backslashes,
    leading ``/``, Windows drive prefixes (``C:``), and empty / ``.`` / ``..``
    path segments.
    """
    if not isinstance(pack_id, str):
        raise ValueError(f"pack_id must be a string, got {type(pack_id).__name__}")  # noqa: TRY004
    if not pack_id or not pack_id.strip():
        raise ValueError("pack_id must not be empty or whitespace")
    if pack_id != pack_id.strip():
        raise ValueError(f"pack_id must not have leading/trailing whitespace: {pack_id!r}")
    if "\x00" in pack_id:
        raise ValueError(f"pack_id must not contain NUL bytes: {pack_id!r}")
    if "\\" in pack_id:
        raise ValueError(f"pack_id must not contain backslashes: {pack_id!r}")
    if pack_id.startswith("/"):
        raise ValueError(f"pack_id must not start with '/': {pack_id!r}")
    if _WINDOWS_DRIVE_RE.match(pack_id):
        raise ValueError(f"pack_id must not start with a Windows drive prefix: {pack_id!r}")
    for segment in pack_id.split("/"):
        if segment in {"", ".", ".."}:
            raise ValueError(f"pack_id contains invalid path segment {segment!r}: {pack_id!r}")
    return pack_id


def compute_index_delta(
    local_index: Mapping[str, Any],
    remote_index: Mapping[str, Any],
) -> dict[str, Any]:
    """Compute a deterministic delta from *local_index* to *remote_index*.

    This function is pure and never mutates either input mapping.
    """
    base_sequence = local_index.get("sequence", local_index.get("seq", 0))
    target_sequence = remote_index.get("sequence", remote_index.get("seq", 0))
    if not _is_non_negative_int(base_sequence):
        raise ValueError(f"local_index sequence must be a non-negative int: {base_sequence!r}")
    if not _is_non_negative_int(target_sequence):
        raise ValueError(f"remote_index sequence must be a non-negative int: {target_sequence!r}")

    local_entries_raw = local_index.get("entries", {})
    remote_entries_raw = remote_index.get("entries", {})
    if not isinstance(local_entries_raw, Mapping):
        raise TypeError("local_index['entries'] must be a mapping")
    if not isinstance(remote_entries_raw, Mapping):
        raise TypeError("remote_index['entries'] must be a mapping")

    upserts: dict[str, Any] = {}
    unchanged_count = 0
    for pack_id in sorted(remote_entries_raw):
        remote_entry = remote_entries_raw[pack_id]
        if pack_id in local_entries_raw and (
            _canonical_json(local_entries_raw[pack_id]) == _canonical_json(remote_entry)
        ):
            unchanged_count += 1
        else:
            upserts[pack_id] = copy.deepcopy(remote_entry)

    deletes = sorted(pack_id for pack_id in local_entries_raw if pack_id not in remote_entries_raw)
    delta_sha256 = _compute_delta_sha256(base_sequence, target_sequence, upserts, deletes)
    return {
        "schema_version": INDEX_SCHEMA_VERSION,
        "base_sequence": base_sequence,
        "target_sequence": target_sequence,
        "upserts": upserts,
        "deletes": deletes,
        "unchanged_count": unchanged_count,
        "delta_sha256": delta_sha256,
    }


def apply_verified_index_delta(
    index_path: Path | str,
    delta: Mapping[str, Any],
    *,
    signature_secret: bytes | str | None = None,
    trusted_keys: Mapping[str, bytes | str] | None = None,
    public_key: bytes | str | None = None,
    require_signed: bool = False,
    allow_sequence_gap: bool = False,
    payloads: Mapping[str, bytes | str] | None = None,
) -> IndexDeltaSyncReport:
    """Verify and atomically apply a Depot signed-index *delta* to *index_path*.

    Fail-closed: performs zero disk writes unless every sequence, hash, path,
    and signature check succeeds.
    """
    target_path = Path(index_path)

    # 1. Load and validate existing local index.
    if target_path.exists():
        try:
            raw_local = json.loads(target_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            return _make_failure_report(
                reason_codes=["invalid_index"],
                errors=[f"Failed to read local index {target_path}: {exc}"],
                rejected_ids=[],
                base_sequence=0,
                target_sequence=0,
                index_path=target_path,
            )
        if not isinstance(raw_local, dict):
            return _make_failure_report(
                reason_codes=["invalid_index"],
                errors=[f"Local index must be a JSON object: {target_path}"],
                rejected_ids=[],
                base_sequence=0,
                target_sequence=0,
                index_path=target_path,
            )
        local_index: dict[str, Any] = raw_local
    else:
        local_index = {
            "schema_version": INDEX_SCHEMA_VERSION,
            "sequence": 0,
            "entries": {},
        }

    local_seq = local_index.get("sequence", local_index.get("seq", 0))
    if not _is_non_negative_int(local_seq):
        return _make_failure_report(
            reason_codes=["invalid_index"],
            errors=[f"Invalid local index sequence: {local_seq!r}"],
            rejected_ids=[],
            base_sequence=0,
            target_sequence=0,
            index_path=target_path,
        )

    local_entries = local_index.get("entries", {})
    if not isinstance(local_entries, Mapping):
        return _make_failure_report(
            reason_codes=["invalid_index"],
            errors=["Local index 'entries' field must be a mapping"],
            rejected_ids=[],
            base_sequence=local_seq,
            target_sequence=local_seq,
            index_path=target_path,
        )

    # 2. Validate delta envelope.
    if not isinstance(delta, Mapping):
        return _make_failure_report(
            reason_codes=["invalid_delta"],
            errors=["Delta must be a mapping"],
            rejected_ids=[],
            base_sequence=local_seq,
            target_sequence=local_seq,
            index_path=target_path,
        )

    base_seq = delta.get("base_sequence")
    target_seq = delta.get("target_sequence")
    upserts = delta.get("upserts")
    deletes = delta.get("deletes", ())

    if not _is_non_negative_int(base_seq) or not _is_non_negative_int(target_seq):
        return _make_failure_report(
            reason_codes=["invalid_delta"],
            errors=[
                f"Delta base_sequence/target_sequence must be non-negative ints: base={base_seq!r}, target={target_seq!r}"
            ],
            rejected_ids=[],
            base_sequence=local_seq,
            target_sequence=target_seq if _is_non_negative_int(target_seq) else local_seq,
            index_path=target_path,
        )

    if not isinstance(upserts, Mapping):
        return _make_failure_report(
            reason_codes=["invalid_delta"],
            errors=["Delta 'upserts' field must be a mapping"],
            rejected_ids=[],
            base_sequence=local_seq,
            target_sequence=target_seq,
            index_path=target_path,
        )

    if isinstance(deletes, (str, bytes)) or not isinstance(deletes, Sequence):
        return _make_failure_report(
            reason_codes=["invalid_delta"],
            errors=["Delta 'deletes' field must be a sequence"],
            rejected_ids=[],
            base_sequence=local_seq,
            target_sequence=target_seq,
            index_path=target_path,
        )

    # 3. Sequence continuity checks.
    if target_seq < local_seq or (target_seq == local_seq and (upserts or deletes)):
        return _make_failure_report(
            reason_codes=["stale_sequence"],
            errors=[
                f"Stale delta target_sequence={target_seq} for local sequence={local_seq}"
            ],
            rejected_ids=[],
            base_sequence=local_seq,
            target_sequence=target_seq,
            index_path=target_path,
        )
    if base_seq < local_seq:
        return _make_failure_report(
            reason_codes=["stale_sequence"],
            errors=[f"Stale delta base_sequence={base_seq} for local sequence={local_seq}"],
            rejected_ids=[],
            base_sequence=local_seq,
            target_sequence=target_seq,
            index_path=target_path,
        )
    if base_seq > local_seq and not allow_sequence_gap:
        return _make_failure_report(
            reason_codes=["sequence_gap"],
            errors=[f"Sequence gap: delta base_sequence={base_seq}, local sequence={local_seq}"],
            rejected_ids=[],
            base_sequence=local_seq,
            target_sequence=target_seq,
            index_path=target_path,
        )
    if target_seq > local_seq + 1 and not allow_sequence_gap:
        return _make_failure_report(
            reason_codes=["sequence_gap"],
            errors=[f"Sequence gap: delta target_sequence={target_seq}, local sequence={local_seq}"],
            rejected_ids=[],
            base_sequence=local_seq,
            target_sequence=target_seq,
            index_path=target_path,
        )

    reason_codes: list[str] = []
    errors: list[str] = []
    rejected_ids: list[str] = []

    # 4. Verify delta-level digest if present.
    if "delta_sha256" in delta and delta["delta_sha256"] is not None:
        claimed_delta_sha = _normalize_sha256(delta["delta_sha256"])
        expected_delta_sha = _compute_delta_sha256(base_seq, target_seq, upserts, deletes)
        if claimed_delta_sha is None or not hmac.compare_digest(
            claimed_delta_sha, expected_delta_sha
        ):
            _record_failure(
                reason_codes,
                errors,
                rejected_ids,
                "sha256_mismatch",
                "delta_sha256 verification failed",
            )

    # 5. Verify delta-level signature if present.
    delta_signed_ok = False
    if "signature" in delta and delta["signature"] is not None:
        sig_result = verify_manifest_signature(
            delta,
            secret=signature_secret,
            trusted_keys=trusted_keys,
            public_key=public_key,
            require_signature=True,
            pack_id=SIGNED_INDEX_FILENAME,
        )
        if sig_result.ok:
            delta_signed_ok = True
        else:
            _record_failure(
                reason_codes,
                errors,
                rejected_ids,
                "invalid_signature",
                f"Delta signature verification failed: {sig_result.reason}",
            )

    # 6. Validate every pack_id in deletes.
    validated_deletes: list[str] = []
    for raw_pack_id in deletes:
        try:
            validated_deletes.append(validate_pack_id(raw_pack_id))
        except ValueError as exc:
            _record_failure(
                reason_codes,
                errors,
                rejected_ids,
                "invalid_pack_id",
                f"Invalid delete pack_id: {exc}",
                pack_id=str(raw_pack_id),
            )

    # 7. Validate every pack_id and entry in upserts.
    validated_upserts: dict[str, dict[str, Any]] = {}
    for raw_pack_id, entry in upserts.items():
        try:
            pack_id = validate_pack_id(raw_pack_id)
        except ValueError as exc:
            _record_failure(
                reason_codes,
                errors,
                rejected_ids,
                "invalid_pack_id",
                f"Invalid upsert pack_id: {exc}",
                pack_id=str(raw_pack_id),
            )
            continue

        if not isinstance(entry, Mapping):
            _record_failure(
                reason_codes,
                errors,
                rejected_ids,
                "invalid_entry",
                f"Entry for {pack_id} must be a mapping",
                pack_id=pack_id,
            )
            continue

        entry_ok = True
        norm_sha = _normalize_sha256(entry.get("sha256"))
        if norm_sha is None:
            entry_ok = False
            _record_failure(
                reason_codes,
                errors,
                rejected_ids,
                "invalid_sha256",
                f"Entry for {pack_id} has missing or malformed sha256",
                pack_id=pack_id,
            )

        # Verify external payload bytes if provided.
        if norm_sha is not None and payloads is not None and pack_id in payloads:
            try:
                raw_payload = _to_raw_bytes(payloads[pack_id])
            except TypeError as exc:
                entry_ok = False
                _record_failure(
                    reason_codes,
                    errors,
                    rejected_ids,
                    "sha256_mismatch",
                    f"Unsupported payload for {pack_id}: {exc}",
                    pack_id=pack_id,
                )
            else:
                if not hmac.compare_digest(compute_sha256(raw_payload), norm_sha):
                    entry_ok = False
                    _record_failure(
                        reason_codes,
                        errors,
                        rejected_ids,
                        "sha256_mismatch",
                        f"Payload SHA-256 mismatch for {pack_id}",
                        pack_id=pack_id,
                    )

        # Verify inline payload/content if embedded in the entry.
        if norm_sha is not None:
            for inline_key in ("payload", "content"):
                if inline_key in entry and entry[inline_key] is not None:
                    try:
                        inline_bytes = _to_raw_bytes(entry[inline_key])
                    except TypeError as exc:
                        entry_ok = False
                        _record_failure(
                            reason_codes,
                            errors,
                            rejected_ids,
                            "sha256_mismatch",
                            f"Unsupported inline {inline_key} for {pack_id}: {exc}",
                            pack_id=pack_id,
                        )
                    else:
                        if not hmac.compare_digest(compute_sha256(inline_bytes), norm_sha):
                            entry_ok = False
                            _record_failure(
                                reason_codes,
                                errors,
                                rejected_ids,
                                "sha256_mismatch",
                                f"Inline {inline_key} SHA-256 mismatch for {pack_id}",
                                pack_id=pack_id,
                            )

        # Verify canonical entry_sha256 if present.
        if "entry_sha256" in entry and entry["entry_sha256"] is not None:
            claimed_entry_sha = _normalize_sha256(entry["entry_sha256"])
            entry_for_hash = {k: v for k, v in entry.items() if k != "entry_sha256"}
            expected_entry_sha = hashlib.sha256(
                canonical_manifest_bytes(entry_for_hash)
            ).hexdigest()
            if claimed_entry_sha is None or not hmac.compare_digest(
                claimed_entry_sha, expected_entry_sha
            ):
                entry_ok = False
                _record_failure(
                    reason_codes,
                    errors,
                    rejected_ids,
                    "sha256_mismatch",
                    f"entry_sha256 verification failed for {pack_id}",
                    pack_id=pack_id,
                )

        # Verify entry signature if present or required without a verified delta signature.
        entry_has_sig = "signature" in entry and entry["signature"] is not None
        if entry_has_sig or (require_signed and not delta_signed_ok):
            entry_sig_result = verify_manifest_signature(
                entry,
                secret=signature_secret,
                trusted_keys=trusted_keys,
                public_key=public_key,
                require_signature=True,
                pack_id=pack_id,
            )
            if not entry_sig_result.ok:
                entry_ok = False
                _record_failure(
                    reason_codes,
                    errors,
                    rejected_ids,
                    "invalid_signature",
                    f"Entry signature verification failed for {pack_id}: {entry_sig_result.reason}",
                    pack_id=pack_id,
                )

        if entry_ok:
            validated_upserts[pack_id] = copy.deepcopy(dict(entry))

    # 8. Fail closed: never write on any failure.
    if reason_codes:
        return _make_failure_report(
            reason_codes=reason_codes,
            errors=errors,
            rejected_ids=rejected_ids,
            base_sequence=local_seq,
            target_sequence=target_seq,
            index_path=target_path,
        )

    # 9. Short-circuit when delta is an explicit no-op at the same sequence.
    if not validated_upserts and not validated_deletes and target_seq == local_seq:
        existing_sha = ""
        if target_path.is_file():
            try:
                existing_sha = compute_sha256(target_path)
            except OSError:
                existing_sha = ""
        return IndexDeltaSyncReport(
            ok=True,
            reason="no_changes",
            base_sequence=local_seq,
            target_sequence=target_seq,
            applied_count=0,
            rejected_count=0,
            deleted_count=0,
            skipped_count=0,
            index_path=str(target_path),
            index_sha256=existing_sha,
        )

    # 10. Build complete next index in memory and commit atomically once.
    next_entries: dict[str, Any] = {
        str(k): copy.deepcopy(v) for k, v in local_entries.items()
    }
    for pack_id in validated_deletes:
        next_entries.pop(pack_id, None)
    for pack_id, entry_copy in validated_upserts.items():
        next_entries[pack_id] = entry_copy

    next_index = {
        "schema_version": INDEX_SCHEMA_VERSION,
        "sequence": target_seq,
        "entries": dict(sorted(next_entries.items())),
    }
    atomic_write_json(target_path, next_index)
    serialized = json.dumps(next_index, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    index_sha = compute_sha256(serialized)

    applied_ids = tuple(sorted(validated_upserts))
    return IndexDeltaSyncReport(
        ok=True,
        reason="ok",
        base_sequence=local_seq,
        target_sequence=target_seq,
        applied_count=len(applied_ids),
        rejected_count=0,
        deleted_count=len(validated_deletes),
        applied_pack_ids=applied_ids,
        index_path=str(target_path),
        index_sha256=index_sha,
    )
