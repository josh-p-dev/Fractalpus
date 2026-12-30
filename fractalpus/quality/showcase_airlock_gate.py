"""Public-showcase airlock gate for Fractalpus artifacts and telemetry bundles.

Enforces four fail-closed detection categories using pure Python stdlib only:
- secret_leak: API tokens, private keys, and high-signal credential assignments.
- local_path_leak: Machine-local home/user directories and private capture folders.
- private_capture_leak: Capture filenames, capture directories, and binary media
  assets unless explicitly allowlisted with a matching SHA-256 digest.
- unverified_live_claim: Live-verification assertions without a valid
  cryptographic receipt matching the referenced artifact bytes.

All text scanning streams line-by-line without truncating file counts, depths,
or byte sizes.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_PLACEHOLDER_SIGNATURES = frozenset(
    {"", "todo", "mock", "none", "stub", "placeholder", "0" * 64}
)

_ALLOWED_PATH_PLACEHOLDERS = frozenset(
    {
        "user",
        "username",
        "name",
        "you",
        "your-user",
        "your_user",
        "yourname",
        "runner",
        "runneradmin",
        "example",
    }
)

_ASSIGNMENT_PLACEHOLDER_FRAGMENTS = (
    "placeholder",
    "example",
    "dummy",
    "changeme",
    "your_",
    "redacted",
    "<",
)

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "secret_prefixed_key",
        re.compile(r"\bsk-(?:proj-|ant-|or-v1-|live_|test_)?[A-Za-z0-9_-]{16,}"),
    ),
    (
        "secret_github_token",
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"),
    ),
    (
        "secret_github_pat",
        re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    ),
    (
        "secret_aws_access_key",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    ),
    (
        "secret_google_api_key",
        re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    ),
    (
        "secret_slack_token",
        re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}"),
    ),
    (
        "secret_pem_private_key",
        re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"),
    ),
)

_SECRET_ASSIGNMENT_RE = re.compile(
    r"""(?i)\b(?:api_key|secret_key|access_token|auth_token|private_key)\s*[:=]\s*["']?([A-Za-z0-9_./+=-]{16,})["']?"""
)

_WIN_BS_USER_RE = re.compile(r"[A-Za-z]:\\Users\\([A-Za-z0-9._-]+)")
_WIN_FS_USER_RE = re.compile(r"[A-Za-z]:/Users/([A-Za-z0-9._-]+)")
_MAC_USER_RE = re.compile(r"(?<![A-Za-z0-9_])/Users/([A-Za-z0-9._-]+)")
_LINUX_USER_RE = re.compile(r"(?<![A-Za-z0-9_])/home/([A-Za-z0-9._-]+)")
_PRIVATE_PATH_RE = re.compile(
    r"(?i)(?:\.ops[\\/]+captures[\\/]|AppData[\\/]+(?:Local|Roaming)[\\/])"
)

_CAPTURE_FILENAME_RE = re.compile(
    r"(?i)(?:desktop|screen|raw_desktop|private)_capture"
)
_BINARY_MEDIA_EXTENSIONS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".bmp",
        ".mp4",
        ".mov",
        ".mkv",
        ".avi",
        ".webm",
    }
)
_TEXT_LIVE_CLAIM_RE = re.compile(
    r"(?i)(?:\blive_verified\s*:\s*true\b|\bstatus\s*:\s*live_verified\b|\[live_verified\]|\*\*live_verified\*\*)"
)


@dataclass(frozen=True)
class AirlockFinding:
    """Single airlock finding emitted with redacted preview text."""

    category: str
    path: str
    line: int | None
    rule_id: str
    message: str
    redacted_preview: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "path": self.path,
            "line": self.line,
            "rule_id": self.rule_id,
            "message": self.message,
            "redacted_preview": self.redacted_preview,
        }


