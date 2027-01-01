"""Local pinned cache & tamper-detection store for Fractalpus Depot packs.

Pure Python 3.10+ stdlib only (no external packages).

Stores verified Depot pack payloads under ``<root>/packs/<safe_id>/payload.bin``
alongside metadata in ``record.json`` and integrity pins in ``<root>/pins.json``.
Every install verifies the payload *before* writing any file to disk, and every
read-side verification re-hashes the cached bytes against the recorded pin using
:func:`hmac.compare_digest` to detect local tampering.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .depot_registry import DepotRegistry, PackRef
from .depot_verifier import (
    DepotVerificationError,
    VerificationResult,
    compute_sha256,
    verify_manifest_signature_or_raise,
    verify_pack,
    verify_pack_or_raise,
)
from .pack_sync_v21 import (
    DEFAULT_TARGET_SUBDIR,
    MultiRepoSyncReport,
    sync_packs_v21,
)
from .signed_index_delta_sync import (
    INDEX_SCHEMA_VERSION,
    SIGNED_INDEX_FILENAME,
    IndexDeltaSyncReport,
    apply_verified_index_delta,
    compute_index_delta,
)

__all__ = [
    "DepotStore",
    "InstalledPackRecord",
]

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_sha256(value: str) -> str:
    cleaned = str(value or "").strip().lower()
    if cleaned.startswith("sha256:"):
        cleaned = cleaned[len("sha256:") :].strip()
    if not _SHA256_HEX_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid SHA-256 digest (expected 64 hex chars): {value!r}")
    return cleaned


def _safe_pack_dir_name(pack_id: str) -> str:
    cleaned = str(pack_id or "").strip()
    if not cleaned:
        raise ValueError("pack_id must be a non-empty string")
    slug = _SAFE_SLUG_RE.sub("__", cleaned).strip("._-") or "pack"
    if len(slug) > 80:
        slug = slug[:80].rstrip("._-")
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:12]
    return f"{slug}-{digest}"


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, payload: Any) -> None:
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    _atomic_write_bytes(path, text.encode("utf-8"))


@dataclass(frozen=True)
class InstalledPackRecord:
    """Metadata record for a locally installed and pinned Depot pack."""

    pack_id: str
    ref: str
    sha256: str
    payload_path: str
    installed_at: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "ref": self.ref,
            "sha256": self.sha256,
            "payload_path": self.payload_path,
            "installed_at": self.installed_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> InstalledPackRecord:
        raw_meta = data.get("metadata")
        return cls(
            pack_id=str(data["pack_id"]),
            ref=str(data["ref"]),
            sha256=str(data["sha256"]),
            payload_path=str(data["payload_path"]),
            installed_at=str(data["installed_at"]),
            metadata=dict(raw_meta) if isinstance(raw_meta, dict) else {},
        )


class DepotStore:
    """Local pinned cache for verified Fractalpus Depot packs."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root) if root is not None else Path.home() / ".fractalpus" / "depot"
        self.pins_path = self.root / "pins.json"
        self.packs_dir = self.root / "packs"
        self.blobs_dir = self.root / "blobs" / "sha256"
        self.signed_index_path = self.root / SIGNED_INDEX_FILENAME

    def _pack_dir(self, pack_id: str) -> Path:
        return self.packs_dir / _safe_pack_dir_name(pack_id)

    def _load_pins(self) -> dict[str, str]:
        if not self.pins_path.is_file():
            return {}
        raw = json.loads(self.pins_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise TypeError(f"Invalid pins.json structure at {self.pins_path}")
        return {str(k): str(v) for k, v in raw.items()}

    def _save_pins(self, pins: dict[str, str]) -> None:
        _atomic_write_json(self.pins_path, pins)

    def pin(self, pack_id: str, sha256: str) -> None:
        """Record or update the expected SHA-256 pin for *pack_id*."""
        cleaned_id = str(pack_id or "").strip()
        if not cleaned_id:
            raise ValueError("pack_id must be a non-empty string")
        norm_sha = _normalize_sha256(sha256)
        pins = self._load_pins()
        pins[cleaned_id] = norm_sha
        self._save_pins(pins)

    def put_blob(self, data: bytes, expected_sha256: str | None = None) -> str:
        """Store *data* under ``<root>/blobs/sha256/<digest>`` with idempotent deduplication."""
        actual = compute_sha256(data)
        if expected_sha256 is not None:
            norm_expected = _normalize_sha256(expected_sha256)
            if not hmac.compare_digest(actual, norm_expected):
                result = VerificationResult(
                    ok=False,
                    verdict="BLOCK",
                    reason="sha256_mismatch",
                    sha256=actual,
                    expected_sha256=norm_expected,
                    findings=[
                        {
                            "category": "sha256",
                            "rule_id": "DEPOT-BLOB-SHA256-MISMATCH",
                            "severity": "BLOCK",
                            "source": "depot_blob",
                            "line": None,
                            "excerpt": "",
                            "message": "Blob SHA-256 mismatch on put_blob",
                        }
                    ],
                    pack_id="",
                )
                raise DepotVerificationError(
                    f"Blob SHA-256 mismatch on put_blob: expected {norm_expected}, got {actual}",
                    result,
                )

        blob_path = self.blobs_dir / actual
        if blob_path.is_file():
            try:
                existing = blob_path.read_bytes()
                if hmac.compare_digest(compute_sha256(existing), actual):
                    return actual
            except OSError:
                pass
        _atomic_write_bytes(blob_path, data)
        return actual

    def has_blob(self, sha256: str) -> bool:
        """Return ``True`` if a blob with valid digest *sha256* exists on disk."""
        try:
            norm = _normalize_sha256(sha256)
        except ValueError:
            return False
        return (self.blobs_dir / norm).is_file()

    def verify_blob(self, sha256: str) -> VerificationResult:
        """Verify presence and SHA-256 integrity of a stored content-addressed blob."""
        try:
            norm = _normalize_sha256(sha256)
        except ValueError:
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="malformed_sha256",
                sha256="",
                expected_sha256=None,
                findings=[
                    {
                        "category": "sha256",
                        "rule_id": "DEPOT-BLOB-MALFORMED-SHA256",
                        "severity": "BLOCK",
                        "source": "depot_blob",
                        "line": None,
                        "excerpt": "",
                        "message": f"Malformed SHA-256 digest: {sha256!r}",
                    }
                ],
                pack_id="",
            )

        blob_path = self.blobs_dir / norm
        if not blob_path.is_file():
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="missing_blob",
                sha256="",
                expected_sha256=norm,
                findings=[
                    {
                        "category": "sha256",
                        "rule_id": "DEPOT-BLOB-MISSING",
                        "severity": "BLOCK",
                        "source": "depot_blob",
                        "line": None,
                        "excerpt": "",
                        "message": f"Missing blob for SHA-256 {norm}",
                    }
                ],
                pack_id="",
            )

        try:
            data = blob_path.read_bytes()
        except OSError as exc:
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="sha256_mismatch",
                sha256="",
                expected_sha256=norm,
                findings=[
                    {
                        "category": "sha256",
                        "rule_id": "DEPOT-BLOB-READ-ERROR",
                        "severity": "BLOCK",
                        "source": "depot_blob",
                        "line": None,
                        "excerpt": "",
                        "message": f"Unable to read blob {norm}: {exc}",
                    }
                ],
                pack_id="",
            )

        actual = compute_sha256(data)
        if not hmac.compare_digest(actual, norm):
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="sha256_mismatch",
                sha256=actual,
                expected_sha256=norm,
                findings=[
                    {
                        "category": "sha256",
                        "rule_id": "DEPOT-BLOB-SHA256-MISMATCH",
                        "severity": "BLOCK",
                        "source": "depot_blob",
                        "line": None,
                        "excerpt": "",
                        "message": f"Blob SHA-256 mismatch for {norm}",
                    }
                ],
                pack_id="",
            )

        return VerificationResult(
            ok=True,
            verdict="ALLOW",
            reason="ok",
            sha256=actual,
            expected_sha256=norm,
            findings=[],
            pack_id="",
        )

    def get_blob(self, sha256: str) -> bytes:
        """Verify and return the raw bytes for the content-addressed blob *sha256*."""
        res = self.verify_blob(sha256)
        if not res.ok:
            raise DepotVerificationError(
                f"Blob verification failed for {sha256}: {res.reason}",
                res,
            )
        return (self.blobs_dir / res.sha256).read_bytes()

    def get_pin(self, pack_id: str) -> str | None:
        """Return the pinned lowercase SHA-256 digest for *pack_id*, or ``None``."""
        pins = self._load_pins()
        raw = pins.get(pack_id)
        if raw is None:
            return None
        return _normalize_sha256(raw)

    def install(
        self,
        ref_str: str,
        registry: DepotRegistry,
        verifier: Callable[..., VerificationResult] = verify_pack_or_raise,
        *,
        require_signed: bool = False,
        signature_secret: bytes | str | None = None,
        trusted_keys: Mapping[str, bytes | str] | None = None,
        public_key: bytes | str | None = None,
        verify_shell_patterns: bool = True,
    ) -> InstalledPackRecord:
        """Resolve, verify, cache, and pin a Depot pack atomically.

        Verification runs *before* creating or writing any cache files so that
        rejected or tampered packs never pollute the local store.
        """
        parsed_ref = PackRef.parse(ref_str)
        entry = registry.resolve(ref_str)
        payload = registry.load_payload(entry)
        expected_hash = parsed_ref.sha256 or entry.sha256

        # Fail-closed verification of collection manifest signature when declared.
        if registry.manifest.signature is not None:
            verify_manifest_signature_or_raise(
                registry.manifest.to_dict(),
                secret=signature_secret,
                trusted_keys=trusted_keys,
                public_key=public_key,
                require_signature=True,
                pack_id=entry.pack_id,
            )

        sig_requested = bool(
            require_signed
            or entry.signature is not None
            or signature_secret is not None
            or trusted_keys is not None
            or public_key is not None
        )
        verifier_kwargs: dict[str, Any] = {
            "expected_sha256": expected_hash,
            "require_hash": True,
            "pack_id": entry.pack_id,
        }
        if verifier is verify_pack_or_raise or verifier is verify_pack:
            verifier_kwargs["check_shell_patterns"] = verify_shell_patterns
        if sig_requested:
            verifier_kwargs["manifest"] = entry.to_dict()
            verifier_kwargs["signature"] = entry.signature
            verifier_kwargs["signature_alg"] = entry.signature_alg
            verifier_kwargs["signer"] = entry.signer
            verifier_kwargs["signature_secret"] = signature_secret
            verifier_kwargs["trusted_keys"] = trusted_keys
            verifier_kwargs["public_key"] = public_key
            verifier_kwargs["require_signed"] = require_signed

        result = verifier(payload, **verifier_kwargs)
        if not result.ok:
            raise DepotVerificationError(
                f"Verification failed for {entry.pack_id}: {result.reason}",
                result,
            )

        verified_sha = _normalize_sha256(result.sha256)
        pack_dir = self._pack_dir(entry.pack_id)
        payload_path = pack_dir / "payload.bin"
        record_path = pack_dir / "record.json"

        metadata: dict[str, Any] = dict(entry.metadata)
        metadata.setdefault("namespace", entry.namespace)
        metadata.setdefault("name", entry.name)
        metadata.setdefault("version", entry.version)
        metadata.setdefault("inputs", [p.to_dict() for p in entry.inputs])
        metadata.setdefault("outputs", [p.to_dict() for p in entry.outputs])
        if entry.signature is not None or registry.manifest.signature is not None:
            metadata["signed"] = True
            if entry.signature is not None:
                metadata["signature"] = entry.signature
            if entry.signature_alg is not None:
                metadata["signature_alg"] = entry.signature_alg
            if entry.signer is not None:
                metadata["signer"] = entry.signer

        record = InstalledPackRecord(
            pack_id=entry.pack_id,
            ref=f"{entry.pack_id}@sha256:{verified_sha}",
            sha256=verified_sha,
            payload_path=str(payload_path),
            installed_at=_now_iso(),
            metadata=metadata,
        )

        # Write cache files and pin atomically only after verification passes.
        _atomic_write_bytes(payload_path, payload)
        _atomic_write_json(record_path, record.to_dict())

        pins = self._load_pins()
        pins[entry.pack_id] = verified_sha
        self._save_pins(pins)

        return record

    def get_record(self, pack_id: str) -> InstalledPackRecord | None:
        """Load the :class:`InstalledPackRecord` for *pack_id*, or ``None``."""
        record_path = self._pack_dir(pack_id) / "record.json"
        if not record_path.is_file():
            return None
        try:
            data = json.loads(record_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return None
            return InstalledPackRecord.from_dict(data)
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
            return None

    def verify_installed(self, pack_id: str) -> VerificationResult:
        """Verify an installed pack's presence, pin, and cached payload integrity.

        Fail-closed: returns ``ok=False, verdict="BLOCK"`` if the pack is not
        installed, its record/payload/pin is missing, its cached bytes do not
        match the pinned or recorded SHA-256 digest, or OSS-Shield blocks it.
        """
        pack_dir = self._pack_dir(pack_id)
        record_path = pack_dir / "record.json"
        payload_path = pack_dir / "payload.bin"

        try:
            pinned_sha = self.get_pin(pack_id)
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="tampered",
                sha256="",
                expected_sha256=None,
                findings=[{"severity": "BLOCK", "message": f"Failed to read pins.json: {exc}"}],
                pack_id=pack_id,
            )

        record_exists = record_path.is_file()
        payload_exists = payload_path.is_file()

        if not record_exists and not payload_exists and pinned_sha is None:
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="not_installed",
                sha256="",
                expected_sha256=None,
                findings=[{"severity": "BLOCK", "message": f"Pack {pack_id} is not installed"}],
                pack_id=pack_id,
            )

        if not record_exists:
            reason = "tampered" if (payload_exists or pinned_sha is not None) else "not_installed"
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason=reason,
                sha256="",
                expected_sha256=pinned_sha,
                findings=[{"severity": "BLOCK", "message": f"Missing record.json for {pack_id}"}],
                pack_id=pack_id,
            )

        if not payload_exists:
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="tampered",
                sha256="",
                expected_sha256=pinned_sha,
                findings=[{"severity": "BLOCK", "message": f"Missing payload.bin for {pack_id}"}],
                pack_id=pack_id,
            )

        if not pinned_sha:
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="not_installed",
                sha256="",
                expected_sha256=None,
                findings=[{"severity": "BLOCK", "message": f"Missing pin entry for {pack_id}"}],
                pack_id=pack_id,
            )

        try:
            record_data = json.loads(record_path.read_text(encoding="utf-8"))
            record = InstalledPackRecord.from_dict(record_data)
            record_sha = _normalize_sha256(record.sha256)
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="tampered",
                sha256="",
                expected_sha256=pinned_sha,
                findings=[{"severity": "BLOCK", "message": f"Corrupt record.json for {pack_id}: {exc}"}],
                pack_id=pack_id,
            )

        if record.pack_id != pack_id:
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="tampered",
                sha256="",
                expected_sha256=pinned_sha,
                findings=[
                    {
                        "severity": "BLOCK",
                        "message": f"record.json pack_id mismatch for {pack_id}: got {record.pack_id!r}",
                    }
                ],
                pack_id=pack_id,
            )

        if not Path(record.payload_path).resolve().is_relative_to(pack_dir.resolve()):
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="tampered",
                sha256="",
                expected_sha256=pinned_sha,
                findings=[
                    {
                        "severity": "BLOCK",
                        "message": f"record.json payload_path escapes pack directory for {pack_id}",
                    }
                ],
                pack_id=pack_id,
            )

        try:
            payload_bytes = payload_path.read_bytes()
        except OSError as exc:
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="tampered",
                sha256="",
                expected_sha256=pinned_sha,
                findings=[{"severity": "BLOCK", "message": f"Unable to read payload.bin for {pack_id}: {exc}"}],
                pack_id=pack_id,
            )

        actual_sha = compute_sha256(payload_bytes)

        if not hmac.compare_digest(actual_sha, pinned_sha):
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="tampered",
                sha256=actual_sha,
                expected_sha256=pinned_sha,
                findings=[
                    {
                        "severity": "BLOCK",
                        "message": f"Cached payload SHA-256 mismatch against pin for {pack_id}",
                    }
                ],
                pack_id=pack_id,
            )

        if not hmac.compare_digest(actual_sha, record_sha):
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="sha256_mismatch",
                sha256=actual_sha,
                expected_sha256=record_sha,
                findings=[
                    {
                        "severity": "BLOCK",
                        "message": f"Cached payload SHA-256 mismatch against record.json for {pack_id}",
                    }
                ],
                pack_id=pack_id,
            )

        return verify_pack(
            payload_bytes,
            expected_sha256=pinned_sha,
            require_hash=True,
            pack_id=pack_id,
        )

    def list_installed(self) -> list[InstalledPackRecord]:
        """Return all installed pack records sorted by ``pack_id``."""
        if not self.packs_dir.is_dir():
            return []
        records: list[InstalledPackRecord] = []
        for child in sorted(self.packs_dir.iterdir()):
            if not child.is_dir():
                continue
            record_path = child / "record.json"
            if not record_path.is_file():
                continue
            try:
                data = json.loads(record_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    records.append(InstalledPackRecord.from_dict(data))
            except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
                pass
        records.sort(key=lambda r: r.pack_id)
        return records

    def remove(self, pack_id: str) -> bool:
        """Remove cached payload, metadata directory, and pin entry for *pack_id*."""
        removed = False
        pack_dir = self._pack_dir(pack_id)
        if pack_dir.exists():
            shutil.rmtree(pack_dir)
            removed = True

        if self.pins_path.is_file():
            pins = self._load_pins()
            if pack_id in pins:
                del pins[pack_id]
                self._save_pins(pins)
                removed = True

        return removed

    def sync_v21_packs(
        self,
        packs: Sequence[Mapping[str, Any]],
        repos: Sequence[Path | str | Mapping[str, Any]] | Mapping[str, Any] | None = None,
        *,
        hub_state_path: Path | str | None = None,
        target_subdir: str = DEFAULT_TARGET_SUBDIR,
        fail_fast: bool = False,
    ) -> MultiRepoSyncReport:
        """Deterministically delta-sync validated ``smartscript.v2.1`` packs across enrolled repos."""
        return sync_packs_v21(
            packs,
            repos,
            hub_state_path=hub_state_path,
            target_subdir=target_subdir,
            fail_fast=fail_fast,
        )

    def sync_signed_index_delta(
        self,
        remote_index_or_delta: Mapping[str, Any],
        *,
        is_delta: bool = False,
        signature_secret: bytes | str | None = None,
        trusted_keys: Mapping[str, bytes | str] | None = None,
        public_key: bytes | str | None = None,
        require_signed: bool = False,
        allow_sequence_gap: bool = False,
        payloads: Mapping[str, bytes | str] | None = None,
    ) -> IndexDeltaSyncReport:
        """Compute (if needed), verify, and atomically apply a signed-index delta."""
        if is_delta:
            delta = remote_index_or_delta
        else:
            local_index: dict[str, Any] = {
                "schema_version": INDEX_SCHEMA_VERSION,
                "sequence": 0,
                "entries": {},
            }
            if self.signed_index_path.is_file():
                try:
                    parsed = json.loads(self.signed_index_path.read_text(encoding="utf-8"))
                    if isinstance(parsed, dict):
                        local_index = parsed
                except (OSError, json.JSONDecodeError, ValueError):
                    pass
            delta = compute_index_delta(local_index, remote_index_or_delta)
        return apply_verified_index_delta(
            self.signed_index_path,
            delta,
            signature_secret=signature_secret,
            trusted_keys=trusted_keys,
            public_key=public_key,
            require_signed=require_signed,
            allow_sequence_gap=allow_sequence_gap,
            payloads=payloads,
        )
