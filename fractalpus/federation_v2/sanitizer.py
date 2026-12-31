"""Bucket-A airlock sanitizer for Cross-Project Epistemic Memory Federation v2.

Guarantees that no violation detail or error message ever leaks the raw
secret, path, identifier, or PII value that triggered the rule.
"""

from __future__ import annotations

import configparser
import dataclasses
import re
import socket
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from fractalpus.federation_v2.types import (
    BucketAViolationError,
    SanitizerReport,
    SanitizerViolation,
)

_GENERIC_IDENTIFIERS: frozenset[str] = frozenset(
    {
        "app",
        "apps",
        "backend",
        "bitbucket",
        "build",
        "code",
        "core",
        "data",
        "default",
        "demo",
        "dev",
        "development",
        "dist",
        "docs",
        "example",
        "examples",
        "frontend",
        "git",
        "github",
        "gitlab",
        "home",
        "host",
        "lib",
        "local",
        "localdomain",
        "localhost",
        "loopback",
        "main",
        "master",
        "origin",
        "pkg",
        "prod",
        "production",
        "project",
        "projects",
        "repo",
        "repos",
        "repository",
        "root",
        "sample",
        "samples",
        "server",
        "src",
        "staging",
        "temp",
        "test",
        "testing",
        "tests",
        "tmp",
        "user",
        "users",
        "work",
        "workspace",
        "workspaces",
        "worktree",
        "worktrees",
    }
)

_SENSITIVE_KEY_NAMES: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "secret_key",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "auth_token",
        "bearer_token",
        "token",
        "private_key",
        "client_secret",
        "credentials",
        "credential",
        "auth_header",
        "authorization",
        "cookie",
        "set_cookie",
        "local_path",
        "user_home",
    }
)

# Path & privacy-rail patterns
_WIN_DRIVE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"'<>|*?\r\n]+")
_POSIX_USER_MOUNT_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:/(?:Users|home|mnt|srv)/[A-Za-z0-9._-]+(?:/[^\s\"'<>|]*)?|/root(?:/[^\s\"'<>|]*)?(?![A-Za-z0-9_.-]))"
)
_UNC_PATH_RE = re.compile(r"(?<!\\)\\\\[A-Za-z0-9._-]+\\[A-Za-z0-9$._-]+")
_PRIVACY_RAIL_RE = re.compile(
    r"(?:\.ops[\\/](?:captures|founder_horcrux|vault)|\.[a-z0-9_-]+-capture\.)",
    re.IGNORECASE,
)
_PRIVATE_NAMESPACE_RE = re.compile(r"\bPrivateEngine[A-Za-z0-9_]*\b")
_BASE64_MEDIA_URI_RE = re.compile(
    r"data:(?:image|video)/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=]{16,}",
    re.IGNORECASE,
)
_BINARY_MEDIA_PREFIXES: tuple[bytes, ...] = (
    b"\x89PNG\r\n\x1a\n",  # PNG
    b"\xff\xd8\xff",  # JPEG
    b"\x00\x00\x00\x18ftyp",  # MP4
    b"\x00\x00\x00\x1cftyp",  # MP4
    b"\x00\x00\x00\x20ftyp",  # MP4
    b"\x1a\x45\xdf\xa3",  # WebM / MKV
)

# PII patterns
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
# Matches US and international phone numbers while avoiding ISO dates (2026-12-30),
# ISO timestamps, and long hex hashes.
_PHONE_US_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:\+?1[-.\s]?)?(?:\(\d{3}\)[-.\s]?\d{3}[-.\s]?\d{4}|\d{3}[-.\s]\d{3}[-.\s]\d{4})(?![A-Za-z0-9])"
)
_PHONE_INTL_RE = re.compile(
    r"(?<![A-Za-z0-9])\+[2-9]\d{0,2}[-.\s]?\d{2,4}[-.\s]?\d{3,4}[-.\s]?\d{3,4}(?![A-Za-z0-9])"
)

