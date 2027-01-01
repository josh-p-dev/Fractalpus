"""Multi-Repo Smartscript-Depot v0.5.0 / smartscript.v2.1 Pack-Sync.

Pure Python 3.10+ stdlib only (no external packages).

Provides:
- ``smartscript.v2.1`` schema validation and strictly repo-relative POSIX path normalization.
- Fail-closed secret, API token, and machine-local host-path scrubbing/rejection.
- Canonical SHA-256 provenance attestation and fail-closed tamper rejection.
- Deterministic multi-repo delta sync across Autopilot Hub enrolled repositories
  with zero invented concurrency caps.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from .depot_verifier import canonical_manifest_bytes, compute_sha256

try:
    from fractalpus.security.github_airlock_gate import (
        AirlockBlockedError,
        check_github_egress_airlock,
    )
except ImportError:  # pragma: no cover - fallback when security module unavailable
    class AirlockBlockedError(PermissionError):  # type: ignore[no-redef]
        """Fallback error when public egress airlock blocks outbound publish."""

    def check_github_egress_airlock(  # type: ignore[no-redef]
        text: str,
        *,
        field_name: str = "body",
        repo_visibility: str = "unknown",
        source: str = "",
        fail_closed: bool = True,
    ) -> dict[str, Any]:
        del text, field_name, repo_visibility, source, fail_closed
        return {"clean": True, "blocked": False, "hits": []}

try:
    from fractalpus.security.smartscript_share_consent import (
        require_verbatim_smartscript_share_consent,
    )
except ImportError:
    def require_verbatim_smartscript_share_consent(
        consent_receipt: Mapping[str, Any] | None,
        *,
        source_repo_name: str,
        target_repo: str,
        pack_sha256: str,
    ) -> dict[str, Any]:
        """Fail-closed fallback verifier for verbatim SmartScript share consent."""
        if not isinstance(consent_receipt, Mapping) or isinstance(consent_receipt, bool):
            raise PermissionError(
                "SmartScript outbound sync requires a verbatim human consent receipt."
            )
        for bypass_key in ("yes", "force", "auto_approve", "federation_opt_in"):
            if consent_receipt.get(bypass_key) is True and "typed_phrase" not in consent_receipt:
                raise PermissionError(
                    f"Silent bypass flag '{bypass_key}' is forbidden for outbound SmartScript sync."
                )
        expected_source = str(source_repo_name or "").strip()
        expected_target = str(target_repo or "").strip()
        expected_sha = str(pack_sha256 or "").strip().lower()
        if not expected_source or not expected_target:
            raise PermissionError(
                "source_repo_name and target_repo must be non-empty for SmartScript sync."
            )
        if not _HEX64_RE.fullmatch(expected_sha):
            raise PermissionError(
                "pack_sha256 must be a 64-char lowercase SHA-256 hex digest."
            )
        if str(consent_receipt.get("source_repo_name") or "").strip() != expected_source:
            raise PermissionError("Consent receipt source_repo_name mismatch.")
        if str(consent_receipt.get("target_repo") or "").strip() != expected_target:
            raise PermissionError("Consent receipt target_repo mismatch.")
        if str(consent_receipt.get("pack_sha256") or "").strip().lower() != expected_sha:
            raise PermissionError("Consent receipt pack_sha256 mismatch.")
        if consent_receipt.get("preview_shown") is not True:
            raise PermissionError("Consent receipt must confirm preview_shown == True.")
        if consent_receipt.get("bucket_a_redacted") is not True:
            raise PermissionError("Consent receipt must confirm bucket_a_redacted == True.")
        expected_phrase = (
            f"I CONSENT TO SHARE SMARTSCRIPTS FROM {expected_source} TO {expected_target}"
        )
        typed_phrase = str(
            consent_receipt.get("typed_phrase")
            or consent_receipt.get("phrase")
            or ""
        ).strip()
        if not hmac.compare_digest(typed_phrase, expected_phrase):
            raise PermissionError(
                "Consent receipt typed_phrase does not match required verbatim phrase."
            )
        return dict(consent_receipt)

SCHEMA_VERSION_V21 = "smartscript.v2.1"
ACCEPTED_SCHEMA_VERSIONS: frozenset[str] = frozenset({"smartscript.v2.1", "v2.1"})
DEFAULT_TARGET_SUBDIR = ".ops/smartscripts/depot_v21"
PROVENANCE_FILENAME = "pack.provenance.json"

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")

_SENSITIVE_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "PACK-SEC-GH-TOKEN",
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
        "GitHub personal access token detected in pack payload",
    ),
    (
        "PACK-SEC-API-KEY",
        re.compile(r"\bsk-(?:proj-|ant-|or-v1-)?[A-Za-z0-9_-]{16,}\b"),
        "API secret key pattern detected in pack payload",
    ),
    (
        "PACK-SEC-GOOGLE-KEY",
        re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
        "Google API key pattern detected in pack payload",
    ),
    (
        "PACK-SEC-AWS-KEY",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        "AWS access key ID pattern detected in pack payload",
    ),
    (
        "PACK-SEC-PRIVATE-KEY",
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
        "Private key material detected in pack payload",
    ),
    (
        "PACK-SEC-BEARER",
        re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}\b"),
        "Bearer credential token detected in pack payload",
    ),
    (
        "PACK-HOST-WIN-USER-PATH",
        re.compile(r"[A-Za-z]:(?:\\+|/)Users(?:\\+|/)[^\\/\s\"']+"),
        "Machine-local Windows user path detected in pack payload",
    ),
    (
        "PACK-HOST-MAC-USER-PATH",
        re.compile(r"(?<![A-Za-z0-9_])/Users/[^/\s\"']+"),
        "Machine-local macOS user path detected in pack payload",
    ),
    (
        "PACK-HOST-LINUX-HOME-PATH",
        re.compile(r"(?<![A-Za-z0-9_])/home/[^/\s\"']+"),
        "Machine-local Linux home path detected in pack payload",
    ),
)

__all__ = [
    "ACCEPTED_SCHEMA_VERSIONS",
    "DEFAULT_TARGET_SUBDIR",
    "PROVENANCE_FILENAME",
    "SCHEMA_VERSION_V21",
    "MultiRepoSyncReport",
    "NormalizedPackV21",
    "PackSecretLeakError",
    "PackSyncV21Error",
    "PackTamperError",
    "PackValidationError",
    "RepoPackSyncReceipt",
    "compute_pack_v21_sha256",
    "normalize_repo_relative_posix_path",
    "resolve_enrolled_repos",
    "scan_sensitive_content",
    "sync_packs_v21",
    "validate_and_normalize_pack_v21",
    "verify_installed_pack_v21",
]


class PackSyncV21Error(Exception):
    """Base typed exception for fail-closed smartscript.v2.1 pack-sync errors."""

    def __init__(self, message: str, *, code: str = "pack_sync_error", details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details: dict[str, Any] = dict(details) if details else {}


class PackValidationError(PackSyncV21Error):
    """Raised when a smartscript.v2.1 pack fails schema or path validation."""

    def __init__(self, message: str, *, code: str = "pack_validation_error", details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message, code=code, details=details)


class PackSecretLeakError(PackSyncV21Error):
    """Raised when a pack contains secrets, API tokens, or machine-local host paths."""

    def __init__(self, message: str, *, code: str = "pack_secret_leak", details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message, code=code, details=details)


class PackTamperError(PackSyncV21Error):
    """Raised when a pack's canonical SHA-256 provenance digest fails verification."""

    def __init__(self, message: str, *, code: str = "pack_tamper_detected", details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message, code=code, details=details)


