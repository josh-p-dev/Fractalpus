"""Zero-trust air-gap release bundle replay & verification harness (FH-2 #8947).

Pure Python 3.10+ stdlib only (zero third-party runtime dependencies).
Supports:
- Fail-closed manifest verification (`bundle_id`, `root_sha384`, `pqc_envelope`, `files`)
- Strict PQC envelope policy (`ML-DSA-87`, `ML-DSA-65`, `SLH-DSA*` with `SHA-384`)
- Strict path-traversal and symlink-escape rejection
- Isolated staging verification with constant-time SHA-384 digest checks
- Atomic promotion into `dest_dir` with rollback on failure
- Atomic UTF-8 (no BOM) replay receipt persistence via ``fractalpus.fs_atomic``
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from fractalpus.enterprise_cells.airgap_mirror_failover import (
    AirgapIntegrityError,
    compute_sha384_hex,
)
from fractalpus.enterprise_cells.mirror_receipt_reconciler import (
    MirrorReconciliationReport,
    WorkspaceMirrorReceipt,
    reconcile_airgap_mirror_receipts,
)
from fractalpus.fs_atomic import atomic_replace_with_retry, atomic_write_json

__all__ = [
    "APPROVED_PQC_ALGORITHMS",
    "AirgapReplayError",
    "AirgapReplayResult",
    "MirrorReconciliationReport",
    "WorkspaceMirrorReceipt",
    "compute_bundle_root_sha384",
    "reconcile_workspace_replay_results",
    "replay_airgap_release_bundle",
]

_SHA384_HEX_RE = re.compile(r"^[0-9a-f]{96}$")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")

APPROVED_PQC_ALGORITHMS: frozenset[str] = frozenset(
    {
        "ML-DSA-87",
        "ML-DSA-65",
        "SLH-DSA",
        "SLH-DSA-SHA2-256f",
        "SLH-DSA-SHAKE-256f",
    }
)
_APPROVED_PQC_PREFIXES: tuple[str, ...] = ("ML-DSA-87", "SLH-DSA")


class AirgapReplayError(AirgapIntegrityError):
    """Raised fail-closed when an air-gap release bundle fails verification or replay."""


@dataclass(frozen=True)
class AirgapReplayResult:
    """Result returned by :func:`replay_airgap_release_bundle`."""

    verified: bool
    bundle_id: str
    root_sha384: str
    file_count: int
    dest_dir: Path
    pqc_algorithm: str
    receipt_path: Path | None
    replayed_at_utc: str


def _normalize_sha384(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AirgapReplayError(f"Missing or invalid {field_name}; expected 96 hex SHA-384 digest.")
    raw = value.strip().lower()
    if raw.startswith("sha384:"):
        raw = raw.split(":", 1)[1].strip()
    if not _SHA384_HEX_RE.fullmatch(raw):
        raise AirgapReplayError(
            f"Invalid {field_name} {value!r}; expected 96 lowercase hex chars."
        )
    return raw


def _validate_rel_posix_path(raw_path: Any, *, field_name: str = "file path") -> str:
    if not isinstance(raw_path, str) or not raw_path:
        raise AirgapReplayError(f"Invalid empty {field_name}.")
    if "\x00" in raw_path:
        raise AirgapReplayError(f"Invalid {field_name} containing NUL byte.")
    if raw_path.startswith(("/", "\\")):
        raise AirgapReplayError(f"Path traversal rejected (absolute path): {raw_path!r}.")
    if _WIN_DRIVE_RE.match(raw_path):
        raise AirgapReplayError(f"Path traversal rejected (drive prefix): {raw_path!r}.")

    normalized = raw_path.replace("\\", "/")
    parts = normalized.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise AirgapReplayError(f"Path traversal rejected (disallowed segment): {raw_path!r}.")

    posix_rel = PurePosixPath(*parts).as_posix()
    if posix_rel.startswith("/") or ".." in PurePosixPath(posix_rel).parts:
        raise AirgapReplayError(f"Path traversal rejected: {raw_path!r}.")
    return posix_rel


def _validate_pqc_envelope(envelope: Any) -> tuple[str, str]:
    if not isinstance(envelope, Mapping):
        raise AirgapReplayError("Manifest missing valid pqc_envelope mapping.")

    raw_alg = envelope.get("algorithm")
    if not isinstance(raw_alg, str) or not raw_alg.strip():
        raise AirgapReplayError("pqc_envelope missing non-empty algorithm.")
    alg = raw_alg.strip()
    if alg not in APPROVED_PQC_ALGORITHMS and not alg.startswith(_APPROVED_PQC_PREFIXES):
        raise AirgapReplayError(
            f"Unapproved PQC signature algorithm {alg!r}; refusing non-PQC or legacy algorithm."
        )

    raw_hash = envelope.get("hash_algorithm")
    if not isinstance(raw_hash, str) or raw_hash.strip().upper() != "SHA-384":
        raise AirgapReplayError(
            f"Invalid pqc_envelope hash_algorithm {raw_hash!r}; expected 'SHA-384'."
        )

    signature = envelope.get("signature")
    if not isinstance(signature, str) or not signature.strip():
        raise AirgapReplayError("pqc_envelope missing non-empty signature.")

    if "key_id" in envelope and envelope["key_id"] is not None:
        key_id = envelope["key_id"]
        if not isinstance(key_id, str) or not key_id.strip():
            raise AirgapReplayError("pqc_envelope key_id must be a non-empty string if provided.")

    return alg, "SHA-384"


def compute_bundle_root_sha384(file_digests: Mapping[str, str]) -> str:
    """Compute canonical root SHA-384 over sorted ``<rel_posix>:<sha384>\\n`` entries."""
    if not isinstance(file_digests, Mapping) or not file_digests:
        raise AirgapReplayError("Cannot compute bundle root SHA-384 for empty file map.")
    lines: list[str] = []
    for raw_path, raw_digest in sorted(file_digests.items(), key=lambda item: str(item[0])):
        rel_posix = _validate_rel_posix_path(raw_path, field_name="file path")
        digest = _normalize_sha384(raw_digest, field_name=f"sha384 for {rel_posix!r}")
        lines.append(f"{rel_posix}:{digest}\n")
    return hashlib.sha384("".join(lines).encode("utf-8")).hexdigest()


def _resolve_contained_source_file(bundle_root: Path, rel_posix: str) -> Path:
    parts = PurePosixPath(rel_posix).parts
    cursor = bundle_root
    for part in parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise AirgapReplayError(f"Symlink rejected in air-gap bundle: {rel_posix!r}.")

    try:
        resolved = cursor.resolve(strict=True)
    except OSError as exc:
        raise AirgapReplayError(
            f"Bundle artifact missing or unreadable: {rel_posix!r}."
        ) from exc

    try:
        resolved.relative_to(bundle_root)
    except ValueError as exc:
        raise AirgapReplayError(
            f"Bundle artifact escapes bundle root: {rel_posix!r}."
        ) from exc

    if not resolved.is_file():
        raise AirgapReplayError(f"Bundle artifact is not a regular file: {rel_posix!r}.")
    return resolved


def _load_manifest(bundle_root: Path, manifest_name: str) -> Mapping[str, Any]:
    rel_manifest = _validate_rel_posix_path(manifest_name, field_name="manifest_name")
    manifest_path = _resolve_contained_source_file(bundle_root, rel_manifest)
    try:
        raw_text = manifest_path.read_text(encoding="utf-8")
        doc = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AirgapReplayError(f"Malformed air-gap manifest {rel_manifest!r}: {exc}") from exc
    if not isinstance(doc, Mapping):
        raise AirgapReplayError("Air-gap manifest root must be a JSON object.")
    return doc


def _promote_staging_dir(staging_dir: Path, dest_dir: Path) -> None:
    if not dest_dir.exists():
        atomic_replace_with_retry(staging_dir, dest_dir)
        return

    backup_dir = dest_dir.parent / f".{dest_dir.name}.backup.{os.getpid()}.{secrets.token_hex(6)}"
    atomic_replace_with_retry(dest_dir, backup_dir)
    try:
        atomic_replace_with_retry(staging_dir, dest_dir)
    except Exception:
        try:
            atomic_replace_with_retry(backup_dir, dest_dir)
        except OSError:
            pass
        raise
    shutil.rmtree(backup_dir, ignore_errors=True)


def replay_airgap_release_bundle(
    bundle_dir: Path | str,
    dest_dir: Path | str,
    *,
    receipt_path: Path | str | None = None,
    manifest_name: str = "manifest.json",
) -> AirgapReplayResult:
    """Verify and atomically replay an air-gapped release bundle into *dest_dir*.

    Fail-closed: raises :class:`AirgapReplayError` (subclass of
    :class:`AirgapIntegrityError`) on any manifest, PQC envelope, path traversal,
    symlink, file SHA-384, or root SHA-384 error, leaving *dest_dir* untouched.
    """
    bundle_root_raw = Path(bundle_dir)
    if bundle_root_raw.is_symlink():
        raise AirgapReplayError(f"Bundle root must not be a symlink: {bundle_root_raw}")
    try:
        bundle_root = bundle_root_raw.resolve(strict=True)
    except OSError as exc:
        raise AirgapReplayError(f"Bundle directory does not exist: {bundle_root_raw}") from exc
    if not bundle_root.is_dir():
        raise AirgapReplayError(f"Bundle path is not a directory: {bundle_root_raw}")

    manifest = _load_manifest(bundle_root, manifest_name)

    bundle_id = manifest.get("bundle_id")
    if not isinstance(bundle_id, str) or not bundle_id.strip():
        raise AirgapReplayError("Manifest missing non-empty bundle_id.")
    bundle_id = bundle_id.strip()

    expected_root_sha384 = _normalize_sha384(
        manifest.get("root_sha384"), field_name="root_sha384"
    )
    pqc_algorithm, _hash_alg = _validate_pqc_envelope(manifest.get("pqc_envelope"))

    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        raise AirgapReplayError("Manifest files must be a non-empty list.")

    entries: list[tuple[str, str, Path]] = []
    seen_paths: set[str] = set()
    for idx, entry in enumerate(files):
        if not isinstance(entry, Mapping):
            raise AirgapReplayError(f"Manifest files[{idx}] must be an object.")
        rel_posix = _validate_rel_posix_path(entry.get("path"), field_name=f"files[{idx}].path")
        if rel_posix in seen_paths:
            raise AirgapReplayError(f"Duplicate path in manifest files: {rel_posix!r}.")
        seen_paths.add(rel_posix)
        expected_digest = _normalize_sha384(
            entry.get("sha384"), field_name=f"files[{idx}].sha384"
        )
        src_path = _resolve_contained_source_file(bundle_root, rel_posix)
        entries.append((rel_posix, expected_digest, src_path))

    dest_path = Path(dest_dir)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    staging_dir = Path(
        tempfile.mkdtemp(prefix=f".{dest_path.name}.stage.", dir=str(dest_path.parent))
    )
    promoted = False
    try:
        actual_digests: dict[str, str] = {}
        for rel_posix, expected_digest, src_path in entries:
            staged_file = staging_dir.joinpath(*PurePosixPath(rel_posix).parts)
            staged_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src_path, staged_file)
            actual_digest = compute_sha384_hex(staged_file.read_bytes())
            if not hmac.compare_digest(actual_digest, expected_digest):
                raise AirgapReplayError(
                    f"SHA-384 mismatch for {rel_posix!r}: "
                    f"expected {expected_digest}, got {actual_digest}."
                )
            actual_digests[rel_posix] = actual_digest

        actual_root_sha384 = compute_bundle_root_sha384(actual_digests)
        if not hmac.compare_digest(actual_root_sha384, expected_root_sha384):
            raise AirgapReplayError(
                f"Bundle root_sha384 mismatch: "
                f"expected {expected_root_sha384}, got {actual_root_sha384}."
            )

        _promote_staging_dir(staging_dir, dest_path)
        promoted = True
    finally:
        if not promoted and staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)

    replayed_at_utc = datetime.now(timezone.utc).isoformat()
    receipt_out: Path | None = Path(receipt_path) if receipt_path is not None else None
    if receipt_out is not None:
        receipt_payload = {
            "schema_version": "1.0",
            "verified": True,
            "bundle_id": bundle_id,
            "root_sha384": actual_root_sha384,
            "file_count": len(entries),
            "dest_dir": str(dest_path),
            "pqc_algorithm": pqc_algorithm,
            "hash_algorithm": "SHA-384",
            "replayed_at_utc": replayed_at_utc,
        }
        atomic_write_json(receipt_out, receipt_payload)

    return AirgapReplayResult(
        verified=True,
        bundle_id=bundle_id,
        root_sha384=actual_root_sha384,
        file_count=len(entries),
        dest_dir=dest_path,
        pqc_algorithm=pqc_algorithm,
        receipt_path=receipt_out,
        replayed_at_utc=replayed_at_utc,
    )


def reconcile_workspace_replay_results(
    replay_results_by_workspace: Mapping[str, AirgapReplayResult],
    *,
    sync_epochs: Mapping[str, int] | None = None,
    expected_workspaces: Sequence[str] = (),
    expected_root_sha384: str | None = None,
    expected_epoch: int | None = None,
    report_path: Path | str | None = None,
) -> MirrorReconciliationReport:
    """Reconcile multiple workspaces' :class:`AirgapReplayResult` values via SHA-384 receipts."""
    epoch_map = sync_epochs or {}
    receipts: list[WorkspaceMirrorReceipt] = []
    for workspace_id, result in replay_results_by_workspace.items():
        epoch = epoch_map.get(workspace_id, 0)
        receipts.append(
            WorkspaceMirrorReceipt.from_replay_result(
                workspace_id=workspace_id,
                result=result,
                sync_epoch=epoch,
            )
        )
    return reconcile_airgap_mirror_receipts(
        receipts,
        expected_workspaces=expected_workspaces,
        expected_root_sha384=expected_root_sha384,
        expected_epoch=expected_epoch,
        report_path=report_path,
    )
