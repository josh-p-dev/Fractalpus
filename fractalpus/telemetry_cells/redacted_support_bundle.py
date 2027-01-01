"""Pure-stdlib fail-closed redacted support bundle builder and SHA-384 manifest verifier.

Redacts secrets, machine-local profile paths, and email addresses from support
bundle entries and metadata before writing anything to disk. Re-scans all final
outputs fail-closed, writes entries and ``manifest.sha384.json`` atomically with
no UTF-8 BOM, and optionally emits an atomic ZIP archive.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import threading
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from fractalpus.fs_atomic import (
    atomic_replace_with_retry,
    atomic_write_bytes,
    atomic_write_json,
)
from fractalpus.security.egress_redactor import (
    EgressRedactionHit,
    EgressRedactionResult,
    redact_egress_text,
    verify_egress_clean,
)

MANIFEST_FILENAME = "manifest.sha384.json"
_UTF8_BOM = b"\xef\xbb\xbf"
_EMAIL_PLACEHOLDER = "[REDACTED_EMAIL]"
_EMAIL_PATTERN = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_DRIVE_PREFIX_PATTERN = re.compile(r"^[A-Za-z]:")
_SHA384_HEX_LEN = 96


class SupportBundleLeakError(RuntimeError):
    """Raised fail-closed when a support bundle fails redaction or input checks.

    Exception messages intentionally report only rule/category IDs and safe
    context labels, never raw secret, email, or host-path values.
    """


@dataclass(frozen=True)
class SupportBundleEntry:
    """Metadata and SHA-384 digest for a single redacted support bundle file."""

    name: str
    sha384: str
    size_bytes: int
    redaction_hits: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "sha384": self.sha384,
            "size_bytes": self.size_bytes,
            "redaction_hits": self.redaction_hits,
        }


@dataclass(frozen=True)
class SupportBundleResult:
    """Result returned by :func:`build_redacted_support_bundle`."""

    output_dir: Path
    manifest_path: Path
    entries: tuple[SupportBundleEntry, ...]
    archive_path: Path | None = None
    total_redaction_hits: int = 0
    manifest_sha384: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "output_dir": str(self.output_dir),
            "manifest_path": str(self.manifest_path),
            "entries": [entry.to_dict() for entry in self.entries],
            "archive_path": str(self.archive_path) if self.archive_path is not None else None,
            "total_redaction_hits": self.total_redaction_hits,
            "manifest_sha384": self.manifest_sha384,
        }


def scan_bundle_text_for_leaks(text: str) -> list[str]:
    """Return rule/category IDs for any residual secret, path, or email leak.

    Never echoes raw secret, email, or path values.
    """
    if not isinstance(text, str):
        return ["non_string_input"]

    findings: list[str] = []
    seen: set[str] = set()

    is_clean, hits = verify_egress_clean(text)
    if not is_clean:
        for hit in hits:
            rule_id = hit.rule_id or hit.category or "egress_leak"
            if rule_id not in seen:
                seen.add(rule_id)
                findings.append(rule_id)

    if _EMAIL_PATTERN.search(text) is not None and "email_address" not in seen:
        findings.append("email_address")

    return findings


def _scrub_emails(text: str) -> tuple[str, int]:
    return _EMAIL_PATTERN.subn(_EMAIL_PLACEHOLDER, text)


def _default_redactor(text: str) -> EgressRedactionResult:
    result = redact_egress_text(text)
    scrubbed, email_count = _scrub_emails(result.redacted_text)
    if email_count == 0:
        return result
    hits = list(result.hits)
    hits.append(
        EgressRedactionHit(
            category="pii_email",
            rule_id="email_address",
            count=email_count,
        )
    )
    return EgressRedactionResult(
        redacted_text=scrubbed,
        clean=False,
        hits=hits,
        fail_closed_triggered=result.fail_closed_triggered,
    )


def _redact_string(
    text: str,
    active_redactor: Callable[[str], EgressRedactionResult],
) -> tuple[str, int]:
    result = active_redactor(text)
    hit_count = sum(hit.count for hit in result.hits)
    return result.redacted_text, hit_count


def _redact_metadata_value(
    value: Any,
    active_redactor: Callable[[str], EgressRedactionResult],
) -> tuple[Any, int]:
    if value is None or isinstance(value, (bool, int, float)):
        return value, 0
    if isinstance(value, str):
        return _redact_string(value, active_redactor)
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        total_hits = 0
        for key, item in value.items():
            key_text = str(key)
            safe_key, key_hits = _redact_string(key_text, active_redactor)
            safe_item, item_hits = _redact_metadata_value(item, active_redactor)
            cleaned[safe_key] = safe_item
            total_hits += key_hits + item_hits
        return cleaned, total_hits
    if isinstance(value, (list, tuple)):
        cleaned_list: list[Any] = []
        total_hits = 0
        for item in value:
            safe_item, item_hits = _redact_metadata_value(item, active_redactor)
            cleaned_list.append(safe_item)
            total_hits += item_hits
        return cleaned_list, total_hits
    return "", 0


def _normalize_relative_name(raw_name: str) -> str:
    if not isinstance(raw_name, str):
        raise SupportBundleLeakError("invalid_entry_name")
    if "\x00" in raw_name:
        raise SupportBundleLeakError("null_byte_in_entry_name")
    normalized = raw_name.replace("\\", "/")
    if not normalized or normalized.startswith("/"):
        raise SupportBundleLeakError("absolute_or_empty_entry_name")
    if _DRIVE_PREFIX_PATTERN.match(normalized):
        raise SupportBundleLeakError("drive_prefixed_entry_name")
    parts = [part for part in normalized.split("/") if part not in ("", ".")]
    if not parts:
        raise SupportBundleLeakError("empty_entry_name")
    if any(part == ".." for part in parts):
        raise SupportBundleLeakError("path_traversal_entry_name")
    return PurePosixPath(*parts).as_posix()


def _decode_utf8_strict(data: bytes) -> str:
    try:
        return data.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise SupportBundleLeakError("non_utf8_binary_entry_refused") from exc


def _normalize_sources(
    sources: Mapping[str, str | bytes | Path] | Sequence[Path],
    *,
    base_dir: str | Path | None = None,
) -> list[tuple[str, str]]:
    resolved_base = Path(base_dir).resolve() if base_dir is not None else None
    items: list[tuple[str, str]] = []
    seen_names: set[str] = set()

    if isinstance(sources, Mapping):
        for raw_name, raw_value in sources.items():
            safe_name = _normalize_relative_name(raw_name)
            if safe_name in seen_names:
                raise SupportBundleLeakError(f"duplicate_entry_name:{safe_name}")
            if isinstance(raw_value, Path):
                raw_text = _decode_utf8_strict(raw_value.read_bytes())
            elif isinstance(raw_value, bytes):
                raw_text = _decode_utf8_strict(raw_value)
            elif isinstance(raw_value, str):
                raw_text = raw_value
            else:
                raise SupportBundleLeakError("unsupported_source_value_type")
            seen_names.add(safe_name)
            items.append((safe_name, raw_text))
    else:
        for source_path in sources:
            path_obj = Path(source_path)
            if resolved_base is not None:
                try:
                    rel_path = path_obj.resolve().relative_to(resolved_base)
                except ValueError as exc:
                    raise SupportBundleLeakError("source_path_escapes_base_dir") from exc
                raw_name = rel_path.as_posix()
            else:
                raw_name = path_obj.name
            safe_name = _normalize_relative_name(raw_name)
            if safe_name in seen_names:
                raise SupportBundleLeakError(f"duplicate_entry_name:{safe_name}")
            raw_text = _decode_utf8_strict(path_obj.read_bytes())
            seen_names.add(safe_name)
            items.append((safe_name, raw_text))

    items.sort(key=lambda pair: pair[0])
    return items


def _ensure_within_dir(root: Path, relative_name: str) -> Path:
    resolved_root = root.resolve()
    candidate = (resolved_root / relative_name).resolve()
    try:
        candidate.relative_to(resolved_root)
    except ValueError as exc:
        raise SupportBundleLeakError("entry_path_escapes_output_dir") from exc
    return candidate


def _write_zip_atomic(
    archive_target: Path,
    payloads: Sequence[tuple[str, bytes]],
    manifest_name: str,
    manifest_bytes: bytes,
) -> Path:
    archive_target.parent.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    tid = threading.get_ident()
    nonce = secrets.token_hex(6)
    tmp_path = archive_target.parent / f".{archive_target.name}.{pid}.{tid}.{nonce}.tmp"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(str(tmp_path), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            with zipfile.ZipFile(fh, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
                for rel_name, data in payloads:
                    zf.writestr(rel_name, data)
                zf.writestr(manifest_name, manifest_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        atomic_replace_with_retry(tmp_path, archive_target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return archive_target


def build_redacted_support_bundle(
    sources: Mapping[str, str | bytes | Path] | Sequence[Path],
    output_dir: str | Path,
    *,
    base_dir: str | Path | None = None,
    metadata: Mapping[str, Any] | None = None,
    redactor: Callable[[str], EgressRedactionResult] | None = None,
    create_zip: bool = False,
    archive_path: str | Path | None = None,
    retention_policy: RetentionPolicy | None = None,
) -> SupportBundleResult:
    """Build a fail-closed redacted support bundle with a SHA-384 manifest.

    All entry names, entry contents, and metadata values are redacted and
    re-scanned before anything is written to ``output_dir``. If any residual
    leak is detected, :class:`SupportBundleLeakError` is raised without writing
    any files or manifest.
    """
    active_redactor: Callable[[str], EgressRedactionResult] = (
        redactor if redactor is not None else _default_redactor
    )
    normalized_sources = _normalize_sources(sources, base_dir=base_dir)

    prepared_entries: list[tuple[str, bytes, SupportBundleEntry]] = []
    seen_redacted_names: set[str] = set()
    total_redaction_hits = 0

    for raw_name, raw_text in normalized_sources:
        redacted_name_raw, name_hits = _redact_string(raw_name, active_redactor)
        safe_redacted_name = _normalize_relative_name(redacted_name_raw)
        if safe_redacted_name == MANIFEST_FILENAME:
            raise SupportBundleLeakError("entry_name_conflicts_with_manifest")
        if safe_redacted_name in seen_redacted_names:
            raise SupportBundleLeakError(f"duplicate_redacted_entry_name:{safe_redacted_name}")
        seen_redacted_names.add(safe_redacted_name)

        redacted_text, content_hits = _redact_string(raw_text, active_redactor)
        entry_hits = name_hits + content_hits

        # Fail-closed re-scan of final entry name and content before any disk write.
        name_leaks = scan_bundle_text_for_leaks(safe_redacted_name)
        if name_leaks:
            leak_ids = ",".join(name_leaks)
            raise SupportBundleLeakError(
                f"residual_leak_in_entry_name entry={safe_redacted_name} rules={leak_ids}"
            )
        content_leaks = scan_bundle_text_for_leaks(redacted_text)
        if content_leaks:
            leak_ids = ",".join(content_leaks)
            raise SupportBundleLeakError(
                f"residual_leak_in_entry_content entry={safe_redacted_name} rules={leak_ids}"
            )

        encoded = redacted_text.encode("utf-8")
        digest = hashlib.sha384(encoded).hexdigest()
        entry = SupportBundleEntry(
            name=safe_redacted_name,
            sha384=digest,
            size_bytes=len(encoded),
            redaction_hits=entry_hits,
        )
        prepared_entries.append((safe_redacted_name, encoded, entry))
        total_redaction_hits += entry_hits

    prepared_entries.sort(key=lambda item: item[0])

    redacted_metadata: dict[str, Any] = {}
    if metadata is not None:
        cleaned_meta, meta_hits = _redact_metadata_value(dict(metadata), active_redactor)
        if not isinstance(cleaned_meta, dict):
            raise SupportBundleLeakError("invalid_metadata_payload")
        redacted_metadata = cleaned_meta
        total_redaction_hits += meta_hits

    canonical_meta_json = json.dumps(redacted_metadata, sort_keys=True, ensure_ascii=False)
    meta_leaks = scan_bundle_text_for_leaks(canonical_meta_json)
    if meta_leaks:
        leak_ids = ",".join(meta_leaks)
        raise SupportBundleLeakError(f"residual_leak_in_metadata rules={leak_ids}")

    # All leak checks passed; write atomically.
    out_dir = Path(output_dir)
    for rel_name, encoded, _entry in prepared_entries:
        target_path = _ensure_within_dir(out_dir, rel_name)
        atomic_write_bytes(target_path, encoded)

    if retention_policy is not None:
        retention_receipt = enforce_telemetry_retention_and_redaction(
            [out_dir],
            policy=retention_policy,
            redactor=active_redactor,
        )
        redacted_metadata["retention_receipt"] = retention_receipt.to_dict()

    entries_tuple = tuple(item[2] for item in prepared_entries)
    total_bytes = sum(entry.size_bytes for entry in entries_tuple)
    manifest_payload: dict[str, Any] = {
        "schema_version": "1.0",
        "digest_algorithm": "sha384",
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "entries": [entry.to_dict() for entry in entries_tuple],
        "metadata": redacted_metadata,
        "total_bytes": total_bytes,
        "total_redaction_hits": total_redaction_hits,
    }
    manifest_path = out_dir / MANIFEST_FILENAME
    atomic_write_json(manifest_path, manifest_payload, indent=2, sort_keys=True)
    manifest_bytes = manifest_path.read_bytes()
    manifest_sha384 = hashlib.sha384(manifest_bytes).hexdigest()

    result_archive: Path | None = None
    if create_zip:
        target_zip = (
            Path(archive_path)
            if archive_path is not None
            else out_dir.parent / f"{out_dir.name}.zip"
        )
        zip_payloads = [(rel_name, encoded) for rel_name, encoded, _entry in prepared_entries]
        result_archive = _write_zip_atomic(
            target_zip,
            zip_payloads,
            MANIFEST_FILENAME,
            manifest_bytes,
        )

    return SupportBundleResult(
        output_dir=out_dir,
        manifest_path=manifest_path,
        entries=entries_tuple,
        archive_path=result_archive,
        total_redaction_hits=total_redaction_hits,
        manifest_sha384=manifest_sha384,
    )


def verify_support_bundle_manifest(
    bundle_dir: str | Path,
    *,
    manifest_name: str = MANIFEST_FILENAME,
) -> tuple[bool, list[str]]:
    """Verify a support bundle directory against its SHA-384 manifest."""
    errors: list[str] = []
    root = Path(bundle_dir)
    if not root.is_dir():
        return False, ["bundle_dir_missing"]

    try:
        safe_manifest_name = _normalize_relative_name(manifest_name)
    except SupportBundleLeakError:
        return False, ["invalid_manifest_name"]

    resolved_root = root.resolve()
    manifest_path = (resolved_root / safe_manifest_name).resolve()
    try:
        manifest_path.relative_to(resolved_root)
    except ValueError:
        return False, ["manifest_path_escapes_bundle_dir"]

    if not manifest_path.is_file():
        return False, ["manifest_missing"]

    raw_manifest = manifest_path.read_bytes()
    if raw_manifest.startswith(_UTF8_BOM):
        return False, ["manifest_has_utf8_bom"]

    try:
        manifest = json.loads(raw_manifest.decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False, ["manifest_invalid_json"]

    if not isinstance(manifest, dict):
        return False, ["manifest_not_object"]

    if manifest.get("digest_algorithm") != "sha384":
        errors.append("unsupported_digest_algorithm")

    raw_entries = manifest.get("entries")
    if not isinstance(raw_entries, list):
        errors.append("manifest_entries_not_list")
        return False, errors

    manifest_tracked_paths: set[str] = set()
    manifest_tracked_paths.add(safe_manifest_name)
    for index, raw_entry in enumerate(raw_entries):
        if not isinstance(raw_entry, dict):
            errors.append(f"entry_not_object:{index}")
            continue
        raw_name = raw_entry.get("name")
        try:
            safe_name = _normalize_relative_name(raw_name) if isinstance(raw_name, str) else ""
        except SupportBundleLeakError:
            errors.append(f"entry_path_invalid:{index}")
            continue
        if not safe_name:
            errors.append(f"entry_name_missing:{index}")
            continue

        expected_size = raw_entry.get("size_bytes")
        expected_sha384 = raw_entry.get("sha384")
        if (
            not isinstance(expected_size, int)
            or isinstance(expected_size, bool)
            or expected_size < 0
        ):
            errors.append(f"entry_size_invalid:{safe_name}")
            continue
        if (
            not isinstance(expected_sha384, str)
            or len(expected_sha384) != _SHA384_HEX_LEN
            or not all(ch in "0123456789abcdefABCDEF" for ch in expected_sha384)
        ):
            errors.append(f"entry_sha384_invalid:{safe_name}")
            continue

        manifest_tracked_paths.add(safe_name)
        entry_path = (resolved_root / safe_name).resolve()
        try:
            entry_path.relative_to(resolved_root)
        except ValueError:
            errors.append(f"entry_path_escapes_bundle_dir:{safe_name}")
            continue

        if not entry_path.is_file():
            errors.append(f"entry_file_missing:{safe_name}")
            continue

        data = entry_path.read_bytes()
        if len(data) != expected_size:
            errors.append(f"entry_size_mismatch:{safe_name}")
        actual_sha384 = hashlib.sha384(data).hexdigest()
        if actual_sha384 != expected_sha384.lower():
            errors.append(f"entry_sha384_mismatch:{safe_name}")

    for file_path in sorted(resolved_root.rglob("*")):
        if not file_path.is_file():
            continue
        rel = file_path.relative_to(resolved_root).as_posix()
        if rel not in manifest_tracked_paths:
            errors.append(f"unexpected_extra_file:{rel}")

    return (len(errors) == 0), errors


from fractalpus.telemetry_cells.retention_redaction_enforcer import (
    RetentionComplianceReceipt,
    RetentionLeakError,
    RetentionPolicy,
    WorkspaceRetentionReport,
    enforce_telemetry_retention_and_redaction,
)

__all__ = [
    "MANIFEST_FILENAME",
    "RetentionComplianceReceipt",
    "RetentionLeakError",
    "RetentionPolicy",
    "SupportBundleEntry",
    "SupportBundleLeakError",
    "SupportBundleResult",
    "WorkspaceRetentionReport",
    "build_redacted_support_bundle",
    "enforce_telemetry_retention_and_redaction",
    "scan_bundle_text_for_leaks",
    "verify_support_bundle_manifest",
]