@dataclass(frozen=True)
class AirlockReport:
    """Aggregated result of scanning one or more showcase targets."""

    passed: bool
    scanned_files: int
    scanned_bytes: int
    findings: list[AirlockFinding]
    targets: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "scanned_files": self.scanned_files,
            "scanned_bytes": self.scanned_bytes,
            "findings": [item.to_dict() for item in self.findings],
            "targets": list(self.targets),
        }


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _secret_redaction_token(raw_value: str) -> str:
    digest = hashlib.sha256(raw_value.encode("utf-8", errors="replace")).hexdigest()[:8]
    return f"<REDACTED:secret_leak:{digest}>"


def _canonical_signing_message(
    algorithm: str,
    timestamp: str,
    command: str,
    sha256_hex: str,
) -> bytes:
    return f"{algorithm}|{timestamp}|{command}|{sha256_hex}".encode()


def build_cryptographic_receipt(
    payload_bytes: bytes,
    *,
    command: str,
    timestamp: str | None = None,
    hmac_key: bytes | None = None,
) -> dict[str, Any]:
    """Build a verifiable cryptographic receipt for artifact payload bytes."""
    sha256_hex = _sha256_hex(payload_bytes)
    ts = (
        timestamp
        if timestamp is not None
        else datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    )
    algorithm = "hmac-sha256" if hmac_key is not None else "sha256-attestation"
    signing_msg = _canonical_signing_message(algorithm, ts, command, sha256_hex)
    if hmac_key is not None:
        signature = hmac.new(hmac_key, signing_msg, hashlib.sha256).hexdigest()
    else:
        signature = hashlib.sha256(signing_msg).hexdigest()
    return {
        "sha256": sha256_hex,
        "timestamp": ts,
        "command": command,
        "algorithm": algorithm,
        "signature": signature,
    }


def verify_cryptographic_receipt(
    receipt: Mapping[str, Any],
    *,
    payload_bytes: bytes | None = None,
    hmac_key: bytes | None = None,
) -> tuple[bool, str]:
    """Verify a cryptographic receipt and fail closed on any missing or invalid field."""
    if not isinstance(receipt, Mapping):
        return False, "receipt is not a mapping"

    sha256_val = receipt.get("sha256")
    if not isinstance(sha256_val, str) or not _HEX64_RE.fullmatch(sha256_val.strip()):
        return False, "missing or invalid sha256 digest"
    sha256_hex = sha256_val.strip().lower()

    sig_val = receipt.get("signature")
    if not isinstance(sig_val, str):
        return False, "missing signature"
    sig_clean = sig_val.strip().lower()
    if sig_clean in _PLACEHOLDER_SIGNATURES or not _HEX64_RE.fullmatch(sig_clean):
        return False, "missing, placeholder, or invalid signature"

    timestamp = receipt.get("timestamp")
    if not isinstance(timestamp, str) or not timestamp.strip():
        return False, "missing or empty timestamp"
    timestamp = timestamp.strip()

    command = receipt.get("command")
    if not isinstance(command, str) or not command.strip():
        return False, "missing or empty command"
    command = command.strip()

    if payload_bytes is not None:
        actual_sha256 = _sha256_hex(payload_bytes)
        if not hmac.compare_digest(actual_sha256, sha256_hex):
            return False, "payload sha256 mismatch"

    raw_algorithm = receipt.get("algorithm")
    if raw_algorithm is None or (isinstance(raw_algorithm, str) and not raw_algorithm.strip()):
        algorithm = "hmac-sha256" if hmac_key is not None else "sha256-attestation"
    elif isinstance(raw_algorithm, str):
        algorithm = raw_algorithm.strip()
    else:
        return False, "invalid algorithm"

    signing_msg = _canonical_signing_message(algorithm, timestamp, command, sha256_hex)

    if algorithm == "hmac-sha256":
        if hmac_key is None:
            return False, "hmac_key required for hmac-sha256 receipt"
        expected_sig = hmac.new(hmac_key, signing_msg, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_sig, sig_clean):
            return False, "hmac-sha256 signature mismatch"
        return True, "ok"

    if algorithm == "sha256-attestation":
        if hmac_key is not None:
            return False, "hmac-sha256 receipt required when hmac_key is provided"
        expected_sig = hashlib.sha256(signing_msg).hexdigest()
        if not hmac.compare_digest(expected_sig, sig_clean):
            return False, "sha256-attestation signature mismatch"
        return True, "ok"

    return False, f"unknown algorithm: {algorithm}"