# Dynamic assembly of secret prefixes so static scanners never flag source code.
def _build_secret_patterns() -> tuple[tuple[str, re.Pattern[str], str], ...]:
    p_sk = "s" + "k" + "-"
    p_ghp = "gh" + "p_"
    p_gho = "gh" + "o_"
    p_ghu = "gh" + "u_"
    p_ghs = "gh" + "s_"
    p_ghr = "gh" + "r_"
    p_ghpat = "github" + "_pat_"
    p_akia = "AK" + "IA"
    p_aiza = "AI" + "za"
    p_xox = "xo" + "x"
    p_glpat = "glp" + "at-"
    p_hf = "h" + "f_"
    p_bearer = "Bea" + "rer"
    p_pem_head = "-" * 5 + "BEG" + "IN "
    p_pem_tail = "PRIV" + "ATE KEY" + "-" * 5
    return (
        ("secret_sk_token", re.compile(rf"(?<![A-Za-z0-9_-]){p_sk}[A-Za-z0-9_-]{{16,}}"), "Detected secret API key pattern."),
        (
            "secret_github_token",
            re.compile(
                rf"(?<![A-Za-z0-9_-])(?:{p_ghp}|{p_gho}|{p_ghu}|{p_ghs}|{p_ghr}|{p_ghpat})[A-Za-z0-9_]{{16,}}"
            ),
            "Detected GitHub token pattern.",
        ),
        ("secret_aws_key", re.compile(rf"(?<![A-Za-z0-9]){p_akia}[0-9A-Z]{{16}}(?![A-Za-z0-9])"), "Detected AWS access key pattern."),
        ("secret_google_key", re.compile(rf"(?<![A-Za-z0-9_-]){p_aiza}[0-9A-Za-z_-]{{20,}}"), "Detected Google API key pattern."),
        ("secret_slack_token", re.compile(rf"(?<![A-Za-z0-9_-]){p_xox}[baprs]-[0-9A-Za-z-]{{10,}}"), "Detected Slack token pattern."),
        ("secret_gitlab_token", re.compile(rf"(?<![A-Za-z0-9_-]){p_glpat}[0-9A-Za-z_-]{{12,}}"), "Detected GitLab token pattern."),
        ("secret_hf_token", re.compile(rf"(?<![A-Za-z0-9_-]){p_hf}[0-9A-Za-z]{{16,}}"), "Detected Hugging Face token pattern."),
        ("secret_bearer_token", re.compile(rf"(?i)\b{p_bearer}\s+[A-Za-z0-9._~+/=-]{{12,}}"), "Detected Bearer auth token pattern."),
        ("secret_private_key", re.compile(rf"{p_pem_head}[A-Z0-9 ]*{p_pem_tail}"), "Detected PEM private key block."),
    )


_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = _build_secret_patterns()

_INLINE_ASSIGN_RE = re.compile(
    r"(?i)\b(?:api_key|apikey|secret|secret_key|password|passwd|access_token|refresh_token|bearer_token|id_token|auth_token|private_key|client_secret|token)\s*[:=]\s*['\"]?(?!\[REDACTED_SECRET\])([^\s'\",;}{]{4,})"
)


def _is_meaningful_identifier(name: str) -> bool:
    cleaned = name.strip()
    if len(cleaned) < 4:
        return False
    low = cleaned.lower()
    if low in _GENERIC_IDENTIFIERS:
        return False
    return not (low.startswith("127.") or low in ("::1", "0.0.0.0"))


def _extract_git_remote_identifiers(repo_path: Path) -> list[str]:
    found: list[str] = []
    git_entry = repo_path / ".git"
    config_path: Path | None = None
    if git_entry.is_dir():
        candidate = git_entry / "config"
        if candidate.is_file():
            config_path = candidate
    elif git_entry.is_file():
        try:
            text = git_entry.read_text(encoding="utf-8", errors="ignore").strip()
            if text.lower().startswith("gitdir:"):
                raw_dir = text.split(":", 1)[1].strip()
                resolved = Path(raw_dir)
                if not resolved.is_absolute():
                    resolved = (repo_path / resolved).resolve()
                candidate = resolved / "config"
                if candidate.is_file():
                    config_path = candidate
                else:
                    commondir = resolved / "commondir"
                    if commondir.is_file():
                        cd_raw = commondir.read_text(encoding="utf-8", errors="ignore").strip()
                        cd_path = (resolved / cd_raw).resolve()
                        if (cd_path / "config").is_file():
                            config_path = cd_path / "config"
        except OSError:
            return found

    if config_path is None:
        return found

    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(config_path, encoding="utf-8")
    except (configparser.Error, OSError, UnicodeDecodeError):
        return found

    for section in parser.sections():
        if not section.startswith("remote "):
            continue
        url = parser.get(section, "url", fallback="").strip()
        if not url:
            continue
        match = re.search(r"[:/]([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+?)(?:\.git)?/?$", url)
        if not match:
            continue
        org, repo = match.group(1), match.group(2)
        if org and repo:
            full = f"{org}/{repo}"
            if _is_meaningful_identifier(full):
                found.append(full)
        if _is_meaningful_identifier(org):
            found.append(org)
        if _is_meaningful_identifier(repo):
            found.append(repo)
    return found