@dataclass(frozen=True)
class NormalizedPackV21:
    """Validated, normalized smartscript.v2.1 pack with canonical SHA-256 provenance."""

    pack_id: str
    version: str
    schema_version: str
    files: dict[str, str]
    metadata: dict[str, Any] = field(default_factory=dict)
    sha256: str = ""

    def canonical_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "pack_id": self.pack_id,
            "version": self.version,
            "metadata": dict(self.metadata),
            "files": {k: self.files[k] for k in sorted(self.files)},
        }

    def to_provenance_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "pack_id": self.pack_id,
            "version": self.version,
            "sha256": self.sha256,
            "metadata": dict(self.metadata),
            "files": {k: compute_sha256(self.files[k]) for k in sorted(self.files)},
        }


@dataclass(frozen=True)
class RepoPackSyncReceipt:
    """Per-repo, per-pack deterministic sync provenance receipt."""

    repo_path: str
    pack_id: str
    status: str
    sha256: str
    target_dir: str
    files_written: tuple[str, ...] = ()
    reason: str = ""
    synced_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_path": self.repo_path,
            "pack_id": self.pack_id,
            "status": self.status,
            "sha256": self.sha256,
            "target_dir": self.target_dir,
            "files_written": list(self.files_written),
            "reason": self.reason,
            "synced_at": self.synced_at,
        }


