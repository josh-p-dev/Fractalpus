"""Fail-closed System-0 secret and machine-local path airlock for Genius Capsules.

Enforces deterministic scanning and explicit opt-in redaction on both capsule
export and import:
- Secrets & credentials: API keys, GitHub/GitLab/HF/Slack tokens, AWS/Google
  keys, Bearer / Authorization headers, PEM private key blocks, .env secret
  assignments, and wallet/keystore references.
- Machine-local paths & usernames: Windows drive/user paths, UNC shares, POSIX
  home directories, active OS usernames in paths, and private internal paths.

Pure Python 3.10+ stdlib only. ``python -I`` safe, zero network calls.
"""

from __future__ import annotations

import contextlib
import copy
import getpass
import hashlib
import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

__all__ = [
    "REDACTED_PATH_TOKEN",
    "REDACTED_PII_TOKEN",
    "REDACTED_SECRET_TOKEN",
    "AirlockAuditReport",
    "AirlockFinding",
    "CapsuleAirlockError",
    "audit_capsule_airlock",
    "enforce_capsule_airlock",
    "redact_capsule_payload",
]

REDACTED_SECRET_TOKEN = "[REDACTED_SECRET]"
REDACTED_PATH_TOKEN = "[REDACTED_PATH]"
REDACTED_PII_TOKEN = "[REDACTED_PII]"

_REDACTED_MARKERS: frozenset[str] = frozenset(
    {
        REDACTED_SECRET_TOKEN,
        REDACTED_PATH_TOKEN,
        REDACTED_PII_TOKEN,
        "[REDACTED]",
    }
)

_PLACEHOLDER_USERS: frozenset[str] = frozenset(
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
    }
)

_SENSITIVE_KEY_NAMES: frozenset[str] = frozenset(
    {
        "api_key",
        "apikey",
        "secret",
        "secret_key",
        "token",
        "access_token",
        "auth_token",
        "authorization",
        "password",
        "passwd",
        "pwd",
        "private_key",
        "client_secret",
        "signing_key",
        "session_token",
        "wallet_key",
        "keystore_password",
        "seed_phrase",
        "mnemonic",
    }
)

_SENSITIVE_PII_KEY_NAMES: frozenset[str] = frozenset(
    {
        "email",
        "personal_email",
        "phone",
        "phone_number",
        "ssn",
        "home_address",
    }
)

_SAFE_EMAIL_DOMAINS: frozenset[str] = frozenset(
    {
        "example.com",
        "example.org",
        "example.net",
        "test.local",
        "localhost",
        "users.noreply.github.com",
    }
)

_SAFE_EMAIL_LOCAL_PARTS: frozenset[str] = frozenset(
    {
        "noreply",
        "no-reply",
    }
)

_EMAIL_PII_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])"
    + r"([A-Za-z0-9._%+-]{1,64})"
    + "@"
    + r"([A-Za-z0-9.-]+\.[A-Za-z]{2,})"
    + r"(?![A-Za-z0-9.-])"
)