def _load_allow_asset_manifest(
    manifest_path: str | Path | None,
    findings: list[AirlockFinding],
) -> dict[str, str]:
    if manifest_path is None:
        return {}
    path = Path(manifest_path)
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except OSError as exc:
        findings.append(
            AirlockFinding(
                category="malformed_manifest",
                path=str(path),
                line=None,
                rule_id="manifest_unreadable",
                message=f"Could not read allow_asset_manifest: {exc}",
                redacted_preview="<REDACTED:manifest_error>",
            )
        )
        return {}
    except json.JSONDecodeError as exc:
        findings.append(
            AirlockFinding(
                category="malformed_manifest",
                path=str(path),
                line=exc.lineno,
                rule_id="manifest_invalid_json",
                message=f"Malformed JSON in allow_asset_manifest: {exc.msg}",
                redacted_preview="<REDACTED:manifest_error>",
            )
        )
        return {}

    if not isinstance(data, dict):
        findings.append(
            AirlockFinding(
                category="malformed_manifest",
                path=str(path),
                line=None,
                rule_id="manifest_not_object",
                message="allow_asset_manifest must be a JSON object.",
                redacted_preview="<REDACTED:manifest_error>",
            )
        )
        return {}

    assets_obj = data.get("assets") if isinstance(data.get("assets"), dict) else data
    manifest: dict[str, str] = {}
    for key, val in assets_obj.items():
        if not isinstance(key, str) or not isinstance(val, str) or not _HEX64_RE.fullmatch(val.strip()):
            findings.append(
                AirlockFinding(
                    category="malformed_manifest",
                    path=str(path),
                    line=None,
                    rule_id="manifest_invalid_entry",
                    message=f"Invalid manifest entry for '{key}'; expected 64-hex sha256 string.",
                    redacted_preview="<REDACTED:manifest_error>",
                )
            )
            continue
        manifest[key.replace("\\", "/").lstrip("./")] = val.strip().lower()
    return manifest


def _is_binary_media_magic(header: bytes) -> bool:
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if header.startswith(b"\xff\xd8\xff"):
        return True
    if len(header) >= 8 and header[4:8] == b"ftyp":
        return True
    return header.startswith(b"\x1a\x45\xdf\xa3")


def _is_capture_path(file_path: Path, rel_posix: str) -> bool:
    name = file_path.name
    if ".gh-capture." in name.lower():
        return True
    if _CAPTURE_FILENAME_RE.search(name):
        return True
    parts_lower = [p.lower() for p in Path(rel_posix).parts[:-1]]
    for idx, part in enumerate(parts_lower):
        if part == "captures":
            return True
        if part == ".ops" and idx + 1 < len(parts_lower) and parts_lower[idx + 1] == "captures":
            return True
    return False


def _is_allowlisted_asset(
    file_path: Path,
    rel_posix: str,
    manifest: Mapping[str, str],
) -> bool:
    if not manifest:
        return False
    expected = manifest.get(rel_posix.lstrip("./"))
    if expected is None:
        expected = manifest.get(file_path.name)
    if expected is None:
        return False
    try:
        actual = _sha256_file(file_path)
    except OSError:
        return False
    return hmac.compare_digest(actual, expected)