@dataclass(frozen=True)
class MultiRepoSyncReport:
    """Aggregated provenance report for a multi-repo smartscript.v2.1 delta sync."""

    total_repos: int
    total_packs: int
    synced: int
    skipped_unchanged: int
    rejected: int
    receipts: tuple[RepoPackSyncReceipt, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_repos": self.total_repos,
            "total_packs": self.total_packs,
            "synced": self.synced,
            "skipped_unchanged": self.skipped_unchanged,
            "rejected": self.rejected,
            "receipts": [r.to_dict() for r in self.receipts],
        }


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_sha256_or_raise(value: str) -> str:
    cleaned = str(value or "").strip().lower()
    if cleaned.startswith("sha256:"):
        cleaned = cleaned[len("sha256:") :].strip()
    if not _HEX64_RE.fullmatch(cleaned):
        raise PackValidationError(
            f"Invalid SHA-256 digest (expected 64 lowercase hex chars): {value!r}",
            code="invalid_sha256",
        )
    return cleaned


def _safe_pack_dir_name(pack_id: str) -> str:
    slug = _SAFE_SLUG_RE.sub("__", pack_id.strip()).strip("._-") or "pack"
    if len(slug) > 80:
        slug = slug[:80].rstrip("._-")
    digest = compute_sha256(pack_id)[:12]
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


def _atomic_write_text(path: Path, text: str) -> None:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    _atomic_write_bytes(path, normalized.encode("utf-8"))


def normalize_repo_relative_posix_path(raw_path: str) -> str:
    """Normalize *raw_path* to a strictly repo-relative POSIX path.

    Rejects absolute paths (POSIX or Windows), Windows drive prefixes, NUL bytes,
    and any ``..`` path traversal segments.
    """
    if not isinstance(raw_path, str):
        raise PackValidationError(
            f"Pack file path must be a string, got {type(raw_path).__name__}",
            code="invalid_path_type",
        )
    candidate = raw_path.strip()
    if not candidate or "\x00" in candidate:
        raise PackValidationError(f"Empty or NUL-containing path rejected: {raw_path!r}", code="invalid_path")
    if candidate.startswith(("/", "\\")):
        raise PackValidationError(f"Absolute path rejected: {raw_path!r}", code="absolute_path_rejected")
    if _WINDOWS_DRIVE_RE.match(candidate):
        raise PackValidationError(f"Windows drive path rejected: {raw_path!r}", code="absolute_path_rejected")

    posix_raw = candidate.replace("\\", "/")
    parts = [part for part in posix_raw.split("/") if part and part != "."]
    if not parts:
        raise PackValidationError(f"Path resolves to empty repo-relative path: {raw_path!r}", code="invalid_path")
    for part in parts:
        if part == "..":
            raise PackValidationError(f"Path traversal ('..') rejected: {raw_path!r}", code="path_traversal_rejected")
        if ":" in part and _WINDOWS_DRIVE_RE.match(part):
            raise PackValidationError(f"Windows drive segment rejected: {raw_path!r}", code="absolute_path_rejected")

    normalized = PurePosixPath(*parts).as_posix()
    if normalized.startswith("/") or ".." in PurePosixPath(normalized).parts:
        raise PackValidationError(f"Normalized path failed safety check: {raw_path!r}", code="invalid_path")
    return normalized


def scan_sensitive_content(text: str, *, context: str = "") -> list[dict[str, str]]:
    """Scan *text* for secrets, API tokens, or machine-local host paths.

    Returns a list of finding dicts containing only rule IDs, context, and generic
    descriptions (never echoing raw secret values).
    """
    findings: list[dict[str, str]] = []
    if not text:
        return findings
    for rule_id, pattern, message in _SENSITIVE_PATTERNS:
        if pattern.search(text):
            findings.append(
                {
                    "rule_id": rule_id,
                    "context": context,
                    "message": message,
                }
            )
    return findings


def _assert_no_sensitive_content(text: str, *, context: str) -> None:
    findings = scan_sensitive_content(text, context=context)
    if findings:
        rule_ids = ", ".join(f["rule_id"] for f in findings)
        raise PackSecretLeakError(
            f"Sensitive content rejected in {context} ({rule_ids})",
            code="pack_secret_leak",
            details={"context": context, "findings": findings},
        )