# All sensitive prefixes are assembled dynamically via string concatenation so
# static public-hygiene scans never trigger false positives on this guard.
_SECRET_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "pem_private_key",
        re.compile(
            "---"
            + "--BE"
            + "GIN "
            + r"(?:[A-Z0-9 ]+ )?"
            + "PRIV"
            + "ATE "
            + "KEY"
            + "---"
            + "--"
            + r"[\s\S]*?(?:"
            + "---"
            + "--EN"
            + "D "
            + r"(?:[A-Z0-9 ]+ )?"
            + "PRIV"
            + "ATE "
            + "KEY"
            + "---"
            + "--"
            + r"|$)"
        ),
        "PEM private key block detected",
    ),
    (
        "openrouter_api_key",
        re.compile(r"\b" + "s" + "k-or-v1-" + r"[A-Za-z0-9_-]{8,}\b"),
        "OpenRouter API key detected",
    ),
    (
        "api_key_sk",
        re.compile(
            r"\b" + "s" + r"k-(?:proj-|live-|test-|ant-)?[A-Za-z0-9_-]{12,}\b"
        ),
        "Secret API key detected",
    ),
    (
        "github_token",
        re.compile(
            r"\b(?:"
            + "gh"
            + "p|"
            + "gh"
            + "o|"
            + "gh"
            + "u|"
            + "gh"
            + "s|"
            + "gh"
            + "r"
            + r")_[A-Za-z0-9]{10,}\b"
        ),
        "GitHub token detected",
    ),
    (
        "github_pat",
        re.compile(r"\b" + "git" + "hub_" + r"pat_[A-Za-z0-9_]{10,}\b"),
        "GitHub fine-grained PAT detected",
    ),
    (
        "gitlab_pat",
        re.compile(r"\b" + "gl" + r"pat-[A-Za-z0-9_-]{10,}\b"),
        "GitLab PAT detected",
    ),
    (
        "google_api_key",
        re.compile(r"\b" + "AI" + r"za[0-9A-Za-z_-]{16,}\b"),
        "Google API key detected",
    ),
    (
        "aws_access_key",
        re.compile(r"\b" + "AK" + r"IA[0-9A-Z]{16}\b"),
        "AWS access key ID detected",
    ),
    (
        "huggingface_token",
        re.compile(r"\b" + "h" + r"f_[A-Za-z0-9]{10,}\b"),
        "HuggingFace token detected",
    ),
    (
        "slack_token",
        re.compile(r"\b" + "xo" + r"x[baprs]-[0-9A-Za-z-]{8,}\b"),
        "Slack token detected",
    ),
    (
        "authorization_header",
        re.compile(
            r"\b" + "Author" + r"ization\s*:\s*(?:Basic|Bearer|Token|ApiKey|Digest)\s+\S+",
            re.IGNORECASE,
        ),
        "Authorization header credential detected",
    ),
    (
        "bearer_token",
        re.compile(
            r"\b" + "Bea" + r"rer\s+[A-Za-z0-9\-._~+/]{6,}=*",
            re.IGNORECASE,
        ),
        "Bearer credential detected",
    ),
    (
        "env_secret_assignment",
        re.compile(
            r"(?m)(?:^|[\s;])"
            r"(?:export\s+)?"
            r"[A-Za-z0-9_]*(?:API_KEY|APIKEY|SECRET_KEY|SECRET|ACCESS_TOKEN|AUTH_TOKEN|PRIVATE_KEY|SIGNING_KEY|CLIENT_SECRET|PASSWORD|PASSWD|WALLET_KEY|SEED_PHRASE|MNEMONIC)[A-Za-z0-9_]*"
            r"\s*=\s*['\"]?(?!\[REDACTED_SECRET\])[^\s'\",;]{4,}['\"]?",
            re.IGNORECASE,
        ),
        ".env secret assignment detected",
    ),
    (
        "wallet_keystore_ref",
        re.compile(
            r"(?:^|[^A-Za-z0-9_])(?:"
            + "key"
            + r"store(?:\.(?:json|jks|p12|pfx|kdbx)|[/\\][^\s\"'`,;)}\]]*)?"
            + r"|wallet\.dat"
            + r"|UTC--\d{4}-\d{2}-\d{2}T[^\s\"'`,;)}\]]+"
            + r")",
            re.IGNORECASE,
        ),
        "Wallet or keystore reference detected",
    ),
)

_WINDOWS_USER_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:(?:\\{1,2}|/)"
    + "Us"
    + r"ers(?:\\{1,2}|/)([A-Za-z0-9._<>-]+)([^\s\"'`,;)}\]]*)",
    re.IGNORECASE,
)

_WINDOWS_DRIVE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:(?:\\{1,2}|/)[^\s\"'`,;)}\]]*"
)

_UNC_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9:])"
    + r"\\{2}"
    + r"[A-Za-z0-9._-]+\\[A-Za-z0-9.$_-]+[^\s\"'`,;)}\]]*"
)

_MACOS_USER_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])"
    + "/Us"
    + r"ers/([A-Za-z0-9._<>-]+)([^\s\"'`,;)}\]]*)"
)

_LINUX_HOME_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])"
    + "/ho"
    + r"me/([A-Za-z0-9._<>-]+)([^\s\"'`,;)}\]]*)"
)

