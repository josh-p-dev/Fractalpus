"""Immutable release-slot store with canary rollback (stdlib-only, cross-OS)."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fractalpus.upgrade_cells.slot_store_integrity_verifier import (
    MANIFEST_FILENAME,
    REASON_SLOT_CORRUPTED,
    GarbageCollectResult,
    MultiSlotVerificationReport,
    SlotVerificationResult,
    write_slot_manifest,
)
from fractalpus.upgrade_cells.slot_store_integrity_verifier import (
    gc_superseded_slots as _gc_superseded_slots,
)
from fractalpus.upgrade_cells.slot_store_integrity_verifier import (
    quarantine_slot as _quarantine_slot,
)
from fractalpus.upgrade_cells.slot_store_integrity_verifier import (
    verify_all_slots as _verify_all_slots,
)
from fractalpus.upgrade_cells.slot_store_integrity_verifier import (
    verify_slot as _verify_slot,
)

STAGING = "STAGING"
CANARY = "CANARY"
COMMITTED = "COMMITTED"
ROLLED_BACK = "ROLLED_BACK"

_CURRENT_NAME = "current"
_CURRENT_PTR_NAME = "current.ptr"
_PREVIOUS_PTR_NAME = "previous.ptr"


def _validate_version(version: str) -> str:
    """Validate a release version string for safe slot directory naming.

    Rejects empty strings, whitespace, path traversal sequences (``..``, ``/``,
    ``\\``), null bytes, and leading dots.
    """
    if not isinstance(version, str):
        raise TypeError(f"Invalid version: expected str, got {type(version).__name__}")
    if not version:
        raise ValueError("Invalid version: must not be empty")
    if any(ch.isspace() for ch in version):
        raise ValueError(f"Invalid version {version!r}: must not contain whitespace")
    if "\x00" in version:
        raise ValueError(f"Invalid version {version!r}: must not contain null bytes")
    if version.startswith("."):
        raise ValueError(f"Invalid version {version!r}: must not start with '.'")
    if ".." in version or "/" in version or "\\" in version:
        raise ValueError(
            f"Invalid version {version!r}: must not contain path traversal characters"
        )
    return version


def _atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text to ``path`` via temp + fsync + replace."""
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _is_link_or_junction(path: Path) -> bool:
    """Return True if ``path`` is a symlink or a Windows NTFS junction."""
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction):
        try:
            return bool(is_junction())
        except OSError:
            return False
    return False


def _remove_pointer(path: Path) -> None:
    """Remove a symlink, NTFS junction, or regular file at ``path``."""
    if not path.exists() and not _is_link_or_junction(path):
        return
    if _is_link_or_junction(path):
        try:
            os.unlink(path)
            return
        except OSError:
            os.rmdir(path)
            return
    if path.is_file():
        path.unlink(missing_ok=True)


def _record(
    journal: Any,
    from_version: str | None,
    to_version: str | None,
    state: str,
    reason: str = "",
    elapsed_ms: float = 0.0,
) -> None:
    """Record a transition if a duck-typed journal is provided."""
    if journal is None:
        return
    recorder = getattr(journal, "record_transition", None)
    if callable(recorder):
        recorder(from_version, to_version, state, reason=reason, elapsed_ms=elapsed_ms)