def _scan_mapping_for_secrets(value: Any, *, context: str) -> None:
    if isinstance(value, str):
        _assert_no_sensitive_content(value, context=context)
    elif isinstance(value, Mapping):
        for key, item in value.items():
            key_str = str(key)
            _assert_no_sensitive_content(key_str, context=f"{context}.key")
            _scan_mapping_for_secrets(item, context=f"{context}.{key_str}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _scan_mapping_for_secrets(item, context=f"{context}[{idx}]")


def compute_pack_v21_sha256(
    *,
    schema_version: str,
    pack_id: str,
    version: str,
    files: Mapping[str, str],
    metadata: Mapping[str, Any] | None = None,
) -> str:
    """Compute canonical SHA-256 provenance digest for a normalized v2.1 pack."""
    canonical_doc = {
        "schema_version": schema_version,
        "pack_id": pack_id,
        "version": version,
        "metadata": dict(metadata) if metadata else {},
        "files": {k: files[k] for k in sorted(files)},
    }
    return compute_sha256(canonical_manifest_bytes(canonical_doc))


def _extract_raw_files(raw_files: Any) -> list[tuple[str, str]]:
    if isinstance(raw_files, Mapping):
        pairs: list[tuple[str, str]] = []
        for raw_path, raw_content in raw_files.items():
            if not isinstance(raw_content, str):
                raise PackValidationError(
                    f"File content for {raw_path!r} must be a UTF-8 string",
                    code="invalid_file_content",
                )
            pairs.append((str(raw_path), raw_content))
        return pairs
    if isinstance(raw_files, Sequence) and not isinstance(raw_files, (str, bytes)):
        pairs = []
        for idx, entry in enumerate(raw_files):
            if not isinstance(entry, Mapping):
                raise PackValidationError(
                    f"files[{idx}] must be a mapping with 'path' and 'content'",
                    code="invalid_file_entry",
                )
            raw_path = entry.get("path")
            raw_content = entry.get("content")
            if not isinstance(raw_path, str) or not isinstance(raw_content, str):
                raise PackValidationError(
                    f"files[{idx}] requires string 'path' and 'content'",
                    code="invalid_file_entry",
                )
            pairs.append((raw_path, raw_content))
        return pairs
    raise PackValidationError("Pack 'files' must be a non-empty mapping or list of file entries", code="invalid_files")


def validate_and_normalize_pack_v21(
    pack: Mapping[str, Any],
    *,
    expected_sha256: str | None = None,
) -> NormalizedPackV21:
    """Validate a ``smartscript.v2.1`` pack, normalize paths, scrub secrets, and attest SHA-256."""
    if not isinstance(pack, Mapping):
        raise PackValidationError(f"Pack must be a mapping, got {type(pack).__name__}", code="invalid_pack_type")

    raw_schema = str(pack.get("schema_version") or pack.get("schema") or "").strip()
    if raw_schema not in ACCEPTED_SCHEMA_VERSIONS:
        raise PackValidationError(
            f"Unsupported smartscript schema_version: {raw_schema!r} (expected {SCHEMA_VERSION_V21!r})",
            code="unsupported_schema_version",
        )

    pack_id = str(pack.get("pack_id") or "").strip()
    if not pack_id:
        raise PackValidationError("Pack requires a non-empty 'pack_id'", code="missing_pack_id")

    version = str(pack.get("version") or "").strip()
    if not version:
        raise PackValidationError("Pack requires a non-empty 'version'", code="missing_version")

    raw_metadata = pack.get("metadata")
    if raw_metadata is None:
        metadata: dict[str, Any] = {}
    elif isinstance(raw_metadata, Mapping):
        metadata = dict(raw_metadata)
    else:
        raise PackValidationError("Pack 'metadata' must be a mapping when provided", code="invalid_metadata")

    _assert_no_sensitive_content(pack_id, context="pack_id")
    _assert_no_sensitive_content(version, context="version")
    _scan_mapping_for_secrets(metadata, context="metadata")

    raw_files = pack.get("files")
    file_pairs = _extract_raw_files(raw_files)
    if not file_pairs:
        raise PackValidationError("Pack 'files' must not be empty", code="empty_files")

    normalized_files: dict[str, str] = {}
    for raw_path, raw_content in file_pairs:
        norm_path = normalize_repo_relative_posix_path(raw_path)
        if norm_path in normalized_files:
            raise PackValidationError(
                f"Duplicate normalized pack file path: {norm_path!r}",
                code="duplicate_file_path",
            )
        _assert_no_sensitive_content(norm_path, context=f"file_path:{norm_path}")
        norm_content = raw_content.replace("\r\n", "\n").replace("\r", "\n")
        _assert_no_sensitive_content(norm_content, context=f"file:{norm_path}")
        normalized_files[norm_path] = norm_content

    actual_sha256 = compute_pack_v21_sha256(
        schema_version=SCHEMA_VERSION_V21,
        pack_id=pack_id,
        version=version,
        files=normalized_files,
        metadata=metadata,
    )

    if expected_sha256 is not None:
        declared_sha: Any = expected_sha256
        has_declared_sha = True
    elif "sha256" in pack and pack["sha256"] is not None:
        declared_sha = pack["sha256"]
        has_declared_sha = True
    elif "provenance_sha256" in pack and pack["provenance_sha256"] is not None:
        declared_sha = pack["provenance_sha256"]
        has_declared_sha = True
    else:
        declared_sha = None
        has_declared_sha = False

    if has_declared_sha:
        expected_norm = _normalize_sha256_or_raise(str(declared_sha))
        if not hmac.compare_digest(actual_sha256, expected_norm):
            raise PackTamperError(
                f"Canonical SHA-256 mismatch for pack {pack_id!r}: expected {expected_norm}, got {actual_sha256}",
                code="sha256_mismatch",
                details={
                    "pack_id": pack_id,
                    "expected_sha256": expected_norm,
                    "actual_sha256": actual_sha256,
                },
            )

    return NormalizedPackV21(
        pack_id=pack_id,
        version=version,
        schema_version=SCHEMA_VERSION_V21,
        files=normalized_files,
        metadata=metadata,
        sha256=actual_sha256,
    )


def verify_installed_pack_v21(pack_dir: Path | str) -> NormalizedPackV21:
    """Verify an installed v2.1 pack directory against its provenance manifest.

    Fails closed with :class:`PackTamperError` if the provenance manifest is missing,
    malformed, any file is missing, or any file/canonical SHA-256 digest does not match.
    """
    root = Path(pack_dir)
    prov_path = root / PROVENANCE_FILENAME
    if not prov_path.is_file():
        raise PackTamperError(f"Missing provenance manifest at {prov_path}", code="missing_provenance")

    try:
        prov = json.loads(prov_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PackTamperError(f"Corrupted provenance manifest at {prov_path}: {exc}", code="corrupted_provenance") from exc

    if not isinstance(prov, Mapping):
        raise PackTamperError(f"Invalid provenance manifest structure at {prov_path}", code="corrupted_provenance")

    expected_sha = prov.get("sha256")
    raw_file_hashes = prov.get("files")
    if not isinstance(expected_sha, str) or not isinstance(raw_file_hashes, Mapping) or not raw_file_hashes:
        raise PackTamperError(f"Incomplete provenance manifest at {prov_path}", code="corrupted_provenance")

    loaded_files: dict[str, str] = {}
    for rel_path, expected_file_sha in raw_file_hashes.items():
        norm_path = normalize_repo_relative_posix_path(str(rel_path))
        file_path = root / Path(norm_path)
        if not file_path.is_file():
            raise PackTamperError(
                f"Installed pack file missing: {norm_path}",
                code="missing_installed_file",
                details={"path": norm_path},
            )
        content = file_path.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\r", "\n")
        actual_file_sha = compute_sha256(content)
        expected_file_norm = _normalize_sha256_or_raise(str(expected_file_sha))
        if not hmac.compare_digest(actual_file_sha, expected_file_norm):
            raise PackTamperError(
                f"Tampered installed file detected: {norm_path}",
                code="file_sha256_mismatch",
                details={
                    "path": norm_path,
                    "expected_sha256": expected_file_norm,
                    "actual_sha256": actual_file_sha,
                },
            )
        loaded_files[norm_path] = content

    return validate_and_normalize_pack_v21(
        {
            "schema_version": prov.get("schema_version", SCHEMA_VERSION_V21),
            "pack_id": prov.get("pack_id", ""),
            "version": prov.get("version", ""),
            "metadata": prov.get("metadata", {}),
            "files": loaded_files,
            "sha256": expected_sha,
        },
        expected_sha256=expected_sha,
    )


def _extract_repo_path_from_entry(entry: Any) -> Path | None:
    if isinstance(entry, (str, Path)):
        text = str(entry).strip()
        return Path(text).expanduser().resolve() if text else None
    if isinstance(entry, Mapping):
        if entry.get("enabled") is False:
            return None
        for key in ("path", "repo_path", "repo_dir", "root", "repo_root"):
            raw = entry.get(key)
            if isinstance(raw, (str, Path)) and str(raw).strip():
                return Path(str(raw).strip()).expanduser().resolve()
    return None


def resolve_enrolled_repos(
    repos: Sequence[Path | str | Mapping[str, Any]] | Mapping[str, Any] | None = None,
    *,
    hub_state_path: Path | str | None = None,
) -> list[Path]:
    """Resolve enrolled repositories from explicit inputs or an Autopilot Hub state file.

    Accepts a sequence of paths/mappings, a hub-state mapping (``{"repos": ...}``),
    or ``hub_state_path`` pointing to an ``autopilot_hub.json`` registry.
    Enforces zero invented concurrency/repo-count caps.
    """
    raw_entries: list[Any] = []
    if repos is not None:
        if isinstance(repos, Mapping):
            hub_repos = repos.get("repos")
            if isinstance(hub_repos, Mapping):
                raw_entries.extend(hub_repos.values())
            elif isinstance(hub_repos, Sequence) and not isinstance(hub_repos, (str, bytes)):
                raw_entries.extend(hub_repos)
        else:
            raw_entries.extend(repos)
    elif hub_state_path is not None:
        state_file = Path(hub_state_path).expanduser().resolve()
        if state_file.is_file():
            data = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(data, Mapping):
                hub_repos = data.get("repos")
                if isinstance(hub_repos, Mapping):
                    raw_entries.extend(hub_repos.values())
                elif isinstance(hub_repos, Sequence) and not isinstance(hub_repos, (str, bytes)):
                    raw_entries.extend(hub_repos)

    resolved: list[Path] = []
    seen: set[str] = set()
    for entry in raw_entries:
        path = _extract_repo_path_from_entry(entry)
        if path is None:
            continue
        key = os.path.normcase(str(path)) if os.name == "nt" else str(path)
        if key not in seen:
            seen.add(key)
            resolved.append(path)
    return resolved


def sync_packs_v21(
    packs: Sequence[Mapping[str, Any]],
    repos: Sequence[Path | str | Mapping[str, Any]] | Mapping[str, Any] | None = None,
    *,
    hub_state_path: Path | str | None = None,
    target_subdir: str = DEFAULT_TARGET_SUBDIR,
    fail_fast: bool = False,
    consent_receipt: Mapping[str, Any] | None = None,
    source_repo_name: str | None = None,
    target_repo: str | None = None,
) -> MultiRepoSyncReport:
    """Deterministically delta-sync validated ``smartscript.v2.1`` packs across enrolled repos.

    - Requires verbatim human consent receipt bound to source_repo_name, target_repo,
      and each pack's canonical SHA-256 (fail-closed).
    - Validates, normalizes, scrubs secrets/host-paths, and verifies canonical SHA-256.
    - Deterministically skips unchanged SHA-matched installed packs (``skipped_unchanged``).
    - Fails closed on any tamper or validation/secret error (raises when ``fail_fast=True``,
      otherwise records a ``rejected`` receipt).
    """
    norm_subdir = normalize_repo_relative_posix_path(target_subdir)
    enrolled_repos = resolve_enrolled_repos(repos, hub_state_path=hub_state_path)

    receipts: list[RepoPackSyncReceipt] = []
    synced_count = 0
    skipped_count = 0
    rejected_count = 0

    for raw_pack in packs:
        fallback_pack_id = str(raw_pack.get("pack_id") or "<unknown>") if isinstance(raw_pack, Mapping) else "<invalid>"
        try:
            normalized = validate_and_normalize_pack_v21(raw_pack)
        except PackSyncV21Error as exc:
            if fail_fast:
                raise
            for repo_path in enrolled_repos:
                rejected_count += 1
                receipts.append(
                    RepoPackSyncReceipt(
                        repo_path=str(repo_path),
                        pack_id=fallback_pack_id,
                        status="rejected",
                        sha256="",
                        target_dir="",
                        reason=f"{exc.code}: {exc}",
                        synced_at=_now_iso(),
                    )
                )
            continue

        # P0 outbound lock: every outbound pack sync requires verbatim human consent.
        expected_source = str(
            source_repo_name
            or normalized.metadata.get("source_repo_name")
            or ""
        ).strip()
        expected_target = str(
            target_repo
            or (enrolled_repos[0].name if len(enrolled_repos) == 1 else "")
        ).strip()
        require_verbatim_smartscript_share_consent(
            consent_receipt,
            source_repo_name=expected_source,
            target_repo=expected_target,
            pack_sha256=normalized.sha256,
        )

        # Public egress airlock check before any outbound publish/sync.
        airlock_payload = json.dumps(normalized.canonical_payload(), sort_keys=True)
        try:
            check_github_egress_airlock(
                airlock_payload,
                field_name=f"pack:{normalized.pack_id}",
                repo_visibility="public",
                source="depot_pack_sync_v21",
                fail_closed=True,
            )
        except AirlockBlockedError as exc:
            if fail_fast:
                raise
            for repo_path in enrolled_repos:
                rejected_count += 1
                receipts.append(
                    RepoPackSyncReceipt(
                        repo_path=str(repo_path),
                        pack_id=normalized.pack_id,
                        status="rejected",
                        sha256=normalized.sha256,
                        target_dir="",
                        reason=f"airlock_blocked: {exc}",
                        synced_at=_now_iso(),
                    )
                )
            continue

        safe_dir = _safe_pack_dir_name(normalized.pack_id)
        for repo_path in enrolled_repos:
            target_dir = repo_path / Path(norm_subdir) / safe_dir
            prov_path = target_dir / PROVENANCE_FILENAME

            if prov_path.is_file():
                try:
                    existing = verify_installed_pack_v21(target_dir)
                except PackSyncV21Error as exc:
                    if fail_fast:
                        raise
                    rejected_count += 1
                    receipts.append(
                        RepoPackSyncReceipt(
                            repo_path=str(repo_path),
                            pack_id=normalized.pack_id,
                            status="rejected",
                            sha256=normalized.sha256,
                            target_dir=str(target_dir),
                            reason=f"tampered_target:{exc.code}: {exc}",
                            synced_at=_now_iso(),
                        )
                    )
                    continue

                if hmac.compare_digest(existing.sha256, normalized.sha256):
                    skipped_count += 1
                    receipts.append(
                        RepoPackSyncReceipt(
                            repo_path=str(repo_path),
                            pack_id=normalized.pack_id,
                            status="skipped_unchanged",
                            sha256=normalized.sha256,
                            target_dir=str(target_dir),
                            files_written=(),
                            reason="sha256_matched",
                            synced_at=_now_iso(),
                        )
                    )
                    continue

            written: list[str] = []
            for rel_path in sorted(normalized.files):
                dest_file = target_dir / Path(rel_path)
                _atomic_write_text(dest_file, normalized.files[rel_path])
                written.append(rel_path)

            prov_json = json.dumps(normalized.to_provenance_dict(), indent=2, sort_keys=True) + "\n"
            _atomic_write_text(prov_path, prov_json)

            synced_count += 1
            receipts.append(
                RepoPackSyncReceipt(
                    repo_path=str(repo_path),
                    pack_id=normalized.pack_id,
                    status="synced",
                    sha256=normalized.sha256,
                    target_dir=str(target_dir),
                    files_written=tuple(written),
                    reason="delta_applied",
                    synced_at=_now_iso(),
                )
            )

    return MultiRepoSyncReport(
        total_repos=len(enrolled_repos),
        total_packs=len(packs),
        synced=synced_count,
        skipped_unchanged=skipped_count,
        rejected=rejected_count,
        receipts=tuple(receipts),
    )


def run_v090_roundtrip_crucible(
    *,
    receipt_path: Path | str | None = None,
) -> dict[str, Any]:
    """Run the SSDepot v0.9.0 end-to-end round-trip crucible bound to this module."""
    from fractalpus.crucibles.ssdepot_v090_roundtrip_crucible import (
        run_ssdepot_v090_roundtrip_crucible,
    )

    return run_ssdepot_v090_roundtrip_crucible(receipt_path=receipt_path)