_FOUNDER_INTERNAL_PATH_RE = re.compile(
    r"(?:^|[^A-Za-z0-9_])(?:"
    + r"\.o"
    + r"ps[/\\]+"
    + "foun"
    + r"der_horcrux(?:[/\\][^\s\"'`,;)}\]]*)?"
    + r"|"
    + "foun"
    + r"der_horcrux(?:[/\\][^\s\"'`,;)}\]]*)?"
    + r"|"
    + r"\.o"
    + r"ps[/\\]+"
    + "cap"
    + r"tures(?:[/\\][^\s\"'`,;)}\]]*)?"
    + r"|"
    + r"[^\s\"'`,;)}\]]*\.gh-"
    + "cap"
    + r"ture\.[A-Za-z0-9]{1,10}"
    + r")",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class AirlockFinding:
    """Single airlock finding (never embeds raw secret material)."""

    code: str
    category: str
    field_path: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "category": self.category,
            "field_path": self.field_path,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class AirlockAuditReport:
    """Deterministic System-0 airlock audit report."""

    clean: bool
    findings: tuple[AirlockFinding, ...]
    findings_count: int
    digest_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "clean": self.clean,
            "findings": [f.to_dict() for f in self.findings],
            "findings_count": self.findings_count,
            "digest_sha256": self.digest_sha256,
        }


class CapsuleAirlockError(ValueError):
    """Raised when a capsule fails the System-0 secret/local-path airlock."""

    def __init__(
        self,
        report: AirlockAuditReport,
        message: str | None = None,
    ) -> None:
        self.report = report
        self.findings = report.findings
        if message is None:
            summary = ", ".join(
                f"{f.code}@{f.field_path}" for f in report.findings[:8]
            )
            if len(report.findings) > 8:
                summary += f", ... (+{len(report.findings) - 8} more)"
            message = (
                f"Capsule airlock rejected payload ({report.findings_count} finding(s): {summary})"
                if summary
                else "Capsule airlock rejected payload"
            )
        super().__init__(message)


def _is_placeholder_user(username: str) -> bool:
    stripped = username.rstrip(".,;:!?)")
    if stripped.startswith("<") and stripped.endswith(">") and len(stripped) > 2:
        return True
    return stripped.strip("<>").lower() in _PLACEHOLDER_USERS


def _is_safe_email(local_part: str, domain: str) -> bool:
    local_norm = local_part.strip().lower()
    domain_norm = domain.strip().lower()
    if local_norm in _SAFE_EMAIL_LOCAL_PARTS:
        return True
    if domain_norm in _SAFE_EMAIL_DOMAINS:
        return True
    return any(domain_norm.endswith("." + safe) for safe in _SAFE_EMAIL_DOMAINS)


def _detect_active_os_usernames() -> tuple[str, ...]:
    names: set[str] = set()
    with contextlib.suppress(OSError, KeyError, ImportError):
        gu = getpass.getuser()
        if gu:
            names.add(gu)
    for env_key in ("USERNAME", "USER"):
        val = os.environ.get(env_key, "").strip()
        if val:
            names.add(val)
    return tuple(sorted(names))


def _compile_active_user_patterns() -> tuple[tuple[str, re.Pattern[str]], ...]:
    compiled: list[tuple[str, re.Pattern[str]]] = []
    for raw in _detect_active_os_usernames():
        name = str(raw).strip()
        if not name or _is_placeholder_user(name):
            continue
        pat = re.compile(
            r"(?:^|[/\\])" + re.escape(name) + r"(?:[/\\]|$)",
            re.IGNORECASE,
        )
        compiled.append((name, pat))
    return tuple(compiled)


def _is_non_empty_unredacted_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        stripped = value.strip()
        return bool(stripped) and stripped not in _REDACTED_MARKERS
    if isinstance(value, (bytes, bytearray)):
        return len(value) > 0
    if isinstance(value, (list, tuple, set, frozenset, Mapping)):
        return len(value) > 0
    if isinstance(value, bool):
        return value
    return True


