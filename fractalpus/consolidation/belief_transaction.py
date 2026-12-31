"""Transactional SHA-256 Snapshot, Surface Propagator & Atomic Rollback (#4068).

Captures a byte-exact pre-transaction ``SnapshotManifest`` (raw bytes + SHA-256
digest + existence flag) for all target surface files before applying surface
propagators (``hooks``/``guards``, ``tablets``/``cartridges``, ``skills``/``pcp``).
Any propagator exception or post-write SHA-256 verification failure triggers an
immediate 100% atomic rollback restoring every touched file byte-for-byte.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.consolidation.supersession_graph import format_utc_iso

SCHEMA_VERSION = "BeliefTransactionReceiptV1"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


@dataclass(frozen=True)
class FileSnapshot:
    """Exact pre-transaction byte snapshot of a single target file."""

    file_path: str
    existed: bool
    sha256: str
    raw_bytes: bytes = b""

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_path": self.file_path,
            "existed": self.existed,
            "sha256": self.sha256,
            "byte_length": len(self.raw_bytes),
        }


@dataclass(frozen=True)
class SnapshotManifest:
    """Complete pre-transaction snapshot across all target surface files."""

    transaction_id: str
    captured_at_utc: str
    entries: dict[str, FileSnapshot]
    manifest_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "transaction_id": self.transaction_id,
            "captured_at_utc": self.captured_at_utc,
            "entries": {k: v.to_dict() for k, v in sorted(self.entries.items())},
            "manifest_sha256": self.manifest_sha256,
        }


@dataclass(frozen=True)
class PropagationOp:
    """Single surface propagation operation inside a belief transaction."""

    surface_type: str
    file_path: str
    claim_id: str
    statement: str
    old_text: str | None = None
    new_text: str | None = None
    propagator: Callable[[Path, PropagationOp], bytes] | None = None


@dataclass(frozen=True)
class SurfacePropagationResult:
    """Per-file propagation outcome with pre/post SHA-256 digests."""

    surface_type: str
    file_path: str
    existed_before: bool
    pre_sha256: str
    post_sha256: str
    applied: bool
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "surface_type": self.surface_type,
            "file_path": self.file_path,
            "existed_before": self.existed_before,
            "pre_sha256": self.pre_sha256,
            "post_sha256": self.post_sha256,
            "applied": self.applied,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class TransactionReceipt:
    """Structured receipt for a committed or atomically rolled-back transaction."""

    transaction_id: str
    committed: bool
    rolled_back: bool
    verified_pre_sha256: dict[str, str]
    verified_post_sha256: dict[str, str]
    surface_results: tuple[SurfacePropagationResult, ...] = ()
    failed_surface: str | None = None
    error: str | None = None
    receipt_hash: str = ""
    timestamp_utc: str = ""
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "transaction_id": self.transaction_id,
            "committed": self.committed,
            "rolled_back": self.rolled_back,
            "verified_pre_sha256": dict(self.verified_pre_sha256),
            "verified_post_sha256": dict(self.verified_post_sha256),
            "surface_results": [r.to_dict() for r in self.surface_results],
            "failed_surface": self.failed_surface,
            "error": self.error,
            "receipt_hash": self.receipt_hash,
            "timestamp_utc": self.timestamp_utc,
        }


def _default_surface_propagator(path: Path, op: PropagationOp) -> bytes:
    """Apply a deterministic text replacement or surface-aware belief overlay."""
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    if op.old_text is not None and op.new_text is not None:
        if op.old_text not in existing:
            raise ValueError(f"Expected target text not found in {path}")
        updated = existing.replace(op.old_text, op.new_text, 1)
    elif op.new_text is not None:
        updated = op.new_text
    else:
        surface = op.surface_type.lower()
        if surface in {"hooks", "guards"}:
            overlay = f"# [{op.claim_id}] {op.statement}\n"
        elif surface in {"tablets", "cartridges"}:
            overlay = f"- [{op.claim_id}] {op.statement}\n"
        else:
            overlay = f"<!-- {op.claim_id} --> {op.statement}\n"
        sep = "" if (not existing or existing.endswith("\n")) else "\n"
        updated = existing + sep + overlay

    new_bytes = updated.encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(new_bytes)
    return new_bytes


class BeliefTransactionCoordinator:
    """Coordinates transactional multi-surface belief propagation with atomic rollback."""

    def __init__(
        self,
        *,
        custom_propagators: Mapping[str, Callable[[Path, PropagationOp], bytes]] | None = None,
    ) -> None:
        self._propagators: dict[str, Callable[[Path, PropagationOp], bytes]] = (
            dict(custom_propagators) if custom_propagators is not None else {}
        )

    def capture_snapshot(self, target_paths: Sequence[str | Path], *, transaction_id: str | None = None) -> SnapshotManifest:
        tx_id = transaction_id or f"btx-{uuid.uuid4().hex[:16]}"
        captured_at = format_utc_iso(datetime.now(timezone.utc))
        entries: dict[str, FileSnapshot] = {}
        for raw_path in target_paths:
            if not str(raw_path).strip():
                raise ValueError("Target file_path must be a non-empty path")
            path = Path(raw_path).resolve()
            if path.exists() and path.is_dir():
                raise ValueError(f"Target file_path must be a file, not a directory: {path}")
            key = str(path)
            if key in entries:
                continue
            if path.exists():
                raw_bytes = path.read_bytes()
                entries[key] = FileSnapshot(
                    file_path=key,
                    existed=True,
                    sha256=sha256_bytes(raw_bytes),
                    raw_bytes=raw_bytes,
                )
            else:
                entries[key] = FileSnapshot(
                    file_path=key,
                    existed=False,
                    sha256="",
                    raw_bytes=b"",
                )
        digest_seed = {k: (v.existed, v.sha256) for k, v in sorted(entries.items())}
        manifest_sha = sha256_bytes(json.dumps(digest_seed, sort_keys=True, separators=(",", ":")).encode("utf-8"))
        return SnapshotManifest(
            transaction_id=tx_id,
            captured_at_utc=captured_at,
            entries=entries,
            manifest_sha256=manifest_sha,
        )

    def _rollback(self, manifest: SnapshotManifest) -> dict[str, str]:
        """Restore every snapshotted file byte-for-byte and remove newly created files."""
        post_digests: dict[str, str] = {}
        for key, snap in sorted(manifest.entries.items()):
            path = Path(snap.file_path)
            if snap.existed:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(snap.raw_bytes)
                restored_sha = sha256_file(path)
                if restored_sha != snap.sha256:
                    raise RuntimeError(
                        f"Atomic rollback verification failed for {path}: expected {snap.sha256}, got {restored_sha}"
                    )
                post_digests[key] = restored_sha
            else:
                if path.exists():
                    path.unlink()
                post_digests[key] = ""
        return post_digests

    def execute(
        self,
        operations: Sequence[PropagationOp],
        *,
        dry_run: bool = False,
    ) -> TransactionReceipt:
        manifest = self.capture_snapshot([op.file_path for op in operations])
        pre_digests = {k: v.sha256 for k, v in sorted(manifest.entries.items())}
        now_utc = format_utc_iso(datetime.now(timezone.utc))

        if dry_run:
            receipt_seed = {
                "transaction_id": manifest.transaction_id,
                "committed": False,
                "rolled_back": False,
                "pre": pre_digests,
            }
            return TransactionReceipt(
                transaction_id=manifest.transaction_id,
                committed=False,
                rolled_back=False,
                verified_pre_sha256=pre_digests,
                verified_post_sha256=dict(pre_digests),
                surface_results=(),
                failed_surface=None,
                error=None,
                receipt_hash=sha256_bytes(json.dumps(receipt_seed, sort_keys=True).encode("utf-8")),
                timestamp_utc=now_utc,
            )

        results: list[SurfacePropagationResult] = []
        failed_surface: str | None = None
        error_msg: str | None = None

        try:
            for op in operations:
                path = Path(op.file_path).resolve()
                key = str(path)
                snap = manifest.entries[key]
                fn = op.propagator or self._propagators.get(op.surface_type) or _default_surface_propagator
                expected_bytes = fn(path, op)
                if not path.exists():
                    raise RuntimeError(f"Propagator for {op.surface_type} did not produce file {path}")
                actual_sha = sha256_file(path)
                expected_sha = sha256_bytes(expected_bytes)
                if actual_sha != expected_sha:
                    raise RuntimeError(
                        f"Post-write SHA-256 mismatch for {path}: expected {expected_sha}, got {actual_sha}"
                    )
                results.append(
                    SurfacePropagationResult(
                        surface_type=op.surface_type,
                        file_path=key,
                        existed_before=snap.existed,
                        pre_sha256=snap.sha256,
                        post_sha256=actual_sha,
                        applied=True,
                        detail=f"propagated {op.claim_id}",
                    )
                )
        except Exception as exc:  # noqa: BLE001 - any propagator fault must trigger atomic rollback
            failed_surface = op.surface_type if "op" in locals() else "unknown"
            error_msg = f"{type(exc).__name__}: {exc}"
            restored_digests = self._rollback(manifest)
            receipt_seed = {
                "transaction_id": manifest.transaction_id,
                "committed": False,
                "rolled_back": True,
                "pre": pre_digests,
                "post": restored_digests,
                "error": error_msg,
            }
            return TransactionReceipt(
                transaction_id=manifest.transaction_id,
                committed=False,
                rolled_back=True,
                verified_pre_sha256=pre_digests,
                verified_post_sha256=restored_digests,
                surface_results=tuple(results),
                failed_surface=failed_surface,
                error=error_msg,
                receipt_hash=sha256_bytes(json.dumps(receipt_seed, sort_keys=True).encode("utf-8")),
                timestamp_utc=now_utc,
            )

        post_digests = {
            k: (sha256_file(Path(k)) if Path(k).exists() else "")
            for k in sorted(manifest.entries)
        }
        receipt_seed = {
            "transaction_id": manifest.transaction_id,
            "committed": True,
            "rolled_back": False,
            "pre": pre_digests,
            "post": post_digests,
        }
        return TransactionReceipt(
            transaction_id=manifest.transaction_id,
            committed=True,
            rolled_back=False,
            verified_pre_sha256=pre_digests,
            verified_post_sha256=post_digests,
            surface_results=tuple(results),
            failed_surface=None,
            error=None,
            receipt_hash=sha256_bytes(json.dumps(receipt_seed, sort_keys=True).encode("utf-8")),
            timestamp_utc=now_utc,
        )
