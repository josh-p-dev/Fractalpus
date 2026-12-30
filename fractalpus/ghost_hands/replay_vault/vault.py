"""Append-only, immutable, encrypted local Replay Vault storage."""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.replay_vault.crypto import (
    VaultKeyManager,
    decrypt_envelope,
    encrypt_envelope,
)
from fractalpus.ghost_hands.replay_vault.errors import (
    VaultImmutabilityError,
    VaultNotFoundError,
    VaultTamperError,
)
from fractalpus.ghost_hands.replay_vault.privacy import (
    default_key_path,
    default_vault_dir,
    validate_vault_path,
)

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_GENESIS_HASH = "0" * 64


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _validate_session_id(session_id: str) -> str:
    if not isinstance(session_id, str) or not _SESSION_ID_RE.match(session_id):
        raise ValueError(
            f"Invalid session_id {session_id!r}: must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,127}}$"
        )
    return session_id


def _summarize_action(action: dict[str, Any]) -> str:
    kind = str(action.get("type") or action.get("action") or action.get("op") or "step")
    target = action.get("target") or action.get("selector") or action.get("url") or ""
    return f"{kind}({target})" if target else kind


def _extract_receipt_status(receipt: dict[str, Any]) -> str:
    if not receipt:
        return "none"
    if "status" in receipt:
        return str(receipt["status"])
    if "ok" in receipt:
        return "ok" if receipt["ok"] else "error"
    return "recorded"


def _compute_frame_hash(payload: dict[str, Any]) -> str:
    hashable = {k: v for k, v in payload.items() if k != "frame_hash"}
    return hashlib.sha256(_canonical_json(hashable)).hexdigest()


@dataclass(frozen=True)
class FrameRecord:
    """Immutable decrypted replay frame."""

    session_id: str
    index: int
    timestamp: str
    action: dict[str, Any]
    receipt: dict[str, Any]
    state: dict[str, Any]
    metadata: dict[str, Any]
    prev_hash: str
    frame_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "index": self.index,
            "timestamp": self.timestamp,
            "action": self.action,
            "receipt": self.receipt,
            "state": self.state,
            "metadata": self.metadata,
            "prev_hash": self.prev_hash,
            "frame_hash": self.frame_hash,
        }


@dataclass(frozen=True)
class FrameSummary:
    """Compact summary of a single replay frame."""

    session_id: str
    index: int
    timestamp: str
    action_summary: str
    receipt_status: str
    frame_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "index": self.index,
            "timestamp": self.timestamp,
            "action_summary": self.action_summary,
            "receipt_status": self.receipt_status,
            "frame_hash": self.frame_hash,
        }


@dataclass(frozen=True)
class SessionInfo:
    """Metadata summary of a recorded replay session."""

    session_id: str
    created_at: str
    frame_count: int
    head_hash: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "created_at": self.created_at,
            "frame_count": self.frame_count,
            "head_hash": self.head_hash,
            "metadata": self.metadata,
        }


@dataclass(frozen=True)
class VerifyResult:
    """Integrity verification result for a replay session."""

    session_id: str
    ok: bool
    frames_checked: int
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "ok": self.ok,
            "frames_checked": self.frames_checked,
            "errors": list(self.errors),
        }


