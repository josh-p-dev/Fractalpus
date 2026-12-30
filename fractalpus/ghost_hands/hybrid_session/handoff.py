"""Isolated file & clipboard handoff channel for hybrid browser+native sessions."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from fractalpus.ghost_hands.hybrid_session.receipts import HandoffTransferRecord
from fractalpus.ghost_hands.privacy_rail import validate_private_output_dir

__all__ = [
    "ClipboardBackend",
    "HandoffSizeLimitError",
    "HybridHandoffChannel",
    "HybridHandoffError",
    "IntegrityMismatchError",
    "IsolatedClipboardBackend",
    "PathTraversalError",
]

_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")


class HybridHandoffError(ValueError):
    """Base error for hybrid session handoff failures."""


class PathTraversalError(HybridHandoffError):
    """Raised when a handoff filename or path attempts directory traversal or escape."""


class IntegrityMismatchError(HybridHandoffError):
    """Raised when a handoff payload fails SHA-256 integrity verification."""


class HandoffSizeLimitError(HybridHandoffError):
    """Raised when a handoff payload exceeds max_file_bytes."""


@runtime_checkable
class ClipboardBackend(Protocol):
    """Isolated clipboard backend protocol."""

    def get_text(self) -> str: ...

    def set_text(self, text: str) -> None: ...

    def clear(self) -> None: ...


class IsolatedClipboardBackend:
    """In-memory isolated clipboard that never touches the OS clipboard."""

    def __init__(self) -> None:
        self._text: str = ""

    def get_text(self) -> str:
        return self._text

    def set_text(self, text: str) -> None:
        if not isinstance(text, str):
            raise HybridHandoffError(f"clipboard text must be str, got {type(text).__name__}")
        self._text = text

    def clear(self) -> None:
        self._text = ""


class HybridHandoffChannel:
    """Fail-closed isolated file and clipboard handoff channel."""

    def __init__(
        self,
        *,
        session_id: str = "",
        staging_root: str | Path | None = None,
        clipboard: ClipboardBackend | None = None,
        # Reason: OOM safety guard for in-memory SHA-256 handoff staging; Expiry: review when streaming chunked handoff lands
        max_file_bytes: int | None = 64 * 1024 * 1024,
    ) -> None:
        self._session_id = session_id
        self._clipboard: ClipboardBackend = (
            clipboard if clipboard is not None else IsolatedClipboardBackend()
        )
        if max_file_bytes is not None and (type(max_file_bytes) is not int or max_file_bytes < 0):
            raise HybridHandoffError("max_file_bytes must be a non-negative int or None")
        self._max_file_bytes = max_file_bytes

        if staging_root is None:
            self._caller_staging_parent: Path | None = None
            self._staging_root = Path(tempfile.mkdtemp(prefix="fractalpus_hybrid_")).resolve()
        else:
            validated = validate_private_output_dir(staging_root)
            validated.mkdir(parents=True, exist_ok=True)
            parent_resolved = validated.resolve()
            self._caller_staging_parent = parent_resolved
            safe_sid = re.sub(r"[^A-Za-z0-9_.-]+", "_", self._session_id).strip("._-")
            prefix = f"hybrid-{safe_sid}-" if safe_sid else "hybrid-"
            self._staging_root = Path(
                tempfile.mkdtemp(prefix=prefix, dir=str(parent_resolved))
            ).resolve()

        self._browser_downloads = self._staging_root / "browser_downloads"
        self._browser_uploads = self._staging_root / "browser_uploads"
        self._native_staging = self._staging_root / "native_staging"
        for subdir in (self._browser_downloads, self._browser_uploads, self._native_staging):
            subdir.mkdir(parents=True, exist_ok=True)

        self._records: list[HandoffTransferRecord] = []
        self._cleaned_up = False

    @property
    def staging_root(self) -> Path:
        return self._staging_root

    @property
    def records(self) -> tuple[HandoffTransferRecord, ...]:
        return tuple(self._records)

    @property
    def cleaned_up(self) -> bool:
        return self._cleaned_up

    def _sanitize_filename(self, filename: str) -> str:
        if not isinstance(filename, str) or not filename or not filename.strip():
            raise PathTraversalError("filename must be a non-empty string")
        if "\x00" in filename:
            raise PathTraversalError("filename contains NUL byte")
        if filename.startswith(("\\\\", "//")):
            raise PathTraversalError(f"UNC/device prefix rejected in filename: {filename!r}")
        if _DRIVE_PREFIX_RE.match(filename):
            raise PathTraversalError(f"drive prefix rejected in filename: {filename!r}")
        if "/" in filename or "\\" in filename:
            raise PathTraversalError(f"path separators rejected in filename: {filename!r}")
        if filename in (".", "..") or ".." in filename:
            raise PathTraversalError(f"traversal segment rejected in filename: {filename!r}")
        return filename

    def _ensure_within_staging(self, path: Path) -> Path:
        root_resolved = self._staging_root.resolve()
        try:
            resolved = path.resolve()
            resolved.relative_to(root_resolved)
        except Exception as exc:
            raise PathTraversalError(
                f"path {path!r} escapes staging_root {root_resolved!r}"
            ) from exc
        if os.path.islink(path):
            try:
                os.path.realpath(path)
                Path(os.path.realpath(path)).relative_to(root_resolved)
            except Exception as exc:
                raise PathTraversalError(
                    f"symlink {path!r} escapes staging_root {root_resolved!r}"
                ) from exc
        return resolved

    def _check_size(self, raw_bytes: bytes) -> None:
        if self._max_file_bytes is not None and len(raw_bytes) > self._max_file_bytes:
            raise HandoffSizeLimitError(
                f"payload size {len(raw_bytes)} exceeds max_file_bytes={self._max_file_bytes}"
            )

    def _read_payload(self, data_or_path: bytes | str | Path) -> bytes:
        if isinstance(data_or_path, bytes):
            raw = data_or_path
        elif isinstance(data_or_path, str):
            raw = data_or_path.encode("utf-8")
        elif isinstance(data_or_path, Path):
            p = data_or_path
            root_resolved = self._staging_root.resolve()
            # If path is syntactically inside staging_root, verify no symlink escape.
            try:
                Path(os.path.abspath(str(p))).relative_to(root_resolved)
                in_staging = True
            except ValueError:
                in_staging = False
            if in_staging:
                self._ensure_within_staging(p)
            if not p.is_file():
                raise HybridHandoffError(f"source path is not a readable file: {p!r}")
            raw = p.read_bytes()
        else:
            raise HybridHandoffError(
                f"data_or_path must be bytes, str, or Path, got {type(data_or_path).__name__}"
            )
        self._check_size(raw)
        return raw

    @staticmethod
    def _sha256_hex(raw: bytes) -> str:
        return hashlib.sha256(raw).hexdigest()

    def _new_transfer_id(self) -> str:
        prefix = f"{self._session_id}-" if self._session_id else ""
        return f"{prefix}xfer-{uuid.uuid4().hex[:12]}"

    def _find_record(
        self, transfer_id_or_name: str, *, subdir_prefix: str
    ) -> HandoffTransferRecord | None:
        for rec in reversed(self._records):
            if rec.transfer_id == transfer_id_or_name:
                return rec
            if rec.relative_name == f"{subdir_prefix}/{transfer_id_or_name}":
                return rec
        return None

    def stage_browser_download(
        self, filename: str, data_or_path: bytes | str | Path
    ) -> HandoffTransferRecord:
        safe_name = self._sanitize_filename(filename)
        raw = self._read_payload(data_or_path)
        dest = self._browser_downloads / safe_name
        self._ensure_within_staging(dest)
        dest.write_bytes(raw)
        digest = self._sha256_hex(raw)
        record = HandoffTransferRecord(
            transfer_id=self._new_transfer_id(),
            direction="browser_to_native",
            kind="file",
            byte_count=len(raw),
            sha256=digest,
            verified=True,
            relative_name=f"browser_downloads/{safe_name}",
            timestamp=time.time(),
        )
        self._records.append(record)
        return record

    def transfer_to_native(
        self, transfer_id_or_name: str, *, expected_sha256: str | None = None
    ) -> tuple[Path, HandoffTransferRecord]:
        staged = self._find_record(transfer_id_or_name, subdir_prefix="browser_downloads")
        if staged is not None:
            safe_name = self._sanitize_filename(Path(staged.relative_name).name)
        else:
            safe_name = self._sanitize_filename(transfer_id_or_name)

        src = self._browser_downloads / safe_name
        self._ensure_within_staging(src)
        if not src.is_file():
            raise HybridHandoffError(f"staged browser download not found: {src!r}")

        raw = src.read_bytes()
        self._check_size(raw)
        digest = self._sha256_hex(raw)

        if staged is not None and digest != staged.sha256:
            raise IntegrityMismatchError(
                f"SHA-256 mismatch for {safe_name!r}: expected {staged.sha256}, got {digest}"
            )
        if expected_sha256 is not None and digest != expected_sha256:
            raise IntegrityMismatchError(
                f"SHA-256 mismatch for {safe_name!r}: expected {expected_sha256}, got {digest}"
            )

        dest = self._native_staging / safe_name
        self._ensure_within_staging(dest)
        dest.write_bytes(raw)

        written_digest = self._sha256_hex(dest.read_bytes())
        if written_digest != digest:
            raise IntegrityMismatchError(
                f"written SHA-256 mismatch for {dest!r}: expected {digest}, got {written_digest}"
            )

        record = HandoffTransferRecord(
            transfer_id=self._new_transfer_id(),
            direction="browser_to_native",
            kind="file",
            byte_count=len(raw),
            sha256=digest,
            verified=True,
            relative_name=f"native_staging/{safe_name}",
            timestamp=time.time(),
        )
        self._records.append(record)
        return dest, record

    def stage_native_output(
        self, filename: str, data_or_path: bytes | str | Path
    ) -> HandoffTransferRecord:
        safe_name = self._sanitize_filename(filename)
        raw = self._read_payload(data_or_path)
        dest = self._native_staging / safe_name
        self._ensure_within_staging(dest)
        dest.write_bytes(raw)
        digest = self._sha256_hex(raw)
        record = HandoffTransferRecord(
            transfer_id=self._new_transfer_id(),
            direction="native_to_browser",
            kind="file",
            byte_count=len(raw),
            sha256=digest,
            verified=True,
            relative_name=f"native_staging/{safe_name}",
            timestamp=time.time(),
        )
        self._records.append(record)
        return record

    def transfer_to_browser_upload(
        self, transfer_id_or_name: str, *, expected_sha256: str | None = None
    ) -> tuple[Path, HandoffTransferRecord]:
        staged = self._find_record(transfer_id_or_name, subdir_prefix="native_staging")
        if staged is not None:
            safe_name = self._sanitize_filename(Path(staged.relative_name).name)
        else:
            safe_name = self._sanitize_filename(transfer_id_or_name)

        src = self._native_staging / safe_name
        self._ensure_within_staging(src)
        if not src.is_file():
            raise HybridHandoffError(f"staged native output not found: {src!r}")

        raw = src.read_bytes()
        self._check_size(raw)
        digest = self._sha256_hex(raw)

        if staged is not None and digest != staged.sha256:
            raise IntegrityMismatchError(
                f"SHA-256 mismatch for {safe_name!r}: expected {staged.sha256}, got {digest}"
            )
        if expected_sha256 is not None and digest != expected_sha256:
            raise IntegrityMismatchError(
                f"SHA-256 mismatch for {safe_name!r}: expected {expected_sha256}, got {digest}"
            )

        dest = self._browser_uploads / safe_name
        self._ensure_within_staging(dest)
        dest.write_bytes(raw)

        written_digest = self._sha256_hex(dest.read_bytes())
        if written_digest != digest:
            raise IntegrityMismatchError(
                f"written SHA-256 mismatch for {dest!r}: expected {digest}, got {written_digest}"
            )

        record = HandoffTransferRecord(
            transfer_id=self._new_transfer_id(),
            direction="native_to_browser",
            kind="file",
            byte_count=len(raw),
            sha256=digest,
            verified=True,
            relative_name=f"browser_uploads/{safe_name}",
            timestamp=time.time(),
        )
        self._records.append(record)
        return dest, record

    def clipboard_handoff(
        self, text: str, *, from_surface: str = "native", to_surface: str = "browser"
    ) -> HandoffTransferRecord:
        if not isinstance(text, str):
            raise HybridHandoffError(f"clipboard text must be str, got {type(text).__name__}")
        raw = text.encode("utf-8")
        self._check_size(raw)
        self._clipboard.set_text(text)
        digest = self._sha256_hex(raw)
        record = HandoffTransferRecord(
            transfer_id=self._new_transfer_id(),
            direction="clipboard_write",
            kind="clipboard",
            byte_count=len(raw),
            sha256=digest,
            verified=True,
            relative_name=f"clipboard:{from_surface}->{to_surface}",
            timestamp=time.time(),
        )
        self._records.append(record)
        return record

    def clipboard_read(
        self, *, surface: str = "browser", expected_sha256: str | None = None
    ) -> tuple[str, HandoffTransferRecord]:
        text = self._clipboard.get_text()
        raw = text.encode("utf-8")
        self._check_size(raw)
        digest = self._sha256_hex(raw)
        if expected_sha256 is not None and digest != expected_sha256:
            raise IntegrityMismatchError(
                f"clipboard SHA-256 mismatch: expected {expected_sha256}, got {digest}"
            )
        record = HandoffTransferRecord(
            transfer_id=self._new_transfer_id(),
            direction="clipboard_read",
            kind="clipboard",
            byte_count=len(raw),
            sha256=digest,
            verified=True,
            relative_name=f"clipboard:{surface}",
            timestamp=time.time(),
        )
        self._records.append(record)
        return text, record

    def cleanup(self) -> dict[str, Any]:
        errors: list[str] = []
        removed = False
        clipboard_cleared = False
        try:
            self._clipboard.clear()
            clipboard_cleared = True
        except Exception as exc:  # noqa: BLE001
            errors.append(f"clipboard_clear: {exc}")

        if self._staging_root.exists():
            try:
                shutil.rmtree(self._staging_root)
                removed = True
            except OSError as exc:
                errors.append(f"rmtree: {exc}")

        exists_after = self._staging_root.exists()
        clean_teardown = clipboard_cleared and not exists_after and not errors
        self._cleaned_up = clean_teardown
        return {
            "removed": removed,
            "clipboard_cleared": clipboard_cleared,
            "staging_dir_exists_after": exists_after,
            "clean_teardown": clean_teardown,
            "errors": errors,
        }