def _compile_extra_patterns(
    extra_patterns: Sequence[str],
) -> tuple[tuple[str, re.Pattern[str]], ...]:
    compiled: list[tuple[str, re.Pattern[str]]] = []
    for idx, raw in enumerate(extra_patterns):
        if isinstance(raw, str) and raw:
            compiled.append((f"custom_pattern_{idx}", re.compile(raw)))
    return tuple(compiled)


def _scan_text(
    text: str,
    field_path: str,
    findings: list[AirlockFinding],
    seen: set[tuple[str, str]],
    *,
    active_user_patterns: tuple[tuple[str, re.Pattern[str]], ...],
    extra_compiled: tuple[tuple[str, re.Pattern[str]], ...],
) -> None:
    def _add(code: str, category: str, detail: str) -> None:
        key = (code, field_path)
        if key not in seen:
            seen.add(key)
            findings.append(
                AirlockFinding(
                    code=code,
                    category=category,
                    field_path=field_path,
                    detail=detail,
                )
            )

    for code, pattern, detail in _SECRET_RULES:
        if pattern.search(text):
            _add(code, "secret", detail)

    for match in _EMAIL_PII_RE.finditer(text):
        if not _is_safe_email(match.group(1), match.group(2)):
            _add("pii_email", "pii", "Personal email address detected")
            break

    for match in _WINDOWS_USER_PATH_RE.finditer(text):
        if not _is_placeholder_user(match.group(1)):
            _add("windows_user_path", "local_path", "Windows user path detected")
            break

    if _WINDOWS_DRIVE_PATH_RE.search(text):
        _add("windows_drive_path", "local_path", "Windows absolute drive path detected")

    if _UNC_PATH_RE.search(text):
        _add("unc_path", "local_path", "Windows UNC network path detected")

    for match in _MACOS_USER_PATH_RE.finditer(text):
        if not _is_placeholder_user(match.group(1)):
            _add("macos_user_path", "local_path", "macOS home directory path detected")
            break

    for match in _LINUX_HOME_PATH_RE.finditer(text):
        if not _is_placeholder_user(match.group(1)):
            _add("linux_home_path", "local_path", "Linux home directory path detected")
            break

    if _FOUNDER_INTERNAL_PATH_RE.search(text):
        _add(
            "private_internal_path",
            "local_path",
            "Private Founder or internal capture path detected",
        )

    if ("/" in text) or ("\\" in text):
        for _, upat in active_user_patterns:
            if upat.search(text):
                _add(
                    "active_os_username_path",
                    "local_path",
                    "Active OS username detected inside path",
                )
                break

    for code, pattern in extra_compiled:
        if pattern.search(text):
            _add(code, "custom", f"Matched custom forbidden pattern ({code})")


def _walk_audit(
    value: Any,
    field_path: str,
    findings: list[AirlockFinding],
    seen: set[tuple[str, str]],
    *,
    active_user_patterns: tuple[tuple[str, re.Pattern[str]], ...],
    extra_compiled: tuple[tuple[str, re.Pattern[str]], ...],
) -> None:
    if isinstance(value, (bytes, bytearray)):
        key = ("raw_binary", field_path)
        if key not in seen:
            seen.add(key)
            findings.append(
                AirlockFinding(
                    code="raw_binary",
                    category="binary",
                    field_path=field_path,
                    detail="Raw binary payload is forbidden in capsules",
                )
            )
        return

    if isinstance(value, str):
        _scan_text(
            value,
            field_path,
            findings,
            seen,
            active_user_patterns=active_user_patterns,
            extra_compiled=extra_compiled,
        )
        return

    if isinstance(value, Mapping):
        for k, v in value.items():
            key_str = str(k)
            child_path = f"{field_path}.{key_str}"
            _scan_text(
                key_str,
                f"{child_path}<key>",
                findings,
                seen,
                active_user_patterns=active_user_patterns,
                extra_compiled=extra_compiled,
            )
            key_norm = key_str.strip().lower()
            if (
                key_norm in _SENSITIVE_KEY_NAMES
                and _is_non_empty_unredacted_value(v)
            ):
                fkey = (f"sensitive_key:{key_norm}", child_path)
                if fkey not in seen:
                    seen.add(fkey)
                    findings.append(
                        AirlockFinding(
                            code=f"sensitive_key:{key_norm}",
                            category="secret",
                            field_path=child_path,
                            detail=f"Sensitive key {key_str!r} carries an unredacted value",
                        )
                    )
            elif (
                key_norm in _SENSITIVE_PII_KEY_NAMES
                and _is_non_empty_unredacted_value(v)
            ):
                fkey = (f"sensitive_pii_key:{key_norm}", child_path)
                if fkey not in seen:
                    seen.add(fkey)
                    findings.append(
                        AirlockFinding(
                            code=f"sensitive_pii_key:{key_norm}",
                            category="pii",
                            field_path=child_path,
                            detail=f"Sensitive PII key {key_str!r} carries an unredacted value",
                        )
                    )
            _walk_audit(
                v,
                child_path,
                findings,
                seen,
                active_user_patterns=active_user_patterns,
                extra_compiled=extra_compiled,
            )
        return

    if isinstance(value, (list, tuple, set, frozenset)):
        for idx, item in enumerate(value):
            _walk_audit(
                item,
                f"{field_path}[{idx}]",
                findings,
                seen,
                active_user_patterns=active_user_patterns,
                extra_compiled=extra_compiled,
            )