class ReplayVault:
    """Local encrypted, append-only replay vault with fail-closed Git Privacy Rail."""

    def __init__(
        self,
        vault_dir: str | Path | None = None,
        *,
        key_path: str | Path | None = None,
    ) -> None:
        raw_vault = default_vault_dir() if vault_dir is None else Path(vault_dir)
        self.vault_dir = validate_vault_path(raw_vault)
        raw_key = default_key_path(self.vault_dir) if key_path is None else Path(key_path)
        self.key_manager = VaultKeyManager(raw_key)

    @property
    def sessions_dir(self) -> Path:
        return self.vault_dir / "sessions"

    @property
    def branches_dir(self) -> Path:
        return self.vault_dir / "branches"

    def _session_dir(self, session_id: str) -> Path:
        sid = _validate_session_id(session_id)
        return self.sessions_dir / sid

    def _frames_dir(self, session_id: str) -> Path:
        return self._session_dir(session_id) / "frames"

    def _manifest_path(self, session_id: str) -> Path:
        return self._session_dir(session_id) / "manifest.enc"

    def _frame_path(self, session_id: str, index: int) -> Path:
        if index < 0:
            raise VaultNotFoundError(f"Frame index must be non-negative (got {index})")
        return self._frames_dir(session_id) / f"{index:06d}.enc"

    def _ensure_safe_dir(self, directory: Path) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def _master_key(self) -> bytes:
        return self.key_manager.load_or_create_key()

    def create_session(
        self,
        session_id: str | None = None,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        """Create a new encrypted replay session."""
        sid = _validate_session_id(session_id or f"sess-{uuid.uuid4().hex[:12]}")
        manifest_path = self._manifest_path(sid)
        if manifest_path.exists():
            raise VaultImmutabilityError(f"Session already exists: {sid}")

        self._ensure_safe_dir(self._frames_dir(sid))
        manifest = {
            "session_id": sid,
            "created_at": _utc_now_iso(),
            "metadata": dict(metadata or {}),
        }
        aad = f"manifest:{sid}".encode()
        blob = encrypt_envelope(
            _canonical_json(manifest),
            master_key=self._master_key(),
            aad=aad,
            context=f"manifest:{sid}",
        )
        self._write_exclusive(manifest_path, blob)
        return sid

    def _write_exclusive(self, path: Path, data: bytes) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        try:
            fd = os.open(str(path), flags, 0o600)
        except FileExistsError as exc:
            raise VaultImmutabilityError(f"Refusing to overwrite immutable vault file: {path}") from exc
        try:
            os.write(fd, data)
        finally:
            os.close(fd)

    def _read_manifest(self, session_id: str) -> dict[str, Any]:
        sid = _validate_session_id(session_id)
        manifest_path = self._manifest_path(sid)
        if not manifest_path.is_file():
            raise VaultNotFoundError(f"Replay session not found: {sid}")
        blob = manifest_path.read_bytes()
        aad = f"manifest:{sid}".encode()
        plaintext = decrypt_envelope(
            blob,
            master_key=self._master_key(),
            expected_aad=aad,
            context=f"manifest:{sid}",
        )
        try:
            data = json.loads(plaintext.decode("utf-8"))
        except Exception as exc:
            raise VaultTamperError(f"Corrupted manifest JSON for session {sid}: {exc}") from exc
        if not isinstance(data, dict) or data.get("session_id") != sid:
            raise VaultTamperError(f"Manifest session_id mismatch for {sid}")
        return data

    def _existing_frame_paths(self, session_id: str) -> list[Path]:
        fdir = self._frames_dir(session_id)
        if not fdir.is_dir():
            return []
        return sorted(p for p in fdir.iterdir() if p.is_file() and p.suffix == ".enc")

    def append_frame(
        self,
        session_id: str,
        *,
        action: dict[str, Any],
        receipt: dict[str, Any] | None = None,
        state: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        timestamp: str | None = None,
    ) -> FrameRecord:
        """Append an immutable encrypted frame to ``session_id``."""
        sid = _validate_session_id(session_id)
        if not self._manifest_path(sid).is_file():
            self.create_session(sid)

        existing = self._existing_frame_paths(sid)
        next_idx = len(existing)
        prev_hash = _GENESIS_HASH
        if next_idx > 0:
            prev_frame = self.inspect_frame(sid, next_idx - 1)
            prev_hash = prev_frame.frame_hash

        payload: dict[str, Any] = {
            "session_id": sid,
            "index": next_idx,
            "timestamp": timestamp or _utc_now_iso(),
            "action": dict(action),
            "receipt": dict(receipt or {}),
            "state": dict(state or {}),
            "metadata": dict(metadata or {}),
            "prev_hash": prev_hash,
        }
        frame_hash = _compute_frame_hash(payload)
        payload["frame_hash"] = frame_hash

        aad = f"frame:{sid}:{next_idx}:{prev_hash}".encode()
        blob = encrypt_envelope(
            _canonical_json(payload),
            master_key=self._master_key(),
            aad=aad,
            context=f"frame:{sid}",
        )
        self._write_exclusive(self._frame_path(sid, next_idx), blob)
        return FrameRecord(
            session_id=sid,
            index=next_idx,
            timestamp=payload["timestamp"],
            action=payload["action"],
            receipt=payload["receipt"],
            state=payload["state"],
            metadata=payload["metadata"],
            prev_hash=prev_hash,
            frame_hash=frame_hash,
        )

    def inspect_frame(self, session_id: str, idx: int) -> FrameRecord:
        """Decrypt and verify a single frame by index."""
        sid = _validate_session_id(session_id)
        if not self._manifest_path(sid).is_file():
            raise VaultNotFoundError(f"Replay session not found: {sid}")
        fpath = self._frame_path(sid, idx)
        if not fpath.is_file():
            raise VaultNotFoundError(f"Frame {idx} not found in session {sid}")

        blob = fpath.read_bytes()
        # Decrypt first (verifies MAC tag), then verify AAD and internal hash/index bindings.
        plaintext = decrypt_envelope(
            blob,
            master_key=self._master_key(),
            context=f"frame:{sid}",
        )
        try:
            data = json.loads(plaintext.decode("utf-8"))
        except Exception as exc:
            raise VaultTamperError(f"Corrupted frame JSON at {sid}[{idx}]: {exc}") from exc

        if not isinstance(data, dict):
            raise VaultTamperError(f"Frame payload at {sid}[{idx}] is not a JSON object")
        if data.get("session_id") != sid or data.get("index") != idx:
            raise VaultTamperError(f"Frame identity mismatch at {sid}[{idx}]")

        prev_hash = str(data.get("prev_hash", ""))
        expected_aad = f"frame:{sid}:{idx}:{prev_hash}".encode()
        # Re-verify with exact expected AAD to prevent frame-swap attacks.
        decrypt_envelope(
            blob,
            master_key=self._master_key(),
            expected_aad=expected_aad,
            context=f"frame:{sid}",
        )

        expected_hash = _compute_frame_hash(data)
        if data.get("frame_hash") != expected_hash:
            raise VaultTamperError(f"Frame digest mismatch at {sid}[{idx}]")

        return FrameRecord(
            session_id=sid,
            index=idx,
            timestamp=str(data["timestamp"]),
            action=dict(data.get("action") or {}),
            receipt=dict(data.get("receipt") or {}),
            state=dict(data.get("state") or {}),
            metadata=dict(data.get("metadata") or {}),
            prev_hash=prev_hash,
            frame_hash=expected_hash,
        )

    def list_frames(self, session_id: str) -> list[FrameSummary]:
        """Return ordered summaries of all frames in ``session_id``."""
        sid = _validate_session_id(session_id)
        self._read_manifest(sid)
        paths = self._existing_frame_paths(sid)
        summaries: list[FrameSummary] = []
        for idx in range(len(paths)):
            rec = self.inspect_frame(sid, idx)
            summaries.append(
                FrameSummary(
                    session_id=sid,
                    index=rec.index,
                    timestamp=rec.timestamp,
                    action_summary=_summarize_action(rec.action),
                    receipt_status=_extract_receipt_status(rec.receipt),
                    frame_hash=rec.frame_hash,
                )
            )
        return summaries

    def list_sessions(self) -> list[SessionInfo]:
        """List all recorded sessions in deterministic order."""
        if not self.sessions_dir.is_dir():
            return []
        infos: list[SessionInfo] = []
        for child in sorted(self.sessions_dir.iterdir()):
            if not child.is_dir() or not (child / "manifest.enc").is_file():
                continue
            sid = child.name
            manifest = self._read_manifest(sid)
            paths = self._existing_frame_paths(sid)
            head_hash = _GENESIS_HASH
            if paths:
                head_hash = self.inspect_frame(sid, len(paths) - 1).frame_hash
            infos.append(
                SessionInfo(
                    session_id=sid,
                    created_at=str(manifest.get("created_at", "")),
                    frame_count=len(paths),
                    head_hash=head_hash,
                    metadata=dict(manifest.get("metadata") or {}),
                )
            )
        return infos

    def verify_session(self, session_id: str, *, raise_on_error: bool = False) -> VerifyResult:
        """Verify manifest, AEAD tags, AAD bindings, and hash chain for ``session_id``."""
        sid = _validate_session_id(session_id)
        errors: list[str] = []
        checked = 0
        try:
            self._read_manifest(sid)
        except Exception as exc:
            if raise_on_error:
                raise
            return VerifyResult(session_id=sid, ok=False, frames_checked=0, errors=(str(exc),))

        paths = self._existing_frame_paths(sid)
        prev_hash = _GENESIS_HASH
        for idx in range(len(paths)):
            try:
                rec = self.inspect_frame(sid, idx)
                if rec.prev_hash != prev_hash:
                    msg = f"Hash chain break at frame {idx}: expected prev_hash={prev_hash}, got {rec.prev_hash}"
                    if raise_on_error:
                        raise VaultTamperError(msg)
                    errors.append(msg)
                prev_hash = rec.frame_hash
                checked += 1
            except Exception as exc:
                if raise_on_error:
                    raise
                errors.append(f"frame {idx}: {exc}")
        return VerifyResult(
            session_id=sid,
            ok=len(errors) == 0,
            frames_checked=checked,
            errors=tuple(errors),
        )

    def verify_all(self, *, raise_on_error: bool = False) -> list[VerifyResult]:
        """Verify every session in the vault."""
        if not self.sessions_dir.is_dir():
            return []
        results: list[VerifyResult] = []
        for child in sorted(self.sessions_dir.iterdir()):
            if child.is_dir() and (child / "manifest.enc").is_file():
                results.append(self.verify_session(child.name, raise_on_error=raise_on_error))
        return results

    def write_branch_receipt(self, branch_id: str, payload: dict[str, Any]) -> Path:
        """Persist an encrypted branch receipt under ``branches/`` without touching ``sessions/``."""
        bid = _validate_session_id(branch_id)
        bdir = self._ensure_safe_dir(self.branches_dir)
        bpath = bdir / f"{bid}.enc"
        aad = f"branch:{bid}".encode()
        blob = encrypt_envelope(
            _canonical_json(payload),
            master_key=self._master_key(),
            aad=aad,
            context=f"branch:{bid}",
        )
        self._write_exclusive(bpath, blob)
        return bpath


__all__ = [
    "FrameRecord",
    "FrameSummary",
    "ReplayVault",
    "SessionInfo",
    "VerifyResult",
]