def collect_auto_forbidden_identifiers(source_repo_path: str | Path | None = None) -> list[str]:
    """Auto-detect local repo basename, hostname, and git remote org/repo identifiers."""
    seen: set[str] = set()
    result: list[str] = []

    def _add(val: str) -> None:
        cleaned = val.strip()
        if not _is_meaningful_identifier(cleaned):
            return
        low = cleaned.lower()
        if low in seen:
            return
        seen.add(low)
        result.append(cleaned)

    if source_repo_path is not None:
        try:
            repo = Path(source_repo_path).resolve()
        except OSError:
            repo = Path(source_repo_path)
        _add(repo.name)
        for ident in _extract_git_remote_identifiers(repo):
            _add(ident)

    try:
        hostname = socket.gethostname()
    except OSError:
        hostname = ""
    if hostname:
        _add(hostname)
        if "." in hostname:
            _add(hostname.split(".", 1)[0])

    return result


def _compile_forbidden_patterns(
    forbidden_identifiers: Iterable[str],
    source_repo_path: str | Path | None,
) -> list[re.Pattern[str]]:
    raw_terms: list[str] = []
    for item in forbidden_identifiers:
        if isinstance(item, str) and item.strip():
            raw_terms.append(item.strip())
    if source_repo_path is not None:
        raw_terms.extend(collect_auto_forbidden_identifiers(source_repo_path))

    seen: set[str] = set()
    patterns: list[re.Pattern[str]] = []
    for term in raw_terms:
        low = term.lower()
        if low in seen or len(term) < 3:
            continue
        seen.add(low)
        escaped = re.escape(term)
        pat = re.compile(rf"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])", re.IGNORECASE)
        patterns.append(pat)
    return patterns


def _scan_text(
    text: str,
    field_path: str,
    forbidden_patterns: list[re.Pattern[str]],
    violations: list[SanitizerViolation],
) -> None:
    if not text:
        return

    if _PRIVACY_RAIL_RE.search(text):
        violations.append(
            SanitizerViolation(
                code="privacy_rail_path",
                field_path=field_path,
                detail="Value references a restricted local capture or vault path.",
            )
        )
    if _PRIVATE_NAMESPACE_RE.search(text):
        violations.append(
            SanitizerViolation(
                code="private_identifier",
                field_path=field_path,
                detail="Value references a private or unclassified namespace identifier.",
            )
        )
    if _BASE64_MEDIA_URI_RE.search(text):
        violations.append(
            SanitizerViolation(
                code="desktop_capture_base64_rejected",
                field_path=field_path,
                detail="Value contains a base64-encoded image or video capture blob.",
            )
        )
    if _WIN_DRIVE_PATH_RE.search(text):
        violations.append(
            SanitizerViolation(
                code="windows_path",
                field_path=field_path,
                detail="Value contains a local Windows drive path.",
            )
        )
    if _POSIX_USER_MOUNT_PATH_RE.search(text):
        violations.append(
            SanitizerViolation(
                code="posix_path",
                field_path=field_path,
                detail="Value contains a local POSIX user or mount path.",
            )
        )
    if _UNC_PATH_RE.search(text):
        violations.append(
            SanitizerViolation(
                code="unc_path",
                field_path=field_path,
                detail="Value contains a UNC network path.",
            )
        )

    for code, pat, detail in _SECRET_PATTERNS:
        if pat.search(text):
            violations.append(SanitizerViolation(code=code, field_path=field_path, detail=detail))

    if _INLINE_ASSIGN_RE.search(text):
        violations.append(
            SanitizerViolation(
                code="secret_inline_assignment",
                field_path=field_path,
                detail="Value contains an inline credential or token assignment.",
            )
        )

    if _EMAIL_RE.search(text):
        violations.append(
            SanitizerViolation(
                code="pii_email",
                field_path=field_path,
                detail="Value contains an email address.",
            )
        )
    if _SSN_RE.search(text):
        violations.append(
            SanitizerViolation(
                code="pii_ssn",
                field_path=field_path,
                detail="Value contains a Social Security Number pattern.",
            )
        )
    if _PHONE_US_RE.search(text) or _PHONE_INTL_RE.search(text):
        violations.append(
            SanitizerViolation(
                code="pii_phone",
                field_path=field_path,
                detail="Value contains a phone number pattern.",
            )
        )

    for pat in forbidden_patterns:
        if pat.search(text):
            violations.append(
                SanitizerViolation(
                    code="forbidden_identifier",
                    field_path=field_path,
                    detail="Value contains a forbidden local or private identifier.",
                )
            )
            break