def _compute_audit_digest(findings: Sequence[AirlockFinding]) -> str:
    canonical = json.dumps(
        [f.to_dict() for f in findings],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def audit_capsule_airlock(
    payload: Any,
    *,
    extra_patterns: Sequence[str] = (),
) -> AirlockAuditReport:
    """Recursively audit *payload* for secrets, credentials, and machine-local paths."""
    if not isinstance(payload, (Mapping, str, bytes, bytearray, list, tuple)):
        to_dict = getattr(payload, "to_dict", None)
        if callable(to_dict):
            payload = to_dict()

    findings: list[AirlockFinding] = []
    seen: set[tuple[str, str]] = set()
    active_user_patterns = _compile_active_user_patterns()
    extra_compiled = _compile_extra_patterns(extra_patterns)

    _walk_audit(
        payload,
        "$",
        findings,
        seen,
        active_user_patterns=active_user_patterns,
        extra_compiled=extra_compiled,
    )
    findings_tuple = tuple(findings)
    return AirlockAuditReport(
        clean=(len(findings_tuple) == 0),
        findings=findings_tuple,
        findings_count=len(findings_tuple),
        digest_sha256=_compute_audit_digest(findings_tuple),
    )


def _redact_text(
    text: str,
    *,
    active_user_patterns: tuple[tuple[str, re.Pattern[str]], ...],
    extra_compiled: tuple[tuple[str, re.Pattern[str]], ...],
) -> str:
    result = text
    for _, pattern, _ in _SECRET_RULES:
        result = pattern.sub(REDACTED_SECRET_TOKEN, result)

    result = _EMAIL_PII_RE.sub(
        lambda m: (
            m.group(0)
            if _is_safe_email(m.group(1), m.group(2))
            else REDACTED_PII_TOKEN
        ),
        result,
    )

    result = _WINDOWS_USER_PATH_RE.sub(REDACTED_PATH_TOKEN, result)
    result = _WINDOWS_DRIVE_PATH_RE.sub(REDACTED_PATH_TOKEN, result)
    result = _UNC_PATH_RE.sub(REDACTED_PATH_TOKEN, result)
    result = _MACOS_USER_PATH_RE.sub(
        lambda m: m.group(0) if _is_placeholder_user(m.group(1)) else REDACTED_PATH_TOKEN,
        result,
    )
    result = _LINUX_HOME_PATH_RE.sub(
        lambda m: m.group(0) if _is_placeholder_user(m.group(1)) else REDACTED_PATH_TOKEN,
        result,
    )
    result = _FOUNDER_INTERNAL_PATH_RE.sub(REDACTED_PATH_TOKEN, result)

    if ("/" in result) or ("\\" in result):
        for uname, upat in active_user_patterns:
            if upat.search(result):
                result = re.sub(re.escape(uname), "<user>", result, flags=re.IGNORECASE)

    for _, pattern in extra_compiled:
        result = pattern.sub(REDACTED_SECRET_TOKEN, result)

    return result


def _walk_redact(
    value: Any,
    *,
    active_user_patterns: tuple[tuple[str, re.Pattern[str]], ...],
    extra_compiled: tuple[tuple[str, re.Pattern[str]], ...],
) -> Any:
    if isinstance(value, str):
        return _redact_text(
            value,
            active_user_patterns=active_user_patterns,
            extra_compiled=extra_compiled,
        )
    if isinstance(value, Mapping):
        out: dict[Any, Any] = {}
        for k, v in value.items():
            redacted_k = (
                _redact_text(
                    k,
                    active_user_patterns=active_user_patterns,
                    extra_compiled=extra_compiled,
                )
                if isinstance(k, str)
                else k
            )
            key_norm = str(k).strip().lower()
            if (
                key_norm in _SENSITIVE_KEY_NAMES
                and _is_non_empty_unredacted_value(v)
            ):
                out[redacted_k] = REDACTED_SECRET_TOKEN
            elif (
                key_norm in _SENSITIVE_PII_KEY_NAMES
                and _is_non_empty_unredacted_value(v)
            ):
                out[redacted_k] = REDACTED_PII_TOKEN
            else:
                out[redacted_k] = _walk_redact(
                    v,
                    active_user_patterns=active_user_patterns,
                    extra_compiled=extra_compiled,
                )
        return out
    if isinstance(value, list):
        return [
            _walk_redact(
                item,
                active_user_patterns=active_user_patterns,
                extra_compiled=extra_compiled,
            )
            for item in value
        ]
    if isinstance(value, tuple):
        return tuple(
            _walk_redact(
                item,
                active_user_patterns=active_user_patterns,
                extra_compiled=extra_compiled,
            )
            for item in value
        )
    if isinstance(value, set):
        return {
            _walk_redact(
                item,
                active_user_patterns=active_user_patterns,
                extra_compiled=extra_compiled,
            )
            for item in value
        }
    if isinstance(value, frozenset):
        return frozenset(
            _walk_redact(
                item,
                active_user_patterns=active_user_patterns,
                extra_compiled=extra_compiled,
            )
            for item in value
        )
    return copy.deepcopy(value)


def redact_capsule_payload(
    payload: Any,
    *,
    extra_patterns: Sequence[str] = (),
) -> tuple[Any, AirlockAuditReport]:
    """Deterministically redact secrets and machine-local paths from *payload*.

    Returns ``(redacted_payload, initial_report)``. Raises ``CapsuleAirlockError``
    fail-closed if any finding remains after redaction.
    """
    initial_report = audit_capsule_airlock(payload, extra_patterns=extra_patterns)
    if initial_report.clean:
        return copy.deepcopy(payload), initial_report

    active_user_patterns = _compile_active_user_patterns()
    extra_compiled = _compile_extra_patterns(extra_patterns)
    redacted = _walk_redact(
        payload,
        active_user_patterns=active_user_patterns,
        extra_compiled=extra_compiled,
    )
    post_report = audit_capsule_airlock(redacted, extra_patterns=extra_patterns)
    if not post_report.clean:
        raise CapsuleAirlockError(
            post_report,
            f"Capsule payload remained unclean after redaction ({post_report.findings_count} finding(s))",
        )
    return redacted, initial_report


def enforce_capsule_airlock(
    payload: Any,
    *,
    redact: bool = False,
    extra_patterns: Sequence[str] = (),
) -> tuple[Any, AirlockAuditReport]:
    """Enforce the System-0 airlock on *payload*.

    When ``redact=False`` (default), raises :class:`CapsuleAirlockError` on any
    finding. When ``redact=True``, redacts and re-audits fail-closed.
    """
    if redact:
        return redact_capsule_payload(payload, extra_patterns=extra_patterns)
    report = audit_capsule_airlock(payload, extra_patterns=extra_patterns)
    if not report.clean:
        raise CapsuleAirlockError(report)
    return copy.deepcopy(payload), report