def _scan_text_line_for_secrets_and_paths(
    line: str,
    line_no: int,
    file_path_str: str,
    findings: list[AirlockFinding],
) -> None:
    for rule_id, pattern in _SECRET_PATTERNS:
        for match in pattern.finditer(line):
            findings.append(
                AirlockFinding(
                    category="secret_leak",
                    path=file_path_str,
                    line=line_no,
                    rule_id=rule_id,
                    message=f"Detected potential secret matching {rule_id}.",
                    redacted_preview=_secret_redaction_token(match.group(0)),
                )
            )

    for match in _SECRET_ASSIGNMENT_RE.finditer(line):
        value = match.group(1)
        lower_val = value.lower()
        if any(frag in lower_val for frag in _ASSIGNMENT_PLACEHOLDER_FRAGMENTS):
            continue
        findings.append(
            AirlockFinding(
                category="secret_leak",
                path=file_path_str,
                line=line_no,
                rule_id="secret_assignment",
                message="Detected high-signal credential assignment.",
                redacted_preview=_secret_redaction_token(value),
            )
        )

    for rule_id, pattern in (
        ("local_path_windows_bs", _WIN_BS_USER_RE),
        ("local_path_windows_fs", _WIN_FS_USER_RE),
        ("local_path_macos", _MAC_USER_RE),
        ("local_path_linux", _LINUX_USER_RE),
    ):
        for match in pattern.finditer(line):
            username = match.group(1)
            if username.lower() in _ALLOWED_PATH_PLACEHOLDERS:
                continue
            findings.append(
                AirlockFinding(
                    category="local_path_leak",
                    path=file_path_str,
                    line=line_no,
                    rule_id=rule_id,
                    message=f"Detected machine-local user path ({rule_id}).",
                    redacted_preview="<REDACTED:local_path_leak>",
                )
            )

    if _PRIVATE_PATH_RE.search(line):
        findings.append(
            AirlockFinding(
                category="local_path_leak",
                path=file_path_str,
                line=line_no,
                rule_id="local_path_private_dir",
                message="Detected private capture or AppData directory path.",
                redacted_preview="<REDACTED:local_path_leak>",
            )
        )


def _load_sidecar_receipt(
    file_path: Path,
    *,
    allow_dir_receipt: bool = False,
) -> Mapping[str, Any] | None:
    candidates = [Path(f"{file_path}.receipt.json")]
    if allow_dir_receipt:
        candidates.append(file_path.parent / "receipt.json")
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            loaded = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(loaded, Mapping):
            return loaded
    return None