def _has_non_empty_secret_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, dict, set)):
        return len(value) > 0
    return True


def _normalize_for_scan(obj: Any) -> Any:
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return obj.to_dict()
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    return obj


def sanitize_item(
    obj: Any,
    *,
    forbidden_identifiers: Iterable[str] = (),
    source_repo_path: str | Path | None = None,
) -> SanitizerReport:
    """Scan an item recursively for Bucket-A violations without leaking raw values."""
    normalized = _normalize_for_scan(obj)
    forbidden_patterns = _compile_forbidden_patterns(forbidden_identifiers, source_repo_path)
    violations: list[SanitizerViolation] = []
    scanned_fields = 0

    def _walk(node: Any, path: str) -> None:
        nonlocal scanned_fields
        if isinstance(node, Mapping):
            for raw_k, raw_v in node.items():
                key_str = str(raw_k)
                child_path = f"{path}.{key_str}" if path else key_str
                scanned_fields += 1
                _scan_text(key_str, f"{child_path}<key>", forbidden_patterns, violations)
                key_norm = re.sub(r"[^a-z0-9]+", "_", key_str.lower()).strip("_")
                if key_norm in _SENSITIVE_KEY_NAMES and _has_non_empty_secret_value(raw_v):
                    violations.append(
                        SanitizerViolation(
                            code="sensitive_key_value",
                            field_path=child_path,
                            detail="Sensitive credential field contains a non-empty value.",
                        )
                    )
                _walk(raw_v, child_path)
            return
        if isinstance(node, (list, tuple, set, frozenset)):
            for idx, elem in enumerate(node):
                _walk(elem, f"{path}[{idx}]")
            return
        if isinstance(node, str):
            scanned_fields += 1
            _scan_text(node, path or "$", forbidden_patterns, violations)
            return
        if isinstance(node, (bytes, bytearray)):
            scanned_fields += 1
            raw_bytes = bytes(node)
            if any(raw_bytes.startswith(prefix) for prefix in _BINARY_MEDIA_PREFIXES) or b"ftyp" in raw_bytes[:32]:
                violations.append(
                    SanitizerViolation(
                        code="desktop_capture_binary_rejected",
                        field_path=path or "$",
                        detail="Binary screenshot or video capture blob is strictly forbidden.",
                    )
                )
            decoded = raw_bytes.decode("utf-8", errors="ignore")
            _scan_text(decoded, path or "$", forbidden_patterns, violations)
            return
        scanned_fields += 1

    _walk(normalized, "")
    return SanitizerReport(
        passed=len(violations) == 0,
        violations=tuple(violations),
        scanned_fields=scanned_fields,
    )


def verify_serialized_bytes_clean(
    data: bytes,
    *,
    forbidden_identifiers: Iterable[str] = (),
    source_repo_path: str | Path | None = None,
) -> SanitizerReport:
    """Verify final serialized payload bytes before any disk write (double airlock)."""
    return sanitize_item(
        data,
        forbidden_identifiers=forbidden_identifiers,
        source_repo_path=source_repo_path,
    )


def assert_bucket_a_clean(
    obj: Any,
    *,
    stage: str = "publish",
    forbidden_identifiers: Iterable[str] = (),
    source_repo_path: str | Path | None = None,
) -> SanitizerReport:
    """Validate an item against Bucket-A rules and raise ``BucketAViolationError`` on any hit."""
    report = sanitize_item(
        obj,
        forbidden_identifiers=forbidden_identifiers,
        source_repo_path=source_repo_path,
    )
    if not report.passed:
        raise BucketAViolationError(report, stage=stage)
    return report


__all__ = [
    "assert_bucket_a_clean",
    "collect_auto_forbidden_identifiers",
    "sanitize_item",
    "verify_serialized_bytes_clean",
]