class SlotStore:
    """Manages immutable ``<base_dir>/<version>/`` release slots and O(1) rollback."""

    def __init__(self, base_dir: Path | str | None = None) -> None:
        if base_dir is None:
            self.base_dir = Path.home() / ".fractalpus" / "releases"
        else:
            self.base_dir = Path(base_dir)
        self._current_link = self.base_dir / _CURRENT_NAME
        self._current_ptr = self.base_dir / _CURRENT_PTR_NAME
        self._previous_ptr = self.base_dir / _PREVIOUS_PTR_NAME

    def _slot_path(self, version: str) -> Path:
        return self.base_dir / _validate_version(version)

    def _write_pointer_file(self, ptr_path: Path, version: str | None) -> None:
        if version is None:
            ptr_path.unlink(missing_ok=True)
        else:
            _atomic_write_text(ptr_path, version)

    def _read_pointer_file(self, ptr_path: Path) -> str | None:
        if not ptr_path.is_file():
            return None
        try:
            text = ptr_path.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        return text or None

    def _set_current_pointer(self, target_slot: Path, version: str) -> None:
        """Point ``current`` to ``target_slot`` using symlink, junction, or pointer file."""
        self.base_dir.mkdir(parents=True, exist_ok=True)
        _remove_pointer(self._current_link)

        # 1. Try symlink (works on POSIX and on Windows with Developer Mode / admin).
        try:
            os.symlink(target_slot, self._current_link, target_is_directory=True)
            self._write_pointer_file(self._current_ptr, None)
            return
        except (OSError, NotImplementedError):
            pass

        # 2. On Windows, try NTFS junction via in-process _winapi (instant, no admin/cmd.exe).
        if os.name == "nt":
            try:
                import _winapi

                _winapi.CreateJunction(str(target_slot), str(self._current_link))
                self._write_pointer_file(self._current_ptr, None)
                return
            except (ImportError, AttributeError, OSError):
                pass
            try:
                proc = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(self._current_link), str(target_slot)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode == 0 and (
                    self._current_link.exists() or _is_link_or_junction(self._current_link)
                ):
                    self._write_pointer_file(self._current_ptr, None)
                    return
            except OSError:
                pass

        # 3. Atomic pointer file fallback (zero special privileges required).
        self._write_pointer_file(self._current_ptr, version)

    def _clear_current_pointer(self) -> None:
        _remove_pointer(self._current_link)
        self._write_pointer_file(self._current_ptr, None)

    def current_release(self) -> str | None:
        """Return the currently active release version, or None if unset."""
        if _is_link_or_junction(self._current_link):
            try:
                target = Path(os.readlink(self._current_link))
                return target.name or None
            except OSError:
                pass
        return self._read_pointer_file(self._current_ptr)

    def previous_release(self) -> str | None:
        """Return the previous (N-1) release version, or None if unset."""
        return self._read_pointer_file(self._previous_ptr)

    def list_releases(self) -> list[str]:
        """Return sorted list of staged release version names."""
        if not self.base_dir.is_dir():
            return []
        versions: list[str] = []
        for entry in self.base_dir.iterdir():
            name = entry.name
            if name in {_CURRENT_NAME, _CURRENT_PTR_NAME, _PREVIOUS_PTR_NAME}:
                continue
            if name.startswith("."):
                continue
            if entry.is_dir() and not _is_link_or_junction(entry):
                versions.append(name)
        return sorted(versions)

    def stage_release(self, version: str, source_dir: Path | str) -> Path:
        """Copy ``source_dir`` into an immutable slot ``<base_dir>/<version>/``."""
        validated = _validate_version(version)
        src = Path(source_dir)
        if not src.is_dir():
            raise ValueError(f"Source directory does not exist or is not a directory: {src}")

        self.base_dir.mkdir(parents=True, exist_ok=True)
        dest = self.base_dir / validated
        if dest.exists():
            raise ValueError(f"Release slot already staged: {validated}")

        tmp_dir = Path(
            tempfile.mkdtemp(prefix=f".staging-{validated}-", dir=str(self.base_dir))
        )
        try:
            shutil.copytree(src, tmp_dir, dirs_exist_ok=True)
            write_slot_manifest(tmp_dir, version=validated)
            os.replace(tmp_dir, dest)
        except BaseException:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise
        return dest

    def activate_release(
        self,
        version: str,
        canary_check: Callable[[Path], bool] | None = None,
        *,
        journal: Any = None,
        verify_integrity: bool = False,
    ) -> Path:
        """Activate a staged release with optional canary check and automatic rollback."""
        validated = _validate_version(version)
        slot = self.base_dir / validated
        if not slot.is_dir() or _is_link_or_junction(slot):
            raise ValueError(f"Release version is not staged: {validated}")

        start = time.monotonic()
        prior = self.current_release()
        prev = self.previous_release()

        if verify_integrity or (slot / MANIFEST_FILENAME).exists():
            integrity = _verify_slot(slot, version=validated, require_manifest=verify_integrity)
            if not integrity.ok:
                if validated not in {prior, prev}:
                    _quarantine_slot(
                        self.base_dir,
                        validated,
                        reason=REASON_SLOT_CORRUPTED,
                        active_version=prior,
                        rollback_version=prev,
                        detail=integrity.detail,
                    )
                raise RuntimeError(f"{REASON_SLOT_CORRUPTED}: {integrity.detail}")

        _record(journal, prior, validated, STAGING, reason="staging_activation", elapsed_ms=0.0)
        _record(
            journal,
            prior,
            validated,
            CANARY,
            reason="canary_check",
            elapsed_ms=(time.monotonic() - start) * 1000.0,
        )

        if canary_check is not None:
            try:
                ok = bool(canary_check(slot))
            except Exception as exc:
                self._revert_pointer(prior)
                elapsed_ms = (time.monotonic() - start) * 1000.0
                _record(
                    journal,
                    validated,
                    prior,
                    ROLLED_BACK,
                    reason=f"canary_exception: {exc}",
                    elapsed_ms=elapsed_ms,
                )
                raise RuntimeError(
                    f"Canary check raised for release {validated}: {exc}"
                ) from exc

            if not ok:
                self._revert_pointer(prior)
                elapsed_ms = (time.monotonic() - start) * 1000.0
                _record(
                    journal,
                    validated,
                    prior,
                    ROLLED_BACK,
                    reason="canary_failed",
                    elapsed_ms=elapsed_ms,
                )
                raise RuntimeError(f"Canary check failed for release {validated}")

        if prior is not None and prior != validated:
            self._write_pointer_file(self._previous_ptr, prior)
        self._set_current_pointer(slot, validated)

        elapsed_ms = (time.monotonic() - start) * 1000.0
        _record(journal, prior, validated, COMMITTED, reason="activated", elapsed_ms=elapsed_ms)
        return slot

    def _revert_pointer(self, prior: str | None) -> None:
        if self.current_release() == prior:
            return
        if prior is None:
            self._clear_current_pointer()
            return
        prior_slot = self.base_dir / prior
        if prior_slot.is_dir():
            self._set_current_pointer(prior_slot, prior)
        else:
            self._clear_current_pointer()

    def rollback(
        self,
        reason: str = "manual_rollback",
        *,
        journal: Any = None,
    ) -> Path:
        """Roll back ``current`` to the previous (N-1) release in O(1)."""
        start = time.monotonic()
        active = self.current_release()
        prev = self.previous_release()
        if prev is None:
            raise ValueError("No previous release available for rollback")

        prev_slot = self._slot_path(prev)
        if not prev_slot.is_dir() or _is_link_or_junction(prev_slot):
            raise ValueError(f"Previous release slot is missing: {prev}")

        self._set_current_pointer(prev_slot, prev)
        if active is not None and active != prev:
            self._write_pointer_file(self._previous_ptr, active)
        else:
            self._write_pointer_file(self._previous_ptr, None)

        elapsed_ms = (time.monotonic() - start) * 1000.0
        _record(journal, active, prev, ROLLED_BACK, reason=reason, elapsed_ms=elapsed_ms)
        return prev_slot

    def verify_slot(
        self,
        version: str,
        *,
        require_manifest: bool = True,
    ) -> SlotVerificationResult:
        """Verify a single staged release slot against its SHA-384 manifest."""
        validated = _validate_version(version)
        return _verify_slot(
            self.base_dir / validated,
            version=validated,
            require_manifest=require_manifest,
        )

    def verify_all_slots(
        self,
        *,
        quarantine_corrupted: bool = False,
        require_manifest: bool = True,
    ) -> MultiSlotVerificationReport:
        """Verify all release slots under ``base_dir``."""
        return _verify_all_slots(
            self.base_dir,
            active_version=self.current_release(),
            rollback_version=self.previous_release(),
            quarantine_corrupted=quarantine_corrupted,
            require_manifest=require_manifest,
        )

    def quarantine_slot(
        self,
        version: str,
        *,
        reason: str = REASON_SLOT_CORRUPTED,
        detail: str = "",
    ) -> Path | None:
        """Quarantine a non-protected release slot into ``.quarantine/``."""
        return _quarantine_slot(
            self.base_dir,
            version,
            reason=reason,
            active_version=self.current_release(),
            rollback_version=self.previous_release(),
            detail=detail,
        )

    def gc_superseded_slots(
        self,
        *,
        keep_rollback: int = 1,
        dry_run: bool = False,
    ) -> GarbageCollectResult:
        """Prune superseded release slots while protecting active and N-1 rollback."""
        return _gc_superseded_slots(
            self.base_dir,
            active_version=self.current_release(),
            rollback_version=self.previous_release(),
            keep_rollback=keep_rollback,
            dry_run=dry_run,
        )