def _is_live_verified_dict(obj: Mapping[str, Any]) -> bool:
    if obj.get("live_verified") is True:
        return True
    for key in ("status", "verification_level"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip().lower() == "live_verified":
            return True
    return False


def _verify_live_claim_dict(
    obj: Mapping[str, Any],
    *,
    fallback_receipt: Mapping[str, Any] | None,
    file_path: Path,
    target_root: Path,
    hmac_key: bytes | None,
) -> tuple[bool, str]:
    receipt = obj.get("cryptographic_receipt")
    if not isinstance(receipt, Mapping):
        receipt = obj.get("receipt")
    used_sidecar = False
    if not isinstance(receipt, Mapping):
        if isinstance(fallback_receipt, Mapping):
            receipt = fallback_receipt
            used_sidecar = True
        else:
            return False, "missing cryptographic_receipt for live_verified claim"

    artifact_path_raw = receipt.get("artifact_path") or obj.get("artifact_path")
    payload_bytes: bytes | None = None
    if isinstance(artifact_path_raw, str) and artifact_path_raw.strip():
        raw_p = Path(artifact_path_raw.strip())
        resolved = raw_p
        if not raw_p.is_absolute():
            candidate_parent = file_path.parent / raw_p
            candidate_root = target_root / raw_p
            resolved = candidate_parent if candidate_parent.is_file() else candidate_root
        if not resolved.is_file():
            return False, f"referenced artifact_path not found: {artifact_path_raw}"
        try:
            payload_bytes = resolved.read_bytes()
        except OSError as exc:
            return False, f"could not read referenced artifact_path: {exc}"
    elif used_sidecar:
        try:
            payload_bytes = file_path.read_bytes()
        except OSError as exc:
            return False, f"could not read file for sidecar receipt check: {exc}"

    return verify_cryptographic_receipt(
        receipt,
        payload_bytes=payload_bytes,
        hmac_key=hmac_key,
    )


def _walk_json_for_live_claims(
    node: Any,
    *,
    top_level_receipt: Mapping[str, Any] | None,
    sidecar_receipt: Mapping[str, Any] | None,
    file_path: Path,
    target_root: Path,
    hmac_key: bytes | None,
    line_no: int | None,
    findings: list[AirlockFinding],
) -> None:
    if isinstance(node, dict):
        if _is_live_verified_dict(node):
            fallback = top_level_receipt if isinstance(top_level_receipt, Mapping) else sidecar_receipt
            ok, reason = _verify_live_claim_dict(
                node,
                fallback_receipt=fallback,
                file_path=file_path,
                target_root=target_root,
                hmac_key=hmac_key,
            )
            if not ok:
                findings.append(
                    AirlockFinding(
                        category="unverified_live_claim",
                        path=str(file_path),
                        line=line_no,
                        rule_id="unverified_live_claim_json",
                        message=f"live_verified claim failed receipt verification: {reason}",
                        redacted_preview="<REDACTED:unverified_live_claim>",
                    )
                )
        for val in node.values():
            _walk_json_for_live_claims(
                val,
                top_level_receipt=top_level_receipt,
                sidecar_receipt=sidecar_receipt,
                file_path=file_path,
                target_root=target_root,
                hmac_key=hmac_key,
                line_no=line_no,
                findings=findings,
            )
    elif isinstance(node, list):
        for item in node:
            _walk_json_for_live_claims(
                item,
                top_level_receipt=top_level_receipt,
                sidecar_receipt=sidecar_receipt,
                file_path=file_path,
                target_root=target_root,
                hmac_key=hmac_key,
                line_no=line_no,
                findings=findings,
            )


def _scan_single_file(
    file_path: Path,
    target_root: Path,
    *,
    hmac_key: bytes | None,
    manifest: Mapping[str, str],
    findings: list[AirlockFinding],
) -> int:
    try:
        file_size = file_path.stat().st_size
    except OSError as exc:
        findings.append(
            AirlockFinding(
                category="unreadable_file",
                path=str(file_path),
                line=None,
                rule_id="file_stat_error",
                message=f"Could not stat file: {exc}",
                redacted_preview="<REDACTED:unreadable_file>",
            )
        )
        return 0

    try:
        rel_posix = file_path.relative_to(target_root).as_posix()
    except ValueError:
        rel_posix = file_path.name

    try:
        with file_path.open("rb") as fh:
            header = fh.read(16)
    except OSError as exc:
        findings.append(
            AirlockFinding(
                category="unreadable_file",
                path=str(file_path),
                line=None,
                rule_id="file_open_error",
                message=f"Could not read file header: {exc}",
                redacted_preview="<REDACTED:unreadable_file>",
            )
        )
        return 0

    is_capture = _is_capture_path(file_path, rel_posix)
    is_media_ext = file_path.suffix.lower() in _BINARY_MEDIA_EXTENSIONS
    is_media_magic = _is_binary_media_magic(header)

    if is_capture or is_media_ext or is_media_magic:
        if not _is_allowlisted_asset(file_path, rel_posix, manifest):
            findings.append(
                AirlockFinding(
                    category="private_capture_leak",
                    path=str(file_path),
                    line=None,
                    rule_id="private_capture_or_media",
                    message=(
                        "Detected private capture or binary media asset without matching "
                        "SHA-256 entry in allow_asset_manifest."
                    ),
                    redacted_preview="<REDACTED:private_capture_leak>",
                )
            )
        if is_media_ext or is_media_magic:
            return file_size

    suffix = file_path.suffix.lower()
    is_text_claim_file = suffix in {".md", ".txt"}
    saw_text_live_claim_line: int | None = None

    try:
        with file_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line_no, line in enumerate(fh, start=1):
                _scan_text_line_for_secrets_and_paths(
                    line,
                    line_no,
                    str(file_path),
                    findings,
                )
                if (
                    is_text_claim_file
                    and saw_text_live_claim_line is None
                    and _TEXT_LIVE_CLAIM_RE.search(line)
                ):
                    saw_text_live_claim_line = line_no
    except OSError as exc:
        findings.append(
            AirlockFinding(
                category="unreadable_file",
                path=str(file_path),
                line=None,
                rule_id="file_read_error",
                message=f"Could not stream file text: {exc}",
                redacted_preview="<REDACTED:unreadable_file>",
            )
        )
        return 0

    if suffix == ".json":
        try:
            data = json.loads(file_path.read_text(encoding="utf-8"))
        except OSError as exc:
            findings.append(
                AirlockFinding(
                    category="unreadable_file",
                    path=str(file_path),
                    line=None,
                    rule_id="json_read_error",
                    message=f"Could not read JSON file: {exc}",
                    redacted_preview="<REDACTED:unreadable_file>",
                )
            )
        except json.JSONDecodeError as exc:
            findings.append(
                AirlockFinding(
                    category="malformed_json",
                    path=str(file_path),
                    line=exc.lineno,
                    rule_id="malformed_json",
                    message=f"Malformed JSON: {exc.msg}",
                    redacted_preview="<REDACTED:malformed_json>",
                )
            )
        else:
            top_receipt: Mapping[str, Any] | None = None
            if isinstance(data, dict):
                candidate = data.get("cryptographic_receipt")
                if not isinstance(candidate, Mapping):
                    candidate = data.get("receipt")
                if isinstance(candidate, Mapping):
                    top_receipt = candidate
            sidecar = _load_sidecar_receipt(file_path, allow_dir_receipt=False)
            _walk_json_for_live_claims(
                data,
                top_level_receipt=top_receipt,
                sidecar_receipt=sidecar,
                file_path=file_path,
                target_root=target_root,
                hmac_key=hmac_key,
                line_no=None,
                findings=findings,
            )
    elif suffix == ".jsonl":
        sidecar = _load_sidecar_receipt(file_path, allow_dir_receipt=False)
        try:
            with file_path.open("r", encoding="utf-8") as fh:
                for line_no, raw_line in enumerate(fh, start=1):
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    try:
                        record = json.loads(stripped)
                    except json.JSONDecodeError as exc:
                        findings.append(
                            AirlockFinding(
                                category="malformed_json",
                                path=str(file_path),
                                line=line_no,
                                rule_id="malformed_jsonl",
                                message=f"Malformed JSONL line: {exc.msg}",
                                redacted_preview="<REDACTED:malformed_json>",
                            )
                        )
                        continue
                    _walk_json_for_live_claims(
                        record,
                        top_level_receipt=None,
                        sidecar_receipt=sidecar,
                        file_path=file_path,
                        target_root=target_root,
                        hmac_key=hmac_key,
                        line_no=line_no,
                        findings=findings,
                    )
        except OSError as exc:
            findings.append(
                AirlockFinding(
                    category="unreadable_file",
                    path=str(file_path),
                    line=None,
                    rule_id="jsonl_read_error",
                    message=f"Could not read JSONL file: {exc}",
                    redacted_preview="<REDACTED:unreadable_file>",
                )
            )
    elif is_text_claim_file and saw_text_live_claim_line is not None:
        sidecar = _load_sidecar_receipt(file_path, allow_dir_receipt=True)
        if not isinstance(sidecar, Mapping):
            findings.append(
                AirlockFinding(
                    category="unverified_live_claim",
                    path=str(file_path),
                    line=saw_text_live_claim_line,
                    rule_id="unverified_live_claim_text",
                    message="live_verified assertion lacks a valid sidecar receipt.json.",
                    redacted_preview="<REDACTED:unverified_live_claim>",
                )
            )
        else:
            try:
                file_bytes = file_path.read_bytes()
            except OSError as exc:
                findings.append(
                    AirlockFinding(
                        category="unreadable_file",
                        path=str(file_path),
                        line=saw_text_live_claim_line,
                        rule_id="receipt_target_read_error",
                        message=f"Could not read file bytes for receipt verification: {exc}",
                        redacted_preview="<REDACTED:unreadable_file>",
                    )
                )
            else:
                ok, reason = verify_cryptographic_receipt(
                    sidecar,
                    payload_bytes=file_bytes,
                    hmac_key=hmac_key,
                )
                if not ok:
                    findings.append(
                        AirlockFinding(
                            category="unverified_live_claim",
                            path=str(file_path),
                            line=saw_text_live_claim_line,
                            rule_id="unverified_live_claim_text",
                            message=f"live_verified sidecar receipt failed verification: {reason}",
                            redacted_preview="<REDACTED:unverified_live_claim>",
                        )
                    )

    return file_size


def audit_paths(
    targets: Sequence[str | Path],
    *,
    hmac_key: bytes | None = None,
    allow_asset_manifest: str | Path | None = None,
) -> AirlockReport:
    """Audit one or more files or directories and return an AirlockReport."""
    findings: list[AirlockFinding] = []
    manifest = _load_allow_asset_manifest(allow_asset_manifest, findings)
    scanned_files = 0
    scanned_bytes = 0
    target_strs = [str(t) for t in targets]

    for raw_target in targets:
        target_path = Path(raw_target)
        if not target_path.exists():
            findings.append(
                AirlockFinding(
                    category="missing_target",
                    path=str(target_path),
                    line=None,
                    rule_id="missing_target",
                    message=f"Target does not exist: {target_path}",
                    redacted_preview="<REDACTED:missing_target>",
                )
            )
            continue

        if target_path.is_file():
            scanned_files += 1
            scanned_bytes += _scan_single_file(
                target_path,
                target_path.parent,
                hmac_key=hmac_key,
                manifest=manifest,
                findings=findings,
            )
            continue

        if target_path.is_dir():
            for file_path in sorted(p for p in target_path.rglob("*") if p.is_file()):
                scanned_files += 1
                scanned_bytes += _scan_single_file(
                    file_path,
                    target_path,
                    hmac_key=hmac_key,
                    manifest=manifest,
                    findings=findings,
                )

    return AirlockReport(
        passed=len(findings) == 0,
        scanned_files=scanned_files,
        scanned_bytes=scanned_bytes,
        findings=findings,
        targets=target_strs,
    )


def scan_showcase_bundle(
    target: str | Path,
    *,
    hmac_key: bytes | None = None,
    allow_asset_manifest: str | Path | None = None,
) -> AirlockReport:
    """Scan a single showcase bundle directory or file."""
    return audit_paths(
        [target],
        hmac_key=hmac_key,
        allow_asset_manifest=allow_asset_manifest,
    )


def format_report_text(report: AirlockReport) -> str:
    """Format an AirlockReport as concise, redacted human-readable text."""
    status = "PASS" if report.passed else "FAIL"
    lines = [
        (
            f"Airlock Gate: {status} "
            f"(scanned_files={report.scanned_files}, "
            f"scanned_bytes={report.scanned_bytes}, "
            f"findings={len(report.findings)})"
        )
    ]
    for finding in report.findings:
        loc = f"{finding.path}:{finding.line}" if finding.line is not None else finding.path
        lines.append(
            f"- [{finding.category}] {loc} ({finding.rule_id}): "
            f"{finding.message} | preview={finding.redacted_preview}"
        )
    return "\n".join(lines)
